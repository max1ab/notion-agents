import asyncio
import base64
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from datetime import datetime, timezone
from notion_agent.images import ImageError
from notion_agent.live import LiveTurn
from notion_agent.progress import PROGRESS_FILENAME, ProgressTracker, write_progress
from notion_agent.runners import parse_events
from notion_agent.worker import readable_answer, outcome


class Pipe:
    def __init__(self):
        self.messages = asyncio.Queue()

    def write(self, data):
        self.messages.put_nowait(json.loads(data))

    def is_closing(self):
        return False


class LiveTests(unittest.IsolatedAsyncioTestCase):
    def test_progress_tracker_reads_progress_json_and_counts_down(self):
        tracker = ProgressTracker("run-agy-1", attempt=0)
        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory)
            path = run_dir / PROGRESS_FILENAME
            self.assertIsNone(tracker.summary(path, 120))
            t0 = datetime(2026, 12, 23, 1, 0, 0, tzinfo=timezone.utc)
            write_progress(
                75,
                3,
                "正在复核",
                env={"NOTION_AGENT_RUN_DIR": str(run_dir), "NOTION_AGENT_RUN_ID": "run-agy-1", "NOTION_AGENT_ATTEMPT": "0"},
                reported_at=t0,
            )
            self.assertEqual(tracker.summary(path, t0.timestamp() + 10), "███████░░░ 75% · 正在复核 · 约剩 3 分钟")
            self.assertEqual(tracker.summary(path, t0.timestamp() + 75), "███████░░░ 75% · 正在复核 · 约剩 2 分钟")

    def test_progress_tracker_ignores_mismatched_run_or_attempt(self):
        tracker = ProgressTracker("run-claude-1", attempt=1)
        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory)
            path = run_dir / PROGRESS_FILENAME
            t0 = datetime(2026, 12, 23, 1, 0, 0, tzinfo=timezone.utc)
            write_progress(
                60,
                5,
                "错误运行",
                env={"NOTION_AGENT_RUN_DIR": str(run_dir), "NOTION_AGENT_RUN_ID": "other-run", "NOTION_AGENT_ATTEMPT": "1"},
                reported_at=t0,
            )
            self.assertIsNone(tracker.summary(path, t0.timestamp() + 5))
            write_progress(
                60,
                5,
                "旧重试进度",
                env={"NOTION_AGENT_RUN_DIR": str(run_dir), "NOTION_AGENT_RUN_ID": "run-claude-1", "NOTION_AGENT_ATTEMPT": "0"},
                reported_at=t0,
            )
            self.assertIsNone(tracker.summary(path, t0.timestamp() + 5))
            write_progress(
                60,
                5,
                "正在比对",
                env={"NOTION_AGENT_RUN_DIR": str(run_dir), "NOTION_AGENT_RUN_ID": "run-claude-1", "NOTION_AGENT_ATTEMPT": "1"},
                reported_at=t0,
            )
            self.assertEqual(tracker.summary(path, t0.timestamp() + 10), "██████░░░░ 60% · 正在比对 · 约剩 5 分钟")

    async def asyncSetUp(self):
        self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
        self.events = io.StringIO()

    def feed(self, **message):
        self.process.stdout.feed_data(json.dumps(message).encode() + b"\n")

    async def sent(self):
        return await asyncio.wait_for(self.process.stdin.messages.get(), 2)

    async def start(self, agent, *, images=(), settings=None, policy=None):
        live = LiveTurn(agent, self.process, self.events, policy=policy)
        task = asyncio.create_task(live.run("initial prompt", "/project", None, settings or {}, images=images, policy=policy))
        self.addAsyncCleanup(self.finish, task)
        return live, task

    async def finish(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_codex_turn_end_before_steer_response(self):
        live, task = await self.start("Codex")
        self.feed(id=(await self.sent())["id"], result={})
        self.assertEqual((await self.sent())["method"], "initialized")
        self.feed(id=(await self.sent())["id"], result={"thread": {"id": "thread"}})
        self.feed(id=(await self.sent())["id"], result={"turn": {"id": "turn"}})
        await asyncio.sleep(0)
        receipts = []
        self.assertEqual(live.offer("correction", lambda request: receipts.append("sending"), receipts.append), "sending")
        request = await self.sent()
        self.assertEqual(request["method"], "turn/steer")
        self.assertEqual(request["params"]["threadId"], "thread")
        self.assertEqual(request["params"]["expectedTurnId"], "turn")
        self.feed(method="turn/completed", params={"threadId": "some-other-thread", "turn": {"id": "turn", "status": "completed"}})
        self.feed(method="turn/completed", params={"threadId": "thread", "turn": {"id": "turn", "status": "completed"}})
        await asyncio.sleep(0)
        self.assertEqual(live.offer("second", self.fail, self.fail), "followup")
        self.assertFalse(task.done())
        self.feed(id=request["id"], error={"code": -32600, "message": "no active turn to steer"})
        await asyncio.wait_for(task, 2)
        self.assertEqual(receipts, ["sending", "followup"])

    async def test_codex_resume_reports_active_writer(self):
        live = LiveTurn("Codex", self.process, self.events)
        resume = asyncio.create_task(live.request("thread/resume", threadId="thread"))
        self.addAsyncCleanup(self.finish, resume)
        request = await self.sent()
        self.feed(id=request["id"], error={"code": -32600, "message": "thread thread already has an active writer"})
        with self.assertRaisesRegex(ValueError, "原会话正在被其他进程占用"):
            await resume

    async def test_claude_replay_is_not_proof_of_same_turn(self):
        live, task = await self.start("Claude Code")
        initial = await self.sent()
        self.feed(type="system", subtype="init", session_id="claude-session")
        await asyncio.sleep(0)
        receipts = []
        live.offer("same turn", lambda request: None, receipts.append)
        applied = await self.sent()
        live.offer("late turn", lambda request: None, receipts.append)
        late = await self.sent()
        self.feed(type="user", isReplay=True, uuid=late["uuid"], session_id="claude-session")
        self.feed(type="result", subtype="success", session_id="claude-session", result="first answer",
                  user_message_uuids=[initial["uuid"], applied["uuid"]], permission_denials=[{"tool_name": "Bash"}])
        await asyncio.sleep(0)
        self.assertEqual(receipts, ["steered"])
        self.feed(type="result", subtype="success", session_id="claude-session", result="second answer",
                  user_message_uuids=[late["uuid"]], permission_denials=[])
        await asyncio.wait_for(task, 2)
        self.assertEqual(receipts, ["steered", "continued"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            path.write_text(self.events.getvalue())
            parsed = parse_events(path, "Claude Code")
        self.assertEqual(parsed["answer"], "second answer")
        self.assertTrue(parsed["permission_denied"])
        self.assertFalse(parsed["protocol_success"])

    async def test_claude_error_result_does_not_confirm_delivery(self):
        live, task = await self.start("Claude Code")
        initial = await self.sent()
        self.feed(type="system", subtype="init", session_id="claude-session")
        await asyncio.sleep(0)
        receipts = []
        live.offer("correction", lambda request: None, receipts.append)
        correction = await self.sent()
        self.feed(type="result", subtype="error_during_execution", is_error=True, session_id="claude-session",
                  user_message_uuids=[initial["uuid"], correction["uuid"]])
        await asyncio.wait_for(task, 1)
        self.assertEqual(receipts, ["uncertain"])

    async def test_claude_result_without_confirmation_finishes_within_grace(self):
        with patch("notion_agent.live.CLAUDE_RESULT_GRACE_SECONDS", .05):
            live, task = await self.start("Claude Code")
            initial = await self.sent()
            self.feed(type="system", subtype="init", session_id="claude-session")
            await asyncio.sleep(0)
            receipts = []
            live.offer("correction", lambda request: None, receipts.append)
            correction = await self.sent()
            self.feed(type="result", subtype="success", session_id="claude-session", user_message_uuid=initial["uuid"])
            self.feed(type="user", isReplay=True, uuid=correction["uuid"], session_id="claude-session")
            self.feed(type="result", subtype="success", session_id="other-session", user_message_uuid=correction["uuid"])
            self.feed(type="result", subtype="success", user_message_uuid=correction["uuid"])
            await asyncio.wait_for(task, 1)
        self.assertEqual(receipts, ["uncertain"])
        self.assertTrue(live.finished)

    async def test_agy_empty_prompt_response_hands_off_active_turn(self):
        live, task = await self.start("agy")
        self.feed(id=(await self.sent())["id"], result={"protocolVersion": 1})
        self.feed(id=(await self.sent())["id"], result={"sessionId": "agy-session"})
        initial = await self.sent()
        receipts = []
        live.offer("first correction", lambda request: None, receipts.append)
        first = await self.sent()
        self.assertEqual(first["method"], "session/prompt")
        self.assertEqual(first["params"]["sessionId"], "agy-session")
        self.feed(id=initial["id"], result={"stopReason": "end_turn"})
        await asyncio.sleep(0)
        live.offer("second correction", lambda request: None, receipts.append)
        second = await self.sent()
        self.feed(id=first["id"], result={"stopReason": "end_turn"})
        self.feed(method="session/update", params={"sessionId": "agy-session", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"text": "Corrected"}}})
        self.feed(id=second["id"], result={"stopReason": "end_turn", "usage": {"outputTokens": 10}})
        await asyncio.wait_for(task, 2)
        self.assertEqual(receipts, ["steered", "steered"])
        self.assertIn('"response": "Corrected"', self.events.getvalue())

    async def assert_agy_native_followup(self, failed):
        live, task = await self.start("agy")
        self.feed(id=(await self.sent())["id"], result={"protocolVersion": 1})
        self.feed(id=(await self.sent())["id"], result={"sessionId": "agy-session"})
        initial = await self.sent()
        receipts = []
        live.offer("first correction", lambda request: None, lambda status: receipts.append(("first", status)))
        first = await self.sent()
        self.feed(id=initial["id"], result={"stopReason": "end_turn"})
        await asyncio.sleep(0)
        live.offer("second correction", lambda request: None, lambda status: receipts.append(("second", status)))
        second = await self.sent()
        verdict = '\n{"task_outcome":"ready_for_review","tests":"passed","limitations":""}'
        self.feed(method="session/update", params={"sessionId": "agy-session", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"text": "First answer" + verdict}}})
        self.feed(id=first["id"], result={"stopReason": "end_turn", "usage": {"outputTokens": 10}})
        await asyncio.sleep(0)
        self.assertEqual(receipts, [("first", "steered")])
        for update in (None, {"sessionUpdate": "agent_message_chunk", "content": None},
                       {"sessionUpdate": "agent_message_chunk", "content": {"text": None}}):
            self.feed(method="session/update", params={"sessionId": "agy-session", "update": update})
        if failed:
            self.feed(id=second["id"], error={"message": "follow-up failed"})
        else:
            self.feed(method="session/update", params={"sessionId": "agy-session", "update": {
                "sessionUpdate": "agent_message_chunk", "content": {"text": "Second answer" + verdict}}})
            self.feed(id=second["id"], result={"stopReason": "end_turn", "usage": {"outputTokens": 11}})
        await asyncio.wait_for(task, 1)
        result = json.loads(self.events.getvalue().splitlines()[-1])["result"]
        self.assertEqual(receipts, [("first", "steered"), ("second", "uncertain" if failed else "continued")])
        self.assertEqual(readable_answer(result["response"]), "" if failed else "Second answer")
        with tempfile.TemporaryDirectory() as directory:
            events_path = Path(directory) / "events.jsonl"
            events_path.write_text(self.events.getvalue())
            parsed = parse_events(events_path, "agy")
        expected_reply = "后续补充尚待处理。" if failed else "Second answer"
        self.assertEqual(readable_answer(parsed["answer"]), f"First answer\n\n---\n\n{expected_reply}")
        self.assertEqual(parsed["final_answer"], result["response"])
        self.assertEqual(parsed["protocol_success"], not failed)
        self.assertEqual(outcome(parsed["final_answer"])["task_outcome"],
                         "needs_attention" if failed else "ready_for_review")

    async def test_agy_native_followup_separates_answer_and_receipts(self):
        await self.assert_agy_native_followup(failed=False)

    async def test_agy_failed_native_followup_preserves_first_steer_receipt(self):
        await self.assert_agy_native_followup(failed=True)

    async def test_codex_sends_local_image_items_in_order(self):
        with tempfile.TemporaryDirectory() as directory:
            img1 = Path(directory) / "a.png"
            img2 = Path(directory) / "b.jpg"
            img1.write_bytes(b"\x89PNG\r\n\x1a\n1234567890")
            img2.write_bytes(b"\xff\xd8\xff\xe01234567890")
            images = [
                {"index": 1, "source": "body", "block_id": "b1", "path": str(img1), "media_type": "image/png"},
                {"index": 2, "source": "parent", "block_id": "b2", "path": str(img2), "media_type": "image/jpeg"},
            ]
            _, task = await self.start("Codex", images=images)
            self.feed(id=(await self.sent())["id"], result={})
            self.assertEqual((await self.sent())["method"], "initialized")
            self.feed(id=(await self.sent())["id"], result={"thread": {"id": "thread-img"}})
            turn_start = await self.sent()
            self.assertEqual(turn_start["method"], "turn/start")
            self.assertEqual(
                turn_start["params"]["input"],
                [
                    {"type": "text", "text": "initial prompt"},
                    {"type": "localImage", "path": str(img1)},
                    {"type": "localImage", "path": str(img2)},
                ],
            )
            self.feed(id=turn_start["id"], result={"turn": {"id": "turn-1"}})
            self.feed(method="turn/completed", params={"threadId": "thread-img", "turn": {"id": "turn-1", "status": "completed"}})
            await asyncio.wait_for(task, 2)

    async def test_claude_sends_streaming_image_blocks_and_redacts_replay_log(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = b"\x89PNG\r\n\x1a\nclaude-image-bytes"
            img = Path(directory) / "shot.png"
            img.write_bytes(raw)
            images = [{"index": 1, "source": "body", "block_id": "b1", "path": str(img), "media_type": "image/png"}]
            _, task = await self.start("Claude Code", images=images)
            initial = await self.sent()
            expected_b64 = base64.b64encode(raw).decode("ascii")
            self.assertEqual(
                initial["message"]["content"],
                [
                    {"type": "text", "text": "initial prompt"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": expected_b64}},
                ],
            )
            self.feed(type="system", subtype="init", session_id="claude-img")
            self.feed(type="user", isReplay=True, uuid=initial["uuid"], session_id="claude-img",
                      message={"role": "user", "content": initial["message"]["content"]})
            self.feed(type="result", subtype="success", session_id="claude-img", result="CODE-42",
                      user_message_uuid=initial["uuid"])
            await asyncio.wait_for(task, 2)
            logged = self.events.getvalue()
            self.assertNotIn(expected_b64, logged)
            self.assertIn("[base64 omitted]", logged)

    async def test_agy_acp_sends_image_blocks_and_rejects_missing_capability(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = b"\x89PNG\r\n\x1a\nagy-image-bytes"
            img = Path(directory) / "shot.png"
            img.write_bytes(raw)
            images = [{"index": 1, "source": "body", "block_id": "b1", "path": str(img), "media_type": "image/png"}]

            # Capability declared -> sends ACP image block
            _, task = await self.start("agy", images=images)
            init_req = await self.sent()
            self.feed(id=init_req["id"], result={"protocolVersion": 1, "agentCapabilities": {"promptCapabilities": {"image": True}}})
            sess_req = await self.sent()
            self.feed(id=sess_req["id"], result={"sessionId": "agy-img"})
            prompt_req = await self.sent()
            self.assertEqual(prompt_req["method"], "session/prompt")
            self.assertEqual(
                prompt_req["params"]["prompt"],
                [
                    {"type": "text", "text": "initial prompt"},
                    {"type": "image", "data": base64.b64encode(raw).decode("ascii"), "mimeType": "image/png"},
                ],
            )
            self.feed(method="session/update", params={"sessionId": "agy-img", "update": {
                "sessionUpdate": "agent_message_chunk", "content": {"text": "CODE-99"}}})
            self.feed(id=prompt_req["id"], result={"stopReason": "end_turn"})
            await asyncio.wait_for(task, 2)

            # Capability missing -> raises ImageError before session/new
            self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
            self.events = io.StringIO()
            _, task2 = await self.start("agy", images=images)
            init_req2 = await self.sent()
            self.feed(id=init_req2["id"], result={"protocolVersion": 1, "agentCapabilities": {"promptCapabilities": {"image": False}}})
            with self.assertRaisesRegex(ImageError, "未声明图片输入能力"):
                await asyncio.wait_for(task2, 2)

    async def test_agy_acp_full_access_auto_approves_tools_but_declines_elicitation_and_unknown(self):
        _, task = await self.start("agy", settings={"permissions": {"profile": "full_access"}})
        init_req = await self.sent()
        self.feed(id=init_req["id"], result={"protocolVersion": 1})
        sess_req = await self.sent()
        self.feed(id=sess_req["id"], result={
            "sessionId": "agy-perm-open",
            "modes": {"availableModes": [{"id": "default"}, {"id": "auto"}]},
        })
        # full_access does not call session/set_mode(auto).
        prompt_req = await self.sent()
        self.assertEqual(prompt_req["method"], "session/prompt")

        # Tool permission request prefers allow_once over allow_always.
        self.feed(jsonrpc="2.0", id="perm-1", method="session/request_permission", params={
            "sessionId": "agy-perm-open",
            "options": [
                {"optionId": "opt-always", "name": "Always allow", "kind": "allow_always"},
                {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
            ],
        })
        resp1 = await self.sent()
        self.assertEqual(resp1, {
            "jsonrpc": "2.0",
            "id": "perm-1",
            "result": {"outcome": {"outcome": "selected", "optionId": "opt-once"}},
        })

        # Falls back to allow_always when allow_once is absent.
        self.feed(jsonrpc="2.0", id="perm-2", method="session/request_permission", params={
            "sessionId": "agy-perm-open",
            "options": [
                {"optionId": "opt-always", "name": "Always allow", "kind": "allow_always"},
                {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
            ],
        })
        resp2 = await self.sent()
        self.assertEqual(resp2, {
            "jsonrpc": "2.0",
            "id": "perm-2",
            "result": {"outcome": {"outcome": "selected", "optionId": "opt-always"}},
        })

        # Interactive elicitation stays declined even under full_access.
        self.feed(jsonrpc="2.0", id="elicit-1", method="elicitation/create", params={"message": "enter secret"})
        resp_elicit = await self.sent()
        self.assertEqual(resp_elicit, {"jsonrpc": "2.0", "id": "elicit-1", "result": {"action": "decline"}})

        # Unrecognized server requests return -32601 and log audit entry.
        self.feed(jsonrpc="2.0", id="unk-1", method="custom/unknownApproval", params={})
        resp_unk = await self.sent()
        self.assertEqual(resp_unk["error"]["code"], -32601)

        self.feed(method="session/update", params={"sessionId": "agy-perm-open", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"text": "All done"}}})
        self.feed(id=prompt_req["id"], result={"stopReason": "end_turn"})
        await asyncio.wait_for(task, 2)

        decisions = [
            json.loads(line)["notion_permission"]
            for line in self.events.getvalue().splitlines()
            if "notion_permission" in line
        ]
        self.assertEqual(
            [(d["category"], d["decision"]) for d in decisions],
            [
                ("tool_approval", "allow"),
                ("tool_approval", "allow"),
                ("elicitation", "decline"),
                ("unknown", "unsupported"),
            ],
        )
        with tempfile.TemporaryDirectory() as directory:
            events_path = Path(directory) / "events.jsonl"
            events_path.write_text(self.events.getvalue())
            parsed = parse_events(events_path, "agy")
        self.assertTrue(parsed["protocol_success"])
        self.assertFalse(parsed["permission_denied"])
        self.assertEqual(parsed["answer"], "All done")

    async def test_agy_acp_denies_by_default_and_fails_closed_without_allow_option(self):
        # 1) Default (omitted profile -> workspace_write) sets mode=auto and cancels permission requests.
        _, task = await self.start("agy", settings={})
        init_req = await self.sent()
        self.feed(id=init_req["id"], result={"protocolVersion": 1})
        sess_req = await self.sent()
        self.feed(id=sess_req["id"], result={
            "sessionId": "agy-perm-default",
            "modes": {"availableModes": [{"id": "default"}, {"id": "auto"}]},
        })
        mode_req = await self.sent()
        self.assertEqual(mode_req["method"], "session/set_mode")
        self.assertEqual(mode_req["params"], {"sessionId": "agy-perm-default", "modeId": "auto"})
        self.feed(id=mode_req["id"], result={})
        prompt_req = await self.sent()
        self.assertEqual(prompt_req["method"], "session/prompt")

        self.feed(jsonrpc="2.0", id="perm-strict", method="session/request_permission", params={
            "sessionId": "agy-perm-default",
            "options": [
                {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
            ],
        })
        resp = await self.sent()
        self.assertEqual(resp, {
            "jsonrpc": "2.0",
            "id": "perm-strict",
            "result": {"outcome": {"outcome": "cancelled"}},
        })
        self.feed(method="session/update", params={"sessionId": "agy-perm-default", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"text": "Denied"}}})
        self.feed(id=prompt_req["id"], result={"stopReason": "end_turn"})
        await asyncio.wait_for(task, 2)

        with tempfile.TemporaryDirectory() as directory:
            events_path = Path(directory) / "events.jsonl"
            events_path.write_text(self.events.getvalue())
            parsed = parse_events(events_path, "agy")
        self.assertFalse(parsed["protocol_success"])
        self.assertTrue(parsed["permission_denied"])

        # 2) full_access + auto_approve fails closed when request offers no allow option.
        self.process = SimpleNamespace(stdin=Pipe(), stdout=asyncio.StreamReader(), returncode=None)
        self.events = io.StringIO()
        _, task2 = await self.start("agy", settings={"permissions": {"profile": "full_access"}})
        init_req2 = await self.sent()
        self.feed(id=init_req2["id"], result={"protocolVersion": 1})
        sess_req2 = await self.sent()
        self.feed(id=sess_req2["id"], result={"sessionId": "agy-no-allow"})
        prompt_req2 = await self.sent()
        self.feed(jsonrpc="2.0", id="perm-none", method="session/request_permission", params={
            "sessionId": "agy-no-allow",
            "options": [{"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"}],
        })
        resp2 = await self.sent()
        self.assertEqual(resp2, {
            "jsonrpc": "2.0",
            "id": "perm-none",
            "result": {"outcome": {"outcome": "cancelled"}},
        })
        self.feed(method="session/update", params={"sessionId": "agy-no-allow", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"text": "Blocked"}}})
        self.feed(id=prompt_req2["id"], result={"stopReason": "end_turn"})
        await asyncio.wait_for(task2, 2)

        with tempfile.TemporaryDirectory() as directory:
            events_path = Path(directory) / "events.jsonl"
            events_path.write_text(self.events.getvalue())
            parsed2 = parse_events(events_path, "agy")
        self.assertFalse(parsed2["protocol_success"])
        self.assertTrue(parsed2["permission_denied"])

    async def test_codex_server_requests_decline_all_unattended_approvals_and_log_categories(self):
        _, task = await self.start("Codex", settings={"permissions": {"profile": "full_access"}})
        self.feed(id=(await self.sent())["id"], result={})
        self.assertEqual((await self.sent())["method"], "initialized")
        thread_req = await self.sent()
        self.assertEqual(thread_req["params"]["approvalPolicy"], "never")
        self.feed(id=thread_req["id"], result={"thread": {"id": "t-1"}})
        turn_req = await self.sent()
        self.feed(id=turn_req["id"], result={"turn": {"id": "turn-1"}})

        # Codex unattended runs use approvalPolicy="never" and decline any stray server requests.
        self.feed(id="cmd-1", method="item/commandExecution/requestApproval", params={})
        self.assertEqual(await self.sent(), {"id": "cmd-1", "result": {"decision": "decline"}})
        self.feed(id="file-1", method="item/fileChange/requestApproval", params={})
        self.assertEqual(await self.sent(), {"id": "file-1", "result": {"decision": "decline"}})
        self.feed(id="dyn-1", method="item/permissions/requestApproval", params={"permissions": {"network": {"enabled": True}}})
        self.assertEqual(await self.sent(), {"id": "dyn-1", "result": {"permissions": {}, "scope": "turn"}})
        self.feed(id="ask-1", method="item/tool/requestUserInput", params={})
        self.assertEqual(await self.sent(), {"id": "ask-1", "result": {"answers": {}}})
        self.feed(id="elicit-1", method="mcpServer/elicitation/request", params={})
        self.assertEqual(await self.sent(), {"id": "elicit-1", "result": {"action": "decline"}})

        self.feed(method="item/completed", params={
            "threadId": "t-1", "turnId": "turn-1", "item": {"type": "agentMessage", "text": "Done"},
        })
        self.feed(method="turn/completed", params={"threadId": "t-1", "turn": {"id": "turn-1", "status": "completed"}})
        await asyncio.wait_for(task, 2)

        decisions = [
            json.loads(line)["notion_permission"]
            for line in self.events.getvalue().splitlines()
            if "notion_permission" in line
        ]
        self.assertEqual(
            [(d["category"], d["decision"]) for d in decisions],
            [
                ("tool_approval", "deny"),
                ("tool_approval", "deny"),
                ("dynamic_permissions", "decline"),
                ("user_input", "decline"),
                ("elicitation", "decline"),
            ],
        )
        with tempfile.TemporaryDirectory() as directory:
            events_path = Path(directory) / "events.jsonl"
            events_path.write_text(self.events.getvalue())
            parsed = parse_events(events_path, "Codex")
        self.assertTrue(parsed["protocol_success"])
        self.assertEqual(parsed["answer"], "Done")
