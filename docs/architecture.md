# Architecture and compatibility baseline

## Preservation rule

The running Raspberry Pi installation is the reference implementation. Work in
this repository must not require an in-place migration of that installation.
Generalization happens in a separate repository and is accepted only when the
existing behavior is covered by tests or an explicit compatibility note.

The initial public shape intentionally preserves the process boundaries:

1. one long-running Nostr listener/orchestrator;
2. one local CLI-agent subprocess per request;
3. local JSON state and SQLite idempotency;
4. fixed-command helper executables for optional side effects;
5. systemd supervision.

## Message flow

1. The listener subscribes to configured relays.
2. It unwraps and decrypts a supported direct message.
3. It rejects senders outside the allowlist and restricts command execution to
   the configured owner key.
4. It derives a stable request identifier and reserves the event in SQLite.
5. Built-in fixed commands are handled directly; other prompts are sent to the
   configured agent backend in safe mode.
6. If owner safe mode returns a `NEED_ADMIN` marker and admin mode is enabled,
   the exact task is stored as a short-lived pending action.
7. A valid, non-replayed TOTP response authorizes that pending task once.
8. The result is split into relay-safe chunks and returned using the incoming
   protocol.

## Trust boundaries

- **Relays are untrusted.** Duplicate, delayed, malformed, and replayed events
  are expected.
- **Message senders are untrusted.** The allowlist is a transport filter;
  command execution and approvals are currently owner-only.
- **Agent output is untrusted control data.** Only narrowly parsed markers may
  reach fixed-command helpers.
- **External content is untrusted.** Email, web, media, and document content
  must not authorize admin mode.
- **Optional helpers are separate executables.** They accept constrained
  arguments instead of arbitrary shell strings.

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
- bridge and WOL state
- idempotency and media databases
- `schedules.json`
- agent permission/settings files
- LocalSend device registry

## Compatibility strategy

The listener remains monolithic for the alpha release so the tested control flow
is retained. Backends and side-effect helpers have narrow subprocess boundaries.
Future extraction keeps the current call path available until compatibility
tests pass.
