from __future__ import annotations

import json

from .executors import (
    acp_prompt,
    claude_content,
    codex_input,
    get_executor,
    text_content,
)
from .permissions import resolve_permission_policy


CLAUDE_RESULT_GRACE_SECONDS = 30


class LiveTurn:
    def __init__(self, agent, process, events, *, policy=None):
        self.executor = get_executor(agent)
        self.agent = agent
        self.process = process
        self.events = events
        self.session = None
        self.session_file = None
        self.turn = None
        self.active = False
        self.finished = False
        self.serial = 0
        self.inflight = {}
        self.handed_off = []
        self.initial = None
        self.answer = []
        self.denied = False
        self.primary_done = False
        self.policy = policy or resolve_permission_policy(agent, {})

    def claude_result_grace_seconds(self):
        return CLAUDE_RESULT_GRACE_SECONDS

    def log(self, message):
        self.events.write(json.dumps(self.executor.sanitize_log_message(message), ensure_ascii=False) + "\n")
        self.events.flush()

    def send(self, message):
        self.process.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")

    def identity(self):
        self.serial += 1
        return self.serial

    def rpc(self, method, params=None, request=None):
        message = {"method": method}
        if params is not None:
            message["params"] = params
        if request is not None:
            message["id"] = request
        if self.executor.uses_jsonrpc_2:
            message["jsonrpc"] = "2.0"
        self.send(message)

    async def read(self):
        while line := await self.process.stdout.readline():
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self.log({"notion_malformed_stdout": True})
                continue
            if isinstance(message, dict):
                self.log(message)
                return message
            self.log({"notion_malformed_stdout": True})
        raise EOFError("Agent 流在确认轮次结束前关闭")

    async def request(self, method, **params):
        request = self.identity()
        self.rpc(method, params, request)
        while True:
            message = await self.read()
            if "method" in message:
                self.server_request(message)
            elif message.get("id") == request:
                if "error" in message:
                    detail = message["error"].get("message", "请求失败")
                    if method == "thread/resume" and "already has an active writer" in detail:
                        raise ValueError("Codex 原会话正在被其他进程占用。关闭占用该会话的窗口后，再发一条 @codex 评论。")
                    raise ValueError(f"{method}: {detail}")
                return message["result"]

    def _log_permission_decision(self, method, *, category, decision, reason, option_id=None):
        entry = {
            "rpc_method": method,
            "category": category,
            "decision": decision,
            "reason": reason,
        }
        if option_id:
            entry["option_id"] = option_id
        self.log({"notion_permission": entry})

    def server_request(self, message):
        self.executor.handle_server_request(self, message)

    def user(self, text, message_id):
        self.send({"type": "user", "uuid": message_id, "session_id": self.session or "",
                   "message": {"role": "user", "content": text}, "parent_tool_use_id": None,
                   "origin": {"kind": "human"}, "client_composed": True})

    def offer(self, text, before_send, resolve):
        return self.executor.offer_steer(self, text, before_send, resolve)

    def resolve(self, request, status):
        callback = self.inflight.pop(request)
        self.log({"notion_steer": status, "request_id": request})
        callback(status)

    def close(self):
        self.finished = True
        for request in list(self.inflight):
            self.resolve(request, "uncertain")
        self.resolve_handoffs("uncertain")

    def resolve_handoffs(self, status):
        for request, callback in self.handed_off:
            self.log({"notion_steer": status, "request_id": request})
            callback(status)
        self.handed_off.clear()

    async def run(self, prompt, cwd, resume, settings, *, images=(), policy=None, session_file=None):
        self.policy = policy or resolve_permission_policy(self.agent, settings)
        try:
            await self.executor.run_live(
                self,
                prompt,
                cwd,
                resume,
                settings,
                images=images,
                session_file=session_file,
            )
        finally:
            self.close()
