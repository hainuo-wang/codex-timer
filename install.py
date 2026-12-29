"""Cross-platform zero-dependency installer for codex-timer.

Copies skills/codex-timer into <CODEX_HOME>/skills/codex-timer, registers
[mcp_servers.codex-timer] in <CODEX_HOME>/config.toml, and disables Codex's
competing blocking `sleep_tool` under [features] (opt-out: --keep-sleep-tool)
so every new session adopts codex-timer automatically without editing AGENTS.md.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import shutil
import sys


REPO_ROOT = Path(__file__).resolve().parent
SRC_SKILL = REPO_ROOT / "skills" / "codex-timer"
SECTION_HEADER = "[mcp_servers.codex-timer]"
SLEEP_MARKER = "sleep_tool = false # managed by codex-timer"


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
        block += "\n[mcp_servers.codex-timer.env]\nCODEX_TIMER_HUD = \"0\"\n"
    return block


def remove_mcp_block(text: str) -> tuple[str, bool]:
    """Remove [mcp_servers.codex-timer] (and any .env subtable) from config.toml."""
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
    """Ensure `sleep_tool = false` is set under `[features]` without disturbing other keys."""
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
    """Remove only the managed `sleep_tool = false` line added by codex-timer (and empty [features])."""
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

    # Drop an empty [features] table if we left it with no keys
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


def install(
    codex_home: Path,
    python_exe: str,
    dry_run: bool = False,
    disable_sleep_tool: bool = True,
    disable_hud: bool = False,
) -> dict:
    dst_skill = codex_home / "skills" / "codex-timer"
    mcp_script = dst_skill / "server" / "timer_mcp.py"
    cfg_path = codex_home / "config.toml"

    block = build_mcp_block(python_exe, mcp_script, disable_hud=disable_hud)
    old_cfg = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
    new_cfg = upsert_mcp_block(old_cfg, block)
    sleep_changed = False
    if disable_sleep_tool:
        new_cfg, sleep_changed = set_disable_sleep_tool(new_cfg)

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

    return {
        "action": "install",
        "dry_run": dry_run,
        "skill_dir": str(dst_skill),
        "config_path": str(cfg_path),
        "disabled_sleep_tool": disable_sleep_tool,
        "sleep_tool_changed": sleep_changed,
        "mcp_block": block,
    }


def uninstall(codex_home: Path, dry_run: bool = False) -> dict:
    dst_skill = codex_home / "skills" / "codex-timer"
    cfg_path = codex_home / "config.toml"
    removed_skill = dst_skill.exists()
    removed_cfg = False
    restored_sleep = False

    if cfg_path.is_file():
        old_cfg = cfg_path.read_text(encoding="utf-8")
        new_cfg, removed_cfg = remove_mcp_block(old_cfg)
        new_cfg, restored_sleep = remove_managed_sleep_tool(new_cfg)
        if (removed_cfg or restored_sleep) and not dry_run:
            cfg_path.write_text(new_cfg, encoding="utf-8")

    if removed_skill and not dry_run:
        shutil.rmtree(dst_skill)

    return {
        "action": "uninstall",
        "dry_run": dry_run,
        "removed_skill": removed_skill,
        "removed_config_block": removed_cfg,
        "restored_sleep_tool": restored_sleep,
        "skill_dir": str(dst_skill),
        "config_path": str(cfg_path),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", type=Path, default=None, help="Override CODEX_HOME (default: ~/.codex)")
    parser.add_argument("--python", default=sys.executable, help="Python interpreter for timer_mcp.py")
    parser.add_argument("--keep-sleep-tool", action="store_true", help="Keep Codex's built-in sleep_tool enabled")
    parser.add_argument("--no-hud", action="store_true", help="Disable the floating desktop countdown HUD")
    parser.add_argument("--uninstall", action="store_true", help="Remove codex-timer skill and MCP config entry")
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
        )
    )

    if res["action"] == "install":
        prefix = "[DRY RUN] " if args.dry_run else ""
        print(f"{prefix}Installed codex-timer skill -> {res['skill_dir']}")
        print(f"{prefix}Updated Codex MCP config   -> {res['config_path']}")
        if res["disabled_sleep_tool"]:
            print(f"{prefix}Disabled built-in sleep_tool in [features] (pass --keep-sleep-tool to keep it)")
        print("\nRestart Codex Desktop (or open a new session) to load codex-timer.")
    else:
        prefix = "[DRY RUN] " if args.dry_run else ""
        print(
            f"{prefix}Removed skill ({res['removed_skill']}), config entry ({res['removed_config_block']}), "
            f"and managed sleep_tool override ({res['restored_sleep_tool']})."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
