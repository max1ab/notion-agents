from __future__ import annotations

import asyncio
import json
from contextlib import closing
from datetime import datetime
from pathlib import Path
from threading import Lock
import time
import urllib.error
import urllib.parse
import urllib.request

from .markdown import TIMELINE_SECTION_TITLE, heading_block, markdown_to_blocks, timeline_entry_block


class NotionError(RuntimeError):
    pass


class NotionRequestRejected(NotionError):
    """Notion explicitly rejected the request before applying it."""


class CommentWriteUncertain(NotionError):
    """An attempted comment cannot yet be reconciled; never append blindly."""


class TimelineWriteUncertain(NotionError):
    """An attempted page-body timeline write cannot yet be reconciled; never append blindly."""


class ExecutionWriteUncertain(NotionError):
    """A record create may have succeeded; reconcile before attempting another."""


TIMING_PROPERTIES = {"最近耗时（秒）": "latest_seconds", "累计耗时（秒）": "total_seconds", "执行次数": "execution_count"}


def rich(text):
    return [{"type": "text", "text": {"content": text[i:i + 1800]}} for i in range(0, len(text), 1800)]


def text_of(items):
    return "".join(x.get("plain_text", x.get("text", {}).get("content", "")) for x in items)


def same_timeline_block(actual, expected):
    kind = expected["type"]
    if actual["type"] != kind:
        return False
    data, target = actual[kind], expected[kind]
    return (
        text_of(data.get("rich_text", [])) == text_of(target.get("rich_text", []))
        and [text_of(cell) for cell in data.get("cells", [])] == [text_of(cell) for cell in target.get("cells", [])]
        and all(data.get(key) == target[key] for key in ("is_toggleable", "color", "checked", "language", "table_width")
                if key in target)
    )


def value(page, name):
    p = page.get("properties", {}).get(name, {})
    kind = p.get("type")
    if kind in ("status", "select"):
        return (p.get(kind) or {}).get("name", "")
    if kind in ("title", "rich_text"):
        return text_of(p.get(kind, []))
    return p.get(kind, "") if kind else ""


def assignee_property(properties):
    return "执行 Agent" if "执行人" not in properties and "执行 Agent" in properties else "执行人"


def assignee(page):
    return value(page, assignee_property(page.get("properties", {})))


def project_key(page):
    prop = page.get("properties", {}).get("项目", {})
    if prop.get("type") == "relation":
        links = prop.get("relation", [])
        if prop.get("has_more") or len(links) != 1:
            return ""
        return links[0]["id"]
    return value(page, "项目")


class Notion:
    def __init__(self, token, data_source_id, parent_property=None):
        self.token = token
        self.configured_parent_property = parent_property
        self.parent_property = None
        self.source = data_source_id
        self.last_request = 0.0
        self.request_lock = Lock()
        self._provisioned_rows = {}

    def request(self, method, path, body=None):
        """Retry reads/rate limits only. Ambiguous mutations reconcile on next scan."""
        for attempt in range(5):
            with self.request_lock:
                current = time.monotonic()
                slot = max(current, self.last_request + 0.35)
                self.last_request = slot
            time.sleep(slot - current)
            req = urllib.request.Request("https://api.notion.com/v1/" + path,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Authorization": "Bearer " + self.token,
                         "Notion-Version": "2026-03-11", "Content-Type": "application/json"}, method=method)
            try:
                with urllib.request.urlopen(req, timeout=30) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                status = error.code
                retry_after = error.headers.get("Retry-After") if error.headers else None
                error.close()
                if status == 429:
                    time.sleep(min(float(retry_after or 2 ** attempt), 60))
                    continue
                if method == "GET" and status >= 500 and attempt < 4:
                    time.sleep(2 ** attempt)
                    continue
                failure = NotionRequestRejected if status in (400, 401, 403, 404, 413, 422) else NotionError
                raise failure(f"Notion {method} {path}: HTTP {status}") from None
            except (urllib.error.URLError, TimeoutError, OSError):
                raise NotionError(f"Notion {method} {path}: 网络错误或响应不确定") from None
        raise NotionRequestRejected("Notion 限流，稍后重试")

    def source_schema(self):
        return self.request("GET", "data_sources/" + self.source)

    def check_schema(self):
        schema = self.source_schema()["properties"]
        # Sub-items expose a self-relation. Its reverse lists children and must never be followed.
        names = (self.configured_parent_property,) if self.configured_parent_property else (
            "Parent item", "Parent Item", "父项目", "父级项目", "父项", "父任务", "上级项目")
        parents = [name for name in names if name in schema and schema[name].get("type") == "relation"
                   and (schema[name]["relation"].get("data_source_id") or "").replace("-", "") == self.source.replace("-", "")]
        if len(parents) > 1 or (self.configured_parent_property and not parents):
            raise ValueError("请用 parent_property 指定任务表指向本表的父项字段名")
        self.parent_property = next(iter(parents), None)
        self.project_property_type = schema.get("项目", {}).get("type")
        if self.project_property_type not in ("select", "relation"):
            raise ValueError("项目字段必须为关联或旧版 select")
        self.project_relation_target = schema.get("项目", {}).get("relation", {}).get("data_source_id")
        expected = {"任务": "title", "状态": "status", assignee_property(schema): "select",
                    "类型": "select", "优先级": "select", "最近运行 ID": "rich_text", "运行摘要": "rich_text"}
        if self.project_property_type == "select":
            expected["执行机器"] = "select"
        if "禁用记忆" in schema:
            expected["禁用记忆"] = "checkbox"
        if "禁用 Agent 转派" in schema:
            expected["禁用 Agent 转派"] = "checkbox"
        errors = [f"{key} 需要 {kind}" for key, kind in expected.items() if schema.get(key, {}).get("type") != kind]
        options = {x["name"] for x in schema.get("状态", {}).get("status", {}).get("options", [])}
        errors += [f"缺少状态：{name}" for name in ("草稿", "待办", "执行中", "待我验收", "完成", "需处理") if name not in options]
        self.timing_enabled = all(schema.get(name, {}).get("type") == "number" for name in TIMING_PROPERTIES)
        if any(name in schema for name in TIMING_PROPERTIES) and not self.timing_enabled:
            errors.append("耗时统计需要最近耗时（秒）、累计耗时（秒）、执行次数三个 number 字段")
        if errors:
            raise ValueError("；".join(errors))
        return schema

    def register(self, machine_id, project_keys):
        """Incrementally add local options; keep all existing option IDs."""
        schema = self.source_schema()["properties"]
        if schema["项目"]["type"] == "relation":
            return
        changes = {}
        for key, names in (("执行机器", [machine_id]), ("项目", project_keys)):
            options = schema[key]["select"]["options"]
            old = {o["name"] for o in options}
            added = [{"name": n} for n in names if n not in old]
            if added:
                changes[key] = {"select": {"options": [dict(id=o["id"], name=o["name"], color=o["color"]) for o in options] + added}}
        if changes:
            self.request("PATCH", "data_sources/" + self.source, {"properties": changes})

    def task_kind_options(self) -> list[str]:
        schema = self.source_schema()["properties"]
        options = schema.get("类型", {}).get("select", {}).get("options", [])
        return [o["name"].strip() for o in options if o.get("name", "").strip()]

    def register_kinds(self, kind_names):
        schema = self.source_schema()["properties"]
        options = schema.get("类型", {}).get("select", {}).get("options", [])
        old = {o["name"] for o in options}
        added = [{"name": n} for n in kind_names if n and n not in old]
        if added:
            kept = [dict(id=o["id"], name=o["name"], color=o["color"]) for o in options]
            self.request("PATCH", "data_sources/" + self.source, {
                "properties": {"类型": {"select": {"options": kept + added}}},
            })

    def sync_kinds(self, source_id, *, task_kinds=(), prompts_dir: Path | None = None, write_missing=True):
        schema = self.request("GET", "data_sources/" + source_id)["properties"]
        for name, kind in (("类型", "title"), ("说明", "rich_text")):
            if schema.get(name, {}).get("type") != kind:
                raise ValueError(f"类型配置表字段 {name} 必须为 {kind}")
        body = {"page_size": 100}
        rows = []
        while True:
            result = self.request("POST", f"data_sources/{source_id}/query", body)
            rows.extend(result["results"])
            if not result.get("has_more"):
                break
            body["start_cursor"] = result["next_cursor"]

        from . import kinds as kind_defs

        existing = {}
        for row in rows:
            if row.get("archived") or row.get("in_trash"):
                continue
            name = value(row, "类型").strip()
            if name and name not in existing:
                existing[name] = row

        created_names = []
        if write_missing:
            for name in task_kinds:
                clean = name.strip()
                if not clean or clean in existing:
                    continue
                summary = kind_defs.default_kind_summary(clean)
                created = self.request("POST", "pages", {
                    "parent": {"type": "data_source_id", "data_source_id": source_id},
                    "properties": {
                        "类型": {"title": rich(clean)},
                        "说明": {"rich_text": rich(summary)},
                    },
                })
                existing[clean] = created
                created_names.append(clean)

            extra_in_table = [n for n in existing if task_kinds and n not in set(task_kinds)]
            if extra_in_table:
                self.register_kinds(extra_in_table)

        entries = {
            name: {
                "name": name,
                "page_id": row["id"],
                "summary": value(row, "说明"),
                "edited": row.get("last_edited_time"),
            }
            for name, row in existing.items()
        }
        return entries, created_names

    def query(self, machine_id, project_ids=None, status="待办"):
        if project_ids is not None and not project_ids:
            return []
        groups = [None] if project_ids is None else [project_ids[i:i + 90] for i in range(0, len(project_ids), 90)]
        routes = []
        for group in groups:
            routing = ({"property": "执行机器", "select": {"equals": machine_id}} if group is None else
                       {"or": [{"property": "项目", "relation": {"contains": id}} for id in group]})
            routes.append(routing)
        if project_ids is not None and self.parent_property:
            routes.append({"and": [{"property": "项目", "relation": {"is_empty": True}},
                                  {"property": self.parent_property, "relation": {"is_not_empty": True}}]})
        rows = []
        for routing in routes:
            filters = [routing]
            if status is not None:
                filters.insert(0, {"property": "状态", "status": {"equals": status}})
            body = {"filter": {"and": filters}, "page_size": 100}
            while True:
                result = self.request("POST", f"data_sources/{self.source}/query", body)
                rows.extend(result["results"])
                if not result.get("has_more"):
                    break
                body["start_cursor"] = result["next_cursor"]
        rows = list({p["id"]: p for p in rows}.values())
        return sorted(rows, key=lambda p: ({"高": 0, "中": 1, "低": 2}.get(value(p, "优先级"), 3), p.get("created_time", "")))

    def projects(self, source_id, machine_id, by_id=False):
        schema = self.request("GET", "data_sources/" + source_id)["properties"]
        for name, kind in (("项目", "title"), ("执行机器", "rich_text"), ("本机目录", "rich_text")):
            if schema.get(name, {}).get("type") != kind:
                raise ValueError(f"项目表字段 {name} 必须为 {kind}")
        body = {"filter": {"property": "执行机器", "rich_text": {"equals": machine_id}}, "page_size": 100}
        projects = {}
        seen_ids = set()
        while True:
            result = self.request("POST", f"data_sources/{source_id}/query", body)
            rows = list(result["results"])
            if not result.get("has_more"):
                for (src, pid), cached in self._provisioned_rows.items():
                    if src == source_id and pid not in seen_ids:
                        rows.append(cached)
            for row in rows:
                seen_ids.add(row["id"])
                cached = self._provisioned_rows.get((source_id, row["id"]))
                if cached and (not value(row, "执行机器") or not value(row, "本机目录")):
                    row = cached
                if row.get("archived") or row.get("in_trash"):
                    continue
                if value(row, "执行机器") != machine_id:
                    continue
                name = value(row, "项目").strip()
                if not name:
                    continue
                path = value(row, "本机目录").strip()
                entry = {"path": path, "notion_page_id": row["id"],
                         "notion_last_edited_time": row.get("last_edited_time"),
                         "name": name, "machine_id": value(row, "执行机器")}
                if not path or not Path(path).expanduser().is_absolute():
                    entry["error"] = "Notion 项目配置需要填写本机绝对目录"
                if not by_id and name in projects:
                    entry["error"] = "Notion 中此项目在本机有多条配置，请保留一条"
                projects[row["id"] if by_id else name] = entry
            if not result.get("has_more"):
                return projects
            body["start_cursor"] = result["next_cursor"]

    def update_project(self, page_id, *, machine_id=None, path=None):
        props = {}
        if machine_id is not None:
            props["执行机器"] = {"rich_text": rich(machine_id)}
        if path is not None:
            props["本机目录"] = {"rich_text": rich(path)}
        return self.request("PATCH", "pages/" + page_id, {"properties": props})

    def provision_projects(self, source_id, machine_id, *, by_id=False,
                           projects_root=None, claim_unassigned=False, auto_create_dirs=False):
        schema = self.request("GET", "data_sources/" + source_id)["properties"]
        for name, kind in (("项目", "title"), ("执行机器", "rich_text"), ("本机目录", "rich_text")):
            if schema.get(name, {}).get("type") != kind:
                raise ValueError(f"项目表字段 {name} 必须为 {kind}")
        routing = (
            {"or": [
                {"property": "执行机器", "rich_text": {"equals": machine_id}},
                {"property": "执行机器", "rich_text": {"is_empty": True}},
            ]}
            if claim_unassigned
            else {"property": "执行机器", "rich_text": {"equals": machine_id}}
        )
        body = {"filter": routing, "page_size": 100}
        rows = []
        while True:
            result = self.request("POST", f"data_sources/{source_id}/query", body)
            rows.extend(result["results"])
            if not result.get("has_more"):
                break
            body["start_cursor"] = result["next_cursor"]

        from . import workspace

        active_rows = [
            row for row in rows
            if not row.get("archived") and not row.get("in_trash") and value(row, "项目").strip()
        ]
        claimed_dirs = {}
        for row in active_rows:
            row_machine = value(row, "执行机器").strip()
            raw_path = value(row, "本机目录").strip()
            if row_machine in (machine_id, "") and raw_path:
                expanded = Path(raw_path).expanduser()
                if expanded.is_absolute():
                    claimed_dirs.setdefault(expanded.resolve(), row["id"])

        projects = {}
        provisioned = []
        for row in active_rows:
            row_machine = value(row, "执行机器").strip()
            if row_machine not in (machine_id, "") or (row_machine == "" and not claim_unassigned):
                continue
            name = value(row, "项目").strip()
            raw_path = value(row, "本机目录").strip()
            if row_machine == "" and raw_path and not Path(raw_path).expanduser().is_absolute():
                continue

            path_str = raw_path
            error = None
            if not raw_path and projects_root is not None:
                try:
                    derived = workspace.project_dir_for_name(projects_root, name)
                except ValueError as err:
                    error = str(err)
                else:
                    owner = claimed_dirs.get(derived)
                    if owner and owner != row["id"]:
                        error = f"自动推导的项目目录与其他项目冲突：{derived}"
                    else:
                        try:
                            workspace.ensure_project_dir(derived, projects_root=projects_root, allow_create=True)
                        except (OSError, ValueError) as err:
                            error = str(err)
                        else:
                            claimed_dirs[derived] = row["id"]
                            path_str = str(derived)
            elif raw_path and auto_create_dirs and Path(raw_path).expanduser().is_absolute():
                try:
                    workspace.ensure_project_dir(Path(raw_path), projects_root=projects_root, allow_create=True)
                except (OSError, ValueError) as err:
                    error = str(err)

            if row_machine == "" and (error or not path_str):
                continue

            patch_machine = machine_id if row_machine == "" else None
            patch_path = path_str if (not error and path_str and path_str != raw_path) else None
            if patch_machine is not None or patch_path is not None:
                row = self.update_project(row["id"], machine_id=patch_machine, path=patch_path)
                self._provisioned_rows[(source_id, row["id"])] = row
                provisioned.append((name, machine_id, path_str))

            entry = {
                "path": path_str,
                "notion_page_id": row["id"],
                "notion_last_edited_time": row.get("last_edited_time"),
                "name": name,
                "machine_id": machine_id,
            }
            if error:
                entry["error"] = error
            elif not path_str or not Path(path_str).expanduser().is_absolute():
                entry["error"] = "Notion 项目配置需要填写本机绝对目录"
            if not by_id and name in projects:
                entry["error"] = "Notion 中此项目在本机有多条配置，请保留一条"
            projects[row["id"] if by_id else name] = entry
        return projects, provisioned

    def page(self, page_id):
        return self.request("GET", "pages/" + page_id)

    def update_timings(self, page_id, stats):
        if getattr(self, "timing_enabled", False) and stats:
            self.request("PATCH", "pages/" + page_id, {"properties": {
                name: {"number": stats[key]} for name, key in TIMING_PROPERTIES.items()}})

    def check_execution_schema(self, source_id):
        schema = self.request("GET", "data_sources/" + source_id)["properties"]
        expected = {"执行": "title", "任务": "relation", "Agent": "select", "执行时间": "date",
                    "耗时（秒）": "number", "结果": "select", "触发方式": "select",
                    "机器": "rich_text", "运行 ID": "rich_text",
                    "开始时间（原始）": "rich_text", "结束时间（原始）": "rich_text"}
        errors = [name for name, kind in expected.items() if schema.get(name, {}).get("type") != kind]
        if schema.get("任务", {}).get("relation", {}).get("data_source_id") != self.source:
            errors.append("任务关联目标")
        options = {o["name"] for o in schema.get("结果", {}).get("select", {}).get("options", [])}
        if not {"执行中", "待我验收", "需处理"}.issubset(options):
            errors.append("结果选项")
        if errors:
            raise ValueError("执行记录表字段不匹配：" + ", ".join(errors))
        self._execution_source_checked = source_id

    def sync_execution(self, source_id, run, persist):
        if getattr(self, "_execution_source_checked", None) != source_id:
            self.check_execution_schema(source_id)
        operation = run.setdefault("execution_record", {"source_id": source_id})
        if operation["source_id"] != source_id:
            raise ExecutionWriteUncertain("执行记录的数据源发生变化，请核对本地运行记录")
        dates = {"start": run["started_at"]}
        seconds = None
        if run.get("ended_at"):
            dates["end"] = run["ended_at"]
            seconds = max(0, round((datetime.fromisoformat(run["ended_at"].replace("Z", "+00:00"))
                                   - datetime.fromisoformat(run["started_at"].replace("Z", "+00:00"))).total_seconds(), 3))
        properties = {"执行": {"title": rich(run["snapshot"]["title"] + " · " + run["agent"])},
                      "任务": {"relation": [{"id": run["page_id"]}]},
                      "Agent": {"select": {"name": run["agent"]}}, "执行时间": {"date": dates},
                      "开始时间（原始）": {"rich_text": rich(run["started_at"])},
                      "结束时间（原始）": {"rich_text": rich(run.get("ended_at", ""))},
                      "耗时（秒）": {"number": seconds},
                      "结果": {"select": {"name": run.get("target_status", "执行中")}},
                      "触发方式": {"select": {"name": ("自动" + run["automatic"]["kind"] if run.get("automatic") else
                                                   "评论续聊" if run.get("trigger") else "任务派单")}},
                      "机器": {"rich_text": rich(run["machine"])}, "运行 ID": {"rich_text": rich(run["id"])}}
        if not operation.get("page_id"):
            result = self.request("POST", "data_sources/" + source_id + "/query",
                                  {"filter": {"property": "运行 ID", "rich_text": {"equals": run["id"]}}, "page_size": 2})
            matches = result["results"]
            if len(matches) > 1 or result.get("has_more"):
                raise ExecutionWriteUncertain("同一运行 ID 对应多条执行记录，请人工核对")
            if matches:
                links = matches[0].get("properties", {}).get("任务", {}).get("relation", [])
                if len(links) != 1 or links[0]["id"].replace("-", "") != run["page_id"].replace("-", ""):
                    raise ExecutionWriteUncertain("执行记录关联了其他任务，请人工核对")
                operation["page_id"] = matches[0]["id"]
                persist()
            elif operation.get("attempted"):
                raise ExecutionWriteUncertain("执行记录创建结果未确认，可能已删除或尚不可见；暂不重复创建")
            else:
                operation["attempted"] = True
                persist()
                try:
                    result = self.request("POST", "pages", {"parent": {"type": "data_source_id", "data_source_id": source_id},
                                                            "properties": properties})
                except NotionRequestRejected:
                    # There was no remote mutation. The next retry can create after checking for a row.
                    operation.pop("attempted")
                    persist()
                    raise
                operation["page_id"] = result["id"]
                persist()
                return result["id"]
        self.request("PATCH", "pages/" + operation["page_id"], {"properties": properties})
        return operation["page_id"]

    def list_comments(self, page_id):
        comments = []
        cursor = None
        while True:
            path = "comments?block_id=" + page_id + "&page_size=100"
            if cursor:
                path += "&start_cursor=" + urllib.parse.quote(cursor)
            result = self.request("GET", path)
            comments.extend(result["results"])
            if not result.get("has_more"):
                # Notion can give consecutive comments the same timestamp. Keep the API order for ties.
                return sorted(comments, key=lambda c: c.get("created_time", ""))
            cursor = result["next_cursor"]

    def comment_author_is_bot(self, comment):
        actor = comment.get("created_by", {})
        if actor.get("type"):
            return actor["type"] == "bot"
        if not hasattr(self, "_comment_authors"):
            self._comment_authors = {}
        actor_id = actor["id"]
        if actor_id not in self._comment_authors:
            self._comment_authors[actor_id] = self.request("GET", "users/" + actor_id)["type"]
        return self._comment_authors[actor_id] == "bot"

    def children(self, block_id):
        cursor = None
        while True:
            query = "?page_size=100" + ("&start_cursor=" + urllib.parse.quote(cursor) if cursor else "")
            result = self.request("GET", f"blocks/{block_id}/children" + query)
            yield from result["results"]
            if not result.get("has_more"):
                break
            cursor = result["next_cursor"]

    def body(self, page_id):
        supported = {"paragraph", "heading_1", "heading_2", "heading_3", "heading_4", "bulleted_list_item", "numbered_list_item",
                     "to_do", "toggle", "quote", "callout", "code", "table_row", "table", "column", "column_list", "divider", "bookmark", "link_preview", "link_to_page"}
        budget = [2000]
        def walk(block_id, depth=0):
            if depth > 12:
                raise ValueError("正文嵌套超过 12 层")
            lines = []
            for block in self.children(block_id):
                budget[0] -= 1
                if budget[0] < 0:
                    raise ValueError("正文超过 2000 块")
                kind = block["type"]
                data = block.get(kind, {})
                text = text_of(data.get("rich_text", []))
                if depth == 0 and self.is_timeline_section(block):
                    continue
                if kind == "toggle" and text.startswith("Agent result · "):
                    continue
                if kind not in supported:
                    raise ValueError(f"正文含暂不支持的 {kind}；请改为文字或明确的链接")
                if kind == "table_row":
                    text = " | ".join(text_of(cell) for cell in data.get("cells", []))
                if kind in ("bookmark", "link_preview"):
                    text = data.get("url", "")
                if kind == "link_to_page":
                    text = "https://www.notion.so/" + data.get(data.get("type", ""), "")
                # Preserve explicit hyperlinks in task input; do not download them here.
                links = [r.get("href") or r.get("text", {}).get("link", {}).get("url") for r in data.get("rich_text", []) if r.get("href") or r.get("text", {}).get("link")]
                lines.append("  " * depth + text + (" " + " ".join(links) if links else ""))
                if block.get("has_children"):
                    lines.extend(walk(block["id"], depth + 1))
            return lines
        return "\n".join(walk(page_id)).strip()

    def append_blocks(self, parent_id, blocks, *, resume=False):
        existing = list(self.children(parent_id)) if resume else []
        if len(existing) > len(blocks) or any(
            not same_timeline_block(actual, expected) for actual, expected in zip(existing, blocks)
        ):
            raise TimelineWriteUncertain("回复区块与待写入内容不一致，请人工核对")
        for actual, expected in zip(existing, blocks):
            sub = expected.get("_children") or expected[expected["type"]].get("children")
            if sub:
                self.append_blocks(actual["id"], sub, resume=True)

        created_ids = [block["id"] for block in existing]
        for start in range(len(existing), len(blocks), 50):
            chunk = blocks[start:start + 50]
            payload = []
            deferred = []
            for node in chunk:
                sub = node.get("_children")
                clean = {k: v for k, v in node.items() if k != "_children"}
                # Inline leaf children when they fit within one request's nesting limit.
                if (sub and len(sub) <= 50
                        and all("_children" not in child and child.get("type") != "table" for child in sub)):
                    kind = clean["type"]
                    clean = {**clean, kind: {**clean[kind], "children": sub}}
                    deferred.append(None)
                else:
                    deferred.append(sub)
                payload.append(clean)
            result = self.request("PATCH", f"blocks/{parent_id}/children", {"children": payload})
            added = result["results"]
            if len(added) != len(chunk):
                raise TimelineWriteUncertain("Notion 返回的区块数与请求不一致")
            for blk, sub in zip(added, deferred):
                created_ids.append(blk["id"])
                if sub:
                    self.append_blocks(blk["id"], sub)
        return created_ids

    def timeline_author_id(self):
        if not hasattr(self, "_timeline_author"):
            self._timeline_author = self.request("GET", "users/me")["id"]
        return self._timeline_author

    def is_timeline_section(self, block):
        data = block.get("heading_2", {})
        return (block["type"] == "heading_2" and data.get("is_toggleable") is True
                and text_of(data.get("rich_text", [])) == TIMELINE_SECTION_TITLE
                and block.get("created_by", {}).get("id") == self.timeline_author_id())

    def ensure_timeline_section(self, page_id):
        for block in self.children(page_id):
            if self.is_timeline_section(block):
                return block["id"]
        self.timeline_author_id()
        return self.append_blocks(page_id, [heading_block(2, TIMELINE_SECTION_TITLE, toggleable=True)])[0]

    def append_timeline_entry(self, section_id, author, meta, text, operation, persist):
        if operation.get("written"):
            return
        entry = timeline_entry_block(author, meta, text)
        contents = entry.pop("_children")
        # Create the heading and metadata together so a lost receipt can be matched remotely.
        if "entry_id" not in operation:
            candidates = [block for block in self.children(section_id)
                          if same_timeline_block(block, entry)
                          and block.get("created_by", {}).get("id") == self.timeline_author_id()]
            if "entry_baseline" in operation:
                matches = []
                for block in candidates:
                    if block["id"] not in operation["entry_baseline"]:
                        first = next(self.children(block["id"]), None)
                        if first and same_timeline_block(first, contents[0]):
                            matches.append(block["id"])
                if len(matches) != 1:
                    raise TimelineWriteUncertain("回复折叠块未能唯一确认，请人工核对")
                entry_id = matches[0]
            else:
                operation["entry_baseline"] = [block["id"] for block in candidates]
                persist()
                entry["heading_4"]["children"] = contents[:1]
                try:
                    entry_id = self.append_blocks(section_id, [entry])[0]
                except NotionRequestRejected:
                    operation.pop("entry_baseline")
                    persist()
                    raise
            operation["entry_id"] = entry_id
            operation.pop("entry_baseline")
            persist()
        self.append_blocks(operation["entry_id"], contents, resume=True)
        operation["written"] = True
        persist()

    def update(self, page_id, *, status=None, run_id=None, summary=None):
        props = {}
        if status is not None:
            props["状态"] = {"status": {"name": status}}
        if run_id is not None:
            props["最近运行 ID"] = {"rich_text": rich(run_id)}
        if summary is not None:
            props["运行摘要"] = {"rich_text": rich(summary[:1800])}
        return self.request("PATCH", "pages/" + page_id, {"properties": props})

    def result_chunk(self, page_id, marker, content):
        matches = [b for b in self.children(page_id) if b["type"] == "toggle" and text_of(b["toggle"].get("rich_text", [])) == marker]
        if len(matches) > 1:
            raise NotionError("结果标记重复，需要人工对账")
        if matches:
            return matches[0]["id"]
        paragraphs = [{"object": "block", "type": "paragraph", "paragraph": {"rich_text": rich(content[i:i + 1800])}}
                      for i in range(0, len(content), 1800)]
        block = {"object": "block", "type": "toggle", "toggle": {"rich_text": rich(marker), "children": paragraphs}}
        result = self.request("PATCH", f"blocks/{page_id}/children", {"children": [block]})
        return result["results"][0]["id"]

    def comment(self, page_id, marker, message):
        cursor = None
        while True:
            path = "comments?block_id=" + page_id + ("&start_cursor=" + cursor if cursor else "")
            result = self.request("GET", path)
            if any(marker in text_of(c.get("rich_text", [])) for c in result["results"]):
                return
            if not result.get("has_more"):
                break
            cursor = result["next_cursor"]
        self.request("POST", "comments", {"parent": {"page_id": page_id}, "rich_text": rich(marker + "\n" + message)})

    def post_comment(self, page_id, message, operation, persist, discussion_id=None, display_name=None):
        """Keep idempotency receipts locally, without adding visible IDs to comments."""
        with closing(self.comment_requests(page_id, message, operation, persist, discussion_id, display_name)) as steps:
            try:
                request = next(steps)
                while True:
                    try:
                        response = self.request(*request)
                    except Exception as error:
                        request = steps.throw(error)
                    else:
                        request = steps.send(response)
            except StopIteration as done:
                return done.value

    async def post_comment_async(self, page_id, message, operation, persist, discussion_id=None, display_name=None):
        # The event loop still owns the operation and its SQLite writes. Only HTTP runs in a thread.
        with closing(self.comment_requests(page_id, message, operation, persist, discussion_id, display_name)) as steps:
            try:
                request = next(steps)
                while True:
                    try:
                        response = await asyncio.to_thread(self.request, *request)
                    except Exception as error:
                        request = steps.throw(error)
                    else:
                        request = steps.send(response)
            except StopIteration as done:
                return done.value

    def comment_requests(self, page_id, message, operation, persist, discussion_id, display_name):
        if operation.get("comment_id"):
            return operation["comment_id"], operation["remote_discussion_id"]
        comments = []
        cursor = None
        while True:
            path = "comments?block_id=" + page_id
            if cursor:
                path += "&start_cursor=" + urllib.parse.quote(cursor)
            result = yield "GET", path
            comments.extend(result["results"])
            if not result.get("has_more"):
                break
            cursor = result["next_cursor"]
        if "baseline_ids" not in operation:
            me = yield "GET", "users/me"
            owner = me.get("bot", {}).get("owner", {})
            actors = [me["id"]]
            if owner.get("type") == "user" and owner.get("user", {}).get("id"):
                actors.append(owner["user"]["id"])
            operation.update(baseline_ids=[c["id"] for c in comments], message=message,
                             discussion_id=discussion_id, actor_id=me["id"], actor_ids=actors, display_name=display_name)
            persist()
        elif (message != operation["message"] or discussion_id != operation["discussion_id"]
              or display_name != operation.get("display_name")):
            raise CommentWriteUncertain("待回写评论内容或署名发生变化，请核对本地运行记录")
        if operation.get("attempted"):
            matches = [c for c in comments if c["id"] not in operation["baseline_ids"]
                       and text_of(c.get("rich_text", [])) == message
                       and c.get("created_by", {}).get("id") in operation.get("actor_ids", [operation["actor_id"]])
                       and (not display_name or c.get("display_name", {}).get("resolved_name") == display_name)
                       and (not discussion_id or c.get("discussion_id") == discussion_id)]
            if len(matches) != 1:
                raise CommentWriteUncertain("评论写入结果未能唯一确认；可能已解决或删除，请人工核对，暂不重复发送")
            result = matches[0]
        else:
            operation["attempted"] = True
            persist()
            target = {"discussion_id": discussion_id} if discussion_id else {"parent": {"page_id": page_id}}
            payload = {**target, "rich_text": rich(message)}
            if display_name:
                payload["display_name"] = {"type": "custom", "custom": {"name": display_name}}
            try:
                result = yield "POST", "comments", payload
            except NotionRequestRejected:
                # A definite rejection permits a retry. Uncertain writes keep the reconciliation receipt.
                operation.pop("attempted", None)
                operation.pop("baseline_ids", None)
                persist()
                raise
        operation.update(comment_id=result["id"], remote_discussion_id=result["discussion_id"])
        persist()
        return result["id"], result["discussion_id"]
