from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import urllib.parse

from . import workspace
from .runners import child_environment

FORK_AGENTS = ("Codex", "Claude Code")

_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_SLUG_HEX32_RE = re.compile(r"(?:^|-)([0-9a-fA-F]{32})$")
_SLUG_UUID_RE = re.compile(r"(?:^|-)([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")


@dataclass(frozen=True)
class ExplainLaunch:
    page_id: str
    run: dict
    agent: str
    session_id: str
    workspace: Path
    argv: list[str]
    env: dict[str, str]


def _is_notion_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    if not host or host.startswith(".") or ".." in host:
        return False
    return (
        host in ("notion.so", "notion.site", "app.notion.com")
        or host.endswith(".notion.so")
        or host.endswith(".notion.site")
    )


def _normalize_page_id(raw: str) -> str | None:
    if _HEX32_RE.fullmatch(raw):
        hex_id = raw.lower()
    elif _UUID_RE.fullmatch(raw):
        hex_id = raw.replace("-", "").lower()
    else:
        return None
    return f"{hex_id[:8]}-{hex_id[8:12]}-{hex_id[12:16]}-{hex_id[16:20]}-{hex_id[20:]}"


def parse_share_url(url: str) -> str:
    """Extract a canonical hyphenated Notion page UUID from a task card share link."""
    text = (url or "").strip()
    if not text:
        raise ValueError("无效的 Notion 任务分享链接：链接不能为空")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme.lower() not in ("http", "https") or not _is_notion_host(parsed.hostname or ""):
        raise ValueError("无效的 Notion 任务分享链接：请提供从 Notion 任务卡「分享 → 复制链接」复制的 URL")
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if "p" in query:
        values = query["p"]
        if len(values) != 1:
            raise ValueError("无效的 Notion 任务分享链接：链接中的任务卡参数 p 不合法")
        page_id = _normalize_page_id(values[0].strip())
        if not page_id:
            raise ValueError("无效的 Notion 任务分享链接：链接中的任务卡参数 p 缺少有效的页面 ID")
        return page_id
    segments = [urllib.parse.unquote(seg) for seg in parsed.path.split("/") if seg]
    if not segments:
        raise ValueError("无效的 Notion 任务分享链接：未找到任务卡页面 ID")
    last = segments[-1]
    if page_id := _normalize_page_id(last):
        return page_id
    for pattern in (_SLUG_UUID_RE, _SLUG_HEX32_RE):
        if match := pattern.search(last):
            page_id = _normalize_page_id(match.group(1))
            if page_id:
                return page_id
    raise ValueError("无效的 Notion 任务分享链接：未在链接中识别到有效的任务卡 ID")


def is_delivered_primary(run: dict) -> bool:
    return run.get("primary", True) and run.get("phase") == "complete" and not run.get("resolution")


def select_delivered_primary(runs: list[dict]) -> dict | None:
    return next((run for run in reversed(runs) if is_delivered_primary(run)), None)


def read_page_runs(state_dir: Path, page_id: str) -> list[dict]:
    """Read local runs for a page without creating or mutating the SQLite database."""
    db_path = state_dir / "runs.sqlite3"
    if not db_path.is_file():
        return []
    normalized = page_id.replace("-", "").lower()
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        try:
            rows = db.execute(
                "SELECT data FROM runs WHERE replace(lower(page_id), '-', '') = ? ORDER BY rowid",
                (normalized,),
            ).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                return []
            raise
    return [json.loads(row[0]) for row in rows]


def fork_command(agent: str, binary: str, session_id: str, workspace: Path) -> list[str]:
    if agent == "Codex":
        return [binary, "fork", "--sandbox", "read-only", "--cd", str(workspace), session_id]
    if agent == "Claude Code":
        return [binary, "--resume", session_id, "--fork-session", "--permission-mode", "plan"]
    raise ValueError(f"Agent「{agent or '未知'}」暂不支持通过 explain 打开会话分支（首版仅支持 Codex 和 Claude Code）")


def prepare_explain(config, url: str) -> ExplainLaunch:
    page_id = parse_share_url(url)
    runs = read_page_runs(config.state_dir, page_id)
    if not runs:
        raise ValueError("本机没有该任务的交付记录（请确认任务已在本机执行并完成交付）")
    run = select_delivered_primary(runs)
    if run is None:
        raise ValueError("本机没有该任务的已交付主 Agent 运行记录（已跳过未交付、人工解除或附属 Agent 运行）")
    agent = run.get("agent") or ""
    if agent not in FORK_AGENTS:
        raise ValueError(f"Agent「{agent or '未知'}」暂不支持通过 explain 打开会话分支（首版仅支持 Codex 和 Claude Code）")
    session_id = run.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip() or session_id.strip().startswith("-"):
        raise ValueError(f"最近一轮已交付的主 Agent（{agent}）运行缺少有效的会话 ID，无法打开会话分支")
    session_id = session_id.strip()
    raw_workspace = run.get("workspace") or run.get("project_settings", {}).get("path") or ""
    if not raw_workspace:
        raise ValueError("该运行记录缺少项目目录，无法打开会话分支")
    workspace_path = Path(raw_workspace).expanduser().resolve()
    if not workspace_path.is_dir():
        raise ValueError(f"该运行的项目目录不存在：{workspace_path}")
    settings = config.agents.get(agent) or run.get("agent_settings") or {}
    binary = settings.get("command") or ""
    if not binary or not os.access(binary, os.X_OK):
        raise ValueError(f"{agent} CLI 不存在或不可执行：{binary or '未配置'}")
    argv = fork_command(agent, binary, session_id, workspace_path)
    env = child_environment(config, agent, settings)
    if run.get("workspace_branch"):
        workspace.verify_worktree(run, env)
    return ExplainLaunch(
        page_id=page_id,
        run=run,
        agent=agent,
        session_id=session_id,
        workspace=workspace_path,
        argv=argv,
        env=env,
    )


def launch_explain(launch: ExplainLaunch) -> int:
    proc = subprocess.Popen(launch.argv, cwd=str(launch.workspace), env=launch.env)
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        return proc.wait()
    finally:
        signal.signal(signal.SIGINT, previous)


def run_explain(config, url: str) -> int:
    return launch_explain(prepare_explain(config, url))
