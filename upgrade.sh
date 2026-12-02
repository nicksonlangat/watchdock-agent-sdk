#!/usr/bin/env bash
#
# WatchDock Agent - upgrade from a GitHub release
# Usage: sudo ./upgrade.sh [version]      e.g. sudo ./upgrade.sh 1.5.3 (default: latest)
#
# The release is downloaded and verified before the agent is stopped, the whole release is
# unpacked (no hardcoded file list), and any failure after the stop restores the previous
# files and config and starts the agent again: an upgrade never leaves it stopped.

set -euo pipefail

VERSION="${1:-latest}"
AGENT_DIR="/opt/watchdock-agent"
SERVICE_NAME="watchdock-agent"
REPO_URL="https://github.com/nicksonlangat/platform_obs_agent"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

log() { echo -e "${GREEN}[UPGRADE]${NC} $1"; }
warning() { echo -e "${YELLOW}[WARNING]${NC} $1"; }
error() { echo -e "${RED}[ERROR]${NC} $1"; exit 1; }

[[ $EUID -eq 0 ]] || error "This script must be run as root. Use: sudo ./upgrade.sh [version]"
[[ -f "$AGENT_DIR/agent_config.json" ]] || error "No agent found at $AGENT_DIR. Install it first."

WORK_DIR=$(mktemp -d)
BACKUP_DIR="/opt/watchdock-agent-backup-$(date +%Y%m%d-%H%M%S)"
trap 'rm -rf "$WORK_DIR"' EXIT

CURRENT_VERSION=$(cat "$AGENT_DIR/VERSION" 2>/dev/null || echo unknown)

if [[ "$VERSION" == "latest" ]]; then
    LATEST_URL=$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$REPO_URL/releases/latest") \
        || error "Could not look up the latest release."
    VERSION="${LATEST_URL##*/agent-v}"
fi
log "Upgrading from $CURRENT_VERSION to $VERSION"

# ─── Download and verify, while the current agent keeps running ────────────
DOWNLOAD_URL="$REPO_URL/releases/download/agent-v${VERSION}/watchdock-agent-${VERSION}.tar.gz"
curl -fsSL "$DOWNLOAD_URL" -o "$WORK_DIR/agent.tar.gz" || error "Could not download $DOWNLOAD_URL. Nothing was changed."
tar -xzf "$WORK_DIR/agent.tar.gz" -C "$WORK_DIR" || error "The download is not a valid archive. Nothing was changed."
RELEASE_DIR="$WORK_DIR/watchdock-agent-${VERSION}"
[[ -f "$RELEASE_DIR/agent.py" ]] || error "The release has no agent.py. Nothing was changed."
if [[ -f "$RELEASE_DIR/SHA256SUMS" ]]; then
    (cd "$RELEASE_DIR" && sha256sum --quiet -c SHA256SUMS) || error "Checksum mismatch. Nothing was changed."
fi
log "Release $VERSION downloaded and verified"

# ─── From here on, any failure rolls back and restarts the agent ───────────
rollback() {
    warning "Upgrade failed. Restoring $CURRENT_VERSION and restarting the agent..."
    if [[ -d "$BACKUP_DIR" ]]; then
        cp -a "$BACKUP_DIR/." "$AGENT_DIR/"
    fi
    systemctl daemon-reload || true
    systemctl start "$SERVICE_NAME" || true
    if systemctl is-active --quiet "$SERVICE_NAME"; then
        warning "Previous version restored and running. Backup kept at $BACKUP_DIR"
    else
        echo -e "${RED}[ERROR]${NC} The agent did not start. Check: journalctl -u $SERVICE_NAME -n 50"
    fi
}

log "Stopping the agent..."
systemctl stop "$SERVICE_NAME" 2>/dev/null || warning "Service was not running"
trap 'rollback' ERR

log "Backing up the current installation to $BACKUP_DIR"
cp -a "$AGENT_DIR" "$BACKUP_DIR"

log "Installing release files..."
cp -a "$RELEASE_DIR/." "$AGENT_DIR/"
cp -a "$BACKUP_DIR/agent_config.json" "$AGENT_DIR/agent_config.json"
chmod 600 "$AGENT_DIR/agent_config.json"

log "Updating Python dependencies..."
if [[ -x "$AGENT_DIR/venv/bin/pip" ]]; then
    "$AGENT_DIR/venv/bin/pip" install -r "$AGENT_DIR/requirements.txt" --upgrade --quiet
else
    python3 -m pip install -r "$AGENT_DIR/requirements.txt" --upgrade --quiet \
        || python3 -m pip install -r "$AGENT_DIR/requirements.txt" --upgrade --quiet --break-system-packages
fi

log "Starting the agent..."
systemctl daemon-reload
systemctl start "$SERVICE_NAME"
sleep 3
systemctl is-active --quiet "$SERVICE_NAME"
trap - ERR

log "Upgrade complete: $CURRENT_VERSION -> $(cat "$AGENT_DIR/VERSION" 2>/dev/null || echo "$VERSION")"
log "Backup of the previous version: $BACKUP_DIR"
log "Logs: journalctl -u $SERVICE_NAME -f"
