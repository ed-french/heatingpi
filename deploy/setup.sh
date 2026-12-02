#!/bin/bash
# One-shot setup for a freshly imaged Raspberry Pi.
# Run as the normal user (not root) from anywhere:  ./deploy/setup.sh
# Safe to re-run: it just brings everything back in line.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME="$(id -un)"

echo "==> Repo: $REPO_DIR  User: $USER_NAME"

echo "==> Holding the kernel at 6.6"
# On newer kernels, opening the valve board's serial port reset the Pi. Holding these packages
# stops apt upgrade from moving off the 6.6 kernel that Bookworm 2024-11-19 ships with.
# Undo with: sudo apt-mark unhold linux-image-rpi-v8 linux-image-rpi-2712 raspi-firmware
sudo apt-mark hold linux-image-rpi-v8 linux-image-rpi-2712 raspi-firmware
uname -r | grep -q '^6\.6\.' || echo "    WARNING: running kernel $(uname -r), not 6.6. Was the card flashed with Bookworm 2024-11-19?"

# uv segfaults on the Pi 3, so the Pi uses the system Python (3.11 on Bookworm)
# and pip, installing the versions pinned in requirements.txt.
# requirements.txt is generated from uv.lock on the dev machine with:
#   uv export --frozen --no-dev --no-emit-project --no-hashes --no-header --no-annotate -o requirements.txt
echo "==> Installing python3-venv"
sudo apt-get install -y python3-venv

echo "==> Creating virtualenv from requirements.txt"
cd "$REPO_DIR"
if [ -d .venv ] && ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
    echo "    Removing old/broken .venv (no working pip, e.g. one left by uv)"
    rm -rf .venv
fi
[ -d .venv ] || python3 -m venv .venv
.venv/bin/python -m pip install --upgrade -r requirements.txt

echo "==> Granting serial (valve/temp board) and GPIO (relay) access"
sudo usermod -aG dialout,gpio "$USER_NAME"

echo "==> Keeping logs across reboots (capped in size to protect the SD card)"
# Pi OS defaults to volatile (RAM-only) logs, which lose the evidence when the Pi resets
sudo mkdir -p /etc/systemd/journald.conf.d /var/log/journal
sudo tee /etc/systemd/journald.conf.d/heatingpi.conf >/dev/null <<'EOF'
[Journal]
Storage=persistent
SystemMaxUse=50M
EOF
sudo systemctl restart systemd-journald

echo "==> Disabling Wi-Fi power saving (it makes the Pi drop off the network)"
sudo mkdir -p /etc/NetworkManager/conf.d
sudo tee /etc/NetworkManager/conf.d/wifi-powersave-off.conf >/dev/null <<'EOF'
[connection]
wifi.powersave = 2
EOF
# Apply now without restarting NetworkManager (which would drop an SSH session);
# the config file makes it permanent from the next boot.
if command -v iw >/dev/null && [ -e /sys/class/net/wlan0 ]; then
    sudo iw wlan0 set power_save off || true
fi

echo "==> Installing systemd service"
# A masked unit is a symlink to /dev/null; tee would follow it and write nothing.
sudo systemctl unmask heatingpi.service 2>/dev/null || true
sudo rm -f /etc/systemd/system/heatingpi.service
sed -e "s|__USER__|$USER_NAME|g" -e "s|__REPO_DIR__|$REPO_DIR|g" \
    "$REPO_DIR/deploy/heatingpi.service" | sudo tee /etc/systemd/system/heatingpi.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable heatingpi.service
sudo systemctl restart heatingpi.service

echo
echo "Done. Check it with:"
echo "  systemctl status heatingpi"
echo "  journalctl -u heatingpi -f"
echo "  curl http://localhost:8181/"
