"""Cryptographically generate or display the shared email command token.

Run from the repository root:
    python3 -m core.command_token generate
    python3 -m core.command_token show
"""
import argparse
import json
import os
import secrets
from pathlib import Path

from .fsutil import write_private

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "config.json"
TOKEN_BYTES = 32  # 256 bits of randomness


def generate_token():
    """Return a base64url-encoded, cryptographically random 256-bit token."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def _read_config(path):
    if not path.exists():
        raise ValueError(f"config file not found: {path}")
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def _write_config(path, cfg):
    tmp = path.with_name(path.name + ".tmp")
    write_private(tmp, json.dumps(cfg, indent=2) + "\n")
    tmp.replace(path)
    os.chmod(path, 0o600)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("generate", "show"):
        child = sub.add_parser(name)
        child.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
        if name == "generate":
            child.add_argument("--print", dest="print_token", action="store_true",
                               help="print the new token once after saving it")
    args = parser.parse_args(argv)
    try:
        cfg = _read_config(args.config)
        if args.action == "generate":
            token = generate_token()
            cfg["command_token"] = token
            _write_config(args.config, cfg)
            print(f"Generated a 256-bit command token in {args.config}")
            if args.print_token:
                print(token)
            return
        token = str(cfg.get("command_token") or "").strip()
        if not token:
            raise ValueError(f"command_token is not set in {args.config}")
        print(token)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise SystemExit(str(exc))


if __name__ == "__main__":
    main()
