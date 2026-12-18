import json
import unittest

from notion_agent.harness_runtime import trust
from notion_agent.notion import Notion, project_harness, rich, value
from notion_agent.worker import Worker, prompt_for
from tests import test_worker as fixtures


class HarnessTests(unittest.IsolatedAsyncioTestCase):
    tearDown = fixtures.WorkerTests.tearDown
    restart = fixtures.WorkerTests.restart
    incoming = fixtures.WorkerTests.incoming

    def setUp(self):
        fixtures.WorkerTests.setUp(self)
        self.config.agents["agy"] = {"command": "/usr/bin/true", "enabled": True}
        self.notion.p = fixtures.page(agent="agy")
        self.project = self.root / ".notion-agent.toml"
        self.project_settings = self.config.projects["demo"]
        self.project_settings["harness"] = "review"
        self.script = self.root / ".notion-agent/harness.py"
        self.script.parent.mkdir()
        self.decisions = []
        self.prompts = []
        self.outcome = "ready_for_review"

    async def runner(self, config, run, store):
        self.prompts.append(prompt_for(run, agy_enabled=True))
        verdict = dict(task_outcome=self.outcome, tests="ok", limitations="")
        if run["agent"] == "Codex" and self.decisions:
            verdict["review"] = self.decisions.pop(0)
        run.update(exit_code=0, protocol_success=True, session_id="session-" + run["agent"],
                   answer="本轮反馈 " + run["agent"] + "\n@claude 不应转派\n" + json.dumps(verdict))

    async def scan(self, count=1):
        for _ in range(count):
            await Worker(self.config, self.notion, self.store, self.runner).scan()

    def status(self):
        return value(self.notion.p, "状态")

    async def test_review_loop(self):
        worktrees = fixtures.WorkerTests.enable_fake_worktrees(self, write_config=False)
        self.project.write_text('[workspace]\nprovider="worktree"')
        self.decisions = ["rejected", "approved"]
        await self.scan()
        self.assertEqual(self.status(), "执行中")
        self.restart()
        await self.scan(4)
        runs = self.store.all()
        self.assertEqual([r["agent"] for r in runs], ["agy", "Codex"] * 2)
        self.assertEqual([r["resume_session_id"] for r in runs], [None, None, "session-agy", "session-Codex"])
        self.assertEqual(len(worktrees), 1)
        self.assertEqual({r["workspace"] for r in runs}, set(worktrees))
        self.assertIn("阶段完成", runs[0]["timeline_meta"])
        self.assertIn("本轮反馈 Codex", self.prompts[2])
        self.assertNotIn("本卡允许 Agent 转派", self.prompts[0])
        self.assertEqual(self.status(), "待我验收")
        self.assertIn("第 2 轮审查通过", value(self.notion.p, "运行摘要"))
        self.incoming("@codex 提交合并")
        await self.scan(2)
        self.assertEqual(len(self.store.all()), 5)
        self.assertIn("只处理用户本次评论", self.prompts[-1])

    async def test_limit(self):
        self.decisions = ["rejected"] * 3
        await self.scan(7)
        self.assertEqual(self.status(), "需处理")
        self.assertEqual(len(self.prompts), 6)

    async def test_missing_verdict(self):
        await self.scan(3)
        self.assertEqual(self.status(), "需处理")
        self.assertIn("审查结论缺失", value(self.notion.p, "运行摘要"))

    async def test_failed_stage(self):
        self.outcome = "needs_attention"
        await self.scan(2)
        self.assertEqual(self.status(), "需处理")
        self.assertEqual(len(self.prompts), 1)

    async def test_closed(self):
        await self.scan()
        self.notion.update("page-1", status="完成")
        await self.scan()
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.status(), "完成")

    async def test_config_changed_before_dispatch(self):
        await self.scan()
        self.project_settings["harness"] = "scaffold"
        await self.scan(2)
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.status(), "需处理")

    async def test_unknown_plugin(self):
        self.project_settings["harness"] = "../unknown.py"
        await self.scan()
        self.assertEqual(self.status(), "草稿")
        self.assertFalse(self.prompts)

    async def test_scaffold(self):
        self.notion.p = fixtures.page()
        self.project_settings["harness"] = "scaffold"
        await self.scan(2)
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.status(), "待我验收")
        self.incoming("@codex 通过吗")
        await self.scan(2)
        self.assertEqual(len(self.prompts), 2)
        self.incoming("@codex 通过", id="approve")
        await self.scan(3)
        self.assertEqual([r["agent"] for r in self.store.all()], ["Codex"] * 3 + ["agy"])
        self.assertIn("完成实现与验证", self.prompts[2])
        self.assertEqual(self.status(), "待我验收")

    async def test_new_request_supersedes_pending_review(self):
        await self.scan()
        self.incoming("@agy 先解释一下")
        await self.scan(3)
        self.assertEqual([r["agent"] for r in self.store.all()], ["agy", "agy"])
        self.assertEqual(self.status(), "待我验收")

    async def test_disabled_reviewer(self):
        self.config.agents["Codex"]["enabled"] = False
        await self.scan(3)
        self.assertEqual(self.status(), "需处理")
        self.assertIn("Agent 未启用", value(self.notion.p, "运行摘要"))
        self.assertEqual(len(self.prompts), 1)

    async def test_plugin_crash_does_not_fall_back_to_mentions(self):
        self.script.write_text('from notion_agent.harness import on\n@on("agy.completed")\n'
                               'def fail(ctx):\n    raise RuntimeError("private details")\n')
        trust(self.config, self.root)
        await self.scan(2)
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.status(), "需处理")
        self.assertIn("Harness 执行失败", self.notion.timeline_text())
        self.assertNotIn("private details", self.notion.timeline_text())

    async def test_bot_cannot_approve_scaffold(self):
        self.notion.p = fixtures.page()
        self.project_settings["harness"] = "scaffold"
        await self.scan()
        self.incoming("@codex 通过", bot=True)
        await self.scan(3)
        self.assertNotIn("完成实现与验证", "".join(self.prompts))

    async def test_custom_overrides_builtin_and_requires_trust(self):
        self.script.write_text('''from notion_agent.harness import on

@on("issue.created")
def develop(ctx):
    return ctx.run("agy", "custom prompt", marker=123)

@on("agy.completed")
def done(ctx):
    return ctx.wait("custom success" if ctx.state["marker"] == 123 else "bad state")
''')
        await self.scan()
        self.assertEqual(self.status(), "草稿")
        self.assertEqual(self.prompts, [])
        trust(self.config, self.root)
        self.notion.update("page-1", status="待办")
        await self.scan(2)
        self.assertEqual(len(self.prompts), 1)
        self.assertIn("custom prompt", self.prompts[0])
        self.assertIn("custom success", value(self.notion.p, "运行摘要"))
        self.script.write_text("raise Exception()")
        self.notion.update("page-1", status="待办")
        await self.scan()
        self.assertEqual(self.status(), "草稿")
        self.assertIn("信任", value(self.notion.p, "运行摘要"))

    async def test_off_skips_script_and_agent_mentions(self):
        self.script.write_text("raise Exception()")
        self.project_settings["harness"] = "关闭"
        await self.scan(2)
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.store.all()[0]["actions"], [])
        self.assertEqual(self.status(), "待我验收")

    async def test_single_preserves_delegation(self):
        self.project_settings["harness"] = "single"
        await self.scan()
        self.assertIn("本卡允许 Agent 转派", self.prompts[0])
        self.assertEqual(self.store.all()[0]["actions"][0]["agent"], "Claude Code")

    def test_notion_selection(self):
        self.assertIsNone(project_harness({}))
        self.assertIsNone(project_harness({"Harness": {"type": "select", "select": None}}))
        prop = {"type": "select", "select": {"name": "scaffold"}}
        self.assertEqual(project_harness({"Harness": prop}), "scaffold")
        with self.assertRaises(ValueError):
            project_harness({"Harness": {"type": "checkbox"}})

    def test_notion_project_reload(self):
        notion = Notion("fake", "tasks")
        props = {"项目": {"type": "title", "title": rich("demo")},
                 "执行机器": {"type": "rich_text", "rich_text": rich("machine")},
                 "本机目录": {"type": "rich_text", "rich_text": rich(str(self.root))},
                 "Harness": {"type": "select", "select": None}}

        def request(method, path, body=None):
            if method == "GET":
                return {"properties": props}
            return {"results": [{"id": "project", "properties": props}], "has_more": False}

        notion.request = request
        for name in (None, "single", "review", "scaffold", "关闭"):
            props["Harness"]["select"] = {"name": name} if name else None
            self.assertEqual(notion.projects("src", "machine", by_id=True)["project"].get("harness"), name)
