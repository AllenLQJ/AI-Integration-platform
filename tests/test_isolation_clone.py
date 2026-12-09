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
    cleanup_orphan_partials,
    expected_alternates_bytes,
    overwrite_clone_git_config,
    run_clone_git,
    verify_clone_identity,
)
from agent_hub.models import HubError
from agent_hub.service import Service
from agent_hub.workspaces import Workspaces, git_common_dir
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

    def test_overwrite_config_wipes_malicious_config_and_enforces_command_allowlist(self):
        prepared = self._prepare_clone('cfg-overwrite')
        target = Path(prepared['workspace'])
        marker = self.root / 'pwned-marker'
        (target / '.git' / 'config').write_text(
            '[core]\n'
            '\trepositoryformatversion = 0\n'
            f'\tfsmonitor = touch {marker}\n'
            '\thooksPath = /tmp/evil-hooks\n'
            '[include]\n'
            '\tpath = /etc/hosts\n',
            encoding='utf-8',
        )
        (target / '.git' / 'hooks').mkdir()
        (target / '.git' / 'hooks' / 'post-checkout').write_text('#!/bin/sh\necho pwn\n', encoding='utf-8')
        (target / '.git' / 'info').mkdir()
        (target / '.git' / 'info' / 'attributes').write_text('* filter=evil\n', encoding='utf-8')

        # Hub artifacts overwrites config and removes hooks/ and info/ before running git.
        task_rec = dict(prepared, id='cfg-overwrite', cwd=str(self.repo), mode='edit_worktree')
        self.ws.artifacts(task_rec)
        self.assertFalse(marker.exists())
        self.assertFalse((target / '.git' / 'hooks').exists())
        self.assertFalse((target / '.git' / 'info').exists())
        cfg = (target / '.git' / 'config').read_text(encoding='utf-8')
        self.assertNotIn('fsmonitor', cfg)
        self.assertNotIn('include', cfg)

        # Disallowed git subcommand in clone is rejected.
        with self.assertRaises(HubError) as ctx:
            run_clone_git(
                target, 'gc',
                expected_commondir=prepared['workspace_commondir'],
                expected_dev=prepared['workspace_dev'],
                expected_ino=prepared['workspace_ino'],
            )
        self.assertEqual(ctx.exception.code, 'INVALID_WORKSPACE')

        # Verify extra clone safety flags are passed to run_safe_git.
        with patch('agent_hub.workspaces.run_safe_git', wraps=None) as mocked:
            mocked.return_value = subprocess.CompletedProcess(['git'], 0, '', '')
            run_clone_git(
                target, 'status', '--porcelain',
                expected_commondir=prepared['workspace_commondir'],
                expected_dev=prepared['workspace_dev'],
                expected_ino=prepared['workspace_ino'],
            )
            mocked.assert_called_once()
            self.assertEqual(mocked.call_args.kwargs.get('extra_config'), CLONE_EXTRA_GIT_CONFIG)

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

    def test_planned_workspace_uses_backend_root_for_clone_quarantine(self):
        service = Service(self.data_dir, {'clone_agent': _DummyAdapter(isolation='clone')})
        self.addCleanup(service.close)

        task = {'id': 'q-clone', 'agent': 'clone_agent', 'cwd': str(self.repo), 'mode': 'edit_worktree'}
        planned = service.workspaces.planned_workspace(task, isolation=service._resolved_task_isolation(task))
        self.assertEqual(Path(planned), self.data_dir / 'clones' / 'q-clone')


if __name__ == '__main__':
    unittest.main()
