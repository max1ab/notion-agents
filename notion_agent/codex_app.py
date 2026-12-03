"""Drive Codex through `codex app-server` instead of `codex exec`.

`codex exec` persists threads with source=exec, which the Codex desktop app hides from
its conversation list. Threads created through the app-server protocol are listed, so a
task dispatched from Notion shows up as a real, openable conversation.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import project_sync


class AppServerError(RuntimeError):
    pass


class CodexAppTurn:
    """Live-steer handle for a running app-server turn."""

    def __init__(self, proc, events):
        self.proc = proc
        self.events = events
        self.session = None
        self.turn = None
        self.active = False
        self.inflight = {}
        self.serial = 0

    def offer(self, text, before_send, resolve):
        if not self.active or self.proc.stdin.is_closing():
            return "followup"
        self.serial += 1
        request = f"steer-{self.serial}"
        before_send(request)
        self.inflight[request] = resolve
        try:
            self.proc.stdin.write((json.dumps({
                "jsonrpc": "2.0", "id": request, "method": "turn/steer",
                "params": {"threadId": self.session, "expectedTurnId": self.turn,
                           "input": [{"type": "text", "text": text}]},
            }, ensure_ascii=False) + "\n").encode())
        except (OSError, ValueError):
            self.resolve(request, "uncertain")
            return "uncertain"
        return "sending"

    def handle(self, event):
        request = event.get("id")
        if request not in self.inflight:
            return False
        if "error" in event:
            self.resolve(request, "uncertain")
        else:
            result = event.get("result") or {}
            self.resolve(request, "steered" if result.get("turnId") == self.turn else "uncertain")
        return True

    def resolve(self, request, status):
        callback = self.inflight.pop(request, None)
        self.events.write(json.dumps({"notion_steer": status, "request_id": request},
                                     ensure_ascii=False) + "\n")
        self.events.flush()
        if callback:
            callback(status)

    def close(self):
        self.active = False
        for request in list(self.inflight):
            self.resolve(request, "uncertain")


def enabled(settings):
    return settings.get("transport", "app-server") == "app-server"


def command(settings, *, disable_memory=False):
    """Translate the exec-style agent settings into an `app-server` command line."""
    args = list(settings.get("args", []))
    overrides = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("-c", "--config") and index + 1 < len(args):
            overrides.extend(["-c", args[index + 1]])
            index += 2
        elif arg.startswith("--config="):
            overrides.extend(["-c", arg.split("=", 1)[1]])
            index += 1
        else:
            index += 1  # --sandbox is passed per thread; exec-only flags do not apply.
    if disable_memory:
        for feature in ("plugins", "hooks", "memories"):
            overrides.extend(["-c", f"features.{feature}=false"])
        for name in settings.get("memory_mcp_servers", []):
            overrides.extend(["-c", f"mcp_servers.{name}.enabled=false"])
    return [settings["command"], "app-server", "--listen", "stdio://", *overrides]


def sandbox(settings):
    args = settings.get("args", [])
    for index, arg in enumerate(args):
        if arg == "--sandbox" and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith("--sandbox="):
            return arg.split("=", 1)[1]
    return "workspace-write"


async def drive(proc, run, run_dir, prompt, instructions, events, register_turn=None):
    """Run one turn over JSON-RPC and return the same shape as runners.parse_events."""
    answer = ""
    session = None
    problems = []
    status = None
    next_id = 1
    turn = CodexAppTurn(proc, events)

    def send(message):
        proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())

    def record(event):
        events.write(json.dumps(event, ensure_ascii=False) + "\n")
        events.flush()

    async def read():
        line = await proc.stdout.readline()
        if not line:
            raise AppServerError("app-server 在回合结束前关闭了输出")
        event = json.loads(line)
        record(event)
        if "id" in event and "method" in event:
            # Approval and user-input requests cannot be answered headlessly; decline explicitly.
            send({"jsonrpc": "2.0", "id": event["id"],
                  "error": {"code": -32601, "message": "notion-agent runs headless; request declined"}})
        return event

    async def request(method, params):
        nonlocal next_id
        request_id = next_id
        next_id += 1
        send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            event = await read()
            if turn.handle(event):
                continue
            if event.get("id") == request_id and "method" not in event:
                if "error" in event:
                    raise AppServerError(f"{method} 失败：{json.dumps(event['error'], ensure_ascii=False)}")
                return event["result"]

    try:
        await request("initialize", {
            "clientInfo": {"name": "notion-agent", "title": "Notion Agents", "version": "0.1.0"},
            "capabilities": {"experimentalApi": True},
        })
        send({"jsonrpc": "2.0", "method": "initialized"})
        params = {"cwd": run["workspace"], "approvalPolicy": "never", "ephemeral": False,
                  "sandbox": sandbox(run["agent_settings"])}
        if instructions.strip():
            params["developerInstructions"] = instructions
        if run.get("resume_session_id"):
            params["threadId"] = run["resume_session_id"]
            session = (await request("thread/resume", params))["thread"]["id"]
        else:
            workspace_dir = Path(run["workspace"]) if run.get("workspace") else None
            if workspace_dir and workspace_dir.is_dir():
                proj_info = run.get("project_settings") or {}
                proj_name = (proj_info.get("name") or workspace_dir.name).strip()
                idem = f"notion-project:{proj_info.get('notion_page_id') or workspace_dir.as_posix().lower()}"
                try:
                    codex_proj_id, _ = await project_sync.ensure_codex_project_via_rpc(
                        request, proj_name, workspace_dir, idempotency_key=idem
                    )
                    params["projectId"] = codex_proj_id
                except AppServerError:
                    pass
            session = (await request("thread/start", params))["thread"]["id"]
        turn.session = session
        if register_turn:
            register_turn(turn)
        title = ((run.get("snapshot") or {}).get("title") or "").strip()
        if title:
            # Cosmetic: the sidebar otherwise shows the whole prompt as the thread title.
            try:
                await request("thread/name/set", {"threadId": session, "name": title[:100]})
            except AppServerError:
                pass
        turn = (await request("turn/start", {"threadId": session,
                                             "input": [{"type": "text", "text": prompt}]}))["turn"]
        turn_id = turn["id"]
        turn.turn = turn_id
        turn.active = True
        while True:
            event = await read()
            if turn.handle(event):
                continue
            method = event.get("method")
            if method == "item/completed":
                item = event["params"].get("item", {})
                if item.get("type") == "agentMessage":
                    answer = item.get("text", "")
            elif method == "error":
                problems.append(str(event["params"].get("error") or event["params"]))
            elif method == "turn/completed" and event["params"]["turn"].get("id") == turn_id:
                finished = event["params"]["turn"]
                status = finished.get("status")
                turn.active = False
                if finished.get("error"):
                    problems.append(str(finished["error"].get("message") or finished["error"]))
                break
    except (AppServerError, KeyError, ValueError) as error:
        problems.append(f"{type(error).__name__}: {error}")
    finally:
        turn.close()
    (run_dir / "last-message.txt").write_text(answer, encoding="utf-8")
    return {"session_id": session, "answer": answer,
            "protocol_success": status == "completed" and not problems and bool(session),
            "protocol_error": "；".join(problems), "permission_denied": False,
            "exit_code": 0 if status == "completed" and not problems else 1}
