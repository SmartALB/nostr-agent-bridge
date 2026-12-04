# Codex CLI backend

`examples/codex_backend.py` invokes the installed **Codex CLI**, not a separate
API client, container, or fork. It uses the existing CLI login under the user's
HOME. Authenticate interactively with `codex login` first.

## Install and configure

```bash
./install.sh
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/init_bridge.py \
  --owner YOUR_NPUB --preset codex --mode readonly
```

Optional: `--codex-bin /absolute/path/to/codex`. Setup checks CLI options and
authentication, installs/binds the wrapper through the regular installer, and
writes backend-default (`null`) model IDs. It never silently selects Echo.
Existing configured files are not overwritten without `--force` (which also
regenerates bot keys). To switch an existing deployment, update `AGENT_COMMAND`
without rerunning key generation, and review its existing routing IDs.

Preflight without invoking a model:

```bash
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/examples/codex_backend.py --check
```

The wrapper was designed against CLI 0.173.0. Missing required CLI options or
failed authentication cause an error, not a permissions bypass.

## Permissions: read-only is NOT tool-free

The Codex preset requires **explicit `--mode readonly` or `readonly+actions`**.
`--mode safe` and omitting the mode non-interactively are rejected before
writes. Interactive setup asks you to choose the Codex mode. Chat-only
`readonly` does not enable an admin wrapper.

Each request starts a fresh `codex exec` with:

- read-only sandbox and `approval_policy="never"` (no approval escalation);
- user config and user/project execpolicy rules ignored;
- shell, hooks, apps/plugins, selected browser/computer/image capabilities,
  multi-agent and other optional capabilities disabled;
- web search disabled and ephemeral session files;
- prompt on stdin, argv execution without a shell;
- only PATH, HOME, LANG and LC_ALL passed to Codex, not bridge/TOTP secrets.

**These settings do not enforce a global empty tool allowlist.** Local file
reads may still be possible. System/managed configuration and project
instructions are not universally excluded. Ephemeral execution is not a
promise of zero filesystem activity. This is the ordinary installed CLI with
its read-only sandbox, not an isolation container.

Do not use this profile when strict tool-free access is required. The Claude
`safe` preset and Codex `readonly` preset are intentionally different security
profiles, even though both use their respective CLIs.

## Responses, models and conversations

The wrapper consumes the bridge's JSON-over-stdin request, validates model IDs,
rejects admin mode, parses Codex's JSONL events and returns completed agent
messages in order. Failed or incomplete turns return a backend error; stderr
is not forwarded to the remote chat.

Model IDs are passed to `--model`; `null` selects Codex's default without
loading the user's model configuration. No model ID is hardcoded.

The wrapper returns `conversation_id: null` and does not resume saved threads.
Any bridge-supplied context is included in the prompt; persistent Codex
conversation history is not available in this preset. When switching backends,
start a new bridge conversation rather than carrying over another backend's ID.
The bridge's configured timeout terminates the whole backend process group.

## Optional actions without chat commands

On a fresh installation, opt in explicitly:

```bash
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/init_bridge.py \
  --owner YOUR_NPUB --preset codex --mode readonly+actions \
  --admin-dir "$HOME/Projects/my-service" \
  --allow-service my-service.service
```

With an explicit `--admin-dir`, the workspace **must already exist**. Interactive
setup offers `$HOME/nostr-test` or a custom path and can create a missing workspace
after explicit confirmation. The workspace should be owned by the user and be a dedicated
directory below HOME. HOME itself, config/state/credential directories and
their ancestors are rejected. Setup also excludes its effective custom
install/config/state directories and passes those exclusions to the executor.
Repeat `--allow-service` for additional exact
names. Without it, only workspace file actions are allowed. Simple
`NAME.service` units are supported, not paths, wildcards or templates.

Setup installs/binds both CLI wrappers, checks authentication and action
prerequisites, writes a private safe-mode scope/context file and generates a
dedicated TOTP secret. Import the printed `otpauth://` URI into your
authenticator **privately**; do not paste it in chat or commit it. The default
period is 30 seconds; `--totp-period 60` is optional.

Then write normally, for example:

> Create a small Python worker in the approved workspace, install it as
> my-service.service and start it. Use /usr/bin/python to run the script.

The chat CLI explains the concrete task and emits an internal handoff marker.
The bridge removes that marker, displays the stored task and asks for a fresh
six-digit TOTP code. Reply with the code only, or `abbruch`/`cancel`. **You do not
need `!admin`.** Natural-language recognition is model-driven: missing details
can require clarification; it is not guaranteed keyword detection. A marker
alone never approves execution.

Approval authorizes **one stored task**, not a persistent admin session and not
an exact pre-reviewed JSON plan. The action CLI creates its structured plan
*after* approval, then a deterministic executor validates it before acting.
The structured result comes from Codex's final-message output file, not from
concatenating commentary with the plan.

### Supported operations and boundaries

- Write/replace UTF-8 files within the workspace; parent directories must
  already exist. Files are atomically replaced with mode `0600`; use an
  interpreter in `ExecStart`, not direct execution of these files.
- Install explicitly allowlisted units under `~/.config/systemd/user/`.
- Start, stop, restart, inspect, enable or disable those units. Existing units
  must be local regular files conforming to the same restricted profile.
- Generated units use a narrow directive allowlist. Aliases, `Also=`, arbitrary
  dependency declarations, alternative install targets, continuation lines
  and applicable drop-ins are rejected. The executor checks the running user
  manager's actual unit paths, including type-wide and dashed-prefix drop-ins
  in other search directories. Shadowed/duplicated unit names are rejected.
  `WantedBy=default.target` is the supported install target.
- Validate the entire plan and verify all proposed units with
  `systemd-analyze --user --generators=no verify` before action writes.
  Then execute operations in plan order (including stop/write/start), reloading
  units before the first service control and changed units before subsequent
  controls or at the end, rechecking applicable overrides after reload. No executor
  shell, sudo, system units or arbitrary command
  operation is provided.
- At most 24 operations, each file at most 128 KB. Relative paths only;
  symlink targets and symlink directory ancestors are rejected. File writes
  use pinned directory descriptors and atomic replacement.

**A user service runs real user code with that user's rights.** Neither a
workspace allowlist nor a unit-name allowlist confines the running service's
filesystem/network/process access. This feature deliberately authorizes
user-code execution after TOTP; it is not an OS isolation sandbox. Do not opt
in unless you accept that trust boundary. It does not grant root access.

Execution is not a transaction: runtime failures can leave completed writes or
service operations. There is no automatic rollback or action retry. The bridge
provides at-most-once task handling; inspect partial results before issuing a
new request. The executor does not claim independent durable deduplication.

The wrapper reconstructs the local user's systemd bus environment only after
checking runtime-directory/socket ownership. Codex itself still receives only
the minimal backend environment, never the TOTP/Nostr secrets.
Service actions require `systemctl`, `systemd-analyze` and `busctl`; preflight
queries the effective user manager rather than assuming compiled-in unit paths.

Existing deployments are **not upgraded to action rights automatically**.
`./install.sh` preserves their env, keys and routing. Do not use `--force` just
to switch modes: it regenerates the bot identity. Review/configure the action
scope and TOTP explicitly, or use the opt-in setup for a fresh deployment.

## Official references

- [CLI options](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/exec/src/cli.rs)
- [JSONL events](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/exec/src/exec_events.rs)
- [Configuration](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/core/config.schema.json)
