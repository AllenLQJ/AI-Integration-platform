"""Sync all canonical skills (SKILL.md + bundled templates/references) to mirror roots; --check never writes.

Run with Python 3.10+ from any directory. No Hub, credentials, or dependencies needed.
"""

import argparse
import os
from pathlib import Path
import stat
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = Path("skills")
PACKAGE_MIRROR_ROOT = Path("src/agent_hub/skills")
TARGET_ROOTS = (
    Path(".agents/skills"),
    Path(".claude/skills"),
    PACKAGE_MIRROR_ROOT,
)


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = path.lstat()
    except FileNotFoundError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _ensure_safe_path(root: Path, target: Path) -> Path:
    """Reject symlinks/Windows junctions along every component from root and require containment."""
    if _is_reparse_or_symlink(root):
        raise OSError(f"Refusing symlink or reparse point at repository root: {root}")
    resolved_root = root.resolve()
    rel = target.relative_to(root)
    current = root
    for part in rel.parts:
        current = current / part
        if _is_reparse_or_symlink(current):
            raise OSError(f"Refusing symlink or reparse point in managed path: {current}")
    resolved_target = target.resolve()
    if resolved_target != resolved_root and not resolved_target.is_relative_to(resolved_root):
        raise OSError(f"Path escapes repository root {root}: {target}")
    return resolved_target


def _safe_mkdir(root: Path, directory: Path) -> None:
    """Validate every component from root and create missing directories without following links."""
    _ensure_safe_path(root, directory)
    rel = directory.relative_to(root)
    current = root
    for part in rel.parts:
        current = current / part
        if _is_reparse_or_symlink(current):
            raise OSError(f"Refusing symlink or reparse point in directory path: {current}")
        if current.exists():
            if not current.is_dir():
                raise OSError(f"Expected directory at path: {current}")
        else:
            current.mkdir()
    _ensure_safe_path(root, directory)


def _discover_skill_dirs(root: Path) -> list[Path]:
    source_dir = root / SOURCE_ROOT
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Canonical skills directory not found: {source_dir}")
    _ensure_safe_path(root, source_dir)
    dirs: list[Path] = []
    for skill_dir in sorted(p for p in source_dir.iterdir() if p.is_dir() and not p.name.startswith(".")):
        _ensure_safe_path(root, skill_dir)
        if (skill_dir / "SKILL.md").is_file():
            dirs.append(skill_dir)
    return dirs


def discover_skill_files(root: Path) -> list[Path]:
    """Return all relative paths under skills/<skill-name>/ for directories containing SKILL.md."""
    source_dir = root / SOURCE_ROOT
    files: list[Path] = []
    for skill_dir in _discover_skill_dirs(root):
        for file_path in sorted(skill_dir.rglob("*")):
            _ensure_safe_path(root, file_path)
            if file_path.is_file() and not any(
                part.startswith(".") or part == "__pycache__" for part in file_path.relative_to(skill_dir).parts
            ):
                files.append(file_path.relative_to(source_dir))
    return files


def _managed_skill_names(root: Path, canonical_names: list[str]) -> list[str]:
    """Combine canonical names with previously mirrored Hub package skill names."""
    names = set(canonical_names)
    pkg_base = root / PACKAGE_MIRROR_ROOT
    if pkg_base.exists():
        _ensure_safe_path(root, pkg_base)
        if not pkg_base.is_dir():
            raise OSError(f"Expected directory at package mirror root: {pkg_base}")
        for entry in pkg_base.iterdir():
            _ensure_safe_path(root, entry)
            if entry.is_dir() and not entry.name.startswith("."):
                names.add(entry.name)
    return sorted(names)


def discover_orphan_files(root: Path, managed_names: list[str], expected_files: set[Path]) -> list[Path]:
    """Return mirror paths inside managed directories that do not exist in canonical source."""
    orphans: list[Path] = []
    for target_root in TARGET_ROOTS:
        target_base = root / target_root
        if not target_base.exists():
            # Validate existing ancestor chain even when target_base does not exist yet.
            _ensure_safe_path(root, target_base)
            continue
        _ensure_safe_path(root, target_base)
        for skill_name in managed_names:
            skill_dir = target_base / skill_name
            if not skill_dir.exists():
                _ensure_safe_path(root, skill_dir)
                continue
            _ensure_safe_path(root, skill_dir)
            if not skill_dir.is_dir():
                raise OSError(f"Expected directory at mirror skill path: {skill_dir}")
            for existing in sorted(skill_dir.rglob("*")):
                _ensure_safe_path(root, existing)
                if existing.is_file():
                    rel_in_skills = existing.relative_to(target_base)
                    if rel_in_skills not in expected_files:
                        orphans.append(target_root / rel_in_skills)
    return orphans


def _prune_empty_dirs(root: Path, target_base: Path, directory: Path) -> None:
    if not directory.exists():
        return
    _ensure_safe_path(root, directory)
    if not directory.is_dir():
        return
    for subdir in sorted((p for p in directory.rglob("*") if p.is_dir()), reverse=True):
        _ensure_safe_path(root, subdir)
        try:
            subdir.rmdir()
        except OSError:
            pass
    if directory != target_base:
        try:
            directory.rmdir()
        except OSError:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Report missing/stale mirrors without writing")
    args = parser.parse_args()
    try:
        skill_dirs = _discover_skill_dirs(ROOT)
        skill_names = [d.name for d in skill_dirs]
        rel_files = discover_skill_files(ROOT)
        expected_set = set(rel_files)
        managed_names = _managed_skill_names(ROOT, skill_names)
        stale: list[tuple[Path, str]] = []
        source_dir = ROOT / SOURCE_ROOT
        for rel_file in rel_files:
            src_path = source_dir / rel_file
            _ensure_safe_path(ROOT, src_path)
            # Universal newlines avoids false drift from Git's Windows CRLF checkout.
            content = src_path.read_text(encoding="utf-8")
            for target_root in TARGET_ROOTS:
                relative_target = target_root / rel_file
                target = ROOT / relative_target
                _ensure_safe_path(ROOT, target)
                if target.exists() and target.is_file() and target.read_text(encoding="utf-8") == content:
                    continue
                stale.append((relative_target, content))
        orphans = discover_orphan_files(ROOT, managed_names, expected_set)
        if args.check:
            for relative_target, _ in stale:
                print(f"Missing or stale: {relative_target.as_posix()}")
            for relative_orphan in orphans:
                print(f"Extra or orphan: {relative_orphan.as_posix()}")
        else:
            for relative_target, content in stale:
                target = ROOT / relative_target
                _safe_mkdir(ROOT, target.parent)
                _ensure_safe_path(ROOT, target)
                if target.exists() and not target.is_file():
                    raise OSError(f"Refusing to overwrite non-file mirror target: {target}")
                fd, tmp_name = tempfile.mkstemp(prefix=".sync-", suffix=".tmp", dir=str(target.parent))
                tmp_path = Path(tmp_name)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(content.encode("utf-8"))
                    os.replace(tmp_path, target)
                except Exception:
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                    raise
                print(f"Synced: {relative_target.as_posix()}")
            for relative_orphan in orphans:
                orphan_path = ROOT / relative_orphan
                _ensure_safe_path(ROOT, orphan_path)
                orphan_path.unlink()
                print(f"Removed orphan: {relative_orphan.as_posix()}")
            for target_root in TARGET_ROOTS:
                target_base = ROOT / target_root
                if not target_base.exists():
                    continue
                _ensure_safe_path(ROOT, target_base)
                for skill_name in managed_names:
                    _prune_empty_dirs(ROOT, target_base, target_base / skill_name)
    except (OSError, UnicodeError) as error:
        print(f"Skill sync failed: {error}", file=sys.stderr)
        return 2
    if args.check and (stale or orphans):
        print("Run: python scripts/sync_skills.py")
        return 1
    print(f"Skill mirrors are up to date ({len(rel_files)} canonical file(s)).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
