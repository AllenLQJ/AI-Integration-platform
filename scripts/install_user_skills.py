"""Symlink canonical repository skills into user-level directories for all local agents.

Targets:
  - ~/.gemini/config/skills  (Antigravity)
  - ~/.agents/skills         (Shared / Orca / general agents)
  - ~/.codex/skills          (Codex CLI)
  - ~/.claude/skills         (Claude Code)

Run with Python 3.10+ from any directory.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = ROOT / "skills"

USER_SKILL_ROOTS = (
    Path.home() / ".gemini" / "config" / "skills",
    Path.home() / ".agents" / "skills",
    Path.home() / ".codex" / "skills",
    Path.home() / ".claude" / "skills",
)


def discover_skills(source_root: Path) -> list[Path]:
    """Return sorted skill directories under skills/ that contain SKILL.md."""
    if not source_root.is_dir():
        raise FileNotFoundError(f"Canonical skills directory not found: {source_root}")
    return [
        p
        for p in sorted(source_root.iterdir())
        if p.is_dir() and not p.name.startswith(".") and (p / "SKILL.md").is_file()
    ]


def link_skill(skill_dir: Path, target_root: Path, *, dry_run: bool = False, force: bool = False) -> str:
    """Create or verify a symlink from target_root/<skill_name> to skill_dir."""
    target = target_root / skill_dir.name
    if target.is_symlink():
        if target.resolve() == skill_dir.resolve():
            return f"ok (already linked): {target}"
        if not force:
            return f"skip (symlink points elsewhere, use --force): {target} -> {target.resolve()}"
        if not dry_run:
            target.unlink()
    elif target.exists():
        return f"skip (non-symlink exists): {target}"

    if not dry_run:
        target_root.mkdir(parents=True, exist_ok=True)
        target.symlink_to(skill_dir)
    return f"linked: {target} -> {skill_dir}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Symlink Agent Hub skills into user-level directories.")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying anything.")
    parser.add_argument("--force", action="store_true", help="Replace existing symlinks pointing elsewhere.")
    args = parser.parse_args(argv)

    skills = discover_skills(SOURCE_ROOT)
    if not skills:
        print(f"No skills found under {SOURCE_ROOT}", file=sys.stderr)
        return 1

    for target_root in USER_SKILL_ROOTS:
        for skill_dir in skills:
            status = link_skill(skill_dir, target_root, dry_run=args.dry_run, force=args.force)
            print(status)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
