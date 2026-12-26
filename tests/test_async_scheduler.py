import asyncio
import copy
import io
import json
import logging
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from notion_agent.config import initial, load, save
from notion_agent.notion import Notion, NotionError, rich, text_of, value
from notion_agent.store import Store
from notion_agent.timing import sanitize_notion_path, timing_scope
from notion_agent.worker import Worker, next_poll_delay
from tests.test_worker import FakeNotion, RemoteCommentNotion, page


def _parse_timing_logs(records):
    parsed = []
    for line in records:
        idx = line.find("timing {")
        if idx >= 0:
            parsed.append(json.loads(line[idx + len("timing "):]))
    return parsed


class AsyncSchedulerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.proj_a = self.root / "proj-a"
        self.proj_b = self.root / "proj-b"
        self.proj_c = self.root / "proj-c"
        for d in (self.proj_a, self.proj_b, self.proj_c):
            d.mkdir()
        self.path = self.root / "config.toml"
        data = initial()
        data.update(machine_id="test-machine", state_dir=str(self.root / "state"))
        data["agents"]["Codex"]["command"] = "/usr/bin/true"
        data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
        data["agents"]["Claude Code"]["enabled"] = True
        data["projects"] = {
            "proj-a": {"path": str(self.proj_a)},
            "proj-b": {"path": str(self.proj_b)},
            "proj-c": {"path": str(self.proj_c)},
        }
        save(data, self.path)
        self.config = load(self.path)
        self.store = Store(self.config.state_dir)
        first = page()
        first["properties"]["项目"] = {"type": "select", "select": {"name": "proj-a"}}
        self.notion = FakeNotion(first)
        self.calls = []

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def add_card(self, page_id, project, *, status="待办", priority="高", title=None):
        card = copy.deepcopy(self.notion.p)
        card["id"] = page_id
        card["properties"]["状态"] = {"type": "status", "status": {"name": status}}
        card["properties"]["项目"] = {"type": "select", "select": {"name": project}}
        card["properties"]["优先级"] = {"type": "select", "select": {"name": priority}}
        card["properties"]["最近运行 ID"] = {"type": "rich_text", "rich_text": []}
        card["properties"]["运行摘要"] = {"type": "rich_text", "rich_text": []}
        if title is not None:
            card["properties"]["任务"] = {"type": "title", "title": rich(title)}
        self.notion.extra_pages[page_id] = card
        return card

    def make_comment(self, text, cid, *, created=None):
        ts = created or (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
        return {
            "id": cid,
            "discussion_id": f"disc-{cid}",
            "created_time": ts,
            "created_by": {"id": "human-1", "type": "person"},
            "rich_text": rich(text),
        }

    async def fast_runner(self, config, run, store):
        self.calls.append(run["page_id"])
        run.update(
            exit_code=0,
            protocol_success=True,
            session_id=f"sess-{run['page_id']}-{len(self.calls)}",
            answer='已完成。\n{"task_outcome":"ready_for_review","tests":"通过","limitations":"无"}',
        )

    async def test_completed_background_card_followup_claims_queued_comment_without_poll(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def runner(config, run, store):
            started.set()
            await release.wait()
            await self.fast_runner(config, run, store)

        worker = Worker(self.config, self.notion, self.store, runner)
        self.store.db.execute(
            "UPDATE metadata SET value=? WHERE key='comments_since'",
            ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),),
        )
        self.store.db.commit()
        await worker.scan(background=True)
        await asyncio.wait_for(started.wait(), 2)
        first_job = next(iter(worker.jobs.values()))[1]
        queued = self.make_comment(
            "@claude 交付后立即检查",
            "queued-after-complete",
            created=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        )
        self.notion.incoming_comments = [queued]
        release.set()
        await first_job
        await worker.wait_for_background_tasks()
        followup_jobs = [job for _, job in list(worker.jobs.values())]
        if followup_jobs:
            await asyncio.gather(*followup_jobs)
        await worker.wait_for_background_tasks()

        self.assertEqual([run["agent"] for run in self.store.history("page-1")], ["Codex", "Claude Code"])
        self.assertTrue(self.store.triggered("page-1", queued["id"], "Claude Code"))

    async def test_followup_skips_card_rerouted_off_this_machine_without_comment_problem(self):
        worker = Worker(self.config, self.notion, self.store, self.fast_runner)
        await worker.scan()
        run = self.store.latest("page-1")
        self.notion.p["properties"]["项目"] = {"type": "select", "select": {"name": "other-project"}}
        self.notion.incoming_comments = [self.make_comment("@claude 不应接单", "off-machine")]

        await worker._run_card_followup("page-1", run["id"])

        self.assertFalse(any("暂未接单" in text for text in self.notion.comments.values()))
        self.assertEqual(len(self.store.history("page-1")), 1)

    async def test_slow_earlier_card_comment_read_does_not_delay_later_comment_or_todo_card(self):
        self.add_card("page-2", "proj-b", status="待我验收", title="评论触发快卡")
        self.add_card("page-3", "proj-c", status="待办", title="待办快卡")
        comment_2 = self.make_comment("@codex 立即处理快卡", "fast-c2")

        slow_entered = threading.Event()
        release_slow = threading.Event()
        page2_started = asyncio.Event()
        page3_started = asyncio.Event()

        def list_comments(page_id):
            if page_id == "page-1":
                slow_entered.set()
                if not release_slow.wait(5):
                    raise NotionError("slow page-1 timed out")
                return []
            if page_id == "page-2":
                return [comment_2]
            return []

        async def runner(config, run, store):
            if run["page_id"] == "page-2":
                page2_started.set()
            elif run["page_id"] == "page-3":
                page3_started.set()
            await self.fast_runner(config, run, store)

        self.notion.list_comments = list_comments
        worker = Worker(self.config, self.notion, self.store, runner)
        scan_task = asyncio.create_task(worker.scan(background=True))
        try:
            self.assertTrue(await asyncio.to_thread(slow_entered.wait, 2))
            # Both later cards (comment-triggered page-2 and todo page-3) must start BEFORE slow page-1 unblocks!
            await asyncio.wait_for(asyncio.gather(page2_started.wait(), page3_started.wait()), 2)
            self.assertFalse(scan_task.done())
        finally:
            release_slow.set()
            await scan_task
        await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
        await worker.wait_for_background_tasks()
        self.assertEqual(set(self.calls), {"page-1", "page-2", "page-3"})
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待我验收")
        self.assertEqual(value(self.notion.card("page-3"), "状态"), "待我验收")

    async def test_slow_accept_body_read_does_not_block_other_runnable_card_or_event_loop(self):
        self.add_card("page-2", "proj-b", status="待办", title="独立项目快卡")
        body_entered = threading.Event()
        release_body = threading.Event()
        page2_started = asyncio.Event()
        loop_ticks = 0

        def body(page_id):
            if page_id == "page-1":
                body_entered.set()
                if not release_body.wait(5):
                    raise NotionError("slow body timed out")
            return "正文内容"

        async def runner(config, run, store):
            if run["page_id"] == "page-2":
                page2_started.set()
            await self.fast_runner(config, run, store)

        async def ticker():
            nonlocal loop_ticks
            while not page2_started.is_set():
                loop_ticks += 1
                await asyncio.sleep(0.01)

        self.notion.body = body
        worker = Worker(self.config, self.notion, self.store, runner)
        tick_task = asyncio.create_task(ticker())
        scan_task = asyncio.create_task(worker.scan(background=True))
        try:
            self.assertTrue(await asyncio.to_thread(body_entered.wait, 2))
            await asyncio.wait_for(page2_started.wait(), 2)
            self.assertFalse(scan_task.done())
        finally:
            release_body.set()
            await scan_task
            tick_task.cancel()
            await asyncio.gather(tick_task, return_exceptions=True)
        await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
        await worker.wait_for_background_tasks()
        self.assertGreaterEqual(loop_ticks, 1)
        self.assertEqual(set(self.calls), {"page-1", "page-2"})

    async def test_slow_delivery_writeback_retry_does_not_block_runnable_cards_or_duplicate_deliver(self):
        self.add_card("page-2", "proj-a", status="待办", title="同目录可执行卡")
        self.add_card("page-3", "proj-b", status="待办", title="异目录可执行卡")

        # Seed page-1 with a sealed run waiting for delivery retry.
        self.notion.update("page-1", status="执行中", run_id="slow-deliver-run")
        run_dir = self.config.state_dir / "runs" / "slow-deliver-run"
        run_dir.mkdir(parents=True, exist_ok=True)
        self.store.put({
            "id": "slow-deliver-run",
            "page_id": "page-1",
            "phase": "delivering",
            "agent": "Codex",
            "machine": "test-machine",
            "primary": True,
            "updates_issue_status": True,
            "started_at": "2026-12-10T01:00:00+00:00",
            "ended_at": "2026-12-10T01:01:00+00:00",
            "run_dir": str(run_dir),
            "workspace": str(self.proj_a),
            "project_root": str(self.proj_a.resolve()),
            "project_settings": {"path": str(self.proj_a)},
            "snapshot": {"title": "慢回写卡", "project": "proj-a", "agent": "Codex"},
            "delivery_format": "page_timeline",
            "target_status": "待我验收",
            "timeline_answer": "结果正文",
            "timeline_meta": "2026-12-10 09:01 · 首轮交付",
            "reply_notice": "已将回复写入正文「对话记录」。",
            "comment_operations": {},
        })

        write_entered = threading.Event()
        release_write = threading.Event()
        write_calls = []
        orig_append = self.notion.append_timeline_entry

        def slow_append(section_id, author, meta, text, operation, persist):
            if text == "结果正文":
                write_calls.append(section_id)
                write_entered.set()
                if not release_write.wait(5):
                    raise NotionError("slow writeback timed out")
            return orig_append(section_id, author, meta, text, operation, persist)

        page2_started = asyncio.Event()
        page3_started = asyncio.Event()

        async def runner(config, run, store):
            if run["page_id"] == "page-2":
                page2_started.set()
            elif run["page_id"] == "page-3":
                page3_started.set()
            await self.fast_runner(config, run, store)

        self.notion.append_timeline_entry = slow_append
        worker = Worker(self.config, self.notion, self.store, runner)
        try:
            # First scan starts background delivery for page-1 AND immediately claims page-2 & page-3!
            await asyncio.wait_for(worker.scan(background=True), 2)
            self.assertTrue(await asyncio.to_thread(write_entered.wait, 2))
            await asyncio.wait_for(asyncio.gather(page2_started.wait(), page3_started.wait()), 2)

            # A second scan while page-1 delivery is STILL blocked must NOT start a duplicate delivery!
            await asyncio.wait_for(worker.scan(background=True), 2)
            self.assertEqual(len(write_calls), 1)
            self.assertIn("slow-deliver-run", worker.deliveries)
        finally:
            release_write.set()
            await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
            await worker.wait_for_background_tasks()

        self.assertEqual(len(write_calls), 1)
        self.assertEqual(self.store.get("slow-deliver-run")["phase"], "complete")
        self.assertEqual(value(self.notion.card("page-1"), "状态"), "待我验收")
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待我验收")
        self.assertEqual(value(self.notion.card("page-3"), "状态"), "待我验收")

    async def test_slow_stats_flush_does_not_delay_prompt_or_agent_start_in_background(self):
        self.config.execution_data_source_id = "records"
        stats_entered = threading.Event()
        release_stats = threading.Event()
        runner_started = asyncio.Event()
        orig_sync = self.notion.sync_execution

        def slow_sync(source, run, persist):
            stats_entered.set()
            if not release_stats.wait(5):
                raise NotionError("slow execution record")
            return orig_sync(source, run, persist)

        async def runner(config, run, store):
            self.assertTrue((Path(run["run_dir"]) / "prompt.txt").is_file())
            runner_started.set()
            await self.fast_runner(config, run, store)

        self.notion.sync_execution = slow_sync
        worker = Worker(self.config, self.notion, self.store, runner)
        try:
            await worker.scan(background=True)
            # Prompt & Agent MUST start without waiting for slow sync_execution!
            await asyncio.wait_for(runner_started.wait(), 2)
            self.assertTrue(await asyncio.to_thread(stats_entered.wait, 2))
            self.assertIsNotNone(worker.stats_task)
            self.assertFalse(worker.stats_task.done())
        finally:
            release_stats.set()
            await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
            await worker.wait_for_background_tasks()

        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_workspace_mutual_exclusion_under_concurrent_claims(self):
        # Two cards share the SAME direct workspace proj-a.
        self.add_card("page-2", "proj-a", status="待办", title="同目录第二张卡")
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        running_concurrently = 0
        max_concurrent = 0

        async def runner(config, run, store):
            nonlocal running_concurrently, max_concurrent
            running_concurrently += 1
            max_concurrent = max(max_concurrent, running_concurrently)
            self.calls.append(run["page_id"])
            if run["page_id"] == "page-1":
                first_started.set()
                await release_first.wait()
            try:
                run.update(
                    exit_code=0,
                    protocol_success=True,
                    session_id=f"sess-{run['page_id']}",
                    answer='完成。\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}',
                )
            finally:
                running_concurrently -= 1

        worker = Worker(self.config, self.notion, self.store, runner)
        with self.assertLogs("notion_agent.timing", level="INFO") as logs:
            await worker.scan(background=True)
            await asyncio.wait_for(first_started.wait(), 2)
            # Only page-1 should be running; page-2 must wait for proj-a!
            self.assertEqual(len(worker.jobs), 1)
            self.assertEqual(value(self.notion.card("page-1"), "状态"), "执行中")
            self.assertEqual(value(self.notion.card("page-2"), "状态"), "待办")

            # Another scan while page-1 is running must keep page-2 queued.
            await worker.scan(background=True)
            self.assertEqual(len(worker.jobs), 1)
            self.assertEqual(value(self.notion.card("page-2"), "状态"), "待办")

            release_first.set()
            await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
            await worker.wait_for_background_tasks()

            # Next scan picks up page-2 and logs queue_wait acquisition.
            await worker.scan(background=True)
            await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
            await worker.wait_for_background_tasks()

        self.assertEqual(max_concurrent, 1)
        self.assertEqual(self.calls, ["page-1", "page-2"])
        events = _parse_timing_logs(logs.output)
        queue_events = [e for e in events if e["event"] == "queue_wait" and e.get("page_id") == "page-2"]
        self.assertTrue(any(e.get("state") == "queued" for e in queue_events))
        self.assertTrue(any(e.get("state") == "acquired" and e.get("duration_ms", -1) >= 0 for e in queue_events))

    async def test_overlapping_scans_never_double_dispatch_mid_claim(self):
        body_entered = threading.Event()
        release_body = threading.Event()
        body_calls = []

        def slow_body(page_id):
            body_calls.append(page_id)
            body_entered.set()
            if not release_body.wait(5):
                raise NotionError("body timed out")
            return "正文"

        self.notion.body = slow_body
        worker = Worker(self.config, self.notion, self.store, self.fast_runner)
        scan1 = asyncio.create_task(worker.scan(background=True))
        try:
            self.assertTrue(await asyncio.to_thread(body_entered.wait, 2))
            # Fire two overlapping scans while page-1 is mid-claim!
            await asyncio.wait_for(worker.scan(background=True), 2)
            await asyncio.wait_for(worker.scan(background=True), 2)
        finally:
            release_body.set()
            await scan1
        await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
        await worker.wait_for_background_tasks()

        self.assertEqual(body_calls, ["page-1"])
        self.assertEqual(self.calls, ["page-1"])
        self.assertEqual(len(self.store.history("page-1")), 1)

    async def test_long_scan_avoids_extra_poll_wait_without_shortening_poll_interval(self):
        self.assertEqual(next_poll_delay(30, 0.0), 30.0)
        self.assertEqual(next_poll_delay(30, 22.0), 8.0)
        self.assertEqual(next_poll_delay(30, 45.0), 0.0)

        self.config.poll_seconds = 30
        worker = Worker(self.config, self.notion, self.store, self.fast_runner)
        clock = [100.0]
        scan_durations = [0.2, 22.0, 45.0]
        sleeps = []

        async def fake_scan(*, background=False):
            clock[0] += scan_durations.pop(0)

        async def fake_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) >= 3:
                raise asyncio.CancelledError

        async def idle_progress():
            await asyncio.Future()

        with (
            patch("notion_agent.worker.load", return_value=self.config),
            patch("notion_agent.worker.monotonic", side_effect=lambda: clock[0]),
            patch.object(worker, "scan", side_effect=fake_scan),
            patch.object(worker, "publish_progress", side_effect=idle_progress),
            patch("notion_agent.worker.asyncio.sleep", side_effect=fake_sleep),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await worker.serve()

        self.assertEqual(sleeps, [29.8, 8.0, 0.0])

    async def test_redundant_requests_eliminated_within_scan(self):
        self.add_card("page-2", "proj-b", status="待办", title="第二张卡")
        self.add_card("page-held", "proj-c", status="待办", title="本地挂起卡")
        self.store.put({"id": "held-1", "page_id": "page-held", "phase": "hold", "ended_at": "2026-12-10T00:00:00+00:00"})

        self.config.projects_data_source_id = "proj-ds"
        project_queries = 0

        def projects(source_id, machine_id, by_id=False):
            nonlocal project_queries
            project_queries += 1
            return {
                "proj-a": {"path": str(self.proj_a), "name": "proj-a", "machine_id": machine_id},
                "proj-b": {"path": str(self.proj_b), "name": "proj-b", "machine_id": machine_id},
                "proj-c": {"path": str(self.proj_c), "name": "proj-c", "machine_id": machine_id},
            }

        self.notion.projects = projects
        self.notion.register = lambda machine_id, keys: None
        comment_reads = []
        orig_comments = self.notion.list_comments

        def tracking_comments(pid):
            comment_reads.append(pid)
            return orig_comments(pid)

        self.notion.list_comments = tracking_comments

        worker = Worker(self.config, self.notion, self.store, self.fast_runner)
        await worker.scan(background=True)
        await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
        await worker.wait_for_background_tasks()

        # projects() queried ONCE for the whole scan (not re-queried inside accept() for page-1 & page-2).
        self.assertEqual(project_queries, 1)
        # Held card must NOT incur a wasted list_comments() call.
        self.assertNotIn("page-held", comment_reads)
        self.assertEqual(set(self.calls), {"page-1", "page-2"})

    async def test_users_me_cached_on_success_and_reused_across_comments(self):
        notion = RemoteCommentNotion(page())
        me_calls = 0
        orig_request = notion.request

        def counting_request(method, path, body=None):
            nonlocal me_calls
            if path == "users/me":
                me_calls += 1
            return orig_request(method, path, body)

        notion.request = counting_request
        op1, op2 = {}, {}
        notion.post_comment("page-1", "第一条通知", op1, lambda: None, display_name="调度程序")
        notion.post_comment("page-1", "第二条通知", op2, lambda: None, display_name="Codex")
        self.assertEqual(me_calls, 1)

    async def test_structured_timing_logs_correlate_and_sanitize_secrets(self):
        secret_token = "secret_super_token_xyz"
        secret_body = "CONFIDENTIAL_BODY_TEXT_12345"
        secret_comment = "PRIVATE_COMMENT_SECRET_67890"
        self.notion.body_text = secret_body
        self.notion.p["properties"]["状态"] = {"type": "status", "status": {"name": "待我验收"}}
        trigger = self.make_comment(
            f"@codex {secret_comment}",
            "c-timing-1",
            created=(datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(),
        )
        self.notion.incoming_comments = [trigger]
        self.store.db.execute(
            "UPDATE metadata SET value=? WHERE key='comments_since'",
            ((datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),),
        )
        self.store.db.commit()

        worker = Worker(self.config, self.notion, self.store, self.fast_runner)
        with self.assertLogs("notion_agent.timing", level="INFO") as logs:
            await worker.scan(background=True)
            await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
            await worker.wait_for_background_tasks()

        raw_log = "\n".join(logs.output)
        self.assertNotIn(secret_token, raw_log)
        self.assertNotIn(secret_body, raw_log)
        self.assertNotIn(secret_comment, raw_log)

        events = _parse_timing_logs(logs.output)
        by_event = {}
        for ev in events:
            by_event.setdefault(ev["event"], []).append(ev)

        for required in (
            "scan_round",
            "comment_discovered",
            "claim_verify",
            "agent_launch",
            "agent_execution",
            "delivery_writeback",
            "delivery_notice",
            "run_summary",
        ):
            self.assertIn(required, by_event, f"missing timing event {required}")

        scan_id = by_event["scan_round"][0]["scan_id"]
        run_id = self.store.latest("page-1")["id"]

        # Verify correlation across scan_id, page_id, and run_id.
        discovered = by_event["comment_discovered"][0]
        self.assertEqual(discovered["scan_id"], scan_id)
        self.assertEqual(discovered["page_id"], "page-1")
        self.assertEqual(discovered["clock"], "wall_clock_estimate")
        self.assertTrue(discovered["estimated"])
        self.assertGreaterEqual(discovered["comment_to_discovery_ms"], 0.0)

        verify = by_event["claim_verify"][0]
        self.assertEqual(verify["scan_id"], scan_id)
        self.assertEqual(verify["page_id"], "page-1")
        self.assertEqual(verify["run_id"], run_id)
        self.assertEqual(verify["clock"], "monotonic")
        self.assertEqual(verify["outcome"], "claimed")

        launch = by_event["agent_launch"][0]
        self.assertEqual(launch["run_id"], run_id)
        self.assertEqual(launch["clock"], "monotonic")
        self.assertIn("claim_to_prompt_ms", launch)

        delivery = by_event["delivery_writeback"][0]
        self.assertEqual(delivery["run_id"], run_id)
        self.assertEqual(delivery["clock"], "monotonic")
        self.assertEqual(delivery["outcome"], "completed")
        self.assertFalse(delivery["finish_to_delivery_estimated"])

        summary = by_event["run_summary"][0]
        self.assertEqual(summary["scan_id"], scan_id)
        self.assertEqual(summary["page_id"], "page-1")
        self.assertEqual(summary["run_id"], run_id)
        self.assertFalse(summary["total_run_estimated"])

    async def test_cancellation_and_restart_recover_cleanly(self):
        started = asyncio.Event()

        async def blocking_runner(config, run, store):
            run.update(phase="running", session_id="sess-before-stop")
            store.put(run)
            started.set()
            await asyncio.Future()

        worker = Worker(self.config, self.notion, self.store, blocking_runner)
        worker.config.poll_seconds = 30
        serve_task = asyncio.create_task(worker.serve())
        await asyncio.wait_for(started.wait(), 2)
        serve_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await serve_task

        self.assertEqual(worker.jobs, {})
        self.assertEqual(worker._claiming_pages, set())
        self.assertEqual(worker._workspace_reservations, {})
        run, = self.store.all(active=True)
        self.assertEqual(run["phase"], "delivering")

        # Restart a fresh Worker on the same SQLite store -> recovers and finishes delivery.
        self.store.close()
        self.store = Store(self.config.state_dir)
        restarted = Worker(self.config, self.notion, self.store, self.fast_runner)
        await restarted.scan(background=True)
        await restarted.wait_for_background_tasks()
        self.assertEqual(self.store.get(run["id"])["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "需处理")

    async def test_slow_reconcile_and_live_steer_do_not_delay_query_or_runnable_card_start(self):
        self.add_card("page-live", "proj-b", status="执行中", title="运行中慢评论卡")
        self.notion.update("page-live", status="执行中", run_id="live-run")
        self.add_card("page-ready", "proj-c", status="待办", title="立即可执行卡")
        self.notion.update("page-1", status="待我验收")

        # page-1 has pending stats so reconcile_pending_cards must read page-1.
        self.store.put(
            {
                "id": "hist-run", "page_id": "page-1", "phase": "complete",
                "agent": "Codex", "machine": "test-machine",
                "started_at": "2026-12-10T00:00:00+00:00", "ended_at": "2026-12-10T00:01:00+00:00",
                "snapshot": {"title": "历史卡", "project": "proj-a", "agent": "Codex"},
                "project_settings": {"path": str(self.proj_a)},
            },
            stats=[("timings", "page-1")],
        )

        hist_entered = threading.Event()
        release_hist = threading.Event()
        steer_entered = threading.Event()
        release_steer = threading.Event()
        query_started = asyncio.Event()
        ready_started = asyncio.Event()

        orig_page = self.notion.page
        orig_query = self.notion.query
        orig_comments = self.notion.list_comments
        loop = asyncio.get_running_loop()

        def slow_page(pid):
            if pid == "page-1":
                hist_entered.set()
                if not release_hist.wait(5):
                    raise NotionError("slow hist page timed out")
            return orig_page(pid)

        def tracking_query(*args, **kwargs):
            loop.call_soon_threadsafe(query_started.set)
            return orig_query(*args, **kwargs)

        def slow_comments(pid):
            if pid == "page-live":
                steer_entered.set()
                if not release_steer.wait(5):
                    raise NotionError("slow steer comments timed out")
            return orig_comments(pid)

        self.notion.page = slow_page
        self.notion.query = tracking_query
        self.notion.list_comments = slow_comments

        async def runner(config, run, store):
            if run["page_id"] == "page-ready":
                ready_started.set()
            await self.fast_runner(config, run, store)

        worker = Worker(self.config, self.notion, self.store, runner)
        live_gate = asyncio.Event()
        live_run = {
            "id": "live-run", "page_id": "page-live", "phase": "running",
            "agent": "Codex", "machine": "test-machine", "primary": True, "updates_issue_status": True,
            "started_at": "2026-12-10T00:00:00+00:00",
            "workspace": str(self.proj_b),
            "project_root": str(self.proj_b.resolve()),
            "project_settings": {"path": str(self.proj_b)},
            "snapshot": {"title": "运行中慢评论卡", "project": "proj-b", "agent": "Codex"},
        }
        self.store.put(live_run)
        live_job = asyncio.create_task(live_gate.wait())
        worker.jobs["live-run"] = (live_run, live_job)

        scan_task = asyncio.create_task(worker.scan(background=True))
        try:
            self.assertTrue(await asyncio.to_thread(hist_entered.wait, 2))
            self.assertTrue(await asyncio.to_thread(steer_entered.wait, 2))
            # Both board query AND runnable card execution MUST start BEFORE slow reconcile/steer unblock!
            await asyncio.wait_for(asyncio.gather(query_started.wait(), ready_started.wait()), 2)
            self.assertFalse(scan_task.done())
        finally:
            release_hist.set()
            release_steer.set()
            await scan_task
            live_gate.set()
            await live_job
            worker.jobs.pop("live-run", None)
            await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
            await worker.wait_for_background_tasks()

        self.assertEqual(self.calls, ["page-ready"])
        self.assertEqual(value(self.notion.card("page-ready"), "状态"), "待我验收")

    async def test_queued_background_delivery_rechecks_closed_card_before_writing_body(self):
        self.add_card("page-2", "proj-b", status="执行中", title="排队期间被关闭的卡")
        self.notion.update("page-1", status="执行中", run_id="deliv-1")
        self.notion.update("page-2", status="执行中", run_id="deliv-2")

        for run_id, pid, proj, proj_dir, answer in (
            ("deliv-1", "page-1", "proj-a", self.proj_a, "慢交付内容"),
            ("deliv-2", "page-2", "proj-b", self.proj_b, "不应写入已关闭卡片的内容"),
        ):
            rdir = self.config.state_dir / "runs" / run_id
            rdir.mkdir(parents=True, exist_ok=True)
            self.store.put({
                "id": run_id, "page_id": pid, "phase": "delivering",
                "agent": "Codex", "machine": "test-machine", "primary": True, "updates_issue_status": True,
                "started_at": "2026-12-10T01:00:00+00:00", "ended_at": "2026-12-10T01:01:00+00:00",
                "run_dir": str(rdir), "workspace": str(proj_dir),
                "project_root": str(proj_dir.resolve()),
                "project_settings": {"path": str(proj_dir)},
                "snapshot": {"title": pid, "project": proj, "agent": "Codex"},
                "delivery_format": "page_timeline", "target_status": "待我验收",
                "timeline_answer": answer, "timeline_meta": "2026-12-10 09:01 · 首轮交付",
                "reply_notice": "已将回复写入正文「对话记录」。", "comment_operations": {},
            })

        slot_held = threading.Event()
        release_slot = threading.Event()
        written_answers = []
        orig_append = self.notion.append_timeline_entry

        def tracked_append(section_id, author, meta, text, operation, persist):
            written_answers.append(text)
            if text == "慢交付内容":
                slot_held.set()
                if not release_slot.wait(5):
                    raise NotionError("slow delivery timed out")
            return orig_append(section_id, author, meta, text, operation, persist)

        self.notion.append_timeline_entry = tracked_append
        worker = Worker(self.config, self.notion, self.store, self.fast_runner)
        # Force concurrency=1 so deliv-2 queues behind deliv-1 after initial scan reconcile.
        worker._delivery_sem = asyncio.Semaphore(1)

        try:
            await worker.scan(background=True)
            self.assertTrue(await asyncio.to_thread(slot_held.wait, 2))
            self.assertIn("deliv-2", worker.deliveries)

            # Close page-2 in Notion WHILE deliv-2 is waiting on _delivery_sem!
            self.notion.update("page-2", status="完成")
        finally:
            release_slot.set()
            await worker.wait_for_background_tasks()

        # deliv-1 completed; deliv-2 re-read live page status, saw 完成, and wrote ZERO blocks/comments.
        self.assertEqual(written_answers, ["慢交付内容"])
        self.assertEqual(self.notion.page_blocks.get("page-2", []), [])
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "完成")
        self.assertEqual(self.store.get("deliv-2")["closed_status"], "完成")
        self.assertEqual(self.store.get("deliv-2")["phase"], "complete")

    async def test_real_execute_process_stamp_off_event_loop_and_distinguishes_launch_from_execution_timing(self):
        fake_cli = self.root / "fake_codex.py"
        fake_cli.write_text(
            f"#!{sys.executable}\n"
            "import json, sys, time\n"
            "_ = sys.stdin.read()\n"
            "print(json.dumps({'type': 'thread.started', 'thread_id': 'real-sess-1'}), flush=True)\n"
            "time.sleep(0.15)\n"
            "ans = '执行成功。\\n{\"task_outcome\":\"ready_for_review\",\"tests\":\"通过\",\"limitations\":\"无\"}'\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': ans}}), flush=True)\n"
            "print(json.dumps({'type': 'turn.completed'}), flush=True)\n"
        )
        fake_cli.chmod(fake_cli.stat().st_mode | stat.S_IXUSR)
        self.config.agents["Codex"]["command"] = str(fake_cli)
        self.config.agents["Codex"]["live_steer"] = False

        stamp_calls = [0]
        stamp_done_mono = []

        def slow_stamp(pid):
            stamp_calls[0] += 1
            if stamp_calls[0] == 1:
                time.sleep(0.3)
                stamp_done_mono.append(time.monotonic())
                return f"fake-stamp-{pid}"
            return ""

        max_gap_ms = 0.0
        stop_hb = asyncio.Event()

        async def heartbeat():
            nonlocal max_gap_ms
            prev = time.monotonic()
            while not stop_hb.is_set():
                await asyncio.sleep(0.02)
                cur = time.monotonic()
                max_gap_ms = max(max_gap_ms, (cur - prev) * 1000.0)
                prev = cur

        worker = Worker(self.config, self.notion, self.store)
        hb = asyncio.create_task(heartbeat())
        t0 = time.monotonic()
        try:
            with patch("notion_agent.runners.process_stamp", side_effect=slow_stamp), \
                    self.assertLogs("notion_agent.timing", level="INFO") as logs:
                await worker.scan(background=True)
                await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
                await worker.wait_for_background_tasks()
        finally:
            stop_hb.set()
            await hb
        total_ms = (time.monotonic() - t0) * 1000.0

        # Slow process_stamp (300ms) ran off the event loop, so heartbeat never stalled by 300ms.
        self.assertLess(max_gap_ms, 150.0)
        events = _parse_timing_logs(logs.output)
        launch_idx = next(i for i, e in enumerate(events) if e["event"] == "agent_launch")
        exec_idx = next(i for i, e in enumerate(events) if e["event"] == "agent_execution")
        self.assertLess(launch_idx, exec_idx)

        launch = events[launch_idx]
        execution = events[exec_idx]
        self.assertEqual(launch["outcome"], "running")
        # Startup timing includes the 300ms process_stamp handshake.
        self.assertGreaterEqual(launch["prompt_to_spawn_ms"], 280.0)
        self.assertGreaterEqual(launch["claim_to_running_ms"], launch["prompt_to_spawn_ms"])
        # Post-spawn execution timing is measured separately from startup (does not double-count startup).
        self.assertEqual(execution["outcome"], "succeeded")
        self.assertGreaterEqual(execution["duration_ms"], 0.0)
        self.assertLessEqual(launch["prompt_to_spawn_ms"] + execution["duration_ms"], total_ms + 50.0)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_background_recovery_does_not_seal_in_flight_claimed_run(self):
        self.add_card("page-claiming", "proj-b", status="待办", title="接单窗口中的新卡")
        self.notion.update("page-1", status="待我验收")
        self.store.put(
            {
                "id": "hist-run", "page_id": "page-1", "phase": "complete",
                "agent": "Codex", "machine": "test-machine",
                "started_at": "2026-12-10T00:00:00+00:00", "ended_at": "2026-12-10T00:01:00+00:00",
                "snapshot": {"title": "历史卡", "project": "proj-a", "agent": "Codex"},
                "project_settings": {"path": str(self.proj_a)},
            },
            stats=[("timings", "page-1")],
        )

        update_entered = threading.Event()
        release_update = threading.Event()
        orig_update = self.notion.update

        def paused_claim_update(pid, **kwargs):
            if pid == "page-claiming" and kwargs.get("status") == "执行中":
                update_entered.set()
                if not release_update.wait(5):
                    raise NotionError("claim update timed out")
            return orig_update(pid, **kwargs)

        self.notion.update = paused_claim_update
        worker = Worker(self.config, self.notion, self.store, self.fast_runner)
        scan1 = asyncio.create_task(worker.scan(background=True))
        try:
            # Wait until page-claiming has persisted phase="claimed" and is paused before jobs registration.
            self.assertTrue(await asyncio.to_thread(update_entered.wait, 2))
            saved = self.store.latest("page-claiming")
            self.assertIsNotNone(saved)
            self.assertEqual(saved["phase"], "claimed")
            self.assertNotIn(saved["id"], worker.jobs)
            self.assertIn(saved["id"], worker._in_flight_claims)

            # Trigger concurrent recovery AND an overlapping scan while page-claiming is in the claim window.
            await worker.recover_async(background=True)
            await worker.scan(background=True)

            still_claimed = self.store.get(saved["id"])
            self.assertEqual(still_claimed["phase"], "claimed")
            self.assertNotIn("error", still_claimed)
        finally:
            release_update.set()
            await scan1
        await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
        await worker.wait_for_background_tasks()

        final_run = self.store.latest("page-claiming")
        self.assertEqual(final_run["phase"], "complete")
        self.assertEqual(value(self.notion.card("page-claiming"), "状态"), "待我验收")
        self.assertEqual(self.calls, ["page-claiming"])
        self.assertEqual(worker._in_flight_claims, set())

        # A failed claim with no remote receipt is rolled back so the next scan can retry it.
        self.add_card("page-failed-claim", "proj-c", status="待办", title="接单失败卡")

        def fail_claim_update(pid, **kwargs):
            if pid == "page-failed-claim" and kwargs.get("status") == "执行中":
                raise NotionError("claim update response lost")
            return orig_update(pid, **kwargs)

        run_root = self.config.state_dir / "runs"
        before_run_dirs = set(run_root.iterdir()) if run_root.exists() else set()
        self.notion.update = fail_claim_update
        await worker.scan(background=True)
        self.assertIsNone(self.store.latest("page-failed-claim"))
        self.assertEqual(set(run_root.iterdir()), before_run_dirs)
        retry = self.store.get_network_retry("card", "page-failed-claim")
        self.assertEqual(retry["attempts"], 1)
        await worker.scan(background=True)
        self.assertEqual(self.store.get_network_retry("card", "page-failed-claim")["attempts"], 2)

        self.notion.update = orig_update
        await worker.scan(background=True)
        await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
        await worker.wait_for_background_tasks()
        recovered = self.store.latest("page-failed-claim")
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered["phase"], "complete")
        self.assertEqual(self.calls[-1], "page-failed-claim")
        self.assertIsNone(self.store.get_network_retry("card", "page-failed-claim"))

    def test_rollback_only_removes_pending_claims_and_their_own_directories(self):
        other_dir = self.root / "other"
        other_dir.mkdir()
        run = {"id": "other", "page_id": "page-1", "phase": "claimed", "run_dir": str(other_dir)}
        self.store.put(run)
        self.store.rollback_claim(run)
        self.assertIsNone(self.store.get(run["id"]))
        self.assertTrue(other_dir.is_dir())

        self.store.put(dict(run, phase="running"))
        self.store.rollback_claim(run)
        self.assertEqual(self.store.get(run["id"])["phase"], "running")

    async def test_comment_claim_without_remote_receipt_is_retried(self):
        trigger = self.make_comment("@codex 网络恢复后重试", "claim-retry-comment")
        self.notion.incoming_comments = [trigger]
        original = self.notion.update

        def fail_claim_update(pid, **kwargs):
            if pid == "page-1" and kwargs.get("status") == "执行中":
                raise NotionError("claim update response lost")
            return original(pid, **kwargs)

        self.notion.update = fail_claim_update
        worker = Worker(self.config, self.notion, self.store, self.fast_runner)
        await worker.scan(background=True)
        self.assertEqual(self.store.history("page-1"), [])
        self.assertFalse(self.store.triggered("page-1", trigger["id"], "Codex"))
        self.assertTrue(self.store.get_network_retry("card", "page-1")["data"]["known_pending"])

        self.notion.update = original
        await worker.scan(background=True)
        await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
        await worker.wait_for_background_tasks()
        run = self.store.latest("page-1")
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(self.calls, ["page-1"])
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_claim_and_receipt_reads_both_fail_until_recovery(self):
        self.add_card("page-deferred-claim", "proj-b", status="待办", title="延迟核对卡")
        original_update = self.notion.update
        original_page = self.notion.page
        probe = {"fail": False}

        def fail_claim_update(pid, **kwargs):
            if pid == "page-deferred-claim" and kwargs.get("status") == "执行中":
                probe["fail"] = True
                raise NotionError("claim update response lost")
            return original_update(pid, **kwargs)

        def fail_receipt_read(pid):
            if pid == "page-deferred-claim" and probe["fail"]:
                probe["fail"] = False
                raise NotionError("claim receipt read unavailable")
            return original_page(pid)

        self.notion.update = fail_claim_update
        self.notion.page = fail_receipt_read
        worker = Worker(self.config, self.notion, self.store, self.fast_runner)
        await worker.scan(background=True)
        pending = self.store.latest("page-deferred-claim")
        self.assertIsNotNone(pending)
        self.assertEqual(pending["phase"], "claimed")

        self.notion.update = original_update
        self.notion.page = original_page
        self.calls.clear()
        await worker.scan(background=True)
        await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
        await worker.wait_for_background_tasks()
        recovered = self.store.latest("page-deferred-claim")
        self.assertEqual(recovered["phase"], "complete")
        self.assertEqual(self.calls, ["page-deferred-claim"])
        self.assertEqual(value(self.notion.card("page-deferred-claim"), "状态"), "待我验收")

    async def test_stale_execution_stats_cannot_restore_hold_phase(self):
        self.config.execution_data_source_id = "records"
        run = {
            "id": "stale-stats-run", "page_id": "page-1", "phase": "delivering",
            "started_at": "2026-12-10T01:00:00+00:00",
            "ended_at": "2026-12-10T01:01:00+00:00", "target_status": "需处理",
            "agent": "Codex", "machine": "test-machine", "snapshot": {"title": "统计竞态"},
        }
        self.store.put(run, stats=[("execution", run["id"])])
        entered = threading.Event()
        release = threading.Event()

        def paused_sync(source, target, persist):
            # A run snapshot may be taken between the create attempt and its receipt.
            target["execution_record"] = {"source_id": source, "attempted": True}
            persist()
            entered.set()
            self.assertTrue(release.wait(2))
            target["execution_record"]["page_id"] = "remote-record"
            persist()

        self.notion.sync_execution = paused_sync
        worker = Worker(self.config, self.notion, self.store)
        flush = asyncio.create_task(worker.flush_stats_async())
        self.assertTrue(await asyncio.to_thread(entered.wait, 2))
        held = self.store.get(run["id"])
        held.update(phase="hold", error="等待人工对账")
        self.store.put(held)
        release.set()
        await flush

        saved = self.store.get(run["id"])
        self.assertEqual(saved["phase"], "hold")
        self.assertEqual(saved["execution_record"]["page_id"], "remote-record")
        self.assertNotIn("page_id", held["execution_record"])

        for stale in (run, held):
            self.store.put(dict(stale, phase="complete"))
            updated = self.store.get(run["id"])
            self.assertEqual(updated["phase"], "complete")
            self.assertEqual(updated["execution_record"], saved["execution_record"])

    async def test_delivery_retry_page_read_failure_increments_attempts_only_once_per_scan(self):
        self.notion.update("page-1", status="执行中", run_id="retry-count-run")
        run_dir = self.config.state_dir / "runs" / "retry-count-run"
        run_dir.mkdir(parents=True, exist_ok=True)
        self.store.put({
            "id": "retry-count-run",
            "page_id": "page-1",
            "phase": "delivering",
            "agent": "Codex",
            "machine": "test-machine",
            "primary": True,
            "updates_issue_status": True,
            "started_at": "2026-12-10T01:00:00+00:00",
            "ended_at": "2026-12-10T01:01:00+00:00",
            "run_dir": str(run_dir),
            "workspace": str(self.proj_a),
            "project_root": str(self.proj_a.resolve()),
            "project_settings": {"path": str(self.proj_a)},
            "snapshot": {"title": "重试计数卡", "project": "proj-a", "agent": "Codex"},
            "delivery_format": "page_timeline",
            "target_status": "待我验收",
            "timeline_answer": "结果正文",
            "timeline_meta": "2026-12-10 09:01 · 首轮交付",
            "reply_notice": "已将回复写入正文「对话记录」。",
            "comment_operations": {},
        })

        orig_page = self.notion.page
        fail_reads = [True]

        def flaky_page(pid):
            if pid == "page-1" and fail_reads[0]:
                raise NotionError("Notion GET pages/page-1: HTTP 502")
            return orig_page(pid)

        self.notion.page = flaky_page
        worker = Worker(self.config, self.notion, self.store, self.fast_runner)

        await worker.scan(background=True)
        self.assertEqual(self.store.get("retry-count-run")["delivery_attempts"], 1)
        self.assertEqual(self.store.get("retry-count-run")["phase"], "delivering")

        await worker.scan(background=True)
        self.assertEqual(self.store.get("retry-count-run")["delivery_attempts"], 2)

        # Once page read recovers, background delivery finishes cleanly.
        fail_reads[0] = False
        await worker.scan(background=True)
        await worker.wait_for_background_tasks()
        self.assertEqual(self.store.get("retry-count-run")["phase"], "complete")
        self.assertEqual(value(self.notion.card("page-1"), "状态"), "待我验收")

    async def test_guarded_hold_run_still_delivers_other_pending_card_without_claiming_new_tasks(self):
        self.add_card("page-2", "proj-b", status="执行中", title="待补交卡片")
        self.add_card("page-3", "proj-c", status="待办", title="不应接单的新卡")

        # page-1: unsealed hold run that guards the machine against claiming new tasks.
        self.notion.update("page-1", status="执行中", run_id="hold-guard-run")
        hold_dir = self.config.state_dir / "runs" / "hold-guard-run"
        hold_dir.mkdir(parents=True, exist_ok=True)
        self.store.put({
            "id": "hold-guard-run",
            "page_id": "page-1",
            "phase": "hold",
            "agent": "Codex",
            "machine": "test-machine",
            "primary": True,
            "updates_issue_status": True,
            "started_at": "2026-12-10T01:00:00+00:00",
            "run_dir": str(hold_dir),
            "workspace": str(self.proj_a),
            "project_root": str(self.proj_a.resolve()),
            "project_settings": {"path": str(self.proj_a)},
            "snapshot": {"title": "锁机卡", "project": "proj-a", "agent": "Codex"},
            "error": "人工对账",
        })

        # page-2: sealed delivering run that must still be retried/delivered while guarded.
        self.notion.update("page-2", status="执行中", run_id="deliv-while-guarded")
        deliv_dir = self.config.state_dir / "runs" / "deliv-while-guarded"
        deliv_dir.mkdir(parents=True, exist_ok=True)
        self.store.put({
            "id": "deliv-while-guarded",
            "page_id": "page-2",
            "phase": "delivering",
            "agent": "Codex",
            "machine": "test-machine",
            "primary": True,
            "updates_issue_status": True,
            "started_at": "2026-12-10T01:00:00+00:00",
            "ended_at": "2026-12-10T01:02:00+00:00",
            "run_dir": str(deliv_dir),
            "workspace": str(self.proj_b),
            "project_root": str(self.proj_b.resolve()),
            "project_settings": {"path": str(self.proj_b)},
            "snapshot": {"title": "待补交卡片", "project": "proj-b", "agent": "Codex"},
            "delivery_format": "page_timeline",
            "target_status": "待我验收",
            "timeline_answer": "补交成功正文",
            "timeline_meta": "2026-12-10 09:02 · 首轮交付",
            "reply_notice": "已将回复写入正文「对话记录」。",
            "comment_operations": {},
        })

        worker = Worker(self.config, self.notion, self.store, self.fast_runner)
        claimed = await worker.scan(background=True)
        await worker.wait_for_background_tasks()

        self.assertEqual(claimed, [])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.get("hold-guard-run")["phase"], "hold")
        self.assertEqual(self.store.get("deliv-while-guarded")["phase"], "complete")
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待我验收")
        self.assertEqual(value(self.notion.card("page-3"), "状态"), "待办")

        # Second scan remains guarded and does not claim page-3.
        claimed_again = await worker.scan(background=True)
        await worker.wait_for_background_tasks()
        self.assertEqual(claimed_again, [])
        self.assertEqual(self.calls, [])
        self.assertEqual(value(self.notion.card("page-3"), "状态"), "待办")

    async def test_late_progress_writeback_cannot_overwrite_final_delivery_summary(self):
        # Part A: flush_progress_async reads a stale "执行中" page snapshot while the job completes
        # and writes the final summary; after page() returns, stale progress must be discarded.
        runner_entered = asyncio.Event()
        release_runner = asyncio.Event()
        page_read_paused = threading.Event()
        release_page_read = threading.Event()
        async def controlled_runner(config, run, store):
            from notion_agent.progress import write_progress
            run["phase"] = "running"
            store.put(run)
            write_progress(
                50,
                5,
                "正在执行中段步骤",
                env={"NOTION_AGENT_RUN_DIR": run["run_dir"], "NOTION_AGENT_RUN_ID": run["id"], "NOTION_AGENT_ATTEMPT": "0"},
            )
            runner_entered.set()
            await release_runner.wait()
            await self.fast_runner(config, run, store)

        orig_page = self.notion.page
        orig_update = self.notion.update
        intercept_next_page = [False]
        summary_writes: list[tuple[str, str | None, str | None]] = []

        def tracked_page(pid):
            snap = orig_page(pid)
            if pid == "page-1" and intercept_next_page[0]:
                intercept_next_page[0] = False
                stale = copy.deepcopy(snap)
                page_read_paused.set()
                if not release_page_read.wait(5):
                    raise NotionError("paused page read timed out")
                return stale
            return snap

        def tracked_update(pid, status=None, summary=None, run_id=None):
            if pid == "page-1" and summary is not None:
                summary_writes.append((pid, status, summary))
            return orig_update(pid, status=status, summary=summary, run_id=run_id)

        self.notion.page = tracked_page
        self.notion.update = tracked_update

        worker = Worker(self.config, self.notion, self.store, controlled_runner)
        claimed = await worker.scan(background=True)
        self.assertEqual(len(claimed), 1)
        await asyncio.wait_for(runner_entered.wait(), 2)
        run_id = next(iter(worker.jobs))

        intercept_next_page[0] = True
        progress_task = asyncio.create_task(worker.flush_progress_async())
        try:
            self.assertTrue(await asyncio.to_thread(page_read_paused.wait, 2))
            # While progress writeback is paused after reading stale "执行中", complete the job & deliver.
            release_runner.set()
            _, job_task = worker.jobs[run_id]
            await asyncio.wait_for(job_task, 5)
            await worker.wait_for_background_tasks()
            self.assertEqual(self.store.get(run_id)["phase"], "complete")
            self.assertEqual(value(self.notion.card("page-1"), "状态"), "待我验收")
        finally:
            release_page_read.set()
            await asyncio.wait_for(progress_task, 5)

        final_summary = value(self.notion.card("page-1"), "运行摘要")
        self.assertNotIn("正在执行中段步骤", final_summary)
        self.assertEqual(summary_writes[-1][1], "待我验收")
        self.assertNotIn("正在执行中段步骤", summary_writes[-1][2] or "")
        self.assertEqual(self.store.get(run_id)["phase"], "complete")

        # Part B: flush_progress_async is already inside notion.update(summary=progress) when delivery
        # tries to write the final summary; per-page lock must serialize them as progress -> final.
        self.add_card("page-2", "proj-b", status="待办", title="进度与终态锁序测试卡")
        runner2_entered = asyncio.Event()
        release_runner2 = asyncio.Event()
        update_paused = threading.Event()
        release_update = threading.Event()
        writes_page2: list[tuple[str | None, str]] = []

        async def controlled_runner2(config, run, store):
            from notion_agent.progress import write_progress
            run["phase"] = "running"
            store.put(run)
            write_progress(
                50,
                5,
                "正在执行中段步骤",
                env={"NOTION_AGENT_RUN_DIR": run["run_dir"], "NOTION_AGENT_RUN_ID": run["id"], "NOTION_AGENT_ATTEMPT": "0"},
            )
            runner2_entered.set()
            await release_runner2.wait()
            await self.fast_runner(config, run, store)

        def tracked_update_b(pid, status=None, summary=None, run_id=None):
            if pid == "page-2" and summary is not None:
                if status is None and "正在执行中段步骤" in summary:
                    update_paused.set()
                    if not release_update.wait(5):
                        raise NotionError("paused progress update timed out")
                writes_page2.append((status, summary))
            return orig_update(pid, status=status, summary=summary, run_id=run_id)

        self.notion.page = orig_page
        self.notion.update = tracked_update_b

        worker2 = Worker(self.config, self.notion, self.store, controlled_runner2)
        claimed2 = await worker2.scan(background=True)
        self.assertEqual(len(claimed2), 1)
        await asyncio.wait_for(runner2_entered.wait(), 2)
        run2_id = next(iter(worker2.jobs))

        progress_task2 = asyncio.create_task(worker2.flush_progress_async())
        try:
            self.assertTrue(await asyncio.to_thread(update_paused.wait, 2))
            # Job finishes while progress update holds the page lock; delivery must wait until it exits.
            release_runner2.set()
            await asyncio.sleep(0.05)
        finally:
            release_update.set()
            await asyncio.wait_for(progress_task2, 5)
        _, job_task2 = worker2.jobs.get(run2_id, (None, None))
        if job_task2 is not None:
            await asyncio.wait_for(job_task2, 5)
        await worker2.wait_for_background_tasks()

        self.assertEqual(self.store.get(run2_id)["phase"], "complete")
        progress_indices = [i for i, (st, sm) in enumerate(writes_page2) if st is None and "正在执行中段步骤" in sm]
        final_indices = [i for i, (st, _sm) in enumerate(writes_page2) if st == "待我验收"]
        self.assertTrue(progress_indices, writes_page2)
        self.assertTrue(final_indices, writes_page2)
        self.assertLess(progress_indices[-1], final_indices[-1], writes_page2)
        self.assertNotIn("正在执行中段步骤", value(self.notion.card("page-2"), "运行摘要"))

    async def test_delivery_waiting_on_page_lock_rechecks_manual_close_before_updating_status(self):
        runner_entered = asyncio.Event()
        release_runner = asyncio.Event()
        progress_update_paused = threading.Event()
        release_progress_update = threading.Event()
        timeline_written = threading.Event()
        async def controlled_runner(config, run, store):
            from notion_agent.progress import write_progress
            run["phase"] = "running"
            store.put(run)
            write_progress(
                70,
                2,
                "进度持锁测试",
                env={"NOTION_AGENT_RUN_DIR": run["run_dir"], "NOTION_AGENT_RUN_ID": run["id"], "NOTION_AGENT_ATTEMPT": "0"},
            )
            runner_entered.set()
            await release_runner.wait()
            await self.fast_runner(config, run, store)

        orig_update = self.notion.update
        orig_append = self.notion.append_timeline_entry
        status_writes: list[tuple[str | None, str | None]] = []

        def tracked_append(*args, **kwargs):
            res = orig_append(*args, **kwargs)
            timeline_written.set()
            return res

        def tracked_update(pid, status=None, summary=None, run_id=None):
            if pid == "page-1":
                if status is None and summary and "进度持锁测试" in summary:
                    progress_update_paused.set()
                    if not release_progress_update.wait(5):
                        raise NotionError("paused progress update timed out")
                elif status is not None:
                    status_writes.append((status, summary))
            return orig_update(pid, status=status, summary=summary, run_id=run_id)

        self.notion.update = tracked_update
        self.notion.append_timeline_entry = tracked_append

        worker = Worker(self.config, self.notion, self.store, controlled_runner)
        claimed = await worker.scan(background=True)
        self.assertEqual(len(claimed), 1)
        await asyncio.wait_for(runner_entered.wait(), 2)
        run_id = next(iter(worker.jobs))
        _, job_task = worker.jobs[run_id]

        # Hold _page_update_lock("page-1") inside flush_progress_async's notion.update().
        progress_task = asyncio.create_task(worker.flush_progress_async())
        try:
            self.assertTrue(await asyncio.to_thread(progress_update_paused.wait, 2))
            # Let runner finish and write timeline body, then block waiting on _page_update_lock("page-1").
            release_runner.set()
            self.assertTrue(await asyncio.to_thread(timeline_written.wait, 2))
            await asyncio.sleep(0.05)
            # While delivery is waiting for the page lock, user manually closes the card to 「放弃」.
            orig_update("page-1", status="放弃")
        finally:
            release_progress_update.set()
            await asyncio.wait_for(progress_task, 5)

        await asyncio.wait_for(job_task, 5)
        await worker.wait_for_background_tasks()

        # Final delivery must re-read Notion after acquiring the lock, observe 「放弃」, and NOT overwrite it.
        self.assertEqual(value(self.notion.card("page-1"), "状态"), "放弃")
        self.assertFalse(any(st == "待我验收" for st, _ in status_writes), status_writes)
        stored = self.store.get(run_id)
        self.assertEqual(stored["phase"], "complete")
        self.assertEqual(stored.get("closed_status"), "放弃")


class ConcurrencyAndSanitizationUnitTests(unittest.TestCase):
    def test_sanitize_notion_path_strips_ids_and_queries(self):
        self.assertEqual(sanitize_notion_path("comments?block_id=abc&start_cursor=xyz"), "comments")
        self.assertEqual(sanitize_notion_path("pages/12345678-1234-1234-1234-123456789abc"), "pages/{id}")
        self.assertEqual(sanitize_notion_path("blocks/blk-99/children?page_size=100"), "blocks/{id}/children")
        self.assertEqual(sanitize_notion_path("data_sources/ds-1/query"), "data_sources/{id}/query")
        self.assertEqual(sanitize_notion_path("users/me"), "users/me")
        self.assertEqual(sanitize_notion_path("users/user-99"), "users/{id}")

    def test_notion_client_bounds_in_flight_concurrency_coordinates_429_and_logs_timing(self):
        secret_token = "secret_live_notion_token_999"
        client = Notion(secret_token, "ds-1", min_request_interval=0.005, max_in_flight=3)
        lock = threading.Lock()
        in_flight = 0
        peak_in_flight = 0
        rate_limited_once = False

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"ok": true}'

        def fake_urlopen(req, timeout=None):
            nonlocal in_flight, peak_in_flight, rate_limited_once
            with lock:
                in_flight += 1
                peak_in_flight = max(peak_in_flight, in_flight)
                trigger_429 = not rate_limited_once
                if trigger_429:
                    rate_limited_once = True
            try:
                time.sleep(0.02)
                if trigger_429:
                    raise urllib.error.HTTPError(
                        req.full_url, 429, "Too Many Requests", {"Retry-After": "0.03"}, io.BytesIO(b"")
                    )
                return FakeResponse()
            finally:
                with lock:
                    in_flight -= 1

        results = []
        errors = []

        def worker_call(idx):
            try:
                with timing_scope(scan_id="scan-rate", page_id=f"page-{idx}", phase="test"):
                    results.append(client.request("GET", f"pages/page-{idx}?secret_cursor=hide_me"))
            except Exception as exc:
                errors.append(exc)

        with patch("notion_agent.notion.urllib.request.urlopen", side_effect=fake_urlopen), \
                self.assertLogs("notion_agent.timing", level="INFO") as logs:
            threads = [threading.Thread(target=worker_call, args=(i,)) for i in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 10)
        self.assertLessEqual(peak_in_flight, 3)

        raw = "\n".join(logs.output)
        self.assertNotIn(secret_token, raw)
        self.assertNotIn("hide_me", raw)
        events = _parse_timing_logs(logs.output)
        req_events = [e for e in events if e["event"] == "notion_request"]
        self.assertEqual(len(req_events), 10)
        self.assertTrue(any(e["retries"] >= 1 and e["retry_wait_ms"] >= 20.0 for e in req_events))
        self.assertTrue(all(e["endpoint"] == "pages/{id}" and e["scan_id"] == "scan-rate" for e in req_events))

    def test_sqlite_store_thread_safety_under_concurrent_access(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td))
            self.addCleanup(store.close)
            errors = []

            def hammer(tid):
                try:
                    for i in range(25):
                        run_id = f"run-{tid}-{i}"
                        page_id = f"page-{tid}-{i}"
                        run = {
                            "id": run_id,
                            "page_id": page_id,
                            "phase": "complete",
                            "agent": "Codex",
                            "started_at": "2026-12-10T00:00:00+00:00",
                            "ended_at": "2026-12-10T00:00:10+00:00",
                        }
                        store.put(run, stats=[("execution", run_id)], claim_notice=True)
                        store.save_metadata(f"k-{tid}-{i}", {"v": i})
                        store.record_network_retry("card", page_id, "等待接单", "timeout", "2026-12-10T00:00:01+00:00")
                        self.assertEqual(store.get(run_id)["id"], run_id)
                        self.assertEqual(len(store.history(page_id)), 1)
                        store.claim_notice_done(run_id)
                        store.clear_network_retry("card", page_id)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=hammer, args=(tid,)) for tid in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)

            self.assertEqual(errors, [])
            self.assertEqual(len(store.all()), 200)


if __name__ == "__main__":
    unittest.main()
