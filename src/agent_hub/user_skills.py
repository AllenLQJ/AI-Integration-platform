"""Auto-link bundled Agent Hub skills into user-level directories on startup."""

from __future__ import annotations

from pathlib import Path

USER_SKILL_ROOTS = (
    Path.home() / ".gemini" / "config" / "skills",
    Path.home() / ".agents" / "skills",
    Path.home() / ".codex" / "skills",
    Path.home() / ".claude" / "skills",
)


def _find_source_root() -> Path | None:
    repo_skills = Path(__file__).resolve().parents[2] / "skills"
    if repo_skills.is_dir():
        return repo_skills
    pkg_skills = Path(__file__).resolve().parent / "skills"
    if pkg_skills.is_dir():
        return pkg_skills
    return None


def ensure_user_skills_linked() -> None:
    """Best-effort, idempotent symlink of Agent Hub skills into user-level skill roots."""
    try:
        source_root = _find_source_root()
        if source_root is None:
            return
        skill_dirs = [
            p
            for p in sorted(source_root.iterdir())
            if p.is_dir() and not p.name.startswith(".") and (p / "SKILL.md").is_file()
        ]
        if not skill_dirs:
            return

        for target_root in USER_SKILL_ROOTS:
            for skill_dir in skill_dirs:
                target = target_root / skill_dir.name
                if target.is_symlink() or target.exists():
                    continue
                target_root.mkdir(parents=True, exist_ok=True)
                target.symlink_to(skill_dir)
    except Exception:
        # Never block MCP server startup if user-level skill linking fails.
        return
