from __future__ import annotations

import base64
import json
from pathlib import Path

from .errors import has_progress_output
from .images import ImageError, image_label
from .permissions import resolve_permission_policy


SCRUB_ENV_VARS = (
    "PI_SESSION_ID",
    "PI_SESSION_FILE",
    "PI_PROVIDER",
    "PI_MODEL",
    "PI_REASONING_LEVEL",
    "PI_CODING_AGENT",
    "AI_AGENT",
    "OSC7577_TOKEN",
)

DIALOG_UI_METHODS = frozenset({"select", "confirm", "input", "editor"})
FIRE_AND_FORGET_UI_METHODS = frozenset({"notify", "setStatus", "setWidget", "setTitle", "set_editor_text"})

_DISALLOWED_VALUE_FLAGS = frozenset({"--mode", "--session", "--session-id", "--fork", "--export"})
_DISALLOWED_BARE_FLAGS = frozenset({
    "--print", "-p", "--continue", "-c", "--resume", "-r", "--no-session",
    "--list-models", "--help", "-h", "--version", "-v", "--",
})
_APPROVE_FLAGS = frozenset({"--approve", "-a", "--no-approve", "-na"})


def validate_args(args: list[str], *, source_label: str = "agents.pi.args") -> list[str]:
    validated: list[str] = []
    options = iter(args)
    for option in options:
        if option in _DISALLOWED_BARE_FLAGS:
            raise ValueError(f"pi 不支持配置参数 {option}（由调度器统一管理运行模式与会话）；请核对 {source_label}")
        if option in _DISALLOWED_VALUE_FLAGS:
            raise ValueError(f"pi 不支持配置参数 {option}（由调度器统一管理运行模式与会话）；请核对 {source_label}")
        if any(option.startswith(flag + "=") for flag in _DISALLOWED_VALUE_FLAGS):
            flag = option.split("=", 1)[0]
            raise ValueError(f"pi 不支持配置参数 {flag}（由调度器统一管理运行模式与会话）；请核对 {source_label}")
        validated.append(option)
    return validated


def write_instructions_file(run_dir: Path, instructions: str) -> Path | None:
    if not instructions.strip():
        return None
    path = run_dir / "pi-system-prompt.txt"
    if run_dir.is_dir():
        path.write_text(instructions, encoding="utf-8")
    return path


def build_rpc_command(
    settings: dict,
    run_dir: Path,
    *,
    instructions: str = "",
    extra_args: list[str] | None = None,
    policy: dict | None = None,
    session_file: str | None = None,
) -> list[str]:
    resolve_permission_policy("pi", settings) if policy is None else policy
    user_args = validate_args(list(settings.get("args", [])), source_label="agents.pi.args")
    memory_args = validate_args(list(extra_args or []), source_label="agents.pi.disable_memory_args")
    combined_user = [*user_args, *memory_args]

    argv = [settings["command"], "--mode", "rpc"]
    if "--offline" not in combined_user:
        argv.append("--offline")
    if not any(flag in _APPROVE_FLAGS for flag in combined_user):
        argv.append("--no-approve")
    if prompt_file := write_instructions_file(run_dir, instructions):
        argv.extend(["--append-system-prompt", str(prompt_file)])
    if session_file:
        argv.extend(["--session", str(session_file)])
    argv.extend(combined_user)
    return argv


def encode_images(images=()) -> list[dict[str, str]]:
    blocks: list[dict[str, str]] = []
    for image in images:
        path = Path(image["path"])
        if not path.is_file():
            raise ImageError(f"{image_label(image)}缓存文件缺失：{path}")
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        blocks.append({
            "type": "image",
            "data": encoded,
            "mimeType": image["media_type"],
        })
    return blocks


def format_prompt_message(text: str) -> str:
    """Prevent leading '/' from being expanded as a pi extension command or template."""
    if text.lstrip().startswith("/"):
        return "任务内容：\n" + text
    return text


def format_steer_message(text: str) -> str:
    """Prevent leading '/' in a running supplement from being consumed as a slash command."""
    if text.lstrip().startswith("/"):
        return "补充指令：\n" + text
    return text


def _redact_image_blocks(content):
    if not isinstance(content, list):
        return content, False
    changed = False
    cleaned = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "image" and "data" in block:
            cleaned.append({**block, "data": "[base64 omitted]"})
            changed = True
        else:
            cleaned.append(block)
    return (cleaned, True) if changed else (content, False)


def sanitize_log_message(message: dict) -> dict:
    changed = False
    out = message
    if isinstance(message.get("images"), list):
        cleaned_images, imgs_changed = _redact_image_blocks(message["images"])
        if imgs_changed:
            out = {**out, "images": cleaned_images}
            changed = True
    inner = out.get("message")
    if isinstance(inner, dict) and isinstance(inner.get("content"), list):
        cleaned_content, content_changed = _redact_image_blocks(inner["content"])
        if content_changed:
            out = {**out, "message": {**inner, "content": cleaned_content}}
            changed = True
    messages = out.get("messages")
    if isinstance(messages, list):
        cleaned_messages = []
        msgs_changed = False
        for item in messages:
            if isinstance(item, dict) and isinstance(item.get("content"), list):
                c_content, c_changed = _redact_image_blocks(item["content"])
                if c_changed:
                    cleaned_messages.append({**item, "content": c_content})
                    msgs_changed = True
                    continue
            cleaned_messages.append(item)
        if msgs_changed:
            out = {**out, "messages": cleaned_messages}
            changed = True
    return out if changed else message


def _extract_text_blocks(content) -> tuple[list[str], bool]:
    """Return (text_segments, saw_non_text_side_effect_block)."""
    if isinstance(content, str):
        return ([content] if content else []), False
    if not isinstance(content, list):
        return [], False
    texts: list[str] = []
    saw_tool = False
    for block in content:
        if not isinstance(block, dict):
            saw_tool = True
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif btype == "thinking":
            continue
        else:
            saw_tool = True
    return texts, saw_tool


def parse_events(events: list[dict], stderr_path: Path, *, malformed_events: int = 0) -> dict:
    session_id = None
    session_file = None
    session_mismatched = False
    settled_seen = False
    settled_aborted = False
    last_assistant_message = None
    last_assistant_text = ""
    any_assistant_text = False
    previous_answers: list[str] = []
    continuation_started = False
    steer_active = False
    steering_queue_remaining: list[str] = []
    follow_up_queue_remaining: list[str] = []
    verify_pending_count = 0
    uncertain_steer_seen = False
    current_stream_chunks: list[str] = []
    side_effects = False
    progress_seen = False
    clean_error_boundary = False
    problems: list[str] = []
    assistant_error_problems: list[str] = []
    assistant_error_events: list[dict] = []
    transient_problems: list[str] = []
    error_events: list[dict] = []
    transient_error_events: list[dict] = []

    def invalidate_assistant(*, archive_previous: bool = False):
        nonlocal last_assistant_message, last_assistant_text, current_stream_chunks
        nonlocal clean_error_boundary
        if archive_previous and isinstance(last_assistant_message, dict) and last_assistant_message.get("stopReason") == "stop":
            if last_assistant_text.strip():
                previous_answers.append(last_assistant_text.strip())
        last_assistant_message = None
        last_assistant_text = ""
        current_stream_chunks = []
        clean_error_boundary = False
        assistant_error_problems.clear()
        assistant_error_events.clear()

    def reset_for_continuation():
        nonlocal settled_seen, settled_aborted, side_effects, continuation_started, steer_active
        invalidate_assistant(archive_previous=True)
        continuation_started = True
        steer_active = True
        side_effects = True
        settled_seen = False
        settled_aborted = False

    for event in events:
        kind = event.get("type")

        if event.get("notion_steer") == "uncertain":
            uncertain_steer_seen = True
            side_effects = True
            continue

        if kind == "notion_pi_session":
            if not session_mismatched:
                sid = event.get("session_id")
                sfile = event.get("session_file")
                if isinstance(sid, str) and sid.strip():
                    session_id = sid
                if isinstance(sfile, str) and sfile.strip():
                    session_file = sfile
        elif kind == "session":
            if not session_mismatched and not session_id:
                sid = event.get("id")
                if isinstance(sid, str) and sid.strip():
                    session_id = sid
        elif kind == "notion_pi_session_mismatch":
            session_mismatched = True
            session_id = None
            session_file = None
            msg = str(event.get("error") or "pi 会话 ID 不一致")
            problems.append(msg)
            error_events.append({"type": "session_mismatch", "message": msg})
        elif kind == "notion_pi_error":
            msg = str(event.get("error") or "pi 执行失败")
            problems.append(msg)
            error_events.append({"type": "pi_error", "message": msg})
            if event.get("clean_error_boundary"):
                clean_error_boundary = True
        elif kind == "response":
            cmd = str(event.get("command") or "")
            req_id = str(event.get("id") or "")
            if event.get("success") is True:
                data = event.get("data") or {}
                disposition = data.get("disposition")
                if cmd == "get_state" and req_id.startswith("verify-"):
                    pending = data.get("pendingMessageCount", 0)
                    if isinstance(pending, int) and not isinstance(pending, bool):
                        verify_pending_count = pending
                elif cmd == "prompt" and req_id.startswith("steer-"):
                    if disposition == "started":
                        reset_for_continuation()
                    elif disposition == "queued":
                        side_effects = True
                        steer_active = True
                        if last_assistant_message is not None:
                            invalidate_assistant(archive_previous=True)
            elif event.get("success") is False:
                # Rejected live steers fall back to followup without failing the active turn.
                if cmd == "prompt" and req_id.startswith("steer-"):
                    continue
                err = str(event.get("error") or f"pi RPC {cmd or 'command'} 失败")
                clean_error_boundary = True
                problems.append(err)
                error_events.append({"type": "rpc_response_error", "command": cmd, "message": err})
        elif kind == "agent_start":
            if settled_seen:
                reset_for_continuation()
        elif kind == "turn_start":
            if last_assistant_message is not None:
                invalidate_assistant(archive_previous=steer_active)
        elif kind == "queue_update":
            new_steering = list(event.get("steering") or ())
            if len(new_steering) < len(steering_queue_remaining):
                steer_active = True
                if last_assistant_message is not None:
                    invalidate_assistant(archive_previous=True)
            steering_queue_remaining = new_steering
            follow_up_queue_remaining = list(event.get("followUp") or ())
        elif kind == "extension_error":
            side_effects = True
            err = str(event.get("error") or "pi 扩展执行异常")
            problems.append(f"pi 扩展错误：{err}")
            error_events.append({
                "type": "extension_error",
                "event": event.get("event"),
                "message": err,
            })
        elif kind == "message_start":
            msg = event.get("message") or {}
            if isinstance(msg, dict):
                role = msg.get("role")
                if role == "assistant":
                    invalidate_assistant(archive_previous=steer_active)
                elif role == "user" and last_assistant_message is not None:
                    invalidate_assistant(archive_previous=True)
        elif kind == "message_update":
            if last_assistant_message is not None:
                invalidate_assistant(archive_previous=steer_active)
            ame = event.get("assistantMessageEvent") or {}
            if not isinstance(ame, dict):
                continue
            ame_type = ame.get("type")
            if ame_type == "text_delta" and isinstance(ame.get("delta"), str):
                delta = ame["delta"]
                if delta:
                    current_stream_chunks.append(delta)
                    if delta.strip():
                        any_assistant_text = True
                    if has_progress_output(delta):
                        progress_seen = True
            elif ame_type in ("toolcall_start", "toolcall_delta", "toolcall_end"):
                side_effects = True
            elif ame_type == "error":
                clean_error_boundary = True
                err = ame.get("error") or ame.get("reason") or "pi 流式响应错误"
                assistant_error_events.append(err if isinstance(err, dict) else {"type": "stream_error", "message": str(err)})
        elif kind == "message_end":
            msg = event.get("message") or {}
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            if role == "user":
                if last_assistant_message is not None:
                    invalidate_assistant(archive_previous=True)
            elif role == "assistant":
                last_assistant_message = msg
                texts, saw_tool = _extract_text_blocks(msg.get("content"))
                if saw_tool:
                    side_effects = True
                joined = "\n".join(part for part in texts if part)
                if joined.strip():
                    any_assistant_text = True
                    last_assistant_text = joined
                else:
                    last_assistant_text = ""
                if has_progress_output(joined):
                    progress_seen = True
                current_stream_chunks = []

                stop_reason = msg.get("stopReason")
                err_msg = msg.get("errorMessage")
                if stop_reason == "error":
                    clean_error_boundary = True
                    detail = str(err_msg or "pi 模型返回错误（stopReason=error）")
                    assistant_error_problems.append(detail)
                    assistant_error_events.append({"type": "assistant_error", "stopReason": "error", "message": detail})
                elif stop_reason == "aborted":
                    detail = str(err_msg or "pi 执行已中止（stopReason=aborted）")
                    problems.append(detail)
                    error_events.append({"type": "assistant_error", "stopReason": "aborted", "message": detail})
                elif stop_reason == "length":
                    detail = str(err_msg or "pi 输出因长度上限被截断（stopReason=length）")
                    problems.append(detail)
                    error_events.append({"type": "assistant_error", "stopReason": "length", "message": detail})
                elif stop_reason == "deferred":
                    detail = str(err_msg or "pi 响应未完成（stopReason=deferred）")
                    problems.append(detail)
                    error_events.append({"type": "assistant_error", "stopReason": "deferred", "message": detail})
                elif stop_reason == "pending":
                    detail = "pi 助理消息未完成（stopReason=pending）"
                    problems.append(detail)
                    error_events.append({"type": "assistant_error", "stopReason": "pending", "message": detail})
            elif role in ("toolResult", "bashExecution"):
                side_effects = True
        elif kind in (
            "tool_execution_start",
            "tool_execution_update",
            "tool_execution_end",
            "compaction_start",
            "compaction_end",
            "bash_execution_update",
            "entry_appended",
        ):
            side_effects = True
            if kind == "compaction_end" and event.get("errorMessage"):
                err_msg = str(event["errorMessage"])
                error_events.append({"type": "compaction_error", "message": err_msg})
        elif kind == "auto_retry_start":
            err_msg = str(event.get("errorMessage") or "auto_retry")
            transient_problems.append(err_msg)
            transient_error_events.append({"type": "auto_retry_start", "message": err_msg})
            # Prior assistant error is being retried by pi itself; do not fail if retry recovers.
            assistant_error_problems.clear()
            assistant_error_events.clear()
        elif kind == "auto_retry_end":
            if event.get("success") is True:
                assistant_error_problems.clear()
                assistant_error_events.clear()
                clean_error_boundary = False
            elif event.get("success") is False:
                clean_error_boundary = True
                err_msg = str(event.get("finalError") or "pi 自动重试失败")
                problems.append(err_msg)
                error_events.append({"type": "auto_retry_end", "message": err_msg})
        elif kind == "agent_settled":
            settled_seen = True
            settled_aborted = bool(event.get("aborted", False))

    if assistant_error_problems:
        problems.extend(assistant_error_problems)
    if assistant_error_events:
        error_events.extend(assistant_error_events)

    stream_partial = "".join(current_stream_chunks)
    if stream_partial.strip():
        any_assistant_text = True
    progress_seen |= has_progress_output(stream_partial)

    current_answer = "" if session_mismatched else (last_assistant_text if last_assistant_text else stream_partial)
    progress_seen |= has_progress_output(current_answer)

    final_stop_reason = (
        last_assistant_message.get("stopReason")
        if isinstance(last_assistant_message, dict)
        else None
    )

    if not settled_seen:
        problems.append("pi 未确认轮次结束（缺少 agent_settled）")
    elif settled_aborted:
        problems.append("pi 执行被中止（agent_settled.aborted=true）")

    if settled_seen and not settled_aborted:
        if last_assistant_message is None:
            problems.append("pi 未返回最终助理消息")
        elif final_stop_reason != "stop" and not any("stopReason=" in p for p in problems):
            problems.append(f"pi 响应未正常完成（stopReason={final_stop_reason or 'missing'}）")

    if not session_mismatched:
        if not session_id and not problems:
            problems.append("pi 缺少已确认的会话 ID")
        if not session_file and (bool(session_id) or not problems) and not any("会话文件路径" in p for p in problems):
            problems.append("pi 缺少已确认的会话文件路径")

    unconsumed_queue = (
        bool(steering_queue_remaining)
        or bool(follow_up_queue_remaining)
        or verify_pending_count > 0
    )
    if unconsumed_queue:
        side_effects = True
        remaining = (
            verify_pending_count
            if verify_pending_count > 0
            else (len(steering_queue_remaining) + len(follow_up_queue_remaining))
        )
        if not any("未消费的排队指令" in p for p in problems):
            problems.append(f"pi 结束时仍有未消费的排队指令（pendingMessageCount={remaining}）")

    if uncertain_steer_seen:
        side_effects = True
        if not problems:
            problems.append("pi 运行中补充指令未确认消费完成")

    if not settled_seen and transient_problems and not problems:
        problems.extend(transient_problems)
        error_events.extend(transient_error_events)

    protocol_success = (
        settled_seen
        and not settled_aborted
        and final_stop_reason == "stop"
        and bool(session_id)
        and bool(session_file)
        and not session_mismatched
        and not unconsumed_queue
        and not uncertain_steer_seen
        and not problems
    )
    replay_safe = (
        not protocol_success
        and clean_error_boundary
        and not side_effects
        and not settled_aborted
        and not session_mismatched
        and not current_answer.strip()
        and not any_assistant_text
        and not continuation_started
        and not unconsumed_queue
        and not uncertain_steer_seen
        and malformed_events == 0
    )

    parsed = {
        "session_id": session_id,
        "answer": current_answer,
        "protocol_success": protocol_success,
        "protocol_error": "；".join(problems),
        "permission_denied": False,
        "side_effects_observed": side_effects,
        "progress_seen": progress_seen,
        "error_events": error_events,
        "malformed_events": malformed_events,
        "replay_safe": replay_safe,
    }
    if session_file:
        parsed["session_file"] = session_file
    if previous_answers and not session_mismatched:
        parsed["final_answer"] = current_answer
        parsed["answer"] = "\n\n---\n\n".join([*previous_answers, current_answer.strip() or "后续补充尚待处理。"])
    elif (unconsumed_queue or uncertain_steer_seen) and not session_mismatched and current_answer.strip():
        parsed["final_answer"] = ""
        parsed["answer"] = f"{current_answer.strip()}\n\n---\n\n后续补充尚待处理。"
    return parsed
