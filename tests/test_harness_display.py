import copy
import json
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from notion_agent.harness import Context
from notion_agent.harness_display import (
    FLOW_STAGE_PROPERTY,
    WORKFLOW_HISTORY_SECTION_TITLE,
    format_stage_duration,
)
from notion_agent.harness_runtime import trust
from notion_agent.notion import (
    Notion,
    NotionError,
    TIMELINE_RECONCILE_DELAYS,
    TimelineReconcilePending,
    rich,
    text_of,
    value,
)
from notion_agent.store import Store
from notion_agent.worker import Worker, prompt_for
from tests import test_worker as fixtures
from tests.test_timeline import RemoteTimelineNotion


class HarnessDisplayTests(unittest.IsolatedAsyncioTestCase):
    tearDown = fixtures.WorkerTests.tearDown
    restart = fixtures.WorkerTests.restart
    incoming = fixtures.WorkerTests.incoming

    def setUp(self):
        fixtures.WorkerTests.setUp(self)
        self.config.agents["agy"] = {"command": "/usr/bin/true", "enabled": True}
        self.notion.p = fixtures.page(agent="agy")
        self.project_settings = self.config.projects["demo"]
        self.project_settings["harness"] = "review"
        self.script = self.root / ".notion-agent/harness.py"
        self.script.parent.mkdir()
        self.decisions = []
        self.prompts = []
        self.claim_stages = []
        self.outcome = "ready_for_review"
        self.fail_next_agent = None
        self.clock = datetime(2026, 12, 18, 6, 10, 0, tzinfo=timezone.utc)
        self.step_minutes = [8, 4, 5, 3, 2, 1]

    def _next_time(self):
        current = self.clock
        return current.isoformat()

    def _advance(self, minutes):
        self.clock += timedelta(minutes=minutes)

    def _local_hhmm(self, dt):
        return dt.astimezone().strftime("%H:%M")

    async def runner(self, config, run, store):
        self.claim_stages.append((run["agent"], value(self.notion.p, FLOW_STAGE_PROPERTY)))
        self.prompts.append(prompt_for(run, agy_enabled=True))
        if self.step_minutes:
            self._advance(self.step_minutes.pop(0))
        if self.fail_next_agent == run["agent"]:
            self.fail_next_agent = None
            run.update(exit_code=1, protocol_success=False, error="CLI 进程崩溃",
                       answer="部分输出")
            return
        verdict = dict(task_outcome=self.outcome, tests="ok", limitations="")
        if run["agent"] == "Codex" and self.decisions:
            verdict["review"] = self.decisions.pop(0)
        run.update(exit_code=0, protocol_success=True, session_id="session-" + run["agent"],
                   answer="本轮反馈 " + run["agent"] + "\n" + json.dumps(verdict))

    async def scan(self, count=1):
        for _ in range(count):
            await Worker(self.config, self.notion, self.store, self.runner).scan()

    def stage(self):
        return value(self.notion.p, FLOW_STAGE_PROPERTY)

    def status(self):
        return value(self.notion.p, "状态")

    def history_lines(self):
        return self.notion.workflow_history_lines("page-1")

    def _use_remote_timeline_notion(self):
        initial_blocks = [
            {"type": "paragraph", "paragraph": {"rich_text": rich("请实现需求并补全测试。")}},
        ]
        self.notion = RemoteTimelineNotion(fixtures.page(agent="agy"), initial_blocks)
        self.notion.flow_stage_enabled = True

    def _remote_history_sections(self):
        return [
            blk for blk in self.notion.live_children("page-1")
            if blk["type"] == "heading_2"
            and text_of(blk["heading_2"].get("rich_text", [])) == WORKFLOW_HISTORY_SECTION_TITLE
        ]

    def _remote_history_lines(self):
        sections = self._remote_history_sections()
        if not sections:
            return []
        return [
            text_of(child.get(child["type"], {}).get("rich_text", []))
            for child in self.notion.live_children(sections[0]["id"])
        ]

    async def test_review_full_flow_stage_and_workflow_history_with_restarts(self):
        self._use_remote_timeline_notion()
        self.decisions = ["rejected", "approved"]
        self.step_minutes = [8, 4, 5, 3]
        t0 = self.clock
        t1 = t0 + timedelta(minutes=8)
        t2 = t1 + timedelta(minutes=4)
        t3 = t2 + timedelta(minutes=5)

        with patch("notion_agent.worker.now", side_effect=self._next_time):
            await self.scan()
            self.assertEqual(self.status(), "执行中")
            self.assertEqual(self.stage(), "审查 #1 · Codex")
            self.assertEqual(self._remote_history_lines(), [
                f"{self._local_hhmm(t0)}  完成  开发 · agy · 8m",
                "当前等待  审查 #1 · Codex",
            ])

            # Restart between stages to verify persistence and no duplicate appends.
            self.restart()
            await self.scan()
            self.assertEqual(self.status(), "执行中")
            self.assertEqual(self.stage(), "修复 #1 · agy")
            self.assertEqual(self._remote_history_lines(), [
                f"{self._local_hhmm(t0)}  完成  开发 · agy · 8m",
                f"{self._local_hhmm(t1)}  退回  审查 #1 · Codex · 4m",
                "当前等待  修复 #1 · agy",
            ])

            self.restart()
            await self.scan()
            self.assertEqual(self.status(), "执行中")
            self.assertEqual(self.stage(), "审查 #2 · Codex")
            self.assertEqual(self._remote_history_lines(), [
                f"{self._local_hhmm(t0)}  完成  开发 · agy · 8m",
                f"{self._local_hhmm(t1)}  退回  审查 #1 · Codex · 4m",
                f"{self._local_hhmm(t2)}  完成  修复 #1 · agy · 5m",
                "当前等待  审查 #2 · Codex",
            ])

            self.restart()
            await self.scan(2)
            self.assertEqual(self.status(), "待我验收")
            self.assertEqual(self.stage(), "等待人工验收")

        self.assertEqual(self.claim_stages, [
            ("agy", "开发 · agy"),
            ("Codex", "审查 #1 · Codex"),
            ("agy", "修复 #1 · agy"),
            ("Codex", "审查 #2 · Codex"),
        ])
        self.assertEqual(len(self._remote_history_sections()), 1)
        lines = self._remote_history_lines()
        self.assertEqual(lines, [
            f"{self._local_hhmm(t0)}  完成  开发 · agy · 8m",
            f"{self._local_hhmm(t1)}  退回  审查 #1 · Codex · 4m",
            f"{self._local_hhmm(t2)}  完成  修复 #1 · agy · 5m",
            f"{self._local_hhmm(t3)}  通过  审查 #2 · Codex · 3m",
            "当前等待  等待人工验收",
        ])

        # Assignee on card was never modified.
        self.assertEqual(value(self.notion.p, "执行 Agent"), "agy")

        # History does not duplicate replies or show internal IDs.
        joined_history = "\n".join(lines)
        self.assertNotIn("本轮反馈", joined_history)
        for run in self.store.all():
            self.assertNotIn(run["id"], joined_history)
            self.assertNotIn(run["session_id"], joined_history)
            self.assertNotIn(run["page_id"], joined_history)

        # Reading body skips 「流程历史」, and no prompt ever received workflow history as instructions.
        self.assertEqual(self.notion.body("page-1"), "请实现需求并补全测试。")
        for prompt in self.prompts:
            self.assertNotIn(WORKFLOW_HISTORY_SECTION_TITLE, prompt)
            self.assertNotIn("当前等待", prompt)

    async def test_progress_refresh_preserves_stage_and_assignee(self):
        self.decisions = ["approved"]
        worker = Worker(self.config, self.notion, self.store, self.runner)
        observed = {}

        async def inspect_during_run(config, run, store):
            run["phase"] = "running"
            store.put(run)
            events_path = Path(run["run_dir"]) / "events.jsonl"
            progress_json = json.dumps({
                "type": "notion_progress",
                "percent": 40,
                "remaining_minutes": 8,
                "stage": "正在检查边界条件",
            }, ensure_ascii=False)
            if run["agent"] == "Codex":
                event = {"type": "item.completed", "item": {"type": "agent_message", "text": progress_json}}
            else:
                event = {"event": "step_update", "step_update": {
                    "step_type": "agent_response", "text_delta": progress_json, "state": "DONE"}}
            events_path.write_text(json.dumps(event, ensure_ascii=False) + "\n")
            worker.flush_progress()
            observed[run["agent"]] = (
                value(self.notion.p, "运行摘要"),
                value(self.notion.p, FLOW_STAGE_PROPERTY),
                value(self.notion.p, "执行 Agent"),
            )
            await self.runner(config, run, store)

        worker.runner = inspect_during_run
        await worker.scan()
        await worker.scan()

        self.assertIn("40% · 正在检查边界条件", observed["agy"][0])
        self.assertEqual(observed["agy"][1], "开发 · agy")
        self.assertEqual(observed["agy"][2], "agy")

        self.assertIn("40% · 正在检查边界条件", observed["Codex"][0])
        self.assertEqual(observed["Codex"][1], "审查 #1 · Codex")
        self.assertEqual(observed["Codex"][2], "agy")

    async def test_distinguishes_review_rejection_vs_execution_failure_vs_needs_attention_vs_block(self):
        # 1. Execution failure during review #1 (CLI crash, not a review rejection)
        self.fail_next_agent = "Codex"
        self.step_minutes = [2, 1]
        with patch("notion_agent.worker.now", side_effect=self._next_time):
            await self.scan(2)
        self.assertEqual(self.status(), "需处理")
        self.assertEqual(self.stage(), "审查 #1 · Codex（失败）")
        lines = self.history_lines()
        self.assertEqual(len(lines), 3)
        self.assertIn("  完成  开发 · agy · 2m", lines[0])
        self.assertIn("  失败  审查 #1 · Codex · 1m", lines[1])
        self.assertNotIn("退回", lines[1])
        self.assertEqual(lines[2], "当前等待  等待人工处理")

        # 2. Agent needs_attention on a fresh card
        self.notion.p = fixtures.page(agent="agy")
        self.notion.p["id"] = "page-2"
        self.outcome = "needs_attention"
        self.step_minutes = [3]
        with patch("notion_agent.worker.now", side_effect=self._next_time):
            await self.scan()
        self.assertEqual(value(self.notion.p, FLOW_STAGE_PROPERTY), "开发 · agy（需处理）")
        lines2 = self.notion.workflow_history_lines("page-2")
        self.assertIn("  需处理  开发 · agy · 3m", lines2[0])
        self.assertEqual(lines2[1], "当前等待  等待人工处理")

        # 3. Missing review verdict -> plugin block -> 暂停
        self.notion.p = fixtures.page(agent="agy")
        self.notion.p["id"] = "page-3"
        self.outcome = "ready_for_review"
        self.decisions = []
        self.step_minutes = [2, 2]
        with patch("notion_agent.worker.now", side_effect=self._next_time):
            await self.scan(2)
        self.assertEqual(value(self.notion.p, FLOW_STAGE_PROPERTY), "等待人工处理")
        lines3 = self.notion.workflow_history_lines("page-3")
        self.assertIn("  暂停  审查 #1 · Codex · 2m", lines3[1])
        self.assertEqual(lines3[2], "当前等待  等待人工处理")

    async def test_delivery_retries_and_lost_responses_never_duplicate_workflow_history(self):
        self._use_remote_timeline_notion()
        self.decisions = ["rejected", "approved"]
        self.step_minutes = [8, 4, 5, 3]
        t0 = self.clock
        t1 = t0 + timedelta(minutes=8)

        with patch("notion_agent.worker.now", side_effect=self._next_time):
            # Run 1: lose response AFTER creating 「流程历史」 section -> retry -> lose AFTER appending lines -> retry
            original_ensure = self.notion.ensure_workflow_history_section
            first_section_lost = {"armed": True}

            def lose_after_section(page_id, **kwargs):
                if first_section_lost["armed"]:
                    first_section_lost["armed"] = False
                    self.notion.fail_next_append_after_write = True
                return original_ensure(page_id, **kwargs)

            self.notion.ensure_workflow_history_section = lose_after_section
            await self.scan()
            self.assertEqual(self.store.all()[0]["phase"], "delivering")
            self.assertEqual(len(self._remote_history_sections()), 1)

            # Restart and lose response AFTER appending lines inside 「流程历史」
            self.notion.ensure_workflow_history_section = original_ensure
            self.restart()
            self.notion.fail_next_append_after_write = True
            await self.scan()
            self.assertEqual(self.store.all()[0]["phase"], "delivering")

            # Restart and recover Run 1: read-back reconciles without duplicating
            self.restart()
            Worker(self.config, self.notion, self.store, self.runner).recover()
            self.assertEqual(self.store.all()[0]["phase"], "complete")
            self.assertEqual(len(self._remote_history_sections()), 1)
            self.assertEqual(self._remote_history_lines(), [
                f"{self._local_hhmm(t0)}  完成  开发 · agy · 8m",
                "当前等待  审查 #1 · Codex",
            ])

            # Run 2: lose response AFTER in-place update of trailing waiting block, then AFTER status update
            original_sync = self.notion.sync_workflow_history_entry
            armed_update_loss = {"armed": True}

            def lose_after_update(page_id, entry_line, waiting_line, operation, persist):
                if armed_update_loss["armed"]:
                    armed_update_loss["armed"] = False
                    self.notion.fail_next_block_update_after_write = True
                return original_sync(page_id, entry_line, waiting_line, operation, persist)

            self.notion.sync_workflow_history_entry = lose_after_update
            await self.scan()
            self.assertEqual(self.store.all()[1]["phase"], "delivering")

            self.notion.sync_workflow_history_entry = original_sync
            self.restart()
            # Also simulate failure on status update AFTER history sync succeeded
            real_update = self.notion.update
            armed_status_fail = {"armed": True}

            def fail_status_once(page_id, **kwargs):
                if armed_status_fail["armed"] and kwargs.get("status") == "执行中" and kwargs.get("run_id") is None:
                    armed_status_fail["armed"] = False
                    raise NotionError("status update timeout")
                return real_update(page_id, **kwargs)

            self.notion.update = fail_status_once
            Worker(self.config, self.notion, self.store, self.runner).recover()
            self.assertEqual(self.store.all()[1]["phase"], "delivering")

            self.notion.update = real_update
            self.restart()
            Worker(self.config, self.notion, self.store, self.runner).recover()
            self.assertEqual(self.store.all()[1]["phase"], "complete")
            self.assertEqual(len(self._remote_history_sections()), 1)
            self.assertEqual(self._remote_history_lines(), [
                f"{self._local_hhmm(t0)}  完成  开发 · agy · 8m",
                f"{self._local_hhmm(t1)}  退回  审查 #1 · Codex · 4m",
                "当前等待  修复 #1 · agy",
            ])

    async def test_scaffold_preserves_state_and_displays_stages(self):
        self.notion.p = fixtures.page(agent="Codex")
        self.project_settings["harness"] = "scaffold"
        self.step_minutes = [2, 1, 6, 2]
        with patch("notion_agent.worker.now", side_effect=self._next_time):
            await self.scan()
            self.assertEqual(self.status(), "待我验收")
            self.assertEqual(self.stage(), "等待框架确认")
            self.assertEqual(self.history_lines()[-1], "当前等待  等待框架确认")

            # Unapproved comment runs manual and preserves 等待框架确认
            self.incoming("@codex 通过吗")
            await self.scan()
            self.assertEqual(self.status(), "待我验收")
            self.assertEqual(self.stage(), "等待框架确认")
            self.assertEqual(len(self.history_lines()), 3)
            self.assertIn("  完成  评论处理 · Codex · 1m", self.history_lines()[1])
            self.assertEqual(self.history_lines()[2], "当前等待  等待框架确认")

            # Explicit approval advances to 实现与验证 -> 更新文档 -> 等待人工验收
            self.incoming("@codex 通过", id="approve")
            await self.scan(3)
            self.assertEqual(self.status(), "待我验收")
            self.assertEqual(self.stage(), "等待人工验收")
            self.assertEqual(self.claim_stages, [
                ("Codex", "搭框架 · Codex"),
                ("Codex", "评论处理 · Codex"),
                ("Codex", "实现与验证 · Codex"),
                ("agy", "更新文档 · agy"),
            ])
            lines = self.history_lines()
            self.assertEqual(len(lines), 5)
            self.assertIn("  完成  搭框架 · Codex · 2m", lines[0])
            self.assertIn("  完成  评论处理 · Codex · 1m", lines[1])
            self.assertIn("  完成  实现与验证 · Codex · 6m", lines[2])
            self.assertIn("  完成  更新文档 · agy · 2m", lines[3])
            self.assertEqual(lines[4], "当前等待  等待人工验收")

    async def test_custom_plugins_support_node_round_and_legacy_state_without_parsing_summary(self):
        # 1. Legacy plugin using stage="..." in **state without node=... and misleading summary
        self.script.write_text('''from notion_agent.harness import on

@on("issue.created")
def start(ctx):
    return ctx.run("agy", "build it", summary="等待 Codex 第 99 轮审查", stage="design", marker=7)

@on("agy.completed")
def next_step(ctx):
    assert ctx.state["stage"] == "design" and ctx.state["marker"] == 7
    return ctx.run("Codex", "verify it", summary="已完成，等你验收", stage="verify")

@on("Codex.completed")
def finish(ctx):
    assert ctx.state["stage"] == "verify"
    return ctx.wait("看起来像审查 #5 失败", stage="wait-qa")
''')
        trust(self.config, self.root)
        self.step_minutes = [3, 2]
        with patch("notion_agent.worker.now", side_effect=self._next_time):
            await self.scan(3)
        self.assertEqual(self.claim_stages, [("agy", "design · agy"), ("Codex", "verify · Codex")])
        self.assertEqual(self.stage(), "wait-qa")
        lines = self.history_lines()
        self.assertIn("  完成  design · agy · 3m", lines[0])
        self.assertIn("  完成  verify · Codex · 2m", lines[1])
        self.assertEqual(lines[2], "当前等待  wait-qa")

        # 2. Legacy plugin with NO node and NO stage (only marker=123), must NOT guess from summary
        self.notion.p = fixtures.page(agent="agy")
        self.notion.p["id"] = "page-custom-2"
        self.claim_stages = []
        self.script.write_text('''from notion_agent.harness import on

@on("issue.created")
def start(ctx):
    return ctx.run("agy", "do work", summary="审查 #9 · Codex", marker=123)

@on("agy.completed")
def done(ctx):
    assert ctx.state["marker"] == 123
    return ctx.wait("修复 #8 · agy")
''')
        trust(self.config, self.root)
        self.step_minutes = [1]
        with patch("notion_agent.worker.now", side_effect=self._next_time):
            await self.scan(2)
        self.assertEqual(self.claim_stages, [("agy", "执行 · agy")])
        self.assertEqual(value(self.notion.p, FLOW_STAGE_PROPERTY), "等待人工验收")
        lines2 = self.notion.workflow_history_lines("page-custom-2")
        self.assertIn("  完成  执行 · agy · 1m", lines2[0])
        self.assertEqual(lines2[1], "当前等待  等待人工验收")

        # 3. Custom plugin using explicit node + round alongside **state
        self.notion.p = fixtures.page(agent="agy")
        self.notion.p["id"] = "page-custom-3"
        self.claim_stages = []
        self.script.write_text('''from notion_agent.harness import on

@on("issue.created")
def start(ctx):
    return ctx.run("agy", "do impl", node="实现", ticket="T-1")

@on("agy.completed")
def audit(ctx):
    assert ctx.state["ticket"] == "T-1"
    return ctx.run("Codex", "security audit", node="安全审计", round=ctx.round, ticket=ctx.state["ticket"])

@on("Codex.completed")
def done(ctx):
    assert ctx.state["ticket"] == "T-1"
    return ctx.wait("审计完成", node="等待发布确认")
''')
        trust(self.config, self.root)
        self.step_minutes = [4, 2]
        with patch("notion_agent.worker.now", side_effect=self._next_time):
            await self.scan(3)
        self.assertEqual(self.claim_stages, [("agy", "实现 · agy"), ("Codex", "安全审计 #1 · Codex")])
        self.assertEqual(value(self.notion.p, FLOW_STAGE_PROPERTY), "等待发布确认")
        lines3 = self.notion.workflow_history_lines("page-custom-3")
        self.assertIn("  完成  实现 · agy · 4m", lines3[0])
        self.assertIn("  完成  安全审计 #1 · Codex · 2m", lines3[1])
        self.assertEqual(lines3[2], "当前等待  等待发布确认")

    async def test_single_off_and_old_board_without_flow_stage_column_remain_compatible(self):
        # 1. single: no 流程阶段, no 流程历史
        self.project_settings["harness"] = "single"
        await self.scan()
        self.assertEqual(self.stage(), "")
        self.assertEqual(self.notion.flow_stage_writes, [])
        self.assertEqual(self.history_lines(), [])

        # 2. 关闭: no 流程阶段, no 流程历史
        self.notion.p = fixtures.page(agent="agy")
        self.notion.p["id"] = "page-off"
        self.project_settings["harness"] = "关闭"
        await self.scan()
        self.assertEqual(value(self.notion.p, FLOW_STAGE_PROPERTY), "")
        self.assertEqual(self.notion.flow_stage_writes, [])
        self.assertEqual(self.notion.workflow_history_lines("page-off"), [])

        # 3. Old board missing 流程阶段 column: check_schema passes, update omits 流程阶段, 流程历史 still works
        schema = fixtures.page()["properties"]
        schema["状态"]["status"]["options"] = [
            {"name": name} for name in ("草稿", "待办", "执行中", "待我验收", "完成", "需处理")
        ]
        real_notion = Notion("fake", "tasks")
        real_notion.source_schema = lambda: {"properties": schema}
        real_notion.check_schema()
        self.assertFalse(real_notion.flow_stage_enabled)

        patches = []
        real_notion.request = lambda method, path, body=None: patches.append((method, path, body)) or {}
        real_notion.update("page-1", status="执行中", run_id="r1", summary="s", flow_stage="开发 · agy")
        self.assertNotIn(FLOW_STAGE_PROPERTY, patches[-1][2]["properties"])

        # With column present (rich_text): enabled and written
        schema[FLOW_STAGE_PROPERTY] = {"type": "rich_text"}
        real_notion.check_schema()
        self.assertTrue(real_notion.flow_stage_enabled)
        real_notion.update("page-1", status="执行中", run_id="r1", summary="s", flow_stage="开发 · agy")
        self.assertEqual(text_of(patches[-1][2]["properties"][FLOW_STAGE_PROPERTY]["rich_text"]), "开发 · agy")

        # Wrong column type raises clear schema error
        schema[FLOW_STAGE_PROPERTY] = {"type": "select"}
        with self.assertRaisesRegex(ValueError, "流程阶段 需要 rich_text"):
            real_notion.check_schema()

        # Running review on an old board (flow_stage_enabled=False) succeeds and maintains 流程历史
        self.notion.p = fixtures.page(agent="agy")
        self.notion.p["id"] = "page-old-board"
        self.notion.flow_stage_enabled = False
        self.project_settings["harness"] = "review"
        self.decisions = ["approved"]
        await self.scan(3)
        self.assertNotIn(FLOW_STAGE_PROPERTY, self.notion.p["properties"])
        self.assertEqual(self.notion.workflow_history_lines("page-old-board")[-1], "当前等待  等待人工验收")

    async def test_stopped_automatic_dispatch_updates_stage_and_history(self):
        self.config.agents["Codex"]["enabled"] = False
        await self.scan(3)
        self.assertEqual(self.status(), "需处理")
        self.assertEqual(self.stage(), "等待人工处理")
        lines = self.history_lines()
        self.assertEqual(len(lines), 2)
        self.assertIn("  完成  开发 · agy · ", lines[0])
        self.assertEqual(lines[1], "当前等待  等待人工处理")

    def test_duration_formatting_and_board_schema_snapshot(self):
        base = "2026-12-18T06:00:00+00:00"
        self.assertEqual(format_stage_duration(base, "2026-12-18T06:00:00.200000+00:00"), "<1s")
        self.assertEqual(format_stage_duration(base, "2026-12-18T06:00:15+00:00"), "15s")
        self.assertEqual(format_stage_duration(base, "2026-12-18T06:04:00+00:00"), "4m")
        self.assertEqual(format_stage_duration(base, "2026-12-18T07:05:00+00:00"), "1h5m")
        self.assertEqual(format_stage_duration(base, "2026-12-18T08:00:00+00:00"), "2h")

        board_json = Path(__file__).resolve().parents[1] / "notion" / "board.json"
        board = json.loads(board_json.read_text(encoding="utf-8"))
        self.assertEqual(board["任务看板"]["properties"][FLOW_STAGE_PROPERTY], {"type": "rich_text"})

    async def test_legacy_state_node_and_round_including_round_zero_remain_compatible(self):
        ctx = Context({"agent": "agy", "issue": {}, "state": {}, "round": 1})
        self.assertEqual(
            ctx.run("agy", "x", node="branch", round=2)["state"],
            {"node": "branch", "round": 2},
        )
        self.assertEqual(
            ctx.run("agy", "x", node="branch", round=0)["state"],
            {"node": "branch", "round": 0},
        )
        self.assertEqual(
            ctx.wait("done", node="branch", round=0)["state"],
            {"node": "branch", "round": 0},
        )

        self.script.write_text('''from notion_agent.harness import on

@on("issue.created")
def start(ctx):
    return ctx.run("agy", "step 0", node="branch", round=0)

@on("agy.completed")
def second(ctx):
    assert ctx.state == {"node": "branch", "round": 0}
    return ctx.run("Codex", "step 2", node="branch", round=2)

@on("Codex.completed")
def finish(ctx):
    assert ctx.state == {"node": "branch", "round": 2}
    return ctx.wait("all done", node="done", round=0)
''')
        trust(self.config, self.root)
        self.step_minutes = [2, 3]
        with patch("notion_agent.worker.now", side_effect=self._next_time):
            await self.scan(3)
        self.assertEqual(self.status(), "待我验收")
        self.assertEqual(self.claim_stages, [("agy", "branch · agy"), ("Codex", "branch #2 · Codex")])
        self.assertEqual(self.stage(), "done")
        lines = self.history_lines()
        self.assertIn("  完成  branch · agy · 2m", lines[0])
        self.assertIn("  完成  branch #2 · Codex · 3m", lines[1])
        self.assertEqual(lines[2], "当前等待  done")

    def test_delayed_visibility_on_workflow_history_section_and_rows_never_duplicates(self):
        client = Notion("secret-token", "ds-1")
        remote = RemoteTimelineNotion(fixtures.page(agent="agy"))
        timeout_mode = {"mode": None}
        delayed = []
        clock = [datetime(2026, 12, 18, 6, 0, 0, tzinfo=timezone.utc)]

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
            if method == "PATCH" and path.endswith("/children") and timeout_mode["mode"] == "delayed_write":
                timeout_mode["mode"] = None
                delayed.append((path.split("/")[1], copy.deepcopy(body["children"])))
                raise TimeoutError("timed out while remote commit is delayed")
            result = remote.request(method, path, body)
            return FakeResp(result)

        def history_sections():
            return [
                blk for blk in remote.live_children("page-1")
                if blk["type"] == "heading_2"
                and text_of(blk["heading_2"].get("rich_text", [])) == WORKFLOW_HISTORY_SECTION_TITLE
            ]

        def history_texts():
            sections = history_sections()
            if not sections:
                return []
            return [
                text_of(child.get(child["type"], {}).get("rich_text", []))
                for child in remote.live_children(sections[0]["id"])
            ]

        with patch.object(urllib.request, "urlopen", side_effect=fake_urlopen), \
                patch("notion_agent.notion.utc_now", side_effect=lambda: clock[0]), \
                patch("notion_agent.notion.time.sleep"):
            # 1) Section creation times out with delayed remote visibility -> first retry defers, never creates a 2nd section.
            op1 = {}
            timeout_mode["mode"] = "delayed_write"
            with self.assertRaises(NotionError):
                client.sync_workflow_history_entry(
                    "page-1", "14:10  完成  开发 · agy · 8m", "当前等待  审查 #1 · Codex", op1, lambda: None
                )
            with self.assertRaises(TimelineReconcilePending):
                client.sync_workflow_history_entry(
                    "page-1", "14:10  完成  开发 · agy · 8m", "当前等待  审查 #1 · Codex", op1, lambda: None
                )
            self.assertEqual(history_sections(), [])

            # Delayed section becomes visible -> next retry reuses it, then entry+waiting append ALSO has delayed visibility.
            parent_id, pending = delayed.pop()
            remote._append_raw(parent_id, pending)
            clock[0] += timedelta(seconds=TIMELINE_RECONCILE_DELAYS[0])
            timeout_mode["mode"] = "delayed_write"
            with self.assertRaises(NotionError):
                client.sync_workflow_history_entry(
                    "page-1", "14:10  完成  开发 · agy · 8m", "当前等待  审查 #1 · Codex", op1, lambda: None
                )
            with self.assertRaises(TimelineReconcilePending):
                client.sync_workflow_history_entry(
                    "page-1", "14:10  完成  开发 · agy · 8m", "当前等待  审查 #1 · Codex", op1, lambda: None
                )
            self.assertEqual(len(history_sections()), 1)
            self.assertEqual(history_texts(), [])

            parent_id, pending = delayed.pop()
            remote._append_raw(parent_id, pending)
            clock[0] += timedelta(seconds=TIMELINE_RECONCILE_DELAYS[0])
            client.sync_workflow_history_entry(
                "page-1", "14:10  完成  开发 · agy · 8m", "当前等待  审查 #1 · Codex", op1, lambda: None
            )
            self.assertEqual(len(history_sections()), 1)
            self.assertEqual(history_texts(), [
                "14:10  完成  开发 · agy · 8m",
                "当前等待  审查 #1 · Codex",
            ])

            # 2) Run 2 updates waiting row in-place, then trailing waiting append has delayed visibility -> no duplicate waiting row.
            op2 = {}
            timeout_mode["mode"] = "delayed_write"
            with self.assertRaises(NotionError):
                client.sync_workflow_history_entry(
                    "page-1", "14:18  退回  审查 #1 · Codex · 4m", "当前等待  修复 #1 · agy", op2, lambda: None
                )
            with self.assertRaises(TimelineReconcilePending):
                client.sync_workflow_history_entry(
                    "page-1", "14:18  退回  审查 #1 · Codex · 4m", "当前等待  修复 #1 · agy", op2, lambda: None
                )
            self.assertEqual(history_texts(), [
                "14:10  完成  开发 · agy · 8m",
                "14:18  退回  审查 #1 · Codex · 4m",
            ])

            parent_id, pending = delayed.pop()
            remote._append_raw(parent_id, pending)
            clock[0] += timedelta(seconds=TIMELINE_RECONCILE_DELAYS[0])
            client.sync_workflow_history_entry(
                "page-1", "14:18  退回  审查 #1 · Codex · 4m", "当前等待  修复 #1 · agy", op2, lambda: None
            )
            self.assertEqual(len(history_sections()), 1)
            self.assertEqual(history_texts(), [
                "14:10  完成  开发 · agy · 8m",
                "14:18  退回  审查 #1 · Codex · 4m",
                "当前等待  修复 #1 · agy",
            ])

    async def test_switching_machines_preserves_existing_remote_workflow_history(self):
        self._use_remote_timeline_notion()
        self.decisions = ["rejected", "approved"]
        self.step_minutes = [8, 4, 5, 3, 2]
        t0 = self.clock
        t1 = t0 + timedelta(minutes=8)
        t2 = t1 + timedelta(minutes=4)
        t3 = t2 + timedelta(minutes=5)
        t4 = t3 + timedelta(minutes=3)

        # Machine A runs 4 stages and completes review -> 4 history rows + waiting line on Notion.
        with patch("notion_agent.worker.now", side_effect=self._next_time):
            await self.scan(5)
        expected_machine_a = [
            f"{self._local_hhmm(t0)}  完成  开发 · agy · 8m",
            f"{self._local_hhmm(t1)}  退回  审查 #1 · Codex · 4m",
            f"{self._local_hhmm(t2)}  完成  修复 #1 · agy · 5m",
            f"{self._local_hhmm(t3)}  通过  审查 #2 · Codex · 3m",
            "当前等待  等待人工验收",
        ]
        self.assertEqual(self._remote_history_lines(), expected_machine_a)

        # Switch to Machine B with a completely fresh local SQLite database (no prior runs locally).
        self.store.db.close()
        self.store = Store(self.root / "state-machine-b")
        self.notion.update("page-1", status="待办", run_id="")
        with patch("notion_agent.worker.now", side_effect=self._next_time):
            await self.scan()

        self.assertEqual(len(self._remote_history_sections()), 1)
        self.assertEqual(self._remote_history_lines(), [
            *expected_machine_a[:-1],
            f"{self._local_hhmm(t4)}  完成  开发 · agy · 2m",
            "当前等待  审查 #1 · Codex",
        ])

    def test_stale_readback_after_inplace_update_never_overwrites_stage_entry(self):
        client = Notion("secret-token", "ds-1")
        remote = RemoteTimelineNotion(fixtures.page(agent="agy"))
        stale_children_once = {"snapshot": None}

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
            if method == "GET" and "/children" in path and stale_children_once["snapshot"] is not None:
                snap = stale_children_once["snapshot"]
                stale_children_once["snapshot"] = None
                return FakeResp(snap)
            if method == "PATCH" and path.startswith("blocks/") and "/children" not in path:
                # Capture the pre-update children view so the immediately following GET sees stale waiting text.
                sections = [
                    blk for blk in remote.live_children("page-1")
                    if blk["type"] == "heading_2"
                    and text_of(blk["heading_2"].get("rich_text", [])) == WORKFLOW_HISTORY_SECTION_TITLE
                ]
                if sections:
                    stale_children_once["snapshot"] = {
                        "results": copy.deepcopy(remote.live_children(sections[0]["id"])),
                        "has_more": False,
                    }
            result = remote.request(method, path, body)
            return FakeResp(result)

        with patch.object(urllib.request, "urlopen", side_effect=fake_urlopen), \
                patch("notion_agent.notion.time.sleep"):
            op1 = {}
            client.sync_workflow_history_entry(
                "page-1", "14:10  完成  开发 · agy · 8m", "当前等待  审查 #1 · Codex", op1, lambda: None
            )
            op2 = {}
            client.sync_workflow_history_entry(
                "page-1", "14:18  退回  审查 #1 · Codex · 4m", "当前等待  修复 #1 · agy", op2, lambda: None
            )
            section_id = op2["section_id"]
            self.assertNotEqual(op2["entry_block_id"], op2["waiting_block_id"])
            texts = [
                text_of(child.get(child["type"], {}).get("rich_text", []))
                for child in remote.live_children(section_id)
            ]
            self.assertEqual(texts, [
                "14:10  完成  开发 · agy · 8m",
                "14:18  退回  审查 #1 · Codex · 4m",
                "当前等待  修复 #1 · agy",
            ])

    def test_partial_batch_visibility_and_step1_stale_readback_never_duplicate_waiting_line(self):
        client = Notion("secret-token", "ds-1")
        remote = RemoteTimelineNotion(fixtures.page(agent="agy"))
        clock = [datetime(2026, 12, 18, 6, 0, 0, tzinfo=timezone.utc)]
        stale_step2_empty = {"armed": False}
        delayed = []
        delay_next_append = {"armed": False}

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
            if method == "GET" and "/children" in path and stale_step2_empty["armed"]:
                stale_step2_empty["armed"] = False
                return FakeResp({"results": [], "has_more": False})
            if method == "PATCH" and path.endswith("/children") and delay_next_append["armed"]:
                delay_next_append["armed"] = False
                delayed.append((path.split("/")[1], copy.deepcopy(body["children"])))
                raise TimeoutError("timed out while remote commit is delayed")
            result = remote.request(method, path, body)
            if method == "PATCH" and path.endswith("/children") and len(body["children"]) == 1:
                kind = body["children"][0]["type"]
                if kind == "paragraph" and not text_of(body["children"][0]["paragraph"]["rich_text"]).startswith("当前等待"):
                    # Right after Step 1 appends entry_block, simulate stale empty read-back in Step 2
                    # AND delayed timeout on Step 2's waiting append.
                    stale_step2_empty["armed"] = True
                    delay_next_append["armed"] = True
            return FakeResp(result)

        with patch.object(urllib.request, "urlopen", side_effect=fake_urlopen), \
                patch("notion_agent.notion.utc_now", side_effect=lambda: clock[0]), \
                patch("notion_agent.notion.time.sleep"):
            # Case A: Step 1 writes single entry block, Step 2 gets stale empty read-back + delayed waiting append.
            op1 = {}
            with self.assertRaises(NotionError):
                client.sync_workflow_history_entry(
                    "page-1", "14:10  完成  开发 · agy · 8m", "当前等待  审查 #1 · Codex", op1, lambda: None
                )
            with self.assertRaises(TimelineReconcilePending):
                client.sync_workflow_history_entry(
                    "page-1", "14:10  完成  开发 · agy · 8m", "当前等待  审查 #1 · Codex", op1, lambda: None
                )
            parent_id, pending = delayed.pop()
            remote._append_raw(parent_id, pending)
            clock[0] += timedelta(seconds=TIMELINE_RECONCILE_DELAYS[0])
            client.sync_workflow_history_entry(
                "page-1", "14:10  完成  开发 · agy · 8m", "当前等待  审查 #1 · Codex", op1, lambda: None
            )
            section_id = op1["section_id"]
            texts = [
                text_of(child.get(child["type"], {}).get("rich_text", []))
                for child in remote.live_children(section_id)
            ]
            self.assertEqual(texts, [
                "14:10  完成  开发 · agy · 8m",
                "当前等待  审查 #1 · Codex",
            ])

            # Case B: Legacy in-flight 2-block batch (with_waiting=True) where only 1st block is visible initially.
            remote2 = RemoteTimelineNotion(fixtures.page(agent="agy"))
            sec2 = remote2.ensure_workflow_history_section("page-1")
            remote2._append_raw(sec2, [
                {"type": "paragraph", "paragraph": {"rich_text": rich("14:10  完成  开发 · agy · 8m"), "color": "default"}},
            ])
            op_legacy = {
                "section_id": sec2,
                "entry_attempt": {
                    "mode": "append",
                    "baseline_ids": [],
                    "with_waiting": True,
                    "write_attempts": 1,
                    "reconcile_checks": 0,
                    "next_check_at": None,
                },
            }
            with self.assertRaises(TimelineReconcilePending):
                remote2.sync_workflow_history_entry(
                    "page-1", "14:10  完成  开发 · agy · 8m", "当前等待  审查 #1 · Codex", op_legacy, lambda: None
                )
            # Second block from the legacy batch arrives -> reconciles cleanly without appending a duplicate waiting row.
            remote2._append_raw(sec2, [
                {"type": "paragraph", "paragraph": {"rich_text": rich("当前等待  审查 #1 · Codex"), "color": "gray"}},
            ])
            clock[0] += timedelta(seconds=TIMELINE_RECONCILE_DELAYS[0])
            remote2.sync_workflow_history_entry(
                "page-1", "14:10  完成  开发 · agy · 8m", "当前等待  审查 #1 · Codex", op_legacy, lambda: None
            )
            texts2 = [
                text_of(child.get(child["type"], {}).get("rich_text", []))
                for child in remote2.live_children(sec2)
            ]
            self.assertEqual(texts2, [
                "14:10  完成  开发 · agy · 8m",
                "当前等待  审查 #1 · Codex",
            ])
