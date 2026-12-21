"""Post-edit Python quick check (py_compile + ruff) run by Hub on task completion.

Report-only: never changes task state, never sets merge_blocked, and never fails
task finalization on timeout, missing tools, or unexpected errors.

Security invariants:
- No shell execution; always argv lists with sanitized processes.environment().
- Python invoked with -I (isolated mode: workspace is never on sys.path) and
  -X pycache_prefix=<private tempdir> so no __pycache__ is written into the worktree.
- Ruff always invoked with --isolated --no-cache --no-fix --select E9,F
  --output-format json: rules are fixed to syntax errors and pyflakes, and
  workspace pyproject.toml / ruff.toml files are never loaded.
- All file arguments are realpath-validated regular files inside realpath(workspace)
  with symlink rejection, passed as absolute paths so Ruff never expands @argfiles.
- Git collection and check subprocesses share a single monotonic deadline budget.
"""
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .models import HubError, redact
from .processes import environment, terminate_tree
from .workspaces import run_safe_git

MAX_FINDINGS = 50
MAX_CHECKED_FILES = 500
MAX_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_MESSAGE_CHARS = 300
DEFAULT_TIMEOUT_SECONDS = 60

_PY_COMPILE_FILE_RE = re.compile(r'File\s+"([^"]+)",\s+line\s+(\d+)')
_PY_COMPILE_ERR_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*Error):\s*(.*)$')


class _QuickCheckError(Exception):
    pass


def _clip(text, limit=MAX_MESSAGE_CHARS):
    cleaned = redact(str(text or '').strip())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 1)] + '…'


def _resolve_safe_file(workspace_real, rel):
    """Validate rel is a safe regular file inside workspace_real with no symlinks.

    Returns the realpath-resolved absolute Path, or None if invalid.
    """
    if not rel or '\x00' in rel:
        return None
    if os.path.isabs(rel) or rel.startswith(('/', '\\')):
        return None
    parts = Path(rel).parts
    if not parts or any(part in ('', '.', '..') for part in parts):
        return None
    cursor = workspace_real
    for part in parts:
        cursor = cursor / part
        try:
            if cursor.is_symlink():
                return None
        except OSError:
            return None
    try:
        resolved = Path(os.path.realpath(cursor))
        if resolved == workspace_real or not resolved.is_relative_to(workspace_real):
            return None
        info = os.lstat(cursor)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return resolved


def _is_safe_relpath(workspace_real, rel):
    """Validate rel is a safe regular file inside workspace_real with no symlinks."""
    return _resolve_safe_file(workspace_real, rel) is not None


def _remaining_budget(deadline, *, cap=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(['quick_check'], 0)
    if cap is not None:
        return min(remaining, cap)
    return remaining


def _collect_changed_py_files(workspace, baseline, *, expected_gitdir=None, expected_commondir=None,
                              excluded_untracked=(), deadline=None):
    workspace_real = Path(os.path.realpath(workspace))
    if not workspace_real.is_dir():
        raise _QuickCheckError('工作区目录不存在')
    effective_deadline = (time.monotonic() + 15.0) if deadline is None else deadline
    candidates = set()
    if baseline:
        diff_res = run_safe_git(
            workspace_real, 'diff', '--name-only', '--diff-filter=ACMRT', '-z', baseline, '--',
            timeout=_remaining_budget(effective_deadline),
            expected_gitdir=expected_gitdir,
            expected_commondir=expected_commondir,
        )
        if diff_res.returncode != 0:
            detail = _clip(diff_res.stderr or f'exit={diff_res.returncode}', 200)
            raise _QuickCheckError(f'收集变更文件失败：{detail}')
        for entry in diff_res.stdout.split('\0'):
            if entry:
                candidates.add(entry)
    untracked_res = run_safe_git(
        workspace_real, 'ls-files', '--others', '--exclude-standard', '-z',
        timeout=_remaining_budget(effective_deadline),
        expected_gitdir=expected_gitdir,
        expected_commondir=expected_commondir,
    )
    if untracked_res.returncode != 0:
        detail = _clip(untracked_res.stderr or f'exit={untracked_res.returncode}', 200)
        raise _QuickCheckError(f'收集未跟踪文件失败：{detail}')
    excluded = set(excluded_untracked or ())
    for entry in untracked_res.stdout.split('\0'):
        if entry and entry not in excluded:
            candidates.add(entry)

    valid = []
    skipped_unsafe = 0
    for rel in sorted(candidates):
        if not rel.endswith('.py'):
            continue
        resolved = _resolve_safe_file(workspace_real, rel)
        if resolved is not None:
            valid.append((rel, str(resolved)))
        else:
            skipped_unsafe += 1
    truncated_files = len(valid) > MAX_CHECKED_FILES
    return workspace_real, valid[:MAX_CHECKED_FILES], skipped_unsafe, truncated_files


def _run_bounded(argv, cwd, env, timeout, max_bytes=MAX_OUTPUT_BYTES):
    """Run argv without shell, capturing bounded UTF-8 stdout/stderr and killing tree on timeout."""
    popen_kwargs = {
        'cwd': str(cwd),
        'env': env,
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.PIPE,
        'stderr': subprocess.PIPE,
    }
    if os.name != 'nt':
        popen_kwargs['start_new_session'] = True
    process = subprocess.Popen(argv, **popen_kwargs)
    out_buf = bytearray()
    err_buf = bytearray()
    truncated = [False]

    def _drain(stream, buf):
        try:
            while True:
                chunk = stream.read(16384)
                if not chunk:
                    break
                remaining = max_bytes - len(buf)
                if remaining > 0:
                    buf.extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        truncated[0] = True
                else:
                    truncated[0] = True
        except OSError:
            pass

    threads = [
        threading.Thread(target=_drain, args=(process.stdout, out_buf), daemon=True),
        threading.Thread(target=_drain, args=(process.stderr, err_buf), daemon=True),
    ]
    for thread in threads:
        thread.start()
    try:
        returncode = process.wait(timeout=max(0.05, timeout))
    except subprocess.TimeoutExpired:
        terminate_tree(process)
        for thread in threads:
            thread.join(timeout=2)
        for stream in (process.stdout, process.stderr):
            try:
                stream.close()
            except OSError:
                pass
        raise
    for thread in threads:
        thread.join(timeout=5)
    for stream in (process.stdout, process.stderr):
        try:
            stream.close()
        except OSError:
            pass
    return (
        returncode,
        bytes(out_buf).decode('utf-8', errors='replace'),
        bytes(err_buf).decode('utf-8', errors='replace'),
        truncated[0],
    )


def _normalize_finding_path(raw_path, workspace_real):
    if not isinstance(raw_path, str) or not raw_path:
        return ''
    try:
        candidate = Path(raw_path)
        if candidate.is_absolute():
            resolved = Path(os.path.realpath(candidate))
            if resolved.is_relative_to(workspace_real):
                return resolved.relative_to(workspace_real).as_posix()
        else:
            return Path(raw_path).as_posix()
    except OSError:
        pass
    return Path(raw_path).name or raw_path


def _parse_py_compile_error(stderr, fallback_file, workspace_real):
    lines = [line for line in stderr.splitlines() if line.strip()]
    file_path = fallback_file
    line_no = None
    for line in lines:
        match = _PY_COMPILE_FILE_RE.search(line)
        if match:
            file_path = _normalize_finding_path(match.group(1), workspace_real)
            try:
                line_no = int(match.group(2))
            except ValueError:
                line_no = None
            break
    code = 'PY_COMPILE'
    message = lines[-1] if lines else 'py_compile failed'
    for line in reversed(lines):
        match = _PY_COMPILE_ERR_RE.match(line.strip())
        if match:
            code = match.group(1)
            message = line.strip()
            break
    return {
        'file': file_path,
        'line': line_no,
        'code': code,
        'message': _clip(message),
    }


def _run_py_compile(python_executable, workspace_real, file_pairs, env, deadline):
    findings = []
    rel_files = [rel for rel, _ in file_pairs]
    abs_files = [abs_path for _, abs_path in file_pairs]
    with tempfile.TemporaryDirectory(prefix='agent-hub-qc-pycache-') as pycache_dir:
        base_argv = [python_executable, '-I', '-X', f'pycache_prefix={pycache_dir}', '-m', 'py_compile', '--']
        remaining = _remaining_budget(deadline)
        rc, _, stderr, _ = _run_bounded(base_argv + abs_files, workspace_real, env, remaining)
        if rc == 0:
            return findings
        first = _parse_py_compile_error(stderr, rel_files[0], workspace_real)
        findings.append(first)
        if len(file_pairs) == 1:
            return findings
        # py_compile exits on the first failing file; check remaining files after it.
        if first['file'] in rel_files:
            start_idx = rel_files.index(first['file']) + 1
        else:
            start_idx = 1
        for rel, abs_path in file_pairs[start_idx:]:
            if len(findings) >= MAX_FINDINGS:
                break
            remaining = _remaining_budget(deadline)
            rc2, _, stderr2, _ = _run_bounded(base_argv + [abs_path], workspace_real, env, remaining)
            if rc2 != 0:
                findings.append(_parse_py_compile_error(stderr2, rel, workspace_real))
    return findings


def _resolve_ruff(python_executable, env, workspace_real, deadline):
    """Locate ruff safely (never inside the task workspace). Returns (argv_prefix, version) or (None, None)."""
    candidates = [[python_executable, '-I', '-m', 'ruff']]
    which_ruff = shutil.which('ruff', path=env.get('PATH'))
    if which_ruff:
        try:
            ruff_real = Path(os.path.realpath(which_ruff))
            if not ruff_real.is_relative_to(workspace_real):
                candidates.append([str(ruff_real)])
        except OSError:
            pass
    for prefix in candidates:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(prefix + ['--version'], 0)
        try:
            rc, stdout, _, _ = _run_bounded(prefix + ['--version'], workspace_real, env, min(remaining, 10.0))
        except OSError:
            continue
        if rc == 0:
            ver_text = (stdout or '').strip().splitlines()[0] if stdout.strip() else ''
            parts = ver_text.split()
            version = parts[1] if len(parts) >= 2 and parts[0].lower() == 'ruff' else (ver_text or 'unknown')
            return prefix, version
    return None, None


def _run_ruff(ruff_prefix, workspace_real, abs_files, env, deadline):
    argv = list(ruff_prefix) + [
        'check', '--isolated', '--no-cache', '--no-fix',
        '--select', 'E9,F', '--output-format', 'json', '--',
    ]
    argv.extend(abs_files)
    remaining = _remaining_budget(deadline)
    rc, stdout, stderr, truncated = _run_bounded(argv, workspace_real, env, remaining)
    if rc == 0:
        return [], None
    if rc == 1:
        try:
            items = json.loads(stdout)
        except ValueError as error:
            if truncated:
                return [], 'ruff 输出超过截断上限，无法完整解析 JSON'
            return [], f'ruff 输出解析失败：{_clip(error, 150)}'
        if not isinstance(items, list):
            return [], 'ruff 输出格式异常'
        findings = []
        for item in items:
            if not isinstance(item, dict):
                continue
            loc = item.get('location') if isinstance(item.get('location'), dict) else {}
            row = loc.get('row') if type(loc.get('row')) is int else None
            findings.append({
                'file': _normalize_finding_path(item.get('filename'), workspace_real),
                'line': row,
                'code': str(item.get('code') or 'RUFF'),
                'message': _clip(item.get('message') or ''),
            })
        return findings, None
    detail = _clip(stderr or stdout or f'exit={rc}', 200)
    return [], f'ruff 执行失败：{detail}'


def run_quick_check(workspace, baseline, *, timeout_seconds=DEFAULT_TIMEOUT_SECONDS, enable_ruff=True,
                    expected_gitdir=None, expected_commondir=None, excluded_untracked=(),
                    python_executable=None, ruff_resolver=None):
    """Run py_compile and optional ruff check on changed/untracked .py files in workspace.

    Never raises; returns a bounded dict suitable for result['quick_check'] and events.
    """
    started = time.monotonic()
    deadline = started + max(1, int(timeout_seconds))
    py_exe = python_executable or sys.executable
    tool_versions = {'python': platform.python_version(), 'ruff': None}
    checked_files = []

    def _elapsed_ms():
        return max(0, int((time.monotonic() - started) * 1000))

    try:
        workspace_real, file_pairs, skipped_unsafe, files_truncated = _collect_changed_py_files(
            workspace,
            baseline,
            expected_gitdir=expected_gitdir,
            expected_commondir=expected_commondir,
            excluded_untracked=excluded_untracked,
            deadline=deadline,
        )
    except subprocess.TimeoutExpired:
        return {
            'status': 'error',
            'checked_files': [],
            'findings': [],
            'duration_ms': _elapsed_ms(),
            'tool_versions': tool_versions,
            'note': f'代码快检超时（上限 {int(timeout_seconds)}s），已终止检查；不影响任务状态与合并。',
        }
    except (HubError, _QuickCheckError, OSError, subprocess.SubprocessError) as error:
        return {
            'status': 'error',
            'checked_files': [],
            'findings': [],
            'duration_ms': _elapsed_ms(),
            'tool_versions': tool_versions,
            'note': f'快检无法列出改动文件（不影响任务状态）：{_clip(error, 200)}',
        }

    checked_files = [rel for rel, _ in file_pairs]
    abs_files = [abs_path for _, abs_path in file_pairs]

    if not checked_files:
        note = '本次任务无变更或新增的 .py 文件，已跳过快检。'
        if skipped_unsafe:
            note += f'（另有 {skipped_unsafe} 个符号链接或越界路径已忽略）'
        return {
            'status': 'skipped',
            'checked_files': [],
            'findings': [],
            'duration_ms': _elapsed_ms(),
            'tool_versions': tool_versions,
            'note': note,
        }

    env = environment()
    all_findings = []
    notes = []
    ruff_error = None
    ruff_unavailable = False

    try:
        py_findings = _run_py_compile(py_exe, workspace_real, file_pairs, env, deadline)
        all_findings.extend(py_findings)

        if enable_ruff:
            resolver = ruff_resolver or _resolve_ruff
            ruff_prefix, ruff_version = resolver(py_exe, env, workspace_real, deadline)
            tool_versions['ruff'] = ruff_version
            if ruff_prefix is None:
                ruff_unavailable = True
            else:
                ruff_findings, ruff_error = _run_ruff(
                    ruff_prefix, workspace_real, abs_files, env, deadline,
                )
                seen_syntax = {(f['file'], f['line']) for f in py_findings}
                for finding in ruff_findings:
                    if (finding['file'], finding['line']) in seen_syntax and finding['code'] in (
                        'E999', 'invalid-syntax', 'RUFF'
                    ):
                        continue
                    all_findings.append(finding)
        else:
            tool_versions['ruff'] = 'disabled'
    except subprocess.TimeoutExpired:
        return {
            'status': 'error',
            'checked_files': checked_files,
            'findings': all_findings[:MAX_FINDINGS],
            'duration_ms': _elapsed_ms(),
            'tool_versions': tool_versions,
            'note': f'代码快检超时（上限 {int(timeout_seconds)}s），已终止检查；不影响任务状态与合并。',
        }
    except (OSError, subprocess.SubprocessError) as error:
        return {
            'status': 'error',
            'checked_files': checked_files,
            'findings': all_findings[:MAX_FINDINGS],
            'duration_ms': _elapsed_ms(),
            'tool_versions': tool_versions,
            'note': f'代码快检执行异常（不影响任务状态）：{_clip(error, 200)}',
        }

    total_findings = len(all_findings)
    capped_findings = all_findings[:MAX_FINDINGS]

    if capped_findings:
        status = 'fail'
        sample = ' '.join(checked_files[:5])
        notes.append(
            f'发现 {total_findings} 处语法或静态检查问题'
            + (f'（已截断展示前 {MAX_FINDINGS} 条）' if total_findings > MAX_FINDINGS else '')
            + f'；建议按 findings 中的文件与行号修复，并在工作区运行 `python -m py_compile {sample}`'
            + (f' 与 `ruff check {sample}`' if enable_ruff and not ruff_unavailable else '')
            + ' 复核。'
        )
    elif ruff_error:
        status = 'error'
        notes.append(f'py_compile 通过，但 {ruff_error}（不影响任务状态）。')
    else:
        status = 'pass'
        if not enable_ruff:
            notes.append('py_compile 通过；已按配置跳过 ruff 检查。')
        elif ruff_unavailable:
            notes.append('py_compile 通过；ruff 不可用，仅执行了语法检查。')
        else:
            notes.append('py_compile 与 ruff check 均通过。')

    if ruff_unavailable and status == 'fail':
        notes.append('注：ruff 不可用，仅执行了 py_compile 语法检查。')
    if ruff_error and status == 'fail':
        notes.append(f'注：{ruff_error}。')
    if skipped_unsafe:
        notes.append(f'已跳过 {skipped_unsafe} 个符号链接或越界路径。')
    if files_truncated:
        notes.append(f'改动 .py 文件超过 {MAX_CHECKED_FILES} 个，仅检查前 {MAX_CHECKED_FILES} 个。')

    return {
        'status': status,
        'checked_files': checked_files,
        'findings': capped_findings,
        'duration_ms': _elapsed_ms(),
        'tool_versions': tool_versions,
        'note': ' '.join(notes),
    }
