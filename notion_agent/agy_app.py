"""Run Antigravity tasks inside the desktop app through its local agent API.

The `agy` CLI keeps conversations under ~/.gemini/antigravity-cli, which the Antigravity
app does not list. Conversations created through the running app's language server
(`language_server.exe agentapi`) execute inside the app and show up in its sidebar.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from . import project_sync


class AppServerError(RuntimeError):
    pass


APP_DIR = Path.home() / ".gemini" / "antigravity"
HUB_DIR = APP_DIR / "daemon"
SUMMARIES = APP_DIR / "conversation_summaries.db"
DEFAULT_AGENTAPI = APP_DIR / "bin" / "agentapi.bat"
IDLE = "CASCADE_RUN_STATUS_IDLE"


def process_exists(pid):
    if sys.platform != "win32":
        try:
            os.kill(int(pid), 0)
            return True
        except OSError:
            return False
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return ctypes.get_last_error() == 5
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == 259
    finally:
        kernel32.CloseHandle(handle)


def server():
    """The running app's language server: address + CSRF token from its hub file."""
    hubs = sorted(HUB_DIR.glob("hub_*.json"), key=lambda p: p.stat().st_mtime, reverse=True) if HUB_DIR.is_dir() else []
    for path in hubs:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("pid") and process_exists(data["pid"]) and data.get("httpPort") and data.get("csrfToken"):
            return {"address": f"http://127.0.0.1:{data['httpPort']}", "csrf": data["csrfToken"]}
    return None


def enabled(settings):
    return settings.get("transport", "agentapi") == "agentapi"


class AgyAppTurn:
    """Live-steer handle for a conversation owned by the Antigravity app."""

    def __init__(self, settings, session):
        self.settings = settings
        self.session = session
        self.active = True
        self.inflight = set()

    def offer(self, text, before_send, resolve):
        if not self.active:
            return "followup"
        request = str(uuid.uuid4())
        before_send(request)
        self.inflight.add(request)
        asyncio.get_running_loop().create_task(self._send(text, request, resolve))
        return "sending"

    async def _send(self, text, request, resolve):
        try:
            await asyncio.to_thread(call, self.settings, ["send-message", self.session, text])
            status = "continued"
        except Exception:
            status = "uncertain"
        self.inflight.discard(request)
        resolve(request, status)

    def close(self):
        self.active = False


def command(settings):
    """`agentapi.bat` is a one-line wrapper; call language_server.exe directly to avoid cmd quoting."""
    configured = settings.get("agentapi_command")
    if configured:
        return [configured]
    try:
        match = re.search(r'"([^"]+language_server\.exe)"', DEFAULT_AGENTAPI.read_text(encoding="utf-8"))
    except OSError:
        match = None
    return [match.group(1)] if match else ["cmd", "/c", str(DEFAULT_AGENTAPI)]


def call(settings, args, timeout=60):
    srv = server()
    if not srv:
        raise AppServerError("Antigravity App 未运行：找不到可用的 language server（请先打开 Antigravity）")
    env = os.environ.copy()
    env["ANTIGRAVITY_LS_ADDRESS"] = srv["address"]
    env["ANTIGRAVITY_CSRF_TOKEN"] = srv["csrf"]
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
    try:
        result = subprocess.run([*command(settings), "agentapi", *args], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout, env=env, **flags)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AppServerError(f"agentapi 调用失败：{error}") from None
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        raise AppServerError(f"agentapi 返回了非 JSON 响应：{(result.stderr or result.stdout)[:300]}") from None
    if "error" in payload:
        raise AppServerError(str(payload["error"]))
    return payload


def create_conversation(srv, *, title: str, prompt: str, project_id: str | None = None, timeout=60) -> str:
    """Create a conversation via Connect HTTP+JSON `ConversationService/CreateConversation`."""
    body = {
        "title": title[:100],
        "prompt": [{"text": prompt}],
    }
    if project_id:
        body["projectId"] = project_id
    req = urllib.request.Request(
        f"{srv['address']}/product.v1.ConversationService/CreateConversation",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": srv["csrf"],
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.load(resp)
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")[:300]
        err.close()
        raise AppServerError(f"CreateConversation HTTP {err.code}：{detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as err:
        raise AppServerError(f"CreateConversation 调用失败：{err}") from None
    conv_id = (payload.get("conversation") or {}).get("id")
    if not conv_id:
        raise AppServerError(f"CreateConversation 未返回会话 ID：{str(payload)[:200]}")
    return str(conv_id)


def summary(conversation_id):
    """Read-only snapshot of the app's conversation index."""
    db = sqlite3.connect(f"file:{SUMMARIES.as_posix()}?mode=ro", uri=True, timeout=10)
    try:
        row = db.execute("SELECT status, step_count, killed, not_fully_idle, last_modified_time "
                         "FROM conversation_summaries WHERE conversation_id=?", (conversation_id,)).fetchone()
        bodies = [(body, offsets) for body, offsets in db.execute(
            "SELECT agent_body, agent_step_byte_offsets FROM conversations_fts "
            "WHERE conversation_id=? ORDER BY chunk_index", (conversation_id,)) if body and body.strip()]
    finally:
        db.close()
    if not row:
        return {"status": None, "step_count": 0, "killed": 0, "agent_body": ""}
    if not bodies:
        return {"status": row[0], "step_count": int(row[1] or 0), "killed": int(row[2] or 0),
                "busy": int(row[3] or 0), "modified": row[4], "agent_body": ""}
    # A chunk concatenates every agent step; the last step's byte offset starts the final reply.
    body, offsets = bodies[-1]
    pairs = re.findall(r"\[(\d+),\s*(\d+)\]", str(offsets))
    if pairs:
        # Offsets count UTF-8 bytes, not characters.
        start = int(pairs[-1][1])
        raw = body.encode("utf-8")
        body = raw[start:].decode("utf-8", errors="replace") if 0 <= start <= len(raw) else body
    return {"status": row[0], "step_count": int(row[1] or 0), "killed": int(row[2] or 0),
            "busy": int(row[3] or 0), "modified": row[4], "agent_body": body.strip()}


async def drive(config, run, run_dir, prompt, instructions, events, remember, register_turn=None):
    """Start or continue an app conversation and wait for the app to finish the turn."""
    settings = run["agent_settings"]
    title = ((run.get("snapshot") or {}).get("title") or "").strip()
    srv = server()
    if not srv:
        raise AppServerError("Antigravity App 未运行：请先打开 Antigravity 再派发 agy 任务")
    full_prompt = instructions + "\n\n--- 本次任务与评论 ---\n" + prompt if instructions.strip() else prompt
    resume = run.get("resume_session_id")
    baseline = (await asyncio.to_thread(summary, resume))["step_count"] if resume else 0
    if resume:
        payload = await asyncio.to_thread(call, settings, ["send-message", resume, full_prompt])
        response = payload.get("response", {})
        created = response.get("sendMessage") or {}
        session = created.get("conversationId") or created.get("recipientId") or resume
    else:
        project_id = None
        workspace_dir = Path(run["workspace"]) if run.get("workspace") else None
        if workspace_dir and workspace_dir.is_dir():
            proj_name = ((run.get("project_settings") or {}).get("name") or workspace_dir.name).strip()
            project_id, _ = await asyncio.to_thread(project_sync.ensure_agy_project, proj_name, workspace_dir)
        session = await asyncio.to_thread(
            create_conversation, srv, title=title, prompt=full_prompt, project_id=project_id
        )
    if not session:
        raise AppServerError("agentapi 未返回会话 ID")
    remember(session)
    if register_turn:
        register_turn(AgyAppTurn(settings, session))
    problems = []
    answer = ""
    state = None
    deadline = time.monotonic() + config.timeout_seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(3)
        state = await asyncio.to_thread(summary, session)
        events.write(json.dumps({"event": "app_summary", **state}, ensure_ascii=False) + "\n")
        events.flush()
        if state["killed"] or (state["status"] and "ERROR" in state["status"]):
            problems.append(f"Antigravity 会话异常：{state['status']}")
            break
        if state["status"] == IDLE and not state["busy"] and state["step_count"] >= baseline + 2 and state["agent_body"]:
            answer = state["agent_body"]
            break
    if not answer and not problems:
        problems.append("等待 Antigravity App 完成回合超时或未收到回复")
    (run_dir / "last-message.txt").write_text(answer, encoding="utf-8")
    return {"session_id": session, "answer": answer, "protocol_success": bool(answer) and not problems,
            "protocol_error": "；".join(problems), "permission_denied": False,
            "exit_code": 0 if answer and not problems else 1}
