"""Authentication modes shared by dispatch and approval handling.

Modes:
  off     - allowlist only, no command credential required
  shared  - one shared command_token required in every email
  thread  - per-sender enrollment keys plus per-thread capabilities
  strict  - thread credentials plus mandatory DKIM verification
"""
from . import authorizations, command_tokens, dkim_verify, parse


def authenticate(msg, thread_id, sender, body, subject, root_message_id,
                 mode, shared_token, records, ttl_seconds):
    """Return ``(authorization, presented_token)`` or ``(None, None)``."""
    if mode == "off":
        return {"mode": "off", "scopes": ["local"]}, None
    if mode == "shared":
        if not shared_token or not parse.message_has_token(
                body, subject, shared_token):
            return None, None
        return {"mode": "shared",
                "scopes": ["local", *command_tokens.SCOPES]}, shared_token
    if mode in ("thread", "strict"):
        authorization, _, presented = authorizations.authenticate(
            msg, thread_id, sender, records, body, subject, root_message_id,
            ttl_seconds)
        return authorization, presented
    raise ValueError(f"unknown auth mode {mode!r}")


def strip_credentials(body, subject, mode, shared_token, records):
    """Remove credentials before prompts, terminal commands, or logs."""
    if mode == "shared" and shared_token:
        body = body.replace(shared_token, "")
        subject = subject.replace(shared_token, "").strip() or "(no subject)"
        return body, subject
    if mode in ("thread", "strict"):
        body, subject = command_tokens.strip_known_tokens(records, body, subject)
        if shared_token:
            body = body.replace(shared_token, "")
            subject = subject.replace(shared_token, "").strip() or "(no subject)"
        return body, subject
    return body, subject


def has_scope(authorization, scope):
    """Check a command scope; local read-only commands need no credential."""
    if authorization is None:
        return False
    if scope == "local":
        return True
    if authorization.get("mode") in ("off", "shared"):
        return scope in (authorization.get("scopes") or [])
    return scope in (authorization.get("scopes") or [])


def verify_dkim(raw, mode):
    if mode != "strict":
        return True, ""
    return dkim_verify.verify(raw)
