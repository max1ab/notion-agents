"""Create the Notion task board and project table used by notion_agent.

Usage: python deploy/bootstrap_notion.py --parent-page PAGE_ID --machine MACHINE_ID --project-dir DIR
Reads NOTION_TOKEN from the environment or ../.env next to config.toml.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from notion_agent.config import read_env  # noqa: E402

VERSION = "2026-03-11"
STATUSES = ["草稿", "待办", "执行中", "待我验收", "完成", "需处理"]


def token():
    value = os.environ.get("NOTION_TOKEN", "")
    if not value:
        env = ROOT / ".env"
        value = read_env(env).get("NOTION_TOKEN", "") if env.exists() else ""
    if not value:
        raise SystemExit("缺少 NOTION_TOKEN（环境变量或 .env）")
    return value


def request(method, path, body=None):
    req = urllib.request.Request(
        "https://api.notion.com/v1/" + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + token(), "Notion-Version": VERSION,
                 "Content-Type": "application/json"},
        method=method)
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.load(response)


def rich(text):
    return [{"type": "text", "text": {"content": text}}]


def create_database(parent_page, title, properties):
    result = request("POST", "databases", {
        "parent": {"type": "page_id", "page_id": parent_page},
        "title": rich(title),
    })
    source = result["data_sources"][0] if result.get("data_sources") else result
    request("PATCH", "data_sources/" + source["id"], {"properties": properties})
    return result["id"], source["id"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--parent-page", required=True)
    parser.add_argument("--machine", required=True)
    parser.add_argument("--project", default="playground")
    parser.add_argument("--project-dir", required=True)
    parser.add_argument("--projects-source", help="reuse an existing project data source")
    parser.add_argument("--tasks-source", help="reuse an existing task data source")
    args = parser.parse_args()
    if not Path(args.project_dir).is_dir():
        raise SystemExit(f"项目目录不存在：{args.project_dir}")

    projects_properties = {
        "Name": {"name": "项目"},
        "执行机器": {"rich_text": {}},
        "本机目录": {"rich_text": {}},
    }
    if args.projects_source:
        projects_source = args.projects_source
        request("PATCH", "data_sources/" + projects_source, {"properties": projects_properties})
    else:
        _, projects_source = create_database(args.parent_page, "Agent 项目配置", projects_properties)
    tasks_properties = {
        "Name": {"name": "任务"},
        "状态": {"status": {"options": [{"name": name} for name in STATUSES]}},
        "项目": {"relation": {"data_source_id": projects_source, "type": "single_property", "single_property": {}}},
        "执行人": {"select": {"options": [{"name": "Codex"}, {"name": "Claude Code"}, {"name": "agy"}, {"name": "None"}]}},
        "类型": {"select": {"options": [{"name": "代码"}, {"name": "调研"}]}},
        "优先级": {"select": {"options": [{"name": "高"}, {"name": "中"}, {"name": "低"}]}},
        "禁用记忆": {"checkbox": {}},
        "禁用 Agent 转派": {"checkbox": {}},
        "最近运行 ID": {"rich_text": {}},
        "运行摘要": {"rich_text": {}},
        "最近耗时（秒）": {"number": {"format": "number"}},
        "累计耗时（秒）": {"number": {"format": "number"}},
        "执行次数": {"number": {"format": "number"}},
    }
    if args.tasks_source:
        tasks_source = args.tasks_source
        request("PATCH", "data_sources/" + tasks_source, {"properties": tasks_properties})
    else:
        _, tasks_source = create_database(args.parent_page, "任务看板", tasks_properties)
    project_page = request("POST", "pages", {
        "parent": {"type": "data_source_id", "data_source_id": projects_source},
        "properties": {"项目": {"title": rich(args.project)},
                       "执行机器": {"rich_text": rich(args.machine)},
                       "本机目录": {"rich_text": rich(str(Path(args.project_dir).resolve()))}}})["id"]
    print(json.dumps({"projects_data_source_id": projects_source, "data_source_id": tasks_source,
                      "project_page_id": project_page}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
