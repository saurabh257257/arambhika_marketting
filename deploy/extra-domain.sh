#!/bin/bash
# Also serve the dashboard on our own domain. Runs as root on every update check (each 5 minutes).
# Does nothing until the domain's DNS points here, so no certificate is asked for too early.
# The first address in the Caddyfile keeps working; a bad config is never loaded.
set -uo pipefail
NAME=ads.arambhika.com
FILE=${CADDYFILE:-/etc/caddy/Caddyfile}
[ -f "$FILE" ] || exit 0
grep -qF "$NAME {" "$FILE" && exit 0

IP=$(curl -fsS -m 5 http://169.254.169.254/metadata/v1/interfaces/public/0/ipv4/address) || exit 1
SEEN=$(getent ahostsv4 "$NAME" | awk '{print $1}' | sort -u)
if [ "$SEEN" != "$IP" ]; then
  echo "$NAME: DNS is '${SEEN:-not set}', waiting for $IP"; exit 0
fi

NEW=$(mktemp) && OLD=$(mktemp) || exit 1
trap 'rm -f "$NEW" "$OLD"' EXIT
cp "$FILE" "$OLD"
cat "$FILE" - > "$NEW" <<CADDY

$NAME {
    encode gzip
    reverse_proxy 127.0.0.1:8000
    header Strict-Transport-Security "max-age=31536000"
}
CADDY
caddy validate --adapter caddyfile --config "$NEW" >/dev/null 2>&1 || { echo "$NAME: config not valid, nothing changed"; exit 1; }
cat "$NEW" > "$FILE"
if systemctl reload caddy; then
  echo "$NAME: added"
else
  cat "$OLD" > "$FILE"
  echo "$NAME: reload failed, old config put back"; exit 1
fi
