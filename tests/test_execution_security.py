#!/usr/bin/env python3
"""Regression tests for fail-closed agent and terminal execution."""
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents import opencode, procutil, terminal as terminal_mod
from core import command_auth, config


class ExecutionSecurityTests(unittest.TestCase):
    def setUp(self):
        self._attrs = {
            name: getattr(config, name)
            for name in (
                "AUTH_MODE", "AGENT", "AGENT_ENABLED", "TERMINAL_ENABLED",
                "AGENT_APPROVAL_MODE", "OPENCODE_AUTO_APPROVE",
                "SANDBOX_COMMAND", "AGENT_PERMISSION_LEVEL",
                "TERMINAL_PERMISSION_LEVEL", "CFG", "AUTO_UPDATE", "UPDATE_COMMIT",
            )
        }
        self._proc_attrs = {
            name: getattr(procutil, name) for name in (
                "AGENT_CWD", "SANDBOX_COMMAND", "AGENT_PERMISSION_LEVEL",
                "TERMINAL_PERMISSION_LEVEL", "SEATBELT_PROFILE", "VM_COMMAND")
        }
        self._which = mock.patch("core.config.shutil.which", return_value="/usr/bin/docker")
        self._which.start()
        config.AGENT_PERMISSION_LEVEL = "custom"
        config.TERMINAL_PERMISSION_LEVEL = "custom"
        procutil.AGENT_PERMISSION_LEVEL = "custom"
        procutil.TERMINAL_PERMISSION_LEVEL = "custom"
        procutil.SEATBELT_PROFILE = ""
        procutil.VM_COMMAND = ()

    def tearDown(self):
        self._which.stop()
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
        config.AGENT_APPROVAL_MODE = "off"
        config.OPENCODE_AUTO_APPROVE = False
        config.SANDBOX_COMMAND = ("docker", "--network", "none")
        self.assertTrue(any("auth_mode=off" in error
                            for error in config.execution_security_errors()))

    def test_missing_sandbox_is_rejected(self):
        config.AUTH_MODE = "thread"
        config.AGENT = "opencode"
        config.AGENT_ENABLED = True
        config.TERMINAL_ENABLED = False
        config.AGENT_APPROVAL_MODE = "off"
        config.OPENCODE_AUTO_APPROVE = False
        config.SANDBOX_COMMAND = ()
        self.assertTrue(any("sandbox_command" in error
                            for error in config.execution_security_errors()))

    def test_opencode_auto_approve_is_rejected(self):
        config.AUTH_MODE = "thread"
        config.AGENT = "opencode"
        config.AGENT_ENABLED = True
        config.TERMINAL_ENABLED = False
        config.AGENT_APPROVAL_MODE = "off"
        config.OPENCODE_AUTO_APPROVE = True
        config.SANDBOX_COMMAND = ("docker", "--network", "none")
        self.assertTrue(any("opencode_auto_approve" in error
                            for error in config.execution_security_errors()))

    def test_opencode_approval_mode_is_rejected(self):
        for mode in ("confirm", "strict"):
            with self.subTest(mode=mode):
                config.AUTH_MODE = "thread"
                config.AGENT = "opencode"
                config.AGENT_ENABLED = True
                config.TERMINAL_ENABLED = False
                config.AGENT_APPROVAL_MODE = mode
                config.OPENCODE_AUTO_APPROVE = False
                config.SANDBOX_COMMAND = ("docker", "--network", "none")
                self.assertTrue(any("unsupported with OpenCode" in error
                                    for error in config.execution_security_errors()))

    def test_opencode_args_auto_is_rejected_and_filtered(self):
        config.AUTH_MODE = "thread"
        config.AGENT = "opencode"
        config.AGENT_ENABLED = True
        config.TERMINAL_ENABLED = False
        config.AGENT_APPROVAL_MODE = "off"
        config.OPENCODE_AUTO_APPROVE = False
        config.SANDBOX_COMMAND = ("docker", "--network", "none")
        config.CFG = dict(config.CFG, opencode_args=["--auto", "--foo"])
        self.assertTrue(any("opencode_args" in error
                            for error in config.execution_security_errors()))
        with mock.patch.dict(opencode.CFG, {"opencode_args": ["--auto", "--foo"]}):
            args = opencode.build_args("ses_x")
        self.assertNotIn("--auto", args)
        self.assertIn("--foo", args)

    def test_auto_update_requires_full_commit_pin(self):
        config.AUTH_MODE = "off"
        config.AGENT_ENABLED = False
        config.TERMINAL_ENABLED = False
        config.AGENT_APPROVAL_MODE = "off"
        config.OPENCODE_AUTO_APPROVE = False
        config.AUTO_UPDATE = True
        config.UPDATE_COMMIT = "main"
        self.assertTrue(any("update_commit" in error
                            for error in config.execution_security_errors()))
        config.UPDATE_COMMIT = "a" * 40
        self.assertEqual(config.execution_security_errors(), [])

    def test_disabled_features_do_not_require_sandbox(self):
        config.AUTH_MODE = "off"
        config.AGENT_ENABLED = False
        config.TERMINAL_ENABLED = False
        config.AGENT_APPROVAL_MODE = "off"
        config.OPENCODE_AUTO_APPROVE = False
        config.SANDBOX_COMMAND = ()
        self.assertEqual(config.execution_security_errors(), [])

    def test_sandbox_wrapper_is_required_and_prepended(self):
        procutil.SANDBOX_COMMAND = ()
        with self.assertRaises(RuntimeError):
            procutil.sandbox_wrap(["echo", "hello"])
        procutil.SANDBOX_COMMAND = ("docker", "--network", "none")
        self.assertEqual(
            procutil.sandbox_wrap(["echo", "hello"]),
            ["docker", "--network", "none", "echo", "hello"],
        )

    def test_unapproved_sandbox_runtime_is_rejected(self):
        procutil.SANDBOX_COMMAND = ("true",)
        with mock.patch("core.config.shutil.which", return_value="/usr/bin/true"):
            with self.assertRaises(RuntimeError):
                procutil.sandbox_wrap(["echo", "hello"])

    def test_dangerous_sandbox_flags_are_rejected(self):
        commands = [
            ("docker", "--privileged"),
            ("docker", "--privileged=true"),
            ("docker", "--network", "host"),
            ("docker", "--network=host"),
            ("docker", "--user", "root"),
            ("docker", "--user=root"),
            ("docker", "--volume", "/:/"),
            ("docker", "-v", "/:/host"),
            ("docker", "--volume=/:/host"),
            ("docker", "--mount", "type=bind,src=/,dst=/"),
        ]
        for command in commands:
            with self.subTest(command=command):
                procutil.SANDBOX_COMMAND = command
                with self.assertRaises(RuntimeError):
                    procutil.sandbox_wrap(["echo", "hello"])

    def test_safe_sandbox_flag_forms_are_allowed(self):
        for command in (
            ("docker", "--network", "none"),
            ("docker", "--user", "1000"),
            ("docker", "--privileged=false"),
        ):
            with self.subTest(command=command):
                procutil.SANDBOX_COMMAND = command
                self.assertEqual(
                    procutil.sandbox_wrap(["echo", "hello"]),
                    [*command, "echo", "hello"],
                )

    def test_sandbox_env_uses_allowlist_and_private_home(self):
        sensitive = {
            "HOME": "/private/home",
            "SSH_AUTH_SOCK": "/private/ssh-agent.sock",
            "AWS_SECRET_ACCESS_KEY": "/private/aws-secret",
            "AWS_CONFIG_FILE": "/private/aws-config",
            "AWS_SHARED_CREDENTIALS_FILE": "/private/aws-credentials",
            "AZURE_CLIENT_SECRET": "/private/azure-secret",
            "GITHUB_API_TOKEN": "/private/github-token",
            "CUSTOM_TEST_VALUE": "should-not-pass",
        }
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
                os.environ, sensitive, clear=False):
            procutil.AGENT_CWD = td
            env = procutil.sandbox_env()
            for key in sensitive:
                if key != "HOME":
                    self.assertNotIn(key, env)
            self.assertNotEqual(env["HOME"], "/private/home")
            home = Path(env["HOME"])
            self.assertTrue(home.is_dir())
            self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
            self.assertIn("PATH", env)

    def test_unsandboxed_profiles_retain_real_home(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
                os.environ, {"HOME": "/private/home"}, clear=False):
            procutil.AGENT_CWD = td
            for level in ("user", "admin", "root"):
                with self.subTest(level=level):
                    procutil.AGENT_PERMISSION_LEVEL = level
                    procutil.TERMINAL_PERMISSION_LEVEL = level
                    self.assertEqual(procutil.sandbox_env("agent")["HOME"],
                                     "/private/home")
                    self.assertEqual(terminal_mod.terminal_env(td)["HOME"],
                                     "/private/home")


if __name__ == "__main__":
    unittest.main()
