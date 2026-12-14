# nostr-agent-bridge

Self-hosted bridge between Nostr direct messages and a local CLI AI agent.
No inbound HTTP port, public web UI, Telegram bot, or Discord bot is required.

> **Alpha:** the core is tested and installable, but the Nostr transport has not
> yet been tested in CI against live relays.

## Why this exists

Most remote interfaces for local CLI AI agents force an awkward trade-off:

- **Centralized chat bots** (Telegram, Discord, Slack) rely on third-party bot
  tokens and expose social/timing metadata to a central platform.
- **Self-hosted web UIs** require inbound ports, reverse proxies, DNS, or a
  permanent VPN on every client device.
- **Ad-hoc shell bots** either leave the agent powerless or expose unrestricted
  host access without a second factor or protection against duplicate relay
  deliveries.

`nostr-agent-bridge` combines three ideas to avoid those compromises:

1. **Outbound-only NIP-17 transport:** your Raspberry Pi or Linux workstation
   connects *outbound* to Nostr relays — no open ports, no bot tokens,
   end-to-end encrypted with Gift Wrap metadata protection, and usable from any
   NIP-17 client on mobile or desktop.
2. **Safe-by-default with one-action TOTP escalation:** normal chat runs in a
   tool-free safe mode. When a request needs privileges (via `!admin` or a
   safe-mode `[[NEED_ADMIN: ...]]` handoff), the bridge shows you the exact
   task and requires a fresh 6-digit TOTP code for that single run — never
   leaving an open admin session behind.
3. **Built for real side effects:** SQLite-backed idempotency suppresses
   duplicate relay events, and model routing with quota cooldowns balances fast
   and deep models automatically.

## Example use cases

- **Private "second brain" without cloud AI (`--mode safe+admin-ro`):** query
  an Obsidian/Markdown vault or local document archive (e.g. invoices,
  contracts, Paperless-ngx exports) from your phone over Nostr. Normal chat
  stays tool-free; read-only inspection (`Read`, `Glob`, `Grep`) of the chosen
  directory unlocks only after entering a 6-digit TOTP code, while all files
  remain strictly local.
- **Homelab & network control without SSH or exposed webhooks:** run the bridge
  on an always-on Raspberry Pi or home server and wire allowlisted admin
  actions or custom wrappers for:
  - waking a desktop workstation via Wake-on-LAN or managing wake schedules
    (see [`ideas/wake-on-lan/`](ideas/wake-on-lan/));
  - toggling local user services (such as a Snowflake proxy, Pi-hole pause,
    or scheduled jobs) behind TOTP approval;
  - triggering local-only `127.0.0.1` webhooks (e.g. n8n or Home Assistant)
    without opening inbound ports;
  - checking backup/system status (Borg/Restic, disk usage, `systemd` units)
    and restarting a single service only after TOTP confirmation;
  - controlling local devices like Bluetooth/PipeWire radio (see
    [`ideas/radio/`](ideas/radio/)) or fingerprint-pinned LocalSend transfers
    (see [`ideas/localsend-media/`](ideas/localsend-media/)).
- **Proactive alerts with an instant reply channel (`--notify`):** have a
  backup script, cron job, or `systemd` `OnFailure=` unit push a NIP-17 alert
  into the same chat thread, then immediately ask the agent for logs or trigger
  a TOTP-approved fix:

  ```bash
  ~/.local/share/nostr-agent-bridge/.venv/bin/python \
    ~/.local/share/nostr-agent-bridge/nostr_bot.py \
    --notify "Disk usage on /var exceeded 90%"
  ```

  Pass `--notify -` to read the alert body from standard input.
- **Developer workflow away from the desk:** monitor long-running builds/tests,
  summarize local logs, or triage recent diffs/TODOs in a repository over
  encrypted Nostr DMs.

## Features

- NIP-17 Gift Wrap transport; legacy NIP-04 can be enabled explicitly
- optional SOCKS5/Tor proxy routing (`NOSTR_SOCKS5_PROXY`, supporting `all` or `.onion`-only relays)
- fail-closed owner key plus transport-level sender allowlist
- durable SQLite idempotency for duplicate relay events
- metadata-only logging by default
- configurable model presets, routing, cooldowns, and fallbacks
- generic JSON-over-stdin command backend
- compatibility backend for `agy`
- optional one-task TOTP admin approval
- optional opt-in subprocess plugins (`plugins.json`, with optional TOTP gating)
- lightweight JSON i18n (`i18n/en.json` default + `i18n/de.json`, configured via `NOSTR_LANGUAGE`)

The fixed owner manages the deployment. Additional users can be registered with
`chat`, `operator` or `general` roles and their own TOTP authenticators.
Legacy transport-allowlist keys alone still cannot execute commands.
See [Reconfiguration and user management](docs/reconfigure-and-users.md) for
the local wizard, owner-chat commands and important shared-host security limits.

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
Signal control packets must not be forwarded to the agent backend. By default
(`NOSTR_AUTO_HELLO_ON_FIRST_START=1`), the running service sends that initial
NIP-17 greeting automatically once it is connected and actively listening for
replies (persisted per bot/owner pair so restarts do not spam). You can also
re-send it manually at any time while the service is running with `--send-hello`:

```bash
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/nostr_bot.py --send-hello
```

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
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/init_bridge.py
systemctl --user enable --now nostr-agent-bridge.service
journalctl --user -u nostr-agent-bridge.service -f
```

`init_bridge.py` generates a dedicated bot keypair, prints only the bot's `npub`
(never the `nsec`), and writes `env` and `model-routing.json` with mode `0600`
for a `claude`, `codex`, `agy`, `echo`, or `manual` preset. With `--preset claude`, you can
choose between:

- `--mode safe` (default): tool-free chat only (`NOSTR_ENABLE_ADMIN=0`);
- `--mode safe+actions`: keeps normal chats tool-free and configures the shared
  TOTP-gated deterministic action executor (`examples/claude_actions_backend.py`
  + `examples/action_executor.py`) for scoped workspace file operations
  (`list_files`, `read_file`, `write_file` inside `--admin-dir`) and allowlisted
  user services (`--allow-service NAME.service`) — matching Codex's
  `readonly+actions` capabilities;
- `--mode safe+admin-ro`: keeps normal chats tool-free and configures a
  TOTP-gated read-only admin wrapper
  (`examples/claude_admin_readonly_backend.py`) scoped to one directory you
  specify (`--admin-dir`).

Backend selection is explicit. `--preset codex --mode readonly` binds the
installed Codex CLI through `examples/codex_backend.py`, checks CLI options and
login, and uses backend-default model IDs. It does not use a separate API
client, container, or fork. **Codex's read-only sandbox is not tool-free**;
the Codex preset rejects `--mode safe`. Choose `readonly` for chat only or
`readonly+actions` for the opt-in profile below (interactive setup asks).
Chat-only mode enables no admin wrapper. For optional TOTP-approved actions,
choose `--preset codex --mode readonly+actions --admin-dir EXISTING_WORKSPACE`
and repeat `--allow-service NAME.service` for the user services you permit.
Then ask naturally in chat; **no `!admin` command is required**. The bridge
shows the stored task and waits for a fresh TOTP code before an action wrapper
plans and executes scoped file/user-service operations. Services execute as the
actual user, not in an isolation sandbox. Existing installs gain no action
rights automatically. See [docs/onboarding.md](docs/onboarding.md) for interactive backend discovery
and access levels, [docs/codex.md](docs/codex.md) for Codex permissions and
configuration, and [docs/antigravity.md](docs/antigravity.md) for the
Antigravity (`agy`) backend (`safe`, `safe+actions` and `safe+general`).

### Prepare a workspace for TOTP-approved actions

For an explicitly opted-in **third permission level**, Claude/Antigravity
`safe+general` and Codex `readonly+general` can execute a whole TOTP-approved task with general
user shell/file rights — including creating new user services and timers.
**Not a sandbox:** the task directory does not restrict host file access.
See [General user agent: permissions, setup and risks](docs/general-agent.md)
before choosing wizard option 3. Existing installs gain no new rights automatically.

If you select **With TOTP-approved additional permissions** (`safe+actions`
or `readonly+actions`), you need a **separate working directory**. The interactive
wizard suggests `$HOME/nostr-test`: **press Enter to use it**, or enter your own
absolute path. For example, user `alb` sees `/home/alb/nostr-test`.
If the chosen directory does not exist, the wizard asks whether to create it
with private permissions (`0700`). Creation requires an explicit `y` or `yes`;
the default is **No**. Existing directories are reused without changing their
permissions.

Scripted setup with `--admin-dir` still requires an existing directory and
never creates it automatically. Prepare it first, for example:

```sh
mkdir -p "$HOME/nostr-test"
```

Then pass `--admin-dir "$HOME/nostr-test"`.

This is the scope for TOTP-approved file listing, reading and writing — **not
the storage location for the TOTP secret**. Use a test folder without sensitive
data, not your whole home directory or a secrets directory. The TOTP secret
is saved separately in `~/.config/nostr-agent-bridge/env`.

**Chat-only mode needs no action workspace.** The separate `safe+admin-ro`
mode instead asks for an existing directory to inspect read-only.

For an existing custom backend wrapper, bind it directly during setup:

```bash
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/init_bridge.py \
  --owner YOUR_NPUB --preset manual \
  --agent-command '/absolute/path/to/your-wrapper --optional-argument'
```

The executable must exist, be executable, and have an absolute path that does
not require quoting (for example, no spaces). Arguments may be quoted, but
backslashes and line breaks are rejected for environment-file compatibility. Setup
validates the command without running it and writes it into `AGENT_COMMAND`;
no subsequent config edit is necessary. Operators remain responsible for the
wrapper's permissions and authentication. Without `--agent-command`, the manual
preset still writes a placeholder that must be replaced before starting.

`init_bridge.py` refuses to overwrite an already configured `env` file unless
`--force` is passed.

For later changes, use the key-preserving configuration wizard instead:

```sh
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/configure_bridge.py
```

It manages additional user keys/roles/TOTP and basic bot settings without
replacing the bot identity or owner secret. See
[the reconfiguration guide](docs/reconfigure-and-users.md).
It also provides plugin configuration and service allowlists, and can create
new reviewed user services or periodic timers with separate confirmations for
bot control, autostart and immediate start. See
[the plugin/service wizard guide](docs/configure-plugins-and-services.md).

The installer does not overwrite an existing environment file. It installs:

```text
~/.local/share/nostr-agent-bridge/       code, init helper, examples, and venv
~/.config/nostr-agent-bridge/env         secrets and configuration (0600)
~/.local/state/nostr-agent-bridge/       state and SQLite databases (0700)
~/.config/systemd/user/                  user service
```

By default, the bridge publishes its NIP-17 DM relay list (`kind:10050`,
controlled by `NOSTR_PUBLISH_DM_RELAYS=1`) so clients can discover where to
deliver DMs without publishing a public profile (`NOSTR_PUBLISH_PROFILE=0`).

Before the first start, replace every `example-*` model ID in
`model-routing.json` with IDs accepted by your backend. Startup fails closed
while placeholder IDs remain. Set an ID to JSON `null` when the backend should
choose its own default model. The installer generates the user unit from the
effective XDG paths.

## Chat commands

Most built-in commands accept an optional leading `/` (for example `/help`,
`/model`, `/plugins`, `/new`). Anything that does not match a built-in command
or an enabled plugin trigger is sent directly to the configured agent backend.

### General & session

| Command | Who | Description |
| --- | --- | --- |
| `help` / `hilfe` / `?` | Owner & members | Show available commands (and role info for members) |
| `/status` | Owner | Show bridge health (uptime, relays, backend, cooldowns, plugins, members) |
| `new` / `reset` | Owner & members | Start a new agent session (clears conversation context) |
| `model` / `modell` | Owner & members | Show current model mode and presets |
| `model <mode>` | Owner & members | Switch model mode (`auto`, `fast`, `low`, `medium`, `high`, `fallback_a`, `fallback_b`, `default`, or a model ID) |
| `route <request>` | Owner | Preview model routing and fallback chain without calling a model |
| `#<preset> <prompt>` | Owner & members | One-off inline model override for a single message (e.g. `#high …`) |
| `ai <prompt>` / `ask <prompt>` | Owner | Optional explicit prefix to forward a prompt to the agent backend |
| `cancel` / `abbruch` / `stop` | Owner & members | Cancel a pending 2FA confirmation |
| `abort` | Owner & members | Terminate a currently running agent task |

### Plugins

| Command | Who | Description |
| --- | --- | --- |
| `plugins` | Owner & members | List enabled plugins and triggers |
| `plugins commands [all\|<name>]` / `plugins befehle [alle\|<name>]` | Owner & members | List commands of enabled plugins, all installed catalog plugins (`all`/`alle`), or a single plugin |
| `plugins available` | Owner | List installed plugins from the catalog |
| `plugins enable <name> [arg]` | Owner (2FA) | Enable a catalog plugin live |
| `plugins disable <name>` | Owner (2FA) | Disable an enabled plugin live |
| `plugins help` | Owner | Show plugin command help |
| `<trigger> [args]` | Owner & members | Run an enabled plugin directly (TOTP-gated actions require 2FA) |

### Admin & user management

| Command | Who | Description |
| --- | --- | --- |
| `!admin <task>` | Owner & enrolled `operator`/`general` | Request one-time TOTP-protected admin execution |
| `enroll <6-digit-code>` | Members | Activate a member's own TOTP authenticator |
| `users` / `users list` | Owner | List registered members, roles, and TOTP status |
| `users add <npub> <chat\|operator\|general>` | Owner (2FA) | Register a new member |
| `users role <npub> <chat\|operator\|general>` | Owner (2FA) | Change a member's role |
| `users remove <npub>` | Owner (2FA) | Remove a member |
| `users reset-totp <npub>` | Owner (2FA) | Rotate a member's TOTP secret |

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
load their own provider credentials. If your wrapper invokes a coding-agent CLI
with tools disabled, override its default coding-agent system prompt (as in
`examples/claude_backend.py`) so the model does not hallucinate tool calls. See
`examples/echo_backend.py`.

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
AGENT_COMMAND=/home/YOUR_USER/.local/share/nostr-agent-bridge/examples/claude_backend.py
AGENT_WORKDIR=/home/YOUR_USER/.local/state/nostr-agent-bridge
```

If `claude` is not on the service `PATH`, include its absolute location:

```ini
AGENT_COMMAND=/home/YOUR_USER/.local/share/nostr-agent-bridge/examples/claude_backend.py --claude-bin /absolute/path/to/claude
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
dedicated security profile. Approval applies to one stored task, is restricted
to `NOSTR_OWNER_PUBKEY`, and persists lockouts after repeated failed attempts
across service restarts.

Generate a dedicated TOTP secret and `otpauth://` URI with:

```bash
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/totp_util.py --generate
```

`NOSTR_ADMIN_TOTP_PERIOD` defaults to `30` seconds for broad compatibility with
standard authenticator apps. To avoid rushing when copying codes over mobile
Nostr relays, consider using a longer period (for example `--period 60` and
`NOSTR_ADMIN_TOTP_PERIOD=60`) together with a flexible authenticator app that
respects custom TOTP periods, such as **KeePassXC**, **KeePassDX**, or
**Aegis**.

### Scoped admin wrappers (read-only vs. allowlisted actions)

The repository ships [`examples/claude_admin_readonly_backend.py`](examples/claude_admin_readonly_backend.py)
as a safe starting point for TOTP-approved read-only inspection (`Read`, `Glob`,
`Grep` confined to explicit `--allow-dir` paths, never reusing safe-mode
sessions).

If you want TOTP-approved tasks to perform concrete host actions — such as
toggling a user service (e.g. a Snowflake proxy), triggering Wake-on-LAN, or
managing scheduled jobs — copy the admin wrapper to your private config
directory and allowlist only the exact commands you intend to expose instead of
granting unrestricted shell access, for example:

```text
--tools Read,Glob,Grep,Bash
--allowedTools "Read,Glob,Grep,Bash(systemctl --user start snowflake*),Bash(systemctl --user stop snowflake*),Bash(/usr/local/bin/wake-desktop)"
```

Keep the bridge running as an unprivileged user (no passwordless `sudo`) and
never reuse a privileged wrapper as `AGENT_COMMAND`.

## Plugins

The bridge supports **strict opt-in subprocess plugins** configured in
`~/.config/nostr-agent-bridge/plugins.json`. Plugins use the same
JSON-over-stdin protocol as the generic backend, run without a shell or access
to Nostr/TOTP secrets, and can optionally require a 6-digit TOTP code
(`"requires_totp": true`). Enabled plugins are also exposed to the safe-mode
agent (controlled by `NOSTR_AGENT_PLUGIN_TOOLS=1`), so natural-language
requests can trigger non-TOTP plugins or queue TOTP-protected plugin actions
via `[[NEED_PLUGIN: <trigger> [args]]]`.

Bundled reference plugins live under [`plugins/`](plugins/):

- [`plugins/bitaxe/`](plugins/bitaxe/) — monitor (and optionally TOTP-restart)
  a local Bitaxe miner via the AxeOS REST API;
- [`plugins/inbox-note/`](plugins/inbox-note/) — idempotent Markdown inbox
  capture with `request_id` deduplication;
- [`plugins/service-toggle/`](plugins/service-toggle/) — TOTP-gated,
  allowlisted `systemctl --user` service controller;
- [`plugins/tor-status/`](plugins/tor-status/) — read-only local Tor daemon
  status, circuits, streams (with `.onion` redaction), and relay peers via
  `ControlPort` (`SAFECOOKIE`/cookie auth, stdlib-only).

See [`plugins/README.md`](plugins/README.md) for the protocol, security model,
and example `plugins.json`.

New to plugins or systemd? Follow the
[step-by-step plugin and user-service guide](docs/plugins-and-services.md):
enable a notes plugin, create a harmless test service, allowlist it, test TOTP
approval and undo the setup. It also explains how to ask an AI assistant for
help safely — without sharing secrets or granting unnecessary permissions.

## Upgrades & backwards compatibility

Core updates (`./update.sh`, or manually `git pull --ff-only && ./install.sh`)
are designed not to break operator-owned plugins, wrappers, or configurations:

- **Strict directory separation:** `./install.sh` updates only
  `~/.local/share/nostr-agent-bridge/` and never overwrites
  `~/.config/nostr-agent-bridge/` (`env`, `model-routing.json`, `plugins.json`,
  and custom plugins under `~/.config/nostr-agent-bridge/plugins/`) or
  `~/.local/state/nostr-agent-bridge/`.
- **Custom plugin override:** plugins in `~/.config/nostr-agent-bridge/plugins/`
  take precedence over bundled plugins of the same name and survive every core
  update.
- **Stable `protocol_version: 1` contract:** plugins and command backends
  receive `"protocol_version": 1`; existing v1 fields remain stable, new fields
  are additive only, and unknown config keys are ignored.
- **Fault isolation on startup:** if a single entry in `plugins.json` is
  broken, the bridge logs a warning and skips only that entry while keeping the
  core and all other plugins running.
- **Background customizings:** keep periodic tasks (such as Wake-on-LAN
  schedules) in independent `systemd --user` timers calling
  `nostr_bot.py --notify` instead of patching `nostr_bot.py`.

See [`docs/compatibility.md`](docs/compatibility.md) for the full contract.

### Uninstall

To completely remove a local installation (including service unit, config, and
state):

```bash
systemctl --user disable --now nostr-agent-bridge.service
rm -f ~/.config/systemd/user/nostr-agent-bridge.service
systemctl --user daemon-reload
rm -rf ~/.local/share/nostr-agent-bridge ~/.config/nostr-agent-bridge ~/.local/state/nostr-agent-bridge
```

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

## Support & Zaps

If you find this project useful, sats and Nostr zaps are always appreciated:

- **Lightning / BIP-353:** `₿kiwiappeal50@phoenixwallet.me`
- **Nostr:** [`npub1lg7fsn24xm47yx7yr7xl2wgwjw2wcn06daxtverq068dtgwkd98sf6ge63`](https://njump.me/npub1lg7fsn24xm47yx7yr7xl2wgwjw2wcn06daxtverq068dtgwkd98sf6ge63)

## License

GNU Affero General Public License v3.0 only. See [LICENSE](LICENSE).
