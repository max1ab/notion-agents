import asyncio
import copy
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from notion_agent import agy
from notion_agent.config import initial, load, save
from notion_agent.images import (
    DEFAULT_IMAGE_CACHE_DAYS,
    IMAGE_CACHE_PRUNE_INTERVAL,
    ImageCache,
    ImageDownloadError,
    ImageError,
    detect_image_format,
)
from notion_agent.notion import Notion, rich, value
from notion_agent.runners import execute
from notion_agent.store import Store
from notion_agent.worker import Worker
from tests.test_worker import FakeNotion, page


PNG_A = b"\x89PNG\r\n\x1a\n" + b"image-a-payload-bytes-1234567890"
PNG_B = b"\x89PNG\r\n\x1a\n" + b"image-b-updated-payload-0987654321"
JPEG_A = b"\xff\xd8\xff\xe0" + b"jpeg-payload-bytes-abcdefghijkl"
GIF_BYTES = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00"


def image_block(
    block_id: str,
    url: str,
    *,
    edited: str = "2026-12-08T00:00:00Z",
    caption: str = "",
    image_type: str = "file",
    expiry: str = "2099-01-01T00:00:00Z",
):
    payload = {"type": image_type, "caption": rich(caption) if caption else []}
    if image_type == "file":
        payload["file"] = {"url": url, "expiry_time": expiry}
    else:
        payload[image_type] = {"url": url}
    return {
        "object": "block",
        "id": block_id,
        "type": "image",
        "last_edited_time": edited,
        "has_children": False,
        "image": payload,
    }


def paragraph_block(block_id: str, text: str, *, children=None):
    return {
        "object": "block",
        "id": block_id,
        "type": "paragraph",
        "last_edited_time": "2026-12-08T00:00:00Z",
        "has_children": bool(children),
        "paragraph": {"rich_text": rich(text)},
    }


class ImageNotion(FakeNotion):
    """FakeNotion wired to the real Notion body/image reader and controllable image downloads."""

    def __init__(self, p):
        super().__init__(p)
        self.children_by_parent = {}
        self.blocks_by_id = {}
        self.downloads = {}  # url -> bytes or Exception
        self.download_calls = []
        self.block_refresh_calls = []

    def set_blocks(self, parent_id, blocks):
        self.children_by_parent[parent_id] = copy.deepcopy(blocks)
        for blk in blocks:
            self.blocks_by_id[blk["id"]] = copy.deepcopy(blk)

    def children(self, block_id):
        for blk in self.children_by_parent.get(block_id, []):
            yield copy.deepcopy(blk)

    def is_timeline_section(self, block):
        return False

    def block(self, block_id):
        self.block_refresh_calls.append(block_id)
        return copy.deepcopy(self.blocks_by_id[block_id])

    body = Notion.body
    body_with_images = Notion.body_with_images
    image_block_url = Notion.image_block_url

    def download_image(self, url, *, max_bytes=20 * 1024 * 1024):
        self.download_calls.append(url)
        outcome = self.downloads.get(url)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is None:
            raise ImageDownloadError("HTTP 404", status=404)
        return outcome


class ImageConfigTests(unittest.TestCase):
    def test_image_cache_days_default_custom_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "config.toml"
            data = initial()
            data["agents"]["Codex"]["command"] = "/usr/bin/true"
            data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
            self.assertEqual(data["image_cache_days"], DEFAULT_IMAGE_CACHE_DAYS)
            save(data, path)
            self.assertEqual(load(path).image_cache_days, 30)

            # Missing field falls back to 30
            del data["image_cache_days"]
            save(data, path)
            self.assertEqual(load(path).image_cache_days, 30)

            # Custom positive int
            data["image_cache_days"] = 7
            save(data, path)
            self.assertEqual(load(path).image_cache_days, 7)

            # Invalid values rejected
            for bad in (0, -5, True, 1.5, "30"):
                data["image_cache_days"] = bad
                save(data, path)
                with self.assertRaisesRegex(ValueError, "image_cache_days"):
                    load(path)


class ImageCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "state")
        self.cache = ImageCache(self.root / "state" / "image-cache", self.store)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def test_detect_image_format(self):
        self.assertEqual(detect_image_format(PNG_A), ("image/png", ".png"))
        self.assertEqual(detect_image_format(JPEG_A), ("image/jpeg", ".jpg"))
        self.assertIsNone(detect_image_format(GIF_BYTES))
        self.assertIsNone(detect_image_format(b"<html>error</html>"))
        self.assertIsNone(detect_image_format(b"\x89PNG"))

    def test_hit_deduplication_replace_and_reacquire_after_delete(self):
        t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        downloads = []
        blobs = {
            "https://s3.example/a1": PNG_A,
            "https://s3.example/a2": PNG_A,
            "https://s3.example/b1": PNG_B,
            "https://s3.example/refreshed": PNG_A,
        }

        def download(url):
            downloads.append(url)
            return blobs[url]

        # First download of blk-1
        first = self.cache.resolve(
            {"index": 1, "source": "body", "block_id": "blk-1", "last_edited_time": "t1", "caption": "图1", "url": "https://s3.example/a1"},
            download=download,
            now=t0,
        )
        self.assertFalse(first["cache_hit"])
        self.assertEqual(first["sha256"], hashlib.sha256(PNG_A).hexdigest())
        self.assertEqual(first["media_type"], "image/png")
        self.assertEqual(len(downloads), 1)

        # Same block_id + last_edited_time hits cache without downloading
        hit = self.cache.resolve(
            {"index": 1, "source": "body", "block_id": "blk-1", "last_edited_time": "t1", "caption": "图1", "url": "https://s3.example/should-not-download"},
            download=download,
            now=t0 + timedelta(days=5),
        )
        self.assertTrue(hit["cache_hit"])
        self.assertEqual(hit["path"], first["path"])
        self.assertEqual(len(downloads), 1)

        # Different block_id with identical bytes deduplicates to ONE file on disk
        dup = self.cache.resolve(
            {"index": 2, "source": "body", "block_id": "blk-2", "last_edited_time": "t1", "caption": "重复图", "url": "https://s3.example/a2"},
            download=download,
            now=t0 + timedelta(days=6),
        )
        self.assertFalse(dup["cache_hit"])
        self.assertEqual(dup["sha256"], first["sha256"])
        self.assertEqual(dup["path"], first["path"])
        cached_files = list(self.cache.cache_dir.iterdir())
        self.assertEqual(len(cached_files), 1)

        # Replacing image in blk-1 (last_edited_time changed) reads new version
        replaced = self.cache.resolve(
            {"index": 1, "source": "body", "block_id": "blk-1", "last_edited_time": "t2", "caption": "新版", "url": "https://s3.example/b1"},
            download=download,
            now=t0 + timedelta(days=7),
        )
        self.assertFalse(replaced["cache_hit"])
        self.assertEqual(replaced["sha256"], hashlib.sha256(PNG_B).hexdigest())
        self.assertEqual(Path(replaced["path"]).read_bytes(), PNG_B)

        # Deleting cached file on disk triggers re-fetch & re-download on next use
        Path(dup["path"]).unlink()
        refreshes = []

        def refresh_url(block_id):
            refreshes.append(block_id)
            return "https://s3.example/refreshed", "t1"

        restored = self.cache.resolve(
            {"index": 2, "source": "body", "block_id": "blk-2", "last_edited_time": "t1", "caption": "重复图",
             "url": "https://s3.example/expired", "expiry_time": "2020-01-01T00:00:00Z"},
            download=download,
            refresh_url=refresh_url,
            now=t0 + timedelta(days=8),
        )
        self.assertFalse(restored["cache_hit"])
        self.assertEqual(refreshes, ["blk-2"])
        self.assertTrue(Path(restored["path"]).is_file())

    def test_403_expired_url_refreshes_once_and_downloads(self):
        attempts = []

        def download(url):
            attempts.append(url)
            if url == "https://s3.example/stale":
                raise ImageDownloadError("HTTP 403", status=403)
            return JPEG_A

        entry = self.cache.resolve(
            {"index": 1, "source": "body", "block_id": "blk-j", "last_edited_time": "t1", "caption": "", "url": "https://s3.example/stale"},
            download=download,
            refresh_url=lambda bid: ("https://s3.example/fresh", "t1"),
        )
        self.assertEqual(attempts, ["https://s3.example/stale", "https://s3.example/fresh"])
        self.assertEqual(entry["media_type"], "image/jpeg")
        self.assertTrue(entry["path"].endswith(".jpg"))

    def test_retention_shared_touch_protection_low_freq_and_redownload(self):
        t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        downloads = []

        def download(url):
            downloads.append(url)
            return PNG_A if url.endswith(("a1", "a2")) else PNG_B

        a1 = self.cache.resolve(
            {"index": 1, "source": "body", "block_id": "blk-a1", "last_edited_time": "t1", "caption": "", "url": "https://s3.example/a1"},
            download=download, now=t0,
        )
        a2 = self.cache.resolve(
            {"index": 2, "source": "body", "block_id": "blk-a2", "last_edited_time": "t1", "caption": "", "url": "https://s3.example/a2"},
            download=download, now=t0 + timedelta(days=1),
        )
        b1 = self.cache.resolve(
            {"index": 3, "source": "body", "block_id": "blk-b1", "last_edited_time": "t1", "caption": "", "url": "https://s3.example/b1"},
            download=download, now=t0,
        )
        self.assertEqual(a1["sha256"], a2["sha256"])

        # Shared image touched via blk-a1 on day 20 refreshes shared last_used_at
        hit = self.cache.resolve(
            {"index": 1, "source": "body", "block_id": "blk-a1", "last_edited_time": "t1", "caption": "", "url": "https://s3.example/a1"},
            download=download, now=t0 + timedelta(days=20),
        )
        self.assertTrue(hit["cache_hit"])

        # Default 30 days: on day 29 nothing is expired
        self.assertEqual(self.cache.prune(retention_days=30, now=t0 + timedelta(days=29)), [])

        # On day 31: b1 is expired, a1/a2 is NOT expired (last used day 20).
        # If b1 is protected (active task), it is NOT deleted!
        self.assertEqual(
            self.cache.prune(retention_days=30, protected_hashes={b1["sha256"]}, now=t0 + timedelta(days=31)),
            [],
        )
        self.assertTrue(Path(b1["path"]).is_file())

        # Once b1 is no longer protected, maybe_prune deletes b1 and records timestamp
        removed = self.cache.maybe_prune(retention_days=30, now=t0 + timedelta(days=31))
        self.assertEqual(removed, [b1["sha256"]])
        self.assertFalse(Path(b1["path"]).is_file())
        self.assertTrue(Path(a1["path"]).is_file())

        # Low-frequency guard: calling again within interval skips pruning even with custom 7-day retention
        skipped = self.cache.maybe_prune(
            retention_days=7,
            now=t0 + timedelta(days=31, hours=1),
            interval=IMAGE_CACHE_PRUNE_INTERVAL,
        )
        self.assertIsNone(skipped)
        self.assertTrue(Path(a1["path"]).is_file())

        # After interval passes with custom 7-day retention (day 32 - day 20 = 12 >= 7): a1/a2 is pruned
        removed_custom = self.cache.maybe_prune(
            retention_days=7,
            now=t0 + timedelta(days=32),
            interval=IMAGE_CACHE_PRUNE_INTERVAL,
        )
        self.assertEqual(removed_custom, [a1["sha256"]])
        self.assertFalse(Path(a1["path"]).is_file())

        # After expiry, requesting blk-a2 again re-downloads cleanly
        before_count = len(downloads)
        redownloaded = self.cache.resolve(
            {"index": 2, "source": "body", "block_id": "blk-a2", "last_edited_time": "t1", "caption": "", "url": "https://s3.example/a2"},
            download=download, now=t0 + timedelta(days=33),
        )
        self.assertFalse(redownloaded["cache_hit"])
        self.assertEqual(len(downloads), before_count + 1)
        self.assertTrue(Path(redownloaded["path"]).is_file())


class WorkerImageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.path = self.root / "config.toml"
        data = initial()
        data.update(machine_id="test-machine", state_dir=str(self.root / "state"))
        data["agents"]["Codex"]["command"] = "/usr/bin/true"
        data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
        data["agents"]["Claude Code"]["enabled"] = True
        data["agents"]["agy"] = {"command": "/usr/bin/true", "enabled": True}
        data["projects"] = {"demo": {"path": str(self.root)}}
        save(data, self.path)
        self.config = load(self.path)
        self.store = Store(self.config.state_dir)
        self.notion = ImageNotion(page())
        self.runs = []

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    async def fake_runner(self, config, run, store):
        self.runs.append(copy.deepcopy(run))
        run.update(
            exit_code=0,
            protocol_success=True,
            session_id="sess-1",
            answer='已读取图片内容。\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}',
        )

    async def test_body_and_parent_images_preserve_order_caption_block_id_and_cache(self):
        parent = page()
        parent["id"] = "parent-1"
        parent["url"] = "https://www.notion.so/parent1"
        parent["properties"]["任务"] = {"type": "title", "title": rich("父卡标题")}
        parent["properties"]["状态"] = {"type": "status", "status": {"name": "完成"}}
        self.notion.extra_pages["parent-1"] = parent
        self.notion.parent_property = "父项目"
        self.notion.p["properties"]["父项目"] = {"type": "relation", "relation": [{"id": "parent-1"}]}

        self.notion.set_blocks("page-1", [
            paragraph_block("p1", "请核对以下两张图："),
            image_block("img-body-1", "https://s3.example/body1?sig=secret1", edited="2026-12-08T01:00:00Z", caption="首图说明"),
            paragraph_block("p2", "中间文字"),
            image_block("img-body-2", "https://s3.example/body2?sig=secret2", edited="2026-12-08T01:00:00Z", caption=""),
        ])
        self.notion.set_blocks("parent-1", [
            paragraph_block("pp1", "父卡背景"),
            image_block("img-parent-1", "https://s3.example/parent1?sig=secret3", edited="2026-12-08T01:00:00Z", caption="父图说明"),
        ])
        self.notion.downloads = {
            "https://s3.example/body1?sig=secret1": PNG_A,
            "https://s3.example/body2?sig=secret2": JPEG_A,
            "https://s3.example/parent1?sig=secret3": PNG_A,  # identical bytes to body1
        }

        worker = Worker(self.config, self.notion, self.store, self.fake_runner)
        await worker.scan()

        self.assertEqual(len(self.runs), 1)
        run = self.runs[0]
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(len(run["images"]), 3)
        self.assertEqual(
            [(i["index"], i["source"], i["block_id"], i["caption"], i["media_type"]) for i in run["images"]],
            [
                (1, "body", "img-body-1", "首图说明", "image/png"),
                (2, "body", "img-body-2", "", "image/jpeg"),
                (3, "parent", "img-parent-1", "父图说明", "image/png"),
            ],
        )
        # Body1 and parent1 share identical bytes -> only 2 unique files in image-cache
        cache_files = list((self.config.state_dir / "image-cache").iterdir())
        self.assertEqual(len(cache_files), 2)
        self.assertEqual(run["images"][0]["path"], run["images"][2]["path"])

        # Prompt preserves order, caption, block_id and NEVER leaks signed S3 URLs
        prompt = (Path(run["run_dir"]) / "prompt.txt").read_text()
        self.assertIn("[图片 1 | 块ID: img-body-1 | 图注: 首图说明]", prompt)
        self.assertIn("[图片 2 | 块ID: img-body-2]", prompt)
        self.assertIn("[图片 3 | 块ID: img-parent-1 | 图注: 父图说明]", prompt)
        self.assertLess(prompt.index("img-body-1"), prompt.index("中间文字"))
        self.assertLess(prompt.index("中间文字"), prompt.index("img-body-2"))
        self.assertNotIn("sig=secret", prompt)
        snapshot_text = (Path(run["run_dir"]) / "snapshot.json").read_text()
        self.assertNotIn("sig=secret", snapshot_text)

        # Re-dispatch unchanged blocks -> 0 new downloads (100% cache hit)
        self.notion.p["properties"]["状态"] = {"type": "status", "status": {"name": "待办"}}
        downloads_after_first = len(self.notion.download_calls)
        await worker.scan()
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(len(self.notion.download_calls), downloads_after_first)
        self.assertTrue(all(item["cache_hit"] for item in self.runs[1]["images"]))

        # Replace img-body-1 with new image (new last_edited_time) -> downloads ONLY img-body-1
        self.notion.set_blocks("page-1", [
            paragraph_block("p1", "请核对以下两张图："),
            image_block("img-body-1", "https://s3.example/body1-v2", edited="2026-12-08T02:00:00Z", caption="新版图"),
            paragraph_block("p2", "中间文字"),
            image_block("img-body-2", "https://s3.example/body2?sig=secret2", edited="2026-12-08T01:00:00Z", caption=""),
        ])
        self.notion.downloads["https://s3.example/body1-v2"] = PNG_B
        self.notion.p["properties"]["状态"] = {"type": "status", "status": {"name": "待办"}}
        await worker.scan()
        self.assertEqual(len(self.runs), 3)
        self.assertEqual(len(self.notion.download_calls), downloads_after_first + 1)
        self.assertEqual(self.runs[2]["images"][0]["sha256"], hashlib.sha256(PNG_B).hexdigest())
        self.assertFalse(self.runs[2]["images"][0]["cache_hit"])
        self.assertTrue(self.runs[2]["images"][1]["cache_hit"])
        self.assertTrue(self.runs[2]["images"][2]["cache_hit"])

    async def test_image_only_body_is_accepted(self):
        self.notion.set_blocks("page-1", [
            image_block("img-only", "https://s3.example/only", caption="纯图任务"),
        ])
        self.notion.downloads["https://s3.example/only"] = PNG_A
        await Worker(self.config, self.notion, self.store, self.fake_runner).scan()
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_external_image_and_unsupported_format_reject_card(self):
        # External image rejected
        self.notion.set_blocks("page-1", [
            image_block("img-ext", "https://example.com/pic.png", image_type="external", caption="外链"),
        ])
        await Worker(self.config, self.notion, self.store, self.fake_runner).scan()
        self.assertEqual(len(self.runs), 0)
        self.assertEqual(value(self.notion.p, "状态"), "草稿")
        summary = value(self.notion.p, "运行摘要")
        self.assertIn("未接单：", summary)
        self.assertIn("img-ext", summary)

        # GIF uploaded to Notion rejected after download
        self.notion.p["properties"]["状态"] = {"type": "status", "status": {"name": "待办"}}
        self.notion.set_blocks("page-1", [
            image_block("img-gif", "https://s3.example/anim.gif", caption="动图"),
        ])
        self.notion.downloads["https://s3.example/anim.gif"] = GIF_BYTES
        await Worker(self.config, self.notion, self.store, self.fake_runner).scan()
        self.assertEqual(len(self.runs), 0)
        self.assertEqual(value(self.notion.p, "状态"), "草稿")
        summary = value(self.notion.p, "运行摘要")
        self.assertIn("未接单：", summary)
        self.assertIn("img-gif", summary)
        self.assertIn("PNG/JPEG", summary)

    async def test_download_failure_rejects_card_with_image_and_reason(self):
        self.notion.set_blocks("page-1", [
            image_block("img-ok", "https://s3.example/a"),
            image_block("img-fail", "https://s3.example/broken", caption="报错截图"),
        ])
        self.notion.downloads["https://s3.example/a"] = PNG_A
        self.notion.downloads["https://s3.example/broken"] = ImageDownloadError("HTTP 500", status=500)
        worker = Worker(self.config, self.notion, self.store, self.fake_runner)
        await worker.scan()
        self.assertEqual(len(self.runs), 0)
        self.assertEqual(self.store.all(), [])
        self.assertEqual(value(self.notion.p, "状态"), "草稿")
        summary = value(self.notion.p, "运行摘要")
        self.assertIn("未接单：", summary)
        self.assertIn("img-fail", summary)
        self.assertIn("报错截图", summary)
        self.assertIn("HTTP 500", summary)
        self.assertEqual(len(self.store.all_image_blobs()), 1)
        worker.maybe_prune_image_cache(now=datetime.now(timezone.utc) + timedelta(days=31))
        self.assertEqual(self.store.all_image_blobs(), [])

    async def test_live_steer_disabled_path_rejects_image_task_in_dry_run_scan_and_comment(self):
        self.config.agents["Codex"]["live_steer"] = False
        self.notion.set_blocks("page-1", [
            image_block("img-1", "https://s3.example/a", caption="截图"),
        ])
        self.notion.downloads["https://s3.example/a"] = PNG_A
        worker = Worker(self.config, self.notion, self.store, self.fake_runner)

        dry = await worker.scan(dry_run=True)
        self.assertFalse(dry[0]["eligible"])
        self.assertIn("img-1", dry[0]["reason"])
        self.assertIn("live_steer", dry[0]["reason"])
        self.assertEqual(self.notion.download_calls, [])

        await worker.scan()
        self.assertEqual(len(self.runs), 0)
        self.assertEqual(value(self.notion.p, "状态"), "草稿")
        self.assertIn("live_steer", value(self.notion.p, "运行摘要"))

        # Comment trigger targeting live_steer=False Claude Code posts comment problem
        self.config.agents["Claude Code"]["live_steer"] = False
        self.notion.incoming_comments = [{
            "id": "c-1",
            "discussion_id": "d-1",
            "created_time": "2099-01-01T00:00:00Z",
            "created_by": {"id": "user-1", "type": "person"},
            "rich_text": [{"plain_text": "@claude 请看正文截图"}],
        }]
        await worker.scan()
        self.assertTrue(any("img-1" in msg and "live_steer" in msg for msg in self.notion.comments.values()))

    async def test_agy_without_acp_image_capability_rejects_before_claim(self):
        self.notion.p["properties"]["执行 Agent"] = {"type": "select", "select": {"name": "agy"}}
        self.notion.set_blocks("page-1", [
            image_block("img-agy", "https://s3.example/agy"),
        ])
        self.notion.downloads["https://s3.example/agy"] = PNG_A
        worker = Worker(self.config, self.notion, self.store, execute)
        with patch("notion_agent.agy.acp_supports_images", return_value=(False, "本机 agy ACP 未声明图片输入能力")):
            await worker.scan()
        self.assertEqual(value(self.notion.p, "状态"), "草稿")
        summary = value(self.notion.p, "运行摘要")
        self.assertIn("未接单：", summary)
        self.assertIn("img-agy", summary)
        self.assertIn("未声明图片输入能力", summary)
        self.assertEqual(self.store.all(), [])

    async def test_active_job_protects_cached_image_from_worker_prune(self):
        t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        worker = Worker(self.config, self.notion, self.store, self.fake_runner)
        self.notion.downloads["https://s3.example/a"] = PNG_A
        entry = worker.image_cache.resolve(
            {"index": 1, "source": "body", "block_id": "blk-live", "last_edited_time": "t1", "caption": "", "url": "https://s3.example/a"},
            download=self.notion.download_image,
            now=t0,
        )
        # Simulate an active running job referencing this image
        running = {"id": "run-live", "page_id": "page-1", "phase": "running", "images": [entry]}
        self.store.put(running)
        worker.maybe_prune_image_cache(now=t0 + timedelta(days=45))
        self.assertTrue(Path(entry["path"]).is_file())

        # Once completed, next prune after interval removes it
        running["phase"] = "complete"
        self.store.put(running)
        worker.maybe_prune_image_cache(now=t0 + timedelta(days=46))
        self.assertFalse(Path(entry["path"]).is_file())

    async def test_no_image_regression_and_execute_guard(self):
        # No-image task behaves identically to before (no images field, no image manifest in prompt)
        self.notion.set_blocks("page-1", [paragraph_block("p1", "纯文本任务要求")])
        await Worker(self.config, self.notion, self.store, self.fake_runner).scan()
        self.assertEqual(len(self.runs), 1)
        run = self.runs[0]
        self.assertNotIn("images", run)
        self.assertNotIn("images", run["snapshot"])
        prompt = (Path(run["run_dir"]) / "prompt.txt").read_text()
        self.assertNotIn("附带图片", prompt)
        self.assertFalse((self.config.state_dir / "image-cache").exists())

        # execute() refuses non-live path if images are present
        run_dir = self.root / "manual-run"
        run_dir.mkdir()
        (run_dir / "prompt.txt").write_text("hi")
        bad_run = {
            "id": "r1",
            "page_id": "page-1",
            "phase": "claimed",
            "agent": "Codex",
            "agent_settings": {"command": "/usr/bin/true", "live_steer": False},
            "workspace": str(self.root),
            "run_dir": str(run_dir),
            "snapshot": {},
            "images": [{"index": 1, "source": "body", "block_id": "b1", "path": "/tmp/x.png", "media_type": "image/png"}],
        }
        with self.assertRaises(ImageError):
            await execute(self.config, bad_run, self.store)

    def test_plain_body_still_rejects_image_blocks_for_guides_and_instructions(self):
        self.notion.set_blocks("guide-1", [
            image_block("img-g", "https://s3.example/g"),
        ])
        with self.assertRaisesRegex(ValueError, "暂不支持的 image"):
            self.notion.body("guide-1")

    async def test_closing_card_during_image_download_aborts_claim_and_releases_in_flight(self):
        self.notion.update("page-1", status="待我验收")
        self.notion.set_blocks("page-1", [
            image_block("img-race", "https://s3.example/race"),
        ])
        self.notion.downloads["https://s3.example/race"] = PNG_A
        self.notion.incoming_comments = [{
            "id": "c-img-race",
            "discussion_id": "d-img-race",
            "created_time": "2099-01-01T00:00:00Z",
            "created_by": {"id": "user-1", "type": "person"},
            "rich_text": [{"plain_text": "@codex 请看这张图"}],
        }]
        original_download = self.notion.download_image

        def close_during_download(url, **kwargs):
            data = original_download(url, **kwargs)
            self.notion.update("page-1", status="放弃")
            return data

        self.notion.download_image = close_during_download
        worker = Worker(self.config, self.notion, self.store, self.fake_runner)
        await worker.scan()
        self.assertEqual(len(self.runs), 0)
        self.assertEqual(self.store.all(), [])
        self.assertEqual(value(self.notion.p, "状态"), "放弃")
        self.assertEqual(worker._in_flight_images, {})
        self.assertTrue(self.store.is_card_closed("page-1"))

    def test_agy_acp_probe_parses_initialize_response(self):
        class FakeProc:
            def __init__(self, out):
                self._out = out
            def communicate(self, payload, timeout=10):
                self.sent = json.loads(payload)
                return self._out, b""
            def kill(self):
                pass
            def wait(self):
                pass

        yes = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"agentCapabilities": {"promptCapabilities": {"image": True}}}}).encode() + b"\n"
        no = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"agentCapabilities": {"promptCapabilities": {"image": False}}}}).encode() + b"\n"
        with patch("subprocess.Popen", return_value=FakeProc(yes)):
            self.assertEqual(agy.acp_supports_images({"command": "/bin/agy"}), (True, ""))
        with patch("subprocess.Popen", return_value=FakeProc(no)):
            ok, reason = agy.acp_supports_images({"command": "/bin/agy"})
            self.assertFalse(ok)
            self.assertIn("未声明图片输入能力", reason)
