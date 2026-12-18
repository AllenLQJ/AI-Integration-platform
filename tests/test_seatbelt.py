import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_hub.models import HubError
from agent_hub.seatbelt import (
    SANDBOX_EXEC,
    build_seatbelt_profile,
    cleanup_task_tmpdir,
    create_task_tmpdir,
    resolve_git_context,
    seatbelt_available,
    seatbelt_unavailable_reason,
    task_tmpdir_path,
    wrap_command,
)


class SeatbeltProfileTests(unittest.TestCase):
    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_edit_worktree_profile_contains_allows_denies_and_correct_order(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / 'wt'
            tmp = root / 'tmp'
            common = root / 'repo' / '.git'
            gitdir = common / 'worktrees' / 'wt'
            home = root / 'home'
            agy_dir = home / '.gemini' / 'antigravity-cli'

            profile = build_seatbelt_profile(
                workspace=ws,
                tmpdir=tmp,
                workspace_writable=True,
                extra_write_subpaths=(agy_dir,),
                git_context={
                    'gitdir': str(gitdir),
                    'commondir': str(common),
                    'branch': 'hub/task-123',
                },
                home_dir=home,
            )

        self.assertIn('(version 1)', profile)
        self.assertIn('(allow default)', profile)
        self.assertIn('(deny file-write* (subpath "/"))', profile)
        self.assertIn(f'(subpath "{ws}")', profile)
        self.assertIn(f'(subpath "{tmp}")', profile)
        self.assertIn('(literal "/dev/null")', profile)
        self.assertIn('(literal "/dev/ptmx")', profile)
        self.assertIn('(regex #"^/dev/tty.*")', profile)
        self.assertIn('(subpath "/dev/fd")', profile)
        self.assertIn(f'(subpath "{agy_dir}")', profile)
        self.assertIn(f'(subpath "{gitdir}")', profile)
        self.assertIn(f'(subpath "{common}/objects")', profile)

        # Explicit git denials must come AFTER broad allows (SBPL last-rule-wins).
        allow_gitdir_pos = profile.index(f'(subpath "{gitdir}")')
        deny_config_pos = profile.index(f'(subpath "{common}/config")')
        deny_hooks_pos = profile.index(f'(subpath "{common}/hooks")')
        deny_info_pos = profile.index(f'(subpath "{common}/info")')
        deny_refs_pos = profile.index(f'(subpath "{common}/refs/heads")')
        deny_worktree_cfg_pos = profile.index(f'(subpath "{gitdir}/config.worktree")')
        deny_packed_pos = profile.index(f'(literal "{common}/packed-refs")')
        self.assertLess(allow_gitdir_pos, deny_config_pos)
        self.assertLess(allow_gitdir_pos, deny_hooks_pos)
        self.assertLess(allow_gitdir_pos, deny_info_pos)
        self.assertLess(allow_gitdir_pos, deny_refs_pos)
        self.assertLess(allow_gitdir_pos, deny_worktree_cfg_pos)
        self.assertLess(allow_gitdir_pos, deny_packed_pos)

        # Task branch ref/reflog re-allow must come AFTER refs/heads deny.
        allow_branch_ref_pos = profile.index(f'(literal "{common}/refs/heads/hub/task-123")')
        allow_branch_lock_pos = profile.index(f'(literal "{common}/refs/heads/hub/task-123.lock")')
        allow_branch_log_pos = profile.index(f'(literal "{common}/logs/refs/heads/hub/task-123")')
        self.assertLess(deny_refs_pos, allow_branch_ref_pos)
        self.assertLess(deny_refs_pos, allow_branch_lock_pos)
        self.assertLess(deny_refs_pos, allow_branch_log_pos)

        # Sensitive read denials.
        self.assertIn('(deny file-read*', profile)
        self.assertIn(f'(subpath "{home}/.ssh")', profile)
        self.assertIn(f'(subpath "{home}/.aws")', profile)
        self.assertIn(f'(subpath "{home}/.gnupg")', profile)

    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_read_only_profile_denies_workspace_and_git_writes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / 'ro-ws'
            tmp = root / 'tmp'
            common = root / 'repo' / '.git'
            gitdir = common / 'worktrees' / 'ro-ws'
            home = root / 'home'
            agy_dir = home / '.gemini' / 'antigravity-cli'

            profile = build_seatbelt_profile(
                workspace=ws,
                tmpdir=tmp,
                workspace_writable=False,
                extra_write_subpaths=(agy_dir,),
                git_context={
                    'gitdir': str(gitdir),
                    'commondir': str(common),
                    'branch': 'hub/task-ro',
                },
                home_dir=home,
            )

        self.assertNotIn(f'(subpath "{ws}")', profile)
        self.assertNotIn(f'(subpath "{common}/objects")', profile)
        self.assertNotIn(f'(literal "{common}/refs/heads/hub/task-ro")', profile)
        self.assertIn(f'(subpath "{tmp}")', profile)
        self.assertIn(f'(subpath "{agy_dir}")', profile)
        self.assertIn(f'(subpath "{home}/.ssh")', profile)

    def test_unsafe_branch_name_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            for bad in ('../main', '/abs', 'hub//x', 'hub/..', 'a\\b'):
                with self.subTest(bad=bad), self.assertRaises(HubError) as caught:
                    build_seatbelt_profile(
                        workspace=root / 'wt',
                        tmpdir=root / 'tmp',
                        workspace_writable=True,
                        git_context={
                            'gitdir': str(root / 'gitdir'),
                            'commondir': str(root / 'common'),
                            'branch': bad,
                        },
                        home_dir=root / 'home',
                    )
                self.assertEqual(caught.exception.code, 'INVALID_WORKSPACE')

    def test_resolve_git_context_from_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / 'repo'
            wt = root / 'wt'
            repo.mkdir()
            subprocess.check_call(['git', 'init', '-q', '-b', 'main'], cwd=repo)
            (repo / 'a.txt').write_text('hi\n', encoding='utf-8')
            subprocess.check_call(['git', 'add', 'a.txt'], cwd=repo)
            subprocess.check_call(
                ['git', '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qm', 'init'],
                cwd=repo,
            )
            subprocess.check_call(['git', 'worktree', 'add', '-q', '-b', 'hub/demo', str(wt), 'HEAD'], cwd=repo)

            ctx = resolve_git_context(wt)
            self.assertIsNotNone(ctx)
            self.assertEqual(ctx['commondir'], os.path.realpath(str(repo / '.git')))
            self.assertEqual(ctx['gitdir'], os.path.realpath(str(repo / '.git' / 'worktrees' / 'wt')))
            self.assertEqual(ctx['branch'], 'hub/demo')

    def test_availability_and_wrapping(self):
        self.assertFalse(seatbelt_available(platform='linux', sandbox_exec=SANDBOX_EXEC))
        self.assertIn('non-macOS', seatbelt_unavailable_reason(platform='linux'))
        self.assertFalse(seatbelt_available(platform='darwin', sandbox_exec='/nonexistent/sandbox-exec'))
        self.assertIn('not found', seatbelt_unavailable_reason(platform='darwin', sandbox_exec='/nonexistent/sandbox-exec'))

        wrapped = wrap_command(['agy', '-p', 'hi'], '(version 1)\n')
        self.assertEqual(wrapped, [SANDBOX_EXEC, '-p', '(version 1)\n', '--', 'agy', '-p', 'hi'])

    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_task_tmpdir_path_creates_isolated_dir(self):
        with tempfile.TemporaryDirectory() as td:
            p1 = task_tmpdir_path('agent-hub-test', 'task-a', base_dir=td, create=True)
            p2 = task_tmpdir_path('agent-hub-test', 'task-b', base_dir=td, create=True)
            self.assertTrue(p1.is_dir())
            self.assertTrue(p2.is_dir())
            self.assertNotEqual(p1, p2)

    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_sensitive_dir_symlinks_deny_both_original_and_realpath_and_private_aliases(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / 'home'
            vault = root / 'vault'
            home.mkdir()
            (vault / 'ssh_real').mkdir(parents=True)
            (vault / 'aws_real').mkdir(parents=True)
            (vault / 'gnupg_real').mkdir(parents=True)
            os.symlink(vault / 'ssh_real', home / '.ssh')
            os.symlink(vault / 'aws_real', home / '.aws')
            os.symlink(vault / 'gnupg_real', home / '.gnupg')

            profile = build_seatbelt_profile(
                workspace='/tmp/ws-link-check',
                tmpdir='/tmp/tmp-link-check',
                workspace_writable=True,
                home_dir=home,
            )

        # Both /tmp and /private/tmp variants must appear for allowed paths.
        self.assertIn('(subpath "/tmp/ws-link-check")', profile)
        self.assertIn('(subpath "/private/tmp/ws-link-check")', profile)
        self.assertIn('(subpath "/tmp/tmp-link-check")', profile)
        self.assertIn('(subpath "/private/tmp/tmp-link-check")', profile)

        # Both original ~/.ssh (~/.aws, ~/.gnupg) and symlink realpath targets must be denied.
        for name, target in (
            ('.ssh', vault / 'ssh_real'),
            ('.aws', vault / 'aws_real'),
            ('.gnupg', vault / 'gnupg_real'),
        ):
            self.assertIn(f'(subpath "{home / name}")', profile)
            self.assertIn(f'(subpath "{target}")', profile)

    def test_create_task_tmpdir_rejects_symlink_parent_and_enforces_0700(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            victim = root / 'victim'
            victim.mkdir()
            (victim / 'keep.txt').write_text('precious\n', encoding='utf-8')
            # Pre-plant a symlink as the namespace parent directory.
            os.symlink(victim, root / 'agent-hub-antigravity')

            with self.assertRaises(HubError) as caught:
                create_task_tmpdir('agent-hub-antigravity', base_dir=root)
            self.assertEqual(caught.exception.code, 'SANDBOX_UNAVAILABLE')
            self.assertTrue((victim / 'keep.txt').is_file())

    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_create_and_cleanup_task_tmpdir_exclusive_and_symlink_safe(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            managed = create_task_tmpdir('agent-hub-antigravity', base_dir=root)
            parent = root / 'agent-hub-antigravity'
            self.assertEqual(stat.S_IMODE(os.lstat(parent).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(managed.path).st_mode), 0o700)
            self.assertTrue(managed.path.is_dir())

            # Normal cleanup deletes the exact directory.
            self.assertTrue(managed.cleanup())
            self.assertFalse(managed.path.exists())

            # If path is swapped for a symlink pointing at a victim dir before cleanup,
            # cleanup must refuse to delete the symlink or its target.
            managed2 = create_task_tmpdir('agent-hub-antigravity', base_dir=root)
            victim = root / 'victim'
            victim.mkdir()
            (victim / 'secret.txt').write_text('do-not-delete\n', encoding='utf-8')
            shutil.rmtree(managed2.path)
            os.symlink(victim, managed2.path)

            self.assertFalse(cleanup_task_tmpdir(managed2))
            self.assertTrue(managed2.path.is_symlink())
            self.assertTrue((victim / 'secret.txt').is_file())
            os.unlink(managed2.path)

            # If path is replaced by a different real directory (different inode),
            # cleanup must refuse to delete it.
            # Build the replacement before removing the original: Linux reuses a freed
            # inode at once, so rmtree-then-mkdir could recreate the same (dev, ino).
            managed3 = create_task_tmpdir('agent-hub-antigravity', base_dir=root)
            replacement = root / 'replacement'
            replacement.mkdir(mode=0o700)
            (replacement / 'new.txt').write_text('keep\n', encoding='utf-8')
            shutil.rmtree(managed3.path)
            os.rename(replacement, managed3.path)
            self.assertNotEqual(os.lstat(managed3.path).st_ino, managed3.st_ino)
            self.assertFalse(managed3.cleanup())
            self.assertTrue((managed3.path / 'new.txt').is_file())


if __name__ == '__main__':
    unittest.main()
