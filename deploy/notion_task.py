"""Create or update a task card on the Notion board for manual testing.

Examples:
  python deploy/notion_task.py --config config.toml --title "..." --body "..." --agent Codex --status 待办
  python deploy/notion_task.py --config config.toml --page PAGE_ID --comment "@codex 请继续"
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from notion_agent.config import load  # noqa: E402
from notion_agent.notion import Notion  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--page")
    parser.add_argument("--title")
    parser.add_argument("--body")
    parser.add_argument("--agent", choices=["Codex", "Claude Code", "agy", "None"],
                        help="省略则不设置执行人，由正文里的 @ 指令指派")
    parser.add_argument("--kind", choices=["代码", "调研"], default="调研")
    parser.add_argument("--status", choices=["草稿", "待办", "执行中", "待我验收", "完成", "需处理"])
    parser.add_argument("--comment")
    args = parser.parse_args()
    config = load(args.config.expanduser().resolve())
    notion = Notion(config.token(), config.data_source_id, config.parent_property)
    if args.page:
        if args.comment:
            notion.request("POST", "comments", {"parent": {"page_id": args.page},
                                                "rich_text": [{"type": "text", "text": {"content": args.comment}}]})
            print("评论已发送")
            return
        properties = {}
        if args.status:
            properties["状态"] = {"status": {"name": args.status}}
        if args.agent:
            properties["执行人"] = {"select": {"name": args.agent}}
        if properties:
            notion.request("PATCH", "pages/" + args.page, {"properties": properties})
        print(json.dumps(notion.page(args.page), ensure_ascii=False, indent=2)[:2000])
        return
    if not (args.title and args.body and args.status):
        raise SystemExit("新建任务需要 --title --body --status")
    config.projects = notion.projects(config.projects_data_source_id, config.machine_id, by_id=True)
    if not config.projects:
        raise SystemExit("项目表里没有属于本机的项目")
    project_id = next(iter(config.projects))
    page = notion.request("POST", "pages", {"parent": {"type": "data_source_id", "data_source_id": config.data_source_id},
                                            "properties": {
                                                "任务": {"title": [{"type": "text", "text": {"content": args.title}}]},
                                                "状态": {"status": {"name": args.status}},
                                                "项目": {"relation": [{"id": project_id}]},
                                                "类型": {"select": {"name": args.kind}}}})
    if args.agent:
        notion.request("PATCH", "pages/" + page["id"], {"properties": {"执行人": {"select": {"name": args.agent}}}})
    if args.body.strip():
        notion.request("PATCH", f"blocks/{page['id']}/children", {
            "children": [{"object": "block", "type": "paragraph",
                          "paragraph": {"rich_text": [{"type": "text", "text": {"content": args.body}}]}}]})
    print(page["url"])
    print(page["id"])


if __name__ == "__main__":
    main()
