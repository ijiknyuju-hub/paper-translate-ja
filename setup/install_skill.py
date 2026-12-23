#!/usr/bin/env python3
"""Install or sync the paper-ja skill files from this repository into a skill directory."""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = REPO_ROOT / "skill"
SCRIPTS_DIR = REPO_ROOT / "scripts"


def default_destinations(target: str) -> list[Path]:
    home = Path.home()
    if target == "claude":
        return [home / ".claude/skills/paper-ja"]
    if target == "agents":
        return [home / ".agents/skills/paper-ja"]
    if target == "both":
        return [home / ".claude/skills/paper-ja", home / ".agents/skills/paper-ja"]
    raise ValueError(f"Unknown target: {target}")


def sync_skill(dest: Path, *, clean: bool = False) -> dict:
    dest = dest.expanduser().resolve()
    ref_dst = dest / "references"
    scr_dst = dest / "scripts"
    ref_dst.mkdir(parents=True, exist_ok=True)
    scr_dst.mkdir(parents=True, exist_ok=True)

    if clean:
        for p in ref_dst.glob("*"):
            if p.is_file():
                p.unlink()
        for p in scr_dst.glob("*.py"):
            p.unlink()
        pycache = scr_dst / "__pycache__"
        if pycache.exists():
            shutil.rmtree(pycache)

    copied: list[str] = []
    shutil.copy2(SKILL_DIR / "SKILL.md", dest / "SKILL.md")
    copied.append("SKILL.md")

    for src in sorted((SKILL_DIR / "references").glob("*")):
        if src.is_file():
            shutil.copy2(src, ref_dst / src.name)
            copied.append(f"references/{src.name}")

    for src in sorted(SCRIPTS_DIR.glob("*.py")):
        if src.name.startswith("test_"):
            continue
        shutil.copy2(src, scr_dst / src.name)
        copied.append(f"scripts/{src.name}")

    return {"dest": str(dest), "files": len(copied), "cleaned": clean}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dest", type=Path, action="append", default=None,
                    help="Explicit destination skill folder (repeatable; overrides --target)")
    ap.add_argument("--target", choices=("claude", "agents", "both"), default="claude",
                    help="Standard skill folder when --dest is omitted (default: claude)")
    ap.add_argument("--clean", action="store_true",
                    help="Remove stale .py files and __pycache__ under destination scripts/ before syncing")
    args = ap.parse_args(argv)

    dests = args.dest if args.dest else default_destinations(args.target)
    for dest in dests:
        res = sync_skill(dest, clean=args.clean)
        print(f"Synced {res['files']} files -> {res['dest']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
