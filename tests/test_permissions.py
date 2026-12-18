import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from notion_agent import agy, cli
from notion_agent.config import initial, load, save
from notion_agent.notion import value
from notion_agent.permissions import resolve_permission_policy
from notion_agent.runners import command, execute, live_command
from notion_agent.store import Store
from notion_agent.worker import Worker
from tests.test_worker import FakeNotion, page


class PermissionPolicyUnitTests(unittest.TestCase):
    def test_legacy_configs_preserve_existing_behavior_without_silent_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            data = initial()
            data["agents"]["Codex"]["command"] = "/usr/bin/true"
            data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
            data["agents"]["agy"] = {
                "command": "/usr/bin/true",
                "permissions": {"deny": ["command(git push)"]},
            }
            save(data, path)
            config = load(path)
            self.assertEqual(config.permissions, {})

            codex_pol = resolve_permission_policy("Codex", config.agents["Codex"], config.permissions)
            self.assertEqual(codex_pol["profile"], "legacy_args")
            self.assertEqual(codex_pol["profile_source"], "legacy_args")
            self.assertEqual(codex_pol["tool_approval"], "unmanaged")
            self.assertEqual(codex_pol["tool_approval_source"], "legacy_args")

            # Custom Codex with --dangerously-bypass-approvals-and-sandbox reports unmanaged (never misleadingly deny).
            custom_bypass = resolve_permission_policy(
                "Codex",
                {
                    "args": ["--dangerously-bypass-approvals-and-sandbox"],
                    "permissions": {"profile": "custom"},
                },
            )
            self.assertEqual(custom_bypass["profile"], "custom")
            self.assertEqual(custom_bypass["tool_approval"], "unmanaged")
            self.assertEqual(custom_bypass["tool_approval_source"], "custom")
            self.assertNotIn(
                "-c",
                command(
                    "Codex",
                    {"command": "/usr/bin/true", "args": ["--dangerously-bypass-approvals-and-sandbox"]},
                    Path(directory),
                    policy=custom_bypass,
                ),
            )

            claude_pol = resolve_permission_policy("Claude Code", config.agents["Claude Code"], config.permissions)
            self.assertEqual(claude_pol["profile"], "legacy_args")
            self.assertEqual(claude_pol["tool_approval"], "not_applicable")

            # agy defaults to restricted workspace_write and keeps legacy allow/ask/deny rules.
            agy_pol = resolve_permission_policy("agy", config.agents["agy"], config.permissions)
            self.assertEqual(agy_pol["profile"], "workspace_write")
            self.assertEqual(agy_pol["profile_source"], "default")
            self.assertEqual(agy_pol["tool_approval"], "deny")
            self.assertEqual(agy_pol["rules"], {"deny": ["command(git push)"]})

            root = Path(directory)
            self.assertEqual(
                command("Codex", config.agents["Codex"], root, policy=codex_pol)[:4],
                ["/usr/bin/true", "exec", "--sandbox", "workspace-write"],
            )
            self.assertEqual(
                command("Claude Code", config.agents["Claude Code"], root, policy=claude_pol)[:4],
                ["/usr/bin/true", "--print", "--permission-mode", "dontAsk"],
            )
            agy_cmd = agy.command(config.agents["agy"], None, policy=agy_pol)
            self.assertEqual(agy_cmd[:4], ["/usr/bin/true", "--mode", "auto", "--sandbox"])
            self.assertEqual(
                json.loads(agy_cmd[agy_cmd.index("--settings") + 1]),
                {
                    "enableTerminalSandbox": True,
                    "allowNonWorkspaceAccess": False,
                    "toolPermission": "proceed-in-sandbox",
                    "permissions": {"deny": ["command(git push)"]},
                },
            )
            self.assertEqual(agy.acp_command(config.agents["agy"], policy=agy_pol)[-2:], ["acp", "--sandbox"])

    def test_global_and_agent_inheritance_and_compiled_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "config.toml"
            data = initial()
            data["permissions"] = {"profile": "full_access"}
            data["agents"]["Codex"] = {"command": "/usr/bin/true", "args": ["--model", "o4"]}
            data["agents"]["Claude Code"] = {"command": "/usr/bin/true", "args": ["--model", "sonnet"]}
            data["agents"]["agy"] = {
                "command": "/usr/bin/true",
            }
            save(data, path)
            config = load(path)

            codex_pol = resolve_permission_policy("Codex", config.agents["Codex"], config.permissions)
            self.assertEqual(codex_pol["profile"], "full_access")
            self.assertEqual(codex_pol["profile_source"], "global")
            self.assertEqual(codex_pol["tool_approval"], "deny")
            self.assertEqual(codex_pol["tool_approval_source"], "default")
            self.assertEqual(
                command("Codex", config.agents["Codex"], root, policy=codex_pol)[:8],
                ["/usr/bin/true", "exec", "--sandbox", "danger-full-access",
                 "-c", 'approval_policy="never"', "--model", "o4"],
            )
            self.assertEqual(
                live_command("Codex", config.agents["Codex"], root, None, False, policy=codex_pol),
                ["/usr/bin/true", "app-server", "--listen", "stdio://",
                 "-c", 'sandbox_mode="danger-full-access"',
                 "-c", 'approval_policy="never"',
                 "-c", 'model="o4"'],
            )

            claude_pol = resolve_permission_policy("Claude Code", config.agents["Claude Code"], config.permissions)
            self.assertEqual(claude_pol["profile"], "full_access")
            self.assertEqual(claude_pol["profile_source"], "global")
            self.assertEqual(claude_pol["tool_approval"], "not_applicable")
            self.assertEqual(
                command("Claude Code", config.agents["Claude Code"], root, policy=claude_pol)[:5],
                ["/usr/bin/true", "--print", "--dangerously-skip-permissions", "--model", "sonnet"],
            )
            self.assertIn(
                "--dangerously-skip-permissions",
                live_command("Claude Code", config.agents["Claude Code"], root, None, False, policy=claude_pol),
            )

            agy_pol = resolve_permission_policy("agy", config.agents["agy"], config.permissions)
            self.assertEqual(agy_pol["profile"], "full_access")
            self.assertEqual(agy_pol["profile_source"], "global")
            self.assertEqual(agy_pol["tool_approval"], "auto_approve")
            self.assertNotIn("rules", agy_pol)
            agy_cmd = agy.command(config.agents["agy"], "sess-9", policy=agy_pol)
            self.assertEqual(agy_cmd[:2], ["/usr/bin/true", "--dangerously-skip-permissions"])
            self.assertNotIn("--sandbox", agy_cmd)
            self.assertNotIn("--mode", agy_cmd)
            self.assertEqual(agy_cmd[-2:], ["--conversation", "sess-9"])
            self.assertEqual(
                json.loads(agy_cmd[agy_cmd.index("--settings") + 1]),
                {
                    "enableTerminalSandbox": False,
                    "allowNonWorkspaceAccess": True,
                    "toolPermission": "always-proceed",
                },
            )
            acp = agy.acp_command(config.agents["agy"], policy=agy_pol)
            self.assertEqual(acp[-2:], ["acp", "--dangerously-skip-permissions"])
            self.assertNotIn("--sandbox", acp)

            # Agent override takes precedence over global profile and can attach deny rules under workspace_write.
            data["agents"]["agy"]["permissions"] = {
                "profile": "workspace_write",
                "tool_approval": "deny",
                "deny": ["command(git push)"],
            }
            save(data, path)
            config2 = load(path)
            agy_override = resolve_permission_policy("agy", config2.agents["agy"], config2.permissions)
            self.assertEqual(agy_override["profile"], "workspace_write")
            self.assertEqual(agy_override["profile_source"], "agent")
            self.assertEqual(agy_override["tool_approval"], "deny")
            self.assertEqual(agy_override["tool_approval_source"], "agent")
            self.assertEqual(agy_override["rules"], {"deny": ["command(git push)"]})

    def test_capability_boundaries_reject_unsupported_combinations(self):
        # Claude Code rejects workspace_write and read_only (cannot fake sandbox isolation).
        for bad_profile in ("workspace_write", "read_only"):
            with self.assertRaisesRegex(ValueError, "Claude Code 不支持权限档位"):
                resolve_permission_policy("Claude Code", {"permissions": {"profile": bad_profile}})
            with self.assertRaisesRegex(ValueError, "Claude Code 不支持权限档位"):
                resolve_permission_policy("Claude Code", {}, {"profile": bad_profile})

        # Claude Code can opt out of global workspace_write via profile = "custom".
        custom_claude = resolve_permission_policy(
            "Claude Code",
            {"args": ["--permission-mode", "dontAsk"], "permissions": {"profile": "custom"}},
            {"profile": "workspace_write"},
        )
        self.assertEqual(custom_claude["profile"], "custom")
        self.assertEqual(custom_claude["profile_source"], "agent")

        # Claude Code rejects explicit tool_approval, global auto_approve, and allow/ask/deny rules.
        with self.assertRaisesRegex(ValueError, "不支持 tool_approval"):
            resolve_permission_policy("Claude Code", {"permissions": {"tool_approval": "auto_approve"}})
        with self.assertRaisesRegex(ValueError, "不支持全局"):
            resolve_permission_policy("Claude Code", {}, {"tool_approval": "auto_approve"})
        with self.assertRaisesRegex(ValueError, "不支持 deny 规则数组"):
            resolve_permission_policy("Claude Code", {"permissions": {"deny": ["Bash"]}})

        # agy rejects read_only and custom, rejects contradictory profile/tool_approval pairs,
        # and rejects removed dangerously_skip_permissions field.
        for bad_profile in ("read_only", "custom"):
            with self.assertRaisesRegex(ValueError, "agy 不支持权限档位"):
                resolve_permission_policy("agy", {"permissions": {"profile": bad_profile}})
        with self.assertRaisesRegex(ValueError, "full_access 档位下不支持 tool_approval"):
            resolve_permission_policy("agy", {"permissions": {"profile": "full_access", "tool_approval": "deny"}})
        with self.assertRaisesRegex(ValueError, "full_access 档位下不支持 tool_approval"):
            resolve_permission_policy("agy", {"permissions": {"profile": "full_access"}}, {"tool_approval": "deny"})
        with self.assertRaisesRegex(ValueError, "workspace_write 档位下不支持 tool_approval"):
            resolve_permission_policy("agy", {"permissions": {"profile": "workspace_write", "tool_approval": "auto_approve"}})
        with self.assertRaisesRegex(ValueError, "workspace_write 档位下不支持 tool_approval"):
            resolve_permission_policy("agy", {}, {"tool_approval": "auto_approve"})
        # agy full_access rejects ask/deny rules until precedence under --dangerously-skip-permissions is verified.
        for rule_kind in ("deny", "ask"):
            with self.assertRaisesRegex(ValueError, "ask/deny"):
                resolve_permission_policy(
                    "agy",
                    {"permissions": {"profile": "full_access", rule_kind: ["command(git push)"]}},
                )
            with self.assertRaisesRegex(ValueError, "ask/deny"):
                resolve_permission_policy(
                    "agy",
                    {"permissions": {rule_kind: ["command(git push)"]}},
                    {"profile": "full_access"},
                )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            data = initial()
            data["agents"]["Codex"]["command"] = "/usr/bin/true"
            data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
            data["agents"]["agy"] = {"command": "/usr/bin/true", "dangerously_skip_permissions": True}
            save(data, path)
            with self.assertRaisesRegex(ValueError, "dangerously_skip_permissions"):
                load(path)

        # Codex rejects tool_approval=auto_approve across all profiles, rejects explicit tool_approval on custom,
        # and rejects rule lists.
        for codex_profile in ("read_only", "workspace_write", "full_access", "custom"):
            with self.assertRaisesRegex(ValueError, "Codex 不支持 tool_approval"):
                resolve_permission_policy(
                    "Codex",
                    {"permissions": {"profile": codex_profile, "tool_approval": "auto_approve"}},
                )
        with self.assertRaisesRegex(ValueError, "custom 模式下由自定义 args 自行管理权限"):
            resolve_permission_policy(
                "Codex",
                {"permissions": {"profile": "custom", "tool_approval": "deny"}},
            )
        with self.assertRaisesRegex(ValueError, "Codex 不支持 tool_approval"):
            resolve_permission_policy("Codex", {}, {"tool_approval": "auto_approve"})
        with self.assertRaisesRegex(ValueError, "不支持 allow 规则数组"):
            resolve_permission_policy("Codex", {"permissions": {"allow": ["cmd"]}})

        # Global [permissions] rejects rule arrays and custom profile.
        with self.assertRaisesRegex(ValueError, "全局 \\[permissions\\] 不支持 allow/ask/deny"):
            resolve_permission_policy("agy", {}, {"deny": ["command(rm)"]})
        with self.assertRaisesRegex(ValueError, "全局 \\[permissions\\]\\.profile"):
            resolve_permission_policy("Codex", {}, {"profile": "custom"})

    def test_conflict_detection_catches_all_codex_and_claude_permission_flags(self):
        codex_bad_cases = (
            ["--sandbox", "workspace-write"],
            ["-s", "read-only"],
            ["--sandbox=danger-full-access"],
            ["-s=workspace-write"],
            ["-sdanger-full-access"],
            ["-sread-only"],
            ["--ask-for-approval", "on-request"],
            ["--ask-for-approval=never"],
            ["-a", "never"],
            ["-a=on-request"],
            ["-aon-request"],
            ["--dangerously-bypass-approvals-and-sandbox"],
            ["--approve-for-me"],
            ["--full-auto"],
            ["-c", 'sandbox_mode="workspace-write"'],
            ["--config", 'approval_policy="never"'],
            ["-c=sandbox_mode=read-only"],
            ["-csandbox_mode=danger-full-access"],
            ["--config=sandbox_workspace_write.network_access=true"],
            ["-c", "permissions.extra=true"],
            ["--config=profile=work"],
            ["-p", "work"],
            ["--profile=trusted"],
            ["-pwork"],
            ["--add-dir", "/tmp/extra"],
            ["--add-dir=/tmp/extra"],
            ["--cd", "/tmp"],
            ["--cd=/tmp"],
            ["-C", "/tmp"],
            ["-C=/tmp"],
            ["-C/tmp"],
            ["--worktree"],
        )
        for bad_args in codex_bad_cases:
            with self.subTest(agent="Codex", args=bad_args):
                with self.assertRaisesRegex(ValueError, "冲突"):
                    resolve_permission_policy(
                        "Codex",
                        {"args": bad_args, "permissions": {"profile": "full_access"}},
                    )

        # Non-permission Codex args do NOT conflict.
        ok_codex = resolve_permission_policy(
            "Codex",
            {
                "args": ["--model", "gpt-5", "-c", "model_reasoning_effort=\"high\""],
                "disable_memory_args": ["--disable", "plugins", "-c", "mcp_servers.hindsight.enabled=false"],
                "permissions": {"profile": "workspace_write"},
            },
        )
        self.assertEqual(ok_codex["profile"], "workspace_write")

        # Conflicting flag hidden in disable_memory_args is also caught.
        with self.assertRaisesRegex(ValueError, "disable_memory_args.*冲突"):
            resolve_permission_policy(
                "Codex",
                {
                    "disable_memory_args": ["-c", 'sandbox_mode="danger-full-access"'],
                    "permissions": {"profile": "workspace_write"},
                },
            )

        claude_bad_cases = (
            ["--permission-mode", "dontAsk"],
            ["--permission-mode=plan"],
            ["--dangerously-skip-permissions"],
            ["--allow-dangerously-skip-permissions"],
            ["--permission-prompts", "none"],
            ["--permission-prompts=host"],
            ["--restricted"],
            ["--add-dir", "/tmp/extra"],
            ["--add-dir=/tmp/extra"],
            ["--worktree"],
            ["--worktree=feat"],
            ["-w"],
            ["-wfeat"],
        )
        for bad_args in claude_bad_cases:
            with self.subTest(agent="Claude Code", args=bad_args):
                with self.assertRaisesRegex(ValueError, "冲突"):
                    resolve_permission_policy(
                        "Claude Code",
                        {"args": bad_args, "permissions": {"profile": "full_access"}},
                    )

    def test_doctor_reports_permission_intent_generated_args_and_caveat(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            data = initial()
            data["agents"]["Codex"]["command"] = "/usr/bin/true"
            data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
            data["agents"]["agy"] = {
                "command": "/usr/bin/true",
                "permissions": {"profile": "full_access"},
            }
            save(data, path)
            store = Store(Path(directory) / ".state")
            self.addCleanup(store.db.close)
            with (
                patch("notion_agent.cli.Notion", autospec=True) as notion_cls,
                patch("notion_agent.cli.Store", return_value=store),
                patch.dict(os.environ, {"NOTION_TOKEN": "fake"}),
                redirect_stdout(io.StringIO()) as output,
            ):
                notion_cls.return_value.parent_property = None
                cli.run(cli.parser().parse_args(["--config", str(path), "doctor"]))
            text = output.getvalue()
            self.assertIn("Codex 权限策略：配置意图 profile=legacy_args（旧版 args 兼容），工具审批 tool_approval=unmanaged", text)
            self.assertIn("Claude Code 权限策略：配置意图 profile=legacy_args", text)
            self.assertIn("agy 权限策略：配置意图 profile=full_access（Agent 配置），工具审批 tool_approval=auto_approve", text)
            self.assertIn("acp=--dangerously-skip-permissions", text)
            self.assertIn("one-shot=--dangerously-skip-permissions", text)
            self.assertIn("实际权限仍受各 CLI 版本及本机外部配置影响", text)


class PermissionRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_snapshot_pins_policy_and_followup_re_resolves_from_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock_agy = root / "mock-agy"
            mock_agy.write_text("""#!/usr/bin/env python3
import json, sys

args = sys.argv[1:]
settings = json.loads(args[args.index("--settings") + 1])
mode_label = "FULL" if "--dangerously-skip-permissions" in args else "SANDBOX"
if mode_label == "FULL":
    assert settings["enableTerminalSandbox"] is False
    assert settings["allowNonWorkspaceAccess"] is True
    assert settings["toolPermission"] == "always-proceed"
else:
    assert "--sandbox" in args and "--mode" in args
    assert settings["enableTerminalSandbox"] is True
    assert settings["allowNonWorkspaceAccess"] is False
    assert settings["toolPermission"] == "proceed-in-sandbox"
sid = "agy-pin-session"
verdict = {"task_outcome": "ready_for_review", "tests": "ok", "limitations": ""}
print(json.dumps({"event": "init", "conversation_id": sid}))
print(json.dumps({"event": "result", "result": {
    "status": "SUCCESS", "conversation_id": sid,
    "response": f"MODE={mode_label}\\n" + json.dumps(verdict),
}}))
""")
            mock_agy.chmod(0o700)

            cfg_path = root / "config.toml"
            data = initial()
            data.update(machine_id="test-machine", state_dir=str(root / "state"), comments=False)
            data["agents"]["Codex"]["command"] = "/usr/bin/true"
            data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
            data["agents"]["agy"] = {
                "command": str(mock_agy),
                "permissions": {"profile": "full_access"},
            }
            data["projects"] = {"demo": {"path": str(root)}}
            save(data, cfg_path)
            config = load(cfg_path)
            store = Store(config.state_dir)
            self.addCleanup(store.db.close)

            card = page(agent="agy")
            notion = FakeNotion(card)
            worker = Worker(config, notion, store)
            await worker.scan()

            first_run = store.all()[0]
            self.assertEqual(value(notion.p, "状态"), "待我验收")
            self.assertEqual(first_run["permission_policy"]["profile"], "full_access")
            self.assertIn("MODE=FULL", first_run["answer"])
            snap = json.loads((Path(first_run["run_dir"]) / "snapshot.json").read_text())
            self.assertEqual(snap["permission_policy"]["profile"], "full_access")

            # Verify execute() honors a pinned run["permission_policy"] even if config changes mid-run.
            config.agents["agy"]["permissions"] = {"profile": "workspace_write"}
            pinned_dir = root / "pinned-run"
            pinned_dir.mkdir()
            (pinned_dir / "prompt.txt").write_text("check pinned")
            pinned_store = Store(root / "pinned-state")
            self.addCleanup(pinned_store.db.close)
            pinned_run = {
                "id": "pinned-1",
                "page_id": "page-1",
                "phase": "claimed",
                "agent": "agy",
                "agent_settings": config.agents["agy"],
                "workspace": str(root),
                "run_dir": str(pinned_dir),
                "snapshot": {},
                "permission_policy": first_run["permission_policy"],
            }
            await execute(config, pinned_run, pinned_store)
            self.assertIn("MODE=FULL", pinned_run["answer"])

            # A new follow-up turn re-resolves from current config (workspace_write) and snapshots it.
            notion.incoming_comments = [{
                "id": "c-followup",
                "discussion_id": "d-1",
                "created_time": "2099-01-01T00:00:00Z",
                "created_by": {"id": "user-1", "type": "person"},
                "rich_text": [{"plain_text": "@agy 按新配置继续"}],
            }]
            await worker.scan()
            followup_run = [r for r in store.all() if r["id"] != first_run["id"]][0]
            self.assertEqual(followup_run["permission_policy"]["profile"], "workspace_write")
            self.assertIn("MODE=SANDBOX", followup_run["answer"])

    async def test_codex_oneshot_and_live_paths_enforce_consistent_sandbox_and_approval_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock_codex = root / "mock-codex"
            mock_codex.write_text("""#!/usr/bin/env python3
import json, sys

args = sys.argv[1:]
if args[0] == "exec":
    assert args[1:5] == ["--sandbox", "workspace-write", "-c", 'approval_policy="never"'], args
    print(json.dumps({"type": "thread.started", "thread_id": "t-exec"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "EXEC_OK"}}))
    print(json.dumps({"type": "turn.completed"}))
elif args[0] == "app-server":
    assert '-c' in args and 'sandbox_mode="workspace-write"' in args and 'approval_policy="never"' in args, args
    for raw in sys.stdin:
        msg = json.loads(raw)
        method = msg.get("method")
        if method == "initialize":
            print(json.dumps({"id": msg["id"], "result": {}}), flush=True)
        elif method == "thread/start":
            assert msg["params"]["approvalPolicy"] == "never"
            print(json.dumps({"id": msg["id"], "result": {"thread": {"id": "t-live"}}}), flush=True)
        elif method == "turn/start":
            print(json.dumps({"id": msg["id"], "result": {"turn": {"id": "turn-1"}}}), flush=True)
            print(json.dumps({"id": "srv-1", "method": "item/commandExecution/requestApproval", "params": {}}), flush=True)
        elif msg.get("id") == "srv-1":
            assert msg["result"] == {"decision": "decline"}, msg
            print(json.dumps({
                "method": "item/completed",
                "params": {"threadId": "t-live", "turnId": "turn-1", "item": {"type": "agentMessage", "text": "LIVE_OK"}},
            }), flush=True)
            print(json.dumps({
                "method": "turn/completed",
                "params": {"threadId": "t-live", "turn": {"id": "turn-1", "status": "completed"}},
            }), flush=True)
            break
else:
    raise AssertionError(f"unexpected args: {args}")
""")
            mock_codex.chmod(0o700)

            cfg_path = root / "config.toml"
            data = initial()
            data.update(machine_id="test-machine", state_dir=str(root / "state"), comments=False)
            data["agents"]["Codex"] = {
                "command": str(mock_codex),
                "permissions": {"profile": "workspace_write"},
            }
            data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
            save(data, cfg_path)
            config = load(cfg_path)
            store = Store(config.state_dir)
            self.addCleanup(store.db.close)

            policy = resolve_permission_policy("Codex", config.agents["Codex"], config.permissions)
            self.assertEqual(policy["tool_approval"], "deny")

            # 1) One-shot exec path
            exec_dir = root / "run-exec"
            exec_dir.mkdir()
            (exec_dir / "prompt.txt").write_text("hi")
            exec_run = {
                "id": "codex-exec",
                "page_id": "page-1",
                "phase": "claimed",
                "agent": "Codex",
                "agent_settings": config.agents["Codex"],
                "workspace": str(root),
                "run_dir": str(exec_dir),
                "snapshot": {},
                "permission_policy": policy,
            }
            await execute(config, exec_run, store)
            self.assertTrue(exec_run["protocol_success"])
            self.assertEqual(exec_run["answer"], "EXEC_OK")

            # 2) Live app-server path
            live_dir = root / "run-live"
            live_dir.mkdir()
            (live_dir / "prompt.txt").write_text("hi")
            live_run = {
                "id": "codex-live",
                "page_id": "page-2",
                "phase": "claimed",
                "agent": "Codex",
                "agent_settings": config.agents["Codex"],
                "workspace": str(root),
                "run_dir": str(live_dir),
                "snapshot": {},
                "permission_policy": policy,
            }
            await execute(config, live_run, store, register_turn=lambda turn: None)
            self.assertTrue(live_run["protocol_success"])
            self.assertEqual(live_run["answer"], "LIVE_OK")
