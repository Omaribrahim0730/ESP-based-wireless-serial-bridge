"""Live 60-Second Latency & Forensic Event Graph Window (Pure Tkinter, Zero External Deps)."""

import time
import tkinter as tk

from gui.theme import (
    BG_WINDOW,
    BG_CARD,
    BG_INPUT,
    FG_PRIMARY,
    FG_SECONDARY,
    FG_ACCENT,
    ACCENT_BLUE,
    ACCENT_GREEN,
    ACCENT_RED,
    ACCENT_AMBER,
    ACCENT_TEAL,
    FONT_CARD_TITLE,
    FONT_UI,
    FONT_UI_BOLD,
    FONT_SMALL,
    FONT_SMALL_BOLD,
    FONT_MONO_BOLD,
    get_palette,
    apply_theme_to_widget_tree,
    apply_windows_titlebar_theme,
    tag_widget_role,
    make_styled_button,
    get_dpi_scale,
    scale_px,
)


class TelemetryGraphWindow:
    """Pop-out live 60-second delivery latency & forensic event monitor.

    Zero CPU when closed: the 500 ms (2 Hz) refresh timer only runs while the window is open.
    """

    WINDOW_WIDTH = 760
    WINDOW_HEIGHT = 370
    WINDOW_SECONDS = 60.0
    BUCKET_SECONDS = 0.5
    REFRESH_MS = 500

    # Distinct palette for event markers & oscilloscope envelope
    COLOR_ESP_ARQ = "#7c3aed"     # Violet
    COLOR_JITTER_BAND = "#dbeafe" # Soft light blue min..max band
    COLOR_GRID = "#e2e8f0"
    COLOR_AXIS = "#94a3b8"
    COLOR_WARN_40 = "#ef4444"

    def __init__(self, app):
        self.app = app
        self.win = None
        self.canvas = None
        self._after_id = None
        self._is_open = False
        self._last_draw_items = 0
        self._last_bucket_count = 0

        # Header stat labels
        self._lbl_curr = None
        self._lbl_p99 = None
        self._lbl_avg = None
        self._lbl_max = None
        self._lbl_wlan = None
        self._lbl_counts = None

    def show(self):
        """Open or focus the Live Latency Graph window and start live 2 Hz updates."""
        if self.win is not None:
            try:
                if tk.Toplevel.winfo_exists(self.win):
                    self.win.deiconify()
                    self.win.lift()
                    self.win.focus_force()
                    self._is_open = True
                    self.redraw_now()
                    self._schedule_refresh()
                    return
            except Exception:
                self.win = None

        self._build_window()
        self.apply_theme(get_palette())
        self._is_open = True
        self.redraw_now()
        self._schedule_refresh()

    def apply_theme(self, palette: dict = None):
        """Repaint the Live Latency Graph window and canvas colors to match the active theme."""
        p = palette or get_palette()
        self.COLOR_ESP_ARQ = p["graph_esp_arq"]
        self.COLOR_JITTER_BAND = p["graph_jitter_band"]
        self.COLOR_GRID = p["graph_grid"]
        self.COLOR_AXIS = p["graph_axis"]
        self.COLOR_WARN_40 = p["graph_warn_40"]
        if self.win is None:
            return
        try:
            if not tk.Toplevel.winfo_exists(self.win):
                return
            apply_theme_to_widget_tree(self.win, p)
            apply_windows_titlebar_theme(self.win, p["is_dark"])
            if self.canvas is not None and self.canvas.winfo_exists():
                self.canvas.configure(
                    bg=p["bg_terminal"],
                    highlightbackground=p["border"],
                )
            for lbl, color_key in getattr(self, "_legend_items", []):
                if lbl is not None and lbl.winfo_exists():
                    lbl.configure(fg=p[color_key], bg=p["bg_window"])
            if self._is_open:
                self.redraw_now()
        except Exception:
            pass

    def close(self):
        """Hide the window and stop the refresh timer (0% CPU overhead when closed)."""
        self._is_open = False
        self._cancel_refresh()
        if self.win is not None:
            try:
                if tk.Toplevel.winfo_exists(self.win):
                    self.win.withdraw()
            except Exception:
                pass

    def destroy(self):
        """Permanently tear down the window during application exit."""
        self._is_open = False
        self._cancel_refresh()
        if self.win is not None:
            try:
                if tk.Toplevel.winfo_exists(self.win):
                    self.win.destroy()
            except Exception:
                pass
            self.win = None
            self.canvas = None

    def _cancel_refresh(self):
        if self._after_id is not None and self.win is not None:
            try:
                self.win.after_cancel(self._after_id)
            except Exception:
                pass
        self._after_id = None

    def _schedule_refresh(self):
        self._cancel_refresh()
        if not self._is_open or self.win is None:
            return
        try:
            if tk.Toplevel.winfo_exists(self.win):
                self._after_id = self.win.after(self.REFRESH_MS, self._refresh_tick)
        except Exception:
            self._after_id = None

    def _refresh_tick(self):
        self._after_id = None
        if not self._is_open or self.win is None:
            return
        try:
            if not tk.Toplevel.winfo_exists(self.win):
                self._is_open = False
                return
            self.redraw_now()
        except Exception:
            pass
        if self._is_open:
            self._schedule_refresh()

    def _clear_history(self):
        eng = getattr(self.app, "engine", None)
        if eng is not None and hasattr(eng, "clear_telemetry_history"):
            eng.clear_telemetry_history()
        self.redraw_now()

    def _build_window(self):
        s = get_dpi_scale(self.app.root)
        win = tk.Toplevel(self.app.root)
        win.title("Live Latency & Jitter Monitor (Last 60s)")
        win.configure(bg=BG_WINDOW)
        w_px = scale_px(self.WINDOW_WIDTH, s)
        h_px = scale_px(self.WINDOW_HEIGHT, s)
        win.geometry(f"{w_px}x{h_px}")
        win.minsize(scale_px(560, s), scale_px(290, s))
        win.protocol("WM_DELETE_WINDOW", self.close)
        self.win = win

        # Top stats bar
        p = get_palette()
        top_card = tag_widget_role(
            tk.Frame(win, bg=p["bg_card"], bd=0 if p["is_dark"] else 1, relief="flat" if p["is_dark"] else "groove",
                     highlightthickness=1, highlightbackground=p["border"], padx=scale_px(10, s), pady=scale_px(6, s)),
            "bottom_card",
        )
        top_card.pack(side=tk.TOP, fill=tk.X, padx=scale_px(8, s), pady=(scale_px(8, s), scale_px(4, s)))

        row1 = tag_widget_role(tk.Frame(top_card, bg=p["bg_card"]), "card")
        row1.pack(fill=tk.X)

        self._lbl_curr = tag_widget_role(tk.Label(row1, text="RTT: -- ms", font=FONT_MONO_BOLD, fg=p["fg_primary"], bg=p["bg_card"]), "status_dynamic")
        self._lbl_curr.pack(side="left", padx=(0, scale_px(12, s)))

        self._lbl_p99 = tag_widget_role(tk.Label(row1, text="1% Worst (60s): -- ms", font=FONT_MONO_BOLD, fg=p["status_warn"], bg=p["bg_card"]), "status_dynamic")
        self._lbl_p99.pack(side="left", padx=(0, scale_px(12, s)))

        self._lbl_avg = tag_widget_role(tk.Label(row1, text="Avg: -- ms", font=FONT_MONO_BOLD, fg=p["fg_secondary"], bg=p["bg_card"]), "status_dynamic")
        self._lbl_avg.pack(side="left", padx=(0, scale_px(12, s)))

        self._lbl_max = tag_widget_role(tk.Label(row1, text="Peak: -- ms", font=FONT_MONO_BOLD, fg=p["fg_secondary"], bg=p["bg_card"]), "status_dynamic")
        self._lbl_max.pack(side="left")

        btn_close = make_styled_button(row1, "Close", self.close, kind="secondary", font=FONT_SMALL_BOLD, padx=8, pady=1)
        btn_close.pack(side="right")
        btn_clear = make_styled_button(row1, "Clear", self._clear_history, kind="secondary", font=FONT_SMALL_BOLD, padx=8, pady=1)
        btn_clear.pack(side="right", padx=(0, scale_px(6, s)))

        row2 = tag_widget_role(tk.Frame(top_card, bg=p["bg_card"]), "card")
        row2.pack(fill=tk.X, pady=(scale_px(3, s), 0))

        self._lbl_counts = tag_widget_role(
            tk.Label(
                row2,
                text="FEC: 0 | PC-ARQ: 0 | ESP-ARQ: 0 | Dup: 0",
                font=FONT_SMALL,
                fg=p["fg_secondary"],
                bg=p["bg_card"],
                anchor="w",
            ),
            "fg_secondary",
        )
        self._lbl_counts.pack(side="left")

        self._lbl_wlan = tag_widget_role(
            tk.Label(
                row2,
                text="Wi-Fi: --",
                font=FONT_SMALL_BOLD,
                fg=p["fg_accent"],
                bg=p["bg_card"],
                anchor="e",
            ),
            "status_dynamic",
        )
        self._lbl_wlan.pack(side="right")

        # Bottom legend strip — packed BEFORE plot_card(expand=True) so it is NEVER clipped!
        legend = tag_widget_role(tk.Frame(win, bg=p["bg_window"], padx=scale_px(10, s), pady=scale_px(4, s)), "window")
        legend.pack(side=tk.BOTTOM, fill=tk.X)
        self._legend_items = []
        legend_defs = [
            ("\u2501 Median", "data_tx"),
            ("\u2592 Min-Max Band", "fg_accent"),
            ("\u2503 Spike \u226525ms", "status_err"),
            ("\u2504 1% Worst (P99)", "status_warn"),
            ("\u2504 40ms Warn", "graph_warn_40"),
            ("\u25cf PC-ARQ", "status_err"),
            ("\u25b2 Dup", "status_warn"),
            ("\u25cf ESP-ARQ", "graph_esp_arq"),
            ("\u25cf FEC", "status_teal"),
            ("\u2506 WLAN/Drop/OS", "status_err"),
        ]
        for txt, color_key in legend_defs:
            lbl = tag_widget_role(
                tk.Label(legend, text=txt, font=FONT_SMALL_BOLD, fg=p[color_key], bg=p["bg_window"]),
                "skip",
            )
            lbl.pack(side="left", padx=(0, scale_px(7, s)))
            self._legend_items.append((lbl, color_key))

        # Main plot canvas card
        plot_card = tag_widget_role(
            tk.Frame(win, bg=p["bg_card"], bd=0 if p["is_dark"] else 1, relief="flat" if p["is_dark"] else "groove",
                     highlightthickness=1, highlightbackground=p["border"], padx=scale_px(6, s), pady=scale_px(6, s)),
            "bottom_card",
        )
        plot_card.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=scale_px(8, s), pady=scale_px(2, s))

        self.canvas = tk.Canvas(
            plot_card,
            bg=p["bg_terminal"],
            highlightthickness=1,
            highlightbackground=p["border"],
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.bind("<Configure>", lambda _e: self.redraw_now())

    @staticmethod
    def _pick_y_ceiling(peak_ms: float) -> float:
        """Choose a clean Y-axis ceiling in ms with a 50 ms floor."""
        target = max(50.0, float(peak_ms) * 1.15)
        for step in (50.0, 80.0, 100.0, 150.0, 200.0, 300.0, 500.0, 1000.0):
            if target <= step:
                return step
        return float(((int(target) // 250) + 1) * 250)

    def redraw_now(self):
        """Fetch the latest 60-second snapshot from BridgeEngine and redraw the canvas."""
        if self.win is None or self.canvas is None:
            return
        try:
            if not tk.Toplevel.winfo_exists(self.win):
                return
        except Exception:
            return

        eng = getattr(self.app, "engine", None)
        now_m = time.monotonic()
        samples = []
        events = []
        telem = None
        connected = False

        if eng is not None and hasattr(eng, "get_telemetry_graph_snapshot"):
            try:
                now_m, samples, events, telem = eng.get_telemetry_graph_snapshot(self.WINDOW_SECONDS)
                connected = bool(eng.is_connected())
            except Exception:
                telem = None

        self._update_header_labels(telem, connected, len(samples))
        self._draw_canvas(now_m, samples, events, telem, connected)

    def _update_header_labels(self, telem, connected: bool, sample_count: int):
        p = get_palette()
        if not telem or not connected:
            self._lbl_curr.config(text="RTT: Standby", fg=p["fg_secondary"], bg=p["bg_card"])
            self._lbl_p99.config(text="1% Worst (60s): --", fg=p["fg_secondary"], bg=p["bg_card"])
            self._lbl_avg.config(text="Avg (60s): --", fg=p["fg_secondary"], bg=p["bg_card"])
            self._lbl_max.config(text="Peak (60s): --", fg=p["fg_secondary"], bg=p["bg_card"])
            self._lbl_counts.config(text="Start bridge and connect to ESP to plot real-time delivery latency.")
            self._lbl_wlan.config(text="Wi-Fi: --", fg=p["fg_secondary"], bg=p["bg_card"])
            return

        last_ms = float(telem.get("last_rtt_ms", 0.0))
        p99_ms = float(telem.get("p99_rtt_ms", last_ms))
        avg_ms = float(telem.get("avg_60s_rtt_ms", telem.get("avg_rtt_ms", 0.0)))
        max_ms = float(telem.get("max_60s_rtt_ms", telem.get("max_rtt_ms", 0.0)))

        curr_col = p["status_ok"] if last_ms < 20.0 else (p["status_warn"] if last_ms < 40.0 else p["status_err"])
        p99_col = p["status_ok"] if p99_ms < 25.0 else (p["status_warn"] if p99_ms < 45.0 else p["status_err"])

        self._lbl_curr.config(text=f"RTT: {last_ms:4.1f} ms", fg=curr_col, bg=p["bg_card"])
        self._lbl_p99.config(text=f"1% Worst (60s): {p99_ms:4.1f} ms", fg=p99_col, bg=p["bg_card"])
        self._lbl_avg.config(text=f"Avg: {avg_ms:4.1f} ms", fg=p["fg_primary"], bg=p["bg_card"])
        self._lbl_max.config(text=f"Peak: {max_ms:4.1f} ms", fg=p["fg_primary"], bg=p["bg_card"])

        fec = int(telem.get("fec_recoveries", 0))
        pc_arq = int(telem.get("arq_retries", 0))
        esp_arq = int(telem.get("esp_arq_retries", 0))
        dups = int(telem.get("dup_acks", 0))
        dup_dt = telem.get("last_dup_esp_delta_ms")
        dt_part = f" | Last Dup \u0394t_esp: {dup_dt:.1f} ms" if dup_dt is not None else ""
        mac_ackto = int(telem.get("esp_mac_ack_to", 0) or 0)
        mac_txok = int(telem.get("esp_mac_tx_ok", 0) or 0)
        mac_part = f" | ESP-MAC AckTO: {mac_ackto}" if (mac_ackto > 0 or mac_txok > 0) else ""
        self._lbl_counts.config(
            text=f"Samples (60s): {sample_count} | FEC: {fec} | PC-ARQ: {pc_arq} | ESP-ARQ: {esp_arq} | Dup: {dups}{mac_part}{dt_part}"
        )

        rssi = telem.get("wlan_rssi_dbm")
        esp_rssi = telem.get("esp_rssi_dbm")
        esp_nf = telem.get("esp_noise_dbm")
        tx_mbps = float(telem.get("wlan_tx_mbps", 0.0) or 0.0)
        nf_str = f" NF {esp_nf}" if esp_nf is not None else ""
        rate_str = f" {tx_mbps:.0f}M" if tx_mbps > 0 else ""
        if rssi is not None and esp_rssi is not None:
            worst = min(rssi, esp_rssi)
            rssi_col = ACCENT_GREEN if worst >= -67 else (ACCENT_AMBER if worst >= -78 else ACCENT_RED)
            self._lbl_wlan.config(
                text=f"Wi-Fi: PC {rssi} dBm / ESP {esp_rssi} dBm{nf_str}{rate_str}",
                fg=rssi_col,
            )
        elif rssi is not None:
            rssi_col = ACCENT_GREEN if rssi >= -67 else (ACCENT_AMBER if rssi >= -78 else ACCENT_RED)
            rate_full = f"  {tx_mbps:.0f} Mbps" if tx_mbps > 0 else ""
            self._lbl_wlan.config(text=f"Wi-Fi: {rssi} dBm{nf_str}{rate_full}", fg=rssi_col)
        elif esp_rssi is not None:
            rssi_col = ACCENT_GREEN if esp_rssi >= -67 else (ACCENT_AMBER if esp_rssi >= -78 else ACCENT_RED)
            self._lbl_wlan.config(text=f"Wi-Fi: ESP {esp_rssi} dBm{nf_str}", fg=rssi_col)
        else:
            self._lbl_wlan.config(text="Wi-Fi: N/A", fg=FG_SECONDARY)

    def _draw_canvas(self, now_m: float, samples, events, telem, connected: bool):
        c = self.canvas
        c.delete("all")
        self._last_bucket_count = 0

        s = get_dpi_scale(self.win)
        w = max(int(c.winfo_width()), scale_px(480, s))
        h = max(int(c.winfo_height()), scale_px(180, s))

        pad_l = scale_px(46, s)
        pad_r = scale_px(16, s)
        pad_t = scale_px(14, s)
        pad_b = scale_px(24, s)
        plot_w = max(40, w - pad_l - pad_r)
        plot_h = max(40, h - pad_t - pad_b)

        # Compute Y ceiling
        peak_val = 40.0
        for _, rtt_ms, _ in samples:
            if rtt_ms > peak_val:
                peak_val = rtt_ms
        for _, rtt_ms, tag in events:
            if tag not in ("WLAN", "DROP", "STALL", "SCAN", "RX_FRZ", "PM_SLP") and rtt_ms > peak_val:
                peak_val = rtt_ms
        y_max = self._pick_y_ceiling(peak_val)

        def x_of(t_mono: float) -> float:
            age = max(0.0, min(self.WINDOW_SECONDS, now_m - t_mono))
            frac = 1.0 - (age / self.WINDOW_SECONDS)
            return pad_l + frac * plot_w

        def y_of(ms: float) -> float:
            clamped = max(0.0, min(y_max, float(ms)))
            return pad_t + plot_h * (1.0 - (clamped / y_max))

        # Background grid (horizontal: 4 intervals)
        for i in range(5):
            val = y_max * (i / 4.0)
            y = y_of(val)
            c.create_line(pad_l, y, pad_l + plot_w, y, fill=self.COLOR_GRID, width=1)
            c.create_text(
                pad_l - scale_px(6, s),
                y,
                text=f"{int(round(val))}",
                anchor="e",
                font=FONT_SMALL,
                fill=FG_SECONDARY,
            )

        # Vertical time grid (-60s .. 0s)
        for sec in (60, 45, 30, 15, 0):
            x = pad_l + plot_w * (1.0 - (sec / self.WINDOW_SECONDS))
            c.create_line(x, pad_t, x, pad_t + plot_h, fill=self.COLOR_GRID, width=1)
            lbl = "Now" if sec == 0 else f"-{sec}s"
            c.create_text(
                x,
                pad_t + plot_h + scale_px(11, s),
                text=lbl,
                anchor="center",
                font=FONT_SMALL,
                fill=FG_SECONDARY,
            )

        # Axes border
        c.create_rectangle(pad_l, pad_t, pad_l + plot_w, pad_t + plot_h, outline=self.COLOR_AXIS, width=1)
        c.create_text(
            pad_l - scale_px(32, s),
            pad_t + scale_px(4, s),
            text="ms",
            anchor="w",
            font=FONT_SMALL_BOLD,
            fill=FG_SECONDARY,
        )

        # 40 ms warning reference line
        y_warn = y_of(40.0)
        c.create_line(
            pad_l, y_warn, pad_l + plot_w, y_warn,
            fill=self.COLOR_WARN_40, width=1, dash=(4, 4),
        )
        c.create_text(
            pad_l + scale_px(4, s),
            y_warn - scale_px(7, s),
            text="40 ms warn",
            anchor="w",
            font=FONT_SMALL,
            fill=self.COLOR_WARN_40,
        )

        # Rolling 1% Worst (P99) dashed line
        if telem and samples:
            p99_ms = float(telem.get("p99_rtt_ms", 0.0))
            if p99_ms > 0.0:
                y_p99 = y_of(p99_ms)
                c.create_line(
                    pad_l, y_p99, pad_l + plot_w, y_p99,
                    fill=ACCENT_AMBER, width=max(1, scale_px(1, s)), dash=(6, 3),
                )
                lbl_y = y_p99 - scale_px(8, s) if y_p99 > (pad_t + scale_px(16, s)) else y_p99 + scale_px(9, s)
                c.create_text(
                    pad_l + plot_w - scale_px(4, s),
                    lbl_y,
                    text=f"1% Worst: {p99_ms:.1f} ms",
                    anchor="e",
                    font=FONT_SMALL_BOLD,
                    fill=ACCENT_AMBER,
                )

        # Bucket raw samples into fixed 0.5s intervals (<= 120 buckets across 60s)
        # for O(1) constant CPU and crisp oscilloscope-style Min/Median/Max clarity.
        if samples:
            bucket_map = {}
            b_sec = self.BUCKET_SECONDS
            for t_m, rtt_ms, had_retry in samples:
                age = now_m - t_m
                if age < 0.0 or age > self.WINDOW_SECONDS:
                    continue
                b_idx = int(t_m / b_sec)
                entry = bucket_map.get(b_idx)
                if entry is None:
                    bucket_map[b_idx] = [t_m, [rtt_ms], bool(had_retry)]
                else:
                    entry[0] = t_m
                    entry[1].append(rtt_ms)
                    if had_retry:
                        entry[2] = True

            buckets = []
            for b_idx in sorted(bucket_map.keys()):
                last_t, vals, had_ret = bucket_map[b_idx]
                vals.sort()
                n_v = len(vals)
                mn = vals[0]
                mx = vals[-1]
                med = vals[n_v // 2] if (n_v & 1) else 0.5 * (vals[n_v // 2 - 1] + vals[n_v // 2])
                # Use bucket midpoint clamped to [now_m - WINDOW_SECONDS, now_m]
                raw_t = last_t if n_v == 1 else (b_idx + 0.5) * b_sec
                t_plot = min(now_m, max(now_m - self.WINDOW_SECONDS, raw_t))
                buckets.append((t_plot, mn, med, mx, had_ret))
            self._last_bucket_count = len(buckets)

            # Split into contiguous segments on >4s gaps
            segments = []
            cur_seg = []
            prev_t = None
            for bk in buckets:
                if prev_t is not None and (bk[0] - prev_t) > 4.0:
                    if cur_seg:
                        segments.append(cur_seg)
                    cur_seg = []
                cur_seg.append(bk)
                prev_t = bk[0]
            if cur_seg:
                segments.append(cur_seg)

            # Crisp thin stroke (1px on 1080p, max 2px on 4K — never a blurry thick wall)
            line_w = 1 if s < 1.5 else 2
            stem_w = 1

            # 1. Soft shaded Min..Max jitter envelope behind the median curve
            #    Cap spike buckets at normal baseline ceiling so isolated spikes render
            #    as crisp thin vertical stems instead of giant blue tents.
            for seg in segments:
                if len(seg) >= 2:
                    top_pts = []
                    bot_pts = []
                    has_spread = False
                    for t_plot, mn, med, mx, had_ret in seg:
                        x = x_of(t_plot)
                        is_spike = (mx >= 25.0 or (had_ret and (mx - med) >= 4.0))
                        band_hi = min(mx, max(med + 8.0, 20.0)) if is_spike else mx
                        y_mx = y_of(band_hi)
                        y_mn = y_of(mn)
                        if abs(y_mn - y_mx) >= 1.5:
                            has_spread = True
                        top_pts.extend((x, y_mx))
                        bot_pts.append((x, y_mn))
                    if has_spread:
                        poly = list(top_pts)
                        for bx, by in reversed(bot_pts):
                            poly.extend((bx, by))
                        c.create_polygon(*poly, fill=self.COLOR_JITTER_BAND, outline="")

            # 2. Razor-sharp Median baseline curve
            for seg in segments:
                if len(seg) >= 2:
                    med_coords = []
                    for t_plot, _, med, _, _ in seg:
                        med_coords.extend((x_of(t_plot), y_of(med)))
                    c.create_line(*med_coords, fill=ACCENT_BLUE, width=line_w, smooth=False)
                elif len(seg) == 1:
                    x = x_of(seg[0][0])
                    y = y_of(seg[0][2])
                    r = max(2, scale_px(2, s))
                    c.create_oval(x - r, y - r, x + r, y + r, fill=ACCENT_BLUE, outline="")

            # 3. Crisp thin vertical spike stems & peak caps whenever bucket peak >= 25ms or retried
            r_cap = max(2, scale_px(2, s))
            for t_plot, _, med, mx, had_ret in buckets:
                if mx >= 25.0 or (had_ret and (mx - med) >= 4.0):
                    x = x_of(t_plot)
                    y_med = y_of(med)
                    y_mx = y_of(mx)
                    col = ACCENT_RED if (mx >= 40.0 or had_ret) else ACCENT_AMBER
                    if abs(y_med - y_mx) >= 2.0:
                        c.create_line(x, y_med, x, y_mx, fill=col, width=stem_w)
                    c.create_oval(
                        x - r_cap, y_mx - r_cap, x + r_cap, y_mx + r_cap,
                        fill=col, outline="#ffffff", width=1,
                    )
        else:
            msg = (
                "Waiting for UDP packets..."
                if connected
                else "Bridge standby — start bridge to see live 60-second delivery latency"
            )
            c.create_text(
                pad_l + plot_w / 2.0,
                pad_t + plot_h / 2.0,
                text=msg,
                font=FONT_UI,
                fill=FG_SECONDARY,
            )

        # Plot deduplicated forensic event markers (at most 1 per 0.5s bucket per tag)
        r_ev = max(2, scale_px(2, s))
        seen_ev = set()
        for t_m, rtt_ms, tag in events:
            ev_key = (int(t_m / self.BUCKET_SECONDS), tag)
            if ev_key in seen_ev:
                continue
            seen_ev.add(ev_key)
            x = x_of(t_m)
            y = y_of(rtt_ms)
            if tag in ("WLAN", "DROP", "STALL", "SCAN", "RX_FRZ", "PM_SLP"):
                col = ACCENT_AMBER if tag in ("STALL", "PM_SLP") else ACCENT_RED
                lbl_txt = {
                    "STALL": "OS/DISK",
                    "RX_FRZ": "RX FRZ",
                    "PM_SLP": "PM SLP",
                }.get(tag, tag)
                c.create_line(
                    x, pad_t, x, pad_t + plot_h,
                    fill=col, width=1, dash=(3, 2),
                )
                c.create_text(
                    x + scale_px(3, s),
                    pad_t + scale_px(10, s),
                    text=lbl_txt,
                    anchor="w",
                    font=FONT_SMALL_BOLD,
                    fill=col,
                )
            elif tag == "PC_ARQ":
                c.create_oval(x - r_ev, y - r_ev, x + r_ev, y + r_ev, fill=ACCENT_RED, outline="")
            elif tag == "DUP":
                c.create_polygon(
                    x, y - r_ev - 1,
                    x - r_ev - 1, y + r_ev,
                    x + r_ev + 1, y + r_ev,
                    fill=ACCENT_AMBER, outline="",
                )
            elif tag == "ESP_ARQ":
                c.create_oval(x - r_ev, y - r_ev, x + r_ev, y + r_ev, fill=self.COLOR_ESP_ARQ, outline="")
            elif tag == "FEC":
                c.create_oval(x - r_ev, y - r_ev, x + r_ev, y + r_ev, fill=ACCENT_TEAL, outline="")

        self._last_draw_items = len(c.find_all())
