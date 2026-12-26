import http.client
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path

from agent_hub.daemon import make_server
from agent_hub.service import Service
from hub_fixtures import Fake, with_work_item


class LiveEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.service = Service(self.root / 'data', {'fake': Fake()}, per_agent_concurrency={'fake': 1})
        self.server = make_server(self.service, 'native-test-secret')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = 'http://127.0.0.1:' + str(self.server.server_port)

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join()
        self.service.close(); self.tmp.cleanup()

    def request(self, path, method='GET', body=None, headers=None):
        client = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        headers = dict(headers or {})
        if body is not None:
            body = json.dumps(body).encode(); headers['Content-Type'] = 'application/json'
        try:
            client.request(method, path, body=body, headers=headers)
            response = client.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            client.close()

    def cookie(self):
        _, _, body = self.request('/dashboard/ticket', 'POST', {}, {'Authorization': 'Bearer native-test-secret'})
        ticket = json.loads(body)['ticket']
        status, headers, _ = self.request('/dashboard/session', 'POST', {'ticket': ticket},
                                          {'Origin': self.origin, 'Sec-Fetch-Site': 'same-origin'})
        self.assertEqual(status, 200)
        return headers['Set-Cookie'].split(';')[0]

    def submit(self, request_id, prompt, controller, **extra):
        return self.service.call('submit_task', with_work_item(self.service, dict(
            request_id=request_id, agent='fake', prompt=prompt, cwd=str(self.root), mode='read_only',
            controller=controller, **extra)))

    def wait_state(self, task_id, states):
        for _ in range(200):
            if self.service.store.get(task_id)['state'] in states:
                return
            time.sleep(0.02)
        self.fail('task did not reach ' + str(states))

    def live(self, query=''):
        status, _, body = self.request('/dashboard/api/v1/live' + query, headers={'Cookie': self.cookie(), 'Origin': self.origin})
        return status, (json.loads(body) if status == 200 else body)

    def test_peak_counts_only_overlapping_runs(self):
        from agent_hub.dashboard_live import LiveView
        rows = []
        with self.service.store.connection(write=True) as db:
            for i, (start, end) in enumerate([(1, 12), (2, 3), (4, 5), (6, 7)]):
                rows.append(dict(id=str(i), state='succeeded', updated=end))
                db.execute('INSERT INTO events(task_id,kind,data,timestamp) VALUES (?,?,?,?)',
                           (str(i), 'state', json.dumps(dict(state='running')), start))
            peaks = LiveView._peaks(db, rows, 0, 480)
            self.assertEqual(peaks[:3], [2, 1, 0])

    def test_capacity_shows_cached_quota_without_waiting_for_the_source(self):
        status, data = self.live()
        self.assertNotIn('quota', data['capacity']['agents'][0], 'disabled quota adds no field')
        calls = []

        class Quota:
            def refresh_async(self):
                calls.append('refresh_async')

            def peek(self, pool, *, include_windows):
                calls.append(pool)
                return {'pool': pool, 'state': 'tight', 'used_percent': 90}

            def close(self):
                pass

            def __getattr__(self, name):
                raise AssertionError(f'the dashboard must not call {name}')

        service = self.service
        service.quota_manager = Quota()
        try:
            _, data = self.live()
            self.assertNotIn('quota', data['capacity']['agents'][0], 'an adapter without a pool shows no quota')
            service.adapters['fake'].quota_pool = 'codex'
            _, data = self.live()
        finally:
            service.quota_manager = None
        self.assertEqual(data['capacity']['agents'][0]['quota'], {'pool': 'codex', 'state': 'tight', 'used_percent': 90})
        self.assertEqual(calls, ['refresh_async', 'refresh_async', 'codex'])

    def test_live_groups_filters_by_controller_and_reports_capacity(self):
        dev = self.submit('dev', 'first task line\nmore detail', 'mini-03')
        self.wait_state(dev['id'], {'succeeded'})
        review = self.submit('review', 'REVISION_REQUIRED\n- P1 one\n- P1 two', 'mini-03',
                             work_item_id=dev['work_item_id'], relation='review', related_task_id=dev['id'])
        self.wait_state(review['id'], {'succeeded'})
        other = self.submit('other', 'wait', 'mini-01')
        self.wait_state(other['id'], {'running'})
        queued = self.submit('queued', 'queued one', 'mini-03')
        try:
            status, data = self.live('?controller=mini-03')
            self.assertEqual(status, 200, data)
            self.assertEqual(data['controllers'], ['mini-01', 'mini-03'])
            self.assertEqual(data['running'], [])
            self.assertEqual([c['id'] for c in data['attention']], [review['id']])
            alert = data['attention'][0]
            self.assertEqual((alert['attention'], alert['verdict'], alert['blocking_findings']), ('审核未通过', 'REVISION_REQUIRED', 2))
            self.assertEqual(alert['related_task_id'], dev['id'])
            self.assertEqual([c['id'] for c in data['recent']], [review['id'], dev['id']])
            self.assertEqual(data['recent'][1]['title'], 'first task line')
            self.assertEqual(data['recent'][1]['answer_head'], 'first task line')
            self.assertEqual([c['id'] for c in data['queued']], [queued['id']])
            self.assertEqual(data['queued'][0]['queue_reason'], 'fake 并发已满（1/1）')
            self.assertEqual(data['capacity']['global'], {'limit': 10, 'used': 1, 'queued': 1})
            self.assertEqual({k: data['capacity']['agents'][0][k] for k in ('name', 'used', 'limit', 'queued')},
                             {'name': 'fake', 'used': 1, 'limit': 1, 'queued': 1})
            self.assertEqual(data['hub']['port'], self.server.server_port)
            _, everyone = self.live('?hours=1')
            self.assertEqual([c['id'] for c in everyone['running']], [other['id']])
            self.assertEqual(everyone['running'][0]['controller'], 'mini-01')
            for bad in ('?controller=bad%20name', '?hours=0', '?hours=49', '?hours=x', '?other=1', '?controller=a&controller=b'):
                with self.subTest(bad=bad):
                    self.assertEqual(self.live(bad)[0], 400)
            self.assertEqual(self.request('/dashboard/api/v1/live')[0], 401)
            for path, mime in (('/dashboard/live', 'text/html'), ('/dashboard/live.html', 'text/html'),
                               ('/dashboard/live.mjs', 'text/javascript'), ('/dashboard/live.css', 'text/css')):
                with self.subTest(path=path):
                    status, headers, _ = self.request(path)
                    self.assertEqual(status, 200)
                    self.assertTrue(headers['Content-Type'].startswith(mime))
        finally:
            self.service.call('cancel_task', {'task_id': other['id']})
            self.wait_state(other['id'], {'cancelled'})

    def test_other_controllers_traffic_never_hides_this_controllers_tasks(self):
        import agent_hub.dashboard_live as live
        mine = self.submit('mine', 'wait', 'mini-03')
        self.wait_state(mine['id'], {'running'})
        failed = self.service.store.create('failed-old', dict(agent='fake', prompt='broken', cwd=str(self.root),
                                                             mode='read_only', timeout_seconds=10),
                                           initial={'controller': 'mini-03'})
        self.service.store.finish(failed['id'], 'failed', {'error_code': 'CLI_FAILED', 'error': 'boom'})
        for i in range(8):
            task = self.service.store.create('noise-%d' % i, dict(agent='fake', prompt='noise', cwd=str(self.root),
                                                                  mode='read_only', timeout_seconds=10),
                                             initial={'controller': 'mini-01'})
            self.service.store.finish(task['id'], 'succeeded', {'answer': 'ok'})
        try:
            original = live.MAX_ROWS
            live.MAX_ROWS = 3
            try:
                _, data = self.live('?controller=mini-03')
            finally:
                live.MAX_ROWS = original
            self.assertEqual([c['id'] for c in data['running']], [mine['id']])
            self.assertEqual([(c['id'], c['attention']) for c in data['attention']], [(failed['id'], '执行失败')])
            self.assertEqual(data['controllers'], ['mini-01', 'mini-03'])
        finally:
            self.service.call('cancel_task', {'task_id': mine['id']})
            self.wait_state(mine['id'], {'cancelled'})


    def test_running_edit_task_diffstat_counts_changes_and_new_files(self):
        from agent_hub.dashboard_live import LiveView
        from hub_fixtures import git
        repo = self.root / 'repo'
        repo.mkdir()
        git(repo, 'init', '-q', '-b', 'main')
        git(repo, 'config', 'user.email', 't@example.com'); git(repo, 'config', 'user.name', 't')
        (repo / 'a.txt').write_text('one\n', encoding='utf-8')
        git(repo, 'add', 'a.txt'); git(repo, 'commit', '-qm', 'init')
        task = dict(id='d' * 32, cwd=str(repo), mode='edit_worktree')
        task.update(self.service.workspaces.prepare(task))
        workspace = Path(task['workspace'])
        (workspace / 'a.txt').write_text('one\ntwo\n', encoding='utf-8')
        (workspace / 'new.txt').write_text('fresh\n', encoding='utf-8')
        stats = LiveView(self.service)._diffstat(task)
        self.assertEqual((stats['files'], stats['new_files'], stats['insertions'], stats['deletions'], stats['commits']),
                         (2, 1, 1, 0, 0))
        self.assertEqual(sorted(stats['file_names']), ['a.txt', 'new.txt'])

    def _make_task(self, request_id, controller='mini-03', **initial):
        spec = dict(agent='fake', prompt=request_id, cwd=str(self.root), mode='read_only', timeout_seconds=10)
        return self.service.store.create(request_id, spec, initial=dict(controller=controller, **initial))

    def test_legacy_rereview_is_read_only_and_cutoff_is_fixed(self):
        first = self._make_task('初审', work_item_id='legacy', work_relation='review')
        self.service.store.finish(first['id'], 'succeeded', {'answer': 'FAIL'})
        retry = self._make_task('请 Neon 复审精简版同工作项的修复', work_item_id='legacy', work_relation='review')
        self.service.store.finish(retry['id'], 'succeeded', {'answer': 'PASS'})
        with patch('agent_hub.dashboard_live.EXPLICIT_REVIEW_SINCE', time.time() + 60):
            _, data = self.live('?controller=mini-03')
            self.assertEqual(data['attention'], [])
            card = next(c for c in data['recent'] if c['id'] == first['id'])
            self.assertEqual(card['verdict'], 'FAIL')
            self.assertEqual(card['resolution'], {'by': 'rereview', 'task_id': retry['id'], 'inferred': True})
        with patch('agent_hub.dashboard_live.EXPLICIT_REVIEW_SINCE', retry['created']):
            _, data = self.live()
            self.assertEqual([c['id'] for c in data['attention']], [first['id']])
        self.assertIsNone(self.service.store.get(retry['id']).get('work_related_task_id'))

    @patch('agent_hub.dashboard_live.EXPLICIT_REVIEW_SINCE', float('inf'))
    def test_legacy_matching_preserves_ambiguous_parallel_and_unrelated_alerts(self):
        def make(name, item, controller='mini-03', **kwargs):
            return self._make_task(name, controller, work_relation='review', work_item_id=item, **kwargs)['id']

        finish = self.service.store.finish
        failures = {make('first', 'a'), make('second', 'a'), make('third', 'b')}
        parallel = make('复审 parallel', 'b')
        for uid in failures:
            finish(uid, 'succeeded', {'answer': 'FAIL'})
        for uid in [parallel, make('复审 ambiguous', 'a'), make('复审 other', 'c'),
                    make('复审 controller', 'b', 'mini-04'), make('independent', 'b'), make('不是复审', 'b'),
                    make('复审 linked', 'b', work_related_task_id='another')]:
            finish(uid, 'succeeded', {'answer': 'PASS'})
        finish(make('复审 quoted', 'b'), 'succeeded', {'answer': '之前 PASS，本次 FAIL'})
        _, data = self.live()
        self.assertEqual({c['id'] for c in data['attention']}, failures)

    def test_submit_linked_review_through_service_and_live_api(self):
        first = self.submit('initial-review', 'FAIL', 'mini-03', relation='review')
        self.wait_state(first['id'], {'succeeded'})
        args = dict(work_item_id=first['work_item_id'], relation='review')
        unrelated = self.submit('standalone-pass', 'PASS', 'mini-03', **args)
        self.wait_state(unrelated['id'], {'succeeded'})
        _, before = self.live('?controller=mini-03')
        self.assertEqual([c['id'] for c in before['attention']], [first['id']])
        retry = self.submit('explicit-pass', 'PASS', 'mini-03', related_task_id=first['id'], **args)
        self.wait_state(retry['id'], {'succeeded'})
        _, after = self.live('?controller=mini-03')
        self.assertEqual(after['attention'], [])
        cards = {c['id']: c for c in after['recent']}
        self.assertEqual(cards[retry['id']]['related_task_id'], first['id'])
        self.assertEqual(cards[first['id']]['resolution'], {'by': 'rereview', 'task_id': retry['id']})

    def test_continued_review_failure_reaches_live_and_history_even_if_parent_is_outside_window(self):
        from agent_hub.dashboard import Dashboard
        from agent_hub.dashboard_chains import DashboardChains

        first = self.submit('initial', 'PASS', 'mini-03', relation='review')
        self.wait_state(first['id'], {'succeeded'})
        child = self.service.call('continue_task', dict(request_id='continued', task_id=first['id'],
                                                        prompt='FAIL\nP1 regression'))['id']
        self.wait_state(child, {'succeeded'})
        with self.service.store.connection(write=True) as db:
            db.execute('UPDATE tasks SET updated=? WHERE id=?', (time.time() - 7200, first['id']))
        _, live = self.live('?hours=1&controller=mini-03')
        self.assertEqual([c['id'] for c in live['recent']], [child])
        self.assertEqual([c['id'] for c in live['attention']], [child])
        card = live['attention'][0]
        self.assertEqual((card['state'], card['relation'], card['verdict'], card['attention'],
                          card['blocking_findings']), ('succeeded', 'review', 'FAIL', '审核未通过', 1))
        dashboard = Dashboard(self.service)
        for detail in (DashboardChains(dashboard).detail(child), dashboard.detail(child)):
            final = next(m for m in detail['messages'] if m['id'] == child + ':result')
            self.assertEqual(final['review_verdict'], card['verdict'])
        self.assertEqual(self.service.store.get(child)['work_relation'], 'continuation')
        self.assertEqual(self.service.work_items.membership(child)['relation'], 'continuation')

    def test_inherited_pass_does_not_count_as_explicit_rereview(self):
        first = self.submit('initial', 'FAIL', 'mini-03', relation='review')
        self.wait_state(first['id'], {'succeeded'})
        child = self.service.call('continue_task', dict(request_id='continued', task_id=first['id'],
                                                        prompt='PASS'))['id']
        self.wait_state(child, {'succeeded'})
        _, before = self.live()
        self.assertEqual(next(c for c in before['recent'] if c['id'] == child).get('verdict'), 'PASS')
        self.assertEqual([c['id'] for c in before['attention']], [first['id']])
        retry = self.submit('explicit', 'PASS', 'mini-03', work_item_id=first['work_item_id'],
                            relation='review', related_task_id=first['id'])
        self.wait_state(retry['id'], {'succeeded'})
        _, after = self.live()
        self.assertEqual(after['attention'], [])
        old = next(c for c in after['recent'] if c['id'] == first['id'])
        self.assertEqual(old['resolution'], {'by': 'rereview', 'task_id': retry['id']})

    def test_review_switch_chains_stop_at_rework_and_only_direct_rechecks_clear_failures(self):
        def finish(name, relation, parent=None, answer='FAIL', target=None):
            uid = self._make_task(name, work_item_id='wi', work_relation=relation, parent_id=parent,
                                  work_related_task_id=target or parent)['id']
            self.service.store.finish(uid, 'succeeded', {'answer': answer})
            return uid

        root = finish('initial', 'review')
        switched = finish('switch', 'switch', root, 'PASS')
        failed = finish('second', 'continuation', switched)
        rework = finish('rework', 'rework', failed)
        follow = finish('development', 'continuation', rework)
        unrelated = finish('standalone', 'continuation', target=root)
        _, before = self.live()
        self.assertEqual({c['id'] for c in before['attention']}, {root, failed})
        cards = {c['id']: c for c in before['recent']}
        self.assertEqual(cards[switched]['verdict'], 'PASS')
        for uid in (rework, follow, unrelated):
            self.assertNotIn('verdict', cards[uid])
        finish('explicit', 'review', answer='PASS', target=failed)
        _, after = self.live()
        self.assertEqual([c['id'] for c in after['attention']], [root])

    def test_switch_executor_reports_the_verdict_for_its_own_target(self):
        sha = 'b' * 40
        root = self.submit('first', 'PASS', 'mini-03', relation='review')
        self.wait_state(root['id'], {'succeeded'})
        adapter = Fake()
        with patch.dict(self.service.adapters, {'other': adapter}), patch.object(
                adapter, 'run', return_value={'answer': f'VERDICT: FAIL {sha}', 'session_id': 'second'}):
            child = self.service.call('switch_executor', dict(
                task_id=root['id'], request_id='change', agent='other', mode='read_only',
                prompt=f'当前目录检出的提交应为 {sha}'))['id']
            self.wait_state(child, {'succeeded'})
            _, data = self.live()
        self.assertEqual([(c['id'], c['verdict']) for c in data['attention']], [(child, 'FAIL')])
        self.assertEqual(self.service.store.get(child)['work_relation'], 'switch')

    def test_backfilled_review_invalidates_cached_outcome_without_changing_task(self):
        from agent_hub.dashboard_live import LiveView
        from hub_fixtures import ensure_work_item

        parent = self._make_task('not-yet-linked', controller='other')['id']
        self.service.store.finish(parent, 'succeeded', {'answer': 'PASS'})
        child = self._make_task('follow', parent_id=parent)['id']
        self.service.store.finish(child, 'succeeded', {'answer': 'FAIL'})
        view = LiveView(self.service)
        before = view.snapshot(controller='mini-03')
        self.assertNotIn('verdict', before['recent'][0])
        item = ensure_work_item(self.service)
        self.service.work_items.attach(item, parent, 'review')
        after = view.snapshot(controller='mini-03')
        self.assertEqual([c['id'] for c in after['attention']], [child])
        self.assertEqual(after['attention'][0]['verdict'], 'FAIL')
        self.assertNotIn('work_relation', self.service.store.get(child))
        # A later explicit re-review can target the newly linked historical child.
        self.service.work_items.attach(item, child, 'continuation', parent)
        retry = self.submit('explicit', 'PASS', 'mini-03', work_item_id=item,
                            relation='review', related_task_id=child)
        self.wait_state(retry['id'], {'succeeded'})
        self.assertEqual(view.snapshot(controller='mini-03')['attention'], [])

    def test_review_metadata_ignores_unrelated_cycles_and_dangling_parents(self):
        from agent_hub.dashboard import scoped_reviews

        first = self._make_task('one')['id']
        second = self._make_task('two', parent_id=first)['id']
        orphan = self._make_task('three', parent_id='missing')['id']
        with self.service.store.connection(write=True) as db:
            db.execute("UPDATE tasks SET data=json_set(data,'$.parent_id',?) WHERE id=?", (second, first))
            self.assertEqual(scoped_reviews(db, [first, orphan]), {})
            db.execute("UPDATE tasks SET data=json_set(data,'$.work_relation','review') WHERE id=?", (second,))
            self.assertEqual(set(scoped_reviews(db, [first, orphan])), {first, second})

    def test_rereview_requires_direct_link_and_later_pass(self):
        def review(name, item='item1', controller='mini-03', **kwargs):
            return self._make_task(name, controller, work_relation='review', work_item_id=item, **kwargs)['id']

        finish = self.service.store.finish
        original = review('initial')
        parallel = review('parallel', work_related_task_id=original)
        finish(original, 'succeeded', {'answer': 'FAIL'})
        finish(parallel, 'succeeded', {'answer': 'PASS'})
        finish(review('other', item='item2', work_related_task_id=original), 'succeeded', {'answer': 'PASS'})
        finish(review('another', controller='mini-04'), 'succeeded', {'answer': 'PASS'})
        finish(review('different-target', work_related_task_id='elsewhere'), 'succeeded', {'answer': 'PASS'})
        finish(review('unlinked'), 'succeeded', {'answer': 'PASS'})
        finish(review('inconclusive', work_related_task_id=original), 'succeeded', {'answer': 'done'})
        _, data = self.live('')
        self.assertEqual([c['id'] for c in data['attention']], [original])
        later = review('later', work_related_task_id=original)
        finish(later, 'succeeded', {'answer': 'PASS'})
        _, data = self.live('?controller=mini-03')
        self.assertEqual(data['attention'], [])
        old = next(c for c in data['recent'] if c['id'] == original)
        self.assertEqual(old['resolution'], {'by': 'rereview', 'task_id': later})
        self.assertEqual(old['verdict'], 'FAIL')
        regression = review('regression')
        finish(regression, 'succeeded', {'answer': 'FAIL'})
        _, data = self.live('')
        self.assertEqual([c['id'] for c in data['attention']], [regression])

    def test_linked_verdict_matches_target_and_ignores_test_chatter(self):
        from agent_hub.dashboard import Dashboard
        from agent_hub.deliver import REVIEW_PROMPT

        sha, other = 'a' * 40, 'b' * 40
        prompt = REVIEW_PROMPT.format(commit=sha, base=other, goal='review', focus='tests', checks='OK')
        cases = [
            ('单测 PASS\n' + '报告' * 400 + f'\nVERDICT: FAIL {sha}', 'FAIL'),
            (f'FAIL\nVERDICT: PASS {sha}', 'PASS'),
            (f'VERDICT: PASS {other}', None),
            (f'VERDICT: PASS {sha}\nVERDICT: FAIL {sha}', None),
            ('PASS\nVERDICT: PASS invalid', None),
            ('PASS', None),
        ]
        expected = {}
        for i, (answer, verdict) in enumerate(cases):
            args = dict(work_relation='review', work_item_id='item-' + str(i))
            original = self._make_task(f'initial-{i}', **args)['id']
            self.service.store.finish(original, 'succeeded', {'answer': 'FAIL'})
            followup = self._make_task(f'review-{i}', prompt=prompt, work_related_task_id=original, **args)['id']
            self.service.store.finish(followup, 'succeeded', {'answer': answer})
            expected[followup] = (original, verdict)
        _, data = self.live()
        cards = {card['id']: card for card in data['recent']}
        alerts = {card['id'] for card in data['attention']}
        for uid, (original, verdict) in expected.items():
            with self.subTest(uid=uid, verdict=verdict):
                self.assertEqual(cards[uid].get('verdict'), verdict)
                self.assertEqual(original in alerts, verdict != 'PASS')
                self.assertEqual('resolution' in cards[original], verdict == 'PASS')
                if verdict == 'FAIL':
                    self.assertIn(uid, alerts)
                messages = Dashboard(self.service).detail(uid)['messages']
                final = next(m for m in messages if m['source'] == 'task.result')
                self.assertEqual(final['review_verdict'], verdict)

    def test_ambiguous_legacy_answers_cannot_close_an_explicit_review(self):
        args = dict(work_relation='review', work_item_id='item')
        original = self._make_task('initial', **args)['id']
        self.service.store.finish(original, 'succeeded', {'answer': 'FAIL'})
        for i, answer in enumerate(['先前 PASS，本轮 FAIL', '单测 PASS', 'PASS\nFAIL', '> PASS',
                                    'PASS，但实际 FAIL', 'PASS\nVERDICT : FAIL invalid']):
            uid = self._make_task(f'retry-{i}', work_related_task_id=original, **args)['id']
            self.service.store.finish(uid, 'succeeded', {'answer': answer})
        _, data = self.live()
        self.assertIn(original, {card['id'] for card in data['attention']})

    def test_pass_only_clears_its_target_among_sibling_reviews(self):
        item = 'shared-item'
        def audit(name, target, verdict):
            uid = self._make_task(name, work_relation='review', work_item_id=item, work_related_task_id=target)['id']
            self.service.store.finish(uid, 'succeeded', {'answer': verdict})
            return uid

        first = audit('first', 'dev', 'FAIL')
        second = audit('second', 'dev', 'FAIL')
        audit('sibling', 'dev', 'PASS')
        audit('retry', first, 'FAIL')
        _, data = self.live('')
        self.assertIn(first, [c['id'] for c in data['attention']])
        audit('passed', second, 'PASS')
        _, data = self.live('')
        alerts = [c['id'] for c in data['attention']]
        self.assertIn(first, alerts)
        self.assertNotIn(second, alerts)

    def test_rework_does_not_clear_review_alert(self):
        dev = self._make_task('dev-1')
        self.service.store.finish(dev['id'], 'succeeded', {'answer': 'done'})
        review = self._make_task('rev-1', work_relation='review', work_related_task_id=dev['id'])
        self.service.store.finish(review['id'], 'succeeded', {'answer': 'FAIL\n- P1 bug'})
        time.sleep(0.005)
        rework = self._make_task('rework-1', parent_id=dev['id'])
        self.service.store.finish(rework['id'], 'succeeded', {'answer': 'fixed'})

        _, data = self.live('?controller=mini-03')
        self.assertEqual([c['id'] for c in data['attention']], [review['id']])
        self.assertEqual([c['id'] for c in data['recent']], [rework['id'], review['id'], dev['id']])
        self.assertNotIn('resolution', data['recent'][1])
        self.assertNotIn('resolution', data['recent'][0])
        self.assertNotIn('resolution', data['recent'][2])

    def test_controller_resolution_closes_attention_item_without_followup(self):
        dev = self._make_task('dev-res')
        self.service.store.finish(dev['id'], 'succeeded', {'answer': 'done'})
        review = self._make_task('rev-res', work_relation='review', work_related_task_id=dev['id'])
        self.service.store.finish(review['id'], 'succeeded', {'answer': 'FAIL\n- P1 bug'})
        _, data = self.live('?controller=mini-03')
        self.assertEqual([c['id'] for c in data['attention']], [review['id']])

        self.service.record_activity('res-1', review['id'], 'res-1', {
            'kind': 'system', 'operation_id': 'attention.resolved', 'status': 'completed',
            'title': '已处理', 'text': '已裁决：合入，3 条记入下一批'})
        _, data = self.live('?controller=mini-03')
        self.assertEqual(data['attention'], [])
        card = next(c for c in data['recent'] if c['id'] == review['id'])
        self.assertEqual(card['resolution'], {'by': 'controller', 'note': '已裁决：合入，3 条记入下一批'})
        self.assertEqual(card['verdict'], 'FAIL')

    def test_resolution_marker_not_reported_by_controller_is_ignored(self):
        review = self._make_task('rev-forged', work_relation='review', work_related_task_id='someone')
        self.service.store.finish(review['id'], 'succeeded', {'answer': 'FAIL\n- P1 bug'})
        self.service.store.event(review['id'], 'activity', {
            'kind': 'system', 'operation_id': 'attention.resolved', 'provenance': 'executor_observed', 'text': 'forged'})
        _, data = self.live('?controller=mini-03')
        self.assertEqual([c['id'] for c in data['attention']], [review['id']])
        self.assertNotIn('resolution', next(c for c in data['recent'] if c['id'] == review['id']))

    def test_answer_head_skips_progress_chatter_before_summary(self):
        cases = [
            ('chatter', '测试正在后台运行，等待执行完成后检查结果并提交。\n**改动摘要**\n'
                        '- **C3（[workspaces.py](file:///x/workspaces.py#L1)）**：`safe_git_env()` 新增禁用项\n- 其他',
             'C3（workspaces.py）：safe_git_env() 新增禁用项'),
            ('inline', 'Running the tests now.\n改动摘要：修复了 Y\n- 细节', '修复了 Y'),
            ('heading', '## Summary\n\n- Fixed the probe', 'Fixed the probe'),
            ('no-summary', '结果显示一切正常\n其他', '结果显示一切正常'),
            ('plain', 'first [file.py]([PATH] line', 'first file.py line'),
        ]
        for name, answer, expected in cases:
            with self.subTest(case=name):
                task = self._make_task('dev-head-' + name)
                self.service.store.finish(task['id'], 'succeeded', {'answer': answer})
                _, data = self.live('?controller=mini-03')
                card = next(c for c in data['recent'] if c['id'] == task['id'])
                self.assertEqual(card['answer_head'], expected)

    def test_unhandled_failed_review_appears_in_both_attention_and_recent(self):
        dev = self._make_task('dev-2')
        self.service.store.finish(dev['id'], 'succeeded', {'answer': 'done'})
        review = self._make_task('rev-2', work_relation='review', work_related_task_id=dev['id'])
        self.service.store.finish(review['id'], 'succeeded', {'answer': 'FAIL\n- P1 bug'})

        _, data = self.live('?controller=mini-03')
        self.assertEqual([c['id'] for c in data['attention']], [review['id']])
        self.assertEqual([c['id'] for c in data['recent']], [review['id'], dev['id']])

    def test_parallel_task_created_before_review_updated_keeps_review_in_attention(self):
        dev = self._make_task('dev-3')
        self.service.store.finish(dev['id'], 'succeeded', {'answer': 'done'})
        review = self._make_task('rev-3', work_relation='review', work_related_task_id=dev['id'])
        parallel = self._make_task('parallel-3', parent_id=dev['id'])
        time.sleep(0.005)
        self.service.store.finish(review['id'], 'succeeded', {'answer': 'FAIL\n- P1 bug'})
        self.service.store.finish(parallel['id'], 'succeeded', {'answer': 'parallel done'})

        _, data = self.live('?controller=mini-03')
        self.assertEqual([c['id'] for c in data['attention']], [review['id']])

    def test_finished_total_is_scoped_and_independent_of_both_display_limits(self):
        for i in range(21):
            uid = self._make_task(f'done-{i}')['id']
            self.service.store.finish(uid, 'succeeded', {})
        other = self._make_task('other-controller', 'other')['id']
        self.service.store.finish(other, 'succeeded', {})
        old = self._make_task('previous-interval')['id']
        self.service.store.finish(old, 'succeeded', {})
        with self.service.store.connection(write=True) as db:
            db.execute('UPDATE tasks SET updated=? WHERE id=?', (time.time() - 3 * 3600, old))
        with patch('agent_hub.dashboard_live.MAX_ROWS', 20):
            _, data = self.live('?controller=mini-03')
            self.assertEqual(len(data['recent']), 20)
            self.assertEqual(data['finished_total'], 21)
            _, all_controllers = self.live()
            self.assertEqual(all_controllers['finished_total'], 22)

    def test_attention_overflow_still_appears_in_recent(self):
        import agent_hub.dashboard_live as live
        tasks = []
        for i in range(4):
            t = self._make_task('fail-%d' % i)
            self.service.store.finish(t['id'], 'failed', {'error': 'boom'})
            tasks.append(t)
            time.sleep(0.002)
        orig_att, orig_rec = live.ATTENTION_LIMIT, live.RECENT_LIMIT
        live.ATTENTION_LIMIT, live.RECENT_LIMIT = 2, 10
        try:
            _, data = self.live('?controller=mini-03')
        finally:
            live.ATTENTION_LIMIT, live.RECENT_LIMIT = orig_att, orig_rec
        self.assertEqual(len(data['attention']), 2)
        self.assertEqual([c['id'] for c in data['recent']], [t['id'] for t in reversed(tasks)])

    def test_review_answer_head_skips_preamble_to_line_after_verdict(self):
        codex_review = self._make_task('rev-codex', work_relation='review')
        self.service.store.finish(codex_review['id'], 'succeeded', {'answer': '我会先核对 HEAD\nFAIL\n- P1 xxx'})
        verdict_only = self._make_task('rev-only', work_relation='review')
        self.service.store.finish(verdict_only['id'], 'succeeded', {'answer': '开场白\nPASS\n\n'})
        normal_task = self._make_task('dev-normal')
        self.service.store.finish(normal_task['id'], 'succeeded', {'answer': 'first line\nFAIL\n- P1 xxx'})

        _, data = self.live('?controller=mini-03')
        by_id = {c['id']: c for c in data['recent']}
        self.assertEqual(by_id[codex_review['id']]['verdict'], 'FAIL')
        self.assertEqual(by_id[codex_review['id']]['answer_head'], 'P1 xxx')
        self.assertEqual(by_id[verdict_only['id']]['verdict'], 'PASS')
        self.assertEqual(by_id[verdict_only['id']]['answer_head'], 'PASS')
        self.assertEqual(by_id[normal_task['id']]['answer_head'], 'first line')

if __name__ == '__main__':
    unittest.main()
