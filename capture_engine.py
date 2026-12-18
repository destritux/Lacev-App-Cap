#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Core acquisition, telemetry, signal QA, and synchrony engine for Lacev-App-Cap.

Supports:
  - Serial USB (pyserial) and Wi-Fi UDP stream (ESP32 wireless telemetry)
  - Built-in multi-channel plant electrome simulator
  - Automatic sampling rate (Hz), jitter, and channel count detection
  - Mains aliasing audit (50/60 Hz vs detected fs) per LACEV Spectral Protocol v1.0
  - Automatic gap/dropout logging (<run>_gaps.csv)
  - Optional environmental telemetry extraction (<run>_env.csv)
  - Multi-day CSV block rotation with zero sample loss
  - Pre-flight electrode health diagnostic (flatline, spikes, mains dominance)
  - Rolling cross-organ synchrony (Pearson correlation & coherence C1 vs Ck)
"""

from __future__ import annotations

import csv
import json
import logging
import math
import os
import queue
import random
import re
import socket
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import numpy as np

try:
    import serial
    from serial.tools import list_ports
except Exception:
    serial = None

logger = logging.getLogger("LACEV_CAP")

MAX_CHANNELS = 8
DEFAULT_CHANNELS = 4
DEFAULT_BAUDRATE = 115200
DEFAULT_UDP_PORT = 5005
DEFAULT_SIM_HZ = 62.5
FLUSH_INTERVAL_SECONDS = 4.0
SPIKE_MAD_MULT = 15.0

# Built-in experimental presets (saved/extended in user config dir, never containing personal paths)
BUILTIN_PRESETS: dict[str, dict] = {
    "Default (Serial 4ch 115200)": {
        "source_mode": "Serial (USB)",
        "baudrate": "115200",
        "udp_port": "5005",
        "channels": "Auto",
        "channel_names": "C1,C2,C3,C4",
        "duration_min": "60",
        "repeats": "1",
        "mains": "60 Hz (America)",
        "graph_sec": "10",
        "rotate_min": "Off",
        "lacev_v4_layout": False,
    },
    "Soja Faraday 4ch (Caule + 3 Folhas)": {
        "source_mode": "Serial (USB)",
        "baudrate": "115200",
        "udp_port": "5005",
        "channels": "4",
        "channel_names": "C1_Caule,C2_Folha1,C3_Folha2,C4_Folha3",
        "duration_min": "1440",
        "repeats": "1",
        "mains": "60 Hz (America)",
        "graph_sec": "30",
        "rotate_min": "360",
        "lacev_v4_layout": True,
    },
    "Campo ESP32 Wi-Fi UDP (4ch)": {
        "source_mode": "UDP Stream (Wi-Fi)",
        "baudrate": "115200",
        "udp_port": "5005",
        "channels": "Auto",
        "channel_names": "C1,C2,C3,C4",
        "duration_min": "1440",
        "repeats": "1",
        "mains": "60 Hz (America)",
        "graph_sec": "30",
        "rotate_min": "60",
        "lacev_v4_layout": True,
    },
    "Tomate / Fruto OpenBCI (4ch 250Hz)": {
        "source_mode": "Serial (USB)",
        "baudrate": "115200",
        "udp_port": "5005",
        "channels": "4",
        "channel_names": "C1,C2,C3,C4",
        "duration_min": "120",
        "repeats": "1",
        "mains": "60 Hz (America)",
        "graph_sec": "10",
        "rotate_min": "Off",
        "lacev_v4_layout": True,
    },
    "Cana / Arroz 2ch (Caule + Folha)": {
        "source_mode": "Serial (USB)",
        "baudrate": "115200",
        "udp_port": "5005",
        "channels": "2",
        "channel_names": "C1_Caule,C2_Folha",
        "duration_min": "1440",
        "repeats": "1",
        "mains": "60 Hz (America)",
        "graph_sec": "30",
        "rotate_min": "360",
        "lacev_v4_layout": True,
    },
}


def ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def sanitize_filename(name: str, fallback: str = "measurement") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-]+", "_", (name or "").strip()).strip("_")
    return cleaned if cleaned else fallback


def _is_sensor_port(port_info) -> bool:
    """Returns True only for real connected USB/Bluetooth/sensor serial ports (excludes phantom ttyS* ports)."""
    dev = (getattr(port_info, "device", "") or "").strip()
    if not dev:
        return False

    vid = getattr(port_info, "vid", None)
    pid = getattr(port_info, "pid", None)
    hwid = (getattr(port_info, "hwid", "") or "").strip()
    desc = (getattr(port_info, "description", "") or "").strip()

    # Any USB-serial device with valid USB VID/PID (CH340, CP210x, FTDI, ESP32, Arduino, etc.)
    if vid is not None or pid is not None:
        return True

    if os.name == "nt":
        # On Windows, keep active COM ports that expose hardware metadata (ignore empty/n/a stubs)
        return bool(hwid and hwid.lower() != "n/a")

    # On Linux/macOS, exclude virtual/platform serial ports (ttyS0..ttyS31, ttyAMA*) without USB hardware
    base = os.path.basename(dev)
    if base.startswith(("ttyUSB", "ttyACM", "rfcomm", "cu.usb", "cu.SLAB", "cu.wchusb")):
        return True

    if hwid and hwid.lower() != "n/a" and ("USB" in hwid.upper() or "USB" in desc.upper()):
        return True

    return False


def list_serial_ports() -> list[str]:
    """Lists only connected sensor serial ports (prioritized first), followed by SIMULATE."""
    ports: list[str] = []
    if serial is not None:
        try:
            detected = [p for p in list_ports.comports() if _is_sensor_port(p)]
            detected.sort(key=lambda p: (0 if p.vid is not None else 1, p.device))
            ports = [p.device for p in detected]
        except Exception:
            ports = []
    if "SIMULATE" not in ports:
        ports.append("SIMULATE")
    return ports


def compute_mains_alias_hz(fs_hz: float, mains_hz: float) -> float:
    """Computes aliased mains frequency f_alias = |f_mains - round(f_mains / fs) * fs|."""
    if fs_hz <= 0.0 or not math.isfinite(fs_hz):
        return float("nan")
    nyq = 0.5 * fs_hz
    if mains_hz <= nyq:
        return mains_hz
    folded = abs(mains_hz - round(mains_hz / fs_hz) * fs_hz)
    return min(folded, nyq)


def get_user_presets_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home())) / "LacevAppCap"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "LacevAppCap"
    base.mkdir(parents=True, exist_ok=True)
    return base / "presets.json"


def load_all_presets() -> dict[str, dict]:
    merged = {k: dict(v) for k, v in BUILTIN_PRESETS.items()}
    p_path = get_user_presets_path()
    if p_path.is_file():
        try:
            custom = json.loads(p_path.read_text(encoding="utf-8"))
            if isinstance(custom, dict):
                for k, v in custom.items():
                    if isinstance(v, dict):
                        merged[str(k)] = v
        except Exception as exc:
            logger.warning("Failed to load user presets: %s", exc)
    return merged


def save_user_preset(name: str, data: dict) -> None:
    p_path = get_user_presets_path()
    custom: dict = {}
    if p_path.is_file():
        try:
            loaded = json.loads(p_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                custom = loaded
        except Exception:
            custom = {}
    custom[name] = dict(data)
    p_path.write_text(json.dumps(custom, indent=2), encoding="utf-8")


def delete_user_preset(name: str) -> bool:
    p_path = get_user_presets_path()
    if not p_path.is_file():
        return False
    try:
        custom = json.loads(p_path.read_text(encoding="utf-8"))
        if isinstance(custom, dict) and name in custom:
            del custom[name]
            p_path.write_text(json.dumps(custom, indent=2), encoding="utf-8")
            return True
    except Exception:
        pass
    return False


# ----------------------------- PACKET PARSER (SIGNAL + ENV) -----------------------------

FLOAT_RE = re.compile(r"[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?")
UINT_RE = re.compile(r"^\d+$")
KV_ENV_RE = re.compile(
    r"\b(temp|temp_c|t|rh|hum|humidity|light|led|l|par)\s*[:=]\s*([-+]?(?:\d*\.\d+|\d+))",
    re.IGNORECASE,
)

ENV_KEY_MAP = {
    "temp": "temp_c",
    "temp_c": "temp_c",
    "t": "temp_c",
    "rh": "rh_pct",
    "hum": "rh_pct",
    "humidity": "rh_pct",
    "light": "light_state",
    "led": "light_state",
    "l": "light_state",
    "par": "par",
}


def detect_timestamp_column(packet_tokens: list[list[str]]) -> Optional[int]:
    """
    Detects whether the trailing (-1) or leading (0) numeric column is a hardware
    monotonic timestamp (e.g., ESP32/Arduino micros()/millis()/Unix epoch) or packet
    counter rather than a bioelectrical signal channel.
    """
    valid_rows = [row for row in packet_tokens if len(row) >= 2]
    if not valid_rows:
        return None

    col_count = len(valid_rows[0])
    same_len_rows = [row for row in valid_rows if len(row) == col_count]
    if not same_len_rows:
        return None

    for idx in (-1, 0):
        col_toks = [row[idx] for row in same_len_rows]
        if not all(UINT_RE.match(t) for t in col_toks):
            continue

        other_toks = [
            tok
            for row in same_len_rows
            for j, tok in enumerate(row)
            if (j if idx == 0 else j - len(row)) != idx
        ]
        if not other_toks:
            continue

        try:
            ints = [int(t) for t in col_toks]
            other_abs_max = max(abs(float(t)) for t in other_toks)
        except Exception:
            continue

        others_have_decimal = any("." in t for t in other_toks)

        if len(ints) >= 2:
            diffs = [ints[i] - ints[i - 1] for i in range(1, len(ints))]
            if not all(d > 0 for d in diffs):
                continue
            min_d = min(diffs)
            max_d = max(diffs)
            uniform_step = max_d <= max(2, int(2.5 * min_d))
            if not uniform_step:
                continue

            is_large_clock = ints[0] >= 100_000 and ints[0] > 100.0 * max(1.0, other_abs_max)
            is_micros_step = min_d >= 500 and others_have_decimal
            is_clock_with_floats = others_have_decimal and min_d >= 1
            if is_large_clock or is_micros_step or is_clock_with_floats:
                return idx
        else:
            # Single-packet fallback for obvious large integer timestamps (e.g., micros/epoch >= 1e6)
            if len(col_toks[0]) >= 7 and ints[0] > 1000.0 * max(1.0, other_abs_max):
                return idx

    return None


def extract_numeric_tokens_and_env(line: str) -> tuple[list[str], dict[str, float]]:
    """Extracts environmental key=value tags and remaining numeric tokens from a non-JSON line."""
    env_data: dict[str, float] = {}
    clean_for_sig = line
    for m in KV_ENV_RE.finditer(line):
        key_std = ENV_KEY_MAP.get(m.group(1).lower())
        if key_std:
            try:
                env_data[key_std] = float(m.group(2))
            except Exception:
                pass
    if env_data:
        clean_for_sig = KV_ENV_RE.sub("", line)
    return FLOAT_RE.findall(clean_for_sig), env_data


def parse_telemetry_line(
    text: str,
    expected_channels: Optional[int] = None,
    drop_col: Optional[int] = None,
) -> tuple[list[float], int, dict[str, float]]:
    """
    Parses an incoming sensor line (CSV, whitespace, key=value, or JSON) into:
      - vals: list of float channel readings (padded with NaN if expected_channels given)
      - n_detected: number of raw signal channels found in this packet
      - env_data: optional environmental telemetry dict (temp_c, rh_pct, light_state, par)
    """
    env_data: dict[str, float] = {}
    stripped = text.strip()
    if not stripped:
        return [], 0, env_data

    # 1. JSON packet support (common in ESP32 UDP/Wi-Fi telemetry)
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                raw_vals: list[float] = []
                if "channels" in obj and isinstance(obj["channels"], list):
                    raw_vals = [float(v) for v in obj["channels"]]
                elif "values" in obj and isinstance(obj["values"], list):
                    raw_vals = [float(v) for v in obj["values"]]
                else:
                    # Extract c1..c8 / ch1..ch8 / v1..v8 sorted by channel index
                    ch_pairs = []
                    for k, v in obj.items():
                        kl = str(k).lower()
                        if kl in ENV_KEY_MAP:
                            try:
                                env_data[ENV_KEY_MAP[kl]] = float(v)
                            except Exception:
                                pass
                            continue
                        m = re.match(r"^(?:c|ch|v|s)(\d+)$", kl)
                        if m:
                            try:
                                ch_pairs.append((int(m.group(1)), float(v)))
                            except Exception:
                                ch_pairs.append((int(m.group(1)), float("nan")))
                    ch_pairs.sort(key=lambda pair: pair[0])
                    raw_vals = [v for _, v in ch_pairs]

                for k, v in obj.items():
                    kl = str(k).lower()
                    if kl in ENV_KEY_MAP:
                        try:
                            env_data[ENV_KEY_MAP[kl]] = float(v)
                        except Exception:
                            pass

                n_det = len(raw_vals)
                if expected_channels is not None:
                    vals = [raw_vals[i] if i < n_det else float("nan") for i in range(expected_channels)]
                    return vals, n_det, env_data
                return raw_vals[:MAX_CHANNELS], min(n_det, MAX_CHANNELS), env_data
        except Exception:
            pass

    # 2. Extract optional tagged environmental fields (e.g., "12.4, -3.1, T=24.5, RH=60.2")
    nums, env_data = extract_numeric_tokens_and_env(stripped)
    if drop_col is not None and len(nums) >= 2:
        if drop_col == -1:
            nums = nums[:-1]
        elif drop_col == 0:
            nums = nums[1:]
    elif drop_col is None and expected_channels is None and len(nums) >= 2:
        auto_drop = detect_timestamp_column([nums])
        if auto_drop == -1:
            nums = nums[:-1]
        elif auto_drop == 0:
            nums = nums[1:]
    n_det = len(nums)
    if expected_channels is not None:
        vals = []
        for i in range(expected_channels):
            if i < n_det:
                try:
                    vals.append(float(nums[i]))
                except Exception:
                    vals.append(float("nan"))
            else:
                vals.append(float("nan"))
        return vals, n_det, env_data

    vals = []
    for num_str in nums[:MAX_CHANNELS]:
        try:
            vals.append(float(num_str))
        except Exception:
            vals.append(float("nan"))
    return vals, min(n_det, MAX_CHANNELS), env_data


# ----------------------------- SAMPLING RATE & GAP ESTIMATOR -----------------------------

class SamplingRateEstimator:
    """Tracks live sensor Hz, jitter (ms), packet errors, detected channel count, and dropout gaps."""

    def __init__(self, window_size: int = 256):
        self._lock = threading.Lock()
        self._mono_ts: deque[float] = deque(maxlen=window_size)
        self._dt_samples: deque[float] = deque(maxlen=window_size)
        self._all_hz_readings: list[float] = []
        self._total_packets = 0
        self._bad_packets = 0
        self._detected_channels = 0
        self._last_hz_snapshot_time = 0.0
        self._last_wall_ts = 0.0
        self._gaps: list[dict] = []

    def reset(self) -> None:
        with self._lock:
            self._mono_ts.clear()
            self._dt_samples.clear()
            self._all_hz_readings.clear()
            self._total_packets = 0
            self._bad_packets = 0
            self._detected_channels = 0
            self._last_hz_snapshot_time = 0.0
            self._last_wall_ts = 0.0
            self._gaps.clear()

    def record_packet(self, mono_t: float, wall_ts: float, n_values: int, has_nan: bool) -> Optional[dict]:
        """Records packet arrival; returns a gap dict if an abnormal dropout gap occurred."""
        gap_rec = None
        with self._lock:
            if self._mono_ts:
                dt = mono_t - self._mono_ts[-1]
                # Estimate current nominal period to detect genuine dropouts (> max(1.0s, 10*dt_med))
                est_hz = 0.0
                if len(self._mono_ts) >= 5:
                    span = self._mono_ts[-1] - self._mono_ts[0]
                    if span > 0.0:
                        est_hz = (len(self._mono_ts) - 1) / span
                gap_thresh = max(1.0, (10.0 / est_hz) if est_hz > 1.0 else 1.5)
                if dt > gap_thresh:
                    gap_rec = {
                        "gap_start_epoch": round(self._last_wall_ts, 6),
                        "gap_end_epoch": round(wall_ts, 6),
                        "gap_duration_s": round(dt, 4),
                        "reason": "stream_dropout_or_reconnect",
                    }
                    self._gaps.append(gap_rec)
                elif dt > 1e-6:
                    self._dt_samples.append(dt)

            self._mono_ts.append(mono_t)
            self._last_wall_ts = wall_ts
            self._total_packets += 1
            if has_nan:
                self._bad_packets += 1
            if n_values > 0:
                self._detected_channels = n_values

            if (mono_t - self._last_hz_snapshot_time) >= 2.0 and len(self._mono_ts) >= 5:
                span = self._mono_ts[-1] - self._mono_ts[0]
                if span > 0.0:
                    self._all_hz_readings.append((len(self._mono_ts) - 1) / span)
                self._last_hz_snapshot_time = mono_t
        return gap_rec

    def get_stats(self) -> dict:
        with self._lock:
            n_ts = len(self._mono_ts)
            total_gap_s = sum(g["gap_duration_s"] for g in self._gaps)
            if n_ts < 2:
                return {
                    "hz": 0.0,
                    "hz_median_session": 0.0,
                    "jitter_ms": 0.0,
                    "total_packets": self._total_packets,
                    "bad_packets": self._bad_packets,
                    "detected_channels": self._detected_channels,
                    "total_gaps": len(self._gaps),
                    "total_gap_s": round(total_gap_s, 3),
                }
            # Compute instantaneous Hz from non-gap dt samples when available
            if len(self._dt_samples) >= 3:
                dt_arr = np.fromiter(self._dt_samples, dtype=np.float64)
                mean_dt = float(np.mean(dt_arr))
                hz = (1.0 / mean_dt) if mean_dt > 0.0 else 0.0
                jitter_ms = float(np.std(dt_arr) * 1000.0)
            else:
                span = self._mono_ts[-1] - self._mono_ts[0]
                hz = ((n_ts - 1) / span) if span > 0.0 else 0.0
                jitter_ms = 0.0

            hz_med = float(np.median(self._all_hz_readings)) if self._all_hz_readings else hz
            return {
                "hz": float(hz),
                "hz_median_session": hz_med,
                "jitter_ms": jitter_ms,
                "total_packets": self._total_packets,
                "bad_packets": self._bad_packets,
                "detected_channels": self._detected_channels,
                "total_gaps": len(self._gaps),
                "total_gap_s": round(total_gap_s, 3),
            }


# ----------------------------- SIGNAL QA, PRE-FLIGHT & SYNCHRONY -----------------------------

def evaluate_preflight_signal(
    samples_by_ch: list[np.ndarray],
    channel_names: list[str],
    detected_hz: float,
    mains_hz: float,
) -> dict:
    """
    Performs a pre-capture electrode & noise health audit across all channels:
      - Flatline / detached electrode detection (std < 1e-6)
      - Spike / serial glitch fraction (> 15*MAD)
      - Mains 50/60 Hz (or aliased mains) spectral power dominance ratio
    """
    f_alias = compute_mains_alias_hz(detected_hz, mains_hz) if detected_hz > 0 else float("nan")
    ch_reports = []
    overall = "OK"

    for i, arr in enumerate(samples_by_ch):
        cname = channel_names[i] if i < len(channel_names) else f"C{i+1}"
        finite = arr[np.isfinite(arr)] if arr.size else np.empty(0)
        nan_frac = 1.0 - (finite.size / max(1, arr.size))

        if finite.size < 16:
            ch_reports.append({
                "channel": cname, "status": "FALHA", "reason": "Amostras insuficientes / NaN",
                "std": 0.0, "ptp": 0.0, "mains_pct": 0.0, "spikes": 0, "nan_pct": round(nan_frac * 100, 1),
            })
            overall = "FALHA"
            continue

        std_v = float(np.std(finite))
        ptp_v = float(np.ptp(finite))
        med = float(np.median(finite))
        mad = float(np.median(np.abs(finite - med))) + 1e-9
        spikes = int(np.sum(np.abs(finite - med) > SPIKE_MAD_MULT * mad))

        # Mains (or aliased mains) spectral dominance
        mains_pct = 0.0
        if detected_hz >= 4.0 and finite.size >= 32 and std_v > 1e-9:
            yv = finite - np.mean(finite)
            win = np.hanning(yv.size)
            psd = np.abs(np.fft.rfft(yv * win)) ** 2
            freqs = np.fft.rfftfreq(yv.size, d=1.0 / detected_hz)
            tot_p = float(np.sum(psd[1:])) + 1e-18
            target_f = mains_hz if mains_hz < 0.5 * detected_hz else f_alias
            if math.isfinite(target_f) and target_f > 0.2:
                m_mask = np.abs(freqs - target_f) <= max(0.8, 2.0 * detected_hz / yv.size)
                mains_pct = float(np.sum(psd[m_mask]) / tot_p * 100.0)

        if std_v < 1e-6:
            status, reason = "FALHA", "Flatline / eletrodo desconectado"
            overall = "FALHA"
        elif nan_frac > 0.15:
            status, reason = "FALHA", f"Excesso de NaNs ({nan_frac*100:.1f}%)"
            overall = "FALHA"
        elif mains_pct > 55.0:
            status, reason = "ALERTA", f"Ruido de rede dominante ({mains_pct:.1f}%)"
            if overall == "OK":
                overall = "ALERTA"
        elif spikes > max(3, int(0.05 * finite.size)):
            status, reason = "ALERTA", f"Picos espurios ({spikes})"
            if overall == "OK":
                overall = "ALERTA"
        else:
            status, reason = "OK", "Contato estavel"

        ch_reports.append({
            "channel": cname,
            "status": status,
            "reason": reason,
            "std": round(std_v, 4),
            "ptp": round(ptp_v, 4),
            "mains_pct": round(mains_pct, 1),
            "spikes": spikes,
            "nan_pct": round(nan_frac * 100.0, 1),
        })

    if detected_hz < 10.0 or (math.isfinite(f_alias) and f_alias <= 3.5):
        if overall == "OK":
            overall = "ALERTA"

    return {
        "overall": overall,
        "detected_hz": round(detected_hz, 2),
        "mains_hz": mains_hz,
        "alias_hz": round(f_alias, 2) if math.isfinite(f_alias) else None,
        "channels": ch_reports,
    }


def compute_live_synchrony(
    ch_arrays: list[np.ndarray],
    fs_hz: float,
    ref_idx: int = 0,
) -> dict[int, dict[str, float]]:
    """
    Computes live cross-organ synchrony between reference channel (default C1/stem)
    and each other channel:
      - pearson_r: zero-lag correlation [-1, 1]
      - bio_coherence: mean squared coherence in plant biological range [0.008, 3.5 Hz]
    """
    out: dict[int, dict[str, float]] = {}
    if len(ch_arrays) < 2 or ref_idx >= len(ch_arrays):
        return out
    ref = ch_arrays[ref_idx]
    if ref.size < 32:
        return out

    for k, other in enumerate(ch_arrays):
        if k == ref_idx or other.size != ref.size:
            continue
        valid = np.isfinite(ref) & np.isfinite(other)
        if int(np.sum(valid)) < 32:
            out[k] = {"pearson_r": float("nan"), "bio_coherence": float("nan")}
            continue
        x = ref[valid] - np.mean(ref[valid])
        y = other[valid] - np.mean(other[valid])
        sx = float(np.std(x))
        sy = float(np.std(y))
        if sx < 1e-12 or sy < 1e-12:
            out[k] = {"pearson_r": 0.0, "bio_coherence": 0.0}
            continue

        r_val = float(np.dot(x, y) / (x.size * sx * sy))
        r_val = max(-1.0, min(1.0, r_val))

        # Welch-style segmented magnitude-squared coherence on biological bands (0.008 - 3.5 Hz)
        coh_val = float("nan")
        if fs_hz >= 2.0 and x.size >= 64:
            nperseg = min(x.size // 2, max(32, int(round(min(10.0, x.size / (2.0 * fs_hz)) * fs_hz))))
            step = max(1, nperseg // 2)
            starts = range(0, x.size - nperseg + 1, step)
            win = np.hanning(nperseg)
            pxx = None
            pyy = None
            pxy = None
            n_seg = 0
            for s0 in starts:
                fx = np.fft.rfft((x[s0:s0 + nperseg] - np.mean(x[s0:s0 + nperseg])) * win)
                fy = np.fft.rfft((y[s0:s0 + nperseg] - np.mean(y[s0:s0 + nperseg])) * win)
                if pxx is None:
                    pxx = np.abs(fx) ** 2
                    pyy = np.abs(fy) ** 2
                    pxy = fx * np.conj(fy)
                else:
                    pxx += np.abs(fx) ** 2
                    pyy += np.abs(fy) ** 2
                    pxy += fx * np.conj(fy)
                n_seg += 1
            if n_seg >= 2 and pxx is not None:
                freqs = np.fft.rfftfreq(nperseg, d=1.0 / fs_hz)
                denom = (pxx * pyy) + 1e-24
                cxy = (np.abs(pxy) ** 2) / denom
                bmask = (freqs >= 0.008) & (freqs <= min(3.5, 0.45 * fs_hz))
                if np.any(bmask):
                    weights = np.sqrt(pxx[bmask] * pyy[bmask]) + 1e-18
                    coh_val = float(np.clip(np.sum(cxy[bmask] * weights) / np.sum(weights), 0.0, 1.0))

        out[k] = {"pearson_r": r_val, "bio_coherence": coh_val}
    return out


# ----------------------------- THREAD: STREAM READER (SERIAL / UDP / SIM) -----------------------------

class StreamReader(threading.Thread):
    """
    Unified real-time reader supporting:
      - Serial USB (ESP32 / Arduino)
      - Wi-Fi UDP stream (ESP32 wireless telemetry)
      - Built-in simulator (SIMULATE)
    Supports Auto channel count detection when num_channels=None.
    """

    def __init__(
        self,
        source_mode: str,
        port_or_udp: str,
        baudrate: int,
        num_channels: Optional[int],
        out_queues,
        stop_event: threading.Event,
        rate_estimator: SamplingRateEstimator,
        status_cb=None,
        gap_cb=None,
        env_cb=None,
        channels_detected_cb=None,
        sim_hz: float = DEFAULT_SIM_HZ,
    ):
        super().__init__(daemon=True)
        self.source_mode = source_mode
        self.port_or_udp = str(port_or_udp).strip()
        self.baudrate = int(baudrate)
        self.requested_channels = None if num_channels is None else max(1, min(int(num_channels), MAX_CHANNELS))
        self.resolved_channels = self.requested_channels
        self.out_queues = list(out_queues) if isinstance(out_queues, (list, tuple)) else [out_queues]
        self.stop_event = stop_event
        self.rate_estimator = rate_estimator
        self.status_cb = status_cb
        self.gap_cb = gap_cb
        self.env_cb = env_cb
        self.channels_detected_cb = channels_detected_cb
        self.sim_hz = max(1.0, float(sim_hz))

        self._ser = None
        self._sock: Optional[socket.socket] = None
        self._simulate = (
            self.source_mode == "Serial (USB)" and self.port_or_udp.upper() in ("SIM", "SIMULATE")
        )
        self._ts_col_decided = False
        self._ts_col_index: Optional[int] = None
        self._warmup_packets: list[tuple[float, float, str, list[str], dict[str, float]]] = []
        self._warmup_start_mono: Optional[float] = None

    def _set_status(self, msg: str) -> None:
        if self.status_cb:
            try:
                self.status_cb(msg)
            except Exception:
                pass

    def _put_item_to_queues(self, item) -> None:
        for q in self.out_queues:
            try:
                q.put_nowait(item)
            except queue.Full:
                try:
                    _ = q.get_nowait()
                    q.put_nowait(item)
                except Exception:
                    pass

    def _emit_sample(self, ts: float, mono_t: float, vals: list[float], n_det: int, env_data: dict) -> None:
        if self.resolved_channels is None and n_det > 0:
            self.resolved_channels = max(1, min(n_det, MAX_CHANNELS))
            if self.channels_detected_cb:
                try:
                    self.channels_detected_cb(self.resolved_channels)
                except Exception:
                    pass

        n_ch = self.resolved_channels or DEFAULT_CHANNELS
        if len(vals) < n_ch:
            vals = vals + [float("nan")] * (n_ch - len(vals))
        else:
            vals = vals[:n_ch]

        has_nan = any(not math.isfinite(v) for v in vals) or (n_det < n_ch)
        gap_rec = self.rate_estimator.record_packet(mono_t, ts, n_det, has_nan)
        if gap_rec and self.gap_cb:
            try:
                self.gap_cb(gap_rec)
            except Exception:
                pass
        if env_data and self.env_cb:
            try:
                self.env_cb(ts, env_data)
            except Exception:
                pass

        self._put_item_to_queues((ts, mono_t, vals))

    def _connect_serial(self) -> bool:
        if serial is None:
            self._set_status("Erro: pyserial nao instalado")
            return False
        try:
            self._ser = serial.Serial(self.port_or_udp, self.baudrate, timeout=1.0)
            try:
                self._ser.reset_input_buffer()
            except Exception:
                pass
            self._set_status(f"Conectado Serial: {self.port_or_udp} ({self.baudrate} baud)")
            return True
        except Exception as e:
            logger.warning("Serial connection failure: %s", e)
            err_txt = str(e)
            if os.name != "nt" and ("Permission denied" in err_txt or "Errno 13" in err_txt):
                self._set_status(
                    f"Permissao negada em {self.port_or_udp} (adicione usuario ao grupo dialout / regra udev)"
                )
            else:
                self._set_status(f"Erro serial: {e}")
            return False

    def _close_io(self) -> None:
        try:
            if self._ser and getattr(self._ser, "is_open", False):
                self._ser.close()
        except Exception:
            pass
        try:
            if self._sock:
                self._sock.close()
        except Exception:
            pass
        self._sock = None

    def _run_simulation(self) -> None:
        n_ch = self.resolved_channels or DEFAULT_CHANNELS
        if self.resolved_channels is None:
            self.resolved_channels = n_ch
            if self.channels_detected_cb:
                self.channels_detected_cb(n_ch)
        self._set_status(f"Modo simulado ativo ({self.sim_hz:.1f} Hz, {n_ch} canais)")
        period = 1.0 / self.sim_hz
        t0_mono = time.perf_counter()
        idx = 0
        while not self.stop_event.is_set():
            target = t0_mono + idx * period
            sleep_s = target - time.perf_counter()
            if sleep_s > 0.001:
                time.sleep(sleep_s)
            mono_t = time.perf_counter()
            ts = time.time()
            elapsed = mono_t - t0_mono
            # Shared slow systemic wave (creates realistic C1-C2 synchrony) + channel-specific activity
            common_vp = 45.0 * math.sin(2.0 * math.pi * 0.03 * elapsed)
            vals = []
            for i in range(n_ch):
                coupling = 1.0 if i == 0 else max(0.35, 0.85 - 0.15 * i)
                v = (
                    coupling * common_vp
                    + 30.0 * math.sin(2.0 * math.pi * (0.12 + 0.05 * i) * elapsed)
                    + 12.0 * math.sin(2.0 * math.pi * (0.45 + 0.15 * i) * elapsed)
                    + random.gauss(0.0, 4.5)
                )
                vals.append(v)
            env_sample = {"temp_c": 24.0 + 0.2 * math.sin(elapsed / 60.0), "rh_pct": 62.0} if (idx % int(max(1, self.sim_hz * 5)) == 0) else {}
            self._emit_sample(ts, mono_t, vals, n_ch, env_sample)
            idx += 1
        self._set_status("Simulacao encerrada")

    def _emit_from_line(self, text: str, ts: float, mono_t: float) -> None:
        vals, n_det, env_data = parse_telemetry_line(text, self.resolved_channels, drop_col=self._ts_col_index)
        if n_det == 0 and not env_data:
            return
        if n_det > 0:
            self._emit_sample(ts, mono_t, vals, n_det, env_data)
        elif env_data and self.env_cb:
            self.env_cb(ts, env_data)

    def _flush_warmup_packets(self) -> None:
        if not self._warmup_packets:
            return
        token_rows = [pkt[3] for pkt in self._warmup_packets]
        self._ts_col_index = detect_timestamp_column(token_rows)
        self._ts_col_decided = True
        if self._ts_col_index is not None:
            pos_txt = "ultima" if self._ts_col_index == -1 else "primeira"
            n_sig = max(1, len(token_rows[0]) - 1)
            logger.info("Hardware timestamp detected in %s column; using %d signal channels.", pos_txt, n_sig)
            self._set_status(
                f"Timestamp de hardware detectado ({pos_txt} coluna ignorada) | {n_sig} canais ativos"
            )
        buffered = self._warmup_packets
        self._warmup_packets = []
        for b_ts, b_mono, b_text, _b_toks, _b_env in buffered:
            self._emit_from_line(b_text, b_ts, b_mono)

    def _handle_incoming_line(self, text: str, ts: float, mono_t: float) -> None:
        if text.startswith("{"):
            self._ts_col_decided = True
            self._emit_from_line(text, ts, mono_t)
            return

        if not self._ts_col_decided:
            toks, env_data = extract_numeric_tokens_and_env(text)
            if not toks:
                if env_data and self.env_cb:
                    self.env_cb(ts, env_data)
                return
            if self._warmup_start_mono is None:
                self._warmup_start_mono = mono_t
            self._warmup_packets.append((ts, mono_t, text, toks, env_data))
            if len(self._warmup_packets) >= 4 or (
                len(self._warmup_packets) >= 2 and (mono_t - self._warmup_start_mono) >= 0.6
            ):
                self._flush_warmup_packets()
            return

        self._emit_from_line(text, ts, mono_t)

    def _run_udp(self) -> None:
        try:
            udp_port = int(self.port_or_udp)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", udp_port))
            sock.settimeout(0.5)
            self._sock = sock
            self._set_status(f"Escutando ESP32 Wi-Fi UDP na porta {udp_port} (detectando Hz...)")
        except Exception as e:
            self._set_status(f"Erro ao abrir socket UDP: {e}")
            return

        while not self.stop_event.is_set():
            try:
                data, _addr = self._sock.recvfrom(8192)
                if not data:
                    continue
                payload = data.decode(errors="replace")
                for raw_line in payload.splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    self._handle_incoming_line(line, time.time(), time.perf_counter())
            except socket.timeout:
                if not self._ts_col_decided and self._warmup_packets and self._warmup_start_mono is not None:
                    if (time.perf_counter() - self._warmup_start_mono) >= 0.8:
                        self._flush_warmup_packets()
                continue
            except Exception as e:
                if self.stop_event.is_set():
                    break
                logger.warning("UDP read error: %s", e)

        self._close_io()
        self._set_status("Stream UDP encerrado")

    def run(self) -> None:
        if self._simulate:
            self._run_simulation()
            return
        if self.source_mode == "UDP Stream (Wi-Fi)":
            self._run_udp()
            return

        recon_delay = 1.5
        ok = self._connect_serial()
        while not ok and not self.stop_event.is_set():
            if self.stop_event.wait(recon_delay):
                return
            ok = self._connect_serial()
        if not ok:
            self._set_status("Nao foi possivel abrir a porta serial")
            return

        self._set_status("Leitura serial iniciada (detectando Hz e canais...)")
        while not self.stop_event.is_set():
            try:
                line = self._ser.readline()
                if not line:
                    if not self._ts_col_decided and self._warmup_packets and self._warmup_start_mono is not None:
                        if (time.perf_counter() - self._warmup_start_mono) >= 0.8:
                            self._flush_warmup_packets()
                    continue
                text = line.decode(errors="replace").strip()
                if not text:
                    continue
                self._handle_incoming_line(text, time.time(), time.perf_counter())
            except Exception as e:
                if self.stop_event.is_set():
                    break
                logger.exception("Serial reading error: %s", e)
                self._set_status("Erro serial - reconectando...")
                self._close_io()
                if self.stop_event.wait(recon_delay):
                    break
                self._connect_serial()

        self._close_io()
        self._set_status("Leitura serial encerrada")


# ----------------------------- THREAD: CHUNK CSV WRITER WITH ROTATION -----------------------------

class ChunkWriter(threading.Thread):
    """
    Consumes write_queue, writes buffered chunks to per-channel CSV files,
    and supports automatic block rotation for multi-day continuous recordings.
    """

    def __init__(
        self,
        run_dir: str,
        measurement_name: str,
        run_name: str,
        channel_names: list[str],
        in_q: queue.Queue,
        stop_event: threading.Event,
        rate_estimator: SamplingRateEstimator,
        lacev_v4_layout: bool = False,
        rotate_minutes: Optional[float] = None,
        status_cb=None,
    ):
        super().__init__(daemon=True)
        self.run_dir = run_dir
        self.measurement_name = measurement_name
        self.run_name = run_name
        self.channel_names = list(channel_names)
        self.num_channels = len(self.channel_names)
        self.in_q = in_q
        self.stop_event = stop_event
        self.rate_estimator = rate_estimator
        self.lacev_v4_layout = bool(lacev_v4_layout)
        self.rotate_seconds = (float(rotate_minutes) * 60.0) if (rotate_minutes and rotate_minutes > 0) else None
        self.status_cb = status_cb

        self.buffers = [deque() for _ in range(self.num_channels)]
        self.last_flush = time.time()
        self.part_index = 1
        self.part_start_time = time.time()
        self.file_handles: list = [None] * self.num_channels
        self.csv_writers: list = [None] * self.num_channels
        self.output_paths: list[str] = []
        self.total_written = 0
        self._open_files()

    def _set_status(self, msg: str) -> None:
        if self.status_cb:
            try:
                self.status_cb(msg)
            except Exception:
                pass

    def _close_files(self) -> None:
        for i, f in enumerate(self.file_handles):
            try:
                if f:
                    f.flush()
                    try:
                        os.fsync(f.fileno())
                    except Exception:
                        pass
                    f.close()
            except Exception:
                pass
            self.file_handles[i] = None
            self.csv_writers[i] = None

    def _open_files(self) -> None:
        self._close_files()
        tsstr = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        part_tag = f"_p{self.part_index:03d}" if self.rotate_seconds else ""
        for i, ch in enumerate(self.channel_names):
            ch_safe = sanitize_filename(ch, f"C{i+1}")
            target_dir = self.run_dir if self.lacev_v4_layout else os.path.join(self.run_dir, ch_safe)
            ensure_dir(target_dir)
            fname = f"{self.run_name}_{ch_safe}{part_tag}_{tsstr}.csv"
            path = os.path.join(target_dir, fname)
            file_exists = os.path.exists(path) and os.path.getsize(path) > 0
            f = open(path, "a", newline="", encoding="utf-8")
            w = csv.writer(f)
            if not file_exists:
                w.writerow(["timestamp", "value"])
            self.file_handles[i] = f
            self.csv_writers[i] = w
            self.output_paths.append(path)
            logger.info("File opened for writing: %s", path)
        self.part_start_time = time.time()
        self._set_status(f"Arquivos prontos ({self.num_channels} canais{f', parte {self.part_index}' if self.rotate_seconds else ''})")

    def _maybe_rotate(self) -> None:
        if self.rotate_seconds is None:
            return
        if (time.time() - self.part_start_time) >= self.rotate_seconds:
            self._flush(force=True)
            self.part_index += 1
            self._open_files()

    def _flush(self, force: bool = False) -> None:
        now = time.time()
        est_hz = max(10.0, self.rate_estimator.get_stats()["hz"])
        dynamic_chunk_rows = int(est_hz * 8.0)

        if not force and (now - self.last_flush) < FLUSH_INTERVAL_SECONDS:
            if all(len(b) < dynamic_chunk_rows for b in self.buffers):
                return

        wrote_any = False
        for i, b in enumerate(self.buffers):
            if not b or self.csv_writers[i] is None:
                continue
            w = self.csv_writers[i]
            rows = []
            while b:
                ts, val = b.popleft()
                rows.append((f"{ts:.6f}", f"{val:.6f}"))
            w.writerows(rows)
            self.total_written += len(rows)
            wrote_any = True
            try:
                f = self.file_handles[i]
                f.flush()
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
            except Exception:
                pass

        self.last_flush = now
        if wrote_any:
            self._set_status(f"Salvo {self.total_written} linhas")

    def run(self) -> None:
        self._set_status("Gravacao iniciada")
        try:
            while not self.stop_event.is_set() or not self.in_q.empty():
                try:
                    item = self.in_q.get(timeout=0.3)
                    ts, _mono_t, vals = item
                    for i in range(self.num_channels):
                        v = vals[i] if i < len(vals) else float("nan")
                        self.buffers[i].append((ts, v))
                except queue.Empty:
                    pass
                except Exception:
                    logger.exception("Error receiving item for recording")
                self._flush()
                self._maybe_rotate()
            self._flush(force=True)
        finally:
            self._close_files()
            self._set_status(f"Gravacao finalizada ({self.total_written} linhas salvas)")
