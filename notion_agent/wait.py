from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Callable

from .explain import _normalize_page_id, parse_share_url


DELIVERED_STATUSES = frozenset(("待我验收", "需处理"))
EXIT_EARLY = 3
EXIT_TIMEOUT = 124
_PAGE_ID_RE = re.compile(r"^[0-9a-fA-F-]{32,36}$")


@dataclass(frozen=True)
class WaitResult:
    code: int
    payload: dict


def parse_issue_ref(value: str) -> str:
    text = (value or "").strip()
    if not text:
        raise ValueError("任务卡不能为空")
    if "://" in text:
        return parse_share_url(text)
    if not _PAGE_ID_RE.fullmatch(text):
        raise ValueError("任务卡必须是 Notion 分享链接或页面 ID")
    page_id = _normalize_page_id(text)
    if not page_id:
        raise ValueError("任务卡必须是 Notion 分享链接或页面 ID")
    return page_id


def _open_readonly(state_dir: Path):
    db_path = state_dir / "runs.sqlite3"
    if not db_path.is_file():
        return None
    db = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    db.execute("PRAGMA busy_timeout=5000")
    return db


def _page_sql(page_id: str) -> str:
    return "replace(lower(page_id), '-', '') = ?"


def _normalized(page_id: str) -> str:
    return page_id.replace("-", "").lower()


def _read_snapshot(state_dir: Path, page_id: str):
    db = _open_readonly(state_dir)
    if db is None:
        return [], {}, False
    normalized = _normalized(page_id)

    def query(sql, args=()):
        try:
            return db.execute(sql, args).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error).lower():
                return []
            raise

    try:
        rows = query(f"SELECT rowid, data FROM runs WHERE {_page_sql(page_id)} ORDER BY rowid", (normalized,))
        runs = [(rowid, json.loads(data)) for rowid, data in rows]
        comments = {}
        for comment_id, run_id in query(
            f"SELECT comment_id, run_id FROM comment_triggers WHERE {_page_sql(page_id)} ORDER BY rowid",
            (normalized,),
        ):
            comments.setdefault(comment_id, []).append({"run_id": run_id, "status": "triggered"})
        for comment_id, run_id, status in query(
            f"SELECT comment_id, run_id, status FROM comment_steers WHERE {_page_sql(page_id)} ORDER BY rowid",
            (normalized,),
        ):
            comments.setdefault(comment_id, []).append({"run_id": run_id, "status": status})
        closed_row = query(
            f"SELECT is_closed FROM card_comment_state WHERE {_page_sql(page_id)}",
            (normalized,),
        )
        return runs, comments, bool(closed_row and closed_row[0][0])
    finally:
        db.close()


def _delivered(run: dict) -> bool:
    return (
        run.get("phase") == "complete"
        and not run.get("resolution")
        and run.get("target_status") in DELIVERED_STATUSES
    )


def _payload(page_id: str, run: dict) -> dict:
    return {
        "event": "issue.delivered",
        "page_id": page_id,
        "url": f"https://www.notion.so/{page_id.replace('-', '')}",
        "run_id": run.get("id"),
        "status": run.get("target_status"),
        "agent": run.get("agent"),
        "delivered_at": run.get("delivered_at") or run.get("ended_at"),
        "summary": run.get("reply_notice") or run.get("error") or "结果已交付",
    }


def _early_payload(page_id: str, reason: str, run: dict | None = None) -> dict:
    payload = {"event": "issue.wait_stopped", "page_id": page_id, "reason": reason}
    if run is not None:
        payload.update({"run_id": run.get("id"), "status": run.get("target_status"), "agent": run.get("agent")})
    return payload


def _find_run(runs, run_id: str):
    return next(((rowid, run) for rowid, run in runs if run.get("id") == run_id), None)


def wait_for_delivery(
    state_dir: Path,
    page_id: str,
    *,
    run_id: str | None = None,
    comment_id: str | None = None,
    after_run_id: str | None = None,
    timeout: float = 1800,
    interval: float = 2,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> WaitResult:
    if sum(value is not None for value in (run_id, comment_id, after_run_id)) > 1:
        raise ValueError("--run、--comment、--after-run 只能三选一")
    for label, value in (("--run", run_id), ("--comment", comment_id), ("--after-run", after_run_id)):
        if value is not None and not str(value).strip():
            raise ValueError(f"{label} 不能为空")
    run_id = run_id.strip() if run_id is not None else None
    comment_id = comment_id.strip() if comment_id is not None else None
    after_run_id = after_run_id.strip() if after_run_id is not None else None
    if timeout < 0:
        raise ValueError("--timeout 不能小于 0")
    if interval <= 0:
        raise ValueError("--interval 必须大于 0")

    first_runs, _, _ = _read_snapshot(state_dir, page_id)
    baseline_rowid = first_runs[-1][0] if first_runs else 0
    initial_active = next(((rowid, run) for rowid, run in reversed(first_runs) if run.get("phase") != "complete"), None)
    initial_active_rowid = initial_active[0] if initial_active else None

    if run_id and not _find_run(first_runs, run_id):
        raise ValueError(f"本机没有运行记录：{run_id}")
    if after_run_id and not _find_run(first_runs, after_run_id):
        raise ValueError(f"本机没有运行记录：{after_run_id}")

    started = monotonic_fn()
    while True:
        runs, comments, closed = _read_snapshot(state_dir, page_id)
        candidates = []
        if run_id:
            item = _find_run(runs, run_id)
            if item:
                candidates = [item]
        elif comment_id:
            entries = comments.get(comment_id, ())
            terminal = next(
                (entry["status"] for entry in entries if entry["status"] in ("unavailable", "uncertain", "closed")),
                None,
            )
            if terminal and not any(entry["status"] in ("triggered", "steered", "continued") for entry in entries):
                return WaitResult(EXIT_EARLY, _early_payload(page_id, f"评论未能交付：{terminal}"))
            ids = list(dict.fromkeys(
                entry["run_id"] for entry in entries
                if entry["status"] in ("triggered", "steered", "continued")
            ))
            candidates = [(rowid, run) for rowid, run in runs if run.get("id") in ids]
        elif after_run_id:
            anchor = _find_run(runs, after_run_id)
            if anchor:
                candidates = [(rowid, run) for rowid, run in runs if rowid > anchor[0]]
        elif initial_active_rowid is not None:
            candidates = [(rowid, run) for rowid, run in runs if rowid >= initial_active_rowid]
        else:
            candidates = [(rowid, run) for rowid, run in runs if rowid > baseline_rowid]

        for _, run in reversed(candidates):
            if _delivered(run):
                return WaitResult(0, _payload(page_id, run))
            if run.get("phase") == "hold":
                return WaitResult(EXIT_EARLY, _early_payload(page_id, "本地运行进入 hold，需人工对账", run))
            if run.get("closed_status") or run.get("resolution"):
                return WaitResult(EXIT_EARLY, _early_payload(page_id, "运行已被人工关闭或解除", run))
            if run_id and run.get("phase") == "complete":
                return WaitResult(EXIT_EARLY, _early_payload(page_id, "运行已结束但未进入最终交付状态", run))

        if closed:
            return WaitResult(EXIT_EARLY, _early_payload(page_id, "任务卡已关闭"))

        if timeout and monotonic_fn() - started >= timeout:
            return WaitResult(EXIT_TIMEOUT, _early_payload(page_id, "等待超时"))
        sleep_fn(interval)
