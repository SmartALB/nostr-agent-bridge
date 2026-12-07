#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: ./install.sh [--enable-now]

Installs nostr-agent-bridge for the current user. It never overwrites an
existing environment file and does not enable optional integrations.
EOF
}

enable_now=0
case "${1:-}" in
  "") ;;
  --enable-now) enable_now=1 ;;
  -h|--help) usage; exit 0 ;;
  *) usage >&2; exit 2 ;;
esac

command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }
if [[ "${NAB_SKIP_SYSTEMD:-0}" != 1 ]]; then
  command -v systemctl >/dev/null || { echo "systemctl is required" >&2; exit 1; }
fi

src="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
config_home="${XDG_CONFIG_HOME:-$HOME/.config}"
state_home="${XDG_STATE_HOME:-$HOME/.local/state}"
install_dir="$data_home/nostr-agent-bridge"
config_dir="$config_home/nostr-agent-bridge"
state_dir="$state_home/nostr-agent-bridge"
unit_dir="$config_home/systemd/user"

install -d -m 0755 "$install_dir" "$install_dir/examples" "$install_dir/i18n" "$install_dir/plugins" "$unit_dir"
install -d -m 0700 "$config_dir" "$config_dir/plugins" "$state_dir"

for file in nostr_bot.py i18n_util.py plugin_runner.py totp_util.py user_store.py member_access.py configure_extensions.py service_config.py model_routing.json requirements.txt LICENSE; do
  install -m 0644 "$src/$file" "$install_dir/$file"
done
for file in "$src"/i18n/*.json; do
  [[ -f "$file" ]] || continue
  install -m 0644 "$file" "$install_dir/i18n/$(basename -- "$file")"
done
install -m 0755 "$src/init_bridge.py" "$install_dir/init_bridge.py"
install -m 0755 "$src/configure_bridge.py" "$install_dir/configure_bridge.py"
for file in "$src"/examples/*.py; do
  install -m 0755 "$file" "$install_dir/examples/$(basename -- "$file")"
done
for plugin_dir in "$src"/plugins/*/; do
  [[ -d "$plugin_dir" ]] || continue
  plugin_name="$(basename -- "$plugin_dir")"
  install -d -m 0755 "$install_dir/plugins/$plugin_name"
  if [[ -f "$plugin_dir/plugin.json" ]]; then
    install -m 0644 "$plugin_dir/plugin.json" "$install_dir/plugins/$plugin_name/plugin.json"
  fi
  for file in "$plugin_dir"*.py; do
    [[ -f "$file" ]] || continue
    install -m 0755 "$file" "$install_dir/plugins/$plugin_name/$(basename -- "$file")"
  done
done

if [[ "${NAB_SKIP_VENV:-0}" != 1 ]]; then
  python3 -m venv "$install_dir/.venv"
  "$install_dir/.venv/bin/python" -m pip install --disable-pip-version-check \
    -r "$install_dir/requirements.txt"
fi

if [[ ! -e "$config_dir/env" ]]; then
  install -m 0600 "$src/nostr_bot.env.example" "$config_dir/env"
  echo "Created $config_dir/env — configure it before starting the service."
else
  echo "Kept existing $config_dir/env."
fi
if [[ ! -e "$config_dir/model-routing.json" ]]; then
  install -m 0600 "$src/model_routing.json" "$config_dir/model-routing.json"
fi

unit_path="$unit_dir/nostr-agent-bridge.service"
install -m 0644 "$src/systemd/nostr-agent-bridge.service" "$unit_path"
INSTALL_DIR="$install_dir" CONFIG_DIR="$config_dir" STATE_HOME="$state_home" \
  UNIT_PATH="$unit_path" python3 <<'PY'
import json
import os
from pathlib import Path

install_dir = Path(os.environ["INSTALL_DIR"])
config_dir = Path(os.environ["CONFIG_DIR"])
state_home = Path(os.environ["STATE_HOME"])
unit_path = Path(os.environ["UNIT_PATH"])

def quote_command(value: Path) -> str:
    # A literal percent must be doubled before systemd specifier expansion.
    return json.dumps(str(value).replace("%", "%%"))

def quote_path(value: Path) -> str:
    escaped = str(value).replace("%", "%%")
    return "".join(
        f"\\x{ord(char):02x}" if char in " \t\n\r\\\"'" else char
        for char in escaped
    )

text = unit_path.read_text(encoding="utf-8")
text = text.replace(
    "WorkingDirectory=%h/.local/share/nostr-agent-bridge",
    f"WorkingDirectory={quote_path(install_dir)}",
)
text = text.replace(
    "EnvironmentFile=%h/.config/nostr-agent-bridge/env",
    f"EnvironmentFile={quote_path(config_dir / 'env')}",
)
for name, default, value in (
    ("XDG_DATA_HOME", "%h/.local/share", install_dir.parent),
    ("XDG_CONFIG_HOME", "%h/.config", config_dir.parent),
    ("XDG_STATE_HOME", "%h/.local/state", state_home),
):
    text = text.replace(
        f"Environment={name}={default}",
        "Environment=" + json.dumps(f"{name}={str(value).replace('%', '%%')}"),
    )
text = text.replace(
    "ExecStart=%h/.local/share/nostr-agent-bridge/.venv/bin/python "
    "%h/.local/share/nostr-agent-bridge/nostr_bot.py",
    f"ExecStart={quote_command(install_dir / '.venv/bin/python')} "
    f"{quote_command(install_dir / 'nostr_bot.py')}",
)
unit_path.write_text(text, encoding="utf-8")
PY
if [[ "${NAB_SKIP_SYSTEMD:-0}" != 1 ]]; then
  systemctl --user daemon-reload
fi

if (( enable_now )); then
  [[ "${NAB_SKIP_SYSTEMD:-0}" != 1 ]] || {
    echo "--enable-now cannot be combined with NAB_SKIP_SYSTEMD=1" >&2
    exit 2
  }
  systemctl --user enable --now nostr-agent-bridge.service
else
  echo "Installed. Next, run the interactive setup helper (or edit $config_dir/env manually):"
  echo "  $install_dir/.venv/bin/python $install_dir/init_bridge.py"
  echo "  systemctl --user enable --now nostr-agent-bridge.service"
  echo "  journalctl --user -u nostr-agent-bridge.service -f"
fi
