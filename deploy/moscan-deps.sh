#!/usr/bin/env bash
set -euo pipefail

# MoScan pinned dependency installer & updater (Section 8 compliant)
# Never upgrades full OS packages, never upgrades blindly to latest,
# logs every action, and rolls back on update failure.

LOG_FILE="/var/log/moscan-deps.log"
LOCK_DIR="/opt/moscan"
VENV_DIR="/opt/moscan/venv"
BACKUP_FILE="/tmp/moscan-pip-freeze-backup.txt"
MODE="${1:-install}"

# Tested pinned pip versions for MoScan v0.3.0-exp
PINNED_PIP=(
  "fastapi==0.115.6"
  "uvicorn==0.34.0"
  "argon2-cffi==23.1.0"
  "smbus2==0.5.0"
  "qrcode==8.0"
)

REQUIRED_APT=(
  python3 python3-venv python3-pip
  python3-picamera2 python3-libcamera
  python3-opencv python3-numpy python3-pil
  v4l-utils ffmpeg network-manager dnsmasq-base rfkill avahi-daemon
  i2c-tools git curl wget
)

log() {
  echo "[$(date -Is)] [$MODE] $*" | tee -a "$LOG_FILE"
}

rollback_pip() {
  if [[ -f "$BACKUP_FILE" ]]; then
    log "ERROR detected during update — rolling back pip packages to previous snapshot..."
    "$VENV_DIR/bin/pip" install --no-input -r "$BACKUP_FILE" >>"$LOG_FILE" 2>&1 || true
    log "Rollback complete."
  fi
}

if [[ "$MODE" == "update" && -x "$VENV_DIR/bin/pip" ]]; then
  "$VENV_DIR/bin/pip" freeze > "$BACKUP_FILE"
  trap 'rollback_pip' ERR
fi

log "Checking required apt packages (install missing only, no full-upgrade)..."
MISSING_APT=()
for pkg in "${REQUIRED_APT[@]}"; do
  if ! dpkg -s "$pkg" >/dev/null 2>&1; then
    MISSING_APT+=("$pkg")
  fi
done

if (( ${#MISSING_APT[@]} > 0 )); then
  log "Installing missing apt packages: ${MISSING_APT[*]}"
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${MISSING_APT[@]}" >>"$LOG_FILE" 2>&1
else
  log "All apt packages already installed."
fi

if [[ ! -d "$VENV_DIR" ]]; then
  log "Creating virtualenv with --system-site-packages at $VENV_DIR"
  python3 -m venv --system-site-packages "$VENV_DIR"
fi

log "Enforcing tested pinned pip versions..."
"$VENV_DIR/bin/pip" install --no-input --quiet "${PINNED_PIP[@]}" >>"$LOG_FILE" 2>&1

trap - ERR
log "Dependencies verified successfully for MoScan v0.3.0-exp."
