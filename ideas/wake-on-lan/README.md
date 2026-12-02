# Wake-on-LAN idea

Historical reference code for sending Wake-on-LAN packets, checking host
availability, and maintaining a wake schedule.

This code is not connected to `nostr-agent-bridge` and is not installed by
`install.sh`. A custom agent backend may call a hardened wrapper around these
tools after applying its own authorization policy.

Files:

- `wake_desktop.py`: command-line entry point;
- `wol_core.py`: packet sending and host discovery;
- `wake_schedule.py`: standalone schedule storage and CLI.

Review all network assumptions and environment variables before use. Scheduling
has its own state semantics and does not automatically inherit bridge
idempotency.
