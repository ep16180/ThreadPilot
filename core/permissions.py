"""Permission profile names shared by the daemon, CLI, and admin panel.

A permission level is a global execution policy.  Channel overrides are
optional and are resolved by :func:`effective_level`; email sessions never
store or mutate these values.
"""

LEVELS = frozenset({"custom", "user", "admin", "root", "seatbelt", "vm"})
ALIASES = {
    "sandbox": "custom",
    "unsandboxed": "user",
}
CHANNELS = frozenset({"agent", "terminal"})


def normalize_level(value):
    """Return a canonical permission level or raise ``ValueError``."""
    if not isinstance(value, str):
        raise ValueError("permission level must be a string")
    level = value.strip().lower()
    level = ALIASES.get(level, level)
    if level not in LEVELS:
        choices = ", ".join(sorted(LEVELS))
        raise ValueError(f"unknown permission level {value!r}; choose {choices}")
    return level


def normalize_optional_level(value):
    """Normalize a channel override; empty values mean inherit the global level."""
    if value is None or value == "":
        return None
    return normalize_level(value)


def effective_level(config, channel):
    """Resolve a channel's override, falling back to the global level."""
    if channel not in CHANNELS:
        raise ValueError(f"unknown execution channel {channel!r}")
    override = config.get(f"{channel}_permission_level")
    return normalize_level(override or config.get("permission_level", "custom"))
