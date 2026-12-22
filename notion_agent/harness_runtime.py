"""Trusted Python policies. Only the worker can enqueue an action or update Notion."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

from .config import AGENT_NAMES
from .harness_display import (
    DEFAULT_BLOCK_NODE,
    DEFAULT_WAIT_NODE,
    is_active_harness,
    make_stage,
    resolve_block_stage,
    resolve_manual_stage,
    resolve_next_run_stage,
    resolve_run_stage,
    resolve_stage_outcome,
    resolve_wait_stage,
    resume_wait_stage,
)
from .harnesses.single import delegation_request
from .notion import text_of

CUSTOM = Path(".notion-agent/harness.py")


def trust_file(config, root, code):
    digest = hashlib.sha256(str(root).encode() + b"\0" + code.encode()).hexdigest()
    return config.state_dir / "trusted-harnesses" / digest


def trust(config, project):
    root = project.expanduser().resolve()
    code = (root / CUSTOM).read_text(encoding="utf-8")
    try:
        compile(code, str(root / CUSTOM), "exec")
    except SyntaxError as exc:
        raise ValueError(f"Harness 语法错误，第 {exc.lineno} 行") from exc
    stamp = trust_file(config, root, code)
    stamp.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp.touch(mode=0o600)


def policy(config, root, selection):
    if selection == "关闭":
        return {"name": "关闭", "version": "off"}, None
    if selection not in (None, "single", "review", "scaffold"):
        raise ValueError("未知的 Harness 选项")
    root = Path(root).resolve()
    path = root / CUSTOM
    try:
        try:
            code = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if path.is_symlink():
                raise ValueError("自定义 Harness 链接已失效")
            if selection in (None, "single"):
                return None, None
            name = selection
            code = (Path(__file__).parent / "harnesses" / f"{name}.py").read_text(encoding="utf-8")
        else:
            name = "custom"
            if not trust_file(config, root, code).is_file():
                raise ValueError("自定义 Harness 尚未信任或已修改，请检查脚本后在执行机运行 trust-harness")
    except (OSError, UnicodeError) as exc:
        raise ValueError("无法读取 Harness 脚本") from exc
    return {"name": name, "version": hashlib.sha256(code.encode()).hexdigest()}, code


def invoke(code, event):
    try:
        process = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve().with_name("_harness_host.py"))],
            input=json.dumps([code, event]).encode(), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env={}, timeout=2, check=True,
        )
        result = json.loads(process.stdout)
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError) as exc:
        raise ValueError("Harness 执行失败、超时或返回无效 JSON") from exc
    if not isinstance(result, dict):
        raise ValueError("Harness 必须返回一个动作")
    if not isinstance(result.get("system_prompt", ""), str):
        raise ValueError("Harness system_prompt 必须是字符串")
    return result


def same_policy(spec, prior):
    return bool(spec and prior and spec["name"] == prior["name"] and spec["version"] == prior["version"])


def prepare(config, root, agent, previous, *, automatic, issue, trigger, notion):
    selection = config.projects[issue["project"]].get("harness")
    spec, code = policy(config, root, selection)
    prior = previous.get("harness")
    if automatic:
        if not prior and not spec:
            return None
        if not same_policy(spec, prior):
            raise ValueError("Harness 已变更，请人工重新派单")
        return {**spec, "state": prior["next"], "prompt": automatic["task"],
                "system_prompt": prior.get("next_system_prompt", ""),
                "step": prior["step"] + 1, "counts": prior["counts"],
                "current_stage": resolve_next_run_stage(prior, agent=agent)}
    if not spec:
        return None
    if not code:
        return {**spec, "manual": True, "state": {}, "prompt": "仅执行本轮要求，不要转派。"}
    state = prior.get("next", {}) if same_policy(spec, prior) else {}
    comment = text_of(trigger.get("rich_text", [])) if trigger else None
    human = bool(trigger and trigger.get("created_by", {}).get("id") and not notion.comment_author_is_bot(trigger))
    result = invoke(code, {"event": "comment.received" if trigger else "issue.created",
                           "agent": agent, "issue": issue, "comment": comment, "human": human,
                           "state": state, "round": 1})
    if result.get("action") == "block":
        raise ValueError(str(result.get("summary") or "Harness 拒绝接单")[:200])
    if (result.get("action") not in ("run", "manual") or not isinstance(result.get("state"), dict)
            or not isinstance(result.get("prompt"), str) or not result["prompt"].strip()):
        raise ValueError("Harness 接单需要返回 ctx.run 或 ctx.manual")
    if result.get("agent") != agent:
        raise ValueError(f"Harness 本轮需要由 {result.get('agent')} 接单，请核对执行人或点名")
    manual = result["action"] == "manual"
    current_stage = resolve_manual_stage(result, agent=agent) if manual else resolve_run_stage(result, agent=agent)
    flow = {**spec, "state": result["state"], "prompt": result["prompt"], "step": 0,
            "system_prompt": result.get("system_prompt", ""),
            "counts": {}, "manual": manual, "current_stage": current_stage}
    if manual and same_policy(spec, prior):
        if preserved_wait := resume_wait_stage(prior):
            flow["resume_wait_stage"] = preserved_wait
    return flow


def complete(config, run, reply, *, succeeded):
    flow = run.get("harness")
    verdict = run["verdict"]
    valid = succeeded and verdict is not None
    if not flow:
        run["target_status"] = "待我验收" if valid and verdict["task_outcome"] == "ready_for_review" else "需处理"
        if run.get("delivery_format") in ("conversation", "page_timeline"):
            run["actions"] = delegation_request(run, reply) if valid else []
        return
    run["actions"] = []
    active = is_active_harness(flow)
    if not valid or (flow.get("manual") and verdict["task_outcome"] != "ready_for_review"):
        run["target_status"] = "需处理"
        if active:
            flow["stage_outcome"] = resolve_stage_outcome(run, succeeded=succeeded)
            flow["next_action"] = "failed" if not succeeded else "needs_attention"
            flow["next_stage"] = make_stage(DEFAULT_BLOCK_NODE)
        return
    if flow.get("manual"):
        run["target_status"] = "待我验收"
        flow["next"] = flow["state"]
        if active:
            flow["stage_outcome"] = resolve_stage_outcome(run, succeeded=succeeded, action="manual")
            flow["next_action"] = "wait"
            flow["next_stage"] = flow.get("resume_wait_stage") or make_stage(DEFAULT_WAIT_NODE)
        return
    try:
        spec, code = policy(config, run["project_root"], run["project_settings"].get("harness"))
        if not same_policy(spec, flow):
            raise ValueError("Harness 已变更，请人工重新派单")
        agent = run["agent"]
        counts = flow["counts"]
        counts[agent] = counts.get(agent, 0) + 1
        result = invoke(code, {"event": agent + ".completed", "agent": agent, "state": flow["state"],
                               "round": counts[agent], "issue": run["snapshot"],
                               "verdict": run["verdict"], "reply": reply[-48000:]})
        action = result.get("action")
        summary = result.get("summary")
        state = result.get("state", {})
        if not isinstance(state, dict) or not isinstance(summary, str) or not summary.strip():
            raise ValueError("Harness 缺少有效的 state 或 summary")
        if action == "run":
            next_agent, prompt = result.get("agent"), result.get("prompt")
            if next_agent not in AGENT_NAMES or not isinstance(prompt, str) or not prompt.strip():
                raise ValueError("Harness 派单需要有效的 agent 和 prompt")
            if flow["step"] >= 20:
                raise ValueError("Harness 已达连续派单上限")
            flow["next_system_prompt"] = result.get("system_prompt", "")
            run["actions"] = [{"kind": "派单", "agent": next_agent, "task": prompt}]
            run["target_status"] = "执行中"
            next_stage = resolve_run_stage(result, agent=next_agent)
        elif action == "block":
            run["target_status"] = "需处理"
            next_stage = resolve_block_stage(result)
        elif action == "wait":
            run["target_status"] = "待我验收"
            next_stage = resolve_wait_stage(result)
        else:
            raise ValueError("Harness 未返回 run、wait 或 block")
        flow["next"] = state
        flow["next_action"] = action
        flow["next_stage"] = next_stage
        label = result.get("outcome_label")
        flow["stage_outcome"] = (" ".join(label.split())[:80] if isinstance(label, str) and label.strip()
                                 else resolve_stage_outcome(run, succeeded=succeeded, action=action))
        run["harness_summary"] = summary[:200]
    except ValueError as exc:
        run["target_status"] = "需处理"
        run["harness_summary"] = str(exc)
        flow["next_action"] = "error"
        flow["next_stage"] = make_stage(DEFAULT_BLOCK_NODE)
        flow["stage_outcome"] = resolve_stage_outcome(run, succeeded=succeeded, action="error")
