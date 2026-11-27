"""Initialize SPEC.md and docs/plan.md from plan-code-review-workflow templates.

Usage:
    python scripts/init_pcr_handoff.py --feature "Multi-model router"
    python scripts/init_pcr_handoff.py --feature "Auth refactor" --work-item wi_123 --force
"""

import argparse
from datetime import datetime
import os
from pathlib import Path
import stat
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = ROOT / "skills" / "plan-code-review-workflow" / "templates"


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = path.lstat()
    except FileNotFoundError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _resolve_repo_relative_output(raw_path: str, root: Path) -> Path:
    candidate = Path(raw_path)
    if not raw_path or candidate.is_absolute():
        raise ValueError(f"Output path must be relative to repository root: {raw_path}")
    if _is_reparse_or_symlink(root):
        raise ValueError(f"Refusing symlink or reparse point at repository root: {root}")
    resolved_root = root.resolve()
    joined = root / candidate
    current = root
    for part in candidate.parts:
        current = current / part
        if _is_reparse_or_symlink(current):
            raise ValueError(f"Refusing symlink or reparse point in output path: {current}")
    resolved = joined.resolve()
    if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
        raise ValueError(f"Output path escapes repository root: {raw_path}")
    if resolved.exists() and not resolved.is_file():
        raise ValueError(f"Output path exists and is not a regular file: {raw_path}")
    return resolved


def _safe_mkdir(root: Path, directory: Path) -> None:
    resolved_root = root.resolve()
    rel = directory.relative_to(resolved_root)
    current = resolved_root
    for part in rel.parts:
        current = current / part
        if _is_reparse_or_symlink(current):
            raise ValueError(f"Refusing symlink or reparse point in output directory: {current}")
        if current.exists():
            if not current.is_dir():
                raise ValueError(f"Output parent exists and is not a directory: {current}")
        else:
            current.mkdir()


def _atomic_write_text(root: Path, destination: Path, content: str, *, force: bool) -> None:
    _safe_mkdir(root, destination.parent)
    if not force:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(destination, flags, 0o666)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        return
    fd, tmp_name = tempfile.mkstemp(prefix=".pcr-", suffix=".tmp", dir=str(destination.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_path, destination)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def render_template(template_path: Path, feature: str, work_item: str, branch: str) -> str:
    now = datetime.now()
    content = template_path.read_text(encoding="utf-8")
    replacements = {
        "<Feature / Refactor Name>": feature,
        "<optional Hub work_item_id>": work_item or "TBD",
        "<branch or hub/<task_id>>": branch or "TBD",
        "YYYY-MM-DD HH:MM": now.strftime("%Y-%m-%d %H:%M"),
        "YYYY-MM-DD": now.strftime("%Y-%m-%d"),
    }
    for old, new in replacements.items():
        content = content.replace(old, new)
    return content


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--feature", required=True, help="Feature or refactor name")
    parser.add_argument("--work-item", default="", help="Optional Agent Hub work_item_id")
    parser.add_argument("--branch", default="", help="Optional Git branch or hub/<task_id> worktree")
    parser.add_argument("--spec-path", default="SPEC.md", help="Output path for SPEC.md (relative to repo root)")
    parser.add_argument("--plan-path", default="docs/plan.md", help="Output path for docs/plan.md (relative to repo root)")
    parser.add_argument("--force", action="store_true", help="Overwrite existing SPEC.md or docs/plan.md")
    args = parser.parse_args()

    resolved_root = ROOT.resolve()
    try:
        spec_out = _resolve_repo_relative_output(args.spec_path, ROOT)
        plan_out = _resolve_repo_relative_output(args.plan_path, ROOT)
    except (OSError, ValueError) as error:
        print(f"Invalid output path: {error}", file=sys.stderr)
        return 2

    if spec_out == plan_out or (spec_out.exists() and plan_out.exists() and spec_out.samefile(plan_out)):
        print("Invalid output path: --spec-path and --plan-path must not resolve to the same file", file=sys.stderr)
        return 2

    targets = [
        (TEMPLATE_DIR / "SPEC.md", spec_out, spec_out.relative_to(resolved_root).as_posix()),
        (TEMPLATE_DIR / "plan.md", plan_out, plan_out.relative_to(resolved_root).as_posix()),
    ]
    for template_path, output_path, _ in targets:
        if not template_path.is_file():
            print(f"Template not found: {template_path}", file=sys.stderr)
            return 2
        if output_path.exists() and not args.force:
            print(f"Refusing to overwrite existing file (pass --force): {output_path}", file=sys.stderr)
            return 1

    rendered_targets = [
        (output_path, rel_display, render_template(template_path, args.feature, args.work_item, args.branch))
        for template_path, output_path, rel_display in targets
    ]
    for output_path, rel_display, rendered in rendered_targets:
        try:
            _atomic_write_text(ROOT, output_path, rendered, force=args.force)
        except FileExistsError:
            print(f"Refusing to overwrite existing file (pass --force): {output_path}", file=sys.stderr)
            return 1
        print(f"Created: {rel_display}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
