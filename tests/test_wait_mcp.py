import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from agent_hub.daemon import make_server
from agent_hub.service import Service
from hub_fixtures import Fake


class WaitMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_wait_does_not_block_query_and_matches_http_contract(self):
        with tempfile.TemporaryDirectory() as td:
            service = Service(td, {'fake': Fake()})
            server = make_server(service, 'test-private-value')
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            Path(td, 'connection.json').write_text(json.dumps({
                'url': 'http://127.0.0.1:' + str(server.server_port), 'token': 'test-private-value'}))
            params = StdioServerParameters(command=sys.executable, args=['-m', 'agent_hub', 'mcp'],
                env=dict(os.environ, AGENT_HUB_DATA_DIR=td, PYTHONUTF8='1'))
            try:
                async with stdio_client(params) as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()
                        tools = {t.name: t for t in (await session.list_tools()).tools}
                        self.assertIn('wait_for_task', tools)
                        self.assertIn('get_capabilities', tools)
                        self.assertIn('get_artifact', tools)
                        self.assertIn('context', tools['submit_task'].inputSchema['properties'])
                        self.assertIn('work_item_id', tools['submit_task'].inputSchema['properties'])
                        caps = json.loads((await session.call_tool('get_capabilities', {})).content[0].text)
                        self.assertEqual(caps['contract_version'], '1.0')
                        missing = json.loads((await session.call_tool('get_artifact', {'artifact_id': 'missing'})).content[0].text)
                        self.assertFalse(missing['error']['retryable'])
                        self.assertEqual(missing['error']['code'], 'ARTIFACT_NOT_FOUND')
                        self.assertTrue(tools['wait_for_task'].annotations.readOnlyHint)
                        work_item = json.loads((await session.call_tool('create_work_item', dict(
                            request_id='wi:mcp-wait', title='mcp wait'))).content[0].text)
                        created = await session.call_tool('submit_task', dict(request_id='mcp-wait',
                            agent='fake', prompt='wait', cwd=td, mode='read_only',
                            work_item_id=work_item['work_item_id']))
                        task = json.loads(created.content[0].text)
                        waiting = asyncio.create_task(session.call_tool('wait_for_task',
                            dict(task_id=task['id'], timeout_seconds=1)))
                        await asyncio.sleep(.15)
                        self.assertFalse(waiting.done())
                        start = time.monotonic()
                        query = await session.call_tool('get_task', {'task_id': task['id']})
                        self.assertLess(time.monotonic() - start, .6)
                        self.assertEqual(json.loads(query.content[0].text)['state'], 'running')
                        timeout = json.loads((await waiting).content[0].text)
                        self.assertTrue(timeout['timed_out'])
                        self.assertEqual(timeout['state'], 'running')
                        await session.call_tool('cancel_task', {'task_id': task['id']})
                        final = await session.call_tool('wait_for_task', dict(task_id=task['id'],
                            after_seq=timeout['next_seq'], timeout_seconds=2, include_events=True))
                        response = json.loads(final.content[0].text)
                        self.assertEqual(response['state'], 'cancelled')
                        self.assertEqual(response, service.call('wait_for_task', dict(task_id=task['id'],
                            after_seq=timeout['next_seq'], timeout_seconds=0)))
                        # Default page: same cursor and state, no event bodies in the controller context.
                        compact = json.loads((await session.call_tool('wait_for_task', dict(
                            task_id=task['id'], after_seq=timeout['next_seq'], timeout_seconds=0))).content[0].text)
                        self.assertNotIn('events', compact)
                        self.assertEqual(compact['event_count'], len(response['events']))
                        self.assertEqual({k: v for k, v in compact.items() if k not in {'event_count', 'last_message'}},
                                         {k: v for k, v in response.items() if k != 'events'})
                        error = await session.call_tool('wait_for_task', {'task_id': 'missing'})
                        self.assertEqual(json.loads(error.content[0].text)['error']['code'], 'TASK_NOT_FOUND')
                        for bad in ({'timeout_seconds': True}, {'after_seq': True}):
                            with self.subTest(bad=bad):
                                rejected = await session.call_tool('wait_for_task', dict(task_id=task['id'], **bad))
                                payload = json.loads(rejected.content[0].text) if not rejected.isError else {}
                                self.assertTrue(rejected.isError or payload.get('error', {}).get('code') == 'INVALID_ARGUMENT')
            finally:
                await asyncio.to_thread(server.shutdown)
                server.server_close(); thread.join(2); service.close()


class CompactWaitTests(unittest.TestCase):
    def test_compact_keeps_cursor_and_latest_message_only(self):
        from agent_hub.mcp_server import LAST_MESSAGE_CHARS, compact_wait
        page = {'state': 'running', 'next_seq': 9, 'has_more': False, 'timed_out': True, 'events': [
            {'seq': 7, 'kind': 'message', 'data': {'message': 'old'}},
            {'seq': 8, 'kind': 'message', 'data': {'message': 'x' * 2000}},
            {'seq': 9, 'kind': 'tool', 'data': {'name': 'exec', 'operation': {'stdout_excerpt': 'y' * 9000}}}]}
        compact = compact_wait(page)
        self.assertNotIn('events', compact)
        self.assertEqual((compact['state'], compact['next_seq'], compact['event_count']), ('running', 9, 3))
        self.assertEqual(compact['last_message'], 'x' * LAST_MESSAGE_CHARS)
        self.assertIsNone(compact_wait(dict(page, events=[]))['last_message'])
        error = {'error': {'code': 'TASK_NOT_FOUND'}}
        self.assertEqual(compact_wait(error), error)


    def test_compact_result_swaps_diff_for_diffstat(self):
        from agent_hub.mcp_server import compact_result
        diff = 'diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1,2 @@\n-a\n+b\n+c\n'
        result = {'ready': True, 'answer': 'done', 'artifacts': {'diff': diff, 'baseline': 'abc', 'workspace': '/w'}}
        compact = compact_result(result)
        self.assertNotIn('diff', compact['artifacts'])
        self.assertEqual(compact['artifacts']['baseline'], 'abc')
        self.assertEqual(compact['artifacts']['diff_stat']['files'], [{'path': 'x.py', 'added': 2, 'removed': 1}])
        self.assertEqual(compact['answer'], 'done')
        self.assertEqual(result['artifacts']['diff'], diff)
        for untouched in ({'ready': False}, {'error': {'code': 'TASK_NOT_FOUND'}}, {'artifacts': {'logs': 'x'}}):
            self.assertEqual(compact_result(untouched), untouched)


if __name__ == '__main__':
    unittest.main()


class CompactDetailTests(unittest.TestCase):
    def event(self, seq, event_kind, **data):
        return {'seq': seq, 'kind': event_kind, 'data': data, 'timestamp': 0}

    def test_work_item_counts_tool_and_activity_events_instead_of_returning_them(self):
        from agent_hub.mcp_server import WORK_ITEM_MESSAGE_CHARS, compact_work_item
        events = [self.event(1, 'state', state='running'),
                  self.event(2, 'tool', name='command_execution', operation={'command_display': 'x' * 4000}),
                  self.event(3, 'activity', kind='command', stdout_excerpt='y' * 16000),
                  self.event(4, 'activity', kind='command'),
                  self.event(5, 'message', message='z' * (WORK_ITEM_MESSAGE_CHARS + 50))]
        item = {'root_task_id': 'r', 'attempts': [{'task_id': 'r', 'state': 'succeeded', 'events': events},
                                                  {'task_id': 's', 'state': 'queued', 'events': []}]}
        compact = compact_work_item(item)
        first = compact['attempts'][0]
        self.assertEqual([e['seq'] for e in first['events']], [1, 5])
        self.assertEqual(first['events_omitted'], {'tool': 1, 'activity': 2})
        self.assertEqual(len(first['events'][1]['data']['message']), WORK_ITEM_MESSAGE_CHARS)
        self.assertTrue(first['events'][1]['data']['message_truncated'])
        self.assertNotIn('events_omitted', compact['attempts'][1])
        self.assertIn('include_events', compact['events_hint'])
        self.assertEqual(item['attempts'][0]['events'], events)  # the input is not mutated
        error = {'error': {'code': 'NOT_FOUND'}}
        self.assertEqual(compact_work_item(error), error)

    def test_event_page_stops_at_the_byte_budget_and_resumes_from_its_cursor(self):
        from agent_hub.mcp_server import budget_events
        events = [self.event(seq, 'activity', stdout_excerpt='o' * 1000) for seq in range(10, 20)]
        page = {'events': events, 'next_seq': 19}
        cut = budget_events(page, budget=3500)
        self.assertEqual([e['seq'] for e in cut['events']], [10, 11, 12])
        self.assertEqual((cut['next_seq'], cut['has_more'], cut['truncated_by_size']), (12, True, True))
        self.assertIs(budget_events(page, budget=10 ** 6), page)
        # A single event over budget still moves the cursor.
        self.assertEqual([e['seq'] for e in budget_events(page, budget=10)['events']], [10])


class ThreadedToolTests(unittest.TestCase):
    def test_blocking_tools_run_concurrently_off_the_event_loop(self):
        # FastMCP runs a plain `def` tool inline on the event loop; parallel calls queued
        # behind each other (and behind a daemon start-up in the first call).
        from unittest.mock import patch
        from agent_hub import mcp_server

        def slow(name, arguments):
            time.sleep(.5)
            return {'tool': name, 'arguments': arguments}

        async def scenario():
            started = time.monotonic()
            results = await asyncio.gather(*(
                mcp_server.mcp.call_tool('get_task', {'task_id': str(i)}) for i in range(3)))
            return time.monotonic() - started, results

        with patch.object(mcp_server, 'invoke', side_effect=slow):
            elapsed, results = asyncio.run(scenario())
        self.assertLess(elapsed, 1.2)
        self.assertEqual(len(results), 3)
        tools = {tool.name: tool for tool in asyncio.run(mcp_server.mcp.list_tools())}
        self.assertEqual(set(tools['submit_task'].inputSchema['required']),
                         {'request_id', 'agent', 'prompt', 'cwd', 'mode'})
        # Direct callers still get the synchronous function.
        self.assertFalse(asyncio.iscoroutinefunction(mcp_server.get_task))

    def test_get_work_item_forwards_include_events_without_recompacting(self):
        from unittest.mock import patch
        from agent_hub import mcp_server

        sentinel = {'attempts': [{'events': [{'kind': 'tool', 'seq': 1, 'data': {}}]}]}
        with patch.object(mcp_server, 'invoke', return_value=sentinel) as mocked:
            self.assertIs(mcp_server.get_work_item('t1'), sentinel)
            mocked.assert_called_with('get_work_item', {'task_id': 't1', 'include_events': False})
            self.assertIs(mcp_server.get_work_item('t1', include_events=True), sentinel)
            mocked.assert_called_with('get_work_item', {'task_id': 't1', 'include_events': True})
