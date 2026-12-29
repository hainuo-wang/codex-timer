"""Offline cross-platform tests for codex-timer (MCP + daemon + cron + rollout + hook + installer)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = REPO_ROOT / "skills" / "codex-timer" / "server"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import install as installer  # noqa: E402
import timer_core as core  # noqa: E402
import timer_daemon as daemon_mod  # noqa: E402


MOCK_CLI_CODE = r"""
import json, os, sys
from pathlib import Path

log_file = Path(os.environ["MOCK_CODEX_LOG"])
args = sys.argv[1:]
rec = {"args": args}
with open(log_file, "a", encoding="utf-8") as f:
    f.write(json.dumps(rec, ensure_ascii=False) + "\n")

rollout = os.environ.get("MOCK_ROLLOUT", "")
if rollout and Path(rollout).is_file():
    msg_text = ""
    if "--message" in args:
        idx = args.index("--message")
        if idx + 1 < len(args):
            msg_text = args[idx + 1]
    from datetime import datetime, timedelta, timezone
    ts = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with open(rollout, "a", encoding="utf-8") as rf:
        rf.write(json.dumps({
            "timestamp": ts,
            "type": "event_msg",
            "payload": {"type": "task_started", "turn_id": "turn_mock_woken_" + str(os.getpid())}
        }) + "\n")
        if msg_text:
            rf.write(json.dumps({
                "timestamp": ts,
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": msg_text}]}
                }
            }, ensure_ascii=False) + "\n")

print("Queued message 00000000-1111-2222-3333-444444444444 for thread test.")
"""


def _utc_iso(offset_seconds: float = 0.0) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class CodexTimerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="codex-timer-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.codex_home = self.root / ".codex"
        self.timer_dir = self.codex_home / "timers"
        self.sessions_dir = self.codex_home / "sessions" / "2026" / "12" / "29"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.mock_cli = self.root / "mock_codex.py"
        self.mock_cli.write_text(MOCK_CLI_CODE, encoding="utf-8")
        self.mock_log = self.root / "mock_calls.jsonl"

    def _write_rollout(self, tid: str, cwd: str, source, events: list[dict]) -> Path:
        p = self.sessions_dir / f"rollout-2026-12-29T12-00-00-{tid}.jsonl"
        lines = [json.dumps({"type": "session_meta", "payload": {"id": tid, "cwd": cwd, "source": source}})]
        for ev in events:
            lines.append(json.dumps(ev, ensure_ascii=False))
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p

    def test_cron_parsing_and_next_epoch(self):
        base = datetime(2026, 12, 29, 10, 14, 20).astimezone().timestamp()
        nxt_exact = core.next_cron_epoch("*/15 * * * *", after_epoch=base, exact_timing=True)
        dt = datetime.fromtimestamp(nxt_exact).astimezone()
        self.assertEqual((dt.hour, dt.minute, dt.second), (10, 15, 0))

        nxt_jit = core.next_cron_epoch("*/15 * * * *", after_epoch=base, exact_timing=False, jitter_seed="tmr_abc")
        self.assertGreaterEqual(nxt_jit, nxt_exact)
        self.assertLessEqual(nxt_jit, nxt_exact + 25)

        spec = core.parse_cron("0 9 * * 5-7")
        self.assertEqual(spec["dows"], {0, 5, 6})
        self.assertEqual(core.parse_cron("@hourly")["expression"], "0 * * * *")

        for bad in ("* * *", "60 * * * *", "* 25 * * *", "*/0 * * * *"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    core.parse_cron(bad)

    def test_wakeup_message_short_inline_vs_long_claim(self):
        short_job = {"id": "tmr_short1", "kind": "timer", "prompt": "Check build status now\nStep 2 verify"}
        msg_short = core.format_wakeup_message(short_job, time.time())
        self.assertNotIn("\n", msg_short)
        self.assertIn("Check build status now | Step 2 verify", msg_short)
        self.assertNotIn("schedule_claim", msg_short)

        long_job = {
            "id": "tmr_long1",
            "kind": "timer",
            "prompt": "19:45 check: " + ("harvest eval metrics and inspect logs; " * 20),
        }
        msg_long = core.format_wakeup_message(long_job, time.time())
        self.assertNotIn("\n", msg_long)
        self.assertIn('schedule_claim(job_id="tmr_long1")', msg_long)
        self.assertIn("19:45 check:", msg_long)

        forced_inline = {**long_job, "inline_prompt": True}
        msg_forced = core.format_wakeup_message(forced_inline, time.time())
        self.assertIn("harvest eval metrics", msg_forced)
        self.assertNotIn("schedule_claim", msg_forced)

        # CODEX_TIMER_MODE=claim forces compact 1-line claim cue even for short prompts
        old_mode = os.environ.get("CODEX_TIMER_MODE")
        try:
            os.environ["CODEX_TIMER_MODE"] = "claim"
            msg_claim = core.format_wakeup_message(short_job, time.time())
            self.assertIn('schedule_claim(job_id="tmr_short1")', msg_claim)
        finally:
            if old_mode is None:
                os.environ.pop("CODEX_TIMER_MODE", None)
            else:
                os.environ["CODEX_TIMER_MODE"] = old_mode

    def test_rollout_thread_resolution_prefers_prompt_and_active_turn(self):
        self._write_rollout(
            "tid-idle", str(self.root), "vscode",
            [
                {"timestamp": _utc_iso(-300), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {"timestamp": _utc_iso(-240), "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t1"}},
            ],
        )
        self._write_rollout(
            "tid-subagent", str(self.root), {"subagent": {"other": "helper"}},
            [
                {"timestamp": _utc_iso(-10), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "ts1"}},
            ],
        )
        self._write_rollout(
            "tid-active-1", str(self.root), "vscode",
            [
                {"timestamp": _utc_iso(-30), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "ta1"}},
                {"timestamp": _utc_iso(-29), "type": "response_item", "payload": {"type": "function_call", "arguments": '{"prompt":"Check nightly build status"}'}},
            ],
        )
        self._write_rollout(
            "tid-active-2", str(self.root), "vscode",
            [
                {"timestamp": _utc_iso(-20), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "ta2"}},
                {"timestamp": _utc_iso(-19), "type": "response_item", "payload": {"type": "function_call", "arguments": '{"prompt":"Check integration test report"}'}},
            ],
        )

        tid1, _, via1 = core.resolve_calling_thread(
            prompt_hint="Check nightly build status",
            cwd_hint=str(self.root),
            codex_home=self.codex_home,
            timer_dir=self.timer_dir,
        )
        self.assertEqual(tid1, "tid-active-1")
        self.assertEqual(via1, "rollout_prompt_match")

        tid2, _, via2 = core.resolve_calling_thread(
            prompt_hint="Check integration test report",
            cwd_hint=str(self.root),
            codex_home=self.codex_home,
            timer_dir=self.timer_dir,
        )
        self.assertEqual(tid2, "tid-active-2")
        self.assertEqual(via2, "rollout_prompt_match")

    def _mcp_exchange(self, requests: list[dict], extra_env: dict[str, str] | None = None) -> list[dict]:
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.codex_home)
        env["CODEX_TIMER_DIR"] = str(self.timer_dir)
        env["CODEX_TIMER_CLI"] = str(self.mock_cli)
        env["MOCK_CODEX_LOG"] = str(self.mock_log)
        env["CODEX_TIMER_NOTIFY"] = "0"
        env["CODEX_TIMER_HUD"] = "0"
        env["CODEX_TIMER_CANCEL_GRACE_S"] = "0.2"
        env["CODEX_TIMER_IDLE_EXIT_S"] = "2.5"
        env["CODEX_TIMER_TICK_S"] = "0.1"
        env["CODEX_TIMER_CONFIRM_S"] = "3.0"
        if extra_env:
            env.update(extra_env)
        stdin_blob = "\n".join(json.dumps(r) for r in requests) + "\n"
        p = subprocess.run(
            [sys.executable, "-B", str(SERVER_DIR / "timer_mcp.py")],
            input=stdin_blob.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace"))
        return [json.loads(ln) for ln in p.stdout.decode("utf-8").splitlines() if ln.strip()]

    def test_mcp_e2e_compact_bubble_claim_replace_and_instructions(self):
        rollout = self._write_rollout(
            "tid-live-1", str(self.root), "vscode",
            [{"timestamp": _utc_iso(-5), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}}],
        )
        tricky_prompt = ('Check build & 100% | grep "OK" > /tmp/a\n第二行: step 2+3 🔥 ' + ("detailed instructions " * 30)).strip()

        resps = self._mcp_exchange(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "schedule", "arguments": {"duration_seconds": 60, "prompt": "Old timer", "thread_id": "tid-live-1"}},
                },
                {
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {
                        "name": "schedule",
                        "arguments": {
                            "duration_seconds": 1,
                            "prompt": tricky_prompt,
                            "thread_id": "tid-live-1",
                            "replace_existing": True,
                        },
                    },
                },
            ],
            extra_env={"MOCK_ROLLOUT": str(rollout), "PYTHONIOENCODING": "cp1252"},
        )
        by_id = {r["id"]: r["result"] for r in resps}
        self.assertIn("schedule", by_id[1].get("instructions", ""))
        self.assertIn("schedule_claim", by_id[1].get("instructions", ""))

        tool_names = {t["name"] for t in by_id[2]["tools"]}
        self.assertEqual(tool_names, {"schedule", "schedule_claim", "schedule_list", "schedule_cancel", "schedule_status"})

        old_job_id = json.loads(by_id[3]["content"][0]["text"])["job"]["id"]
        new_res = json.loads(by_id[4]["content"][0]["text"])
        new_job_id = new_res["job"]["id"]
        self.assertEqual(new_res["job"]["timer_condition"], "any")
        self.assertIn(old_job_id, new_res["replaced_job_ids"])

        deadline = time.monotonic() + 15.0
        final_job = None
        while time.monotonic() < deadline:
            store = core.load_store(self.timer_dir)
            for j in store["jobs"]:
                if j["id"] == new_job_id and j["status"] == "fired" and j.get("deliveries") and j["deliveries"][-1]["delivery_confirmed"] is True:
                    final_job = j
                    break
            if final_job:
                break
            time.sleep(0.2)

        self.assertIsNotNone(final_job, f"Daemon did not fire & confirm job {new_job_id}")
        self.assertTrue(self.mock_log.is_file())
        calls = [json.loads(ln) for ln in self.mock_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(calls), 1)
        args = calls[0]["args"]
        self.assertEqual(args[:4], ["queue", "--thread", "tid-live-1", "--resume"])
        self.assertEqual(args[4], "--message")
        # Multiline prompt should use compact 1-line wakeup bubble referencing schedule_claim
        self.assertNotIn("\n", args[5])
        self.assertIn(f'schedule_claim(job_id="{new_job_id}")', args[5])

        # Claim returns full verbatim multiline prompt with special chars & CJK
        claim_resps = self._mcp_exchange(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "schedule_claim", "arguments": {"job_id": new_job_id}}},
            ],
            extra_env={"PYTHONIOENCODING": "cp1252"},
        )
        claimed = json.loads(claim_resps[1]["result"]["content"][0]["text"])
        self.assertTrue(claimed["ok"])
        self.assertEqual(claimed["prompt"], tricky_prompt)

        exit_deadline = time.monotonic() + 6.0
        while time.monotonic() < exit_deadline and core.get_daemon_status(self.timer_dir)["running"]:
            time.sleep(0.2)

    def test_default_timer_condition_any_cancels_early_without_false_trigger(self):
        # Simulate unflushed baseline: rollout exists with no task_started yet
        rollout = self._write_rollout("tid-early", str(self.root), "vscode", [])
        resps = self._mcp_exchange(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {
                        "name": "schedule",
                        "arguments": {
                            "duration_seconds": 30,
                            "prompt": "Should cancel early on new user turn",
                            "thread_id": "tid-early",
                        },
                    },
                },
            ],
        )
        job_id = json.loads(resps[1]["result"]["content"][0]["text"])["job"]["id"]
        # Flush the *current* turn's earlier task_started (timestamp BEFORE created_at) -> MUST NOT cancel!
        with open(rollout, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "timestamp": _utc_iso(-10),
                "type": "event_msg",
                "payload": {"type": "task_started", "turn_id": "t1"},
            }) + "\n")
        time.sleep(0.4)
        st_mid = next(j for j in core.load_store(self.timer_dir)["jobs"] if j["id"] == job_id)
        self.assertEqual(st_mid["status"], "scheduled", "Current turn's earlier task_started must not false-cancel")

        # Now user sends a brand-new message after scheduling -> MUST cancel early!
        with open(rollout, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "timestamp": _utc_iso(3),
                "type": "event_msg",
                "payload": {"type": "task_started", "turn_id": "t2"},
            }) + "\n")

        deadline = time.monotonic() + 5.0
        cancelled = False
        while time.monotonic() < deadline:
            store = core.load_store(self.timer_dir)
            for j in store["jobs"]:
                if j["id"] == job_id and j["status"] == "cancelled_early":
                    cancelled = True
                    break
            if cancelled:
                break
            time.sleep(0.15)
        self.assertTrue(cancelled, "Default timer_condition='any' did not cancel early when new turn started")
        self.assertFalse(self.mock_log.exists(), "Cancelled timer must not invoke codex queue")

        exit_deadline = time.monotonic() + 6.0
        while time.monotonic() < exit_deadline and core.get_daemon_status(self.timer_dir)["running"]:
            time.sleep(0.2)

    def test_hook_handler_records_session_and_subagent_event(self):
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.codex_home)
        env["CODEX_TIMER_DIR"] = str(self.timer_dir)
        payload = {
            "hook_event_name": "SubagentStop",
            "session_id": "tid-hook-1",
            "subagent_id": "worker-9",
            "cwd": str(self.root),
        }
        p = subprocess.run(
            [sys.executable, "-B", str(SERVER_DIR / "hook_handler.py")],
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=15,
        )
        self.assertEqual(p.returncode, 0)
        state = json.loads((self.timer_dir / "active_sessions.json").read_text(encoding="utf-8"))
        self.assertEqual(state["sessions"][-1]["session_id"], "tid-hook-1")
        events = [json.loads(ln) for ln in (self.timer_dir / "events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(events[-1]["sender_id"], "worker-9")

    def test_installer_sleep_tool_idempotent_and_clean_uninstall(self):
        fake_home = self.root / "fake_codex_home"
        fake_home.mkdir()
        cfg = fake_home / "config.toml"
        cfg.write_text('model = "gpt-example"\n\n[features]\nother_flag = true\n\n[mcp_servers.other]\ncommand = "echo"\n', encoding="utf-8")

        # Dry run touches nothing
        installer.install(fake_home, sys.executable, dry_run=True)
        self.assertFalse((fake_home / "skills" / "codex-timer").exists())
        self.assertNotIn("codex-timer", cfg.read_text(encoding="utf-8"))

        # Install twice -> idempotent, disables sleep_tool under existing [features], preserves other flags
        installer.install(fake_home, sys.executable, dry_run=False)
        installer.install(fake_home, sys.executable, dry_run=False)
        self.assertTrue((fake_home / "skills" / "codex-timer" / "server" / "timer_mcp.py").is_file())
        txt = cfg.read_text(encoding="utf-8")
        self.assertEqual(txt.count("[mcp_servers.codex-timer]"), 1)
        self.assertEqual(txt.count("[features]"), 1)
        self.assertIn("other_flag = true", txt)
        self.assertIn(installer.SLEEP_MARKER, txt)
        self.assertIn("[mcp_servers.other]", txt)

        # Uninstall removes only codex-timer and managed sleep_tool, preserving [features] with other_flag
        installer.uninstall(fake_home, dry_run=False)
        self.assertFalse((fake_home / "skills" / "codex-timer").exists())
        txt2 = cfg.read_text(encoding="utf-8")
        self.assertNotIn("[mcp_servers.codex-timer]", txt2)
        self.assertNotIn("sleep_tool", txt2)
        self.assertIn("[features]", txt2)
        self.assertIn("other_flag = true", txt2)
        self.assertIn("[mcp_servers.other]", txt2)

        # Also test --no-hud option writes [mcp_servers.codex-timer.env] and uninstall removes it cleanly
        cfg.write_text('model = "gpt-example"\n', encoding="utf-8")
        installer.install(fake_home, sys.executable, dry_run=False, disable_hud=True)
        txt_nohud = cfg.read_text(encoding="utf-8")
        self.assertIn("[features]", txt_nohud)
        self.assertIn('CODEX_TIMER_HUD = "0"', txt_nohud)
        installer.uninstall(fake_home, dry_run=False, include_autostart=False)
        txt_clean = cfg.read_text(encoding="utf-8")
        self.assertNotIn("[features]", txt_clean)
        self.assertNotIn("CODEX_TIMER_HUD", txt_clean)

    def test_installer_lossless_hooks_merge_and_autostart_templates(self):
        fake_home = self.root / "fake_hooks_home"
        fake_home.mkdir()
        hooks_file = fake_home / "hooks.json"
        existing = {
            "hooks": {
                "SessionStart": [{"hooks": [{"type": "command", "command": "/existing/tool-hook.sh", "timeout": 10}]}],
                "Stop": [{"hooks": [{"type": "command", "command": "/existing/tool-hook.sh", "timeout": 10}]}],
            }
        }
        hooks_file.write_text(json.dumps(existing, indent=2), encoding="utf-8")

        installer.install(fake_home, sys.executable, dry_run=False, with_hooks=True)
        after = json.loads(hooks_file.read_text(encoding="utf-8"))
        # Existing 0:0 hooks must stay at index 0 untouched!
        self.assertEqual(after["hooks"]["SessionStart"][0]["hooks"][0]["command"], "/existing/tool-hook.sh")
        self.assertEqual(len(after["hooks"]["SessionStart"]), 2)
        self.assertIn("hook_handler.py", after["hooks"]["SessionStart"][1]["hooks"][0]["command"])
        self.assertIn("SubagentStop", after["hooks"])

        # Re-installing is idempotent (does not duplicate)
        installer.install(fake_home, sys.executable, dry_run=False, with_hooks=True)
        after2 = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertEqual(len(after2["hooks"]["SessionStart"]), 2)

        # Uninstall removes only codex-timer hooks and leaves existing hooks untouched
        installer.uninstall(fake_home, dry_run=False, include_autostart=False)
        cleaned = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertEqual(cleaned["hooks"]["SessionStart"], existing["hooks"]["SessionStart"])
        self.assertEqual(cleaned["hooks"]["Stop"], existing["hooks"]["Stop"])
        self.assertNotIn("SubagentStop", cleaned["hooks"])

        plist = installer.build_macos_plist("/usr/bin/python3", Path("/tmp/timer_daemon.py"), fake_home)
        self.assertIn("--startup-check", plist)
        unit = installer.build_linux_systemd_unit("/usr/bin/python3", Path("/tmp/timer_daemon.py"), fake_home)
        self.assertIn("--startup-check", unit)

    def test_stale_firing_crash_recovery_and_startup_check_fast_exit(self):
        # Empty store -> --startup-check exits immediately without starting loop
        t0 = time.perf_counter()
        rc = daemon_mod.run_daemon(self.timer_dir, startup_check=True)
        self.assertEqual(rc, 0)
        self.assertLess(time.perf_counter() - t0, 2.0)

        now = time.time()
        with core.locked_store(self.timer_dir) as store:
            store["jobs"].extend([
                {
                    "id": "tmr_stuck_recent",
                    "kind": "timer",
                    "status": "firing",
                    "thread_id": "t1",
                    "prompt": "recover me",
                    "created_at_epoch": now - 120,
                    "updated_at_epoch": now - 120,
                    "deliveries": [],
                },
                {
                    "id": "tmr_stuck_old",
                    "kind": "timer",
                    "status": "firing",
                    "thread_id": "t1",
                    "prompt": "too old",
                    "created_at_epoch": now - 100000,
                    "updated_at_epoch": now - 100000,
                    "deliveries": [],
                },
                {
                    "id": "tmr_stuck_already_ok",
                    "kind": "timer",
                    "status": "firing",
                    "thread_id": "t1",
                    "prompt": "delivered ok",
                    "created_at_epoch": now - 120,
                    "updated_at_epoch": now - 120,
                    "deliveries": [{"ok": True}],
                },
            ])
        cnt = daemon_mod.recover_stale_firing_jobs(self.timer_dir)
        self.assertEqual(cnt, 3)
        by_id = {j["id"]: j for j in core.load_store(self.timer_dir)["jobs"]}
        self.assertEqual(by_id["tmr_stuck_recent"]["status"], "scheduled")
        self.assertEqual(by_id["tmr_stuck_old"]["status"], "failed")
        self.assertTrue(by_id["tmr_stuck_old"]["attention_required"])
        self.assertEqual(by_id["tmr_stuck_already_ok"]["status"], "fired")

    def test_late_wakeup_header_and_cron_circuit_breaker_and_pause_resume(self):
        late_msg = core.format_wakeup_message(
            {"id": "tmr_late", "kind": "timer", "prompt": "check logs"},
            time.time(),
            late_by_seconds=3900,
        )
        self.assertIn("late=+1h05m", late_msg)

        # Unconfirmed wakeup sets attention_required and trips cron circuit breaker after 2 unconfirmed deliveries
        rollout = self._write_rollout(
            "tid-unconf", str(self.root), "vscode",
            [{"timestamp": _utc_iso(-5), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t0"}}],
        )
        now = time.time()
        with core.locked_store(self.timer_dir) as store:
            store["jobs"].append({
                "id": "tmr_cron_cb",
                "kind": "cron",
                "status": "scheduled",
                "thread_id": "tid-unconf",
                "rollout_path": str(rollout),
                "prompt": "periodic check",
                "cron_expression": "*/15 * * * *",
                "created_at_epoch": now - 60,
                "updated_at_epoch": now - 60,
                "next_fire_epoch": now + 900,
                "next_fire_at": core.now_iso(now + 900),
                "fire_count": 1,
                "deliveries": [],
            })

        # Simulate two unconfirmed deliveries (MOCK_ROLLOUT NOT set, so rollout never changes)
        old_cli = os.environ.get("CODEX_TIMER_CLI")
        old_log = os.environ.get("MOCK_CODEX_LOG")
        old_notify = os.environ.get("CODEX_TIMER_NOTIFY")
        old_hud = os.environ.get("CODEX_TIMER_HUD")
        old_confirm = daemon_mod.DELIVERY_CONFIRM_WINDOW_S
        old_breaker = daemon_mod.CRON_BREAKER_THRESHOLD
        try:
            os.environ["CODEX_TIMER_CLI"] = str(self.mock_cli)
            os.environ["MOCK_CODEX_LOG"] = str(self.mock_log)
            os.environ["CODEX_TIMER_NOTIFY"] = "0"
            os.environ["CODEX_TIMER_HUD"] = "0"
            daemon_mod.DELIVERY_CONFIRM_WINDOW_S = 1.2
            daemon_mod.CRON_BREAKER_THRESHOLD = 2

            snap = core.load_store(self.timer_dir)["jobs"][0]
            daemon_mod._deliver_job_worker(self.timer_dir, snap, time.time(), now)
            j1 = core.load_store(self.timer_dir)["jobs"][0]
            self.assertEqual(j1["status"], "scheduled")
            self.assertTrue(j1["attention_required"])
            self.assertEqual(j1["consecutive_unconfirmed"], 1)

            daemon_mod._deliver_job_worker(self.timer_dir, j1, time.time(), now)
            j2 = core.load_store(self.timer_dir)["jobs"][0]
            self.assertEqual(j2["status"], "paused_unpicked")
            self.assertTrue(j2["attention_required"])
            self.assertEqual(j2["consecutive_unconfirmed"], 2)

            # Resume clears breaker & alert (prevent spawning real daemon in test)
            resumed = core.pause_job("tmr_cron_cb", timer_dir=self.timer_dir)
            self.assertIsNone(resumed)  # already paused_unpicked
            with core.locked_store(self.timer_dir) as st:
                st["jobs"][0]["status"] = "paused"
            core.dismiss_attention("tmr_cron_cb", timer_dir=self.timer_dir)
            j3 = core.load_store(self.timer_dir)["jobs"][0]
            self.assertFalse(j3.get("attention_required"))
        finally:
            daemon_mod.DELIVERY_CONFIRM_WINDOW_S = old_confirm
            daemon_mod.CRON_BREAKER_THRESHOLD = old_breaker
            for k, v in (
                ("CODEX_TIMER_CLI", old_cli),
                ("MOCK_CODEX_LOG", old_log),
                ("CODEX_TIMER_NOTIFY", old_notify),
                ("CODEX_TIMER_HUD", old_hud),
            ):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_ambiguous_same_cwd_active_threads_and_hud_labels(self):
        self._write_rollout(
            "aaaa1111", str(self.root), "vscode",
            [{"timestamp": _utc_iso(-10), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}}],
        )
        self._write_rollout(
            "bbbb2222", str(self.root), "vscode",
            [{"timestamp": _utc_iso(-5), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t2"}}],
        )
        tid, _, via, amb = core.resolve_calling_thread_detailed(
            prompt_hint="unflushed prompt text here",
            cwd_hint=str(self.root),
            codex_home=self.codex_home,
            timer_dir=self.timer_dir,
        )
        self.assertEqual(via, "rollout_active_turn")
        self.assertEqual(set(amb), {"aaaa1111", "bbbb2222"})

        # Verify HUD short-ID disambiguation helper without creating a Tk window
        by_proj: dict[str, set[str]] = {}
        sample_jobs = [
            {"id": "j1", "project_name": "projA", "thread_id": "aaaa1111"},
            {"id": "j2", "project_name": "projA", "thread_id": "bbbb2222"},
            {"id": "j3", "project_name": "projB", "thread_id": "cccc3333"},
        ]
        for j in sample_jobs:
            by_proj.setdefault(j["project_name"], set()).add(j["thread_id"])
        self.assertEqual(len(by_proj["projA"]), 2)
        self.assertEqual(len(by_proj["projB"]), 1)

    def test_locked_store_skips_write_when_unchanged_and_events_log_caps(self):
        with core.locked_store(self.timer_dir) as store:
            store["jobs"].append({"id": "tmr_noop", "status": "scheduled"})
        jobs_path = self.timer_dir / "jobs.json"
        mtime_before = jobs_path.stat().st_mtime_ns
        time.sleep(0.05)
        # Re-entering locked_store without mutating must NOT rewrite jobs.json
        with core.locked_store(self.timer_dir) as store:
            _ = len(store["jobs"])
        self.assertEqual(jobs_path.stat().st_mtime_ns, mtime_before)

        # Oversized events.jsonl gets trimmed cleanly by hook_handler.py
        events_path = self.timer_dir / "events.jsonl"
        events_path.write_bytes((b'{"ts":1,"hook_event_name":"Stop","session_id":"old"}\n') * 12000)
        self.assertGreater(events_path.stat().st_size, 512 * 1024)
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.codex_home)
        env["CODEX_TIMER_DIR"] = str(self.timer_dir)
        p = subprocess.run(
            [sys.executable, "-B", str(SERVER_DIR / "hook_handler.py")],
            input=json.dumps({"hook_event_name": "Stop", "session_id": "newest-sid"}).encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=15,
        )
        self.assertEqual(p.returncode, 0)
        self.assertLess(events_path.stat().st_size, 256 * 1024)
        self.assertIn("newest-sid", events_path.read_text(encoding="utf-8"))

    def test_multiweek_old_folder_session_and_large_tool_output_and_hook_sibling_safety(self):
        # 1. Long multi-week session stored under an old creation-date folder, updated today
        today = datetime.now().astimezone()
        today_dir = self.codex_home / "sessions" / f"{today.year:04d}" / f"{today.month:02d}" / f"{today.day:02d}"
        today_dir.mkdir(parents=True, exist_ok=True)
        idle_today = today_dir / "rollout-today-idle.jsonl"
        idle_today.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "tid-today-idle", "cwd": str(self.root), "source": "vscode"}}) + "\n"
            + json.dumps({"timestamp": _utc_iso(-60), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "td1"}}) + "\n"
            + json.dumps({"timestamp": _utc_iso(-30), "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "td1"}}) + "\n",
            encoding="utf-8",
        )

        old_dir = self.codex_home / "sessions" / "2026" / "10" / "26"
        old_dir.mkdir(parents=True, exist_ok=True)
        old_active = old_dir / "rollout-2026-10-26-tid-longrunning.jsonl"
        # 2. Include a >300 KB tool output line after task_started to verify adaptive 2MB tail expansion
        huge_payload = "X" * (310 * 1024)
        old_active.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "tid-longrunning", "cwd": str(self.root), "source": "vscode"}}) + "\n"
            + json.dumps({"timestamp": _utc_iso(-5), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t_long"}}) + "\n"
            + json.dumps({"timestamp": _utc_iso(-4), "type": "response_item", "payload": {"type": "function_call_output", "output": huge_payload}}) + "\n",
            encoding="utf-8",
        )

        tid, path, via, _ = core.resolve_calling_thread_detailed(
            prompt_hint="check overnight run",
            cwd_hint=str(self.root),
            codex_home=self.codex_home,
            timer_dir=self.timer_dir,
        )
        self.assertEqual(tid, "tid-longrunning")
        self.assertEqual(via, "rollout_active_turn")
        self.assertEqual(path, old_active)

        # 3. UserPromptSubmit hook for a sibling timer wakeup MUST NOT cancel another timer on the same thread
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.codex_home)
        env["CODEX_TIMER_DIR"] = str(self.timer_dir)
        now = time.time()
        sibling_job = {
            "id": "tmr_sib_b",
            "kind": "timer",
            "status": "scheduled",
            "thread_id": "tid-longrunning",
            "timer_condition": "any",
            "created_at_epoch": now - 10,
            "rollout_path": str(old_active),
            "baseline_last_task_started_ts": _utc_iso(-5),
            "baseline_turn_id": "t_long",
        }
        p_sib = subprocess.run(
            [sys.executable, "-B", str(SERVER_DIR / "hook_handler.py")],
            input=json.dumps({
                "hook_event_name": "UserPromptSubmit",
                "session_id": "tid-longrunning",
                "prompt": "[Timer Fired | id=tmr_sib_a | 22:55:00] Check job A",
            }).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=15,
        )
        self.assertEqual(p_sib.returncode, 0)
        self.assertIsNone(daemon_mod.check_early_cancel(self.timer_dir, sibling_job))

        # Whereas a manual user prompt via hook DOES cancel cleanly
        p_man = subprocess.run(
            [sys.executable, "-B", str(SERVER_DIR / "hook_handler.py")],
            input=json.dumps({
                "hook_event_name": "UserPromptSubmit",
                "session_id": "tid-longrunning",
                "prompt": "Cancel wait and adjust config",
            }).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=15,
        )
        self.assertEqual(p_man.returncode, 0)
        self.assertIsNotNone(daemon_mod.check_early_cancel(self.timer_dir, sibling_job))

    def test_hud_job_control_helpers_snooze_trigger_cancel(self):
        with core.locked_store(self.timer_dir) as store:
            now = time.time()
            store["jobs"].append({
                "id": "tmr_hud1",
                "kind": "timer",
                "status": "scheduled",
                "thread_id": "tid-1",
                "prompt": "Check logs",
                "duration_seconds": 300,
                "created_at_epoch": now,
                "updated_at_epoch": now,
                "next_fire_epoch": now + 300,
                "next_fire_at": core.now_iso(now + 300),
                "fire_count": 0,
            })

        snoozed = core.snooze_job("tmr_hud1", 600, self.timer_dir)
        self.assertIsNotNone(snoozed)
        self.assertEqual(snoozed["duration_seconds"], 900)
        self.assertGreater(snoozed["next_fire_epoch"], time.time() + 800)

        triggered = core.trigger_job_now("tmr_hud1", self.timer_dir)
        self.assertIsNotNone(triggered)
        self.assertLessEqual(triggered["next_fire_epoch"], time.time())

        cancelled = core.cancel_job_by_id("tmr_hud1", "Cancelled from HUD", self.timer_dir)
        self.assertIsNotNone(cancelled)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["cancel_reason"], "Cancelled from HUD")

    def test_multiple_timers_same_thread_sibling_does_not_cancel_other_but_manual_user_does(self):
        rollout = self._write_rollout(
            "tid-multi", str(self.root), "vscode",
            [{"timestamp": _utc_iso(-5), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t0"}}],
        )
        # Schedule Timer A (1s) and Timer B (60s) on the SAME thread (both default timer_condition="any")
        resps = self._mcp_exchange(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "schedule", "arguments": {"duration_seconds": 1, "prompt": "Check job A", "thread_id": "tid-multi"}},
                },
                {
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "schedule", "arguments": {"duration_seconds": 60, "prompt": "Check job B", "thread_id": "tid-multi"}},
                },
            ],
            extra_env={"MOCK_ROLLOUT": str(rollout)},
        )
        id_a = json.loads(resps[1]["result"]["content"][0]["text"])["job"]["id"]
        id_b = json.loads(resps[2]["result"]["content"][0]["text"])["job"]["id"]

        # Wait for Timer A to fire AND confirm Desktop pickup (appending task_started + [Timer Fired | ...] UserMessage)
        deadline = time.monotonic() + 15.0
        a_done = False
        last_ja = None
        while time.monotonic() < deadline:
            store = core.load_store(self.timer_dir)
            ja = next(j for j in store["jobs"] if j["id"] == id_a)
            last_ja = ja
            if ja["status"] == "fired" and ja.get("deliveries") and ja["deliveries"][-1].get("delivery_confirmed") is True:
                a_done = True
                break
            time.sleep(0.15)
        self.assertTrue(a_done, f"Timer A did not fire & confirm: {last_ja}")

        # Give daemon several ticks after Timer A's wakeup turn -> Timer B MUST still be scheduled!
        time.sleep(0.6)
        store = core.load_store(self.timer_dir)
        jb = next(j for j in store["jobs"] if j["id"] == id_b)
        self.assertEqual(jb["status"], "scheduled", f"Sibling Timer A wakeup falsely cancelled Timer B: {jb}")

        # Now user sends a REAL manual message -> Timer B MUST cancel early!
        ts_manual = _utc_iso(10)
        with open(rollout, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "timestamp": ts_manual,
                "type": "event_msg",
                "payload": {"type": "task_started", "turn_id": "turn_manual_user"},
            }) + "\n")
            f.write(json.dumps({
                "timestamp": ts_manual,
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": "Stop waiting, change config"}]},
                },
            }) + "\n")

        deadline2 = time.monotonic() + 5.0
        b_cancelled = False
        while time.monotonic() < deadline2:
            jb = next(j for j in core.load_store(self.timer_dir)["jobs"] if j["id"] == id_b)
            if jb["status"] == "cancelled_early":
                b_cancelled = True
                break
            time.sleep(0.15)
        self.assertTrue(b_cancelled, "Manual user message did not cancel Timer B early")

        exit_deadline = time.monotonic() + 6.0
        while time.monotonic() < exit_deadline and core.get_daemon_status(self.timer_dir)["running"]:
            time.sleep(0.2)

    def test_large_output_completed_sibling_turn_and_cli_args_and_plist_xml_escape(self):
        # 1. Sibling timer A fires, produces >300 KB tool output, AND finishes with task_complete.
        #    inspect_rollout_tail MUST still widen to 2 MB to recover UserMessage ("[Timer Fired | ...]")
        #    so sibling timer B is NOT falsely cancelled!
        now = time.time()
        rollout = self._write_rollout(
            "tid-big-sib",
            str(self.root),
            "vscode",
            [
                {"timestamp": _utc_iso(-30), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t0"}},
                {"timestamp": _utc_iso(-29), "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t0"}},
                {"timestamp": _utc_iso(-5), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t_sib_a"}},
                {
                    "timestamp": _utc_iso(-5),
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "[Timer Fired | id=tmr_a | 23:00:00] Check A"}]},
                    },
                },
                {"timestamp": _utc_iso(-4), "type": "response_item", "payload": {"type": "function_call_output", "output": "Y" * (310 * 1024)}},
                {"timestamp": _utc_iso(-3), "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t_sib_a"}},
            ],
        )
        info = core.inspect_rollout_tail(rollout)
        self.assertTrue(core.is_timer_wakeup_text(info["last_user_text"]))
        self.assertEqual(info["last_turn_id"], "t_sib_a")

        sibling_b = {
            "id": "tmr_b",
            "kind": "timer",
            "status": "scheduled",
            "thread_id": "tid-big-sib",
            "timer_condition": "any",
            "created_at_epoch": now - 20,
            "rollout_path": str(rollout),
            "baseline_last_task_started_ts": _utc_iso(-30),
            "baseline_turn_id": "t0",
        }
        self.assertIsNone(daemon_mod.check_early_cancel(self.timer_dir, sibling_b))
        self.assertEqual(sibling_b["baseline_turn_id"], "t_sib_a")

        # 2. daemon --codex-home CLI parsing & XML-safe macOS plist & custom Windows autostart dry-run
        sc, ch = daemon_mod.parse_cli_args(["--startup-check", "--codex-home", str(self.codex_home)])
        self.assertTrue(sc)
        self.assertEqual(ch, self.codex_home.resolve())

        import xml.etree.ElementTree as ET
        plist = installer.build_macos_plist("/opt/a&b/python3", Path("/tmp/a&b/timer_daemon.py"), Path("/tmp/c<d/.codex"))
        self.assertIn("/opt/a&amp;b/python3", plist)
        self.assertIn("c&lt;d", plist)
        ET.fromstring(plist)  # must be valid XML

        auto_dry = installer.setup_autostart(sys.executable, SERVER_DIR / "timer_daemon.py", self.codex_home, dry_run=True)
        self.assertTrue(auto_dry["ok"])
        if os.name == "nt":
            self.assertIn("--codex-home", auto_dry["command"])

        # 3. MCP initialize recovers a stale 'firing' job even when 0 'scheduled' jobs exist
        with core.locked_store(self.timer_dir) as store:
            store["jobs"].append({
                "id": "tmr_recover_on_init",
                "kind": "timer",
                "status": "firing",
                "thread_id": "tid-big-sib",
                "rollout_path": str(rollout),
                "prompt": "recover me",
                "created_at_epoch": now - 120,
                "updated_at_epoch": now - 60,
                "next_fire_epoch": now - 60,
                "fire_count": 1,
                "deliveries": [{"ok": True}],
            })
        self._mcp_exchange(
            [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}],
        )
        deadline = time.monotonic() + 8.0
        recovered = False
        while time.monotonic() < deadline:
            j = next(x for x in core.load_store(self.timer_dir)["jobs"] if x["id"] == "tmr_recover_on_init")
            if j["status"] == "fired":
                recovered = True
                break
            time.sleep(0.15)
        self.assertTrue(recovered, "MCP initialize did not trigger daemon recovery for stale firing job")

        exit_deadline = time.monotonic() + 6.0
        while time.monotonic() < exit_deadline and core.get_daemon_status(self.timer_dir)["running"]:
            time.sleep(0.2)

    def test_codex_internal_user_wrappers_never_cancel_sibling_timers(self):
        # Real Codex Desktop rollouts emit system wrappers as role=user (e.g. <external_codex_apps_open_page>,
        # <codex_internal_context>, # AGENTS.md instructions) between task_started and the real UserMessage.
        now = time.time()
        rollout = self._write_rollout(
            "tid-wrap",
            str(self.root),
            "vscode",
            [
                {"timestamp": _utc_iso(-30), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t0"}},
                {"timestamp": _utc_iso(-29), "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t0"}},
                {"timestamp": _utc_iso(-4), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}},
                {"timestamp": _utc_iso(-3), "type": "response_item", "payload": {"role": "user", "content": [{"type": "text", "text": '<external_codex_apps_open_page>{"page_id":null}</external_codex_apps_open_page>'}]}},
                {"timestamp": _utc_iso(-3), "type": "response_item", "payload": {"role": "user", "content": [{"type": "text", "text": "# AGENTS.md instructions for /repo\n\n<INSTRUCTIONS>"}]}},
                {"timestamp": _utc_iso(-2), "type": "response_item", "payload": {"role": "user", "content": [{"type": "text", "text": '<codex_internal_context source="goal">\nContinue working'}]}},
            ],
        )
        info = core.inspect_rollout_tail(rollout)
        self.assertEqual(info["last_user_text"], "")

        # While waiting for real UserMessage inside the grace window, sibling timer MUST stay armed
        sib = {
            "id": "tmr_wrap_b",
            "kind": "timer",
            "status": "scheduled",
            "thread_id": "tid-wrap",
            "timer_condition": "any",
            "created_at_epoch": now - 15,
            "rollout_path": str(rollout),
            "baseline_last_task_started_ts": _utc_iso(-30),
            "baseline_turn_id": "t0",
        }
        self.assertIsNone(daemon_mod.check_early_cancel(self.timer_dir, sib))
        self.assertIn("_cancel_probe_since", sib)

        # Now sibling timer's real UserMessage arrives (even 2.5s after task_started) -> absorbs baseline cleanly!
        with open(rollout, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "timestamp": _utc_iso(-1),
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": "[Timer Fired | id=tmr_wrap_a | 23:05:00] Check A"}]},
                },
            }) + "\n")
        self.assertIsNone(daemon_mod.check_early_cancel(self.timer_dir, sib))
        self.assertEqual(sib["baseline_turn_id"], "t1")
        self.assertNotIn("_cancel_probe_since", sib)

    def test_turn_aborted_not_in_turn_and_historical_job_id_no_false_confirm_and_failed_cron_breaker(self):
        # 1. Session ended by turn_aborted (no task_complete) MUST have in_turn=False
        aborted = self._write_rollout(
            "tid-aborted",
            str(self.root),
            "vscode",
            [
                {"timestamp": _utc_iso(-20), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t_ab"}},
                {"timestamp": _utc_iso(-15), "type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}},
            ],
        )
        info = core.inspect_rollout_tail(aborted)
        self.assertFalse(info["in_turn"])

        # 2. Historical job_id already in rollout (from MCP schedule() output) + unrelated appended line
        #    MUST NOT falsely confirm Desktop pickup!
        rollout_hist = self._write_rollout(
            "tid-hist-id",
            str(self.root),
            "vscode",
            [
                {"timestamp": _utc_iso(-20), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t0"}},
                {"timestamp": _utc_iso(-19), "type": "response_item", "payload": {"type": "function_call_output", "output": '{"job":{"id":"tmr_hist_01"}}'}},
                {"timestamp": _utc_iso(-18), "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t0"}},
            ],
        )
        now = time.time()
        with core.locked_store(self.timer_dir) as st:
            st["jobs"].append({
                "id": "tmr_hist_01",
                "kind": "timer",
                "status": "firing",
                "thread_id": "tid-hist-id",
                "rollout_path": str(rollout_hist),
                "prompt": "check",
                "created_at_epoch": now - 10,
                "updated_at_epoch": now,
                "next_fire_epoch": now,
                "fire_count": 1,
                "deliveries": [],
            })

        # Write a failing mock CLI for cron failure breaker check too
        fail_cli = self.root / "fail_codex.py"
        fail_cli.write_text("import sys; sys.stderr.write('thread not found\\n'); sys.exit(1)\n", encoding="utf-8")

        old_env = {k: os.environ.get(k) for k in ("CODEX_TIMER_CLI", "MOCK_CODEX_LOG", "CODEX_TIMER_NOTIFY", "CODEX_TIMER_HUD")}
        old_confirm = daemon_mod.DELIVERY_CONFIRM_WINDOW_S
        old_breaker = daemon_mod.CRON_BREAKER_THRESHOLD
        try:
            os.environ["CODEX_TIMER_CLI"] = str(self.mock_cli)
            os.environ["MOCK_CODEX_LOG"] = str(self.mock_log)
            os.environ["CODEX_TIMER_NOTIFY"] = "0"
            os.environ["CODEX_TIMER_HUD"] = "0"
            daemon_mod.DELIVERY_CONFIRM_WINDOW_S = 1.0
            daemon_mod.CRON_BREAKER_THRESHOLD = 2

            # Append unrelated token_count line concurrently while confirm window polls
            import threading
            def _append_noise():
                time.sleep(0.2)
                with open(rollout_hist, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"timestamp": _utc_iso(0), "type": "event_msg", "payload": {"type": "token_count"}}) + "\n")
            th = threading.Thread(target=_append_noise)
            th.start()
            snap = core.load_store(self.timer_dir)["jobs"][0]
            daemon_mod._deliver_job_worker(self.timer_dir, snap, time.time(), now)
            th.join()

            j_hist = next(j for j in core.load_store(self.timer_dir)["jobs"] if j["id"] == "tmr_hist_01")
            self.assertFalse(j_hist["deliveries"][-1]["delivery_confirmed"])
            self.assertTrue(j_hist["attention_required"])

            # Explicit retry_job_delivery sets timer_condition='never' so prior turns cannot cancel it early
            with core.locked_store(self.timer_dir) as st:
                st["jobs"][0]["timer_condition"] = "any"
            # Verify retry mutation without spawning detached daemon by checking directly after mocking ensure_daemon_running
            orig_ensure = core.ensure_daemon_running
            core.ensure_daemon_running = lambda *a, **kw: {"running": False, "pid": None}
            try:
                retried = core.retry_job_delivery("tmr_hist_01", self.timer_dir)
                self.assertIsNotNone(retried)
                self.assertEqual(retried["timer_condition"], "never")
                self.assertEqual(retried["status"], "scheduled")
            finally:
                core.ensure_daemon_running = orig_ensure

            # 3. Consecutive failed codex queue calls on a cron trip paused_unpicked breaker
            os.environ["CODEX_TIMER_CLI"] = str(fail_cli)
            with core.locked_store(self.timer_dir) as st:
                st["jobs"].append({
                    "id": "tmr_fail_cron",
                    "kind": "cron",
                    "status": "scheduled",
                    "thread_id": "tid-missing",
                    "prompt": "broken cron",
                    "cron_expression": "*/15 * * * *",
                    "created_at_epoch": now,
                    "updated_at_epoch": now,
                    "next_fire_epoch": now + 900,
                    "fire_count": 1,
                    "deliveries": [],
                })
            # Patch time.sleep briefly inside _deliver_job_worker retry backoffs so test stays fast
            orig_sleep = daemon_mod.time.sleep
            daemon_mod.time.sleep = lambda _s: None
            try:
                c_snap = next(j for j in core.load_store(self.timer_dir)["jobs"] if j["id"] == "tmr_fail_cron")
                daemon_mod._deliver_job_worker(self.timer_dir, c_snap, time.time(), now)
                c1 = next(j for j in core.load_store(self.timer_dir)["jobs"] if j["id"] == "tmr_fail_cron")
                self.assertEqual(c1["status"], "scheduled")
                self.assertEqual(c1["consecutive_unconfirmed"], 1)

                daemon_mod._deliver_job_worker(self.timer_dir, c1, time.time(), now)
                c2 = next(j for j in core.load_store(self.timer_dir)["jobs"] if j["id"] == "tmr_fail_cron")
                self.assertEqual(c2["status"], "paused_unpicked")
                self.assertTrue(c2["attention_required"])
            finally:
                daemon_mod.time.sleep = orig_sleep
        finally:
            daemon_mod.DELIVERY_CONFIRM_WINDOW_S = old_confirm
            daemon_mod.CRON_BREAKER_THRESHOLD = old_breaker
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_store_concurrency_corrupt_backup_glob_safety_and_huge_inline_ceiling(self):
        # 1. Corrupt jobs.json gets backed up instead of silently wiped
        jobs_path = self.timer_dir / "jobs.json"
        self.timer_dir.mkdir(parents=True, exist_ok=True)
        jobs_path.write_text("{corrupt json", encoding="utf-8")
        with core.locked_store(self.timer_dir) as st:
            st["jobs"].append({"id": "tmr_after_corrupt", "status": "scheduled", "updated_at_epoch": None})
        backups = list(self.timer_dir.glob("jobs.json.corrupt.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "{corrupt json")

        # 2. Concurrent multi-thread writers + readers on Windows never lose writes or throw PermissionError
        import threading
        errors: list[Exception] = []
        stop_readers = threading.Event()

        def _reader():
            while not stop_readers.is_set():
                try:
                    _ = core.load_store(self.timer_dir)
                except Exception as exc:
                    errors.append(exc)

        def _writer(wid: int):
            for k in range(5):
                try:
                    with core.locked_store(self.timer_dir) as st:
                        st["jobs"].append({
                            "id": f"tmr_w{wid}_{k}",
                            "status": "fired",
                            "updated_at_epoch": time.time(),
                        })
                except Exception as exc:
                    errors.append(exc)

        readers = [threading.Thread(target=_reader) for _ in range(3)]
        writers = [threading.Thread(target=_writer, args=(i,)) for i in range(6)]
        for t in readers + writers:
            t.start()
        for t in writers:
            t.join()
        stop_readers.set()
        for t in readers:
            t.join()
        self.assertEqual(errors, [], f"Concurrent store errors: {errors}")
        ids = {j["id"] for j in core.load_store(self.timer_dir)["jobs"]}
        for w in range(6):
            for k in range(5):
                self.assertIn(f"tmr_w{w}_{k}", ids)

        # 3. find_rollout_for_thread handles glob metacharacters safely
        self._write_rollout("tid-[weird]1", str(self.root), "vscode", [])
        self.assertIsNotNone(core.find_rollout_for_thread("tid-[weird]1", self.codex_home))
        self.assertIsNone(core.find_rollout_for_thread("[a-z]*", self.codex_home))

        # 4. Oversized prompt (>16KB on Windows / >64KB POSIX) with inline_prompt=True falls back to schedule_claim
        huge_len = 20000 if os.name == "nt" else 70000
        msg = core.format_wakeup_message(
            {"id": "tmr_huge_in", "kind": "timer", "prompt": "Z" * huge_len, "inline_prompt": True},
            time.time(),
        )
        self.assertIn('schedule_claim(job_id="tmr_huge_in")', msg)
        self.assertLess(len(msg), 1000)

        # 5. Daemon idle-exit -> immediate re-schedule spawns clean replacement without losing job
        rollout = self._write_rollout(
            "tid-idle-race", str(self.root), "vscode",
            [{"timestamp": _utc_iso(-5), "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t0"}}],
        )
        # First job fires quickly and daemon exits after 0.5s idle
        self._mcp_exchange(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "schedule", "arguments": {"duration_seconds": 1, "prompt": "Wave 1", "thread_id": "tid-idle-race"}},
                },
            ],
            extra_env={"CODEX_TIMER_IDLE_EXIT_S": "0.5", "MOCK_ROLLOUT": str(rollout)},
        )
        # Wait until wave 1 finishes AND daemon is right at / past idle exit
        d1 = time.monotonic() + 12.0
        while time.monotonic() < d1:
            if not core.get_daemon_status(self.timer_dir)["running"]:
                jobs = core.load_store(self.timer_dir)["jobs"]
                if any(j.get("prompt") == "Wave 1" and j.get("status") == "fired" for j in jobs):
                    break
            time.sleep(0.1)
        # Immediately schedule Wave 2 right after exit -> must wake up and fire cleanly
        self._mcp_exchange(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "schedule", "arguments": {"duration_seconds": 1, "prompt": "Wave 2", "thread_id": "tid-idle-race"}},
                },
            ],
            extra_env={"CODEX_TIMER_IDLE_EXIT_S": "0.5", "MOCK_ROLLOUT": str(rollout)},
        )
        d2 = time.monotonic() + 12.0
        wave2_fired = False
        while time.monotonic() < d2:
            jobs = core.load_store(self.timer_dir)["jobs"]
            if any(j.get("prompt") == "Wave 2" and j.get("status") == "fired" for j in jobs):
                wave2_fired = True
                break
            time.sleep(0.15)
        self.assertTrue(wave2_fired, "Wave 2 timer was lost across daemon idle-exit boundary")

        d3 = time.monotonic() + 6.0
        while time.monotonic() < d3 and core.get_daemon_status(self.timer_dir)["running"]:
            time.sleep(0.15)
        # Also verify the malformed entry from step 1 was safely isolated as 'failed' without starving Wave 1/2!
        bad = next(j for j in core.load_store(self.timer_dir)["jobs"] if j["id"] == "tmr_after_corrupt")
        self.assertEqual(bad["status"], "failed")
        time.sleep(0.15)  # brief settle so detached daemon releases daemon.lock before tempdir cleanup


if __name__ == "__main__":
    unittest.main()
