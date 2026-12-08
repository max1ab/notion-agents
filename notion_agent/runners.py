from __future__ import annotations

import asyncio
import errno
import json
import os
import signal
import subprocess
from pathlib import Path

from . import agy
from .config import agent_supported
from .images import ImageError, image_capability_error
from .live import LiveTurn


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
    instructions_file = run_dir / "project-instructions.txt"
    instructions = instructions_file.read_text() if instructions_file.exists() else ""
    guide_file = run_dir / "workspace-guide.txt"
    guide = guide_file.read_text() if guide_file.exists() else ""
    if guide.strip():
        return "工作空间使用说明：\n" + guide + "\n\n本项目指令：\n" + instructions
    return instructions


def command(agent_name, settings, run_dir, session_id=None, *, disable_memory=False):
    if agent_name == "agy":
        return agy.command(settings, session_id)
    args = list(settings.get("args", []))
    instructions = task_instructions(run_dir)
    if agent_name == "Codex":
        if disable_memory:
            args.extend(["--disable", "plugins", "--disable", "hooks", "--disable", "memories"])
            for name in settings.get("memory_mcp_servers", []):
                args.extend(["-c", f"mcp_servers.{name}.enabled=false"])
        if instructions.strip():
            args.extend(["-c", "developer_instructions=" + json.dumps(instructions, ensure_ascii=False)])
        # exec-level options (including --sandbox) precede the resume subcommand.
        resume = ["resume", session_id] if session_id else []
        return [settings["command"], "exec", *args, *resume, "--skip-git-repo-check", "--json", "-o", str(run_dir / "last-message.txt"), "-"]
    if disable_memory:
        args.append("--safe-mode")
    if instructions.strip():
        args.extend(["--append-system-prompt", instructions])
    resume = ["--resume", session_id] if session_id else []
    return [settings["command"], "--print", *args, *resume, "--output-format", "stream-json", "--verbose"]


def live_command(agent, settings, run_dir, resume, disable_memory):
    argv = command(agent, settings, run_dir, resume, disable_memory=disable_memory)
    if agent == "Claude Code":
        return [*argv, "--input-format", "stream-json", "--replay-user-messages"]
    if agent == "agy":
        return agy.acp_command(settings)
    args = argv[2:argv.index("--skip-git-repo-check")]
    if resume:
        args = args[:-2]
    server_args = []
    options = iter(args)
    for option in options:
        if option in ("-c", "--config", "--enable", "--disable"):
            server_args.extend((option, next(options)))
        elif option in ("--sandbox", "-s", "--model", "-m"):
            key = "sandbox_mode" if option in ("--sandbox", "-s") else "model"
            server_args.extend(("-c", key + "=" + json.dumps(next(options))))
        elif option.startswith(("--sandbox=", "--model=")):
            key, selected = option[2:].split("=", 1)
            server_args.extend(("-c", ("sandbox_mode" if key == "sandbox" else key) + "=" + json.dumps(selected)))
        elif option == "--strict-config":
            server_args.append(option)
        else:
            raise ValueError(f"Codex App Server 不支持配置参数 {option}；请核对 agents.Codex.args")
    return [argv[0], "app-server", "--listen", "stdio://", *server_args]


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


def parse_events(path, agent):
    events = json_events(path)
    if agent == "agy":
        return agy.parse_events(events, path.with_name("stderr.log"))
    session = None
    final = ""
    success = False
    problems = []
    denied = False
    for event in events:
        kind = event.get("type")
        if agent == "Codex":
            if kind == "thread.started":
                session = event.get("thread_id")
            if kind == "item.completed":
                item = event.get("item", {})
                if item.get("type") == "agent_message":
                    final = item.get("text", "")
            if kind == "turn.completed":
                success = True
            if kind in ("error", "turn.failed"):
                problems.append(str(event.get("error", event.get("message", kind))))
        else:
            session = event.get("session_id", session)
            if kind == "result":
                success = event.get("subtype") == "success" and not event.get("is_error", False)
                final = event.get("result", "")
                denied |= bool(event.get("permission_denials"))
                if not success:
                    problems.append(str(event.get("errors", event.get("subtype"))))
    return {"session_id": session, "answer": final, "protocol_success": success and not problems and not denied,
            "protocol_error": "; ".join(problems), "permission_denied": denied}


async def execute(config, run, store, *, register_turn=None):
    run_dir = Path(run["run_dir"])
    agent = run["agent"]
    settings = run["agent_settings"]
    if not agent_supported(agent):
        raise ValueError("agy 仅在 macOS 启用")
    prompt = (run_dir / "prompt.txt").read_text()
    images = run.get("images") or []
    if images and not register_turn:
        raise ImageError(image_capability_error(agent, settings, images) or f"{agent} 当前执行路径不支持图片输入")
    disable_memory = run.get("snapshot", {}).get("disable_memory", False)
    if register_turn and agent == "agy" and (instructions := task_instructions(run_dir)).strip():
        prompt = instructions + "\n\n--- 本次任务与评论 ---\n" + prompt
    if not register_turn and agent == "agy":
        prompt = agy.stdin(prompt, task_instructions(run_dir))
    resume = run.get("resume_session_id")
    argv = (live_command(agent, settings, run_dir, resume, disable_memory) if register_turn else
            command(agent, settings, run_dir, resume, disable_memory=disable_memory))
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
            turn = LiveTurn(agent, proc, stdout)
            register_turn(turn)
            await turn.run(prompt, run["workspace"], resume, settings, images=images)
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
        run.update(phase="running", pid=proc.pid, process_stamp=process_stamp(proc.pid), command=argv)
        store.put(run)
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
        except Exception:
            await stop()
            raise
        finally:
            run["exit_code"] = proc.returncode
            run.update(parse_events(run_dir / "events.jsonl", run["agent"]))
            last = run_dir / "last-message.txt"
            if run["agent"] == "Codex" and last.exists():
                run["answer"] = last.read_text()
            store.put(run)
    return run
