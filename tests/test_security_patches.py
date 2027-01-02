#!/usr/bin/env python3
"""Regression tests for Round 1 & Round 2 security hardening patches."""
import email
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from admin import panel
from agents import approval_gate, procutil
from agents.browser import BrowserError, URLValidator, _is_disallowed_ip
from core import authorizations, command_tokens, config, dkim_verify, parse, privacy, version


def _load_gmail_and_commands():
    """Import gmail/commands even in stdlib-only environments."""
    stubs = {}
    try:
        from agents import commands
        from core import gmail
        return gmail, commands
    except ImportError:
        import types
        for name in ("google", "google.auth", "google.auth.transport",
                     "google.auth.transport.requests", "google.auth.exceptions",
                     "google.oauth2", "google.oauth2.credentials",
                     "google_auth_oauthlib", "google_auth_oauthlib.flow",
                     "googleapiclient", "googleapiclient.discovery"):
            if name not in sys.modules:
                mod = types.ModuleType(name)
                if name.endswith(".requests"):
                    mod.Request = object
                elif name.endswith(".exceptions"):
                    mod.RefreshError = Exception
                elif name.endswith(".credentials"):
                    mod.Credentials = object
                elif name.endswith(".flow"):
                    mod.InstalledAppFlow = object
                elif name.endswith(".discovery"):
                    mod.build = lambda *a, **kw: None
                stubs[name] = mod
                sys.modules[name] = mod
        try:
            from agents import commands
            from core import gmail
            return gmail, commands
        finally:
            for name in stubs:
                sys.modules.pop(name, None)


class SecurityPatchesTests(unittest.TestCase):
    def test_sandbox_rejects_bypass_flags_and_sensitive_mounts(self):
        with mock.patch("core.config.shutil.which", return_value="/usr/bin/docker"):
            bad_commands = (
                ("docker", "-u", "root"),
                ("docker", "-u0"),
                ("docker", "--user=0:0"),
                ("docker", "--user=1000:root"),
                ("docker", "--net", "host"),
                ("docker", "--uts=host"),
                ("docker", "--userns=host"),
                ("docker", "--cgroupns=host"),
                ("docker", "--pid=container:other"),
                ("docker", "--network=container:other"),
                ("docker", "--device=/dev/sda"),
                ("docker", "--cap-add=SYS_ADMIN"),
                ("docker", "--cap-add", "CAP_DAC_OVERRIDE"),
                ("docker", "-v", "/var/run/docker.sock:/var/run/docker.sock"),
                ("docker", "-v/:/host"),
                ("docker", "--volume", "/proc:/host_proc"),
                ("docker", "--volume", "/etc:/host_etc"),
                ("docker", "--mount", "type=bind,src=/root,dst=/r"),
                ("docker", "--security-opt", "no-new-privileges:false"),
                ("docker", "--security-opt", "label=disable"),
                ("docker", "--bind", "/tmp/x", "/"),
                ("docker", "--dev-bind", "/tmp/x", "/"),
            )
            for cmd in bad_commands:
                with self.subTest(cmd=cmd):
                    self.assertIsNotNone(config.validate_sandbox_command(cmd))
            for good in (
                ("docker", "--network", "none", "--user", "1000:1000"),
                ("docker", "--cap-add", "NET_BIND_SERVICE"),
            ):
                with self.subTest(good=good):
                    self.assertIsNone(config.validate_sandbox_command(good))

    def test_load_config_rejects_non_object_and_non_positive_nums(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text('["not", "an", "object"]')
            with self.assertRaises(SystemExit):
                config.load_config(cfg_path)
            cfg_path.write_text('{"poll_seconds": 0}')
            with self.assertRaises(SystemExit):
                config.load_config(cfg_path)
            cfg_path.write_text('{"panel_url": "https://example.com\\nX-Inject: 1"}')
            with self.assertRaises(SystemExit):
                config.load_config(cfg_path)

    def test_dkim_rejects_body_length_limit_and_strips_h_whitespace(self):
        raw = (b"From: sender@example.com\r\n"
               b"DKIM-Signature: d=example.com; h= from : subject ; l=4; s=x; b=x\r\n"
               b"\r\nbodyEXTRA")

        class FakeDKIM:
            def parse_tag_value(self, header):
                return {k.strip(): v.strip() for p in header.split(b";")
                        if b"=" in p for k, v in [p.split(b"=", 1)]}

            def DKIM(self, _raw):
                class V:
                    headers = [(b"DKIM-Signature",
                                b"d=example.com; h= from : subject ; l=4; s=x; b=x")]

                    def verify(self, idx=0):
                        return True
                return V()

        with mock.patch.object(dkim_verify, "dkim", FakeDKIM()):
            self.assertFalse(dkim_verify.verify(raw)[0])

    def test_browser_blocks_nat64_multicast_reserved_and_cross_origin_local(self):
        import ipaddress
        for bad_ip in (
            "64:ff9b::127.0.0.1", "64:ff9b::169.254.169.254",
            "64:ff9b:1::10.0.0.1", "224.0.0.1", "ff02::1",
            "::ffff:127.0.0.1", "0.0.0.0", "169.254.169.254",
        ):
            with self.subTest(bad_ip=bad_ip):
                self.assertTrue(_is_disallowed_ip(ipaddress.ip_address(bad_ip)))
        self.assertFalse(_is_disallowed_ip(ipaddress.ip_address("8.8.8.8")))
        self.assertFalse(_is_disallowed_ip(ipaddress.ip_address("2606:4700:4700::1111")))

        validator = URLValidator(allow_local=True)
        with self.assertRaises(BrowserError):
            validator.validate("http://127.0.0.1:8760/api/status",
                               subresource_origin=("https", "example.com", 443))
        res = validator.validate("http://127.0.0.1:8760/app.js",
                                 subresource_origin=("http", "127.0.0.1", 8760))
        self.assertEqual(res["host"], "127.0.0.1")

    def test_parse_strict_sender_and_malformed_inputs(self):
        m_dup = email.message_from_string("From: a@example.com\nFrom: b@example.com\n\nhi")
        self.assertEqual(parse.extract_sender(m_dup), "")
        m_multi = email.message_from_string("From: a@example.com, b@example.com\n\nhi")
        self.assertEqual(parse.extract_sender(m_multi), "")
        m_ok = email.message_from_string("From: Alice <a@example.com>\n\nhi")
        self.assertEqual(parse.extract_sender(m_ok), "a@example.com")
        m_bad_cs = email.message_from_string(
            "Content-Type: text/plain; charset=no-such-charset\n\nhello")
        self.assertEqual(parse.extract_body(m_bad_cs), "hello")
        m_att = email.message_from_string(
            "MIME-Version: 1.0\nContent-Type: multipart/mixed; boundary=b\n\n"
            "--b\nContent-Disposition: attachment; filename=\"..\\\\..\\\\x.txt\"\n\ndata\n--b--\n")
        self.assertEqual(parse.extract_attachments(m_att), [("x.txt", b"data")])
        self.assertTrue(parse.message_has_token("prefix secret suffix", "", "secret"))
        self.assertFalse(parse.message_has_token("prefix nope suffix", "", "secret"))

    def test_authorizations_handles_malformed_rfc2047_header(self):
        m_ref = email.message_from_string("References: =?no-such-charset?Q?abc?=\n\n")
        self.assertEqual(list(authorizations._capabilities_in_message(m_ref)), [])

    def test_command_tokens_constant_time_legacy(self):
        records = [{"id": "leg", "sender": "a@example.com", "token_sha256": "0" * 64,
                    "scopes": ["agent"], "revoked_at": None, "expires_at": None,
                    "legacy_token": "supersecretvalue"}]
        rec, tok = command_tokens.find_token(records, "a@example.com", "hi supersecretvalue", "")
        self.assertIsNotNone(rec)
        self.assertEqual(tok, "supersecretvalue")
        rec, tok = command_tokens.find_token(records, "a@example.com", "hi wrong", "")
        self.assertIsNone(rec)

    def test_version_rejects_invalid_repo(self):
        self.assertIsNone(version.latest_release("evil/repo/../../etc"))
        self.assertIsNone(version.latest_release("owner/repo?foo=bar"))

    def test_approval_gate_and_sandbox_home_refuse_symlinks(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "target"
            target.mkdir()
            link = Path(td) / "link"
            link.symlink_to(target)
            with mock.patch.dict(os.environ, {"EMAIL_AGENT_APPROVALS_DIR": str(link)}), \
                    mock.patch("sys.stdin", io.StringIO("{}")):
                self.assertEqual(approval_gate.main(), 2)
            ws = Path(td) / "ws"
            ws.mkdir()
            (ws / ".sandbox-home").symlink_to(target)
            with self.assertRaises(OSError):
                procutil.ensure_sandbox_home(ws)

    def test_privacy_redacts_standalone_tokens_and_pem(self):
        samples = (
            ("ghp_" + "a" * 30, "ghp_"),
            ("github_pat_" + "b" * 30, "github_pat_"),
            ("AKIA" + "C" * 16, "AKIA"),
            ("ya29." + "d" * 30, "ya29."),
            ("-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----", "BEGIN PRIVATE KEY"),
            ("Bearer " + "e" * 20, "e" * 20),
        )
        for sample, forbidden in samples:
            with self.subTest(sample=sample[:20]):
                rendered = privacy.redact_text(sample)
                self.assertNotIn(forbidden, rendered)
                self.assertIn("[redacted]", rendered)

    def test_panel_hardening(self):
        for bad_int in (True, False, 10.5):
            with self.assertRaises(ValueError):
                panel._as_int(1, 100)(bad_int)
        self.assertEqual(panel._as_int(1, 100)(42), 42)
        self.assertIn("connect-src 'none'", panel.PREVIEW_CSP)
        self.assertIn("form-action 'none'", panel.PREVIEW_CSP)
        with tempfile.TemporaryDirectory() as td:
            secret = Path(td) / "secret.txt"
            secret.write_text("TOP SECRET\n")
            link = Path(td) / "agent.log"
            link.symlink_to(secret)
            self.assertEqual(panel.tail_lines(link), [])
            self.assertIsNone(panel.resolve_log_path(Path(td)))
            big = Path(td) / "big.log"
            big.write_bytes(b"A" * (3 * 1024 * 1024))
            lines = panel.tail_lines(big, count=10, max_bytes=1024)
            self.assertLessEqual(sum(len(ln) for ln in lines), 1024)

    def test_commands_cache_is_bounded(self):
        gmail_mod, commands_mod = _load_gmail_and_commands()
        cache = {}
        for i in range(commands_mod._MAX_CACHE_ENTRIES + 20):
            commands_mod._cache_listing(cache, f"t{i}", [])
        self.assertLessEqual(len(cache), commands_mod._MAX_CACHE_ENTRIES)
        self.assertEqual(gmail_mod._clean_header_value("Re:\r\nBcc: x"), "Re: Bcc: x")
        with self.assertRaises(ValueError):
            gmail_mod._walk_from_fd(-1, [".."])
        with self.assertRaises(ValueError):
            gmail_mod._walk_from_fd(-1, ["a/b"])
        self.assertEqual(gmail_mod._INLINE_IMAGE_MAX, 3 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
