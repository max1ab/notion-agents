import asyncio
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from notion_agent.config import initial, load, save
from notion_agent.errors import NO, UNKNOWN, YES, classify_run_failure, format_failure_markdown, sanitize_text
from notion_agent.notion import NotionError, rich, value
from notion_agent.runners import parse_events
from notion_agent.errors import can_safely_auto_retry
from notion_agent.store import Store
from notion_agent.worker import Worker
from tests.test_worker import FakeNotion, page

FORBIDDEN_CHECKLIST_MARKERS = (
    "来源与阶段：",
    "错误码：",
    "退出码：",
    "是否重试：",
    "原会话能否继续：",
    "排查提示：",
)


class UnifiedErrorHandlingTests(unittest.IsolatedAsyncioTestCase):
    def test_ambiguous_lock_and_partial_output(self):
        for message in ("Session is locked. Try again in 30 seconds.", "session_locked",
                        "session is not permanently locked", "会话已锁定，请稍后重试"):
            run = dict(agent="Codex", session_id="test", protocol_error=message, exit_code=1)
            failure = classify_run_failure(run, readable_reply="", final_readable_reply="", stderr_text="")
            self.assertFalse(failure.session_locked, message)
            reply = format_failure_markdown(run, failure, partial_answer="已定位 /nfs/home/demo.txt token=example123456")
            self.assertIn("已定位", reply)
            self.assertNotIn("demo.txt", reply)
            self.assertNotIn("example123456", reply)

    def test_reconnect_without_terminal_event_cannot_replay(self):
        path = self.root / "reconnect.jsonl"
        for event in [
            {"type": "error", "willRetry": True, "message": "connection reset"},
            {"method": "error", "params": {"willRetry": True, "error": {"message": "connection reset"}}},
        ]:
            path.write_text(json.dumps(event) + "\n")
            run = dict(parse_events(path, "Codex"), agent="Codex", exit_code=1)
            self.assertFalse(run["replay_safe"])
            run.update(error="EOFError: connection reset", replay_safe=True)
            failure = classify_run_failure(run, readable_reply="", final_readable_reply="", stderr_text="")
            self.assertEqual(failure.code, "network_error")
            self.assertFalse(can_safely_auto_retry(run, failure)[0])

    def test_past_lock_and_redaction_in_partial_reply(self):
        run = dict(agent="Codex", session_id="test", protocol_error="The session was permanently locked", exit_code=1)
        failure = classify_run_failure(run, readable_reply="", final_readable_reply="", stderr_text="")
        self.assertTrue(failure.session_locked)
        for sample in ["OPENAI_API_KEY=dummy", "DATABASE_PASSWORD=dummy", "GITHUB_TOKEN=dummy",
                       '{"token": "dummy", "api_key": "dummy"}', "Authorization: Basic dummy==", "~/dummy/file"]:
            result = format_failure_markdown(run, failure, partial_answer="已检查 " + sample)
            self.assertIn("已检查", result)
            self.assertNotIn("dummy", result)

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
        self.notion = FakeNotion(page())

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def write_script(self, name: str, body: str) -> str:
        script = self.root / name
        script.write_text("#!/usr/bin/env python3\n" + body)
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return str(script)

    def incoming(self, text: str, cid: str = "human-1", *, created: str = "2099-01-01T00:00:00Z"):
        comment = {
            "id": cid,
            "discussion_id": "human-thread",
            "created_time": created,
            "created_by": {"id": "human", "type": "person"},
            "rich_text": rich(text),
        }
        self.notion.incoming_comments = [*getattr(self.notion, "incoming_comments", []), comment]
        return comment

    def assert_concise_timeline(self, timeline: str):
        for marker in FORBIDDEN_CHECKLIST_MARKERS:
            self.assertNotIn(marker, timeline)

    def reset_card(self, agent: str):
        self.notion.p["properties"]["执行 Agent"]["select"]["name"] = agent
        self.notion.update("page-1", status="待办", run_id="", summary="")
        self.notion.page_blocks.clear()
        self.notion.comments.clear()
        self.notion.incoming_comments = []

    async def test_exit_zero_protocol_failure_across_all_three_executors(self):
        cases = (
            (
                "Codex",
                """
import json, sys
sys.stdin.read()
print(json.dumps({"type": "thread.started", "thread_id": "codex-exit0"}))
print(json.dumps({"type": "turn.failed", "error": "turn failed"}))
sys.exit(0)
""",
            ),
            (
                "Claude Code",
                """
import json, sys
sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "session_id": "claude-exit0"}))
print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": "claude-exit0"}))
sys.exit(0)
""",
            ),
            (
                "agy",
                """
import json, sys
sys.stdin.read()
print(json.dumps({"event": "init", "conversation_id": "agy-exit0"}))
sys.exit(0)
""",
            ),
        )
        self.notion.p["properties"]["状态"]["status"]["name"] = "完成"
        for index, (agent, body) in enumerate(cases):
            with self.subTest(agent=agent):
                card_id = f"exit0-{index}"
                card = page(agent=agent)
                card["id"] = card_id
                self.notion.extra_pages[card_id] = card
                self.config.agents[agent]["command"] = self.write_script(f"exit0-{index}.py", body)

                await Worker(self.config, self.notion, self.store).scan()

                run = self.store.latest(card_id)
                self.assertEqual(run["phase"], "complete")
                self.assertEqual(run["exit_code"], 0)
                self.assertFalse(run["protocol_success"])
                self.assertEqual(run["target_status"], "需处理")
                self.assertEqual(run["failure"]["code"], "protocol_error")
                self.assertEqual(run["failure"]["retryable"], NO)
                self.assertEqual(run["failure"]["can_resume"], UNKNOWN)
                self.assertEqual(value(self.notion.card(card_id), "状态"), "需处理")
                self.assertEqual(value(self.notion.card(card_id), "运行摘要"), f"{agent} 失败 [protocol_error]。")
                timeline = run["timeline_answer"]
                self.assert_concise_timeline(timeline)
                self.assertIn("退出码为 0 但协议未确认完成", timeline)
                self.assertNotIn("这次没能完成任务，需要你确认后再继续", timeline)

    async def test_cyber_policy_is_not_treated_as_permanent_lock_and_allows_followup(self):
        script = self.write_script(
            "codex-cyber-policy.py",
            """
import json, sys
sys.stdin.read()
if "resume" in sys.argv:
    verdict = {"task_outcome": "ready_for_review", "tests": "通过", "limitations": ""}
    print(json.dumps({"type": "thread.started", "thread_id": "codex-policy-sess"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "调整说明后已完成\\n" + json.dumps(verdict)}}))
    print(json.dumps({"type": "turn.completed"}))
    sys.exit(0)
print(json.dumps({"type": "thread.started", "thread_id": "codex-policy-sess"}))
print(json.dumps({"type": "turn.failed", "error": {"message": "Request blocked by policy", "codexErrorInfo": "cyberPolicy"}}))
sys.exit(0)
""",
        )
        self.config.agents["Codex"]["command"] = script
        worker = Worker(self.config, self.notion, self.store)
        await worker.scan()

        first = self.store.latest("page-1")
        self.assertEqual(first["target_status"], "需处理")
        self.assertEqual(first["failure"]["code"], "policy_blocked")
        self.assertEqual(first["failure"]["retryable"], NO)
        self.assertEqual(first["failure"]["can_resume"], UNKNOWN)
        self.assertFalse(first["failure"]["session_locked"])
        self.assertFalse(first.get("session_locked", False))
        self.assertEqual(first.get("execution_retry_attempts", 0), 0)
        self.assertEqual(value(self.notion.p, "运行摘要"), "Codex 失败 [policy_blocked]。")
        self.assert_concise_timeline(first["timeline_answer"])
        self.assertEqual(first["timeline_answer"], "触发安全策略，任务已中断。")

        self.incoming("@codex 请改用安全方式继续")
        await worker.scan()
        second = self.store.latest("page-1")
        self.assertEqual(second["resume_session_id"], "codex-policy-sess")
        self.assertEqual(second["target_status"], "待我验收")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_explicit_permanent_session_lock_blocks_future_resume_callbacks_and_steers(self):
        lock_scripts = (
            (
                "Codex",
                """
import json, sys
sys.stdin.read()
print(json.dumps({"type": "thread.started", "thread_id": "locked-codex"}))
print(json.dumps({"type": "turn.failed", "error": {"message": "cyberPolicy: this session has been permanently locked and cannot be resumed", "codexErrorInfo": "cyberPolicy"}}))
sys.exit(0)
""",
            ),
            (
                "Claude Code",
                """
import json, sys
sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "session_id": "locked-claude"}))
print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": "locked-claude", "errors": ["Session is permanently locked"]}))
sys.exit(0)
""",
            ),
            (
                "agy",
                """
import json, sys
sys.stdin.read()
print(json.dumps({"event": "init", "conversation_id": "locked-agy"}))
print(json.dumps({"event": "result", "result": {"conversation_id": "locked-agy", "status": "FAILED", "error": "conversation permanently locked"}}))
sys.exit(0)
""",
            ),
        )
        self.notion.p["properties"]["状态"]["status"]["name"] = "完成"
        for idx, (agent, body) in enumerate(lock_scripts):
            with self.subTest(agent=agent):
                card_id = f"lock-{idx}"
                card = page(agent=agent)
                card["id"] = card_id
                self.notion.extra_pages[card_id] = card
                self.config.agents[agent]["command"] = self.write_script(f"lock-{idx}.py", body)

                await Worker(self.config, self.notion, self.store).scan()
                run = self.store.latest(card_id)
                self.assertEqual(run["failure"]["code"], "session_locked")
                self.assertEqual(run["failure"]["retryable"], NO)
                self.assertEqual(run["failure"]["can_resume"], NO)
                self.assertTrue(run["failure"]["session_locked"])
                self.assertTrue(run["session_locked"])
                self.assertEqual(value(self.notion.card(card_id), "运行摘要"), f"{agent} 失败 [session_locked]。")
                self.assert_concise_timeline(run["timeline_answer"])
                self.assertIn("永久锁定", run["timeline_answer"])

        self.notion.extra_pages.clear()
        self.reset_card("Codex")
        invocations = []

        async def runner(config, run, store):
            invocations.append(run.get("resume_session_id"))
            if len(invocations) == 1:
                run.update(
                    exit_code=0,
                    protocol_success=True,
                    session_id="sess-to-be-locked",
                    answer='首轮完成\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}',
                )
            else:
                run.update(
                    exit_code=0,
                    protocol_success=False,
                    session_id=None,
                    protocol_error="This session is permanently locked and cannot be resumed",
                )

        worker = Worker(self.config, self.notion, self.store, runner)
        await worker.scan()
        self.incoming("@codex 第二轮", "c-1")
        await worker.scan()
        second = self.store.latest("page-1")
        self.assertTrue(second["session_locked"])
        self.assertEqual(second["locked_session_id"], "sess-to-be-locked")
        self.assertEqual(len(invocations), 2)

        # Follow-up comment refused without invoking CLI.
        self.incoming("@codex 第三轮强行续聊", "c-2")
        await worker.scan()
        self.assertEqual(len(invocations), 2)
        self.assertTrue(any("原会话已永久锁定" in text for text in self.notion.comments.values()))
        self.assertFalse(any("修正后会自动重试" in text for text in self.notion.comments.values()))

        # Automatic callback (自动续跑) refused.
        origin = self.store.history("page-1")[0]
        origin["actions"] = [{"kind": "续跑", "agent": "Codex", "task": "回到原会话继续", "origin": origin["id"]}]
        self.store.put(origin)
        await worker.scan()
        self.assertEqual(len(invocations), 2)
        self.assertIn("永久锁定", self.store.get(origin["id"])["actions"][0]["stopped"])

        # Live steer followup refused.
        steer_comment = self.incoming("@codex 补充指令", "steer-locked")
        self.store.put_steer({
            "page_id": "page-1",
            "agent": "Codex",
            "run_id": second["id"],
            "comment": steer_comment,
            "status": "followup",
        })
        await worker.scan()
        self.assertEqual(len(invocations), 2)
        self.assertEqual(self.store.steers("page-1")[0]["status"], "unavailable")
        self.assertTrue(any("原会话已永久锁定" in text and "无法继续" in text for text in self.notion.comments.values()))

    async def test_model_unavailable_prefers_structured_code_and_never_retries(self):
        cases = (
            ("Codex", '{"type":"thread.started","thread_id":"m-codex"}\n{"type":"turn.failed","error":{"code":"model_not_found","message":"opaque text"}}\n'),
            ("Claude Code", '{"type":"system","subtype":"init","session_id":"m-claude"}\n{"type":"result","subtype":"error_during_execution","is_error":true,"session_id":"m-claude","result":"not_found_error: model claude-unknown is unavailable"}\n'),
            ("agy", '{"event":"init","conversation_id":"m-agy"}\n{"id":4,"error":{"code":"unsupported_model","message":"opaque text"}}\n{"event":"result","result":{"conversation_id":"m-agy","status":"FAILED","error":"opaque text"}}\n'),
        )
        self.notion.p["properties"]["状态"]["status"]["name"] = "完成"
        for idx, (agent, payload) in enumerate(cases):
            with self.subTest(agent=agent):
                card_id = f"model-{idx}"
                card = page(agent=agent)
                card["id"] = card_id
                self.notion.extra_pages[card_id] = card
                counter_file = self.root / f"model-count-{idx}.txt"
                self.config.agents[agent]["command"] = self.write_script(
                    f"model-{idx}.py",
                    f"""
import pathlib, sys
sys.stdin.read()
p = pathlib.Path({str(counter_file)!r})
p.write_text(str(int(p.read_text()) + 1 if p.exists() else 1))
sys.stdout.write({payload!r})
sys.exit(1)
""",
                )
                with patch("notion_agent.worker.EXECUTION_RETRY_DELAYS", (0, 0)):
                    await Worker(self.config, self.notion, self.store).scan()
                self.assertEqual(counter_file.read_text(), "1")
                run = self.store.latest(card_id)
                self.assertEqual(run["failure"]["code"], "model_unavailable")
                self.assertEqual(run["failure"]["retryable"], NO)
                self.assertEqual(value(self.notion.card(card_id), "运行摘要"), f"{agent} 失败 [model_unavailable]。")
                self.assert_concise_timeline(run["timeline_answer"])
                self.assertIn("所选模型不可用，请检查模型配置。", run["timeline_answer"])

    async def test_permission_denied_across_executors_preserves_partial_output_and_never_retries(self):
        cases = (
            (
                "Codex",
                """
import json, sys
sys.stdin.read()
print(json.dumps({"type": "thread.started", "thread_id": "p-codex"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "已定位问题，但写文件被沙箱拒绝"}}))
print(json.dumps({"type": "turn.failed", "error": {"message": "Permission denied by sandbox", "codexErrorInfo": "sandboxError"}}))
sys.exit(0)
""",
                "已定位问题，但写文件被沙箱拒绝",
            ),
            (
                "Claude Code",
                """
import json, sys
sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "session_id": "p-claude"}))
print(json.dumps({"type": "result", "subtype": "success", "session_id": "p-claude", "result": "分析完成但 Bash 权限被拒", "permission_denials": [{"tool_name": "Bash"}]}))
sys.exit(0)
""",
                "分析完成但 Bash 权限被拒",
            ),
            (
                "agy",
                """
import json, sys
sys.stdin.read()
print(json.dumps({"event": "init", "conversation_id": "p-agy"}))
print(json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "ERROR", "tool_info": {"error": {"type": "PERMISSION_DENIED", "message": "permission denied"}}}}))
print(json.dumps({"event": "result", "result": {"conversation_id": "p-agy", "status": "SUCCESS", "response": "已完成只读排查"}}))
sys.exit(0)
""",
                "已完成只读排查",
            ),
        )
        self.notion.p["properties"]["状态"]["status"]["name"] = "完成"
        for idx, (agent, body, partial) in enumerate(cases):
            with self.subTest(agent=agent):
                card_id = f"perm-{idx}"
                card = page(agent=agent)
                card["id"] = card_id
                self.notion.extra_pages[card_id] = card
                self.config.agents[agent]["command"] = self.write_script(f"perm-{idx}.py", body)

                await Worker(self.config, self.notion, self.store).scan()
                run = self.store.latest(card_id)
                self.assertEqual(run["target_status"], "需处理")
                self.assertEqual(run["failure"]["code"], "permission_denied")
                self.assertEqual(run["failure"]["retryable"], NO)
                self.assertEqual(run["failure"]["can_resume"], YES)
                self.assertEqual(run.get("execution_retry_attempts", 0), 0)
                self.assertEqual(value(self.notion.card(card_id), "运行摘要"), f"{agent} 失败 [permission_denied]。")
                self.assert_concise_timeline(run["timeline_answer"])
                self.assertIn(partial, run["timeline_answer"])
                self.assertIn("权限被拒绝或跳过", run["timeline_answer"])

    async def test_progress_only_termination_across_executors(self):
        progress_line = json.dumps(
            {"type": "notion_progress", "percent": 40, "remaining_minutes": 5, "stage": "正在检查模块"},
            ensure_ascii=False,
        )
        cases = (
            (
                "Codex",
                f"""
import json, sys
sys.stdin.read()
print(json.dumps({{"type": "thread.started", "thread_id": "prog-codex"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": {progress_line!r}}}}}))
print(json.dumps({{"type": "turn.completed"}}))
sys.exit(0)
""",
            ),
            (
                "Claude Code",
                f"""
import json, sys
sys.stdin.read()
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "prog-claude"}}))
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": {progress_line!r}}}]}}}}))
print(json.dumps({{"type": "result", "subtype": "success", "session_id": "prog-claude", "result": {progress_line!r}}}))
sys.exit(0)
""",
            ),
            (
                "agy",
                f"""
import json, sys
sys.stdin.read()
print(json.dumps({{"event": "init", "conversation_id": "prog-agy"}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": "prog-agy", "status": "SUCCESS", "response": {progress_line!r}}}}}))
sys.exit(0)
""",
            ),
        )
        self.notion.p["properties"]["状态"]["status"]["name"] = "完成"
        for idx, (agent, body) in enumerate(cases):
            with self.subTest(agent=agent):
                card_id = f"prog-{idx}"
                card = page(agent=agent)
                card["id"] = card_id
                self.notion.extra_pages[card_id] = card
                self.config.agents[agent]["command"] = self.write_script(f"prog-{idx}.py", body)

                await Worker(self.config, self.notion, self.store).scan()
                run = self.store.latest(card_id)
                self.assertEqual(run["target_status"], "需处理")
                self.assertEqual(run["failure"]["code"], "progress_only")
                self.assertEqual(run["failure"]["stage"], "result")
                self.assertEqual(run["failure"]["retryable"], NO)
                self.assertEqual(run["failure"]["can_resume"], YES)
                self.assertEqual(value(self.notion.card(card_id), "运行摘要"), f"{agent} 失败 [progress_only]。")
                self.assert_concise_timeline(run["timeline_answer"])
                self.assertIn("仅输出执行进度就结束", run["timeline_answer"])
                self.assertNotIn("notion_progress", run["timeline_answer"])

    async def test_rate_limit_and_network_bounded_backoff_retry_recovers_exhausts_and_skips_unsafe(self):
        # 1) Explicitly replay-safe transient rate limit recovers on attempt 3 with backoff.
        counter = self.root / "retry-recover.txt"
        self.config.agents["Codex"]["command"] = self.write_script(
            "retry-recover.py",
            f"""
import json, pathlib, sys
sys.stdin.read()
p = pathlib.Path({str(counter)!r})
n = (int(p.read_text()) if p.exists() else 0) + 1
p.write_text(str(n))
if n < 3:
    print(json.dumps({{"type": "thread.started", "thread_id": f"temp-{{n}}"}}))
    print(json.dumps({{"type": "turn.failed", "error": {{"code": "rate_limit_exceeded", "message": "HTTP 429"}}}}))
    sys.exit(1)
verdict = {{"task_outcome": "ready_for_review", "tests": "通过", "limitations": ""}}
print(json.dumps({{"type": "thread.started", "thread_id": "recovered-sess"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "重试后成功\\n" + json.dumps(verdict)}}}}))
print(json.dumps({{"type": "turn.completed"}}))
sys.exit(0)
""",
        )
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        with patch("notion_agent.worker.EXECUTION_RETRY_DELAYS", (3, 9)), patch(
            "notion_agent.worker.asyncio.sleep", side_effect=fake_sleep
        ):
            await Worker(self.config, self.notion, self.store).scan()

        run = self.store.latest("page-1")
        self.assertEqual(counter.read_text(), "3")
        self.assertEqual(sleeps, [3, 9])
        self.assertEqual(run["target_status"], "待我验收")
        self.assertEqual(run["session_id"], "recovered-sess")
        self.assertEqual(run["execution_retry_attempts"], 2)
        self.assertIn("已自动重试 2 次", value(self.notion.p, "运行摘要"))
        self.assertTrue((Path(run["run_dir"]) / "events.attempt-1.jsonl").is_file())
        self.assertTrue((Path(run["run_dir"]) / "events.attempt-2.jsonl").is_file())

        # 2) Explicitly replay-safe transient network error exhausts retry cap and stops cleanly.
        exhaust_counter = self.root / "retry-exhaust.txt"
        card2 = page(agent="agy")
        card2["id"] = "page-exhaust"
        self.notion.extra_pages["page-exhaust"] = card2
        self.config.agents["agy"]["command"] = self.write_script(
            "retry-exhaust.py",
            f"""
import json, pathlib, sys
sys.stdin.read()
p = pathlib.Path({str(exhaust_counter)!r})
n = (int(p.read_text()) if p.exists() else 0) + 1
p.write_text(str(n))
print(json.dumps({{"event": "init", "conversation_id": f"net-{{n}}"}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": f"net-{{n}}", "status": "ERROR", "error": "ECONNRESET connection reset by peer"}}}}))
sys.exit(1)
""",
        )
        sleeps.clear()
        with patch("notion_agent.worker.EXECUTION_RETRY_DELAYS", (2, 6)), patch(
            "notion_agent.worker.asyncio.sleep", side_effect=fake_sleep
        ):
            await Worker(self.config, self.notion, self.store).scan()
        self.assertEqual(exhaust_counter.read_text(), "3")
        self.assertEqual(sleeps, [2, 6])
        exhausted = self.store.latest("page-exhaust")
        self.assertEqual(exhausted["target_status"], "需处理")
        self.assertEqual(exhausted["failure"]["code"], "network_error")
        self.assertTrue(exhausted["failure"]["auto_retry_exhausted"])
        self.assertEqual(value(self.notion.card("page-exhaust"), "运行摘要"), "agy 失败 [network_error] · 已自动重试 2 次")
        self.assert_concise_timeline(exhausted["timeline_answer"])
        self.assertIn("已自动重试 2 次仍失败", exhausted["timeline_answer"])

        # 3) Rate limit AFTER tool execution is NOT retried.
        unsafe_counter = self.root / "retry-unsafe-tool.txt"
        card3 = page(agent="Codex")
        card3["id"] = "page-unsafe-tool"
        self.notion.extra_pages["page-unsafe-tool"] = card3
        self.config.agents["Codex"]["command"] = self.write_script(
            "retry-unsafe-tool.py",
            f"""
import json, pathlib, sys
sys.stdin.read()
p = pathlib.Path({str(unsafe_counter)!r})
n = (int(p.read_text()) if p.exists() else 0) + 1
p.write_text(str(n))
print(json.dumps({{"type": "thread.started", "thread_id": "unsafe-codex"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "command_execution", "command": "pytest"}}}}))
print(json.dumps({{"type": "turn.failed", "error": {{"code": "rate_limit_exceeded", "message": "HTTP 429"}}}}))
sys.exit(1)
""",
        )
        sleeps.clear()
        with patch("notion_agent.worker.EXECUTION_RETRY_DELAYS", (1, 2)), patch(
            "notion_agent.worker.asyncio.sleep", side_effect=fake_sleep
        ):
            await Worker(self.config, self.notion, self.store).scan()
        self.assertEqual(unsafe_counter.read_text(), "1")
        self.assertEqual(sleeps, [])
        self.assertIn("避免重复执行", self.store.latest("page-unsafe-tool")["timeline_answer"])

        # 4) Network error AFTER partial assistant output preserves partial text and skips retry.
        partial_counter = self.root / "retry-unsafe-partial.txt"
        card4 = page(agent="Claude Code")
        card4["id"] = "page-unsafe-partial"
        self.notion.extra_pages["page-unsafe-partial"] = card4
        self.config.agents["Claude Code"]["command"] = self.write_script(
            "retry-unsafe-partial.py",
            f"""
import json, pathlib, sys
sys.stdin.read()
p = pathlib.Path({str(partial_counter)!r})
n = (int(p.read_text()) if p.exists() else 0) + 1
p.write_text(str(n))
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "partial-claude"}}))
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "已完成模块 A 排查，准备继续模块 B。"}}]}}}}, ensure_ascii=False))
print(json.dumps({{"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": "partial-claude", "result": "HTTP 503 service unavailable"}}))
sys.exit(1)
""",
        )
        with patch("notion_agent.worker.EXECUTION_RETRY_DELAYS", (1, 2)), patch(
            "notion_agent.worker.asyncio.sleep", side_effect=fake_sleep
        ):
            await Worker(self.config, self.notion, self.store).scan()
        self.assertEqual(partial_counter.read_text(), "1")
        partial_run = self.store.latest("page-unsafe-partial")
        self.assertIn("已完成模块 A 排查，准备继续模块 B。", partial_run["timeline_answer"])
        self.assertIn("避免重复执行", partial_run["timeline_answer"])

    async def test_incomplete_tool_events_or_uncertain_execution_never_auto_retries(self):
        """Missing tool events, malformed event lines, multi-turn crashes, or stderr-only errors must not auto-retry."""
        cases = (
            # Stderr-only network error without clean protocol failure event (process crashed after thread.started).
            (
                "Codex",
                "codex-stderr-only.py",
                """
import json, sys
sys.stdin.read()
print(json.dumps({"type": "thread.started", "thread_id": "uncertain-codex"}))
sys.stderr.write("ECONNRESET connection reset by peer\\n")
sys.exit(1)
""",
            ),
            # Truncated/malformed JSON line in events.jsonl before rate limit error -> tool event could be lost.
            (
                "Codex",
                "codex-malformed.py",
                """
import json, sys
sys.stdin.read()
print(json.dumps({"type": "thread.started", "thread_id": "malformed-codex"}))
print('{"type":"item.completed","item":{"type":"command_execu')
print(json.dumps({"type": "turn.failed", "error": {"code": "rate_limit_exceeded", "message": "HTTP 429"}}))
sys.exit(1)
""",
            ),
            # Claude Code result with num_turns > 1 (prior turns may have run tools even if omitted from log).
            (
                "Claude Code",
                "claude-multiturn.py",
                """
import json, sys
sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "session_id": "multi-claude"}))
print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True, "num_turns": 2, "session_id": "multi-claude", "result": "HTTP 429 rate_limit_exceeded"}))
sys.exit(1)
""",
            ),
            # agy step_update with unknown/incomplete step_type before network error.
            (
                "agy",
                "agy-unknown-step.py",
                """
import json, sys
sys.stdin.read()
print(json.dumps({"event": "init", "conversation_id": "unk-step-agy"}))
print(json.dumps({"event": "step_update", "step_update": {"state": "RUNNING"}}))
print(json.dumps({"event": "result", "result": {"conversation_id": "unk-step-agy", "status": "ERROR", "error": "ECONNRESET connection reset"}}))
sys.exit(1)
""",
            ),
        )
        self.notion.p["properties"]["状态"]["status"]["name"] = "完成"
        for idx, (agent, script_name, body) in enumerate(cases):
            with self.subTest(case=script_name):
                card_id = f"incomplete-{idx}"
                card = page(agent=agent)
                card["id"] = card_id
                self.notion.extra_pages[card_id] = card
                counter = self.root / f"incomplete-count-{idx}.txt"
                wrapped = (
                    f"import pathlib\n_p = pathlib.Path({str(counter)!r})\n"
                    f"_p.write_text(str((int(_p.read_text()) if _p.exists() else 0) + 1))\n"
                    + body
                )
                self.config.agents[agent]["command"] = self.write_script(script_name, wrapped)
                with patch("notion_agent.worker.EXECUTION_RETRY_DELAYS", (0, 0)):
                    await Worker(self.config, self.notion, self.store).scan()
                self.assertEqual(counter.read_text(), "1")
                run = self.store.latest(card_id)
                self.assertFalse(run.get("replay_safe", False))
                self.assertEqual(run.get("execution_retry_attempts", 0), 0)
                self.assertEqual(run["target_status"], "需处理")
                self.assertIn("未自动重试", run["timeline_answer"])

    async def test_retry_pauses_on_notion_status_read_failure_and_rechecks_before_continuing(self):
        # 1) Transient Notion read failure during retry check: pauses, re-verifies open card, then retries & succeeds.
        attempts = 0

        async def recover_runner(config, run, store):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                run.update(
                    exit_code=1,
                    protocol_success=False,
                    protocol_error="HTTP 429 rate_limit_exceeded",
                    replay_safe=True,
                )
            else:
                run.update(
                    exit_code=0,
                    protocol_success=True,
                    session_id="rechecked-sess",
                    answer='核实后重试成功\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}',
                )

        worker = Worker(self.config, self.notion, self.store, recover_runner)
        orig_launch_failure = worker.launch_failure
        verify_calls = 0

        def flaky_launch_failure(run):
            nonlocal verify_calls
            if attempts >= 1:
                verify_calls += 1
                if verify_calls == 1:
                    raise NotionError("Notion GET pages/page-1: HTTP 503")
            return orig_launch_failure(run)

        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        with patch.object(worker, "launch_failure", side_effect=flaky_launch_failure), patch(
            "notion_agent.worker.EXECUTION_RETRY_DELAYS", (4, 12)
        ), patch("notion_agent.worker.RETRY_VERIFY_DELAYS", (3, 7)), patch(
            "notion_agent.worker.asyncio.sleep", side_effect=fake_sleep
        ):
            await worker.scan()

        self.assertEqual(verify_calls, 2)
        self.assertEqual(attempts, 2)
        self.assertEqual(sleeps, [4, 3])
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

        # 2) Persistent Notion read failure: status stays unknown -> pauses, NEVER relaunches CLI, seals safely.
        card2 = page(agent="Codex")
        card2["id"] = "page-unknown-status"
        self.notion.extra_pages["page-unknown-status"] = card2
        unknown_attempts = 0

        async def always_rate_limited(config, run, store):
            nonlocal unknown_attempts
            unknown_attempts += 1
            run.update(
                exit_code=1,
                protocol_success=False,
                protocol_error="HTTP 429 rate_limit_exceeded",
                replay_safe=True,
            )

        worker2 = Worker(self.config, self.notion, self.store, always_rate_limited)
        orig_lf2 = worker2.launch_failure
        fail_checks = 0

        def always_failing_check(run):
            nonlocal fail_checks
            if run["page_id"] == "page-unknown-status" and unknown_attempts >= 1:
                fail_checks += 1
                raise NotionError("Notion GET pages/page-unknown-status: timeout")
            return orig_lf2(run)

        sleeps.clear()
        with patch.object(worker2, "launch_failure", side_effect=always_failing_check), patch(
            "notion_agent.worker.EXECUTION_RETRY_DELAYS", (2, 6)
        ), patch("notion_agent.worker.RETRY_VERIFY_DELAYS", (3, 7)), patch(
            "notion_agent.worker.asyncio.sleep", side_effect=fake_sleep
        ):
            await worker2.scan()

        self.assertEqual(unknown_attempts, 1)  # NEVER retried while card status was unknown!
        self.assertEqual(fail_checks, 3)  # Initial check + 2 rechecks.
        self.assertEqual(sleeps, [2, 3, 7])
        paused = self.store.latest("page-unknown-status")
        self.assertEqual(paused["failure"]["code"], "rate_limited")
        self.assertEqual(paused.get("execution_retry_attempts", 0), 0)
        self.assertIn("无法核实卡片状态", paused["timeline_answer"])

        # 3) Notion fails once, then recovers and shows card was closed (完成) -> stops without relaunch or writes.
        card3 = page(agent="Codex")
        card3["id"] = "page-closed-after-outage"
        self.notion.extra_pages["page-closed-after-outage"] = card3
        closed_attempts = 0

        async def rate_limited_once(config, run, store):
            nonlocal closed_attempts
            closed_attempts += 1
            run.update(
                exit_code=1,
                protocol_success=False,
                protocol_error="HTTP 429 rate_limit_exceeded",
                replay_safe=True,
            )

        worker3 = Worker(self.config, self.notion, self.store, rate_limited_once)
        orig_lf3 = worker3.launch_failure
        outage_checks = 0

        def outage_then_closed(run):
            nonlocal outage_checks
            if run["page_id"] == "page-closed-after-outage" and closed_attempts >= 1:
                outage_checks += 1
                if outage_checks == 1:
                    raise NotionError("Notion GET pages: HTTP 502")
                self.notion.update("page-closed-after-outage", status="完成")
            return orig_lf3(run)

        with patch.object(worker3, "launch_failure", side_effect=outage_then_closed), patch(
            "notion_agent.worker.EXECUTION_RETRY_DELAYS", (2, 6)
        ), patch("notion_agent.worker.RETRY_VERIFY_DELAYS", (3, 7)), patch(
            "notion_agent.worker.asyncio.sleep", side_effect=fake_sleep
        ):
            await worker3.scan()

        self.assertEqual(closed_attempts, 1)
        self.assertEqual(outage_checks, 2)
        closed_run = self.store.latest("page-closed-after-outage")
        self.assertEqual(closed_run["phase"], "complete")
        self.assertEqual(closed_run["closed_status"], "完成")
        self.assertEqual(value(self.notion.card("page-closed-after-outage"), "状态"), "完成")
        self.assertEqual(self.notion.timeline_text("page-closed-after-outage"), "")

    async def test_trash_during_retry_backoff_prevents_relaunch(self):
        attempts = []

        async def limited(config, run, store):
            attempts.append(run["id"])
            run.update(exit_code=1, protocol_success=False, protocol_error="HTTP 429 rate_limit_exceeded",
                       replay_safe=True)

        async def trash(_delay):
            self.notion.p["in_trash"] = True

        worker = Worker(self.config, self.notion, self.store, limited)
        with patch("notion_agent.worker.asyncio.sleep", side_effect=trash):
            await worker.scan()
        self.assertTrue(self.notion.p["in_trash"])
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.notion.timeline_text(), "")
        self.notion.p.update(in_trash=False, archived=True)
        self.assertIn("归档", worker.launch_failure(self.store.latest("page-1")))

    async def test_closing_card_during_retry_backoff_honors_terminal_state_protection(self):
        # 1) Closed detected during recheck right after backoff sleep.
        attempts = 0

        async def rate_limited_runner(config, run, store):
            nonlocal attempts
            attempts += 1
            run.update(
                exit_code=1,
                protocol_success=False,
                protocol_error="HTTP 429 rate_limit_exceeded",
                replay_safe=True,
            )

        async def close_during_sleep(_delay):
            self.notion.update("page-1", status="放弃")

        with patch("notion_agent.worker.EXECUTION_RETRY_DELAYS", (5, 15)), patch(
            "notion_agent.worker.asyncio.sleep", side_effect=close_during_sleep
        ):
            await Worker(self.config, self.notion, self.store, rate_limited_runner).scan()

        self.assertEqual(attempts, 1)
        run = self.store.latest("page-1")
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(run["closed_status"], "放弃")
        self.assertEqual(value(self.notion.p, "状态"), "放弃")
        self.assertEqual(self.notion.timeline_text(), "")

        # 2) Live background job cancelled by Lifecycle.handle_closed_page mid-backoff.
        card2 = page(agent="Codex")
        card2["id"] = "page-cancel-backoff"
        self.notion.extra_pages["page-cancel-backoff"] = card2
        entered_backoff = asyncio.Event()
        bg_attempts = 0

        async def bg_rate_limited(config, run, store):
            nonlocal bg_attempts
            bg_attempts += 1
            run.update(
                exit_code=1,
                protocol_success=False,
                protocol_error="HTTP 429 rate_limit_exceeded",
                replay_safe=True,
            )

        orig_sleep = asyncio.sleep

        async def wait_until_cancelled(delay):
            entered_backoff.set()
            await orig_sleep(60)

        worker = Worker(self.config, self.notion, self.store, bg_rate_limited)
        with patch("notion_agent.worker.EXECUTION_RETRY_DELAYS", (5, 15)), patch(
            "notion_agent.worker.asyncio.sleep", side_effect=wait_until_cancelled
        ):
            await worker.scan(background=True)
            await asyncio.wait_for(entered_backoff.wait(), 2)
            self.notion.update("page-cancel-backoff", status="放弃")
            worker.lifecycle.handle_closed_page(self.notion.card("page-cancel-backoff"))
            for _, job in list(worker.jobs.values()):
                await job

        self.assertEqual(bg_attempts, 1)
        bg_run = self.store.latest("page-cancel-backoff")
        self.assertEqual(bg_run["phase"], "complete")
        self.assertEqual(bg_run["closed_status"], "放弃")
        self.assertEqual(self.notion.timeline_text("page-cancel-backoff"), "")

    async def test_unknown_error_preserves_unknown_retryable_and_resumable_without_retrying(self):
        cases = (
            ("Codex", '{"type":"thread.started","thread_id":"unk-codex"}\n{"type":"turn.failed","error":{"message":"opaque_vendor_fault_XZ991"}}\n'),
            ("Claude Code", '{"type":"system","subtype":"init","session_id":"unk-claude"}\n{"type":"result","subtype":"error_during_execution","is_error":true,"session_id":"unk-claude","errors":["opaque_vendor_fault_XZ991"]}\n'),
            ("agy", '{"event":"init","conversation_id":"unk-agy"}\n{"event":"result","result":{"conversation_id":"unk-agy","status":"FAILED","error":"opaque_vendor_fault_XZ991"}}\n'),
        )
        self.notion.p["properties"]["状态"]["status"]["name"] = "完成"
        for idx, (agent, payload) in enumerate(cases):
            with self.subTest(agent=agent):
                card_id = f"unk-{idx}"
                card = page(agent=agent)
                card["id"] = card_id
                self.notion.extra_pages[card_id] = card
                self.config.agents[agent]["command"] = self.write_script(
                    f"unknown-{idx}.py",
                    f"import sys\nsys.stdin.read()\nsys.stdout.write({payload!r})\nsys.exit(1)\n",
                )
                with patch("notion_agent.worker.EXECUTION_RETRY_DELAYS", (0, 0)):
                    await Worker(self.config, self.notion, self.store).scan()

                run = self.store.latest(card_id)
                self.assertEqual(run["target_status"], "需处理")
                self.assertEqual(run["failure"]["code"], "unknown_error")
                self.assertEqual(run["failure"]["retryable"], UNKNOWN)
                self.assertEqual(run["failure"]["can_resume"], UNKNOWN)
                self.assertEqual(run.get("execution_retry_attempts", 0), 0)
                self.assertEqual(value(self.notion.card(card_id), "运行摘要"), f"{agent} 失败 [unknown_error]。")
                self.assert_concise_timeline(run["timeline_answer"])
                self.assertNotIn("opaque_vendor_fault_XZ991", run["timeline_answer"])
                self.assertIn("未自动重试且原会话状态未知", run["timeline_answer"])

    async def test_redaction_never_leaks_tokens_paths_or_raw_logs_for_normal_or_handoff(self):
        secrets = (
            "sk-live-SUPERSECRET987654",
            "ntn_secret_token_888777666",
            "TopSecretProxyPass",
            "RAW_TRACEBACK_LINE_999",
            "/Users/r00t/private/keys.pem",
            "/private/var/secret/dump.log",
        )
        sanitized = sanitize_text(
            "Authorization: Bearer sk-live-SUPERSECRET987654 "
            "https://alice:TopSecretProxyPass@proxy.internal/x "
            "token=ntn_secret_token_888777666 path=/Users/r00t/private/keys.pem"
        )
        for s in ("sk-live-SUPERSECRET987654", "TopSecretProxyPass", "ntn_secret_token_888777666", "/Users/r00t/private/keys.pem"):
            self.assertNotIn(s, sanitized)

        self.config.agents["Codex"]["command"] = self.write_script(
            "codex-delegate.py",
            """
import json, sys
sys.stdin.read()
verdict = {"task_outcome": "ready_for_review", "tests": "通过", "limitations": ""}
print(json.dumps({"type": "thread.started", "thread_id": "codex-ok"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "改动已完成\\n@claude 请审查\\n" + json.dumps(verdict)}}))
print(json.dumps({"type": "turn.completed"}))
""",
        )
        self.config.agents["Claude Code"]["command"] = self.write_script(
            "claude-secret-fail.py",
            """
import json, sys
sys.stdin.read()
sys.stderr.write("RAW_TRACEBACK_LINE_999\\nAuthorization: Bearer sk-live-SUPERSECRET987654\\n")
sys.stderr.write("HTTPS_PROXY=https://alice:TopSecretProxyPass@proxy.internal:8080\\n")
sys.stderr.write("File /Users/r00t/private/keys.pem\\n")
print(json.dumps({"type": "system", "subtype": "init", "session_id": "claude-leak"}))
print(json.dumps({
    "type": "result",
    "subtype": "error_during_execution",
    "is_error": True,
    "session_id": "claude-leak",
    "errors": ["model claude-bad not found using token=ntn_secret_token_888777666 at /private/var/secret/dump.log"],
}))
sys.exit(0)
""",
        )
        worker = Worker(self.config, self.notion, self.store)
        await worker.scan()
        await worker.scan()

        handoff = self.store.latest("page-1")
        self.assertEqual(handoff["agent"], "Claude Code")
        self.assertEqual(handoff["automatic"]["kind"], "派单")
        self.assertEqual(handoff["failure"]["code"], "model_unavailable")
        notion_payload = "\n".join([
            value(self.notion.p, "运行摘要"),
            handoff["timeline_answer"],
            handoff["reply_notice"],
            self.notion.timeline_text(),
            *self.notion.comments.values(),
            json.dumps(handoff["failure"], ensure_ascii=False),
        ])
        for secret in secrets:
            self.assertNotIn(secret, notion_payload)
        self.assertIn("RAW_TRACEBACK_LINE_999", (Path(handoff["run_dir"]) / "stderr.log").read_text())

    async def test_first_turn_followup_and_automatic_handoff_share_consistent_concise_display(self):
        async def failing_model_runner(config, run, store):
            if run["page_id"] == "card-handoff" and run["agent"] == "Codex":
                run.update(
                    exit_code=0,
                    protocol_success=True,
                    session_id="codex-src",
                    answer='首轮已完成\n@claude 请复核\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}',
                )
                return
            if run["page_id"] == "card-followup" and not run.get("trigger"):
                run.update(
                    exit_code=0,
                    protocol_success=True,
                    session_id="claude-prev",
                    answer='首轮正常\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}',
                )
                return
            run.update(
                exit_code=0,
                protocol_success=False,
                session_id=run.get("resume_session_id") or "claude-fail-sess",
                answer="已完成前半段核对，准备调用模型复核。",
                error_events=[{"code": "model_not_found"}],
            )

        self.notion.p["properties"]["状态"]["status"]["name"] = "完成"
        for cid, agent in (("card-first", "Claude Code"), ("card-followup", "Claude Code"), ("card-handoff", "Codex")):
            c = page(agent=agent)
            c["id"] = cid
            self.notion.extra_pages[cid] = c

        worker = Worker(self.config, self.notion, self.store, failing_model_runner)
        for _ in range(3):
            await worker.scan()

        followup_comment = {
            "id": "followup-c1",
            "discussion_id": "t-followup",
            "created_time": "2099-01-01T00:00:00Z",
            "created_by": {"id": "human", "type": "person"},
            "rich_text": rich("@claude 继续检查"),
        }
        orig_list = self.notion.list_comments
        self.notion.list_comments = lambda pid: [followup_comment] if pid == "card-followup" else orig_list(pid)
        await worker.scan()
        await worker.scan()

        first_run = self.store.latest("card-first")
        followup_run = self.store.latest("card-followup")
        handoff_run = self.store.latest("card-handoff")

        self.assertIsNone(first_run.get("trigger"))
        self.assertIsNotNone(followup_run.get("trigger"))
        self.assertIsNone(followup_run.get("automatic"))
        self.assertEqual(handoff_run["automatic"]["kind"], "派单")

        for cid, run in (("card-first", first_run), ("card-followup", followup_run), ("card-handoff", handoff_run)):
            with self.subTest(card=cid):
                self.assertEqual(run["failure"]["code"], "model_unavailable")
                self.assertEqual(run["failure"]["source"], "Claude Code")
                self.assertEqual(run["failure"]["retryable"], NO)
                self.assertEqual(run["failure"]["can_resume"], YES)
                self.assertEqual(value(self.notion.card(cid), "运行摘要"), "Claude Code 失败 [model_unavailable]。")
                body = run["timeline_answer"]
                self.assert_concise_timeline(body)
                self.assertIn("所选模型不可用，请检查模型配置。", body)
                self.assertIn("已保留的部分成果：", body)
                self.assertIn("已完成前半段核对，准备调用模型复核。", body)


if __name__ == "__main__":
    unittest.main()
