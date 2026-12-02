# LocalSend and media ideas

Historical reference helpers for fingerprint-pinned LocalSend transfer and
sanitized Wikimedia image/PDF retrieval.

They are not installed or invoked by the bridge. A custom backend wrapper must
provide authorization, constrained arguments, required sandbox tools, and the
bridge `request_id` for side-effect idempotency.

Start from `localsend-devices.example.json`; never reuse its placeholder
fingerprints or addresses.

Run isolated tests from this directory:

```bash
python -m unittest -v test_localsend_control.py test_media_control.py
```
