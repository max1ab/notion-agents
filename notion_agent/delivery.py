from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

from .harness_display import delivery_flow_stage, sync_run_workflow_history
from .lifecycle import CLOSED_STATUSES, is_closed_status
from .notion import (
    CommentWriteUncertain,
    NotionError,
    TimelineReconcilePending,
    TimelineWriteUncertain,
    text_of,
    value,
)
from .progress import (
    elapsed_seconds,
    format_delivery_retry_summary,
    format_final_summary,
    parse_iso,
)
from .store import recorded_triggers, updates_issue_status
from .timing import (
    RequestAccumulator,
    elapsed_ms,
    emit_timing,
    estimate_wall_clock_ms,
    monotonic,
    timing_scope,
)

log = logging.getLogger(__name__)

NOTICE_MAX_UNCERTAIN_CHECKS = 3
NOTICE_RETRY_DELAY_SECONDS = 60
NOTICE_LABELS = {
    "claim": "开工通知",
    "reply-notice": "完成通知",
}


def notice_alerts(run):
    """Return exhausted uncertain-receipt alert records for operator visibility."""
    alerts = []
    operations = run.get("comment_operations") or {}
    for kind in ("claim", "reply-notice"):
        op = operations.get(kind)
        if isinstance(op, dict) and op.get("uncertain_exhausted"):
            alerts.append({
                "kind": kind,
                "label": NOTICE_LABELS[kind],
                "checks": op.get("uncertain_reconcile_checks", 0),
                "max_checks": NOTICE_MAX_UNCERTAIN_CHECKS,
                "stopped_at": op.get("stopped_at"),
                "stop_reason": op.get("stop_reason"),
                "last_error": op.get("last_error"),
            })
    return alerts


class Delivery:
    """Own result body delivery, status transitions, and independent comment notifications."""

    def __init__(
        self,
        worker,
        *,
        now_fn,
        format_timeline_time_fn,
        is_process_alive_fn,
    ):
        self._worker = worker
        self._now = now_fn
        self._format_timeline_time = format_timeline_time_fn
        self._is_process_alive = is_process_alive_fn
        self.claim_notice_task = None
        self.reply_notice_task = None

    @property
    def config(self):
        return self._worker.config

    @property
    def notion(self):
        return self._worker.notion

    @property
    def store(self):
        return self._worker.store

    @property
    def jobs(self):
        return self._worker.jobs

    @property
    def lifecycle(self):
        return self._worker.lifecycle

    def _now_dt(self):
        return parse_iso(self._now()) or datetime.now(timezone.utc)

    def _route_matches(self, page, run):
        return self._worker.route_matches(page, run)

    def _execution_stats(self, run):
        return self._worker.execution_stats(run)

    def _timing_stats(self, run):
        return self._worker.timing_stats(run)

    def _flush_stats(self, run=None):
        return self._worker.flush_stats(run)

    async def _flush_stats_async(self, run=None):
        return await self._worker.flush_stats_async(run)

    def _page_update_lock(self, page_id: str):
        getter = getattr(self._worker, "_page_update_lock", None)
        return getter(page_id) if getter is not None else asyncio.Lock()

    def _schedule_stats(self):
        schedule = getattr(self._worker, "schedule_stats", None)
        if schedule is not None:
            schedule()
        else:
            self._flush_stats()

    def _finish_to_delivery_metric(self, run):
        monotonics = getattr(self._worker, "_run_monotonics", None) or {}
        run_mono = monotonics.get(run["id"]) or {}
        finished_mono = run_mono.get("finished_at")
        if finished_mono is not None:
            return elapsed_ms(finished_mono), False
        est = estimate_wall_clock_ms(run.get("ended_at"))
        return est, (est is not None)

    def pending_tasks(self):
        return [task for task in (self.claim_notice_task, self.reply_notice_task) if task is not None]

    async def wait_for_notices(self):
        for task in self.pending_tasks():
            await task

    def sync_delivery_retry_summary(self, run, current_time=None):
        if run.get("phase") != "delivering" or not updates_issue_status(run):
            return
        latest = self.store.latest_status_run(run["page_id"])
        stored = self.store.get(run["id"])
        if not latest or latest["id"] != run["id"] or not stored or stored.get("phase") != "delivering":
            return
        summary = format_delivery_retry_summary(run, current_time or self._now())
        if not summary or summary == run.get("last_retry_summary"):
            return
        try:
            page = self.notion.page(run["page_id"])
            if page.get("archived") or page.get("in_trash"):
                return
            if self.lifecycle.observe_page(page):
                return
            if (value(page, "最近运行 ID") != run["id"]
                    or value(page, "状态") != "执行中"
                    or not self._route_matches(page, run)):
                return
            if value(page, "运行摘要") != summary:
                self.notion.update(run["page_id"], summary=summary)
            run["last_retry_summary"] = summary
            self.store.put(run)
        except NotionError as error:
            log.warning("回写重试摘要待重试：%s", error)

    async def sync_delivery_retry_summary_async(self, run, current_time=None):
        if run.get("phase") != "delivering" or not updates_issue_status(run):
            return
        latest = self.store.latest_status_run(run["page_id"])
        stored = self.store.get(run["id"])
        if not latest or latest["id"] != run["id"] or not stored or stored.get("phase") != "delivering":
            return
        summary = format_delivery_retry_summary(run, current_time or self._now())
        if not summary or summary == run.get("last_retry_summary"):
            return
        try:
            async with self._page_update_lock(run["page_id"]):
                latest = self.store.latest_status_run(run["page_id"])
                stored = self.store.get(run["id"])
                if (run.get("phase") != "delivering" or not latest or latest["id"] != run["id"]
                        or not stored or stored.get("phase") != "delivering"):
                    return
                page = await asyncio.to_thread(self.notion.page, run["page_id"])
                if page.get("archived") or page.get("in_trash"):
                    return
                if self.lifecycle.observe_page(page):
                    return
                route_ok = await asyncio.to_thread(self._route_matches, page, copy.deepcopy(run))
                if (value(page, "最近运行 ID") != run["id"]
                        or value(page, "状态") != "执行中"
                        or not route_ok):
                    return
                latest = self.store.latest_status_run(run["page_id"])
                stored = self.store.get(run["id"])
                if (run.get("phase") != "delivering" or not latest or latest["id"] != run["id"]
                        or not stored or stored.get("phase") != "delivering"):
                    return
                if value(page, "运行摘要") != summary:
                    await asyncio.to_thread(self.notion.update, run["page_id"], summary=summary)
                run["last_retry_summary"] = summary
                self.store.put(run)
        except NotionError as error:
            log.warning("回写重试摘要待重试：%s", error)

    def try_deliver(self, run):
        """The sealed result is already local; delivery failures stay with this issue."""
        if self._is_process_alive(run):
            log.warning("运行 %s 的进程尚未结束，暂不交付", run["id"])
            return
        start = monotonic()
        acc = RequestAccumulator()
        outcome = "error"
        with timing_scope(
            page_id=run["page_id"],
            run_id=run["id"],
            agent=run.get("agent"),
            phase="delivery",
            accumulator=acc,
        ):
            try:
                self.deliver(run)
                outcome = "completed" if run.get("phase") == "complete" else (
                    "hold" if run.get("phase") == "hold" else "closed"
                )
            except Exception as error:
                failed_at = self._now()
                stage = "核对对话记录回写" if isinstance(error, TimelineReconcilePending) else "结果待回写"
                outcome = "retry_pending" if isinstance(error, TimelineReconcilePending) else "error"
                run.update(
                    delivery_error=f"{type(error).__name__}: {error}",
                    delivery_first_failed_at=run.get("delivery_first_failed_at") or failed_at,
                    delivery_failed_at=failed_at,
                    delivery_attempts=run.get("delivery_attempts", 0) + 1,
                    delivery_retry_stage=stage,
                )
                self.store.put(run)
                log.error("交付 %s 暂未完成，只暂停该任务：%s", run["id"], run["delivery_error"])
                self.sync_delivery_retry_summary(run, failed_at)
            finally:
                finish_ms, finish_est = self._finish_to_delivery_metric(run)
                emit_timing(
                    "delivery_writeback",
                    duration_ms=elapsed_ms(start),
                    finish_to_delivery_ms=finish_ms,
                    finish_to_delivery_estimated=finish_est if finish_ms is not None else None,
                    delivery_format=run.get("delivery_format", "legacy"),
                    attempt=int(run.get("delivery_attempts", 0)) + (1 if outcome == "completed" else 0),
                    outcome=outcome,
                    **acc.snapshot(),
                )
                if outcome in ("completed", "closed"):
                    emitter = getattr(self._worker, "_emit_run_summary", None)
                    if emitter is not None:
                        emitter(run, finish_to_delivery_ms=finish_ms, finish_to_delivery_estimated=finish_est)
        self._flush_stats(run)

    async def try_deliver_async(self, run, *, initial_page=None, background=False):
        """Non-blocking delivery path keeping all Notion HTTP I/O off the event loop."""
        if await asyncio.to_thread(self._is_process_alive, run):
            log.warning("运行 %s 的进程尚未结束，暂不交付", run["id"])
            return
        start = monotonic()
        acc = RequestAccumulator()
        metrics: dict[str, float] = {}
        outcome = "error"
        with timing_scope(
            page_id=run["page_id"],
            run_id=run["id"],
            agent=run.get("agent"),
            phase="delivery",
            accumulator=acc,
        ):
            try:
                await self.deliver_async(
                    run,
                    initial_page=initial_page,
                    background=background,
                    metrics=metrics,
                )
                outcome = "completed" if run.get("phase") == "complete" else (
                    "hold" if run.get("phase") == "hold" else "closed"
                )
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except Exception as error:
                failed_at = self._now()
                stage = "核对对话记录回写" if isinstance(error, TimelineReconcilePending) else "结果待回写"
                outcome = "retry_pending" if isinstance(error, TimelineReconcilePending) else "error"
                run.update(
                    delivery_error=f"{type(error).__name__}: {error}",
                    delivery_first_failed_at=run.get("delivery_first_failed_at") or failed_at,
                    delivery_failed_at=failed_at,
                    delivery_attempts=run.get("delivery_attempts", 0) + 1,
                    delivery_retry_stage=stage,
                )
                self.store.put(run)
                log.error("交付 %s 暂未完成，只暂停该任务：%s", run["id"], run["delivery_error"])
                await self.sync_delivery_retry_summary_async(run, failed_at)
            finally:
                finish_ms, finish_est = self._finish_to_delivery_metric(run)
                emit_timing(
                    "delivery_writeback",
                    duration_ms=elapsed_ms(start),
                    body_write_ms=metrics.get("body_write_ms"),
                    status_update_ms=metrics.get("status_update_ms"),
                    finish_to_delivery_ms=finish_ms,
                    finish_to_delivery_estimated=finish_est if finish_ms is not None else None,
                    delivery_format=run.get("delivery_format", "legacy"),
                    attempt=int(run.get("delivery_attempts", 0)) + (1 if outcome == "completed" else 0),
                    outcome=outcome,
                    **acc.snapshot(),
                )
                if outcome in ("completed", "closed"):
                    emitter = getattr(self._worker, "_emit_run_summary", None)
                    if emitter is not None:
                        emitter(run, finish_to_delivery_ms=finish_ms, finish_to_delivery_estimated=finish_est)
        if background:
            self._schedule_stats()
        else:
            await self._flush_stats_async(run)

    def complete(self, run, *, delivered_at=None, reply_notice=False):
        run["phase"] = "complete"
        run.pop("delivery_error", None)
        run.pop("progress_retry", None)
        if delivered_at:
            run["delivered_at"] = delivered_at
            if run.get("delivery_attempts") and (first := run.get("delivery_first_failed_at") or run.get("delivery_failed_at")):
                if (wait := elapsed_seconds(first, delivered_at)) is not None:
                    run["delivery_wait_seconds"] = round(wait, 3)
        self.store.put(run, stats=self._timing_stats(run), reply_notice=reply_notice)

    def deliver(self, run):
        page = self.notion.page(run["page_id"])
        if page.get("archived") or page.get("in_trash"):
            raise NotionError("任务页已删除或移入回收站；本地结果已保留，恢复页面后自动补交")
        if self.lifecycle.observe_page(page):
            return
        if not updates_issue_status(run):
            if not self._route_matches(page, run):
                run.update(phase="hold", error="附属 Agent 执行期间路由变化，请人工对账")
                self.store.put(run)
                return
            if run.get("delivery_format") == "page_timeline":
                self.deliver_timeline(run)
            else:
                self.deliver_conversation(run)
            return
        remote_id = value(page, "最近运行 ID")
        if remote_id != run["id"] or not self._route_matches(page, run):
            run.update(phase="hold", error="Notion 运行 ID 或路由被修改，已暂停回写；人工核对后 resolve")
            self.store.put(run)
            return
        if value(page, "状态") not in ("执行中", run["target_status"]):
            run.update(phase="hold", error="Notion 状态被人工修改，保留本地交付，等待人工对账")
            self.store.put(run)
            return
        if run.get("delivery_format") == "page_timeline":
            self.deliver_timeline(run)
            return
        if run.get("delivery_format") == "conversation":
            self.deliver_conversation(run)
            return
        for index, chunk in enumerate(run["chunks"]):
            key = str(index)
            if key not in run["sent_chunks"]:
                marker = f"Agent result · {run['id']} · {index + 1}/{len(run['chunks'])}"
                block_id = self.notion.result_chunk(run["page_id"], marker, chunk)
                run["sent_chunks"][key] = block_id
                self.store.put(run)
        if self.config.comments and not run.get("comment_sent"):
            self.notion.comment(run["page_id"], f"[notion-agent:{run['id']}:delivery]",
                                f"{run['target_status']}；{run['machine']} / {run['agent']}。完整结果见本页 Agent result。")
            run["comment_sent"] = True
            self.store.put(run)
        # Recheck route immediately before transitioning; never overwrite a newer run.
        page = self.notion.page(run["page_id"])
        if self.lifecycle.observe_page(page):
            return
        if (value(page, "最近运行 ID") != run["id"] or not self._route_matches(page, run)
                or value(page, "状态") not in ("执行中", run["target_status"])):
            run.update(phase="hold", error="交付期间路由或状态变化，请人工对账")
            self.store.put(run)
            return
        delivered_at = self._now()
        summary = format_final_summary(run, delivered_at)
        stage = delivery_flow_stage(run)
        self.notion.update(run["page_id"], status=run["target_status"], summary=summary,
                           **({"flow_stage": stage} if stage is not None else {}))
        self.complete(run, delivered_at=delivered_at)
        log.info("交付 %s -> %s", run["id"], run["target_status"])

    def conversation_message(self, run, key, message, discussion_id=None):
        operation = run.setdefault("comment_operations", {}).setdefault(key, {})
        return self.notion.post_comment(run["page_id"], message, operation,
                                        lambda: self.store.put(run), discussion_id,
                                        display_name="调度程序" if key == "claim" or key.startswith("stop-") else run["agent"])

    def deliver_conversation(self, run):
        claim = run.get("comment_operations", {}).get("claim")
        if claim is not None:
            if not claim.get("comment_id") and not claim.get("notice_stopped"):
                self.store.put(run, claim_notice=True)
                self.schedule_claim_notices()
            elif claim.get("remote_discussion_id") and not run.get("discussion_id") and "reply-0" not in run["comment_operations"]:
                run["discussion_id"] = claim["remote_discussion_id"]
        discussion_id = run.get("discussion_id")
        for index, chunk in enumerate(run["reply_chunks"]):
            _, discussion_id = self.conversation_message(run, f"reply-{index}", chunk, discussion_id)
            run["discussion_id"] = discussion_id
            self.store.put(run)
        if not updates_issue_status(run):
            page = self.notion.page(run["page_id"])
            if self.lifecycle.observe_page(page):
                return
            if not self._route_matches(page, run):
                run.update(phase="hold", error="附属 Agent 交付期间路由变化，请人工对账")
                self.store.put(run)
            else:
                self.complete(run, delivered_at=self._now())
            return
        page = self.notion.page(run["page_id"])
        if self.lifecycle.observe_page(page):
            return
        if (value(page, "最近运行 ID") != run["id"] or not self._route_matches(page, run)
                or value(page, "状态") not in ("执行中", run["target_status"])):
            run.update(phase="hold", error="交付期间路由或状态变化，请人工对账")
            self.store.put(run)
            return
        delivered_at = self._now()
        summary = format_final_summary(run, delivered_at)
        stage = delivery_flow_stage(run)
        self.notion.update(run["page_id"], status=run["target_status"], summary=summary,
                           **({"flow_stage": stage} if stage is not None else {}))
        self.complete(run, delivered_at=delivered_at)
        log.info("评论交付 %s -> %s", run["id"], run["target_status"])

    def ensure_user_timeline_entry(self, run, section_id):
        if run.get("automatic"):
            return False
        wrote = False
        for trigger in recorded_triggers(run):
            key = f"timeline-user:{run['page_id']}:{trigger['id']}"
            operation = self.store.metadata(key) or {}
            if operation.get("written") or operation.get("block_id"):
                continue
            ts = self._format_timeline_time(trigger.get("created_time") or run["started_at"])
            meta = f"{ts} · 评论"
            text = text_of(trigger.get("rich_text", [])).strip()
            self.notion.append_timeline_entry(
                section_id, "用户", meta, text, operation,
                lambda key=key, operation=operation: self.store.save_metadata(key, operation),
            )
            wrote = True
        return wrote

    def handoff_timeline_uncertain(self, run):
        reason = run["timeline_uncertain"]
        if updates_issue_status(run):
            page = self.notion.page(run["page_id"])
            if self.lifecycle.observe_page(page):
                return
            if (not page.get("archived") and not page.get("in_trash")
                    and value(page, "最近运行 ID") == run["id"]
                    and self._route_matches(page, run)
                    and value(page, "状态") in ("执行中", "需处理")):
                summary = f"对话记录回写结果未确认，已转人工处理：{reason}"
                self.notion.update(run["page_id"], status="需处理", summary=summary)
                run["target_status"] = "需处理"
        run.update(
            phase="hold",
            delivery_error=f"TimelineWriteUncertain: {reason}",
        )
        self.store.put(run, stats=self._execution_stats(run))
        log.error("运行 %s 对话记录回写结果不明确，已转人工处理：%s", run["id"], reason)

    def _ensure_timeline_section(self, page_id, operation, persist):
        fn = self.notion.ensure_timeline_section
        if "operation" in inspect.signature(fn).parameters:
            return fn(page_id, operation=operation, persist=persist)
        return fn(page_id)

    def _prepare_reply_notice(self, run, page):
        if not self.config.comments or not run.get("reply_notice"):
            return False
        if page is not None and is_closed_status(page):
            return False
        operations = run.setdefault("comment_operations", {})
        operation = operations.setdefault("reply-notice", {})
        if (operation.get("comment_id") or operation.get("notice_stopped")
                or operation.get("uncertain_exhausted")
                or int(operation.get("uncertain_reconcile_checks", 0)) >= NOTICE_MAX_UNCERTAIN_CHECKS):
            return False
        if "target_discussion_id" not in operation and "discussion_id" not in operation:
            operation["target_discussion_id"] = run.get("discussion_id")
        return True

    def deliver_timeline(self, run):
        if run.get("timeline_uncertain"):
            self.handoff_timeline_uncertain(run)
            return
        claim = run.get("comment_operations", {}).get("claim")
        if claim is not None:
            if not claim.get("comment_id") and not claim.get("notice_stopped"):
                self.store.put(run, claim_notice=True)
                self.schedule_claim_notices()
            elif claim.get("remote_discussion_id") and not run.get("discussion_id") and "reply-notice" not in run["comment_operations"]:
                run["discussion_id"] = claim["remote_discussion_id"]
        operation = run.setdefault("timeline_delivery", {})
        if not operation.get("written"):
            try:
                persist = lambda: self.store.put(run)
                section_id = self._ensure_timeline_section(run["page_id"], operation, persist)
                if self.ensure_user_timeline_entry(run, section_id):
                    section_id = self._ensure_timeline_section(run["page_id"], operation, persist)
                self.notion.append_timeline_entry(
                    section_id, run["agent"], run["timeline_meta"], run["timeline_answer"],
                    operation, persist,
                )
            except TimelineWriteUncertain as error:
                run["timeline_uncertain"] = str(error)
                run["delivery_error"] = f"{type(error).__name__}: {error}"
                self.store.put(run)
                self.handoff_timeline_uncertain(run)
                return
        # Body is now confirmed written: update card status and finish local delivery
        # before handling the completion comment independently.
        if not updates_issue_status(run):
            page = self.notion.page(run["page_id"])
            if page.get("archived") or page.get("in_trash"):
                raise NotionError("任务页已删除或移入回收站；本地结果已保留，恢复页面后自动补交")
            if self.lifecycle.observe_page(page):
                return
            if not self._route_matches(page, run):
                run.update(phase="hold", error="附属 Agent 交付期间路由变化，请人工对账")
                self.store.put(run)
                return
            should_notify = self._prepare_reply_notice(run, page)
            self.complete(run, delivered_at=self._now(), reply_notice=should_notify)
            if should_notify:
                self.attempt_reply_notice_sync(run["id"], run_ref=run, verified_page=page)
            return
        page = self.notion.page(run["page_id"])
        if page.get("archived") or page.get("in_trash"):
            raise NotionError("任务页已删除或移入回收站；本地结果已保留，恢复页面后自动补交")
        if self.lifecycle.observe_page(page):
            return
        if (value(page, "最近运行 ID") != run["id"] or not self._route_matches(page, run)
                or value(page, "状态") not in ("执行中", run["target_status"])):
            run.update(phase="hold", error="交付期间路由或状态变化，请人工对账")
            self.store.put(run)
            return
        try:
            sync_run_workflow_history(self.notion, self.store, run)
        except TimelineWriteUncertain as error:
            run["timeline_uncertain"] = str(error)
            run["delivery_error"] = f"{type(error).__name__}: {error}"
            self.store.put(run)
            self.handoff_timeline_uncertain(run)
            return
        delivered_at = self._now()
        summary = format_final_summary(run, delivered_at)
        stage = delivery_flow_stage(run)
        self.notion.update(run["page_id"], status=run["target_status"], summary=summary,
                           **({"flow_stage": stage} if stage is not None else {}))
        should_notify = self._prepare_reply_notice(run, page)
        self.complete(run, delivered_at=delivered_at, reply_notice=should_notify)
        log.info("正文交付 %s -> %s", run["id"], run["target_status"])
        if should_notify:
            self.attempt_reply_notice_sync(run["id"], run_ref=run, verified_page=page)

    async def handoff_timeline_uncertain_async(self, run):
        reason = run["timeline_uncertain"]
        if updates_issue_status(run):
            async with self._page_update_lock(run["page_id"]):
                page = await asyncio.to_thread(self.notion.page, run["page_id"])
                if self.lifecycle.observe_page(page):
                    return
                route_ok = await asyncio.to_thread(self._route_matches, page, copy.deepcopy(run))
                if (not page.get("archived") and not page.get("in_trash")
                        and value(page, "最近运行 ID") == run["id"]
                        and route_ok
                        and value(page, "状态") in ("执行中", "需处理")):
                    summary = f"对话记录回写结果未确认，已转人工处理：{reason}"
                    await asyncio.to_thread(self.notion.update, run["page_id"], status="需处理", summary=summary)
                    run["target_status"] = "需处理"
        run.update(
            phase="hold",
            delivery_error=f"TimelineWriteUncertain: {reason}",
        )
        self.store.put(run, stats=self._execution_stats(run))
        log.error("运行 %s 对话记录回写结果不明确，已转人工处理：%s", run["id"], reason)

    async def deliver_async(self, run, *, initial_page=None, background=False, metrics=None):
        page = initial_page if initial_page is not None else await asyncio.to_thread(self.notion.page, run["page_id"])
        if page.get("archived") or page.get("in_trash"):
            raise NotionError("任务页已删除或移入回收站；本地结果已保留，恢复页面后自动补交")
        if self.lifecycle.observe_page(page):
            return
        route_ok = await asyncio.to_thread(self._route_matches, page, copy.deepcopy(run))
        if not updates_issue_status(run):
            if not route_ok:
                run.update(phase="hold", error="附属 Agent 执行期间路由变化，请人工对账")
                self.store.put(run)
                return
            if run.get("delivery_format") == "page_timeline":
                await self.deliver_timeline_async(run, background=background, metrics=metrics)
            else:
                await self.deliver_conversation_async(run, metrics=metrics)
            return
        remote_id = value(page, "最近运行 ID")
        if remote_id != run["id"] or not route_ok:
            run.update(phase="hold", error="Notion 运行 ID 或路由被修改，已暂停回写；人工核对后 resolve")
            self.store.put(run)
            return
        if value(page, "状态") not in ("执行中", run["target_status"]):
            run.update(phase="hold", error="Notion 状态被人工修改，保留本地交付，等待人工对账")
            self.store.put(run)
            return
        if run.get("delivery_format") == "page_timeline":
            await self.deliver_timeline_async(run, background=background, metrics=metrics)
            return
        if run.get("delivery_format") == "conversation":
            await self.deliver_conversation_async(run, metrics=metrics)
            return
        body_start = monotonic()
        for index, chunk in enumerate(run["chunks"]):
            key = str(index)
            if key not in run["sent_chunks"]:
                marker = f"Agent result · {run['id']} · {index + 1}/{len(run['chunks'])}"
                block_id = await asyncio.to_thread(self.notion.result_chunk, run["page_id"], marker, chunk)
                run["sent_chunks"][key] = block_id
                self.store.put(run)
        if metrics is not None:
            metrics["body_write_ms"] = elapsed_ms(body_start)
        if self.config.comments and not run.get("comment_sent"):
            await asyncio.to_thread(
                self.notion.comment,
                run["page_id"],
                f"[notion-agent:{run['id']}:delivery]",
                f"{run['target_status']}；{run['machine']} / {run['agent']}。完整结果见本页 Agent result。",
            )
            run["comment_sent"] = True
            self.store.put(run)
        status_start = monotonic()
        async with self._page_update_lock(run["page_id"]):
            page = await asyncio.to_thread(self.notion.page, run["page_id"])
            if self.lifecycle.observe_page(page):
                return
            route_ok = await asyncio.to_thread(self._route_matches, page, copy.deepcopy(run))
            if (value(page, "最近运行 ID") != run["id"] or not route_ok
                    or value(page, "状态") not in ("执行中", run["target_status"])):
                run.update(phase="hold", error="交付期间路由或状态变化，请人工对账")
                self.store.put(run)
                return
            delivered_at = self._now()
            summary = format_final_summary(run, delivered_at)
            stage = delivery_flow_stage(run)
            await asyncio.to_thread(self.notion.update, run["page_id"], status=run["target_status"], summary=summary,
                                    **({"flow_stage": stage} if stage is not None else {}))
        if metrics is not None:
            metrics["status_update_ms"] = elapsed_ms(status_start)
        self.complete(run, delivered_at=delivered_at)
        log.info("交付 %s -> %s", run["id"], run["target_status"])

    async def deliver_conversation_async(self, run, *, metrics=None):
        claim = run.get("comment_operations", {}).get("claim")
        if claim is not None:
            if not claim.get("comment_id") and not claim.get("notice_stopped"):
                self.store.put(run, claim_notice=True)
                self.schedule_claim_notices()
            elif claim.get("remote_discussion_id") and not run.get("discussion_id") and "reply-0" not in run["comment_operations"]:
                run["discussion_id"] = claim["remote_discussion_id"]
        body_start = monotonic()
        discussion_id = run.get("discussion_id")
        post_async = getattr(self.notion, "post_comment_async", None)
        for index, chunk in enumerate(run["reply_chunks"]):
            key = f"reply-{index}"
            operation = run.setdefault("comment_operations", {}).setdefault(key, {})
            display_name = "调度程序" if key == "claim" or key.startswith("stop-") else run["agent"]
            if post_async is not None:
                _, discussion_id = await post_async(
                    run["page_id"], chunk, operation, lambda: self.store.put(run),
                    discussion_id, display_name=display_name,
                )
            else:
                _, discussion_id = await asyncio.to_thread(
                    self.notion.post_comment,
                    run["page_id"], chunk, operation, lambda: self.store.put(run),
                    discussion_id, display_name=display_name,
                )
            run["discussion_id"] = discussion_id
            self.store.put(run)
        if metrics is not None:
            metrics["body_write_ms"] = elapsed_ms(body_start)
        status_start = monotonic()
        if not updates_issue_status(run):
            page = await asyncio.to_thread(self.notion.page, run["page_id"])
            if self.lifecycle.observe_page(page):
                return
            route_ok = await asyncio.to_thread(self._route_matches, page, copy.deepcopy(run))
            if not route_ok:
                run.update(phase="hold", error="附属 Agent 交付期间路由变化，请人工对账")
                self.store.put(run)
            else:
                if metrics is not None:
                    metrics["status_update_ms"] = elapsed_ms(status_start)
                self.complete(run, delivered_at=self._now())
            return
        async with self._page_update_lock(run["page_id"]):
            page = await asyncio.to_thread(self.notion.page, run["page_id"])
            if self.lifecycle.observe_page(page):
                return
            route_ok = await asyncio.to_thread(self._route_matches, page, copy.deepcopy(run))
            if (value(page, "最近运行 ID") != run["id"] or not route_ok
                    or value(page, "状态") not in ("执行中", run["target_status"])):
                run.update(phase="hold", error="交付期间路由或状态变化，请人工对账")
                self.store.put(run)
                return
            delivered_at = self._now()
            summary = format_final_summary(run, delivered_at)
            stage = delivery_flow_stage(run)
            await asyncio.to_thread(self.notion.update, run["page_id"], status=run["target_status"], summary=summary,
                                    **({"flow_stage": stage} if stage is not None else {}))
        if metrics is not None:
            metrics["status_update_ms"] = elapsed_ms(status_start)
        self.complete(run, delivered_at=delivered_at)
        log.info("评论交付 %s -> %s", run["id"], run["target_status"])

    async def deliver_timeline_async(self, run, *, background=False, metrics=None):
        if run.get("timeline_uncertain"):
            await self.handoff_timeline_uncertain_async(run)
            return
        claim = run.get("comment_operations", {}).get("claim")
        if claim is not None:
            if not claim.get("comment_id") and not claim.get("notice_stopped"):
                self.store.put(run, claim_notice=True)
                self.schedule_claim_notices()
            elif claim.get("remote_discussion_id") and not run.get("discussion_id") and "reply-notice" not in run["comment_operations"]:
                run["discussion_id"] = claim["remote_discussion_id"]
        operation = run.setdefault("timeline_delivery", {})
        if not operation.get("written"):
            body_start = monotonic()
            try:
                def write_timeline():
                    persist = lambda: self.store.put(run)
                    section_id = self._ensure_timeline_section(run["page_id"], operation, persist)
                    if self.ensure_user_timeline_entry(run, section_id):
                        section_id = self._ensure_timeline_section(run["page_id"], operation, persist)
                    self.notion.append_timeline_entry(
                        section_id, run["agent"], run["timeline_meta"], run["timeline_answer"],
                        operation, persist,
                    )

                await asyncio.to_thread(write_timeline)
            except TimelineWriteUncertain as error:
                if metrics is not None:
                    metrics["body_write_ms"] = elapsed_ms(body_start)
                run["timeline_uncertain"] = str(error)
                run["delivery_error"] = f"{type(error).__name__}: {error}"
                self.store.put(run)
                await self.handoff_timeline_uncertain_async(run)
                return
            if metrics is not None:
                metrics["body_write_ms"] = elapsed_ms(body_start)
        status_start = monotonic()
        if not updates_issue_status(run):
            page = await asyncio.to_thread(self.notion.page, run["page_id"])
            if page.get("archived") or page.get("in_trash"):
                raise NotionError("任务页已删除或移入回收站；本地结果已保留，恢复页面后自动补交")
            if self.lifecycle.observe_page(page):
                return
            route_ok = await asyncio.to_thread(self._route_matches, page, copy.deepcopy(run))
            if not route_ok:
                run.update(phase="hold", error="附属 Agent 交付期间路由变化，请人工对账")
                self.store.put(run)
                return
            if metrics is not None:
                metrics["status_update_ms"] = elapsed_ms(status_start)
            should_notify = self._prepare_reply_notice(run, page)
            self.complete(run, delivered_at=self._now(), reply_notice=should_notify)
            if should_notify:
                if background:
                    self.schedule_reply_notices()
                else:
                    await self.attempt_reply_notice_async(run["id"], run_ref=run, verified_page=page)
            return
        try:
            await asyncio.to_thread(sync_run_workflow_history, self.notion, self.store, run)
        except TimelineWriteUncertain as error:
            run["timeline_uncertain"] = str(error)
            run["delivery_error"] = f"{type(error).__name__}: {error}"
            self.store.put(run)
            await self.handoff_timeline_uncertain_async(run)
            return
        async with self._page_update_lock(run["page_id"]):
            page = await asyncio.to_thread(self.notion.page, run["page_id"])
            if page.get("archived") or page.get("in_trash"):
                raise NotionError("任务页已删除或移入回收站；本地结果已保留，恢复页面后自动补交")
            if self.lifecycle.observe_page(page):
                return
            route_ok = await asyncio.to_thread(self._route_matches, page, copy.deepcopy(run))
            if (value(page, "最近运行 ID") != run["id"] or not route_ok
                    or value(page, "状态") not in ("执行中", run["target_status"])):
                run.update(phase="hold", error="交付期间路由或状态变化，请人工对账")
                self.store.put(run)
                return
            delivered_at = self._now()
            summary = format_final_summary(run, delivered_at)
            stage = delivery_flow_stage(run)
            await asyncio.to_thread(self.notion.update, run["page_id"], status=run["target_status"], summary=summary,
                                    **({"flow_stage": stage} if stage is not None else {}))
        if metrics is not None:
            metrics["status_update_ms"] = elapsed_ms(status_start)
        should_notify = self._prepare_reply_notice(run, page)
        self.complete(run, delivered_at=delivered_at, reply_notice=should_notify)
        log.info("正文交付 %s -> %s", run["id"], run["target_status"])
        if should_notify:
            if background:
                self.schedule_reply_notices()
            else:
                await self.attempt_reply_notice_async(run["id"], run_ref=run, verified_page=page)

    # --- Independent comment notices (claim & reply-notice) ---

    def schedule_notices(self, *, page_cache=None):
        self.schedule_claim_notices(page_cache=page_cache)
        self.schedule_reply_notices(page_cache=page_cache)

    def schedule_claim_notices(self, *, page_cache=None):
        if self.claim_notice_task is None or self.claim_notice_task.done():
            due = [
                run_id for run_id in self.store.claim_notices_due(self._now())
                if not self.lifecycle.is_notice_paused(run_id, page_cache=page_cache)
            ]
            if due:
                self.claim_notice_task = asyncio.create_task(self.flush_claim_notices(due))

    def schedule_reply_notices(self, *, page_cache=None):
        if self.reply_notice_task is None or self.reply_notice_task.done():
            due = [
                run_id for run_id in self.store.reply_notices_due(self._now())
                if not self.lifecycle.is_notice_paused(run_id, page_cache=page_cache)
            ]
            if due:
                self.reply_notice_task = asyncio.create_task(self.flush_reply_notices(due))

    def _notice_done_fn(self, kind):
        return self.store.claim_notice_done if kind == "claim" else self.store.reply_notice_done

    def _notice_defer_fn(self, kind):
        return self.store.defer_claim_notice if kind == "claim" else self.store.defer_reply_notice

    def _notice_run(self, run_id, kind, *, run_ref=None):
        if run_ref is not None:
            run = run_ref
        elif run_id in self.jobs:
            run = self.jobs[run_id][0]
        else:
            run = self.store.get(run_id)
        if not run or run.get("resolution"):
            return None
        latest = self.store.latest(run["page_id"])
        if not latest or latest["id"] != run_id:
            return None
        if kind == "reply-notice" and not run.get("reply_notice"):
            return None
        if kind not in (run.get("comment_operations") or {}):
            return None
        return run

    def claim_notice_run(self, run_id):
        return self._notice_run(run_id, "claim")

    def _check_notice_page(self, run, kind):
        try:
            page = self.notion.page(run["page_id"])
        except NotionError as error:
            return "unknown", error
        if page.get("archived") or page.get("in_trash"):
            return "unavailable", page
        if is_closed_status(page):
            return "closed", page
        if not self._route_matches(page, run):
            return "unavailable", page
        if kind == "reply-notice" and updates_issue_status(run) and value(page, "最近运行 ID") != run["id"]:
            return "stale", page
        return "open", page

    def check_claim_notice_route(self, run):
        state, detail = self._check_notice_page(run, "claim")
        return ("ok" if state == "open" else state), detail

    def _notice_payload(self, run, kind, operation):
        if kind == "claim":
            message = operation.get("message") or f"{run['agent']} 开始处理这个任务。"
            display_name = "调度程序"
            discussion_id = operation.get(
                "target_discussion_id",
                operation.get("discussion_id", run.get("trigger", {}).get("discussion_id")),
            )
            return message, display_name, discussion_id
        message = operation.get("message") or run["reply_notice"]
        display_name = run["agent"]
        if "discussion_id" in operation:
            discussion_id = operation["discussion_id"]
        else:
            discussion_id = (
                operation.get("target_discussion_id")
                or run.get("discussion_id")
                or (run.get("comment_operations") or {}).get("claim", {}).get("remote_discussion_id")
            )
        return message, display_name, discussion_id

    def _stop_notice(self, run_id, kind, reason, *, run_ref=None, exhausted=False, error_text=None):
        done = self._notice_done_fn(kind)
        current = self._notice_run(run_id, kind, run_ref=run_ref)
        if current is None:
            done(run_id)
            return
        op = current.setdefault("comment_operations", {}).setdefault(kind, {})
        if op.get("comment_id"):
            done(run_id)
            return
        now_iso = self._now()
        op["notice_stopped"] = True
        op["stopped_at"] = now_iso
        op["stop_reason"] = reason
        if exhausted:
            op["uncertain_exhausted"] = True
        if error_text is not None:
            op["last_error"] = error_text
        self.store.put(current)
        done(run_id)

    def _handle_notice_error(self, run_id, kind, error, *, run_ref=None):
        label = NOTICE_LABELS[kind]
        done = self._notice_done_fn(kind)
        defer = self._notice_defer_fn(kind)
        stored = run_ref if run_ref is not None else self.store.get(run_id)
        if stored and self.lifecycle.is_closed(stored["page_id"]):
            done(run_id)
            return
        err_text = f"{type(error).__name__}: {error}"
        if isinstance(error, CommentWriteUncertain):
            current = self._notice_run(run_id, kind, run_ref=run_ref)
            if current is None:
                done(run_id)
                return
            op = current.setdefault("comment_operations", {}).setdefault(kind, {})
            if op.get("comment_id"):
                done(run_id)
                return
            checks = int(op.get("uncertain_reconcile_checks", 0)) + 1
            now_iso = self._now()
            op["uncertain_reconcile_checks"] = checks
            op["last_reconcile_at"] = now_iso
            op["last_error"] = err_text
            if checks >= NOTICE_MAX_UNCERTAIN_CHECKS:
                reason = f"回执核对已达上限（{checks}/{NOTICE_MAX_UNCERTAIN_CHECKS} 次），已停止重试且不再补发"
                op["uncertain_exhausted"] = True
                op["notice_stopped"] = True
                op["stopped_at"] = now_iso
                op["stop_reason"] = reason
                self.store.put(current)
                done(run_id)
                log.error(
                    "告警：%s %s 回执核对已达上限（%s/%s 次），已停止自动核对且不再补发，请人工核对评论区：%s",
                    label, run_id, checks, NOTICE_MAX_UNCERTAIN_CHECKS, err_text,
                )
                return
            self.store.put(current)
            retry_at = (self._now_dt() + timedelta(seconds=NOTICE_RETRY_DELAY_SECONDS)).isoformat()
            defer(run_id, retry_at)
            log.warning(
                "%s %s 回执未确认（第 %s/%s 次核对），将稍后复核：%s",
                label, run_id, checks, NOTICE_MAX_UNCERTAIN_CHECKS, err_text,
            )
            return
        current = self._notice_run(run_id, kind, run_ref=run_ref)
        if current is not None and current["phase"] != "hold":
            op = (current.get("comment_operations") or {}).get(kind)
            if op is not None and not op.get("comment_id") and not op.get("notice_stopped"):
                op["last_error"] = err_text
                op["last_failed_at"] = self._now()
                self.store.put(current)
        retry_at = (self._now_dt() + timedelta(seconds=NOTICE_RETRY_DELAY_SECONDS)).isoformat()
        defer(run_id, retry_at)
        log.warning("%s %s 待重试：%s", label, run_id, err_text)

    def _make_notice_persist(self, run_id, kind, operation, *, run_ref=None):
        label = NOTICE_LABELS[kind]

        def persist():
            current = self._notice_run(run_id, kind, run_ref=run_ref)
            # A newer run's identical notice must not become the receipt of an older attempt.
            if not current or current["phase"] in ("hold", "stopping"):
                raise NotionError(f"{label}所属运行已变化")
            if not operation.get("comment_id") and self.lifecycle.should_skip_notice(current):
                raise NotionError(f"任务已关闭，取消发送{label}")
            operations = current.setdefault("comment_operations", {})
            saved_op = copy.deepcopy(operation)
            if saved_op.get("comment_id"):
                saved_op.pop("last_error", None)
                saved_op.pop("last_failed_at", None)
            operations[kind] = saved_op
            if kind == "claim":
                if (saved_op.get("remote_discussion_id") and not current.get("discussion_id")
                        and "reply-0" not in operations and "reply-notice" not in operations):
                    current["discussion_id"] = saved_op["remote_discussion_id"]
            elif kind == "reply-notice":
                if saved_op.get("remote_discussion_id"):
                    current["discussion_id"] = saved_op["remote_discussion_id"]
            self.store.put(current)

        return persist

    def _check_preconditions(self, run_id, kind, *, run_ref=None):
        done = self._notice_done_fn(kind)
        run = self._notice_run(run_id, kind, run_ref=run_ref)
        if run is None:
            done(run_id)
            return None, None
        if self.lifecycle.should_skip_notice(run):
            done(run_id)
            return None, None
        if run["phase"] == "hold":
            return None, None
        op = run["comment_operations"][kind]
        if op.get("comment_id") or op.get("notice_stopped") or op.get("uncertain_exhausted"):
            done(run_id)
            return None, None
        if int(op.get("uncertain_reconcile_checks", 0)) >= NOTICE_MAX_UNCERTAIN_CHECKS:
            self._stop_notice(
                run_id, kind,
                f"回执核对已达上限（{op['uncertain_reconcile_checks']}/{NOTICE_MAX_UNCERTAIN_CHECKS} 次），已停止重试且不再补发",
                run_ref=run_ref, exhausted=True,
            )
            return None, None
        if not self.config.comments and not op.get("attempted"):
            done(run_id)
            return None, None
        return run, copy.deepcopy(op)

    def attempt_reply_notice_sync(self, run_id, *, run_ref=None, verified_page=None):
        """Best-effort immediate completion notice after delivery completes; never fails delivery."""
        kind = "reply-notice"
        done = self._notice_done_fn(kind)
        try:
            run, operation = self._check_preconditions(run_id, kind, run_ref=run_ref)
            if run is None:
                return
            if verified_page is None:
                state, detail = self._check_notice_page(run, kind)
                if state == "unknown":
                    log.warning("完成通知 %s 暂无法核对卡片状态，保留队列待下轮核对：%s", run_id, detail)
                    return
                if state == "closed":
                    self.lifecycle.handle_closed_page(detail)
                    done(run_id)
                    return
                if state == "stale":
                    done(run_id)
                    return
                if state != "open":
                    raise NotionError("任务页不可用或路由已变化")
            elif self.lifecycle.observe_page(verified_page):
                done(run_id)
                return
            message, display_name, discussion_id = self._notice_payload(run, kind, operation)
            persist = self._make_notice_persist(run_id, kind, operation, run_ref=run_ref)
            self.notion.post_comment(run["page_id"], message, operation, persist, discussion_id,
                                     display_name=display_name)
            done(run_id)
        except Exception as error:
            self._handle_notice_error(run_id, kind, error, run_ref=run_ref)

    async def attempt_reply_notice_async(self, run_id, *, run_ref=None, verified_page=None):
        """Non-blocking immediate completion notice after delivery completes; never fails delivery."""
        kind = "reply-notice"
        done = self._notice_done_fn(kind)
        start = monotonic()
        outcome = "skipped"
        page_id = run_ref["page_id"] if run_ref else None
        try:
            run, operation = self._check_preconditions(run_id, kind, run_ref=run_ref)
            if run is None:
                return
            page_id = run["page_id"]
            with timing_scope(page_id=page_id, run_id=run_id, agent=run.get("agent"), phase="notice"):
                if verified_page is None:
                    state, detail = await asyncio.to_thread(self._check_notice_page, copy.deepcopy(run), kind)
                    if state == "unknown":
                        outcome = "deferred"
                        log.warning("完成通知 %s 暂无法核对卡片状态，保留队列待下轮核对：%s", run_id, detail)
                        return
                    if state == "closed":
                        outcome = "closed"
                        self.lifecycle.handle_closed_page(detail)
                        done(run_id)
                        return
                    if state == "stale":
                        outcome = "skipped"
                        done(run_id)
                        return
                    if state != "open":
                        raise NotionError("任务页不可用或路由已变化")
                elif self.lifecycle.observe_page(verified_page):
                    outcome = "closed"
                    done(run_id)
                    return
                message, display_name, discussion_id = self._notice_payload(run, kind, operation)
                persist = self._make_notice_persist(run_id, kind, operation, run_ref=run_ref)
                post_async = getattr(self.notion, "post_comment_async", None)
                if post_async is not None:
                    await post_async(run["page_id"], message, operation, persist, discussion_id, display_name=display_name)
                else:
                    await asyncio.to_thread(
                        self.notion.post_comment,
                        run["page_id"], message, operation, persist, discussion_id,
                        display_name=display_name,
                    )
                done(run_id)
                outcome = "sent"
        except Exception as error:
            outcome = "error"
            self._handle_notice_error(run_id, kind, error, run_ref=run_ref)
        finally:
            if page_id is not None:
                emit_timing(
                    "delivery_notice",
                    page_id=page_id,
                    run_id=run_id,
                    notice_kind=kind,
                    duration_ms=elapsed_ms(start),
                    outcome=outcome,
                )

    async def send_notice(self, run_id, kind):
        done = self._notice_done_fn(kind)
        start = monotonic()
        outcome = "skipped"
        run, operation = self._check_preconditions(run_id, kind)
        if run is None:
            return
        page_id = run["page_id"]
        with timing_scope(page_id=page_id, run_id=run_id, agent=run.get("agent"), phase="notice"):
            try:
                state, detail = await asyncio.to_thread(self._check_notice_page, copy.deepcopy(run), kind)
                if state == "unknown":
                    outcome = "deferred"
                    log.warning("%s %s 暂无法核对卡片状态，保留队列待下轮核对：%s", NOTICE_LABELS[kind], run_id, detail)
                    return
                if state == "closed":
                    outcome = "closed"
                    self.lifecycle.handle_closed_page(detail)
                    done(run_id)
                    return
                if state == "stale":
                    outcome = "skipped"
                    done(run_id)
                    return
                if state != "open":
                    raise NotionError("任务页不可用或路由已变化")
                message, display_name, discussion_id = self._notice_payload(run, kind, operation)
                persist = self._make_notice_persist(run_id, kind, operation)
                post_async = getattr(self.notion, "post_comment_async", None)
                if post_async is not None:
                    await post_async(run["page_id"], message, operation, persist, discussion_id, display_name=display_name)
                else:
                    await asyncio.to_thread(
                        self.notion.post_comment, run["page_id"], message, operation, persist, discussion_id,
                        display_name=display_name,
                    )
                done(run_id)
                outcome = "sent"
            except Exception:
                outcome = "error"
                raise
            finally:
                emit_timing(
                    "delivery_notice",
                    page_id=page_id,
                    run_id=run_id,
                    notice_kind=kind,
                    duration_ms=elapsed_ms(start),
                    outcome=outcome,
                )

    async def send_claim_notice(self, run_id):
        await self.send_notice(run_id, "claim")

    async def send_reply_notice(self, run_id):
        await self.send_notice(run_id, "reply-notice")

    async def flush_claim_notices(self, due):
        for run_id in due:
            try:
                await self.send_notice(run_id, "claim")
            except sqlite3.ProgrammingError as error:
                if "closed database" in str(error).lower():
                    return
                self._handle_notice_error(run_id, "claim", error)
            except Exception as error:
                self._handle_notice_error(run_id, "claim", error)

    async def flush_reply_notices(self, due):
        for run_id in due:
            try:
                await self.send_notice(run_id, "reply-notice")
            except sqlite3.ProgrammingError as error:
                if "closed database" in str(error).lower():
                    return
                self._handle_notice_error(run_id, "reply-notice", error)
            except Exception as error:
                self._handle_notice_error(run_id, "reply-notice", error)
