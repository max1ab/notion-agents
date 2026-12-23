from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile

from .errors import RunFailure, format_failure_summary


PROGRESS_MESSAGE = "notion_progress"
PROGRESS_FILENAME = "progress.json"
RUN_DIR_ENV = "NOTION_AGENT_RUN_DIR"
RUN_ID_ENV = "NOTION_AGENT_RUN_ID"
RUN_ATTEMPT_ENV = "NOTION_AGENT_ATTEMPT"
PROGRESS_ENV_VARS = (RUN_DIR_ENV, RUN_ID_ENV, RUN_ATTEMPT_ENV)
MAX_REPORT_SIZE = 4096
_UNKNOWN_MINUTES_TOKENS = frozenset({"null", "none", "-", "unknown"})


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


def parse_percent(raw: str) -> int:
    text = str(raw).strip()
    try:
        value = int(text)
    except ValueError:
        raise ValueError("完成百分比必须为 0–99 的整数") from None
    if not 0 <= value < 100:
        raise ValueError("完成百分比必须为 0–99 的整数")
    return value


def parse_remaining_minutes(raw: str) -> int | None:
    text = str(raw).strip()
    if text.lower() in _UNKNOWN_MINUTES_TOKENS:
        return None
    try:
        value = int(text)
    except ValueError:
        raise ValueError("预计剩余分钟必须为 1–1440 的整数，未知请填 null") from None
    if not 0 < value <= 1440:
        raise ValueError("预计剩余分钟必须为 1–1440 的整数，未知请填 null")
    return value


def parse_stage(parts: list[str] | tuple[str, ...] | str) -> str:
    raw = parts if isinstance(parts, str) else " ".join(parts)
    stage = " ".join(raw.split())[:120]
    if not stage:
        raise ValueError("阶段描述不能为空")
    return stage


def _parse_attempt_env(raw: str | None) -> int:
    text = (raw or "").strip()
    if not text:
        return 0
    try:
        value = int(text)
    except ValueError:
        raise ValueError(f"{RUN_ATTEMPT_ENV} 必须为非负整数") from None
    if value < 0:
        raise ValueError(f"{RUN_ATTEMPT_ENV} 必须为非负整数")
    return value


def write_progress(
    percent: int,
    remaining_minutes: int | None,
    stage: str,
    *,
    env: dict[str, str] | None = None,
    reported_at: datetime | None = None,
) -> Path:
    """Atomically write progress.json into the current run directory."""
    source_env = os.environ if env is None else env
    raw_dir = (source_env.get(RUN_DIR_ENV) or "").strip()
    run_id = (source_env.get(RUN_ID_ENV) or "").strip()
    if not raw_dir or not run_id:
        raise ValueError(f"当前不在调度器运行环境中（缺少 {RUN_DIR_ENV} 或 {RUN_ID_ENV}）")
    run_dir = Path(raw_dir)
    if not run_dir.is_absolute():
        raise ValueError(f"{RUN_DIR_ENV} 必须为绝对路径")
    if run_dir.is_symlink() or not run_dir.is_dir():
        raise ValueError(f"运行目录不存在或无效：{run_dir}")
    attempt = _parse_attempt_env(source_env.get(RUN_ATTEMPT_ENV))
    fields = report_fields({
        "percent": percent,
        "remaining_minutes": remaining_minutes,
        "stage": stage,
    })
    if fields is None:
        raise ValueError("进度参数无效：百分比需为 0–99，剩余分钟需为 1–1440 或 null，阶段描述不能为空")
    target = run_dir / PROGRESS_FILENAME
    if target.is_symlink() or target.is_dir():
        raise ValueError("progress.json 目标路径异常，拒绝写入")
    ts = reported_at if isinstance(reported_at, datetime) else datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    payload = {
        "type": PROGRESS_MESSAGE,
        "run_id": run_id,
        "attempt": attempt,
        "percent": fields[0],
        "remaining_minutes": fields[1],
        "stage": fields[2],
        "reported_at": ts.isoformat(),
    }
    content = json.dumps(payload, ensure_ascii=False) + "\n"
    if len(content.encode("utf-8")) > MAX_REPORT_SIZE:
        raise ValueError("进度记录超过大小限制")
    fd, tmp_name = tempfile.mkstemp(prefix=".progress.", suffix=".tmp", dir=run_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


class ProgressTracker:
    """Read one run attempt's atomic progress.json file."""

    def __init__(self, run_id: str, attempt: int = 0):
        self.run_id = run_id
        self.attempt = attempt
        self.report = None
        self.received_at = 0.0

    def read(self, path: Path):
        try:
            if path.is_symlink():
                return None
            with path.open("rb") as handle:
                raw = handle.read(MAX_REPORT_SIZE + 1)
        except OSError:
            return None
        if not raw or len(raw) > MAX_REPORT_SIZE:
            return None
        try:
            message = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return None
        if not isinstance(message, dict) or message.get("type") != PROGRESS_MESSAGE:
            return None
        if message.get("run_id") != self.run_id:
            return None
        msg_attempt = message.get("attempt")
        if type(msg_attempt) is not int or msg_attempt != self.attempt:
            return None
        fields = report_fields(message)
        if fields is None:
            return None
        reported_at = parse_iso(message.get("reported_at"))
        if reported_at is None:
            return None
        return fields, reported_at.timestamp()

    def summary(self, path: Path, current_time: float):
        parsed = self.read(path)
        if parsed is not None:
            self.report, self.received_at = parsed
        return format_progress(self.report, current_time - self.received_at)
