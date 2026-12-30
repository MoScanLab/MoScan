#!/usr/bin/env bash
set -euo pipefail

echo "==> Installing MoScan v0.3.0-exp on Raspberry Pi..."
if [[ $EUID -ne 0 ]]; then
  echo "Please run as root: sudo bash deploy/install.sh"
  exit 1
fi

# Create non-root service user
if ! id -u moscan >/dev/null 2>&1; then
  useradd -r -s /usr/sbin/nologin -G video,i2c,netdev moscan
fi

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

mkdir -p /opt/moscan /var/lib/moscan/scans
cp -r "$SRC_DIR/backend" "$SRC_DIR/frontend" "$SRC_DIR/deploy" /opt/moscan/
touch /opt/moscan/backend/__init__.py /opt/moscan/backend/adapters/__init__.py
chown -R moscan:moscan /var/lib/moscan /opt/moscan

# Install scoped passwordless sudoers policy for nmcli, tailscale, date, reboot, shutdown
cp /opt/moscan/deploy/sudoers-moscan /etc/sudoers.d/moscan
chmod 0440 /etc/sudoers.d/moscan
visudo -cf /etc/sudoers.d/moscan

# Run pinned dependency installer
bash /opt/moscan/deploy/moscan-deps.sh install

# Enable systemd service
cp /opt/moscan/deploy/moscan.service /etc/systemd/system/moscan.service
systemctl daemon-reload
systemctl enable --now moscan.service

# Recommend zram check for Zero 2 W (512 MB RAM)
if ! grep -q zram /proc/swaps 2>/dev/null; then
  echo "TIP: Enable zram swap on Raspberry Pi Zero 2 W for 512MB stability."
fi

echo "==> MoScan is live! Open http://$(hostname).local:8080"
