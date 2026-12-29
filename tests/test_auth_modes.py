#!/usr/bin/env python3
"""Offline tests for off/shared/thread/strict authentication modes."""
import base64
import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import authorizations, command_auth, command_tokens

SENDER = "sender@example.com"


def message(body="hello", subject="subject", **headers):
    msg = EmailMessage()
    msg["From"] = SENDER
    msg["Subject"] = subject
    msg.set_content(body)
    for key, value in headers.items():
        msg[key.replace("_", "-")] = value
    return msg


def record(token, scopes=None):
    return {
        "id": "tk-test",
        "sender": SENDER,
        "token_sha256": command_tokens.hash_secret(token),
        "scopes": scopes or ["agent", "terminal", "browse"],
        "created_at": 0,
        "expires_at": None,
        "revoked_at": None,
    }


class AuthModeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_auth_file = authorizations.AUTH_FILE
        authorizations.AUTH_FILE = Path(self._tmp.name) / "authorizations.json"

    def tearDown(self):
        authorizations.AUTH_FILE = self._old_auth_file
        self._tmp.cleanup()

    def test_off_and_shared_modes(self):
        msg = message("hello")
        auth, _ = command_auth.authenticate(
            msg, "t-off", SENDER, "hello", "subject", "<root>", "off", "", [], 3600)
        self.assertEqual(auth["mode"], "off")
        self.assertTrue(command_auth.has_scope(auth, "local"))
        self.assertFalse(command_auth.has_scope(auth, "agent"))
        self.assertFalse(command_auth.has_scope(auth, "terminal"))
        self.assertFalse(command_auth.has_scope(auth, "browse"))

        self.assertEqual(command_auth.authenticate(
            msg, "t-shared", SENDER, "hello", "subject", "<root>",
            "shared", "secret-token", [], 3600), (None, None))
        auth, _ = command_auth.authenticate(
            msg, "t-shared", SENDER, "hello secret-token", "subject", "<root>",
            "shared", "secret-token", [], 3600)
        self.assertEqual(auth["mode"], "shared")
        body, subject = command_auth.strip_credentials(
            "hello secret-token", "subject secret-token", "shared",
            "secret-token", [])
        self.assertNotIn("secret-token", body)
        self.assertNotIn("secret-token", subject)

    def test_thread_enrollment_then_capability_without_key(self):
        token = command_tokens.generate_token()
        records = [record(token)]
        first = message("do task " + token)
        auth, presented = command_auth.authenticate(
            first, "t-thread", SENDER, first.get_content().strip(), "subject",
            "<root>", "thread", "", records, 3600)
        self.assertIsNotNone(auth)
        self.assertEqual(presented, token)
        self.assertEqual(len(auth["capability"]), 64)
        body, _ = command_auth.strip_credentials(
            "do task " + token, "subject", "thread", "", records)
        self.assertNotIn(token, body)

        capability_id = authorizations.message_id(auth["capability"])
        reply = message("next task", In_Reply_To=capability_id)
        second, presented = command_auth.authenticate(
            reply, "t-thread", SENDER, "next task", "subject", "<next>",
            "thread", "", records, 3600)
        self.assertIsNotNone(second)
        self.assertEqual(second["capability"], auth["capability"])
        self.assertIsNone(presented)

        authorizations.revoke_thread("t-thread")
        third, _ = command_auth.authenticate(
            reply, "t-thread", SENDER, "next task", "subject", "<next>",
            "thread", "", records, 3600)
        self.assertIsNone(third)
        self.assertEqual(stat.S_IMODE(authorizations.AUTH_FILE.stat().st_mode), 0o600)

    def test_thread_scopes_are_enforced(self):
        token = command_tokens.generate_token()
        records = [record(token, ["agent"])]
        msg = message("run " + token)
        auth, _ = command_auth.authenticate(
            msg, "t-scope", SENDER, "run " + token, "subject", "<root>",
            "thread", "", records, 3600)
        self.assertTrue(command_auth.has_scope(auth, "local"))
        self.assertTrue(command_auth.has_scope(auth, "agent"))
        self.assertFalse(command_auth.has_scope(auth, "terminal"))
        self.assertFalse(command_auth.has_scope(auth, "browse"))

    def test_explicit_scopes_override_legacy_shared_key(self):
        token = command_tokens.generate_token()
        explicit = record(token, ["agent"])
        cfg = {
            "allowed_senders": [SENDER],
            "command_token": "legacy-shared-token",
            "command_tokens": [{
                "id": explicit["id"], "sender": SENDER,
                "token_sha256": explicit["token_sha256"],
                "scopes": explicit["scopes"], "created_at": 0,
                "expires_at": None, "revoked_at": None,
            }],
        }
        records = command_tokens.load_records(cfg, include_legacy=True)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["scopes"], ["agent"])
        self.assertNotIn("legacy_token", records[0])

    def test_strict_dkim_failure_is_fail_closed(self):
        with mock.patch.object(command_auth.dkim_verify, "verify",
                               return_value=(False, "invalid")) as verify:
            self.assertEqual(command_auth.verify_dkim(b"raw", "strict"),
                             (False, "invalid"))
            verify.assert_called_once_with(b"raw")
        with mock.patch.object(command_auth.dkim_verify, "verify") as verify:
            self.assertEqual(command_auth.verify_dkim(b"raw", "thread"), (True, ""))
            verify.assert_not_called()

    def test_per_sender_cli_generates_256_bit_hashed_key(self):
        config = Path(self._tmp.name) / "config.json"
        config.write_text(json.dumps({
            "allowed_senders": [SENDER], "command_tokens": []}))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            command_tokens.main(["generate", "--config", str(config),
                                 "--sender", SENDER, "--scopes", "agent,terminal"])
        saved = json.loads(config.read_text())
        saved_record = saved["command_tokens"][0]
        token = next(line.split("=", 1)[1] for line in output.getvalue().splitlines()
                     if line.startswith("token="))
        self.assertEqual(len(token), 64)
        self.assertEqual(len(bytes.fromhex(token)), 32)
        self.assertNotEqual(saved_record["token_sha256"], token)
        self.assertEqual(saved_record["token_sha256"], command_tokens.hash_secret(token))
        self.assertEqual(saved_record["scopes"], ["agent", "terminal"])
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        found, presented = command_tokens.find_token(
            [saved_record], SENDER, "run " + token.upper(), "")
        self.assertIsNotNone(found)
        self.assertEqual(presented, token.upper())


if __name__ == "__main__":
    unittest.main()
