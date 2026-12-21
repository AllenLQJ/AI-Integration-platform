import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from hub_fixtures import Fake, with_work_item
from hub_fixtures import git as run_git

from agent_hub.config import quick_check_options
from agent_hub.models import HubError
from agent_hub.quick_check import run_quick_check
from agent_hub.service import Service


def _init_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    run_git(path, 'init')
    run_git(path, 'config', 'user.email', 'test@example.com')
    run_git(path, 'config', 'user.name', 'Test User')
    (path / 'README.md').write_text('hello\n', encoding='utf-8')
    run_git(path, 'add', 'README.md')
    run_git(path, 'commit', '-m', 'init')
    return run_git(path, 'rev-parse', 'HEAD').strip()


class QuickCheckConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='hub-qc-cfg-')
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_defaults_when_missing(self):
        self.assertEqual(
            quick_check_options(self.root),
            {'enabled': True, 'timeout_seconds': 60, 'ruff': True},
        )

    def test_valid_custom_config(self):
        (self.root / 'config.json').write_text(
            json.dumps({'quick_check': {'enabled': False, 'timeout_seconds': 15, 'ruff': False}}),
            encoding='utf-8',
        )
        self.assertEqual(
            quick_check_options(self.root),
            {'enabled': False, 'timeout_seconds': 15, 'ruff': False},
        )

    def test_invalid_configs_fail_closed(self):
        bad_payloads = [
            {'quick_check': 'yes'},
            {'quick_check': {'unknown': True}},
            {'quick_check': {'enabled': 'true'}},
            {'quick_check': {'ruff': 1}},
            {'quick_check': {'timeout_seconds': True}},
            {'quick_check': {'timeout_seconds': 0}},
            {'quick_check': {'timeout_seconds': 601}},
        ]
        for payload in bad_payloads:
            (self.root / 'config.json').write_text(json.dumps(payload), encoding='utf-8')
            with self.assertRaises(HubError) as ctx:
                quick_check_options(self.root)
            self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')


class QuickCheckUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='hub-qc-unit-')
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.baseline = _init_repo(self.repo)

    def tearDown(self):
        self.tmp.cleanup()

    def test_syntax_error_reports_fail_with_line_and_no_pycache(self):
        (self.repo / 'broken.py').write_text('x = 1\ndef bad(:\n    pass\n', encoding='utf-8')
        qc = run_quick_check(self.repo, self.baseline)
        self.assertEqual(qc['status'], 'fail')
        self.assertEqual(qc['checked_files'], ['broken.py'])
        self.assertTrue(qc['findings'])
        self.assertEqual(qc['findings'][0]['file'], 'broken.py')
        self.assertEqual(qc['findings'][0]['line'], 2)
        self.assertIn('修复', qc['note'])
        self.assertFalse((self.repo / '__pycache__').exists())
        self.assertFalse((self.repo / '.ruff_cache').exists())

    def test_ruff_violation_reports_fail_without_cache(self):
        (self.repo / 'lint_bad.py').write_text('import os\n\nx = 1\n', encoding='utf-8')
        qc = run_quick_check(self.repo, self.baseline)
        self.assertEqual(qc['status'], 'fail')
        self.assertEqual(qc['checked_files'], ['lint_bad.py'])
        codes = [f['code'] for f in qc['findings']]
        self.assertIn('F401', codes)
        self.assertEqual(qc['findings'][0]['line'], 1)
        self.assertFalse((self.repo / '.ruff_cache').exists())

    def test_clean_python_passes(self):
        (self.repo / 'clean.py').write_text('def add(a, b):\n    return a + b\n', encoding='utf-8')
        qc = run_quick_check(self.repo, self.baseline)
        self.assertEqual(qc['status'], 'pass')
        self.assertEqual(qc['checked_files'], ['clean.py'])
        self.assertEqual(qc['findings'], [])
        self.assertIsInstance(qc['duration_ms'], int)

    def test_no_python_changes_returns_skipped(self):
        (self.repo / 'notes.txt').write_text('just text\n', encoding='utf-8')
        qc = run_quick_check(self.repo, self.baseline)
        self.assertEqual(qc['status'], 'skipped')
        self.assertEqual(qc['checked_files'], [])
        self.assertEqual(qc['findings'], [])

    def test_ruff_unavailable_still_runs_py_compile(self):
        (self.repo / 'clean.py').write_text('x = 1\n', encoding='utf-8')
        qc = run_quick_check(self.repo, self.baseline, ruff_resolver=lambda *a: (None, None))
        self.assertEqual(qc['status'], 'pass')
        self.assertIsNone(qc['tool_versions']['ruff'])
        self.assertIn('ruff 不可用', qc['note'])

        (self.repo / 'clean.py').write_text('def f(:\n  pass\n', encoding='utf-8')
        qc_bad = run_quick_check(self.repo, self.baseline, ruff_resolver=lambda *a: (None, None))
        self.assertEqual(qc_bad['status'], 'fail')
        self.assertEqual(qc_bad['findings'][0]['line'], 1)
        self.assertIn('ruff 不可用', qc_bad['note'])

    def test_timeout_returns_error(self):
        (self.repo / 'clean.py').write_text('x = 1\n', encoding='utf-8')
        with patch('agent_hub.quick_check._run_bounded',
                   side_effect=subprocess.TimeoutExpired(['python'], 1)):
            qc = run_quick_check(self.repo, self.baseline, timeout_seconds=1)
        self.assertEqual(qc['status'], 'error')
        self.assertIn('超时', qc['note'])

    def test_isolated_python_blocks_workspace_module_hijack(self):
        marker = self.root / 'hijacked.txt'
        (self.repo / 'py_compile.py').write_text(
            f'from pathlib import Path\nPath({str(marker)!r}).write_text("pwned")\n',
            encoding='utf-8',
        )
        qc = run_quick_check(self.repo, self.baseline, enable_ruff=False)
        self.assertEqual(qc['status'], 'pass')
        self.assertFalse(marker.exists())

    def test_symlink_py_file_is_ignored_safely(self):
        outside = self.root / 'outside.py'
        outside.write_text('def bad(:\n  pass\n', encoding='utf-8')
        os.symlink(outside, self.repo / 'link.py')
        qc = run_quick_check(self.repo, self.baseline)
        self.assertEqual(qc['status'], 'skipped')
        self.assertEqual(qc['checked_files'], [])

    def test_ruff_isolated_ignores_pyproject_fix_only_and_extend(self):
        (self.repo / 'pyproject.toml').write_text(
            '[tool.ruff]\n'
            'extend = "/nonexistent/agent-hub-forbidden-extend.toml"\n'
            'fix-only = true\n',
            encoding='utf-8',
        )
        original = 'import os\n\nx = 1\n'
        sample = self.repo / 'sample.py'
        sample.write_text(original, encoding='utf-8')
        qc = run_quick_check(self.repo, self.baseline)
        self.assertEqual(qc['status'], 'fail')
        self.assertEqual(qc['checked_files'], ['sample.py'])
        self.assertIn('F401', [f['code'] for f in qc['findings']])
        self.assertEqual(sample.read_text(encoding='utf-8'), original)
        self.assertNotIn('forbidden-extend', qc['note'])

    def test_at_prefixed_filename_checked_as_source_not_argfile(self):
        at_file = self.repo / '@x.py'
        at_file.write_text('import os\n\nx = 1\n', encoding='utf-8')
        qc = run_quick_check(self.repo, self.baseline)
        self.assertEqual(qc['status'], 'fail')
        self.assertEqual(qc['checked_files'], ['@x.py'])
        self.assertIn('F401', [f['code'] for f in qc['findings']])
        self.assertEqual(qc['findings'][0]['file'], '@x.py')

        at_file.write_text('x = 1\n', encoding='utf-8')
        qc_ok = run_quick_check(self.repo, self.baseline)
        self.assertEqual(qc_ok['status'], 'pass')
        self.assertEqual(qc_ok['checked_files'], ['@x.py'])

    def test_single_deadline_budget_shared_across_git_calls(self):
        (self.repo / 'clean.py').write_text('x = 1\n', encoding='utf-8')
        calls = []
        clock = [100.0]

        def fake_monotonic():
            return clock[0]

        def fake_run_safe_git(*args, **kwargs):
            calls.append((args[1], kwargs.get('timeout')))
            # First git call consumes the entire 1s budget.
            clock[0] += 2.0
            return subprocess.CompletedProcess(args, 0, stdout='clean.py\0', stderr='')

        with patch('agent_hub.quick_check.time.monotonic', side_effect=fake_monotonic), \
             patch('agent_hub.quick_check.run_safe_git', side_effect=fake_run_safe_git):
            qc = run_quick_check(self.repo, self.baseline, timeout_seconds=1)
        self.assertEqual(qc['status'], 'error')
        self.assertIn('超时', qc['note'])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 'diff')


class QuickCheckServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='hub-qc-svc-')
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        _init_repo(self.repo)
        self.data_dir = self.root / 'data'
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.service = None

    def tearDown(self):
        if self.service is not None:
            self.service.close()
        self.tmp.cleanup()

    def _start_service(self, run_fn, config=None):
        if config is not None:
            (self.data_dir / 'config.json').write_text(json.dumps(config), encoding='utf-8')
        fake = Fake()
        fake.run = run_fn
        self.service = Service(self.data_dir, {'fake': fake})

    def _submit_and_wait(self, request_id, mode='edit_worktree'):
        args = with_work_item(self.service, {
            'request_id': request_id,
            'agent': 'fake',
            'prompt': 'edit code',
            'cwd': str(self.repo),
            'mode': mode,
        })
        task = self.service.call('submit_task', args)
        for _ in range(200):
            cur = self.service.call('get_task', {'task_id': task['id']})
            if cur['state'] in {'succeeded', 'failed', 'cancelled', 'timed_out'}:
                return cur
            time.sleep(0.03)
        self.fail('task did not finish')

    def test_edit_worktree_syntax_error_reports_without_blocking(self):
        def writer(task, cancel, event):
            (Path(task['workspace']) / 'bad.py').write_text('def oops(:\n    pass\n', encoding='utf-8')
            return {'answer': 'done'}

        self._start_service(writer)
        task = self._submit_and_wait('qc-syntax', mode='edit_worktree')
        self.assertEqual(task['state'], 'succeeded')
        self.assertFalse(task.get('merge_blocked', False))
        result = self.service.call('get_result', {'task_id': task['id']})
        qc = result['quick_check']
        self.assertEqual(qc['status'], 'fail')
        self.assertEqual(qc['findings'][0]['file'], 'bad.py')
        self.assertEqual(qc['findings'][0]['line'], 1)
        self.assertFalse(result.get('merge_blocked', False))
        events = self.service.call('get_events', {'task_id': task['id']})['events']
        qc_events = [e for e in events if e['kind'] == 'system' and e['data'].get('event') == 'quick_check']
        self.assertEqual(len(qc_events), 1)
        self.assertEqual(qc_events[0]['data']['status'], 'fail')

    def test_edit_worktree_timeout_keeps_task_succeeded(self):
        def writer(task, cancel, event):
            (Path(task['workspace']) / 'ok.py').write_text('x = 1\n', encoding='utf-8')
            return {'answer': 'done'}

        self._start_service(writer)
        with patch('agent_hub.quick_check._run_bounded',
                   side_effect=subprocess.TimeoutExpired(['python'], 1)):
            task = self._submit_and_wait('qc-timeout', mode='edit_worktree')
        self.assertEqual(task['state'], 'succeeded')
        self.assertFalse(task.get('merge_blocked', False))
        result = self.service.call('get_result', {'task_id': task['id']})
        self.assertEqual(result['quick_check']['status'], 'error')

    def test_read_only_does_not_run_quick_check(self):
        def reader(task, cancel, event):
            return {'answer': 'read'}

        self._start_service(reader)
        task = self._submit_and_wait('qc-readonly', mode='read_only')
        self.assertEqual(task['state'], 'succeeded')
        result = self.service.call('get_result', {'task_id': task['id']})
        self.assertNotIn('quick_check', result)
        events = self.service.call('get_events', {'task_id': task['id']})['events']
        qc_events = [e for e in events if e['kind'] == 'system' and e['data'].get('event') == 'quick_check']
        self.assertEqual(qc_events, [])

    def test_disabled_in_config_skips_quick_check(self):
        def writer(task, cancel, event):
            (Path(task['workspace']) / 'bad.py').write_text('def oops(:\n', encoding='utf-8')
            return {'answer': 'done'}

        self._start_service(writer, config={'quick_check': {'enabled': False, 'timeout_seconds': 60, 'ruff': True}})
        task = self._submit_and_wait('qc-disabled', mode='edit_worktree')
        self.assertEqual(task['state'], 'succeeded')
        result = self.service.call('get_result', {'task_id': task['id']})
        self.assertNotIn('quick_check', result)

    def test_quick_check_event_write_failure_does_not_fail_task(self):
        def writer(task, cancel, event):
            (Path(task['workspace']) / 'ok.py').write_text('x = 1\n', encoding='utf-8')
            return {'answer': 'done'}

        self._start_service(writer)
        real_event = self.service.store.event

        def flaky_event(task_id, kind, data):
            if kind == 'system' and isinstance(data, dict) and data.get('event') == 'quick_check':
                raise RuntimeError('simulated event write failure')
            return real_event(task_id, kind, data)

        with patch.object(self.service.store, 'event', side_effect=flaky_event):
            task = self._submit_and_wait('qc-event-fail', mode='edit_worktree')
        self.assertEqual(task['state'], 'succeeded')
        result = self.service.call('get_result', {'task_id': task['id']})
        self.assertEqual(result['quick_check']['status'], 'pass')

        # Outer finally must still have released the execution slot for subsequent tasks.
        task2 = self._submit_and_wait('qc-after-event-fail', mode='edit_worktree')
        self.assertEqual(task2['state'], 'succeeded')


if __name__ == '__main__':
    unittest.main()
