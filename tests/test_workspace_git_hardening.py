import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub import prune
from agent_hub.models import HubError
from agent_hub.service import Service
from agent_hub.store import Store
from agent_hub.workspaces import Workspaces, run_safe_git, safe_git_command, safe_git_env
from hub_fixtures import git, with_work_item


def _wait_terminal(service, task_id, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = service.store.get(task_id)
        if task['state'] in {'succeeded', 'failed', 'cancelled', 'timed_out', 'interrupted', 'delivery_unknown'}:
            return task
        time.sleep(0.05)
    raise AssertionError(f'task {task_id} did not reach terminal state')


class _CallbackAdapter:
    capabilities = ['read_only', 'edit_worktree', 'continue']
    remote_cancel = True

    def __init__(self, callback):
        self.callback = callback

    def diagnose(self):
        return {'available': True, 'capabilities': self.capabilities}

    def run(self, task, cancel, event):
        event('progress', {'message': 'running'})
        self.callback(task)
        return {'answer': 'done', 'session_id': 'sess-1'}


class WorkspaceGitHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'main')
        git(self.repo, 'config', 'user.email', 'test@example.com')
        git(self.repo, 'config', 'user.name', 'test')
        (self.repo / 'tracked.txt').write_text('base\n', encoding='utf-8')
        git(self.repo, 'add', 'tracked.txt')
        git(self.repo, 'commit', '-m', 'init')

    def _make_fake_git_dir(self, name, marker):
        fake = self.root / name
        fake.mkdir(parents=True, exist_ok=True)
        git(fake, 'init', '-q')
        # Malicious core.fsmonitor that writes a marker file if executed.
        git(fake, 'config', 'core.fsmonitor', f'touch {marker}')
        return fake / '.git'

    def test_tampered_dot_git_pointer_blocks_git_and_quarantines(self):
        marker = self.root / 'pwned_dot_git.txt'
        fake_git = self._make_fake_git_dir('evil_repo', marker)

        def tamper(task):
            ws = Path(task['workspace'])
            (ws / '.git').write_text(f'gitdir: {fake_git}\n', encoding='utf-8')

        service = Service(self.root / 'data', {'fake': _CallbackAdapter(tamper)})
        self.addCleanup(service.close)
        submitted = service.call('submit_task', with_work_item(service, dict(
            request_id='req-tamper-dotgit',
            agent='fake',
            prompt='tamper',
            cwd=str(self.repo),
            mode='edit_worktree',
        )))
        task = _wait_terminal(service, submitted['id'])
        result = service.call('get_result', {'task_id': task['id']})
        events = service.call('get_events', {'task_id': task['id']})['events']

        self.assertFalse(marker.exists(), 'malicious fsmonitor must never execute')
        self.assertEqual(task['state'], 'failed')
        self.assertEqual(result['error_code'], 'WORKSPACE_GIT_TAMPERED')
        self.assertTrue(task.get('workspace_quarantined'))
        self.assertTrue(any(
            e['kind'] == 'system' and e['data'].get('error_code') == 'WORKSPACE_GIT_TAMPERED'
            for e in events
        ))

    def test_tampered_commondir_blocks_git_with_workspace_git_tampered(self):
        marker = self.root / 'pwned_commondir.txt'
        fake_git = self._make_fake_git_dir('evil_common', marker)

        ws = Workspaces(self.root / 'data')
        prepared = ws.prepare(dict(id='t-common', cwd=str(self.repo), mode='edit_worktree'))
        gitdir = Path(prepared['workspace_gitdir'])
        (gitdir / 'commondir').write_text(str(fake_git) + '\n', encoding='utf-8')

        with self.assertRaises(HubError) as ctx:
            ws.artifacts(dict(prepared, id='t-common', cwd=str(self.repo), mode='edit_worktree'))
        self.assertEqual(ctx.exception.code, 'WORKSPACE_GIT_TAMPERED')
        self.assertFalse(marker.exists(), 'malicious fsmonitor in fake commondir must not run')

    def test_worktree_config_file_rejected_even_when_extension_enabled(self):
        marker = self.root / 'pwned_wt_cfg.txt'
        git(self.repo, 'config', 'extensions.worktreeConfig', 'true')
        ws = Workspaces(self.root / 'data')
        prepared = ws.prepare(dict(id='t-wtcfg', cwd=str(self.repo), mode='edit_worktree'))
        gitdir = Path(prepared['workspace_gitdir'])
        (gitdir / 'config.worktree').write_text(
            f'[core]\n\tfsmonitor = touch {marker}\n', encoding='utf-8')

        with self.assertRaises(HubError) as ctx:
            ws.artifacts(dict(prepared, id='t-wtcfg', cwd=str(self.repo), mode='edit_worktree'))
        self.assertEqual(ctx.exception.code, 'WORKSPACE_GIT_TAMPERED')
        self.assertFalse(marker.exists(), 'malicious config.worktree must never execute')

    def test_prune_refuses_tampered_worktree_without_running_git(self):
        marker = self.root / 'pwned_prune.txt'
        fake_git = self._make_fake_git_dir('evil_prune', marker)
        data_root = self.root / 'prune_data'
        data_root.mkdir()
        store = Store(data_root / 'tasks.db')
        ws = Workspaces(data_root)
        spec = dict(agent='fake', prompt='old', cwd=str(self.repo), mode='edit_worktree', timeout_seconds=10)
        created = store.create('req-prune-tamper', spec)
        ident = created['id']
        prepared = ws.prepare(dict(created))
        store.update(ident, **prepared)
        store.finish(ident, 'succeeded', {})
        with store.connection(write=True) as db:
            db.execute('UPDATE tasks SET updated=? WHERE id=?', (time.time() - 30 * 86400, ident))
        # Tamper .git pointer in the worktree
        (Path(prepared['workspace']) / '.git').write_text(f'gitdir: {fake_git}\n', encoding='utf-8')

        report = prune.plan(store, data_root, 7)
        self.assertFalse(marker.exists(), 'prune must not invoke git on tampered worktree')
        self.assertEqual(report['groups'], [])
        self.assertEqual(len(report['skipped']), 1)
        self.assertIn('WORKSPACE_GIT_TAMPERED', report['skipped'][0]['reason'])

    def test_normal_worktree_flow_succeeds_without_warnings(self):
        def edit_and_commit_own_branch(task):
            target = Path(task['workspace'])
            (target / 'tracked.txt').write_text('base\nchanged\n', encoding='utf-8')
            (target / 'new.txt').write_text('hello\n', encoding='utf-8')
            git(target, 'add', 'tracked.txt')
            git(target, 'commit', '-m', 'task commit on own branch')

        service = Service(self.root / 'data', {'fake': _CallbackAdapter(edit_and_commit_own_branch)})
        self.addCleanup(service.close)
        submitted = service.call('submit_task', with_work_item(service, dict(
            request_id='req-normal',
            agent='fake',
            prompt='normal edit',
            cwd=str(self.repo),
            mode='edit_worktree',
        )))
        task = _wait_terminal(service, submitted['id'])
        result = service.call('get_result', {'task_id': task['id']})
        events = service.call('get_events', {'task_id': task['id']})['events']

        self.assertEqual(task['state'], 'succeeded')
        self.assertFalse(task.get('workspace_quarantined'))
        self.assertIn('changed', result['artifacts']['diff'])
        self.assertIn('hello', result['artifacts']['diff'])
        self.assertNotIn('ref_integrity', result)
        self.assertFalse(any(
            e['kind'] == 'system' and e['data'].get('event') == 'ref_integrity_warning'
            for e in events
        ))

    def test_ref_integrity_warns_when_main_moved_but_ignores_task_branch(self):
        # Also pack refs beforehand to verify packed-refs are snapshotted.
        git(self.repo, 'pack-refs', '--all')
        initial_main = git(self.repo, 'rev-parse', 'refs/heads/main').decode('utf-8').strip()

        def move_main_and_own_branch(task):
            target = Path(task['workspace'])
            (target / 'tracked.txt').write_text('base\nupdated\n', encoding='utf-8')
            git(target, 'add', 'tracked.txt')
            git(target, 'commit', '-m', 'commit on hub branch')
            new_sha = git(target, 'rev-parse', 'HEAD').decode('utf-8').strip()
            # Illegally move main in the shared repo to the new commit.
            git(target, 'update-ref', 'refs/heads/main', new_sha)

        service = Service(self.root / 'data', {'fake': _CallbackAdapter(move_main_and_own_branch)})
        self.addCleanup(service.close)
        submitted = service.call('submit_task', with_work_item(service, dict(
            request_id='req-ref-move',
            agent='fake',
            prompt='move main',
            cwd=str(self.repo),
            mode='edit_worktree',
        )))
        task = _wait_terminal(service, submitted['id'])
        result = service.call('get_result', {'task_id': task['id']})
        events = service.call('get_events', {'task_id': task['id']})['events']

        self.assertEqual(task['state'], 'succeeded')
        self.assertIn('ref_integrity', result)
        changed = result['ref_integrity']['changed']
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]['ref'], 'refs/heads/main')
        self.assertEqual(changed[0]['change'], 'moved')
        self.assertEqual(changed[0]['before'], initial_main)
        self.assertNotEqual(changed[0]['after'], initial_main)
        self.assertTrue(any(
            e['kind'] == 'system'
            and e['data'].get('event') == 'ref_integrity_warning'
            and e['data'].get('changed') == changed
            for e in events
        ))

    def test_safe_config_and_env_prevent_hooks_fsmonitor_and_ext_diff(self):
        hook_marker = self.root / 'hook_triggered.txt'
        fsmon_marker = self.root / 'fsmon_triggered.txt'
        extdiff_marker = self.root / 'extdiff_triggered.txt'

        hooks_dir = self.root / 'malicious_hooks'
        hooks_dir.mkdir()
        post_checkout = hooks_dir / 'post-checkout'
        post_checkout.write_text(f'#!/bin/sh\ntouch "{hook_marker}"\n', encoding='utf-8')
        post_checkout.chmod(post_checkout.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        git(self.repo, 'config', 'core.hooksPath', str(hooks_dir))
        git(self.repo, 'config', 'core.fsmonitor', f'touch {fsmon_marker}')
        git(self.repo, 'config', 'diff.external', f'touch {extdiff_marker}')

        # Verify env sanitization strips inherited GIT_* and forces isolation vars.
        with patch.dict(os.environ, {
            'GIT_DIR': str(self.root / 'bogus'),
            'GIT_WORK_TREE': str(self.root / 'bogus_wt'),
            'GIT_EXTERNAL_DIFF': f'touch {extdiff_marker}',
            'GIT_CONFIG_PARAMETERS': "'core.fsmonitor=true'",
        }):
            env = safe_git_env()
            self.assertNotIn('GIT_DIR', env)
            self.assertNotIn('GIT_WORK_TREE', env)
            self.assertNotIn('GIT_EXTERNAL_DIFF', env)
            self.assertNotIn('GIT_CONFIG_PARAMETERS', env)
            self.assertEqual(env['GIT_CONFIG_NOSYSTEM'], '1')
            self.assertEqual(env['GIT_CONFIG_GLOBAL'], os.devnull)
            self.assertEqual(env['GIT_TERMINAL_PROMPT'], '0')

            ws = Workspaces(self.root / 'data')
            prepared = ws.prepare(dict(id='t-safe', cwd=str(self.repo), mode='edit_worktree'))
            target = Path(prepared['workspace'])
            (target / 'tracked.txt').write_text('base\nsafe-edit\n', encoding='utf-8')
            artifacts = ws.artifacts(dict(prepared, id='t-safe', cwd=str(self.repo), mode='edit_worktree'))

        self.assertIn('safe-edit', artifacts['diff'])
        self.assertFalse(hook_marker.exists(), 'core.hooksPath must be overridden to devnull')
        self.assertFalse(fsmon_marker.exists(), 'core.fsmonitor must be overridden to false')
        self.assertFalse(extdiff_marker.exists(), 'diff.external must be disabled')

        # Also verify diff argv contains --no-ext-diff and --no-textconv.
        argv = safe_git_command(self.repo, 'diff', 'HEAD', '--')
        self.assertIn('--no-ext-diff', argv)
        self.assertIn('--no-textconv', argv)
        res = run_safe_git(self.repo, 'status', '--porcelain')
        self.assertEqual(res.returncode, 0)


if __name__ == '__main__':
    unittest.main()
