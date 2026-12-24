"""Tests for subscription quota lookup, caching, dispatch interception and Antigravity switching."""
import json
import logging
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_hub import mcp_server, quota as quota_module
from agent_hub.adapters.antigravity import Antigravity
from agent_hub.adapters.claude import Claude
from agent_hub.adapters.codex import Codex
from agent_hub.config import adapters as load_adapters, quota_options
from agent_hub.models import HubError
from agent_hub.quota import (
    OrcaQuotaSource,
    QuotaManager,
    QuotaSource,
    Snapshot,
    is_quota_error_text,
    parse_orca_snapshot,
)
from agent_hub.service import Service

# Never drive the developer's real Orca window from tests.
os.environ.pop('ORCA_CLI_COMMAND', None)


FAKE_EMAIL_1 = 'secret-alpha@example-private.invalid'
FAKE_EMAIL_2 = 'secret-beta@example-private.invalid'
FAKE_ACCOUNT_ID_1 = 'acct-secret-id-alpha-987654'
FAKE_ACCOUNT_ID_2 = 'acct-secret-id-beta-123456'
FAKE_ORCA_ERROR_TEXT = 'ORCA_INTERNAL_SECRET_DIAGNOSTIC_XYZ'


def _ms(seconds):
    return int(seconds * 1000)


def _orca_payload(now, *, codex_used=20, codex_weekly=None, claude_used=30,
                  agy_gemini_used=10, agy_claude_used=25,
                  acc1_gemini=None, acc1_claude=None,
                  acc2_gemini=15, acc2_claude=20,
                  active_account=1, updated_offset=0, resets_offset=3600,
                  codex_status='ok', claude_status='ok', agy_status='ok'):
    updated_ms = _ms(now - updated_offset)
    resets_ms = _ms(now + resets_offset)
    if acc1_gemini is None:
        acc1_gemini = agy_gemini_used
    if acc1_claude is None:
        acc1_claude = agy_claude_used

    def agy_block(gemini, claude_gpt, status=agy_status):
        return {
            'status': status,
            'updatedAt': updated_ms,
            'error': FAKE_ORCA_ERROR_TEXT if status != 'ok' else None,
            'buckets': [
                {
                    'group': 'Gemini Models',
                    'windowMinutes': 300,
                    'usedPercent': gemini,
                    'resetsAt': resets_ms,
                },
                {
                    'group': 'Claude and GPT models',
                    'windowMinutes': 300,
                    'usedPercent': claude_gpt,
                    'resetsAt': resets_ms,
                },
            ],
        }

    active_block = agy_block(acc1_gemini, acc1_claude) if active_account == 1 else agy_block(acc2_gemini, acc2_claude)
    return {
        'ok': True,
        'result': {
            'rateLimits': {
                'codex': {
                    'status': codex_status,
                    'updatedAt': updated_ms,
                    'error': FAKE_ORCA_ERROR_TEXT if codex_status != 'ok' else None,
                    'session': {
                        'usedPercent': codex_used,
                        'windowMinutes': 300,
                        'resetsAt': resets_ms,
                    } if codex_used is not None else None,
                    'weekly': {
                        'usedPercent': codex_weekly,
                        'windowMinutes': 10080,
                        'resetsAt': resets_ms,
                    } if codex_weekly is not None else None,
                },
                'claude': {
                    'status': claude_status,
                    'updatedAt': updated_ms,
                    'error': FAKE_ORCA_ERROR_TEXT if claude_status != 'ok' else None,
                    'session': {
                        'usedPercent': claude_used,
                        'windowMinutes': 300,
                        'resetsAt': resets_ms,
                    } if claude_used is not None else None,
                    'weekly': None,
                },
                'antigravity': active_block,
                'antigravityAccounts': [
                    {
                        'accountId': FAKE_ACCOUNT_ID_1,
                        'email': FAKE_EMAIL_1,
                        'plan': 'ultra-secret-plan',
                        'active': active_account == 1,
                        'rateLimits': agy_block(acc1_gemini, acc1_claude),
                    },
                    {
                        'accountId': FAKE_ACCOUNT_ID_2,
                        'email': FAKE_EMAIL_2,
                        'plan': 'pro-secret-plan',
                        'active': active_account == 2,
                        'rateLimits': agy_block(acc2_gemini, acc2_claude),
                    },
                ],
            },
        },
    }


class FakeQuotaSource(QuotaSource):
    def __init__(self, payloads, *, clock, select_fn=None, on_read=None):
        self._payloads = list(payloads) if isinstance(payloads, list) else [payloads]
        self._clock = clock
        self._select_fn = select_fn
        self._on_read = on_read
        self.read_calls = 0
        self.select_calls = []

    def set_payload(self, payload):
        self._payloads = [payload]

    def read(self) -> Snapshot:
        self.read_calls += 1
        if self._on_read is not None:
            self._on_read(self.read_calls)
        idx = min(self.read_calls - 1, len(self._payloads) - 1)
        item = self._payloads[idx]
        if callable(item):
            item = item(self.read_calls)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, Snapshot):
            return item
        return parse_orca_snapshot(item, self._clock())

    def select_account(self, account_id: str):
        self.select_calls.append(account_id)
        if self._select_fn is not None:
            return self._select_fn(account_id)
        return True, None


class FakeAdapter:
    remote_cancel = True
    capabilities = ['read_only', 'edit_worktree', 'continue']

    def __init__(self, quota_pool=None, *, run_fn=None, quota_provider=None):
        self.quota_pool = quota_pool
        self.quota_provider = quota_provider
        self._run_fn = run_fn
        self.started = threading.Event()
        self.release = threading.Event()
        self.runs = 0

    def diagnose(self):
        return {
            'available': True,
            'version': 'fake-1.0',
            'capabilities': self.capabilities,
            'permissions': {
                m: {'enforced_by': 'fake', 'enforced': True, 'allows_write': m == 'edit_worktree', 'scope_note': 'long note'}
                for m in self.capabilities if m != 'continue'
            },
        }

    def permission_policy(self, mode):
        return {'enforced_by': 'fake', 'enforced': True, 'allows_write': mode == 'edit_worktree', 'scope_note': 'long note'}

    def run(self, task, cancel, event):
        self.runs += 1
        self.started.set()
        if self._run_fn is not None:
            return self._run_fn(task, cancel, event)
        return {'answer': 'ok', 'session_id': 'sess-' + task['id']}


def _write_fake_orca(directory: Path, body: str) -> Path:
    script = directory / 'fake_orca.py'
    script.write_text('#!' + sys.executable + '\n' + body, encoding='utf-8')
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


class QuotaManagerUnitTest(unittest.TestCase):
    def test_states_and_boundary_values_79_80_94_95(self):
        now = [1_700_000_000.0]
        for used, expected in ((79, 'normal'), (80, 'tight'), (94, 'tight'), (95, 'exhausted')):
            src = FakeQuotaSource(_orca_payload(now[0], codex_used=used), clock=lambda: now[0])
            qm = QuotaManager(src, clock=lambda: now[0])
            res = qm.refresh_for_pool('codex')
            self.assertEqual(res['state'], expected, f'used={used}')
            self.assertEqual(res['used_percent'], used)
            self.assertEqual(res['pool'], 'codex')
            self.assertEqual(res['window_minutes'], 300)
            self.assertIsNotNone(res['resets_at'])
            self.assertIsNotNone(res['checked_at'])
            self.assertNotIn('account', res)
            self.assertNotIn('reason', res)

    def test_tightest_window_selected(self):
        now = [1_700_000_000.0]
        src = FakeQuotaSource(_orca_payload(now[0], codex_used=40, codex_weekly=88), clock=lambda: now[0])
        qm = QuotaManager(src, clock=lambda: now[0])
        res = qm.refresh_for_pool('codex')
        self.assertEqual(res['state'], 'tight')
        self.assertEqual(res['used_percent'], 88)
        self.assertEqual(res['window_minutes'], 10080)

    def test_expired_resets_at_refreshes_then_ignores_still_expired(self):
        now = [1_700_000_000.0]
        expired = _orca_payload(now[0], codex_used=99, resets_offset=-10)
        still_expired = _orca_payload(now[0], codex_used=99, resets_offset=-5)
        src = FakeQuotaSource([expired, still_expired], clock=lambda: now[0])
        qm = QuotaManager(src, clock=lambda: now[0])
        # First read populates cache with expired window -> ignored -> unknown
        res1 = qm.refresh_for_pool('codex')
        self.assertEqual(res1['state'], 'unknown')
        self.assertEqual(res1['reason'], 'stale')
        # Second call within near_limit_cache_seconds does not re-read; after 15s it refreshes
        now[0] += 15
        res2 = qm.refresh_for_pool('codex')
        self.assertEqual(src.read_calls, 2)
        self.assertEqual(res2['state'], 'unknown')

        # If one window expired (99%) and another is still valid (20%), valid window is used.
        mixed = _orca_payload(now[0], codex_used=99, codex_weekly=20, resets_offset=3600)
        mixed['result']['rateLimits']['codex']['session']['resetsAt'] = _ms(now[0] - 5)
        src2 = FakeQuotaSource(mixed, clock=lambda: now[0])
        qm2 = QuotaManager(src2, clock=lambda: now[0])
        res3 = qm2.refresh_for_pool('codex')
        self.assertEqual(res3['state'], 'normal')
        self.assertEqual(res3['used_percent'], 20)

    def test_dashboard_idle_window_does_not_change_dispatch(self):
        now = 1_700_000_000.0
        payload = _orca_payload(now, agy_claude_used=0)
        bucket = payload['result']['rateLimits']['antigravity']['buckets'][1]
        bucket['resetsAt'] = None
        pool = 'antigravity_claude_gpt'
        for age in (0, 1900):
            qm = QuotaManager(FakeQuotaSource(payload, clock=lambda: now), clock=lambda: now + age)
            self.addCleanup(qm.close)
            self.assertEqual(qm.refresh_for_pool(pool)['state'], 'unknown')
            self.assertNotIn('windows', qm.peek(pool))
            windows = qm.peek(pool, include_windows=True).get('windows', [])
            self.assertEqual([(w['used_percent'], w['resets_at']) for w in windows], [] if age else [(0, None)])

    def test_dashboard_windows_are_cached_and_separate_from_dispatch(self):
        now = 1_700_000_000.0
        src = FakeQuotaSource(_orca_payload(now, codex_used=2, codex_weekly=100), clock=lambda: now)
        qm = QuotaManager(src, clock=lambda: now)
        self.addCleanup(qm.close)
        self.assertNotIn('windows', qm.peek('codex', include_windows=True))
        qm.refresh_for_pool('codex')
        self.assertNotIn('windows', qm.peek('codex'))
        windows = qm.peek('codex', include_windows=True)['windows']
        self.assertEqual([(w['window_minutes'], w['used_percent'], w['state']) for w in windows],
                         [(300, 2, 'normal'), (10080, 100, 'exhausted')])
        self.assertEqual(src.read_calls, 1)

    def test_cache_ttl_fail_short_cache_peek_and_close(self):
        now = [1_700_000_000.0]
        src = FakeQuotaSource(_orca_payload(now[0], codex_used=10), clock=lambda: now[0])
        qm = QuotaManager(src, options={'cache_seconds': 300}, clock=lambda: now[0])

        # peek never triggers external read
        self.assertEqual(qm.peek('codex')['state'], 'unknown')
        self.assertEqual(src.read_calls, 0)

        # First refresh hits source
        self.assertEqual(qm.refresh_for_pool('codex')['state'], 'normal')
        self.assertEqual(src.read_calls, 1)

        # Within 300s -> cached
        now[0] += 299
        self.assertEqual(qm.refresh_for_pool('codex')['state'], 'normal')
        self.assertEqual(src.read_calls, 1)

        # After 300s -> refreshes
        now[0] += 2
        src.set_payload(_orca_payload(now[0], codex_used=50))
        self.assertEqual(qm.refresh_for_pool('codex')['used_percent'], 50)
        self.assertEqual(src.read_calls, 2)

        # Failure cached for 60s
        now[0] += 301
        src.set_payload(Snapshot(checked_at=now[0], reason='timeout'))
        res_fail = qm.refresh_for_pool('codex')
        self.assertEqual(res_fail['state'], 'unknown')
        self.assertEqual(res_fail['reason'], 'timeout')
        self.assertEqual(src.read_calls, 3)

        now[0] += 59
        self.assertEqual(qm.refresh_for_pool('codex')['state'], 'unknown')
        self.assertEqual(src.read_calls, 3)

        now[0] += 2
        src.set_payload(_orca_payload(now[0], codex_used=15))
        self.assertEqual(qm.refresh_for_pool('codex')['state'], 'normal')
        self.assertEqual(src.read_calls, 4)

        # close() prevents new reads
        qm.close()
        now[0] += 400
        res_closed = qm.refresh_for_pool('codex')
        self.assertEqual(res_closed['state'], 'unknown')
        self.assertEqual(src.read_calls, 4)

    def test_single_flight_and_bounded_wait(self):
        now = [1_700_000_000.0]
        entered = threading.Event()
        release = threading.Event()

        def slow_read(_):
            entered.set()
            release.wait(2.0)
            return _orca_payload(now[0], codex_used=33)

        src = FakeQuotaSource(slow_read, clock=lambda: now[0])
        qm = QuotaManager(src, options={'timeout_seconds': 2}, clock=lambda: now[0])
        results = []
        threads = [threading.Thread(target=lambda: results.append(qm.refresh_for_pool('codex'))) for _ in range(5)]
        for t in threads:
            t.start()
        self.assertTrue(entered.wait(1.0))
        time.sleep(0.05)
        release.set()
        for t in threads:
            t.join(2.0)
        self.assertEqual(src.read_calls, 1)
        self.assertEqual(len(results), 5)
        self.assertTrue(all(r['used_percent'] == 33 for r in results))

        # Waiter timeout when leader is stuck beyond timeout_seconds
        stuck = threading.Event()
        entered2 = threading.Event()
        src2 = FakeQuotaSource(lambda _: (entered2.set(), stuck.wait(5.0), _orca_payload(now[0]))[2], clock=lambda: now[0])
        qm2 = QuotaManager(src2, options={'timeout_seconds': 0.2}, clock=lambda: now[0])
        leader = threading.Thread(target=qm2.refresh_for_pool, args=('codex',), daemon=True)
        leader.start()
        self.assertTrue(entered2.wait(1.0))
        t0 = time.monotonic()
        waiter_res = qm2.refresh_for_pool('codex')
        elapsed = time.monotonic() - t0
        stuck.set()
        leader.join(1.0)
        self.assertEqual(waiter_res['state'], 'unknown')
        self.assertEqual(waiter_res['reason'], 'timeout')
        self.assertLess(elapsed, 1.0)

    def test_malformed_and_stale_data_yield_unknown(self):
        now = [1_700_000_000.0]
        # Stale updatedAt (> 30 min)
        qm = QuotaManager(FakeQuotaSource(_orca_payload(now[0], codex_used=99, updated_offset=1801), clock=lambda: now[0]), clock=lambda: now[0])
        res = qm.refresh_for_pool('codex')
        self.assertEqual(res['state'], 'unknown')
        self.assertEqual(res['reason'], 'stale')

        # status != ok
        qm2 = QuotaManager(FakeQuotaSource(_orca_payload(now[0], codex_status='unavailable'), clock=lambda: now[0]), clock=lambda: now[0])
        self.assertEqual(qm2.refresh_for_pool('codex')['state'], 'unknown')

        # Bad types: bool, NaN, negative
        for bad_val in (True, float('nan'), -1, '95', None):
            payload = _orca_payload(now[0], codex_used=50)
            payload['result']['rateLimits']['codex']['session']['usedPercent'] = bad_val
            qm_bad = QuotaManager(FakeQuotaSource(payload, clock=lambda: now[0]), clock=lambda: now[0])
            res_bad = qm_bad.refresh_for_pool('codex')
            self.assertEqual(res_bad['state'], 'unknown', f'bad_val={bad_val!r}')
            self.assertEqual(res_bad['reason'], 'bad_data')

    def test_orca_cli_missing_timeout_non_json_and_process_tree_kill(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Missing CLI (explicitly configured)
            src_missing = OrcaQuotaSource(orca_cli=str(tmp_path / 'does-not-exist'), timeout_seconds=1)
            snap = src_missing.read()
            self.assertEqual(snap.reason, 'source_unavailable')

            # Non-JSON output
            bad_json = _write_fake_orca(tmp_path, 'print("not json at all ' + FAKE_ORCA_ERROR_TEXT + '")\n')
            snap_bad = OrcaQuotaSource(orca_cli=str(bad_json), timeout_seconds=2).read()
            self.assertEqual(snap_bad.reason, 'bad_data')

            # Timeout kills child process tree
            child_pid_file = tmp_path / 'child.pid'
            hang_script = _write_fake_orca(
                tmp_path,
                f'''
import subprocess, sys, time
p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
with open({str(child_pid_file)!r}, "w") as f:
    f.write(str(p.pid))
time.sleep(30)
''',
            )
            t0 = time.monotonic()
            snap_to = OrcaQuotaSource(orca_cli=str(hang_script), timeout_seconds=0.4).read()
            self.assertEqual(snap_to.reason, 'timeout')
            self.assertLess(time.monotonic() - t0, 4.0)
            if child_pid_file.exists():
                child_pid = int(child_pid_file.read_text().strip())
                time.sleep(0.1)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)

    def test_is_quota_error_text_narrow_matching(self):
        self.assertTrue(is_quota_error_text('Codex turn.failed: You have hit your usage limit'))
        self.assertTrue(is_quota_error_text('API error: quota exceeded for model'))
        self.assertTrue(is_quota_error_text('Rate limit reached'))
        self.assertTrue(is_quota_error_text('HTTP 429 Too Many Requests'))
        self.assertTrue(is_quota_error_text('status code 429'))
        self.assertTrue(is_quota_error_text('RESOURCE_EXHAUSTED'))
        # Bare 429 in normal text must NOT match
        self.assertFalse(is_quota_error_text('AssertionError at line 429 in test_foo.py'))
        self.assertFalse(is_quota_error_text('processed 429 files successfully'))
        self.assertFalse(is_quota_error_text('exit code 1: syntax error'))


class QuotaConfigAndAdapterTest(unittest.TestCase):
    def test_config_validation_and_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            opts = quota_options(root)
            self.assertFalse(opts['enabled'])
            self.assertEqual(opts['warn_percent'], 80)
            self.assertEqual(opts['block_percent'], 95)
            self.assertEqual(opts['cache_seconds'], 120)
            self.assertEqual(opts['near_limit_cache_seconds'], 15)
            self.assertEqual(opts['timeout_seconds'], 10)
            self.assertIsNone(opts['orca_cli'])
            self.assertFalse(opts['auto_switch'])
            self.assertEqual(opts['switch_below_percent'], 80)
            self.assertEqual(opts['switch_cooldown_seconds'], 1800)

            bad_configs = [
                {'quota': {'unknown_key': 1}},
                {'quota': {'enabled': 'true'}},
                {'quota': {'warn_percent': 95, 'block_percent': 95}},
                {'quota': {'warn_percent': 96, 'block_percent': 95}},
                {'quota': {'warn_percent': 80, 'switch_below_percent': 81}},
                {'quota': {'cache_seconds': 0}},
                {'quota': {'cache_seconds': True}},
                {'quota': {'timeout_seconds': 0}},
                {'quota': {'switch_cooldown_seconds': -1}},
                {'quota': {'orca_cli': ''}},
            ]
            for cfg in bad_configs:
                (root / 'config.json').write_text(json.dumps(cfg), encoding='utf-8')
                with self.assertRaises(HubError) as ctx:
                    quota_options(root)
                self.assertEqual(ctx.exception.code, 'INVALID_CONFIG', f'cfg={cfg}')

    def test_adapter_quota_pool_declarations_and_config_override(self):
        self.assertEqual(Codex('codex').quota_pool, 'codex')
        self.assertEqual(Claude('claude').quota_pool, 'claude')
        self.assertEqual(Antigravity('agy', model='gemini-4-neon-medium').quota_pool, 'antigravity_gemini')
        self.assertEqual(Antigravity('agy', model='claude-opus-5-5-medium').quota_pool, 'antigravity_claude_gpt')
        self.assertEqual(Antigravity('agy', model='gpt-5-mini').quota_pool, 'antigravity_claude_gpt')
        self.assertIsNone(Antigravity('agy', model='other-model').quota_pool)
        self.assertIsNone(Antigravity('agy', model=None).quota_pool)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = {
                'agents': {
                    'codex': {'executable': 'codex', 'quota_pool': None},
                    'antigravity': {'executable': 'agy', 'model': 'unknown', 'quota_pool': 'antigravity_gemini'},
                },
            }
            (root / 'config.json').write_text(json.dumps(cfg), encoding='utf-8')
            loaded = load_adapters(root)
            self.assertIsNone(loaded['codex'].quota_pool)
            self.assertEqual(loaded['antigravity'].quota_pool, 'antigravity_gemini')

            cfg['agents']['codex']['quota_pool'] = 'invalid_pool'
            (root / 'config.json').write_text(json.dumps(cfg), encoding='utf-8')
            with self.assertRaises(HubError) as ctx:
                load_adapters(root)
            self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')

    def test_codex_parse_preserves_int_usage(self):
        adapter = Codex('codex')
        lines = [
            json.dumps({'type': 'thread.started', 'thread_id': 't-1'}),
            json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'hello'}}),
            json.dumps({
                'type': 'turn.completed',
                'usage': {
                    'input_tokens': 120,
                    'cached_input_tokens': 40,
                    'output_tokens': 30,
                    'ignore_float': 1.5,
                    'ignore_bool': True,
                    'ignore_str': 'x',
                },
            }),
        ]
        parsed = adapter.parse('\n'.join(lines))
        self.assertEqual(parsed['answer'], 'hello')
        self.assertEqual(parsed['usage'], {'input_tokens': 120, 'cached_input_tokens': 40, 'output_tokens': 30})


class _GatedLock:
    """Stands in for the switch lock: starts held and counts the requests that reached it."""

    def __init__(self, svc):
        self._lock = threading.Lock()
        self._lock.acquire()
        self._arrivals = threading.Semaphore(0)
        svc._quota_switch_lock = self

    def acquire(self, **kwargs):
        self._arrivals.release()
        return self._lock.acquire(**kwargs)

    def release(self):
        self._lock.release()

    def wait_for(self, count):
        for _ in range(count):
            if not self._arrivals.acquire(timeout=5):
                raise AssertionError('request did not reach the switch lock')


class QuotaServiceIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'hub'
        self.ws = Path(self.tmp.name) / 'ws'
        self.ws.mkdir(parents=True)
        self.now = [1_700_000_000.0]

    def _make_service(self, adapters, quota_manager=None):
        svc = Service(self.root, adapters, concurrency=4, quota_manager=quota_manager)
        self.addCleanup(svc.close)
        return svc

    def _create_wi(self, svc, req_id='wi-1'):
        return svc.call('create_work_item', {'request_id': req_id, 'title': 'test'})['work_item_id']

    def _wait_terminal(self, svc, task_id, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            t = svc.call('get_task', {'task_id': task_id})
            if t['state'] in {'succeeded', 'failed', 'cancelled', 'timed_out', 'interrupted', 'delivery_unknown'}:
                return t
            time.sleep(0.05)
        self.fail(f'task {task_id} did not finish')

    def test_disabled_behavior_unchanged(self):
        svc = self._make_service({'codex': FakeAdapter('codex')}, quota_manager=None)
        agents = svc.call('list_agents', {})
        self.assertNotIn('quota', agents['codex'])
        wid = self._create_wi(svc)
        task = svc.call('submit_task', {
            'request_id': 'req-1', 'agent': 'codex', 'prompt': 'hi',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })
        self.assertNotIn('quota', task)
        self.assertNotIn('quota_warning', task)
        self._wait_terminal(svc, task['id'])

    def test_refresh_async_and_auto_rework_blocked_by_cache(self):
        done = threading.Event()
        src = FakeQuotaSource(
            _orca_payload(self.now[0], codex_used=97),
            clock=lambda: self.now[0],
            on_read=lambda _: done.set(),
        )
        qm = QuotaManager(src, clock=lambda: self.now[0])
        self.assertTrue(qm.refresh_async())
        self.assertTrue(done.wait(2.0))
        # Wait briefly for snapshot publication after on_read
        deadline = time.monotonic() + 2.0
        while qm.peek('codex')['state'] != 'exhausted' and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(qm.peek('codex')['state'], 'exhausted')
        # Calling refresh_async while cache is fresh returns False
        self.assertFalse(qm.refresh_async())

        # Auto-rework uses cache only and records 无法自动返工：QUOTA_EXHAUSTED
        src2 = FakeQuotaSource(_orca_payload(self.now[0], codex_used=10), clock=lambda: self.now[0])
        qm2 = QuotaManager(src2, clock=lambda: self.now[0])

        def exhaust_during_run(task, cancel, event):
            # Exhaust codex in cache before verification/auto_rework triggers
            self.now[0] += 400
            src2.set_payload(_orca_payload(self.now[0], codex_used=98))
            qm2.refresh_for_pool('codex')
            return {'answer': 'ok', 'session_id': 'sess-' + task['id']}

        svc = self._make_service({'codex': FakeAdapter('codex', run_fn=exhaust_during_run)}, quota_manager=qm2)
        wid = self._create_wi(svc)
        t1 = svc.call('submit_task', {
            'request_id': 'req-rw-root', 'agent': 'codex', 'prompt': 'p',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
            'acceptance': {'criteria': [{'id': 'c1', 'kind': 'file_exists', 'path': 'missing-file.txt'}]},
        })
        self._wait_terminal(svc, t1['id'])
        # Wait for automatic verification + auto_rework to emit the blocked event
        deadline = time.monotonic() + 5.0
        rework_blocked = []
        while time.monotonic() < deadline:
            events = svc.store.events(t1['id'])['events']
            rework_blocked = [
                e for e in events
                if e['kind'] == 'verification' and '无法自动返工：QUOTA_EXHAUSTED' in str(e['data'].get('reason', ''))
            ]
            if rework_blocked:
                break
            time.sleep(0.05)
        self.assertTrue(rework_blocked, f'expected rework blocked event in {svc.store.events(t1["id"])["events"]}')

    def test_tight_warning_exhausted_block_alternatives_force_and_replay(self):
        src = FakeQuotaSource(_orca_payload(self.now[0], codex_used=85, claude_used=20), clock=lambda: self.now[0])
        qm = QuotaManager(src, clock=lambda: self.now[0])
        svc = self._make_service({
            'codex': FakeAdapter('codex'),
            'claude': FakeAdapter('claude'),
        }, quota_manager=qm)
        wid = self._create_wi(svc)

        # list_agents includes quota in both compact and verbose
        compact = svc.call('list_agents', {'verbose': False})
        verbose = svc.call('list_agents', {'verbose': True})
        self.assertEqual(compact['codex']['quota']['state'], 'tight')
        self.assertEqual(verbose['codex']['quota']['state'], 'tight')

        # tight allows dispatch with warning
        t1 = svc.call('submit_task', {
            'request_id': 'req-tight', 'agent': 'codex', 'prompt': 'p1',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })
        self.assertEqual(t1['quota']['state'], 'tight')
        self.assertIn('额度紧张，建议留给核心审核', t1['quota_warning'])
        self._wait_terminal(svc, t1['id'])

        # Exhaust codex
        self.now[0] += 400
        src.set_payload(_orca_payload(self.now[0], codex_used=96, claude_used=20))
        tasks_before = len(svc.store.list())
        with self.assertRaises(HubError) as ctx:
            svc.call('submit_task', {
                'request_id': 'req-blocked', 'agent': 'codex', 'prompt': 'p2',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
            })
        self.assertEqual(ctx.exception.code, 'QUOTA_EXHAUSTED')
        self.assertIn('codex', str(ctx.exception))
        self.assertIn('96', str(ctx.exception))
        self.assertEqual(ctx.exception.details['quota']['state'], 'exhausted')
        alts = ctx.exception.details['alternatives']
        self.assertEqual([a['agent'] for a in alts], ['claude'])
        self.assertEqual(alts[0]['quota']['state'], 'normal')
        self.assertIn('force_quota', ctx.exception.details)
        # No task created when blocked
        self.assertEqual(len(svc.store.list()), tasks_before)

        # Replay of original request_id succeeds without querying or blocking, with or without force_quota
        reads_before = src.read_calls
        replay1 = svc.call('submit_task', {
            'request_id': 'req-tight', 'agent': 'codex', 'prompt': 'p1',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })
        replay2 = svc.call('submit_task', {
            'request_id': 'req-tight', 'agent': 'codex', 'prompt': 'p1',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
            'force_quota': True,
        })
        self.assertEqual(replay1['id'], t1['id'])
        self.assertEqual(replay2['id'], t1['id'])
        self.assertEqual(src.read_calls, reads_before)

        # Invalid non-bool force_quota rejected
        with self.assertRaises(HubError) as bad_ctx:
            svc.call('submit_task', {
                'request_id': 'req-bad-force', 'agent': 'codex', 'prompt': 'p',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
                'force_quota': 1,
            })
        self.assertEqual(bad_ctx.exception.code, 'INVALID_ARGUMENT')

        # force_quota=True bypasses block and logs system event
        forced = svc.call('submit_task', {
            'request_id': 'req-forced', 'agent': 'codex', 'prompt': 'p3',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
            'force_quota': True,
        })
        events = svc.store.events(forced['id'])['events']
        forced_events = [e for e in events if e['kind'] == 'system' and e['data'].get('event') == 'quota_forced']
        self.assertEqual(len(forced_events), 1)
        self.assertEqual(forced_events[0]['data']['pool'], 'codex')
        self.assertEqual(forced_events[0]['data']['used_percent'], 96)
        self._wait_terminal(svc, forced['id'])

    def test_continue_and_switch_executor_blocked_and_replay_unaffected(self):
        src = FakeQuotaSource(_orca_payload(self.now[0], codex_used=10, claude_used=10), clock=lambda: self.now[0])
        qm = QuotaManager(src, clock=lambda: self.now[0])
        svc = self._make_service({
            'codex': FakeAdapter('codex'),
            'claude': FakeAdapter('claude'),
        }, quota_manager=qm)
        wid = self._create_wi(svc)
        t1 = svc.call('submit_task', {
            'request_id': 'req-root', 'agent': 'codex', 'prompt': 'p1',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })
        self._wait_terminal(svc, t1['id'])

        # Exhaust both codex and claude
        self.now[0] += 400
        src.set_payload(_orca_payload(self.now[0], codex_used=97, claude_used=98))

        with self.assertRaises(HubError) as ctx_cont:
            svc.call('continue_task', {
                'request_id': 'req-cont-blocked', 'task_id': t1['id'], 'prompt': 'follow up',
            })
        self.assertEqual(ctx_cont.exception.code, 'QUOTA_EXHAUSTED')

        with self.assertRaises(HubError) as ctx_sw:
            svc.call('switch_executor', {
                'request_id': 'req-sw-blocked', 'task_id': t1['id'],
                'agent': 'claude', 'mode': 'read_only', 'prompt': 'handoff',
            })
        self.assertEqual(ctx_sw.exception.code, 'QUOTA_EXHAUSTED')

        # Force switch_executor, then replay with force_quota=False must return same task (not in digest)
        switched = svc.call('switch_executor', {
            'request_id': 'req-sw-force', 'task_id': t1['id'],
            'agent': 'claude', 'mode': 'read_only', 'prompt': 'handoff',
            'force_quota': True,
        })
        reads_before = src.read_calls
        replayed = svc.call('switch_executor', {
            'request_id': 'req-sw-force', 'task_id': t1['id'],
            'agent': 'claude', 'mode': 'read_only', 'prompt': 'handoff',
            'force_quota': False,
        })
        self.assertEqual(replayed['id'], switched['id'])
        self.assertEqual(src.read_calls, reads_before)
        self._wait_terminal(svc, switched['id'])

    def test_query_does_not_hold_service_lock_or_block_get_task(self):
        entered = threading.Event()
        release = threading.Event()
        lock_held_during_read = []

        src = FakeQuotaSource(
            lambda _: (entered.set(), release.wait(3.0), _orca_payload(self.now[0], codex_used=10))[2],
            clock=lambda: self.now[0],
        )
        qm = QuotaManager(src, options={'timeout_seconds': 3}, clock=lambda: self.now[0])
        svc = self._make_service({'codex': FakeAdapter('codex'), 'other': FakeAdapter(None)}, quota_manager=qm)
        wid = self._create_wi(svc)
        t_other = svc.call('submit_task', {
            'request_id': 'req-other', 'agent': 'other', 'prompt': 'p',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })
        self._wait_terminal(svc, t_other['id'])

        def check_lock(_):
            entered.set()
            release.wait(3.0)

        src._on_read = check_lock
        submit_result = []
        t = threading.Thread(target=lambda: submit_result.append(svc.call('submit_task', {
            'request_id': 'req-slow-quota', 'agent': 'codex', 'prompt': 'p2',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })))
        t.start()
        self.assertTrue(entered.wait(1.0))
        # While quota query is blocked on release.wait(3.0), service.lock is NOT held by it
        # and get_task returns immediately.
        acquired = svc.lock.acquire(timeout=0.5)
        lock_held_during_read.append(not acquired)
        if acquired:
            svc.lock.release()
        t0 = time.monotonic()
        got = svc.call('get_task', {'task_id': t_other['id']})
        self.assertEqual(got['id'], t_other['id'])
        self.assertLess(time.monotonic() - t0, 1.0)
        release.set()
        t.join(3.0)
        self.assertEqual(lock_held_during_read, [False])
        self.assertEqual(len(submit_result), 1)
        self._wait_terminal(svc, submit_result[0]['id'])

    def test_stale_lease_does_not_trigger_switch(self):
        src = FakeQuotaSource(
            _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=10, active_account=1),
            clock=lambda: self.now[0],
        )
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc = self._make_service({'agy_g': FakeAdapter('antigravity_gemini')}, quota_manager=qm)
        wid = self._create_wi(svc)
        svc.call('claim_controller', {'request_id': 'cl-1', 'task_id': wid, 'controller_id': 'ctrl-a'})
        with self.assertRaises(HubError) as ctx:
            svc.call('submit_task', {
                'request_id': 'req-stale', 'agent': 'agy_g', 'prompt': 'p',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
                'controller_id': 'ctrl-a', 'controller_epoch': 0,
            })
        self.assertEqual(ctx.exception.code, 'CONTROLLER_STALE')
        self.assertEqual(src.select_calls, [])

    def test_request_waiting_behind_a_successful_switch_is_dispatched(self):
        active = [1]

        def do_select(_account_id):
            active[0] = 2
            return True, None

        src = FakeQuotaSource(
            lambda _: _orca_payload(self.now[0], acc1_gemini=97, acc1_claude=20, acc2_gemini=15, acc2_claude=30,
                                    active_account=active[0]),
            clock=lambda: self.now[0], select_fn=do_select)
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc = self._make_service({'agy_g': FakeAdapter('antigravity_gemini')}, quota_manager=qm)
        wid = self._create_wi(svc)

        gate = _GatedLock(svc)
        first, second = (self._submit_async(svc, wid, rid) for rid in ('req-first', 'req-second'))
        gate.wait_for(2)
        gate.release()  # both saw the exhausted account; whichever is first switches
        tasks = [first(), second()]
        self.assertNotEqual(tasks[0]['id'], tasks[1]['id'])
        self.assertEqual(src.select_calls, [FAKE_ACCOUNT_ID_2], 'the account is switched once')
        for task in tasks:
            self._wait_terminal(svc, task['id'])

    def _submit_async(self, svc, wid, request_id, **extra):
        box = {}

        def run():
            try:
                box['result'] = svc.call('submit_task', {
                    'request_id': request_id, 'agent': 'agy_g', 'prompt': request_id,
                    'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid, **extra})
            except HubError as error:
                box['error'] = error

        thread = threading.Thread(target=run, daemon=True)
        thread.start()

        def outcome():
            thread.join(10)
            self.assertFalse(thread.is_alive())
            if 'error' in box:
                raise box['error']
            return box['result']
        return outcome

    def test_lease_lost_while_waiting_for_the_switch_lock_does_not_switch(self):
        src = FakeQuotaSource(
            _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=10, active_account=1),
            clock=lambda: self.now[0])
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc = self._make_service({'agy_g': FakeAdapter('antigravity_gemini')}, quota_manager=qm)
        wid = self._create_wi(svc)
        epoch = svc.call('claim_controller', {
            'request_id': 'cl-a', 'task_id': wid, 'controller_id': 'ctrl-a'})['controller_epoch']
        gate = _GatedLock(svc)
        outcome = self._submit_async(svc, wid, 'req-lost', controller_id='ctrl-a', controller_epoch=epoch)
        gate.wait_for(1)
        svc.call('claim_controller', {'request_id': 'cl-b', 'task_id': wid, 'controller_id': 'ctrl-b'})
        gate.release()
        with self.assertRaises(HubError) as ctx:
            outcome()
        self.assertEqual(ctx.exception.code, 'CONTROLLER_STALE')
        self.assertEqual(src.select_calls, [])
        self.assertEqual(svc._switching_providers, set())

    def test_submit_that_cannot_wait_for_the_switch_is_refused_and_retryable(self):
        src = FakeQuotaSource(Snapshot(checked_at=self.now[0], reason='timeout'), clock=lambda: self.now[0])
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc = self._make_service({'agy_g': FakeAdapter('antigravity_gemini')}, quota_manager=qm)
        wid = self._create_wi(svc)
        with svc.lock:
            svc._switching_providers.add('antigravity')
        svc._quota_switch_lock.acquire()
        with mock.patch('agent_hub.service.QUOTA_FLOW_MAX_SECONDS', 0.2), self.assertRaises(HubError) as ctx:
            self._submit_async(svc, wid, 'req-late')()
        self.assertEqual(ctx.exception.code, 'QUOTA_SWITCHING')
        self.assertIsNone(svc.store.by_request('req-late'))
        with svc.lock:
            svc._switching_providers.clear()
        svc._quota_switch_lock.release()
        self._wait_terminal(svc, self._submit_async(svc, wid, 'req-late')()['id'])

    def test_submit_during_an_unverified_switch_waits_for_the_rollback(self):
        active, selecting, resume = [1], threading.Event(), threading.Event()

        def do_select(account_id):
            active[0] = 2 if account_id == FAKE_ACCOUNT_ID_2 else 1
            if active[0] == 2:
                selecting.set()
                resume.wait(10)
            return True, None

        def payload(_):
            # The candidate looked fine before the switch but is exhausted once it is active.
            return _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=10 if active[0] == 1 else 99,
                                 active_account=active[0])

        src = FakeQuotaSource(payload, clock=lambda: self.now[0], select_fn=do_select)
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc = self._make_service({'agy_g': FakeAdapter('antigravity_gemini')}, quota_manager=qm)
        wid = self._create_wi(svc)
        gate = _GatedLock(svc)
        gate.release()
        first = self._submit_async(svc, wid, 'req-1')
        self.assertTrue(selecting.wait(5))
        qm.invalidate()  # as during the verification: no reading yet
        second = self._submit_async(svc, wid, 'req-2')
        gate.wait_for(2)
        self.assertIsNone(svc.store.by_request('req-2'))
        resume.set()
        for outcome in (first, second):
            with self.assertRaises(HubError) as ctx:
                outcome()
            self.assertEqual(ctx.exception.code, 'QUOTA_EXHAUSTED')
        self.assertIsNone(svc.store.by_request('req-2'))
        self.assertEqual(src.select_calls, [FAKE_ACCOUNT_ID_2, FAKE_ACCOUNT_ID_1])

    def test_auto_switch_success_cooldown_and_privacy_redaction(self):
        active = [1]

        def make_snap(_):
            return _orca_payload(
                self.now[0],
                acc1_gemini=97, acc1_claude=20,
                acc2_gemini=15, acc2_claude=30,
                active_account=active[0],
            )

        def do_select(account_id):
            self.assertEqual(account_id, FAKE_ACCOUNT_ID_2)
            active[0] = 2
            return True, None

        src = FakeQuotaSource(make_snap, clock=lambda: self.now[0], select_fn=do_select)
        qm = QuotaManager(src, options={'auto_switch': True, 'switch_cooldown_seconds': 1800}, clock=lambda: self.now[0])
        svc = self._make_service({'agy_g': FakeAdapter('antigravity_gemini')}, quota_manager=qm)
        wid = self._create_wi(svc)

        # Capture logs to assert zero privacy leaks
        log_records = []

        class Collector(logging.Handler):
            def emit(self, record):
                log_records.append(self.format(record))

        handler = Collector()
        logging.getLogger('agent_hub').addHandler(handler)
        self.addCleanup(lambda: logging.getLogger('agent_hub').removeHandler(handler))

        listed = svc.call('list_agents', {})['agy_g']['quota']
        self.assertEqual((listed['state'], listed.get('switchable')), ('exhausted', True))
        self.assertEqual(src.select_calls, [])
        task = svc.call('submit_task', {
            'request_id': 'req-sw-ok', 'agent': 'agy_g', 'prompt': 'p1',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })
        self.assertEqual(src.select_calls, [FAKE_ACCOUNT_ID_2])
        events = svc.store.events(task['id'])['events']
        sw_events = [e for e in events if e['kind'] == 'system' and e['data'].get('event') == 'quota_account_switched']
        self.assertEqual(len(sw_events), 1)
        self.assertIn('Antigravity 账号 1 → 账号 2', sw_events[0]['data']['message'])
        self._wait_terminal(svc, task['id'])

        # Now exhaust account 2 within cooldown -> must NOT switch back
        self.now[0] += 400
        src.set_payload(_orca_payload(
            self.now[0],
            acc1_gemini=10, acc1_claude=10,
            acc2_gemini=99, acc2_claude=10,
            active_account=2,
        ))
        err_text = ''
        with self.assertRaises(HubError) as ctx:
            svc.call('submit_task', {
                'request_id': 'req-cooldown', 'agent': 'agy_g', 'prompt': 'p2',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
            })
        self.assertEqual(ctx.exception.code, 'QUOTA_EXHAUSTED')
        self.assertEqual(ctx.exception.details.get('switch_reason'), 'cooldown')
        self.assertEqual(len(src.select_calls), 1)
        err_text = json.dumps(ctx.exception.payload(), ensure_ascii=False)

        # Privacy check across RPC responses, events, errors, logs, and raw SQLite DB
        agents_resp = json.dumps(svc.call('list_agents', {'verbose': True}), ensure_ascii=False)
        self.assertNotIn('switchable', agents_resp, 'cooling down: a dispatch would be refused')
        task_resp = json.dumps(task, ensure_ascii=False)
        events_resp = json.dumps(events, ensure_ascii=False)
        logs_text = '\n'.join(log_records)
        with sqlite3.connect(str(self.root / 'tasks.db')) as conn:
            db_dump = '\n'.join(conn.iterdump())
        for secret in (FAKE_EMAIL_1, FAKE_EMAIL_2, FAKE_ACCOUNT_ID_1, FAKE_ACCOUNT_ID_2, FAKE_ORCA_ERROR_TEXT):
            for surface_name, text in (
                ('task_resp', task_resp),
                ('agents_resp', agents_resp),
                ('events_resp', events_resp),
                ('err_text', err_text),
                ('logs_text', logs_text),
                ('db_dump', db_dump),
            ):
                self.assertNotIn(secret, text, f'leaked {secret} in {surface_name}')

    def test_auto_switch_blocked_by_other_used_pool_failure_and_still_exhausted(self):
        # 1. Hurting another used Antigravity pool blocks switch
        src = FakeQuotaSource(
            _orca_payload(self.now[0], acc1_gemini=98, acc1_claude=20, acc2_gemini=10, acc2_claude=96, active_account=1),
            clock=lambda: self.now[0],
        )
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc = self._make_service({
            'agy_g': FakeAdapter('antigravity_gemini'),
            'agy_c': FakeAdapter('antigravity_claude_gpt'),
        }, quota_manager=qm)
        wid = self._create_wi(svc)
        with self.assertRaises(HubError) as ctx:
            svc.call('submit_task', {
                'request_id': 'req-hurt', 'agent': 'agy_g', 'prompt': 'p',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
            })
        self.assertEqual(ctx.exception.code, 'QUOTA_EXHAUSTED')
        self.assertEqual(src.select_calls, [])

        # 2. Switch failure still triggers cooldown
        src_fail = FakeQuotaSource(
            _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=10, active_account=1),
            clock=lambda: self.now[0],
            select_fn=lambda _: (False, 'switch_failed'),
        )
        qm_fail = QuotaManager(src_fail, options={'auto_switch': True, 'switch_cooldown_seconds': 1800}, clock=lambda: self.now[0])
        svc_fail = Service(Path(self.tmp.name) / 'hub2', {'agy_g': FakeAdapter('antigravity_gemini')}, quota_manager=qm_fail)
        self.addCleanup(svc_fail.close)
        wid2 = self._create_wi(svc_fail)
        with self.assertRaises(HubError) as ctx2:
            svc_fail.call('submit_task', {
                'request_id': 'req-f1', 'agent': 'agy_g', 'prompt': 'p',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid2,
            })
        self.assertEqual(ctx2.exception.code, 'QUOTA_EXHAUSTED')
        self.assertEqual(ctx2.exception.details.get('switch_reason'), 'switch_failed')
        self.assertEqual(len(src_fail.select_calls), 1)
        # Second attempt hits cooldown without calling select_account again
        with self.assertRaises(HubError) as ctx3:
            svc_fail.call('submit_task', {
                'request_id': 'req-f2', 'agent': 'agy_g', 'prompt': 'p',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid2,
            })
        self.assertEqual(ctx3.exception.details.get('switch_reason'), 'cooldown')
        self.assertEqual(len(src_fail.select_calls), 1)

        # 3. Switch succeeds in Orca but new account is still exhausted -> QUOTA_EXHAUSTED + cooldown
        active3 = [1]

        def snap3(_):
            if active3[0] == 1:
                return _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=10, active_account=1)
            return _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=99, active_account=2)

        def sel3(aid):
            active3[0] = 2 if aid == FAKE_ACCOUNT_ID_2 else 1
            return True, None

        src_still = FakeQuotaSource(snap3, clock=lambda: self.now[0], select_fn=sel3)
        qm_still = QuotaManager(src_still, options={'auto_switch': True, 'switch_cooldown_seconds': 1800}, clock=lambda: self.now[0])
        svc_still = Service(Path(self.tmp.name) / 'hub3', {'agy_g': FakeAdapter('antigravity_gemini')}, quota_manager=qm_still)
        self.addCleanup(svc_still.close)
        wid3 = self._create_wi(svc_still)
        with self.assertRaises(HubError) as ctx4:
            svc_still.call('submit_task', {
                'request_id': 'req-still', 'agent': 'agy_g', 'prompt': 'p',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid3,
            })
        self.assertEqual(ctx4.exception.code, 'QUOTA_EXHAUSTED')
        self.assertEqual(ctx4.exception.details.get('switch_reason'), 'still_exhausted')
        self.assertEqual(src_still.select_calls, [FAKE_ACCOUNT_ID_2, FAKE_ACCOUNT_ID_1])
        self.assertEqual(active3[0], 1)

    def test_auto_switch_blocked_by_active_task_and_scheduler_pauses_only_switching_provider(self):
        # Part A: Active antigravity task blocks switching with hint
        release_run = threading.Event()
        agy_started = threading.Event()

        def hold_run(task, cancel, event):
            agy_started.set()
            release_run.wait(5.0)
            return {'answer': 'done', 'session_id': 's1'}

        src = FakeQuotaSource(_orca_payload(self.now[0], acc1_gemini=10, acc2_gemini=10, active_account=1), clock=lambda: self.now[0])
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc = self._make_service({
            'agy_g': FakeAdapter('antigravity_gemini', run_fn=hold_run),
            'agy_c': FakeAdapter('antigravity_claude_gpt'),
        }, quota_manager=qm)
        wid = self._create_wi(svc)
        t_running = svc.call('submit_task', {
            'request_id': 'req-run', 'agent': 'agy_g', 'prompt': 'p',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })
        self.assertTrue(agy_started.wait(2.0))

        self.now[0] += 400
        src.set_payload(_orca_payload(self.now[0], acc1_gemini=10, acc1_claude=98, acc2_gemini=10, acc2_claude=10, active_account=1))
        with self.assertRaises(HubError) as ctx:
            svc.call('submit_task', {
                'request_id': 'req-while-running', 'agent': 'agy_c', 'prompt': 'p2',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
            })
        self.assertEqual(ctx.exception.code, 'QUOTA_EXHAUSTED')
        self.assertEqual(ctx.exception.details.get('switch_reason'), 'active_tasks')
        self.assertIn('switch_hint', ctx.exception.details)
        self.assertEqual(src.select_calls, [])
        release_run.set()
        self._wait_terminal(svc, t_running['id'])

        # Part B: During switching, scheduler pauses antigravity queued tasks but dispatches codex normally
        switch_entered = threading.Event()
        switch_release = threading.Event()
        active_b = [1]

        def slow_select(_):
            switch_entered.set()
            switch_release.wait(5.0)
            active_b[0] = 2
            return True, None

        def snap_b(_):
            return _orca_payload(
                self.now[0], codex_used=10,
                acc1_gemini=98, acc1_claude=20,
                acc2_gemini=10, acc2_claude=20,
                active_account=active_b[0],
            )

        agy_c_adapter = FakeAdapter('antigravity_claude_gpt')
        codex_adapter = FakeAdapter('codex')
        src_b = FakeQuotaSource(snap_b, clock=lambda: self.now[0], select_fn=slow_select)
        qm_b = QuotaManager(src_b, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc_b = Service(Path(self.tmp.name) / 'hub_sched', {
            'agy_g': FakeAdapter('antigravity_gemini'),
            'agy_c': agy_c_adapter,
            'codex': codex_adapter,
        }, concurrency=4, quota_manager=qm_b)
        self.addCleanup(svc_b.close)
        wid_b = self._create_wi(svc_b)

        # Start switching via agy_g submit in background
        sw_res = []
        sw_thread = threading.Thread(target=lambda: sw_res.append(svc_b.call('submit_task', {
            'request_id': 'req-trigger-sw', 'agent': 'agy_g', 'prompt': 'p',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid_b,
        })))
        sw_thread.start()
        self.assertTrue(switch_entered.wait(2.0))

        # Queue an agy_c task and a codex task while switching is in progress
        t_agy_queued = svc_b.call('submit_task', {
            'request_id': 'req-agy-q', 'agent': 'agy_c', 'prompt': 'p',
            'force_quota': True,  # otherwise the submit itself waits for the switch
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid_b,
        })
        t_codex = svc_b.call('submit_task', {
            'request_id': 'req-codex-go', 'agent': 'codex', 'prompt': 'p',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid_b,
        })
        # Codex finishes immediately while agy_c remains queued
        self._wait_terminal(svc_b, t_codex['id'], timeout=3.0)
        self.assertEqual(codex_adapter.runs, 1)
        self.assertEqual(agy_c_adapter.runs, 0)
        self.assertEqual(svc_b.call('get_task', {'task_id': t_agy_queued['id']})['state'], 'queued')

        # Finish switch -> agy_c wakes up and completes
        switch_release.set()
        sw_thread.join(3.0)
        self._wait_terminal(svc_b, t_agy_queued['id'], timeout=3.0)
        self._wait_terminal(svc_b, sw_res[0]['id'], timeout=3.0)
        self.assertEqual(agy_c_adapter.runs, 1)

    def test_quota_error_failure_invalidates_pool_cache(self):
        def fail_quota(task, cancel, event):
            raise HubError('CLI_FAILED', 'Codex turn.failed: HTTP 429 rate limit exceeded')

        def fail_normal(task, cancel, event):
            raise HubError('CLI_FAILED', 'AssertionError on line 429')

        src = FakeQuotaSource(_orca_payload(self.now[0], codex_used=10, claude_used=10), clock=lambda: self.now[0])
        qm = QuotaManager(src, options={'cache_seconds': 300}, clock=lambda: self.now[0])
        svc = self._make_service({
            'codex': FakeAdapter('codex', run_fn=fail_quota),
            'claude': FakeAdapter('claude', run_fn=fail_normal),
        }, quota_manager=qm)
        wid = self._create_wi(svc)

        # Normal failure with bare 429 must NOT invalidate claude cache
        t_norm = svc.call('submit_task', {
            'request_id': 'req-norm-fail', 'agent': 'claude', 'prompt': 'p',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })
        self._wait_terminal(svc, t_norm['id'])
        self.assertEqual(qm.peek('claude')['state'], 'normal')

        # Quota failure MUST invalidate codex cache immediately
        t_q = svc.call('submit_task', {
            'request_id': 'req-quota-fail', 'agent': 'codex', 'prompt': 'p',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })
        self._wait_terminal(svc, t_q['id'])
        self.assertEqual(qm.peek('codex')['state'], 'unknown')
        self.assertEqual(qm.peek('codex')['reason'], 'stale')
        # Next dispatch refreshes from source
        reads_before = src.read_calls
        src.set_payload(_orca_payload(self.now[0], codex_used=99, claude_used=10))
        with self.assertRaises(HubError) as ctx:
            svc.call('submit_task', {
                'request_id': 'req-after-inv', 'agent': 'codex', 'prompt': 'p',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
            })
        self.assertEqual(ctx.exception.code, 'QUOTA_EXHAUSTED')
        self.assertEqual(src.read_calls, reads_before + 1)

    def test_mcp_force_quota_omitted_when_false(self):
        recorded = []

        def fake_invoke(name, arguments):
            recorded.append((name, dict(arguments)))
            return {'id': 't-1'}

        with mock.patch.object(mcp_server, 'invoke', side_effect=fake_invoke):
            mcp_server.submit_task(
                request_id='r1', agent='codex', prompt='p', cwd='/tmp', mode='read_only',
                work_item_id='wi-1', controller='c1',
            )
            mcp_server.submit_task(
                request_id='r2', agent='codex', prompt='p', cwd='/tmp', mode='read_only',
                work_item_id='wi-1', controller='c1', force_quota=True,
            )
            mcp_server.continue_task(request_id='r3', task_id='t1', prompt='p')
            mcp_server.continue_task(request_id='r4', task_id='t1', prompt='p', force_quota=True)
            mcp_server.switch_executor(request_id='r5', task_id='t1', agent='claude', mode='read_only', prompt='p')
            mcp_server.switch_executor(
                request_id='r6', task_id='t1', agent='claude', mode='read_only', prompt='p', force_quota=True)

        self.assertNotIn('force_quota', recorded[0][1])
        self.assertIs(recorded[1][1]['force_quota'], True)
        self.assertNotIn('force_quota', recorded[2][1])
        self.assertIs(recorded[3][1]['force_quota'], True)
        self.assertNotIn('force_quota', recorded[4][1])
        self.assertIs(recorded[5][1]['force_quota'], True)


class QuotaReworkRegressionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'hub'
        self.ws = Path(self.tmp.name) / 'ws'
        self.ws.mkdir(parents=True)
        self.now = [1_700_000_000.0]

    def _make_service(self, adapters, quota_manager=None, subdir='hub'):
        svc = Service(Path(self.tmp.name) / subdir, adapters, concurrency=4, quota_manager=quota_manager)
        self.addCleanup(svc.close)
        return svc

    def _create_wi(self, svc, req_id='wi-1'):
        return svc.call('create_work_item', {'request_id': req_id, 'title': 'test'})['work_item_id']

    def _wait_terminal(self, svc, task_id, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            t = svc.call('get_task', {'task_id': task_id})
            if t['state'] in {'succeeded', 'failed', 'cancelled', 'timed_out', 'interrupted', 'delivery_unknown'}:
                return t
            time.sleep(0.05)
        self.fail(f'task {task_id} did not finish')

    def test_epoch_prevents_stale_inflight_read_from_overwriting_after_invalidate(self):
        read1_entered = threading.Event()
        read1_release = threading.Event()

        def scripted_read(call_num):
            if call_num == 1:
                read1_entered.set()
                read1_release.wait(3.0)
                return _orca_payload(self.now[0], codex_used=10)
            return _orca_payload(self.now[0], codex_used=96)

        src = FakeQuotaSource(scripted_read, clock=lambda: self.now[0])
        qm = QuotaManager(src, options={'timeout_seconds': 3}, clock=lambda: self.now[0])

        t1_out = []
        t1 = threading.Thread(target=lambda: t1_out.append(qm.refresh_for_pool('codex')))
        t1.start()
        self.assertTrue(read1_entered.wait(1.0))

        # Invalidate while read #1 is still in flight
        qm.invalidate('codex')

        t2_out = []
        t2 = threading.Thread(target=lambda: t2_out.append(qm.refresh_for_pool('codex')))
        t2.start()
        time.sleep(0.05)
        # Release stale read #1: it must NOT populate cache or satisfy t2
        read1_release.set()
        t1.join(3.0)
        t2.join(3.0)

        self.assertEqual(src.read_calls, 2)
        self.assertEqual(len(t2_out), 1)
        self.assertEqual(t2_out[0]['used_percent'], 96)
        self.assertEqual(t2_out[0]['state'], 'exhausted')
        self.assertEqual(qm.peek('codex')['used_percent'], 96)

    def test_quota_provider_counts_antigravity_without_model_or_null_pool(self):
        # Adapter declarations: Antigravity always has quota_provider='antigravity'
        self.assertEqual(Antigravity('agy', model=None).quota_provider, 'antigravity')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = {'agents': {'antigravity': {'executable': 'agy', 'model': 'gemini-4-neon', 'quota_pool': None}}}
            (root / 'config.json').write_text(json.dumps(cfg), encoding='utf-8')
            loaded = load_adapters(root)
            self.assertIsNone(loaded['antigravity'].quota_pool)
            self.assertEqual(loaded['antigravity'].quota_provider, 'antigravity')

        # Active task on an Antigravity executor with quota_pool=None must block switching
        release_run = threading.Event()
        started = threading.Event()

        def hold_run(task, cancel, event):
            started.set()
            release_run.wait(5.0)
            return {'answer': 'ok', 'session_id': 's1'}

        src = FakeQuotaSource(
            _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=10, active_account=1),
            clock=lambda: self.now[0],
        )
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc = self._make_service({
            'agy_unmapped': FakeAdapter(None, run_fn=hold_run, quota_provider='antigravity'),
            'agy_g': FakeAdapter('antigravity_gemini', quota_provider='antigravity'),
        }, quota_manager=qm, subdir='hub_prov1')
        wid = self._create_wi(svc)
        t_run = svc.call('submit_task', {
            'request_id': 'req-unmapped', 'agent': 'agy_unmapped', 'prompt': 'p',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })
        self.assertTrue(started.wait(2.0))
        with self.assertRaises(HubError) as ctx:
            svc.call('submit_task', {
                'request_id': 'req-blocked-by-unmapped', 'agent': 'agy_g', 'prompt': 'p',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
            })
        self.assertEqual(ctx.exception.code, 'QUOTA_EXHAUSTED')
        self.assertEqual(ctx.exception.details.get('switch_reason'), 'active_tasks')
        self.assertEqual(src.select_calls, [])
        release_run.set()
        self._wait_terminal(svc, t_run['id'])

        # Scheduler must pause queued task on quota_pool=None Antigravity executor while switching
        sw_entered = threading.Event()
        sw_release = threading.Event()
        active_b = [1]

        def slow_select(_):
            sw_entered.set()
            sw_release.wait(5.0)
            active_b[0] = 2
            return True, None

        src_b = FakeQuotaSource(
            lambda _: _orca_payload(self.now[0], codex_used=10, acc1_gemini=98, acc2_gemini=10, active_account=active_b[0]),
            clock=lambda: self.now[0], select_fn=slow_select,
        )
        agy_unmapped = FakeAdapter(None, quota_provider='antigravity')
        codex_adp = FakeAdapter('codex', quota_provider='codex')
        qm_b = QuotaManager(src_b, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc_b = self._make_service({
            'agy_g': FakeAdapter('antigravity_gemini', quota_provider='antigravity'),
            'agy_unmapped': agy_unmapped,
            'codex': codex_adp,
        }, quota_manager=qm_b, subdir='hub_prov2')
        wid_b = self._create_wi(svc_b)

        sw_out = []
        sw_t = threading.Thread(target=lambda: sw_out.append(svc_b.call('submit_task', {
            'request_id': 'req-sw-prov', 'agent': 'agy_g', 'prompt': 'p',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid_b,
        })))
        sw_t.start()
        self.assertTrue(sw_entered.wait(2.0))

        t_u = svc_b.call('submit_task', {
            'request_id': 'req-u-q', 'agent': 'agy_unmapped', 'prompt': 'p',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid_b,
        })
        t_c = svc_b.call('submit_task', {
            'request_id': 'req-c-go', 'agent': 'codex', 'prompt': 'p',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid_b,
        })
        self._wait_terminal(svc_b, t_c['id'], timeout=3.0)
        self.assertEqual(codex_adp.runs, 1)
        self.assertEqual(agy_unmapped.runs, 0)
        self.assertEqual(svc_b.call('get_task', {'task_id': t_u['id']})['state'], 'queued')
        sw_release.set()
        sw_t.join(3.0)
        self._wait_terminal(svc_b, t_u['id'], timeout=3.0)
        self._wait_terminal(svc_b, sw_out[0]['id'], timeout=3.0)

    def test_timeout_seconds_max_10_and_new_config_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            opts = quota_options(root)
            self.assertEqual(opts['cache_seconds'], 120)
            self.assertEqual(opts['near_limit_cache_seconds'], 15)
            self.assertEqual(opts['timeout_seconds'], 10)

            (root / 'config.json').write_text(json.dumps({'quota': {'timeout_seconds': 11}}), encoding='utf-8')
            with self.assertRaises(HubError) as ctx:
                quota_options(root)
            self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')

    def test_failed_reread_turns_unknown_and_backs_off(self):
        src = FakeQuotaSource(_orca_payload(self.now[0], codex_used=99), clock=lambda: self.now[0])
        qm = QuotaManager(src, clock=lambda: self.now[0])
        self.assertEqual(qm.refresh_for_pool('codex')['state'], 'exhausted')

        self.now[0] += 16
        src.set_payload(Snapshot(checked_at=self.now[0], reason='timeout'))
        result = qm.refresh_for_pool('codex')
        self.assertEqual((result['state'], result['reason']), ('unknown', 'timeout'))
        self.assertEqual(qm.peek('codex')['state'], 'unknown')
        self.now[0] += 20
        qm.refresh_for_pool('codex')
        self.assertEqual(src.read_calls, 2, 'failures are cached briefly')
        self.now[0] += 41
        src.set_payload(_orca_payload(self.now[0], codex_used=99))
        self.assertEqual(qm.refresh_for_pool('codex')['state'], 'exhausted')

    def test_timed_out_wait_for_a_reread_drops_the_old_reading(self):
        started, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)

        def on_read(call):
            if call == 2:
                started.set()
                finish.wait(10)

        src = FakeQuotaSource(_orca_payload(self.now[0], codex_used=99), clock=lambda: self.now[0], on_read=on_read)
        qm = QuotaManager(src, clock=lambda: self.now[0])
        self.assertEqual(qm.refresh_for_pool('codex')['state'], 'exhausted')
        self.now[0] += 16
        reader = threading.Thread(target=qm.refresh_for_pool, args=('codex',), daemon=True)
        reader.start()
        self.assertTrue(started.wait(5))
        result = qm.refresh_for_pool('codex', deadline=time.monotonic() + 0.1)
        self.assertEqual((result['state'], result['reason']), ('unknown', 'timeout'))
        self.assertEqual(qm.peek('codex')['state'], 'unknown')
        finish.set()
        reader.join(5)
        self.assertEqual(qm.peek('codex')['state'], 'exhausted')

    def test_unreadable_pool_is_reread_after_the_failure_ttl(self):
        broken = _orca_payload(self.now[0])
        broken['result']['rateLimits']['codex'] = {'status': 'unavailable'}
        src = FakeQuotaSource(broken, clock=lambda: self.now[0])
        qm = QuotaManager(src, options={'cache_seconds': 86400}, clock=lambda: self.now[0])
        self.assertEqual(qm.refresh_for_pool('codex')['state'], 'unknown')
        self.now[0] += 30
        qm.refresh_for_pool('codex')
        self.assertEqual(src.read_calls, 1)
        self.now[0] += 31
        src.set_payload(_orca_payload(self.now[0], codex_used=99))
        self.assertEqual(qm.refresh_for_pool('codex')['state'], 'exhausted')

    def test_percent_above_100_is_bad_data(self):
        for used, state in ((100, 'exhausted'), (999, 'unknown')):
            src = FakeQuotaSource(_orca_payload(self.now[0], codex_used=used, acc1_gemini=used),
                                  clock=lambda: self.now[0])
            qm = QuotaManager(src, clock=lambda: self.now[0])
            for pool in ('codex', 'antigravity_gemini'):
                self.assertEqual(qm.refresh_for_pool(pool)['state'], state)

    def test_post_switch_verify_protects_other_pool_when_target_is_unreadable(self):
        active = [1]

        def payload(_):
            data = _orca_payload(self.now[0], acc1_gemini=98, acc1_claude=20, acc2_gemini=10,
                                 acc2_claude=20 if active[0] == 1 else 99, active_account=active[0])
            if active[0] == 2:
                for bucket in data['result']['rateLimits']['antigravity']['buckets']:
                    if bucket['group'] == 'Gemini Models':
                        bucket['usedPercent'] = None
            return data

        def sel(aid):
            active[0] = 2 if aid == FAKE_ACCOUNT_ID_2 else 1
            return True, None

        src = FakeQuotaSource(payload, clock=lambda: self.now[0], select_fn=sel)
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        qm.refresh_for_pool('antigravity_gemini')
        plan, _ = qm.plan_switch('antigravity_gemini', {'antigravity_gemini', 'antigravity_claude_gpt'})
        result = qm.execute_switch(plan)
        self.assertEqual(result['reason'], 'other_pool_exhausted')
        self.assertEqual(src.select_calls, [FAKE_ACCOUNT_ID_2, FAKE_ACCOUNT_ID_1])

    def test_timeout_kills_children_that_outlive_the_cli(self):
        for parent_exits in (True, False):
            with self.subTest(parent_exits=parent_exits), tempfile.TemporaryDirectory() as tmp:
                pid_file = Path(tmp) / 'child.pid'
                script = _write_fake_orca(Path(tmp), f'''
import os, subprocess, sys, time
code = ("import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(30)")
subprocess.Popen([sys.executable, "-c", code])
while not (os.path.exists({str(pid_file)!r}) and os.path.getsize({str(pid_file)!r})):
    time.sleep(0.02)
{'sys.exit(0)' if parent_exits else 'time.sleep(30)'}
''')
                snap = OrcaQuotaSource(orca_cli=str(script), timeout_seconds=2).read()
                self.assertEqual(snap.reason, 'timeout')
                child = int(pid_file.read_text())
                for _ in range(50):
                    try:
                        os.kill(child, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.05)
                else:
                    os.kill(child, 9)
                    self.fail('child survived the timeout')

    def test_switch_blocked_when_other_used_pool_unknown_and_candidate_exhausted(self):
        payload = _orca_payload(
            self.now[0],
            acc1_gemini=98, acc1_claude=20,
            acc2_gemini=10, acc2_claude=97,
            active_account=1,
        )
        # Make current account's claude_gpt bucket missing -> unknown
        payload['result']['rateLimits']['antigravity']['buckets'] = [
            payload['result']['rateLimits']['antigravity']['buckets'][0],
        ]
        src = FakeQuotaSource(payload, clock=lambda: self.now[0])
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc = self._make_service({
            'agy_g': FakeAdapter('antigravity_gemini', quota_provider='antigravity'),
            'agy_c': FakeAdapter('antigravity_claude_gpt', quota_provider='antigravity'),
        }, quota_manager=qm, subdir='hub_other_unk')
        wid = self._create_wi(svc)
        with self.assertRaises(HubError) as ctx:
            svc.call('submit_task', {
                'request_id': 'req-other-unk', 'agent': 'agy_g', 'prompt': 'p',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
            })
        self.assertEqual(ctx.exception.code, 'QUOTA_EXHAUSTED')
        self.assertEqual(src.select_calls, [])

    def test_expired_resets_at_throttled_by_near_limit_cache_seconds(self):
        # First read: resetsAt is 5s in the future (not yet expired)
        src = FakeQuotaSource(
            _orca_payload(self.now[0], codex_used=98, resets_offset=5),
            clock=lambda: self.now[0],
        )
        qm = QuotaManager(src, options={'cache_seconds': 120, 'near_limit_cache_seconds': 15}, clock=lambda: self.now[0])
        r1 = qm.refresh_for_pool('codex')
        self.assertEqual(r1['state'], 'exhausted')
        self.assertEqual(src.read_calls, 1)

        # Advance 6s so resetsAt has just passed; Orca still hasn't updated resetsAt
        stale_resets_payload = _orca_payload(self.now[0], codex_used=98, resets_offset=5)
        self.now[0] += 6
        src.set_payload(stale_resets_payload)
        r2 = qm.refresh_for_pool('codex')
        self.assertEqual(src.read_calls, 2)
        self.assertEqual(r2['state'], 'unknown')

        # Subsequent dispatches within near_limit_cache_seconds must NOT re-read
        self.now[0] += 5
        qm.refresh_for_pool('codex')
        self.assertEqual(src.read_calls, 2)
        self.now[0] += 9
        qm.refresh_for_pool('codex')
        self.assertEqual(src.read_calls, 2)

        # Once near_limit_cache_seconds (15s) has elapsed, re-read happens
        self.now[0] += 1
        qm.refresh_for_pool('codex')
        self.assertEqual(src.read_calls, 3)

    def test_switch_executor_auto_switch_succeeds_cleanly(self):
        active = [1]

        def snap(_):
            return _orca_payload(
                self.now[0], codex_used=10,
                acc1_gemini=98, acc1_claude=20,
                acc2_gemini=15, acc2_claude=20,
                active_account=active[0],
            )

        def sel(aid):
            active[0] = 2 if aid == FAKE_ACCOUNT_ID_2 else 1
            return True, None

        src = FakeQuotaSource(snap, clock=lambda: self.now[0], select_fn=sel)
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc = self._make_service({
            'codex': FakeAdapter('codex', quota_provider='codex'),
            'agy_g': FakeAdapter('antigravity_gemini', quota_provider='antigravity'),
        }, quota_manager=qm, subdir='hub_sw_exec')
        wid = self._create_wi(svc)
        t1 = svc.call('submit_task', {
            'request_id': 'req-sw-root', 'agent': 'codex', 'prompt': 'p1',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })
        self._wait_terminal(svc, t1['id'])

        t2 = svc.call('switch_executor', {
            'request_id': 'req-sw-exec-ok', 'task_id': t1['id'],
            'agent': 'agy_g', 'mode': 'read_only', 'prompt': 'continue on agy',
        })
        self.assertEqual(src.select_calls, [FAKE_ACCOUNT_ID_2])
        self.assertEqual(t2['agent'], 'agy_g')
        events = svc.store.events(t2['id'])['events']
        sw_events = [e for e in events if e['kind'] == 'system' and e['data'].get('event') == 'quota_account_switched']
        self.assertEqual(len(sw_events), 1)
        # Replay returns same task and verification_requests has exactly one completed row
        replay = svc.call('switch_executor', {
            'request_id': 'req-sw-exec-ok', 'task_id': t1['id'],
            'agent': 'agy_g', 'mode': 'read_only', 'prompt': 'continue on agy',
        })
        self.assertEqual(replay['id'], t2['id'])
        with sqlite3.connect(str(Path(self.tmp.name) / 'hub_sw_exec' / 'tasks.db')) as conn:
            rows = conn.execute(
                'SELECT request_id, response FROM verification_requests WHERE request_id=?',
                ('req-sw-exec-ok',),
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0][1])
        self._wait_terminal(svc, t2['id'])

    def test_near_limit_short_cache_and_updated_at_output(self):
        # updatedAt is 120s before checked_at
        src = FakeQuotaSource(
            _orca_payload(self.now[0], codex_used=50, claude_used=82, updated_offset=120),
            clock=lambda: self.now[0],
        )
        qm = QuotaManager(src, options={'cache_seconds': 120, 'near_limit_cache_seconds': 15}, clock=lambda: self.now[0])
        r_codex = qm.refresh_for_pool('codex')
        self.assertIn('updated_at', r_codex)
        self.assertIsNotNone(r_codex['updated_at'])
        self.assertNotEqual(r_codex['updated_at'], r_codex['checked_at'])
        self.assertEqual(src.read_calls, 1)

        # Normal pool (50% < 80%): 20s later still uses 120s cache
        self.now[0] += 20
        qm.refresh_for_pool('codex')
        self.assertEqual(src.read_calls, 1)

        # Near-limit pool (claude=82% >= 80%): 20s >= 15s triggers re-read
        qm.refresh_for_pool('claude')
        self.assertEqual(src.read_calls, 2)
        # 14s later: does NOT re-read
        self.now[0] += 14
        qm.refresh_for_pool('claude')
        self.assertEqual(src.read_calls, 2)
        # 1s later (15s total): DOES re-read
        self.now[0] += 1
        qm.refresh_for_pool('claude')
        self.assertEqual(src.read_calls, 3)

    def test_candidate_stale_up_to_6h_and_expired_window_recovered(self):
        # Account 2 has 41-minute-old reading with expired resetsAt (98% -> recovered to 0%)
        active = [1]

        def make_payload(_):
            p = _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=10, active_account=active[0])
            if active[0] == 1:
                acc2_rl = p['result']['rateLimits']['antigravityAccounts'][1]['rateLimits']
                acc2_rl['updatedAt'] = _ms(self.now[0] - 41 * 60)
                acc2_rl['buckets'][0]['usedPercent'] = 98
                acc2_rl['buckets'][0]['resetsAt'] = _ms(self.now[0] - 60)
            return p

        def sel(aid):
            active[0] = 2 if aid == FAKE_ACCOUNT_ID_2 else 1
            return True, None

        src = FakeQuotaSource(make_payload, clock=lambda: self.now[0], select_fn=sel)
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc = self._make_service({'agy_g': FakeAdapter('antigravity_gemini', quota_provider='antigravity')},
                                 quota_manager=qm, subdir='hub_cand_old')
        wid = self._create_wi(svc)
        t = svc.call('submit_task', {
            'request_id': 'req-cand-old', 'agent': 'agy_g', 'prompt': 'p',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })
        self.assertEqual(src.select_calls, [FAKE_ACCOUNT_ID_2])
        self._wait_terminal(svc, t['id'])

        # Candidate > 6h old must NOT be selected
        p_too_old = _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=10, active_account=1)
        p_too_old['result']['rateLimits']['antigravityAccounts'][1]['rateLimits']['updatedAt'] = _ms(self.now[0] - 6 * 3600 - 1)
        qm_old = QuotaManager(FakeQuotaSource(p_too_old, clock=lambda: self.now[0]),
                              options={'auto_switch': True}, clock=lambda: self.now[0])
        qm_old.refresh_for_pool('antigravity_gemini')
        plan, _ = qm_old.plan_switch('antigravity_gemini', {'antigravity_gemini'})
        self.assertIsNone(plan)

    def test_post_switch_verify_rollback_on_other_pool_exhausted_and_cooldown(self):
        active = [1]

        def make_payload(_):
            if active[0] == 1:
                return _orca_payload(
                    self.now[0],
                    acc1_gemini=98, acc1_claude=20,
                    acc2_gemini=10, acc2_claude=20,
                    active_account=1,
                )
            # After switching to account 2, fresh read reveals claude_gpt is actually exhausted!
            return _orca_payload(
                self.now[0],
                acc1_gemini=98, acc1_claude=20,
                acc2_gemini=10, acc2_claude=98,
                active_account=2,
            )

        def sel(aid):
            active[0] = 2 if aid == FAKE_ACCOUNT_ID_2 else 1
            return True, None

        src = FakeQuotaSource(make_payload, clock=lambda: self.now[0], select_fn=sel)
        qm = QuotaManager(src, options={'auto_switch': True, 'switch_cooldown_seconds': 1800}, clock=lambda: self.now[0])
        svc = self._make_service({
            'agy_g': FakeAdapter('antigravity_gemini', quota_provider='antigravity'),
            'agy_c': FakeAdapter('antigravity_claude_gpt', quota_provider='antigravity'),
        }, quota_manager=qm, subdir='hub_rb_other')
        wid = self._create_wi(svc)

        with self.assertRaises(HubError) as ctx:
            svc.call('submit_task', {
                'request_id': 'req-rb-1', 'agent': 'agy_g', 'prompt': 'p',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
            })
        self.assertEqual(ctx.exception.code, 'QUOTA_EXHAUSTED')
        self.assertEqual(ctx.exception.details.get('switch_reason'), 'other_pool_exhausted')
        # Switched to 2 then rolled back to 1
        self.assertEqual(src.select_calls, [FAKE_ACCOUNT_ID_2, FAKE_ACCOUNT_ID_1])
        self.assertEqual(active[0], 1)

        # Second dispatch within cooldown must NOT switch again ("多次派发只来回一次")
        with self.assertRaises(HubError) as ctx2:
            svc.call('submit_task', {
                'request_id': 'req-rb-2', 'agent': 'agy_g', 'prompt': 'p',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
            })
        self.assertEqual(ctx2.exception.details.get('switch_reason'), 'cooldown')
        self.assertEqual(src.select_calls, [FAKE_ACCOUNT_ID_2, FAKE_ACCOUNT_ID_1])

    def test_post_switch_verify_unknown_keeps_new_account_and_notes_unverified(self):
        active = [1]

        def make_payload(call_num):
            if call_num == 1:
                return _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=10, active_account=1)
            # Post-switch verification read fails (timeout -> unknown)
            return Snapshot(checked_at=self.now[0], reason='timeout')

        def sel(aid):
            active[0] = 2 if aid == FAKE_ACCOUNT_ID_2 else 1
            return True, None

        src = FakeQuotaSource(make_payload, clock=lambda: self.now[0], select_fn=sel)
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc = self._make_service({'agy_g': FakeAdapter('antigravity_gemini', quota_provider='antigravity')},
                                 quota_manager=qm, subdir='hub_ver_unk')
        wid = self._create_wi(svc)

        t = svc.call('submit_task', {
            'request_id': 'req-ver-unk', 'agent': 'agy_g', 'prompt': 'p',
            'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
        })
        # Kept account 2 (no rollback), allowed dispatch
        self.assertEqual(src.select_calls, [FAKE_ACCOUNT_ID_2])
        self.assertEqual(active[0], 2)
        events = svc.store.events(t['id'])['events']
        sw_events = [e for e in events if e['kind'] == 'system' and e['data'].get('event') == 'quota_account_switched']
        self.assertEqual(len(sw_events), 1)
        self.assertIs(sw_events[0]['data'].get('verified'), False)
        self.assertIn('未能复核', sw_events[0]['data']['message'])
        self._wait_terminal(svc, t['id'])

    def _fetching_payload(self, **kwargs):
        # Right after a switch Orca drops the active reading for a few seconds; the account
        # entry still carries its previous (possibly outdated) reading.
        payload = _orca_payload(self.now[0], **kwargs)
        payload['result']['rateLimits']['antigravity'] = {
            'provider': 'antigravity', 'status': 'fetching', 'updatedAt': 0,
            'session': None, 'weekly': None, 'error': None}
        return payload

    def test_post_switch_verify_waits_for_the_source_to_finish_fetching(self):
        for fresh_gemini, expected_selects, expected_ok in (
                (12, [FAKE_ACCOUNT_ID_2], True),
                (99, [FAKE_ACCOUNT_ID_2, FAKE_ACCOUNT_ID_1], False)):
            with self.subTest(fresh=fresh_gemini):
                active, reads_after_switch = [1], [0]

                def make_payload(_call):
                    if active[0] == 1:
                        return _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=10, active_account=1)
                    reads_after_switch[0] += 1
                    if reads_after_switch[0] <= 2:
                        return self._fetching_payload(acc1_gemini=98, acc2_gemini=10, active_account=2)
                    return _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=fresh_gemini, active_account=2)

                def sel(aid):
                    active[0] = 2 if aid == FAKE_ACCOUNT_ID_2 else 1
                    return True, None

                src = FakeQuotaSource(make_payload, clock=lambda: self.now[0], select_fn=sel)
                qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
                qm.refresh_for_pool('antigravity_gemini')
                plan, _ = qm.plan_switch('antigravity_gemini', {'antigravity_gemini'})
                with mock.patch.object(quota_module, 'REFRESHING_RECHECK_SECONDS', 0.01):
                    res = qm.execute_switch(plan)
                self.assertEqual(src.select_calls, expected_selects)
                self.assertIs(res['ok'], expected_ok)
                if expected_ok:
                    self.assertIs(res['verified'], True)
                else:
                    self.assertEqual(res['reason'], 'still_exhausted')

    def test_post_switch_verify_gives_up_when_fetching_never_ends(self):
        active = [1]

        def make_payload(_call):
            if active[0] == 1:
                return _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=10, active_account=1)
            return self._fetching_payload(acc1_gemini=98, acc2_gemini=10, active_account=2)

        def sel(aid):
            active[0] = 2
            return True, None

        src = FakeQuotaSource(make_payload, clock=lambda: self.now[0], select_fn=sel)
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        qm.refresh_for_pool('antigravity_gemini')
        plan, _ = qm.plan_switch('antigravity_gemini', {'antigravity_gemini'})
        with mock.patch.object(quota_module, 'REFRESHING_RECHECK_SECONDS', 0.01), \
                mock.patch.object(quota_module, 'SWITCH_SETTLE_SECONDS', 0.1):
            started = time.monotonic()
            res = qm.execute_switch(plan)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIs(res['ok'], True)
        self.assertIs(res['verified'], False)
        self.assertEqual(src.select_calls, [FAKE_ACCOUNT_ID_2])

    def test_fetching_reading_is_not_cached_for_the_full_ttl(self):
        src = FakeQuotaSource([self._fetching_payload(), _orca_payload(self.now[0], acc1_gemini=99)],
                              clock=lambda: self.now[0])
        qm = QuotaManager(src, clock=lambda: self.now[0])
        self.assertEqual(qm.refresh_for_pool('antigravity_gemini')['state'], 'unknown')
        self.now[0] += 2
        self.assertEqual(qm.refresh_for_pool('antigravity_gemini')['state'], 'exhausted')

    def test_rollback_failure_logs_account_uncertain_and_invalidates_cache(self):
        active = [1]

        def make_payload(_):
            if active[0] == 1:
                return _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=10, active_account=1)
            return _orca_payload(self.now[0], acc1_gemini=98, acc2_gemini=99, active_account=2)

        def sel(aid):
            if aid == FAKE_ACCOUNT_ID_2:
                active[0] = 2
                return True, None
            # Rollback fails!
            return False, 'switch_failed'

        log_records = []

        class Collector(logging.Handler):
            def emit(self, record):
                log_records.append(self.format(record))

        handler = Collector()
        logging.getLogger('agent_hub').addHandler(handler)
        self.addCleanup(lambda: logging.getLogger('agent_hub').removeHandler(handler))

        src = FakeQuotaSource(make_payload, clock=lambda: self.now[0], select_fn=sel)
        qm = QuotaManager(src, options={'auto_switch': True}, clock=lambda: self.now[0])
        svc = self._make_service({'agy_g': FakeAdapter('antigravity_gemini', quota_provider='antigravity')},
                                 quota_manager=qm, subdir='hub_rb_fail')
        wid = self._create_wi(svc)

        with self.assertRaises(HubError) as ctx:
            svc.call('submit_task', {
                'request_id': 'req-rb-fail', 'agent': 'agy_g', 'prompt': 'p',
                'cwd': str(self.ws), 'mode': 'read_only', 'work_item_id': wid,
            })
        self.assertEqual(ctx.exception.code, 'QUOTA_EXHAUSTED')
        self.assertEqual(ctx.exception.details.get('switch_reason'), 'account_uncertain')
        self.assertIn('account_uncertain', str(ctx.exception))
        # No retry on rollback
        self.assertEqual(src.select_calls, [FAKE_ACCOUNT_ID_2, FAKE_ACCOUNT_ID_1])
        # Cache invalidated
        self.assertEqual(qm.peek('antigravity_gemini')['state'], 'unknown')
        # Logged with short code, zero privacy leaks
        logs_text = '\n'.join(log_records)
        self.assertIn('account_uncertain', logs_text)
        self.assertNotIn(FAKE_ACCOUNT_ID_1, logs_text)
        self.assertNotIn(FAKE_ACCOUNT_ID_2, logs_text)


if __name__ == '__main__':
    unittest.main()
