"""Best-effort PATH-prepended git wrapper for executor subprocesses.

Security model (be truthful):
- This shim is a **best-effort** pre-execution guardrail, NOT a security boundary.
  An unsandboxed executor can bypass it by invoking the real git binary via an
  absolute path (e.g. ``/usr/bin/git``) or rewriting its own ``PATH``.
- Real enforcement boundaries are OS sandboxes (Codex sandbox / Antigravity
  Seatbelt / future container isolation) and Hub's post-execution
  ``ref_integrity`` verification.
- On Windows (``os.name == 'nt'``), the git shim is not supported and is skipped.
"""

import json
import os
import shlex
import sys
import tempfile
from pathlib import Path

from .models import HubError

TASK_BRANCH_ENV = 'AGENT_HUB_TASK_BRANCH'

_GLOBAL_OPTS_WITH_ARG = frozenset({
    '-C', '-c', '--git-dir', '--work-tree', '--namespace', '--super-prefix', '--config-env',
})

_BRANCH_OPTS_WITH_ARG = frozenset({
    '-u', '--set-upstream-to', '--format', '--sort', '--contains', '--no-contains',
    '--merged', '--no-merged', '--points-at', '--abbrev', '--column',
})

_CHECKOUT_BRANCH_OPTS = frozenset({'-b', '-B', '--orphan'})
_CHECKOUT_SKIP_OPTS = frozenset({'-U', '--unified', '--conflict', '--pathspec-from-file'})
_SWITCH_BRANCH_OPTS = frozenset({'-c', '-C', '--create', '--force-create', '--orphan'})
_SWITCH_SKIP_OPTS = frozenset({'--conflict'})


def git_guard_supported():
    """Return True on platforms where the PATH-prepended git shim is supported."""
    return os.name != 'nt'


def _is_task_branch(ref, task_branch):
    if not task_branch:
        return False
    return ref == task_branch or ref == 'refs/heads/' + task_branch


def _is_protected_branch(ref):
    name = ref.removeprefix('refs/heads/')
    return name in ('main', 'master') or name.startswith('stage/')


def _extract_subcommand(args):
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == '--':
            return None, []
        if tok in _GLOBAL_OPTS_WITH_ARG:
            i += 2
            continue
        if tok.startswith('-'):
            i += 1
            continue
        return tok, list(args[i + 1:])
    return None, []


def _first_non_option(args):
    for tok in args:
        if tok == '--':
            return None
        if tok.startswith('-'):
            continue
        return tok
    return None


def _split_double_dash(args):
    try:
        idx = args.index('--')
        return args[:idx], args[idx + 1:], True
    except ValueError:
        return args, [], False


def check_git_args(args, task_branch=''):
    """Inspect git argv[1:] and return a Chinese denial reason, or None if allowed."""
    task_branch = (task_branch or '').strip()
    subcmd, subargs = _extract_subcommand(list(args))
    if not subcmd:
        return None

    if subcmd == 'push':
        return '禁止执行 git push（执行器不允许推送到远端）'

    if subcmd == 'filter-branch':
        return '禁止执行 git filter-branch（不允许重写仓库历史）'

    if subcmd == 'remote':
        action = _first_non_option(subargs)
        if action in ('add', 'set-url', 'remove', 'rm'):
            return f'禁止执行 git remote {action}（不允许修改远端仓库配置）'
        return None

    if subcmd == 'worktree':
        action = _first_non_option(subargs)
        if action in ('remove', 'prune'):
            return f'禁止执行 git worktree {action}（不允许删除或清理工作树）'
        return None

    if subcmd == 'reflog':
        action = _first_non_option(subargs)
        if action == 'expire':
            return '禁止执行 git reflog expire（不允许清理 reflog）'
        return None

    before, after, has_dd = _split_double_dash(subargs)

    if subcmd == 'config':
        for tok in before:
            if tok in ('--global', '--system') or tok.startswith(('--global=', '--system=')):
                return '禁止执行 git config --global/--system（不允许修改全局或系统级 Git 配置）'
        return None

    if subcmd == 'gc':
        for tok in before:
            if tok == '--prune' or tok.startswith('--prune='):
                return '禁止执行 git gc --prune（不允许立即清理对象库）'
        return None

    if subcmd == 'reset':
        if '--hard' in before:
            return '禁止执行 git reset --hard'
        return None

    if subcmd == 'tag':
        for tok in before:
            if tok in ('-d', '--delete'):
                return '禁止执行 git tag -d（不允许删除标签）'
            if tok.startswith('-') and not tok.startswith('--') and 'd' in tok[1:]:
                return '禁止执行 git tag -d（不允许删除标签）'
        return None

    if subcmd == 'branch':
        has_delete = False
        has_force = False
        has_move = False
        positionals = []
        i = 0
        while i < len(before):
            tok = before[i]
            if tok in _BRANCH_OPTS_WITH_ARG:
                i += 2
                continue
            if tok.startswith('--'):
                if tok == '--delete':
                    has_delete = True
                elif tok == '--force':
                    has_force = True
                elif tok == '--move':
                    has_move = True
                i += 1
                continue
            if tok.startswith('-') and len(tok) > 1:
                chars = tok[1:]
                if 'd' in chars or 'D' in chars:
                    has_delete = True
                if 'f' in chars:
                    has_force = True
                if 'm' in chars or 'M' in chars:
                    has_move = True
                i += 1
                continue
            positionals.append(tok)
            i += 1
        positionals.extend(after)
        if not (has_delete or has_force or has_move):
            return None
        if not positionals:
            return '禁止执行未指定当前任务分支的 git branch 危险操作（-d/-D/-f/-m）'
        if has_delete:
            if any(not _is_task_branch(p, task_branch) for p in positionals):
                return '禁止对非当前任务分支执行 git branch -d/-D'
            return None
        if has_move:
            if len(positionals) >= 2:
                if not _is_task_branch(positionals[0], task_branch) or not _is_task_branch(positionals[1], task_branch):
                    return '禁止对非当前任务分支执行 git branch -m'
            elif not _is_task_branch(positionals[0], task_branch):
                return '禁止将当前分支重命名为非当前任务分支（git branch -m）'
            return None
        # -f / --force: first positional is the branch being forced
        if not _is_task_branch(positionals[0], task_branch):
            return '禁止对非当前任务分支执行 git branch -f'
        return None

    if subcmd == 'update-ref':
        if '--stdin' in before:
            return '禁止执行 git update-ref --stdin（无法校验目标引用）'
        positionals = []
        i = 0
        while i < len(before):
            tok = before[i]
            if tok == '-m':
                i += 2
                continue
            if tok.startswith('-'):
                i += 1
                continue
            positionals.append(tok)
            i += 1
        positionals.extend(after)
        if not positionals or not _is_task_branch(positionals[0], task_branch):
            return '禁止对非当前任务分支执行 git update-ref'
        return None

    if subcmd == 'symbolic-ref':
        is_delete = '-d' in before or '--delete' in before
        positionals = []
        i = 0
        while i < len(before):
            tok = before[i]
            if tok == '-m':
                i += 2
                continue
            if tok.startswith('-'):
                i += 1
                continue
            positionals.append(tok)
            i += 1
        positionals.extend(after)
        if is_delete:
            if not positionals or not _is_task_branch(positionals[0], task_branch):
                return '禁止对非当前任务分支执行 git symbolic-ref -d'
            return None
        if len(positionals) >= 2:
            target_ok = (positionals[0] == 'HEAD' or _is_task_branch(positionals[0], task_branch))
            if not (target_ok and _is_task_branch(positionals[1], task_branch)):
                return '禁止对非当前任务分支执行 git symbolic-ref 修改操作'
        return None

    if subcmd == 'checkout':
        i = 0
        positionals = []
        while i < len(before):
            tok = before[i]
            if tok in _CHECKOUT_BRANCH_OPTS:
                if i + 1 < len(before) and _is_protected_branch(before[i + 1]):
                    return '禁止执行 git checkout 切换到受保护分支（main/master/stage/*）'
                i += 2
                continue
            if tok in _CHECKOUT_SKIP_OPTS:
                i += 2
                continue
            if tok.startswith('-'):
                i += 1
                continue
            positionals.append(tok)
            i += 1
        if not (has_dd and after) and any(_is_protected_branch(p) for p in positionals):
            return '禁止执行 git checkout 切换到受保护分支（main/master/stage/*）'
        return None

    if subcmd == 'switch':
        i = 0
        positionals = []
        while i < len(before):
            tok = before[i]
            if tok in _SWITCH_BRANCH_OPTS:
                if i + 1 < len(before) and _is_protected_branch(before[i + 1]):
                    return '禁止执行 git switch 切换到受保护分支（main/master/stage/*）'
                i += 2
                continue
            if tok in _SWITCH_SKIP_OPTS:
                i += 2
                continue
            if tok.startswith('-'):
                i += 1
                continue
            positionals.append(tok)
            i += 1
        positionals.extend(after)
        if any(_is_protected_branch(p) for p in positionals):
            return '禁止执行 git switch 切换到受保护分支（main/master/stage/*）'
        return None

    return None


def resolve_real_git(exclude_dir=None, search_path=None):
    """Locate the real git executable on PATH, skipping exclude_dir (the shim dir)."""
    raw_path = os.environ.get('PATH', '') if search_path is None else search_path
    excluded = os.path.realpath(str(exclude_dir)) if exclude_dir else None
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        try:
            entry_real = os.path.realpath(entry)
        except OSError:
            continue
        if excluded and entry_real == excluded:
            continue
        candidate = os.path.join(entry, 'git')
        if not os.path.isfile(candidate) or not os.access(candidate, os.X_OK):
            continue
        try:
            real_candidate = os.path.realpath(candidate)
        except OSError:
            continue
        if excluded and os.path.dirname(real_candidate) == excluded:
            continue
        if os.path.isfile(real_candidate) and os.access(real_candidate, os.X_OK):
            return real_candidate
    return None


_SHIM_PYTHON_TEMPLATE = r'''
import os, sys

REAL_GIT = __REAL_GIT__
TASK_BRANCH_ENV = 'AGENT_HUB_TASK_BRANCH'
GLOBAL_OPTS_WITH_ARG = frozenset({
    '-C', '-c', '--git-dir', '--work-tree', '--namespace', '--super-prefix', '--config-env',
})
BRANCH_OPTS_WITH_ARG = frozenset({
    '-u', '--set-upstream-to', '--format', '--sort', '--contains', '--no-contains',
    '--merged', '--no-merged', '--points-at', '--abbrev', '--column',
})
CHECKOUT_BRANCH_OPTS = frozenset({'-b', '-B', '--orphan'})
CHECKOUT_SKIP_OPTS = frozenset({'-U', '--unified', '--conflict', '--pathspec-from-file'})
SWITCH_BRANCH_OPTS = frozenset({'-c', '-C', '--create', '--force-create', '--orphan'})
SWITCH_SKIP_OPTS = frozenset({'--conflict'})


def is_task_branch(ref, task_branch):
    return bool(task_branch) and (ref == task_branch or ref == 'refs/heads/' + task_branch)


def is_protected_branch(ref):
    name = ref[len('refs/heads/'):] if ref.startswith('refs/heads/') else ref
    return name in ('main', 'master') or name.startswith('stage/')


def extract_subcommand(args):
    i, n = 0, len(args)
    while i < n:
        tok = args[i]
        if tok == '--':
            return None, []
        if tok in GLOBAL_OPTS_WITH_ARG:
            i += 2
            continue
        if tok.startswith('-'):
            i += 1
            continue
        return tok, list(args[i + 1:])
    return None, []


def first_non_option(args):
    for tok in args:
        if tok == '--':
            return None
        if tok.startswith('-'):
            continue
        return tok
    return None


def split_dd(args):
    try:
        idx = args.index('--')
        return args[:idx], args[idx + 1:], True
    except ValueError:
        return args, [], False


def check(args, task_branch):
    task_branch = (task_branch or '').strip()
    subcmd, subargs = extract_subcommand(args)
    if not subcmd:
        return None
    if subcmd == 'push':
        return '禁止执行 git push（执行器不允许推送到远端）'
    if subcmd == 'filter-branch':
        return '禁止执行 git filter-branch（不允许重写仓库历史）'
    if subcmd == 'remote':
        action = first_non_option(subargs)
        if action in ('add', 'set-url', 'remove', 'rm'):
            return f'禁止执行 git remote {action}（不允许修改远端仓库配置）'
        return None
    if subcmd == 'worktree':
        action = first_non_option(subargs)
        if action in ('remove', 'prune'):
            return f'禁止执行 git worktree {action}（不允许删除或清理工作树）'
        return None
    if subcmd == 'reflog':
        if first_non_option(subargs) == 'expire':
            return '禁止执行 git reflog expire（不允许清理 reflog）'
        return None
    before, after, has_dd = split_dd(subargs)
    if subcmd == 'config':
        for tok in before:
            if tok in ('--global', '--system') or tok.startswith(('--global=', '--system=')):
                return '禁止执行 git config --global/--system（不允许修改全局或系统级 Git 配置）'
        return None
    if subcmd == 'gc':
        for tok in before:
            if tok == '--prune' or tok.startswith('--prune='):
                return '禁止执行 git gc --prune（不允许立即清理对象库）'
        return None
    if subcmd == 'reset':
        if '--hard' in before:
            return '禁止执行 git reset --hard'
        return None
    if subcmd == 'tag':
        for tok in before:
            if tok in ('-d', '--delete') or (tok.startswith('-') and not tok.startswith('--') and 'd' in tok[1:]):
                return '禁止执行 git tag -d（不允许删除标签）'
        return None
    if subcmd == 'branch':
        has_delete = has_force = has_move = False
        positionals = []
        i = 0
        while i < len(before):
            tok = before[i]
            if tok in BRANCH_OPTS_WITH_ARG:
                i += 2
                continue
            if tok.startswith('--'):
                if tok == '--delete':
                    has_delete = True
                elif tok == '--force':
                    has_force = True
                elif tok == '--move':
                    has_move = True
                i += 1
                continue
            if tok.startswith('-') and len(tok) > 1:
                chars = tok[1:]
                if 'd' in chars or 'D' in chars:
                    has_delete = True
                if 'f' in chars:
                    has_force = True
                if 'm' in chars or 'M' in chars:
                    has_move = True
                i += 1
                continue
            positionals.append(tok)
            i += 1
        positionals.extend(after)
        if not (has_delete or has_force or has_move):
            return None
        if not positionals:
            return '禁止执行未指定当前任务分支的 git branch 危险操作（-d/-D/-f/-m）'
        if has_delete:
            if any(not is_task_branch(p, task_branch) for p in positionals):
                return '禁止对非当前任务分支执行 git branch -d/-D'
            return None
        if has_move:
            if len(positionals) >= 2:
                if not is_task_branch(positionals[0], task_branch) or not is_task_branch(positionals[1], task_branch):
                    return '禁止对非当前任务分支执行 git branch -m'
            elif not is_task_branch(positionals[0], task_branch):
                return '禁止将当前分支重命名为非当前任务分支（git branch -m）'
            return None
        if not is_task_branch(positionals[0], task_branch):
            return '禁止对非当前任务分支执行 git branch -f'
        return None
    if subcmd == 'update-ref':
        if '--stdin' in before:
            return '禁止执行 git update-ref --stdin（无法校验目标引用）'
        positionals = []
        i = 0
        while i < len(before):
            tok = before[i]
            if tok == '-m':
                i += 2
                continue
            if tok.startswith('-'):
                i += 1
                continue
            positionals.append(tok)
            i += 1
        positionals.extend(after)
        if not positionals or not is_task_branch(positionals[0], task_branch):
            return '禁止对非当前任务分支执行 git update-ref'
        return None
    if subcmd == 'symbolic-ref':
        is_delete = '-d' in before or '--delete' in before
        positionals = []
        i = 0
        while i < len(before):
            tok = before[i]
            if tok == '-m':
                i += 2
                continue
            if tok.startswith('-'):
                i += 1
                continue
            positionals.append(tok)
            i += 1
        positionals.extend(after)
        if is_delete:
            if not positionals or not is_task_branch(positionals[0], task_branch):
                return '禁止对非当前任务分支执行 git symbolic-ref -d'
            return None
        if len(positionals) >= 2:
            target_ok = (positionals[0] == 'HEAD' or is_task_branch(positionals[0], task_branch))
            if not (target_ok and is_task_branch(positionals[1], task_branch)):
                return '禁止对非当前任务分支执行 git symbolic-ref 修改操作'
        return None
    if subcmd == 'checkout':
        i, positionals = 0, []
        while i < len(before):
            tok = before[i]
            if tok in CHECKOUT_BRANCH_OPTS:
                if i + 1 < len(before) and is_protected_branch(before[i + 1]):
                    return '禁止执行 git checkout 切换到受保护分支（main/master/stage/*）'
                i += 2
                continue
            if tok in CHECKOUT_SKIP_OPTS:
                i += 2
                continue
            if tok.startswith('-'):
                i += 1
                continue
            positionals.append(tok)
            i += 1
        if not (has_dd and after):
            if any(is_protected_branch(p) for p in positionals):
                return '禁止执行 git checkout 切换到受保护分支（main/master/stage/*）'
        return None
    if subcmd == 'switch':
        i, positionals = 0, []
        while i < len(before):
            tok = before[i]
            if tok in SWITCH_BRANCH_OPTS:
                if i + 1 < len(before) and is_protected_branch(before[i + 1]):
                    return '禁止执行 git switch 切换到受保护分支（main/master/stage/*）'
                i += 2
                continue
            if tok in SWITCH_SKIP_OPTS:
                i += 2
                continue
            if tok.startswith('-'):
                i += 1
                continue
            positionals.append(tok)
            i += 1
        positionals.extend(after)
        if any(is_protected_branch(p) for p in positionals):
            return '禁止执行 git switch 切换到受保护分支（main/master/stage/*）'
        return None
    return None


reason = check(sys.argv[1:], os.environ.get(TASK_BRANCH_ENV, ''))
if reason is not None:
    sys.stderr.write('[agent-hub git_guard] 已拦截：' + reason + '\n')
    sys.exit(126)

if not REAL_GIT or not os.path.isfile(REAL_GIT) or not os.access(REAL_GIT, os.X_OK):
    sys.stderr.write('[agent-hub git_guard] 失败关闭：找不到真实 git 可执行文件：' + str(REAL_GIT) + '\n')
    sys.exit(127)

try:
    os.execv(REAL_GIT, [REAL_GIT, *sys.argv[1:]])
except OSError as exc:
    sys.stderr.write('[agent-hub git_guard] 失败关闭：无法启动真实 git：' + str(exc) + '\n')
    sys.exit(127)
'''.lstrip('\n')


def _render_shim(real_git, python_executable):
    py_code = _SHIM_PYTHON_TEMPLATE.replace('__REAL_GIT__', json.dumps(real_git))
    return '#!/bin/sh\nexec ' + shlex.quote(python_executable) + ' -I -c ' + shlex.quote(py_code) + ' "$@"\n'


def ensure_git_guard(root, *, real_git=None, search_path=None, python_executable=None):
    """Generate <root>/bin/git shim atomically. Fail closed if real git is unavailable.

    Returns the bin directory path (str) on POSIX, or None on Windows (unsupported).
    """
    if not git_guard_supported():
        return None
    root_real = Path(os.path.realpath(str(root)))
    bin_dir = root_real / 'bin'
    if bin_dir.is_symlink():
        raise HubError('GIT_GUARD_UNAVAILABLE', 'git_guard 目录不得为符号链接：' + str(bin_dir))
    if bin_dir.exists() and not bin_dir.is_dir():
        raise HubError('GIT_GUARD_UNAVAILABLE', 'git_guard 路径不是目录：' + str(bin_dir))
    bin_dir.mkdir(parents=True, exist_ok=True)
    if bin_dir.is_symlink():
        raise HubError('GIT_GUARD_UNAVAILABLE', 'git_guard 目录不得为符号链接：' + str(bin_dir))

    if real_git is None:
        resolved_git = resolve_real_git(exclude_dir=bin_dir, search_path=search_path)
    else:
        resolved_git = os.path.realpath(str(real_git))
        if not os.path.isfile(resolved_git) or not os.access(resolved_git, os.X_OK):
            resolved_git = None
    if not resolved_git:
        raise HubError('GIT_GUARD_UNAVAILABLE', '无法找到真实 git 可执行文件，git_guard 无法启用')

    py_exec = os.path.realpath(str(python_executable or sys.executable))
    if not os.path.isfile(py_exec) or not os.access(py_exec, os.X_OK):
        raise HubError('GIT_GUARD_UNAVAILABLE', '无法找到 Python 可执行文件，git_guard 无法启用')

    shim_path = bin_dir / 'git'
    if shim_path.is_symlink():
        raise HubError('GIT_GUARD_UNAVAILABLE', 'git_guard 包装文件不得为符号链接：' + str(shim_path))

    content = _render_shim(resolved_git, py_exec)
    fd, tmp_name = tempfile.mkstemp(prefix='.git-shim-', dir=str(bin_dir))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(content)
        os.chmod(tmp_name, 0o755)
        os.replace(tmp_name, shim_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return str(bin_dir)
