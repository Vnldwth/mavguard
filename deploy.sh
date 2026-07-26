#!/usr/bin/env bash
set -euo pipefail

# Deploy mavguard to a companion computer.
# Usage: ./deploy.sh <user@host> [--config mavguard.toml]
#
# Prerequisites on target:
#   - Python 3.10+
#   - pip
#   - Serial port access (user in dialout group, or udev rule)

TARGET="${1:?Usage: deploy.sh <user@host> [--config mavguard.toml]}"
CONFIG="${3:-mavguard.toml}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

echo "==> Deploying mavguard to $TARGET"

# Build wheel
echo "==> Building wheel..."
cd "$SCRIPT_DIR"
pip3 install --quiet build
python3 -m build --wheel --outdir /tmp/mavguard-dist

WHEEL=$(ls -t /tmp/mavguard-dist/mavguard-*.whl | head -1)
echo "    Built: $(basename "$WHEEL")"

# Copy to target
echo "==> Copying to target..."
scp "$WHEEL" "$TARGET:/tmp/"
scp "$CONFIG" "$TARGET:/tmp/mavguard-deploy.toml"
scp mavguard.service "$TARGET:/tmp/mavguard.service"

# Install on target
echo "==> Installing on target..."
ssh "$TARGET" bash <<'REMOTE'
set -euo pipefail

WHEEL=$(ls -t /tmp/mavguard-*.whl | head -1)

# Create service user if needed
if ! id mavguard &>/dev/null; then
    sudo useradd -r -s /usr/sbin/nologin -d /nonexistent mavguard
    sudo usermod -aG dialout mavguard
fi

# Install
sudo pip3 install --break-system-packages "$WHEEL[all]" 2>/dev/null || \
    sudo pip3 install "$WHEEL[all]"

# Config
sudo mkdir -p /etc/mavguard
sudo cp /tmp/mavguard-deploy.toml /etc/mavguard/mavguard.toml
sudo chown root:mavguard /etc/mavguard/mavguard.toml
sudo chmod 640 /etc/mavguard/mavguard.toml

# Systemd
sudo cp /tmp/mavguard.service /etc/systemd/system/mavguard.service
sudo systemctl daemon-reload
sudo systemctl enable mavguard
sudo systemctl restart mavguard

echo "==> mavguard deployed and running"
systemctl status mavguard --no-pager || true

# Cleanup
rm -f /tmp/mavguard-*.whl /tmp/mavguard-deploy.toml /tmp/mavguard.service
REMOTE

echo "==> Done. Check: ssh $TARGET 'journalctl -u mavguard -f'"
