import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_hub import build_info


def git(repo, *args):
    subprocess.run(['git', '-c', 'user.email=t@example.invalid', '-c', 'user.name=t', *args],
                   cwd=repo, check=True, capture_output=True)


class BuildInfoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.package = self.repo / 'src' / 'agent_hub'
        self.package.mkdir(parents=True)
        (self.package / '__init__.py').write_text("__version__ = 'x'\n")
        (self.package / 'service.py').write_text('A = 1\n')
        git(self.repo, 'init', '-q')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-qm', 'init')

    def state(self):
        return build_info.source_state(self.package, self.repo)

    def test_source_state_tracks_commit_dirty_and_digest(self):
        clean = self.state()
        self.assertEqual(len(clean['commit']), 12)
        self.assertFalse(clean['dirty'])
        (self.package / 'service.py').write_text('A = 2\n')
        dirty = self.state()
        self.assertTrue(dirty['dirty'])
        self.assertEqual(dirty['commit'], clean['commit'])
        self.assertNotEqual(dirty['src_digest'], clean['src_digest'])
        # Bytecode caches are not source.
        (self.package / '__pycache__').mkdir()
        (self.package / '__pycache__' / 'service.cpython-312.py').write_text('cache')
        self.assertEqual(self.state()['src_digest'], dirty['src_digest'])

    def test_compare_names_processes_behind_the_checkout(self):
        running = dict(build_info.capture(self.package, self.repo))
        report = build_info.compare(daemon=running, mcp=running, package_dir=self.package, repo=self.repo)
        self.assertEqual(report['stale'], [])
        self.assertNotIn('hint', report)
        (self.package / 'service.py').write_text('A = 3\n')
        report = build_info.compare(daemon=running, mcp=None, package_dir=self.package, repo=self.repo)
        self.assertEqual(report['stale'], ['daemon'])
        self.assertIn('restart', report['hint'])
        # A daemon too old to report its build cannot be shown to match.
        report = build_info.compare(daemon={}, package_dir=self.package, repo=self.repo)
        self.assertEqual(report['stale'], ['daemon'])

    def test_mcp_is_stale_only_when_a_module_it_loaded_changed(self):
        from types import SimpleNamespace
        (self.package / 'daemon.py').write_text('B = 1\n')
        mcp = build_info.capture(self.package, self.repo)
        loaded = {'agent_hub.service': SimpleNamespace(__file__=str(self.package / 'service.py')),
                  'agent_hub.builtin': SimpleNamespace(__file__=None)}
        check = lambda: build_info.compare(mcp=mcp, package_dir=self.package, repo=self.repo, loaded=loaded)
        (self.package / 'daemon.py').write_text('B = 2\n')  # the MCP server never loads the daemon side
        self.assertEqual(check()['stale'], [])
        (self.package / 'service.py').write_text('A = 9\n')
        report = check()
        self.assertEqual(report['stale'], ['mcp'])
        self.assertEqual(report['mcp']['changed'], ['service.py'])
        # Another process's MCP build has no per-module record here: the whole digest decides.
        other = dict(mcp, pid=mcp['pid'] + 1)
        self.assertEqual(build_info.compare(mcp=other, package_dir=self.package, repo=self.repo)['stale'], ['mcp'])

    def test_not_a_git_checkout_still_has_a_digest(self):
        plain = Path(self.tmp.name) / 'plain' / 'agent_hub'
        plain.mkdir(parents=True)
        (plain / '__init__.py').write_text('')
        state = build_info.source_state(plain, plain.parent)
        self.assertNotIn('commit', state)
        self.assertEqual(len(state['src_digest']), 16)

    def test_preload_imports_every_daemon_side_module(self):
        code = ('import sys; from agent_hub import build_info; build_info.preload_runtime_modules();'
                'print(" ".join(sorted(m for m in sys.modules if m.startswith("agent_hub"))))')
        src = str(Path(__file__).resolve().parents[1] / 'src')
        # Inherit the environment: Windows needs SYSTEMROOT and friends to start Python.
        completed = subprocess.run([sys.executable, '-c', code], env=dict(os.environ, PYTHONPATH=src),
                                   capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
        out = completed.stdout.split()
        for name in ('activity', 'dashboard_live', 'dashboard_timeline', 'prune', 'adapters.command', 'service'):
            self.assertIn('agent_hub.' + name, out)
        self.assertNotIn('agent_hub.mcp_server', out)


class ServiceBuildTests(unittest.TestCase):
    def test_capabilities_and_health_report_the_daemon_build(self):
        import json
        import threading
        import urllib.request
        from agent_hub.daemon import make_server
        from agent_hub.service import Service
        from hub_fixtures import Fake
        with tempfile.TemporaryDirectory() as td:
            service = Service(td, {'fake': Fake()})
            try:
                self.assertNotIn('service_build', service.call('get_capabilities', {}))
                service.build = build_info.capture()
                self.assertEqual(service.call('get_capabilities', {})['service_build'], service.build)
                server = make_server(service, 'secret')
                thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
                try:
                    request = urllib.request.Request('http://127.0.0.1:%d/health' % server.server_port,
                                                     headers={'Authorization': 'Bearer secret'})
                    with urllib.request.urlopen(request, timeout=10) as response:
                        self.assertEqual(json.load(response)['build'], service.build)
                finally:
                    server.shutdown(); thread.join(); server.server_close()
            finally:
                service.close()

    def test_status_puts_the_runtime_next_to_the_agents(self):
        from agent_hub.__main__ import status
        from agent_hub.client import Client

        class Local(Client):
            def call(self, tool, arguments=None):
                return {'fake': {'available': True}}

            def request(self, path, body=None, timeout=15):
                return {'ok': True, 'build': build_info.capture()}
        result = status(Local(tempfile.gettempdir()))
        self.assertEqual(result['agents'], {'fake': {'available': True}})
        self.assertEqual(result['hub']['stale'], [])


if __name__ == '__main__':
    unittest.main()
