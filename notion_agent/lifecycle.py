from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
import signal
from datetime import datetime, timezone
from pathlib import Path

from .executors import find_executor
from .notion import NotionError, value
from .progress import parse_iso
from .runners import parse_events, process_alive, process_stamp
from .timing import timing_scope

log = logging.getLogger(__name__)

CLOSED_STATUSES = frozenset({"完成", "放弃"})
CLOSED = "任务已关闭（完成或放弃）"
STOP_GRACE_SECONDS = 10
RECONCILE_CONCURRENCY = 6
CARD_OPEN = "open"
CARD_CLOSED = "closed"
CARD_UNKNOWN = "unknown"


@dataclass(frozen=True)
class PageStatus:
    state: str
    page: dict | None = None
    error: str | None = None
    notion_error: bool = False


def closed_status(page) -> str | None:
    status = value(page, "状态")
    return status if status in CLOSED_STATUSES else None


def is_closed_status(page) -> bool:
    return closed_status(page) is not None


def same_page_id(first: str | None, second: str | None) -> bool:
    if not first or not second:
        return False
    return first.replace("-", "").lower() == second.replace("-", "").lower()


def compute_reopen_cutoff(state, page, current_time):
    closed_seen = parse_iso(state.get("closed_seen_at")) or current_time
    reopen_edited = parse_iso(page.get("last_edited_time"))
    if reopen_edited is not None:
        if reopen_edited >= closed_seen:
            return reopen_edited
        if (reopen_edited.second == 0 and reopen_edited.microsecond == 0
                and reopen_edited >= closed_seen.replace(second=0, microsecond=0)):
            return reopen_edited
    return closed_seen


def signal_process_group(run, sig) -> bool:
    """Send a signal only when PID identity is verified by its recorded process_stamp."""
    pid = run.get("pid")
    stamp = run.get("process_stamp")
    if not pid or not stamp:
        return False
    current = process_stamp(pid)
    if not current or current != stamp:
        return False
    pid_int = int(pid)
    try:
        os.killpg(pid_int, sig)
        return True
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid_int, sig)
            return True
        except ProcessLookupError:
            return True
        except PermissionError:
            return False


def _never_launched(run) -> bool:
    return (
        not any(
            run.get(key)
            for key in (
                "session_id",
                "resume_session_id",
                "pid",
                "process_stamp",
                "command",
                "answer",
                "protocol_success",
                "protocol_error",
            )
        )
        and run.get("exit_code") is None
    )


def _preserve_local_events(run):
    run_dir = run.get("run_dir")
    if not run_dir:
        return
    path = Path(run_dir)
    event_file = path / "events.jsonl"
    if event_file.is_file() and (not run.get("session_id") or not run.get("answer")):
        parsed = parse_events(event_file, run.get("agent"))
        if parsed.get("session_id") and not run.get("session_id"):
            run["session_id"] = parsed["session_id"]
        if parsed.get("session_file") and not run.get("session_file"):
            run["session_file"] = parsed["session_file"]
        if parsed.get("answer") and not run.get("answer"):
            run["answer"] = parsed["answer"]
        if parsed.get("protocol_error") and not run.get("protocol_error"):
            run["protocol_error"] = parsed["protocol_error"]
        if "protocol_success" not in run:
            run["protocol_success"] = parsed.get("protocol_success", False)
        if parsed.get("permission_denied"):
            run["permission_denied"] = True
    if not run.get("answer"):
        executor = find_executor(run.get("agent"))
        if executor is not None:
            executor.finalize_answer(run, path)


class Lifecycle:
    """Unified terminal-state manager for closed (完成/放弃) and reopened cards."""

    def __init__(
        self,
        notion,
        store,
        jobs,
        *,
        in_flight_claims=(),
        clock=None,
        is_process_alive=None,
        signal_process=None,
        stop_grace_seconds=STOP_GRACE_SECONDS,
    ):
        self.notion = notion
        self.store = store
        self.jobs = jobs
        self._in_flight_claims = in_flight_claims
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._process_alive = is_process_alive or process_alive
        self._signal_process = signal_process or signal_process_group
        self.stop_grace_seconds = stop_grace_seconds
        self._stop_requests: dict[str, str] = {}

    def is_closed(self, page_id: str) -> bool:
        return self.store.is_card_closed(page_id)

    def is_stop_requested(self, run_id: str) -> bool:
        return run_id in self._stop_requests

    def page_reopen_cutoff(self, page_id: str):
        state = self.store.card_comment_state(page_id)
        if not state or not state.get("comment_cutoff"):
            return None
        return parse_iso(state["comment_cutoff"])

    def record_closed_card(self, page, current_time=None):
        self.handle_closed_page(page, current_time=current_time)

    def sync_reopened_card(self, page, current_time=None):
        state = self.store.card_comment_state(page["id"])
        if not state or not state["is_closed"]:
            return
        cutoff = compute_reopen_cutoff(state, page, current_time or self._clock())
        self.store.mark_card_reopened(page["id"], cutoff.isoformat())

    def observe_page(self, page, current_time=None) -> bool:
        """Process a fetched page snapshot. Return True if the card is closed."""
        if not page or page.get("archived") or page.get("in_trash"):
            return False
        if is_closed_status(page):
            self.handle_closed_page(page, current_time=current_time)
            return True
        self.sync_reopened_card(page, current_time=current_time)
        return False

    def _classify_page(self, page_id: str, page, *, current_time=None) -> tuple[PageStatus, bool]:
        if not same_page_id(page.get("id"), page_id):
            return PageStatus(CARD_UNKNOWN, error="返回的页面 ID 与目标卡片不一致"), False
        if page.get("archived") or page.get("in_trash"):
            return PageStatus(CARD_OPEN, page=page), False
        if is_closed_status(page):
            cancelled = self.handle_closed_page(page, current_time=current_time)
            return PageStatus(CARD_CLOSED, page=page), cancelled
        self.sync_reopened_card(page, current_time=current_time)
        return PageStatus(CARD_OPEN, page=page), False

    def inspect_page(self, page_id: str, *, page_cache=None, current_time=None) -> PageStatus:
        """Check card status with explicit 3-state semantics: open, closed, or unknown."""
        normalized = page_id.replace("-", "").lower()
        if page_cache is not None and normalized in page_cache:
            return page_cache[normalized]
        try:
            page = self.notion.page(page_id)
        except NotionError as error:
            log.warning("核对卡片 %s 状态失败，按未知状态暂停处理：%s", page_id, error)
            result = PageStatus(CARD_UNKNOWN, error=f"{type(error).__name__}: {error}", notion_error=True)
            if page_cache is not None:
                page_cache[normalized] = result
            return result
        result, _ = self._classify_page(page_id, page, current_time=current_time)
        if page_cache is not None:
            page_cache[normalized] = result
        return result

    def is_page_unknown(self, page_id: str, *, page_cache=None) -> bool:
        if page_cache is None:
            return False
        status = page_cache.get(page_id.replace("-", "").lower())
        return status is not None and status.state == CARD_UNKNOWN

    def check_page_closed(self, page_id: str, *, page_cache=None, current_time=None) -> bool:
        return self.inspect_page(page_id, page_cache=page_cache, current_time=current_time).state == CARD_CLOSED

    def handle_closed_page(self, page, current_time=None) -> bool:
        """Record closure, stop all background activity for this card, and request stopping live work."""
        status = closed_status(page)
        if status is None:
            return False
        page_id = page["id"]
        now_dt = current_time or self._clock()
        seen_at = now_dt.isoformat()
        reason = f"任务已关闭（{status}）"
        self.store.mark_card_closed(page_id, seen_at, page.get("last_edited_time") or "")
        self.store.clear_card_background(page_id, reason)
        cancelled_live = False
        for run in self.store.history(page_id):
            if run["phase"] == "complete":
                changed = False
                if run.get("actions") and not run.get("actions_suppressed"):
                    run["actions_suppressed"] = True
                    changed = True
                operations = run.get("comment_operations") or {}
                for kind in ("claim", "reply-notice"):
                    op = operations.get(kind)
                    if isinstance(op, dict) and not op.get("comment_id") and not op.get("notice_stopped"):
                        op["notice_stopped"] = True
                        op["stopped_at"] = seen_at
                        op["stop_reason"] = reason
                        changed = True
                if changed:
                    self.store.put(run)
                continue
            if self.stop_or_close_run(run, status, latest_run_id=value(page, "最近运行 ID"), now_dt=now_dt):
                cancelled_live = True
        return cancelled_live

    def stop_or_close_run(self, run, status: str, *, latest_run_id, now_dt=None) -> bool:
        """Stop an active/pending run for a closed card. Return True if a live task was newly cancelled."""
        now_dt = now_dt or self._clock()
        run_id = run["id"]
        if run_id in self.jobs:
            live_run, task = self.jobs[run_id]
            try:
                current_task = asyncio.current_task()
            except RuntimeError:
                current_task = None
            already_requested = run_id in self._stop_requests
            self._stop_requests[run_id] = status
            live_run["closed_status"] = status
            live_run.setdefault("stop_requested_at", now_dt.isoformat())
            if task is current_task or task.done():
                if self._process_alive(live_run):
                    self.store.put(live_run)
                    return False
                self._finalize_closed_run(live_run, status, now_dt=now_dt)
                return False
            self.store.put(live_run)
            if not already_requested:
                task.cancel()
                log.info("任务 %s 已关闭（%s），已请求停止运行 %s", live_run["page_id"], status, run_id)
                return True
            return False

        # Run is not owned by an active task in this worker (e.g. recovered after restart).
        if self._process_alive(run):
            self._signal_orphan(run, status, now_dt=now_dt)
            if self._process_alive(run):
                self.store.put(run)
                return False
            self._finalize_closed_run(run, status, now_dt=now_dt)
            return False

        if run["phase"] == "spawning" and not run.get("pid"):
            run.update(
                phase="hold",
                closed_status=status,
                error="任务已关闭，但启动窗口崩溃导致进程身份未知；检查本机进程后手动 resolve",
            )
            self.store.put(run)
            return False

        if run.get("workspace_preparing"):
            run.update(
                phase="hold",
                closed_status=status,
                error="任务已关闭，但创建 Git worktree 时服务中断；检查 Git 进程和任务目录后手动 resolve",
            )
            self.store.put(run)
            return False

        if run["phase"] == "claimed" and latest_run_id != run_id:
            # A concurrent claim PATCH may still land before the job is registered.
            if run_id not in self._in_flight_claims:
                self.store.rollback_claim(run)
                log.info("任务 %s 关闭时未找到接单回执，已撤销本地运行 %s", run["page_id"], run_id)
            return False

        if run["phase"] == "hold" and not run.get("ended_at"):
            run["closed_status"] = status
            self.store.put(run)
            return False

        self._finalize_closed_run(run, status, now_dt=now_dt)
        return False

    def _signal_orphan(self, run, status: str, *, now_dt):
        run["closed_status"] = status
        run["phase"] = "stopping"
        requested_at = parse_iso(run.get("stop_requested_at"))
        if requested_at is None:
            run["stop_requested_at"] = now_dt.isoformat()
            if self._signal_process(run, signal.SIGTERM):
                log.info("任务 %s 已关闭（%s），已向运行 %s 的进程 %s 发送停止信号",
                         run["page_id"], status, run["id"], run.get("pid"))
            else:
                log.error("任务 %s 已关闭（%s），但无法确认运行 %s 的进程 %s 身份，保持锁定",
                          run["page_id"], status, run["id"], run.get("pid"))
            return
        elapsed = (now_dt - requested_at).total_seconds()
        if elapsed >= self.stop_grace_seconds and not run.get("kill_requested_at"):
            run["kill_requested_at"] = now_dt.isoformat()
            if self._signal_process(run, signal.SIGKILL):
                log.warning("任务 %s 已关闭（%s），运行 %s 的进程 %s 超时未退出，已发送强杀信号",
                            run["page_id"], status, run["id"], run.get("pid"))

    def continue_stopping(self, run, *, now_dt=None):
        """Finish stopping an already-cancelled orphan run even if the card was later reopened."""
        now_dt = now_dt or self._clock()
        status = run.get("closed_status") or "放弃"
        if self._process_alive(run):
            self._signal_orphan(run, status, now_dt=now_dt)
            if self._process_alive(run):
                self.store.put(run)
                return
        self._finalize_closed_run(run, status, now_dt=now_dt)

    def finalize_live_stop(self, run, *, prelaunch_step=None):
        """Finalize a live worker job after a close-induced stop request."""
        now_dt = self._clock()
        status = self._stop_requests.get(run["id"]) or run.get("closed_status") or "放弃"
        if self._process_alive(run):
            self._signal_orphan(run, status, now_dt=now_dt)
            if self._process_alive(run):
                self.store.put(run)
                self._stop_requests.pop(run["id"], None)
                return
        if run.get("error") == "服务停止，进程组已停止；请检查保留的工作区":
            run["error"] = f"任务已关闭（{status}），进程组已停止；保留本地结果和工作区"
        self._finalize_closed_run(run, status, now_dt=now_dt, prelaunch_step=prelaunch_step)

    def _finalize_closed_run(self, run, status: str, *, now_dt=None, prelaunch_step=None):
        now_dt = now_dt or self._clock()
        if run.get("phase") in ("running", "stopping", "spawning"):
            _preserve_local_events(run)
        if _never_launched(run):
            run.setdefault("prelaunch_failure", prelaunch_step or "任务关闭前尚未启动 Agent")
        run["phase"] = "complete"
        run.setdefault("ended_at", now_dt.isoformat())
        run["closed_status"] = status
        run["closed_at"] = now_dt.isoformat()
        run["resolution"] = f"任务已关闭（{status}），已停止后台活动；保留本地结果、会话和工作区"
        run.pop("delivery_error", None)
        run.pop("progress_retry", None)
        if run.get("actions"):
            run["actions_suppressed"] = True
        self.store.put(run)
        self.store.clear_card_background(run["page_id"], f"任务已关闭（{status}）")
        self._stop_requests.pop(run["id"], None)
        log.info("运行 %s 因任务关闭（%s）已停止并释放锁，保留本地结果和工作区", run["id"], status)

    def pending_page_ids(self) -> list[str]:
        seen = {}
        for run, _ in self.jobs.values():
            seen[run["page_id"]] = True
        for run in self.store.all(active=True):
            seen[run["page_id"]] = True
        for item in self.store.steers(outstanding=True):
            seen[item["page_id"]] = True
        for item in self.store.pending_stats():
            seen[item["page_id"]] = True
        for run_id in (*self.store.claim_notice_run_ids(), *self.store.reply_notice_run_ids()):
            run = self.jobs[run_id][0] if run_id in self.jobs else self.store.get(run_id)
            if run:
                seen[run["page_id"]] = True
        for item in self.store.network_retries("card"):
            seen[item["target_id"]] = True
        return list(seen)

    async def inspect_page_async(self, page_id: str, *, page_cache=None, current_time=None) -> PageStatus:
        """Async version of inspect_page that keeps Notion HTTP I/O off the event loop."""
        normalized = page_id.replace("-", "").lower()
        if page_cache is not None and normalized in page_cache:
            return page_cache[normalized]
        try:
            with timing_scope(page_id=page_id, phase="reconcile"):
                page = await asyncio.to_thread(self.notion.page, page_id)
        except NotionError as error:
            log.warning("核对卡片 %s 状态失败，按未知状态暂停处理：%s", page_id, error)
            result = PageStatus(CARD_UNKNOWN, error=f"{type(error).__name__}: {error}", notion_error=True)
            if page_cache is not None:
                page_cache[normalized] = result
            return result
        result, _ = self._classify_page(page_id, page, current_time=current_time)
        if page_cache is not None:
            page_cache[normalized] = result
        return result

    async def reconcile_pending_cards(
        self,
        *,
        page_ids=None,
        current_time=None,
        page_cache: dict[str, PageStatus] | None = None,
        on_checked=None,
    ) -> dict[str, PageStatus]:
        """Check Notion status for pending cards concurrently; invoke on_checked as each finishes."""
        now_dt = current_time or self._clock()
        targets = list(self.pending_page_ids() if page_ids is None else page_ids)
        if page_cache is None:
            page_cache = {}
        if not targets:
            return page_cache
        cancelled_any = False
        sem = asyncio.Semaphore(RECONCILE_CONCURRENCY)

        async def check_one(page_id: str):
            nonlocal cancelled_any
            normalized = page_id.replace("-", "").lower()
            if normalized in page_cache:
                status = page_cache[normalized]
                if on_checked is not None:
                    await on_checked(page_id, status)
                return
            async with sem:
                try:
                    with timing_scope(page_id=page_id, phase="reconcile"):
                        page = await asyncio.to_thread(self.notion.page, page_id)
                except NotionError as error:
                    log.warning("恢复前核对卡片 %s 状态失败，按未知状态暂停处理：%s", page_id, error)
                    status = PageStatus(
                        CARD_UNKNOWN, error=f"{type(error).__name__}: {error}", notion_error=True
                    )
                    page_cache[normalized] = status
                    if on_checked is not None:
                        await on_checked(page_id, status)
                    return
            status, cancelled = self._classify_page(page_id, page, current_time=now_dt)
            page_cache[normalized] = status
            if cancelled:
                cancelled_any = True
            if on_checked is not None:
                await on_checked(page_id, status)

        await asyncio.gather(*(check_one(page_id) for page_id in targets))
        if cancelled_any:
            await asyncio.sleep(0)
        return page_cache

    def reconcile_run_before_recover(self, run, *, page_cache=None) -> bool:
        """Return True if Lifecycle handled or paused this active run and recover() should skip it."""
        if run.get("phase") == "stopping":
            self.continue_stopping(run)
            return True
        status = self.inspect_page(run["page_id"], page_cache=page_cache)
        return self._apply_reconcile_status(run, status)

    async def reconcile_run_before_recover_async(self, run, *, page_cache=None) -> bool:
        """Async version of reconcile_run_before_recover keeping HTTP and ps off the event loop."""
        if run.get("phase") == "stopping":
            await asyncio.to_thread(self.continue_stopping, run)
            return True
        status = await self.inspect_page_async(run["page_id"], page_cache=page_cache)
        return self._apply_reconcile_status(run, status)

    def _apply_reconcile_status(self, run, status: PageStatus) -> bool:
        if status.state == CARD_CLOSED:
            return True
        if status.state == CARD_UNKNOWN:
            if run.get("phase") == "delivering" and status.notion_error:
                failed_at = self._clock().isoformat()
                run.update(
                    delivery_error=status.error,
                    delivery_first_failed_at=run.get("delivery_first_failed_at") or failed_at,
                    delivery_failed_at=failed_at,
                    delivery_attempts=run.get("delivery_attempts", 0) + 1,
                    delivery_retry_stage="结果待回写",
                )
                self.store.put(run)
            return True
        return False

    async def should_skip_steer_notice_async(self, item, *, page_cache=None) -> bool:
        if item.get("notice", {}).get("suppressed"):
            return True
        return (await self.inspect_page_async(item["page_id"], page_cache=page_cache)).state != CARD_OPEN

    async def should_skip_stats_async(self, item, *, page_cache=None) -> bool:
        return (await self.inspect_page_async(item["page_id"], page_cache=page_cache)).state != CARD_OPEN

    def should_skip_progress(self, run) -> bool:
        return self.is_stop_requested(run["id"]) or self.is_closed(run["page_id"])

    def should_skip_notice(self, run, page=None) -> bool:
        if run.get("phase") == "stopping" or self.is_stop_requested(run["id"]):
            return True
        if page is not None:
            return self.observe_page(page)
        return self.is_closed(run["page_id"])

    def should_skip_claim_notice(self, run, page=None) -> bool:
        return self.should_skip_notice(run, page=page)

    def is_notice_paused(self, run_id: str, *, page_cache=None) -> bool:
        run = self.jobs[run_id][0] if run_id in self.jobs else self.store.get(run_id)
        if not run:
            return False
        if self.should_skip_notice(run):
            return False
        return self.is_page_unknown(run["page_id"], page_cache=page_cache)

    def is_claim_notice_paused(self, run_id: str, *, page_cache=None) -> bool:
        return self.is_notice_paused(run_id, page_cache=page_cache)

    def should_skip_steer_notice(self, item, *, page_cache=None) -> bool:
        if item.get("notice", {}).get("suppressed"):
            return True
        return self.inspect_page(item["page_id"], page_cache=page_cache).state != CARD_OPEN

    def should_skip_stats(self, item, *, page_cache=None) -> bool:
        return self.inspect_page(item["page_id"], page_cache=page_cache).state != CARD_OPEN
