"""Redaction helpers for runtime logs."""
import logging
import re

_EMAIL_RE = re.compile(
    r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_CREDENTIAL_KEY = (
    r"refresh_token|access_token|id_token|client_secret|client_id|"
    r"private_key|command_token|api[_-]?key|apikey|authorization|"
    r"authentication|password|secret|token|credentials|cookie"
)
_CREDENTIAL_RE = re.compile(
    r"(?i)(?P<prefix>(?P<quote>[\"']?)(?:" + _CREDENTIAL_KEY +
    r")(?P=quote)\s*(?:=|:)\s*)"
    r"(?P<value>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|"
    r"(?:Bearer|Basic)\s+[^\r\n,;]+|[^\s,;]+)")


def _redact_assignment(match):
    value = match.group("value")
    if value[:1] in ("\"", "'"):
        value = value[0] + "[redacted]" + value[0]
    else:
        value = "[redacted]"
    return match.group("prefix") + value


def redact_text(value):
    """Remove common personal addresses and credential assignments from text."""
    text = _EMAIL_RE.sub("[redacted-email]", str(value))
    return _CREDENTIAL_RE.sub(_redact_assignment, text)


class PrivacyFormatter(logging.Formatter):
    """Format a log record, then redact its complete rendered message."""

    def format(self, record):
        return redact_text(super().format(record))
