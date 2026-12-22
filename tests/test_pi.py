import asyncio
import base64
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from notion_agent import cli, pi
from notion_agent.config import initial, load, save
from notion_agent.errors import can_safely_auto_retry, classify_run_failure
from notion_agent.executors import get_executor
from notion_agent.harnesses.single import delegation_request
from notion_agent.images import ImageError
from notion_agent.live import LiveTurn
from notion_agent.notion import value
from notion_agent.permissions import resolve_permission_policy
from notion_agent.progress import ProgressStream
from notion_agent.prompt import prompt_for
from notion_agent.runners import (
    child_environment,
    command,
    disable_memory_args_for,
    execute,
    live_command,
    parse_events,
)
from notion_agent.store import Store
from notion_agent.worker import Worker, mentioned_agents, outcome, readable_answer
from tests.test_images import ImageNotion, PNG_A, image_block
from tests.test_live import Pipe
from tests.test_worker import FakeNotion, page


class ExecutorInterfaceTests(unittest.TestCase):
    def test_unknown_executor_raises_explicit_error_across_all_entry_points(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            events = root / "events.jsonl"
            events.write_text("{}\n")
            cfg_path = root / "config.toml"
            data = initial()
            data["agents"]["Codex"]["command"] = "/usr/bin/true"
            data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
            save(data, cfg_path)
            cfg = load(cfg_path)

            with self.assertRaisesRegex(ValueError, "未知执行器"):
                get_executor("MysteryAgent")
            with self.assertRaisesRegex(ValueError, "未知执行器"):
                command("MysteryAgent", {"command": "/usr/bin/true"}, root)
            with self.assertRaisesRegex(ValueError, "未知执行器"):
                live_command("MysteryAgent", {"command": "/usr/bin/true"}, root, None, False)
            with self.assertRaisesRegex(ValueError, "未知执行器"):
                parse_events(events, "MysteryAgent")
            with self.assertRaisesRegex(ValueError, "未知执行器"):
                disable_memory_args_for("MysteryAgent", {})
            with self.assertRaisesRegex(ValueError, "未知执行器"):
                child_environment(cfg, "MysteryAgent", {})
            with self.assertRaisesRegex(ValueError, "未知执行器"):
                ProgressStream("MysteryAgent")
            with self.assertRaisesRegex(ValueError, "未知执行器"):
                LiveTurn("MysteryAgent", SimpleNamespace(), io.StringIO())
            with self.assertRaisesRegex(ValueError, "未知执行器"):
                resolve_permission_policy("MysteryAgent", {})

            data["agents"]["MysteryAgent"] = {"command": "/usr/bin/true"}
            save(data, cfg_path)
            with self.assertRaisesRegex(ValueError, "未知 Agent"):
                load(cfg_path)

    def test_child_environment_scrubs_pi_and_other_agent_vars(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg_path = Path(directory) / "config.toml"
            data = initial()
            data["agents"]["Codex"]["command"] = "/usr/bin/true"
            data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
            data["agents"]["pi"] = {"command": "/usr/bin/true"}
            save(data, cfg_path)
            cfg = load(cfg_path)
            dirty = {
                "NOTION_TOKEN": "secret",
                "CODEX_THREAD_ID": "t1",
                "CLAUDECODE": "1",
                "PI_SESSION_ID": "pi-parent",
                "PI_SESSION_FILE": "/tmp/parent.jsonl",
                "PI_PROVIDER": "openai",
                "PI_MODEL": "gpt-test",
                "PI_REASONING_LEVEL": "high",
                "PI_CODING_AGENT": "true",
                "AI_AGENT": "pi",
                "OSC7577_TOKEN": "tok",
                "KEEP_ME": "yes",
            }
            with patch.dict(os.environ, dirty, clear=False):
                env = child_environment(cfg, "pi", cfg.agents["pi"])
            for key in dirty:
                if key == "KEEP_ME":
                    self.assertEqual(env[key], "yes")
                else:
                    self.assertNotIn(key, env)

    def test_mentions_delegation_and_prompt_aliases_include_pi(self):
        self.assertEqual(mentioned_agents("@pi 请检查边界条件"), ["pi"])
        self.assertEqual(mentioned_agents("@PI 和 @codex 分别看下"), ["pi", "Codex"])
        self.assertEqual(
            delegation_request({"agent": "Codex"}, "完成。\n@pi 请复核测试覆盖"),
            [{"kind": "派单", "agent": "pi", "task": "请复核测试覆盖"}],
        )
        self.assertEqual(delegation_request({"agent": "pi"}, "完成。\n@pi 自己继续"), [])

        run = {
            "page_id": "12345678-1234-1234-1234-1234567890ab",
            "workspace": "/tmp/ws",
            "project_settings": {"path": "/tmp/ws"},
            "snapshot": {"title": "测试", "body": "正文"},
        }
        text = prompt_for(run, enabled_agents=["Codex", "Claude Code", "agy", "pi"])
        self.assertIn("@codex、@claude、@agy 或 @pi", text)
        text_no_agy = prompt_for(run, enabled_agents=["Codex", "Claude Code", "pi"])
        self.assertIn("@codex、@claude 或 @pi", text_no_agy)


class PiConfigAndPermissionTests(unittest.TestCase):
    def test_pi_command_defaults_and_disallowed_args(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "protocol.txt").write_text("Protocol rules")
            settings = {"command": "/usr/local/bin/pi"}
            argv = live_command("pi", settings, root, None, False)
            self.assertEqual(argv[:4], ["/usr/local/bin/pi", "--mode", "rpc", "--offline"])
            self.assertIn("--no-approve", argv)
            self.assertNotIn("--model", argv)
            self.assertNotIn("--provider", argv)
            idx = argv.index("--append-system-prompt")
            prompt_file = Path(argv[idx + 1])
            self.assertTrue(prompt_file.is_file())
            self.assertIn("Protocol rules", prompt_file.read_text())

            # Explicit --approve disables automatic --no-approve.
            argv_approve = live_command("pi", {"command": "/usr/local/bin/pi", "args": ["--approve"]}, root, None, False)
            self.assertIn("--approve", argv_approve)
            self.assertNotIn("--no-approve", argv_approve)

            # Resume requires session_file and passes --session <file>, never --session-id.
            sess_file = root / "s1.jsonl"
            sess_file.write_text('{"type":"session","id":"s1"}\n')
            resumed = live_command("pi", settings, root, "s1", False, session_file=str(sess_file))
            self.assertIn("--session", resumed)
            self.assertEqual(resumed[resumed.index("--session") + 1], str(sess_file))
            self.assertNotIn("--session-id", resumed)
            self.assertIn("--append-system-prompt", resumed)

            with self.assertRaisesRegex(ValueError, "缺少原会话文件路径"):
                live_command("pi", settings, root, "s1", False)

            for bad in (
                ["--mode", "json"],
                ["--mode=text"],
                ["--print"],
                ["-p"],
                ["--session", "abc"],
                ["--session-id", "abc"],
                ["--continue"],
                ["-c"],
                ["--resume"],
                ["-r"],
                ["--no-session"],
                ["--fork", "abc"],
            ):
                with self.subTest(bad=bad):
                    with self.assertRaisesRegex(ValueError, "pi 不支持配置参数"):
                        pi.validate_args(bad)

    def test_pi_permissions_and_doctor(self):
        # Supports full_access, custom, legacy_args; rejects workspace_write, read_only, tool_approval, rules.
        self.assertEqual(resolve_permission_policy("pi", {})["profile"], "legacy_args")
        self.assertEqual(resolve_permission_policy("pi", {"permissions": {"profile": "full_access"}})["profile"], "full_access")
        self.assertEqual(
            resolve_permission_policy("pi", {"permissions": {"profile": "custom"}}, {"profile": "workspace_write"})["profile"],
            "custom",
        )
        for bad_profile in ("workspace_write", "read_only"):
            with self.assertRaisesRegex(ValueError, "pi 不支持权限档位"):
                resolve_permission_policy("pi", {"permissions": {"profile": bad_profile}})
            with self.assertRaisesRegex(ValueError, "pi 不支持权限档位"):
                resolve_permission_policy("pi", {}, {"profile": bad_profile})
        with self.assertRaisesRegex(ValueError, "不支持 tool_approval"):
            resolve_permission_policy("pi", {"permissions": {"tool_approval": "deny"}})
        with self.assertRaisesRegex(ValueError, "不支持全局"):
            resolve_permission_policy("pi", {}, {"tool_approval": "auto_approve"})
        with self.assertRaisesRegex(ValueError, "不支持 deny 规则数组"):
            resolve_permission_policy("pi", {"permissions": {"deny": ["bash"]}})

        with tempfile.TemporaryDirectory() as directory:
            cfg_path = Path(directory) / "config.toml"
            data = initial()
            data["agents"]["Codex"]["command"] = "/usr/bin/true"
            data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
            data["agents"]["pi"] = {"command": "/usr/bin/true", "permissions": {"profile": "full_access"}}
            save(data, cfg_path)
            store = Store(Path(directory) / ".state")
            self.addCleanup(store.db.close)
            with (
                patch("notion_agent.cli.Notion", autospec=True) as notion_cls,
                patch("notion_agent.cli.Store", return_value=store),
                patch.dict(os.environ, {"NOTION_TOKEN": "fake"}),
                redirect_stdout(io.StringIO()) as output,
            ):
                notion_cls.return_value.parent_property = None
                cli.run(cli.parser().parse_args(["--config", str(cfg_path), "doctor"]))
            self.assertIn("pi 权限策略：配置意图 profile=full_access", output.getvalue())
            self.assertIn("pi 无内建沙箱", output.getvalue())


class PiEventParsingAndProgressTests(unittest.TestCase):
    def _parse(self, events):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            path.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events))
            return parse_events(path, "pi")

    def test_protocol_completion_boundaries(self):
        base_session = {"type": "notion_pi_session", "session_id": "pi-1", "session_file": "/tmp/pi-1.jsonl"}
        ok_msg = {
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Done"}], "stopReason": "stop"},
        }

        # Happy path: agent_settled(aborted=false) + stopReason=stop + session_id
        parsed = self._parse([base_session, ok_msg, {"type": "agent_settled", "aborted": False}])
        self.assertTrue(parsed["protocol_success"])
        self.assertEqual(parsed["session_id"], "pi-1")
        self.assertEqual(parsed["session_file"], "/tmp/pi-1.jsonl")
        self.assertEqual(parsed["answer"], "Done")

        # Missing session_file cannot be resumed -> must not report protocol_success
        no_file = self._parse([
            {"type": "notion_pi_session", "session_id": "pi-1", "session_file": None},
            ok_msg,
            {"type": "agent_settled", "aborted": False},
        ])
        self.assertFalse(no_file["protocol_success"])
        self.assertIn("会话文件路径", no_file["protocol_error"])

        # Native pi auto_retry recovery succeeds cleanly without mutating global settings
        recovered = self._parse([
            base_session,
            {"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "HTTP 429"}},
            {"type": "auto_retry_start", "attempt": 1, "maxAttempts": 3, "delayMs": 1000, "errorMessage": "HTTP 429"},
            {"type": "auto_retry_end", "success": True, "attempt": 1},
            ok_msg,
            {"type": "agent_settled", "aborted": False},
        ])
        self.assertTrue(recovered["protocol_success"])
        self.assertEqual(recovered["answer"], "Done")

        # agent_end WITHOUT agent_settled -> failure
        no_settle = self._parse([base_session, ok_msg, {"type": "agent_end", "messages": []}])
        self.assertFalse(no_settle["protocol_success"])
        self.assertFalse(no_settle["replay_safe"])
        self.assertIn("agent_settled", no_settle["protocol_error"])

        # agent_settled(aborted=True) -> failure, not replay safe
        aborted = self._parse([base_session, ok_msg, {"type": "agent_settled", "aborted": True}])
        self.assertFalse(aborted["protocol_success"])
        self.assertFalse(aborted["replay_safe"])

        # Non-stop stopReasons even with agent_settled(aborted=False) -> failure
        for reason in ("error", "aborted", "length", "deferred", "pending"):
            with self.subTest(stop_reason=reason):
                bad = self._parse([
                    base_session,
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "partial"}],
                            "stopReason": reason,
                            "errorMessage": f"failed ({reason})",
                        },
                    },
                    {"type": "agent_settled", "aborted": False},
                ])
                self.assertFalse(bad["protocol_success"])
                failure = classify_run_failure(dict(bad, agent="pi", exit_code=0), readable_reply="partial")
                self.assertIsNotNone(failure)

    def test_retry_safety_isolates_side_effects_and_malformed_stdout(self):
        base_session = {"type": "notion_pi_session", "session_id": "pi-1", "session_file": "/tmp/pi-1.jsonl"}
        rate_err = {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [],
                "stopReason": "error",
                "errorMessage": "HTTP 429 rate_limit_exceeded",
            },
        }
        settled = {"type": "agent_settled", "aborted": False}

        # Clean first-packet rate limit with zero side effects -> replay_safe=True
        clean = self._parse([base_session, rate_err, settled])
        self.assertFalse(clean["protocol_success"])
        self.assertTrue(clean["replay_safe"])
        run_clean = dict(clean, agent="pi", exit_code=0)
        failure = classify_run_failure(run_clean)
        self.assertEqual(failure.code, "rate_limited")
        self.assertEqual(can_safely_auto_retry(run_clean, failure)[0], True)

        # Tool execution before 429 -> side_effects_observed=True, replay_safe=False
        with_tool = self._parse([
            base_session,
            {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash", "args": {}},
            rate_err,
            settled,
        ])
        self.assertTrue(with_tool["side_effects_observed"])
        self.assertFalse(with_tool["replay_safe"])
        self.assertEqual(can_safely_auto_retry(dict(with_tool, agent="pi", exit_code=0), failure)[0], False)

        # Assistant toolCall block or compaction_start -> side_effects_observed=True, replay_safe=False
        for side_event in (
            {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "toolCall", "id": "1", "name": "edit"}], "stopReason": "toolUse"}},
            {"type": "compaction_start", "reason": "threshold"},
        ):
            with self.subTest(event=side_event["type"]):
                parsed = self._parse([base_session, side_event, rate_err, settled])
                self.assertTrue(parsed["side_effects_observed"])
                self.assertFalse(parsed["replay_safe"])

        # Malformed stdout marker -> malformed_events > 0, replay_safe=False
        malformed = self._parse([base_session, {"notion_malformed_stdout": True}, rate_err, settled])
        self.assertEqual(malformed["malformed_events"], 1)
        self.assertFalse(malformed["replay_safe"])

    def test_pi_progress_stream_handles_deltas_and_message_end_fallback(self):
        report = '{"type":"notion_progress","percent":65,"remaining_minutes":4,"stage":"正在验证 pi 协议"}'
        stream = ProgressStream("pi")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            ev1 = {"type": "message_start", "message": {"role": "assistant"}}
            ev2 = {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": report[:25]}}
            ev3 = {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": report[25:]}}
            ev4 = {"type": "tool_execution_start", "toolCallId": "t1", "toolName": "read"}
            path.write_text("".join(json.dumps(e) + "\n" for e in (ev1, ev2)))
            self.assertIsNone(stream.summary(path, 100))
            with path.open("a") as fh:
                fh.write("".join(json.dumps(e) + "\n" for e in (ev3, ev4)))
            self.assertEqual(stream.summary(path, 110), "██████░░░░ 65% · 正在验证 pi 协议 · 约剩 4 分钟")
            # message_end repeating text after deltas does not reset countdown timer.
            ev5 = {
                "type": "message_end",
                "message": {"role": "assistant", "content": [{"type": "text", "text": report}], "stopReason": "stop"},
            }
            with path.open("a") as fh:
                fh.write(json.dumps(ev5) + "\n")
            self.assertEqual(stream.summary(path, 175), "██████░░░░ 65% · 正在验证 pi 协议 · 约剩 3 分钟")

        # Fallback when provider emits only message_end without text_delta
        stream2 = ProgressStream("pi")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            ev = {
                "type": "message_end",
                "message": {"role": "assistant", "content": [{"type": "text", "text": report}], "stopReason": "stop"},
            }
            path.write_text(json.dumps(ev) + "\n")
            self.assertEqual(stream2.summary(path, 200), "██████░░░░ 65% · 正在验证 pi 协议 · 约剩 4 分钟")


class PiLiveProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
        self.events = io.StringIO()

    def feed(self, message):
        self.process.stdout.feed_data(json.dumps(message, ensure_ascii=False).encode() + b"\n")

    async def sent(self):
        return await asyncio.wait_for(self.process.stdin.messages.get(), 2)

    async def start(self, *, prompt="initial prompt", resume=None, session_file=None, images=()):
        live = LiveTurn("pi", self.process, self.events)
        task = asyncio.create_task(
            live.run(prompt, "/project", resume, {}, images=images, session_file=session_file)
        )
        self.addAsyncCleanup(self._cleanup, task)
        return live, task

    async def _cleanup(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _handshake(self, *, session_id="pi-s1", session_file="/tmp/pi-s1.jsonl", message_count=0, model=None):
        req = await self.sent()
        self.assertEqual(req["type"], "get_state")
        data = {"sessionId": session_id, "sessionFile": session_file, "messageCount": message_count}
        if model is not None:
            data["model"] = model
        self.feed({"type": "response", "id": req["id"], "command": "get_state", "success": True, "data": data})

    async def _finish_verify(self, *, session_id="pi-s1", session_file="/tmp/pi-s1.jsonl", pending_message_count=0):
        verify_req = await self.sent()
        self.assertEqual(verify_req["type"], "get_state")
        self.feed({
            "type": "response",
            "id": verify_req["id"],
            "command": "get_state",
            "success": True,
            "data": {
                "sessionId": session_id,
                "sessionFile": session_file,
                "messageCount": 2,
                "pendingMessageCount": pending_message_count,
            },
        })

    async def test_streaming_steer_extension_ui_and_slash_prefix(self):
        live, task = await self.start(prompt="/api/v1 bug report")
        await self._handshake()
        prompt_req = await self.sent()
        self.assertEqual(prompt_req["type"], "prompt")
        self.assertFalse(prompt_req["message"].lstrip().startswith("/"))
        self.assertIn("/api/v1 bug report", prompt_req["message"])
        self.feed({"type": "response", "id": prompt_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        await asyncio.sleep(0)

        # Extension dialog requests are auto-cancelled; fire-and-forget notify is ignored.
        for idx, method in enumerate(("select", "confirm", "input", "editor"), 1):
            self.feed({"type": "extension_ui_request", "id": f"ui-{idx}", "method": method, "title": "Confirm?"})
            ui_resp = await self.sent()
            self.assertEqual(ui_resp, {"type": "extension_ui_response", "id": f"ui-{idx}", "cancelled": True})
        self.feed({"type": "extension_ui_request", "id": "ui-notify", "method": "notify", "message": "info"})

        # Offer slash-prefixed steer during active turn.
        receipts = []
        self.assertEqual(live.offer("/skill:foo extra", lambda req: receipts.append(("sending", req)), lambda s: receipts.append(("done", s))), "sending")
        steer_req = await self.sent()
        self.assertEqual(steer_req["type"], "prompt")
        self.assertEqual(steer_req["streamingBehavior"], "steer")
        self.assertFalse(steer_req["message"].lstrip().startswith("/"))
        self.assertIn("/skill:foo extra", steer_req["message"])
        self.feed({"type": "response", "id": steer_req["id"], "command": "prompt", "success": True, "data": {"disposition": "queued"}})
        self.feed({"type": "queue_update", "steering": [steer_req["message"]], "followUp": []})
        self.feed({"type": "queue_update", "steering": [], "followUp": []})
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Steered reply"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        await self._finish_verify()
        await asyncio.wait_for(task, 2)

        self.assertEqual([r[0] for r in receipts], ["sending", "done"])
        self.assertEqual(receipts[-1][1], "steered")
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed = parse_events(p, "pi")
        self.assertTrue(parsed["protocol_success"])
        self.assertEqual(parsed["answer"], "Steered reply")

    async def test_idle_race_steer_continues_in_same_process_without_dropping(self):
        live, task = await self.start()
        await self._handshake()
        prompt_req = await self.sent()
        self.feed({"type": "response", "id": prompt_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        await asyncio.sleep(0)

        receipts = []
        self.assertEqual(live.offer("last second addition", lambda _: None, receipts.append), "sending")
        steer_req = await self.sent()
        # Primary turn settles BEFORE steer response arrives!
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "First answer"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        await asyncio.sleep(0)
        self.assertFalse(task.done())

        # Pi receives prompt(streamingBehavior="steer") while idle -> disposition="started"
        self.feed({"type": "response", "id": steer_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Continued answer"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        await self._finish_verify()
        await asyncio.wait_for(task, 2)

        self.assertEqual(receipts, ["continued"])
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed = parse_events(p, "pi")
        self.assertTrue(parsed["protocol_success"])
        self.assertEqual(parsed["final_answer"], "Continued answer")
        self.assertEqual(parsed["answer"], "First answer\n\n---\n\nContinued answer")

    async def test_idle_race_continuation_partial_text_without_message_end_never_reuses_prior_verdict(self):
        live, task = await self.start()
        await self._handshake()
        prompt_req = await self.sent()
        self.feed({"type": "response", "id": prompt_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        await asyncio.sleep(0)

        receipts = []
        live.offer("extra requirement", lambda _: None, receipts.append)
        steer_req = await self.sent()
        verdict = '{"task_outcome":"ready_for_review","tests":"ok","limitations":""}'
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": f"First done\n{verdict}"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        # Idle-race steer starts continuation, which emits only partial delta and settles with NO message_end!
        self.feed({"type": "response", "id": steer_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        self.feed({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "partial continuation only"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        await self._finish_verify()
        await asyncio.wait_for(task, 2)

        self.assertEqual(receipts, ["uncertain"])
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed = parse_events(p, "pi")
        self.assertFalse(parsed["protocol_success"])
        self.assertFalse(parsed["replay_safe"])
        self.assertEqual(parsed["final_answer"], "partial continuation only")
        self.assertEqual(outcome(parsed["final_answer"])["task_outcome"], "needs_attention")
        self.assertIn("First done", parsed["answer"])
        self.assertIn("partial continuation only", parsed["answer"])

    async def test_idle_race_continuation_eof_before_second_settle_fails_protocol(self):
        live, task = await self.start()
        await self._handshake()
        prompt_req = await self.sent()
        self.feed({"type": "response", "id": prompt_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        await asyncio.sleep(0)

        receipts = []
        live.offer("extra requirement", lambda _: None, receipts.append)
        steer_req = await self.sent()
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "First done"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        self.feed({"type": "response", "id": steer_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        self.process.stdout.feed_eof()
        with self.assertRaises(EOFError):
            await asyncio.wait_for(task, 2)

        self.assertEqual(receipts, ["uncertain"])
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed = parse_events(p, "pi")
        self.assertFalse(parsed["protocol_success"])
        self.assertIn("agent_settled", parsed["protocol_error"])

    async def test_queued_steer_incomplete_followup_never_reuses_prior_verdict_or_marks_steered(self):
        verdict = '{"task_outcome":"ready_for_review","tests":"ok","limitations":""}'

        # Case A: queued steer accepted BEFORE Turn 1's message_end, then consumed into an incomplete Turn 2.
        live, task = await self.start()
        await self._handshake()
        prompt_req = await self.sent()
        self.feed({"type": "response", "id": prompt_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        await asyncio.sleep(0)

        receipts = []
        live.offer("follow-up fix", lambda _: None, receipts.append)
        steer_req = await self.sent()
        self.feed({"type": "response", "id": steer_req["id"], "command": "prompt", "success": True, "data": {"disposition": "queued"}})
        self.feed({"type": "queue_update", "steering": [steer_req["message"]], "followUp": []})
        # Primary turn finishes with ready_for_review while steer is still queued.
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": f"First done\n{verdict}"}], "stopReason": "stop"},
        })
        # Steer is dequeued and consumed, but new response emits only partial text_delta with NO message_end!
        self.feed({"type": "queue_update", "steering": [], "followUp": []})
        self.feed({"type": "message_end", "message": {"role": "user", "content": steer_req["message"]}})
        self.feed({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "partial queued steer answer"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        await self._finish_verify()
        await asyncio.wait_for(task, 2)

        self.assertEqual(receipts, ["uncertain"])
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed = parse_events(p, "pi")
        self.assertFalse(parsed["protocol_success"])
        self.assertFalse(parsed["replay_safe"])
        self.assertEqual(parsed["final_answer"], "partial queued steer answer")
        self.assertEqual(outcome(parsed["final_answer"])["task_outcome"], "needs_attention")

        # Case B: queued steer accepted AFTER Turn 1's message_end, then new turn emits only text_delta.
        self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
        self.events = io.StringIO()
        live2, task2 = await self.start()
        await self._handshake()
        prompt_req2 = await self.sent()
        self.feed({"type": "response", "id": prompt_req2["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": f"First done\n{verdict}"}], "stopReason": "stop"},
        })
        await asyncio.sleep(0)
        receipts2 = []
        live2.offer("another check", lambda _: None, receipts2.append)
        steer_req2 = await self.sent()
        self.feed({"type": "response", "id": steer_req2["id"], "command": "prompt", "success": True, "data": {"disposition": "queued"}})
        self.feed({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "partial only"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        await self._finish_verify()
        await asyncio.wait_for(task2, 2)

        self.assertEqual(receipts2, ["uncertain"])
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed2 = parse_events(p, "pi")
        self.assertFalse(parsed2["protocol_success"])
        self.assertEqual(parsed2["final_answer"], "partial only")
        self.assertEqual(outcome(parsed2["final_answer"])["task_outcome"], "needs_attention")

    async def test_unconsumed_queued_steer_and_pending_message_count_fail_closed(self):
        verdict = '{"task_outcome":"ready_for_review","tests":"ok","limitations":""}'

        # 1) Exact review repro: queued steer stays in queue + post-verify reports pendingMessageCount=1.
        live, task = await self.start()
        await self._handshake()
        prompt_req = await self.sent()
        self.feed({"type": "response", "id": prompt_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        await asyncio.sleep(0)

        receipts = []
        live.offer("unconsumed supplement", lambda _: None, receipts.append)
        steer_req = await self.sent()
        self.feed({"type": "response", "id": steer_req["id"], "command": "prompt", "success": True, "data": {"disposition": "queued"}})
        self.feed({"type": "queue_update", "steering": [steer_req["message"]], "followUp": []})
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": f"First done\n{verdict}"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        await self._finish_verify(pending_message_count=1)
        with self.assertRaisesRegex(ValueError, "未消费的排队指令"):
            await asyncio.wait_for(task, 2)

        self.assertEqual(receipts, ["uncertain"])
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed = parse_events(p, "pi")
        self.assertFalse(parsed["protocol_success"])
        self.assertFalse(parsed["replay_safe"])
        self.assertEqual(parsed["final_answer"], "")
        self.assertEqual(outcome(parsed["final_answer"])["task_outcome"], "needs_attention")
        self.assertIn("First done", parsed["answer"])
        self.assertIn("后续补充尚待处理", parsed["answer"])

        # 2) Even if queue_update was not emitted, pendingMessageCount=1 in post-verify prevents "steered" & success.
        self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
        self.events = io.StringIO()
        live2, task2 = await self.start()
        await self._handshake()
        prompt_req2 = await self.sent()
        self.feed({"type": "response", "id": prompt_req2["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        await asyncio.sleep(0)

        receipts2 = []
        live2.offer("unseen queue item", lambda _: None, receipts2.append)
        steer_req2 = await self.sent()
        self.feed({"type": "response", "id": steer_req2["id"], "command": "prompt", "success": True, "data": {"disposition": "queued"}})
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": f"First done\n{verdict}"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        await self._finish_verify(pending_message_count=1)
        with self.assertRaisesRegex(ValueError, "未消费的排队指令"):
            await asyncio.wait_for(task2, 2)

        self.assertEqual(receipts2, ["uncertain"])
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed2 = parse_events(p, "pi")
        self.assertFalse(parsed2["protocol_success"])
        self.assertEqual(outcome(parsed2["final_answer"])["task_outcome"], "needs_attention")

        # 3) Standalone parse_events fails when verify get_state reports pendingMessageCount > 0 without notion_pi_error.
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            raw = [
                {"type": "notion_pi_session", "session_id": "pi-1", "session_file": "/tmp/pi-1.jsonl"},
                {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": f"Done\n{verdict}"}], "stopReason": "stop"}},
                {"type": "agent_settled", "aborted": False},
                {"type": "response", "id": "verify-9", "command": "get_state", "success": True,
                 "data": {"sessionId": "pi-1", "sessionFile": "/tmp/pi-1.jsonl", "pendingMessageCount": 1}},
            ]
            p.write_text("".join(json.dumps(e) + "\n" for e in raw))
            parsed3 = parse_events(p, "pi")
        self.assertFalse(parsed3["protocol_success"])
        self.assertFalse(parsed3["replay_safe"])
        self.assertEqual(outcome(parsed3["final_answer"])["task_outcome"], "needs_attention")

    async def test_missing_primary_prompt_response_still_verifies_session_and_fails_closed(self):
        verdict = '{"task_outcome":"ready_for_review","tests":"ok","limitations":""}'

        # 1) Missing prompt response -> still invokes second get_state AND fails closed.
        _, task1 = await self.start()
        await self._handshake()
        await self.sent()  # prompt sent, but pi never replies with response(id=prompt_id)
        self.feed({"type": "message_end", "message": {"role": "user", "content": "initial prompt"}})
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": f"Done\n{verdict}"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        # Second get_state MUST still be requested!
        await self._finish_verify()
        with self.assertRaisesRegex(ValueError, "未返回主 prompt 命令的确认回执"):
            await asyncio.wait_for(task1, 2)
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed1 = parse_events(p, "pi")
        self.assertFalse(parsed1["protocol_success"])
        self.assertFalse(parsed1["replay_safe"])

        # 2) Missing prompt response + session drift on second get_state -> detects drift and clears answer.
        self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
        self.events = io.StringIO()
        _, task2 = await self.start()
        await self._handshake()
        await self.sent()
        self.feed({"type": "message_end", "message": {"role": "user", "content": "initial prompt"}})
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": f"Drifted\n{verdict}"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        verify_req = await self.sent()
        self.assertEqual(verify_req["type"], "get_state")
        self.feed({
            "type": "response",
            "id": verify_req["id"],
            "command": "get_state",
            "success": True,
            "data": {"sessionId": "drifted-id", "sessionFile": "/tmp/drifted.jsonl", "messageCount": 2},
        })
        with self.assertRaisesRegex(ValueError, "会话 ID 在执行期间发生变化"):
            await asyncio.wait_for(task2, 2)
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed2 = parse_events(p, "pi")
        self.assertFalse(parsed2["protocol_success"])
        self.assertEqual(parsed2["answer"], "")

    async def test_missing_session_file_and_post_verify_eof_fail_closed(self):
        # 1) Initial get_state without sessionFile fails closed before sending prompt
        _, task1 = await self.start()
        req1 = await self.sent()
        self.feed({"type": "response", "id": req1["id"], "command": "get_state", "success": True,
                   "data": {"sessionId": "ephemeral-1", "messageCount": 0}})
        with self.assertRaisesRegex(ValueError, "会话文件路径"):
            await asyncio.wait_for(task1, 2)
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed1 = parse_events(p, "pi")
        self.assertFalse(parsed1["protocol_success"])

        # 2) Resume get_state without sessionFile fails closed as mismatch
        self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
        self.events = io.StringIO()
        _, task2 = await self.start(resume="expected-id", session_file="/tmp/s1.jsonl")
        req2 = await self.sent()
        self.feed({"type": "response", "id": req2["id"], "command": "get_state", "success": True,
                   "data": {"sessionId": "expected-id", "messageCount": 3}})
        with self.assertRaisesRegex(ValueError, "缺少会话文件路径"):
            await asyncio.wait_for(task2, 2)

        # 3) Post-settle get_state EOF fails closed instead of returning protocol_success=True
        self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
        self.events = io.StringIO()
        _, task3 = await self.start()
        await self._handshake()
        prompt_req = await self.sent()
        self.feed({"type": "response", "id": prompt_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Looked ok"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        verify_req = await self.sent()
        self.assertEqual(verify_req["type"], "get_state")
        self.process.stdout.feed_eof()
        with self.assertRaisesRegex(ValueError, "结束前会话复核阶段提前关闭连接"):
            await asyncio.wait_for(task3, 2)
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed3 = parse_events(p, "pi")
        self.assertFalse(parsed3["protocol_success"])
        self.assertFalse(parsed3["replay_safe"])

        # 4) Post-settle get_state missing sessionFile fails closed & clears answer
        self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
        self.events = io.StringIO()
        _, task4 = await self.start()
        await self._handshake()
        prompt_req4 = await self.sent()
        self.feed({"type": "response", "id": prompt_req4["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Unverified"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        verify_req4 = await self.sent()
        self.feed({"type": "response", "id": verify_req4["id"], "command": "get_state", "success": True,
                   "data": {"sessionId": "pi-s1", "messageCount": 2}})
        with self.assertRaisesRegex(ValueError, "会话文件路径在执行期间发生变化或缺失"):
            await asyncio.wait_for(task4, 2)
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed4 = parse_events(p, "pi")
        self.assertFalse(parsed4["protocol_success"])
        self.assertEqual(parsed4["answer"], "")

    async def test_idle_race_continuation_failure_marks_steer_uncertain(self):
        live, task = await self.start()
        await self._handshake()
        prompt_req = await self.sent()
        self.feed({"type": "response", "id": prompt_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        await asyncio.sleep(0)

        receipts = []
        live.offer("follow up", lambda _: None, receipts.append)
        steer_req = await self.sent()
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "First answer"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        self.feed({"type": "response", "id": steer_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "upstream error"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        await self._finish_verify()
        await asyncio.wait_for(task, 2)

        self.assertEqual(receipts, ["uncertain"])
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed = parse_events(p, "pi")
        self.assertFalse(parsed["protocol_success"])

    async def test_preflight_prompt_failure_leaves_no_ghost_session(self):
        _, task = await self.start()
        await self._handshake(session_id="ghost-session", session_file="/tmp/nonexistent.jsonl")
        prompt_req = await self.sent()
        self.feed({"type": "response", "id": prompt_req["id"], "command": "prompt", "success": False, "error": "No API key found for provider"})
        await asyncio.wait_for(task, 2)
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed = parse_events(p, "pi")
        self.assertIsNone(parsed["session_id"])
        self.assertNotIn("session_file", parsed)
        self.assertFalse(parsed["protocol_success"])
        failure = classify_run_failure(dict(parsed, agent="pi", exit_code=0))
        self.assertEqual(failure.code, "auth_failed")

    async def test_resume_checks_session_id_message_count_and_drift(self):
        # 1) Session ID mismatch on resume
        _, task1 = await self.start(resume="expected-id", session_file="/tmp/s1.jsonl")
        req1 = await self.sent()
        self.feed({"type": "response", "id": req1["id"], "command": "get_state", "success": True,
                   "data": {"sessionId": "other-id", "sessionFile": "/tmp/s1.jsonl", "messageCount": 3}})
        with self.assertRaisesRegex(ValueError, "pi 未确认恢复指定会话"):
            await asyncio.wait_for(task1, 2)

        # 2) Blank session (messageCount == 0) on resume
        self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
        self.events = io.StringIO()
        _, task2 = await self.start(resume="expected-id", session_file="/tmp/s1.jsonl")
        req2 = await self.sent()
        self.feed({"type": "response", "id": req2["id"], "command": "get_state", "success": True,
                   "data": {"sessionId": "expected-id", "sessionFile": "/tmp/s1.jsonl", "messageCount": 0}})
        with self.assertRaisesRegex(ValueError, "原会话消息为空"):
            await asyncio.wait_for(task2, 2)

        # 2b) Mismatched sessionFile path even when sessionId matches
        self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
        self.events = io.StringIO()
        _, task2b = await self.start(resume="expected-id", session_file="/tmp/s1.jsonl")
        req2b = await self.sent()
        self.feed({"type": "response", "id": req2b["id"], "command": "get_state", "success": True,
                   "data": {"sessionId": "expected-id", "sessionFile": "/tmp/other.jsonl", "messageCount": 3}})
        with self.assertRaisesRegex(ValueError, "会话文件路径不一致"):
            await asyncio.wait_for(task2b, 2)

        # 3) Mid-run session drift detected by post-settle get_state clears answer
        self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
        self.events = io.StringIO()
        _, task3 = await self.start(resume="expected-id", session_file="/tmp/s1.jsonl")
        await self._handshake(session_id="expected-id", session_file="/tmp/s1.jsonl", message_count=4)
        prompt_req = await self.sent()
        self.feed({"type": "response", "id": prompt_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Untrusted drifted answer"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        verify_req = await self.sent()
        self.feed({"type": "response", "id": verify_req["id"], "command": "get_state", "success": True,
                   "data": {"sessionId": "switched-id", "sessionFile": "/tmp/s2.jsonl", "messageCount": 1}})
        with self.assertRaisesRegex(ValueError, "会话 ID 在执行期间发生变化"):
            await asyncio.wait_for(task3, 2)
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed = parse_events(p, "pi")
        self.assertFalse(parsed["protocol_success"])
        self.assertIsNone(parsed["session_id"])
        self.assertEqual(parsed["answer"], "")

    async def test_images_encoding_log_redaction_and_capability_check(self):
        with tempfile.TemporaryDirectory() as directory:
            img_path = Path(directory) / "shot.png"
            img_path.write_bytes(PNG_A)
            images = [{"index": 1, "source": "body", "block_id": "b1", "path": str(img_path), "media_type": "image/png"}]

            # Model declares image input -> sends ImageContent and redacts echoed base64 in events.jsonl
            _, task = await self.start(images=images)
            await self._handshake(model={"id": "vision-model", "input": ["text", "image"]})
            prompt_req = await self.sent()
            expected_b64 = base64.b64encode(PNG_A).decode("ascii")
            self.assertEqual(prompt_req["images"], [{"type": "image", "data": expected_b64, "mimeType": "image/png"}])
            self.feed({"type": "response", "id": prompt_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
            self.feed({
                "type": "message_end",
                "message": {"role": "user", "content": [{"type": "image", "data": expected_b64, "mimeType": "image/png"}]},
            })
            self.feed({
                "type": "message_end",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Saw image"}], "stopReason": "stop"},
            })
            self.feed({"type": "agent_settled", "aborted": False})
            await self._finish_verify()
            await asyncio.wait_for(task, 2)
            self.assertNotIn(expected_b64, self.events.getvalue())
            self.assertIn("[base64 omitted]", self.events.getvalue())

            # Model without image capability -> raises ImageError before sending prompt
            self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
            self.events = io.StringIO()
            _, task2 = await self.start(images=images)
            req = await self.sent()
            self.feed({"type": "response", "id": req["id"], "command": "get_state", "success": True,
                       "data": {"sessionId": "pi-text", "sessionFile": "/tmp/pi-text.jsonl", "messageCount": 0,
                                "model": {"id": "text-only", "input": ["text"]}}})
            with self.assertRaisesRegex(ImageError, "未声明图片输入能力"):
                await asyncio.wait_for(task2, 2)

    async def test_rejected_steer_falls_back_to_followup_and_handled_primary_fails_cleanly(self):
        # 1) Rejected steer (success=False) resolves as followup without failing primary turn.
        live, task = await self.start()
        await self._handshake()
        prompt_req = await self.sent()
        self.feed({"type": "response", "id": prompt_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        await asyncio.sleep(0)
        receipts = []
        live.offer("busy steer", lambda _: None, receipts.append)
        steer_req = await self.sent()
        self.feed({"type": "response", "id": steer_req["id"], "command": "prompt", "success": False, "error": "Busy compacting"})
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Primary ok"}], "stopReason": "stop"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        await self._finish_verify()
        await asyncio.wait_for(task, 2)
        self.assertEqual(receipts, ["followup"])
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed = parse_events(p, "pi")
        self.assertTrue(parsed["protocol_success"])
        self.assertEqual(parsed["answer"], "Primary ok")

        # 2) Primary prompt returning disposition="handled" stops cleanly and fails protocol.
        self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
        self.events = io.StringIO()
        _, task2 = await self.start()
        await self._handshake()
        prompt_req2 = await self.sent()
        self.feed({"type": "response", "id": prompt_req2["id"], "command": "prompt", "success": True, "data": {"disposition": "handled"}})
        await asyncio.wait_for(task2, 2)
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed2 = parse_events(p, "pi")
        self.assertFalse(parsed2["protocol_success"])
        self.assertIn("disposition=handled", parsed2["protocol_error"])

    async def test_live_read_records_malformed_stdout_marker(self):
        _, task = await self.start()
        await self._handshake()
        prompt_req = await self.sent()
        self.process.stdout.feed_data(b"not valid json noise\n")
        self.feed({"type": "response", "id": prompt_req["id"], "command": "prompt", "success": True, "data": {"disposition": "started"}})
        self.feed({
            "type": "message_end",
            "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "HTTP 429 rate limit"},
        })
        self.feed({"type": "agent_settled", "aborted": False})
        await self._finish_verify()
        await asyncio.wait_for(task, 2)
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory) / "events.jsonl"
            p.write_text(self.events.getvalue())
            parsed = parse_events(p, "pi")
        self.assertEqual(parsed["malformed_events"], 1)
        self.assertFalse(parsed["replay_safe"])


class PiWorkerEndToEndTests(unittest.IsolatedAsyncioTestCase):
    def _write_mock_pi(self, path: Path, session_file: Path, *, hang_on_eof: bool = False):
        script = f"""#!/usr/bin/env python3
import json, pathlib, sys, time

args = sys.argv[1:]
assert "--mode" in args and args[args.index("--mode") + 1] == "rpc", args
assert "--append-system-prompt" in args, args
sys_prompt_path = pathlib.Path(args[args.index("--append-system-prompt") + 1])
sys_prompt_text = sys_prompt_path.read_text(encoding="utf-8")
assert "task_outcome" in sys_prompt_text, sys_prompt_text
session_file = pathlib.Path({str(session_file)!r})
is_resume = "--session" in args
if is_resume:
    assert pathlib.Path(args[args.index("--session") + 1]).resolve() == session_file.resolve(), args

msg_count = 2 if is_resume else 0
session_id = "pi-e2e-session-1"

for raw in sys.stdin:
    cmd = json.loads(raw)
    ctype = cmd.get("type")
    cid = cmd.get("id")
    if ctype == "get_state":
        print(json.dumps({{
            "type": "response", "id": cid, "command": "get_state", "success": True,
            "data": {{
                "sessionId": session_id,
                "sessionFile": str(session_file),
                "messageCount": msg_count,
                "model": {{"id": "mock-model", "input": ["text", "image"]}},
            }},
        }}), flush=True)
    elif ctype == "set_auto_retry":
        raise AssertionError("set_auto_retry must not be called because it mutates global pi settings.json")
    elif ctype == "prompt":
        session_file.parent.mkdir(parents=True, exist_ok=True)
        session_file.write_text(json.dumps({{"type": "session", "id": session_id}}) + "\\n", encoding="utf-8")
        msg_count += 2
        img_count = len(cmd.get("images") or [])
        print(json.dumps({{
            "type": "response", "id": cid, "command": "prompt", "success": True,
            "data": {{"disposition": "started"}},
        }}), flush=True)
        progress = json.dumps({{"type": "notion_progress", "percent": 50, "remaining_minutes": 2, "stage": "正在处理 pi 任务"}}, ensure_ascii=False)
        verdict = json.dumps({{"task_outcome": "ready_for_review", "tests": "ok", "limitations": ""}})
        body = f"{{progress}}\\nTURN={{'RESUME' if is_resume else 'INITIAL'}} IMAGES={{img_count}} SYS={{len(sys_prompt_text)}}\\n{{verdict}}"
        print(json.dumps({{
            "type": "message_end",
            "message": {{"role": "assistant", "content": [{{"type": "text", "text": body}}], "stopReason": "stop"}},
        }}), flush=True)
        print(json.dumps({{"type": "agent_settled", "aborted": False}}), flush=True)

if {hang_on_eof!r}:
    time.sleep(30)
"""
        path.write_text(script, encoding="utf-8")
        path.chmod(0o700)

    async def test_board_dispatch_images_resume_instructions_and_missing_session_file_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session_file = root / "sessions" / "pi-e2e-session-1.jsonl"
            mock_pi = root / "mock-pi"
            self._write_mock_pi(mock_pi, session_file)

            cfg_path = root / "config.toml"
            data = initial()
            data.update(machine_id="test-machine", state_dir=str(root / "state"), comments=False)
            data["agents"]["Codex"]["command"] = "/usr/bin/true"
            data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
            data["agents"]["pi"] = {"command": str(mock_pi), "enabled": True}
            data["projects"] = {"demo": {"path": str(root), "instructions": "Project rule A"}}
            save(data, cfg_path)
            config = load(cfg_path)
            store = Store(config.state_dir)
            self.addCleanup(store.db.close)

            card = page(agent="pi")
            notion = ImageNotion(card)
            notion.set_blocks("page-1", [
                image_block("img-pi-1", "https://s3.example/pi1", caption="pi图"),
            ])
            notion.downloads["https://s3.example/pi1"] = PNG_A
            worker = Worker(config, notion, store)

            # Turn 1: board dispatch with image
            await worker.scan()
            self.assertEqual(value(notion.p, "状态"), "待我验收")
            run1 = store.all()[0]
            self.assertEqual(run1["session_id"], "pi-e2e-session-1")
            self.assertEqual(run1["session_file"], str(session_file))
            self.assertIn("TURN=INITIAL IMAGES=1", readable_answer(run1["answer"]))

            # Turn 2: @pi comment follow-up keeps --append-system-prompt and resumes session_file
            notion.incoming_comments = [{
                "id": "c-pi-2",
                "discussion_id": "d-1",
                "created_time": "2099-01-01T00:00:00Z",
                "created_by": {"id": "user-1", "type": "person"},
                "rich_text": [{"plain_text": "@pi 继续完善"}],
            }]
            await worker.scan()
            self.assertEqual(value(notion.p, "状态"), "待我验收")
            run2 = [r for r in store.all() if r["id"] != run1["id"]][0]
            self.assertEqual(run2["resume_session_id"], "pi-e2e-session-1")
            self.assertEqual(run2["resume_session_file"], str(session_file))
            self.assertIn("TURN=RESUME IMAGES=1", readable_answer(run2["answer"]))
            self.assertIn("--append-system-prompt", run2["command"])
            self.assertIn("Project rule A", (Path(run2["run_dir"]) / "pi-system-prompt.txt").read_text())

            # Turn 3: Delete session_file on disk -> pre-launch guard blocks spawn & seals as session_resume_failed
            session_file.unlink()
            notion.incoming_comments.append({
                "id": "c-pi-3",
                "discussion_id": "d-1",
                "created_time": "2099-01-01T00:05:00Z",
                "created_by": {"id": "user-1", "type": "person"},
                "rich_text": [{"plain_text": "@pi 再次续聊"}],
            })
            await worker.scan()
            self.assertEqual(value(notion.p, "状态"), "需处理")
            run3 = [r for r in store.all() if r["id"] not in (run1["id"], run2["id"])][0]
            self.assertIsNone(run3.get("pid"))
            self.assertEqual(run3["failure"]["code"], "session_resume_failed")

    async def test_graceful_stdin_close_timeout_stops_hanging_pi_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session_file = root / "sessions" / "hang.jsonl"
            mock_pi = root / "mock-pi-hang"
            self._write_mock_pi(mock_pi, session_file, hang_on_eof=True)

            cfg_path = root / "config.toml"
            data = initial()
            data.update(machine_id="test-machine", state_dir=str(root / "state"), comments=False)
            data["agents"]["Codex"]["command"] = "/usr/bin/true"
            data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
            data["agents"]["pi"] = {"command": str(mock_pi), "enabled": True}
            save(data, cfg_path)
            config = load(cfg_path)
            store = Store(config.state_dir)
            self.addCleanup(store.db.close)

            run_dir = root / "run-hang"
            run_dir.mkdir()
            (run_dir / "protocol.txt").write_text('{"task_outcome":"ready_for_review","tests":"ok","limitations":""}')
            (run_dir / "prompt.txt").write_text("hello")
            run = {
                "id": "hang-1",
                "page_id": "page-1",
                "phase": "claimed",
                "agent": "pi",
                "agent_settings": config.agents["pi"],
                "workspace": str(root),
                "run_dir": str(run_dir),
                "snapshot": {},
            }
            pi_executor = get_executor("pi")
            with patch.object(pi_executor, "stdin_close_grace_seconds", 0.2):
                await execute(config, run, store)
            self.assertIn("未在流关闭后退出", run.get("error", ""))
            self.assertFalse(run["replay_safe"])

    async def test_mid_stream_process_crash_and_recovery_never_falsely_succeed_or_rerun(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock_crash = root / "mock-pi-crash"
            mock_crash.write_text("""#!/usr/bin/env python3
import json, sys

for raw in sys.stdin:
    cmd = json.loads(raw)
    ctype = cmd.get("type")
    cid = cmd.get("id")
    if ctype == "get_state":
        print(json.dumps({
            "type": "response", "id": cid, "command": "get_state", "success": True,
            "data": {"sessionId": "pi-crash-1", "sessionFile": "/tmp/pi-crash-1.jsonl", "messageCount": 0},
        }), flush=True)
    elif ctype == "set_auto_retry":
        raise AssertionError("set_auto_retry must not be called")
    elif ctype == "prompt":
        print(json.dumps({
            "type": "response", "id": cid, "command": "prompt", "success": True,
            "data": {"disposition": "started"},
        }), flush=True)
        print(json.dumps({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "partial text before crash"},
        }), flush=True)
        # Crash/exit with code 0 WITHOUT agent_settled!
        sys.exit(0)
""")
            mock_crash.chmod(0o700)

            cfg_path = root / "config.toml"
            data = initial()
            data.update(machine_id="test-machine", state_dir=str(root / "state"), comments=False)
            data["agents"]["Codex"]["command"] = "/usr/bin/true"
            data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
            data["agents"]["pi"] = {"command": str(mock_crash), "enabled": True}
            data["projects"] = {"demo": {"path": str(root)}}
            save(data, cfg_path)
            config = load(cfg_path)
            store = Store(config.state_dir)
            self.addCleanup(store.db.close)

            card = page(agent="pi")
            notion = FakeNotion(card)
            worker = Worker(config, notion, store)
            await worker.scan()

            self.assertEqual(value(notion.p, "状态"), "需处理")
            run = store.all()[0]
            self.assertFalse(run["protocol_success"])
            self.assertFalse(run["replay_safe"])
            self.assertEqual(run["failure"]["code"], "protocol_error")
            self.assertIn("partial text before crash", run["answer"])

            # Recovery on a crashed running pi run seals without re-launching.
            crashed_dir = root / "state" / "runs" / "crashed-pi"
            crashed_dir.mkdir(parents=True)
            (crashed_dir / "events.jsonl").write_text(
                json.dumps({"type": "notion_pi_session", "session_id": "pi-old", "session_file": "/tmp/pi-old.jsonl"}) + "\n"
                + json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "half done"}], "stopReason": "stop"}}) + "\n"
                + json.dumps({"type": "agent_end", "messages": []}) + "\n"
            )
            crashed_run = {
                "id": "crashed-pi",
                "page_id": "page-1",
                "phase": "running",
                "agent": "pi",
                "pid": 999999,
                "process_stamp": "stale-stamp",
                "workspace": str(root),
                "run_dir": str(crashed_dir),
                "started_at": "2026-12-22T00:00:00+00:00",
                "machine": "test-machine",
                "snapshot": {"title": "Test", "body": "Body", "project": "demo", "agent": "pi"},
                "project_settings": {"path": str(root)},
                "delivery_format": "page_timeline",
                "updates_issue_status": True,
            }
            store.put(crashed_run)
            with patch("notion_agent.worker.process_alive", return_value=False):
                worker.recover()
            recovered = store.get("crashed-pi")
            self.assertEqual(recovered["target_status"], "需处理")
            self.assertFalse(recovered["protocol_success"])
            self.assertEqual(recovered["session_file"], "/tmp/pi-old.jsonl")
