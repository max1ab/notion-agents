from __future__ import annotations

import asyncio
import base64
import json
import re
import uuid
from pathlib import Path
from typing import Any

from . import agy, pi
from .errors import has_progress_output
from .images import ImageError, image_label
from .permissions import (
    agy_should_set_auto_mode,
    claude_permission_args,
    codex_app_server_permission_args,
    codex_approval_policy,
    codex_exec_permission_args,
    resolve_permission_policy,
)

PROXY_VARIABLES = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
PROXY_VARIABLES |= {key.lower() for key in PROXY_VARIABLES}

_BENIGN_STEER_ERROR_RE = re.compile(r"no active turn|expected (?:active )?turn|turn id mismatch", re.I)


def task_instructions(run_dir: Path) -> str:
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


def text_content(text: str) -> list[dict[str, str]]:
    return [{"type": "text", "text": text}]


def read_image_bytes(image: dict) -> bytes:
    path = Path(image["path"])
    if not path.is_file():
        raise ImageError(f"{image_label(image)}缓存文件缺失：{path}")
    return path.read_bytes()


def codex_input(text: str, images=()) -> list[dict[str, str]]:
    items = [{"type": "text", "text": text}]
    for image in images:
        path = Path(image["path"])
        if not path.is_file():
            raise ImageError(f"{image_label(image)}缓存文件缺失：{path}")
        items.append({"type": "localImage", "path": str(path)})
    return items


def claude_content(text: str, images=()):
    if not images:
        return text
    blocks = [{"type": "text", "text": text}]
    for image in images:
        encoded = base64.b64encode(read_image_bytes(image)).decode("ascii")
        blocks.append({
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": image["media_type"],
                "data": encoded,
            },
        })
    return blocks


def acp_prompt(text: str, images=()) -> list[dict[str, str]]:
    blocks = [{"type": "text", "text": text}]
    for image in images:
        encoded = base64.b64encode(read_image_bytes(image)).decode("ascii")
        blocks.append({
            "type": "image",
            "data": encoded,
            "mimeType": image["media_type"],
        })
    return blocks


def _select_acp_allow_option(params: dict | None) -> str | None:
    options = (params or {}).get("options")
    if not isinstance(options, list):
        return None
    for preferred in ("allow_once", "allow_always"):
        for option in options:
            if (isinstance(option, dict) and option.get("kind") == preferred
                    and isinstance(option.get("optionId"), str) and option["optionId"]):
                return option["optionId"]
    return None


def _agent_section(agent_name: str) -> str:
    return f'[agents."{agent_name}"]' if " " in agent_name else f"[agents.{agent_name}]"


def _validate_standard_args_config(agent_name: str, settings: dict) -> None:
    if "args" in settings:
        raw_args = settings["args"]
        if not isinstance(raw_args, list) or not all(
                isinstance(item, str) and "\0" not in item for item in raw_args):
            raise ValueError(f"{agent_name} args 必须为字符串数组")
    if "disable_memory_args" in settings:
        disable_args = settings["disable_memory_args"]
        if (not isinstance(disable_args, list) or not disable_args
                or not all(isinstance(item, str) and item.strip() and "\0" not in item
                           for item in disable_args)):
            raise ValueError(
                f"{agent_name} disable_memory_args 必须为非空字符串数组；"
                "若该 Agent 本机未安装记忆插件请删除该字段"
            )


def _standard_disable_memory_args(agent_name: str, settings: dict) -> list[str]:
    if "disable_memory_args" not in settings or settings["disable_memory_args"] is None:
        return []
    raw = settings["disable_memory_args"]
    if (not isinstance(raw, list) or not raw
            or not all(isinstance(item, str) and item.strip() and "\0" not in item for item in raw)):
        section = _agent_section(agent_name)
        raise ValueError(
            f"{agent_name} 的 disable_memory_args 配置无效，必须为非空字符串数组；"
            f"请修正或删除 config.toml 的 {section}.disable_memory_args"
        )
    return list(raw)


def validate_agy(agent: dict) -> None:
    if "enabled" in agent and not isinstance(agent["enabled"], bool):
        raise ValueError("agy enabled 必须为布尔值")
    if "dangerously_skip_permissions" in agent:
        raise ValueError(
            'agy 不支持 dangerously_skip_permissions 字段；请改在 [agents.agy.permissions] 中设置 profile = "full_access" 或 "workspace_write"'
        )
    if "args" in agent:
        raise ValueError("agy 不支持自定义 args，请使用 [agents.agy.permissions] 配置权限")
    if "disable_memory_args" in agent:
        raise ValueError("agy 不支持自定义 disable_memory_args；未配置时默认无记忆并直接运行")
    proxies = agent.get("proxy_env", {})
    if not isinstance(proxies, dict) or not all(
            key in PROXY_VARIABLES and isinstance(value, str) and "\0" not in value
            for key, value in proxies.items()):
        raise ValueError("agy proxy_env 只接受 HTTP_PROXY、HTTPS_PROXY、ALL_PROXY、NO_PROXY 及其小写环境变量")


def codex_app_server_args(args, *, source_label: str = "agents.Codex.args") -> list[str]:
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


class ExecutorAdapter:
    """Lightweight unified interface encapsulating CLI/protocol differences per agent."""

    name: str = ""
    mention: str = ""
    aliases: tuple[str, ...] = ()
    supports_images: bool = True
    supports_oneshot_images: bool = False
    always_use_live_protocol: bool = False
    needs_instructions_on_resume: bool = False
    uses_jsonrpc_2: bool = False
    scrub_env_vars: tuple[str, ...] = ()
    stdin_close_grace_seconds: float | None = None
    stdin_close_timeout_error: str = ""

    def validate_config(self, settings: dict) -> None:
        _validate_standard_args_config(self.name, settings)

    def disable_memory_args(self, settings: dict) -> list[str]:
        return _standard_disable_memory_args(self.name, settings)

    def validate_disable_memory(self, settings: dict, *, live: bool = True) -> list[str]:
        return self.disable_memory_args(settings)

    def build_command(
        self,
        settings: dict,
        run_dir: Path,
        session_id: str | None = None,
        *,
        disable_memory: bool = False,
        policy: dict | None = None,
        restore_instructions: bool = False,
        session_file: str | None = None,
    ) -> list[str]:
        raise NotImplementedError

    def build_live_command(
        self,
        settings: dict,
        run_dir: Path,
        session_id: str | None = None,
        *,
        disable_memory: bool = False,
        policy: dict | None = None,
        restore_instructions: bool = False,
        session_file: str | None = None,
    ) -> list[str]:
        raise NotImplementedError

    def env_overrides(self, settings: dict | None) -> dict[str, str]:
        return {}

    def prepare_run_dir(self, run_dir: Path) -> None:
        pass

    def prepare_prompt(
        self,
        prompt: str,
        run_dir: Path,
        *,
        resume: str | None = None,
        restore_instructions: bool = False,
        live: bool = False,
    ) -> str:
        return prompt

    def resume_metadata(self, previous_run: dict) -> dict[str, Any]:
        return {}

    def validate_resume_state(self, run: dict) -> str | None:
        return None

    def finalize_answer(self, run: dict, run_dir: Path) -> None:
        pass

    def parse_events(self, events: list[dict], stderr_path: Path, *, malformed_events: int = 0) -> dict:
        raise NotImplementedError

    def read_progress_event(self, stream, event: dict, current_time: float) -> None:
        raise NotImplementedError

    def sanitize_log_message(self, message: dict) -> dict:
        return message

    def handle_server_request(self, turn, message: dict) -> None:
        pass

    def offer_steer(self, turn, text: str, before_send, resolve) -> str:
        raise NotImplementedError

    async def run_live(
        self,
        turn,
        prompt: str,
        cwd: str,
        resume: str | None,
        settings: dict,
        *,
        images=(),
        session_file: str | None = None,
    ) -> None:
        raise NotImplementedError


class CodexAdapter(ExecutorAdapter):
    name = "Codex"
    mention = "@codex"
    aliases = ("codex",)
    scrub_env_vars = ("CODEX_THREAD_ID", "CODEX_INTERNAL_ORIGINATOR_OVERRIDE")

    def validate_disable_memory(self, settings: dict, *, live: bool = True) -> list[str]:
        extra = self.disable_memory_args(settings)
        if extra and live:
            codex_app_server_args(extra, source_label="agents.Codex.disable_memory_args")
        return extra

    def build_command(
        self,
        settings: dict,
        run_dir: Path,
        session_id: str | None = None,
        *,
        disable_memory: bool = False,
        policy: dict | None = None,
        restore_instructions: bool = False,
        session_file: str | None = None,
    ) -> list[str]:
        effective_policy = policy or resolve_permission_policy(self.name, settings)
        args = [*codex_exec_permission_args(effective_policy), *settings.get("args", [])]
        if disable_memory:
            args.extend(self.disable_memory_args(settings))
        instructions = "" if session_id and not restore_instructions else task_instructions(run_dir)
        if instructions.strip():
            args.extend(["-c", "developer_instructions=" + json.dumps(instructions, ensure_ascii=False)])
        # exec-level options (including --sandbox) precede the resume subcommand.
        resume = ["resume", session_id] if session_id else []
        return [
            settings["command"],
            "exec",
            *args,
            *resume,
            "--skip-git-repo-check",
            "--json",
            "-o",
            str(run_dir / "last-message.txt"),
            "-",
        ]

    def build_live_command(
        self,
        settings: dict,
        run_dir: Path,
        session_id: str | None = None,
        *,
        disable_memory: bool = False,
        policy: dict | None = None,
        restore_instructions: bool = False,
        session_file: str | None = None,
    ) -> list[str]:
        effective_policy = policy or resolve_permission_policy(self.name, settings)
        server_args = [
            *codex_app_server_permission_args(effective_policy),
            *codex_app_server_args(list(settings.get("args", [])), source_label="agents.Codex.args"),
        ]
        if disable_memory:
            extra = self.disable_memory_args(settings)
            if extra:
                server_args.extend(codex_app_server_args(
                    extra,
                    source_label="agents.Codex.disable_memory_args",
                ))
        instructions = "" if session_id and not restore_instructions else task_instructions(run_dir)
        if instructions.strip():
            server_args.extend(["-c", "developer_instructions=" + json.dumps(instructions, ensure_ascii=False)])
        return [settings["command"], "app-server", "--listen", "stdio://", *server_args]

    def prepare_run_dir(self, run_dir: Path) -> None:
        stale_last = run_dir / "last-message.txt"
        if stale_last.exists():
            try:
                stale_last.unlink()
            except OSError:
                pass

    def finalize_answer(self, run: dict, run_dir: Path) -> None:
        last = run_dir / "last-message.txt"
        if last.is_file():
            last_text = last.read_text()
            if last_text.strip() or not run.get("answer"):
                run["answer"] = last_text

    def parse_events(self, events: list[dict], stderr_path: Path, *, malformed_events: int = 0) -> dict:
        session = None
        final = ""
        success = False
        clean_error_boundary = False
        problems = []
        transient_problems = []
        error_events = []
        transient_error_events = []
        side_effects = False
        progress_seen = False
        for event in events:
            kind = event.get("type")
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
        if not success and transient_problems and not problems:
            problems.extend(transient_problems)
            error_events.extend(transient_error_events)
        progress_seen |= has_progress_output(final)
        protocol_success = success and not problems
        replay_safe = (
            not protocol_success
            and clean_error_boundary
            and not side_effects
            and not final.strip()
            and malformed_events == 0
        )
        return {
            "session_id": session,
            "answer": final,
            "protocol_success": protocol_success,
            "protocol_error": "; ".join(problems),
            "permission_denied": False,
            "side_effects_observed": side_effects,
            "progress_seen": progress_seen,
            "error_events": error_events,
            "malformed_events": malformed_events,
            "replay_safe": replay_safe,
        }

    def read_progress_event(self, stream, event: dict, current_time: float) -> None:
        # The App Server bridge normalizes completed messages to the exec format.
        if event.get("type") == "item.completed":
            item = event.get("item") or {}
            if item.get("type") == "agent_message":
                stream.read_text(item.get("text"), True, current_time)

    def handle_server_request(self, turn, message: dict) -> None:
        if "id" not in message:
            return
        method = message["method"]
        response = {"id": message["id"]}
        tool_approval = turn.policy.get("tool_approval", "deny")
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            response["result"] = {"decision": "decline"}
            turn._log_permission_decision(
                method,
                category="tool_approval",
                decision="deny",
                reason=f"Codex unattended policy tool_approval={tool_approval}",
            )
        elif method == "item/permissions/requestApproval":
            response["result"] = {"permissions": {}, "scope": "turn"}
            turn._log_permission_decision(
                method,
                category="dynamic_permissions",
                decision="decline",
                reason="unattended worker declines dynamic permission profile requests",
            )
        elif method == "item/tool/requestUserInput":
            response["result"] = {"answers": {}}
            turn._log_permission_decision(
                method,
                category="user_input",
                decision="decline",
                reason="unattended worker cannot answer interactive user input",
            )
        elif method == "mcpServer/elicitation/request":
            response["result"] = {"action": "decline"}
            turn._log_permission_decision(
                method,
                category="elicitation",
                decision="decline",
                reason="unattended worker declines interactive elicitation",
            )
        if "result" not in response:
            response["error"] = {"code": -32601, "message": "Not supported by the unattended worker"}
            turn._log_permission_decision(
                method,
                category="unknown",
                decision="unsupported",
                reason="unrecognized server request method",
            )
        turn.send(response)

    def offer_steer(self, turn, text: str, before_send, resolve) -> str:
        if turn.finished or turn.primary_done or turn.process.returncode is not None:
            return "followup"
        if not turn.active or turn.inflight:
            return "pending"
        if turn.process.stdin.is_closing():
            return "followup"
        request = turn.identity()
        before_send(request)
        turn.inflight[request] = resolve
        try:
            turn.rpc("turn/steer", {"threadId": turn.session, "expectedTurnId": turn.turn,
                                    "input": text_content(text)}, request)
        except (OSError, RuntimeError):
            turn.resolve(request, "uncertain")
        return "sending"

    async def run_live(
        self,
        turn,
        prompt: str,
        cwd: str,
        resume: str | None,
        settings: dict,
        *,
        images=(),
        session_file: str | None = None,
    ) -> None:
        await turn.request("initialize", clientInfo={"name": "notion_agent_server", "version": "1"})
        turn.rpc("initialized")
        params = {"cwd": cwd, "approvalPolicy": codex_approval_policy(turn.policy)}
        if resume:
            params.update(threadId=resume, excludeTurns=True)
        else:
            params["threadSource"] = "exec"
        thread = (await turn.request("thread/resume" if resume else "thread/start", **params))["thread"]["id"]
        if resume and thread != resume:
            raise ValueError("Codex 未确认恢复指定会话")
        turn.session = thread
        turn.log({"type": "thread.started", "thread_id": thread})
        start = turn.identity()
        turn.rpc("turn/start", {"threadId": thread, "input": codex_input(prompt, images)}, start)
        while not turn.primary_done or turn.inflight:
            message = await turn.read()
            method, params = message.get("method"), message.get("params", {})
            request = message.get("id")
            if method:
                if "id" in message:
                    turn.server_request(message)
                elif params.get("threadId") == thread:
                    if method == "turn/started" and not turn.turn:
                        turn.turn = params["turn"]["id"]
                        turn.active = True
                    if method == "item/completed" and params.get("turnId") == turn.turn:
                        item = params["item"]
                        if item["type"] == "agentMessage":
                            turn.log({"type": "item.completed", "item": {"type": "agent_message", "text": item["text"]}})
                    elif method == "turn/completed" and params["turn"]["id"] == turn.turn:
                        turn_obj = params["turn"]
                        turn.primary_done = True
                        turn.log({"type": "turn.completed"} if turn_obj["status"] == "completed" else
                                 {"type": "turn.failed", "error": turn_obj.get("error") or turn_obj["status"]})
            elif request == start:
                if error := message.get("error"):
                    raise ValueError(f"turn/start: {error.get('message', '请求失败')}")
                turn_id = message["result"]["turn"]["id"]
                if turn.turn and turn.turn != turn_id:
                    raise ValueError("Codex 轮次 ID 不一致")
                turn.turn = turn_id
                turn.active = True
            elif request in turn.inflight:
                error = message.get("error")
                if error:
                    detail = str(error.get("message", ""))
                    ended = error.get("code") in (-32600, -32602) and re.search(
                        r"no active turn|expected (?:active )?turn|turn id mismatch", detail, re.I)
                    if ended:
                        turn.active = False
                    turn.resolve(request, "followup" if ended else "uncertain")
                else:
                    turn.resolve(request, "steered" if message.get("result", {}).get("turnId") == turn.turn else "uncertain")


class ClaudeCodeAdapter(ExecutorAdapter):
    name = "Claude Code"
    mention = "@claude"
    aliases = ("claude", "claude code")
    scrub_env_vars = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID")
    stdin_close_grace_seconds = 5.0
    stdin_close_timeout_error = "Claude Code 未在流关闭后退出，进程组已停止"

    def build_command(
        self,
        settings: dict,
        run_dir: Path,
        session_id: str | None = None,
        *,
        disable_memory: bool = False,
        policy: dict | None = None,
        restore_instructions: bool = False,
        session_file: str | None = None,
    ) -> list[str]:
        effective_policy = policy or resolve_permission_policy(self.name, settings)
        args = [*claude_permission_args(effective_policy), *settings.get("args", [])]
        if disable_memory:
            args.extend(self.disable_memory_args(settings))
        instructions = "" if session_id and not restore_instructions else task_instructions(run_dir)
        if instructions.strip():
            args.extend(["--append-system-prompt", instructions])
        resume = ["--resume", session_id] if session_id else []
        return [settings["command"], "--print", *args, *resume, "--output-format", "stream-json", "--verbose"]

    def build_live_command(
        self,
        settings: dict,
        run_dir: Path,
        session_id: str | None = None,
        *,
        disable_memory: bool = False,
        policy: dict | None = None,
        restore_instructions: bool = False,
        session_file: str | None = None,
    ) -> list[str]:
        argv = self.build_command(
            settings,
            run_dir,
            session_id,
            disable_memory=disable_memory,
            policy=policy,
            restore_instructions=restore_instructions,
            session_file=session_file,
        )
        return [*argv, "--input-format", "stream-json", "--replay-user-messages"]

    def parse_events(self, events: list[dict], stderr_path: Path, *, malformed_events: int = 0) -> dict:
        session = None
        final = ""
        assistant_texts = []
        success = False
        result_seen = False
        clean_error_boundary = False
        problems = []
        error_events = []
        denied = False
        side_effects = False
        progress_seen = False
        for event in events:
            kind = event.get("type")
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
            and malformed_events == 0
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
            "malformed_events": malformed_events,
            "replay_safe": replay_safe,
        }

    def read_progress_event(self, stream, event: dict, current_time: float) -> None:
        if event.get("type") == "assistant" and not event.get("parent_tool_use_id"):
            message = event.get("message") or {}
            for block in message.get("content") or ():
                if isinstance(block, dict) and block.get("type") == "text":
                    stream.read_text(block.get("text"), True, current_time)

    def sanitize_log_message(self, message: dict) -> dict:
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

    def offer_steer(self, turn, text: str, before_send, resolve) -> str:
        if turn.finished or turn.primary_done or turn.process.returncode is not None:
            return "followup"
        if not turn.active:
            return "pending"
        if turn.process.stdin.is_closing():
            return "followup"
        request = str(uuid.uuid4())
        before_send(request)
        turn.inflight[request] = resolve
        try:
            turn.user(text, request)
        except (OSError, RuntimeError):
            turn.resolve(request, "uncertain")
        return "sending"

    async def run_live(
        self,
        turn,
        prompt: str,
        cwd: str,
        resume: str | None,
        settings: dict,
        *,
        images=(),
        session_file: str | None = None,
    ) -> None:
        turn.initial = str(uuid.uuid4())
        turn.user(claude_content(prompt, images), turn.initial)
        result_deadline = None
        while not turn.primary_done or turn.inflight:
            try:
                async with asyncio.timeout_at(result_deadline):
                    message = await turn.read()
            except (TimeoutError, EOFError):
                if not turn.primary_done:
                    raise
                break
            if message.get("type") == "system" and message.get("subtype") == "init":
                turn.session = message.get("session_id")
                if resume and turn.session != resume:
                    raise ValueError("Claude Code 未确认恢复指定会话")
                turn.active = bool(turn.session)
            if message.get("type") != "result":
                continue
            failed = message.get("is_error") or message.get("subtype") not in (None, "success")
            session = message.get("session_id")
            if session != turn.session and not (failed and session is None):
                continue
            if failed:
                turn.primary_done = True
                break
            answered = message.get("user_message_uuids") or [message.get("user_message_uuid")]
            first = not turn.primary_done
            if first:
                result_deadline = asyncio.get_running_loop().time() + turn.claude_result_grace_seconds()
            turn.primary_done = True
            for request in list(turn.inflight):
                if request in answered:
                    turn.resolve(request, "steered" if first and turn.initial in answered else
                                 "continued" if not first else "uncertain")


class AgyAdapter(ExecutorAdapter):
    name = "agy"
    mention = "@agy"
    aliases = ("agy",)
    uses_jsonrpc_2 = True

    def validate_config(self, settings: dict) -> None:
        validate_agy(settings)
        if "acp_model" in settings and (not isinstance(settings["acp_model"], str) or not settings["acp_model"].strip()):
            raise ValueError("agy acp_model 必须是非空字符串")

    def disable_memory_args(self, settings: dict) -> list[str]:
        if "disable_memory_args" not in settings or settings["disable_memory_args"] is None:
            return []
        raise ValueError("agy 不支持自定义 disable_memory_args；未配置时默认无记忆并直接运行")

    def build_command(
        self,
        settings: dict,
        run_dir: Path,
        session_id: str | None = None,
        *,
        disable_memory: bool = False,
        policy: dict | None = None,
        restore_instructions: bool = False,
        session_file: str | None = None,
    ) -> list[str]:
        effective_policy = policy or resolve_permission_policy(self.name, settings)
        if disable_memory:
            self.disable_memory_args(settings)
        return agy.command(settings, session_id, policy=effective_policy)

    def build_live_command(
        self,
        settings: dict,
        run_dir: Path,
        session_id: str | None = None,
        *,
        disable_memory: bool = False,
        policy: dict | None = None,
        restore_instructions: bool = False,
        session_file: str | None = None,
    ) -> list[str]:
        effective_policy = policy or resolve_permission_policy(self.name, settings)
        if disable_memory:
            self.disable_memory_args(settings)
        return agy.acp_command(settings, policy=effective_policy)

    def env_overrides(self, settings: dict | None) -> dict[str, str]:
        if not settings:
            return {}
        return dict(settings.get("proxy_env", {}))

    def prepare_prompt(
        self,
        prompt: str,
        run_dir: Path,
        *,
        resume: str | None = None,
        restore_instructions: bool = False,
        live: bool = False,
    ) -> str:
        instructions = "" if resume and not restore_instructions else task_instructions(run_dir)
        if not live:
            return agy.stdin(prompt, instructions)
        if instructions:
            return instructions + "\n\n--- 本次任务与评论 ---\n" + prompt
        return prompt

    def parse_events(self, events: list[dict], stderr_path: Path, *, malformed_events: int = 0) -> dict:
        return agy.parse_events(events, stderr_path, malformed_events=malformed_events)

    def read_progress_event(self, stream, event: dict, current_time: float) -> None:
        if event.get("event") == "step_update":
            update = event.get("step_update") or {}
            if update.get("step_type") == "agent_response":
                stream.read_text(update.get("text_delta"), update.get("state") == "DONE", current_time)
        elif event.get("method") == "session/update":
            update = (event.get("params") or {}).get("update") or {}
            kind = update.get("sessionUpdate")
            if kind == "agent_message_chunk":
                stream.read_text((update.get("content") or {}).get("text"), False, current_time)
            elif kind == "tool_call":
                stream.read_text("", True, current_time)

    def handle_server_request(self, turn, message: dict) -> None:
        if "id" not in message:
            return
        method = message["method"]
        response = {"id": message["id"], "jsonrpc": "2.0"}
        tool_approval = turn.policy.get("tool_approval", "deny")
        if method == "session/request_permission":
            if tool_approval == "auto_approve":
                option_id = _select_acp_allow_option(message.get("params"))
                if option_id:
                    response["result"] = {"outcome": {"outcome": "selected", "optionId": option_id}}
                    turn._log_permission_decision(
                        method,
                        category="tool_approval",
                        decision="allow",
                        reason="policy tool_approval=auto_approve",
                        option_id=option_id,
                    )
                else:
                    turn.denied = True
                    turn._log_permission_decision(
                        method,
                        category="tool_approval",
                        decision="deny",
                        reason="no allow option offered in permission request",
                    )
                    turn.log({"event": "step_update", "step_update": {"step_type": "tool", "state": "ERROR",
                              "error": {"type": "PERMISSION_DENIED"}}})
                    response["result"] = {"outcome": {"outcome": "cancelled"}}
            else:
                turn.denied = True
                turn._log_permission_decision(
                    method,
                    category="tool_approval",
                    decision="deny",
                    reason=f"policy tool_approval={tool_approval}",
                )
                turn.log({"event": "step_update", "step_update": {"step_type": "tool", "state": "ERROR",
                          "error": {"type": "PERMISSION_DENIED"}}})
                response["result"] = {"outcome": {"outcome": "cancelled"}}
        elif method == "elicitation/create":
            response["result"] = {"action": "decline"}
            turn._log_permission_decision(
                method,
                category="elicitation",
                decision="decline",
                reason="unattended worker declines interactive elicitation",
            )
        if "result" not in response:
            response["error"] = {"code": -32601, "message": "Not supported by the unattended worker"}
            turn._log_permission_decision(
                method,
                category="unknown",
                decision="unsupported",
                reason="unrecognized server request method",
            )
        turn.send(response)

    def offer_steer(self, turn, text: str, before_send, resolve) -> str:
        if turn.finished or turn.primary_done or turn.process.returncode is not None:
            return "followup"
        if not turn.active or turn.inflight:
            return "pending"
        if turn.process.stdin.is_closing():
            return "followup"
        request = turn.identity()
        before_send(request)
        turn.inflight[request] = resolve
        try:
            turn.rpc("session/prompt", {"sessionId": turn.session, "prompt": text_content(text)}, request)
        except (OSError, RuntimeError):
            turn.resolve(request, "uncertain")
        return "sending"

    async def run_live(
        self,
        turn,
        prompt: str,
        cwd: str,
        resume: str | None,
        settings: dict,
        *,
        images=(),
        session_file: str | None = None,
    ) -> None:
        init = await turn.request("initialize", protocolVersion=1, clientCapabilities={},
                                  clientInfo={"name": "notion-agent-server", "version": "1"})
        if images:
            caps = ((init or {}).get("agentCapabilities") or {}).get("promptCapabilities") or {}
            if caps.get("image") is not True:
                raise ImageError("agy ACP 未声明图片输入能力")
        params = {"cwd": cwd, "mcpServers": []}
        if resume:
            params["sessionId"] = resume
        info = await turn.request("session/resume" if resume else "session/new", **params)
        turn.session = info.get("sessionId", resume)
        if not turn.session or (resume and turn.session != resume):
            raise ValueError("agy 未确认指定会话")
        turn.log({"event": "init", "conversation_id": turn.session})
        if agy_should_set_auto_mode(turn.policy) and any(
            mode["id"] == "auto" for mode in (info.get("modes") or {}).get("availableModes", [])
        ):
            await turn.request("session/set_mode", sessionId=turn.session, modeId="auto")
        if model := settings.get("acp_model"):
            await turn.request("session/set_model", sessionId=turn.session, modelId=model)
        turn.initial = turn.identity()
        turn.rpc("session/prompt", {"sessionId": turn.session, "prompt": acp_prompt(prompt, images)}, turn.initial)
        turn.active = True
        native_followup = False
        while True:
            message = await turn.read()
            request, method = message.get("id"), message.get("method")
            if method:
                turn.server_request(message)
                update = message.get("params") or {}
                if method == "session/update" and update.get("sessionId") == turn.session:
                    update = update.get("update") or {}
                    if update.get("sessionUpdate") == "agent_message_chunk":
                        turn.answer.append((update.get("content") or {}).get("text") or "")
            elif request == turn.initial or request in turn.inflight:
                result = message.get("result") or {}
                error = message.get("error")
                if request != turn.initial:
                    turn.resolve(request, "uncertain")
                    continue
                if turn.inflight:
                    next_request, callback = turn.inflight.popitem()
                    if error or result != {"stopReason": "end_turn"}:
                        previous_answer = "".join(turn.answer).strip()
                        completed = not error and result.get("stopReason") == "end_turn" and bool(previous_answer)
                        if completed:
                            turn.log({"event": "previous_turn_answer", "response": previous_answer})
                        turn.resolve_handoffs("steered" if completed else "uncertain")
                        turn.answer.clear()
                        native_followup = True
                        turn.primary_done = True
                    turn.handed_off.append((next_request, callback))
                    turn.initial = next_request
                    continue
                turn.primary_done = True
                break
        answer = "".join(turn.answer)
        success = result.get("stopReason") == "end_turn" and not error and bool(answer.strip())
        turn.resolve_handoffs(("continued" if native_followup else "steered") if success else "uncertain")
        result_payload = {
            "conversation_id": turn.session,
            "response": answer,
            "status": "SUCCESS" if success else "FAILED",
            "denied_actions": turn.denied,
            "error": (error or {}).get("message") or (None if success else "ACP 未返回有效的最终回答"),
        }
        if isinstance(error, dict):
            result_payload["error_detail"] = error
        turn.log({"event": "result", "result": result_payload})


class PiAdapter(ExecutorAdapter):
    name = "pi"
    mention = "@pi"
    aliases = ("pi",)
    supports_images = True
    supports_oneshot_images = True
    always_use_live_protocol = True
    needs_instructions_on_resume = True
    scrub_env_vars = pi.SCRUB_ENV_VARS
    stdin_close_grace_seconds = 10.0
    stdin_close_timeout_error = "pi 未在流关闭后退出，进程组已停止"

    def validate_config(self, settings: dict) -> None:
        super().validate_config(settings)
        if "args" in settings:
            pi.validate_args(list(settings["args"]), source_label="agents.pi.args")
        if "disable_memory_args" in settings and settings["disable_memory_args"] is not None:
            pi.validate_args(list(settings["disable_memory_args"]), source_label="agents.pi.disable_memory_args")

    def validate_disable_memory(self, settings: dict, *, live: bool = True) -> list[str]:
        extra = self.disable_memory_args(settings)
        if extra:
            pi.validate_args(extra, source_label="agents.pi.disable_memory_args")
        return extra

    def build_command(
        self,
        settings: dict,
        run_dir: Path,
        session_id: str | None = None,
        *,
        disable_memory: bool = False,
        policy: dict | None = None,
        restore_instructions: bool = False,
        session_file: str | None = None,
    ) -> list[str]:
        return self.build_live_command(
            settings,
            run_dir,
            session_id,
            disable_memory=disable_memory,
            policy=policy,
            restore_instructions=restore_instructions,
            session_file=session_file,
        )

    def build_live_command(
        self,
        settings: dict,
        run_dir: Path,
        session_id: str | None = None,
        *,
        disable_memory: bool = False,
        policy: dict | None = None,
        restore_instructions: bool = False,
        session_file: str | None = None,
    ) -> list[str]:
        effective_policy = policy or resolve_permission_policy(self.name, settings)
        extra_args = self.disable_memory_args(settings) if disable_memory else []
        if session_id and not session_file:
            raise ValueError("pi 会话无法恢复：缺少原会话文件路径")
        instructions = task_instructions(run_dir)
        return pi.build_rpc_command(
            settings,
            run_dir,
            instructions=instructions,
            extra_args=extra_args,
            policy=effective_policy,
            session_file=session_file if session_id else None,
        )

    def resume_metadata(self, previous_run: dict) -> dict[str, Any]:
        session_file = previous_run.get("session_file") or previous_run.get("resume_session_file")
        return {"resume_session_file": session_file} if session_file else {}

    def validate_resume_state(self, run: dict) -> str | None:
        if not run.get("resume_session_id"):
            return None
        session_file = run.get("resume_session_file")
        if not isinstance(session_file, str) or not session_file.strip():
            return "pi 会话无法恢复：原会话文件路径缺失"
        if not Path(session_file).is_file():
            return "pi 会话无法恢复：原会话文件缺失或不可读"
        return None

    def parse_events(self, events: list[dict], stderr_path: Path, *, malformed_events: int = 0) -> dict:
        return pi.parse_events(events, stderr_path, malformed_events=malformed_events)

    def read_progress_event(self, stream, event: dict, current_time: float) -> None:
        kind = event.get("type")
        if kind == "message_start":
            msg = event.get("message") or {}
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                stream._pi_saw_delta = False
        elif kind == "message_update":
            ame = event.get("assistantMessageEvent") or {}
            if not isinstance(ame, dict):
                return
            ame_type = ame.get("type")
            if ame_type == "text_delta":
                stream._pi_saw_delta = True
                stream.read_text(ame.get("delta"), False, current_time)
            elif ame_type == "text_end":
                stream.read_text("", True, current_time)
        elif kind == "tool_execution_start":
            stream.read_text("", True, current_time)
        elif kind == "message_end":
            msg = event.get("message") or {}
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                if getattr(stream, "_pi_saw_delta", False):
                    stream.read_text("", True, current_time)
                else:
                    content = msg.get("content")
                    if isinstance(content, str):
                        stream.read_text(content, True, current_time)
                    elif isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "text":
                                stream.read_text(block.get("text"), True, current_time)
                stream._pi_saw_delta = False

    def sanitize_log_message(self, message: dict) -> dict:
        return pi.sanitize_log_message(message)

    def handle_server_request(self, turn, message: dict) -> None:
        if message.get("type") != "extension_ui_request":
            return
        method = message.get("method")
        req_id = message.get("id")
        if method in pi.DIALOG_UI_METHODS and req_id is not None:
            turn.send({"type": "extension_ui_response", "id": req_id, "cancelled": True})
            turn._log_permission_decision(
                f"extension_ui_request/{method}",
                category="extension_ui",
                decision="decline",
                reason="unattended worker cancels interactive extension UI dialog",
            )

    def offer_steer(self, turn, text: str, before_send, resolve) -> str:
        if turn.finished or turn.primary_done or turn.process.returncode is not None:
            return "followup"
        if not turn.active or turn.inflight:
            return "pending"
        if turn.process.stdin.is_closing():
            return "followup"
        request = f"steer-{turn.identity()}"
        before_send(request)
        turn.inflight[request] = resolve
        try:
            turn.send({
                "id": request,
                "type": "prompt",
                "message": pi.format_steer_message(text),
                "streamingBehavior": "steer",
            })
        except (OSError, RuntimeError):
            turn.resolve(request, "uncertain")
        return "sending"

    async def _rpc_request(self, turn, command_type: str, payload: dict | None = None, *, id_prefix: str = "req") -> dict:
        req_id = f"{id_prefix}-{turn.identity()}"
        message = {"id": req_id, "type": command_type}
        if payload:
            message.update(payload)
        turn.send(message)
        while True:
            incoming = await turn.read()
            if incoming.get("type") == "extension_ui_request":
                self.handle_server_request(turn, incoming)
                continue
            if incoming.get("type") == "response" and incoming.get("id") == req_id:
                return incoming

    async def run_live(
        self,
        turn,
        prompt: str,
        cwd: str,
        resume: str | None,
        settings: dict,
        *,
        images=(),
        session_file: str | None = None,
    ) -> None:
        state_resp = await self._rpc_request(turn, "get_state", id_prefix="state")
        if state_resp.get("success") is not True:
            raise ValueError(f"pi get_state 失败：{state_resp.get('error') or '未知错误'}")
        state = state_resp.get("data") or {}
        state_session_id = state.get("sessionId")
        state_session_file = state.get("sessionFile")
        message_count = state.get("messageCount", 0)
        model_info = state.get("model")

        if not isinstance(state_session_id, str) or not state_session_id.strip():
            turn.log({"type": "notion_pi_error", "error": "pi 未返回有效的会话 ID"})
            raise ValueError("pi 未返回有效的会话 ID")
        if not isinstance(state_session_file, str) or not state_session_file.strip():
            if resume:
                turn.log({
                    "type": "notion_pi_session_mismatch",
                    "expected": session_file,
                    "actual": state_session_file,
                    "error": "pi 未确认恢复指定会话：缺少会话文件路径",
                })
                raise ValueError("pi 未确认恢复指定会话：缺少会话文件路径")
            turn.log({"type": "notion_pi_error", "error": "pi 未返回有效的会话文件路径"})
            raise ValueError("pi 未返回有效的会话文件路径")

        if resume:
            if state_session_id != resume:
                turn.log({
                    "type": "notion_pi_session_mismatch",
                    "expected": resume,
                    "actual": state_session_id,
                    "error": "pi 未确认恢复指定会话",
                })
                raise ValueError("pi 未确认恢复指定会话")
            if not (isinstance(message_count, int) and message_count > 0):
                turn.log({
                    "type": "notion_pi_session_mismatch",
                    "expected": resume,
                    "actual": state_session_id,
                    "error": "pi 会话无法恢复：原会话消息为空，疑似新建空会话",
                })
                raise ValueError("pi 会话无法恢复：原会话消息为空，疑似新建空会话")
            if not session_file or Path(state_session_file).expanduser().resolve() != Path(session_file).expanduser().resolve():
                turn.log({
                    "type": "notion_pi_session_mismatch",
                    "expected": session_file,
                    "actual": state_session_file,
                    "error": "pi 未确认恢复指定会话：会话文件路径不一致",
                })
                raise ValueError("pi 未确认恢复指定会话：会话文件路径不一致")

        if images and isinstance(model_info, dict):
            supported_inputs = model_info.get("input")
            if isinstance(supported_inputs, list) and "image" not in supported_inputs:
                raise ImageError(f"pi 当前模型未声明图片输入能力（{model_info.get('id') or '未知模型'}）")

        turn.session = state_session_id
        turn.session_file = state_session_file
        session_committed = bool(resume)
        if session_committed:
            turn.log({
                "type": "notion_pi_session",
                "session_id": turn.session,
                "session_file": turn.session_file,
            })

        encoded_images = pi.encode_images(images)
        prompt_id = f"prompt-{turn.identity()}"
        prompt_cmd: dict[str, Any] = {
            "id": prompt_id,
            "type": "prompt",
            "message": pi.format_prompt_message(prompt),
        }
        if encoded_images:
            prompt_cmd["images"] = encoded_images
        turn.initial = prompt_id
        turn.send(prompt_cmd)

        primary_accepted = False
        primary_rejected = False
        waiting_for_settle = True
        queued_steers: list[tuple[str, Any]] = []
        continued_steers: list[tuple[str, Any]] = []
        settled_steers: list[tuple[str, Any, str]] = []
        steering_queue_remaining: list[str] = []
        follow_up_queue_remaining: list[str] = []
        last_stop_reason = None
        saw_assistant_end = False

        while waiting_for_settle or turn.inflight:
            message = await turn.read()
            msg_type = message.get("type")
            if msg_type == "extension_ui_request":
                self.handle_server_request(turn, message)
                continue
            if msg_type == "response":
                req_id = message.get("id")
                if req_id == prompt_id:
                    if message.get("success") is not True:
                        primary_rejected = True
                        waiting_for_settle = False
                        turn.primary_done = True
                        turn.active = False
                        break
                    disposition = (message.get("data") or {}).get("disposition")
                    if disposition == "handled":
                        primary_rejected = True
                        turn.log({
                            "type": "notion_pi_error",
                            "error": "pi 将主提示词当作命令消费（disposition=handled），未启动模型执行",
                        })
                        waiting_for_settle = False
                        turn.primary_done = True
                        turn.active = False
                        break
                    if disposition != "started":
                        primary_rejected = True
                        turn.log({
                            "type": "notion_pi_error",
                            "error": f"pi 主提示词返回了非预期的处置状态（disposition={disposition or 'missing'}）",
                        })
                        waiting_for_settle = False
                        turn.primary_done = True
                        turn.active = False
                        break
                    primary_accepted = True
                    turn.active = True
                    if not session_committed:
                        session_committed = True
                        turn.log({
                            "type": "notion_pi_session",
                            "session_id": turn.session,
                            "session_file": turn.session_file,
                        })
                elif req_id in turn.inflight:
                    if message.get("success") is not True:
                        turn.resolve(req_id, "followup")
                        continue
                    disposition = (message.get("data") or {}).get("disposition")
                    if disposition == "queued":
                        callback = turn.inflight.pop(req_id)
                        queued_steers.append((req_id, callback))
                        turn.handed_off.append((req_id, callback))
                        last_stop_reason = None
                    elif disposition == "started":
                        callback = turn.inflight.pop(req_id)
                        continued_steers.append((req_id, callback))
                        turn.handed_off.append((req_id, callback))
                        last_stop_reason = None
                        waiting_for_settle = True
                        turn.primary_done = True
                    else:
                        turn.resolve(req_id, "uncertain")
            elif msg_type == "agent_start":
                if not turn.primary_done:
                    turn.active = True
            elif msg_type == "turn_start":
                if saw_assistant_end:
                    last_stop_reason = None
            elif msg_type == "message_start":
                inner = message.get("message") or {}
                if isinstance(inner, dict):
                    role = inner.get("role")
                    if role == "assistant" or (role == "user" and saw_assistant_end):
                        last_stop_reason = None
            elif msg_type == "message_update":
                if saw_assistant_end:
                    last_stop_reason = None
            elif msg_type == "message_end":
                inner = message.get("message") or {}
                if isinstance(inner, dict):
                    role = inner.get("role")
                    if role == "user":
                        if not session_committed:
                            session_committed = True
                            turn.log({
                                "type": "notion_pi_session",
                                "session_id": turn.session,
                                "session_file": turn.session_file,
                            })
                        if saw_assistant_end:
                            last_stop_reason = None
                    elif role == "assistant":
                        last_stop_reason = inner.get("stopReason")
                        saw_assistant_end = True
            elif msg_type == "queue_update":
                new_steering = list(message.get("steering") or ())
                if len(new_steering) < len(steering_queue_remaining):
                    last_stop_reason = None
                steering_queue_remaining = new_steering
                follow_up_queue_remaining = list(message.get("followUp") or ())
            elif msg_type == "agent_settled":
                aborted = bool(message.get("aborted", False))
                turn.primary_done = True
                turn.active = False
                waiting_for_settle = False
                queue_empty = not steering_queue_remaining and not follow_up_queue_remaining
                settled_ok = (not aborted) and (last_stop_reason == "stop") and queue_empty
                if queued_steers:
                    if settled_ok and not turn.inflight:
                        for req_id, callback in queued_steers:
                            settled_steers.append((req_id, callback, "steered"))
                    else:
                        status = "steered" if settled_ok else "uncertain"
                        for req_id, callback in queued_steers:
                            turn.handed_off = [pair for pair in turn.handed_off if pair[0] != req_id]
                            turn.log({"notion_steer": status, "request_id": req_id})
                            callback(status)
                    queued_steers.clear()
                if continued_steers:
                    if settled_ok and not turn.inflight:
                        for req_id, callback in continued_steers:
                            settled_steers.append((req_id, callback, "continued"))
                    else:
                        status = "continued" if settled_ok else "uncertain"
                        for req_id, callback in continued_steers:
                            turn.handed_off = [pair for pair in turn.handed_off if pair[0] != req_id]
                            turn.log({"notion_steer": status, "request_id": req_id})
                            callback(status)
                    continued_steers.clear()

        if not primary_rejected and (session_committed or primary_accepted):
            try:
                final_resp = await self._rpc_request(turn, "get_state", id_prefix="verify")
            except EOFError:
                turn.log({
                    "type": "notion_pi_error",
                    "error": "pi 在结束前会话复核阶段提前关闭连接",
                })
                raise ValueError("pi 在结束前会话复核阶段提前关闭连接") from None
            if not isinstance(final_resp, dict) or final_resp.get("success") is not True:
                detail = (final_resp.get("error") if isinstance(final_resp, dict) else None) or "未知错误"
                turn.log({
                    "type": "notion_pi_error",
                    "error": f"pi 结束前会话复核失败：{detail}",
                })
                raise ValueError(f"pi 结束前会话复核失败：{detail}")
            final_state = final_resp.get("data") or {}
            final_sid = final_state.get("sessionId")
            final_sfile = final_state.get("sessionFile")
            if final_sid != turn.session:
                turn.log({
                    "type": "notion_pi_session_mismatch",
                    "expected": turn.session,
                    "actual": final_sid,
                    "error": "pi 会话 ID 在执行期间发生变化",
                })
                raise ValueError("pi 会话 ID 在执行期间发生变化")
            if (not isinstance(final_sfile, str) or not final_sfile.strip()
                    or Path(final_sfile).expanduser().resolve() != Path(turn.session_file).expanduser().resolve()):
                turn.log({
                    "type": "notion_pi_session_mismatch",
                    "expected": turn.session_file,
                    "actual": final_sfile,
                    "error": "pi 会话文件路径在执行期间发生变化或缺失",
                })
                raise ValueError("pi 会话文件路径在执行期间发生变化或缺失")
            pending_count = final_state.get("pendingMessageCount", 0)
            has_pending = (
                (isinstance(pending_count, int) and not isinstance(pending_count, bool) and pending_count > 0)
                or bool(steering_queue_remaining)
                or bool(follow_up_queue_remaining)
            )
            if has_pending:
                count = (
                    pending_count
                    if (isinstance(pending_count, int) and not isinstance(pending_count, bool) and pending_count > 0)
                    else (len(steering_queue_remaining) + len(follow_up_queue_remaining))
                )
                msg = f"pi 结束时仍有未消费的排队指令（pendingMessageCount={count}）"
                turn.log({"type": "notion_pi_error", "error": msg})
                raise ValueError(msg)

        if not primary_rejected and not primary_accepted:
            turn.log({
                "type": "notion_pi_error",
                "error": "pi 未返回主 prompt 命令的确认回执",
            })
            raise ValueError("pi 未返回主 prompt 命令的确认回执")

        for req_id, callback, status in settled_steers:
            turn.handed_off = [pair for pair in turn.handed_off if pair[0] != req_id]
            turn.log({"notion_steer": status, "request_id": req_id})
            callback(status)
        settled_steers.clear()


_EXECUTORS: dict[str, ExecutorAdapter] = {
    adapter.name: adapter
    for adapter in (
        CodexAdapter(),
        ClaudeCodeAdapter(),
        AgyAdapter(),
        PiAdapter(),
    )
}


def executor_names() -> tuple[str, ...]:
    return tuple(_EXECUTORS.keys())


def all_executors() -> tuple[ExecutorAdapter, ...]:
    return tuple(_EXECUTORS.values())


def find_executor(agent_name: str | None) -> ExecutorAdapter | None:
    if not isinstance(agent_name, str):
        return None
    return _EXECUTORS.get(agent_name)


def get_executor(agent_name: str | None) -> ExecutorAdapter:
    adapter = find_executor(agent_name)
    if adapter is None:
        raise ValueError(f"未知执行器：{agent_name}")
    return adapter


def agent_aliases() -> dict[str, str]:
    aliases: dict[str, str] = {}
    for adapter in _EXECUTORS.values():
        for alias in adapter.aliases:
            aliases[alias] = adapter.name
    return aliases


def agent_alias_pattern() -> str:
    parts = []
    for adapter in _EXECUTORS.values():
        for alias in sorted(adapter.aliases, key=len, reverse=True):
            escaped = re.escape(alias).replace(r"\ ", r"[ \t]+")
            parts.append(escaped)
    return "|".join(parts)


def mention_hint(agent_name: str | None) -> str:
    adapter = find_executor(agent_name)
    return adapter.mention if adapter is not None else "@ Agent"


def all_scrub_env_vars() -> tuple[str, ...]:
    seen: list[str] = []
    for adapter in _EXECUTORS.values():
        for key in adapter.scrub_env_vars:
            if key not in seen:
                seen.append(key)
    return tuple(seen)
