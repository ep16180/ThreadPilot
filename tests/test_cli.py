#!/usr/bin/env python3
"""Tests for the read-only ThreadPilot CLI and its tp alias."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import threadpilot_cli as cli


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".venv" / "bin").mkdir(parents=True)
        (self.root / "VERSION").write_text("1.12.3\n")
        (self.root / "requirements.lock").write_text("")
        python = self.root / ".venv" / "bin" / "python"
        python.write_text("")
        python.chmod(0o755)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "allowed_senders": ["sender@example.com"],
            "agent": "opencode",
            "panel_password": "do-not-print-this",
        }))
        self.config.chmod(0o600)

    def tearDown(self):
        self._tmp.cleanup()

    def invoke(self, *args):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(["--root", str(self.root), *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_status_json_is_safe_and_complete(self):
        with mock.patch.object(
            cli.panel, "daemon_status",
            return_value={"running": False, "pids": []},
        ), mock.patch.object(cli, "panel_processes", return_value=[123]):
            code, output, error = self.invoke("--json", "status")
        self.assertEqual(code, 0, error)
        report = json.loads(output)
        self.assertEqual(report["version"], "1.12.3")
        self.assertEqual(report["backend"], "opencode")
        self.assertFalse(report["daemon"]["running"])
        self.assertTrue(report["panel"]["running"])
        self.assertEqual(report["panel"]["pids"], [123])
        self.assertNotIn("do-not-print-this", output + error)

    def test_status_does_not_print_unknown_backend_value(self):
        self.config.write_text(json.dumps({
            "allowed_senders": ["sender@example.com"],
            "agent": "do-not-print-this",
            "panel_password": "do-not-print-this",
        }))
        self.config.chmod(0o600)
        with mock.patch.object(
            cli.panel, "daemon_status",
            return_value={"running": False, "pids": []},
        ), mock.patch.object(cli, "panel_processes", return_value=[]):
            code, output, error = self.invoke("--json", "status")
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["backend"], "unknown")
        self.assertNotIn("do-not-print-this", output + error)

    def test_health_passes_for_valid_install(self):
        code, output, error = self.invoke("--json", "health")
        self.assertEqual(code, 0, output + error)
        report = json.loads(output)
        self.assertTrue(report["ok"])
        self.assertFalse(any(
            check["status"] == "fail" for check in report["checks"]
        ))

    def test_health_rejects_insecure_permissions_without_leaking_secret(self):
        self.config.chmod(0o644)
        code, output, error = self.invoke("--json", "health")
        self.assertEqual(code, 1, output + error)
        report = json.loads(output)
        self.assertFalse(report["ok"])
        self.assertTrue(any(
            check["name"] == "permissions:config.json"
            and check["status"] == "fail"
            for check in report["checks"]
        ))
        self.assertNotIn("do-not-print-this", output + error)

    def test_health_rejects_non_object_json_without_leaking_content(self):
        self.config.write_text('["do-not-print-this"]')
        self.config.chmod(0o600)
        code, output, error = self.invoke("--json", "health")
        self.assertEqual(code, 1, output + error)
        report = json.loads(output)
        self.assertFalse(report["ok"])
        self.assertTrue(any(
            check["name"] == "config" and check["status"] == "fail"
            for check in report["checks"]
        ))
        self.assertNotIn("do-not-print-this", output + error)

    def test_nested_status_commands(self):
        with mock.patch.object(
            cli.panel, "daemon_status",
            return_value={"running": True, "pids": [42]},
        ):
            code, output, error = self.invoke("--json", "daemon", "status")
        self.assertEqual(code, 0, error)
        self.assertTrue(json.loads(output)["daemon"]["running"])
        with mock.patch.object(cli, "panel_processes", return_value=[123]):
            code, output, error = self.invoke("--json", "panel", "status")
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["panel"]["pids"], [123])

    def test_threadpilot_and_tp_entry_points(self):
        for name in ("threadpilot", "tp"):
            executable = ROOT / name
            self.assertTrue(os.access(executable, os.X_OK), name)
            result = subprocess.run(
                [str(executable), "--help"],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("usage:", result.stdout)
            self.assertIn("status", result.stdout)


if __name__ == "__main__":
    unittest.main()
