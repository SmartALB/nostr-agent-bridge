# Antigravity (`agy`) backend

## Status

Antigravity (`agy`) is supported as an operational command backend via
`--preset agy` in `init_bridge.py`, with three access levels:

- **`--mode safe`** (default): Chat only via [`examples/agy_backend.py`](../examples/agy_backend.py).
  Runs `agy` with `--input-format stream-json --output-format stream-json`,
  `--disable-slash-commands`, `--sandbox`, and an inline `--settings` profile
  that sets `toolPermission: "strict"`, `allowNonWorkspaceAccess: false`, and
  wildcard `permissions.deny` rules covering `read_file(*)`, `write_file(*)`,
  `command(*)`, `unsandboxed(*)`, `read_url(*)`, `execute_url(*)`,
  `download_url(*)`, and `mcp(*)`.
- **`--mode safe+actions`**: Keeps normal chat in the strict-deny profile above
  and wires [`examples/agy_actions_backend.py`](../examples/agy_actions_backend.py)
  with the shared deterministic executor (`examples/action_executor.py`) for
  one-task TOTP-approved scoped workspace file operations (`list_files`,
  `read_file`, `write_file`) and allowlisted user services (`--allow-service`).
- **`--mode safe+general`** (agy 1.5.24+): Keeps normal chat in the strict-deny
  profile, then uses [`examples/agy_general_backend.py`](../examples/agy_general_backend.py)
  for one TOTP-approved general shell/file task as the user. This is **not a
  sandbox** and the initial working directory does not restrict file access.
  Requires explicit risk acknowledgement. Read [General user agent](general-agent.md).

## Setup

Authenticate Antigravity interactively once (`agy`), then run:

```sh
# Chat only (strict permission deny profile + sandbox):
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/init_bridge.py \
  --owner YOUR_NPUB --preset agy --mode safe

# Chat + TOTP-approved workspace/service actions:
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/init_bridge.py \
  --owner YOUR_NPUB --preset agy --mode safe+actions \
  --admin-dir /path/to/dedicated/workspace
```

You can also select **Antigravity** interactively when running `init_bridge.py`
without `--preset`.

For level 3, choose access level **3** in the wizard and type `GENERAL` to
acknowledge the risks. Scripted fresh setup requires:

```sh
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/init_bridge.py \
  --owner YOUR_NPUB --preset agy --mode safe+general \
  --admin-dir /path/to/dedicated/workspace --accept-general-risk
```

For existing installs, follow the key-preserving configuration instructions in
[the general-agent guide](general-agent.md), not `init_bridge.py --force`.

## Preflight & diagnostics

Both checks are model-free (they run `agy --version`, `agy --help`, and
`agy models` to verify CLI options and live authentication without invoking a
model or printing raw CLI output):

```sh
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/examples/agy_backend.py --check

~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/examples/agy_backend.py --diagnose
```

Pass `--check-admin-actions` to also verify `--json-schema` support required by
`safe+actions`.

For general-agent prerequisites (also no model request):

```sh
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/examples/agy_general_backend.py --check
```

## Security model & nuances

- **No argv prompt exposure:** Untrusted DM text is always passed on standard
  input as a `stream-json` `user` event, never on process arguments.
- **Strict permission deny profile (normal chat and action planning):** These invocations pass `--settings` with
  `toolPermission: "strict"` and explicit wildcard `deny` rules for file,
  command, URL, and MCP actions (`Deny > Ask > Allow` in Antigravity's
  permission engine).
- **Minimal subprocess environment:** Normal chat/planning forwards only `PATH`,
  `HOME`, `LANG`, and `LC_ALL`. General tasks also receive the user-session
  `XDG_RUNTIME_DIR` / `DBUS_SESSION_BUS_ADDRESS` when present, for user services.
  Bridge keys/TOTP secrets are not passed in the environment. General user file
  access can nevertheless read secrets from disk.
- **Nuance compared to Claude `--safe-mode --tools ""`:** Antigravity's
  `--settings` is a session override and does not strip non-permissioned
  built-in capabilities or inherited user hooks/skills the way Claude's
  `--safe-mode --tools ""` does. Run the bridge as an unprivileged user and keep
  sensitive credentials out of the agent's workspace.
- **TOTP actions:** In `safe+actions` mode, `agy` only generates a structured
  JSON plan (`--json-schema`); the actual file/service operations are validated
  and executed deterministically by `examples/action_executor.py` after fresh
  owner TOTP approval.
- **General tasks:** Session-only settings explicitly enable `accept-edits`,
  `always-proceed`, non-workspace file access and automatic artifact review,
  with terminal sandboxing disabled. Browser URL and MCP namespaces stay denied.
  No global permission-bypass flag is used and no global settings are changed.
  Inherited customizations may still affect runs. A new task never supplies a
  conversation/resume flag and returns no usable session ID to the bridge, but
  agy may retain its own local conversation history. Task timeout does not undo
  changes or remove persistent services. No root/sudo rights are configured.

## Legacy compatibility backend

The legacy `AGENT_BACKEND=agy` implementation in `nostr_bot.py` remains
unchanged for existing deployments, but new setups should use `--preset agy`
(`AGENT_BACKEND=command` with `examples/agy_backend.py`).

## References

- [Official CLI reference](https://antigravity.google/docs/cli/reference/)
- [Official headless mode and stdin protocol](https://antigravity.google/docs/cli/headless/)
- [CLI permissions](https://antigravity.google/docs/permissions/)
- [Settings](https://antigravity.google/docs/settings/)
- [Agent execution and permission settings](https://antigravity.google/docs/agent-settings/)
