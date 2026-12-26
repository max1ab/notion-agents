from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
from threading import RLock


@contextmanager
def machine_lock(config):
    identity = hashlib.sha256((config.data_source_id + ":" + config.machine_id).encode()).hexdigest()
    lock_dir = Path("/tmp") / f"notion-agent-{os.getuid()}" / identity
    with instance_lock(lock_dir), instance_lock(config.state_dir):
        yield


@contextmanager
def instance_lock(state_dir: Path):
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state_dir / "worker.lock").open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("此 state_dir 已有 worker 运行") from None
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        yield


def updates_issue_status(run):
    # Existing auxiliary runs never claimed the card's status or run ID.
    return run.get("updates_issue_status", run.get("primary", True))


def run_triggers(run):
    if not run.get("trigger"):
        return []
    return [run["trigger"], *run.get("supplements", ())]


def recorded_triggers(run):
    return [*run_triggers(run), *run.get("consumed_triggers", ())]


class Store:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = RLock()
        self._runs_dir = directory / "runs"
        self.db = sqlite3.connect(directory / "runs.sqlite3", check_same_thread=False)
        with self._lock:
            self.db.execute("PRAGMA busy_timeout=5000")
            self.db.execute("PRAGMA journal_mode=DELETE")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, page_id TEXT, phase TEXT, data TEXT)")
            self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS active_page ON runs(page_id) WHERE phase != 'complete'")
            self.db.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT)")
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('comments_since', ?)",
                            (datetime.now(timezone.utc).isoformat(),))
            self.db.execute("CREATE TABLE IF NOT EXISTS comment_triggers (page_id TEXT, comment_id TEXT, agent TEXT, run_id TEXT, PRIMARY KEY(page_id, comment_id, agent))")
            self.db.execute("CREATE TABLE IF NOT EXISTS comment_steers (page_id TEXT, comment_id TEXT, agent TEXT, "
                            "run_id TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(page_id, comment_id, agent))")
            fresh = not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stats_outbox'").fetchone()
            # Timeline rows and timing fields retry here, decoupled from task delivery.
            self.db.execute("CREATE TABLE IF NOT EXISTS stats_outbox (channel TEXT, key TEXT, page_id TEXT, run_id TEXT, "
                            "attempts INTEGER NOT NULL DEFAULT 0, next_at TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', "
                            "PRIMARY KEY(channel, key))")
            if fresh:
                # Older versions synced timelines inside delivery; keep unfinished runs retriable.
                self.db.execute("INSERT OR IGNORE INTO stats_outbox (channel, key, page_id, run_id) "
                                "SELECT 'execution', id, page_id, id FROM runs WHERE phase != 'complete'")
            self.db.execute("CREATE TABLE IF NOT EXISTS claim_notice_outbox (run_id TEXT PRIMARY KEY, next_at TEXT NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS reply_notice_outbox (run_id TEXT PRIMARY KEY, next_at TEXT NOT NULL)")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS image_cache_blobs ("
                "sha256 TEXT PRIMARY KEY, media_type TEXT NOT NULL, ext TEXT NOT NULL, "
                "size INTEGER NOT NULL, last_used_at TEXT NOT NULL)"
            )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS image_cache_blocks ("
                "block_id TEXT PRIMARY KEY, last_edited_time TEXT NOT NULL, "
                "sha256 TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS network_retries ("
                "scope TEXT NOT NULL, target_id TEXT NOT NULL, stage TEXT NOT NULL, "
                "attempts INTEGER NOT NULL DEFAULT 0, first_failed_at TEXT NOT NULL, "
                "last_failed_at TEXT NOT NULL, last_error TEXT NOT NULL DEFAULT '', "
                "data TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(scope, target_id))"
            )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS card_comment_state ("
                "page_id TEXT PRIMARY KEY, is_closed INTEGER NOT NULL DEFAULT 0, "
                "closed_seen_at TEXT NOT NULL DEFAULT '', closed_edited_at TEXT NOT NULL DEFAULT '', "
                "comment_cutoff TEXT NOT NULL DEFAULT '')"
            )
            self.db.commit()

    def close(self):
        with self._lock:
            self.db.close()

    @property
    def comments_since(self):
        with self._lock:
            return self.db.execute("SELECT value FROM metadata WHERE key='comments_since'").fetchone()[0]

    def metadata(self, key):
        with self._lock:
            row = self.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def save_metadata(self, key, data):
        with self._lock, self.db:
            self.db.execute("INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, json.dumps(data, ensure_ascii=False)))

    def triggered(self, page_id, comment_id, agent):
        with self._lock:
            return self.db.execute("SELECT 1 FROM comment_triggers WHERE page_id=? AND comment_id=? AND agent=?",
                                   (page_id, comment_id, agent)).fetchone() is not None

    @staticmethod
    def _later_iso(first: str, second: str) -> str:
        if not first:
            return second
        if not second:
            return first
        try:
            first_dt = datetime.fromisoformat(first.replace("Z", "+00:00"))
            second_dt = datetime.fromisoformat(second.replace("Z", "+00:00"))
            return first if first_dt >= second_dt else second
        except (AttributeError, TypeError, ValueError):
            return max(first, second)

    def card_comment_state(self, page_id: str):
        with self._lock:
            row = self.db.execute(
                "SELECT is_closed, closed_seen_at, closed_edited_at, comment_cutoff "
                "FROM card_comment_state WHERE page_id=?",
                (page_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "is_closed": bool(row[0]),
                "closed_seen_at": row[1],
                "closed_edited_at": row[2],
                "comment_cutoff": row[3],
            }

    def is_card_closed(self, page_id: str) -> bool:
        state = self.card_comment_state(page_id)
        return bool(state and state["is_closed"])

    def mark_card_closed(self, page_id: str, seen_at: str, edited_at: str = ""):
        with self._lock, self.db:
            existing = self.card_comment_state(page_id)
            cutoff = existing["comment_cutoff"] if existing else ""
            latest_seen = self._later_iso(existing["closed_seen_at"], seen_at) if existing and existing["is_closed"] else seen_at
            self.db.execute(
                "INSERT INTO card_comment_state VALUES (?, 1, ?, ?, ?) "
                "ON CONFLICT(page_id) DO UPDATE SET is_closed=1, closed_seen_at=excluded.closed_seen_at, "
                "closed_edited_at=excluded.closed_edited_at, comment_cutoff=excluded.comment_cutoff",
                (page_id, latest_seen, edited_at or "", cutoff),
            )

    def mark_card_reopened(self, page_id: str, cutoff: str):
        with self._lock, self.db:
            existing = self.card_comment_state(page_id)
            merged_cutoff = self._later_iso(existing["comment_cutoff"], cutoff) if existing else cutoff
            seen_at = existing["closed_seen_at"] if existing else ""
            edited_at = existing["closed_edited_at"] if existing else ""
            self.db.execute(
                "INSERT INTO card_comment_state VALUES (?, 0, ?, ?, ?) "
                "ON CONFLICT(page_id) DO UPDATE SET is_closed=0, comment_cutoff=excluded.comment_cutoff",
                (page_id, seen_at, edited_at, merged_cutoff),
            )

    def steers(self, page_id=None, *, outstanding=False):
        with self._lock:
            query = "SELECT status, data FROM comment_steers"
            conditions, args = [], []
            if page_id is not None:
                conditions.append("page_id=?")
                args.append(page_id)
            if outstanding:
                conditions.append("json_extract(data, '$.notice.comment_id') IS NULL")
                conditions.append("json_extract(data, '$.notice.suppressed') IS NULL")
            where = " WHERE " + " AND ".join(conditions) if conditions else ""
            rows = self.db.execute(query + where + " ORDER BY rowid", args).fetchall()
            return [dict(json.loads(data), status=status) for status, data in rows]

    def put_steer(self, item):
        with self._lock, self.db:
            self.db.execute("INSERT OR IGNORE INTO comment_steers VALUES (?,?,?,?,?,?)",
                            (item["page_id"], item["comment"]["id"], item["agent"], item["run_id"], item["status"],
                             json.dumps(item, ensure_ascii=False)))

    def steer_status(self, item, status, request_id=None):
        item["status"] = status
        with self._lock, self.db:
            self.db.execute("UPDATE comment_steers SET status=?, data=CASE WHEN ? IS NULL THEN data "
                            "ELSE json_set(data, '$.request_id', ?) END WHERE page_id=? AND comment_id=? AND agent=?",
                            (status, request_id, request_id, item["page_id"], item["comment"]["id"], item["agent"]))

    def steer_notice(self, item, operation):
        with self._lock, self.db:
            self.db.execute("UPDATE comment_steers SET data=json_set(data, '$.notice', json(?)) "
                            "WHERE page_id=? AND comment_id=? AND agent=?",
                            (json.dumps(operation, ensure_ascii=False), item["page_id"], item["comment"]["id"], item["agent"]))

    def history(self, page_id):
        with self._lock:
            rows = self.db.execute("SELECT data FROM runs WHERE page_id=? ORDER BY rowid", (page_id,)).fetchall()
            return [json.loads(row[0]) for row in rows]

    def latest_status_run(self, page_id):
        with self._lock:
            return next((run for run in reversed(self.history(page_id)) if updates_issue_status(run)), None)

    def timing_stats(self, page_id):
        with self._lock:
            measurements = []
            for run in self.history(page_id):
                try:
                    start = datetime.fromisoformat(run["started_at"].replace("Z", "+00:00"))
                    end = datetime.fromisoformat(run["ended_at"].replace("Z", "+00:00"))
                    if start.tzinfo is None or end.tzinfo is None:
                        continue
                    seconds = (end - start).total_seconds()
                except (KeyError, TypeError, ValueError):
                    continue
                if seconds >= 0:
                    measurements.append((end, seconds))
            if not measurements:
                return None
            return {"latest_seconds": round(max(measurements, key=lambda m: m[0])[1], 3),
                    "total_seconds": round(math.fsum(m[1] for m in measurements), 3),
                    "execution_count": len(measurements)}

    def sent_comment_ids(self, page_id):
        with self._lock:
            operations = [op for run in self.history(page_id)
                          for op in run.get("comment_operations", {}).values()]
            meta_rows = self.db.execute(
                "SELECT value FROM metadata WHERE key LIKE ?", ("comment-problem:" + page_id + ":%",)).fetchall()
            operations.extend(json.loads(row[0]) for row in meta_rows)
            operations.extend(item.get("notice", {}) for item in self.steers(page_id))
            return {op["comment_id"] for op in operations if op.get("comment_id")}

    def put(self, run, stats=(), *, claim_notice=False, reply_notice=False):
        with self._lock, self.db:
            # Only persist_execution_record advances the receipt; run snapshots may be stale.
            previous = self.get(run["id"])
            if previous and "execution_record" in previous:
                run = {**run, "execution_record": previous["execution_record"]}
            for trigger in recorded_triggers(run):
                self.db.execute("INSERT OR IGNORE INTO comment_triggers VALUES (?,?,?,?)",
                                (run["page_id"], trigger["id"], run["agent"], run["id"]))
                self.db.execute("UPDATE comment_steers SET status='claimed' WHERE page_id=? AND comment_id=? AND agent=? AND status='followup'",
                                (run["page_id"], trigger["id"], run["agent"]))
            self.db.execute("INSERT INTO runs VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET phase=excluded.phase, data=excluded.data",
                            (run["id"], run["page_id"], run["phase"], json.dumps(run, ensure_ascii=False)))
            if claim_notice:
                self.db.execute("INSERT OR IGNORE INTO claim_notice_outbox VALUES (?, '')", (run["id"],))
            if reply_notice:
                self.db.execute("INSERT OR IGNORE INTO reply_notice_outbox VALUES (?, '')", (run["id"],))
            # Queue statistics in the same transaction as the run state they describe.
            for channel, key in stats:
                self.db.execute("INSERT INTO stats_outbox (channel, key, page_id, run_id) VALUES (?,?,?,?) "
                                "ON CONFLICT(channel, key) DO UPDATE SET page_id=excluded.page_id, run_id=excluded.run_id, next_at=''",
                                (channel, key, run["page_id"], run["id"]))

    def rollback_claim(self, run):
        """Remove a local claim whose Notion receipt was verified absent."""
        run_id = run["id"]
        with self._lock, self.db:
            if not self.db.execute("DELETE FROM runs WHERE id=? AND phase='claimed'", (run_id,)).rowcount:
                return
            self.db.execute("DELETE FROM comment_triggers WHERE run_id=?", (run_id,))
            for trigger in recorded_triggers(run):
                self.db.execute(
                    "UPDATE comment_steers SET status='followup' "
                    "WHERE page_id=? AND comment_id=? AND agent=? AND status='claimed'",
                    (run["page_id"], trigger["id"], run["agent"]),
                )
        if path := run.get("run_dir"):
            run_dir = Path(path).resolve()
            if run_dir.parent == self._runs_dir.resolve() and run_dir.name == run_id:
                shutil.rmtree(path, ignore_errors=True)

    def persist_execution_record(self, run_id, execution_record):
        """Persist execution-record metadata without replacing concurrent run state."""
        with self._lock, self.db:
            self.db.execute(
                "UPDATE runs SET data=json_set(data, '$.execution_record', json(?)) WHERE id=?",
                (json.dumps(execution_record, ensure_ascii=False), run_id),
            )

    def claim_notice_run_ids(self):
        with self._lock:
            return [row[0] for row in self.db.execute("SELECT run_id FROM claim_notice_outbox ORDER BY rowid").fetchall()]

    def reply_notice_run_ids(self):
        with self._lock:
            return [row[0] for row in self.db.execute("SELECT run_id FROM reply_notice_outbox ORDER BY rowid").fetchall()]

    def claim_notices_due(self, current):
        with self._lock:
            return [row[0] for row in self.db.execute("SELECT run_id FROM claim_notice_outbox WHERE next_at <= ? ORDER BY rowid",
                                                      (current,)).fetchall()]

    def clear_card_background(self, page_id: str, reason: str = ""):
        with self._lock, self.db:
            self.db.execute("DELETE FROM stats_outbox WHERE page_id=?", (page_id,))
            self.db.execute(
                "DELETE FROM claim_notice_outbox WHERE run_id IN (SELECT id FROM runs WHERE page_id=?)",
                (page_id,),
            )
            self.db.execute(
                "DELETE FROM reply_notice_outbox WHERE run_id IN (SELECT id FROM runs WHERE page_id=?)",
                (page_id,),
            )
            self.db.execute("DELETE FROM network_retries WHERE scope='card' AND target_id=?", (page_id,))
            self.db.execute(
                "UPDATE comment_steers SET data=json_set(data, '$.notice.suppressed', json('true'), "
                "'$.notice.stopped_reason', ?) WHERE page_id=? AND json_extract(data, '$.notice.comment_id') IS NULL",
                (reason, page_id),
            )
            self.db.execute(
                "UPDATE comment_steers SET status='closed' WHERE page_id=? AND status IN ('pending', 'followup')",
                (page_id,),
            )

    def defer_claim_notice(self, run_id, next_at):
        with self._lock, self.db:
            self.db.execute("INSERT INTO claim_notice_outbox VALUES (?, ?) ON CONFLICT(run_id) DO UPDATE SET next_at=excluded.next_at",
                            (run_id, next_at))

    def claim_notice_done(self, run_id):
        with self._lock, self.db:
            self.db.execute("DELETE FROM claim_notice_outbox WHERE run_id=?", (run_id,))

    def reply_notices_due(self, current):
        with self._lock:
            return [row[0] for row in self.db.execute("SELECT run_id FROM reply_notice_outbox WHERE next_at <= ? ORDER BY rowid",
                                                      (current,)).fetchall()]

    def defer_reply_notice(self, run_id, next_at):
        with self._lock, self.db:
            self.db.execute("INSERT INTO reply_notice_outbox VALUES (?, ?) ON CONFLICT(run_id) DO UPDATE SET next_at=excluded.next_at",
                            (run_id, next_at))

    def reply_notice_done(self, run_id):
        with self._lock, self.db:
            self.db.execute("DELETE FROM reply_notice_outbox WHERE run_id=?", (run_id,))

    def pending_stats(self):
        with self._lock:
            columns = ("channel", "key", "page_id", "run_id", "attempts", "next_at", "error")
            rows = self.db.execute("SELECT " + ", ".join(columns) + " FROM stats_outbox ORDER BY rowid").fetchall()
            return [dict(zip(columns, row)) for row in rows]

    def stats_failed(self, item, error, next_at):
        with self._lock, self.db:
            self.db.execute("UPDATE stats_outbox SET attempts=attempts+1, error=?, next_at=? WHERE channel=? AND key=?",
                            (error, next_at, item["channel"], item["key"]))

    def stats_done(self, item):
        with self._lock, self.db:
            self.db.execute("DELETE FROM stats_outbox WHERE channel=? AND key=?", (item["channel"], item["key"]))

    def get(self, run_id):
        with self._lock:
            row = self.db.execute("SELECT data FROM runs WHERE id=?", (run_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def latest(self, page_id):
        with self._lock:
            row = self.db.execute("SELECT data FROM runs WHERE page_id=? ORDER BY rowid DESC LIMIT 1", (page_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def all(self, active=False):
        with self._lock:
            sql = "SELECT data FROM runs" + (" WHERE phase != 'complete'" if active else "") + " ORDER BY rowid"
            rows = self.db.execute(sql).fetchall()
            return [json.loads(row[0]) for row in rows]

    def image_block_hit(self, block_id: str, last_edited_time: str):
        with self._lock:
            row = self.db.execute(
                "SELECT b.sha256, b.media_type, b.ext, b.size, b.last_used_at "
                "FROM image_cache_blocks m JOIN image_cache_blobs b ON m.sha256 = b.sha256 "
                "WHERE m.block_id=? AND m.last_edited_time=?",
                (block_id, last_edited_time),
            ).fetchone()
            if not row:
                return None
            return dict(zip(("sha256", "media_type", "ext", "size", "last_used_at"), row))

    def touch_image_blob(self, sha256: str, used_at: str):
        with self._lock, self.db:
            self.db.execute("UPDATE image_cache_blobs SET last_used_at=? WHERE sha256=?", (used_at, sha256))

    def record_image_cache(self, block_id: str, last_edited_time: str, sha256: str,
                           media_type: str, ext: str, size: int, used_at: str):
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO image_cache_blobs VALUES (?,?,?,?,?) "
                "ON CONFLICT(sha256) DO UPDATE SET media_type=excluded.media_type, "
                "ext=excluded.ext, size=excluded.size, last_used_at=excluded.last_used_at",
                (sha256, media_type, ext, size, used_at),
            )
            if block_id and last_edited_time:
                self.db.execute(
                    "INSERT INTO image_cache_blocks VALUES (?,?,?,?) "
                    "ON CONFLICT(block_id) DO UPDATE SET last_edited_time=excluded.last_edited_time, "
                    "sha256=excluded.sha256, updated_at=excluded.updated_at",
                    (block_id, last_edited_time, sha256, used_at),
                )

    def all_image_blobs(self):
        with self._lock:
            columns = ("sha256", "media_type", "ext", "size", "last_used_at")
            rows = self.db.execute(
                "SELECT sha256, media_type, ext, size, last_used_at FROM image_cache_blobs"
            ).fetchall()
            return [dict(zip(columns, row)) for row in rows]

    def delete_image_blob(self, sha256: str):
        with self._lock, self.db:
            self.db.execute("DELETE FROM image_cache_blocks WHERE sha256=?", (sha256,))
            self.db.execute("DELETE FROM image_cache_blobs WHERE sha256=?", (sha256,))

    def record_network_retry(self, scope: str, target_id: str, stage: str, error: str, failed_at: str, *,
                             data=None, reset_if_inactive: bool = False):
        def earlier_iso(first, second):
            try:
                first_dt = datetime.fromisoformat(first.replace("Z", "+00:00"))
                second_dt = datetime.fromisoformat(second.replace("Z", "+00:00"))
                return first if first_dt <= second_dt else second
            except (AttributeError, TypeError, ValueError):
                return first or second

        with self._lock, self.db:
            row = self.db.execute(
                "SELECT attempts, first_failed_at, data FROM network_retries WHERE scope=? AND target_id=?",
                (scope, target_id),
            ).fetchone()
            existing_data = json.loads(row[2]) if row else {}
            if row and (not reset_if_inactive or existing_data.get("active", True)):
                attempts = row[0] + 1
                first_failed_at = row[1]
            else:
                attempts = 1
                first_failed_at = failed_at
                existing_data = {}
            incoming = dict(data or {})
            merged = {**existing_data, **incoming}
            if existing_data.get("known_pending"):
                merged["known_pending"] = True
                if not incoming.get("known_pending") and existing_data.get("source"):
                    merged["source"] = existing_data["source"]
            old_trigger = existing_data.get("trigger_created_at")
            new_trigger = incoming.get("trigger_created_at")
            if old_trigger and new_trigger:
                merged["trigger_created_at"] = earlier_iso(old_trigger, new_trigger)
            elif old_trigger:
                merged["trigger_created_at"] = old_trigger
            self.db.execute(
                "INSERT INTO network_retries VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(scope, target_id) DO UPDATE SET stage=excluded.stage, attempts=excluded.attempts, "
                "first_failed_at=excluded.first_failed_at, last_failed_at=excluded.last_failed_at, "
                "last_error=excluded.last_error, data=excluded.data",
                (scope, target_id, stage, attempts, first_failed_at, failed_at, error,
                 json.dumps(merged, ensure_ascii=False)),
            )
            return {
                "scope": scope, "target_id": target_id, "stage": stage, "attempts": attempts,
                "first_failed_at": first_failed_at, "last_failed_at": failed_at,
                "last_error": error, "data": merged,
            }

    def update_network_retry_data(self, scope: str, target_id: str, **updates):
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT data FROM network_retries WHERE scope=? AND target_id=?",
                (scope, target_id),
            ).fetchone()
            if not row:
                return
            merged = {**json.loads(row[0]), **updates}
            self.db.execute(
                "UPDATE network_retries SET data=? WHERE scope=? AND target_id=?",
                (json.dumps(merged, ensure_ascii=False), scope, target_id),
            )

    def recover_network_retry(self, scope: str, target_id: str, recovered_at: str):
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT data FROM network_retries WHERE scope=? AND target_id=?",
                (scope, target_id),
            ).fetchone()
            if not row:
                return
            data = json.loads(row[0])
            if not data.get("active", True):
                return
            data["active"] = False
            data["recovered_at"] = recovered_at
            self.db.execute(
                "UPDATE network_retries SET data=? WHERE scope=? AND target_id=?",
                (json.dumps(data, ensure_ascii=False), scope, target_id),
            )

    def clear_network_retry(self, scope: str, target_id: str):
        with self._lock, self.db:
            self.db.execute("DELETE FROM network_retries WHERE scope=? AND target_id=?", (scope, target_id))

    def get_network_retry(self, scope: str, target_id: str):
        with self._lock:
            columns = ("scope", "target_id", "stage", "attempts", "first_failed_at", "last_failed_at", "last_error", "data")
            row = self.db.execute(
                "SELECT " + ", ".join(columns) + " FROM network_retries WHERE scope=? AND target_id=?",
                (scope, target_id),
            ).fetchone()
            if not row:
                return None
            item = dict(zip(columns, row))
            item["data"] = json.loads(item["data"])
            return item

    def network_retries(self, scope=None, *, active_only: bool = False):
        with self._lock:
            columns = ("scope", "target_id", "stage", "attempts", "first_failed_at", "last_failed_at", "last_error", "data")
            sql = "SELECT " + ", ".join(columns) + " FROM network_retries"
            args = []
            if scope is not None:
                sql += " WHERE scope=?"
                args.append(scope)
            sql += " ORDER BY rowid"
            items = []
            for row in self.db.execute(sql, args).fetchall():
                item = dict(zip(columns, row))
                item["data"] = json.loads(item["data"])
                if active_only and not item["data"].get("active", True):
                    continue
                items.append(item)
            return items
