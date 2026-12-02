# Upgrade & Customization Compatibility Contract

Core updates (`git pull && ./install.sh`) must not overwrite or break
operator-owned plugins, wrappers, or background jobs.

## 1. Directory ownership

| Directory | Owner | Behavior on `./install.sh` upgrade |
|---|---|---|
| `~/.local/share/nostr-agent-bridge/` | Core installer | Replaced on every upgrade. Never place custom code here. |
| `~/.config/nostr-agent-bridge/env` | Operator | Never overwritten if it exists. |
| `~/.config/nostr-agent-bridge/model-routing.json` | Operator | Never overwritten if it exists. |
| `~/.config/nostr-agent-bridge/plugins.json` | Operator | Never modified or deleted by `install.sh`. |
| `~/.config/nostr-agent-bridge/plugins/<name>/` | Operator | **User-owned plugins & customizings.** Never modified or deleted by `install.sh`. |
| `~/.local/state/nostr-agent-bridge/` | Runtime state | Preserved across upgrades (SQLite idempotency DB, bot state, lockouts). |

### Override precedence

When discovering plugins (`plugins available` / `plugins enable`), the bridge
checks:

1. `~/.config/nostr-agent-bridge/plugins/` (**custom / user-owned**, highest priority)
2. `~/.local/share/nostr-agent-bridge/plugins/` (**bundled**, fallback)

A custom plugin in `~/.config/nostr-agent-bridge/plugins/<name>/` with the same
name as a bundled plugin always wins and survives every core update intact.

## 2. Versioned subprocess protocol (`protocol_version: 1`)

Both `AGENT_BACKEND=command` wrappers and subprocess plugins receive
`"protocol_version": 1` in their JSON `stdin` envelope:

- **Plugins (`stdin`):** `protocol_version`, `plugin`, `trigger`, `args`,
  `request_id`, `admin_approved`
- **Command backends (`stdin`):** `protocol_version`, `prompt`,
  `conversation_id`, `admin_mode`, `model`, `request_id`

**Stability promise for `protocol_version: 1`:**

- Existing field names and semantics will not be renamed or removed in v1.
- New fields may only be added additively; plugins and wrappers should ignore
  unknown keys.
- Unknown optional fields in `plugins.json` and `plugin.json` are tolerated
  during loading.

## 3. Graceful degradation on startup

During daemon startup, each entry in `plugins.json` is validated independently.
If a single plugin is broken (for example, an executable was moved or removed),
the bridge logs a clear warning, skips only that broken entry, and keeps the
core bridge and all remaining plugins running.

## 4. Background / scheduled customizings (e.g. Wake-on-LAN schedules)

Do not patch background loops into `nostr_bot.py`. Instead:

1. Put the interactive chat commands (e.g. `wake`, `schedule add/list`) into a
   user-owned plugin under `~/.config/nostr-agent-bridge/plugins/<name>/`.
2. Run any periodic background work (e.g. checking a schedule file every minute)
   as an independent `systemd --user` timer.
3. Have that timer call `nostr_bot.py --notify "<message>"` when it wants to
   post a status update back into the same NIP-17 chat thread.

Because neither the user plugin nor the independent timer touches core files,
core upgrades remain drop-in safe.
