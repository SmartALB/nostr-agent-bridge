# Architecture and compatibility baseline

## Core scope

The public project is a generic bridge, not a packaged home-automation setup.
Its process boundaries are:

1. one long-running Nostr listener/orchestrator;
2. one local CLI-agent subprocess per request;
3. local JSON state and SQLite idempotency;
4. systemd supervision.

## Message flow

1. The listener subscribes to configured relays.
2. It unwraps and decrypts a supported direct message.
3. It rejects senders outside the allowlist and restricts command execution to
   the configured owner key.
4. It derives a stable request identifier and reserves the event in SQLite.
5. Bridge-management commands are handled directly; other prompts are sent to
   the configured agent backend in safe mode.
6. If owner safe mode returns a `NEED_ADMIN` marker and admin mode is enabled,
   the exact task is stored as a short-lived pending action.
7. A valid, non-replayed TOTP response authorizes that pending task once.
8. The result is split into relay-safe chunks and returned using the incoming
   protocol.

## Keychat initial contact

Testing with Keychat showed an ordering requirement at the client integration
boundary: the bot should send the first regular NIP-17 DM to the owner before
the owner attempts to start the chat in Keychat. When the Keychat user starts
first, the bridge may receive Keychat Signal-protocol setup messages such as a
JSON control packet with `type=101`, while a usable regular NIP-17 conversation
is not established.

The generic bridge supports NIP-17 transport only; it does not implement
Keychat's separate Signal protocol. Keychat control packets are protocol data,
not agent prompts, and must be ignored rather than passed to the backend.

An initial bot-to-owner DM is therefore a deployment prerequisite for the
tested Keychat setup. When `NOSTR_AUTO_HELLO_ON_FIRST_START=1` (the default),
the running daemon automates this initial contact after subscribing to incoming
DMs:

1. sends only to the explicitly configured owner;
2. runs only after at least one configured relay is connected and the DM
   subscription is active (so immediate replies are not dropped as offline
   backlog);
3. persists successful delivery per bot/owner pair in `bot_state.json` to avoid
   restart spam;
4. retries on the next start only when no relay acknowledged the event;
5. supports explicit manual resending via `--send-hello`;
6. avoids logging the message body by default.

This behavior is an empirical Keychat compatibility constraint and is not part
of the NIP-17 protocol itself.

## Trust boundaries

- **Relays are untrusted.** Duplicate, delayed, malformed, and replayed events
  are expected.
- **Message senders are untrusted.** The allowlist is a transport filter;
  command execution requires either the fixed owner or a registered member role.
  Transport-only allowlist keys still receive no command rights. Members have
  independent TOTP enrollment/replay/lockout; management remains owner-only.
  See [reconfiguration and users](reconfigure-and-users.md).
- **Agent output is untrusted.** The bridge returns it as text and recognizes
  only its own narrowly scoped admin marker.
- **External content is untrusted.** Email, web, media, and document content
  must not authorize admin mode.

## Backends

The orchestrator calls one backend function and retains at-most-once behavior
around that call. Two implementations are available:

- `command`: generic JSON request over stdin, plain text or JSON response on
  stdout, no shell, and a minimal child environment;
- `agy`: compatibility adapter preserving the reference deployment's CLI
  arguments and conversation handling.

Model IDs and labels are data in `model_routing.json`, not compiled policy.
Safe/admin context may be supplied by separate files. Admin execution always
requires a dedicated command or settings profile.

## Configuration and state

The default user paths follow XDG conventions:

```text
$XDG_CONFIG_HOME/nostr-agent-bridge/env
$XDG_STATE_HOME/nostr-agent-bridge/state.json
$XDG_STATE_HOME/nostr-agent-bridge/idempotency.sqlite3
```

Runtime files are deliberately excluded from Git:

- environment/secret files
- bridge state and idempotency databases
- agent permission/settings files

## Compatibility strategy

The listener remains monolithic for the alpha release so the tested transport,
authorization, admin, and idempotency control flow stays easy to audit. Device
automation is deliberately outside the core. The `ideas/` directory contains
non-installed historical references, not a stable extension interface.
