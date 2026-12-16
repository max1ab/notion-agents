import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from notion_agent import cli
from notion_agent.config import initial, load, save
from notion_agent.delivery import Delivery, NOTICE_MAX_UNCERTAIN_CHECKS, notice_alerts
from notion_agent.notion import NotionError, TIMELINE_RECONCILE_DELAYS, rich, text_of, value
from notion_agent.store import Store
from notion_agent.worker import Worker
from tests.test_timeline import RemoteTimelineNotion
from tests.test_worker import RemoteCommentNotion, page


class StrictRemoteCommentNotion(RemoteCommentNotion):
    """RemoteCommentNotion that also supports simulating network failure BEFORE comment creation."""

    def __init__(self, p):
        super().__init__(p)
        self.comment_get_calls = 0
        self.fail_next_comment_get = 0

    def request(self, method, path, body=None):
        if method == "GET" and path.startswith("comments?"):
            self.comment_get_calls += 1
            if self.fail_next_comment_get > 0:
                self.fail_next_comment_get -= 1
                raise NotionError(f"Notion GET {path}: HTTP 502")
        if method == "POST" and path == "comments":
            name = body["display_name"]["custom"]["name"]
            if name == "调度程序" and self.claim_fault == "dropped":
                self.claim_fault = None
                page_id = body.get("parent", {}).get("page_id") or next(
                    c["page"] for c in self.remote if c["discussion_id"] == body["discussion_id"]
                )
                self.posts.append((page_id, body))
                raise NotionError("Notion POST comments: 网络错误或响应不确定")
            if name != "调度程序" and self.reply_fault == "dropped":
                self.reply_fault = None
                page_id = body.get("parent", {}).get("page_id") or next(
                    c["page"] for c in self.remote if c["discussion_id"] == body["discussion_id"]
                )
                self.posts.append((page_id, body))
                raise NotionError("Notion POST comments: 网络错误或响应不确定")
        return super().request(method, path, body)


class DeliveryAndNotificationTests(unittest.IsolatedAsyncioTestCase):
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
        self.notion = StrictRemoteCommentNotion(page())
        self.calls = 0

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def restart(self):
        self.store.db.close()
        self.store = Store(self.config.state_dir)

    def claim_notices_due(self):
        with self.store.db:
            self.store.db.execute("UPDATE claim_notice_outbox SET next_at=''")

    def reply_notices_due(self):
        with self.store.db:
            self.store.db.execute("UPDATE reply_notice_outbox SET next_at=''")

    async def ready_runner(self, config, run, store):
        self.calls += 1
        run.update(
            exit_code=0,
            protocol_success=True,
            session_id="actual-session",
            answer='正文已写入。\n{"task_outcome":"ready_for_review","tests":"通过","limitations":"无"}',
        )

    async def needs_attention_runner(self, config, run, store):
        self.calls += 1
        run.update(
            exit_code=0,
            protocol_success=True,
            session_id="actual-session",
            answer='尚有阻塞项需确认。\n{"task_outcome":"needs_attention","tests":"部分通过","limitations":"等待确认"}',
        )

    def notice_first_worker(self, runner=None):
        actual_runner = runner or self.ready_runner
        worker = Worker(self.config, self.notion, self.store, actual_runner)

        async def wrapped(config, run, store):
            if worker.claim_notice_task is not None:
                await worker.claim_notice_task
            await actual_runner(config, run, store)

        worker.runner = wrapped
        return worker

    def seed_legacy_csr_trap_inst_run(self, *, target_status="待我验收", card_status="执行中",
                                      remote_comment_present=False):
        run_id = "legacy-csr-trap-inst"
        claim_comment = {
            "id": "remote-claim-1",
            "page": "page-1",
            "discussion_id": "thread-1",
            "created_by": {"id": "integration"},
            "rich_text": rich("Codex 开始处理这个任务。"),
            "display_name": {"resolved_name": "调度程序"},
        }
        self.notion.remote.append(claim_comment)
        reply_notice = (
            "已将回复写入正文「对话记录」。"
            if target_status == "待我验收"
            else "已将结果写入正文「对话记录」，需要你确认后再继续。"
        )
        if remote_comment_present:
            self.notion.remote.append({
                "id": "remote-reply-lost",
                "page": "page-1",
                "discussion_id": "thread-1",
                "created_by": {"id": "integration"},
                "rich_text": rich(reply_notice),
                "display_name": {"resolved_name": "Codex"},
            })
        self.notion.update("page-1", status=card_status, run_id=run_id,
                           summary="结果待回写 · 已重试 108 次 · 等待 54 分钟")
        run_dir = self.config.state_dir / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        run = {
            "id": run_id,
            "page_id": "page-1",
            "phase": "delivering",
            "agent": "Codex",
            "machine": "test-machine",
            "primary": True,
            "updates_issue_status": True,
            "started_at": "2026-12-16T04:20:00+00:00",
            "ended_at": "2026-12-16T04:29:00+00:00",
            "run_dir": str(run_dir),
            "workspace": str(self.root),
            "project_settings": {"path": str(self.root)},
            "snapshot": {"title": "csr_trap_inst", "project": "demo", "agent": "Codex"},
            "delivery_format": "page_timeline",
            "target_status": target_status,
            "timeline_answer": "csr_trap_inst 完整正文结果。",
            "timeline_meta": "2026-12-16 12:29 · 首轮交付",
            "timeline_delivery": {"entry_id": "existing-body-block", "written": True},
            "reply_notice": reply_notice,
            "discussion_id": "thread-1",
            "comment_operations": {
                "claim": {"comment_id": "remote-claim-1", "remote_discussion_id": "thread-1"},
                "reply-notice": {
                    "baseline_ids": ["remote-claim-1"],
                    "message": reply_notice,
                    "discussion_id": "thread-1",
                    "actor_id": "integration",
                    "actor_ids": ["integration"],
                    "display_name": "Codex",
                    "attempted": True,
                },
            },
            "delivery_attempts": 108,
            "delivery_first_failed_at": "2026-12-16T04:29:05+00:00",
            "delivery_failed_at": "2026-12-16T05:23:05+00:00",
            "delivery_retry_stage": "结果待回写",
            "delivery_error": "CommentWriteUncertain: 评论写入结果未能唯一确认；可能已解决或删除，请人工核对，暂不重复发送",
        }
        self.store.put(run)
        return run

    async def test_completion_notice_not_delivered_updates_status_and_stops_after_3_checks_across_restarts(self):
        self.notion.reply_fault = "dropped"
        worker = self.notice_first_worker()
        self.assertIsInstance(worker.delivery, Delivery)
        await worker.once()

        run, = self.store.all()
        self.assertEqual(self.calls, 1)
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertIn("正文已写入。", self.notion.timeline_text())
        self.assertNotIn("delivery_error", run)
        reply_op = run["comment_operations"]["reply-notice"]
        self.assertTrue(reply_op["attempted"])
        self.assertNotIn("comment_id", reply_op)
        self.assertEqual(reply_op.get("uncertain_reconcile_checks", 0), 0)
        reply_posts = [b for _, b in self.notion.posts if b["display_name"]["custom"]["name"] == "Codex"]
        self.assertEqual(len(reply_posts), 1)

        # Check 1/3 and 2/3 across restarts preserve counts and never re-POST.
        for expected_check in (1, 2):
            self.restart()
            self.reply_notices_due()
            await Worker(self.config, self.notion, self.store, self.ready_runner).once()
            saved = self.store.get(run["id"])
            op = saved["comment_operations"]["reply-notice"]
            self.assertEqual(op["uncertain_reconcile_checks"], expected_check)
            self.assertFalse(op.get("notice_stopped", False))
            self.assertEqual(len(self.store.reply_notices_due("9999-12-31T00:00:00+00:00")), 1)

        # Check 3/3 after restart triggers alert log, stops retrying, keeps receipt record, never resends.
        self.restart()
        self.reply_notices_due()
        with self.assertLogs("notion_agent.delivery", level="ERROR") as logs:
            await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertTrue(any("告警" in msg and "3/3" in msg for msg in logs.output))

        saved = self.store.get(run["id"])
        op = saved["comment_operations"]["reply-notice"]
        self.assertEqual(op["uncertain_reconcile_checks"], NOTICE_MAX_UNCERTAIN_CHECKS)
        self.assertTrue(op["uncertain_exhausted"])
        self.assertTrue(op["notice_stopped"])
        self.assertIn("baseline_ids", op)
        self.assertTrue(op["attempted"])
        self.assertIn("CommentWriteUncertain", op["last_error"])
        self.assertEqual(self.store.reply_notices_due("9999-12-31T00:00:00+00:00"), [])
        self.assertEqual(len(notice_alerts(saved)), 1)

        # CLI status surfaces the exhausted notice alert cleanly.
        with redirect_stdout(io.StringIO()) as out:
            cli.run(cli.parser().parse_args(["--config", str(self.path), "status"]))
        rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        run_row = next(r for r in rows if r.get("id") == run["id"])
        self.assertEqual(run_row["notice_alerts"][0]["kind"], "reply-notice")
        self.assertEqual(run_row["notice_alerts"][0]["checks"], 3)

        # Further scans after restart make zero additional comment requests or re-runs.
        self.restart()
        get_before = self.notion.comment_get_calls
        post_before = len(self.notion.posts)
        await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertEqual(self.notion.comment_get_calls, get_before)
        self.assertEqual(len(self.notion.posts), post_before)
        self.assertEqual(self.calls, 1)

    async def test_completion_notice_failure_preserves_needs_attention_verdict(self):
        self.notion.reply_fault = "dropped"
        await self.notice_first_worker(self.needs_attention_runner).once()

        run, = self.store.all()
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(run["target_status"], "需处理")
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertIn("尚有阻塞项需确认。", self.notion.timeline_text())
        self.assertEqual(len(self.store.reply_notices_due("9999-12-31T00:00:00+00:00")), 1)

    async def test_completion_notice_delivered_but_receipt_lost_reconciles_after_restart(self):
        self.notion.reply_fault = "lost"
        await self.notice_first_worker().once()

        run, = self.store.all()
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertNotIn("comment_id", run["comment_operations"]["reply-notice"])
        self.assertEqual(len(self.notion.posts), 2)

        self.restart()
        self.reply_notices_due()
        await Worker(self.config, self.notion, self.store, self.ready_runner).once()

        saved = self.store.get(run["id"])
        op = saved["comment_operations"]["reply-notice"]
        self.assertEqual(op["comment_id"], "remote-2")
        self.assertNotIn("last_error", op)
        self.assertFalse(op.get("uncertain_exhausted", False))
        self.assertEqual(self.store.reply_notices_due("9999-12-31T00:00:00+00:00"), [])
        self.assertEqual(len(self.notion.posts), 2)
        self.assertEqual(self.calls, 1)

    async def test_transient_read_error_does_not_consume_uncertain_reconcile_budget(self):
        self.notion.reply_fault = "lost"
        await self.notice_first_worker().once()
        run, = self.store.all()

        # Two transient GET /comments 502 errors must not count as uncertain reconcile checks.
        self.notion.fail_next_comment_get = 2
        for _ in range(2):
            self.restart()
            self.reply_notices_due()
            await Worker(self.config, self.notion, self.store, self.ready_runner).once()
            op = self.store.get(run["id"])["comment_operations"]["reply-notice"]
            self.assertEqual(op.get("uncertain_reconcile_checks", 0), 0)
            self.assertNotIn("comment_id", op)

        # Once GET /comments recovers, receipt reconciles cleanly on the first real check.
        self.restart()
        self.reply_notices_due()
        await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        op = self.store.get(run["id"])["comment_operations"]["reply-notice"]
        self.assertEqual(op["comment_id"], "remote-2")
        self.assertEqual(len(self.notion.posts), 2)

    async def test_claim_notice_uncertain_stops_after_3_checks_across_restarts_with_alert(self):
        self.notion.claim_fault = "dropped"
        await self.notice_first_worker().once()

        run, = self.store.all()
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(run["comment_operations"]["reply-notice"]["comment_id"], "remote-2")
        self.assertTrue(run["comment_operations"]["claim"]["attempted"])
        self.assertNotIn("comment_id", run["comment_operations"]["claim"])

        for expected_check in (1, 2):
            self.restart()
            self.claim_notices_due()
            await Worker(self.config, self.notion, self.store, self.ready_runner).once()
            claim = self.store.get(run["id"])["comment_operations"]["claim"]
            self.assertEqual(claim["uncertain_reconcile_checks"], expected_check)
            self.assertFalse(claim.get("notice_stopped", False))

        self.restart()
        self.claim_notices_due()
        with self.assertLogs("notion_agent.delivery", level="ERROR") as logs:
            await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertTrue(any("告警" in msg and "开工通知" in msg and "3/3" in msg for msg in logs.output))

        saved = self.store.get(run["id"])
        claim = saved["comment_operations"]["claim"]
        self.assertEqual(claim["uncertain_reconcile_checks"], 3)
        self.assertTrue(claim["uncertain_exhausted"])
        self.assertTrue(claim["notice_stopped"])
        self.assertEqual(self.store.claim_notices_due("9999-12-31T00:00:00+00:00"), [])
        self.assertEqual(sum(1 for _, b in self.notion.posts if b["display_name"]["custom"]["name"] == "调度程序"), 1)

        # Further scans after restart do not touch comments again.
        self.restart()
        posts_before = len(self.notion.posts)
        await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertEqual(len(self.notion.posts), posts_before)

    async def test_legacy_csr_trap_inst_recovery_when_comment_not_delivered(self):
        legacy = self.seed_legacy_csr_trap_inst_run(target_status="待我验收", remote_comment_present=False)
        body_writes = []
        self.notion.append_timeline_entry = lambda *a, **kw: body_writes.append((a, kw))

        # First scan recovers status & completes locally immediately, with 0 body writes and 0 POST comments.
        await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertEqual(self.calls, 0)
        self.assertEqual(body_writes, [])
        self.assertEqual(self.notion.posts, [])
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        saved = self.store.get(legacy["id"])
        self.assertEqual(saved["phase"], "complete")
        self.assertNotIn("delivery_error", saved)
        op = saved["comment_operations"]["reply-notice"]
        # First read-back check already happened during recovery (1/3).
        self.assertEqual(op["uncertain_reconcile_checks"], 1)
        self.assertFalse(op.get("notice_stopped", False))

        # Check 2/3 after restart.
        self.restart()
        self.reply_notices_due()
        await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertEqual(self.store.get(legacy["id"])["comment_operations"]["reply-notice"]["uncertain_reconcile_checks"], 2)

        # Check 3/3 after restart -> alert & stop, never re-sending POST /comments.
        self.restart()
        self.reply_notices_due()
        with self.assertLogs("notion_agent.delivery", level="ERROR") as logs:
            await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertTrue(any("告警" in msg and "3/3" in msg for msg in logs.output))
        saved = self.store.get(legacy["id"])
        op = saved["comment_operations"]["reply-notice"]
        self.assertEqual(op["uncertain_reconcile_checks"], 3)
        self.assertTrue(op["uncertain_exhausted"])
        self.assertTrue(op["notice_stopped"])
        self.assertEqual(self.store.reply_notices_due("9999-12-31T00:00:00+00:00"), [])
        self.assertEqual(self.notion.posts, [])
        self.assertEqual(self.calls, 0)

    async def test_legacy_csr_trap_inst_recovery_when_comment_delivered_receipt_lost(self):
        legacy = self.seed_legacy_csr_trap_inst_run(target_status="待我验收", remote_comment_present=True)
        body_writes = []
        self.notion.append_timeline_entry = lambda *a, **kw: body_writes.append((a, kw))

        await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertEqual(self.calls, 0)
        self.assertEqual(body_writes, [])
        self.assertEqual(self.notion.posts, [])
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        saved = self.store.get(legacy["id"])
        self.assertEqual(saved["phase"], "complete")
        self.assertEqual(saved["comment_operations"]["reply-notice"]["comment_id"], "remote-reply-lost")
        self.assertEqual(self.store.reply_notices_due("9999-12-31T00:00:00+00:00"), [])

    async def test_legacy_csr_trap_inst_recovery_preserves_needs_attention_verdict(self):
        legacy = self.seed_legacy_csr_trap_inst_run(target_status="需处理", remote_comment_present=False)
        await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertEqual(self.store.get(legacy["id"])["phase"], "complete")
        self.assertEqual(self.notion.posts, [])

    async def test_legacy_stuck_card_closed_remotely_keeps_terminal_status_protection(self):
        for closed_status in ("完成", "放弃"):
            with self.subTest(closed_status=closed_status):
                self.tearDown()
                self.setUp()
                legacy = self.seed_legacy_csr_trap_inst_run(
                    target_status="待我验收", card_status=closed_status, remote_comment_present=False
                )
                body_writes = []
                self.notion.append_timeline_entry = lambda *a, **kw: body_writes.append((a, kw))
                await Worker(self.config, self.notion, self.store, self.ready_runner).once()
                saved = self.store.get(legacy["id"])
                self.assertEqual(value(self.notion.p, "状态"), closed_status)
                self.assertEqual(saved["phase"], "complete")
                self.assertEqual(saved["closed_status"], closed_status)
                self.assertIn(closed_status, saved["resolution"])
                self.assertEqual(body_writes, [])
                self.assertEqual(self.notion.posts, [])
                self.assertEqual(self.store.claim_notice_run_ids(), [])
                self.assertEqual(self.store.reply_notice_run_ids(), [])

    async def test_closed_card_stops_pending_claim_and_reply_notices(self):
        for closed_status in ("完成", "放弃"):
            with self.subTest(closed_status=closed_status):
                self.tearDown()
                self.setUp()
                self.notion.claim_fault = "dropped"
                self.notion.reply_fault = "dropped"
                await self.notice_first_worker().once()
                run, = self.store.all()
                self.assertEqual(run["phase"], "complete")
                self.assertEqual(value(self.notion.p, "状态"), "待我验收")

                # User closes the card before pending notices retry.
                self.notion.update("page-1", status=closed_status)
                self.restart()
                self.claim_notices_due()
                self.reply_notices_due()
                posts_before = len(self.notion.posts)
                get_before = self.notion.comment_get_calls
                await Worker(self.config, self.notion, self.store, self.ready_runner).once()

                saved = self.store.get(run["id"])
                self.assertEqual(value(self.notion.p, "状态"), closed_status)
                self.assertEqual(len(self.notion.posts), posts_before)
                self.assertEqual(self.notion.comment_get_calls, get_before)
                self.assertTrue(saved["comment_operations"]["claim"]["notice_stopped"])
                self.assertIn(closed_status, saved["comment_operations"]["claim"]["stop_reason"])
                self.assertTrue(saved["comment_operations"]["reply-notice"]["notice_stopped"])
                self.assertIn(closed_status, saved["comment_operations"]["reply-notice"]["stop_reason"])
                self.assertEqual(self.store.claim_notices_due("9999-12-31T00:00:00+00:00"), [])
                self.assertEqual(self.store.reply_notices_due("9999-12-31T00:00:00+00:00"), [])

    async def test_reply_notice_explicit_rejection_retries_without_using_uncertain_budget(self):
        self.notion.reply_fault = "rejected"
        await self.notice_first_worker().once()
        run, = self.store.all()
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        op = run["comment_operations"]["reply-notice"]
        self.assertNotIn("attempted", op)
        self.assertEqual(op.get("uncertain_reconcile_checks", 0), 0)

        self.restart()
        self.reply_notices_due()
        await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        saved = self.store.get(run["id"])
        self.assertEqual(saved["comment_operations"]["reply-notice"]["comment_id"], "remote-3")
        self.assertEqual(self.store.reply_notices_due("9999-12-31T00:00:00+00:00"), [])

    async def test_body_write_failure_still_retries_without_duplicate_body_or_rerun(self):
        timeline_notion = RemoteTimelineNotion(
            page(),
            [{"type": "paragraph", "paragraph": {"rich_text": rich("验证正文写入重试。")}}],
        )
        clock = [datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc)]
        section = timeline_notion.ensure_timeline_section("page-1")
        timeline_notion.fail_next_append_before_write = True

        with patch("notion_agent.notion.utc_now", side_effect=lambda: clock[0]):
            await Worker(self.config, timeline_notion, self.store, self.ready_runner).once()
            run, = self.store.all()
            self.assertEqual(self.calls, 1)
            self.assertEqual(run["phase"], "delivering")
            self.assertEqual(value(timeline_notion.p, "状态"), "执行中")
            # Completion notice must not be sent before body is confirmed written.
            self.assertNotIn("reply-notice", run.get("comment_operations", {}))
            self.assertEqual(timeline_notion.live_children(section), [])

            for delay in (0, *TIMELINE_RECONCILE_DELAYS):
                clock[0] = clock[0] + timedelta(seconds=delay)
                self.restart()
                await Worker(self.config, timeline_notion, self.store, self.ready_runner).once()

            saved = self.store.get(run["id"])
            self.assertEqual(self.calls, 1)
            self.assertEqual(saved["phase"], "complete")
            self.assertEqual(value(timeline_notion.p, "状态"), "待我验收")
            entries = timeline_notion.live_children(section)
            self.assertEqual(len(entries), 1)
            self.assertIn("reply-notice", saved["comment_operations"])
            self.assertTrue(saved["comment_operations"]["reply-notice"].get("comment_id"))

    async def test_close_then_reopen_does_not_resend_old_claim_or_reply_notices(self):
        for closed_status in ("完成", "放弃"):
            with self.subTest(closed_status=closed_status):
                self.tearDown()
                self.setUp()
                self.notion.claim_fault = "dropped"
                self.notion.reply_fault = "dropped"
                await self.notice_first_worker().once()
                first_run, = self.store.all()
                self.assertEqual(first_run["phase"], "complete")
                self.assertEqual(value(self.notion.p, "状态"), "待我验收")

                # Perform 1 uncertain reconcile check while open, then close the card.
                self.restart()
                self.claim_notices_due()
                self.reply_notices_due()
                await Worker(self.config, self.notion, self.store, self.ready_runner).once()
                mid = self.store.get(first_run["id"])
                self.assertEqual(mid["comment_operations"]["claim"]["uncertain_reconcile_checks"], 1)
                self.assertEqual(mid["comment_operations"]["reply-notice"]["uncertain_reconcile_checks"], 1)

                # Close card -> restart -> reconcile cleans both outboxes and stops old notices.
                self.notion.update("page-1", status=closed_status)
                self.notion.p["last_edited_time"] = "2026-12-16T09:00:00.000Z"
                self.restart()
                posts_before = len(self.notion.posts)
                get_before = self.notion.comment_get_calls
                await Worker(self.config, self.notion, self.store, self.ready_runner).once()
                self.assertEqual(len(self.notion.posts), posts_before)
                self.assertEqual(self.notion.comment_get_calls, get_before)
                self.assertEqual(self.store.claim_notice_run_ids(), [])
                self.assertEqual(self.store.reply_notice_run_ids(), [])
                closed_saved = self.store.get(first_run["id"])
                self.assertTrue(closed_saved["comment_operations"]["claim"]["notice_stopped"])
                self.assertTrue(closed_saved["comment_operations"]["reply-notice"]["notice_stopped"])

                # Reopen card -> restart -> old notices must NEVER be resent or reconciled.
                self.notion.update("page-1", status="待我验收")
                self.notion.p["last_edited_time"] = "2099-01-01T00:05:00.000Z"
                self.restart()
                await Worker(self.config, self.notion, self.store, self.ready_runner).once()
                self.assertEqual(len(self.notion.posts), posts_before)
                self.assertEqual(self.store.claim_notice_run_ids(), [])
                self.assertEqual(self.store.reply_notice_run_ids(), [])
                self.assertNotIn("comment_id", self.store.get(first_run["id"])["comment_operations"]["claim"])
                self.assertNotIn("comment_id", self.store.get(first_run["id"])["comment_operations"]["reply-notice"])

                # A fresh post-reopen @codex comment runs normally and gets its own new notices.
                new_comment = {
                    "id": "reopen-human-1",
                    "discussion_id": "reopen-thread",
                    "created_time": "2099-01-01T00:10:00Z",
                    "created_by": {"id": "user-1", "type": "person"},
                    "rich_text": rich("@codex 重开后的新任务"),
                }
                self.notion.incoming_comments = [new_comment]
                self.notion.remote.append({**new_comment, "page": "page-1"})
                await self.notice_first_worker().once()
                runs = self.store.all()
                self.assertEqual(len(runs), 2)
                self.assertEqual(self.calls, 2)
                self.assertTrue(runs[1]["comment_operations"]["claim"].get("comment_id"))
                self.assertTrue(runs[1]["comment_operations"]["reply-notice"].get("comment_id"))

    async def test_reply_notice_unknown_status_pauses_then_resumes_preserving_count(self):
        # Card 1: open run with reply-notice after 1 uncertain check.
        self.notion.reply_fault = "dropped"
        await self.notice_first_worker().once()
        run1, = self.store.all()
        self.restart()
        self.reply_notices_due()
        await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertEqual(self.store.get(run1["id"])["comment_operations"]["reply-notice"]["uncertain_reconcile_checks"], 1)

        # Card 2 (control): open card with pending reply-notice that should succeed unaffected.
        card2 = copy.deepcopy(page())
        card2["id"] = "page-2"
        self.notion.extra_pages["page-2"] = card2
        self.notion.update("page-2", status="待我验收", run_id="run-2")
        self.store.put(
            {
                "id": "run-2",
                "page_id": "page-2",
                "phase": "complete",
                "primary": True,
                "updates_issue_status": True,
                "agent": "Codex",
                "machine": "test-machine",
                "started_at": "2026-12-16T04:00:00+00:00",
                "ended_at": "2026-12-16T04:01:00+00:00",
                "target_status": "待我验收",
                "snapshot": {"title": "控制卡", "project": "demo", "agent": "Codex"},
                "project_settings": {"path": str(self.root)},
                "workspace": str(self.root),
                "reply_notice": "已将回复写入正文「对话记录」。",
                "comment_operations": {"reply-notice": {"target_discussion_id": None}},
            },
            reply_notice=True,
        )

        # Make page-1 unreadable (unknown status), restart, and run once().
        self.notion.missing.add("page-1")
        self.restart()
        self.reply_notices_due()
        get_before = self.notion.comment_get_calls
        worker = Worker(self.config, self.notion, self.store, self.ready_runner)
        await worker.once()

        # page-1 paused intact (still immediately due, count still 1, no comment calls); page-2 delivered!
        self.assertIn(run1["id"], self.store.reply_notices_due("2000-01-01T00:00:00+00:00"))
        self.assertEqual(self.store.get(run1["id"])["comment_operations"]["reply-notice"]["uncertain_reconcile_checks"], 1)
        self.assertEqual(self.store.get("run-2")["comment_operations"]["reply-notice"]["comment_id"], "remote-3")
        self.assertNotIn("run-2", self.store.reply_notice_run_ids())

        # Direct send_reply_notice on unreadable page-1 also pauses without deleting, deferring, or incrementing.
        get_after_p2 = self.notion.comment_get_calls
        await worker.send_reply_notice(run1["id"])
        self.assertEqual(self.notion.comment_get_calls, get_after_p2)
        self.assertIn(run1["id"], self.store.reply_notices_due("2000-01-01T00:00:00+00:00"))
        self.assertEqual(self.store.get(run1["id"])["comment_operations"]["reply-notice"]["uncertain_reconcile_checks"], 1)
        self.assertGreater(get_after_p2, get_before)

        # Once page-1 becomes readable & open again, checks resume at 2/3 then 3/3 (count preserved across restarts!).
        self.notion.missing.discard("page-1")
        self.restart()
        await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertEqual(self.store.get(run1["id"])["comment_operations"]["reply-notice"]["uncertain_reconcile_checks"], 2)

        self.restart()
        self.reply_notices_due()
        with self.assertLogs("notion_agent.delivery", level="ERROR") as logs:
            await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertTrue(any("告警" in msg and "3/3" in msg for msg in logs.output))
        final_op = self.store.get(run1["id"])["comment_operations"]["reply-notice"]
        self.assertEqual(final_op["uncertain_reconcile_checks"], 3)
        self.assertTrue(final_op["uncertain_exhausted"])
        self.assertTrue(final_op["notice_stopped"])
        self.assertEqual(self.store.reply_notice_run_ids(), [])

    async def test_reply_notice_unknown_status_then_closed_cleans_up_on_restart_without_posting(self):
        self.notion.reply_fault = "dropped"
        await self.notice_first_worker().once()
        run1, = self.store.all()
        self.assertIn(run1["id"], self.store.reply_notice_run_ids())

        # Round 1: unreadable -> paused intact in reply_notice_outbox.
        self.notion.missing.add("page-1")
        self.restart()
        self.reply_notices_due()
        posts_before = len(self.notion.posts)
        get_before = self.notion.comment_get_calls
        await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertIn(run1["id"], self.store.reply_notices_due("2000-01-01T00:00:00+00:00"))
        self.assertEqual(len(self.notion.posts), posts_before)
        self.assertEqual(self.notion.comment_get_calls, get_before)

        # Round 2: readable & closed (放弃) after restart (even with future next_at) -> reconcile cleans outbox immediately.
        self.notion.missing.discard("page-1")
        self.notion.update("page-1", status="放弃")
        self.store.defer_reply_notice(run1["id"], "2099-01-01T00:00:00+00:00")
        self.restart()
        await Worker(self.config, self.notion, self.store, self.ready_runner).once()
        self.assertEqual(self.store.reply_notice_run_ids(), [])
        self.assertEqual(len(self.notion.posts), posts_before)
        self.assertEqual(self.notion.comment_get_calls, get_before)
        self.assertTrue(self.store.get(run1["id"])["comment_operations"]["reply-notice"]["notice_stopped"])


if __name__ == "__main__":
    unittest.main()
