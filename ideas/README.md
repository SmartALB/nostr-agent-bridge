# Ideas

This directory contains non-core reference implementations extracted from an
earlier deployment.

They are deliberately **not** installed, imported, enabled, or covered by the
core compatibility promise. They are starting points for custom backend
wrappers, not a plugin API.

Before adapting an idea:

- define an explicit owner/admin policy;
- validate all arguments before invoking a helper;
- avoid shell execution;
- propagate the bridge `request_id` to side-effecting code;
- make retries safe or disable them when the outcome is uncertain;
- replace every example device, address, fingerprint, and service name.
