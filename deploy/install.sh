#!/bin/bash
# Arambhika agent installer for Ubuntu 24.04. Safe to run again (idempotent).
# Usage: sudo bash install.sh [branch] [domain]
set -euo pipefail
REPO=https://github.com/saurabh257257/arambhika_marketting.git
CONF=/etc/arambhika/deploy.conf
mkdir -p /etc/arambhika
[ -f "$CONF" ] && . "$CONF"
BRANCH=${1:-${BRANCH:-claude/project-thread-27pli6}}
APP=/opt/arambhika/app
DATA=/var/lib/arambhika

echo "== packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3-venv python3-pip git curl caddy ufw sqlite3 ffmpeg

echo "== swap (1 GB)"
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q /swapfile /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "== user and folders"
git config --system --get-all safe.directory | grep -qx /opt/arambhika/app || git config --system --add safe.directory /opt/arambhika/app
id arambhika >/dev/null 2>&1 || useradd --system --home /opt/arambhika --shell /usr/sbin/nologin arambhika
mkdir -p /opt/arambhika "$DATA"
if [ ! -d "$APP/.git" ]; then
  git clone --branch "$BRANCH" "$REPO" "$APP"
else
  git -C "$APP" fetch origin "$BRANCH" && git -C "$APP" checkout -B "$BRANCH" "origin/$BRANCH"
fi
touch /etc/arambhika/agent.env
chown -R arambhika:arambhika /opt/arambhika "$DATA" /etc/arambhika/agent.env
chmod 600 /etc/arambhika/agent.env
chown arambhika:arambhika /etc/arambhika && chmod 750 /etc/arambhika

echo "== python"
sudo -u arambhika python3 -m venv /opt/arambhika/venv
sudo -u arambhika /opt/arambhika/venv/bin/pip install -q --upgrade pip
sudo -u arambhika /opt/arambhika/venv/bin/pip install -q -r "$APP/requirements.txt"

echo "== domain"
if [ -z "${DOMAIN:-}" ]; then
  DOMAIN=${2:-}
fi
if [ -z "$DOMAIN" ]; then
  IP=$(curl -fsS http://169.254.169.254/metadata/v1/interfaces/public/0/ipv4/address || curl -fsS https://api.ipify.org)
  DOMAIN="agent-${IP//./-}.sslip.io"
fi
printf 'BRANCH=%s\nDOMAIN=%s\n' "$BRANCH" "$DOMAIN" > "$CONF"
cat > /etc/caddy/Caddyfile <<CADDY
$DOMAIN {
    encode gzip
    reverse_proxy 127.0.0.1:8000
    header Strict-Transport-Security "max-age=31536000"
}
CADDY

echo "== services"
install -m 644 "$APP/deploy/arambhika-agent.service" /etc/systemd/system/
install -m 644 "$APP/deploy/arambhika-update.service" /etc/systemd/system/
install -m 644 "$APP/deploy/arambhika-update.timer" /etc/systemd/system/
install -m 755 "$APP/deploy/update.sh" /usr/local/bin/arambhika-update
systemctl daemon-reload
systemctl enable --now arambhika-agent
systemctl restart arambhika-agent
systemctl enable --now arambhika-update.timer
systemctl reload caddy || systemctl restart caddy

echo "== firewall"
ufw allow OpenSSH >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
ufw --force enable >/dev/null

git -C "$APP" rev-parse HEAD > /var/lib/arambhika/deployed_sha
echo "== done: https://$DOMAIN"
