import os
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub import mcp_server

# Never drive the developer's real Orca window from tests.
os.environ.pop('ORCA_CLI_COMMAND', None)


class McpControllerLabelTests(unittest.TestCase):
    def test_default_label_from_env_or_working_directory(self):
        with patch.dict(os.environ, {'AGENT_HUB_CONTROLLER': 'mini 03/x'}):
            self.assertEqual(mcp_server.default_controller(), 'mini-03-x')
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('AGENT_HUB_CONTROLLER', None)
            with patch.object(mcp_server.Path, 'cwd', return_value=Path('/Users/u/orca/workspaces/Orca/mini-03')):
                self.assertEqual(mcp_server.default_controller(), 'mini-03')
            with patch.object(mcp_server.Path, 'cwd', return_value=Path('/')):
                self.assertIsNone(mcp_server.default_controller())

    def test_submit_adds_label_and_retries_once_without_it_on_an_older_hub(self):
        calls = []
        def fake_invoke(name, arguments):
            calls.append(dict(arguments))
            if len(calls) == 1:
                return {'error': {'code': 'INVALID_ARGUMENT', 'message': '不允许设置内部任务字段'}}
            return {'id': 'task-1'}
        with patch.object(mcp_server, 'invoke', side_effect=fake_invoke), \
             patch.object(mcp_server, 'auto_board'), \
             patch.object(mcp_server, 'default_controller', return_value='mini-03'):
            result = mcp_server.submit_task(request_id='r', agent='codex', prompt='p', cwd='/tmp', mode='read_only')
        self.assertEqual(result, {'id': 'task-1'})
        self.assertEqual(calls[0]['controller'], 'mini-03')
        self.assertNotIn('controller', calls[1])

    def test_explicit_label_is_never_silently_dropped(self):
        calls = []
        def fake_invoke(name, arguments):
            calls.append(dict(arguments))
            return {'error': {'code': 'INVALID_ARGUMENT', 'message': '不允许设置内部任务字段'}}
        with patch.object(mcp_server, 'invoke', side_effect=fake_invoke), patch.object(mcp_server, 'auto_board'):
            result = mcp_server.submit_task(request_id='r', agent='codex', prompt='p', cwd='/tmp', mode='read_only',
                                            controller='mini-01')
        self.assertIn('error', result)
        self.assertEqual(len(calls), 1)


    def test_auto_board_runs_once_per_session_and_respects_switches(self):
        started = []
        class Thread:
            def __init__(self, target, name, daemon):
                self.target = target
            def start(self):
                started.append(self.target)
        mcp_server._board_started.clear()
        with patch.object(mcp_server.threading, 'Thread', Thread), \
             patch('agent_hub.orca_board.orca_cli', return_value='/bin/orca'), \
             patch.dict(os.environ, {'AGENT_HUB_ORCA_BOARD': ''}):
            mcp_server.auto_board('mini-03'); mcp_server.auto_board('mini-03')
            self.assertEqual(len(started), 1)
            mcp_server._board_started.clear()
            with patch.dict(os.environ, {'AGENT_HUB_ORCA_BOARD': 'off'}):
                mcp_server.auto_board('mini-03')
            with patch('agent_hub.orca_board.orca_cli', return_value=None):
                mcp_server.auto_board('mini-03')
            with patch.object(mcp_server, 'client', object()):
                mcp_server.auto_board('mini-03')
        self.assertEqual(len(started), 1)
        mcp_server._board_started.clear()

    def test_failed_submit_does_not_open_the_board(self):
        with patch.object(mcp_server, 'invoke', return_value={'error': {'code': 'X', 'message': 'no'}}), \
             patch.object(mcp_server, 'auto_board') as board:
            mcp_server.submit_task(request_id='r', agent='codex', prompt='p', cwd='/tmp', mode='read_only', controller='m')
        board.assert_not_called()
        with patch.object(mcp_server, 'invoke', return_value={'id': 't'}), patch.object(mcp_server, 'auto_board') as board:
            mcp_server.submit_task(request_id='r', agent='codex', prompt='p', cwd='/tmp', mode='read_only', controller='m')
        board.assert_called_once_with('m')

if __name__ == '__main__':
    unittest.main()
