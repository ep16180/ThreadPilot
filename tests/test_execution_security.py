#!/usr/bin/env python3
"""Regression tests for fail-closed agent and terminal execution."""
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents import procutil
from core import command_auth, config


class ExecutionSecurityTests(unittest.TestCase):
    def setUp(self):
        self._attrs = {
            name: getattr(config, name)
            for name in (
                "AUTH_MODE", "AGENT", "AGENT_ENABLED", "TERMINAL_ENABLED",
                "OPENCODE_AUTO_APPROVE", "SANDBOX_COMMAND",
            )
        }
        self._proc_attrs = {
            name: getattr(procutil, name) for name in ("AGENT_CWD", "SANDBOX_COMMAND")
        }

    def tearDown(self):
        for name, value in self._attrs.items():
            setattr(config, name, value)
        for name, value in self._proc_attrs.items():
            setattr(procutil, name, value)

    def test_off_mode_allows_only_local_commands(self):
        auth, _ = command_auth.authenticate(
            None, "thread", "sender@example.com", "hello", "subject", "<root>",
            "off", "", [], 3600)
        self.assertTrue(command_auth.has_scope(auth, "local"))
        self.assertFalse(command_auth.has_scope(auth, "agent"))
        self.assertFalse(command_auth.has_scope(auth, "terminal"))
        self.assertFalse(command_auth.has_scope(auth, "browse"))

    def test_off_mode_rejects_enabled_agent_or_terminal(self):
        config.AUTH_MODE = "off"
        config.AGENT_ENABLED = True
        config.TERMINAL_ENABLED = False
        config.OPENCODE_AUTO_APPROVE = False
        config.SANDBOX_COMMAND = ("wrapper",)
        self.assertTrue(any("auth_mode=off" in error
                            for error in config.execution_security_errors()))

    def test_missing_sandbox_is_rejected(self):
        config.AUTH_MODE = "thread"
        config.AGENT = "opencode"
        config.AGENT_ENABLED = True
        config.TERMINAL_ENABLED = False
        config.OPENCODE_AUTO_APPROVE = False
        config.SANDBOX_COMMAND = ()
        self.assertTrue(any("sandbox_command" in error
                            for error in config.execution_security_errors()))

    def test_opencode_auto_approve_is_rejected(self):
        config.AUTH_MODE = "thread"
        config.AGENT = "opencode"
        config.AGENT_ENABLED = True
        config.TERMINAL_ENABLED = False
        config.OPENCODE_AUTO_APPROVE = True
        config.SANDBOX_COMMAND = ("wrapper",)
        self.assertTrue(any("opencode_auto_approve" in error
                            for error in config.execution_security_errors()))

    def test_disabled_features_do_not_require_sandbox(self):
        config.AUTH_MODE = "off"
        config.AGENT_ENABLED = False
        config.TERMINAL_ENABLED = False
        config.OPENCODE_AUTO_APPROVE = False
        config.SANDBOX_COMMAND = ()
        self.assertEqual(config.execution_security_errors(), [])

    def test_sandbox_wrapper_is_required_and_prepended(self):
        procutil.SANDBOX_COMMAND = ()
        with self.assertRaises(RuntimeError):
            procutil.sandbox_wrap(["echo", "hello"])
        procutil.SANDBOX_COMMAND = ("sandbox", "--strict")
        self.assertEqual(
            procutil.sandbox_wrap(["echo", "hello"]),
            ["sandbox", "--strict", "echo", "hello"],
        )

    def test_sandbox_env_removes_ssh_and_uses_private_home(self):
        with tempfile.TemporaryDirectory() as td:
            procutil.AGENT_CWD = td
            old_home = os.environ.get("HOME")
            old_ssh = os.environ.get("SSH_AUTH_SOCK")
            old_aws = os.environ.get("AWS_SECRET_ACCESS_KEY")
            os.environ["HOME"] = "/private/home"
            os.environ["SSH_AUTH_SOCK"] = "/private/ssh-agent.sock"
            os.environ["AWS_SECRET_ACCESS_KEY"] = "/private/aws-secret"
            try:
                env = procutil.sandbox_env()
                self.assertNotIn("SSH_AUTH_SOCK", env)
                self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
                self.assertNotEqual(env["HOME"], "/private/home")
                home = Path(env["HOME"])
                self.assertTrue(home.is_dir())
                self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
                if old_ssh is None:
                    os.environ.pop("SSH_AUTH_SOCK", None)
                else:
                    os.environ["SSH_AUTH_SOCK"] = old_ssh
                if old_aws is None:
                    os.environ.pop("AWS_SECRET_ACCESS_KEY", None)
                else:
                    os.environ["AWS_SECRET_ACCESS_KEY"] = old_aws


if __name__ == "__main__":
    unittest.main()
