"""Isolated webpage capture for the /browse command.

The helper deliberately uses a fresh browser profile and no existing cookies or
authentication. URL and network policy are enforced before navigation and for
every request, including redirects and subresources. A loopback proxy pins each
upstream connection to the validated IP, and allowed WebSockets are mocked.
Webpage text is data, not instructions; this module never executes instructions
found in a page.
"""
import ipaddress
import logging
import os
import re
import socket
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from agents.pinned_proxy import PinnedProxy
from core import sanitize
from core.fsutil import ensure_private_dir, touch_private, write_private

log = logging.getLogger("email-agent")

_MAX_URL_CHARS = 2048
_MAX_TEXT_CHARS = 12000
_MAX_TITLE_CHARS = 200
_MAX_PAGE_DIMENSION = 16384
_LOCAL_HOSTNAMES = {"localhost", "127.0.0.1", "::1"}
_ARTIFACT_NAME_RE = re.compile(r"^[0-9a-f]{32}\.(?:png|txt)$")
_NAT64_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


def _is_disallowed_ip(address):
    """Return True for non-global, multicast, reserved, NAT64, or embedded private IPs."""
    if (not address.is_global or address.is_multicast or address.is_reserved
            or address.is_link_local or address.is_loopback
            or address.is_unspecified or address.is_private):
        return True
    if address.version == 6:
        if any(address in net for net in _NAT64_NETWORKS):
            return True
        if address.ipv4_mapped is not None and _is_disallowed_ip(address.ipv4_mapped):
            return True
        if address.sixtofour is not None and _is_disallowed_ip(address.sixtofour):
            return True
        if address.teredo is not None:
            server, client = address.teredo
            if _is_disallowed_ip(server) or _is_disallowed_ip(client):
                return True
    return False


class BrowserError(Exception):
    """A safe, user-presentable browser error (never includes page secrets)."""


def _normalize_host(value):
    host = str(value or "").strip().lower().rstrip(".")
    if not host or any(ch.isspace() for ch in host) or "/" in host or "@" in host:
        raise BrowserError("invalid allowed hostname")
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        raise BrowserError("invalid allowed hostname")


def _origin(parts):
    scheme = parts.scheme.lower()
    origin_scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
    try:
        host = parts.hostname
        if not host:
            raise BrowserError("invalid URL")
        host = host.encode("idna").decode("ascii").lower().rstrip(".")
        port = parts.port
        if port is None:
            port = 443 if origin_scheme == "https" else 80
    except (UnicodeError, ValueError):
        raise BrowserError("invalid URL")
    return origin_scheme, host, port


class URLValidator:
    """Validate initial URLs, redirects, and subresource requests.

    Public targets must resolve only to globally routable addresses. Local or
    private addresses require both `allow_local` and an explicit local hostname
    or `allowed_hosts` entry. Navigation to a different origin is blocked unless
    that host is explicitly allowed; public subresources remain renderable.
    """

    def __init__(self, allow_local=False, allowed_hosts=()):
        self.allow_local = bool(allow_local)
        self.allowed_hosts = {_normalize_host(h) for h in (allowed_hosts or ())}

    def validate(self, raw_url, navigation_origin=None, websocket=False,
                 subresource_origin=None):
        if not isinstance(raw_url, str) or not raw_url or len(raw_url) > _MAX_URL_CHARS:
            raise BrowserError("invalid URL")
        if (not raw_url.isascii() or "\\" in raw_url
                or any(ord(ch) < 33 or ord(ch) == 127 for ch in raw_url)
                or re.search(r"%(?![0-9A-Fa-f]{2})", raw_url)):
            raise BrowserError("invalid URL")
        try:
            parts = urlsplit(raw_url)
            hostname = parts.hostname
        except (ValueError, UnicodeError):
            raise BrowserError("invalid URL")
        raw_scheme = parts.scheme.lower()
        allowed_schemes = ("ws", "wss") if websocket else ("http", "https")
        if raw_scheme not in allowed_schemes or not hostname or "@" in parts.netloc:
            raise BrowserError("invalid URL scheme or embedded credentials")
        try:
            origin = _origin(parts)
        except BrowserError:
            raise
        scheme, host, port = origin
        if not 1 <= port <= 65535:
            raise BrowserError("invalid port")
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            raise BrowserError("hostname could not be resolved")
        addresses = set()
        for info in infos:
            try:
                addresses.add(ipaddress.ip_address(info[4][0].split("%", 1)[0]))
            except (ValueError, IndexError):
                continue
        if not addresses:
            raise BrowserError("hostname could not be resolved")
        local_host = host in _LOCAL_HOSTNAMES or host in self.allowed_hosts
        if any(_is_disallowed_ip(address) for address in addresses):
            if not self.allow_local or not local_host:
                raise BrowserError("private or local network addresses are not allowed")
            if subresource_origin is not None and host not in self.allowed_hosts:
                nav_host = subresource_origin[1]
                if nav_host not in _LOCAL_HOSTNAMES and nav_host not in self.allowed_hosts:
                    raise BrowserError("public pages cannot access local network addresses")
        if navigation_origin is not None and origin != navigation_origin \
                and host not in self.allowed_hosts:
            raise BrowserError("navigation to a different origin is not allowed")
        return {"url": raw_url, "scheme": scheme, "host": host,
                "port": port, "origin": origin,
                "addresses": tuple(sorted(addresses,
                                          key=lambda address: (address.version,
                                                               int(address))))}


def cleanup_old_artifacts(artifact_dir, max_age_seconds=86400):
    """Best-effort removal of old screenshot/text artifacts; never follows symlinks."""
    root = Path(artifact_dir)
    cutoff = time.time() - max_age_seconds
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    for path in entries:
        try:
            if (not path.is_symlink() and _ARTIFACT_NAME_RE.fullmatch(path.name)
                    and path.is_file() and path.stat().st_mtime < cutoff):
                path.unlink()
        except OSError:
            continue


def cleanup_artifacts(paths, artifact_dir):
    """Delete only PNGs directly inside the configured artifact directory."""
    try:
        root = Path(artifact_dir).resolve()
    except (OSError, RuntimeError):
        return
    for raw in paths or ():
        try:
            path = Path(str(raw))
            if not path.is_absolute() or not _ARTIFACT_NAME_RE.fullmatch(path.name):
                continue
            if path.is_symlink():
                continue
            resolved = path.resolve()
            if resolved.parent != root or resolved.name != path.name:
                continue
            if not resolved.is_file():
                continue
            resolved.unlink()
        except (OSError, RuntimeError, ValueError):
            continue


def redact_url(url):
    """Return a URL without query or fragment for logs and email reports."""
    try:
        parts = urlsplit(str(url))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except (ValueError, UnicodeError):
        return "(invalid URL)"


def _handle_websocket(validator, origin, websocket):
    """Validate WebSocket origins without opening a driver-side connection.

    Playwright mocks a routed socket when the handler does not explicitly
    connect it. The loopback pinning proxy remains the fallback for any
    connection not covered by this route, so there is no unpinned path.
    """
    try:
        validator.validate(websocket.url, websocket=True,
                           navigation_origin=origin)
    except Exception:
        try:
            websocket.close()
        except Exception:
            pass


def write_text_artifact(text, artifact_dir):
    """Write extracted text as a private UTF-8 .txt artifact."""
    try:
        root = Path(artifact_dir).resolve()
    except (OSError, RuntimeError):
        raise BrowserError("invalid browser artifact directory")
    if not root.is_dir():
        raise BrowserError("browser artifact directory is unavailable")
    try:
        ensure_private_dir(root)
    except OSError:
        raise BrowserError("could not secure the browser artifact directory")
    path = root / (uuid.uuid4().hex + ".txt")
    if path.exists() or path.is_symlink():
        raise BrowserError("could not allocate a text artifact")
    try:
        write_private(path, str(text))
    except OSError:
        raise BrowserError("could not write the text extract")
    return path


def capture(url, artifact_dir, workspace_root, allow_local=False,
            allowed_hosts=(), timeout=30, full_page=False,
            max_bytes=3 * 1024 * 1024):
    """Capture one page and return its final URL, title, text, and PNG path.

    Playwright is imported lazily so installations without browser support can
    still use all other daemon features. No webpage HTML is returned or logged.
    """
    validator = URLValidator(allow_local=allow_local, allowed_hosts=allowed_hosts)
    initial = validator.validate(url)
    try:
        root = Path(artifact_dir).resolve()
        allowed_root = Path(workspace_root).resolve()
    except (OSError, RuntimeError):
        raise BrowserError("invalid browser artifact directory")
    if not root.is_relative_to(allowed_root):
        raise BrowserError("browser artifact directory escapes the workspace")
    try:
        ensure_private_dir(root)
    except OSError:
        raise BrowserError("could not prepare the browser artifact directory")
    cleanup_old_artifacts(root)
    screenshot = root / (uuid.uuid4().hex + ".png")
    try:
        timeout = max(1, int(timeout))
        max_bytes = int(max_bytes)
        if max_bytes <= 0:
            raise ValueError("invalid screenshot size limit")
    except (TypeError, ValueError):
        raise BrowserError("invalid browser timeout or screenshot size limit")
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise BrowserError(
            "Playwright is not installed; run .venv/bin/playwright install chromium")

    browser = None
    try:
        with PinnedProxy(validator, timeout=timeout + 10) as proxy, \
                sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                args=["--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])
            context = browser.new_context(
                viewport={"width": 1280, "height": 900},
                proxy=proxy,
                ignore_https_errors=False,
                accept_downloads=False,
                service_workers="block",
            )
            page = context.new_page()
            page.set_default_timeout(timeout * 1000)

            def route_handler(route):
                try:
                    request = route.request
                    validator.validate(request.url,
                                       subresource_origin=initial["origin"])
                    if request.is_navigation_request():
                        validator.validate(request.url,
                                           navigation_origin=initial["origin"])
                    route.continue_()
                except Exception:
                    try:
                        route.abort()
                    except Exception:
                        pass

            page.route("**/*", route_handler)
            if not hasattr(page, "route_web_socket"):
                raise BrowserError("Playwright version lacks WebSocket filtering")

            def websocket_handler(websocket):
                _handle_websocket(validator, initial["origin"], websocket)

            page.route_web_socket("**/*", websocket_handler)
            page.goto(initial["url"], wait_until="domcontentloaded",
                      timeout=timeout * 1000)
            try:
                page.wait_for_load_state("networkidle", timeout=min(5000, timeout * 1000))
            except PlaywrightTimeoutError:
                pass  # some applications never become network-idle
            final = validator.validate(page.url, navigation_origin=initial["origin"])
            title = " ".join(str(page.title() or "(untitled)").split())[:_MAX_TITLE_CHARS]
            text = page.evaluate("""() => {
                for (const el of document.querySelectorAll(
                    'script,style,noscript,template')) el.remove();
                return document.body ? document.body.innerText : '';
            }""") or ""
            if full_page:
                dimensions = page.evaluate("""() => ({
                    width: document.documentElement.scrollWidth,
                    height: document.documentElement.scrollHeight,
                })""")
                if (dimensions.get("width", 0) > _MAX_PAGE_DIMENSION
                        or dimensions.get("height", 0) > _MAX_PAGE_DIMENSION):
                    raise BrowserError("page dimensions exceed the screenshot limit")
            if screenshot.is_symlink():
                screenshot.unlink(missing_ok=True)
                raise BrowserError("unsafe screenshot path")
            touch_private(screenshot)
            page.screenshot(path=str(screenshot), full_page=bool(full_page),
                            animations="disabled")
            context.close()
            browser.close()
            browser = None
    except BrowserError:
        screenshot.unlink(missing_ok=True)
        raise
    except Exception as exc:
        screenshot.unlink(missing_ok=True)
        log.warning("browser capture failed (%s)", type(exc).__name__)
        raise BrowserError(
            "browser capture failed; check the browser installation and URL") from None
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass

    try:
        if screenshot.is_symlink():
            raise BrowserError("unsafe screenshot path")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(screenshot), flags)
        try:
            st = os.fstat(fd)
            if st.st_size <= 0 or st.st_size > max_bytes:
                raise BrowserError("screenshot exceeds the configured size limit")
            header = os.read(fd, 16)
            if sanitize.magic_image_mime(header) != "image/png":
                raise BrowserError("browser did not produce a valid PNG screenshot")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    except BrowserError:
        screenshot.unlink(missing_ok=True)
        raise
    except OSError:
        screenshot.unlink(missing_ok=True)
        raise BrowserError("could not validate the screenshot")

    return {"url": final["url"], "host": final["host"], "title": title,
            "text": str(text)[:_MAX_TEXT_CHARS], "screenshot": str(screenshot)}
