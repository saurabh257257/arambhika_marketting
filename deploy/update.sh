#!/bin/bash
# Pull new code when GitHub Actions has passed for it, restart, and roll back if the health check fails.
set -uo pipefail
. /etc/arambhika/deploy.conf
APP=/opt/arambhika/app
API=https://api.github.com/repos/saurabh257257/arambhika_marketting
cd "$APP" || exit 1
bash "$APP/deploy/extra-domain.sh" || echo "extra domain: not done, will try again"
git config --system --get-all safe.directory | grep -qx "$APP" || git config --system --add safe.directory "$APP"
git fetch -q origin "$BRANCH" || exit 0
NEW=$(git rev-parse "origin/$BRANCH")
OLD=$(git rev-parse HEAD)
[ "$NEW" = "$OLD" ] && exit 0

# Only deploy commits whose tests passed.
RESULT=$(curl -fsS "$API/commits/$NEW/check-runs" | python3 -c '
import json,sys
runs=json.load(sys.stdin).get("check_runs",[])
tests=[r for r in runs if r["name"]=="tests"]
print("ok" if tests and all(r["conclusion"]=="success" for r in tests) else ("wait" if not tests or any(r["status"]!="completed" for r in tests) else "fail"))')
if [ "$RESULT" != "ok" ]; then
  echo "commit $NEW tests: $RESULT, not deploying"; exit 0
fi

echo "deploying $NEW (was $OLD)"
git checkout -q -B "$BRANCH" "$NEW"
chown -R arambhika:arambhika "$APP"
sudo -u arambhika /opt/arambhika/venv/bin/pip install -q -r requirements.txt
install -m 755 deploy/update.sh /usr/local/bin/arambhika-update
for u in arambhika-agent.service arambhika-update.service arambhika-update.timer; do
  cmp -s "deploy/$u" "/etc/systemd/system/$u" || install -m 644 "deploy/$u" /etc/systemd/system/
done
systemctl daemon-reload
systemctl restart arambhika-agent
for i in $(seq 1 20); do
  sleep 2
  if curl -fsS http://127.0.0.1:8000/health >/dev/null; then
    echo "$NEW" > /var/lib/arambhika/deployed_sha; echo "healthy"; exit 0
  fi
done
echo "health check failed, rolling back to $OLD"
git checkout -q -B "$BRANCH" "$OLD"
chown -R arambhika:arambhika "$APP"
sudo -u arambhika /opt/arambhika/venv/bin/pip install -q -r requirements.txt
systemctl restart arambhika-agent
