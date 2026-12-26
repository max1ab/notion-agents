import asyncio
import copy
import http.client
import io
import json
import os
import subprocess
import tempfile
import threading
import tomllib
import unittest
import urllib.error
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from notion_agent import cli, workspace
from notion_agent.config import initial, load, save
from notion_agent.harness_display import (
    FLOW_STAGE_PROPERTY,
    WORKFLOW_HISTORY_SECTION_TITLE,
    WORKFLOW_WAITING_PREFIX,
)
from notion_agent.markdown import TIMELINE_SECTION_TITLE, heading_block, paragraph_block, timeline_entry_block
from notion_agent.notion import (Notion, NotionError, NotionRequestRejected, CommentWriteUncertain,
                                 ExecutionWriteUncertain, PROJECTS_SCHEMA_TTL_SECONDS,
                                 READ_TIMEOUT_SECONDS, WRITE_TIMEOUT_SECONDS,
                                 project_worktree_provider, rich, text_of, value)
from notion_agent.runners import command, live_command, execute, parse_events, child_environment, task_instructions
from notion_agent.store import Store, instance_lock
from notion_agent.worker import (Worker, outcome, readable_answer, mentioned_agents, prompt_for,
                                 scan_retry_delay)


def page(machine="test-machine", agent="Codex", kind="调研"):
    props = {"任务": {"type": "title", "title": rich("测试任务")},
             "最近运行 ID": {"type": "rich_text", "rich_text": []},
             "运行摘要": {"type": "rich_text", "rich_text": []}}
    for key, val in {"状态": "待办", "执行机器": machine, "执行 Agent": agent, "类型": kind, "项目": "demo", "优先级": "高"}.items():
        t = "status" if key == "状态" else "select"
        props[key] = {"type": t, t: {"name": val}}
    return {"id": "page-1", "properties": props, "last_edited_time": "2026-11-18T00:00:00Z"}


class FakeNotion:
    def __init__(self, p):
        self.p = p
        self.extra_pages = {}
        self.blocks = {}
        self.page_blocks = {}
        self._block_seq = 0
        self.comments = {}
        self.comment_names = {}
        self.fail_delivery_once = False
        self.body_text = "请输出测试报告，验收：给出结论。"
        self.writes = []
        self.flow_stage_writes = []
        self.flow_stage_enabled = True
        self.fail_workflow_history_once = False
        self.timing_writes = []
        self.execution_records = {}
        self.execution_writes = []
        self.execution_creates = []
        self.missing = set()
        self.stats_down = False

    def sync_execution(self, source, run, persist):
        if self.stats_down:
            raise NotionError("Notion POST data_sources/records/query: HTTP 502")
        if "execution_record" not in run:
            self.execution_creates.append(run["id"])
        operation = run.setdefault("execution_record", {"source_id": source, "page_id": "record-" + run["id"]})
        persist()
        self.execution_records[run["id"]] = {"start": run["started_at"], "end": run.get("ended_at"),
                                             "result": run.get("target_status", "执行中"), "page_id": operation["page_id"]}
        self.execution_writes.append(copy.deepcopy(self.execution_records[run["id"]]))
        if getattr(self, "fail_execution_once", False) and run.get("ended_at"):
            self.fail_execution_once = False
            raise NotionError("record update response lost")
        return operation["page_id"]

    def update_timings(self, page_id, stats):
        if self.stats_down:
            raise NotionError(f"Notion PATCH pages/{page_id}: HTTP 502")
        self.timing_writes.append(copy.deepcopy(stats))
        if stats:
            for name, key in {"最近耗时（秒）": "latest_seconds", "累计耗时（秒）": "total_seconds", "执行次数": "execution_count"}.items():
                self.card(page_id)["properties"][name] = {"type": "number", "number": stats[key]}

    def query(self, machine, project_ids=None, status="待办"):
        rows = []
        for card in (self.p, *self.extra_pages.values()):
            if card["id"] in self.missing or card.get("in_trash"):
                continue
            if project_ids is not None:
                ids = [x["id"] for x in card.get("properties", {}).get("项目", {}).get("relation", [])]
                parent = getattr(self, "parent_property", None)
                inherits = not ids and bool(value(card, parent))
                if not set(ids).intersection(project_ids) and not inherits:
                    continue
            if status is None or value(card, "状态") == status:
                rows.append(copy.deepcopy(card))
        return rows

    def list_comments(self, page_id):
        return getattr(self, "incoming_comments", []) if page_id == self.p["id"] else []

    def comment_author_is_bot(self, comment):
        return comment.get("created_by", {}).get("type") == "bot"

    def card(self, page_id):
        return self.extra_pages.get(page_id, self.p)

    def page(self, page_id):
        if page_id in self.missing:
            raise NotionError(f"Notion GET pages/{page_id}: HTTP 404")
        return copy.deepcopy(self.card(page_id))

    def body(self, _):
        return self.body_text

    def update(self, page_id, status=None, run_id=None, summary=None, flow_stage=None):
        self.writes.append((status, run_id, summary))
        if flow_stage is not None and self.flow_stage_enabled:
            self.flow_stage_writes.append((page_id, flow_stage))
        for key, val in (("状态", status), ("最近运行 ID", run_id), ("运行摘要", summary)):
            if val is not None:
                t = "status" if key == "状态" else "rich_text"
                self.card(page_id)["properties"][key] = {"type": t, t: {"name": val} if t == "status" else rich(val)}
        if flow_stage is not None and self.flow_stage_enabled:
            self.card(page_id)["properties"][FLOW_STAGE_PROPERTY] = {"type": "rich_text", "rich_text": rich(flow_stage)}

    def result_chunk(self, page_id, marker, text):
        self.blocks.setdefault(marker, text)
        if self.fail_delivery_once:
            self.fail_delivery_once = False
            raise NotionError("写入成功但响应丢失")
        return marker

    def comment(self, page_id, marker, text):
        self.comments.setdefault(marker, text)

    def post_comment(self, page_id, message, operation, persist, discussion_id=None, display_name=None):
        if operation.get("comment_id"):
            return operation["comment_id"], operation["remote_discussion_id"]
        if "fake_key" not in operation:
            operation["fake_key"] = "comment-" + str(len(self.comments))
            persist()
        key = operation["fake_key"]
        self.comments.setdefault(key, message)
        self.comment_names[key] = display_name
        if self.fail_delivery_once and display_name != "调度程序":
            self.fail_delivery_once = False
            raise NotionError("comment response lost")
        thread = discussion_id or "thread-" + key
        operation.update(comment_id=key, remote_discussion_id=thread)
        persist()
        return key, thread

    async def post_comment_async(self, *args, **kwargs):
        return self.post_comment(*args, **kwargs)

    def _materialize_blocks(self, parent_id, nodes):
        bucket = self.page_blocks.setdefault(parent_id, [])
        created = []
        for node in nodes:
            self._block_seq += 1
            bid = f"blk-{self._block_seq}"
            sub = node.get("_children")
            kind = node["type"]
            body = copy.deepcopy(node[kind])
            inline_kids = body.pop("children", None)
            blk = {"object": "block", "id": bid, "type": kind, kind: body, "has_children": bool(sub or inline_kids)}
            bucket.append(blk)
            created.append(bid)
            if inline_kids:
                self._materialize_blocks(bid, inline_kids)
            if sub:
                self._materialize_blocks(bid, sub)
        return created

    def ensure_timeline_section(self, page_id):
        for blk in self.page_blocks.get(page_id, []):
            if (blk["type"] == "heading_2"
                    and text_of(blk["heading_2"].get("rich_text", [])) == TIMELINE_SECTION_TITLE):
                return blk["id"]
        return self._materialize_blocks(
            page_id, [heading_block(2, TIMELINE_SECTION_TITLE, toggleable=True)]
        )[0]

    def ensure_workflow_history_section(self, page_id, *, operation=None, persist=None):
        if operation is not None and operation.get("section_id"):
            return operation["section_id"]
        for blk in self.page_blocks.get(page_id, []):
            if (blk["type"] == "heading_2"
                    and text_of(blk["heading_2"].get("rich_text", [])) == WORKFLOW_HISTORY_SECTION_TITLE):
                if operation is not None and persist is not None:
                    operation["section_id"] = blk["id"]
                    persist()
                return blk["id"]
        section_id = self._materialize_blocks(
            page_id, [heading_block(2, WORKFLOW_HISTORY_SECTION_TITLE, toggleable=True)]
        )[0]
        if operation is not None and persist is not None:
            operation["section_id"] = section_id
            persist()
        return section_id

    def sync_workflow_history_entry(self, page_id, entry_line, waiting_line, operation, persist):
        if operation.get("entry_written") and operation.get("waiting_text") == waiting_line:
            return
        if self.fail_workflow_history_once:
            self.fail_workflow_history_once = False
            raise NotionError("workflow history write lost")
        section_id = self.ensure_workflow_history_section(page_id, operation=operation, persist=persist)
        existing = self.page_blocks.setdefault(section_id, [])
        entry_block = paragraph_block(entry_line, color="default", parse_md=False)
        waiting_block = paragraph_block(waiting_line, color="gray", parse_md=False) if waiting_line else None
        if not operation.get("entry_written"):
            if (existing and existing[-1]["type"] == "paragraph"
                    and text_of(existing[-1]["paragraph"].get("rich_text", [])).startswith(WORKFLOW_WAITING_PREFIX)):
                existing[-1]["paragraph"] = copy.deepcopy(entry_block["paragraph"])
                operation["entry_block_id"] = existing[-1]["id"]
                operation["entry_written"] = True
                persist()
            else:
                created = self._materialize_blocks(section_id, [entry_block])
                operation["entry_block_id"] = created[0]
                operation["entry_written"] = True
                persist()
        if waiting_block is None or operation.get("waiting_text") == waiting_line:
            return
        entry_block_id = operation.get("entry_block_id")
        if (existing and existing[-1]["id"] != entry_block_id
                and existing[-1]["type"] == "paragraph"
                and text_of(existing[-1]["paragraph"].get("rich_text", [])).startswith(WORKFLOW_WAITING_PREFIX)):
            existing[-1]["paragraph"] = copy.deepcopy(waiting_block["paragraph"])
            operation["waiting_block_id"] = existing[-1]["id"]
            operation["waiting_text"] = waiting_line
            persist()
            return
        created = self._materialize_blocks(section_id, [waiting_block])
        operation["waiting_block_id"] = created[0]
        operation["waiting_text"] = waiting_line
        persist()

    def workflow_history_lines(self, page_id="page-1"):
        for blk in self.page_blocks.get(page_id, []):
            if (blk["type"] == "heading_2"
                    and text_of(blk["heading_2"].get("rich_text", [])) == WORKFLOW_HISTORY_SECTION_TITLE):
                return [
                    text_of(child.get(child["type"], {}).get("rich_text", []))
                    for child in self.page_blocks.get(blk["id"], [])
                ]
        return []

    def append_timeline_entry(self, section_id, author, meta, text, operation, persist):
        if operation.get("written"):
            return
        if "entry_id" not in operation:
            operation["entry_id"] = self._materialize_blocks(
                section_id, [timeline_entry_block(author, meta, text)]
            )[0]
            persist()
        if self.fail_delivery_once and author != "用户":
            self.fail_delivery_once = False
            raise NotionError("timeline response lost")
        operation["written"] = True
        persist()

    def timeline_text(self, page_id="page-1"):
        def walk(parent_id):
            parts = []
            for blk in self.page_blocks.get(parent_id, []):
                kind = blk["type"]
                data = blk.get(kind, {})
                if kind == "table_row":
                    parts.append(" | ".join(text_of(c) for c in data.get("cells", [])))
                else:
                    t = text_of(data.get("rich_text", []))
                    if t:
                        parts.append(t)
                if blk["id"] in self.page_blocks:
                    parts.extend(walk(blk["id"]))
            return parts
        return "\n".join(walk(page_id))


class RemoteCommentNotion(FakeNotion):
    """Runs the real comment reconciliation against an in-memory comments API."""
    def __init__(self, p):
        super().__init__(p)
        self.remote = []
        self.posts = []
        self.hidden = []
        self.claim_fault = None
        self.reply_fault = None  # "lost": written, response lost; "vanished": also resolved before reconciling

    def request(self, method, path, body=None):
        if path == "users/me":
            return {"id": "integration"}
        if method == "GET":
            page_id = path.split("block_id=")[1].split("&")[0]
            return {"results": [c for c in self.remote if c["page"] == page_id], "has_more": False}
        page_id = body.get("parent", {}).get("page_id") or next(
            c["page"] for c in self.remote if c["discussion_id"] == body["discussion_id"])
        self.posts.append((page_id, body))
        name = body["display_name"]["custom"]["name"]
        if name == "调度程序":
            fault, self.claim_fault = self.claim_fault, None
        else:
            fault, self.reply_fault = self.reply_fault, None
        if fault == "rejected":
            raise NotionRequestRejected("Notion POST comments: HTTP 403")
        comment = {"id": f"remote-{len(self.posts)}", "page": page_id,
                   "discussion_id": body.get("discussion_id") or f"thread-{len(self.posts)}",
                   "created_by": {"id": "integration"}, "rich_text": body["rich_text"],
                   "display_name": {"resolved_name": name}}
        self.remote.append(comment)
        if fault:
            if fault == "vanished":
                self.remote.remove(comment)
                self.hidden.append(comment)
            raise NotionError("Notion POST comments: 网络错误或响应不确定")
        return comment

    comment_requests = Notion.comment_requests
    post_comment = Notion.post_comment
    post_comment_async = Notion.post_comment_async


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.path = self.root / "config.toml"
        data = initial()
        data.update(machine_id="test-machine", state_dir=str(self.root / "state"))
        data["agents"]["Codex"]["command"] = "/usr/bin/true"
        data["projects"] = {"demo": {"path": str(self.root)}}
        save(data, self.path)
        self.config = load(self.path)
        self.store = Store(self.config.state_dir)
        self.notion = FakeNotion(page())
        self.calls = 0

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    async def fake_runner(self, config, run, store):
        self.calls += 1
        run.update(exit_code=0, protocol_success=True, session_id="actual-session",
                   answer='结论：通过。\n{"task_outcome":"ready_for_review","tests":"模拟验证通过","limitations":"无"}')

    def worker(self):
        return Worker(self.config, self.notion, self.store, self.fake_runner)

    def notice_first_worker(self):
        worker = self.worker()

        async def runner(config, run, store):
            await worker.claim_notice_task
            await self.fake_runner(config, run, store)

        worker.runner = runner
        return worker

    def enable_claude(self):
        self.config.agents["Claude Code"].update(command="/usr/bin/true", enabled=True)

    def enable_fake_worktrees(self, *, write_config=True):
        if write_config:
            (self.root / ".notion-agent.toml").write_text('[workspace]\nprovider = "worktree"\n')
        created = {}
        base = "a" * 40

        def git(root, env, *args, failure):
            if args == ("rev-parse", "--show-toplevel"):
                resolved = Path(root).resolve()
                for path in tuple(created):
                    wt = Path(path).resolve()
                    if resolved == wt or resolved.is_relative_to(wt):
                        return str(wt) + "\n"
                return str(self.root.resolve()) + "\n"
            if args == ("rev-parse", "--path-format=absolute", "--git-common-dir"):
                return str(self.root / ".git") + "\n"
            if args == ("worktree", "list", "--porcelain", "-z"):
                return "".join(f"worktree {path}\0HEAD {base}\0branch refs/heads/{branch}\0\0"
                               for path, branch in tuple(created.items()))
            if args == ("rev-parse", "--verify", "HEAD^{commit}"):
                return base + "\n"
            operation, add, flag, branch, separator, path, commit = args
            self.assertEqual((operation, add, flag, separator, commit), ("worktree", "add", "-b", "--", base))
            self.assertNotIn(path, created)
            Path(path).mkdir()
            (Path(path) / ".git").write_text("fake git registration")
            created[path] = branch
            return ""

        patcher = patch("notion_agent.workspace._git", side_effect=git)
        patcher.start()
        self.addCleanup(patcher.stop)
        return created

    async def test_same_project_worktrees_run_concurrently_and_keep_project_checkout_untouched(self):
        created = self.enable_fake_worktrees()
        projects = self.relation_project()
        other = copy.deepcopy(self.notion.p)
        other["id"] = "page-2"
        self.notion.extra_pages[other["id"]] = other
        child = self.root / "direct-child"
        child.mkdir()
        sibling = self.root / "direct-sibling"
        sibling.mkdir()
        projects["project-direct"] = {**projects["project-1"], "path": str(child), "notion_page_id": "project-direct"}
        projects["project-sibling"] = {**projects["project-1"], "path": str(sibling), "notion_page_id": "project-sibling"}
        direct = copy.deepcopy(other)
        direct["id"] = "page-direct"
        direct["properties"]["项目"]["relation"] = [{"id": "project-direct"}]
        self.notion.extra_pages[direct["id"]] = direct
        direct_sibling = copy.deepcopy(other)
        direct_sibling["id"] = "page-direct-sibling"
        direct_sibling["properties"]["项目"]["relation"] = [{"id": "project-sibling"}]
        self.notion.extra_pages[direct_sibling["id"]] = direct_sibling
        main_file = self.root / "user-edits.txt"
        main_file.write_text("未提交的用户改动")
        started, release = asyncio.Queue(), asyncio.Event()

        async def runner(config, run, store):
            if run.get("workspace_branch"):
                (Path(run["workspace"]) / "agent.txt").write_text(run["page_id"])
            started.put_nowait(run)
            await release.wait()
            await self.fake_runner(config, run, store)

        worker = Worker(self.config, self.notion, self.store, runner)
        await worker.scan(background=True)
        jobs = [job for _, job in worker.jobs.values()]
        try:
            runs = [await asyncio.wait_for(started.get(), 5) for _ in range(3)]
            running = {r["page_id"] for r in runs}
            self.assertIn(running, ({"page-1", "page-2", "page-direct"},
                                    {"page-1", "page-2", "page-direct-sibling"}))
            self.assertEqual(len(created), 2)
            # Another direct card in a sibling subdirectory of the same Git worktree still serializes.
            waiting = direct_sibling if "page-direct" in running else direct
            self.assertEqual(value(waiting, "状态"), "待办")
            worktree_runs = [r for r in runs if r["page_id"] in {"page-1", "page-2"}]
            for run in worktree_runs:
                target = Path(run["workspace"])
                self.assertEqual(target.parent, self.config.state_dir / "worktrees")
                self.assertEqual((target / "agent.txt").read_text(), run["page_id"])
                self.assertEqual(run["project_root"], str(self.root.resolve()))
                self.assertIn("不修改项目参考目录", (Path(run["run_dir"]) / "prompt.txt").read_text())
            self.assertEqual(main_file.read_text(), "未提交的用户改动")
            self.assertFalse((self.root / "agent.txt").exists())
        finally:
            release.set()
            await asyncio.gather(*jobs)
            if worker.claim_notice_task:
                await worker.claim_notice_task
        for run in worktree_runs:
            card = self.notion.card(run["page_id"])
            self.assertEqual(value(card, "状态"), "待我验收")
            self.assertIn(run["workspace_branch"], value(card, "运行摘要"))
            self.assertIn(run["workspace"], self.store.get(run["id"])["timeline_answer"])

    async def test_worktree_merge_comment_keeps_source_branch_and_requires_explicit_approval(self):
        self.enable_fake_worktrees()
        worker = self.worker()
        await worker.scan()
        self.incoming("@codex 合并到 main", "merge-worktree")
        await worker.scan()
        if worker.claim_notice_task:
            await worker.claim_notice_task
        first, resumed = self.store.history("page-1")
        self.assertEqual(resumed["workspace"], first["workspace"])
        prompt = (Path(resumed["run_dir"]) / "prompt.txt").read_text()
        self.assertIn(first["workspace_branch"], prompt)
        self.assertIn("@codex 合并到 main", prompt)
        self.assertIn("仅当用户本轮明确要求合并时", prompt)
        self.assertIn("保留本卡 worktree 和分支，不自动推送", prompt)

    async def test_worktree_resumes_after_reopening_store_and_missing_worktree_is_not_recreated(self):
        created = self.enable_fake_worktrees()
        self.relation_project()
        self.enable_claude()
        worker = self.worker()
        await worker.scan()
        if worker.claim_notice_task:
            await worker.claim_notice_task
        first, = self.store.all()
        target = Path(first["workspace"])
        (target / "uncommitted.txt").write_text("保留")

        self.store.db.close()
        self.store = Store(self.config.state_dir)
        worker = self.worker()
        self.incoming("@codex 续办原任务", "resume-worktree")
        await worker.scan()
        _, resumed = self.store.history(first["page_id"])
        self.assertEqual(resumed["resume_session_id"], "actual-session")
        self.assertEqual(resumed["workspace"], first["workspace"])
        self.assertEqual(resumed["workspace_base"], first["workspace_base"])
        self.assertEqual((target / "uncommitted.txt").read_text(), "保留")
        self.assertEqual(len(created), 1)

        self.incoming("@claude 审查原工作区", "review-worktree")
        await worker.scan()
        review = self.store.history(first["page_id"])[-1]
        self.assertEqual(review["agent"], "Claude Code")
        self.assertIsNone(review["resume_session_id"])
        self.assertEqual(review["workspace"], first["workspace"])
        self.assertEqual(len(created), 1)

        target.rename(target.with_name("manually-moved"))
        self.incoming("@codex 工作区已移动", "missing-worktree")
        await worker.scan()
        last = self.store.history(first["page_id"])[-1]
        self.assertEqual(self.calls, 3)
        self.assertFalse(target.exists())
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertIn("原 worktree 已不存在", last["timeline_answer"])
        if worker.claim_notice_task:
            await worker.claim_notice_task

    async def test_enabling_worktrees_does_not_move_existing_direct_sessions(self):
        worker = self.worker()
        await worker.scan()
        created = self.enable_fake_worktrees()
        self.incoming("@codex 续办已有任务", "prior-direct")
        await worker.scan()
        self.assertEqual(self.calls, 2)
        self.assertFalse(created)
        first, resumed = self.store.history("page-1")
        self.assertEqual(resumed["workspace"], first["workspace"])
        self.assertEqual(resumed["workspace_provider"], "direct")
        self.assertIsNone(resumed.get("workspace_branch"))
        self.assertEqual(resumed["resume_session_id"], "actual-session")
        if worker.claim_notice_task:
            await worker.claim_notice_task

    async def test_notion_worktree_checkbox_precedence_and_live_toggle_without_restart(self):
        created = self.enable_fake_worktrees(write_config=False)
        projects = self.relation_project()
        # 1) Notion Worktree=True forces built-in worktree even when .notion-agent.toml sets direct.
        (self.root / ".notion-agent.toml").write_text('[workspace]\nprovider = "direct"\n')
        projects["project-1"]["worktree"] = True

        card2 = copy.deepcopy(self.notion.p)
        card2["id"] = "page-2"
        self.notion.extra_pages[card2["id"]] = card2
        started, release = asyncio.Queue(), asyncio.Event()

        async def runner(config, run, store):
            started.put_nowait(run)
            await release.wait()
            await self.fake_runner(config, run, store)

        worker = Worker(self.config, self.notion, self.store, runner)
        await worker.scan(background=True)
        jobs = [job for _, job in worker.jobs.values()]
        try:
            runs = [await asyncio.wait_for(started.get(), 5) for _ in range(2)]
            self.assertEqual({r["page_id"] for r in runs}, {"page-1", "page-2"})
            self.assertEqual(len(created), 2)
            self.assertTrue(all(r["workspace_provider"] == "worktree" for r in runs))
        finally:
            release.set()
            await asyncio.gather(*jobs)
            if worker.claim_notice_task:
                await worker.claim_notice_task

        # 2) Unchecking Worktree in Notion without restarting preserves .notion-agent.toml worktree.
        (self.root / ".notion-agent.toml").write_text('[workspace]\nprovider = "worktree"\n')
        projects["project-1"]["worktree"] = False
        card3 = copy.deepcopy(self.notion.p)
        card3["id"] = "page-3"
        card3["properties"]["状态"]["status"]["name"] = "待办"
        card3["properties"]["最近运行 ID"]["rich_text"] = []
        card4 = copy.deepcopy(card3)
        card4["id"] = "page-4"
        self.notion.extra_pages.update({"page-3": card3, "page-4": card4})

        started2, release2 = asyncio.Queue(), asyncio.Event()

        async def runner2(config, run, store):
            started2.put_nowait(run)
            await release2.wait()
            await self.fake_runner(config, run, store)

        worker.runner = runner2
        await worker.scan(background=True)
        jobs = [job for _, job in worker.jobs.values()]
        try:
            runs2 = [await asyncio.wait_for(started2.get(), 5) for _ in range(2)]
            self.assertEqual({r["page_id"] for r in runs2}, {"page-3", "page-4"})
            self.assertEqual(len(created), 4)
            self.assertTrue(all(r["workspace_provider"] == "worktree" for r in runs2))
        finally:
            release2.set()
            await asyncio.gather(*jobs)
            if worker.claim_notice_task:
                await worker.claim_notice_task

        # 3) Unchecked Worktree without .notion-agent.toml defaults to direct and runs serially.
        (self.root / ".notion-agent.toml").unlink()
        card5 = copy.deepcopy(card3)
        card5["id"] = "page-5"
        card5["properties"]["状态"]["status"]["name"] = "待办"
        card5["properties"]["最近运行 ID"]["rich_text"] = []
        card6 = copy.deepcopy(card5)
        card6["id"] = "page-6"
        self.notion.extra_pages.update({"page-5": card5, "page-6": card6})

        started3, release3 = asyncio.Queue(), asyncio.Event()

        async def runner3(config, run, store):
            started3.put_nowait(run)
            await release3.wait()
            await self.fake_runner(config, run, store)

        worker.runner = runner3
        await worker.scan(background=True)
        self.assertEqual(len(worker.jobs), 1)
        run5 = await asyncio.wait_for(started3.get(), 5)
        self.assertEqual(run5["page_id"], "page-5")
        self.assertEqual(run5["workspace_provider"], "direct")
        self.assertIsNone(run5.get("workspace_branch"))
        self.assertEqual(value(card6, "状态"), "待办")
        self.assertEqual(len(created), 4)
        jobs = [job for _, job in worker.jobs.values()]
        release3.set()
        await asyncio.gather(*jobs)
        if worker.claim_notice_task:
            await worker.claim_notice_task

        # 4) Missing Worktree field also reads .notion-agent.toml (worktree here).
        (self.root / ".notion-agent.toml").write_text('[workspace]\nprovider = "worktree"\n')
        projects["project-1"].pop("worktree")
        worker.runner = self.fake_runner
        await worker.scan()
        run6, = self.store.history("page-6")
        self.assertEqual(run6["workspace_provider"], "worktree")
        self.assertTrue(run6.get("workspace_ready"))
        self.assertEqual(len(created), 5)

        # 5) Unchecked Worktree still rejects invalid .notion-agent.toml provider config.
        projects["project-1"]["worktree"] = False
        (self.root / ".notion-agent.toml").write_text('[workspace]\nprovider = "custom"\n')
        card7 = copy.deepcopy(card5)
        card7["id"] = "page-7"
        card7["properties"]["状态"]["status"]["name"] = "待办"
        card7["properties"]["最近运行 ID"]["rich_text"] = []
        self.notion.extra_pages["page-7"] = card7
        await worker.scan()
        self.assertEqual(value(card7, "状态"), "草稿")
        self.assertIn(".notion-agent.toml 的 workspace.provider 必须为 direct 或 worktree",
                      value(card7, "运行摘要"))
        self.assertEqual(len(created), 5)
        if worker.claim_notice_task:
            await worker.claim_notice_task

    async def test_worktree_toggle_keeps_existing_cards_bound_across_followups_handoffs_and_restart(self):
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'",
                              ("2026-12-01T00:00:00+00:00",))
        created = self.enable_fake_worktrees(write_config=False)
        projects = self.relation_project()
        self.enable_claude()
        projects["project-1"]["worktree"] = False

        # Part A: Card 1 starts in direct mode with an automatic handoff to Claude.
        answers = [
            '完成实现。\n@claude 请审查改动\n{"task_outcome":"ready_for_review","tests":"通过","limitations":"无"}',
            '审查通过。\n{"task_outcome":"ready_for_review","tests":"审查通过","limitations":"无"}',
        ]

        async def scripted_runner(config, run, store):
            self.calls += 1
            text = answers.pop(0) if answers else '继续完成。\n{"task_outcome":"ready_for_review","tests":"通过","limitations":"无"}'
            run.update(exit_code=0, protocol_success=True, session_id=f"session-{run['agent']}", answer=text)

        worker = Worker(self.config, self.notion, self.store, scripted_runner)
        await worker.scan()
        first_direct, = self.store.history("page-1")
        self.assertEqual(first_direct["workspace_provider"], "direct")

        # Toggle Worktree=True before automatic handoff, comment follow-up, and restart.
        projects["project-1"]["worktree"] = True
        await worker.scan()  # Runs automatic @claude handoff on Card 1
        handoff_direct = self.store.history("page-1")[-1]
        self.assertEqual(handoff_direct["agent"], "Claude Code")
        self.assertEqual(handoff_direct["workspace_provider"], "direct")
        self.assertEqual(handoff_direct["workspace"], first_direct["workspace"])
        self.assertFalse(created)

        # Restart store and send @codex follow-up on Card 1 -> still direct.
        self.store.db.close()
        self.store = Store(self.config.state_dir)
        worker = Worker(self.config, self.notion, self.store, scripted_runner)
        self.incoming("@codex 重启后继续", "after-enable-restart")
        await worker.scan()
        restarted_direct = self.store.history("page-1")[-1]
        self.assertEqual(restarted_direct["workspace_provider"], "direct")
        self.assertEqual(restarted_direct["workspace"], first_direct["workspace"])
        self.assertEqual(restarted_direct["resume_session_id"], "session-Codex")
        self.assertFalse(created)

        # Part B: New Card 2 starts while Worktree=True -> uses worktree + automatic @claude handoff.
        card2 = copy.deepcopy(self.notion.p)
        card2["id"] = "page-2"
        card2["properties"]["状态"]["status"]["name"] = "待办"
        card2["properties"]["最近运行 ID"]["rich_text"] = []
        self.notion.extra_pages["page-2"] = card2
        answers.extend([
            '新卡完成。\n@claude 请审查 worktree 改动\n{"task_outcome":"ready_for_review","tests":"通过","limitations":"无"}',
            'worktree 审查通过。\n{"task_outcome":"ready_for_review","tests":"审查通过","limitations":"无"}',
        ])
        await worker.scan()
        first_wt, = self.store.history("page-2")
        self.assertEqual(first_wt["workspace_provider"], "worktree")
        self.assertTrue(first_wt["workspace_ready"])
        self.assertEqual(len(created), 1)

        # Toggle Worktree=False before automatic handoff, comment follow-up, and restart on Card 2.
        projects["project-1"]["worktree"] = False
        await worker.scan()  # Runs automatic @claude handoff on Card 2
        handoff_wt = self.store.history("page-2")[-1]
        self.assertEqual(handoff_wt["agent"], "Claude Code")
        self.assertEqual(handoff_wt["workspace_provider"], "worktree")
        self.assertEqual(handoff_wt["workspace"], first_wt["workspace"])
        self.assertEqual(handoff_wt["workspace_branch"], first_wt["workspace_branch"])
        self.assertEqual(len(created), 1)

        # Restart store and send @codex follow-up on Card 2 -> still uses bound worktree.
        self.store.db.close()
        self.store = Store(self.config.state_dir)
        worker = Worker(self.config, self.notion, self.store, scripted_runner)
        original_list_comments = self.notion.list_comments
        card2_comments = [{
            "id": "wt-followup-1",
            "created_time": "2099-01-01T08:00:00Z",
            "discussion_id": "thread-wt-1",
            "created_by": {"id": "user-1", "type": "person"},
            "rich_text": rich("@codex 关掉开关后继续"),
        }]
        self.notion.list_comments = lambda pid: card2_comments if pid == "page-2" else original_list_comments(pid)
        await worker.scan()
        restarted_wt = self.store.history("page-2")[-1]
        self.assertEqual(restarted_wt["workspace_provider"], "worktree")
        self.assertEqual(restarted_wt["workspace"], first_wt["workspace"])
        self.assertEqual(restarted_wt["workspace_base"], first_wt["workspace_base"])
        self.assertEqual(restarted_wt["resume_session_id"], "session-Codex")
        self.assertEqual(len(created), 1)

        # Meanwhile a brand-new Card 3 after toggling Worktree=False (with no .notion-agent.toml) runs in direct mode.
        card3 = copy.deepcopy(card2)
        card3["id"] = "page-3"
        card3["properties"]["状态"]["status"]["name"] = "待办"
        card3["properties"]["最近运行 ID"]["rich_text"] = []
        self.notion.extra_pages["page-3"] = card3
        await worker.scan()
        card3_run, = self.store.history("page-3")
        self.assertEqual(card3_run["workspace_provider"], "direct")
        self.assertIsNone(card3_run.get("workspace_branch"))
        self.assertEqual(len(created), 1)

        # Part C: Card 4 starts via .notion-agent.toml worktree while Worktree=False; changing .notion-agent.toml
        # to direct later still keeps Card 4 bound to its worktree on follow-up.
        (self.root / ".notion-agent.toml").write_text('[workspace]\nprovider = "worktree"\n')
        card4 = copy.deepcopy(card2)
        card4["id"] = "page-4"
        card4["properties"]["状态"]["status"]["name"] = "待办"
        card4["properties"]["最近运行 ID"]["rich_text"] = []
        self.notion.extra_pages["page-4"] = card4
        await worker.scan()
        card4_first, = self.store.history("page-4")
        self.assertEqual(card4_first["workspace_provider"], "worktree")
        self.assertTrue(card4_first["workspace_ready"])
        self.assertEqual(len(created), 2)

        (self.root / ".notion-agent.toml").write_text('[workspace]\nprovider = "direct"\n')
        card4_comments = [{
            "id": "wt-toml-followup-1",
            "created_time": "2099-01-01T08:05:00Z",
            "discussion_id": "thread-wt-4",
            "created_by": {"id": "user-1", "type": "person"},
            "rich_text": rich("@codex 本地改回 direct 后继续"),
        }]
        self.notion.list_comments = lambda pid: (
            card4_comments if pid == "page-4" else (card2_comments if pid == "page-2" else original_list_comments(pid))
        )
        await worker.scan()
        card4_followup = self.store.history("page-4")[-1]
        self.assertEqual(card4_followup["workspace_provider"], "worktree")
        self.assertEqual(card4_followup["workspace"], card4_first["workspace"])
        self.assertEqual(card4_followup["workspace_branch"], card4_first["workspace_branch"])
        self.assertEqual(card4_followup["resume_session_id"], "session-Codex")
        self.assertEqual(len(created), 2)
        if worker.claim_notice_task:
            await worker.claim_notice_task

    async def test_toggled_bound_cards_keep_safety_checks_and_directory_conflict_protection(self):
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'",
                              ("2026-12-01T00:00:00+00:00",))
        created = self.enable_fake_worktrees(write_config=False)
        projects = self.relation_project()
        projects["project-1"]["worktree"] = False

        # Card 1 binds to direct mode.
        worker = self.worker()
        await worker.scan()
        direct_first, = self.store.history("page-1")
        self.assertEqual(direct_first["workspace_provider"], "direct")

        # Toggle Worktree=True. Start Card 2 (worktree) and Card 3 (worktree), while Card 1 has a pending @codex comment.
        projects["project-1"]["worktree"] = True
        card2 = copy.deepcopy(self.notion.p)
        card2["id"] = "page-2"
        card2["properties"]["状态"]["status"]["name"] = "待办"
        card2["properties"]["最近运行 ID"]["rich_text"] = []
        card3 = copy.deepcopy(card2)
        card3["id"] = "page-3"
        self.notion.extra_pages.update({"page-2": card2, "page-3": card3})

        # First: Card 1 (direct-bound on main worktree) and Card 2 & Card 3 (independent worktrees,
        # not yet created before claim) have distinct Git worktree roots and run concurrently,
        # while a second direct-bound card on the main worktree (Card 1b) MUST serialize with Card 1.
        card1b = copy.deepcopy(card2)
        card1b["id"] = "page-1b"
        sub_dir = self.root / "pkg-direct"
        sub_dir.mkdir()
        projects["project-direct-sub"] = {
            **projects["project-1"], "path": str(sub_dir), "worktree": False, "notion_page_id": "project-direct-sub",
        }
        card1b["properties"]["项目"]["relation"] = [{"id": "project-direct-sub"}]
        self.notion.extra_pages["page-1b"] = card1b

        started, release = asyncio.Queue(), asyncio.Event()

        async def blocking_runner(config, run, store):
            started.put_nowait(run)
            await release.wait()
            await self.fake_runner(config, run, store)

        self.incoming("@codex 占用直接目录", "direct-busy")
        bg_worker = Worker(self.config, self.notion, self.store, blocking_runner)
        await bg_worker.scan(background=True)
        runs = [await asyncio.wait_for(started.get(), 5) for _ in range(3)]
        self.assertEqual({r["page_id"] for r in runs}, {"page-1", "page-2", "page-3"})
        self.assertEqual(len(bg_worker.jobs), 3)
        # Card 1b targets a subdirectory of the same main Git worktree as Card 1 -> MUST wait.
        self.assertEqual(value(card1b, "状态"), "待办")
        self.assertTrue(await bg_worker.project_busy(card1b))
        # Same card is always busy even for a worktree card.
        self.assertTrue(await bg_worker.project_busy(card2))
        jobs = [job for _, job in bg_worker.jobs.values()]
        release.set()
        await asyncio.gather(*jobs)
        for _ in range(3):
            await bg_worker.wait_for_background_tasks()
            extra_jobs = [job for _, job in list(bg_worker.jobs.values()) if not job.done()]
            if not extra_jobs:
                break
            await asyncio.gather(*extra_jobs)
        if bg_worker.claim_notice_task:
            await bg_worker.claim_notice_task
        del self.notion.extra_pages["page-1b"]

        # Second: Toggle Worktree=False. Card 2 & Card 3 (bound to independent worktrees) and
        # new direct Card 4 (main worktree) can all run concurrently, while another new direct Card 5
        # on the same main worktree MUST wait!
        projects["project-1"]["worktree"] = False
        card4 = copy.deepcopy(card2)
        card4["id"] = "page-4"
        card4["properties"]["状态"]["status"]["name"] = "待办"
        card4["properties"]["最近运行 ID"]["rich_text"] = []
        card5 = copy.deepcopy(card4)
        card5["id"] = "page-5"
        self.notion.extra_pages.update({"page-4": card4, "page-5": card5})
        card_comments = {
            "page-2": [{"id": "c-p2", "created_time": "2099-01-01T08:10:00Z", "discussion_id": "d-p2",
                        "created_by": {"id": "u1", "type": "person"}, "rich_text": rich("@codex 并行续聊2")}],
            "page-3": [{"id": "c-p3", "created_time": "2099-01-01T08:10:00Z", "discussion_id": "d-p3",
                        "created_by": {"id": "u1", "type": "person"}, "rich_text": rich("@codex 并行续聊3")}],
        }
        self.notion.list_comments = lambda pid: card_comments.get(pid, [])
        started3, release3 = asyncio.Queue(), asyncio.Event()

        async def blocking_runner3(config, run, store):
            started3.put_nowait(run)
            await release3.wait()
            await self.fake_runner(config, run, store)

        bg_worker.runner = blocking_runner3
        await bg_worker.scan(background=True)
        wt_runs = [await asyncio.wait_for(started3.get(), 5) for _ in range(3)]
        self.assertEqual({r["page_id"] for r in wt_runs}, {"page-2", "page-3", "page-4"})
        # Card 5 shares the main worktree with Card 4 -> MUST wait; Card 1 (direct) is also busy.
        self.assertEqual(value(card5, "状态"), "待办")
        self.assertTrue(await bg_worker.project_busy(self.notion.p))
        jobs = [job for _, job in bg_worker.jobs.values()]
        release3.set()
        await asyncio.gather(*jobs)
        for _ in range(3):
            await bg_worker.wait_for_background_tasks()
            extra_jobs = [job for _, job in list(bg_worker.jobs.values()) if not job.done()]
            if not extra_jobs:
                break
            await asyncio.gather(*extra_jobs)
        if bg_worker.claim_notice_task:
            await bg_worker.claim_notice_task
        del self.notion.extra_pages["page-5"]

        # Fourth: Safety checks remain enforced after toggling Worktree=False.
        # Moving Card 2's worktree directory fails cleanly without recreating it.
        wt2 = Path(self.store.history("page-2")[0]["workspace"])
        wt2.rename(wt2.with_name("moved-wt2"))
        card_comments["page-2"].append({
            "id": "c-p2-missing", "created_time": "2099-01-01T08:20:00Z", "discussion_id": "d-p2",
            "created_by": {"id": "u1", "type": "person"}, "rich_text": rich("@codex 缺失目录"),
        })
        bg_worker.runner = self.fake_runner
        await bg_worker.scan()
        self.assertFalse(wt2.exists())
        self.assertEqual(value(card2, "状态"), "需处理")
        self.assertIn("原 worktree 已不存在", self.store.history("page-2")[-1]["timeline_answer"])

        # Changing the project directory declines both worktree-bound (Card 3) and direct-bound (Card 1) cards.
        other_dir = self.root / "relocated-repo"
        other_dir.mkdir()
        projects["project-1"]["path"] = str(other_dir)
        card_comments["page-3"].append({
            "id": "c-p3-moved-root", "created_time": "2026-12-16T08:30:00Z", "discussion_id": "d-p3",
            "created_by": {"id": "u1", "type": "person"}, "rich_text": rich("@codex 目录已改"),
        })
        card_comments["page-1"] = [{
            "id": "c-p1-moved-root", "created_time": "2026-12-16T08:30:00Z", "discussion_id": "d-p1",
            "created_by": {"id": "u1", "type": "person"}, "rich_text": rich("@codex 目录已改"),
        }]
        projects["project-1"]["worktree"] = True
        await bg_worker.scan()
        joined = "\n".join(self.notion.comments.values())
        self.assertIn("本卡已绑定 worktree，项目或工作区目录已变化", joined)
        self.assertIn("本卡已绑定直接目录，项目或工作区目录已变化", joined)
        self.assertEqual(len(created), 2)
        if bg_worker.claim_notice_task:
            await bg_worker.claim_notice_task

    async def test_worktree_toggle_mid_run_same_minute_edit_and_prelaunch_retry(self):
        projects = self.relation_project()
        projects["project-1"]["worktree"] = False

        # 1) Same-minute Worktree toggle between refresh_projects and accept project re-read skips turn (both directions).
        original_page = self.notion.page
        def flipped_project_page(target):
            def _page(pid):
                res = original_page(pid)
                if pid == "project-1":
                    res["properties"]["Worktree"] = {"type": "checkbox", "checkbox": target}
                return res
            return _page

        worker = self.worker()
        with patch.object(self.notion, "page", side_effect=flipped_project_page(True)):
            await worker.scan()
        self.assertEqual(self.calls, 0)
        self.assertEqual(value(self.notion.p, "状态"), "待办")

        projects["project-1"]["worktree"] = True
        with patch.object(self.notion, "page", side_effect=flipped_project_page(False)):
            await worker.scan()
        self.assertEqual(self.calls, 0)
        self.assertEqual(value(self.notion.p, "状态"), "待办")

        # 2) Prelaunch worktree failure (non-Git directory) does not bind card; unchecking Worktree lets retry succeed.
        projects["project-1"]["worktree"] = True
        with patch("notion_agent.workspace._git", side_effect=ValueError("启用 worktree 的项目需要将本机目录配置为 Git 仓库根目录")):
            await worker.scan()
        failed_run, = self.store.history("page-1")
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertFalse(failed_run.get("workspace_ready"))
        self.assertEqual(self.calls, 0)

        projects["project-1"]["worktree"] = False
        self.incoming("@codex 取消 worktree 后重试", "retry-after-prelaunch")
        await worker.scan()
        retried_run = self.store.history("page-1")[-1]
        self.assertEqual(self.calls, 1)
        self.assertEqual(retried_run["workspace_provider"], "direct")
        self.assertIsNone(retried_run.get("workspace_branch"))
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

        # 3) Toggling Worktree while a run is executing does not break route_matches or delivery.
        async def toggle_mid_run(config, run, store):
            projects["project-1"]["worktree"] = True
            await self.fake_runner(config, run, store)

        worker.runner = toggle_mid_run
        self.incoming("@codex 运行中切换开关", "toggle-mid-run")
        await worker.scan()
        delivered = self.store.history("page-1")[-1]
        self.assertEqual(delivered["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        if worker.claim_notice_task:
            await worker.claim_notice_task

    async def test_worktree_dry_run_and_unconfirmed_claim_never_create_a_workspace(self):
        created = self.enable_fake_worktrees()
        worker = self.worker()
        result, = await worker.scan(dry_run=True)
        self.assertTrue(result["eligible"])
        with patch.object(self.notion, "update", side_effect=NotionError("接单响应丢失")):
            await worker.scan()
        self.assertFalse(created)
        self.assertFalse((self.config.state_dir / "worktrees").exists())
        self.assertEqual(self.calls, 0)

    async def test_uncertain_worktree_creation_after_restart_requires_reconciliation(self):
        self.enable_fake_worktrees()
        original_update = self.notion.update

        def lose_claim_response(page_id, **kwargs):
            original_update(page_id, **kwargs)
            raise NotionError("接单响应丢失")

        with patch.object(self.notion, "update", side_effect=lose_claim_response):
            await self.worker().scan()
        run, = self.store.all()
        run["workspace_preparing"] = True
        self.store.put(run)
        await self.worker().scan()
        stopped = self.store.get(run["id"])
        self.assertEqual(stopped["phase"], "hold")
        self.assertIn("创建 Git worktree 时服务中断", stopped["error"])
        self.assertEqual(self.calls, 0)

    async def test_progress_counts_down_on_the_current_run_and_final_summary_replaces_it(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def runner(config, run, store):
            run["phase"] = "running"
            started.set()
            await release.wait()
            await self.fake_runner(config, run, store)

        worker = self.worker()
        worker.runner = runner
        await worker.scan(background=True)
        await started.wait()
        run, job = next(iter(worker.jobs.values()))
        try:
            run_dir = Path(run["run_dir"])
            prompt = (run_dir / "prompt.txt").read_text()
            self.assertNotIn("notion_progress", prompt)
            self.assertNotIn("notion-agent progress", prompt)
            self.assertNotIn("task_outcome", prompt)
            self.assertIn('notion-agent progress 35 8 "检查代码"', task_instructions(run_dir))
            self.assertNotIn("progress.json", prompt)

            def report(percent, minutes, stage, at):
                payload = {
                    "type": "notion_progress",
                    "run_id": run["id"],
                    "attempt": 0,
                    "percent": percent,
                    "remaining_minutes": minutes,
                    "stage": stage,
                    "reported_at": at.isoformat(),
                }
                (run_dir / "progress.json").write_text(json.dumps(payload, ensure_ascii=False) + "\n")

            with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
                t0 = datetime.fromisoformat("2026-12-04T01:00:00+00:00")
                clock.now.return_value = t0
                report(40, 8, "正在验收", t0)
                worker.flush_progress()
                self.assertEqual(self.notion.writes[-1], (None, None, "████░░░░░░ 40% · 正在验收 · 约剩 8 分钟"))
                before = len(self.notion.writes)
                worker.flush_progress()
                self.assertEqual(len(self.notion.writes), before)

                clock.now.return_value = datetime.fromisoformat("2026-12-04T01:02:00+00:00")
                worker.flush_progress()
                self.assertEqual(self.notion.writes[-1][2], "████░░░░░░ 40% · 正在验收 · 约剩 6 分钟")

                t_late = datetime.fromisoformat("2026-12-04T01:10:00+00:00")
                clock.now.return_value = t_late
                worker.flush_progress()
                self.assertIn("已超出预计时间（估计待更新）", self.notion.writes[-1][2])
                before = len(self.notion.writes)
                report(110, 2, "无效报告", t_late)
                worker.flush_progress()
                self.assertEqual(len(self.notion.writes), before)

                report(70, 3, "正在复核", t_late)
                self.notion.update(run["page_id"], status="放弃")
                before = len(self.notion.writes)
                worker.flush_progress()
                self.assertEqual(len(self.notion.writes), before)
        finally:
            self.notion.update(run["page_id"], status="执行中")
            release.set()
            await job
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(value(self.notion.p, "运行摘要"), "已完成，等你验收。")

    async def test_progress_keeps_updating_while_board_scan_backs_off(self):
        self.config.poll_seconds = 0.01
        worker = self.worker()
        reached = asyncio.Event()
        calls = []

        async def failed_scan(**kwargs):
            calls.append("scan")
            raise NotionError("测试看板网络错误")

        def publish():
            calls.append("progress")
            if calls.count("progress") == 2:
                reached.set()

        with (patch("notion_agent.worker.load", return_value=self.config),
              patch.object(worker, "scan", side_effect=failed_scan),
              patch.object(worker, "flush_progress", side_effect=publish)):
            job = asyncio.create_task(worker.serve())
            try:
                await asyncio.wait_for(reached.wait(), timeout=0.5)
            finally:
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
        self.assertEqual(calls, ["scan", "progress", "progress"])

    async def test_agy_progress_from_assistant_text_updates_running_summary(self):
        started, release = asyncio.Event(), asyncio.Event()
        self.notion.p["properties"]["执行人"] = {"type": "select", "select": {"name": "agy"}}
        self.config.agents["agy"] = {"command": "/usr/bin/true"}
        report = '{"type":"notion_progress","percent":50,"remaining_minutes":4,"stage":"已读完台账"}'

        async def runner(config, run, store):
            run["phase"] = "running"
            started.set()
            await release.wait()
            await self.fake_runner(config, run, store)
            run["answer"] = report + "\n" + run["answer"]

        worker = self.worker()
        worker.runner = runner
        await worker.scan(background=True)
        await started.wait()
        run, job = next(iter(worker.jobs.values()))
        try:
            path = Path(run["run_dir"])
            prompt = (path / "prompt.txt").read_text()
            self.assertNotIn("notion_progress", prompt)
            self.assertNotIn("notion-agent progress", prompt)
            self.assertNotIn("task_outcome", prompt)
            self.assertIn('notion-agent progress 35 8 "检查代码"', task_instructions(path))
            self.assertNotIn("progress.json", prompt)
            events = path / "events.jsonl"
            with events.open("w") as stream:
                tool = {"step_type": "tool", "text_delta": report + "\n"}
                first = {"step_type": "agent_response", "state": "ACTIVE", "text_delta": report}
                for event in (tool, first):
                    stream.write(json.dumps({"event": "step_update", "step_update": event}) + "\n")
            before = len(self.notion.writes)
            worker.flush_progress()
            self.assertEqual(len(self.notion.writes), before)
            from notion_agent.progress import write_progress
            write_progress(
                50,
                4,
                "已读完台账",
                env={"NOTION_AGENT_RUN_DIR": str(path), "NOTION_AGENT_RUN_ID": run["id"], "NOTION_AGENT_ATTEMPT": "0"},
            )
            worker.flush_progress()
            self.assertEqual(self.notion.writes[-1][2], "█████░░░░░ 50% · 已读完台账 · 约剩 4 分钟")
            self.assertTrue((path / "progress.json").is_file())
            before = len(self.notion.writes)
            worker.flush_progress()
            self.assertEqual(len(self.notion.writes), before)
        finally:
            release.set()
            await job
        self.assertNotIn("notion_progress", run["timeline_answer"])
        self.assertNotIn(run["id"], worker.progress_streams)

    async def test_agy_assignment_and_comment_resume_through_runner(self):
        self.notion.p["properties"]["执行人"] = {"type": "select", "select": {"name": "agy"}}
        self.relation_project()
        self.notion.body_text = "测试任务正文"
        self.config.agent_guide_page_id = "guide"
        self.config.agents["agy"] = {"command": str(self.root / "mock-agy"),
                                    "proxy_env": {"HTTPS_PROXY": "socks5://localhost:17890"},
                                    "permissions": {"ask": ["command(git push)"]}}
        script = Path(self.config.agents["agy"]["command"])
        script.write_text("""#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
assert args[:3] == ["--mode", "auto", "--sandbox"]
settings = json.loads(args[args.index("--settings") + 1])
assert settings["enableTerminalSandbox"] is True
assert settings["allowNonWorkspaceAccess"] is False
assert settings["toolPermission"] == "proceed-in-sandbox"
assert settings["permissions"] == {"ask": ["command(git push)"]}
for flag in ["--input-format", "--output-format"]:
    assert args[args.index(flag) + 1] == "stream-json"
assert os.environ["HTTPS_PROXY"] == "socks5://localhost:17890"
assert "NOTION_TOKEN" not in os.environ
message, = map(json.loads, sys.stdin)
assert message["event"] == "user"
prompt = message["message"]["content"]
sid = "original-agy"
if "--conversation" in args:
    assert args[args.index("--conversation") + 1] == sid
    assert "本次用户评论" in prompt and "@AGY 继续验证" in prompt
    assert "调度器协议" not in prompt and "工作空间使用说明" not in prompt
    assert "notion-agent progress" not in prompt and "测试任务正文" not in prompt
    answer = "续聊结果"
else:
    assert prompt.count("notion-agent progress") == prompt.count("task_outcome") == 1
    assert prompt.index("调度器协议") < prompt.index("本次任务与评论") < prompt.rindex("测试任务正文")
    for section in ["工作空间使用说明", "本项目指令", "项目指令", "测试任务正文"]:
        assert section in prompt and all(section not in arg for arg in args)
    answer = "初次结果"
outcome = {"task_outcome": "ready_for_review", "tests": "通过", "limitations": ""}
print(json.dumps({"event": "init", "conversation_id": sid}))
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "conversation_id": sid,
                  "response": answer + "\\n" + json.dumps(outcome)}}))
""")
        script.chmod(0o700)
        worker = Worker(self.config, self.notion, self.store)
        with patch.dict(os.environ, {"NOTION_TOKEN": "board-token"}):
            await worker.scan()
            self.assertEqual(value(self.notion.p, "状态"), "待我验收")
            self.incoming("@AGY 继续验证")
            await worker.scan()
        original, resumed = self.store.all()
        self.assertEqual(resumed["resume_session_id"], original["session_id"])
        self.assertEqual(resumed["session_id"], original["session_id"])
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertIn("续聊结果", self.notion.timeline_text())
        self.assertIn("agy", self.notion.comment_names.values())

    async def test_agy_permission_denial_overrides_exit_zero_and_positive_verdict(self):
        self.notion.p["properties"]["执行 Agent"]["select"]["name"] = "agy"
        self.config.agents["agy"] = {"command": "/usr/bin/true"}
        verdict = {"task_outcome": "ready_for_review", "tests": "通过", "limitations": ""}
        async def denied_runner(config, run, store):
            path = Path(run["run_dir"]) / "events.jsonl"
            tool_error = {"type": "TOOL_ERROR", "message": 'permission check failed for command "pwd": Permission denied'}
            events = [
                {"event": "init", "conversation_id": "agy-denied"},
                {"event": "step_update", "step_update": {"step_type": "tool", "state": "ERROR",
                 "tool_info": {"name": "run_command", "error": tool_error}}},
                {"event": "result", "result": {"status": "SUCCESS", "response": "完成\n" + json.dumps(verdict)}},
            ]
            path.write_text("\n".join(map(json.dumps, events)))
            run.update(exit_code=0, **parse_events(path, "agy"))

        await Worker(self.config, self.notion, self.store, denied_runner).scan()
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertTrue(self.store.all()[0]["permission_denied"])
        self.assertIn("权限被拒绝或跳过", self.notion.timeline_text())

    async def test_agy_refuses_to_replace_a_resume_session(self):
        self.notion.p["properties"]["执行 Agent"]["select"]["name"] = "agy"
        self.config.agents["agy"] = {"command": "/usr/bin/true"}
        async def runner(config, run, store):
            await self.fake_runner(config, run, store)
            if self.calls == 2:
                run["session_id"] = "unexpected-session"

        worker = Worker(self.config, self.notion, self.store, runner)
        await worker.scan()
        self.incoming("@agy 继续")
        await worker.scan()
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.incoming("@agy 再试一次", "retry")
        await worker.scan()
        original, failed, retried = self.store.all()
        self.assertIsNone(failed["session_id"])
        self.assertEqual(retried["resume_session_id"], original["session_id"])
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_agy_comment_waits_for_enabled_executable_cli(self):
        self.relation_project()
        self.notion.update("page-1", status="需处理")
        comment = self.incoming("@agy 继续")
        worker = self.worker()
        await worker.scan()
        self.assertTrue(any("Agent 未启用" in text for text in self.notion.comments.values()))

        self.config.agents["agy"] = {"command": str(self.root / "missing-agy")}
        await worker.scan()
        self.assertTrue(any("CLI 不存在或不可执行" in text for text in self.notion.comments.values()))
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertFalse(self.store.triggered("page-1", comment["id"], "agy"))

        self.config.agents["agy"]["command"] = "/usr/bin/true"
        await worker.scan()
        run, = self.store.all()
        self.assertEqual(run["agent"], "agy")
        self.assertEqual(run["trigger"]["id"], comment["id"])
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def delegate(self, config, run, store):
        await self.fake_runner(config, run, store)
        target = "@claude" if run["agent"] == "Codex" else "@codex"
        run["answer"] = f"{target} 测试当前修改\n" + json.dumps(outcome(run["answer"]))

    async def test_round_trip_cli_resume_and_lost_handoff_callback_replies(self):
        self.notion = RemoteCommentNotion(page())
        self.enable_claude()
        self.config.agents["Codex"]["disable_memory_args"] = ["--disable", "plugins", "--disable", "hooks", "--disable", "memories"]
        self.config.agents["Claude Code"]["disable_memory_args"] = ["--safe-mode"]
        self.notion.p["properties"]["禁用记忆"] = {"type": "checkbox", "checkbox": True}
        # Run the production command builder, child process and event parsers in both directions.
        script = self.root / "cli"
        script.write_text("""#!/usr/bin/env python3
import sys, json
prompt = sys.stdin.read()
verdict = {"task_outcome":"ready_for_review","tests":"通过","limitations":""}
def emit(obj):
    print(json.dumps(obj))
if sys.argv[1] == "exec":
    assert [sys.argv[i+1] for i, arg in enumerate(sys.argv) if arg == "--disable"] == ["plugins", "hooks", "memories"]
    if "resume" in sys.argv:
        assert sys.argv[sys.argv.index("resume")+1] == "original-codex"
        assert "审查发现" in prompt and "检查路由" in prompt
        note = "已按审查意见处理"
    else:
        note = "代码已就绪\\n@claude 检查路由，完成后请叫我继续"
    emit({"type":"thread.started","thread_id":"original-codex"})
    emit({"type":"item.completed","item":{"type":"agent_message","text":note+"\\n"+json.dumps(verdict)}})
    emit({"type":"turn.completed"})
else:
    assert "--safe-mode" in sys.argv
    assert "代码已就绪" in prompt and "检查路由" in prompt
    emit({"type":"result","subtype":"success","session_id":"claude-review","result":"审查发现\\n@codex 请按意见修正\\n"+json.dumps(verdict)})
""")
        script.chmod(0o700)
        for agent in self.config.agents.values():
            agent["command"] = str(script)
        update = self.notion.update
        def lose_callback_claim(page_id, **fields):
            update(page_id, **fields)
            if fields.get("run_id") and len(self.store.all()) == 3:
                raise NotionError("callback claim written, response lost")
        self.notion.update = lose_callback_claim
        failed_entries = set()
        original_append = self.notion.append_timeline_entry
        def lose_first_body_write(section_id, author, meta, text, operation, persist):
            entry_before = operation.get("entry_id")
            original_append(section_id, author, meta, text, operation, persist)
            if author != "用户" and entry_before is None and operation["entry_id"] not in failed_entries:
                failed_entries.add(operation["entry_id"])
                operation.pop("written", None)
                persist()
                raise NotionError("timeline response lost")
        self.notion.append_timeline_entry = lose_first_body_write
        for i in range(3):
            await Worker(self.config, self.notion, self.store).scan()
            self.assertEqual(len(self.store.all()), i + 1)
            self.assertEqual(self.store.all()[-1]["phase"], "delivering")
            self.restart()
        for _ in range(2):
            await Worker(self.config, self.notion, self.store).scan()
        runs = self.store.all()
        self.assertEqual([r["agent"] for r in runs], ["Codex", "Claude Code", "Codex"])
        self.assertEqual([r.get("automatic", {}).get("kind") for r in runs], [None, "派单", "续跑"])
        self.assertTrue(all(r["phase"] == "complete" and r["target_status"] == "待我验收" for r in runs))
        self.assertEqual(len({r["discussion_id"] for r in runs}), 1)
        self.assertEqual(len(self.notion.remote), 4)  # Initial claim plus three replies.
        self.assertEqual(value(self.notion.p, "最近运行 ID"), runs[-1]["id"])

    async def test_claude_to_codex_return_result_only(self):
        self.enable_claude()
        self.notion.p["properties"]["执行 Agent"]["select"]["name"] = "Claude Code"
        async def research(config, run, store):
            await self.fake_runner(config, run, store)
            if run["agent"] == "Claude Code":
                run["answer"] = "@codex 调研可选方案\n" + json.dumps(outcome(run["answer"]))
            else:
                self.assertIn("调研可选方案", prompt_for(run))
        for _ in range(4):
            await Worker(self.config, self.notion, self.store, research).scan()
        self.assertEqual([r["agent"] for r in self.store.all()], ["Claude Code", "Codex"])
        self.assertIn("自动派单", self.notion.timeline_text())
        self.assertIn("Codex", self.notion.timeline_text())

    async def test_unlimited_handoffs_allow_manual_dual_mentions_in_order(self):
        self.enable_claude()
        worker = Worker(self.config, self.notion, self.store, self.delegate)
        for _ in range(6):
            await worker.scan()
        self.assertEqual([r["agent"] for r in self.store.all()], ["Codex", "Claude Code"] * 3)
        self.incoming("@claude @codex 手动验证")
        await self.worker().scan()
        self.restart()
        await self.worker().scan()
        self.assertEqual([r["agent"] for r in self.store.all()[6:]], ["Claude Code", "Codex"])
        self.assertTrue(all("automatic" not in r for r in self.store.all()[6:]))

    async def test_legacy_delegation_checkboxes_are_ignored_and_handoffs_stay_enabled(self):
        self.enable_claude()
        props = self.notion.p["properties"]
        for fields in (
            {"允许 Agent 转派": {"type": "checkbox", "checkbox": False}},
            {"禁用 Agent 转派": {"type": "number", "number": 1}},
            {"禁用 Agent 转派": {"type": "checkbox", "checkbox": True},
             "允许 Agent 转派": {"type": "checkbox", "checkbox": True}},
        ):
            props.pop("禁用 Agent 转派", None)
            props.pop("允许 Agent 转派", None)
            props.update(fields)
            self.notion.update("page-1", status="待办")
            worker = Worker(self.config, self.notion, self.store, self.delegate)
            await worker.scan()
            await self.worker().scan()
        self.assertEqual([r["agent"] for r in self.store.all()], ["Codex", "Claude Code"] * 3)
        self.assertEqual([r.get("automatic", {}).get("kind") for r in self.store.all()], [None, "派单"] * 3)

    async def test_unavailable_target_leaves_manual_takeover(self):
        self.enable_claude()
        await Worker(self.config, self.notion, self.store, self.delegate).scan()
        self.config.agents["Claude Code"]["enabled"] = False
        await self.worker().scan()
        self.assertIn("Agent 未启用", "".join(self.notion.comments.values()))
        self.assertEqual(self.calls, 1)

    async def test_failed_target_does_not_wake_sender(self):
        self.enable_claude()
        async def fail_review(config, run, store):
            await self.delegate(config, run, store)
            if run["agent"] == "Claude Code":
                run.update(exit_code=1, protocol_error="会话无法恢复")
        worker = Worker(self.config, self.notion, self.store, fail_review)
        for _ in range(4):
            await worker.scan()
        self.assertEqual(self.calls, 2)
        self.assertIn("自动派单失败：会话无法恢复", self.notion.timeline_text())
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertEqual(value(self.notion.p, "最近运行 ID"), self.store.all()[-1]["id"])

    async def test_only_final_addressed_request_dispatches(self):
        self.enable_claude()
        verdict = {"task_outcome": "ready_for_review", "tests": "通过", "limitations": ""}
        for note in ["文中引用 @claude 调研。", "> @claude 引用", "@claude 示例\n另外还有结论。",
                     "```text\n@claude 示例\n```", "@codex 请自己继续", "@claude"]:
            answer = note + "\n" + json.dumps(verdict)
            async def report(config, run, store):
                await self.fake_runner(config, run, store)
                run["answer"] = answer
            self.notion.update("page-1", status="待办")
            await Worker(self.config, self.notion, self.store, report).scan()
            await self.worker().scan()
        self.assertEqual(self.calls, 6)
        self.assertFalse(any(r["actions"] for r in self.store.all()))

    def stats_due(self):
        """Simulate the retry backoff elapsing."""
        with self.store.db:
            self.store.db.execute("UPDATE stats_outbox SET next_at=''")

    def claim_notices_due(self):
        with self.store.db:
            self.store.db.execute("UPDATE claim_notice_outbox SET next_at=''")

    def reply_notices_due(self):
        with self.store.db:
            self.store.db.execute("UPDATE reply_notice_outbox SET next_at=''")

    def assert_delivery_pending(self, run_id=None):
        run = self.store.get(run_id) if run_id else self.store.all()[-1]
        self.assertEqual(run["phase"], "delivering")
        self.assertTrue(run["delivery_error"])
        self.assertGreaterEqual(run["delivery_attempts"], 1)
        return run

    def incoming(self, text, id="human-1", bot=False, created=None):
        from notion_agent.worker import now
        comment = {"id": id, "discussion_id": "human-thread", "created_time": created or now(),
                   "created_by": {"id": "bot" if bot else "human", "type": "bot" if bot else "person"},
                   "rich_text": rich(text)}
        self.notion.incoming_comments = getattr(self.notion, "incoming_comments", []) + [comment]
        return comment

    def add_card(self, page_id, project):
        card = page()
        card["id"] = page_id
        card["properties"]["项目"]["select"]["name"] = project
        self.notion.extra_pages[page_id] = card

    async def test_service_runs_independent_directories_and_waits_for_all_jobs_on_shutdown(self):
        first = self.root / "first"
        child = first / "child"
        alias = self.root / "alias"
        second = self.root / "second"
        third = self.root / "third"
        child.mkdir(parents=True)
        second.mkdir()
        third.mkdir()
        alias.symlink_to(first, target_is_directory=True)
        config = tomllib.loads(self.path.read_text())
        config.update(poll_seconds=1, projects={name: {"path": str(path)} for name, path in (
            ("demo", first), ("alias", alias), ("child", child), ("second", second), ("third", third))})
        save(config, self.path)
        for project in ("alias", "child", "second", "third"):
            self.add_card(project, project)

        initial_comment = self.incoming("@codex 开始第一张卡", "start-first")
        third_comment = {**initial_comment, "id": "start-third", "rich_text": rich("@codex 开始第三张卡")}
        original_comments = self.notion.list_comments
        self.notion.list_comments = lambda page_id: [third_comment] if page_id == "third" else original_comments(page_id)
        queries = []
        original_query = self.notion.query

        def query(machine, project_ids=None, status="待办"):
            queries.append(status)
            return original_query(machine, project_ids=project_ids, status=status)

        self.notion.query = query
        started = asyncio.Queue()
        release_second = asyncio.Event()
        cancelled = set()

        async def runner(cfg, run, store):
            page_id = run["page_id"]
            started.put_nowait(page_id)
            try:
                if page_id == "second":
                    await release_second.wait()
                    await self.fake_runner(cfg, run, store)
                else:
                    await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.add(page_id)
                raise

        worker = Worker(self.config, self.notion, self.store, runner)
        serving = asyncio.create_task(worker.serve())
        try:
            first_batch = {await asyncio.wait_for(started.get(), 5) for _ in range(3)}
            self.assertEqual(first_batch, {"page-1", "second", "third"})
            self.assertEqual(queries, [None])
            self.assertEqual(len(worker.jobs), 3)
            self.assertTrue(self.store.triggered("page-1", initial_comment["id"], "Codex"))
            self.assertTrue(self.store.triggered("third", third_comment["id"], "Codex"))
            self.assertEqual(value(self.notion.p, "状态"), "执行中")
            for waiting in ("alias", "child"):
                self.assertEqual(value(self.notion.card(waiting), "状态"), "待办")
            comment = self.incoming("@codex 等当前任务结束再继续")
            second_job = next(task for run, task in worker.jobs.values() if run["page_id"] == "second")
            release_second.set()
            await asyncio.wait_for(second_job, 5)
            self.assertFalse(self.store.triggered("page-1", comment["id"], "Codex"))
            self.assertEqual(value(self.notion.p, "状态"), "执行中")
            self.assertEqual(value(self.notion.card("second"), "状态"), "待我验收")
        finally:
            serving.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await serving
        self.assertEqual(cancelled, {"page-1", "third"})
        self.assertFalse(worker.jobs)
        self.assertEqual({r["phase"] for r in self.store.all(active=True)}, {"delivering"})
        self.worker().recover()
        self.assertFalse(self.store.all(active=True))
        for stopped in ("page-1", "third"):
            self.assertEqual(value(self.notion.card(stopped), "状态"), "需处理")

    async def test_once_still_runs_only_one_pending_card(self):
        self.add_card("page-2", "demo")
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待办")

    async def test_steer_while_project_busy_scans_only_same_card_and_agent_and_survives_restart(self):
        worker = self.worker()
        started, release = asyncio.Event(), asyncio.Event()
        offers = []
        self.add_card("unrelated", "demo")
        self.incoming("@codex 开工前的旧评论", "old", created="2026-12-03T08:00:00.000Z")
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'", ("2026-12-03T08:00:10+00:00",))
        self.store.db.commit()

        class Turn:
            def offer(self, text, before_send, resolve):
                before_send(1)
                offers.append(text)
                resolve("steered")
                return "sending"

        async def runner(config, run, store):
            run.update(live_steer=True, phase="running", started_at="2026-12-03T08:00:20+00:00")
            store.put(run)
            worker.turns[run["id"]] = Turn()
            started.set()
            await release.wait()
            await self.fake_runner(config, run, store)

        worker.runner = runner
        await worker.scan(background=True)
        await started.wait()
        self.assertEqual(self.store.latest("page-1")["initial_comment_ids"], ["old"])
        self.incoming("@codex 修正甲", "own", created="2026-12-03T08:00:00.000Z")
        self.incoming("@claude 修正乙", "other-agent")
        other = self.incoming("@codex 修正丙", "other-card")
        self.notion.incoming_comments.remove(other)
        original_comments = self.notion.list_comments
        self.notion.list_comments = lambda page_id: [other] if page_id == "unrelated" else original_comments(page_id)
        self.incoming("@codex 机器人输出", "bot", bot=True)
        await worker.scan(background=True)
        await worker.scan(background=True)
        self.assertEqual(offers, ["@codex 修正甲", "@codex 机器人输出"])
        self.assertEqual([(item["comment"]["id"], item["status"]) for item in self.store.steers()],
                         [("own", "steered"), ("bot", "steered")])
        self.assertEqual(sum("补充已送入当前轮" in text for text in self.notion.comments.values()), 2)
        self.assertEqual(len(worker.jobs), 1)
        job = next(iter(worker.jobs.values()))[1]
        release.set()
        await job
        self.notion.incoming_comments = self.notion.incoming_comments[:2]
        self.notion.list_comments = original_comments
        self.notion.extra_pages.clear()
        self.restart()
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(sum("补充已送入当前轮" in text for text in self.notion.comments.values()), 2)

    async def test_steer_after_turn_ends_resumes_original_once(self):
        worker = self.worker()
        started, release = asyncio.Event(), asyncio.Event()

        class Turn:
            def offer(self, text, before_send, resolve):
                before_send(1)
                resolve("followup")
                return "sending"

        async def runner(config, run, store):
            run.update(live_steer=True, phase="running")
            worker.turns[run["id"]] = Turn()
            started.set()
            await release.wait()
            await self.fake_runner(config, run, store)

        worker.runner = runner
        await worker.scan(background=True)
        await started.wait()
        self.incoming("@codex 轮末改用新规范", "race")
        await worker.scan(background=True)
        self.assertEqual(self.store.steers()[0]["status"], "followup")
        job = next(iter(worker.jobs.values()))[1]
        release.set()
        await job
        self.restart()
        await self.worker().scan()
        await self.worker().scan()
        source, continued = self.store.history("page-1")
        self.assertEqual(continued["resume_session_id"], source["session_id"])
        prompt = (Path(continued["run_dir"]) / "prompt.txt").read_text()
        self.assertEqual(prompt.count("轮末改用新规范"), 1)
        self.assertEqual(self.store.steers()[0]["status"], "claimed")
        self.assertEqual(sum("沿原会话续聊" in text for text in self.notion.comments.values()), 1)

    async def test_steer_restart_does_not_replay_write_with_unknown_outcome(self):
        await self.worker().scan()
        comment = self.incoming("@codex 不要再执行这个写入", "uncertain")
        source = self.store.latest("page-1")
        self.store.put_steer({"page_id": "page-1", "run_id": source["id"], "agent": "Codex", "comment": comment,
                              "status": "sending"})
        self.restart()
        await self.worker().scan()
        await self.worker().scan()
        self.assertEqual(self.store.steers()[0]["status"], "uncertain")
        self.assertEqual(self.calls, 1)
        self.assertEqual(sum("不会自动重投" in text for text in self.notion.comments.values()), 1)

    async def test_steer_first_seen_after_run_completed_has_distinct_receipt(self):
        await self.worker().scan()
        source = self.store.latest("page-1")
        during = datetime.fromisoformat(source["started_at"]).replace(second=0, microsecond=0)
        self.incoming("@codex 按最新要求", "late-scan", created=during.isoformat())
        self.restart()
        await self.worker().scan()
        self.assertEqual(self.store.latest("page-1")["resume_session_id"], source["session_id"])
        self.assertEqual(self.store.steers()[0]["status"], "claimed")
        self.assertEqual(sum("已交给原会话的续聊任务" in text for text in self.notion.comments.values()), 1)

    async def assert_steer_after_failed_launch(self, prior_session):
        if prior_session:
            await self.worker().scan()
            previous = self.store.latest("page-1")
            self.notion.update("page-1", status="待办")
        worker = self.worker()
        started, release = asyncio.Event(), asyncio.Event()

        async def runner(config, run, store):
            run.update(live_steer=True, phase="spawning")
            store.put(run)
            started.set()
            await release.wait()
            run["prelaunch_failure"] = "启动 Agent CLI"
            raise FileNotFoundError("test launch failed")

        worker.runner = runner
        await worker.scan(background=True)
        await asyncio.wait_for(started.wait(), 1)
        comment = self.incoming("@codex 启动失败前的补充", "failed-launch")
        try:
            await worker.scan(background=True)
            self.assertEqual(self.store.steers()[0]["status"], "pending")
            self.assertFalse(any("沿原会话续聊" in text for text in self.notion.comments.values()))
        finally:
            job = next(iter(worker.jobs.values()))[1]
            release.set()
            await job
        failed = self.store.latest("page-1")
        self.assertIsNone(failed.get("session_id"))
        self.restart()
        await self.worker().scan()
        await self.worker().scan()
        if prior_session:
            self.assertEqual(self.calls, 2)
            self.assertEqual(self.store.latest("page-1")["resume_session_id"], previous["session_id"])
            self.assertEqual(self.store.steers()[0]["status"], "claimed")
            self.assertTrue(self.store.triggered("page-1", comment["id"], "Codex"))
            self.assertEqual(sum("沿原会话续聊" in text for text in self.notion.comments.values()), 1)
        else:
            self.assertEqual(self.calls, 0)
            self.assertEqual(self.store.latest("page-1")["id"], failed["id"])
            self.assertFalse(self.store.triggered("page-1", comment["id"], "Codex"))
            self.assertEqual(self.store.steers()[0]["status"], "unavailable")
            self.assertEqual(sum("没有可确认的原会话" in text for text in self.notion.comments.values()), 1)
            self.assertFalse(any("沿原会话续聊" in text for text in self.notion.comments.values()))

    async def test_steer_after_failed_launch_resumes_previous_session_once(self):
        await self.assert_steer_after_failed_launch(prior_session=True)

    async def test_steer_after_failed_launch_without_session_is_terminal(self):
        await self.assert_steer_after_failed_launch(prior_session=False)

    async def test_steer_first_seen_after_failed_launch_is_terminal_even_if_cli_is_unavailable(self):
        worker = self.worker()

        async def runner(config, run, store):
            raise FileNotFoundError("test launch failed")

        worker.runner = runner
        await worker.scan()
        failed = self.store.latest("page-1")
        during = datetime.fromisoformat(failed["started_at"]).replace(second=0, microsecond=0)
        self.incoming("@codex 启动期间的补充", "late-failed-launch", created=during.isoformat())
        self.config.agents["Codex"]["command"] = str(self.root / "missing-cli")
        await self.worker().scan()
        await self.worker().scan()
        self.assertEqual(self.store.steers()[0]["status"], "unavailable")
        self.assertEqual(len(self.store.history("page-1")), 1)
        self.assertEqual(sum("没有可确认的原会话" in text for text in self.notion.comments.values()), 1)
        self.assertFalse(any("修正后会自动重试" in text for text in self.notion.comments.values()))

    def test_agy_followup_does_not_reuse_prior_verdict_or_handoff(self):
        worker = self.worker()
        verdict = '{"task_outcome":"ready_for_review","tests":"passed","limitations":""}'
        first = f"首轮回复\n@codex 检查首轮结果\n{verdict}"
        for index, (final, status) in enumerate((("续聊正文", "需处理"), (verdict, "待我验收"))):
            with self.subTest(status=status):
                run = {"id": f"agy-followup-{index}", "page_id": f"page-{index}", "phase": "running",
                       "machine": self.config.machine_id, "agent": "agy", "started_at": "2026-12-03T08:00:00+00:00",
                       "snapshot": {"delegation_allowed": True}, "delivery_format": "page_timeline",
                       "answer": first + "\n\n---\n\n" + final, "final_answer": final,
                       "exit_code": 0, "protocol_success": True}
                worker.seal(run)
                self.assertEqual(run["target_status"], status)
                self.assertIn("首轮回复", run["timeline_answer"])
                self.assertNotIn("task_outcome", run["timeline_answer"])
                self.assertEqual(run["actions"], [])

    async def test_steer_restart_recovers_protocol_receipt_written_before_sqlite(self):
        await self.worker().scan()
        comment = self.incoming("@codex 新口令", "acked-before-crash")
        source = self.store.latest("page-1")
        self.store.put_steer({"page_id": "page-1", "run_id": source["id"], "agent": "Codex", "comment": comment,
                              "status": "sending", "request_id": 4})
        events = Path(source["run_dir"]) / "events.jsonl"
        events.write_text('{"notion_steer":"steered","request_id":4}\n')
        self.restart()
        await self.worker().scan()
        self.assertEqual(self.store.steers()[0]["status"], "steered")
        self.assertEqual(self.calls, 1)
        self.assertEqual(sum("补充已送入当前轮" in text for text in self.notion.comments.values()), 1)

    def restart(self):
        self.store.db.close()
        self.store = Store(self.config.state_dir)

    async def test_statistics_outage_never_blocks_delivery_and_backfills_once(self):
        self.config.execution_data_source_id = "records"
        self.add_card("page-2", "demo")
        self.notion.stats_down = True
        worker = self.worker()
        await worker.scan()
        await worker.scan()
        self.assertEqual(self.calls, 2)
        for card in ("page-1", "page-2"):
            self.assertEqual(value(self.notion.card(card), "状态"), "待我验收")
            self.assertIn("结论：通过。", self.notion.timeline_text(card))
        self.assertFalse(self.store.all(active=True))
        runs = [r["id"] for r in self.store.all()]
        pending = self.store.pending_stats()
        self.assertEqual({(i["channel"], i["key"]) for i in pending},
                         {("execution", runs[0]), ("execution", runs[1]), ("timings", "page-1"), ("timings", "page-2")})
        self.assertTrue(all("HTTP 502" in i["error"] and i["attempts"] >= 1 for i in pending))
        self.restart()
        self.stats_due()
        await self.worker().scan()
        self.assertEqual(self.calls, 2)
        self.notion.stats_down = False
        self.stats_due()
        await self.worker().scan()
        self.assertFalse(self.store.pending_stats())
        self.assertEqual(sorted(self.notion.execution_creates), sorted(runs))
        self.assertTrue(all(r["end"] and r["result"] == "待我验收" for r in self.notion.execution_records.values()))
        for card in ("page-1", "page-2"):
            self.assertEqual(self.notion.card(card)["properties"]["执行次数"]["number"], 1)
        writes = len(self.notion.execution_writes)
        await self.worker().scan()
        self.assertEqual(len(self.notion.execution_writes), writes)
        self.assertEqual(self.calls, 2)

    async def test_statistics_queue_survives_upgrade_of_stuck_delivery(self):
        self.store.put({"id": "legacy", "page_id": "page-1", "phase": "delivering"})
        with self.store.db:
            self.store.db.execute("DROP TABLE stats_outbox")
        self.restart()
        self.assertEqual([(i["channel"], i["key"]) for i in self.store.pending_stats()], [("execution", "legacy")])

    async def lose_card_after_execution(self, lose):
        self.add_card("page-2", "demo")
        async def runner(config, run, store):
            await self.fake_runner(config, run, store)
            if run["page_id"] == "page-1":
                lose()
        worker = Worker(self.config, self.notion, self.store, runner)
        await worker.scan()
        lost = self.assert_delivery_pending()
        await worker.scan()
        self.assertEqual(self.calls, 2)
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待我验收")
        lost = self.assert_delivery_pending(lost["id"])
        self.assertIn("结论：通过", lost["answer"])
        self.assertEqual(lost["timeline_answer"], "结论：通过。")
        self.assertEqual(lost["delivery_attempts"], 2)
        return worker, lost

    async def test_inaccessible_card_keeps_local_result_and_queue_moves_on(self):
        worker, lost = await self.lose_card_after_execution(lambda: self.notion.missing.add("page-1"))
        self.assertIn("HTTP 404", lost["delivery_error"])
        self.notion.missing.discard("page-1")
        await worker.scan()
        self.assertEqual(self.calls, 2)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertNotIn("delivery_error", self.store.get(lost["id"]))

    async def test_trashed_card_is_not_written_and_queue_moves_on(self):
        worker, lost = await self.lose_card_after_execution(lambda: self.notion.p.update(in_trash=True))
        self.assertIn("回收站", lost["delivery_error"])
        # Only page-2 received a reply; the trashed card keeps its status untouched.
        self.assertIn("结论：通过。", self.notion.timeline_text("page-2"))
        self.assertEqual(self.notion.timeline_text("page-1"), "")
        self.assertEqual(value(self.notion.p, "状态"), "执行中")
        self.notion.p["in_trash"] = False
        await worker.scan()
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_unreadable_card_does_not_stop_the_queue(self):
        self.add_card("page-2", "demo")
        original = self.notion.body
        def body(page_id):
            if page_id == "page-1":
                raise NotionError("Notion GET blocks/page-1/children: HTTP 403")
            return original(page_id)
        self.notion.body = body
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "待办")
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待我验收")

    async def test_lost_reply_response_reconciles_after_restart(self):
        self.notion = RemoteCommentNotion(page())
        self.notion.reply_fault = "lost"
        await self.notice_first_worker().once()
        run, = self.store.all()
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertTrue(run["comment_operations"]["reply-notice"]["attempted"])
        self.assertNotIn("comment_id", run["comment_operations"]["reply-notice"])
        self.restart()
        self.reply_notices_due()
        await self.worker().once()
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(self.notion.posts), 2)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(self.store.get(run["id"])["comment_operations"]["reply-notice"]["comment_id"], "remote-2")

    async def test_users_me_failure_does_not_prevent_mock_cli_start_or_delivery(self):
        self.notion = RemoteCommentNotion(page(agent="Claude Code"))
        self.enable_claude()
        marker = self.root / "starts"
        script = self.root / "mock-claude"
        script.write_text("""#!/usr/bin/env python3
import json, sys
from pathlib import Path

with Path("starts").open("a") as starts:
    starts.write("claude\\n")
sys.stdin.read()
verdict = {"task_outcome": "ready_for_review", "tests": "通过", "limitations": ""}
print(json.dumps({"type": "result", "subtype": "success", "session_id": "claude-session",
                  "result": "已验证。\\n" + json.dumps(verdict)}))
""")
        script.chmod(0o700)
        self.config.agents["Claude Code"]["command"] = str(script)
        request = self.notion.request
        notice_failures = []

        def fail_first_identity_read(method, path, body=None):
            if ((method, path) == ("GET", "users/me") and not notice_failures
                    and threading.current_thread() is not threading.main_thread()):
                notice_failures.append(True)
                raise NotionError("Notion GET users/me: 网络错误或响应不确定")
            return request(method, path, body)

        self.notion.request = fail_first_identity_read
        trigger = self.incoming("@claude 首次派单")
        self.notion.remote.append({**trigger, "page": "page-1"})
        await Worker(self.config, self.notion, self.store).once()
        self.restart()
        self.claim_notices_due()
        await Worker(self.config, self.notion, self.store).once()

        run, = self.store.all()
        self.assertEqual(notice_failures, [True])
        self.assertEqual(marker.read_text().splitlines(), ["claude"])
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(run["session_id"], "claude-session")
        self.assertIsNone(run["resume_session_id"])
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertIn("已验证。", self.notion.timeline_text())
        self.assertCountEqual([text_of(body["rich_text"]) for _, body in self.notion.posts],
                              ["Claude Code 开始处理这个任务。", "已将回复写入正文「对话记录」。"])
        self.assertTrue(all(body["discussion_id"] == "human-thread" for _, body in self.notion.posts))

    async def test_slow_claim_notice_does_not_block_running_or_delivering_either_project(self):
        self.notion = RemoteCommentNotion(page())
        other_dir = Path(self.temp.name + "-other")
        other_dir.mkdir()
        self.addCleanup(other_dir.rmdir)
        self.config.projects["other"] = {"path": str(other_dir)}
        self.add_card("page-2", "other")
        loop = asyncio.get_running_loop()
        notice_started = asyncio.Event()
        release_notice = threading.Event()
        request = self.notion.request

        def slow_notice(method, path, body=None):
            if (method, path) == ("GET", "users/me") and threading.current_thread() is not threading.main_thread():
                loop.call_soon_threadsafe(notice_started.set)
                if not release_notice.wait(5):
                    raise TimeoutError("test did not release claim notice")
            return request(method, path, body)

        self.notion.request = slow_notice

        async def runner(config, run, store):
            await notice_started.wait()
            await self.fake_runner(config, run, store)

        worker = Worker(self.config, self.notion, self.store, runner)
        try:
            await worker.scan(background=True)
            await asyncio.wait_for(notice_started.wait(), 2)
            await worker.scan(background=True)
            await asyncio.wait_for(asyncio.gather(*(job for _, job in list(worker.jobs.values()))), 2)
            self.assertEqual(self.calls, 2)
            self.assertTrue(all(run["phase"] == "complete" for run in self.store.all()))
            self.assertTrue(all(text_of(body["rich_text"]) == "已将回复写入正文「对话记录」。" for _, body in self.notion.posts))
            self.assertIn("结论：通过。", self.notion.timeline_text("page-1"))
            self.assertIn("结论：通过。", self.notion.timeline_text("page-2"))
            self.assertFalse(worker.claim_notice_task.done())
        finally:
            release_notice.set()
            if worker.claim_notice_task is not None:
                await worker.claim_notice_task

    async def test_lost_claim_notice_response_reconciles_without_reposting(self):
        self.notion = RemoteCommentNotion(page())
        self.notion.claim_fault = "lost"
        await self.notice_first_worker().once()
        self.claim_notices_due()
        await self.worker().once()

        run, = self.store.all()
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(run["comment_operations"]["claim"]["comment_id"], "remote-1")
        self.assertEqual(len(self.notion.posts), 2)
        self.assertEqual(run["discussion_id"], "thread-2")

    async def test_uncertain_claim_notice_survives_restart_without_holding_result(self):
        self.notion = RemoteCommentNotion(page())
        self.notion.claim_fault = "vanished"
        await self.notice_first_worker().once()
        run, = self.store.all()
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(run["discussion_id"], "thread-2")
        claim = run["comment_operations"]["claim"]
        self.assertTrue(claim["attempted"])
        self.assertNotIn("comment_id", claim)

        self.restart()
        self.claim_notices_due()
        await self.worker().once()
        self.assertNotIn("comment_id", self.store.get(run["id"])["comment_operations"]["claim"])
        self.notion.remote.extend(self.notion.hidden)
        self.claim_notices_due()
        await self.worker().once()
        saved = self.store.get(run["id"])
        self.assertEqual(saved["comment_operations"]["claim"]["comment_id"], "remote-1")
        self.assertEqual(saved["discussion_id"], "thread-2")
        self.assertEqual(len(self.notion.posts), 2)
        self.assertEqual(self.calls, 1)

    async def test_rejected_claim_notice_can_repost_after_explicit_rejection(self):
        self.notion = RemoteCommentNotion(page())
        self.notion.claim_fault = "rejected"
        await self.notice_first_worker().once()
        self.claim_notices_due()
        await self.worker().once()
        run, = self.store.all()
        self.assertEqual(self.calls, 1)
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(run["comment_operations"]["claim"]["comment_id"], "remote-3")
        self.assertEqual(len(self.notion.posts), 3)
        self.assertEqual(len(self.notion.remote), 2)

    async def test_newer_notice_is_not_used_as_receipt_for_uncertain_older_notice(self):
        self.notion = RemoteCommentNotion(page())
        self.notion.claim_fault = "vanished"
        await self.notice_first_worker().once()
        original, = self.store.all()

        trigger = self.incoming("@codex 再次处理")
        self.notion.remote.append({**trigger, "page": "page-1"})
        await self.notice_first_worker().once()
        self.claim_notices_due()
        await self.worker().once()

        old, new = self.store.all()
        self.assertEqual(old["id"], original["id"])
        self.assertNotIn("comment_id", old["comment_operations"]["claim"])
        self.assertEqual(new["comment_operations"]["claim"]["comment_id"], "remote-3")
        self.assertEqual(len(self.notion.posts), 4)
        self.assertEqual(self.calls, 2)

    async def test_late_notice_preserves_pending_reply_destination(self):
        self.notion = RemoteCommentNotion(page())
        self.notion.claim_fault = "vanished"
        self.notion.reply_fault = "lost"
        await self.notice_first_worker().once()
        run, = self.store.all()
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertIsNone(run.get("discussion_id"))
        self.assertIsNone(run["comment_operations"]["reply-notice"]["discussion_id"])

        self.notion.remote.extend(self.notion.hidden)
        self.restart()
        self.claim_notices_due()
        self.reply_notices_due()
        await self.worker().once()

        run, = self.store.all()
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(run["discussion_id"], "thread-2")
        self.assertEqual(run["comment_operations"]["claim"]["comment_id"], "remote-1")
        self.assertEqual(run["comment_operations"]["reply-notice"]["comment_id"], "remote-2")
        self.assertEqual(len(self.notion.posts), 2)
        self.assertEqual(self.calls, 1)

    async def test_uncertain_reply_is_never_resent_or_rerun(self):
        self.notion = RemoteCommentNotion(page())
        self.add_card("page-2", "demo")
        self.notion.reply_fault = "vanished"
        await self.notice_first_worker().once()
        run = self.store.latest("page-1")
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertNotIn("comment_id", run["comment_operations"]["reply-notice"])
        for _ in range(3):
            self.restart()
            self.reply_notices_due()
            await self.worker().once()
        run = self.store.get(run["id"])
        reply_op = run["comment_operations"]["reply-notice"]
        self.assertEqual(run["phase"], "complete")
        self.assertTrue(reply_op["uncertain_exhausted"])
        self.assertTrue(reply_op["notice_stopped"])
        self.assertEqual(reply_op["uncertain_reconcile_checks"], 3)
        self.assertIn("CommentWriteUncertain", reply_op["last_error"])
        self.assertEqual(self.calls, 2)
        self.assertEqual(sum(1 for page_id, body in self.notion.posts if page_id == "page-1" and body.get("discussion_id")), 1)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待我验收")

    async def test_rerouted_card_waits_alone_without_overwriting_human_status(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.add_card("page-2", "demo")
        async def reroute(config, run, store):
            await self.fake_runner(config, run, store)
            if run["page_id"] == "page-1":
                self.notion.p["properties"]["执行 Agent"]["select"]["name"] = "Claude Code"
        worker = Worker(self.config, self.notion, self.store, reroute)
        await worker.scan()
        held = self.store.all()[0]
        self.assertEqual(held["phase"], "hold")
        self.notion.update("page-1", status="待办")
        comment = self.incoming("@codex 继续")
        await worker.scan()
        await worker.scan()
        self.assertEqual(self.calls, 2)
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待我验收")
        self.assertEqual(value(self.notion.p, "状态"), "待办")
        self.assertEqual(value(self.notion.p, "最近运行 ID"), held["id"])
        self.assertEqual(self.store.get(held["id"])["phase"], "hold")
        self.assertFalse(self.store.triggered("page-1", comment["id"], "Codex"))
        self.assertFalse(any("暂未接单" in text for text in self.notion.comments.values()))

    async def test_surviving_process_of_finished_run_still_blocks_machine(self):
        self.add_card("page-2", "demo")
        async def lingering(config, run, store):
            await self.fake_runner(config, run, store)
            run["pid"] = os.getpid()  # A process outlived the CLI and may still write the directory.
        await Worker(self.config, self.notion, self.store, lingering).scan()
        self.assertEqual(self.store.latest("page-1")["phase"], "delivering")
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "执行中")
        self.assertNotIn("结论：通过。", self.notion.comments.values())
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待办")
        with patch("notion_agent.worker.process_alive", return_value=False):
            await self.worker().scan()
        self.assertEqual(self.calls, 2)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待我验收")

    async def test_ambiguous_claim_never_launches_and_only_holds_that_card(self):
        self.add_card("page-2", "demo")
        original = self.notion.update
        def lost(page_id, **kwargs):
            original(page_id, **kwargs)
            if page_id == "page-1" and kwargs.get("status") == "执行中":
                self.notion.update = original
                raise NotionError("claim response lost")
        self.notion.update = lost
        worker = self.worker()
        await worker.scan()
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.store.all()[0]["phase"], "claimed")
        await worker.scan()
        self.assertEqual(self.calls, 1)
        first = self.store.all()[0]
        self.assertEqual(first["page_id"], "page-1")
        self.assertIn("未自动重跑", first["error"])
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertTrue(any("更新 Notion 接单状态" in s for s in self.notion.comments.values()))
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待我验收")

    async def test_comment_resumes_codex_and_survives_store_restart(self):
        await self.worker().scan()
        original = self.store.all()[0]
        self.incoming("@codex 请按反馈继续")
        self.store.db.close()
        self.store = Store(self.config.state_dir)
        await self.worker().scan()
        run = self.store.all()[-1]
        self.assertEqual(run["resume_session_id"], original["session_id"])
        self.assertTrue(run["primary"])
        self.assertEqual(run["discussion_id"], "human-thread")
        self.assertIn("@codex 请按反馈继续", prompt_for(run))
        await self.worker().scan()
        self.assertEqual(self.calls, 2)
        self.assertEqual(value(self.notion.p, "最近运行 ID"), run["id"])

    async def test_mention_includes_previous_comment_with_same_api_timestamp(self):
        worker = self.worker()
        await worker.scan()
        previous = self.incoming("前一条评论里的任务正文", id="z-previous")
        self.incoming("@codex", id="b-trigger", created=previous["created_time"])
        self.incoming("触发之后发出的补充", id="a-later", created=previous["created_time"])
        notion = Notion("fake", "source")
        with patch.object(notion, "request", return_value={"results": self.notion.incoming_comments}), \
                patch.object(self.notion, "list_comments", side_effect=notion.list_comments):
            await worker.scan()
        run = self.store.all()[-1]
        self.assertEqual(run["resume_session_id"], "actual-session")
        prompt = prompt_for(run)
        self.assertIn("前一条评论里的任务正文", prompt)
        self.assertIn("触发之后发出的补充", prompt)

    async def test_memory_checkbox_is_sampled_again_for_each_comment(self):
        self.config.agents["Codex"]["disable_memory_args"] = ["--disable", "plugins", "--disable", "hooks", "--disable", "memories"]
        worker = self.worker()
        await worker.scan()
        self.assertFalse(self.store.all()[0]["snapshot"]["disable_memory"])
        for checked in (True, False):
            self.notion.p["properties"]["禁用记忆"] = {"type": "checkbox", "checkbox": checked}
            self.incoming("@codex 请继续", id=f"toggle-{checked}")
            await worker.scan()
            run = self.store.all()[-1]
            self.assertEqual(run["snapshot"]["disable_memory"], checked)
            self.assertEqual(run["resume_session_id"], "actual-session")
        self.assertEqual([r["snapshot"]["disable_memory"] for r in self.store.all()], [False, True, False])

    async def test_unconfigured_disable_memory_args_runs_normally_and_invalid_args_decline(self):
        self.enable_claude()
        self.config.agents["agy"] = {"command": "/usr/bin/true"}
        self.notion.p["properties"]["禁用记忆"] = {"type": "checkbox", "checkbox": True}
        worker = self.worker()

        # 1) Agents without disable_memory_args (Codex, Claude Code, agy) default to no memory and run normally.
        dry = await worker.scan(dry_run=True)
        self.assertEqual(len(dry), 1)
        self.assertTrue(dry[0]["eligible"])

        await worker.scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

        # Comment follow-up for Claude Code and agy without disable_memory_args also succeeds.
        self.incoming("@claude 请用无记忆模式检查", id="c-claude")
        await worker.scan()
        self.assertEqual(self.calls, 2)

        self.incoming("@agy 请在禁用记忆下整理文档", id="c-agy")
        await worker.scan()
        self.assertEqual(self.calls, 3)
        self.assertEqual(self.store.all()[-1]["agent"], "agy")
        self.assertTrue(self.store.all()[-1]["snapshot"]["disable_memory"])

        # Direct assignment to agy on a card with 禁用记忆 checked succeeds.
        self.add_card("page-agy", "demo")
        self.notion.card("page-agy")["properties"]["执行人"] = {"type": "select", "select": {"name": "agy"}}
        self.notion.card("page-agy")["properties"]["禁用记忆"] = {"type": "checkbox", "checkbox": True}
        await worker.scan()
        self.assertEqual(self.calls, 4)
        self.assertEqual(self.store.latest("page-agy")["agent"], "agy")

        # Automatic handoff from Codex to agy on a card with 禁用记忆 checked succeeds.
        self.add_card("page-handoff", "demo")
        self.notion.card("page-handoff")["properties"]["禁用记忆"] = {"type": "checkbox", "checkbox": True}
        self.config.agents["Codex"]["disable_memory_args"] = ["--disable", "plugins", "--disable", "hooks", "--disable", "memories"]
        async def handoff_to_agy(config, run, store):
            await self.fake_runner(config, run, store)
            if run["agent"] == "Codex":
                run["answer"] = "@agy 请接手文档整理\n" + json.dumps(outcome(run["answer"]))
        handoff_worker = Worker(self.config, self.notion, self.store, handoff_to_agy)
        await handoff_worker.scan()
        await handoff_worker.scan()
        self.assertEqual([r["agent"] for r in self.store.history("page-handoff")], ["Codex", "agy"])

        # 2) Unsupported Codex app-server option in disable_memory_args is still rejected when live_steer is enabled.
        self.add_card("page-bad", "demo")
        self.notion.card("page-bad")["properties"]["禁用记忆"] = {"type": "checkbox", "checkbox": True}
        self.config.agents["Codex"]["disable_memory_args"] = ["--unknown-flag"]
        await worker.scan()
        self.assertEqual(value(self.notion.card("page-bad"), "状态"), "草稿")
        self.assertIn("agents.Codex.disable_memory_args", value(self.notion.card("page-bad"), "运行摘要"))

        # 3) Explicitly invalid empty disable_memory_args is still rejected before launch.
        self.config.agents["Codex"]["disable_memory_args"] = []
        self.notion.update("page-bad", status="待办")
        await worker.scan()
        self.assertEqual(value(self.notion.card("page-bad"), "状态"), "草稿")
        self.assertIn("disable_memory_args", value(self.notion.card("page-bad"), "运行摘要"))

    async def test_cli_startup_failure_reports_safe_diagnostics_and_never_leaks_credentials(self):
        # Inject mock credentials into stderr, JSON protocol error, live RPC exception, and prelaunch error.
        secrets = (
            "MOCK-STDERR-BEARER-999",
            "MOCK-STDERR-APIKEY-888",
            "MOCK-PROXY-PASS-777",
            "MOCK-PROTO-SECRET-666",
            "MOCK-EXC-SECRET-555",
            "MOCK-PRELAUNCH-444",
        )

        def assert_no_secrets_in_notion(card, run):
            summary = value(card, "运行摘要")
            exits = [
                summary,
                run.get("timeline_answer") or "",
                run.get("reply_notice") or "",
                self.notion.timeline_text(),
                *self.notion.comments.values(),
            ]
            combined = "\n".join(exits)
            for secret in secrets:
                self.assertNotIn(secret, combined)

        # 1) One-shot exec mode: invalid transport + mock credentials in stderr and protocol error event.
        script = self.root / "bad-codex"
        script.write_text("""#!/usr/bin/env python3
import json, sys
sys.stderr.write("WARNING: proceeding, even though we could not create PATH aliases: File exists (os error 17)\\n")
sys.stderr.write("Authorization: Bearer MOCK-STDERR-BEARER-999\\n")
sys.stderr.write("HTTPS_PROXY=https://user:MOCK-PROXY-PASS-777@proxy.internal API_KEY=MOCK-STDERR-APIKEY-888\\n")
sys.stderr.write("Error: invalid transport\\nin `mcp_servers.hindsight`\\n")
print(json.dumps({"type": "error", "message": "upstream failed with token=MOCK-PROTO-SECRET-666"}))
sys.exit(1)
""")
        script.chmod(0o700)
        self.config.agents["Codex"]["command"] = str(script)
        self.config.agents["Codex"]["disable_memory_args"] = [
            "--disable", "plugins", "--disable", "hooks", "--disable", "memories",
            "-c", "mcp_servers.hindsight.enabled=false",
        ]
        self.notion.p["properties"]["禁用记忆"] = {"type": "checkbox", "checkbox": True}

        await Worker(self.config, self.notion, self.store).scan()
        run = self.store.all()[-1]
        self.assertEqual(run["phase"], "complete")
        self.assertEqual(run["target_status"], "需处理")
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertEqual(value(self.notion.p, "运行摘要"), "Codex 启动失败 [config_error]。")
        self.assertIn("Agent 启动失败", run["timeline_answer"])
        self.assertIn("invalid transport：mcp_servers.hindsight", run["timeline_answer"])
        self.assertEqual(run["exit_code"], 1)
        self.assertEqual(run["failure"]["code"], "config_error")
        assert_no_secrets_in_notion(self.notion.p, run)
        # Raw stderr remains preserved locally for operator troubleshooting.
        local_stderr = (Path(run["run_dir"]) / "stderr.log").read_text()
        self.assertIn("MOCK-STDERR-BEARER-999", local_stderr)
        self.assertNotIn("stderr_excerpt", run)

        # 2) Live app-server mode: RPC error containing a mock credential + credentials in stderr.
        live_script = self.root / "bad-live-codex"
        live_script.write_text("""#!/usr/bin/env python3
import json, sys
line = sys.stdin.readline()
req = json.loads(line)
sys.stderr.write("Authorization: Bearer MOCK-STDERR-BEARER-999\\n")
print(json.dumps({"id": req["id"], "error": {"code": -32000, "message": "unauthorized token=MOCK-EXC-SECRET-555"}}), flush=True)
sys.exit(1)
""")
        live_script.chmod(0o700)
        self.config.agents["Codex"]["command"] = str(live_script)
        self.add_card("page-2", "demo")
        self.notion.card("page-2")["properties"]["禁用记忆"] = {"type": "checkbox", "checkbox": True}
        worker = Worker(self.config, self.notion, self.store)
        await worker.scan(background=True)
        for _, job in list(worker.jobs.values()):
            await job
        live_run = self.store.latest("page-2")
        self.assertEqual(live_run["phase"], "complete")
        self.assertEqual(live_run["target_status"], "需处理")
        self.assertTrue(live_run.get("live_steer"))
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "需处理")
        self.assertEqual(value(self.notion.card("page-2"), "运行摘要"), "Codex 启动失败 [auth_failed]。")
        self.assertIn("Agent 启动失败", live_run["timeline_answer"])
        self.assertIn("鉴权失败", live_run["timeline_answer"])
        self.assertEqual(live_run["failure"]["code"], "auth_failed")
        assert_no_secrets_in_notion(self.notion.card("page-2"), live_run)

        # 3) Prelaunch failure with mock credential inside exception message never leaks to Notion.
        self.add_card("page-3", "demo")
        async def prelaunch_secret_fail(config, run, store):
            raise OSError("cannot exec /private/MOCK-PRELAUNCH-444")
        await Worker(self.config, self.notion, self.store, prelaunch_secret_fail).scan()
        pre_run = self.store.latest("page-3")
        self.assertEqual(pre_run["target_status"], "需处理")
        self.assertEqual(value(self.notion.card("page-3"), "状态"), "需处理")
        self.assertIn("启动失败", value(self.notion.card("page-3"), "运行摘要"))
        self.assertIn("Agent 尚未启动", pre_run["timeline_answer"])
        assert_no_secrets_in_notion(self.notion.card("page-3"), pre_run)

    async def test_execution_record_start_finish_resume_and_lost_response(self):
        self.config.execution_data_source_id = "execution-source"
        self.notion.fail_execution_once = True
        worker = self.worker()
        await worker.scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.notion.execution_writes[0]["result"], "执行中")
        self.assertIsNone(self.notion.execution_writes[0]["end"])
        self.assertTrue(self.notion.execution_writes[-1]["end"])
        # The lost record response neither blocks delivery nor is forgotten.
        self.assertEqual(self.store.all()[0]["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual([item["channel"] for item in self.store.pending_stats()], ["execution"])
        self.stats_due()
        await worker.scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(self.notion.execution_records), 1)
        self.assertFalse(self.store.pending_stats())
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.incoming("@claude review")
        await worker.scan()
        self.assertEqual(len(self.notion.execution_records), 2)
        self.assertTrue(all(record["end"] for record in self.notion.execution_records.values()))
        self.assertFalse(self.store.all()[-1]["primary"])

    async def test_execution_source_is_bound_to_run_before_config_changes(self):
        self.config.execution_data_source_id = "original-source"
        self.notion.fail_delivery_once = True
        worker = self.worker()
        await worker.scan()
        self.assert_delivery_pending()
        self.config.execution_data_source_id = "new-source"
        await worker.scan()
        self.assertEqual(self.store.all()[0]["execution_record"]["source_id"], "original-source")

    async def test_finished_execution_record_is_closed_when_task_routing_changes(self):
        self.config.execution_data_source_id = "records"
        async def reroute(config, run, store):
            await self.fake_runner(config, run, store)
            self.notion.p["properties"]["执行机器"]["select"]["name"] = "other-machine"
        await Worker(self.config, self.notion, self.store, reroute).scan()
        run = self.store.all()[0]
        self.assertEqual(run["phase"], "hold")
        self.assertTrue(self.notion.execution_records[run["id"]]["end"])
        self.assertEqual(value(self.notion.p, "执行机器"), "other-machine")

    async def test_auxiliary_claude_creation_resume_and_owner_return(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        await self.worker().scan()
        owner = self.store.latest("page-1")

        async def review(config, run, store):
            self.assertEqual(value(self.notion.p, "状态"), "执行中")
            self.assertEqual(value(self.notion.p, "最近运行 ID"), run["id"])
            self.assertIn("Claude Code", value(self.notion.p, "运行摘要"))
            self.assertIn("执行进度", task_instructions(Path(run["run_dir"])))
            await self.fake_runner(config, run, store)

        self.incoming("@claude review 当前改动")
        await Worker(self.config, self.notion, self.store, review).scan()
        auxiliary = self.store.all()[-1]
        self.assertEqual(auxiliary["agent"], "Claude Code")
        self.assertFalse(auxiliary["primary"])
        self.assertIsNone(auxiliary["resume_session_id"])
        self.assertEqual(value(self.notion.p, "最近运行 ID"), auxiliary["id"])
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(value(self.notion.p, "执行 Agent"), "Codex")
        self.assertIn("结论：通过", auxiliary["context"])
        self.incoming("@claude 再看一遍", "human-2")
        await self.worker().scan()
        self.assertEqual(self.store.all()[-1]["resume_session_id"], auxiliary["session_id"])
        self.incoming("@codex 修正 review 发现", "human-3")
        await self.worker().scan()
        resumed = self.store.all()[-1]
        self.assertTrue(resumed["primary"])
        self.assertEqual(resumed["resume_session_id"], owner["session_id"])
        self.assertEqual(self.calls, 4)

    async def test_draft_comment_can_start_with_empty_body(self):
        self.notion.update("page-1", status="草稿")
        self.notion.body_text = ""
        self.incoming("@codex 请检查当前目录")
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertTrue(self.store.all()[0]["primary"])
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_comments_work_in_open_statuses_only(self):
        for index, status in enumerate(("草稿", "待办", "执行中", "待我验收", "需处理")):
            self.notion.update("page-1", status=status)
            self.incoming("@codex 继续", f"human-{index}")
            await self.worker().scan()
        self.assertEqual(self.calls, 5)

        scanned_ids = []
        original_list = self.notion.list_comments
        def counting_list(page_id):
            scanned_ids.append(page_id)
            return original_list(page_id)
        self.notion.list_comments = counting_list

        for index, status in enumerate(("完成", "放弃")):
            self.notion.update("page-1", status=status)
            self.incoming("@codex 不应触发", f"closed-{index}")
            await self.worker().scan()
            self.assertEqual(value(self.notion.p, "状态"), status)
        self.assertEqual(self.calls, 5)
        self.assertEqual(scanned_ids, [])

    async def test_pre_activation_comments_never_trigger_while_bot_comments_dispatch(self):
        self.notion.update("page-1", status="待我验收")
        self.incoming("@codex 旧指令", "pre-activation", created="2020-01-01T00:00:00Z")
        await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertFalse(self.store.all())

        self.incoming("@codex Review 本次改动", "bot-comment", bot=True)
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.store.all()[0]["trigger"]["id"], "bot-comment")
        await self.worker().scan()
        self.assertEqual(self.calls, 1)

        self.config.agents["Claude Code"]["enabled"] = False
        self.incoming("@claude 审查一下", "bot-disabled", bot=True)
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertIn("Claude Code 暂未接单：Agent 未启用", "".join(self.notion.comments.values()))

        self.notion.update("page-1", status="完成")
        self.incoming("@codex 关闭后不再触发", "bot-closed", bot=True)
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertFalse(self.store.triggered("page-1", "bot-closed", "Codex"))

    async def test_person_attributed_service_reply_never_triggers_after_restart(self):
        await self.worker().scan()
        run = self.store.all()[0]
        reply_id = run["comment_operations"]["reply-notice"]["comment_id"]
        self.incoming("用 @codex 继续", reply_id)
        self.store.db.close()
        self.store = Store(self.config.state_dir)
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        # A genuine request by the same person still dispatches.
        self.incoming("@codex 请继续", "real-human-request")
        await self.worker().scan()
        self.assertEqual(self.calls, 2)

    async def test_person_attributed_problem_notice_never_triggers(self):
        self.notion.update("page-1", status="草稿")
        notice = self.incoming("@codex 请继续", "service-notice")
        self.store.save_metadata("comment-problem:page-1:original:Codex:disabled",
                                 {"comment_id": notice["id"]})
        await self.worker().scan()
        self.assertEqual(self.calls, 0)

    async def test_multi_mentions_are_serial_and_deduplicated(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.incoming("@codex @claude @CODEX 请分别检查")
        await self.worker().scan()
        await self.worker().scan()
        await self.worker().scan()
        self.assertEqual([r["agent"] for r in self.store.all()], ["Codex", "Claude Code"])
        self.assertEqual(self.calls, 2)

    async def test_auxiliary_response_loss_does_not_execute_twice(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        await self.worker().scan()
        self.config.comments = False
        self.incoming("@claude review")
        self.notion.fail_delivery_once = True
        await self.worker().scan()
        self.assert_delivery_pending()
        await self.worker().scan()
        self.assertEqual(self.calls, 2)
        self.assertEqual(self.store.all()[-1]["phase"], "complete")

    async def test_legacy_auxiliary_delivery_after_restart_keeps_card_receipt(self):
        self.enable_claude()
        await self.worker().scan()
        owner_id = value(self.notion.p, "最近运行 ID")
        self.incoming("@claude review")
        self.notion.fail_delivery_once = True
        await self.worker().scan()
        legacy_run = self.assert_delivery_pending()
        legacy_run.pop("updates_issue_status")
        self.store.put(legacy_run)
        self.notion.update("page-1", status="完成", run_id=owner_id)

        self.restart()
        await self.worker().scan()
        self.assertEqual(self.store.get(legacy_run["id"])["phase"], "complete")
        self.assertEqual(self.calls, 2)
        self.assertEqual(value(self.notion.p, "最近运行 ID"), owner_id)
        self.assertEqual(value(self.notion.p, "状态"), "完成")

    async def test_missing_session_fails_closed_with_readable_notice(self):
        await self.worker().scan()
        run = self.store.all()[0]
        run["session_id"] = None
        self.store.put(run)
        self.incoming("@codex 继续")
        await self.worker().scan()
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(sum("会话 ID 缺失" in s for s in self.notion.comments.values()), 1)

    def record_legacy_users_me_failure(self, run):
        run.update(phase="complete", target_status="需处理", ended_at=run["started_at"],
                   error="NotionError: Notion GET users/me: 网络错误或响应不确定",
                   comment_operations={"claim": {}})
        self.store.put(run)

    async def test_legacy_users_me_failure_allows_next_claude_mention_as_first_launch(self):
        await self.worker().scan()  # Codex is the primary Agent.
        owner_id = value(self.notion.p, "最近运行 ID")
        self.enable_claude()
        old_trigger = self.incoming("@claude 第一次派单")

        async def save_old_run(run, _config):
            run.pop("updates_issue_status")
            self.record_legacy_users_me_failure(run)
            self.notion.update("page-1", status="待我验收", run_id=owner_id)

        worker = self.worker()
        with patch.object(worker, "run_claimed", side_effect=save_old_run):
            await worker.scan()
        self.assertTrue(self.store.triggered("page-1", old_trigger["id"], "Claude Code"))
        self.incoming("@claude 继续处理", id="human-2")
        self.restart()
        await self.worker().scan()
        await self.worker().scan()

        _, old, fresh = self.store.all()
        self.assertEqual(self.calls, 2)
        self.assertEqual(fresh["agent"], "Claude Code")
        self.assertIsNone(fresh["resume_session_id"])
        self.assertEqual(fresh["session_id"], "actual-session")
        self.assertNotIn("session_id", old)
        self.assertFalse(fresh["primary"])
        self.assertEqual(value(self.notion.p, "最近运行 ID"), fresh["id"])

    async def test_legacy_prelaunch_failure_does_not_hide_a_potential_older_session(self):
        await self.worker().scan()
        original, = self.store.all()
        saved_session = original.pop("session_id")
        self.store.put(original)  # CLI outcome exists, but its session is missing.
        later = {key: original[key] for key in (
            "page_id", "agent", "snapshot", "project_settings", "workspace", "started_at", "delivery_format")}
        self.record_legacy_users_me_failure(dict(later, id="legacy-later"))
        self.notion.update("page-1", run_id="legacy-later", status="需处理")
        trigger = self.incoming("@codex 继续")
        await self.worker().scan()
        self.assertFalse(self.store.triggered("page-1", trigger["id"], "Codex"))
        self.assertEqual(self.calls, 1)
        self.assertTrue(any("会话 ID 缺失" in s for s in self.notion.comments.values()))

        self.store.put(dict(original, session_id=saved_session))
        await self.worker().scan()
        self.assertEqual(self.calls, 2)
        self.assertEqual(self.store.latest("page-1")["resume_session_id"], saved_session)

    async def test_confirmed_cli_launch_failure_reports_step_and_allows_retry(self):
        script = self.root / "bad-cli"
        script.write_text("#!/nonexistent/notion-agent-test-interpreter\n")
        script.chmod(0o700)
        self.config.agents["Codex"]["command"] = str(script)
        await Worker(self.config, self.notion, self.store).scan()
        failed, = self.store.all()
        self.assertEqual(failed["target_status"], "需处理")
        self.assertNotIn("pid", failed)
        self.assertNotIn("session_id", failed)
        notice = failed["timeline_answer"]
        self.assertIn("Agent 尚未启动", notice)
        self.assertIn("启动 Agent CLI", notice)
        self.assertIn("新增评论", notice)
        self.assertIn(notice, self.notion.timeline_text())
        self.assertNotIn("需要你确认", notice)

        self.incoming("@codex 修好配置后重试")
        self.config.agents["Codex"]["command"] = "/usr/bin/true"
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertIsNone(self.store.latest("page-1")["resume_session_id"])
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_uncertain_cli_launch_failure_protects_next_mention(self):
        async def uncertain_runner(config, run, store):
            run["phase"] = "spawning"
            store.put(run)
            raise RuntimeError("进程创建结果不明")

        await Worker(self.config, self.notion, self.store, uncertain_runner).scan()
        run, = self.store.all()
        self.assertNotIn("prelaunch_failure", run)
        self.incoming("@codex 重试")
        await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertTrue(any("会话 ID 缺失" in s for s in self.notion.comments.values()))

    async def test_recover_unstarted_agy_with_empty_event_log_allows_next_mention(self):
        self.notion.p["properties"]["执行 Agent"]["select"]["name"] = "agy"
        self.config.agents["agy"] = {"command": "/usr/bin/true"}

        async def save_unstarted(run, _config):
            (Path(run["run_dir"]) / "events.jsonl").touch()

        worker = self.worker()
        with patch.object(worker, "run_claimed", side_effect=save_unstarted):
            await worker.once()
        self.restart()
        await self.worker().once()
        failed, = self.store.all()
        self.assertEqual(failed["phase"], "complete")
        self.assertNotIn("protocol_error", failed)

        self.incoming("@agy 重新开始")
        await self.worker().once()

        self.assertEqual(self.calls, 1)
        retried = self.store.latest("page-1")
        self.assertIsNone(retried["resume_session_id"])
        self.assertEqual(retried["session_id"], "actual-session")

    async def test_disabled_agent_notice_retries_when_enabled(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.config.agents["Claude Code"]["enabled"] = False
        self.notion.update("page-1", status="草稿")
        self.incoming("@claude 检查")
        await self.worker().scan()
        await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertEqual(len(self.notion.comments), 1)
        self.config.agents["Claude Code"]["enabled"] = True
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        first = self.store.all()[0]
        self.assertEqual(first["agent"], "Claude Code")
        self.assertFalse(first["primary"])
        # Comment @ only targeted Claude for that turn; moving the card to 待办 still dispatches default assignee Codex.
        self.notion.update("page-1", status="待办")
        await self.worker().scan()
        self.assertEqual(self.calls, 2)
        second = self.store.all()[1]
        self.assertEqual(second["agent"], "Codex")
        self.assertTrue(second["primary"])
        self.assertIsNone(second["resume_session_id"])

    async def test_comment_dry_run_has_no_writes_or_execution(self):
        self.incoming("@codex 检查")
        await self.worker().scan(dry_run=True)
        self.assertEqual(self.calls, 0)
        self.assertFalse(self.store.all())
        self.assertFalse(self.notion.writes)
        self.assertFalse(self.notion.comments)

    async def test_auxiliary_failure_updates_issue_status(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        await self.worker().scan()
        async def fail(config, run, store):
            run.update(exit_code=1, protocol_success=False, answer="review 失败，请检查权限")
        self.incoming("@claude review")
        await Worker(self.config, self.notion, self.store, fail).scan()
        self.assertEqual(value(self.notion.p, "状态"), "需处理")
        self.assertEqual(value(self.notion.p, "最近运行 ID"), self.store.all()[-1]["id"])
        self.assertEqual(value(self.notion.p, "执行 Agent"), "Codex")
        self.assertEqual(self.notion.p["properties"]["执行次数"]["number"], 2)
        self.assertIn("review 失败，请检查权限", self.notion.timeline_text())

    async def test_timing_write_response_loss_does_not_double_count_or_rerun(self):
        original = self.notion.update_timings
        def ambiguous(page_id, stats):
            original(page_id, stats)
            self.notion.update_timings = original
            raise NotionError("timing write response lost")
        self.notion.update_timings = ambiguous
        worker = self.worker()
        await worker.scan()
        first = copy.deepcopy(self.notion.timing_writes[-1])
        self.assertEqual(self.store.all()[0]["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(self.store.pending_stats()[0]["channel"], "timings")
        self.stats_due()
        await worker.scan()
        self.assertEqual(self.calls, 1)
        self.assertFalse(self.store.pending_stats())
        self.assertEqual(self.notion.timing_writes[-1], first)
        self.assertEqual(first["execution_count"], 1)
        self.incoming("@codex 继续")
        await worker.scan()
        self.assertEqual(self.notion.timing_writes[-1]["execution_count"], 2)

    async def test_draft_rejection_has_no_execution_timing(self):
        self.notion.body_text = ""
        await self.worker().scan()
        self.assertEqual(value(self.notion.p, "状态"), "草稿")
        self.assertFalse(self.notion.timing_writes)

    async def test_context_excludes_later_pending_comments(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.incoming("@codex 第一个请求", "human-1", created="2099-01-01T00:01:00Z")
        self.incoming("@claude 第二个请求", "human-2", created="2099-01-01T00:02:00Z")
        self.incoming("@codex 第三个请求", "human-3", created="2099-01-01T00:03:00Z")
        await self.worker().scan()
        prompt = prompt_for(self.store.all()[0])
        self.assertIn("第一个请求", prompt)
        self.assertNotIn("第二个请求", prompt)
        self.assertNotIn("第三个请求", prompt)

    async def test_backlog_same_agent_comments_merge_in_order_and_survive_restart_and_retry(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.notion.update("page-1", status="草稿")
        self.incoming("@claude 写文档大纲，包含背景与目标", "c-1114", created="2099-01-01T11:14:00Z")
        self.incoming("补充背景材料：目标读者是研发团队", "c-1120", created="2099-01-01T11:20:00Z")
        self.incoming("@claude 再加一节风险与里程碑", "c-1125", created="2099-01-01T11:25:00Z")
        self.notion.fail_delivery_once = True

        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        run, = self.store.history("page-1")
        self.assertEqual(run["agent"], "Claude Code")
        self.assertEqual(run["phase"], "delivering")
        self.assertEqual(run["trigger"]["id"], "c-1114")
        self.assertEqual([item["id"] for item in run["supplements"]], ["c-1125"])
        prompt = (Path(run["run_dir"]) / "prompt.txt").read_text()
        self.assertEqual(prompt.count("@claude 写文档大纲，包含背景与目标"), 1)
        self.assertEqual(prompt.count("@claude 再加一节风险与里程碑"), 1)
        self.assertLess(prompt.index("@claude 写文档大纲，包含背景与目标"), prompt.index("@claude 再加一节风险与里程碑"))
        self.assertIn("补充背景材料：目标读者是研发团队", prompt)
        self.assertTrue(self.store.triggered("page-1", "c-1114", "Claude Code"))
        self.assertTrue(self.store.triggered("page-1", "c-1125", "Claude Code"))

        # Retry delivery after restart must not re-run either claimed comment.
        self.restart()
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.store.latest("page-1")["phase"], "complete")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

        self.restart()
        await self.worker().scan()
        self.assertEqual(self.calls, 1)

    async def test_backlog_interleaved_codex_queues_independently_and_preserves_order(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.notion.update("page-1", status="草稿")
        self.incoming("@claude 第一步：起草方案", "c-1", created="2099-01-01T11:14:00Z")
        self.incoming("@codex 独立审查方案", "c-2", created="2099-01-01T11:20:00Z")
        self.incoming("@claude 第二步：按审查补充", "c-3", created="2099-01-01T11:25:00Z")

        await self.worker().scan()
        await self.worker().scan()
        await self.worker().scan()
        self.restart()
        await self.worker().scan()

        runs = self.store.history("page-1")
        self.assertEqual(self.calls, 3)
        self.assertEqual([r["agent"] for r in runs], ["Claude Code", "Codex", "Claude Code"])
        self.assertEqual([r["trigger"]["id"] for r in runs], ["c-1", "c-2", "c-3"])
        self.assertNotIn("supplements", runs[0])
        self.assertEqual(runs[2]["resume_session_id"], runs[0]["session_id"])

    async def test_backlog_multi_target_comment_accounts_per_agent(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.notion.update("page-1", status="草稿")
        self.incoming("@claude 写初稿", "c-1", created="2099-01-01T11:14:00Z")
        self.incoming("@claude @codex 补风险节并由 codex 复核", "c-2", created="2099-01-01T11:25:00Z")

        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        claude_run, = self.store.history("page-1")
        self.assertEqual(claude_run["agent"], "Claude Code")
        self.assertEqual(claude_run["trigger"]["id"], "c-1")
        self.assertEqual([item["id"] for item in claude_run["supplements"]], ["c-2"])
        self.assertTrue(self.store.triggered("page-1", "c-1", "Claude Code"))
        self.assertTrue(self.store.triggered("page-1", "c-2", "Claude Code"))
        self.assertFalse(self.store.triggered("page-1", "c-2", "Codex"))

        self.restart()
        await self.worker().scan()
        self.assertEqual(self.calls, 2)
        codex_run = self.store.latest("page-1")
        self.assertEqual(codex_run["agent"], "Codex")
        self.assertEqual(codex_run["trigger"]["id"], "c-2")
        self.assertNotIn("supplements", codex_run)
        self.assertTrue(self.store.triggered("page-1", "c-2", "Codex"))

        # Reverse order: @codex @claude followed by @claude merges both Claude dispatches after Codex runs.
        self.incoming("@codex @claude 双目标任务", "c-3", created="2099-01-01T11:30:00Z")
        self.incoming("@claude 追加细节要求", "c-4", created="2099-01-01T11:35:00Z")
        await self.worker().scan()
        self.assertEqual(self.calls, 3)
        self.assertEqual(self.store.latest("page-1")["agent"], "Codex")
        self.assertEqual(self.store.latest("page-1")["trigger"]["id"], "c-3")

        self.restart()
        await self.worker().scan()
        self.assertEqual(self.calls, 4)
        merged_claude = self.store.latest("page-1")
        self.assertEqual(merged_claude["agent"], "Claude Code")
        self.assertEqual(merged_claude["trigger"]["id"], "c-3")
        self.assertEqual([item["id"] for item in merged_claude["supplements"]], ["c-4"])
        self.assertEqual(merged_claude["resume_session_id"], claude_run["session_id"])

        self.restart()
        await self.worker().scan()
        self.assertEqual(self.calls, 4)

    async def test_backlog_merge_with_codex_live_steer_and_restart(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.notion.update("page-1", status="草稿")
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'", ("2026-12-09T11:00:00+00:00",))
        self.store.db.commit()
        self.incoming("@claude 主指令：整理文档大纲", "c-1114", created="2026-12-09T11:14:00.000Z")
        self.incoming("@claude 接单前补充：加上验收清单", "c-1125", created="2026-12-09T11:25:00.000Z")
        self.incoming("@codex 稍后独立检查目录结构", "c-1130", created="2026-12-09T11:30:00.000Z")

        worker = self.worker()
        started, release = asyncio.Event(), asyncio.Event()
        offers = []

        class Turn:
            def offer(self, text, before_send, resolve):
                before_send(1)
                offers.append(text)
                resolve("steered")
                return "sending"

        async def runner(config, run, store):
            run.update(live_steer=True, phase="running", started_at="2026-12-09T11:40:15+00:00")
            store.put(run)
            worker.turns[run["id"]] = Turn()
            started.set()
            await release.wait()
            await self.fake_runner(config, run, store)

        worker.runner = runner
        await worker.scan(background=True)
        await started.wait()

        claude_run = self.store.latest("page-1")
        self.assertEqual(claude_run["agent"], "Claude Code")
        self.assertEqual(claude_run["trigger"]["id"], "c-1114")
        self.assertEqual([item["id"] for item in claude_run["supplements"]], ["c-1125"])
        prompt = (Path(claude_run["run_dir"]) / "prompt.txt").read_text()
        self.assertLess(prompt.index("@claude 主指令：整理文档大纲"), prompt.index("@claude 接单前补充：加上验收清单"))

        # New @claude comment arriving after claim still steers the live turn.
        self.incoming("@claude 开工后实时补充：补齐边界条件", "c-1140", created="2026-12-09T11:40:00.000Z")
        await worker.scan(background=True)
        await worker.scan(background=True)
        self.assertEqual(offers, ["@claude 开工后实时补充：补齐边界条件"])
        self.assertEqual([(item["comment"]["id"], item["status"]) for item in self.store.steers()], [("c-1140", "steered")])
        self.assertEqual(sum("补充已送入当前轮" in text for text in self.notion.comments.values()), 1)

        job = next(iter(worker.jobs.values()))[1]
        release.set()
        await job
        self.assertEqual(self.calls, 1)

        # After restart, Codex still runs independently while neither merged Claude comment nor steered comment replays.
        self.restart()
        await self.worker().scan()
        self.assertEqual(self.calls, 2)
        codex_run = self.store.latest("page-1")
        self.assertEqual(codex_run["agent"], "Codex")
        self.assertEqual(codex_run["trigger"]["id"], "c-1130")

        self.restart()
        await self.worker().scan()
        self.assertEqual(self.calls, 2)

    async def test_backlog_followup_steers_merge_and_send_claimed_notices(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.notion.update("page-1", status="草稿")
        self.incoming("@claude 首轮任务", "c-0", created="2026-12-09T11:00:00.000Z")
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'", ("2026-12-09T10:59:00+00:00",))
        self.store.db.commit()
        await self.worker().scan()
        source = self.store.latest("page-1")
        during = datetime.fromisoformat(source["started_at"]).replace(second=0, microsecond=0).isoformat()
        after = "2099-01-01T12:00:00Z"
        self.incoming("@claude 运行中漏掉的补充", "c-late-1", created=during)
        self.incoming("@claude 结束后追加的补充", "c-after-2", created=after)

        self.restart()
        await self.worker().scan()
        self.assertEqual(self.calls, 2)
        continued = self.store.latest("page-1")
        self.assertEqual(continued["resume_session_id"], source["session_id"])
        self.assertEqual(continued["trigger"]["id"], "c-late-1")
        self.assertEqual([item["id"] for item in continued["supplements"]], ["c-after-2"])
        prompt = (Path(continued["run_dir"]) / "prompt.txt").read_text()
        self.assertLess(prompt.index("@claude 运行中漏掉的补充"), prompt.index("@claude 结束后追加的补充"))
        self.assertEqual(self.store.steers()[0]["status"], "claimed")
        self.assertEqual(sum("已交给原会话的续聊任务" in text for text in self.notion.comments.values()), 1)

        self.restart()
        await self.worker().scan()
        self.assertEqual(self.calls, 2)

    async def test_auxiliary_project_move_holds_without_final_status_write(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        await self.worker().scan()
        self.incoming("@claude review")
        writes = len(self.notion.writes)
        async def moved(config, run, store):
            await self.fake_runner(config, run, store)
            self.notion.p["properties"]["执行机器"]["select"]["name"] = "another-machine"
        await Worker(self.config, self.notion, self.store, moved).scan()
        run = self.store.all()[-1]
        self.assertEqual(run["phase"], "hold")
        self.assertEqual(self.notion.writes[writes:], [("执行中", run["id"], "Claude Code 正在处理这个任务。")])

    async def test_foreign_run_never_resumes_or_reassigns(self):
        self.notion.update("page-1", status="草稿", run_id="foreign")
        self.incoming("@codex 继续")
        writes = len(self.notion.writes)
        await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertFalse(self.store.all())
        self.assertEqual(len(self.notion.writes), writes)
        self.assertTrue(any("不属于本机" in t for t in self.notion.comments.values()))

    async def test_resume_subprocess_receives_exact_session_and_stdin(self):
        script = self.root / "mock-resume"
        script.write_text('#!/usr/bin/env python3\nimport json,sys\nassert "resume" in sys.argv\nassert sys.argv[sys.argv.index("resume")+1] == "original-session"\nassert "本次用户评论" in sys.stdin.read()\nprint(json.dumps({"type":"thread.started","thread_id":"original-session"}))\nprint(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"continued"}}))\nprint(json.dumps({"type":"turn.completed"}))\n')
        script.chmod(0o700)
        run_dir = self.root / "resume-run"
        run_dir.mkdir()
        (run_dir / "prompt.txt").write_text("本次用户评论：继续")
        run = {"id": "resume", "page_id": "resume", "phase": "claimed", "agent": "Codex", "run_dir": str(run_dir),
               "workspace": str(self.root), "agent_settings": {"command": str(script)}, "resume_session_id": "original-session"}
        await execute(self.config, run, self.store)
        self.assertEqual(run["exit_code"], 0)
        self.assertEqual(run["session_id"], "original-session")
        self.assertEqual(run["answer"], "continued")

    async def test_comment_draft_without_agent_selection_uses_mention(self):
        self.notion.update("page-1", status="草稿")
        self.notion.p["properties"]["执行 Agent"]["select"] = None
        self.incoming("@codex 请检查")
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.store.all()[0]["agent"], "Codex")

    async def test_only_named_agents_are_automatically_dispatched(self):
        selection = self.notion.p["properties"]["执行 Agent"]
        worker = self.worker()
        for executor in (None, {"name": "我"}, {"name": "其他执行人"}):
            selection["select"] = executor
            await worker.scan()
        self.assertFalse(self.notion.writes)
        self.assertFalse(self.store.all())
        self.assertEqual(value(self.notion.p, "状态"), "待办")

        self.add_card("page-2", "demo")
        await worker.scan()
        self.assertEqual([r["page_id"] for r in self.store.all()], ["page-2"])
        self.assertEqual(value(self.notion.p, "状态"), "待办")

    async def test_incomplete_first_turn_recovers_instructions_once(self):
        self.project_instructions("initial project rules")

        async def interrupted(config, run, store):
            run.update(exit_code=1, protocol_success=False, session_id="actual-session", answer="")

        await Worker(self.config, self.notion, self.store, interrupted).scan()
        self.restart()
        self.incoming("@codex retry")
        await self.worker().scan()
        retry = self.store.latest("page-1")
        self.assertEqual(retry["resume_session_id"], "actual-session")
        self.assertTrue(retry["restore_instructions"])
        rules = task_instructions(Path(retry["run_dir"]))
        self.assertIn("initial project rules", rules)
        self.assertIn("task_outcome", rules)
        self.incoming("@codex next", "next")
        await self.worker().scan()
        self.assertEqual(task_instructions(Path(self.store.latest("page-1")["run_dir"])), "")

    async def test_wrong_session_does_not_advance_context(self):
        self.config.agents["agy"] = {"command": "/usr/bin/true", "enabled": True}
        self.notion.p = page(agent="agy")
        await self.worker().scan()
        self.notion.body_text = "updated issue body"
        self.incoming("additional context", "background")
        self.incoming("@agy continue")

        async def wrong_session(config, run, store):
            await self.fake_runner(config, run, store)
            run["session_id"] = "unrelated"
            run["answer"] = "wrong session output"
            run["final_answer"] = "wrong session final"

        await Worker(self.config, self.notion, self.store, wrong_session).scan()
        failed = self.store.latest("page-1")
        self.assertFalse(failed["protocol_success"])
        self.assertIsNone(failed["session_id"])
        self.assertNotIn("wrong session", failed["timeline_answer"])
        # History can also contain a mismatch recorded before output was discarded.
        failed["answer"] = "wrong session history"
        self.store.put(failed)
        self.restart()
        self.incoming("@agy retry", "next")
        await self.worker().scan()
        retry = self.store.latest("page-1")
        self.assertEqual(retry["resume_session_id"], "actual-session")
        self.assertNotIn("wrong session", prompt_for(retry))
        self.assertIn("updated issue body", prompt_for(retry))
        self.assertIn("additional context", prompt_for(retry))
        self.assertEqual(task_instructions(Path(retry["run_dir"])), "")

    async def test_failed_resume_can_retry_original_session(self):
        await self.worker().scan()
        self.incoming("@codex 继续")
        async def fail(config, run, store):
            run.update(exit_code=1, protocol_success=False, session_id=None, answer="CLI 连接失败")
        await Worker(self.config, self.notion, self.store, fail).scan()
        self.incoming("@codex 再试", "human-2")
        await self.worker().scan()
        self.assertEqual(self.store.all()[-1]["resume_session_id"], "actual-session")
        self.assertEqual(self.calls, 2)

    async def test_todo_dispatch_follows_current_assignee_and_reuses_per_agent_sessions(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.config.agents["agy"] = {"command": "/usr/bin/true", "enabled": True}
        agent_sessions = {"Codex": "codex-sess-1", "Claude Code": "claude-sess-1", "agy": "agy-sess-1"}
        prompts = []

        async def per_agent_runner(config, run, store):
            self.calls += 1
            prompts.append((run["agent"], run.get("resume_session_id"), (Path(run["run_dir"]) / "prompt.txt").read_text()))
            sid = run.get("resume_session_id") or agent_sessions[run["agent"]]
            run.update(
                exit_code=0,
                protocol_success=True,
                session_id=sid,
                answer=f'{run["agent"]} 第 {self.calls} 轮完成。\n{{"task_outcome":"ready_for_review","tests":"通过","limitations":""}}',
            )

        worker = Worker(self.config, self.notion, self.store, per_agent_runner)

        # 1. Codex first claim via 待办 creates Codex's session.
        await worker.scan()
        r1 = self.store.latest("page-1")
        self.assertEqual(r1["agent"], "Codex")
        self.assertIsNone(r1["resume_session_id"])
        self.assertEqual(r1["session_id"], "codex-sess-1")
        self.assertTrue(r1["primary"])

        # 2. Comment @claude creates Claude's independent session without changing default assignee (Codex).
        self.incoming("@claude 请协作审查当前实现", "c-review")
        await worker.scan()
        r2 = self.store.latest("page-1")
        self.assertEqual(r2["agent"], "Claude Code")
        self.assertIsNone(r2["resume_session_id"])
        self.assertEqual(r2["session_id"], "claude-sess-1")
        self.assertFalse(r2["primary"])
        self.assertEqual(value(self.notion.p, "执行 Agent"), "Codex")

        # 3. Edit body, add an unmentioned supplement comment, and set 待办 -> resumes Codex's session with latest body + comments.
        self.notion.body_text = "最新正文：补充第 2 条验收条件"
        self.incoming("未点名补充：记得检查边界条件", "c-note-1")
        self.notion.update("page-1", status="待办")
        await worker.scan()
        r3 = self.store.latest("page-1")
        self.assertEqual(r3["agent"], "Codex")
        self.assertNotEqual(r3["id"], r1["id"])
        self.assertNotEqual(r3["id"], r2["id"])
        self.assertEqual(r3["resume_session_id"], "codex-sess-1")
        self.assertTrue(r3["primary"])
        self.assertIn("续聊回复", r3["timeline_meta"])
        p3 = prompts[-1][2]
        self.assertIn("最新正文：补充第 2 条验收条件", p3)
        self.assertIn("Claude Code 第 2 轮完成", p3)
        self.assertIn("@claude 请协作审查当前实现", p3)
        self.assertIn("未点名补充：记得检查边界条件", p3)
        self.assertNotIn("开始处理这个任务", p3)

        # 4. Change assignee to Claude Code and set 待办 -> resumes Claude's existing session!
        self.notion.p["properties"]["执行 Agent"]["select"]["name"] = "Claude Code"
        self.notion.body_text = "最新正文：由 Claude 接手收尾"
        self.incoming("未点名补充：顺便核对文档", "c-note-2")
        self.notion.update("page-1", status="待办")
        await worker.scan()
        r4 = self.store.latest("page-1")
        self.assertEqual(r4["agent"], "Claude Code")
        self.assertNotEqual(r4["id"], r3["id"])
        self.assertEqual(r4["resume_session_id"], "claude-sess-1")
        self.assertTrue(r4["primary"])
        p4 = prompts[-1][2]
        self.assertIn("最新正文：由 Claude 接手收尾", p4)
        self.assertIn("Codex 第 3 轮完成", p4)
        self.assertIn("未点名补充：顺便核对文档", p4)

        # 5. Switch assignee back to Codex and set 待办 -> still resumes Codex's original session.
        self.notion.p["properties"]["执行 Agent"]["select"]["name"] = "Codex"
        self.notion.update("page-1", status="待办")
        await worker.scan()
        r5 = self.store.latest("page-1")
        self.assertEqual(r5["agent"], "Codex")
        self.assertEqual(r5["resume_session_id"], "codex-sess-1")
        self.assertTrue(r5["primary"])

        # 6. Switch assignee to agy (first time on this card) and set 待办 -> creates new session with prior context, then reuses it.
        self.notion.p["properties"]["执行 Agent"]["select"]["name"] = "agy"
        self.notion.update("page-1", status="待办")
        await worker.scan()
        r6 = self.store.latest("page-1")
        self.assertEqual(r6["agent"], "agy")
        self.assertIsNone(r6["resume_session_id"])
        self.assertEqual(r6["session_id"], "agy-sess-1")
        self.assertIn("Claude Code 第 4 轮完成", prompts[-1][2])
        self.assertIn("未点名补充：顺便核对文档", prompts[-1][2])

        self.notion.update("page-1", status="待办")
        await worker.scan()
        r7 = self.store.latest("page-1")
        self.assertEqual(r7["agent"], "agy")
        self.assertEqual(r7["resume_session_id"], "agy-sess-1")
        self.assertEqual(self.calls, 7)
        self.assertEqual(len({r["id"] for r in self.store.history("page-1")}), 7)

    async def test_todo_dispatch_respects_effective_assignee_inheritance_and_manual_assignees(self):
        self.enable_claude()
        self.notion.parent_property = "父任务"
        self.notion.p["properties"].pop("执行 Agent", None)
        self.notion.p["properties"]["执行人"] = {"type": "select", "select": {"name": "Codex"}}
        self.notion.update("page-1", status="草稿")

        child = page(agent="Codex")
        child["id"] = "child-1"
        child["properties"]["任务"] = {"type": "title", "title": rich("子卡")}
        child["properties"].pop("执行 Agent", None)
        child["properties"]["执行人"] = {"type": "select", "select": None}
        child["properties"]["父任务"] = {"type": "relation", "relation": [{"id": "page-1"}]}
        self.notion.extra_pages["child-1"] = child
        child_comments = []
        self.notion.list_comments = lambda page_id: list(child_comments) if page_id == "child-1" else []

        sessions = {"Codex": "child-codex-s1", "Claude Code": "child-claude-s1"}

        async def runner(config, run, store):
            self.calls += 1
            sid = run.get("resume_session_id") or sessions[run["agent"]]
            run.update(exit_code=0, protocol_success=True, session_id=sid,
                       answer='完成\n{"task_outcome":"ready_for_review","tests":"通过","limitations":""}')

        worker = Worker(self.config, self.notion, self.store, runner)

        # Child inherits Codex -> creates child-codex-s1.
        await worker.scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.store.latest("child-1")["agent"], "Codex")
        self.assertIsNone(self.store.latest("child-1")["resume_session_id"])

        # @claude on child creates child-claude-s1 without changing inherited assignee.
        child_comments.append({
            "id": "child-c1", "discussion_id": "d-child",
            "created_time": "2099-01-01T00:01:00.000Z",
            "rich_text": rich("@claude 协助看下子卡"),
        })
        await worker.scan()
        self.assertEqual(self.calls, 2)
        self.assertEqual(self.store.latest("child-1")["agent"], "Claude Code")
        self.assertIsNone(self.store.latest("child-1")["resume_session_id"])

        # Change parent assignee to Claude Code, set child back to 待办 -> child inherits Claude Code and resumes child-claude-s1.
        self.notion.p["properties"]["执行人"]["select"] = {"name": "Claude Code"}
        self.notion.update("child-1", status="待办")
        await worker.scan()
        self.assertEqual(self.calls, 3)
        self.assertEqual(self.store.latest("child-1")["agent"], "Claude Code")
        self.assertEqual(self.store.latest("child-1")["resume_session_id"], "child-claude-s1")

        # Set child assignee to None (overrides parent) and set 待办 -> not automatically dispatched.
        child["properties"]["执行人"]["select"] = {"name": "None"}
        self.notion.update("child-1", status="待办")
        writes_before = len(self.notion.writes)
        await worker.scan()
        self.assertEqual(self.calls, 3)
        self.assertEqual(value(child, "状态"), "待办")
        self.assertEqual(len(self.notion.writes), writes_before)

        # Explicit @codex mention on None-assigned child still works and resumes child-codex-s1.
        child_comments.append({
            "id": "child-c2", "discussion_id": "d-child",
            "created_time": "2099-01-01T00:02:00.000Z",
            "rich_text": rich("@codex 继续收尾"),
        })
        await worker.scan()
        self.assertEqual(self.calls, 4)
        self.assertEqual(self.store.latest("child-1")["agent"], "Codex")
        self.assertEqual(self.store.latest("child-1")["resume_session_id"], "child-codex-s1")

    async def test_simultaneous_todo_and_comment_avoids_duplicate_dispatch(self):
        self.enable_claude()
        worker = self.worker()

        # Case A: Card in 待办 (Codex) + @codex comment simultaneously in background mode -> runs once, no duplicate.
        self.incoming("@codex 请优先处理这个问题", "c-sim-1")
        await worker.scan(background=True)
        for _, job in list(worker.jobs.values()):
            await job
        await worker.scan(background=True)
        for _, job in list(worker.jobs.values()):
            await job
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(self.store.history("page-1")), 1)
        self.assertEqual(self.store.latest("page-1")["trigger"]["id"], "c-sim-1")

        # Case B: Card in 待办 (Codex) + @claude comment simultaneously -> runs Claude once, does not also run Codex.
        self.notion.update("page-1", status="待办")
        self.incoming("@claude 先帮我 review", "c-sim-2")
        await worker.scan(background=True)
        for _, job in list(worker.jobs.values()):
            await job
        await worker.scan(background=True)
        for _, job in list(worker.jobs.values()):
            await job
        self.assertEqual(self.calls, 2)
        self.assertEqual(self.store.latest("page-1")["agent"], "Claude Code")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(value(self.notion.p, "执行 Agent"), "Codex")

        # Case C: Mid-scan race where @codex arrives after scan_comments read comments, right before 待办 accept().
        self.notion.update("page-1", status="待办")
        original_list = self.notion.list_comments
        race_calls = 0

        def racing_list_comments(page_id):
            nonlocal race_calls
            race_calls += 1
            if race_calls == 2:
                self.incoming("@codex 竞态窗口内的补充指令", "c-race-codex")
            return original_list(page_id)

        self.notion.list_comments = racing_list_comments
        try:
            await worker.scan()
        finally:
            self.notion.list_comments = original_list
        self.assertEqual(self.calls, 3)
        race_run = self.store.latest("page-1")
        self.assertEqual(race_run["agent"], "Codex")
        self.assertEqual(race_run["resume_session_id"], "actual-session")
        self.assertTrue(self.store.triggered("page-1", "c-race-codex", "Codex"))
        self.assertIn("@codex 竞态窗口内的补充指令", (Path(race_run["run_dir"]) / "prompt.txt").read_text())

        # Next scan must NOT re-dispatch the already-consumed @codex comment.
        await worker.scan()
        self.assertEqual(self.calls, 3)

        # Case D: Mid-scan race where @claude arrives between scan_comments and Codex's 待办 accept() -> not swallowed.
        self.notion.update("page-1", status="待办")
        race_calls = 0

        def racing_other_agent(page_id):
            nonlocal race_calls
            race_calls += 1
            if race_calls == 2:
                self.incoming("@claude 竞态窗口内的跨 Agent 评论", "c-race-claude")
            return original_list(page_id)

        self.notion.list_comments = racing_other_agent
        try:
            await worker.scan()
        finally:
            self.notion.list_comments = original_list
        self.assertEqual(self.calls, 4)
        codex_run = self.store.latest("page-1")
        self.assertEqual(codex_run["agent"], "Codex")
        self.assertFalse(self.store.triggered("page-1", "c-race-claude", "Claude Code"))
        self.assertNotIn("@claude 竞态窗口内的跨 Agent 评论", (Path(codex_run["run_dir"]) / "prompt.txt").read_text())

        # Next scan dispatches Claude cleanly for that comment.
        await worker.scan()
        self.assertEqual(self.calls, 5)
        self.assertEqual(self.store.latest("page-1")["agent"], "Claude Code")
        self.assertEqual(self.store.latest("page-1")["trigger"]["id"], "c-race-claude")

        # Case E: Fast-finishing background comment run on a 待办 card is skipped by the same scan's 待办 loop.
        self.add_card("page-2", "demo")
        self.notion.card("page-2")["properties"]["状态"]["status"]["name"] = "草稿"
        self.notion.update("page-1", status="待办")
        self.incoming("@codex 快速完成的并发评论", "c-fast-bg")
        await worker.scan(background=True)
        for _, job in list(worker.jobs.values()):
            await job
        self.assertEqual(self.calls, 6)
        self.assertEqual(self.store.latest("page-1")["trigger"]["id"], "c-fast-bg")

    async def test_todo_session_reuse_preserves_worktree_lock_missing_session_terminal_and_serial(self):
        self.enable_claude()
        self.enable_fake_worktrees(write_config=False)
        remote = self.relation_project()
        remote["project-1"]["worktree"] = True

        # 1. Codex binds worktree on first claim; toggling Worktree off still keeps Claude's 待办 in the same worktree.
        await self.worker().scan()
        r1 = self.store.latest("page-1")
        self.assertTrue(r1.get("workspace_ready"))
        bound_ws = r1["workspace"]
        bound_branch = r1["workspace_branch"]

        remote["project-1"]["worktree"] = False
        self.notion.p["properties"]["执行 Agent"]["select"]["name"] = "Claude Code"
        self.notion.update("page-1", status="待办")
        await self.worker().scan()
        r2 = self.store.latest("page-1")
        self.assertEqual(r2["agent"], "Claude Code")
        self.assertEqual(r2["workspace"], bound_ws)
        self.assertEqual(r2["workspace_branch"], bound_branch)

        # 2. Locked Codex session blocks 待办 for Codex (dry-run & scan), while Claude Code on the same card stays usable.
        locked_run = {
            **copy.deepcopy(r1),
            "id": "codex-locked-run",
            "session_locked": True,
            "locked_session_id": r1["session_id"],
        }
        self.store.put(locked_run)
        self.notion.update("page-1", status="待办", run_id=locked_run["id"])
        self.notion.p["properties"]["执行 Agent"]["select"]["name"] = "Codex"
        dry = await self.worker().scan(dry_run=True)
        self.assertFalse(dry[0]["eligible"])
        self.assertIn("原会话已永久锁定", dry[0]["reason"])
        calls_before = self.calls
        await self.worker().scan()
        self.assertEqual(self.calls, calls_before)
        self.assertEqual(value(self.notion.p, "状态"), "草稿")
        self.assertIn("原会话已永久锁定", value(self.notion.p, "运行摘要"))

        self.notion.p["properties"]["执行 Agent"]["select"]["name"] = "Claude Code"
        self.notion.update("page-1", status="待办")
        await self.worker().scan()
        self.assertEqual(self.calls, calls_before + 1)
        self.assertEqual(self.store.latest("page-1")["agent"], "Claude Code")
        self.assertEqual(self.store.latest("page-1")["resume_session_id"], r2["session_id"])

        # 3. Missing session ID on Claude blocks 待办 back to 草稿 without launching CLI.
        broken = self.store.latest("page-1")
        broken["session_id"] = None
        broken["resume_session_id"] = None
        self.store.put(broken)
        self.notion.update("page-1", status="待办")
        await self.worker().scan()
        self.assertEqual(self.calls, calls_before + 1)
        self.assertEqual(value(self.notion.p, "状态"), "草稿")
        self.assertIn("会话 ID 缺失", value(self.notion.p, "运行摘要"))

        # Restore Claude session ID and test terminal close + reopen + same-card serial.
        broken["session_id"] = r2["session_id"]
        broken["resume_session_id"] = r2["session_id"]
        self.store.put(broken)
        self.notion.update("page-1", status="完成")
        self.incoming("@claude 关闭期间旧评论", "c-closed-period", created="2026-12-10T10:05:00Z")
        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 10, 10, 10, 0, tzinfo=timezone.utc)
            await self.worker().scan()
        self.assertEqual(self.calls, calls_before + 1)

        # Reopen to 待办 -> old closed-period comment is ignored; Claude runs via 待办 and blocks concurrent @agy/codex until done.
        self.notion.p["last_edited_time"] = "2026-12-10T10:15:00Z"
        self.notion.update("page-1", status="待办")
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_runner(config, run, store):
            started.set()
            await release.wait()
            await self.fake_runner(config, run, store)

        worker = Worker(self.config, self.notion, self.store, slow_runner)
        await worker.scan(background=True)
        await asyncio.wait_for(started.wait(), 1)
        self.assertEqual(len(worker.jobs), 1)
        self.incoming("@claude 运行中并发检查", "c-while-busy")
        await worker.scan(background=True)
        self.assertEqual(len(worker.jobs), 1)
        release.set()
        for _, job in list(worker.jobs.values()):
            await job
        self.assertFalse(self.store.triggered("page-1", "c-closed-period", "Claude Code"))
        self.assertEqual(self.store.latest("page-1")["resume_session_id"], r2["session_id"])

    def relation_project(self):
        self.notion.project_property_type = "relation"
        self.notion.project_relation_target = "remote-projects"
        self.config.projects_data_source_id = "remote-projects"
        self.notion.p["properties"]["项目"] = {"type": "relation", "relation": [{"id": "project-1"}]}
        self.notion.p["properties"].pop("执行机器", None)
        remote = {"project-1": {"name": "demo", "path": str(self.root), "machine_id": "test-machine",
                                "notion_page_id": "project-1", "notion_last_edited_time": "v1"}}
        def project_properties(entry):
            props = {
                "项目": {"type": "title", "title": rich(entry["name"])},
                "执行机器": {"type": "rich_text", "rich_text": rich(entry["machine_id"])},
                "本机目录": {"type": "rich_text", "rich_text": rich(entry["path"])},
            }
            if "worktree" in entry:
                props["Worktree"] = {"type": "checkbox", "checkbox": entry["worktree"]}
            return props
        def load_projects(source, machine, by_id=False):
            loaded = {}
            for pid, entry in remote.items():
                item = {k: v for k, v in copy.deepcopy(entry).items() if k != "worktree"}
                wp = project_worktree_provider(project_properties(entry))
                if wp is not None:
                    item["workspace_provider"] = wp
                loaded[pid] = item
            return loaded
        self.notion.projects = load_projects
        original_page = self.notion.page
        original_body = self.notion.body
        def project_page(id):
            if id not in remote:
                return original_page(id)
            return {"last_edited_time": remote[id]["notion_last_edited_time"], "properties": project_properties(remote[id])}
        self.notion.page = project_page
        self.notion.body = lambda id: "项目指令" if id in remote else original_body(id)
        return remote

    def subitem_tree(self):
        self.relation_project()
        self.notion.parent_property = "父项目"
        child = self.notion.p
        root = copy.deepcopy(child)
        root["id"] = "root"
        root["properties"]["状态"]["status"]["name"] = "完成"
        root["properties"]["执行 Agent"]["select"]["name"] = "Claude Code"
        root["properties"]["类型"]["select"]["name"] = "代码"
        parent = copy.deepcopy(root)
        parent["id"] = "parent"
        parent["url"] = "https://www.notion.so/parent-link"
        parent["properties"]["任务"]["title"] = rich("直接父卡标题")
        for card, ancestor in ((parent, root), (child, parent)):
            card["properties"]["父项目"] = {"type": "relation", "relation": [{"id": ancestor["id"]}]}
            card["properties"]["项目"]["relation"] = []
            for key in ("执行 Agent", "类型"):
                card["properties"][key]["select"] = None
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.notion.extra_pages.update(parent=parent, root=root)
        bodies = {"root": "祖卡独有正文", "parent": "直接父卡正文", child["id"]: "当前任务", "project-1": "项目指令"}
        self.notion.body = lambda key: bodies[key]
        return child, parent, root, bodies

    async def test_manual_assignee_overrides_parent_without_blocking_explicit_mention(self):
        child, _, _, _ = self.subitem_tree()
        child["properties"]["执行 Agent"]["select"] = {"name": "我"}
        worker = self.worker()
        await worker.scan()
        self.assertFalse(self.store.all())
        self.assertEqual(value(child, "状态"), "待办")

        self.incoming("@codex 帮我查一下")
        await worker.scan()
        self.assertEqual([r["agent"] for r in self.store.all()], ["Codex"])

    async def test_renamed_assignee_supports_inheritance_none_and_delivery(self):
        child, parent, root, _ = self.subitem_tree()
        for card in (child, parent, root):
            props = card["properties"]
            props["执行人"] = props.pop("执行 Agent")
        child["properties"]["执行人"]["select"] = {"name": "None"}
        worker = self.worker()
        await worker.scan()
        self.assertFalse(self.store.all())
        self.assertEqual(value(child, "状态"), "待办")

        child["properties"]["执行人"]["select"] = None
        await worker.scan()
        self.assertEqual([r["agent"] for r in self.store.all()], ["Claude Code"])
        self.assertEqual(value(child, "状态"), "待我验收")

    async def test_subitem_inherits_and_resumes_with_only_fresh_direct_parent_context(self):
        child, parent, root, bodies = self.subitem_tree()
        worker = self.worker()
        with patch.object(self.notion, "body", wraps=self.notion.body) as body:
            await worker.scan()
            bodies["parent"] = "父卡修订正文"
            self.incoming("@claude 请继续")
            await worker.scan()
        self.assertNotIn(("root",), [call.args for call in body.call_args_list])
        runs = self.store.history(child["id"])
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[1]["resume_session_id"], "actual-session")
        for run, expected in zip(runs, ("直接父卡正文", "父卡修订正文")):
            snap = run["snapshot"]
            self.assertEqual((snap["agent"], snap["kind"], snap["project"]), ("Claude Code", "代码", "project-1"))
            directory = Path(run["run_dir"])
            self.assertEqual(json.loads((directory / "snapshot.json").read_text())["snapshot"], snap)
            prompt = (directory / "prompt.txt").read_text()
            for field, actual in (("url", parent["url"]), ("body", expected), ("title", "直接父卡标题")):
                self.assertEqual(snap["parent"][field], actual)
                self.assertIn(actual, prompt)
            self.assertNotIn("祖卡独有正文", prompt)
        self.assertEqual(value(child, "状态"), "待我验收")
        for ancestor in (root, parent):
            self.assertEqual(value(ancestor, "状态"), "完成")
            self.assertFalse(self.store.history(ancestor["id"]))
        self.assertFalse(value(child, "项目"))

    async def test_subitem_overrides_remote_project_agent_and_type(self):
        child, parent, root, _ = self.subitem_tree()
        root["properties"]["项目"]["relation"] = [{"id": "foreign-project"}]
        self.incoming("@codex 开始")
        await self.worker().scan()
        self.assertFalse(self.notion.comments)
        self.assertFalse(self.notion.writes)
        child["properties"]["项目"]["relation"] = [{"id": "project-1"}]
        child["properties"]["执行 Agent"]["select"] = {"name": "Codex"}
        parent["properties"]["类型"]["select"] = {"name": "调研"}
        await self.worker().scan()
        snap = self.store.all()[0]["snapshot"]
        self.assertEqual((snap["agent"], snap["kind"], snap["project"]), ("Codex", "调研", "project-1"))
        child["properties"]["类型"]["select"] = {"name": "代码"}
        self.incoming("@codex 再检查", "human-2")
        await self.worker().scan()
        self.assertEqual(self.store.all()[-1]["snapshot"]["kind"], "代码")

    async def test_inherited_route_changed_before_delivery_holds_child_only(self):
        child, parent, root, _ = self.subitem_tree()
        async def move(config, run, store):
            await self.fake_runner(config, run, store)
            root["properties"]["项目"]["relation"] = [{"id": "foreign-project"}]
        await Worker(self.config, self.notion, self.store, move).scan()
        self.assertEqual(self.store.history(child["id"])[0]["phase"], "hold")
        self.assertEqual(value(parent, "状态"), "完成")
        self.assertEqual(value(root, "状态"), "完成")

    async def test_subitem_parent_edit_during_claim_retries_without_starting(self):
        child, parent, _, _ = self.subitem_tree()
        original = self.notion.body
        def edit_parent(key):
            if key == "parent":
                parent["last_edited_time"] = "v2"
            return original(key)
        self.notion.body = edit_parent
        await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertEqual(value(child, "状态"), "待办")
        await self.worker().scan()
        self.assertEqual(self.calls, 1)

    async def test_relation_routes_from_project_without_task_machine(self):
        self.relation_project()
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        run = self.store.all()[0]
        self.assertEqual(run["snapshot"]["project"], "project-1")
        self.assertEqual(run["project_settings"]["name"], "demo")
        self.assertEqual(run["machine"], "test-machine")
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_relation_project_rename_keeps_routing_identity(self):
        remote = self.relation_project()
        async def rename(config, run, store):
            await self.fake_runner(config, run, store)
            remote["project-1"]["name"] = "renamed"
        await Worker(self.config, self.notion, self.store, rename).scan()
        self.assertEqual(self.store.all()[0]["phase"], "complete")

    async def test_relation_project_move_after_execution_holds_delivery(self):
        remote = self.relation_project()
        async def move(config, run, store):
            await self.fake_runner(config, run, store)
            remote["project-1"]["machine_id"] = "other-machine"
        await Worker(self.config, self.notion, self.store, move).scan()
        self.assertEqual(self.store.all()[0]["phase"], "hold")
        self.assertEqual(value(self.notion.p, "状态"), "执行中")

    async def test_relation_requires_exactly_one_project(self):
        self.relation_project()
        worker = self.worker()
        worker.refresh_projects()
        self.notion.p["properties"]["项目"]["relation"] = []
        self.assertIn("只选择一个", worker.candidate(self.notion.p))
        self.notion.p["properties"]["项目"]["relation"] = [{"id": "project-1"}, {"id": "project-2"}]
        self.assertIn("只选择一个", worker.candidate(self.notion.p))

    def project_instructions(self, text):
        self.config.projects["demo"].update(notion_page_id="project-page", notion_last_edited_time="v1")
        original_page = self.notion.page
        original_body = self.notion.body
        self.notion.page = lambda id: {"last_edited_time": "v1"} if id == "project-page" else original_page(id)
        self.notion.body = lambda id: text if id == "project-page" else original_body(id)

    async def test_project_body_is_snapshotted_separately_from_task(self):
        self.project_instructions("每次修改需要 review。\n保留已有改动。")
        await self.worker().scan()
        run = self.store.all()[0]
        self.assertEqual(run["project_settings"]["instructions"], "每次修改需要 review。\n保留已有改动。")
        self.assertEqual((Path(run["run_dir"]) / "project-instructions.txt").read_text(), run["project_settings"]["instructions"])
        self.assertNotIn("每次修改需要 review", (Path(run["run_dir"]) / "prompt.txt").read_text())
        self.config.projects["demo"]["instructions"] = "later edit"
        self.assertNotEqual(self.store.all()[0]["project_settings"]["instructions"], "later edit")

    async def test_resume_reads_new_comments_and_task_without_reloading_session_rules(self):
        self.config.agent_guide_page_id = "guide"
        self.project_instructions("first project rules")
        self.notion.body_text = "original task"
        await self.worker().scan()
        self.restart()
        note = self.incoming("extra context", "note")
        self.incoming("@codex continue", "first")
        with patch.object(self.notion, "body", wraps=self.notion.body) as body:
            await self.worker().scan()
            self.assertNotIn(("guide",), [c.args for c in body.call_args_list])
            self.assertNotIn(("project-page",), [c.args for c in body.call_args_list])
        resumed = self.store.latest("page-1")
        self.assertEqual(task_instructions(Path(resumed["run_dir"])), "")
        self.assertNotIn("original task", prompt_for(resumed))
        self.assertIn("extra context", prompt_for(resumed))
        self.incoming("@codex again", "second")
        await self.worker().scan()
        prompt = prompt_for(self.store.latest("page-1"))
        self.assertIn("@codex again", prompt)
        self.assertNotIn("extra context", prompt)
        self.assertNotIn("@codex continue", prompt)
        note["rich_text"] = rich("changed context")
        self.notion.body_text = "changed task"
        self.incoming("@codex next", "third")
        await self.worker().scan()
        prompt = prompt_for(self.store.latest("page-1"))
        self.assertIn("changed context", prompt)
        self.assertIn("changed task", prompt)

    async def test_project_body_failure_prevents_claim_and_execution(self):
        self.project_instructions("instructions")
        original = self.notion.body
        def unsupported(id):
            if id == "project-page":
                raise ValueError("unsupported block")
            return original(id)
        self.notion.body = unsupported
        await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertFalse(self.store.all())
        self.assertEqual(value(self.notion.p, "状态"), "草稿")

    async def test_project_edit_during_read_skips_launch(self):
        self.project_instructions("instructions")
        original = self.notion.page
        self.notion.page = lambda id: {"last_edited_time": "v2"} if id == "project-page" else original(id)
        await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertFalse(self.store.all())

    async def test_default_project_instructions_are_not_inherited(self):
        self.config.projects["default"] = {"path": str(self.root), "instructions": "default-only"}
        await self.worker().scan()
        run = self.store.all()[0]
        self.assertNotIn("default-only", (Path(run["run_dir"]) / "project-instructions.txt").read_text())

    async def test_success_and_no_duplicate_scan(self):
        worker = self.worker()
        await worker.scan()
        await worker.scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(len(self.notion.blocks), 0)
        self.assertEqual(len(self.notion.comments), 2)
        self.assertEqual(self.store.all()[0]["phase"], "complete")
        self.assertEqual(self.notion.body_text, "请输出测试报告，验收：给出结论。")

    async def test_conversation_has_only_readable_content_and_summary(self):
        await self.notice_first_worker().once()
        messages = list(self.notion.comments.values())
        self.assertEqual(messages, ["Codex 开始处理这个任务。", "已将回复写入正文「对话记录」。"])
        self.assertEqual(list(self.notion.comment_names.values()), ["调度程序", "Codex"])
        self.assertIn("结论：通过。", self.notion.timeline_text())
        summary = value(self.notion.p, "运行摘要")
        self.assertEqual(summary, "已完成，等你验收。")
        self.assertNotIn(self.store.all()[0]["id"], "\n".join(messages) + self.notion.timeline_text() + summary)
        self.assertFalse(self.notion.blocks)

    async def test_claude_answer_is_signed_as_claude(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.notion.p["properties"]["执行 Agent"]["select"]["name"] = "Claude Code"
        await self.notice_first_worker().once()
        self.assertEqual(list(self.notion.comment_names.values()), ["调度程序", "Claude Code"])

    async def test_workspace_guide_is_saved_and_not_inserted_into_task(self):
        self.config.agent_guide_page_id = "guide"
        original = self.notion.body
        self.notion.body = lambda id: "使用工作区的说明" if id == "guide" else original(id)
        await self.worker().scan()
        run = self.store.all()[0]
        self.assertEqual(run["workspace_guide"]["content"], "使用工作区的说明")
        self.assertEqual((Path(run["run_dir"]) / "workspace-guide.txt").read_text(), "使用工作区的说明")

    async def test_lost_delivery_response_reconciles_without_rerunning(self):
        self.notion.fail_delivery_once = True
        worker = self.worker()
        await worker.scan()
        self.assert_delivery_pending()
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "执行中")
        await worker.scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(self.notion.blocks), 0)
        self.assertEqual(len(self.notion.comments), 2)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_reset_after_delivery_creates_new_run(self):
        worker = self.worker()
        await worker.scan()
        first = value(self.notion.p, "最近运行 ID")
        self.notion.update("page-1", status="待办")
        await worker.scan()
        self.assertEqual(self.calls, 2)
        self.assertNotEqual(first, value(self.notion.p, "最近运行 ID"))

    async def test_other_machine_and_unknown_project_not_started(self):
        self.notion.p["properties"]["执行机器"]["select"]["name"] = "other"
        await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertEqual(value(self.notion.p, "状态"), "待办")
        self.notion.p["properties"]["执行机器"]["select"]["name"] = "test-machine"
        self.notion.p["properties"]["项目"]["select"]["name"] = "missing"
        await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertEqual(value(self.notion.p, "状态"), "草稿")

    async def test_invalid_task_returns_to_draft_until_explicit_resubmission(self):
        self.notion.p["properties"]["类型"]["select"]["name"] = ""
        worker = self.worker()
        await worker.scan()
        self.assertEqual(value(self.notion.p, "状态"), "草稿")
        self.assertIn("请选择任务类型", value(self.notion.p, "运行摘要"))
        self.assertEqual(self.calls, 0)
        writes = len(self.notion.writes)
        self.notion.p["properties"]["类型"]["select"]["name"] = "代码"
        await worker.scan()
        self.assertEqual(len(self.notion.writes), writes)
        self.assertEqual(self.calls, 0)
        self.notion.update("page-1", status="待办")
        await worker.scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")

    async def test_reject_preserves_human_changes_since_scan(self):
        self.notion.p["properties"]["类型"]["select"]["name"] = ""
        original_query = self.notion.query
        def edited_query(*args, **kwargs):
            rows = original_query(*args, **kwargs)
            self.notion.update("page-1", status="完成")
            return rows
        self.notion.query = edited_query
        await self.worker().scan()
        self.assertEqual(value(self.notion.p, "状态"), "完成")
        self.assertEqual(self.calls, 0)

    async def test_empty_body_not_started_and_dry_run_is_read_only(self):
        self.notion.body_text = " "
        rows = await self.worker().scan(dry_run=True)
        self.assertFalse(rows[0]["eligible"])
        self.assertFalse(self.notion.writes)
        self.assertFalse(self.store.all())

    async def test_ambiguous_spawning_blocks_restarts(self):
        self.add_card("page-2", "demo")
        self.store.put({"id": "uncertain", "page_id": "page-1", "phase": "spawning"})
        await self.worker().scan()
        await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.store.get("uncertain")["phase"], "hold")
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待办")

    async def test_failure_requires_attention(self):
        async def fail(config, run, store):
            run.update(exit_code=1, protocol_success=False, answer="测试未通过")
        await Worker(self.config, self.notion, self.store, fail).scan()
        self.assertEqual(value(self.notion.p, "状态"), "需处理")

    async def test_no_structured_verdict_requires_attention(self):
        async def unstructured(config, run, store):
            run.update(exit_code=0, protocol_success=True, answer="完成啦")
        await Worker(self.config, self.notion, self.store, unstructured).scan()
        self.assertEqual(value(self.notion.p, "状态"), "需处理")

    async def test_human_reroute_preserved_and_blocks_new_work(self):
        async def reroute(config, run, store):
            await self.fake_runner(config, run, store)
            self.notion.p["properties"]["执行机器"]["select"]["name"] = "other-machine"
        await Worker(self.config, self.notion, self.store, reroute).scan()
        self.assertEqual(self.store.all()[0]["phase"], "hold")
        self.assertEqual(value(self.notion.p, "执行机器"), "other-machine")
        self.assertEqual(value(self.notion.p, "状态"), "执行中")

    async def test_live_recovery_not_reexecuted(self):
        worker = self.worker()
        self.add_card("page-2", "demo")
        self.store.put({"id": "live", "page_id": "page-1", "phase": "running", "pid": os.getpid()})
        await worker.scan()
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.store.get("live")["phase"], "running")
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待办")

    async def test_completed_process_crash_recovery_delivers_attention(self):
        self.notion.fail_delivery_once = True
        worker = self.worker()
        await worker.scan()
        run = self.assert_delivery_pending()
        run.update(phase="running", pid=99999999)
        self.store.put(run)
        await worker.scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "需处理")

    async def test_actual_subprocess_runner_with_mock_cli(self):
        script = self.root / "mock-cli"
        script.write_text('#!/usr/bin/env python3\nimport json,sys\nsys.stdin.read()\nprint(json.dumps({"type":"thread.started","thread_id":"mock-thread"}))\nprint(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"hello"}}))\nprint(json.dumps({"type":"turn.completed"}))\n')
        script.chmod(0o700)
        run_dir = self.root / "run"
        run_dir.mkdir()
        (run_dir / "prompt.txt").write_text("prompt `$(do not run)`")
        run = {"id": "mock", "page_id": "mock", "phase": "claimed", "agent": "Codex", "run_dir": str(run_dir),
               "workspace": str(run_dir), "agent_settings": {"command": str(script)}}
        await execute(self.config, run, self.store)
        self.assertEqual(run["exit_code"], 0)
        self.assertEqual(run["session_id"], "mock-thread")
        self.assertTrue(run["protocol_success"])

    async def test_subprocess_timeout_stops_process(self):
        script = self.root / "sleep-cli"
        script.write_text('#!/usr/bin/env python3\nimport time\ntime.sleep(30)\n')
        script.chmod(0o700)
        run_dir = self.root / "run"
        run_dir.mkdir()
        (run_dir / "prompt.txt").write_text("prompt")
        run = {"id": "timeout", "page_id": "timeout", "phase": "claimed", "agent": "Codex", "run_dir": str(run_dir),
               "workspace": str(run_dir), "agent_settings": {"command": str(script)}}
        self.config.timeout_seconds = 0.1
        await execute(self.config, run, self.store)
        self.assertIn("超时", run["error"])
        self.assertFalse(run["protocol_success"])

    async def test_actual_claude_subprocess_protocol(self):
        script = self.root / "mock-claude"
        script.write_text('#!/usr/bin/env python3\nimport json,sys\nsys.stdin.read()\nprint(json.dumps({"type":"system","subtype":"init","session_id":"claude-session"}))\nprint(json.dumps({"type":"result","subtype":"success","session_id":"claude-session","result":"report"}))\n')
        script.chmod(0o700)
        run_dir = self.root / "claude-run"
        run_dir.mkdir()
        (run_dir / "prompt.txt").write_text("prompt")
        run = {"id": "claude", "page_id": "claude", "phase": "claimed", "agent": "Claude Code", "run_dir": str(run_dir),
               "workspace": str(run_dir), "agent_settings": {"command": str(script)}}
        await execute(self.config, run, self.store)
        self.assertEqual(run["session_id"], "claude-session")
        self.assertEqual(run["answer"], "report")
        self.assertTrue(run["protocol_success"])

    async def test_shutdown_cancels_process_and_keeps_delivery(self):
        async def interrupted(config, run, store):
            raise asyncio.CancelledError()
        worker = Worker(self.config, self.notion, self.store, interrupted)
        with self.assertRaises(asyncio.CancelledError):
            await worker.scan()
        saved = self.store.all()[0]
        self.assertEqual(saved["phase"], "delivering")
        self.assertEqual(saved["target_status"], "需处理")
        await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertEqual(value(self.notion.p, "状态"), "需处理")

    async def test_final_status_response_lost_does_not_rerun(self):
        original = self.notion.update
        lost = [False]
        def update(page_id, **kwargs):
            original(page_id, **kwargs)
            if kwargs.get("status") == "待我验收" and not lost[0]:
                lost[0] = True
                raise NotionError("status response lost")
        self.notion.update = update
        worker = self.worker()
        await worker.scan()
        self.assert_delivery_pending()
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(value(self.notion.p, "运行摘要"), "已完成，等你验收。")
        await worker.scan()
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(self.notion.blocks), 0)
        self.assertEqual(len(self.notion.comments), 2)
        self.assertEqual(self.store.all()[0]["phase"], "complete")

    async def test_remote_projects_refresh_and_dry_run_does_not_sync(self):
        self.config.projects_data_source_id = "remote"
        remote = {"demo": {"path": str(self.root)}}
        self.notion.projects = lambda source, machine: copy.deepcopy(remote)
        syncs = []
        self.notion.register = lambda machine, keys: syncs.append(keys)
        worker = self.worker()
        await worker.scan(dry_run=True)
        self.assertFalse(syncs)
        remote.clear()
        rows = await worker.scan(dry_run=True)
        self.assertFalse(rows[0]["eligible"])
        self.assertFalse(self.config.projects)

    async def test_remote_project_failure_never_uses_stale_mapping(self):
        self.config.projects_data_source_id = "remote"
        def unavailable(source, machine):
            raise NotionError("offline")
        self.notion.projects = unavailable
        with self.assertRaises(NotionError):
            await self.worker().scan()
        self.assertEqual(self.calls, 0)

    async def test_preclaim_global_outage_records_locally_shows_claim_wait_and_keeps_exec_timing_separate(self):
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'",
                              ("2026-12-10T03:00:00+00:00",))
        self.config.execution_data_source_id = "records"
        self.notion.update("page-1", status="草稿", summary="原摘要")
        self.add_card("page-2", "demo")
        self.notion.update("page-2", status="完成", summary="另一张卡已完成")
        self.incoming("@codex 请整理 DS 文档大纲", "c-1114", created="2026-12-10T03:14:00Z")

        original_query = self.notion.query
        offline = True

        def flaky_query(machine, project_ids=None, status="待办"):
            if offline:
                raise NotionError("Notion POST data_sources/tasks/query: 网络错误或响应不确定")
            return original_query(machine, project_ids=project_ids, status=status)

        self.notion.query = flaky_query
        worker = self.worker()

        async def timed_runner(config, run, store):
            clock.now.return_value = datetime.fromisoformat("2026-12-10T03:42:00+00:00")
            await self.fake_runner(config, run, store)

        worker.runner = timed_runner

        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            for ts in ("2026-12-10T03:15:00+00:00", "2026-12-10T03:25:00+00:00", "2026-12-10T03:35:00+00:00"):
                clock.now.return_value = datetime.fromisoformat(ts)
                with self.assertRaises(NotionError):
                    await worker.scan()

            retries = self.store.network_retries("global")
            self.assertEqual(len(retries), 1)
            self.assertEqual(retries[0]["stage"], "全局扫描")
            self.assertEqual(retries[0]["attempts"], 3)
            self.assertEqual(retries[0]["first_failed_at"], "2026-12-10T03:15:00+00:00")
            self.assertEqual(retries[0]["last_failed_at"], "2026-12-10T03:35:00+00:00")
            self.assertTrue(retries[0]["data"]["active"])
            self.assertEqual(value(self.notion.p, "运行摘要"), "原摘要")
            self.assertEqual(value(self.notion.card("page-2"), "运行摘要"), "另一张卡已完成")

            with redirect_stdout(io.StringIO()) as output:
                cli.run(cli.parser().parse_args(["--config", str(self.path), "status"]))
            status_rows = [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]
            global_row = next(r for r in status_rows if r.get("network_retry") == "global")
            self.assertEqual(global_row["attempts"], 3)
            self.assertEqual(global_row["stage"], "全局扫描")
            self.assertIn("网络错误", global_row["last_error"])

            offline = False
            clock.now.return_value = datetime.fromisoformat("2026-12-10T03:40:00+00:00")
            await worker.scan()

        self.assertEqual(self.calls, 1)
        run, = self.store.history("page-1")
        self.assertEqual(run["started_at"], "2026-12-10T03:40:00+00:00")
        self.assertEqual(run["ended_at"], "2026-12-10T03:42:00+00:00")
        self.assertEqual(run["trigger_created_at"], "2026-12-10T03:14:00Z")
        self.assertEqual(run["claim_wait_seconds"], 1560.0)
        self.assertNotIn("claim_retry_attempts", run)
        # Global scan outage recovers locally and never marks cards with card-level retries.
        recovered = self.store.get_network_retry("global", "scan")
        self.assertFalse(recovered["data"]["active"])
        self.assertEqual(recovered["data"]["recovered_at"], "2026-12-10T03:42:00+00:00")
        self.assertEqual(value(self.notion.card("page-2"), "运行摘要"), "另一张卡已完成")
        # Claim summary and final summary both report the 26-minute wait, without card retry counts.
        claim_write = next(w for w in self.notion.writes if w[0] == "执行中" and w[1] == run["id"])
        self.assertEqual(claim_write[2], "Codex 正在处理这个任务 · 接单等待 26 分钟")
        self.assertEqual(value(self.notion.p, "运行摘要"), "已完成，等你验收 · 接单等待 26 分钟")
        # Execution timing starts from claim (03:40 -> 03:42 = 120s), separate from claim wait.
        self.assertEqual(self.store.timing_stats("page-1")["latest_seconds"], 120.0)
        self.assertEqual(self.notion.timing_writes[-1]["latest_seconds"], 120.0)
        self.assertEqual(self.notion.execution_records[run["id"]]["start"], "2026-12-10T03:40:00+00:00")
        self.assertEqual(self.notion.execution_records[run["id"]]["end"], "2026-12-10T03:42:00+00:00")

    async def test_card_specific_preclaim_retry_updates_summary_and_carries_into_claim(self):
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'",
                              ("2026-12-10T03:00:00+00:00",))
        self.notion.update("page-1", status="草稿")
        self.incoming("@codex 请排查问题", "c-preclaim", created="2026-12-10T03:14:00Z")

        original_body = self.notion.body
        body_failures = [True]

        def flaky_body(page_id):
            if body_failures[0] and page_id == "page-1":
                raise NotionError("Notion GET blocks/page-1/children: HTTP 502")
            return original_body(page_id)

        self.notion.body = flaky_body
        started, release = asyncio.Event(), asyncio.Event()

        async def paused_runner(config, run, store):
            run["phase"] = "running"
            started.set()
            await release.wait()
            await self.fake_runner(config, run, store)

        worker = self.worker()
        worker.runner = paused_runner

        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat("2026-12-10T03:16:00+00:00")
            await worker.scan()
            self.assertEqual(value(self.notion.p, "状态"), "草稿")
            self.assertEqual(value(self.notion.p, "运行摘要"), "等待接单 · 已重试 1 次 · 等待 2 分钟")

            # Calling sync again with unchanged text must not write redundantly.
            writes_before = len(self.notion.writes)
            worker.sync_claim_retry_summary("page-1", self.store.get_network_retry("card", "page-1"),
                                            "2026-12-10T03:16:10+00:00")
            self.assertEqual(len(self.notion.writes), writes_before)

            clock.now.return_value = datetime.fromisoformat("2026-12-10T03:18:00+00:00")
            await worker.scan()
            self.assertEqual(value(self.notion.p, "运行摘要"), "等待接单 · 已重试 2 次 · 等待 4 分钟")
            card_retry = self.store.get_network_retry("card", "page-1")
            self.assertEqual(card_retry["attempts"], 2)

            body_failures[0] = False
            clock.now.return_value = datetime.fromisoformat("2026-12-10T03:20:00+00:00")
            await worker.scan(background=True)
            await started.wait()
            run, job = next(iter(worker.jobs.values()))
            try:
                self.assertEqual(run["claim_retry_attempts"], 2)
                self.assertEqual(run["claim_wait_seconds"], 360.0)
                self.assertIsNone(self.store.get_network_retry("card", "page-1"))
                self.assertEqual(value(self.notion.p, "运行摘要"),
                                 "Codex 正在处理这个任务 · 接单等待 6 分钟（接单重试 2 次）")

                from notion_agent.progress import write_progress
                write_progress(
                    40,
                    5,
                    "正在定位原因",
                    env={"NOTION_AGENT_RUN_DIR": run["run_dir"], "NOTION_AGENT_RUN_ID": run["id"], "NOTION_AGENT_ATTEMPT": "0"},
                    reported_at=clock.now.return_value,
                )
                worker.flush_progress()
                self.assertEqual(
                    value(self.notion.p, "运行摘要"),
                    "████░░░░░░ 40% · 正在定位原因 · 约剩 5 分钟 · 接单等待 6 分钟（接单重试 2 次）",
                )
            finally:
                clock.now.return_value = datetime.fromisoformat("2026-12-10T03:21:00+00:00")
                release.set()
                await job

        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(value(self.notion.p, "运行摘要"), "已完成，等你验收 · 接单等待 6 分钟（接单重试 2 次）")

    async def test_comment_reads_overlap_but_claims_follow_queue_order(self):
        self.add_card("page-2", "demo")
        first = self.incoming("@codex 第一张卡", "first-comment")
        second = {**first, "id": "second-comment", "rich_text": rich("@codex 第二张卡")}
        release_first = threading.Event()
        second_read = threading.Event()

        def list_comments(page_id):
            if page_id == "page-1":
                if not release_first.wait(5):
                    raise NotionError("test fixture timed out")
                return [first]
            second_read.set()
            return [second]

        self.notion.list_comments = list_comments
        rows = self.notion.query(self.config.machine_id, status=None)
        scan = asyncio.create_task(self.worker().scan_comments(rows, background=False))
        try:
            self.assertTrue(await asyncio.to_thread(second_read.wait, 2))
            self.assertFalse(scan.done())
        finally:
            release_first.set()
            claimed = await scan

        self.assertTrue(claimed)
        self.assertTrue(self.store.triggered("page-1", "first-comment", "Codex"))
        self.assertFalse(self.store.triggered("page-2", "second-comment", "Codex"))

    async def test_comment_dispatch_includes_unmentioned_additions_before_claim(self):
        await self.worker().scan()
        self.incoming("@codex 请处理", "request")
        self.incoming("扫描时的补充", "note")
        original_list = self.notion.list_comments
        calls = 0

        def list_with_late_note(page_id):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.incoming("接单前的补充", "late-note")
            return original_list(page_id)

        self.notion.list_comments = list_with_late_note
        await self.worker().scan()
        run = self.store.latest("page-1")
        prompt = (Path(run["run_dir"]) / "prompt.txt").read_text()
        self.assertIn("扫描时的补充", prompt)
        self.assertIn("接单前的补充", prompt)

    async def test_todo_waits_for_comment_reads_then_processes_racing_mention_once(self):
        original_list = self.notion.list_comments
        calls = 0

        def failed_scan(page_id):
            nonlocal calls
            calls += 1
            raise NotionError("comment scan unavailable")

        self.notion.list_comments = failed_scan
        await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertEqual(calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "待办")

        calls = 0
        def failed_claim_read(page_id):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.incoming("@codex 竞态中的请求", "racing-request")
                raise NotionError("claim comment read unavailable")
            return original_list(page_id)

        self.notion.list_comments = failed_claim_read
        await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertFalse(self.store.triggered("page-1", "racing-request", "Codex"))
        self.assertEqual(value(self.notion.p, "状态"), "待办")

        self.notion.list_comments = original_list
        await self.worker().scan()
        await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertTrue(self.store.triggered("page-1", "racing-request", "Codex"))

    async def test_list_comments_failure_stays_local_until_comment_confirmed_and_clears_when_idle(self):
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'",
                              ("2026-12-10T03:00:00+00:00",))
        self.notion.update("page-1", status="草稿", summary="原草稿摘要")
        self.add_card("page-2", "demo")
        self.notion.update("page-2", status="待我验收", summary="已完成，等你验收。")
        self.incoming("@codex 开始分析", "c-wait", created="2026-12-10T03:14:00Z")

        original_list = self.notion.list_comments
        comments_down = [True]

        def flaky_list(page_id):
            if comments_down[0]:
                raise NotionError(f"Notion GET comments?block_id={page_id}: HTTP 502")
            return original_list(page_id)

        self.notion.list_comments = flaky_list
        worker = self.worker()

        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat("2026-12-10T03:16:00+00:00")
            await worker.scan()
            # Neither card has confirmed a pending comment yet, so neither summary is touched.
            self.assertEqual(value(self.notion.p, "运行摘要"), "原草稿摘要")
            self.assertEqual(value(self.notion.card("page-2"), "运行摘要"), "已完成，等你验收。")
            self.assertEqual(self.store.get_network_retry("card", "page-1")["attempts"], 1)
            self.assertEqual(self.store.get_network_retry("card", "page-2")["attempts"], 1)

            comments_down[0] = False
            clock.now.return_value = datetime.fromisoformat("2026-12-10T03:18:00+00:00")
            await worker.scan()
            # Scan again so page-2 is also scanned and its stale list_comments retry clears.
            await worker.scan()

        run, = self.store.history("page-1")
        self.assertEqual(run["claim_retry_attempts"], 1)
        self.assertEqual(run["claim_wait_seconds"], 240.0)
        self.assertEqual(value(self.notion.p, "运行摘要"), "已完成，等你验收 · 接单等待 4 分钟（接单重试 1 次）")
        self.assertIsNone(self.store.get_network_retry("card", "page-2"))
        self.assertEqual(value(self.notion.card("page-2"), "运行摘要"), "已完成，等你验收。")

    async def test_delivery_retry_distinguishes_retry_from_execution_dedupes_writes_and_recovers_without_duplicates(self):
        self.notion = RemoteCommentNotion(page())
        original_append = self.notion.append_timeline_entry
        body_failures_remaining = [3]

        def flaky_append(section_id, author, meta, text, operation, persist):
            if author != "用户" and body_failures_remaining[0] > 0:
                body_failures_remaining[0] -= 1
                if body_failures_remaining[0] == 2:
                    # First attempt writes remotely and loses response; later attempts fail transiently before confirming.
                    self.notion.fail_delivery_once = True
                    return original_append(section_id, author, meta, text, operation, persist)
                raise NotionError("Notion PATCH blocks/children: HTTP 502")
            return original_append(section_id, author, meta, text, operation, persist)

        self.notion.append_timeline_entry = flaky_append

        started, release = asyncio.Event(), asyncio.Event()

        async def runner(config, run, store):
            run["phase"] = "running"
            started.set()
            await release.wait()
            await self.fake_runner(config, run, store)

        worker = self.worker()
        worker.runner = runner

        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat("2026-12-10T04:00:00+00:00")
            await worker.scan(background=True)
            await started.wait()
            run, job = next(iter(worker.jobs.values()))
            if worker.claim_notice_task is not None:
                await worker.claim_notice_task

            from notion_agent.progress import write_progress
            write_progress(
                40,
                5,
                "正在实现功能",
                env={"NOTION_AGENT_RUN_DIR": run["run_dir"], "NOTION_AGENT_RUN_ID": run["id"], "NOTION_AGENT_ATTEMPT": "0"},
                reported_at=clock.now.return_value,
            )
            worker.flush_progress()
            self.assertEqual(value(self.notion.p, "运行摘要"), "████░░░░░░ 40% · 正在实现功能 · 约剩 5 分钟")

            # Finish execution at 04:01 -> attempt 1 of body delivery fails (response lost).
            clock.now.return_value = datetime.fromisoformat("2026-12-10T04:01:00+00:00")
            release.set()
            await job
            self.assertEqual(self.calls, 1)
            self.assertEqual(value(self.notion.p, "状态"), "执行中")
            self.assertEqual(value(self.notion.p, "运行摘要"), "结果待回写 · 已重试 1 次 · 等待不足 1 分钟")

            # Attempt 2 fails at 04:03 -> retry summary updates.
            clock.now.return_value = datetime.fromisoformat("2026-12-10T04:03:00+00:00")
            await worker.scan()
            self.assertEqual(value(self.notion.p, "运行摘要"), "结果待回写 · 已重试 2 次 · 等待 2 分钟")

            # Attempt 3 fails at 04:05 -> retry summary matches prompt example format.
            clock.now.return_value = datetime.fromisoformat("2026-12-10T04:05:00+00:00")
            await worker.scan()
            self.assertEqual(value(self.notion.p, "运行摘要"), "结果待回写 · 已重试 3 次 · 等待 4 分钟")

            # Redundant sync with identical text does not write again.
            writes_before = len(self.notion.writes)
            worker.sync_delivery_retry_summary(self.store.get(run["id"]), "2026-12-10T04:05:10+00:00")
            self.assertEqual(len(self.notion.writes), writes_before)

            # Status CLI reports delivery retry details locally.
            with redirect_stdout(io.StringIO()) as output:
                cli.run(cli.parser().parse_args(["--config", str(self.path), "status"]))
            status_rows = [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]
            run_row = next(r for r in status_rows if r.get("id") == run["id"])
            self.assertEqual(run_row["delivery_attempts"], 3)
            self.assertEqual(run_row["delivery_retry_stage"], "结果待回写")
            self.assertEqual(run_row["delivery_first_failed_at"], "2026-12-10T04:01:00+00:00")

            # Attempt 4 at 04:06 recovers -> reconciles without duplicate blocks or comments.
            clock.now.return_value = datetime.fromisoformat("2026-12-10T04:06:00+00:00")
            await worker.scan()

        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(value(self.notion.p, "运行摘要"), "已完成，等你验收 · 结果回写重试 3 次（等待 5 分钟）")
        # Exactly one timeline entry and two comments (claim notice + reconciled reply notice).
        section_id = self.notion.page_blocks["page-1"][0]["id"]
        self.assertEqual(len(self.notion.page_blocks[section_id]), 1)
        self.assertEqual(len(self.notion.posts), 2)
        self.assertEqual(self.store.timing_stats("page-1")["latest_seconds"], 60.0)
        done = self.store.get(run["id"])
        self.assertEqual(done["phase"], "complete")
        self.assertEqual(done["delivery_wait_seconds"], 300.0)
        self.assertNotIn("delivery_error", done)

    async def test_delivery_retry_when_notion_completely_down_backfills_fact_on_recovery(self):
        self.notion = RemoteCommentNotion(page())
        original_page = self.notion.page
        original_update = self.notion.update
        down = [False]

        def flaky_page(page_id):
            if down[0]:
                raise NotionError(f"Notion GET pages/{page_id}: 网络错误或响应不确定")
            return original_page(page_id)

        def flaky_update(page_id, status=None, run_id=None, summary=None):
            if down[0]:
                raise NotionError(f"Notion PATCH pages/{page_id}: 网络错误或响应不确定")
            return original_update(page_id, status=status, run_id=run_id, summary=summary)

        self.notion.page = flaky_page
        self.notion.update = flaky_update

        async def runner(config, run, store):
            await self.fake_runner(config, run, store)
            down[0] = True

        worker = self.worker()
        worker.runner = runner

        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat("2026-12-10T05:00:00+00:00")
            await worker.scan()
            if worker.claim_notice_task is not None:
                await worker.claim_notice_task
            run = self.assert_delivery_pending()
            self.assertEqual(run["delivery_attempts"], 1)
            self.assertEqual(value(self.notion.p, "运行摘要"), "Codex 正在处理这个任务。")

            clock.now.return_value = datetime.fromisoformat("2026-12-10T05:02:00+00:00")
            worker.recover()
            run = self.store.get(run["id"])
            self.assertEqual(run["delivery_attempts"], 2)
            self.assertEqual(value(self.notion.p, "运行摘要"), "Codex 正在处理这个任务。")

            down[0] = False
            clock.now.return_value = datetime.fromisoformat("2026-12-10T05:03:00+00:00")
            await worker.scan()

        self.assertEqual(self.calls, 1)
        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(value(self.notion.p, "运行摘要"), "已完成，等你验收 · 结果回写重试 2 次（等待 3 分钟）")
        section_id = self.notion.page_blocks["page-1"][0]["id"]
        self.assertEqual(len(self.notion.page_blocks[section_id]), 1)

    async def test_old_run_retry_state_cannot_overwrite_newer_run_summary(self):
        self.notion.fail_delivery_once = True
        worker = self.worker()
        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat("2026-12-10T06:00:00+00:00")
            await worker.scan()
            old_run = self.assert_delivery_pending()
            stale_copy = copy.deepcopy(old_run)
            self.assertIn("结果待回写", value(self.notion.p, "运行摘要"))

            # Scenario A: remote card already moved to another run -> old run enters hold without overwriting summary.
            self.notion.update("page-1", status="执行中", run_id="remote-newer-run",
                               summary="Claude Code 正在处理这个任务。")
            writes_before = len(self.notion.writes)
            clock.now.return_value = datetime.fromisoformat("2026-12-10T06:05:00+00:00")
            stale_copy["delivery_attempts"] = 3
            worker.sync_delivery_retry_summary(stale_copy, "2026-12-10T06:05:00+00:00")
            self.assertEqual(len(self.notion.writes), writes_before)
            self.assertEqual(value(self.notion.p, "运行摘要"), "Claude Code 正在处理这个任务。")
            worker.try_deliver(self.store.get(old_run["id"]))
            self.assertEqual(self.store.get(old_run["id"])["phase"], "hold")
            self.assertEqual(value(self.notion.p, "运行摘要"), "Claude Code 正在处理这个任务。")

            # Scenario B: resolve old run, start a fresh local run -> stale old run cannot overwrite new run's summary.
            resolved = self.store.get(old_run["id"])
            resolved.update(phase="complete", resolution="人工确认结束")
            self.store.put(resolved)
            self.notion.update("page-1", status="待办", run_id=old_run["id"], summary="")

            started, release = asyncio.Event(), asyncio.Event()

            async def paused_runner(config, run, store):
                run["phase"] = "running"
                started.set()
                await release.wait()
                await self.fake_runner(config, run, store)

            worker.runner = paused_runner
            clock.now.return_value = datetime.fromisoformat("2026-12-10T06:10:00+00:00")
            await worker.scan(background=True)
            await started.wait()
            new_run, job = next(iter(worker.jobs.values()))
            try:
                self.assertEqual(value(self.notion.p, "运行摘要"), "Codex 正在处理这个任务。")
                writes_before = len(self.notion.writes)
                stale_copy["delivery_attempts"] = 5
                worker.sync_delivery_retry_summary(stale_copy, "2026-12-10T06:12:00+00:00")
                self.assertEqual(len(self.notion.writes), writes_before)
                self.assertEqual(value(self.notion.p, "运行摘要"), "Codex 正在处理这个任务。")
            finally:
                release.set()
                await job

        self.assertEqual(value(self.notion.p, "状态"), "待我验收")
        self.assertEqual(value(self.notion.p, "运行摘要"), "已完成，等你验收。")

    async def test_progress_write_failure_records_locally_and_clears_on_recovery(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def runner(config, run, store):
            run["phase"] = "running"
            started.set()
            await release.wait()
            await self.fake_runner(config, run, store)

        worker = self.worker()
        worker.runner = runner
        await worker.scan(background=True)
        await started.wait()
        run, job = next(iter(worker.jobs.values()))
        original_update = self.notion.update
        fail_update = [True]

        def flaky_update(page_id, status=None, run_id=None, summary=None):
            if fail_update[0]:
                raise NotionError("Notion PATCH pages/page-1: HTTP 502")
            return original_update(page_id, status=status, run_id=run_id, summary=summary)

        try:
            from notion_agent.progress import write_progress
            write_progress(
                50,
                4,
                "正在回归验证",
                env={"NOTION_AGENT_RUN_DIR": run["run_dir"], "NOTION_AGENT_RUN_ID": run["id"], "NOTION_AGENT_ATTEMPT": "0"},
            )
            self.notion.update = flaky_update
            worker.flush_progress()
            saved = self.store.get(run["id"])
            self.assertEqual(saved["progress_retry"]["stage"], "进度回写")
            self.assertEqual(saved["progress_retry"]["attempts"], 1)

            fail_update[0] = False
            worker.flush_progress()
            self.assertEqual(value(self.notion.p, "运行摘要"), "█████░░░░░ 50% · 正在回归验证 · 约剩 4 分钟")
            self.assertNotIn("progress_retry", self.store.get(run["id"]))
        finally:
            self.notion.update = original_update
            release.set()
            await job

    async def test_completed_and_abandoned_cards_skip_comment_scan_and_auto_actions(self):
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'",
                              ("2026-12-01T00:00:00+00:00",))
        now_dt = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        old_time = (now_dt - timedelta(days=3)).isoformat()
        recent_time = (now_dt - timedelta(hours=1)).isoformat()

        self.notion.p["last_edited_time"] = old_time
        self.notion.update("page-1", status="完成")  # old completed

        self.add_card("page-recent", "demo")
        self.notion.card("page-recent")["last_edited_time"] = recent_time
        self.notion.update("page-recent", status="完成")  # recently completed

        self.add_card("page-abandoned", "demo")
        self.notion.card("page-abandoned")["last_edited_time"] = recent_time
        self.notion.update("page-abandoned", status="放弃")  # abandoned

        self.add_card("page-active", "demo")
        self.notion.card("page-active")["last_edited_time"] = old_time
        self.notion.update("page-active", status="待我验收")  # open card

        self.add_card("page-retry", "demo")
        self.notion.card("page-retry")["last_edited_time"] = old_time
        self.notion.update("page-retry", status="完成")
        self.store.record_network_retry("card", "page-retry", "等待接单", "timeout", old_time,
                                        data={"active": True, "source": "comment_list", "known_pending": False})

        self.add_card("page-action", "demo")
        self.notion.card("page-action")["last_edited_time"] = old_time
        self.notion.update("page-action", status="放弃")
        self.store.put({
            "id": "run-action", "page_id": "page-action", "phase": "complete", "agent": "Codex",
            "ended_at": old_time,
            "actions": [{"kind": "派单", "agent": "Claude Code", "task": "审查"}],
        })

        closed_comment = self.incoming("@codex 关闭卡片不应触发", "closed-comment", created="2026-12-10T11:55:00Z")
        scanned_ids = []

        def list_comments(page_id):
            scanned_ids.append(page_id)
            return [closed_comment] if page_id in ("page-1", "page-recent", "page-abandoned") else []

        self.notion.list_comments = list_comments
        worker = self.worker()

        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = now_dt
            await worker.scan(background=True)
            self.assertEqual(scanned_ids, ["page-active"])
            scanned_ids.clear()
            await worker.scan(background=False)
            self.assertEqual(scanned_ids, ["page-active"])

        self.assertEqual(self.calls, 0)
        self.assertFalse(self.store.triggered("page-1", "closed-comment", "Codex"))
        self.assertIsNone(self.store.get_network_retry("card", "page-retry"))
        self.assertEqual(value(self.notion.card("page-1"), "状态"), "完成")
        self.assertEqual(value(self.notion.card("page-recent"), "状态"), "完成")
        self.assertEqual(value(self.notion.card("page-abandoned"), "状态"), "放弃")
        self.assertEqual(value(self.notion.card("page-action"), "状态"), "放弃")
        self.assertEqual(self.notion.comments, {})

    async def test_closed_card_recheck_before_claim_blocks_just_closed_comment_and_todo(self):
        # 1. Comment scanned while open, card closed to 完成 before accept() re-reads page.
        for status in ("完成", "放弃"):
            self.notion.update("page-1", status="待我验收")
            self.notion.incoming_comments = []
            self.incoming(f"@codex 刚关闭 {status}", f"race-close-{status}")
            original_list = self.notion.list_comments

            def close_after_list(page_id, target_status=status):
                items = original_list(page_id)
                self.notion.update(page_id, status=target_status)
                return items

            self.notion.list_comments = close_after_list
            await self.worker().scan()
            self.assertEqual(self.calls, 0)
            self.assertEqual(value(self.notion.p, "状态"), status)
            self.assertFalse(self.store.all())
            self.assertEqual(self.notion.comments, {})
            self.assertTrue(self.store.is_card_closed("page-1"))
            self.notion.list_comments = original_list

        # 2. Card closed during body read without last_edited_time change (same minute in Notion).
        self.store.db.execute("DELETE FROM card_comment_state")
        self.notion.update("page-1", status="待我验收")
        self.notion.incoming_comments = []
        self.incoming("@codex 读正文期间关闭", "race-body-close")
        original_body = self.notion.body

        def close_during_body(page_id):
            self.notion.update(page_id, status="完成")
            return original_body(page_id)

        self.notion.body = close_during_body
        await self.worker().scan()
        self.notion.body = original_body
        self.assertEqual(self.calls, 0)
        self.assertEqual(value(self.notion.p, "状态"), "完成")
        self.assertFalse(self.store.all())
        self.assertEqual(self.notion.comments, {})
        self.assertTrue(self.store.is_card_closed("page-1"))

        # 3. Card with validation problem closed before comment_problem() posts notice.
        self.store.db.execute("DELETE FROM card_comment_state")
        self.notion.update("page-1", status="待我验收")
        self.config.agents["Claude Code"]["enabled"] = False
        self.notion.incoming_comments = []
        self.incoming("@claude 未启用且刚关闭", "race-problem-close")
        original_list = self.notion.list_comments

        def close_before_problem(page_id):
            items = original_list(page_id)
            self.notion.update(page_id, status="放弃")
            return items

        self.notion.list_comments = close_before_problem
        await self.worker().scan()
        self.notion.list_comments = original_list
        self.assertEqual(self.calls, 0)
        self.assertEqual(value(self.notion.p, "状态"), "放弃")
        self.assertEqual(self.notion.comments, {})

        # 4. To-do card closed during body read without last_edited_time change is neither claimed nor drafted.
        self.store.db.execute("DELETE FROM card_comment_state")
        self.notion.incoming_comments = []
        self.notion.update("page-1", status="待办")
        self.notion.body = close_during_body
        await self.worker().scan()
        self.notion.body = original_body
        self.assertEqual(self.calls, 0)
        self.assertEqual(value(self.notion.p, "状态"), "完成")
        self.assertFalse(self.store.all())

    async def test_reopened_card_ignores_old_closed_mentions_and_allows_new_instructions(self):
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'",
                              ("2026-12-01T00:00:00+00:00",))
        for idx, closed_status in enumerate(("完成", "放弃")):
            base_hour = 10 + idx * 2
            self.notion.update("page-1", status=closed_status)
            self.notion.p["last_edited_time"] = f"2026-12-10T{base_hour:02d}:00:00Z"
            self.incoming(f"@codex 关闭期间旧指令 {idx}", f"old-closed-{idx}",
                          created=f"2026-12-10T{base_hour:02d}:05:00Z")

            with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2026, 12, 10, base_hour, 10, 5, tzinfo=timezone.utc)
                await self.worker().scan()
            self.assertEqual(self.calls, idx)
            self.assertEqual(value(self.notion.p, "状态"), closed_status)

            # Persist across restart before reopening.
            self.restart()
            self.notion.update("page-1", status="待我验收")
            self.notion.p["last_edited_time"] = f"2026-12-10T{base_hour:02d}:15:00Z"
            with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2026, 12, 10, base_hour, 15, 20, tzinfo=timezone.utc)
                await self.worker().scan()
            self.assertEqual(self.calls, idx)
            self.assertFalse(self.store.triggered("page-1", f"old-closed-{idx}", "Codex"))

            # A new instruction after reopen runs normally.
            self.incoming(f"@codex 重开后新指令 {idx}", f"new-open-{idx}",
                          created=f"2026-12-10T{base_hour:02d}:16:00Z")
            with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2026, 12, 10, base_hour, 16, 20, tzinfo=timezone.utc)
                await self.worker().scan()
            self.assertEqual(self.calls, idx + 1)
            self.assertTrue(self.store.triggered("page-1", f"new-open-{idx}", "Codex"))
            self.assertFalse(self.store.triggered("page-1", f"old-closed-{idx}", "Codex"))

    async def test_reopened_card_allows_immediate_same_minute_new_comment_and_blocks_offline_closed_comment(self):
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'",
                              ("2026-12-01T00:00:00+00:00",))
        # Scenario A: Reopen + immediate comment within the same Notion minute as last closed poll.
        self.notion.update("page-1", status="完成")
        self.notion.p["last_edited_time"] = "2026-12-10T10:00:00Z"
        self.incoming("@codex 关闭期间旧指令", "old-prev-min", created="2026-12-10T10:05:00Z")
        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 10, 10, 15, 5, tzinfo=timezone.utc)
            await self.worker().scan()

        self.notion.update("page-1", status="待我验收")
        self.notion.p["last_edited_time"] = "2026-12-10T10:15:00Z"
        self.incoming("@codex 重开后立刻补充", "immediate-same-min", created="2026-12-10T10:15:00Z")
        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 10, 10, 15, 35, tzinfo=timezone.utc)
            await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertFalse(self.store.triggered("page-1", "old-prev-min", "Codex"))
        self.assertTrue(self.store.triggered("page-1", "immediate-same-min", "Codex"))

        # Scenario B: Worker offline/asleep while closed, old comment posted while closed, then reopened.
        self.notion.update("page-1", status="放弃")
        self.notion.p["last_edited_time"] = "2026-12-10T11:00:00Z"
        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 10, 11, 0, 5, tzinfo=timezone.utc)
            await self.worker().scan()

        self.incoming("@codex 离线关闭期间旧评论", "offline-closed", created="2026-12-10T11:30:00Z")
        self.notion.update("page-1", status="待我验收")
        self.notion.p["last_edited_time"] = "2026-12-10T12:00:00Z"
        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 10, 12, 5, 0, tzinfo=timezone.utc)
            await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertFalse(self.store.triggered("page-1", "offline-closed", "Codex"))

        # Subsequent edit on reopened card must not advance cutoff past comments already allowed.
        self.incoming("@codex 恢复后新评论", "after-wake", created="2026-12-10T12:06:00Z")
        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 10, 12, 6, 30, tzinfo=timezone.utc)
            await self.worker().scan()
        self.assertEqual(self.calls, 2)
        self.assertTrue(self.store.triggered("page-1", "after-wake", "Codex"))

    async def test_reopened_card_suppresses_pre_close_followup_steer_and_auto_handoff(self):
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'",
                              ("2026-12-01T00:00:00+00:00",))
        self.enable_claude()
        self.store.put({
            "id": "run-1", "page_id": "page-1", "phase": "complete", "agent": "Codex",
            "session_id": "codex-sess-1",
            "started_at": "2026-12-10T09:50:00+00:00", "ended_at": "2026-12-10T09:55:00+00:00",
            "snapshot": {"project": "demo", "delegation_allowed": True, "title": "测试任务",
                         "body": "正文", "machine": "test-machine", "agent": "Codex", "kind": "调研"},
            "project_settings": {"path": self.config.projects["demo"]["path"]},
            "workspace": self.config.projects["demo"]["path"],
            "answer": "已完成。\n@claude 请审查",
            "actions": [{"kind": "派单", "agent": "Claude Code", "task": "请审查"}],
        })
        steer_comment = {
            "id": "steer-old", "discussion_id": "human-thread",
            "created_time": "2026-12-10T09:52:00Z",
            "created_by": {"id": "human", "type": "person"},
            "rich_text": rich("@codex 关闭前未执行补充"),
        }
        self.store.put_steer({
            "page_id": "page-1", "agent": "Codex", "run_id": "run-1",
            "comment": steer_comment, "status": "followup",
            "notice": {"comment_id": "steer-notice-1"},
        })

        self.notion.update("page-1", status="完成", run_id="run-1")
        self.notion.p["last_edited_time"] = "2026-12-10T10:00:00Z"
        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 10, 10, 5, 0, tzinfo=timezone.utc)
            await self.worker().scan()
        self.assertEqual(self.calls, 0)

        self.notion.update("page-1", status="待我验收")
        self.notion.p["last_edited_time"] = "2026-12-10T10:15:00Z"
        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 10, 10, 15, 20, tzinfo=timezone.utc)
            await self.worker().scan()
        self.assertEqual(self.calls, 0)
        self.assertFalse(self.store.triggered("page-1", "steer-old", "Codex"))
        self.assertFalse(self.store.triggered("page-1", "auto:run-1:派单", "Claude Code"))

        # Fresh @ after reopen still resumes Codex normally.
        self.incoming("@codex 重开后的新任务", "fresh-after-reopen", created="2026-12-10T10:16:00Z")
        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 10, 10, 16, 20, tzinfo=timezone.utc)
            await self.worker().scan()
        self.assertEqual(self.calls, 1)
        self.assertTrue(self.store.triggered("page-1", "fresh-after-reopen", "Codex"))

    async def test_parent_child_independent_scheduling_with_closed_parent_or_child(self):
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'",
                              ("2026-12-01T00:00:00+00:00",))
        child, parent, root, _ = self.subitem_tree()
        # Closed parent (放弃) with @codex comment must not trigger, while open child inherits & runs on @claude.
        parent["properties"]["状态"]["status"]["name"] = "放弃"
        child["properties"]["状态"]["status"]["name"] = "待我验收"
        parent_comment = self.incoming("@codex 父卡已放弃不应触发", "parent-closed-comment",
                                       created="2026-12-10T11:50:00Z")
        child_comment = self.incoming("@claude 子卡独立续聊", "child-open-comment",
                                      created="2026-12-10T11:50:00Z")
        self.notion.incoming_comments = []
        scanned_ids = []

        def list_comments(page_id):
            scanned_ids.append(page_id)
            if page_id == parent["id"]:
                return [parent_comment]
            if page_id == child["id"]:
                return [child_comment]
            return []

        self.notion.list_comments = list_comments
        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 10, 11, 55, 0, tzinfo=timezone.utc)
            await self.worker().scan()
        self.assertTrue(all(page_id == child["id"] for page_id in scanned_ids))
        self.assertGreaterEqual(len(scanned_ids), 1)
        self.assertEqual(self.calls, 1)
        self.assertEqual(value(parent, "状态"), "放弃")
        self.assertEqual(value(root, "状态"), "完成")
        self.assertFalse(self.store.history(parent["id"]))
        self.assertEqual(len(self.store.history(child["id"])), 1)
        self.assertEqual(self.store.history(child["id"])[0]["agent"], "Claude Code")

        # Conversely, open parent runs while closed child (放弃) is skipped, and parent's old closed comment stays ignored.
        parent["properties"]["状态"]["status"]["name"] = "待我验收"
        parent["last_edited_time"] = "2026-12-10T12:00:00Z"
        child["properties"]["状态"]["status"]["name"] = "放弃"
        parent_open_comment = self.incoming("@claude 父卡重开后新指令", "parent-open-comment",
                                            created="2026-12-10T12:01:00Z")
        child_closed_comment = self.incoming("@codex 子卡放弃不应触发", "child-closed-comment",
                                             created="2026-12-10T12:01:00Z")
        self.notion.incoming_comments = []
        scanned_ids.clear()

        def list_comments_2(page_id):
            scanned_ids.append(page_id)
            if page_id == parent["id"]:
                return [parent_comment, parent_open_comment]
            if page_id == child["id"]:
                return [child_closed_comment]
            return []

        self.notion.list_comments = list_comments_2
        with patch("notion_agent.worker.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 10, 12, 1, 10, tzinfo=timezone.utc)
            await self.worker().scan()
        self.assertTrue(all(page_id == parent["id"] for page_id in scanned_ids))
        self.assertGreaterEqual(len(scanned_ids), 1)
        self.assertEqual(self.calls, 2)
        self.assertEqual(value(child, "状态"), "放弃")
        self.assertEqual(len(self.store.history(parent["id"])), 1)
        self.assertEqual(self.store.history(parent["id"])[0]["agent"], "Claude Code")
        self.assertFalse(self.store.triggered(parent["id"], "parent-closed-comment", "Codex"))
        self.assertEqual(len(self.store.history(child["id"])), 1)

    async def test_serve_resets_backoff_on_recovery(self):
        self.config.poll_seconds = 30
        worker = self.worker()
        calls = []
        sleeps = []

        async def fake_scan(*, background=False):
            calls.append(background)
            if len(calls) == 2:
                raise NotionError("transient blip")
            if len(calls) == 3:
                raise NotionError("second blip")

        async def fake_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) >= 4:
                raise asyncio.CancelledError

        async def idle_progress():
            await asyncio.Future()

        with (patch("notion_agent.worker.load", return_value=self.config),
              patch.object(worker, "scan", side_effect=fake_scan),
              patch.object(worker, "publish_progress", side_effect=idle_progress),
              patch("notion_agent.worker.asyncio.sleep", side_effect=fake_sleep)):
            with self.assertRaises(asyncio.CancelledError):
                await worker.serve()

        self.assertEqual(calls, [True, True, True, True])
        # Tick 1 ok (30s) -> fail 1 (15s) -> fail 2 (30s) -> recovered (30s)
        self.assertEqual(sleeps, [30, 15, 30, 30])

    async def test_scan_avoids_duplicate_body_and_parent_reads_and_continues_once_after_reject(self):
        self.add_card("page-2", "demo")
        body_calls = []
        original_body = self.notion.body

        def counting_body(page_id):
            body_calls.append(page_id)
            if page_id == "page-1":
                return ""
            return original_body(page_id)

        self.notion.body = counting_body
        result = await self.worker().scan()
        self.assertEqual(body_calls, ["page-1", "page-2"])
        self.assertEqual(value(self.notion.p, "状态"), "草稿")
        self.assertEqual(value(self.notion.card("page-2"), "状态"), "待我验收")
        self.assertFalse(result[0]["eligible"])
        self.assertEqual(result[0]["reason"], "任务正文不能为空")
        self.assertTrue(result[1]["eligible"])

    async def test_scan_reuses_parent_cache_across_siblings_within_one_scan(self):
        child_a, parent, root, _ = self.subitem_tree()
        child_b = copy.deepcopy(child_a)
        child_b["id"] = "child-b"
        child_b["properties"]["状态"] = {"type": "status", "status": {"name": "草稿"}}
        self.notion.extra_pages["child-b"] = child_b
        child_a["properties"]["状态"] = {"type": "status", "status": {"name": "草稿"}}

        page_calls = []
        original_page = self.notion.page

        def counting_page(page_id):
            page_calls.append(page_id)
            return original_page(page_id)

        self.notion.page = counting_page
        await self.worker().scan(background=True)
        # Parent and root are already in rows from query(), so discovery needs 0 extra page() calls.
        self.assertEqual(page_calls, [])

    async def test_guarded_scan_blocks_claims_until_cleared_and_keeps_closed_cards_excluded(self):
        self.store.db.execute("UPDATE metadata SET value=? WHERE key='comments_since'",
                              ("2026-12-01T00:00:00+00:00",))
        now_dt = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        self.notion.update("page-1", status="完成")
        self.add_card("page-open", "demo")
        self.notion.update("page-open", status="待我验收")
        open_comment = self.incoming("@codex 恢复后扫活跃卡", "open-after-guard", created="2026-12-10T11:55:00Z")
        self.store.put({"id": "held-run", "page_id": "other-page", "phase": "hold"})

        scanned_ticks = []
        def list_comments(page_id):
            scanned_ticks.append((ticks, page_id))
            return [open_comment] if page_id == "page-open" else []
        self.notion.list_comments = list_comments

        self.config.poll_seconds = 30
        worker = self.worker()
        ticks = 0

        async def fake_sleep(delay):
            nonlocal ticks
            ticks += 1
            if ticks == 1:
                held = self.store.get("held-run")
                held["phase"] = "complete"
                self.store.put(held)
            else:
                raise asyncio.CancelledError

        async def idle_progress():
            await asyncio.Future()

        with (patch("notion_agent.worker.load", return_value=self.config),
              patch("notion_agent.worker.datetime", wraps=datetime) as dt_clock,
              patch.object(worker, "publish_progress", side_effect=idle_progress),
              patch("notion_agent.worker.asyncio.sleep", side_effect=fake_sleep)):
            dt_clock.now.return_value = now_dt
            with self.assertRaises(asyncio.CancelledError):
                await worker.serve()

        self.assertTrue(scanned_ticks)
        self.assertTrue(all(tick == 1 and page_id == "page-open" for tick, page_id in scanned_ticks))
        self.assertTrue(self.store.triggered("page-open", "open-after-guard", "Codex"))
        self.assertEqual(value(self.notion.p, "状态"), "完成")

    async def test_earlier_ready_card_is_not_delayed_by_slow_later_card_in_same_batch(self):
        self.add_card("page-2", "demo")
        first = self.incoming("@codex 立刻处理第一张卡", "fast-first")
        release_second = threading.Event()
        second_started = threading.Event()
        first_runner_started = asyncio.Event()

        def list_comments(page_id):
            if page_id == "page-1":
                return [first]
            second_started.set()
            if not release_second.wait(5):
                raise NotionError("slow card timed out")
            return []

        async def tracking_runner(cfg, run, store):
            if run["page_id"] == "page-1":
                first_runner_started.set()
            await self.fake_runner(cfg, run, store)

        self.notion.list_comments = list_comments
        worker = Worker(self.config, self.notion, self.store, tracking_runner)
        rows = self.notion.query(self.config.machine_id, status=None)
        scan = asyncio.create_task(worker.scan_comments(rows, background=True))
        try:
            self.assertTrue(await asyncio.to_thread(second_started.wait, 2))
            # page-1 must start executing BEFORE slow page-2 finishes reading comments.
            await asyncio.wait_for(first_runner_started.wait(), 2)
            self.assertFalse(scan.done())
        finally:
            release_second.set()
            await scan
        for _, job in list(worker.jobs.values()):
            await job
        self.assertTrue(self.store.triggered("page-1", "fast-first", "Codex"))


class UnitTests(unittest.TestCase):
    def test_service_startup_ignores_execution_table_outage_but_doctor_reports_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            data = initial()
            data["execution_data_source_id"] = "records"
            save(data, path)
            store = Store(Path(directory) / ".state")
            self.addCleanup(store.db.close)
            with (patch("notion_agent.cli.Notion", autospec=True) as notion_cls,
                  patch("notion_agent.cli.Worker", autospec=True) as worker_cls,
                  patch("notion_agent.cli.Store", return_value=store),
                  patch.dict(os.environ, {"NOTION_TOKEN": "fake"})):
                notion = notion_cls.return_value
                notion.parent_property = None
                notion.check_execution_schema.side_effect = NotionError("Execution table is unavailable")
                cli.run(cli.parser().parse_args(["--config", str(path), "run"]))
                worker_cls.return_value.serve.assert_awaited_once()
                notion.check_schema.assert_called_once()
                notion.check_execution_schema.assert_not_called()
                with redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit) as failure:
                    cli.run(cli.parser().parse_args(["--config", str(path), "doctor"]))
                self.assertEqual(failure.exception.code, 1)
                self.assertIn("Execution table is unavailable", output.getvalue())
                notion.check_execution_schema.assert_called_once_with("records")

    def test_execution_create_retries_after_http_rejection(self):
        notion = Notion("fake", "tasks")
        notion._execution_source_checked = "records"
        run = {"id": "run-1", "page_id": "task-1", "agent": "Codex", "machine": "mac",
               "started_at": "2026-11-19T01:00:00Z", "snapshot": {"title": "Task"}}
        saved = []
        creates = []

        def urlopen(request, timeout):
            if request.full_url.endswith("/query"):
                return io.BytesIO(b'{"results": [], "has_more": false}')
            if request.get_method() == "POST" and request.full_url.endswith("/pages"):
                creates.append(request)
                if len(creates) == 1:
                    raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)
                return io.BytesIO(b'{"id": "remote-record"}')
            return io.BytesIO(b'{"id": "remote-record"}')  # Later sync updates the same row.

        with patch("notion_agent.notion.urllib.request.urlopen", side_effect=urlopen), patch("notion_agent.notion.time.sleep"):
            with self.assertRaises(NotionRequestRejected):
                notion.sync_execution("records", run, lambda: saved.append(copy.deepcopy(run)))
            self.assertTrue(saved[0]["execution_record"]["attempted"])
            self.assertNotIn("attempted", saved[-1]["execution_record"])
            run = saved[-1]  # Verify the database copy is also retryable after restart.
            self.assertEqual(notion.sync_execution("records", run, lambda: None), "remote-record")
            self.assertEqual(notion.sync_execution("records", run, lambda: None), "remote-record")
        self.assertEqual(len(creates), 2)

    def test_execution_create_lost_response_reconciles_same_row(self):
        notion = Notion("fake", "tasks")
        notion._execution_source_checked = "records"
        run = {"id": "run-1", "page_id": "task-1", "agent": "Codex", "machine": "mac",
               "started_at": "2026-11-19T01:00:00Z", "snapshot": {"title": "Task"}}
        rows = []
        creates = []
        patches = []
        saved = []
        def request(method, path, body=None):
            if path.endswith("/query"):
                return {"results": rows, "has_more": False}
            if method == "POST" and path == "pages":
                creates.append(body)
                rows.append({"id": "remote-record", "properties": body["properties"]})
                raise NotionError("create response lost")
            if method == "PATCH":
                patches.append(body)
                return {"id": "remote-record"}
            raise AssertionError((method, path))
        notion.request = request
        persist = lambda: saved.append(copy.deepcopy(run))
        with self.assertRaises(NotionError):
            notion.sync_execution("records", run, persist)
        self.assertTrue(saved[-1]["execution_record"]["attempted"])
        run.update(ended_at="2026-11-19T01:00:30Z", target_status="待我验收", trigger={"id": "comment"})
        self.assertEqual(notion.sync_execution("records", run, persist), "remote-record")
        self.assertEqual(len(creates), 1)
        props = patches[-1]["properties"]
        self.assertEqual(props["执行时间"]["date"]["end"], run["ended_at"])
        self.assertEqual(props["结束时间（原始）"]["rich_text"][0]["text"]["content"], run["ended_at"])
        self.assertEqual(props["耗时（秒）"]["number"], 30)
        self.assertEqual(props["触发方式"]["select"]["name"], "评论续聊")
        self.assertNotIn("耗时（分钟）", props)

    def test_uncertain_or_duplicate_execution_records_are_not_recreated(self):
        notion = Notion("fake", "tasks")
        notion._execution_source_checked = "records"
        run = {"id": "run-1", "page_id": "task-1", "agent": "Codex", "machine": "mac",
               "started_at": "2026-11-19T01:00:00Z", "snapshot": {"title": "Task"},
               "execution_record": {"source_id": "records", "attempted": True}}
        calls = []
        def request(method, path, body=None):
            calls.append(path)
            return {"results": [], "has_more": False}
        notion.request = request
        with self.assertRaises(ExecutionWriteUncertain):
            notion.sync_execution("records", run, lambda: None)
        self.assertNotIn("pages", calls)
        notion.request = lambda *args: {"results": [{"id": "one"}, {"id": "two"}]}
        with self.assertRaises(ExecutionWriteUncertain):
            notion.sync_execution("records", run, lambda: None)

    def test_timing_stats_include_failed_and_auxiliary_runs_but_not_unfinished(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            try:
                self.assertIsNone(store.timing_stats("page"))
                base = {"page_id": "page", "phase": "complete", "started_at": "2026-11-19T01:00:00Z"}
                store.put({**base, "id": "success", "ended_at": "2026-11-19T01:00:10Z"})
                store.put({**base, "id": "failed", "primary": False, "exit_code": 1, "ended_at": "2026-11-19T01:00:25Z"})
                store.put({**base, "id": "unfinished"})
                store.put({**base, "id": "bad-clock", "ended_at": "2026-11-18T01:00:00Z"})
                self.assertEqual(store.timing_stats("page"), {"latest_seconds": 25.0, "total_seconds": 35.0, "execution_count": 2})
                self.assertIsNone(store.timing_stats("different-page"))
            finally:
                store.db.close()

    def test_timing_api_updates_only_numeric_fields_and_is_optional(self):
        notion = Notion("fake", "source")
        calls = []
        notion.request = lambda *args: calls.append(args)
        stats = {"latest_seconds": 2.5, "total_seconds": 10, "execution_count": 3}
        notion.update_timings("page", stats)
        self.assertFalse(calls)
        notion.timing_enabled = True
        notion.update_timings("page", stats)
        self.assertEqual(calls, [("PATCH", "pages/page", {"properties": {
            "最近耗时（秒）": {"number": 2.5}, "累计耗时（秒）": {"number": 10}, "执行次数": {"number": 3}}})])

    def test_mentions_require_explicit_alias_and_deduplicate(self):
        self.assertEqual(mentioned_agents("@Codex 修复；@CLAUDE CODE review，@claude 再看"), ["Codex", "Claude Code"])
        self.assertEqual(mentioned_agents("a@codex.example @codextra @claude-bot @@codex"), [])
        self.assertEqual(mentioned_agents("请@codex修复，@claude检查"), ["Codex", "Claude Code"])
        self.assertEqual(mentioned_agents("a@agy.example @agy-bot @AGY 请检查 @agy"), ["agy"])

    def test_agy_proxy_configuration_only_reaches_agy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            data = initial()
            data["agents"]["agy"] = {"command": "/usr/bin/agy", "proxy_env": {"HTTPS_PROXY": "local-proxy"}}
            save(data, path)
            config = load(path)
            with patch.dict(os.environ, {"NOTION_TOKEN": "secret"}, clear=True):
                for agent in ("agy", "Codex", "Claude Code"):
                    env = child_environment(config, agent, config.agents["agy"])
                    self.assertEqual(env.get("HTTPS_PROXY"), "local-proxy" if agent == "agy" else None)
                    self.assertNotIn("NOTION_TOKEN", env)
                self.assertNotIn("HTTPS_PROXY", os.environ)
            data["agents"]["agy"]["proxy_env"]["PATH"] = "other"
            save(data, path)
            with self.assertRaisesRegex(ValueError, "agy proxy_env"):
                load(path)

    def test_agy_checks_permission_signals_and_final_result(self):
        with tempfile.TemporaryDirectory() as directory:
            events = Path(directory) / "events.jsonl"
            stderr = events.with_name("stderr.log")
            init = {"event": "init", "conversation_id": "session"}
            final = {"status": "SUCCESS", "conversation_id": "session", "response": "Discuss permission denied."}
            for changes, diagnostic, success, denied in (
                ({}, "", True, False),
                ({"denied_actions": [{"action": "command"}]}, "", False, True),
                ({}, 'jetski: a tool required the "command" permission that headless mode cannot prompt for, so it was auto-denied.', False, True),
                ({"status": "ERROR", "error": "connection failed"}, "", False, False),
                ({"conversation_id": "different"}, "", False, False),
            ):
                with self.subTest(changes=changes, diagnostic=diagnostic):
                    events.write_text("\n".join(map(json.dumps, [init, {"event": "result", "result": {**final, **changes}}])))
                    stderr.write_text(diagnostic)
                    result = parse_events(events, "agy")
                    self.assertEqual(result["protocol_success"], success)
                    self.assertEqual(result["permission_denied"], denied)
                    if changes.get("status") == "ERROR":
                        self.assertIn("connection failed", result["protocol_error"])
            events.write_text(json.dumps(init))
            self.assertIn("未返回有效的最终结果", parse_events(events, "agy")["protocol_error"])

    def test_resume_commands_use_exact_session_without_last_or_fork(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            codex = command("Codex", {"command": "/codex", "args": ["--sandbox", "workspace-write"]}, root, "codex-original")
            self.assertEqual(codex[:7], ["/codex", "exec", "--sandbox", "workspace-write", "resume", "codex-original", "--skip-git-repo-check"])
            claude = command("Claude Code", {"command": "/claude"}, root, "claude-original")
            self.assertEqual(claude[claude.index("--resume") + 1], "claude-original")
            for argv in (codex, claude):
                self.assertNotIn("--last", argv)
                self.assertNotIn("--fork-session", argv)

    def test_per_process_memory_flags_for_new_and_resumed_sessions(self):
        codex_plugin_flags = ["--disable", "plugins", "--disable", "hooks", "--disable", "memories"]
        codex_mcp_flags = [*codex_plugin_flags, "-c", "mcp_servers.hindsight.enabled=false",
                           "-c", "mcp_servers.openviking.enabled=false"]
        cases = (
            ("Codex", codex_plugin_flags),
            ("Codex", codex_mcp_flags),
            ("Claude Code", ["--safe-mode"]),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for agent, flags in cases:
                settings = {
                    "command": "/cli",
                    "args": ["--model", "example"],
                    "disable_memory_args": list(flags),
                }
                for session in (None, "original-session"):
                    with self.subTest(agent=agent, flags=flags, session=session):
                        normal = command(agent, settings, root, session)
                        position = normal.index("example") + 1
                        self.assertEqual(command(agent, settings, root, session, disable_memory=True),
                                         normal[:position] + flags + normal[position:])
                        self.assertEqual(settings["args"], ["--model", "example"])
                        for flag in flags:
                            self.assertNotIn(flag, normal)

                        live_normal = live_command(agent, settings, root, session, False)
                        live_disabled = live_command(agent, settings, root, session, True)
                        if agent == "Codex":
                            self.assertEqual(live_normal, ["/cli", "app-server", "--listen", "stdio://", "-c", 'model="example"'])
                            self.assertEqual(live_disabled, live_normal + flags)
                        else:
                            live_pos = live_normal.index("example") + 1
                            self.assertEqual(live_disabled, live_normal[:live_pos] + flags + live_normal[live_pos:])

            # Explicit = forms also work in Codex live_command.
            eq_settings = {
                "command": "/cli",
                "args": ["--sandbox=workspace-write"],
                "disable_memory_args": ["--disable=plugins", "-c=mcp_servers.hindsight.enabled=false"],
            }
            self.assertEqual(
                live_command("Codex", eq_settings, root, None, True),
                ["/cli", "app-server", "--listen", "stdio://",
                 "-c", 'sandbox_mode="workspace-write"',
                 "--disable", "plugins",
                 "-c", "mcp_servers.hindsight.enabled=false"],
            )

            # Unconfigured disable_memory_args defaults to no extra flags for all agents (including agy).
            for agent in ("Codex", "Claude Code", "agy"):
                settings = {"command": "/cli"}
                self.assertEqual(command(agent, settings, root, None, disable_memory=True),
                                 command(agent, settings, root, None, disable_memory=False))
                self.assertEqual(live_command(agent, settings, root, None, True),
                                 live_command(agent, settings, root, None, False))

            # Explicitly configured invalid disable_memory_args still raises.
            for agent, bad in (("Codex", []), ("Claude Code", []), ("agy", []), ("agy", ["--safe-mode"])):
                settings = {"command": "/cli", "disable_memory_args": bad}
                with self.assertRaises(ValueError):
                    command(agent, settings, root, None, disable_memory=True)
                with self.assertRaises(ValueError):
                    live_command(agent, settings, root, None, True)

    def test_disable_memory_args_config_and_migration_validation(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            # 1) Legacy memory_mcp_servers raises a clear migration error.
            for legacy_value in ([], ["hindsight", "openviking"]):
                data = initial()
                data["agents"]["Codex"]["memory_mcp_servers"] = legacy_value
                save(data, path)
                with self.assertRaisesRegex(ValueError, "memory_mcp_servers 已移除.*disable_memory_args"):
                    load(path)

            # 2) Empty or malformed disable_memory_args is rejected.
            for bad in ([], [""], ["   "], "--safe-mode", [123]):
                data = initial()
                data["agents"]["Codex"]["disable_memory_args"] = bad
                save(data, path)
                with self.assertRaisesRegex(ValueError, "disable_memory_args"):
                    load(path)

            # 3) agy rejects disable_memory_args.
            data = initial()
            data["agents"]["agy"] = {"command": "/usr/bin/true", "disable_memory_args": ["--safe-mode"]}
            save(data, path)
            with self.assertRaisesRegex(ValueError, "agy.*disable_memory_args"):
                load(path)

            # 4) Valid disable_memory_args loads cleanly for Codex and Claude Code.
            data = initial()
            data["agents"]["Codex"]["disable_memory_args"] = [
                "--disable", "plugins", "--disable", "hooks", "--disable", "memories",
                "-c", "mcp_servers.hindsight.enabled=false",
            ]
            data["agents"]["Claude Code"]["disable_memory_args"] = ["--safe-mode"]
            save(data, path)
            loaded = load(path)
            self.assertEqual(loaded.agents["Codex"]["disable_memory_args"][-2:],
                             ["-c", "mcp_servers.hindsight.enabled=false"])
            self.assertEqual(loaded.agents["Claude Code"]["disable_memory_args"], ["--safe-mode"])

    def test_comment_list_paginates_and_bot_lookup_is_cached(self):
        notion = Notion("fake", "source")
        calls = []
        def request(method, path, body=None):
            calls.append(path)
            if path.startswith("users/"):
                return {"type": "bot"}
            second = "start_cursor=" in path
            return {"results": [{"id": "b" if second else "a", "created_time": "2026-01-01"}],
                    "has_more": not second, "next_cursor": "next cursor" if not second else None}
        notion.request = request
        self.assertEqual([c["id"] for c in notion.list_comments("page")], ["a", "b"])
        self.assertIn("start_cursor=next%20cursor", calls[-1])
        for _ in range(2):
            self.assertTrue(notion.comment_author_is_bot({"created_by": {"id": "robot"}}))
        self.assertEqual(calls.count("users/robot"), 1)

    def test_existing_wal_database_migrates_without_losing_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(root)
            store.db.execute("PRAGMA journal_mode=WAL")
            run = {"id": "saved", "page_id": "page", "phase": "complete"}
            store.put(run)
            store.db.close()
            migrated = Store(root)
            try:
                self.assertEqual(migrated.db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
                self.assertEqual(migrated.get("saved"), run)
                self.assertEqual(migrated.db.execute("PRAGMA quick_check").fetchone()[0], "ok")
            finally:
                migrated.db.close()

    def test_parent_property_discovery_checks_target_and_supports_renames(self):
        schema = page()["properties"]
        schema["状态"]["status"]["options"] = [{"name": name} for name in
                                            ("草稿", "待办", "执行中", "待我验收", "完成", "需处理")]
        schema["子项目"] = {"type": "relation", "relation": {"data_source_id": "tasks"}}
        schema["父项目"] = {"type": "relation", "relation": {"data_source_id": "other"}}
        notion = Notion("fake", "tasks")
        notion.source_schema = lambda: {"properties": schema}
        notion.check_schema()
        self.assertIsNone(notion.parent_property)
        schema["父项目"]["relation"]["data_source_id"] = "tasks"
        notion.check_schema()
        self.assertEqual(notion.parent_property, "父项目")
        schema["归属任务"] = schema.pop("父项目")
        notion.configured_parent_property = "归属任务"
        notion.check_schema()
        self.assertEqual(notion.parent_property, "归属任务")
        notion.configured_parent_property = "不存在"
        with self.assertRaisesRegex(ValueError, "parent_property"):
            notion.check_schema()

    def test_schema_accepts_either_assignee_name(self):
        schema = page()["properties"]
        schema["状态"]["status"]["options"] = [{"name": name} for name in
                                            ("草稿", "待办", "执行中", "待我验收", "完成", "需处理")]
        notion = Notion("fake", "tasks")
        notion.source_schema = lambda: {"properties": schema}
        notion.check_schema()
        schema["执行人"] = schema.pop("执行 Agent")
        notion.check_schema()
        schema["执行人"]["type"] = "rich_text"
        with self.assertRaisesRegex(ValueError, "执行人 需要 select"):
            notion.check_schema()
        schema["执行人"]["type"] = "select"
        schema.pop("禁用 Agent 转派", None)
        notion.check_schema()
        schema["禁用 Agent 转派"] = {"type": "number"}
        notion.check_schema()

    def test_subitem_query_finds_blank_project_children_for_dispatch_and_comments(self):
        notion = Notion("fake", "tasks")
        notion.parent_property = "父项目"
        for status in ("待办", None):
            with patch.object(notion, "request", return_value={"results": [page()]}) as request:
                self.assertEqual(len(notion.query("mac", ["local"], status)), 1)
                filters = request.call_args.args[2]["filter"]["and"]
                self.assertEqual(filters[-1], {"and": [
                    {"property": "项目", "relation": {"is_empty": True}},
                    {"property": "父项目", "relation": {"is_not_empty": True}}]})
                self.assertEqual(len(filters), 2 if status else 1)

    def test_relation_query_filters_by_local_projects_and_deduplicates(self):
        notion = Notion("fake", "tasks")
        calls = []
        def request(method, path, body=None):
            calls.append(copy.deepcopy(body))
            return {"results": [page()], "has_more": False}
        notion.request = request
        rows = notion.query("machine", project_ids=[str(i) for i in range(100)])
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["filter"]["and"][1]["or"][0], {"property": "项目", "relation": {"contains": "0"}})
        self.assertNotIn("执行机器", json.dumps(calls, ensure_ascii=False))
        self.assertEqual(notion.query("machine", project_ids=[]), [])

    def test_protocol_metadata_removed_without_removing_content(self):
        self.assertEqual(readable_answer('完成。\n```json\n{"task_outcome":"ready_for_review","tests":"ok"}\n```'), "完成。")
        self.assertEqual(readable_answer('说明：\n{"user_data": 1}'), '说明：\n{"user_data": 1}')

    def test_comment_receipt_recovers_lost_response_without_visible_marker(self):
        notion = Notion("fake", "source")
        remote = []
        writes = []
        def request(method, path, body=None):
            if method == "GET" and path == "users/me":
                return {"id": "author"}
            if method == "GET":
                return {"results": remote, "has_more": False}
            writes.append(body)
            remote.append({"id": "comment", "discussion_id": "thread", "created_by": {"id": "author"}, "rich_text": body["rich_text"]})
            raise NotionError("response lost")
        notion.request = request
        operation = {}
        with self.assertRaises(NotionError):
            notion.post_comment("page", "已完成，请验收。", operation, lambda: None)
        self.assertEqual(notion.post_comment("page", "已完成，请验收。", operation, lambda: None), ("comment", "thread"))
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["rich_text"], rich("已完成，请验收。"))

    def test_personal_token_owner_reply_recovers_lost_response(self):
        notion = Notion("fake", "source")
        remote = []
        writes = []
        def request(method, path, body=None):
            if path == "users/me":
                return {"id": "api-bot", "bot": {"owner": {
                    "type": "user", "user": {"id": "token-owner"}}}}
            if method == "GET":
                return {"results": remote, "has_more": False}
            writes.append(body)
            remote.append({"id": "reply", "discussion_id": "thread",
                           "created_by": {"id": "token-owner"}, "rich_text": body["rich_text"],
                           "display_name": {"resolved_name": "Codex"}})
            raise NotionError("response lost")
        notion.request = request
        operation = {}
        with self.assertRaises(NotionError):
            notion.post_comment("page", "使用 @codex 继续", operation, lambda: None, display_name="Codex")
        self.assertEqual(notion.post_comment("page", "使用 @codex 继续", operation, lambda: None,
                                             display_name="Codex"), ("reply", "thread"))
        self.assertEqual(len(writes), 1)

    def test_uncertain_comment_missing_from_list_is_not_duplicated(self):
        notion = Notion("fake", "source")
        calls = []
        notion.request = lambda method, path, body=None: calls.append(method) or {"results": [], "has_more": False}
        operation = {"baseline_ids": [], "message": "done", "discussion_id": None, "actor_id": "author", "attempted": True}
        with self.assertRaises(CommentWriteUncertain):
            notion.post_comment("page", "done", operation, lambda: None)
        self.assertNotIn("POST", calls)

    def test_comment_reconciliation_distinguishes_display_names(self):
        notion = Notion("fake", "source")
        comments = [{"id": name, "discussion_id": "thread", "created_by": {"id": "author"},
                     "rich_text": rich("done"), "display_name": {"type": "custom", "resolved_name": name}}
                    for name in ("调度程序", "Codex")]
        notion.request = lambda method, path, body=None: {"results": comments, "has_more": False}
        operation = {"baseline_ids": [], "message": "done", "discussion_id": None,
                     "actor_id": "author", "attempted": True, "display_name": "Codex"}
        self.assertEqual(notion.post_comment("page", "done", operation, lambda: None, display_name="Codex"), ("Codex", "thread"))

    def test_custom_display_name_is_in_comment_request(self):
        notion = Notion("fake", "source")
        sent = []
        def request(method, path, body=None):
            if path == "users/me":
                return {"id": "author"}
            if method == "GET":
                return {"results": [], "has_more": False}
            sent.append(body)
            return {"id": "comment", "discussion_id": "thread"}
        notion.request = request
        notion.post_comment("page", "自然语言回复", {}, lambda: None, display_name="Claude Code")
        self.assertEqual(sent[0]["display_name"], {"type": "custom", "custom": {"name": "Claude Code"}})
        self.assertEqual(sent[0]["rich_text"], rich("自然语言回复"))

    def test_old_identical_comment_is_not_mistaken_for_new_delivery(self):
        notion = Notion("fake", "source")
        old = {"id": "old", "discussion_id": "old-thread", "created_by": {"id": "author"}, "rich_text": rich("done")}
        posted = []
        def request(method, path, body=None):
            if path == "users/me":
                return {"id": "author"}
            if method == "GET":
                return {"results": [old], "has_more": False}
            posted.append(body)
            return {"id": "new", "discussion_id": "new-thread"}
        notion.request = request
        self.assertEqual(notion.post_comment("page", "done", {}, lambda: None), ("new", "new-thread"))
        self.assertEqual(len(posted), 1)

    def test_project_instructions_use_executor_instruction_channels(self):
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            instructions = '需要 review。\n引号 " 和 $(not-a-command) 保持原样。'
            (directory / "project-instructions.txt").write_text(instructions)
            settings = {"command": "/bin/example", "args": ["--example"]}
            codex = command("Codex", settings, directory)
            argument = codex[codex.index("-c") + 1]
            self.assertEqual(json.loads(argument.split("=", 1)[1]), instructions)
            self.assertTrue(argument.startswith("developer_instructions="))
            claude = command("Claude Code", settings, directory)
            self.assertEqual(claude[claude.index("--append-system-prompt") + 1], instructions)
            self.assertEqual(settings["args"], ["--example"])

    def test_dotenv_relative_to_config_and_environment_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            save(initial(), path)
            (path.parent / ".env").write_text('# comment\nexport NOTION_TOKEN="file-token" # inline comment\n')
            with patch.dict(os.environ, {}, clear=True):
                config = load(path)
                self.assertEqual(config.token(), "file-token")
                self.assertNotIn("NOTION_TOKEN", os.environ)
                self.assertNotIn("NOTION_TOKEN", child_environment(config))
            with patch.dict(os.environ, {"NOTION_TOKEN": "environment-token"}):
                self.assertEqual(load(path).token(), "environment-token")

    def test_empty_dotenv_reports_missing_credential(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            save(initial(), path)
            (path.parent / ".env").write_text("NOTION_TOKEN=\n")
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(ValueError, r"在 .env 中填写 NOTION_TOKEN"):
                    load(path).token()

    def test_dotenv_error_does_not_include_secret(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            save(initial(), path)
            (path.parent / ".env").write_text('NOTION_TOKEN="private-value\n')
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ValueError) as error:
                    load(path).token()
                self.assertNotIn("private-value", str(error.exception))

    def test_config_dynamic_reload_and_unicode_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            data = initial()
            data["projects"] = {"中文项目": {"path": td, "base": "main"}}
            save(data, path)
            self.assertIn("中文项目", load(path).projects)
            data["projects"]["new"] = {"path": td}
            save(data, path)
            self.assertIn("new", load(path).projects)

    def test_instance_lock(self):
        with tempfile.TemporaryDirectory() as td:
            with instance_lock(Path(td)):
                with self.assertRaises(RuntimeError):
                    with instance_lock(Path(td)):
                        pass

    def test_claude_permission_denials(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "events.jsonl"
            path.write_text(json.dumps({"type": "result", "subtype": "success", "session_id": "s", "result": "done", "permission_denials": [{"tool": "Bash"}]}) + "\n")
            result = parse_events(path, "Claude Code")
            self.assertFalse(result["protocol_success"])
            self.assertEqual(result["session_id"], "s")

    def test_reconcile_real_adapter_marker_after_ambiguous_write(self):
        notion = Notion("fake", "source")
        remote = []
        notion.children = lambda _: iter(remote)
        def append(method, path, body):
            remote.append({"id": "block", **body["children"][0]})
            raise NotionError("response lost")
        notion.request = append
        with self.assertRaises(NotionError):
            notion.result_chunk("page", "Agent result · run · 1/1", "hello")
        self.assertEqual(notion.result_chunk("page", "Agent result · run · 1/1", "hello"), "block")
        self.assertEqual(len(remote), 1)

    def test_direct_plan_uses_existing_non_git_project_directory(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            project = root / "project"
            project.mkdir()
            (project / "existing.txt").write_text("uncommitted user content")
            run = root / "logs"
            run.mkdir()
            data = workspace.plan({"path": str(project)}, run, "test")
            self.assertEqual(data["workspace_provider"], "direct")
            self.assertEqual(data["workspace"], str(project.resolve()))
            self.assertEqual((project / "existing.txt").read_text(), "uncommitted user content")
            self.assertFalse((run / "workspace").exists())
            self.assertFalse((project / ".git").exists())

    def test_missing_project_directory_not_created(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "missing"
            with self.assertRaises(ValueError):
                workspace.plan({"path": str(missing)}, Path(td), "test")
            self.assertFalse(missing.exists())

    def test_notion_projects_pagination_duplicate_and_machine_filter(self):
        notion = Notion("fake", "tasks")
        schema = {"properties": {"项目": {"type": "title"}, "执行机器": {"type": "rich_text"}, "本机目录": {"type": "rich_text"}}}
        def row(name, machine, directory, id):
            return {"id": id, "properties": {"项目": {"type": "title", "title": rich(name)},
                    "执行机器": {"type": "rich_text", "rich_text": rich(machine)},
                    "本机目录": {"type": "rich_text", "rich_text": rich(directory)}}}
        seen = []
        def request(method, path, body=None):
            seen.append((method, path, copy.deepcopy(body)))
            if method == "GET":
                return schema
            if body.get("start_cursor"):
                return {"results": [row("app", "mac", "/second", "2"), row("bad", "mac", "relative", "3")], "has_more": False}
            return {"results": [row("app", "mac", "/first", "1"), row("other", "linux", "/other", "4")], "has_more": True, "next_cursor": "next"}
        notion.request = request
        projects = notion.projects("projects-source", "mac")
        self.assertIn("多条配置", projects["app"]["error"])
        self.assertIn("绝对目录", projects["bad"]["error"])
        self.assertNotIn("other", projects)
        self.assertEqual(seen[-1][2]["start_cursor"], "next")

    def test_env_does_not_forward_board_token_or_session(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            save(initial(), path)
            with patch.dict(os.environ, {"NOTION_TOKEN": "secret", "CODEX_THREAD_ID": "parent", "CLAUDECODE": "1"}):
                env = child_environment(load(path))
            self.assertNotIn("NOTION_TOKEN", env)
            self.assertNotIn("CODEX_THREAD_ID", env)
            self.assertNotIn("CLAUDECODE", env)

    def test_retry_and_wait_summary_formatting(self):
        from notion_agent.progress import (
            format_claim_retry_summary,
            format_claim_summary,
            format_delivery_retry_summary,
            format_final_summary,
            format_wait_duration,
        )
        self.assertEqual(format_wait_duration(0), "不足 1 分钟")
        self.assertEqual(format_wait_duration(59.9), "不足 1 分钟")
        self.assertEqual(format_wait_duration(240), "4 分钟")
        self.assertEqual(format_wait_duration(1560), "26 分钟")
        self.assertEqual(format_wait_duration(3600), "1 小时")
        self.assertEqual(format_wait_duration(3900), "1 小时 5 分钟")
        self.assertEqual(format_claim_retry_summary(2, 180), "等待接单 · 已重试 2 次 · 等待 3 分钟")
        self.assertEqual(format_claim_retry_summary(1, 20), "等待接单 · 已重试 1 次 · 等待不足 1 分钟")
        self.assertEqual(format_claim_summary({"agent": "Codex", "claim_wait_seconds": 30}), "Codex 正在处理这个任务。")
        self.assertEqual(format_claim_summary({"agent": "Codex", "claim_wait_seconds": 1560}),
                         "Codex 正在处理这个任务 · 接单等待 26 分钟")
        self.assertEqual(format_claim_summary({"agent": "Codex", "claim_wait_seconds": 25, "claim_retry_attempts": 2}),
                         "Codex 正在处理这个任务 · 接单等待不足 1 分钟（接单重试 2 次）")
        self.assertEqual(
            format_delivery_retry_summary({
                "delivery_attempts": 3,
                "delivery_first_failed_at": "2026-12-10T04:01:00+00:00",
                "delivery_retry_stage": "结果待回写",
            }, "2026-12-10T04:05:00+00:00"),
            "结果待回写 · 已重试 3 次 · 等待 4 分钟",
        )
        self.assertEqual(format_final_summary({"target_status": "待我验收"}), "已完成，等你验收。")
        self.assertEqual(
            format_final_summary({
                "target_status": "需处理",
                "claim_wait_seconds": 1560,
                "delivery_attempts": 3,
                "delivery_first_failed_at": "2026-12-10T04:01:00+00:00",
            }, "2026-12-10T04:05:00+00:00"),
            "任务需要你处理，请查看回复 · 接单等待 26 分钟 · 结果回写重试 3 次（等待 4 分钟）",
        )

    def test_notion_request_retries_reads_on_network_and_5xx_but_never_retries_mutations(self):
        notion = Notion("fake", "tasks")
        calls = []

        def flaky_reads(req, timeout):
            calls.append((req.get_method(), req.full_url, timeout))
            n = len(calls)
            if n == 1:
                raise urllib.error.URLError("connection reset")
            if n == 2:
                raise http.client.IncompleteRead(b"partial")
            if n == 3:
                return io.BytesIO(b'{"ok": "get"}')
            if n == 4:
                raise TimeoutError("timed out")
            if n == 5:
                raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, None)
            return io.BytesIO(b'{"results": [], "has_more": false}')

        with patch("notion_agent.notion.urllib.request.urlopen", side_effect=flaky_reads), \
                patch("notion_agent.notion.time.sleep"):
            self.assertEqual(notion.request("GET", "pages/page-1"), {"ok": "get"})
            self.assertEqual(notion.request("POST", "data_sources/tasks/query", {}), {"results": [], "has_more": False})
        self.assertEqual(len(calls), 6)
        self.assertTrue(all(timeout == READ_TIMEOUT_SECONDS for _, _, timeout in calls))

        # Fast network error exhausts 2 retries (3 total attempts); timeout allows at most 1 retry (2 total attempts).
        reset_attempts = []
        def always_reset(req, timeout):
            reset_attempts.append(timeout)
            raise urllib.error.URLError("connection reset")

        with patch("notion_agent.notion.urllib.request.urlopen", side_effect=always_reset), \
                patch("notion_agent.notion.time.sleep"):
            with self.assertRaises(NotionError):
                notion.request("GET", "pages/page-1")
        self.assertEqual(reset_attempts, [READ_TIMEOUT_SECONDS] * 3)

        timeout_attempts = []
        def always_timeout(req, timeout):
            timeout_attempts.append(timeout)
            raise TimeoutError("timed out")

        with patch("notion_agent.notion.urllib.request.urlopen", side_effect=always_timeout), \
                patch("notion_agent.notion.time.sleep"):
            with self.assertRaises(NotionError):
                notion.request("GET", "pages/page-1")
        self.assertEqual(timeout_attempts, [READ_TIMEOUT_SECONDS] * 2)

        # Mutations must never retry on network error or 5xx, and keep WRITE_TIMEOUT_SECONDS.
        for method, path in (("POST", "pages"), ("POST", "comments"), ("PATCH", "pages/page-1")):
            for err in (urllib.error.URLError("lost"), urllib.error.HTTPError("https://api.notion.com", 502, "Bad Gateway", {}, None)):
                mut_attempts = []
                def fail_mut(req, timeout, err=err):
                    mut_attempts.append(timeout)
                    raise err
                with patch("notion_agent.notion.urllib.request.urlopen", side_effect=fail_mut), \
                        patch("notion_agent.notion.time.sleep"):
                    with self.assertRaises(NotionError):
                        notion.request(method, path, {})
                self.assertEqual(mut_attempts, [WRITE_TIMEOUT_SECONDS])

        # 429 is still retried for mutations and raises NotionRequestRejected once exhausted.
        rl_attempts = []
        def rate_limited(req, timeout):
            rl_attempts.append(timeout)
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "1"}, None)
        with patch("notion_agent.notion.urllib.request.urlopen", side_effect=rate_limited), \
                patch("notion_agent.notion.time.sleep"):
            with self.assertRaises(NotionRequestRejected):
                notion.request("POST", "comments", {})
        self.assertEqual(len(rl_attempts), 5)

    def test_notion_projects_caches_schema_check_per_source_id(self):
        notion = Notion("fake", "tasks")
        good_schema = {"properties": {"项目": {"type": "title"}, "执行机器": {"type": "rich_text"}, "本机目录": {"type": "rich_text"}}}
        bad_schema = {"properties": {"项目": {"type": "rich_text"}}}
        schema_calls = []
        clock = [100.0]

        def fake_request(method, path, body=None):
            if method == "GET":
                schema_calls.append(path)
                return bad_schema if path.endswith("bad") else good_schema
            return {"results": [], "has_more": False}

        notion.request = fake_request
        with patch("notion_agent.notion.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(ValueError):
                notion.projects("bad", "mac")
            with self.assertRaises(ValueError):
                notion.projects("bad", "mac")
            self.assertEqual(schema_calls, ["data_sources/bad", "data_sources/bad"])

            notion.projects("src-1", "mac")
            notion.projects("src-1", "mac")
            clock[0] += PROJECTS_SCHEMA_TTL_SECONDS + 1
            notion.projects("src-1", "mac")
            notion.projects("src-2", "mac")
        self.assertEqual(schema_calls, [
            "data_sources/bad", "data_sources/bad",
            "data_sources/src-1", "data_sources/src-1", "data_sources/src-2",
        ])

    def test_notion_projects_detects_live_column_rename_without_silent_zero_projects(self):
        notion = Notion("fake", "tasks")
        schema = {"properties": {"项目": {"type": "title"}, "执行机器": {"type": "rich_text"}, "本机目录": {"type": "rich_text"}}}
        row = {"id": "p1", "properties": {
            "项目": {"type": "title", "title": rich("app")},
            "执行机器": {"type": "rich_text", "rich_text": rich("mac")},
            "本机目录": {"type": "rich_text", "rich_text": rich("/tmp/app")},
        }}
        mode = ["normal"]
        schema_checks = []

        def fake_request(method, path, body=None):
            if method == "GET":
                schema_checks.append(path)
                if mode[0] == "rename_machine":
                    return {"properties": {"项目": {"type": "title"}, "机器名": {"type": "rich_text"}, "本机目录": {"type": "rich_text"}}}
                if mode[0] == "empty_renamed":
                    return {"properties": {"项目名": {"type": "title"}, "执行机器": {"type": "rich_text"}, "本机目录": {"type": "rich_text"}}}
                return schema
            if mode[0] == "rename_title":
                renamed = copy.deepcopy(row)
                renamed["properties"]["项目名"] = renamed["properties"].pop("项目")
                return {"results": [renamed], "has_more": False}
            if mode[0] == "rename_machine":
                raise NotionRequestRejected("Notion POST data_sources/src/query: HTTP 400")
            if mode[0] in ("empty", "empty_renamed"):
                return {"results": [], "has_more": False}
            return {"results": [copy.deepcopy(row)], "has_more": False}

        notion.request = fake_request
        with patch("notion_agent.notion.monotonic", return_value=100.0):
            # Initial fetch populates 1 project and caches schema.
            self.assertIn("app", notion.projects("src", "mac"))
            self.assertEqual(len(schema_checks), 1)

            # Renaming "项目" while cache is warm must raise ValueError immediately, never return {}.
            mode[0] = "rename_title"
            with self.assertRaisesRegex(ValueError, "项目表字段 项目 必须为 title"):
                notion.projects("src", "mac")

            # Recover, then rename "执行机器" causing HTTP 400 on query -> re-checks schema and raises clear ValueError.
            mode[0] = "normal"
            self.assertIn("app", notion.projects("src", "mac"))
            mode[0] = "rename_machine"
            with self.assertRaisesRegex(ValueError, "项目表字段 执行机器 必须为 rich_text"):
                notion.projects("src", "mac")

            # Recover, then query suddenly returns 0 rows after previously non-empty -> re-checks schema immediately.
            mode[0] = "normal"
            self.assertIn("app", notion.projects("src", "mac"))
            mode[0] = "empty_renamed"
            with self.assertRaisesRegex(ValueError, "项目表字段 项目 必须为 title"):
                notion.projects("src", "mac")

            mode[0] = "normal"
            self.assertIn("app", notion.projects("src", "mac"))
            mode[0] = "empty"
            self.assertEqual(notion.projects("src", "mac"), {})
            count = len(schema_checks)
            self.assertEqual(notion.projects("src", "mac"), {})
            self.assertEqual(len(schema_checks), count)

    def test_notion_projects_worktree_checkbox_parsing_schema_validation_and_snapshot(self):
        notion = Notion("fake", "tasks")
        schema = {
            "properties": {
                "项目": {"type": "title"},
                "执行机器": {"type": "rich_text"},
                "本机目录": {"type": "rich_text"},
                "Worktree": {"type": "checkbox"},
            }
        }

        def row(name, path, row_id, worktree=None):
            props = {
                "项目": {"type": "title", "title": rich(name)},
                "执行机器": {"type": "rich_text", "rich_text": rich("mac")},
                "本机目录": {"type": "rich_text", "rich_text": rich(path)},
            }
            if worktree is not None:
                props["Worktree"] = worktree
            return {"id": row_id, "properties": props}

        mode = ["checkbox"]

        def fake_request(method, path, body=None):
            if method == "GET":
                if mode[0] == "bad_schema":
                    return {"properties": {**schema["properties"], "Worktree": {"type": "select"}}}
                if mode[0] == "no_field":
                    return {"properties": {k: v for k, v in schema["properties"].items() if k != "Worktree"}}
                return schema
            if mode[0] == "no_field":
                return {"results": [row("legacy", "/tmp/legacy", "r0")], "has_more": False}
            if mode[0] == "bad_row":
                return {"results": [row("broken", "/tmp/b", "r3", {"type": "select", "select": {"name": "yes"}})],
                        "has_more": False}
            return {
                "results": [
                    row("wt-on", "/tmp/on", "r1", {"type": "checkbox", "checkbox": True}),
                    row("wt-off", "/tmp/off", "r2", {"type": "checkbox", "checkbox": False}),
                ],
                "has_more": False,
            }

        notion.request = fake_request
        with patch("notion_agent.notion.monotonic", return_value=100.0):
            parsed = notion.projects("src", "mac", by_id=True)
            self.assertEqual(parsed["r1"]["workspace_provider"], "worktree")
            self.assertNotIn("workspace_provider", parsed["r2"])

            # Live row type mismatch caught immediately even while schema cache is warm.
            mode[0] = "bad_row"
            with self.assertRaisesRegex(ValueError, "项目表字段 Worktree 必须为 checkbox"):
                notion.projects("src", "mac", by_id=True)

            # Schema check rejects non-checkbox Worktree column.
            mode[0] = "bad_schema"
            with self.assertRaisesRegex(ValueError, "项目表字段 Worktree 必须为 checkbox"):
                notion.projects("src", "mac", by_id=True)

            # Missing Worktree column leaves workspace_provider unset so .notion-agent.toml applies.
            mode[0] = "no_field"
            legacy = notion.projects("src", "mac", by_id=True)
            self.assertNotIn("workspace_provider", legacy["r0"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            checked = {**parsed["r1"], "path": str(repo)}
            unchecked = {**parsed["r2"], "path": str(repo)}
            missing_col = {**legacy["r0"], "path": str(repo)}

            # Unconfigured repo (no file or unset workspace.provider) defaults to direct when Worktree is unchecked or absent.
            self.assertEqual(workspace.plan(unchecked, root / "state", "p1")["workspace_provider"], "direct")
            self.assertEqual(workspace.plan(missing_col, root / "state", "p1")["workspace_provider"], "direct")
            (repo / ".notion-agent.toml").write_text("[workspace]\n")
            self.assertEqual(workspace.plan(unchecked, root / "state", "p1")["workspace_provider"], "direct")

            # Unchecked or missing Worktree column preserves .notion-agent.toml worktree.
            (repo / ".notion-agent.toml").write_text('[workspace]\nprovider = "worktree"\n')
            self.assertEqual(workspace.plan({"path": str(repo)}, root / "state", "p1")["workspace_provider"], "worktree")
            self.assertEqual(workspace.plan(unchecked, root / "state", "p1")["workspace_provider"], "worktree")
            self.assertEqual(workspace.plan(missing_col, root / "state", "p1")["workspace_provider"], "worktree")

            # Notion Worktree=True overrides .notion-agent.toml direct.
            (repo / ".notion-agent.toml").write_text('[workspace]\nprovider = "direct"\n')
            self.assertEqual(workspace.plan(checked, root / "state", "p1")["workspace_provider"], "worktree")
            self.assertEqual(workspace.plan(unchecked, root / "state", "p1")["workspace_provider"], "direct")

            # Invalid .notion-agent.toml and invalid workspace_provider continue to raise ValueError.
            (repo / ".notion-agent.toml").write_text('[workspace]\nprovider = "custom"\n')
            with self.assertRaisesRegex(ValueError, r"\.notion-agent\.toml 的 workspace\.provider 必须为 direct 或 worktree"):
                workspace.plan(unchecked, root / "state", "p1")
            with self.assertRaisesRegex(ValueError, "项目配置的 workspace_provider 必须为 direct 或 worktree"):
                workspace.plan({"path": str(repo), "workspace_provider": "custom"}, root / "state", "p1")

        board_snapshot = json.loads((Path(__file__).resolve().parent.parent / "notion" / "board.json").read_text())
        self.assertEqual(
            board_snapshot["Agent 项目配置"]["properties"]["Worktree"],
            {"type": "checkbox", "default": False},
        )

    def test_scan_retry_delay_recovers_fast_on_transient_errors_and_backs_off_on_rejections(self):
        transient = NotionError("network blip")
        rejected = NotionRequestRejected("HTTP 429")
        self.assertEqual([scan_retry_delay(30, n, transient) for n in (1, 2, 3, 4)], [15, 30, 60, 60])
        self.assertEqual([scan_retry_delay(30, n, rejected) for n in (1, 2, 3, 4)], [60, 120, 240, 300])
        self.assertEqual(scan_retry_delay(0.01, 1, transient), 1)
        self.assertEqual(scan_retry_delay(90, 3, transient), 60)
        self.assertEqual(scan_retry_delay(90, 4, transient), 90)
        self.assertEqual(scan_retry_delay(30, 1100, transient), 60)
        self.assertEqual(scan_retry_delay(30, 1100, rejected), 300)


if __name__ == "__main__":
    unittest.main()
