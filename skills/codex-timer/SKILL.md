---
name: codex-timer
description: Schedule non-blocking one-shot timers or recurring cron jobs via the codex-timer MCP server so long-running training/evaluation/monitoring loops automatically wake this Codex conversation with zero token burn while waiting. Use whenever waiting for a training run, eval, build, CI, or periodic check, or when the user asks to set, list, or cancel a timer/cron.
---

# codex-timer

Use the `codex-timer` MCP tools (`schedule`, `schedule_list`, `schedule_cancel`, `schedule_status`) for all waiting and periodic patrol workflows. **Never** run shell `sleep`, `Start-Sleep`, or polling loops as a timer.

## Core workflow (zero-token reactive wakeup)

1. **Schedule a one-shot timer or recurring cron**:
   - One-shot wait (training checkpoint, eval completion, CI check):
     `schedule(duration_seconds=<N>, prompt="<concrete next-step verification & decision instructions>", replace_existing=true)`
   - Recurring check (cron):
     `schedule(cron_expression="*/15 * * * *", prompt="...", max_iterations=<optional>, is_daemon=<optional>, exact_timing=<optional>)`
   - Early cancellation on user interruption: set `timer_condition="any"` (default is `"never"` so autonomous patrols stay armed unless explicitly cancelled).
   - Usually **omit `thread_id`** — the server automatically binds to the active calling conversation. Pass `thread_id` only if you want to target a specific session UUID or name.
2. **End your turn immediately**:
   - After `schedule` returns `ok: true`, output a brief status summary with the next expected wakeup time and **make no further tool calls**.
   - The detached background daemon waits using wall-clock time (surviving long overnight waits and MCP restarts) and wakes this exact conversation via `codex queue --thread <id> --resume` with `[Scheduled Timer Fired | ...]` followed by your `prompt`.
3. **Manage active schedules**:
   - Inspect pending or recently fired timers: `schedule_list(include_finished=false)` or `schedule_status(job_id=...)`.
   - Cancel before rescheduling or when a task completes: `schedule_cancel(job_id=...)` or `schedule_cancel(all_for_thread=true)` (or simply pass `replace_existing=true` when scheduling the next patrol timer).

## Practical tips for 24/7 autonomous training/eval patrols

- Write self-contained `prompt` strings containing exact paths, job/pod names, metrics to harvest, and next decision criteria so the woken turn acts immediately without redundant discovery.
- Keep this conversation loaded in Codex Desktop so queued wakeup messages are picked up within seconds.
- Only set `exact_timing=true` on cron jobs when exact wall-clock firing is explicitly requested; leave `false` (default) for periodic polling.
