from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
from threading import Lock
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import agy, harness_runtime as harness, workspace
from .config import AGENT_NAMES, load
from .delivery import Delivery
from .harness_display import claim_flow_stage, stopped_flow_stage, sync_run_workflow_history
from .errors import (
    can_safely_auto_retry,
    classify_run_failure,
    format_failure_markdown,
    format_failure_reply_notice,
)
from .executors import get_executor
from .harnesses.single import AGENT_ALIASES, AGENT_ALIAS_PATTERN
from .images import ImageCache, ImageError, image_capability_error, image_label
from .lifecycle import (
    CARD_OPEN,
    CLOSED,
    CLOSED_STATUSES,
    Lifecycle,
    compute_reopen_cutoff,
    is_closed_status,
)
from .notion import (
    assignee,
    assignee_property,
    value,
    project_key,
    project_harness,
    project_worktree_provider,
    text_of,
    NotionError,
    NotionRequestRejected,
)
from .permissions import resolve_permission_policy
from .prompt import prompt_for, protocol_for
from .progress import (
    PROGRESS_FILENAME,
    PROGRESS_MESSAGE,
    ProgressTracker,
    elapsed_seconds,
    format_claim_retry_summary,
    format_claim_summary,
    format_execution_retry_summary,
    format_running_progress_summary,
    parse_iso,
)
from .runners import (
    child_environment,
    codex_app_server_args,
    disable_memory_args_for,
    execute,
    json_events,
    process_alive,
    parse_events,
)
from .store import recorded_triggers, run_triggers, updates_issue_status
from .timing import (
    RequestAccumulator,
    elapsed_ms,
    emit_timing,
    estimate_wall_clock_ms,
    timing_scope,
)

log = logging.getLogger(__name__)
SESSION_MISMATCH = "CLI 未确认恢复指定的原会话"
COMMENT_READ_BATCH_SIZE = 6
CLAIM_CONCURRENCY = 4
DELIVERY_CONCURRENCY = 3
TRANSIENT_BACKOFF_CAP_SECONDS = 60
EXECUTION_RETRY_DELAYS = (5, 15)
RETRY_VERIFY_DELAYS = (5, 15)
RETRY_VERIFY_UNKNOWN = "__retry_verify_unknown__"
CLAIM_UPDATE_FAILURE = "更新 Notion 接单状态"


def next_poll_delay(poll_seconds, elapsed):
    """Avoid sleeping a full extra poll interval after a slow scan completes."""
    return max(0.0, float(poll_seconds) - max(0.0, float(elapsed)))


def scan_retry_delay(poll_seconds, failures, error):
    """Recover quickly from transient network/5xx blips; stay polite on rejections/config errors."""
    if isinstance(error, NotionError) and not isinstance(error, NotionRequestRejected):
        cap = max(poll_seconds, TRANSIENT_BACKOFF_CAP_SECONDS)
        base = max(min(poll_seconds / 2, 15), 1)
        exponent = max(failures - 1, 0)
    else:
        cap = 300
        base = poll_seconds
        exponent = max(failures, 1)
    if exponent >= math.log2(cap / base):
        return cap
    return max(base * 2 ** exponent, 1)

# A sealed run waiting for reconciliation blocks only its own issue, silently.
WAITING = "存在未结束的本地运行，等待对账"
MANUAL = "未指定自动执行的 Agent"


def now():
    return datetime.now(timezone.utc).isoformat()


def monotonic():
    return time.monotonic()


def format_timeline_time(iso_text):
    if not iso_text:
        return datetime.now().strftime("%Y-%m-%d %H:%M")
    try:
        dt = datetime.fromisoformat(iso_text.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(iso_text)[:16]


def timeline_stage_label(run, *, succeeded):
    if run.get("harness") and run.get("target_status") == "执行中":
        return "阶段完成"
    ok = succeeded and (not updates_issue_status(run) or run.get("target_status") == "待我验收")
    if automatic := run.get("automatic"):
        label = "自动" + automatic["kind"]
        return label if ok else f"{label} · 需处理"
    if run.get("trigger") or run.get("resume_session_id"):
        return "续聊回复" if ok else "续聊回复 · 需处理"
    return "首轮交付" if run.get("target_status") == "待我验收" else "首轮回复 · 需处理"


def no_session_created(run):
    if (any(run.get(key) for key in ("session_id", "resume_session_id", "pid", "process_stamp", "command",
                                     "answer", "protocol_success", "protocol_error"))
            or run.get("exit_code") is not None):
        return False
    if run.get("prelaunch_failure"):
        return True
    # Older workers sealed this exact notice error before calling the runner.
    return (run.get("delivery_format") in ("conversation", "page_timeline") and run.get("target_status") == "需处理"
            and "claim" in run.get("comment_operations", {})
            and (run.get("error") or "").startswith(("NotionError: Notion GET users/me: ",
                                                      "NotionRequestRejected: Notion GET users/me: ")))


def bound_workspace_run(history):
    """Return the run that binds this card's workspace mode and directory, if any."""
    bound = next((r for r in reversed(history) if r.get("workspace_ready")), None)
    if bound is not None:
        return bound
    return next((r for r in reversed(history)
                 if not r.get("workspace_branch") and not no_session_created(r)), None)


def comment_during_run(comment, run, since):
    created = datetime.fromisoformat(comment["created_time"].replace("Z", "+00:00"))
    started = datetime.fromisoformat(run["started_at"])
    baseline = run.get("initial_comment_ids")
    if baseline is None:
        if created < max(started, since):
            return False
    elif comment["id"] in baseline or created < started.replace(second=0, microsecond=0):
        return False
    ended = run.get("ended_at")
    return not ended or created <= datetime.fromisoformat(ended)


def locked_sessions(history, agent):
    """Return session IDs explicitly confirmed as permanently locked for this agent."""
    locked = set()
    for run in history:
        if run.get("agent") != agent:
            continue
        failure = run.get("failure") or {}
        if run.get("session_locked") or failure.get("session_locked"):
            for sid in (run.get("locked_session_id"), run.get("session_id"), run.get("resume_session_id")):
                if sid:
                    locked.add(sid)
    return locked


def is_session_locked(history, agent, session_id):
    return bool(session_id) and session_id in locked_sessions(history, agent)


def latest_agent_session_run(history, agent):
    """Return the latest run for this agent that established or attempted a session."""
    return next(
        (
            r for r in reversed(history)
            if r["agent"] == agent
            and not no_session_created(r)
            and not (r.get("closed_status") and not (r.get("session_id") or r.get("resume_session_id")))
        ),
        None,
    )


def steer_resume_source(history, run_id, agent):
    for index, run in enumerate(history):
        if run["id"] != run_id or run["agent"] != agent:
            continue
        source = run
        if no_session_created(run):
            source = next((prior for prior in reversed(history[:index]) if prior["agent"] == agent
                           and not no_session_created(prior)), None)
        session_id = (source.get("session_id") or source.get("resume_session_id")) if source else None
        if (source and session_id and not is_session_locked(history, agent, session_id)
                and source["snapshot"]["project"] == run["snapshot"]["project"]
                and Path(source.get("workspace") or source["project_settings"]["path"]).resolve()
                == Path(run.get("workspace") or run["project_settings"]["path"]).resolve()):
            return source
        break
    return None


def checked(page, name):
    prop = page.get("properties", {}).get(name, {})
    return prop.get("type") == "checkbox" and prop.get("checkbox") is True


def task_snapshot(page, body):
    return {**({"parent": page["direct_parent"]} if "direct_parent" in page else {}),
            "title": value(page, "任务"), "body": body,
            "machine": "" if page.get("properties", {}).get("项目", {}).get("type") == "relation" else value(page, "执行机器"),
            "disable_memory": checked(page, "禁用记忆"),
            "agent": assignee(page), "project": project_key(page),
            "project_type": page.get("properties", {}).get("项目", {}).get("type"), "kind": value(page, "类型"),
            "edited": page.get("last_edited_time"), "previous_run_id": value(page, "最近运行 ID")}


def fingerprint(snapshot):
    return hashlib.sha256(json.dumps({k: v for k, v in snapshot.items() if k != "edited"}, sort_keys=True).encode()).hexdigest()


def add_conversation_context(run, previous, history, comments):
    """Send changes since this agent's last successful turn, even across restarts."""
    def stamp(comment):
        text = text_of(comment.get("rich_text", []))
        return hashlib.sha256((comment["id"] + "\0" + text).encode()).hexdigest()

    known = set()
    if previous and previous.get("protocol_success"):
        known.update(previous.get("seen_comments", ()))
        for index, item in enumerate(history):
            if item["id"] == previous["id"]:
                history = history[index + 1:]
                break
    history = [r for r in history if r.get("error") != SESSION_MISMATCH]
    if action := run.get("automatic"):
        # The handoff already includes the source reply, not the intervening turns.
        history = [r for r in history if r["id"] != action["source"]]
    parts = []
    if history:
        parts.append("\n\n".join(f"{r['agent']}：{readable_answer(r.get('answer', ''))}" for r in history)[-48000:])
    # Only mark comments delivered in full. A truncated prefix may still need to be sent.
    seen = set()
    if comments is None:
        # An automatic handoff can proceed when Notion cannot list comments.
        seen.update(known)
    if not run.get("automatic"):
        seen.update(stamp(c) for c in run_triggers(run) if c.get("id"))
    lines = []
    remaining = 24000
    for comment in reversed(comments or ()):
        key = stamp(comment) if comment.get("id") else None
        if key in known:
            seen.add(key)
            continue
        text = text_of(comment.get("rich_text", []))
        if remaining > 0:
            lines.append(text[-remaining:])
            if key and len(text) <= remaining:
                seen.add(key)
            remaining -= len(text) + 1
    if lines:
        parts.append("可见评论：\n" + "\n".join(reversed(lines)))
    if parts:
        run["context"] = "\n\n".join(parts)
    run["seen_comments"] = sorted(seen)


def mentioned_agents(text):
    names = re.findall(rf"(?<![A-Za-z0-9_@])@({AGENT_ALIAS_PATTERN})(?![A-Za-z0-9_-])", text, re.I)
    return list(dict.fromkeys(AGENT_ALIASES[re.sub(r"[ \t]+", " ", n.lower())] for n in names))


def parse_outcome(answer):
    for line in reversed(answer.strip().splitlines()):
        try:
            result = json.loads(line)
            if (result.get("task_outcome") in ("ready_for_review", "needs_attention")
                    and isinstance(result.get("tests"), str) and result["tests"].strip()
                    and isinstance(result.get("limitations"), str)):
                return result
        except (ValueError, AttributeError):
            continue
    return None


def missing_outcome():
    return {"task_outcome": "needs_attention", "tests": "未收到结构化验收声明", "limitations": "请人工核对输出"}


def outcome(answer):
    return parse_outcome(answer) or missing_outcome()


def readable_answer(answer):
    lines = answer.strip().splitlines()
    hidden = set()
    for index, line in enumerate(lines):
        try:
            metadata = json.loads(line)
        except ValueError:
            continue
        if isinstance(metadata, dict) and (metadata.get("task_outcome") in ("ready_for_review", "needs_attention")
                                           or metadata.get("type") == PROGRESS_MESSAGE):
            hidden.add(index)
            if index > 0 and lines[index - 1].strip() in ("```", "```json"):
                if index + 1 < len(lines) and lines[index + 1].strip() == "```":
                    hidden.update((index - 1, index + 1))
    return "\n".join(line for index, line in enumerate(lines) if index not in hidden).strip()


class Worker:
    def __init__(self, config, notion, store, runner=execute):
        self.config = config
        self.notion = notion
        self.store = store
        self.runner = runner
        self.jobs = {}
        self.turns = {}
        self.progress_streams = {}
        self.deliveries = {}
        self.stats_task = None
        self.steer_notice_task = None
        self._claiming_pages = set()
        self._in_flight_claims = set()
        self._reading_comment_pages = set()
        self._workspace_lock = asyncio.Lock()
        self._workspace_reservations = {}
        self._page_update_locks: dict[str, asyncio.Lock] = {}
        self._image_lock = Lock()
        self._claim_sem = asyncio.Semaphore(CLAIM_CONCURRENCY)
        self._delivery_sem = asyncio.Semaphore(DELIVERY_CONCURRENCY)
        self._queue_wait_since = {}
        self._followup_tasks: dict[str, asyncio.Task] = {}
        self._followup_requests: dict[str, str] = {}
        self._stopping = False
        self._run_monotonics = {}
        self.delivery = Delivery(
            self,
            now_fn=now,
            format_timeline_time_fn=format_timeline_time,
            is_process_alive_fn=lambda run: process_alive(run),
        )
        self.image_cache = ImageCache(config.state_dir / "image-cache", store)
        self._in_flight_images = {}
        self._agy_image_cap_cache = {}
        self.lifecycle = Lifecycle(
            notion,
            store,
            self.jobs,
            in_flight_claims=self._in_flight_claims,
            clock=lambda: datetime.now(timezone.utc),
            is_process_alive=lambda run: process_alive(run),
        )

    @property
    def claim_notice_task(self):
        return self.delivery.claim_notice_task

    @claim_notice_task.setter
    def claim_notice_task(self, value):
        self.delivery.claim_notice_task = value

    @property
    def reply_notice_task(self):
        return self.delivery.reply_notice_task

    @reply_notice_task.setter
    def reply_notice_task(self, value):
        self.delivery.reply_notice_task = value

    def read_body_and_images(self, page_id, *, start_index=1, source="body"):
        reader = getattr(self.notion, "body_with_images", None)
        if reader is not None:
            return reader(page_id, start_index=start_index, source=source)
        return self.notion.body(page_id), []

    def agy_acp_supports_images(self, settings):
        binary = settings.get("command", "")
        try:
            mtime = os.stat(binary).st_mtime_ns
        except OSError:
            mtime = None
        policy = resolve_permission_policy("agy", settings, self.config.permissions)
        key = (binary, mtime, json.dumps(policy, sort_keys=True))
        with self._image_lock:
            if key in self._agy_image_cap_cache:
                return self._agy_image_cap_cache[key]
        env = child_environment(self.config, "agy", settings)
        supported = agy.acp_supports_images(settings, env=env, policy=policy)
        with self._image_lock:
            self._agy_image_cap_cache[key] = supported
        return supported

    def check_image_capability(self, agent, images):
        if not images:
            return ""
        settings = self.config.agents.get(agent) or {}
        if error := image_capability_error(agent, settings, images):
            return error
        if agent == "agy" and self.runner is execute:
            ok, reason = self.agy_acp_supports_images(settings)
            if not ok:
                head = image_label(images[0])
                count = f"等 {len(images)} 张图片" if len(images) > 1 else ""
                return f"{head}{count}无法交给 agy：{reason}"
        return ""

    def active_image_hashes(self):
        with self._image_lock:
            hashes = set(self._in_flight_images)
        def collect(run):
            for item in run.get("images") or ():
                if sha := item.get("sha256"):
                    hashes.add(sha)
        for run, _ in list(self.jobs.values()):
            collect(run)
        for run in self.store.all(active=True):
            if run.get("phase") in ("claimed", "spawning", "running", "stopping") or process_alive(run):
                collect(run)
        return hashes

    def maybe_prune_image_cache(self, *, now=None):
        try:
            self.image_cache.maybe_prune(
                retention_days=self.config.image_cache_days,
                protected_hashes=self.active_image_hashes(),
                now=now,
            )
        except Exception as error:
            log.warning("图片缓存清理失败，稍后重试：%s: %s", type(error).__name__, error)

    def resolve_images(self, raw_images, *, now=None):
        download = getattr(self.notion, "download_image", None)
        if download is None:
            raise ImageError(f"{image_label(raw_images[0])}下载失败：当前 Notion 客户端不支持下载图片")
        refresh = getattr(self.notion, "image_block_url", None)
        resolved = []
        try:
            for item in raw_images:
                entry = self.image_cache.resolve(item, download=download, refresh_url=refresh, now=now)
                sha = entry["sha256"]
                with self._image_lock:
                    self._in_flight_images[sha] = self._in_flight_images.get(sha, 0) + 1
                resolved.append(entry)
        except Exception:
            self._release_in_flight_images(item["sha256"] for item in resolved)
            raise
        return resolved

    def _release_in_flight_images(self, hashes):
        with self._image_lock:
            for sha in hashes:
                count = self._in_flight_images.get(sha, 0)
                if count <= 1:
                    self._in_flight_images.pop(sha, None)
                else:
                    self._in_flight_images[sha] = count - 1

    def effective_page(self, page, *, page_cache=None):
        """Overlay the three inheritable fields on a copy of the child."""
        field = getattr(self.notion, "parent_property", None)
        if not field:
            return page
        current = page
        seen = {page["id"].replace("-", "")}
        while True:
            prop = current["properties"].get(field, {})
            links = prop.get("relation", [])
            if prop.get("has_more") or len(links) > 1:
                raise ValueError("任务只能关联一张直接父卡")
            if not links:
                break
            parent_id = links[0]["id"]
            normalized = parent_id.replace("-", "")
            if normalized in seen:
                raise ValueError("任务父子关系存在循环")
            seen.add(normalized)
            if page_cache is not None and normalized in page_cache:
                current = page_cache[normalized]
            else:
                current = self.notion.page(parent_id)
                if page_cache is not None:
                    page_cache[normalized] = current
            if current.get("archived") or current.get("in_trash"):
                raise ValueError("父卡已归档或移入回收站")
            if "direct_parent" not in page:
                page = {**page, "properties": dict(page["properties"]), "direct_parent": {
                    "id": parent_id, "url": current.get("url") or "https://www.notion.so/" + normalized,
                    "title": value(current, "任务"), "edited": current.get("last_edited_time")}}
            child_props = page["properties"]
            parent_props = current["properties"]
            inherited = (("项目", "项目"), (assignee_property(child_props), assignee_property(parent_props)), ("类型", "类型"))
            for child_key, parent_key in inherited:
                if not value(page, child_key) and not child_props.get(child_key, {}).get("has_more"):
                    child_props[child_key] = parent_props.get(parent_key, {})
            if all(value(page, child_key) for child_key, _ in inherited):
                break
        return page

    def foreign_child_project(self, page):
        return ("direct_parent" in page and page["properties"]["项目"].get("type") == "relation"
                and not any(link["id"] in self.config.projects for link in value(page, "项目")))

    def plan_workspace(self, page, project, *, history=None):
        if history is None:
            history = self.store.history(page["id"])
        bound = bound_workspace_run(history)
        if bound is None:
            return workspace.plan(project, self.config.state_dir, page["id"])
        bound_mode = "worktree" if bound.get("workspace_ready") else "direct"
        planned = workspace.plan(project, self.config.state_dir, page["id"], mode=bound_mode)
        project_id = project_key(page)
        if bound_mode == "worktree":
            if (bound["snapshot"]["project"] != project_id
                    or not workspace.same_workspace(bound, planned)
                    or bound.get("workspace_branch") != planned.get("workspace_branch")):
                raise ValueError("本卡已绑定 worktree，项目或工作区目录已变化；请恢复原配置或另建任务卡")
            planned.update(workspace_ready=True, workspace_base=bound["workspace_base"])
        elif bound["snapshot"]["project"] != project_id or not workspace.same_workspace(bound, planned):
            raise ValueError("本卡已绑定直接目录，项目或工作区目录已变化；请恢复原配置或另建任务卡")
        return planned

    def _page_update_lock(self, page_id: str) -> asyncio.Lock:
        locks = getattr(self, "_page_update_locks", None)
        if locks is None:
            locks = self._page_update_locks = {}
        lock = locks.get(page_id)
        if lock is None:
            lock = locks[page_id] = asyncio.Lock()
        return lock

    def _workspace_holders_snapshot(self, page_id, *, ignore_page_reservation=False):
        holders = {}
        for key, (run, _) in self.jobs.items():
            # A sealed delivering job whose agent exited only blocks its own card, not sibling cards.
            if run["page_id"] != page_id and run.get("phase") == "delivering" and run.get("ended_at"):
                continue
            holders[("job", key)] = dict(run)
        reservations = getattr(self, "_workspace_reservations", None) or {}
        for res_page_id, res_plan in reservations.items():
            if ignore_page_reservation and res_page_id == page_id:
                continue
            holders[("res", res_page_id)] = dict(res_plan)
        return holders

    def _record_workspace_wait(self, page_id, *, scan_id=None, reason="workspace_busy"):
        wait_map = getattr(self, "_queue_wait_since", None)
        if wait_map is None:
            return
        if page_id not in wait_map:
            wait_map[page_id] = monotonic()
            emit_timing("queue_wait", scan_id=scan_id, page_id=page_id, reason=reason, duration_ms=0.0, state="queued")

    def _consume_workspace_wait(self, page_id, *, scan_id=None, run_id=None, reason="workspace_busy"):
        wait_map = getattr(self, "_queue_wait_since", None)
        if wait_map is None:
            return None
        started = wait_map.pop(page_id, None)
        if started is None:
            return None
        waited_ms = elapsed_ms(started)
        emit_timing(
            "queue_wait",
            scan_id=scan_id,
            page_id=page_id,
            run_id=run_id,
            reason=reason,
            duration_ms=waited_ms,
            state="acquired",
        )
        return waited_ms

    def _emit_run_summary(self, run, *, finish_to_delivery_ms=None, finish_to_delivery_estimated=None):
        monotonics = getattr(self, "_run_monotonics", None)
        if monotonics is None:
            return
        data = monotonics.pop(run["id"], None) or {}
        claimed_at = data.get("claimed_at")
        if claimed_at is not None:
            total_run_ms = elapsed_ms(claimed_at)
            total_estimated = False
        else:
            total_run_ms = estimate_wall_clock_ms(run.get("started_at"))
            total_estimated = total_run_ms is not None
        emit_timing(
            "run_summary",
            scan_id=data.get("scan_id"),
            page_id=run["page_id"],
            run_id=run["id"],
            agent=run.get("agent"),
            phase=run.get("phase"),
            target_status=run.get("target_status"),
            queue_wait_ms=data.get("queue_wait_ms"),
            claim_verify_ms=data.get("claim_verify_ms"),
            workspace_prepare_ms=data.get("workspace_prepare_ms"),
            claim_to_prompt_ms=data.get("claim_to_prompt_ms"),
            claim_to_running_ms=data.get("claim_to_running_ms"),
            agent_execution_ms=data.get("agent_execution_ms"),
            finish_to_delivery_ms=finish_to_delivery_ms,
            finish_to_delivery_estimated=finish_to_delivery_estimated if finish_to_delivery_ms is not None else None,
            total_run_ms=total_run_ms,
            total_run_estimated=total_estimated if total_run_ms is not None else None,
        )

    async def project_busy(self, page, planned=None, *, ignore_page_reservation=False):
        page_id = page["id"]
        holders = self._workspace_holders_snapshot(page_id, ignore_page_reservation=ignore_page_reservation)
        if not holders:
            return False
        for holder in holders.values():
            if holder.get("page_id") == page_id:
                return True
        key = project_key(page)
        if planned is None and (project := self.config.projects.get(key)):
            try:
                planned = self.plan_workspace(page, project)
            except ValueError:
                pass  # Normal validation handles an unusable project path.
        if planned is None:
            return False
        env = child_environment(self.config)
        while True:
            # Git and filesystem operations may block. Keep them off the event loop,
            # and recheck if a job started, finished, or changed workspace meanwhile.
            holders = self._workspace_holders_snapshot(page_id, ignore_page_reservation=ignore_page_reservation)
            if not holders:
                return False
            if any(holder.get("page_id") == page_id for holder in holders.values()):
                return True

            def check():
                root = workspace.worktree_root(planned, env=env)
                return any(workspace.conflicts(planned, holder, env=env, first_root=root)
                           for holder in holders.values())

            busy = await asyncio.to_thread(check)
            if holders == self._workspace_holders_snapshot(page_id, ignore_page_reservation=ignore_page_reservation):
                return busy

    def finish_job(self, run_id, task):
        self.jobs.pop(run_id)
        self.turns.pop(run_id, None)
        self.progress_streams.pop(run_id, None)
        if not task.cancelled() and (error := task.exception()) is not None:
            log.error("运行 %s 等待恢复：%s: %s", run_id, type(error).__name__, error)

    def _page_belongs_to_worker(self, page):
        """Return whether a page is routed to this machine and a registered project."""
        relation = page.get("properties", {}).get("项目", {}).get("type") == "relation"
        if not relation and value(page, "执行机器") != self.config.machine_id:
            return False
        project = self.config.projects.get(project_key(page))
        return bool(project and project.get("machine_id", self.config.machine_id) == self.config.machine_id)

    def candidate(self, page, trigger_agent=None):
        # Checked first: a human edit to a waiting issue must never be rejected back to draft.
        history = self.store.history(page["id"])
        if any(r["phase"] != "complete" for r in history):
            return WAITING
        if is_closed_status(page):
            return CLOSED
        c = self.config
        relation = page.get("properties", {}).get("项目", {}).get("type") == "relation"
        if (not trigger_agent and value(page, "状态") != "待办") or (not relation and value(page, "执行机器") != c.machine_id):
            return "不属于本机待办"
        agent = trigger_agent or assignee(page)
        if not trigger_agent and agent not in AGENT_NAMES:
            return MANUAL
        if agent not in c.agents or not c.agents[agent].get("enabled", True):
            return "Agent 未启用"
        try:
            resolve_permission_policy(agent, c.agents[agent], c.permissions)
        except ValueError as error:
            return str(error)
        if checked(page, "禁用记忆"):
            try:
                get_executor(agent).validate_disable_memory(
                    c.agents[agent],
                    live=c.agents[agent].get("live_steer", True),
                )
            except ValueError as error:
                return str(error)
        if not os.access(c.agents[agent]["command"], os.X_OK):
            return "Agent CLI 不存在或不可执行"
        if not value(page, "任务").strip():
            return "任务标题不能为空"
        if not project_key(page):
            return "请选择且只选择一个项目"
        project = c.projects.get(project_key(page))
        if not project:
            return "项目尚未注册到本机"
        if project.get("machine_id", c.machine_id) != c.machine_id:
            return "项目不属于本机"
        kind = value(page, "类型")
        if not isinstance(kind, str) or not kind.strip():
            return "请选择任务类型"
        try:
            planned = self.plan_workspace(page, project, history=history)
        except ValueError as e:
            return str(e)
        last = self.store.latest_status_run(page["id"])
        if value(page, "最近运行 ID") and (not last or last["id"] != value(page, "最近运行 ID")):
            return "最近运行 ID 不属于本机已结束运行；先对账，不能自动重跑"
        if not trigger_agent:
            if previous := latest_agent_session_run(history, agent):
                if previous["snapshot"]["project"] != project_key(page) or not workspace.same_workspace(previous, planned):
                    return "续办的项目或目录已变化；请先人工核对原会话"
                previous_session = previous.get("session_id") or previous.get("resume_session_id")
                if not previous_session:
                    return "原 Agent 会话 ID 缺失，不能保证继续同一会话；请人工核对"
                if is_session_locked(history, agent, previous_session):
                    return f"{agent} 原会话已永久锁定，无法继续；请另建任务卡重新开始"
        return ""

    def refresh_projects(self, sync=False):
        relation = getattr(self.notion, "project_property_type", None) == "relation"
        target = getattr(self.notion, "project_relation_target", None)
        if relation:
            source = self.config.projects_data_source_id or target
            if not source or (target and target != source):
                raise ValueError("任务项目关联目标与项目配置数据源不一致")
            self.config.projects = self.notion.projects(source, self.config.machine_id, by_id=True)
            return
        if self.config.projects_data_source_id:
            self.config.projects = self.notion.projects(self.config.projects_data_source_id, self.config.machine_id)
            if sync:
                self.notion.register(self.config.machine_id, list(self.config.projects))

    async def refresh_projects_async(self, sync=False):
        with timing_scope(phase="refresh_projects"):
            await asyncio.to_thread(self.refresh_projects, sync)

    def route_matches(self, page, run):
        page = self.effective_page(page)
        route_agent = run.get("route_agent", run["agent"])
        if run["snapshot"].get("project_type") == "relation":
            if project_key(page) != run["snapshot"]["project"] or assignee(page) != route_agent:
                return False
            project = self.notion.page(run["snapshot"]["project"])
            if project.get("archived") or project.get("in_trash"):
                return False
            directory = value(project, "本机目录")
            if not directory or not Path(directory).expanduser().is_absolute():
                return False
            return (value(project, "执行机器") == run["machine"]
                    and Path(directory).expanduser().resolve() == workspace.recorded_root(run))
        return (value(page, "执行机器") == run["machine"] and assignee(page) == route_agent
                and value(page, "项目") == run["snapshot"]["project"])

    def seal(self, run, error=None, *, prelaunch_failure=None):
        if error:
            run["error"] = error
        if prelaunch_failure:
            run["prelaunch_failure"] = prelaunch_failure
        session = run.get("session_id")
        expected = run.get("resume_session_id")
        if expected and session != expected and (session or run.get("protocol_success")):
            run["protocol_success"] = False
            run["error"] = SESSION_MISMATCH
            # Unverified output must not reach Notion or a subsequent agent.
            run["answer"] = ""
            run.pop("final_answer", None)
            run["session_id"] = None
            run.pop("session_file", None)
        final_answer = run.get("final_answer", run.get("answer", ""))
        verdict = parse_outcome(final_answer)
        run["verdict"] = verdict
        final_reply = readable_answer(final_answer)
        readable_full = readable_answer(run.get("answer", "")) if "final_answer" in run else final_reply
        failure = classify_run_failure(
            run,
            readable_reply=readable_full,
            final_readable_reply=final_reply,
        )
        if failure is not None:
            run["failure"] = failure.to_dict()
            if failure.startup_failed:
                run["startup_diagnostic"] = failure.message
            else:
                run.pop("startup_diagnostic", None)
            if failure.session_locked:
                run["session_locked"] = True
                locked_sid = run.get("session_id") or run.get("resume_session_id")
                if locked_sid:
                    run["locked_session_id"] = locked_sid
        else:
            run.pop("failure", None)
            run.pop("startup_diagnostic", None)
        succeeded = (
            failure is None
            and run.get("exit_code") == 0
            and run.get("protocol_success")
            and not run.get("error")
        )
        harness.complete(self.config, run, final_reply, succeeded=succeeded)
        if verdict is None:
            run["verdict"] = verdict = missing_outcome()
        run.setdefault("ended_at", now())
        report = (f"运行：{run['id']}\n机器：{run['machine']}\nAgent：{run['agent']}\n"
                  f"会话：{run.get('session_id', '未知')}\n工作目录：{run.get('workspace', '未创建')}\n"
                  f"开始：{run['started_at']}\n结束：{run['ended_at']}\n退出码：{run.get('exit_code')}\n"
                  f"需求快照：{run.get('snapshot_hash', '')}\n"
                  f"状态：{run['target_status']}\n异常：{run.get('error') or run.get('protocol_error') or '无'}\n"
                  f"测试：{verdict.get('tests', '未报告')}\n限制：{verdict.get('limitations', '')}\n\n"
                  + (run.get("answer") or "没有最终回答，请查看本机日志。"))
        run["chunks"] = [report[i:i + 54000] for i in range(0, len(report), 54000)]
        if run.get("delivery_format") in ("conversation", "page_timeline"):
            if failure is not None:
                partial = "" if run.get("prelaunch_failure") else readable_full
                answer = format_failure_markdown(run, failure, partial_answer=partial)
            elif not readable_full:
                answer = "这次没能完成任务，需要你确认后再继续。"
            else:
                answer = readable_full
            if run.get("workspace_ready") and failure is None:
                answer += (f"\n\n工作区 `{run['workspace']}`，分支 `{run['workspace_branch']}`，"
                           f"起点提交 `{run['workspace_base']}`。")
            if run.get("harness_summary"):
                answer += "\n\n" + run["harness_summary"]
            automatic = run.get("automatic")
            if run.get("delivery_format") == "conversation":
                if automatic:
                    label = "自动" + automatic["kind"]
                    answer = label + " · " + run["agent"] + "\n\n" + answer
                run["reply_chunks"] = [answer[i:i + 18000] for i in range(0, len(answer), 18000)]
            else:
                run["timeline_answer"] = answer
                run["timeline_meta"] = f"{format_timeline_time(run['ended_at'])} · {timeline_stage_label(run, succeeded=succeeded)}"
                if run.get("harness_summary"):
                    run["reply_notice"] = run["harness_summary"]
                elif failure is not None:
                    run["reply_notice"] = format_failure_reply_notice(run, failure)
                elif automatic:
                    label = "自动" + automatic["kind"]
                    run["reply_notice"] = (f"{label}已完成，回复已写入正文「对话记录」。" if succeeded
                                           else f"{label}未完成，详情已写入正文「对话记录」。")
                elif run["target_status"] == "待我验收":
                    run["reply_notice"] = "已将回复写入正文「对话记录」。"
                else:
                    run["reply_notice"] = "已将结果写入正文「对话记录」，需要你确认后再继续。"
        run.update(phase="delivering", sent_chunks=run.get("sent_chunks", {}))
        self.store.put(run, stats=self.execution_stats(run))

    async def seal_async(self, run, error=None, *, prelaunch_failure=None):
        """Seal a run while keeping custom Harness subprocess invocation off the event loop."""
        if run.get("harness") and not run["harness"].get("manual"):
            await asyncio.to_thread(self.seal, run, error, prelaunch_failure=prelaunch_failure)
        else:
            self.seal(run, error, prelaunch_failure=prelaunch_failure)

    def execution_stats(self, run):
        return [("execution", run["id"])] if run.get("execution_data_source_id", self.config.execution_data_source_id) else []

    def timing_stats(self, run):
        return [("timings", run["page_id"])] if getattr(self.notion, "timing_enabled", True) else []

    def guards_machine(self, run, *, page_cache=None):
        # Unsealed runs or surviving PIDs may still write the directory; sealed ones wait on their own issue.
        if (run["id"] in self.jobs
                or run["id"] in getattr(self, "deliveries", {})
                or run["id"] in getattr(self, "_in_flight_claims", ())
                or run["page_id"] in getattr(self, "_claiming_pages", ())):
            return False
        if process_alive(run):
            return True
        if run.get("ended_at"):
            return False
        if (
            self.lifecycle.is_page_unknown(run["page_id"], page_cache=page_cache)
            and run.get("phase") != "hold"
            and not (run.get("phase") == "spawning" and not run.get("pid"))
            and not run.get("workspace_preparing")
        ):
            return False
        return True

    def schedule_delivery(self, run):
        run_id = run["id"]
        existing = self.deliveries.get(run_id)
        if existing is not None and not existing.done():
            return existing

        async def run_delivery():
            wait_start = monotonic()
            async with self._delivery_sem:
                waited_ms = elapsed_ms(wait_start)
                if waited_ms >= 1.0:
                    emit_timing(
                        "queue_wait",
                        page_id=run["page_id"],
                        run_id=run_id,
                        reason="delivery_queue",
                        duration_ms=waited_ms,
                    )
                if self.lifecycle.is_closed(run["page_id"]):
                    return
                # Always re-read live page status right before writing body after any queue wait.
                await self.try_deliver_async(run, initial_page=None, background=True)

        task = asyncio.create_task(run_delivery())
        self.deliveries[run_id] = task

        def cleanup(done_task):
            if self.deliveries.get(run_id) is done_task:
                self.deliveries.pop(run_id, None)
            if not done_task.cancelled() and (err := done_task.exception()) is not None:
                if not (isinstance(err, sqlite3.ProgrammingError) and "closed database" in str(err).lower()):
                    log.error("后台交付 %s 异常：%s: %s", run_id, type(err).__name__, err)

        task.add_done_callback(cleanup)
        return task

    def _reconcile_claim_page(self, run, page):
        if value(page, "最近运行 ID") == run["id"]:
            self.store.clear_network_retry("card", run["page_id"])
            return "confirmed"
        self.store.rollback_claim(run)
        log.warning("运行 %s 未在 Notion 留下接单回执，已撤销本地 claim 并允许重试", run["id"])
        return "rolled_back"

    @staticmethod
    def _cached_recovery_page(page_id, page_cache):
        if page_cache is None:
            return None
        status = page_cache.get(page_id.replace("-", "").lower())
        return getattr(status, "page", None)

    def _reconcile_claim_before_recover(self, run, *, page_cache=None):
        page = self._cached_recovery_page(run["page_id"], page_cache)
        try:
            if page is None:
                page = self.notion.page(run["page_id"])
        except NotionError as error:
            log.warning("运行 %s 接单结果核对失败，继续保持 claimed：%s", run["id"], error)
            return "unknown"
        return self._reconcile_claim_page(run, page)

    async def _reconcile_claim_before_recover_async(self, run, *, page_cache=None):
        page = self._cached_recovery_page(run["page_id"], page_cache)
        try:
            if page is None:
                page = await asyncio.to_thread(self.notion.page, run["page_id"])
        except NotionError as error:
            log.warning("运行 %s 接单结果核对失败，继续保持 claimed：%s", run["id"], error)
            return "unknown"
        return self._reconcile_claim_page(run, page)

    async def _recover_run_async(self, run, *, page_cache=None, background=False, seen_run_ids=None):
        run_id = run["id"]
        if seen_run_ids is not None:
            if run_id in seen_run_ids:
                return
            seen_run_ids.add(run_id)
        if (run_id in self.jobs
                or run_id in self._in_flight_claims
                or run["page_id"] in self._claiming_pages):
            return  # This worker still owns the live coroutine, including its claim/spawn window.
        existing_delivery = self.deliveries.get(run_id)
        if existing_delivery is not None and not existing_delivery.done():
            return  # Background delivery retry is already in flight for this run.
        try:
            if await self.lifecycle.reconcile_run_before_recover_async(run, page_cache=page_cache):
                return
            if run["phase"] in ("spawning", "running", "claimed"):
                if await asyncio.to_thread(process_alive, run):
                    log.error("运行 %s 的旧进程仍存在，暂停接单", run_id)
                    return
                # A crash in the spawn-before-PID-save window cannot establish process death.
                if run["phase"] == "spawning" and not run.get("pid"):
                    run.update(phase="hold", error="启动窗口崩溃，进程身份未知；检查本机进程后手动 resolve")
                    self.store.put(run)
                    return
                if run.get("workspace_preparing"):
                    run.update(phase="hold", error="创建 Git worktree 时服务中断；检查 Git 进程和任务目录后手动 resolve")
                    self.store.put(run)
                    return
                if run["phase"] == "claimed":
                    claim_state = await self._reconcile_claim_before_recover_async(run, page_cache=page_cache)
                    if claim_state != "confirmed":
                        return
                    step = run.get("prelaunch_failure") or "接单后的状态核对或本地启动准备"
                    await self.seal_async(run, "服务曾中断，未自动重跑", prelaunch_failure=step)
                else:
                    event_file = Path(run["run_dir"]) / "events.jsonl"
                    if event_file.exists():
                        parsed = await asyncio.to_thread(parse_events, event_file, run["agent"])
                        run.update(parsed)
                    await self.seal_async(run, "服务曾中断，未自动重跑；请检查原会话、日志及工作区")
            if run["phase"] == "delivering":
                if background:
                    self.schedule_delivery(run)
                else:
                    await self.try_deliver_async(run, initial_page=None, background=False)
        except Exception as error:
            log.error("运行 %s 恢复失败，只暂停该任务：%s: %s", run_id, type(error).__name__, error)

    async def recover_async(self, *, page_cache=None, background=False, page_ids=None, seen_run_ids=None):
        page_cache = page_cache if page_cache is not None else {}
        target_ids = set(page_ids) if page_ids is not None else None
        for run in self.store.all(active=True):
            if target_ids is not None and run["page_id"] not in target_ids:
                continue
            await self._recover_run_async(
                run, page_cache=page_cache, background=background, seen_run_ids=seen_run_ids,
            )

    def recover(self, *, page_cache=None):
        page_cache = page_cache if page_cache is not None else {}
        for run in self.store.all(active=True):
            if (run["id"] in self.jobs
                    or run["id"] in getattr(self, "_in_flight_claims", ())
                    or run["page_id"] in getattr(self, "_claiming_pages", ())):
                continue  # This worker still owns the live coroutine, including its claim/spawn window.
            try:
                if self.lifecycle.reconcile_run_before_recover(run, page_cache=page_cache):
                    continue
                if run["phase"] in ("spawning", "running", "claimed"):
                    if process_alive(run):
                        log.error("运行 %s 的旧进程仍存在，暂停接单", run["id"])
                        continue
                    # A crash in the spawn-before-PID-save window cannot establish process death.
                    if run["phase"] == "spawning" and not run.get("pid"):
                        run.update(phase="hold", error="启动窗口崩溃，进程身份未知；检查本机进程后手动 resolve")
                        self.store.put(run)
                        continue
                    if run.get("workspace_preparing"):
                        run.update(phase="hold", error="创建 Git worktree 时服务中断；检查 Git 进程和任务目录后手动 resolve")
                        self.store.put(run)
                        continue
                    if run["phase"] == "claimed":
                        claim_state = self._reconcile_claim_before_recover(run, page_cache=page_cache)
                        if claim_state != "confirmed":
                            continue
                        step = run.get("prelaunch_failure") or "接单后的状态核对或本地启动准备"
                        self.seal(run, "服务曾中断，未自动重跑", prelaunch_failure=step)
                    else:
                        event_file = Path(run["run_dir"]) / "events.jsonl"
                        if event_file.exists():
                            run.update(parse_events(event_file, run["agent"]))
                        self.seal(run, "服务曾中断，未自动重跑；请检查原会话、日志及工作区")
                if run["phase"] == "delivering":
                    self.try_deliver(run)
            except Exception as error:
                log.error("运行 %s 恢复失败，只暂停该任务：%s: %s", run["id"], type(error).__name__, error)

    def record_global_scan_failure(self, detail, error):
        if getattr(error, "_recorded_global_scan_failure", False):
            return
        failed_at = now()
        self.store.record_network_retry(
            "global", "scan", "全局扫描", f"{type(error).__name__}: {error}", failed_at,
            data={"active": True, "detail": detail, "recovered_at": None},
            reset_if_inactive=True,
        )
        try:
            setattr(error, "_recorded_global_scan_failure", True)
        except AttributeError:
            pass

    def clear_global_scan_failure(self):
        self.store.recover_network_retry("global", "scan", now())

    def record_card_claim_retry(self, page, error, *, detail, source, known_pending, trigger_created_at=None):
        if getattr(error, "_recorded_card_claim_retry", False):
            return
        page_id = page["id"]
        if any(r["phase"] != "complete" for r in self.store.history(page_id)):
            return
        failed_at = now()
        retry = self.store.record_network_retry(
            "card", page_id, "等待接单", f"{type(error).__name__}: {error}", failed_at,
            data={"active": True, "detail": detail, "source": source, "known_pending": bool(known_pending),
                  "trigger_created_at": trigger_created_at},
        )
        try:
            setattr(error, "_recorded_card_claim_retry", True)
        except AttributeError:
            pass
        if retry["data"].get("known_pending"):
            self.sync_claim_retry_summary(page_id, retry, failed_at)

    def sync_claim_retry_summary(self, page_id, retry, current_time=None):
        if not retry or not retry["data"].get("known_pending"):
            return
        if any(r["phase"] != "complete" for r in self.store.history(page_id)):
            return
        since = retry["data"].get("trigger_created_at") or retry["first_failed_at"]
        wait_seconds = elapsed_seconds(since, current_time or now())
        summary = format_claim_retry_summary(retry["attempts"], wait_seconds)
        if not summary or summary == retry["data"].get("last_summary"):
            return
        try:
            current = self.effective_page(self.notion.page(page_id))
            if current.get("archived") or current.get("in_trash") or self.foreign_child_project(current):
                return
            project = current.get("properties", {}).get("项目", {})
            if project.get("type") == "relation":
                if not any(link["id"] in self.config.projects for link in project.get("relation", [])):
                    return
            elif value(current, "执行机器") != self.config.machine_id:
                return
            if self.lifecycle.observe_page(current) or value(current, "状态") == "执行中":
                return
            latest_local = self.store.latest_status_run(page_id)
            remote_id = value(current, "最近运行 ID")
            if remote_id and (not latest_local or latest_local["id"] != remote_id):
                return
            if value(current, "运行摘要") != summary:
                self.notion.update(page_id, summary=summary)
            self.store.update_network_retry_data("card", page_id, last_summary=summary)
        except (NotionError, ValueError) as error:
            log.warning("接单重试摘要待重试：%s", error)

    async def record_card_claim_retry_async(self, page, error, *, detail, source, known_pending, trigger_created_at=None):
        if getattr(error, "_recorded_card_claim_retry", False):
            return
        page_id = page["id"]
        if any(r["phase"] != "complete" for r in self.store.history(page_id)):
            return
        failed_at = now()
        retry = self.store.record_network_retry(
            "card", page_id, "等待接单", f"{type(error).__name__}: {error}", failed_at,
            data={"active": True, "detail": detail, "source": source, "known_pending": bool(known_pending),
                  "trigger_created_at": trigger_created_at},
        )
        try:
            setattr(error, "_recorded_card_claim_retry", True)
        except AttributeError:
            pass
        if retry["data"].get("known_pending"):
            await self.sync_claim_retry_summary_async(page_id, retry, failed_at)

    async def sync_claim_retry_summary_async(self, page_id, retry, current_time=None):
        if not retry or not retry["data"].get("known_pending"):
            return
        if any(r["phase"] != "complete" for r in self.store.history(page_id)):
            return
        since = retry["data"].get("trigger_created_at") or retry["first_failed_at"]
        wait_seconds = elapsed_seconds(since, current_time or now())
        summary = format_claim_retry_summary(retry["attempts"], wait_seconds)
        if not summary or summary == retry["data"].get("last_summary"):
            return
        try:
            async with self._page_update_lock(page_id):
                if page_id in self._claiming_pages or any(r["phase"] != "complete" for r in self.store.history(page_id)):
                    return
                raw = await asyncio.to_thread(self.notion.page, page_id)
                current = await asyncio.to_thread(self.effective_page, raw)
                if current.get("archived") or current.get("in_trash") or self.foreign_child_project(current):
                    return
                project = current.get("properties", {}).get("项目", {})
                if project.get("type") == "relation":
                    if not any(link["id"] in self.config.projects for link in project.get("relation", [])):
                        return
                elif value(current, "执行机器") != self.config.machine_id:
                    return
                if self.lifecycle.observe_page(current) or value(current, "状态") == "执行中":
                    return
                latest_local = self.store.latest_status_run(page_id)
                remote_id = value(current, "最近运行 ID")
                if remote_id and (not latest_local or latest_local["id"] != remote_id):
                    return
                if page_id in self._claiming_pages or any(r["phase"] != "complete" for r in self.store.history(page_id)):
                    return
                if value(current, "运行摘要") != summary:
                    await asyncio.to_thread(self.notion.update, page_id, summary=summary)
                self.store.update_network_retry_data("card", page_id, last_summary=summary)
        except (NotionError, ValueError) as error:
            log.warning("接单重试摘要待重试：%s", error)

    def consume_card_claim_retry(self, page_id, *, trigger=None, automatic=None):
        record = self.store.get_network_retry("card", page_id)
        if not record or automatic:
            return None
        if record["data"].get("known_pending"):
            return record
        if trigger and trigger.get("created_time"):
            created_dt = parse_iso(trigger["created_time"])
            failed_dt = parse_iso(record["last_failed_at"])
            if created_dt is not None and failed_dt is not None and created_dt <= failed_dt:
                return record
        return None

    def sync_delivery_retry_summary(self, run, current_time=None):
        return self.delivery.sync_delivery_retry_summary(run, current_time)

    def try_deliver(self, run):
        return self.delivery.try_deliver(run)

    async def try_deliver_async(self, run, *, initial_page=None, background=False):
        delivering = run.get("phase") == "delivering"
        await self.delivery.try_deliver_async(run, initial_page=initial_page, background=background)
        if background and delivering and run.get("phase") == "complete" and run.get("delivered_at"):
            self._on_run_settled(run)

    def _on_run_settled(self, run):
        """Coalesce requests per card, retaining a new completion during a fast handoff."""
        if self._stopping:
            return
        page_id = run["page_id"]
        self._followup_requests[page_id] = run["id"]
        existing = self._followup_tasks.get(page_id)
        if existing is not None and not existing.done():
            return

        async def drain():
            run_id = None
            try:
                while not self._stopping:
                    run_id = self._followup_requests.get(page_id)
                    if run_id is None:
                        return
                    try:
                        await self._run_card_followup(page_id, run_id)
                    except sqlite3.ProgrammingError as error:
                        if "closed database" in str(error).lower():
                            return
                        log.warning("任务 %s 定向跟进失败：%s: %s", page_id, type(error).__name__, error)
                    except Exception as error:
                        log.warning("任务 %s 定向跟进失败，交由常规扫描兜底：%s: %s", page_id, type(error).__name__, error)
                    if self._followup_requests.get(page_id) == run_id:
                        break
            except asyncio.CancelledError:
                raise
            finally:
                if run_id is not None and self._followup_requests.get(page_id) == run_id:
                    self._followup_requests.pop(page_id, None)
                if self._followup_tasks.get(page_id) is asyncio.current_task():
                    self._followup_tasks.pop(page_id, None)

        self._followup_tasks[page_id] = asyncio.create_task(drain())

    async def _run_card_followup(self, page_id, run_id):
        # Wait for this run's owner to unregister without busy-spinning. A normal
        # board scan already owns the card while it is reading/claiming it, so let
        # that scan finish and keep the regular polling pass as the fallback.
        owners = []
        if entry := self.jobs.get(run_id):
            owners.append(entry[1])
        if delivery := self.deliveries.get(run_id):
            owners.append(delivery)
        for owner in owners:
            if not owner.done():
                await asyncio.gather(asyncio.shield(owner), return_exceptions=True)
        await asyncio.sleep(0)
        if self._stopping or page_id in self._claiming_pages or page_id in self._reading_comment_pages:
            return
        if self.lifecycle.is_closed(page_id):
            return
        latest = self.store.latest(page_id)
        if not latest or latest["id"] != run_id:
            return
        page = await asyncio.to_thread(self.notion.page, page_id)
        effective = await asyncio.to_thread(self.effective_page, page)
        if self.foreign_child_project(effective) or not self._page_belongs_to_worker(effective):
            return
        for active in self.store.all(active=True):
            if await self._guards_machine_async(active):
                return

        # Use the normal read/reserve/claim path, without querying the board or
        # dispatching a new todo. Only an actual claim needs fresh project data.
        scan_id = f"followup-{uuid.uuid4().hex[:12]}"
        with timing_scope(scan_id=scan_id, page_id=page_id, phase="followup"):
            await self.scan_comments([page], background=True, scan_id=scan_id)

    def complete(self, run, *, delivered_at=None, reply_notice=False):
        return self.delivery.complete(run, delivered_at=delivered_at, reply_notice=reply_notice)

    def schedule_stats(self, *, page_cache=None):
        if self.stats_task is None or self.stats_task.done():
            if self.store.pending_stats():
                async def run_stats():
                    try:
                        await self.flush_stats_async(page_cache=page_cache)
                    except sqlite3.ProgrammingError as error:
                        if "closed database" not in str(error).lower():
                            log.warning("后台统计任务异常：%s: %s", type(error).__name__, error)
                    except Exception as error:
                        log.warning("后台统计任务异常：%s: %s", type(error).__name__, error)

                self.stats_task = asyncio.create_task(run_stats())

    async def flush_stats_async(self, run=None, *, page_cache=None):
        """Async non-blocking stats flush keeping all Notion HTTP I/O off the event loop."""
        current = datetime.now(timezone.utc)
        for item in self.store.pending_stats():
            if run is not None and item["run_id"] != run["id"]:
                continue
            if await self.lifecycle.should_skip_stats_async(item, page_cache=page_cache):
                continue
            if item["next_at"] and datetime.fromisoformat(item["next_at"]) > current:
                continue
            try:
                with timing_scope(page_id=item["page_id"], run_id=item["run_id"], phase="stats"):
                    if item["channel"] == "timings":
                        stats = self.store.timing_stats(item["page_id"])
                        await asyncio.to_thread(self.notion.update_timings, item["page_id"], stats)
                    else:
                        await asyncio.to_thread(self.sync_execution, item["run_id"])
            except Exception as error:
                delay = min(60 * 2 ** item["attempts"], 3600)
                self.store.stats_failed(
                    item,
                    f"{type(error).__name__}: {error}",
                    (current + timedelta(seconds=delay)).isoformat(),
                )
                log.warning("统计补写 %s %s 暂未完成，%s 秒后重试：%s", item["channel"], item["key"], delay, error)
            else:
                self.store.stats_done(item)

    def flush_stats(self, run=None, *, page_cache=None):
        """Retry timeline rows and timing fields without touching delivery or execution."""
        current = datetime.now(timezone.utc)
        for item in self.store.pending_stats():
            if run is not None and item["run_id"] != run["id"]:
                continue
            if self.lifecycle.should_skip_stats(item, page_cache=page_cache):
                continue
            if item["next_at"] and datetime.fromisoformat(item["next_at"]) > current:
                continue
            try:
                if item["channel"] == "timings":
                    self.notion.update_timings(item["page_id"], self.store.timing_stats(item["page_id"]))
                else:
                    self.sync_execution(item["run_id"])
            except Exception as error:
                delay = min(60 * 2 ** item["attempts"], 3600)
                self.store.stats_failed(item, f"{type(error).__name__}: {error}",
                                        (current + timedelta(seconds=delay)).isoformat())
                log.warning("统计补写 %s %s 暂未完成，%s 秒后重试：%s", item["channel"], item["key"], delay, error)
            else:
                self.store.stats_done(item)

    def deliver(self, run):
        return self.delivery.deliver(run)

    def conversation_message(self, run, key, message, discussion_id=None):
        return self.delivery.conversation_message(run, key, message, discussion_id)

    def schedule_notices(self, *, page_cache=None):
        return self.delivery.schedule_notices(page_cache=page_cache)

    def schedule_claim_notices(self, *, page_cache=None):
        return self.delivery.schedule_claim_notices(page_cache=page_cache)

    def schedule_reply_notices(self, *, page_cache=None):
        return self.delivery.schedule_reply_notices(page_cache=page_cache)

    def claim_notice_run(self, run_id):
        return self.delivery.claim_notice_run(run_id)

    def check_claim_notice_route(self, run):
        return self.delivery.check_claim_notice_route(run)

    async def send_claim_notice(self, run_id):
        return await self.delivery.send_claim_notice(run_id)

    async def send_reply_notice(self, run_id):
        return await self.delivery.send_reply_notice(run_id)

    async def flush_claim_notices(self, due):
        return await self.delivery.flush_claim_notices(due)

    async def flush_reply_notices(self, due):
        return await self.delivery.flush_reply_notices(due)

    def sync_execution(self, run_id):
        run = self.store.get(run_id)
        if not run:
            return
        source = run.get("execution_data_source_id", self.config.execution_data_source_id)
        if source:
            self.notion.sync_execution(
                source, run, lambda: self.store.persist_execution_record(run_id, run["execution_record"]),
            )

    def deliver_conversation(self, run):
        return self.delivery.deliver_conversation(run)

    def ensure_user_timeline_entry(self, run, section_id):
        return self.delivery.ensure_user_timeline_entry(run, section_id)

    def handoff_timeline_uncertain(self, run):
        return self.delivery.handoff_timeline_uncertain(run)

    def deliver_timeline(self, run):
        return self.delivery.deliver_timeline(run)

    def reject(self, page, reason):
        current = self.effective_page(self.notion.page(page["id"]))
        if value(current, "状态") != "待办" or task_snapshot(current, "") != task_snapshot(page, ""):
            return
        project = current.get("properties", {}).get("项目", {})
        if project.get("type") == "relation":
            if not any(link["id"] in self.config.projects for link in project.get("relation", [])):
                return
        elif value(current, "执行机器") != self.config.machine_id:
            return
        self.notion.update(page["id"], status="草稿", summary="未接单：" + reason)
        existing_retry = self.store.get_network_retry("card", page["id"])
        if existing_retry and existing_retry["data"].get("source") == "todo_claim":
            self.store.clear_network_retry("card", page["id"])

    async def reject_async(self, page, reason):
        raw = await asyncio.to_thread(self.notion.page, page["id"])
        current = await asyncio.to_thread(self.effective_page, raw)
        if value(current, "状态") != "待办" or task_snapshot(current, "") != task_snapshot(page, ""):
            return
        project = current.get("properties", {}).get("项目", {})
        if project.get("type") == "relation":
            if not any(link["id"] in self.config.projects for link in project.get("relation", [])):
                return
        elif value(current, "执行机器") != self.config.machine_id:
            return
        await asyncio.to_thread(self.notion.update, page["id"], status="草稿", summary="未接单：" + reason)
        existing_retry = self.store.get_network_retry("card", page["id"])
        if existing_retry and existing_retry["data"].get("source") == "todo_claim":
            self.store.clear_network_retry("card", page["id"])

    def _todo_comments_context(self, page_id, target_agent, history, raw_comments):
        if not raw_comments:
            return [], []
        sent_ids = self.store.sent_comment_ids(page_id)
        steers = {(item["comment"]["id"], item["agent"]): item for item in self.store.steers(page_id)}
        excluded = {
            key[0] for key, item in steers.items()
            if item["status"] in ("steered", "continued", "sending", "uncertain")
        }
        since = datetime.fromisoformat(self.store.comments_since)
        reopen_cutoff = self.page_reopen_cutoff(page_id)
        effective_since = max(since, reopen_cutoff) if reopen_cutoff else since

        def sort_key(comment):
            parsed = parse_iso(comment.get("created_time"))
            return parsed if parsed is not None else datetime.min.replace(tzinfo=timezone.utc)

        visible = []
        consumed = []
        for comment in sorted(raw_comments, key=sort_key):
            cid = comment.get("id")
            if cid in excluded or cid in sent_ids:
                continue
            text = text_of(comment.get("rich_text", []))
            agents = mentioned_agents(text)
            created = parse_iso(comment.get("created_time"))
            is_fresh = created is None or created >= effective_since
            if agents and is_fresh:
                if target_agent in agents:
                    if cid and not self.store.triggered(page_id, cid, target_agent):
                        item = steers.get((cid, target_agent))
                        if item is None or (
                            item["status"] == "followup"
                            and steer_resume_source(history, item["run_id"], target_agent) is not None
                        ):
                            consumed.append(comment)
                    visible.append(comment)
                    continue
                if any(cid and not self.store.triggered(page_id, cid, other) for other in agents):
                    continue
            visible.append(comment)
        return visible, consumed

    async def accept(self, page, trigger=None, agent=None, comments=(), *, supplements=(), background=False,
                     automatic=None, source=None, steer_source=None, projects_fresh=False, scan_id=None):
        # Re-read full input immediately before local claim, no shell interpolation.
        verify_start = monotonic()
        acc = RequestAccumulator()
        metrics: dict[str, float] = {}
        claim_outcome = "skipped"
        claimed_run_id = None
        target_agent = agent
        page_id = page["id"]
        reserved_workspace = False

        with timing_scope(scan_id=scan_id, page_id=page_id, agent=agent, phase="claim_verify", accumulator=acc):
            try:
                if not projects_fresh:
                    t0 = monotonic()
                    await self.refresh_projects_async()
                    metrics["project_refresh_ms"] = elapsed_ms(t0)

                t0 = monotonic()
                raw_page = await asyncio.to_thread(self.notion.page, page_id)
                if raw_page.get("archived") or raw_page.get("in_trash"):
                    return None
                if is_closed_status(raw_page):
                    self.record_closed_card(raw_page)
                    return None
                self.sync_reopened_card(raw_page)
                if trigger and not automatic:
                    reopen_cutoff = self.page_reopen_cutoff(raw_page["id"])
                    trigger_created = parse_iso(trigger.get("created_time"))
                    if reopen_cutoff is not None and trigger_created is not None and trigger_created < reopen_cutoff:
                        return None
                page = await asyncio.to_thread(self.effective_page, raw_page)
                metrics["page_read_ms"] = elapsed_ms(t0)
                if self.foreign_child_project(page):
                    return None
                if background and await self.project_busy(page, ignore_page_reservation=(page_id in self._claiming_pages)):
                    self._record_workspace_wait(page_id, scan_id=scan_id)
                    claim_outcome = "busy"
                    return None

                async def decline(reason):
                    nonlocal claim_outcome
                    claim_outcome = "declined"
                    if automatic:
                        raise ValueError(reason)
                    if trigger:
                        await self.comment_problem_async(page, trigger, agent, reason, checked_page=True)
                    else:
                        await self.reject_async(page, reason)
                    return reason

                reason = self.candidate(page, agent)
                if reason in (WAITING, MANUAL, CLOSED):
                    return None
                if reason:
                    return await decline(reason)

                t0 = monotonic()
                try:
                    body, body_images = await asyncio.to_thread(
                        self.read_body_and_images, page["id"], start_index=1, source="body"
                    )
                    parent_body, parent_images = (
                        await asyncio.to_thread(
                            self.read_body_and_images,
                            page["direct_parent"]["id"],
                            start_index=len(body_images) + 1,
                            source="parent",
                        )
                        if "direct_parent" in page else (None, [])
                    )
                except ValueError as error:
                    metrics["body_read_ms"] = elapsed_ms(t0)
                    return await decline(str(error))
                metrics["body_read_ms"] = elapsed_ms(t0)

                raw_images = [*body_images, *parent_images]
                history = self.store.history(page["id"])
                if not body.strip() and not trigger and not history:
                    return await decline("任务正文不能为空")
                snapshot = task_snapshot(page, body)
                target_agent = agent or snapshot["agent"]
                if raw_images:
                    image_error = await asyncio.to_thread(self.check_image_capability, target_agent, raw_images)
                    if image_error:
                        return await decline(image_error)
                try:
                    planned = self.plan_workspace(page, self.config.projects[snapshot["project"]], history=history)
                except ValueError as error:
                    return await decline(str(error))
                primary = (not trigger) or (target_agent == snapshot["agent"]) or (snapshot["agent"] not in AGENT_NAMES)
                if automatic:
                    if source.get("harness") and (value(raw_page, "状态") != "执行中"
                                                  or value(raw_page, "最近运行 ID") != source["id"]):
                        return None
                    route_ok = await asyncio.to_thread(self.route_matches, raw_page, copy.deepcopy(source))
                    if not route_ok or not workspace.same_workspace(source, planned):
                        raise ValueError("项目路由或目录已变化")

                t0 = monotonic()
                try:
                    flow = await asyncio.to_thread(
                        harness.prepare,
                        self.config, planned["project_root"], target_agent, source or (history[-1] if history else {}),
                        automatic=automatic, issue=snapshot, trigger=trigger, notion=self.notion,
                    )
                except ValueError as error:
                    metrics["harness_prepare_ms"] = elapsed_ms(t0)
                    return await decline(str(error))
                metrics["harness_prepare_ms"] = elapsed_ms(t0)

                previous = latest_agent_session_run(history, target_agent)
                if steer_source:
                    previous = steer_resume_source(history, steer_source, target_agent)
                    if not previous:
                        return await decline("补充指令所绑定的原会话无法确认")
                if automatic and automatic["kind"] == "续跑":
                    previous = self.store.get(automatic["origin"])
                    if not previous or not previous.get("session_id") or previous["page_id"] != page["id"] or previous["agent"] != target_agent:
                        raise ValueError("发起方原会话缺失")
                    if is_session_locked(history, target_agent, previous.get("session_id")):
                        raise ValueError("发起方原会话已永久锁定，无法继续；请另建任务卡重新开始")
                if previous and (previous["snapshot"]["project"] != snapshot["project"]
                                 or not workspace.same_workspace(previous, planned)):
                    return await decline("续办的项目或目录已变化；请先人工核对原会话")
                previous_session = (previous.get("session_id") or previous.get("resume_session_id")) if previous else None
                if previous and not previous_session:
                    return await decline("原 Agent 会话 ID 缺失，不能保证继续同一会话；请人工核对")
                if previous and is_session_locked(history, target_agent, previous_session):
                    return await decline(f"{target_agent} 原会话已永久锁定，无法继续；请另建任务卡重新开始")

                t0 = monotonic()
                executor = get_executor(target_agent)
                project = copy.deepcopy(self.config.projects[snapshot["project"]])
                project_page_id = project.get("notion_page_id")
                # Creating a session does not prove that the first turn reached the agent.
                baseline = next((r for r in reversed(history)
                                 if previous_session and r["agent"] == target_agent
                                 and r.get("session_id") == previous_session and r.get("protocol_success")
                                 and not r.get("error")), None)
                skip_instructions = bool(baseline) and not executor.needs_instructions_on_resume
                guide_page_id = None if skip_instructions else self.config.agent_guide_page_id
                if skip_instructions:
                    project.pop("instructions", None)
                    if flow:
                        flow.pop("system_prompt", None)
                elif (previous_session and harness.same_policy(flow, previous.get("harness"))
                      and not flow.get("system_prompt")):
                    # A manual retry or stateless-prompt executor may have no plugin instructions of its own.
                    prior_harness = (baseline.get("harness") if baseline else None) or previous["harness"]
                    if previous_rules := prior_harness.get("system_prompt"):
                        flow["system_prompt"] = previous_rules

                async def read_guide():
                    if not guide_page_id:
                        return ""
                    try:
                        return await asyncio.to_thread(self.notion.body, guide_page_id)
                    except ValueError as error:
                        return ValueError("Agent 使用说明读取失败：" + str(error))

                async def read_project():
                    if not project_page_id:
                        return None, None
                    if skip_instructions:
                        return "", await asyncio.to_thread(self.notion.page, project_page_id)
                    try:
                        instructions = await asyncio.to_thread(self.notion.body, project_page_id)
                        if len(instructions.encode("utf-8")) > 64000:
                            raise ValueError("项目指令正文超过 64000 字节，请缩短")
                    except ValueError as error:
                        return ValueError("项目指令读取失败：" + str(error)), None
                    current_project = await asyncio.to_thread(self.notion.page, project_page_id)
                    return instructions, current_project

                if guide_page_id and project_page_id:
                    guide_res, (proj_res, current_project) = await asyncio.gather(read_guide(), read_project())
                else:
                    guide_res = await read_guide()
                    proj_res, current_project = await read_project()
                metrics["guide_and_instructions_ms"] = elapsed_ms(t0)

                if isinstance(guide_res, ValueError):
                    return await decline(str(guide_res))
                guide = guide_res
                if isinstance(proj_res, ValueError):
                    return await decline(str(proj_res))
                if project_page_id:
                    if current_project.get("last_edited_time") != project.get("notion_last_edited_time"):
                        log.info("项目配置正在编辑，本轮跳过 %s", snapshot["project"])
                        return None
                    if "properties" in current_project:
                        if (project_worktree_provider(current_project["properties"]) != project.get("workspace_provider")
                                or project_harness(current_project["properties"]) != project.get("harness")):
                            log.info("项目配置正在编辑，本轮跳过 %s", snapshot["project"])
                            return None
                    project["instructions"] = proj_res
                plugin_text = (flow or {}).get("system_prompt", "")
                if len((guide + project.get("instructions", "") + plugin_text).encode("utf-8")) > 64000:
                    return await decline("使用说明、项目和 Harness 指令合计超过 64000 字节")

                t0 = monotonic()
                raw_check = await asyncio.to_thread(self.notion.page, page["id"])
                check = await asyncio.to_thread(self.effective_page, raw_check)
                metrics["reverify_ms"] = elapsed_ms(t0)
                if check.get("archived") or check.get("in_trash"):
                    log.info("任务已归档或移入回收站，本轮跳过 %s", page["id"])
                    return None
                if is_closed_status(check):
                    self.record_closed_card(check)
                    log.info("任务已关闭（%s），本轮跳过 %s", value(check, "状态"), page["id"])
                    return None
                if not trigger and value(check, "状态") != "待办":
                    log.info("任务状态已变更（%s），本轮跳过 %s", value(check, "状态"), page["id"])
                    return None
                if fingerprint(task_snapshot(check, body)) != fingerprint(snapshot) or check.get("last_edited_time") != page.get("last_edited_time"):
                    log.info("任务正在编辑，本轮跳过 %s", page["id"])
                    return None
                if parent_body is not None:
                    snapshot["parent"] = {**snapshot["parent"], "body": parent_body}

                run_id = str(uuid.uuid4())
                run_dir = self.config.state_dir / "runs" / run_id
                if background and await self.project_busy(page, planned, ignore_page_reservation=(page_id in self._claiming_pages)):
                    self._record_workspace_wait(page_id, scan_id=scan_id)
                    claim_outcome = "busy"
                    return None

                resolved_images = []
                in_flight_hashes = []
                queue_wait_ms = None
                try:
                    if raw_images:
                        t0 = monotonic()
                        try:
                            resolved_images = await asyncio.to_thread(self.resolve_images, raw_images)
                            in_flight_hashes = [item["sha256"] for item in resolved_images]
                        except ValueError as error:
                            metrics["image_resolve_ms"] = elapsed_ms(t0)
                            return await decline(str(error))
                        latest = await asyncio.to_thread(self.notion.page, page["id"])
                        metrics["image_resolve_ms"] = elapsed_ms(t0)
                        if latest.get("archived") or latest.get("in_trash"):
                            log.info("任务已归档或移入回收站，本轮跳过 %s", page["id"])
                            return None
                        if is_closed_status(latest):
                            self.record_closed_card(latest)
                            log.info("任务已关闭（%s），本轮跳过 %s", value(latest, "状态"), page["id"])
                            return None
                        if not trigger and value(latest, "状态") != "待办":
                            log.info("任务状态已变更（%s），本轮跳过 %s", value(latest, "状态"), page["id"])
                            return None
                    if resolved_images:
                        keep_keys = ("index", "block_id", "last_edited_time", "caption", "sha256", "media_type")
                        body_meta = [{k: item[k] for k in keep_keys} for item in resolved_images if item["source"] == "body"]
                        parent_meta = [{k: item[k] for k in keep_keys} for item in resolved_images if item["source"] == "parent"]
                        if body_meta:
                            snapshot["images"] = body_meta
                        if parent_meta and "parent" in snapshot:
                            snapshot["parent"] = {**snapshot["parent"], "images": parent_meta}

                    listed_comments = None
                    initial_comments = {}
                    try:
                        listed_comments = await asyncio.to_thread(self.notion.list_comments, page["id"])
                        initial_comments["initial_comment_ids"] = [comment["id"] for comment in listed_comments]
                    except NotionError as error:
                        if not automatic:
                            raise
                        log.warning("启动前无法建立评论基线：%s", error)

                    # Atomically check and reserve the workspace before writing local/remote claim state.
                    if background:
                        lock_start = monotonic()
                        async with self._workspace_lock:
                            lock_wait_ms = elapsed_ms(lock_start)
                            if lock_wait_ms >= 1.0:
                                emit_timing(
                                    "queue_wait",
                                    scan_id=scan_id,
                                    page_id=page_id,
                                    reason="workspace_lock",
                                    duration_ms=lock_wait_ms,
                                )
                            owns_res = page_id in self._claiming_pages and page_id in self._workspace_reservations
                            if await self.project_busy(page, planned, ignore_page_reservation=owns_res):
                                self._record_workspace_wait(page_id, scan_id=scan_id)
                                claim_outcome = "busy"
                                return None
                            self._workspace_reservations[page_id] = dict(planned, page_id=page_id)
                            reserved_workspace = True
                            queue_wait_ms = self._consume_workspace_wait(page_id, scan_id=scan_id, run_id=run_id)

                    started_at = now()
                    claimed_mono = monotonic()
                    card_retry = self.consume_card_claim_retry(page["id"], trigger=trigger, automatic=automatic)
                    trigger_created_at = trigger.get("created_time") if trigger and not automatic else None
                    claim_wait_seconds = None
                    if trigger_created_at:
                        claim_wait_seconds = elapsed_seconds(trigger_created_at, started_at)
                    elif card_retry:
                        claim_wait_seconds = elapsed_seconds(card_retry["first_failed_at"], started_at)
                    run_dir.mkdir(parents=True, mode=0o700)
                    resume_meta = executor.resume_metadata(previous) if previous else {}
                    run = {"id": run_id, "page_id": page["id"], "phase": "claimed", "snapshot": snapshot,
                           "snapshot_hash": fingerprint(snapshot), "machine": self.config.machine_id,
                           "agent": target_agent, "agent_settings": self.config.agents[target_agent],
                           "project_settings": project,
                           "run_dir": str(run_dir), "started_at": started_at, "delivery_format": "page_timeline",
                           "workspace_guide": {"page_id": guide_page_id, "content": guide},
                           "resume_session_id": previous_session,
                           **resume_meta,
                           **planned, **initial_comments}
                    if previous_session and not baseline:
                        run["restore_instructions"] = True
                    if baseline and not resolved_images:
                        old = baseline["snapshot"]
                        run["background_unchanged"] = all(
                            old.get(k) == snapshot.get(k) for k in ("title", "body", "parent")
                        ) and not baseline.get("images")
                    if trigger_created_at:
                        run["trigger_created_at"] = trigger_created_at
                    if claim_wait_seconds is not None:
                        run["claim_wait_seconds"] = round(claim_wait_seconds, 3)
                    if card_retry and card_retry.get("attempts", 0) > 0:
                        run["claim_retry_attempts"] = card_retry["attempts"]
                        run["claim_retry_first_failed_at"] = card_retry["first_failed_at"]
                        run["claim_retry_last_failed_at"] = card_retry["last_failed_at"]
                        run["claim_retry_last_error"] = card_retry["last_error"]
                    if resolved_images:
                        run["images"] = resolved_images
                    run["execution_data_source_id"] = self.config.execution_data_source_id
                    run["primary"] = primary
                    run["updates_issue_status"] = True
                    if (background or resolved_images) and self.runner is execute and run["agent_settings"].get("live_steer", True):
                        run["live_steer"] = True
                    if trigger:
                        run.update(trigger=trigger, agent=agent, agent_settings=self.config.agents[agent],
                                   route_agent=snapshot["agent"], discussion_id=trigger.get("discussion_id"),
                                   resume_session_id=previous_session)
                        if supplements:
                            run["supplements"] = list(supplements)
                    run["permission_policy"] = resolve_permission_policy(
                        run["agent"], run["agent_settings"], self.config.permissions
                    )
                    if trigger and not automatic:
                        # Include unaddressed additions made after the scan snapshot, but
                        # leave later @ requests to their own serialized dispatch.
                        known_ids = {c.get("id") for c in comments}
                        known_ids.update(t.get("id") for t in (trigger, *supplements))
                        sent_ids = self.store.sent_comment_ids(page["id"])
                        excluded_ids = {item["comment"]["id"] for item in self.store.steers(page["id"])
                                        if item["status"] in ("steered", "continued", "sending", "uncertain")}
                        comments = list(comments) + [c for c in listed_comments
                            if c.get("id") not in known_ids | sent_ids | excluded_ids
                            and not mentioned_agents(text_of(c.get("rich_text", [])))]
                    else:
                        if automatic:
                            run["automatic"] = automatic
                        comments, pending = self._todo_comments_context(
                            page["id"], target_agent, history, listed_comments,
                        )
                        if automatic:
                            # Leave pending mentions for their own dispatch.
                            pending_ids = {c["id"] for c in pending}
                            comments = ([c for c in comments if c.get("id") not in pending_ids]
                                        if listed_comments is not None else None)
                        elif pending:
                            run["consumed_triggers"] = pending
                    add_conversation_context(run, baseline, history, comments)
                    if flow:
                        run["harness"] = flow
                    self._in_flight_claims.add(run_id)
                    self.store.put(run)
                finally:
                    self._release_in_flight_images(in_flight_hashes)

                claimed_run_id = run_id
                await asyncio.to_thread(
                    (run_dir / "snapshot.json").write_text,
                    json.dumps(run, ensure_ascii=False, indent=2),
                )
                # An uncertain claim response is reconciled before recovery seals the run.
                t0 = monotonic()
                try:
                    await asyncio.to_thread(
                        self.notion.update,
                        page["id"],
                        status="执行中",
                        run_id=run_id,
                        summary=format_claim_summary(run),
                        **({"flow_stage": stage} if (stage := claim_flow_stage(run)) is not None else {}),
                    )
                except NotionError:
                    metrics["claim_update_ms"] = elapsed_ms(t0)
                    try:
                        receipt_page = await asyncio.to_thread(self.notion.page, page["id"])
                    except NotionError:
                        run["prelaunch_failure"] = CLAIM_UPDATE_FAILURE
                        self.store.put(run)
                        raise
                    if value(receipt_page, "最近运行 ID") != run_id:
                        self.store.rollback_claim(run)
                        raise
                    self.store.clear_network_retry("card", page["id"])
                    if not automatic:
                        run["prelaunch_failure"] = CLAIM_UPDATE_FAILURE
                        self.store.put(run)
                        raise
                else:
                    metrics["claim_update_ms"] = elapsed_ms(t0)
                    self.store.clear_network_retry("card", page["id"])

                t0 = monotonic()
                failure = await self.launch_failure_async(run)
                metrics["launch_check_ms"] = elapsed_ms(t0)
                if failure:
                    if failure == CLOSED:
                        return None
                    await self.seal_async(run, "启动前派单条件变化，未启动 Agent", prelaunch_failure=failure)
                    await self.try_deliver_async(run, background=background)
                    return None

                claim_outcome = "claimed"
                claim_verify_ms = elapsed_ms(verify_start)
                self._run_monotonics[run_id] = {
                    "claimed_at": claimed_mono,
                    "scan_id": scan_id,
                    "queue_wait_ms": queue_wait_ms,
                    "claim_verify_ms": claim_verify_ms,
                    "background": background,
                }
                job = asyncio.create_task(self.run_claimed(run, self.config))
                self.jobs[run_id] = (run, job)
                self._in_flight_claims.discard(run_id)
                if reserved_workspace:
                    self._workspace_reservations.pop(page_id, None)
                    reserved_workspace = False
                job.add_done_callback(lambda task: self.finish_job(run_id, task))
            except Exception:
                if claim_outcome == "skipped":
                    claim_outcome = "error"
                raise
            finally:
                if claimed_run_id is not None:
                    self._in_flight_claims.discard(claimed_run_id)
                if reserved_workspace:
                    self._workspace_reservations.pop(page_id, None)
                emit_timing(
                    "claim_verify",
                    scan_id=scan_id,
                    page_id=page_id,
                    run_id=claimed_run_id,
                    agent=target_agent,
                    duration_ms=elapsed_ms(verify_start),
                    outcome=claim_outcome,
                    **metrics,
                    **acc.snapshot(),
                )
        if not background:
            await job

    def launch_failure(self, run):
        page = self.notion.page(run["page_id"])
        if page.get("archived") or page.get("in_trash"):
            return "卡片已归档或移入回收站"
        if self.lifecycle.observe_page(page):
            return CLOSED
        if (value(page, "最近运行 ID") != run["id"] or value(page, "状态") != "执行中"
                or not self.route_matches(page, run)):
            return "核对 Notion 路由与任务状态"
        return None

    async def launch_failure_async(self, run):
        if type(self).launch_failure is not Worker.launch_failure or "launch_failure" in self.__dict__:
            return self.launch_failure(run)
        page = await asyncio.to_thread(self.notion.page, run["page_id"])
        if page.get("archived") or page.get("in_trash"):
            return "卡片已归档或移入回收站"
        if self.lifecycle.observe_page(page):
            return CLOSED
        route_ok = await asyncio.to_thread(self.route_matches, page, copy.deepcopy(run))
        if value(page, "最近运行 ID") != run["id"] or value(page, "状态") != "执行中" or not route_ok:
            return "核对 Notion 路由与任务状态"
        return None

    async def prepare_worktree(self, run, config):
        if not run.get("workspace_ready"):
            run["workspace_preparing"] = True
            self.store.put(run)
        start = monotonic()
        outcome = "ok"
        task = asyncio.create_task(asyncio.to_thread(workspace.prepare, run, child_environment(config)))
        try:
            run.update(await asyncio.shield(task))
        except asyncio.CancelledError:
            outcome = "cancelled"
            # Finish the local Git operation before sealing this run or releasing the worker lock.
            result, = await asyncio.gather(task, return_exceptions=True)
            if isinstance(result, dict):
                run.update(result)
            raise
        except ValueError as error:
            outcome = "error"
            run["workspace_problem"] = str(error)
            raise
        except Exception:
            outcome = "error"
            raise
        finally:
            run.pop("workspace_preparing", None)
            self.store.put(run)
            dur = elapsed_ms(start)
            if run["id"] in self._run_monotonics:
                self._run_monotonics[run["id"]]["workspace_prepare_ms"] = dur
            emit_timing(
                "workspace_prepare",
                scan_id=(self._run_monotonics.get(run["id"]) or {}).get("scan_id"),
                page_id=run["page_id"],
                run_id=run["id"],
                agent=run.get("agent"),
                workspace_provider=run.get("workspace_provider", "worktree"),
                duration_ms=dur,
                outcome=outcome,
            )

    def _archive_attempt_logs(self, run_dir: Path, attempt: int):
        for name, suffix in (
            ("events.jsonl", ".jsonl"),
            ("stderr.log", ".log"),
            ("last-message.txt", ".txt"),
            (PROGRESS_FILENAME, ".json"),
        ):
            src = run_dir / name
            if src.is_file():
                stem = name[:-len(suffix)]
                dst = run_dir / f"{stem}.attempt-{attempt}{suffix}"
                try:
                    src.replace(dst)
                except OSError:
                    pass

    def _sync_execution_retry_summary(self, run, failure, attempt: int, max_attempts: int, delay: float):
        if not updates_issue_status(run) or self.lifecycle.should_skip_progress(run):
            return
        summary = format_execution_retry_summary(run, failure, attempt, max_attempts, delay)
        if not summary:
            return
        try:
            page = self.notion.page(run["page_id"])
            if page.get("archived") or page.get("in_trash"):
                return
            if self.lifecycle.observe_page(page):
                return
            if (value(page, "最近运行 ID") != run["id"]
                    or value(page, "状态") != "执行中"
                    or not self.route_matches(page, run)):
                return
            if value(page, "运行摘要") != summary:
                self.notion.update(run["page_id"], summary=summary)
        except NotionError as error:
            log.warning("自动重试摘要回写失败，继续执行重试：%s", error)

    async def _sync_execution_retry_summary_async(self, run, failure, attempt: int, max_attempts: int, delay: float):
        if not updates_issue_status(run) or self.lifecycle.should_skip_progress(run):
            return
        summary = format_execution_retry_summary(run, failure, attempt, max_attempts, delay)
        if not summary:
            return
        try:
            async with self._page_update_lock(run["page_id"]):
                if self.lifecycle.should_skip_progress(run):
                    return
                page = await asyncio.to_thread(self.notion.page, run["page_id"])
                if page.get("archived") or page.get("in_trash"):
                    return
                if self.lifecycle.observe_page(page):
                    return
                route_ok = await asyncio.to_thread(self.route_matches, page, copy.deepcopy(run))
                if (value(page, "最近运行 ID") != run["id"]
                        or value(page, "状态") != "执行中"
                        or not route_ok):
                    return
                if self.lifecycle.should_skip_progress(run):
                    return
                if value(page, "运行摘要") != summary:
                    await asyncio.to_thread(self.notion.update, run["page_id"], summary=summary)
        except NotionError as error:
            log.warning("自动重试摘要回写失败，继续执行重试：%s", error)

    async def _verify_retry_allowed(self, run):
        """Re-check Notion before an automatic retry; pause on unknown status and never proceed unverified."""
        rechecks = iter(RETRY_VERIFY_DELAYS)
        while True:
            if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                return CLOSED
            try:
                return await self.launch_failure_async(run)
            except NotionError as error:
                try:
                    wait = next(rechecks)
                except StopIteration:
                    log.warning("自动重试前仍无法核实卡片状态，已暂停重试：%s", error)
                    return RETRY_VERIFY_UNKNOWN
                log.warning("自动重试前无法核实卡片状态，暂停 %s 秒后重新核实：%s", wait, error)
                await asyncio.sleep(wait)

    async def run_claimed(self, run, config):
        run_dir = Path(run["run_dir"])
        prelaunch_step = "准备本地任务文件"
        run_mono = self._run_monotonics.setdefault(run["id"], {"claimed_at": monotonic()})
        scan_id = run_mono.get("scan_id")
        background = bool(run_mono.get("background", False))
        with timing_scope(scan_id=scan_id, page_id=run["page_id"], run_id=run["id"], agent=run.get("agent"), phase="run"):
            try:
                if run.get("workspace_branch"):
                    prelaunch_step = "准备 Git worktree"
                    await self.prepare_worktree(run, config)
                    prelaunch_step = "核对 Notion 路由与任务状态"
                    check_start = monotonic()
                    failure = await self.launch_failure_async(run)
                    post_check_ms = elapsed_ms(check_start)
                    if failure:
                        emit_timing(
                            "workspace_prepare",
                            page_id=run["page_id"],
                            run_id=run["id"],
                            workspace_provider=run.get("workspace_provider", "worktree"),
                            post_prepare_check_ms=post_check_ms,
                            outcome="closed" if failure == CLOSED else "prelaunch_changed",
                        )
                        if failure == CLOSED:
                            return
                        await self.seal_async(run, "准备工作区期间派单条件变化，未启动 Agent", prelaunch_failure=failure)
                        run_mono["finished_at"] = monotonic()
                        await self.try_deliver_async(run, background=background)
                        return
                    prelaunch_step = "准备本地任务文件"
                if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                    self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                    return

                # Write local prompt/instructions BEFORE flushing stats so stats latency never delays Agent launch.
                enabled_agents = [
                    name for name in AGENT_NAMES
                    if (agent_cfg := config.agents.get(name)) and agent_cfg.get("enabled", True)
                ]
                prompt_text = prompt_for(run, enabled_agents=enabled_agents)
                needs_resume_instructions = get_executor(run["agent"]).needs_instructions_on_resume

                def write_local_inputs():
                    if not run.get("resume_session_id") or run.get("restore_instructions") or needs_resume_instructions:
                        (run_dir / "project-instructions.txt").write_text(run["project_settings"].get("instructions", ""))
                        (run_dir / "workspace-guide.txt").write_text(run["workspace_guide"]["content"])
                        (run_dir / "protocol.txt").write_text(protocol_for(run))
                        if plugin_text := (run.get("harness") or {}).get("system_prompt"):
                            (run_dir / "harness-instructions.txt").write_text(plugin_text)
                    (run_dir / "prompt.txt").write_text(prompt_text)

                await asyncio.to_thread(write_local_inputs)
                prompt_mono = monotonic()
                claim_to_prompt_ms = elapsed_ms(run_mono["claimed_at"], prompt_mono)
                run_mono["claim_to_prompt_ms"] = claim_to_prompt_ms

                # The start row and notice retry independently of the Agent.
                notify = config.comments and not run.get("automatic")
                if notify:
                    run.setdefault("comment_operations", {})["claim"] = {"target_discussion_id": run.get("discussion_id")}
                self.store.put(run, stats=self.execution_stats(run), claim_notice=notify)
                if notify:
                    self.schedule_claim_notices()
                if background:
                    self.schedule_stats()
                else:
                    await self.flush_stats_async(run)

                original_resume = run.get("resume_session_id")
                original_resume_file = run.get("resume_session_file")
                max_retries = len(EXECUTION_RETRY_DELAYS)
                attempt = 0
                exec_start = None
                exec_ms_total = 0.0
                retry_wait_ms = 0.0
                launch_emitted = False
                exec_outcome = "succeeded"

                def emit_launch(running_mono, *, outcome="running"):
                    nonlocal launch_emitted, exec_start
                    if launch_emitted:
                        return
                    launch_emitted = True
                    prompt_to_spawn_ms = elapsed_ms(prompt_mono, running_mono)
                    claim_to_running_ms = elapsed_ms(run_mono["claimed_at"], running_mono)
                    run_mono["prompt_to_spawn_ms"] = prompt_to_spawn_ms
                    run_mono["claim_to_running_ms"] = claim_to_running_ms
                    if outcome == "running" and exec_start is None:
                        exec_start = running_mono
                    emit_timing(
                        "agent_launch",
                        claim_to_prompt_ms=claim_to_prompt_ms,
                        prompt_to_spawn_ms=prompt_to_spawn_ms,
                        claim_to_running_ms=claim_to_running_ms,
                        outcome=outcome,
                    )

                try:
                    while True:
                        prelaunch_step = "准备启动 Agent CLI"
                        attempt_running_at = None

                        def on_running(running_mono):
                            nonlocal attempt_running_at
                            attempt_running_at = running_mono
                            emit_launch(running_mono, outcome="running")

                        attempt_start = monotonic()
                        try:
                            if self.runner is execute:
                                if run.get("live_steer"):
                                    await execute(
                                        config, run, self.store,
                                        register_turn=lambda turn: self.turns.__setitem__(run["id"], turn),
                                        on_running=on_running,
                                    )
                                else:
                                    await execute(config, run, self.store, on_running=on_running)
                            else:
                                # Custom/test runner: keep 3-argument signature and record launch at runner start.
                                attempt_running_at = attempt_start
                                emit_launch(attempt_start, outcome="running")
                                await self.runner(config, run, self.store)
                        except asyncio.CancelledError:
                            if attempt_running_at is not None:
                                exec_ms_total += elapsed_ms(attempt_running_at)
                            exec_outcome = "stopped" if (
                                self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"])
                            ) else "cancelled"
                            if not launch_emitted:
                                emit_launch(monotonic(), outcome=exec_outcome)
                            if exec_outcome == "stopped":
                                self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                                return
                            await self.seal_async(
                                run, "服务停止，任务中断；请检查保留的工作区和日志",
                                prelaunch_failure=prelaunch_step if run["phase"] == "claimed" else None,
                            )
                            raise
                        except Exception as error:
                            if attempt_running_at is not None:
                                exec_ms_total += elapsed_ms(attempt_running_at)
                            if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                                exec_outcome = "stopped"
                                if not launch_emitted:
                                    emit_launch(monotonic(), outcome="stopped")
                                self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                                return
                            if not launch_emitted:
                                emit_launch(monotonic(), outcome="failed")
                            run["error"] = f"{type(error).__name__}: {error}"
                            if run["phase"] == "claimed":
                                run["prelaunch_failure"] = prelaunch_step
                        else:
                            if attempt_running_at is not None:
                                exec_ms_total += elapsed_ms(attempt_running_at)
                            if not launch_emitted:
                                emit_launch(monotonic(), outcome="running")
                            if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                                exec_outcome = "stopped"
                                self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                                return

                        final_answer = run.get("final_answer", run.get("answer", ""))
                        final_reply = readable_answer(final_answer)
                        readable_full = readable_answer(run.get("answer", "")) if "final_answer" in run else final_reply
                        candidate_failure = classify_run_failure(
                            run,
                            readable_reply=readable_full,
                            final_readable_reply=final_reply,
                        )
                        if candidate_failure is None:
                            exec_outcome = "succeeded"
                            break

                        has_live_steers = any(
                            item["run_id"] == run["id"] and item["status"] in ("sending", "steered", "continued", "uncertain")
                            for item in self.store.steers(run["page_id"])
                        )
                        safe_retry, skip_reason = can_safely_auto_retry(
                            run,
                            candidate_failure,
                            has_live_steers=has_live_steers,
                            has_partial_answer=bool(readable_full.strip()),
                        )
                        if safe_retry and attempt < max_retries:
                            delay = EXECUTION_RETRY_DELAYS[attempt]
                            next_attempt = attempt + 1
                            await self._sync_execution_retry_summary_async(run, candidate_failure, next_attempt, max_retries, delay)
                            if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                                exec_outcome = "stopped"
                                self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                                return
                            log.warning(
                                "运行 %s 遇到可安全重放的 %s，将在 %s 秒后核实卡片状态并执行第 %s/%s 次自动重试",
                                run["id"], candidate_failure.code, delay, next_attempt, max_retries,
                            )
                            retry_wait_start = monotonic()
                            try:
                                await asyncio.sleep(delay)
                                failure_check = await self._verify_retry_allowed(run)
                            except asyncio.CancelledError:
                                retry_wait_ms += elapsed_ms(retry_wait_start)
                                exec_outcome = "stopped" if (
                                    self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"])
                                ) else "cancelled"
                                if exec_outcome == "stopped":
                                    self.lifecycle.finalize_live_stop(run, prelaunch_step="等待自动重试")
                                    return
                                await self.seal_async(run, "服务停止，任务中断；请检查保留的工作区和日志", prelaunch_failure="等待自动重试")
                                raise
                            retry_wait_ms += elapsed_ms(retry_wait_start)
                            if failure_check == CLOSED:
                                exec_outcome = "stopped"
                                self.lifecycle.finalize_live_stop(run, prelaunch_step="等待自动重试")
                                return
                            if failure_check == RETRY_VERIFY_UNKNOWN:
                                exec_outcome = "failed"
                                run["execution_retry_skipped_reason"] = "重试前无法核实卡片状态，已暂停自动重试"
                                break
                            if failure_check:
                                exec_outcome = "failed"
                                await self.seal_async(run, "自动重试前派单条件变化，未重启 Agent", prelaunch_failure=failure_check)
                                run_mono["finished_at"] = monotonic()
                                if not self.lifecycle.is_stop_requested(run["id"]):
                                    await self.try_deliver_async(run, background=background)
                                return
                            attempt = next_attempt
                            run["execution_retry_attempts"] = attempt
                            run.setdefault("execution_retry_history", []).append({
                                "attempt": attempt,
                                "code": candidate_failure.code,
                                "delay_seconds": delay,
                                "at": now(),
                            })
                            self._archive_attempt_logs(run_dir, attempt)
                            self.turns.pop(run["id"], None)
                            self.progress_streams.pop(run["id"], None)
                            for key in (
                                "error", "protocol_error", "protocol_success", "exit_code",
                                "answer", "final_answer", "permission_denied", "side_effects_observed",
                                "progress_seen", "error_events", "malformed_events", "replay_safe",
                                "failure", "startup_diagnostic", "pid", "process_stamp",
                                "last_progress_summary", "progress_retry",
                            ):
                                run.pop(key, None)
                            run.pop("session_id", None)
                            run.pop("session_file", None)
                            if original_resume is not None:
                                run["resume_session_id"] = original_resume
                            if original_resume_file is not None:
                                run["resume_session_file"] = original_resume_file
                            run["phase"] = "claimed"
                            self.store.put(run)
                            continue

                        exec_outcome = "failed"
                        if safe_retry and attempt >= max_retries and attempt > 0:
                            run["execution_retry_exhausted"] = True
                        elif skip_reason:
                            run["execution_retry_skipped_reason"] = skip_reason
                        break
                finally:
                    exec_ms = round(exec_ms_total, 1)
                    run_mono["agent_execution_ms"] = exec_ms
                    emit_timing(
                        "agent_execution",
                        duration_ms=exec_ms,
                        retry_wait_ms=retry_wait_ms,
                        attempts=attempt + 1,
                        exit_code=run.get("exit_code"),
                        outcome=exec_outcome,
                    )
            except asyncio.CancelledError:
                if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                    self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                    return
                await self.seal_async(
                    run, "服务停止，任务中断；请检查保留的工作区和日志",
                    prelaunch_failure=prelaunch_step if run["phase"] == "claimed" else None,
                )
                raise
            except Exception as error:
                if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                    self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                    return
                await self.seal_async(
                    run, f"{type(error).__name__}: {error}",
                    prelaunch_failure=prelaunch_step if run["phase"] == "claimed" else None,
                )
            else:
                if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                    self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                    return
                await self.seal_async(run)
            run_mono["finished_at"] = monotonic()
            if not self.lifecycle.is_stop_requested(run["id"]):
                await self.try_deliver_async(run, background=background)

    def _progress_tracker(self, run):
        attempt = int(run.get("execution_retry_attempts") or 0)
        tracker = self.progress_streams.get(run["id"])
        if tracker is None or tracker.attempt != attempt:
            tracker = self.progress_streams[run["id"]] = ProgressTracker(run["id"], attempt=attempt)
        return tracker

    def flush_progress(self):
        current_dt = datetime.now(timezone.utc)
        current_time = current_dt.timestamp()
        for run, task in list(self.jobs.values()):
            if task.done() or run["phase"] != "running" or not updates_issue_status(run):
                continue
            if self.lifecycle.should_skip_progress(run):
                continue
            latest = self.store.latest_status_run(run["page_id"])
            if not latest or latest["id"] != run["id"]:
                continue
            tracker = self._progress_tracker(run)
            summary = format_running_progress_summary(
                run, tracker.summary(Path(run["run_dir"]) / PROGRESS_FILENAME, current_time)
            )
            if summary is None or summary == run.get("last_progress_summary"):
                continue
            try:
                page = self.notion.page(run["page_id"])
                if (page.get("archived") or page.get("in_trash") or value(page, "状态") != "执行中"
                        or value(page, "最近运行 ID") != run["id"]):
                    continue
                if value(page, "运行摘要") != summary:
                    self.notion.update(run["page_id"], summary=summary)
                run["last_progress_summary"] = summary
                if run.pop("progress_retry", None) is not None:
                    self.store.put(run)
            except NotionError as error:
                failed_at = current_dt.isoformat()
                retry = run.get("progress_retry") or {}
                run["progress_retry"] = {
                    "stage": "进度回写",
                    "attempts": retry.get("attempts", 0) + 1,
                    "first_failed_at": retry.get("first_failed_at") or failed_at,
                    "last_failed_at": failed_at,
                    "last_error": f"{type(error).__name__}: {error}",
                }
                self.store.put(run)
                log.warning("执行进度回写待重试：%s", error)

    async def flush_progress_async(self):
        # Preserve test monkeypatching of worker.flush_progress while keeping production non-blocking.
        if type(self).flush_progress is not Worker.flush_progress or "flush_progress" in self.__dict__:
            self.flush_progress()
            return
        current_dt = datetime.now(timezone.utc)
        current_time = current_dt.timestamp()

        def still_running(run, task) -> bool:
            if task.done() or run.get("phase") != "running" or not updates_issue_status(run):
                return False
            if run["id"] not in self.jobs or self.lifecycle.should_skip_progress(run):
                return False
            latest = self.store.latest_status_run(run["page_id"])
            return bool(latest and latest["id"] == run["id"] and latest.get("phase") == "running")

        async def sync_one(run, task):
            if not still_running(run, task):
                return
            tracker = self._progress_tracker(run)
            raw_summary = await asyncio.to_thread(
                tracker.summary, Path(run["run_dir"]) / PROGRESS_FILENAME, current_time
            )
            summary = format_running_progress_summary(run, raw_summary)
            if summary is None or summary == run.get("last_progress_summary"):
                return
            if not still_running(run, task):
                return
            with timing_scope(page_id=run["page_id"], run_id=run["id"], agent=run.get("agent"), phase="progress"):
                try:
                    page = await asyncio.to_thread(self.notion.page, run["page_id"])
                    if (page.get("archived") or page.get("in_trash") or value(page, "状态") != "执行中"
                            or value(page, "最近运行 ID") != run["id"]):
                        return
                    lock = self._page_update_lock(run["page_id"])
                    had_contention = lock.locked() or bool(getattr(lock, "_waiters", None))
                    async with lock:
                        # Re-verify live local run state after async page read and lock acquisition
                        # so a late progress writeback can never overwrite final delivery summary.
                        if not still_running(run, task):
                            return
                        if had_contention:
                            page = await asyncio.to_thread(self.notion.page, run["page_id"])
                            if (page.get("archived") or page.get("in_trash") or value(page, "状态") != "执行中"
                                    or value(page, "最近运行 ID") != run["id"] or not still_running(run, task)):
                                return
                        if value(page, "运行摘要") != summary:
                            await asyncio.to_thread(self.notion.update, run["page_id"], summary=summary)
                        if still_running(run, task):
                            run["last_progress_summary"] = summary
                            if run.pop("progress_retry", None) is not None:
                                self.store.put(run)
                except NotionError as error:
                    if not still_running(run, task):
                        return
                    failed_at = current_dt.isoformat()
                    retry = run.get("progress_retry") or {}
                    run["progress_retry"] = {
                        "stage": "进度回写",
                        "attempts": retry.get("attempts", 0) + 1,
                        "first_failed_at": retry.get("first_failed_at") or failed_at,
                        "last_failed_at": failed_at,
                        "last_error": f"{type(error).__name__}: {error}",
                    }
                    self.store.put(run)
                    log.warning("执行进度回写待重试：%s", error)

        await asyncio.gather(*(sync_one(run, task) for run, task in list(self.jobs.values())))

    async def publish_progress(self):
        while True:
            await self.flush_progress_async()
            await asyncio.sleep(self.config.poll_seconds)

    def record_closed_card(self, page, current_time=None):
        self.lifecycle.record_closed_card(page, current_time=current_time)

    def sync_reopened_card(self, page, current_time=None):
        self.lifecycle.sync_reopened_card(page, current_time=current_time)

    def page_reopen_cutoff(self, page_id):
        return self.lifecycle.page_reopen_cutoff(page_id)

    async def _guards_machine_async(self, run, *, page_cache=None):
        if (run["id"] in self.jobs
                or run["id"] in self.deliveries
                or run["id"] in self._in_flight_claims
                or run["page_id"] in self._claiming_pages):
            return False
        if await asyncio.to_thread(process_alive, run):
            return True
        if run.get("ended_at"):
            return False
        if (
            self.lifecycle.is_page_unknown(run["page_id"], page_cache=page_cache)
            and run.get("phase") != "hold"
            and not (run.get("phase") == "spawning" and not run.get("pid"))
            and not run.get("workspace_preparing")
        ):
            return False
        return True

    def _background_tasks(self):
        return [task for task in (self.stats_task, self.steer_notice_task, *self.deliveries.values(),
                                  *self._followup_tasks.values(), *self.delivery.pending_tasks())
                if task is not None and not task.done()]

    async def wait_for_background_tasks(self):
        # A retry can finish delivery and enqueue a follow-up while we wait.
        while pending := self._background_tasks():
            await asyncio.gather(*pending, return_exceptions=True)

    async def scan(self, dry_run=False, *, background=False):
        scan_id = f"scan-{uuid.uuid4().hex[:12]}"
        scan_start = monotonic()
        acc = RequestAccumulator()
        phase_ms: dict[str, float] = {}
        rows_count = 0
        comments_read = 0
        claimed_count = 0
        scan_outcome = "ok"

        with timing_scope(scan_id=scan_id, phase="scan", accumulator=acc):
            maintenance_task = None
            try:
                if not dry_run:
                    if not background:
                        t0 = monotonic()
                        checked_pages = await self.lifecycle.reconcile_pending_cards()
                        phase_ms["reconcile_ms"] = elapsed_ms(t0)

                        t0 = monotonic()
                        await self.scan_steers(page_cache=checked_pages, background=False)
                        phase_ms["steers_ms"] = elapsed_ms(t0)

                        t0 = monotonic()
                        await self.recover_async(page_cache=checked_pages, background=False)
                        phase_ms["recover_ms"] = elapsed_ms(t0)

                        t0 = monotonic()
                        await self.flush_stats_async(page_cache=checked_pages)
                        phase_ms["stats_ms"] = elapsed_ms(t0)

                        t0 = monotonic()
                        self.schedule_notices(page_cache=checked_pages)
                        phase_ms["notices_ms"] = elapsed_ms(t0)

                        await asyncio.to_thread(self.maybe_prune_image_cache)
                        active_runs = self.store.all(active=True)
                        guarded = []
                        for run in active_runs:
                            if await self._guards_machine_async(run, page_cache=checked_pages):
                                guarded.append(run["id"])
                        if guarded:
                            scan_outcome = "guarded"
                            log.warning("运行 %s 的进程可能仍在执行，本轮不接新任务", ", ".join(guarded))
                            return []
                    else:
                        # First check only unsealed/held orphan runs that can guard the whole machine.
                        checked_pages = {}
                        recovered_run_ids: set[str] = set()
                        active_runs = self.store.all(active=True)
                        guard_candidates = [
                            run for run in active_runs
                            if run["id"] not in self.jobs
                            and run["id"] not in self.deliveries
                            and run["id"] not in self._in_flight_claims
                            and run["page_id"] not in self._claiming_pages
                            and (not run.get("ended_at") or run.get("phase") == "hold")
                        ]
                        guarded = []
                        if guard_candidates:
                            guard_page_ids = list(dict.fromkeys(run["page_id"] for run in guard_candidates))
                            t0 = monotonic()
                            await self.lifecycle.reconcile_pending_cards(
                                page_ids=guard_page_ids, page_cache=checked_pages,
                            )
                            phase_ms["reconcile_ms"] = elapsed_ms(t0)
                            await self.recover_async(
                                page_cache=checked_pages,
                                background=True,
                                page_ids=guard_page_ids,
                                seen_run_ids=recovered_run_ids,
                            )
                            for run in self.store.all(active=True):
                                if await self._guards_machine_async(run, page_cache=checked_pages):
                                    guarded.append(run["id"])

                        # Run remaining pending-card reconciliation, live-steer scanning, recovery retries,
                        # stats, and notices even when a guarded hold/orphan blocks new claims; in normal
                        # unguarded scans run it concurrently with board query & claim discovery.
                        async def run_background_maintenance():
                            maint_t0 = monotonic()
                            since = datetime.fromisoformat(self.store.comments_since)
                            pending_ids = self.lifecycle.pending_page_ids()
                            steer_tasks: list[asyncio.Task] = []
                            live_jobs_by_page: dict[str, list[tuple[dict, asyncio.Task]]] = {}
                            for run, job in list(self.jobs.values()):
                                live_jobs_by_page.setdefault(run["page_id"], []).append((run, job))

                            async def on_page_checked(pid, _status):
                                # Trigger this card's live steer & delivery recovery immediately without
                                # waiting for slower unrelated pending cards to finish reconciling.
                                for live_run, live_job in live_jobs_by_page.get(pid, ()):
                                    async def scan_one(r=live_run, t=live_job):
                                        try:
                                            await self.scan_live_comments(r, t, since, page_cache=checked_pages)
                                        except Exception as err:
                                            log.warning("补充指令扫描待重试：%s: %s", type(err).__name__, err)

                                    steer_tasks.append(asyncio.create_task(scan_one()))
                                await self.recover_async(
                                    page_cache=checked_pages,
                                    background=True,
                                    page_ids=(pid,),
                                    seen_run_ids=recovered_run_ids,
                                )

                            t_rec = monotonic()
                            await self.lifecycle.reconcile_pending_cards(
                                page_ids=pending_ids,
                                page_cache=checked_pages,
                                on_checked=on_page_checked,
                            )
                            phase_ms["reconcile_ms"] = elapsed_ms(maint_t0)
                            phase_ms["recover_ms"] = elapsed_ms(t_rec)

                            steer_t0 = monotonic()
                            if steer_tasks:
                                await asyncio.gather(*steer_tasks, return_exceptions=True)
                            if self.steer_notice_task is None or self.steer_notice_task.done():
                                if self.store.steers(outstanding=True):
                                    self.steer_notice_task = asyncio.create_task(
                                        self._flush_steer_notices(page_cache=checked_pages)
                                    )
                            phase_ms["steers_ms"] = elapsed_ms(steer_t0)

                            t_stats = monotonic()
                            self.schedule_stats(page_cache=checked_pages)
                            phase_ms["stats_ms"] = elapsed_ms(t_stats)

                            t_not = monotonic()
                            self.schedule_notices(page_cache=checked_pages)
                            phase_ms["notices_ms"] = elapsed_ms(t_not)

                            await asyncio.to_thread(self.maybe_prune_image_cache)

                        if guarded:
                            await run_background_maintenance()
                            scan_outcome = "guarded"
                            log.warning("运行 %s 的进程可能仍在执行，本轮不接新任务", ", ".join(guarded))
                            return []

                        maintenance_task = asyncio.create_task(run_background_maintenance())

                t0 = monotonic()
                try:
                    await self.refresh_projects_async(sync=not dry_run)
                except NotionError as error:
                    scan_outcome = "error"
                    if not dry_run:
                        self.record_global_scan_failure("刷新项目配置", error)
                    raise
                finally:
                    phase_ms["projects_ms"] = elapsed_ms(t0)

                t0 = monotonic()
                try:
                    status = "待办" if dry_run else None
                    with timing_scope(phase="query"):
                        if getattr(self.notion, "project_property_type", None) == "relation":
                            rows = await asyncio.to_thread(
                                self.notion.query, self.config.machine_id,
                                project_ids=list(self.config.projects), status=status,
                            )
                        else:
                            rows = await asyncio.to_thread(
                                self.notion.query, self.config.machine_id, status=status,
                            )
                except NotionError as error:
                    scan_outcome = "error"
                    if not dry_run:
                        self.record_global_scan_failure("扫描任务列表", error)
                    raise
                finally:
                    phase_ms["query_ms"] = elapsed_ms(t0)

                rows_count = len(rows)
                page_cache = {row["id"].replace("-", ""): row for row in rows}
                claimed_pages = set()
                comments_by_page = {}
                entries_by_page = {}
                handled_todo_pages = set()
                uncertain_claim = False

                async def evaluate_and_dispatch_todo(page, page_comments, *, eff_page=None):
                    nonlocal claimed_count, uncertain_claim
                    page_id = page["id"]
                    handled_todo_pages.add(page_id)
                    if uncertain_claim:
                        return False
                    eligible_before_body = False
                    try:
                        resolved_page = eff_page if eff_page is not None else await asyncio.to_thread(
                            self.effective_page, page, page_cache=page_cache
                        )
                        if self.foreign_child_project(resolved_page):
                            return False
                        if background and await self.project_busy(
                            resolved_page, ignore_page_reservation=(page_id in self._claiming_pages)
                        ):
                            if not self.candidate(resolved_page):
                                self._record_workspace_wait(page_id, scan_id=scan_id)
                            return False
                        reason = self.candidate(resolved_page)
                        if not reason:
                            eligible_before_body = True
                            if dry_run:
                                try:
                                    body, body_images = await asyncio.to_thread(
                                        self.read_body_and_images, resolved_page["id"], start_index=1, source="body"
                                    )
                                    parent_images = []
                                    if "direct_parent" in resolved_page:
                                        _, parent_images = await asyncio.to_thread(
                                            self.read_body_and_images,
                                            resolved_page["direct_parent"]["id"],
                                            start_index=len(body_images) + 1,
                                            source="parent",
                                        )
                                    if not body.strip() and not self.store.history(resolved_page["id"]):
                                        reason = "任务正文不能为空"
                                    elif raw_imgs := [*body_images, *parent_images]:
                                        image_error = await asyncio.to_thread(
                                            self.check_image_capability, assignee(resolved_page), raw_imgs
                                        )
                                        if image_error:
                                            reason = image_error
                                except ValueError as error:
                                    reason = str(error)
                    except Exception as error:
                        # One unreadable card must not stop the rest of the queue.
                        log.error("任务 %s 读取失败，本轮跳过：%s: %s", page_id, type(error).__name__, error)
                        if not dry_run and isinstance(error, NotionError):
                            await self.record_card_claim_retry_async(
                                page, error, detail="读取任务", source="todo_claim",
                                known_pending=eligible_before_body,
                            )
                        entries_by_page[page_id] = {
                            "id": page_id, "title": value(page, "任务"), "eligible": False, "reason": f"读取失败：{error}"
                        }
                        return False
                    entry = {
                        "id": page_id, "title": value(resolved_page, "任务"),
                        "eligible": not bool(reason), "reason": reason,
                    }
                    entries_by_page[page_id] = entry
                    if dry_run:
                        return False
                    if reason == WAITING:
                        log.info("任务 %s 等待本地运行对账，本轮跳过", page_id)
                        return False
                    if reason in (MANUAL, CLOSED):
                        return False
                    claimed = len(self.store.history(page_id))
                    try:
                        if reason:
                            await self.reject_async(resolved_page, reason)
                            return False
                        declined = await self.accept(
                            resolved_page,
                            comments=page_comments,
                            background=background,
                            projects_fresh=True,
                            scan_id=scan_id,
                        )
                        if declined:
                            entry.update(eligible=False, reason=declined)
                    except Exception as error:
                        log.error("任务 %s 处理失败，只影响该任务：%s: %s", page_id, type(error).__name__, error)
                        if not reason:
                            entry.update(eligible=False, reason=f"读取失败：{error}")
                        if len(self.store.history(page_id)) == claimed:
                            if isinstance(error, NotionError) and not reason:
                                await self.record_card_claim_retry_async(
                                    resolved_page, error, detail="接单准备", source="todo_claim",
                                    known_pending=True,
                                )
                            return False
                        # Reconcile an uncertain claim before accepting more work.
                        uncertain_claim = True
                        return True
                    if len(self.store.history(page_id)) != claimed:
                        claimed_count += 1
                        return True
                    return False

                if not dry_run:
                    t0 = monotonic()
                    on_todo = (
                        (lambda p, cs: evaluate_and_dispatch_todo(p, cs, eff_page=p))
                        if background else None
                    )
                    stop = await self.scan_comments(
                        rows,
                        background=background,
                        page_cache=page_cache,
                        claimed_pages=claimed_pages,
                        comments_by_page=comments_by_page,
                        on_unclaimed_todo=on_todo,
                        projects_fresh=True,
                        scan_id=scan_id,
                    )
                    phase_ms["comments_ms"] = elapsed_ms(t0)
                    comments_read = len(comments_by_page)
                    claimed_count += len(claimed_pages)
                    self.clear_global_scan_failure()
                    if stop:
                        return []

                t0 = monotonic()
                for page in rows:
                    page_id = page["id"]
                    if page_id in claimed_pages or page_id in handled_todo_pages:
                        continue
                    if value(page, "状态") != "待办" or page.get("archived") or page.get("in_trash"):
                        continue
                    if not dry_run and page_id not in comments_by_page:
                        # Cards skipped before list_comments because of active local runs still report WAITING.
                        if any(r["phase"] != "complete" for r in self.store.history(page_id)):
                            entries_by_page[page_id] = {
                                "id": page_id, "title": value(page, "任务"), "eligible": False, "reason": WAITING,
                            }
                            log.info("任务 %s 等待本地运行对账，本轮跳过", page_id)
                        continue
                    stop_after = await evaluate_and_dispatch_todo(page, comments_by_page.get(page_id, ()))
                    if uncertain_claim or (not background and stop_after):
                        break
                phase_ms["todo_ms"] = elapsed_ms(t0)

                result = [entries_by_page[row["id"]] for row in rows if row["id"] in entries_by_page]
                if maintenance_task is not None:
                    await maintenance_task
                    maintenance_task = None
                return result
            finally:
                if maintenance_task is not None:
                    if not maintenance_task.done():
                        maintenance_task.cancel()
                    await asyncio.gather(maintenance_task, return_exceptions=True)
                emit_timing(
                    "scan_round",
                    scan_id=scan_id,
                    mode="dry_run" if dry_run else ("background" if background else "once"),
                    duration_ms=elapsed_ms(scan_start),
                    outcome=scan_outcome,
                    rows_scanned=rows_count,
                    comments_read=comments_read,
                    claimed_count=claimed_count,
                    active_jobs=len(self.jobs),
                    active_deliveries=len(self.deliveries),
                    **phase_ms,
                    **acc.snapshot(),
                )

    async def once(self):
        result = await self.scan()
        # The one-shot process may exit after delivering a result. Give any notice already
        # in flight a chance to save its receipt before closing the event loop.
        await self.wait_for_background_tasks()
        return result

    def recover_steer(self, item):
        prior = self.store.get(item["run_id"])
        if item["status"] == "pending" and (not prior or prior.get("ended_at")):
            self.store.steer_status(item, "followup")
        elif item["status"] == "sending":
            events = Path(prior["run_dir"]) / "events.jsonl" if prior else None
            recovered = None
            if item.get("request_id") is not None and events and events.is_file():
                recovered = next((event["notion_steer"] for event in json_events(events)
                                  if event.get("request_id") == item["request_id"] and
                                  event.get("notion_steer") in ("steered", "continued", "followup", "uncertain")), None)
            if recovered or not prior or not process_alive(prior):
                self.store.steer_status(item, recovered or "uncertain")

    async def _flush_steer_notices(self, *, page_cache=None):
        for item in self.store.steers(outstanding=True):
            try:
                if await self.lifecycle.should_skip_steer_notice_async(item, page_cache=page_cache):
                    continue
                if item["run_id"] not in self.jobs:
                    await asyncio.to_thread(self.recover_steer, item)
                await self.steer_notice(item, page_cache=page_cache)
            except sqlite3.ProgrammingError as error:
                if "closed database" in str(error).lower():
                    return
                log.warning("补充指令回执待重试：%s: %s", type(error).__name__, error)
            except Exception as error:
                log.warning("补充指令回执待重试：%s: %s", type(error).__name__, error)

    async def scan_steers(self, *, page_cache=None, background=False):
        since = datetime.fromisoformat(self.store.comments_since)
        async def scan_one(run, task):
            try:
                await self.scan_live_comments(run, task, since, page_cache=page_cache)
            except Exception as error:
                log.warning("补充指令扫描待重试：%s: %s", type(error).__name__, error)
        await asyncio.gather(*(scan_one(run, task) for run, task in list(self.jobs.values())))
        if background:
            if self.steer_notice_task is None or self.steer_notice_task.done():
                if self.store.steers(outstanding=True):
                    self.steer_notice_task = asyncio.create_task(self._flush_steer_notices(page_cache=page_cache))
        else:
            await self._flush_steer_notices(page_cache=page_cache)

    async def scan_live_comments(self, run, task, since, *, page_cache=None):
        if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_page_unknown(run["page_id"], page_cache=page_cache):
            return
        page_id, agent = run["page_id"], run["agent"]
        with timing_scope(page_id=page_id, run_id=run["id"], agent=agent, phase="live_steer"):
            page = None
            if page_cache is not None:
                status = page_cache.get(page_id.replace("-", "").lower())
                if status is not None and status.state == CARD_OPEN and status.page is not None:
                    page = status.page
            if page is None:
                page = await asyncio.to_thread(self.notion.page, page_id)
            if page.get("archived") or page.get("in_trash"):
                return
            if self.lifecycle.observe_page(page):
                return
            if not await asyncio.to_thread(self.route_matches, page, copy.deepcopy(run)):
                return
            if updates_issue_status(run) and (value(page, "最近运行 ID") != run["id"] or
                                              value(page, "状态") not in ("执行中", run.get("target_status"))):
                return
            known = {(item["comment"]["id"], item["agent"]): item for item in self.store.steers(page_id)}
            sent = self.store.sent_comment_ids(page_id)
            trigger_ids = {t["id"] for t in recorded_triggers(run)}
            comments = await asyncio.to_thread(self.notion.list_comments, page_id)
            discovered_at = datetime.now(timezone.utc)
            for comment in comments:
                if (comment["id"] in sent or comment["id"] in trigger_ids or
                        self.store.triggered(page_id, comment["id"], agent)):
                    continue
                if not comment_during_run(comment, run, since):
                    continue
                text = text_of(comment.get("rich_text", []))
                instruction = re.sub(rf"(?<![A-Za-z0-9_@])@({AGENT_ALIAS_PATTERN})(?![A-Za-z0-9_-])", "", text, flags=re.I)
                if not instruction.strip() or agent not in mentioned_agents(text):
                    continue
                key = (comment["id"], agent)
                item = known.get(key)
                if item is None:
                    est_ms = estimate_wall_clock_ms(comment.get("created_time"), discovered_at)
                    if est_ms is not None:
                        emit_timing(
                            "comment_discovered",
                            clock="wall_clock_estimate",
                            estimated=True,
                            estimate_note="notion_created_time_vs_local_utc",
                            page_id=page_id,
                            run_id=run["id"],
                            agent=agent,
                            trigger_kind="live_steer",
                            comment_to_discovery_ms=est_ms,
                        )
                    item = {"page_id": page_id, "agent": agent, "run_id": run["id"], "comment": comment,
                            "status": "pending"}
                    self.store.put_steer(item)
                    known[key] = item
            for item in known.values():
                if item["status"] != "pending" or item["run_id"] != run["id"]:
                    continue
                turn = self.turns.get(run["id"])
                if task.done() or not run.get("live_steer"):
                    self.store.steer_status(item, "followup")
                elif turn and run["phase"] == "running":
                    status = turn.offer(text_of(item["comment"].get("rich_text", [])),
                                        lambda request: self.store.steer_status(item, "sending", request),
                                        lambda result, item=item: self.store.steer_status(item, result))
                    if status == "followup":
                        self.store.steer_status(item, status)

    async def steer_notice(self, item, *, page_cache=None):
        if await self.lifecycle.should_skip_steer_notice_async(item, page_cache=page_cache):
            return
        locked_unavailable = False
        if item["status"] == "followup":
            history = self.store.history(item["page_id"])
            if not steer_resume_source(history, item["run_id"], item["agent"]):
                prior = next((run for run in history if run["id"] == item["run_id"]), None)
                if prior and not prior.get("ended_at"):
                    return
                if prior:
                    sid = prior.get("locked_session_id") or prior.get("session_id") or prior.get("resume_session_id")
                    locked_unavailable = bool(
                        prior.get("session_locked")
                        or (prior.get("failure") or {}).get("session_locked")
                        or is_session_locked(history, item["agent"], sid)
                    )
                self.store.steer_status(item, "unavailable")
        messages = {"steered": "补充已送入当前轮。", "followup": "当前轮未接收补充，将沿原会话续聊。",
                    "claimed": "当前轮未接收补充，已交给原会话的续聊任务。",
                    "continued": "补充已由原会话的后续输入处理；调度器不会再投递。",
                    "unavailable": (
                        "当前轮未接收补充，原会话已永久锁定，无法继续；请另建任务卡重新发起。"
                        if locked_unavailable else
                        "当前轮未接收补充，也没有可确认的原会话可续聊；这条补充不会自动重试。请核对后另发新指令。"
                    ),
                    "uncertain": "无法确认补充是否已送达；为避免重复执行，不会自动重投，请核对该轮结果。"}
        if item["status"] not in messages:
            return
        operation = item.setdefault("notice", {})
        if operation.get("comment_id"):
            return
        message = operation.get("message") or item["agent"] + "：" + messages[item["status"]]
        post = getattr(self.notion, "post_comment_async", None)
        params = (item["page_id"], message, operation, lambda: self.store.steer_notice(item, operation),
                  item["comment"].get("discussion_id"))
        start = monotonic()
        notice_outcome = "error"
        with timing_scope(page_id=item["page_id"], run_id=item["run_id"], agent=item.get("agent"), phase="notice"):
            try:
                if post:
                    await post(*params, display_name="调度程序")
                else:
                    await asyncio.to_thread(self.notion.post_comment, *params, display_name="调度程序")
                notice_outcome = "sent"
            finally:
                emit_timing(
                    "delivery_notice",
                    page_id=item["page_id"],
                    run_id=item["run_id"],
                    notice_kind="steer",
                    duration_ms=elapsed_ms(start),
                    outcome=notice_outcome,
                )

    async def scan_comments(
        self,
        rows,
        *,
        background,
        page_cache=None,
        claimed_pages=None,
        comments_by_page=None,
        on_unclaimed_todo=None,
        projects_fresh=False,
        scan_id=None,
    ):
        """Scan comments on the current queue snapshot. Return true to stop this scan."""
        since = datetime.fromisoformat(self.store.comments_since)
        current_time = datetime.now(timezone.utc)
        active_job_pages = {run["page_id"] for run, _ in self.jobs.values()}
        pages = []
        for page in rows:
            if page.get("archived") or page.get("in_trash"):
                continue
            if is_closed_status(page):
                self.record_closed_card(page, current_time)
                continue
            self.sync_reopened_card(page, current_time)
            page_id = page["id"]
            if background and (
                page_id in self._claiming_pages
                or page_id in self._reading_comment_pages
                or page_id in active_job_pages
            ):
                continue
            # Cards with an active uncompleted local run (delivering/hold/stopping) cannot accept new triggers.
            if any(r["phase"] != "complete" for r in self.store.history(page_id)):
                continue
            pages.append(page)

        async def read_comments(page):
            pid = page["id"]
            if background:
                self._reading_comment_pages.add(pid)
            try:
                with timing_scope(scan_id=scan_id, page_id=pid, phase="scan_comments"):
                    eff_page = await asyncio.to_thread(self.effective_page, page, page_cache=page_cache)
                    if self.foreign_child_project(eff_page):
                        return None
                    if background and await self.project_busy(eff_page):
                        if value(eff_page, "状态") == "待办" and not self.candidate(eff_page):
                            self._record_workspace_wait(eff_page["id"], scan_id=scan_id)
                        return None
                    comments = await asyncio.to_thread(self.notion.list_comments, eff_page["id"])
                    return eff_page, comments
            finally:
                if background:
                    self._reading_comment_pages.discard(pid)

        if background:
            # Process cards as their comment reads complete (FIRST_COMPLETED) and dispatch claims
            # concurrently so a slow card never blocks other runnable cards.
            pending_reads: dict[asyncio.Task, tuple[int, dict]] = {}
            dispatch_tasks: set[asyncio.Task] = set()
            reserved_here: set[str] = set()
            next_to_start = 0
            uncertain_stop = False

            def refill():
                nonlocal next_to_start
                while not uncertain_stop and next_to_start < len(pages) and len(pending_reads) < COMMENT_READ_BATCH_SIZE:
                    idx = next_to_start
                    p = pages[idx]
                    next_to_start += 1
                    task = asyncio.create_task(read_comments(p))
                    pending_reads[task] = (idx, p)

            async def handle_card(page, comments, *, reserved_plan=None):
                nonlocal uncertain_stop
                page_id = page["id"]
                if page_id in self._claiming_pages:
                    if reserved_plan is not None:
                        self._workspace_reservations.pop(page_id, None)
                    return
                self._claiming_pages.add(page_id)
                try:
                    wait_start = monotonic()
                    async with self._claim_sem:
                        waited_ms = elapsed_ms(wait_start)
                        if waited_ms >= 1.0:
                            emit_timing(
                                "queue_wait",
                                scan_id=scan_id,
                                page_id=page_id,
                                reason="claim_concurrency",
                                duration_ms=waited_ms,
                            )
                        if uncertain_stop:
                            return
                        if await self.project_busy(page, reserved_plan, ignore_page_reservation=reserved_plan is not None):
                            if value(page, "状态") == "待办" and not self.candidate(page):
                                self._record_workspace_wait(page_id, scan_id=scan_id)
                            return
                        claimed = len(self.store.history(page_id))
                        try:
                            if await self.scan_page_comments(
                                page, comments, since, background=True,
                                projects_fresh=projects_fresh, scan_id=scan_id,
                            ):
                                if claimed_pages is not None:
                                    claimed_pages.add(page_id)
                                return
                        except Exception as error:
                            if comments_by_page is not None:
                                comments_by_page.pop(page_id, None)
                            log.error("任务 %s 评论处理失败，只影响该任务：%s: %s", page_id, type(error).__name__, error)
                            if len(self.store.history(page_id)) != claimed:
                                if claimed_pages is not None:
                                    claimed_pages.add(page_id)
                                uncertain_stop = True
                                return
                            if isinstance(error, NotionError) and not getattr(error, "_recorded_card_claim_retry", False):
                                await self.record_card_claim_retry_async(
                                    page, error, detail="读取评论", source="comment_list", known_pending=False
                                )
                            return
                        if (on_unclaimed_todo is not None and not uncertain_stop
                                and value(page, "状态") == "待办"
                                and not page.get("archived") and not page.get("in_trash")):
                            await on_unclaimed_todo(page, comments)
                finally:
                    if reserved_plan is not None:
                        self._workspace_reservations.pop(page_id, None)
                    self._claiming_pages.discard(page_id)

            def page_may_claim(eff_page, comments):
                pid = eff_page["id"]
                if value(eff_page, "状态") == "待办" and not self.candidate(eff_page):
                    return True
                for comment in comments:
                    if mentioned_agents(text_of(comment.get("rich_text", []))):
                        return True
                if any(item["status"] == "followup" for item in self.store.steers(pid)):
                    return True
                for prior in self.store.history(pid):
                    if prior.get("actions") and not prior.get("resolution") and not prior.get("actions_suppressed"):
                        return True
                return False

            refill()
            try:
                while pending_reads:
                    done, _ = await asyncio.wait(pending_reads, return_when=asyncio.FIRST_COMPLETED)
                    ordered_done = sorted(done, key=lambda t: pending_reads[t][0])
                    for task in ordered_done:
                        _, orig_page = pending_reads.pop(task)
                        try:
                            result = task.result()
                        except asyncio.CancelledError:
                            raise
                        except Exception as error:
                            log.error("任务 %s 评论处理失败，只影响该任务：%s: %s", orig_page["id"], type(error).__name__, error)
                            if isinstance(error, NotionError) and not getattr(error, "_recorded_card_claim_retry", False):
                                await self.record_card_claim_retry_async(
                                    orig_page, error, detail="读取评论", source="comment_list", known_pending=False
                                )
                            continue
                        if result is None:
                            continue
                        eff_page, comments = result
                        if comments_by_page is not None:
                            comments_by_page[eff_page["id"]] = comments
                        reserved_plan = None
                        key = project_key(eff_page)
                        if ((project := self.config.projects.get(key))
                                and eff_page["id"] not in self._claiming_pages
                                and page_may_claim(eff_page, comments)):
                            try:
                                candidate_plan = self.plan_workspace(eff_page, project)
                            except ValueError:
                                candidate_plan = None
                            if candidate_plan is not None:
                                async with self._workspace_lock:
                                    if await self.project_busy(eff_page, candidate_plan):
                                        if value(eff_page, "状态") == "待办" and not self.candidate(eff_page):
                                            self._record_workspace_wait(eff_page["id"], scan_id=scan_id)
                                        continue
                                    self._workspace_reservations[eff_page["id"]] = dict(candidate_plan, page_id=eff_page["id"])
                                    reserved_here.add(eff_page["id"])
                                    reserved_plan = candidate_plan
                        dtask = asyncio.create_task(handle_card(eff_page, comments, reserved_plan=reserved_plan))
                        dispatch_tasks.add(dtask)
                        dtask.add_done_callback(dispatch_tasks.discard)
                    refill()
                if dispatch_tasks:
                    await asyncio.gather(*list(dispatch_tasks))
            finally:
                for task in list(pending_reads):
                    if not task.done():
                        task.cancel()
                if pending_reads:
                    await asyncio.gather(*pending_reads, return_exceptions=True)
                for task in list(dispatch_tasks):
                    if not task.done():
                        task.cancel()
                if dispatch_tasks:
                    await asyncio.gather(*list(dispatch_tasks), return_exceptions=True)
                for pid in reserved_here:
                    self._workspace_reservations.pop(pid, None)
            return uncertain_stop

        inflight = {}
        next_to_start = 0

        def refill():
            nonlocal next_to_start
            while next_to_start < len(pages) and len(inflight) < COMMENT_READ_BATCH_SIZE:
                inflight[next_to_start] = asyncio.create_task(read_comments(pages[next_to_start]))
                next_to_start += 1

        refill()
        try:
            for index, page in enumerate(pages):
                refill()
                task = inflight.pop(index)
                try:
                    result = await task
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    result = error
                refill()
                if result is None:
                    continue
                claimed = len(self.store.history(page["id"]))
                try:
                    if isinstance(result, BaseException):
                        raise result
                    page, comments = result
                    if comments_by_page is not None:
                        comments_by_page[page["id"]] = comments
                    if await self.scan_page_comments(
                        page, comments, since, background=False,
                        projects_fresh=projects_fresh, scan_id=scan_id,
                    ):
                        if claimed_pages is not None:
                            claimed_pages.add(page["id"])
                        return True
                except Exception as error:
                    if comments_by_page is not None:
                        comments_by_page.pop(page["id"], None)
                    log.error("任务 %s 评论处理失败，只影响该任务：%s: %s", page["id"], type(error).__name__, error)
                    if len(self.store.history(page["id"])) != claimed:
                        if claimed_pages is not None:
                            claimed_pages.add(page["id"])
                        return True
                    if isinstance(error, NotionError) and not getattr(error, "_recorded_card_claim_retry", False):
                        await self.record_card_claim_retry_async(
                            page, error, detail="读取评论", source="comment_list", known_pending=False
                        )
        finally:
            for task in inflight.values():
                if not task.done():
                    task.cancel()
            if inflight:
                await asyncio.gather(*inflight.values(), return_exceptions=True)
        return False

    async def scan_page_comments(self, page, comments, since, background, *, projects_fresh=False, scan_id=None):
        if is_closed_status(page):
            self.record_closed_card(page)
            return False
        reopen_cutoff = self.page_reopen_cutoff(page["id"])
        effective_since = max(since, reopen_cutoff) if reopen_cutoff else since
        comments = list(comments)
        sent_ids = self.store.sent_comment_ids(page["id"])
        # A just-finished turn can still have unclassified supplements. Resolve
        # them under the same card claim guard in both polling and follow-up scans.
        if background:
            for item in self.store.steers(page["id"]):
                if item["status"] in ("pending", "sending") and item["run_id"] not in self.jobs:
                    await asyncio.to_thread(self.recover_steer, item)
        steers = {(item["comment"]["id"], item["agent"]): item for item in self.store.steers(page["id"])}
        visible_ids = {comment["id"] for comment in comments}
        saved_followups = {item["comment"]["id"]: item["comment"] for item in steers.values()
                           if item["status"] == "followup" and item["comment"]["id"] not in visible_ids}
        comments.extend(saved_followups.values())
        comments.sort(key=lambda comment: datetime.fromisoformat(comment["created_time"].replace("Z", "+00:00")))
        excluded = {key[0] for key, item in steers.items() if item["status"] in ("steered", "continued", "sending", "uncertain")}
        history = self.store.history(page["id"])
        discovered_at = datetime.now(timezone.utc)
        visible = []
        pending = []
        for comment in comments:
            if comment["id"] not in excluded:
                visible.append(comment)
            # Personal API tokens can attribute our replies to a person.
            # Receipts distinguish them from that same person's real requests.
            if comment["id"] in sent_ids:
                continue
            created = datetime.fromisoformat(comment["created_time"].replace("Z", "+00:00"))
            if reopen_cutoff is not None and created < reopen_cutoff:
                continue
            agents = mentioned_agents(text_of(comment.get("rich_text", [])))
            if not agents:
                continue
            if comment["id"] not in visible_ids:
                agents = [agent for agent in agents if (comment["id"], agent) in steers]
            visible_count = len(visible)
            for agent in agents:
                if self.store.triggered(page["id"], comment["id"], agent):
                    continue
                item = steers.get((comment["id"], agent))
                if item and item["status"] != "followup":
                    continue
                previous = None if item else next((run for run in reversed(history) if run["agent"] == agent
                                                  and run.get("ended_at") and comment_during_run(comment, run, effective_since)), None)
                if not item and not previous and created < effective_since:
                    continue
                if (reason := self.candidate(page, agent)) in (WAITING, CLOSED):
                    continue
                pending.append({
                    "comment": comment,
                    "agent": agent,
                    "item": item,
                    "previous": previous,
                    "reason": reason,
                    "visible_count": visible_count,
                })

        def resolve_source(entry):
            entry_agent = entry["agent"]
            steer_run_id = (entry["item"]["run_id"] if entry["item"]
                            else (entry["previous"]["id"] if entry["previous"] else None))
            if steer_run_id is not None:
                source = steer_resume_source(history, steer_run_id, entry_agent)
                return ("unavailable", None) if source is None else ("session", source["id"])
            normal = latest_agent_session_run(history, entry_agent)
            return ("session", normal["id"] if normal else None)

        index = 0
        while index < len(pending):
            entry = pending[index]
            comment, agent, item, previous, reason = (
                entry["comment"], entry["agent"], entry["item"], entry["previous"], entry["reason"]
            )
            if previous:
                item = {"page_id": page["id"], "agent": agent, "run_id": previous["id"],
                        "comment": comment, "status": "followup"}
                self.store.put_steer(item)
                entry["item"] = item
            if item and not steer_resume_source(history, item["run_id"], agent):
                await self.steer_notice(item)
                index += 1
                continue
            if reason:
                await self.comment_problem_async(page, comment, agent, reason)
                if self.store.is_card_closed(page["id"]):
                    return False
                index += 1
                continue
            batch = [entry]
            primary_source = resolve_source(entry)
            while index + len(batch) < len(pending):
                nxt = pending[index + len(batch)]
                if nxt["agent"] != agent or nxt["reason"] or resolve_source(nxt) != primary_source:
                    break
                batch.append(nxt)
            for extra in batch[1:]:
                if extra["previous"]:
                    extra_item = {"page_id": page["id"], "agent": agent, "run_id": extra["previous"]["id"],
                                  "comment": extra["comment"], "status": "followup"}
                    self.store.put_steer(extra_item)
                    extra["item"] = extra_item
            batch_comments = [e["item"]["comment"] if e["item"] else e["comment"] for e in batch]
            est_ms = estimate_wall_clock_ms(batch_comments[0].get("created_time"), discovered_at)
            if est_ms is not None:
                emit_timing(
                    "comment_discovered",
                    clock="wall_clock_estimate",
                    estimated=True,
                    estimate_note="notion_created_time_vs_local_utc",
                    scan_id=scan_id,
                    page_id=page["id"],
                    agent=agent,
                    trigger_kind="comment",
                    batch_size=len(batch_comments),
                    comment_to_discovery_ms=est_ms,
                )
            batch_ids = {c["id"] for c in batch_comments}
            context_comments = [c for i, c in enumerate(visible) if c["id"] not in batch_ids
                                and (i < batch[-1]["visible_count"]
                                     or not mentioned_agents(text_of(c.get("rich_text", []))))]
            steer_source = next((e["item"]["run_id"] for e in batch if e["item"]), None)
            try:
                await self.accept(
                    page, batch_comments[0], agent, context_comments,
                    supplements=batch_comments[1:], background=background,
                    steer_source=steer_source, projects_fresh=projects_fresh, scan_id=scan_id,
                )
            except ValueError as error:
                await self.comment_problem_async(page, batch_comments[0], agent, str(error))
            except NotionError as error:
                if len(self.store.history(page["id"])) == len(history):
                    await self.record_card_claim_retry_async(
                        page, error, detail="评论接单", source="comment_claim",
                        known_pending=True, trigger_created_at=batch_comments[0].get("created_time"),
                    )
                raise
            if self.store.triggered(page["id"], batch_comments[0]["id"], agent):
                for e in batch:
                    e_item = e["item"]
                    if e_item and not e_item.get("notice", {}).get("comment_id"):
                        e_item["status"] = "claimed"
                        await self.steer_notice(e_item)
                return True
            if self.store.is_card_closed(page["id"]):
                return False
            index += len(batch)
        if not any(not entry["reason"] for entry in pending):
            existing_retry = self.store.get_network_retry("card", page["id"])
            if existing_retry and existing_retry["data"].get("source") in ("comment_list", "comment_claim"):
                self.store.clear_network_retry("card", page["id"])
        return await self.scan_actions(
            page, background, reopen_cutoff=reopen_cutoff,
            projects_fresh=projects_fresh, scan_id=scan_id,
        )

    async def scan_actions(self, page, background, *, reopen_cutoff=None, projects_fresh=False, scan_id=None):
        if is_closed_status(page):
            return False
        history = self.store.history(page["id"])
        if any(r["phase"] != "complete" for r in history):
            return False
        for source in history:
            if source.get("resolution") or source.get("actions_suppressed"):
                continue
            if reopen_cutoff is not None:
                source_time = parse_iso(source.get("ended_at")) or parse_iso(source.get("started_at"))
                if source_time is not None and source_time < reopen_cutoff:
                    continue
            if source.get("harness") and (source is not history[-1] or value(page, "状态") != "执行中"
                                          or value(page, "最近运行 ID") != source["id"]):
                continue
            for action in source.get("actions", []):
                kind, agent = action["kind"], action["agent"]
                key = f'auto:{source["id"]}:{kind}'
                if self.store.triggered(page["id"], key, agent):
                    continue
                if "stopped" not in action:
                    trigger = {"id": key, "discussion_id": source.get("discussion_id")}
                    automatic = {"kind": kind, "sender": source["agent"], "source": source["id"]}
                    if kind == "续跑":
                        automatic["origin"] = action["origin"]
                    task = "发起方本轮回复：" + readable_answer(source["answer"])[-48000:]
                    if source.get("automatic") and not source.get("harness"):
                        task = "上一轮交办：" + source["automatic"]["task"] + "\n" + task
                    automatic["task"] = action["task"]
                    trigger["rich_text"] = [{"plain_text": task}]
                    try:
                        await self.accept(
                            page, trigger, agent, background=background,
                            automatic=automatic, source=source,
                            projects_fresh=projects_fresh, scan_id=scan_id,
                        )
                    except ValueError as error:
                        if self.store.triggered(page["id"], key, agent):
                            raise
                        action["stopped"] = str(error)
                        self.store.put(source)
                    else:
                        if self.store.is_card_closed(page["id"]):
                            return False
                        return self.store.triggered(page["id"], key, agent)
                if source.get("harness"):
                    current = await asyncio.to_thread(self.notion.page, page["id"])
                    if (value(current, "最近运行 ID") == source["id"] and value(current, "状态") == "执行中"
                            and not current.get("archived") and not current.get("in_trash")):
                        await asyncio.to_thread(sync_run_workflow_history, self.notion, self.store, source)
                        stage = stopped_flow_stage(source)
                        await asyncio.to_thread(
                            self.notion.update, page["id"], status="需处理",
                            **({"flow_stage": stage} if stage is not None else {}),
                            summary="流程暂停：" + action["stopped"][:150],
                        )
                    return False
                notice = "stop-" + kind
                if not source.get("comment_operations", {}).get(notice, {}).get("comment_id"):
                    await asyncio.to_thread(
                        self.conversation_message,
                        source, notice,
                        f'自动{kind}停止：{action["stopped"]}。可手动 @ Agent 继续。',
                        source.get("discussion_id"),
                    )
        return False

    def comment_problem(self, page, comment, agent, reason, *, checked_page=False):
        if not checked_page:
            latest = self.notion.page(page["id"])
            if latest.get("archived") or latest.get("in_trash"):
                return
            if is_closed_status(latest):
                self.record_closed_card(latest)
                return
        key = "comment-problem:" + page["id"] + ":" + comment["id"] + ":" + agent + ":" + reason
        operation = self.store.metadata(key) or {}
        notice = (
            f"{agent} 暂未接单：{reason}。"
            if "永久锁定" in reason
            else f"{agent} 暂未接单：{reason}。修正后会自动重试。"
        )
        self.notion.post_comment(page["id"], notice, operation,
                                 lambda: self.store.save_metadata(key, operation), comment.get("discussion_id"),
                                 display_name="调度程序")

    async def comment_problem_async(self, page, comment, agent, reason, *, checked_page=False):
        if not checked_page:
            latest = await asyncio.to_thread(self.notion.page, page["id"])
            if latest.get("archived") or latest.get("in_trash"):
                return
            if is_closed_status(latest):
                self.record_closed_card(latest)
                return
        key = "comment-problem:" + page["id"] + ":" + comment["id"] + ":" + agent + ":" + reason
        operation = self.store.metadata(key) or {}
        notice = (
            f"{agent} 暂未接单：{reason}。"
            if "永久锁定" in reason
            else f"{agent} 暂未接单：{reason}。修正后会自动重试。"
        )
        post = getattr(self.notion, "post_comment_async", None)
        params = (page["id"], notice, operation, lambda: self.store.save_metadata(key, operation),
                  comment.get("discussion_id"))
        if post:
            await post(*params, display_name="调度程序")
        else:
            await asyncio.to_thread(self.notion.post_comment, *params, display_name="调度程序")

    async def serve(self):
        log.info("服务启动：机器 %s，每 %s 秒扫描一次", self.config.machine_id, self.config.poll_seconds)
        failures = 0
        self._stopping = False
        progress_job = asyncio.create_task(self.publish_progress())
        try:
            while True:
                scan_started = monotonic()
                try:
                    refreshed = await asyncio.to_thread(load, self.config.path)
                    if refreshed.state_dir != self.config.state_dir or refreshed.machine_id != self.config.machine_id or refreshed.data_source_id != self.config.data_source_id:
                        raise ValueError("修改机器名、state_dir 或任务库后请重启服务")
                    self.config = refreshed
                    await self.scan(background=True)
                    log.info("扫描完成：本机项目 %s", ", ".join(p.get("name", k) for k, p in self.config.projects.items()) or "无")
                    failures = 0
                    elapsed = monotonic() - scan_started
                    delay = round(next_poll_delay(self.config.poll_seconds, elapsed), 2)
                except Exception as error:
                    if isinstance(error, NotionError) and not getattr(error, "_recorded_global_scan_failure", False):
                        self.record_global_scan_failure("扫描看板", error)
                    failures += 1
                    delay = scan_retry_delay(self.config.poll_seconds, failures, error)
                    log.error("扫描失败，%s 秒后重试：%s: %s", delay, type(error).__name__, error)
                await asyncio.sleep(delay)
        finally:
            self._stopping = True
            self._followup_requests.clear()
            jobs = [progress_job, *(job for _, job in self.jobs.values()), *self._background_tasks()]
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            self._followup_tasks.clear()
            self._followup_requests.clear()
