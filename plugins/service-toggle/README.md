# service-toggle plugin

TOTP-gated, allowlisted `systemctl --user` controller (for example to toggle a
Snowflake proxy, local radio stream, or custom user service).

## Commands

- `svc list` — list allowlisted services
- `svc status <service>` — show active state
- `svc start <service>` — start service (requires `requires_totp: true`)
- `svc stop <service>` — stop service (requires `requires_totp: true`)
- `svc restart <service>` — restart service (requires `requires_totp: true`)

## Example `plugins.json` entry

```json
{
  "name": "service-toggle",
  "triggers": ["svc", "/svc"],
  "command": [
    "/home/YOUR_USER/.local/share/nostr-agent-bridge/plugins/service-toggle/service_toggle.py",
    "--allow-service",
    "snowflake-proxy.service"
  ],
  "requires_totp": true,
  "timeout_seconds": 15
}
```
