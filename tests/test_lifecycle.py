import asyncio
import copy
import json
import os
import signal
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from notion_agent.config import initial, load, save
from notion_agent.lifecycle import (
    CLOSED,
    CLOSED_STATUSES,
    Lifecycle,
    is_closed_status,
)
from notion_agent.markdown import TIMELINE_SECTION_TITLE, heading_block, timeline_entry_block
from notion_agent.notion import CommentWriteUncertain, NotionError, rich, value
from notion_agent.runners import execute, process_stamp
from notion_agent.store import Store
from notion_agent.worker import Worker

from tests.test_worker import FakeNotion, RemoteCommentNotion, page


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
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
        self.notion = FakeNotion(page())
        self.calls = 0

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def restart(self):
        self.store.db.close()
        self.store = Store(self.config.state_dir)

    async def fake_runner(self, config, run, store):
        self.calls += 1
        run.update(
            exit_code=0,
            protocol_success=True,
            session_id=run.get("resume_session_id") or f"{run['agent'].lower().replace(' ', '-')}-session-{self.calls}",
            answer='结论：通过。\n{"task_outcome":"ready_for_review","tests":"模拟验证通过","limitations":"无"}',
        )

    def worker(self, runner=None):
        return Worker(self.config, self.notion, self.store, runner or self.fake_runner)

    def add_card(self, page_id, project="demo", *, status="待办", title=None, agent="Codex"):
        card = copy.deepcopy(self.notion.p)
        card["id"] = page_id
        card["properties"]["状态"] = {"type": "status", "status": {"name": status}}
        card["properties"]["项目"] = {"type": "select", "select": {"name": project}}
        card["properties"]["执行 Agent"] = {"type": "select", "select": {"name": agent}}
        card["properties"]["最近运行 ID"] = {"type": "rich_text", "rich_text": []}
        card["properties"]["运行摘要"] = {"type": "rich_text", "rich_text": []}
        if title is not None:
            card["properties"]["任务"] = {"type": "title", "title": rich(title)}
        self.notion.extra_pages[page_id] = card
        return card

    def make_comment(self, text, cid, *, created="2026-12-10T10:00:00Z", discussion_id="human-thread"):
        return {
            "id": cid,
            "discussion_id": discussion_id,
            "created_time": created,
            "created_by": {"id": "human", "type": "person"},
            "rich_text": rich(text),
        }

    def enable_fake_worktrees(self):
        (self.root / ".notion-agent.toml").write_text('[workspace]\nprovider = "worktree"\n')
        created = {}
        base = "b" * 40

        def git(root, env, *args, failure):
            if args == ("rev-parse", "--show-toplevel"):
                resolved = Path(root).resolve()
                for path in tuple(created):
                    wt = Path(path).resolve()
                    if resolved == wt or resolved.is_relative_to(wt):
                        return str(wt) + "\n"
                return str(self.root.resolve()) + "\n"
            if args == ("rev-parse", "--path-format=absolute", "--git-common-dir"):
                return str(self.root / ".git") + "\n"
            if args == ("worktree", "list", "--porcelain", "-z"):
                return "".join(
                    f"worktree {path}\0HEAD {base}\0branch refs/heads/{branch}\0\0"
                    for path, branch in tuple(created.items())
                )
            if args == ("rev-parse", "--verify", "HEAD^{commit}"):
                return base + "\n"
            operation, add, flag, branch, separator, path, commit = args
            self.assertEqual((operation, add, flag, separator, commit), ("worktree", "add", "-b", "--", base))
            Path(path).mkdir(parents=True, exist_ok=True)
            (Path(path) / ".git").write_text("fake git registration")
            created[path] = branch
            return ""

        patcher = patch("notion_agent.workspace._git", side_effect=git)
        patcher.start()
        self.addCleanup(patcher.stop)
        return created

    def write_fake_cli(self, name, body):
        script = self.root / name
        script.write_text("#!/usr/bin/env python3\n" + body)
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    async def test_abandoned_iopmp_stock_recovery_stops_legacy_auxiliary_delivery_and_preserves_state(self):
        """Simulate the abandoned IOPMP fix card with a legacy auxiliary run waiting on reply-notice."""
        self.config.execution_data_source_id = "records"
        self.notion = RemoteCommentNotion(page())
        iopmp_id = "iopmp-fix-page"
        iopmp = self.add_card(iopmp_id, status="放弃", title="修复 IOPMP 权限校验异常")
        iopmp["properties"]["最近运行 ID"] = {"type": "rich_text", "rich_text": rich("iopmp-owner-run")}
        iopmp["properties"]["运行摘要"] = {"type": "rich_text", "rich_text": rich("用户已放弃")}
        iopmp["last_edited_time"] = "2026-12-10T10:00:00Z"

        # Existing Notion page body already has the written timeline entry from before abandonment.
        section_id = self.notion._materialize_blocks(
            iopmp_id, [heading_block(2, TIMELINE_SECTION_TITLE, toggleable=True)]
        )[0]
        entry_id = self.notion._materialize_blocks(
            section_id, [timeline_entry_block("Claude Code", "2026-12-10 09:50 · 续聊回复", "IOPMP 审查意见已写入正文")]
        )[0]
        body_snapshot_before = copy.deepcopy(self.notion.page_blocks[iopmp_id])
        section_snapshot_before = copy.deepcopy(self.notion.page_blocks[section_id])

        # Open sibling card should continue working normally.
        self.notion.p["properties"]["状态"]["status"]["name"] = "待办"
        self.notion.p["properties"]["任务"]["title"] = rich("正常开放任务")

        # Create preserved local worktree and run directory for IOPMP card.
        wt_dir = self.config.state_dir / "worktrees" / iopmp_id
        wt_dir.mkdir(parents=True, mode=0o700)
        (wt_dir / "iopmp_patch.c").write_text("// preserved local edits\n")
        aux_run_dir = self.config.state_dir / "runs" / "iopmp-aux-run"
        aux_run_dir.mkdir(parents=True, mode=0o700)

        snapshot = {
            "title": "修复 IOPMP 权限校验异常",
            "body": "修复 IOPMP",
            "machine": "test-machine",
            "agent": "Codex",
            "project": "demo",
            "kind": "代码",
            "delegation_allowed": True,
        }
        # Prior completed primary run.
        self.store.put({
            "id": "iopmp-owner-run",
            "page_id": iopmp_id,
            "phase": "complete",
            "primary": True,
            "agent": "Codex",
            "machine": "test-machine",
            "session_id": "codex-iopmp-session",
            "started_at": "2026-12-10T09:00:00+00:00",
            "ended_at": "2026-12-10T09:20:00+00:00",
            "snapshot": snapshot,
            "project_settings": {"path": str(self.root)},
            "project_root": str(self.root.resolve()),
            "workspace": str(wt_dir),
            "workspace_ready": True,
            "workspace_branch": "notion-agent/iopmp-fix",
            "workspace_base": "a" * 40,
            "answer": "首轮修复结论",
            "actions": [{"kind": "派单", "agent": "Claude Code", "task": "审查 IOPMP 修复"}],
        })
        # Legacy auxiliary Agent run: primary=False, NO updates_issue_status field, stuck delivering reply-notice.
        legacy_aux = {
            "id": "iopmp-aux-run",
            "page_id": iopmp_id,
            "phase": "delivering",
            "primary": False,
            "agent": "Claude Code",
            "route_agent": "Codex",
            "machine": "test-machine",
            "session_id": "claude-iopmp-session",
            "run_dir": str(aux_run_dir),
            "started_at": "2026-12-10T09:30:00+00:00",
            "ended_at": "2026-12-10T09:50:00+00:00",
            "snapshot": snapshot,
            "project_settings": {"path": str(self.root)},
            "project_root": str(self.root.resolve()),
            "workspace": str(wt_dir),
            "workspace_ready": True,
            "workspace_branch": "notion-agent/iopmp-fix",
            "workspace_base": "a" * 40,
            "delivery_format": "page_timeline",
            "answer": "IOPMP 审查意见已写入正文",
            "timeline_answer": "IOPMP 审查意见已写入正文",
            "timeline_meta": "2026-12-10 09:50 · 续聊回复",
            "timeline_delivery": {"written": True, "entry_id": entry_id},
            "reply_notice": "已将回复写入正文「对话记录」。",
            "discussion_id": "iopmp-thread",
            "comment_operations": {
                "claim": {"comment_id": "c-claim-1", "remote_discussion_id": "iopmp-thread"},
                "reply-notice": {
                    "message": "已将回复写入正文「对话记录」。",
                    "attempted": True,
                },
            },
            "delivery_error": "CommentWriteUncertain: 评论写入结果未能唯一确认；可能已解决或删除，请人工核对，暂不重复发送",
            "delivery_attempts": 6,
            "execution_data_source_id": "records",
        }
        self.store.put(legacy_aux, stats=[("execution", "iopmp-aux-run"), ("timings", iopmp_id)], claim_notice=True)
        # Also enqueue an outstanding steer notice and card network retry on the abandoned card.
        self.store.put_steer({
            "page_id": iopmp_id,
            "agent": "Claude Code",
            "run_id": "iopmp-aux-run",
            "comment": self.make_comment("@claude 补充检查", "iopmp-steer-1", created="2026-12-10T09:40:00Z"),
            "status": "steered",
        })
        self.store.record_network_retry(
            "card", iopmp_id, "等待接单", "timeout", "2026-12-10T09:55:00+00:00",
            data={"active": True, "source": "comment_claim", "known_pending": True},
        )

        # Simulate service restart.
        self.restart()
        writes_before = len(self.notion.writes)
        worker = self.worker()
        await worker.scan()
        if worker.claim_notice_task is not None:
            await worker.claim_notice_task

        # Second scan after restart should also remain completely silent for the abandoned card.
        await worker.scan()

        # Verify IOPMP card had ZERO Notion mutations (no comments, no body edits, no status/summary/stats writes).
        iopmp_posts = [body for pid, body in self.notion.posts if pid == iopmp_id]
        self.assertEqual(iopmp_posts, [])
        self.assertEqual(self.notion.page_blocks[iopmp_id], body_snapshot_before)
        self.assertEqual(self.notion.page_blocks[section_id], section_snapshot_before)
        self.assertEqual(value(self.notion.card(iopmp_id), "状态"), "放弃")
        self.assertEqual(value(self.notion.card(iopmp_id), "最近运行 ID"), "iopmp-owner-run")
        self.assertEqual(value(self.notion.card(iopmp_id), "运行摘要"), "用户已放弃")
        self.assertNotIn("iopmp-aux-run", self.notion.execution_records)
        self.assertNotIn("执行次数", self.notion.card(iopmp_id)["properties"])

        # Verify local state is cleanly finalized, lock released, and local artifacts preserved.
        closed_aux = self.store.get("iopmp-aux-run")
        self.assertEqual(closed_aux["phase"], "complete")
        self.assertEqual(closed_aux["closed_status"], "放弃")
        self.assertNotIn("delivery_error", closed_aux)
        self.assertEqual(closed_aux["session_id"], "claude-iopmp-session")
        self.assertEqual(closed_aux["answer"], "IOPMP 审查意见已写入正文")
        self.assertEqual(closed_aux["workspace"], str(wt_dir))
        self.assertTrue((wt_dir / "iopmp_patch.c").is_file())
        self.assertEqual((wt_dir / "iopmp_patch.c").read_text(), "// preserved local edits\n")

        # All background queues for IOPMP card are empty.
        self.assertFalse([r for r in self.store.all(active=True) if r["page_id"] == iopmp_id])
        self.assertFalse([s for s in self.store.pending_stats() if s["page_id"] == iopmp_id])
        self.assertNotIn("iopmp-aux-run", self.store.claim_notice_run_ids())
        self.assertFalse(self.store.steers(iopmp_id, outstanding=True))
        self.assertIsNone(self.store.get_network_retry("card", iopmp_id))
        self.assertTrue(self.store.is_card_closed(iopmp_id))
        self.assertTrue(self.store.get("iopmp-owner-run").get("actions_suppressed"))

        # Open sibling card ran and delivered normally.
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertGreater(len(self.notion.writes), writes_before)

    async def test_closing_live_subprocess_stops_agent_preserves_session_and_worktree_and_releases_lock(self):
        """Real child process via runners.execute: closing card cancels job, stops process group, preserves state."""
        self.enable_fake_worktrees()
        self.config.execution_data_source_id = "records"
        started_marker = self.root / "agent-started.txt"
        fake_codex = self.write_fake_cli(
            "fake_codex.py",
            f"""
import json, pathlib, signal, sys, time

def handle_term(signum, frame):
    sys.exit(0)

signal.signal(signal.SIGTERM, handle_term)
sys.stdin.read()
print(json.dumps({{"type": "thread.started", "thread_id": "real-codex-sess-1"}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "已完成前半段分析"}}}}), flush=True)
pathlib.Path({str(started_marker)!r}).write_text("started")
while True:
    time.sleep(0.2)
""",
        )
        self.config.agents["Codex"]["command"] = str(fake_codex)
        self.config.agents["Codex"]["live_steer"] = False

        worker = Worker(self.config, self.notion, self.store, execute)
        await worker.scan(background=True)
        run, job = next(iter(worker.jobs.values()))
        # Wait for the real subprocess to emit its session_id and start sleeping.
        for _ in range(100):
            if started_marker.exists() and run.get("pid"):
                break
            await asyncio.sleep(0.05)
        self.assertTrue(started_marker.exists())
        self.assertIsNotNone(run.get("pid"))
        wt_path = Path(run["workspace"])
        self.assertTrue(wt_path.is_dir())
        (wt_path / "work.txt").write_text("agent work in progress")

        # Close card while subprocess is actively running.
        self.notion.update("page-1", status="放弃")
        writes_after_close = len(self.notion.writes)
        comments_after_close = dict(self.notion.comments)
        timeline_before = copy.deepcopy(self.notion.page_blocks.get("page-1", []))

        await worker.scan(background=True)
        await asyncio.wait_for(job, timeout=5)
        if worker.claim_notice_task is not None:
            await worker.claim_notice_task

        # Process exited, lock released, local artifacts preserved, Notion untouched.
        self.assertEqual(worker.jobs, {})
        self.assertEqual(self.store.all(active=True), [])
        saved = self.store.get(run["id"])
        self.assertEqual(saved["phase"], "complete")
        self.assertEqual(saved["closed_status"], "放弃")
        self.assertEqual(saved["session_id"], "real-codex-sess-1")
        self.assertEqual(saved["answer"], "已完成前半段分析")
        self.assertTrue(wt_path.is_dir())
        self.assertEqual((wt_path / "work.txt").read_text(), "agent work in progress")
        self.assertEqual(value(self.notion.p, "状态"), "放弃")
        self.assertEqual(len(self.notion.writes), writes_after_close)
        self.assertEqual(self.notion.comments, comments_after_close)
        self.assertEqual(self.notion.page_blocks.get("page-1", []), timeline_before)
        self.assertEqual(self.store.pending_stats(), [])
        self.assertEqual(self.store.claim_notice_run_ids(), [])

    async def test_lock_is_not_released_until_stopping_process_exits(self):
        """While a stopped live run's process has not exited yet, locks remain held and sibling direct cards wait."""
        self.add_card("page-2", "demo", status="待办", title="同目录等待任务")
        started = asyncio.Event()
        cancel_seen = asyncio.Event()
        allow_exit = asyncio.Event()
        still_alive = [True]

        async def slow_stop_runner(config, run, store):
            run.update(phase="running", pid=999999, session_id="sess-slow")
            store.put(run)
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancel_seen.set()
                await allow_exit.wait()
                still_alive[0] = False
                raise

        worker = Worker(self.config, self.notion, self.store, slow_stop_runner)
        with patch("notion_agent.worker.process_alive", side_effect=lambda r: still_alive[0] if r.get("pid") == 999999 else False):
            await worker.scan(background=True)
            await asyncio.wait_for(started.wait(), 2)
            run, job = next(iter(worker.jobs.values()))

            # Mark page-1 as 完成 while running.
            self.notion.update("page-1", status="完成")
            await worker.scan(background=True)
            await asyncio.wait_for(cancel_seen.wait(), 2)

            # Process has NOT exited yet -> lock MUST stay held; page-2 MUST NOT start yet.
            self.assertIn(run["id"], worker.jobs)
            self.assertTrue(await worker.project_busy(self.notion.card("page-2")))
            self.assertEqual(self.store.get(run["id"])["phase"], "running")
            self.assertEqual(value(self.notion.card("page-2"), "状态"), "待办")

            # Another scan while still exiting must still hold lock and not claim page-2.
            await worker.scan(background=True)
            self.assertEqual(value(self.notion.card("page-2"), "状态"), "待办")

            # Now allow the process to exit.
            allow_exit.set()
            await asyncio.wait_for(job, 2)

            # Lock is now released!
            self.assertEqual(worker.jobs, {})
            self.assertEqual(self.store.get(run["id"])["phase"], "complete")
            self.assertEqual(self.store.get(run["id"])["closed_status"], "完成")
            self.assertEqual(value(self.notion.p, "状态"), "完成")

        # Next scan claims and executes page-2 cleanly.
        worker.runner = self.fake_runner
        await worker.scan(background=False)
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待我验收")

    async def test_orphan_running_process_after_restart_signals_and_waits_for_exit(self):
        """After restart, a closed card with a live orphan PID receives SIGTERM -> SIGKILL and unlocks only after exit."""
        self.add_card("page-2", "demo", status="待办", title="后续排队任务")
        run_dir = self.config.state_dir / "runs" / "orphan-run"
        run_dir.mkdir(parents=True, mode=0o700)
        (run_dir / "events.jsonl").write_text(
            json.dumps({"type": "thread.started", "thread_id": "orphan-sess-1"}) + "\n"
            + json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "局部输出"}}) + "\n"
        )
        self.store.put({
            "id": "orphan-run",
            "page_id": "page-1",
            "phase": "running",
            "agent": "Codex",
            "pid": 424242,
            "process_stamp": "Wed Dec 16 10:00:00 2026",
            "run_dir": str(run_dir),
            "workspace": str(self.root),
            "started_at": "2026-12-16T02:00:00+00:00",
        })
        self.notion.update("page-1", status="放弃")

        alive = [True]
        sent_signals = []

        def fake_signal(run, sig):
            sent_signals.append((run["id"], sig))
            return True

        worker = self.worker()
        worker.lifecycle._signal_process = fake_signal

        t0 = datetime(2026, 12, 16, 2, 1, 0, tzinfo=timezone.utc)
        with (patch("notion_agent.worker.process_alive", side_effect=lambda r: alive[0] if r.get("pid") == 424242 else False),
              patch("notion_agent.worker.datetime", wraps=datetime) as clock):
            # Scan 1: SIGTERM sent; process still alive -> lock held, page-2 blocked.
            clock.now.return_value = t0
            await worker.scan()
            self.assertEqual(sent_signals, [("orphan-run", signal.SIGTERM)])
            self.assertEqual(self.store.get("orphan-run")["phase"], "stopping")
            self.assertEqual(value(self.notion.card("page-2"), "状态"), "待办")
            self.assertEqual(self.calls, 0)

            # Scan 2 (after 15s grace): SIGKILL sent; still alive -> lock still held.
            clock.now.return_value = t0 + timedelta(seconds=15)
            await worker.scan()
            self.assertEqual(sent_signals, [("orphan-run", signal.SIGTERM), ("orphan-run", signal.SIGKILL)])
            self.assertEqual(self.store.get("orphan-run")["phase"], "stopping")
            self.assertEqual(value(self.notion.card("page-2"), "状态"), "待办")

            # Process exits -> Scan 3 confirms exit, preserves events.jsonl session/answer, releases lock, runs page-2.
            alive[0] = False
            clock.now.return_value = t0 + timedelta(seconds=16)
            await worker.scan()
            done = self.store.get("orphan-run")
            self.assertEqual(done["phase"], "complete")
            self.assertEqual(done["closed_status"], "放弃")
            self.assertEqual(done["session_id"], "orphan-sess-1")
            self.assertEqual(done["answer"], "局部输出")
            self.assertEqual(value(self.notion.p, "状态"), "放弃")
            self.assertEqual(self.calls, 1)
            self.assertEqual(value(self.notion.card("page-2"), "状态"), "待我验收")

    async def test_close_cancels_live_claim_even_when_receipt_has_changed(self):
        started = asyncio.Event()

        async def paused_startup(config, run, store):
            started.set()
            await asyncio.Future()

        worker = self.worker(paused_startup)
        await worker.scan(background=True)
        await asyncio.wait_for(started.wait(), 2)
        run, job = next(iter(worker.jobs.values()))
        self.assertEqual(run["phase"], "claimed")
        self.notion.update("page-1", status="放弃", run_id="different-run")
        cancelled = worker.lifecycle.handle_closed_page(self.notion.p)
        await asyncio.wait_for(job, 2)
        await worker.wait_for_background_tasks()

        self.assertTrue(cancelled)
        saved = self.store.get(run["id"])
        self.assertEqual(saved["phase"], "complete")
        self.assertEqual(saved["closed_status"], "放弃")
        self.assertTrue((Path(run["run_dir"]) / "snapshot.json").is_file())

    def test_close_defers_rollback_while_claim_patch_is_in_flight(self):
        worker = self.worker()
        run = {"id": "pending", "page_id": "page-1", "phase": "claimed", "agent": "Codex"}
        self.store.put(run)
        worker._in_flight_claims.add(run["id"])
        self.notion.update("page-1", status="完成")
        worker.lifecycle.handle_closed_page(self.notion.p)
        self.assertEqual(self.store.get(run["id"]), run)

        worker._in_flight_claims.clear()
        worker.lifecycle.handle_closed_page(self.notion.p)
        self.assertIsNone(self.store.get(run["id"]))

    async def test_unknown_pid_spawn_and_worktree_crash_on_closed_card_stay_held(self):
        """If process exit cannot be proven (spawn window crash or worktree preparing), keep hold lock while clearing outbox."""
        self.store.put(
            {"id": "spawn-crash", "page_id": "page-1", "phase": "spawning", "agent": "Codex"},
            stats=[("execution", "spawn-crash")],
            claim_notice=True,
        )
        self.notion.update("page-1", status="放弃")
        await self.worker().scan()
        saved = self.store.get("spawn-crash")
        self.assertEqual(saved["phase"], "hold")
        self.assertEqual(saved["closed_status"], "放弃")
        self.assertEqual(self.store.pending_stats(), [])
        self.assertEqual(self.store.claim_notice_run_ids(), [])
        self.assertEqual(value(self.notion.p, "状态"), "放弃")

        # Also test workspace_preparing crash on another closed card.
        self.add_card("page-wt", "demo", status="完成")
        self.store.put({
            "id": "wt-crash", "page_id": "page-wt", "phase": "claimed",
            "agent": "Codex", "workspace_preparing": True,
        })
        await self.worker().scan()
        self.assertEqual(self.store.get("wt-crash")["phase"], "hold")
        self.assertEqual(self.store.get("wt-crash")["closed_status"], "完成")

    async def test_closed_card_stops_mid_delivery_launch_check_claim_notice_steer_and_stats(self):
        """Verify closing during launch check, mid-delivery, claim notice, steer notice, and stats retry all stop cleanly."""
        self.config.execution_data_source_id = "records"

        # 1. Close card right after notion.update(status="执行中") and before launch_failure().
        original_update = self.notion.update

        def close_right_after_claim(page_id, status=None, run_id=None, summary=None):
            original_update(page_id, status=status, run_id=run_id, summary=summary)
            if page_id == "page-1" and status == "执行中":
                original_update(page_id, status="放弃")

        self.notion.update = close_right_after_claim
        await self.worker().scan()
        self.notion.update = original_update
        self.assertEqual(self.calls, 0)
        self.assertEqual(value(self.notion.p, "状态"), "放弃")
        self.assertEqual(self.store.latest("page-1")["phase"], "complete")
        self.assertEqual(self.store.pending_stats(), [])
        self.assertEqual(self.store.claim_notice_run_ids(), [])
        self.assertEqual(self.notion.comments, {})

        # 2. Close card mid-delivery (during append_timeline_entry) -> never overwrites status to 待我验收 or enters hold.
        self.add_card("page-2", "demo", status="待办")
        original_append = self.notion.append_timeline_entry

        def close_during_timeline(section_id, author, meta, text, operation, persist):
            original_append(section_id, author, meta, text, operation, persist)
            self.notion.update("page-2", status="完成")

        self.notion.append_timeline_entry = close_during_timeline
        worker = self.worker()
        await worker.scan()
        self.notion.append_timeline_entry = original_append
        if worker.claim_notice_task is not None:
            await worker.claim_notice_task
        run2 = self.store.latest("page-2")
        self.assertEqual(run2["phase"], "complete")
        self.assertEqual(run2["closed_status"], "完成")
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "完成")
        self.assertFalse([s for s in self.store.pending_stats() if s["page_id"] == "page-2"])

        # 3. Pending deferred stats_outbox and claim_notice_outbox on a closed card are cleared on restart without retries.
        self.add_card("page-3", "demo", status="待办")
        self.notion.stats_down = True
        worker = self.worker()
        await worker.scan()
        if worker.claim_notice_task is not None:
            await worker.claim_notice_task
        run3 = self.store.latest("page-3")
        self.assertTrue([s for s in self.store.pending_stats() if s["page_id"] == "page-3"])
        self.store.defer_claim_notice(run3["id"], "2099-01-01T00:00:00+00:00")
        self.store.put_steer({
            "page_id": "page-3", "agent": "Codex", "run_id": run3["id"],
            "comment": self.make_comment("@codex 补充", "c-p3-steer"), "status": "uncertain",
        })
        self.notion.update("page-3", status="放弃")
        self.notion.stats_down = False
        timing_count = len(self.notion.timing_writes)
        exec_count = len(self.notion.execution_writes)
        comment_count = len(self.notion.comments)

        self.restart()
        worker = self.worker()
        await worker.scan()
        if worker.claim_notice_task is not None:
            await worker.claim_notice_task
        self.assertEqual(len(self.notion.timing_writes), timing_count)
        self.assertEqual(len(self.notion.execution_writes), exec_count)
        self.assertEqual(len(self.notion.comments), comment_count)
        self.assertFalse([s for s in self.store.pending_stats() if s["page_id"] == "page-3"])
        self.assertNotIn(run3["id"], self.store.claim_notice_run_ids())
        self.assertFalse(self.store.steers("page-3", outstanding=True))

    async def test_close_while_running_then_reopen_same_minute_only_accepts_new_instructions_and_resumes(self):
        """Close during execution -> reopen (even same minute) suppresses pre-close backlog and resumes preserved session/worktree."""
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'", ("2026-12-01T00:00:00+00:00",))
        self.enable_fake_worktrees()
        started = asyncio.Event()

        async def running_with_session(config, run, store):
            self.calls += 1
            run.update(phase="running", session_id="codex-kept-sess", answer="中断前部分结果")
            store.put(run)
            started.set()
            await asyncio.Future()

        worker = Worker(self.config, self.notion, self.store, running_with_session)
        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 10, 10, 15, 5, tzinfo=timezone.utc)
            await worker.scan(background=True)
            await asyncio.wait_for(started.wait(), 2)
            run1, job1 = next(iter(worker.jobs.values()))
            wt_dir = Path(run1["workspace"])
            (wt_dir / "kept.txt").write_text("keep me")

            # Save a pre-close followup steer & a pre-close pending comment before close.
            old_steer = self.make_comment("@codex 关闭前补充", "pre-close-steer", created="2026-12-10T10:15:00Z")
            self.store.put_steer({
                "page_id": "page-1", "agent": "Codex", "run_id": run1["id"],
                "comment": old_steer, "status": "followup",
            })
            old_comment = self.make_comment("@codex 关闭前旧评论", "pre-close-comment", created="2026-12-10T10:14:00Z")
            self.notion.incoming_comments = [old_comment, old_steer]

            # Close card while running.
            self.notion.update("page-1", status="放弃")
            self.notion.p["last_edited_time"] = "2026-12-10T10:15:00Z"
            clock.now.return_value = datetime(2026, 12, 10, 10, 15, 10, tzinfo=timezone.utc)
            await worker.scan(background=True)
            await asyncio.wait_for(job1, 2)
            self.assertEqual(self.store.get(run1["id"])["phase"], "complete")
            self.assertEqual(self.store.get(run1["id"])["session_id"], "codex-kept-sess")

            # Reopen card within the same Notion minute!
            self.notion.update("page-1", status="待我验收")
            self.notion.p["last_edited_time"] = "2026-12-10T10:15:00Z"
            worker.runner = self.fake_runner
            clock.now.return_value = datetime(2026, 12, 10, 10, 15, 25, tzinfo=timezone.utc)
            await worker.scan()

            # Pre-close comment and pre-close steer MUST NOT trigger!
            self.assertEqual(self.calls, 1)
            self.assertFalse(self.store.triggered("page-1", "pre-close-comment", "Codex"))
            self.assertFalse(self.store.triggered("page-1", "pre-close-steer", "Codex"))

            # Fresh comment after reopen triggers and resumes preserved session + worktree!
            new_comment = self.make_comment("@codex 重开后的新要求", "post-reopen-new", created="2026-12-10T10:15:00Z")
            self.notion.incoming_comments = [old_comment, old_steer, new_comment]
            clock.now.return_value = datetime(2026, 12, 10, 10, 15, 35, tzinfo=timezone.utc)
            await worker.scan()

        self.assertEqual(self.calls, 2)
        self.assertTrue(self.store.triggered("page-1", "post-reopen-new", "Codex"))
        resumed = self.store.latest("page-1")
        self.assertEqual(resumed["resume_session_id"], "codex-kept-sess")
        self.assertEqual(resumed["session_id"], "codex-kept-sess")
        self.assertEqual(resumed["workspace"], str(wt_dir))
        self.assertEqual((wt_dir / "kept.txt").read_text(), "keep me")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_reopen_while_orphan_process_is_still_stopping_finishes_stop_before_new_work(self):
        """Reopening a card before its stopped orphan process exits must still wait for exit before claiming new work."""
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'", ("2026-12-01T00:00:00+00:00",))
        self.store.put({
            "id": "stopping-run", "page_id": "page-1", "phase": "stopping",
            "closed_status": "放弃", "stop_requested_at": "2026-12-10T10:00:00+00:00",
            "agent": "Codex", "pid": 515151, "process_stamp": "stamp-515151",
            "session_id": "sess-515151", "workspace": str(self.root),
            "project_settings": {"path": str(self.root)},
            "snapshot": {"project": "demo", "agent": "Codex", "machine": "test-machine"},
            "started_at": "2026-12-10T09:50:00+00:00",
        })
        self.store.mark_card_closed("page-1", "2026-12-10T10:00:00+00:00", "2026-12-10T10:00:00Z")
        self.notion.update("page-1", status="待我验收", run_id="stopping-run")
        self.notion.p["last_edited_time"] = "2026-12-10T10:05:00Z"
        self.notion.incoming_comments = [
            self.make_comment("@codex 重开后新指令", "reopen-while-stopping", created="2026-12-10T10:06:00Z")
        ]

        alive = [True]
        worker = self.worker()
        worker.lifecycle._signal_process = lambda run, sig: True
        with (patch("notion_agent.worker.process_alive", side_effect=lambda r: alive[0] if r.get("pid") == 515151 else False),
              patch("notion_agent.worker.datetime", wraps=datetime) as clock):
            clock.now.return_value = datetime(2026, 12, 10, 10, 6, 10, tzinfo=timezone.utc)
            await worker.scan()
            # Still alive -> still stopping, new instruction NOT claimed yet.
            self.assertEqual(self.store.get("stopping-run")["phase"], "stopping")
            self.assertEqual(self.calls, 0)

            # Process exits -> stopping run finalized, lock released, new instruction runs and resumes session.
            alive[0] = False
            clock.now.return_value = datetime(2026, 12, 10, 10, 6, 20, tzinfo=timezone.utc)
            await worker.scan()
            self.assertEqual(self.store.get("stopping-run")["phase"], "complete")
            self.assertEqual(self.calls, 1)
            self.assertTrue(self.store.triggered("page-1", "reopen-while-stopping", "Codex"))
            self.assertEqual(self.store.latest("page-1")["resume_session_id"], "sess-515151")

    async def test_parent_and_child_live_runs_close_independently(self):
        """Closing a parent while child is running (and vice versa) stops only the closed card."""
        self.enable_fake_worktrees()
        self.notion.parent_property = "Parent item"
        parent = self.notion.p
        parent["id"] = "parent-card"
        parent["properties"]["状态"] = {"type": "status", "status": {"name": "待办"}}
        parent["properties"]["任务"] = {"type": "title", "title": rich("父卡任务")}
        parent["properties"]["Parent item"] = {"type": "relation", "relation": []}

        child = self.add_card("child-card", status="待办", title="子卡任务")
        child["properties"]["项目"] = {"type": "select", "select": None}
        child["properties"]["执行 Agent"] = {"type": "select", "select": None}
        child["properties"]["类型"] = {"type": "select", "select": None}
        child["properties"]["Parent item"] = {"type": "relation", "relation": [{"id": "parent-card"}]}

        started = {}
        release_child = asyncio.Event()

        async def two_card_runner(config, run, store):
            started.setdefault(run["page_id"], asyncio.Event()).set()
            if run["page_id"] == "parent-card":
                await asyncio.Future()  # stays running until cancelled by parent close
            await release_child.wait()
            await self.fake_runner(config, run, store)

        worker = Worker(self.config, self.notion, self.store, two_card_runner)
        await worker.scan(background=True)
        for pid in ("parent-card", "child-card"):
            await asyncio.wait_for(started.setdefault(pid, asyncio.Event()).wait(), 2)
        self.assertEqual({r["page_id"] for r, _ in worker.jobs.values()}, {"parent-card", "child-card"})
        parent_run, parent_job = next((r, t) for r, t in worker.jobs.values() if r["page_id"] == "parent-card")
        child_run, child_job = next((r, t) for r, t in worker.jobs.values() if r["page_id"] == "child-card")

        # Close ONLY the parent card to 放弃.
        self.notion.update("parent-card", status="放弃")
        await worker.scan(background=True)
        await asyncio.wait_for(parent_job, 2)

        # Parent stopped & unlocked; child is STILL running unaffected!
        self.assertEqual(self.store.get(parent_run["id"])["phase"], "complete")
        self.assertEqual(self.store.get(parent_run["id"])["closed_status"], "放弃")
        self.assertEqual(value(parent, "状态"), "放弃")
        self.assertIn(child_run["id"], worker.jobs)
        self.assertFalse(child_job.done())

        # Let child finish -> child delivers normally to 待我验收 while parent stays 放弃.
        release_child.set()
        await asyncio.wait_for(child_job, 2)
        if worker.claim_notice_task is not None:
            await worker.claim_notice_task
        self.assertEqual(value(child, "状态"), "待我验收")
        self.assertEqual(value(parent, "状态"), "放弃")
        self.assertEqual(self.calls, 1)

        # Now test the reverse: parent open & running, child closed while running -> only child stops.
        parent["properties"]["状态"] = {"type": "status", "status": {"name": "待办"}}
        child["properties"]["状态"] = {"type": "status", "status": {"name": "待办"}}
        started.clear()
        release_parent = asyncio.Event()

        async def reverse_runner(config, run, store):
            started.setdefault(run["page_id"], asyncio.Event()).set()
            if run["page_id"] == "child-card":
                await asyncio.Future()
            await release_parent.wait()
            await self.fake_runner(config, run, store)

        worker2 = Worker(self.config, self.notion, self.store, reverse_runner)
        await worker2.scan(background=True)
        for pid in ("parent-card", "child-card"):
            await asyncio.wait_for(started.setdefault(pid, asyncio.Event()).wait(), 2)
        parent_run2, parent_job2 = next((r, t) for r, t in worker2.jobs.values() if r["page_id"] == "parent-card")
        child_run2, child_job2 = next((r, t) for r, t in worker2.jobs.values() if r["page_id"] == "child-card")

        self.notion.update("child-card", status="完成")
        await worker2.scan(background=True)
        await asyncio.wait_for(child_job2, 2)

        self.assertEqual(self.store.get(child_run2["id"])["phase"], "complete")
        self.assertEqual(self.store.get(child_run2["id"])["closed_status"], "完成")
        self.assertIn(parent_run2["id"], worker2.jobs)
        self.assertFalse(parent_job2.done())

        release_parent.set()
        await asyncio.wait_for(parent_job2, 2)
        if worker2.claim_notice_task is not None:
            await worker2.claim_notice_task
        self.assertEqual(value(parent, "状态"), "待我验收")
        self.assertEqual(value(child, "状态"), "完成")
        self.assertEqual(self.calls, 2)

    async def test_open_card_delivery_retry_on_restart_is_preserved(self):
        """Ensure open cards with pending delivery / reply-notice still retry normally after restart."""
        self.notion = RemoteCommentNotion(page())
        self.notion.fail_delivery_once = True
        worker = self.worker()
        await worker.scan()
        if worker.claim_notice_task is not None:
            await worker.claim_notice_task
        pending = self.store.latest("page-1")
        self.assertEqual(pending["phase"], "delivering")
        self.assertEqual(value(self.notion.p, "状态"), "执行中")

        self.restart()
        worker = self.worker()
        await worker.scan()
        if worker.claim_notice_task is not None:
            await worker.claim_notice_task
        self.assertEqual(self.store.get(pending["id"])["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(self.calls, 1)

    async def test_closing_during_running_stops_progress_updates_and_live_steers(self):
        """Once a running card is closed, progress updates and live steer/notices stop immediately."""
        started = asyncio.Event()

        async def running_job(config, run, store):
            run.update(phase="running", session_id="live-sess-1")
            store.put(run)
            started.set()
            await asyncio.Future()

        worker = Worker(self.config, self.notion, self.store, running_job)
        await worker.scan(background=True)
        await asyncio.wait_for(started.wait(), 2)
        run, job = next(iter(worker.jobs.values()))
        run_dir = Path(run["run_dir"])
        from notion_agent.progress import write_progress
        write_progress(
            50,
            4,
            "执行中",
            env={"NOTION_AGENT_RUN_DIR": str(run_dir), "NOTION_AGENT_RUN_ID": run["id"], "NOTION_AGENT_ATTEMPT": "0"},
        )
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'", ("2026-12-01T00:00:00+00:00",))
        self.notion.incoming_comments = [
            self.make_comment("@codex 补充指令", "live-steer-after-close", created="2026-12-10T10:00:00Z")
        ]

        # Close card while running -> scan requests stop, skips live comments/steers, and flush_progress skips writes.
        self.notion.update("page-1", status="放弃")
        writes_before = len(self.notion.writes)
        comments_before = dict(self.notion.comments)
        await worker.scan(background=True)
        worker.flush_progress()
        await asyncio.wait_for(job, 2)
        if worker.claim_notice_task is not None:
            await worker.claim_notice_task

        self.assertEqual(len(self.notion.writes), writes_before)
        self.assertEqual(self.notion.comments, comments_before)
        self.assertEqual(self.store.steers("page-1", outstanding=True), [])
        self.assertEqual(value(self.notion.p, "状态"), "放弃")

    async def test_reopen_after_close_before_session_created_accepts_new_comment(self):
        """If a card is closed during startup before session_id is emitted, reopening still accepts new @agent comments."""
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'", ("2026-12-01T00:00:00+00:00",))
        started = asyncio.Event()

        async def startup_without_session(config, run, store):
            self.calls += 1
            run.update(phase="running", pid=888888, command=["codex"])
            store.put(run)
            started.set()
            await asyncio.Future()

        worker = Worker(self.config, self.notion, self.store, startup_without_session)
        with (patch("notion_agent.worker.process_alive", return_value=False),
              patch("notion_agent.worker.datetime", wraps=datetime) as clock):
            clock.now.return_value = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)
            await worker.scan(background=True)
            await asyncio.wait_for(started.wait(), 2)
            run1, job1 = next(iter(worker.jobs.values()))

            self.notion.update("page-1", status="放弃")
            self.notion.p["last_edited_time"] = "2026-12-10T10:01:00Z"
            clock.now.return_value = datetime(2026, 12, 10, 10, 1, 5, tzinfo=timezone.utc)
            await worker.scan(background=True)
            await asyncio.wait_for(job1, 2)
            self.assertIsNone(self.store.get(run1["id"]).get("session_id"))

            # Reopen and send a fresh @codex comment.
            self.notion.update("page-1", status="待我验收")
            self.notion.p["last_edited_time"] = "2026-12-10T10:05:00Z"
            self.notion.incoming_comments = [
                self.make_comment("@codex 重新开始", "fresh-after-no-sess", created="2026-12-10T10:06:00Z")
            ]
            worker.runner = self.fake_runner
            clock.now.return_value = datetime(2026, 12, 10, 10, 6, 10, tzinfo=timezone.utc)
            await worker.scan()

        self.assertEqual(self.calls, 2)
        self.assertTrue(self.store.triggered("page-1", "fresh-after-no-sess", "Codex"))
        self.assertIsNone(self.store.latest("page-1").get("resume_session_id"))
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_timeline_uncertain_and_conversation_delivery_stop_cleanly_on_closed_card(self):
        """Both timeline_uncertain and legacy conversation deliveries stop cleanly without status overwrite or hold."""
        self.notion.update("page-1", status="放弃")
        self.store.put({
            "id": "uncertain-tl",
            "page_id": "page-1",
            "phase": "delivering",
            "agent": "Codex",
            "machine": "test-machine",
            "delivery_format": "page_timeline",
            "timeline_uncertain": "多次超时未确认",
            "started_at": "2026-12-10T09:00:00+00:00",
            "ended_at": "2026-12-10T09:05:00+00:00",
            "snapshot": {"project": "demo", "agent": "Codex", "machine": "test-machine"},
            "project_settings": {"path": str(self.root)},
            "workspace": str(self.root),
        })
        self.add_card("page-conv", "demo", status="完成")
        self.store.put({
            "id": "legacy-conv",
            "page_id": "page-conv",
            "phase": "delivering",
            "primary": False,
            "agent": "Claude Code",
            "route_agent": "Codex",
            "machine": "test-machine",
            "delivery_format": "conversation",
            "reply_chunks": ["旧评论交付正文"],
            "started_at": "2026-12-10T09:00:00+00:00",
            "ended_at": "2026-12-10T09:05:00+00:00",
            "snapshot": {"project": "demo", "agent": "Codex", "machine": "test-machine"},
            "project_settings": {"path": str(self.root)},
            "workspace": str(self.root),
        })

        writes_before = len(self.notion.writes)
        await self.worker().scan()
        self.assertEqual(len(self.notion.writes), writes_before)
        self.assertEqual(self.notion.comments, {})
        self.assertEqual(value(self.notion.p, "状态"), "放弃")
        self.assertEqual(value(self.notion.card("page-conv"), "状态"), "完成")
        self.assertEqual(self.store.get("uncertain-tl")["phase"], "complete")
        self.assertEqual(self.store.get("legacy-conv")["phase"], "complete")

    async def test_direct_directory_parent_closed_releases_lock_for_waiting_child_only_after_exit(self):
        """In direct-directory mode, closing parent lets waiting child run only after parent's process exits."""
        self.notion.parent_property = "Parent item"
        parent = self.notion.p
        parent["id"] = "direct-parent"
        parent["properties"]["状态"] = {"type": "status", "status": {"name": "待办"}}
        parent["properties"]["Parent item"] = {"type": "relation", "relation": []}

        child = self.add_card("direct-child", status="待办", title="同目录子卡")
        child["properties"]["项目"] = {"type": "select", "select": None}
        child["properties"]["执行 Agent"] = {"type": "select", "select": None}
        child["properties"]["类型"] = {"type": "select", "select": None}
        child["properties"]["Parent item"] = {"type": "relation", "relation": [{"id": "direct-parent"}]}

        started = asyncio.Event()
        allow_exit = asyncio.Event()
        parent_alive = [True]

        async def parent_runner(config, run, store):
            if run["page_id"] == "direct-parent":
                run.update(phase="running", pid=777777, session_id="parent-sess")
                store.put(run)
                started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    await allow_exit.wait()
                    parent_alive[0] = False
                    raise
            await self.fake_runner(config, run, store)

        worker = Worker(self.config, self.notion, self.store, parent_runner)
        with patch("notion_agent.worker.process_alive", side_effect=lambda r: parent_alive[0] if r.get("pid") == 777777 else False):
            await worker.scan(background=True)
            await asyncio.wait_for(started.wait(), 2)
            parent_run, parent_job = next(iter(worker.jobs.values()))
            self.assertEqual(parent_run["page_id"], "direct-parent")
            self.assertEqual(value(child, "状态"), "待办")

            # Close parent -> stop requested, but while parent process is alive child MUST NOT start.
            self.notion.update("direct-parent", status="放弃")
            await worker.scan(background=True)
            self.assertEqual(value(child, "状态"), "待办")

            # Parent exits -> lock released -> child claims and finishes on next scan.
            allow_exit.set()
            await asyncio.wait_for(parent_job, 2)
            self.assertEqual(self.store.get(parent_run["id"])["phase"], "complete")

        await worker.scan(background=False)
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(parent, "状态"), "放弃")
        self.assertEqual(value(child, "状态"), "待我验收")

    async def test_unreadable_card_pauses_recovery_stats_and_notices_then_resumes_when_open(self):
        """When card status cannot be read (unknown), pause its recovery/stats/notices without affecting other cards, then resume when readable & open."""
        self.config.execution_data_source_id = "records"
        self.notion = RemoteCommentNotion(page())
        self.notion.update("page-1", status="执行中", run_id="p1-run")

        # Card 1 (unreadable in round 1): dead running run + pending stats + claim notice + steer notice.
        p1_dir = self.config.state_dir / "runs" / "p1-run"
        p1_dir.mkdir(parents=True, mode=0o700)
        (p1_dir / "events.jsonl").write_text(
            json.dumps({"type": "thread.started", "thread_id": "p1-sess"}) + "\n"
            + json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "中断前已完成步骤"}}) + "\n"
        )
        p1_run = {
            "id": "p1-run",
            "page_id": "page-1",
            "phase": "running",
            "primary": True,
            "updates_issue_status": True,
            "agent": "Codex",
            "machine": "test-machine",
            "run_dir": str(p1_dir),
            "started_at": "2026-12-10T09:00:00+00:00",
            "snapshot": {"title": "测试任务", "body": "正文", "machine": "test-machine",
                         "agent": "Codex", "project": "demo", "kind": "调研"},
            "project_settings": {"path": str(self.root)},
            "workspace": str(self.root),
            "delivery_format": "page_timeline",
            "execution_data_source_id": "records",
            "comment_operations": {"claim": {"target_discussion_id": None}},
        }
        self.store.put(p1_run, stats=[("execution", "p1-run"), ("timings", "page-1")], claim_notice=True)
        self.store.put_steer({
            "page_id": "page-1", "agent": "Codex", "run_id": "p1-run",
            "comment": self.make_comment("@codex 补充", "p1-steer-1", discussion_id=None), "status": "steered",
        })

        # Card 2 (open todo): should claim and complete unaffected.
        self.add_card("page-2", "demo", status="待办", title="不受影响的新任务")

        # Card 3 (open with pending stats, claim notice, and steer notice): should flush unaffected.
        self.add_card("page-3", "demo", status="待我验收", title="不受影响的积压卡")
        self.notion.update("page-3", status="待我验收", run_id="p3-run")
        p3_run = {
            "id": "p3-run",
            "page_id": "page-3",
            "phase": "complete",
            "primary": True,
            "updates_issue_status": True,
            "agent": "Codex",
            "machine": "test-machine",
            "started_at": "2026-12-10T09:00:00+00:00",
            "ended_at": "2026-12-10T09:01:00+00:00",
            "target_status": "待我验收",
            "snapshot": {"title": "不受影响的积压卡", "body": "正文", "machine": "test-machine",
                         "agent": "Codex", "project": "demo", "kind": "调研"},
            "project_settings": {"path": str(self.root)},
            "workspace": str(self.root),
            "execution_data_source_id": "records",
            "comment_operations": {"claim": {"target_discussion_id": None}},
        }
        self.store.put(p3_run, stats=[("execution", "p3-run"), ("timings", "page-3")], claim_notice=True)
        self.store.put_steer({
            "page_id": "page-3", "agent": "Codex", "run_id": "p3-run",
            "comment": self.make_comment("@codex 补充3", "p3-steer-1", discussion_id=None), "status": "steered",
        })

        # Round 1: page-1 read fails -> unknown status!
        self.notion.missing.add("page-1")
        worker = self.worker()
        await worker.scan()
        if worker.claim_notice_task is not None:
            await worker.claim_notice_task

        # Card 1 completely paused, all queues preserved intact, zero Notion writes on page-1.
        p1_after_r1 = self.store.get("p1-run")
        self.assertEqual(p1_after_r1["phase"], "running")
        self.assertIsNone(p1_after_r1.get("ended_at"))
        self.assertNotIn("delivery_attempts", p1_after_r1)
        p1_stats = [s for s in self.store.pending_stats() if s["page_id"] == "page-1"]
        self.assertEqual({s["channel"] for s in p1_stats}, {"execution", "timings"})
        self.assertTrue(all(s["attempts"] == 0 and s["next_at"] == "" for s in p1_stats))
        self.assertIn("p1-run", self.store.claim_notices_due("2000-01-01T00:00:00+00:00"))
        self.assertEqual(len(self.store.steers("page-1", outstanding=True)), 1)
        self.assertEqual([b for pid, b in self.notion.posts if pid == "page-1"], [])
        self.assertNotIn("p1-run", self.notion.execution_records)

        # Other cards (page-2 & page-3) proceeded completely unaffected!
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待我验收")
        self.assertIn("p3-run", self.notion.execution_records)
        self.assertEqual(self.notion.card("page-3")["properties"]["执行次数"]["number"], 1)
        self.assertNotIn("p3-run", self.store.claim_notice_run_ids())
        self.assertEqual(self.store.steers("page-3", outstanding=True), [])
        self.assertGreaterEqual(len([b for pid, b in self.notion.posts if pid == "page-3"]), 2)

        # Round 2: page-1 becomes readable & open -> recovery, stats, and notices all complete cleanly!
        self.notion.missing.discard("page-1")
        await worker.scan()
        if worker.claim_notice_task is not None:
            await worker.claim_notice_task

        p1_done = self.store.get("p1-run")
        self.assertEqual(p1_done["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertIn("中断前已完成步骤", self.notion.timeline_text("page-1"))
        self.assertIn("p1-run", self.notion.execution_records)
        self.assertEqual(self.notion.p["properties"]["执行次数"]["number"], 1)
        self.assertFalse([s for s in self.store.pending_stats() if s["page_id"] == "page-1"])
        self.assertNotIn("p1-run", self.store.claim_notice_run_ids())
        self.assertEqual(self.store.steers("page-1", outstanding=True), [])
        self.assertGreaterEqual(len([b for pid, b in self.notion.posts if pid == "page-1"]), 2)

    async def test_unreadable_card_pauses_then_stops_cleanly_when_found_closed(self):
        """When card status is initially unreadable (unknown) and later found closed (放弃/完成), zero Notion writes occur across both rounds."""
        self.config.execution_data_source_id = "records"
        self.notion = RemoteCommentNotion(page())
        self.notion.update("page-1", status="放弃", run_id="owner-run")

        # Card 1: legacy auxiliary delivering run waiting on reply-notice + stats + claim notice + steer notice.
        self.store.put(
            {
                "id": "p1-aux",
                "page_id": "page-1",
                "phase": "delivering",
                "primary": False,
                "agent": "Claude Code",
                "route_agent": "Codex",
                "machine": "test-machine",
                "session_id": "claude-sess-1",
                "started_at": "2026-12-10T09:00:00+00:00",
                "ended_at": "2026-12-10T09:05:00+00:00",
                "snapshot": {"title": "测试任务", "body": "正文", "machine": "test-machine",
                             "agent": "Codex", "project": "demo", "kind": "调研"},
                "project_settings": {"path": str(self.root)},
                "workspace": str(self.root),
                "delivery_format": "page_timeline",
                "timeline_answer": "审查结果",
                "timeline_meta": "2026-12-10 09:05 · 续聊回复",
                "timeline_delivery": {"written": True, "entry_id": "blk-existing"},
                "reply_notice": "已将回复写入正文「对话记录」。",
                "comment_operations": {
                    "claim": {"target_discussion_id": None},
                    "reply-notice": {"message": "已将回复写入正文「对话记录」。", "attempted": True},
                },
                "execution_data_source_id": "records",
            },
            stats=[("execution", "p1-aux"), ("timings", "page-1")],
            claim_notice=True,
        )
        self.store.put_steer({
            "page_id": "page-1", "agent": "Claude Code", "run_id": "p1-aux",
            "comment": self.make_comment("@claude 补充", "p1-aux-steer"), "status": "steered",
        })

        # Card 2: dead claimed run that turns out to be 完成.
        self.add_card("page-2", "demo", status="完成")
        self.store.put(
            {
                "id": "p2-claimed",
                "page_id": "page-2",
                "phase": "claimed",
                "agent": "Codex",
                "machine": "test-machine",
                "started_at": "2026-12-10T09:10:00+00:00",
                "snapshot": {"title": "测试任务", "body": "正文", "machine": "test-machine",
                             "agent": "Codex", "project": "demo", "kind": "调研"},
                "project_settings": {"path": str(self.root)},
                "workspace": str(self.root),
                "execution_data_source_id": "records",
                "comment_operations": {"claim": {"target_discussion_id": None}},
            },
            stats=[("execution", "p2-claimed")],
            claim_notice=True,
        )

        # Card 3: open card that must stay unaffected.
        self.add_card("page-3", "demo", status="待办", title="正常开放卡")

        # Round 1: page-1 and page-2 unreadable -> paused without touching Notion or clearing queues.
        self.notion.missing.update({"page-1", "page-2"})
        worker = self.worker()
        await worker.scan()
        if worker.claim_notice_task is not None:
            await worker.claim_notice_task

        self.assertEqual(self.store.get("p1-aux")["phase"], "delivering")
        self.assertEqual(self.store.get("p2-claimed")["phase"], "claimed")
        self.assertEqual(len([s for s in self.store.pending_stats() if s["page_id"] in ("page-1", "page-2")]), 3)
        self.assertTrue(all(s["attempts"] == 0 for s in self.store.pending_stats() if s["page_id"] in ("page-1", "page-2")))
        self.assertIn("p1-aux", self.store.claim_notice_run_ids())
        self.assertIn("p2-claimed", self.store.claim_notice_run_ids())
        self.assertEqual(len(self.store.steers("page-1", outstanding=True)), 1)
        self.assertEqual([b for pid, b in self.notion.posts if pid in ("page-1", "page-2")], [])
        self.assertNotIn("p1-aux", self.notion.execution_records)
        self.assertNotIn("p2-claimed", self.notion.execution_records)
        # Open card 3 succeeded normally.
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.card("page-3"), "状态"), "待我验收")

        # Round 2: page-1 & page-2 become readable -> discovered closed (放弃/完成) -> cleanly stopped & unlocked!
        self.notion.missing.clear()
        await worker.scan()
        if worker.claim_notice_task is not None:
            await worker.claim_notice_task

        self.assertEqual(self.store.get("p1-aux")["phase"], "complete")
        self.assertEqual(self.store.get("p1-aux")["closed_status"], "放弃")
        self.assertIsNone(self.store.get("p2-claimed"))
        self.assertEqual(value(self.notion.p, "状态"), "放弃")
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "完成")
        self.assertEqual([b for pid, b in self.notion.posts if pid in ("page-1", "page-2")], [])
        self.assertNotIn("p1-aux", self.notion.execution_records)
        self.assertNotIn("p2-claimed", self.notion.execution_records)
        self.assertFalse([s for s in self.store.pending_stats() if s["page_id"] in ("page-1", "page-2")])
        self.assertNotIn("p1-aux", self.store.claim_notice_run_ids())
        self.assertNotIn("p2-claimed", self.store.claim_notice_run_ids())
        self.assertEqual(self.store.steers("page-1", outstanding=True), [])

    async def test_direct_stats_claim_notice_and_steer_calls_pause_on_unknown_page_status(self):
        """Even when called directly without scan(), flush_stats/send_claim_notice/steer_notice pause on unreadable card status."""
        self.config.execution_data_source_id = "records"
        self.notion = RemoteCommentNotion(page())
        self.add_card("page-2", "demo", status="待我验收")
        for pid, rid in (("page-1", "r1"), ("page-2", "r2")):
            self.store.put(
                {
                    "id": rid,
                    "page_id": pid,
                    "phase": "complete",
                    "agent": "Codex",
                    "machine": "test-machine",
                    "started_at": "2026-12-10T09:00:00+00:00",
                    "ended_at": "2026-12-10T09:01:00+00:00",
                    "target_status": "待我验收",
                    "snapshot": {"title": "测试", "body": "正文", "machine": "test-machine",
                                 "agent": "Codex", "project": "demo", "kind": "调研"},
                    "project_settings": {"path": str(self.root)},
                    "workspace": str(self.root),
                    "execution_data_source_id": "records",
                    "comment_operations": {"claim": {"target_discussion_id": None}},
                },
                stats=[("execution", rid), ("timings", pid)],
                claim_notice=True,
            )
            self.store.put_steer({
                "page_id": pid, "agent": "Codex", "run_id": rid,
                "comment": self.make_comment("@codex 补充", f"s-{pid}"), "status": "steered",
            })

        self.notion.missing.add("page-1")
        worker = self.worker()

        # Direct flush_stats pauses page-1 (preserving attempts=0) while flushing page-2.
        worker.flush_stats()
        p1_stats = [s for s in self.store.pending_stats() if s["page_id"] == "page-1"]
        self.assertEqual(len(p1_stats), 2)
        self.assertTrue(all(s["attempts"] == 0 and s["next_at"] == "" for s in p1_stats))
        self.assertFalse([s for s in self.store.pending_stats() if s["page_id"] == "page-2"])
        self.assertNotIn("r1", self.notion.execution_records)
        self.assertIn("r2", self.notion.execution_records)

        # Direct send_claim_notice pauses page-1 without posting, deleting, or deferring.
        await worker.send_claim_notice("r1")
        self.assertIn("r1", self.store.claim_notices_due("2000-01-01T00:00:00+00:00"))
        self.assertEqual([b for pid, b in self.notion.posts if pid == "page-1"], [])

        # Direct steer_notice pauses page-1 without posting or suppressing.
        item1 = self.store.steers("page-1", outstanding=True)[0]
        await worker.steer_notice(item1)
        self.assertEqual(len(self.store.steers("page-1", outstanding=True)), 1)
        self.assertEqual([b for pid, b in self.notion.posts if pid == "page-1"], [])

        # Once page-1 becomes readable and is closed (放弃), direct calls clean up without writing.
        self.notion.missing.discard("page-1")
        self.notion.update("page-1", status="放弃")
        worker.flush_stats()
        await worker.send_claim_notice("r1")
        await worker.steer_notice(item1)
        self.assertEqual(self.store.pending_stats(), [])
        self.assertNotIn("r1", self.store.claim_notice_run_ids())
        self.assertEqual(self.store.steers("page-1", outstanding=True), [])
        self.assertEqual([b for pid, b in self.notion.posts if pid == "page-1"], [])

    async def test_unknown_status_with_surviving_process_still_guards_machine(self):
        """If an unreadable card still has a live process, guards_machine stays True to protect the workspace."""
        self.add_card("page-2", "demo", status="待办", title="同目录任务")
        self.store.put({
            "id": "live-unknown",
            "page_id": "page-1",
            "phase": "running",
            "agent": "Codex",
            "pid": 616161,
            "process_stamp": "stamp-616161",
            "started_at": "2026-12-10T09:00:00+00:00",
            "workspace": str(self.root),
        })
        self.notion.missing.add("page-1")
        with patch("notion_agent.worker.process_alive", side_effect=lambda r: r.get("pid") == 616161):
            await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待办")
        self.assertEqual(self.store.get("live-unknown")["phase"], "running")


if __name__ == "__main__":
    unittest.main()
