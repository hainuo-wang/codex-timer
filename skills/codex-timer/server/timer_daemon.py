"""Detached persistent scheduler daemon for codex-timer.

Runs as a single background instance per CODEX_TIMER_DIR (pythonw.exe on Windows).
Monitors persisted timers/crons using wall-clock time (resilient across PC sleep),
evaluates early-cancellation TimerConditions, and delivers wakeup prompts via
official `codex queue --thread <id> --resume --message <prompt>`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import threading
import time

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import timer_core as core  # noqa: E402

if os.name == "nt":
    import msvcrt
else:
    import fcntl


IDLE_EXIT_SECONDS = float(os.environ.get("CODEX_TIMER_IDLE_EXIT_S", "600"))
TICK_SECONDS = float(os.environ.get("CODEX_TIMER_TICK_S", "0.5"))
DELIVERY_CONFIRM_WINDOW_S = float(os.environ.get("CODEX_TIMER_CONFIRM_S", "25"))
CANCEL_GRACE_S = float(os.environ.get("CODEX_TIMER_CANCEL_GRACE_S", "8.0"))
CRON_BREAKER_THRESHOLD = int(os.environ.get("CODEX_TIMER_CRON_BREAKER", "2"))
STALE_FIRING_RECOVERY_S = 30.0


def log_line(timer_dir: Path, msg: str) -> None:
    try:
        log_path = timer_dir / "daemon.log"
        # Simple size cap at ~2 MB
        if log_path.is_file() and log_path.stat().st_size > 2 * 1024 * 1024:
            old = log_path.read_bytes()[-512 * 1024 :]
            log_path.write_bytes(old)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"[{core.now_iso()}] {msg}\n")
    except OSError:
        pass


def acquire_singleton(timer_dir: Path, retry_if_exiting_s: float = 1.0):
    """Hold an OS lock on daemon.lock for the lifetime of the daemon."""
    timer_dir.mkdir(parents=True, exist_ok=True)
    lock_path = timer_dir / "daemon.lock"
    f = open(lock_path, "a+b")
    deadline = time.monotonic() + max(0.0, retry_if_exiting_s)
    acquired = False
    while True:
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
            acquired = True
            break
        except OSError:
            # If another daemon is live (daemon.pid exists & alive), exit immediately.
            # Only retry briefly when daemon.pid is already gone (old daemon mid-teardown).
            if core.get_daemon_status(timer_dir)["running"] or time.monotonic() >= deadline:
                break
            time.sleep(0.03)
    if not acquired:
        f.close()
        return None
    core.write_atomic_bytes(
        timer_dir / "daemon.pid",
        json.dumps({"pid": os.getpid(), "started_at": core.now_iso()}, ensure_ascii=True).encode("utf-8"),
    )
    return f


_ROLLOUT_TAIL_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}
_EVENTS_CACHE: dict[str, tuple[tuple[int, int], list[dict]]] = {}


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _inspect_rollout_cached(rpath: Path) -> dict:
    key = str(rpath)
    sig = _stat_sig(rpath)
    if sig is None:
        _ROLLOUT_TAIL_CACHE.pop(key, None)
        return {}
    cached = _ROLLOUT_TAIL_CACHE.get(key)
    if cached and cached[0] == sig:
        return cached[1]
    info = core.inspect_rollout_tail(rpath)
    if len(_ROLLOUT_TAIL_CACHE) > 64:
        _ROLLOUT_TAIL_CACHE.clear()
    _ROLLOUT_TAIL_CACHE[key] = (sig, info)
    return info


def read_hook_events_since(timer_dir: Path, since_epoch: float) -> list[dict]:
    events_path = timer_dir / "events.jsonl"
    sig = _stat_sig(events_path)
    if sig is None:
        return []
    key = str(events_path)
    cached = _EVENTS_CACHE.get(key)
    if cached and cached[0] == sig:
        all_events = cached[1]
    else:
        all_events = []
        try:
            for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]:
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                all_events.append(ev)
        except OSError:
            return []
        _EVENTS_CACHE[key] = (sig, all_events)
    return [ev for ev in all_events if float(ev.get("ts", 0)) > since_epoch]


def check_early_cancel(timer_dir: Path, job: dict) -> str | None:
    """Return cancellation reason if TimerCondition was triggered early, else None."""
    if job.get("kind") != "timer":
        return None
    cond = (job.get("timer_condition") or "never").strip()
    if not cond or cond == "never":
        return None

    created_ep = float(job.get("created_at_epoch", 0))
    tid = job.get("thread_id")

    # 1. Check optional hook events (UserPromptSubmit / SubagentStop)
    for ev in read_hook_events_since(timer_dir, created_ep):
        ev_sid = ev.get("session_id")
        ev_name = ev.get("hook_event_name") or ""
        sender = str(ev.get("sender_id") or ev.get("agent_id") or ev.get("subagent_id") or "")
        if cond == "any":
            if ev_sid == tid and ev_name == "SubagentStop":
                return "Cancelled early by SubagentStop hook event"
            if ev_sid == tid and ev_name == "UserPromptSubmit":
                if ev.get("is_timer_wakeup"):
                    continue  # Sibling timer/cron wakeup — never cancel other pending timers!
                # If prompt text wasn't provided in hook payload and we have rollout_path,
                # defer to rollout check below which inspects the actual UserMessage text.
                if not ev.get("has_prompt_text") and job.get("rollout_path"):
                    continue
                return "Cancelled early by UserPromptSubmit hook event"
        else:
            if sender == cond or (ev_sid == cond and ev_name in ("SubagentStop", "Stop")):
                return f"Cancelled early by matching sender {cond}"

    # 2. Zero-hook rollout check for TimerCondition == "any":
    #    detect a brand-new manual user turn strictly after created_at_epoch.
    #    Sibling timer/cron wakeups ([Timer Fired | / [Cron Fired |) advance baseline without cancelling!
    if cond == "any" and job.get("rollout_path"):
        rpath = Path(job["rollout_path"])
        if rpath.is_file():
            baseline_ts = str(job.get("baseline_last_task_started_ts") or "")
            baseline_tid = str(job.get("baseline_turn_id") or "")
            info = _inspect_rollout_cached(rpath)
            cur_ts = info.get("last_task_started_ts") or ""
            cur_tid = info.get("last_turn_id") or ""
            cur_ts_ep = core.parse_iso_epoch(cur_ts)
            strictly_after_create = cur_ts_ep is not None and cur_ts_ep > (created_ep + 0.5)
            new_ts = bool(cur_ts and (not baseline_ts or cur_ts > baseline_ts) and strictly_after_create)
            new_tid = bool(baseline_tid and cur_tid and cur_tid != baseline_tid and (cur_ts_ep is None or cur_ts_ep > created_ep + 0.5))
            if new_ts or new_tid:
                user_text = info.get("last_user_text") or ""
                user_ts_ep = core.parse_iso_epoch(info.get("last_user_ts") or "")
                user_belongs_to_new_turn = bool(
                    user_text
                    and user_ts_ep is not None
                    and (cur_ts_ep is None or user_ts_ep >= cur_ts_ep - 1.0)
                    and user_ts_ep > (created_ep + 0.5)
                )
                if user_belongs_to_new_turn:
                    if core.is_timer_wakeup_text(user_text):
                        # Sibling timer/cron fired on this same thread: absorb its turn baseline and stay armed!
                        job["baseline_last_task_started_ts"] = cur_ts
                        if cur_tid:
                            job["baseline_turn_id"] = cur_tid
                        job.pop("_cancel_probe_since", None)
                        return None
                    return "Cancelled early: manual user turn started on thread before timer expiration"

                # UserMessage line may not be flushed yet right after task_started; wait brief grace window.
                now = time.time()
                first_seen = float(job.get("_cancel_probe_since") or 0.0)
                if first_seen <= 0.0:
                    job["_cancel_probe_since"] = now
                    return None
                if now - first_seen < CANCEL_GRACE_S:
                    return None
                return "Cancelled early: new turn started on thread before timer expiration"

    return None


def recover_stale_firing_jobs(timer_dir: Path) -> int:
    """Recover jobs left stuck in 'firing' after an unclean crash or power loss."""
    recovered = 0
    now = time.time()
    with core.locked_store(timer_dir) as store:
        for job in store["jobs"]:
            if job.get("status") != "firing":
                continue
            updated = float(job.get("updated_at_epoch") or job.get("created_at_epoch") or 0)
            if now - updated < STALE_FIRING_RECOVERY_S:
                continue
            deliveries = job.get("deliveries") or []
            if deliveries and deliveries[-1].get("ok"):
                job["status"] = "fired"
            elif now - updated <= 86400:
                job["status"] = "scheduled"
                job["next_fire_epoch"] = now
                job["next_fire_at"] = core.now_iso(now)
            else:
                job["status"] = "failed"
                job["attention_required"] = True
                job["attention_reason"] = "Daemon interrupted while firing (>24h ago)"
            job["updated_at_epoch"] = now
            recovered += 1
            log_line(timer_dir, f"recovered stale firing job={job['id']} -> status={job['status']}")
    return recovered


def _deliver_job_worker(timer_dir: Path, job_snapshot: dict, fire_epoch: float, intended_fire_epoch: float) -> None:
    job_id = job_snapshot["id"]
    thread_id = job_snapshot["thread_id"]
    rollout_path = Path(job_snapshot["rollout_path"]) if job_snapshot.get("rollout_path") else None
    size_before = rollout_path.stat().st_size if (rollout_path and rollout_path.is_file()) else 0
    info_before = core.inspect_rollout_tail(rollout_path) if (rollout_path and rollout_path.is_file()) else {}
    ts_before = str(info_before.get("last_task_started_ts") or "")
    tid_before = str(info_before.get("last_turn_id") or "")
    late_by = max(0, int(round(fire_epoch - intended_fire_epoch))) if intended_fire_epoch > 0 else 0

    msg = core.format_wakeup_message(job_snapshot, fire_epoch, late_by_seconds=late_by)
    res = None
    backoffs = (0.0, 2.0, 5.0)
    for attempt, delay in enumerate(backoffs, 1):
        if delay > 0:
            time.sleep(delay)
        try:
            res = core.invoke_codex_queue(thread_id, msg)
        except Exception as exc:
            res = {"ok": False, "returncode": -1, "stderr": f"{type(exc).__name__}: {exc}"}
        if res.get("ok"):
            break
        log_line(timer_dir, f"job={job_id} attempt={attempt} queue failed: {res.get('stderr')}")

    delivery_entry = {
        "scheduled_for": core.now_iso(intended_fire_epoch) if intended_fire_epoch > 0 else None,
        "fired_at": core.now_iso(fire_epoch),
        "fired_at_epoch": fire_epoch,
        "late_by_seconds": late_by,
        "ok": bool(res and res.get("ok")),
        "returncode": res.get("returncode") if res else -1,
        "queue_message_id": res.get("queue_message_id") if res else None,
        "stderr": res.get("stderr", "") if res else "",
        "delivery_confirmed": None,
        "confirmed_delay_s": None,
    }

    # Persist immediate queue outcome
    failed_breaker_tripped = False
    with core.locked_store(timer_dir) as store:
        for j in store["jobs"]:
            if j["id"] == job_id:
                j.setdefault("deliveries", []).append(delivery_entry)
                j["deliveries"] = j["deliveries"][-20:]
                j["last_fired_at"] = delivery_entry["fired_at"]
                j["last_late_by_seconds"] = late_by
                j["updated_at_epoch"] = time.time()
                if j["kind"] == "timer":
                    j["status"] = "fired" if delivery_entry["ok"] else "failed"
                if not delivery_entry["ok"]:
                    j["last_error"] = delivery_entry["stderr"]
                    j["attention_required"] = True
                    j["attention_reason"] = f"codex queue failed (rc={delivery_entry['returncode']})"
                    unconf = int(j.get("consecutive_unconfirmed", 0)) + 1
                    j["consecutive_unconfirmed"] = unconf
                    if (
                        j.get("kind") == "cron"
                        and j.get("status") == "scheduled"
                        and CRON_BREAKER_THRESHOLD > 0
                        and unconf >= CRON_BREAKER_THRESHOLD
                    ):
                        j["status"] = "paused_unpicked"
                        j["attention_reason"] = (
                            f"Auto-paused after {unconf} consecutive failed cron deliveries (rc={delivery_entry['returncode']})"
                        )
                        failed_breaker_tripped = True
                break

    log_line(
        timer_dir,
        f"job={job_id} thread={thread_id} kind={job_snapshot['kind']} ok={delivery_entry['ok']} "
        f"late_s={late_by} qmsg={delivery_entry['queue_message_id']} breaker_tripped={failed_breaker_tripped}",
    )

    if not delivery_entry["ok"]:
        core.send_os_notification(
            f"codex-timer: {'Cron auto-paused' if failed_breaker_tripped else 'Delivery failed'} ({job_id})",
            f"Failed to queue wakeup for thread {thread_id[:8]}: {delivery_entry['stderr'][:120]}",
        )
        core.ensure_hud_running(timer_dir)
        return

    # Non-blocking confirmation check: observe whether Codex Desktop picked up the queued turn
    if rollout_path and rollout_path.is_file() and DELIVERY_CONFIRM_WINDOW_S > 0:
        t0 = time.monotonic()
        confirmed = False
        poll_steps = (0.25, 0.5, 1.0)
        poll_idx = 0
        while time.monotonic() - t0 < DELIVERY_CONFIRM_WINDOW_S:
            step = poll_steps[min(poll_idx, len(poll_steps) - 1)]
            poll_idx += 1
            time.sleep(step)
            try:
                cur_size = rollout_path.stat().st_size
                if cur_size > size_before:
                    info = core.inspect_rollout_tail(rollout_path)
                    cur_ts = str(info.get("last_task_started_ts") or "")
                    cur_tid = str(info.get("last_turn_id") or "")
                    # Read ONLY newly appended bytes when matching job_id so historical
                    # schedule() tool responses or prior cron ticks cannot false-confirm pickup.
                    appended_text = ""
                    try:
                        with open(rollout_path, "rb") as rf:
                            rf.seek(size_before)
                            appended_text = rf.read(min(cur_size - size_before, 262144)).decode("utf-8", errors="replace")
                    except OSError:
                        pass
                    if (
                        (cur_ts and cur_ts > ts_before)
                        or (tid_before and cur_tid and cur_tid != tid_before)
                        or (job_id in appended_text)
                    ):
                        confirmed = True
                        break
            except OSError:
                break
        delay_s = round(time.monotonic() - t0, 1) if confirmed else None
        breaker_tripped = False
        with core.locked_store(timer_dir) as store:
            for j in store["jobs"]:
                if j["id"] == job_id and j.get("deliveries"):
                    target_deliv = None
                    for d in reversed(j["deliveries"]):
                        if d.get("fired_at_epoch") == fire_epoch:
                            target_deliv = d
                            break
                    if target_deliv is None:
                        target_deliv = j["deliveries"][-1]
                    target_deliv["delivery_confirmed"] = confirmed
                    target_deliv["confirmed_delay_s"] = delay_s
                    j["updated_at_epoch"] = time.time()
                    if confirmed:
                        j["consecutive_unconfirmed"] = 0
                        j["attention_required"] = False
                        j.pop("attention_reason", None)
                    else:
                        unconf = int(j.get("consecutive_unconfirmed", 0)) + 1
                        j["consecutive_unconfirmed"] = unconf
                        j["attention_required"] = True
                        j["attention_reason"] = (
                            f"Queued, but Codex Desktop did not start turn within {int(DELIVERY_CONFIRM_WINDOW_S)}s"
                        )
                        if (
                            j.get("kind") == "cron"
                            and j.get("status") == "scheduled"
                            and CRON_BREAKER_THRESHOLD > 0
                            and unconf >= CRON_BREAKER_THRESHOLD
                        ):
                            j["status"] = "paused_unpicked"
                            j["attention_reason"] = (
                                f"Auto-paused after {unconf} consecutive unpicked cron wakeups to avoid queue storm"
                            )
                            breaker_tripped = True
                    break
        log_line(
            timer_dir,
            f"job={job_id} desktop_pickup_confirmed={confirmed} delay_s={delay_s} breaker_tripped={breaker_tripped}",
        )
        if not confirmed:
            short_tid = thread_id[:8] if len(thread_id) > 8 else thread_id
            preview = core._compact_preview(str(job_snapshot.get("prompt") or ""), max_len=60)
            if breaker_tripped:
                title = f"codex-timer: Cron auto-paused ({job_id})"
                body = f"Paused cron on thread {short_tid} ({preview}) after {CRON_BREAKER_THRESHOLD} unpicked wakeups. Click Resume in HUD when ready."
            else:
                title = f"codex-timer: Wakeup pending ({job_id})"
                body = f"Queued for thread {short_tid} ({preview}), but Codex Desktop has not picked it up after {int(DELIVERY_CONFIRM_WINDOW_S)}s. Open/resume the thread."
            notified = core.send_os_notification(title, body)
            log_line(timer_dir, f"job={job_id} unconfirmed_os_notification_sent={notified}")
            core.ensure_hud_running(timer_dir)


def run_daemon(timer_dir: Path, startup_check: bool = False) -> int:
    if startup_check:
        # Fast exit on OS logon when no pending/recoverable jobs exist
        store0 = core.load_store(timer_dir)
        jobs0 = store0.get("jobs") or []
        needs_work = any(
            j.get("status") in ("scheduled", "firing", "paused", "paused_unpicked") or j.get("attention_required")
            for j in jobs0
        )
        if not needs_work:
            return 0

    lock_handle = acquire_singleton(timer_dir)
    if lock_handle is None:
        return 0  # Another daemon already owns this timer_dir

    log_line(timer_dir, f"daemon started pid={os.getpid()} startup_check={startup_check}")
    recover_stale_firing_jobs(timer_dir)
    idle_since: float | None = None
    in_flight: list[threading.Thread] = []
    jobs_path = timer_dir / "jobs.json"
    events_path = timer_dir / "events.jsonl"
    last_jobs_sig: tuple[int, int] | None = None
    last_events_sig: tuple[int, int] | None = None
    watched_rollouts: dict[Path, tuple[int, int] | None] = {}
    next_due_epoch: float = 0.0
    has_probe_pending = False
    cached_has_active = False
    cached_has_hud_work = False

    try:
        while True:
            try:
                in_flight = [t for t in in_flight if t.is_alive()]
                now = time.time()
                cur_jobs_sig = _stat_sig(jobs_path)
                cur_events_sig = _stat_sig(events_path)
                rollout_changed = any(_stat_sig(rp) != prev for rp, prev in watched_rollouts.items())
                needs_scan = (
                    last_jobs_sig is None
                    or cur_jobs_sig != last_jobs_sig
                    or cur_events_sig != last_events_sig
                    or rollout_changed
                    or has_probe_pending
                    or (cached_has_active and now >= next_due_epoch)
                )

                to_fire: list[tuple[dict, float, float]] = []
                has_active = cached_has_active
                has_hud_work = cached_has_hud_work

                if needs_scan:
                    has_active = False
                    has_hud_work = False
                    has_probe_pending = False
                    next_due_epoch = float("inf")
                    new_watched: dict[Path, tuple[int, int] | None] = {}

                    with core.locked_store(timer_dir) as store:
                        now = time.time()
                        for job in store["jobs"]:
                            if not isinstance(job, dict):
                                continue
                            if job.get("attention_required") or job.get("status") in ("paused", "paused_unpicked"):
                                has_hud_work = True
                            if job.get("status") != "scheduled":
                                continue
                            try:
                                job_id = job.get("id")
                                kind = job.get("kind")
                                if not job_id or kind not in ("timer", "cron") or not job.get("thread_id"):
                                    raise ValueError(f"missing required job fields (id={job_id!r}, kind={kind!r})")

                                # 1. Check early cancellation condition
                                reason = check_early_cancel(timer_dir, job)
                                if reason:
                                    job["status"] = "cancelled_early"
                                    job["cancel_reason"] = reason
                                    job["updated_at_epoch"] = now
                                    log_line(timer_dir, f"job={job_id} {reason}")
                                    continue

                                next_fire = float(job.get("next_fire_epoch") or 0)
                                if now >= next_fire:
                                    job["fire_count"] = int(job.get("fire_count", 0)) + 1
                                    job["updated_at_epoch"] = now
                                    snap = json.loads(json.dumps(job))
                                    if kind == "timer":
                                        job["status"] = "firing"
                                    else:
                                        max_it = job.get("max_iterations")
                                        if max_it is not None and job["fire_count"] >= int(max_it):
                                            job["status"] = "completed"
                                            job["next_fire_epoch"] = None
                                            job["next_fire_at"] = None
                                        else:
                                            nxt = core.next_cron_epoch(
                                                job["cron_expression"],
                                                after_epoch=now,
                                                exact_timing=bool(job.get("exact_timing", False)),
                                                jitter_seed=job_id,
                                            )
                                            job["next_fire_epoch"] = nxt
                                            job["next_fire_at"] = core.now_iso(nxt)
                                            has_active = True
                                            next_due_epoch = min(next_due_epoch, nxt)
                                    to_fire.append((snap, now, next_fire))
                                else:
                                    has_active = True
                                    next_due_epoch = min(next_due_epoch, next_fire)
                                    if job.get("_cancel_probe_since"):
                                        has_probe_pending = True
                                    if kind == "timer" and (job.get("timer_condition") or "never") != "never" and job.get("rollout_path"):
                                        rp = Path(job["rollout_path"])
                                        cached_entry = _ROLLOUT_TAIL_CACHE.get(str(rp))
                                        new_watched[rp] = cached_entry[0] if cached_entry else _stat_sig(rp)
                            except Exception as job_exc:
                                job["status"] = "failed"
                                job["attention_required"] = True
                                job["attention_reason"] = f"Invalid job entry: {job_exc}"
                                job["updated_at_epoch"] = now
                                has_hud_work = True
                                log_line(timer_dir, f"job={job.get('id')} isolated malformed job: {job_exc}")

                    last_jobs_sig = _stat_sig(jobs_path)
                    last_events_sig = cur_events_sig
                    watched_rollouts = new_watched
                    cached_has_active = has_active
                    cached_has_hud_work = has_hud_work

                for snap, fire_ep, intended_ep in to_fire:
                    t = threading.Thread(
                        target=_deliver_job_worker,
                        args=(timer_dir, snap, fire_ep, intended_ep),
                        daemon=False,
                    )
                    t.start()
                    in_flight.append(t)

                if has_active or in_flight:
                    idle_since = None
                    if needs_scan and (has_active or has_hud_work):
                        core.ensure_hud_running(timer_dir)
                else:
                    if needs_scan and has_hud_work:
                        core.ensure_hud_running(timer_dir)
                    if idle_since is None:
                        idle_since = time.monotonic()
                    elif time.monotonic() - idle_since >= IDLE_EXIT_SECONDS:
                        # Race-free idle exit: verify 0 scheduled/firing jobs AND remove daemon.pid
                        # atomically under jobs.lock so a concurrent schedule() always sees either
                        # this daemon aborting exit or daemon.pid gone so it spawns a replacement.
                        should_exit = False
                        with core.locked_store(timer_dir) as final_store:
                            still_active = any(
                                j.get("status") in ("scheduled", "firing")
                                for j in final_store.get("jobs") or []
                            )
                            if not still_active:
                                should_exit = True
                                try:
                                    pid_file = timer_dir / "daemon.pid"
                                    if pid_file.is_file():
                                        pid_file.unlink()
                                except OSError:
                                    pass
                        if should_exit:
                            log_line(timer_dir, f"daemon idle for {IDLE_EXIT_SECONDS}s with 0 active jobs; exiting cleanly")
                            break
                        # A new job arrived right at the exit boundary; keep running!
                        idle_since = None
                        last_jobs_sig = None
            except Exception as exc:
                log_line(timer_dir, f"daemon tick error (continuing): {type(exc).__name__}: {exc}")

            time.sleep(TICK_SECONDS)
    finally:
        for t in in_flight:
            t.join(timeout=30.0)
        try:
            pid_file = timer_dir / "daemon.pid"
            if pid_file.is_file():
                pid_file.unlink()
        except OSError:
            pass
        try:
            lock_handle.close()
        except OSError:
            pass
    return 0


def parse_cli_args(argv: list[str]) -> tuple[bool, Path | None]:
    startup_check = False
    codex_home: Path | None = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--startup-check":
            startup_check = True
        elif arg == "--codex-home" and i + 1 < len(argv):
            codex_home = Path(argv[i + 1]).expanduser().resolve()
            i += 1
        elif arg.startswith("--codex-home="):
            codex_home = Path(arg.split("=", 1)[1]).expanduser().resolve()
        i += 1
    return startup_check, codex_home


if __name__ == "__main__":
    _startup_check, _codex_home = parse_cli_args(sys.argv[1:])
    if _codex_home is not None:
        os.environ["CODEX_HOME"] = str(_codex_home)
    raise SystemExit(run_daemon(core.get_timer_dir(), startup_check=_startup_check))
