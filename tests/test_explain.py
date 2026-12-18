import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from notion_agent.config import load, save
from notion_agent.explain import (
    fork_command,
    parse_share_url,
    prepare_explain,
    select_delivered_primary,
)
from notion_agent.store import Store, machine_lock

PAGE_UUID = "11111111-2222-4333-8444-555555555555"
PAGE_HEX = PAGE_UUID.replace("-", "")
BOARD_HEX = "aaaaaaaaaaaa4aaa8aaaaaaaaaaaaaaa"
REPO_ROOT = Path(__file__).resolve().parent.parent


def write_fake_cli(path: Path, capture_file: Path, exit_code: int = 0) -> Path:
    script = (
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"Path = __import__('pathlib').Path\n"
        f"Path({str(capture_file)!r}).write_text(json.dumps({{\n"
        "    'argv': sys.argv,\n"
        "    'cwd': os.getcwd(),\n"
        "    'env': {\n"
        "        'NOTION_TOKEN': os.environ.get('NOTION_TOKEN'),\n"
        "        'CODEX_THREAD_ID': os.environ.get('CODEX_THREAD_ID'),\n"
        "        'CLAUDECODE': os.environ.get('CLAUDECODE'),\n"
        "        'CLAUDE_CODE_SESSION_ID': os.environ.get('CLAUDE_CODE_SESSION_ID'),\n"
        "    },\n"
        "}))\n"
        f"sys.exit({exit_code})\n"
    )
    path.write_text(script)
    path.chmod(0o755)
    return path


def make_run(
    run_id: str,
    *,
    page_id: str = PAGE_UUID,
    agent: str = "Codex",
    phase: str = "complete",
    primary: bool | None = True,
    session_id: str | None = "sess-1",
    workspace: str = "/tmp",
    resolution: str | None = None,
    command: str | None = None,
) -> dict:
    run = {
        "id": run_id,
        "page_id": page_id,
        "phase": phase,
        "agent": agent,
        "workspace": workspace,
        "session_id": session_id,
        "snapshot": {"title": "测试任务", "project": "demo"},
        "project_settings": {"path": workspace},
    }
    if primary is not None:
        run["primary"] = primary
    if resolution is not None:
        run["resolution"] = resolution
    if command is not None:
        run["agent_settings"] = {"command": command}
    return run


class ShareUrlTests(unittest.TestCase):
    def test_valid_notion_share_urls(self):
        cases = [
            f"https://www.notion.so/myworkspace/Task-Title-{PAGE_HEX}?source=copy_link",
            f"https://www.notion.so/{PAGE_HEX}",
            f"https://www.notion.so/{PAGE_UUID}",
            f"https://notion.so/ws/%E9%80%9A%E8%BF%87-Notion-{PAGE_HEX}?pvs=4",
            f"https://team.notion.site/Task-Title-{PAGE_HEX}/",
            f"https://app.notion.com/p/{PAGE_HEX}",
            f"https://www.notion.so/myws/Board-{BOARD_HEX}?v=11111111111111111111111111111111&p={PAGE_HEX}&pm=s",
            f"https://www.notion.so/myws/Task-{PAGE_HEX}#99999999999999999999999999999999",
            f"  https://www.notion.so/{PAGE_HEX.upper()}  ",
            f"https://www.notion.so/ws/Task-{PAGE_UUID}?source=copy_link",
        ]
        for url in cases:
            with self.subTest(url=url):
                self.assertEqual(parse_share_url(url), PAGE_UUID)

    def test_invalid_share_urls_raise_clear_error(self):
        cases = [
            "",
            "   ",
            PAGE_HEX,
            PAGE_UUID,
            f"https://example.com/{PAGE_HEX}",
            f"https://evilnotion.so/{PAGE_HEX}",
            f"https://notion.so.evil.com/{PAGE_HEX}",
            f"ftp://www.notion.so/{PAGE_HEX}",
            "https://www.notion.so/",
            "https://www.notion.so/workspace/no-page-id",
            f"https://www.notion.so/a{PAGE_HEX}",
            f"https://www.notion.so/{BOARD_HEX}?p=not-valid&pm=s",
            f"https://www.notion.so/{BOARD_HEX}?p={PAGE_HEX}&p={BOARD_HEX}",
        ]
        for url in cases:
            with self.subTest(url=url):
                with self.assertRaisesRegex(ValueError, "无效的 Notion 任务分享链接"):
                    parse_share_url(url)


class ExplainSelectionAndForkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.project_dir = self.root / "project-repo"
        self.project_dir.mkdir()
        self.capture = self.root / "captured.json"
        self.codex_bin = write_fake_cli(self.root / "codex", self.capture)
        self.claude_bin = write_fake_cli(self.root / "claude", self.capture)
        self.config_path = self.root / "config.toml"
        save(
            {
                "machine_id": "test-machine",
                "data_source_id": "00000000-0000-0000-0000-000000000000",
                "state_dir": str(self.state_dir),
                "agents": {
                    "Codex": {
                        "command": str(self.codex_bin),
                        "args": ["--sandbox", "danger-full-access"],
                    },
                    "Claude Code": {
                        "command": str(self.claude_bin),
                        "args": ["--permission-mode", "dontAsk"],
                    },
                },
                "projects": {},
            },
            self.config_path,
        )
        self.config = load(self.config_path)

    def tearDown(self):
        self.tmp.cleanup()

    def make_store(self) -> Store:
        store = Store(self.state_dir)
        self.addCleanup(store.db.close)
        return store

    def test_selects_latest_delivered_primary_skipping_subsidiary_and_undelivered(self):
        runs = [
            make_run("r1", agent="Codex", phase="complete", primary=None, session_id="codex-1"),
            make_run("r2", agent="Claude Code", phase="complete", primary=False, session_id="claude-sub-1"),
            make_run("r3", agent="Codex", phase="complete", primary=True, session_id="codex-2"),
            make_run("r4", agent="Claude Code", phase="complete", primary=False, session_id="claude-sub-2"),
            make_run("r5a", agent="Codex", phase="claimed", primary=True, session_id=None),
            make_run("r5b", agent="Codex", phase="spawning", primary=True, session_id=None),
            make_run("r5", agent="Codex", phase="running", primary=True, session_id="codex-running"),
            make_run("r6", agent="Codex", phase="delivering", primary=True, session_id="codex-delivering"),
            make_run("r7", agent="Codex", phase="hold", primary=True, session_id="codex-hold"),
            make_run(
                "r8",
                agent="Codex",
                phase="complete",
                primary=True,
                session_id="codex-resolved",
                resolution="用户已确认原进程结束；人工处理 Notion 状态和本地结果",
            ),
        ]
        chosen = select_delivered_primary(runs)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["id"], "r3")
        self.assertEqual(chosen["session_id"], "codex-2")

    def test_fork_command_for_codex_and_claude_are_readonly(self):
        self.assertEqual(
            fork_command("Codex", "/bin/codex", "sess-codex", self.project_dir),
            ["/bin/codex", "fork", "--sandbox", "read-only", "--cd", str(self.project_dir), "sess-codex"],
        )
        self.assertEqual(
            fork_command("Claude Code", "/bin/claude", "sess-claude", self.project_dir),
            ["/bin/claude", "--resume", "sess-claude", "--fork-session", "--permission-mode", "plan"],
        )
        with self.assertRaisesRegex(ValueError, "暂不支持通过 explain 打开会话分支"):
            fork_command("agy", "/bin/agy", "sess-agy", self.project_dir)

    def test_prepare_explain_matches_unhyphenated_page_id_and_skips_subsidiary(self):
        store = self.make_store()
        store.put(make_run("r1", page_id=PAGE_HEX.upper(), agent="Codex", session_id="codex-1", workspace=str(self.project_dir)))
        store.put(make_run("r2", page_id=PAGE_UUID, agent="Claude Code", primary=False, session_id="claude-sub", workspace=str(self.project_dir)))
        store.put(make_run("r3", page_id=PAGE_UUID, agent="Codex", phase="delivering", primary=True, session_id="codex-undelivered", workspace=str(self.project_dir)))

        launch = prepare_explain(
            self.config,
            f"https://www.notion.so/ws/Board-{BOARD_HEX}?p={PAGE_HEX}&pm=s",
        )
        self.assertEqual(launch.agent, "Codex")
        self.assertEqual(launch.session_id, "codex-1")
        self.assertEqual(launch.workspace, self.project_dir.resolve())
        self.assertEqual(
            launch.argv,
            [str(self.codex_bin), "fork", "--sandbox", "read-only", "--cd", str(self.project_dir.resolve()), "codex-1"],
        )
        self.assertNotIn("danger-full-access", launch.argv)

    def test_cli_explain_launches_codex_fork_in_project_dir_and_sanitizes_env(self):
        store = self.make_store()
        store.put(make_run("r1", agent="Codex", session_id="codex-sess-42", workspace=str(self.project_dir)))

        env = os.environ.copy()
        env.update(
            {
                "NOTION_TOKEN": "secret-board-token",
                "CODEX_THREAD_ID": "caller-thread",
                "CLAUDECODE": "1",
                "CLAUDE_CODE_SESSION_ID": "caller-claude",
            }
        )
        # Explain must work even while the background worker holds the machine lock.
        with machine_lock(self.config):
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "notion_agent",
                    "--config",
                    str(self.config_path),
                    "explain",
                    f"https://www.notion.so/myws/Task-{PAGE_HEX}?source=copy_link",
                ],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        captured = json.loads(self.capture.read_text())
        self.assertEqual(
            captured["argv"],
            [str(self.codex_bin), "fork", "--sandbox", "read-only", "--cd", str(self.project_dir.resolve()), "codex-sess-42"],
        )
        self.assertEqual(Path(captured["cwd"]).resolve(), self.project_dir.resolve())
        self.assertEqual(
            captured["env"],
            {"NOTION_TOKEN": None, "CODEX_THREAD_ID": None, "CLAUDECODE": None, "CLAUDE_CODE_SESSION_ID": None},
        )

    def test_cli_explain_launches_claude_fork_in_readonly_plan_mode(self):
        store = self.make_store()
        store.put(make_run("r1", agent="Claude Code", session_id="claude-sess-7", workspace=str(self.project_dir)))
        store.put(make_run("r2", agent="Codex", primary=False, session_id="codex-sub", workspace=str(self.project_dir)))

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "notion_agent",
                "--config",
                str(self.config_path),
                "explain",
                f"https://app.notion.com/p/{PAGE_HEX}",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        captured = json.loads(self.capture.read_text())
        self.assertEqual(
            captured["argv"],
            [str(self.claude_bin), "--resume", "claude-sess-7", "--fork-session", "--permission-mode", "plan"],
        )
        self.assertEqual(Path(captured["cwd"]).resolve(), self.project_dir.resolve())
        self.assertNotIn("dontAsk", captured["argv"])

    def test_cli_explain_propagates_nonzero_child_exit_code(self):
        failing_cli = write_fake_cli(self.root / "codex-fail", self.capture, exit_code=2)
        store = self.make_store()
        store.put(make_run("r1", agent="Codex", session_id="codex-1", workspace=str(self.project_dir)))
        save(
            {
                "machine_id": "test-machine",
                "data_source_id": "00000000-0000-0000-0000-000000000000",
                "state_dir": str(self.state_dir),
                "agents": {"Codex": {"command": str(failing_cli)}},
                "projects": {},
            },
            self.config_path,
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "notion_agent",
                "--config",
                str(self.config_path),
                "explain",
                f"https://www.notion.so/{PAGE_HEX}",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 2)

    def test_error_messages_for_all_failure_cases(self):
        def run_cli(url: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, "-m", "notion_agent", "--config", str(self.config_path), "explain", url],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )

        # 1. Invalid URL
        res = run_cli("https://example.com/not-notion")
        self.assertEqual(res.returncode, 1)
        self.assertIn("无效的 Notion 任务分享链接", res.stderr)

        # 2. No local database / no records (and must not create runs.sqlite3)
        res = run_cli(f"https://www.notion.so/{PAGE_HEX}")
        self.assertEqual(res.returncode, 1)
        self.assertIn("本机没有该任务的交付记录", res.stderr)
        self.assertFalse((self.state_dir / "runs.sqlite3").exists())

        # 3. Only subsidiary / undelivered / resolved runs
        store = self.make_store()
        store.put(make_run("r-sub", agent="Claude Code", primary=False, session_id="s-sub", workspace=str(self.project_dir)))
        store.put(make_run("r-run", agent="Codex", primary=True, phase="delivering", session_id="s-run", workspace=str(self.project_dir)))
        store.put(
            make_run(
                "r-res",
                agent="Codex",
                primary=True,
                phase="complete",
                session_id="s-res",
                workspace=str(self.project_dir),
                resolution="手动解除",
            )
        )
        res = run_cli(f"https://www.notion.so/{PAGE_HEX}")
        self.assertEqual(res.returncode, 1)
        self.assertIn("本机没有该任务的已交付主 Agent 运行记录", res.stderr)

        # 4. Unsupported agent (agy)
        store.put(make_run("r-agy", agent="agy", primary=True, phase="complete", session_id="agy-1", workspace=str(self.project_dir)))
        res = run_cli(f"https://www.notion.so/{PAGE_HEX}")
        self.assertEqual(res.returncode, 1)
        self.assertIn("agy", res.stderr)
        self.assertIn("暂不支持通过 explain 打开会话分支", res.stderr)

        # 5. Missing / blank / malformed session ID on the latest delivered primary run (even if earlier run had one)
        store.put(make_run("r-ok", agent="Codex", primary=True, phase="complete", session_id="codex-old", workspace=str(self.project_dir)))
        for idx, bad_session in enumerate((None, "   ", "--last")):
            store.put(
                make_run(
                    f"r-no-sess-{idx}",
                    agent="Codex",
                    primary=True,
                    phase="complete",
                    session_id=bad_session,
                    workspace=str(self.project_dir),
                )
            )
            res = run_cli(f"https://www.notion.so/{PAGE_HEX}")
            self.assertEqual(res.returncode, 1)
            self.assertIn("缺少有效的会话 ID", res.stderr)

        # 6. Missing workspace directory
        missing_dir = self.root / "deleted-project"
        store.put(make_run("r-no-dir", agent="Codex", primary=True, phase="complete", session_id="codex-ok", workspace=str(missing_dir)))
        res = run_cli(f"https://www.notion.so/{PAGE_HEX}")
        self.assertEqual(res.returncode, 1)
        self.assertIn("项目目录不存在", res.stderr)

        # 7. Missing / non-executable CLI binary
        store.put(make_run("r-ok2", agent="Codex", primary=True, phase="complete", session_id="codex-ok", workspace=str(self.project_dir)))
        self.codex_bin.unlink()
        res = run_cli(f"https://www.notion.so/{PAGE_HEX}")
        self.assertEqual(res.returncode, 1)
        self.assertIn("Codex CLI 不存在或不可执行", res.stderr)

    def test_prepare_explain_follows_latest_delivered_assignee_after_handoff(self):
        store = self.make_store()
        store.put(make_run("r1", agent="Codex", primary=True, session_id="codex-1", workspace=str(self.project_dir)))
        store.put(make_run("r2", agent="Claude Code", primary=False, session_id="claude-1", workspace=str(self.project_dir)))
        launch_before = prepare_explain(self.config, f"https://www.notion.so/{PAGE_HEX}")
        self.assertEqual((launch_before.agent, launch_before.session_id), ("Codex", "codex-1"))

        store.put(make_run("r3", agent="Claude Code", primary=True, session_id="claude-1", workspace=str(self.project_dir)))
        launch_after = prepare_explain(self.config, f"https://www.notion.so/{PAGE_HEX}")
        self.assertEqual((launch_after.agent, launch_after.session_id), ("Claude Code", "claude-1"))


if __name__ == "__main__":
    unittest.main()
