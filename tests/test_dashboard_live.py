import http.client
import json
import tempfile
import threading
import time
import unittest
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
            self.assertEqual([c['id'] for c in data['recent']], [dev['id']])
            self.assertEqual(data['recent'][0]['title'], 'first task line')
            self.assertEqual(data['recent'][0]['answer_head'], 'first task line')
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

if __name__ == '__main__':
    unittest.main()
