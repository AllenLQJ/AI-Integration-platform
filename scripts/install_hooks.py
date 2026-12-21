"""Optional repository pre-commit hook installer for Agent Hub.

Usage:
    python scripts/install_hooks.py --install [--repo PATH]
    python scripts/install_hooks.py --uninstall [--repo PATH]
    python scripts/install_hooks.py --status [--repo PATH]

Installs a Python pre-commit hook into the repository's git common dir hooks/
directory (shared across worktrees). Checks only staged .py files using
py_compile and ruff (if available). Refuses to overwrite or remove hooks not
managed by this tool. Hub's own host-side git commands pass
`-c core.hooksPath=/dev/null` and are unaffected.
"""
import argparse
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HOOK_MARKER = '# managed-by: agent-hub-install-hooks'


def _render_hook(preferred_python):
    return f'''#!/usr/bin/env python3
{HOOK_MARKER}
"""Agent Hub pre-commit quick check for staged Python files."""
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


def _find_ruff_config(repo_root):
    for name in ('.ruff.toml', 'ruff.toml', 'pyproject.toml'):
        candidate = repo_root / name
        try:
            if candidate.is_symlink():
                return None, True
            info = os.lstat(candidate)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            return candidate, False
    return None, False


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
            if os.path.isabs(rel) or any(p in ('', '.', '..') for p in parts):
                continue
            blob = subprocess.run(['git', 'show', ':' + rel], capture_output=True)
            if blob.returncode != 0:
                continue
            dest = staged_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(blob.stdout)
            extracted.append(rel)

        if not extracted:
            return 0

        # 1. Syntax check via py_compile (isolated mode + private pycache)
        for rel in extracted:
            res = subprocess.run(
                [py_exe, '-I', '-X', f'pycache_prefix={{pycache_dir}}', '-m', 'py_compile', '--', rel],
                cwd=str(staged_dir),
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                failed = True
                output = (res.stderr or res.stdout or '').strip()
                if output:
                    print('[agent-hub pre-commit] py_compile 语法错误：', file=sys.stderr)
                    print(output, file=sys.stderr)

        # 2. Static check via ruff (if available)
        ruff_prefix = _resolve_ruff(py_exe, repo_root)
        if ruff_prefix is not None:
            cfg_path, symlinked = _find_ruff_config(repo_root)
            ruff_cmd = list(ruff_prefix) + ['check', '--no-cache', '--no-fix']
            if symlinked or cfg_path is None:
                ruff_cmd.append('--isolated')
            else:
                ruff_cmd.extend(['--config', str(cfg_path)])
            ruff_cmd.append('--')
            ruff_cmd.extend(extracted)
            res = subprocess.run(
                ruff_cmd,
                cwd=str(staged_dir),
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                failed = True
                output = (res.stdout or res.stderr or '').strip()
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
    path = Path(raw) if Path(raw).is_absolute() else (repo_real / raw)
    return Path(os.path.realpath(path))


def _is_managed_hook(hook_path):
    if hook_path.is_symlink():
        return False
    try:
        info = os.lstat(hook_path)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    try:
        content = hook_path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return False
    return HOOK_MARKER in content.splitlines()[:5]


def install_hook(repo, *, python_executable=None):
    common_dir = _git_common_dir(repo)
    hooks_dir = common_dir / 'hooks'
    if hooks_dir.is_symlink():
        return 1, f'拒绝安装：hooks 目录为符号链接（{hooks_dir}）'
    hook_path = hooks_dir / 'pre-commit'
    if (hook_path.exists() or hook_path.is_symlink()) and not _is_managed_hook(hook_path):
        return 1, f'拒绝覆盖：已存在非本工具安装的 pre-commit 钩子（{hook_path}），请先手动备份或移除'
    hooks_dir.mkdir(parents=True, exist_ok=True)
    content = _render_hook(python_executable or sys.executable)
    fd, tmp_name = tempfile.mkstemp(prefix='.pre-commit-', suffix='.tmp', dir=str(hooks_dir))
    tmp_path = Path(tmp_name)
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
    return 0, f'已安装 pre-commit 钩子：{hook_path}'


def uninstall_hook(repo):
    common_dir = _git_common_dir(repo)
    hook_path = common_dir / 'hooks' / 'pre-commit'
    if not hook_path.exists() and not hook_path.is_symlink():
        return 0, f'未安装 pre-commit 钩子：{hook_path}'
    if not _is_managed_hook(hook_path):
        return 1, f'拒绝卸载：该 pre-commit 钩子不是本工具安装的（{hook_path}）'
    hook_path.unlink()
    return 0, f'已卸载 pre-commit 钩子：{hook_path}'


def hook_status(repo):
    common_dir = _git_common_dir(repo)
    hook_path = common_dir / 'hooks' / 'pre-commit'
    if not hook_path.exists() and not hook_path.is_symlink():
        return 0, f'status: not_installed ({hook_path})'
    if _is_managed_hook(hook_path):
        if os.access(hook_path, os.X_OK):
            return 0, f'status: installed ({hook_path})'
        return 0, f'status: installed_not_executable ({hook_path})'
    return 0, f'status: foreign_hook ({hook_path})'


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
