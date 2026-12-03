from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path
from sys import platform


AGENT_NAMES = ("Codex", "Claude Code", "agy")
TRIGGER_SOURCES = ("body", "comments", "both")
PROXY_VARIABLES = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
PROXY_VARIABLES |= {key.lower() for key in PROXY_VARIABLES}
AGY_PLATFORMS = ("darwin", "win32")


def agent_supported(name):
    return name != "agy" or platform in AGY_PLATFORMS


def validate_agy(agent):
    if "enabled" in agent and not isinstance(agent["enabled"], bool):
        raise ValueError("agy enabled 必须为布尔值")
    if "args" in agent:
        raise ValueError("agy 不支持自定义 args，请使用 permissions 配置权限规则")
    permissions = agent.get("permissions", {})
    if not isinstance(permissions, dict) or not all(
            kind in {"allow", "ask", "deny"} and isinstance(rules, list)
            and all(isinstance(rule, str) and rule.strip() for rule in rules)
            for kind, rules in permissions.items()):
        raise ValueError("agy permissions 只接受 allow、ask、deny 字符串数组")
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
    max_parallel_projects: int = 2
    parent_property: str | None = None
    trigger_source: str = "both"
    projects_root: Path | None = None
    auto_create_project_dirs: bool = False
    claim_unassigned_projects: bool = False
    kinds_data_source_id: str | None = None
    kind_prompts_dir: Path | None = None
    sync_ide_projects: bool = False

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
    agents = data.get("agents", {})
    for name, agent in agents.items():
        if name not in AGENT_NAMES:
            raise ValueError(f"未知 Agent：{name}")
        binary = agent.get("command", "")
        if not Path(binary).is_absolute():
            raise ValueError(f"{name} command 必须是绝对路径")
        if "live_steer" in agent and not isinstance(agent["live_steer"], bool):
            raise ValueError(f"{name} live_steer 必须为布尔值")
        if name == "agy":
            validate_agy(agent)
            if "acp_model" in agent and (not isinstance(agent["acp_model"], str) or not agent["acp_model"].strip()):
                raise ValueError("agy acp_model 必须是非空字符串")
        if name == "Codex":
            servers = agent.get("memory_mcp_servers", [])
            if not isinstance(servers, list) or not all(
                    isinstance(server, str) and re.fullmatch(r"[A-Za-z0-9_-]+", server) for server in servers):
                raise ValueError("Codex memory_mcp_servers 必须为 MCP 服务名数组（字母、数字、下划线或连字符）")
    projects = data.get("projects", {})
    for project in projects.values():
        project["path"] = str(local(project["path"]))
    poll = float(data.get("poll_seconds", 30))
    timeout = float(data.get("timeout_seconds", 3600))
    if poll < 1 or timeout < 1:
        raise ValueError("poll_seconds 和 timeout_seconds 必须至少为 1")
    parallel = data.get("max_parallel_projects", 2)
    if type(parallel) is not int or parallel < 1:
        raise ValueError("max_parallel_projects 必须为正整数")
    trigger_source = data.get("trigger_source", "both")
    if trigger_source not in TRIGGER_SOURCES:
        raise ValueError("trigger_source 必须为 body、comments 或 both")
    raw_projects_root = data.get("projects_root")
    if raw_projects_root is not None and (
            not isinstance(raw_projects_root, str)
            or (raw_projects_root.strip() and not Path(raw_projects_root).expanduser().is_absolute())):
        raise ValueError("projects_root 必须是本机绝对路径")
    projects_root = (local(raw_projects_root.strip())
                     if isinstance(raw_projects_root, str) and raw_projects_root.strip() else None)
    auto_create_dirs = data.get("auto_create_project_dirs", False)
    if not isinstance(auto_create_dirs, bool):
        raise ValueError("auto_create_project_dirs 必须为布尔值")
    claim_unassigned = data.get("claim_unassigned_projects", False)
    if not isinstance(claim_unassigned, bool):
        raise ValueError("claim_unassigned_projects 必须为布尔值")
    raw_kinds_dir = data.get("kind_prompts_dir", "prompts/kinds")
    if raw_kinds_dir is not None and not isinstance(raw_kinds_dir, str):
        raise ValueError("kind_prompts_dir 必须为字符串路径")
    kind_prompts_dir = local(raw_kinds_dir.strip()) if isinstance(raw_kinds_dir, str) and raw_kinds_dir.strip() else None
    sync_ide = data.get("sync_ide_projects", False)
    if not isinstance(sync_ide, bool):
        raise ValueError("sync_ide_projects 必须为布尔值")
    return Config(path, machine, data["data_source_id"], local(data.get("state_dir", ".state")),
                  poll, timeout, data.get("token_env", "NOTION_TOKEN"),
                  local(data["token_file"]) if data.get("token_file") else None,
                  agents, projects, data.get("comments", True),
                  env_file=local(data.get("env_file", ".env")),
                  projects_data_source_id=data.get("projects_data_source_id") or None,
                  agent_guide_page_id=data.get("agent_guide_page_id") or None,
                  execution_data_source_id=data.get("execution_data_source_id") or None,
                  max_parallel_projects=parallel, parent_property=data.get("parent_property") or None,
                  trigger_source=trigger_source, projects_root=projects_root,
                  auto_create_project_dirs=auto_create_dirs, claim_unassigned_projects=claim_unassigned,
                  kinds_data_source_id=data.get("kinds_data_source_id") or None,
                  kind_prompts_dir=kind_prompts_dir, sync_ide_projects=sync_ide)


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
            "state_dir": ".state", "poll_seconds": 30, "timeout_seconds": 3600,
            "max_parallel_projects": 2,
            "token_env": "NOTION_TOKEN", "env_file": ".env", "comments": True,
            "trigger_source": "both",
            "agents": {"Codex": {"command": shutil.which("codex") or "/usr/local/bin/codex",
                                   "args": ["--sandbox", "workspace-write"]},
                       "Claude Code": {"command": shutil.which("claude") or "/usr/local/bin/claude",
                                       "args": ["--permission-mode", "dontAsk"]}},
            "projects": {}}
