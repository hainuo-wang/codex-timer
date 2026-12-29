"""Optional Codex lifecycle hook handler for codex-timer.

Reads Codex hook JSON from stdin (SessionStart / UserPromptSubmit / PreToolUse /
SubagentStop / Stop) and records active session_id + subagent completion events
into CODEX_TIMER_DIR for instant thread binding and sender_id TimerConditions.
Always exits 0 quickly and never blocks Codex turns.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import timer_core as core  # noqa: E402


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return 0
    except Exception:
        return 0

    tdir = core.get_timer_dir()
    tdir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    sid = str(payload.get("session_id") or "").strip()
    cwd = str(payload.get("cwd") or "").strip()
    ev_name = str(payload.get("hook_event_name") or "").strip()

    if sid:
        try:
            with core.file_lock(tdir / "active_sessions.lock", timeout=2.0):
                state_path = tdir / "active_sessions.json"
                sessions: list[dict] = []
                if state_path.is_file():
                    try:
                        sessions = json.loads(state_path.read_text(encoding="utf-8")).get("sessions") or []
                    except Exception:
                        sessions = []
                sessions = [s for s in sessions if s.get("session_id") != sid and now - float(s.get("ts", 0)) < 86400]
                sessions.append({"session_id": sid, "cwd": cwd, "event": ev_name, "ts": now})
                core.write_atomic_bytes(
                    state_path,
                    json.dumps({"sessions": sessions[-30:]}, ensure_ascii=False, indent=2).encode("utf-8"),
                )
        except Exception:
            pass

    if ev_name in ("UserPromptSubmit", "SubagentStop", "Stop"):
        try:
            prompt_txt = str(payload.get("prompt") or payload.get("user_prompt") or payload.get("message") or "")
            record = {
                "ts": now,
                "hook_event_name": ev_name,
                "session_id": sid,
                "sender_id": payload.get("subagent_id") or payload.get("agent_id") or "",
                "has_prompt_text": bool(prompt_txt),
                "is_timer_wakeup": core.is_timer_wakeup_text(prompt_txt),
                "cwd": cwd,
            }
            events_path = tdir / "events.jsonl"
            with core.file_lock(tdir / "events.lock", timeout=2.0):
                if events_path.is_file() and events_path.stat().st_size > 512 * 1024:
                    tail = events_path.read_bytes()[-128 * 1024 :]
                    nl = tail.find(b"\n")
                    if nl != -1:
                        tail = tail[nl + 1 :]
                    core.write_atomic_bytes(events_path, tail)
                with open(events_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=True) + "\n")
        except Exception:
            pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
