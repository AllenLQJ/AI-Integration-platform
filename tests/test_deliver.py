import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_hub import deliver
from agent_hub.deliver import Delivery, init_batch, parse_manifest, render
from agent_hub.models import HubError
from agent_hub.seatbelt import seatbelt_available, sensitive_read_conflict

ENV = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
AGENTS = {
    'antigravity': {'model': 'gemini-4-neon-medium', 'quota': {'pool': 'antigravity_gemini', 'state': 'normal'}},
    'antigravity_claude': {'model': 'claude-opus', 'quota': {'pool': 'antigravity_claude_gpt', 'state': 'normal'}},
    'codex': {'model': 'gpt-6', 'quota': {'pool': 'codex', 'state': 'normal'}},
    'mystery': {},
}


def git(repo, *args, **env):
    done = subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', '-C', str(repo), *args],
                          env={**ENV, 'GIT_CONFIG_GLOBAL': os.devnull, **env}, capture_output=True, text=True)
    if done.returncode:
        raise AssertionError(done.stderr)
    return done.stdout.strip()


class FakeHub:
    """Hub RPC double: finished tasks, idempotent submit_task, scripted review answers."""

    def __init__(self):
        self.tasks = {}
        self.submitted = {}
        self.dispatches = 0
        self.refuse = 0
        self.answers = ['VERDICT: PASS {commit}']
        self.stale = False
        self.review_model = 'gpt-6'

    def add_task(self, task_id, repo, workspace, **extra):
        self.tasks[task_id] = {'task': {
            'id': task_id, 'state': 'succeeded', 'mode': 'edit_worktree', 'agent': 'antigravity',
            'model': AGENTS['antigravity']['model'], 'workspace': str(workspace), 'workspace_branch': 'hub/' + task_id,
            'workspace_commondir': str(Path(repo) / '.git'), **extra}, 'result': {'state': 'succeeded'}}

    def call(self, tool, arguments, timeout=None):
        if tool == 'list_agents':
            return AGENTS
        if tool == 'submit_task':
            if self.stale:
                raise HubError('CONTROLLER_STALE', 'stale')
            known = self.submitted.get(arguments['request_id'])
            request = {k: v for k, v in arguments.items() if not k.startswith('controller')}
            if known:
                assert known[0] == request, 'replayed with different arguments'
                return {'id': known[1]}
            if self.refuse:
                self.refuse -= 1
                raise HubError('QUOTA_EXHAUSTED', 'no quota')
            self.dispatches += 1
            task_id = f'review{self.dispatches}'
            commit = git(arguments['cwd'], 'rev-parse', 'HEAD')
            answer = self.answers[min(self.dispatches, len(self.answers)) - 1]
            result = answer if isinstance(answer, dict) else {'state': 'succeeded',
                                                              'answer': answer.format(commit=commit)}
            self.tasks[task_id] = {'task': {'id': task_id, 'state': result['state'], 'agent': arguments['agent'],
                                            'model': self.review_model}, 'result': result}
            self.submitted[arguments['request_id']] = (request, task_id)
            return {'id': task_id}
        entry = self.tasks[arguments['task_id']]
        if tool == 'wait_for_task':
            return {'state': entry['task']['state'], 'next_seq': 0}
        return entry['task' if tool == 'get_task' else 'result']


@unittest.skipUnless(seatbelt_available(), 'needs macOS sandbox-exec')
class DeliverTest(unittest.TestCase):
    """A shell-only project: nothing here is Python or knows about this repository."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.hub_dir, self.repo = self.root / 'hub', self.root / 'repo'
        self.hub_dir.mkdir(mode=0o700)
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        self.write(self.repo, 'greet.sh', 'echo hello\n')
        self.write(self.repo, 'check.sh', 'test "$(sh greet.sh)" = "$1"\n')
        self.base = self.commit(self.repo, 'base')
        git(self.repo, 'branch', 'stage/b')
        self.hub = FakeHub()
        for target in ('pause',):
            patcher = mock.patch.object(Delivery, target, lambda *_: None)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def write(root, name, text):
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    @staticmethod
    def commit(repo, message):
        git(repo, 'add', '-A')
        git(repo, 'commit', '-qm', message)
        return git(repo, 'rev-parse', 'HEAD')

    def task(self, name, files, base=None):
        task_id = (name.encode().hex() * 32)[:32]
        workspace = self.root / ('ws-' + name)
        git(self.repo, 'worktree', 'add', '-q', '-b', 'hub/' + task_id, str(workspace), base or self.base)
        for path, text in files.items():
            self.write(workspace, path, text)
        commit = self.commit(workspace, name)
        self.hub.add_task(task_id, self.repo, workspace)
        return task_id, commit

    def manifest(self, **item):
        entry = {'id': 'i', 'base': self.base, 'allow': ['greet.sh'], 'checks': ['sh check.sh hi'], **item}
        return {'batch': 'b', 'repo': str(self.repo), 'stage': 'stage/b', 'work_item_id': 'w', 'items': [entry]}

    def init(self, *others, replace=False, **item):
        manifest = self.manifest(**item)
        manifest['items'] += others
        init_batch(manifest, self.hub_dir, replace)

    def run_item(self, item='i', land=True, timeout=120, **source):
        return Delivery(self.hub, self.hub_dir, 'b', item, timeout).run(land=land, **source)

    def stage(self):
        return git(self.repo, 'rev-parse', 'stage/b')

    def test_item_goes_from_task_to_stage_and_replay_only_reports(self):
        self.init(core=True, reviewers=['codex'])
        task_id, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        report = self.run_item(task_id=task_id)
        self.assertEqual((report['outcome'], report['landed'], self.stage()), ('done', True, commit), report['reason'])
        page = render(report)
        for text in (commit, 'greet.sh', '退出码 0', 'sh check.sh hi', 'VERDICT: PASS'):
            self.assertIn(text, page)
        self.assertLess(len(page.splitlines()), 40)
        with mock.patch.object(deliver, 'run_acceptance', side_effect=AssertionError('re-run')):
            again = self.run_item(task_id=task_id)
        self.assertEqual((again['landed'], self.hub.dispatches, self.stage()), (True, 1, commit))

    def test_failed_acceptance_is_not_reviewed_or_landed_and_can_be_retried(self):
        self.init(core=True, reviewers=['codex'])
        task_id, _ = self.task('a', {'greet.sh': 'echo wrong; echo details >&2\n'})
        report = self.run_item(task_id=task_id)
        self.assertEqual((report['outcome'], report['checks'][0]['exit_code']), ('failed', 1))
        self.assertEqual((self.hub.dispatches, self.stage()), (0, self.base))
        self.assertIn('details', '\n'.join(self.run_item(task_id=task_id)['checks'][0]['tail']) + 'details')

    def test_sandbox_unavailable_is_a_failure_never_an_unsandboxed_run(self):
        self.init(checks=[f'touch {self.root}/escaped'])
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        broken = self.root / 'broken'
        broken.write_text('#!/bin/sh\nexit 71\n')
        broken.chmod(0o755)
        for patch in (mock.patch.object(deliver, 'seatbelt_unavailable_reason', return_value='not macOS'),
                      mock.patch.object(deliver, 'wrap_command', lambda argv, profile: [str(broken), *argv]),
                      mock.patch.object(deliver, 'wrap_command', lambda argv, profile: argv)):
            with patch:
                report = self.run_item(commit=commit)
            self.assertEqual((report['outcome'], report['checks'], self.stage()), ('failed', [], self.base))
            self.assertIn('沙箱不可用', report['reason'])
        self.assertFalse((self.root / 'escaped').exists())

    def test_land_needs_a_record_for_exactly_this_commit_and_manifest(self):
        self.init()
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        delivery = Delivery(self.hub, self.hub_dir, 'b', 'i', 60)
        head, target, _ = delivery.prepare({'commit': commit, 'authors': []})
        with self.assertRaises(deliver.Stop):
            delivery.land(head, target)  # no acceptance yet
        delivery.accept(target)
        amended = git(self.root / 'ws-a', 'commit-tree', '-p', self.base, '-m', 'other', f'{commit}^{{tree}}')
        delivery.state['records'][amended] = dict(delivery.state['records'][target], acceptance=None)
        delivery.save()
        with self.assertRaises(deliver.Stop):
            delivery.land(head, amended)  # same content, different commit
        self.init(replace=True, checks=['sh check.sh hi', 'true'])
        with self.assertRaises(deliver.Stop):
            delivery.land(head, target)  # accepted under the previous commands
        self.assertEqual(self.stage(), self.base)
        self.assertEqual(self.run_item(commit=commit)['checks'][1]['command'], 'true')
        self.assertEqual(self.stage(), commit)

    def test_manifest_cannot_be_replaced_between_the_last_check_and_the_ref_update(self):
        self.init()
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        real, blocked = deliver.run_safe_git, []

        def racing(repo, *args, **kwargs):
            if args[:3] == ('update-ref', '--no-deref', 'refs/heads/stage/b'):
                thread = threading.Thread(target=lambda: self.init(replace=True, checks=['false']))
                thread.start()
                thread.join(0.3)
                blocked.append(thread)
                self.assertTrue(thread.is_alive())
            return real(repo, *args, **kwargs)

        with mock.patch.object(deliver, 'run_safe_git', racing):
            self.assertTrue(self.run_item(commit=commit)['landed'])
        blocked[0].join(10)

    def test_moved_stage_gives_a_new_commit_that_is_accepted_and_reviewed_again(self):
        other = {'id': 'j', 'base': self.base, 'allow': ['other.sh'], 'checks': ['test -f other.sh']}
        self.init(other, core=True, reviewers=['codex'], checks=['sh check.sh hi && pwd'])
        task_id, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        first = self.run_item(task_id=task_id, land=False)
        self.assertEqual((first['commit'], first['landed'], self.stage()), (commit, False, self.base))
        _, second = self.task('c', {'other.sh': 'true\n'})
        self.assertTrue(self.run_item('j', commit=second)['landed'])
        report = self.run_item(task_id=task_id)
        landed = self.stage()
        self.assertEqual((report['landed'], report['commit'], self.hub.dispatches), (True, landed, 2), report['reason'])
        self.assertNotEqual(landed, commit)
        self.assertEqual(git(self.repo, 'rev-list', '--count', f'{second}..{landed}'), '1')
        self.assertEqual(git(self.repo, 'show', f'{landed}:greet.sh'), 'echo hi')
        self.assertIn('Delivered-From: ' + commit, git(self.repo, 'log', '-1', '--format=%B', landed))
        self.assertTrue(self.run_item(task_id=task_id)['landed'])
        self.assertEqual((self.stage(), self.hub.dispatches), (landed, 2))

    def test_task_dispatched_from_a_stage_that_moved_after_the_manifest_was_frozen(self):
        self.init({'id': 'j', 'base': self.base, 'allow': ['other.sh'], 'checks': ['true']})
        _, second = self.task('c', {'other.sh': 'true\n'})
        self.run_item('j', commit=second)
        task_id, commit = self.task('a', {'greet.sh': 'echo hi\n'}, base=second)
        report = self.run_item(task_id=task_id)
        self.assertEqual((report['landed'], self.stage(), report['paths']), (True, commit, ['greet.sh']), report)
        outside, _ = self.task('d', {'greet.sh': 'echo hi\n# 2\n', 'other.sh': 'false\n'}, base=commit)
        self.assertIn('other.sh', self.run_item(task_id=outside)['reason'])
        self.init(replace=True, base=commit)
        stale, _ = self.task('e', {'greet.sh': 'echo hi\n# 3\n'}, base=second)
        self.assertIn('base', self.run_item(task_id=stale)['reason'])

    def test_crash_after_landing_does_not_land_twice(self):
        other = {'id': 'j', 'base': self.base, 'allow': ['other.sh'], 'checks': ['true']}
        self.init(other)
        _, second = self.task('c', {'other.sh': 'true\n'})
        self.run_item('j', commit=second)
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        original = Delivery.land

        def crash(delivery, head, target):
            original(delivery, head, target)
            raise KeyboardInterrupt

        with mock.patch.object(Delivery, 'land', crash), self.assertRaises(KeyboardInterrupt):
            self.run_item(commit=commit)
        landed = self.stage()
        report = self.run_item(commit=commit)
        self.assertEqual((report['landed'], report['commit'], self.stage()), (True, landed, landed))

    def test_crash_around_review_dispatch_replays_the_same_request(self):
        self.init(core=True, reviewers=['codex'])
        task_id, _ = self.task('a', {'greet.sh': 'echo hi\n'})
        real = self.hub.call

        def accepted_then_lost(tool, arguments, timeout=None):
            answer = real(tool, arguments)
            if tool == 'submit_task':
                raise KeyboardInterrupt
            return answer

        with mock.patch.object(self.hub, 'call', accepted_then_lost), self.assertRaises(KeyboardInterrupt):
            self.run_item(task_id=task_id)
        self.assertTrue(self.run_item(task_id=task_id)['landed'])
        self.assertEqual(self.hub.dispatches, 1)

    def test_quota_waits_release_the_stage_and_never_skip_the_review(self):
        self.init({'id': 'j', 'base': self.base, 'allow': ['other.sh'], 'checks': ['true']},
                  core=True, reviewers=['codex'])
        task_id, _ = self.task('a', {'greet.sh': 'echo hi\n'})
        _, second = self.task('c', {'other.sh': 'true\n'})
        self.hub.refuse = 1
        self.hub.answers = [{'state': 'failed', 'errors': ['usage limit reached']}, 'VERDICT: PASS {commit}']
        waits = []

        def wait(_client, targets, _timeout):
            waits.append(targets)
            if len(waits) == 1:
                self.assertTrue(self.run_item('j', commit=second, timeout=30)['landed'])
            return 'ready', {}

        with mock.patch.object(deliver, 'wait_for_quota', wait):
            report = self.run_item(task_id=task_id)
        self.assertTrue(report['landed'], report['reason'])
        self.assertEqual((waits, self.hub.dispatches), ([['codex'], ['codex']], 2))
        self.hub.refuse = 9
        third, _ = self.task('d', {'greet.sh': 'echo hi\n', 'extra.sh': 'true\n'}, base=self.stage())
        self.init(replace=True, core=True, reviewers=['codex'], base=self.stage(), allow=['extra.sh'])
        with mock.patch.object(deliver, 'wait_for_quota', side_effect=[('unreadable', {})] * 3 + [('timeout', {})]):
            self.assertEqual(self.run_item(task_id=third)['outcome'], 'timeout')
        self.assertEqual(self.hub.refuse, 5)

    def test_review_verdicts(self):
        self.init(core=True, reviewers=['codex'])
        cases = (('P1 a.py:1 bad\nVERDICT: FAIL {commit}', 'failed'), ('PASS', 'needs_controller'),
                 ('VERDICT: PASS ' + 'a' * 40, 'needs_controller'),
                 ('VERDICT: PASS {commit}\nVERDICT: FAIL {commit}', 'needs_controller'),
                 ({'state': 'failed', 'errors': ['crashed']}, 'needs_controller'))
        for index, (answer, expected) in enumerate(cases):
            with self.subTest(answer=answer):
                self.hub.answers = [answer] * (index + 1)
                task_id, _ = self.task('v' + str(index), {'greet.sh': f'echo hi # {index}\n'})
                report = self.run_item(task_id=task_id)
                self.assertEqual((report['outcome'], self.stage()), (expected, self.base))
                if isinstance(answer, str):
                    self.assertEqual(self.run_item(task_id=task_id)['outcome'], expected)
                    self.assertEqual(self.hub.dispatches, index + 1)

    def test_reviewer_must_be_a_known_different_family(self):
        task_id, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        for reviewers, authors, source in ((['antigravity'], [], {'task_id': task_id}),
                                           (['mystery'], [], {'task_id': task_id}),
                                           (['codex'], ['gpt'], {'task_id': task_id}),
                                           (['codex'], [], {'commit': commit})):
            with self.subTest(reviewers=reviewers, authors=authors):
                self.init(replace=True, core=True, reviewers=reviewers, authors=authors)
                report = self.run_item(**source)
                self.assertEqual((report['outcome'], self.hub.dispatches), ('needs_controller', 0))
        # What counts is the model that ran, not what the executor is configured to today.
        self.hub.review_model = 'claude-opus'
        self.init(replace=True, core=True, reviewers=['antigravity'])
        for name, model in (('m1', 'claude-opus'), ('m2', None)):
            fresh, _ = self.task(name, {'greet.sh': 'echo hi\n'})
            self.hub.tasks[fresh]['task'].update(model=model)
            report = self.run_item(task_id=fresh, land=False)
            self.assertEqual((report['outcome'], self.hub.dispatches), ('needs_controller', 1))  # the second never leaves
        dispatched = self.hub.dispatches
        # A rework task inherits the families of the tasks it builds on.
        self.hub.tasks[task_id]['task'].update(agent='codex', model=None)
        child, _ = self.task('b', {'greet.sh': 'echo hi\n'})
        self.hub.tasks[child]['task'].update(work_related_task_id=task_id, work_relation='rework')
        self.init(replace=True, core=True, reviewers=['codex'])
        self.assertEqual(self.run_item(task_id=child)['outcome'], 'needs_controller')
        self.assertEqual(self.hub.dispatches, dispatched)

    def test_candidate_and_range_checks(self):
        self.init(allow=['greet.sh', 'src/'], protect=['src/locked.sh'])
        for name, files in (('x', {'check.sh': 'true\n'}), ('y', {'greet.sh': 'echo hi\n', 'src/locked.sh': 'x\n'})):
            task_id, _ = self.task(name, files)
            self.assertEqual(self.run_item(task_id=task_id)['outcome'], 'needs_controller')
        task_id, _ = self.task('a', {'greet.sh': 'echo hi\n'})
        entry = self.hub.tasks[task_id]
        for where, change in (('task', {'state': 'failed'}), ('task', {'workspace_quarantined': True}),
                              ('result', {'merge_blocked': True}), ('task', {'workspace_commondir': '/tmp'})):
            before = dict(entry[where])
            entry[where].update(change)
            self.assertEqual(self.run_item(task_id=task_id)['outcome'], 'needs_controller', change)
            entry[where] = before
        self.write(self.root / 'ws-a', 'left.txt', 'uncommitted')
        self.assertIn('未提交', self.run_item(task_id=task_id)['reason'])
        os.remove(self.root / 'ws-a' / 'left.txt')
        self.assertTrue(self.run_item(task_id=task_id)['landed'])

    def test_stage_conflicts_and_unsafe_stage_refs(self):
        self.init({'id': 'j', 'base': self.base, 'allow': ['greet.sh'], 'checks': ['true']})
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        _, clash = self.task('c', {'greet.sh': 'echo clash\n'})
        git(self.repo, 'config', 'merge.evil.driver', f'touch {self.root}/ran')
        self.assertTrue(self.run_item('j', commit=clash)['landed'])
        self.assertIn('merge 驱动', self.run_item(commit=commit)['reason'])
        git(self.repo, 'config', '--unset', 'merge.evil.driver')
        self.assertIn('冲突', self.run_item(commit=commit)['reason'])
        git(self.repo, 'worktree', 'add', '-q', str(self.root / 'held'), 'stage/b')
        self.assertIn('检出', self.run_item(commit=commit)['reason'])
        git(self.repo, 'worktree', 'remove', str(self.root / 'held'))
        git(self.repo, 'symbolic-ref', 'refs/heads/stage/b', 'refs/heads/main')
        self.assertIn('符号引用', self.run_item(commit=commit)['reason'])
        self.assertEqual(git(self.repo, 'rev-parse', 'main'), self.base)

    def test_landing_runs_no_repository_hooks(self):
        self.init()
        hook = self.repo / '.git' / 'hooks' / 'reference-transaction'
        hook.write_text(f'#!/bin/sh\ntouch {self.root}/hooked\n')
        hook.chmod(0o755)
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        (self.root / 'hooked').unlink(missing_ok=True)
        self.assertTrue(self.run_item(commit=commit)['landed'])
        self.assertFalse((self.root / 'hooked').exists())

    def test_commands_cannot_reach_out_of_the_sandbox(self):
        secret = self.root / 'secret'
        secret.write_text('TOPSECRET')
        listener = subprocess.Popen(['/bin/sleep', '60'])
        self.addCleanup(listener.wait)
        self.addCleanup(listener.kill)
        probes = {
            'outside read': f'cat {secret}',
            'home': 'ls "$REAL_HOME"',
            'ssh': 'ls "$REAL_HOME/.ssh"',
            'state': f'ls {self.hub_dir}',
            'outside write': f'echo x > {self.root}/escaped',
            'repo refs': f'echo x > {self.repo}/.git/refs/heads/evil',
            'git config': 'git config core.fsmonitor /bin/ls',
            'network': '/usr/bin/nc -z -G 2 1.1.1.1 443',
            'loopback': '/usr/bin/nc -z -G 2 127.0.0.1 22 || python3 -c "import socket; socket.socket().bind((\'127.0.0.1\', 0))"',
            'kill': f'kill {listener.pid}',
            'shared home': 'ls /Users/Shared',
            'moved credentials': f'cat {self.root}/codex-home/auth.json',
            'environment': 'env | grep LEAKED_TOKEN',
            'launch': '/usr/bin/open -a Calculator',
        }
        self.write(self.root, 'codex-home/auth.json', 'TOPSECRET')
        with mock.patch.dict(os.environ, {'LEAKED_TOKEN': 'x', 'CODEX_HOME': f'{self.root}/codex-home'}):
            for name, command in probes.items():
                with self.subTest(probe=name):
                    self.init(replace=True, checks=[command], env={'REAL_HOME': str(Path.home())})
                    _, commit = self.task('p' + name.replace(' ', ''), {'greet.sh': f'echo {name}\n'})
                    report = self.run_item(commit=commit)
                    self.assertEqual(report['outcome'], 'failed')
                    self.assertNotIn(report['checks'][0]['exit_code'], (0, 127), report['checks'])
                    self.assertNotIn('TOPSECRET', json.dumps(report))
        self.assertFalse((self.root / 'escaped').exists())
        self.assertIsNone(listener.poll())
        self.assertEqual(self.stage(), self.base)

    def test_loopback_opens_local_ports_only(self):
        agent = socket.socket(socket.AF_UNIX)
        self.addCleanup(agent.close)
        with tempfile.TemporaryDirectory(dir='/tmp') as short:  # AF_UNIX paths are limited to 104 bytes
            agent.bind(short + '/s')
            agent.listen()
            server = socket.create_server(('127.0.0.1', 0))
            self.addCleanup(server.close)
            self.init(network='loopback', checks=[f'/usr/bin/nc -z -G 2 127.0.0.1 {server.getsockname()[1]}',
                                                  f'! /usr/bin/nc -zU {short}/s', '! /usr/bin/nc -z -G 2 1.1.1.1 443',
                                                  '! /usr/bin/nc -zu -w 2 8.8.8.8 53'])
            _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
            report = self.run_item(commit=commit)
        self.assertEqual((report['outcome'], len(report['checks'])), ('done', 4), report)

    def test_checkout_must_stay_clean_and_links_provide_dependencies(self):
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        # Tools such as node abort when they may not stat their own output.
        self.init(checks=['/usr/bin/stat <&1', 'echo junk > junk.txt'])
        self.assertEqual(self.run_item(commit=commit)['checks'][0]['exit_code'], 0)
        self.assertIn('改动了检出', self.run_item(commit=commit)['reason'])
        deps = self.root / 'deps'
        self.write(deps, 'lib.sh', 'echo lib\n')
        self.init(replace=True, links={'vendor': str(deps)},
                  checks=['test "$(sh vendor/lib.sh)" = lib', 'echo x > vendor/lib.sh && exit 0; exit 0'])
        self.assertTrue(self.run_item(commit=commit, land=False)['outcome'] == 'done')
        self.assertEqual((deps / 'lib.sh').read_text(), 'echo lib\n')
        (self.repo / 'out').symlink_to(self.root)
        linked = self.commit(self.repo, 'symlinked parent')
        git(self.repo, 'branch', '-f', 'stage/b', linked)
        _, commit = self.task('l', {'greet.sh': 'echo hi\n'}, base=linked)
        self.init(replace=True, base=linked, links={'out/vendor': str(deps)})
        self.assertIn('links', self.run_item(commit=commit)['reason'])
        self.assertFalse((self.root / 'vendor').exists())

    def test_timeouts_kill_the_command_and_background_children(self):
        self.init(checks=['(sleep 30; true) & echo $! > "$TMPDIR/x"; sleep 30'], check_timeout=1)
        _, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        started = time.monotonic()
        self.assertIn('超时', self.run_item(commit=commit)['reason'])
        self.assertLess(time.monotonic() - started, 15)
        self.init(replace=True, checks=['sleep 30'])
        self.assertEqual(self.run_item(commit=commit, timeout=2)['outcome'], 'timeout')

    def test_concurrent_runs_of_one_item_land_once(self):
        self.init(core=True, reviewers=['codex'])
        task_id, commit = self.task('a', {'greet.sh': 'echo hi\n'})
        reports = []
        with mock.patch.object(Delivery, 'pause', lambda *_: time.sleep(0.02)):
            threads = [threading.Thread(target=lambda: reports.append(self.run_item(task_id=task_id))) for _ in range(3)]
            [t.start() for t in threads]
            [t.join(60) for t in threads]
        self.assertEqual([r['landed'] for r in reports], [True] * 3)
        self.assertEqual((self.hub.dispatches, self.stage()), (1, commit))

    def test_stale_controller_cannot_dispatch(self):
        self.init(core=True, reviewers=['codex'])
        task_id, _ = self.task('a', {'greet.sh': 'echo hi\n'})
        self.hub.stale = True
        with self.assertRaises(HubError):
            self.run_item(task_id=task_id)
        self.assertEqual(self.stage(), self.base)


class ManifestTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        git(self.dir, 'init', '-q')

    def manifest(self, top=None, **item):
        entry = {'id': 'i', 'base': 'a' * 40, 'allow': ['src/'], 'checks': ['true'], **item}
        return {'batch': 'b', 'repo': str(self.dir), 'stage': 'stage/b', 'items': [entry], **(top or {})}

    def test_invalid_manifests_are_rejected(self):
        parse_manifest(self.manifest())
        home = Path.home()
        for bad in ({'top': {'stage': 'main'}}, {'top': {'stage': 'stage/../main'}}, {'top': {'batch': '../x'}},
                    {'top': {'repo': 'relative'}}, {'top': {'extra': 1}}, {'checks': []}, {'base': 'main'},
                    {'allow': []}, {'allow': ['/etc/']}, {'allow': ['a/../b']}, {'typo': 1}, {'core': True},
                    {'core': True, 'reviewers': ['codex']}, {'network': 'all'}, {'check_timeout': 0},
                    {'read': [str(home)]}, {'read': ['/']}, {'read': ['relative']}, {'authors': ['me']},
                    {'links': {'../x': str(self.dir)}},
                    {'top': {'items': [dict(self.manifest()['items'][0], id=i) for i in ('x', 'X')]}}):
            with self.subTest(bad=bad), self.assertRaises(HubError):
                parse_manifest(self.manifest(bad.pop('top', None), **bad))

    def test_sensitive_paths_cover_children_parents_and_symlinks(self):
        home = Path.home()
        link = self.dir / 'innocent'
        link.symlink_to(home / '.ssh')
        for path in (home / '.ssh', home / '.codex' / 'sessions', home / 'Library', home, Path('/'), link):
            self.assertTrue(sensitive_read_conflict(path), path)
        self.assertIsNone(sensitive_read_conflict(home / '.cargo'))
        self.assertIsNone(sensitive_read_conflict(self.dir))

    def test_moved_credentials_and_unknown_models_are_not_trusted(self):
        with mock.patch.dict(os.environ, {'KUBECONFIG': '/opt/creds/a:/opt/creds/b'}):
            self.assertTrue(sensitive_read_conflict('/opt/creds/b'))
        self.assertEqual(deliver.model_family('renamed-model', AGENTS['codex']), None)
        self.assertEqual(deliver.model_family(None, AGENTS['codex']), 'gpt')
        with mock.patch.dict(os.environ, {'CODEX_HOME': str(self.dir / 'codex')}):
            self.assertTrue(sensitive_read_conflict(self.dir / 'codex' / 'auth.json'))
            self.assertTrue(sensitive_read_conflict(self.dir))

    def test_frozen_manifest_only_changes_on_request(self):
        root = self.dir / 'hub'
        init_batch(self.manifest(), root)
        init_batch(self.manifest(), root)
        with self.assertRaises(HubError) as ctx:
            init_batch(self.manifest(checks=['false']), root)
        self.assertEqual(ctx.exception.code, 'REQUEST_CONFLICT')
        init_batch(self.manifest(checks=['false']), root, replace=True)
        self.assertEqual(Delivery(None, root, 'b', 'i', 1).item['checks'], ['false'])


if __name__ == '__main__':
    unittest.main()
