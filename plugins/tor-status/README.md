# tor-status plugin

Read-only local Tor daemon inspection plugin for `nostr-agent-bridge`.
Uses only the Python standard library — no `stem` or third-party dependencies
are required.

## Commands

| Command | Description |
| --- | --- |
| `tor` / `tor status` | Tor version, bootstrap progress, uptime, traffic, and connection counts |
| `tor circuits` | Active built circuits with purpose and hop names |
| `tor streams` | Currently open streams (`.onion` hostnames are redacted to `xxxxxxxx….onion`) |
| `tor peers` | Connected Tor relay/guard peers (`orconn-status`) |
| `tor help` | Show command summary |

## Security model

- **Strictly read-only:** only `PROTOCOLINFO`, `AUTHCHALLENGE`/`AUTHENTICATE`
  (`SAFECOOKIE`, `COOKIE`, or `NULL`), `GETINFO`, and `QUIT` are ever sent.
- **Loopback-only:** `--host` rejects non-loopback IP addresses.
- **Privacy-by-default:** `.onion` addresses in stream listings are truncated,
  and authentication cookie bytes are never logged or echoed.

## Tor configuration & permissions

Ensure your local `torrc` exposes a local control interface with cookie
authentication:

```ini
ControlPort 9051
CookieAuthentication 1
CookieAuthFileGroupReadable 1
```

Make sure the user running `nostr-agent-bridge` is in the Tor group (on Debian
/ Raspberry Pi OS usually `debian-tor`) so it can read
`/run/tor/control.authcookie`, or pass `--cookie /path/to/control.authcookie`.

## Enable in `nostr-agent-bridge`

Via chat (Owner, 2FA):

```text
plugins enable tor-status
```

Or manually in `~/.config/nostr-agent-bridge/plugins.json`:

```json
{
  "name": "tor-status",
  "triggers": ["tor", "/tor"],
  "command": [
    "/home/YOUR_USER/.local/share/nostr-agent-bridge/.venv/bin/python",
    "/home/YOUR_USER/.local/share/nostr-agent-bridge/plugins/tor-status/tor_status.py"
  ],
  "requires_totp": false,
  "timeout_seconds": 10
}
```
