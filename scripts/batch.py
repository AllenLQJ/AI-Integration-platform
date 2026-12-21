"""Batch progression helper for controller workflows (candidate verification & stage landing).

Usage:
    python scripts/batch.py candidate --task <id> --base <B> --allow <path> ... --checkout <dir> [--hub-data <dir>]
    python scripts/batch.py land --stage <branch> --commit <C> --base <base> --allow <path> ... [--test <pattern> ...] [--apply] [--keep]

Standard library only; safe to run from any git repository root.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_STAGE_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_FORBIDDEN_STAGE_REFS = frozenset({"refs/heads/main", "refs/heads/master"})


def _run_git(
    args: list[str],
    *,
    cwd: Path,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        input=input_bytes,
        capture_output=True,
    )


def _git_text(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
    )


def _resolve_commit(ref: str, *, cwd: Path) -> str | None:
    proc = _git_text(
        ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
        cwd=cwd,
    )
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def _is_symbolic_ref(ref: str, *, cwd: Path) -> bool:
    proc = _git_text(["symbolic-ref", "-q", ref], cwd=cwd)
    return proc.returncode == 0


def _is_ancestor(ancestor: str, descendant: str, *, cwd: Path) -> bool:
    proc = _git_text(["merge-base", "--is-ancestor", ancestor, descendant], cwd=cwd)
    return proc.returncode == 0


def _merge_commits(base: str, head: str, *, cwd: Path) -> list[str]:
    proc = _git_text(["rev-list", "--merges", f"{base}..{head}"], cwd=cwd)
    if proc.returncode != 0:
        return ["<rev-list failed>"]
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _changed_paths(base: str, head: str, *, cwd: Path) -> list[str] | None:
    proc = _run_git(["diff", "--name-only", "--no-renames", "-z", base, head], cwd=cwd)
    if proc.returncode != 0:
        return None
    raw = proc.stdout
    if not raw:
        return []
    return [p.decode("utf-8", errors="surrogateescape") for p in raw.split(b"\x00") if p]


def _normalize_allow(entry: str) -> str:
    while entry.startswith("./"):
        entry = entry[2:]
    return entry


def _path_allowed(path: str, allow_list: list[str]) -> bool:
    for raw in allow_list:
        rule = _normalize_allow(raw)
        if not rule:
            continue
        if rule.endswith("/"):
            if path.startswith(rule):
                return True
        elif path == rule:
            return True
    return False


def _check_no_replace_or_grafts(*, cwd: Path) -> tuple[bool, str]:
    replace_proc = _git_text(["for-each-ref", "--format=%(refname)", "refs/replace"], cwd=cwd)
    if replace_proc.returncode != 0:
        return False, f"for-each-ref failed: {replace_proc.stderr.strip()}"
    replace_refs = [line for line in replace_proc.stdout.splitlines() if line.strip()]
    if replace_refs:
        return False, f"found replace refs: {', '.join(replace_refs[:5])}"

    common_proc = _git_text(["rev-parse", "--git-common-dir"], cwd=cwd)
    if common_proc.returncode != 0:
        return False, f"rev-parse --git-common-dir failed: {common_proc.stderr.strip()}"
    common_dir = (cwd / common_proc.stdout.strip()).resolve()
    grafts = common_dir / "info" / "grafts"
    if grafts.exists():
        return False, f"grafts file exists: {grafts}"

    return True, "no replace refs or grafts"


def _patch_id(base: str, head: str, *, cwd: Path) -> tuple[str | None, str]:
    diff_proc = _run_git(["diff", "--no-ext-diff", "--no-textconv", base, head], cwd=cwd)
    if diff_proc.returncode != 0:
        return None, f"git diff failed: {diff_proc.stderr.decode('utf-8', errors='replace').strip()}"
    pid_proc = _run_git(["patch-id", "--stable"], cwd=cwd, input_bytes=diff_proc.stdout)
    if pid_proc.returncode != 0:
        return None, f"git patch-id failed: {pid_proc.stderr.decode('utf-8', errors='replace').strip()}"
    text = pid_proc.stdout.decode("utf-8", errors="replace").strip()
    if not text:
        return "", "empty patch-id"
    return text.split()[0], ""


def _status_clean(worktree: Path) -> tuple[bool, str]:
    proc = _git_text(
        ["status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"],
        cwd=worktree,
    )
    if proc.returncode != 0:
        return False, f"git status failed: {proc.stderr.strip()}"
    if proc.stdout:
        lines = proc.stdout.splitlines()
        return False, f"dirty ({len(lines)} item(s), e.g. {lines[0]})"
    return True, "clean"


def _print_check(ok: bool, name: str, detail: str = "") -> bool:
    tag = "OK  " if ok else "FAIL"
    suffix = f": {detail}" if detail else ""
    print(f"{tag} {name}{suffix}")
    return ok


def _remove_worktree(repo_root: Path, worktree: Path, tmpdir: Path | None = None) -> tuple[bool, str]:
    errors: list[str] = []
    if worktree.exists():
        proc = _git_text(["worktree", "remove", "--force", "--", str(worktree)], cwd=repo_root)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            errors.append(f"worktree remove failed ({detail})")
    target_dir = tmpdir if tmpdir is not None else worktree
    if target_dir.exists():
        try:
            shutil.rmtree(target_dir)
        except OSError as exc:
            errors.append(f"rmtree failed ({exc})")
    if errors:
        return False, "; ".join(errors)
    return True, ""


def _validate_task_id(task_id: str) -> bool:
    return bool(_TASK_ID_RE.fullmatch(task_id))


def _validate_stage_name(stage: str) -> tuple[bool, str]:
    if not _STAGE_NAME_RE.fullmatch(stage):
        return False, f"invalid characters in stage name {stage!r}"
    if ".." in stage:
        return False, f"stage name must not contain '..': {stage!r}"
    if stage.startswith(("-", "/")):
        return False, f"stage name must not start with '-' or '/': {stage!r}"
    full_ref = f"refs/heads/{stage}"
    if full_ref in _FORBIDDEN_STAGE_REFS:
        return False, f"modifying {full_ref} is forbidden"
    return True, full_ref


def cmd_candidate(args: argparse.Namespace) -> int:
    repo_root = Path.cwd()
    if not _validate_task_id(args.task):
        print(f"FAIL resolve task_id: invalid task id {args.task!r} (expected 32 lowercase hex chars)", file=sys.stderr)
        return 1

    base_sha = _resolve_commit(args.base, cwd=repo_root)
    if base_sha is None:
        print(f"FAIL resolve --base: cannot resolve {args.base!r}", file=sys.stderr)
        return 1

    task_ref = f"refs/heads/hub/{args.task}"
    cand_sha = _resolve_commit(task_ref, cwd=repo_root)
    if cand_sha is None:
        print(f"FAIL resolve task branch: cannot resolve {task_ref!r}", file=sys.stderr)
        return 1

    all_ok = True

    # 1. B is ancestor of C
    anc_ok = _is_ancestor(base_sha, cand_sha, cwd=repo_root)
    all_ok &= _print_check(anc_ok, "ancestor", f"{base_sha[:12]} <= {cand_sha[:12]}")

    # 2. B != C (empty diff fails)
    changed = _changed_paths(base_sha, cand_sha, cwd=repo_root)
    if changed is None:
        all_ok &= _print_check(False, "non-empty-diff", "git diff failed")
        changed_list: list[str] = []
    else:
        changed_list = changed
        non_empty = (base_sha != cand_sha) and len(changed_list) > 0
        detail = f"{len(changed_list)} file(s)" if non_empty else ("B == C" if base_sha == cand_sha else "empty diff")
        all_ok &= _print_check(non_empty, "non-empty-diff", detail)

    # 3. No merge commits in B..C
    merges = _merge_commits(base_sha, cand_sha, cwd=repo_root)
    all_ok &= _print_check(
        len(merges) == 0,
        "no-merges",
        "none" if not merges else f"found {len(merges)} merge commit(s): {merges[0][:12]}",
    )

    # 4. Changed paths within allow list
    disallowed = [p for p in changed_list if not _path_allowed(p, args.allow)]
    all_ok &= _print_check(
        changed is not None and len(disallowed) == 0,
        "allowlist",
        "all paths allowed" if not disallowed else f"disallowed: {', '.join(disallowed[:10])}",
    )

    # 5. No replace refs or grafts
    rg_ok, rg_detail = _check_no_replace_or_grafts(cwd=repo_root)
    all_ok &= _print_check(rg_ok, "no-replace-or-grafts", rg_detail)

    # 6. Hub worktree clean if exists
    hub_data = Path(args.hub_data).expanduser()
    hub_wt = hub_data / "worktrees" / args.task
    if hub_wt.exists():
        wt_ok, wt_detail = _status_clean(hub_wt)
        all_ok &= _print_check(wt_ok, "hub-worktree-clean", f"{hub_wt}: {wt_detail}")
    else:
        all_ok &= _print_check(True, "hub-worktree-clean", f"{hub_wt} not present")

    # 7. Checkout directory must not already exist (resolved absolute path)
    checkout_path = Path(args.checkout).expanduser().resolve()
    if checkout_path.exists():
        all_ok &= _print_check(False, "checkout-absent", f"{checkout_path} already exists")
    else:
        all_ok &= _print_check(True, "checkout-absent", str(checkout_path))

    if not all_ok:
        return 1

    # Create detached worktree at C and verify HEAD == C; roll back on failure
    add_proc = _git_text(["worktree", "add", "--detach", "--", str(checkout_path), cand_sha], cwd=repo_root)
    if add_proc.returncode != 0:
        _print_check(False, "worktree-add", add_proc.stderr.strip() or "git worktree add failed")
        cleanup_ok, cleanup_err = _remove_worktree(repo_root, checkout_path)
        if not cleanup_ok:
            print(f"WARN cleanup: {cleanup_err}")
        return 1

    head_sha = _resolve_commit("HEAD", cwd=checkout_path)
    if head_sha != cand_sha:
        _print_check(False, "checkout-head", f"expected {cand_sha}, got {head_sha}")
        cleanup_ok, cleanup_err = _remove_worktree(repo_root, checkout_path)
        if not cleanup_ok:
            print(f"WARN cleanup: {cleanup_err}")
        return 1

    _print_check(True, "checkout-head", head_sha[:12])
    print(f"RESULT candidate C={cand_sha} checkout={checkout_path}")
    return 0


def cmd_land(args: argparse.Namespace) -> int:
    repo_root = Path.cwd()
    stage_ok, stage_info = _validate_stage_name(args.stage)
    if not stage_ok:
        print(f"FAIL stage: {stage_info}", file=sys.stderr)
        return 1
    stage_ref = stage_info

    if _is_symbolic_ref(stage_ref, cwd=repo_root):
        print(f"FAIL stage: {stage_ref} is a symbolic ref", file=sys.stderr)
        return 1

    stage_sha = _resolve_commit(stage_ref, cwd=repo_root)
    if stage_sha is None:
        print(f"FAIL resolve --stage: cannot resolve {stage_ref!r}", file=sys.stderr)
        return 1

    cand_sha = _resolve_commit(args.commit, cwd=repo_root)
    if cand_sha is None:
        print(f"FAIL resolve --commit: cannot resolve {args.commit!r}", file=sys.stderr)
        return 1

    orig_base_sha = _resolve_commit(args.base, cwd=repo_root)
    if orig_base_sha is None:
        print(f"FAIL resolve --base: cannot resolve {args.base!r}", file=sys.stderr)
        return 1

    tmpdir = Path(tempfile.mkdtemp(prefix="batch-land-")).resolve()
    worktree = (tmpdir / "tree").resolve()
    keep_worktree = bool(args.keep)
    c_prime: str | None = None
    applied = False
    all_ok = True
    cleaned_up = False

    try:
        if _is_ancestor(stage_sha, cand_sha, cwd=repo_root):
            c_prime = cand_sha
            add_proc = _git_text(["worktree", "add", "--detach", "--", str(worktree), c_prime], cwd=repo_root)
            if add_proc.returncode != 0:
                _print_check(False, "worktree-add", add_proc.stderr.strip() or "git worktree add failed")
                keep_worktree = False
                return 1
            actual = _resolve_commit("HEAD", cwd=worktree)
            if actual != c_prime:
                _print_check(False, "checkout-head", f"expected {c_prime}, got {actual}")
                keep_worktree = False
                return 1
            _print_check(True, "prepare", f"fast-forward {c_prime[:12]}")
        else:
            if not _is_ancestor(orig_base_sha, cand_sha, cwd=repo_root):
                _print_check(False, "cherry-pick", f"--base {orig_base_sha[:12]} is not an ancestor of {cand_sha[:12]}")
                keep_worktree = False
                return 1
            add_proc = _git_text(["worktree", "add", "--detach", "--", str(worktree), stage_sha], cwd=repo_root)
            if add_proc.returncode != 0:
                _print_check(False, "worktree-add", add_proc.stderr.strip() or "git worktree add failed")
                keep_worktree = False
                return 1
            cp_proc = _git_text(["cherry-pick", f"{orig_base_sha}..{cand_sha}"], cwd=worktree)
            if cp_proc.returncode != 0:
                _git_text(["cherry-pick", "--abort"], cwd=worktree)
                _print_check(
                    False,
                    "cherry-pick",
                    cp_proc.stderr.strip().splitlines()[0] if cp_proc.stderr.strip() else "conflict or failure",
                )
                keep_worktree = False
                return 1
            c_prime = _resolve_commit("HEAD", cwd=worktree)
            if c_prime is None:
                _print_check(False, "cherry-pick", "cannot resolve HEAD after cherry-pick")
                keep_worktree = False
                return 1
            _print_check(True, "prepare", f"cherry-picked {orig_base_sha[:12]}..{cand_sha[:12]} -> {c_prime[:12]}")

        # 1. B is ancestor of C'
        anc_ok = _is_ancestor(stage_sha, c_prime, cwd=repo_root)
        all_ok &= _print_check(anc_ok, "ancestor", f"{stage_sha[:12]} <= {c_prime[:12]}")

        # 2. No merge commits in B..C'
        merges = _merge_commits(stage_sha, c_prime, cwd=repo_root)
        all_ok &= _print_check(
            len(merges) == 0,
            "no-merges",
            "none" if not merges else f"found {len(merges)} merge commit(s): {merges[0][:12]}",
        )

        # 3. Changed paths in B..C' within allow list
        changed = _changed_paths(stage_sha, c_prime, cwd=repo_root)
        if changed is None:
            all_ok &= _print_check(False, "allowlist", "git diff failed")
        else:
            disallowed = [p for p in changed if not _path_allowed(p, args.allow)]
            all_ok &= _print_check(
                len(disallowed) == 0,
                "allowlist",
                f"{len(changed)} path(s) allowed" if not disallowed else f"disallowed: {', '.join(disallowed[:10])}",
            )

        # 4. Patch-ID matches between orig_base..C and B..C'
        pid_orig, err_orig = _patch_id(orig_base_sha, cand_sha, cwd=repo_root)
        pid_new, err_new = _patch_id(stage_sha, c_prime, cwd=repo_root)
        if pid_orig is None or pid_new is None:
            all_ok &= _print_check(False, "patch-id", err_orig or err_new)
        elif not pid_orig or not pid_new:
            all_ok &= _print_check(False, "patch-id", "empty diff")
        elif pid_orig != pid_new:
            all_ok &= _print_check(False, "patch-id", f"{pid_orig[:12]} != {pid_new[:12]}")
        else:
            all_ok &= _print_check(True, "patch-id", pid_new[:12])

        # 5. No replace refs or grafts
        rg_ok, rg_detail = _check_no_replace_or_grafts(cwd=repo_root)
        all_ok &= _print_check(rg_ok, "no-replace-or-grafts", rg_detail)

        # 6. Pre-test cleanliness & tests & post-test cleanliness & HEAD check
        if all_ok:
            clean_before, before_detail = _status_clean(worktree)
            all_ok &= _print_check(clean_before, "status-before-tests", before_detail)

            if clean_before and args.test:
                test_env = dict(os.environ)
                test_env["PYTHONPATH"] = "src"
                test_env["PYTHONDONTWRITEBYTECODE"] = "1"
                for pattern in args.test:
                    proc = subprocess.run(
                        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", pattern],
                        cwd=worktree,
                        env=test_env,
                        capture_output=True,
                        text=True,
                    )
                    output = proc.stdout + proc.stderr
                    lines = [line for line in output.splitlines() if line.strip()]
                    ran_match = re.search(r"^Ran (\d+) tests? in .*$", output, re.M)
                    ran_count = int(ran_match.group(1)) if ran_match else None
                    ran_line = ran_match.group(0) if ran_match else "Ran ? tests"
                    last_line = lines[-1] if lines else ""
                    t_ok = (proc.returncode == 0) and (ran_count is not None) and (ran_count > 0)
                    all_ok &= _print_check(
                        t_ok,
                        "test",
                        f"pattern={pattern} exit={proc.returncode} {ran_line} | {last_line}",
                    )

            clean_after, after_detail = _status_clean(worktree)
            all_ok &= _print_check(clean_after, "status-after-tests", after_detail)

            head_after = _resolve_commit("HEAD", cwd=worktree)
            head_ok = head_after == c_prime
            all_ok &= _print_check(
                head_ok,
                "head-after-tests",
                head_after[:12] if head_ok and head_after else f"expected {c_prime[:12]}, got {head_after}",
            )

        # 7. Optional CAS update-ref (--no-deref + non-symbolic-ref check)
        if args.apply and all_ok:
            if _is_symbolic_ref(stage_ref, cwd=repo_root):
                all_ok &= _print_check(False, "update-ref", f"{stage_ref} is a symbolic ref")
            else:
                upd = _git_text(["update-ref", "--no-deref", stage_ref, c_prime, stage_sha], cwd=repo_root)
                if upd.returncode != 0:
                    detail = upd.stderr.strip() or "update-ref failed"
                    all_ok &= _print_check(False, "update-ref", f"版本漂移 ({detail})")
                else:
                    applied = True
                    _print_check(True, "update-ref", f"{stage_ref} {stage_sha[:12]} -> {c_prime[:12]}")

        cleanup_failed = False
        if keep_worktree and worktree.exists():
            print(f"KEPT worktree={worktree}")
            cleaned_up = True
        else:
            cleanup_ok, cleanup_err = _remove_worktree(repo_root, worktree, tmpdir)
            cleaned_up = True
            if not cleanup_ok:
                cleanup_failed = True
                all_ok = False
                applied_note = f" (已合入 {stage_ref} -> {c_prime})" if applied else ""
                print(f"WARN cleanup: {cleanup_err}{applied_note}")

        cleanup_suffix = " cleanup=failed" if cleanup_failed else ""
        print(f"RESULT land B={stage_sha} C'={c_prime} applied={'yes' if applied else 'no'}{cleanup_suffix}")
        return 0 if all_ok else 1
    finally:
        if not cleaned_up and not keep_worktree and tmpdir.exists():
            cleanup_ok, cleanup_err = _remove_worktree(repo_root, worktree, tmpdir)
            if not cleanup_ok:
                print(f"WARN cleanup: {cleanup_err}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="batch.py",
        description="Batch progression helper for candidate verification and stage landing.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_cand = sub.add_parser("candidate", help="Verify a task candidate commit and create a detached checkout.")
    p_cand.add_argument("--task", required=True, help="Hub task ID (32 lowercase hex chars, refs/heads/hub/<task_id>).")
    p_cand.add_argument("--base", required=True, help="Expected base commit or ref (B).")
    p_cand.add_argument(
        "--allow",
        action="append",
        required=True,
        help="Allowed file path (exact) or directory prefix (ending with /). Repeatable.",
    )
    p_cand.add_argument("--checkout", required=True, help="Destination directory for detached checkout (must not exist).")
    p_cand.add_argument(
        "--hub-data",
        default="~/.agent-hub",
        help="Hub data directory (default: ~/.agent-hub).",
    )
    p_cand.set_defaults(func=cmd_candidate)

    p_land = sub.add_parser("land", help="Verify/cherry-pick a candidate onto stage, run tests, and optionally apply.")
    p_land.add_argument("--stage", required=True, help="Stage branch name (without refs/heads/).")
    p_land.add_argument("--commit", required=True, help="Candidate commit or ref (C).")
    p_land.add_argument("--base", required=True, help="Original base commit or ref of C.")
    p_land.add_argument(
        "--allow",
        action="append",
        required=True,
        help="Allowed file path (exact) or directory prefix (ending with /). Repeatable.",
    )
    p_land.add_argument(
        "--test",
        action="append",
        default=[],
        help="unittest discover -p pattern to run under tests/. Repeatable.",
    )
    p_land.add_argument("--apply", action="store_true", help="Advance stage ref via CAS update-ref if all checks pass.")
    p_land.add_argument("--keep", action="store_true", help="Keep the temporary worktree and print its path.")
    p_land.set_defaults(func=cmd_land)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
