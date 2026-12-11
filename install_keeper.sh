#!/bin/bash
# Set up the home keeper on a computer that stays home and on (Jetson, Raspberry Pi, any Linux box).
#
#   ./install_keeper.sh user@jetson.local
#
# It copies keeper.py and this Mac's Vector SDK config (~/.anki_vector) to that computer, installs the
# Vector SDK there in its own virtual environment, starts the keeper as a system service (it asks for the
# password there once, for sudo), then tells this Mac's companion where the keeper is.
set -euo pipefail

HOST="${1:-}"
if [ -z "$HOST" ]; then
  echo "Usage: ./install_keeper.sh user@host   (for example: ./install_keeper.sh rushil@jetson.local)"
  exit 1
fi
cd "$(dirname "$0")"
REPO="$(pwd)"
PY="$REPO/.venv/bin/python"
[ -x "$PY" ] || { echo "Run this from the vector-companion folder after setup (no .venv found)."; exit 1; }
[ -f "$HOME/.anki_vector/sdk_config.ini" ] || { echo "No ~/.anki_vector/sdk_config.ini on this Mac: connect Vector here first."; exit 1; }

TOKEN="$($PY -c 'import secrets; print(secrets.token_urlsafe(18))')"
HOSTNAME_ONLY="${HOST#*@}"
VECTOR_IP="$(sed -n 's/^ip *= *//p' "$HOME/.anki_vector/sdk_config.ini" | head -1)"

# one SSH connection for every step, so the password is asked once (not six times)
CTL="$(mktemp -u /tmp/vk-ssh-XXXX)"
SSHO=(-o ControlMaster=auto -o ControlPath="$CTL" -o ControlPersist=300)
ssh() { command ssh "${SSHO[@]}" "$@"; }
scp() { command scp "${SSHO[@]}" "$@"; }
trap 'command ssh -o ControlPath="$CTL" -O exit "$HOST" 2>/dev/null || true' EXIT

echo "0/4  Checking $HOST ..."
ssh -fN "$HOST"   # open the shared connection first, so the password is asked only once
REMOTE_HOME="$(ssh "$HOST" 'echo $HOME')"
# Python 3.8+ is needed (JetPack 4 ships 3.6; it has python3.8 as an extra package)
PYR="$(ssh "$HOST" 'for p in python3.12 python3.11 python3.10 python3.9 python3.8 python3; do
  command -v $p >/dev/null && $p -c "import sys; sys.exit(0 if sys.version_info >= (3,8) else 1)" && { echo $p; break; }; done')"
if [ -z "$PYR" ]; then
  echo "   That computer only has Python older than 3.8. On a Jetson with JetPack 4, run there:"
  echo "     sudo apt-get install -y python3.8 python3.8-venv"
  echo "   then run this script again."
  exit 1
fi
echo "     Python there: $PYR"
# the keeper must be on the same home network as Vector, not only on Tailscale
if [ -n "$VECTOR_IP" ] && ! ssh "$HOST" "timeout 3 bash -c '</dev/tcp/$VECTOR_IP/443' 2>/dev/null"; then
  echo "   $HOSTNAME_ONLY can't reach Vector at $VECTOR_IP. It has to be on the same Wi-Fi/home network"
  echo "   as Vector (Tailscale alone is not enough). Fix that, then run this again."
  exit 1
fi
echo "     It can reach Vector at $VECTOR_IP."

echo "1/4  Copying the keeper and Vector's SDK config to $HOST ..."
ssh "$HOST" "mkdir -p ~/vector-keeper ~/.anki_vector"
scp -q "$REPO/vector_companion/keeper.py" "$HOST:~/vector-keeper/keeper.py"
# the SDK config points at the certificate by an absolute Mac path: rewrite it for the other computer
TMP="$(mktemp -d)"
cp -R "$HOME/.anki_vector/." "$TMP/"
sed -i '' "s#$HOME/.anki_vector#$REMOTE_HOME/.anki_vector#g" "$TMP/sdk_config.ini"
scp -q "$TMP/"* "$HOST:~/.anki_vector/"
rm -rf "$TMP"

echo "2/4  Installing the Vector SDK there (a minute or two) ..."
ssh -t "$HOST" "cd ~/vector-keeper && ($PYR -m venv .venv || (sudo apt-get update && sudo apt-get install -y \$(basename $PYR)-venv && $PYR -m venv .venv)) \
  && .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -q wirepod_vector_sdk"
# (pairing token written up front, so nobody else on the network can pair with the keeper first)
ssh "$HOST" "python3 - <<PY
import json, os
p = os.path.expanduser('~/.vector-keeper/state.json')
os.makedirs(os.path.dirname(p), exist_ok=True)
d = json.load(open(p)) if os.path.exists(p) else {}
d['token'] = '$TOKEN'
json.dump(d, open(p, 'w'))
PY"

echo "3/4  Starting it as a service (it may ask for your password on $HOSTNAME_ONLY) ..."
ssh -t "$HOST" "sudo tee /etc/systemd/system/vector-keeper.service >/dev/null <<UNIT
[Unit]
Description=Vector home keeper (keeps Vector safe while the Mac is away)
After=network-online.target
Wants=network-online.target

[Service]
User=\$(whoami)
WorkingDirectory=$REMOTE_HOME/vector-keeper
ExecStart=$REMOTE_HOME/vector-keeper/.venv/bin/python $REMOTE_HOME/vector-keeper/keeper.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload && sudo systemctl enable vector-keeper && sudo systemctl restart vector-keeper && sleep 4 && systemctl --no-pager --lines=5 status vector-keeper | head -12"

echo "4/4  Pointing this Mac's companion at it ..."
"$PY" - "$HOSTNAME_ONLY" "$TOKEN" <<'PYEOF'
import sys
from vector_companion import settings as S
S.save({"keeper": {"url": f"http://{sys.argv[1]}:47811", "token": sys.argv[2]}})
print("saved:", S.load()["keeper"]["url"])
PYEOF
sleep 2
if curl -s --max-time 5 "http://$HOSTNAME_ONLY:47811/health"; then echo; else
  echo "Couldn't reach the keeper from this Mac on port 47811. If the Jetson has a firewall: sudo ufw allow 47811/tcp"
fi
echo
echo "Done. The keeper takes over 75 s after this Mac stops checking in (school, sleep, Wi-Fi drop),"
echo "and hands control back as soon as the Mac reconnects. Its log: ssh $HOST tail -f ~/.vector-keeper/keeper.log"
