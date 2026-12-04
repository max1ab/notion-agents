from __future__ import annotations

import json
import math


PROGRESS_MESSAGE = "notion_progress"
MAX_REPORT_SIZE = 4096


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
