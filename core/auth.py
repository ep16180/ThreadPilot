#!/usr/bin/env python3
"""One-time OAuth bootstrap for the email agent. Run: python core/auth.py"""
import sys
from pathlib import Path

from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

try:
    from .fsutil import ensure_private_file, write_private
except ImportError:  # direct execution: python core/auth.py
    from fsutil import ensure_private_file, write_private

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
ROOT = Path(__file__).resolve().parents[1]  # token/credentials live at repo root
TOKEN_PATH = ROOT / "token.json"
CREDS_PATH = ROOT / "credentials.json"


def get_credentials():
    # Tighten user-supplied OAuth files before reading them; never silently
    # ignore a chmod failure on credential material.
    for path in (TOKEN_PATH, CREDS_PATH):
        if path.exists() or path.is_symlink():
            ensure_private_file(path)
    creds = None
    if TOKEN_PATH.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    if creds and creds.valid:
        return creds
    # expired/revoked token: try a silent refresh, but never die on it —
    # a dead refresh token (daemon idle >7 days in Testing mode) must fall
    # through to the interactive flow instead of crashing the bootstrap
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as exc:
            print(f"stored token is no longer valid ({exc}); re-authenticating",
                  file=sys.stderr)
            creds = None
    if not creds:
        if not CREDS_PATH.exists():
            raise SystemExit(
                f"Missing {CREDS_PATH}. In Google Cloud Console:\n"
                "1. Enable the Gmail API for your project\n"
                "2. OAuth consent screen: External, add scope gmail.modify, "
                "add the daemon mailbox as test user\n"
                "3. Credentials: Create OAuth client ID -> Desktop app -> download "
                "as credentials.json into this directory\n"
            )
        flow = InstalledAppFlow.from_client_secrets_file(str(CREDS_PATH), SCOPES)
        creds = flow.run_local_server(port=0)
    # Atomic private write: no umask window or partially written token.
    write_private(TOKEN_PATH, creds.to_json())
    return creds


if __name__ == "__main__":
    get_credentials()
    print(f"Authenticated. Token cached at {TOKEN_PATH}")
    print("Sign in as the DAEMON mailbox when the browser opens.")