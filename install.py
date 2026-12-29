"""Cross-platform zero-dependency installer for codex-timer.

- Copies skills/codex-timer into <CODEX_HOME>/skills/codex-timer
- Registers [mcp_servers.codex-timer] in <CODEX_HOME>/config.toml
- Disables competing blocking `sleep_tool` under [features] (opt-out: --keep-sleep-tool)
- Optional --no-hud to disable the floating desktop countdown HUD
- Optional --autostart to resume pending/overdue timers automatically after OS reboot
- Optional --with-hooks to safely merge hook_handler.py into <CODEX_HOME>/hooks.json
  without disturbing existing hooks (preserving prior group indices/hashes)
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from xml.sax.saxutils import escape as xml_escape


REPO_ROOT = Path(__file__).resolve().parent
SRC_SKILL = REPO_ROOT / "skills" / "codex-timer"
SECTION_HEADER = "[mcp_servers.codex-timer]"
SLEEP_MARKER = "sleep_tool = false # managed by codex-timer"
WIN_RUN_VALUE = "CodexTimerAutostart"
WIN_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
MAC_PLIST_LABEL = "com.codex-timer.daemon"
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "SubagentStop", "Stop")
HOOK_SIGNATURE = "codex-timer/server/hook_handler.py"


def default_codex_home() -> Path:
    override = os.environ.get("CODEX_HOME", "").strip()
    if override:
        return Path(os.path.expandvars(override)).expanduser().resolve()
    return (Path.home() / ".codex").resolve()


def _toml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_mcp_block(python_exe: str, mcp_script: Path, disable_hud: bool = False) -> str:
    block = (
        f"{SECTION_HEADER}\n"
        f"command = {_toml_str(python_exe)}\n"
        f"args = [\"-B\", {_toml_str(str(mcp_script))}]\n"
        f"enabled = true\n"
        f"startup_timeout_sec = 30\n"
    )
    if disable_hud:
        block += '\n[mcp_servers.codex-timer.env]\nCODEX_TIMER_HUD = "0"\n'
    return block


def remove_mcp_block(text: str) -> tuple[str, bool]:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    skipping = False
    removed = False
    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if stripped == SECTION_HEADER or stripped.startswith("[mcp_servers.codex-timer."):
                skipping = True
                removed = True
                continue
            skipping = False
        if not skipping:
            out.append(ln)
    cleaned = "".join(out)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned, removed


def upsert_mcp_block(text: str, block: str) -> str:
    cleaned, _ = remove_mcp_block(text)
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    if cleaned and not cleaned.endswith("\n\n"):
        cleaned += "\n"
    return cleaned + block


def set_disable_sleep_tool(text: str) -> tuple[str, bool]:
    lines = text.splitlines(keepends=True)
    in_features = False
    features_header_idx = None
    features_end_idx = None

    for i, ln in enumerate(lines):
        stripped = ln.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_features and features_end_idx is None:
                features_end_idx = i
            if stripped == "[features]":
                in_features = True
                features_header_idx = i
            else:
                in_features = False
        elif in_features:
            if re.match(r"^sleep_tool\s*=", stripped):
                if stripped.startswith("sleep_tool = false"):
                    return text, False
                lines[i] = f"{SLEEP_MARKER}\n"
                return "".join(lines), True

    if features_header_idx is not None:
        insert_at = features_end_idx if features_end_idx is not None else len(lines)
        while insert_at > features_header_idx + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        lines.insert(insert_at, f"{SLEEP_MARKER}\n")
        return "".join(lines), True

    out = text
    if out and not out.endswith("\n"):
        out += "\n"
    if out and not out.endswith("\n\n"):
        out += "\n"
    out += f"[features]\n{SLEEP_MARKER}\n"
    return out, True


def remove_managed_sleep_tool(text: str) -> tuple[str, bool]:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    removed = False
    for ln in lines:
        if ln.strip() == SLEEP_MARKER:
            removed = True
            continue
        out.append(ln)
    if not removed:
        return text, False

    cleaned: list[str] = []
    i = 0
    while i < len(out):
        if out[i].strip() == "[features]":
            j = i + 1
            has_key = False
            while j < len(out):
                s = out[j].strip()
                if s.startswith("[") and s.endswith("]"):
                    break
                if s and not s.startswith("#"):
                    has_key = True
                    break
                j += 1
            if not has_key:
                i = j
                continue
        cleaned.append(out[i])
        i += 1
    res = re.sub(r"\n{3,}", "\n\n", "".join(cleaned))
    return res, True


# ---------------------------------------------------------------------------
# Safe lossless hooks.json merge / removal
# ---------------------------------------------------------------------------

def _is_our_hook_cmd(cmd: str) -> bool:
    norm = cmd.replace("\\", "/")
    return HOOK_SIGNATURE in norm


def build_hook_command(python_exe: str, hook_script: Path) -> str:
    py = python_exe.replace("\\", "/")
    sc = str(hook_script).replace("\\", "/")
    py_q = f'"{py}"' if " " in py else py
    sc_q = f'"{sc}"' if " " in sc else sc
    return f"{py_q} -B {sc_q}"


def upsert_hooks_data(data: dict, hook_cmd: str) -> tuple[dict, bool]:
    """Append codex-timer hook group to HOOK_EVENTS without mutating existing groups/indices."""
    root = json.loads(json.dumps(data)) if isinstance(data, dict) else {}
    hooks = root.setdefault("hooks", {})
    changed = False
    for ev in HOOK_EVENTS:
        groups = hooks.setdefault(ev, [])
        if not isinstance(groups, list):
            continue
        already = False
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            for item in grp.get("hooks") or []:
                if isinstance(item, dict) and _is_our_hook_cmd(str(item.get("command") or "")):
                    if item.get("command") != hook_cmd:
                        item["command"] = hook_cmd
                        changed = True
                    already = True
                    break
            if already:
                break
        if not already:
            groups.append({
                "hooks": [
                    {
                        "type": "command",
                        "command": hook_cmd,
                        "timeout": 5,
                    }
                ]
            })
            changed = True
    return root, changed


def remove_hooks_data(data: dict) -> tuple[dict, bool]:
    """Remove only codex-timer hook entries, preserving all other hooks untouched."""
    if not isinstance(data, dict) or not isinstance(data.get("hooks"), dict):
        return data, False
    root = json.loads(json.dumps(data))
    hooks = root["hooks"]
    changed = False
    for ev in list(hooks.keys()):
        groups = hooks.get(ev)
        if not isinstance(groups, list):
            continue
        new_groups = []
        for grp in groups:
            if not isinstance(grp, dict) or not isinstance(grp.get("hooks"), list):
                new_groups.append(grp)
                continue
            kept = [
                item for item in grp["hooks"]
                if not (isinstance(item, dict) and _is_our_hook_cmd(str(item.get("command") or "")))
            ]
            if len(kept) != len(grp["hooks"]):
                changed = True
            if kept:
                grp_copy = dict(grp)
                grp_copy["hooks"] = kept
                new_groups.append(grp_copy)
        if new_groups:
            hooks[ev] = new_groups
        else:
            del hooks[ev]
            changed = True
    return root, changed


# ---------------------------------------------------------------------------
# Cross-platform OS autostart helpers
# ---------------------------------------------------------------------------

def build_macos_plist(python_exe: str, daemon_script: Path, codex_home: Path, path_env: str | None = None) -> str:
    py_x = xml_escape(str(python_exe))
    sc_x = xml_escape(str(daemon_script))
    home_x = xml_escape(str(codex_home))
    cur_path = path_env if path_env is not None else os.environ.get("PATH", "")
    path_entry = f"    <key>PATH</key><string>{xml_escape(cur_path)}</string>\n" if cur_path else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        f"  <key>Label</key><string>{MAC_PLIST_LABEL}</string>\n"
        "  <key>ProgramArguments</key>\n"
        "  <array>\n"
        f"    <string>{py_x}</string>\n"
        "    <string>-B</string>\n"
        f"    <string>{sc_x}</string>\n"
        "    <string>--startup-check</string>\n"
        "  </array>\n"
        "  <key>EnvironmentVariables</key>\n"
        "  <dict>\n"
        f"    <key>CODEX_HOME</key><string>{home_x}</string>\n"
        f"{path_entry}"
        "  </dict>\n"
        "  <key>RunAtLoad</key><true/>\n"
        "</dict>\n"
        "</plist>\n"
    )


def build_linux_systemd_unit(python_exe: str, daemon_script: Path, codex_home: Path, path_env: str | None = None) -> str:
    cur_path = path_env if path_env is not None else os.environ.get("PATH", "")
    path_esc = cur_path.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    path_line = f'Environment="PATH={path_esc}"\n' if path_esc else ""
    return (
        "[Unit]\n"
        "Description=codex-timer startup check for pending timers\n"
        "After=default.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f'Environment="CODEX_HOME={codex_home}"\n'
        f"{path_line}"
        f'ExecStart="{python_exe}" -B "{daemon_script}" --startup-check\n\n'
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def setup_autostart(python_exe: str, daemon_script: Path, codex_home: Path, dry_run: bool = False) -> dict:
    if os.name == "nt":
        import winreg
        pyw = Path(python_exe).with_name("pythonw.exe")
        exe = str(pyw) if pyw.is_file() else python_exe
        default_home = (Path.home() / ".codex").resolve()
        home_arg = f' --codex-home "{codex_home}"' if codex_home.resolve() != default_home else ""
        cmd_val = f'"{exe}" -B "{daemon_script}" --startup-check{home_arg}'
        if dry_run:
            return {"ok": True, "platform": "windows", "registry": f"HKCU\\{WIN_RUN_KEY}", "value": WIN_RUN_VALUE, "command": cmd_val}
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WIN_RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, WIN_RUN_VALUE, 0, winreg.REG_SZ, cmd_val)
            return {"ok": True, "platform": "windows", "registry": f"HKCU\\{WIN_RUN_KEY}", "value": WIN_RUN_VALUE}
        except OSError as exc:
            return {"ok": False, "platform": "windows", "error": str(exc)}

    if sys.platform == "darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{MAC_PLIST_LABEL}.plist"
        content = build_macos_plist(python_exe, daemon_script, codex_home)
        if not dry_run:
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            plist_path.write_text(content, encoding="utf-8")
        return {"ok": True, "platform": "macos", "path": str(plist_path)}

    unit_path = Path.home() / ".config" / "systemd" / "user" / "codex-timer.service"
    content = build_linux_systemd_unit(python_exe, daemon_script, codex_home)
    if not dry_run:
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(content, encoding="utf-8")
    return {"ok": True, "platform": "linux", "path": str(unit_path)}


def remove_autostart(dry_run: bool = False) -> dict:
    if os.name == "nt":
        import winreg
        if dry_run:
            return {"removed": True, "platform": "windows", "value": WIN_RUN_VALUE}
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WIN_RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, WIN_RUN_VALUE)
            return {"removed": True, "platform": "windows", "value": WIN_RUN_VALUE}
        except FileNotFoundError:
            return {"removed": False, "platform": "windows", "value": WIN_RUN_VALUE}
        except OSError:
            return {"removed": False, "platform": "windows", "value": WIN_RUN_VALUE}

    if sys.platform == "darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{MAC_PLIST_LABEL}.plist"
        existed = plist_path.is_file()
        if existed and not dry_run:
            plist_path.unlink()
        return {"removed": existed, "platform": "macos", "path": str(plist_path)}

    unit_path = Path.home() / ".config" / "systemd" / "user" / "codex-timer.service"
    existed = unit_path.is_file()
    if existed and not dry_run:
        unit_path.unlink()
    return {"removed": existed, "platform": "linux", "path": str(unit_path)}


def install(
    codex_home: Path,
    python_exe: str,
    dry_run: bool = False,
    disable_sleep_tool: bool = True,
    disable_hud: bool = False,
    with_hooks: bool = False,
    autostart: bool = False,
) -> dict:
    dst_skill = codex_home / "skills" / "codex-timer"
    mcp_script = dst_skill / "server" / "timer_mcp.py"
    daemon_script = dst_skill / "server" / "timer_daemon.py"
    hook_script = dst_skill / "server" / "hook_handler.py"
    cfg_path = codex_home / "config.toml"
    hooks_path = codex_home / "hooks.json"

    block = build_mcp_block(python_exe, mcp_script, disable_hud=disable_hud)
    old_cfg = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
    new_cfg = upsert_mcp_block(old_cfg, block)
    sleep_changed = False
    if disable_sleep_tool:
        new_cfg, sleep_changed = set_disable_sleep_tool(new_cfg)

    hooks_changed = False
    if with_hooks:
        raw_hooks = hooks_path.read_text(encoding="utf-8").strip() if hooks_path.is_file() else ""
        old_hooks = json.loads(raw_hooks) if raw_hooks else {}
        new_hooks, hooks_changed = upsert_hooks_data(old_hooks, build_hook_command(python_exe, hook_script))

    if not dry_run:
        codex_home.mkdir(parents=True, exist_ok=True)
        if dst_skill.exists():
            shutil.rmtree(dst_skill)
        shutil.copytree(
            SRC_SKILL,
            dst_skill,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        cfg_path.write_text(new_cfg, encoding="utf-8")
        if with_hooks:
            hooks_path.write_text(json.dumps(new_hooks, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    autostart_res = None
    if autostart:
        autostart_res = setup_autostart(python_exe, daemon_script, codex_home, dry_run=dry_run)

    return {
        "action": "install",
        "dry_run": dry_run,
        "skill_dir": str(dst_skill),
        "config_path": str(cfg_path),
        "disabled_sleep_tool": disable_sleep_tool,
        "sleep_tool_changed": sleep_changed,
        "with_hooks": with_hooks,
        "hooks_changed": hooks_changed,
        "autostart": autostart_res,
        "mcp_block": block,
    }


def uninstall(codex_home: Path, dry_run: bool = False, include_autostart: bool = True) -> dict:
    dst_skill = codex_home / "skills" / "codex-timer"
    cfg_path = codex_home / "config.toml"
    hooks_path = codex_home / "hooks.json"
    removed_skill = dst_skill.exists()
    removed_cfg = False
    restored_sleep = False
    removed_hooks = False

    if cfg_path.is_file():
        old_cfg = cfg_path.read_text(encoding="utf-8")
        new_cfg, removed_cfg = remove_mcp_block(old_cfg)
        new_cfg, restored_sleep = remove_managed_sleep_tool(new_cfg)
        if (removed_cfg or restored_sleep) and not dry_run:
            cfg_path.write_text(new_cfg, encoding="utf-8")

    if hooks_path.is_file():
        try:
            old_hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
            new_hooks, removed_hooks = remove_hooks_data(old_hooks)
            if removed_hooks and not dry_run:
                hooks_path.write_text(json.dumps(new_hooks, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass

    if removed_skill and not dry_run:
        shutil.rmtree(dst_skill)

    autostart_res = remove_autostart(dry_run=dry_run) if include_autostart else None

    return {
        "action": "uninstall",
        "dry_run": dry_run,
        "removed_skill": removed_skill,
        "removed_config_block": removed_cfg,
        "restored_sleep_tool": restored_sleep,
        "removed_hooks": removed_hooks,
        "autostart": autostart_res,
        "skill_dir": str(dst_skill),
        "config_path": str(cfg_path),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", type=Path, default=None, help="Override CODEX_HOME (default: ~/.codex)")
    parser.add_argument("--python", default=sys.executable, help="Python interpreter for timer_mcp.py")
    parser.add_argument("--keep-sleep-tool", action="store_true", help="Keep Codex's built-in sleep_tool enabled")
    parser.add_argument("--no-hud", action="store_true", help="Disable the floating desktop countdown HUD")
    parser.add_argument("--autostart", action="store_true", help="Register OS logon startup check to resume pending timers after reboot")
    parser.add_argument("--with-hooks", action="store_true", help="Losslessly append hook_handler.py into hooks.json for subagent sender_id early-cancel")
    parser.add_argument("--uninstall", action="store_true", help="Remove codex-timer skill, MCP config, hooks, and autostart")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files")
    args = parser.parse_args(argv)

    home = args.codex_home.expanduser().resolve() if args.codex_home else default_codex_home()
    res = (
        uninstall(home, dry_run=args.dry_run)
        if args.uninstall
        else install(
            home,
            args.python,
            dry_run=args.dry_run,
            disable_sleep_tool=not args.keep_sleep_tool,
            disable_hud=args.no_hud,
            with_hooks=args.with_hooks,
            autostart=args.autostart,
        )
    )

    if res["action"] == "install":
        prefix = "[DRY RUN] " if args.dry_run else ""
        print(f"{prefix}Installed codex-timer skill -> {res['skill_dir']}")
        print(f"{prefix}Updated Codex MCP config   -> {res['config_path']}")
        if res["disabled_sleep_tool"]:
            print(f"{prefix}Disabled built-in sleep_tool in [features] (pass --keep-sleep-tool to keep it)")
        if res["autostart"]:
            print(f"{prefix}Autostart configured: {res['autostart']}")
        if res["with_hooks"]:
            print(f"{prefix}Appended codex-timer hooks into hooks.json (approve once in Codex via /hooks)")
        print("\nRestart Codex Desktop (or open a new session) to load codex-timer.")
    else:
        prefix = "[DRY RUN] " if args.dry_run else ""
        print(
            f"{prefix}Removed skill ({res['removed_skill']}), config ({res['removed_config_block']}), "
            f"sleep_tool override ({res['restored_sleep_tool']}), hooks ({res['removed_hooks']})."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
