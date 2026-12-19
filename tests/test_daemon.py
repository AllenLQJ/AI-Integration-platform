import json
import os
import signal
import subprocess
import sys
import time
try:
    import resource  # POSIX only; Windows has no RLIMIT_NOFILE to raise.
except ImportError:
    resource = None
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from pathlib import Path
from agent_hub.client import Client, daemon_environment
from agent_hub.daemon import make_server, raise_nofile_limit, report_unclean_exit, run as daemon_run
from agent_hub.models import HubError
from agent_hub.service import Service
from hub_fixtures import Fake


class DaemonTests(unittest.TestCase):
    def test_binding_does_not_resolve_the_host_name(self):
        # A reverse DNS lookup during bind hung the daemon on macOS CI runners.
        with tempfile.TemporaryDirectory() as td:
            service = Service(td, {'fake': Fake()})
            with patch('socket.getfqdn', side_effect=AssertionError('reverse DNS lookup')):
                server = make_server(service, 'private-test-value')
            try:
                self.assertGreater(server.server_port, 0)
            finally:
                server.server_close()
                service.close()

    def test_authenticated_short_rpc_and_shutdown(self):
        with tempfile.TemporaryDirectory() as td:
            service = Service(td, {'fake': Fake()})
            server = make_server(service, 'private-test-value')
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = 'http://127.0.0.1:' + str(server.server_port)
            try:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(url + '/health')
                self.assertEqual(error.exception.code, 401)
                health_req = urllib.request.Request(url + '/health',
                    headers={'Authorization': 'Bearer private-test-value'})
                with urllib.request.urlopen(health_req) as response:
                    health = json.load(response)
                self.assertTrue(health['ok'])
                self.assertIn('open_fds', health)
                if os.name == 'posix':
                    self.assertIsInstance(health['open_fds'], int)
                    self.assertGreater(health['open_fds'], 0)
                with patch('agent_hub.daemon.os.listdir', side_effect=OSError('EMFILE')):
                    with urllib.request.urlopen(health_req) as response:
                        degraded = json.load(response)
                    self.assertIsNone(degraded['open_fds'])
                request = urllib.request.Request(url + '/rpc', data=json.dumps({
                    'tool': 'list_agents', 'arguments': {}}).encode(),
                    headers={'Authorization': 'Bearer private-test-value', 'Content-Type': 'application/json'})
                with urllib.request.urlopen(request) as response:
                    result = json.load(response)
                self.assertTrue(result['result']['fake']['available'])
            finally:
                server.shutdown(); server.server_close(); thread.join(); service.close()

    @unittest.skipIf(resource is None, 'resource 模块仅在 POSIX 上可用')
    def test_daemon_run_raises_nofile_limit(self):
        with tempfile.TemporaryDirectory() as td:
            with patch('agent_hub.daemon.os.name', 'posix'), \
                 patch('resource.getrlimit', return_value=(256, 10240)), \
                 patch('resource.setrlimit') as setrlimit, \
                 patch('agent_hub.daemon.InstanceLock', side_effect=HubError('ALREADY_RUNNING', 'busy')):
                daemon_run(td)
            setrlimit.assert_called_once_with(resource.RLIMIT_NOFILE, (4096, 10240))

            with patch('agent_hub.daemon.os.name', 'posix'), \
                 patch('resource.getrlimit', return_value=(256, resource.RLIM_INFINITY)), \
                 patch('resource.setrlimit') as setrlimit:
                raise_nofile_limit()
            setrlimit.assert_called_once_with(resource.RLIMIT_NOFILE, (4096, resource.RLIM_INFINITY))

            with patch('agent_hub.daemon.os.name', 'posix'), \
                 patch('resource.getrlimit', return_value=(256, 1024)), \
                 patch('resource.setrlimit') as setrlimit:
                raise_nofile_limit()
            setrlimit.assert_called_once_with(resource.RLIMIT_NOFILE, (1024, 1024))

    @unittest.skipIf(os.name == 'nt', 'POSIX signal delivery')
    def test_stop_signals_run_daemon_cleanup(self):
        # Default SIGTERM/SIGHUP exit without `finally` (SIGINT raises mid-request):
        # executors stay unsupervised, connection.json goes stale and daemon.log says
        # nothing. The daemon must shut down like /shutdown and record the signal.
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(sig.name), tempfile.TemporaryDirectory() as td:
                (Path(td) / 'config.json').write_text(json.dumps({'agents': {}}), encoding='utf-8')
                src = str(Path(__file__).resolve().parents[1] / 'src')
                env = dict(os.environ, AGENT_HUB_DATA_DIR=td,
                           PYTHONPATH=os.pathsep.join(filter(None, [src, os.environ.get('PYTHONPATH')])))
                process = subprocess.Popen([sys.executable, '-m', 'agent_hub', 'daemon'], env=env,
                                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL)
                descriptor = Path(td) / 'connection.json'
                try:
                    deadline = time.monotonic() + 30
                    while not descriptor.exists() and process.poll() is None and time.monotonic() < deadline:
                        time.sleep(.05)
                    self.assertTrue(descriptor.exists(), (Path(td) / 'daemon.log').read_text(errors='replace'))
                    process.send_signal(sig)
                    self.assertEqual(process.wait(30), 0)
                    self.assertFalse(descriptor.exists())
                    log = (Path(td) / 'daemon.log').read_text(encoding='utf-8')
                    self.assertIn('INFO agent_hub.daemon: 开始停止：' + sig.name, log)
                    self.assertNotIn('没有正常停止', log)
                finally:
                    if process.poll() is None:
                        process.kill(); process.wait()

    def test_leftover_connection_file_reports_an_unclean_exit(self):
        # Only SIGKILL (or a crash) skips cleanup; the next daemon must say so.
        with tempfile.TemporaryDirectory() as td:
            descriptor = Path(td) / 'connection.json'
            with self.assertNoLogs('agent_hub.daemon', 'WARNING'):
                report_unclean_exit(descriptor)
            descriptor.write_text(json.dumps({'url': 'http://127.0.0.1:1', 'token': 't', 'pid': 4242}), encoding='utf-8')
            with self.assertLogs('agent_hub.daemon', 'WARNING') as logs:
                report_unclean_exit(descriptor)
            self.assertIn('pid=4242', logs.output[0])
            self.assertIn('没有正常停止', logs.output[0])


    def test_server_close_waits_for_in_flight_requests(self):
        # The handler threads are started outside ThreadingMixIn's tracking; a request
        # still running after close reopened tasks.db inside a directory being removed.
        with tempfile.TemporaryDirectory() as td:
            service = Service(td, {'fake': Fake()})
            server = make_server(service, 'secret')
            thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
            entered, finished = threading.Event(), threading.Event()
            original = service.call

            def slow_call(tool, arguments):
                entered.set(); time.sleep(.6)
                try:
                    return original(tool, arguments)
                finally:
                    finished.set()
            service.call = slow_call
            request = urllib.request.Request(
                'http://127.0.0.1:%d/rpc' % server.server_port,
                data=json.dumps({'tool': 'list_agents', 'arguments': {}}).encode(),
                headers={'Authorization': 'Bearer secret', 'Content-Type': 'application/json'})
            client = threading.Thread(target=lambda: urllib.request.urlopen(request, timeout=10).read(), daemon=True)
            try:
                client.start()
                self.assertTrue(entered.wait(5))
                server.shutdown(); thread.join()
                server.server_close()
                self.assertTrue(finished.is_set(), 'server_close returned while a request was running')
            finally:
                client.join(5)
                service.close()


class DaemonPortTests(unittest.TestCase):
    def test_reuse_address_is_disabled_only_on_windows(self):
        from agent_hub.daemon import HubHTTPServer
        self.assertEqual(HubHTTPServer.allow_reuse_address, os.name != 'nt')

    def test_port_option_validation_and_busy_port_falls_back(self):
        import json, socket
        from agent_hub.config import daemon_options
        from agent_hub.models import HubError
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(daemon_options(root), {'port': 0})
            for bad in ({'port': 80}, {'port': 70000}, {'port': '8080'}, {'port': True}, {'host': 'x'}, []):
                with self.subTest(bad=bad):
                    (root / 'config.json').write_text(json.dumps({'daemon': bad}), encoding='utf-8')
                    with self.assertRaises(HubError):
                        daemon_options(root)
            busy = socket.socket(); busy.bind(('127.0.0.1', 0)); busy.listen(1)
            port = busy.getsockname()[1]
            try:
                (root / 'config.json').write_text(json.dumps({'daemon': {'port': port}}), encoding='utf-8')
                self.assertEqual(daemon_options(root), {'port': port})
                service = Service(root / 'data', {})
                try:
                    with self.assertRaises(OSError):
                        make_server(service, 'secret', port)
                    server = make_server(service, 'secret')
                    self.assertNotEqual(server.server_port, port)
                    server.server_close()
                finally:
                    service.close()
            finally:
                busy.close()


if __name__ == '__main__': unittest.main()


class DaemonSpawnEnvironmentTests(unittest.TestCase):
    def test_session_variables_are_not_inherited(self):
        # The daemon outlives the agent session that starts it; Orca counts any process
        # holding a session's spawn token as that session still being alive.
        environ = {'PATH': '/bin', 'HOME': '/h', 'AGENT_HUB_DATA_DIR': '/d', 'HTTPS_PROXY': 'http://p',
                   'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 's', 'CLAUDE_PID': '1',
                   'ORCA_AGENT_SESSION_SPAWN_TOKEN': 't', 'CODEX_THREAD_ID': 'c',
                   'ANTIGRAVITY_CONVERSATION_ID': 'a', 'AI_AGENT': 'x'}
        self.assertEqual(daemon_environment(environ),
                         {'PATH': '/bin', 'HOME': '/h', 'AGENT_HUB_DATA_DIR': '/d', 'HTTPS_PROXY': 'http://p'})

    @unittest.skipIf(os.name == 'nt', 'Windows starts the daemon through WMI')
    def test_ensure_starts_the_daemon_without_session_variables(self):
        with tempfile.TemporaryDirectory() as td, \
             patch.dict(os.environ, {'ORCA_AGENT_SESSION_SPAWN_TOKEN': 't', 'CLAUDE_CODE_SESSION_ID': 's'}), \
             patch.object(Client, 'request', side_effect=[OSError('down'), {'ok': True}]), \
             patch('agent_hub.client.subprocess.Popen') as popen, \
             patch('agent_hub.client.time.sleep'):
            Client(td).ensure()
        env = popen.call_args.kwargs['env']
        self.assertNotIn('ORCA_AGENT_SESSION_SPAWN_TOKEN', env)
        self.assertNotIn('CLAUDE_CODE_SESSION_ID', env)
        self.assertEqual(env.get('PATH'), os.environ.get('PATH'))
        self.assertTrue(popen.call_args.kwargs['start_new_session'])
