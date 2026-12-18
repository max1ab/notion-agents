from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .permissions import resolve_permission_policy, validate_global_permissions


AGENT_NAMES = ("Codex", "Claude Code", "agy")
PROXY_VARIABLES = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
PROXY_VARIABLES |= {key.lower() for key in PROXY_VARIABLES}


def validate_agy(agent):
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


def read_env(path: Path) -> dict[str, str]:
    """Read single-line dotenv assignments without executing or exporting them."""
    if not path.exists():
        return {}
    values = {}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, raw = line.partition("=")
        key = key.strip()
        if not separator or not key.isidentifier():
            raise ValueError(f"{path.name} 第 {number} 行格式错误，应为 KEY=value")
        try:
            parts = shlex.split(raw, comments=True)
        except ValueError:
            raise ValueError(f"{path.name} 第 {number} 行引号未闭合") from None
        if len(parts) > 1:
            raise ValueError(f"{path.name} 第 {number} 行含空格的值需要引号")
        values[key] = parts[0] if parts else ""
    return values


@dataclass
class Config:
    path: Path
    machine_id: str
    data_source_id: str
    state_dir: Path
    poll_seconds: float
    timeout_seconds: float
    token_env: str
    token_file: Path | None
    agents: dict
    projects: dict
    comments: bool = True
    env_file: Path | None = None
    projects_data_source_id: str | None = None
    agent_guide_page_id: str | None = None
    execution_data_source_id: str | None = None
    parent_property: str | None = None
    image_cache_days: int = 30
    permissions: dict = field(default_factory=dict)

    def token(self):
        value = os.environ.get(self.token_env, "")
        if not value and self.env_file:
            value = read_env(self.env_file).get(self.token_env, "")
        if not value and self.token_file:
            if not self.token_file.is_file():
                raise ValueError(f"尚未配置 Notion 凭证文件：{self.token_file}")
            mode = self.token_file.stat().st_mode
            if stat.S_IMODE(mode) & 0o077:
                raise ValueError("凭证文件权限必须为 0600")
            value = self.token_file.read_text().strip()
        if not value:
            raise ValueError(f"缺少 Notion 凭证：在 .env 中填写 {self.token_env} 或设置同名环境变量")
        return value


def load(path: Path) -> Config:
    path = path.expanduser().resolve()
    data = tomllib.loads(path.read_text())
    def local(value):
        p = Path(value).expanduser()
        return (path.parent / p).resolve() if not p.is_absolute() else p.resolve()
    machine = data.get("machine_id") or socket.gethostname()
    if not machine.strip():
        raise ValueError("machine_id 不能为空")
    global_permissions = validate_global_permissions(data.get("permissions"))
    agents = data.get("agents", {})
    for name, agent in agents.items():
        if name not in AGENT_NAMES:
            raise ValueError(f"未知 Agent：{name}")
        binary = agent.get("command", "")
        if not Path(binary).is_absolute():
            raise ValueError(f"{name} command 必须是绝对路径")
        if "live_steer" in agent and not isinstance(agent["live_steer"], bool):
            raise ValueError(f"{name} live_steer 必须为布尔值")
        if "memory_mcp_servers" in agent:
            section = f'[agents."{name}"]' if " " in name else f"[agents.{name}]"
            raise ValueError(
                f"{name} 的 memory_mcp_servers 已移除；请在 {section} 中改用 disable_memory_args "
                '显式配置禁用记忆参数（例如 ["--disable", "plugins", "--disable", "hooks", "--disable", "memories", '
                '"-c", "mcp_servers.<服务名>.enabled=false"]）'
            )
        if name == "agy":
            validate_agy(agent)
            if "acp_model" in agent and (not isinstance(agent["acp_model"], str) or not agent["acp_model"].strip()):
                raise ValueError("agy acp_model 必须是非空字符串")
        else:
            if "args" in agent:
                raw_args = agent["args"]
                if not isinstance(raw_args, list) or not all(
                        isinstance(item, str) and "\0" not in item for item in raw_args):
                    raise ValueError(f"{name} args 必须为字符串数组")
            if "disable_memory_args" in agent:
                disable_args = agent["disable_memory_args"]
                if (not isinstance(disable_args, list) or not disable_args
                        or not all(isinstance(item, str) and item.strip() and "\0" not in item
                                   for item in disable_args)):
                    raise ValueError(
                        f"{name} disable_memory_args 必须为非空字符串数组；"
                        "若该 Agent 本机未安装记忆插件请删除该字段"
                    )
        resolve_permission_policy(name, agent, global_permissions)
    projects = data.get("projects", {})
    for project in projects.values():
        project["path"] = str(local(project["path"]))
    poll = float(data.get("poll_seconds", 30))
    timeout = float(data.get("timeout_seconds", 3600))
    if poll < 1 or timeout < 1:
        raise ValueError("poll_seconds 和 timeout_seconds 必须至少为 1")
    image_cache_days = data.get("image_cache_days", 30)
    if type(image_cache_days) is not int or image_cache_days < 1:
        raise ValueError("image_cache_days 必须为正整数")
    return Config(path, machine, data["data_source_id"], local(data.get("state_dir", ".state")),
                  poll, timeout, data.get("token_env", "NOTION_TOKEN"),
                  local(data["token_file"]) if data.get("token_file") else None,
                  agents, projects, data.get("comments", True),
                  env_file=local(data.get("env_file", ".env")),
                  projects_data_source_id=data.get("projects_data_source_id") or None,
                  agent_guide_page_id=data.get("agent_guide_page_id") or None,
                  execution_data_source_id=data.get("execution_data_source_id") or None,
                  parent_property=data.get("parent_property") or None,
                  image_cache_days=image_cache_days,
                  permissions=global_permissions)


def save(data: dict, path: Path):
    """Small TOML writer for our config's strings, booleans, numbers and arrays."""
    lines = []
    def emit(table, parts):
        if parts:
            lines.append("[" + ".".join(json.dumps(p, ensure_ascii=False) for p in parts) + "]")
        for key, value in table.items():
            if not isinstance(value, dict):
                lines.append(f"{json.dumps(key, ensure_ascii=False)} = {json.dumps(value, ensure_ascii=False)}")
        for key, value in table.items():
            if isinstance(value, dict):
                lines.append("")
                emit(value, parts + [key])
    emit(data, [])
    temporary = path.with_suffix(".tmp")
    temporary.write_text("\n".join(lines) + "\n")
    temporary.chmod(0o600)
    temporary.replace(path)


def initial():
    return {"machine_id": socket.gethostname(),
            "data_source_id": "00000000-0000-0000-0000-000000000000",
            "projects_data_source_id": "",
            "state_dir": ".state", "image_cache_days": 30, "poll_seconds": 30, "timeout_seconds": 3600,
            "token_env": "NOTION_TOKEN", "env_file": ".env", "comments": True,
            "agents": {"Codex": {"command": shutil.which("codex") or "/usr/local/bin/codex",
                                   "args": ["--sandbox", "workspace-write"]},
                       "Claude Code": {"command": shutil.which("claude") or "/usr/local/bin/claude",
                                       "args": ["--permission-mode", "dontAsk"]}},
            "projects": {}}
