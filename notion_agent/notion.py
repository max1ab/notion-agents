from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import closing
from datetime import datetime, timedelta, timezone
import http.client
from pathlib import Path
from threading import BoundedSemaphore, Lock
import time
import urllib.error
import urllib.parse
import urllib.request

from .harness_display import (
    FLOW_STAGE_PROPERTY,
    WORKFLOW_HISTORY_SECTION_TITLE,
    WORKFLOW_WAITING_PREFIX,
)
from .images import (
    ImageDownloadError,
    ImageError,
    MAX_IMAGE_BYTES,
    format_image_placeholder,
    image_label,
)
from .timing import record_notion_request, sanitize_notion_path
from .markdown import TIMELINE_SECTION_TITLE, heading_block, paragraph_block, timeline_entry_block


class NotionError(RuntimeError):
    pass


class NotionRequestRejected(NotionError):
    """Notion explicitly rejected the request before applying it."""


class CommentWriteUncertain(NotionError):
    """An attempted comment cannot yet be reconciled; never append blindly."""


class TimelineWriteUncertain(NotionError):
    """An attempted page-body timeline write cannot yet be reconciled; never append blindly."""


class TimelineReconcilePending(NotionError):
    """A timed-out/ambiguous timeline write is waiting for bounded backoff read-back verification."""


class ExecutionWriteUncertain(NotionError):
    """A record create may have succeeded; reconcile before attempting another."""


TIMING_PROPERTIES = {"最近耗时（秒）": "latest_seconds", "累计耗时（秒）": "total_seconds", "执行次数": "execution_count"}
PROJECTS_REQUIRED_FIELDS = (("项目", "title"), ("执行机器", "rich_text"), ("本机目录", "rich_text"))
PROJECTS_WORKTREE_FIELD = "Worktree"
PROJECTS_SCHEMA_TTL_SECONDS = 300
READ_TIMEOUT_SECONDS = 15
WRITE_TIMEOUT_SECONDS = 30
READ_RETRY_DELAYS = (0.5, 1.5)
READ_TIMEOUT_RETRIES = 1
TIMELINE_RECONCILE_DELAYS = (15, 30, 60)
TIMELINE_MAX_WRITE_ATTEMPTS = 2
MIN_REQUEST_INTERVAL_SECONDS = 0.35
MAX_IN_FLIGHT_REQUESTS = 6


def monotonic():
    return time.monotonic()


def utc_now():
    return datetime.now(timezone.utc)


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


def _cached_me(client):
    lock = getattr(client, "_cache_lock", None)
    if lock is not None:
        with lock:
            return getattr(client, "_me_info", None)
    return getattr(client, "_me_info", None)


def _remember_me(client, me):
    if not isinstance(me, dict) or not me.get("id"):
        return
    lock = getattr(client, "_cache_lock", None)
    if lock is not None:
        with lock:
            client._me_info = me
            client._timeline_author = me["id"]
    else:
        client._me_info = me
        client._timeline_author = me["id"]


def _remember_block_edited(client, block):
    if not isinstance(block, dict) or not block.get("id"):
        return
    if edited := block.get("last_edited_time"):
        lock = getattr(client, "_cache_lock", None)
        if lock is not None:
            with lock:
                cache = getattr(client, "_block_edited_times", None)
                if cache is None:
                    cache = client._block_edited_times = {}
                cache[block["id"]] = edited
        else:
            cache = getattr(client, "_block_edited_times", None)
            if cache is None:
                cache = client._block_edited_times = {}
            cache[block["id"]] = edited


def _forget_block_edited(client, block_id):
    lock = getattr(client, "_cache_lock", None)
    if lock is not None:
        with lock:
            cache = getattr(client, "_block_edited_times", None)
            if cache is not None:
                cache.pop(block_id, None)
    else:
        cache = getattr(client, "_block_edited_times", None)
        if cache is not None:
            cache.pop(block_id, None)


def _timeline_entry_fingerprint(author, meta, text):
    return hashlib.sha256(json.dumps([author, meta, text], ensure_ascii=False).encode("utf-8")).hexdigest()


def _clear_timeline_attempt(operation):
    for key in (
        "entry_baseline",
        "entry_baseline_all",
        "entry_section_id",
        "entry_fingerprint",
        "section_last_edited_time",
        "entry_reconcile",
    ):
        operation.pop(key, None)


def _ensure_reconcile_due(state, label):
    next_at = state.get("next_check_at")
    if not next_at:
        return
    try:
        due = datetime.fromisoformat(next_at)
    except ValueError:
        return
    remaining = (due - utc_now()).total_seconds()
    if remaining > 0:
        seconds = max(1, int(remaining + 0.999))
        raise TimelineReconcilePending(f"{label}等待退避核对（剩余约 {seconds} 秒）")


def _advance_empty_reconcile(state, persist, label):
    checks = int(state.get("reconcile_checks", 0))
    total = len(TIMELINE_RECONCILE_DELAYS)
    if checks < total:
        delay = TIMELINE_RECONCILE_DELAYS[checks]
        state["reconcile_checks"] = checks + 1
        state["next_check_at"] = (utc_now() + timedelta(seconds=delay)).isoformat()
        persist()
        raise TimelineReconcilePending(f"{label}第 {checks + 1}/{total} 次核对未见远端写入，{delay} 秒后复核")
    attempts = int(state.get("write_attempts", 1))
    if attempts >= TIMELINE_MAX_WRITE_ATTEMPTS:
        raise TimelineWriteUncertain(
            f"{label}多次超时且经 {total} 次退避核对仍无法确认写入结果，已暂停自动补写，请人工核对"
        )
    return attempts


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


def project_harness(properties):
    if "Harness" not in properties:
        return None
    prop = properties["Harness"]
    if not isinstance(prop, dict) or prop.get("type") != "select":
        raise ValueError("项目表字段 Harness 必须为 select")
    selected = prop.get("select")
    if selected is None:
        return None
    if not isinstance(selected, dict) or not selected.get("name"):
        raise ValueError("项目表字段 Harness 选项无效")
    return selected["name"]


def project_worktree_provider(properties):
    if PROJECTS_WORKTREE_FIELD not in properties:
        return None
    prop = properties[PROJECTS_WORKTREE_FIELD]
    if not isinstance(prop, dict) or prop.get("type") != "checkbox" or not isinstance(prop.get("checkbox"), bool):
        raise ValueError(f"项目表字段 {PROJECTS_WORKTREE_FIELD} 必须为 checkbox")
    return "worktree" if prop["checkbox"] else None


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
            if depth == 0 and (
                notion.is_timeline_section(block)
                or (callable(getattr(notion, "is_workflow_history_section", None))
                    and notion.is_workflow_history_section(block))
            ):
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
    def __init__(
        self,
        token,
        data_source_id,
        parent_property=None,
        *,
        min_request_interval=MIN_REQUEST_INTERVAL_SECONDS,
        max_in_flight=MAX_IN_FLIGHT_REQUESTS,
    ):
        self.token = token
        self.configured_parent_property = parent_property
        self.parent_property = None
        self.source = data_source_id
        self.min_request_interval = max(0.0, float(min_request_interval))
        self.max_in_flight = max(1, int(max_in_flight))
        self.flow_stage_enabled = False
        self.last_request = 0.0
        self.request_lock = Lock()
        self._in_flight_sem = BoundedSemaphore(self.max_in_flight)
        self._cache_lock = Lock()

    def request(self, method, path, body=None):
        """Retry idempotent reads on transient failures and any request on 429.

        Ambiguous mutations must never retry here; they reconcile on next scan.
        """
        retryable_read = is_retryable_read(method, path)
        timeout = READ_TIMEOUT_SECONDS if retryable_read else WRITE_TIMEOUT_SECONDS
        interval = getattr(self, "min_request_interval", MIN_REQUEST_INTERVAL_SECONDS)
        sem = getattr(self, "_in_flight_sem", None)
        endpoint = sanitize_notion_path(path)
        total_start = time.monotonic()
        rate_wait_s = 0.0
        http_s = 0.0
        retry_wait_s = 0.0
        attempts = 0
        rate_limit_attempts = 0
        transient_attempts = 0
        timeout_retries = 0
        last_status = None
        outcome = "error"
        try:
            while True:
                attempts += 1
                if sem is not None:
                    sem.acquire()
                try:
                    with self.request_lock:
                        current = time.monotonic()
                        slot = max(current, self.last_request + interval)
                        self.last_request = slot
                    wait_for_slot = max(0.0, slot - current)
                    if wait_for_slot > 0:
                        sleep_start = time.monotonic()
                        time.sleep(wait_for_slot)
                        rate_wait_s += time.monotonic() - sleep_start
                    req = urllib.request.Request(
                        "https://api.notion.com/v1/" + path,
                        data=json.dumps(body).encode() if body is not None else None,
                        headers={
                            "Authorization": "Bearer " + self.token,
                            "Notion-Version": "2026-03-11",
                            "Content-Type": "application/json",
                        },
                        method=method,
                    )
                    http_start = time.monotonic()
                    try:
                        with urllib.request.urlopen(req, timeout=timeout) as response:
                            last_status = getattr(response, "status", 200)
                            payload = json.load(response)
                            http_s += time.monotonic() - http_start
                            outcome = "ok"
                            return payload
                    except urllib.error.HTTPError as error:
                        http_s += time.monotonic() - http_start
                        status = error.code
                        last_status = status
                        retry_after = error.headers.get("Retry-After") if error.headers else None
                        error.close()
                        if status == 429:
                            if rate_limit_attempts >= 4:
                                outcome = "rejected"
                                raise NotionRequestRejected("Notion 限流，稍后重试") from None
                            delay = _retry_after_seconds(retry_after, 2 ** rate_limit_attempts)
                            with self.request_lock:
                                self.last_request = max(self.last_request, time.monotonic() + delay)
                            rate_limit_attempts += 1
                            retry_delay = delay
                        elif retryable_read and status >= 500 and transient_attempts < len(READ_RETRY_DELAYS):
                            retry_delay = READ_RETRY_DELAYS[transient_attempts]
                            transient_attempts += 1
                        else:
                            if status in (400, 401, 403, 404, 413, 422):
                                outcome = "rejected"
                                failure = NotionRequestRejected
                            else:
                                outcome = "error"
                                failure = NotionError
                            raise failure(f"Notion {method} {path}: HTTP {status}") from None
                    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as error:
                        http_s += time.monotonic() - http_start
                        timed_out = _is_timeout_error(error)
                        if retryable_read and transient_attempts < len(READ_RETRY_DELAYS):
                            if not timed_out or timeout_retries < READ_TIMEOUT_RETRIES:
                                if timed_out:
                                    timeout_retries += 1
                                retry_delay = READ_RETRY_DELAYS[transient_attempts]
                                transient_attempts += 1
                            else:
                                outcome = "timeout"
                                raise NotionError(f"Notion {method} {path}: 网络错误或响应不确定") from None
                        else:
                            outcome = "timeout" if timed_out else "error"
                            raise NotionError(f"Notion {method} {path}: 网络错误或响应不确定") from None
                finally:
                    if sem is not None:
                        sem.release()
                retry_sleep_start = time.monotonic()
                time.sleep(retry_delay)
                retry_wait_s += time.monotonic() - retry_sleep_start
        finally:
            total_ms = (time.monotonic() - total_start) * 1000.0
            record_notion_request(
                method=method,
                endpoint=endpoint,
                duration_ms=total_ms,
                http_ms=http_s * 1000.0,
                rate_wait_ms=rate_wait_s * 1000.0,
                retry_wait_ms=retry_wait_s * 1000.0,
                attempts=attempts,
                retries=max(0, attempts - 1),
                status=last_status,
                outcome=outcome,
            )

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
        self.flow_stage_enabled = schema.get(FLOW_STAGE_PROPERTY, {}).get("type") == "rich_text"
        if FLOW_STAGE_PROPERTY in schema:
            expected[FLOW_STAGE_PROPERTY] = "rich_text"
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
        if PROJECTS_WORKTREE_FIELD in schema and schema[PROJECTS_WORKTREE_FIELD].get("type") != "checkbox":
            self._projects_schema_checked = None
            raise ValueError(f"项目表字段 {PROJECTS_WORKTREE_FIELD} 必须为 checkbox")
        if "Harness" in schema and schema["Harness"].get("type") != "select":
            self._projects_schema_checked = None
            raise ValueError("项目表字段 Harness 必须为 select")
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
                try:
                    worktree_provider = project_worktree_provider(props)
                    harness = project_harness(props)
                except ValueError:
                    self._projects_schema_checked = None
                    raise
                if value(row, "执行机器") != machine_id:
                    continue
                name = value(row, "项目").strip()
                if not name:
                    continue
                path = value(row, "本机目录").strip()
                entry = {"path": path, "notion_page_id": row["id"],
                         "notion_last_edited_time": row.get("last_edited_time"),
                         "name": name, "machine_id": value(row, "执行机器")}
                if harness is not None:
                    entry["harness"] = harness
                if worktree_provider is not None:
                    entry["workspace_provider"] = worktree_provider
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
        total_start = time.monotonic()
        http_s = 0.0
        retry_wait_s = 0.0
        attempts = 0
        last_status = None
        outcome = "error"
        try:
            for attempt in range(3):
                attempts += 1
                req = urllib.request.Request(url, headers={"User-Agent": "notion-agent-server/0.1"}, method="GET")
                http_start = time.monotonic()
                try:
                    with urllib.request.urlopen(req, timeout=30) as response:
                        last_status = getattr(response, "status", 200)
                        chunks = []
                        total = 0
                        while part := response.read(65536):
                            total += len(part)
                            if total > max_bytes:
                                outcome = "rejected"
                                raise ImageDownloadError(f"图片体积超过上限（{max_bytes // (1024 * 1024)} MiB）")
                            chunks.append(part)
                        http_s += time.monotonic() - http_start
                        outcome = "ok"
                        return b"".join(chunks)
                except ImageDownloadError:
                    http_s += time.monotonic() - http_start
                    raise
                except urllib.error.HTTPError as error:
                    http_s += time.monotonic() - http_start
                    status = error.code
                    last_status = status
                    error.close()
                    if status >= 500 and attempt < 2:
                        sleep_start = time.monotonic()
                        time.sleep(0.5 * (attempt + 1))
                        retry_wait_s += time.monotonic() - sleep_start
                        continue
                    outcome = "rejected" if status < 500 else "error"
                    raise ImageDownloadError(f"HTTP {status}", status=status) from None
                except (urllib.error.URLError, TimeoutError, OSError) as error:
                    http_s += time.monotonic() - http_start
                    if attempt < 2:
                        sleep_start = time.monotonic()
                        time.sleep(0.5 * (attempt + 1))
                        retry_wait_s += time.monotonic() - sleep_start
                        continue
                    outcome = "timeout" if _is_timeout_error(error) else "error"
                    raise ImageDownloadError(f"网络错误或超时（{type(error).__name__}）") from None
            raise ImageDownloadError("下载重试次数耗尽")
        finally:
            record_notion_request(
                method="GET",
                endpoint="download_image",
                duration_ms=(time.monotonic() - total_start) * 1000.0,
                http_ms=http_s * 1000.0,
                rate_wait_ms=0.0,
                retry_wait_ms=retry_wait_s * 1000.0,
                attempts=attempts,
                retries=max(0, attempts - 1),
                status=last_status,
                outcome=outcome,
            )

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
        # A completed stage can leave the issue running while its successor waits.
        result_status = run.get("target_status", "执行中")
        if run.get("harness") and run.get("actions") and result_status == "执行中":
            result_status = "待我验收"
        properties = {"执行": {"title": rich(run["snapshot"]["title"] + " · " + run["agent"])},
                      "任务": {"relation": [{"id": run["page_id"]}]},
                      "Agent": {"select": {"name": run["agent"]}}, "执行时间": {"date": dates},
                      "开始时间（原始）": {"rich_text": rich(run["started_at"])},
                      "结束时间（原始）": {"rich_text": rich(run.get("ended_at", ""))},
                      "耗时（秒）": {"number": seconds},
                      "结果": {"select": {"name": result_status}},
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
        actor_id = actor["id"]
        lock = getattr(self, "_cache_lock", None)
        if lock is not None:
            with lock:
                cache = getattr(self, "_comment_authors", None)
                if cache is not None and actor_id in cache:
                    return cache[actor_id] == "bot"
        else:
            cache = getattr(self, "_comment_authors", None)
            if cache is not None and actor_id in cache:
                return cache[actor_id] == "bot"
        actor_type = self.request("GET", "users/" + actor_id)["type"]
        if lock is not None:
            with lock:
                cache = getattr(self, "_comment_authors", None)
                if cache is None:
                    cache = self._comment_authors = {}
                cache[actor_id] = actor_type
        else:
            cache = getattr(self, "_comment_authors", None)
            if cache is None:
                cache = self._comment_authors = {}
            cache[actor_id] = actor_type
        return actor_type == "bot"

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

    def append_blocks(self, parent_id, blocks, *, resume=False, operation=None, persist=None):
        body_state = None
        retry_attempts = 0
        if resume and operation is not None and persist is not None:
            candidate_state = operation.get("body_attempt")
            if isinstance(candidate_state, dict) and candidate_state.get("parent_id") == parent_id:
                body_state = candidate_state
                _ensure_reconcile_due(body_state, "回复正文区块写入")
        existing = list(self.children(parent_id)) if resume else []
        if len(existing) > len(blocks) or any(
            not same_timeline_block(actual, expected) for actual, expected in zip(existing, blocks)
        ):
            raise TimelineWriteUncertain("回复区块与待写入内容不一致，请人工核对")
        if body_state is not None:
            baseline_len = int(body_state.get("baseline_len", 0))
            target_len = int(body_state.get("target_len", baseline_len))
            if len(existing) >= target_len:
                operation.pop("body_attempt", None)
                persist()
            elif len(existing) > baseline_len:
                raise TimelineWriteUncertain("回复正文批次仅部分写入，无法确认结果，请人工核对")
            elif len(existing) < baseline_len:
                raise TimelineWriteUncertain("回复正文已有区块减少，无法确认结果，请人工核对")
            else:
                retry_attempts = _advance_empty_reconcile(body_state, persist, "回复正文区块写入") + 1
                operation.pop("body_attempt", None)
                persist()
        for actual, expected in zip(existing, blocks):
            sub = expected.get("_children") or expected[expected["type"]].get("children")
            if sub:
                self.append_blocks(actual["id"], sub, resume=True, operation=operation, persist=persist)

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
            if operation is not None and persist is not None:
                attempts_for_batch = retry_attempts if (start == len(existing) and retry_attempts) else 1
                operation["body_attempt"] = {
                    "parent_id": parent_id,
                    "baseline_len": start,
                    "target_len": start + len(chunk),
                    "write_attempts": attempts_for_batch,
                    "reconcile_checks": 0,
                    "next_check_at": None,
                }
                persist()
            _forget_block_edited(self, parent_id)
            try:
                result = self.request("PATCH", f"blocks/{parent_id}/children", {"children": payload})
            except NotionRequestRejected:
                if operation is not None and persist is not None:
                    operation.pop("body_attempt", None)
                    persist()
                raise
            if operation is not None and persist is not None:
                operation.pop("body_attempt", None)
                persist()
            added = result["results"]
            if len(added) != len(chunk):
                raise TimelineWriteUncertain("Notion 返回的区块数与请求不一致")
            for blk, sub in zip(added, deferred):
                _remember_block_edited(self, blk)
                created_ids.append(blk["id"])
                if sub:
                    self.append_blocks(blk["id"], sub, operation=operation, persist=persist)
        return created_ids

    def timeline_author_id(self):
        lock = getattr(self, "_cache_lock", None)
        if lock is not None:
            with lock:
                author = getattr(self, "_timeline_author", None)
        else:
            author = getattr(self, "_timeline_author", None)
        if author is not None:
            return author
        me = self.request("GET", "users/me")
        _remember_me(self, me)
        return me["id"]

    def is_timeline_section(self, block):
        data = block.get("heading_2", {})
        return (block["type"] == "heading_2" and data.get("is_toggleable") is True
                and text_of(data.get("rich_text", [])) == TIMELINE_SECTION_TITLE
                and block.get("created_by", {}).get("id") == self.timeline_author_id())

    def is_workflow_history_section(self, block):
        data = block.get("heading_2", {})
        return (block["type"] == "heading_2" and data.get("is_toggleable") is True
                and text_of(data.get("rich_text", [])) == WORKFLOW_HISTORY_SECTION_TITLE
                and block.get("created_by", {}).get("id") == self.timeline_author_id())

    def is_workflow_waiting_block(self, block):
        if block.get("type") != "paragraph":
            return False
        text = text_of(block.get("paragraph", {}).get("rich_text", []))
        return text.startswith(WORKFLOW_WAITING_PREFIX)

    def ensure_workflow_history_section(self, page_id, *, operation=None, persist=None):
        if operation is not None and operation.get("section_id"):
            return operation["section_id"]
        section_state = None
        if operation is not None and persist is not None:
            candidate_state = operation.get("section_attempt")
            if isinstance(candidate_state, dict):
                section_state = candidate_state
                _ensure_reconcile_due(section_state, "「流程历史」折叠区创建")
        sections = [block for block in self.children(page_id) if self.is_workflow_history_section(block)]
        if len(sections) > 1:
            raise TimelineWriteUncertain("任务页存在多个「流程历史」折叠区，请人工核对")
        if sections:
            _remember_block_edited(self, sections[0])
            if operation is not None and persist is not None:
                operation.pop("section_attempt", None)
                operation["section_id"] = sections[0]["id"]
                persist()
            return sections[0]["id"]
        self.timeline_author_id()
        if operation is not None and persist is not None:
            prev_attempts = (
                _advance_empty_reconcile(section_state, persist, "「流程历史」折叠区创建")
                if section_state is not None else 0
            )
            operation["section_attempt"] = {
                "write_attempts": prev_attempts + 1,
                "reconcile_checks": 0,
                "next_check_at": None,
            }
            persist()
            try:
                section_id = self.append_blocks(
                    page_id, [heading_block(2, WORKFLOW_HISTORY_SECTION_TITLE, toggleable=True)]
                )[0]
            except NotionRequestRejected:
                operation.pop("section_attempt", None)
                persist()
                raise
            operation.pop("section_attempt", None)
            operation["section_id"] = section_id
            persist()
            return section_id
        return self.append_blocks(page_id, [heading_block(2, WORKFLOW_HISTORY_SECTION_TITLE, toggleable=True)])[0]

    def update_block(self, block_id, block):
        kind = block["type"]
        return self.request("PATCH", f"blocks/{block_id}", {kind: block[kind]})

    def sync_workflow_history_entry(self, page_id, entry_line, waiting_line, operation, persist):
        """Append this run's history line and update/append the trailing waiting line without deleting prior rows."""
        if operation.get("entry_written") and operation.get("waiting_text") == waiting_line:
            return
        section_id = self.ensure_workflow_history_section(page_id, operation=operation, persist=persist)
        entry_block = paragraph_block(entry_line, color="default", parse_md=False)
        waiting_block = paragraph_block(waiting_line, color="gray", parse_md=False) if waiting_line else None

        # Step 1: record this run's completed stage row once (never overwrite or delete prior completed rows).
        if not operation.get("entry_written"):
            entry_attempt = operation.get("entry_attempt")
            prev_attempts = 0
            if isinstance(entry_attempt, dict) and entry_attempt.get("mode") == "append":
                _ensure_reconcile_due(entry_attempt, "流程历史行写入")
                existing = list(self.children(section_id))
                baseline = set(entry_attempt.get("baseline_ids") or ())
                new_blocks = [block for block in existing if block["id"] not in baseline]
                expected_count = 2 if entry_attempt.get("with_waiting") else 1
                if not new_blocks:
                    prev_attempts = _advance_empty_reconcile(entry_attempt, persist, "流程历史行写入")
                    operation.pop("entry_attempt", None)
                    persist()
                elif (len(new_blocks) < expected_count
                      and same_timeline_block(new_blocks[0], entry_block)):
                    # Legacy 2-block batch partially visible: wait for remaining block rather than appending a duplicate.
                    _advance_empty_reconcile(entry_attempt, persist, "流程历史行写入")
                    raise TimelineWriteUncertain("流程历史批量写入仅部分可见，请人工核对")
                elif (len(new_blocks) == expected_count
                      and same_timeline_block(new_blocks[0], entry_block)
                      and (expected_count == 1
                           or (waiting_block is not None and same_timeline_block(new_blocks[1], waiting_block)))):
                    operation["entry_block_id"] = new_blocks[0]["id"]
                    operation["entry_written"] = True
                    if expected_count == 2:
                        operation["waiting_block_id"] = new_blocks[1]["id"]
                        operation["waiting_text"] = waiting_line
                    operation.pop("entry_attempt", None)
                    persist()
                else:
                    raise TimelineWriteUncertain("流程历史存在未确认的新增区块，请人工核对")
            elif isinstance(entry_attempt, dict) and entry_attempt.get("mode") == "update":
                target_id = entry_attempt.get("target_block_id")
                existing = list(self.children(section_id))
                target = next((block for block in existing if block["id"] == target_id), None)
                if target is None:
                    raise TimelineWriteUncertain("流程历史待更新区块不存在，请人工核对")
                if not same_timeline_block(target, entry_block):
                    self.update_block(target_id, entry_block)
                operation["entry_block_id"] = target_id
                operation["entry_written"] = True
                operation.pop("entry_attempt", None)
                persist()
            else:
                existing = list(self.children(section_id))

            if not operation.get("entry_written"):
                if existing and self.is_workflow_waiting_block(existing[-1]):
                    target_id = existing[-1]["id"]
                    operation["entry_attempt"] = {"mode": "update", "target_block_id": target_id}
                    persist()
                    try:
                        self.update_block(target_id, entry_block)
                    except NotionRequestRejected:
                        operation.pop("entry_attempt", None)
                        persist()
                        raise
                    operation["entry_block_id"] = target_id
                    operation["entry_written"] = True
                    operation.pop("entry_attempt", None)
                    persist()
                else:
                    # Append only the single stage entry here; Step 2 appends the waiting line separately
                    # so a lost response can never leave a 2-block batch partially visible.
                    operation["entry_attempt"] = {
                        "mode": "append",
                        "baseline_ids": [block["id"] for block in existing],
                        "write_attempts": prev_attempts + 1,
                        "reconcile_checks": 0,
                        "next_check_at": None,
                    }
                    persist()
                    try:
                        created = self.append_blocks(section_id, [entry_block])
                    except NotionRequestRejected:
                        operation.pop("entry_attempt", None)
                        persist()
                        raise
                    operation["entry_block_id"] = created[0]
                    operation["entry_written"] = True
                    operation.pop("entry_attempt", None)
                    persist()

        # Step 2: ensure the single trailing waiting line matches waiting_line.
        # Never reuse or overwrite this run's entry_block_id even if a stale read-back still shows old text.
        if waiting_block is None or operation.get("waiting_text") == waiting_line:
            return
        entry_block_id = operation.get("entry_block_id")
        waiting_attempt = operation.get("waiting_attempt")
        prev_waiting_attempts = 0
        if isinstance(waiting_attempt, dict) and waiting_attempt.get("mode") == "append":
            _ensure_reconcile_due(waiting_attempt, "流程历史等待节点写入")
            existing = list(self.children(section_id))
            baseline = set(waiting_attempt.get("baseline_ids") or ())
            if entry_block_id:
                baseline.add(entry_block_id)
            new_blocks = [block for block in existing if block["id"] not in baseline]
            if not new_blocks:
                prev_waiting_attempts = _advance_empty_reconcile(waiting_attempt, persist, "流程历史等待节点写入")
                operation.pop("waiting_attempt", None)
                persist()
            elif len(new_blocks) == 1 and same_timeline_block(new_blocks[0], waiting_block):
                operation["waiting_block_id"] = new_blocks[0]["id"]
                operation["waiting_text"] = waiting_line
                operation.pop("waiting_attempt", None)
                persist()
                return
            else:
                raise TimelineWriteUncertain("流程历史等待节点写入结果未确认，请人工核对")
        else:
            existing = list(self.children(section_id))

        waiting_target = None
        known_waiting_id = operation.get("waiting_block_id")
        if known_waiting_id and known_waiting_id != entry_block_id:
            waiting_target = next((block for block in existing if block["id"] == known_waiting_id), None)
        if (waiting_target is None and existing
                and existing[-1]["id"] != entry_block_id
                and self.is_workflow_waiting_block(existing[-1])):
            waiting_target = existing[-1]
        if waiting_target is not None:
            if not same_timeline_block(waiting_target, waiting_block):
                self.update_block(waiting_target["id"], waiting_block)
            operation["waiting_block_id"] = waiting_target["id"]
            operation["waiting_text"] = waiting_line
            persist()
            return

        baseline_ids = [block["id"] for block in existing]
        if entry_block_id and entry_block_id not in baseline_ids:
            baseline_ids.append(entry_block_id)
        operation["waiting_attempt"] = {
            "mode": "append",
            "baseline_ids": baseline_ids,
            "write_attempts": prev_waiting_attempts + 1,
            "reconcile_checks": 0,
            "next_check_at": None,
        }
        persist()
        try:
            created = self.append_blocks(section_id, [waiting_block])
        except NotionRequestRejected:
            operation.pop("waiting_attempt", None)
            persist()
            raise
        operation["waiting_block_id"] = created[0]
        operation["waiting_text"] = waiting_line
        operation.pop("waiting_attempt", None)
        persist()

    def ensure_timeline_section(self, page_id, *, operation=None, persist=None):
        section_state = None
        if operation is not None and persist is not None:
            candidate_state = operation.get("section_attempt")
            if isinstance(candidate_state, dict):
                section_state = candidate_state
                _ensure_reconcile_due(section_state, "「对话记录」折叠区创建")
        sections = [block for block in self.children(page_id) if self.is_timeline_section(block)]
        if len(sections) > 1:
            raise TimelineWriteUncertain("任务页存在多个「对话记录」折叠区，请人工核对")
        if sections:
            _remember_block_edited(self, sections[0])
            if operation is not None and operation.pop("section_attempt", None) is not None and persist is not None:
                persist()
            return sections[0]["id"]
        self.timeline_author_id()
        if operation is not None and persist is not None:
            prev_attempts = (
                _advance_empty_reconcile(section_state, persist, "「对话记录」折叠区创建")
                if section_state is not None else 0
            )
            operation["section_attempt"] = {
                "write_attempts": prev_attempts + 1,
                "reconcile_checks": 0,
                "next_check_at": None,
            }
            persist()
            try:
                section_id = self.append_blocks(page_id, [heading_block(2, TIMELINE_SECTION_TITLE, toggleable=True)])[0]
            except NotionRequestRejected:
                operation.pop("section_attempt", None)
                persist()
                raise
            operation.pop("section_attempt", None)
            persist()
            return section_id
        return self.append_blocks(page_id, [heading_block(2, TIMELINE_SECTION_TITLE, toggleable=True)])[0]

    def append_timeline_entry(self, section_id, author, meta, text, operation, persist):
        if operation.get("written"):
            return
        entry = timeline_entry_block(author, meta, text)
        contents = entry.pop("_children")
        fingerprint = _timeline_entry_fingerprint(author, meta, text)
        # Create the heading and metadata together so a lost receipt can be matched remotely.
        if "entry_id" not in operation:
            if "entry_baseline" in operation:
                reconcile_state = operation.setdefault("entry_reconcile", {
                    "write_attempts": 1,
                    "reconcile_checks": 0,
                    "next_check_at": None,
                })
                _ensure_reconcile_due(reconcile_state, "对话记录回复块创建")
            author_id = self.timeline_author_id()
            current_children = list(self.children(section_id))
            entry_id = None
            prev_attempts = 0
            if "entry_baseline" in operation:
                if operation.get("entry_section_id") and operation["entry_section_id"] != section_id:
                    raise TimelineWriteUncertain("对话记录折叠区发生变化，请人工核对")
                if operation.get("entry_fingerprint") and operation["entry_fingerprint"] != fingerprint:
                    raise TimelineWriteUncertain("待回写对话记录内容发生变化，请人工核对")
                baseline_set = set(operation["entry_baseline"])
                if operation.get("entry_baseline_all"):
                    observed = current_children
                else:
                    # Legacy receipt recorded only matching heading_4 blocks.
                    observed = [block for block in current_children
                                if same_timeline_block(block, entry)
                                and block.get("created_by", {}).get("id") == author_id]
                observed_ids = {block["id"] for block in observed}
                missing_baseline = baseline_set - observed_ids
                new_blocks = [block for block in observed if block["id"] not in baseline_set]
                if not new_blocks:
                    # Remote empty on read-back: first rule out mutation, then wait through bounded backoff.
                    if missing_baseline:
                        raise TimelineWriteUncertain("对话记录原有区块发生变化，无法确认上次写入结果，请人工核对")
                    prev_edited = operation.get("section_last_edited_time")
                    curr_edited = getattr(self, "_block_edited_times", {}).get(section_id)
                    if prev_edited and curr_edited and curr_edited != prev_edited:
                        raise TimelineWriteUncertain("对话记录折叠区在写入异常后发生变化，但未找到对应回复块，请人工核对")
                    reconcile_state = operation.setdefault("entry_reconcile", {
                        "write_attempts": 1,
                        "reconcile_checks": 0,
                        "next_check_at": None,
                    })
                    prev_attempts = _advance_empty_reconcile(reconcile_state, persist, "对话记录回复块创建")
                    # Confirmed not applied after full bounded backoff: clear stale baseline for one safe retry.
                    _clear_timeline_attempt(operation)
                    persist()
                else:
                    matches = []
                    other_blocks = []
                    for block in new_blocks:
                        if (same_timeline_block(block, entry)
                                and block.get("created_by", {}).get("id") == author_id):
                            first = next(self.children(block["id"]), None)
                            if first and same_timeline_block(first, contents[0]):
                                matches.append(block["id"])
                                continue
                        other_blocks.append(block)
                    if len(matches) == 1 and not any(
                            b.get("created_by", {}).get("id") == author_id for b in other_blocks):
                        # Case 2 (applied, receipt lost or delayed-visible): reuse the confirmed remote toggle.
                        entry_id = matches[0]
                    elif len(matches) > 1:
                        raise TimelineWriteUncertain("检测到多条匹配的回复折叠块，请人工核对")
                    else:
                        raise TimelineWriteUncertain("对话记录存在未确认的新增区块，无法确认上次写入结果，请人工核对")
            if entry_id is None:
                operation["entry_baseline"] = [block["id"] for block in current_children]
                operation["entry_baseline_all"] = True
                operation["entry_section_id"] = section_id
                operation["entry_fingerprint"] = fingerprint
                operation["entry_reconcile"] = {
                    "write_attempts": prev_attempts + 1,
                    "reconcile_checks": 0,
                    "next_check_at": None,
                }
                if curr_edited := getattr(self, "_block_edited_times", {}).get(section_id):
                    operation["section_last_edited_time"] = curr_edited
                else:
                    operation.pop("section_last_edited_time", None)
                persist()
                entry["heading_4"]["children"] = contents[:1]
                try:
                    entry_id = self.append_blocks(section_id, [entry])[0]
                except NotionRequestRejected:
                    _clear_timeline_attempt(operation)
                    persist()
                    raise
            operation["entry_id"] = entry_id
            _clear_timeline_attempt(operation)
            persist()
        self.append_blocks(operation["entry_id"], contents, resume=True, operation=operation, persist=persist)
        operation["written"] = True
        persist()

    def update(self, page_id, *, status=None, run_id=None, summary=None, flow_stage=None):
        props = {}
        if status is not None:
            props["状态"] = {"status": {"name": status}}
        if run_id is not None:
            props["最近运行 ID"] = {"rich_text": rich(run_id)}
        if summary is not None:
            props["运行摘要"] = {"rich_text": rich(summary[:1800])}
        if flow_stage is not None and getattr(self, "flow_stage_enabled", False):
            props[FLOW_STAGE_PROPERTY] = {"rich_text": rich(flow_stage[:1800])}
        if not props:
            return {}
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
            me = _cached_me(self)
            if me is None:
                me = yield "GET", "users/me"
                _remember_me(self, me)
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
