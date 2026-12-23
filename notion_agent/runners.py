from __future__ import annotations

import asyncio
import errno
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .config import NOTION_AGENT_CONFIG_ENV
from .executors import (
    all_scrub_env_vars,
    codex_app_server_args,
    get_executor,
    task_instructions,
)
from .images import ImageError, image_capability_error
from .live import LiveTurn
from .permissions import resolve_permission_policy
from .progress import (
    PROGRESS_ENV_VARS,
    PROGRESS_FILENAME,
    RUN_ATTEMPT_ENV,
    RUN_DIR_ENV,
    RUN_ID_ENV,
)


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


def disable_memory_args_for(agent_name, settings):
    return get_executor(agent_name).disable_memory_args(settings)


def command(
    agent_name,
    settings,
    run_dir,
    session_id=None,
    *,
    disable_memory=False,
    policy=None,
    restore_instructions=False,
    session_file=None,
):
    return get_executor(agent_name).build_command(
        settings,
        run_dir,
        session_id,
        disable_memory=disable_memory,
        policy=policy,
        restore_instructions=restore_instructions,
        session_file=session_file,
    )


def live_command(
    agent,
    settings,
    run_dir,
    resume,
    disable_memory,
    *,
    policy=None,
    restore_instructions=False,
    session_file=None,
):
    return get_executor(agent).build_live_command(
        settings,
        run_dir,
        resume,
        disable_memory=disable_memory,
        policy=policy,
        restore_instructions=restore_instructions,
        session_file=session_file,
    )


def ensure_cli_shim(state_dir: Path) -> Path:
    """Create a local notion-agent CLI shim under state_dir/bin pointing to this worker."""
    bin_dir = Path(state_dir).expanduser().resolve() / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    shim = bin_dir / "notion-agent"
    repo_root = str(Path(__file__).resolve().parent.parent)
    code = (
        f"import sys; sys.path.insert(0, {repo_root!r}); "
        "sys.argv[0] = 'notion-agent'; "
        "from notion_agent.cli import main; raise SystemExit(main())"
    )
    content = f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -P -c {shlex.quote(code)} \"$@\"\n"
    try:
        if (shim.is_file() and not shim.is_symlink()
                and shim.read_text(encoding="utf-8") == content
                and os.access(shim, os.X_OK)):
            return bin_dir
    except OSError:
        pass
    if shim.is_symlink():
        shim.unlink()
    fd, tmp_name = tempfile.mkstemp(prefix=".notion-agent.", suffix=".tmp", dir=bin_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp_path, 0o700)
        os.replace(tmp_path, shim)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return bin_dir


def child_environment(config, agent=None, settings=None, *, run=None):
    env = os.environ.copy()
    if agent is not None:
        env.update(get_executor(agent).env_overrides(settings))
    # New task sessions must not inherit the caller's conversation identity, board secret, or prior run progress env.
    for key in (
        config.token_env,
        "NOTION_API_TOKEN",
        *all_scrub_env_vars(),
        NOTION_AGENT_CONFIG_ENV,
        *PROGRESS_ENV_VARS,
    ):
        env.pop(key, None)
    # ntn-agent uses this path to load the same runtime config as the scheduler;
    # it reads the token itself and only passes it to the native ntn process.
    config_path = getattr(config, "path", None)
    if config_path:
        env[NOTION_AGENT_CONFIG_ENV] = str(config_path)
    if run is not None:
        run_dir = Path(run["run_dir"]).expanduser().resolve()
        env[RUN_DIR_ENV] = str(run_dir)
        env[RUN_ID_ENV] = str(run["id"])
        env[RUN_ATTEMPT_ENV] = str(int(run.get("execution_retry_attempts") or 0))
        state_dir = getattr(config, "state_dir", None)
        if state_dir:
            bin_dir = str(ensure_cli_shim(Path(state_dir)))
            existing_path = env.get("PATH", "")
            path_parts = existing_path.split(os.pathsep) if existing_path else []
            if not path_parts or path_parts[0] != bin_dir:
                env["PATH"] = f"{bin_dir}{os.pathsep}{existing_path}" if existing_path else bin_dir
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
                if event.get("notion_malformed_stdout"):
                    malformed += 1
                else:
                    events.append(event)
            else:
                malformed += 1
    return events, malformed


def parse_events(path, agent):
    executor = get_executor(agent)
    events, malformed = _read_json_events(path)
    return executor.parse_events(events, path.with_name("stderr.log"), malformed_events=malformed)


async def execute(config, run, store, *, register_turn=None, on_running=None):
    run_dir = Path(run["run_dir"])
    agent = run["agent"]
    executor = get_executor(agent)
    settings = run["agent_settings"]
    prompt = await asyncio.to_thread((run_dir / "prompt.txt").read_text)
    images = run.get("images") or []
    use_live = bool(register_turn) or executor.always_use_live_protocol
    if images and not use_live:
        raise ImageError(image_capability_error(agent, settings, images) or f"{agent} 当前执行路径不支持图片输入")
    disable_memory = run.get("snapshot", {}).get("disable_memory", False)
    policy = run.get("permission_policy")
    if not policy:
        policy = resolve_permission_policy(agent, settings, getattr(config, "permissions", None))
        run["permission_policy"] = policy
    resume = run.get("resume_session_id")
    session_file = run.get("resume_session_file")
    restore_instructions = run.get("restore_instructions", False)
    if resume_error := executor.validate_resume_state(run):
        raise ValueError(resume_error)
    prompt = executor.prepare_prompt(
        prompt,
        run_dir,
        resume=resume,
        restore_instructions=restore_instructions,
        live=use_live,
    )
    build_command = executor.build_live_command if use_live else executor.build_command
    argv = build_command(
        settings,
        run_dir,
        resume,
        disable_memory=disable_memory,
        policy=policy,
        restore_instructions=restore_instructions,
        session_file=session_file,
    )
    executor.prepare_run_dir(run_dir)
    stale_progress = run_dir / PROGRESS_FILENAME
    if stale_progress.exists() or stale_progress.is_symlink():
        try:
            stale_progress.unlink()
        except OSError:
            pass
    spawn_env = child_environment(config, agent, settings, run=run)
    with (run_dir / "events.jsonl").open("w") as stdout, (run_dir / "stderr.log").open("w") as stderr:
        # Persist the uncertainty window before process creation. Recovery never starts it twice.
        run["phase"] = "spawning"
        store.put(run)
        spawning = asyncio.create_task(asyncio.create_subprocess_exec(
            *argv, cwd=run["workspace"], env=spawn_env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE if use_live else stdout,
            stderr=stderr, start_new_session=True, limit=64 * 1024 * 1024))
        cancelled_during_spawn = False

        async def drive():
            if not use_live:
                await proc.communicate(prompt.encode())
                return
            turn = LiveTurn(agent, proc, stdout, policy=policy)
            if register_turn is not None:
                register_turn(turn)
            await turn.run(
                prompt,
                run["workspace"],
                resume,
                settings,
                images=images,
                policy=policy,
                session_file=session_file,
            )
            proc.stdin.close()
            if executor.stdin_close_grace_seconds is not None:
                try:
                    await asyncio.wait_for(proc.communicate(), executor.stdin_close_grace_seconds)
                except TimeoutError:
                    await stop()
                    run["error"] = executor.stdin_close_timeout_error or f"{agent} 未在流关闭后退出，进程组已停止"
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
            await asyncio.to_thread(executor.finalize_answer, run, run_dir)
            if run.get("error"):
                # Timeout, service stop, or mid-stream EOF leaves execution state uncertain.
                run["replay_safe"] = False
            stderr.flush()
            store.put(run)
    return run
