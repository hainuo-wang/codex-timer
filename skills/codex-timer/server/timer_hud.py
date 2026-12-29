"""Lightweight corner floating HUD for codex-timer (Python stdlib tkinter only).

- Default expanded card in screen bottom-right above taskbar (auto-hides when 0 active/alert jobs).
- Shows live countdowns, progress bars, click-to-expand full prompt, +5m/+15m snooze,
  Pause/Resume for crons, Fire Now, Cancel, and persistent amber/red alert cards for
  unconfirmed or failed wakeups (with Retry / Dismiss).
- Automatically appends short thread IDs when multiple threads share the same project name.
- Never steals keyboard/mouse focus on Windows (WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE).
- Completely decoupled from timer_daemon.py: HUD failures never affect scheduled wakeups.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import timer_core as core  # noqa: E402

if os.name == "nt":
    import ctypes
    import msvcrt
else:
    import fcntl

try:
    import tkinter as tk
except Exception:
    raise SystemExit(0)


# Modern zinc dark palette
BG_OUTER = "#18181b"
BG_CARD = "#202025"
BG_ALERT = "#292018"
BG_ALERT_ERR = "#2b1a1c"
BG_PROMPT = "#16161a"
BG_BTN = "#27272a"
BG_BTN_HOVER = "#3f3f46"
BORDER = "#32323a"
FG_PRIMARY = "#f4f4f5"
FG_MUTED = "#a1a1aa"
ACCENT = "#3b82f6"
GREEN = "#22c55e"
AMBER = "#f59e0b"
RED = "#f87171"
BAR_BG = "#2c2c34"

MAX_VISIBLE_JOBS = 4
MAX_VISIBLE_ALERTS = 2
MAX_EXPANDED_PROMPT_CHARS = 600
IDLE_EXIT_S = float(os.environ.get("CODEX_TIMER_HUD_IDLE_EXIT_S", "600"))


def format_expanded_prompt(prompt: str, max_chars: int = MAX_EXPANDED_PROMPT_CHARS) -> str:
    txt = str(prompt or "").strip()
    if len(txt) <= max_chars:
        return txt
    return txt[:max_chars].rstrip() + f"...\n(共 {len(txt)} 字，完整内容见任务记录)"


def enable_windows_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def get_work_area() -> tuple[int, int, int, int]:
    """Return usable primary screen work area (left, top, right, bottom) excluding taskbar."""
    if os.name == "nt":
        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
        rc = RECT()
        SPI_GETWORKAREA = 0x0030
        if ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rc), 0):
            return rc.left, rc.top, rc.right, rc.bottom
    return 0, 0, 0, 0


def get_virtual_bounds() -> tuple[int, int, int, int]:
    """Return full multi-monitor virtual desktop bounding box (left, top, right, bottom)."""
    if os.name == "nt":
        u32 = ctypes.windll.user32
        vx = u32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
        vy = u32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
        vw = u32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
        vh = u32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
        if vw > 0 and vh > 0:
            return vx, vy, vx + vw, vy + vh
    return get_work_area()


def apply_windows_window_styles(root: tk.Tk) -> None:
    """Make window non-focus-stealing, hidden from taskbar, and Win11 rounded."""
    if os.name != "nt":
        return
    try:
        root.update_idletasks()
        u32 = ctypes.windll.user32
        u32.GetParent.argtypes = [ctypes.c_void_p]
        u32.GetParent.restype = ctypes.c_void_p
        u32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u32.GetWindowLongW.restype = ctypes.c_long
        u32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
        u32.SetWindowLongW.restype = ctypes.c_long

        hwnd = u32.GetParent(root.winfo_id()) or root.winfo_id()
        GWL_EXSTYLE = -20
        WS_EX_TOOLWINDOW = 0x00000080
        WS_EX_NOACTIVATE = 0x08000000
        WS_EX_APPWINDOW = 0x00040000
        style = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        style = (style | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE) & ~WS_EX_APPWINDOW
        u32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)

        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32]
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        DWMWA_WINDOW_CORNER_PREFERENCE = 33
        DWMWCP_ROUND = ctypes.c_int(2)
        dwm.DwmSetWindowAttribute(
            hwnd,
            DWMWA_WINDOW_CORNER_PREFERENCE,
            ctypes.byref(DWMWCP_ROUND),
            ctypes.sizeof(DWMWCP_ROUND),
        )
    except Exception:
        pass


def focus_codex_window() -> bool:
    """Best-effort bring Codex Desktop window to foreground when user explicitly clicks '切到 Codex'."""
    try:
        if os.name == "nt":
            u32 = ctypes.windll.user32
            WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            u32.IsWindowVisible.argtypes = [ctypes.c_void_p]
            u32.IsWindowVisible.restype = ctypes.c_bool
            u32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
            u32.GetWindowTextLengthW.restype = ctypes.c_int
            u32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
            u32.GetWindowTextW.restype = ctypes.c_int
            u32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            u32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            target_hwnd = []

            def _cb(hwnd, _lparam):
                if not u32.IsWindowVisible(hwnd):
                    return True
                ln = u32.GetWindowTextLengthW(hwnd)
                if ln <= 0 or ln > 256:
                    return True
                buf = ctypes.create_unicode_buffer(ln + 1)
                u32.GetWindowTextW(hwnd, buf, ln + 1)
                title = buf.value.strip()
                if title == "Codex" or title.startswith("Codex ") or title.endswith(" - Codex") or title.endswith(" — Codex"):
                    target_hwnd.append(hwnd)
                    return False
                return True

            u32.EnumWindows(WNDENUMPROC(_cb), 0)
            if target_hwnd:
                SW_RESTORE = 9
                u32.ShowWindow(target_hwnd[0], SW_RESTORE)
                u32.SetForegroundWindow(target_hwnd[0])
                return True
            return False
        if sys.platform == "darwin":
            import shutil
            import subprocess
            osa = shutil.which("osascript")
            if osa:
                subprocess.Popen(
                    [osa, "-e", 'tell application "Codex" to activate'],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
    except Exception:
        pass
    return False


def acquire_hud_singleton(timer_dir: Path):
    timer_dir.mkdir(parents=True, exist_ok=True)
    lock_path = timer_dir / "hud.lock"
    f = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                f.write(b"0")
                f.flush()
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    core.write_atomic_bytes(
        timer_dir / "hud.pid",
        json.dumps({"pid": os.getpid(), "started_at": core.now_iso()}, ensure_ascii=True).encode("utf-8"),
    )
    return f


def fmt_remaining(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec >= 3600:
        h = sec // 3600
        m = (sec % 3600) // 60
        s = sec % 60
        return f"{h}:{m:02d}:{s:02d}"
    m = sec // 60
    s = sec % 60
    return f"{m:02d}:{s:02d}"


def load_ui_prefs(timer_dir: Path) -> dict:
    path = timer_dir / "ui.json"
    if path.is_file():
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def save_ui_prefs(timer_dir: Path, prefs: dict) -> None:
    try:
        core.write_atomic_bytes(
            timer_dir / "ui.json",
            json.dumps(prefs, ensure_ascii=True, indent=2).encode("utf-8"),
        )
    except OSError:
        pass


def compute_project_labels(jobs: list[dict]) -> dict[str, str]:
    """Return display label per job_id; appends #short_tid when multiple threads share a project name."""
    by_proj: dict[str, set[str]] = {}
    for j in jobs:
        proj = j.get("project_name") or ""
        tid = str(j.get("thread_id") or "")
        if proj:
            by_proj.setdefault(proj, set()).add(tid)
    labels: dict[str, str] = {}
    for j in jobs:
        proj = j.get("project_name") or ""
        tid = str(j.get("thread_id") or "")
        if not proj:
            labels[j["id"]] = tid[:8] or "codex"
        elif len(by_proj.get(proj, set())) > 1 and tid:
            labels[j["id"]] = f"{proj}#{tid[:4]}"
        else:
            labels[j["id"]] = proj
    return labels


class CodexTimerHUD:
    def __init__(self, timer_dir: Path):
        self.timer_dir = timer_dir
        self.prefs = load_ui_prefs(timer_dir)
        self.collapsed = bool(self.prefs.get("collapsed", False))  # Default expanded
        self.custom_pos: tuple[int, int] | None = None
        if isinstance(self.prefs.get("x"), int) and isinstance(self.prefs.get("y"), int):
            self.custom_pos = (self.prefs["x"], self.prefs["y"])
        self.visible = False
        self.idle_since: float | None = None
        self.last_structure_sig: tuple | None = None
        self.expanded_prompts: set[str] = set()
        self.job_widgets: dict[str, dict] = {}
        self._last_jobs_stat: tuple[int, int] | None = None
        self._cached_active: list[dict] = []
        self._cached_alerts: list[dict] = []
        self._drag_dx = 0
        self._drag_dy = 0
        self._drag_start_x = 0
        self._drag_start_y = 0
        self._dragged = False

        self.root = tk.Tk()
        self.root.title("codex-timer")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.95)
        except tk.TclError:
            pass
        self.root.configure(bg=BORDER)

        self.font_ui = ("Segoe UI" if os.name == "nt" else "Helvetica", 9)
        self.font_ui_bold = ("Segoe UI" if os.name == "nt" else "Helvetica", 9, "bold")
        self.font_small = ("Segoe UI" if os.name == "nt" else "Helvetica", 8)
        self.font_mono = ("Consolas" if os.name == "nt" else "Menlo", 10, "bold")
        self.font_mono_sm = ("Consolas" if os.name == "nt" else "Menlo", 8, "bold")

        self.outer = tk.Frame(self.root, bg=BG_OUTER, padx=10, pady=8)
        self.outer.pack(fill="both", expand=True, padx=1, pady=1)

        self.root.withdraw()
        apply_windows_window_styles(self.root)

    def _bind_drag(self, widget: tk.Widget) -> None:
        widget.bind("<ButtonPress-1>", self._on_drag_start, add="+")
        widget.bind("<B1-Motion>", self._on_drag_move, add="+")
        widget.bind("<ButtonRelease-1>", self._on_drag_end, add="+")
        widget.bind("<Double-Button-1>", self._on_reset_pos, add="+")

    def _on_reset_pos(self, _event=None) -> None:
        self.custom_pos = None
        self.prefs.pop("x", None)
        self.prefs.pop("y", None)
        save_ui_prefs(self.timer_dir, self.prefs)
        self._place_window()

    def _on_drag_start(self, event) -> None:
        self._drag_dx = event.x_root - self.root.winfo_x()
        self._drag_dy = event.y_root - self.root.winfo_y()
        self._drag_start_x = event.x_root
        self._drag_start_y = event.y_root
        self._dragged = False

    def _on_drag_move(self, event) -> None:
        if not self._dragged and (abs(event.x_root - self._drag_start_x) >= 3 or abs(event.y_root - self._drag_start_y) >= 3):
            self._dragged = True
        if self._dragged:
            nx = event.x_root - self._drag_dx
            ny = event.y_root - self._drag_dy
            self.root.geometry(f"+{nx}+{ny}")

    def _on_drag_end(self, _event) -> None:
        if not self._dragged:
            return
        self._dragged = False
        x, y = self.root.winfo_x(), self.root.winfo_y()
        self.custom_pos = (x, y)
        self.prefs["x"] = x
        self.prefs["y"] = y
        save_ui_prefs(self.timer_dir, self.prefs)

    def _place_window(self) -> None:
        self.root.update_idletasks()
        w = self.root.winfo_reqwidth()
        h = self.root.winfo_reqheight()
        left, top, right, bottom = get_work_area()
        if right <= left or bottom <= top:
            left, top = 0, 0
            right = self.root.winfo_screenwidth()
            bottom = self.root.winfo_screenheight() - 48

        if self.custom_pos is not None:
            vleft, vtop, vright, vbottom = get_virtual_bounds()
            if vright <= vleft or vbottom <= vtop:
                vleft, vtop, vright, vbottom = left, top, right, bottom
            x, y = self.custom_pos
            x = max(vleft + 4, min(x, vright - w - 4))
            y = max(vtop + 4, min(y, vbottom - h - 4))
        else:
            x = right - w - 16
            y = bottom - h - 14
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _make_btn(self, parent: tk.Widget, text: str, fg: str, cmd) -> tk.Label:
        lbl = tk.Label(
            parent,
            text=text,
            bg=BG_BTN,
            fg=fg,
            font=self.font_small,
            padx=6,
            pady=2,
            cursor="hand2",
        )
        lbl.bind("<Enter>", lambda _e: lbl.configure(bg=BG_BTN_HOVER))
        lbl.bind("<Leave>", lambda _e: lbl.configure(bg=BG_BTN))
        lbl.bind("<Button-1>", lambda _e: cmd())
        return lbl

    def _toggle_collapsed(self) -> None:
        self.collapsed = not self.collapsed
        self.prefs["collapsed"] = self.collapsed
        save_ui_prefs(self.timer_dir, self.prefs)
        self.last_structure_sig = None
        self._refresh()

    def _toggle_prompt(self, job_id: str) -> None:
        if job_id in self.expanded_prompts:
            self.expanded_prompts.remove(job_id)
        else:
            self.expanded_prompts.add(job_id)
        self.last_structure_sig = None
        self._refresh()

    def _run_action(self, fn, *args, **kwargs) -> None:
        try:
            fn(*args, **kwargs)
        except Exception:
            pass
        self._last_jobs_stat = None
        self.last_structure_sig = None
        self._refresh()

    def _clear_outer(self) -> None:
        for child in self.outer.winfo_children():
            child.destroy()
        self.job_widgets.clear()

    def _build_collapsed(self, active: list[dict], alerts: list[dict], labels: dict[str, str], now: float) -> None:
        self._clear_outer()
        row = tk.Frame(self.outer, bg=BG_OUTER)
        row.pack(fill="x")
        self._bind_drag(row)

        has_alert = bool(alerts)
        dot = tk.Label(row, text="●", bg=BG_OUTER, fg=AMBER if has_alert else GREEN, font=self.font_small)
        dot.pack(side="left", padx=(0, 6))
        self._bind_drag(dot)

        if active:
            top = active[0]
            rem = float(top.get("next_fire_epoch") or now) - now
            clk_txt = "暂停" if top.get("status") != "scheduled" else fmt_remaining(rem)
            clk_fg = AMBER if (top.get("status") != "scheduled" or rem < 60) else FG_PRIMARY
            clk = tk.Label(row, text=clk_txt, bg=BG_OUTER, fg=clk_fg, font=self.font_mono)
            clk.pack(side="left", padx=(0, 8))
            proj = labels.get(top["id"], "")
            preview = core._compact_preview(str(top.get("prompt") or ""), max_len=24)
            txt = tk.Label(row, text=f"{proj} · {preview}", bg=BG_OUTER, fg=FG_MUTED, font=self.font_small)
            txt.pack(side="left", padx=(0, 8))
            clk.bind("<Button-1>", lambda _e: self._toggle_collapsed())
            txt.bind("<Button-1>", lambda _e: self._toggle_collapsed())
            self.job_widgets["__pill__"] = {"clk": clk, "job_id": top["id"]}
        else:
            txt = tk.Label(row, text=f"⚠ {len(alerts)} 条唤醒未接管", bg=BG_OUTER, fg=AMBER, font=self.font_ui_bold)
            txt.pack(side="left", padx=(0, 8))
            txt.bind("<Button-1>", lambda _e: self._toggle_collapsed())

        badge_text = f"⚠{len(alerts)} / {len(active)} ▴" if has_alert and active else f"{len(active) + len(alerts)} ▴"
        badge = tk.Label(
            row,
            text=badge_text,
            bg=BG_BTN,
            fg=AMBER if has_alert else FG_PRIMARY,
            font=self.font_mono_sm,
            padx=6,
            pady=1,
            cursor="hand2",
        )
        badge.pack(side="right")
        badge.bind("<Button-1>", lambda _e: self._toggle_collapsed())

    def _build_alert_card(self, job: dict, label: str) -> None:
        jid = job["id"]
        delivs = job.get("deliveries") or []
        last_failed = bool(delivs) and delivs[-1].get("ok") is False
        is_breaker = job.get("status") == "paused_unpicked"
        is_failed = job.get("status") == "failed" or (last_failed and not is_breaker)
        border_col = RED if is_failed else AMBER
        bg_col = BG_ALERT_ERR if is_failed else BG_ALERT

        outer = tk.Frame(self.outer, bg=border_col)
        outer.pack(fill="x", pady=(0, 5))
        card = tk.Frame(outer, bg=bg_col, padx=8, pady=6)
        card.pack(fill="x", padx=1, pady=1)

        r1 = tk.Frame(card, bg=bg_col)
        r1.pack(fill="x")
        tag = "⚠ 投递失败" if is_failed else ("⚠ Cron 已熔断暂停" if is_breaker else "⚠ 桌面端未接管")
        tk.Label(r1, text=f"{tag} · {label}", bg=bg_col, fg=border_col, font=self.font_ui_bold, anchor="w").pack(side="left")

        preview = core._compact_preview(str(job.get("prompt") or ""), max_len=36)
        p_lbl = tk.Label(card, text=preview, bg=bg_col, fg=FG_PRIMARY, font=self.font_small, anchor="w", cursor="hand2")
        p_lbl.pack(fill="x", pady=(2, 2))
        p_lbl.bind("<Button-1>", lambda _e, i=jid: self._toggle_prompt(i))

        if jid in self.expanded_prompts:
            full = tk.Label(
                card,
                text=format_expanded_prompt(str(job.get("prompt") or "")),
                bg=BG_PROMPT,
                fg=FG_PRIMARY,
                font=self.font_small,
                justify="left",
                anchor="w",
                wraplength=320,
                padx=6,
                pady=4,
            )
            full.pack(fill="x", pady=(2, 4))

        r2 = tk.Frame(card, bg=bg_col)
        r2.pack(fill="x", pady=(2, 0))
        reason = core._compact_preview(str(job.get("attention_reason") or "请打开对应会话"), max_len=32)
        tk.Label(r2, text=reason, bg=bg_col, fg=FG_MUTED, font=self.font_small).pack(side="left")

        btns = tk.Frame(r2, bg=bg_col)
        btns.pack(side="right")
        self._make_btn(btns, "切到Codex", ACCENT, focus_codex_window).pack(side="left", padx=(0, 3))
        if is_breaker:
            self._make_btn(btns, "恢复", GREEN, lambda i=jid: self._run_action(core.resume_job, i, self.timer_dir)).pack(side="left", padx=(0, 3))
        else:
            self._make_btn(btns, "重试", FG_PRIMARY, lambda i=jid: self._run_action(core.retry_job_delivery, i, self.timer_dir)).pack(side="left", padx=(0, 3))
        self._make_btn(btns, "忽略", FG_MUTED, lambda i=jid: self._run_action(core.dismiss_attention, i, self.timer_dir)).pack(side="left")

    def _build_expanded(self, active: list[dict], alerts: list[dict], labels: dict[str, str], now: float) -> None:
        self._clear_outer()

        # Header (drag handle)
        hdr = tk.Frame(self.outer, bg=BG_OUTER)
        hdr.pack(fill="x", pady=(0, 6))
        self._bind_drag(hdr)

        dot_col = AMBER if alerts else GREEN
        dot = tk.Label(hdr, text="●", bg=BG_OUTER, fg=dot_col, font=self.font_small)
        dot.pack(side="left", padx=(0, 5))
        self._bind_drag(dot)

        parts = []
        if active:
            parts.append(f"{len(active)} 个活跃")
        if alerts:
            parts.append(f"{len(alerts)} 条待处理")
        title = tk.Label(hdr, text=f"codex-timer · {' / '.join(parts)}", bg=BG_OUTER, fg=FG_PRIMARY, font=self.font_ui_bold)
        title.pack(side="left")
        self._bind_drag(title)

        collapse_btn = tk.Label(hdr, text="收起 ▾", bg=BG_OUTER, fg=FG_MUTED, font=self.font_small, cursor="hand2")
        collapse_btn.pack(side="right")
        collapse_btn.bind("<Enter>", lambda _e: collapse_btn.configure(fg=FG_PRIMARY))
        collapse_btn.bind("<Leave>", lambda _e: collapse_btn.configure(fg=FG_MUTED))
        collapse_btn.bind("<Button-1>", lambda _e: self._toggle_collapsed())

        tk.Frame(self.outer, bg=BORDER, height=1).pack(fill="x", pady=(0, 6))

        # 1. Persistent unconfirmed / failed / circuit-broken alert cards first
        for alert_job in alerts[:MAX_VISIBLE_ALERTS]:
            self._build_alert_card(alert_job, labels.get(alert_job["id"], ""))

        # 2. Active & paused / circuit-broken jobs
        for job in active[:MAX_VISIBLE_JOBS]:
            jid = job["id"]
            status = job.get("status")
            is_paused = status in ("paused", "paused_unpicked")
            card_border = tk.Frame(self.outer, bg=AMBER if is_paused else BORDER)
            card_border.pack(fill="x", pady=(0, 5))
            card = tk.Frame(card_border, bg=BG_CARD, padx=8, pady=6)
            card.pack(fill="x", padx=1, pady=1)

            # Row 1: clickable project + preview (toggles full prompt) + countdown
            r1 = tk.Frame(card, bg=BG_CARD)
            r1.pack(fill="x")
            label = labels.get(jid, "")
            preview = core._compact_preview(str(job.get("prompt") or ""), max_len=26)
            name_lbl = tk.Label(
                r1,
                text=f"{label} · {preview}",
                bg=BG_CARD,
                fg=FG_PRIMARY,
                font=self.font_ui,
                anchor="w",
                width=33,
                cursor="hand2",
            )
            name_lbl.pack(side="left", fill="x", expand=True)
            name_lbl.bind("<Button-1>", lambda _e, i=jid: self._toggle_prompt(i))

            rem = float(job.get("next_fire_epoch") or now) - now
            clk_txt = "已暂停" if is_paused else fmt_remaining(rem)
            clk_fg = AMBER if (is_paused or rem < 60) else ACCENT
            clk_lbl = tk.Label(r1, text=clk_txt, bg=BG_CARD, fg=clk_fg, font=self.font_mono)
            clk_lbl.pack(side="right", padx=(8, 0))

            # Optional inline expanded full prompt
            if jid in self.expanded_prompts:
                full_lbl = tk.Label(
                    card,
                    text=format_expanded_prompt(str(job.get("prompt") or "")),
                    bg=BG_PROMPT,
                    fg=FG_PRIMARY,
                    font=self.font_small,
                    justify="left",
                    anchor="w",
                    wraplength=320,
                    padx=6,
                    pady=4,
                )
                full_lbl.pack(fill="x", pady=(4, 2))

            # Row 2: crisp 4px progress bar
            bar = tk.Canvas(card, height=4, bg=BAR_BG, highlightthickness=0, bd=0)
            bar.pack(fill="x", pady=(5, 5))
            bar_col = AMBER if is_paused else (GREEN if job.get("kind") == "cron" else ACCENT)
            fill_rect = bar.create_rectangle(0, 0, 0, 4, fill=bar_col, width=0)

            # Row 3: meta + action buttons
            r3 = tk.Frame(card, bg=BG_CARD)
            r3.pack(fill="x")

            fire_ep = float(job.get("next_fire_epoch") or now)
            hhmm = datetime.fromtimestamp(fire_ep).astimezone().strftime("%H:%M")
            if is_paused:
                meta_txt = "熔断暂停中" if status == "paused_unpicked" else "手动暂停中"
            elif job.get("kind") == "cron":
                cnt = int(job.get("fire_count", 0))
                max_it = job.get("max_iterations")
                meta_txt = f"下次 {hhmm} · cron #{cnt + 1}" + (f"/{max_it}" if max_it else "")
            else:
                tag = "插话取消" if job.get("timer_condition", "any") == "any" else "固定触发"
                meta_txt = f"预计 {hhmm} · {tag}"

            meta_lbl = tk.Label(r3, text=meta_txt, bg=BG_CARD, fg=FG_MUTED, font=self.font_small)
            meta_lbl.pack(side="left")

            btns = tk.Frame(r3, bg=BG_CARD)
            btns.pack(side="right")
            if is_paused:
                self._make_btn(btns, "恢复", GREEN, lambda i=jid: self._run_action(core.resume_job, i, self.timer_dir)).pack(side="left", padx=(0, 4))
                self._make_btn(btns, "取消", RED, lambda i=jid: self._run_action(core.cancel_job_by_id, i, "Cancelled from HUD", self.timer_dir)).pack(side="left")
            elif job.get("kind") == "timer":
                self._make_btn(btns, "+5m", FG_PRIMARY, lambda i=jid: self._run_action(core.snooze_job, i, 300, self.timer_dir, ensure_daemon=True)).pack(side="left", padx=(0, 3))
                self._make_btn(btns, "+15m", FG_PRIMARY, lambda i=jid: self._run_action(core.snooze_job, i, 900, self.timer_dir, ensure_daemon=True)).pack(side="left", padx=(0, 3))
                self._make_btn(btns, "立即", FG_PRIMARY, lambda i=jid: self._run_action(core.trigger_job_now, i, self.timer_dir, ensure_daemon=True)).pack(side="left", padx=(0, 3))
                self._make_btn(btns, "取消", RED, lambda i=jid: self._run_action(core.cancel_job_by_id, i, "Cancelled from HUD", self.timer_dir)).pack(side="left")
            else:
                self._make_btn(btns, "暂停", AMBER, lambda i=jid: self._run_action(core.pause_job, i, "Paused from HUD", self.timer_dir)).pack(side="left", padx=(0, 3))
                self._make_btn(btns, "立即", FG_PRIMARY, lambda i=jid: self._run_action(core.trigger_job_now, i, self.timer_dir, ensure_daemon=True)).pack(side="left", padx=(0, 3))
                self._make_btn(btns, "取消", RED, lambda i=jid: self._run_action(core.cancel_job_by_id, i, "Cancelled from HUD", self.timer_dir)).pack(side="left")

            self.job_widgets[jid] = {"clk": clk_lbl, "bar": bar, "rect": fill_rect}

        if len(active) > MAX_VISIBLE_JOBS:
            tk.Label(
                self.outer,
                text=f"还有 {len(active) - MAX_VISIBLE_JOBS} 个定时任务未展开",
                bg=BG_OUTER,
                fg=FG_MUTED,
                font=self.font_small,
            ).pack(anchor="w")

    def _update_ticks(self, active: list[dict], now: float) -> None:
        if self.collapsed:
            pill = self.job_widgets.get("__pill__")
            if pill and active:
                top = active[0]
                if top.get("status") == "scheduled":
                    rem = float(top.get("next_fire_epoch") or now) - now
                    pill["clk"].configure(text=fmt_remaining(rem), fg=AMBER if rem < 60 else FG_PRIMARY)
            return

        for job in active[:MAX_VISIBLE_JOBS]:
            if job.get("status") != "scheduled":
                continue
            w = self.job_widgets.get(job["id"])
            if not w:
                continue
            fire_ep = float(job.get("next_fire_epoch") or now)
            rem = fire_ep - now
            w["clk"].configure(text=fmt_remaining(rem), fg=AMBER if rem < 60 else ACCENT)
            bar: tk.Canvas = w["bar"]
            bw = max(bar.winfo_width(), 260)
            if job.get("kind") == "timer":
                dur = max(1.0, float(job.get("duration_seconds") or 1.0))
                frac = min(1.0, max(0.02, 1.0 - (rem / dur)))
            else:
                delivs = job.get("deliveries") or []
                last_fired = float(delivs[-1].get("fired_at_epoch") or 0) if delivs else 0.0
                base_ep = last_fired if last_fired > 0 else float(job.get("created_at_epoch") or now)
                span = max(1.0, fire_ep - base_ep)
                frac = min(1.0, max(0.05, 1.0 - (rem / span)))
            bar.coords(w["rect"], 0, 0, int(bw * frac), 4)

    def _refresh(self) -> None:
        now = time.time()
        jobs_path = self.timer_dir / "jobs.json"
        try:
            st = jobs_path.stat()
            cur_stat: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
        except OSError:
            cur_stat = None

        if cur_stat != self._last_jobs_stat or self.last_structure_sig is None:
            store = core.load_store(self.timer_dir)
            all_jobs = store.get("jobs") or []
            alerts = [j for j in all_jobs if j.get("attention_required")]
            alerts.sort(key=lambda j: float(j.get("updated_at_epoch") or 0), reverse=True)
            alert_ids = {j["id"] for j in alerts}
            active = [j for j in all_jobs if j.get("status") in ("scheduled", "paused", "paused_unpicked") and j["id"] not in alert_ids]
            active.sort(key=lambda j: (j.get("status") != "scheduled", float(j.get("next_fire_epoch") or 0)))
            self._cached_alerts = alerts
            self._cached_active = active
            self._last_jobs_stat = cur_stat
        else:
            alerts = self._cached_alerts
            active = self._cached_active

        if not active and not alerts:
            if self.visible:
                self.root.withdraw()
                self.visible = False
                self.last_structure_sig = None
                self.expanded_prompts.clear()
            if self.idle_since is None:
                self.idle_since = time.monotonic()
            elif time.monotonic() - self.idle_since >= IDLE_EXIT_S:
                self.root.quit()
                return
            self.root.after(1000, self._refresh)
            return

        self.idle_since = None
        labels = compute_project_labels(alerts[:MAX_VISIBLE_ALERTS] + active[:MAX_VISIBLE_JOBS])
        sig = (
            self.collapsed,
            tuple(sorted(self.expanded_prompts)),
            tuple((j["id"], j.get("status"), j.get("attention_reason")) for j in alerts[:MAX_VISIBLE_ALERTS]),
            tuple((j["id"], j.get("status"), j.get("next_fire_at"), j.get("fire_count"), j.get("prompt", "")[:40]) for j in active[:MAX_VISIBLE_JOBS]),
            len(active),
            len(alerts),
        )
        if sig != self.last_structure_sig:
            if self.collapsed:
                self._build_collapsed(active, alerts, labels, now)
            else:
                self._build_expanded(active, alerts, labels, now)
            self.last_structure_sig = sig
            self._place_window()
            if not self.visible:
                self.root.deiconify()
                apply_windows_window_styles(self.root)
                self.visible = True

        self._update_ticks(active, now)
        self.root.after(1000, self._refresh)

    def run(self) -> int:
        self.root.after(50, self._refresh)
        self.root.mainloop()
        return 0


def main() -> int:
    enable_windows_dpi_awareness()
    tdir = core.get_timer_dir()
    lock_handle = acquire_hud_singleton(tdir)
    if lock_handle is None:
        return 0
    try:
        hud = CodexTimerHUD(tdir)
        return hud.run()
    finally:
        try:
            pid_file = tdir / "hud.pid"
            if pid_file.is_file():
                pid_file.unlink()
        except OSError:
            pass
        try:
            lock_handle.close()
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
