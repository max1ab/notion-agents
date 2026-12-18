from __future__ import annotations

import json
import subprocess

from .errors import has_progress_output
from .permissions import (
    agy_acp_flag,
    agy_cli_settings,
    agy_oneshot_mode_args,
    resolve_permission_policy,
)


def cli_settings_json(settings, *, policy=None):
    effective = policy or resolve_permission_policy("agy", settings)
    return json.dumps(agy_cli_settings(effective), ensure_ascii=False)


def acp_command(settings, *, policy=None):
    effective = policy or resolve_permission_policy("agy", settings)
    return [settings["command"], "--settings", cli_settings_json(settings, policy=effective),
            "acp", agy_acp_flag(effective)]


def acp_supports_images(settings, env=None, *, timeout=10, policy=None):
    """Probe local agy ACP initialize capabilities without starting a session."""
    try:
        proc = subprocess.Popen(
            acp_command(settings, policy=policy),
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


def command(settings, session_id, *, policy=None):
    effective = policy or resolve_permission_policy("agy", settings)
    resume = ["--conversation", session_id] if session_id else []
    return [settings["command"], *agy_oneshot_mode_args(effective),
            "--settings", cli_settings_json(settings, policy=effective),
            "--input-format", "stream-json", "--output-format", "stream-json", *resume]


def stdin(prompt, instructions):
    if instructions.strip():
        prompt = instructions + "\n\n--- 本次任务与评论 ---\n" + prompt
    return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"


def parse_events(events, stderr_path, *, malformed_events=0):
    session = None
    answer = ""
    partial_chunks = []
    result_seen = False
    clean_error_boundary = False
    success = False
    denied = False
    side_effects = False
    problems = []
    error_events = []
    previous_answers = []
    for event in events:
        kind = event.get("event")
        if kind == "init":
            session = event.get("conversation_id") or None
        elif kind == "step_update":
            step = event.get("step_update", {})
            if not isinstance(step, dict):
                side_effects = True
                continue
            step_type = step.get("step_type")
            if step_type == "agent_response":
                delta = step.get("text_delta")
                if isinstance(delta, str) and delta:
                    partial_chunks.append(delta)
                continue
            # Treat tool steps and any unknown/incomplete step_type as potentially side-effecting.
            side_effects = True
            if step_type != "tool" or step.get("state") != "ERROR":
                continue
            tool_info = step.get("tool_info")
            error = tool_info.get("error") if isinstance(tool_info, dict) else None
            error = error or step.get("error")
            if not isinstance(error, dict):
                continue
            error_events.append(error)
            message = str(error.get("message", "")).casefold()
            # Configured deny rules can appear only in the tool event, even on SUCCESS.
            denied |= error.get("type") == "PERMISSION_DENIED" or message.startswith((
                "permission check failed ", "permission denied", "user denied permission",
            ))
        elif kind == "error":
            clean_error_boundary = True
            err = event.get("error")
            error_events.append(err if isinstance(err, dict) else {"message": str(err or "agy 执行失败")})
            problems.append(str(err or "agy 执行失败"))
        elif kind == "previous_turn_answer":
            side_effects = True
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
                error_events.append({"message": "agy 初始化和最终结果的会话 ID 不一致"})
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
                if status in ("ERROR", "FAILED") or result.get("error") or result.get("error_detail"):
                    clean_error_boundary = True
                detail = result.get("error_detail")
                if isinstance(detail, dict):
                    error_events.append(detail)
                elif result.get("error"):
                    error_events.append({"status": status, "error": result.get("error")})
                else:
                    error_events.append({"status": status or "missing_status"})
                problems.append(str(result.get("error") or f"agy 未确认成功（{status or '缺少状态或会话 ID'}）"))
        elif event.get("method") == "session/update":
            update = (event.get("params") or {}).get("update")
            if not isinstance(update, dict):
                side_effects = True
                continue
            update_kind = update.get("sessionUpdate")
            if update_kind == "agent_message_chunk":
                chunk = (update.get("content") or {}).get("text")
                if isinstance(chunk, str) and chunk:
                    partial_chunks.append(chunk)
            elif update_kind not in ("agent_thought_chunk", "plan", "current_mode_update"):
                side_effects = True
        elif "id" in event and isinstance(event.get("error"), dict):
            clean_error_boundary = True
            error_events.append(event["error"])
    if stderr_path.is_file():
        with stderr_path.open(encoding="utf-8", errors="replace") as stream:
            denied |= any(line.startswith("jetski: ") and "headless mode cannot prompt for" in line
                          and "auto-denied" in line for line in stream)
    partial_text = "".join(partial_chunks)
    if not answer and partial_text and not previous_answers:
        answer = partial_text
    progress_seen = has_progress_output(answer) or has_progress_output(partial_text)
    if not result_seen:
        problems.append("agy 未返回有效的最终结果")
    if denied:
        problems.append("agy 有工具操作因权限被拒绝或跳过")
    protocol_success = success and not problems
    replay_safe = (
        not protocol_success
        and clean_error_boundary
        and not side_effects
        and not denied
        and not answer.strip()
        and not partial_text.strip()
        and malformed_events == 0
    )
    parsed = {
        "session_id": session,
        "answer": answer,
        "protocol_success": protocol_success,
        "protocol_error": "；".join(problems),
        "permission_denied": denied,
        "side_effects_observed": side_effects or denied,
        "progress_seen": progress_seen,
        "error_events": error_events,
        "malformed_events": malformed_events,
        "replay_safe": replay_safe,
    }
    if previous_answers:
        parsed["final_answer"] = answer
        parsed["answer"] = "\n\n---\n\n".join([*previous_answers, answer.strip() or "后续补充尚待处理。"])
    return parsed
