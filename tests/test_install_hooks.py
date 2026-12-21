import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'install_hooks.py'


def _git(cwd, *args, env=None, check=True):
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    return subprocess.run(
        ['git', '-C', str(cwd), *args],
        capture_output=True,
        text=True,
        env=run_env,
        check=check,
    )


def _init_repo(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, 'init')
    _git(path, 'config', 'user.email', 'test@example.com')
    _git(path, 'config', 'user.name', 'Test User')
    (path / 'README.md').write_text('init\n', encoding='utf-8')
    _git(path, 'add', 'README.md')
    _git(path, 'commit', '-m', 'init')


def _run_installer(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


class InstallHooksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='hub-hooks-test-')
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        _init_repo(self.repo)
        self.hook_path = self.repo / '.git' / 'hooks' / 'pre-commit'

    def tearDown(self):
        self.tmp.cleanup()

    def test_status_install_uninstall_lifecycle(self):
        st0 = _run_installer('--status', '--repo', str(self.repo))
        self.assertEqual(st0.returncode, 0)
        self.assertIn('not_installed', st0.stdout)

        inst = _run_installer('--install', '--repo', str(self.repo))
        self.assertEqual(inst.returncode, 0, inst.stderr)
        self.assertTrue(self.hook_path.is_file())
        self.assertTrue(os.access(self.hook_path, os.X_OK))

        st1 = _run_installer('--status', '--repo', str(self.repo))
        self.assertEqual(st1.returncode, 0)
        self.assertIn('status: installed', st1.stdout)

        # Idempotent re-install succeeds
        inst2 = _run_installer('--install', '--repo', str(self.repo))
        self.assertEqual(inst2.returncode, 0, inst2.stderr)

        uninst = _run_installer('--uninstall', '--repo', str(self.repo))
        self.assertEqual(uninst.returncode, 0, uninst.stderr)
        self.assertFalse(self.hook_path.exists())

        st2 = _run_installer('--status', '--repo', str(self.repo))
        self.assertEqual(st2.returncode, 0)
        self.assertIn('not_installed', st2.stdout)

    def test_refuses_to_overwrite_or_remove_foreign_hook(self):
        self.hook_path.parent.mkdir(parents=True, exist_ok=True)
        self.hook_path.write_text('#!/bin/sh\necho custom hook\n', encoding='utf-8')
        os.chmod(self.hook_path, 0o755)

        st = _run_installer('--status', '--repo', str(self.repo))
        self.assertEqual(st.returncode, 0)
        self.assertIn('foreign_hook', st.stdout)

        inst = _run_installer('--install', '--repo', str(self.repo))
        self.assertNotEqual(inst.returncode, 0)
        self.assertIn('拒绝覆盖', inst.stderr)
        self.assertIn('custom hook', self.hook_path.read_text(encoding='utf-8'))

        uninst = _run_installer('--uninstall', '--repo', str(self.repo))
        self.assertNotEqual(uninst.returncode, 0)
        self.assertIn('拒绝卸载', uninst.stderr)
        self.assertTrue(self.hook_path.exists())

    def test_refuses_symlink_hook(self):
        target = self.root / 'outside_hook'
        target.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        self.hook_path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, self.hook_path)

        inst = _run_installer('--install', '--repo', str(self.repo))
        self.assertNotEqual(inst.returncode, 0)
        uninst = _run_installer('--uninstall', '--repo', str(self.repo))
        self.assertNotEqual(uninst.returncode, 0)

    def test_refuses_symlinked_hooks_dir_for_install_uninstall_and_status(self):
        other_repo = self.root / 'other_repo'
        _init_repo(other_repo)
        other_inst = _run_installer('--install', '--repo', str(other_repo))
        self.assertEqual(other_inst.returncode, 0, other_inst.stderr)
        other_hook = other_repo / '.git' / 'hooks' / 'pre-commit'
        self.assertTrue(other_hook.is_file())

        hooks_dir = self.repo / '.git' / 'hooks'
        if hooks_dir.exists() or hooks_dir.is_symlink():
            shutil.rmtree(hooks_dir)
        os.symlink(other_repo / '.git' / 'hooks', hooks_dir)

        inst = _run_installer('--install', '--repo', str(self.repo))
        self.assertNotEqual(inst.returncode, 0)
        self.assertIn('符号链接', inst.stderr)

        uninst = _run_installer('--uninstall', '--repo', str(self.repo))
        self.assertNotEqual(uninst.returncode, 0)
        self.assertIn('符号链接', uninst.stderr)
        self.assertTrue(other_hook.is_file(), 'must not delete managed hook in symlink target repo')

        st = _run_installer('--status', '--repo', str(self.repo))
        self.assertNotEqual(st.returncode, 0)

    def test_hook_isolated_ignores_pyproject_fix_only_and_extend(self):
        inst = _run_installer('--install', '--repo', str(self.repo))
        self.assertEqual(inst.returncode, 0, inst.stderr)

        (self.repo / 'pyproject.toml').write_text(
            '[tool.ruff]\n'
            'extend = "/nonexistent/agent-hub-forbidden-extend.toml"\n'
            'fix-only = true\n',
            encoding='utf-8',
        )
        original = 'import os\n\nx = 1\n'
        sample = self.repo / 'sample.py'
        sample.write_text(original, encoding='utf-8')
        _git(self.repo, 'add', 'pyproject.toml', 'sample.py')

        res = _git(self.repo, 'commit', '-m', 'isolated test', check=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn('F401', res.stderr)
        self.assertNotIn('forbidden-extend', res.stderr)
        self.assertEqual(sample.read_text(encoding='utf-8'), original)

    def test_hook_checks_at_prefixed_filename_as_source(self):
        inst = _run_installer('--install', '--repo', str(self.repo))
        self.assertEqual(inst.returncode, 0, inst.stderr)

        at_file = self.repo / '@x.py'
        at_file.write_text('import os\n\nx = 1\n', encoding='utf-8')
        _git(self.repo, 'add', '@x.py')
        bad = _git(self.repo, 'commit', '-m', 'at bad', check=False)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn('F401', bad.stderr)

        at_file.write_text('x = 1\n', encoding='utf-8')
        _git(self.repo, 'add', '@x.py')
        good = _git(self.repo, 'commit', '-m', 'at good', check=False)
        self.assertEqual(good.returncode, 0, good.stderr)

    def test_hook_blocks_commit_on_blob_extraction_failure_and_allows_skip(self):
        inst = _run_installer('--install', '--repo', str(self.repo))
        self.assertEqual(inst.returncode, 0, inst.stderr)

        (self.repo / 'good.py').write_text('x = 1\n', encoding='utf-8')
        _git(self.repo, 'add', 'good.py')

        real_git = shutil.which('git')
        self.assertIsNotNone(real_git)
        fake_bin = self.root / 'fake_bin'
        fake_bin.mkdir(parents=True, exist_ok=True)
        fake_git = fake_bin / 'git'
        fake_git.write_text(
            f'#!{sys.executable}\n'
            'import os, sys\n'
            'if len(sys.argv) > 1 and sys.argv[1] == "show":\n'
            '    sys.stderr.write("fatal: simulated blob failure\\n")\n'
            '    sys.exit(128)\n'
            f'os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])\n',
            encoding='utf-8',
        )
        os.chmod(fake_git, 0o755)

        env = os.environ.copy()
        env['PATH'] = f'{fake_bin}{os.pathsep}{env.get("PATH", "")}'
        res = subprocess.run(
            [str(self.hook_path)],
            cwd=str(self.repo),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn('提取暂存文件失败', res.stderr)
        self.assertIn('AGENT_HUB_SKIP_PRECOMMIT=1', res.stderr)

        env_skip = dict(env)
        env_skip['AGENT_HUB_SKIP_PRECOMMIT'] = '1'
        res_skip = subprocess.run(
            [str(self.hook_path)],
            cwd=str(self.repo),
            env=env_skip,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_skip.returncode, 0, res_skip.stderr)

    def test_hook_blocks_syntax_error_and_ruff_violation_and_allows_clean_or_skip(self):
        inst = _run_installer('--install', '--repo', str(self.repo))
        self.assertEqual(inst.returncode, 0, inst.stderr)

        # 1. Staged syntax error -> blocked
        (self.repo / 'bad.py').write_text('def broken(:\n    pass\n', encoding='utf-8')
        _git(self.repo, 'add', 'bad.py')
        bad_commit = _git(self.repo, 'commit', '-m', 'bad syntax', check=False)
        self.assertNotEqual(bad_commit.returncode, 0)
        self.assertIn('AGENT_HUB_SKIP_PRECOMMIT=1', bad_commit.stderr)

        # 2. Staged ruff violation -> blocked
        (self.repo / 'bad.py').write_text('import os\n\nx = 1\n', encoding='utf-8')
        _git(self.repo, 'add', 'bad.py')
        lint_commit = _git(self.repo, 'commit', '-m', 'bad lint', check=False)
        self.assertNotEqual(lint_commit.returncode, 0)
        self.assertIn('F401', lint_commit.stderr)

        # 3. Skip env var bypasses hook
        skip_commit = _git(
            self.repo, 'commit', '-m', 'skip bad',
            env={'AGENT_HUB_SKIP_PRECOMMIT': '1'},
            check=False,
        )
        self.assertEqual(skip_commit.returncode, 0, skip_commit.stderr)

        # 4. Clean staged .py file -> allowed, no cache left in repo
        (self.repo / 'good.py').write_text('def add(a, b):\n    return a + b\n', encoding='utf-8')
        _git(self.repo, 'add', 'good.py')
        good_commit = _git(self.repo, 'commit', '-m', 'good file', check=False)
        self.assertEqual(good_commit.returncode, 0, good_commit.stderr)
        self.assertFalse((self.repo / '__pycache__').exists())
        self.assertFalse((self.repo / '.ruff_cache').exists())

    def test_hook_only_checks_staged_files_and_works_in_worktree(self):
        inst = _run_installer('--install', '--repo', str(self.repo))
        self.assertEqual(inst.returncode, 0, inst.stderr)

        # Unstaged broken .py must NOT block committing a clean .txt file
        (self.repo / 'unstaged_bad.py').write_text('def oops(:\n', encoding='utf-8')
        (self.repo / 'doc.txt').write_text('ok\n', encoding='utf-8')
        _git(self.repo, 'add', 'doc.txt')
        res = _git(self.repo, 'commit', '-m', 'only txt', check=False)
        self.assertEqual(res.returncode, 0, res.stderr)

        # Worktree shares git common dir hooks
        wt = self.root / 'wt'
        _git(self.repo, 'worktree', 'add', '-b', 'wt-branch', str(wt))
        (wt / 'wt_bad.py').write_text('def oops(:\n', encoding='utf-8')
        _git(wt, 'add', 'wt_bad.py')
        wt_fail = _git(wt, 'commit', '-m', 'wt bad', check=False)
        self.assertNotEqual(wt_fail.returncode, 0)

        (wt / 'wt_bad.py').write_text('x = 1\n', encoding='utf-8')
        _git(wt, 'add', 'wt_bad.py')
        wt_ok = _git(wt, 'commit', '-m', 'wt good', check=False)
        self.assertEqual(wt_ok.returncode, 0, wt_ok.stderr)


if __name__ == '__main__':
    unittest.main()
