#!/usr/bin/env python3
"""
Aurora Dots — Lightweight Braille 10x4 Dot-Grid Animation for Waybar
────────────────────────────────────────────────────────────────────
Single-process streaming JSON generator (~5 FPS, zero fork overhead).
Renders a miniature 10x4 dot matrix in 5 Unicode Braille cells colored
with your Hyprland Aurora palette (Emerald → Cyan → Indigo → Violet).

Interactions (configured in ~/.config/waybar/config):
  • Left-click  (--next):   Cycle animation pattern
  • Right-click (--toggle): Pause / resume animation (0 wakeups while paused)
"""

import argparse
import json
import math
import os
import signal
import sys
import time
from pathlib import Path

STATE_FILE = Path(f"/tmp/waybar-aurora-dots-{os.getuid()}.json")
FPS_INTERVAL = 0.18  # ~5.5 FPS: smooth Braille motion, ~0.0% CPU

# 5-cell Aurora palette matching Hyprland borders
AURORA = [
    "#34d399",  # emerald-400
    "#2dd4bf",  # teal-400
    "#22d3ee",  # cyan-400
    "#818cf8",  # indigo-400
    "#a78bfa",  # violet-400
]

# Unicode Braille bit layout per cell (2 cols x 4 rows)
# col 0 (left):  rows 0..3 -> 0x01, 0x02, 0x04, 0x40
# col 1 (right): rows 0..3 -> 0x08, 0x10, 0x20, 0x80
BRAILLE_BITS = (
    (0x01, 0x08),
    (0x02, 0x10),
    (0x04, 0x20),
    (0x40, 0x80),
)

MODES = [
    ("wave", "Aurora Wave"),
    ("constellation", "Twinkling Grid"),
    ("pulse", "Pulse Diamond"),
    ("orbit", "Braille Orbit"),
]

ORBIT_SEQ = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

_reload_requested = False


def _handle_sigusr1(_signum, _frame):
    global _reload_requested
    _reload_requested = True


def load_state() -> dict:
    if STATE_FILE.is_file():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {
                    "mode": int(data.get("mode", 0)) % len(MODES),
                    "paused": bool(data.get("paused", False)),
                }
        except Exception:
            pass
    return {"mode": 0, "paused": False}


def save_state(state: dict) -> None:
    try:
        STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    except Exception:
        pass


def signal_running_daemons() -> None:
    """Wake all running aurora-dots.py instances (one per monitor) immediately."""
    me = os.getpid()
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == me:
                continue
            try:
                cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
                if b"aurora-dots.py" in cmd and b"--next" not in cmd and b"--toggle" not in cmd:
                    os.kill(pid, signal.SIGUSR1)
            except Exception:
                continue
    except Exception:
        pass


def render_grid_to_braille(grid: list[list[bool]]) -> list[str]:
    """Convert a 4-row x 10-col boolean dot matrix into 5 Braille characters."""
    cells = []
    for cell_idx in range(5):
        mask = 0
        base_x = cell_idx * 2
        for r in range(4):
            if grid[r][base_x]:
                mask |= BRAILLE_BITS[r][0]
            if grid[r][base_x + 1]:
                mask |= BRAILLE_BITS[r][1]
        cells.append(chr(0x2800 + mask))
    return cells


def colorize_cells(cells: list[str], phase_shift: int, dim: bool = False) -> str:
    """Apply smooth Aurora gradient Pango spans across the 5 Braille cells."""
    if dim:
        return f"<span color='#52525b'>{''.join(cells)}</span>"
    parts = []
    n = len(AURORA)
    for i, ch in enumerate(cells):
        color = AURORA[(i + phase_shift) % n]
        parts.append(f"<span color='{color}'>{ch}</span>")
    return "".join(parts)


def frame_wave(t: int) -> str:
    """Silky dual-harmonic aurora wave across the 10x4 dot grid."""
    grid = [[False] * 10 for _ in range(4)]
    phase = t * 0.42
    for x in range(10):
        y_float = 1.5 + 1.35 * math.sin(phase + x * 0.62)
        y = max(0, min(3, round(y_float)))
        grid[y][x] = True
        # Soft trail dot one row below/above near wave crests
        if abs(y_float - y) > 0.25:
            y2 = max(0, min(3, y + (1 if y_float > y else -1)))
            grid[y2][x] = True
    cells = render_grid_to_braille(grid)
    return colorize_cells(cells, (t // 4) % len(AURORA))


def frame_constellation(t: int) -> str:
    """Gentle organic twinkling starfield in the 10x4 dot grid."""
    grid = [[False] * 10 for _ in range(4)]
    for r in range(4):
        for x in range(10):
            # Deterministic smooth per-dot shimmer wave (no random jitter)
            freq = 0.23 + ((r * 7 + x * 13) % 11) * 0.035
            offset = (r * 3.1 + x * 1.7)
            val = math.sin(t * freq + offset)
            if val > 0.62:
                grid[r][x] = True
    cells = render_grid_to_braille(grid)
    return colorize_cells(cells, (t // 6) % len(AURORA))


def frame_pulse(t: int) -> str:
    """Cute breathing diamond ripple radiating from the center of the 10x4 grid."""
    grid = [[False] * 10 for _ in range(4)]
    radius = (t % 12) * 0.55
    cx, cy = 4.5, 1.5
    for r in range(4):
        for x in range(10):
            dist = abs(x - cx) * 0.7 + abs(r - cy) * 1.15
            if abs(dist - radius) < 0.72 or (radius > 4.2 and dist < 0.85):
                grid[r][x] = True
    cells = render_grid_to_braille(grid)
    return colorize_cells(cells, (t // 3) % len(AURORA))


def frame_orbit(t: int) -> str:
    """Wave-shifted Braille spinner trail across 5 cells."""
    seq_len = len(ORBIT_SEQ)
    cells = [ORBIT_SEQ[(t + i * 2) % seq_len] for i in range(5)]
    return colorize_cells(cells, (t // 5) % len(AURORA))


RENDERERS = {
    "wave": frame_wave,
    "constellation": frame_constellation,
    "pulse": frame_pulse,
    "orbit": frame_orbit,
}


def emit(text: str, mode_label: str, paused: bool) -> None:
    status = "Paused" if paused else mode_label
    tooltip = (
        f"<b>Aurora Dots</b> · {status}\n"
        "<span color='#a1a1aa' size='small'>Left-click: Switch pattern · Right-click: Pause</span>"
    )
    payload = {
        "text": text,
        "tooltip": tooltip,
        "class": "paused" if paused else "active",
    }
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def run_daemon() -> None:
    global _reload_requested
    signal.signal(signal.SIGUSR1, _handle_sigusr1)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))

    state = load_state()
    t = 0

    try:
        while True:
            if _reload_requested:
                _reload_requested = False
                state = load_state()

            mode_key, mode_label = MODES[state["mode"]]
            paused = state["paused"]

            if paused:
                # Render a subtle static sleeping dot grid and wait until woken by SIGUSR1
                emit(colorize_cells(list("⠀⠂⠄⠂⠀"), 0, dim=True), mode_label, True)
                while not _reload_requested:
                    time.sleep(0.5)
                continue

            renderer = RENDERERS[mode_key]
            emit(renderer(t), mode_label, False)
            t += 1
            time.sleep(FPS_INTERVAL)
    except (BrokenPipeError, KeyboardInterrupt, SystemExit):
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Aurora Braille Dot-Grid Waybar Module")
    parser.add_argument("--next", action="store_true", help="Switch to the next animation pattern")
    parser.add_argument("--toggle", action="store_true", help="Pause or resume animation")
    args = parser.parse_args()

    if args.next:
        st = load_state()
        st["mode"] = (st["mode"] + 1) % len(MODES)
        st["paused"] = False
        save_state(st)
        signal_running_daemons()
        return

    if args.toggle:
        st = load_state()
        st["paused"] = not st["paused"]
        save_state(st)
        signal_running_daemons()
        return

    run_daemon()


if __name__ == "__main__":
    main()
