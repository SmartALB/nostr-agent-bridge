# First plugin and user service

These optional examples assume an installed, running bridge, an owner-only
NIP-17 chat and an already enrolled TOTP authenticator. Complete
[onboarding](onboarding.md) first. Use a test deployment without sensitive data.
Commands marked **Terminal** run locally as the same unprivileged user as the
bridge; commands marked **Nostr chat** are messages to your bot. No sudo is needed.
Paths below assume default XDG locations.

Prefer a guided local menu? The
[plugin and service configuration wizard](configure-plugins-and-services.md)
can configure the bundled plugins, add/remove service grants without replacing
the entire allowlist, and create new services/timers after review.

## Get help safely

If plugins, JSON or systemd are unfamiliar, consider asking an AI assistant to
walk you through setup. Give it the project documentation and ask it to inspect
your installed version before suggesting changes. For example:

> Help me configure nostr-agent-bridge's bundled inbox-note and service-toggle
> plugins. Read docs/plugins-and-services.md, plugins/README.md and the bundled
> manifests first. Check existing files before editing, preserve existing
> configuration and keys, explain permissions, and ask before changes. Use only
> one harmless test user service, no sudo or unrestricted shell wrapper. Never
> display or request my secrets. Show how to test and undo each change.

AI-generated commands can be wrong: review them before execution. Never paste
your `env` file, private Nostr key (`nsec`), TOTP secret/import URI, API tokens
or unredacted logs into a chat. Share only redacted configuration when needed.
Do not grant extra permissions just because an assistant suggests doing so.

## 1. Enable the bundled notes plugin

The bundled manifest writes notes to
`~/.local/state/nostr-agent-bridge/inbox.md` by default. It does not need a
separate action workspace and does not use a model to save notes.

**Nostr chat:**

```text
plugins available
plugins enable inbox-note
```

The bridge asks for TOTP approval to enable the plugin. Check the pending
request, then send the current six-digit code as a separate message. This
changes the persistent plugin configuration; no bridge restart is required.

**Nostr chat — test:**

```text
plugins
note This is a test note.
note list
```

**Terminal — inspect the saved file:**

```sh
tail -n 20 "$HOME/.local/state/nostr-agent-bridge/inbox.md"
```

**Permission distinction:** enabling/disabling a plugin requires TOTP, but
the default inbox-note manifest does **not** require TOTP for each note.
It writes files outside the action workspace using its configured path.
Plugins have their own permissions; the AI action workspace is not a plugin
sandbox. Only enable trusted plugins.

To require TOTP for every invocation, edit **only the inbox-note entry** in
`~/.config/nostr-agent-bridge/plugins.json`, set `"requires_totp": true`,
preserve all other entries, then restart the bridge locally:

```sh
systemctl --user restart nostr-agent-bridge.service
```

For a custom destination, see the
[inbox-note configuration example](../plugins/inbox-note/README.md).
Use absolute paths and ensure the destination directory exists.

## 2. Create and test a harmless user service

This example logs a fixed message; it does not access documents or start a
network listener. First check whether
`~/.config/systemd/user/nostr-demo.service` already exists. **Do not overwrite
an existing unit.** If the name is taken, choose another name and substitute it
throughout this guide.

**Terminal:** create `~/.config/systemd/user/` if necessary, then save the
following as `~/.config/systemd/user/nostr-demo.service`:

```ini
[Unit]
Description=Harmless Nostr bridge demo

[Service]
Type=oneshot
ExecStart=/usr/bin/echo Nostr demo service started
RemainAfterExit=yes
NoNewPrivileges=yes
```

`RemainAfterExit=yes` keeps the unit `active (exited)` after the message is
logged, so start/stop can be demonstrated without a background process.
There is deliberately no autostart configuration.

**Terminal — test locally before allowing remote control:**

```sh
systemctl --user daemon-reload
systemctl --user start nostr-demo.service
systemctl --user status nostr-demo.service --no-pager
journalctl --user -u nostr-demo.service -n 10 --no-pager
systemctl --user stop nostr-demo.service
```

Review the unit and its executable before exposing a real service.
**Allowlisting a service name does not sandbox its code.** It runs with the
user's permissions, not confined to the bridge's action workspace. Do not
allowlist privileged wrappers, unrestricted command runners, the bridge
itself or desktop/session-critical services.

## 3. Allow the bot to control only that service

**Nostr chat:**

```text
plugins enable service-toggle nostr-demo.service
```

Approve the pending enable request with a fresh TOTP code. Then test:

```text
svc list
svc status nostr-demo.service
svc start nostr-demo.service
```

The bundled manifest allows `list` and `status` without a code, but requires
TOTP for `start`, `stop` and `restart`. After approving `start`, query status
again. Try `svc stop nostr-demo.service` and approve it with a new code. If a
code was just used, wait for the next time step: replay protection rejects it.

This enables an explicit command plugin, **not** a new natural-language AI
action permission. The wizard's `Allowed user units` setting instead scopes
the selected AI actions wrapper; its allowlist and the plugin's allowlist are
independent. For a fresh action-mode setup, you can enter
`nostr-demo.service` at that prompt after creating and testing the unit.
The workspace is still required for action mode.

For an existing deployment, the plugin route above adds service control without
regenerating keys. Do **not** re-run onboarding with `--force` to add a service:
that also replaces the bot identity and TOTP secret. If service-toggle is already
enabled, inspect its current configuration before changing its allowlist; do not
assume another enable command appends permissions. See
[plugin configuration](../plugins/README.md) for manual edits.

## 4. Undo the examples

**Nostr chat:** disable each plugin, approving each request with a fresh code:

```text
plugins disable service-toggle
plugins disable inbox-note
```

**Terminal:** stop the test unit, then remove **only the unit created for this
example**, and reload systemd:

```sh
systemctl --user stop nostr-demo.service
rm -- "$HOME/.config/systemd/user/nostr-demo.service"
systemctl --user daemon-reload
```

Do not delete the whole systemd directory or `plugins.json`: they may contain
other services or plugins. Disabling inbox-note preserves `inbox.md`, including
the request-ID comments used to deduplicate notes. Keep the file unless you
explicitly want to delete those notes. The bridge-wide SQLite idempotency
database is not plugin-specific and should not be deleted to remove inbox-note.
