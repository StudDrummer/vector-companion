#!/bin/bash
# Copy this Mac's keeper.py to the home keeper computer and restart it there.
#
#   ./update_keeper.sh user@host        (for example: ./update_keeper.sh rushil-mohan@100.107.17.113)
#
# Asks for that computer's password once (SSH) and once for sudo (restarting the service).
set -euo pipefail
HOST="${1:-}"
[ -n "$HOST" ] || { echo "Usage: ./update_keeper.sh user@host"; exit 1; }
cd "$(dirname "$0")"
CTL="$(mktemp -u /tmp/vk-ssh-XXXX)"
SSHO=(-o ControlMaster=auto -o ControlPath="$CTL" -o ControlPersist=120)
trap 'ssh -o ControlPath="$CTL" -O exit "$HOST" 2>/dev/null || true' EXIT

python3 -m py_compile vector_companion/keeper.py
ssh "${SSHO[@]}" -fN "$HOST"   # open the shared connection first, so the password is asked only once
scp "${SSHO[@]}" -q vector_companion/keeper.py "$HOST:~/vector-keeper/keeper.py"
ssh "${SSHO[@]}" -t "$HOST" "sudo systemctl restart vector-keeper && sleep 4 && systemctl --no-pager --lines=3 status vector-keeper | head -8"
HOSTNAME_ONLY="${HOST#*@}"
curl -s --max-time 5 "http://$HOSTNAME_ONLY:47811/health" && echo
echo "Keeper updated."
