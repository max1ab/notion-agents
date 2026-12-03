"""Synchronize local project directories with Antigravity Projects and Codex Projects.

Maintains the 3-way mapping:
    Notion 项目  <->  Local Directory (D:\\Work\\<Name>)  <->  Antigravity / Codex Project
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.parse
import uuid
from pathlib import Path

log = logging.getLogger(__name__)

AGY_PROJECTS_DIR = Path.home() / ".gemini" / "config" / "projects"


def folder_uri(path: Path) -> str:
    """Format a local directory path as an Antigravity-compatible file:// URI."""
    resolved = Path(path).expanduser().resolve()
    drive = resolved.drive.rstrip(":").lower()
    if drive:
        rest = resolved.as_posix().split(":", 1)[-1]
        return f"file:///{drive}%3A{rest}"
    return resolved.as_uri()


def uri_to_path(uri: str) -> Path | None:
    if not uri or not uri.startswith("file://"):
        return None
    parsed = urllib.parse.unquote(urllib.parse.urlparse(uri).path)
    if os.name == "nt" and len(parsed) >= 3 and parsed[0] == "/" and parsed[2] == ":":
        parsed = parsed[1:]
    try:
        return Path(parsed).resolve()
    except OSError:
        return None


def norm_path_key(path: Path | str) -> str:
    return os.path.normcase(str(Path(path).expanduser().resolve()))


def ensure_agy_project(name: str, folder: Path, *, projects_dir: Path | None = None) -> tuple[str, bool]:
    """Ensure an Antigravity Project exists for `folder`, returning `(project_id, created)`."""
    target_dir = Path(folder).expanduser().resolve()
    root_dir = projects_dir if projects_dir is not None else AGY_PROJECTS_DIR
    root_dir.mkdir(parents=True, exist_ok=True)
    target_key = norm_path_key(target_dir)
    clean_name = (name or target_dir.name).strip() or target_dir.name

    for cfg_file in sorted(root_dir.glob("*.json")):
        if cfg_file.stem == "default-cli-project":
            continue
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or "sidecar" in data or not data.get("id"):
            continue
        resources = (data.get("projectResources") or {}).get("resources") or []
        for item in resources:
            uri = item.get("folderUri") or (item.get("gitFolder") or {}).get("folderUri")
            mapped = uri_to_path(uri) if uri else None
            if mapped is not None and norm_path_key(mapped) == target_key:
                if data.get("managedBy") == "notion-agent" and data.get("name") != clean_name:
                    data["name"] = clean_name
                    tmp = cfg_file.with_suffix(".json.tmp")
                    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    tmp.replace(cfg_file)
                return str(data["id"]), False

    project_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"notion-project:{target_dir.as_posix().lower()}"))
    cfg_file = root_dir / f"{project_id}.json"
    payload = {
        "id": project_id,
        "name": clean_name,
        "projectResources": {
            "resources": [{"folderUri": folder_uri(target_dir)}],
        },
        "permissionGrants": {"v2Migrated": True},
        "settings": {},
        "isWorkspaceOnly": False,
        "managedBy": "notion-agent",
    }
    tmp = cfg_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(cfg_file)
    return project_id, True


async def ensure_codex_project_via_rpc(request_fn, name: str, folder: Path, *,
                                       idempotency_key: str | None = None) -> tuple[str, bool]:
    """Ensure a Codex Project exists for `folder` over an active `codex app-server` JSON-RPC session."""
    target_dir = Path(folder).expanduser().resolve()
    target_key = norm_path_key(target_dir)
    clean_name = (name or target_dir.name).strip() or target_dir.name

    cursor = None
    while True:
        params = {"limit": 100}
        if cursor:
            params["cursor"] = cursor
        res = await request_fn("project/list", params)
        for proj in res.get("data", []):
            roots = proj.get("roots") or []
            if len(roots) == 1 and roots[0].get("path") and norm_path_key(roots[0]["path"]) == target_key:
                return str(proj["id"]), False
        cursor = res.get("nextCursor")
        if not cursor:
            break

    idem = idempotency_key or f"notion-project:{target_dir.as_posix().lower()}"
    created = await request_fn("project/create", {
        "idempotencyKey": idem,
        "name": clean_name,
        "roots": [{"path": str(target_dir)}],
    })
    return str(created["project"]["id"]), True


async def sync_codex_project_standalone(codex_binary: str, env: dict, name: str, folder: Path, *,
                                        idempotency_key: str | None = None) -> tuple[str, bool]:
    """Spawn a short-lived `codex app-server` process solely to register `folder` as a Codex Project."""
    import subprocess
    import sys

    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
    proc = await asyncio.create_subprocess_exec(
        codex_binary, "app-server", "--listen", "stdio://",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        **flags,
    )
    next_id = 1

    def send(msg):
        proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))

    async def request_fn(method, params):
        nonlocal next_id
        rid = next_id
        next_id += 1
        send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=15)
            if not line:
                raise RuntimeError("codex app-server 提前退出")
            ev = json.loads(line)
            if ev.get("id") == rid and "method" not in ev:
                if "error" in ev:
                    raise RuntimeError(f"{method} 失败：{ev['error']}")
                return ev["result"]

    try:
        await request_fn("initialize", {
            "clientInfo": {"name": "notion-agent", "title": "Notion Agents", "version": "0.1.0"},
            "capabilities": {"experimentalApi": True},
        })
        send({"jsonrpc": "2.0", "method": "initialized"})
        return await ensure_codex_project_via_rpc(
            request_fn, name, folder, idempotency_key=idempotency_key
        )
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
