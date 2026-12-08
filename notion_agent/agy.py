from __future__ import annotations

import json
import subprocess


def cli_settings_json(settings):
    cli_settings = {
        "enableTerminalSandbox": True,
        "allowNonWorkspaceAccess": False,
        # agy falls back to default mode for accounts that cannot use auto.
        "toolPermission": "proceed-in-sandbox",
    }
    if "permissions" in settings:
        cli_settings["permissions"] = settings["permissions"]
    return json.dumps(cli_settings, ensure_ascii=False)


def acp_command(settings):
    return [settings["command"], "--settings", cli_settings_json(settings), "acp", "--sandbox"]


def acp_supports_images(settings, env=None, *, timeout=10):
    """Probe local agy ACP initialize capabilities without starting a session."""
    try:
        proc = subprocess.Popen(
            acp_command(settings),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
        )
    except OSError as error:
        return False, f"无法启动 agy ACP 探测能力（{error}）"
    try:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "notion-agent-server", "version": "1"},
            },
        }
        payload = json.dumps(request, ensure_ascii=False).encode() + b"\n"
        out, _ = proc.communicate(payload, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return False, "agy ACP 能力探测超时"
    except OSError as error:
        proc.kill()
        proc.wait()
        return False, f"agy ACP 能力探测失败（{error}）"
    for line in out.splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict) and message.get("id") == 1:
            if "error" in message:
                detail = (message.get("error") or {}).get("message") or "初始化失败"
                return False, f"agy ACP 初始化失败（{detail}）"
            caps = ((message.get("result") or {}).get("agentCapabilities") or {}).get("promptCapabilities") or {}
            if caps.get("image") is True:
                return True, ""
            return False, "本机 agy ACP 未声明图片输入能力"
    return False, "本机 agy ACP 未返回初始化能力声明"


def command(settings, session_id):
    resume = ["--conversation", session_id] if session_id else []
    return [settings["command"], "--mode", "auto", "--sandbox",
            "--settings", cli_settings_json(settings),
            "--input-format", "stream-json", "--output-format", "stream-json", *resume]


def stdin(prompt, instructions):
    if instructions.strip():
        prompt = instructions + "\n\n--- 本次任务与评论 ---\n" + prompt
    return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"


def parse_events(events, stderr_path):
    session = None
    answer = ""
    result_seen = False
    success = False
    denied = False
    problems = []
    previous_answers = []
    for event in events:
        kind = event.get("event")
        if kind == "init":
            session = event.get("conversation_id") or None
        elif kind == "step_update":
            step = event.get("step_update", {})
            if not isinstance(step, dict) or step.get("step_type") != "tool" or step.get("state") != "ERROR":
                continue
            tool_info = step.get("tool_info")
            error = tool_info.get("error") if isinstance(tool_info, dict) else None
            error = error or step.get("error")
            if not isinstance(error, dict):
                continue
            message = str(error.get("message", "")).casefold()
            # Configured deny rules can appear only in the tool event, even on SUCCESS.
            denied |= error.get("type") == "PERMISSION_DENIED" or message.startswith((
                "permission check failed ", "permission denied", "user denied permission",
            ))
        elif kind == "error":
            problems.append(str(event.get("error") or "agy 执行失败"))
        elif kind == "previous_turn_answer":
            response = event.get("response")
            if isinstance(response, str) and response.strip():
                previous_answers.append(response.strip())
        elif kind == "result":
            result = event.get("result")
            if not isinstance(result, dict):
                continue
            result_seen = True
            result_session = result.get("conversation_id")
            if session and result_session and result_session != session:
                problems.append("agy 初始化和最终结果的会话 ID 不一致")
                session = None
            else:
                session = result_session or session
            if not isinstance(session, str):
                session = None
            response = result.get("response")
            answer = response if isinstance(response, str) else ""
            status = result.get("status")
            success = status == "SUCCESS" and not result.get("error") and bool(session)
            denied |= bool(result.get("denied_actions"))
            if not success:
                problems.append(str(result.get("error") or f"agy 未确认成功（{status or '缺少状态或会话 ID'}）"))
    if stderr_path.is_file():
        with stderr_path.open(encoding="utf-8", errors="replace") as stream:
            denied |= any(line.startswith("jetski: ") and "headless mode cannot prompt for" in line
                          and "auto-denied" in line for line in stream)
    if not result_seen:
        problems.append("agy 未返回有效的最终结果")
    if denied:
        problems.append("agy 有工具操作因权限被拒绝或跳过")
    parsed = {"session_id": session, "answer": answer, "protocol_success": success and not problems,
              "protocol_error": "；".join(problems), "permission_denied": denied}
    if previous_answers:
        parsed["final_answer"] = answer
        parsed["answer"] = "\n\n---\n\n".join([*previous_answers, answer.strip() or "后续补充尚待处理。"])
    return parsed
