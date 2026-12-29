"""Cross-platform zero-dependency installer for codex-timer.

Copies skills/codex-timer into <CODEX_HOME>/skills/codex-timer and registers
the [mcp_servers.codex-timer] block in <CODEX_HOME>/config.toml.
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


def default_codex_home() -> Path:
    override = os.environ.get("CODEX_HOME", "").strip()
    if override:
        return Path(os.path.expandvars(override)).expanduser().resolve()
    return (Path.home() / ".codex").resolve()


def _toml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_mcp_block(python_exe: str, mcp_script: Path) -> str:
    return (
        f"{SECTION_HEADER}\n"
        f"command = {_toml_str(python_exe)}\n"
        f"args = [\"-B\", {_toml_str(str(mcp_script))}]\n"
        f"enabled = true\n"
        f"startup_timeout_sec = 30\n"
    )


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


def install(codex_home: Path, python_exe: str, dry_run: bool = False) -> dict:
    dst_skill = codex_home / "skills" / "codex-timer"
    mcp_script = dst_skill / "server" / "timer_mcp.py"
    cfg_path = codex_home / "config.toml"

    block = build_mcp_block(python_exe, mcp_script)
    old_cfg = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
    new_cfg = upsert_mcp_block(old_cfg, block)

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
        "mcp_block": block,
    }


def uninstall(codex_home: Path, dry_run: bool = False) -> dict:
    dst_skill = codex_home / "skills" / "codex-timer"
    cfg_path = codex_home / "config.toml"
    removed_skill = dst_skill.exists()
    removed_cfg = False

    if cfg_path.is_file():
        old_cfg = cfg_path.read_text(encoding="utf-8")
        new_cfg, removed_cfg = remove_mcp_block(old_cfg)
        if removed_cfg and not dry_run:
            cfg_path.write_text(new_cfg, encoding="utf-8")

    if removed_skill and not dry_run:
        shutil.rmtree(dst_skill)

    return {
        "action": "uninstall",
        "dry_run": dry_run,
        "removed_skill": removed_skill,
        "removed_config_block": removed_cfg,
        "skill_dir": str(dst_skill),
        "config_path": str(cfg_path),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", type=Path, default=None, help="Override CODEX_HOME (default: ~/.codex)")
    parser.add_argument("--python", default=sys.executable, help="Python interpreter for timer_mcp.py")
    parser.add_argument("--uninstall", action="store_true", help="Remove codex-timer skill and MCP config entry")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files")
    args = parser.parse_args(argv)

    home = args.codex_home.expanduser().resolve() if args.codex_home else default_codex_home()
    res = uninstall(home, dry_run=args.dry_run) if args.uninstall else install(home, args.python, dry_run=args.dry_run)

    if res["action"] == "install":
        prefix = "[DRY RUN] " if args.dry_run else ""
        print(f"{prefix}Installed codex-timer skill -> {res['skill_dir']}")
        print(f"{prefix}Updated Codex MCP config   -> {res['config_path']}")
        print("\nRestart Codex Desktop (or open a new session) to load codex-timer.")
    else:
        prefix = "[DRY RUN] " if args.dry_run else ""
        print(f"{prefix}Removed skill ({res['removed_skill']}) and config entry ({res['removed_config_block']}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
