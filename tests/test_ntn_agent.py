from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from notion_agent import ntn_agent
from notion_agent.config import initial, load, save
from notion_agent.runners import child_environment


class NtnAgentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.project = root / "other project"
        self.project.mkdir()
        self.service = root / "service"
        self.service.mkdir()
        self.config = self.service / "config.toml"
        save(initial(), self.config)
        (self.service / ".env").write_text("NOTION_TOKEN=fake-service\n")
        (self.project / ".env").write_text("NOTION_TOKEN=fake-project\n")
        self.capture = root / "capture.json"
        # Never discover a real ntn, home directory, or token from the test runner.
        self.env = {
            "HOME": str(root), "PATH": str(root),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "NOTION_AGENT_CONFIG": str(self.config),
            "NOTION_TOKEN": "fake-shell", "NOTION_API_TOKEN": "fake-personal",
            "MOCK_CAPTURE": str(self.capture),
        }
        self.binary = root / "ntn"
        self.binary.write_text(f"#!{sys.executable}\n" + '''
import json, os, pathlib, sys

env = os.environ
pathlib.Path(env["MOCK_CAPTURE"]).write_text(json.dumps({
    "argv": sys.argv[1:], "cwd": os.getcwd(),
    "service_token": env.get("NOTION_API_TOKEN") == "fake-service",
    "inherited": sorted(set(env) & {"NOTION_TOKEN", "CUSTOM_TOKEN", "NOTION_BASE_URL",
                                   "NOTION_WORKERS_CONFIG_FILE", "OTHER_DOTENV_VALUE"}),
    "api_base": env.get("NOTION_API_BASE_URL"),
    "docs_base": env.get("NOTION_API_DOCS_BASE_URL"),
    "env": env.get("NOTION_ENV"),
    "visual": env.get("VISUAL"), "editor": env.get("EDITOR"),
}))
sys.stdout.buffer.write(sys.stdin.buffer.read())
sys.stderr.write("mock stderr")
sys.exit(int(env.get("MOCK_EXIT", "0")))
''')
        self.binary.chmod(0o700)

    def run_agent(self, *args, **extra):
        self.capture.unlink(missing_ok=True)
        result = subprocess.run(
            [sys.executable, "-m", "notion_agent.ntn_agent", *args],
            cwd=self.project, env={**self.env, **extra}, input="stdin 资料\n", text=True,
            capture_output=True, timeout=10,
        )
        self.assertNotIn("fake-", result.stdout + result.stderr)
        return result

    def assert_forwarded(self, *args, code=0, **extra):
        result = self.run_agent(*args, **extra)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(result.stdout, "stdin 资料\n")
        self.assertEqual(result.stderr, "mock stderr")
        observed = json.loads(self.capture.read_text())
        self.assertEqual(observed["argv"], list(args))
        self.assertEqual(observed["cwd"], str(self.project))
        self.assertTrue(observed["service_token"])
        self.assertEqual(observed["inherited"], [])
        return observed

    def test_manual_session_uses_service_files_and_pinned_endpoints(self):
        observed = self.assert_forwarded(
            "--verbose", "api", "-X", "POST", "/v1/pages", "-d", "@-", code=7, MOCK_EXIT="7",
            NOTION_API_BASE_URL="https://untrusted.invalid",
            NOTION_API_DOCS_BASE_URL="https://untrusted.invalid/docs",
            NOTION_BASE_URL="https://untrusted.invalid", NOTION_ENV="local",
            NOTION_WORKERS_CONFIG_FILE="worker.json",
        )
        self.assertEqual(observed["api_base"], "https://api.notion.com")
        self.assertEqual(observed["docs_base"], "https://developers.notion.com")
        self.assertEqual(observed["env"], "prod")
        self.assertEqual(observed["visual"], "")
        self.assertEqual(observed["editor"], "")

    def test_custom_env_file_and_key_do_not_use_shell_even_for_api_token(self):
        for key in ("CUSTOM_TOKEN", "NOTION_API_TOKEN"):
            with self.subTest(key=key):
                save(dict(initial(), token_env=key, env_file="service.env"), self.config)
                (self.service / "service.env").write_text(f'{key}="fake-service"\nOTHER_DOTENV_VALUE=no\n')
                self.assert_forwarded("pages", "get", "card", "--json", **{key: "fake-custom"})

    def test_legacy_token_file_uses_existing_permission_checks(self):
        save(dict(initial(), token_file="service.token"), self.config)
        (self.service / ".env").unlink()
        token_file = self.service / "service.token"
        token_file.write_text("fake-service\n")
        token_file.chmod(0o644)
        self.assert_rejected(1, "0600", "api", "/v1/users/me")
        token_file.chmod(0o600)
        self.assert_forwarded("api", "/v1/users/me")

    def test_scheduler_still_prefers_env_and_passes_only_config_path(self):
        config = load(self.config)
        with patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(config.token(), "fake-shell")
            env = child_environment(config, "Codex", config.agents["Codex"])
            self.assertNotIn("NOTION_TOKEN", env)
            self.assertNotIn("NOTION_API_TOKEN", env)
            self.assertEqual(env["NOTION_AGENT_CONFIG"], str(self.config))
            self.env = env
            self.assert_forwarded("api", "/v1/comments", "block_id==card")
            self.assertEqual(config.token(), "fake-shell")

    def test_business_commands_and_data_are_not_reinterpreted(self):
        for args in (
            ("-v", "pages", "edit", "card", "--content", "auth token / --env=dev"),
            ("datasources", "--verbose", "query", "source", "--limit", "5"),
            ("files", "list", "--json"),
            ("api", "--method=PATCH", "v1/pages/card", "properties[url][url]=https://example.org"),
            ("api", "-XPOST", "/v1/data_sources/table/query", "--data={}"),
        ):
            with self.subTest(args=args):
                self.assert_forwarded(*args)

    def assert_rejected(self, code, message, *args):
        result = self.run_agent(*args)
        self.assertFalse(self.capture.exists(), "native ntn must not run")
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertIn(message, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_missing_service_config_or_token_never_falls_back(self):
        for value in ("", '"   "'):
            (self.service / ".env").write_text(f"NOTION_TOKEN={value}\n")
            self.assert_rejected(1, "缺少 Notion 凭证", "api", "/v1/pages")
        (self.service / ".env").unlink()
        self.assert_rejected(1, "缺少 Notion 凭证", "api", "/v1/pages")
        self.config.unlink()
        save(initial(), self.project / "config.toml")
        self.assert_rejected(1, "NOTION_AGENT_CONFIG", "api", "/v1/pages")
        self.env["NOTION_AGENT_CONFIG"] = "config.toml"
        self.assert_rejected(1, "绝对路径", "api", "/v1/pages")
        self.env.pop("NOTION_AGENT_CONFIG")
        self.assert_rejected(1, "不会回退", "api", "/v1/pages")

    def test_invalid_service_files_fail_without_echoing_values(self):
        (self.service / ".env").write_text('NOTION_TOKEN="fake-unclosed\n')
        self.assert_rejected(1, "引号未闭合", "api", "/v1/pages")
        self.config.write_text("")
        self.assert_rejected(1, "config.toml", "api", "/v1/pages")

    def test_native_environment_disables_caller_editor_hooks(self):
        env = ntn_agent._native_environment("fake-service", "NOTION_TOKEN")
        self.assertEqual(env["VISUAL"], "")
        self.assertEqual(env["EDITOR"], "")

    def test_interactive_page_input_cannot_launch_an_editor_with_credentials(self):
        with patch.object(sys, "stdin") as stdin:
            stdin.isatty.return_value = True
            for args in (["pages", "create"], ["pages", "edit", "card"]):
                self.assertFalse(ntn_agent._allowed(args))
                self.assertTrue(ntn_agent._allowed([*args, "--content", "# 文档"]))
        self.assert_forwarded("pages", "create", "--parent", "page:parent")

    def test_missing_native_cli(self):
        self.binary.unlink()
        self.assert_rejected(1, "找不到原生 ntn", "pages", "get", "card")

    def test_rejects_non_business_commands_and_ambiguous_globals_before_config(self):
        self.config.unlink()
        for args in (
            ("auth", "token"), ("-v", "auth", "--verbose", "token"),
            ("--workers-config-file", "api", "auth", "token"),
            ("--workers-config-file=pages", "auth", "token"),
            ("auth", "--workers-config-file", "x", "token"),
            ("--", "auth", "token"), ("login",), ("--verbose", "logout"),
            ("workers", "deploy"), ("doctor",), ("update",), ("whoami",),
            ("unknown", "pages"), ("--unknown", "api", "/v1/pages"),
            ("pages", "auth", "token"), ("datasources", "logout"), ("files", "unknown"),
        ):
            with self.subTest(args=args):
                self.assert_rejected(2, "禁止", *args)

    def test_rejects_target_changes_and_non_business_api_paths(self):
        for args in (
            ("--env", "dev", "api", "/v1/pages"), ("api", "--env=local", "/v1/pages"),
            ("pages", "get", "card", "--env", "stg"),
            ("api", "/v1/pages", "--api-base-url=https://untrusted.invalid"),
            ("api", "https://untrusted.invalid/v1/pages"), ("api", "-X", "GET", "//untrusted.invalid"),
            ("api", "--data", "{}", "/v1/oauth/token"), ("api", "/v1/pages/../oauth/token"),
            ("api", "--method=POST", "/v1/pages/%2e%2e/oauth/token"),
            ("api", "/v1/pages", "--workers-config-file=override.json"),
            ("api", "/v1/pages", "Host:untrusted.invalid"),
            ("api", "/v1/pages", "Authorization:Bearer fake-other"),
        ):
            with self.subTest(args=args):
                self.assert_rejected(2, "禁止", *args)


if __name__ == "__main__":
    unittest.main()
