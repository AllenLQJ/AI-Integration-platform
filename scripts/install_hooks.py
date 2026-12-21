"""Optional repository pre-commit hook installer for Agent Hub.

Usage:
    python scripts/install_hooks.py --install [--repo PATH]
    python scripts/install_hooks.py --uninstall [--repo PATH]
    python scripts/install_hooks.py --status [--repo PATH]

Installs a Python pre-commit hook into the repository's git common dir hooks/
directory (shared across worktrees). Checks only staged .py files using
py_compile and ruff (--isolated --no-cache --no-fix --select E9,F, fixed rules
that never read project ruff/pyproject configs). Refuses symlinked directories
or hooks and refuses to overwrite or remove hooks not managed by this tool.
Hub's own host-side git commands pass `-c core.hooksPath=/dev/null` and are
unaffected.
"""
import argparse
import errno
import os
import secrets
import stat
import subprocess
import sys
from pathlib import Path

HOOK_MARKER = '# managed-by: agent-hub-install-hooks'
HOOK_NAME = 'pre-commit'


class _UnsafeHookPathError(RuntimeError):
    pass


def _render_hook(preferred_python):
    return f'''#!/usr/bin/env python3
{HOOK_MARKER}
"""Agent Hub pre-commit quick check for staged Python files."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

PREFERRED_PYTHON = {preferred_python!r}


def _select_python():
    if PREFERRED_PYTHON and os.path.isfile(PREFERRED_PYTHON) and os.access(PREFERRED_PYTHON, os.X_OK):
        return PREFERRED_PYTHON
    return sys.executable


def _resolve_ruff(py_exe, repo_root):
    candidates = [[py_exe, '-I', '-m', 'ruff']]
    if sys.executable != py_exe:
        candidates.append([sys.executable, '-I', '-m', 'ruff'])
    which_ruff = shutil.which('ruff')
    if which_ruff:
        try:
            ruff_real = Path(os.path.realpath(which_ruff))
            if not ruff_real.is_relative_to(repo_root):
                candidates.append([str(ruff_real)])
        except OSError:
            pass
    for prefix in candidates:
        try:
            res = subprocess.run(prefix + ['--version'], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        if res.returncode == 0:
            return prefix
    return None


def _rel_display(raw_path, staged_dir):
    if not isinstance(raw_path, str) or not raw_path:
        return ''
    try:
        candidate = Path(raw_path)
        if candidate.is_absolute():
            resolved = Path(os.path.realpath(candidate))
            if resolved.is_relative_to(staged_dir):
                return resolved.relative_to(staged_dir).as_posix()
        return Path(raw_path).as_posix()
    except OSError:
        return raw_path


def main():
    if os.environ.get('AGENT_HUB_SKIP_PRECOMMIT') == '1':
        print('[agent-hub pre-commit] 已通过 AGENT_HUB_SKIP_PRECOMMIT=1 跳过检查', file=sys.stderr)
        return 0

    diff = subprocess.run(
        ['git', 'diff', '--cached', '--name-only', '--diff-filter=ACMR', '-z'],
        capture_output=True,
        text=True,
    )
    if diff.returncode != 0:
        print(f'[agent-hub pre-commit] 无法获取暂存文件列表：{{diff.stderr.strip()}}', file=sys.stderr)
        return 1

    staged_py = sorted(
        entry for entry in diff.stdout.split('\\0')
        if entry and entry.endswith('.py')
    )
    if not staged_py:
        return 0

    top = subprocess.run(['git', 'rev-parse', '--show-toplevel'], capture_output=True, text=True)
    repo_root = Path(os.path.realpath(top.stdout.strip())) if top.returncode == 0 and top.stdout.strip() else Path(os.path.realpath(os.getcwd()))
    py_exe = _select_python()
    failed = False

    with tempfile.TemporaryDirectory(prefix='agent-hub-precommit-') as tmpdir:
        tmp_root = Path(os.path.realpath(tmpdir))
        staged_dir = tmp_root / 'staged'
        pycache_dir = tmp_root / 'pycache'
        staged_dir.mkdir(parents=True, exist_ok=True)
        extracted = []

        for rel in staged_py:
            parts = Path(rel).parts
            if '\\x00' in rel or os.path.isabs(rel) or not parts or any(p in ('', '.', '..') for p in parts):
                print(
                    f'[agent-hub pre-commit] 暂存文件路径非法，拒绝提交：{{rel}}\\n'
                    '如需临时跳过本次检查，可运行：AGENT_HUB_SKIP_PRECOMMIT=1 git commit ...',
                    file=sys.stderr,
                )
                return 1
            blob = subprocess.run(['git', 'show', ':' + rel], capture_output=True)
            if blob.returncode != 0:
                detail = blob.stderr.decode('utf-8', errors='replace').strip() or f'exit={{blob.returncode}}'
                print(
                    f'[agent-hub pre-commit] 提取暂存文件失败（{{rel}}）：{{detail}}\\n'
                    '[agent-hub pre-commit] 提交已阻止。如需临时跳过本次检查，可运行：AGENT_HUB_SKIP_PRECOMMIT=1 git commit ...',
                    file=sys.stderr,
                )
                return 1
            dest = staged_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(blob.stdout)
            dest_real = Path(os.path.realpath(dest))
            info = os.lstat(dest_real)
            if not dest_real.is_relative_to(staged_dir) or not stat.S_ISREG(info.st_mode):
                print(
                    f'[agent-hub pre-commit] 暂存文件提取路径校验失败，拒绝提交：{{rel}}',
                    file=sys.stderr,
                )
                return 1
            extracted.append((rel, str(dest_real)))

        abs_files = [abs_path for _, abs_path in extracted]

        # 1. Syntax check via py_compile (isolated mode + private pycache)
        for _, abs_path in extracted:
            res = subprocess.run(
                [py_exe, '-I', '-X', f'pycache_prefix={{pycache_dir}}', '-m', 'py_compile', '--', abs_path],
                cwd=str(staged_dir),
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                failed = True
                output = (res.stderr or res.stdout or '').strip()
                output = output.replace(str(staged_dir) + os.sep, '')
                if output:
                    print('[agent-hub pre-commit] py_compile 语法错误：', file=sys.stderr)
                    print(output, file=sys.stderr)

        # 2. Static check via ruff (fixed isolated E9,F rules, validated absolute paths)
        ruff_prefix = _resolve_ruff(py_exe, repo_root)
        if ruff_prefix is not None:
            ruff_cmd = (
                list(ruff_prefix)
                + ['check', '--isolated', '--no-cache', '--no-fix', '--select', 'E9,F', '--output-format', 'json', '--']
                + abs_files
            )
            res = subprocess.run(
                ruff_cmd,
                cwd=str(staged_dir),
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                failed = True
                formatted = []
                if res.returncode == 1:
                    try:
                        items = json.loads(res.stdout)
                    except ValueError:
                        items = None
                    if isinstance(items, list):
                        for item in items:
                            if not isinstance(item, dict):
                                continue
                            fname = _rel_display(item.get('filename'), staged_dir)
                            loc = item.get('location') if isinstance(item.get('location'), dict) else {{}}
                            row = loc.get('row')
                            code = item.get('code') or 'RUFF'
                            msg = item.get('message') or ''
                            loc_str = f'{{fname}}:{{row}}' if row is not None else fname
                            formatted.append(f'{{loc_str}}: {{code}} {{msg}}'.strip())
                if formatted:
                    print('[agent-hub pre-commit] ruff 检查未通过：', file=sys.stderr)
                    for line in formatted:
                        print(line, file=sys.stderr)
                else:
                    output = (res.stderr or res.stdout or f'exit={{res.returncode}}').strip()
                    output = output.replace(str(staged_dir) + os.sep, '')
                    if output:
                        print('[agent-hub pre-commit] ruff 检查未通过：', file=sys.stderr)
                        print(output, file=sys.stderr)
        else:
            print('[agent-hub pre-commit] 提示：未检测到 ruff，仅执行了 py_compile 语法检查。', file=sys.stderr)

    if failed:
        print(
            '[agent-hub pre-commit] 提交已阻止。请修复上述问题后重新 `git add` 并提交；\\n'
            '如需临时跳过本次检查，可运行：AGENT_HUB_SKIP_PRECOMMIT=1 git commit ...',
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
'''


def _lstat_reject_symlink(path, label, *, dir_fd=None):
    """lstat path (or name under dir_fd); raise _UnsafeHookPathError if symlink.

    Returns os.stat_result or None if FileNotFoundError.
    """
    try:
        info = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _UnsafeHookPathError(f'无法检查 {label}（{error}）') from None
    if stat.S_ISLNK(info.st_mode):
        raise _UnsafeHookPathError(f'{label} 为符号链接')
    return info


def _git_common_dir(repo):
    repo_real = Path(os.path.realpath(repo))
    res = subprocess.run(
        ['git', '-C', str(repo_real), 'rev-parse', '--git-common-dir'],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        detail = (res.stderr or '').strip() or 'not a git repository'
        raise RuntimeError(f'无法解析 git common dir：{detail}')
    raw = res.stdout.strip()
    raw_path = Path(raw) if Path(raw).is_absolute() else Path(os.path.normpath(str(repo_real / raw)))
    info = _lstat_reject_symlink(raw_path, f'git common dir ({raw_path})')
    if info is None or not stat.S_ISDIR(info.st_mode):
        raise _UnsafeHookPathError(f'git common dir 不是目录（{raw_path}）')
    common_dir = Path(os.path.realpath(raw_path))
    real_info = _lstat_reject_symlink(common_dir, f'git common dir ({common_dir})')
    if real_info is None or not stat.S_ISDIR(real_info.st_mode):
        raise _UnsafeHookPathError(f'git common dir 不是目录（{common_dir}）')
    return common_dir


def _supports_dir_fd():
    return os.name != 'nt' and hasattr(os, 'O_NOFOLLOW') and os.open in os.supports_dir_fd


def _open_hooks_dir_fd(common_dir, *, create=False):
    """Validate common_dir -> hooks via lstat and open hooks dir without following symlinks.

    Returns (hooks_dir_path, dir_fd_or_None). dir_fd is None only when hooks/ does
    not exist and create=False, or on platforms without dir_fd support (where lstat
    validation has still been enforced).
    """
    hooks_dir = common_dir / 'hooks'
    if not _supports_dir_fd():
        common_info = _lstat_reject_symlink(common_dir, f'git common dir ({common_dir})')
        if common_info is None or not stat.S_ISDIR(common_info.st_mode):
            raise _UnsafeHookPathError(f'git common dir 不是目录（{common_dir}）')
        hooks_info = _lstat_reject_symlink(hooks_dir, f'hooks 目录（{hooks_dir}）')
        if hooks_info is None:
            if not create:
                return hooks_dir, None
            hooks_dir.mkdir(exist_ok=True)
            hooks_info = _lstat_reject_symlink(hooks_dir, f'hooks 目录（{hooks_dir}）')
        if hooks_info is None or not stat.S_ISDIR(hooks_info.st_mode):
            raise _UnsafeHookPathError(f'hooks 路径不是目录（{hooks_dir}）')
        return hooks_dir, None

    dir_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_DIRECTORY', 0)
    try:
        common_fd = os.open(str(common_dir), dir_flags)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise _UnsafeHookPathError(f'git common dir 为符号链接或非目录（{common_dir}）') from None
        raise _UnsafeHookPathError(f'无法打开 git common dir（{common_dir}）：{error}') from None

    try:
        hooks_info = _lstat_reject_symlink('hooks', f'hooks 目录（{hooks_dir}）', dir_fd=common_fd)
        if hooks_info is None:
            if not create:
                return hooks_dir, None
            try:
                os.mkdir('hooks', dir_fd=common_fd)
            except FileExistsError:
                pass
            hooks_info = _lstat_reject_symlink('hooks', f'hooks 目录（{hooks_dir}）', dir_fd=common_fd)
        if hooks_info is None or not stat.S_ISDIR(hooks_info.st_mode):
            raise _UnsafeHookPathError(f'hooks 路径不是目录（{hooks_dir}）')
        try:
            hooks_fd = os.open('hooks', dir_flags, dir_fd=common_fd)
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.ENOTDIR):
                raise _UnsafeHookPathError(f'hooks 目录为符号链接或非目录（{hooks_dir}）') from None
            raise _UnsafeHookPathError(f'无法打开 hooks 目录（{hooks_dir}）：{error}') from None
        return hooks_dir, hooks_fd
    finally:
        os.close(common_fd)


def _inspect_hook(hooks_dir, hooks_fd):
    """Inspect pre-commit inside validated hooks dir without following symlinks.

    Returns (state, info) where state is one of:
    'missing', 'symlink', 'non_regular', 'managed', 'foreign'.
    """
    try:
        if hooks_fd is not None:
            info = os.stat(HOOK_NAME, dir_fd=hooks_fd, follow_symlinks=False)
        else:
            info = os.lstat(hooks_dir / HOOK_NAME)
    except FileNotFoundError:
        return 'missing', None
    if stat.S_ISLNK(info.st_mode):
        return 'symlink', info
    if not stat.S_ISREG(info.st_mode):
        return 'non_regular', info
    try:
        if hooks_fd is not None:
            fd = os.open(HOOK_NAME, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=hooks_fd)
            with os.fdopen(fd, 'r', encoding='utf-8', errors='replace') as handle:
                head = [handle.readline().rstrip('\r\n') for _ in range(5)]
        else:
            with open(hooks_dir / HOOK_NAME, 'r', encoding='utf-8', errors='replace') as handle:
                head = [handle.readline().rstrip('\r\n') for _ in range(5)]
    except OSError:
        return 'foreign', info
    return ('managed' if HOOK_MARKER in head else 'foreign'), info


def install_hook(repo, *, python_executable=None):
    try:
        common_dir = _git_common_dir(repo)
        hooks_dir, hooks_fd = _open_hooks_dir_fd(common_dir, create=True)
    except _UnsafeHookPathError as error:
        return 1, f'拒绝安装：{error}'

    hook_path = hooks_dir / HOOK_NAME
    try:
        state, _ = _inspect_hook(hooks_dir, hooks_fd)
        if state == 'symlink':
            return 1, f'拒绝安装：pre-commit 钩子为符号链接（{hook_path}）'
        if state in ('foreign', 'non_regular'):
            return 1, f'拒绝覆盖：已存在非本工具安装的 pre-commit 钩子（{hook_path}），请先手动备份或移除'

        content = _render_hook(python_executable or sys.executable)
        tmp_name = f'.pre-commit-{secrets.token_hex(8)}.tmp'
        if hooks_fd is not None:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(tmp_name, flags, 0o755, dir_fd=hooks_fd)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as handle:
                    handle.write(content)
                    handle.flush()
                    if hasattr(os, 'fchmod'):
                        os.fchmod(handle.fileno(), 0o755)
                os.replace(tmp_name, HOOK_NAME, src_dir_fd=hooks_fd, dst_dir_fd=hooks_fd)
            except BaseException:
                try:
                    os.unlink(tmp_name, dir_fd=hooks_fd)
                except OSError:
                    pass
                raise
        else:
            tmp_path = hooks_dir / tmp_name
            fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o755)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as handle:
                    handle.write(content)
                os.chmod(tmp_path, 0o755)
                os.replace(tmp_path, hook_path)
            except BaseException:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
    finally:
        if hooks_fd is not None:
            os.close(hooks_fd)
    return 0, f'已安装 pre-commit 钩子：{hook_path}'


def uninstall_hook(repo):
    try:
        common_dir = _git_common_dir(repo)
        hooks_dir, hooks_fd = _open_hooks_dir_fd(common_dir, create=False)
    except _UnsafeHookPathError as error:
        return 1, f'拒绝卸载：{error}'

    hook_path = hooks_dir / HOOK_NAME
    if hooks_fd is None and not hooks_dir.exists():
        return 0, f'未安装 pre-commit 钩子：{hook_path}'
    try:
        state, _ = _inspect_hook(hooks_dir, hooks_fd)
        if state == 'missing':
            return 0, f'未安装 pre-commit 钩子：{hook_path}'
        if state == 'symlink':
            return 1, f'拒绝卸载：pre-commit 钩子为符号链接（{hook_path}）'
        if state != 'managed':
            return 1, f'拒绝卸载：该 pre-commit 钩子不是本工具安装的（{hook_path}）'
        if hooks_fd is not None:
            os.unlink(HOOK_NAME, dir_fd=hooks_fd)
        else:
            hook_path.unlink()
    finally:
        if hooks_fd is not None:
            os.close(hooks_fd)
    return 0, f'已卸载 pre-commit 钩子：{hook_path}'


def hook_status(repo):
    try:
        common_dir = _git_common_dir(repo)
        hooks_dir, hooks_fd = _open_hooks_dir_fd(common_dir, create=False)
    except _UnsafeHookPathError as error:
        return 1, f'status: unsafe_path ({error})'

    hook_path = hooks_dir / HOOK_NAME
    if hooks_fd is None and not hooks_dir.exists():
        return 0, f'status: not_installed ({hook_path})'
    try:
        state, info = _inspect_hook(hooks_dir, hooks_fd)
        if state == 'missing':
            return 0, f'status: not_installed ({hook_path})'
        if state == 'managed':
            executable = bool(info and (info.st_mode & 0o111)) if os.name != 'nt' else os.access(hook_path, os.X_OK)
            if executable:
                return 0, f'status: installed ({hook_path})'
            return 0, f'status: installed_not_executable ({hook_path})'
        if state == 'symlink':
            return 1, f'status: symlink_hook ({hook_path})'
        return 0, f'status: foreign_hook ({hook_path})'
    finally:
        if hooks_fd is not None:
            os.close(hooks_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Install, uninstall, or inspect Agent Hub pre-commit hook.')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--install', action='store_true', help='install the pre-commit hook into git common dir')
    group.add_argument('--uninstall', action='store_true', help='uninstall the managed pre-commit hook')
    group.add_argument('--status', action='store_true', help='show pre-commit hook installation status')
    parser.add_argument('--repo', default=os.getcwd(), help='target git repository path (default: cwd)')
    args = parser.parse_args(argv)
    try:
        if args.install:
            code, message = install_hook(args.repo)
        elif args.uninstall:
            code, message = uninstall_hook(args.repo)
        else:
            code, message = hook_status(args.repo)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    stream = sys.stdout if code == 0 else sys.stderr
    print(message, file=stream)
    return code


if __name__ == '__main__':
    sys.exit(main())
