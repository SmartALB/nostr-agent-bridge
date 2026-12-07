# Configure plugins and create user services

The local reconfiguration wizard now includes **Plugins** and **User services**:

```sh
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/configure_bridge.py
```

Choose **8 — Plugins** or **9 — User services**, or open the respective menu
directly:

```sh
~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/configure_bridge.py plugins

~/.local/share/nostr-agent-bridge/.venv/bin/python \
  ~/.local/share/nostr-agent-bridge/configure_bridge.py services
```

These are trusted **local user administration** operations. They require a
terminal and confirmation, not the owner's remote TOTP. Bot identity, owner
TOTP, member credentials and model routing remain unchanged. No sudo is used.

## Installed plugins

The plugin menu lists the installed catalog and whether each catalog plugin is
enabled. It never downloads plugins or executes them merely to configure them.
User-installed catalog plugins take precedence over bundled plugins of the same
name, so review their code and origin before enabling them.

Choose a name to enable/configure it:

- **inbox-note:** choose an absolute `.md` destination in an existing directory;
  notes will be appended, not overwrite the file. The menu rejects symlink
  targets and bridge config/code destinations. It does not create notes yet.
- **bitaxe:** enter/change the required LAN IP argument.
- **service-toggle:** opens the exact-unit allowlist flow described below.
- Other installed plugins use their manifest's required arguments. Unsupported
  custom argument layouts require manual configuration instead of guessed edits.

The wizard asks whether the owner should need TOTP for every invocation.
Manifest-gated mutating subcommands remain protected. Operator/general members
always need their own TOTP for every plugin invocation, and share the enabled
plugins/data; chat members cannot invoke plugins.

Existing command settings, triggers, unrelated plugins and unknown metadata
are preserved during targeted edits. The complete proposed plugin entry is
shown before confirmation. If someone changes that entry after the preview,
the wizard refuses to overwrite the newer configuration.

**Local plugin changes are loaded on the next received bot command.** Pending
owner plugin approvals are cancelled on reload; request them again. A disabled
or changed plugin cannot be run using an old member approval.

## Grant or revoke existing services

Under **User services**:

1. List existing systemd user services/timers.
2. Show the bot's `service-toggle` allowlist.
3. Add existing unit(s), using exact names such as `nostr-ping-pi.service`.
4. Remove selected names while keeping the remaining allowlist.

Adding requires a canonical, loaded, non-transient `.service` or `.timer`;
aliases, masked/missing units and the bridge itself are refused. The wizard
shows the unit's source path for review. It does not start the unit.

Removing the last grant disables `service-toggle` but **does not stop, disable
or delete a service**. Other plugin entries remain unchanged.

This is the plugin's allowlist, **not the scoped AI backend's allowlist**. An
operator cannot obtain general shell rights by enabling this plugin. To change
the scoped backend, review its separate `--allow-service` / workspace settings;
see [operator configuration](reconfigure-and-users.md#operator-backend-when-the-owner-uses-level-3).

**Granting a service name does not sandbox its executable or dependencies.**
Any action-capable member can use enabled plugins after their own TOTP. Review
which OS-user files, network resources and credentials a real service can access.

## Create a new service or timer

Choose **5 — Create new service / periodic timer** in the service menu.

You enter:

1. A unique name in the `nostr-NAME.service` namespace.
2. A description.
3. An **absolute executable path and arguments**.
4. An existing absolute working directory.
5. One of three modes:
   - **Run once:** `Type=oneshot`, invoked when explicitly started.
   - **Long-running:** `Type=simple`, restarted on failure.
   - **Periodic:** a oneshot service plus a matching `.timer`, with an interval
     of 1–10080 minutes.

No shell is added automatically: pipes, `&&` and redirections are not shell
operators unless you explicitly choose a shell as the executable. Do not put
passwords or tokens in arguments. The wizard rejects direct
sudo/su/pkexec/doas executables and adds `NoNewPrivileges=yes`, but this is
**not a sandbox or proof that existing escalation paths are inaccessible**.
An interpreter/script or an accessible privileged service can still have broad
effects. Review the program, not just its name.

Before any files are written, the wizard shows the complete service/timer text.
After confirmation it checks the running user manager's unit search paths,
refuses any existing unit/drop-in of the same name, and validates the files with
`systemd-analyze --user verify`. Files are created exclusively, never replaced,
then the user manager is reloaded.

Only after creation are you separately asked:

- Should the bot control this unit through `service-toggle`?
- Should it be enabled at user-manager startup?
- Should it start **now**?

All three default to **No**. For a periodic job, the timer is the unit to enable
and start; both timer and service can optionally be allowlisted. The first
scheduled run is about one minute after timer activation, followed by the
chosen interval after the job finishes. There is no missed-run catch-up while
the machine is off; user logout/suspend also affects availability.

A one-shot service is normally inactive again after successful execution.
Use its journal, not just `is-active`, to check the result. Long-running programs
must remain in the foreground rather than daemonizing themselves.

If creation/reload/activation fails, partial unit files or earlier enable/start
operations may already exist. Inspect the paths shown in the preview; the
wizard does not silently delete files or retry side effects.

## Example: ping a Raspberry Pi every ten minutes

First determine the Pi's actual address and verify the ping executable location:

```sh
command -v ping
```

In the new-service form, for example:

```text
Service name:       nostr-ping-pi.service
Description:        Check Raspberry Pi reachability
Command:            /usr/bin/ping -n -c 1 -W 3 192.168.1.50
Working directory:  /home/YOUR_USER/nostr-test
Mode:               3 (periodic)
Interval:           10
```

Replace the executable path if different, `192.168.1.50` with the actual Pi
address, and the directory with an existing local directory. Ping must already
work as your user; do not grant root permissions just to fix a failed probe.

Review the two generated units, create them, optionally grant control, and
explicitly enable/start the timer if desired. This example logs reachability
checks; it **does not send Nostr failure notifications** or implement state-change
deduplication. Those require a suitable monitoring program/integration.

Inspect the job:

```sh
systemctl --user status nostr-ping-pi.timer --no-pager
journalctl --user -u nostr-ping-pi.service -n 20 --no-pager
```

If allowlisted, the owner can use:

```text
svc status nostr-ping-pi.timer
svc stop nostr-ping-pi.timer
svc start nostr-ping-pi.timer
```

Stopping/starting requires TOTP. Additional action members need their own TOTP
even for plugin status requests. Stopping a timer prevents future activations;
it does not terminate a job that is already running.

## Cleanup and persistence

Created services/timers are independent of the bridge and can outlive a bot
task or uninstall. To retire an example:

1. Remove its names from the plugin allowlist in the wizard.
2. Stop/disable the timer, and stop an active service separately.
3. Inspect and remove only the unit files you created, then reload the user manager.

For the names above:

```sh
systemctl --user disable --now nostr-ping-pi.timer
systemctl --user stop nostr-ping-pi.service
# After reviewing these exact files:
rm -- ~/.config/systemd/user/nostr-ping-pi.timer \
      ~/.config/systemd/user/nostr-ping-pi.service
systemctl --user daemon-reload
```

Use the actual paths shown by the wizard if XDG paths differ. Never delete the
whole systemd directory or all plugin configuration to remove one example.

If unfamiliar with systemd or plugin permissions, ask an AI assistant to
review the documented steps with you, but never share `env`, private keys,
TOTP secrets or tokens. See [the safe-assistance example](plugins-and-services.md#get-help-safely).
