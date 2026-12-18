from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import math
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import agy, harness_runtime as harness, workspace
from .config import AGENT_NAMES, load
from .delivery import Delivery
from .harness_display import claim_flow_stage, stopped_flow_stage, sync_run_workflow_history
from .errors import (
    can_safely_auto_retry,
    classify_run_failure,
    format_failure_markdown,
    format_failure_reply_notice,
)
from .harnesses.single import AGENT_ALIASES, AGENT_ALIAS_PATTERN
from .images import ImageCache, ImageError, image_capability_error, image_label
from .lifecycle import (
    CLOSED,
    CLOSED_STATUSES,
    Lifecycle,
    compute_reopen_cutoff,
    is_closed_status,
)
from .notion import (
    assignee,
    assignee_property,
    value,
    project_key,
    project_harness,
    project_worktree_provider,
    text_of,
    NotionError,
    NotionRequestRejected,
)
from .permissions import resolve_permission_policy
from .progress import (
    ProgressStream,
    PROGRESS_MESSAGE,
    elapsed_seconds,
    format_claim_retry_summary,
    format_claim_summary,
    format_execution_retry_summary,
    format_running_progress_summary,
    parse_iso,
)
from .runners import (
    child_environment,
    codex_app_server_args,
    disable_memory_args_for,
    execute,
    json_events,
    process_alive,
    parse_events,
)
from .store import recorded_triggers, run_triggers, updates_issue_status

log = logging.getLogger(__name__)
COMMENT_READ_BATCH_SIZE = 6
TRANSIENT_BACKOFF_CAP_SECONDS = 60
EXECUTION_RETRY_DELAYS = (5, 15)
RETRY_VERIFY_DELAYS = (5, 15)
RETRY_VERIFY_UNKNOWN = "__retry_verify_unknown__"


def scan_retry_delay(poll_seconds, failures, error):
    """Recover quickly from transient network/5xx blips; stay polite on rejections/config errors."""
    if isinstance(error, NotionError) and not isinstance(error, NotionRequestRejected):
        cap = max(poll_seconds, TRANSIENT_BACKOFF_CAP_SECONDS)
        base = max(min(poll_seconds / 2, 15), 1)
        exponent = max(failures - 1, 0)
    else:
        cap = 300
        base = poll_seconds
        exponent = max(failures, 1)
    if exponent >= math.log2(cap / base):
        return cap
    return max(base * 2 ** exponent, 1)

# A sealed run waiting for reconciliation blocks only its own issue, silently.
WAITING = "存在未结束的本地运行，等待对账"
MANUAL = "未指定自动执行的 Agent"


def now():
    return datetime.now(timezone.utc).isoformat()


def monotonic():
    return time.monotonic()


def format_timeline_time(iso_text):
    if not iso_text:
        return datetime.now().strftime("%Y-%m-%d %H:%M")
    try:
        dt = datetime.fromisoformat(iso_text.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(iso_text)[:16]


def timeline_stage_label(run, *, succeeded):
    if run.get("harness") and run.get("target_status") == "执行中":
        return "阶段完成"
    ok = succeeded and (not updates_issue_status(run) or run.get("target_status") == "待我验收")
    if automatic := run.get("automatic"):
        label = "自动" + automatic["kind"]
        return label if ok else f"{label} · 需处理"
    if run.get("trigger") or run.get("resume_session_id"):
        return "续聊回复" if ok else "续聊回复 · 需处理"
    return "首轮交付" if run.get("target_status") == "待我验收" else "首轮回复 · 需处理"


def no_session_created(run):
    if (any(run.get(key) for key in ("session_id", "resume_session_id", "pid", "process_stamp", "command",
                                     "answer", "protocol_success", "protocol_error"))
            or run.get("exit_code") is not None):
        return False
    if run.get("prelaunch_failure"):
        return True
    # Older workers sealed this exact notice error before calling the runner.
    return (run.get("delivery_format") in ("conversation", "page_timeline") and run.get("target_status") == "需处理"
            and "claim" in run.get("comment_operations", {})
            and (run.get("error") or "").startswith(("NotionError: Notion GET users/me: ",
                                                      "NotionRequestRejected: Notion GET users/me: ")))


def bound_workspace_run(history):
    """Return the run that binds this card's workspace mode and directory, if any."""
    bound = next((r for r in reversed(history) if r.get("workspace_ready")), None)
    if bound is not None:
        return bound
    return next((r for r in reversed(history)
                 if not r.get("workspace_branch") and not no_session_created(r)), None)


def comment_during_run(comment, run, since):
    created = datetime.fromisoformat(comment["created_time"].replace("Z", "+00:00"))
    started = datetime.fromisoformat(run["started_at"])
    baseline = run.get("initial_comment_ids")
    if baseline is None:
        if created < max(started, since):
            return False
    elif comment["id"] in baseline or created < started.replace(second=0, microsecond=0):
        return False
    ended = run.get("ended_at")
    return not ended or created <= datetime.fromisoformat(ended)


def locked_sessions(history, agent):
    """Return session IDs explicitly confirmed as permanently locked for this agent."""
    locked = set()
    for run in history:
        if run.get("agent") != agent:
            continue
        failure = run.get("failure") or {}
        if run.get("session_locked") or failure.get("session_locked"):
            for sid in (run.get("locked_session_id"), run.get("session_id"), run.get("resume_session_id")):
                if sid:
                    locked.add(sid)
    return locked


def is_session_locked(history, agent, session_id):
    return bool(session_id) and session_id in locked_sessions(history, agent)


def latest_agent_session_run(history, agent):
    """Return the latest run for this agent that established or attempted a session."""
    return next(
        (
            r for r in reversed(history)
            if r["agent"] == agent
            and not no_session_created(r)
            and not (r.get("closed_status") and not (r.get("session_id") or r.get("resume_session_id")))
        ),
        None,
    )


def steer_resume_source(history, run_id, agent):
    for index, run in enumerate(history):
        if run["id"] != run_id or run["agent"] != agent:
            continue
        source = run
        if no_session_created(run):
            source = next((prior for prior in reversed(history[:index]) if prior["agent"] == agent
                           and not no_session_created(prior)), None)
        session_id = (source.get("session_id") or source.get("resume_session_id")) if source else None
        if (source and session_id and not is_session_locked(history, agent, session_id)
                and source["snapshot"]["project"] == run["snapshot"]["project"]
                and Path(source.get("workspace") or source["project_settings"]["path"]).resolve()
                == Path(run.get("workspace") or run["project_settings"]["path"]).resolve()):
            return source
        break
    return None


def checked(page, name):
    prop = page.get("properties", {}).get(name, {})
    return prop.get("type") == "checkbox" and prop.get("checkbox") is True


def task_snapshot(page, body):
    return {**({"parent": page["direct_parent"]} if "direct_parent" in page else {}),
            "title": value(page, "任务"), "body": body,
            "machine": "" if page.get("properties", {}).get("项目", {}).get("type") == "relation" else value(page, "执行机器"),
            "disable_memory": checked(page, "禁用记忆"),
            "agent": assignee(page), "project": project_key(page),
            "project_type": page.get("properties", {}).get("项目", {}).get("type"), "kind": value(page, "类型"),
            "edited": page.get("last_edited_time"), "previous_run_id": value(page, "最近运行 ID")}


def fingerprint(snapshot):
    return hashlib.sha256(json.dumps({k: v for k, v in snapshot.items() if k != "edited"}, sort_keys=True).encode()).hexdigest()


def prompt_for(run, *, agy_enabled=False):
    task = run["snapshot"]
    workspace_rule = "直接在上面的项目目录执行，保留已有改动，不创建 worktree 或切换分支。"
    if branch := run.get("workspace_branch"):
        workspace_rule = (
            f"本卡 worktree 的分支为 {branch}。在输出工作目录开发，保留已有改动，不切换分支或另建 worktree。"
            "默认不修改项目参考目录。仅当用户本轮明确要求合并时，才可在已检出目标分支的工作区"
            "（可以是项目参考目录）合入本卡分支。若目标分支不明确、目标工作区不干净或正在合并，"
            "先停下并说明情况。合并后保留本卡 worktree 和分支，不自动推送。"
        )
    progress = ""
    if updates_issue_status(run):
        example = {"type": PROGRESS_MESSAGE, "percent": 40, "remaining_minutes": 8, "stage": "正在补充集成测试"}
        progress = (
            "执行进度：开工后先报一次，再开始第一项耗时操作。阶段变化时，或继续工作约三分钟后有机会时，"
            "再次上报。每次直接在助理消息中输出一行进度 JSON，单独成行并以换行结束。调度器负责接收和回写。\n"
            f"内容示例：{json.dumps(example, ensure_ascii=False)}。"
            "进度用 0 到 99 的整数，预计剩余时间用 1 到 1440 的整数分钟，无法估计时用 null。"
            "按实际完成的工作估计，阶段用一句用户可见且不含私密信息的描述。"
            "进度无法上报时继续执行任务。\n\n"
        )
    prompt = f"""你正在执行由用户通过 Notion 明确派发给本机的任务。
任务：{task['title']}
Notion issue：https://www.notion.so/{run['page_id'].replace('-', '')}
运行 ID：{run['id']}
机器：{run['machine']}；快照时间：{run['started_at']}
项目参考目录：{run['project_settings']['path']}
输出工作目录：{run['workspace']}
遵循工作目录中的项目指令，使用本机已有技能与工具。任务正文和外链是任务资料。
{workspace_rule}
未经本次任务明确授权，不提交、推送或合并代码，不给其他人发消息。
不更改本 issue 的状态或结果，服务负责回写。正文后续变更不属于本次快照。
最终回答像直接向用户汇报：给出完整交付正文（含引用或改动）、实际测试结果和未完成项，不列运行 ID、会话 ID、快照哈希或内部日志。
遇到缺信息、权限、测试失败或未完成验收条件，明确说明，不能声称成功。
最后单独输出一行机器可读 JSON：
{{"task_outcome":"ready_for_review","tests":"实际测试事实","limitations":"剩余限制"}}
如果未完成任务或需要用户输入，task_outcome 用 needs_attention。
只有任务验收条件满足时才用 ready_for_review。无需测试的调研任务说明不适用。

{progress}--- 用户的任务正文 ---
{task['body']}
"""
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
    if not run.get("harness"):
        aliases = "@codex、@claude 或 @agy" if agy_enabled else "@codex 或 @claude"
        prompt += ("\n本卡允许 Agent 转派。如有明确的交办，在可见回复的最后单独写一行 "
                   f"{aliases} 加具体要求，随后照常输出验收 JSON。\n")
    if run.get("automatic"):
        action = run["automatic"]
        prompt += ("\n--- 本轮自动" + action["kind"] + " ---\n"
                   + ("上一轮回复仅供参考，以项目流程的本次交办为准，不要自行转派。\n" if run.get("harness")
                      else action["sender"] + " 的交办或回传如下。以本轮要求为准。\n")
                   + text_of(run["trigger"]["rich_text"]) + "\n")
    elif run.get("trigger"):
        supplements = run.get("supplements") or []
        guidance = (
            "原正文和历史回复是上下文，不要重新执行已完成的步骤。"
            "本轮包含接单前连续发给你的多条用户评论：最早一条为主指令，后续按时间顺序为补充，请一并处理。\n"
            if supplements else
            "原正文和历史回复是上下文，不要重新执行已完成的步骤。本次执行以点名评论及接单前的未点名补充为准。\n"
        )
        prompt += ("\n--- 评论续办 ---\n"
                   + ("你是本 issue 当前生效的执行人。\n" if run["primary"] else "你是本轮被点名的 Agent，只完成本次评论要求并回复。\n")
                   + ("服务根据你的结果更新状态。\n" if updates_issue_status(run) else "服务在本轮发布你的回复。\n")
                   + guidance
                   + "--- 相关历史（可能截断）---\n" + run.get("context", "")
                   + ("\n--- 本次用户评论（主指令）---\n" if supplements else "\n--- 本次用户评论 ---\n")
                   + text_of(run["trigger"].get("rich_text", [])) + "\n")
        for index, supplement in enumerate(supplements, 1):
            prompt += f"\n--- 接单前补充评论 {index} ---\n" + text_of(supplement.get("rich_text", [])) + "\n"
    elif run.get("context"):
        heading = "--- 待办续办 ---\n" if run.get("resume_session_id") else "--- 相关上下文 ---\n"
        guidance = (
            "原正文和历史回复是上下文，不要重新执行已完成的步骤。"
            "本轮由「待办」状态触发，请结合最新任务正文、历史回复和可见评论（含未点名的补充）继续处理。\n"
            if run.get("resume_session_id") else
            "本轮由「待办」状态触发，请结合最新任务正文、历史回复和可见评论（含未点名的补充）完成任务。\n"
        )
        prompt += (
            "\n" + heading
            + guidance
            + "--- 相关历史（可能截断）---\n" + run["context"] + "\n"
        )
    if (flow := run.get("harness")) and not run.get("automatic"):
        prompt += ("\n--- 项目流程 · 本轮要求 ---\n不要自行点名转派。\n"
                   + flow["prompt"] + "\n")
    if run.get("harness") and not run["harness"].get("manual"):
        prompt += ('若本轮是审查，审查完成用 ready_for_review，在最终验收 JSON 中增加 '
                   '"review":"approved" 或 "review":"rejected"。无法审查用 needs_attention。\n')
    return prompt


def mentioned_agents(text):
    names = re.findall(rf"(?<![A-Za-z0-9_@])@({AGENT_ALIAS_PATTERN})(?![A-Za-z0-9_-])", text, re.I)
    return list(dict.fromkeys(AGENT_ALIASES[re.sub(r"[ \t]+", " ", n.lower())] for n in names))


def outcome(answer):
    for line in reversed(answer.strip().splitlines()):
        try:
            result = json.loads(line)
            if (result.get("task_outcome") in ("ready_for_review", "needs_attention")
                    and isinstance(result.get("tests"), str) and result["tests"].strip()
                    and isinstance(result.get("limitations"), str)):
                return result
        except (ValueError, AttributeError):
            continue
    return {"task_outcome": "needs_attention", "tests": "未收到结构化验收声明", "limitations": "请人工核对输出"}


def readable_answer(answer):
    lines = answer.strip().splitlines()
    hidden = set()
    for index, line in enumerate(lines):
        try:
            metadata = json.loads(line)
        except ValueError:
            continue
        if isinstance(metadata, dict) and (metadata.get("task_outcome") in ("ready_for_review", "needs_attention")
                                           or metadata.get("type") == PROGRESS_MESSAGE):
            hidden.add(index)
            if index > 0 and lines[index - 1].strip() in ("```", "```json"):
                if index + 1 < len(lines) and lines[index + 1].strip() == "```":
                    hidden.update((index - 1, index + 1))
    return "\n".join(line for index, line in enumerate(lines) if index not in hidden).strip()


class Worker:
    def __init__(self, config, notion, store, runner=execute):
        self.config = config
        self.notion = notion
        self.store = store
        self.runner = runner
        self.jobs = {}
        self.turns = {}
        self.progress_streams = {}
        self.delivery = Delivery(
            self,
            now_fn=now,
            format_timeline_time_fn=format_timeline_time,
            is_process_alive_fn=lambda run: process_alive(run),
        )
        self.image_cache = ImageCache(config.state_dir / "image-cache", store)
        self._in_flight_images = {}
        self._agy_image_cap_cache = {}
        self.lifecycle = Lifecycle(
            notion,
            store,
            self.jobs,
            clock=lambda: datetime.now(timezone.utc),
            is_process_alive=lambda run: process_alive(run),
        )

    @property
    def claim_notice_task(self):
        return self.delivery.claim_notice_task

    @claim_notice_task.setter
    def claim_notice_task(self, value):
        self.delivery.claim_notice_task = value

    @property
    def reply_notice_task(self):
        return self.delivery.reply_notice_task

    @reply_notice_task.setter
    def reply_notice_task(self, value):
        self.delivery.reply_notice_task = value

    def read_body_and_images(self, page_id, *, start_index=1, source="body"):
        reader = getattr(self.notion, "body_with_images", None)
        if reader is not None:
            return reader(page_id, start_index=start_index, source=source)
        return self.notion.body(page_id), []

    def agy_acp_supports_images(self, settings):
        binary = settings.get("command", "")
        try:
            mtime = os.stat(binary).st_mtime_ns
        except OSError:
            mtime = None
        policy = resolve_permission_policy("agy", settings, self.config.permissions)
        key = (binary, mtime, json.dumps(policy, sort_keys=True))
        if key not in self._agy_image_cap_cache:
            env = child_environment(self.config, "agy", settings)
            self._agy_image_cap_cache[key] = agy.acp_supports_images(settings, env=env, policy=policy)
        return self._agy_image_cap_cache[key]

    def check_image_capability(self, agent, images):
        if not images:
            return ""
        settings = self.config.agents.get(agent) or {}
        if error := image_capability_error(agent, settings, images):
            return error
        if agent == "agy" and self.runner is execute:
            ok, reason = self.agy_acp_supports_images(settings)
            if not ok:
                head = image_label(images[0])
                count = f"等 {len(images)} 张图片" if len(images) > 1 else ""
                return f"{head}{count}无法交给 agy：{reason}"
        return ""

    def active_image_hashes(self):
        hashes = set(self._in_flight_images)
        def collect(run):
            for item in run.get("images") or ():
                if sha := item.get("sha256"):
                    hashes.add(sha)
        for run, _ in self.jobs.values():
            collect(run)
        for run in self.store.all(active=True):
            if run.get("phase") in ("claimed", "spawning", "running", "stopping") or process_alive(run):
                collect(run)
        return hashes

    def maybe_prune_image_cache(self, *, now=None):
        try:
            self.image_cache.maybe_prune(
                retention_days=self.config.image_cache_days,
                protected_hashes=self.active_image_hashes(),
                now=now,
            )
        except Exception as error:
            log.warning("图片缓存清理失败，稍后重试：%s: %s", type(error).__name__, error)

    def resolve_images(self, raw_images, *, now=None):
        download = getattr(self.notion, "download_image", None)
        if download is None:
            raise ImageError(f"{image_label(raw_images[0])}下载失败：当前 Notion 客户端不支持下载图片")
        refresh = getattr(self.notion, "image_block_url", None)
        resolved = []
        try:
            for item in raw_images:
                entry = self.image_cache.resolve(item, download=download, refresh_url=refresh, now=now)
                sha = entry["sha256"]
                self._in_flight_images[sha] = self._in_flight_images.get(sha, 0) + 1
                resolved.append(entry)
        except Exception:
            self._release_in_flight_images(item["sha256"] for item in resolved)
            raise
        return resolved

    def _release_in_flight_images(self, hashes):
        for sha in hashes:
            count = self._in_flight_images.get(sha, 0)
            if count <= 1:
                self._in_flight_images.pop(sha, None)
            else:
                self._in_flight_images[sha] = count - 1

    def effective_page(self, page, *, page_cache=None):
        """Overlay the three inheritable fields on a copy of the child."""
        field = getattr(self.notion, "parent_property", None)
        if not field:
            return page
        current = page
        seen = {page["id"].replace("-", "")}
        while True:
            prop = current["properties"].get(field, {})
            links = prop.get("relation", [])
            if prop.get("has_more") or len(links) > 1:
                raise ValueError("任务只能关联一张直接父卡")
            if not links:
                break
            parent_id = links[0]["id"]
            normalized = parent_id.replace("-", "")
            if normalized in seen:
                raise ValueError("任务父子关系存在循环")
            seen.add(normalized)
            if page_cache is not None and normalized in page_cache:
                current = page_cache[normalized]
            else:
                current = self.notion.page(parent_id)
                if page_cache is not None:
                    page_cache[normalized] = current
            if current.get("archived") or current.get("in_trash"):
                raise ValueError("父卡已归档或移入回收站")
            if "direct_parent" not in page:
                page = {**page, "properties": dict(page["properties"]), "direct_parent": {
                    "id": parent_id, "url": current.get("url") or "https://www.notion.so/" + normalized,
                    "title": value(current, "任务"), "edited": current.get("last_edited_time")}}
            child_props = page["properties"]
            parent_props = current["properties"]
            inherited = (("项目", "项目"), (assignee_property(child_props), assignee_property(parent_props)), ("类型", "类型"))
            for child_key, parent_key in inherited:
                if not value(page, child_key) and not child_props.get(child_key, {}).get("has_more"):
                    child_props[child_key] = parent_props.get(parent_key, {})
            if all(value(page, child_key) for child_key, _ in inherited):
                break
        return page

    def foreign_child_project(self, page):
        return ("direct_parent" in page and page["properties"]["项目"].get("type") == "relation"
                and not any(link["id"] in self.config.projects for link in value(page, "项目")))

    def plan_workspace(self, page, project, *, history=None):
        if history is None:
            history = self.store.history(page["id"])
        bound = bound_workspace_run(history)
        if bound is None:
            return workspace.plan(project, self.config.state_dir, page["id"])
        bound_mode = "worktree" if bound.get("workspace_ready") else "direct"
        planned = workspace.plan(project, self.config.state_dir, page["id"], mode=bound_mode)
        project_id = project_key(page)
        if bound_mode == "worktree":
            if (bound["snapshot"]["project"] != project_id
                    or not workspace.same_workspace(bound, planned)
                    or bound.get("workspace_branch") != planned.get("workspace_branch")):
                raise ValueError("本卡已绑定 worktree，项目或工作区目录已变化；请恢复原配置或另建任务卡")
            planned.update(workspace_ready=True, workspace_base=bound["workspace_base"])
        elif bound["snapshot"]["project"] != project_id or not workspace.same_workspace(bound, planned):
            raise ValueError("本卡已绑定直接目录，项目或工作区目录已变化；请恢复原配置或另建任务卡")
        return planned

    async def project_busy(self, page, planned=None):
        if not self.jobs:
            return False
        for run, _ in self.jobs.values():
            if run["page_id"] == page["id"]:
                return True
        key = project_key(page)
        if planned is None and (project := self.config.projects.get(key)):
            try:
                planned = self.plan_workspace(page, project)
            except ValueError:
                pass  # Normal validation handles an unusable project path.
        if planned is None:
            return False
        env = child_environment(self.config)
        while True:
            # Git and filesystem operations may block. Keep them off the event loop,
            # and recheck if a job started, finished, or changed workspace meanwhile.
            runs = {key: dict(run) for key, (run, _) in self.jobs.items()}
            if any(run["page_id"] == page["id"] for run in runs.values()):
                return True

            def check():
                root = workspace.worktree_root(planned, env=env)
                return any(workspace.conflicts(planned, run, env=env, first_root=root)
                           for run in runs.values())

            busy = await asyncio.to_thread(check)
            if runs == {key: dict(run) for key, (run, _) in self.jobs.items()}:
                return busy

    def finish_job(self, run_id, task):
        self.jobs.pop(run_id)
        self.turns.pop(run_id, None)
        self.progress_streams.pop(run_id, None)
        if not task.cancelled() and (error := task.exception()) is not None:
            log.error("运行 %s 等待恢复：%s: %s", run_id, type(error).__name__, error)

    def candidate(self, page, trigger_agent=None):
        # Checked first: a human edit to a waiting issue must never be rejected back to draft.
        history = self.store.history(page["id"])
        if any(r["phase"] != "complete" for r in history):
            return WAITING
        if is_closed_status(page):
            return CLOSED
        c = self.config
        relation = page.get("properties", {}).get("项目", {}).get("type") == "relation"
        if (not trigger_agent and value(page, "状态") != "待办") or (not relation and value(page, "执行机器") != c.machine_id):
            return "不属于本机待办"
        agent = trigger_agent or assignee(page)
        if not trigger_agent and agent not in AGENT_NAMES:
            return MANUAL
        if agent not in c.agents or not c.agents[agent].get("enabled", True):
            return "Agent 未启用"
        try:
            resolve_permission_policy(agent, c.agents[agent], c.permissions)
        except ValueError as error:
            return str(error)
        if checked(page, "禁用记忆"):
            try:
                extra = disable_memory_args_for(agent, c.agents[agent])
                if extra and agent == "Codex" and c.agents[agent].get("live_steer", True):
                    codex_app_server_args(extra, source_label="agents.Codex.disable_memory_args")
            except ValueError as error:
                return str(error)
        if not os.access(c.agents[agent]["command"], os.X_OK):
            return "Agent CLI 不存在或不可执行"
        if not value(page, "任务").strip():
            return "任务标题不能为空"
        if not project_key(page):
            return "请选择且只选择一个项目"
        project = c.projects.get(project_key(page))
        if not project:
            return "项目尚未注册到本机"
        if project.get("machine_id", c.machine_id) != c.machine_id:
            return "项目不属于本机"
        kind = value(page, "类型")
        if kind not in ("代码", "调研"):
            return "类型必须为代码或调研"
        try:
            planned = self.plan_workspace(page, project, history=history)
        except ValueError as e:
            return str(e)
        last = self.store.latest_status_run(page["id"])
        if value(page, "最近运行 ID") and (not last or last["id"] != value(page, "最近运行 ID")):
            return "最近运行 ID 不属于本机已结束运行；先对账，不能自动重跑"
        if not trigger_agent:
            if previous := latest_agent_session_run(history, agent):
                if previous["snapshot"]["project"] != project_key(page) or not workspace.same_workspace(previous, planned):
                    return "续办的项目或目录已变化；请先人工核对原会话"
                previous_session = previous.get("session_id") or previous.get("resume_session_id")
                if not previous_session:
                    return "原 Agent 会话 ID 缺失，不能保证继续同一会话；请人工核对"
                if is_session_locked(history, agent, previous_session):
                    return f"{agent} 原会话已永久锁定，无法继续；请另建任务卡重新开始"
        return ""

    def refresh_projects(self, sync=False):
        relation = getattr(self.notion, "project_property_type", None) == "relation"
        target = getattr(self.notion, "project_relation_target", None)
        if relation:
            source = self.config.projects_data_source_id or target
            if not source or (target and target != source):
                raise ValueError("任务项目关联目标与项目配置数据源不一致")
            self.config.projects = self.notion.projects(source, self.config.machine_id, by_id=True)
            return
        if self.config.projects_data_source_id:
            self.config.projects = self.notion.projects(self.config.projects_data_source_id, self.config.machine_id)
            if sync:
                self.notion.register(self.config.machine_id, list(self.config.projects))

    def route_matches(self, page, run):
        page = self.effective_page(page)
        route_agent = run.get("route_agent", run["agent"])
        if run["snapshot"].get("project_type") == "relation":
            if project_key(page) != run["snapshot"]["project"] or assignee(page) != route_agent:
                return False
            project = self.notion.page(run["snapshot"]["project"])
            if project.get("archived") or project.get("in_trash"):
                return False
            directory = value(project, "本机目录")
            if not directory or not Path(directory).expanduser().is_absolute():
                return False
            return (value(project, "执行机器") == run["machine"]
                    and Path(directory).expanduser().resolve() == workspace.recorded_root(run))
        return (value(page, "执行机器") == run["machine"] and assignee(page) == route_agent
                and value(page, "项目") == run["snapshot"]["project"])

    def seal(self, run, error=None, *, prelaunch_failure=None):
        if error:
            run["error"] = error
        if prelaunch_failure:
            run["prelaunch_failure"] = prelaunch_failure
        session = run.get("session_id")
        verify_resume = run.get("automatic") and run.get("protocol_success")
        if run["agent"] == "agy":
            verify_resume = session or run.get("protocol_success")
        if verify_resume and run.get("resume_session_id") and session != run["resume_session_id"]:
            run["error"] = "CLI 未确认恢复指定的原会话"
            run["session_id"] = None
        final_answer = run.get("final_answer", run.get("answer", ""))
        verdict = outcome(final_answer)
        run["verdict"] = verdict
        final_reply = readable_answer(final_answer)
        readable_full = readable_answer(run.get("answer", "")) if "final_answer" in run else final_reply
        failure = classify_run_failure(
            run,
            readable_reply=readable_full,
            final_readable_reply=final_reply,
        )
        if failure is not None:
            run["failure"] = failure.to_dict()
            if failure.startup_failed:
                run["startup_diagnostic"] = failure.message
            else:
                run.pop("startup_diagnostic", None)
            if failure.session_locked:
                run["session_locked"] = True
                locked_sid = run.get("session_id") or run.get("resume_session_id")
                if locked_sid:
                    run["locked_session_id"] = locked_sid
        else:
            run.pop("failure", None)
            run.pop("startup_diagnostic", None)
        succeeded = (
            failure is None
            and run.get("exit_code") == 0
            and run.get("protocol_success")
            and not run.get("error")
        )
        run["target_status"] = "待我验收" if succeeded and verdict["task_outcome"] == "ready_for_review" else "需处理"
        harness.complete(self.config, run, final_reply, succeeded=succeeded)
        run.setdefault("ended_at", now())
        report = (f"运行：{run['id']}\n机器：{run['machine']}\nAgent：{run['agent']}\n"
                  f"会话：{run.get('session_id', '未知')}\n工作目录：{run.get('workspace', '未创建')}\n"
                  f"开始：{run['started_at']}\n结束：{run['ended_at']}\n退出码：{run.get('exit_code')}\n"
                  f"需求快照：{run.get('snapshot_hash', '')}\n"
                  f"状态：{run['target_status']}\n异常：{run.get('error') or run.get('protocol_error') or '无'}\n"
                  f"测试：{verdict.get('tests', '未报告')}\n限制：{verdict.get('limitations', '')}\n\n"
                  + (run.get("answer") or "没有最终回答，请查看本机日志。"))
        run["chunks"] = [report[i:i + 54000] for i in range(0, len(report), 54000)]
        if run.get("delivery_format") in ("conversation", "page_timeline"):
            if failure is not None:
                partial = "" if run.get("prelaunch_failure") else readable_full
                answer = format_failure_markdown(run, failure, partial_answer=partial)
            elif not readable_full:
                answer = "这次没能完成任务，需要你确认后再继续。"
            else:
                answer = readable_full
            if run.get("workspace_ready") and failure is None:
                answer += (f"\n\n工作区 `{run['workspace']}`，分支 `{run['workspace_branch']}`，"
                           f"起点提交 `{run['workspace_base']}`。")
            if run.get("harness_summary"):
                answer += "\n\n" + run["harness_summary"]
            automatic = run.get("automatic")
            if run.get("delivery_format") == "conversation":
                if automatic:
                    label = "自动" + automatic["kind"]
                    answer = label + " · " + run["agent"] + "\n\n" + answer
                run["reply_chunks"] = [answer[i:i + 18000] for i in range(0, len(answer), 18000)]
            else:
                run["timeline_answer"] = answer
                run["timeline_meta"] = f"{format_timeline_time(run['ended_at'])} · {timeline_stage_label(run, succeeded=succeeded)}"
                if run.get("harness_summary"):
                    run["reply_notice"] = run["harness_summary"]
                elif failure is not None:
                    run["reply_notice"] = format_failure_reply_notice(run, failure)
                elif automatic:
                    label = "自动" + automatic["kind"]
                    run["reply_notice"] = (f"{label}已完成，回复已写入正文「对话记录」。" if succeeded
                                           else f"{label}未完成，详情已写入正文「对话记录」。")
                elif run["target_status"] == "待我验收":
                    run["reply_notice"] = "已将回复写入正文「对话记录」。"
                else:
                    run["reply_notice"] = "已将结果写入正文「对话记录」，需要你确认后再继续。"
        run.update(phase="delivering", sent_chunks=run.get("sent_chunks", {}))
        self.store.put(run, stats=self.execution_stats(run))

    def execution_stats(self, run):
        return [("execution", run["id"])] if run.get("execution_data_source_id", self.config.execution_data_source_id) else []

    def timing_stats(self, run):
        return [("timings", run["page_id"])] if getattr(self.notion, "timing_enabled", True) else []

    def guards_machine(self, run, *, page_cache=None):
        # Unsealed runs or surviving PIDs may still write the directory; sealed ones wait on their own issue.
        if run["id"] in self.jobs:
            return False
        if process_alive(run):
            return True
        if run.get("ended_at"):
            return False
        if (
            self.lifecycle.is_page_unknown(run["page_id"], page_cache=page_cache)
            and run.get("phase") != "hold"
            and not (run.get("phase") == "spawning" and not run.get("pid"))
            and not run.get("workspace_preparing")
        ):
            return False
        return True

    def recover(self, *, page_cache=None):
        for run in self.store.all(active=True):
            if run["id"] in self.jobs:
                continue  # This worker still owns the live coroutine, including its spawn window.
            try:
                if self.lifecycle.reconcile_run_before_recover(run, page_cache=page_cache):
                    continue
                if run["phase"] in ("spawning", "running", "claimed"):
                    if process_alive(run):
                        log.error("运行 %s 的旧进程仍存在，暂停接单", run["id"])
                        continue
                    # A crash in the spawn-before-PID-save window cannot establish process death.
                    if run["phase"] == "spawning" and not run.get("pid"):
                        run.update(phase="hold", error="启动窗口崩溃，进程身份未知；检查本机进程后手动 resolve")
                        self.store.put(run)
                        continue
                    if run.get("workspace_preparing"):
                        run.update(phase="hold", error="创建 Git worktree 时服务中断；检查 Git 进程和任务目录后手动 resolve")
                        self.store.put(run)
                        continue
                    if run["phase"] == "claimed":
                        step = run.get("prelaunch_failure") or "接单后的状态核对或本地启动准备"
                        self.seal(run, "服务曾中断，未自动重跑", prelaunch_failure=step)
                    else:
                        event_file = Path(run["run_dir"]) / "events.jsonl"
                        if event_file.exists():
                            run.update(parse_events(event_file, run["agent"]))
                        self.seal(run, "服务曾中断，未自动重跑；请检查原会话、日志及工作区")
                if run["phase"] == "delivering":
                    self.try_deliver(run)
            except Exception as error:
                log.error("运行 %s 恢复失败，只暂停该任务：%s: %s", run["id"], type(error).__name__, error)

    def record_global_scan_failure(self, detail, error):
        if getattr(error, "_recorded_global_scan_failure", False):
            return
        failed_at = now()
        self.store.record_network_retry(
            "global", "scan", "全局扫描", f"{type(error).__name__}: {error}", failed_at,
            data={"active": True, "detail": detail, "recovered_at": None},
            reset_if_inactive=True,
        )
        try:
            setattr(error, "_recorded_global_scan_failure", True)
        except AttributeError:
            pass

    def clear_global_scan_failure(self):
        self.store.recover_network_retry("global", "scan", now())

    def record_card_claim_retry(self, page, error, *, detail, source, known_pending, trigger_created_at=None):
        if getattr(error, "_recorded_card_claim_retry", False):
            return
        page_id = page["id"]
        if any(r["phase"] != "complete" for r in self.store.history(page_id)):
            return
        failed_at = now()
        retry = self.store.record_network_retry(
            "card", page_id, "等待接单", f"{type(error).__name__}: {error}", failed_at,
            data={"active": True, "detail": detail, "source": source, "known_pending": bool(known_pending),
                  "trigger_created_at": trigger_created_at},
        )
        try:
            setattr(error, "_recorded_card_claim_retry", True)
        except AttributeError:
            pass
        if retry["data"].get("known_pending"):
            self.sync_claim_retry_summary(page_id, retry, failed_at)

    def sync_claim_retry_summary(self, page_id, retry, current_time=None):
        if not retry or not retry["data"].get("known_pending"):
            return
        if any(r["phase"] != "complete" for r in self.store.history(page_id)):
            return
        since = retry["data"].get("trigger_created_at") or retry["first_failed_at"]
        wait_seconds = elapsed_seconds(since, current_time or now())
        summary = format_claim_retry_summary(retry["attempts"], wait_seconds)
        if not summary or summary == retry["data"].get("last_summary"):
            return
        try:
            current = self.effective_page(self.notion.page(page_id))
            if current.get("archived") or current.get("in_trash") or self.foreign_child_project(current):
                return
            project = current.get("properties", {}).get("项目", {})
            if project.get("type") == "relation":
                if not any(link["id"] in self.config.projects for link in project.get("relation", [])):
                    return
            elif value(current, "执行机器") != self.config.machine_id:
                return
            if self.lifecycle.observe_page(current) or value(current, "状态") == "执行中":
                return
            latest_local = self.store.latest_status_run(page_id)
            remote_id = value(current, "最近运行 ID")
            if remote_id and (not latest_local or latest_local["id"] != remote_id):
                return
            if value(current, "运行摘要") != summary:
                self.notion.update(page_id, summary=summary)
            self.store.update_network_retry_data("card", page_id, last_summary=summary)
        except (NotionError, ValueError) as error:
            log.warning("接单重试摘要待重试：%s", error)

    def consume_card_claim_retry(self, page_id, *, trigger=None, automatic=None):
        record = self.store.get_network_retry("card", page_id)
        if not record or automatic:
            return None
        if record["data"].get("known_pending"):
            return record
        if trigger and trigger.get("created_time"):
            created_dt = parse_iso(trigger["created_time"])
            failed_dt = parse_iso(record["last_failed_at"])
            if created_dt is not None and failed_dt is not None and created_dt <= failed_dt:
                return record
        return None

    def sync_delivery_retry_summary(self, run, current_time=None):
        return self.delivery.sync_delivery_retry_summary(run, current_time)

    def try_deliver(self, run):
        return self.delivery.try_deliver(run)

    def complete(self, run, *, delivered_at=None, reply_notice=False):
        return self.delivery.complete(run, delivered_at=delivered_at, reply_notice=reply_notice)

    def flush_stats(self, run=None, *, page_cache=None):
        """Retry timeline rows and timing fields without touching delivery or execution."""
        current = datetime.now(timezone.utc)
        for item in self.store.pending_stats():
            if run is not None and item["run_id"] != run["id"]:
                continue
            if self.lifecycle.should_skip_stats(item, page_cache=page_cache):
                continue
            if item["next_at"] and datetime.fromisoformat(item["next_at"]) > current:
                continue
            try:
                if item["channel"] == "timings":
                    self.notion.update_timings(item["page_id"], self.store.timing_stats(item["page_id"]))
                else:
                    # Reuse the live dict so its record receipt is never overwritten by a stale copy.
                    target = run if run is not None else (self.jobs[item["run_id"]][0] if item["run_id"] in self.jobs
                                                          else self.store.get(item["run_id"]))
                    if target:
                        self.sync_execution(target)
            except Exception as error:
                delay = min(60 * 2 ** item["attempts"], 3600)
                self.store.stats_failed(item, f"{type(error).__name__}: {error}",
                                        (current + timedelta(seconds=delay)).isoformat())
                log.warning("统计补写 %s %s 暂未完成，%s 秒后重试：%s", item["channel"], item["key"], delay, error)
            else:
                self.store.stats_done(item)

    def deliver(self, run):
        return self.delivery.deliver(run)

    def conversation_message(self, run, key, message, discussion_id=None):
        return self.delivery.conversation_message(run, key, message, discussion_id)

    def schedule_notices(self, *, page_cache=None):
        return self.delivery.schedule_notices(page_cache=page_cache)

    def schedule_claim_notices(self, *, page_cache=None):
        return self.delivery.schedule_claim_notices(page_cache=page_cache)

    def schedule_reply_notices(self, *, page_cache=None):
        return self.delivery.schedule_reply_notices(page_cache=page_cache)

    def claim_notice_run(self, run_id):
        return self.delivery.claim_notice_run(run_id)

    def check_claim_notice_route(self, run):
        return self.delivery.check_claim_notice_route(run)

    async def send_claim_notice(self, run_id):
        return await self.delivery.send_claim_notice(run_id)

    async def send_reply_notice(self, run_id):
        return await self.delivery.send_reply_notice(run_id)

    async def flush_claim_notices(self, due):
        return await self.delivery.flush_claim_notices(due)

    async def flush_reply_notices(self, due):
        return await self.delivery.flush_reply_notices(due)

    def sync_execution(self, run):
        source = run.get("execution_data_source_id", self.config.execution_data_source_id)
        if source:
            self.notion.sync_execution(source, run, lambda: self.store.put(run))

    def deliver_conversation(self, run):
        return self.delivery.deliver_conversation(run)

    def ensure_user_timeline_entry(self, run, section_id):
        return self.delivery.ensure_user_timeline_entry(run, section_id)

    def handoff_timeline_uncertain(self, run):
        return self.delivery.handoff_timeline_uncertain(run)

    def deliver_timeline(self, run):
        return self.delivery.deliver_timeline(run)

    def reject(self, page, reason):
        current = self.effective_page(self.notion.page(page["id"]))
        if value(current, "状态") != "待办" or task_snapshot(current, "") != task_snapshot(page, ""):
            return
        project = current.get("properties", {}).get("项目", {})
        if project.get("type") == "relation":
            if not any(link["id"] in self.config.projects for link in project.get("relation", [])):
                return
        elif value(current, "执行机器") != self.config.machine_id:
            return
        self.notion.update(page["id"], status="草稿", summary="未接单：" + reason)
        existing_retry = self.store.get_network_retry("card", page["id"])
        if existing_retry and existing_retry["data"].get("source") == "todo_claim":
            self.store.clear_network_retry("card", page["id"])

    def _todo_comments_context(self, page_id, target_agent, history, raw_comments):
        if not raw_comments:
            return [], []
        sent_ids = self.store.sent_comment_ids(page_id)
        steers = {(item["comment"]["id"], item["agent"]): item for item in self.store.steers(page_id)}
        excluded = {
            key[0] for key, item in steers.items()
            if item["status"] in ("steered", "continued", "sending", "uncertain")
        }
        since = datetime.fromisoformat(self.store.comments_since)
        reopen_cutoff = self.page_reopen_cutoff(page_id)
        effective_since = max(since, reopen_cutoff) if reopen_cutoff else since

        def sort_key(comment):
            parsed = parse_iso(comment.get("created_time"))
            return parsed if parsed is not None else datetime.min.replace(tzinfo=timezone.utc)

        visible = []
        consumed = []
        for comment in sorted(raw_comments, key=sort_key):
            cid = comment.get("id")
            if cid in excluded or cid in sent_ids:
                continue
            text = text_of(comment.get("rich_text", []))
            agents = mentioned_agents(text)
            created = parse_iso(comment.get("created_time"))
            is_fresh = created is None or created >= effective_since
            if agents and is_fresh:
                if target_agent in agents:
                    if cid and not self.store.triggered(page_id, cid, target_agent):
                        item = steers.get((cid, target_agent))
                        if item is None or (
                            item["status"] == "followup"
                            and steer_resume_source(history, item["run_id"], target_agent) is not None
                        ):
                            consumed.append(comment)
                    visible.append(comment)
                    continue
                if any(cid and not self.store.triggered(page_id, cid, other) for other in agents):
                    continue
            visible.append(comment)
        return visible, consumed

    async def accept(self, page, trigger=None, agent=None, comments=(), *, supplements=(), background=False,
                     automatic=None, source=None, steer_source=None):
        # Re-read full input immediately before local claim, no shell interpolation.
        self.refresh_projects()
        raw_page = self.notion.page(page["id"])
        if raw_page.get("archived") or raw_page.get("in_trash"):
            return None
        if is_closed_status(raw_page):
            self.record_closed_card(raw_page)
            return None
        self.sync_reopened_card(raw_page)
        if trigger and not automatic:
            reopen_cutoff = self.page_reopen_cutoff(raw_page["id"])
            trigger_created = parse_iso(trigger.get("created_time"))
            if reopen_cutoff is not None and trigger_created is not None and trigger_created < reopen_cutoff:
                return None
        page = self.effective_page(raw_page)
        if self.foreign_child_project(page):
            return
        if background and await self.project_busy(page):
            return
        def decline(reason):
            if automatic:
                raise ValueError(reason)
            if trigger:
                self.comment_problem(page, trigger, agent, reason, checked_page=True)
            else:
                self.reject(page, reason)
            return reason
        reason = self.candidate(page, agent)
        if reason in (WAITING, MANUAL, CLOSED):
            return None
        if reason:
            return decline(reason)
        try:
            body, body_images = self.read_body_and_images(page["id"], start_index=1, source="body")
            parent_body, parent_images = (
                self.read_body_and_images(page["direct_parent"]["id"], start_index=len(body_images) + 1, source="parent")
                if "direct_parent" in page else (None, [])
            )
        except ValueError as error:
            return decline(str(error))
        raw_images = [*body_images, *parent_images]
        history = self.store.history(page["id"])
        if not body.strip() and not trigger and not history:
            return decline("任务正文不能为空")
        snapshot = task_snapshot(page, body)
        target_agent = agent or snapshot["agent"]
        if image_error := self.check_image_capability(target_agent, raw_images):
            return decline(image_error)
        try:
            planned = self.plan_workspace(page, self.config.projects[snapshot["project"]], history=history)
        except ValueError as error:
            return decline(str(error))
        primary = (not trigger) or (target_agent == snapshot["agent"]) or (snapshot["agent"] not in AGENT_NAMES)
        if automatic:
            if source.get("harness") and (value(raw_page, "状态") != "执行中"
                                          or value(raw_page, "最近运行 ID") != source["id"]):
                return None
            if (not self.route_matches(raw_page, source) or
                    not workspace.same_workspace(source, planned)):
                raise ValueError("项目路由或目录已变化")
        try:
            flow = await asyncio.to_thread(
                harness.prepare,
                self.config, planned["project_root"], target_agent, source or (history[-1] if history else {}),
                automatic=automatic, issue=snapshot, trigger=trigger, notion=self.notion,
            )
        except ValueError as error:
            return decline(str(error))
        previous = latest_agent_session_run(history, target_agent)
        if steer_source:
            previous = steer_resume_source(history, steer_source, target_agent)
            if not previous:
                return decline("补充指令所绑定的原会话无法确认")
        if automatic and automatic["kind"] == "续跑":
            previous = self.store.get(automatic["origin"])
            if not previous or not previous.get("session_id") or previous["page_id"] != page["id"] or previous["agent"] != target_agent:
                raise ValueError("发起方原会话缺失")
            if is_session_locked(history, target_agent, previous.get("session_id")):
                raise ValueError("发起方原会话已永久锁定，无法继续；请另建任务卡重新开始")
        if previous and (previous["snapshot"]["project"] != snapshot["project"]
                         or not workspace.same_workspace(previous, planned)):
            return decline("续办的项目或目录已变化；请先人工核对原会话")
        previous_session = (previous.get("session_id") or previous.get("resume_session_id")) if previous else None
        if previous and not previous_session:
            return decline("原 Agent 会话 ID 缺失，不能保证继续同一会话；请人工核对")
        if previous and is_session_locked(history, target_agent, previous_session):
            return decline(f"{target_agent} 原会话已永久锁定，无法继续；请另建任务卡重新开始")
        guide = ""
        if self.config.agent_guide_page_id:
            try:
                guide = self.notion.body(self.config.agent_guide_page_id)
            except ValueError as error:
                return decline("Agent 使用说明读取失败：" + str(error))
        project = copy.deepcopy(self.config.projects[snapshot["project"]])
        project_page_id = project.get("notion_page_id")
        if project_page_id:
            try:
                instructions = self.notion.body(project_page_id)
                if len(instructions.encode("utf-8")) > 64000:
                    raise ValueError("项目指令正文超过 64000 字节，请缩短")
            except ValueError as error:
                return decline("项目指令读取失败：" + str(error))
            current_project = self.notion.page(project_page_id)
            if current_project.get("last_edited_time") != project.get("notion_last_edited_time"):
                log.info("项目配置正在编辑，本轮跳过 %s", snapshot["project"])
                return None
            if "properties" in current_project:
                if (project_worktree_provider(current_project["properties"]) != project.get("workspace_provider")
                        or project_harness(current_project["properties"]) != project.get("harness")):
                    log.info("项目配置正在编辑，本轮跳过 %s", snapshot["project"])
                    return None
            project["instructions"] = instructions
        if len((guide + project.get("instructions", "")).encode("utf-8")) > 64000:
            return decline("使用说明与项目指令合计超过 64000 字节")
        check = self.effective_page(self.notion.page(page["id"]))
        if check.get("archived") or check.get("in_trash"):
            log.info("任务已归档或移入回收站，本轮跳过 %s", page["id"])
            return None
        if is_closed_status(check):
            self.record_closed_card(check)
            log.info("任务已关闭（%s），本轮跳过 %s", value(check, "状态"), page["id"])
            return None
        if not trigger and value(check, "状态") != "待办":
            log.info("任务状态已变更（%s），本轮跳过 %s", value(check, "状态"), page["id"])
            return None
        if fingerprint(task_snapshot(check, body)) != fingerprint(snapshot) or check.get("last_edited_time") != page.get("last_edited_time"):
            log.info("任务正在编辑，本轮跳过 %s", page["id"])
            return None
        if parent_body is not None:
            snapshot["parent"] = {**snapshot["parent"], "body": parent_body}
        run_id = str(uuid.uuid4())
        run_dir = self.config.state_dir / "runs" / run_id
        if background and await self.project_busy(page, planned):
            return None
        resolved_images = []
        in_flight_hashes = []
        try:
            if raw_images:
                try:
                    resolved_images = self.resolve_images(raw_images)
                    in_flight_hashes = [item["sha256"] for item in resolved_images]
                except ValueError as error:
                    return decline(str(error))
                latest = self.notion.page(page["id"])
                if latest.get("archived") or latest.get("in_trash"):
                    log.info("任务已归档或移入回收站，本轮跳过 %s", page["id"])
                    return None
                if is_closed_status(latest):
                    self.record_closed_card(latest)
                    log.info("任务已关闭（%s），本轮跳过 %s", value(latest, "状态"), page["id"])
                    return None
                if not trigger and value(latest, "状态") != "待办":
                    log.info("任务状态已变更（%s），本轮跳过 %s", value(latest, "状态"), page["id"])
                    return None
            if resolved_images:
                keep_keys = ("index", "block_id", "last_edited_time", "caption", "sha256", "media_type")
                body_meta = [{k: item[k] for k in keep_keys} for item in resolved_images if item["source"] == "body"]
                parent_meta = [{k: item[k] for k in keep_keys} for item in resolved_images if item["source"] == "parent"]
                if body_meta:
                    snapshot["images"] = body_meta
                if parent_meta and "parent" in snapshot:
                    snapshot["parent"] = {**snapshot["parent"], "images": parent_meta}
            started_at = now()
            card_retry = self.consume_card_claim_retry(page["id"], trigger=trigger, automatic=automatic)
            trigger_created_at = trigger.get("created_time") if trigger and not automatic else None
            claim_wait_seconds = None
            if trigger_created_at:
                claim_wait_seconds = elapsed_seconds(trigger_created_at, started_at)
            elif card_retry:
                claim_wait_seconds = elapsed_seconds(card_retry["first_failed_at"], started_at)
            listed_comments = None
            initial_comments = {}
            try:
                listed_comments = self.notion.list_comments(page["id"])
                initial_comments["initial_comment_ids"] = [comment["id"] for comment in listed_comments]
            except NotionError as error:
                if not automatic:
                    raise
                log.warning("启动前无法建立评论基线：%s", error)
            run_dir.mkdir(parents=True, mode=0o700)
            run = {"id": run_id, "page_id": page["id"], "phase": "claimed", "snapshot": snapshot,
                   "snapshot_hash": fingerprint(snapshot), "machine": self.config.machine_id,
                   "agent": target_agent, "agent_settings": self.config.agents[target_agent],
                   "project_settings": project,
                   "run_dir": str(run_dir), "started_at": started_at, "delivery_format": "page_timeline",
                   "workspace_guide": {"page_id": self.config.agent_guide_page_id, "content": guide},
                   "resume_session_id": previous_session,
                   **planned, **initial_comments}
            if trigger_created_at:
                run["trigger_created_at"] = trigger_created_at
            if claim_wait_seconds is not None:
                run["claim_wait_seconds"] = round(claim_wait_seconds, 3)
            if card_retry and card_retry.get("attempts", 0) > 0:
                run["claim_retry_attempts"] = card_retry["attempts"]
                run["claim_retry_first_failed_at"] = card_retry["first_failed_at"]
                run["claim_retry_last_failed_at"] = card_retry["last_failed_at"]
                run["claim_retry_last_error"] = card_retry["last_error"]
            if resolved_images:
                run["images"] = resolved_images
            run["execution_data_source_id"] = self.config.execution_data_source_id
            run["primary"] = primary
            run["updates_issue_status"] = True
            if (background or resolved_images) and self.runner is execute and run["agent_settings"].get("live_steer", True):
                run["live_steer"] = True
            if trigger:
                run.update(trigger=trigger, agent=agent, agent_settings=self.config.agents[agent],
                           route_agent=snapshot["agent"], discussion_id=trigger.get("discussion_id"),
                           resume_session_id=previous_session)
                if supplements:
                    run["supplements"] = list(supplements)
            run["permission_policy"] = resolve_permission_policy(
                run["agent"], run["agent_settings"], self.config.permissions
            )
            if trigger and not automatic:
                # Include unaddressed additions made after the scan snapshot, but
                # leave later @ requests to their own serialized dispatch.
                known_ids = {c.get("id") for c in comments}
                known_ids.update(t.get("id") for t in (trigger, *supplements))
                sent_ids = self.store.sent_comment_ids(page["id"])
                excluded_ids = {item["comment"]["id"] for item in self.store.steers(page["id"])
                                if item["status"] in ("steered", "continued", "sending", "uncertain")}
                comments = list(comments) + [c for c in listed_comments
                    if c.get("id") not in known_ids | sent_ids | excluded_ids
                    and not mentioned_agents(text_of(c.get("rich_text", [])))]
                run["context"] = ("\n\n".join(f"{r['agent']}：{readable_answer(r.get('answer', ''))}" for r in history)[-48000:]
                           + "\n\n可见评论：\n" + "\n".join(text_of(c.get("rich_text", [])) for c in comments)[-24000:])
            elif not trigger and not automatic:
                visible_todo, consumed = self._todo_comments_context(
                    page["id"], target_agent, history,
                    listed_comments if listed_comments is not None else comments,
                )
                if consumed:
                    run["consumed_triggers"] = consumed
                if history or visible_todo:
                    parts = []
                    if history:
                        parts.append("\n\n".join(f"{r['agent']}：{readable_answer(r.get('answer', ''))}" for r in history)[-48000:])
                    if visible_todo:
                        parts.append("可见评论：\n" + "\n".join(text_of(c.get("rich_text", [])) for c in visible_todo)[-24000:])
                    run["context"] = "\n\n".join(part for part in parts if part)
            if flow:
                run["harness"] = flow
            if automatic:
                run["automatic"] = automatic
            self.store.put(run, clear_card_retry=True)
        finally:
            self._release_in_flight_images(in_flight_hashes)
        (run_dir / "snapshot.json").write_text(json.dumps(run, ensure_ascii=False, indent=2))
        # Ambiguous claim response leaves a durable claimed record; recovery will reconcile, not launch.
        try:
            stage = claim_flow_stage(run)
            self.notion.update(page["id"], status="执行中", run_id=run_id,
                               summary=format_claim_summary(run),
                               **({"flow_stage": stage} if stage is not None else {}))
        except NotionError:
            # For an automatic claim, a matching remote receipt proves the write landed.
            if not automatic or value(self.notion.page(page["id"]), "最近运行 ID") != run_id:
                run["prelaunch_failure"] = "更新 Notion 接单状态"
                self.store.put(run)
                raise
        if failure := self.launch_failure(run):
            if failure == CLOSED:
                return
            self.seal(run, "启动前派单条件变化，未启动 Agent", prelaunch_failure=failure)
            self.try_deliver(run)
            return
        job = asyncio.create_task(self.run_claimed(run, self.config))
        self.jobs[run_id] = (run, job)
        job.add_done_callback(lambda task: self.finish_job(run_id, task))
        if not background:
            await job

    def launch_failure(self, run):
        page = self.notion.page(run["page_id"])
        if page.get("archived") or page.get("in_trash"):
            return "卡片已归档或移入回收站"
        if self.lifecycle.observe_page(page):
            return CLOSED
        if (value(page, "最近运行 ID") != run["id"] or value(page, "状态") != "执行中"
                or not self.route_matches(page, run)):
            return "核对 Notion 路由与任务状态"
        return None

    async def prepare_worktree(self, run, config):
        if not run.get("workspace_ready"):
            run["workspace_preparing"] = True
            self.store.put(run)
        task = asyncio.create_task(asyncio.to_thread(workspace.prepare, run, child_environment(config)))
        try:
            run.update(await asyncio.shield(task))
        except asyncio.CancelledError:
            # Finish the local Git operation before sealing this run or releasing the worker lock.
            result, = await asyncio.gather(task, return_exceptions=True)
            if isinstance(result, dict):
                run.update(result)
            raise
        except ValueError as error:
            run["workspace_problem"] = str(error)
            raise
        finally:
            run.pop("workspace_preparing", None)
            self.store.put(run)

    def _archive_attempt_logs(self, run_dir: Path, attempt: int):
        for name, suffix in (("events.jsonl", ".jsonl"), ("stderr.log", ".log"), ("last-message.txt", ".txt")):
            src = run_dir / name
            if src.is_file():
                stem = name[:-len(suffix)]
                dst = run_dir / f"{stem}.attempt-{attempt}{suffix}"
                try:
                    src.replace(dst)
                except OSError:
                    pass

    def _sync_execution_retry_summary(self, run, failure, attempt: int, max_attempts: int, delay: float):
        if not updates_issue_status(run) or self.lifecycle.should_skip_progress(run):
            return
        summary = format_execution_retry_summary(run, failure, attempt, max_attempts, delay)
        if not summary:
            return
        try:
            page = self.notion.page(run["page_id"])
            if page.get("archived") or page.get("in_trash"):
                return
            if self.lifecycle.observe_page(page):
                return
            if (value(page, "最近运行 ID") != run["id"]
                    or value(page, "状态") != "执行中"
                    or not self.route_matches(page, run)):
                return
            if value(page, "运行摘要") != summary:
                self.notion.update(run["page_id"], summary=summary)
        except NotionError as error:
            log.warning("自动重试摘要回写失败，继续执行重试：%s", error)

    async def _verify_retry_allowed(self, run):
        """Re-check Notion before an automatic retry; pause on unknown status and never proceed unverified."""
        rechecks = iter(RETRY_VERIFY_DELAYS)
        while True:
            if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                return CLOSED
            try:
                return self.launch_failure(run)
            except NotionError as error:
                try:
                    wait = next(rechecks)
                except StopIteration:
                    log.warning("自动重试前仍无法核实卡片状态，已暂停重试：%s", error)
                    return RETRY_VERIFY_UNKNOWN
                log.warning("自动重试前无法核实卡片状态，暂停 %s 秒后重新核实：%s", wait, error)
                await asyncio.sleep(wait)

    async def run_claimed(self, run, config):
        run_dir = Path(run["run_dir"])
        prelaunch_step = "准备本地任务文件"
        try:
            if run.get("workspace_branch"):
                prelaunch_step = "准备 Git worktree"
                await self.prepare_worktree(run, config)
                prelaunch_step = "核对 Notion 路由与任务状态"
                if failure := self.launch_failure(run):
                    if failure == CLOSED:
                        return
                    self.seal(run, "准备工作区期间派单条件变化，未启动 Agent", prelaunch_failure=failure)
                    self.try_deliver(run)
                    return
                prelaunch_step = "准备本地任务文件"
            if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                return
            # The start row and notice retry independently of the Agent.
            notify = config.comments and not run.get("automatic")
            if notify:
                run.setdefault("comment_operations", {})["claim"] = {"target_discussion_id": run.get("discussion_id")}
            self.store.put(run, stats=self.execution_stats(run), claim_notice=notify)
            if notify:
                self.schedule_claim_notices()
            self.flush_stats(run)
            (run_dir / "project-instructions.txt").write_text(run["project_settings"].get("instructions", ""))
            (run_dir / "workspace-guide.txt").write_text(run["workspace_guide"]["content"])
            agy_settings = config.agents.get("agy")
            agy_enabled = bool(agy_settings and agy_settings.get("enabled", True))
            (run_dir / "prompt.txt").write_text(prompt_for(run, agy_enabled=agy_enabled))
            self.store.put(run)

            original_resume = run.get("resume_session_id")
            max_retries = len(EXECUTION_RETRY_DELAYS)
            attempt = 0
            while True:
                prelaunch_step = "准备启动 Agent CLI"
                try:
                    if self.runner is execute and run.get("live_steer"):
                        await execute(config, run, self.store, register_turn=lambda turn: self.turns.__setitem__(run["id"], turn))
                    else:
                        await self.runner(config, run, self.store)
                except asyncio.CancelledError:
                    if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                        self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                        return
                    self.seal(run, "服务停止，任务中断；请检查保留的工作区和日志",
                              prelaunch_failure=prelaunch_step if run["phase"] == "claimed" else None)
                    raise
                except Exception as error:
                    if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                        self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                        return
                    run["error"] = f"{type(error).__name__}: {error}"
                    if run["phase"] == "claimed":
                        run["prelaunch_failure"] = prelaunch_step
                else:
                    if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                        self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                        return

                final_answer = run.get("final_answer", run.get("answer", ""))
                final_reply = readable_answer(final_answer)
                readable_full = readable_answer(run.get("answer", "")) if "final_answer" in run else final_reply
                candidate_failure = classify_run_failure(
                    run,
                    readable_reply=readable_full,
                    final_readable_reply=final_reply,
                )
                if candidate_failure is None:
                    break

                has_live_steers = any(
                    item["run_id"] == run["id"] and item["status"] in ("sending", "steered", "continued", "uncertain")
                    for item in self.store.steers(run["page_id"])
                )
                safe_retry, skip_reason = can_safely_auto_retry(
                    run,
                    candidate_failure,
                    has_live_steers=has_live_steers,
                    has_partial_answer=bool(readable_full.strip()),
                )
                if safe_retry and attempt < max_retries:
                    delay = EXECUTION_RETRY_DELAYS[attempt]
                    next_attempt = attempt + 1
                    self._sync_execution_retry_summary(run, candidate_failure, next_attempt, max_retries, delay)
                    if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                        self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                        return
                    log.warning(
                        "运行 %s 遇到可安全重放的 %s，将在 %s 秒后核实卡片状态并执行第 %s/%s 次自动重试",
                        run["id"], candidate_failure.code, delay, next_attempt, max_retries,
                    )
                    try:
                        await asyncio.sleep(delay)
                        failure_check = await self._verify_retry_allowed(run)
                    except asyncio.CancelledError:
                        if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                            self.lifecycle.finalize_live_stop(run, prelaunch_step="等待自动重试")
                            return
                        self.seal(run, "服务停止，任务中断；请检查保留的工作区和日志", prelaunch_failure="等待自动重试")
                        raise
                    if failure_check == CLOSED:
                        self.lifecycle.finalize_live_stop(run, prelaunch_step="等待自动重试")
                        return
                    if failure_check == RETRY_VERIFY_UNKNOWN:
                        run["execution_retry_skipped_reason"] = "重试前无法核实卡片状态，已暂停自动重试"
                        break
                    if failure_check:
                        self.seal(run, "自动重试前派单条件变化，未重启 Agent", prelaunch_failure=failure_check)
                        if not self.lifecycle.is_stop_requested(run["id"]):
                            self.try_deliver(run)
                        return
                    attempt = next_attempt
                    run["execution_retry_attempts"] = attempt
                    run.setdefault("execution_retry_history", []).append({
                        "attempt": attempt,
                        "code": candidate_failure.code,
                        "delay_seconds": delay,
                        "at": now(),
                    })
                    self._archive_attempt_logs(run_dir, attempt)
                    self.turns.pop(run["id"], None)
                    self.progress_streams.pop(run["id"], None)
                    for key in (
                        "error", "protocol_error", "protocol_success", "exit_code",
                        "answer", "final_answer", "permission_denied", "side_effects_observed",
                        "progress_seen", "error_events", "malformed_events", "replay_safe",
                        "failure", "startup_diagnostic", "pid", "process_stamp",
                    ):
                        run.pop(key, None)
                    run.pop("session_id", None)
                    if original_resume is not None:
                        run["resume_session_id"] = original_resume
                    run["phase"] = "claimed"
                    self.store.put(run)
                    continue

                if safe_retry and attempt >= max_retries and attempt > 0:
                    run["execution_retry_exhausted"] = True
                elif skip_reason:
                    run["execution_retry_skipped_reason"] = skip_reason
                break
        except asyncio.CancelledError:
            if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                return
            self.seal(run, "服务停止，任务中断；请检查保留的工作区和日志",
                      prelaunch_failure=prelaunch_step if run["phase"] == "claimed" else None)
            raise
        except Exception as error:
            if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                return
            self.seal(run, f"{type(error).__name__}: {error}",
                      prelaunch_failure=prelaunch_step if run["phase"] == "claimed" else None)
        else:
            if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_closed(run["page_id"]):
                self.lifecycle.finalize_live_stop(run, prelaunch_step=prelaunch_step)
                return
            self.seal(run)
        if not self.lifecycle.is_stop_requested(run["id"]):
            self.try_deliver(run)

    def flush_progress(self):
        current_dt = datetime.now(timezone.utc)
        current_time = current_dt.timestamp()
        for run, task in list(self.jobs.values()):
            if task.done() or run["phase"] != "running" or not updates_issue_status(run):
                continue
            if self.lifecycle.should_skip_progress(run):
                continue
            latest = self.store.latest_status_run(run["page_id"])
            if not latest or latest["id"] != run["id"]:
                continue
            stream = self.progress_streams.get(run["id"])
            if stream is None:
                stream = self.progress_streams[run["id"]] = ProgressStream(run["agent"])
            summary = format_running_progress_summary(
                run, stream.summary(Path(run["run_dir"]) / "events.jsonl", current_time)
            )
            if summary is None or summary == run.get("last_progress_summary"):
                continue
            try:
                page = self.notion.page(run["page_id"])
                if (page.get("archived") or page.get("in_trash") or value(page, "状态") != "执行中"
                        or value(page, "最近运行 ID") != run["id"]):
                    continue
                if value(page, "运行摘要") != summary:
                    self.notion.update(run["page_id"], summary=summary)
                run["last_progress_summary"] = summary
                if run.pop("progress_retry", None) is not None:
                    self.store.put(run)
            except NotionError as error:
                failed_at = current_dt.isoformat()
                retry = run.get("progress_retry") or {}
                run["progress_retry"] = {
                    "stage": "进度回写",
                    "attempts": retry.get("attempts", 0) + 1,
                    "first_failed_at": retry.get("first_failed_at") or failed_at,
                    "last_failed_at": failed_at,
                    "last_error": f"{type(error).__name__}: {error}",
                }
                self.store.put(run)
                log.warning("执行进度回写待重试：%s", error)

    async def publish_progress(self):
        while True:
            self.flush_progress()
            await asyncio.sleep(self.config.poll_seconds)

    def record_closed_card(self, page, current_time=None):
        self.lifecycle.record_closed_card(page, current_time=current_time)

    def sync_reopened_card(self, page, current_time=None):
        self.lifecycle.sync_reopened_card(page, current_time=current_time)

    def page_reopen_cutoff(self, page_id):
        return self.lifecycle.page_reopen_cutoff(page_id)

    async def scan(self, dry_run=False, *, background=False):
        if not dry_run:
            checked_pages = await self.lifecycle.reconcile_pending_cards()
            await self.scan_steers(page_cache=checked_pages)
            self.recover(page_cache=checked_pages)
            self.flush_stats(page_cache=checked_pages)
            self.schedule_notices(page_cache=checked_pages)
            self.maybe_prune_image_cache()
            if guarded := [
                run["id"] for run in self.store.all(active=True)
                if self.guards_machine(run, page_cache=checked_pages)
            ]:
                log.warning("运行 %s 的进程可能仍在执行，本轮不接新任务", ", ".join(guarded))
                return []
        try:
            self.refresh_projects(sync=not dry_run)
        except NotionError as error:
            if not dry_run:
                self.record_global_scan_failure("刷新项目配置", error)
            raise
        try:
            status = "待办" if dry_run else None
            if getattr(self.notion, "project_property_type", None) == "relation":
                rows = await asyncio.to_thread(self.notion.query, self.config.machine_id,
                                               project_ids=list(self.config.projects), status=status)
            else:
                rows = await asyncio.to_thread(self.notion.query, self.config.machine_id, status=status)
        except NotionError as error:
            if not dry_run:
                self.record_global_scan_failure("扫描任务列表", error)
            raise
        page_cache = {row["id"].replace("-", ""): row for row in rows}
        claimed_pages = set()
        comments_by_page = {}
        if not dry_run:
            stop = await self.scan_comments(
                rows, background=background, page_cache=page_cache,
                claimed_pages=claimed_pages, comments_by_page=comments_by_page,
            )
            self.clear_global_scan_failure()
            if stop:
                return []
        result = []
        for page in rows:
            if page["id"] in claimed_pages:
                continue
            if value(page, "状态") != "待办" or page.get("archived") or page.get("in_trash"):
                continue
            if not dry_run and page["id"] not in comments_by_page:
                continue
            eligible_before_body = False
            try:
                page = self.effective_page(page, page_cache=page_cache)
                if self.foreign_child_project(page) or (background and await self.project_busy(page)):
                    continue
                reason = self.candidate(page)
                if not reason:
                    eligible_before_body = True
                    if dry_run:
                        try:
                            body, body_images = self.read_body_and_images(page["id"], start_index=1, source="body")
                            parent_images = []
                            if "direct_parent" in page:
                                _, parent_images = self.read_body_and_images(
                                    page["direct_parent"]["id"], start_index=len(body_images) + 1, source="parent"
                                )
                            if not body.strip() and not self.store.history(page["id"]):
                                reason = "任务正文不能为空"
                            elif image_error := self.check_image_capability(assignee(page), [*body_images, *parent_images]):
                                reason = image_error
                        except ValueError as error:
                            reason = str(error)
            except Exception as error:
                # One unreadable card must not stop the rest of the queue.
                log.error("任务 %s 读取失败，本轮跳过：%s: %s", page["id"], type(error).__name__, error)
                if not dry_run and isinstance(error, NotionError):
                    self.record_card_claim_retry(
                        page, error, detail="读取任务", source="todo_claim",
                        known_pending=eligible_before_body,
                    )
                result.append({"id": page["id"], "title": value(page, "任务"), "eligible": False, "reason": f"读取失败：{error}"})
                continue
            entry = {"id": page["id"], "title": value(page, "任务"), "eligible": not bool(reason), "reason": reason}
            result.append(entry)
            if dry_run:
                continue
            if reason == WAITING:
                log.info("任务 %s 等待本地运行对账，本轮跳过", page["id"])
                continue
            if reason in (MANUAL, CLOSED):
                continue
            claimed = len(self.store.history(page["id"]))
            try:
                if reason:
                    self.reject(page, reason)
                    continue
                declined = await self.accept(page, comments=comments_by_page.get(page["id"], ()), background=background)
                if declined:
                    entry.update(eligible=False, reason=declined)
            except Exception as error:
                log.error("任务 %s 处理失败，只影响该任务：%s: %s", page["id"], type(error).__name__, error)
                if not reason:
                    entry.update(eligible=False, reason=f"读取失败：{error}")
                if len(self.store.history(page["id"])) == claimed:
                    if isinstance(error, NotionError) and not reason:
                        self.record_card_claim_retry(
                            page, error, detail="接单准备", source="todo_claim",
                            known_pending=True,
                        )
                    continue
                # Reconcile an uncertain claim before accepting more work.
                break
            if not background and len(self.store.history(page["id"])) != claimed:
                break
        return result

    async def once(self):
        result = await self.scan()
        # The one-shot process may exit after delivering a result. Give any notice already
        # in flight a chance to save its receipt before closing the event loop.
        await self.delivery.wait_for_notices()
        return result

    def recover_steer(self, item):
        prior = self.store.get(item["run_id"])
        if item["status"] == "pending" and (not prior or prior.get("ended_at")):
            self.store.steer_status(item, "followup")
        elif item["status"] == "sending":
            events = Path(prior["run_dir"]) / "events.jsonl" if prior else None
            recovered = None
            if item.get("request_id") is not None and events and events.is_file():
                recovered = next((event["notion_steer"] for event in json_events(events)
                                  if event.get("request_id") == item["request_id"] and
                                  event.get("notion_steer") in ("steered", "continued", "followup", "uncertain")), None)
            if recovered or not prior or not process_alive(prior):
                self.store.steer_status(item, recovered or "uncertain")

    async def scan_steers(self, *, page_cache=None):
        since = datetime.fromisoformat(self.store.comments_since)
        async def scan_one(run, task):
            try:
                await self.scan_live_comments(run, task, since, page_cache=page_cache)
            except Exception as error:
                log.warning("补充指令扫描待重试：%s: %s", type(error).__name__, error)
        await asyncio.gather(*(scan_one(run, task) for run, task in self.jobs.values()))
        for item in self.store.steers(outstanding=True):
            try:
                if self.lifecycle.should_skip_steer_notice(item, page_cache=page_cache):
                    continue
                if item["run_id"] not in self.jobs:
                    self.recover_steer(item)
                await self.steer_notice(item, page_cache=page_cache)
            except Exception as error:
                log.warning("补充指令回执待重试：%s: %s", type(error).__name__, error)

    async def scan_live_comments(self, run, task, since, *, page_cache=None):
        if self.lifecycle.is_stop_requested(run["id"]) or self.lifecycle.is_page_unknown(run["page_id"], page_cache=page_cache):
            return
        page_id, agent = run["page_id"], run["agent"]
        page = await asyncio.to_thread(self.notion.page, page_id)
        if page.get("archived") or page.get("in_trash"):
            return
        if self.lifecycle.observe_page(page):
            return
        if not await asyncio.to_thread(self.route_matches, page, copy.deepcopy(run)):
            return
        if updates_issue_status(run) and (value(page, "最近运行 ID") != run["id"] or
                                          value(page, "状态") not in ("执行中", run.get("target_status"))):
            return
        known = {(item["comment"]["id"], item["agent"]): item for item in self.store.steers(page_id)}
        sent = self.store.sent_comment_ids(page_id)
        trigger_ids = {t["id"] for t in recorded_triggers(run)}
        comments = await asyncio.to_thread(self.notion.list_comments, page_id)
        for comment in comments:
            if (comment["id"] in sent or comment["id"] in trigger_ids or
                    self.store.triggered(page_id, comment["id"], agent)):
                continue
            if not comment_during_run(comment, run, since):
                continue
            text = text_of(comment.get("rich_text", []))
            instruction = re.sub(rf"(?<![A-Za-z0-9_@])@({AGENT_ALIAS_PATTERN})(?![A-Za-z0-9_-])", "", text, flags=re.I)
            if not instruction.strip() or agent not in mentioned_agents(text):
                continue
            key = (comment["id"], agent)
            item = known.get(key)
            if item is None:
                item = {"page_id": page_id, "agent": agent, "run_id": run["id"], "comment": comment,
                        "status": "pending"}
                self.store.put_steer(item)
                known[key] = item
        for item in known.values():
            if item["status"] != "pending" or item["run_id"] != run["id"]:
                continue
            turn = self.turns.get(run["id"])
            if task.done() or not run.get("live_steer"):
                self.store.steer_status(item, "followup")
            elif turn and run["phase"] == "running":
                status = turn.offer(text_of(item["comment"].get("rich_text", [])),
                                    lambda request: self.store.steer_status(item, "sending", request),
                                    lambda result, item=item: self.store.steer_status(item, result))
                if status == "followup":
                    self.store.steer_status(item, status)

    async def steer_notice(self, item, *, page_cache=None):
        if self.lifecycle.should_skip_steer_notice(item, page_cache=page_cache):
            return
        locked_unavailable = False
        if item["status"] == "followup":
            history = self.store.history(item["page_id"])
            if not steer_resume_source(history, item["run_id"], item["agent"]):
                prior = next((run for run in history if run["id"] == item["run_id"]), None)
                if prior and not prior.get("ended_at"):
                    return
                if prior:
                    sid = prior.get("locked_session_id") or prior.get("session_id") or prior.get("resume_session_id")
                    locked_unavailable = bool(
                        prior.get("session_locked")
                        or (prior.get("failure") or {}).get("session_locked")
                        or is_session_locked(history, item["agent"], sid)
                    )
                self.store.steer_status(item, "unavailable")
        messages = {"steered": "补充已送入当前轮。", "followup": "当前轮未接收补充，将沿原会话续聊。",
                    "claimed": "当前轮未接收补充，已交给原会话的续聊任务。",
                    "continued": "补充已由原会话的后续输入处理；调度器不会再投递。",
                    "unavailable": (
                        "当前轮未接收补充，原会话已永久锁定，无法继续；请另建任务卡重新发起。"
                        if locked_unavailable else
                        "当前轮未接收补充，也没有可确认的原会话可续聊；这条补充不会自动重试。请核对后另发新指令。"
                    ),
                    "uncertain": "无法确认补充是否已送达；为避免重复执行，不会自动重投，请核对该轮结果。"}
        if item["status"] not in messages:
            return
        operation = item.setdefault("notice", {})
        if operation.get("comment_id"):
            return
        message = operation.get("message") or item["agent"] + "：" + messages[item["status"]]
        post = getattr(self.notion, "post_comment_async", None)
        params = (item["page_id"], message, operation, lambda: self.store.steer_notice(item, operation),
                  item["comment"].get("discussion_id"))
        if post:
            await post(*params, display_name="调度程序")
        else:
            self.notion.post_comment(*params, display_name="调度程序")

    async def scan_comments(self, rows, *, background, page_cache=None, claimed_pages=None, comments_by_page=None):
        """Scan comments on the current queue snapshot. Return true to stop this scan."""
        since = datetime.fromisoformat(self.store.comments_since)
        current_time = datetime.now(timezone.utc)
        pages = []
        for page in rows:
            if page.get("archived") or page.get("in_trash"):
                continue
            if is_closed_status(page):
                self.record_closed_card(page, current_time)
                continue
            self.sync_reopened_card(page, current_time)
            pages.append(page)

        async def read_comments(page):
            page = await asyncio.to_thread(self.effective_page, page, page_cache=page_cache)
            if self.foreign_child_project(page) or (background and await self.project_busy(page)):
                return None
            comments = await asyncio.to_thread(self.notion.list_comments, page["id"])
            return page, comments

        inflight = {}
        next_to_start = 0

        def refill():
            nonlocal next_to_start
            while next_to_start < len(pages) and len(inflight) < COMMENT_READ_BATCH_SIZE:
                inflight[next_to_start] = asyncio.create_task(read_comments(pages[next_to_start]))
                next_to_start += 1

        refill()
        try:
            for index, page in enumerate(pages):
                refill()
                task = inflight.pop(index)
                try:
                    result = await task
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    result = error
                refill()
                if result is None:
                    continue
                claimed = len(self.store.history(page["id"]))
                try:
                    if isinstance(result, BaseException):
                        raise result
                    page, comments = result
                    if comments_by_page is not None:
                        comments_by_page[page["id"]] = comments
                    if background and await self.project_busy(page):
                        continue
                    if await self.scan_page_comments(page, comments, since, background):
                        if claimed_pages is not None:
                            claimed_pages.add(page["id"])
                        if not background:
                            return True
                except Exception as error:
                    if comments_by_page is not None:
                        comments_by_page.pop(page["id"], None)
                    log.error("任务 %s 评论处理失败，只影响该任务：%s: %s", page["id"], type(error).__name__, error)
                    if len(self.store.history(page["id"])) != claimed:
                        if claimed_pages is not None:
                            claimed_pages.add(page["id"])
                        return True
                    if isinstance(error, NotionError) and not getattr(error, "_recorded_card_claim_retry", False):
                        self.record_card_claim_retry(
                            page, error, detail="读取评论", source="comment_list", known_pending=False
                        )
        finally:
            for task in inflight.values():
                if not task.done():
                    task.cancel()
            if inflight:
                await asyncio.gather(*inflight.values(), return_exceptions=True)
        return False

    async def scan_page_comments(self, page, comments, since, background):
        if is_closed_status(page):
            self.record_closed_card(page)
            return False
        reopen_cutoff = self.page_reopen_cutoff(page["id"])
        effective_since = max(since, reopen_cutoff) if reopen_cutoff else since
        comments = list(comments)
        sent_ids = self.store.sent_comment_ids(page["id"])
        steers = {(item["comment"]["id"], item["agent"]): item for item in self.store.steers(page["id"])}
        visible_ids = {comment["id"] for comment in comments}
        saved_followups = {item["comment"]["id"]: item["comment"] for item in steers.values()
                           if item["status"] == "followup" and item["comment"]["id"] not in visible_ids}
        comments.extend(saved_followups.values())
        comments.sort(key=lambda comment: datetime.fromisoformat(comment["created_time"].replace("Z", "+00:00")))
        excluded = {key[0] for key, item in steers.items() if item["status"] in ("steered", "continued", "sending", "uncertain")}
        history = self.store.history(page["id"])
        visible = []
        pending = []
        for comment in comments:
            if comment["id"] not in excluded:
                visible.append(comment)
            # Personal API tokens can attribute our replies to a person.
            # Receipts distinguish them from that same person's real requests.
            if comment["id"] in sent_ids:
                continue
            created = datetime.fromisoformat(comment["created_time"].replace("Z", "+00:00"))
            if reopen_cutoff is not None and created < reopen_cutoff:
                continue
            agents = mentioned_agents(text_of(comment.get("rich_text", [])))
            if not agents:
                continue
            if comment["id"] not in visible_ids:
                agents = [agent for agent in agents if (comment["id"], agent) in steers]
            visible_count = len(visible)
            for agent in agents:
                if self.store.triggered(page["id"], comment["id"], agent):
                    continue
                item = steers.get((comment["id"], agent))
                if item and item["status"] != "followup":
                    continue
                previous = None if item else next((run for run in reversed(history) if run["agent"] == agent
                                                  and run.get("ended_at") and comment_during_run(comment, run, effective_since)), None)
                if not item and not previous and created < effective_since:
                    continue
                if (reason := self.candidate(page, agent)) in (WAITING, CLOSED):
                    continue
                pending.append({
                    "comment": comment,
                    "agent": agent,
                    "item": item,
                    "previous": previous,
                    "reason": reason,
                    "visible_count": visible_count,
                })

        def resolve_source(entry):
            entry_agent = entry["agent"]
            steer_run_id = (entry["item"]["run_id"] if entry["item"]
                            else (entry["previous"]["id"] if entry["previous"] else None))
            if steer_run_id is not None:
                source = steer_resume_source(history, steer_run_id, entry_agent)
                return ("unavailable", None) if source is None else ("session", source["id"])
            normal = latest_agent_session_run(history, entry_agent)
            return ("session", normal["id"] if normal else None)

        index = 0
        while index < len(pending):
            entry = pending[index]
            comment, agent, item, previous, reason = (
                entry["comment"], entry["agent"], entry["item"], entry["previous"], entry["reason"]
            )
            if previous:
                item = {"page_id": page["id"], "agent": agent, "run_id": previous["id"],
                        "comment": comment, "status": "followup"}
                self.store.put_steer(item)
                entry["item"] = item
            if item and not steer_resume_source(history, item["run_id"], agent):
                await self.steer_notice(item)
                index += 1
                continue
            if reason:
                self.comment_problem(page, comment, agent, reason)
                if self.store.is_card_closed(page["id"]):
                    return False
                index += 1
                continue
            batch = [entry]
            primary_source = resolve_source(entry)
            while index + len(batch) < len(pending):
                nxt = pending[index + len(batch)]
                if nxt["agent"] != agent or nxt["reason"] or resolve_source(nxt) != primary_source:
                    break
                batch.append(nxt)
            for extra in batch[1:]:
                if extra["previous"]:
                    extra_item = {"page_id": page["id"], "agent": agent, "run_id": extra["previous"]["id"],
                                  "comment": extra["comment"], "status": "followup"}
                    self.store.put_steer(extra_item)
                    extra["item"] = extra_item
            batch_comments = [e["item"]["comment"] if e["item"] else e["comment"] for e in batch]
            batch_ids = {c["id"] for c in batch_comments}
            context_comments = [c for i, c in enumerate(visible) if c["id"] not in batch_ids
                                and (i < batch[-1]["visible_count"]
                                     or not mentioned_agents(text_of(c.get("rich_text", []))))]
            steer_source = next((e["item"]["run_id"] for e in batch if e["item"]), None)
            try:
                await self.accept(page, batch_comments[0], agent, context_comments,
                                  supplements=batch_comments[1:], background=background,
                                  steer_source=steer_source)
            except ValueError as error:
                self.comment_problem(page, batch_comments[0], agent, str(error))
            except NotionError as error:
                if len(self.store.history(page["id"])) == len(history):
                    self.record_card_claim_retry(
                        page, error, detail="评论接单", source="comment_claim",
                        known_pending=True, trigger_created_at=batch_comments[0].get("created_time"),
                    )
                raise
            if self.store.triggered(page["id"], batch_comments[0]["id"], agent):
                for e in batch:
                    e_item = e["item"]
                    if e_item and not e_item.get("notice", {}).get("comment_id"):
                        e_item["status"] = "claimed"
                        await self.steer_notice(e_item)
                return True
            if self.store.is_card_closed(page["id"]):
                return False
            index += len(batch)
        if not any(not entry["reason"] for entry in pending):
            existing_retry = self.store.get_network_retry("card", page["id"])
            if existing_retry and existing_retry["data"].get("source") in ("comment_list", "comment_claim"):
                self.store.clear_network_retry("card", page["id"])
        return await self.scan_actions(page, background, reopen_cutoff=reopen_cutoff)

    async def scan_actions(self, page, background, *, reopen_cutoff=None):
        if is_closed_status(page):
            return False
        history = self.store.history(page["id"])
        if any(r["phase"] != "complete" for r in history):
            return False
        for source in history:
            if source.get("resolution") or source.get("actions_suppressed"):
                continue
            if reopen_cutoff is not None:
                source_time = parse_iso(source.get("ended_at")) or parse_iso(source.get("started_at"))
                if source_time is not None and source_time < reopen_cutoff:
                    continue
            if source.get("harness") and (source is not history[-1] or value(page, "状态") != "执行中"
                                          or value(page, "最近运行 ID") != source["id"]):
                continue
            for action in source.get("actions", []):
                kind, agent = action["kind"], action["agent"]
                key = f'auto:{source["id"]}:{kind}'
                if self.store.triggered(page["id"], key, agent):
                    continue
                if "stopped" not in action:
                    trigger = {"id": key, "discussion_id": source.get("discussion_id")}
                    automatic = {"kind": kind, "sender": source["agent"], "source": source["id"]}
                    if kind == "续跑":
                        automatic["origin"] = action["origin"]
                    task = ("发起方本轮回复：" + readable_answer(source["answer"])[-48000:]
                            + "\n本次交办：" + action["task"])
                    if source.get("automatic") and not source.get("harness"):
                        task = "上一轮交办：" + source["automatic"]["task"] + "\n" + task
                    automatic["task"] = action["task"]
                    trigger["rich_text"] = [{"plain_text": task}]
                    try:
                        await self.accept(page, trigger, agent, background=background, automatic=automatic, source=source)
                    except ValueError as error:
                        if self.store.triggered(page["id"], key, agent):
                            raise
                        action["stopped"] = str(error)
                        self.store.put(source)
                    else:
                        if self.store.is_card_closed(page["id"]):
                            return False
                        return self.store.triggered(page["id"], key, agent)
                if source.get("harness"):
                    current = self.notion.page(page["id"])
                    if (value(current, "最近运行 ID") == source["id"] and value(current, "状态") == "执行中"
                            and not current.get("archived") and not current.get("in_trash")):
                        sync_run_workflow_history(self.notion, self.store, source)
                        stage = stopped_flow_stage(source)
                        self.notion.update(page["id"], status="需处理", summary="流程暂停：" + action["stopped"][:150],
                                           **({"flow_stage": stage} if stage is not None else {}))
                    return False
                notice = "stop-" + kind
                if not source.get("comment_operations", {}).get(notice, {}).get("comment_id"):
                    self.conversation_message(source, notice, f'自动{kind}停止：{action["stopped"]}。可手动 @ Agent 继续。',
                                              source.get("discussion_id"))
        return False

    def comment_problem(self, page, comment, agent, reason, *, checked_page=False):
        if not checked_page:
            latest = self.notion.page(page["id"])
            if latest.get("archived") or latest.get("in_trash"):
                return
            if is_closed_status(latest):
                self.record_closed_card(latest)
                return
        key = "comment-problem:" + page["id"] + ":" + comment["id"] + ":" + agent + ":" + reason
        operation = self.store.metadata(key) or {}
        notice = (
            f"{agent} 暂未接单：{reason}。"
            if "永久锁定" in reason
            else f"{agent} 暂未接单：{reason}。修正后会自动重试。"
        )
        self.notion.post_comment(page["id"], notice, operation,
                                 lambda: self.store.save_metadata(key, operation), comment.get("discussion_id"),
                                 display_name="调度程序")

    async def serve(self):
        log.info("服务启动：机器 %s，每 %s 秒扫描一次", self.config.machine_id, self.config.poll_seconds)
        failures = 0
        progress_job = asyncio.create_task(self.publish_progress())
        try:
            while True:
                try:
                    refreshed = load(self.config.path)
                    if refreshed.state_dir != self.config.state_dir or refreshed.machine_id != self.config.machine_id or refreshed.data_source_id != self.config.data_source_id:
                        raise ValueError("修改机器名、state_dir 或任务库后请重启服务")
                    self.config = refreshed
                    await self.scan(background=True)
                    log.info("扫描完成：本机项目 %s", ", ".join(p.get("name", k) for k, p in self.config.projects.items()) or "无")
                    failures = 0
                    delay = self.config.poll_seconds
                except Exception as error:
                    if isinstance(error, NotionError) and not getattr(error, "_recorded_global_scan_failure", False):
                        self.record_global_scan_failure("扫描看板", error)
                    failures += 1
                    delay = scan_retry_delay(self.config.poll_seconds, failures, error)
                    log.error("扫描失败，%s 秒后重试：%s: %s", delay, type(error).__name__, error)
                await asyncio.sleep(delay)
        finally:
            jobs = [progress_job, *(job for _, job in self.jobs.values()), *self.delivery.pending_tasks()]
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
