#!/usr/bin/env python3
"""Focused regressions for update, panel, DKIM, image, and browser hardening."""
import http.cookiejar
import ipaddress
import json
import select
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from admin import panel
from agents import pinned_proxy
from agents.browser import BrowserError, URLValidator
from agents.pinned_proxy import PinnedProxy
from core import dkim_verify, sanitize, version


class _FakeGit:
    def __init__(self, pin, head=None):
        self.pin = pin
        self.head = head or "0" * 40
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args == ("status", "--porcelain"):
            return ""
        if args == ("rev-parse", "HEAD"):
            return self.head
        if args[0] == "rev-parse" and args[1].endswith("^{commit}"):
            return self.pin
        return ""


class _MissingLockGit(_FakeGit):
    def __call__(self, *args):
        if args and args[0] == "cat-file":
            raise RuntimeError("requirements.lock is absent")
        return super().__call__(*args)


class _FakeDKIMModule:
    def __init__(self, signatures, results):
        self.signatures = signatures
        self.results = results

    def parse_tag_value(self, header):
        fields = {}
        for item in header.split(b";"):
            if b"=" in item:
                key, value = item.split(b"=", 1)
                fields[key.strip()] = value.strip()
        return fields

    def DKIM(self, raw):
        module = self

        class Verifier:
            headers = [(b"DKIM-Signature", item) for item in module.signatures]

            def verify(self, idx=0):
                return module.results[idx]

        return Verifier()


class _LoopbackValidator:
    def validate(self, raw_url, **kwargs):
        parts = urlsplit(raw_url)
        return {
            "port": parts.port or (443 if parts.scheme == "https" else 80),
            "addresses": (ipaddress.ip_address("127.0.0.1"),),
        }


class HardeningTests(unittest.TestCase):
    def test_update_requires_full_commit_pin_before_fetch(self):
        with tempfile.TemporaryDirectory() as td:
            git = _FakeGit("a" * 40)
            with self.assertRaises(RuntimeError):
                version.run_auto_update(root=Path(td), git=git,
                                        expected_commit="main")
            self.assertNotIn(("fetch", "origin"), git.calls)
            self.assertIsNone(version.normalize_update_commit("main"))
            self.assertEqual(version.normalize_update_commit("A" * 40), "a" * 40)

    def test_update_refuses_pinned_commit_without_lockfile(self):
        with tempfile.TemporaryDirectory() as td:
            git = _MissingLockGit("a" * 40)
            with self.assertRaises(RuntimeError):
                version.run_auto_update(root=Path(td), git=git,
                                        expected_commit="a" * 40)
            self.assertFalse(any(call and call[0] == "merge" for call in git.calls))

    def test_noop_update_still_requires_lockfile(self):
        with tempfile.TemporaryDirectory() as td:
            git = _MissingLockGit("a" * 40, head="a" * 40)
            with self.assertRaises(RuntimeError):
                version.run_auto_update(root=Path(td), git=git,
                                        expected_commit="a" * 40)
            self.assertFalse(any(call and call[0] == "merge" for call in git.calls))

    def test_panel_dry_run_requires_lock_in_pinned_commit(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(panel.core_version, "configured_update_commit",
                                  return_value="a" * 40), \
                mock.patch.object(panel, "_run") as run:
            run.side_effect = [
                mock.Mock(returncode=0, stdout="", stderr=""),
                mock.Mock(returncode=1, stdout="", stderr="missing"),
            ]
            ok, message, _ = panel.run_update(Path(td), dry_run=True)
            self.assertFalse(ok)
            self.assertIn("requirements.lock", message)
            self.assertEqual(run.call_count, 2)

    def test_panel_cookies_are_secure_only_for_https(self):
        self.assertIn("Secure", panel.session_cookie("token"))
        self.assertIn("Secure", panel.cleared_cookie())
        self.assertNotIn("Secure", panel.session_cookie("token", secure=False))
        self.assertNotIn("Secure", panel.cleared_cookie(secure=False))

    def test_dkim_requires_valid_matching_from_domain_signature(self):
        raw = (b"From: sender@example.com\r\n"
               b"DKIM-Signature: d=example.com; h=from:subject; s=x; b=x\r\n"
               b"\r\nbody")
        matching = [b"d=example.com; h=from:subject; s=x; b=x"]
        with mock.patch.object(dkim_verify, "dkim", _FakeDKIMModule(matching, [True])):
            self.assertEqual(dkim_verify.verify(raw), (True, ""))
        mixed = [
            b"d=other.example; h=from:subject; s=x; b=x",
            b"d=example.com; h=from:subject; s=x; b=x",
        ]
        with mock.patch.object(dkim_verify, "dkim", _FakeDKIMModule(mixed, [True, False])):
            self.assertFalse(dkim_verify.verify(raw)[0])
        unsigned_from = [b"d=example.com; h=subject; s=x; b=x"]
        with mock.patch.object(dkim_verify, "dkim", _FakeDKIMModule(unsigned_from, [True])):
            self.assertFalse(dkim_verify.verify(raw)[0])
        multiple_mailboxes = raw.replace(
            b"From: sender@example.com",
            b"From: sender@example.com, attacker@other.example")
        with mock.patch.object(dkim_verify, "dkim", _FakeDKIMModule(matching, [True])):
            self.assertFalse(dkim_verify.verify(multiple_mailboxes)[0])

    def test_remote_images_require_explicit_opt_in(self):
        source = '<img src="https://tracker.example/pixel"><img src="cid:chart">'
        default = sanitize.sanitize_html(source)
        self.assertNotIn("tracker.example", default)
        self.assertIn("cid:chart", default)
        opted_in = sanitize.sanitize_html(source, allow_remote_images=True)
        self.assertIn("https://tracker.example/pixel", opted_in)

    def test_request_target_and_connect_authority_validation(self):
        for url in ("https://public.example/%zz", "https://public.example/\x80"):
            with self.subTest(url=url), self.assertRaises(BrowserError):
                URLValidator().validate(url)
        for target in ("localhost:1234/path", "localhost", "localhost:",
                       "localhost:abc", "localhost:0", "::1:443"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                pinned_proxy._validate_connect_authority(target)
        for target in ("localhost:443", "[::1]:443"):
            with self.subTest(target=target):
                pinned_proxy._validate_connect_authority(target)

    def test_start_line_grammar_is_strict(self):
        for line in (b"GET\t/\tHTTP/1.1", b"GET / HTTP/1.1\t", b"GET  / HTTP/1.1",
                     b"GET /\x80 HTTP/1.1"):
            with self.subTest(line=line), self.assertRaises(ValueError):
                pinned_proxy._request_parts(line)
        for line in (b"NOTHTTP 200 OK", b"HTTP/1.1\t200 OK", b"HTTP/1.1 20 OK",
                     b"HTTP/1.1 200", b"HTTP/1.1 999 OK", b"HTTP/1.1 000 OK"):
            with self.subTest(line=line), self.assertRaises(OSError):
                pinned_proxy._status_code(line)
        self.assertEqual(pinned_proxy._status_code(b"HTTP/1.1 200 OK"), 200)
        self.assertEqual(pinned_proxy._request_parts(b"GET / HTTP/1.1")[0], b"GET")

    def test_chunk_size_and_trailer_grammar_is_strict(self):
        for data in (b"1\n\r\nA\r\n0\r\n\r\n", b"1;foo=bar\r\nA\r\n0\r\n\r\n"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                pinned_proxy._chunked_response_end(data)
        for data in (b"0\r\nContent-Length: 6\r\n\r\nSECOND",
                     b"0\r\nTransfer-Encoding: chunked\r\n\r\n"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                pinned_proxy._chunked_response_end(data)
        end = pinned_proxy._chunked_response_end(b"0\r\nX-Test: ok\r\n\r\nSECOND")
        self.assertEqual(end, len(b"0\r\nX-Test: ok\r\n\r\n"))

    def test_host_header_requires_authority_only(self):
        validated = {"host": "example.com", "port": 80}
        for host in (b"evil.com@example.com", b"example.com/path",
                     b"example.com:bad", b"example.com:", b"example.com:0"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                pinned_proxy._check_host_header(
                    [b"host: " + host], "http://example.com/", validated)
        pinned_proxy._check_host_header(
            [b"host: example.com"], "http://example.com/", validated)

    def test_connect_proxy_uses_validated_numeric_ip(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        upstream_port = listener.getsockname()[1]
        received = []

        def upstream():
            connection, _ = listener.accept()
            with connection:
                received.append(connection.recv(4))
                connection.sendall(b"PONG")
            listener.close()

        thread = threading.Thread(target=upstream, daemon=True)
        thread.start()
        with PinnedProxy(_LoopbackValidator(), timeout=5) as options:
            proxy_port = urlsplit(options["server"]).port
            client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
            with client:
                client.sendall((
                    f"CONNECT localhost:{upstream_port} HTTP/1.1\r\n"
                    f"Host: localhost:{upstream_port}\r\n\r\n"
                ).encode())
                response = b""
                while b"\r\n\r\n" not in response:
                    response += client.recv(4096)
                self.assertIn(b"200 Connection Established", response)
                client.sendall(b"PING")
                self.assertEqual(client.recv(4), b"PONG")
        thread.join(timeout=5)
        self.assertEqual(received, [b"PING"])
        self.assertFalse(thread.is_alive())

    def test_plain_http_proxy_rewrites_and_pins_request(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        upstream_port = listener.getsockname()[1]
        received = []

        def upstream():
            connection, _ = listener.accept()
            with connection:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += connection.recv(4096)
                received.append(data)
                connection.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                    b"Connection: close\r\n\r\nOK")
            listener.close()

        thread = threading.Thread(target=upstream, daemon=True)
        thread.start()
        with PinnedProxy(_LoopbackValidator(), timeout=5) as options:
            proxy_port = urlsplit(options["server"]).port
            client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
            with client:
                client.sendall((
                    f"GET http://localhost:{upstream_port}/path?q=1 HTTP/1.1\r\n"
                    f"Host: localhost:{upstream_port}\r\n"
                    "Proxy-Connection: keep-alive\r\n\r\n").encode())
                response = b""
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response += chunk
        thread.join(timeout=5)
        self.assertIn(b"200 OK", response)
        self.assertTrue(response.endswith(b"OK"))
        self.assertIn(b"GET /path?q=1 HTTP/1.1", received[0])
        self.assertNotIn(b"Proxy-Connection", received[0])
        self.assertFalse(thread.is_alive())

    def test_chunked_response_discards_pipelined_second_response(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        upstream_port = listener.getsockname()[1]

        def upstream():
            connection, _ = listener.accept()
            with connection:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += connection.recv(4096)
                connection.sendall(
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
                    b"Connection: keep-alive\r\n\r\n"
                    b"1\r\nA\r\n0\r\n\r\n"
                    b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nSECOND")
            listener.close()

        thread = threading.Thread(target=upstream, daemon=True)
        thread.start()
        with PinnedProxy(_LoopbackValidator(), timeout=5) as options:
            proxy_port = urlsplit(options["server"]).port
            client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
            with client:
                client.sendall((
                    f"GET http://localhost:{upstream_port}/ HTTP/1.1\r\n"
                    f"Host: localhost:{upstream_port}\r\n\r\n").encode())
                response = b""
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response += chunk
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(response.count(b"HTTP/1.1 200 OK"), 1)
        self.assertNotIn(b"SECOND", response)
        self.assertTrue(response.endswith(b"0\r\n\r\n"))

    def test_fragmented_response_withholds_head_until_complete(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        upstream_port = listener.getsockname()[1]
        first_sent = threading.Event()

        def upstream():
            connection, _ = listener.accept()
            with connection:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += connection.recv(4096)
                connection.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n12345")
                first_sent.set()
                threading.Event().wait(0.4)
                connection.sendall(b"67890")
            listener.close()

        thread = threading.Thread(target=upstream, daemon=True)
        thread.start()
        with PinnedProxy(_LoopbackValidator(), timeout=5) as options:
            proxy_port = urlsplit(options["server"]).port
            client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
            with client:
                client.sendall((
                    f"GET http://localhost:{upstream_port}/ HTTP/1.1\r\n"
                    f"Host: localhost:{upstream_port}\r\n\r\n").encode())
                self.assertTrue(first_sent.wait(2))
                ready, _, _ = select.select([client], [], [], 0.1)
                self.assertFalse(ready, "response head arrived before body completed")
                response = b""
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response += chunk
        thread.join(timeout=5)
        self.assertTrue(response.endswith(b"1234567890"))

    def test_content_length_response_discards_pipelined_response(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        upstream_port = listener.getsockname()[1]

        def upstream():
            connection, _ = listener.accept()
            with connection:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += connection.recv(4096)
                connection.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK"
                    b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nSECOND")
            listener.close()

        thread = threading.Thread(target=upstream, daemon=True)
        thread.start()
        with PinnedProxy(_LoopbackValidator(), timeout=5) as options:
            proxy_port = urlsplit(options["server"]).port
            client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
            with client:
                client.sendall((
                    f"GET http://localhost:{upstream_port}/ HTTP/1.1\r\n"
                    f"Host: localhost:{upstream_port}\r\n\r\n").encode())
                response = b""
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response += chunk
        thread.join(timeout=5)
        self.assertEqual(response.count(b"HTTP/1.1 200 OK"), 1)
        self.assertNotIn(b"SECOND", response)
        self.assertTrue(response.endswith(b"OK"))

    def test_chunked_response_cap_is_enforced(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        upstream_port = listener.getsockname()[1]

        def upstream():
            connection, _ = listener.accept()
            with connection:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += connection.recv(4096)
                connection.sendall(
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                    b"10\r\n0123456789abcdef\r\n0\r\n\r\n")
            listener.close()

        thread = threading.Thread(target=upstream, daemon=True)
        thread.start()
        with mock.patch("agents.pinned_proxy._MAX_RESPONSE_BODY_BYTES", 8), \
                PinnedProxy(_LoopbackValidator(), timeout=5) as options:
            proxy_port = urlsplit(options["server"]).port
            client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
            with client:
                client.sendall((
                    f"GET http://localhost:{upstream_port}/ HTTP/1.1\r\n"
                    f"Host: localhost:{upstream_port}\r\n\r\n").encode())
                response = b""
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response += chunk
        thread.join(timeout=5)
        self.assertIn(b"403 Forbidden", response)
        self.assertNotIn(b"200 OK", response)
        self.assertNotIn(b"0123456789abcdef", response)

    def test_bare_lf_header_is_rejected(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(1)
        upstream_port = listener.getsockname()[1]
        received = []

        def upstream():
            try:
                connection, _ = listener.accept()
                with connection:
                    data = b""
                    while b"\r\n\r\n" not in data:
                        data += connection.recv(4096)
                    received.append(data)
                    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
            except socket.timeout:
                pass
            finally:
                listener.close()

        thread = threading.Thread(target=upstream, daemon=True)
        thread.start()
        with PinnedProxy(_LoopbackValidator(), timeout=5) as options:
            proxy_port = urlsplit(options["server"]).port
            client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
            with client:
                client.sendall((
                    f"POST http://localhost:{upstream_port}/ HTTP/1.1\r\n"
                    f"Host: localhost:{upstream_port}\r\n"
                    "X-Test: ok\nBad Name: x\r\nContent-Length: 0\r\n\r\n").encode())
                response = b""
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response += chunk
        thread.join(timeout=3)
        self.assertIn(b"403 Forbidden", response)
        self.assertEqual(received, [])

    def test_malformed_chunk_trailers_are_rejected(self):
        cases = (
            b"0\r\nBad Trailer\r\n\r\n",
            b"0\r\nHTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nSECOND",
        )
        for body in cases:
            with self.subTest(body=body):
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                upstream_port = listener.getsockname()[1]

                def upstream():
                    connection, _ = listener.accept()
                    with connection:
                        data = b""
                        while b"\r\n\r\n" not in data:
                            data += connection.recv(4096)
                        connection.sendall(
                            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + body)
                    listener.close()

                thread = threading.Thread(target=upstream, daemon=True)
                thread.start()
                with PinnedProxy(_LoopbackValidator(), timeout=5) as options:
                    proxy_port = urlsplit(options["server"]).port
                    client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
                    with client:
                        client.sendall((
                            f"GET http://localhost:{upstream_port}/ HTTP/1.1\r\n"
                            f"Host: localhost:{upstream_port}\r\n\r\n").encode())
                        response = b""
                        while True:
                            chunk = client.recv(4096)
                            if not chunk:
                                break
                            response += chunk
                thread.join(timeout=5)
                self.assertIn(b"403 Forbidden", response)
                self.assertNotIn(b"200 OK", response)
                self.assertNotIn(b"SECOND", response)

    def test_invalid_request_content_length_is_rejected(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(1)
        upstream_port = listener.getsockname()[1]
        received = []

        def upstream():
            try:
                connection, _ = listener.accept()
                with connection:
                    data = b""
                    while b"\r\n\r\n" not in data:
                        data += connection.recv(4096)
                    received.append(data)
                    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
            except socket.timeout:
                pass
            finally:
                listener.close()

        thread = threading.Thread(target=upstream, daemon=True)
        thread.start()
        with PinnedProxy(_LoopbackValidator(), timeout=5) as options:
            proxy_port = urlsplit(options["server"]).port
            client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
            with client:
                client.sendall((
                    f"POST http://localhost:{upstream_port}/ HTTP/1.1\r\n"
                    f"Host: localhost:{upstream_port}\r\n"
                    "Content-Length: +4\r\n\r\nTEST").encode())
                response = b""
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response += chunk
        thread.join(timeout=3)
        self.assertIn(b"403 Forbidden", response)
        self.assertEqual(received, [])

    def test_invalid_response_framing_is_rejected_before_headers(self):
        cases = (
            b"Content-Length: nope\r\n",
            b"Content-Length: -1\r\n",
            b"Transfer-Encoding: gzip\r\nContent-Length: 4\r\n",
            b"Transfer-Encoding: chunked\r\nContent-Length: 4\r\n",
            b"Content-Length: 4\r\nContent-Length: 4\r\n",
            b"Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n",
            b"Content-Length : 4\r\nTransfer-Encoding: chunked\r\n",
            b"Content-Length: 4\r\n Transfer-Encoding: chunked\r\n",
        )
        for framing in cases:
            with self.subTest(framing=framing):
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                upstream_port = listener.getsockname()[1]

                def upstream():
                    connection, _ = listener.accept()
                    with connection:
                        data = b""
                        while b"\r\n\r\n" not in data:
                            data += connection.recv(4096)
                        connection.sendall(
                            b"HTTP/1.1 200 OK\r\n" + framing + b"\r\nBAD!")
                    listener.close()

                thread = threading.Thread(target=upstream, daemon=True)
                thread.start()
                with PinnedProxy(_LoopbackValidator(), timeout=5) as options:
                    proxy_port = urlsplit(options["server"]).port
                    client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
                    with client:
                        client.sendall((
                            f"GET http://localhost:{upstream_port}/ HTTP/1.1\r\n"
                            f"Host: localhost:{upstream_port}\r\n\r\n").encode())
                        response = b""
                        while True:
                            chunk = client.recv(4096)
                            if not chunk:
                                break
                            response += chunk
                thread.join(timeout=5)
                self.assertIn(b"403 Forbidden", response)
                self.assertNotIn(b"200 OK", response)
                self.assertNotIn(b"BAD!", response)

    def test_unbounded_response_is_rejected(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        upstream_port = listener.getsockname()[1]

        def upstream():
            connection, _ = listener.accept()
            with connection:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += connection.recv(4096)
                connection.sendall(
                    b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"
                    b"UNBOUNDED-SECOND-RESPONSE")
            listener.close()

        thread = threading.Thread(target=upstream, daemon=True)
        thread.start()
        with PinnedProxy(_LoopbackValidator(), timeout=5) as options:
            proxy_port = urlsplit(options["server"]).port
            client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
            with client:
                client.sendall((
                    f"GET http://localhost:{upstream_port}/ HTTP/1.1\r\n"
                    f"Host: localhost:{upstream_port}\r\n\r\n").encode())
                response = b""
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response += chunk
        thread.join(timeout=5)
        self.assertIn(b"403 Forbidden", response)
        self.assertNotIn(b"UNBOUNDED-SECOND-RESPONSE", response)

    def test_persistent_plain_http_does_not_forward_second_request(self):
        class RecordingValidator(_LoopbackValidator):
            def __init__(self):
                self.seen = []

            def validate(self, raw_url, **kwargs):
                self.seen.append(raw_url)
                return super().validate(raw_url, **kwargs)

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        upstream_port = listener.getsockname()[1]
        received = []

        def upstream():
            connection, _ = listener.accept()
            with connection:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += connection.recv(4096)
                received.append(data)
                connection.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                    b"Connection: keep-alive\r\n\r\nOK")
                connection.settimeout(3)
                try:
                    extra = connection.recv(4096)
                    if extra:
                        received.append(extra)
                except socket.timeout:
                    pass
            listener.close()

        thread = threading.Thread(target=upstream, daemon=True)
        thread.start()
        validator = RecordingValidator()
        with PinnedProxy(validator, timeout=5) as options:
            proxy_port = urlsplit(options["server"]).port
            client = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
            with client:
                client.sendall((
                    f"GET http://localhost:{upstream_port}/one HTTP/1.1\r\n"
                    f"Host: localhost:{upstream_port}\r\n"
                    "Connection: keep-alive\r\n\r\n").encode())
                response = b""
                while not response.endswith(b"OK"):
                    response += client.recv(4096)
                try:
                    client.sendall((
                        f"GET http://localhost:{upstream_port}/two HTTP/1.1\r\n"
                        f"Host: localhost:{upstream_port}\r\n\r\n").encode())
                    client.settimeout(1)
                    client.recv(4096)
                except (OSError, socket.timeout):
                    pass
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(received), 1)
        self.assertIn(b"/one", received[0])
        self.assertNotIn(b"/two", b"".join(received))
        self.assertFalse(any("/two" in url for url in validator.seen))

    def test_logout_requires_authentication_and_csrf(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config.json").write_text(json.dumps({"panel_password": "pw"}))
            server = panel.ThreadingHTTPServer(
                ("127.0.0.1", 0), panel.make_handler(root, None))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"

            def request(path, data=None, headers=None):
                req = urllib.request.Request(base + path, data=data, headers=headers or {})
                try:
                    with urllib.request.urlopen(req, timeout=5) as response:
                        return response.status, dict(response.headers), response.read()
                except urllib.error.HTTPError as exc:
                    return exc.code, dict(exc.headers), exc.read()

            try:
                code, headers, body = request(
                    "/api/login", data=json.dumps({"password": "pw"}).encode(),
                    headers={"Content-Type": "application/json"})
                self.assertEqual(code, 200)
                cookie = headers["Set-Cookie"].split(";", 1)[0]
                csrf = json.loads(body)["csrf"]
                code, _, _ = request("/api/logout", data=b"{}", headers={"Cookie": cookie})
                self.assertEqual(code, 403)
                token = cookie.split("=", 1)[1]
                self.assertTrue(panel.session_valid(token))
                code, headers, _ = request(
                    "/api/logout", data=b"{}",
                    headers={"Cookie": cookie, "X-CSRF-Token": csrf})
                self.assertEqual(code, 200)
                self.assertNotIn("Secure", headers["Set-Cookie"])
                self.assertFalse(panel.session_valid(token))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_http_login_cookie_jar_authenticates_dashboard(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config.json").write_text(json.dumps({"panel_password": "pw"}))
            server = panel.ThreadingHTTPServer(
                ("127.0.0.1", 0), panel.make_handler(root, None))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            jar = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(
                urllib.request.HTTPCookieProcessor(jar))
            try:
                request = urllib.request.Request(
                    base + "/api/login",
                    data=json.dumps({"password": "pw"}).encode(),
                    headers={"Content-Type": "application/json"}, method="POST")
                with opener.open(request, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                self.assertEqual(len(jar), 1)
                with opener.open(base + "/", timeout=5) as response:
                    body = response.read().decode()
                    self.assertEqual(response.status, 200)
                    self.assertIn('id="agent_enabled"', body)
                    self.assertNotIn('<form id="f"', body)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
