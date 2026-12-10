#!/usr/bin/env python3
"""
Aurora Dots + Native Passive PipeWire Braille Visualizer for Waybar
───────────────────────────────────────────────────────────────────
Miniature 10x4 LED dot-matrix in 5 Unicode Braille cells colored with
your Hyprland Aurora palette (Emerald → Teal → Cyan → Indigo → Violet).

PipeWire & Resource Best Practices:
  • Uses native pw-cat with `node.passive=true` & `stream.capture.sink=true` at
    native 48 kHz: NEVER forces clock/resampler changes, NEVER prevents sinks
    from suspending, and NEVER interferes with WirePlumber HDMI/Headphones routing!
  • When silent (sink suspended), select() idles passively with ~0.0% audio CPU
    and Waybar smoothly returns to the chill Aurora Braille dot-grid animation.
  • Dual-monitor Leader/Follower lock: only ONE pw-cat + FFT runs across all bars.
  • Kernel PR_SET_PDEATHSIG on both aurora-dots.py and pw-cat guarantees zero
    orphaned processes across Waybar reloads or toggles.
  • Left-click (--next): cycle modes  |  Right-click (--toggle): pause / resume
"""

import argparse
import ctypes
import fcntl
import json
import math
import os
import select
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

IDLE_FPS_INTERVAL = 0.18    # ~5.5 FPS when silent
AUDIO_FPS_INTERVAL = 0.065  # ~15.4 FPS when audio is playing

# Native PipeWire 48 kHz mono s16le -> 3072 samples = 64ms per FFT (~15.6 FPS)
SAMPLE_RATE = 48000
CHUNK_SAMPLES = 3072
CHUNK_BYTES = CHUNK_SAMPLES * 2
SILENCE_RMS = 0.0020
SILENCE_HOLD_SEC = 1.2

# 3rd-Dimension Aurora Energy / Depth Ramp (recessed Zinc → Indigo → Cyan → Emerald → luminous Peak)
ENERGY_RAMP = (
    "#3f3f46",  # 0: recessed zinc-700 (near-silent / far depth)
    "#52525b",  # 1: zinc-600
    "#4f46e5",  # 2: deep indigo-600
    "#6366f1",  # 3: indigo-500
    "#818cf8",  # 4: indigo-400
    "#60a5fa",  # 5: sky-indigo bridge
    "#38bdf8",  # 6: sky-400
    "#22d3ee",  # 7: cyan-400
    "#2dd4bf",  # 8: teal-400
    "#34d399",  # 9: emerald-400
    "#6ee7b7",  # 10: bright mint emerald-300
    "#c4b5fd",  # 11: luminous aurora violet-300 (beat crest)
    "#f0abfc",  # 12: bright aurora fuchsia-300 (transient spark)
)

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
    """Ask Linux kernel to send SIGTERM to this process if its parent dies."""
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
# SHARED PASSIVE PIPEWIRE AUDIO CAPTURE & 10-BAND FFT LEADER
# ─────────────────────────────────────────────────────────────────────────────


class AudioLeader:
    """
    Single-leader passive PipeWire audio analyzer.
    Only the process holding LOCK_FILE runs pw-cat + numpy FFT;
    all Waybar instances read the synchronized 10-band levels from BARS_FILE.
    """

    def __init__(self) -> None:
        self._lock_fd = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._latest = {"ts": 0.0, "active": False, "bars": [0] * 10, "energies": [0.0] * 10, "flux": 0.0}
        self._data_lock = threading.Lock()

    @property
    def is_leader(self) -> bool:
        return self._lock_fd is not None

    def try_become_leader(self) -> bool:
        if self._lock_fd is not None:
            return True
        fd = None
        try:
            fd = open(LOCK_FILE, "w")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_fd = fd
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._capture_loop, daemon=True)
            self._thread.start()
            return True
        except BlockingIOError:
            if fd is not None:
                try:
                    fd.close()
                except Exception:
                    pass
            return False
        except Exception:
            if fd is not None:
                try:
                    fd.close()
                except Exception:
                    pass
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
                frame = dict(self._latest)
            if frame.get("active") and (time.monotonic() - float(frame.get("ts", 0)) > 0.6):
                return {"ts": 0.0, "active": False, "bars": [0] * 10, "energies": [0.0] * 10, "flux": 0.0}
            return frame
        try:
            data = json.loads(BARS_FILE.read_text(encoding="utf-8"))
            if time.monotonic() - float(data.get("ts", 0)) < 0.6:
                return data
        except Exception:
            pass
        return {"ts": 0.0, "active": False, "bars": [0] * 10, "energies": [0.0] * 10, "flux": 0.0}

    def _publish(self, active: bool, bars: list[int], energies: list[float] | None = None, flux: float = 0.0) -> None:
        e_list = [round(float(v), 3) for v in (energies if energies is not None else [b / 4.0 for b in bars])]
        frame = {"ts": time.monotonic(), "active": active, "bars": bars, "energies": e_list, "flux": round(float(flux), 3)}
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

        # 10 logarithmically spaced frequency bands from 50 Hz to 10000 Hz
        edges = np.geomspace(50.0, 10000.0, 11)
        band_slices: list[tuple[int, int]] = []
        for i in range(10):
            lo = int(np.searchsorted(freqs, edges[i]))
            hi = int(np.searchsorted(freqs, edges[i + 1]))
            if hi <= lo:
                hi = lo + 1
            band_slices.append((lo, min(hi, len(freqs))))

        # Gentle high-frequency tilt compensation so vocals & hi-hats dance evenly with bass
        tilt = np.linspace(0.85, 2.4, 10, dtype=np.float32)

        smoothed = np.zeros(10, dtype=np.float32)
        prev_norm = np.zeros(10, dtype=np.float32)
        agc_peak = 0.08
        last_sound_ts = 0.0

        pw_cmd = [
            "pw-cat",
            "--record",
            "--raw",
            f"--rate={SAMPLE_RATE}",
            "--channels=1",
            "--format=s16",
            "--latency=50ms",
            "--media-category=Capture",
            "--media-role=Monitor",
            "--properties",
            '{ stream.capture.sink=true node.passive=true node.name="aurora-visualizer" }',
            "-",
        ]

        while not self._stop_event.is_set():
            try:
                proc = subprocess.Popen(
                    pw_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    preexec_fn=_set_pdeathsig,
                )
                self._proc = proc
                stdout = proc.stdout
                if stdout is None:
                    time.sleep(1.0)
                    continue

                fd = stdout.fileno()
                os.set_blocking(fd, False)
                buf = bytearray()

                while not self._stop_event.is_set():
                    ready, _, _ = select.select([fd], [], [], 0.18)
                    now = time.monotonic()

                    if not ready:
                        # Passive PipeWire node produces no data while sink is suspended -> decay cleanly
                        if proc.poll() is not None:
                            break
                        if np.any(smoothed > 0.01):
                            smoothed *= 0.45
                            bars = [min(4, int(round(v * 4.0))) for v in smoothed]
                            self._publish(False, bars, smoothed.tolist(), 0.0)
                        else:
                            self._publish(False, [0] * 10, [0.0] * 10, 0.0)
                        continue

                    try:
                        data = os.read(fd, CHUNK_BYTES)
                    except BlockingIOError:
                        continue
                    if not data:
                        break

                    buf.extend(data)
                    if len(buf) < CHUNK_BYTES:
                        continue

                    # Keep only the most recent chunk to guarantee zero audio lag
                    if len(buf) > CHUNK_BYTES * 2:
                        del buf[:-CHUNK_BYTES]

                    raw = bytes(buf[:CHUNK_BYTES])
                    del buf[:CHUNK_BYTES]

                    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                    rms = float(np.sqrt(np.mean(samples * samples)))

                    if rms > SILENCE_RMS:
                        last_sound_ts = now

                    active = (now - last_sound_ts) < SILENCE_HOLD_SEC

                    if active:
                        spec = np.abs(np.fft.rfft(samples * window))
                        raw_bands = np.empty(10, dtype=np.float32)
                        for i, (lo, hi) in enumerate(band_slices):
                            seg = spec[lo:hi]
                            raw_bands[i] = float(np.sqrt(np.mean(seg * seg))) if len(seg) else 0.0

                        levels = np.log1p(raw_bands * 1.45) * tilt
                        frame_max = float(np.max(levels))

                        if frame_max > agc_peak:
                            agc_peak = agc_peak * 0.65 + frame_max * 0.35
                        else:
                            agc_peak = max(0.08, agc_peak * 0.985)

                        norm = np.clip(levels / max(agc_peak, 0.08), 0.0, 1.0)
                        # Spectral flux (positive onset burst) drives 3rd-dimension beat spark
                        flux = float(np.clip(np.mean(np.maximum(0.0, norm - prev_norm)) * 2.4, 0.0, 1.0))
                        prev_norm = norm.copy()

                        for i in range(10):
                            if norm[i] > smoothed[i]:
                                smoothed[i] = smoothed[i] * 0.28 + norm[i] * 0.72
                            else:
                                smoothed[i] = smoothed[i] * 0.60 + norm[i] * 0.40

                        bars = [min(4, max(0, int(round(v * 4.15)))) for v in smoothed]
                        if rms > SILENCE_RMS and max(bars) == 0:
                            bars[4] = 1
                            bars[5] = 1
                        self._publish(True, bars, smoothed.tolist(), flux)
                    else:
                        prev_norm.fill(0.0)
                        if np.any(smoothed > 0.01):
                            smoothed *= 0.45
                            bars = [min(4, int(round(v * 4.0))) for v in smoothed]
                            self._publish(False, bars, smoothed.tolist(), 0.0)
                        else:
                            self._publish(False, [0] * 10, [0.0] * 10, 0.0)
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


def energy_color(z: float) -> str:
    """Map normalized 3rd-dimension depth/energy z in [0.0, 1.0] to the Aurora ramp."""
    clamped = max(0.0, min(1.0, z))
    idx = int(round(clamped * (len(ENERGY_RAMP) - 1)))
    return ENERGY_RAMP[idx]


def colorize_by_depth(cells: list[str], depths: list[float], dim: bool = False) -> str:
    """Color each Braille cell independently by its 3rd-dimension Z depth/energy value."""
    if dim:
        return f"<span color='#52525b'>{''.join(cells)}</span>"
    return "".join(f"<span color='{energy_color(depths[i])}'>{ch}</span>" for i, ch in enumerate(cells))


def frame_audio_bars(bars: list[int], energies: list[float], flux: float, style: str) -> str:
    """
    Render true 3D Braille audio spectrum:
      X-axis = 10 frequency bands
      Y-axis = vertical Braille dot height (0..4)
      Z-axis (Color) = per-cell intensity + transient beat flux (Zinc → Indigo → Cyan → Emerald → Spark)
    """
    if len(energies) != 10:
        energies = [b / 4.0 for b in bars]

    if style == "mirror":
        half_b = [bars[0], bars[1], bars[3], bars[5], bars[7]]
        half_e = [energies[0], energies[1], energies[3], energies[5], energies[7]]
        ordered_b = list(reversed(half_b)) + half_b
        ordered_e = list(reversed(half_e)) + half_e
    else:
        ordered_b = bars
        ordered_e = energies

    grid = [[False] * 10 for _ in range(4)]
    for x in range(10):
        h = max(0, min(4, int(ordered_b[x])))
        for row in range(4 - h, 4):
            grid[row][x] = True

    cells = render_grid_to_braille(grid)

    # Compute Z-depth per cell from its two bands' energy + subtle transient beat boost
    depths = []
    for cell_idx in range(5):
        e_left = float(ordered_e[cell_idx * 2])
        e_right = float(ordered_e[cell_idx * 2 + 1])
        cell_e = max(e_left, e_right) * 0.65 + ((e_left + e_right) * 0.5) * 0.35
        # Transient beat sparks push already-active cells into bright mint/aurora crests
        z = min(1.0, cell_e * 0.88 + (flux * 0.28 if cell_e > 0.35 else 0.0))
        depths.append(z)

    return colorize_by_depth(cells, depths)


def frame_wave(t: int) -> str:
    """3D undulating Aurora wave: crests glow Emerald/Cyan, troughs recede into deep Indigo/Zinc."""
    grid = [[False] * 10 for _ in range(4)]
    phase = t * 0.38
    z_cols = [0.0] * 10
    for x in range(10):
        y_float = 1.5 + 1.35 * math.sin(phase + x * 0.62)
        y = max(0, min(3, round(y_float)))
        grid[y][x] = True
        if abs(y_float - y) > 0.25:
            y2 = max(0, min(3, y + (1 if y_float > y else -1)))
            grid[y2][x] = True
        # Independent Z-axis depth wave (higher crest + slower counter-wave -> organic 3D roll)
        z_wave = 0.5 + 0.5 * math.sin(phase * 0.72 - x * 0.48)
        height_factor = (3.0 - y_float) / 3.0
        z_cols[x] = 0.15 + 0.72 * (0.55 * z_wave + 0.45 * height_factor)

    cells = render_grid_to_braille(grid)
    depths = [(z_cols[i * 2] + z_cols[i * 2 + 1]) * 0.5 for i in range(5)]
    return colorize_by_depth(cells, depths)


def frame_constellation(t: int) -> str:
    """3D starfield: dim far stars glow Zinc/Indigo, bright foreground stars flare Cyan/Emerald."""
    grid = [[False] * 10 for _ in range(4)]
    cell_lum = [0.0] * 5
    for r in range(4):
        for x in range(10):
            freq = 0.22 + ((r * 7 + x * 13) % 11) * 0.032
            offset = r * 3.1 + x * 1.7
            val = math.sin(t * freq + offset)
            if val > 0.56:
                grid[r][x] = True
                # Luminosity of this star (0..1) raises its cell's Z brightness
                lum = (val - 0.56) / 0.44
                ci = x // 2
                if lum > cell_lum[ci]:
                    cell_lum[ci] = lum
    cells = render_grid_to_braille(grid)
    depths = [0.12 + 0.78 * lum for lum in cell_lum]
    return colorize_by_depth(cells, depths)


def frame_pulse(t: int) -> str:
    """3D center shockwave: bright Emerald/Mint wavefront fading into deep Indigo behind it."""
    grid = [[False] * 10 for _ in range(4)]
    radius = (t % 14) * 0.48
    cx, cy = 4.5, 1.5
    cell_z = [0.10] * 5
    for r in range(4):
        for x in range(10):
            dist = abs(x - cx) * 0.7 + abs(r - cy) * 1.15
            delta = abs(dist - radius)
            if delta < 0.72 or (radius > 4.6 and dist < 0.85):
                grid[r][x] = True
                # Wavefront intensity peaks right on the expanding ring
                ring_z = max(0.0, 1.0 - delta / 0.78) * max(0.35, 1.0 - radius / 7.5)
                ci = x // 2
                z_val = 0.20 + 0.76 * ring_z
                if z_val > cell_z[ci]:
                    cell_z[ci] = z_val
    cells = render_grid_to_braille(grid)
    return colorize_by_depth(cells, cell_z)


def frame_orbit(t: int) -> str:
    """3D comet-tail orbit: bright leading head fading smoothly through Cyan → Indigo → Zinc."""
    seq_len = len(ORBIT_SEQ)
    cells = [ORBIT_SEQ[(t + i * 2) % seq_len] for i in range(5)]
    # Smooth traveling depth focus across the 5 cells
    head = (t * 0.35) % 5.0
    depths = []
    for i in range(5):
        # Circular distance from bright head
        d = min(abs(i - head), 5.0 - abs(i - head))
        z = max(0.12, 0.88 - d * 0.32)
        depths.append(z)
    return colorize_by_depth(cells, depths)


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

    # Tie daemon lifetime directly to parent Waybar process
    initial_ppid = os.getppid()
    _set_pdeathsig()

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
            # Exit immediately if parent Waybar died (reparented to systemd --user or PID 1)
            if os.getppid() != initial_ppid:
                break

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
                emit(colorize_by_depth(list("⠀⠂⠄⠂⠀"), [0.0] * 5, dim=True), mode_label, False, True)
                while not _reload_requested and os.getppid() == initial_ppid:
                    time.sleep(0.5)
                continue

            leader_check_counter += 1
            if not audio.is_leader and leader_check_counter >= 15:
                leader_check_counter = 0
                audio.try_become_leader()

            audio_frame = audio.read_frame()
            if audio_frame.get("active"):
                bars = audio_frame.get("bars") or [0] * 10
                energies = audio_frame.get("energies") or [b / 4.0 for b in bars]
                flux = float(audio_frame.get("flux", 0.0) or 0.0)
                emit(frame_audio_bars(bars, energies, flux, eq_style), mode_label, True, False)
                t += 1
                time.sleep(AUDIO_FPS_INTERVAL)
            else:
                renderer = IDLE_RENDERERS[mode_key]
                emit(renderer(t), mode_label, False, False)
                t += 1
                time.sleep(IDLE_FPS_INTERVAL)
    except (BrokenPipeError, OSError, KeyboardInterrupt, SystemExit):
        pass
    finally:
        audio.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="Aurora Braille Dot-Grid & Passive PipeWire Visualizer")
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
