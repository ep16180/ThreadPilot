#!/usr/bin/env python3
"""Regression tests for private runtime files and log redaction."""
import logging
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.fsutil import ensure_private_dir, touch_private, write_private
from core.privacy import PrivacyFormatter, redact_text


class PrivateFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._umask = os.umask(0)

    def tearDown(self):
        os.umask(self._umask)
        self._tmp.cleanup()

    def test_write_private_is_atomic_and_tightens_existing_file(self):
        path = self.root / "state.json"
        path.write_text("old")
        path.chmod(0o644)
        write_private(path, "new")
        self.assertEqual(path.read_text(), "new")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_write_private_creates_0600_under_permissive_umask(self):
        path = self.root / "token.json"
        write_private(path, "secret")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_touch_private_preserves_log_content(self):
        path = self.root / "agent.log"
        path.write_text("existing entry\n")
        path.chmod(0o644)
        touch_private(path)
        self.assertEqual(path.read_text(), "existing entry\n")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_private_directory_is_0700_under_permissive_umask(self):
        path = self.root / "attachments"
        ensure_private_dir(path)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)

    def test_chmod_failure_is_not_silently_ignored(self):
        path = self.root / "state.json"
        with mock.patch("core.fsutil.os.chmod", side_effect=OSError("denied")):
            with self.assertRaises(OSError):
                write_private(path, "secret")

    def test_log_formatter_redacts_addresses_and_credentials(self):
        record = logging.LogRecord(
            "test", logging.INFO, __file__, 1,
            "sender=person@example.com token=very-secret", (), None)
        rendered = PrivacyFormatter("%(message)s").format(record)
        self.assertNotIn("person@example.com", rendered)
        self.assertNotIn("very-secret", rendered)
        self.assertIn("[redacted-email]", rendered)
        self.assertIn("token=[redacted]", rendered)
        self.assertEqual(redact_text("no private data"), "no private data")

    def test_oauth_json_and_bearer_credentials_are_redacted(self):
        samples = (
            ("refresh_token=refresh-secret", "refresh-secret"),
            ("access_token: access-secret", "access-secret"),
            ("client_secret=\"client-secret\"", "client-secret"),
            ("\"refresh_token\": \"json-secret\"", "json-secret"),
            ("authorization=Bearer bearer-secret", "bearer-secret"),
            ("authorization: Basic basic-secret", "basic-secret"),
            ("authorization=Bearer first-secret second-secret", "second-secret"),
        )
        for sample, forbidden in samples:
            with self.subTest(sample=sample):
                rendered = redact_text(sample)
                self.assertNotIn(forbidden, rendered)
                self.assertIn("[redacted]", rendered)


if __name__ == "__main__":
    unittest.main()
