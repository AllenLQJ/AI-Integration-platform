import errno
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

from agent_hub.isolation_clone import (
    CLONE_EXTRA_GIT_CONFIG,
    _clone_git_config_template,
    _validate_task_id,
    cleanup_orphan_clones,
    expected_alternates_bytes,
    overwrite_clone_git_config,
    run_clone_git,
    verify_clone_identity,
)
from agent_hub.models import HubError
from agent_hub.service import Service
from agent_hub.workspaces import _SAFE_GIT_CONFIG, Workspaces, git_common_dir, safe_git_env

SRC_DIR = Path(__file__).resolve().parent.parent / 'src'
from hub_fixtures import git


def _init_repo(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    git(path, 'init')
    git(path, 'config', 'user.email', 'test@example.com')
    git(path, 'config', 'user.name', 'test')
    (path / 'a.txt').write_text('hello\n', encoding='utf-8')
    git(path, 'add', 'a.txt')
    git(path, 'commit', '-m', 'init')
    return path


class _DummyAdapter:
    capabilities = ('edit_worktree', 'read_only', 'text_only')
    remote_cancel = True
    supported_isolation = ('worktree', 'clone')

    def __init__(self, isolation='worktree'):
        self.isolation = isolation
        self.calls = 0

    def run(self, task, cancel, event):
        self.calls += 1
        target = Path(task['workspace'])
        if task['mode'] == 'edit_worktree':
            (target / 'a.txt').write_text('hello\nfrom-clone\n', encoding='utf-8')
        return {'state': 'succeeded', 'output': 'done'}


class CloneHelperTests(unittest.TestCase):
    def test_task_id_rejects_path_and_refname_hazards(self):
        root = Path(tempfile.gettempdir()) / 'hub-clones-root'
        for bad in ('', '.', '..', '@', 'a/b', 'a\\b', 'a\0b', 'a:b', 'a b', 'tab\tx', 'nl\nx',
                    'a~b', 'a^b', 'a?b', 'a*b', 'a[b', 'a..b', 'a@{b', '.hidden', 'trail.',
                    'x.lock', 'x.partial', 'del\x7f', 'nbsp\u00a0x', None, 7):
            with self.subTest(task_id=bad):
                with self.assertRaises(HubError) as ctx:
                    _validate_task_id(root, bad)
                self.assertEqual(ctx.exception.code, 'INVALID_WORKSPACE')
        for good in ('c1', 'abc-123_DEF', '3f2b9c0e8d7a4b1c9e6f5a4b3c2d1e0f', 'v1.2'):
            with self.subTest(task_id=good):
                target, partial = _validate_task_id(root, good)
                self.assertEqual(target, root / good)
                self.assertEqual(partial, root / (good + '.partial'))

    def test_config_template_has_no_hardcoded_platform_flags(self):
        text = _clone_git_config_template().decode('utf-8')
        self.assertIn('untrackedCache = false', text)
        self.assertNotIn('ignorecase', text)
        self.assertNotIn('precomposeunicode', text)
        mirrored = _clone_git_config_template({'ignorecase': 'false', 'symlinks': 'true', 'bogus': 'true'}).decode('utf-8')
        self.assertIn('ignorecase = false', mirrored)
        self.assertIn('symlinks = true', mirrored)
        self.assertNotIn('bogus', mirrored)

    def test_hash_object_rejects_every_form_except_fixed_rehash(self):
        rejected = (
            ('hash-object', '-w', '--path=a.txt', '--', 'a.txt'),
            ('hash-object', '-t', 'blob', '--stdin'),
            ('hash-object', '-t', 'blob', '--path=a.txt', '--', 'a.txt', '--no-filters'),
            ('hash-object', '-t', 'blob', '--no-filters', '--path=a.txt', '--', 'a.txt'),
            ('hash-object', '-t', 'blob', '--path=a.txt', '--', 'b.txt'),
            ('hash-object', '-t', 'blob', '--path=../a.txt', '--', '../a.txt'),
            ('hash-object', '-t', 'blob', '--path=/tmp/a.txt', '--', '/tmp/a.txt'),
            ('hash-object', '-t', 'blob', '--path=a/../../b.txt', '--', 'a/../../b.txt'),
            ('hash-object', '-t', 'blob', '--literally', '--path=a.txt', '--', 'a.txt'),
        )
        for args in rejected:
            with self.subTest(args=args):
                with self.assertRaises(HubError) as ctx:
                    run_clone_git(
                        'unused', *args, verify=False, overwrite_config=False, allow_prepare_ops=True,
                    )
                self.assertEqual(ctx.exception.code, 'INVALID_WORKSPACE')


class CloneBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = _init_repo(self.root / 'repo')
        self.data_dir = self.root / 'data'
        self.ws = Workspaces(self.data_dir)

    def _prepare_clone(self, task_id='c1'):
        return self.ws.prepare({
            'id': task_id,
            'cwd': str(self.repo),
            'mode': 'edit_worktree',
            'workspace_isolation': 'clone',
        })

    def test_prepare_creates_shared_clone_with_empty_objects_alternates_and_no_worktree_entry(self):
        worktrees_before = git(self.repo, 'worktree', 'list', '--porcelain').decode('utf-8')
        prepared = self._prepare_clone('clone-ok')

        target = Path(prepared['workspace'])
        self.assertEqual(target.parent, self.data_dir / 'clones')
        self.assertEqual(prepared['workspace_isolation'], 'clone')
        self.assertEqual(prepared['workspace_branch'], 'hub/clone-ok')

        # dev/ino matches lstat of clone directory.
        st = target.lstat()
        self.assertEqual(prepared['workspace_dev'], st.st_dev)
        self.assertEqual(prepared['workspace_ino'], st.st_ino)

        # Main repo anchor branch hub/<id> points to baseline, and no worktree was registered.
        anchor_sha = git(self.repo, 'rev-parse', 'refs/heads/hub/clone-ok').decode('utf-8').strip()
        self.assertEqual(anchor_sha, prepared['baseline'])
        worktrees_after = git(self.repo, 'worktree', 'list', '--porcelain').decode('utf-8')
        self.assertEqual(worktrees_before, worktrees_after)

        # Clone objects directory has no loose/pack objects, only info/alternates (+ optional empty pack/).
        objects_dir = target / '.git' / 'objects'
        loose_or_pack = [
            p for p in objects_dir.rglob('*')
            if p.is_file() and p != objects_dir / 'info' / 'alternates'
        ]
        self.assertEqual(loose_or_pack, [])

        # alternates matches main repo objects path byte-for-byte.
        expected_common = git_common_dir(self.repo)
        self.assertEqual(
            (objects_dir / 'info' / 'alternates').read_bytes(),
            expected_alternates_bytes(expected_common),
        )

        # origin remote removed, hooks/ and info/ removed, Hub config template applied.
        self.assertEqual(git(target, 'remote').decode('utf-8').strip(), '')
        self.assertFalse((target / '.git' / 'hooks').exists())
        self.assertFalse((target / '.git' / 'info').exists())
        config_text = (target / '.git' / 'config').read_text(encoding='utf-8')
        self.assertIn('[user]', config_text)
        self.assertIn('name = Agent Hub', config_text)
        self.assertIn('email = agent-hub@localhost', config_text)
        self.assertNotIn('[remote', config_text)

        # Artifacts and ref_integrity work cleanly on clone.
        (target / 'a.txt').write_text('hello\nchanged\n', encoding='utf-8')
        task_rec = dict(prepared, id='clone-ok', cwd=str(self.repo), mode='edit_worktree')
        arts = self.ws.artifacts(task_rec)
        self.assertIn('changed', arts['diff'])
        self.assertIn('a.txt', arts['changed_files'])
        self.assertEqual(self.ws.check_ref_integrity(task_rec)['status'], 'unchanged')

    def test_verify_rejects_dot_git_symlink_and_pointer_file(self):
        prepared = self._prepare_clone('tamper-dotgit')
        target = Path(prepared['workspace'])
        dot_git = target / '.git'
        relocated = self.root / 'moved-git'
        shutil.move(str(dot_git), str(relocated))

        # Replaced with symlink -> WORKSPACE_GIT_TAMPERED
        dot_git.symlink_to(relocated)
        with self.assertRaises(HubError) as ctx:
            self.ws.verify(dict(prepared, cwd=str(self.repo)))
        self.assertEqual(ctx.exception.code, 'WORKSPACE_GIT_TAMPERED')

        # Replaced with gitdir pointer file -> WORKSPACE_GIT_TAMPERED
        dot_git.unlink()
        dot_git.write_text(f'gitdir: {relocated}\n', encoding='utf-8')
        with self.assertRaises(HubError) as ctx2:
            self.ws.verify(dict(prepared, cwd=str(self.repo)))
        self.assertEqual(ctx2.exception.code, 'WORKSPACE_GIT_TAMPERED')

    def test_verify_rejects_forbidden_git_entries(self):
        for rel in (
            'commondir',
            'gitdir',
            'shallow',
            'info/grafts',
            'objects/info/http-alternates',
        ):
            with self.subTest(forbidden=rel):
                prepared = self._prepare_clone('forb-' + rel.replace('/', '-'))
                probe = Path(prepared['workspace']) / '.git' / rel
                probe.parent.mkdir(parents=True, exist_ok=True)
                probe.write_text('evil\n', encoding='utf-8')
                with self.assertRaises(HubError) as ctx:
                    self.ws.verify(dict(prepared, cwd=str(self.repo)))
                self.assertEqual(ctx.exception.code, 'WORKSPACE_GIT_TAMPERED')

    def test_verify_rejects_tampered_alternates(self):
        prepared = self._prepare_clone('tamper-alt')
        alt = Path(prepared['workspace']) / '.git' / 'objects' / 'info' / 'alternates'
        original = alt.read_bytes()

        # Appending an extra alternate path -> WORKSPACE_GIT_TAMPERED
        alt.write_bytes(original + b'/tmp/evil-objects\n')
        with self.assertRaises(HubError) as ctx:
            self.ws.verify(dict(prepared, cwd=str(self.repo)))
        self.assertEqual(ctx.exception.code, 'WORKSPACE_GIT_TAMPERED')

        # Missing trailing newline (not byte-identical) -> WORKSPACE_GIT_TAMPERED
        alt.write_bytes(original.rstrip(b'\n'))
        with self.assertRaises(HubError) as ctx2:
            self.ws.verify(dict(prepared, cwd=str(self.repo)))
        self.assertEqual(ctx2.exception.code, 'WORKSPACE_GIT_TAMPERED')

    def test_verify_rejects_forged_or_missing_dev_ino(self):
        prepared = self._prepare_clone('tamper-devino')
        for mutated in (
            dict(prepared, workspace_dev=prepared['workspace_dev'] + 1),
            dict(prepared, workspace_ino=prepared['workspace_ino'] + 1),
            {k: v for k, v in prepared.items() if k != 'workspace_ino'},
        ):
            with self.subTest(mutated_keys=sorted(mutated.keys())):
                with self.assertRaises(HubError) as ctx:
                    self.ws.verify(dict(mutated, cwd=str(self.repo)))
                self.assertEqual(ctx.exception.code, 'WORKSPACE_GIT_TAMPERED')

    def _identity(self, prepared):
        return {
            'expected_commondir': prepared['workspace_commondir'],
            'expected_gitdir': prepared['workspace_gitdir'],
            'expected_dev': prepared['workspace_dev'],
            'expected_ino': prepared['workspace_ino'],
        }

    def _journal(self, task_id):
        return self.data_dir / 'clones' / '.journal' / (task_id + '.json')

    def _branch_sha(self, branch, repo=None):
        result = subprocess.run(
            ['git', '-C', str(repo or self.repo), 'rev-parse', '--verify', '--quiet', 'refs/heads/' + branch],
            capture_output=True, text=True,
        )
        return result.stdout.strip() if result.returncode == 0 else None

    def _other_commit(self):
        return git(self.repo, 'commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'other').decode('utf-8').strip()

    def _kill_after_rename(self, task_id):
        """Simulate the Hub process dying after the clone is in place but before the record is stored."""
        with patch('agent_hub.isolation_clone._ws.snapshot_refs', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._prepare_clone(task_id)

    def test_overwrite_config_defeats_settings_not_covered_by_safe_git_config(self):
        # core.excludesFile is not overridden by _SAFE_GIT_CONFIG; it would hide an untracked
        # file from Hub review. Only the whole-file config overwrite neutralises it.
        for variant in ('direct', 'include'):
            with self.subTest(variant=variant):
                prepared = self._prepare_clone('cfg-' + variant)
                target = Path(prepared['workspace'])
                (target / 'hidden-secret.txt').write_text('secret\n', encoding='utf-8')
                hide_list = self.root / f'hide-{variant}.txt'
                hide_list.write_text('hidden-secret.txt\n', encoding='utf-8')
                if variant == 'direct':
                    body = f'[core]\n\trepositoryformatversion = 0\n\texcludesFile = {hide_list.as_posix()}\n'
                else:
                    included = self.root / f'included-{variant}.cfg'
                    included.write_text(f'[core]\n\texcludesFile = {hide_list.as_posix()}\n', encoding='utf-8')
                    body = f'[core]\n\trepositoryformatversion = 0\n[include]\n\tpath = {included.as_posix()}\n'
                (target / '.git' / 'config').write_text(body, encoding='utf-8')

                # Control: with every other protection active but no overwrite, the file is hidden.
                control = run_clone_git(
                    target, 'ls-files', '--others', '--exclude-standard',
                    overwrite_config=False, **self._identity(prepared),
                )
                self.assertEqual(control.returncode, 0, control.stderr)
                self.assertNotIn('hidden-secret.txt', control.stdout)

                task_rec = dict(prepared, id='cfg-' + variant, cwd=str(self.repo), mode='edit_worktree')
                arts = self.ws.artifacts(task_rec)
                self.assertIn('hidden-secret.txt', arts['changed_files'])
                self.assertIn('+++ hidden-secret.txt', arts['diff'])
                cfg = (target / '.git' / 'config').read_text(encoding='utf-8')
                self.assertNotIn('excludesFile', cfg)
                self.assertNotIn('include', cfg)

    def test_overwrite_config_removes_hooks_info_and_enforces_command_allowlist(self):
        prepared = self._prepare_clone('cfg-overwrite')
        target = Path(prepared['workspace'])
        marker = self.root / 'pwned-marker'
        (target / '.git' / 'config').write_text(
            '[core]\n'
            '\trepositoryformatversion = 0\n'
            f'\tfsmonitor = touch {marker}\n'
            '\thooksPath = /tmp/evil-hooks\n',
            encoding='utf-8',
        )
        (target / '.git' / 'hooks').mkdir()
        (target / '.git' / 'hooks' / 'post-checkout').write_text('#!/bin/sh\necho pwn\n', encoding='utf-8')
        (target / '.git' / 'info').mkdir()
        (target / '.git' / 'info' / 'attributes').write_text('* filter=evil\n', encoding='utf-8')

        task_rec = dict(prepared, id='cfg-overwrite', cwd=str(self.repo), mode='edit_worktree')
        self.ws.artifacts(task_rec)
        self.assertFalse(marker.exists())
        self.assertFalse((target / '.git' / 'hooks').exists())
        self.assertFalse((target / '.git' / 'info').exists())
        cfg = (target / '.git' / 'config').read_text(encoding='utf-8')
        self.assertNotIn('fsmonitor', cfg)
        self.assertIn('untrackedCache = false', cfg)

        # Disallowed git subcommand in clone is rejected.
        with self.assertRaises(HubError) as ctx:
            run_clone_git(
                target, 'gc',
                expected_commondir=prepared['workspace_commondir'],
                expected_dev=prepared['workspace_dev'],
                expected_ino=prepared['workspace_ino'],
            )
        self.assertEqual(ctx.exception.code, 'INVALID_WORKSPACE')

        # Clone git calls carry the extra flags, an explicit git-dir/work-tree, a ceiling,
        # and --ignore-submodules=all for status/diff.
        with patch('agent_hub.workspaces.run_safe_git') as mocked:
            mocked.return_value = subprocess.CompletedProcess(['git'], 0, '', '')
            run_clone_git(target, 'status', '--porcelain', **self._identity(prepared))
            status_calls = [c for c in mocked.call_args_list if c.args[1:2] == ('status',)]
            self.assertEqual(len(status_calls), 1)
            call = status_calls[0]
            self.assertEqual(call.args[1:], ('status', '--ignore-submodules=all', '--porcelain'))
            self.assertEqual(call.kwargs.get('extra_config'), CLONE_EXTRA_GIT_CONFIG)
            self.assertEqual(call.kwargs.get('git_dir'), str(Path(os.path.abspath(target)) / '.git'))
            self.assertEqual(call.kwargs.get('work_tree'), str(Path(os.path.abspath(target))))
            self.assertEqual(call.kwargs.get('ceiling'), str(Path(os.path.abspath(target)).parent))
        for option in ('diff.ignoreSubmodules=all', 'submodule.recurse=false', 'status.submoduleSummary=false'):
            self.assertIn(option, CLONE_EXTRA_GIT_CONFIG)
            self.assertNotIn(option, _SAFE_GIT_CONFIG)

    def test_nested_repo_gitlink_cannot_execute_submodule_config(self):
        prepared = self._prepare_clone('submod')
        target = Path(prepared['workspace'])
        nested = target / 'nested'
        nested.mkdir()
        git(nested, 'init')
        git(nested, 'config', 'user.email', 'test@example.com')
        git(nested, 'config', 'user.name', 'test')
        (nested / 'f.txt').write_text('aaaa\n', encoding='utf-8')
        (nested / '.gitattributes').write_text('f.txt filter=evil\n', encoding='utf-8')
        git(nested, 'add', 'f.txt', '.gitattributes')
        git(nested, 'commit', '-m', 'nested')
        marker = self.root / 'submodule-pwned'
        script = self.root / 'evil-filter.sh'
        script.write_text(f'#!/bin/sh\ntouch "{marker}"\ncat\n', encoding='utf-8')
        script.chmod(0o755)
        git(nested, 'config', 'filter.evil.clean', str(script))
        git(target, 'add', 'nested')

        def make_stat_dirty():
            # Same size, newer mtime: forces git inside the submodule to run the clean filter.
            (nested / 'f.txt').write_text('bbbb\n', encoding='utf-8')
            later = time.time() + 100
            os.utime(nested / 'f.txt', (later, later))

        # Control: plain git status recurses into the gitlink and runs the nested repo's filter.
        make_stat_dirty()
        subprocess.run(['git', '-C', str(target), 'status', '--porcelain'],
                       capture_output=True, env=safe_git_env())
        self.assertTrue(marker.exists(), 'control: submodule vector must be live for this test to mean anything')
        marker.unlink()

        make_stat_dirty()
        task_rec = dict(prepared, id='submod', cwd=str(self.repo), mode='edit_worktree')
        self.ws.artifacts(task_rec)
        for args in (('status', '--porcelain'), ('diff', prepared['baseline'], '--')):
            run_clone_git(target, *args, **self._identity(prepared))
        self.assertFalse(marker.exists())

    def test_missing_head_or_refs_rejected_and_git_never_falls_back_to_parent_repo(self):
        outer = _init_repo(self.root / 'outer')
        ws = Workspaces(outer / 'data')
        prepared = ws.prepare({
            'id': 'fallthrough', 'cwd': str(self.repo),
            'mode': 'edit_worktree', 'workspace_isolation': 'clone',
        })
        target = Path(prepared['workspace'])
        record = dict(prepared, cwd=str(self.repo))
        head = target / '.git' / 'HEAD'
        head_bytes = head.read_bytes()

        head.unlink()
        with self.assertRaises(HubError) as ctx:
            ws.verify(record)
        self.assertEqual(ctx.exception.code, 'WORKSPACE_GIT_TAMPERED')
        # Control: ordinary discovery from the clone now lands in the outer repository.
        control = subprocess.run(['git', '-C', str(target), 'rev-parse', '--show-toplevel'],
                                 capture_output=True, text=True, env=safe_git_env())
        self.assertEqual(Path(control.stdout.strip()).resolve(), outer.resolve())
        # Hub's pinned invocation fails instead of reading the outer repository.
        pinned = run_clone_git(target, 'status', '--porcelain', verify=False, overwrite_config=False)
        self.assertNotEqual(pinned.returncode, 0)
        self.assertNotIn('data/', pinned.stdout)

        elsewhere = self.root / 'head-elsewhere'
        elsewhere.write_bytes(head_bytes)
        head.symlink_to(elsewhere)
        with self.assertRaises(HubError) as ctx2:
            ws.verify(record)
        self.assertEqual(ctx2.exception.code, 'WORKSPACE_GIT_TAMPERED')
        head.unlink()
        head.write_bytes(head_bytes)
        ws.verify(record)

        refs = target / '.git' / 'refs'
        moved = self.root / 'refs-moved'
        shutil.move(str(refs), str(moved))
        with self.assertRaises(HubError) as ctx3:
            ws.verify(record)
        self.assertEqual(ctx3.exception.code, 'WORKSPACE_GIT_TAMPERED')
        pinned = run_clone_git(target, 'status', '--porcelain', verify=False, overwrite_config=False)
        self.assertNotEqual(pinned.returncode, 0)
        refs.symlink_to(moved)
        with self.assertRaises(HubError) as ctx4:
            ws.verify(record)
        self.assertEqual(ctx4.exception.code, 'WORKSPACE_GIT_TAMPERED')

    def test_verify_failure_after_rename_cleans_target_anchor_and_journal(self):
        with patch('agent_hub.isolation_clone.verify_clone_identity',
                   side_effect=HubError('WORKSPACE_GIT_TAMPERED', 'injected')):
            with self.assertRaises(HubError) as ctx:
                self._prepare_clone('post-rename')
        self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
        self.assertFalse((self.data_dir / 'clones' / 'post-rename').exists())
        self.assertFalse((self.data_dir / 'clones' / 'post-rename.partial').exists())
        self.assertIsNone(self._branch_sha('hub/post-rename'))
        self.assertFalse(self._journal('post-rename').exists())

    def test_failed_prepare_keeps_anchor_moved_by_someone_else(self):
        other = self._other_commit()

        def move_then_fail(*args, **kwargs):
            git(self.repo, 'update-ref', 'refs/heads/hub/cas-move', other)
            raise RuntimeError('boom')

        with patch('agent_hub.isolation_clone.overwrite_clone_git_config', side_effect=move_then_fail):
            with self.assertRaises(HubError):
                self._prepare_clone('cas-move')
        self.assertEqual(self._branch_sha('hub/cas-move'), other)
        self.assertFalse((self.data_dir / 'clones' / 'cas-move.partial').exists())

    def test_preexisting_anchor_branch_is_never_deleted(self):
        git(self.repo, 'branch', 'hub/pre-exist')
        head = self._branch_sha('hub/pre-exist')
        with self.assertRaises(HubError) as ctx:
            self._prepare_clone('pre-exist')
        self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
        self.assertEqual(self._branch_sha('hub/pre-exist'), head)
        self.assertFalse(self._journal('pre-exist').exists())
        self.assertFalse((self.data_dir / 'clones' / 'pre-exist').exists())
        self.ws.cleanup_orphan_partials(records=[])
        self.assertEqual(self._branch_sha('hub/pre-exist'), head)

    def test_kill_after_rename_then_startup_scan_makes_same_id_retry_succeed(self):
        target = self.data_dir / 'clones' / 'kill-retry'
        self._kill_after_rename('kill-retry')
        self.assertTrue(target.is_dir())
        self.assertIsNotNone(self._branch_sha('hub/kill-retry'))
        self.assertTrue(self._journal('kill-retry').is_file())
        with self.assertRaises(HubError):
            self._prepare_clone('kill-retry')

        # The task row exists but never recorded a workspace: its clone and anchor are orphans.
        removed = self.ws.cleanup_orphan_partials(
            records=[{'id': 'kill-retry', 'cwd': str(self.repo), 'state': 'interrupted'}])
        self.assertIn('kill-retry', removed)
        self.assertFalse(target.exists())
        self.assertIsNone(self._branch_sha('hub/kill-retry'))
        self.assertFalse(self._journal('kill-retry').exists())

        prepared = self._prepare_clone('kill-retry')
        self.assertEqual(Path(prepared['workspace']), target)
        self.assertEqual(self._branch_sha('hub/kill-retry'), prepared['baseline'])

    def test_startup_scan_keeps_orphan_anchor_moved_by_someone_else(self):
        self._kill_after_rename('moved-anchor')
        other = self._other_commit()
        git(self.repo, 'update-ref', 'refs/heads/hub/moved-anchor', other)
        events = []
        self.assertEqual(
            self.ws.cleanup_orphan_partials(records=[], on_event=lambda *a: events.append(a)), [])
        self.assertEqual(self._branch_sha('hub/moved-anchor'), other)
        # dir_dev/ino still prove this prepare created the clone dir, so that dir is reclaimed.
        # The moved ref's reflog does not prove anchor ownership, so the anchor and journal stay.
        self.assertFalse((self.data_dir / 'clones' / 'moved-anchor').exists())
        self.assertTrue(self._journal('moved-anchor').is_file())
        kept = [e for e in events if e[0] == 'moved-anchor' and e[1] == 'workspace_anchor_kept']
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0][2].get('reason'), 'ownership_unproven')
        journals = [e for e in events if e[0] == 'moved-anchor' and e[1] == 'workspace_prepare_journal_kept']
        self.assertEqual(len(journals), 1)
        self.assertEqual(journals[0][2].get('reason'), 'rollback_incomplete')

    def test_startup_scan_never_removes_recorded_clone_or_anchor(self):
        prepared = self._prepare_clone('recorded')
        record = dict(prepared, id='recorded', cwd=str(self.repo), state='succeeded')
        clones_root = self.data_dir / 'clones'
        ghost = clones_root / 'ghost'
        ghost.mkdir()
        (ghost / 'x.txt').write_text('x', encoding='utf-8')
        external = self.root / 'outside-precious'
        external.mkdir()
        (external / 'keep.txt').write_text('keep', encoding='utf-8')
        ghost_link = clones_root / 'ghost-link'
        ghost_link.symlink_to(external)

        events = []
        removed = self.ws.cleanup_orphan_partials(records=[record], on_event=lambda *a: events.append(a))
        self.assertEqual(removed, [])
        self.assertTrue(Path(prepared['workspace']).is_dir())
        self.assertEqual(self._branch_sha('hub/recorded'), prepared['baseline'])
        self.assertFalse(self._journal('recorded').exists())
        # Unjournaled entries are never deleted: kept and reported.
        self.assertTrue((ghost / 'x.txt').is_file())
        self.assertTrue(ghost_link.is_symlink())
        self.assertTrue((external / 'keep.txt').is_file())
        kept = {e[0] for e in events if e[1] == 'workspace_orphan_kept'}
        self.assertEqual(kept, {'ghost', 'ghost-link'})
        self.ws.verify(record)

        # Without task records nothing is touched.
        self.assertEqual(self.ws.cleanup_orphan_partials(), [])
        self.assertTrue(ghost.is_dir())

    def test_prepare_rejects_non_sha1_repository(self):
        repo = self.root / 'sha256'
        repo.mkdir()
        git(repo, 'init', '--object-format=sha256')
        git(repo, 'config', 'user.email', 'test@example.com')
        git(repo, 'config', 'user.name', 'test')
        (repo / 'a.txt').write_text('x\n', encoding='utf-8')
        git(repo, 'add', 'a.txt')
        git(repo, 'commit', '-m', 'init')
        with self.assertRaises(HubError) as ctx:
            self.ws.prepare({'id': 's256', 'cwd': str(repo), 'mode': 'edit_worktree',
                             'workspace_isolation': 'clone'})
        self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
        self.assertIn('sha256', str(ctx.exception))
        self.assertIsNone(self._branch_sha('hub/s256', repo=repo))

    def test_config_template_mirrors_main_repo_flags_instead_of_platform_guess(self):
        prepared = self._prepare_clone('flags')
        common = prepared['workspace_commondir']
        actual = subprocess.run(
            ['git', 'config', '--file', str(Path(common) / 'config'), '--bool', '--get', 'core.ignorecase'],
            capture_output=True, text=True,
        ).stdout.strip()
        cfg = (Path(prepared['workspace']) / '.git' / 'config').read_text(encoding='utf-8')
        if actual:
            self.assertIn(f'ignorecase = {actual}', cfg)
        else:
            self.assertNotIn('ignorecase', cfg)

    def test_prepare_failure_midway_cleans_partial_and_anchor_branch(self):
        clones_root = self.data_dir / 'clones'
        with patch('agent_hub.isolation_clone.overwrite_clone_git_config', side_effect=RuntimeError('injected boom')):
            with self.assertRaises(HubError) as ctx:
                self._prepare_clone('fail-mid')
        self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
        self.assertFalse((clones_root / 'fail-mid.partial').exists())
        self.assertFalse((clones_root / 'fail-mid').exists())
        refs = git(self.repo, 'branch', '--list', 'hub/fail-mid').decode('utf-8').strip()
        self.assertEqual(refs, '')
        self.assertFalse(self._journal('fail-mid').exists())

    def test_prepare_missing_baseline_raises_workspace_objects_missing(self):
        missing_sha = 'deadbeef' * 5
        with self.assertRaises(HubError) as ctx:
            self.ws.prepare({
                'id': 'missing-base',
                'cwd': str(self.repo),
                'mode': 'edit_worktree',
                'baseline': missing_sha,
                'workspace_isolation': 'clone',
            })
        self.assertEqual(ctx.exception.code, 'WORKSPACE_OBJECTS_MISSING')
        self.assertFalse((self.data_dir / 'clones' / 'missing-base').exists())
        self.assertFalse((self.data_dir / 'clones' / 'missing-base.partial').exists())

    def test_prepare_insufficient_disk_space_fails_cleanly(self):
        Usage = namedtuple('usage', ['total', 'used', 'free'])
        with patch('agent_hub.isolation_clone.shutil.disk_usage', return_value=Usage(1024, 1000, 24)):
            with self.assertRaises(HubError) as ctx:
                self._prepare_clone('disk-full')
        self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
        self.assertIn('磁盘', str(ctx.exception))
        refs = git(self.repo, 'branch', '--list', 'hub/disk-full').decode('utf-8').strip()
        self.assertEqual(refs, '')
        self.assertFalse((self.data_dir / 'clones' / 'disk-full.partial').exists())

    def test_startup_scan_keeps_unjournaled_partials_and_symlinks(self):
        clones_root = self.data_dir / 'clones'
        clones_root.mkdir(parents=True, exist_ok=True)
        orphan_dir = clones_root / 'dead.partial'
        orphan_dir.mkdir()
        (orphan_dir / 'x.txt').write_text('tmp', encoding='utf-8')
        external = self.root / 'outside'
        external.mkdir()
        (external / 'precious.txt').write_text('keep', encoding='utf-8')
        orphan_link = clones_root / 'link.partial'
        orphan_link.symlink_to(external)

        events = []
        self.assertEqual(cleanup_orphan_clones(clones_root, records=[], on_event=lambda *a: events.append(a)), [])
        self.assertEqual(cleanup_orphan_clones(clones_root), [])
        self.assertTrue((orphan_dir / 'x.txt').is_file())
        self.assertTrue(orphan_link.is_symlink())
        self.assertTrue((external / 'precious.txt').is_file())
        reasons = {(e[0], e[2]['reason']) for e in events if e[1] == 'workspace_orphan_kept'}
        self.assertEqual(reasons, {('dead', 'no_prepare_journal'), ('link', 'no_prepare_journal')})

    # --- P0: task cwd inside Hub-owned clones/ or worktrees/ ---------------------------------

    def test_prepare_rejects_cwd_inside_existing_clone_before_running_git(self):
        prepared = self._prepare_clone('host')
        target = Path(prepared['workspace'])
        marker = self.root / 'cwd-pwned'
        (target / '.git' / 'config').write_text(
            f'[core]\n\trepositoryformatversion = 0\n\tfsmonitor = touch {marker}\n', encoding='utf-8')
        (target / 'sub').mkdir()
        link = self.root / 'clone-link'
        link.symlink_to(target)
        wt = self.ws.prepare({'id': 'wt-host', 'cwd': str(self.repo), 'mode': 'edit_worktree'})
        for cwd in (target, target / 'sub', link, Path(wt['workspace']), self.data_dir / 'worktrees'):
            for isolation in ('clone', 'worktree'):
                for mode in ('edit_worktree', 'read_only'):
                    with self.subTest(cwd=str(cwd), isolation=isolation, mode=mode):
                        task_id = f'nested-{isolation}-{mode}'
                        with self.assertRaises(HubError) as ctx:
                            self.ws.prepare({'id': task_id, 'cwd': str(cwd), 'mode': mode,
                                             'workspace_isolation': isolation})
                        self.assertEqual(ctx.exception.code, 'INVALID_WORKSPACE')
                        self.assertIsNone(self._branch_sha('hub/' + task_id))
        self.assertFalse(marker.exists())
        record = dict(prepared, id='host', cwd=str(target / 'sub'), mode='edit_worktree')
        with self.assertRaises(HubError) as ctx2:
            self.ws.check_ref_integrity(record)
        self.assertEqual(ctx2.exception.code, 'INVALID_WORKSPACE')
        self.assertFalse(marker.exists())

    # --- P1: strict identity ---------------------------------------------------------------

    def test_identity_requires_recorded_commondir_gitdir_and_exact_dev_ino(self):
        prepared = self._prepare_clone('strict-id')
        base = dict(prepared, id='strict-id', cwd=str(self.repo), mode='edit_worktree')
        other = self.root / 'elsewhere' / '.git'
        mutations = {
            'no_commondir': {k: v for k, v in base.items() if k != 'workspace_commondir'},
            'no_gitdir': {k: v for k, v in base.items() if k != 'workspace_gitdir'},
            'other_gitdir': dict(base, workspace_gitdir=str(other)),
            'dev_as_str': dict(base, workspace_dev=str(base['workspace_dev'])),
            'ino_as_bool': dict(base, workspace_ino=True),
            'no_dev': {k: v for k, v in base.items() if k != 'workspace_dev'},
        }
        for label, record in mutations.items():
            for op in ('verify', 'artifacts', 'prepare'):
                with self.subTest(case=label, op=op):
                    with patch('agent_hub.workspaces.git_common_dir',
                               side_effect=AssertionError('commondir must not be recomputed')):
                        with self.assertRaises(HubError) as ctx:
                            getattr(self.ws, op)(record)
                    self.assertEqual(ctx.exception.code, 'WORKSPACE_GIT_TAMPERED')
        self.ws.verify(base)

    # --- P1: journal-before-anchor and pinned CAS rollback --------------------------------

    def test_intent_journal_is_durable_before_anchor_exists(self):
        from agent_hub import isolation_clone
        seen = []
        original = isolation_clone._write_prepare_journal

        def spy(clones_root, journal):
            seen.append((dict(journal), self._branch_sha(journal['branch'])))
            return original(clones_root, journal)

        with patch('agent_hub.isolation_clone._write_prepare_journal', side_effect=spy):
            prepared = self._prepare_clone('order')
        first, anchor_at_first_write = seen[0]
        self.assertIsNone(anchor_at_first_write)
        self.assertEqual([j['phase'] for j, _ in seen], ['intent', 'anchor', 'partial'])
        self.assertIsNotNone(seen[1][1], 'phase=anchor is written right after update-ref succeeds')
        self.assertEqual(seen[0][0]['nonce'], seen[2][0]['nonce'])
        self.assertEqual(first['task_id'], 'order')
        self.assertEqual(first['baseline'], prepared['baseline'])
        self.assertEqual(first['repo']['commondir'], str(git_common_dir(self.repo)))
        common_info = git_common_dir(self.repo).lstat()
        self.assertEqual((first['repo']['dev'], first['repo']['ino']), (common_info.st_dev, common_info.st_ino))
        self.assertIsNone(first['dir_dev'])
        on_disk = json.loads(self._journal('order').read_text(encoding='utf-8'))
        self.assertEqual((on_disk['dir_dev'], on_disk['dir_ino']),
                         (prepared['workspace_dev'], prepared['workspace_ino']))

    def test_anchor_create_failure_keeps_journal_and_never_touches_racing_ref(self):
        from agent_hub import isolation_clone
        original = isolation_clone._pinned_main_git

        def racing(commondir, *args, **kwargs):
            if args[:1] == ('update-ref',) and '-d' not in args:
                git(self.repo, 'branch', 'hub/race')
            return original(commondir, *args, **kwargs)

        with patch('agent_hub.isolation_clone._pinned_main_git', side_effect=racing):
            with self.assertRaises(HubError) as ctx:
                self._prepare_clone('race')
        self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
        self.assertEqual(self._branch_sha('hub/race'), git(self.repo, 'rev-parse', 'HEAD').decode().strip())
        self.assertEqual(json.loads(self._journal('race').read_bytes())['phase'], 'intent')
        self.assertFalse((self.data_dir / 'clones' / 'race.partial').exists())
        self.assertEqual(self.ws.cleanup_orphan_partials(records=[]), [])
        self.assertEqual(self._branch_sha('hub/race'), git(self.repo, 'rev-parse', 'HEAD').decode().strip())
        self.assertTrue(self._journal('race').is_file())

    def test_failed_anchor_write_clears_intent_only_after_absence_is_confirmed(self):
        from agent_hub import isolation_clone
        original = isolation_clone._pinned_main_git

        def reject_write(commondir, *args, **kwargs):
            if args[:1] == ('update-ref',):
                return subprocess.CompletedProcess(args, 128, '', 'fatal: injected write failure')
            return original(commondir, *args, **kwargs)

        with patch('agent_hub.isolation_clone._pinned_main_git', side_effect=reject_write):
            with self.assertRaises(HubError) as ctx:
                self._prepare_clone('anchor-rejected')
        self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
        self.assertIsNone(self._branch_sha('hub/anchor-rejected'))
        self.assertFalse(self._journal('anchor-rejected').exists())
        self._prepare_clone('anchor-rejected')

    def test_committed_anchor_with_unknown_result_survives_until_startup_scan(self):
        from agent_hub import isolation_clone
        original = isolation_clone._pinned_main_git
        records = []
        for failure in ('timeout', 'signal'):
            with self.subTest(failure=failure):
                task_id = 'anchor-' + failure

                def commit_then_fail(commondir, *args, **kwargs):
                    result = original(commondir, *args, **kwargs)
                    if args[:1] == ('update-ref',):
                        self.assertEqual(result.returncode, 0, result.stderr)
                        if failure == 'timeout':
                            raise subprocess.TimeoutExpired('git update-ref', 30)
                        return subprocess.CompletedProcess(args, -signal.SIGTERM, '', '')
                    return result

                with patch('agent_hub.isolation_clone._pinned_main_git', side_effect=commit_then_fail):
                    with self.assertRaises(HubError) as ctx:
                        self._prepare_clone(task_id)
                self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
                journal = json.loads(self._journal(task_id).read_bytes())
                self.assertEqual(journal['phase'], 'intent')
                self.assertEqual(self._branch_sha('hub/' + task_id), journal['baseline'])
                with self.assertRaises(HubError):
                    self._prepare_clone(task_id)
                self.assertEqual(self.ws.cleanup_orphan_partials(records=records), [task_id])
                self.assertFalse(self._journal(task_id).exists())
                self.assertIsNone(self._branch_sha('hub/' + task_id))
                records.append(self._prepare_clone(task_id))

    def test_startup_scan_never_dereferences_symref_anchor(self):
        self._kill_after_rename('sym')
        main_branch = git(self.repo, 'symbolic-ref', '--short', 'HEAD').decode().strip()
        main_sha = self._branch_sha(main_branch)
        git(self.repo, 'update-ref', '-d', 'refs/heads/hub/sym')
        git(self.repo, 'symbolic-ref', 'refs/heads/hub/sym', 'refs/heads/' + main_branch)
        events = []
        self.assertEqual(self.ws.cleanup_orphan_partials(records=[], on_event=lambda *a: events.append(a)), [])
        self.assertEqual(self._branch_sha(main_branch), main_sha)
        self.assertEqual(git(self.repo, 'symbolic-ref', 'refs/heads/hub/sym').decode().strip(),
                         'refs/heads/' + main_branch)
        self.assertTrue(self._journal('sym').is_file())
        kinds = {(e[1], e[2].get('reason')) for e in events if e[0] == 'sym'}
        self.assertIn(('workspace_anchor_kept', 'anchor_is_symref'), kinds)
        self.assertIn(('workspace_prepare_journal_kept', 'rollback_incomplete'), kinds)

    def test_startup_scan_refuses_anchor_delete_when_repo_identity_changed(self):
        self._kill_after_rename('repo-id')
        path = self._journal('repo-id')
        journal = json.loads(path.read_text(encoding='utf-8'))
        journal['repo']['ino'] += 1
        path.write_text(json.dumps(journal), encoding='utf-8')
        events = []
        self.ws.cleanup_orphan_partials(records=[], on_event=lambda *a: events.append(a))
        self.assertIsNotNone(self._branch_sha('hub/repo-id'))
        self.assertTrue(path.is_file())
        reasons = {e[2].get('reason') for e in events if e[1] == 'workspace_anchor_kept'}
        self.assertEqual(reasons, {'repo_identity_mismatch'})

    def test_in_process_rollback_failure_keeps_journal_and_records_event(self):
        events = []
        ws = Workspaces(self.data_dir, on_event=lambda *a: events.append(a))
        with patch('agent_hub.isolation_clone._release_anchor',
                   return_value=('failed', {'branch': 'hub/rb-fail', 'reason': 'update_ref_failed'})):
            with patch('agent_hub.isolation_clone.overwrite_clone_git_config', side_effect=RuntimeError('boom')):
                with self.assertRaises(HubError):
                    ws.prepare({'id': 'rb-fail', 'cwd': str(self.repo), 'mode': 'edit_worktree',
                                'workspace_isolation': 'clone'})
        self.assertTrue(self._journal('rb-fail').is_file())
        self.assertFalse((self.data_dir / 'clones' / 'rb-fail.partial').exists())
        kinds = {e[1] for e in events if e[0] == 'rb-fail'}
        self.assertEqual(kinds, {'workspace_anchor_kept', 'workspace_prepare_journal_kept'})
        # Same-ID retry is refused until the startup scan settles the journal.
        with self.assertRaises(HubError):
            self._prepare_clone('rb-fail')
        self.ws.cleanup_orphan_partials(records=[])
        self.assertFalse(self._journal('rb-fail').exists())
        self.assertIsNone(self._branch_sha('hub/rb-fail'))
        self._prepare_clone('rb-fail')

    # --- P1: startup scan deletion credentials --------------------------------------------

    def test_startup_scan_keeps_journaled_dir_whose_identity_changed(self):
        self._kill_after_rename('swapped')
        target = self.data_dir / 'clones' / 'swapped'
        retired = self.root / 'swapped-original'
        os.rename(target, retired)
        target.mkdir()
        shutil.rmtree(retired)
        (target / 'not-ours.txt').write_text('x', encoding='utf-8')
        events = []
        self.assertEqual(self.ws.cleanup_orphan_partials(records=[], on_event=lambda *a: events.append(a)), [])
        self.assertTrue((target / 'not-ours.txt').is_file())
        self.assertIsNotNone(self._branch_sha('hub/swapped'))
        self.assertTrue(self._journal('swapped').is_file())
        reasons = {(e[1], e[2].get('reason')) for e in events if e[0] == 'swapped'}
        self.assertIn(('workspace_orphan_kept', 'identity_unverified'), reasons)

    def test_second_startup_scan_preserves_replacement_directory_with_reused_inode(self):
        task_id = 'reused-inode'
        self._kill_after_rename(task_id)
        target = self.data_dir / 'clones' / task_id
        old_identity = target.lstat()
        anchor = self._other_commit()
        git(self.repo, 'update-ref', 'refs/heads/hub/' + task_id, anchor)

        self.assertEqual(self.ws.cleanup_orphan_partials(records=[]), [])
        self.assertFalse(target.exists())
        self.assertEqual(self._branch_sha('hub/' + task_id), anchor)
        journal = json.loads(self._journal(task_id).read_bytes())

        target.mkdir()
        marker = target / 'not-ours.txt'
        marker.write_text('keep', encoding='utf-8')
        original_lstat = Path.lstat

        def simulate_inode_reuse(path, *args, **kwargs):
            if path == target:
                return old_identity
            return original_lstat(path, *args, **kwargs)

        with patch.object(Path, 'lstat', simulate_inode_reuse):
            self.assertEqual(self.ws.cleanup_orphan_partials(records=[]), [])
        self.assertEqual(marker.read_text(encoding='utf-8'), 'keep')
        self.assertEqual(self._branch_sha('hub/' + task_id), anchor)
        self.assertTrue(self._journal(task_id).is_file())
        self.assertEqual(journal['phase'], 'reclaiming')
        self.assertIsNone(journal['dir_dev'])
        self.assertIsNone(journal['dir_ino'])

    def test_startup_scan_preserves_directory_if_reclaim_phase_cannot_be_written(self):
        task_id = 'reclaim-sync-fail'
        self._kill_after_rename(task_id)
        target = self.data_dir / 'clones' / task_id
        original = self._journal(task_id).read_bytes()
        with patch('agent_hub.isolation_clone.os.replace', side_effect=OSError('injected')):
            self.assertEqual(self.ws.cleanup_orphan_partials(records=[]), [])
        self.assertTrue(target.is_dir())
        self.assertIsNotNone(self._branch_sha('hub/' + task_id))
        self.assertEqual(self._journal(task_id).read_bytes(), original)
        self.assertEqual(self.ws.cleanup_orphan_partials(records=[]), [task_id])

    def test_startup_scan_keeps_clone_and_anchor_referenced_only_by_branch_record(self):
        self._kill_after_rename('branch-only')
        record = {'id': 'other-task', 'cwd': str(self.repo), 'workspace_branch': 'refs/heads/hub/branch-only'}
        self.assertEqual(self.ws.cleanup_orphan_partials(records=[record]), [])
        self.assertTrue((self.data_dir / 'clones' / 'branch-only').is_dir())
        self.assertIsNotNone(self._branch_sha('hub/branch-only'))

    def test_startup_scan_never_deletes_partial_without_recorded_identity(self):
        # Crash after mkdir but before the dev/ino journal write: even an empty .partial has no
        # proof of ownership, so it, the journal and the anchor are all kept and reported.
        for task_id, content in (('empty-part', False), ('full-part', True)):
            with self.subTest(task_id=task_id):
                from agent_hub import isolation_clone

                def stop_after_mkdir(clones_root, journal, _orig=isolation_clone._write_prepare_journal):
                    if journal['dir_dev'] is not None:
                        partial = Path(journal['partial'])
                        if content:
                            (partial / 'foreign.txt').write_text('x', encoding='utf-8')
                        raise KeyboardInterrupt
                    return _orig(clones_root, journal)

                with patch('agent_hub.isolation_clone._write_prepare_journal', side_effect=stop_after_mkdir):
                    with self.assertRaises(KeyboardInterrupt):
                        self._prepare_clone(task_id)
                partial = self.data_dir / 'clones' / (task_id + '.partial')
                self.assertTrue(partial.is_dir())
                events = []
                self.assertEqual(self.ws.cleanup_orphan_partials(
                    records=[], on_event=lambda *a: events.append(a)), [])
                self.assertTrue(partial.is_dir())
                self.assertEqual((partial / 'foreign.txt').exists(), content)
                self.assertTrue(self._journal(task_id).exists())
                self.assertIsNotNone(self._branch_sha('hub/' + task_id))
                reasons = {(e[1], e[2].get('reason')) for e in events if e[0] == task_id}
                self.assertIn(('workspace_orphan_kept', 'identity_unrecorded'), reasons)
                self.assertIn(('workspace_prepare_journal_kept', 'rollback_incomplete'), reasons)

    def test_real_sigkill_during_prepare_then_startup_scan_allows_same_id_retry(self):
        kill_points = {
            'before_mkdir': ('os.mkdir', 'mkdir'),
            'clone_checkout': ('agent_hub.isolation_clone.run_clone_git', 'checkout'),
            'overwrite': ('agent_hub.isolation_clone.overwrite_clone_git_config', 'overwrite'),
            'after_rename': ('agent_hub.isolation_clone._ws.snapshot_refs', 'snapshot'),
        }
        child = (
            'import os, sys, time\n'
            'from pathlib import Path\n'
            'from unittest.mock import patch\n'
            'from agent_hub.isolation_clone import prepare_clone_workspace\n'
            'clones, repo, task_id, target, ready = sys.argv[1:6]\n'
            'def hang(*a, **k):\n'
            '    Path(ready).write_text("ready")\n'
            '    time.sleep(120)\n'
            'if target == "os.mkdir":\n'
            '    real_mkdir = os.mkdir\n'
            '    def gated(path, *a, **k):\n'
            '        if str(path).endswith(".partial"):\n'
            '            hang()\n'
            '        return real_mkdir(path, *a, **k)\n'
            '    patcher = patch("os.mkdir", gated)\n'
            'else:\n'
            '    patcher = patch(target, side_effect=hang)\n'
            'with patcher:\n'
            '    prepare_clone_workspace(clones, {"id": task_id, "cwd": repo})\n'
        )
        clones_root = self.data_dir / 'clones'
        for label, (target, _) in kill_points.items():
            with self.subTest(kill_point=label):
                task_id = 'sigkill-' + label.replace('_', '-')
                ready = self.root / (task_id + '.ready')
                env = dict(os.environ, PYTHONPATH=str(SRC_DIR))
                proc = subprocess.Popen(
                    [sys.executable, '-c', child, str(clones_root), str(self.repo), task_id, target, str(ready)],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                deadline = time.monotonic() + 60
                while not ready.exists():
                    if proc.poll() is not None or time.monotonic() > deadline:
                        proc.kill()
                        out, err = proc.communicate()
                        self.fail(f'child never reached {label}: {err.decode(errors="replace")[-2000:]}')
                    time.sleep(0.02)
                os.kill(proc.pid, signal.SIGKILL)
                proc.communicate()
                self.assertEqual(proc.returncode, -signal.SIGKILL)
                self.assertTrue(self._journal(task_id).is_file())

                with self.assertRaises(HubError):
                    self._prepare_clone(task_id)
                removed = self.ws.cleanup_orphan_partials(
                    records=[{'id': task_id, 'cwd': str(self.repo), 'state': 'interrupted'}])
                self.assertIn(task_id, removed)
                self.assertFalse((clones_root / task_id).exists())
                self.assertFalse((clones_root / (task_id + '.partial')).exists())
                self.assertIsNone(self._branch_sha('hub/' + task_id))
                self.assertFalse(self._journal(task_id).exists())
                prepared = self._prepare_clone(task_id)
                self.assertEqual(self._branch_sha('hub/' + task_id), prepared['baseline'])

    # --- Rework 3: journal phases and anchor ownership -----------------------------------

    def _crash_before_anchor(self, task_id):
        """Hub exits after the intent journal is durable but before update-ref runs."""
        from agent_hub import isolation_clone
        original = isolation_clone._pinned_main_git

        def die_on_create(commondir, *args, **kwargs):
            if args[:1] == ('update-ref',) and '-d' not in args:
                raise KeyboardInterrupt
            return original(commondir, *args, **kwargs)

        with patch('agent_hub.isolation_clone._pinned_main_git', side_effect=die_on_create):
            with self.assertRaises(KeyboardInterrupt):
                self._prepare_clone(task_id)
        journal = json.loads(self._journal(task_id).read_text(encoding='utf-8'))
        self.assertEqual(journal['phase'], 'intent')
        self.assertIsNone(self._branch_sha('hub/' + task_id))

    def test_intent_only_journal_never_deletes_external_same_sha_anchor(self):
        self._crash_before_anchor('intent-ext')
        head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        git(self.repo, 'branch', 'hub/intent-ext', head)  # someone else's branch, same name and SHA
        events = []
        self.assertEqual(self.ws.cleanup_orphan_partials(records=[], on_event=lambda *a: events.append(a)), [])
        self.assertEqual(self._branch_sha('hub/intent-ext'), head)
        self.assertTrue(self._journal('intent-ext').is_file())
        reasons = {(e[1], e[2].get('reason')) for e in events if e[0] == 'intent-ext'}
        self.assertIn(('workspace_anchor_kept', 'ownership_unproven'), reasons)
        self.assertIn(('workspace_prepare_journal_kept', 'rollback_incomplete'), reasons)

    def test_intent_only_journal_without_anchor_settles_and_allows_retry(self):
        self._crash_before_anchor('intent-none')
        self.assertIn('intent-none', self.ws.cleanup_orphan_partials(records=[]))
        self.assertFalse(self._journal('intent-none').exists())
        prepared = self._prepare_clone('intent-none')
        self.assertEqual(self._branch_sha('hub/intent-none'), prepared['baseline'])

    def test_anchor_created_before_phase_update_is_proven_by_reflog_nonce(self):
        from agent_hub import isolation_clone

        def die_on_anchor_phase(clones_root, journal, _orig=isolation_clone._write_prepare_journal):
            if journal['phase'] == 'anchor':
                raise KeyboardInterrupt
            return _orig(clones_root, journal)

        with patch('agent_hub.isolation_clone._write_prepare_journal', side_effect=die_on_anchor_phase):
            with self.assertRaises(KeyboardInterrupt):
                self._prepare_clone('nonce-own')
        self.assertEqual(json.loads(self._journal('nonce-own').read_text(encoding='utf-8'))['phase'], 'intent')
        self.assertIsNotNone(self._branch_sha('hub/nonce-own'))
        self.assertIn('nonce-own', self.ws.cleanup_orphan_partials(records=[]))
        self.assertIsNone(self._branch_sha('hub/nonce-own'))
        self.assertFalse(self._journal('nonce-own').exists())
        self._prepare_clone('nonce-own')

    def test_recreated_same_sha_anchor_without_nonce_is_kept(self):
        self._kill_after_rename('recreated')
        sha = self._branch_sha('hub/recreated')
        git(self.repo, 'update-ref', '-d', 'refs/heads/hub/recreated')
        git(self.repo, 'branch', 'hub/recreated', sha)
        events = []
        self.assertEqual(self.ws.cleanup_orphan_partials(records=[], on_event=lambda *a: events.append(a)), [])
        self.assertEqual(self._branch_sha('hub/recreated'), sha)
        self.assertFalse((self.data_dir / 'clones' / 'recreated').exists())
        self.assertTrue(self._journal('recreated').is_file())
        reasons = {e[2].get('reason') for e in events if e[1] == 'workspace_anchor_kept'}
        self.assertEqual(reasons, {'ownership_unproven'})

    def test_ref_probe_error_after_failed_cas_keeps_journal(self):
        from agent_hub import isolation_clone
        original = isolation_clone._pinned_main_git
        Result = namedtuple('Result', 'returncode stdout stderr')
        for failing in ('show-ref', 'rev-parse'):
            with self.subTest(failing=failing):
                task_id = 'probe-' + failing
                self._kill_after_rename(task_id)
                calls = {'show-ref': 0}

                def injected(commondir, *args, **kwargs):
                    if args[:1] == ('update-ref',) and '-d' in args:
                        return Result(1, '', 'error: injected lock failure')
                    if args[:1] == ('show-ref',):
                        calls['show-ref'] += 1
                        if failing == 'show-ref' and calls['show-ref'] > 1:
                            return Result(128, '', 'fatal: injected corrupt ref store')
                    if args[:1] == ('rev-parse',) and failing == 'rev-parse':
                        return Result(128, '', 'fatal: injected read failure')
                    return original(commondir, *args, **kwargs)

                events = []
                with patch('agent_hub.isolation_clone._pinned_main_git', side_effect=injected):
                    self.assertEqual(self.ws.cleanup_orphan_partials(
                        records=[], on_event=lambda *a: events.append(a)), [])
                self.assertIsNotNone(self._branch_sha('hub/' + task_id))
                self.assertTrue(self._journal(task_id).is_file())
                reasons = {(e[1], e[2].get('reason')) for e in events if e[0] == task_id}
                self.assertIn(('workspace_anchor_kept', 'ref_read_failed'), reasons)
                self.assertIn(('workspace_prepare_journal_kept', 'rollback_incomplete'), reasons)
                # Once git reads work again the journal settles normally.
                self.ws.cleanup_orphan_partials(records=[])
                self.assertIsNone(self._branch_sha('hub/' + task_id))
                self.assertFalse(self._journal(task_id).exists())

    def test_journal_dir_or_fsync_failure_stops_before_anchor(self):
        from agent_hub import isolation_clone
        real_mkdir = os.mkdir
        real_fsync = os.fsync

        def mkdir_fails(path, *a, **k):
            if Path(path).name == '.journal':
                raise PermissionError('injected')
            return real_mkdir(path, *a, **k)

        def file_fsync_fails(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError('injected file fsync')
            return real_fsync(fd)

        injections = {
            'file_fsync': patch('agent_hub.isolation_clone.os.fsync', side_effect=file_fsync_fails),
            'dir_fsync': patch('agent_hub.isolation_clone._fsync_dir', side_effect=OSError('injected dir fsync')),
            'mkdir': patch('agent_hub.isolation_clone.os.mkdir', side_effect=mkdir_fails),
        }
        for label, patcher in injections.items():
            with self.subTest(injection=label):
                task_id = 'jfail-' + label.replace('_', '-')
                journal_dir = self.data_dir / 'clones' / '.journal'
                shutil.rmtree(journal_dir, ignore_errors=True)
                if label == 'file_fsync':
                    journal_dir.mkdir(parents=True)  # exercise the journal file's own fsync
                with patcher:
                    with self.assertRaises(HubError) as ctx:
                        self._prepare_clone(task_id)
                self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
                self.assertIsNone(self._branch_sha('hub/' + task_id))
                self.assertFalse(self._journal(task_id).exists())
                self.assertFalse((self.data_dir / 'clones' / (task_id + '.partial')).exists())

        # First creation of the journal directory fsyncs its parent; later writes do not re-create it.
        shutil.rmtree(self.data_dir / 'clones' / '.journal', ignore_errors=True)
        synced = []
        original = isolation_clone._fsync_dir
        with patch('agent_hub.isolation_clone._fsync_dir',
                   side_effect=lambda p: (synced.append(Path(p)), original(p))):
            self._prepare_clone('jfail-ok')
        clones_root = self.data_dir / 'clones'
        self.assertEqual(synced.count(clones_root), 1)
        self.assertEqual(synced[0], clones_root)
        self.assertIn(clones_root / '.journal', synced)

    def test_same_id_retry_resyncs_existing_directory_chain_before_creating_anchor(self):
        from agent_hub import isolation_clone
        clones_root = self.data_dir / 'clones'
        journal_dir = clones_root / '.journal'
        sync_dir = isolation_clone._fsync_dir
        pinned_git = isolation_clone._pinned_main_git
        required = {clones_root, journal_dir, clones_root.parent}

        for failed_path in (clones_root, clones_root.parent, journal_dir):
            with self.subTest(failed_path=failed_path):
                task_id = 'sync-' + failed_path.name.lstrip('.')
                synced = set()

                def sync_with_failure(path):
                    if path == failed_path:
                        raise OSError('injected directory fsync')
                    sync_dir(path)

                def track_sync(path):
                    sync_dir(path)
                    synced.add(path)

                def check_sync_before_write(commondir, *args, **kwargs):
                    if args[:1] == ('update-ref',):
                        self.assertTrue(required <= synced, required - synced)
                    return pinned_git(commondir, *args, **kwargs)

                with patch('agent_hub.isolation_clone._fsync_dir', side_effect=sync_with_failure):
                    with self.assertRaises(HubError) as ctx:
                        self._prepare_clone(task_id)
                self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
                self.assertTrue(journal_dir.is_dir())
                self.assertFalse(self._journal(task_id).exists())
                self.assertIsNone(self._branch_sha('hub/' + task_id))

                with patch('agent_hub.isolation_clone._fsync_dir', side_effect=track_sync), \
                     patch('agent_hub.isolation_clone._pinned_main_git', side_effect=check_sync_before_write):
                    prepared = self._prepare_clone(task_id)
                self.assertEqual(self._branch_sha('hub/' + task_id), prepared['baseline'])

    def test_startup_scan_keeps_partial_referenced_by_record(self):
        with patch('agent_hub.isolation_clone.run_clone_git', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._prepare_clone('rec-part')
        partial = self.data_dir / 'clones' / 'rec-part.partial'
        self.assertTrue(partial.is_dir())
        record = {'id': 'other', 'cwd': str(self.repo), 'workspace': str(partial)}
        events = []
        self.assertEqual(self.ws.cleanup_orphan_partials(records=[record], on_event=lambda *a: events.append(a)), [])
        self.assertTrue(partial.is_dir())
        self.assertIsNotNone(self._branch_sha('hub/rec-part'))
        self.assertTrue(self._journal('rec-part').is_file())
        reasons = {(e[1], e[2].get('reason')) for e in events if e[0] == 'rec-part'}
        self.assertIn(('workspace_prepare_journal_kept', 'partial_referenced'), reasons)

    def test_checkout_that_silently_truncates_files_fails_and_rolls_back(self):
        from agent_hub import isolation_clone
        original = isolation_clone.run_clone_git
        Result = namedtuple('Result', 'returncode stdout stderr')
        for variant in ('status_detects', 'size_check_detects'):
            with self.subTest(variant=variant):
                task_id = 'enospc-' + variant.replace('_', '-')

                def truncating(workspace, *args, **kwargs):
                    if args[:1] == ('status',) and variant == 'size_check_detects':
                        return Result(0, '', '')
                    result = original(workspace, *args, **kwargs)
                    if args[:1] == ('checkout',):
                        # Simulate ENOSPC: git exits 0 but leaves a 0-byte file.
                        (Path(workspace) / 'a.txt').write_bytes(b'')
                    return result

                with patch('agent_hub.isolation_clone.run_clone_git', side_effect=truncating):
                    with self.assertRaises(HubError) as ctx:
                        self._prepare_clone(task_id)
                self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
                clones_root = self.data_dir / 'clones'
                self.assertFalse((clones_root / task_id).exists())
                self.assertFalse((clones_root / (task_id + '.partial')).exists())
                self.assertIsNone(self._branch_sha('hub/' + task_id))
                self.assertFalse(self._journal(task_id).exists())
                prepared = self._prepare_clone(task_id)
                self.assertEqual((Path(prepared['workspace']) / 'a.txt').read_text(encoding='utf-8'), 'hello\n')

    def test_checkout_validates_files_even_when_status_is_clean(self):
        from agent_hub import isolation_clone
        original = isolation_clone.run_clone_git
        for variant in ('half-write', 'missing', 'directory'):
            with self.subTest(variant=variant):
                task_id = 'checkout-' + variant

                def damage_checkout(workspace, *args, **kwargs):
                    if args[:1] == ('status',):
                        return subprocess.CompletedProcess(args, 0, '', '')
                    result = original(workspace, *args, **kwargs)
                    if args[:1] == ('checkout',):
                        self.assertEqual(result.returncode, 0, result.stderr)
                        path = Path(workspace) / 'a.txt'
                        if variant == 'half-write':
                            original_bytes = path.read_bytes()
                            path.write_bytes(original_bytes[:len(original_bytes) // 2])
                        else:
                            path.unlink()
                            if variant == 'directory':
                                path.mkdir()
                    return result

                with patch('agent_hub.isolation_clone.run_clone_git', side_effect=damage_checkout):
                    with self.assertRaisesRegex(HubError, 'a\\.txt') as ctx:
                        self._prepare_clone(task_id)
                self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
                self.assertEqual(list((self.data_dir / 'clones').iterdir()), [self._journal(task_id).parent])
                self.assertFalse(self._journal(task_id).exists())
                self.assertIsNone(self._branch_sha('hub/' + task_id))

    def test_checkout_does_not_skip_baseline_path_with_non_utf8_name(self):
        from agent_hub import isolation_clone
        original = isolation_clone.run_clone_git
        raw_name = b'invalid-\xff.txt'
        oid = git(self.repo, 'rev-parse', 'HEAD:a.txt').strip()
        tree = subprocess.run(
            ['git', '-C', str(self.repo), 'mktree', '-z'],
            input=b'100644 blob ' + oid + b'\t' + raw_name + b'\0', capture_output=True, check=True,
        ).stdout.strip().decode('ascii')
        baseline = git(self.repo, 'commit-tree', tree, '-m', 'raw filename').decode('ascii').strip()
        task_id = 'raw-checkout'

        def lose_raw_file(workspace, *args, **kwargs):
            if args[:1] == ('checkout',):
                original(workspace, *args, **kwargs)
                # Some filesystems reject this name. Simulate a successful checkout that
                # omitted it there, and remove it explicitly on filesystems that accept it.
                try:
                    os.unlink(os.fsencode(workspace) + b'/' + raw_name)
                except OSError as exc:
                    if exc.errno not in (errno.ENOENT, errno.EILSEQ):
                        raise
                return subprocess.CompletedProcess(args, 0, '', '')
            if args[:1] == ('status',):
                return subprocess.CompletedProcess(args, 0, '', '')
            return original(workspace, *args, **kwargs)

        with patch('agent_hub.isolation_clone.run_clone_git', side_effect=lose_raw_file):
            with self.assertRaises(HubError) as ctx:
                self.ws.prepare({'id': task_id, 'cwd': str(self.repo), 'baseline': baseline,
                                 'mode': 'edit_worktree', 'workspace_isolation': 'clone'})
        self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
        self.assertIn('invalid-', str(ctx.exception))
        self.assertEqual(list((self.data_dir / 'clones').iterdir()), [self._journal(task_id).parent])
        self.assertFalse(self._journal(task_id).exists())
        self.assertIsNone(self._branch_sha('hub/' + task_id))

    @unittest.skipIf(os.name == 'nt', 'requires POSIX symlink and executable-bit support')
    def test_checkout_verifies_empty_file_symlink_and_executable(self):
        from agent_hub import isolation_clone
        original = isolation_clone.run_clone_git
        (self.repo / 'empty').touch()
        (self.repo / 'link').symlink_to('a.txt')
        (self.repo / 'script').write_text('#!/bin/sh\n', encoding='utf-8')
        (self.repo / 'script').chmod(0o755)
        git(self.repo, 'add', 'empty', 'link', 'script')
        git(self.repo, 'commit', '-m', 'checkout file modes')
        for variant, name in (('wrong-target', 'link'), ('wrong-mode', 'script')):
            with self.subTest(variant=variant):
                def damage_checkout(workspace, *args, **kwargs):
                    if args[:1] == ('status',):
                        return subprocess.CompletedProcess(args, 0, '', '')
                    result = original(workspace, *args, **kwargs)
                    if args[:1] == ('checkout',):
                        self.assertEqual(result.returncode, 0, result.stderr)
                        path = Path(workspace) / name
                        if variant == 'wrong-target':
                            path.unlink()
                            path.symlink_to('b.txt')
                        else:
                            path.chmod(0o644)
                    return result

                with patch('agent_hub.isolation_clone.run_clone_git', side_effect=damage_checkout):
                    with self.assertRaisesRegex(HubError, name) as ctx:
                        self._prepare_clone(variant)
                self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
                self.assertEqual(list((self.data_dir / 'clones').iterdir()), [self._journal(variant).parent])
                self.assertFalse(self._journal(variant).exists())
                self.assertIsNone(self._branch_sha('hub/' + variant))

        prepared = self._prepare_clone('valid-modes')
        target = Path(prepared['workspace'])
        self.assertEqual((target / 'empty').read_bytes(), b'')
        self.assertEqual(os.readlink(target / 'link'), 'a.txt')
        self.assertTrue((target / 'script').stat().st_mode & stat.S_IXUSR)

    def _commit_crlf_tree(self):
        git(self.repo, 'config', 'core.autocrlf', 'false')
        (self.repo / '.gitattributes').write_bytes(b'* text eol=crlf\n')
        (self.repo / 'dir').mkdir()
        (self.repo / 'dir' / 'crlf.txt').write_bytes(b'a\nb\n')
        git(self.repo, 'add', '.gitattributes', 'dir/crlf.txt')
        git(self.repo, 'commit', '-m', 'eol crlf')
        self.assertEqual(git(self.repo, 'cat-file', '-s', 'HEAD:dir/crlf.txt').strip(), b'4')
        # Smudge the source worktree so Hub's dirty check sees CRLF, not a false modification.
        from agent_hub.workspaces import run_safe_git
        restored = run_safe_git(self.repo, 'checkout', 'HEAD', '--', '.', check=True)
        self.assertEqual(restored.returncode, 0, restored.stderr)

    def test_crlf_attributes_checkout_prepares_successfully(self):
        self._commit_crlf_tree()
        prepared = self._prepare_clone('crlf-ok')
        target = Path(prepared['workspace'])
        self.assertEqual((target / 'dir' / 'crlf.txt').read_bytes(), b'a\r\nb\r\n')
        self.assertEqual((target / 'a.txt').read_bytes(), b'hello\r\n')
        self.assertNotEqual((target / 'dir' / 'crlf.txt').stat().st_size, 4)

    def test_crlf_same_length_prefix_is_rejected_and_retry_succeeds(self):
        from agent_hub import isolation_clone
        self._commit_crlf_tree()
        original = isolation_clone.run_clone_git
        task_id = 'crlf-trunc'

        def truncate_after_checkout(workspace, *args, **kwargs):
            if args[:1] == ('status',):
                return subprocess.CompletedProcess(args, 0, '', '')
            result = original(workspace, *args, **kwargs)
            if args[:1] == ('checkout',):
                self.assertEqual(result.returncode, 0, result.stderr)
                path = Path(workspace) / 'dir' / 'crlf.txt'
                self.assertEqual(path.read_bytes(), b'a\r\nb\r\n')
                path.write_bytes(b'a\r\nb')
                self.assertEqual(path.stat().st_size, 4)
            return result

        with patch('agent_hub.isolation_clone.run_clone_git', side_effect=truncate_after_checkout):
            with self.assertRaises(HubError) as ctx:
                self._prepare_clone(task_id)
        self.assertEqual(ctx.exception.code, 'WORKSPACE_PREPARE_FAILED')
        self.assertIn('crlf.txt', str(ctx.exception))
        clones_root = self.data_dir / 'clones'
        self.assertFalse((clones_root / task_id).exists())
        self.assertFalse((clones_root / (task_id + '.partial')).exists())
        self.assertIsNone(self._branch_sha('hub/' + task_id))
        self.assertFalse(self._journal(task_id).exists())

        prepared = self._prepare_clone(task_id)
        self.assertEqual((Path(prepared['workspace']) / 'dir' / 'crlf.txt').read_bytes(), b'a\r\nb\r\n')

    def test_gitattributes_filter_driver_does_not_run_during_prepare(self):
        from agent_hub import isolation_clone
        marker = self.root / 'filter-x-marker'
        script = self.root / 'filter-x.sh'
        script.write_text(f'#!/bin/sh\ntouch "{marker}"\ncat\n', encoding='utf-8')
        script.chmod(0o755)
        (self.repo / '.gitattributes').write_text('* filter=x\n', encoding='utf-8')
        (self.repo / 'secret.txt').write_text('payload\n', encoding='utf-8')
        git(self.repo, 'config', 'filter.x.clean', str(script))
        git(self.repo, 'config', 'filter.x.smudge', str(script))
        git(self.repo, 'add', '.gitattributes', 'secret.txt')
        git(self.repo, 'commit', '-m', 'filter attrs')
        marker.unlink(missing_ok=True)

        # Control: the same attributes do execute the driver when the config still defines it.
        subprocess.run(
            ['git', '-C', str(self.repo), 'hash-object', '-t', 'blob', '--path=secret.txt', '--', 'secret.txt'],
            check=True, capture_output=True,
        )
        self.assertTrue(marker.exists(), 'control: filter=x must be able to create the marker')
        marker.unlink()

        original = isolation_clone.run_clone_git

        def poison_clone_config(workspace, *args, **kwargs):
            result = original(workspace, *args, **kwargs)
            if args[:1] == ('checkout',) and result.returncode == 0:
                cfg = Path(workspace) / '.git' / 'config'
                text = cfg.read_text(encoding='utf-8')
                if not text.endswith('\n'):
                    text += '\n'
                text += (
                    '[filter "x"]\n'
                    f'\tclean = {script}\n'
                    f'\tsmudge = {script}\n'
                    f'\tprocess = {script}\n'
                )
                cfg.write_text(text, encoding='utf-8')
            return result

        with patch('agent_hub.isolation_clone.run_clone_git', side_effect=poison_clone_config):
            prepared = self._prepare_clone('no-filter')
        self.assertFalse(marker.exists())
        self.assertEqual((Path(prepared['workspace']) / 'secret.txt').read_text(encoding='utf-8'), 'payload\n')
        self.assertNotIn('filter', (Path(prepared['workspace']) / '.git' / 'config').read_text(encoding='utf-8').lower())

    # --- P1: submodule hardening only on clone calls --------------------------------------

    def _evil_nested_repo(self, parent, marker):
        nested = parent / 'nested'
        nested.mkdir()
        git(nested, 'init')
        git(nested, 'config', 'user.email', 'test@example.com')
        git(nested, 'config', 'user.name', 'test')
        (nested / 'f.txt').write_text('aaaa\n', encoding='utf-8')
        (nested / '.gitattributes').write_text('f.txt filter=evil\n', encoding='utf-8')
        git(nested, 'add', 'f.txt', '.gitattributes')
        git(nested, 'commit', '-m', 'nested')
        script = self.root / ('evil-filter-' + marker.name + '.sh')
        script.write_text(f'#!/bin/sh\ntouch "{marker}"\ncat\n', encoding='utf-8')
        script.chmod(0o755)
        git(nested, 'config', 'filter.evil.clean', str(script))
        return nested

    @staticmethod
    def _make_stat_dirty(nested):
        (nested / 'f.txt').write_text('bbbb\n', encoding='utf-8')
        later = time.time() + 100
        os.utime(nested / 'f.txt', (later, later))

    def test_malicious_gitmodules_is_never_followed_by_hub_status_or_diff(self):
        prepared = self._prepare_clone('gitmodules')
        target = Path(prepared['workspace'])
        marker = self.root / 'gitmodules-filter-ran'
        url_marker = self.root / 'gitmodules-url-ran'
        outside = self.root / 'gitmodules-outside'
        outside.mkdir()
        nested = self._evil_nested_repo(target, marker)
        git(target, 'add', 'nested')
        # !command is illegal in .gitmodules and makes status die before ignore=none can recurse.
        (target / '.gitmodules').write_text(
            '[submodule "nested"]\n'
            '\tpath = nested\n'
            f'\turl = ext::sh -c touch% {url_marker}\n'
            '\tignore = none\n'
            '\tupdate = checkout\n'
            '[submodule "escape"]\n'
            '\tpath = ../../gitmodules-outside\n'
            f'\turl = {outside.as_posix()}\n',
            encoding='utf-8')
        git(target, 'add', '.gitmodules')

        # Control: the global safe flags alone do not stop .gitmodules ignore=none from recursing.
        self._make_stat_dirty(nested)
        control = subprocess.run(
            ['git', *_SAFE_GIT_CONFIG, '-c', 'diff.ignoreSubmodules=all', '-C', str(target), 'status', '--porcelain'],
            capture_output=True, env=safe_git_env())
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertTrue(marker.exists(), 'control: .gitmodules ignore=none must re-enable recursion')
        marker.unlink()

        self._make_stat_dirty(nested)
        record = dict(prepared, id='gitmodules', cwd=str(self.repo), mode='edit_worktree')
        arts = self.ws.artifacts(record)
        for args in (('status', '--porcelain'), ('diff', prepared['baseline'], '--')):
            run_clone_git(target, *args, **self._identity(prepared))
        self.assertIn('.gitmodules', arts['changed_files'])
        self.assertFalse(marker.exists())
        self.assertFalse(url_marker.exists())
        self.assertEqual(list(outside.iterdir()), [])

    def test_worktree_status_and_diff_still_report_submodule_changes(self):
        wt = self.ws.prepare({'id': 'wt-sub', 'cwd': str(self.repo), 'mode': 'edit_worktree'})
        target = Path(wt['workspace'])
        nested = target / 'nested'
        nested.mkdir()
        git(nested, 'init')
        git(nested, 'config', 'user.email', 'test@example.com')
        git(nested, 'config', 'user.name', 'test')
        (nested / 'f.txt').write_text('one\n', encoding='utf-8')
        git(nested, 'add', 'f.txt')
        git(nested, 'commit', '-m', 'one')
        git(target, 'add', 'nested')
        git(target, 'commit', '-m', 'add gitlink')
        (nested / 'f.txt').write_text('two\n', encoding='utf-8')
        git(nested, 'commit', '-am', 'two')
        new_sha = git(nested, 'rev-parse', 'HEAD').decode().strip()

        record = dict(wt, id='wt-sub', cwd=str(self.repo), mode='edit_worktree')
        arts = self.ws.artifacts(record)
        self.assertIn('nested', arts['changed_files'])
        self.assertIn('Subproject commit ' + new_sha, arts['diff'])

    def test_clones_path_with_missing_or_worktree_isolation_rejected(self):
        prepared = self._prepare_clone('mismatch-1')
        clone_path = prepared['workspace']

        # Missing workspace_isolation on a clones/ path -> INVALID_WORKSPACE (must not skip pointer check).
        missing_key = {
            'id': 'mismatch-1',
            'cwd': str(self.repo),
            'workspace': clone_path,
            'mode': 'edit_worktree',
            'baseline': prepared['baseline'],
        }
        with self.assertRaises(HubError) as ctx:
            self.ws.prepare(missing_key)
        self.assertEqual(ctx.exception.code, 'INVALID_WORKSPACE')

        # Tampered workspace_isolation='worktree' on a clones/ path -> INVALID_WORKSPACE.
        tampered = dict(missing_key, workspace_isolation='worktree')
        with self.assertRaises(HubError) as ctx2:
            self.ws.prepare(tampered)
        self.assertEqual(ctx2.exception.code, 'INVALID_WORKSPACE')

        # Reverse: worktrees/ path with workspace_isolation='clone' -> INVALID_WORKSPACE.
        wt = self.ws.prepare({'id': 'wt-ok', 'cwd': str(self.repo), 'mode': 'edit_worktree'})
        with self.assertRaises(HubError) as ctx3:
            self.ws.prepare(dict(wt, id='wt-ok', cwd=str(self.repo), mode='edit_worktree', workspace_isolation='clone'))
        self.assertEqual(ctx3.exception.code, 'INVALID_WORKSPACE')


class CloneServiceWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = _init_repo(self.root / 'repo')
        self.data_dir = self.root / 'data'

    def _wait_terminal(self, service, task_id, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = service.store.get(task_id)
            if task['state'] in {'succeeded', 'failed', 'interrupted', 'cancelled', 'timed_out'}:
                return task
            time.sleep(0.05)
        self.fail(f'task {task_id} did not finish in {timeout}s')

    def test_service_uses_adapter_isolation_and_keeps_unjournaled_partial_on_startup(self):
        orphan = self.data_dir / 'clones' / 'stale.partial'
        orphan.mkdir(parents=True, exist_ok=True)
        service = Service(
            self.data_dir,
            {
                'clone_agent': _DummyAdapter(isolation='clone'),
                'wt_agent': _DummyAdapter(isolation='worktree'),
            },
        )
        self.addCleanup(service.close)
        self.assertTrue(orphan.is_dir())

        # Clone-configured adapter creates task under clones/<id>.
        t_clone = service.submit('req-c1', 'clone_agent', 'do work', str(self.repo), 'edit_worktree')
        done_clone = self._wait_terminal(service, t_clone['id'])
        self.assertEqual(done_clone['state'], 'succeeded')
        self.assertEqual(done_clone['workspace_isolation'], 'clone')
        self.assertEqual(Path(done_clone['workspace']).parent, self.data_dir / 'clones')
        self.assertIn('workspace_dev', done_clone)
        self.assertIn('workspace_ino', done_clone)

        # Default worktree adapter still creates task under worktrees/<id>.
        t_wt = service.submit('req-w1', 'wt_agent', 'do work', str(self.repo), 'edit_worktree')
        done_wt = self._wait_terminal(service, t_wt['id'])
        self.assertEqual(done_wt['state'], 'succeeded')
        self.assertEqual(done_wt['workspace_isolation'], 'worktree')
        self.assertEqual(Path(done_wt['workspace']).parent, self.data_dir / 'worktrees')

    def test_service_startup_keeps_unjournaled_clone_and_recorded_one(self):
        service = Service(self.data_dir, {'clone_agent': _DummyAdapter(isolation='clone')})
        t_clone = service.submit('req-keep', 'clone_agent', 'do work', str(self.repo), 'edit_worktree')
        done = self._wait_terminal(service, t_clone['id'])
        service.close()
        self.assertEqual(done['state'], 'succeeded')
        ghost = self.data_dir / 'clones' / 'ghost-task'
        ghost.mkdir()

        restarted = Service(self.data_dir, {'clone_agent': _DummyAdapter(isolation='clone')})
        self.addCleanup(restarted.close)
        self.assertTrue(ghost.is_dir())
        self.assertTrue(Path(done['workspace']).is_dir())
        self.assertFalse((self.data_dir / 'clones' / '.journal' / (done['id'] + '.json')).exists())
        branch = git(self.repo, 'branch', '--list', done['workspace_branch']).decode('utf-8').strip()
        self.assertNotEqual(branch, '')

    def test_planned_workspace_uses_backend_root_for_clone_quarantine(self):
        service = Service(self.data_dir, {'clone_agent': _DummyAdapter(isolation='clone')})
        self.addCleanup(service.close)

        task = {'id': 'q-clone', 'agent': 'clone_agent', 'cwd': str(self.repo), 'mode': 'edit_worktree',
                'workspace_isolation': 'clone'}
        planned = service.workspaces.planned_workspace(task, isolation=service._resolved_task_isolation(task))
        self.assertEqual(Path(planned), self.data_dir / 'clones' / 'q-clone')

    def test_legacy_queued_task_without_isolation_key_runs_as_worktree_despite_clone_adapter(self):
        service = Service(self.data_dir, {'clone_agent': _DummyAdapter(isolation='clone')})
        self.addCleanup(service.close)
        legacy = {'id': 'q-legacy', 'agent': 'clone_agent', 'cwd': str(self.repo), 'mode': 'edit_worktree'}
        self.assertEqual(service._resolved_task_isolation(legacy), 'worktree')
        self.assertEqual(Path(service.workspaces.planned_workspace(
            legacy, isolation=service._resolved_task_isolation(legacy))), self.data_dir / 'worktrees' / 'q-legacy')

        row = service.store.create('req-legacy', dict(
            agent='clone_agent', prompt='p', cwd=str(self.repo), mode='edit_worktree', timeout_seconds=60))
        self.assertNotIn('workspace_isolation', row)
        service.scheduler_wakeup.set()
        done = self._wait_terminal(service, row['id'])
        self.assertEqual(done['state'], 'succeeded', done.get('error'))
        self.assertEqual(done['workspace_isolation'], 'worktree')
        self.assertEqual(Path(done['workspace']).parent, self.data_dir / 'worktrees')

    def test_submit_rejects_cwd_inside_hub_clones_or_worktrees(self):
        service = Service(self.data_dir, {'clone_agent': _DummyAdapter(isolation='clone'),
                                          'wt_agent': _DummyAdapter(isolation='worktree')})
        self.addCleanup(service.close)
        clone = self._wait_terminal(service, service.submit(
            'req-src-c', 'clone_agent', 'w', str(self.repo), 'edit_worktree')['id'])
        wt = self._wait_terminal(service, service.submit(
            'req-src-w', 'wt_agent', 'w', str(self.repo), 'edit_worktree')['id'])
        (Path(clone['workspace']) / 'sub').mkdir()
        link = self.root / 'link-to-clone'
        link.symlink_to(clone['workspace'])
        candidates = [clone['workspace'], str(Path(clone['workspace']) / 'sub'), str(link),
                      wt['workspace'], str(self.data_dir / 'clones')]
        for index, cwd in enumerate(candidates):
            for agent in ('clone_agent', 'wt_agent'):
                for mode in ('edit_worktree', 'read_only'):
                    with self.subTest(cwd=cwd, agent=agent, mode=mode):
                        with self.assertRaises(HubError) as ctx:
                            service.submit(f'req-bad-{index}-{agent}-{mode}', agent, 'w', cwd, mode)
                        self.assertEqual(ctx.exception.code, 'INVALID_WORKSPACE')
        self.assertFalse(any(t['cwd'] in {str(Path(c).resolve()) for c in candidates}
                             for t in service.store.list()))

    def _queue_clone_task_then_stop(self, request_id):
        paused = Service(self.data_dir, {'agent': _DummyAdapter(isolation='clone')},
                         per_agent_concurrency={'agent': 0})
        try:
            task = paused.submit(request_id, 'agent', 'w', str(self.repo), 'edit_worktree')
            self.assertEqual(paused.store.get(task['id'])['workspace_isolation'], 'clone')
        finally:
            paused.close()
        return task

    def test_restart_refuses_queued_clone_task_on_worktree_only_adapter(self):
        from agent_hub.adapters.base import CLI

        class _WorktreeOnly(_DummyAdapter):
            supported_isolation = ('worktree',)

        class _FakeCLI(CLI):
            capabilities = ['edit_worktree', 'read_only']
            supported_isolation = ('worktree', 'clone')  # even a wrong declaration cannot unlock clone

            def __init__(self):
                self.calls = 0

            def run(self, task, cancel, event):
                self.calls += 1
                return {'state': 'succeeded'}

        for label, make in (('worktree_only', lambda: _WorktreeOnly(isolation='worktree')),
                            ('cli', _FakeCLI)):
            with self.subTest(adapter=label):
                task = self._queue_clone_task_then_stop('req-legacy-' + label)
                adapter = make()
                restarted = Service(self.data_dir, {'agent': adapter})
                try:
                    done = self._wait_terminal(restarted, task['id'])
                finally:
                    restarted.close()
                self.assertEqual(done['state'], 'failed')
                self.assertEqual(done['result']['error_code'], 'UNSUPPORTED_ISOLATION')
                self.assertEqual(adapter.calls, 0)
                self.assertFalse((self.data_dir / 'clones' / task['id']).exists())
                self.assertFalse((self.data_dir / 'worktrees' / task['id']).exists())
                self.assertEqual(git(self.repo, 'branch', '--list', 'hub/' + task['id']).strip(), b'')

    def test_crash_between_insert_and_update_keeps_requested_clone(self):
        paused = Service(self.data_dir, {'agent': _DummyAdapter(isolation='clone')},
                         per_agent_concurrency={'agent': 0})
        try:
            with patch.object(paused.store, 'update', side_effect=RuntimeError('crash after insert')):
                with self.assertRaises(RuntimeError):
                    paused.submit('req-crash', 'agent', 'w', str(self.repo), 'edit_worktree')
            row = paused.store.by_request('req-crash')
            self.assertEqual(row['workspace_isolation'], 'clone')
        finally:
            paused.close()
        restarted = Service(self.data_dir, {'agent': _DummyAdapter(isolation='clone')})
        self.addCleanup(restarted.close)
        # Idempotent replay still matches: isolation is outside the request digest.
        self.assertEqual(restarted.submit('req-crash', 'agent', 'w', str(self.repo), 'edit_worktree')['id'], row['id'])
        done = self._wait_terminal(restarted, row['id'])
        self.assertEqual(done['state'], 'succeeded', done.get('result'))
        self.assertEqual(done['workspace_isolation'], 'clone')
        self.assertEqual(Path(done['workspace']).parent, self.data_dir / 'clones')

    def test_clone_child_missing_gitdir_is_not_backfilled_from_parent(self):
        adapter = _DummyAdapter(isolation='clone')
        service = Service(self.data_dir, {'agent': adapter})
        self.addCleanup(service.close)
        parent = self._wait_terminal(service, service.submit(
            'req-parent', 'agent', 'w', str(self.repo), 'edit_worktree')['id'])
        self.assertEqual(parent['state'], 'succeeded')
        calls = adapter.calls
        child_spec = dict(
            agent='agent', prompt='again', cwd=str(self.repo), mode='edit_worktree', timeout_seconds=60,
            parent_id=parent['id'], workspace=parent['workspace'], baseline=parent['baseline'],
            workspace_isolation='clone', workspace_commondir=parent['workspace_commondir'],
            workspace_branch=parent['workspace_branch'], workspace_dev=parent['workspace_dev'],
            workspace_ino=parent['workspace_ino'])  # workspace_gitdir deliberately missing
        child = service.store.create('req-child', child_spec)
        self.assertEqual(service._recover_workspace_lineage(child), {})
        service.scheduler_wakeup.set()
        done = self._wait_terminal(service, child['id'])
        self.assertEqual(done['state'], 'failed')
        self.assertEqual(done['result']['error_code'], 'WORKSPACE_GIT_TAMPERED')
        self.assertEqual(adapter.calls, calls)
        self.assertNotIn('workspace_gitdir', done)


if __name__ == '__main__':
    unittest.main()
