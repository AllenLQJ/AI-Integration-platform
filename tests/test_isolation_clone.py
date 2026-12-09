import os
import shutil
import subprocess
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
    cleanup_orphan_partials,
    expected_alternates_bytes,
    overwrite_clone_git_config,
    run_clone_git,
    verify_clone_identity,
)
from agent_hub.models import HubError
from agent_hub.service import Service
from agent_hub.workspaces import _SAFE_GIT_CONFIG, Workspaces, git_common_dir, safe_git_env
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

    def __init__(self, isolation='worktree'):
        self.isolation = isolation

    def run(self, task, cancel, event):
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
            self.assertIn(option, _SAFE_GIT_CONFIG)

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
        self.ws.cleanup_orphan_partials(records=[], on_event=lambda *a: events.append(a))
        self.assertEqual(self._branch_sha('hub/moved-anchor'), other)
        self.assertFalse((self.data_dir / 'clones' / 'moved-anchor').exists())
        self.assertFalse(self._journal('moved-anchor').exists())
        kept = [e for e in events if e[0] == 'moved-anchor' and e[1] == 'workspace_anchor_kept']
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0][2]['actual'], other)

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

        removed = self.ws.cleanup_orphan_partials(records=[record])
        self.assertEqual(set(removed), {'ghost', 'ghost-link'})
        self.assertTrue(Path(prepared['workspace']).is_dir())
        self.assertEqual(self._branch_sha('hub/recorded'), prepared['baseline'])
        self.assertFalse(self._journal('recorded').exists())
        self.assertFalse(ghost.exists())
        self.assertFalse(ghost_link.is_symlink())
        self.assertTrue((external / 'keep.txt').is_file())
        self.ws.verify(record)

        # Without task records only *.partial entries are touched.
        ghost.mkdir()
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

    def test_cleanup_orphan_partials_removes_only_partials_without_following_symlinks(self):
        clones_root = self.data_dir / 'clones'
        clones_root.mkdir(parents=True, exist_ok=True)
        orphan_dir = clones_root / 'dead.partial'
        orphan_dir.mkdir()
        (orphan_dir / 'x.txt').write_text('tmp', encoding='utf-8')
        keep_dir = clones_root / 'alive'
        keep_dir.mkdir()
        external = self.root / 'outside'
        external.mkdir()
        (external / 'precious.txt').write_text('keep', encoding='utf-8')
        orphan_link = clones_root / 'link.partial'
        orphan_link.symlink_to(external)

        removed = cleanup_orphan_partials(clones_root)
        self.assertEqual(set(removed), {'dead.partial', 'link.partial'})
        self.assertFalse(orphan_dir.exists())
        self.assertFalse(orphan_link.is_symlink())
        self.assertTrue(keep_dir.is_dir())
        self.assertTrue((external / 'precious.txt').is_file())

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

    def test_service_uses_adapter_isolation_and_cleans_orphan_partials_on_startup(self):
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
        self.assertFalse(orphan.exists())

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

    def test_service_startup_removes_unrecorded_clone_but_keeps_recorded_one(self):
        service = Service(self.data_dir, {'clone_agent': _DummyAdapter(isolation='clone')})
        t_clone = service.submit('req-keep', 'clone_agent', 'do work', str(self.repo), 'edit_worktree')
        done = self._wait_terminal(service, t_clone['id'])
        service.close()
        self.assertEqual(done['state'], 'succeeded')
        ghost = self.data_dir / 'clones' / 'ghost-task'
        ghost.mkdir()

        restarted = Service(self.data_dir, {'clone_agent': _DummyAdapter(isolation='clone')})
        self.addCleanup(restarted.close)
        self.assertFalse(ghost.exists())
        self.assertTrue(Path(done['workspace']).is_dir())
        branch = git(self.repo, 'branch', '--list', done['workspace_branch']).decode('utf-8').strip()
        self.assertNotEqual(branch, '')

    def test_planned_workspace_uses_backend_root_for_clone_quarantine(self):
        service = Service(self.data_dir, {'clone_agent': _DummyAdapter(isolation='clone')})
        self.addCleanup(service.close)

        task = {'id': 'q-clone', 'agent': 'clone_agent', 'cwd': str(self.repo), 'mode': 'edit_worktree'}
        planned = service.workspaces.planned_workspace(task, isolation=service._resolved_task_isolation(task))
        self.assertEqual(Path(planned), self.data_dir / 'clones' / 'q-clone')


if __name__ == '__main__':
    unittest.main()
