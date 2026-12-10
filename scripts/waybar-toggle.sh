#!/usr/bin/env bash
# Waybar Full Stop/Start Toggle — 0% CPU / 0 MB RAM / 0 PipeWire streams when hidden
# Usage:
#   waybar-toggle.sh          -> toggle Waybar stopped <-> running
#   waybar-toggle.sh --reload -> reload running Waybar (SIGUSR2), or start if stopped

set -u

LOCK="/tmp/waybar-toggle-$(id -u).lock"
exec 9>"$LOCK"
flock -n 9 || exit 0

stop_waybar() {
    pkill -TERM -x waybar 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        pgrep -x waybar >/dev/null || break
        sleep 0.08
    done
    # Ensure zero lingering visualizer/audio processes
    pkill -TERM -f "waybar/scripts/aurora-dots.py" 2>/dev/null || true
}

start_waybar() {
    # Close fd 9 in child so waybar never inherits the flock lock!
    nohup waybar </dev/null >/dev/null 2>&1 9>&- &
    disown
}

if [[ "${1:-}" == "--reload" ]]; then
    if pgrep -x waybar >/dev/null; then
        pkill -USR2 -x waybar 2>/dev/null || true
    else
        start_waybar
    fi
    exit 0
fi

if pgrep -x waybar >/dev/null; then
    stop_waybar
else
    start_waybar
fi
