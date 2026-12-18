"""Isolated display helpers for Harness board stage and issue workflow history."""
from __future__ import annotations

from datetime import datetime

from .progress import elapsed_seconds

FLOW_STAGE_PROPERTY = "流程阶段"
WORKFLOW_HISTORY_SECTION_TITLE = "流程历史"
WORKFLOW_WAITING_PREFIX = "当前等待  "

DEFAULT_RUN_NODE = "执行"
DEFAULT_MANUAL_NODE = "评论处理"
DEFAULT_WAIT_NODE = "等待人工验收"
DEFAULT_BLOCK_NODE = "等待人工处理"
MAX_NODE_CHARS = 80


def is_active_harness(flow) -> bool:
    return isinstance(flow, dict) and bool(flow.get("name")) and flow.get("name") != "关闭"


def _clean_node(text: str) -> str:
    return " ".join(text.split())[:MAX_NODE_CHARS]


def _state_node(state) -> str | None:
    if isinstance(state, dict):
        for key in ("node", "stage"):
            raw = state.get(key)
            if isinstance(raw, str) and raw.strip():
                return _clean_node(raw)
    return None


def _state_round(state) -> int | None:
    if isinstance(state, dict):
        raw = state.get("round")
        if type(raw) is int and raw >= 1:
            return raw
    return None


def _explicit_node(result: dict) -> str | None:
    raw = result.get("node")
    if isinstance(raw, str) and raw.strip():
        return _clean_node(raw)
    return None


def _explicit_round(result: dict) -> int | None:
    raw = result.get("round")
    if type(raw) is int and raw >= 1:
        return raw
    return None


def make_stage(node: str, *, round_number: int | None = None, agent: str | None = None) -> dict:
    return {"node": _clean_node(node), "round": round_number, "agent": agent}


def resolve_run_stage(result: dict, *, agent: str) -> dict:
    state = result.get("state")
    node = _explicit_node(result) or _state_node(state) or DEFAULT_RUN_NODE
    round_number = _explicit_round(result)
    if round_number is None:
        round_number = _state_round(state)
    return make_stage(node, round_number=round_number, agent=agent)


def resolve_manual_stage(result: dict, *, agent: str) -> dict:
    # ctx.manual() preserves the previous workflow state; never mistake prior wait/stage state for this reply's node.
    node = _explicit_node(result) or DEFAULT_MANUAL_NODE
    round_number = _explicit_round(result)
    return make_stage(node, round_number=round_number, agent=agent)


def resolve_wait_stage(result: dict) -> dict:
    state = result.get("state")
    node = _explicit_node(result) or _state_node(state) or DEFAULT_WAIT_NODE
    return make_stage(node)


def resolve_block_stage(result: dict) -> dict:
    state = result.get("state")
    node = _explicit_node(result) or _state_node(state) or DEFAULT_BLOCK_NODE
    return make_stage(node)


def resolve_next_run_stage(prior_flow: dict, *, agent: str) -> dict:
    stage = prior_flow.get("next_stage") if isinstance(prior_flow, dict) else None
    if isinstance(stage, dict) and isinstance(stage.get("node"), str) and stage["node"].strip():
        round_number = stage.get("round")
        if type(round_number) is not int or round_number < 1:
            round_number = None
        return make_stage(stage["node"], round_number=round_number, agent=agent)
    state = prior_flow.get("next") if isinstance(prior_flow, dict) else None
    return make_stage(_state_node(state) or DEFAULT_RUN_NODE, round_number=_state_round(state), agent=agent)


def resume_wait_stage(prior_flow) -> dict | None:
    if not isinstance(prior_flow, dict):
        return None
    if prior_flow.get("next_action") != "wait":
        return None
    stage = prior_flow.get("next_stage")
    if isinstance(stage, dict) and isinstance(stage.get("node"), str) and stage["node"].strip():
        return make_stage(stage["node"])
    return None


def resolve_stage_outcome(run: dict, *, succeeded: bool, action: str | None = None) -> str:
    if action == "error":
        return "异常"
    if not succeeded:
        return "失败"
    verdict = run.get("verdict") if isinstance(run.get("verdict"), dict) else {}
    if verdict.get("task_outcome") != "ready_for_review":
        return "需处理"
    decision = verdict.get("review")
    if decision == "approved":
        return "通过"
    if decision == "rejected":
        return "退回"
    if action == "block":
        return "暂停"
    return "完成"


def format_stage(stage: dict | None) -> str:
    if not isinstance(stage, dict):
        return ""
    node = stage.get("node")
    if not isinstance(node, str) or not node.strip():
        return ""
    label = _clean_node(node)
    round_number = stage.get("round")
    if type(round_number) is int and round_number >= 1:
        label = f"{label} #{round_number}"
    agent = stage.get("agent")
    if isinstance(agent, str) and agent.strip():
        return f"{label} · {agent.strip()}"
    return label


def _current_stage_for_run(run: dict) -> dict:
    flow = run.get("harness") or {}
    stage = flow.get("current_stage")
    if isinstance(stage, dict) and isinstance(stage.get("node"), str) and stage["node"].strip():
        return stage
    if flow.get("manual"):
        return make_stage(DEFAULT_MANUAL_NODE, agent=run.get("agent"))
    state = flow.get("state")
    return make_stage(_state_node(state) or DEFAULT_RUN_NODE, round_number=_state_round(state), agent=run.get("agent"))


def _legacy_outcome_for_run(run: dict) -> str:
    flow = run.get("harness") or {}
    if isinstance(flow.get("stage_outcome"), str) and flow["stage_outcome"].strip():
        return flow["stage_outcome"].strip()
    if run.get("failure") or run.get("error") or run.get("exit_code") not in (None, 0) or run.get("protocol_success") is False:
        return "失败"
    verdict = run.get("verdict") if isinstance(run.get("verdict"), dict) else {}
    if verdict.get("task_outcome") != "ready_for_review":
        return "需处理"
    if verdict.get("review") == "approved":
        return "通过"
    if verdict.get("review") == "rejected":
        return "退回"
    if run.get("target_status") == "需处理":
        return "暂停"
    return "完成"


def _action_stopped(run: dict) -> bool:
    actions = run.get("actions") or ()
    return any(isinstance(action, dict) and "stopped" in action for action in actions)


def claim_flow_stage(run: dict) -> str | None:
    flow = run.get("harness")
    if not is_active_harness(flow):
        return None
    return format_stage(_current_stage_for_run(run)) or None


def delivery_flow_stage(run: dict) -> str | None:
    flow = run.get("harness")
    if not is_active_harness(flow):
        return None
    if _action_stopped(run):
        return DEFAULT_BLOCK_NODE
    next_action = flow.get("next_action")
    if next_action == "failed":
        current = format_stage(_current_stage_for_run(run))
        return f"{current}（失败）" if current else DEFAULT_BLOCK_NODE
    if next_action == "needs_attention":
        current = format_stage(_current_stage_for_run(run))
        return f"{current}（需处理）" if current else DEFAULT_BLOCK_NODE
    if isinstance(flow.get("next_stage"), dict):
        formatted = format_stage(flow["next_stage"])
        if formatted:
            return formatted
    if run.get("target_status") == "待我验收":
        return DEFAULT_WAIT_NODE
    if run.get("target_status") == "需处理":
        outcome = _legacy_outcome_for_run(run)
        if outcome in ("失败", "需处理"):
            current = format_stage(_current_stage_for_run(run))
            return f"{current}（{outcome}）" if current else DEFAULT_BLOCK_NODE
        return DEFAULT_BLOCK_NODE
    return format_stage(_current_stage_for_run(run)) or None


def stopped_flow_stage(run: dict) -> str | None:
    if not is_active_harness(run.get("harness")):
        return None
    return DEFAULT_BLOCK_NODE


def format_history_time(iso_text) -> str:
    if not iso_text:
        return "--:--"
    try:
        dt = datetime.fromisoformat(str(iso_text).replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%H:%M")
    except ValueError:
        text = str(iso_text)
        return text[11:16] if len(text) >= 16 else "--:--"


def format_stage_duration(started_at, ended_at) -> str:
    seconds = elapsed_seconds(started_at, ended_at)
    if seconds is None:
        return ""
    if seconds < 1:
        return "<1s"
    rounded_seconds = int(round(seconds))
    if rounded_seconds < 60:
        return f"{rounded_seconds}s"
    total_minutes = int(round(seconds / 60))
    if total_minutes < 60:
        return f"{total_minutes}m"
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours}h{minutes}m" if minutes else f"{hours}h"


def _waiting_label_for_run(run: dict) -> str:
    flow = run.get("harness") or {}
    if _action_stopped(run):
        return DEFAULT_BLOCK_NODE
    if isinstance(flow.get("next_stage"), dict):
        formatted = format_stage(flow["next_stage"])
        if formatted:
            return formatted
    if run.get("target_status") == "待我验收":
        return DEFAULT_WAIT_NODE
    if run.get("target_status") == "需处理":
        return DEFAULT_BLOCK_NODE
    return ""


def waiting_line_for_run(run: dict) -> str:
    waiting = _waiting_label_for_run(run)
    return f"{WORKFLOW_WAITING_PREFIX}{waiting}" if waiting else ""


def _is_sealed_history_run(run: dict) -> bool:
    flow = run.get("harness")
    if not is_active_harness(flow):
        return False
    return bool(run.get("ended_at") and (run.get("target_status") or flow.get("stage_outcome")))


def format_history_entry(run: dict) -> str:
    started = format_history_time(run.get("started_at"))
    outcome = _legacy_outcome_for_run(run)
    stage_text = format_stage(_current_stage_for_run(run)) or DEFAULT_RUN_NODE
    duration = format_stage_duration(run.get("started_at"), run.get("ended_at"))
    detail = f"{stage_text} · {duration}" if duration else stage_text
    return f"{started}  {outcome}  {detail}"


def sync_run_workflow_history(notion, store, run: dict) -> bool:
    """Idempotently append this run's stage line and update the trailing waiting line."""
    if not _is_sealed_history_run(run):
        return False
    sync_fn = getattr(notion, "sync_workflow_history_entry", None)
    if not callable(sync_fn):
        return False
    entry_line = format_history_entry(run)
    waiting_line = waiting_line_for_run(run)
    operation = run.setdefault("workflow_history_delivery", {})
    if operation.get("entry_written") and operation.get("waiting_text") == waiting_line:
        return False
    sync_fn(run["page_id"], entry_line, waiting_line, operation, lambda: store.put(run))
    return True
