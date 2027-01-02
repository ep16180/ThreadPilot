#!/usr/bin/env python3
"""Regression tests for global OpenCode agent/model defaults."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import threadpilot_cli as cli
from admin import panel


class DefaultSettingsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "allowed_senders": ["sender@example.com"],
            "panel_password": "do-not-print-this",
            "permission_level": "user",
            "agent_permission_level": None,
            "terminal_permission_level": None,
        }))
        self.config.chmod(0o600)

    def tearDown(self):
        self._tmp.cleanup()

    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(["--root", str(self.root), *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_cli_switches_agent_and_model_defaults(self):
        with mock.patch.object(
                cli.panel, "_restart_after_permission_change",
                return_value=(True, "restarted", [])) as restart:
            code, _, error = self.invoke("agent", "set", "plan")
            self.assertEqual(code, 0, error)
            self.assertEqual(json.loads(self.config.read_text())["opencode_agent"],
                             "plan")
            code, _, error = self.invoke("model", "set", "vendor/model-b")
            self.assertEqual(code, 0, error)
            self.assertEqual(json.loads(self.config.read_text())["opencode_model"],
                             "vendor/model-b")
            code, _, error = self.invoke("agent", "auto")
            self.assertEqual(code, 0, error)
            self.assertIsNone(json.loads(self.config.read_text())["opencode_agent"])
            code, _, error = self.invoke("model", "auto")
            self.assertEqual(code, 0, error)
            self.assertIsNone(json.loads(self.config.read_text())["opencode_model"])
            self.assertEqual(restart.call_count, 4)

    def test_panel_switches_defaults_and_restarts(self):
        with mock.patch.object(
                panel, "_restart_after_permission_change",
                return_value=(True, "restarted", [])) as restart:
            changes, error = panel.write_flags(self.root, {
                "opencode_agent": "plan",
                "opencode_model": "vendor/model-c#fast",
            }, restart=True)
        self.assertIsNone(error)
        self.assertEqual(changes["opencode_agent"], "plan")
        self.assertEqual(changes["opencode_model"], "vendor/model-c#fast")
        restart.assert_called_once()

    def test_invalid_defaults_are_not_written(self):
        before = self.config.read_text()
        _, error = panel.write_flags(self.root, {"opencode_model": "not-a-model"})
        self.assertIn("provider/model", error)
        self.assertEqual(self.config.read_text(), before)
        _, error = panel.write_flags(self.root, {"opencode_agent": "-invalid"})
        self.assertIn("agent", error)
        self.assertEqual(self.config.read_text(), before)

    def test_cli_show_and_auto_aliases(self):
        code, output, error = self.invoke("--json", "model", "show")
        self.assertEqual(code, 0, error)
        report = json.loads(output)["defaults"]
        self.assertEqual(report["agent"], "build")
        self.assertIsNone(report["model"])
        self.assertTrue(report["model_auto"])
        with mock.patch.object(
                cli.panel, "_restart_after_permission_change",
                return_value=(True, "restarted", [])):
            code, _, error = self.invoke("model", "set", "auto")
        self.assertEqual(code, 0, error)
        self.assertIsNone(json.loads(self.config.read_text())["opencode_model"])


if __name__ == "__main__":
    unittest.main()
