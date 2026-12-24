import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_hub import launch_agent
from agent_hub.client import Client
from agent_hub.models import HubError


class LaunchAgentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        home = patch.object(Path, 'home', return_value=self.root)
        home.start()
        self.addCleanup(home.stop)

    def test_definition(self):
        with patch.dict(os.environ, {'ORCA_SECRET': 'not-for-launchd'}):
            job = launch_agent.definition(self.root)
        self.assertTrue(job['RunAtLoad'])
        self.assertEqual(job['KeepAlive'], {'SuccessfulExit': False})
        self.assertNotIn('not-for-launchd', str(job))
        self.assertEqual(job['ProgramArguments'][-1], str(self.root.resolve()))
        self.assertNotEqual(job['Label'], launch_agent.location(self.root / 'other')[0])
        self.assertFalse(launch_agent.start_if_installed(self.root))

    @unittest.skipUnless(os.name == 'posix', 'launchctl uses uid')
    @patch.object(launch_agent.sys, 'platform', 'darwin')
    def test_managed_start_does_not_spawn_or_kill(self):
        _, path = launch_agent.location(self.root)
        path.parent.mkdir(parents=True)
        path.touch()
        client = Client(self.root)
        with patch.object(client, 'request', side_effect=[OSError(), {'ok': True}]), \
                patch('subprocess.run') as run, patch('subprocess.Popen') as spawn:
            run.return_value.returncode = 0
            client.ensure()
            self.assertEqual(run.call_args.args[0][:2], ['/bin/launchctl', 'kickstart'])
            self.assertNotIn('-k', run.call_args.args[0])
            spawn.assert_not_called()

    def test_launchctl_failure_does_not_fall_back(self):
        import subprocess
        with patch('agent_hub.launch_agent.sys.platform', 'darwin'), \
                patch('agent_hub.launch_agent.os.getuid', return_value=501, create=True), \
                patch('subprocess.run', side_effect=subprocess.CalledProcessError(1, 'launchctl')):
            _, path = launch_agent.location(self.root)
            path.parent.mkdir(parents=True)
            path.touch()
            with self.assertRaises(HubError):
                launch_agent.start_if_installed(self.root)
