#!/usr/bin/env bash
set -euo pipefail

# Native install of mavguard onto a companion computer.
#
# Use this for a real aircraft: a companion computer needs raw serial access
# to the flight controller and shouldn't be running a container runtime.
# For server-side deployments (a hub, or a broker fronting SITL), use
# docker-compose.yml instead.
#
# Usage:
#   ./deploy.sh <user@host> [--config mavguard.toml] [--hub] [--hub-config hub.toml]
#
# Prerequisites on target: Python 3.10+, pip, sudo.

usage() { sed -n '3,16p' "$0"; exit 1; }

TARGET="${1:-}"; [ -n "$TARGET" ] || usage; shift

CONFIG="mavguard.toml"
HUB_CONFIG="hub.toml"
INSTALL_HUB=0

while [ $# -gt 0 ]; do
  case "$1" in
    --config)     CONFIG="$2"; shift 2 ;;
    --hub)        INSTALL_HUB=1; shift ;;
    --hub-config) HUB_CONFIG="$2"; INSTALL_HUB=1; shift 2 ;;
    -h|--help)    usage ;;
    *) echo "Unknown option: $1" >&2; usage ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

[ -f "$CONFIG" ] || { echo "Config not found: $CONFIG" >&2; exit 1; }
if [ "$INSTALL_HUB" = 1 ] && [ ! -f "$HUB_CONFIG" ]; then
  echo "Hub config not found: $HUB_CONFIG" >&2; exit 1
fi

echo "==> Deploying mavguard to $TARGET"

echo "==> Building wheel..."
rm -rf /tmp/mavguard-dist
python3 -m pip install --quiet --upgrade build
python3 -m build --wheel --outdir /tmp/mavguard-dist >/dev/null
WHEEL=$(ls -t /tmp/mavguard-dist/mavguard-*.whl | head -1)
echo "    $(basename "$WHEEL")"

echo "==> Copying to target..."
scp -q "$WHEEL" "$TARGET:/tmp/"
scp -q "$CONFIG" "$TARGET:/tmp/mavguard-deploy.toml"
scp -q mavguard.service "$TARGET:/tmp/mavguard.service"
if [ "$INSTALL_HUB" = 1 ]; then
  scp -q "$HUB_CONFIG" "$TARGET:/tmp/hub-deploy.toml"
  scp -q mavguard-hub.service "$TARGET:/tmp/mavguard-hub.service"
fi

echo "==> Installing on target..."
ssh "$TARGET" "INSTALL_HUB=$INSTALL_HUB bash -s" <<'REMOTE'
set -euo pipefail

WHEEL=$(ls -t /tmp/mavguard-*.whl | head -1)

# Service account. dialout is what grants serial access to the flight
# controller — the unit relies on group membership, not device paths.
if ! id mavguard &>/dev/null; then
    sudo useradd --system --shell /usr/sbin/nologin --home-dir /nonexistent mavguard
fi
sudo usermod -aG dialout mavguard || true

sudo pip3 install --break-system-packages --upgrade "${WHEEL}[all]" 2>/dev/null \
  || sudo pip3 install --upgrade "${WHEEL}[all]"

sudo install -d -m 755 /etc/mavguard
sudo install -o root -g mavguard -m 640 /tmp/mavguard-deploy.toml /etc/mavguard/mavguard.toml
sudo install -m 644 /tmp/mavguard.service /etc/systemd/system/mavguard.service

if [ "${INSTALL_HUB}" = 1 ]; then
    sudo install -o root -g mavguard -m 640 /tmp/hub-deploy.toml /etc/mavguard/hub.toml
    sudo install -m 644 /tmp/mavguard-hub.service /etc/systemd/system/mavguard-hub.service
    sudo install -d -o mavguard -g mavguard -m 750 /var/lib/mavguard-hub
fi

sudo systemctl daemon-reload
sudo systemctl enable --now mavguard
[ "${INSTALL_HUB}" = 1 ] && sudo systemctl enable --now mavguard-hub

sleep 2
systemctl is-active mavguard >/dev/null \
  && echo "==> mavguard: active" \
  || { echo "==> mavguard FAILED:"; sudo journalctl -u mavguard -n 20 --no-pager; exit 1; }

if [ "${INSTALL_HUB}" = 1 ]; then
    systemctl is-active mavguard-hub >/dev/null \
      && echo "==> mavguard-hub: active" \
      || { echo "==> mavguard-hub FAILED:"; sudo journalctl -u mavguard-hub -n 20 --no-pager; exit 1; }
fi

rm -f /tmp/mavguard-*.whl /tmp/mavguard-deploy.toml /tmp/hub-deploy.toml \
      /tmp/mavguard.service /tmp/mavguard-hub.service
REMOTE

echo "==> Done. Logs: ssh $TARGET 'journalctl -u mavguard -f'"
