"""Lightweight corner floating HUD for codex-timer (Python stdlib tkinter only).

- Default expanded card in screen bottom-right above taskbar (auto-hides at 0 active jobs).
- Shows live countdown, progress bar, project label, prompt preview, and +10m / Fire Now / Cancel.
- Click header to drag anywhere (position persisted to ui.json); click collapse to shrink to pill.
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
BG_BTN = "#27272a"
BG_BTN_HOVER = "#3f3f46"
BORDER = "#32323a"
BORDER_ACCENT = "#3b82f6"
FG_PRIMARY = "#f4f4f5"
FG_MUTED = "#a1a1aa"
ACCENT = "#3b82f6"
GREEN = "#22c55e"
AMBER = "#f59e0b"
RED = "#f87171"
BAR_BG = "#2c2c34"

MAX_VISIBLE_JOBS = 4
IDLE_EXIT_S = float(os.environ.get("CODEX_TIMER_HUD_IDLE_EXIT_S", "600"))


def enable_windows_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # Per-Monitor DPI Aware
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def get_work_area() -> tuple[int, int, int, int]:
    """Return usable screen work area (left, top, right, bottom) excluding taskbar."""
    if os.name == "nt":
        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
        rc = RECT()
        SPI_GETWORKAREA = 0x0030
        if ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rc), 0):
            return rc.left, rc.top, rc.right, rc.bottom
    return 0, 0, 0, 0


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
        # Win11 native rounded corners (best-effort; silently ignored on Win10)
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
        self.job_widgets: dict[str, dict] = {}
        self._drag_dx = 0
        self._drag_dy = 0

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

    def _on_drag_start(self, event) -> None:
        self._drag_dx = event.x_root - self.root.winfo_x()
        self._drag_dy = event.y_root - self.root.winfo_y()

    def _on_drag_move(self, event) -> None:
        nx = event.x_root - self._drag_dx
        ny = event.y_root - self._drag_dy
        self.root.geometry(f"+{nx}+{ny}")

    def _on_drag_end(self, _event) -> None:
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
            x, y = self.custom_pos
            x = max(left + 4, min(x, right - w - 4))
            y = max(top + 4, min(y, bottom - h - 4))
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

    def _act_snooze(self, job_id: str) -> None:
        try:
            core.snooze_job(job_id, 600, self.timer_dir)
        except Exception:
            pass
        self._refresh()

    def _act_fire_now(self, job_id: str) -> None:
        try:
            core.trigger_job_now(job_id, self.timer_dir)
        except Exception:
            pass
        self._refresh()

    def _act_cancel(self, job_id: str) -> None:
        try:
            core.cancel_job_by_id(job_id, "Cancelled from HUD", self.timer_dir)
        except Exception:
            pass
        self._refresh()

    def _clear_outer(self) -> None:
        for child in self.outer.winfo_children():
            child.destroy()
        self.job_widgets.clear()

    def _build_collapsed(self, jobs: list[dict], now: float) -> None:
        self._clear_outer()
        row = tk.Frame(self.outer, bg=BG_OUTER)
        row.pack(fill="x")
        self._bind_drag(row)

        dot = tk.Label(row, text="●", bg=BG_OUTER, fg=GREEN, font=self.font_small)
        dot.pack(side="left", padx=(0, 6))
        self._bind_drag(dot)

        top = jobs[0]
        rem = float(top.get("next_fire_epoch", now)) - now
        clk = tk.Label(row, text=fmt_remaining(rem), bg=BG_OUTER, fg=AMBER if rem < 60 else FG_PRIMARY, font=self.font_mono)
        clk.pack(side="left", padx=(0, 8))

        proj = top.get("project_name") or str(top.get("thread_id") or "")[:8]
        preview = core._compact_preview(str(top.get("prompt") or ""), max_len=24)
        txt = tk.Label(row, text=f"{proj} · {preview}", bg=BG_OUTER, fg=FG_MUTED, font=self.font_small)
        txt.pack(side="left", padx=(0, 8))

        badge = tk.Label(
            row,
            text=f"{len(jobs)} ▴",
            bg=BG_BTN,
            fg=FG_PRIMARY,
            font=self.font_mono_sm,
            padx=6,
            pady=1,
            cursor="hand2",
        )
        badge.pack(side="right")
        badge.bind("<Button-1>", lambda _e: self._toggle_collapsed())
        clk.bind("<Button-1>", lambda _e: self._toggle_collapsed())
        txt.bind("<Button-1>", lambda _e: self._toggle_collapsed())

        self.job_widgets["__pill__"] = {"clk": clk}

    def _build_expanded(self, jobs: list[dict], now: float) -> None:
        self._clear_outer()

        # Header (drag handle)
        hdr = tk.Frame(self.outer, bg=BG_OUTER)
        hdr.pack(fill="x", pady=(0, 6))
        self._bind_drag(hdr)

        dot = tk.Label(hdr, text="●", bg=BG_OUTER, fg=GREEN, font=self.font_small)
        dot.pack(side="left", padx=(0, 5))
        self._bind_drag(dot)

        title = tk.Label(hdr, text=f"codex-timer · {len(jobs)} 个活跃", bg=BG_OUTER, fg=FG_PRIMARY, font=self.font_ui_bold)
        title.pack(side="left")
        self._bind_drag(title)

        collapse_btn = tk.Label(hdr, text="收起 ▾", bg=BG_OUTER, fg=FG_MUTED, font=self.font_small, cursor="hand2")
        collapse_btn.pack(side="right")
        collapse_btn.bind("<Enter>", lambda _e: collapse_btn.configure(fg=FG_PRIMARY))
        collapse_btn.bind("<Leave>", lambda _e: collapse_btn.configure(fg=FG_MUTED))
        collapse_btn.bind("<Button-1>", lambda _e: self._toggle_collapsed())

        sep = tk.Frame(self.outer, bg=BORDER, height=1)
        sep.pack(fill="x", pady=(0, 6))

        for job in jobs[:MAX_VISIBLE_JOBS]:
            jid = job["id"]
            card_border = tk.Frame(self.outer, bg=BORDER)
            card_border.pack(fill="x", pady=(0, 5))
            card = tk.Frame(card_border, bg=BG_CARD, padx=8, pady=6)
            card.pack(fill="x", padx=1, pady=1)

            # Row 1: label + countdown
            r1 = tk.Frame(card, bg=BG_CARD)
            r1.pack(fill="x")
            proj = job.get("project_name") or str(job.get("thread_id") or "")[:8]
            preview = core._compact_preview(str(job.get("prompt") or ""), max_len=28)
            name_lbl = tk.Label(r1, text=f"{proj} · {preview}", bg=BG_CARD, fg=FG_PRIMARY, font=self.font_ui, anchor="w", width=32)
            name_lbl.pack(side="left", fill="x", expand=True)

            rem = float(job.get("next_fire_epoch", now)) - now
            clk_lbl = tk.Label(
                r1,
                text=fmt_remaining(rem),
                bg=BG_CARD,
                fg=AMBER if rem < 60 else ACCENT,
                font=self.font_mono,
            )
            clk_lbl.pack(side="right", padx=(8, 0))

            # Row 2: crisp 4px progress bar
            bar = tk.Canvas(card, height=4, bg=BAR_BG, highlightthickness=0, bd=0)
            bar.pack(fill="x", pady=(5, 5))
            fill_rect = bar.create_rectangle(0, 0, 0, 4, fill=GREEN if job.get("kind") == "cron" else ACCENT, width=0)

            # Row 3: meta + action buttons
            r3 = tk.Frame(card, bg=BG_CARD)
            r3.pack(fill="x")

            fire_ep = float(job.get("next_fire_epoch", now))
            hhmm = datetime.fromtimestamp(fire_ep).astimezone().strftime("%H:%M")
            if job.get("kind") == "cron":
                cnt = int(job.get("fire_count", 0))
                max_it = job.get("max_iterations")
                tag = f"cron #{cnt + 1}" + (f"/{max_it}" if max_it else "")
            else:
                tag = "插话取消" if job.get("timer_condition", "any") == "any" else "固定触发"

            meta_lbl = tk.Label(r3, text=f"预计 {hhmm} · {tag}", bg=BG_CARD, fg=FG_MUTED, font=self.font_small)
            meta_lbl.pack(side="left")

            btns = tk.Frame(r3, bg=BG_CARD)
            btns.pack(side="right")
            if job.get("kind") == "timer":
                self._make_btn(btns, "+10m", FG_PRIMARY, lambda i=jid: self._act_snooze(i)).pack(side="left", padx=(0, 4))
            self._make_btn(btns, "立即", FG_PRIMARY, lambda i=jid: self._act_fire_now(i)).pack(side="left", padx=(0, 4))
            self._make_btn(btns, "取消", RED, lambda i=jid: self._act_cancel(i)).pack(side="left")

            self.job_widgets[jid] = {"clk": clk_lbl, "bar": bar, "rect": fill_rect, "meta": meta_lbl}

        if len(jobs) > MAX_VISIBLE_JOBS:
            more = tk.Label(
                self.outer,
                text=f"还有 {len(jobs) - MAX_VISIBLE_JOBS} 个定时任务未展开",
                bg=BG_OUTER,
                fg=FG_MUTED,
                font=self.font_small,
            )
            more.pack(anchor="w")

    def _update_ticks(self, jobs: list[dict], now: float) -> None:
        if self.collapsed:
            pill = self.job_widgets.get("__pill__")
            if pill and jobs:
                rem = float(jobs[0].get("next_fire_epoch", now)) - now
                pill["clk"].configure(text=fmt_remaining(rem), fg=AMBER if rem < 60 else FG_PRIMARY)
            return

        for job in jobs[:MAX_VISIBLE_JOBS]:
            w = self.job_widgets.get(job["id"])
            if not w:
                continue
            fire_ep = float(job.get("next_fire_epoch", now))
            rem = fire_ep - now
            w["clk"].configure(text=fmt_remaining(rem), fg=AMBER if rem < 60 else ACCENT)
            bar: tk.Canvas = w["bar"]
            bw = max(bar.winfo_width(), 240)
            if job.get("kind") == "timer":
                dur = max(1.0, float(job.get("duration_seconds") or 1.0))
                frac = min(1.0, max(0.02, 1.0 - (rem / dur)))
            else:
                created = float(job.get("updated_at_epoch") or job.get("created_at_epoch") or now)
                span = max(1.0, fire_ep - created)
                frac = min(1.0, max(0.05, 1.0 - (rem / span)))
            bar.coords(w["rect"], 0, 0, int(bw * frac), 4)

    def _refresh(self) -> None:
        now = time.time()
        store = core.load_store(self.timer_dir)
        active = [j for j in (store.get("jobs") or []) if j.get("status") == "scheduled"]
        active.sort(key=lambda j: float(j.get("next_fire_epoch") or 0))

        if not active:
            if self.visible:
                self.root.withdraw()
                self.visible = False
                self.last_structure_sig = None
            if self.idle_since is None:
                self.idle_since = time.monotonic()
            elif time.monotonic() - self.idle_since >= IDLE_EXIT_S:
                self.root.quit()
                return
            self.root.after(1000, self._refresh)
            return

        self.idle_since = None
        sig = (
            self.collapsed,
            tuple(
                (j["id"], j.get("next_fire_at"), j.get("fire_count"), j.get("prompt", "")[:40])
                for j in active[:MAX_VISIBLE_JOBS]
            ),
            len(active),
        )
        if sig != self.last_structure_sig:
            if self.collapsed:
                self._build_collapsed(active, now)
            else:
                self._build_expanded(active, now)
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
