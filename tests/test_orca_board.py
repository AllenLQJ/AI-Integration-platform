import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub import orca_board
from agent_hub.orca_board import OrcaBoardError, ensure_board

# A stand-in for the Orca CLI: tab state lives in a JSON file, `goto`/`tab create`
# load the page, and the page reports the data-hub-* attributes the real live page sets.
FAKE_ORCA = r'''
import json, os, sys
from urllib.parse import parse_qs, urlsplit
state_path = os.environ['FAKE_ORCA_STATE']
state = json.load(open(state_path))
args = [a for a in sys.argv[1:] if a != '--json']
state['calls'].append(args)
def page_state(url):
    parts = urlsplit(url)
    if parts.path != '/dashboard/live.html' or state.get('never_connect'):
        return {}
    controller = (parse_qs(parts.query).get('controller') or [''])[0]
    return {'hubView': 'live', 'hubState': 'connected', 'hubController': controller}
def value(flag):
    return args[args.index(flag) + 1]
result = {}
if args[:2] == ['tab', 'list']:
    state['lists'] = state.get('lists', 0) + 1
    if state.get('move_on_list') == state['lists']:
        state['tabs'][0]['url'] = 'https://example.com/'   # the user navigated this tab away
        state['pages'].pop(state['tabs'][0]['browserPageId'], None)
    result = {'tabs': state['tabs']}
elif args[:2] == ['tab', 'create']:
    page = 'new-%d' % len(state['tabs'])
    state['tabs'].append({'browserPageId': page, 'url': value('--url').split('#')[0]})
    state['pages'][page] = page_state(value('--url'))
    result = {'browserPageId': page}
elif args[0] == 'goto':
    page = value('--page')
    for tab in state['tabs']:
        if tab['browserPageId'] == page:
            tab['url'] = value('--url').split('#')[0]
    state['pages'][page] = page_state(value('--url'))
elif args[0] == 'eval':
    result = {'result': json.dumps(state['pages'].get(value('--page'), {}))}
json.dump(state, open(state_path, 'w'))
print(json.dumps({'ok': True, 'result': result}))
'''


class FakeClient:
    def __init__(self, root, port):
        self.root = Path(root)
        (self.root / 'connection.json').write_text(json.dumps({'url': 'http://127.0.0.1:%d' % port}), encoding='utf-8')
        self.port = port
        self.tickets = []

    def ensure(self):
        pass

    def request(self, path, body=None, timeout=15):
        assert path == '/dashboard/ticket'
        self.tickets.append(body)
        query = '?controller=' + body['controller'] if body.get('controller') else ''
        return {'url': 'http://127.0.0.1:%d/dashboard/live.html%s#ticket=t%d' % (self.port, query, len(self.tickets))}


class OrcaBoardTests(unittest.TestCase):
    def test_nested_workspace_label(self):
        with patch.dict(os.environ, {'AGENT_HUB_CONTROLLER': ''}):
            self.assertEqual(orca_board.default_controller('/tmp/workspaces/Orca/mbp-03/work/app'), 'mbp-03')
            self.assertEqual(orca_board.default_controller('/tmp/project/app'), 'app')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.cli = root / 'orca'
        self.cli.write_text('#!' + sys.executable + '\n' + FAKE_ORCA, encoding='utf-8')
        self.cli.chmod(self.cli.stat().st_mode | stat.S_IEXEC)
        self.state_path = root / 'state.json'
        self.client = FakeClient(root, 47821)
        self.env = patch.dict(os.environ, {'FAKE_ORCA_STATE': str(self.state_path), 'ORCA_CLI_COMMAND': str(self.cli)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_with(self, tabs, pages=None, **extra):
        self.state_path.write_text(json.dumps(dict(tabs=tabs, pages=pages or {}, calls=[], **extra)), encoding='utf-8')
        result = ensure_board(self.client, self.tmp.name, 'mini-03')
        return result, json.loads(self.state_path.read_text(encoding='utf-8'))

    def test_outside_orca_is_skipped(self):
        with patch.dict(os.environ, {'ORCA_CLI_COMMAND': ''}):
            self.assertEqual(ensure_board(self.client, self.tmp.name, 'mini-03')['status'], 'skipped')

    @unittest.skipIf(os.name == 'nt', '测试用 POSIX shell 脚本模拟 orca CLI')
    def test_connected_same_controller_tab_is_reused_without_navigation(self):
        url = 'http://127.0.0.1:47821/dashboard/live.html?controller=mini-03'
        result, state = self.run_with([{'browserPageId': 'p1', 'url': url}],
                                      {'p1': {'hubView': 'live', 'hubState': 'connected', 'hubController': 'mini-03'}})
        self.assertEqual(result, {'status': 'reused', 'page': 'p1'})
        self.assertFalse(any(c[0] in {'goto'} or c[:2] == ['tab', 'create'] for c in state['calls']))
        self.assertEqual(self.client.tickets, [])

    @unittest.skipIf(os.name == 'nt', '测试用 POSIX shell 脚本模拟 orca CLI')
    def test_older_hub_page_on_this_port_is_turned_into_the_live_view(self):
        result, state = self.run_with([{'browserPageId': 'old', 'title': 'Agent Hub · 工作空间',
                                        'url': 'http://127.0.0.1:47821/dashboard/'}])
        self.assertEqual(result, {'status': 'refreshed', 'page': 'old'})
        self.assertEqual(self.client.tickets, [{'view': 'live', 'controller': 'mini-03'}])
        self.assertTrue(state['tabs'][0]['url'].endswith('/dashboard/live.html?controller=mini-03'))
        self.assertFalse(any(c[:2] == ['tab', 'create'] for c in state['calls']))

    @unittest.skipIf(os.name == 'nt', '测试用 POSIX shell 脚本模拟 orca CLI')
    def test_unproven_pages_are_never_navigated(self):
        tabs = [{'browserPageId': 'stale', 'url': 'http://127.0.0.1:59932/dashboard/'},          # dead old port
                {'browserPageId': 'other-app', 'title': 'My App', 'url': 'http://127.0.0.1:3000/dashboard/'}]
        result, state = self.run_with(tabs)
        self.assertEqual(result['status'], 'opened')
        self.assertFalse(any(c[0] == 'goto' for c in state['calls']))
        self.assertEqual([t['url'] for t in state['tabs'][:2]], [t['url'] for t in tabs])

    @unittest.skipIf(os.name == 'nt', '测试用 POSIX shell 脚本模拟 orca CLI')
    def test_tab_moved_away_before_navigation_is_left_alone(self):
        url = 'http://127.0.0.1:47821/dashboard/live.html?controller=mini-03'
        result, state = self.run_with([{'browserPageId': 'p1', 'url': url}],
                                      {'p1': {'hubView': 'live', 'hubState': 'error', 'hubController': 'mini-03'}},
                                      move_on_list=2)
        self.assertEqual(result['status'], 'opened')
        self.assertEqual(state['tabs'][0]['url'], 'https://example.com/')
        self.assertFalse(any(c[0] == 'goto' and 'p1' in c for c in state['calls']))

    @unittest.skipIf(os.name == 'nt', '测试用 POSIX shell 脚本模拟 orca CLI')
    def test_no_dashboard_tab_opens_one_split_right(self):
        result, state = self.run_with([{'browserPageId': 'docs', 'url': 'https://example.com/'}])
        self.assertEqual(result['status'], 'opened')
        create = next(c for c in state['calls'] if c[:2] == ['tab', 'create'])
        self.assertEqual(create[create.index('--split') + 1], 'right')
        self.assertNotIn('--focus', create)

    @unittest.skipIf(os.name == 'nt', '测试用 POSIX shell 脚本模拟 orca CLI')
    def test_prefers_this_controllers_live_tab_and_never_duplicates(self):
        tabs = [{'browserPageId': 'history', 'url': 'http://127.0.0.1:47821/dashboard/'},
                {'browserPageId': 'other', 'url': 'http://127.0.0.1:47821/dashboard/live.html?controller=mini-01'},
                {'browserPageId': 'mine', 'url': 'http://127.0.0.1:47821/dashboard/live.html?controller=mini-03'}]
        pages = {'other': {'hubView': 'live', 'hubState': 'connected', 'hubController': 'mini-01'},
                 'mine': {'hubView': 'live', 'hubState': 'error', 'hubController': 'mini-03'}}  # e.g. after a long sleep
        result, state = self.run_with(tabs, pages)
        self.assertEqual(result, {'status': 'refreshed', 'page': 'mine'})
        self.assertEqual(len(state['tabs']), 3)

    @unittest.skipIf(os.name == 'nt', '测试用 POSIX shell 脚本模拟 orca CLI')
    def test_page_that_never_connects_is_reported(self):
        with patch.object(orca_board, 'WAIT_SECONDS', 1.0):
            with self.assertRaises(OrcaBoardError):
                self.run_with([], never_connect=True)


if __name__ == '__main__':
    unittest.main()
