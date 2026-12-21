from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path

from . import agy
from .errors import has_progress_output
from .images import ImageError, image_capability_error
from .live import LiveTurn
from .permissions import (
    claude_permission_args,
    codex_app_server_permission_args,
    codex_exec_permission_args,
    resolve_permission_policy,
)

_BENIGN_STEER_ERROR_RE = re.compile(r"no active turn|expected (?:active )?turn|turn id mismatch", re.I)


def process_stamp(pid):
    try:
        result = subprocess.run(["ps", "-p", str(int(pid)), "-o", "lstart="], capture_output=True, text=True, timeout=5)
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ""


def process_alive(run):
    pid = run.get("pid")
    if not pid:
        return False
    current = process_stamp(pid)
    if current:
        return not run.get("process_stamp") or current == run["process_stamp"]
    # Inaccessible process identity is uncertainty, not proof of death.
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def task_instructions(run_dir):
    parts = []
    for filename, heading in (
        ("workspace-guide.txt", "工作空间使用说明"),
        ("project-instructions.txt", "本项目指令"),
        ("protocol.txt", "调度器协议"),
        ("harness-instructions.txt", "项目流程"),
    ):
        path = run_dir / filename
        if path.is_file() and (text := path.read_text()).strip():
            if filename == "project-instructions.txt" and not parts:
                parts.append(text)
            else:
                parts.append(f"{heading}\n{text}")
    return "\n\n".join(parts)


def disable_memory_args_for(agent_name, settings):
    if "disable_memory_args" not in settings or settings["disable_memory_args"] is None:
        return []
    if agent_name == "agy":
        raise ValueError("agy 不支持自定义 disable_memory_args；未配置时默认无记忆并直接运行")
    raw = settings["disable_memory_args"]
    if (not isinstance(raw, list) or not raw
            or not all(isinstance(item, str) and item.strip() and "\0" not in item for item in raw)):
        section = f'[agents."{agent_name}"]' if " " in agent_name else f"[agents.{agent_name}]"
        raise ValueError(
            f"{agent_name} 的 disable_memory_args 配置无效，必须为非空字符串数组；"
            f"请修正或删除 config.toml 的 {section}.disable_memory_args"
        )
    return list(raw)


def codex_app_server_args(args, *, source_label="agents.Codex.args"):
    server_args = []
    options = iter(args)
    for option in options:
        if option in ("-c", "--config", "--enable", "--disable"):
            try:
                value = next(options)
            except StopIteration:
                raise ValueError(f"Codex 参数 {option} 缺少值；请核对 {source_label}") from None
            server_args.extend((option, value))
        elif option.startswith(("-c=", "--config=", "--enable=", "--disable=")):
            flag, value = option.split("=", 1)
            if not value:
                raise ValueError(f"Codex 参数 {flag} 缺少值；请核对 {source_label}")
            server_args.extend((flag, value))
        elif option in ("--sandbox", "-s", "--model", "-m"):
            try:
                value = next(options)
            except StopIteration:
                raise ValueError(f"Codex 参数 {option} 缺少值；请核对 {source_label}") from None
            key = "sandbox_mode" if option in ("--sandbox", "-s") else "model"
            server_args.extend(("-c", key + "=" + json.dumps(value)))
        elif option.startswith(("--sandbox=", "-s=", "--model=", "-m=")):
            flag, selected = option.split("=", 1)
            if not selected:
                raise ValueError(f"Codex 参数 {flag} 缺少值；请核对 {source_label}")
            key = "sandbox_mode" if flag in ("--sandbox", "-s") else "model"
            server_args.extend(("-c", key + "=" + json.dumps(selected)))
        elif option == "--strict-config":
            server_args.append(option)
        else:
            raise ValueError(f"Codex App Server 不支持配置参数 {option}；请核对 {source_label}")
    return server_args


def command(agent_name, settings, run_dir, session_id=None, *, disable_memory=False, policy=None, restore_instructions=False):
    effective_policy = policy or resolve_permission_policy(agent_name, settings)
    if agent_name == "agy":
        if disable_memory:
            disable_memory_args_for(agent_name, settings)
        return agy.command(settings, session_id, policy=effective_policy)
    perm_args = (
        codex_exec_permission_args(effective_policy)
        if agent_name == "Codex"
        else claude_permission_args(effective_policy)
    )
    args = [*perm_args, *settings.get("args", [])]
    if disable_memory:
        args.extend(disable_memory_args_for(agent_name, settings))
    instructions = "" if session_id and not restore_instructions else task_instructions(run_dir)
    if agent_name == "Codex":
        if instructions.strip():
            args.extend(["-c", "developer_instructions=" + json.dumps(instructions, ensure_ascii=False)])
        # exec-level options (including --sandbox) precede the resume subcommand.
        resume = ["resume", session_id] if session_id else []
        return [settings["command"], "exec", *args, *resume, "--skip-git-repo-check", "--json", "-o", str(run_dir / "last-message.txt"), "-"]
    if instructions.strip():
        args.extend(["--append-system-prompt", instructions])
    resume = ["--resume", session_id] if session_id else []
    return [settings["command"], "--print", *args, *resume, "--output-format", "stream-json", "--verbose"]


def live_command(agent, settings, run_dir, resume, disable_memory, *, policy=None, restore_instructions=False):
    effective_policy = policy or resolve_permission_policy(agent, settings)
    if agent == "Claude Code":
        argv = command(agent, settings, run_dir, resume, disable_memory=disable_memory, policy=effective_policy,
                       restore_instructions=restore_instructions)
        return [*argv, "--input-format", "stream-json", "--replay-user-messages"]
    if agent == "agy":
        if disable_memory:
            disable_memory_args_for(agent, settings)
        return agy.acp_command(settings, policy=effective_policy)
    server_args = [
        *codex_app_server_permission_args(effective_policy),
        *codex_app_server_args(list(settings.get("args", [])), source_label="agents.Codex.args"),
    ]
    if disable_memory:
        extra = disable_memory_args_for(agent, settings)
        if extra:
            server_args.extend(codex_app_server_args(
                extra,
                source_label="agents.Codex.disable_memory_args",
            ))
    instructions = "" if resume and not restore_instructions else task_instructions(run_dir)
    if instructions.strip():
        server_args.extend(["-c", "developer_instructions=" + json.dumps(instructions, ensure_ascii=False)])
    return [settings["command"], "app-server", "--listen", "stdio://", *server_args]


def child_environment(config, agent=None, settings=None):
    env = os.environ.copy()
    if agent == "agy" and settings:
        env.update(settings.get("proxy_env", {}))
    # New task sessions must not inherit the caller's conversation identity or board secret.
    for key in (config.token_env, "CODEX_THREAD_ID", "CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID"):
        env.pop(key, None)
    return env


def json_events(path):
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                yield event


def _read_json_events(path):
    events = []
    malformed = 0
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except ValueError:
                malformed += 1
                continue
            if isinstance(event, dict):
                events.append(event)
            else:
                malformed += 1
    return events, malformed


def parse_events(path, agent):
    events, malformed = _read_json_events(path)
    if agent == "agy":
        return agy.parse_events(events, path.with_name("stderr.log"), malformed_events=malformed)
    session = None
    final = ""
    assistant_texts = []
    success = False
    result_seen = False
    clean_error_boundary = False
    problems = []
    transient_problems = []
    error_events = []
    transient_error_events = []
    denied = False
    side_effects = False
    progress_seen = False
    for event in events:
        kind = event.get("type")
        if agent == "Codex":
            method = event.get("method")
            if kind == "thread.started":
                session = event.get("thread_id")
            if kind in ("item.started", "item.completed", "item.updated"):
                item = event.get("item")
                if not isinstance(item, dict):
                    side_effects = True
                else:
                    item_type = item.get("type")
                    if item_type == "agent_message" and kind == "item.completed":
                        text = item.get("text", "")
                        if isinstance(text, str):
                            if has_progress_output(text):
                                progress_seen = True
                            final = text
                    elif item_type not in ("agent_message", "agentMessage", "reasoning"):
                        side_effects = True
            elif isinstance(method, str) and method.startswith("item/"):
                if method in ("item/started", "item/completed"):
                    item = (event.get("params") or {}).get("item")
                    item_type = item.get("type") if isinstance(item, dict) else None
                    if item_type not in ("agent_message", "agentMessage", "reasoning"):
                        side_effects = True
                elif not method.startswith(("item/agentMessage/", "item/reasoning/")):
                    side_effects = True
            if kind == "turn.completed":
                success = True
            if kind in ("error", "turn.failed"):
                clean_error_boundary = event.get("willRetry") is not True
                err = event.get("error", event.get("message", kind))
                entry = err if isinstance(err, dict) else {"type": kind, "message": str(err)}
                if event.get("willRetry") is True:
                    transient_problems.append(str(err))
                    transient_error_events.append(entry)
                else:
                    problems.append(str(err))
                    error_events.append(entry)
            elif method == "error":
                params = event.get("params") or {}
                clean_error_boundary = params.get("willRetry") is not True
                err = params.get("error") or params
                entry = err if isinstance(err, dict) else {"method": "error", "message": str(err)}
                if params.get("willRetry") is True:
                    transient_problems.append(str(err))
                    transient_error_events.append(entry)
                else:
                    problems.append(str(err))
                    error_events.append(entry)
            elif "id" in event and isinstance(event.get("error"), dict):
                rpc_err = event["error"]
                detail = str(rpc_err.get("message", ""))
                if not _BENIGN_STEER_ERROR_RE.search(detail):
                    clean_error_boundary = True
                    error_events.append(rpc_err)
        else:
            session = event.get("session_id", session)
            if kind == "assistant":
                err_code = event.get("error")
                message = event.get("message") or {}
                if err_code:
                    err_texts = [
                        block["text"].strip()
                        for block in (message.get("content") or ())
                        if isinstance(block, dict) and block.get("type") == "text"
                        and isinstance(block.get("text"), str) and block["text"].strip()
                    ]
                    entry = {"type": "assistant_error", "error": err_code}
                    if err_texts:
                        entry["message"] = " ".join(err_texts)
                    error_events.append(entry)
                elif event.get("parent_tool_use_id"):
                    side_effects = True
                else:
                    for block in message.get("content") or ():
                        if not isinstance(block, dict):
                            side_effects = True
                            continue
                        block_type = block.get("type")
                        if block_type == "text" and isinstance(block.get("text"), str):
                            text = block["text"]
                            if has_progress_output(text):
                                progress_seen = True
                            if text.strip():
                                assistant_texts.append(text)
                        elif block_type not in ("text", "thinking"):
                            side_effects = True
            elif kind == "user":
                message = event.get("message") or {}
                content = message.get("content")
                if isinstance(content, list) and any(
                    isinstance(block, dict) and block.get("type") == "tool_result" for block in content
                ):
                    side_effects = True
            elif kind == "error":
                clean_error_boundary = True
                err = event.get("error", event.get("message", kind))
                error_events.append(err if isinstance(err, dict) else {"type": "error", "message": str(err)})
                problems.append(str(err))
            elif kind == "rate_limit_event":
                info = event.get("rate_limit_info") or {}
                if isinstance(info, dict) and str(info.get("status", "")).lower() in ("rejected", "limited", "rate_limited"):
                    error_events.append({"type": "rate_limit_event", **info})
            elif kind == "result":
                result_seen = True
                is_error = bool(event.get("is_error", False))
                subtype = event.get("subtype")
                success = subtype == "success" and not is_error
                num_turns = event.get("num_turns")
                if isinstance(num_turns, int) and num_turns > 1:
                    side_effects = True
                result_text = event.get("result", "")
                if not isinstance(result_text, str):
                    result_text = ""
                if has_progress_output(result_text):
                    progress_seen = True
                denials = event.get("permission_denials")
                if denials:
                    denied = True
                    side_effects = True
                    error_events.append({
                        "type": "permission_denials",
                        "count": len(denials) if isinstance(denials, list) else 1,
                    })
                if success:
                    final = result_text
                else:
                    clean_error_boundary = True
                    errors_field = event.get("errors")
                    err_detail = {}
                    if errors_field:
                        err_detail["errors"] = errors_field
                        problems.append(str(errors_field))
                    elif result_text.strip():
                        err_detail["message"] = result_text.strip()
                        problems.append(result_text.strip())
                    else:
                        err_detail["subtype"] = subtype
                        problems.append(str(subtype or "error_during_execution"))
                    if event.get("error"):
                        err_detail["error"] = event["error"]
                    error_events.append(err_detail)
                    if assistant_texts:
                        final = "\n\n".join(assistant_texts)
                    elif not is_error and result_text:
                        final = result_text
    if agent == "Codex":
        if not success and transient_problems and not problems:
            problems.extend(transient_problems)
            error_events.extend(transient_error_events)
    else:
        if not result_seen and assistant_texts:
            final = "\n\n".join(assistant_texts)
    progress_seen |= has_progress_output(final)
    protocol_success = success and not problems and not denied
    replay_safe = (
        not protocol_success
        and clean_error_boundary
        and not side_effects
        and not denied
        and not final.strip()
        and not assistant_texts
        and malformed == 0
    )
    return {
        "session_id": session,
        "answer": final,
        "protocol_success": protocol_success,
        "protocol_error": "; ".join(problems),
        "permission_denied": denied,
        "side_effects_observed": side_effects or denied,
        "progress_seen": progress_seen,
        "error_events": error_events,
        "malformed_events": malformed,
        "replay_safe": replay_safe,
    }


async def execute(config, run, store, *, register_turn=None, on_running=None):
    run_dir = Path(run["run_dir"])
    agent = run["agent"]
    settings = run["agent_settings"]
    prompt = await asyncio.to_thread((run_dir / "prompt.txt").read_text)
    images = run.get("images") or []
    if images and not register_turn:
        raise ImageError(image_capability_error(agent, settings, images) or f"{agent} 当前执行路径不支持图片输入")
    disable_memory = run.get("snapshot", {}).get("disable_memory", False)
    policy = run.get("permission_policy")
    if not policy:
        policy = resolve_permission_policy(agent, settings, getattr(config, "permissions", None))
        run["permission_policy"] = policy
    resume = run.get("resume_session_id")
    restore_instructions = run.get("restore_instructions", False)
    if agent == "agy":
        instructions = "" if resume and not restore_instructions else task_instructions(run_dir)
        if not register_turn:
            prompt = agy.stdin(prompt, instructions)
        elif instructions:
            prompt = instructions + "\n\n--- 本次任务与评论 ---\n" + prompt
    build_command = live_command if register_turn else command
    argv = build_command(agent, settings, run_dir, resume, disable_memory=disable_memory,
                         policy=policy, restore_instructions=restore_instructions)
    if agent == "Codex":
        stale_last = run_dir / "last-message.txt"
        if stale_last.exists():
            try:
                stale_last.unlink()
            except OSError:
                pass
    with (run_dir / "events.jsonl").open("w") as stdout, (run_dir / "stderr.log").open("w") as stderr:
        # Persist the uncertainty window before process creation. Recovery never starts it twice.
        run["phase"] = "spawning"
        store.put(run)
        spawning = asyncio.create_task(asyncio.create_subprocess_exec(
            *argv, cwd=run["workspace"], env=child_environment(config, agent, settings),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE if register_turn else stdout,
            stderr=stderr, start_new_session=True, limit=64 * 1024 * 1024))
        cancelled_during_spawn = False
        async def drive():
            if not register_turn:
                await proc.communicate(prompt.encode())
                return
            turn = LiveTurn(agent, proc, stdout, policy=policy)
            register_turn(turn)
            await turn.run(prompt, run["workspace"], resume, settings, images=images, policy=policy)
            proc.stdin.close()
            if agent == "Claude Code":
                try:
                    await asyncio.wait_for(proc.communicate(), 5)
                except TimeoutError:
                    await stop()
                    run["error"] = "Claude Code 未在流关闭后退出，进程组已停止"
            else:
                await proc.communicate()

        try:
            try:
                proc = await asyncio.shield(spawning)
            except asyncio.CancelledError:
                # Complete the spawn handshake so shutdown can stop the actual process group.
                proc = await spawning
                cancelled_during_spawn = True
        except OSError as error:
            if error.errno in (errno.ENOENT, errno.EACCES, errno.ENOEXEC, errno.ENOTDIR, errno.EISDIR):
                run["prelaunch_failure"] = "启动 Agent CLI（请检查可执行文件和工作目录）"
            raise
        stamp_task = asyncio.create_task(asyncio.to_thread(process_stamp, proc.pid))
        try:
            stamp = await asyncio.shield(stamp_task)
        except asyncio.CancelledError:
            cancelled_during_spawn = True
            stamp = await stamp_task
        run.update(phase="running", pid=proc.pid, process_stamp=stamp, command=argv)
        store.put(run)
        if on_running is not None and not cancelled_during_spawn:
            on_running(time.monotonic())
        async def stop():
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except asyncio.TimeoutError:
                pass
            # The CLI can exit while a tool subprocess ignores SIGTERM.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
        try:
            if cancelled_during_spawn:
                raise asyncio.CancelledError()
            await asyncio.wait_for(drive(), config.timeout_seconds)
        except asyncio.TimeoutError:
            await stop()
            run["error"] = "执行超时，进程组已停止"
        except asyncio.CancelledError:
            await stop()
            run["error"] = "服务停止，进程组已停止；请检查保留的工作区"
            raise
        except Exception as error:
            run["error"] = f"{type(error).__name__}: {error}"
            await stop()
            raise
        finally:
            run["exit_code"] = proc.returncode
            run.update(await asyncio.to_thread(parse_events, run_dir / "events.jsonl", run["agent"]))
            last = run_dir / "last-message.txt"
            if run["agent"] == "Codex" and last.exists():
                last_text = await asyncio.to_thread(last.read_text)
                if last_text.strip() or not run.get("answer"):
                    run["answer"] = last_text
            if run.get("error"):
                # Timeout, service stop, or mid-stream EOF leaves execution state uncertain.
                run["replay_safe"] = False
            stderr.flush()
            store.put(run)
    return run
