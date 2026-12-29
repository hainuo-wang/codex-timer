# codex-timer

[![Offline tests](https://github.com/hainuo-wang/codex-timer/actions/workflows/tests.yml/badge.svg)](https://github.com/hainuo-wang/codex-timer/actions/workflows/tests.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Non-blocking one-shot timers and recurring cron wakeups for **OpenAI Codex Desktop & CLI** — bringing Antigravity-style reactive `schedule` loops to Codex using only the Python standard library and the official `codex queue --thread <id> --resume` CLI.

无需 `sleep` 阻塞终端、无需空转烧 token：为 **Codex 桌面端 / CLI** 提供一次性倒计时与周期 cron 调度，设完即结束当前轮次，到点由独立持久化后台进程自动唤醒**同一个 Codex 会话**继续执行（适用于长时间训练/评测巡检、CI 监控、定时汇总等 7×24 自治工作流）。

> Independent open-source project; not affiliated with OpenAI or Google.

---

## Why codex-timer?

Long-running autonomous workflows (e.g., monitoring GPU training runs, harvesting evaluation metrics, launching follow-up jobs overnight) should not hold an open shell `sleep` or burn tokens busy-polling:

1. **Zero-token waiting & zero-config adoption**: Call `schedule(duration_seconds=1800, prompt="...")` and immediately end the turn. Zero tokens are spent while waiting. `timer_mcp.py` returns MCP `initialize.instructions`, and `install.py` cleanly disables Codex's competing blocking `sleep_tool` (`--keep-sleep-tool` to opt out) — so every new Codex session uses `codex-timer` automatically **without editing `AGENTS.md`**.
2. **Automatic in-place wakeup with token-efficient compact bubbles**: A detached single-instance background daemon (`pythonw.exe` on Windows, detached session on macOS/Linux) tracks wall-clock time across hours, overnight waits, and MCP restarts, then wakes the exact same Codex thread via `codex queue --thread <id> --resume --message ...`. Prompts up to 500 characters are neatly collapsed into a compact single-line inline wakeup (saving an extra LLM round-trip in long 300k-token sessions); longer prompts automatically switch to a 1-line `schedule_claim(...)` cue (configurable via `CODEX_TIMER_MODE=auto|inline|claim` and `CODEX_TIMER_INLINE_LIMIT`).
3. **Smart early cancellation, crash recovery & queue-storm protection**:
   - One-shot timers default to `timer_condition="any"` — manual user messages automatically cancel stale timers, while sibling timer wakeups on the same thread **do not** cancel remaining timers (pass `timer_condition="never"` to fire regardless).
   - **Sleep & crash resilience**: On startup, the daemon automatically recovers jobs interrupted mid-`firing`, and includes `late=+Xm` / `late_by_seconds` when waking after laptop sleep.
   - **Cron circuit breaker & alerts**: After queuing a wakeup, the daemon watches the thread rollout for pickup confirmation; if Codex Desktop hasn't started the turn within 25s, it fires an OS notification **and** pins an amber/red alert card in the HUD (`Retry` / `Dismiss`). Crons auto-pause (`paused_unpicked`) after 2 consecutive unpicked ticks so a closed Desktop app can never cause a token-burning backlog storm.
4. **Floating corner countdown HUD (zero extra deps)**: Automatically appears in the bottom-right corner whenever timers or unconfirmed alerts exist (default expanded card with live countdowns, progress bars, click-to-expand full prompt, `+5m` / `+15m` snooze, `Pause`/`Resume` for crons, `Fire Now`, `Cancel`, one-click `Focus Codex` on alert cards, multi-session short IDs, draggable position with double-click header reset, collapsible pill, auto-hidden when idle). Opt out via `python install.py --no-hud` or `CODEX_TIMER_HUD=0`.
5. **Full Antigravity-style controls**:
   - One-shot timers (`duration_seconds`, up to 30 days) with `replace_existing` and `timer_condition` (`"any"` / `"never"` / `<sender_id>`).
   - Standard 5-field cron (`cron_expression`, plus `@hourly`, `@daily`, `@weekly`, `@monthly`) with `max_iterations`, `is_daemon`, and optional `exact_timing` (jittered by default).
   - Management tools: `schedule_claim`, `schedule_list`, `schedule_cancel`, and `schedule_status`.
6. **Zero-hook auto thread binding & Windows-safe delivery**: Automatically resolves the calling Codex `thread_id` (matching active mid-turn rollout files and prompt text while ignoring subagents), invokes `@openai/codex/bin/codex.js` directly via `node` on Windows (bypassing `cmd.exe` quoting bugs), and emits ASCII-safe JSON.

---

## Requirements

- **Python 3.10+** (standard library only — zero `pip` packages)
- **Codex CLI** (`codex` on PATH, supporting `codex queue --thread <id> --resume`, tested with Codex CLI `0.180.0` + Codex Desktop)

---

## Quick Install

Clone the repository and run the cross-platform installer:

```sh
git clone https://github.com/hainuo-wang/codex-timer.git
cd codex-timer
python install.py
```

Preview changes first with `python install.py --dry-run`, or remove cleanly with `python install.py --uninstall`.

Optional installer flags:
- `--autostart`: register a user-level OS logon check (Windows `HKCU\...\Run` requiring no admin rights / macOS LaunchAgent / Linux systemd user unit) to resume pending/overdue timers after reboot (exits immediately when 0 jobs are pending).
- `--with-hooks`: losslessly append `hook_handler.py` into `~/.codex/hooks.json` (preserving all existing hooks) for subagent `<sender_id>` early cancellation (approve once in Codex via `/hooks`).
- `--no-hud` / `--keep-sleep-tool`: disable the floating HUD or keep Codex's built-in `sleep_tool`.

Then **restart Codex Desktop** (or open a new Codex session) so Codex loads the `codex-timer` MCP server and `$codex-timer` skill.

### Manual installation

1. Copy `skills/codex-timer/` to `~/.codex/skills/codex-timer/`.
2. Add to `~/.codex/config.toml`:

```toml
[mcp_servers.codex-timer]
command = "python3" # or full path to python.exe on Windows
args = ["-B", "/path/to/.codex/skills/codex-timer/server/timer_mcp.py"]
enabled = true
startup_timeout_sec = 30
```

---

## Usage

In any Codex Desktop or CLI session:

- **One-shot wait**:
  > Use `$codex-timer` to wake this thread in 30 minutes to check `train.log`, harvest metrics, and launch the next run. End your turn after scheduling.
- **Recurring check**:
  > Use `$codex-timer` to check CI status every 15 minutes (`*/15 * * * *`, max 8 iterations).
- **Inspect or cancel**:
  > List my active timers / cancel the pending timer on this thread.

### Exposed MCP tools

| Tool | Description |
|---|---|
| `schedule` | Schedule a one-shot timer (`duration_seconds`) or 5-field cron (`cron_expression`), returning immediately so the agent ends its turn. |
| `schedule_claim` | Retrieve the full stored prompt instructions for a fired timer/cron when woken by a compact 1-line wakeup bubble. |
| `schedule_list` | List active (or recently finished) scheduled jobs and background daemon status. |
| `schedule_cancel` | Cancel, pause, resume, or dismiss alerts on a job (`action`), or cancel all non-daemon timers on the current thread (`all_for_thread=true`). |
| `schedule_status` | Inspect full job metadata, retry logs, and whether Codex Desktop confirmed picking up the woken turn. |

---

## 中文快速指南

1. **安装**：克隆仓库后运行 `python install.py`，然后重启 Codex 桌面端（或新开会话）。
2. **使用**：对话中直接使用 `$codex-timer`，例如：“30 分钟后叫醒我检查训练日志并决定下一棒，设好定时后直接结束本轮。”
3. **运行原理**：
   - `timer_mcp.py` 写入持久化任务 `~/.codex/timers/jobs.json` 并立即返回；
   - 独立脱离的后台守护进程 `timer_daemon.py`（Windows 下无黑框 `pythonw.exe`）按真实墙钟时间等待，支持过夜与 MCP 重启恢复；
   - 到点后调用官方 `codex queue --thread <id> --resume --message ...`，Codex 桌面端自动消费队列并原地唤醒当前对话继续推理。

---

## Known Boundaries (vs. Native Host Timers)

Because `codex-timer` is an external MCP plugin using only documented Codex interfaces (no patching of the closed-source Codex Desktop binary):

- **Keep the thread loaded in Codex Desktop**: `codex queue` delivers into Codex's shared queue immediately, and Codex Desktop picks up queued messages within seconds for loaded threads. Completely unloaded threads (or when Codex Desktop is closed) remain safely queued until loaded or resumed by a running Codex app-server daemon.
- **Message provenance**: Woken messages appear as queued input prefixed with `[Timer Fired | ...]` / `[Cron Fired | ...]` rather than an internal host system event.
- **Floating HUD vs. native inline widget**: Because Codex Desktop has no third-party UI slot above the composer, `codex-timer` renders its live countdown as a non-focus-stealing OS corner card (disable with `python install.py --no-hud` or `CODEX_TIMER_HUD=0`).
- **System sleep**: Like any local timer, the machine must stay awake (e.g., enable Codex's *Prevent sleep while running* or keep plugged in) to fire on schedule; if a machine briefly sleeps past a one-shot deadline, the daemon fires promptly upon wake, and missed cron ticks coalesce cleanly without bursting duplicates.

---

## Tests

Run all offline tests from the repository root (no Codex network calls or active Desktop app required):

```sh
python -B -m unittest discover -s tests -v
```

---

## License

[MIT](LICENSE)
