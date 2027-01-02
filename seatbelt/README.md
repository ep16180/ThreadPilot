# Verified Seatbelt profiles

These profiles were exercised through ThreadPilot's `procutil.sandbox_wrap()` on macOS.
Adjust the workspace path when using them on another machine.

- `workspace-network-open.sb`: allows workspace, temporary, and OpenCode data writes;
  outbound network access is open for the configured Basalt provider.
- `workspace-network-denied.sb`: applies the same write restrictions and denies all
  outbound network access. Remote model providers require a proxy, firewall, VM, or
  container when this profile is used.

## Verification — 2027-01-02

- Profile loading and `validate_permission_profile(..., verify=True)` passed.
- Workspace and temporary writes succeeded.
- Writes to the home directory, repository, `config.json`, `credentials.json`,
  `token.json`, and the SSH private key were denied with `EPERM`.
- The network-denied profile blocked outbound connections with `EPERM`.
- Permission matrix passed for `custom`, `seatbelt`, `vm`, `user`, and `admin` in
  both agent and terminal channels. `root` was attempted but this Mac requires a
  sudo password; its noninteractive-sudo wrapper unit test passed.
- A harmless OpenCode run using `workspace-network-open.sb` and `--standalone`
  returned `OK`.
- Offline verification: all 11 test files passed, including 861 legacy checks and
  22 new permission/default tests.
- CodeQL 2.27.7: Python scanned 54 files and JavaScript scanned 5 files with **0 alerts**.

Seatbelt does not provide a per-remote-host egress allowlist. For production use,
keep egress restricted with a proxy, firewall, VM, or container as appropriate.
