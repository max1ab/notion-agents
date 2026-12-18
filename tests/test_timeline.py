import copy
import json
import tempfile
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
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
    TIMELINE_RECONCILE_DELAYS,
    TimelineReconcilePending,
    TimelineWriteUncertain,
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
        self._edit_seq = 0
        self.patch_calls = []
        self.fail_next_append_before_write = False
        self.fail_next_append_after_write = False
        self.fail_next_block_update_before_write = False
        self.fail_next_block_update_after_write = False
        if initial_body_blocks:
            self._append_raw(p["id"], initial_body_blocks)

    def _next_edited_time(self):
        self._edit_seq += 1
        return f"2026-12-16T04:00:{self._edit_seq:02d}.000Z"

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
            "last_edited_time": self._next_edited_time(),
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
            self.block_index[parent_id]["last_edited_time"] = self._next_edited_time()
        return created

    def trash_block(self, block_id, parent_id=None):
        self.block_index[block_id]["in_trash"] = True
        if parent_id and parent_id in self.block_index:
            self.block_index[parent_id]["last_edited_time"] = self._next_edited_time()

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
            if self.fail_next_append_before_write:
                self.fail_next_append_before_write = False
                raise NotionError(f"Notion PATCH {path}: 网络错误或响应不确定")
            created = self._append_raw(block_id, body["children"])
            self.patch_calls.append((path, copy.deepcopy(body)))
            if self.fail_next_append_after_write:
                self.fail_next_append_after_write = False
                raise NotionError(f"Notion PATCH {path}: 网络错误或响应不确定")
            return {"results": created}
        if method == "PATCH" and path.startswith("blocks/") and "/children" not in path:
            block_id = path.split("/")[1]
            if block_id not in self.block_index or self.block_index[block_id].get("in_trash"):
                raise NotionRequestRejected(f"Notion PATCH {path}: HTTP 404")
            if self.fail_next_block_update_before_write:
                self.fail_next_block_update_before_write = False
                raise NotionError(f"Notion PATCH {path}: 网络错误或响应不确定")
            blk = self.block_index[block_id]
            kind = blk["type"]
            blk[kind] = copy.deepcopy(body[kind])
            blk["last_edited_time"] = self._next_edited_time()
            self.patch_calls.append((path, copy.deepcopy(body)))
            if self.fail_next_block_update_after_write:
                self.fail_next_block_update_after_write = False
                raise NotionError(f"Notion PATCH {path}: 网络错误或响应不确定")
            return copy.deepcopy(blk)
        if method == "DELETE" and path.startswith("blocks/"):
            block_id = path.split("/")[1]
            if block_id not in self.block_index or self.block_index[block_id].get("in_trash"):
                raise NotionRequestRejected(f"Notion DELETE {path}: HTTP 404")
            self.block_index[block_id]["in_trash"] = True
            return copy.deepcopy(self.block_index[block_id])
        raise AssertionError(f"Unexpected request: {method} {path}")

    children = Notion.children
    body = Notion.body
    append_blocks = Notion.append_blocks
    timeline_author_id = Notion.timeline_author_id
    is_timeline_section = Notion.is_timeline_section
    is_workflow_history_section = Notion.is_workflow_history_section
    is_workflow_waiting_block = Notion.is_workflow_waiting_block
    ensure_timeline_section = Notion.ensure_timeline_section
    ensure_workflow_history_section = Notion.ensure_workflow_history_section
    update_block = Notion.update_block
    sync_workflow_history_entry = Notion.sync_workflow_history_entry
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

    async def test_empty_section_timeout_not_applied_waits_backoff_then_retries_without_duplicate(self):
        async def runner(config, run, store):
            self.calls += 1
            run.update(exit_code=0, protocol_success=True, session_id="codex-1",
                       answer='首轮正文内容。\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}')

        clock = [datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc)]

        def advance(seconds):
            clock[0] = clock[0] + timedelta(seconds=seconds)

        with patch("notion_agent.notion.utc_now", side_effect=lambda: clock[0]):
            # Create empty 「对话记录」 section first, then simulate timeout before entry write takes effect.
            section = self.notion.ensure_timeline_section("page-1")
            self.assertEqual(self.notion.live_children(section), [])
            self.notion.fail_next_append_before_write = True
            await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(self.calls, 1)
            self.assertEqual(self.notion.live_children(section), [])
            self.assertEqual(self.store.all()[0]["phase"], "delivering")
            self.assertEqual(value(self.notion.p, "状态"), "执行中")

            # First empty read-back must NOT immediately re-write (could still be delayed-visible remotely).
            patches_before = len(self.notion.patch_calls)
            self.restart()
            await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(len(self.notion.patch_calls), patches_before)
            self.assertEqual(self.store.all()[0]["phase"], "delivering")
            self.assertEqual(self.store.all()[0]["delivery_retry_stage"], "核对对话记录回写")
            self.assertIn("TimelineReconcilePending", self.store.all()[0]["delivery_error"])

            # Early poll before backoff elapses does not re-write and does not consume a check.
            advance(5)
            await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(len(self.notion.patch_calls), patches_before)
            self.assertEqual(self.store.all()[0]["timeline_delivery"]["entry_reconcile"]["reconcile_checks"], 1)

            # Complete the remaining bounded backoff checks while remote remains empty.
            advance(10)  # +15s total -> check #2
            await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(len(self.notion.patch_calls), patches_before)
            self.assertEqual(self.store.all()[0]["timeline_delivery"]["entry_reconcile"]["reconcile_checks"], 2)

            advance(30)  # +30s -> check #3
            await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(len(self.notion.patch_calls), patches_before)
            self.assertEqual(self.store.all()[0]["timeline_delivery"]["entry_reconcile"]["reconcile_checks"], 3)

            # After all bounded backoff checks confirm empty & unchanged section, safely re-writes once!
            advance(60)  # +60s -> final check confirms not applied and retries once
            self.restart()
            await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(self.calls, 1)
            self.assertEqual(self.store.all()[0]["phase"], "complete")
            self.assertEqual(value(self.notion.p, "状态"), "待我验收")
            reply, = self.entries()
            self.assertEqual([text_of(b["paragraph"]["rich_text"]) for b in self.notion.live_children(reply["id"])[1:]],
                             ["首轮正文内容。"])

            # Follow-up comment: user entry writes cleanly, agent entry times out before applying -> backoff then safe retry.
            self.incoming("@codex 再补一行说明", id="c-followup")
            real_request = self.notion.request
            section_patches = 0

            def fail_agent_entry_once(method, path, body=None):
                nonlocal section_patches
                if method == "PATCH" and path == f"blocks/{section}/children":
                    section_patches += 1
                    if section_patches == 2:  # 1st is user entry, 2nd is agent entry
                        raise NotionError(f"Notion PATCH {path}: 网络错误或响应不确定")
                return real_request(method, path, body)

            with patch.object(self.notion, "request", side_effect=fail_agent_entry_once):
                await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(self.calls, 2)
            self.assertEqual(self.store.latest("page-1")["phase"], "delivering")
            self.assertEqual([text_of(b["heading_4"]["rich_text"]) for b in self.entries()], ["Codex", "用户"])

            for delay in (0, *TIMELINE_RECONCILE_DELAYS):
                if delay:
                    advance(delay)
                self.restart()
                await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(self.calls, 2)
            self.assertEqual(self.store.latest("page-1")["phase"], "complete")
            self.assertEqual(value(self.notion.p, "状态"), "待我验收")
            self.assertEqual([text_of(b["heading_4"]["rich_text"]) for b in self.entries()], ["Codex", "用户", "Codex"])

    async def test_delayed_remote_visibility_reuses_entry_without_duplication(self):
        async def runner(config, run, store):
            self.calls += 1
            run.update(exit_code=0, protocol_success=True, session_id="codex-1",
                       answer='延迟可见正文。\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}')

        clock = [datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc)]
        delayed_payload = []
        section = self.notion.ensure_timeline_section("page-1")
        real_request = self.notion.request

        def capture_delayed_write(method, path, body=None):
            if method == "PATCH" and path == f"blocks/{section}/children" and not delayed_payload:
                delayed_payload.append(copy.deepcopy(body["children"]))
                raise NotionError(f"Notion PATCH {path}: 网络错误或响应不确定")
            return real_request(method, path, body)

        with patch("notion_agent.notion.utc_now", side_effect=lambda: clock[0]):
            with patch.object(self.notion, "request", side_effect=capture_delayed_write):
                await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(self.notion.live_children(section), [])
            self.assertEqual(len(delayed_payload), 1)
            patches_before = len(self.notion.patch_calls)

            # Check #1 (immediate) and Check #2 (+15s): still invisible remotely -> must NOT duplicate!
            await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(len(self.notion.patch_calls), patches_before)
            clock[0] += timedelta(seconds=TIMELINE_RECONCILE_DELAYS[0])
            self.restart()
            await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(len(self.notion.patch_calls), patches_before)
            self.assertEqual(self.store.all()[0]["phase"], "delivering")

            # Delayed remote commit becomes visible before Check #3 (+30s)!
            self.notion._append_raw(section, delayed_payload[0])
            clock[0] += timedelta(seconds=TIMELINE_RECONCILE_DELAYS[1])
            self.restart()
            await Worker(self.config, self.notion, self.store, runner).scan()

            self.assertEqual(self.calls, 1)
            self.assertEqual(self.store.all()[0]["phase"], "complete")
            self.assertEqual(value(self.notion.p, "状态"), "待我验收")
            reply, = self.entries()
            self.assertEqual([text_of(b["paragraph"]["rich_text"]) for b in self.notion.live_children(reply["id"])[1:]],
                             ["延迟可见正文。"])

    def test_nested_batch_waits_for_delayed_children_before_retry(self):
        self.notion = RemoteTimelineNotion(page())
        blocks = markdown_to_blocks("- parent")
        blocks[0]["_children"] = markdown_to_blocks("- child\n  - leaf")
        operation = {}
        delayed = []
        request = self.notion.request

        def delay_child(method, path, body=None):
            if method == "PATCH" and path != "blocks/page-1/children" and not delayed:
                delayed.append((path.split("/")[1], body["children"]))
                raise NotionError("timeout")
            return request(method, path, body)

        def write():
            self.notion.append_blocks("page-1", blocks, resume=True, operation=operation, persist=lambda: None)

        with patch.object(self.notion, "request", side_effect=delay_child):
            with self.assertRaisesRegex(NotionError, "timeout"):
                write()
        with self.assertRaises(TimelineReconcilePending):
            write()
        parent_id, children = delayed[0]
        self.notion._append_raw(parent_id, children)
        operation["body_attempt"]["next_check_at"] = None
        write()
        self.assertEqual(len(self.notion.live_children(parent_id)), 1)
        self.assertNotIn("body_attempt", operation)

    async def test_delayed_visibility_for_section_and_body_batches_without_duplication(self):
        paragraphs = [f"段落 {i}" for i in range(60)]

        async def runner(config, run, store):
            self.calls += 1
            verdict = json.dumps({"task_outcome": "ready_for_review", "tests": "通过", "limitations": ""})
            run.update(exit_code=0, protocol_success=True, session_id="codex-1",
                       answer="\n\n".join(paragraphs) + "\n\n" + verdict)

        clock = [datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc)]
        delayed_section = []
        delayed_body = []
        real_request = self.notion.request

        def delay_section_and_body(method, path, body=None):
            if method == "PATCH" and path == "blocks/page-1/children" and not delayed_section:
                delayed_section.append(copy.deepcopy(body["children"]))
                raise NotionError(f"Notion PATCH {path}: 网络错误或响应不确定")
            if (method == "PATCH" and path.endswith("/children")
                    and path != "blocks/page-1/children"
                    and len(body["children"]) == 50 and not delayed_body):
                delayed_body.append((path.split("/")[1], copy.deepcopy(body["children"])))
                raise NotionError(f"Notion PATCH {path}: 网络错误或响应不确定")
            return real_request(method, path, body)

        with patch("notion_agent.notion.utc_now", side_effect=lambda: clock[0]):
            # 1) Section creation times out and is initially invisible.
            with patch.object(self.notion, "request", side_effect=delay_section_and_body):
                await Worker(self.config, self.notion, self.store, runner).scan()
                self.assertEqual(len(delayed_section), 1)
                self.assertFalse([b for b in self.notion.live_children("page-1") if b["type"] == "heading_2"])

                # First read-back sees no section -> defers without creating a second section.
                await Worker(self.config, self.notion, self.store, runner).scan()
                self.assertFalse([b for b in self.notion.live_children("page-1") if b["type"] == "heading_2"])

                # Section becomes visible before Check #2 -> reuses it, creates entry, then batch 1 body times out!
                self.notion._append_raw("page-1", delayed_section[0])
                clock[0] += timedelta(seconds=TIMELINE_RECONCILE_DELAYS[0])
                await Worker(self.config, self.notion, self.store, runner).scan()
                self.assertEqual(len(delayed_body), 1)
                self.assertEqual(len([b for b in self.notion.live_children("page-1") if b["type"] == "heading_2"]), 1)

                # First body read-back sees only meta (len 1) -> defers without duplicating batch 1!
                entry_id, batch_blocks = delayed_body[0]
                await Worker(self.config, self.notion, self.store, runner).scan()
                self.assertEqual(len(self.notion.live_children(entry_id)), 1)

                # Batch 1 becomes visible before Check #2 -> reuses batch 1 and appends only remaining 10 paragraphs!
                self.notion._append_raw(entry_id, batch_blocks)
                clock[0] += timedelta(seconds=TIMELINE_RECONCILE_DELAYS[0])
                self.restart()
                await Worker(self.config, self.notion, self.store, runner).scan()

            self.assertEqual(self.store.all()[0]["phase"], "complete")
            self.assertEqual(value(self.notion.p, "状态"), "待我验收")
            reply, = self.entries()
            self.assertEqual([text_of(b["paragraph"]["rich_text"]) for b in self.notion.live_children(reply["id"])[1:]],
                             paragraphs)

    async def test_repeated_timeout_exhausting_backoff_and_retry_hands_off_to_manual_preserving_scene(self):
        async def runner(config, run, store):
            self.calls += 1
            run.update(exit_code=0, protocol_success=True, session_id="codex-1",
                       answer='正文内容。\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}')

        clock = [datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc)]
        section = self.notion.ensure_timeline_section("page-1")
        real_request = self.notion.request
        write_attempts = 0

        def always_timeout_entry_create(method, path, body=None):
            nonlocal write_attempts
            if method == "PATCH" and path == f"blocks/{section}/children":
                write_attempts += 1
                raise NotionError(f"Notion PATCH {path}: 网络错误或响应不确定")
            return real_request(method, path, body)

        with patch("notion_agent.notion.utc_now", side_effect=lambda: clock[0]), \
                patch.object(self.notion, "request", side_effect=always_timeout_entry_create):
            # Attempt 1 times out.
            await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(write_attempts, 1)

            # Bounded backoff checks for Attempt 1 -> final check triggers Attempt 2 (which also times out).
            for delay in (0, *TIMELINE_RECONCILE_DELAYS):
                clock[0] += timedelta(seconds=delay)
                await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(write_attempts, 2)
            self.assertEqual(self.store.all()[0]["phase"], "delivering")

            # Bounded backoff checks for Attempt 2 -> exhaustion hands off to 需处理 + hold!
            for delay in (0, *TIMELINE_RECONCILE_DELAYS):
                clock[0] += timedelta(seconds=delay)
                await Worker(self.config, self.notion, self.store, runner).scan()

            run = self.store.all()[0]
            self.assertEqual(write_attempts, 2)
            self.assertEqual(run["phase"], "hold")
            self.assertIn("TimelineWriteUncertain", run["delivery_error"])
            self.assertTrue(run.get("timeline_uncertain"))
            # Scene is preserved for operator inspection.
            self.assertIn("entry_baseline", run["timeline_delivery"])
            self.assertIn("entry_reconcile", run["timeline_delivery"])
            self.assertEqual(value(self.notion.p, "状态"), "需处理")
            self.assertIn("人工处理", value(self.notion.p, "运行摘要"))

            # Further scans never retry or create duplicates.
            clock[0] += timedelta(seconds=300)
            await Worker(self.config, self.notion, self.store, runner).scan()
            self.assertEqual(write_attempts, 2)
            self.assertEqual(self.notion.live_children(section), [])

    async def test_timeout_applied_and_deleted_remotely_hands_off_to_manual(self):
        async def runner(config, run, store):
            self.calls += 1
            run.update(exit_code=0, protocol_success=True, session_id="codex-1",
                       answer='正文内容。\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}')

        section = self.notion.ensure_timeline_section("page-1")
        self.notion.fail_next_append_after_write = True
        await Worker(self.config, self.notion, self.store, runner).scan()
        created, = self.notion.live_children(section)
        # Simulate someone deleting the newly written reply block before retry (section last_edited_time changes!).
        self.notion.trash_block(created["id"], parent_id=section)
        self.assertEqual(self.notion.live_children(section), [])

        self.restart()
        await Worker(self.config, self.notion, self.store, runner).scan()
        run = self.store.all()[0]
        self.assertEqual(run["phase"], "hold")
        self.assertIn("TimelineWriteUncertain", run["delivery_error"])
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertIn("人工处理", value(self.notion.p, "运行摘要"))
        self.assertEqual(self.notion.live_children(section), [])

        # Subsequent scans do not retry or create duplicate entries.
        patches_before = len(self.notion.patch_calls)
        await Worker(self.config, self.notion, self.store, runner).scan()
        self.assertEqual(len(self.notion.patch_calls), patches_before)
        self.assertEqual(self.calls, 1)

    async def test_uncertain_unexpected_block_and_transient_handoff_retry(self):
        async def runner(config, run, store):
            self.calls += 1
            run.update(exit_code=0, protocol_success=True, session_id="codex-1",
                       answer='正文内容。\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}')

        section = self.notion.ensure_timeline_section("page-1")
        self.notion.fail_next_append_before_write = True
        await Worker(self.config, self.notion, self.store, runner).scan()
        # Simulate an unexpected / partial block appearing in 「对话记录」 during the uncertain window.
        self.notion._append_raw(section, [
            {"type": "heading_4", "heading_4": {"rich_text": rich("Codex"), "is_toggleable": True, "color": "default"}},
        ])

        # First handoff attempt fails transiently when updating Notion status -> must finish handoff on next scan without re-appending.
        real_update = self.notion.update
        fail_update = {"flag": True}

        def flaky_update(page_id, **kwargs):
            if fail_update["flag"] and kwargs.get("status") == "需处理":
                fail_update["flag"] = False
                raise NotionError("transient update failure")
            return real_update(page_id, **kwargs)

        with patch.object(self.notion, "update", side_effect=flaky_update):
            await Worker(self.config, self.notion, self.store, runner).scan()
        run = self.store.all()[0]
        self.assertEqual(run["phase"], "delivering")
        self.assertTrue(run.get("timeline_uncertain"))

        patches_before = len(self.notion.patch_calls)
        self.restart()
        await Worker(self.config, self.notion, self.store, runner).scan()
        run = self.store.all()[0]
        self.assertEqual(run["phase"], "hold")
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertIn("人工处理", value(self.notion.p, "运行摘要"))
        self.assertEqual(len(self.notion.patch_calls), patches_before)
        self.assertEqual(len(self.notion.live_children(section)), 1)

    async def test_duplicate_matching_toggles_and_mismatched_children_hand_off_to_manual(self):
        async def runner(config, run, store):
            self.calls += 1
            run.update(exit_code=0, protocol_success=True, session_id="codex-1",
                       answer='第一段\n\n第二段\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}')

        # Case A: Two matching new reply toggles appear -> TimelineWriteUncertain -> hold + 需处理.
        section = self.notion.ensure_timeline_section("page-1")
        self.notion.fail_next_append_after_write = True
        await Worker(self.config, self.notion, self.store, runner).scan()
        first, = self.notion.live_children(section)
        first_meta = self.notion.live_children(first["id"])[0]
        self.notion._append_raw(section, [{
            "type": "heading_4",
            "heading_4": {
                "rich_text": copy.deepcopy(first["heading_4"]["rich_text"]),
                "is_toggleable": True,
                "color": "default",
                "children": [{
                    "type": "paragraph",
                    "paragraph": copy.deepcopy(first_meta["paragraph"]),
                }],
            },
        }])
        await Worker(self.config, self.notion, self.store, runner).scan()
        self.assertEqual(self.store.all()[0]["phase"], "hold")
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertIn("多条匹配", value(self.notion.p, "运行摘要"))

        # Case B: Matched entry_id has diverged child block -> TimelineWriteUncertain -> hold + 需处理.
        self.notion = RemoteTimelineNotion(page(), self.initial_blocks)
        self.store.db.close()
        self.store = Store(self.root / "state-b")
        section = self.notion.ensure_timeline_section("page-1")
        self.notion.fail_next_append_after_write = True
        await Worker(self.config, self.notion, self.store, runner).scan()
        entry, = self.notion.live_children(section)
        self.notion._append_raw(entry["id"], [
            {"type": "paragraph", "paragraph": {"rich_text": rich("人工改写的不同段落")}},
        ])
        await Worker(self.config, self.notion, self.store, runner).scan()
        self.assertEqual(self.store.all()[0]["phase"], "hold")
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertIn("不一致", value(self.notion.p, "运行摘要"))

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

    def test_simulated_http_timeout_recovers_safely_and_never_duplicates(self):
        """End-to-end test through real Notion.request with simulated urlopen TimeoutError."""
        client = Notion("secret-token", "ds-1")
        remote = RemoteTimelineNotion(page(), self.initial_blocks)
        timeout_mode = {"mode": None}
        delayed_entry = []
        clock = [datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc)]

        class FakeResp:
            def __init__(self, payload):
                self._raw = json.dumps(payload).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return self._raw

        def fake_urlopen(req, timeout=30):
            method = req.get_method()
            path = req.full_url.removeprefix("https://api.notion.com/v1/")
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            if method == "PATCH" and path.endswith("/children") and timeout_mode["mode"] == "before_write":
                timeout_mode["mode"] = None
                raise TimeoutError("timed out before remote apply")
            if method == "PATCH" and path.endswith("/children") and timeout_mode["mode"] == "delayed_write":
                timeout_mode["mode"] = None
                delayed_entry.append((path.split("/")[1], copy.deepcopy(body["children"])))
                raise TimeoutError("timed out while remote commit is delayed")
            result = remote.request(method, path, body)
            if method == "PATCH" and path.endswith("/children") and timeout_mode["mode"] == "after_write":
                timeout_mode["mode"] = None
                raise TimeoutError("timed out after remote apply")
            return FakeResp(result)

        with patch.object(urllib.request, "urlopen", side_effect=fake_urlopen), \
                patch("notion_agent.notion.utc_now", side_effect=lambda: clock[0]), \
                patch("notion_agent.notion.time.sleep"):
            # 1) Create empty section, timeout BEFORE write applies -> bounded backoff confirms empty, then writes once.
            section_id = client.ensure_timeline_section("page-1")
            op1 = {}
            timeout_mode["mode"] = "before_write"
            with self.assertRaises(NotionError):
                client.append_timeline_entry(section_id, "Codex", "2026-12-16 12:30 · 首轮交付", "内容一", op1, lambda: None)
            self.assertEqual(remote.live_children(section_id), [])
            for delay in TIMELINE_RECONCILE_DELAYS:
                with self.assertRaises(TimelineReconcilePending):
                    client.append_timeline_entry(section_id, "Codex", "2026-12-16 12:30 · 首轮交付", "内容一", op1, lambda: None)
                self.assertEqual(remote.live_children(section_id), [])
                clock[0] += timedelta(seconds=delay)
            client.append_timeline_entry(section_id, "Codex", "2026-12-16 12:30 · 首轮交付", "内容一", op1, lambda: None)
            self.assertTrue(op1["written"])
            self.assertEqual(len(remote.live_children(section_id)), 1)

            # 2) Second entry: timeout with DELAYED remote visibility -> first read-back defers, second reuses without duplicate.
            op2 = {}
            timeout_mode["mode"] = "delayed_write"
            with self.assertRaises(NotionError):
                client.append_timeline_entry(section_id, "Codex", "2026-12-16 12:31 · 续聊回复", "内容二", op2, lambda: None)
            with self.assertRaises(TimelineReconcilePending):
                client.append_timeline_entry(section_id, "Codex", "2026-12-16 12:31 · 续聊回复", "内容二", op2, lambda: None)
            self.assertEqual(len(remote.live_children(section_id)), 1)
            parent_id, pending_blocks = delayed_entry.pop()
            remote._append_raw(parent_id, pending_blocks)
            clock[0] += timedelta(seconds=TIMELINE_RECONCILE_DELAYS[0])
            client.append_timeline_entry(section_id, "Codex", "2026-12-16 12:31 · 续聊回复", "内容二", op2, lambda: None)
            self.assertTrue(op2["written"])
            entries = remote.live_children(section_id)
            self.assertEqual(len(entries), 2)
            self.assertEqual([text_of(b["paragraph"]["rich_text"]) for b in remote.live_children(entries[1]["id"])[1:]],
                             ["内容二"])

            # 3) Third entry: timeout AFTER write applies (receipt lost) -> immediate Check #1 reuses without duplicate.
            op3 = {}
            timeout_mode["mode"] = "after_write"
            with self.assertRaises(NotionError):
                client.append_timeline_entry(section_id, "Codex", "2026-12-16 12:32 · 续聊回复", "内容三", op3, lambda: None)
            self.assertEqual(len(remote.live_children(section_id)), 3)
            client.append_timeline_entry(section_id, "Codex", "2026-12-16 12:32 · 续聊回复", "内容三", op3, lambda: None)
            self.assertTrue(op3["written"])
            self.assertEqual(len(remote.live_children(section_id)), 3)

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
