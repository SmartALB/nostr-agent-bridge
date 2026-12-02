# bitaxe plugin

Queries a local Bitaxe miner via the standard AxeOS REST API
(`GET /api/system/info`) and optionally triggers a restart
(`POST /api/system/restart`) when TOTP approval is enabled.

Only private LAN IPv4 addresses are accepted for `--host` (loopback, link-local,
and public addresses are rejected).

## Commands

- `bitaxe` / `bitaxe status` — live hashrate, power, efficiency, temps, shares, uptime
- `bitaxe restart` — restart the miner (requires `"requires_totp": true` in `plugins.json`)
- `bitaxe help` — show usage

## Enable via chat (with TOTP)

```text
plugins enable bitaxe 192.168.1.50
```

## Example `plugins.json` entry

```json
{
  "name": "bitaxe",
  "triggers": ["bitaxe", "/bitaxe"],
  "command": [
    "/home/YOUR_USER/.local/share/nostr-agent-bridge/plugins/bitaxe/bitaxe_plugin.py",
    "--host",
    "192.168.1.50"
  ],
  "requires_totp": false,
  "timeout_seconds": 15
}
```

Set `"requires_totp": true` if you want to allow `bitaxe restart`.
