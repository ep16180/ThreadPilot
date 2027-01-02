"""DKIM verification bound to the message's From domain for strict auth.

The dependency is optional at import time so off/shared/thread modes do not
need dkimpy installed. Strict mode fails closed if verification is unavailable.
"""
import logging
import re
from email import message_from_bytes
from email.utils import getaddresses

try:
    import dkim
except ImportError:  # pragma: no cover - depends on installation
    dkim = None

log = logging.getLogger("email-agent")


def _domain(value):
    value = str(value or "").strip().lower().rstrip(".")
    if not value or any(ch.isspace() for ch in value):
        return None
    try:
        return value.encode("idna").decode("ascii")
    except UnicodeError:
        return None


def _from_domain(raw):
    try:
        message = message_from_bytes(raw)
        from_headers = message.get_all("From", [])
        if len(from_headers) != 1:
            return None
        addresses = getaddresses(from_headers)
        if len(addresses) != 1:
            return None
        sender = addresses[0][1]
        if not sender or sender.count("@") != 1:
            return None
        return _domain(sender.rsplit("@", 1)[1])
    except Exception:
        return None


def verify(raw):
    """Return ``(valid, reason)`` only for a valid From-domain signature.

    dkimpy's convenience ``verify`` checks only the first signature. We instead
    iterate signatures, require ``From`` in each signature's signed-header
    list, and verify each matching signature independently. This prevents a
    valid signature for another domain from masking an invalid matching one.
    """
    if dkim is None:
        return False, "DKIM support is not installed"
    from_domain = _from_domain(raw)
    if from_domain is None:
        return False, "strict DKIM requires exactly one From mailbox"
    try:
        verifier = dkim.DKIM(raw)
        signatures = [value for name, value in verifier.headers
                      if name.lower() == b"dkim-signature"]
    except Exception as exc:
        log.warning("DKIM verification error (%s)", type(exc).__name__)
        return False, "DKIM verification error"
    for index, header in enumerate(signatures):
        try:
            fields = dkim.parse_tag_value(header)
            if b"l" in fields:
                # Reject body-length-limited signatures in strict mode so
                # unsigned trailing content cannot be appended after verification.
                continue
            signer_domain = _domain(fields.get(b"d", b"").decode("ascii"))
            signed_headers = [item.strip().lower() for item in re.split(
                br"\s*:\s*", fields.get(b"h", b""))]
            if signer_domain != from_domain or b"from" not in signed_headers:
                continue
            if verifier.verify(idx=index):
                return True, ""
        except Exception as exc:
            log.warning("DKIM signature error (%s)", type(exc).__name__)
    return False, "no valid DKIM signature for the From domain"
