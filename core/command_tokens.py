"""Per-sender command credentials with 256-bit random enrollment keys.

Only SHA-256 hashes are persisted in config.json. The plaintext enrollment key
is printed once by the management CLI. A valid key enrolls a Gmail thread;
subsequent replies can use the per-thread capability in authorizations.py.
"""
import argparse
import hashlib
import hmac
import json
import math
import re
import secrets
import time
from pathlib import Path

from .fsutil import write_private

TOKEN_BYTES = 32  # 256 bits
TOKEN_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
TOKEN_CANDIDATE_RE = re.compile(
    r"(?<![0-9a-fA-F])([0-9a-fA-F]{64})(?![0-9a-fA-F])")
TOKEN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SCOPES = ("agent", "terminal", "browse")
DEFAULT_SCOPES = ("agent",)
DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config.json"


def generate_token():
    """Return a cryptographically random 256-bit enrollment key."""
    return secrets.token_hex(TOKEN_BYTES)


def generate_capability():
    """Return a cryptographically random 256-bit per-thread capability."""
    return secrets.token_hex(32)


def hash_secret(value):
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def normalize_sender(value):
    sender = str(value or "").strip().lower()
    if sender.count("@") != 1 or not all(sender.split("@")):
        raise ValueError("invalid sender address")
    return sender


def normalize_scopes(value):
    if value is None:
        return list(DEFAULT_SCOPES)
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple)):
        raise ValueError("command token scopes must be a list")
    result = []
    for raw in value:
        scope = str(raw).strip().lower()
        if scope not in SCOPES:
            raise ValueError(f"unknown command token scope {scope!r}")
        if scope not in result:
            result.append(scope)
    if not result:
        raise ValueError("command token must have at least one scope")
    return result


def _timestamp(value, field, default=None):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError(f"command token {field} must be a timestamp")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"command token {field} must be a timestamp")
    if not math.isfinite(result):
        raise ValueError(f"command token {field} must be a timestamp")
    return result


def load_records(cfg, include_legacy=False):
    """Validate and normalize per-sender credentials from config.

    Thread mode may optionally treat the legacy shared command_token as an
    enrollment key for every allowlisted sender. Strict mode never does this.
    """
    allowed = set()
    for raw_sender in cfg.get("allowed_senders") or []:
        try:
            allowed.add(normalize_sender(raw_sender))
        except ValueError:
            continue
    raw_records = cfg.get("command_tokens") or []
    if not isinstance(raw_records, list):
        raise ValueError("command_tokens must be a list")
    records = []
    ids = set()
    for index, raw in enumerate(raw_records):
        if not isinstance(raw, dict):
            raise ValueError(f"command_tokens[{index}] must be an object")
        sender = normalize_sender(raw.get("sender"))
        if sender not in allowed:
            raise ValueError("command_tokens sender must be in allowed_senders")
        token_id = str(raw.get("id") or "").strip()
        if not TOKEN_ID_RE.fullmatch(token_id):
            raise ValueError("command token id is invalid")
        if token_id in ids:
            raise ValueError("command token id is duplicated")
        ids.add(token_id)
        digest = str(raw.get("token_sha256") or "").lower()
        if not SHA256_HEX_RE.fullmatch(digest):
            raise ValueError("command token must store a SHA-256 token hash")
        records.append({
            "id": token_id,
            "sender": sender,
            "token_sha256": digest,
            "scopes": normalize_scopes(raw.get("scopes")),
            "created_at": _timestamp(raw.get("created_at"), "created_at", 0),
            "expires_at": _timestamp(raw.get("expires_at"), "expires_at"),
            "revoked_at": _timestamp(raw.get("revoked_at"), "revoked_at"),
        })

    if include_legacy and not records:
        legacy = str(cfg.get("command_token") or "").strip()
        if legacy:
            for sender in sorted(allowed):
                token_id = "legacy-" + hash_secret(sender)[:12]
                if token_id in ids:
                    raise ValueError("legacy command token id collision")
                ids.add(token_id)
                records.append({
                    "id": token_id,
                    "sender": sender,
                    "token_sha256": hash_secret(legacy),
                    "scopes": list(SCOPES),
                    "created_at": 0,
                    "expires_at": None,
                    "revoked_at": None,
                    "legacy_token": legacy,
                })
    return records


def validate_config(cfg, include_legacy=False):
    """Raise ValueError for invalid per-sender credential configuration."""
    load_records(cfg, include_legacy=include_legacy)


def record_active(record, now=None):
    if record.get("revoked_at") is not None:
        return False
    expires_at = record.get("expires_at")
    if expires_at is not None and expires_at <= (time.time() if now is None else now):
        return False
    return True


def record_by_id(records, token_id, sender=None, now=None):
    for record in records:
        if record.get("id") != token_id:
            continue
        if sender is not None and record.get("sender") != sender:
            continue
        if record_active(record, now):
            return record
    return None


def _ct_contains(haystack, needle):
    hay = str(haystack or "").encode("utf-8")
    ndl = str(needle or "").encode("utf-8")
    if not ndl:
        return True
    if len(ndl) > len(hay):
        return False
    found = False
    for idx in range(len(hay) - len(ndl) + 1):
        if hmac.compare_digest(hay[idx:idx + len(ndl)], ndl):
            found = True
    return found


def find_token(records, sender, body, subject):
    """Return ``(record, presented_token)`` for a valid active credential."""
    sender = normalize_sender(sender)
    body = str(body or "")
    subject = str(subject or "")
    candidates = set(TOKEN_CANDIDATE_RE.findall(body + "\n" + subject))
    for record in records:
        if record.get("sender") != sender or not record_active(record):
            continue
        legacy = record.get("legacy_token")
        if legacy:
            in_body = _ct_contains(body, legacy)
            in_subject = _ct_contains(subject, legacy)
            if in_body or in_subject:
                return record, legacy
            continue
        for candidate in candidates:
            if hmac.compare_digest(hash_secret(candidate.lower()),
                                   record["token_sha256"]):
                return record, candidate
    return None, None


def strip_known_tokens(records, body, subject):
    """Remove credentials so they never reach prompts, commands, or logs."""
    body = str(body or "")
    subject = str(subject or "")
    candidates = set(TOKEN_CANDIDATE_RE.findall(body + "\n" + subject))
    for record in records:
        legacy = record.get("legacy_token")
        if legacy:
            body = body.replace(legacy, "")
            subject = subject.replace(legacy, "")
            continue
        for candidate in candidates:
            if hmac.compare_digest(hash_secret(candidate.lower()),
                                   record["token_sha256"]):
                body = body.replace(candidate, "")
                subject = subject.replace(candidate, "")
    return body, subject.strip() or "(no subject)"


def has_scope(authorization, scope):
    if authorization is None:
        return False
    if authorization.get("mode") in ("off", "shared"):
        return True
    return scope in (authorization.get("scopes") or [])


def records_for_runtime(cfg, legacy_token, allowed_senders, include_legacy=False):
    """Build records while honoring runtime-patched test settings."""
    copied = dict(cfg)
    copied["allowed_senders"] = sorted(allowed_senders)
    copied["command_token"] = legacy_token or ""
    return load_records(copied, include_legacy=include_legacy)


# ---------------------------------------------------------------------------
# Management CLI. Plaintext tokens are printed once and never logged.
# ---------------------------------------------------------------------------

def _read_config(path):
    if not path.exists():
        return {"allowed_senders": [], "command_tokens": []}
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError("config.json must contain an object")
    return data


def _write_config(path, cfg):
    write_private(path, json.dumps(cfg, indent=2) + "\n")


def _raw_records(cfg):
    records = cfg.get("command_tokens") or []
    if not isinstance(records, list):
        raise ValueError("command_tokens must be a list")
    return records


def _new_record(sender, scopes, token):
    return {
        "id": "tk-" + secrets.token_hex(8),
        "sender": normalize_sender(sender),
        "token_sha256": hash_secret(token),
        "scopes": normalize_scopes(scopes),
        "created_at": time.time(),
        "expires_at": None,
        "revoked_at": None,
    }


def _print_new_token(record, token):
    print(f"token_id={record['id']}")
    print(f"sender={record['sender']}")
    print("scopes=" + ",".join(record["scopes"]))
    print("token_bits=256")
    print(f"token={token}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("generate", "rotate", "revoke", "list"):
        child = sub.add_parser(name)
        child.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
        if name in ("generate", "rotate"):
            child.add_argument("--sender")
            child.add_argument("--scopes", default="agent")
        if name in ("rotate", "revoke"):
            child.add_argument("--id", required=True)
    args = parser.parse_args(argv)
    try:
        cfg = _read_config(args.config)
        raw_records = _raw_records(cfg)
        if args.action == "generate":
            if not args.sender:
                raise ValueError("--sender is required")
            sender = normalize_sender(args.sender)
            allowed = {normalize_sender(s) for s in cfg.get("allowed_senders") or []
                       if "@" in str(s)}
            if sender not in allowed:
                raise ValueError("sender must be in allowed_senders first")
            token = generate_token()
            record = _new_record(sender, args.scopes, token)
            raw_records.append(record)
            cfg["command_tokens"] = raw_records
            _write_config(args.config, cfg)
            _print_new_token(record, token)
            return
        if args.action == "rotate":
            old = next((r for r in raw_records if isinstance(r, dict)
                        and r.get("id") == args.id), None)
            if old is None:
                raise ValueError("token id not found")
            token = generate_token()
            record = _new_record(old.get("sender"), old.get("scopes"), token)
            old["revoked_at"] = time.time()
            raw_records.append(record)
            cfg["command_tokens"] = raw_records
            _write_config(args.config, cfg)
            _print_new_token(record, token)
            return
        if args.action == "revoke":
            record = next((r for r in raw_records if isinstance(r, dict)
                           and r.get("id") == args.id), None)
            if record is None:
                raise ValueError("token id not found")
            record["revoked_at"] = time.time()
            _write_config(args.config, cfg)
            print(f"revoked={record['id']}")
            return
        for record in load_records(cfg):
            status = ("active" if record_active(record) else
                      "revoked" if record.get("revoked_at") is not None else "expired")
            print(f"{record['id']}\t{record['sender']}\t"
                  f"{','.join(record['scopes'])}\t{status}")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise SystemExit(str(exc))


if __name__ == "__main__":
    main()
