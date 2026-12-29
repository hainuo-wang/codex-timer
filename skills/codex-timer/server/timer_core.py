"""Core storage, cron scheduler, rollout thread resolver, and Codex CLI bridge.

Standard library only. Cross-platform (Windows / macOS / Linux).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

if os.name == "nt":
    import msvcrt
else:
    import fcntl


DEFAULT_CODEX_HOME = Path.home() / ".codex"
MAX_FINISHED_HISTORY = 100
DEFAULT_INLINE_LIMIT = 500
CRON_ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}


def get_codex_home() -> Path:
    override = os.environ.get("CODEX_HOME", "").strip()
    if override:
        return Path(os.path.expandvars(override)).expanduser().resolve()
    return DEFAULT_CODEX_HOME.resolve()


def get_timer_dir() -> Path:
    override = os.environ.get("CODEX_TIMER_DIR", "").strip()
    if override:
        return Path(os.path.expandvars(override)).expanduser().resolve()
    return (get_codex_home() / "timers").resolve()


def now_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else ts).astimezone()
    return dt.isoformat(timespec="seconds")


def write_atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        last_err: OSError | None = None
        for attempt in range(10):
            try:
                os.replace(tmp_name, path)
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.01 * (attempt + 1))
            except OSError as exc:
                if os.name == "nt" and getattr(exc, "winerror", None) in (5, 32):
                    last_err = exc
                    time.sleep(0.01 * (attempt + 1))
                else:
                    raise
        assert last_err is not None
        raise last_err
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _get_thread_lock(lock_path: Path) -> threading.Lock:
    key = str(lock_path.resolve())
    with _THREAD_LOCKS_GUARD:
        lk = _THREAD_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _THREAD_LOCKS[key] = lk
        return lk


@contextmanager
def file_lock(lock_path: Path, timeout: float = 10.0):
    """Cross-thread and cross-process file lock."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    tlock = _get_thread_lock(lock_path)
    deadline = time.monotonic() + timeout
    if not tlock.acquire(timeout=max(0.01, timeout)):
        raise TimeoutError(f"Timed out waiting for thread lock {lock_path}")
    f = None
    acquired = False
    try:
        f = open(lock_path, "a+b")
        if os.name == "nt":
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                f.write(b"0")
                f.flush()
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lock {lock_path}")
                    time.sleep(0.02)
        else:
            while True:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lock {lock_path}")
                    time.sleep(0.02)
        yield
    finally:
        if acquired and f is not None:
            try:
                if os.name == "nt":
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        if f is not None:
            f.close()
        tlock.release()


def _default_store() -> dict:
    return {"version": 1, "jobs": []}


def _load_store_unlocked(tdir: Path, *, strict: bool = False) -> dict:
    path = tdir / "jobs.json"
    if not path.is_file():
        return _default_store()
    raw: str | None = None
    last_os_err: OSError | None = None
    for attempt in range(5):
        try:
            raw = path.read_text(encoding="utf-8")
            break
        except OSError as exc:
            last_os_err = exc
            time.sleep(0.015 * (attempt + 1))
    if raw is None:
        if strict and last_os_err is not None:
            raise last_os_err
        return _default_store()
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("jobs"), list):
            return data
    except Exception:
        if strict:
            # Preserve corrupt store as a backup rather than silently losing scheduled jobs
            try:
                backup = tdir / f"jobs.json.corrupt.{int(time.time())}"
                shutil.copy2(path, backup)
            except OSError:
                pass
    return _default_store()


def load_store(timer_dir: Path | None = None, *, strict: bool = False) -> dict:
    tdir = timer_dir or get_timer_dir()
    path = tdir / "jobs.json"
    if not path.is_file():
        return _default_store()
    try:
        with file_lock(tdir / "jobs.lock", timeout=5.0):
            return _load_store_unlocked(tdir, strict=strict)
    except TimeoutError:
        if strict:
            raise
        return _load_store_unlocked(tdir, strict=False)


def save_store(store: dict, timer_dir: Path | None = None) -> None:
    tdir = timer_dir or get_timer_dir()
    jobs = store.get("jobs") or []
    # Keep all active, paused, and attention-requiring jobs; prune oldest finished jobs beyond cap.
    keep_statuses = ("scheduled", "firing", "paused", "paused_unpicked")
    active = [j for j in jobs if j.get("status") in keep_statuses or j.get("attention_required")]
    finished = [j for j in jobs if j.get("status") not in keep_statuses and not j.get("attention_required")]
    finished.sort(
        key=lambda j: float(j.get("updated_at_epoch") or j.get("created_at_epoch") or 0),
        reverse=True,
    )
    store["jobs"] = active + finished[:MAX_FINISHED_HISTORY]
    payload = (json.dumps(store, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    write_atomic_bytes(tdir / "jobs.json", payload)


@contextmanager
def locked_store(timer_dir: Path | None = None):
    tdir = timer_dir or get_timer_dir()
    tdir.mkdir(parents=True, exist_ok=True)
    jobs_path = tdir / "jobs.json"
    with file_lock(tdir / "jobs.lock"):
        store = _load_store_unlocked(tdir, strict=True)
        before = json.dumps(store, ensure_ascii=False, sort_keys=True)
        yield store
        after = json.dumps(store, ensure_ascii=False, sort_keys=True)
        if after != before or not jobs_path.is_file():
            save_store(store, tdir)


# ---------------------------------------------------------------------------
# Standard 5-field cron parser (pure stdlib)
# ---------------------------------------------------------------------------

def _parse_cron_field(expr: str, min_val: int, max_val: int, allow_seven_as_zero: bool = False) -> tuple[set[int], bool]:
    expr = expr.strip()
    if not expr:
        raise ValueError("Empty cron field")
    is_wild = expr == "*"
    values: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Invalid empty list item in cron field: {expr!r}")
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) <= 0:
                raise ValueError(f"Invalid cron step: {part!r}")
            step = int(step_s)
        else:
            base = part

        if base == "*":
            lo, hi = min_val, max_val
        elif "-" in base:
            a_s, b_s = base.split("-", 1)
            if not (a_s.isdigit() and b_s.isdigit()):
                raise ValueError(f"Invalid cron range: {part!r}")
            lo, hi = int(a_s), int(b_s)
            if allow_seven_as_zero and hi == 7 and lo <= 7:
                # Handle e.g. 5-7 -> {5, 6, 0}
                for v in range(lo, 7, step):
                    if v < min_val or v > max_val:
                        raise ValueError(f"Cron value out of range [{min_val},{max_val}]: {v}")
                    values.add(v)
                if (7 - lo) % step == 0:
                    values.add(0)
                continue
            if lo > hi:
                raise ValueError(f"Cron range start > end: {part!r}")
        else:
            if not base.isdigit():
                raise ValueError(f"Invalid cron value: {part!r}")
            v = int(base)
            if allow_seven_as_zero and v == 7:
                v = 0
            if v < min_val or v > max_val:
                raise ValueError(f"Cron value out of range [{min_val},{max_val}]: {v}")
            if "/" in part:
                lo, hi = v, max_val
            else:
                values.add(v)
                continue

        if allow_seven_as_zero and lo == 7:
            lo = 0
        if allow_seven_as_zero and hi == 7:
            hi = 6
        if lo < min_val or hi > max_val:
            raise ValueError(f"Cron range out of bounds [{min_val},{max_val}]: {part!r}")
        for v in range(lo, hi + 1, step):
            values.add(v)

    if not values:
        raise ValueError(f"Cron field matched no values: {expr!r}")
    return values, is_wild


def parse_cron(expression: str) -> dict:
    raw = expression.strip()
    if raw.lower() in CRON_ALIASES:
        raw = CRON_ALIASES[raw.lower()]
    parts = raw.split()
    if len(parts) != 5:
        raise ValueError(f"Cron expression must have 5 fields (min hour dom month dow), got: {expression!r}")
    mins, _ = _parse_cron_field(parts[0], 0, 59)
    hours, _ = _parse_cron_field(parts[1], 0, 23)
    doms, dom_wild = _parse_cron_field(parts[2], 1, 31)
    months, _ = _parse_cron_field(parts[3], 1, 12)
    dows, dow_wild = _parse_cron_field(parts[4], 0, 6, allow_seven_as_zero=True)
    return {
        "expression": raw,
        "mins": mins,
        "hours": hours,
        "doms": doms,
        "dom_wild": dom_wild,
        "months": months,
        "dows": dows,
        "dow_wild": dow_wild,
    }


def _cron_day_matches(dt: datetime, spec: dict) -> bool:
    # Python weekday(): Monday=0..Sunday=6 -> Cron dow: Sunday=0, Monday=1..Saturday=6
    cron_dow = (dt.weekday() + 1) % 7
    dom_ok = dt.day in spec["doms"]
    dow_ok = cron_dow in spec["dows"]
    if spec["dom_wild"] and spec["dow_wild"]:
        return True
    if spec["dom_wild"]:
        return dow_ok
    if spec["dow_wild"]:
        return dom_ok
    # Standard Vixie cron OR semantics when both dom and dow are restricted
    return dom_ok or dow_ok


def next_cron_epoch(
    expression: str,
    after_epoch: float | None = None,
    *,
    exact_timing: bool = False,
    jitter_seed: str = "",
) -> float:
    """Compute the next local wall-clock epoch > after_epoch matching 5-field cron."""
    spec = parse_cron(expression)
    base_ts = time.time() if after_epoch is None else float(after_epoch)
    # Use naive local wall-clock datetime so datetime.timestamp() applies OS DST rules for future dates.
    start = datetime.fromtimestamp(base_ts).replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit_year = start.year + 5
    dt = start

    while dt.year <= limit_year:
        if dt.month not in spec["months"]:
            next_month = dt.month + 1
            next_year = dt.year + (1 if next_month > 12 else 0)
            next_month = 1 if next_month > 12 else next_month
            dt = dt.replace(year=next_year, month=next_month, day=1, hour=0, minute=0)
            continue
        if not _cron_day_matches(dt, spec):
            dt = (dt + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if dt.hour not in spec["hours"]:
            later_hours = [h for h in sorted(spec["hours"]) if h > dt.hour]
            if later_hours:
                dt = dt.replace(hour=later_hours[0], minute=0)
            else:
                dt = (dt + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if dt.minute not in spec["mins"]:
            later_mins = [m for m in sorted(spec["mins"]) if m > dt.minute]
            if later_mins:
                dt = dt.replace(minute=later_mins[0])
            else:
                dt = (dt + timedelta(hours=1)).replace(minute=0)
            continue
        fire_ts = dt.timestamp()
        if fire_ts <= base_ts:
            # Guard against fall-back DST repeated local hour mapping <= base_ts
            dt = dt + timedelta(minutes=1)
            continue
        if not exact_timing:
            # Deterministic light jitter (0..25s) to avoid load spikes while staying predictable.
            h = hashlib.sha256(f"{jitter_seed}:{int(fire_ts)}".encode("utf-8")).digest()
            jitter = int.from_bytes(h[:2], "big") % 26
            fire_ts += jitter
        return fire_ts

    raise ValueError(f"Cron expression {expression!r} has no firing time within 5 years")


# ---------------------------------------------------------------------------
# Rollout inspection & automatic thread_id resolution
# ---------------------------------------------------------------------------

def _norm_path(p: str | None) -> str:
    if not p:
        return ""
    try:
        s = str(Path(p).resolve())
    except Exception:
        s = str(p)
    s = s.replace("\\", "/").rstrip("/")
    return s.lower() if os.name == "nt" else s


def is_timer_wakeup_text(text: str | None) -> bool:
    if not text:
        return False
    s = text.lstrip()
    return s.startswith((
        "[Timer Fired |",
        "[Cron Fired |",
        "[Scheduled Timer Fired |",
        "[Scheduled Cron Fired |",
    ))


def _is_codex_internal_user_wrapper(text: str | None) -> bool:
    """Return True for Codex-injected system/context wrappers logged as role=user."""
    if not text:
        return True
    s = text.lstrip()
    return s.startswith((
        "<environment_context>",
        "<codex_internal_context",
        "<external_codex_apps_",
        "<permissions instructions>",
        "<collaboration_mode>",
        "<turn_aborted>",
        "# AGENTS.md instructions for ",
    ))


def inspect_rollout_tail(rollout_path: Path, tail_bytes: int = 262144) -> dict:
    """Inspect a Codex rollout JSONL file: session_meta + active turn & latest user input.

    Automatically widens tail scan up to 2 MB when a large tool output (>256 KB) pushed
    task_started or UserMessage out of the initial window (even if task_complete is present).
    """
    info = _inspect_rollout_tail_once(rollout_path, tail_bytes)
    if (
        (not info["last_task_started_ts"] or not info["last_user_text"])
        and info["file_size"] > tail_bytes
        and tail_bytes < 2 * 1024 * 1024
    ):
        return _inspect_rollout_tail_once(rollout_path, 2 * 1024 * 1024)
    return info


def _inspect_rollout_tail_once(rollout_path: Path, tail_bytes: int) -> dict:
    info = {
        "thread_id": None,
        "cwd": None,
        "source": None,
        "is_subagent": False,
        "in_turn": False,
        "task_started_count": 0,
        "task_complete_count": 0,
        "last_task_started_ts": "",
        "last_task_complete_ts": "",
        "last_turn_id": "",
        "last_user_text": "",
        "last_user_ts": "",
        "file_size": 0,
        "tail_text": "",
    }
    try:
        st = rollout_path.stat()
        info["file_size"] = st.st_size
        with open(rollout_path, "rb") as f:
            first_line = f.readline()
            if first_line:
                try:
                    meta = json.loads(first_line.decode("utf-8", errors="replace"))
                    if meta.get("type") == "session_meta":
                        pl = meta.get("payload") or {}
                        info["thread_id"] = pl.get("id")
                        info["cwd"] = pl.get("cwd")
                        src = pl.get("source")
                        info["source"] = src
                        if isinstance(src, dict) and "subagent" in src:
                            info["is_subagent"] = True
                except Exception:
                    pass
            if st.st_size > tail_bytes:
                f.seek(st.st_size - tail_bytes)
                f.readline()  # discard partial line
            else:
                f.seek(0)
            tail = f.read().decode("utf-8", errors="replace")
        info["tail_text"] = tail
        last_ev = None
        for line in tail.splitlines():
            if not line.startswith("{"):
                continue
            if (
                '"task_started"' not in line
                and '"task_complete"' not in line
                and '"turn_aborted"' not in line
                and '"turn_context"' not in line
                and '"UserMessage"' not in line
                and '"user_message"' not in line
                and '"role":"user"' not in line
                and '"role": "user"' not in line
            ):
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            otype = obj.get("type")
            pl = obj.get("payload") or {}
            ts = str(obj.get("timestamp") or "")
            if otype == "turn_context" and pl.get("turn_id"):
                info["last_turn_id"] = str(pl["turn_id"])
                continue
            if otype == "response_item" and pl.get("role") == "user":
                parts = [
                    str(c.get("text") or "")
                    for c in (pl.get("content") or [])
                    if isinstance(c, dict) and c.get("text")
                ]
                txt = "".join(parts).strip()
                if txt and not _is_codex_internal_user_wrapper(txt):
                    info["last_user_text"] = txt
                    info["last_user_ts"] = ts
                continue
            if otype != "event_msg":
                continue
            ev_t = pl.get("type")
            if pl.get("turn_id"):
                info["last_turn_id"] = str(pl["turn_id"])
            if ev_t == "task_started":
                info["task_started_count"] += 1
                info["last_task_started_ts"] = ts
                last_ev = "task_started"
            elif ev_t in ("task_complete", "turn_aborted"):
                info["task_complete_count"] += 1
                info["last_task_complete_ts"] = ts
                last_ev = ev_t
            elif ev_t == "user_message" and pl.get("message"):
                txt = str(pl["message"]).strip()
                if txt and not _is_codex_internal_user_wrapper(txt):
                    info["last_user_text"] = txt
                    info["last_user_ts"] = ts
            elif ev_t == "item_completed":
                item = pl.get("item") or {}
                if item.get("type") == "UserMessage":
                    parts = [
                        str(c.get("text") or "")
                        for c in (item.get("content") or [])
                        if isinstance(c, dict) and c.get("text")
                    ]
                    txt = "".join(parts).strip()
                    if txt and not _is_codex_internal_user_wrapper(txt):
                        info["last_user_text"] = txt
                        info["last_user_ts"] = ts
        info["in_turn"] = (last_ev == "task_started")
    except OSError:
        pass
    return info


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def find_rollout_for_thread(thread_id: str, codex_home: Path | None = None) -> Path | None:
    home = codex_home or get_codex_home()
    sessions_dir = home / "sessions"
    if not sessions_dir.is_dir() or not thread_id:
        return None
    matches: list[tuple[float, Path]] = []
    for p in sessions_dir.rglob("*.jsonl"):
        if thread_id in p.name:
            matches.append((_safe_mtime(p), p))
    matches.sort(key=lambda item: item[0], reverse=True)
    return matches[0][1] if matches else None


def resolve_calling_thread_detailed(
    explicit_thread_id: str | None = None,
    *,
    prompt_hint: str = "",
    cwd_hint: str | None = None,
    codex_home: Path | None = None,
    timer_dir: Path | None = None,
) -> tuple[str | None, Path | None, str, list[str]]:
    """Resolve active Codex thread ID via 4-tier waterfall; also returns any ambiguous same-cwd active threads."""
    home = codex_home or get_codex_home()
    tdir = timer_dir or get_timer_dir()

    # Tier 1: Explicit parameter
    if explicit_thread_id and explicit_thread_id.strip():
        tid = explicit_thread_id.strip()
        return tid, find_rollout_for_thread(tid, home), "explicit", []

    # Tier 2: Environment variable (if injected by host)
    for var in ("CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        val = os.environ.get(var, "").strip()
        if val:
            return val, find_rollout_for_thread(val, home), f"env:{var}", []

    # Tier 3: Rollout file live inspection (zero-hook, concurrency-safe)
    sessions_dir = home / "sessions"
    norm_cwd = _norm_path(cwd_hint or os.getcwd())
    prompt_needle = ""
    if prompt_hint:
        first_line = next((ln.strip() for ln in prompt_hint.splitlines() if ln.strip()), "")
        escaped = json.dumps(first_line[:40], ensure_ascii=False)[1:-1]
        if len(escaped) >= 8:
            prompt_needle = escaped

    candidates: list[dict] = []
    if sessions_dir.is_dir():
        now = time.time()
        all_files: list[tuple[float, Path]] = []
        # Walk all session date folders by mtime because long multi-week sessions stay
        # in their creation-date directory (e.g. sessions/YYYY/MM/DD/) while being updated today.
        for p in sessions_dir.rglob("*.jsonl"):
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if now - mt <= 86400:
                all_files.append((mt, p))
        all_files.sort(key=lambda item: item[0], reverse=True)
        for mt, p in all_files[:25]:
            info = inspect_rollout_tail(p)
            if not info["thread_id"] or info["is_subagent"]:
                continue
            p_match = bool(prompt_needle and prompt_needle in info["tail_text"])
            c_match = bool(norm_cwd and _norm_path(info["cwd"]) == norm_cwd)
            is_desktop = info["source"] == "vscode"
            candidates.append({
                "thread_id": info["thread_id"],
                "path": p,
                "mtime": mt,
                "prompt_match": p_match,
                "in_turn": info["in_turn"],
                "cwd_match": c_match,
                "is_desktop": is_desktop,
            })

    if candidates:
        # 3a: Exact prompt match in flushed tool call
        prompt_hits = [c for c in candidates if c["prompt_match"]]
        if prompt_hits:
            prompt_hits.sort(key=lambda c: (c["in_turn"], c["mtime"]), reverse=True)
            best = prompt_hits[0]
            return best["thread_id"], best["path"], "rollout_prompt_match", []

        # 3b: Currently mid-turn thread (flag ambiguity if >=2 concurrent active turns in same cwd)
        active_hits = [c for c in candidates if c["in_turn"]]
        if active_hits:
            active_hits.sort(
                key=lambda c: (c["cwd_match"], c["is_desktop"], c["mtime"]),
                reverse=True,
            )
            best = active_hits[0]
            same_cwd_active = [c["thread_id"] for c in active_hits if c["cwd_match"] == best["cwd_match"]]
            ambiguous = same_cwd_active if len(same_cwd_active) >= 2 else []
            return best["thread_id"], best["path"], "rollout_active_turn", ambiguous

    # Tier 3c: Optional hook state file
    hook_state = tdir / "active_sessions.json"
    if hook_state.is_file():
        try:
            hs = json.loads(hook_state.read_text(encoding="utf-8"))
            entries = hs.get("sessions") or []
            now = time.time()
            fresh = [e for e in entries if now - float(e.get("ts", 0)) <= 1800 and e.get("session_id")]
            if fresh:
                fresh.sort(
                    key=lambda e: (_norm_path(e.get("cwd")) == norm_cwd, float(e.get("ts") or 0)),
                    reverse=True,
                )
                tid = str(fresh[0]["session_id"])
                return tid, find_rollout_for_thread(tid, home), "hook_state", []
        except Exception:
            pass

    # Tier 3d: Fallback to newest non-subagent rollout
    if candidates:
        candidates.sort(
            key=lambda c: (c["cwd_match"], c["is_desktop"], c["mtime"]),
            reverse=True,
        )
        best = candidates[0]
        return best["thread_id"], best["path"], "rollout_recent", []

    return None, None, "unresolved", []


def resolve_calling_thread(
    explicit_thread_id: str | None = None,
    *,
    prompt_hint: str = "",
    cwd_hint: str | None = None,
    codex_home: Path | None = None,
    timer_dir: Path | None = None,
) -> tuple[str | None, Path | None, str]:
    tid, path, via, _ = resolve_calling_thread_detailed(
        explicit_thread_id,
        prompt_hint=prompt_hint,
        cwd_hint=cwd_hint,
        codex_home=codex_home,
        timer_dir=timer_dir,
    )
    return tid, path, via


# ---------------------------------------------------------------------------
# Codex CLI resolution (avoids Windows cmd.exe batch quoting corruption)
# ---------------------------------------------------------------------------

def resolve_codex_argv() -> list[str]:
    """Return argv prefix to invoke Codex CLI safely without shell/cmd.exe mangling."""
    override = os.environ.get("CODEX_TIMER_CLI", "").strip()
    if override:
        p = Path(override)
        if p.suffix.lower() == ".py":
            return [sys.executable, "-B", str(p)]
        return [str(p)]

    if os.name == "nt":
        # Prefer running npm's codex.js directly under node.exe so cmd.exe NEVER mangles
        # newlines, quotes, %, &, |, <, > inside --message prompts.
        npm_dirs: list[Path] = []
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            npm_dirs.append(Path(appdata) / "npm")
        cmd_which = shutil.which("codex.cmd")
        if cmd_which:
            npm_dirs.insert(0, Path(cmd_which).parent)
        node_exe = shutil.which("node.exe") or shutil.which("node")
        if node_exe:
            for d in npm_dirs:
                codex_js = d / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
                if codex_js.is_file():
                    return [node_exe, str(codex_js)]
        exe_which = shutil.which("codex.exe")
        if exe_which:
            return [exe_which]
        if cmd_which:
            return [cmd_which]
        raise FileNotFoundError("Could not locate Codex CLI (codex.js / codex.exe / codex.cmd)")

    found = shutil.which("codex")
    if found:
        return [found]
    # Non-interactive environments (macOS LaunchAgent / Linux systemd) often have minimal PATH.
    home_dir = Path.home()
    posix_candidates = [
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
        home_dir / ".local" / "bin" / "codex",
        home_dir / ".npm-global" / "bin" / "codex",
        home_dir / ".volta" / "bin" / "codex",
    ]
    nvm_dir = home_dir / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        for ver_dir in sorted(nvm_dir.iterdir(), reverse=True):
            posix_candidates.append(ver_dir / "bin" / "codex")
    for cand in posix_candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return [str(cand)]
    raise FileNotFoundError("Could not locate 'codex' executable in PATH")


def parse_iso_epoch(ts: str | None) -> float | None:
    if not ts:
        return None
    s = ts.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _inline_limit() -> int:
    raw = os.environ.get("CODEX_TIMER_INLINE_LIMIT", "").strip()
    if raw.isdigit():
        return int(raw)
    return DEFAULT_INLINE_LIMIT


def _compact_preview(prompt: str, max_len: int = 56) -> str:
    first = " ".join(prompt.strip().splitlines()[:1]).strip()
    first = re.sub(r"\s+", " ", first)
    if len(first) <= max_len:
        return first
    return first[: max_len - 3].rstrip() + "..."


def _fmt_late_suffix(late_seconds: int) -> str:
    if late_seconds < 30:
        return ""
    if late_seconds >= 3600:
        h = late_seconds // 3600
        m = (late_seconds % 3600) // 60
        return f" | late=+{h}h{m:02d}m"
    m = late_seconds // 60
    s = late_seconds % 60
    return f" | late=+{m}m{s:02d}s" if m else f" | late=+{s}s"


def _collapse_prompt_inline(prompt: str) -> str:
    """Collapse blank/multi-line prompt into a compact single-line string to save an LLM turn."""
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in prompt.strip().splitlines()]
    lines = [ln for ln in lines if ln]
    return " | ".join(lines) if len(lines) > 1 else (lines[0] if lines else "")


def format_wakeup_message(job: dict, fire_epoch: float, late_by_seconds: int = 0) -> str:
    fired_hhmmss = datetime.fromtimestamp(fire_epoch).astimezone().strftime("%H:%M:%S")
    kind = job.get("kind", "timer")
    prompt = str(job.get("prompt") or "")
    force_inline = bool(job.get("inline_prompt", False))
    mode = os.environ.get("CODEX_TIMER_MODE", "auto").strip().lower()
    limit = _inline_limit()
    collapsed = _collapse_prompt_inline(prompt)

    if force_inline or mode == "inline":
        use_inline = True
        inline_text = prompt if force_inline else collapsed
    elif mode == "claim":
        use_inline = False
        inline_text = ""
    else:
        use_inline = len(collapsed) <= limit
        inline_text = collapsed

    max_safe_inline = 16000 if os.name == "nt" else 64000
    if use_inline and len(inline_text) > max_safe_inline:
        use_inline = False

    late_tag = _fmt_late_suffix(int(late_by_seconds))

    if kind == "cron":
        cnt = int(job.get("fire_count", 0))
        max_it = job.get("max_iterations")
        iter_s = f"{cnt}/{max_it}" if max_it else f"#{cnt}"
        prefix = f"[Cron Fired | id={job['id']} | {iter_s} | {fired_hhmmss}{late_tag}]"
    else:
        prefix = f"[Timer Fired | id={job['id']} | {fired_hhmmss}{late_tag}]"

    if use_inline:
        return f"{prefix} {inline_text}"

    preview = _compact_preview(prompt)
    return f'{prefix} {preview} — Call schedule_claim(job_id="{job["id"]}") for full instructions.'


def send_os_notification(title: str, body: str) -> bool:
    """Best-effort non-blocking native OS notification for unconfirmed wakeups."""
    if os.environ.get("CODEX_TIMER_NOTIFY", "1").strip() in ("0", "false", "False", "no"):
        return False
    clean_title = re.sub(r"[\r\n]+", " ", str(title)).strip()[:100]
    clean_body = re.sub(r"[\r\n]+", " ", str(body)).strip()[:240]
    try:
        if os.name == "nt":
            # WinRT Toast notification via PowerShell (zero external dependencies)
            ps = shutil.which("powershell.exe") or shutil.which("powershell")
            if not ps:
                return False
            esc = lambda s: (
                s.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace('"', "&quot;")
                .replace("'", "&#39;")
            )
            xml_title = esc(clean_title)
            xml_body = esc(clean_body)
            script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
                f"$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
                f"$xml.LoadXml('<toast><visual><binding template=\"ToastText02\"><text id=\"1\">{xml_title}</text><text id=\"2\">{xml_body}</text></binding></visual></toast>'); "
                "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
                "$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Codex Timer'); "
                "$notifier.Show($toast)"
            )
            subprocess.Popen(
                [ps, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", script],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
            return True
        if sys.platform == "darwin":
            osa = shutil.which("osascript")
            if not osa:
                return False
            t_esc = clean_title.replace("\\", "\\\\").replace('"', '\\"')
            b_esc = clean_body.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.Popen(
                [osa, "-e", f'display notification "{b_esc}" with title "{t_esc}"'],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        ns = shutil.which("notify-send")
        if ns:
            subprocess.Popen(
                [ns, clean_title, clean_body],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
    except Exception:
        pass
    return False


def invoke_codex_queue(thread_id: str, message: str, timeout: float = 45.0) -> dict:
    """Deliver wakeup message into an existing Codex thread via official `codex queue --resume`."""
    argv = resolve_codex_argv() + [
        "queue",
        "--thread",
        thread_id,
        "--resume",
        "--message",
        message,
    ]
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    t0 = time.perf_counter()
    proc = subprocess.run(argv, **kwargs)
    elapsed = round(time.perf_counter() - t0, 2)
    stdout = proc.stdout.decode("utf-8", errors="replace").strip()
    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
    m = re.search(r"Queued message\s+([0-9a-fA-F-]+)", stdout)
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "elapsed_s": elapsed,
        "queue_message_id": m.group(1) if m else None,
        "stdout": stdout[:1000],
        "stderr": stderr[:1000],
    }


# ---------------------------------------------------------------------------
# Daemon lifecycle helpers
# ---------------------------------------------------------------------------

def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        k32.GetExitCodeProcess.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def get_daemon_status(timer_dir: Path | None = None) -> dict:
    tdir = timer_dir or get_timer_dir()
    pid_file = tdir / "daemon.pid"
    pid = None
    if pid_file.is_file():
        try:
            info = json.loads(pid_file.read_text(encoding="utf-8"))
            pid = int(info.get("pid", 0))
        except Exception:
            pass
    alive = bool(pid and is_pid_alive(pid))
    return {"running": alive, "pid": pid if alive else None, "timer_dir": str(tdir)}


def ensure_daemon_running(timer_dir: Path | None = None, wait_s: float = 3.0) -> dict:
    """Start detached background timer_daemon.py if not already running."""
    tdir = timer_dir or get_timer_dir()
    tdir.mkdir(parents=True, exist_ok=True)
    st = get_daemon_status(tdir)
    if st["running"]:
        return st

    daemon_script = Path(__file__).resolve().parent / "timer_daemon.py"
    exe = sys.executable
    if os.name == "nt":
        pyw = Path(sys.executable).with_name("pythonw.exe")
        if pyw.is_file():
            exe = str(pyw)

    env = os.environ.copy()
    env["CODEX_TIMER_DIR"] = str(tdir)
    env["CODEX_HOME"] = str(get_codex_home())

    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
        "cwd": str(Path.home()),
        "close_fds": True,
    }
    if os.name == "nt":
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True

    subprocess.Popen([exe, "-B", str(daemon_script)], **kwargs)

    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        st = get_daemon_status(tdir)
        if st["running"]:
            return st
        time.sleep(0.05)
    return get_daemon_status(tdir)


def make_job_id() -> str:
    return "tmr_" + uuid.uuid4().hex[:10]


# ---------------------------------------------------------------------------
# Direct job control helpers (shared by MCP and desktop HUD)
# ---------------------------------------------------------------------------

def snooze_job(
    job_id: str,
    delta_seconds: int = 600,
    timer_dir: Path | None = None,
    *,
    ensure_daemon: bool = False,
) -> dict | None:
    """Extend an active one-shot timer by delta_seconds."""
    if delta_seconds <= 0:
        raise ValueError("delta_seconds must be positive")
    now = time.time()
    updated = None
    with locked_store(timer_dir) as store:
        for j in store["jobs"]:
            if j["id"] == job_id and j.get("status") == "scheduled":
                base = max(now, float(j.get("next_fire_epoch") or now))
                nxt = base + delta_seconds
                j["next_fire_epoch"] = nxt
                j["next_fire_at"] = now_iso(nxt)
                if j.get("kind") == "timer" and j.get("duration_seconds") is not None:
                    j["duration_seconds"] = int(j["duration_seconds"]) + int(delta_seconds)
                j["updated_at_epoch"] = now
                updated = json.loads(json.dumps(j))
                break
    if updated is not None and ensure_daemon:
        ensure_daemon_running(timer_dir)
    return updated


def trigger_job_now(
    job_id: str,
    timer_dir: Path | None = None,
    *,
    ensure_daemon: bool = False,
) -> dict | None:
    """Advance an active timer/cron to fire immediately on the next daemon tick."""
    now = time.time()
    updated = None
    with locked_store(timer_dir) as store:
        for j in store["jobs"]:
            if j["id"] == job_id and j.get("status") == "scheduled":
                j["next_fire_epoch"] = now - 0.1
                j["next_fire_at"] = now_iso(now)
                j["updated_at_epoch"] = now
                updated = json.loads(json.dumps(j))
                break
    if updated is not None and ensure_daemon:
        ensure_daemon_running(timer_dir)
    return updated


def cancel_job_by_id(job_id: str, reason: str = "Cancelled", timer_dir: Path | None = None) -> dict | None:
    """Cancel a scheduled or paused job atomically."""
    now = time.time()
    updated = None
    with locked_store(timer_dir) as store:
        for j in store["jobs"]:
            if j["id"] == job_id and j.get("status") in ("scheduled", "paused", "paused_unpicked"):
                j["status"] = "cancelled"
                j["cancel_reason"] = reason
                j["attention_required"] = False
                j["updated_at_epoch"] = now
                updated = json.loads(json.dumps(j))
                break
    return updated


def pause_job(job_id: str, reason: str = "Paused by user", timer_dir: Path | None = None) -> dict | None:
    """Pause a scheduled cron job."""
    now = time.time()
    updated = None
    with locked_store(timer_dir) as store:
        for j in store["jobs"]:
            if j["id"] == job_id and j.get("status") == "scheduled":
                j["status"] = "paused"
                j["pause_reason"] = reason
                j["updated_at_epoch"] = now
                updated = json.loads(json.dumps(j))
                break
    return updated


def resume_job(job_id: str, timer_dir: Path | None = None) -> dict | None:
    """Resume a paused or circuit-broken cron/timer job cleanly."""
    now = time.time()
    updated = None
    with locked_store(timer_dir) as store:
        for j in store["jobs"]:
            if j["id"] == job_id and j.get("status") in ("paused", "paused_unpicked", "failed"):
                j["status"] = "scheduled"
                j["consecutive_unconfirmed"] = 0
                j["attention_required"] = False
                j.pop("attention_reason", None)
                j.pop("pause_reason", None)
                if j.get("kind") == "cron":
                    nxt = next_cron_epoch(
                        j["cron_expression"],
                        after_epoch=now,
                        exact_timing=bool(j.get("exact_timing", False)),
                        jitter_seed=j["id"],
                    )
                    j["next_fire_epoch"] = nxt
                    j["next_fire_at"] = now_iso(nxt)
                else:
                    nxt = max(now, float(j.get("next_fire_epoch") or now))
                    j["next_fire_epoch"] = nxt
                    j["next_fire_at"] = now_iso(nxt)
                j["updated_at_epoch"] = now
                updated = json.loads(json.dumps(j))
                break
    if updated is not None:
        ensure_daemon_running(timer_dir)
    return updated


def retry_job_delivery(job_id: str, timer_dir: Path | None = None) -> dict | None:
    """Re-arm a failed, unconfirmed, or paused_unpicked job to fire immediately."""
    now = time.time()
    updated = None
    with locked_store(timer_dir) as store:
        for j in store["jobs"]:
            if j["id"] == job_id and (
                j.get("attention_required")
                or j.get("status") in ("failed", "fired", "paused_unpicked")
            ):
                j["status"] = "scheduled"
                j["consecutive_unconfirmed"] = 0
                j["attention_required"] = False
                j.pop("attention_reason", None)
                if j.get("kind") == "timer":
                    # Explicit manual retry fires immediately; never let prior turns cancel it early.
                    j["timer_condition"] = "never"
                j["next_fire_epoch"] = now - 0.1
                j["next_fire_at"] = now_iso(now)
                j["updated_at_epoch"] = now
                updated = json.loads(json.dumps(j))
                break
    if updated is not None:
        ensure_daemon_running(timer_dir)
    return updated


def dismiss_attention(job_id: str, timer_dir: Path | None = None) -> dict | None:
    """Clear the persistent attention alert flag on a job."""
    now = time.time()
    updated = None
    with locked_store(timer_dir) as store:
        for j in store["jobs"]:
            if j["id"] == job_id and j.get("attention_required"):
                j["attention_required"] = False
                j.pop("attention_reason", None)
                j["updated_at_epoch"] = now
                updated = json.loads(json.dumps(j))
                break
    return updated


def _has_gui_display() -> bool:
    if os.name == "nt" or sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def get_hud_status(timer_dir: Path | None = None) -> dict:
    tdir = timer_dir or get_timer_dir()
    pid_file = tdir / "hud.pid"
    pid = None
    if pid_file.is_file():
        try:
            pid = int(json.loads(pid_file.read_text(encoding="utf-8")).get("pid", 0))
        except Exception:
            pass
    alive = bool(pid and is_pid_alive(pid))
    return {"running": alive, "pid": pid if alive else None}


def ensure_hud_running(timer_dir: Path | None = None) -> dict:
    """Spawn detached desktop countdown HUD if enabled and GUI display is available."""
    if os.environ.get("CODEX_TIMER_HUD", "1").strip() in ("0", "false", "False", "no"):
        return {"running": False, "pid": None, "disabled": True}
    if not _has_gui_display():
        return {"running": False, "pid": None, "headless": True}

    tdir = timer_dir or get_timer_dir()
    st = get_hud_status(tdir)
    if st["running"]:
        return st

    hud_script = Path(__file__).resolve().parent / "timer_hud.py"
    if not hud_script.is_file():
        return {"running": False, "pid": None}

    exe = sys.executable
    if os.name == "nt":
        pyw = Path(sys.executable).with_name("pythonw.exe")
        if pyw.is_file():
            exe = str(pyw)

    env = os.environ.copy()
    env["CODEX_TIMER_DIR"] = str(tdir)
    env["CODEX_HOME"] = str(get_codex_home())

    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
        "cwd": str(Path.home()),
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        kwargs["start_new_session"] = True

    try:
        subprocess.Popen([exe, "-B", str(hud_script)], **kwargs)
    except OSError:
        return {"running": False, "pid": None}
    return get_hud_status(tdir)
