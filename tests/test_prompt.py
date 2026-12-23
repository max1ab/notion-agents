import json
from pathlib import Path
import tempfile
import unittest

from notion_agent.prompt import protocol_for
from notion_agent.runners import command, live_command, task_instructions


class ProtocolTests(unittest.TestCase):
    def test_protocol_is_independent_of_plugin_and_round(self):
        for flow in ({"name": "custom"}, {"name": "review"}, {"manual": True}):
            self.assertEqual(protocol_for({"harness": flow}), protocol_for({}))
        self.assertNotIn('"review"', protocol_for({}))
        self.assertNotIn("notion-agent progress", protocol_for({"updates_issue_status": False}))
        self.assertNotIn("notion_progress", protocol_for({"updates_issue_status": False}))

    def test_protocol_in_live_and_batch_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "workspace-guide.txt").write_text("Workspace")
            (directory / "project-instructions.txt").write_text("Project")
            (directory / "protocol.txt").write_text(protocol_for({}))
            (directory / "harness-instructions.txt").write_text("Plugin rules")
            (directory / "prompt.txt").write_text("User task")
            instructions = task_instructions(directory)
            self.assertNotIn("User task", instructions)
            for part in ("Workspace", "Project", "Plugin rules", "task_outcome", "notion-agent progress"):
                self.assertEqual(instructions.count(part), 1)
            self.assertNotIn('"type": "notion_progress"', instructions)
            for agent in ("Codex", "Claude Code"):
                for launch in (command, live_command):
                    with self.subTest(agent=agent, launch=launch.__name__):
                        resumed = launch(agent, {"command": "mock"}, directory, "session", disable_memory=False)
                        self.assertNotIn("--append-system-prompt", resumed)
                        self.assertFalse(any("developer_instructions=" in arg for arg in resumed))
                        argv = launch(agent, {"command": "mock"}, directory, None, disable_memory=False)
                        restored = launch(agent, {"command": "mock"}, directory, "session",
                                          disable_memory=False, restore_instructions=True)
                        if agent == "Codex" and launch is live_command:
                            # The session ID goes through thread/resume after server startup.
                            self.assertEqual(restored, argv)
                        else:
                            self.assertIn("session", restored)
                        self.assertTrue(any("Plugin rules" in arg for arg in restored))
                        if agent == "Codex":
                            raw, = [s for s in argv if s.startswith("developer_instructions=")]
                            self.assertEqual(json.loads(raw.split("=", 1)[1]), instructions)
                        else:
                            self.assertEqual(argv[argv.index("--append-system-prompt") + 1], instructions)
