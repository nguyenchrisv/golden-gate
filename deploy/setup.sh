#!/usr/bin/env bash
# Install or update golden-gate on the Pi. Idempotent: safe to re-run for updates.
#   sudo deploy/setup.sh            # from a checkout on the Pi
# Never overwrites /etc/golden-gate/devices.toml or secrets.env once they exist.
set -euo pipefail

APP_USER=golden-gate
PREFIX=/opt/golden-gate
CONF=/etc/golden-gate
STATE=/var/lib/golden-gate
SRC="$(cd "$(dirname "$0")/.." && pwd)"

[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }

echo "== packages"
apt-get update -qq
apt-get install -y --no-install-recommends python3-venv bluez network-manager >/dev/null

echo "== service user"
if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$STATE" --shell /usr/sbin/nologin "$APP_USER"
fi
usermod -aG bluetooth,netdev "$APP_USER"

echo "== directories"
install -d -o root -g "$APP_USER" -m 0750 "$CONF"
install -d -o "$APP_USER" -g "$APP_USER" -m 0750 "$STATE" "$STATE/uploads"

echo "== config (kept if present)"
[[ -e $CONF/devices.toml ]] || install -o root -g "$APP_USER" -m 0640 "$SRC/deploy/devices.example.toml" "$CONF/devices.toml"
[[ -e $CONF/secrets.env ]] || install -o root -g "$APP_USER" -m 0640 "$SRC/deploy/secrets.env.example" "$CONF/secrets.env"
chown root:"$APP_USER" "$CONF/devices.toml" "$CONF/secrets.env"
chmod 0640 "$CONF/devices.toml" "$CONF/secrets.env"

echo "== application"
install -d -m 0755 "$PREFIX"
rm -rf "$PREFIX/app.new"
cp -a "$SRC" "$PREFIX/app.new"
rm -rf "$PREFIX/app.new/.git"
[[ -d $PREFIX/venv ]] || python3 -m venv "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install --quiet --upgrade "$PREFIX/app.new"
rm -rf "$PREFIX/app" && mv "$PREFIX/app.new" "$PREFIX/app"

echo "== NetworkManager permission (wlan0 device profiles only)"
install -o root -g root -m 0644 "$SRC/deploy/50-golden-gate-nm.rules" /etc/polkit-1/rules.d/50-golden-gate-nm.rules

echo "== systemd"
install -o root -g root -m 0644 "$SRC/deploy/golden-gate.service" /etc/systemd/system/golden-gate.service
systemctl daemon-reload
systemctl enable --now bluetooth.service >/dev/null
systemctl enable golden-gate.service >/dev/null
systemctl restart golden-gate.service

echo "== check"
sleep 3
systemctl is-active golden-gate.service
ip route | grep '^default' || true
echo "Done. Default route must be on eth0 only (see above)."
