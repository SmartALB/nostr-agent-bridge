# Backend discovery and access levels

Run the setup helper in a terminal after installation:

```sh
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/init_bridge.py
```

Setup should be run as the same unprivileged user that will run the bridge.
CLI authentication must already have been completed interactively.

Already configured? Use `configure_bridge.py` instead of starting over with
`--force`. The [reconfiguration and users guide](reconfigure-and-users.md)
explains key-preserving settings changes, member roles and per-user TOTP.

The interactive wizard groups setup into five steps: owner identity,
backend/permissions, optional action scope, connection/name, and a final summary
with authenticator enrollment when needed. Press Enter to accept a displayed
default. Colors are optional: `NO_COLOR=1` disables them, and redirected output
or a `dumb` terminal stays plain text. Scripted setup does not show the interactive
step headers or add prompts. No extra UI dependency is required.

## Backend selection

The interactive setup checks supported CLI backends without invoking a model.
An installed CLI is not necessarily ready: its required options and login must
also be available. Detection uses the current user's `PATH`, or the explicit
`--claude-bin` / `--codex-bin` override. The selected CLI's absolute executable
path is stored in the wrapper command for use by the user service.

Echo is a transport-only test backend; it requires neither an AI account nor
model usage. A manual wrapper is an explicit operator-managed alternative.
The setup cannot infer the security policy or authentication of a custom
wrapper.

Antigravity (`agy`) is also supported via `--preset agy` (`safe` and
`safe+actions`, `safe+general`). See [Antigravity](antigravity.md) for its strict-deny
permission profile, `agy models` preflight check, and nuances.

No automatic login, package installation, or billable model request is part of
backend discovery. CLI help, version and authentication-status commands may
still perform the CLI's own initialization or network checks.

## Access levels

Access is selected after the backend, because backend capabilities differ:

Both CLI backends present the same core choices:

1. **Without admin capabilities** (default).
2. **With TOTP-approved additional permissions** — unified plan-then-execute
   workspace actions (`list_files`, `read_file`, `write_file`) and allowlisted
   user services via the shared deterministic executor (`examples/action_executor.py`).

Claude, Antigravity and Codex offer **level 3: general user agent** (`safe+general` /
`readonly+general`): one-task TOTP approval for unsandboxed shell and file
access. It requires a separate risk acknowledgement, is never the default,
and does not restrict access to the selected working directory.
Read [the general-agent guide](general-agent.md) before enabling it.
Antigravity general mode requires agy 1.5.24+; its CLI may retain local session
history, but the bridge never resumes general tasks.
Claude retains the legacy read-only inspection profile as wizard option 4.

| Backend | Mode | Meaning |
| --- | --- | --- |
| Claude | `safe` | Tool-free chat; no filesystem, shell or MCP tools |
| Claude | `safe+actions` | Tool-free chat plus one-task TOTP-approved scoped file (`list_files`, `read_file`, `write_file`) and allowlisted user-service actions |
| Claude | `safe+admin-ro` | Tool-free chat plus one-task TOTP-approved reads in an explicitly selected directory |
| Claude | `safe+general` | Tool-free chat plus high-risk, one-task TOTP-approved general user shell/file agent (not sandboxed) |
| Codex | `readonly` | Read-only CLI sandbox; **not** tool-free |
| Codex | `readonly+actions` | Read-only chat plus one-task TOTP-approved scoped file (`list_files`, `read_file`, `write_file`) and allowlisted user-service actions |
| Codex | `readonly+general` | Read-only chat plus high-risk, one-task TOTP-approved general user shell/file agent (not sandboxed) |
| Antigravity | `safe` | Chat only with strict permission deny rules (`read_file(*)`, `write_file(*)`, `command(*)`, `mcp(*)`, URLs) + `--sandbox` |
| Antigravity | `safe+actions` | Strict-deny chat plus one-task TOTP-approved scoped file (`list_files`, `read_file`, `write_file`) and allowlisted user-service actions |
| Antigravity | `safe+general` | Strict-deny chat plus high-risk, one-task TOTP-approved general user shell/file agent (not sandboxed) |
| Echo | `safe` | Transport test only; no admin wrapper |
| Manual | `safe` | Bridge admin flow disabled; actual normal-backend permissions are the operator's responsibility |

Enabling admin capabilities does not grant root access and does not create an
unrestricted, permanently approved admin session. Each privileged task needs
a fresh TOTP approval. User services execute as the actual user, not in an
isolation sandbox.

## Scripted setup

For action modes (`safe+actions` or `readonly+actions`), the interactive wizard
offers `$HOME/nostr-test` as the workspace default. Press Enter to accept it or
enter your own absolute path. If it is missing, the wizard validates the path
and asks before creating it with mode `0700` (default: No).
With an explicit `--admin-dir`, the directory must already exist; scripted setup
never creates it. For example, run `mkdir -p "$HOME/nostr-test"` first, then pass
`--admin-dir "$HOME/nostr-test"`.
Approved actions can list, read and write files there; do not choose your whole
home directory or a folder containing secrets. This workspace is not for the
TOTP secret, which is stored in the private `env` configuration.
Chat-only mode does not need an action workspace.

Use explicit backend and access settings for reproducible non-interactive setup:

```sh
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/init_bridge.py \
  --owner YOUR_NPUB --preset claude --mode safe
```

See `init_bridge.py --help` for backend executable overrides, relay settings,
directory scopes and Codex service allowlists.

For compatibility, explicit non-interactive Claude setup retains its existing
behavior and does not require the CLI to be available on the provisioning
machine. To check the CLI separately without invoking a model, run:

```sh
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/examples/claude_backend.py --check
```

Use `--check-admin-readonly` instead to also check the CLI options needed for
Claude's scoped read-only admin mode. Interactive setup validates the required
wrapper files and executable permissions before writing configuration.

## Privacy and lifecycle

For optional next steps, see
[First plugin and user service](plugins-and-services.md). It walks through the
bundled notes plugin and a harmless TOTP-controlled test service, including
permission boundaries, cleanup and advice for getting AI assistance safely.

### Enroll the TOTP authenticator before starting

When additional permissions are enabled, setup displays a prominent TOTP
enrollment section with an importable `otpauth://` URI and a Base32 secret for
manual entry. Add it to your authenticator using **TOTP, SHA-1, 6 digits** and
the displayed period (30 seconds by default). Keep both the URI and secret
private; do not share terminal screenshots or captured setup output.

Interactive setup pauses until you press Enter to acknowledge enrollment.
This acknowledgement does not verify a code. Non-interactive setup does not
pause; the operator must enroll the secret before using admin actions.

If you missed the output, the existing secret is saved as
`NOSTR_ADMIN_TOTP_SECRET` in `~/.config/nostr-agent-bridge/env`; check
`NOSTR_ADMIN_TOTP_PERIOD` there as well. Inspect these locally, not in shared
logs. Do **not** generate a new secret or re-run with `--force` to recover it:
`--force` also regenerates the bot identity. An interrupted enrollment prompt
leaves the configuration saved and does not start the service.

NIP-17 encrypts Nostr messages in transit. A cloud-backed AI CLI still sends
the message content to its AI provider for processing.

Configuration does not itself start the bridge or enable autostart. Start the
service for a test without enabling it — once connected and listening, it
automatically sends the initial NIP-17 hello DM to the owner (required for
Keychat) so any immediate reply is processed right away:

```sh
systemctl --user start nostr-agent-bridge.service
journalctl --user -u nostr-agent-bridge.service -f
```

To re-send the greeting manually later (while the service is running), run
`nostr_bot.py --send-hello`.

Do not use `--force` merely to change access levels: the current setup helper
regenerates the bot identity when overwriting an existing configuration.
