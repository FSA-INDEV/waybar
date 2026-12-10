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
import socket
import subprocess
import sys
import threading
import time
from collections import Counter, deque
from pathlib import Path

UID = os.getuid()
STATE_FILE = Path(f"/tmp/waybar-aurora-dots-{UID}.json")
LOCK_FILE = Path(f"/tmp/waybar-aurora-audio-{UID}.lock")
BARS_FILE = Path(f"/tmp/waybar-aurora-bars-{UID}.json")

CELLS = 8                   # 8 Unicode Braille characters = 16x4 LED dot-matrix resolution
BANDS = CELLS * 2           # 16 real logarithmic frequency bands (2 columns per Braille cell)

IDLE_FPS_INTERVAL = 0.18    # ~5.5 FPS when silent
AUDIO_FPS_INTERVAL = 0.065  # ~15.4 FPS when audio is playing

# Native PipeWire 48 kHz mono s16le -> 3072 samples (64ms) zero-padded to 8192-pt FFT (5.86 Hz/bin)
SAMPLE_RATE = 48000
CHUNK_SAMPLES = 3072
CHUNK_BYTES = CHUNK_SAMPLES * 2
FFT_SIZE = 8192
RAW_NOISE_FLOOR = 0.00008   # Raw 16-bit digital floor before soft-volume compensation
SILENCE_RMS = 0.0035        # Normalized pre-volume RMS threshold
SILENCE_HOLD_SEC = 1.2
VOL_POLL_INTERVAL = 0.6     # Poll PipeWire softVolumes every 0.6s ONLY during active audio
SINK_ID_REFRESH_SEC = 3.5   # Refresh default sink ID periodically for HDMI/Headphone/BT switches

# Real-time Log-HPS musical pitch detection (C2 = 65.4 Hz .. D6 = 1174.7 Hz)
PITCH_MIN_HZ = 65.0
PITCH_MAX_HZ = 1200.0
PITCH_CONF_THRESHOLD = 3.2
PITCH_HOLD_SEC = 0.65
NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")

# Hover-gated 4-register polyphonic instrument/frequency breakdown
# (key, label, range_tag, min_hz, max_hz, accent_color, conf_threshold)
REGISTERS = (
    ("bass",   "Bass  ", " 55–220 Hz",  55.0,   220.0,  "#818cf8", 2.8),
    ("mid_lo", "Mid-Lo", "220–520 Hz",  220.0,  520.0,  "#22d3ee", 2.8),
    ("lead",   "Lead  ", "520–1.2kHz",  520.0,  1200.0, "#34d399", 2.8),
    ("high",   "High  ", "1.2–4.2kHz",  1200.0, 4200.0, "#c4b5fd", 2.6),
)
HOVER_POLL_INTERVAL = 0.20  # Direct Hyprland Unix socket cursorpos (~0.037ms, 0 forks)
HOVER_HOLD_SEC = 0.70       # Grace window so tooltip stays smooth while cursor hovers
HOVER_ZONE_W = 280          # Top-left Waybar visualizer zone width (px)
HOVER_ZONE_H = 54           # Top Waybar height + margin (px)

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


class HyprHoverDetector:
    """
    Ultra-fast (~0.037ms) direct Hyprland IPC Unix socket hover detector.
    Gates per-register multi-band pitch analysis so it ONLY runs while the cursor
    is hovering over the top-left Waybar visualizer zone on any active monitor.
    """

    def __init__(self) -> None:
        sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        xdg = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{UID}")
        self._sock_path = f"{xdg}/hypr/{sig}/.socket.sock" if sig else ""
        self._monitors: list[tuple[int, int]] = [(0, 0)]
        self._last_mon_ts: float = 0.0
        self._last_pos_ts: float = 0.0
        self._last_hover_ts: float = 0.0
        self.hovering: bool = False

    def _ipc_query(self, cmd: bytes, recv_size: int = 256) -> str:
        if not self._sock_path:
            return ""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.05)
                s.connect(self._sock_path)
                s.sendall(cmd)
                chunks = []
                while True:
                    data = s.recv(recv_size)
                    if not data:
                        break
                    chunks.append(data)
                    if len(data) < recv_size:
                        break
                return b"".join(chunks).decode("utf-8", errors="ignore")
        except Exception:
            return ""

    def _refresh_monitors(self, now: float) -> None:
        self._last_mon_ts = now
        raw = self._ipc_query(b"j/monitors", recv_size=4096)
        if not raw:
            return
        try:
            data = json.loads(raw)
            if isinstance(data, list) and data:
                self._monitors = [(int(m.get("x", 0)), int(m.get("y", 0))) for m in data if not m.get("disabled")]
        except Exception:
            pass

    def is_hovering(self, now: float) -> bool:
        if not self._sock_path:
            return False
        if (now - self._last_mon_ts) >= 5.0:
            self._refresh_monitors(now)
        if (now - self._last_pos_ts) >= HOVER_POLL_INTERVAL:
            self._last_pos_ts = now
            raw = self._ipc_query(b"cursorpos", recv_size=64).strip()
            if "," in raw:
                try:
                    cx_s, cy_s = raw.split(",", 1)
                    cx, cy = int(cx_s.strip()), int(cy_s.strip())
                    in_zone = any(
                        mx <= cx <= mx + HOVER_ZONE_W and my <= cy <= my + HOVER_ZONE_H
                        for mx, my in self._monitors
                    )
                    if in_zone:
                        self._last_hover_ts = now
                except ValueError:
                    pass
        self.hovering = (now - self._last_hover_ts) <= HOVER_HOLD_SEC
        return self.hovering


class SinkVolumeTracker:
    """
    Reads the active PipeWire sink's exact linear `softVolumes` and `mute` state.
    Why `softVolumes` instead of `wpctl get-volume`?
      • Hardware-mixer sinks (e.g. Headphones/ALC3204) keep softVolumes ≈ 0.94..1.0
        and attenuate in hardware — dividing by UI volume would massively over-amplify!
      • Software-mixer sinks (e.g. HDMI, TVs, Bluetooth) scale PCM by softVolumes
        (cubic volume^3, e.g. 0.064 at 40%) — dividing by softVolumes restores exact
        0 dB pre-volume studio levels regardless of playback volume!
    Only polls while audio is actively arriving (0 subprocesses while silent).
    """

    def __init__(self) -> None:
        self._sink_id: str = ""
        self._last_id_ts: float = 0.0
        self._last_vol_ts: float = 0.0
        self.soft_gain: float = 1.0
        self.muted: bool = False

    def _refresh_sink_id(self, now: float) -> None:
        self._last_id_ts = now
        try:
            out = subprocess.check_output(
                ["wpctl", "inspect", "@DEFAULT_AUDIO_SINK@"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.0,
            )
            first_line = out.splitlines()[0] if out else ""
            # Format: "id 95, type PipeWire:Interface:Node"
            if first_line.startswith("id "):
                self._sink_id = first_line.split(",")[0].split()[1].strip()
        except Exception:
            pass

    def poll(self, now: float) -> tuple[float, bool]:
        if not self._sink_id or (now - self._last_id_ts) >= SINK_ID_REFRESH_SEC:
            self._refresh_sink_id(now)

        if self._sink_id and (now - self._last_vol_ts) >= VOL_POLL_INTERVAL:
            self._last_vol_ts = now
            try:
                out = subprocess.check_output(
                    ["pw-dump", self._sink_id],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=1.0,
                )
                nodes = json.loads(out)
                if nodes and isinstance(nodes, list):
                    props_list = (nodes[0].get("info") or {}).get("params", {}).get("Props") or []
                    if props_list and isinstance(props_list[0], dict):
                        p = props_list[0]
                        mute = bool(p.get("mute", False))
                        ch_vols = p.get("channelVolumes") or []
                        if ch_vols and max(float(v) for v in ch_vols) < 1e-6:
                            mute = True
                        soft_vols = p.get("softVolumes") or []
                        if soft_vols:
                            avg_soft = sum(float(v) for v in soft_vols) / len(soft_vols)
                            # Clamp to [0.004, 1.5] so extreme attenuation never amplifies noise
                            self.soft_gain = max(0.004, min(1.5, avg_soft))
                        else:
                            self.soft_gain = 1.0
                        self.muted = mute
                else:
                    # Sink ID may have changed (e.g. HDMI/Headphones hot-switch)
                    self._sink_id = ""
            except Exception:
                self._sink_id = ""

        return (self.soft_gain, self.muted)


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
        self._latest = {
            "ts": 0.0,
            "active": False,
            "bars": [0] * BANDS,
            "energies": [0.0] * BANDS,
            "flux": 0.0,
            "note": "",
            "hz": 0.0,
            "registers": [],
        }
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
        empty = {
            "ts": 0.0,
            "active": False,
            "bars": [0] * BANDS,
            "energies": [0.0] * BANDS,
            "flux": 0.0,
            "note": "",
            "hz": 0.0,
            "registers": [],
        }
        if self.is_leader:
            with self._data_lock:
                frame = dict(self._latest)
            if frame.get("active") and (time.monotonic() - float(frame.get("ts", 0)) > 0.6):
                return empty
            return frame
        try:
            data = json.loads(BARS_FILE.read_text(encoding="utf-8"))
            if time.monotonic() - float(data.get("ts", 0)) < 0.6:
                return data
        except Exception:
            pass
        return empty

    def _publish(
        self,
        active: bool,
        bars: list[int],
        energies: list[float] | None = None,
        flux: float = 0.0,
        note: str = "",
        hz: float = 0.0,
        registers: list[dict] | None = None,
    ) -> None:
        e_list = [round(float(v), 3) for v in (energies if energies is not None else [b / 4.0 for b in bars])]
        frame = {
            "ts": time.monotonic(),
            "active": active,
            "bars": bars,
            "energies": e_list,
            "flux": round(float(flux), 3),
            "note": note,
            "hz": round(float(hz), 1),
            "registers": registers or [],
        }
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
        freqs = np.fft.rfftfreq(FFT_SIZE, 1.0 / SAMPLE_RATE)

        # Precompute Log-HPS pitch indices (65 Hz .. 1200 Hz, 3 harmonics)
        hps_lo = max(1, int(PITCH_MIN_HZ * FFT_SIZE / SAMPLE_RATE))
        hps_hi = min(len(freqs) // 3, int(PITCH_MAX_HZ * FFT_SIZE / SAMPLE_RATE))
        hps_idx = np.arange(hps_lo, hps_hi)
        hps_idx2 = hps_idx * 2
        hps_idx3 = hps_idx * 3

        # 16 logarithmically spaced frequency bands from 45 Hz to 12000 Hz
        edges = np.geomspace(45.0, 12000.0, BANDS + 1)
        band_slices: list[tuple[int, int]] = []
        for i in range(BANDS):
            lo = int(np.searchsorted(freqs, edges[i]))
            hi = int(np.searchsorted(freqs, edges[i + 1]))
            if hi <= lo:
                hi = lo + 1
            band_slices.append((lo, min(hi, len(freqs))))

        # Gentle high-frequency tilt compensation so vocals & hi-hats dance evenly with bass
        tilt = np.linspace(0.85, 2.55, BANDS, dtype=np.float32)

        smoothed = np.zeros(BANDS, dtype=np.float32)
        prev_norm = np.zeros(BANDS, dtype=np.float32)
        agc_peak = 0.12
        last_sound_ts = 0.0
        vol_tracker = SinkVolumeTracker()
        smooth_gain = 1.0

        # Precompute per-register Log-HPS indices (only executed while hovering over visualizer)
        reg_specs = []
        for r_key, r_label, r_tag, r_lo_hz, r_hi_hz, r_color, r_conf in REGISTERS:
            r_lo = max(1, int(r_lo_hz * FFT_SIZE / SAMPLE_RATE))
            r_hi = min(len(freqs) // 3, int(r_hi_hz * FFT_SIZE / SAMPLE_RATE))
            r_idx = np.arange(r_lo, max(r_lo + 1, r_hi))
            reg_specs.append({
                "key": r_key,
                "label": r_label,
                "tag": r_tag,
                "color": r_color,
                "conf": r_conf,
                "lo": r_lo,
                "hi": r_hi,
                "idx": r_idx,
                "idx2": r_idx * 2,
                "idx3": r_idx * 3,
                "ring": deque(maxlen=5),
                "note": "",
                "hz": 0.0,
                "energy": 0.0,
                "last_ts": 0.0,
            })

        hover_detector = HyprHoverDetector()
        hover_frame_tick = 0
        cached_registers: list[dict] = []

        # Anti-flicker pitch history & hysteresis: stores (midi, hz) pairs
        pitch_ring: deque[tuple[int, float]] = deque(maxlen=5)
        stable_note = ""
        stable_hz = 0.0
        last_pitch_ts = 0.0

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
                            self._publish(False, [0] * BANDS, [0.0] * BANDS, 0.0)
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
                    raw_rms = float(np.sqrt(np.mean(samples * samples)))

                    # Poll exact PipeWire linear softVolumes & mute (only while stream delivers audio)
                    soft_gain, is_muted = vol_tracker.poll(now)
                    smooth_gain = smooth_gain * 0.55 + soft_gain * 0.45

                    if is_muted or raw_rms <= RAW_NOISE_FLOOR:
                        rms = 0.0
                    else:
                        # Compensate PipeWire software volume back to true pre-volume 0 dB scale
                        samples = np.clip(samples / max(smooth_gain, 0.004), -1.0, 1.0)
                        rms = float(np.sqrt(np.mean(samples * samples)))

                    if rms > SILENCE_RMS:
                        last_sound_ts = now

                    active = (not is_muted) and ((now - last_sound_ts) < SILENCE_HOLD_SEC)

                    if active:
                        spec = np.abs(np.fft.rfft(samples * window, n=FFT_SIZE))

                        # ── Real-time Musical Pitch (Log-HPS + Parabolic Interpolation) ──
                        log_spec = np.log(spec + 1e-9)
                        hps = log_spec[hps_idx] + 0.7 * log_spec[hps_idx2] + 0.45 * log_spec[hps_idx3]
                        best_rel = int(np.argmax(hps))
                        conf = float(hps[best_rel]) - float(np.median(hps))
                        if conf >= PITCH_CONF_THRESHOLD:
                            delta = 0.0
                            if 0 < best_rel < len(hps) - 1:
                                y0, y1, y2 = float(hps[best_rel - 1]), float(hps[best_rel]), float(hps[best_rel + 1])
                                denom = y0 - 2.0 * y1 + y2
                                if abs(denom) > 1e-9:
                                    delta = max(-0.5, min(0.5, 0.5 * (y0 - y2) / denom))
                            f0 = (hps_lo + best_rel + delta) * SAMPLE_RATE / FFT_SIZE
                            if PITCH_MIN_HZ <= f0 <= PITCH_MAX_HZ:
                                midi = int(round(69 + 12.0 * math.log2(f0 / 440.0)))
                                pitch_ring.append((midi, f0))
                                top_midi, top_cnt = Counter(m for m, _ in pitch_ring).most_common(1)[0]
                                if top_cnt >= 2 or not stable_note:
                                    stable_note = f"{NOTE_NAMES[top_midi % 12]}{(top_midi // 12) - 1}"
                                    matching_hz = [h for m, h in pitch_ring if m == top_midi]
                                    stable_hz = sum(matching_hz) / len(matching_hz)
                                last_pitch_ts = now
                        elif (now - last_pitch_ts) > PITCH_HOLD_SEC:
                            stable_note = ""
                            stable_hz = 0.0
                            pitch_ring.clear()

                        raw_bands = np.empty(BANDS, dtype=np.float32)
                        for i, (lo, hi) in enumerate(band_slices):
                            seg = spec[lo:hi]
                            raw_bands[i] = float(np.sqrt(np.mean(seg * seg))) if len(seg) else 0.0

                        levels = np.log1p(raw_bands * 1.45) * tilt
                        frame_max = float(np.max(levels))

                        # Gentle song-level AGC (volume changes are already compensated via softVolumes)
                        if frame_max > agc_peak:
                            agc_peak = agc_peak * 0.70 + frame_max * 0.30
                        else:
                            agc_peak = max(0.12, agc_peak * 0.992)

                        norm = np.clip(levels / max(agc_peak, 0.12), 0.0, 1.0)
                        # Spectral flux (positive onset burst) drives 3rd-dimension beat spark
                        flux = float(np.clip(np.mean(np.maximum(0.0, norm - prev_norm)) * 2.4, 0.0, 1.0))
                        prev_norm = norm.copy()

                        for i in range(BANDS):
                            if norm[i] > smoothed[i]:
                                smoothed[i] = smoothed[i] * 0.28 + norm[i] * 0.72
                            else:
                                smoothed[i] = smoothed[i] * 0.60 + norm[i] * 0.40

                        bars = [min(4, max(0, int(round(v * 4.15)))) for v in smoothed]
                        if rms > SILENCE_RMS and max(bars) == 0:
                            bars[BANDS // 2 - 1] = 1
                            bars[BANDS // 2] = 1

                        # ── Hover-Gated Per-Register Pitch & Spectral Inspector ──
                        if hover_detector.is_hovering(now):
                            hover_frame_tick += 1
                            if hover_frame_tick >= 2 or not cached_registers:
                                hover_frame_tick = 0
                                reg_out = []
                                for rs in reg_specs:
                                    seg = spec[rs["lo"]:rs["hi"]]
                                    r_rms = float(np.sqrt(np.mean(seg * seg))) if len(seg) else 0.0
                                    r_lvl = float(np.clip(math.log1p(r_rms * 1.45) / max(agc_peak, 0.12), 0.0, 1.0))
                                    rs["energy"] = rs["energy"] * 0.45 + r_lvl * 0.55

                                    r_hps = (
                                        log_spec[rs["idx"]]
                                        + 0.65 * log_spec[rs["idx2"]]
                                        + 0.35 * log_spec[rs["idx3"]]
                                    )
                                    r_best = int(np.argmax(r_hps))
                                    r_conf = float(r_hps[r_best]) - float(np.median(r_hps))
                                    if r_conf >= rs["conf"] and rs["energy"] > 0.10:
                                        r_delta = 0.0
                                        if 0 < r_best < len(r_hps) - 1:
                                            ry0, ry1, ry2 = float(r_hps[r_best - 1]), float(r_hps[r_best]), float(r_hps[r_best + 1])
                                            r_den = ry0 - 2.0 * ry1 + ry2
                                            if abs(r_den) > 1e-9:
                                                r_delta = max(-0.5, min(0.5, 0.5 * (ry0 - ry2) / r_den))
                                        r_f0 = (rs["lo"] + r_best + r_delta) * SAMPLE_RATE / FFT_SIZE
                                        if r_f0 > 20.0:
                                            r_midi = int(round(69 + 12.0 * math.log2(r_f0 / 440.0)))
                                            rs["ring"].append((r_midi, r_f0))
                                            t_midi, t_cnt = Counter(m for m, _ in rs["ring"]).most_common(1)[0]
                                            if t_cnt >= 2 or not rs["note"]:
                                                rs["note"] = f"{NOTE_NAMES[t_midi % 12]}{(t_midi // 12) - 1}"
                                                m_hz = [h for m, h in rs["ring"] if m == t_midi]
                                                rs["hz"] = sum(m_hz) / len(m_hz)
                                            rs["last_ts"] = now
                                    elif (now - rs["last_ts"]) > PITCH_HOLD_SEC:
                                        rs["note"] = ""
                                        rs["hz"] = 0.0
                                        rs["ring"].clear()

                                    reg_out.append({
                                        "label": rs["label"],
                                        "tag": rs["tag"],
                                        "color": rs["color"],
                                        "energy": round(rs["energy"], 3),
                                        "note": rs["note"],
                                        "hz": round(rs["hz"], 1),
                                    })
                                cached_registers = reg_out
                        else:
                            if cached_registers:
                                cached_registers = []
                                hover_frame_tick = 0
                                for rs in reg_specs:
                                    rs["ring"].clear()
                                    rs["note"] = ""
                                    rs["hz"] = 0.0
                                    rs["energy"] = 0.0

                        self._publish(True, bars, smoothed.tolist(), flux, stable_note, stable_hz, cached_registers)
                    else:
                        prev_norm.fill(0.0)
                        pitch_ring.clear()
                        stable_note = ""
                        stable_hz = 0.0
                        cached_registers = []
                        for rs in reg_specs:
                            rs["ring"].clear()
                            rs["note"] = ""
                            rs["hz"] = 0.0
                            rs["energy"] = 0.0
                        if np.any(smoothed > 0.01):
                            smoothed *= 0.45
                            bars = [min(4, int(round(v * 4.0))) for v in smoothed]
                            self._publish(False, bars, smoothed.tolist(), 0.0, "", 0.0, [])
                        else:
                            self._publish(False, [0] * BANDS, [0.0] * BANDS, 0.0, "", 0.0, [])
            except Exception:
                self._publish(False, [0] * BANDS, [0.0] * BANDS, 0.0)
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
    """Convert a 4-row x BANDS-col boolean dot matrix into CELLS Braille characters."""
    cells = []
    for cell_idx in range(CELLS):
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
    Render true 3D Braille audio spectrum (16 bands across 8 Braille cells):
      X-axis = 16 frequency bands
      Y-axis = vertical Braille dot height (0..4)
      Z-axis (Color) = per-cell intensity + transient beat flux (Zinc → Indigo → Cyan → Emerald → Spark)
    """
    if len(bars) != BANDS:
        bars = (list(bars) + [0] * BANDS)[:BANDS]
    if len(energies) != BANDS:
        energies = [b / 4.0 for b in bars]

    if style == "mirror":
        # Symmetric center-out equalizer: bass in center, highs radiating outward
        sample_idx = [0, 1, 2, 4, 6, 8, 11, 14]
        half_b = [bars[i] for i in sample_idx]
        half_e = [energies[i] for i in sample_idx]
        ordered_b = list(reversed(half_b)) + half_b
        ordered_e = list(reversed(half_e)) + half_e
    else:
        ordered_b = bars
        ordered_e = energies

    grid = [[False] * BANDS for _ in range(4)]
    for x in range(BANDS):
        h = max(0, min(4, int(ordered_b[x])))
        for row in range(4 - h, 4):
            grid[row][x] = True

    cells = render_grid_to_braille(grid)

    depths = []
    for cell_idx in range(CELLS):
        e_left = float(ordered_e[cell_idx * 2])
        e_right = float(ordered_e[cell_idx * 2 + 1])
        cell_e = max(e_left, e_right) * 0.65 + ((e_left + e_right) * 0.5) * 0.35
        z = min(1.0, cell_e * 0.88 + (flux * 0.28 if cell_e > 0.35 else 0.0))
        depths.append(z)

    return colorize_by_depth(cells, depths)


def frame_wave(t: int) -> str:
    """3D undulating Aurora wave across 16x4: crests glow Emerald/Cyan, troughs recede into Indigo/Zinc."""
    grid = [[False] * BANDS for _ in range(4)]
    phase = t * 0.38
    z_cols = [0.0] * BANDS
    for x in range(BANDS):
        y_float = 1.5 + 1.35 * math.sin(phase + x * 0.46)
        y = max(0, min(3, round(y_float)))
        grid[y][x] = True
        if abs(y_float - y) > 0.25:
            y2 = max(0, min(3, y + (1 if y_float > y else -1)))
            grid[y2][x] = True
        z_wave = 0.5 + 0.5 * math.sin(phase * 0.72 - x * 0.36)
        height_factor = (3.0 - y_float) / 3.0
        z_cols[x] = 0.15 + 0.72 * (0.55 * z_wave + 0.45 * height_factor)

    cells = render_grid_to_braille(grid)
    depths = [(z_cols[i * 2] + z_cols[i * 2 + 1]) * 0.5 for i in range(CELLS)]
    return colorize_by_depth(cells, depths)


def frame_constellation(t: int) -> str:
    """3D starfield across 16x4: dim far stars glow Zinc/Indigo, bright foreground stars flare Cyan/Emerald."""
    grid = [[False] * BANDS for _ in range(4)]
    cell_lum = [0.0] * CELLS
    for r in range(4):
        for x in range(BANDS):
            freq = 0.22 + ((r * 7 + x * 13) % 11) * 0.032
            offset = r * 3.1 + x * 1.7
            val = math.sin(t * freq + offset)
            if val > 0.58:
                grid[r][x] = True
                lum = (val - 0.58) / 0.42
                ci = x // 2
                if lum > cell_lum[ci]:
                    cell_lum[ci] = lum
    cells = render_grid_to_braille(grid)
    depths = [0.12 + 0.78 * lum for lum in cell_lum]
    return colorize_by_depth(cells, depths)


def frame_pulse(t: int) -> str:
    """3D center shockwave across 16x4: bright Emerald/Mint wavefront fading into deep Indigo behind it."""
    grid = [[False] * BANDS for _ in range(4)]
    radius = (t % 16) * 0.46
    cx, cy = (BANDS - 1) / 2.0, 1.5
    cell_z = [0.10] * CELLS
    for r in range(4):
        for x in range(BANDS):
            dist = abs(x - cx) * 0.65 + abs(r - cy) * 1.15
            delta = abs(dist - radius)
            if delta < 0.72 or (radius > 5.8 and dist < 0.85):
                grid[r][x] = True
                ring_z = max(0.0, 1.0 - delta / 0.78) * max(0.35, 1.0 - radius / 9.0)
                ci = x // 2
                z_val = 0.20 + 0.76 * ring_z
                if z_val > cell_z[ci]:
                    cell_z[ci] = z_val
    cells = render_grid_to_braille(grid)
    return colorize_by_depth(cells, cell_z)


def frame_orbit(t: int) -> str:
    """3D comet-tail orbit across 8 Braille cells: bright leading head fading through Cyan → Indigo → Zinc."""
    seq_len = len(ORBIT_SEQ)
    cells = [ORBIT_SEQ[(t + i * 2) % seq_len] for i in range(CELLS)]
    head = (t * 0.45) % float(CELLS)
    depths = []
    for i in range(CELLS):
        d = min(abs(i - head), float(CELLS) - abs(i - head))
        z = max(0.12, 0.88 - d * 0.24)
        depths.append(z)
    return colorize_by_depth(cells, depths)


IDLE_RENDERERS = {
    "wave": frame_wave,
    "wave_mirror": frame_wave,
    "constellation": frame_constellation,
    "pulse": frame_pulse,
    "orbit": frame_orbit,
}


def format_pitch_badge(note: str, hz: float) -> str:
    """
    Discreet fixed-width 3-char musical pitch badge (e.g. 'A4 ', 'C#3') so Waybar never jitters.
    Subtly tinted by octave register: deep bass Indigo -> mid Cyan/Emerald -> high Violet.
    """
    if not note:
        return " <span color='#52525b' size='small'>·  </span>"
    if hz < 180.0:
        color = "#818cf8"  # deep bass: indigo-400
    elif hz < 360.0:
        color = "#22d3ee"  # low-mid: cyan-400
    elif hz < 660.0:
        color = "#34d399"  # mid/vocal: emerald-400
    else:
        color = "#c4b5fd"  # high/treble: violet-300
    padded = f"{note:<3}"
    return f" <span color='{color}' size='small' weight='600'>{padded}</span>"


def format_register_tooltip(registers: list[dict]) -> str:
    """Format aligned Pango monospace rows for each musical register while hovering."""
    if not registers:
        return ""
    lines = ["", "<tt>"]
    for r in registers:
        label = r.get("label", "      ")
        tag = r.get("tag", "")
        color = r.get("color", "#a1a1aa")
        energy = float(r.get("energy", 0.0))
        note = r.get("note") or ""
        hz = float(r.get("hz", 0.0))

        filled = min(5, max(0, int(round(energy * 5.0))))
        meter = f"<span color='{energy_color(energy)}'>{'▪' * filled}</span><span color='#27272a'>{'▪' * (5 - filled)}</span>"

        if note:
            hz_str = f"{hz:6.0f} Hz" if hz >= 1000 else f"{hz:6.1f} Hz"
            pitch_col = f"<span color='{color}' weight='600'>{note:<3}</span> <span color='#a1a1aa'>{hz_str}</span>"
        else:
            pitch_col = "<span color='#52525b'>—           </span>"

        lines.append(
            f"<span color='{color}'>{label}</span> <span color='#71717a'>{tag}</span>  {meter}  {pitch_col}"
        )
    lines.append("</tt>")
    return "\n".join(lines)


def emit(
    text: str,
    mode_label: str,
    audio_active: bool,
    paused: bool,
    note: str = "",
    hz: float = 0.0,
    registers: list[dict] | None = None,
) -> None:
    if paused:
        status = "Paused"
        css_class = "paused"
    elif audio_active:
        pitch_str = f" · {note} ({hz:.0f} Hz)" if note else ""
        status = f"Live Audio · {mode_label}{pitch_str}"
        css_class = "audio"
    else:
        status = f"Idle · {mode_label}"
        css_class = "active"

    reg_block = format_register_tooltip(registers or []) if audio_active else ""
    tooltip = (
        f"<b>Aurora Visualizer</b> · {status}"
        f"{reg_block}\n"
        "<span color='#71717a' size='small'>Left-click: Switch style · Right-click: Pause</span>"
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
                emit(colorize_by_depth(list("⠀⠂⠄⠂⠄⠂⠄⠀"), [0.0] * CELLS, dim=True), mode_label, False, True)
                while not _reload_requested and os.getppid() == initial_ppid:
                    time.sleep(0.5)
                continue

            leader_check_counter += 1
            if not audio.is_leader and leader_check_counter >= 15:
                leader_check_counter = 0
                audio.try_become_leader()

            audio_frame = audio.read_frame()
            if audio_frame.get("active"):
                bars = audio_frame.get("bars") or [0] * BANDS
                energies = audio_frame.get("energies") or [b / 4.0 for b in bars]
                flux = float(audio_frame.get("flux", 0.0) or 0.0)
                note = str(audio_frame.get("note") or "")
                hz = float(audio_frame.get("hz", 0.0) or 0.0)
                registers = audio_frame.get("registers") or []
                viz = frame_audio_bars(bars, energies, flux, eq_style) + format_pitch_badge(note, hz)
                emit(viz, mode_label, True, False, note=note, hz=hz, registers=registers)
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
