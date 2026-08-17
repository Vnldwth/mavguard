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
#   ./deploy.sh <user@host> --router [--config deploy/router.toml] [--broker-config deploy/router-broker.toml]
#
# Prerequisites on target: Python 3.10+, pip, sudo.
# For video: ffmpeg with h264 encoding support.

usage() { sed -n '3,18p' "$0"; exit 1; }

TARGET="${1:-}"; [ -n "$TARGET" ] || usage; shift

CONFIG="mavguard.toml"
HUB_CONFIG="hub.toml"
BROKER_CONFIG="deploy/router-broker.toml"
INSTALL_HUB=0
INSTALL_ROUTER=0

while [ $# -gt 0 ]; do
  case "$1" in
    --config)        CONFIG="$2"; shift 2 ;;
    --hub)           INSTALL_HUB=1; shift ;;
    --hub-config)    HUB_CONFIG="$2"; INSTALL_HUB=1; shift 2 ;;
    --router)        INSTALL_ROUTER=1; shift ;;
    --broker-config) BROKER_CONFIG="$2"; shift 2 ;;
    -h|--help)       usage ;;
    *) echo "Unknown option: $1" >&2; usage ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

if [ "$INSTALL_ROUTER" = 1 ]; then
  # Router mode: config is the router TOML, not a broker TOML.
  [ -f "$CONFIG" ] || { echo "Router config not found: $CONFIG" >&2; exit 1; }
  [ -f "$BROKER_CONFIG" ] || { echo "Broker config not found: $BROKER_CONFIG" >&2; exit 1; }
else
  [ -f "$CONFIG" ] || { echo "Config not found: $CONFIG" >&2; exit 1; }
  if [ "$INSTALL_HUB" = 1 ] && [ ! -f "$HUB_CONFIG" ]; then
    echo "Hub config not found: $HUB_CONFIG" >&2; exit 1
  fi
fi

echo "==> Deploying mavguard to $TARGET"

# ── Preflight: check target prerequisites ────────────────────────────
echo "==> Checking prerequisites on target..."
ssh "$TARGET" 'bash -s' <<'PREFLIGHT'
set -euo pipefail
missing=""

# Python 3.10+
if command -v python3 &>/dev/null; then
    ver=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
    major=${ver%%.*}; minor=${ver##*.}
    if [ "$major" -lt 3 ] || { [ "$major" -eq 3 ] && [ "$minor" -lt 10 ]; }; then
        missing="$missing  Python 3.10+ (found $ver)\n"
    fi
else
    missing="$missing  Python 3\n"
fi

# pip
python3 -m pip --version &>/dev/null || missing="$missing  pip (python3 -m pip)\n"

# sudo
command -v sudo &>/dev/null || missing="$missing  sudo\n"

# ffmpeg (warning only — needed for video, not for telemetry)
if ! command -v ffmpeg &>/dev/null; then
    echo "  WARNING: ffmpeg not found — video encoding will not work."
    echo "  Install with: sudo apt install ffmpeg"
fi

if [ -n "$missing" ]; then
    echo "ERROR: Missing prerequisites on target:"
    echo -e "$missing"
    exit 1
fi
echo "  Prerequisites OK."
PREFLIGHT

# ── Build wheel ──────────────────────────────────────────────────────
echo "==> Building wheel..."
rm -rf /tmp/mavguard-dist
python3 -m pip install --quiet --upgrade build
python3 -m build --wheel --outdir /tmp/mavguard-dist >/dev/null
WHEEL=$(ls -t /tmp/mavguard-dist/mavguard-*.whl | head -1)
echo "    $(basename "$WHEEL")"

# ── Copy to target ───────────────────────────────────────────────────
echo "==> Copying to target..."
scp -q "$WHEEL" "$TARGET:/tmp/"

if [ "$INSTALL_ROUTER" = 1 ]; then
  scp -q "$CONFIG" "$TARGET:/tmp/mavguard-router-deploy.toml"
  scp -q "$BROKER_CONFIG" "$TARGET:/tmp/router-broker-deploy.toml"
  scp -q mavguard-router.service "$TARGET:/tmp/mavguard-router.service"
else
  scp -q "$CONFIG" "$TARGET:/tmp/mavguard-deploy.toml"
  scp -q mavguard.service "$TARGET:/tmp/mavguard.service"
  if [ "$INSTALL_HUB" = 1 ]; then
    scp -q "$HUB_CONFIG" "$TARGET:/tmp/hub-deploy.toml"
    scp -q mavguard-hub.service "$TARGET:/tmp/mavguard-hub.service"
  fi
fi

# ── Install on target ───────────────────────────────────────────────
echo "==> Installing on target..."
ssh "$TARGET" "INSTALL_HUB=$INSTALL_HUB INSTALL_ROUTER=$INSTALL_ROUTER bash -s" <<'REMOTE'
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

if [ "${INSTALL_ROUTER}" = 1 ]; then
    # ── Router mode ──────────────────────────────────────────────
    sudo install -o root -g mavguard -m 640 /tmp/mavguard-router-deploy.toml /etc/mavguard/router.toml
    sudo install -o root -g mavguard -m 640 /tmp/router-broker-deploy.toml /etc/mavguard/router-broker.toml
    sudo install -m 644 /tmp/mavguard-router.service /etc/systemd/system/mavguard-router.service
    sudo install -d -o mavguard -g mavguard -m 750 /var/lib/mavguard-router
    sudo install -d -o mavguard -g mavguard -m 750 /var/lib/mavguard-router/logs

    sudo systemctl daemon-reload
    sudo systemctl enable --now mavguard-router

    sleep 2
    systemctl is-active mavguard-router >/dev/null \
      && echo "==> mavguard-router: active" \
      || { echo "==> mavguard-router FAILED:"; sudo journalctl -u mavguard-router -n 20 --no-pager; exit 1; }

    rm -f /tmp/mavguard-*.whl /tmp/mavguard-router-deploy.toml \
          /tmp/router-broker-deploy.toml /tmp/mavguard-router.service
else
    # ── Broker mode (original path) ──────────────────────────────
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
fi
REMOTE

if [ "$INSTALL_ROUTER" = 1 ]; then
  echo "==> Done. Logs: ssh $TARGET 'journalctl -u mavguard-router -f'"
else
  echo "==> Done. Logs: ssh $TARGET 'journalctl -u mavguard -f'"
fi
