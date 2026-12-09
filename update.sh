#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: ./update.sh [--no-restart] [--skip-venv | --refresh-venv]

Updates a clean git checkout of nostr-agent-bridge via fast-forward pull,
re-runs ./install.sh (skipping pip install unless requirements.txt changed),
and restarts nostr-agent-bridge.service if it is running.

Custom plugins belong in ~/.config/nostr-agent-bridge/plugins/ so the git
repository stays clean across updates.
EOF
}

no_restart=0
venv_mode="auto"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-restart) no_restart=1 ;;
    --skip-venv) venv_mode="skip" ;;
    --refresh-venv) venv_mode="refresh" ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done

src="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
install_dir="$data_home/nostr-agent-bridge"

command -v git >/dev/null || { echo "git is required" >&2; exit 1; }

if [[ -n "$(git -C "$src" status --porcelain --untracked-files=no)" ]]; then
  echo "Refusing to update: tracked files have local modifications in $src." >&2
  echo "Keep custom plugins in ~/.config/nostr-agent-bridge/plugins/ so the repo stays clean." >&2
  git -C "$src" status --short >&2
  exit 1
fi

before_rev="$(git -C "$src" rev-parse HEAD)"
git -C "$src" pull --ff-only
after_rev="$(git -C "$src" rev-parse HEAD)"

skip_venv=0
case "$venv_mode" in
  skip)
    skip_venv=1
    ;;
  refresh)
    skip_venv=0
    ;;
  auto)
    if [[ -x "$install_dir/.venv/bin/python" ]]; then
      if [[ "$before_rev" == "$after_rev" ]] || git -C "$src" diff --quiet "$before_rev" "$after_rev" -- requirements.txt; then
        skip_venv=1
      fi
    fi
    ;;
esac

if (( skip_venv )); then
  NAB_SKIP_VENV=1 "$src/install.sh"
else
  "$src/install.sh"
fi

if (( ! no_restart )) && [[ "${NAB_SKIP_SYSTEMD:-0}" != 1 ]]; then
  if systemctl --user is-active --quiet nostr-agent-bridge.service; then
    systemctl --user restart nostr-agent-bridge.service
    echo "Restarted nostr-agent-bridge.service ($(systemctl --user is-active nostr-agent-bridge.service))."
  else
    echo "nostr-agent-bridge.service is not active; skipped restart."
  fi
fi
