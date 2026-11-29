#!/bin/bash
# Wait for the qualification service and its own exit receipt, not the journal.
set -euo pipefail
e="$(realpath -e "$(dirname "$0")")"; r="$1"; w="$2"; unit="$3"
[[ "$unit" =~ ^cpi-f5c-r9e-qualify(-[a-z0-9-]+)?\.service$ ]]

held() {
  printf 'F5 R9E DELIVERY HELD (%s)\nF5 R9E DELIVERY EXIT=1\n' "$1"
  exit 1
}

deadline=$((SECONDS + 36000))
while ((SECONDS < deadline)); do
  if [[ -e "$r/qualify.exit" ]]; then
    [[ -f "$r/qualify.exit" && ! -L "$r/qualify.exit" ]] ||
      held "invalid qualification receipt"
    status="$(<"$r/qualify.exit")"
    if [[ -n "$status" && "$status" != 0 ]]; then
      held "qualification not green"
    fi
  fi
  state="$(timeout 5s systemctl --user show --property=ActiveState --value "$unit")" ||
    held "qualification unit state unavailable"
  case "$state" in
    failed) held "qualification unit failed" ;;
    inactive)
      [[ -f "$r/qualify.exit" && ! -L "$r/qualify.exit" &&
         "$(<"$r/qualify.exit")" == 0 ]] || held "qualification not green"
      exec /bin/bash "$e/deliver.sh" "$r" "$w"
      ;;
    activating|active|reloading|deactivating) sleep 1 ;;
    *) held "unexpected qualification unit state" ;;
  esac
done
held "qualification wait expired"
