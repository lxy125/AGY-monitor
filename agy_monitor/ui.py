"""Frameless always-on-top floating HUD window for Antigravity telemetry."""

from __future__ import annotations

import ctypes
import json
import queue
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from typing import Any

from .telemetry import MonitorSnapshot, TelemetryCollector, format_tokens

CONFIG_DIR = Path.home() / ".agy-monitor"
CONFIG_FILE = CONFIG_DIR / "config.json"

BG_ROOT = "#0B1120"
BG_CARD = "#111B2E"
BG_CHIP = "#17233A"
BORDER = "#1E293B"
TEXT_PRIMARY = "#F8FAFC"
TEXT_SECONDARY = "#94A3B8"
TEXT_MUTED = "#64748B"
GREEN = "#22C55E"
SKY = "#38BDF8"
AMBER = "#F59E0B"
RED = "#EF4444"
PURPLE = "#A78BFA"


def _apply_windows_rounded_corners(hwnd: int) -> None:
    """Enable native Windows 11 rounded corners for frameless Tk windows when supported."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        DWMWA_WINDOW_CORNER_PREFERENCE = 33
        DWMWCP_ROUND = 2
        pref = ctypes.c_int(DWMWCP_ROUND)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd,
            DWMWA_WINDOW_CORNER_PREFERENCE,
            ctypes.byref(pref),
            ctypes.sizeof(pref),
        )
    except Exception:
        pass


def _tps_color(tps: float | None) -> str:
    if tps is None:
        return TEXT_SECONDARY
    if tps >= 120:
        return GREEN
    if tps >= 60:
        return SKY
    return AMBER


def _pct_color_usage(pct: float | None) -> str:
    if pct is None:
        return SKY
    if pct >= 90:
        return RED
    if pct >= 75:
        return AMBER
    return SKY


def _pct_color_quota(pct: float | None) -> str:
    if pct is None:
        return TEXT_SECONDARY
    if pct <= 15:
        return RED
    if pct <= 40:
        return AMBER
    return GREEN


class FloatingHudApp:
    """Floating Tkinter HUD displaying live TPS, context window, tokens, and model quotas."""

    OPACITIES = (0.96, 0.86, 0.74)

    def __init__(
        self,
        start_compact: bool = False,
        poll_interval_idle: float = 2.0,
        poll_interval_running: float = 0.85,
    ) -> None:
        self._poll_idle = max(0.5, poll_interval_idle)
        self._poll_running = max(0.35, poll_interval_running)
        self._collector = TelemetryCollector(quota_ttl_sec=12.0)
        self._queue: queue.Queue[MonitorSnapshot] = queue.Queue()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._force_quota_flag = False

        self._config = self._load_config()
        self._compact = bool(start_compact or self._config.get("compact", False))
        self._topmost = bool(self._config.get("topmost", True))
        self._opacity_idx = int(self._config.get("opacity_idx", 0)) % len(self.OPACITIES)
        self._pinned_session_id: str | None = self._config.get("pinned_session_id")
        self._last_snapshot: MonitorSnapshot | None = None
        self._drag_offset = (0, 0)

        self.root = tk.Tk()
        self.root.title("AGY Monitor")
        self.root.overrideredirect(True)
        self.root.configure(bg=BORDER)
        self.root.attributes("-topmost", self._topmost)
        self.root.attributes("-alpha", self.OPACITIES[self._opacity_idx])

        self._build_widgets()
        self._apply_geometry()
        self._apply_mode_visibility()
        self.root.update_idletasks()
        _apply_windows_rounded_corners(self.root.winfo_id())

        self._worker = threading.Thread(target=self._poll_loop, daemon=True)
        self._worker.start()
        self.root.after(80, self._drain_queue)

    def _load_config(self) -> dict[str, Any]:
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_config(self) -> None:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            payload = {
                "x": self.root.winfo_x(),
                "y": self.root.winfo_y(),
                "compact": self._compact,
                "topmost": self._topmost,
                "opacity_idx": self._opacity_idx,
                "pinned_session_id": self._pinned_session_id,
            }
            with open(CONFIG_FILE, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _apply_geometry(self) -> None:
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = self._config.get("x")
        y = self._config.get("y")
        if not isinstance(x, int) or not isinstance(y, int):
            x = max(20, sw - 420)
            y = 48
        else:
            x = max(0, min(x, sw - 260))
            y = max(0, min(y, sh - 60))
        self.root.geometry(f"+{x}+{y}")

    def _bind_drag(self, widget: tk.Widget) -> None:
        widget.bind("<ButtonPress-1>", self._on_drag_start)
        widget.bind("<B1-Motion>", self._on_drag_move)
        widget.bind("<ButtonRelease-1>", self._on_drag_end)
        widget.bind("<Button-3>", self._show_context_menu)

    def _on_drag_start(self, event: tk.Event) -> None:
        self._drag_offset = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _on_drag_move(self, event: tk.Event) -> None:
        nx = event.x_root - self._drag_offset[0]
        ny = event.y_root - self._drag_offset[1]
        self.root.geometry(f"+{nx}+{ny}")

    def _on_drag_end(self, _event: tk.Event) -> None:
        self._save_config()

    def _build_widgets(self) -> None:
        # Outer 1px border wrapper
        self.shell = tk.Frame(self.root, bg=BG_ROOT, bd=0, highlightthickness=1, highlightbackground=BORDER)
        self.shell.pack(fill="both", expand=True)

        # ---- COMPACT CAPSULE VIEW ----
        self.compact_frame = tk.Frame(self.shell, bg=BG_ROOT, padx=10, pady=7)
        self._bind_drag(self.compact_frame)
        self.compact_frame.bind("<Double-Button-1>", lambda _e: self.toggle_compact())

        self.c_dot = tk.Label(self.compact_frame, text="●", fg=TEXT_MUTED, bg=BG_ROOT, font=("Segoe UI", 10))
        self.c_dot.pack(side="left", padx=(0, 6))
        self._bind_drag(self.c_dot)

        self.c_tps = tk.Label(
            self.compact_frame,
            text="-- t/s",
            fg=SKY,
            bg=BG_ROOT,
            font=("Consolas", 11, "bold"),
        )
        self.c_tps.pack(side="left")
        self._bind_drag(self.c_tps)
        self.c_tps.bind("<Double-Button-1>", lambda _e: self.toggle_compact())

        self.c_sep1 = tk.Label(self.compact_frame, text="|", fg=BORDER, bg=BG_ROOT, font=("Segoe UI", 9))
        self.c_sep1.pack(side="left", padx=6)

        self.c_ttft = tk.Label(self.compact_frame, text="TTFT --", fg=TEXT_SECONDARY, bg=BG_ROOT, font=("Consolas", 9))
        self.c_ttft.pack(side="left")
        self._bind_drag(self.c_ttft)

        self.c_sep2 = tk.Label(self.compact_frame, text="|", fg=BORDER, bg=BG_ROOT, font=("Segoe UI", 9))
        self.c_sep2.pack(side="left", padx=6)

        self.c_ctx = tk.Label(self.compact_frame, text="CTX --", fg=SKY, bg=BG_ROOT, font=("Consolas", 9))
        self.c_ctx.pack(side="left")
        self._bind_drag(self.c_ctx)

        self.c_sep3 = tk.Label(self.compact_frame, text="|", fg=BORDER, bg=BG_ROOT, font=("Segoe UI", 9))
        self.c_sep3.pack(side="left", padx=6)

        self.c_quota = tk.Label(self.compact_frame, text="Q --", fg=GREEN, bg=BG_ROOT, font=("Consolas", 9, "bold"))
        self.c_quota.pack(side="left", padx=(0, 8))
        self._bind_drag(self.c_quota)

        self.c_close_btn = tk.Label(
            self.compact_frame,
            text="✕",
            fg=TEXT_MUTED,
            bg=BG_ROOT,
            font=("Segoe UI", 9),
            cursor="hand2",
            padx=3,
        )
        self.c_close_btn.pack(side="right")
        self.c_close_btn.bind("<Button-1>", lambda _e: self.close())

        self.c_expand_btn = tk.Label(
            self.compact_frame,
            text="▾",
            fg=TEXT_SECONDARY,
            bg=BG_ROOT,
            font=("Segoe UI", 10),
            cursor="hand2",
            padx=4,
        )
        self.c_expand_btn.pack(side="right")
        self.c_expand_btn.bind("<Button-1>", lambda _e: self.toggle_compact())

        # ---- EXPANDED HUD VIEW ----
        self.expanded_frame = tk.Frame(self.shell, bg=BG_ROOT, padx=12, pady=10, width=386)

        # Header
        self.header = tk.Frame(self.expanded_frame, bg=BG_ROOT)
        self.header.pack(fill="x", pady=(0, 6))
        self._bind_drag(self.header)
        self.header.bind("<Double-Button-1>", lambda _e: self.toggle_compact())

        self.h_dot = tk.Label(self.header, text="●", fg=TEXT_MUTED, bg=BG_ROOT, font=("Segoe UI", 10))
        self.h_dot.pack(side="left", padx=(0, 5))
        self._bind_drag(self.h_dot)

        self.h_title = tk.Label(
            self.header,
            text="AGY Monitor",
            fg=TEXT_PRIMARY,
            bg=BG_ROOT,
            font=("Segoe UI", 10, "bold"),
        )
        self.h_title.pack(side="left")
        self._bind_drag(self.h_title)

        self.h_status_pill = tk.Label(
            self.header,
            text="CONNECTING",
            fg=TEXT_SECONDARY,
            bg=BG_CHIP,
            font=("Consolas", 8, "bold"),
            padx=6,
            pady=1,
        )
        self.h_status_pill.pack(side="left", padx=(8, 0))
        self._bind_drag(self.h_status_pill)

        # Control buttons on header right
        self.h_close = tk.Label(self.header, text="✕", fg=TEXT_MUTED, bg=BG_ROOT, font=("Segoe UI", 9), cursor="hand2", padx=4)
        self.h_close.pack(side="right")
        self.h_close.bind("<Button-1>", lambda _e: self.close())

        self.h_collapse = tk.Label(self.header, text="▴", fg=TEXT_SECONDARY, bg=BG_ROOT, font=("Segoe UI", 10), cursor="hand2", padx=4)
        self.h_collapse.pack(side="right")
        self.h_collapse.bind("<Button-1>", lambda _e: self.toggle_compact())

        self.h_alpha = tk.Label(self.header, text="◐", fg=TEXT_SECONDARY, bg=BG_ROOT, font=("Segoe UI", 9), cursor="hand2", padx=4)
        self.h_alpha.pack(side="right")
        self.h_alpha.bind("<Button-1>", lambda _e: self.cycle_opacity())

        self.h_topmost = tk.Label(self.header, text="⌃", fg=SKY if self._topmost else TEXT_MUTED, bg=BG_ROOT, font=("Segoe UI", 10, "bold"), cursor="hand2", padx=4)
        self.h_topmost.pack(side="right")
        self.h_topmost.bind("<Button-1>", lambda _e: self.toggle_topmost())

        # Session bar
        self.session_bar = tk.Frame(self.expanded_frame, bg=BG_CARD, padx=8, pady=5)
        self.session_bar.pack(fill="x", pady=(0, 8))

        self.s_title = tk.Label(
            self.session_bar,
            text="等待 Antigravity 会话...",
            fg=TEXT_PRIMARY,
            bg=BG_CARD,
            font=("Segoe UI", 9),
            anchor="w",
        )
        self.s_title.pack(side="left", fill="x", expand=True)

        self.s_next = tk.Label(self.session_bar, text="⇄", fg=TEXT_SECONDARY, bg=BG_CARD, font=("Segoe UI", 9), cursor="hand2", padx=4)
        self.s_next.pack(side="right")
        self.s_next.bind("<Button-1>", lambda _e: self.cycle_session())

        self.s_pin = tk.Label(self.session_bar, text="📌", fg=TEXT_MUTED, bg=BG_CARD, font=("Segoe UI", 8), cursor="hand2", padx=3)
        self.s_pin.pack(side="right")
        self.s_pin.bind("<Button-1>", lambda _e: self.toggle_pin_session())

        self.s_model = tk.Label(
            self.expanded_frame,
            text="Model: --",
            fg=PURPLE,
            bg=BG_ROOT,
            font=("Segoe UI", 8, "bold"),
            anchor="w",
        )
        self.s_model.pack(fill="x", pady=(0, 6))

        # Hero TPS Card
        self.tps_card = tk.Frame(self.expanded_frame, bg=BG_CARD, padx=10, pady=8)
        self.tps_card.pack(fill="x", pady=(0, 8))

        tps_top = tk.Frame(self.tps_card, bg=BG_CARD)
        tps_top.pack(fill="x")

        tps_left = tk.Frame(tps_top, bg=BG_CARD)
        tps_left.pack(side="left", fill="y")

        self.v_stream_tps = tk.Label(
            tps_left,
            text="--",
            fg=SKY,
            bg=BG_CARD,
            font=("Consolas", 22, "bold"),
            anchor="w",
        )
        self.v_stream_tps.pack(anchor="w")
        tk.Label(
            tps_left,
            text="STREAM TPS (tok/s)",
            fg=TEXT_MUTED,
            bg=BG_CARD,
            font=("Segoe UI", 7, "bold"),
        ).pack(anchor="w")

        tps_right = tk.Frame(tps_top, bg=BG_CARD)
        tps_right.pack(side="right", fill="y")

        self.v_overall_tps = tk.Label(tps_right, text="总速度: --", fg=TEXT_SECONDARY, bg=BG_CARD, font=("Consolas", 8), anchor="e")
        self.v_overall_tps.pack(anchor="e")
        self.v_ttft = tk.Label(tps_right, text="首字 TTFT: --", fg=TEXT_SECONDARY, bg=BG_CARD, font=("Consolas", 8), anchor="e")
        self.v_ttft.pack(anchor="e")
        self.v_dur = tk.Label(tps_right, text="流式耗时: --", fg=TEXT_SECONDARY, bg=BG_CARD, font=("Consolas", 8), anchor="e")
        self.v_dur.pack(anchor="e")

        self.spark_canvas = tk.Canvas(
            self.tps_card,
            height=34,
            bg=BG_ROOT,
            highlightthickness=0,
            bd=0,
        )
        self.spark_canvas.pack(fill="x", pady=(8, 4))

        self.v_tps_stats = tk.Label(
            self.tps_card,
            text="均值 --  ·  峰值 --  ·  轮次 0",
            fg=TEXT_MUTED,
            bg=BG_CARD,
            font=("Consolas", 8),
            anchor="w",
        )
        self.v_tps_stats.pack(fill="x")

        # Tokens & Cache Card
        self.tok_card = tk.Frame(self.expanded_frame, bg=BG_CARD, padx=10, pady=8)
        self.tok_card.pack(fill="x", pady=(0, 8))

        self.v_out_tokens = tk.Label(
            self.tok_card,
            text="本轮输出: --",
            fg=TEXT_PRIMARY,
            bg=BG_CARD,
            font=("Consolas", 8),
            anchor="w",
        )
        self.v_out_tokens.pack(fill="x")

        self.v_in_tokens = tk.Label(
            self.tok_card,
            text="本轮输入/缓存: --",
            fg=TEXT_SECONDARY,
            bg=BG_CARD,
            font=("Consolas", 8),
            anchor="w",
        )
        self.v_in_tokens.pack(fill="x", pady=(2, 0))

        self.v_sess_tokens = tk.Label(
            self.tok_card,
            text="会话累计: --",
            fg=TEXT_MUTED,
            bg=BG_CARD,
            font=("Consolas", 8),
            anchor="w",
        )
        self.v_sess_tokens.pack(fill="x", pady=(2, 0))

        # Context Window Card
        self.ctx_card = tk.Frame(self.expanded_frame, bg=BG_CARD, padx=10, pady=8)
        self.ctx_card.pack(fill="x", pady=(0, 8))

        ctx_hdr = tk.Frame(self.ctx_card, bg=BG_CARD)
        ctx_hdr.pack(fill="x")
        tk.Label(ctx_hdr, text="上下文窗口", fg=TEXT_SECONDARY, bg=BG_CARD, font=("Segoe UI", 8, "bold")).pack(side="left")
        self.v_ctx_text = tk.Label(ctx_hdr, text="-- / --", fg=SKY, bg=BG_CARD, font=("Consolas", 8, "bold"))
        self.v_ctx_text.pack(side="right")

        self.ctx_bar = tk.Canvas(self.ctx_card, height=7, bg=BG_ROOT, highlightthickness=0, bd=0)
        self.ctx_bar.pack(fill="x", pady=(5, 4))

        self.v_ctx_groups = tk.Label(
            self.ctx_card,
            text="构成: --",
            fg=TEXT_MUTED,
            bg=BG_CARD,
            font=("Consolas", 8),
            anchor="w",
        )
        self.v_ctx_groups.pack(fill="x")

        # Quota Pools Card
        self.quota_card = tk.Frame(self.expanded_frame, bg=BG_CARD, padx=10, pady=8)
        self.quota_card.pack(fill="x")

        q_hdr = tk.Frame(self.quota_card, bg=BG_CARD)
        q_hdr.pack(fill="x", pady=(0, 4))
        tk.Label(q_hdr, text="模型配额池", fg=TEXT_SECONDARY, bg=BG_CARD, font=("Segoe UI", 8, "bold")).pack(side="left")
        self.q_refresh = tk.Label(q_hdr, text="↻ 刷新", fg=SKY, bg=BG_CARD, font=("Segoe UI", 8), cursor="hand2")
        self.q_refresh.pack(side="right")
        self.q_refresh.bind("<Button-1>", lambda _e: self.force_refresh_quota())

        self.quota_rows_frame = tk.Frame(self.quota_card, bg=BG_CARD)
        self.quota_rows_frame.pack(fill="x")
        self._quota_row_labels: list[tuple[tk.Label, tk.Canvas, tk.Label]] = []

        # Context menu
        self.menu = tk.Menu(self.root, tearoff=0, bg=BG_CARD, fg=TEXT_PRIMARY, activebackground=BG_CHIP, activeforeground=TEXT_PRIMARY)
        self.menu.add_command(label="切换迷你悬浮胶囊 / 展开面板", command=self.toggle_compact)
        self.menu.add_command(label="置顶开关", command=self.toggle_topmost)
        self.menu.add_command(label="切换透明度", command=self.cycle_opacity)
        self.menu.add_command(label="立即刷新配额", command=self.force_refresh_quota)
        self.menu.add_command(label="取消锁定会话 (自动跟随)", command=self.unpin_session)
        self.menu.add_separator()
        self.menu.add_command(label="退出 AGY Monitor", command=self.close)

    def _show_context_menu(self, event: tk.Event) -> None:
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def _apply_mode_visibility(self) -> None:
        if self._compact:
            self.expanded_frame.pack_forget()
            self.compact_frame.pack(fill="both", expand=True)
        else:
            self.compact_frame.pack_forget()
            self.expanded_frame.pack(fill="both", expand=True)

    def toggle_compact(self) -> None:
        self._compact = not self._compact
        self._apply_mode_visibility()
        self._save_config()

    def toggle_topmost(self) -> None:
        self._topmost = not self._topmost
        self.root.attributes("-topmost", self._topmost)
        self.h_topmost.configure(fg=SKY if self._topmost else TEXT_MUTED)
        self._save_config()

    def cycle_opacity(self) -> None:
        self._opacity_idx = (self._opacity_idx + 1) % len(self.OPACITIES)
        self.root.attributes("-alpha", self.OPACITIES[self._opacity_idx])
        self._save_config()

    def force_refresh_quota(self) -> None:
        self._force_quota_flag = True
        self._wake_event.set()

    def toggle_pin_session(self) -> None:
        if self._pinned_session_id:
            self._pinned_session_id = None
        elif self._last_snapshot and self._last_snapshot.active_session:
            self._pinned_session_id = self._last_snapshot.active_session.cascade_id
        self._save_config()
        self._wake_event.set()

    def unpin_session(self) -> None:
        self._pinned_session_id = None
        self._save_config()
        self._wake_event.set()

    def cycle_session(self) -> None:
        snap = self._last_snapshot
        if not snap or not snap.sessions:
            return
        ids = [s.cascade_id for s in snap.sessions]
        cur = self._pinned_session_id or (snap.active_session.cascade_id if snap.active_session else None)
        if cur in ids:
            nxt = ids[(ids.index(cur) + 1) % len(ids)]
        else:
            nxt = ids[0]
        self._pinned_session_id = nxt
        self._save_config()
        self._wake_event.set()

    def close(self) -> None:
        self._save_config()
        self._stop_event.set()
        self._wake_event.set()
        self.root.destroy()

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            force_q = self._force_quota_flag
            self._force_quota_flag = False
            try:
                snap = self._collector.poll(
                    pinned_session_id=self._pinned_session_id,
                    force_quota=force_q,
                )
            except Exception as err:
                snap = MonitorSnapshot(
                    connected=False,
                    hub_pid=None,
                    hub_origin=None,
                    error=str(err),
                    fetched_at=time.time(),
                    sessions=[],
                    active_session=None,
                    latest_call=None,
                    tps_history=[],
                    avg_tps=None,
                    peak_tps=None,
                    session_call_count=0,
                    session_total_output=0,
                    session_total_input=0,
                    active_quota_pct=None,
                    quota_pools=[],
                )
            self._queue.put(snap)
            is_running = bool(
                snap.active_session and snap.active_session.status == "CASCADE_RUN_STATUS_RUNNING"
            )
            wait_sec = self._poll_running if is_running else self._poll_idle
            self._wake_event.wait(timeout=wait_sec)
            self._wake_event.clear()

    def _drain_queue(self) -> None:
        latest: MonitorSnapshot | None = None
        while True:
            try:
                latest = self._queue.get_nowait()
            except queue.Empty:
                break
        if latest is not None:
            self._last_snapshot = latest
            self._render_snapshot(latest)
        if not self._stop_event.is_set():
            self.root.after(120, self._drain_queue)

    def _draw_sparkline(self, values: list[float]) -> None:
        c = self.spark_canvas
        c.delete("all")
        w = max(200, c.winfo_width() or 340)
        h = max(24, c.winfo_height() or 34)
        if not values:
            c.create_text(w / 2, h / 2, text="暂无 TPS 曲线数据", fill=TEXT_MUTED, font=("Segoe UI", 8))
            return
        max_v = max(values)
        min_v = min(values)
        span = max(1.0, max_v - min_v)
        n = len(values)
        pad_x = 6
        pad_y = 5
        usable_w = max(10, w - pad_x * 2)
        usable_h = max(8, h - pad_y * 2)

        if n == 1:
            y = pad_y + usable_h / 2
            c.create_line(pad_x, y, w - pad_x, y, fill=SKY, width=2)
            return

        pts: list[float] = []
        for idx, val in enumerate(values):
            x = pad_x + (idx / (n - 1)) * usable_w
            y = pad_y + (1.0 - (val - min_v) / span) * usable_h
            pts.extend([x, y])

        c.create_line(*pts, fill=SKY, width=2, smooth=False)
        lx, ly = pts[-2], pts[-1]
        c.create_oval(lx - 3, ly - 3, lx + 3, ly + 3, fill=_tps_color(values[-1]), outline="")

    def _draw_progress_bar(self, canvas: tk.Canvas, pct: float | None, color: str) -> None:
        canvas.delete("all")
        w = max(80, canvas.winfo_width() or 340)
        h = max(4, canvas.winfo_height() or 7)
        if pct is None:
            return
        fill_w = max(2, int((max(0.0, min(100.0, pct)) / 100.0) * w))
        canvas.create_rectangle(0, 0, fill_w, h, fill=color, outline="")

    def _render_snapshot(self, snap: MonitorSnapshot) -> None:
        if not snap.connected:
            self.c_dot.configure(fg=RED)
            self.h_dot.configure(fg=RED)
            self.h_status_pill.configure(text="OFFLINE", fg=RED)
            self.c_tps.configure(text="离线", fg=RED)
            self.s_title.configure(text=snap.error or "等待 Antigravity 启动...")
            return

        is_running = bool(snap.active_session and snap.active_session.status == "CASCADE_RUN_STATUS_RUNNING")
        dot_color = GREEN if is_running else SKY
        self.c_dot.configure(fg=dot_color)
        self.h_dot.configure(fg=dot_color)
        self.h_status_pill.configure(
            text="RUNNING" if is_running else "IDLE",
            fg=GREEN if is_running else SKY,
        )

        call = snap.latest_call
        tps_val = call.display_tps if call else None
        tps_col = _tps_color(tps_val)

        # Compact capsule labels
        if call and call.phase == "warming":
            self.c_tps.configure(text="预热中", fg=AMBER)
        elif tps_val is not None:
            self.c_tps.configure(text=f"{tps_val:.1f} t/s", fg=tps_col)
        else:
            self.c_tps.configure(text="-- t/s", fg=TEXT_SECONDARY)

        self.c_ttft.configure(text=f"TTFT {call.ttft_sec:.1f}s" if (call and call.ttft_sec is not None) else "TTFT --")
        if call and call.context_pct is not None:
            self.c_ctx.configure(text=f"CTX {call.context_pct:.0f}%", fg=_pct_color_usage(call.context_pct))
        else:
            self.c_ctx.configure(text="CTX --", fg=TEXT_SECONDARY)

        if snap.active_quota_pct is not None:
            self.c_quota.configure(text=f"Q {snap.active_quota_pct:.0f}%", fg=_pct_color_quota(snap.active_quota_pct))
        else:
            self.c_quota.configure(text="Q --", fg=TEXT_SECONDARY)

        # Expanded panel labels
        if snap.active_session:
            ws = f"[{snap.active_session.workspace}] " if snap.active_session.workspace else ""
            self.s_title.configure(text=f"{ws}{snap.active_session.title}")
        else:
            self.s_title.configure(text="暂无活动会话")

        self.s_pin.configure(fg=AMBER if self._pinned_session_id else TEXT_MUTED)

        if call:
            self.s_model.configure(text=f"模型: {call.model_name}")
            if call.phase == "warming":
                self.v_stream_tps.configure(text="Warming", fg=AMBER)
            elif tps_val is not None:
                self.v_stream_tps.configure(text=f"{tps_val:.1f}", fg=tps_col)
            else:
                self.v_stream_tps.configure(text="--", fg=TEXT_SECONDARY)

            self.v_overall_tps.configure(text=f"端到端: {call.tps:.1f} t/s" if call.tps is not None else "端到端: --")
            self.v_ttft.configure(text=f"首字 TTFT: {call.ttft_sec:.2f}s" if call.ttft_sec is not None else "首字 TTFT: --")
            self.v_dur.configure(
                text=f"流式: {call.streaming_sec:.2f}s" if call.streaming_sec is not None else "流式: --"
            )

            self.v_out_tokens.configure(
                text=f"本轮输出: {format_tokens(call.output_tokens)} (正文 {format_tokens(call.response_tokens)} + 思考 {format_tokens(call.thinking_tokens)})"
            )
            hit_str = f"{call.cache_hit_pct:.1f}%" if call.cache_hit_pct is not None else "--"
            new_in = call.input_tokens + call.cache_write_tokens
            self.v_in_tokens.configure(
                text=f"输入/缓存: 新 {format_tokens(new_in)} + 命中 {format_tokens(call.cache_read_tokens)} ({hit_str})"
            )

            ctx_col = _pct_color_usage(call.context_pct)
            if call.context_used is not None and call.context_max:
                self.v_ctx_text.configure(
                    text=f"{format_tokens(call.context_used)} / {format_tokens(call.context_max)} ({call.context_pct:.1f}%)",
                    fg=ctx_col,
                )
            elif call.context_used is not None:
                self.v_ctx_text.configure(text=f"{format_tokens(call.context_used)} tokens", fg=SKY)
            else:
                self.v_ctx_text.configure(text="-- / --", fg=TEXT_SECONDARY)

            self._draw_progress_bar(self.ctx_bar, call.context_pct, ctx_col)

            if call.breakdown_groups:
                top_groups = sorted(call.breakdown_groups, key=lambda g: g["tokens"], reverse=True)[:4]
                parts = [f"{g['name'][:8]} {format_tokens(g['tokens'])}" for g in top_groups]
                self.v_ctx_groups.configure(text=" · ".join(parts))
            else:
                self.v_ctx_groups.configure(text="构成: --")
        else:
            self.s_model.configure(text="模型: --")
            self.v_stream_tps.configure(text="--", fg=TEXT_SECONDARY)
            self.v_overall_tps.configure(text="端到端: --")
            self.v_ttft.configure(text="首字 TTFT: --")
            self.v_dur.configure(text="流式: --")
            self.v_out_tokens.configure(text="本轮输出: --")
            self.v_in_tokens.configure(text="输入/缓存: --")
            self.v_ctx_text.configure(text="-- / --", fg=TEXT_SECONDARY)
            self._draw_progress_bar(self.ctx_bar, 0, SKY)
            self.v_ctx_groups.configure(text="构成: --")

        avg_str = f"{snap.avg_tps:.1f}" if snap.avg_tps is not None else "--"
        peak_str = f"{snap.peak_tps:.1f}" if snap.peak_tps is not None else "--"
        self.v_tps_stats.configure(text=f"均值 {avg_str}  ·  峰值 {peak_str}  ·  调用 {snap.session_call_count} 次")
        self.v_sess_tokens.configure(
            text=f"会话累计: 输出 {format_tokens(snap.session_total_output)} · 新增输入 {format_tokens(snap.session_total_input)}"
        )

        self._draw_sparkline(snap.tps_history)
        self._render_quota_rows(snap.quota_pools[:4])

    def _render_quota_rows(self, pools: list[dict[str, Any]]) -> None:
        for child in self.quota_rows_frame.winfo_children():
            child.destroy()

        if not pools:
            tk.Label(self.quota_rows_frame, text="暂无配额信息", fg=TEXT_MUTED, bg=BG_CARD, font=("Segoe UI", 8)).pack(
                anchor="w"
            )
            return

        for pool in pools:
            row = tk.Frame(self.quota_rows_frame, bg=BG_CARD)
            row.pack(fill="x", pady=2)

            pct = pool.get("remaining_pct")
            col = _pct_color_quota(pct)
            prefix = "★ " if pool.get("is_active") else ""
            title = f"{prefix}{pool.get('label', 'Model')}"
            if len(title) > 22:
                title = title[:21] + "…"

            top = tk.Frame(row, bg=BG_CARD)
            top.pack(fill="x")
            tk.Label(
                top,
                text=title,
                fg=TEXT_PRIMARY if pool.get("is_active") else TEXT_SECONDARY,
                bg=BG_CARD,
                font=("Segoe UI", 8, "bold" if pool.get("is_active") else "normal"),
            ).pack(side="left")

            pct_txt = f"{pct:.0f}% · {pool.get('reset_countdown', '--')}" if pct is not None else "--"
            tk.Label(top, text=pct_txt, fg=col, bg=BG_CARD, font=("Consolas", 8)).pack(side="right")

            bar = tk.Canvas(row, height=4, bg=BG_ROOT, highlightthickness=0, bd=0)
            bar.pack(fill="x", pady=(2, 1))
            if pct is not None:
                fill_w = max(2, int((max(0.0, min(100.0, pct)) / 100.0) * 340))
                bar.create_rectangle(0, 0, fill_w, 4, fill=col, outline="")

    def run(self) -> None:
        self.root.mainloop()
