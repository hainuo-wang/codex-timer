---
name: codex-timer
description: Schedule non-blocking one-shot timers or recurring cron jobs via the codex-timer MCP server so long-running training/evaluation/monitoring loops automatically wake this Codex conversation with zero token burn while waiting. Use whenever waiting for a training run, eval, build, CI, or periodic check, or when the user asks to set, list, or cancel a timer/cron.
---

# codex-timer

Use the `codex-timer` MCP tools (`schedule`, `schedule_claim`, `schedule_list`, `schedule_cancel`, `schedule_status`) for all waiting and periodic patrol workflows. **Never** run `clock.sleep`, shell `sleep`, `Start-Sleep`, or polling loops as a timer.

## Core workflow (zero-token reactive wakeup)

1. **Schedule a one-shot timer or recurring cron**:
   - Single patrol loop (replaces prior pending timer on this thread):
     `schedule(duration_seconds=<N>, prompt="<concrete next-step verification & decision instructions>", replace_existing=true)`
   - Multiple parallel timers on the same thread (e.g. tracking two independent jobs finishing at different times):
     omit `replace_existing` (defaults to `false`) and call `schedule(...)` once per timer. Sibling timer wakeups will **not** cancel each other.
   - Recurring check (cron):
     `schedule(cron_expression="*/15 * * * *", prompt="...", max_iterations=<optional>, is_daemon=<optional>, exact_timing=<optional>)`
   - One-shot timers default to `timer_condition="any"` so any earlier manual user message automatically cancels stale timers (while sibling timer wakeups keep remaining timers armed); pass `timer_condition="never"` only if a timer must fire even after manual user messages.
   - Usually **omit `thread_id`** — the server automatically binds to the active calling conversation. Pass `thread_id` only if you want to target a specific session UUID or name.
2. **End your turn immediately**:
   - After `schedule` returns `ok: true`, output a brief status summary including one clear wakeup line (e.g. `⏱️ Timer <id> set · next wakeup ~HH:MM · goal: ...`) and **make no further tool calls**.
   - Long/multiline prompts deliver a compact 1-line wakeup bubble (`[Timer Fired | id=...] ... — Call schedule_claim("...")`) to keep the chat history clean; when woken by one, immediately call `schedule_claim(job_id=...)` to read the full instructions and proceed.
   - If Codex Desktop does not pick up a queued wakeup within 25s (e.g. thread stopped or unloaded), the daemon sends a native OS notification alert.
3. **Manage active schedules**:
   - Inspect pending, paused, or alert jobs: `schedule_list(include_finished=false)` or `schedule_status(job_id=...)`.
   - Cancel, pause, resume, or dismiss an alert: `schedule_cancel(job_id=..., action="cancel"|"pause"|"resume"|"dismiss_alert")` or `schedule_cancel(all_for_thread=true)`.
   - If `schedule` returns `ambiguous_active_threads`, confirm `job.thread_id` matches your session or re-schedule with explicit `thread_id`.
