"""Loopback HTTP proxy that pins every upstream connection to a validated IP.

The browser never resolves a target hostname itself. CONNECT and plain-HTTP
requests are validated by the caller's URLValidator, then the proxy opens a
socket directly to one of the validated addresses. TLS remains end-to-end;
the proxy does not decrypt or log page content.
"""
import ipaddress
import re
import select
import socket
import socketserver
import threading
import time
from urllib.parse import urlsplit

_MAX_HEADER_BYTES = 16 * 1024
_MAX_RESPONSE_BODY_BYTES = 64 * 1024 * 1024
_HEADER_NAME_RE = re.compile(br"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_REQUEST_LINE_RE = re.compile(
    br"([!#$%&'*+\-.^_`|~0-9A-Za-z]+) ([^\s]+) (HTTP/1\.[01])")
_STATUS_LINE_RE = re.compile(br"HTTP/1\.[01] ([0-9]{3}) [\x20-\x7e]*")
_FORBIDDEN_TRAILER_FIELDS = {
    b"content-length", b"transfer-encoding", b"host", b"connection",
    b"trailer", b"upgrade",
}


def _read_header(sock):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise OSError("incomplete proxy request")
        data += chunk
        if b"\r\n\r\n" not in data and len(data) > _MAX_HEADER_BYTES:
            raise OSError("proxy request headers too large")
    header, remainder = data.split(b"\r\n\r\n", 1)
    if len(header) > _MAX_HEADER_BYTES:
        raise OSError("proxy request headers too large")
    return header + b"\r\n\r\n", remainder


def _validate_header_lines(lines):
    """Reject folded fields, controls, and malformed names outright."""
    for line in lines:
        if not line:
            continue
        if any((byte < 32 and byte != 9) or byte == 127 for byte in line):
            raise ValueError("control character in HTTP header")
        if line[:1] in (b" ", b"\t") or b":" not in line:
            raise ValueError("folded or malformed HTTP header")
        name = line.split(b":", 1)[0]
        if not _HEADER_NAME_RE.fullmatch(name):
            raise ValueError("invalid HTTP header name")


def _request_parts(line):
    if any(byte < 32 or byte >= 127 for byte in line):
        raise ValueError("non-ASCII or control character in HTTP request line")
    match = _REQUEST_LINE_RE.fullmatch(line)
    if match is None:
        raise ValueError("invalid HTTP request line")
    return match.group(1), match.group(2), match.group(3)


def _status_code(line):
    if any(byte < 32 or byte == 127 for byte in line):
        raise OSError("control character in upstream status line")
    match = _STATUS_LINE_RE.fullmatch(line)
    if match is None:
        raise OSError("invalid upstream status line")
    status = int(match.group(1))
    if not 100 <= status <= 599:
        raise OSError("invalid upstream status code")
    return status


def _validate_connect_authority(target):
    """Require CONNECT authority-form host:port, never a URL/path."""
    if (not target or any(char.isspace() or ord(char) < 32 or ord(char) >= 127
                          or char in "/\\?#@%" for char in target)):
        raise ValueError("invalid CONNECT authority")
    if target.startswith("["):
        close = target.find("]")
        if close < 0:
            raise ValueError("invalid bracketed CONNECT host")
        host = target[1:close]
        remainder = target[close + 1:]
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            raise ValueError("invalid bracketed CONNECT host")
        if address.version != 6:
            raise ValueError("CONNECT IPv6 host must be bracketed")
        port_text = remainder[1:] if remainder.startswith(":") else ""
    else:
        if target.count(":") != 1:
            raise ValueError("CONNECT requires host:port")
        host, port_text = target.rsplit(":", 1)
        if not host:
            raise ValueError("empty CONNECT host")
    if not port_text.isdigit():
        raise ValueError("CONNECT requires a numeric port")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ValueError("invalid CONNECT port")
    try:
        parts = urlsplit("//" + target)
        parsed_port = parts.port
    except ValueError:
        raise ValueError("invalid CONNECT authority")
    if (parts.netloc != target or parts.path or parts.query or parts.fragment
            or parts.username or parts.password or parsed_port != port):
        raise ValueError("invalid CONNECT authority")


def _check_host_header(header_lines, target, validated):
    """Require one authority-only Host header matching the validated URL."""
    hosts = [line.split(b":", 1)[1].strip() for line in header_lines
             if line.startswith(b"host:")]
    if len(hosts) != 1:
        raise ValueError("expected one Host header")
    try:
        host_text = hosts[0].decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("invalid Host header")
    if (not host_text or host_text.endswith(":")
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127
                   or char in "/\\?#@%" for char in host_text)):
        raise ValueError("invalid Host authority")
    if host_text.count(":") > 1 and not host_text.startswith("["):
        raise ValueError("IPv6 Host authority must be bracketed")
    try:
        target_parts = urlsplit(target)
        host_parts = urlsplit("//" + host_text)
        port = host_parts.port
    except ValueError:
        raise ValueError("invalid Host authority")
    if (host_parts.netloc != host_text or not host_parts.hostname
            or host_parts.path or host_parts.query or host_parts.fragment
            or host_parts.username or host_parts.password):
        raise ValueError("invalid Host authority")
    expected_host = validated.get("host") or target_parts.hostname
    if not expected_host:
        raise ValueError("invalid Host header")
    if host_parts.hostname.lower().rstrip(".") != expected_host.lower().rstrip("."):
        raise ValueError("Host header does not match validated URL")
    host_port = 80 if port is None else port
    target_port = 80 if target_parts.port is None else target_parts.port
    if host_port != target_port:
        raise ValueError("Host port does not match validated URL")


def _chunked_response_end(data):
    """Return the first chunked body's end offset, or None if incomplete."""
    position = 0
    while True:
        line_end = data.find(b"\r\n", position)
        if line_end < 0:
            return None
        size_line = data[position:line_end]
        if any(byte < 32 or byte == 127 for byte in size_line):
            raise ValueError("control character in chunk size")
        if b";" in size_line:
            raise ValueError("chunk extensions are not supported")
        if not re.fullmatch(br"[0-9A-Fa-f]+", size_line):
            raise ValueError("invalid chunk size")
        size = int(size_line, 16)
        position = line_end + 2
        if size == 0:
            # Parse optional trailer fields strictly, then require the empty
            # line that terminates the chunked body.
            while True:
                line_end = data.find(b"\r\n", position)
                if line_end < 0:
                    return None
                line = data[position:line_end]
                if not line:
                    return line_end + 2
                _validate_header_lines([line])
                if line.split(b":", 1)[0].lower() in _FORBIDDEN_TRAILER_FIELDS:
                    raise ValueError("forbidden chunk trailer field")
                position = line_end + 2
        if len(data) < position + size + 2:
            return None
        if data[position + size:position + size + 2] != b"\r\n":
            raise ValueError("invalid chunk terminator")
        position += size + 2


class _ProxyHandler(socketserver.BaseRequestHandler):
    def handle(self):
        upstream = None
        try:
            self.request.settimeout(self.server.timeout)
            header, remainder = _read_header(self.request)
            first_line = header.split(b"\r\n", 1)[0]
            method, target, version = _request_parts(first_line)
            method = method.decode("ascii")
            target = target.decode("latin-1")
            version = version.decode("ascii")
            _validate_header_lines(header.split(b"\r\n")[1:])
            header_lines = [line.lower() for line in header.split(b"\r\n")]
            if (any(line.startswith(b"content-length:") for line in header_lines)
                    and any(line.startswith(b"transfer-encoding:")
                            for line in header_lines)):
                raise ValueError("ambiguous HTTP request framing")
            if method.upper() == "CONNECT":
                _validate_connect_authority(target)
                validated = self.server.validator.validate(
                    "https://" + target + "/")
                upstream = self._open(validated)
                if remainder:
                    upstream.sendall(remainder)
                # The 200 response belongs to the client, not the upstream.
                self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self._tunnel(upstream)
                return
            split = urlsplit(target)
            if split.scheme.lower() != "http" or split.fragment:
                raise ValueError("plain proxy requests must use fragment-free HTTP")
            validated = self.server.validator.validate(target)
            _check_host_header(header_lines, target, validated)
            body = self._request_body(header_lines, remainder)
            upstream = self._open(validated)
            path = split.path or "/"
            if split.query:
                path += "?" + split.query
            raw_lines = header.split(b"\r\n")
            request_line = f"{method} {path} {version}".encode("latin-1")
            headers = [line for line in raw_lines[1:]
                       if line and not line.lower().startswith(
                           (b"connection:", b"proxy-connection:"))]
            request_head = b"\r\n".join(
                [request_line, *headers, b"Connection: close", b"", b""])
            upstream.sendall(request_head + body)
            self._relay_response(upstream)
            return
        except Exception:
            try:
                self.request.sendall(
                    b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n"
                    b"Connection: close\r\n\r\n")
            except OSError:
                pass
        finally:
            if upstream is not None:
                try:
                    upstream.close()
                except OSError:
                    pass

    def _request_body(self, header_lines, remainder):
        """Read exactly one bounded request body; never forward pipelined bytes."""
        if any(line.startswith(b"transfer-encoding:") for line in header_lines):
            raise ValueError("chunked request bodies are not supported")
        lengths = [line.split(b":", 1)[1].strip() for line in header_lines
                   if line.startswith(b"content-length:")]
        if len(lengths) > 1:
            raise ValueError("multiple Content-Length headers")
        if lengths and not re.fullmatch(br"[0-9]+", lengths[0]):
            raise ValueError("invalid request Content-Length")
        length = int(lengths[0]) if lengths else 0
        if length > 16 * 1024 * 1024:
            raise ValueError("invalid request body length")
        data = remainder
        if len(data) > length:
            raise ValueError("pipelined data after request body")
        while len(data) < length:
            chunk = self.request.recv(min(65536, length - len(data)))
            if not chunk:
                raise OSError("incomplete request body")
            data += chunk
        return data

    def _relay_response(self, upstream):
        """Relay one response and close, never a persistent response stream."""
        head, remainder = _read_header(upstream)
        lines = head.split(b"\r\n")
        status = _status_code(lines[0])
        _validate_header_lines(lines[1:])
        headers = [line.lower() for line in lines[1:]]
        lengths = [line.split(b":", 1)[1].strip() for line in headers
                   if line.startswith(b"content-length:")]
        transfer_encodings = [line.split(b":", 1)[1].strip() for line in headers
                              if line.startswith(b"transfer-encoding:")]
        if len(lengths) > 1 or len(transfer_encodings) > 1:
            raise OSError("ambiguous upstream response framing")
        if lengths and transfer_encodings:
            raise OSError("ambiguous upstream response framing")
        if transfer_encodings and transfer_encodings[0].lower() != b"chunked":
            raise OSError("unsupported upstream transfer encoding")
        chunked = bool(transfer_encodings)
        length = None
        if lengths:
            if not re.fullmatch(br"[0-9]+", lengths[0]):
                raise OSError("invalid upstream Content-Length")
            length = int(lengths[0])
            if length > _MAX_RESPONSE_BODY_BYTES:
                raise OSError("upstream response body too large")
        no_body = 100 <= status < 200 or status in (204, 304)
        if not no_body and not lengths and not chunked:
            # Close-delimited bodies cannot be distinguished from a second
            # pipelined response. Fail closed instead of relaying them.
            raise OSError("unbounded upstream response framing")
        if no_body:
            self.request.sendall(head)
            return
        if chunked:
            data = remainder
            while True:
                end = _chunked_response_end(data)
                if end is not None:
                    if end > _MAX_RESPONSE_BODY_BYTES:
                        raise OSError("chunked response body too large")
                    # Relay only after the complete first response is valid;
                    # discard any second pipelined response that followed it.
                    self.request.sendall(head + data[:end])
                    return
                if len(data) > _MAX_RESPONSE_BODY_BYTES:
                    raise OSError("chunked response body too large")
                chunk = upstream.recv(65536)
                if not chunk:
                    raise OSError("incomplete chunked response")
                data += chunk
        body = remainder
        while len(body) < length:
            chunk = upstream.recv(min(65536, length - len(body)))
            if not chunk:
                raise OSError("incomplete upstream response body")
            body += chunk
        # Do not expose even a 200 head until the complete framed body is valid.
        self.request.sendall(head + body[:length])

    def _open(self, validated):
        addresses = validated.get("addresses") or ()
        if not addresses:
            raise OSError("no validated addresses")
        last_error = None
        for address in addresses:
            family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_STREAM)
            try:
                sock.settimeout(self.server.timeout)
                # Numeric IP connect: never pass the hostname back to DNS.
                sock.connect((str(address), validated["port"]))
                return sock
            except OSError as exc:
                last_error = exc
                sock.close()
        raise last_error or OSError("validated connection failed")

    def _tunnel(self, upstream):
        deadline = time.monotonic() + self.server.timeout
        sockets = (self.request, upstream)
        while time.monotonic() < deadline:
            readable, _, _ = select.select(sockets, (), (), 1)
            for source in readable:
                data = source.recv(65536)
                if not data:
                    return
                destination = upstream if source is self.request else self.request
                destination.sendall(data)


class _ProxyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class PinnedProxy:
    """Context manager returning Playwright proxy options for a validator."""

    def __init__(self, validator, timeout=30):
        self.validator = validator
        self.timeout = max(5, int(timeout))
        self.server = None
        self.thread = None

    def __enter__(self):
        self.server = _ProxyServer(("127.0.0.1", 0), _ProxyHandler)
        self.server.validator = self.validator
        self.server.timeout = self.timeout
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       name="email-agent-pinned-proxy", daemon=True)
        self.thread.start()
        return {
            "server": f"http://127.0.0.1:{self.server.server_address[1]}",
            # Override Chromium's implicit loopback proxy bypass so allowed
            # local test applications are pinned too.
            "bypass": "<-loopback>",
        }

    def __exit__(self, exc_type, exc, traceback):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)
