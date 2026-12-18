#!/usr/bin/env python3
"""Reproducible before/after latency benchmark for the Notion Agent scheduler.

Usage:
  python3 scripts/benchmark_scheduler.py                   # Run benchmark on current tree
  python3 scripts/benchmark_scheduler.py --compare 8ddd146 # Compare git ref vs current tree
  python3 scripts/benchmark_scheduler.py --logs            # Emit sanitized timing log sample
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import io
import json
import logging
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent


def _ensure_repo_on_path():
    if str(REPO_ROOT) not in sys.path and not os.environ.get("BENCH_USE_PYTHONPATH_ONLY"):
        sys.path.insert(0, str(REPO_ROOT))


def _make_page(rich_fn, page_id, project, *, status="待办", priority="高"):
    props = {
        "任务": {"type": "title", "title": rich_fn(f"任务 {page_id}")},
        "最近运行 ID": {"type": "rich_text", "rich_text": []},
        "运行摘要": {"type": "rich_text", "rich_text": []},
        "状态": {"type": "status", "status": {"name": status}},
        "执行机器": {"type": "select", "select": {"name": "bench-machine"}},
        "执行 Agent": {"type": "select", "select": {"name": "Codex"}},
        "类型": {"type": "select", "select": {"name": "调研"}},
        "项目": {"type": "select", "select": {"name": project}},
        "优先级": {"type": "select", "select": {"name": priority}},
    }
    return {"id": page_id, "properties": props, "last_edited_time": "2026-12-18T00:00:00Z"}


class _BenchNotion:
    def __init__(self, cards, *, rich_fn, value_fn, delays=None, comments=None, on_query=None):
        self.cards = {c["id"]: c for c in cards}
        self._rich = rich_fn
        self._value = value_fn
        self.delays = delays or {}
        self.comments = comments or {}
        self._on_query = on_query
        self._seq = 0
        self.timing_enabled = True

    def _sleep(self, op, page_id=None):
        delay = self.delays.get((op, page_id), self.delays.get(op, 0.0))
        if delay > 0:
            time.sleep(delay)

    def query(self, machine, project_ids=None, status="待办"):
        if self._on_query is not None:
            self._on_query()
        self._sleep("query")
        return [
            copy.deepcopy(c)
            for c in self.cards.values()
            if status is None or self._value(c, "状态") == status
        ]

    def page(self, page_id):
        self._sleep("page", page_id)
        return copy.deepcopy(self.cards[page_id])

    def body(self, page_id):
        self._sleep("body", page_id)
        return "基准测试正文内容"

    def list_comments(self, page_id):
        self._sleep("list_comments", page_id)
        return list(self.comments.get(page_id, ()))

    def comment_author_is_bot(self, comment):
        return False

    def update(self, page_id, *, status=None, run_id=None, summary=None):
        self._sleep("update", page_id)
        for key, val in (("状态", status), ("最近运行 ID", run_id), ("运行摘要", summary)):
            if val is not None:
                t = "status" if key == "状态" else "rich_text"
                self.cards[page_id]["properties"][key] = {
                    "type": t,
                    t: {"name": val} if t == "status" else self._rich(val),
                }

    def ensure_timeline_section(self, page_id, **kwargs):
        self._sleep("ensure_timeline_section", page_id)
        return f"sec-{page_id}"

    def append_timeline_entry(self, section_id, author, meta, text, operation, persist):
        self._sleep("append_timeline_entry", section_id)
        operation["entry_id"] = f"entry-{section_id}"
        operation["written"] = True
        persist()

    def post_comment(self, page_id, message, operation, persist, discussion_id=None, display_name=None):
        self._sleep("post_comment", page_id)
        self._seq += 1
        cid = f"c-{self._seq}"
        tid = discussion_id or f"t-{self._seq}"
        operation.update(comment_id=cid, remote_discussion_id=tid)
        persist()
        return cid, tid

    async def post_comment_async(self, *args, **kwargs):
        return await asyncio.to_thread(self.post_comment, *args, **kwargs)

    def sync_execution(self, source, run, persist):
        self._sleep("sync_execution", run["page_id"])
        op = run.setdefault("execution_record", {"source_id": source, "page_id": "rec-" + run["id"]})
        persist()
        return op["page_id"]

    def update_timings(self, page_id, stats):
        self._sleep("update_timings", page_id)


def _make_env(tmp_dir, projects):
    from notion_agent.config import initial, load, save
    from notion_agent.store import Store

    root = Path(tmp_dir)
    proj_cfg = {}
    for name in projects:
        d = root / name
        d.mkdir(exist_ok=True)
        proj_cfg[name] = {"path": str(d)}
    cfg_path = root / "config.toml"
    data = initial()
    data.update(machine_id="bench-machine", state_dir=str(root / "state"), execution_data_source_id="exec-ds")
    data["agents"]["Codex"]["command"] = "/usr/bin/true"
    data["projects"] = proj_cfg
    save(data, cfg_path)
    config = load(cfg_path)
    store = Store(config.state_dir)
    return config, store


async def _drain_worker(worker):
    jobs = [job for _, job in list(worker.jobs.values())]
    if jobs:
        await asyncio.gather(*jobs)
    if hasattr(worker, "wait_for_background_tasks"):
        await worker.wait_for_background_tasks()
    else:
        await worker.delivery.wait_for_notices()


async def bench_scenario_a():
    """Slow earlier card list_comments (1.0s) vs fast later comment card + fast todo card."""
    from notion_agent.notion import rich, value
    from notion_agent.worker import Worker

    with tempfile.TemporaryDirectory() as td:
        config, store = _make_env(td, ("p1", "p2", "p3"))
        try:
            c1 = _make_page(rich, "card-slow", "p1", status="草稿")
            c2 = _make_page(rich, "card-fast-comment", "p2", status="待我验收")
            c3 = _make_page(rich, "card-fast-todo", "p3", status="待办")
            trigger = {
                "id": "cm-1",
                "discussion_id": "d-1",
                "created_time": (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(),
                "created_by": {"id": "u1", "type": "person"},
                "rich_text": rich("@codex 立刻处理"),
            }
            notion = _BenchNotion(
                [c1, c2, c3],
                rich_fn=rich,
                value_fn=value,
                delays={("list_comments", "card-slow"): 1.0, "list_comments": 0.02, "page": 0.01, "body": 0.01, "update": 0.01},
                comments={"card-fast-comment": [trigger]},
            )
            started_at = {}
            t0 = time.monotonic()

            async def runner(cfg, run, st):
                started_at[run["page_id"]] = (time.monotonic() - t0) * 1000.0
                run.update(exit_code=0, protocol_success=True, session_id="s1",
                           answer='ok\n{"task_outcome":"ready_for_review","tests":"ok","limitations":""}')

            worker = Worker(config, notion, store, runner)
            await worker.scan(background=True)
            await _drain_worker(worker)
            return {
                "fast_comment_start_ms": round(started_at["card-fast-comment"], 1),
                "fast_todo_start_ms": round(started_at["card-fast-todo"], 1),
            }
        finally:
            store.db.close()


async def bench_scenario_b():
    """Slow delivery writeback retry (1.0s) vs runnable card start."""
    from notion_agent.notion import rich, value
    from notion_agent.worker import Worker

    with tempfile.TemporaryDirectory() as td:
        config, store = _make_env(td, ("p1", "p2"))
        try:
            c1 = _make_page(rich, "card-slow-deliver", "p1", status="执行中")
            c1["properties"]["最近运行 ID"] = {"type": "rich_text", "rich_text": rich("old-run")}
            c2 = _make_page(rich, "card-fast-todo", "p2", status="待办")
            run_dir = config.state_dir / "runs" / "old-run"
            run_dir.mkdir(parents=True, exist_ok=True)
            store.put({
                "id": "old-run", "page_id": "card-slow-deliver", "phase": "delivering",
                "agent": "Codex", "machine": "bench-machine", "primary": True, "updates_issue_status": True,
                "started_at": "2026-12-18T00:00:00+00:00", "ended_at": "2026-12-18T00:01:00+00:00",
                "run_dir": str(run_dir), "workspace": str(Path(td) / "p1"),
                "project_root": str((Path(td) / "p1").resolve()),
                "project_settings": {"path": str(Path(td) / "p1")},
                "snapshot": {"title": "慢回写", "project": "p1", "agent": "Codex"},
                "delivery_format": "page_timeline", "target_status": "待我验收",
                "timeline_answer": "结果", "timeline_meta": "2026-12-18 08:01 · 首轮交付",
                "reply_notice": "已写入。", "comment_operations": {},
            })
            notion = _BenchNotion(
                [c1, c2],
                rich_fn=rich,
                value_fn=value,
                delays={("append_timeline_entry", "sec-card-slow-deliver"): 1.0, "page": 0.01, "body": 0.01, "update": 0.01},
            )
            started_at = {}
            t0 = time.monotonic()

            async def runner(cfg, run, st):
                started_at[run["page_id"]] = (time.monotonic() - t0) * 1000.0
                run.update(exit_code=0, protocol_success=True, session_id="s2",
                           answer='ok\n{"task_outcome":"ready_for_review","tests":"ok","limitations":""}')

            worker = Worker(config, notion, store, runner)
            await worker.scan(background=True)
            await _drain_worker(worker)
            return {"fast_card_start_ms": round(started_at["card-fast-todo"], 1)}
        finally:
            store.db.close()


async def bench_scenario_c():
    """Claim-to-agent-start and finish-to-job-done under slow stats (0.8s) and slow notice (0.6s)."""
    from notion_agent.notion import rich, value
    from notion_agent.worker import Worker

    with tempfile.TemporaryDirectory() as td:
        config, store = _make_env(td, ("p1",))
        try:
            c1 = _make_page(rich, "card-1", "p1", status="待办")
            notion = _BenchNotion(
                [c1],
                rich_fn=rich,
                value_fn=value,
                delays={
                    "sync_execution": 0.8,
                    "update_timings": 0.4,
                    "post_comment": 0.6,
                    "page": 0.01,
                    "body": 0.01,
                    "update": 0.01,
                    "append_timeline_entry": 0.02,
                },
            )
            marks = {}
            orig_update = notion.update

            def wrapped_update(page_id, **kwargs):
                res = orig_update(page_id, **kwargs)
                if kwargs.get("status") == "执行中":
                    marks["claimed"] = time.monotonic()
                elif kwargs.get("status") == "待我验收":
                    marks["status_delivered"] = time.monotonic()
                return res

            notion.update = wrapped_update

            async def runner(cfg, run, st):
                marks["runner_started"] = time.monotonic()
                run.update(exit_code=0, protocol_success=True, session_id="s3",
                           answer='ok\n{"task_outcome":"ready_for_review","tests":"ok","limitations":""}')
                marks["runner_finished"] = time.monotonic()

            worker = Worker(config, notion, store, runner)
            await worker.scan(background=True)
            jobs = [job for _, job in list(worker.jobs.values())]
            await asyncio.gather(*jobs)
            marks["job_done"] = time.monotonic()
            await _drain_worker(worker)
            return {
                "claim_to_agent_start_ms": round((marks["runner_started"] - marks["claimed"]) * 1000.0, 1),
                "finish_to_job_done_ms": round((marks["job_done"] - marks["runner_finished"]) * 1000.0, 1),
            }
        finally:
            store.db.close()


async def bench_scenario_d():
    """Event loop max stall jitter while a card has a 0.6s slow body read."""
    from notion_agent.notion import rich, value
    from notion_agent.worker import Worker

    with tempfile.TemporaryDirectory() as td:
        config, store = _make_env(td, ("p1",))
        try:
            c1 = _make_page(rich, "card-slow-body", "p1", status="待办")
            notion = _BenchNotion([c1], rich_fn=rich, value_fn=value, delays={"body": 0.6})
            max_gap_ms = 0.0
            stop = asyncio.Event()

            async def heartbeat():
                nonlocal max_gap_ms
                prev = time.monotonic()
                while not stop.is_set():
                    await asyncio.sleep(0.02)
                    cur = time.monotonic()
                    gap = (cur - prev) * 1000.0
                    if gap > max_gap_ms:
                        max_gap_ms = gap
                    prev = cur

            async def runner(cfg, run, st):
                run.update(exit_code=0, protocol_success=True, session_id="s4",
                           answer='ok\n{"task_outcome":"ready_for_review","tests":"ok","limitations":""}')

            hb = asyncio.create_task(heartbeat())
            worker = Worker(config, notion, store, runner)
            await worker.scan(background=True)
            await asyncio.gather(*(job for _, job in list(worker.jobs.values())))
            stop.set()
            await hb
            await _drain_worker(worker)
            return {"max_event_loop_gap_ms": round(max_gap_ms, 1)}
        finally:
            store.db.close()


async def bench_scenario_e():
    """Slow historical card in reconcile_pending_cards (0.6s) + slow live-steer card (0.6s) vs query & runnable card start."""
    from notion_agent.notion import rich, value
    from notion_agent.worker import Worker

    with tempfile.TemporaryDirectory() as td:
        config, store = _make_env(td, ("p1", "p2", "p3"))
        try:
            c_hist = _make_page(rich, "card-hist-slow", "p1", status="待我验收")
            c_live = _make_page(rich, "card-live-slow", "p2", status="执行中")
            c_live["properties"]["最近运行 ID"] = {"type": "rich_text", "rich_text": rich("live-run")}
            c_ready = _make_page(rich, "card-ready-fast", "p3", status="待办")

            # Seed pending stats for historical card so reconcile_pending_cards must check it.
            store.put(
                {
                    "id": "hist-run", "page_id": "card-hist-slow", "phase": "complete",
                    "agent": "Codex", "machine": "bench-machine",
                    "started_at": "2026-12-18T00:00:00+00:00", "ended_at": "2026-12-18T00:01:00+00:00",
                    "snapshot": {"title": "历史卡", "project": "p1", "agent": "Codex"},
                    "project_settings": {"path": str(Path(td) / "p1")},
                },
                stats=[("timings", "card-hist-slow")],
            )

            marks = {}
            t0 = time.monotonic()

            def on_query():
                if "query_start_ms" not in marks:
                    marks["query_start_ms"] = (time.monotonic() - t0) * 1000.0

            notion = _BenchNotion(
                [c_hist, c_live, c_ready],
                rich_fn=rich,
                value_fn=value,
                delays={
                    ("page", "card-hist-slow"): 0.6,
                    ("list_comments", "card-live-slow"): 0.6,
                    "page": 0.01,
                    "body": 0.01,
                    "update": 0.01,
                    "list_comments": 0.01,
                },
                on_query=on_query,
            )

            live_gate = asyncio.Event()

            async def runner(cfg, run, st):
                marks["ready_card_start_ms"] = (time.monotonic() - t0) * 1000.0
                run.update(exit_code=0, protocol_success=True, session_id="s5",
                           answer='ok\n{"task_outcome":"ready_for_review","tests":"ok","limitations":""}')

            worker = Worker(config, notion, store, runner)
            # Attach an active live job on card-live-slow so scan_steers checks it.
            live_run = {
                "id": "live-run", "page_id": "card-live-slow", "phase": "running",
                "agent": "Codex", "machine": "bench-machine", "primary": True, "updates_issue_status": True,
                "started_at": "2026-12-18T00:00:00+00:00",
                "workspace": str(Path(td) / "p2"),
                "project_root": str((Path(td) / "p2").resolve()),
                "project_settings": {"path": str(Path(td) / "p2")},
                "snapshot": {"title": "运行中卡", "project": "p2", "agent": "Codex"},
            }
            store.put(live_run)
            live_job = asyncio.create_task(live_gate.wait())
            worker.jobs["live-run"] = (live_run, live_job)

            t0 = time.monotonic()
            try:
                await worker.scan(background=True)
            finally:
                live_gate.set()
                await live_job
                worker.jobs.pop("live-run", None)
                await _drain_worker(worker)
            return {
                "query_start_ms": round(marks["query_start_ms"], 1),
                "ready_card_start_ms": round(marks["ready_card_start_ms"], 1),
            }
        finally:
            store.db.close()


async def run_all():
    return {
        "scenario_a_slow_earlier_comment": await bench_scenario_a(),
        "scenario_b_slow_delivery_retry": await bench_scenario_b(),
        "scenario_c_slow_stats_and_notice": await bench_scenario_c(),
        "scenario_d_event_loop_jitter": await bench_scenario_d(),
        "scenario_e_slow_reconcile_and_steer": await bench_scenario_e(),
    }


async def emit_sanitized_logs():
    from notion_agent.notion import Notion
    from notion_agent.timing import timing_scope

    records = []

    class Collector(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    logger = logging.getLogger("notion_agent.timing")
    logger.setLevel(logging.INFO)
    handler = Collector()
    logger.addHandler(handler)
    try:
        # 1) Emit a real Notion.request timing line (with 429 Retry-After) using a synthetic token.
        client = Notion("synthetic_never_logged_token", "ds-demo", min_request_interval=0.005)
        tries = [0]

        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"results":[]}'

        def fake_open(req, timeout=None):
            tries[0] += 1
            time.sleep(0.015)
            if tries[0] == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", {"Retry-After": "0.02"}, io.BytesIO(b"")
                )
            return Resp()

        with patch("notion_agent.notion.urllib.request.urlopen", side_effect=fake_open):
            with timing_scope(scan_id="scan-demo01", page_id="card-fast-comment", run_id="run-demo01", phase="scan_comments"):
                client.request("GET", "comments?block_id=card-fast-comment&start_cursor=cursor_secret")

        # 2) Emit full pipeline timing logs from Scenario A.
        await bench_scenario_a()
    finally:
        logger.removeHandler(handler)
    for line in records:
        print(line)


def _run_subprocess_for_tree(tree_path: Path) -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(tree_path)
    env["BENCH_USE_PYTHONPATH_ONLY"] = "1"
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--json"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def compare_ref(ref: str):
    with tempfile.TemporaryDirectory() as td:
        base_dir = Path(td) / "base"
        base_dir.mkdir()
        archive = subprocess.check_output(["git", "archive", ref], cwd=str(REPO_ROOT))
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
            tar.extractall(base_dir, filter="data")
        before = _run_subprocess_for_tree(base_dir)
    after = _run_subprocess_for_tree(REPO_ROOT)

    print(f"Comparison: {ref} (before) vs current worktree (after)\n")
    print(f"| Scenario / Metric | Before ({ref}) | After (worktree) | Delta |")
    print("| --- | ---: | ---: | ---: |")
    for scenario, metrics in after.items():
        for metric, after_val in metrics.items():
            before_val = before.get(scenario, {}).get(metric)
            if before_val and before_val > 0:
                pct = ((after_val - before_val) / before_val) * 100.0
                delta = f"{pct:+.1f}%"
            else:
                delta = "n/a"
            print(f"| `{scenario}.{metric}` | {before_val} ms | {after_val} ms | {delta} |")
    print("\nRaw JSON:")
    print(json.dumps({"before": before, "after": after}, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description="Reproducible Notion Agent scheduler benchmark")
    parser.add_argument("--compare", metavar="GIT_REF", help="Compare a baseline git ref against current worktree")
    parser.add_argument("--json", action="store_true", help="Output raw JSON only")
    parser.add_argument("--logs", action="store_true", help="Emit sanitized structured timing log sample")
    args = parser.parse_args()

    if args.compare:
        compare_ref(args.compare)
        return

    _ensure_repo_on_path()
    if args.logs:
        asyncio.run(emit_sanitized_logs())
        return

    results = asyncio.run(run_all())
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
