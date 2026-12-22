"""Batch progression helper for controller workflows (candidate verification & stage landing).

Usage:
    python scripts/batch.py candidate --task <id> --base <B> --allow <path> ... --checkout <dir> [--hub-data <dir>]
    python scripts/batch.py land --stage <stage/name> --commit <C> --base <base> --allow <path> ... [--test <pattern> ...] [--apply] [--keep]

Standard library only; safe to run from any git repository root.

Git hardening & boundaries:
- All git subprocesses inject safe `-c` overrides (hooks, fsmonitor, pager, external diff,
  signing, SSH/credential helpers, submodule recursion) and strip repo-redirecting `GIT_*`
  variables while preserving inherited `GIT_CONFIG_COUNT` and global user config.
- Commands that touch working-tree content probe `filter.*` in the same `cwd` context before
  execution and disable clean/smudge/process filters (fail-closed on probe errors/timeouts);
  merge commands similarly refuse execution if any `merge.<name>.driver` is active.
- Because filters are disabled, git-lfs repositories will check out raw pointer files rather
  than smudged LFS objects.
- Probing and executing the main git command are separate processes (TOCTOU window remains if
  repo config is modified concurrently).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

_TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_FULL_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_STAGE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_PRESERVED_GIT_CONFIG_ITEM_RE = re.compile(r"^GIT_CONFIG_(?:KEY|VALUE)_[0-9]+$")

_GIT_PROBE_TIMEOUT = 10

_SAFE_GIT_CONFIG: tuple[str, ...] = (
    "--no-pager",
    "-c", "core.fsmonitor=false",
    "-c", f"core.hooksPath={os.devnull}",
    "-c", f"core.attributesFile={os.devnull}",
    "-c", "core.pager=",
    "-c", "diff.external=",
    "-c", "diff.submodule=short",
    "-c", "core.askPass=",
    "-c", "credential.helper=",
    "-c", f"core.sshCommand={os.devnull}",
    "-c", "commit.gpgSign=false",
    "-c", "tag.gpgSign=false",
    "-c", f"gpg.program={os.devnull}",
    "-c", f"gpg.openpgp.program={os.devnull}",
    "-c", f"gpg.x509.program={os.devnull}",
    "-c", f"gpg.ssh.program={os.devnull}",
    "-c", f"gpg.ssh.defaultKeyCommand={os.devnull}",
    "-c", "log.showSignature=false",
    "-c", "submodule.recurse=false",
    "-c", "advice.graftFileDeprecated=false",
)

# Subcommands that only read/write refs, objects, or stdin without converting worktree content.
_FILTER_FREE_COMMANDS = frozenset({
    "config",
    "rev-parse",
    "for-each-ref",
    "merge-base",
    "rev-list",
    "show-ref",
    "symbolic-ref",
    "update-ref",
    "patch-id",
})

_PATCH_DIFF_COMMANDS = frozenset({
    "diff",
    "diff-files",
    "diff-index",
    "diff-tree",
    "log",
    "show",
    "whatchanged",
})

_MERGE_COMMANDS = frozenset({
    "am",
    "cherry-pick",
    "merge",
    "rebase",
    "revert",
    "stash",
})

# Keep inherited GIT_CONFIG_COUNT (e.g. from event_intake.py) and user global/identity vars,
# while stripping repo-redirecting and command-injecting GIT_* variables.
_PRESERVED_GIT_ENV_EXACT = frozenset({
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_CONFIG_SYSTEM",
    "GIT_CEILING_DIRECTORIES",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_AUTHOR_DATE",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_COMMITTER_DATE",
})


class _GitSafetyError(RuntimeError):
    """Fail-closed error raised when git config probing or hardening cannot complete safely."""

# Threat model: test code runs in the same Python process as this unittest wrapper,
# so malicious test code could still locate and forge the result file. This layer
# only prevents false positives (e.g. testsRun=0) and crude spoofing (e.g. printing
# fake "Ran N tests / OK" lines to stderr followed by os._exit(0)); final trust
# rests on code review and controller re-runs.
_TEST_RUNNER_CODE = """\
import json, pathlib, sys, unittest

result_file, nonce, pattern = sys.argv[1], sys.argv[2], sys.argv[3]
suite = unittest.TestLoader().discover(start_dir="tests", pattern=pattern)
result = unittest.TextTestRunner(stream=sys.stderr).run(suite)
payload = {
    "nonce": nonce,
    "testsRun": result.testsRun,
    "failures": len(result.failures),
    "errors": len(result.errors),
    "skipped": len(result.skipped),
    "wasSuccessful": result.wasSuccessful(),
}
pathlib.Path(result_file).write_text(json.dumps(payload), encoding="utf-8")
sys.exit(0 if result.wasSuccessful() else 1)
"""


def _safe_git_env(extra_config_pairs: list[tuple[str, str]] | None = None) -> dict[str, str]:
    """Build a hardened git environment preserving inherited GIT_CONFIG_COUNT and user config."""
    env: dict[str, str] = {}
    for key, val in os.environ.items():
        upper = key.upper()
        if not upper.startswith("GIT_"):
            env[key] = val
        elif upper in _PRESERVED_GIT_ENV_EXACT or _PRESERVED_GIT_CONFIG_ITEM_RE.fullmatch(upper):
            env[key] = val

    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_GRAFT_FILE"] = os.devnull
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = ""

    if extra_config_pairs:
        raw_count = env.get("GIT_CONFIG_COUNT", "")
        if not raw_count:
            base_count = 0
        else:
            try:
                base_count = int(raw_count)
            except ValueError as exc:
                raise _GitSafetyError(f"invalid GIT_CONFIG_COUNT={raw_count!r}") from exc
            if base_count < 0:
                raise _GitSafetyError(f"invalid negative GIT_CONFIG_COUNT={raw_count!r}")
        for idx, (cfg_key, cfg_val) in enumerate(extra_config_pairs, start=base_count):
            env[f"GIT_CONFIG_KEY_{idx}"] = cfg_key
            env[f"GIT_CONFIG_VALUE_{idx}"] = cfg_val
        env["GIT_CONFIG_COUNT"] = str(base_count + len(extra_config_pairs))
    return env


def _probe_filter_overrides(cwd: Path, env: dict[str, str]) -> tuple[list[str], list[tuple[str, str]]]:
    """Probe effective filter.* drivers in cwd and return (-c args, GIT_CONFIG_COUNT pairs) to disable them."""
    try:
        proc = subprocess.run(
            ["git", *_SAFE_GIT_CONFIG, "config", "--name-only", "--null", "--get-regexp", r"^filter\."],
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout=_GIT_PROBE_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise _GitSafetyError(f"git filter config probe timed out after {_GIT_PROBE_TIMEOUT}s") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise _GitSafetyError(f"git filter config probe failed: {exc}") from exc

    if proc.returncode == 1:
        return [], []
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip() or f"exit={proc.returncode}"
        raise _GitSafetyError(f"git filter config probe failed: {detail}")
    if not proc.stdout:
        return [], []

    drivers: set[str] = set()
    for raw_entry in proc.stdout.split(b"\x00"):
        if not raw_entry:
            continue
        entry = os.fsdecode(raw_entry)
        if not entry.startswith("filter."):
            continue
        rest = entry[len("filter."):]
        if "." not in rest:
            continue
        driver, _ = rest.rsplit(".", 1)
        if not driver:
            continue
        if "\x00" in driver or "\n" in driver or "\r" in driver:
            raise _GitSafetyError(f"refusing unsafe git filter name containing control characters: {driver!r}")
        drivers.add(driver)

    cli_overrides: list[str] = []
    env_overrides: list[tuple[str, str]] = []
    for driver in sorted(drivers):
        pairs = (
            (f"filter.{driver}.clean", ""),
            (f"filter.{driver}.smudge", ""),
            (f"filter.{driver}.process", ""),
            (f"filter.{driver}.required", "false"),
        )
        if "=" in driver:
            env_overrides.extend(pairs)
        else:
            for k, v in pairs:
                cli_overrides.extend(("-c", f"{k}={v}"))
    return cli_overrides, env_overrides


def _check_no_merge_drivers(cwd: Path, env: dict[str, str], subcmd: str) -> None:
    """Fail-closed check refusing merge-capable git commands when any merge.<name>.driver is active."""
    try:
        proc = subprocess.run(
            ["git", *_SAFE_GIT_CONFIG, "config", "--null", "--get-regexp", r"^merge\..+\.driver$"],
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout=_GIT_PROBE_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise _GitSafetyError(f"git merge driver probe timed out after {_GIT_PROBE_TIMEOUT}s") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise _GitSafetyError(f"git merge driver probe failed: {exc}") from exc

    if proc.returncode == 1:
        return
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip() or f"exit={proc.returncode}"
        raise _GitSafetyError(f"git merge driver probe failed: {detail}")
    if not proc.stdout:
        return

    effective: dict[str, str] = {}
    for raw_item in proc.stdout.split(b"\x00"):
        if not raw_item:
            continue
        if b"\n" in raw_item:
            raw_key, raw_val = raw_item.split(b"\n", 1)
            key = os.fsdecode(raw_key)
            val = os.fsdecode(raw_val)
        else:
            key = os.fsdecode(raw_item)
            val = ""
        effective[key] = val

    active = sorted(k for k, v in effective.items() if v != "")
    if active:
        sample = ", ".join(active[:5])
        raise _GitSafetyError(f"refusing to run git {subcmd}: unsafe merge driver configured ({sample})")


def _run_git(
    args: list[str],
    *,
    cwd: Path,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    normalized = list(args)
    subcmd = normalized[0] if normalized else ""
    if subcmd in _PATCH_DIFF_COMMANDS:
        extra_diff: list[str] = []
        if "--no-ext-diff" not in normalized:
            extra_diff.append("--no-ext-diff")
        if "--no-textconv" not in normalized:
            extra_diff.append("--no-textconv")
        if extra_diff:
            normalized = [normalized[0], *extra_diff, *normalized[1:]]

    try:
        env = _safe_git_env()
        cli_overrides: list[str] = []
        if subcmd not in _FILTER_FREE_COMMANDS:
            cli_overrides, env_overrides = _probe_filter_overrides(cwd, env)
            if env_overrides:
                env = _safe_git_env(extra_config_pairs=env_overrides)
        if subcmd in _MERGE_COMMANDS and "--abort" not in normalized[1:]:
            _check_no_merge_drivers(cwd, env, subcmd)
    except _GitSafetyError as exc:
        return subprocess.CompletedProcess(
            args=["git", *normalized],
            returncode=128,
            stdout=b"",
            stderr=(str(exc) + "\n").encode("utf-8", errors="replace"),
        )

    return subprocess.run(
        ["git", *_SAFE_GIT_CONFIG, *cli_overrides, *normalized],
        cwd=cwd,
        env=env,
        input=input_bytes,
        capture_output=True,
    )


def _safe_display(text: str) -> str:
    return text.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")


def _git_text(
    args: list[str],
    *,
    cwd: Path,
    errors: str = "replace",
) -> subprocess.CompletedProcess[str]:
    proc = _run_git(args, cwd=cwd)
    return subprocess.CompletedProcess(
        args=proc.args,
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors=errors),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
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


def _resolve_full_sha(value: str, *, cwd: Path) -> str | None:
    if not _FULL_SHA_RE.fullmatch(value):
        return None
    sha = _resolve_commit(value, cwd=cwd)
    if sha != value:
        return None
    return sha


def _resolve_branch_ref(full_ref: str, *, cwd: Path) -> str | None:
    show = _git_text(["show-ref", "--verify", "--quiet", full_ref], cwd=cwd)
    if show.returncode != 0:
        return None
    return _resolve_commit(full_ref, cwd=cwd)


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
    return [os.fsdecode(p) for p in raw.split(b"\x00") if p]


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

    common_proc = _run_git(["rev-parse", "--git-common-dir"], cwd=cwd)
    if common_proc.returncode != 0:
        err = common_proc.stderr.decode("utf-8", errors="replace").strip()
        return False, f"rev-parse --git-common-dir failed: {err}"
    common_dir = (cwd / os.fsdecode(common_proc.stdout.rstrip(b"\r\n"))).resolve()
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
    ls_proc = _run_git(["ls-files", "-s", "-z"], cwd=worktree)
    if ls_proc.returncode != 0:
        detail = ls_proc.stderr.decode("utf-8", errors="replace").strip() or f"exit={ls_proc.returncode}"
        return False, f"git ls-files failed: {detail}"
    for entry in ls_proc.stdout.split(b"\x00"):
        if not entry or b"\t" not in entry:
            continue
        meta, raw_path = entry.split(b"\t", 1)
        mode = meta.split(b" ", 1)[0]
        if mode != b"160000":
            continue
        sub_rel = os.fsdecode(raw_path)
        if os.path.lexists(os.path.join(worktree, sub_rel, ".git")):
            return False, f"存在已填充的子模块（{sub_rel}），拒绝执行 status"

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


def _check_hub_task_state(hub_data: Path, task_id: str) -> tuple[bool, str]:
    tasks_db = hub_data / "tasks.db"
    if not tasks_db.is_file():
        return False, f"{tasks_db} not found"
    try:
        db_uri = f"{tasks_db.resolve().as_uri()}?mode=ro"
    except OSError as exc:
        return False, f"cannot resolve {tasks_db}: {exc}"

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(db_uri, uri=True)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
        if not cols:
            return False, f"tasks table not found in {tasks_db}"
        if "state" not in cols or "data" not in cols:
            return False, f"tasks table missing required columns in {tasks_db}"
        has_quarantined_col = "workspace_quarantined" in cols
        if has_quarantined_col:
            row = conn.execute(
                "SELECT state, data, workspace_quarantined FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT state, data FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
    except (sqlite3.Error, OSError) as exc:
        return False, f"cannot read {tasks_db}: {exc}"
    finally:
        if conn is not None:
            conn.close()

    if row is None:
        return False, f"task {task_id} not found in {tasks_db}"

    state = row[0]
    raw_data = row[1]
    col_quarantined = bool(row[2]) if has_quarantined_col else False
    try:
        parsed_data = json.loads(raw_data) if raw_data else {}
    except (ValueError, TypeError) as exc:
        return False, f"invalid task data JSON for {task_id}: {exc}"
    if not isinstance(parsed_data, dict):
        return False, f"invalid task data JSON for {task_id}: expected object"

    quarantined = col_quarantined or bool(parsed_data.get("workspace_quarantined"))
    if state == "succeeded" and not quarantined:
        return True, f"state={state} workspace_quarantined={quarantined}"
    return False, f"state={state!r} workspace_quarantined={quarantined}"


def _print_check(ok: bool, name: str, detail: str = "") -> bool:
    tag = "OK  " if ok else "FAIL"
    suffix = f": {detail}" if detail else ""
    print(_safe_display(f"{tag} {name}{suffix}"))
    return ok


def _worktree_is_registered(repo_root: Path, worktree: Path) -> tuple[bool | None, str]:
    proc = _run_git(["worktree", "list", "--porcelain", "-z"], cwd=repo_root)
    if proc.returncode != 0:
        detail = os.fsdecode(proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        return None, f"worktree list failed ({detail})"
    target = worktree.resolve()
    for field in proc.stdout.split(b"\x00"):
        if field.startswith(b"worktree "):
            listed = Path(os.fsdecode(field[len(b"worktree "):])).resolve()
            if listed == target:
                return True, ""
    return False, ""


def _add_detached_worktree(repo_root: Path, worktree: Path, commit_sha: str) -> tuple[bool, str]:
    """Create a detached worktree in two steps so includeIf.gitdir filters are probed before checkout."""
    add_proc = _git_text(
        ["worktree", "add", "--detach", "--no-checkout", "--", str(worktree), commit_sha],
        cwd=repo_root,
    )
    if add_proc.returncode != 0:
        return False, add_proc.stderr.strip() or "git worktree add failed"

    co_proc = _git_text(["checkout", "--force", "--detach", commit_sha], cwd=worktree)
    if co_proc.returncode != 0:
        return False, co_proc.stderr.strip() or "git checkout --force --detach failed"

    return True, ""


def _remove_worktree(repo_root: Path, worktree: Path, tmpdir: Path | None = None) -> tuple[bool, str]:
    errors: list[str] = []
    reg, reg_err = _worktree_is_registered(repo_root, worktree)
    if reg is None:
        errors.append(reg_err)
    elif reg:
        # Remove only this registration, even if its directory has disappeared.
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

    # Verify worktree is no longer registered; retry targeted removal if its directory is gone.
    reg_after, reg_after_err = _worktree_is_registered(repo_root, worktree)
    if reg_after is None:
        errors.append(reg_after_err)
    elif reg_after:
        if not worktree.exists():
            remove_proc = _git_text(["worktree", "remove", "--force", "--", str(worktree)], cwd=repo_root)
            if remove_proc.returncode != 0:
                detail = remove_proc.stderr.strip() or remove_proc.stdout.strip() or f"exit {remove_proc.returncode}"
                errors.append(f"worktree remove failed ({detail})")
            reg_after, reg_after_err = _worktree_is_registered(repo_root, worktree)
            if reg_after is None:
                errors.append(reg_after_err)
            elif reg_after:
                errors.append(f"worktree still registered after remove: {worktree}")
        else:
            errors.append(f"worktree still registered: {worktree}")

    if errors:
        return False, "; ".join(errors)
    return True, ""


def _validate_task_id(task_id: str) -> bool:
    return bool(_TASK_ID_RE.fullmatch(task_id))


def _validate_stage_name(stage: str) -> tuple[bool, str]:
    if not stage.startswith("stage/"):
        return False, f"stage name must start with 'stage/': {stage!r}"
    rest = stage[len("stage/"):]
    if not rest:
        return False, f"stage name missing suffix after 'stage/': {stage!r}"
    if ".." in stage:
        return False, f"stage name must not contain '..': {stage!r}"
    segments = rest.split("/")
    for seg in segments:
        if not _STAGE_SEGMENT_RE.fullmatch(seg):
            return False, f"invalid segment {seg!r} in stage name {stage!r}"
        if seg.startswith("."):
            return False, f"segment must not start with '.': {seg!r}"
        if seg.endswith(".lock"):
            return False, f"segment must not end with '.lock': {seg!r}"
    return True, f"refs/heads/stage/{rest}"


def cmd_candidate(args: argparse.Namespace) -> int:
    checkout_path = None
    cand_sha = "none"
    created_checkout = False
    keep_checkout = False
    cleanup_state = "none"
    exit_code = 1

    try:
        repo_root = Path.cwd()
        checkout_path = Path(args.checkout).expanduser().resolve()
        if not _validate_task_id(args.task):
            print(f"FAIL resolve task_id: invalid task id {args.task!r} (expected 32 lowercase hex chars)", file=sys.stderr)
            return 1

        base_sha = _resolve_full_sha(args.base, cwd=repo_root)
        if base_sha is None:
            print(f"FAIL resolve --base: expected full commit SHA, got {args.base!r}", file=sys.stderr)
            return 1

        task_ref = f"refs/heads/hub/{args.task}"
        resolved_cand = _resolve_branch_ref(task_ref, cwd=repo_root)
        if resolved_cand is None:
            print(f"FAIL resolve task branch: cannot resolve {task_ref!r}", file=sys.stderr)
            return 1
        cand_sha = resolved_cand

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

        # 7. Hub task state must be succeeded and not quarantined
        task_ok, task_detail = _check_hub_task_state(hub_data, args.task)
        all_ok &= _print_check(task_ok, "hub-task-state", task_detail)

        # 8. Checkout directory must not already exist
        if checkout_path.exists():
            all_ok &= _print_check(False, "checkout-absent", f"{checkout_path} already exists")
        else:
            all_ok &= _print_check(True, "checkout-absent", str(checkout_path))

        if not all_ok:
            return 1

        registered, reg_err = _worktree_is_registered(repo_root, checkout_path)
        if registered is not False:
            _print_check(False, "checkout-unregistered", reg_err or f"{checkout_path} already registered")
            return 1

        # Exclusively create checkout directory; fail without cleanup if it already exists
        try:
            checkout_path.parent.mkdir(parents=True, exist_ok=True)
            os.mkdir(checkout_path)
            created_checkout = True
        except FileExistsError:
            _print_check(False, "checkout-mkdir", f"{checkout_path} already exists")
            return 1
        except OSError as exc:
            _print_check(False, "checkout-mkdir", str(exc))
            return 1

        # Create detached worktree in two steps (probe includeIf.gitdir filters before writing files)
        wt_ok, wt_err = _add_detached_worktree(repo_root, checkout_path, cand_sha)
        if not wt_ok:
            _print_check(False, "worktree-add", wt_err)
            return 1

        head_sha = _resolve_commit("HEAD", cwd=checkout_path)
        if head_sha != cand_sha:
            _print_check(False, "checkout-head", f"expected {cand_sha}, got {head_sha}")
            return 1

        _print_check(True, "checkout-head", head_sha[:12])
        keep_checkout = True
        exit_code = 0
    except Exception as exc:
        print(f"FAIL unexpected: {exc}")
        exit_code = 1
    finally:
        if created_checkout and not keep_checkout:
            try:
                c_ok, c_err = _remove_worktree(repo_root, checkout_path)
            except Exception as exc:
                c_ok, c_err = False, str(exc)
            if c_ok:
                cleanup_state = "ok"
            else:
                cleanup_state = "failed"
                exit_code = 1
                print(f"WARN cleanup: {c_err}")
        else:
            cleanup_state = "none"
        checkout_raw = str(checkout_path)
        has_surrogates = any(0xD800 <= ord(ch) <= 0xDFFF for ch in checkout_raw)
        if has_surrogates or len(checkout_raw.splitlines()) != 1 or not checkout_raw.isprintable():
            checkout_display = repr(checkout_raw)
        else:
            checkout_display = checkout_raw
        print(f"RESULT candidate C={cand_sha} checkout={checkout_display} cleanup={cleanup_state}")
    return exit_code


def _run_unittest_pattern(worktree: Path, pattern: str, test_env: dict[str, str]) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="batch-test-") as result_dir:
        nonce = secrets.token_hex(16)
        result_path = Path(result_dir) / f"result-{nonce}.json"
        proc = subprocess.run(
            [sys.executable, "-c", _TEST_RUNNER_CODE, str(result_path), nonce, pattern],
            cwd=worktree,
            env=test_env,
            capture_output=True,
        )
        stderr_text = proc.stderr.decode("utf-8", errors="replace")
        stderr_lines = [line for line in stderr_text.splitlines() if line.strip()]
        ran_matches = list(re.finditer(r"^Ran (\d+) tests? in .*$", stderr_text, re.M))
        ran_line = ran_matches[-1].group(0) if ran_matches else "Ran ? tests"
        last_line = stderr_lines[-1] if stderr_lines else ""

        reason = ""
        payload: dict[str, object] | None = None
        if not result_path.is_file():
            reason = "missing result file"
        else:
            try:
                loaded = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                reason = f"invalid result file ({exc})"
            else:
                if not isinstance(loaded, dict):
                    reason = "result payload not a JSON object"
                else:
                    payload = loaded

        if payload is not None:
            tests_run = payload.get("testsRun")
            if payload.get("nonce") != nonce:
                reason = "nonce mismatch"
            elif type(tests_run) is not int or tests_run <= 0:
                reason = f"testsRun={tests_run!r}"
            elif payload.get("wasSuccessful") is not True:
                reason = (
                    f"wasSuccessful={payload.get('wasSuccessful')!r} "
                    f"failures={payload.get('failures')!r} errors={payload.get('errors')!r}"
                )

        t_ok = proc.returncode == 0 and payload is not None and not reason
        detail = f"pattern={pattern} exit={proc.returncode} {ran_line}"
        if reason:
            detail += f" ({reason})"
        if last_line:
            detail += f" | {last_line}"
        return t_ok, detail


def cmd_land(args: argparse.Namespace) -> int:
    stage_ref = ""
    stage_sha = "none"
    c_prime = "none"
    applied = False
    tmpdir: Path | None = None
    worktree: Path | None = None
    created_worktree_dir = False
    keep_worktree = False
    cleanup_state = "none"
    exit_code = 1

    try:
        repo_root = Path.cwd()
        keep_worktree = bool(args.keep)
        stage_ok, stage_info = _validate_stage_name(args.stage)
        if not stage_ok:
            print(f"FAIL stage: {stage_info}", file=sys.stderr)
            return 1
        stage_ref = stage_info

        if _is_symbolic_ref(stage_ref, cwd=repo_root):
            print(f"FAIL stage: {stage_ref} is a symbolic ref", file=sys.stderr)
            return 1

        resolved_stage = _resolve_branch_ref(stage_ref, cwd=repo_root)
        if resolved_stage is None:
            print(f"FAIL resolve --stage: cannot resolve {stage_ref!r}", file=sys.stderr)
            return 1
        stage_sha = resolved_stage

        cand_sha = _resolve_full_sha(args.commit, cwd=repo_root)
        if cand_sha is None:
            print(f"FAIL resolve --commit: expected full commit SHA, got {args.commit!r}", file=sys.stderr)
            return 1

        orig_base_sha = _resolve_full_sha(args.base, cwd=repo_root)
        if orig_base_sha is None:
            print(f"FAIL resolve --base: expected full commit SHA, got {args.base!r}", file=sys.stderr)
            return 1

        tmpdir = Path(tempfile.mkdtemp(prefix="batch-land-"))
        tmpdir = tmpdir.resolve()
        worktree = (tmpdir / "tree").resolve()
        registered, reg_err = _worktree_is_registered(repo_root, worktree)
        if registered is not False:
            _print_check(False, "checkout-unregistered", reg_err or f"{worktree} already registered")
            keep_worktree = False
            return 1
        try:
            os.mkdir(worktree)
            created_worktree_dir = True
        except OSError as exc:
            _print_check(False, "worktree-mkdir", str(exc))
            keep_worktree = False
            return 1

        all_ok = True

        if _is_ancestor(stage_sha, cand_sha, cwd=repo_root):
            c_prime = cand_sha
            wt_ok, wt_err = _add_detached_worktree(repo_root, worktree, c_prime)
            if not wt_ok:
                _print_check(False, "worktree-add", wt_err)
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
            wt_ok, wt_err = _add_detached_worktree(repo_root, worktree, stage_sha)
            if not wt_ok:
                _print_check(False, "worktree-add", wt_err)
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
            resolved_prime = _resolve_commit("HEAD", cwd=worktree)
            if resolved_prime is None:
                _print_check(False, "cherry-pick", "cannot resolve HEAD after cherry-pick")
                keep_worktree = False
                return 1
            c_prime = resolved_prime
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

        # 6. Pre-test cleanliness & tests (stderr only) & post-test cleanliness & HEAD check
        if all_ok:
            clean_before, before_detail = _status_clean(worktree)
            all_ok &= _print_check(clean_before, "status-before-tests", before_detail)

            if clean_before and args.test:
                test_env = dict(os.environ)
                test_env["PYTHONPATH"] = "src"
                test_env["PYTHONDONTWRITEBYTECODE"] = "1"
                for pattern in args.test:
                    t_ok, t_detail = _run_unittest_pattern(worktree, pattern, test_env)
                    all_ok &= _print_check(t_ok, "test", t_detail)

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

        exit_code = 0 if all_ok else 1
    except Exception as exc:
        print(f"FAIL unexpected: {exc}")
        exit_code = 1
    finally:
        try:
            if tmpdir is not None:
                if keep_worktree and created_worktree_dir and worktree is not None and worktree.exists():
                    print(f"KEPT worktree={worktree}")
                else:
                    if created_worktree_dir and worktree is not None:
                        c_ok, c_err = _remove_worktree(repo_root, worktree, tmpdir)
                    else:
                        if tmpdir.exists():
                            shutil.rmtree(tmpdir)
                        c_ok, c_err = True, ""
                    cleanup_state = "ok" if c_ok else "failed"
                    if not c_ok:
                        exit_code = 1
                        applied_note = f" (已合入 {stage_ref} -> {c_prime})" if applied else ""
                        print(f"WARN cleanup: {c_err}{applied_note}")
        except Exception as exc:
            cleanup_state = "failed"
            exit_code = 1
            applied_note = f" (已合入 {stage_ref} -> {c_prime})" if applied else ""
            print(f"WARN cleanup: {exc}{applied_note}")
        print(f"RESULT land B={stage_sha} C'={c_prime} applied={'yes' if applied else 'no'} cleanup={cleanup_state}")
    return exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="batch.py",
        description="Batch progression helper for candidate verification and stage landing.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_cand = sub.add_parser("candidate", help="Verify a task candidate commit and create a detached checkout.")
    p_cand.add_argument("--task", required=True, help="Hub task ID (32 lowercase hex chars, refs/heads/hub/<task_id>).")
    p_cand.add_argument("--base", required=True, help="Expected base commit full SHA (B).")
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

    p_land = sub.add_parser(
        "land",
        help="Verify/cherry-pick a candidate onto stage, run tests, and optionally apply.",
        description=(
            "Verify/cherry-pick a candidate onto stage, run unittest via an out-of-checkout "
            "wrapper writing a nonce-tagged JSON result file, and optionally apply. "
            "威胁模型：测试代码与运行器同进程，恶意测试仍能伪造结果文件，这一层只防误报与粗糙伪造，"
            "最终以审核和总控复跑为准。"
        ),
    )
    p_land.add_argument("--stage", required=True, help="Stage branch name (must be stage/<name>).")
    p_land.add_argument("--commit", required=True, help="Candidate commit full SHA (C).")
    p_land.add_argument("--base", required=True, help="Original base commit full SHA of C.")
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
