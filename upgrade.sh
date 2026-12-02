#!/usr/bin/env bash
#
# WatchDock Agent - upgrade from a GitHub release
# Usage: sudo ./upgrade.sh [version]      e.g. sudo ./upgrade.sh 1.5.3 (default: latest)
#
# Same guarantees as the fleet upgrader served at https://api.watchdock.cc/upgrade.sh:
#   - the release is downloaded and unpacked before the agent is stopped, so a bad download changes nothing;
#   - a complete backup exists before the stop, and any failure or interruption after it swaps that
#     backup back in and starts the agent, so an upgrade never leaves the agent stopped;
#   - every installed file ends up owned by root (systemd runs the agent as root);
#   - only one upgrade runs at a time, and a backup left by an interrupted run is restored first.
# Everything runs inside main(), called with its exit on one line, so the release replacing this
# very file mid-run is safe.

set -Eeuo pipefail

AGENT_DIR="${WATCHDOCK_INSTALL_DIR:-/opt/watchdock-agent}"
SERVICE_NAME="${WATCHDOCK_SERVICE_NAME:-watchdock-agent}"
REPO_URL="${WATCHDOCK_REPO_URL:-https://github.com/nicksonlangat/platform_obs_agent}"
LOCK_FILE="${WATCHDOCK_UPGRADE_LOCK:-/run/watchdock-agent-upgrade.lock}"
START_WAIT_SECONDS="${WATCHDOCK_START_WAIT_SECONDS:-15}"
BACKUP_DIR="${AGENT_DIR}-backup"
FAILED_DIR="${AGENT_DIR}-failed"
CURRENT_VERSION="unknown"
WORK_DIR=""

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

log() { echo -e "${GREEN}[UPGRADE]${NC} $1"; }
warning() { echo -e "${YELLOW}[WARNING]${NC} $1"; }
error() { echo -e "${RED}[ERROR]${NC} $1" >&2; exit 1; }

# shellcheck disable=SC2329  # called through `trap cleanup EXIT`
cleanup() {
    if [[ -n "$WORK_DIR" ]]; then
        rm -rf "$WORK_DIR"
    fi
    rm -rf "${BACKUP_DIR}.partial"
}

# Running means still active after the wait, with no crash-restarts in between (Restart=always would
# otherwise make a crash-looping agent look active).
wait_until_running() {
    local restarts_before
    restarts_before=$(systemctl show "$SERVICE_NAME" -p NRestarts --value 2>/dev/null || echo 0)
    sleep "$START_WAIT_SECONDS"
    systemctl is-active --quiet "$SERVICE_NAME" || return 1
    [[ "$(systemctl show "$SERVICE_NAME" -p NRestarts --value 2>/dev/null || echo 0)" == "$restarts_before" ]]
}

# Swaps the whole backup in rather than copying it over, so nothing the new release added
# (files, upgraded venv packages) survives the restore.
restore_backup() {
    [[ -d "$BACKUP_DIR" ]] || return 1
    rm -rf "$FAILED_DIR"
    if [[ -e "$AGENT_DIR" ]]; then
        mv "$AGENT_DIR" "$FAILED_DIR"
    fi
    mv "$BACKUP_DIR" "$AGENT_DIR"
    rm -rf "$FAILED_DIR"
}

# shellcheck disable=SC2329  # called through `trap rollback ERR INT TERM HUP`
rollback() {
    # Ignore further signals: a second Ctrl-C between the two moves would leave no install at all.
    trap - ERR
    trap '' INT TERM HUP
    set +e
    warning "Upgrade failed. Restoring $CURRENT_VERSION and restarting the agent..."
    systemctl stop "$SERVICE_NAME" 2>/dev/null
    restore_backup || warning "No complete backup found; restarting the files in place."
    systemctl daemon-reload
    systemctl start "$SERVICE_NAME"
    if wait_until_running; then
        warning "Previous version restored and running."
    else
        echo -e "${RED}[ERROR]${NC} The agent did not start. Check: journalctl -u $SERVICE_NAME -n 50"
    fi
    exit 1
}

recover_interrupted_upgrade() {
    rm -rf "${BACKUP_DIR}.partial"
    [[ -d "$BACKUP_DIR" ]] || return 0
    warning "Found a backup from an interrupted upgrade. Restoring it first..."
    trap rollback ERR INT TERM HUP
    systemctl stop "$SERVICE_NAME" 2>/dev/null || true
    restore_backup
    systemctl start "$SERVICE_NAME" || true
    trap - ERR INT TERM HUP
}

resolve_version() {
    local requested="$1" latest_url
    if [[ "$requested" == "latest" ]]; then
        latest_url=$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$REPO_URL/releases/latest") \
            || error "Could not look up the latest release."
        requested="${latest_url##*/agent-v}"
    fi
    requested="${requested#v}"
    [[ "$requested" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || error "Not a release version: $requested (expected e.g. 1.5.3)."
    echo "$requested"
}

main() {
    [[ $EUID -eq 0 ]] || error "This script must be run as root. Use: sudo ./upgrade.sh [version]"
    if [[ ! -f "$AGENT_DIR/agent_config.json" && ! -d "$BACKUP_DIR" ]]; then
        error "No agent found at $AGENT_DIR. Install it first."
    fi

    exec 9>"$LOCK_FILE"
    flock -n 9 || error "Another upgrade is already running."
    trap cleanup EXIT

    recover_interrupted_upgrade
    CURRENT_VERSION=$(cat "$AGENT_DIR/VERSION" 2>/dev/null || echo unknown)
    local version
    version=$(resolve_version "${1:-latest}")
    log "Upgrading from $CURRENT_VERSION to $version"

    # Download and unpack while the current agent keeps running.
    WORK_DIR=$(mktemp -d)
    local download_url="$REPO_URL/releases/download/agent-v${version}/watchdock-agent-${version}.tar.gz"
    curl -fsSL "$download_url" -o "$WORK_DIR/agent.tar.gz" \
        || error "Could not download $download_url. Nothing was changed."
    tar --no-same-owner -xzf "$WORK_DIR/agent.tar.gz" -C "$WORK_DIR" \
        || error "The download is not a valid archive. Nothing was changed."
    local release_dir="$WORK_DIR/watchdock-agent-${version}"
    [[ -f "$release_dir/agent.py" ]] || error "The release has no agent.py. Nothing was changed."
    # SHA256SUMS ships inside the same archive: it catches a corrupted download, not a tampered one.
    if [[ -f "$release_dir/SHA256SUMS" ]]; then
        (cd "$release_dir" && sha256sum --quiet -c SHA256SUMS) || error "The download is corrupted. Nothing was changed."
    fi
    log "Release $version downloaded and unpacked"

    # A complete backup before the stop: copied under a temporary name, renamed once finished.
    cp -a "$AGENT_DIR" "${BACKUP_DIR}.partial"
    mv "${BACKUP_DIR}.partial" "$BACKUP_DIR"
    log "Current installation backed up"

    trap rollback ERR INT TERM HUP
    log "Stopping the agent..."
    systemctl stop "$SERVICE_NAME" 2>/dev/null || warning "Service was not running"

    log "Installing release files..."
    cp -R --no-preserve=ownership "$release_dir/." "$AGENT_DIR/"
    cp "$BACKUP_DIR/agent_config.json" "$AGENT_DIR/agent_config.json"
    chown -R root:root "$AGENT_DIR"
    chmod 600 "$AGENT_DIR/agent_config.json"

    log "Updating Python dependencies..."
    if [[ ! -x "$AGENT_DIR/venv/bin/pip" ]]; then
        warning "No virtual environment found, recreating it..."
        python3 -m venv "$AGENT_DIR/venv"
        "$AGENT_DIR/venv/bin/pip" install --upgrade pip --quiet
    fi
    "$AGENT_DIR/venv/bin/pip" install -r "$AGENT_DIR/requirements.txt" --upgrade --quiet

    log "Starting the agent..."
    systemctl daemon-reload
    systemctl start "$SERVICE_NAME"
    wait_until_running
    trap - ERR INT TERM HUP
    # Renamed first: a delete cut short must leave a .partial (discarded), never a half-deleted backup.
    mv "$BACKUP_DIR" "${BACKUP_DIR}.partial"
    rm -rf "${BACKUP_DIR}.partial" "$AGENT_DIR/.pending-upgrade.sh"

    log "Upgrade complete: $CURRENT_VERSION -> $version"
    log "Logs: journalctl -u $SERVICE_NAME -f"
}

# One line: bash parses all of it before running main, so it never reads this file again afterwards.
main "$@"; exit $?
