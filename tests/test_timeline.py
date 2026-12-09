import copy
import json
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from notion_agent.config import initial, load, save
from notion_agent.markdown import (
    TIMELINE_SECTION_TITLE,
    markdown_to_blocks,
    parse_inline,
)
from notion_agent.notion import (
    Notion,
    NotionError,
    NotionRequestRejected,
    rich,
    text_of,
    value,
)
from notion_agent.store import Store
from notion_agent.worker import Worker
from tests.test_worker import FakeNotion, page


class RemoteTimelineNotion(FakeNotion):
    """Runs real Notion timeline & body methods against an in-memory Notion 2026-03-11 Blocks API."""

    def __init__(self, p, initial_body_blocks=None):
        super().__init__(p)
        self.block_index = {}
        self.children_map = {p["id"]: []}
        self._seq = 0
        self.patch_calls = []
        self.fail_next_append_after_write = False
        if initial_body_blocks:
            self._append_raw(p["id"], initial_body_blocks)

    def _new_block(self, raw):
        self._seq += 1
        bid = f"remote-blk-{self._seq}"
        kind = raw["type"]
        data = copy.deepcopy(raw[kind])
        inline_kids = data.pop("children", None)
        blk = {
            "object": "block",
            "id": bid,
            "type": kind,
            "created_by": {"id": "bot-1"},
            kind: data,
            "has_children": bool(inline_kids),
            "in_trash": False,
        }
        self.block_index[bid] = blk
        self.children_map[bid] = []
        if inline_kids:
            self._append_raw(bid, inline_kids)
        return blk

    def _append_raw(self, parent_id, children):
        created = []
        bucket = self.children_map.setdefault(parent_id, [])
        for raw in children:
            blk = self._new_block(raw)
            bucket.append(blk)
            created.append(copy.deepcopy(blk))
        if parent_id in self.block_index and created:
            self.block_index[parent_id]["has_children"] = True
        return created

    def request(self, method, path, body=None):
        if method == "GET" and path == "users/me":
            return {"id": "bot-1"}
        if method == "GET" and path.startswith("blocks/") and "/children" in path:
            block_id = path.split("/")[1]
            items = [copy.deepcopy(b) for b in self.children_map.get(block_id, []) if not b.get("in_trash")]
            return {"results": items, "has_more": False}
        if method == "PATCH" and path.startswith("blocks/") and path.endswith("/children"):
            block_id = path.split("/")[1]
            if block_id != self.p["id"] and (block_id not in self.block_index or self.block_index[block_id].get("in_trash")):
                raise NotionRequestRejected(f"Notion PATCH {path}: HTTP 404")
            created = self._append_raw(block_id, body["children"])
            self.patch_calls.append((path, copy.deepcopy(body)))
            if self.fail_next_append_after_write:
                self.fail_next_append_after_write = False
                raise NotionError(f"Notion PATCH {path}: 网络错误或响应不确定")
            return {"results": created}
        raise AssertionError(f"Unexpected request: {method} {path}")

    children = Notion.children
    body = Notion.body
    append_blocks = Notion.append_blocks
    timeline_author_id = Notion.timeline_author_id
    is_timeline_section = Notion.is_timeline_section
    ensure_timeline_section = Notion.ensure_timeline_section
    append_timeline_entry = Notion.append_timeline_entry

    def live_children(self, parent_id=None):
        pid = parent_id or self.p["id"]
        return [b for b in self.children_map.get(pid, []) if not b.get("in_trash")]


class MarkdownTests(unittest.TestCase):
    def test_markdown_to_blocks_covers_rich_markdown_and_safe_defaults(self):
        md = """## 概要

第一段含 **加粗**、*斜体*、`行内代码`、~~删除~~、[外链](https://example.com/doc) 和 [本地](file:///tmp/a.py)。

> 引用说明第一行
> 引用说明第二行

- 顶层条目
  - 嵌套子条目
- [x] 已完成项
- [ ] 待确认项

1. 第一步
2. 第二步

| 场景 | 结果 |
| --- | --- |
| 含转义 \\| 竖线 | **通过** |
| 短行 |

```py
print("hello")
```

```unknownlang
raw line
```

---
"""
        blocks = markdown_to_blocks(md)
        types = [b["type"] for b in blocks]
        self.assertEqual(
            types,
            [
                "heading_4",
                "paragraph",
                "quote",
                "bulleted_list_item",
                "to_do",
                "to_do",
                "numbered_list_item",
                "numbered_list_item",
                "table",
                "code",
                "code",
                "divider",
            ],
        )
        # Heading inside reply is non-toggleable heading_4
        self.assertFalse(blocks[0]["heading_4"]["is_toggleable"])
        self.assertEqual(text_of(blocks[0]["heading_4"]["rich_text"]), "概要")
        # Inline formatting + URL safety
        rt = blocks[1]["paragraph"]["rich_text"]
        self.assertTrue(any(x["annotations"]["bold"] and x["text"]["content"] == "加粗" for x in rt))
        self.assertTrue(any(x["annotations"]["italic"] and x["text"]["content"] == "斜体" for x in rt))
        self.assertTrue(any(x["annotations"]["code"] and x["text"]["content"] == "行内代码" for x in rt))
        self.assertTrue(any(x["annotations"]["strikethrough"] and x["text"]["content"] == "删除" for x in rt))
        self.assertTrue(any(x["text"].get("link") == {"url": "https://example.com/doc"} for x in rt))
        # Local file:// URL must NOT be attached as Notion link
        local_item = next(x for x in rt if x["text"]["content"] == "本地")
        self.assertNotIn("link", local_item["text"])
        # Nested list item
        self.assertEqual(len(blocks[3]["_children"]), 1)
        self.assertEqual(text_of(blocks[3]["_children"][0]["bulleted_list_item"]["rich_text"]), "嵌套子条目")
        # Checklists
        self.assertTrue(blocks[4]["to_do"]["checked"])
        self.assertFalse(blocks[5]["to_do"]["checked"])
        # Table normalized to 2 columns with escaped pipe preserved
        table_rows = blocks[8]["table"]["children"]
        self.assertEqual(blocks[8]["table"]["table_width"], 2)
        self.assertEqual(len(table_rows), 3)
        self.assertEqual(text_of(table_rows[1]["table_row"]["cells"][0]), "含转义 | 竖线")
        self.assertEqual(len(table_rows[2]["table_row"]["cells"]), 2)
        # Code languages normalized safely
        self.assertEqual(blocks[9]["code"]["language"], "python")
        self.assertEqual(blocks[10]["code"]["language"], "plain text")

    def test_inline_long_text_splits_within_notion_limit(self):
        long_text = "a" * 4000
        items = parse_inline(long_text)
        self.assertEqual("".join(x["text"]["content"] for x in items), long_text)
        self.assertTrue(all(len(x["text"]["content"]) <= 1800 for x in items))


class TimelineWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.path = self.root / "config.toml"
        data = initial()
        data.update(machine_id="test-machine", state_dir=str(self.root / "state"))
        data["agents"]["Codex"]["command"] = "/usr/bin/true"
        data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
        data["agents"]["Claude Code"]["enabled"] = True
        data["projects"] = {"demo": {"path": str(self.root)}}
        save(data, self.path)
        self.config = load(self.path)
        self.store = Store(self.config.state_dir)
        self.initial_blocks = [
            {"type": "heading_4", "heading_4": {"rich_text": rich("任务背景"), "is_toggleable": False, "color": "default"}},
            {"type": "paragraph", "paragraph": {"rich_text": rich("导出 CSV 并兼容 Excel。")}},
        ]
        self.notion = RemoteTimelineNotion(page(), self.initial_blocks)
        self.calls = 0

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def restart(self):
        self.store.db.close()
        self.store = Store(self.config.state_dir)

    def incoming(self, text, id="human-1", created="2099-01-01T06:42:00Z"):
        comment = {
            "id": id,
            "discussion_id": "human-thread",
            "created_time": created,
            "created_by": {"id": "user-1", "type": "person"},
            "rich_text": [{"plain_text": text}],
        }
        self.notion.incoming_comments = [*getattr(self.notion, "incoming_comments", []), comment]
        return comment

    def entries(self):
        section = self.notion.ensure_timeline_section("page-1")
        return self.notion.live_children(section)

    async def test_body_skips_only_the_service_section(self):
        heading = {"type": "heading_2", "heading_2": {
            "rich_text": rich(TIMELINE_SECTION_TITLE), "is_toggleable": True,
            "children": [{"type": "paragraph", "paragraph": {"rich_text": rich("用户的同名标题内容")}}],
        }}
        manual = self.notion._append_raw("page-1", [heading])[0]
        self.notion.block_index[manual["id"]]["created_by"] = {"id": "user-1"}
        section = self.notion.ensure_timeline_section("page-1")
        self.assertNotEqual(section, manual["id"])
        self.notion._append_raw(section, [
            {"type": "paragraph", "paragraph": {"rich_text": rich("服务写入的对话")}},
        ])
        self.notion._append_raw("page-1", [
            {"type": "paragraph", "paragraph": {"rich_text": rich("对话区块后追加的需求")}},
        ])
        body = self.notion.body("page-1")
        self.assertIn("任务背景", body)
        self.assertIn("导出 CSV 并兼容 Excel。", body)
        self.assertIn("用户的同名标题内容", body)
        self.assertIn("对话区块后追加的需求", body)
        self.assertNotIn("服务写入的对话", body)

    async def test_multi_turn_replies_are_independent_toggles(self):
        async def runner(config, run, store):
            self.calls += 1
            verdict = json.dumps({"task_outcome": "ready_for_review", "tests": "通过", "limitations": ""})
            if self.calls == 1:
                run.update(exit_code=0, protocol_success=True, session_id="codex-1",
                           answer="首轮结论：\n\n| 用例 | 结果 |\n| --- | --- |\n| 中文 | 通过 |\n\n```py\nprint(1)\n```\n" + verdict)
            elif self.calls == 2:
                run.update(exit_code=0, protocol_success=True, session_id="claude-1",
                           answer="审查意见：建议加 **UTF-8 BOM**。\n" + verdict)
            elif self.calls == 3:
                run.update(exit_code=0, protocol_success=True, session_id="codex-1",
                           answer="Codex 已补 BOM。\n" + verdict)
            else:
                run.update(exit_code=0, protocol_success=True, session_id="claude-1",
                           answer="Claude 复核通过。\n" + verdict)

        worker = Worker(self.config, self.notion, self.store, runner)
        await worker.scan()

        self.assertEqual(self.notion.body("page-1"), "任务背景\n导出 CSV 并兼容 Excel。")
        first, = self.entries()
        self.assertEqual(text_of(first["heading_4"]["rich_text"]), "Codex")
        self.assertTrue(first["heading_4"]["is_toggleable"])
        first_children = copy.deepcopy(self.notion.live_children(first["id"]))
        self.assertIn("首轮交付", text_of(first_children[0]["paragraph"]["rich_text"]))
        self.assertEqual(first_children[0]["paragraph"]["color"], "gray")
        self.assertEqual([b["type"] for b in first_children], ["paragraph", "paragraph", "table", "code"])

        self.incoming("@claude 请审查中文编码", id="c-1")
        await worker.scan()
        old, user, reply = self.entries()
        self.assertEqual(old, first)
        self.assertEqual(self.notion.live_children(old["id"]), first_children)
        self.assertEqual(text_of(user["heading_4"]["rich_text"]), "用户")
        self.assertEqual(user["heading_4"]["color"], "gray_background")
        self.assertIn("@claude 请审查中文编码",
                      text_of(self.notion.live_children(user["id"])[1]["paragraph"]["rich_text"]))
        self.assertEqual(text_of(reply["heading_4"]["rich_text"]), "Claude Code")

        # A comment mentioning two agents appears only once.
        self.incoming("@codex @claude 请修复并复核", id="c-2", created="2099-01-01T06:50:00Z")
        await worker.scan()
        await worker.scan()
        self.assertEqual(self.calls, 4)

        entries = self.entries()
        self.assertEqual([text_of(b["heading_4"]["rich_text"]) for b in entries],
                         ["Codex", "用户", "Claude Code", "用户", "Codex", "Claude Code"])
        self.assertTrue(all(b["heading_4"]["is_toggleable"] for b in entries))
        self.assertEqual(self.notion.body("page-1"), "任务背景\n导出 CSV 并兼容 Excel。")

    async def test_merged_backlog_comments_write_all_user_timeline_entries_once(self):
        async def runner(config, run, store):
            self.calls += 1
            verdict = json.dumps({"task_outcome": "ready_for_review", "tests": "通过", "limitations": ""})
            run.update(exit_code=0, protocol_success=True, session_id=f"{run['agent']}-{self.calls}",
                       answer=f"{run['agent']} 第 {self.calls} 轮完成。\n" + verdict)

        worker = Worker(self.config, self.notion, self.store, runner)
        self.notion.update("page-1", status="草稿")
        self.incoming("@claude 第一条大纲要求", id="c-1", created="2099-01-01T11:14:00Z")
        self.incoming("@claude @codex 第二条补充并交由 codex 复核", id="c-2", created="2099-01-01T11:25:00Z")

        await worker.scan()
        self.assertEqual(self.calls, 1)
        await worker.scan()
        self.assertEqual(self.calls, 2)

        entries = self.entries()
        self.assertEqual([text_of(b["heading_4"]["rich_text"]) for b in entries],
                         ["用户", "用户", "Claude Code", "Codex"])
        self.assertIn("@claude 第一条大纲要求",
                      text_of(self.notion.live_children(entries[0]["id"])[1]["paragraph"]["rich_text"]))
        self.assertIn("@claude @codex 第二条补充并交由 codex 复核",
                      text_of(self.notion.live_children(entries[1]["id"])[1]["paragraph"]["rich_text"]))

    async def test_automatic_handoff_has_no_user_entry(self):
        async def runner(config, run, store):
            self.calls += 1
            verdict = json.dumps({"task_outcome": "ready_for_review", "tests": "通过", "limitations": ""})
            if self.calls == 1:
                run.update(exit_code=0, protocol_success=True, session_id="codex-1",
                           answer="已完成修改。\n@claude 请审查\n" + verdict)
            elif self.calls == 2:
                run.update(exit_code=0, protocol_success=True, session_id="claude-1",
                           answer="有一处细节需改。\n@codex 请补一下\n" + verdict)
            else:
                run.update(exit_code=0, protocol_success=True, session_id="codex-1",
                           answer="已补齐。\n" + verdict)

        worker = Worker(self.config, self.notion, self.store, runner)
        for _ in range(3):
            await worker.scan()
        self.assertEqual(self.calls, 3)

        entries = self.entries()
        self.assertEqual([text_of(b["heading_4"]["rich_text"]) for b in entries], ["Codex", "Claude Code", "Codex"])
        self.assertTrue(all(b["heading_4"]["is_toggleable"] for b in entries))
        for entry, label in zip(entries[1:], ("自动派单", "自动续跑")):
            meta = self.notion.live_children(entry["id"])[0]
            self.assertIn(label, text_of(meta["paragraph"]["rich_text"]))

    async def test_lost_agent_timeline_response_reconciles_without_duplication(self):
        async def runner(config, run, store):
            self.calls += 1
            run.update(exit_code=0, protocol_success=True, session_id="codex-1",
                       answer='正文交付内容。\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}')

        worker = Worker(self.config, self.notion, self.store, runner)
        # Simulate losing the receipt for the reply toggle before the body is appended.
        self.notion.ensure_timeline_section("page-1")
        self.notion.fail_next_append_after_write = True
        await worker.scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "执行中")
        self.assertEqual(self.store.all()[0]["phase"], "delivering")

        added = self.notion._append_raw("page-1", [
            {"type": "paragraph", "paragraph": {"rich_text": rich("人工补充说明")}},
        ])[0]
        self.restart()
        await Worker(self.config, self.notion, self.store, runner).scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(self.store.all()[0]["phase"], "complete")
        reply, = self.entries()
        self.assertEqual(len(self.notion.live_children(reply["id"])), 2)
        self.assertIn(added, self.notion.live_children("page-1"))
        self.assertIn("人工补充说明", self.notion.body("page-1"))

    async def test_long_reply_resumes_after_later_batch_fails(self):
        paragraphs = [f"回复段落 {i}" for i in range(65)]

        async def runner(config, run, store):
            self.calls += 1
            verdict = json.dumps({"task_outcome": "ready_for_review", "tests": "通过", "limitations": ""})
            run.update(exit_code=0, protocol_success=True, session_id="codex-1",
                       answer="\n\n".join(paragraphs) + "\n\n" + verdict)

        section = self.notion.ensure_timeline_section("page-1")
        real_request = self.notion.request
        batches = 0

        def fail_later_batch(method, path, body=None):
            nonlocal batches
            if method == "PATCH" and path.endswith("/children") and path.split("/")[1] not in ("page-1", section):
                batches += 1
                if batches == 2:
                    raise NotionRequestRejected("Notion PATCH: HTTP 400")
            return real_request(method, path, body)

        worker = Worker(self.config, self.notion, self.store, runner)
        with patch.object(self.notion, "request", side_effect=fail_later_batch):
            await worker.scan()
        self.assertEqual(self.store.all()[0]["phase"], "delivering")
        reply, = self.entries()
        self.assertEqual(len(self.notion.live_children(reply["id"])), 51)

        self.restart()
        await Worker(self.config, self.notion, self.store, runner).scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.store.all()[0]["phase"], "complete")
        self.assertEqual(self.entries(), [reply])
        self.assertEqual([text_of(b["paragraph"]["rich_text"]) for b in self.notion.live_children(reply["id"])[1:]],
                         paragraphs)

    async def test_section_reused_after_write_response_is_lost(self):
        self.notion.fail_next_append_after_write = True
        with self.assertRaises(NotionError):
            self.notion.ensure_timeline_section("page-1")
        section, = [b for b in self.notion.live_children("page-1") if b["type"] == "heading_2"]
        self.assertEqual(self.notion.ensure_timeline_section("page-1"), section["id"])

    async def test_legacy_conversation_sealed_run_still_delivers_via_comments(self):
        # Pre-seed an already-sealed legacy "conversation" run in SQLite (mid-upgrade scenario)
        self.notion.update("page-1", status="执行中", run_id="legacy-conv")
        legacy_run = {
            "id": "legacy-conv",
            "page_id": "page-1",
            "phase": "delivering",
            "primary": True,
            "agent": "Codex",
            "machine": "test-machine",
            "started_at": "2026-11-30T00:00:00+00:00",
            "ended_at": "2026-11-30T00:01:00+00:00",
            "delivery_format": "conversation",
            "target_status": "待我验收",
            "reply_chunks": ["旧版评论交付正文。"],
            "snapshot": {"project": "demo", "project_type": "select", "agent": "Codex", "title": "测试任务", "body": "x"},
            "project_settings": {"path": str(self.root)},
            "workspace": str(self.root),
        }
        self.store.put(legacy_run)
        await Worker(self.config, self.notion, self.store).scan()
        self.assertEqual(self.store.get("legacy-conv")["phase"], "complete")
        self.assertIn("旧版评论交付正文。", self.notion.comments.values())
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    def test_notion_api_version_is_2026_03_11(self):
        client = Notion("secret-token", "ds-1")
        captured = {}

        class DummyResp:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return b'{"ok": true}'

        def fake_urlopen(req, timeout=30):
            captured["version"] = req.get_header("Notion-version")
            return DummyResp()

        with patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            client.request("GET", "users/me")
        self.assertEqual(captured["version"], "2026-03-11")
