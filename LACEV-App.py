#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LACEV-App-Cap v2.2 - Plant Electrome Capture Interface.

Integrates:
  - Serial USB & Wi-Fi UDP telemetry input (ESP32 / Arduino / OpenBCI)
  - Automatic sampling rate (Hz), jitter, and channel count (Auto / 1-8) detection
  - Pre-Flight electrode & noise diagnostic (open electrode, flatline, spikes, 50/60 Hz dominance)
  - Saved experiment presets (JSON)
  - Multi-day CSV block rotation, gap/dropout log (<run>_gaps.csv), and environmental log (<run>_env.csv)
  - Live Waveform, Live PSD (LACEV v1.0 P2-P5), and Live Synchrony (C1 vs Ck) monitor
  - Experimental event markers & photoperiod state logging + direct LacevApp v4 output layout
"""

from __future__ import annotations

import csv
import getpass
import json
import logging
import math
import os
import platform
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog

import matplotlib
matplotlib.use("TkAgg")
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
from PIL import Image, ImageTk

import capture_engine as ce

# Backwards-compatible re-exports for any external script/tests importing from LACEV-App
SamplingRateEstimator = ce.SamplingRateEstimator
StreamReader = ce.StreamReader
SerialReader = ce.StreamReader
ChunkWriter = ce.ChunkWriter
compute_mains_alias_hz = ce.compute_mains_alias_hz
list_serial_ports = ce.list_serial_ports
sanitize_filename = ce.sanitize_filename
ensure_dir = ce.ensure_dir

BAUDRATE_OPTIONS = ("9600", "19200", "38400", "57600", "115200", "230400", "460800", "921600")
ROTATE_OPTIONS = ("Off", "60", "360", "1440")
SOURCE_OPTIONS = ("Serial (USB)", "UDP Stream (Wi-Fi)")
VIEW_OPTIONS = ("Waveform", "Live PSD (P2-P5)", "Live Synchrony (C1 vs Ch)")

READ_QUEUE_MAXSIZE = 40000
GRAPH_UPDATE_MS = 140
METRICS_UPDATE_MS = 450
PORT_REFRESH_MS = 3000
MAX_LOG_LINES = 1500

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

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("LACEV_CAP")


def resource_path(relative_path: str) -> str:
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(base, relative_path)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), relative_path)


class PreFlightReportDialog(tk.Toplevel):
    """Displays per-channel electrode contact, noise, and aliasing pre-flight results."""

    def __init__(self, parent: tk.Tk, report: dict):
        super().__init__(parent)
        self.transient(parent)
        self.title("Pre-Flight Check - Diagnostico de Eletrodos e Ruido")
        self.geometry("680x380")
        self.configure(bg=PALETTE["bg"])

        outer = ttk.Frame(self, padding="14", style="App.TFrame")
        outer.pack(fill=tk.BOTH, expand=True)

        overall = report["overall"]
        badge_bg = PALETTE["ok_bg"] if overall == "OK" else (PALETTE["warn_bg"] if overall == "ALERTA" else PALETTE["err_bg"])
        badge_fg = PALETTE["ok_fg"] if overall == "OK" else (PALETTE["warn_fg"] if overall == "ALERTA" else PALETTE["err_fg"])

        hdr = ttk.Frame(outer, style="App.TFrame")
        hdr.pack(fill=tk.X, pady=(0, 10))
        tk.Label(
            hdr, text=f"STATUS GERAL: {overall}", font=("DejaVu Sans", 10, "bold"),
            bg=badge_bg, fg=badge_fg, padx=10, pady=4,
        ).pack(side=tk.LEFT)

        alias_txt = f"{report['alias_hz']:.2f} Hz" if report["alias_hz"] is not None else "--"
        ttk.Label(
            hdr,
            text=f"  fs detectado: {report['detected_hz']:.2f} Hz  |  Rede: {int(report['mains_hz'])} Hz  |  Alias: {alias_txt}",
            style="AppMuted.TLabel",
        ).pack(side=tk.LEFT, padx=(8, 0))

        cols = ("channel", "status", "std", "ptp", "mains", "spikes", "reason")
        tree = ttk.Treeview(outer, columns=cols, show="headings", height=min(9, max(4, len(report["channels"]) + 1)))
        headers = [
            ("channel", "Canal", 95),
            ("status", "Status", 70),
            ("std", "Std", 75),
            ("ptp", "Pico-Pico", 80),
            ("mains", "Rede (%)", 75),
            ("spikes", "Spikes", 60),
            ("reason", "Diagnostico", 185),
        ]
        for cid, label, width in headers:
            tree.heading(cid, text=label)
            tree.column(cid, width=width, anchor="center" if cid != "reason" else "w")

        for row in report["channels"]:
            tree.insert("", tk.END, values=(
                row["channel"], row["status"], f"{row['std']:.3f}",
                f"{row['ptp']:.3f}", f"{row['mains_pct']:.1f}%",
                row["spikes"], row["reason"],
            ))
        tree.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        ttk.Button(outer, text="Fechar", command=self.destroy, style="Primary.TButton").pack(side=tk.RIGHT)
        self.grab_set()


class LACEVAppCapUI:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("LACEV-App-Cap v2.2 - Plant Electrome Capture")
        self.root.geometry("1180x830")
        self.root.minsize(900, 660)
        self.root.configure(bg=PALETTE["bg"])

        self._load_window_icon()

        self.stop_event = threading.Event()
        self.rate_estimator = ce.SamplingRateEstimator(window_size=256)

        self.serial_thread: ce.StreamReader | None = None
        self.writer_thread: ce.ChunkWriter | None = None
        self.serial_stop: threading.Event | None = None
        self.writer_stop: threading.Event | None = None

        self.is_capturing = False
        self.is_preflight = False
        self.capture_start_wall: float | None = None
        self.capture_end_wall: float | None = None
        self.active_run_dir: str | None = None
        self.active_meta_dir: str | None = None
        self.active_run_name: str | None = None
        self.active_events: list[dict] = []
        self.event_marker_times: deque[float] = deque(maxlen=64)

        # Rolling plot & synchrony history buffers
        self._buffer_lock = threading.Lock()
        self.active_channels = ce.DEFAULT_CHANNELS
        self.plot_buffers = [deque(maxlen=1200) for _ in range(ce.MAX_CHANNELS)]
        self.plot_time_buf: deque[float] = deque(maxlen=1200)
        self._current_buf_maxlen = 1200
        self.sync_time_hist: deque[float] = deque(maxlen=180)
        self.sync_r_hist: dict[int, deque[float]] = {k: deque(maxlen=180) for k in range(1, ce.MAX_CHANNELS)}
        self.sync_coh_hist: dict[int, deque[float]] = {k: deque(maxlen=180) for k in range(1, ce.MAX_CHANNELS)}
        self._latest_env: dict[str, float] = {}

        # Thread-safe UI queues
        self.log_queue: queue.Queue[str] = queue.Queue()
        self.ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()

        # Scheduled timer handles
        self._port_refresh_job = None
        self._known_sensor_ports: set[str] = set()
        self._plot_job = None
        self._metrics_job = None
        self._queue_job = None

        # Presets
        self.presets = ce.load_all_presets()
        self.preset_var = tk.StringVar(value=next(iter(self.presets.keys())))

        # Settings variables
        self.source_mode_var = tk.StringVar(value=SOURCE_OPTIONS[0])
        self.port_var = tk.StringVar()
        self.udp_port_var = tk.StringVar(value=str(ce.DEFAULT_UDP_PORT))
        self.baud_var = tk.StringVar(value=str(ce.DEFAULT_BAUDRATE))
        self.channels_var = tk.StringVar(value="Auto")
        self.duration_var = tk.StringVar(value="60")
        self.repeats_var = tk.StringVar(value="1")
        self.rotate_var = tk.StringVar(value="Off")
        self.measure_name_var = tk.StringVar(value="measurement")
        self.dir_var = tk.StringVar(value=os.getcwd())
        self.channel_names_var = tk.StringVar(value="C1,C2,C3,C4")
        self.mains_var = tk.StringVar(value="60 Hz (America)")
        self.graph_sec_var = tk.StringVar(value="10")
        self.view_mode_var = tk.StringVar(value=VIEW_OPTIONS[0])
        self.lacev_v4_mode_var = tk.BooleanVar(value=False)
        self.event_label_var = tk.StringVar(value="Stimulus_On")
        self.light_on_state = True

        # Live telemetry variables
        self.status_var = tk.StringVar(value="Pronto para captura ou Pre-Flight Check.")
        self.countdown_var = tk.StringVar(value="--:--")
        self.hz_badge_var = tk.StringVar(value="Sensor Hz: aguardando sinal...")
        self.alias_badge_var = tk.StringVar(value="Aliasing: --")
        self.packets_var = tk.StringVar(value="Pacotes: 0 | Invalidos: 0 | Jitter: -- ms | Gaps: 0")
        self.ch_health_var = tk.StringVar(value="Qualidade/Sincronia: aguardando captura")

        self.ch_visible_vars = [tk.BooleanVar(value=True) for _ in range(ce.MAX_CHANNELS)]

        self._configure_styles()
        self._build_ui()
        self._setup_plot()
        self._on_source_mode_changed()
        self._refresh_ports_once()
        self._schedule_port_refresh()

        self._log("LACEV-App-Cap v2.2 inicializado | Auto-Hz, Auto-Canais, UDP Wi-Fi, Pre-Flight, Rotacao e Sincronia C1-Ck ativos.")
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

        style.configure("AppMuted.TLabel", background=PALETTE["bg"], foreground=PALETTE["fg_muted"], font=("DejaVu Sans", 9))
        style.configure("HeaderTitle.TLabel", background=PALETTE["surface"], foreground=PALETTE["fg"], font=title_font)
        style.configure("HeaderSub.TLabel", background=PALETTE["surface"], foreground=PALETTE["fg_muted"], font=("DejaVu Sans", 8))
        style.configure("CardTitle.TLabel", background=PALETTE["surface"], foreground=PALETTE["accent"], font=card_title)
        style.configure("Card.TLabel", background=PALETTE["surface"], foreground=PALETTE["fg"], font=base_font)
        style.configure("CardMuted.TLabel", background=PALETTE["surface"], foreground=PALETTE["fg_muted"], font=("DejaVu Sans", 8))
        style.configure("SubCard.TLabel", background=PALETTE["surface_alt"], foreground=PALETTE["fg_muted"], font=("DejaVu Sans", 8, "bold"))
        style.configure("Countdown.TLabel", background=PALETTE["surface"], foreground=PALETTE["accent"], font=("DejaVu Sans Mono", 10, "bold"))

        style.configure(
            "Treeview",
            background=PALETTE["input_bg"], fieldbackground=PALETTE["input_bg"],
            foreground=PALETTE["fg"], rowheight=24, font=("DejaVu Sans", 9),
        )
        style.configure(
            "Treeview.Heading",
            background=PALETTE["surface"], foreground=PALETTE["accent"], font=("DejaVu Sans", 9, "bold"),
        )

        style.configure(
            "Modern.TEntry",
            fieldbackground=PALETTE["input_bg"], foreground=PALETTE["fg"],
            insertcolor=PALETTE["accent"], bordercolor=PALETTE["border"],
            lightcolor=PALETTE["border"], darkcolor=PALETTE["border"], padding=(6, 4),
        )
        style.map(
            "Modern.TEntry",
            fieldbackground=[("readonly", PALETTE["surface_alt"]), ("disabled", PALETTE["surface_alt"])],
            foreground=[("readonly", PALETTE["fg_muted"]), ("disabled", PALETTE["disabled_fg"])],
            bordercolor=[("focus", PALETTE["accent"])],
        )

        style.configure(
            "Modern.TCombobox",
            fieldbackground=PALETTE["input_bg"], background=PALETTE["neutral_btn"],
            foreground=PALETTE["fg"], arrowcolor=PALETTE["fg"],
            bordercolor=PALETTE["border"], padding=(6, 4),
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

        style.configure("Card.TCheckbutton", background=PALETTE["surface"], foreground=PALETTE["fg"], indicatorcolor=PALETTE["input_bg"], padding=(4, 2))
        style.map("Card.TCheckbutton", background=[("active", PALETTE["surface"])], indicatorcolor=[("selected", PALETTE["accent"])])
        style.configure("SubCard.TCheckbutton", background=PALETTE["surface_alt"], foreground=PALETTE["fg"], indicatorcolor=PALETTE["input_bg"], padding=(4, 2))
        style.map("SubCard.TCheckbutton", background=[("active", PALETTE["surface_alt"])], indicatorcolor=[("selected", PALETTE["accent"])])

        for name, bg, fg, hover in (
            ("Primary.TButton", PALETTE["accent"], PALETTE["accent_fg"], PALETTE["accent_hover"]),
            ("Secondary.TButton", PALETTE["secondary"], PALETTE["fg"], PALETTE["secondary_hover"]),
            ("Neutral.TButton", PALETTE["neutral_btn"], PALETTE["fg"], PALETTE["neutral_hover"]),
            ("Danger.TButton", PALETTE["danger"], PALETTE["fg"], PALETTE["danger_hover"]),
        ):
            style.configure(name, background=bg, foreground=fg, font=bold_font, borderwidth=0, padding=(10, 6))
            style.map(name, background=[("disabled", PALETTE["disabled_bg"]), ("active", hover)], foreground=[("disabled", PALETTE["disabled_fg"])])

        style.configure("Small.TButton", background=PALETTE["neutral_btn"], foreground=PALETTE["fg"], font=("DejaVu Sans", 8), borderwidth=0, padding=(7, 4))
        style.map("Small.TButton", background=[("disabled", PALETTE["disabled_bg"]), ("active", PALETTE["neutral_hover"])], foreground=[("disabled", PALETTE["disabled_fg"])])

        style.configure("Modern.Horizontal.TProgressbar", troughcolor=PALETTE["input_bg"], background=PALETTE["accent"], bordercolor=PALETTE["border"], thickness=10)
        style.configure("Modern.Vertical.TScrollbar", background=PALETTE["neutral_btn"], troughcolor=PALETTE["log_bg"], bordercolor=PALETTE["log_bg"], arrowcolor=PALETTE["fg_muted"], relief="flat")

    def _make_card(self, parent, title: str, subtitle: str | None = None):
        outer = tk.Frame(parent, bg=PALETTE["surface"], highlightbackground=PALETTE["border"], highlightthickness=1)
        inner = ttk.Frame(outer, padding=(12, 9), style="Card.TFrame")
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
        container.pack(fill=tk.BOTH, expand=True, padx=12, pady=9)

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
                th = 44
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
            text="Plant Electrome Capture v2.2 | Auto-Hz, Pre-Flight QA, Wi-Fi UDP & Live Synchrony",
            style="HeaderSub.TLabel",
        ).pack(anchor="w")

        right_h = ttk.Frame(hdr, style="Header.TFrame")
        right_h.pack(side=tk.RIGHT)
        badge_row = ttk.Frame(right_h, style="Header.TFrame")
        badge_row.pack(anchor="e")

        self.hz_badge = tk.Label(
            badge_row, textvariable=self.hz_badge_var, font=("DejaVu Sans Mono", 9, "bold"),
            bg=PALETTE["surface_alt"], fg=PALETTE["fg_muted"], padx=10, pady=4,
        )
        self.hz_badge.pack(side=tk.LEFT, padx=(0, 6))

        self.alias_badge = tk.Label(
            badge_row, textvariable=self.alias_badge_var, font=("DejaVu Sans", 8, "bold"),
            bg=PALETTE["surface_alt"], fg=PALETTE["fg_muted"], padx=10, pady=4,
        )
        self.alias_badge.pack(side=tk.LEFT)

        ttk.Label(right_h, textvariable=self.packets_var, style="HeaderSub.TLabel").pack(anchor="e", pady=(3, 0))

        # --- 1. Acquisition Settings Card ---
        cfg_card, cfg = self._make_card(container, "1. Acquisition Settings", "Presets, entrada Serial/UDP, canais e resiliencia")
        cfg_card.pack(fill=tk.X, pady=(0, 8))

        for c_idx in (1, 3, 5, 7):
            cfg.columnconfigure(c_idx, weight=1)

        # Row 0: Presets + Source + Port/UDP
        ttk.Label(cfg, text="Preset:", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 4), pady=3)
        preset_box = ttk.Frame(cfg, style="Card.TFrame")
        preset_box.grid(row=0, column=1, columnspan=3, sticky="ew", padx=(0, 10), pady=3)
        preset_box.columnconfigure(0, weight=1)
        self.preset_cb = ttk.Combobox(
            preset_box, textvariable=self.preset_var, values=list(self.presets.keys()),
            state="readonly", style="Modern.TCombobox",
        )
        self.preset_cb.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.preset_cb.bind("<<ComboboxSelected>>", lambda _e: self._apply_selected_preset())
        self.btn_save_preset = ttk.Button(preset_box, text="Save", command=self._save_preset_dialog, style="Small.TButton")
        self.btn_save_preset.grid(row=0, column=1, padx=(0, 4))
        self.btn_del_preset = ttk.Button(preset_box, text="Del", command=self._delete_selected_preset, style="Small.TButton")
        self.btn_del_preset.grid(row=0, column=2)

        ttk.Label(cfg, text="Source:", style="Card.TLabel").grid(row=0, column=4, sticky="w", padx=(0, 4), pady=3)
        self.source_cb = ttk.Combobox(
            cfg, textvariable=self.source_mode_var, values=SOURCE_OPTIONS,
            state="readonly", width=16, style="Modern.TCombobox",
        )
        self.source_cb.grid(row=0, column=5, sticky="ew", padx=(0, 10), pady=3)
        self.source_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_source_mode_changed())

        self.port_lbl = ttk.Label(cfg, text="Port:", style="Card.TLabel")
        self.port_lbl.grid(row=0, column=6, sticky="w", padx=(0, 4), pady=3)
        self.port_box = ttk.Frame(cfg, style="Card.TFrame")
        self.port_box.grid(row=0, column=7, sticky="ew", pady=3)
        self.port_box.columnconfigure(0, weight=1)

        self.port_cb = ttk.Combobox(self.port_box, textvariable=self.port_var, width=13, style="Modern.TCombobox")
        self.udp_entry = ttk.Entry(self.port_box, textvariable=self.udp_port_var, width=10, style="Modern.TEntry")
        self.btn_refresh = ttk.Button(self.port_box, text="Refresh", command=self._refresh_ports_once, style="Small.TButton")
        drv_btn_text = "Driver ESP32" if platform.system() == "Windows" else "Permissao USB"
        self.btn_drivers = ttk.Button(self.port_box, text=drv_btn_text, command=self._install_esp32_drivers, style="Small.TButton")

        # Row 1: Baudrate, Channels (Auto / 1-8), Mains, Time/Reps/Rotate
        ttk.Label(cfg, text="Baudrate:", style="Card.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 4), pady=3)
        self.baud_cb = ttk.Combobox(cfg, textvariable=self.baud_var, values=BAUDRATE_OPTIONS, state="readonly", width=10, style="Modern.TCombobox")
        self.baud_cb.grid(row=1, column=1, sticky="ew", padx=(0, 10), pady=3)

        ttk.Label(cfg, text="Channels:", style="Card.TLabel").grid(row=1, column=2, sticky="w", padx=(0, 4), pady=3)
        self.ch_spin = ttk.Combobox(
            cfg, textvariable=self.channels_var, values=["Auto"] + [str(i) for i in range(1, ce.MAX_CHANNELS + 1)],
            state="readonly", width=7, style="Modern.TCombobox",
        )
        self.ch_spin.grid(row=1, column=3, sticky="ew", padx=(0, 10), pady=3)

        ttk.Label(cfg, text="Time (min) / Reps:", style="Card.TLabel").grid(row=1, column=4, sticky="w", padx=(0, 4), pady=3)
        tr_box = ttk.Frame(cfg, style="Card.TFrame")
        tr_box.grid(row=1, column=5, sticky="ew", padx=(0, 10), pady=3)
        tr_box.columnconfigure(0, weight=1)
        tr_box.columnconfigure(1, weight=1)
        ttk.Entry(tr_box, textvariable=self.duration_var, width=7, style="Modern.TEntry").grid(row=0, column=0, sticky="ew", padx=(0, 4))
        ttk.Entry(tr_box, textvariable=self.repeats_var, width=5, style="Modern.TEntry").grid(row=0, column=1, sticky="ew")

        ttk.Label(cfg, text="Rotate (min) / Mains:", style="Card.TLabel").grid(row=1, column=6, sticky="w", padx=(0, 4), pady=3)
        rm_box = ttk.Frame(cfg, style="Card.TFrame")
        rm_box.grid(row=1, column=7, sticky="ew", pady=3)
        rm_box.columnconfigure(0, weight=1)
        rm_box.columnconfigure(1, weight=2)
        self.rotate_cb = ttk.Combobox(rm_box, textvariable=self.rotate_var, values=ROTATE_OPTIONS, state="readonly", width=6, style="Modern.TCombobox")
        self.rotate_cb.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        ttk.Combobox(rm_box, textvariable=self.mains_var, values=["60 Hz (America)", "50 Hz (Europe)"], state="readonly", width=13, style="Modern.TCombobox").grid(row=0, column=1, sticky="ew")

        # Row 2: Analysis Name, Channel Names, Save Folder
        ttk.Label(cfg, text="Analysis Name:", style="Card.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 4), pady=3)
        ttk.Entry(cfg, textvariable=self.measure_name_var, width=16, style="Modern.TEntry").grid(row=2, column=1, sticky="ew", padx=(0, 10), pady=3)

        ttk.Label(cfg, text="Channel Names:", style="Card.TLabel").grid(row=2, column=2, sticky="w", padx=(0, 4), pady=3)
        ttk.Entry(cfg, textvariable=self.channel_names_var, style="Modern.TEntry").grid(row=2, column=3, columnspan=2, sticky="ew", padx=(0, 10), pady=3)

        ttk.Label(cfg, text="Save Folder:", style="Card.TLabel").grid(row=2, column=5, sticky="e", padx=(0, 4), pady=3)
        dir_box = ttk.Frame(cfg, style="Card.TFrame")
        dir_box.grid(row=2, column=6, columnspan=2, sticky="ew", pady=3)
        dir_box.columnconfigure(0, weight=1)
        ttk.Entry(dir_box, textvariable=self.dir_var, state="readonly", style="Modern.TEntry").grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.btn_browse = ttk.Button(dir_box, text="Save to...", command=self._choose_dir, style="Small.TButton")
        self.btn_browse.grid(row=0, column=1)

        # Row 3: Pre-Flight, Start/Stop, Event Marker, Light Toggle, LacevApp v4 Layout
        act_row = ttk.Frame(cfg, style="Card.TFrame")
        act_row.grid(row=3, column=0, columnspan=8, sticky="ew", pady=(7, 0))

        self.preflight_btn = ttk.Button(act_row, text="Pre-Flight (5s)", command=self.run_preflight_check, style="Secondary.TButton")
        self.preflight_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.start_btn = ttk.Button(act_row, text="Start Capture", command=self.start_capture, style="Primary.TButton")
        self.start_btn.pack(side=tk.LEFT, padx=(0, 6))

        self.stop_btn = ttk.Button(act_row, text="Stop Capture", command=self.stop_capture, state=tk.DISABLED, style="Danger.TButton")
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(act_row, text="Event:", style="Card.TLabel").pack(side=tk.LEFT, padx=(0, 4))
        self.event_cb = ttk.Combobox(
            act_row, textvariable=self.event_label_var,
            values=["Baseline_Start", "Baseline_End", "Stimulus_On", "Stimulus_Off", "Watering", "Light_On", "Light_Off", "Artifact"],
            width=14, style="Modern.TCombobox",
        )
        self.event_cb.pack(side=tk.LEFT, padx=(0, 4))
        self.mark_btn = ttk.Button(act_row, text="Mark", command=self.mark_event, state=tk.DISABLED, style="Secondary.TButton")
        self.mark_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.light_btn = ttk.Button(act_row, text="Light: ON", command=self.toggle_photoperiod_light, state=tk.DISABLED, style="Neutral.TButton")
        self.light_btn.pack(side=tk.LEFT, padx=(0, 10))

        self.chk_v4 = ttk.Checkbutton(
            act_row, text="Formato LacevApp v4 (raw/<Analysis>/)",
            variable=self.lacev_v4_mode_var, style="Card.TCheckbutton",
        )
        self.chk_v4.pack(side=tk.RIGHT)

        # --- 2. Real-Time Monitor Card ---
        plot_card, plot_body = self._make_card(container, "2. Real-Time Monitor", "Waveform / Live PSD (P2-P5) / Synchrony (C1 vs Ch)")
        plot_card.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        plot_toolbar = ttk.Frame(plot_body, padding=(8, 4), style="SubCard.TFrame")
        plot_toolbar.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(plot_toolbar, text="View:", style="SubCard.TLabel").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Combobox(plot_toolbar, textvariable=self.view_mode_var, values=VIEW_OPTIONS, state="readonly", width=22, style="Modern.TCombobox").pack(side=tk.LEFT, padx=(0, 10))

        ttk.Label(plot_toolbar, text="Win (s):", style="SubCard.TLabel").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Combobox(plot_toolbar, textvariable=self.graph_sec_var, values=["5", "10", "30", "60"], state="readonly", width=5, style="Modern.TCombobox").pack(side=tk.LEFT, padx=(0, 10))

        ttk.Label(plot_toolbar, text="Ch:", style="SubCard.TLabel").pack(side=tk.LEFT, padx=(0, 3))
        self.ch_toggle_frame = ttk.Frame(plot_toolbar, style="SubCard.TFrame")
        self.ch_toggle_frame.pack(side=tk.LEFT)
        self.ch_checkbuttons: list[ttk.Checkbutton] = []
        for i in range(ce.MAX_CHANNELS):
            cb = ttk.Checkbutton(self.ch_toggle_frame, text=f"C{i+1}", variable=self.ch_visible_vars[i], style="SubCard.TCheckbutton")
            self.ch_checkbuttons.append(cb)
        self._rebuild_channel_toggles(ce.DEFAULT_CHANNELS, ["C1", "C2", "C3", "C4"])

        ttk.Label(plot_toolbar, textvariable=self.ch_health_var, style="SubCard.TLabel").pack(side=tk.RIGHT, padx=(8, 0))

        self.plot_host = ttk.Frame(plot_body, style="Card.TFrame")
        self.plot_host.pack(fill=tk.BOTH, expand=True)

        # --- 3. Status, Progress & Log Card ---
        log_card, log_body = self._make_card(container, "3. Status & Log", "Eventos, gaps e telemetria")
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
            log_frame, height=5, state=tk.DISABLED, wrap="word",
            bg=PALETTE["log_bg"], fg=PALETTE["log_fg"], relief="flat",
            highlightthickness=1, highlightbackground=PALETTE["border"],
            font=("DejaVu Sans Mono", 8), padx=6, pady=4,
        )
        sb = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview, style="Modern.Vertical.TScrollbar")
        self.log_text.config(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

    def _on_source_mode_changed(self) -> None:
        is_udp = self.source_mode_var.get() == "UDP Stream (Wi-Fi)"
        for w in (self.port_cb, self.udp_entry, self.btn_refresh, self.btn_drivers):
            w.grid_forget()
        if is_udp:
            self.port_lbl.config(text="UDP Port:")
            self.udp_entry.grid(row=0, column=0, sticky="ew")
            self.baud_cb.config(state=tk.DISABLED)
        else:
            self.port_lbl.config(text="Port:")
            self.port_cb.grid(row=0, column=0, sticky="ew", padx=(0, 4))
            self.btn_refresh.grid(row=0, column=1, padx=(0, 4))
            self.btn_drivers.grid(row=0, column=2)
            if not self.is_capturing:
                self.baud_cb.config(state="readonly")

    def _rebuild_channel_toggles(self, n_channels: int, names: list[str]) -> None:
        for i, cb in enumerate(self.ch_checkbuttons):
            cb.pack_forget()
            if i < n_channels:
                label = names[i] if i < len(names) else f"C{i+1}"
                cb.config(text=label)
                cb.pack(side=tk.LEFT, padx=3)

    # ----------------------------- PRESETS -----------------------------

    def _apply_selected_preset(self) -> None:
        name = self.preset_var.get()
        cfg = self.presets.get(name)
        if not cfg:
            return
        self.source_mode_var.set(cfg.get("source_mode", SOURCE_OPTIONS[0]))
        self.baud_var.set(str(cfg.get("baudrate", ce.DEFAULT_BAUDRATE)))
        self.udp_port_var.set(str(cfg.get("udp_port", ce.DEFAULT_UDP_PORT)))
        self.channels_var.set(str(cfg.get("channels", "Auto")))
        self.channel_names_var.set(str(cfg.get("channel_names", "C1,C2,C3,C4")))
        self.duration_var.set(str(cfg.get("duration_min", "60")))
        self.repeats_var.set(str(cfg.get("repeats", "1")))
        self.mains_var.set(str(cfg.get("mains", "60 Hz (America)")))
        self.graph_sec_var.set(str(cfg.get("graph_sec", "10")))
        self.rotate_var.set(str(cfg.get("rotate_min", "Off")))
        self.lacev_v4_mode_var.set(bool(cfg.get("lacev_v4_layout", False)))
        self._on_source_mode_changed()
        self._log(f"Preset carregado: {name}")

    def _save_preset_dialog(self) -> None:
        name = simpledialog.askstring("Salvar Preset", "Nome do perfil de experimento:", parent=self.root)
        if not name or not name.strip():
            return
        name = name.strip()
        data = {
            "source_mode": self.source_mode_var.get(),
            "baudrate": self.baud_var.get(),
            "udp_port": self.udp_port_var.get(),
            "channels": self.channels_var.get(),
            "channel_names": self.channel_names_var.get(),
            "duration_min": self.duration_var.get(),
            "repeats": self.repeats_var.get(),
            "mains": self.mains_var.get(),
            "graph_sec": self.graph_sec_var.get(),
            "rotate_min": self.rotate_var.get(),
            "lacev_v4_layout": bool(self.lacev_v4_mode_var.get()),
        }
        ce.save_user_preset(name, data)
        self.presets = ce.load_all_presets()
        self.preset_cb["values"] = list(self.presets.keys())
        self.preset_var.set(name)
        self._log(f"Preset salvo: {name}")

    def _delete_selected_preset(self) -> None:
        name = self.preset_var.get()
        if name in ce.BUILTIN_PRESETS:
            messagebox.showinfo("Preset Padrao", "Presets internos nao podem ser removidos.", parent=self.root)
            return
        if ce.delete_user_preset(name):
            self.presets = ce.load_all_presets()
            keys = list(self.presets.keys())
            self.preset_cb["values"] = keys
            self.preset_var.set(keys[0])
            self._log(f"Preset removido: {name}")

    # ----------------------------- THREAD-SAFE QUEUES -----------------------------

    def _log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_queue.put(f"[{ts}] {msg}")
        logger.info(msg)

    def _set_status(self, msg: str) -> None:
        self.ui_queue.put(("status", str(msg)))
        self._log(msg)

    def _set_status_silent(self, msg: str) -> None:
        self.ui_queue.put(("status", str(msg)))

    def _set_buttons_state(self, busy: bool) -> None:
        self.ui_queue.put(("buttons", bool(busy)))

    def _set_progress(self, value: float, countdown_text: str | None = None) -> None:
        self.ui_queue.put(("progress", (float(value), countdown_text)))

    def _drain_ui_queues(self) -> None:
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
                    self.log_text.delete("1.0", f"{line_count - MAX_LOG_LINES}.0")
                self.log_text.see(tk.END)
                self.log_text.config(state=tk.DISABLED)
            except Exception:
                pass

        latest_status = None
        latest_progress = None
        latest_buttons = None
        extra_actions = []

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
            else:
                extra_actions.append((kind, payload))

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
                self.preflight_btn.config(state=tk.DISABLED)
                self.stop_btn.config(state=tk.NORMAL)
                self.mark_btn.config(state=tk.NORMAL if self.is_capturing else tk.DISABLED)
                self.light_btn.config(state=tk.NORMAL if self.is_capturing else tk.DISABLED)
                self.port_cb.config(state=tk.DISABLED)
                self.source_cb.config(state=tk.DISABLED)
                self.baud_cb.config(state=tk.DISABLED)
                self.ch_spin.config(state=tk.DISABLED)
                self.rotate_cb.config(state=tk.DISABLED)
                self.btn_browse.config(state=tk.DISABLED)
                self.chk_v4.config(state=tk.DISABLED)
            else:
                self.start_btn.config(state=tk.NORMAL)
                self.preflight_btn.config(state=tk.NORMAL)
                self.stop_btn.config(state=tk.DISABLED)
                self.mark_btn.config(state=tk.DISABLED)
                self.light_btn.config(state=tk.DISABLED)
                self.port_cb.config(state="normal")
                self.source_cb.config(state="readonly")
                self.ch_spin.config(state="readonly")
                self.rotate_cb.config(state="readonly")
                self.btn_browse.config(state=tk.NORMAL)
                self.chk_v4.config(state=tk.NORMAL)
                self._on_source_mode_changed()

        for kind, payload in extra_actions:
            if kind == "channels_update":
                n_ch, names = payload
                self._rebuild_channel_toggles(n_ch, names)
            elif kind == "preflight_report":
                PreFlightReportDialog(self.root, payload)

        self._queue_job = self.root.after(40, self._drain_ui_queues)

    # ----------------------------- PLOTTING & LIVE METRICS -----------------------------

    def _setup_plot(self) -> None:
        self.fig = Figure(figsize=(10.5, 4.0), dpi=100, facecolor=PALETTE["surface"])
        self.ax = self.fig.add_subplot(111)
        self._style_axes()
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

    def _parse_channel_names(self, raw_text: str, n_ch: int) -> list[str]:
        names = [c.strip() for c in (raw_text or "").split(",") if c.strip()]
        while len(names) < n_ch:
            names.append(f"C{len(names) + 1}")
        return names[:n_ch]

    def _get_channel_names_list(self, n_ch: int) -> list[str]:
        return self._parse_channel_names(self.channel_names_var.get(), n_ch)

    def _ensure_buffer_capacity(self, detected_hz: float) -> None:
        graph_s = self._get_graph_seconds()
        eff_hz = detected_hz if detected_hz >= 1.0 else ce.DEFAULT_SIM_HZ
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
        gaps = stats["total_gaps"]

        if (self.is_capturing or self.is_preflight) and hz > 0.0:
            self._ensure_buffer_capacity(hz)
            self.hz_badge_var.set(f"Sensor Hz: {hz:.2f} Hz (auto)")
            self.hz_badge.config(bg=PALETTE["ok_bg"], fg=PALETTE["ok_fg"])

            mains_hz = self._get_mains_hz()
            f_alias = ce.compute_mains_alias_hz(hz, mains_hz)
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

            env_txt = ""
            if "temp_c" in self._latest_env:
                env_txt += f" | T={self._latest_env['temp_c']:.1f}C"
            if "rh_pct" in self._latest_env:
                env_txt += f" RH={self._latest_env['rh_pct']:.0f}%"
            ch_txt = f" | Ch:{det_ch}" if det_ch else ""
            self.packets_var.set(
                f"Pacotes: {total_p:,} | Invalidos: {bad_p} | Jitter: {jitter_ms:.2f} ms | Gaps: {gaps}{ch_txt}{env_txt}"
            )

            with self._buffer_lock:
                n_ch = self.active_channels
                ch_arrays = [
                    np.fromiter(self.plot_buffers[i], dtype=np.float64) if self.plot_buffers[i] else np.empty(0)
                    for i in range(n_ch)
                ]
                latest_t = self.plot_time_buf[-1] if self.plot_time_buf else 0.0

            # Live per-channel QA & cross-organ synchrony (C1 vs Ck)
            health_parts = []
            for i in range(n_ch):
                arr = ch_arrays[i]
                if arr.size < 10:
                    continue
                fin = arr[np.isfinite(arr)]
                if fin.size < 5:
                    health_parts.append(f"C{i+1}:NaN")
                    continue
                sd = float(np.std(fin))
                med = float(np.median(fin))
                mad = float(np.median(np.abs(fin - med))) + 1e-9
                sp = int(np.sum(np.abs(fin - med) > ce.SPIKE_MAD_MULT * mad))
                if sd < 1e-6:
                    health_parts.append(f"C{i+1}:FLAT")
                elif sp > max(3, int(0.05 * fin.size)):
                    health_parts.append(f"C{i+1}:SPK({sp})")
                else:
                    health_parts.append(f"C{i+1}:OK")

            sync_map = ce.compute_live_synchrony(ch_arrays, hz, ref_idx=0) if n_ch >= 2 else {}
            if sync_map and latest_t > 0.0:
                self.sync_time_hist.append(latest_t)
                sync_summary = []
                for k, vals in sync_map.items():
                    self.sync_r_hist[k].append(vals["pearson_r"])
                    self.sync_coh_hist[k].append(vals["bio_coherence"])
                    if math.isfinite(vals["pearson_r"]):
                        sync_summary.append(f"r1-{k+1}={vals['pearson_r']:+.2f}")
                if sync_summary:
                    health_parts.append("Sync(" + ",".join(sync_summary[:3]) + ")")

            if health_parts:
                self.ch_health_var.set(" | ".join(health_parts))
        elif not self.is_capturing and not self.is_preflight and total_p == 0:
            self.hz_badge_var.set("Sensor Hz: aguardando sinal...")
            self.hz_badge.config(bg=PALETTE["surface_alt"], fg=PALETTE["fg_muted"])
            self.alias_badge_var.set("Aliasing: --")
            self.alias_badge.config(bg=PALETTE["surface_alt"], fg=PALETTE["fg_muted"])

        if self.is_capturing and self.capture_start_wall and self.capture_end_wall:
            now_w = time.time()
            total = max(self.capture_end_wall - self.capture_start_wall, 0.001)
            remaining = max(self.capture_end_wall - now_w, 0.0)
            perc = (1.0 - remaining / total) * 100.0
            mins, secs = divmod(int(remaining), 60)
            hrs, mins = divmod(mins, 60)
            cd_str = f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs > 0 else f"{mins:02d}:{secs:02d}"
            self._set_progress(perc, f"Restante: {cd_str} ({perc:.1f}%)")
            self._set_status_silent(f"Capturando ({hz:.1f} Hz | {self.active_channels} ch) - restante {cd_str}")

        self._metrics_job = self.root.after(METRICS_UPDATE_MS, self._schedule_metrics_update)

    def _schedule_plot_update(self) -> None:
        self._update_plot()
        self._plot_job = self.root.after(GRAPH_UPDATE_MS, self._schedule_plot_update)

    def _update_plot(self) -> None:
        view_mode = self.view_mode_var.get()
        graph_s = self._get_graph_seconds()
        hz = self.rate_estimator.get_stats()["hz"]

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
                for bname, fl, fh, col in PLANT_BANDS_LIVE:
                    if fl < 0.5 * hz:
                        self.ax.axvspan(fl, min(fh, 0.5 * hz), color=col, alpha=0.10)
                        self.ax.text(
                            math.sqrt(fl * min(fh, 0.5 * hz)), 0.96, bname,
                            transform=self.ax.get_xaxis_transform(),
                            color=col, fontsize=8, fontweight="bold", ha="center", va="top",
                        )
                plotted = False
                for i in range(n_ch):
                    if not self.ch_visible_vars[i].get():
                        continue
                    y = ch_arrays[i]
                    valid = np.isfinite(y)
                    if int(np.sum(valid)) < 32:
                        continue
                    yv = y[valid] - np.mean(y[valid])
                    win = np.hanning(yv.size)
                    yf = np.fft.rfft(yv * win)
                    freqs = np.fft.rfftfreq(yv.size, d=1.0 / hz)
                    psd = (np.abs(yf) ** 2) / (hz * np.sum(win ** 2) + 1e-12)
                    mask = (freqs >= 0.01) & (freqs <= min(5.0, 0.5 * hz))
                    if np.any(mask):
                        self.ax.semilogy(freqs[mask], np.maximum(psd[mask], 1e-12), linewidth=1.2, color=CHANNEL_COLORS[i], label=ch_names[i])
                        plotted = True
                self.ax.set_xscale("log")
                self.ax.set_xlim(0.01, min(5.0, max(1.0, 0.5 * hz)))
                self.ax.set_xlabel("Frequency (Hz, log scale)")
                self.ax.set_ylabel("PSD (unit^2/Hz)")
                self.ax.set_title(f"Live Power Spectrum (fs = {hz:.2f} Hz | Window = {graph_s:.0f} s)")
                if plotted:
                    self.ax.legend(loc="lower left", fontsize=8, facecolor=PALETTE["surface"], edgecolor=PALETTE["border"], labelcolor=PALETTE["fg"])

            elif view_mode == "Live Synchrony (C1 vs Ch)":
                plotted = False
                if len(self.sync_time_hist) >= 2 and n_ch >= 2:
                    ts_sync = np.fromiter(self.sync_time_hist, dtype=np.float64)
                    t_rel = ts_sync - ts_sync[-1]
                    ref_name = ch_names[0]
                    for k in range(1, n_ch):
                        if not self.ch_visible_vars[k].get():
                            continue
                        r_vals = np.fromiter(self.sync_r_hist[k], dtype=np.float64)
                        c_vals = np.fromiter(self.sync_coh_hist[k], dtype=np.float64)
                        m_len = min(t_rel.size, r_vals.size)
                        if m_len >= 2:
                            self.ax.plot(t_rel[-m_len:], r_vals[-m_len:], linewidth=1.4, color=CHANNEL_COLORS[k], label=f"r({ref_name},{ch_names[k]})")
                            plotted = True
                        m_len_c = min(t_rel.size, c_vals.size)
                        if m_len_c >= 2 and np.any(np.isfinite(c_vals[-m_len_c:])):
                            self.ax.plot(t_rel[-m_len_c:], c_vals[-m_len_c:], linewidth=1.0, linestyle="--", alpha=0.8, color=CHANNEL_COLORS[k], label=f"Coh({ref_name},{ch_names[k]})")
                self.ax.axhline(0.0, color=PALETTE["fg_muted"], linewidth=0.8, alpha=0.6)
                self.ax.set_ylim(-1.05, 1.05)
                self.ax.set_xlabel("Time Relative to Now (s)")
                self.ax.set_ylabel("Correlation r [-1,1] / Coherence [0,1]")
                self.ax.set_title(f"Live Cross-Organ Synchrony ({ch_names[0]} vs Channels | Bio 0.008-3.5 Hz)")
                if plotted:
                    self.ax.legend(loc="lower left", fontsize=8, ncol=2, facecolor=PALETTE["surface"], edgecolor=PALETTE["border"], labelcolor=PALETTE["fg"])

            else:
                plotted = False
                if t_arr.size > 0:
                    t_latest = t_arr[-1]
                    t_rel = t_arr - t_latest
                    keep = t_rel >= -graph_s
                    t_plot = t_rel[keep]
                    for i in range(n_ch):
                        if not self.ch_visible_vars[i].get():
                            continue
                        y = ch_arrays[i]
                        if y.size == t_arr.size:
                            self.ax.plot(t_plot, y[keep], linewidth=1.15, color=CHANNEL_COLORS[i], label=ch_names[i])
                            plotted = True
                    for mt in markers:
                        m_rel = mt - t_latest
                        if -graph_s <= m_rel <= 0.0:
                            self.ax.axvline(m_rel, color="#fbbf24", linestyle=":", linewidth=1.2, alpha=0.85)
                self.ax.set_xlim(-graph_s, 0.0)
                hz_txt = f" | {hz:.2f} Hz" if hz > 0.0 else ""
                self.ax.set_title(f"Plant Electrome Waveform (last {graph_s:.0f} s{hz_txt})")
                self.ax.set_xlabel("Time Relative to Now (s)")
                self.ax.set_ylabel("Amplitude")
                if plotted:
                    self.ax.legend(loc="upper right", fontsize=8, facecolor=PALETTE["surface"], edgecolor=PALETTE["border"], labelcolor=PALETTE["fg"])

            self.fig.tight_layout(pad=0.9)
            self.canvas.draw_idle()
        except Exception:
            pass

    # ----------------------------- PORTS, DRIVERS & FILE LOGS -----------------------------

    def _refresh_ports_once(self) -> None:
        ports = ce.list_serial_ports()
        real_ports = [p for p in ports if p != "SIMULATE"]
        new_real = [p for p in real_ports if p not in self._known_sensor_ports]
        self._known_sensor_ports = set(real_ports)

        self.port_cb["values"] = ports
        current = self.port_cb.get().strip()
        if ports and (not current or current not in ports):
            self.port_cb.set(ports[0])
        elif new_real and current == "SIMULATE":
            self.port_cb.set(new_real[0])
            self._log(f"Sensor serial detectado e selecionado: {new_real[0]}")

    def _schedule_port_refresh(self) -> None:
        if self._port_refresh_job is not None:
            try:
                self.root.after_cancel(self._port_refresh_job)
            except Exception:
                pass
        if not self.is_capturing and not self.is_preflight:
            self._refresh_ports_once()
        self._port_refresh_job = self.root.after(PORT_REFRESH_MS, self._schedule_port_refresh)

    def _choose_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.dir_var.get())
        if d:
            self.dir_var.set(d)

    def _setup_linux_serial_permissions(self, target_port: str | None = None, ask_confirm: bool = True) -> bool:
        """Runs 1-click graphical Linux USB-serial permission setup via PolicyKit (pkexec)."""
        port_label = target_port or "USB-Serial"
        if ask_confirm:
            ok_go = messagebox.askyesno(
                "Liberar Permissao do Sensor USB",
                f"Para acessar o sensor ({port_label}) no Linux, e necessario liberar a permissao de porta serial "
                "(configuracao feita apenas uma vez).\n\n"
                "Deseja liberar automaticamente agora?\n"
                "O sistema abrira a janela padrao pedindo sua senha de login.",
                parent=self.root,
            )
            if not ok_go:
                return False

        pkexec_bin = shutil.which("pkexec")
        if not pkexec_bin:
            messagebox.showerror(
                "Autenticacao Grafica Indisponivel",
                "O utilitario 'pkexec' nao foi encontrado neste sistema.\n\n"
                "Execute no terminal:\n"
                "  sudo usermod -aG dialout $USER",
                parent=self.root,
            )
            return False

        candidates = [
            Path(resource_path("installer/setup_linux_serial.sh")),
            Path(__file__).resolve().parent / "installer" / "setup_linux_serial.sh",
        ]
        script_src = next((p for p in candidates if p.is_file()), None)
        if script_src is None:
            messagebox.showerror(
                "Script Nao Encontrado",
                "Nao foi possivel localizar installer/setup_linux_serial.sh.",
                parent=self.root,
            )
            return False

        current_user = getpass.getuser()
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", prefix="lacev_serial_setup_", suffix=".sh", dir="/tmp", delete=False
            ) as tf:
                tf.write(script_src.read_bytes())
                tmp_path = tf.name
            os.chmod(tmp_path, 0o755)

            res = subprocess.run(
                [pkexec_bin, "/bin/bash", tmp_path, current_user],
                capture_output=True,
                text=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired:
            messagebox.showerror("Tempo Esgotado", "A autenticacao expirou antes de ser concluida.", parent=self.root)
            return False
        except Exception as e:
            messagebox.showerror("Erro ao Liberar Permissao", f"Falha ao executar pkexec: {e}", parent=self.root)
            return False
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

        if res.returncode == 0:
            self._log("Permissoes USB-Serial configuradas automaticamente com sucesso.")
            self._refresh_ports_once()
            return True
        if res.returncode in (126, 127):
            self._log("Configuracao automatica de permissao USB cancelada pelo usuario.")
            return False

        err_msg = (res.stderr or res.stdout or f"Codigo de saida {res.returncode}").strip()
        messagebox.showerror(
            "Falha ao Configurar Permissao USB",
            f"Nao foi possivel aplicar a regra de permissao automaticamente:\n\n{err_msg}",
            parent=self.root,
        )
        return False

    def _install_esp32_drivers(self) -> None:
        if platform.system() != "Windows":
            if self._setup_linux_serial_permissions(ask_confirm=True):
                messagebox.showinfo(
                    "Permissao USB Liberada",
                    "As permissoes de porta serial USB foram configuradas com sucesso.\n"
                    "O sensor ja esta pronto para uso imediato.",
                    parent=self.root,
                )
            return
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
            "Utilize o instalador LacevAppCap-Setup-x64.exe na pagina de Releases do GitHub para instalar automaticamente os drivers CP210x e CH340/CH341."
        )

    def _append_gap_csv(self, gap_rec: dict) -> None:
        if not self.active_meta_dir or not self.active_run_name:
            return
        try:
            ce.ensure_dir(self.active_meta_dir)
            gpath = os.path.join(self.active_meta_dir, f"{self.active_run_name}_gaps.csv")
            exists = os.path.exists(gpath) and os.path.getsize(gpath) > 0
            with open(gpath, "a", newline="", encoding="utf-8") as gf:
                w = csv.writer(gf)
                if not exists:
                    w.writerow(["gap_start_epoch", "gap_end_epoch", "gap_duration_s", "reason"])
                w.writerow([gap_rec["gap_start_epoch"], gap_rec["gap_end_epoch"], gap_rec["gap_duration_s"], gap_rec["reason"]])
            self._log(f"Aviso de lacuna (gap): {gap_rec['gap_duration_s']:.2f}s registrado em gaps.csv")
        except Exception:
            pass

    def _append_env_csv(self, ts_epoch: float, env_data: dict[str, float]) -> None:
        self._latest_env.update(env_data)
        if not self.active_meta_dir or not self.active_run_name:
            return
        try:
            ce.ensure_dir(self.active_meta_dir)
            epath = os.path.join(self.active_meta_dir, f"{self.active_run_name}_env.csv")
            exists = os.path.exists(epath) and os.path.getsize(epath) > 0
            iso_ts = datetime.fromtimestamp(ts_epoch, tz=timezone.utc).isoformat()
            with open(epath, "a", newline="", encoding="utf-8") as ef:
                w = csv.writer(ef)
                if not exists:
                    w.writerow(["timestamp", "iso_utc", "temp_c", "rh_pct", "light_state", "par"])
                w.writerow([
                    f"{ts_epoch:.6f}", iso_ts,
                    env_data.get("temp_c", ""), env_data.get("rh_pct", ""),
                    env_data.get("light_state", ""), env_data.get("par", ""),
                ])
        except Exception:
            pass

    def mark_event(self, custom_label: str | None = None) -> None:
        if not self.is_capturing or not self.active_meta_dir or not self.active_run_name:
            return
        label = (custom_label if custom_label is not None else (self.event_label_var.get() or "Event")).strip()
        ts_epoch = time.time()
        mono_t = time.perf_counter()
        elapsed_s = (ts_epoch - self.capture_start_wall) if self.capture_start_wall else 0.0
        iso_ts = datetime.fromtimestamp(ts_epoch, tz=timezone.utc).isoformat()

        self.active_events.append({"timestamp": round(ts_epoch, 6), "iso_utc": iso_ts, "elapsed_s": round(elapsed_s, 3), "label": label})
        with self._buffer_lock:
            self.event_marker_times.append(mono_t)

        try:
            ce.ensure_dir(self.active_meta_dir)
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

    def toggle_photoperiod_light(self) -> None:
        if not self.is_capturing:
            return
        self.light_on_state = not self.light_on_state
        label = "Light_On" if self.light_on_state else "Light_Off"
        self.light_btn.config(text="Light: ON" if self.light_on_state else "Light: OFF")
        self.mark_event(custom_label=label)
        self._append_env_csv(time.time(), {"light_state": 1.0 if self.light_on_state else 0.0})

    # ----------------------------- INPUT VALIDATION & PRE-FLIGHT -----------------------------

    def _validate_source_and_channels(self):
        source_mode = self.source_mode_var.get()
        if source_mode == "UDP Stream (Wi-Fi)":
            try:
                udp_p = int(self.udp_port_var.get())
                if not (1024 <= udp_p <= 65535):
                    raise ValueError
                port_or_udp = str(udp_p)
            except Exception:
                messagebox.showerror("Input Invalido", "Porta UDP deve ser um numero entre 1024 e 65535.")
                return None
            baud = ce.DEFAULT_BAUDRATE
        else:
            port_or_udp = self.port_cb.get().strip()
            if not port_or_udp:
                messagebox.showerror("Input Invalido", "Selecione uma porta serial ou SIMULATE.")
                return None
            if (
                os.name != "nt"
                and port_or_udp.upper() not in ("SIM", "SIMULATE")
                and os.path.exists(port_or_udp)
                and not os.access(port_or_udp, os.R_OK | os.W_OK)
            ):
                ok_perm = self._setup_linux_serial_permissions(target_port=port_or_udp, ask_confirm=True)
                if not ok_perm or not os.access(port_or_udp, os.R_OK | os.W_OK):
                    return None
            try:
                baud = int(self.baud_var.get())
                if baud <= 0:
                    raise ValueError
            except Exception:
                messagebox.showerror("Input Invalido", "Baudrate invalido.")
                return None

        ch_raw = self.channels_var.get().strip()
        if ch_raw.lower() == "auto":
            req_ch = None
        else:
            try:
                req_ch = int(ch_raw)
                if not (1 <= req_ch <= ce.MAX_CHANNELS):
                    raise ValueError
            except Exception:
                messagebox.showerror("Input Invalido", f"Canais deve ser Auto ou entre 1 e {ce.MAX_CHANNELS}.")
                return None
        return source_mode, port_or_udp, baud, req_ch

    def run_preflight_check(self, duration_s: float = 5.0) -> None:
        """Runs a 5-second diagnostic without saving files to verify electrodes, Hz, and noise."""
        if self.is_capturing or self.is_preflight:
            return
        sc = self._validate_source_and_channels()
        if not sc:
            return
        source_mode, port_or_udp, baud, req_ch = sc
        mains_hz = self._get_mains_hz()
        ch_names_raw = self.channel_names_var.get()

        def _worker():
            self.is_preflight = True
            self._set_buttons_state(True)
            self.rate_estimator.reset()
            self._latest_env.clear()
            with self._buffer_lock:
                self.plot_time_buf.clear()
                self.sync_time_hist.clear()
                for i in range(ce.MAX_CHANNELS):
                    self.plot_buffers[i].clear()
                for k in self.sync_r_hist:
                    self.sync_r_hist[k].clear()
                    self.sync_coh_hist[k].clear()

            diag_q: queue.Queue = queue.Queue(maxsize=READ_QUEUE_MAXSIZE)
            pf_stop = threading.Event()
            self.serial_stop = pf_stop
            detected_n = [req_ch or ce.DEFAULT_CHANNELS]

            def _on_ch_det(n_det: int):
                detected_n[0] = n_det
                self.active_channels = n_det
                self.ui_queue.put(("channels_update", (n_det, self._parse_channel_names(ch_names_raw, n_det))))

            if req_ch is not None:
                _on_ch_det(req_ch)

            sr = ce.StreamReader(
                source_mode=source_mode, port_or_udp=port_or_udp, baudrate=baud,
                num_channels=req_ch, out_queues=[diag_q], stop_event=pf_stop,
                rate_estimator=self.rate_estimator, status_cb=self._set_status,
                channels_detected_cb=_on_ch_det,
            )
            sr.start()
            self._set_status(f"Pre-Flight Check em andamento ({duration_s:.0f}s)...")

            collected: list[list[float]] = []
            t0 = time.time()
            while (time.time() - t0) < duration_s and not self.stop_event.is_set():
                pct = min(100.0, ((time.time() - t0) / duration_s) * 100.0)
                self._set_progress(pct, f"Pre-Flight: {pct:.0f}%")
                batch = []
                try:
                    batch.append(diag_q.get(timeout=0.05))
                    for _ in range(256):
                        batch.append(diag_q.get_nowait())
                except queue.Empty:
                    pass
                if batch:
                    n_ch = detected_n[0]
                    with self._buffer_lock:
                        for _ts, mono_t, vals in batch:
                            collected.append(vals)
                            self.plot_time_buf.append(mono_t)
                            for i in range(min(n_ch, len(vals))):
                                self.plot_buffers[i].append(vals[i])

            pf_stop.set()
            sr.join(timeout=2.5)

            n_ch = detected_n[0]
            ch_names = self._parse_channel_names(ch_names_raw, n_ch)
            st = self.rate_estimator.get_stats()
            if collected:
                mat = np.array([row[:n_ch] + [np.nan] * max(0, n_ch - len(row)) for row in collected], dtype=np.float64)
                samples_by_ch = [mat[:, i] for i in range(n_ch)]
            else:
                samples_by_ch = [np.empty(0, dtype=np.float64) for _ in range(n_ch)]

            report = ce.evaluate_preflight_signal(samples_by_ch, ch_names, st["hz"], mains_hz)
            self.is_preflight = False
            self._set_progress(0.0, "--:--")
            self._set_buttons_state(False)
            self._set_status(f"Pre-Flight concluido: {report['overall']} (fs={report['detected_hz']:.2f} Hz)")
            if not self.stop_event.is_set():
                self.ui_queue.put(("preflight_report", report))

        self.stop_event.clear()
        threading.Thread(target=_worker, daemon=True).start()

    # ----------------------------- CAPTURE CONTROL -----------------------------

    def _validate_capture_inputs(self):
        sc = self._validate_source_and_channels()
        if not sc:
            return None
        source_mode, port_or_udp, baud, req_ch = sc
        try:
            dur = float(self.duration_var.get())
            if dur <= 0:
                raise ValueError
        except Exception:
            messagebox.showerror("Input Invalido", "Tempo de captura (min) deve ser positivo.")
            return None
        try:
            rep = int(self.repeats_var.get())
            if rep <= 0:
                raise ValueError
        except Exception:
            messagebox.showerror("Input Invalido", "Numero de repeticoes deve ser inteiro positivo.")
            return None
        rot_str = self.rotate_var.get().strip()
        rotate_min = None if rot_str.lower() == "off" else float(rot_str)
        return source_mode, port_or_udp, baud, req_ch, dur, rep, rotate_min

    def start_capture(self) -> None:
        if self.is_capturing or self.is_preflight:
            return
        validated = self._validate_capture_inputs()
        if not validated:
            return
        source_mode, port_or_udp, baud, req_ch, dur_min, repeats, rotate_min = validated
        meas_name = ce.sanitize_filename(self.measure_name_var.get(), "measurement")
        base_dir = self.dir_var.get() or os.getcwd()
        lacev_v4_mode = bool(self.lacev_v4_mode_var.get())
        mains_hz = self._get_mains_hz()
        ch_names_raw = self.channel_names_var.get()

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
                    ce.ensure_dir(run_dir)
                    ce.ensure_dir(meta_dir)

                    self.active_run_dir = run_dir
                    self.active_meta_dir = meta_dir
                    self.active_run_name = run_name
                    self.active_events = []
                    self._latest_env.clear()
                    self.rate_estimator.reset()

                    with self._buffer_lock:
                        self.plot_time_buf.clear()
                        self.event_marker_times.clear()
                        self.sync_time_hist.clear()
                        for i in range(ce.MAX_CHANNELS):
                            self.plot_buffers[i].clear()
                        for k in self.sync_r_hist:
                            self.sync_r_hist[k].clear()
                            self.sync_coh_hist[k].clear()

                    self._set_status(f"Iniciando repeticao {r + 1}/{repeats}: {run_name}")

                    write_queue: queue.Queue = queue.Queue(maxsize=READ_QUEUE_MAXSIZE)
                    plot_queue: queue.Queue = queue.Queue(maxsize=READ_QUEUE_MAXSIZE)
                    serial_stop = threading.Event()
                    writer_stop = threading.Event()
                    ch_ready_event = threading.Event()
                    resolved_ch = [req_ch]

                    def _on_ch_detected(n_det: int):
                        resolved_ch[0] = n_det
                        self.active_channels = n_det
                        ch_ready_event.set()
                        names_now = self._parse_channel_names(ch_names_raw, n_det)
                        self.ui_queue.put(("channels_update", (n_det, names_now)))
                        self._log(f"Canais detectados automaticamente: {n_det} ({', '.join(names_now)})")

                    sr = ce.StreamReader(
                        source_mode=source_mode,
                        port_or_udp=port_or_udp,
                        baudrate=baud,
                        num_channels=req_ch,
                        out_queues=[write_queue, plot_queue],
                        stop_event=serial_stop,
                        rate_estimator=self.rate_estimator,
                        status_cb=self._set_status,
                        gap_cb=self._append_gap_csv,
                        env_cb=self._append_env_csv,
                        channels_detected_cb=_on_ch_detected,
                    )
                    self.serial_thread = sr
                    self.serial_stop = serial_stop
                    self.writer_stop = writer_stop
                    self.is_capturing = True
                    self._set_buttons_state(True)
                    sr.start()

                    # If Auto channel detection is enabled, wait briefly for first valid packet before creating channel CSVs
                    if req_ch is None:
                        self._set_status("Aguardando primeiro pacote para detectar numero de canais...")
                        wait_t0 = time.time()
                        while not ch_ready_event.is_set() and not self.stop_event.is_set() and (time.time() - wait_t0) < 10.0:
                            time.sleep(0.05)
                        if resolved_ch[0] is None:
                            resolved_ch[0] = ce.DEFAULT_CHANNELS
                            self._log(f"Timeout na auto-deteccao de canais; usando padrao {ce.DEFAULT_CHANNELS} canais.")
                    n_ch = resolved_ch[0]
                    self.active_channels = n_ch
                    ch_names = self._parse_channel_names(ch_names_raw, n_ch)
                    self.ui_queue.put(("channels_update", (n_ch, ch_names)))

                    cw = ce.ChunkWriter(
                        run_dir=run_dir,
                        measurement_name=meas_name,
                        run_name=run_name,
                        channel_names=ch_names,
                        in_q=write_queue,
                        stop_event=writer_stop,
                        rate_estimator=self.rate_estimator,
                        lacev_v4_layout=lacev_v4_mode,
                        rotate_minutes=rotate_min,
                        status_cb=self._set_status,
                    )
                    self.writer_thread = cw
                    cw.start()

                    run_start_wall = time.time()
                    self.capture_start_wall = run_start_wall
                    self.capture_end_wall = run_start_wall + dur_min * 60.0

                    while time.time() < self.capture_end_wall and not self.stop_event.is_set():
                        batch = []
                        try:
                            batch.append(plot_queue.get(timeout=0.05))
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
                                        v = vals[i] if i < len(vals) else float("nan")
                                        self.plot_buffers[i].append(v)

                    serial_stop.set()
                    sr.join(timeout=3.0)
                    writer_stop.set()
                    cw.join(timeout=8.0)

                    run_end_wall = time.time()
                    rstats = self.rate_estimator.get_stats()
                    det_hz = rstats["hz_median_session"] or rstats["hz"]
                    meta = {
                        "run_name": run_name,
                        "measurement_name": meas_name,
                        "repetition": r + 1,
                        "total_repetitions": repeats,
                        "source_mode": source_mode,
                        "start_epoch": round(run_start_wall, 6),
                        "end_epoch": round(run_end_wall, 6),
                        "start_iso_utc": datetime.fromtimestamp(run_start_wall, tz=timezone.utc).isoformat(),
                        "end_iso_utc": datetime.fromtimestamp(run_end_wall, tz=timezone.utc).isoformat(),
                        "duration_s": round(run_end_wall - run_start_wall, 3),
                        "baudrate": baud if source_mode == "Serial (USB)" else None,
                        "udp_port": int(port_or_udp) if source_mode == "UDP Stream (Wi-Fi)" else None,
                        "channels": ch_names,
                        "channel_auto_detected": req_ch is None,
                        "detected_fs_hz": round(det_hz, 4),
                        "jitter_ms": round(rstats["jitter_ms"], 4),
                        "mains_hz": mains_hz,
                        "computed_mains_alias_hz": round(ce.compute_mains_alias_hz(det_hz, mains_hz), 4) if det_hz > 0 else None,
                        "total_packets": rstats["total_packets"],
                        "invalid_packets": rstats["bad_packets"],
                        "total_gaps": rstats["total_gaps"],
                        "total_gap_duration_s": rstats["total_gap_s"],
                        "rotation_minutes": rotate_min,
                        "rotation_parts_created": cw.part_index,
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
                        f"Repeticao {r + 1}/{repeats} concluida | fs: {det_hz:.2f} Hz | gaps: {rstats['total_gaps']} | linhas: {cw.total_written}"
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
                self._set_status("Captura interrompida pelo usuario." if self.stop_event.is_set() else "Todas as capturas concluidas.")

        self.stop_event.clear()
        threading.Thread(target=run_all, daemon=True).start()

    def stop_capture(self) -> None:
        if not self.is_capturing and not self.is_preflight:
            return
        self._set_status("Interrompendo e salvando buffer...")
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


def main() -> None:
    root = tk.Tk(className="LacevAppCap")
    app = LACEVAppCapUI(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
