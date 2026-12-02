# nostr-agent-bridge

Self-hosted bridge between Nostr direct messages and a local CLI AI agent.
No inbound HTTP port, public web UI, Telegram bot, or Discord bot is required.

> **Alpha:** the core is tested and installable, but the Nostr transport has not
> yet been tested in CI against live relays.

## Features

- NIP-17 Gift Wrap transport; legacy NIP-04 can be enabled explicitly
- fail-closed owner key plus transport-level sender allowlist
- durable SQLite idempotency for duplicate relay events
- metadata-only logging by default
- configurable model presets, routing, cooldowns, and fallbacks
- generic JSON-over-stdin command backend
- compatibility backend for `agy`
- optional one-task TOTP admin approval

All commands are currently owner-only. Extra allowlist keys are accepted at the
transport boundary but cannot execute bridge commands.

## Architecture

```text
Nostr client → relays → bridge
                         ├── owner/allowlist validation
                         ├── NIP-17/NIP-04 decryption
                         ├── SQLite idempotency
                         ├── model routing
                         ├── command or agy backend
                         └── optional one-task admin approval
```

See [docs/architecture.md](docs/architecture.md) and
[SECURITY.md](SECURITY.md).

## Keychat interoperability

In the tested Keychat flow, the bridge must send the first regular NIP-17
message to the owner. If the Keychat user starts the conversation first,
Keychat may send `type=101` Signal-protocol setup messages instead of a regular
NIP-17 chat message, and the conversation may not become usable by this bridge.

Treat an initial bot-to-owner NIP-17 DM as a deployment requirement when using
Keychat. The bridge does not implement Keychat's separate Signal protocol, and
Signal control packets must not be forwarded to the agent backend. Automated,
persistently idempotent initial-contact delivery is not yet implemented in this
alpha release.

This is observed Keychat interoperability behavior, not a requirement of the
NIP-17 specification. See
[docs/architecture.md](docs/architecture.md#keychat-initial-contact).

## Install

Requirements:

- Linux with Python 3.11 or newer
- user-level systemd
- a dedicated Nostr keypair
- a local agent command that implements the protocol below

```bash
git clone https://github.com/SmartALB/nostr-agent-bridge.git
cd nostr-agent-bridge
./install.sh
$EDITOR ~/.config/nostr-agent-bridge/env
$EDITOR ~/.config/nostr-agent-bridge/model-routing.json
systemctl --user enable --now nostr-agent-bridge.service
journalctl --user -u nostr-agent-bridge.service -f
```

The installer does not overwrite an existing environment file. It installs:

```text
~/.local/share/nostr-agent-bridge/       code and virtual environment
~/.config/nostr-agent-bridge/env         secrets and configuration (0600)
~/.local/state/nostr-agent-bridge/       state and SQLite databases (0700)
~/.config/systemd/user/                  user service
```

Before the first start, replace every `example-*` model ID in
`model-routing.json` with IDs accepted by your backend. Startup fails closed
while placeholder IDs remain. Set an ID to JSON `null` when the backend should
choose its own default model. The installer generates the user unit from the
effective XDG paths.

## Generic command backend

Set:

```ini
AGENT_BACKEND=command
AGENT_COMMAND=/absolute/path/to/your-agent-wrapper
AGENT_WORKDIR=/absolute/working/directory
AGENT_TIMEOUT_SECONDS=180
```

The command is parsed as an argument vector and executed **without a shell**. It
receives one JSON object on standard input:

```json
{
  "prompt": "[Context: ...]\n\nUser request",
  "conversation_id": null,
  "admin_mode": false,
  "model": "provider-model-id",
  "request_id": "nostr-..."
}
```

It may return plain text, or:

```json
{
  "response": "Answer",
  "conversation_id": "optional-backend-conversation-id"
}
```

On failure it may exit nonzero or return `{"error":"..."}`. The bridge passes
only `PATH`, `HOME`, `LANG`, and `LC_ALL` to this subprocess; wrappers should
load their own provider credentials. See `examples/echo_backend.py`.

### Claude Code example

[`examples/claude_backend.py`](examples/claude_backend.py) is a practical
read-only wrapper for the Claude Code CLI. It uses the official non-interactive
JSON interface, preserves the Claude session ID as `conversation_id`, disables
built-in and MCP tools, disables project customizations with `--safe-mode`,
passes the untrusted prompt over standard input, rejects admin mode, and invokes
the CLI without a shell. Organization-managed Claude Code policy may still
apply.

Authenticate Claude Code interactively first, then configure an absolute
wrapper path:

```ini
AGENT_BACKEND=command
AGENT_COMMAND=/absolute/path/to/nostr-agent-bridge/examples/claude_backend.py
AGENT_WORKDIR=/absolute/safe/working/directory
```

If `claude` is not on the service `PATH`, include its absolute location:

```ini
AGENT_COMMAND=/absolute/path/to/examples/claude_backend.py --claude-bin /absolute/path/to/claude
```

This example deliberately cannot perform tool actions. Do not reuse it as
`AGENT_ADMIN_COMMAND`. The bridge's `AGENT_TIMEOUT_SECONDS` setting is the
single timeout authority and terminates the complete backend process group.
Review the current
[Claude Code CLI reference](https://docs.anthropic.com/en/docs/claude-code/cli-reference)
before adapting its permission or tool flags.

## Admin mode

Admin mode is disabled by default. Enabling it requires all of:

```ini
NOSTR_ENABLE_ADMIN=1
NOSTR_ADMIN_TOTP_SECRET=...
AGENT_ADMIN_COMMAND=/absolute/path/to/a/restricted-admin-wrapper
```

For the `agy` backend, `AGY_ADMIN_SETTINGS` must point to an existing restrictive
settings profile instead. Startup fails if admin mode is enabled without its
dedicated security profile. Approval applies to one stored task and is
restricted to `NOSTR_OWNER_PUBKEY`.

## Ideas, not core features

The root project intentionally contains only the generic bridge. Historical
experiments for Wake-on-LAN, radio, LocalSend, and media/PDF handling live under
[`ideas/`](ideas/). They are not installed, imported, enabled, or supported by
the bridge. Treat them as reference material for backend wrappers, not as a
stable plugin API.

Device actions belong behind an operator-controlled backend policy. If an idea
performs side effects, propagate the bridge `request_id` and preserve
at-most-once behavior.

The bridge intentionally accepts only messages created while the current
process is online (with a small clock-skew allowance). Relay history is fetched
for NIP-17 gift-wrap compatibility, but offline backlog is not executed.

## Development

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest -v
```

Never commit an `nsec`, TOTP secret, state file, database, agent credentials,
or deployment-specific identifiers.

## License

GNU Affero General Public License v3.0 only. See [LICENSE](LICENSE).
