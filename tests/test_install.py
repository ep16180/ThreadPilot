#!/usr/bin/env python3
"""Fast, isolated regression tests for install.sh."""
import hashlib
import json
import os
import pty
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INSTALLER = REPO / "install.sh"


class InstallTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.install = root / "install"
        (self.install / ".venv" / "bin").mkdir(parents=True)
        (self.install / "core").mkdir()
        (self.install / "services").mkdir()
        (self.install / "loop.py").write_text("")
        (self.install / "VERSION").write_text("1.11.0\n")
        (self.install / "requirements.txt").write_text("")
        (self.install / "requirements.lock").write_text("")
        (self.install / "config.json").write_text(json.dumps({
            "allowed_senders": ["sender@example.com"],
            "agent": "opencode",
            "auth_mode": "off",
        }))
        (self.install / "core" / "auth.py").write_text("")
        self.python_log = root / "python.log"
        self.auth_marker = root / "auth.marker"
        self.curl_args = root / "curl.args"
        self.wget_args = root / "wget.args"
        self.bin = root / "bin"
        self.bin.mkdir()
        self._write_executable(self.bin / "curl", """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$@" >> "$MOCK_CURL_ARGS"
out=""
url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2;;
    http*) url="$1"; shift;;
    *) shift;;
  esac
done
if [ -z "$out" ]; then
  cat "$MOCK_INSTALLER"
  exit 0
fi
case "$url" in
  *SHA256SUMS) printf '%s  archive.tar.gz\\n' "$MOCK_ARCHIVE_HASH" > "$out";;
  *) cp "$MOCK_ARCHIVE" "$out";;
esac
""")
        self._write_executable(self.bin / "opencode", """#!/usr/bin/env bash
[ "${1:-}" = "--version" ] && exit 0
exit 0
""")
        self._write_executable(self.install / ".venv" / "bin" / "python", """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$MOCK_PYTHON_LOG"
if [ "${1:-}" = "core/auth.py" ]; then
  printf 'called\\n' >> "$MOCK_AUTH_MARKER"
fi
if [ "${1:-}" = "-c" ]; then
  printf '==> Config valid; auth_mode=off\\n'
fi
exit 0
""")
        archive_src = root / "archive-src" / "email-to-computer-1.11.0"
        archive_src.mkdir(parents=True)
        (archive_src / "loop.py").write_text("")
        (archive_src / "VERSION").write_text("1.11.0\n")
        self.archive = root / "archive.tar.gz"
        with tarfile.open(self.archive, "w:gz") as tar:
            tar.add(archive_src / "loop.py", arcname="email-to-computer-1.11.0/loop.py")
            tar.add(archive_src / "VERSION", arcname="email-to-computer-1.11.0/VERSION")
        self.archive_hash = hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _write_executable(path, content):
        path.write_text(content)
        path.chmod(0o755)

    def _env(self, **overrides):
        env = os.environ.copy()
        env.update({
            "PATH": str(self.bin) + os.pathsep + env.get("PATH", ""),
            "EMAIL_AGENT_DIR": str(self.install),
            "EMAIL_AGENT_VERSION": "v1.11.0",
            "EMAIL_AGENT_SHA256": self.archive_hash,
            "ALLOWED_SENDERS": "sender@example.com",
            "FROM_ADDRESS": "daemon@example.com",
            "AGENT": "opencode",
            "SKIP_BROWSER": "1",
            "SKIP_AUTH": "1",
            "SKIP_SERVICE": "1",
            "NONINTERACTIVE": "1",
            "TERM": "dumb",
            "MOCK_ARCHIVE": str(self.archive),
            "MOCK_ARCHIVE_HASH": self.archive_hash,
            "MOCK_INSTALLER": str(INSTALLER),
            "MOCK_CURL_ARGS": str(self.curl_args),
            "MOCK_WGET_ARGS": str(self.wget_args),
            "MOCK_PYTHON_LOG": str(self.python_log),
            "MOCK_AUTH_MARKER": str(self.auth_marker),
        })
        env.update(overrides)
        return env

    def _run(self, env, input_text=None):
        return subprocess.run(
            ["bash", str(INSTALLER)], env=env, input=input_text,
            text=True, capture_output=True, timeout=30,
        )

    def _restricted_path(self):
        restricted = Path(self._tmp.name) / "restricted-bin"
        restricted.mkdir()
        for name in (
            "bash", "sh", "env", "tar", "awk", "mktemp", "uname", "tr",
            "shasum", "python3", "cp", "mkdir", "mv", "cat", "chmod",
            "dirname", "rm", "sleep", "find",
        ):
            path = shutil.which(name)
            if path:
                os.symlink(path, restricted / name)
        return str(self.bin) + os.pathsep + str(restricted)

    def _run_pty_pipeline(self, env):
        env = env.copy()
        env.pop("FORCE_TUI", None)
        command = f"curl https://example.invalid/install.sh | bash {shlex.quote(str(INSTALLER))}"
        pid, fd = pty.fork()
        if pid == 0:
            os.execvpe("sh", ["sh", "-c", command], env)
        output = b""
        sent = False
        deadline = time.time() + 30
        status = None
        try:
            while time.time() < deadline:
                ready, _, _ = select.select([fd], [], [], 0.2)
                if ready:
                    try:
                        chunk = os.read(fd, 4096)
                    except OSError:
                        chunk = b""
                    if chunk:
                        output += chunk
                        if not sent and b"Components [" in output:
                            os.write(fd, b"1\n")
                            sent = True
                    else:
                        break
                done, status = os.waitpid(pid, os.WNOHANG)
                if done:
                    break
            else:
                os.kill(pid, signal.SIGTERM)
                self.fail("pty installer timed out")
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        if status is None:
            try:
                _, status = os.waitpid(pid, 0)
            except ChildProcessError:
                status = 0
        return os.waitstatus_to_exitcode(status), output.decode("utf-8", "replace"), sent

    def test_noninteractive_install_and_progress_flag(self):
        result = self._run(self._env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--progress-bar", self.curl_args.read_text())
        self.assertIn("✓ curl or wget", result.stdout)
        self.assertIn("✓ OpenCode CLI", result.stdout)
        self.assertIn("✓ OpenCode auth store", result.stdout)
        self.assertFalse(self.auth_marker.exists())
        cfg = json.loads((self.install / "config.json").read_text())
        self.assertEqual(cfg["allowed_senders"], ["sender@example.com"])
        self.assertEqual(stat.S_IMODE((self.install / "config.json").stat().st_mode), 0o600)

    def test_existing_sensitive_files_and_dirs_are_tightened(self):
        for name in ("credentials.json", "token.json", "approval_settings.json"):
            path = self.install / name
            path.write_text("{}")
            path.chmod(0o644)
        for name in ("attachments", "approvals"):
            path = self.install / name
            path.mkdir()
            path.chmod(0o755)
            (path / "old-state").write_text("old")
            (path / "old-state").chmod(0o644)
        (self.install / "agent.log").write_text("old")
        (self.install / "agent.log").chmod(0o644)
        result = self._run(self._env())
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ("credentials.json", "token.json", "approval_settings.json"):
            self.assertEqual(stat.S_IMODE((self.install / name).stat().st_mode), 0o600)
        for name in ("attachments", "approvals"):
            self.assertEqual(stat.S_IMODE((self.install / name).stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((self.install / name / "old-state").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.install / "agent.log").stat().st_mode), 0o600)

    def test_checksum_mismatch_is_rejected(self):
        result = self._run(self._env(EMAIL_AGENT_SHA256="0" * 64))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Checksum mismatch", result.stderr)

    def test_checksum_asset_is_used_without_override(self):
        env = self._env()
        env.pop("EMAIL_AGENT_SHA256", None)
        result = self._run(env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SHA256SUMS", self.curl_args.read_text())

    def test_noninteractive_oauth_never_launches_browser(self):
        (self.install / "credentials.json").write_text("{}")
        result = self._run(self._env(SKIP_AUTH="0"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("token.json is required for a noninteractive install", result.stderr)
        self.assertFalse(self.auth_marker.exists())

    def test_noninteractive_missing_credentials_and_token_is_rejected(self):
        result = self._run(self._env(SKIP_AUTH="0"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("credentials.json is required for a noninteractive install", result.stderr)
        self.assertFalse(self.auth_marker.exists())

    def test_noninteractive_token_present_skips_oauth(self):
        (self.install / "token.json").write_text("{}")
        result = self._run(self._env(SKIP_AUTH="0"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.auth_marker.exists())

    def test_old_python_is_rejected_before_download(self):
        self._write_executable(self.bin / "python3", "#!/usr/bin/env bash\nexit 1\n")
        result = self._run(self._env(PYTHON="python3"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("older than 3.11", result.stderr)
        self.assertIn("✗ Python 3.11+", result.stdout)
        self.assertFalse(self.curl_args.exists())

    def test_agent_cli_version_is_checked_before_download(self):
        self._write_executable(self.bin / "opencode", "#!/usr/bin/env bash\nexit 1\n")
        result = self._run(self._env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Agent CLI", result.stderr)
        self.assertFalse(self.curl_args.exists())

    def test_tui_component_selection_with_piped_input(self):
        result = self._run(
            self._env(NONINTERACTIVE="0", FORCE_TUI="1", SKIP_AUTH="0",
                      SKIP_SERVICE="0", SKIP_BROWSER="0"),
            input_text="1\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Choose optional components", result.stdout)
        self.assertIn("Skipping OAuth", result.stdout)
        self.assertIn("Skipping service", result.stdout)

    def test_wget_progress_bar_is_used_when_curl_missing(self):
        (self.bin / "curl").rename(self.bin / "curl.disabled")
        self._write_executable(self.bin / "wget", """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$@" >> "$MOCK_WGET_ARGS"
out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -O) out="$2"; shift 2;;
    *) shift;;
  esac
done
[ -n "$out" ] || exit 1
cp "$MOCK_ARCHIVE" "$out"
""")
        env = self._env()
        env["PATH"] = self._restricted_path()
        result = self._run(env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--progress=bar", self.wget_args.read_text())
        self.assertFalse(self.curl_args.exists())

    def test_real_piped_tui_uses_dev_tty(self):
        env = self._env(NONINTERACTIVE="0", SKIP_AUTH="0",
                        SKIP_SERVICE="0", SKIP_BROWSER="0")
        env.pop("FORCE_TUI", None)
        code, output, sent = self._run_pty_pipeline(env)
        self.assertEqual(code, 0, output)
        self.assertTrue(sent)
        self.assertIn("Choose optional components", output)
        self.assertIn("Skipping OAuth", output)
        self.assertFalse(self.auth_marker.exists())


if __name__ == "__main__":
    unittest.main()
