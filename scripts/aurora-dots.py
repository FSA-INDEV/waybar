#!/usr/bin/env python3
"""
Aurora Dots + Live PipeWire Braille Visualizer for Waybar
─────────────────────────────────────────────────────────
Miniature 10x4 LED dot-matrix in 5 Unicode Braille cells colored with
your Hyprland Aurora palette (Emerald → Teal → Cyan → Indigo → Violet).

Features:
  • Automatically reacts to live system audio (@DEFAULT_MONITOR@ via PipeWire/parec)
    rendering a 10-band logarithmic FFT spectrum equalizer (~15 FPS, <0.5% CPU)
  • Smoothly melts back into your chill Aurora Braille dot-grid animation when silent
  • Dual-monitor Leader/Follower lock: only ONE parec + FFT runs across all screens;
    other Waybar bars read the synchronized 10-band frame from /tmp (tmpfs)
  • Kernel PR_SET_PDEATHSIG guarantees zero orphaned parec processes on Waybar reload
  • Left-click (--next): cycle modes (Wave / Grid / Pulse / Orbit / Symmetric Mirror EQ)
  • Right-click (--toggle): pause / resume (stops audio capture completely while paused)
"""

import argparse
import ctypes
import fcntl
import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

UID = os.getuid()
STATE_FILE = Path(f"/tmp/waybar-aurora-dots-{UID}.json")
LOCK_FILE = Path(f"/tmp/waybar-aurora-audio-{UID}.lock")
BARS_FILE = Path(f"/tmp/waybar-aurora-bars-{UID}.json")

IDLE_FPS_INTERVAL = 0.18   # ~5.5 FPS when silent
AUDIO_FPS_INTERVAL = 0.065 # ~15.4 FPS when audio is playing

# Audio capture parameters (16 kHz mono s16le -> 1024 samples = 64ms per FFT)
SAMPLE_RATE = 16000
CHUNK_SAMPLES = 1024
CHUNK_BYTES = CHUNK_SAMPLES * 2
SILENCE_RMS = 0.0022
SILENCE_HOLD_SEC = 1.4

# 5-cell Aurora palette matching Hyprland borders
AURORA = [
    "#34d399",  # emerald-400
    "#2dd4bf",  # teal-400
    "#22d3ee",  # cyan-400
    "#818cf8",  # indigo-400
    "#a78bfa",  # violet-400
]

# Unicode Braille bit layout per cell (2 cols x 4 rows)
BRAILLE_BITS = (
    (0x01, 0x08),
    (0x02, 0x10),
    (0x04, 0x20),
    (0x40, 0x80),
)

MODES = [
    ("wave", "Aurora Wave", "spectrum"),
    ("constellation", "Twinkling Grid", "spectrum"),
    ("pulse", "Pulse Diamond", "mirror"),
    ("orbit", "Braille Orbit", "spectrum"),
    ("wave_mirror", "Symmetric EQ", "mirror"),
]

ORBIT_SEQ = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

_reload_requested = False


def _handle_sigusr1(_signum, _frame):
    global _reload_requested
    _reload_requested = True


def _set_pdeathsig() -> None:
    """Ensure kernel kills child parec immediately if parent exits for any reason."""
    try:
        libc = ctypes.CDLL("libc.so.6")
        PR_SET_PDEATHSIG = 1
        libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM)
    except Exception:
        pass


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


# ─────────────────────────────────────────────────────────────────────────────
# SHARED AUDIO CAPTURE & 10-BAND FFT LEADER
# ─────────────────────────────────────────────────────────────────────────────


class AudioLeader:
    """
    Single-leader PipeWire audio analyzer.
    Only the process holding LOCK_FILE runs parec + numpy FFT;
    all Waybar instances read the synchronized 10-band levels from BARS_FILE.
    """

    def __init__(self) -> None:
        self._lock_fd = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._latest = {"ts": 0.0, "active": False, "bars": [0] * 10}
        self._data_lock = threading.Lock()

    @property
    def is_leader(self) -> bool:
        return self._lock_fd is not None

    def try_become_leader(self) -> bool:
        if self._lock_fd is not None:
            return True
        try:
            fd = open(LOCK_FILE, "w")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_fd = fd
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._capture_loop, daemon=True)
            self._thread.start()
            return True
        except BlockingIOError:
            try:
                fd.close()
            except Exception:
                pass
            return False
        except Exception:
            return False

    def stop(self) -> None:
        self._stop_event.set()
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=0.5)
            self._thread = None
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                self._lock_fd.close()
            except Exception:
                pass
            self._lock_fd = None

    def read_frame(self) -> dict:
        if self.is_leader:
            with self._data_lock:
                return dict(self._latest)
        try:
            data = json.loads(BARS_FILE.read_text(encoding="utf-8"))
            if time.monotonic() - float(data.get("ts", 0)) < 0.45:
                return data
        except Exception:
            pass
        return {"ts": 0.0, "active": False, "bars": [0] * 10}

    def _publish(self, active: bool, bars: list[int]) -> None:
        frame = {"ts": time.monotonic(), "active": active, "bars": bars}
        with self._data_lock:
            self._latest = frame
        try:
            tmp = BARS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(frame), encoding="utf-8")
            os.replace(tmp, BARS_FILE)
        except Exception:
            pass

    def _capture_loop(self) -> None:
        import numpy as np

        window = np.hanning(CHUNK_SAMPLES).astype(np.float32)
        freqs = np.fft.rfftfreq(CHUNK_SAMPLES, 1.0 / SAMPLE_RATE)

        # 10 logarithmically spaced frequency bands from 55 Hz to 7000 Hz
        edges = np.geomspace(55.0, 7000.0, 11)
        band_slices: list[tuple[int, int]] = []
        for i in range(10):
            lo = int(np.searchsorted(freqs, edges[i]))
            hi = int(np.searchsorted(freqs, edges[i + 1]))
            if hi <= lo:
                hi = lo + 1
            band_slices.append((lo, min(hi, len(freqs))))

        # Gentle high-frequency tilt compensation so vocals & hi-hats dance evenly with bass
        tilt = np.linspace(0.85, 2.35, 10, dtype=np.float32)

        smoothed = np.zeros(10, dtype=np.float32)
        agc_peak = 0.08
        last_sound_ts = 0.0

        while not self._stop_event.is_set():
            try:
                proc = subprocess.Popen(
                    [
                        "parec",
                        "--format=s16le",
                        f"--rate={SAMPLE_RATE}",
                        "--channels=1",
                        "--latency-msec=40",
                        "--device=@DEFAULT_MONITOR@",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    preexec_fn=_set_pdeathsig,
                )
                self._proc = proc
                stdout = proc.stdout
                if stdout is None:
                    time.sleep(1.0)
                    continue

                while not self._stop_event.is_set():
                    raw = stdout.read(CHUNK_BYTES)
                    if not raw or len(raw) < CHUNK_BYTES:
                        break

                    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                    rms = float(np.sqrt(np.mean(samples * samples)))
                    now = time.monotonic()

                    if rms > SILENCE_RMS:
                        last_sound_ts = now

                    active = (now - last_sound_ts) < SILENCE_HOLD_SEC

                    if active:
                        spec = np.abs(np.fft.rfft(samples * window))
                        raw_bands = np.empty(10, dtype=np.float32)
                        for i, (lo, hi) in enumerate(band_slices):
                            seg = spec[lo:hi]
                            raw_bands[i] = float(np.sqrt(np.mean(seg * seg))) if len(seg) else 0.0

                        # Perceptual log compression + treble tilt
                        levels = np.log1p(raw_bands * 1.45) * tilt
                        frame_max = float(np.max(levels))

                        # Smooth auto-gain control (AGC)
                        if frame_max > agc_peak:
                            agc_peak = agc_peak * 0.65 + frame_max * 0.35
                        else:
                            agc_peak = max(0.08, agc_peak * 0.985)

                        norm = np.clip(levels / max(agc_peak, 0.08), 0.0, 1.0)

                        # Snappy attack, smooth gravity decay
                        for i in range(10):
                            if norm[i] > smoothed[i]:
                                smoothed[i] = smoothed[i] * 0.28 + norm[i] * 0.72
                            else:
                                smoothed[i] = smoothed[i] * 0.60 + norm[i] * 0.40

                        # Map 0..1 -> 0..4 vertical Braille dot heights
                        bars = [min(4, max(0, int(round(v * 4.15)))) for v in smoothed]
                        # Ensure gentle visible floor during active playback
                        if rms > SILENCE_RMS and max(bars) == 0:
                            bars[4] = 1
                            bars[5] = 1
                        self._publish(True, bars)
                    else:
                        if np.any(smoothed > 0.01):
                            smoothed *= 0.45
                            bars = [min(4, int(round(v * 4.0))) for v in smoothed]
                            self._publish(False, bars)
                        else:
                            self._publish(False, [0] * 10)
            except Exception:
                self._publish(False, [0] * 10)
            finally:
                if self._proc is not None:
                    try:
                        self._proc.terminate()
                        self._proc.wait(timeout=0.3)
                    except Exception:
                        try:
                            self._proc.kill()
                        except Exception:
                            pass
                    self._proc = None

            if not self._stop_event.is_set():
                time.sleep(1.0)


# ─────────────────────────────────────────────────────────────────────────────
# BRAILLE DOT-GRID RENDERERS
# ─────────────────────────────────────────────────────────────────────────────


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


def frame_audio_bars(bars: list[int], style: str, t: int) -> str:
    """Render 10 frequency bar heights (0..4) into a 10x4 Braille equalizer."""
    if style == "mirror":
        # Symmetric center-out equalizer: bass in center, highs radiating outward
        half = [bars[0], bars[1], bars[3], bars[5], bars[7]]
        ordered = list(reversed(half)) + half
    else:
        ordered = bars

    grid = [[False] * 10 for _ in range(4)]
    for x in range(10):
        h = max(0, min(4, int(ordered[x])))
        for row in range(4 - h, 4):
            grid[row][x] = True

    cells = render_grid_to_braille(grid)
    # Slow Aurora drift while dancing to audio
    return colorize_cells(cells, (t // 14) % len(AURORA))


def frame_wave(t: int) -> str:
    """Silky dual-harmonic aurora wave across the 10x4 dot grid."""
    grid = [[False] * 10 for _ in range(4)]
    phase = t * 0.42
    for x in range(10):
        y_float = 1.5 + 1.35 * math.sin(phase + x * 0.62)
        y = max(0, min(3, round(y_float)))
        grid[y][x] = True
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
            freq = 0.23 + ((r * 7 + x * 13) % 11) * 0.035
            offset = r * 3.1 + x * 1.7
            if math.sin(t * freq + offset) > 0.62:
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


IDLE_RENDERERS = {
    "wave": frame_wave,
    "wave_mirror": frame_wave,
    "constellation": frame_constellation,
    "pulse": frame_pulse,
    "orbit": frame_orbit,
}


def emit(text: str, mode_label: str, audio_active: bool, paused: bool) -> None:
    if paused:
        status = "Paused"
        css_class = "paused"
    elif audio_active:
        status = f"Live Audio · {mode_label}"
        css_class = "audio"
    else:
        status = f"Idle · {mode_label}"
        css_class = "active"

    tooltip = (
        f"<b>Aurora Visualizer</b> · {status}\n"
        "<span color='#a1a1aa' size='small'>Left-click: Switch style · Right-click: Pause</span>"
    )
    sys.stdout.write(json.dumps({"text": text, "tooltip": tooltip, "class": css_class}) + "\n")
    sys.stdout.flush()


def run_daemon() -> None:
    global _reload_requested
    audio = AudioLeader()

    def _shutdown(*_):
        audio.stop()
        sys.exit(0)

    signal.signal(signal.SIGUSR1, _handle_sigusr1)
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    state = load_state()
    if not state["paused"]:
        audio.try_become_leader()

    t = 0
    leader_check_counter = 0

    try:
        while True:
            if _reload_requested:
                _reload_requested = False
                state = load_state()
                if state["paused"]:
                    audio.stop()
                else:
                    audio.try_become_leader()

            mode_key, mode_label, eq_style = MODES[state["mode"]]
            paused = state["paused"]

            if paused:
                emit(colorize_cells(list("⠀⠂⠄⠂⠀"), 0, dim=True), mode_label, False, True)
                while not _reload_requested:
                    time.sleep(0.5)
                continue

            # Periodically try to claim leadership if the previous leader exited
            leader_check_counter += 1
            if not audio.is_leader and leader_check_counter >= 20:
                leader_check_counter = 0
                audio.try_become_leader()

            audio_frame = audio.read_frame()
            if audio_frame.get("active"):
                bars = audio_frame.get("bars") or [0] * 10
                emit(frame_audio_bars(bars, eq_style, t), mode_label, True, False)
                t += 1
                time.sleep(AUDIO_FPS_INTERVAL)
            else:
                renderer = IDLE_RENDERERS[mode_key]
                emit(renderer(t), mode_label, False, False)
                t += 1
                time.sleep(IDLE_FPS_INTERVAL)
    except (BrokenPipeError, KeyboardInterrupt, SystemExit):
        pass
    finally:
        audio.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="Aurora Braille Dot-Grid & Audio Visualizer for Waybar")
    parser.add_argument("--next", action="store_true", help="Switch to the next pattern/EQ style")
    parser.add_argument("--toggle", action="store_true", help="Pause or resume visualizer & audio capture")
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
