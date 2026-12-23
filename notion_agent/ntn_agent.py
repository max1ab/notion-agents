from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import unquote

from .config import NOTION_AGENT_CONFIG_ENV, load

NTN_API_BASE_URL = "https://api.notion.com"
NTN_API_DOCS_BASE_URL = "https://developers.notion.com"
DEFAULT_CONFIG = Path("~/.config/notion-agent/config.toml").expanduser()

OPERATIONS = {
    "pages": {"get", "create", "edit", "trash"},
    "datasources": {"query", "resolve"},
    "files": {"create", "get", "list", "ls"},
}
API_RESOURCES = {"blocks", "comments", "databases", "data_sources", "file_uploads", "pages", "search", "users"}
VERBOSE = {"-v", "--verbose"}
FLAGS = VERBOSE | {"-h", "--help", "--json", "--plain", "--spec", "--docs", "--yes", "--allow-deleting-content"}
VALUE_OPTIONS = {
    "api": {"-X", "--method", "-d", "--data", "--file"},
    "pages": {"--parent", "--content"},
    "datasources": {"--limit", "--start-cursor", "-s", "--sort", "--filter", "--filter-file"},
    "files": {"--filename", "--content-type", "--external-url"},
}
KEEP_NOTION_ENV = {"NOTION_API_VERSION", "NOTION_HOME", "NOTION_KEYRING"}


def _config_path() -> Path:
    raw = os.environ.get(NOTION_AGENT_CONFIG_ENV, "").strip()
    path = Path(raw).expanduser() if raw else DEFAULT_CONFIG
    if not path.is_absolute() or not path.is_file():
        raise ValueError(
            f"缺少调度器配置：请检查 {NOTION_AGENT_CONFIG_ENV} 指向的 config.toml 绝对路径"
            f"（默认 {DEFAULT_CONFIG}）；不会回退个人 ntn 登录"
        )
    return path.resolve()


def _allowed_api(path: str, inputs: list[str]) -> bool:
    if path == "ls":
        return not inputs
    # Only relative public data endpoints, never an absolute URL or an OAuth route.
    route = unquote(path.partition("?")[0]).removeprefix("/")
    parts = route.split("/")
    if len(parts) < 2 or parts[0] != "v1" or parts[1] not in API_RESOURCES:
        return False
    if "#" in path or "\\" in route or ".." in parts or not route.isprintable() or " " in route:
        return False
    # ntn accepts inline Header:Value as well as field=value and field:=json.
    return not any(re.match(r"(?i)\s*(host|authorization|proxy-authorization)\s*:(?!=)", arg) for arg in inputs)


def _allowed(args: list[str]) -> bool:
    # Only skip known, valueless globals. An unknown option's value must never
    # be mistaken for the command (e.g. --workers-config-file api auth token).
    remaining = iter(args)
    command = next((arg for arg in remaining if arg not in VERBOSE), None)
    if command != "api" and command not in OPERATIONS:
        return False

    positionals = []
    options = VALUE_OPTIONS[command]
    for arg in remaining:
        if arg in FLAGS:
            continue
        if not arg.startswith("-"):
            positionals.append(arg)
            continue
        option, equals, _ = arg.partition("=")
        if option not in options and option != "--notion-version":
            if arg[:2] in options:  # attached short option value, e.g. -XPOST
                continue
            return False
        if not equals:
            value = next(remaining, None)
            if value is None or (value.startswith("-") and value != "-"):
                return False
    if not positionals:
        return "--help" in args or "-h" in args
    if command == "api":
        return _allowed_api(positionals[0], positionals[1:])
    if command == "pages" and positionals[0] in {"create", "edit"} and sys.stdin.isatty():
        # Without explicit content ntn opens an editor that would inherit the token.
        return any(arg.partition("=")[0] in {"--content", "--help", "-h"} for arg in args)
    return positionals[0] in OPERATIONS[command]


def _native_environment(token: str, token_env: str) -> dict[str, str]:
    # Do not forward caller credentials or Notion host/workspace overrides.
    env = {
        key: value for key, value in os.environ.items()
        if key != token_env and (not key.startswith("NOTION_") or key in KEEP_NOTION_ENV)
    }
    env.update({
        "NOTION_ENV": "prod",
        "NOTION_API_BASE_URL": NTN_API_BASE_URL,
        "NOTION_API_DOCS_BASE_URL": NTN_API_DOCS_BASE_URL,
        "NOTION_API_TOKEN": token,
        # Never let native ntn start a caller-controlled editor with the token.
        # Empty values make ntn fail instead of falling back to vi.
        "VISUAL": "",
        "EDITOR": "",
    })
    return env


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not _allowed(args):
        print("ntn-agent: 禁止此命令、选项或目标；仅支持 api、pages、datasources、files 的看板和文档操作", file=sys.stderr)
        return 2
    try:
        config = load(_config_path())
        token = config.token(use_environment=False)
        ntn = shutil.which("ntn")
        if not ntn:
            raise ValueError("找不到原生 ntn CLI；请先安装 ntn 并确认它在 PATH 中")
        # exec preserves the caller's cwd, streams, signals and native exit status.
        os.execve(ntn, [ntn, *args], _native_environment(token, config.token_env))
    except (KeyError, TypeError, AttributeError):
        print("ntn-agent: 调度器 config.toml 缺少必要字段或字段类型错误", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"ntn-agent: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
