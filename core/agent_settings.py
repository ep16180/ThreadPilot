"""Validation for OpenCode's global agent and model defaults.

This module deliberately has no daemon/config imports so the admin panel can
use the same validators even when the daemon configuration cannot be loaded.
"""
import re

_AGENT_ID_RE = re.compile(r"[A-Za-z0-9_./][A-Za-z0-9_./-]{0,119}")
_MODEL_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./#-]{0,199}")


def normalize_agent(value):
    """Return an OpenCode agent id, or None to use OpenCode's default."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("agent must be an OpenCode agent id or null")
    value = value.strip()
    if not value:
        return None
    if not _AGENT_ID_RE.fullmatch(value):
        raise ValueError("agent must be a valid OpenCode agent id")
    return value


def normalize_model(value):
    """Return provider/model[#variant], or None for automatic model #1."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("model must be provider/model[#variant] or null")
    value = value.strip()
    if not value:
        return None
    if "/" not in value or not _MODEL_RE.fullmatch(value):
        raise ValueError("model must use provider/model[#variant] form")
    return value
