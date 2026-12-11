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
REMOTE_HOME="$(ssh "$HOST" 'echo $HOME')"
HOSTNAME_ONLY="${HOST#*@}"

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
ssh "$HOST" 'cd ~/vector-keeper && (python3 -m venv .venv || (sudo apt-get update && sudo apt-get install -y python3-venv && python3 -m venv .venv)) \
  && .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -q wirepod_vector_sdk'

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
sudo systemctl daemon-reload && sudo systemctl enable --now vector-keeper && sleep 3 && systemctl --no-pager --lines=5 status vector-keeper | head -12"

echo "4/4  Pointing this Mac's companion at it ..."
"$PY" - "$HOSTNAME_ONLY" "$TOKEN" <<'PYEOF'
import sys
from vector_companion import settings as S
S.save({"keeper": {"url": f"http://{sys.argv[1]}:47811", "token": sys.argv[2]}})
print("saved:", S.load()["keeper"]["url"])
PYEOF
sleep 2
curl -s --max-time 5 "http://$HOSTNAME_ONLY:47811/health" && echo
echo
echo "Done. The keeper takes over 75 s after this Mac stops checking in (school, sleep, Wi-Fi drop),"
echo "and hands control back as soon as the Mac reconnects. Its log: ssh $HOST tail -f ~/.vector-keeper/keeper.log"
