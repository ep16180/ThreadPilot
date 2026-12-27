"""DKIM verification for strict email authentication.

The dependency is optional at import time so off/shared/thread modes do not
need dkimpy installed. Strict mode fails closed if verification is unavailable.
"""
import logging

try:
    import dkim
except ImportError:  # pragma: no cover - depends on installation
    dkim = None

log = logging.getLogger("email-agent")


def verify(raw):
    """Return ``(valid, reason)`` without exposing message contents."""
    if dkim is None:
        return False, "DKIM support is not installed"
    try:
        if dkim.verify(raw):
            return True, ""
        return False, "DKIM signature is missing or invalid"
    except Exception as exc:
        log.warning("DKIM verification error (%s)", type(exc).__name__)
        return False, "DKIM verification error"
