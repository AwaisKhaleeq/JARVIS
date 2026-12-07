#!/usr/bin/env bash
# =============================================================================
# cloud/deploy/vm_setup.sh — run the JARVIS cloud layer on a free always-on VM
# (Oracle Cloud "Always Free" or Google Cloud e2-micro, Ubuntu 22.04/24.04).
#
#   git clone <your private repo> jarvis && cd jarvis
#   bash cloud/deploy/vm_setup.sh          # 1st run creates cloud/.env -> fill it in
#   bash cloud/deploy/vm_setup.sh          # 2nd run installs + starts everything
#
# Installs only cloud/requirements.txt, runs `python cloud/main.py` as a systemd
# service (restarts on crash / reboot), and puts Caddy in front for free HTTPS on
# <your-ip>.sslip.io. Prints the CLOUD_URL to put in the laptop's .env.
# Safe to re-run (e.g. after `git pull`).
# =============================================================================
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PORT=8000

if [ ! -f "$REPO/cloud/.env" ]; then
  cp "$REPO/cloud/.env.example" "$REPO/cloud/.env"
  echo "Created cloud/.env — fill it in (see README 6.3 step 4), then run this script again."
  exit 1
fi

echo "== Python + Caddy"
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip curl debian-keyring debian-archive-keyring apt-transport-https gnupg
if ! command -v caddy >/dev/null; then
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | sudo gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  sudo apt-get update -y && sudo apt-get install -y caddy
fi

echo "== Cloud requirements"
python3 -m venv "$REPO/.venv-cloud"
"$REPO/.venv-cloud/bin/pip" install --upgrade pip -q
"$REPO/.venv-cloud/bin/pip" install -r "$REPO/cloud/requirements.txt" -q

echo "== systemd service"
sudo tee /etc/systemd/system/jarvis-cloud.service >/dev/null <<EOF
[Unit]
Description=JARVIS cloud layer
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$REPO
Environment=PORT=$PORT
ExecStart=$REPO/.venv-cloud/bin/python cloud/main.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now jarvis-cloud
sudo systemctl restart jarvis-cloud

echo "== HTTPS (Caddy + sslip.io)"
IP="$(curl -fsS https://api.ipify.org)"
HOST="${IP//./-}.sslip.io"
echo "$HOST {
    reverse_proxy 127.0.0.1:$PORT
}" | sudo tee /etc/caddy/Caddyfile >/dev/null
# Oracle's Ubuntu images block everything but SSH in iptables; open 80/443 (harmless elsewhere).
for p in 80 443; do
  sudo iptables -C INPUT -p tcp --dport $p -j ACCEPT 2>/dev/null || sudo iptables -I INPUT 6 -p tcp --dport $p -j ACCEPT
done
if command -v netfilter-persistent >/dev/null; then sudo netfilter-persistent save; fi
sudo systemctl restart caddy

echo
echo "Done. Also allow TCP 80 + 443 in your cloud firewall (Oracle: VCN Security List; GCP: tick HTTP/HTTPS traffic)."
echo "Then put this in the laptop's .env and restart JARVIS:"
echo "    CLOUD_URL=https://$HOST"
echo "Check:  curl https://$HOST/health      Logs:  journalctl -u jarvis-cloud -f"
