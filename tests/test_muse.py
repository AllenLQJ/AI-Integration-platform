import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from agent_hub.adapters.muse import Muse
from agent_hub.config import adapters
from agent_hub.models import HubError


class FakeBridge:
    def __init__(self, token='test-bridge-token-1234567890'):
        self.token = token
        self.lock = threading.Lock()
        self.sessions = {}
        self.seq = 100
        self.send_calls = []
        self.fail_next_send = False
        self.fail_history_calls = 0
        self.on_send = None
        self.on_history = None
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _reply(self, code, data):
                raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _auth_ok(self):
                return self.headers.get('Authorization') == 'Bearer ' + bridge.token

            def do_GET(self):
                parsed = urlsplit(self.path)
                if parsed.path == '/health':
                    self._reply(200, {'ok': True, 'paired': True, 'node_id': 'gadget-test01', 'connected': True})
                    return
                if not self._auth_ok():
                    self._reply(401, {'ok': False, 'error': 'unauthorized'})
                    return
                if parsed.path == '/api/muse/history':
                    sid = (parse_qs(parsed.query).get('session_id') or [''])[0]
                    with bridge.lock:
                        if bridge.fail_history_calls > 0:
                            bridge.fail_history_calls -= 1
                            self._reply(502, {'ok': False, 'error': 'synthetic disconnect'})
                            return
                        events = list(bridge.sessions.get(sid, []))
                    if bridge.on_history:
                        override = bridge.on_history(bridge, sid, events)
                        if override is not None:
                            events = override
                    self._reply(200, {'ok': True, 'session_id': sid, 'events': events})
                    return
                self._reply(404, {'ok': False})

            def do_POST(self):
                if not self._auth_ok():
                    self._reply(401, {'ok': False, 'error': 'unauthorized'})
                    return
                length = int(self.headers.get('Content-Length') or '0')
                body = json.loads(self.rfile.read(length).decode('utf-8'))
                if self.path == '/api/muse/send':
                    sid = body['session_id']
                    msg = body['message']
                    with bridge.lock:
                        bridge.send_calls.append((sid, msg))
                        if bridge.fail_next_send:
                            bridge.fail_next_send = False
                            self._reply(502, {'ok': False, 'sent': False, 'error_code': 'DELIVERY_UNKNOWN'})
                            return
                        bridge.seq += 1
                        bridge.sessions.setdefault(sid, []).append({
                            'seq': bridge.seq, 'role': 'user', 'event_name': 'message.user',
                            'text': msg, 'reply_to_message_id': '',
                            'raw': {'payload': {'display_text_ready': True, 'status': 'completed'}},
                        })
                    if bridge.on_send:
                        bridge.on_send(bridge, sid, msg)
                    self._reply(200, {'ok': True, 'sent': True, 'acknowledged': True, 'session_id': sid, 'message_id': 'm1'})
                    return
                self._reply(404, {'ok': False})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server.server_port}'

    def add_assistant(self, sid, text):
        with self.lock:
            self.seq += 1
            self.sessions.setdefault(sid, []).append({
                'seq': self.seq, 'role': 'assistant', 'event_name': 'message.assistant',
                'text': text, 'reply_to_message_id': '',
                'raw': {'payload': {'display_text_ready': True, 'status': 'completed'}},
            })

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()


class MuseTest(unittest.TestCase):
    def test_config_loads_default_and_named_muse_and_diagnose(self):
        with FakeBridge() as bridge, tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tok = root / 'bridge_token'
            tok.write_text(bridge.token, encoding='utf-8')
            (root / 'config.json').write_text(json.dumps({
                'agents': {
                    'muse': {
                        'enabled': True,
                        'bridge_url': bridge.url,
                        'token_file': str(tok),
                    },
                    'muse_alt': {
                        'kind': 'muse',
                        'enabled': True,
                        'bridge_url': bridge.url,
                        'token_file': str(tok),
                    },
                }
            }), encoding='utf-8')
            loaded = adapters(root)
            self.assertIn('muse', loaded)
            self.assertIn('muse_alt', loaded)
            diag = loaded['muse'].diagnose()
            self.assertTrue(diag['available'])
            self.assertEqual(diag['node_id'], 'gadget-test01')
            self.assertFalse(diag['remote_cancel'])
            self.assertEqual(diag['capabilities'], ['delegate', 'continue'])

    def test_concurrent_sidechats_do_not_crosstalk(self):
        with FakeBridge() as bridge:
            def responder(b, sid, msg):
                if '[HUB:t1]' in msg:
                    b.add_assistant(sid, 'ALPHA\n[HUB:t1]')
                elif '[HUB:t2]' in msg:
                    b.add_assistant(sid, 'BETA\n[HUB:t2]')

            bridge.on_send = responder
            adapter = Muse(bridge.url, token=bridge.token, poll_interval=0.05)
            results = {}

            def run_one(tid, prompt):
                task = {'id': tid, 'prompt': prompt, 'deadline': time.time() + 10, 'context': {}}
                results[tid] = adapter.run(task, threading.Event(), lambda *_: None)

            t1 = threading.Thread(target=run_one, args=('t1', 'one'))
            t2 = threading.Thread(target=run_one, args=('t2', 'two'))
            t1.start(); t2.start()
            t1.join(5); t2.join(5)

            self.assertIn('ALPHA', results['t1']['answer'])
            self.assertIn('BETA', results['t2']['answer'])
            self.assertNotEqual(results['t1']['session_id'], results['t2']['session_id'])

    def test_continuation_reuses_session_and_baseline(self):
        with FakeBridge() as bridge:
            def responder(b, sid, msg):
                if '[HUB:parent1]' in msg:
                    b.add_assistant(sid, 'FIRST\n[HUB:parent1]')
                elif '[HUB:child1]' in msg:
                    b.add_assistant(sid, 'SECOND\n[HUB:child1]')

            bridge.on_send = responder
            adapter = Muse(bridge.url, token=bridge.token, poll_interval=0.05)
            r1 = adapter.run({'id': 'parent1', 'prompt': 'p1', 'deadline': time.time() + 10, 'context': {}},
                             threading.Event(), lambda *_: None)
            r2 = adapter.run({'id': 'child1', 'prompt': 'p2', 'resume_session': r1['session_id'],
                              'deadline': time.time() + 10, 'context': {}},
                             threading.Event(), lambda *_: None)
            self.assertEqual(r1['session_id'], r2['session_id'])
            self.assertIn('SECOND', r2['answer'])
            self.assertGreater(r2['completion_evidence']['baseline'], 0)

    def test_missing_token_file_is_auth_required_not_delivery_unknown(self):
        # Nothing was sent, so this must not be reported as an uncertain delivery.
        with FakeBridge() as bridge, tempfile.TemporaryDirectory() as tmp:
            adapter = Muse(bridge.url, token_file=str(Path(tmp) / 'missing'), poll_interval=0.05)
            with self.assertRaises(HubError) as ctx:
                adapter.run({'id': 't_auth', 'prompt': 'hi', 'deadline': time.time() + 5, 'context': {}},
                            threading.Event(), lambda *_: None)
            self.assertEqual(ctx.exception.code, 'AUTH_REQUIRED')

    def test_uncertain_send_never_retries(self):
        with FakeBridge() as bridge:
            bridge.fail_next_send = True
            adapter = Muse(bridge.url, token=bridge.token, poll_interval=0.05)
            with self.assertRaises(HubError) as ctx:
                adapter.run({'id': 't_err', 'prompt': 'hi', 'deadline': time.time() + 10, 'context': {}},
                            threading.Event(), lambda *_: None)
            self.assertEqual(ctx.exception.code, 'DELIVERY_UNKNOWN')
            self.assertEqual(len(bridge.send_calls), 1)

    def test_disconnect_after_send_is_remote_state_unknown(self):
        with FakeBridge() as bridge:
            bridge.fail_history_calls = 5
            events = []
            adapter = Muse(bridge.url, token=bridge.token, poll_interval=0.05)
            with self.assertRaises(HubError) as ctx:
                adapter.run({'id': 't_disc', 'prompt': 'hi', 'deadline': time.time() + 10, 'context': {}},
                            threading.Event(), lambda *args: events.append(args))
            self.assertEqual(ctx.exception.code, 'REMOTE_STATE_UNKNOWN')
            self.assertIn('session', [e[0] for e in events])
            self.assertIn('accepted', [e[0] for e in events])
            self.assertEqual(len(bridge.send_calls), 1)

    def test_human_wait_and_resume(self):
        with FakeBridge() as bridge, tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            events = []

            def responder(b, sid, msg):
                if '用户已确认人工处理完成' in msg:
                    b.add_assistant(sid, 'RESUMED_OK\n[HUB:twait]')
                else:
                    b.add_assistant(sid, '需要审批\n[HUB_WAIT:twait:approval]')

            def on_event(kind, data):
                events.append((kind, data))
                if kind == 'waiting_for_user':
                    (log_dir / 'muse-resume.json').write_text(
                        json.dumps({'intervention_id': data['intervention_id']}), encoding='utf-8'
                    )

            bridge.on_send = responder
            adapter = Muse(bridge.url, token=bridge.token, poll_interval=0.05)
            res = adapter.run({'id': 'twait', 'prompt': 'need approval', 'log_dir': str(log_dir),
                               'deadline': time.time() + 10, 'context': {}},
                              threading.Event(), on_event)
            self.assertIn('RESUMED_OK', res['answer'])
            self.assertTrue(any(k == 'waiting_for_user' for k, _ in events))
            self.assertTrue(any(k == 'user_wait_resumed' for k, _ in events))

    def test_cancel_reports_local_only_not_remote_cancelled(self):
        with FakeBridge() as bridge:
            adapter = Muse(bridge.url, token=bridge.token, poll_interval=0.05)
            cancel = threading.Event()
            threading.Timer(0.15, cancel.set).start()
            with self.assertRaises(HubError) as ctx:
                adapter.run({'id': 'tcancel', 'prompt': 'slow', 'deadline': time.time() + 10, 'context': {}},
                            cancel, lambda *_: None)
            self.assertEqual(ctx.exception.code, 'CANCELLED')
            self.assertFalse(ctx.exception.details.get('remote_cancelled'))

    def test_media_request_rejected_explicitly(self):
        adapter = Muse('http://127.0.0.1:9', token='x' * 32)
        with self.assertRaises(HubError) as ctx:
            adapter.run({'id': 'timg', 'prompt': 'draw', 'deadline': time.time() + 10,
                         'context': {'payload': {'requested_output': {'media_type': 'image'}}}},
                        threading.Event(), lambda *_: None)
        self.assertEqual(ctx.exception.code, 'UNSUPPORTED_MEDIA_TYPE')


if __name__ == '__main__':
    unittest.main()
