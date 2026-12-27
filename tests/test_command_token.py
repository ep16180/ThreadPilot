#!/usr/bin/env python3
"""Offline tests for cryptographic command-token generation."""
import base64
import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import command_token


class CommandTokenTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.config = Path(self._tmp.name) / "config.json"
        self.config.write_text(json.dumps({
            "allowed_senders": ["sender@example.com"],
            "command_token": None,
            "poll_seconds": 10,
        }))
        os.chmod(self.config, 0o600)

    def tearDown(self):
        self._tmp.cleanup()

    def test_generated_token_has_256_bits_of_randomness(self):
        token = command_token.generate_token()
        self.assertEqual(len(token), 43)
        self.assertEqual(len(base64.urlsafe_b64decode(token + "=")), 32)
        self.assertNotEqual(token, command_token.generate_token())

    def test_generate_rotates_token_and_preserves_other_settings(self):
        with contextlib.redirect_stdout(io.StringIO()):
            command_token.main(["generate", "--config", str(self.config)])
        first = json.loads(self.config.read_text())
        self.assertEqual(first["allowed_senders"], ["sender@example.com"])
        self.assertEqual(first["poll_seconds"], 10)
        self.assertEqual(len(base64.urlsafe_b64decode(first["command_token"] + "=")), 32)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        self.assertFalse(Path(str(self.config) + ".tmp").exists())

        with contextlib.redirect_stdout(io.StringIO()):
            command_token.main(["generate", "--config", str(self.config)])
        second = json.loads(self.config.read_text())
        self.assertNotEqual(first["command_token"], second["command_token"])

    def test_show_prints_the_configured_token(self):
        token = command_token.generate_token()
        cfg = json.loads(self.config.read_text())
        cfg["command_token"] = token
        self.config.write_text(json.dumps(cfg))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            command_token.main(["show", "--config", str(self.config)])
        self.assertEqual(output.getvalue().strip(), token)


if __name__ == "__main__":
    unittest.main()
