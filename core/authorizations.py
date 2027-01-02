"""One-time enrollment and automatic Gmail reply authorization.

A valid enrollment key creates a per-thread capability. The daemon puts that
capability in outgoing Message-IDs; ordinary Gmail replies carry it back in
In-Reply-To/References. Capabilities are random 256-bit values, scoped to one
Gmail thread and sender, and expire. Enrollment keys are hashed in config.

Message-ID/References are ordinary email headers, not cryptographic signatures.
The sender allowlist is still checked on every message. Strict mode adds DKIM
verification; use a signed non-email channel for stronger identity guarantees.
"""
import hmac
import json
import re
import threading
import time
import uuid
from email.header import decode_header, make_header

from . import command_tokens
from .config import AUTHORIZATIONS_FILE
from .fsutil import write_private

AUTH_FILE = AUTHORIZATIONS_FILE
CAPABILITY_DOMAIN = "email-agent.invalid"
_CAPABILITY_ID_RE = re.compile(
    r"^ea-([0-9a-f]{64})-[0-9a-f]{32}@email-agent\.invalid$")
_MESSAGE_ID_RE = re.compile(r"<([^<>]+)>")
_write_lock = threading.Lock()


def load_authorizations():
    try:
        if not AUTH_FILE.exists():
            return {}
        value = json.loads(AUTH_FILE.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_authorizations(state):
    write_private(AUTH_FILE, json.dumps(state, indent=2) + "\n")


def enroll(thread_id, sender, token_record, root_message_id, ttl_seconds,
           now=None):
    now = time.time() if now is None else now
    with _write_lock:
        state = load_authorizations()
        capability = command_tokens.generate_capability()
        entry = {
            "thread_id": str(thread_id),
            "sender": sender,
            "token_id": token_record["id"],
            "capability": capability,
            "root_message_id": str(root_message_id or ""),
            "scopes": list(token_record.get("scopes") or []),
            "created_at": now,
            "expires_at": now + float(ttl_seconds),
        }
        state[str(thread_id)] = entry
        save_authorizations(state)
        return entry


def get_authorization(thread_id, sender, records=None, now=None):
    """Return a valid thread authorization, or None when it must not be used."""
    now = time.time() if now is None else now
    entry = load_authorizations().get(str(thread_id))
    if not isinstance(entry, dict) or entry.get("sender") != sender:
        return None
    expires_at = entry.get("expires_at")
    try:
        if expires_at is None or float(expires_at) <= now:
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    if records is not None:
        token_record = command_tokens.record_by_id(
            records, entry.get("token_id"), sender=sender, now=now)
        if token_record is None:
            return None
        entry = dict(entry)
        entry["scopes"] = [scope for scope in entry.get("scopes") or []
                           if scope in (token_record.get("scopes") or [])]
    return entry


def capability_for_thread(thread_id, records=None):
    """Return an active capability for outgoing replies, if one exists."""
    entry = load_authorizations().get(str(thread_id))
    if not isinstance(entry, dict):
        return None
    try:
        if float(entry.get("expires_at") or 0) <= time.time():
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    if records is not None:
        if command_tokens.record_by_id(
                records, entry.get("token_id"), sender=entry.get("sender")) is None:
            return None
    capability = entry.get("capability")
    if not isinstance(capability, str) or not re.fullmatch(r"[0-9a-f]{64}", capability):
        return None
    return capability


def message_id(capability):
    """Build a unique Message-ID carrying a thread capability."""
    return f"<ea-{capability}-{uuid.uuid4().hex}@{CAPABILITY_DOMAIN}>"


def _capabilities_in_message(msg):
    for header in ("In-Reply-To", "References"):
        values = msg.get_all(header, []) if hasattr(msg, "get_all") else [msg.get(header, "")]
        for value in values:
            # Long Message-IDs may be folded or RFC 2047 encoded by clients.
            try:
                decoded = str(make_header(decode_header(str(value or ""))))
            except (LookupError, ValueError, TypeError):
                decoded = str(value or "")
            normalized = " ".join(decoded.split())
            for match in _MESSAGE_ID_RE.finditer(normalized):
                match_id = match.group(1).strip()
                parsed = _CAPABILITY_ID_RE.fullmatch(match_id)
                if parsed:
                    yield parsed.group(1)


def authenticate(msg, thread_id, sender, records, body, subject,
                 root_message_id, ttl_seconds, now=None):
    """Authenticate an enrollment key or an existing thread capability.

    Returns ``(authorization, token_record, presented_token)``. A missing or
    invalid credential fails closed. The presented token is returned so the
    caller can remove it before prompt or command construction.
    """
    now = time.time() if now is None else now
    existing = load_authorizations().get(str(thread_id))
    if isinstance(existing, dict) and existing.get("sender") != sender:
        if get_authorization(thread_id, existing.get("sender"), records=records,
                             now=now) is not None:
            return None, None, None
    entry = get_authorization(thread_id, sender, records=records, now=now)
    token_record, presented = command_tokens.find_token(records, sender, body, subject)
    if entry is not None:
        capability = entry.get("capability") or ""
        for candidate in _capabilities_in_message(msg):
            if hmac.compare_digest(candidate, capability):
                return entry, token_record, presented
    if token_record is None:
        return None, None, None
    entry = enroll(thread_id, sender, token_record, root_message_id,
                   ttl_seconds, now=now)
    return entry, token_record, presented


def revoke_thread(thread_id):
    """Revoke one thread's capability without changing sender credentials."""
    with _write_lock:
        state = load_authorizations()
        if str(thread_id) not in state:
            return
        del state[str(thread_id)]
        save_authorizations(state)
