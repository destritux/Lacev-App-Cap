#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LACEV-App-Cap - Bioelectrical Signal Capture for Plant Electrophysiology.

Features:
  - Automatic real-time sampling rate (Hz) detection & jitter telemetry
  - Mains aliasing audit (50/60 Hz vs detected fs) aligned with LACEV Spectral Protocol v1.0 (P0-P5)
  - Per-channel live signal health monitoring (flatline, saturation/glitch, NaN/corrupted packets)
  - Configurable serial port, baudrate, channel count (1-8), plot window, and channel visibility
  - Live Waveform & Live Power Spectrum (P2-P5) view with non-blocking batch queue draining
  - Experimental event markers logged to <run>_events.csv + session metadata JSON
  - Dual output structure: standard per-channel folders or direct LacevApp v4 'raw/<Class>/' layout
  - Thread-safe, modern responsive dark-slate UI compatible with Linux and Windows
"""

from __future__ import annotations

import csv
import json
import logging
import math
import os
import platform
import queue
import random
import re
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    import serial
    from serial.tools import list_ports
except Exception:
    serial = None

import matplotlib
matplotlib.use("TkAgg")
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
from PIL import Image, ImageTk


# ----------------------------- CONSTANTS & CONFIG -----------------------------

DEFAULT_BAUDRATE = 115200
BAUDRATE_OPTIONS = ("9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600")
DEFAULT_SIM_HZ = 62.5  # Matches LACEV Biopac MP36 reference sampling rate
DEFAULT_CHANNELS = 4
MAX_CHANNELS = 8
FLUSH_INTERVAL_SECONDS = 4.0
READ_QUEUE_MAXSIZE = 40000
GRAPH_UPDATE_MS = 120          # ~8 FPS smooth real-time display
METRICS_UPDATE_MS = 400        # Live Hz / signal QA refresh rate
PORT_REFRESH_MS = 3000
MAX_LOG_LINES = 1500
SPIKE_ABS_V_THRESH = 5000.0    # Generic high-amplitude glitch threshold (uV/mV adaptive via MAD too)
SPIKE_MAD_MULT = 15.0

# Canonical LACEV v1.0 plant electrome frequency bands (Hz) for live PSD overlays
PLANT_BANDS_LIVE = (
    ("P2", 0.008, 0.040, "#38bdf8"),
    ("P3", 0.040, 0.150, "#10b981"),
    ("P4", 0.150, 0.800, "#f59e0b"),
    ("P5", 0.800, 3.500, "#f43f5e"),
)

CHANNEL_COLORS = (
    "#38bdf8", "#10b981", "#f59e0b", "#f43f5e",
    "#a78bfa", "#2dd4bf", "#fb923c", "#e879f9",
)

PALETTE = {
    "bg": "#0f172a",
    "surface": "#1e293b",
    "surface_alt": "#162032",
    "border": "#334155",
    "input_bg": "#0b1220",
    "fg": "#f8fafc",
    "fg_muted": "#94a3b8",
    "accent": "#10b981",
    "accent_hover": "#059669",
    "accent_fg": "#052e16",
    "secondary": "#0284c7",
    "secondary_hover": "#0369a1",
    "neutral_btn": "#334155",
    "neutral_hover": "#475569",
    "danger": "#dc2626",
    "danger_hover": "#b91c1c",
    "warn_bg": "#78350f",
    "warn_fg": "#fde68a",
    "ok_bg": "#064e3b",
    "ok_fg": "#6ee7b7",
    "err_bg": "#7f1d1d",
    "err_fg": "#fecaca",
    "disabled_bg": "#1e293b",
    "disabled_fg": "#64748b",
    "log_bg": "#090f1d",
    "log_fg": "#e2e8f0",
}

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
logger = logging.getLogger("LACEV_CAP")


# ----------------------------- UTILITIES -----------------------------

def resource_path(relative_path: str) -> str:
    """Resolve resource path compatibly with PyInstaller bundles and source runs."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(base, relative_path)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), relative_path)


def ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def list_serial_ports() -> list[str]:
    ports: list[str] = []
    if serial is not None:
        try:
            ports = [p.device for p in list_ports.comports()]
        except Exception:
            ports = []
    if "SIMULATE" not in ports:
        ports.insert(0, "SIMULATE")
    return ports


def compute_mains_alias_hz(fs_hz: float, mains_hz: float) -> float:
    """
    Computes the folded (aliased) frequency of powerline mains noise (50/60 Hz)
    at a given sampling frequency fs_hz: f_alias = |f_mains - round(f_mains / fs) * fs|.
    """
    if fs_hz <= 0.0 or not math.isfinite(fs_hz):
        return float("nan")
    nyq = 0.5 * fs_hz
    if mains_hz <= nyq:
        return mains_hz
    folded = abs(mains_hz - round(mains_hz / fs_hz) * fs_hz)
    return min(folded, nyq)


def sanitize_filename(name: str, fallback: str = "measurement") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-]+", "_", (name or "").strip()).strip("_")
    return cleaned if cleaned else fallback


# ----------------------------- AUTOMATIC HZ TRACKER -----------------------------

class SamplingRateEstimator:
    """
    Estimates actual sensor sampling rate (Hz), inter-sample jitter (ms),
    and packet integrity from live monotonic arrival timestamps.
    """

    def __init__(self, window_size: int = 256):
        self._lock = threading.Lock()
        self._mono_ts: deque[float] = deque(maxlen=window_size)
        self._dt_samples: deque[float] = deque(maxlen=window_size)
        self._all_hz_readings: list[float] = []
        self._total_packets = 0
        self._bad_packets = 0
        self._detected_channels = 0
        self._last_hz_snapshot_time = 0.0

    def reset(self) -> None:
        with self._lock:
            self._mono_ts.clear()
            self._dt_samples.clear()
            self._all_hz_readings.clear()
            self._total_packets = 0
            self._bad_packets = 0
            self._detected_channels = 0
            self._last_hz_snapshot_time = 0.0

    def record_packet(self, mono_t: float, n_values: int, has_nan: bool) -> None:
        with self._lock:
            if self._mono_ts:
                dt = mono_t - self._mono_ts[-1]
                if dt > 1e-6:
                    self._dt_samples.append(dt)
            self._mono_ts.append(mono_t)
            self._total_packets += 1
            if has_nan:
                self._bad_packets += 1
            if n_values > 0:
                self._detected_channels = n_values

            # Periodic snapshot for session-wide median Hz summary
            if (mono_t - self._last_hz_snapshot_time) >= 2.0 and len(self._mono_ts) >= 5:
                span = self._mono_ts[-1] - self._mono_ts[0]
                if span > 0.0:
                    self._all_hz_readings.append((len(self._mono_ts) - 1) / span)
                self._last_hz_snapshot_time = mono_t

    def get_stats(self) -> dict:
        with self._lock:
            n_ts = len(self._mono_ts)
            if n_ts < 2:
                return {
                    "hz": 0.0,
                    "hz_median_session": 0.0,
                    "jitter_ms": 0.0,
                    "total_packets": self._total_packets,
                    "bad_packets": self._bad_packets,
                    "detected_channels": self._detected_channels,
                }
            span = self._mono_ts[-1] - self._mono_ts[0]
            hz = ((n_ts - 1) / span) if span > 0.0 else 0.0

            if len(self._dt_samples) >= 3:
                dt_arr = np.fromiter(self._dt_samples, dtype=np.float64)
                jitter_ms = float(np.std(dt_arr) * 1000.0)
            else:
                jitter_ms = 0.0

            hz_med = float(np.median(self._all_hz_readings)) if self._all_hz_readings else hz
            return {
                "hz": float(hz),
                "hz_median_session": hz_med,
                "jitter_ms": jitter_ms,
                "total_packets": self._total_packets,
                "bad_packets": self._bad_packets,
                "detected_channels": self._detected_channels,
            }


# ----------------------------- THREAD: SERIAL READER -----------------------------

class SerialReader(threading.Thread):
    """
    Reads lines from a serial port (or built-in simulator), auto-tracks the true
    arrival Hz via SamplingRateEstimator, and fans out (ts_epoch, mono_t, vals)
    to downstream queues.
    """

    FLOAT_RE = re.compile(r"[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?")

    def __init__(
        self,
        port: str,
        baudrate: int,
        num_channels: int,
        out_queues,
        stop_event: threading.Event,
        rate_estimator: SamplingRateEstimator,
        status_cb=None,
        sim_hz: float = DEFAULT_SIM_HZ,
    ):
        super().__init__(daemon=True)
        self.port = port
        self.baudrate = int(baudrate)
        self.num_channels = max(1, min(int(num_channels), MAX_CHANNELS))
        self.out_queues = list(out_queues) if isinstance(out_queues, (list, tuple)) else [out_queues]
        self.stop_event = stop_event
        self.rate_estimator = rate_estimator
        self.status_cb = status_cb
        self.sim_hz = max(1.0, float(sim_hz))
        self._ser = None
        self._simulate = False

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

    def connect(self) -> bool:
        if str(self.port).upper() in ("SIM", "SIMULATE"):
            self._simulate = True
            self._set_status(f"Modo simulado ativo ({self.sim_hz:.1f} Hz alvo)")
            return True
        if serial is None:
            self._set_status("Erro: pyserial nao instalado")
            return False
        try:
            self._ser = serial.Serial(self.port, self.baudrate, timeout=1.0)
            try:
                self._ser.reset_input_buffer()
            except Exception:
                pass
            logger.info("Connected to serial port %s @ %d baud", self.port, self.baudrate)
            self._set_status(f"Conectado: {self.port} ({self.baudrate} baud)")
            return True
        except Exception as e:
            logger.warning("Serial connection failure: %s", e)
            self._set_status(f"Erro de conexao: {e}")
            return False

    def close(self) -> None:
        try:
            if self._ser and getattr(self._ser, "is_open", False):
                self._ser.close()
        except Exception:
            pass

    def _parse_line_to_values(self, text: str) -> tuple[list[float], int]:
        nums = self.FLOAT_RE.findall(text)
        n_detected = len(nums)
        vals: list[float] = []
        if nums:
            for i in range(self.num_channels):
                if i < n_detected:
                    try:
                        vals.append(float(nums[i]))
                    except Exception:
                        vals.append(float("nan"))
                else:
                    vals.append(float("nan"))
            return vals, n_detected

        parts = [p for p in re.split(r"[,\t; ]+", text.strip()) if p]
        n_detected = len(parts)
        for i in range(self.num_channels):
            try:
                vals.append(float(parts[i]))
            except Exception:
                vals.append(float("nan"))
        return vals, n_detected

    def run(self) -> None:
        recon_delay = 1.5
        ok = self.connect()
        while not ok and not self.stop_event.is_set():
            if self.stop_event.wait(recon_delay):
                return
            ok = self.connect()
        if not ok:
            self._set_status("Nao foi possivel abrir a porta serial")
            return

        if self._simulate:
            self._set_status("Simulacao iniciada")
            period = 1.0 / self.sim_hz
            t0_mono = time.perf_counter()
            sample_idx = 0
            while not self.stop_event.is_set():
                target = t0_mono + sample_idx * period
                now_m = time.perf_counter()
                sleep_s = target - now_m
                if sleep_s > 0.001:
                    time.sleep(sleep_s)
                mono_t = time.perf_counter()
                ts = time.time()
                elapsed = mono_t - t0_mono
                vals = []
                for i in range(self.num_channels):
                    # Synthetic plant-like slow + meso + fast components (P2, P3, P4)
                    v = (
                        60.0 * math.sin(2.0 * math.pi * (0.025 + 0.005 * i) * elapsed)
                        + 35.0 * math.sin(2.0 * math.pi * (0.12 + 0.04 * i) * elapsed)
                        + 15.0 * math.sin(2.0 * math.pi * (0.45 + 0.15 * i) * elapsed)
                        + random.gauss(0.0, 5.0)
                    )
                    vals.append(v)
                self.rate_estimator.record_packet(mono_t, self.num_channels, False)
                self._put_item_to_queues((ts, mono_t, vals))
                sample_idx += 1
            self._set_status("Simulacao encerrada")
            return

        self._set_status("Leitura serial iniciada (detectando Hz...)")
        while not self.stop_event.is_set():
            try:
                line = self._ser.readline()
                if not line:
                    continue
                text = line.decode(errors="replace").strip()
                if not text:
                    continue
                vals, n_det = self._parse_line_to_values(text)
                mono_t = time.perf_counter()
                ts = time.time()
                has_nan = any(not math.isfinite(v) for v in vals)
                self.rate_estimator.record_packet(mono_t, n_det, has_nan)
                self._put_item_to_queues((ts, mono_t, vals))
            except Exception as e:
                if self.stop_event.is_set():
                    break
                logger.exception("Serial reading error: %s", e)
                self._set_status("Erro de leitura serial - reconectando...")
                self.close()
                if self.stop_event.wait(recon_delay):
                    break
                self.connect()

        self.close()
        self._set_status("Leitura serial encerrada")


# ----------------------------- THREAD: CHUNK CSV WRITER -----------------------------

class ChunkWriter(threading.Thread):
    """
    Consumes write_queue and writes buffered chunks safely to per-channel CSV files.
    Supports both standard LACEV-App-Cap layout (<base>/<run>/<ch>/*.csv) and direct
    LacevApp v4 layout (<base>/raw/<measure_name>/*.csv).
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
        self.status_cb = status_cb

        self.buffers = [deque() for _ in range(self.num_channels)]
        self.last_flush = time.time()
        self.file_handles = [None] * self.num_channels
        self.csv_writers = [None] * self.num_channels
        self.output_paths: list[str] = []
        self.total_written = 0
        self._open_files()

    def _set_status(self, msg: str) -> None:
        if self.status_cb:
            try:
                self.status_cb(msg)
            except Exception:
                pass

    def _open_files(self) -> None:
        tsstr = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        for i, ch in enumerate(self.channel_names):
            ch_safe = sanitize_filename(ch, f"C{i+1}")
            if self.lacev_v4_layout:
                # Directly consumable by LacevApp v4: <base_dir>/raw/<Class>/...
                target_dir = self.run_dir
                ensure_dir(target_dir)
                fname = f"{self.run_name}_{ch_safe}_{tsstr}.csv"
            else:
                target_dir = os.path.join(self.run_dir, ch_safe)
                ensure_dir(target_dir)
                fname = f"{self.run_name}_{ch_safe}_{tsstr}.csv"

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
        self._set_status(f"Arquivos prontos ({self.num_channels} canais)")

    def _flush(self, force: bool = False) -> None:
        now = time.time()
        est_hz = max(10.0, self.rate_estimator.get_stats()["hz"])
        dynamic_chunk_rows = int(est_hz * 8.0)

        if not force and (now - self.last_flush) < FLUSH_INTERVAL_SECONDS:
            if all(len(b) < dynamic_chunk_rows for b in self.buffers):
                return

        wrote_any = False
        for i, b in enumerate(self.buffers):
            if not b:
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
                        self.buffers[i].append((ts, vals[i]))
                except queue.Empty:
                    pass
                except Exception:
                    logger.exception("Error receiving item for recording")
                self._flush()
            self._flush(force=True)
        finally:
            for f in self.file_handles:
                try:
                    if f:
                        f.close()
                except Exception:
                    pass
            self._set_status(f"Gravacao finalizada ({self.total_written} linhas salvas)")


# ----------------------------- MAIN MODERN UI -----------------------------

class LACEVAppCapUI:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("LACEV-App-Cap - Plant Electrome Capture")
        self.root.geometry("1120x800")
        self.root.minsize(860, 640)
        self.root.configure(bg=PALETTE["bg"])

        self._load_window_icon()

        self.stop_event = threading.Event()
        self.rate_estimator = SamplingRateEstimator(window_size=256)

        # Worker references
        self.serial_thread: SerialReader | None = None
        self.writer_thread: ChunkWriter | None = None
        self.serial_stop: threading.Event | None = None
        self.writer_stop: threading.Event | None = None

        # Capture state
        self.is_capturing = False
        self.capture_start_wall: float | None = None
        self.capture_end_wall: float | None = None
        self.active_run_dir: str | None = None
        self.active_meta_dir: str | None = None
        self.active_run_name: str | None = None
        self.active_events: list[dict] = []
        self.event_marker_times: deque[float] = deque(maxlen=64)

        # Rolling buffers (protected by buffer_lock, dynamically resized to detected Hz)
        self._buffer_lock = threading.Lock()
        self.active_channels = DEFAULT_CHANNELS
        self.plot_buffers = [deque(maxlen=1200) for _ in range(MAX_CHANNELS)]
        self.plot_time_buf: deque[float] = deque(maxlen=1200)
        self._current_buf_maxlen = 1200

        # Thread-safe UI queues (ZERO direct widget mutation from worker threads)
        self.log_queue: queue.Queue[str] = queue.Queue()
        self.ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()

        # Timer IDs (prevents duplicate timer loops!)
        self._port_refresh_job = None
        self._plot_job = None
        self._metrics_job = None
        self._queue_job = None

        # UI variables
        self.port_var = tk.StringVar()
        self.baud_var = tk.StringVar(value=str(DEFAULT_BAUDRATE))
        self.channels_var = tk.StringVar(value=str(DEFAULT_CHANNELS))
        self.duration_var = tk.StringVar(value="1")
        self.repeats_var = tk.StringVar(value="1")
        self.measure_name_var = tk.StringVar(value="measurement")
        self.dir_var = tk.StringVar(value=os.getcwd())
        self.channel_names_var = tk.StringVar(value="C1,C2,C3,C4")
        self.mains_var = tk.StringVar(value="60 Hz (America)")
        self.graph_sec_var = tk.StringVar(value="10")
        self.view_mode_var = tk.StringVar(value="Waveform")
        self.lacev_v4_mode_var = tk.BooleanVar(value=False)
        self.event_label_var = tk.StringVar(value="Stimulus_On")

        # Live telemetry variables
        self.status_var = tk.StringVar(value="Pronto para captura.")
        self.countdown_var = tk.StringVar(value="--:--")
        self.hz_badge_var = tk.StringVar(value="Sensor Hz: aguardando sinal...")
        self.alias_badge_var = tk.StringVar(value="Aliasing: --")
        self.packets_var = tk.StringVar(value="Pacotes: 0 | Erros: 0 | Jitter: -- ms")
        self.ch_health_var = tk.StringVar(value="Qualidade por canal: aguardando captura")

        # Per-channel visibility toggles
        self.ch_visible_vars = [tk.BooleanVar(value=True) for _ in range(MAX_CHANNELS)]

        self._configure_styles()
        self._build_ui()
        self._setup_plot()
        self._refresh_ports_once()
        self._schedule_port_refresh()

        self._log("LACEV-App-Cap inicializado | Deteccao automatica de Hz e auditoria de aliasing LACEV v1.0 ativas.")
        self._queue_job = self.root.after(40, self._drain_ui_queues)
        self._plot_job = self.root.after(GRAPH_UPDATE_MS, self._schedule_plot_update)
        self._metrics_job = self.root.after(METRICS_UPDATE_MS, self._schedule_metrics_update)

    def _load_window_icon(self) -> None:
        try:
            ico_path = resource_path("lacev-App.ico")
            png_path = resource_path("lacev-App.png")
            if platform.system() == "Windows" and os.path.exists(ico_path):
                self.root.iconbitmap(ico_path)
            elif os.path.exists(png_path):
                self._icon_photo = tk.PhotoImage(file=png_path)
                self.root.iconphoto(True, self._icon_photo)
        except Exception:
            pass

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        base_font = ("DejaVu Sans", 9)
        bold_font = ("DejaVu Sans", 9, "bold")
        title_font = ("DejaVu Sans", 14, "bold")
        card_title = ("DejaVu Sans", 10, "bold")

        style.configure(".", background=PALETTE["bg"], foreground=PALETTE["fg"], font=base_font)
        style.configure("App.TFrame", background=PALETTE["bg"])
        style.configure("Header.TFrame", background=PALETTE["surface"])
        style.configure("Card.TFrame", background=PALETTE["surface"])
        style.configure("SubCard.TFrame", background=PALETTE["surface_alt"])

        style.configure("HeaderTitle.TLabel", background=PALETTE["surface"], foreground=PALETTE["fg"], font=title_font)
        style.configure("HeaderSub.TLabel", background=PALETTE["surface"], foreground=PALETTE["fg_muted"], font=("DejaVu Sans", 8))
        style.configure("CardTitle.TLabel", background=PALETTE["surface"], foreground=PALETTE["accent"], font=card_title)
        style.configure("Card.TLabel", background=PALETTE["surface"], foreground=PALETTE["fg"], font=base_font)
        style.configure("CardMuted.TLabel", background=PALETTE["surface"], foreground=PALETTE["fg_muted"], font=("DejaVu Sans", 8))
        style.configure("SubCard.TLabel", background=PALETTE["surface_alt"], foreground=PALETTE["fg_muted"], font=("DejaVu Sans", 8, "bold"))
        style.configure("Countdown.TLabel", background=PALETTE["surface"], foreground=PALETTE["accent"], font=("DejaVu Sans Mono", 10, "bold"))

        style.configure(
            "Modern.TEntry",
            fieldbackground=PALETTE["input_bg"],
            foreground=PALETTE["fg"],
            insertcolor=PALETTE["accent"],
            bordercolor=PALETTE["border"],
            lightcolor=PALETTE["border"],
            darkcolor=PALETTE["border"],
            padding=(6, 4),
        )
        style.map(
            "Modern.TEntry",
            fieldbackground=[("readonly", PALETTE["surface_alt"]), ("disabled", PALETTE["surface_alt"])],
            foreground=[("readonly", PALETTE["fg_muted"]), ("disabled", PALETTE["disabled_fg"])],
            bordercolor=[("focus", PALETTE["accent"])],
        )

        style.configure(
            "Modern.TCombobox",
            fieldbackground=PALETTE["input_bg"],
            background=PALETTE["neutral_btn"],
            foreground=PALETTE["fg"],
            arrowcolor=PALETTE["fg"],
            bordercolor=PALETTE["border"],
            padding=(6, 4),
        )
        style.map(
            "Modern.TCombobox",
            fieldbackground=[("readonly", PALETTE["input_bg"]), ("disabled", PALETTE["surface_alt"])],
            foreground=[("readonly", PALETTE["fg"]), ("disabled", PALETTE["disabled_fg"])],
            selectbackground=[("readonly", PALETTE["input_bg"])],
            selectforeground=[("readonly", PALETTE["fg"])],
        )
        self.root.option_add("*TCombobox*Listbox.background", PALETTE["surface"])
        self.root.option_add("*TCombobox*Listbox.foreground", PALETTE["fg"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", PALETTE["accent"])
        self.root.option_add("*TCombobox*Listbox.selectForeground", PALETTE["accent_fg"])

        style.configure(
            "Card.TCheckbutton",
            background=PALETTE["surface"],
            foreground=PALETTE["fg"],
            indicatorcolor=PALETTE["input_bg"],
            padding=(4, 2),
        )
        style.map(
            "Card.TCheckbutton",
            background=[("active", PALETTE["surface"])],
            indicatorcolor=[("selected", PALETTE["accent"])],
        )

        style.configure(
            "SubCard.TCheckbutton",
            background=PALETTE["surface_alt"],
            foreground=PALETTE["fg"],
            indicatorcolor=PALETTE["input_bg"],
            padding=(4, 2),
        )
        style.map(
            "SubCard.TCheckbutton",
            background=[("active", PALETTE["surface_alt"])],
            indicatorcolor=[("selected", PALETTE["accent"])],
        )

        style.configure(
            "Primary.TButton",
            background=PALETTE["accent"],
            foreground=PALETTE["accent_fg"],
            font=bold_font,
            borderwidth=0,
            padding=(12, 7),
        )
        style.map(
            "Primary.TButton",
            background=[("disabled", PALETTE["disabled_bg"]), ("active", PALETTE["accent_hover"])],
            foreground=[("disabled", PALETTE["disabled_fg"])],
        )

        style.configure(
            "Secondary.TButton",
            background=PALETTE["secondary"],
            foreground=PALETTE["fg"],
            font=bold_font,
            borderwidth=0,
            padding=(10, 6),
        )
        style.map(
            "Secondary.TButton",
            background=[("disabled", PALETTE["disabled_bg"]), ("active", PALETTE["secondary_hover"])],
            foreground=[("disabled", PALETTE["disabled_fg"])],
        )

        style.configure(
            "Neutral.TButton",
            background=PALETTE["neutral_btn"],
            foreground=PALETTE["fg"],
            font=bold_font,
            borderwidth=0,
            padding=(8, 5),
        )
        style.map(
            "Neutral.TButton",
            background=[("disabled", PALETTE["disabled_bg"]), ("active", PALETTE["neutral_hover"])],
            foreground=[("disabled", PALETTE["disabled_fg"])],
        )

        style.configure(
            "Danger.TButton",
            background=PALETTE["danger"],
            foreground=PALETTE["fg"],
            font=bold_font,
            borderwidth=0,
            padding=(12, 7),
        )
        style.map(
            "Danger.TButton",
            background=[("disabled", PALETTE["disabled_bg"]), ("active", PALETTE["danger_hover"])],
            foreground=[("disabled", PALETTE["disabled_fg"])],
        )

        style.configure(
            "Modern.Horizontal.TProgressbar",
            troughcolor=PALETTE["input_bg"],
            background=PALETTE["accent"],
            bordercolor=PALETTE["border"],
            thickness=10,
        )
        style.configure(
            "Modern.Vertical.TScrollbar",
            background=PALETTE["neutral_btn"],
            troughcolor=PALETTE["log_bg"],
            bordercolor=PALETTE["log_bg"],
            arrowcolor=PALETTE["fg_muted"],
            relief="flat",
        )

    def _make_card(self, parent, title: str, subtitle: str | None = None):
        outer = tk.Frame(parent, bg=PALETTE["surface"], highlightbackground=PALETTE["border"], highlightthickness=1)
        inner = ttk.Frame(outer, padding=(12, 10), style="Card.TFrame")
        inner.pack(fill=tk.BOTH, expand=True)

        hdr = ttk.Frame(inner, style="Card.TFrame")
        hdr.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(hdr, text=title, style="CardTitle.TLabel").pack(side=tk.LEFT)
        if subtitle:
            ttk.Label(hdr, text=subtitle, style="CardMuted.TLabel").pack(side=tk.RIGHT)

        body = ttk.Frame(inner, style="Card.TFrame")
        body.pack(fill=tk.BOTH, expand=True)
        return outer, body

    # ----------------------------- UI BUILD -----------------------------

    def _build_ui(self) -> None:
        container = ttk.Frame(self.root, style="App.TFrame")
        container.pack(fill=tk.BOTH, expand=True, padx=12, pady=10)

        # --- Header Banner ---
        hdr_outer = tk.Frame(container, bg=PALETTE["surface"], highlightbackground=PALETTE["border"], highlightthickness=1)
        hdr_outer.pack(fill=tk.X, pady=(0, 8))
        hdr = ttk.Frame(hdr_outer, padding=(12, 8), style="Header.TFrame")
        hdr.pack(fill=tk.X)

        left_h = ttk.Frame(hdr, style="Header.TFrame")
        left_h.pack(side=tk.LEFT)
        try:
            logo_file = resource_path("lacev-App.png")
            if os.path.exists(logo_file):
                im = Image.open(logo_file)
                ow, oh = im.size
                th = 46
                tw = max(1, int(ow * (th / oh)))
                im = im.resize((tw, th), Image.Resampling.LANCZOS)
                self.logo_img = ImageTk.PhotoImage(im)
                ttk.Label(left_h, image=self.logo_img, style="HeaderTitle.TLabel").pack(side=tk.LEFT, padx=(0, 12))
        except Exception:
            pass

        titles = ttk.Frame(left_h, style="Header.TFrame")
        titles.pack(side=tk.LEFT)
        ttk.Label(titles, text="LACEV-App-Cap", style="HeaderTitle.TLabel").pack(anchor="w")
        ttk.Label(
            titles,
            text="Plant Electrome Capture | Auto-Hz Detection & Aliasing Audit (LACEV v1.0)",
            style="HeaderSub.TLabel",
        ).pack(anchor="w")

        # Live Telemetry Badges (Right Header)
        right_h = ttk.Frame(hdr, style="Header.TFrame")
        right_h.pack(side=tk.RIGHT)

        badge_row = ttk.Frame(right_h, style="Header.TFrame")
        badge_row.pack(anchor="e")

        self.hz_badge = tk.Label(
            badge_row,
            textvariable=self.hz_badge_var,
            font=("DejaVu Sans Mono", 9, "bold"),
            bg=PALETTE["surface_alt"],
            fg=PALETTE["fg_muted"],
            padx=10,
            pady=4,
        )
        self.hz_badge.pack(side=tk.LEFT, padx=(0, 6))

        self.alias_badge = tk.Label(
            badge_row,
            textvariable=self.alias_badge_var,
            font=("DejaVu Sans", 8, "bold"),
            bg=PALETTE["surface_alt"],
            fg=PALETTE["fg_muted"],
            padx=10,
            pady=4,
        )
        self.alias_badge.pack(side=tk.LEFT)

        ttk.Label(right_h, textvariable=self.packets_var, style="HeaderSub.TLabel").pack(anchor="e", pady=(3, 0))

        # --- Settings & Controls Card ---
        cfg_card, cfg = self._make_card(container, "1. Acquisition Settings", "Serial, tempo, canais e formato de saida")
        cfg_card.pack(fill=tk.X, pady=(0, 8))

        for c_idx in (1, 3, 5, 7):
            cfg.columnconfigure(c_idx, weight=1)

        # Row 0: Port, Update, Baudrate, Channels, Mains
        ttk.Label(cfg, text="Port:", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 4), pady=3)
        port_box = ttk.Frame(cfg, style="Card.TFrame")
        port_box.grid(row=0, column=1, sticky="ew", padx=(0, 10), pady=3)
        port_box.columnconfigure(0, weight=1)
        self.port_cb = ttk.Combobox(port_box, textvariable=self.port_var, width=14, style="Modern.TCombobox")
        self.port_cb.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.btn_refresh = ttk.Button(port_box, text="Refresh", command=self._refresh_ports_once, style="Neutral.TButton")
        self.btn_refresh.grid(row=0, column=1, padx=(0, 4))
        self.btn_drivers = ttk.Button(port_box, text="Driver ESP32", command=self._install_esp32_drivers, style="Neutral.TButton")
        self.btn_drivers.grid(row=0, column=2)

        ttk.Label(cfg, text="Baudrate:", style="Card.TLabel").grid(row=0, column=2, sticky="w", padx=(0, 4), pady=3)
        self.baud_cb = ttk.Combobox(
            cfg, textvariable=self.baud_var, values=BAUDRATE_OPTIONS, state="readonly", width=10, style="Modern.TCombobox"
        )
        self.baud_cb.grid(row=0, column=3, sticky="ew", padx=(0, 10), pady=3)

        ttk.Label(cfg, text="Channels (1-8):", style="Card.TLabel").grid(row=0, column=4, sticky="w", padx=(0, 4), pady=3)
        self.ch_spin = ttk.Combobox(
            cfg, textvariable=self.channels_var, values=[str(i) for i in range(1, MAX_CHANNELS + 1)],
            state="readonly", width=6, style="Modern.TCombobox"
        )
        self.ch_spin.grid(row=0, column=5, sticky="ew", padx=(0, 10), pady=3)

        ttk.Label(cfg, text="Mains:", style="Card.TLabel").grid(row=0, column=6, sticky="w", padx=(0, 4), pady=3)
        ttk.Combobox(
            cfg, textvariable=self.mains_var, values=["60 Hz (America)", "50 Hz (Europe)"],
            state="readonly", width=14, style="Modern.TCombobox"
        ).grid(row=0, column=7, sticky="ew", pady=3)

        # Row 1: Duration, Repetitions, Analysis Name, Graph Window
        ttk.Label(cfg, text="Time (min):", style="Card.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 4), pady=3)
        ttk.Entry(cfg, textvariable=self.duration_var, width=8, style="Modern.TEntry").grid(row=1, column=1, sticky="ew", padx=(0, 10), pady=3)

        ttk.Label(cfg, text="Repetitions:", style="Card.TLabel").grid(row=1, column=2, sticky="w", padx=(0, 4), pady=3)
        ttk.Entry(cfg, textvariable=self.repeats_var, width=8, style="Modern.TEntry").grid(row=1, column=3, sticky="ew", padx=(0, 10), pady=3)

        ttk.Label(cfg, text="Analysis Name:", style="Card.TLabel").grid(row=1, column=4, sticky="w", padx=(0, 4), pady=3)
        ttk.Entry(cfg, textvariable=self.measure_name_var, width=16, style="Modern.TEntry").grid(row=1, column=5, sticky="ew", padx=(0, 10), pady=3)

        ttk.Label(cfg, text="Plot Window (s):", style="Card.TLabel").grid(row=1, column=6, sticky="w", padx=(0, 4), pady=3)
        ttk.Combobox(
            cfg, textvariable=self.graph_sec_var, values=["5", "10", "30", "60"],
            state="readonly", width=8, style="Modern.TCombobox"
        ).grid(row=1, column=7, sticky="ew", pady=3)

        # Row 2: Channel names + Save folder + LacevApp v4 mode
        ttk.Label(cfg, text="Channel Names:", style="Card.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 4), pady=3)
        ttk.Entry(cfg, textvariable=self.channel_names_var, style="Modern.TEntry").grid(
            row=2, column=1, columnspan=3, sticky="ew", padx=(0, 10), pady=3
        )

        ttk.Label(cfg, text="Save Folder:", style="Card.TLabel").grid(row=2, column=4, sticky="w", padx=(0, 4), pady=3)
        dir_box = ttk.Frame(cfg, style="Card.TFrame")
        dir_box.grid(row=2, column=5, columnspan=3, sticky="ew", pady=3)
        dir_box.columnconfigure(0, weight=1)
        ttk.Entry(dir_box, textvariable=self.dir_var, state="readonly", style="Modern.TEntry").grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.btn_browse = ttk.Button(dir_box, text="Save to...", command=self._choose_dir, style="Neutral.TButton")
        self.btn_browse.grid(row=0, column=1)

        # Row 3: Action buttons + Event marker + LacevApp v4 direct layout checkbox
        act_row = ttk.Frame(cfg, style="Card.TFrame")
        act_row.grid(row=3, column=0, columnspan=8, sticky="ew", pady=(8, 0))

        self.start_btn = ttk.Button(act_row, text="Start Capture", command=self.start_capture, style="Primary.TButton")
        self.start_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.stop_btn = ttk.Button(act_row, text="Stop Capture", command=self.stop_capture, state=tk.DISABLED, style="Danger.TButton")
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 14))

        ttk.Label(act_row, text="Event Marker:", style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 4))
        self.event_cb = ttk.Combobox(
            act_row,
            textvariable=self.event_label_var,
            values=["Baseline_Start", "Baseline_End", "Stimulus_On", "Stimulus_Off", "Watering", "Light_On", "Light_Off", "Artifact"],
            width=15,
            style="Modern.TCombobox",
        )
        self.event_cb.pack(side=tk.LEFT, padx=(0, 4))
        self.mark_btn = ttk.Button(act_row, text="Mark Event", command=self.mark_event, state=tk.DISABLED, style="Secondary.TButton")
        self.mark_btn.pack(side=tk.LEFT, padx=(0, 14))

        self.chk_v4 = ttk.Checkbutton(
            act_row,
            text="Salvar no formato LacevApp v4 (raw/<Analysis Name>/)",
            variable=self.lacev_v4_mode_var,
            style="Card.TCheckbutton",
        )
        self.chk_v4.pack(side=tk.RIGHT)

        # --- Real-Time Plot & Signal QA Card ---
        plot_card, plot_body = self._make_card(container, "2. Real-Time Monitor", "Waveform / Live PSD (P2-P5)")
        plot_card.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        plot_toolbar = ttk.Frame(plot_body, padding=(8, 4), style="SubCard.TFrame")
        plot_toolbar.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(plot_toolbar, text="View:", style="SubCard.TLabel").pack(side=tk.LEFT, padx=(0, 6))
        ttk.Combobox(
            plot_toolbar, textvariable=self.view_mode_var,
            values=["Waveform", "Live PSD (P2-P5)"], state="readonly", width=16, style="Modern.TCombobox"
        ).pack(side=tk.LEFT, padx=(0, 14))

        ttk.Label(plot_toolbar, text="Channels:", style="SubCard.TLabel").pack(side=tk.LEFT, padx=(0, 4))
        self.ch_toggle_frame = ttk.Frame(plot_toolbar, style="SubCard.TFrame")
        self.ch_toggle_frame.pack(side=tk.LEFT)
        self.ch_checkbuttons: list[ttk.Checkbutton] = []
        for i in range(MAX_CHANNELS):
            cb = ttk.Checkbutton(
                self.ch_toggle_frame, text=f"C{i+1}", variable=self.ch_visible_vars[i], style="SubCard.TCheckbutton"
            )
            self.ch_checkbuttons.append(cb)
        self._rebuild_channel_toggles(DEFAULT_CHANNELS, ["C1", "C2", "C3", "C4"])

        ttk.Label(plot_toolbar, textvariable=self.ch_health_var, style="SubCard.TLabel").pack(side=tk.RIGHT, padx=(8, 0))

        self.plot_host = ttk.Frame(plot_body, style="Card.TFrame")
        self.plot_host.pack(fill=tk.BOTH, expand=True)

        # --- Status, Progress & Log Card ---
        log_card, log_body = self._make_card(container, "3. Status & Log", "Eventos e progresso")
        log_card.pack(fill=tk.X)

        st_row = ttk.Frame(log_body, style="Card.TFrame")
        st_row.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(st_row, textvariable=self.status_var, style="Card.TLabel").pack(side=tk.LEFT)
        ttk.Label(st_row, textvariable=self.countdown_var, style="Countdown.TLabel").pack(side=tk.RIGHT)

        self.progress = ttk.Progressbar(log_body, mode="determinate", style="Modern.Horizontal.TProgressbar")
        self.progress.pack(fill=tk.X, pady=(0, 6))

        log_frame = ttk.Frame(log_body, style="Card.TFrame")
        log_frame.pack(fill=tk.X)
        self.log_text = tk.Text(
            log_frame,
            height=5,
            state=tk.DISABLED,
            wrap="word",
            bg=PALETTE["log_bg"],
            fg=PALETTE["log_fg"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=PALETTE["border"],
            font=("DejaVu Sans Mono", 8),
            padx=6,
            pady=4,
        )
        sb = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview, style="Modern.Vertical.TScrollbar")
        self.log_text.config(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

    def _rebuild_channel_toggles(self, n_channels: int, names: list[str]) -> None:
        for i, cb in enumerate(self.ch_checkbuttons):
            cb.pack_forget()
            if i < n_channels:
                label = names[i] if i < len(names) else f"C{i+1}"
                cb.config(text=label)
                cb.pack(side=tk.LEFT, padx=3)

    # ----------------------------- THREAD-SAFE UI QUEUES -----------------------------

    def _log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_queue.put(f"[{ts}] {msg}")
        logger.info(msg)

    def _set_status(self, msg: str) -> None:
        self.ui_queue.put(("status", str(msg)))
        self._log(msg)

    def _set_status_silent(self, msg: str) -> None:
        """Updates status label without flooding the log text widget."""
        self.ui_queue.put(("status", str(msg)))

    def _set_buttons_state(self, capturing: bool) -> None:
        self.ui_queue.put(("buttons", bool(capturing)))

    def _set_progress(self, value: float, countdown_text: str | None = None) -> None:
        self.ui_queue.put(("progress", (float(value), countdown_text)))

    def _drain_ui_queues(self) -> None:
        # 1. Batch log inserts & cap maximum retained lines to avoid memory growth in 24h runs
        batch: list[str] = []
        for _ in range(150):
            try:
                batch.append(self.log_queue.get_nowait())
            except queue.Empty:
                break

        if batch:
            try:
                self.log_text.config(state=tk.NORMAL)
                self.log_text.insert(tk.END, "\n".join(batch) + "\n")
                line_count = int(self.log_text.index("end-1c").split(".")[0])
                if line_count > MAX_LOG_LINES:
                    excess = line_count - MAX_LOG_LINES
                    self.log_text.delete("1.0", f"{excess}.0")
                self.log_text.see(tk.END)
                self.log_text.config(state=tk.DISABLED)
            except Exception:
                pass

        # 2. Drain UI state updates
        latest_status = None
        latest_progress = None
        latest_buttons = None
        while True:
            try:
                kind, payload = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                latest_status = payload
            elif kind == "progress":
                latest_progress = payload
            elif kind == "buttons":
                latest_buttons = payload

        if latest_status is not None:
            self.status_var.set(latest_status)

        if latest_progress is not None:
            val, cd = latest_progress
            self.progress["value"] = max(0.0, min(100.0, val))
            if cd is not None:
                self.countdown_var.set(cd)

        if latest_buttons is not None:
            if latest_buttons:
                self.start_btn.config(state=tk.DISABLED)
                self.stop_btn.config(state=tk.NORMAL)
                self.mark_btn.config(state=tk.NORMAL)
                self.port_cb.config(state=tk.DISABLED)
                self.baud_cb.config(state=tk.DISABLED)
                self.ch_spin.config(state=tk.DISABLED)
                self.btn_browse.config(state=tk.DISABLED)
                self.chk_v4.config(state=tk.DISABLED)
            else:
                self.start_btn.config(state=tk.NORMAL)
                self.stop_btn.config(state=tk.DISABLED)
                self.mark_btn.config(state=tk.DISABLED)
                self.port_cb.config(state="normal")
                self.baud_cb.config(state="readonly")
                self.ch_spin.config(state="readonly")
                self.btn_browse.config(state=tk.NORMAL)
                self.chk_v4.config(state=tk.NORMAL)

        self._queue_job = self.root.after(40, self._drain_ui_queues)

    # ----------------------------- PLOTTING & LIVE METRICS -----------------------------

    def _setup_plot(self) -> None:
        self.fig = Figure(figsize=(10, 4.0), dpi=100, facecolor=PALETTE["surface"])
        self.ax = self.fig.add_subplot(111)
        self._style_axes()
        self.lines = []
        for i in range(MAX_CHANNELS):
            line, = self.ax.plot([], [], label=f"C{i+1}", linewidth=1.2, color=CHANNEL_COLORS[i])
            self.lines.append(line)

        self.canvas = FigureCanvasTkAgg(self.fig, master=self.plot_host)
        self.canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)

    def _style_axes(self) -> None:
        self.ax.set_facecolor(PALETTE["input_bg"])
        self.ax.tick_params(colors=PALETTE["fg_muted"], labelsize=8)
        for spine in self.ax.spines.values():
            spine.set_color(PALETTE["border"])
        self.ax.xaxis.label.set_color(PALETTE["fg"])
        self.ax.yaxis.label.set_color(PALETTE["fg"])
        self.ax.title.set_color(PALETTE["fg"])
        self.ax.grid(color=PALETTE["border"], alpha=0.35, linestyle="--", linewidth=0.6)

    def _get_graph_seconds(self) -> float:
        try:
            return max(2.0, float(self.graph_sec_var.get()))
        except Exception:
            return 10.0

    def _get_mains_hz(self) -> float:
        return 50.0 if "50" in self.mains_var.get() else 60.0

    def _ensure_buffer_capacity(self, detected_hz: float) -> None:
        """Dynamically resizes rolling plot buffers to match the auto-detected sensor Hz."""
        graph_s = self._get_graph_seconds()
        eff_hz = detected_hz if detected_hz >= 1.0 else DEFAULT_SIM_HZ
        desired = max(200, min(60000, int(math.ceil(eff_hz * graph_s * 1.15))))
        if abs(desired - self._current_buf_maxlen) > max(50, int(0.15 * self._current_buf_maxlen)):
            with self._buffer_lock:
                self.plot_time_buf = deque(self.plot_time_buf, maxlen=desired)
                self.plot_buffers = [deque(b, maxlen=desired) for b in self.plot_buffers]
                self._current_buf_maxlen = desired

    def _schedule_metrics_update(self) -> None:
        stats = self.rate_estimator.get_stats()
        hz = stats["hz"]
        jitter_ms = stats["jitter_ms"]
        total_p = stats["total_packets"]
        bad_p = stats["bad_packets"]
        det_ch = stats["detected_channels"]

        if self.is_capturing and hz > 0.0:
            self._ensure_buffer_capacity(hz)
            self.hz_badge_var.set(f"Sensor Hz: {hz:.2f} Hz (auto)")
            self.hz_badge.config(bg=PALETTE["ok_bg"], fg=PALETTE["ok_fg"])

            mains_hz = self._get_mains_hz()
            f_alias = compute_mains_alias_hz(hz, mains_hz)
            if hz < 10.0:
                self.alias_badge_var.set(f"ALERTA fs baixa (<10 Hz) | Alias {f_alias:.2f} Hz")
                self.alias_badge.config(bg=PALETTE["err_bg"], fg=PALETTE["err_fg"])
            elif f_alias <= 3.5:
                self.alias_badge_var.set(f"ALERTA Alias {int(mains_hz)}Hz -> {f_alias:.2f} Hz (em P1-P5!)")
                self.alias_badge.config(bg=PALETTE["err_bg"], fg=PALETTE["err_fg"])
            elif f_alias <= 5.5:
                self.alias_badge_var.set(f"Alias {int(mains_hz)}Hz -> {f_alias:.2f} Hz (>3.5 Hz OK)")
                self.alias_badge.config(bg=PALETTE["warn_bg"], fg=PALETTE["warn_fg"])
            else:
                self.alias_badge_var.set(f"Espectro P0-P5 Limpo (Alias {f_alias:.1f} Hz)")
                self.alias_badge.config(bg=PALETTE["ok_bg"], fg=PALETTE["ok_fg"])

            ch_note = f" | Canais lidos: {det_ch}" if det_ch else ""
            self.packets_var.set(f"Pacotes: {total_p:,} | Invalidos: {bad_p} | Jitter: {jitter_ms:.2f} ms{ch_note}")

            # Per-channel live signal health check (flatline / extreme spike detection)
            with self._buffer_lock:
                n_ch = self.active_channels
                health_parts = []
                for i in range(n_ch):
                    buf = self.plot_buffers[i]
                    if len(buf) < 10:
                        continue
                    arr = np.fromiter(buf, dtype=np.float64)
                    finite = arr[np.isfinite(arr)]
                    if finite.size < 5:
                        health_parts.append(f"C{i+1}: NaN")
                        continue
                    std_v = float(np.std(finite))
                    med = float(np.median(finite))
                    mad = float(np.median(np.abs(finite - med))) + 1e-9
                    spikes = int(np.sum(np.abs(finite - med) > SPIKE_MAD_MULT * mad))
                    if std_v < 1e-6:
                        health_parts.append(f"C{i+1}: FLATLINE")
                    elif spikes > max(3, int(0.05 * finite.size)):
                        health_parts.append(f"C{i+1}: SPIKES({spikes})")
                    else:
                        health_parts.append(f"C{i+1}: OK(sd={std_v:.1f})")
                if health_parts:
                    self.ch_health_var.set(" | ".join(health_parts))
        elif not self.is_capturing:
            if total_p == 0:
                self.hz_badge_var.set("Sensor Hz: aguardando sinal...")
                self.hz_badge.config(bg=PALETTE["surface_alt"], fg=PALETTE["fg_muted"])
                self.alias_badge_var.set("Aliasing: --")
                self.alias_badge.config(bg=PALETTE["surface_alt"], fg=PALETTE["fg_muted"])

        # Update countdown & progress smoothly without spamming log
        if self.is_capturing and self.capture_start_wall and self.capture_end_wall:
            now_w = time.time()
            total = max(self.capture_end_wall - self.capture_start_wall, 0.001)
            remaining = max(self.capture_end_wall - now_w, 0.0)
            perc = (1.0 - remaining / total) * 100.0
            mins, secs = divmod(int(remaining), 60)
            hrs, mins = divmod(mins, 60)
            cd_str = f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs > 0 else f"{mins:02d}:{secs:02d}"
            self._set_progress(perc, f"Restante: {cd_str} ({perc:.1f}%)")
            self._set_status_silent(f"Capturando em tempo real ({hz:.1f} Hz) - restante {cd_str}")

        self._metrics_job = self.root.after(METRICS_UPDATE_MS, self._schedule_metrics_update)

    def _schedule_plot_update(self) -> None:
        self._update_plot()
        self._plot_job = self.root.after(GRAPH_UPDATE_MS, self._schedule_plot_update)

    def _get_channel_names_list(self, n_ch: int) -> list[str]:
        names = [c.strip() for c in self.channel_names_var.get().split(",") if c.strip()]
        while len(names) < n_ch:
            names.append(f"C{len(names) + 1}")
        return names[:n_ch]

    def _update_plot(self) -> None:
        view_mode = self.view_mode_var.get()
        graph_s = self._get_graph_seconds()
        stats = self.rate_estimator.get_stats()
        hz = stats["hz"]

        with self._buffer_lock:
            n_ch = self.active_channels
            t_arr = np.fromiter(self.plot_time_buf, dtype=np.float64) if self.plot_time_buf else np.empty(0)
            ch_arrays = [
                np.fromiter(self.plot_buffers[i], dtype=np.float64) if self.plot_buffers[i] else np.empty(0)
                for i in range(n_ch)
            ]
            markers = list(self.event_marker_times)

        ch_names = self._get_channel_names_list(n_ch)

        try:
            self.ax.clear()
            self._style_axes()

            if view_mode == "Live PSD (P2-P5)" and hz >= 2.0 and t_arr.size >= 32:
                # Live Power Spectral Density on rolling buffer with P2-P5 band overlays
                for bname, fl, fh, col in PLANT_BANDS_LIVE:
                    if fl < 0.5 * hz:
                        self.ax.axvspan(fl, min(fh, 0.5 * hz), color=col, alpha=0.10, label=None)
                        self.ax.text(
                            math.sqrt(fl * min(fh, 0.5 * hz)), 0.96, bname,
                            transform=self.ax.get_xaxis_transform(),
                            color=col, fontsize=8, fontweight="bold", ha="center", va="top",
                        )

                plotted_any = False
                for i in range(n_ch):
                    if not self.ch_visible_vars[i].get():
                        continue
                    y = ch_arrays[i]
                    valid = np.isfinite(y)
                    if np.sum(valid) < 32:
                        continue
                    yv = y[valid]
                    yv = yv - np.mean(yv)
                    win = np.hanning(yv.size)
                    yf = np.fft.rfft(yv * win)
                    freqs = np.fft.rfftfreq(yv.size, d=1.0 / hz)
                    psd = (np.abs(yf) ** 2) / (hz * np.sum(win ** 2) + 1e-12)
                    mask = (freqs >= 0.01) & (freqs <= min(5.0, 0.5 * hz))
                    if np.any(mask):
                        self.ax.semilogy(
                            freqs[mask], np.maximum(psd[mask], 1e-12),
                            linewidth=1.2, color=CHANNEL_COLORS[i], label=ch_names[i],
                        )
                        plotted_any = True

                self.ax.set_xscale("log")
                self.ax.set_xlim(0.01, min(5.0, max(1.0, 0.5 * hz)))
                self.ax.set_xlabel("Frequency (Hz, log scale)")
                self.ax.set_ylabel("PSD (unit^2/Hz)")
                self.ax.set_title(f"Live Power Spectrum (fs = {hz:.2f} Hz | Window = {graph_s:.0f} s)")
                if plotted_any:
                    self.ax.legend(loc="lower left", fontsize=8, facecolor=PALETTE["surface"], edgecolor=PALETTE["border"], labelcolor=PALETTE["fg"])
            else:
                # Waveform view (time relative to most recent sample in seconds)
                plotted_any = False
                if t_arr.size > 0:
                    t_latest = t_arr[-1]
                    t_rel = t_arr - t_latest  # [-graph_s, 0]
                    keep = t_rel >= -graph_s
                    t_plot = t_rel[keep]
                    for i in range(n_ch):
                        if not self.ch_visible_vars[i].get():
                            continue
                        y = ch_arrays[i]
                        if y.size == t_arr.size:
                            self.ax.plot(
                                t_plot, y[keep],
                                linewidth=1.15, color=CHANNEL_COLORS[i], label=ch_names[i],
                            )
                            plotted_any = True

                    for mt in markers:
                        m_rel = mt - t_latest
                        if -graph_s <= m_rel <= 0.0:
                            self.ax.axvline(m_rel, color="#fbbf24", linestyle=":", linewidth=1.2, alpha=0.85)

                    self.ax.set_xlim(-graph_s, 0.0)
                else:
                    self.ax.set_xlim(-graph_s, 0.0)

                hz_txt = f" | {hz:.2f} Hz" if hz > 0.0 else ""
                self.ax.set_title(f"Plant Electrome Waveform (last {graph_s:.0f} s{hz_txt})")
                self.ax.set_xlabel("Time Relative to Now (s)")
                self.ax.set_ylabel("Amplitude")
                if plotted_any:
                    self.ax.legend(loc="upper right", fontsize=8, facecolor=PALETTE["surface"], edgecolor=PALETTE["border"], labelcolor=PALETTE["fg"])

            self.fig.tight_layout(pad=1.0)
            self.canvas.draw_idle()
        except Exception:
            pass

    # ----------------------------- PORT MANAGEMENT (BUG-FIXED) -----------------------------

    def _refresh_ports_once(self) -> None:
        ports = list_serial_ports()
        self.port_cb["values"] = ports
        if ports and (not self.port_cb.get() or self.port_cb.get() not in ports):
            self.port_cb.set(ports[0])

    def _schedule_port_refresh(self) -> None:
        if self._port_refresh_job is not None:
            try:
                self.root.after_cancel(self._port_refresh_job)
            except Exception:
                pass
        if not self.is_capturing:
            self._refresh_ports_once()
        self._port_refresh_job = self.root.after(PORT_REFRESH_MS, self._schedule_port_refresh)

    def _choose_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.dir_var.get())
        if d:
            self.dir_var.set(d)

    def _install_esp32_drivers(self) -> None:
        """Instala drivers USB-Serial do ESP32 (CP210x + CH340/CH341) no Windows ou orienta no Linux."""
        if platform.system() != "Windows":
            messagebox.showinfo(
                "Drivers ESP32 (Linux)",
                "No Linux, os drivers USB-Serial (CP210x e CH340/CH341) ja vem integrados ao kernel.\n\n"
                "Se a porta /dev/ttyUSB0 ou /dev/ttyACM0 nao aparecer ou der erro de permissao, execute no terminal:\n"
                "  sudo usermod -aG dialout $USER\n"
                "e faca logout/login novamente."
            )
            return

        # Procura o script de instalacao de drivers ao lado do executavel ou na pasta do projeto
        app_root = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
        candidates = [
            app_root / "drivers" / "install_drivers_windows.bat",
            app_root / "installer" / "install_drivers_windows.bat",
        ]
        bat_path = next((p for p in candidates if p.is_file()), None)
        if bat_path is not None:
            try:
                import ctypes
                ctypes.windll.shell32.ShellExecuteW(None, "runas", str(bat_path), None, str(bat_path.parent), 1)
                self._log(f"Instalador de drivers ESP32 iniciado: {bat_path.name}")
                return
            except Exception as e:
                messagebox.showerror("Erro", f"Nao foi possivel iniciar o instalador de drivers: {e}")
                return

        messagebox.showinfo(
            "Drivers ESP32 (Windows)",
            "Pasta 'drivers' nao encontrada junto ao executavel.\n\n"
            "Para instalar automaticamente os drivers Silicon Labs CP210x e WCH CH340/CH341, "
            "utilize o instalador LacevAppCap-Setup-x64.exe disponivel na pagina de Releases do GitHub."
        )

    # ----------------------------- EVENT MARKERS -----------------------------

    def mark_event(self) -> None:
        if not self.is_capturing or not self.active_meta_dir or not self.active_run_name:
            return
        label = (self.event_label_var.get() or "Event").strip()
        ts_epoch = time.time()
        mono_t = time.perf_counter()
        elapsed_s = (ts_epoch - self.capture_start_wall) if self.capture_start_wall else 0.0
        iso_ts = datetime.fromtimestamp(ts_epoch, tz=timezone.utc).isoformat()

        rec = {
            "timestamp": round(ts_epoch, 6),
            "iso_utc": iso_ts,
            "elapsed_s": round(elapsed_s, 3),
            "label": label,
        }
        self.active_events.append(rec)
        with self._buffer_lock:
            self.event_marker_times.append(mono_t)

        # Persist immediately to events CSV (kept outside raw/<Class>/ in LacevApp v4 mode)
        try:
            ensure_dir(self.active_meta_dir)
            ev_path = os.path.join(self.active_meta_dir, f"{self.active_run_name}_events.csv")
            exists = os.path.exists(ev_path) and os.path.getsize(ev_path) > 0
            with open(ev_path, "a", newline="", encoding="utf-8") as ef:
                w = csv.writer(ef)
                if not exists:
                    w.writerow(["timestamp", "iso_utc", "elapsed_s", "label"])
                w.writerow([f"{ts_epoch:.6f}", iso_ts, f"{elapsed_s:.3f}", label])
            self._log(f"Evento marcado: '{label}' em t={elapsed_s:.1f}s")
        except Exception as e:
            self._log(f"Erro ao salvar evento: {e}")

    # ----------------------------- CAPTURE CONTROL -----------------------------

    def _validate_inputs(self):
        try:
            dur = float(self.duration_var.get())
            if dur <= 0:
                raise ValueError
        except Exception:
            messagebox.showerror("Input Invalido", "Tempo de captura (min) deve ser um numero positivo.")
            return None
        try:
            rep = int(self.repeats_var.get())
            if rep <= 0:
                raise ValueError
        except Exception:
            messagebox.showerror("Input Invalido", "Numero de repeticoes deve ser um inteiro positivo.")
            return None
        try:
            baud = int(self.baud_var.get())
            if baud <= 0:
                raise ValueError
        except Exception:
            messagebox.showerror("Input Invalido", "Baudrate invalido.")
            return None
        try:
            n_ch = int(self.channels_var.get())
            if not (1 <= n_ch <= MAX_CHANNELS):
                raise ValueError
        except Exception:
            messagebox.showerror("Input Invalido", f"Numero de canais deve estar entre 1 e {MAX_CHANNELS}.")
            return None
        port = self.port_cb.get().strip()
        if not port:
            messagebox.showerror("Input Invalido", "Selecione uma porta serial ou SIMULATE.")
            return None
        return dur, rep, port, baud, n_ch

    def start_capture(self) -> None:
        if self.is_capturing:
            return
        validated = self._validate_inputs()
        if not validated:
            return
        dur_min, repeats, port, baud, n_ch = validated
        meas_name = sanitize_filename(self.measure_name_var.get(), "measurement")
        base_dir = self.dir_var.get() or os.getcwd()
        ch_names = self._get_channel_names_list(n_ch)
        lacev_v4_mode = bool(self.lacev_v4_mode_var.get())
        mains_hz = self._get_mains_hz()

        self.active_channels = n_ch
        self._rebuild_channel_toggles(n_ch, ch_names)

        def run_all():
            try:
                for r in range(repeats):
                    if self.stop_event.is_set():
                        break
                    run_name = f"{meas_name}_r{r + 1}"
                    if lacev_v4_mode:
                        run_dir = os.path.join(base_dir, "raw", meas_name)
                        meta_dir = os.path.join(base_dir, "metadata", meas_name)
                    else:
                        run_dir = os.path.join(base_dir, run_name)
                        meta_dir = run_dir
                    ensure_dir(run_dir)
                    ensure_dir(meta_dir)

                    self.active_run_dir = run_dir
                    self.active_meta_dir = meta_dir
                    self.active_run_name = run_name
                    self.active_events = []
                    self.rate_estimator.reset()

                    with self._buffer_lock:
                        self.plot_time_buf.clear()
                        self.event_marker_times.clear()
                        for i in range(MAX_CHANNELS):
                            self.plot_buffers[i].clear()

                    self._set_status(f"Iniciando repeticao {r + 1}/{repeats}: {run_name}")

                    write_queue: queue.Queue = queue.Queue(maxsize=READ_QUEUE_MAXSIZE)
                    plot_queue: queue.Queue = queue.Queue(maxsize=READ_QUEUE_MAXSIZE)
                    serial_stop = threading.Event()
                    writer_stop = threading.Event()

                    sr = SerialReader(
                        port=port,
                        baudrate=baud,
                        num_channels=n_ch,
                        out_queues=[write_queue, plot_queue],
                        stop_event=serial_stop,
                        rate_estimator=self.rate_estimator,
                        status_cb=self._set_status,
                    )
                    cw = ChunkWriter(
                        run_dir=run_dir,
                        measurement_name=meas_name,
                        run_name=run_name,
                        channel_names=ch_names,
                        in_q=write_queue,
                        stop_event=writer_stop,
                        rate_estimator=self.rate_estimator,
                        lacev_v4_layout=lacev_v4_mode,
                        status_cb=self._set_status,
                    )

                    self.serial_thread = sr
                    self.writer_thread = cw
                    self.serial_stop = serial_stop
                    self.writer_stop = writer_stop

                    sr.start()
                    cw.start()

                    self.is_capturing = True
                    run_start_wall = time.time()
                    self.capture_start_wall = run_start_wall
                    self.capture_end_wall = run_start_wall + dur_min * 60.0
                    self._set_buttons_state(True)

                    # High-throughput batch queue drainer (handles 250-1000 Hz without plot lag)
                    while time.time() < self.capture_end_wall and not self.stop_event.is_set():
                        batch = []
                        try:
                            first = plot_queue.get(timeout=0.05)
                            batch.append(first)
                            for _ in range(512):
                                batch.append(plot_queue.get_nowait())
                        except queue.Empty:
                            pass
                        except Exception:
                            logger.exception("Error draining plot queue")

                        if batch:
                            with self._buffer_lock:
                                for _ts, mono_t, vals in batch:
                                    self.plot_time_buf.append(mono_t)
                                    for i in range(n_ch):
                                        self.plot_buffers[i].append(vals[i])

                    # Graceful shutdown of reader -> writer flush
                    serial_stop.set()
                    sr.join(timeout=3.0)
                    writer_stop.set()
                    cw.join(timeout=8.0)

                    # Save run metadata JSON (detected Hz, aliasing audit, packet stats, events)
                    run_end_wall = time.time()
                    rstats = self.rate_estimator.get_stats()
                    det_hz = rstats["hz_median_session"] or rstats["hz"]
                    meta = {
                        "run_name": run_name,
                        "measurement_name": meas_name,
                        "repetition": r + 1,
                        "total_repetitions": repeats,
                        "start_epoch": round(run_start_wall, 6),
                        "end_epoch": round(run_end_wall, 6),
                        "start_iso_utc": datetime.fromtimestamp(run_start_wall, tz=timezone.utc).isoformat(),
                        "end_iso_utc": datetime.fromtimestamp(run_end_wall, tz=timezone.utc).isoformat(),
                        "duration_s": round(run_end_wall - run_start_wall, 3),
                        "baudrate": baud,
                        "channels": ch_names,
                        "detected_fs_hz": round(det_hz, 4),
                        "jitter_ms": round(rstats["jitter_ms"], 4),
                        "mains_hz": mains_hz,
                        "computed_mains_alias_hz": round(compute_mains_alias_hz(det_hz, mains_hz), 4) if det_hz > 0 else None,
                        "total_packets": rstats["total_packets"],
                        "invalid_packets": rstats["bad_packets"],
                        "total_csv_rows_written": cw.total_written,
                        "lacev_v4_layout": lacev_v4_mode,
                        "events_count": len(self.active_events),
                    }
                    try:
                        meta_path = os.path.join(meta_dir, f"{run_name}_metadata.json")
                        with open(meta_path, "w", encoding="utf-8") as mf:
                            json.dump(meta, mf, indent=2)
                    except Exception as me:
                        logger.warning("Could not write metadata JSON: %s", me)

                    self._set_status(
                        f"Repeticao {r + 1}/{repeats} concluida | fs detectado: {det_hz:.2f} Hz | linhas: {cw.total_written}"
                    )
                    if not self.stop_event.is_set() and r + 1 < repeats:
                        time.sleep(0.5)
            except Exception:
                logger.exception("Error in repetition routine")
                self._set_status("Erro inesperado durante a captura")
            finally:
                self.is_capturing = False
                self.capture_start_wall = None
                self.capture_end_wall = None
                self._set_progress(0.0, "--:--")
                self._set_buttons_state(False)
                if self.stop_event.is_set():
                    self._set_status("Captura interrompida pelo usuario.")
                else:
                    self._set_status("Todas as capturas concluidas.")

        self.stop_event.clear()
        threading.Thread(target=run_all, daemon=True).start()

    def stop_capture(self) -> None:
        if not self.is_capturing:
            return
        self._set_status("Interrompendo captura e salvando buffer...")
        self.stop_event.set()
        try:
            if self.serial_stop:
                self.serial_stop.set()
            if self.writer_stop:
                self.writer_stop.set()
        except Exception:
            pass
        self._set_buttons_state(False)

    def on_close(self) -> None:
        if self.is_capturing:
            if not messagebox.askyesno("Sair", "Captura em andamento. Deseja realmente encerrar?"):
                return
        self.stop_event.set()
        for job in (self._port_refresh_job, self._plot_job, self._metrics_job, self._queue_job):
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        try:
            if self.serial_stop:
                self.serial_stop.set()
            if self.writer_stop:
                self.writer_stop.set()
        except Exception:
            pass
        time.sleep(0.15)
        try:
            self.root.destroy()
        except Exception:
            pass


# ----------------------------- MAIN -----------------------------

def main() -> None:
    if serial is None:
        print("Warning: pyserial not found. Use 'SIMULATE' port for testing.")
    root = tk.Tk(className="LacevAppCap")
    app = LACEVAppCapUI(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
