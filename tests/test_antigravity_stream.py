import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agent_hub.adapters.antigravity import Antigravity
from agent_hub.models import HubError
from agent_hub.processes import AgyStream, run_process

CID = 'af1d7261-3492-4c00-b28d-adc3e95a80e5'


def step(index, state, step_type, **extra):
    return {'event': 'step_update', 'step_update': dict(conversation_id=CID, step_index=index, state=state,
                                                        step_type=step_type, **extra)}


# Shapes recorded from agy 1.6.0 `-p ... --output-format stream-json`.
RECORDS = [
    {'event': 'init', 'conversation_id': CID,
     'init': {'cwd': '/tmp/x', 'permission_mode': 'default', 'tools': ['run_command', 'read_file']}},
    step(0, 'DONE', 'user_input'),
    step(1, 'ACTIVE', 'tool', tool_name='run_command',
         tool_info={'name': 'run_command', 'parameters': {'CommandLine': 'ls'}}),
    step(1, 'DONE', 'tool', tool_name='run_command', duration_seconds=0.2,
         tool_info={'name': 'run_command', 'parameters': {'CommandLine': 'ls'},
                    'output': 'Command exited with code 0.\n\nCommand output:\nsecret-file.txt\n'}),
    step(2, 'ACTIVE', 'tool', tool_name='read_file',
         tool_info={'name': 'read_file', 'parameters': {'Path': '/tmp/x/a.txt'}}),
    step(2, 'DONE', 'tool', tool_name='read_file',
         tool_info={'name': 'read_file', 'parameters': {'Path': '/tmp/x/a.txt'}, 'output': '1 lines, 6 bytes'}),
    step(3, 'ACTIVE', 'tool', tool_name='edit_file',
         tool_info={'name': 'edit_file', 'parameters': {'Path': '/tmp/x/a.txt'}}),
    step(3, 'DONE', 'tool', tool_name='edit_file',
         tool_info={'name': 'edit_file', 'parameters': {'Path': '/tmp/x/a.txt'}}),
    step(4, 'ACTIVE', 'agent_response', text_delta='Appended '),
    step(4, 'DONE', 'agent_response', text_delta='the line.\n'),
    {'event': 'result', 'result': {'conversation_id': CID, 'status': 'SUCCESS', 'response': 'Appended the line.\n',
                                   'num_turns': 1, 'usage': {'input_tokens': 10, 'output_tokens': 4}}},
]


class AgyStreamTests(unittest.TestCase):
    def test_records_map_to_session_tool_activity_and_message_events(self):
        stream = AgyStream()
        events = [e for record in RECORDS for e in stream.events(record)]
        kinds = [k for k, _ in events]
        self.assertEqual(events[0], ('session', {'session_id': CID, 'source': 'cli_init'}))
        tools = [p for k, p in events if k == 'tool']
        self.assertEqual([(t['name'], t['status']) for t in tools], [
            ('run_command', 'started'), ('run_command', 'success'),
            ('read_file', 'started'), ('read_file', 'success'),
            ('edit_file', 'started'), ('edit_file', 'success')])
        activities = [p for k, p in events if k == 'activity']
        command = next(a for a in activities if a.get('operation', {}).get('command_display') == 'ls'
                       and a.get('status') == 'completed')
        self.assertEqual(command['operation'].get('exit_code'), 0)
        paths = {(a['kind'], a['operation'].get('path_display')) for a in activities if a.get('kind') != 'command'}
        self.assertIn(('file_read', 'a.txt'), paths)
        self.assertIn(('file_change', 'a.txt'), paths)
        self.assertEqual([p['message'] for k, p in events if k == 'message'], ['Appended the line.'])
        self.assertEqual(kinds[-1], 'progress')
        self.assertEqual(events[-1][1]['type'], 'turn.completed')

    def test_failed_tool_step_and_repeated_active_updates(self):
        stream = AgyStream()
        active = step(7, 'ACTIVE', 'tool', tool_name='run_command',
                      tool_info={'name': 'run_command', 'parameters': {'CommandLine': 'pytest'}})
        events = list(stream.events(active)) + list(stream.events(active))
        self.assertEqual(sum(1 for k, _ in events if k == 'tool'), 1)
        failed = list(stream.events(step(7, 'ERROR', 'tool', tool_name='run_command',
                                         tool_info={'name': 'run_command', 'parameters': {'CommandLine': 'pytest'}})))
        self.assertEqual(next(p for k, p in failed if k == 'tool')['status'], 'failed')


FAKE_AGY = r'''
import json, sys, time
records = json.loads(open(sys.argv[1]).read())
for record in records:
    print(json.dumps(record), flush=True)
    time.sleep(0.01)
'''


class AgyRunProcessTests(unittest.TestCase):
    def run_fake(self, records):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script, data = root / 'fake_agy.py', root / 'records.json'
            script.write_text(FAKE_AGY, encoding='utf-8')
            data.write_text(json.dumps(records), encoding='utf-8')
            events = []
            rc, out, err, logs = run_process([sys.executable, str(script), str(data)], td, dict(os.environ),
                                             threading.Event(), time.time() + 30, root / 'logs',
                                             lambda kind, payload: events.append((kind, payload)),
                                             allow_hub_events=False)
            log_text = (root / 'logs' / 'stdout.log').read_text(encoding='utf-8')
        return rc, out, events, log_text

    def test_live_events_emitted_and_log_keeps_answer_without_tool_output(self):
        rc, out, events, log_text = self.run_fake(RECORDS)
        self.assertEqual(rc, 0)
        self.assertIn(('session', {'session_id': CID, 'source': 'cli_init'}), events)
        self.assertTrue(any(k == 'tool' and p['name'] == 'edit_file' for k, p in events))
        self.assertNotIn('secret-file.txt', log_text)
        self.assertNotIn('"tools"', log_text)
        parsed = Antigravity('/usr/bin/true').parse(out)
        self.assertEqual(parsed['answer'], 'Appended the line.')
        self.assertEqual(parsed['usage'], {'input_tokens': 10, 'output_tokens': 4})


class AgyParseTests(unittest.TestCase):
    def setUp(self):
        self.adapter = Antigravity('/usr/bin/true')

    def lines(self, records):
        return '\n'.join(json.dumps(r) for r in records) + '\n'

    def test_command_requests_stream_json(self):
        # Sandbox off: this checks argv only and must not need ~/.gemini/antigravity-cli on the runner.
        adapter = Antigravity('/usr/bin/true', os_sandbox='off')
        argv = adapter.command({'mode': 'edit_worktree', 'prompt': 'x', 'workspace': '/tmp'})
        self.assertEqual(argv[argv.index('--output-format') + 1], 'stream-json')

    def test_failed_status_missing_result_and_text_fallback(self):
        failed = RECORDS[:-1] + [{'event': 'result', 'result': {'status': 'ERROR', 'response': ''}}]
        with self.assertRaises(HubError) as error:
            self.adapter.parse(self.lines(failed))
        self.assertEqual(error.exception.code, 'CLI_FAILED')
        with self.assertRaises(HubError) as error:
            self.adapter.parse(self.lines(RECORDS[:-1]))
        self.assertEqual(error.exception.code, 'INVALID_OUTPUT')
        self.assertEqual(self.adapter.parse('plain answer\n'), {'answer': 'plain answer'})

    def test_answer_with_unicode_line_separators_survives_the_log_round_trip(self):
        answer = 'first\u2028second\u2029third'
        records = RECORDS[:-1] + [{'event': 'result', 'result': {'status': 'SUCCESS', 'response': answer}}]
        text = '\n'.join(json.dumps(r, ensure_ascii=False) for r in records) + '\n'
        self.assertIn('\u2028', text)
        self.assertEqual(self.adapter.parse(text)['answer'], answer)


if __name__ == '__main__':
    unittest.main()
