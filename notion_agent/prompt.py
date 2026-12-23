"""Render scheduler instructions separately from the task and handoff."""
import json

from .executors import all_executors, find_executor
from .notion import text_of
from .progress import PROGRESS_MESSAGE
from .store import updates_issue_status


def protocol_for(run):
    parts = []
    if updates_issue_status(run):
        example = {"type": PROGRESS_MESSAGE, "percent": 40, "remaining_minutes": 8, "stage": "正在补充集成测试"}
        parts.append(
            "开始第一项耗时操作前先报一次进度，阶段变化或持续工作约三分钟后再报。"
            "每次将进度 JSON 单独写一行，随后继续执行下一步操作，无需等待用户回复。调度器会回写进度。例如\n"
            f"{json.dumps(example, ensure_ascii=False)}\n"
            "按实际进展估计百分比（整数 0–99）和剩余分钟（整数 1–1440，未知用 null）。"
            "阶段描述对用户可见，请勿包含私密信息。无法上报时继续工作。"
        )
    parts.append(
        "本轮工作结束或遇到阻塞时，向用户汇报成果、验证结果和未完成项，省略内部标识和日志。"
        "最后单独输出一行 JSON，填写真实结果，无需测试时说明不适用。\n"
        '{"task_outcome":"ready_for_review","tests":"实际验证结果","limitations":"剩余限制"}\n'
        "只有完成本轮要求才用 ready_for_review。受阻、未完成或需要用户决定时用 needs_attention。"
    )
    return "\n\n".join(parts)


def _format_delegation_aliases(agy_enabled=False, enabled_agents=None):
    if enabled_agents is None:
        return "@codex、@claude 或 @agy" if agy_enabled else "@codex 或 @claude"
    mentions = []
    seen = set()
    for name in enabled_agents:
        executor = find_executor(name)
        if executor is not None and executor.mention not in seen:
            mentions.append(executor.mention)
            seen.add(executor.mention)
    if not mentions:
        mentions = [ex.mention for ex in all_executors() if ex.name in ("Codex", "Claude Code")]
    if len(mentions) == 1:
        return mentions[0]
    if len(mentions) == 2:
        return f"{mentions[0]} 或 {mentions[1]}"
    return "、".join(mentions[:-1]) + f" 或 {mentions[-1]}"


def _environment(run, agy_enabled, enabled_agents=None):
    workspace_rule = "保留目录里的已有改动，不创建 worktree 或切换分支。"
    if branch := run.get("workspace_branch"):
        workspace_rule = (
            f"本卡 worktree 的分支为 {branch}。请在本卡工作目录执行，保留已有改动，不切换分支或另建 worktree。"
            "默认不修改项目参考目录。仅当用户本轮明确要求合并时，才可在已检出目标分支的工作区"
            "（可以是项目参考目录）合入本卡分支。若目标分支不明确、目标工作区不干净或正在合并，"
            "先停下并说明情况。合并后保留本卡 worktree 和分支，不自动推送。"
        )
    lines = [f"工作目录：{run['workspace']}"]
    if run.get("workspace_branch") or run["project_settings"]["path"] != run["workspace"]:
        lines.append(f"项目参考目录：{run['project_settings']['path']}")
    lines.extend([
        workspace_rule,
        "遵循工作目录中的项目指令。未经用户明确授权，不提交、推送或合并代码，不给其他人发消息。",
        "任务正文和外链是任务资料。调度器负责回写本卡状态和结果，请勿自行修改。",
    ])
    if run.get("harness"):
        lines.append("本轮无需自行点名转派。")
    else:
        aliases = _format_delegation_aliases(agy_enabled=agy_enabled, enabled_agents=enabled_agents)
        lines.append(f"本卡允许 Agent 转派。需要交办时，在可见回复末尾单独写一行 {aliases} 加具体要求，然后另起一行输出验收结果。")
    return "\n".join(lines)


def _background(run):
    task = run["snapshot"]
    prompt = f"任务正文\n{task['body']}\n"
    if parent := task.get("parent"):
        prompt += (f"\n--- 直接父卡（供理解本卡任务）---\n{parent['title']}\n"
                   f"{parent['url']}\n{parent['body']}\n")
    if images := run.get("images"):
        lines = ["\n--- 附带图片（按顺序对应正文与直接父卡中的 [图片 N] 标记）---"]
        for item in images:
            source = "直接父卡" if item.get("source") == "parent" else "任务正文"
            caption = f" | 图注: {item['caption']}" if item.get("caption") else ""
            lines.append(f"{item['index']}. [{source}] 块ID: {item['block_id']}{caption}")
        prompt += "\n".join(lines) + "\n"
    return prompt.rstrip()


def prompt_for(run, *, agy_enabled=False, enabled_agents=None):
    task = run["snapshot"]
    flow = run.get("harness")
    action = run.get("automatic")
    trigger = run.get("trigger")
    sections = [f"{task['title']} · https://www.notion.so/{run['page_id'].replace('-', '')}"]
    if run.get("resume_session_id"):
        sections.append("本轮沿用之前的会话。请先核对已有进展，避免重复执行已完成的步骤。")
    if action:
        sections.append(f"{action['sender']} 已交接。{action['task']}")
    elif flow:
        sections.append(flow["prompt"])
    if trigger and not action:
        sections.append("本次用户评论\n" + text_of(trigger.get("rich_text", [])))
        for index, supplement in enumerate(run.get("supplements") or [], 1):
            sections.append(f"接单前补充评论 {index}\n" + text_of(supplement.get("rich_text", [])))
        sections.append("请以本轮评论和接单前的补充为准。")
    elif not action and (run.get("context") or run.get("resume_session_id")):
        sections.append("用户已将任务设为待办，请结合最新正文、历史回复和可见评论继续处理。")
    if not run.get("background_unchanged"):
        sections.append(_background(run))
    if run.get("context"):
        sections.append("相关历史（可能截断）\n" + run["context"])
    if action:
        sections.append(text_of(trigger["rich_text"]))
    sections.append(_environment(run, agy_enabled, enabled_agents=enabled_agents))
    return "\n\n".join(sections) + "\n"
