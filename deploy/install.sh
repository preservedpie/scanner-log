#!/bin/sh
# Install or update scanner-log (Debian/Ubuntu host or LXC). Run as root from the repo checkout.
set -eu
REPO=$(cd "$(dirname "$0")/.." && pwd)
id scanner >/dev/null 2>&1 || useradd --system --home /var/lib/scanner-log --shell /usr/sbin/nologin scanner
install -d -o scanner -g scanner /var/lib/scanner-log
[ -d /opt/scanner-log/.venv ] || python3 -m venv /opt/scanner-log/.venv
/opt/scanner-log/.venv/bin/pip install -q --upgrade --force-reinstall --no-deps "$REPO"
/opt/scanner-log/.venv/bin/pip install -q "$REPO"
[ -f /etc/scanner-log.env ] || install -m 600 "$REPO/deploy/scanner-log.env.example" /etc/scanner-log.env
install -m 644 "$REPO"/deploy/*.service "$REPO"/deploy/*.timer "$REPO"/deploy/*.path /etc/systemd/system/
install -d -m 755 /etc/scanner-log
systemctl daemon-reload
systemctl enable scanner-log-recorder scanner-log-web
systemctl enable --now scanner-log-analyze.timer scanner-log-analyze.path
systemctl restart scanner-log-recorder scanner-log-web
