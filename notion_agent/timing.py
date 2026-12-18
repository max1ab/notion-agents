from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import re
from threading import Lock
import time

from .progress import parse_iso

log = logging.getLogger(__name__)

_CONTEXT: ContextVar[dict[str, str]] = ContextVar("notion_agent_timing_context", default={})
_ACCUMULATORS: ContextVar[tuple["RequestAccumulator", ...]] = ContextVar("notion_agent_timing_accumulators", default=())

_UUID_RE = re.compile(r"^[0-9a-fA-F]{32}$|^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def monotonic() -> float:
    return time.monotonic()


def elapsed_ms(start_mono: float, end_mono: float | None = None) -> float:
    end = monotonic() if end_mono is None else end_mono
    return round(max(0.0, (end - start_mono) * 1000.0), 1)


def estimate_wall_clock_ms(iso_timestamp: str | None, current_utc: datetime | None = None) -> float | None:
    parsed = parse_iso(iso_timestamp)
    if parsed is None:
        return None
    now_dt = current_utc or datetime.now(timezone.utc)
    return round(max(0.0, (now_dt - parsed).total_seconds() * 1000.0), 1)


def sanitize_notion_path(path: str) -> str:
    """Return a low-cardinality endpoint template with query values and resource IDs stripped."""
    if not isinstance(path, str) or not path:
        return "unknown"
    clean = path.split("?", 1)[0].strip("/")
    if not clean:
        return "unknown"
    parts = clean.split("/")
    if parts == ["users", "me"]:
        return "users/me"
    if len(parts) >= 2 and parts[0] in ("pages", "blocks", "data_sources", "users", "databases"):
        normalized = [parts[0], "{id}", *parts[2:]]
        return "/".join(normalized)
    sanitized = ["{id}" if _UUID_RE.match(seg) else seg for seg in parts]
    return "/".join(sanitized)


class RequestAccumulator:
    """Thread-safe aggregate of Notion HTTP timing metrics within a scan, claim, or delivery scope."""

    def __init__(self):
        self._lock = Lock()
        self.requests = 0
        self.total_ms = 0.0
        self.http_ms = 0.0
        self.rate_wait_ms = 0.0
        self.retry_wait_ms = 0.0
        self.retries = 0
        self.errors = 0

    def add(
        self,
        *,
        duration_ms: float,
        http_ms: float,
        rate_wait_ms: float,
        retry_wait_ms: float,
        retries: int,
        failed: bool,
    ) -> None:
        with self._lock:
            self.requests += 1
            self.total_ms += duration_ms
            self.http_ms += http_ms
            self.rate_wait_ms += rate_wait_ms
            self.retry_wait_ms += retry_wait_ms
            self.retries += retries
            if failed:
                self.errors += 1

    def snapshot(self) -> dict[str, int | float]:
        with self._lock:
            return {
                "notion_requests": self.requests,
                "notion_ms": round(self.total_ms, 1),
                "notion_http_ms": round(self.http_ms, 1),
                "notion_rate_wait_ms": round(self.rate_wait_ms, 1),
                "notion_retry_wait_ms": round(self.retry_wait_ms, 1),
                "notion_retries": self.retries,
                "notion_errors": self.errors,
            }


def current_context() -> dict[str, str]:
    return dict(_CONTEXT.get())


@contextmanager
def timing_scope(
    *,
    scan_id: str | None = None,
    page_id: str | None = None,
    run_id: str | None = None,
    agent: str | None = None,
    phase: str | None = None,
    accumulator: RequestAccumulator | None = None,
):
    merged = dict(_CONTEXT.get())
    for key, val in (
        ("scan_id", scan_id),
        ("page_id", page_id),
        ("run_id", run_id),
        ("agent", agent),
        ("phase", phase),
    ):
        if val is not None:
            merged[key] = val
    ctx_token = _CONTEXT.set(merged)
    acc_token = None
    if accumulator is not None:
        acc_token = _ACCUMULATORS.set((*_ACCUMULATORS.get(), accumulator))
    try:
        yield merged
    finally:
        if acc_token is not None:
            _ACCUMULATORS.reset(acc_token)
        _CONTEXT.reset(ctx_token)


def emit_timing(
    event: str,
    *,
    clock: str = "monotonic",
    estimated: bool = False,
    **fields,
) -> dict:
    """Emit one sanitized structured JSON timing log line correlated with scan, card, and run."""
    record: dict = {"event": event, "clock": clock}
    if estimated:
        record["estimated"] = True
    ctx = _CONTEXT.get()
    for key in ("scan_id", "page_id", "run_id", "agent", "phase"):
        val = fields.pop(key, None)
        if val is None:
            val = ctx.get(key)
        if val is not None:
            record[key] = val
    for key, val in fields.items():
        if val is None:
            continue
        if isinstance(val, float):
            record[key] = round(val, 1)
        else:
            record[key] = val
    log.info("timing %s", json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    return record


def record_notion_request(
    *,
    method: str,
    endpoint: str,
    duration_ms: float,
    http_ms: float,
    rate_wait_ms: float,
    retry_wait_ms: float,
    attempts: int,
    retries: int,
    status: int | None,
    outcome: str,
) -> dict:
    failed = outcome != "ok"
    for acc in _ACCUMULATORS.get():
        acc.add(
            duration_ms=duration_ms,
            http_ms=http_ms,
            rate_wait_ms=rate_wait_ms,
            retry_wait_ms=retry_wait_ms,
            retries=retries,
            failed=failed,
        )
    return emit_timing(
        "notion_request",
        method=method,
        endpoint=endpoint,
        duration_ms=duration_ms,
        http_ms=http_ms,
        rate_wait_ms=rate_wait_ms,
        retry_wait_ms=retry_wait_ms,
        attempts=attempts,
        retries=retries,
        status=status,
        outcome=outcome,
    )
