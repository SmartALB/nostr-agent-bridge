# Reconfigure an existing bridge and add users

Use the configuration helper, **not** `init_bridge.py --force`. Reconfiguration
preserves the bot identity, owner key, owner TOTP, model routing, and unknown
settings. Nothing here starts a new bot identity.

After updating/installing the code, open the local wizard as the same OS user:

```sh
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/configure_bridge.py
```

It can list/add/remove users, change roles, enroll/reset a user's own TOTP, and
edit the bot name, reply language and relays. Menu **8** manages installed
plugins; menu **9** manages service allowlists and creates reviewed new user
services or periodic timers. See [the plugin/service wizard guide](configure-plugins-and-services.md).
User changes are read live. Name,
language and relay changes require restarting the service; the wizard prints
the command rather than restarting it for you.

## Roles and authority

The **owner is a fixed public key**, not a role that can be assigned to another
user. Only that key can manage users and enable/disable plugins through Nostr.
The helper does not change the owner or regenerate their secrets.

| Member role | Restricted chat | Enabled plugins | Agent tasks after own TOTP |
| --- | --- | --- | --- |
| `chat` | Yes | Non-TOTP commands only | No |
| `operator` | Yes | Non-TOTP directly; TOTP commands after own TOTP | Scoped backend only |
| `general` | Yes | Non-TOTP directly; TOTP commands after own TOTP | Up to the globally configured level, including level 3 if enabled |

No member gains more backend capabilities than the deployment has configured.
Chat remains the selected restricted backend: Claude is tool-free, agy uses
strict deny rules, Codex is read-only but **not tool-free**. Roles do not add
filesystem isolation to any backend.

Members may reset their own conversation with `new` and change their own model
mode with `model <mode>`. Chat sessions/model settings are keyed by sender.
Adding a key only to legacy `NOSTR_ALLOWED_PUBKEYS` still gives **no command
rights**; explicitly register members in the user registry.

**Shared resources:** all registered members can invoke enabled plugins whose
command does not require TOTP, including plugins with shared files or state.
Plugins do not become per-user sandboxes. TOTP-gated plugins and
`totp_subcommands` still require an enrolled `operator`/`general` role and that
member's own TOTP. Do not register someone who must not access the enabled
plugins' data.

**Automatic welcome DM:** when `NOSTR_AUTO_HELLO_ON_FIRST_START` is enabled
(the default), newly added members automatically receive a one-time initial
NIP-17 welcome DM — immediately when added via owner chat (`users add`), or on
the next bridge startup when added locally. Delivery is tracked per
`bot:member` pair in `state.json` so restarts do not spam.

**General users are highly trusted:** an unsandboxed level-3 task runs as the
bridge's OS account and can read other users' data, credentials, the user
registry, owner TOTP and bot keys, or change code and policy. Dispatcher role
checks do not protect against a malicious general agent with host access.
Use separate OS accounts/instances or real isolation for mutually untrusted
users. See [the general-agent security boundary](general-agent.md).

## Add a user locally

Use menu **Add user**, paste their **public** `npub` and select a role.
Never paste an `nsec`. The default role is `chat`.

For explicit CLI operations:

```sh
PY="$HOME/.local/share/nostr-agent-bridge/.venv/bin/python"
CONFIG="$HOME/.local/share/nostr-agent-bridge/configure_bridge.py"

"$PY" "$CONFIG" users list
"$PY" "$CONFIG" --yes users add USER_NPUB chat
"$PY" "$CONFIG" --yes users role USER_NPUB operator
"$PY" "$CONFIG" --yes users remove USER_NPUB
```

Replace `USER_NPUB`; `--yes` explicitly authorizes a local mutation. These
operations are local user administration, not remote TOTP approvals. The private
registry is `~/.config/nostr-agent-bridge/users.json` (`0600`), overridable by an
absolute `NOSTR_USERS_FILE` in `env`. Keep it out of version control and shared
logs. Concurrent local and bot changes are serialized with a file lock and
atomic replacement, including TOTP consumption.

## Each action user needs their own authenticator

Adding an action role creates a dedicated random TOTP secret, but does **not**
activate action access yet. Owner TOTP is never reused for members.

1. Locally choose **Enroll user's TOTP**, or run:

   ```sh
   "$PY" "$CONFIG" users enroll USER_NPUB
   ```

2. The helper explicitly displays that user's Base32 secret and `otpauth://`
   URI, using SHA-1, six digits and the displayed period (30 seconds by default).
   Transfer the enrollment data through a trusted channel. Do not post it in the
   bot chat, logs, screenshots or an AI conversation.
3. The user imports it and sends **in their own private bot conversation**:

   ```text
   enroll 123456
   ```

   Replace the example digits with their current code. Alternatively enter a
   current code into the local helper's hidden prompt.
4. Enrollment consumes that code. Wait for the next time step before approving
   an action. Every action requires a fresh code from **that user's** authenticator.

Replay cursors and lockouts are persistent and independent per member, shared
across enrollment, backend tasks and plugin actions. One user cannot lock out
another by submitting bad codes. Five invalid attempts within ten minutes lock
that user for five minutes.

Role changes invalidate pending approvals and require enrollment confirmation
again, while keeping that user's existing secret/replay state. A deliberate
`reset-totp` generates a new user secret; provision it again through the local
helper. Bot identity and owner TOTP remain unchanged.

## Owner management through Nostr

The owner may send:

```text
users list
users add USER_NPUB chat
users add USER_NPUB operator
users role USER_NPUB general
users remove USER_NPUB
users reset-totp USER_NPUB
```

Each mutation is previewed and requires a **separate owner TOTP code**. Review
the exact key, operation and role, especially `general`. Use `cancel` to abort.
The owner must already have `NOSTR_ADMIN_TOTP_SECRET` configured and enrolled.
List/status output contains no secrets.

Enrollment material is **never sent through these chat commands**. After remotely
adding/promoting a user, complete their authenticator provisioning locally.
Users cannot change the owner, add other users, enable/disable plugins, or grant
themselves a role, even if they have an action role.

For Keychat or a client requiring bot-initiated contact, an owner/operator must
arrange an initial regular NIP-17 contact to the new member using a compatible
client/deployment integration. The existing automatic `hello` remains
owner-targeted; adding a user does not automatically send an unsolicited DM.

## Operator backend when the owner uses level 3

There is deliberately **no operator-to-general fallback**. If the deployment
uses level 2, operator tasks use its configured scoped admin backend. If it uses
level 3, operators can still use enabled plugins, but backend tasks require a
separate, explicitly configured scoped slot:

```text
AGENT_SCOPED_COMMAND=/home/YOUR_USER/.local/share/nostr-agent-bridge/examples/agy_actions_backend.py --agy-bin /absolute/path/to/agy --allow-dir /home/YOUR_USER/nostr-operator --protect-dir /home/YOUR_USER/.config/nostr-agent-bridge --protect-dir /home/YOUR_USER/.local/state/nostr-agent-bridge --protect-dir /home/YOUR_USER/.local/share/nostr-agent-bridge
AGENT_SCOPED_WORKDIR=/home/YOUR_USER/nostr-operator
```

Replace paths and use an existing dedicated workspace. Choose the corresponding
`claude_actions_backend.py --claude-bin ...` or `codex_actions_backend.py
--codex-bin ...` for other CLIs. Use `--allow-service EXACT.service` only for
reviewed user services you wish to permit. Validate the selected wrapper with
its `--check` option before restarting the bridge. An optional
`AGENT_SCOPED_CONTEXT_FILE` can describe this scope, but the wrapper's configured
workspace and allowlist must enforce it.

This advanced profile is configured locally in `env`, not by untrusted members.
Use bundled deterministic actions wrappers, **not** a shell runner, general
wrapper or unreviewed custom executable. The scoped slot receives no general
opt-in flag and never falls back to the general slot.

## Approval, revocation and retention

Member requests use an explicit pending task, then a standalone code. Numeric
task arguments are preserved; inline TOTP approvals are not supported. The
bridge rechecks membership, role, enrollment, policy and permission revision
before execution, including after waiting for the agent lock.

Member/plugin/user-management pending requests are cancelled by a restart;
request them again. Successful TOTP consumption survives restarts and is not
rolled back when an operation fails. No automatic action retry occurs.

Removal or demotion blocks subsequent commands/approvals. It does **not** undo
already completed work, stop an already running approved task, remove services
or timers, or delete stored conversation history/plugin data. Those require
separate, reviewed cleanup. Malformed or insecurely permissioned registry files
deny member access instead of silently resetting authentication state. The owner
can repair them locally.
