from __future__ import annotations

from datetime import datetime
import json
import math

from .errors import RunFailure, format_failure_summary


PROGRESS_MESSAGE = "notion_progress"
MAX_REPORT_SIZE = 4096


def parse_iso(value):
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else None


def elapsed_seconds(start, end):
    start_dt = parse_iso(start)
    end_dt = parse_iso(end)
    if start_dt is None or end_dt is None:
        return None
    return max(0.0, (end_dt - start_dt).total_seconds())


def format_wait_duration(seconds):
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return "不足 1 分钟"
    total_minutes = int(seconds // 60)
    if total_minutes < 60:
        return f"{total_minutes} 分钟"
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours} 小时 {minutes} 分钟" if minutes else f"{hours} 小时"


def _wait_phrase(seconds):
    if seconds is None:
        return ""
    duration = format_wait_duration(seconds)
    return f"等待{duration}" if duration.startswith("不足") else f"等待 {duration}"


def claim_wait_fact(run):
    wait_seconds = run.get("claim_wait_seconds")
    attempts = run.get("claim_retry_attempts", 0) or 0
    if attempts > 0:
        if wait_seconds is not None:
            duration = format_wait_duration(wait_seconds)
            wait_text = f"接单等待{duration}" if duration.startswith("不足") else f"接单等待 {duration}"
            return f"{wait_text}（接单重试 {attempts} 次）"
        return f"接单重试 {attempts} 次"
    if wait_seconds is not None and wait_seconds >= 60:
        return f"接单等待 {format_wait_duration(wait_seconds)}"
    return ""


def format_claim_retry_summary(attempts, wait_seconds):
    if not attempts or attempts < 1:
        return None
    parts = ["等待接单", f"已重试 {attempts} 次"]
    if phrase := _wait_phrase(wait_seconds):
        parts.append(phrase)
    return " · ".join(parts)


def format_claim_summary(run):
    base = f"{run['agent']} 正在处理这个任务"
    facts = [fact for fact in (claim_wait_fact(run), run.get("workspace_branch")) if fact]
    return " · ".join([base, *facts]) if facts else base + "。"


def format_running_progress_summary(run, progress_summary):
    if progress_summary is None:
        return None
    facts = (claim_wait_fact(run), run.get("workspace_branch"))
    return " · ".join([progress_summary, *(fact for fact in facts if fact)])


def format_delivery_retry_summary(run, current_time):
    attempts = run.get("delivery_attempts", 0) or 0
    if attempts < 1:
        return None
    stage = run.get("delivery_retry_stage") or "结果待回写"
    first_failed = run.get("delivery_first_failed_at") or run.get("delivery_failed_at")
    wait_seconds = elapsed_seconds(first_failed, current_time) if first_failed else None
    parts = [stage, f"已重试 {attempts} 次"]
    if phrase := _wait_phrase(wait_seconds):
        parts.append(phrase)
    if branch := run.get("workspace_branch"):
        parts.append(branch)
    return " · ".join(parts)


def format_execution_retry_summary(run, failure: RunFailure, attempt: int, max_attempts: int, delay_seconds: float):
    agent = run.get("agent") or failure.source or "Agent"
    base = f"{agent} 自动重试中 [{failure.code}]（第 {attempt}/{max_attempts} 次）"
    facts = [fact for fact in (claim_wait_fact(run), run.get("workspace_branch")) if fact]
    return " · ".join([base, *facts]) if facts else base + "。"


def startup_error_summary(run, *, max_chars=200):
    if run.get("target_status") != "需处理" or run.get("session_id"):
        return ""
    diagnostic = run.get("startup_diagnostic")
    if isinstance(diagnostic, str) and diagnostic.strip():
        return diagnostic.strip()[:max_chars]
    return ""


def failure_error_summary(run, *, max_chars=200):
    if run.get("target_status") != "需处理":
        return ""
    raw_failure = run.get("failure")
    if isinstance(raw_failure, dict):
        return format_failure_summary(run, RunFailure.from_dict(raw_failure), max_chars=max_chars)
    return ""


def format_final_summary(run, delivered_at=None):
    if run.get("harness_summary"):
        base = run["harness_summary"]
    elif run.get("target_status") == "待我验收":
        base = "已完成，等你验收"
    elif failure_summary := failure_error_summary(run):
        base = failure_summary
    elif startup_error := startup_error_summary(run):
        base = f"启动失败：{startup_error}"
    else:
        base = "任务需要你处理，请查看回复"
    facts = []
    if fact := claim_wait_fact(run):
        facts.append(fact)
    exec_retries = int(run.get("execution_retry_attempts") or 0)
    if exec_retries > 0:
        facts.append(f"已自动重试 {exec_retries} 次")
    attempts = run.get("delivery_attempts", 0) or 0
    if attempts > 0:
        wait_seconds = run.get("delivery_wait_seconds")
        if wait_seconds is None and delivered_at is not None:
            first_failed = run.get("delivery_first_failed_at") or run.get("delivery_failed_at")
            wait_seconds = elapsed_seconds(first_failed, delivered_at) if first_failed else None
        if wait_seconds is not None and wait_seconds >= 60:
            facts.append(f"结果回写重试 {attempts} 次（等待 {format_wait_duration(wait_seconds)}）")
        else:
            facts.append(f"结果回写重试 {attempts} 次")
    if run.get("workspace_ready"):
        facts.append(run["workspace_branch"])
    if facts:
        return base + " · " + " · ".join(facts)
    return base + "。"


def report_fields(report):
    if not isinstance(report, dict):
        return None
    percent = report.get("percent")
    minutes = report.get("remaining_minutes")
    stage = report.get("stage")
    if (type(percent) is not int or not 0 <= percent < 100
            or (minutes is not None and (type(minutes) is not int or not 0 < minutes <= 1440))
            or not isinstance(stage, str) or not stage.strip()):
        return None
    return percent, minutes, " ".join(stage.split())[:120]


def format_progress(report, elapsed):
    if report is None:
        return None
    percent, minutes, stage = report
    elapsed = max(0, elapsed)
    if minutes is None:
        eta = "剩余时间待估"
    elif elapsed >= minutes * 60:
        eta = "已超出预计时间"
    else:
        eta = f"约剩 {math.ceil(minutes - elapsed / 60)} 分钟"
    if elapsed >= 6 * 60:
        eta += "（估计待更新）"
    filled = percent // 10
    bar = "█" * filled + "░" * (10 - filled)
    return f"{bar} {percent}% · {stage} · {eta}"


class ProgressStream:
    """Read one run's assistant messages from its CLI event log."""

    def __init__(self, agent):
        self.agent = agent
        self.offset = 0
        self.partial = ""
        self.report = None
        self.received_at = 0

    def read_text(self, text, boundary, current_time):
        if not isinstance(text, str):
            text = ""
        lines = (self.partial + text).split("\n")
        self.partial = "" if boundary else lines.pop()
        if len(self.partial) > MAX_REPORT_SIZE:
            # Keep the rest of an oversized line ineligible until its next newline.
            self.partial = "…"
        for line in lines:
            line = line.strip()
            if not line.startswith("{") or len(line) > MAX_REPORT_SIZE:
                continue
            try:
                message = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(message, dict) and message.get("type") == PROGRESS_MESSAGE:
                if fields := report_fields(message):
                    self.report = fields
                    self.received_at = current_time

    def read_event(self, event, current_time):
        if self.agent == "Codex":
            # The App Server bridge normalizes completed messages to the exec format.
            if event.get("type") == "item.completed":
                item = event.get("item") or {}
                if item.get("type") == "agent_message":
                    self.read_text(item.get("text"), True, current_time)
        elif self.agent == "Claude Code":
            if event.get("type") == "assistant" and not event.get("parent_tool_use_id"):
                message = event.get("message") or {}
                for block in message.get("content") or ():
                    if isinstance(block, dict) and block.get("type") == "text":
                        self.read_text(block.get("text"), True, current_time)
        elif event.get("event") == "step_update":
            update = event.get("step_update") or {}
            if update.get("step_type") == "agent_response":
                self.read_text(update.get("text_delta"), update.get("state") == "DONE", current_time)
        elif event.get("method") == "session/update":
            update = (event.get("params") or {}).get("update") or {}
            kind = update.get("sessionUpdate")
            if kind == "agent_message_chunk":
                self.read_text((update.get("content") or {}).get("text"), False, current_time)
            elif kind == "tool_call":
                self.read_text("", True, current_time)

    def summary(self, path, current_time):
        try:
            with path.open("rb") as events:
                events.seek(self.offset)
                while line := events.readline():
                    if not line.endswith(b"\n"):
                        break
                    self.offset += len(line)
                    try:
                        event = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(event, dict):
                        self.read_event(event, current_time)
        except OSError:
            pass
        return format_progress(self.report, current_time - self.received_at)
