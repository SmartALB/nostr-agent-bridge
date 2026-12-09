# Plugins

`nostr-agent-bridge` supports **strict opt-in subprocess plugins** configured in
`~/.config/nostr-agent-bridge/plugins.json` (override with `NOSTR_PLUGINS_FILE`).

Plugins are **never enabled automatically**. If `plugins.json` does not exist,
the bridge runs with zero plugins active.

For a complete first setup with notes, a harmless demo user service, TOTP
approval and cleanup, follow
[First plugin and user service](../docs/plugins-and-services.md).
The [local configuration wizard](../docs/configure-plugins-and-services.md)
also manages installed plugins and exact service grants, and can create new
reviewed user services/timers without manually editing JSON or unit files.

## Security model

- **Process isolation:** plugins run as separate child processes with no shell
  and a minimal environment (`PATH`, `HOME`, `LANG`, `LC_ALL`, plus
  `XDG_RUNTIME_DIR` / `DBUS_SESSION_BUS_ADDRESS` when present). They never
  receive `NOSTR_BOT_NSEC` or `NOSTR_ADMIN_TOTP_SECRET`.
- **Absolute executable paths only:** `command[0]` must be an existing absolute
  executable file.
- **No core command hijacking:** triggers cannot override reserved core commands
  (`status`, `help`, `model`, `route`, `reset`, `plugins`, `!admin`, etc.) or
  collide with another plugin.
- **Built-in TOTP gating:** set `"requires_totp": true` to gate an entire
  plugin, or `"totp_subcommands": ["start", "stop", "restart"]` to keep
  read-only subcommands (like `status` or `list`) fast for the owner while enforcing
  6-digit TOTP approval, replay protection, and persistent lockout for mutating
  subcommands.
- All registered members (`chat`, `operator`, `general`) can invoke enabled
  plugins directly whenever the plugin/subcommand does **not** require TOTP.
  TOTP-gated plugins and `totp_subcommands` still require an enrolled
  `operator`/`general` role plus the member's own 6-digit TOTP. Plugin
  enable/disable management remains owner-only. Plugins and their data are
  shared resources; see [member roles](../docs/reconfigure-and-users.md).
- **Strict timeout:** plugins are terminated as a full process group if they
  exceed `timeout_seconds` (`1..120`, default `15`).

## Protocol

Each plugin reads one JSON object from `stdin`:

```json
{
  "plugin": "inbox-note",
  "trigger": "note",
  "args": "Buy oat milk",
  "request_id": "nostr-...",
  "admin_approved": false
}
```

And writes one JSON object to `stdout` (or plain text):

```json
{"response": "Saved note."}
```

Or on error:

```json
{"error": "Reason"}
```

Because plugins speak JSON over stdin/stdout, they can be written in any
language (Python, Bash, Go, Rust, etc.).

## Example `plugins.json`

Copy into `~/.config/nostr-agent-bridge/plugins.json` (`chmod 600`) and replace
`YOUR_USER`:

```json
{
  "schema_version": 1,
  "plugins": [
    {
      "name": "inbox-note",
      "triggers": ["note", "/note"],
      "command": [
        "/home/YOUR_USER/.local/share/nostr-agent-bridge/plugins/inbox-note/inbox_note.py",
        "--file",
        "/home/YOUR_USER/Documents/inbox.md"
      ],
      "requires_totp": false,
      "timeout_seconds": 10
    },
    {
      "name": "service-toggle",
      "triggers": ["svc", "/svc"],
      "command": [
        "/home/YOUR_USER/.local/share/nostr-agent-bridge/plugins/service-toggle/service_toggle.py",
        "--allow-service",
        "snowflake-proxy.service"
      ],
      "requires_totp": true,
      "timeout_seconds": 15
    }
  ]
}
```

Send `plugins` in your Nostr chat to list active plugins and their triggers, or
list all plugin commands (available to both owner and registered members):

- `plugins commands` / `plugins befehle` — list commands of all enabled plugins
- `plugins commands all` / `plugins befehle alle` — list commands of all enabled
  and installed catalog plugins
- `plugins commands <name>` — list commands of one specific plugin

Commands are read from an optional `"commands"` array in `plugins.json` or
`plugin.json` (each entry has `"usage"`, optional `"description"`, and optional
`"requires_totp"`, with `{trigger}` replaced by the plugin's primary trigger).
For enabled plugins without declarative `"commands"`, the bridge falls back to
calling `<trigger> help` (unless the plugin requires TOTP for `help`).

Manage pre-installed plugins live over Nostr with 2FA (owner-only, requires
`NOSTR_ADMIN_TOTP_SECRET` in `env`):

- `plugins available` — list pre-installed plugins from the catalog
- `plugins enable <name> [arg]` — confirm with 6-digit TOTP code to enable live
  (e.g. `plugins enable inbox-note` or
  `plugins enable service-toggle snowflake-proxy.service`)
- `plugins disable <name>` — confirm with 6-digit TOTP code to disable live

Chat re-enabling rebuilds that plugin from its manifest and replaces its
previous settings/allowlist. The local wizard instead supports targeted service
add/remove operations that preserve other grants and plugin settings. Local
plugin edits are reloaded on the next received bot command; pending owner
plugin approvals are then cancelled.

Only pre-installed, manifest-backed plugins in the bridge's `plugins/`
directory can be enabled this way — the bridge never lets a remote chat create
arbitrary executables.

## Bundled reference plugins

- [`bitaxe/`](bitaxe/) — monitor (and optionally TOTP-restart) a local Bitaxe
  miner via the AxeOS REST API.
- [`inbox-note/`](inbox-note/) — idempotent Markdown inbox capture (e.g. for
  Obsidian or plain text notes) with `request_id` deduplication.
- [`service-toggle/`](service-toggle/) — TOTP-gated, allowlisted
  `systemctl --user` controller (e.g. Snowflake proxy or local user services).

Hardware-specific historical experiments (Wake-on-LAN, Bluetooth/PipeWire radio,
LocalSend/media) live under [`../ideas/`](../ideas/) and can be wrapped with
the same JSON-over-stdin protocol.
