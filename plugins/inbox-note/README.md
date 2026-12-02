# inbox-note plugin

Appends timestamped notes from Nostr DMs to a local Markdown file (for example
an Obsidian inbox) with built-in `request_id` deduplication.

## Commands

- `note <text>` — append one note (duplicate relay deliveries are ignored)
- `note list` — show the last 5 notes
- `note help` — show usage

## Example `plugins.json` entry

```json
{
  "name": "inbox-note",
  "triggers": ["note", "/note"],
  "command": [
    "/home/YOUR_USER/.local/share/nostr-agent-bridge/plugins/inbox-note/inbox_note.py",
    "--file",
    "/home/YOUR_USER/Documents/inbox.md"
  ],
  "requires_totp": false,
  "timeout_seconds": 10
}
```
