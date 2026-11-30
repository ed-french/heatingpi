#!/bin/bash
# One-shot setup for a freshly imaged Raspberry Pi.
# Run as the normal user (not root) from anywhere:  ./deploy/setup.sh
# Safe to re-run: it just brings everything back in line.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME="$(id -un)"
UV="$HOME/.local/bin/uv"

echo "==> Repo: $REPO_DIR  User: $USER_NAME"

echo "==> Installing uv (if missing)"
if [ ! -x "$UV" ]; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
fi

echo "==> Creating virtualenv from uv.lock"
cd "$REPO_DIR"
"$UV" sync --frozen

echo "==> Granting serial (valve/temp board) and GPIO (relay) access"
sudo usermod -aG dialout,gpio "$USER_NAME"

echo "==> Capping journald size to protect the SD card"
sudo mkdir -p /etc/systemd/journald.conf.d
sudo tee /etc/systemd/journald.conf.d/heatingpi.conf >/dev/null <<'EOF'
[Journal]
SystemMaxUse=50M
EOF
sudo systemctl restart systemd-journald

echo "==> Installing systemd service"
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
