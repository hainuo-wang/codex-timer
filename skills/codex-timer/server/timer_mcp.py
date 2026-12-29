"""Stdio MCP server exposing Antigravity-style timer & cron scheduling for Codex.

Standard library only. Persists jobs in ~/.codex/timers/jobs.json and delegates
wall-clock waiting + `codex queue --thread <id> --resume` wakeup to the detached
background `timer_daemon.py` process.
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

# Keep MCP protocol stdout strictly clean before importing helpers.
PROTO_IN = sys.stdin.buffer
PROTO_OUT = sys.stdout.buffer
PROTO_LOCK = threading.Lock()
sys.stdout = sys.stderr

import timer_core as core  # noqa: E402

SERVER_NAME = "codex-timer"
SERVER_VERSION = "1.3.7"
SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INSTRUCTIONS = (
    "codex-timer provides non-blocking one-shot timers and cron wakeups for Codex. "
    "Whenever you need to wait for a training run, evaluation, build, CI, or periodic check, "
    "ALWAYS call `schedule` and immediately end your turn (zero token burn while waiting). "
    "Never use `clock.sleep` or shell `sleep` as a timer. "
    "When woken by a `[Timer Fired | id=...]` message that asks to call `schedule_claim`, "
    "call `schedule_claim(job_id=...)` first to retrieve the full task instructions."
)


def _summarize_job(job: dict, now: float) -> dict:
    nxt = job.get("next_fire_epoch")
    rem = max(0, int(round(float(nxt) - now))) if (nxt is not None and job.get("status") == "scheduled") else None
    out = {
        "id": job["id"],
        "kind": job["kind"],
        "status": job["status"],
        "thread_id": job["thread_id"],
        "prompt": job["prompt"],
        "created_at": job.get("created_at"),
        "next_fire_at": job.get("next_fire_at"),
        "remaining_seconds": rem,
        "fire_count": job.get("fire_count", 0),
    }
    if job["kind"] == "timer":
        out["duration_seconds"] = job.get("duration_seconds")
        out["timer_condition"] = job.get("timer_condition", "never")
    else:
        out["cron_expression"] = job.get("cron_expression")
        out["exact_timing"] = bool(job.get("exact_timing", False))
        out["is_daemon"] = bool(job.get("is_daemon", False))
        if job.get("max_iterations") is not None:
            out["max_iterations"] = job["max_iterations"]
    if job.get("cancel_reason"):
        out["cancel_reason"] = job["cancel_reason"]
    if job.get("attention_required"):
        out["attention_required"] = True
        out["attention_reason"] = job.get("attention_reason")
    if job.get("last_late_by_seconds"):
        out["last_late_by_seconds"] = job["last_late_by_seconds"]
    if job.get("last_error"):
        out["last_error"] = job["last_error"]
    if job.get("deliveries"):
        out["last_delivery"] = job["deliveries"][-1]
    return out


def tool_schedule(args: dict) -> dict:
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("'prompt' is required and cannot be empty")

    dur = args.get("duration_seconds")
    cron_expr = args.get("cron_expression")
    if isinstance(cron_expr, str) and not cron_expr.strip():
        cron_expr = None
    if isinstance(dur, str) and not dur.strip():
        dur = None
    if (dur is None) == (cron_expr is None):
        raise ValueError("Specify exactly one of 'duration_seconds' (one-shot timer) or 'cron_expression' (recurring cron)")

    now = time.time()
    job_id = core.make_job_id()
    replace_existing = bool(args.get("replace_existing", False))
    explicit_tid = args.get("thread_id")
    cwd_hint = args.get("cwd")

    thread_id, rollout_path, resolved_via, ambiguous = core.resolve_calling_thread_detailed(
        explicit_tid,
        prompt_hint=prompt,
        cwd_hint=cwd_hint,
    )
    if not thread_id:
        raise RuntimeError(
            "Could not automatically resolve the current Codex thread_id. "
            "Pass 'thread_id' explicitly (UUID or exact session name)."
        )

    baseline_ts = ""
    baseline_turn_id = ""
    project_name = ""
    if rollout_path and rollout_path.is_file():
        rinfo = core.inspect_rollout_tail(rollout_path)
        baseline_ts = str(rinfo.get("last_task_started_ts") or "")
        baseline_turn_id = str(rinfo.get("last_turn_id") or "")
        if rinfo.get("cwd"):
            project_name = Path(str(rinfo["cwd"])).name

    if dur is not None:
        if isinstance(dur, bool):
            raise ValueError("'duration_seconds' must be a positive integer")
        duration_seconds = int(dur)
        if duration_seconds < 1 or duration_seconds > 30 * 86400:
            raise ValueError("'duration_seconds' must be between 1 and 2592000 (30 days)")
        timer_condition = str(args.get("timer_condition") or "any").strip() or "any"
        inline_prompt = bool(args.get("inline_prompt", False))
        next_fire = now + duration_seconds
        job = {
            "id": job_id,
            "kind": "timer",
            "status": "scheduled",
            "thread_id": thread_id,
            "project_name": project_name,
            "thread_resolved_via": resolved_via,
            "rollout_path": str(rollout_path) if rollout_path else None,
            "baseline_last_task_started_ts": baseline_ts,
            "baseline_turn_id": baseline_turn_id,
            "prompt": prompt,
            "inline_prompt": inline_prompt,
            "duration_seconds": duration_seconds,
            "timer_condition": timer_condition,
            "is_daemon": False,
            "created_at": core.now_iso(now),
            "created_at_epoch": now,
            "updated_at_epoch": now,
            "next_fire_epoch": next_fire,
            "next_fire_at": core.now_iso(next_fire),
            "fire_count": 0,
            "deliveries": [],
        }
    else:
        cron_str = str(cron_expr).strip()
        spec = core.parse_cron(cron_str)  # validate syntax upfront
        exact_timing = bool(args.get("exact_timing", False))
        is_daemon = bool(args.get("is_daemon", False))
        inline_prompt = bool(args.get("inline_prompt", False))
        max_it = args.get("max_iterations")
        if isinstance(max_it, str) and not max_it.strip():
            max_it = None
        if max_it is not None:
            if isinstance(max_it, bool) or int(max_it) < 1:
                raise ValueError("'max_iterations' must be a positive integer")
            max_it = int(max_it)
        next_fire = core.next_cron_epoch(
            spec["expression"],
            after_epoch=now,
            exact_timing=exact_timing,
            jitter_seed=job_id,
        )
        job = {
            "id": job_id,
            "kind": "cron",
            "status": "scheduled",
            "thread_id": thread_id,
            "project_name": project_name,
            "thread_resolved_via": resolved_via,
            "rollout_path": str(rollout_path) if rollout_path else None,
            "baseline_last_task_started_ts": baseline_ts,
            "baseline_turn_id": baseline_turn_id,
            "prompt": prompt,
            "inline_prompt": inline_prompt,
            "cron_expression": spec["expression"],
            "exact_timing": exact_timing,
            "is_daemon": is_daemon,
            "max_iterations": max_it,
            "created_at": core.now_iso(now),
            "created_at_epoch": now,
            "updated_at_epoch": now,
            "next_fire_epoch": next_fire,
            "next_fire_at": core.now_iso(next_fire),
            "fire_count": 0,
            "deliveries": [],
        }

    cancelled_ids: list[str] = []
    with core.locked_store() as store:
        if replace_existing:
            for existing in store["jobs"]:
                if (
                    existing.get("status") == "scheduled"
                    and existing.get("thread_id") == thread_id
                    and not existing.get("is_daemon")
                ):
                    existing["status"] = "cancelled"
                    existing["cancel_reason"] = f"Replaced by {job_id}"
                    existing["updated_at_epoch"] = now
                    cancelled_ids.append(existing["id"])
        store["jobs"].append(job)

    daemon = core.ensure_daemon_running()
    core.ensure_hud_running()
    resp = {
        "ok": True,
        "job": _summarize_job(job, now),
        "thread_resolved_via": resolved_via,
        "replaced_job_ids": cancelled_ids,
        "daemon": daemon,
        "instruction": (
            "Timer scheduled in background daemon. End your turn now (make no further tool calls) "
            "to wait with zero token usage; this conversation will wake up automatically when it fires."
        ),
    }
    if ambiguous:
        resp["ambiguous_active_threads"] = ambiguous
        resp["warning"] = (
            "Multiple concurrent mid-turn threads were detected in the same directory; "
            "verify job.thread_id or pass thread_id explicitly if this bound to the wrong session."
        )
    return resp


def tool_schedule_list(args: dict) -> dict:
    include_finished = bool(args.get("include_finished", False))
    filter_tid = (args.get("thread_id") or "").strip() or None
    now = time.time()
    store = core.load_store()
    jobs = store.get("jobs") or []
    result_jobs = []
    for j in jobs:
        if filter_tid and j.get("thread_id") != filter_tid:
            continue
        if not include_finished and j.get("status") not in ("scheduled", "firing", "paused", "paused_unpicked") and not j.get("attention_required"):
            continue
        result_jobs.append(_summarize_job(j, now))
    result_jobs.sort(key=lambda x: (x["status"] != "scheduled", x.get("next_fire_at") or "9999"))
    return {
        "ok": True,
        "count": len(result_jobs),
        "jobs": result_jobs,
        "daemon": core.get_daemon_status(),
    }


def tool_schedule_cancel(args: dict) -> dict:
    job_id = (args.get("job_id") or "").strip() or None
    action = str(args.get("action") or "cancel").strip().lower()
    all_for_thread = bool(args.get("all_for_thread", False))
    include_daemons = bool(args.get("include_daemons", False))
    explicit_tid = args.get("thread_id")

    if action in ("pause", "resume", "dismiss_alert"):
        if not job_id:
            raise ValueError(f"'job_id' is required for action={action!r}")
        if action == "pause":
            res = core.pause_job(job_id)
        elif action == "resume":
            res = core.resume_job(job_id)
        else:
            res = core.dismiss_attention(job_id)
        if res is None:
            raise KeyError(f"Job not found or not eligible for {action}: {job_id}")
        return {"ok": True, "action": action, "job": _summarize_job(res, time.time())}

    if action != "cancel":
        raise ValueError(f"Unsupported action: {action!r} (expected cancel, pause, resume, dismiss_alert)")

    if not job_id and not all_for_thread:
        raise ValueError("Provide either 'job_id' or set 'all_for_thread=true'")

    target_tid = None
    if all_for_thread:
        target_tid, _, _ = core.resolve_calling_thread(explicit_tid)
        if not target_tid:
            raise RuntimeError("Could not resolve thread_id for 'all_for_thread=true'; pass 'thread_id' explicitly.")

    now = time.time()
    cancelled: list[str] = []
    with core.locked_store() as store:
        for j in store["jobs"]:
            if j.get("status") not in ("scheduled", "paused", "paused_unpicked"):
                continue
            if job_id and j["id"] == job_id:
                j["status"] = "cancelled"
                j["cancel_reason"] = "Cancelled via schedule_cancel"
                j["attention_required"] = False
                j["updated_at_epoch"] = now
                cancelled.append(j["id"])
            elif all_for_thread and j.get("thread_id") == target_tid:
                if j.get("is_daemon") and not include_daemons:
                    continue
                j["status"] = "cancelled"
                j["cancel_reason"] = "Cancelled via schedule_cancel(all_for_thread=true)"
                j["attention_required"] = False
                j["updated_at_epoch"] = now
                cancelled.append(j["id"])

    return {
        "ok": True,
        "action": "cancel",
        "cancelled_ids": cancelled,
        "cancelled_count": len(cancelled),
    }


def tool_schedule_status(args: dict) -> dict:
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        raise ValueError("'job_id' is required")
    now = time.time()
    store = core.load_store()
    for j in store.get("jobs") or []:
        if j["id"] == job_id:
            summary = _summarize_job(j, now)
            summary["thread_resolved_via"] = j.get("thread_resolved_via")
            summary["rollout_path"] = j.get("rollout_path")
            summary["deliveries"] = j.get("deliveries") or []
            return {"ok": True, "job": summary, "daemon": core.get_daemon_status()}
    raise KeyError(f"Job not found: {job_id}")


def tool_schedule_claim(args: dict) -> dict:
    """Return full prompt and metadata for a fired timer/cron so chat bubbles stay compact."""
    job_id = str(args.get("job_id") or "").strip()
    if not job_id:
        raise ValueError("'job_id' is required")
    now = time.time()
    claimed_job = None
    with core.locked_store() as store:
        for j in store.get("jobs") or []:
            if j["id"] == job_id:
                j["claimed_at"] = core.now_iso(now)
                j["consecutive_unconfirmed"] = 0
                j["attention_required"] = False
                j.pop("attention_reason", None)
                j["updated_at_epoch"] = now
                claimed_job = json.loads(json.dumps(j))
                break
    if claimed_job is None:
        raise KeyError(f"Job not found: {job_id}")
    last_deliv = (claimed_job.get("deliveries") or [None])[-1] or {}
    return {
        "ok": True,
        "job_id": claimed_job["id"],
        "kind": claimed_job["kind"],
        "status": claimed_job["status"],
        "scheduled_at": claimed_job.get("created_at"),
        "scheduled_for": last_deliv.get("scheduled_for"),
        "last_fired_at": claimed_job.get("last_fired_at"),
        "late_by_seconds": last_deliv.get("late_by_seconds", claimed_job.get("last_late_by_seconds", 0)),
        "fire_count": claimed_job.get("fire_count", 0),
        "prompt": claimed_job["prompt"],
    }


TOOLS = [
    {
        "name": "schedule",
        "description": (
            "Schedule a non-blocking one-shot timer (duration_seconds) or recurring 5-field cron job "
            "(cron_expression) that automatically wakes this Codex conversation with `prompt` when it fires. "
            "Returns immediately so you can end your turn with zero token burn — never use clock.sleep or shell sleep as a timer. "
            "One-shot timers default to timer_condition='any' (auto-cancels if the user sends a manual message early, while sibling timer wakeups on the same thread do NOT cancel other timers; pass 'never' to fire regardless). "
            "Multiple concurrent timers/crons per thread are supported (leave replace_existing=false); set replace_existing=true only when replacing a single patrol loop's prior timer."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Message/instruction delivered to wake this conversation when the timer or cron fires.",
                },
                "duration_seconds": {
                    "type": "integer",
                    "description": "Seconds to wait for a one-shot timer. Mutually exclusive with cron_expression.",
                },
                "cron_expression": {
                    "type": "string",
                    "description": "Standard 5-field cron expression (e.g. '*/15 * * * *') or @hourly/@daily. Mutually exclusive with duration_seconds.",
                },
                "exact_timing": {
                    "type": "boolean",
                    "description": "Cron only. Set true to fire on exact wall-clock minute without jitter (default false).",
                },
                "max_iterations": {
                    "type": "integer",
                    "description": "Cron only. Maximum number of triggers before stopping; omit for unlimited.",
                },
                "is_daemon": {
                    "type": "boolean",
                    "description": "Cron only. Standing job that survives replace_existing / bulk thread cancellations.",
                },
                "timer_condition": {
                    "type": "string",
                    "description": "Timer only. 'any' (default: cancel early if a new user turn arrives), 'never' (fire regardless), or a sender_id.",
                },
                "inline_prompt": {
                    "type": "boolean",
                    "description": "Force embedding full prompt text in the wakeup message instead of compact 1-line schedule_claim cue (default false).",
                },
                "replace_existing": {
                    "type": "boolean",
                    "description": "If true, atomically cancel any prior non-daemon pending timers on this same thread.",
                },
                "thread_id": {
                    "type": "string",
                    "description": "Optional Codex session UUID or exact session name. Usually omit to auto-bind to the calling thread.",
                },
            },
            "required": ["prompt"],
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    {
        "name": "schedule_list",
        "description": "List active scheduled timers and cron jobs (optionally including finished history and daemon status).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {
                    "type": "string",
                    "description": "Optional filter to a specific Codex thread UUID.",
                },
                "include_finished": {
                    "type": "boolean",
                    "description": "Include recently fired, completed, cancelled, or failed jobs (default false).",
                },
            },
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "schedule_cancel",
        "description": "Cancel, pause, resume, or dismiss an alert on a timer/cron job, or cancel all active timers for the current thread.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "ID of the scheduled job (from schedule or schedule_list).",
                },
                "action": {
                    "type": "string",
                    "enum": ["cancel", "pause", "resume", "dismiss_alert"],
                    "description": "Action to perform (default: 'cancel').",
                },
                "all_for_thread": {
                    "type": "boolean",
                    "description": "If true, cancel all active non-daemon timers on the current (or specified) thread.",
                },
                "include_daemons": {
                    "type": "boolean",
                    "description": "When all_for_thread=true, also cancel standing is_daemon cron jobs (default false).",
                },
                "thread_id": {
                    "type": "string",
                    "description": "Optional thread UUID when using all_for_thread=true.",
                },
            },
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "schedule_status",
        "description": "Inspect full status and delivery history (including Desktop pickup confirmation) for a job_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "ID of the scheduled job to inspect.",
                },
            },
            "required": ["job_id"],
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "schedule_claim",
        "description": "Retrieve the full stored prompt instructions for a fired timer or cron job when woken by a compact wakeup message.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "ID of the fired timer or cron job.",
                },
            },
            "required": ["job_id"],
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
]

TOOL_HANDLERS = {
    "schedule": tool_schedule,
    "schedule_list": tool_schedule_list,
    "schedule_cancel": tool_schedule_cancel,
    "schedule_status": tool_schedule_status,
    "schedule_claim": tool_schedule_claim,
}


def send_message(payload: dict) -> None:
    line = (json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
    with PROTO_LOCK:
        PROTO_OUT.write(line)
        PROTO_OUT.flush()


def send_result(req_id, result: dict) -> None:
    send_message({"jsonrpc": "2.0", "id": req_id, "result": result})


def send_error(req_id, code: int, message: str) -> None:
    send_message({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def handle_tool_call(req_id, params: dict) -> None:
    name = params.get("name")
    arguments = params.get("arguments") or {}
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        send_error(req_id, -32602, f"Unknown tool: {name}")
        return
    try:
        data = handler(arguments)
        send_result(
            req_id,
            {
                "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
                "isError": False,
            },
        )
    except Exception as exc:
        err_payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        send_result(
            req_id,
            {
                "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}],
                "isError": True,
            },
        )


def dispatch(msg: dict) -> None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if req_id is None:
        return

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOLS else "2025-03-26"
        # Resume daemon automatically on MCP startup if persisted/crashed jobs exist,
        # and surface HUD if any pending/paused/alert items require attention.
        try:
            store = core.load_store()
            jobs = store.get("jobs") or []
            if any(j.get("status") in ("scheduled", "firing") for j in jobs):
                core.ensure_daemon_running(wait_s=1.0)
            if any(
                j.get("attention_required")
                or j.get("status") in ("scheduled", "firing", "paused", "paused_unpicked")
                for j in jobs
            ):
                core.ensure_hud_running()
        except Exception:
            pass
        send_result(
            req_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": SERVER_INSTRUCTIONS,
            },
        )
        return

    if method == "ping":
        send_result(req_id, {})
        return

    if method == "tools/list":
        send_result(req_id, {"tools": TOOLS})
        return

    if method == "tools/call":
        handle_tool_call(req_id, params)
        return

    send_error(req_id, -32601, f"Method not found: {method}")


def main() -> None:
    for raw_line in PROTO_IN:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8"))
        except Exception as exc:
            send_error(None, -32700, f"Parse error: {exc}")
            continue
        if not isinstance(msg, dict):
            send_error(None, -32600, "Invalid Request")
            continue
        try:
            dispatch(msg)
        except Exception as exc:
            req_id = msg.get("id")
            if req_id is not None:
                send_error(req_id, -32603, f"Internal error: {exc}")


if __name__ == "__main__":
    main()
