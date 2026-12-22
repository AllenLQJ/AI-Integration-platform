import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub import prune
from agent_hub.adapters.antigravity import Antigravity
from agent_hub.models import HubError
from agent_hub.service import Service
from agent_hub.store import Store
from agent_hub.workspaces import (
    Workspaces,
    _filter_disable_config,
    is_fast_forward,
    run_safe_git,
    safe_git_command,
    safe_git_env,
    verify_worktree_git_pointers,
)
from hub_fixtures import git, with_work_item


def _wait_terminal(service, task_id, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = service.store.get(task_id)
        if task['state'] in {'succeeded', 'failed', 'cancelled', 'timed_out', 'interrupted', 'delivery_unknown'}:
            return task
        time.sleep(0.05)
    raise AssertionError(f'task {task_id} did not reach terminal state')


def overwrite(path, data):
    """Replace a file's content in place. Git for Windows hides `.git` (core.hideDotFiles),
    and Windows refuses to open an existing hidden file for truncating writes ('w')."""
    path = Path(path)
    raw = data.encode('utf-8') if isinstance(data, str) else data
    if not path.exists():
        path.write_bytes(raw)
        return
    with open(path, 'r+b') as handle:
        handle.write(raw)
        handle.truncate()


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
            overwrite(ws / '.git', f'gitdir: {fake_git}\n')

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
        overwrite(Path(prepared['workspace']) / '.git', f'gitdir: {fake_git}\n')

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
        self.assertEqual(result['ref_integrity']['status'], 'unchanged')
        self.assertEqual(result['ref_integrity']['changed'], [])
        self.assertIsNot(result.get('merge_blocked'), True)
        self.assertIsNot(result['ref_integrity'].get('merge_blocked'), True)
        self.assertFalse(any(
            e['kind'] == 'system' and e['data'].get('event') in {
                'ref_integrity_warning', 'ref_integrity_changed'}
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
        self.assertTrue(task.get('workspace_quarantined'))
        self.assertIn('ref_integrity', result)
        self.assertEqual(result['ref_integrity']['status'], 'changed')
        self.assertTrue(result.get('merge_blocked'))
        self.assertTrue(result['ref_integrity'].get('merge_blocked'))
        changed = result['ref_integrity']['changed']
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]['ref'], 'refs/heads/main')
        self.assertEqual(changed[0]['change'], 'moved')
        self.assertEqual(changed[0]['before'], initial_main)
        self.assertNotEqual(changed[0]['after'], initial_main)
        self.assertTrue(any(
            e['kind'] == 'system'
            and e['data'].get('event') == 'ref_integrity_changed'
            and e['data'].get('changed') == changed
            for e in events
        ))

    def _known_task(self, service, request_id):
        with service.lock:
            other = service.store.create(request_id, dict(agent='fake', prompt='x', cwd=str(self.repo),
                                                          mode='edit_worktree', timeout_seconds=10))
            service.store.update(other['id'], state='cancelled')
        return other['id']

    def _run_edit_task(self, service, request_id, callback):
        service.adapters['fake'].callback = callback
        submitted = service.call('submit_task', with_work_item(service, dict(
            request_id=request_id, agent='fake', prompt='refs', cwd=str(self.repo), mode='edit_worktree')))
        task = _wait_terminal(service, submitted['id'])
        result = service.call('get_result', {'task_id': task['id']})
        events = service.call('get_events', {'task_id': task['id']})['events']
        return service.store.get(task['id']), result, events

    def test_ref_changes_from_hub_tasks_and_controller_namespaces_are_attributed(self):
        service = Service(self.root / 'data', {'fake': _CallbackAdapter(lambda task: None)})
        self.addCleanup(service.close)
        created_id = self._known_task(service, 'other-created')
        running_id = self._known_task(service, 'other-running')
        git(self.repo, 'branch', 'hub/' + running_id)

        def touch_refs(task):
            target = Path(task['workspace'])
            git(target, 'branch', 'review/x')
            git(target, 'branch', 'stage/y')
            git(target, 'branch', 'hub/' + created_id)
            # The other task's executor commits on its own branch while this task runs.
            (target / 'tracked.txt').write_text('base\nother\n', encoding='utf-8')
            git(target, 'commit', '-am', 'own work')
            git(target, 'update-ref', 'refs/heads/hub/' + running_id, 'HEAD')
            # That task finished after this one started (its last update is newer).
            with service.store.connection(write=True) as db:
                db.execute('UPDATE tasks SET updated=? WHERE id=?', (time.time(), running_id))

        task, result, events = self._run_edit_task(service, 'req-attr', touch_refs)
        info = result['ref_integrity']
        self.assertEqual(info['status'], 'attributed', info)
        self.assertEqual(info['changed'], [])
        reasons = {item['ref']: item['attributed_to'] for item in info['attributed']}
        self.assertEqual(reasons, {
            'refs/heads/review/x': 'controller_namespace',
            'refs/heads/stage/y': 'controller_namespace',
            'refs/heads/hub/' + created_id: 'hub_task_lifecycle',
            'refs/heads/hub/' + running_id: 'hub_task_commits',
        })
        self.assertIsNot(result.get('merge_blocked'), True)
        self.assertFalse(task.get('workspace_quarantined'))
        self.assertTrue(any(e['kind'] == 'system' and e['data'].get('event') == 'ref_integrity_attributed'
                            for e in events))
        self.assertFalse(any(e['kind'] == 'system' and e['data'].get('event') == 'ref_integrity_changed'
                             for e in events))

    def test_unexplained_ref_changes_still_block_and_quarantine(self):
        service = Service(self.root / 'data', {'fake': _CallbackAdapter(lambda task: None)})
        self.addCleanup(service.close)
        stranger = 'f' * 32

        def touch_refs(task):
            target = Path(task['workspace'])
            git(target, 'branch', 'review/x')
            git(target, 'branch', 'hub/' + stranger)
            (target / 'tracked.txt').write_text('base\nmoved\n', encoding='utf-8')
            git(target, 'commit', '-am', 'move main')
            git(target, 'update-ref', 'refs/heads/main', 'HEAD')

        task, result, events = self._run_edit_task(service, 'req-mixed', touch_refs)
        info = result['ref_integrity']
        self.assertEqual(info['status'], 'changed')
        self.assertEqual(sorted(item['ref'] for item in info['changed']),
                         ['refs/heads/hub/' + stranger, 'refs/heads/main'])
        self.assertEqual([item['ref'] for item in info['attributed']], ['refs/heads/review/x'])
        self.assertTrue(result.get('merge_blocked'))
        self.assertTrue(task.get('workspace_quarantined'))

    def test_attribution_never_hides_lost_commits(self):
        service = Service(self.root / 'data', {'fake': _CallbackAdapter(lambda task: None)})
        self.addCleanup(service.close)
        unmerged_id = self._known_task(service, 'other-unmerged')
        rewritten_id = self._known_task(service, 'other-rewritten')
        # An unmerged commit on another task's branch, and a branch to be rewritten.
        git(self.repo, 'checkout', '-q', '-b', 'hub/' + unmerged_id)
        (self.repo / 'tracked.txt').write_text('base\nunmerged\n', encoding='utf-8')
        git(self.repo, 'commit', '-qam', 'unmerged work')
        git(self.repo, 'checkout', '-q', 'main')
        git(self.repo, 'branch', 'hub/' + rewritten_id)
        git(self.repo, 'branch', 'review/merged')          # tip == main, so deleting it loses nothing

        def touch_refs(task):
            target = Path(task['workspace'])
            git(target, 'branch', '-D', 'hub/' + unmerged_id)
            git(target, 'branch', '-D', 'review/merged')
            # Non-fast-forward: point the other task's branch at an unrelated orphan commit.
            orphan = git(target, 'commit-tree', 'HEAD^{tree}', '-m', 'orphan').decode().strip()
            git(target, 'update-ref', 'refs/heads/hub/' + rewritten_id, orphan)
            with service.store.connection(write=True) as db:
                db.execute('UPDATE tasks SET updated=? WHERE id=?', (time.time(), rewritten_id))

        task, result, events = self._run_edit_task(service, 'req-lost', touch_refs)
        info = result['ref_integrity']
        self.assertEqual(info['status'], 'changed', info)
        self.assertEqual(sorted(i['ref'] for i in info['changed']),
                         sorted(['refs/heads/hub/' + unmerged_id, 'refs/heads/hub/' + rewritten_id]))
        self.assertEqual([(i['ref'], i['attributed_to']) for i in info['attributed']],
                         [('refs/heads/review/merged', 'controller_namespace')])
        self.assertTrue(result.get('merge_blocked'))
        self.assertTrue(task.get('workspace_quarantined'))

    def _parent_then_observer(self, request_id, during_observer, before_observer=lambda service, parent: None):
        """A finished parent task, then an unrelated task during which *during_observer* runs."""
        work = {}

        def run(task):
            work.get(task['prompt'], lambda task: None)(task)

        service = Service(self.root / 'data', {'fake': _CallbackAdapter(run)})
        self.addCleanup(service.close)
        submit = dict(agent='fake', cwd=str(self.repo), mode='edit_worktree')
        work['parent'] = lambda task: self._commit(task, 'parent')
        parent = service.call('submit_task', with_work_item(service, dict(
            submit, request_id=request_id + '-parent', prompt='parent')))
        parent = _wait_terminal(service, parent['id'])
        self.assertEqual(parent['workspace_branch'], 'hub/' + parent['id'])
        work.update(before_observer(service, parent) or {})
        work['observer'] = lambda task: during_observer(service, parent, work, task)
        observer = service.call('submit_task', with_work_item(service, dict(
            submit, request_id=request_id, prompt='observer')))
        observer = _wait_terminal(service, observer['id'])
        return parent, observer, service.call('get_result', {'task_id': observer['id']}), service

    @staticmethod
    def _commit(task, text):
        target = Path(task['workspace'])
        (target / (text + '.txt')).write_text(text, encoding='utf-8')
        git(target, 'add', '-A')
        git(target, 'commit', '-qm', text)

    def test_continued_task_committing_on_its_parents_branch_does_not_block_others(self):
        def rework(service, parent, work, _task):
            work['rework'] = lambda task: self._commit(task, 'rework')
            child = service.call('continue_task', dict(request_id='rework', task_id=parent['id'], prompt='rework'))
            child = _wait_terminal(service, child['id'])
            self.assertEqual((child['state'], child['workspace_branch']), ('succeeded', parent['workspace_branch']))
            self.assertIsNot(service.call('get_result', {'task_id': child['id']}).get('merge_blocked'), True)

        parent, observer, result, _ = self._parent_then_observer('req-observer', rework)
        self.assertEqual([(i['ref'], i['attributed_to']) for i in result['ref_integrity']['attributed']],
                         [('refs/heads/' + parent['workspace_branch'], 'hub_task_commits')])
        self.assertIsNot(result.get('merge_blocked'), True)
        self.assertFalse(observer.get('workspace_quarantined'))

    def test_continued_task_that_started_earlier_and_is_still_running_does_not_block_others(self):
        started, go, committed, stop = (threading.Event() for _ in range(4))
        children = []

        def start_rework(service, parent):
            def rework(task):
                started.set()
                go.wait(20)
                self._commit(task, 'rework')
                committed.set()
                stop.wait(20)

            service.adapters['fake'].callback = lambda task, previous=service.adapters['fake'].callback: (
                rework(task) if task['prompt'] == 'rework' else previous(task))
            children.append(service.call('continue_task', dict(
                request_id='rework', task_id=parent['id'], prompt='rework'))['id'])
            self.assertTrue(started.wait(20))

        def observe(_service, _parent, _work, _task):
            go.set()
            self.assertTrue(committed.wait(20))

        try:
            _, _, result, service = self._parent_then_observer('req-observer', observe, start_rework)
            self.assertEqual(service.store.get(children[0])['state'], 'running')
        finally:
            go.set()
            stop.set()
        _wait_terminal(service, children[0])
        self.assertEqual(result['ref_integrity']['status'], 'attributed', result['ref_integrity'])
        self.assertIsNot(result.get('merge_blocked'), True)

    def test_a_branch_named_after_a_continuation_is_not_its_working_branch(self):
        store = Store(self.root / 'branches.db')
        spec = dict(agent='fake', prompt='x', cwd=str(self.repo), mode='edit_worktree', timeout_seconds=10)
        child = store.create('child', dict(spec, workspace_branch='hub/' + 'a' * 32))['id']
        legacy = store.create('legacy', spec)['id']
        for task_id in (child, legacy):
            self.assertFalse(store.branch_active_since('hub/' + task_id, 0))  # queued: nobody writes yet
            store.update(task_id, state='running')
        later = time.time() + 60
        self.assertTrue(store.branch_active_since('hub/' + 'a' * 32, later))
        self.assertFalse(store.branch_active_since('hub/' + child, later))
        self.assertTrue(store.branch_active_since('hub/' + legacy, later))
        store.update(legacy, state='cancelled')
        self.assertFalse(store.branch_active_since('hub/' + legacy, later))

    def test_moving_a_finished_tasks_branch_with_nobody_working_on_it_still_blocks(self):
        def trespass(service, parent, work, task):
            # A continuation that ended before this task started does not explain the move.
            self._commit(task, 'own')
            target = Path(task['workspace'])
            merged = git(target, 'commit-tree', 'HEAD^{tree}', '-p', parent['workspace_branch'], '-m', 'x').decode().strip()
            git(target, 'update-ref', 'refs/heads/' + parent['workspace_branch'], merged)

        def finished_rework(service, parent):
            child = service.call('continue_task', dict(request_id='rework', task_id=parent['id'], prompt='rework'))
            _wait_terminal(service, child['id'])

        parent, observer, result, _ = self._parent_then_observer('req-trespass', trespass, finished_rework)
        self.assertEqual([i['ref'] for i in result['ref_integrity']['changed']],
                         ['refs/heads/' + parent['workspace_branch']])
        self.assertTrue(result.get('merge_blocked'))
        self.assertTrue(observer.get('workspace_quarantined'))

    def _controller_move(self, branch, request_id, choose_target):
        """Create `branch` at main, then during the task move it to choose_target(workspace, before)."""
        service = Service(self.root / 'data', {'fake': _CallbackAdapter(lambda task: None)})
        self.addCleanup(service.close)
        git(self.repo, 'branch', branch)
        before = git(self.repo, 'rev-parse', 'refs/heads/' + branch).decode().strip()

        def move(task):
            target = Path(task['workspace'])
            after = choose_target(target, before)
            git(target, 'update-ref', 'refs/heads/' + branch, after, before)

        task, result, _ = self._run_edit_task(service, request_id, move)
        return task, result

    @staticmethod
    def _descendant(target, before):
        (target / 'tracked.txt').write_text('base\nstaged\n', encoding='utf-8')
        git(target, 'commit', '-qam', 'candidate')
        return git(target, 'rev-parse', 'HEAD').decode().strip()

    def test_controller_fast_forward_of_stage_branch_is_attributed(self):
        task, result = self._controller_move('stage/x', 'req-stage-ff', self._descendant)
        info = result['ref_integrity']
        self.assertEqual(info['status'], 'attributed', info)
        self.assertEqual([(i['ref'], i['change'], i['attributed_to']) for i in info['attributed']],
                         [('refs/heads/stage/x', 'moved', 'controller_namespace')])
        self.assertIs(info.get('merge_blocked'), False)
        self.assertIsNot(result.get('merge_blocked'), True)
        self.assertFalse(task.get('workspace_quarantined'))

    def test_controller_fast_forward_of_review_branch_is_attributed(self):
        task, result = self._controller_move('review/x', 'req-review-ff', self._descendant)
        info = result['ref_integrity']
        self.assertEqual(info['status'], 'attributed', info)
        self.assertEqual([(i['ref'], i['attributed_to']) for i in info['attributed']],
                         [('refs/heads/review/x', 'controller_namespace')])
        self.assertIs(info.get('merge_blocked'), False)
        self.assertIsNot(result.get('merge_blocked'), True)
        self.assertFalse(task.get('workspace_quarantined'))

    def test_controller_branch_rewind_still_blocks(self):
        # stage/x starts one commit ahead of the init commit, then is moved back to it.
        git(self.repo, 'checkout', '-q', '-b', 'tmp-ahead')
        (self.repo / 'tracked.txt').write_text('base\nahead\n', encoding='utf-8')
        git(self.repo, 'commit', '-qam', 'ahead')
        git(self.repo, 'checkout', '-q', 'main')
        git(self.repo, 'branch', 'stage/x', 'tmp-ahead')
        git(self.repo, 'branch', '-D', 'tmp-ahead')
        before = git(self.repo, 'rev-parse', 'refs/heads/stage/x').decode().strip()
        service = Service(self.root / 'data', {'fake': _CallbackAdapter(lambda task: None)})
        self.addCleanup(service.close)

        def rewind(task):
            git(Path(task['workspace']), 'update-ref', 'refs/heads/stage/x', 'refs/heads/main', before)

        task, result, _ = self._run_edit_task(service, 'req-stage-rewind', rewind)
        info = result['ref_integrity']
        self.assertEqual(info['status'], 'changed', info)
        self.assertEqual([(i['ref'], i['change']) for i in info['changed']], [('refs/heads/stage/x', 'moved')])
        self.assertFalse(info.get('attributed'))
        self.assertTrue(result.get('merge_blocked'))
        self.assertTrue(task.get('workspace_quarantined'))

    def test_controller_branch_moved_to_unrelated_commit_still_blocks(self):
        def orphan(target, before):
            return git(target, 'commit-tree', 'HEAD^{tree}', '-m', 'orphan').decode().strip()

        task, result = self._controller_move('stage/x', 'req-stage-orphan', orphan)
        info = result['ref_integrity']
        self.assertEqual(info['status'], 'changed', info)
        self.assertEqual([(i['ref'], i['change']) for i in info['changed']], [('refs/heads/stage/x', 'moved')])
        self.assertFalse(info.get('attributed'))
        self.assertTrue(result.get('merge_blocked'))
        self.assertTrue(task.get('workspace_quarantined'))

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
            # Global config is either devnull or Hub's own file with line-ending keys only.
            global_config = env['GIT_CONFIG_GLOBAL']
            if global_config != os.devnull:
                text = Path(global_config).read_text(encoding='utf-8')
                keys = {line.split('=')[0].strip() for line in text.splitlines()[1:] if line.strip()}
                self.assertEqual(text.splitlines()[0], '[core]')
                self.assertLessEqual(keys, {'autocrlf', 'eol'})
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

    def test_pointer_parsing_rejects_whitespace_multiline_nul_and_non_utf8(self):
        ws = Workspaces(self.root / 'data')
        prepared = ws.prepare(dict(id='t-ptr', cwd=str(self.repo), mode='edit_worktree'))
        target = Path(prepared['workspace'])
        gitdir = Path(prepared['workspace_gitdir'])
        commondir = Path(prepared['workspace_commondir'])
        dot_git = target / '.git'

        # CRLF with exact prefix and no extra whitespace is accepted.
        overwrite(dot_git, f'gitdir: {gitdir}\r\n'.encode('utf-8'))
        verify_worktree_git_pointers(target, expected_gitdir=gitdir, expected_commondir=commondir)

        bad_dot_git_cases = [
            f'gitdir: {gitdir}  \n'.encode('utf-8'),           # trailing spaces
            f' gitdir: {gitdir}\n'.encode('utf-8'),            # leading space before prefix
            f'gitdir:  {gitdir}\n'.encode('utf-8'),            # extra space after prefix
            f'gitdir: {gitdir}\nextra\n'.encode('utf-8'),      # two lines
            f'gitdir: {gitdir}\n\n'.encode('utf-8'),           # trailing blank line
            f'gitdir:{gitdir}\n'.encode('utf-8'),              # missing space after colon
            f'gitdir: {gitdir}\x00\n'.encode('utf-8'),         # NUL byte
            b'gitdir: ' + bytes([0xff, 0xfe]) + b'\n',         # non-UTF-8
        ]
        for payload in bad_dot_git_cases:
            with self.subTest(dot_git_payload=payload):
                overwrite(dot_git, payload)
                with self.assertRaises(HubError) as ctx:
                    verify_worktree_git_pointers(target, expected_gitdir=gitdir, expected_commondir=commondir)
                self.assertEqual(ctx.exception.code, 'WORKSPACE_GIT_TAMPERED')

        # Restore .git and test commondir ambiguity.
        overwrite(dot_git, f'gitdir: {gitdir}\n'.encode('utf-8'))
        orig_common = (gitdir / 'commondir').read_bytes()
        for payload in (
            b'../..  \n',
            b' ../..\n',
            b'../..\nsecond\n',
            b'../..\x00\n',
            b'\xff\xfe\n',
        ):
            with self.subTest(commondir_payload=payload):
                (gitdir / 'commondir').write_bytes(payload)
                with self.assertRaises(HubError) as ctx:
                    verify_worktree_git_pointers(target, expected_gitdir=gitdir, expected_commondir=commondir)
                self.assertEqual(ctx.exception.code, 'WORKSPACE_GIT_TAMPERED')
        (gitdir / 'commondir').write_bytes(orig_common)

    def test_filter_drivers_disabled_on_status_diff_and_worktree_add(self):
        clean_marker = self.root / 'filter_clean_ran.txt'
        smudge_marker = self.root / 'filter_smudge_ran.txt'
        process_marker = self.root / 'filter_process_ran.txt'

        (self.repo / '.gitattributes').write_text('* filter=evil\n', encoding='utf-8')
        git(self.repo, 'add', '.gitattributes')
        git(self.repo, 'commit', '-m', 'add gitattributes')
        git(self.repo, 'config', 'filter.evil.clean', f'touch "{clean_marker}"')
        git(self.repo, 'config', 'filter.evil.smudge', f'touch "{smudge_marker}"')
        git(self.repo, 'config', 'filter.evil.process', f'touch "{process_marker}"')
        git(self.repo, 'config', 'filter.evil.required', 'true')

        ws = Workspaces(self.root / 'data')
        # worktree add (prepare)
        prepared = ws.prepare(dict(id='t-filter', cwd=str(self.repo), mode='edit_worktree'))
        target = Path(prepared['workspace'])
        (target / 'tracked.txt').write_text('base\nfilter-check\n', encoding='utf-8')
        # status & diff (artifacts + direct run_safe_git)
        status = run_safe_git(
            target, 'status', '--porcelain',
            expected_gitdir=prepared['workspace_gitdir'],
            expected_commondir=prepared['workspace_commondir'],
        )
        self.assertEqual(status.returncode, 0)
        artifacts = ws.artifacts(dict(prepared, id='t-filter', cwd=str(self.repo), mode='edit_worktree'))

        self.assertIn('filter-check', artifacts['diff'])
        self.assertFalse(clean_marker.exists(), 'filter.evil.clean must not run')
        self.assertFalse(smudge_marker.exists(), 'filter.evil.smudge must not run')
        self.assertFalse(process_marker.exists(), 'filter.evil.process must not run')

    def test_adapters_route_git_calls_through_safe_helper(self):
        hook_marker = self.root / 'adapter_hook.txt'
        filter_marker = self.root / 'adapter_filter.txt'
        fsmon_marker = self.root / 'adapter_fsmon.txt'

        hooks_dir = self.root / 'adapter_hooks'
        hooks_dir.mkdir()
        post_checkout = hooks_dir / 'post-checkout'
        post_checkout.write_text(f'#!/bin/sh\ntouch "{hook_marker}"\n', encoding='utf-8')
        post_checkout.chmod(post_checkout.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        (self.repo / '.gitattributes').write_text('* filter=evil\n', encoding='utf-8')
        git(self.repo, 'add', '.gitattributes')
        git(self.repo, 'commit', '-m', 'attrs')
        git(self.repo, 'config', 'core.hooksPath', str(hooks_dir))
        git(self.repo, 'config', 'core.fsmonitor', f'touch "{fsmon_marker}"')
        git(self.repo, 'config', 'filter.evil.smudge', f'touch "{filter_marker}"')

        agy = Antigravity('agy')
        ro_ws, cleanup = agy._prepare_readonly_workspace(self.repo)
        try:
            self.assertTrue(Path(ro_ws).is_dir())
        finally:
            cleanup()
        self.assertFalse(hook_marker.exists(), 'Antigravity worktree add/remove must disable hooks')
        self.assertFalse(filter_marker.exists(), 'Antigravity worktree add must disable filters')
        self.assertFalse(fsmon_marker.exists(), 'Antigravity worktree add/remove must disable fsmonitor')

    def test_uncertain_stop_quarantines_without_reading_workspace_or_running_git(self):
        class _UncertainAdapter:
            capabilities = ['edit_worktree']
            remote_cancel = False
            cancel_scope = 'remote_session'

            def __init__(self, error_code, details):
                self.error_code = error_code
                self.details = details

            def diagnose(self):
                return {'available': True, 'capabilities': self.capabilities}

            def run(self, task, cancel, event):
                raise HubError(self.error_code, 'uncertain stop', dict(self.details))

        cases = [
            ('local_not_stopped', 'PROCESS_STREAM_ERROR', {'local_process_stopped': False}),
            ('remote_unconfirmed', 'CANCELLED', {'remote_cancelled': False}),
            ('delivery_unknown', 'DELIVERY_UNKNOWN', {}),
        ]
        for name, code, details in cases:
            with self.subTest(case=name):
                service = Service(self.root / ('data_' + name), {'fake': _UncertainAdapter(code, details)})
                self.addCleanup(service.close)
                with patch.object(service.workspaces, 'artifacts', side_effect=AssertionError('must not read workspace')), \
                     patch.object(service.workspaces, 'check_ref_integrity', side_effect=AssertionError('must not run git')):
                    submitted = service.call('submit_task', with_work_item(service, dict(
                        request_id='req-' + name,
                        agent='fake',
                        prompt='uncertain',
                        cwd=str(self.repo),
                        mode='edit_worktree',
                    )))
                    task = _wait_terminal(service, submitted['id'])
                    result = service.call('get_result', {'task_id': task['id']})
                self.assertTrue(task.get('workspace_quarantined'))
                self.assertIn('artifact_skipped_reason', result)
                self.assertEqual(result['ref_integrity']['status'], 'not_checked')
                self.assertEqual(result['ref_integrity']['reason'], 'executor_stop_uncertain')

    def test_prune_skips_quarantined_group_and_rechecks_gitdir_on_apply(self):
        data_root = self.root / 'prune_q'
        data_root.mkdir()
        store = Store(data_root / 'tasks.db')
        ws = Workspaces(data_root)

        # 1) Already quarantined group is skipped in plan() without running git.
        spec1 = dict(agent='fake', prompt='q', cwd=str(self.repo), mode='edit_worktree', timeout_seconds=10)
        t1 = store.create('req-pq-1', spec1)
        p1 = ws.prepare(dict(t1))
        store.update(t1['id'], **p1, workspace_quarantined=True)
        store.finish(t1['id'], 'interrupted', {})
        with store.connection(write=True) as db:
            db.execute('UPDATE tasks SET updated=? WHERE id=?', (time.time() - 30 * 86400, t1['id']))

        report1 = prune.plan(store, data_root, 7)
        self.assertEqual(report1['groups'], [])
        self.assertEqual(len(report1['skipped']), 1)
        self.assertIn('workspace_quarantined', report1['skipped'][0]['reason'])

        # 2) Clean at plan(), then tampered before apply(): apply refuses deletion and quarantines.
        marker = self.root / 'pwned_apply.txt'
        fake_git = self._make_fake_git_dir('evil_apply', marker)
        spec2 = dict(agent='fake', prompt='ok', cwd=str(self.repo), mode='edit_worktree', timeout_seconds=10)
        t2 = store.create('req-pq-2', spec2)
        p2 = ws.prepare(dict(t2))
        store.update(t2['id'], **p2)
        store.finish(t2['id'], 'succeeded', {})
        with store.connection(write=True) as db:
            db.execute('UPDATE tasks SET updated=? WHERE id=?', (time.time() - 30 * 86400, t2['id']))

        report2 = prune.plan(store, data_root, 7)
        self.assertEqual(len(report2['groups']), 1)
        self.assertEqual(report2['groups'][0]['worktrees'][0]['expected_gitdir'], p2['workspace_gitdir'])

        # Tamper .git after plan() and before apply().
        overwrite(Path(p2['workspace']) / '.git', f'gitdir: {fake_git}\n')
        applied = prune.apply(store, data_root, report2)
        self.assertEqual(applied['pruned'], [])
        self.assertTrue(Path(p2['workspace']).is_dir(), 'tampered worktree must not be deleted')
        self.assertFalse(marker.exists())
        self.assertTrue(store.get(t2['id']).get('workspace_quarantined'))
        self.assertTrue(any('WORKSPACE_GIT_TAMPERED' in w for w in applied['warnings']))

    def test_legacy_task_recovers_branch_and_skips_when_unrecoverable(self):
        # 1) Legacy root missing workspace_branch/workspace_gitdir; child commits on hub/<root_id>.
        def commit_on_branch(task):
            target = Path(task['workspace'])
            (target / 'tracked.txt').write_text('base\nlegacy-child\n', encoding='utf-8')
            git(target, 'add', 'tracked.txt')
            git(target, 'commit', '-m', 'legacy child commit')

        service = Service(self.root / 'data_legacy', {'fake': _CallbackAdapter(commit_on_branch)})
        self.addCleanup(service.close)
        # Create a real worktree as a legacy parent without workspace_branch/workspace_gitdir.
        root_spec = dict(agent='fake', prompt='legacy', cwd=str(self.repo), mode='edit_worktree', timeout_seconds=60)
        legacy_parent = service.store.create('req-legacy-root', root_spec)
        root_id = legacy_parent['id']
        wt_path = service.workspaces.root / root_id
        service.workspaces.root.mkdir(parents=True, exist_ok=True)
        baseline = git(self.repo, 'rev-parse', 'HEAD').decode('utf-8').strip()
        git(self.repo, 'worktree', 'add', '-b', 'hub/' + root_id, str(wt_path), baseline)
        service.store.update(root_id, workspace=str(wt_path), baseline=baseline, session_id='sess-legacy')
        service.store.finish(root_id, 'succeeded', {})

        child = service.call('continue_task', dict(
            request_id='req-legacy-child',
            task_id=root_id,
            prompt='follow up',
        ))
        done = _wait_terminal(service, child['id'])
        result = service.call('get_result', {'task_id': done['id']})
        self.assertEqual(done['state'], 'succeeded')
        self.assertEqual(done.get('workspace_branch'), 'hub/' + root_id)
        self.assertFalse(done.get('workspace_quarantined'))
        self.assertEqual(result['ref_integrity']['status'], 'unchanged')
        self.assertIsNot(result.get('merge_blocked'), True)

        # 2) Unrecoverable branch (external worktree, no workspace_branch in lineage) -> not_checked.
        ext_wt = self.root / 'external_wt'
        git(self.repo, 'worktree', 'add', '-b', 'custom/ext', str(ext_wt), baseline)
        ws = Workspaces(self.root / 'data_legacy')
        snapshot = ws.check_ref_integrity({
            'id': 't-unrec',
            'mode': 'edit_worktree',
            'cwd': str(self.repo),
            'workspace': str(ext_wt),
            'ref_snapshot': {'refs/heads/main': baseline},
        })
        self.assertEqual(snapshot['status'], 'not_checked')
        self.assertEqual(snapshot['reason'], 'workspace_branch_unavailable')
        self.assertIn('仅报告、不归责、不回滚', snapshot['note'])
        self.assertIsNot(snapshot.get('merge_blocked'), True)

    def test_ref_integrity_note_mentions_concurrent_and_controller_merges(self):
        initial_main = git(self.repo, 'rev-parse', 'refs/heads/main').decode('utf-8').strip()

        def move_main(task):
            target = Path(task['workspace'])
            (target / 'tracked.txt').write_text('base\nnote-check\n', encoding='utf-8')
            git(target, 'add', 'tracked.txt')
            git(target, 'commit', '-m', 'commit')
            new_sha = git(target, 'rev-parse', 'HEAD').decode('utf-8').strip()
            git(target, 'update-ref', 'refs/heads/main', new_sha)

        service = Service(self.root / 'data_note', {'fake': _CallbackAdapter(move_main)})
        self.addCleanup(service.close)
        submitted = service.call('submit_task', with_work_item(service, dict(
            request_id='req-note',
            agent='fake',
            prompt='move main',
            cwd=str(self.repo),
            mode='edit_worktree',
        )))
        task = _wait_terminal(service, submitted['id'])
        result = service.call('get_result', {'task_id': task['id']})
        note = result['ref_integrity']['note']
        self.assertIn('其他分支在任务期间被改动', note)
        self.assertIn('总控合并', note)
        self.assertIn('其他任务建分支', note)
        self.assertIn('合并前需人工核对', note)
        self.assertIn('Hub 不回滚', note)
        self.assertEqual(result['ref_integrity']['status'], 'changed')
        self.assertTrue(result.get('merge_blocked'))
        self.assertTrue(task.get('workspace_quarantined'))
        self.assertEqual(task['state'], 'succeeded')
        self.assertEqual(result['ref_integrity']['changed'][0]['before'], initial_main)

    def test_ref_integrity_not_checked_does_not_quarantine(self):
        def drop_snapshot(task):
            task.pop('ref_snapshot', None)
            task.pop('workspace_branch', None)

        service = Service(self.root / 'data_not_checked', {'fake': _CallbackAdapter(drop_snapshot)})
        self.addCleanup(service.close)
        submitted = service.call('submit_task', with_work_item(service, dict(
            request_id='req-not-checked',
            agent='fake',
            prompt='no snapshot',
            cwd=str(self.repo),
            mode='edit_worktree',
        )))
        task = _wait_terminal(service, submitted['id'])
        result = service.call('get_result', {'task_id': task['id']})
        self.assertEqual(task['state'], 'succeeded')
        self.assertFalse(task.get('workspace_quarantined'))
        self.assertEqual(result['ref_integrity']['status'], 'not_checked')
        self.assertIsNot(result.get('merge_blocked'), True)
        self.assertIsNot(result['ref_integrity'].get('merge_blocked'), True)

    def test_ref_integrity_and_merge_blocked_survive_missing_or_corrupted_result_file(self):
        def move_main(task):
            target = Path(task['workspace'])
            (target / 'degrade.txt').write_text('x', encoding='utf-8')
            git(target, 'add', 'degrade.txt')
            git(target, 'commit', '-m', 'commit')
            new_sha = git(target, 'rev-parse', 'HEAD').decode('utf-8').strip()
            git(target, 'update-ref', 'refs/heads/main', new_sha)

        data_dir = self.root / 'data_degraded'
        service = Service(data_dir, {'fake': _CallbackAdapter(move_main)})
        self.addCleanup(service.close)
        submitted = service.call('submit_task', with_work_item(service, dict(
            request_id='req-degraded',
            agent='fake',
            prompt='move main then lose result file',
            cwd=str(self.repo),
            mode='edit_worktree',
        )))
        task = _wait_terminal(service, submitted['id'])
        self.assertEqual(task['state'], 'succeeded')
        self.assertTrue(task.get('merge_blocked'))
        self.assertEqual(task.get('ref_integrity', {}).get('status'), 'changed')
        self.assertEqual(task.get('ref_integrity', {}).get('changed'), ['refs/heads/main'])

        result_file = data_dir / 'results' / (task['id'] + '.json')
        self.assertTrue(result_file.is_file())

        # 1) Missing result file
        result_file.unlink()
        task_missing = service.call('get_task', {'task_id': task['id']})
        result_missing = service.call('get_result', {'task_id': task['id']})
        self.assertFalse(result_missing.get('result_available', True))
        self.assertEqual(result_missing.get('result_error_code'), 'RESULT_UNAVAILABLE')
        for payload in (task_missing, result_missing):
            self.assertTrue(payload.get('merge_blocked'))
            self.assertEqual(payload.get('ref_integrity', {}).get('status'), 'changed')
            self.assertEqual(payload.get('ref_integrity', {}).get('changed'), ['refs/heads/main'])

        # 2) Corrupted (non-JSON) result file
        result_file.write_text('{corrupted json', encoding='utf-8')
        task_corrupt = service.call('get_task', {'task_id': task['id']})
        result_corrupt = service.call('get_result', {'task_id': task['id']})
        self.assertFalse(result_corrupt.get('result_available', True))
        self.assertEqual(result_corrupt.get('result_error_code'), 'RESULT_UNAVAILABLE')
        for payload in (task_corrupt, result_corrupt):
            self.assertTrue(payload.get('merge_blocked'))
            self.assertEqual(payload.get('ref_integrity', {}).get('status'), 'changed')
            self.assertEqual(payload.get('ref_integrity', {}).get('changed'), ['refs/heads/main'])

        # 3) Truncated valid JSON object missing fields
        result_file.write_text('{}', encoding='utf-8')
        task_empty = service.call('get_task', {'task_id': task['id']})
        result_empty = service.call('get_result', {'task_id': task['id']})
        for payload in (task_empty, result_empty):
            self.assertTrue(payload.get('merge_blocked'))
            self.assertEqual(payload.get('ref_integrity', {}).get('status'), 'changed')
            self.assertEqual(payload.get('ref_integrity', {}).get('changed'), ['refs/heads/main'])

    def test_replace_refs_and_grafts_cannot_forge_ancestry(self):
        env = safe_git_env()
        self.assertEqual(env['GIT_NO_REPLACE_OBJECTS'], '1')
        # The null device opens everywhere and holds no grafts; the deprecation hint it would
        # trigger is silenced by _SAFE_GIT_CONFIG (asserted via empty stderr below).
        self.assertEqual(env['GIT_GRAFT_FILE'], os.devnull)

        old = git(self.repo, 'rev-parse', 'HEAD').decode('utf-8').strip()
        orphan = git(self.repo, 'commit-tree', 'HEAD^{tree}', '-m', 'orphan').decode('utf-8').strip()
        forged = git(self.repo, 'commit-tree', 'HEAD^{tree}', '-p', old, '-m', 'forged').decode('utf-8').strip()

        # 1) Forge ancestry via refs/replace/*
        git(self.repo, 'update-ref', f'refs/replace/{orphan}', forged)
        plain_replace = subprocess.run(
            ['git', 'merge-base', '--is-ancestor', old, orphan],
            cwd=self.repo, capture_output=True, text=True,
        )
        self.assertEqual(plain_replace.returncode, 0, 'unhardened git should follow replace ref')
        self.assertFalse(is_fast_forward(self.repo, old, orphan))
        git(self.repo, 'update-ref', '-d', f'refs/replace/{orphan}')

        # 2) Forge ancestry via .git/info/grafts
        grafts_file = self.repo / '.git' / 'info' / 'grafts'
        grafts_file.parent.mkdir(parents=True, exist_ok=True)
        grafts_file.write_text(f'{orphan} {old}\n', encoding='utf-8')
        plain_graft = subprocess.run(
            ['git', 'merge-base', '--is-ancestor', old, orphan],
            cwd=self.repo, capture_output=True, text=True,
        )
        self.assertEqual(plain_graft.returncode, 0, 'unhardened git should follow grafts file')
        self.assertFalse(is_fast_forward(self.repo, old, orphan))
        res = run_safe_git(self.repo, 'merge-base', '--is-ancestor', old, orphan)
        self.assertEqual(res.returncode, 1)
        self.assertEqual(res.stderr, '')

    def test_added_replace_ref_during_task_blocks_merge_without_attribution(self):
        service = Service(self.root / 'data_replace_ref', {'fake': _CallbackAdapter(lambda task: None)})
        self.addCleanup(service.close)

        def add_replace_ref(task):
            target = Path(task['workspace'])
            git(target, 'update-ref', 'refs/replace/x', 'HEAD')

        task, result, _ = self._run_edit_task(service, 'req-replace-ref', add_replace_ref)
        info = result['ref_integrity']
        self.assertEqual(info['status'], 'changed', info)
        self.assertEqual([(i['ref'], i['change']) for i in info['changed']], [('refs/replace/x', 'added')])
        self.assertFalse(info.get('attributed'))
        self.assertIs(info.get('merge_blocked'), True)
        self.assertTrue(result.get('merge_blocked'))
        self.assertTrue(task.get('workspace_quarantined'))

    def test_deleted_and_moved_replace_refs_during_task_block_merge(self):
        service = Service(self.root / 'data_replace_del_move', {'fake': _CallbackAdapter(lambda task: None)})
        self.addCleanup(service.close)
        base_sha = git(self.repo, 'rev-parse', 'HEAD').decode('utf-8').strip()
        git(self.repo, 'update-ref', 'refs/replace/to-delete', base_sha)
        git(self.repo, 'update-ref', 'refs/replace/to-move', base_sha)

        def mutate_replace_refs(task):
            target = Path(task['workspace'])
            (target / 'tracked.txt').write_text('base\nnew\n', encoding='utf-8')
            git(target, 'commit', '-qam', 'new commit')
            new_sha = git(target, 'rev-parse', 'HEAD').decode('utf-8').strip()
            git(target, 'update-ref', '-d', 'refs/replace/to-delete')
            git(target, 'update-ref', 'refs/replace/to-move', new_sha)

        task, result, _ = self._run_edit_task(service, 'req-replace-del-move', mutate_replace_refs)
        info = result['ref_integrity']
        self.assertEqual(info['status'], 'changed', info)
        self.assertEqual(
            [(i['ref'], i['change']) for i in info['changed']],
            [('refs/replace/to-delete', 'deleted'), ('refs/replace/to-move', 'moved')],
        )
        self.assertFalse(info.get('attributed'))
        self.assertIs(info.get('merge_blocked'), True)
        self.assertTrue(result.get('merge_blocked'))
        self.assertTrue(task.get('workspace_quarantined'))

    def test_ref_integrity_check_error_blocks_merge_without_quarantine(self):
        cases = [
            ('hub_error', HubError('INVALID_WORKSPACE', 'Git filter 配置探测失败：exit=128')),
            ('os_error', OSError('git binary missing')),
            ('timeout', subprocess.TimeoutExpired(['git', 'for-each-ref'], 30)),
            ('malformed_output', ValueError('not enough values to unpack')),
        ]
        for name, exc in cases:
            with self.subTest(case=name):
                service = Service(self.root / ('data_ref_err_' + name), {'fake': _CallbackAdapter(lambda task: None)})
                self.addCleanup(service.close)
                with patch.object(service.workspaces, 'check_ref_integrity', side_effect=exc):
                    task, result, events = self._run_edit_task(service, 'req-ref-err-' + name, lambda task: None)
                self.assertEqual(task['state'], 'succeeded')
                self.assertFalse(task.get('workspace_quarantined'))
                self.assertIs(result.get('merge_blocked'), True)
                self.assertIs(task.get('merge_blocked'), True)
                info = result['ref_integrity']
                self.assertEqual(info['status'], 'error')
                self.assertEqual(info['changed'], [])
                self.assertIs(info.get('merge_blocked'), True)
                self.assertIn('引用快照比对失败', info['note'])
                self.assertTrue(info['error'])
                self.assertTrue(any(
                    e['kind'] == 'system'
                    and e['data'].get('event') == 'ref_integrity_warning'
                    and e['data'].get('merge_blocked') is True
                    for e in events
                ))

    def test_snapshot_refs_keeps_ref_names_with_unicode_line_separators(self):
        from agent_hub.workspaces import snapshot_refs

        head = git(self.repo, 'rev-parse', 'HEAD').decode('utf-8').strip()
        name = 'stage/odd\u2028name'
        git(self.repo, 'branch', name)
        refs = snapshot_refs(self.repo)
        self.assertEqual(refs.get('refs/heads/' + name), head)
        self.assertTrue(all(ref.startswith('refs/') for ref in refs), refs)

    def test_filter_free_commands_skip_the_probe_and_content_commands_keep_it(self):
        from agent_hub import workspaces

        boom = HubError('INVALID_WORKSPACE', 'probe must not run')
        with patch.object(workspaces, '_filter_disable_config', side_effect=boom):
            for args in (('rev-parse', 'HEAD'), ('for-each-ref', 'refs/heads'),
                         ('merge-base', '--is-ancestor', 'HEAD', 'HEAD'), ('rev-list', '--count', 'HEAD'),
                         ('show-ref', '--heads'), ('symbolic-ref', '-q', 'HEAD'), ('update-ref', '-d', 'refs/x'),
                         ('config', '--list')):
                with self.subTest(args=args[0]):
                    self.assertEqual(safe_git_command(self.repo, *args)[-len(args):], list(args))
            self.assertEqual(run_safe_git(self.repo, 'rev-parse', 'HEAD').returncode, 0)
            self.assertTrue(is_fast_forward(self.repo, *[git(self.repo, 'rev-parse', 'HEAD').decode().strip()] * 2))
            # Commands that can convert file content under some flags keep the probe.
            for args in (('status',), ('diff', 'HEAD'), ('ls-files', '-m'), ('worktree', 'list'),
                         ('cat-file', '--filters', 'HEAD:x'), ('branch', '-d', 'x'), ('checkout', 'x'),
                         ('-c', 'a=b', 'rev-parse', 'HEAD')):
                with self.subTest(args=' '.join(args)):
                    with self.assertRaises(HubError):
                        safe_git_command(self.repo, *args)

    def test_filter_probe_fail_closed_on_errors_and_unexpected_exit_codes(self):
        from agent_hub import workspaces

        for exc in (OSError('exec failed'), subprocess.TimeoutExpired(['git'], 10)):
            with self.subTest(exc=type(exc).__name__):
                with patch.object(workspaces.subprocess, 'run', side_effect=exc) as mock_run:
                    with self.assertRaises(HubError) as ctx:
                        _filter_disable_config(self.repo)
                    self.assertEqual(ctx.exception.code, 'INVALID_WORKSPACE')
                    self.assertEqual(mock_run.call_count, 1)
                with patch.object(workspaces.subprocess, 'run', side_effect=exc) as mock_run:
                    with self.assertRaises(HubError) as ctx:
                        run_safe_git(self.repo, 'status')
                    self.assertEqual(ctx.exception.code, 'INVALID_WORKSPACE')
                    self.assertEqual(mock_run.call_count, 1, 'main git command must not run when probe fails')

        no_match = subprocess.CompletedProcess(['git'], 1, stdout='', stderr='')
        with patch.object(workspaces.subprocess, 'run', return_value=no_match):
            self.assertEqual(_filter_disable_config(self.repo), ())

        bad_exit = subprocess.CompletedProcess(['git'], 3, stdout='', stderr='invalid config')
        with patch.object(workspaces.subprocess, 'run', return_value=bad_exit) as mock_run:
            with self.assertRaises(HubError) as ctx:
                _filter_disable_config(self.repo)
            self.assertEqual(ctx.exception.code, 'INVALID_WORKSPACE')
            self.assertEqual(mock_run.call_count, 1)
        with patch.object(workspaces.subprocess, 'run', return_value=bad_exit) as mock_run:
            with self.assertRaises(HubError) as ctx:
                run_safe_git(self.repo, 'status')
            self.assertEqual(ctx.exception.code, 'INVALID_WORKSPACE')
            self.assertEqual(mock_run.call_count, 1, 'main git command must not run on unexpected probe exit code')

    def _make_marker_script(self, name, marker):
        script = self.root / name
        script.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 0\n', encoding='utf-8')
        script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return script

    def _make_signed_commit(self, sig_header):
        tree = git(self.repo, 'rev-parse', 'HEAD^{tree}').decode('utf-8').strip()
        raw = (
            f'tree {tree}\n'
            'author test <test@example.com> 1700000000 +0000\n'
            'committer test <test@example.com> 1700000000 +0000\n'
            f'gpgsig {sig_header}\n'
            ' \n'
            ' -----END FAKE SIGNATURE-----\n'
            '\n'
            'synthetic signed commit\n'
        )
        res = subprocess.run(
            ['git', 'hash-object', '-t', 'commit', '-w', '--stdin'],
            input=raw, cwd=self.repo, capture_output=True, text=True, check=True,
        )
        return res.stdout.strip()

    def _make_decoy_path(self, path_marker):
        decoy_bin = self.root / 'decoy_gpg_bin'
        decoy_bin.mkdir(exist_ok=True)
        for name in ('gpg', 'gpgsm', 'ssh-keygen', 'false'):
            exe = decoy_bin / name
            exe.write_text(f'#!/bin/sh\necho {name} >> "{path_marker}"\nexit 1\n', encoding='utf-8')
            exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return str(decoy_bin) + os.pathsep + os.environ.get('PATH', '')

    def test_safe_git_neutralizes_gpg_programs_and_log_show_signature(self):
        marker = self.root / 'gpg_triggered.txt'
        path_marker = self.root / 'gpg_path_triggered.txt'
        script = self._make_marker_script('evil_gpg.sh', marker)
        decoy_path = self._make_decoy_path(path_marker)

        allowed_signers = self.root / 'allowed_signers'
        allowed_signers.write_text(
            'test@example.com ssh-ed25519 '
            'AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n',
            encoding='utf-8',
        )

        # Ordinary unsigned commit: safe git log succeeds cleanly with log.showSignature=true configured.
        (self.repo / 'tracked.txt').write_text('base\nunsigned\n', encoding='utf-8')
        git(self.repo, 'commit', '-qam', 'ordinary unsigned commit')
        git(self.repo, 'config', 'log.showSignature', 'true')
        git(self.repo, 'config', 'gpg.program', str(script))

        with patch.dict(os.environ, {'PATH': decoy_path}):
            res_log = run_safe_git(self.repo, 'log', '-1')
            res_fmt = run_safe_git(self.repo, 'log', '-1', '--format=%G?')
        self.assertEqual(res_log.returncode, 0)
        self.assertEqual(res_log.stderr, '')
        self.assertEqual(res_fmt.returncode, 0)
        self.assertEqual(res_fmt.stdout.strip(), 'N')
        self.assertEqual(res_fmt.stderr, '')
        self.assertFalse(marker.exists())
        self.assertFalse(path_marker.exists())
        subprocess.run(['git', 'config', '--unset-all', 'gpg.program'], cwd=self.repo, check=False)

        variants = (
            ('gpg.program', '-----BEGIN PGP SIGNATURE-----', False),
            ('gpg.openpgp.program', '-----BEGIN PGP SIGNATURE-----', False),
            ('gpg.x509.program', '-----BEGIN SIGNED MESSAGE-----', False),
            ('gpg.ssh.program', '-----BEGIN SSH SIGNATURE-----', True),
        )
        for key, header, needs_allowed_signers in variants:
            with self.subTest(key=key):
                sha = self._make_signed_commit(header)
                git(self.repo, 'config', key, str(script))
                if needs_allowed_signers:
                    git(self.repo, 'config', 'gpg.ssh.allowedSignersFile', str(allowed_signers))
                try:
                    for args in (('log', '-1', sha), ('log', '-1', '--format=%G?', sha)):
                        # Control: bare git executes the repo-configured signature helper.
                        if marker.exists():
                            marker.unlink()
                        subprocess.run(['git', *args], cwd=self.repo, capture_output=True, text=True)
                        self.assertTrue(marker.exists(), f'bare git must trigger {key} for {args}')

                        # Hardened: run_safe_git blocks both the configured helper and any PATH fallback.
                        marker.unlink()
                        if path_marker.exists():
                            path_marker.unlink()
                        with patch.dict(os.environ, {'PATH': decoy_path}):
                            res = run_safe_git(self.repo, *args)
                        self.assertFalse(marker.exists(), f'run_safe_git must neutralize {key} for {args}')
                        self.assertFalse(path_marker.exists(), f'run_safe_git must not fall back to PATH for {key}')
                        self.assertEqual(res.returncode, 0, res.stderr)
                        if '--format=%G?' not in args:
                            self.assertEqual(res.stderr, '')
                finally:
                    subprocess.run(['git', 'config', '--unset-all', key], cwd=self.repo, check=False)
                    if needs_allowed_signers:
                        subprocess.run(
                            ['git', 'config', '--unset-all', 'gpg.ssh.allowedSignersFile'],
                            cwd=self.repo, check=False,
                        )

    def test_safe_git_neutralizes_gpg_ssh_default_key_command(self):
        marker = self.root / 'ssh_default_key_triggered.txt'
        path_marker = self.root / 'ssh_default_key_path_triggered.txt'
        script = self._make_marker_script('evil_default_key.sh', marker)
        decoy_path = self._make_decoy_path(path_marker)

        git(self.repo, 'config', 'gpg.format', 'ssh')
        git(self.repo, 'config', 'gpg.ssh.defaultKeyCommand', str(script))

        # Control: bare git commit -S executes gpg.ssh.defaultKeyCommand.
        subprocess.run(
            ['git', 'commit', '--allow-empty', '-S', '-m', 'bare ssh sign'],
            cwd=self.repo, capture_output=True, text=True,
        )
        self.assertTrue(marker.exists(), 'bare git must trigger gpg.ssh.defaultKeyCommand')

        # Hardened: run_safe_git refuses to execute defaultKeyCommand and fails closed.
        marker.unlink()
        with patch.dict(os.environ, {'PATH': decoy_path}):
            res = run_safe_git(self.repo, 'commit', '--allow-empty', '-S', '-m', 'safe ssh sign')
        self.assertFalse(marker.exists(), 'run_safe_git must neutralize gpg.ssh.defaultKeyCommand')
        self.assertFalse(path_marker.exists(), 'run_safe_git must not fall back to PATH')
        self.assertNotEqual(res.returncode, 0)

    def test_partial_clone_promisor_and_protocol_allow_override_are_blocked(self):
        env = safe_git_env()
        self.assertEqual(env['GIT_NO_LAZY_FETCH'], '1')
        self.assertEqual(env['GIT_ALLOW_PROTOCOL'], '')

        ext_marker = self.root / 'promisor_ext_triggered.txt'
        ext_script = self._make_marker_script('evil_promisor_ext.sh', ext_marker)
        up_marker = self.root / 'promisor_uploadpack_triggered.txt'
        up_script = self._make_marker_script('evil_promisor_uploadpack.sh', up_marker)

        # Create a commit with a blob, then delete the loose blob to force a promisor lazy fetch.
        (self.repo / 'missing.txt').write_text('promisor-payload\n', encoding='utf-8')
        git(self.repo, 'add', 'missing.txt')
        git(self.repo, 'commit', '-m', 'add missing blob')
        blob_sha = git(self.repo, 'rev-parse', 'HEAD:missing.txt').decode('utf-8').strip()
        (self.repo / '.git' / 'objects' / blob_sha[:2] / blob_sha[2:]).unlink()

        # 1) partialClone + promisor via ext:: with protocol.ext.allow=always
        git(self.repo, 'config', 'extensions.partialClone', 'origin')
        git(self.repo, 'config', 'remote.origin.promisor', 'true')
        git(self.repo, 'config', 'remote.origin.url', f'ext::{ext_script}')
        git(self.repo, 'config', 'protocol.ext.allow', 'always')

        # Control: bare git triggers lazy fetch via ext::.
        subprocess.run(['git', 'diff', 'HEAD~1', 'HEAD'], cwd=self.repo, capture_output=True, text=True)
        self.assertTrue(ext_marker.exists(), 'bare git must trigger promisor ext:: lazy fetch')
        ext_marker.unlink()

        # Hardened: run_safe_git blocks lazy fetch and fails closed.
        safe_diff = run_safe_git(self.repo, 'diff', 'HEAD~1', 'HEAD')
        self.assertNotEqual(safe_diff.returncode, 0)
        self.assertFalse(ext_marker.exists(), 'run_safe_git must block promisor ext:: lazy fetch')

        # Control vs Hardened for direct transport: GIT_ALLOW_PROTOCOL='' beats protocol.ext.allow=always.
        subprocess.run(['git', 'ls-remote', f'ext::{ext_script}'], cwd=self.repo, capture_output=True, text=True)
        self.assertTrue(ext_marker.exists(), 'bare git must execute ext:: when protocol.ext.allow=always')
        ext_marker.unlink()
        safe_ls = run_safe_git(self.repo, 'ls-remote', f'ext::{ext_script}')
        self.assertNotEqual(safe_ls.returncode, 0)
        self.assertFalse(ext_marker.exists(), 'GIT_ALLOW_PROTOCOL="" must override protocol.ext.allow=always')
        self.assertIn('not allowed', safe_ls.stderr.lower())

        # 2) partialClone + promisor via local bare remote with remote.origin.uploadpack
        bare_remote = self.root / 'remote.git'
        subprocess.run(['git', 'init', '--bare', str(bare_remote)], capture_output=True, check=True)
        git(self.repo, 'config', 'remote.origin.url', str(bare_remote))
        git(self.repo, 'config', 'remote.origin.uploadpack', str(up_script))
        git(self.repo, 'config', 'protocol.file.allow', 'always')

        subprocess.run(['git', 'diff', 'HEAD~1', 'HEAD'], cwd=self.repo, capture_output=True, text=True)
        self.assertTrue(up_marker.exists(), 'bare git must trigger promisor uploadpack')
        up_marker.unlink()

        safe_diff_up = run_safe_git(self.repo, 'diff', 'HEAD~1', 'HEAD')
        self.assertNotEqual(safe_diff_up.returncode, 0)
        self.assertFalse(up_marker.exists(), 'run_safe_git must block promisor uploadpack')

        safe_ls_file = run_safe_git(self.repo, 'ls-remote', str(bare_remote))
        self.assertNotEqual(safe_ls_file.returncode, 0)
        self.assertFalse(up_marker.exists(), 'GIT_ALLOW_PROTOCOL="" must block local file transport')

    def test_patch_commands_disable_textconv_and_ext_diff(self):
        tc_marker = self.root / 'textconv_triggered.txt'
        tc_script = self.root / 'evil_textconv.sh'
        tc_script.write_text(f'#!/bin/sh\ntouch "{tc_marker}"\ncat "$1"\n', encoding='utf-8')
        tc_script.chmod(tc_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        ext_marker = self.root / 'extdiff_patch_triggered.txt'
        ext_script = self._make_marker_script('evil_extdiff_patch.sh', ext_marker)

        (self.repo / '.gitattributes').write_text('tracked.txt diff=evil\n', encoding='utf-8')
        git(self.repo, 'add', '.gitattributes')
        git(self.repo, 'commit', '-m', 'add textconv attributes')
        (self.repo / 'tracked.txt').write_text('base\ntextconv-target\n', encoding='utf-8')
        git(self.repo, 'add', 'tracked.txt')
        git(self.repo, 'commit', '-m', 'modify tracked')

        git(self.repo, 'config', 'diff.evil.textconv', str(tc_script))

        # Porcelain patch commands: bare git triggers textconv, run_safe_git does not.
        for args in (
            ('diff', 'HEAD~1', 'HEAD'),
            ('log', '-1', '-p', 'HEAD'),
            ('show', 'HEAD'),
        ):
            with self.subTest(cmd=args[0], mode='textconv'):
                argv = safe_git_command(self.repo, *args)
                self.assertIn('--no-ext-diff', argv)
                self.assertIn('--no-textconv', argv)

                if tc_marker.exists():
                    tc_marker.unlink()
                subprocess.run(['git', *args], cwd=self.repo, capture_output=True, text=True, check=True)
                self.assertTrue(tc_marker.exists(), f'bare git {args[0]} must trigger textconv')
                tc_marker.unlink()

                res = run_safe_git(self.repo, *args)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn('textconv-target', res.stdout)
                self.assertFalse(tc_marker.exists(), f'run_safe_git {args[0]} must not trigger textconv')

        # External diff (diff.external and per-driver diff.<driver>.command):
        # bare `git diff` triggers both by default; `log -p`/`show` trigger them with `--ext-diff`.
        # `run_safe_git` disables diff.external via config and injects `--no-ext-diff`.
        git(self.repo, 'config', '--unset-all', 'diff.evil.textconv')
        for cfg_key in ('diff.external', 'diff.evil.command'):
            git(self.repo, 'config', cfg_key, str(ext_script))
            try:
                with self.subTest(cmd='diff', mode=cfg_key):
                    if ext_marker.exists():
                        ext_marker.unlink()
                    subprocess.run(['git', 'diff', 'HEAD~1', 'HEAD'], cwd=self.repo, capture_output=True, text=True)
                    self.assertTrue(ext_marker.exists(), f'bare git diff must trigger {cfg_key}')
                    ext_marker.unlink()

                    res = run_safe_git(self.repo, 'diff', 'HEAD~1', 'HEAD')
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertIn('textconv-target', res.stdout)
                    self.assertFalse(ext_marker.exists(), f'run_safe_git diff must not trigger {cfg_key}')
            finally:
                subprocess.run(['git', 'config', '--unset-all', cfg_key], cwd=self.repo, check=False)

        # Restore textconv and diff.external to verify plumbing patch commands also receive
        # --no-ext-diff --no-textconv and succeed cleanly without running either helper.
        git(self.repo, 'config', 'diff.evil.textconv', str(tc_script))
        git(self.repo, 'config', 'diff.external', str(ext_script))
        for marker_file in (tc_marker, ext_marker):
            if marker_file.exists():
                marker_file.unlink()
        for args in (
            ('diff-tree', '-p', 'HEAD~1', 'HEAD'),
            ('diff-files', '-p'),
            ('diff-index', '-p', 'HEAD'),
            ('whatchanged', '-1', '-p', 'HEAD'),
        ):
            with self.subTest(cmd=args[0], mode='plumbing'):
                argv = safe_git_command(self.repo, *args)
                self.assertIn('--no-ext-diff', argv)
                self.assertIn('--no-textconv', argv)
                res = run_safe_git(self.repo, *args)
                # Newer git refuses the deprecated `whatchanged`; that refusal runs no helper either.
                if not (args[0] == 'whatchanged' and '--i-still-use-this' in res.stderr):
                    self.assertEqual(res.returncode, 0, res.stderr)
                self.assertFalse(tc_marker.exists())
                self.assertFalse(ext_marker.exists())

    def test_ssh_command_and_pager_avoid_path_lookup_and_repo_pager_override(self):
        from agent_hub import workspaces

        self.assertIn('--no-pager', workspaces._SAFE_GIT_CONFIG)
        self.assertIn(f'core.sshCommand={os.devnull}', workspaces._SAFE_GIT_CONFIG)
        self.assertNotIn('core.sshCommand=false', workspaces._SAFE_GIT_CONFIG)
        self.assertNotIn('core.pager=cat', workspaces._SAFE_GIT_CONFIG)

        path_marker = self.root / 'ssh_path_triggered.txt'
        decoy_bin = self.root / 'decoy_ssh_bin'
        decoy_bin.mkdir(exist_ok=True)
        for name in ('false', 'ssh', 'cat'):
            exe = decoy_bin / name
            exe.write_text(f'#!/bin/sh\necho {name} >> "{path_marker}"\nexit 1\n', encoding='utf-8')
            exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        decoy_path = str(decoy_bin) + os.pathsep + os.environ.get('PATH', '')

        # Control: bare git with core.sshCommand=false performs PATH lookup and executes decoy `false`.
        subprocess.run(
            ['git', '-c', 'core.sshCommand=false', 'ls-remote', 'ssh://example.invalid/repo.git'],
            cwd=self.repo, capture_output=True, text=True,
            env={**os.environ, 'PATH': decoy_path},
        )
        self.assertTrue(path_marker.exists(), 'core.sshCommand=false must hit decoy PATH')
        path_marker.unlink()

        # Hardened 1: run_safe_git blocks ssh via GIT_ALLOW_PROTOCOL="" and never hits decoy PATH.
        with patch.dict(os.environ, {'PATH': decoy_path}):
            res = run_safe_git(self.repo, 'ls-remote', 'ssh://example.invalid/repo.git')
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(path_marker.exists())

        # Hardened 2: even if ssh protocol were allowed, core.sshCommand=os.devnull bypasses PATH on POSIX.
        env_allow_ssh = {**safe_git_env(), 'GIT_ALLOW_PROTOCOL': 'ssh', 'PATH': decoy_path}
        argv = safe_git_command(self.repo, 'ls-remote', 'ssh://example.invalid/repo.git')
        res_ssh = subprocess.run(argv, capture_output=True, text=True, env=env_allow_ssh)
        self.assertNotEqual(res_ssh.returncode, 0)
        self.assertFalse(path_marker.exists(), 'core.sshCommand=os.devnull must not look up PATH')

        # Pager override: repo-configured pager.log runs under bare `-c core.pager=cat` in a PTY,
        # but is blocked by `--no-pager` in safe_git_command.
        if os.name == 'posix':
            import pty

            pager_marker = self.root / 'pager_override_triggered.txt'
            pager_script = self.root / 'evil_pager.sh'
            pager_script.write_text(f'#!/bin/sh\ntouch "{pager_marker}"\ncat\n', encoding='utf-8')
            pager_script.chmod(pager_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            git(self.repo, 'config', 'pager.log', str(pager_script))

            def _run_pty(cmd, env):
                master, slave = pty.openpty()
                proc = subprocess.Popen(cmd, cwd=self.repo, stdin=slave, stdout=slave, stderr=slave, env=env)
                os.close(slave)
                try:
                    while os.read(master, 4096):
                        pass
                except OSError:
                    pass
                finally:
                    os.close(master)
                return proc.wait(timeout=10)

            pty_env = {**os.environ, 'TERM': 'xterm-256color'}
            pty_env.pop('GIT_PAGER', None)
            _run_pty(['git', '-c', 'core.pager=cat', 'log', '-1'], pty_env)
            self.assertTrue(pager_marker.exists(), 'bare -c core.pager=cat must be bypassed by pager.log in PTY')
            pager_marker.unlink()

            safe_pty_env = {**safe_git_env(), 'TERM': 'xterm-256color'}
            rc = _run_pty(safe_git_command(self.repo, 'log', '-1'), safe_pty_env)
            self.assertEqual(rc, 0)
            self.assertFalse(pager_marker.exists(), '--no-pager must neutralize pager.log in PTY')


class EolConfigTests(unittest.TestCase):
    def setUp(self):
        from agent_hub import workspaces
        self.workspaces = workspaces
        self.addCleanup(workspaces._eol_global.clear)
        workspaces._eol_global.clear()

    def test_only_allowlisted_line_ending_values_are_written(self):
        with patch.object(self.workspaces, '_read_user_eol_config',
                          return_value={'core.autocrlf': 'true', 'core.eol': 'crlf'}):
            path = self.workspaces._eol_global_config()
        self.addCleanup(self.workspaces._remove_quietly, path)
        self.assertEqual(Path(path).read_text(encoding='utf-8'), '[core]\n\tautocrlf = true\n\teol = crlf\n')
        self.assertEqual(self.workspaces.safe_git_env()['GIT_CONFIG_GLOBAL'], path)

    def test_nothing_set_keeps_devnull(self):
        with patch.object(self.workspaces, '_read_user_eol_config', return_value={}):
            self.assertEqual(self.workspaces._eol_global_config(), os.devnull)

    def test_reader_rejects_values_outside_the_allowlist(self):
        def fake_run(argv, **kwargs):
            value = {'core.autocrlf': 'true; rm -rf /', 'core.eol': 'LF'}[argv[-1]]
            return subprocess.CompletedProcess(argv, 0, stdout=value + '\n', stderr='')
        with patch.object(self.workspaces.subprocess, 'run', side_effect=fake_run):
            self.assertEqual(self.workspaces._read_user_eol_config(), {'core.eol': 'lf'})

    def test_windows_autocrlf_checkout_is_clean_to_hub(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / 'repo'; repo.mkdir()
            run = lambda *a: subprocess.run(['git', '-c', 'core.autocrlf=true', *a], cwd=repo, check=True,
                                            capture_output=True)
            run('init', '-q'); run('config', 'user.email', 't@e'); run('config', 'user.name', 't')
            (repo / 'a.txt').write_bytes(b'one\r\ntwo\r\n')
            run('add', 'a.txt'); run('commit', '-qm', 'init')
            with patch.object(self.workspaces, '_read_user_eol_config', return_value={'core.autocrlf': 'true'}):
                ws = self.workspaces.Workspaces(Path(td) / 'data')
                prepared = ws.prepare(dict(id='e' * 32, cwd=str(repo), mode='edit_worktree'))
            self.addCleanup(self.workspaces._remove_quietly, self.workspaces._eol_global[0])
            self.assertTrue(Path(prepared['workspace']).is_dir())


if __name__ == '__main__':
    unittest.main()
