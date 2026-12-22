import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from agent_hub.client import Client
from agent_hub.models import HubError


def _start_fake_server(responder):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/health':
                body = json.dumps({'ok': True}).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            size = int(self.headers.get('Content-Length', 0))
            _ = self.rfile.read(size)
            status, body, content_type = responder(self.path)
            raw = body.encode('utf-8') if isinstance(body, str) else body
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


class ClientErrorTests(unittest.TestCase):
    def _with_fake_server(self, responder, fn):
        server, thread = _start_fake_server(responder)
        try:
            with tempfile.TemporaryDirectory() as td:
                Path(td, 'connection.json').write_text(
                    json.dumps({'url': f'http://127.0.0.1:{server.server_port}', 'token': 'tok'}),
                    encoding='utf-8',
                )
                return fn(td)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_400_json_error_raises_hub_error(self):
        def responder(_path):
            return 400, json.dumps({'error': {'code': 'INVALID_ARGUMENT', 'message': '请求格式不正确', 'details': {'k': 1}}}), 'application/json'

        def check(td):
            with self.assertRaises(HubError) as ctx:
                Client(td).call('get_work_item', {'task_id': 'x', 'bad': True})
            self.assertEqual(ctx.exception.code, 'INVALID_ARGUMENT')
            self.assertEqual(str(ctx.exception), '请求格式不正确')
            self.assertEqual(ctx.exception.details, {'k': 1})

        self._with_fake_server(responder, check)

    def test_500_non_json_raises_hub_error_with_truncated_body(self):
        long_body = '<html>500 Internal Error ' + ('x' * 500) + '</html>'

        def responder(_path):
            return 500, long_body, 'text/html'

        def check(td):
            with self.assertRaises(HubError) as ctx:
                Client(td).call('get_work_item', {'task_id': 'x'})
            self.assertEqual(ctx.exception.code, 'HTTP_ERROR')
            self.assertIn('500', str(ctx.exception))
            self.assertLess(len(str(ctx.exception)), 250)

        self._with_fake_server(responder, check)

    def test_cli_rpc_error_exits_1_and_prints_json_without_traceback(self):
        def responder(_path):
            return 400, json.dumps({'error': {'code': 'INVALID_ARGUMENT', 'message': '请求格式不正确'}}), 'application/json'

        def check(td):
            env = dict(os.environ, AGENT_HUB_DATA_DIR=td, PYTHONPATH='src')
            proc = subprocess.run(
                [sys.executable, '-m', 'agent_hub', 'rpc', 'get_work_item',
                 '--arguments', '{"task_id":"x","bad":1}'],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertNotIn('Traceback', proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload['error']['code'], 'INVALID_ARGUMENT')
            self.assertEqual(payload['error']['message'], '请求格式不正确')

        self._with_fake_server(responder, check)

    def test_dispatch_tools_use_60s_http_timeout(self):
        seen = {}
        with tempfile.TemporaryDirectory() as td:
            client = Client(td)
            client.ensure = lambda timeout=None: None

            def fake_request(path, body=None, timeout=15):
                seen[body['tool']] = timeout
                return {'result': {'ok': True}}

            client.request = fake_request
            for tool in ('submit_task', 'continue_task', 'switch_executor', 'reconcile_task', 'get_task'):
                client.call(tool, {})
        self.assertEqual(seen['submit_task'], 60)
        self.assertEqual(seen['continue_task'], 60)
        self.assertEqual(seen['switch_executor'], 60)
        self.assertEqual(seen['reconcile_task'], 45)
        self.assertEqual(seen['get_task'], 15)


if __name__ == '__main__':
    unittest.main()
