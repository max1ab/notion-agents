import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from notion_agent import cli
from notion_agent.config import initial, load, save
from notion_agent.notion import value
from notion_agent.progress import (
    PROGRESS_FILENAME,
    ProgressTracker,
    RUN_ATTEMPT_ENV,
    RUN_DIR_ENV,
    RUN_ID_ENV,
    write_progress,
)
from notion_agent.runners import child_environment, ensure_cli_shim
from notion_agent.store import Store
from notion_agent.worker import Worker

from tests.test_worker import FakeNotion, page


class ProgressCliUnitTests(unittest.TestCase):
    def test_cli_progress_writes_atomically_without_config_or_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir = root / "run-1"
            run_dir.mkdir(mode=0o700)
            empty_cwd = root / "empty-project"
            empty_cwd.mkdir()
            # Shadow stdlib and package names inside cwd to verify -P isolation in shim.
            (empty_cwd / "json.py").write_text("raise RuntimeError('cwd json shadowed!')\n")
            fake_pkg = empty_cwd / "notion_agent"
            fake_pkg.mkdir()
            (fake_pkg / "__init__.py").write_text("raise RuntimeError('cwd package shadowed!')\n")

            bin_dir = ensure_cli_shim(root / "state")
            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
                RUN_DIR_ENV: str(run_dir),
                RUN_ID_ENV: "run-abc",
                RUN_ATTEMPT_ENV: "2",
            }
            result = subprocess.run(
                ["notion-agent", "progress", "35", "8", "检查代码"],
                cwd=empty_cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "")

            progress_path = run_dir / PROGRESS_FILENAME
            self.assertTrue(progress_path.is_file())
            self.assertEqual(stat.S_IMODE(progress_path.stat().st_mode), 0o600)
            self.assertEqual(list(run_dir.glob(".progress.*.tmp")), [])

            payload = json.loads(progress_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["type"], "notion_progress")
            self.assertEqual(payload["run_id"], "run-abc")
            self.assertEqual(payload["attempt"], 2)
            self.assertEqual(payload["percent"], 35)
            self.assertEqual(payload["remaining_minutes"], 8)
            self.assertEqual(payload["stage"], "检查代码")
            self.assertIsNotNone(datetime.fromisoformat(payload["reported_at"]).tzinfo)

    def test_cli_progress_supports_unknown_minutes_and_multiword_stage(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir = root / "run-2"
            run_dir.mkdir(mode=0o700)
            bin_dir = ensure_cli_shim(root / "state")
            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
                RUN_DIR_ENV: str(run_dir),
                RUN_ID_ENV: "run-null",
                RUN_ATTEMPT_ENV: "0",
            }
            for token in ("null", "-", "NONE", "unknown"):
                with self.subTest(token=token):
                    result = subprocess.run(
                        ["notion-agent", "progress", "0", token, "检查", "依赖", "与测试"],
                        cwd=root,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    payload = json.loads((run_dir / PROGRESS_FILENAME).read_text(encoding="utf-8"))
                    self.assertEqual(payload["percent"], 0)
                    self.assertIsNone(payload["remaining_minutes"])
                    self.assertEqual(payload["stage"], "检查 依赖 与测试")

    def test_cli_progress_rejects_invalid_inputs_without_clobbering_valid_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir = root / "run-3"
            run_dir.mkdir(mode=0o700)
            env = {
                RUN_DIR_ENV: str(run_dir),
                RUN_ID_ENV: "run-keep",
                RUN_ATTEMPT_ENV: "0",
            }
            write_progress(40, 6, "初始阶段", env=env)
            before = (run_dir / PROGRESS_FILENAME).read_text(encoding="utf-8")

            invalid_cases = (
                (["progress", "100", "5", "越界"], env),
                (["progress", "abc", "5", "非整数"], env),
                (["progress", "40", "0", "零分钟"], env),
                (["progress", "40", "1441", "超上限"], env),
                (["progress", "40", "5", "   "], env),
                (["progress", "40", "5", "缺环境"], {}),
                (["progress", "40", "5", "相对路径"], {RUN_DIR_ENV: "relative/dir", RUN_ID_ENV: "run-keep"}),
                (["progress", "40", "5", "非法重试次"], {**env, RUN_ATTEMPT_ENV: "-1"}),
            )
            for argv, test_env in invalid_cases:
                with self.subTest(argv=argv):
                    with patch.dict(os.environ, test_env, clear=True):
                        with self.assertRaises(SystemExit) as ctx:
                            cli.main(argv)
                        self.assertNotEqual(ctx.exception.code, 0)
            self.assertEqual((run_dir / PROGRESS_FILENAME).read_text(encoding="utf-8"), before)

    def test_write_progress_rejects_symlink_target_and_concurrent_writes_stay_valid(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir = root / "run-4"
            run_dir.mkdir(mode=0o700)
            outside = root / "outside.json"
            outside.write_text("keep")
            (run_dir / PROGRESS_FILENAME).symlink_to(outside)
            env = {RUN_DIR_ENV: str(run_dir), RUN_ID_ENV: "run-sym", RUN_ATTEMPT_ENV: "0"}
            with self.assertRaisesRegex(ValueError, "异常"):
                write_progress(20, 5, "拒绝符号链接", env=env)
            self.assertEqual(outside.read_text(), "keep")

            (run_dir / PROGRESS_FILENAME).unlink()
            errors = []

            def worker(idx):
                try:
                    for step in range(10):
                        write_progress((idx * 10 + step) % 99, 5, f"并发阶段 {idx}-{step}", env=env)
                except Exception as err:
                    errors.append(err)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            payload = json.loads((run_dir / PROGRESS_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(payload["run_id"], "run-sym")
            self.assertEqual(list(run_dir.glob(".progress.*.tmp")), [])

    def test_child_environment_scrubs_and_sets_progress_env_vars(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg_path = root / "config.toml"
            data = initial()
            data.update(machine_id="test-machine", state_dir=str(root / "state"))
            data["agents"]["Codex"]["command"] = "/usr/bin/true"
            data["agents"]["Claude Code"]["command"] = "/usr/bin/true"
            save(data, cfg_path)
            cfg = load(cfg_path)

            inherited = {
                RUN_DIR_ENV: "/stale/run",
                RUN_ID_ENV: "stale-id",
                RUN_ATTEMPT_ENV: "9",
                "NOTION_TOKEN": "secret-token",
            }
            with patch.dict(os.environ, inherited, clear=False):
                plain = child_environment(cfg, "Codex", cfg.agents["Codex"])
                for key in (RUN_DIR_ENV, RUN_ID_ENV, RUN_ATTEMPT_ENV, "NOTION_TOKEN"):
                    self.assertNotIn(key, plain)

                run_dir = root / "state" / "runs" / "run-123"
                run_dir.mkdir(parents=True)
                run_env = child_environment(
                    cfg,
                    "Codex",
                    cfg.agents["Codex"],
                    run={"id": "run-123", "run_dir": str(run_dir), "execution_retry_attempts": 1},
                )
                self.assertEqual(run_env[RUN_DIR_ENV], str(run_dir.resolve()))
                self.assertEqual(run_env[RUN_ID_ENV], "run-123")
                self.assertEqual(run_env[RUN_ATTEMPT_ENV], "1")
                self.assertNotIn("NOTION_TOKEN", run_env)
                first_path = run_env["PATH"].split(os.pathsep)[0]
                self.assertEqual(Path(first_path), (cfg.state_dir / "bin").resolve())
                self.assertTrue((Path(first_path) / "notion-agent").is_file())


class ProgressEndToEndTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project_a = self.root / "project-a"
        self.project_b = self.root / "project-b"
        self.project_a.mkdir()
        self.project_b.mkdir()
        self.cfg_path = self.root / "config.toml"
        data = initial()
        data.update(
            machine_id="test-machine",
            state_dir=str(self.root / "state"),
            comments=False,
            timeout_seconds=20,
        )
        data["agents"]["Codex"] = {"command": "/usr/bin/true", "live_steer": False}
        data["agents"]["Claude Code"] = {"command": "/usr/bin/true", "live_steer": False}
        data["agents"]["agy"] = {"command": "/usr/bin/true", "enabled": True, "live_steer": False}
        data["agents"]["pi"] = {"command": "/usr/bin/true", "enabled": True}
        data["projects"] = {
            "demo": {"path": str(self.project_a)},
            "demo2": {"path": str(self.project_b)},
        }
        save(data, self.cfg_path)
        self.config = load(self.cfg_path)
        self.store = Store(self.config.state_dir)
        self.addCleanup(self.store.db.close)

    def _write_script(self, name: str, body: str) -> str:
        path = self.root / name
        path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        path.chmod(0o700)
        return str(path)

    async def test_all_four_executors_can_invoke_cli_progress_and_deliver(self):
        session_file = self.root / "pi-session.jsonl"
        verdict = json.dumps({"task_outcome": "ready_for_review", "tests": "ok", "limitations": ""})

        scripts = {
            "Codex": self._write_script(
                "mock-codex.py",
                f"""
import json, os, subprocess, sys
assert "NOTION_TOKEN" not in os.environ
sys.stdin.read()
subprocess.run(["notion-agent", "progress", "35", "8", "Codex 检查代码"], check=True)
print(json.dumps({{"type": "thread.started", "thread_id": "codex-sess"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "Codex 完成\\n" + {verdict!r}}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
            ),
            "Claude Code": self._write_script(
                "mock-claude.py",
                f"""
import json, os, subprocess, sys
assert "NOTION_TOKEN" not in os.environ
sys.stdin.read()
subprocess.run(["notion-agent", "progress", "45", "6", "Claude 检查代码"], check=True)
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "claude-sess"}}))
print(json.dumps({{"type": "result", "subtype": "success", "session_id": "claude-sess", "result": "Claude 完成\\n" + {verdict!r}}}))
""",
            ),
            "agy": self._write_script(
                "mock-agy.py",
                f"""
import json, os, subprocess, sys
assert "NOTION_TOKEN" not in os.environ
sys.stdin.read()
subprocess.run(["notion-agent", "progress", "55", "4", "agy 检查代码"], check=True)
print(json.dumps({{"event": "init", "conversation_id": "agy-sess"}}))
print(json.dumps({{"event": "result", "result": {{"conversation_id": "agy-sess", "status": "SUCCESS", "response": "agy 完成\\n" + {verdict!r}}}}}))
""",
            ),
            "pi": self._write_script(
                "mock-pi.py",
                f"""
import json, os, pathlib, subprocess, sys
assert "NOTION_TOKEN" not in os.environ
sfile = pathlib.Path({str(session_file)!r})
for line in sys.stdin:
    cmd = json.loads(line)
    ctype = cmd.get("type")
    cid = cmd.get("id")
    if ctype == "get_state":
        print(json.dumps({{"type": "response", "id": cid, "command": "get_state", "success": True,
            "data": {{"sessionId": "pi-sess", "sessionFile": str(sfile), "messageCount": 1, "pendingMessageCount": 0}}}}), flush=True)
    elif ctype == "prompt":
        sfile.write_text('{{"type":"session","id":"pi-sess"}}\\n')
        print(json.dumps({{"type": "response", "id": cid, "command": "prompt", "success": True, "data": {{"disposition": "started"}}}}), flush=True)
        subprocess.run(["notion-agent", "progress", "65", "3", "pi 检查代码"], check=True)
        print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "pi 完成\\n" + {verdict!r}}}], "stopReason": "stop"}}}}), flush=True)
        print(json.dumps({{"type": "agent_settled", "aborted": False}}), flush=True)
""",
            ),
        }

        expected = {
            "Codex": (35, 8, "Codex 检查代码"),
            "Claude Code": (45, 6, "Claude 检查代码"),
            "agy": (55, 4, "agy 检查代码"),
            "pi": (65, 3, "pi 检查代码"),
        }
        for idx, (agent, script) in enumerate(scripts.items()):
            with self.subTest(agent=agent):
                card = page(agent=agent)
                card["id"] = f"page-{idx}"
                notion = FakeNotion(card)
                self.config.agents[agent]["command"] = script
                worker = Worker(self.config, notion, self.store)
                await worker.scan()
                run = self.store.latest(card["id"])
                self.assertEqual(value(notion.p, "状态"), "待我验收")
                progress_file = Path(run["run_dir"]) / PROGRESS_FILENAME
                self.assertTrue(progress_file.is_file())
                payload = json.loads(progress_file.read_text(encoding="utf-8"))
                self.assertEqual(payload["run_id"], run["id"])
                self.assertEqual(payload["attempt"], 0)
                self.assertEqual((payload["percent"], payload["remaining_minutes"], payload["stage"]), expected[agent])
                self.assertNotIn("notion_progress", run["timeline_answer"])

    async def test_concurrent_runs_do_not_mix_progress(self):
        gate_a = self.root / "gate-a"
        gate_b = self.root / "gate-b"
        done_a = self.root / "done-a"
        done_b = self.root / "done-b"
        verdict = json.dumps({"task_outcome": "ready_for_review", "tests": "ok", "limitations": ""})

        script = self._write_script(
            "concurrent-codex.py",
            f"""
import json, os, pathlib, subprocess, sys, time
sys.stdin.read()
cwd = pathlib.Path.cwd()
is_a = cwd.name == "project-a"
stage = "任务A进度" if is_a else "任务B进度"
pct = "25" if is_a else "75"
mins = "10" if is_a else "2"
subprocess.run(["notion-agent", "progress", pct, mins, stage], check=True)
(pathlib.Path({str(done_a)!r}) if is_a else pathlib.Path({str(done_b)!r})).write_text("ready")
gate = pathlib.Path({str(gate_a)!r}) if is_a else pathlib.Path({str(gate_b)!r})
deadline = time.monotonic() + 10
while not gate.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
print(json.dumps({{"type": "thread.started", "thread_id": "sess-" + cwd.name}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": stage + "完成\\n" + {verdict!r}}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
        )
        self.config.agents["Codex"]["command"] = script
        card_a = page(agent="Codex")
        card_a["id"] = "page-a"
        card_b = page(agent="Codex")
        card_b["id"] = "page-b"
        card_b["properties"]["项目"]["select"]["name"] = "demo2"
        notion = FakeNotion(card_a)
        notion.extra_pages["page-b"] = card_b
        worker = Worker(self.config, notion, self.store)

        await worker.scan(background=True)
        try:
            deadline = asyncio.get_running_loop().time() + 10
            while not (done_a.exists() and done_b.exists()) and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.02)
            self.assertTrue(done_a.exists() and done_b.exists())
            await worker.flush_progress_async()
            self.assertIn("25% · 任务A进度", value(notion.card("page-a"), "运行摘要"))
            self.assertNotIn("任务B进度", value(notion.card("page-a"), "运行摘要"))
            self.assertIn("75% · 任务B进度", value(notion.card("page-b"), "运行摘要"))
            self.assertNotIn("任务A进度", value(notion.card("page-b"), "运行摘要"))
        finally:
            gate_a.write_text("go")
            gate_b.write_text("go")
            jobs = [task for _, task in list(worker.jobs.values())]
            if jobs:
                try:
                    await asyncio.wait_for(asyncio.gather(*jobs), timeout=15)
                except asyncio.TimeoutError:
                    for job in jobs:
                        job.cancel()
                    await asyncio.gather(*jobs, return_exceptions=True)
                    raise

    async def test_retry_archives_and_isolates_previous_attempt_progress(self):
        counter = self.root / "retry-count.txt"
        gate = self.root / "retry-gate"
        attempt1_ready = self.root / "attempt1-ready"
        verdict = json.dumps({"task_outcome": "ready_for_review", "tests": "ok", "limitations": ""})

        # Attempt 0: simulates replay-safe rate_limited failure, while a stray progress.json
        # exists on disk; Attempt 1: starts with attempt=1, must ignore archived/stale progress
        # and report its own attempt=1 progress.
        script = self._write_script(
            "retry-codex.py",
            f"""
import json, os, pathlib, subprocess, sys, time
sys.stdin.read()
counter = pathlib.Path({str(counter)!r})
n = (int(counter.read_text()) if counter.exists() else 0) + 1
counter.write_text(str(n))
run_dir = pathlib.Path(os.environ["NOTION_AGENT_RUN_DIR"])
attempt = os.environ["NOTION_AGENT_ATTEMPT"]
if n == 1:
    assert attempt == "0"
    subprocess.run(["notion-agent", "progress", "20", "9", "首次尝试旧进度"], check=True)
    print(json.dumps({{"type": "error", "error": {{"codexErrorInfo": "rate_limit_exceeded", "message": "429 rate limit"}}}}))
    sys.exit(1)
assert attempt == "1"
assert not (run_dir / "progress.json").exists()
assert (run_dir / "progress.attempt-1.json").is_file()
subprocess.run(["notion-agent", "progress", "60", "3", "重试后新进度"], check=True)
pathlib.Path({str(attempt1_ready)!r}).write_text("ready")
deadline = time.monotonic() + 10
while not pathlib.Path({str(gate)!r}).exists() and time.monotonic() < deadline:
    time.sleep(0.02)
print(json.dumps({{"type": "thread.started", "thread_id": "retry-ok"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "重试成功\\n" + {verdict!r}}}}}))
print(json.dumps({{"type": "turn.completed"}}))
""",
        )
        self.config.agents["Codex"]["command"] = script
        card = page(agent="Codex")
        notion = FakeNotion(card)
        worker = Worker(self.config, notion, self.store)

        with patch("notion_agent.worker.EXECUTION_RETRY_DELAYS", (0.01,)):
            await worker.scan(background=True)
            try:
                deadline = asyncio.get_running_loop().time() + 10
                while not attempt1_ready.exists() and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.02)
                self.assertTrue(attempt1_ready.exists())
                await worker.flush_progress_async()
                summary = value(notion.p, "运行摘要")
                self.assertIn("60% · 重试后新进度", summary)
                self.assertNotIn("首次尝试旧进度", summary)
            finally:
                gate.write_text("go")
                jobs = [task for _, task in list(worker.jobs.values())]
                if jobs:
                    try:
                        await asyncio.wait_for(asyncio.gather(*jobs), timeout=15)
                    except asyncio.TimeoutError:
                        for job in jobs:
                            job.cancel()
                        await asyncio.gather(*jobs, return_exceptions=True)
                        raise

        run = self.store.latest("page-1")
        self.assertEqual(run["execution_retry_attempts"], 1)
        self.assertEqual(value(notion.p, "状态"), "待我验收")
        archived = json.loads((Path(run["run_dir"]) / "progress.attempt-1.json").read_text(encoding="utf-8"))
        self.assertEqual(archived["attempt"], 0)
        self.assertEqual(archived["stage"], "首次尝试旧进度")
        latest = json.loads((Path(run["run_dir"]) / PROGRESS_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(latest["attempt"], 1)
        self.assertEqual(latest["stage"], "重试后新进度")

    async def test_live_acp_agy_reports_progress_via_cli_and_continues_to_deliver(self):
        verdict = json.dumps({"task_outcome": "ready_for_review", "tests": "acp ok", "limitations": ""})
        script = self._write_script(
            "live-acp-agy.py",
            f"""
import json, os, subprocess, sys
assert "NOTION_TOKEN" not in os.environ
for line in sys.stdin:
    msg = json.loads(line)
    req_id = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": {{"agentCapabilities": {{"promptCapabilities": {{"image": True}}}}}}}}), flush=True)
    elif method == "session/new":
        print(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": {{"sessionId": "acp-live-1", "modes": {{"availableModes": []}}}}}}), flush=True)
    elif method == "session/prompt":
        prompt_text = msg["params"]["prompt"][0]["text"]
        assert 'notion-agent progress 35 8 "检查代码"' in prompt_text
        subprocess.run(["notion-agent", "progress", "40", "5", "ACP 阶段一"], check=True)
        print(json.dumps({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "acp-live-1", "update": {{"sessionUpdate": "tool_call", "title": "progress"}}}}}}), flush=True)
        subprocess.run(["notion-agent", "progress", "85", "1", "ACP 阶段二"], check=True)
        print(json.dumps({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": "acp-live-1", "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "已完成工具调用与检查\\n" + {verdict!r}}}}}}}}}), flush=True)
        print(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": {{"stopReason": "end_turn"}}}}), flush=True)
""",
        )
        self.config.agents["agy"] = {"command": script, "enabled": True, "live_steer": True}
        card = page(agent="agy")
        notion = FakeNotion(card)
        worker = Worker(self.config, notion, self.store)
        await worker.scan(background=True)
        jobs = [task for _, task in list(worker.jobs.values())]
        try:
            await asyncio.wait_for(asyncio.gather(*jobs), timeout=15)
        except asyncio.TimeoutError:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            raise
        run = self.store.latest("page-1")
        self.assertEqual(value(notion.p, "状态"), "待我验收")
        self.assertIsNone(run.get("failure"))
        payload = json.loads((Path(run["run_dir"]) / PROGRESS_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(payload["percent"], 85)
        self.assertEqual(payload["remaining_minutes"], 1)
        self.assertEqual(payload["stage"], "ACP 阶段二")
        self.assertNotIn("notion_progress", run["timeline_answer"])


if __name__ == "__main__":
    unittest.main()
