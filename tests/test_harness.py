import json
from pathlib import Path
import unittest

from notion_agent.harness_runtime import trust
from notion_agent.prompt import protocol_for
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
            if verdict["review"] == "rejected":
                verdict.update(task_outcome="needs_attention", limitations="存在阻塞问题")
        run.update(exit_code=0, protocol_success=True, session_id="session-" + run["agent"],
                   answer="本轮反馈 " + run["agent"] + "\n@claude 不应转派\n" + json.dumps(verdict))

    async def scan(self, count=1):
        for _ in range(count):
            await Worker(self.config, self.notion, self.store, self.runner).scan()

    def status(self):
        return value(self.notion.p, "状态")

    async def test_three_agent_handoff_preserves_intermediate_reply_and_comment_cursor(self):
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        self.script.write_text(r"""from notion_agent.harness import on
@on("agy.completed")
def first(ctx):
    return ctx.run("Codex", "second") if ctx.round == 1 else ctx.wait("done")
@on("Codex.completed")
def second(ctx):
    assert not hasattr(ctx.result, "approved")
    return ctx.run("Claude Code", "third")
@on("Claude Code.completed")
def third(ctx):
    return ctx.run("agy", "fourth", outcome_label="  已核对  \n  数据 ")
""")
        trust(self.config, self.root)
        self.decisions = ["approved"]
        self.incoming("earlier note", "earlier")
        await self.scan(2)
        self.restart()
        self.incoming("later note", "later")
        await self.scan(2)
        runs = self.store.all()
        self.assertEqual(runs[1]["harness"]["stage_outcome"], "完成")
        self.assertEqual(runs[2]["harness"]["stage_outcome"], "已核对 数据")
        prompt = self.prompts[3]
        self.assertEqual(prompt.count("本轮反馈 Codex"), 1)
        self.assertEqual(prompt.count("本轮反馈 Claude Code"), 1)
        self.assertNotIn("earlier note", prompt)
        self.assertIn("later note", prompt)
        self.incoming("@agy continue")
        await self.scan()
        self.assertNotIn("earlier note", self.prompts[-1])
        self.assertNotIn("later note", self.prompts[-1])

    async def test_manual_retry_restores_failed_first_turn_plugin_instructions(self):
        await self.check_retry_rules("", "session rules")

    async def test_manual_retry_prefers_explicit_plugin_instructions(self):
        await self.check_retry_rules("retry rules", "retry rules")

    async def check_retry_rules(self, retry_rules, expected):
        self.script.write_text(f"""from notion_agent.harness import on
@on("comment.received")
def retry(ctx):
    return ctx.manual(system_prompt={retry_rules!r})

@on("issue.created")
def first(ctx):
    return ctx.run("agy", "start", system_prompt="session rules")
""")
        trust(self.config, self.root)

        async def interrupted(config, run, store):
            run.update(exit_code=1, protocol_success=False, session_id="session-agy", answer="")

        await Worker(self.config, self.notion, self.store, interrupted).scan()
        self.restart()
        self.incoming("@agy retry")
        await self.scan()
        retry = self.store.latest("page-1")
        self.assertTrue(retry["restore_instructions"])
        self.assertEqual((Path(retry["run_dir"]) / "harness-instructions.txt").read_text(), expected)

    async def test_project_example_routes_only_development_to_review(self):
        example = Path(__file__).resolve().parents[1] / "examples/harness/README.md"
        self.script.write_text(example.read_text().split("```python", 1)[1].split("```", 1)[0])
        trust(self.config, self.root)
        self.notion.p["properties"]["类型"]["select"]["name"] = "写文档"
        await self.scan(2)
        direct, = self.store.all()
        self.assertEqual(direct["snapshot"]["kind"], "写文档")
        self.assertEqual(direct["actions"], [])
        self.assertEqual(self.status(), "待我验收")

        self.notion.p["properties"]["类型"]["select"]["name"] = "开发"
        self.notion.update("page-1", status="待办")
        self.decisions = ["approved"]
        await self.scan(3)
        self.assertEqual([r["agent"] for r in self.store.all()], ["agy", "agy", "Codex"])
        self.assertEqual(self.status(), "待我验收")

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
        for run, prompt in zip(runs, self.prompts):
            self.assertNotIn("task_outcome", prompt)
            self.assertNotIn('"review"', protocol_for(run))
            folder = Path(run["run_dir"])
            if run.get("resume_session_id"):
                self.assertFalse((folder / "protocol.txt").exists())
                self.assertFalse((folder / "harness-instructions.txt").exists())
            else:
                self.assertIn('"review":"approved"', (folder / "harness-instructions.txt").read_text())
            self.assertNotIn('"review":"approved"', prompt)
            if run.get("automatic"):
                assignment = run["automatic"]["task"]
                self.assertEqual(prompt.count(assignment), 1)
                self.assertLess(prompt.index(assignment), prompt.index("发起方本轮回复"))
        self.assertEqual(runs[1]["verdict"]["task_outcome"], "needs_attention")
        self.assertEqual(runs[1]["target_status"], "执行中")
        self.assertEqual(runs[1]["harness"]["stage_outcome"], "退回")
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
        self.assertEqual(self.store.all()[-1]["harness"]["next_action"], "block")
        self.assertIn("已审查 3 轮", value(self.notion.p, "运行摘要"))

    async def test_review_needs_human_decision(self):
        await self.scan()
        self.outcome = "needs_attention"
        await self.scan(2)
        self.assertEqual(len(self.prompts), 2)
        self.assertEqual(self.status(), "需处理")
        self.assertEqual(self.store.all()[-1]["harness"]["next_action"], "block")
        self.assertIn("审查需要人工确认", value(self.notion.p, "运行摘要"))

    async def test_custom_wait_overrides_attention_and_manual_stays_single(self):
        self.script.write_text('''from notion_agent.harness import on
@on("agy.completed")
def finish(ctx):
    assert ctx.result.verdict == dict(task_outcome="needs_attention", tests="ok", limitations="", extra=[1])
    return ctx.wait("人工验收")
''')
        trust(self.config, self.root)

        async def result(config, run, store):
            verdict = dict(task_outcome="needs_attention", tests="ok", limitations="", extra=[1])
            run.update(exit_code=0, protocol_success=True, session_id="session-agy",
                       answer=json.dumps(dict(type="notion_progress", percent=50, stage="处理中")) + "\n" + json.dumps(verdict))

        await Worker(self.config, self.notion, self.store, result).scan()
        self.assertEqual(self.status(), "待我验收")
        self.assertEqual(self.store.all()[0]["harness"]["next_action"], "wait")
        self.incoming("@agy 再确认")
        self.outcome = "needs_attention"
        await self.scan(2)
        self.assertEqual(len(self.store.all()), 2)
        manual = self.store.all()[-1]
        self.assertEqual(manual["target_status"], "需处理")
        self.assertEqual(manual["harness"]["next_action"], "needs_attention")

    async def test_invalid_or_failed_runs_never_reach_completion_handler(self):
        self.script.write_text('''from notion_agent.harness import on
@on("agy.completed")
def unsafe(ctx):
    return ctx.run("Codex", "不应执行")
''')
        trust(self.config, self.root)
        for index, changes in enumerate((
            dict(exit_code=1), dict(protocol_success=False), dict(error="执行超时，进程组已停止"),
            dict(resume_session_id="other-session"), dict(answer="缺少验收声明"),
            dict(answer='{"task_outcome":"needs_attention","tests":"","limitations":""}'),
        )):
            with self.subTest(changes=changes):
                self.notion.p = fixtures.page(agent="agy")
                self.notion.p["id"] = f"invalid-{index}"

                async def broken(config, run, store):
                    await self.runner(config, run, store)
                    run.update(changes)

                await Worker(self.config, self.notion, self.store, broken).scan()
                run = self.store.latest(self.notion.p["id"])
                self.assertEqual(run["actions"], [])
                self.assertEqual(run["harness"]["counts"], {})
                self.assertEqual(self.status(), "需处理")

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

    async def test_custom_session_rules_follow_target_agent_and_survive_restart(self):
        self.script.write_text("""from notion_agent.harness import on

@on("issue.created")
def start(ctx):
    return ctx.run("agy", "first task", system_prompt="author rules")

@on("agy.completed")
def handoff(ctx):
    assert "system_prompt" not in ctx.state
    return ctx.run("Codex", "check it", system_prompt="independent rules")

@on("Codex.completed")
def done(ctx):
    return ctx.wait("ok")

@on("comment.received")
def retry(ctx):
    return ctx.manual(system_prompt="new rules")
""")
        trust(self.config, self.root)
        await self.scan()
        self.restart()
        await self.scan()
        self.incoming("@agy continue")
        await self.scan()
        first, second, third = self.store.all()
        for run, rules in ((first, "author rules"), (second, "independent rules")):
            directory = Path(run["run_dir"])
            self.assertEqual((directory / "harness-instructions.txt").read_text(), rules)
            self.assertNotIn(rules, (directory / "prompt.txt").read_text())
        self.assertEqual(third["resume_session_id"], first["session_id"])
        self.assertFalse((Path(third["run_dir"]) / "harness-instructions.txt").exists())
        self.assertNotIn("new rules", prompt_for(third))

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

    async def test_single_requires_valid_verdict_before_delegation(self):
        self.project_settings.pop("harness")
        for index, declaration in enumerate((
            "",
            '{"task_outcome":"ready_for_review","tests":"","limitations":""}',
            '{"task_outcome":"needs_attention","tests":"通过"}',
        )):
            with self.subTest(declaration=declaration):
                self.notion.p = fixtures.page(agent="agy")
                self.notion.p["id"] = f"single-{index}"

                async def unverified(config, run, store):
                    run.update(exit_code=0, protocol_success=True, session_id="session-agy",
                               answer="本轮反馈\n@codex 请审查\n" + declaration)

                await Worker(self.config, self.notion, self.store, unverified).scan()
                self.assertEqual(self.status(), "需处理")
                await self.scan()
                runs = self.store.history(self.notion.p["id"])
                self.assertEqual(runs[0]["actions"], [])
                self.assertEqual(len(runs), 1)
                self.assertEqual(self.status(), "需处理")

    async def test_single_preserves_delegation(self):
        self.project_settings["harness"] = "single"
        self.config.agents["Claude Code"]["command"] = "/usr/bin/true"
        await self.scan(2)
        self.assertIn("本卡允许 Agent 转派", self.prompts[0])
        first, second = self.store.all()
        self.assertEqual(first["actions"][0]["agent"], "Claude Code")
        self.assertEqual(second["agent"], "Claude Code")
        self.assertEqual(self.status(), "待我验收")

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
