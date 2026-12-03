# Antigravity: detected, execution gated

## Status

Antigravity (`agy`) is included in interactive backend discovery. The new
`--preset agy` is a **reserved, fail-closed preset, not an operational AI
backend**. It refuses to generate keys or write configuration until a reviewed
execution profile exists. It never silently falls back to another provider or
the legacy `AGENT_BACKEND=agy` transport.

The CLI inspected locally was **1.5.22**. Its help supports version reporting,
settings overrides, sandboxing and structured stdin. These flags alone do not
prove authentication, customization isolation or effective sandbox enforcement.
There is deliberately no “accept risk” switch that marks the new preset ready.

## What was verified

- `agy --version` and `agy --help` are usable for model-free discovery.
- Structured stdin is documented: `--input-format stream-json` with
  `--output-format stream-json`, using a `user` event containing `message.content`.
  The new adapter never places DM text in process arguments.
- The published CLI command list and local help provide no dedicated verified
  authentication-status contract. Authentication is reported as **unverified**;
  cached token files are not inspected, and model requests are not used as probes.
- `--settings` is a session override, not documented proof that inherited hooks,
  plugins, MCP servers, workspace selection and project customizations are absent.
- The official reference explicitly says that in 1.4.4+ `--sandbox` may have no
  effect if sandboxing is unavailable. Flag presence is not an enforcement check.
- Headless requests may default to `auto`; `accept-edits` and generic sandboxing
  must not be presented as tool-free or read-only chat.

## Adapter and diagnostics

The installer already installs every `examples/*.py` wrapper. From the source
checkout, inspect capabilities without a model request:

```sh
python examples/agy_backend.py --diagnose
python examples/agy_backend.py --check
```

Both currently exit with status **2**. `--diagnose` prints a sanitized JSON report
with version, installed path, stdin capabilities and the blocking reason.
`--check` prints the reason to stderr. Only help/version commands are executed,
with bounded timeouts, stdin closed, no shell and only `PATH`, `HOME`, `LANG` and
`LC_ALL` inherited. CLI output and account details are not echoed.

Normal adapter invocation returns a JSON error **without reading or forwarding
the message and without starting the CLI**. There is intentionally no dormant
model-execution path justified only by a matching version or help flag.

## Access selection

The UI uses the same labels as Claude/Codex:

1. **Without admin capabilities** — currently unavailable because the normal
   execution profile is not verified.
2. **With TOTP-approved additional permissions** — currently unavailable because
   no restricted admin profile is verified.

Neither selection grants permissions or writes configuration.

## Existing deployments

The old `AGENT_BACKEND=agy` implementation and existing settings/state are
unchanged. It remains a legacy compatibility option; it is **not hardened by
the new gated adapter**. In particular, its existing environment inheritance
and argv-based prompt handling remain legacy limitations.

No automatic migration, login, package update, service restart or live model
test is performed.

## Requirements before enabling execution

A future implementation needs a verified authentication probe and a reviewed
normal-access boundary that accounts for inherited settings, hooks, MCP,
plugins, workspace/project selection and sandbox failure. Once those controls
are verified, Antigravity can plug directly into the same shared deterministic
plan-then-execute contract (`examples/action_executor.py`) already used by
Claude (`safe+actions`) and Codex (`readonly+actions`) via `agy`'s
`--input-format stream-json`, `--output-format stream-json`, and
`--json-schema` flags, retaining per-task TOTP approval. If the installed CLI
cannot provide these controls, a separately designed OS/container isolation
boundary is needed.

## References

- [Official CLI reference](https://antigravity.google/docs/cli/reference/)
- [Official headless mode and stdin protocol](https://antigravity.google/docs/cli/headless/)
- [CLI permissions](https://antigravity.google/docs/cli/permissions/)
- [Settings](https://antigravity.google/docs/settings/)
