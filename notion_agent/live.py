from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import re
import uuid

from .images import ImageError, image_label
from .permissions import (
    agy_should_set_auto_mode,
    codex_approval_policy,
    resolve_permission_policy,
)


CLAUDE_RESULT_GRACE_SECONDS = 30


def text_content(text):
    return [{"type": "text", "text": text}]


def _read_image_bytes(image):
    path = Path(image["path"])
    if not path.is_file():
        raise ImageError(f"{image_label(image)}缓存文件缺失：{path}")
    return path.read_bytes()


def codex_input(text, images=()):
    items = [{"type": "text", "text": text}]
    for image in images:
        path = Path(image["path"])
        if not path.is_file():
            raise ImageError(f"{image_label(image)}缓存文件缺失：{path}")
        items.append({"type": "localImage", "path": str(path)})
    return items


def claude_content(text, images=()):
    if not images:
        return text
    blocks = [{"type": "text", "text": text}]
    for image in images:
        encoded = base64.b64encode(_read_image_bytes(image)).decode("ascii")
        blocks.append({
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": image["media_type"],
                "data": encoded,
            },
        })
    return blocks


def acp_prompt(text, images=()):
    blocks = [{"type": "text", "text": text}]
    for image in images:
        encoded = base64.b64encode(_read_image_bytes(image)).decode("ascii")
        blocks.append({
            "type": "image",
            "data": encoded,
            "mimeType": image["media_type"],
        })
    return blocks


def _sanitize_for_log(message):
    if message.get("type") != "user":
        return message
    inner = message.get("message")
    if not isinstance(inner, dict) or not isinstance(inner.get("content"), list):
        return message
    changed = False
    clean_blocks = []
    for block in inner["content"]:
        if (isinstance(block, dict) and block.get("type") == "image"
                and isinstance(block.get("source"), dict) and "data" in block["source"]):
            clean_blocks.append({**block, "source": {**block["source"], "data": "[base64 omitted]"}})
            changed = True
        else:
            clean_blocks.append(block)
    if not changed:
        return message
    return {**message, "message": {**inner, "content": clean_blocks}}


def _select_acp_allow_option(params):
    options = (params or {}).get("options")
    if not isinstance(options, list):
        return None
    for preferred in ("allow_once", "allow_always"):
        for option in options:
            if (isinstance(option, dict) and option.get("kind") == preferred
                    and isinstance(option.get("optionId"), str) and option["optionId"]):
                return option["optionId"]
    return None


class LiveTurn:
    def __init__(self, agent, process, events, *, policy=None):
        self.agent = agent
        self.process = process
        self.events = events
        self.session = None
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

    def log(self, message):
        self.events.write(json.dumps(_sanitize_for_log(message), ensure_ascii=False) + "\n")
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
        if self.agent == "agy":
            message["jsonrpc"] = "2.0"
        self.send(message)

    async def read(self):
        while line := await self.process.stdout.readline():
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict):
                self.log(message)
                return message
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
        if "id" not in message:
            return
        method = message["method"]
        response = {"id": message["id"]}
        tool_approval = self.policy.get("tool_approval", "deny")
        if self.agent == "agy":
            response["jsonrpc"] = "2.0"
            if method == "session/request_permission":
                if tool_approval == "auto_approve":
                    option_id = _select_acp_allow_option(message.get("params"))
                    if option_id:
                        response["result"] = {"outcome": {"outcome": "selected", "optionId": option_id}}
                        self._log_permission_decision(
                            method,
                            category="tool_approval",
                            decision="allow",
                            reason="policy tool_approval=auto_approve",
                            option_id=option_id,
                        )
                    else:
                        self.denied = True
                        self._log_permission_decision(
                            method,
                            category="tool_approval",
                            decision="deny",
                            reason="no allow option offered in permission request",
                        )
                        self.log({"event": "step_update", "step_update": {"step_type": "tool", "state": "ERROR",
                                  "error": {"type": "PERMISSION_DENIED"}}})
                        response["result"] = {"outcome": {"outcome": "cancelled"}}
                else:
                    self.denied = True
                    self._log_permission_decision(
                        method,
                        category="tool_approval",
                        decision="deny",
                        reason=f"policy tool_approval={tool_approval}",
                    )
                    self.log({"event": "step_update", "step_update": {"step_type": "tool", "state": "ERROR",
                              "error": {"type": "PERMISSION_DENIED"}}})
                    response["result"] = {"outcome": {"outcome": "cancelled"}}
            elif method == "elicitation/create":
                response["result"] = {"action": "decline"}
                self._log_permission_decision(
                    method,
                    category="elicitation",
                    decision="decline",
                    reason="unattended worker declines interactive elicitation",
                )
        elif method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            response["result"] = {"decision": "decline"}
            self._log_permission_decision(
                method,
                category="tool_approval",
                decision="deny",
                reason=f"Codex unattended policy tool_approval={tool_approval}",
            )
        elif method == "item/permissions/requestApproval":
            response["result"] = {"permissions": {}, "scope": "turn"}
            self._log_permission_decision(
                method,
                category="dynamic_permissions",
                decision="decline",
                reason="unattended worker declines dynamic permission profile requests",
            )
        elif method == "item/tool/requestUserInput":
            response["result"] = {"answers": {}}
            self._log_permission_decision(
                method,
                category="user_input",
                decision="decline",
                reason="unattended worker cannot answer interactive user input",
            )
        elif method == "mcpServer/elicitation/request":
            response["result"] = {"action": "decline"}
            self._log_permission_decision(
                method,
                category="elicitation",
                decision="decline",
                reason="unattended worker declines interactive elicitation",
            )
        if "result" not in response:
            response["error"] = {"code": -32601, "message": "Not supported by the unattended worker"}
            self._log_permission_decision(
                method,
                category="unknown",
                decision="unsupported",
                reason="unrecognized server request method",
            )
        self.send(response)

    def user(self, text, message_id):
        self.send({"type": "user", "uuid": message_id, "session_id": self.session or "",
                   "message": {"role": "user", "content": text}, "parent_tool_use_id": None,
                   "origin": {"kind": "human"}, "client_composed": True})

    def offer(self, text, before_send, resolve):
        if self.finished or self.primary_done or self.process.returncode is not None:
            return "followup"
        if not self.active or (self.inflight and self.agent != "Claude Code"):
            return "pending"
        if self.process.stdin.is_closing():
            return "followup"
        request = str(uuid.uuid4()) if self.agent == "Claude Code" else self.identity()
        before_send(request)
        self.inflight[request] = resolve
        try:
            if self.agent == "Codex":
                self.rpc("turn/steer", {"threadId": self.session, "expectedTurnId": self.turn,
                                        "input": text_content(text)}, request)
            elif self.agent == "agy":
                self.rpc("session/prompt", {"sessionId": self.session, "prompt": text_content(text)}, request)
            else:
                self.user(text, request)
        except (OSError, RuntimeError):
            self.resolve(request, "uncertain")
        return "sending"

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

    async def run(self, prompt, cwd, resume, settings, *, images=(), policy=None):
        self.policy = policy or resolve_permission_policy(self.agent, settings)
        try:
            if self.agent == "Codex":
                await self.codex(prompt, cwd, resume, images=images)
            elif self.agent == "Claude Code":
                await self.claude(prompt, resume, images=images)
            else:
                await self.agy(prompt, cwd, resume, settings, images=images)
        finally:
            self.close()

    async def codex(self, prompt, cwd, resume, *, images=()):
        await self.request("initialize", clientInfo={"name": "notion_agent_server", "version": "1"})
        self.rpc("initialized")
        params = {"cwd": cwd, "approvalPolicy": codex_approval_policy(self.policy)}
        if resume:
            params.update(threadId=resume, excludeTurns=True)
        else:
            params["threadSource"] = "exec"
        thread = (await self.request("thread/resume" if resume else "thread/start", **params))["thread"]["id"]
        if resume and thread != resume:
            raise ValueError("Codex 未确认恢复指定会话")
        self.session = thread
        self.log({"type": "thread.started", "thread_id": thread})
        start = self.identity()
        self.rpc("turn/start", {"threadId": thread, "input": codex_input(prompt, images)}, start)
        while not self.primary_done or self.inflight:
            message = await self.read()
            method, params = message.get("method"), message.get("params", {})
            request = message.get("id")
            if method:
                if "id" in message:
                    self.server_request(message)
                elif params.get("threadId") == thread:
                    if method == "turn/started" and not self.turn:
                        self.turn = params["turn"]["id"]
                        self.active = True
                    if method == "item/completed" and params.get("turnId") == self.turn:
                        item = params["item"]
                        if item["type"] == "agentMessage":
                            self.log({"type": "item.completed", "item": {"type": "agent_message", "text": item["text"]}})
                    elif method == "turn/completed" and params["turn"]["id"] == self.turn:
                        turn = params["turn"]
                        self.primary_done = True
                        self.log({"type": "turn.completed"} if turn["status"] == "completed" else
                                 {"type": "turn.failed", "error": turn.get("error") or turn["status"]})
            elif request == start:
                if error := message.get("error"):
                    raise ValueError(f"turn/start: {error.get('message', '请求失败')}")
                turn = message["result"]["turn"]["id"]
                if self.turn and self.turn != turn:
                    raise ValueError("Codex 轮次 ID 不一致")
                self.turn = turn
                self.active = True
            elif request in self.inflight:
                error = message.get("error")
                if error:
                    detail = str(error.get("message", ""))
                    ended = error.get("code") in (-32600, -32602) and re.search(
                        r"no active turn|expected (?:active )?turn|turn id mismatch", detail, re.I)
                    if ended:
                        self.active = False
                    self.resolve(request, "followup" if ended else "uncertain")
                else:
                    self.resolve(request, "steered" if message.get("result", {}).get("turnId") == self.turn else "uncertain")

    async def claude(self, prompt, resume, *, images=()):
        self.initial = str(uuid.uuid4())
        self.user(claude_content(prompt, images), self.initial)
        result_deadline = None
        while not self.primary_done or self.inflight:
            try:
                async with asyncio.timeout_at(result_deadline):
                    message = await self.read()
            except (TimeoutError, EOFError):
                if not self.primary_done:
                    raise
                break
            if message.get("type") == "system" and message.get("subtype") == "init":
                self.session = message.get("session_id")
                if resume and self.session != resume:
                    raise ValueError("Claude Code 未确认恢复指定会话")
                self.active = bool(self.session)
            if message.get("type") != "result":
                continue
            failed = message.get("is_error") or message.get("subtype") not in (None, "success")
            session = message.get("session_id")
            if session != self.session and not (failed and session is None):
                continue
            if failed:
                self.primary_done = True
                break
            answered = message.get("user_message_uuids") or [message.get("user_message_uuid")]
            first = not self.primary_done
            if first:
                result_deadline = asyncio.get_running_loop().time() + CLAUDE_RESULT_GRACE_SECONDS
            self.primary_done = True
            for request in list(self.inflight):
                if request in answered:
                    self.resolve(request, "steered" if first and self.initial in answered else
                                 "continued" if not first else "uncertain")

    async def agy(self, prompt, cwd, resume, settings, *, images=()):
        init = await self.request("initialize", protocolVersion=1, clientCapabilities={},
                                  clientInfo={"name": "notion-agent-server", "version": "1"})
        if images:
            caps = ((init or {}).get("agentCapabilities") or {}).get("promptCapabilities") or {}
            if caps.get("image") is not True:
                raise ImageError("agy ACP 未声明图片输入能力")
        params = {"cwd": cwd, "mcpServers": []}
        if resume:
            params["sessionId"] = resume
        info = await self.request("session/resume" if resume else "session/new", **params)
        self.session = info.get("sessionId", resume)
        if not self.session or (resume and self.session != resume):
            raise ValueError("agy 未确认指定会话")
        self.log({"event": "init", "conversation_id": self.session})
        if agy_should_set_auto_mode(self.policy) and any(
            mode["id"] == "auto" for mode in (info.get("modes") or {}).get("availableModes", [])
        ):
            await self.request("session/set_mode", sessionId=self.session, modeId="auto")
        if model := settings.get("acp_model"):
            await self.request("session/set_model", sessionId=self.session, modelId=model)
        self.initial = self.identity()
        self.rpc("session/prompt", {"sessionId": self.session, "prompt": acp_prompt(prompt, images)}, self.initial)
        self.active = True
        native_followup = False
        while True:
            message = await self.read()
            request, method = message.get("id"), message.get("method")
            if method:
                self.server_request(message)
                update = message.get("params") or {}
                if method == "session/update" and update.get("sessionId") == self.session:
                    update = update.get("update") or {}
                    if update.get("sessionUpdate") == "agent_message_chunk":
                        self.answer.append((update.get("content") or {}).get("text") or "")
            elif request == self.initial or request in self.inflight:
                result = message.get("result") or {}
                error = message.get("error")
                if request != self.initial:
                    self.resolve(request, "uncertain")
                    continue
                if self.inflight:
                    next_request, callback = self.inflight.popitem()
                    if error or result != {"stopReason": "end_turn"}:
                        previous_answer = "".join(self.answer).strip()
                        completed = not error and result.get("stopReason") == "end_turn" and bool(previous_answer)
                        if completed:
                            self.log({"event": "previous_turn_answer", "response": previous_answer})
                        self.resolve_handoffs("steered" if completed else "uncertain")
                        self.answer.clear()
                        native_followup = True
                        self.primary_done = True
                    self.handed_off.append((next_request, callback))
                    self.initial = next_request
                    continue
                self.primary_done = True
                break
        answer = "".join(self.answer)
        success = result.get("stopReason") == "end_turn" and not error and bool(answer.strip())
        self.resolve_handoffs(("continued" if native_followup else "steered") if success else "uncertain")
        result_payload = {
            "conversation_id": self.session,
            "response": answer,
            "status": "SUCCESS" if success else "FAILED",
            "denied_actions": self.denied,
            "error": (error or {}).get("message") or (None if success else "ACP 未返回有效的最终回答"),
        }
        if isinstance(error, dict):
            result_payload["error_detail"] = error
        self.log({"event": "result", "result": result_payload})
