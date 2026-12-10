from __future__ import annotations

import asyncio
import json
from contextlib import closing
from datetime import datetime
import http.client
from pathlib import Path
from threading import Lock
import time
import urllib.error
import urllib.parse
import urllib.request

from .images import (
    ImageDownloadError,
    ImageError,
    MAX_IMAGE_BYTES,
    format_image_placeholder,
    image_label,
)
from .markdown import TIMELINE_SECTION_TITLE, heading_block, timeline_entry_block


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
PROJECTS_REQUIRED_FIELDS = (("项目", "title"), ("执行机器", "rich_text"), ("本机目录", "rich_text"))
PROJECTS_SCHEMA_TTL_SECONDS = 300
READ_TIMEOUT_SECONDS = 15
WRITE_TIMEOUT_SECONDS = 30
READ_RETRY_DELAYS = (0.5, 1.5)
READ_TIMEOUT_RETRIES = 1


def monotonic():
    return time.monotonic()


def is_retryable_read(method, path):
    clean = path.split("?", 1)[0]
    return method == "GET" or (method == "POST" and clean.endswith("/query"))


def _is_timeout_error(error):
    return isinstance(error, TimeoutError) or (
        isinstance(error, urllib.error.URLError) and isinstance(error.reason, TimeoutError)
    )


def _retry_after_seconds(value, fallback):
    if value is not None:
        try:
            parsed = float(value)
            if parsed >= 0:
                return min(parsed, 60.0)
        except ValueError:
            pass
    return min(float(fallback), 60.0)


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


def _read_body(notion, page_id, *, allow_images=False, start_index=1, source="body"):
    supported = {"paragraph", "heading_1", "heading_2", "heading_3", "heading_4", "bulleted_list_item", "numbered_list_item",
                 "to_do", "toggle", "quote", "callout", "code", "table_row", "table", "column", "column_list", "divider", "bookmark", "link_preview", "link_to_page"}
    budget = [2000]
    images = []
    def walk(block_id, depth=0):
        if depth > 12:
            raise ValueError("正文嵌套超过 12 层")
        lines = []
        for block in notion.children(block_id):
            budget[0] -= 1
            if budget[0] < 0:
                raise ValueError("正文超过 2000 块")
            kind = block["type"]
            data = block.get(kind, {})
            text = text_of(data.get("rich_text", []))
            if depth == 0 and notion.is_timeline_section(block):
                continue
            if kind == "toggle" and text.startswith("Agent result · "):
                continue
            if kind == "image" and allow_images:
                index = start_index + len(images)
                caption = text_of(data.get("caption", [])).strip()
                image_type = data.get("type") or "未知"
                item = {
                    "index": index,
                    "source": source,
                    "block_id": block["id"],
                    "last_edited_time": block.get("last_edited_time") or "",
                    "caption": caption,
                    "image_type": image_type,
                }
                if image_type != "file":
                    raise ImageError(f"{image_label(item)}不是直接上传到 Notion 的图片（类型：{image_type}）；首版仅支持直接上传的 PNG/JPEG")
                file_info = data.get("file") or {}
                url = file_info.get("url") or ""
                if not url:
                    raise ImageError(f"{image_label(item)}缺少下载地址")
                item["url"] = url
                item["expiry_time"] = file_info.get("expiry_time") or ""
                images.append(item)
                lines.append("  " * depth + format_image_placeholder(index, block["id"], caption))
                if block.get("has_children"):
                    lines.extend(walk(block["id"], depth + 1))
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
    return "\n".join(walk(page_id)).strip(), images


class Notion:
    def __init__(self, token, data_source_id, parent_property=None):
        self.token = token
        self.configured_parent_property = parent_property
        self.parent_property = None
        self.source = data_source_id
        self.last_request = 0.0
        self.request_lock = Lock()

    def request(self, method, path, body=None):
        """Retry idempotent reads on transient failures and any request on 429.

        Ambiguous mutations must never retry here; they reconcile on next scan.
        """
        retryable_read = is_retryable_read(method, path)
        timeout = READ_TIMEOUT_SECONDS if retryable_read else WRITE_TIMEOUT_SECONDS
        rate_limit_attempts = 0
        transient_attempts = 0
        timeout_retries = 0
        while True:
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
                with urllib.request.urlopen(req, timeout=timeout) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                status = error.code
                retry_after = error.headers.get("Retry-After") if error.headers else None
                error.close()
                if status == 429:
                    if rate_limit_attempts >= 4:
                        raise NotionRequestRejected("Notion 限流，稍后重试") from None
                    time.sleep(_retry_after_seconds(retry_after, 2 ** rate_limit_attempts))
                    rate_limit_attempts += 1
                    continue
                if retryable_read and status >= 500 and transient_attempts < len(READ_RETRY_DELAYS):
                    time.sleep(READ_RETRY_DELAYS[transient_attempts])
                    transient_attempts += 1
                    continue
                failure = NotionRequestRejected if status in (400, 401, 403, 404, 413, 422) else NotionError
                raise failure(f"Notion {method} {path}: HTTP {status}") from None
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as error:
                if retryable_read and transient_attempts < len(READ_RETRY_DELAYS):
                    if not _is_timeout_error(error) or timeout_retries < READ_TIMEOUT_RETRIES:
                        if _is_timeout_error(error):
                            timeout_retries += 1
                        time.sleep(READ_RETRY_DELAYS[transient_attempts])
                        transient_attempts += 1
                        continue
                raise NotionError(f"Notion {method} {path}: 网络错误或响应不确定") from None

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

    def _check_projects_schema(self, source_id):
        schema = self.request("GET", "data_sources/" + source_id)["properties"]
        for name, kind in PROJECTS_REQUIRED_FIELDS:
            if schema.get(name, {}).get("type") != kind:
                self._projects_schema_checked = None
                raise ValueError(f"项目表字段 {name} 必须为 {kind}")
        self._projects_schema_checked = (source_id, monotonic())

    def _projects_schema_fresh(self, source_id):
        checked = getattr(self, "_projects_schema_checked", None)
        return (checked is not None and checked[0] == source_id
                and (monotonic() - checked[1]) < PROJECTS_SCHEMA_TTL_SECONDS)

    def projects(self, source_id, machine_id, by_id=False):
        fresh = self._projects_schema_fresh(source_id)
        if not fresh:
            self._check_projects_schema(source_id)
        body = {"filter": {"property": "执行机器", "rich_text": {"equals": machine_id}}, "page_size": 100}
        projects = {}
        saw_rows = False
        while True:
            try:
                result = self.request("POST", f"data_sources/{source_id}/query", body)
            except NotionRequestRejected:
                if fresh:
                    self._projects_schema_checked = None
                    self._check_projects_schema(source_id)
                raise
            for row in result["results"]:
                if row.get("archived") or row.get("in_trash"):
                    continue
                saw_rows = True
                props = row.get("properties", {})
                for name, kind in PROJECTS_REQUIRED_FIELDS:
                    if props.get(name, {}).get("type") != kind:
                        self._projects_schema_checked = None
                        raise ValueError(f"项目表字段 {name} 必须为 {kind}")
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
                break
            body["start_cursor"] = result["next_cursor"]
        nonempty = getattr(self, "_projects_nonempty", None)
        if nonempty is None:
            nonempty = self._projects_nonempty = set()
        if not saw_rows and fresh and source_id in nonempty:
            self._projects_schema_checked = None
            self._check_projects_schema(source_id)
        if projects:
            nonempty.add(source_id)
        else:
            nonempty.discard(source_id)
        return projects

    def page(self, page_id):
        return self.request("GET", "pages/" + page_id)

    def block(self, block_id):
        return self.request("GET", "blocks/" + block_id)

    def image_block_url(self, block_id):
        blk = self.block(block_id)
        if blk.get("type") != "image":
            raise ImageError(f"图片（块 {block_id}）类型已变更，不再是 image 块")
        data = blk.get("image") or {}
        image_type = data.get("type") or "未知"
        if image_type != "file":
            raise ImageError(f"图片（块 {block_id}）不是直接上传到 Notion 的图片（类型：{image_type}）；首版仅支持直接上传的 PNG/JPEG")
        url = (data.get("file") or {}).get("url") or ""
        if not url:
            raise ImageError(f"图片（块 {block_id}）缺少下载地址")
        return url, blk.get("last_edited_time") or ""

    def download_image(self, url, *, max_bytes=MAX_IMAGE_BYTES):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme.lower() not in ("https", "http"):
            raise ImageDownloadError(f"不支持的下载地址协议：{parsed.scheme or '空'}")
        for attempt in range(3):
            req = urllib.request.Request(url, headers={"User-Agent": "notion-agent-server/0.1"}, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=30) as response:
                    chunks = []
                    total = 0
                    while part := response.read(65536):
                        total += len(part)
                        if total > max_bytes:
                            raise ImageDownloadError(f"图片体积超过上限（{max_bytes // (1024 * 1024)} MiB）")
                        chunks.append(part)
                    return b"".join(chunks)
            except ImageDownloadError:
                raise
            except urllib.error.HTTPError as error:
                status = error.code
                error.close()
                if status >= 500 and attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise ImageDownloadError(f"HTTP {status}", status=status) from None
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise ImageDownloadError(f"网络错误或超时（{type(error).__name__}）") from None
        raise ImageDownloadError("下载重试次数耗尽")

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
        return _read_body(self, page_id, allow_images=False)[0]

    def body_with_images(self, page_id, *, start_index=1, source="body"):
        return _read_body(self, page_id, allow_images=True, start_index=start_index, source=source)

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
