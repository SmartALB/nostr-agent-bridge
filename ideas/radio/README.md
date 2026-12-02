# Bluetooth radio idea

Historical Linux/BlueZ/PipeWire radio controller. It expects an external
user-level streaming service and a private station list.

It is not installed or invoked by the bridge. Start from
`radio-stations.example.json`, replace every placeholder, and keep the resulting
configuration outside the repository.

Run its isolated tests from this directory:

```bash
python -m unittest -v test_radio_control.py
```
