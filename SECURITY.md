# Security

## Reporting

Do not open a public issue containing keys, direct messages, relay logs,
deployment identifiers, IP addresses, or database contents. Until a private
reporting address is published, open a minimal issue asking for a private
contact channel.

## Deployment assumptions

- Use a dedicated Nostr key for the bridge.
- Keep `~/.config/nostr-agent-bridge/env` mode `0600`.
- Allowlist explicit sender public keys.
- Use one explicitly configured owner key. Remote user and plugin management
  remain owner-only. Additional members require an explicit role in the private
  `users.json`; the legacy transport allowlist does not grant command rights.
- Action members must enroll independent TOTP secrets. Their replay cursors and
  lockouts are separate from the owner and shared across their action types.
- Operator access never falls back to a general-agent backend. Enabled plugins
  and their data are shared, not per-user sandboxes. A general user running as
  the bridge OS account can read/alter the registry and other users' secrets.
  Use separate OS identities/instances for mutually untrusted users.
  See [docs/reconfigure-and-users.md](docs/reconfigure-and-users.md).
- Prefer NIP-17-only mode unless legacy compatibility is required.
- Run the safe agent profile without sudo.
- Treat the admin flow as approval for one stored task, not as a timed general
  admin session.
- Leave admin mode disabled unless a separate restricted admin command/settings
  profile exists. Startup fails closed when this requirement is not met.
- Codex `readonly+actions` is an explicit opt-in to TOTP-approved user-code
  execution via named user services. Workspace/unit allowlists constrain the
  executor, not the runtime access of service code. It does not grant root or
  isolate a service from the user's other files. See `docs/codex.md`.
- Leave message-content logging disabled. Normal logs contain metadata, lengths,
  request IDs, and result classifications rather than decrypted content.
- General user-agent modes (`safe+general` / `readonly+general`) are a separate
  high-risk opt-in, not a sandbox or deterministic action allowlist. A TOTP code
  approves the entire task, not individual commands. Host-readable credentials
  and bridge keys/state remain accessible to that agent. Prompt restrictions
  are not OS enforcement, and created services/timers can outlive the task.
  No sudo rights are added; existing privilege paths are not isolated.
  See [docs/general-agent.md](docs/general-agent.md).
- Keep system and user services patched and monitor their logs.

NIP-17 hides message content from relays and reduces exposed metadata, but it
does not hide all network metadata. Relays and network observers can still
learn timing, traffic patterns, relay usage, and connection addresses. To hide
the bridge host's IP address from relays (or connect to `.onion` relays), set
`NOSTR_SOCKS5_PROXY=127.0.0.1:9050` (with `NOSTR_SOCKS5_PROXY_TARGET=all` or
`onion`).

For the tested Keychat integration, the bot must initiate the regular NIP-17
conversation with the owner. This initial message exposes the same timing and
relay metadata as any other NIP-17 message. Do not treat Keychat `type=101`
Signal-protocol setup packets as commands or forward them to the agent backend.

Pending admin tasks and backend conversation IDs are stored locally in the
private state directory. Operators must apply an appropriate backup and
retention policy to that directory.

## Out of scope

The bridge cannot protect a host that is already compromised, a leaked Nostr
secret key, a compromised owner device, or a maliciously configured agent
backend. Code under `ideas/` is non-core reference material with its own trust
and network boundaries.
