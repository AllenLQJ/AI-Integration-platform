import io
import json
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest import mock

from agent_hub.__main__ import main as cli_main
from agent_hub.client import QUOTA_UNREADABLE_GRACE_SECONDS, wait_for_quota
from agent_hub.models import HubError

START = 1_800_000_000


class FakeHub:
    """list_agents backed by a function of the simulated time; sleeping advances that time."""

    def __init__(self, reading):
        self.reading = reading
        self.now = 0
        self.reads = []

    def call(self, tool, arguments):
        assert tool == 'list_agents'
        self.reads.append(self.now)
        value = self.reading(self.now)
        if isinstance(value, Exception):
            raise value
        return value

    def sleep(self, seconds):
        assert seconds > 0
        self.now += seconds

    def wait(self, targets, timeout):
        return wait_for_quota(self, targets, timeout, clock=lambda: self.now,
                              wall_clock=lambda: START + self.now, sleep=self.sleep)


def quota(state, reset=None, pool='codex', **extra):
    resets_at = datetime.fromtimestamp(START + reset, timezone.utc).isoformat() if reset is not None else None
    return dict(pool=pool, state=state, resets_at=resets_at, **extra)


class WaitForQuotaTest(unittest.TestCase):
    def test_returns_soon_after_the_reset_once_the_new_reading_is_usable(self):
        hub = FakeHub(lambda t: {'codex': {'quota': quota('exhausted', 700) if t < 700 else quota('normal', 18700)}})
        outcome, quotas = hub.wait(['codex'], 7200)
        self.assertEqual((outcome, quotas['codex']['state']), ('ready', 'normal'))
        self.assertEqual(hub.reads, [0, 300, 600, 701])

    def test_early_recovery_is_noticed_before_the_reported_reset(self):
        hub = FakeHub(lambda t: {'codex': {'quota': quota('exhausted' if t < 500 else 'tight', 90000)}})
        self.assertEqual(hub.wait(['codex'], 7200)[0], 'ready')
        self.assertEqual(hub.now, 600)

    def test_reset_already_used_up_elsewhere_keeps_waiting(self):
        def reading(t):
            if t < 100:
                return {'codex': {'quota': quota('exhausted', 100)}}
            return {'codex': {'quota': quota('exhausted', 1000) if t < 1000 else quota('normal', 9000)}}
        hub = FakeHub(reading)
        self.assertEqual(hub.wait(['codex'], 7200)[0], 'ready')
        self.assertEqual(hub.now, 1001)

    def test_timeout_is_respected_and_ends_with_a_fresh_reading(self):
        hub = FakeHub(lambda t: {'codex': {'quota': quota('exhausted', 90000)}})
        self.assertEqual(hub.wait(['codex'], 700)[0], 'timeout')
        self.assertEqual(hub.reads, [0, 300, 600, 700])

    def test_unreadable_quota_ends_after_the_grace_period(self):
        for value in ({'codex': {'quota': quota('unknown')}}, HubError('DAEMON_UNAVAILABLE', 'x'), ConnectionError()):
            with self.subTest(value=value):
                hub = FakeHub(lambda t, value=value: value)
                self.assertEqual(hub.wait(['codex'], 86400)[0], 'unreadable')
                self.assertEqual(hub.now, QUOTA_UNREADABLE_GRACE_SECONDS)

    def test_short_unreadable_gap_after_the_reset_is_tolerated(self):
        def reading(t):
            return {'codex': {'quota': quota('exhausted', 100) if t < 100
                              else quota('unknown') if t < 500 else quota('normal', 9000)}}
        self.assertEqual(FakeHub(reading).wait(['codex'], 7200)[0], 'ready')

    def test_any_ready_target_by_executor_or_pool_and_account_switch(self):
        exhausted = quota('exhausted', 90000)
        agents = {'codex': {'quota': exhausted},
                  'agy': {'quota': quota('exhausted', 90000, pool='antigravity_gemini', switchable=True)},
                  'spare': {'quota': quota('normal', 900, pool='claude')}, 'muse': {}}
        self.assertEqual(FakeHub(lambda t: agents).wait(['codex', 'claude'], 60)[0], 'ready')
        self.assertEqual(FakeHub(lambda t: agents).wait(['agy'], 60)[0], 'ready')
        self.assertEqual(FakeHub(lambda t: agents).wait(['codex'], 60)[0], 'timeout')
        self.assertEqual(FakeHub(lambda t: agents).wait(['muse'], 60), ('unreadable', {'muse': None}))
        self.assertEqual(FakeHub(lambda t: agents).wait(['muse', 'claude'], 60)[0], 'ready')
        off = FakeHub(lambda t: {'codex': {}})
        self.assertEqual(off.wait(['codex'], 60)[0], 'unreadable')
        self.assertEqual(off.wait(['antigravity_gemini'], 60)[0], 'unreadable')
        with self.assertRaises(HubError) as ctx:
            FakeHub(lambda t: agents).wait(['codx'], 60)
        self.assertEqual(ctx.exception.code, 'INVALID_ARGUMENT')

    def test_cli_exit_codes(self):
        for outcome, code in (('ready', 0), ('timeout', 2), ('unreadable', 4)):
            out = io.StringIO()
            with mock.patch('agent_hub.client.wait_for_quota', return_value=(outcome, {})) as wait, \
                    mock.patch('sys.argv', ['agent-hub', 'wait-quota', 'codex,antigravity', '--timeout', '60']), \
                    redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
                cli_main()
            self.assertEqual(ctx.exception.code, code)
            self.assertEqual(json.loads(out.getvalue())['outcome'], outcome)
            self.assertEqual(wait.call_args.args[1:], (['codex', 'antigravity'], 60))


if __name__ == '__main__':
    unittest.main()
