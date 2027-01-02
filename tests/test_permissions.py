#!/usr/bin/env python3
"""Tests for global execution permission profiles and local CLI controls."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import threadpilot_cli as cli
from agents import procutil
from core import config, permissions

try:
    from agents import commands as email_commands
    from agents import dispatch as email_dispatch
except ImportError:  # system Python may not have the Gmail dependencies
    email_commands = None
    email_dispatch = None


class PermissionProfileTests(unittest.TestCase):
    def test_global_and_channel_resolution(self):
        self.assertFalse(config.DEFAULTS["thread_permission_approval"])
        cfg = {
            "permission_level": "root",
            "agent_permission_level": "seatbelt",
            "terminal_permission_level": None,
        }
        self.assertEqual(permissions.effective_level(cfg, "agent"), "seatbelt")
        self.assertEqual(permissions.effective_level(cfg, "terminal"), "root")
        self.assertEqual(permissions.normalize_level("sandbox"), "custom")
        self.assertEqual(permissions.normalize_level("unsandboxed"), "user")

    def test_user_and_admin_are_unsandboxed(self):
        with mock.patch.object(procutil, "AGENT_PERMISSION_LEVEL", "user"), \
                mock.patch.object(procutil, "permission_error", return_value=None):
            self.assertEqual(procutil.sandbox_wrap(["echo", "hello"]),
                             ["echo", "hello"])
        with mock.patch.object(procutil, "TERMINAL_PERMISSION_LEVEL", "admin"), \
                mock.patch.object(procutil, "permission_error", return_value=None):
            self.assertEqual(
                procutil.sandbox_wrap(["/bin/bash", "-c", "id"],
                                      channel="terminal"),
                ["/bin/bash", "-c", "id"])

    def test_root_uses_noninteractive_sudo(self):
        with mock.patch.object(procutil, "AGENT_PERMISSION_LEVEL", "root"), \
                mock.patch.object(procutil, "permission_error", return_value=None), \
                mock.patch.object(procutil.shutil, "which",
                                  return_value="/usr/bin/sudo"):
            self.assertEqual(
                procutil.sandbox_wrap(["echo", "hello"]),
                ["/usr/bin/sudo", "-n", "--", "echo", "hello"])

    def test_seatbelt_uses_profile(self):
        with tempfile.TemporaryDirectory() as td:
            profile = Path(td) / "workspace.sb"
            profile.write_text("(version 1)\n")
            with mock.patch.object(procutil, "AGENT_PERMISSION_LEVEL", "seatbelt"), \
                    mock.patch.object(procutil, "SEATBELT_PROFILE", str(profile)), \
                    mock.patch.object(procutil, "permission_error", return_value=None), \
                    mock.patch.object(procutil.shutil, "which",
                                      return_value="/usr/bin/sandbox-exec"):
                self.assertEqual(
                    procutil.sandbox_wrap(["echo", "hello"]),
                    ["/usr/bin/sandbox-exec", "-f", str(profile), "echo", "hello"])

    def test_vm_uses_configured_wrapper(self):
        with mock.patch.object(procutil, "AGENT_PERMISSION_LEVEL", "vm"), \
                mock.patch.object(procutil, "VM_COMMAND", ("ssh", "threadpilot-vm")), \
                mock.patch.object(procutil, "permission_error", return_value=None):
            self.assertEqual(
                procutil.sandbox_wrap(["echo", "hello"]),
                ["ssh", "threadpilot-vm", "echo", "hello"])

    def test_profile_validation_requires_configuration(self):
        self.assertIn("seatbelt_profile", config.validate_permission_profile("seatbelt"))
        self.assertIn("vm_command", config.validate_permission_profile("vm"))
        self.assertIsNone(config.validate_permission_profile("user"))
        with mock.patch.object(config.shutil, "which", return_value=None):
            self.assertIn("sudo", config.validate_permission_profile("root"))

    def test_root_startup_verifies_noninteractive_sudo(self):
        completed = mock.Mock(returncode=0)
        with mock.patch.object(config.shutil, "which", return_value="/usr/bin/sudo"), \
                mock.patch.object(config.subprocess, "run", return_value=completed) as run:
            self.assertIsNone(config.validate_permission_profile("root", verify=True))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["/usr/bin/sudo", "-n", "true"])


class CliPermissionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "allowed_senders": ["sender@example.com"],
            "panel_password": "do-not-print-this",
            "permission_level": "root",
            "agent_permission_level": "seatbelt",
            "terminal_permission_level": "root",
        }))
        self.config.chmod(0o600)

    def tearDown(self):
        self._tmp.cleanup()

    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(["--root", str(self.root), *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_global_set_clears_channel_overrides(self):
        sessions_file = self.root / "sessions.json"
        sessions_file.write_text(json.dumps({
            "existing-thread": {"session_id": "ses_existing", "terminal": True},
        }))
        sessions_file.chmod(0o600)
        sessions_before = sessions_file.read_text()
        with mock.patch.object(cli.panel, "_restart_after_permission_change",
                               return_value=(True, "restarted", [])) as restart:
            code, output, error = self.invoke(
                "--json", "permission", "set", "user")
        self.assertEqual(code, 0, error)
        report = json.loads(output)["permission"]
        self.assertEqual(report["global"], "user")
        self.assertEqual(report["agent"], "user")
        self.assertEqual(report["terminal"], "user")
        saved = json.loads(self.config.read_text())
        self.assertIsNone(saved["agent_permission_level"])
        self.assertIsNone(saved["terminal_permission_level"])
        self.assertEqual(sessions_file.read_text(), sessions_before)
        restart.assert_called_once()

    def test_panel_global_set_clears_channel_overrides(self):
        with mock.patch.object(cli.panel, "_restart_after_permission_change",
                               return_value=(True, "restarted", [])) as restart:
            changes, error = cli.panel.write_flags(
                self.root, {"permission_level": "user"}, restart=True)
        self.assertIsNone(error)
        self.assertEqual(changes["permission_level"], "user")
        saved = json.loads(self.config.read_text())
        self.assertIsNone(saved["agent_permission_level"])
        self.assertIsNone(saved["terminal_permission_level"])
        restart.assert_called_once()

    def test_terminal_override_does_not_change_agent(self):
        with mock.patch.object(cli.panel, "_restart_after_permission_change",
                               return_value=(True, "restarted", [])):
            code, output, error = self.invoke(
                "--json", "permission", "set", "terminal", "admin")
        self.assertEqual(code, 0, error)
        report = json.loads(output)["permission"]
        self.assertEqual(report["agent"], "seatbelt")
        self.assertEqual(report["terminal"], "admin")
        self.assertEqual(json.loads(self.config.read_text())["permission_level"], "root")

    def test_thread_approval_defaults_off_and_can_be_enabled(self):
        self.config.write_text(json.dumps({"allowed_senders": ["sender@example.com"]}))
        self.config.chmod(0o600)
        code, output, error = self.invoke("--json", "permission", "show")
        self.assertEqual(code, 0, error)
        self.assertFalse(json.loads(output)["permission"]["thread_permission_approval"])
        with mock.patch.object(cli.panel, "_restart_after_permission_change",
                               return_value=(True, "restarted", [])):
            code, output, error = self.invoke(
                "--json", "permission", "approval", "on")
        self.assertEqual(code, 0, error)
        self.assertTrue(json.loads(output)["permission"]["thread_permission_approval"])

    def test_panel_rejects_invalid_profile_without_writing(self):
        before = self.config.read_text()
        _, error = cli.panel.write_flags(
            self.root, {"terminal_permission_level": "seatbelt"})
        self.assertIn("seatbelt_profile", error)
        self.assertEqual(self.config.read_text(), before)

    def test_permission_output_does_not_leak_panel_password(self):
        code, output, error = self.invoke("--json", "permission", "show")
        self.assertEqual(code, 0, error)
        self.assertNotIn("do-not-print-this", output + error)


@unittest.skipIf(email_dispatch is None, "Gmail dependencies are not installed")
class PermissionApprovalTests(unittest.TestCase):
    def test_agent_permission_request_uses_existing_approval_channel(self):
        with tempfile.TemporaryDirectory() as td:
            manager = mock.Mock()
            with mock.patch.object(email_dispatch, "APPROVALS_DIR", Path(td)), \
                    mock.patch.object(email_dispatch, "ApprovalsManager",
                                      return_value=manager), \
                    mock.patch.object(email_dispatch, "_wait_terminal_decision",
                                      return_value="allow"):
                decision = email_dispatch._request_execution_approval(
                    mock.Mock(), {}, "sender@example.com", "subject", "thread",
                    "message", "<message@example.com>", [], 5, "agent",
                    "Run agent with root permission:", {"request": "hello"})
            self.assertEqual(decision, "allow")
            requests = list(Path(td).glob("*.json"))
            self.assertEqual(len(requests), 1)
            request = json.loads(requests[0].read_text())
            self.assertEqual(request["tool_name"], "agent")
            self.assertEqual(request["title"], "Run agent with root permission:")


@unittest.skipIf(email_dispatch is None, "Gmail dependencies are not installed")
class TerminalPermissionApprovalTests(unittest.TestCase):
    def run_terminal(self, enabled, decision="deny"):
        state = mock.Mock()
        state.stop_requested = mock.Mock()
        with mock.patch.object(email_dispatch, "THREAD_PERMISSION_APPROVAL", enabled), \
                mock.patch.object(email_dispatch, "TERMINAL_APPROVAL_MODE", "off"), \
                mock.patch.object(email_dispatch, "TERMINAL_PERMISSION_LEVEL", "root"), \
                mock.patch.object(email_dispatch.runstate, "begin", return_value=state), \
                mock.patch.object(email_dispatch.runstate, "finish"), \
                mock.patch.object(email_dispatch.ui, "apply_status"), \
                mock.patch.object(email_dispatch.ui, "end_status", return_value="D"), \
                mock.patch.object(email_dispatch.sessions, "set_status"), \
                mock.patch.object(email_dispatch, "_request_terminal_approval",
                                  return_value=decision) as request, \
                mock.patch.object(email_dispatch.terminal, "run_command",
                                  return_value=("ok", 0, False, False, False)) as run, \
                mock.patch.object(email_dispatch.tui, "render_terminal",
                                  return_value=("plain", "")), \
                mock.patch.object(email_dispatch, "_deliver_reply"):
            email_dispatch._run_terminal(
                mock.Mock(), {}, "message", "sender@example.com", "subject", "thread",
                "<message@example.com>", [], {}, "echo hello", {})
        return request, run

    def test_opt_in_denial_prevents_terminal_execution(self):
        request, run = self.run_terminal(True)
        request.assert_called_once()
        self.assertIn("root", request.call_args.kwargs["title"])
        run.assert_not_called()

    def test_default_off_does_not_add_permission_prompt(self):
        request, run = self.run_terminal(False)
        request.assert_not_called()
        run.assert_called_once()


@unittest.skipIf(email_commands is None, "Gmail dependencies are not installed")
class EmailPermissionTests(unittest.TestCase):
    def test_email_permission_command_is_read_only(self):
        plain, _ = email_commands._permission(None, [])
        self.assertIn("agent permission level", plain)
        self.assertIn("terminal permission level", plain)
        plain, _ = email_commands._permission(None, ["root"])
        self.assertIn("cannot be changed from email", plain)
        self.assertIn("CLI or the admin panel", plain)

    def test_permission_command_is_registered(self):
        self.assertIs(email_commands._COMMANDS["permission"],
                      email_commands._permission)


if __name__ == "__main__":
    unittest.main()
