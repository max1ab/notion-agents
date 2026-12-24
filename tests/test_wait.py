from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from notion_agent.cli import parser, resolve_config_path
from notion_agent.config import NOTION_AGENT_CONFIG_ENV
from notion_agent.store import Store
from notion_agent.wait import EXIT_EARLY, EXIT_TIMEOUT, parse_issue_ref, wait_for_delivery


PAGE_ID = "11111111-2222-4333-8444-555555555555"


def run(run_id, *, phase="complete", status="待我验收", **extra):
    return {
        "id": run_id,
        "page_id": PAGE_ID,
        "phase": phase,
        "target_status": status,
        "agent": "Codex",
        "ended_at": "2026-01-01T00:00:01+00:00",
        "delivered_at": "2026-01-01T00:00:01+00:00",
        **extra,
    }


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.store = Store(self.state)
        self.addCleanup(self.store.db.close)
        self.addCleanup(self.tmp.cleanup)

    def test_parse_issue_ref_accepts_url_and_raw_ids(self):
        self.assertEqual(parse_issue_ref(PAGE_ID), PAGE_ID)
        self.assertEqual(parse_issue_ref(PAGE_ID.replace("-", "")), PAGE_ID)
        self.assertEqual(parse_issue_ref(f"https://www.notion.so/{PAGE_ID.replace('-', '')}"), PAGE_ID)

    def test_cli_config_resolution_does_not_override_explicit_path(self):
        env_path = self.state / "from-env.toml"
        explicit = self.state / "explicit.toml"
        with patch.dict(os.environ, {NOTION_AGENT_CONFIG_ENV: str(env_path)}, clear=False):
            implicit = parser().parse_args(["wait", PAGE_ID])
            explicit_args = parser().parse_args(["--config", str(explicit), "wait", PAGE_ID])
            self.assertEqual(resolve_config_path(implicit), env_path.resolve())
            self.assertEqual(resolve_config_path(explicit_args), explicit.resolve())
        with self.assertRaisesRegex(ValueError, "--config 不能为空"):
            resolve_config_path(parser().parse_args(["--config", "", "wait", PAGE_ID]))

    def test_exact_run_returns_already_delivered_result(self):
        self.store.put(run("r1"))
        result = wait_for_delivery(self.state, PAGE_ID, run_id="r1", timeout=1, interval=0.01)
        self.assertEqual(result.code, 0)
        self.assertEqual(result.payload["run_id"], "r1")
        self.assertEqual(result.payload["status"], "待我验收")

    def test_comment_anchor_resolves_triggered_run(self):
        self.store.put(run("r1", trigger={"id": "comment-1"}))
        result = wait_for_delivery(self.state, PAGE_ID, comment_id="comment-1", timeout=1, interval=0.01)
        self.assertEqual(result.code, 0)
        self.assertEqual(result.payload["run_id"], "r1")

    def test_comment_followup_ignores_source_run_until_new_trigger_is_delivered(self):
        self.store.put(run("r1"))
        self.store.put_steer({
            "page_id": PAGE_ID, "agent": "Codex", "run_id": "r1",
            "comment": {"id": "comment-2"}, "status": "followup",
        })
        calls = 0

        def sleep(_):
            nonlocal calls
            calls += 1
            if calls == 1:
                self.store.put(run("r2", trigger={"id": "comment-2"}))

        result = wait_for_delivery(
            self.state, PAGE_ID, comment_id="comment-2", timeout=1, interval=0.01, sleep_fn=sleep
        )
        self.assertEqual(result.code, 0)
        self.assertEqual(result.payload["run_id"], "r2")

    def test_comment_steered_status_can_use_source_run(self):
        self.store.put(run("r1"))
        self.store.put_steer({
            "page_id": PAGE_ID, "agent": "Codex", "run_id": "r1",
            "comment": {"id": "comment-2"}, "status": "steered",
        })
        result = wait_for_delivery(self.state, PAGE_ID, comment_id="comment-2", timeout=1, interval=0.01)
        self.assertEqual(result.code, 0)
        self.assertEqual(result.payload["run_id"], "r1")

    def test_comment_unavailable_stops_early(self):
        self.store.put(run("r1", phase="delivering"))
        self.store.put_steer({
            "page_id": PAGE_ID, "agent": "Codex", "run_id": "r1",
            "comment": {"id": "comment-2"}, "status": "unavailable",
        })
        result = wait_for_delivery(self.state, PAGE_ID, comment_id="comment-2", timeout=1, interval=0.01)
        self.assertEqual(result.code, EXIT_EARLY)
        self.assertIn("unavailable", result.payload["reason"])

    def test_comment_trigger_can_arrive_after_wait_starts(self):
        calls = 0

        def sleep(_):
            nonlocal calls
            calls += 1
            if calls == 1:
                self.store.put(run("r1", trigger={"id": "comment-late"}))

        result = wait_for_delivery(
            self.state, PAGE_ID, comment_id="comment-late", timeout=1, interval=0.01, sleep_fn=sleep
        )
        self.assertEqual(result.code, 0)
        self.assertEqual(result.payload["run_id"], "r1")

    def test_default_wait_ignores_existing_delivered_run(self):
        self.store.put(run("r-old"))
        calls = 0

        def sleep(_):
            nonlocal calls
            calls += 1
            if calls == 1:
                self.store.put(run("r-new"))

        result = wait_for_delivery(self.state, PAGE_ID, timeout=1, interval=0.01, sleep_fn=sleep)
        self.assertEqual(result.code, 0)
        self.assertEqual(result.payload["run_id"], "r-new")

    def test_default_wait_continues_after_harness_intermediate_run(self):
        current = run("r-stage-1", phase="delivering", status="执行中")
        self.store.put(current)
        calls = 0

        def sleep(_):
            nonlocal calls
            calls += 1
            if calls == 1:
                current.update(phase="complete")
                self.store.put(current)
                self.store.put(run("r-stage-2", phase="delivering", status="待我验收"))
            elif calls == 2:
                self.store.put(run("r-stage-2", status="待我验收"))

        result = wait_for_delivery(self.state, PAGE_ID, timeout=1, interval=0.01, sleep_fn=sleep)
        self.assertEqual(result.code, 0)
        self.assertEqual(result.payload["run_id"], "r-stage-2")

    def test_exact_completed_intermediate_run_stops_early(self):
        self.store.put(run("r-stage", status="执行中"))
        result = wait_for_delivery(self.state, PAGE_ID, run_id="r-stage", timeout=1, interval=0.01)
        self.assertEqual(result.code, EXIT_EARLY)
        self.assertIn("最终交付", result.payload["reason"])

    def test_default_wait_tracks_active_run_without_replaying_old_result(self):
        current = run("r-active", phase="delivering")
        self.store.put(current)
        calls = 0

        def sleep(_):
            nonlocal calls
            calls += 1
            if calls == 1:
                current.update(phase="complete")
                self.store.put(current)

        result = wait_for_delivery(self.state, PAGE_ID, timeout=1, interval=0.01, sleep_fn=sleep)
        self.assertEqual(result.code, 0)
        self.assertEqual(result.payload["run_id"], "r-active")

    def test_after_run_ignores_old_result_and_returns_next_delivery(self):
        self.store.put(run("r-old"))
        calls = 0

        def sleep(_):
            nonlocal calls
            calls += 1
            if calls == 1:
                self.store.put(run("r-new", ended_at="2026-01-01T00:00:02+00:00"))

        result = wait_for_delivery(
            self.state, PAGE_ID, after_run_id="r-old", timeout=1, interval=0.01, sleep_fn=sleep
        )
        self.assertEqual(result.code, 0)
        self.assertEqual(result.payload["run_id"], "r-new")

    def test_hold_stops_without_waiting_for_timeout(self):
        self.store.put(run("r-hold", phase="hold", status="需处理"))
        result = wait_for_delivery(self.state, PAGE_ID, run_id="r-hold", timeout=10, interval=0.01)
        self.assertEqual(result.code, EXIT_EARLY)
        self.assertIn("hold", result.payload["reason"])

    def test_closed_card_stops_early(self):
        self.store.mark_card_closed(PAGE_ID, "2026-01-01T00:00:00+00:00")
        result = wait_for_delivery(self.state, PAGE_ID, timeout=1, interval=0.01)
        self.assertEqual(result.code, EXIT_EARLY)
        self.assertEqual(result.payload["reason"], "任务卡已关闭")

    def test_anchor_validation_rejects_empty_and_conflicts(self):
        with self.assertRaisesRegex(ValueError, "--comment 不能为空"):
            wait_for_delivery(self.state, PAGE_ID, comment_id="  ")
        with self.assertRaisesRegex(ValueError, "只能三选一"):
            wait_for_delivery(self.state, PAGE_ID, run_id="r1", comment_id="c1")
        with self.assertRaisesRegex(ValueError, "timeout"):
            wait_for_delivery(self.state, PAGE_ID, timeout=-1)
        with self.assertRaisesRegex(ValueError, "interval"):
            wait_for_delivery(self.state, PAGE_ID, interval=0)

    def test_timeout_has_shell_timeout_exit_code(self):
        result = wait_for_delivery(self.state, PAGE_ID, timeout=0.02, interval=0.01)
        self.assertEqual(result.code, EXIT_TIMEOUT)
        self.assertEqual(result.payload["reason"], "等待超时")

    def test_wait_does_not_create_missing_database(self):
        missing = Path(self.tmp.name) / "missing"
        result = wait_for_delivery(missing, PAGE_ID, timeout=0.01, interval=0.01)
        self.assertEqual(result.code, EXIT_TIMEOUT)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
