import json
import tempfile
import unittest
import asyncio
import threading
import time
from types import SimpleNamespace
from contextlib import asynccontextmanager
from unittest.mock import patch
from pathlib import Path
from agent_hub.adapters.codex import Codex
from agent_hub.adapters.claude import Claude
from agent_hub.adapters.muse import Muse
from agent_hub.models import HubError


class AdapterTests(unittest.TestCase):
    def test_muse_json_text_response_preserves_session_and_errors(self):
        for payload in ({'ok': True, 'result': {'session_id': 'sid'}},
                        {'ok': False, 'error': {'code': 'AUTH_REQUIRED'}}):
            response = SimpleNamespace(structuredContent=None,
                content=[SimpleNamespace(type='text', text=json.dumps(payload))])
            self.assertEqual(Muse.response_payload(response), payload)

    def test_muse_text_history_and_empty_history(self):
        rows = [{'seq': 1}, {'seq': 2}]
        response = SimpleNamespace(structuredContent=None,
            content=[SimpleNamespace(type='text', text=json.dumps(row)) for row in rows])
        self.assertEqual(Muse.response_payload(response), rows)
        self.assertEqual(Muse.response_payload(SimpleNamespace(structuredContent=None, content=[])), [])
        response.content = [SimpleNamespace(type='text', text='invalid')]
        with self.assertRaises(HubError): Muse.response_payload(response)

    def test_codex_parse_and_resume_policy(self):
        adapter = Codex('codex.exe')
        output = '\n'.join(json.dumps(e) for e in [
            {'type': 'thread.started', 'thread_id': 'sid'},
            {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'done'}},
            {'type': 'turn.completed'}])
        self.assertEqual(adapter.parse(output)['answer'], 'done')
        args = adapter.command({'prompt': 'hi', 'mode': 'read_only', 'resume_session': 'sid'})
        self.assertIn('resume', args)
        self.assertIn('sandbox_mode="read-only"', args)
        self.assertIn('--ignore-user-config', args)
        self.assertNotIn('-m', args)
        self.assertNotIn('model', adapter.diagnose())

    def test_codex_model_option_and_validation(self):
        adapter = Codex('codex.exe', model='test-model')
        init_args = adapter.command({'prompt': 'hi', 'mode': 'read_only'})
        resume_args = adapter.command({'prompt': 'hi', 'mode': 'edit_worktree', 'resume_session': 'sid'})
        for argv in (init_args, resume_args):
            idx = argv.index('-m')
            self.assertEqual(argv[idx + 1], 'test-model')
            self.assertIn('--', argv)
        self.assertEqual(init_args[-2:], ['--', 'hi'])
        self.assertEqual(resume_args[-3:], ['--', 'sid', 'hi'])
        dash_init = adapter.command({'prompt': '--dangerously-bypass-approvals-and-sandbox', 'mode': 'read_only'})
        dash_resume = adapter.command({'prompt': '-m foo', 'mode': 'edit_worktree', 'resume_session': '-sid'})
        self.assertEqual(dash_init[-2:], ['--', '--dangerously-bypass-approvals-and-sandbox'])
        self.assertEqual(dash_resume[-3:], ['--', '-sid', '-m foo'])
        self.assertEqual(adapter.diagnose()['model'], 'test-model')
        for bad in ('', '  ', '-m', '--dangerously-bypass-approvals-and-sandbox', 'gpt 6.2', 'gpt\n6', 123):
            with self.subTest(bad=bad), self.assertRaises(HubError) as caught:
                Codex('codex.exe', model=bad)
            self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

    def test_codex_reasoning_effort_option_and_example_config(self):
        from agent_hub.config import DEFAULT_CODEX_MODEL, adapters as load_adapters
        adapter = Codex('codex.exe', model='test-model', reasoning_effort='medium')
        for task in ({'prompt': 'hi', 'mode': 'read_only'},
                     {'prompt': 'hi', 'mode': 'edit_worktree', 'resume_session': 'sid'}):
            argv = adapter.command(task)
            self.assertIn('model_reasoning_effort="medium"', argv)
        self.assertEqual(adapter.diagnose()['reasoning_effort'], 'medium')
        self.assertNotIn('reasoning_effort', Codex('codex.exe').diagnose())
        for bad in ('', '  ', '-c', 'medium high', 'medium\n', 123):
            with self.subTest(bad=bad), self.assertRaises(HubError) as caught:
                Codex('codex.exe', reasoning_effort=bad)
            self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

        example = Path(__file__).resolve().parents[1] / 'config.example.json'
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'config.json').write_text(example.read_text(encoding='utf-8'), encoding='utf-8')
            configured = load_adapters(td)
        for name, model in [('codex', DEFAULT_CODEX_MODEL), ('codex_sol', 'gpt-6.2-sol')]:
            with self.subTest(name=name):
                self.assertEqual(configured[name].model, model)
                self.assertEqual(configured[name].reasoning_effort, 'medium')
                self.assertEqual(configured[name].sandbox_mode, 'workspace-write')
                self.assertIn('model_reasoning_effort="medium"',
                              configured[name].command({'prompt': 'hi', 'mode': 'read_only'}))

    def test_codex_sandbox_mode_option_validation_and_config(self):
        from agent_hub.config import adapters as load_adapters
        default = Codex('codex.exe')
        self.assertEqual(default.sandbox_mode, 'workspace-write')
        self.assertEqual(default.readonly_sandbox, 'enabled')
        self.assertIn('sandbox_mode="workspace-write"',
                      default.command({'prompt': 'hi', 'mode': 'edit_worktree'}))
        self.assertIn('sandbox_mode="read-only"',
                      default.command({'prompt': 'hi', 'mode': 'read_only'}))

        full = Codex('codex.exe', sandbox_mode='danger-full-access')
        self.assertEqual(full.sandbox_mode, 'danger-full-access')
        self.assertEqual(full.readonly_sandbox, 'enabled')
        edit_args = full.command({'prompt': 'hi', 'mode': 'edit_worktree'})
        ro_args = full.command({'prompt': 'hi', 'mode': 'read_only'})
        self.assertIn('sandbox_mode="danger-full-access"', edit_args)
        self.assertIn('sandbox_mode="read-only"', ro_args)
        self.assertNotIn('sandbox_mode="danger-full-access"', ro_args)
        self.assertEqual(ro_args[-1], 'hi')

        for bad in ('', 'read-only', 'off', 'disabled', None, 123, True):
            with self.subTest(bad=bad), self.assertRaises(HubError) as caught:
                Codex('codex.exe', sandbox_mode=bad)
            self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / 'config.json'
            cfg.write_text(json.dumps({'agents': {
                'codex': {'executable': 'codex'},
                'codex_full': {'kind': 'codex', 'executable': 'codex', 'sandbox_mode': 'danger-full-access'},
                'grok_build': {'executable': 'cursor-agent'},
                'antigravity': {'executable': 'agy'},
            }}), encoding='utf-8')
            loaded = load_adapters(td)
            self.assertEqual(loaded['codex'].sandbox_mode, 'workspace-write')
            self.assertEqual(loaded['codex'].readonly_sandbox, 'enabled')
            self.assertEqual(loaded['codex_full'].sandbox_mode, 'danger-full-access')
            self.assertEqual(loaded['codex_full'].readonly_sandbox, 'enabled')
            self.assertEqual(loaded['grok_build'].sandbox, 'enabled')
            self.assertEqual(loaded['antigravity'].os_sandbox, 'seatbelt')

            for bad_agents in (
                {'codex': {'executable': 'codex', 'sandbox_mode': 'invalid'}},
                {'codex': {'executable': 'codex', 'sandbox_mode': None}},
                {'codex_bad': {'kind': 'codex', 'executable': 'codex', 'sandbox_mode': 'read-only'}},
            ):
                cfg.write_text(json.dumps({'agents': bad_agents}), encoding='utf-8')
                with self.subTest(bad_agents=bad_agents), self.assertRaises(HubError) as caught:
                    load_adapters(td)
                self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

    def test_codex_readonly_sandbox_opt_in(self):
        from agent_hub.adapters.codex import _READONLY_PROMPT_CONSTRAINT
        from agent_hub.config import adapters as load_adapters

        open_ro = Codex('codex.exe', sandbox_mode='danger-full-access', readonly_sandbox='disabled')
        self.assertEqual(open_ro.readonly_sandbox, 'disabled')
        ro_args = open_ro.command({'prompt': 'review me', 'mode': 'read_only'})
        resume_args = open_ro.command({
            'prompt': 'review me', 'mode': 'read_only', 'resume_session': 'sid'})
        edit_args = open_ro.command({'prompt': 'edit me', 'mode': 'edit_worktree'})
        self.assertIn('sandbox_mode="danger-full-access"', ro_args)
        self.assertNotIn('sandbox_mode="read-only"', ro_args)
        self.assertTrue(ro_args[-1].startswith(_READONLY_PROMPT_CONSTRAINT))
        self.assertIn('review me', ro_args[-1])
        self.assertEqual(resume_args[-2:], ['sid', ro_args[-1]])
        self.assertIn('sandbox_mode="danger-full-access"', edit_args)
        self.assertEqual(edit_args[-1], 'edit me')

        policy = open_ro.permission_policy('read_only')
        self.assertFalse(policy['enforced'])
        self.assertEqual(policy['enforced_by'], 'none')
        self.assertTrue(policy['allows_write'])
        self.assertFalse(policy['os_sandbox'])
        self.assertEqual(policy['workspace'], 'original')
        self.assertIn('提示词', policy['scope_note'])

        # 默认 enabled：danger-full-access 下 read_only 仍硬编码 Codex read-only 沙箱。
        kept = Codex('codex.exe', sandbox_mode='danger-full-access', readonly_sandbox='enabled')
        kept_args = kept.command({'prompt': 'hi', 'mode': 'read_only'})
        self.assertIn('sandbox_mode="read-only"', kept_args)
        self.assertEqual(kept_args[-1], 'hi')
        kept_policy = kept.permission_policy('read_only')
        self.assertTrue(kept_policy['enforced'])
        self.assertTrue(kept_policy['os_sandbox'])
        self.assertFalse(kept_policy['allows_write'])

        for bad in ('', 'off', 'read-only', None, 123, True):
            with self.subTest(bad=bad), self.assertRaises(HubError) as caught:
                Codex('codex.exe', sandbox_mode='danger-full-access', readonly_sandbox=bad)
            self.assertEqual(caught.exception.code, 'INVALID_CONFIG')
        with self.assertRaises(HubError) as caught:
            Codex('codex.exe', sandbox_mode='workspace-write', readonly_sandbox='disabled')
        self.assertEqual(caught.exception.code, 'INVALID_CONFIG')
        self.assertIn('danger-full-access', str(caught.exception))

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / 'config.json'
            cfg.write_text(json.dumps({'agents': {
                'codex': {
                    'executable': 'codex',
                    'sandbox_mode': 'danger-full-access',
                    'readonly_sandbox': 'disabled',
                },
                'codex_sol': {
                    'kind': 'codex',
                    'executable': 'codex',
                    'sandbox_mode': 'danger-full-access',
                    'readonly_sandbox': 'disabled',
                },
                'codex_ws': {
                    'kind': 'codex',
                    'executable': 'codex',
                    'sandbox_mode': 'workspace-write',
                    'readonly_sandbox': 'enabled',
                },
            }}), encoding='utf-8')
            loaded = load_adapters(td)
            self.assertEqual(loaded['codex'].readonly_sandbox, 'disabled')
            self.assertEqual(loaded['codex_sol'].readonly_sandbox, 'disabled')
            self.assertEqual(loaded['codex_ws'].readonly_sandbox, 'enabled')
            for name in ('codex', 'codex_sol'):
                argv = loaded[name].command({'prompt': 'x', 'mode': 'read_only'})
                self.assertIn('sandbox_mode="danger-full-access"', argv)
                self.assertTrue(argv[-1].startswith(_READONLY_PROMPT_CONSTRAINT))
            self.assertIn('sandbox_mode="read-only"',
                          loaded['codex_ws'].command({'prompt': 'x', 'mode': 'read_only'}))

            for bad_agents in (
                {'codex': {'executable': 'codex', 'sandbox_mode': 'workspace-write',
                           'readonly_sandbox': 'disabled'}},
                {'codex': {'executable': 'codex', 'sandbox_mode': 'danger-full-access',
                           'readonly_sandbox': 'off'}},
                {'codex_bad': {'kind': 'codex', 'executable': 'codex',
                               'sandbox_mode': 'danger-full-access', 'readonly_sandbox': None}},
            ):
                cfg.write_text(json.dumps({'agents': bad_agents}), encoding='utf-8')
                with self.subTest(bad_agents=bad_agents), self.assertRaises(HubError) as caught:
                    load_adapters(td)
                self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

    def test_misplaced_sandbox_keys_are_rejected_with_owner_hint(self):
        from agent_hub.config import adapters as load_adapters
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / 'config.json'
            cases = [
                ({'sandbox_mode': 'danger-full-access', 'agents': {'codex': {'executable': 'codex'}}},
                 'sandbox_mode', 'codex'),
                ({'sandbox': 'disabled', 'agents': {'grok_build': {'executable': 'cursor-agent'}}},
                 'sandbox', 'grok_build'),
                ({'os_sandbox': 'off', 'agents': {'antigravity': {'executable': 'agy'}}},
                 'os_sandbox', 'antigravity'),
                ({'agents': {'grok_build': {'executable': 'cursor-agent', 'sandbox_mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'agents': {'cursor_claude': {'kind': 'grok_build', 'executable': 'cursor-agent',
                                               'sandbox_mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'agents': {'codex': {'executable': 'codex', 'sandbox': 'disabled'}}},
                 'sandbox', 'grok_build'),
                ({'agents': {'codex_full': {'kind': 'codex', 'executable': 'codex', 'sandbox': 'disabled'}}},
                 'sandbox', 'grok_build'),
                ({'agents': {'cmd_tool': {'kind': 'command', 'args': ['-c', 'print(1)'], 'sandbox': 'disabled'}}},
                 'sandbox', 'grok_build'),
                ({'agents': {'cmd_tool': {'kind': 'command', 'args': ['-c', 'print(1)'],
                                          'sandbox_mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'agents': {'plug_tool': {'kind': 'plugin', 'plugin': 'echo', 'sandbox': 'disabled'}}},
                 'sandbox', 'grok_build'),
                ({'agents': {'plug_tool': {'kind': 'plugin', 'plugin': 'echo',
                                           'sandbox_mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'agents': {'claude': {'executable': 'claude', 'sandbox_mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'readonly_sandbox': 'disabled', 'agents': {'codex': {'executable': 'codex'}}},
                 'readonly_sandbox', 'codex'),
                ({'agents': {'grok_build': {'executable': 'cursor-agent', 'readonly_sandbox': 'disabled'}}},
                 'readonly_sandbox', 'codex'),
                ({'agents': {'antigravity': {'executable': 'agy', 'readonly_sandbox': 'enabled'}}},
                 'readonly_sandbox', 'codex'),
            ]
            for payload, key, owner in cases:
                cfg.write_text(json.dumps(payload), encoding='utf-8')
                with self.subTest(payload=payload), self.assertRaises(HubError) as caught:
                    load_adapters(td)
                self.assertEqual(caught.exception.code, 'INVALID_CONFIG')
                self.assertIn(key, str(caught.exception))
                self.assertIn(owner, str(caught.exception))

            # 正确位置的沙箱键照常通过。
            cfg.write_text(json.dumps({'agents': {
                'codex': {'executable': 'codex', 'sandbox_mode': 'danger-full-access',
                          'readonly_sandbox': 'disabled'},
                'codex_ws': {'kind': 'codex', 'executable': 'codex', 'sandbox_mode': 'workspace-write'},
                'grok_build': {'executable': 'cursor-agent', 'sandbox': 'disabled'},
                'cursor_claude': {'kind': 'grok_build', 'executable': 'cursor-agent', 'sandbox': 'enabled'},
                'antigravity': {'executable': 'agy', 'os_sandbox': 'off'},
            }}), encoding='utf-8')
            loaded = load_adapters(td)
            self.assertEqual(loaded['codex'].sandbox_mode, 'danger-full-access')
            self.assertEqual(loaded['codex'].readonly_sandbox, 'disabled')
            self.assertEqual(loaded['codex_ws'].sandbox_mode, 'workspace-write')
            self.assertEqual(loaded['codex_ws'].readonly_sandbox, 'enabled')
            self.assertEqual(loaded['grok_build'].sandbox, 'disabled')
            self.assertEqual(loaded['cursor_claude'].sandbox, 'enabled')
            self.assertEqual(loaded['antigravity'].os_sandbox, 'off')

    def test_sandbox_key_case_variants_and_disabled_instances(self):
        from agent_hub.config import adapters as load_adapters
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / 'config.json'
            case_variants = [
                ({'Sandbox_Mode': 'danger-full-access', 'agents': {'codex': {'executable': 'codex'}}},
                 'sandbox_mode', 'codex'),
                ({'SANDBOX': 'disabled', 'agents': {'grok_build': {'executable': 'cursor-agent'}}},
                 'sandbox', 'grok_build'),
                ({'Os_Sandbox': 'off', 'agents': {'antigravity': {'executable': 'agy'}}},
                 'os_sandbox', 'antigravity'),
                ({'agents': {'codex': {'executable': 'codex', 'Sandbox_Mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'agents': {'codex': {'executable': 'codex', 'Readonly_Sandbox': 'disabled'}}},
                 'readonly_sandbox', 'codex'),
                ({'agents': {'grok_build': {'executable': 'cursor-agent', 'SANDBOX': 'disabled'}}},
                 'sandbox', 'grok_build'),
                ({'agents': {'antigravity': {'executable': 'agy', 'Os_Sandbox': 'off'}}},
                 'os_sandbox', 'antigravity'),
                ({'agents': {'claude': {'executable': 'claude', 'enabled': False,
                                        'sandbox_mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'agents': {'codex': {'executable': 'codex', 'enabled': False,
                                       'Sandbox_Mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'agents': {'codex_sol': {'kind': 'codex', 'executable': 'codex', 'enabled': False,
                                           'sandbox': 'disabled'}}},
                 'sandbox', 'grok_build'),
            ]
            for payload, canonical, owner in case_variants:
                cfg.write_text(json.dumps(payload), encoding='utf-8')
                with self.subTest(payload=payload), self.assertRaises(HubError) as caught:
                    load_adapters(td)
                self.assertEqual(caught.exception.code, 'INVALID_CONFIG')
                self.assertIn(canonical, str(caught.exception))
                self.assertIn(owner, str(caught.exception))

            # 正常停用实例（无沙箱键，或含合法归属的小写沙箱键）仍可加载且不实例化。
            cfg.write_text(json.dumps({'agents': {
                'claude': {'executable': 'claude', 'enabled': False},
                'codex_sol': {'kind': 'codex', 'executable': 'codex', 'enabled': False,
                              'sandbox_mode': 'danger-full-access'},
                'cursor_claude': {'kind': 'grok_build', 'executable': 'cursor-agent', 'enabled': False,
                                  'sandbox': 'enabled'},
            }}), encoding='utf-8')
            self.assertEqual(load_adapters(td), {})

    def test_claude_tools_and_parse(self):
        with tempfile.TemporaryDirectory() as td:
            adapter = Claude('claude.exe')
            read = adapter.command(dict(prompt='hi', mode='read_only', log_dir=td))
            edit = adapter.command(dict(prompt='hi', mode='edit_worktree', log_dir=td))
            self.assertIn('--tools=Read,Glob,Grep', read)
            text = adapter.command(dict(prompt='hi', mode='text_only', log_dir=td))
            self.assertIn('--tools=', text)
            self.assertNotIn('--allowedTools=Read,Glob,Grep,Edit,Write', read)
            self.assertIn('--tools=Read,Glob,Grep,Edit,Write', edit)
            self.assertIn('--strict-mcp-config', edit)
            result = adapter.parse('{"type":"result","result":"done","session_id":"sid","is_error":false}')
            self.assertEqual(result['session_id'], 'sid')
    def test_muse_requires_marker_and_new_sequence(self):
        marker = '[HUB:123]'
        events = [{'seq': 1, 'role': 'assistant', 'text': marker+' old'},
                  {'seq': 3, 'role': 'assistant', 'text': 'accepted'},
                  {'seq': 4, 'role': 'assistant', 'text': marker+'\n真实结果'}]
        reply = Muse.find_reply(events, 1, marker)
        self.assertEqual(reply['seq'], 4)
        self.assertIsNone(Muse.find_reply(events[:2], 1, marker))
    def test_muse_link_presentation_is_part_of_answer(self):
        reply = {'seq': 10, 'role':'assistant','text':'[HUB:x] answer'}
        rows = [reply, {'seq':11,'event_name':'delta.presentation','role':'assistant',
                'text':'official link', 'raw':{'payload':{'kind':'external_link',
                'data':{'url':'https://www.sqlite.org/lang_transaction.html'}}}}]
        answer, links = Muse.answer_with_links(rows, reply)
        self.assertIn('https://www.sqlite.org/lang_transaction.html', answer)
        self.assertEqual(len(links), 1)
    def test_muse_completed_reply_can_reference_another_message(self):
        marker = '[HUB:123]'
        reply = {'seq': 6216, 'role': 'assistant',
                 'reply_to_message_id': '0921333e-8294-6620-8a4b-9451a41a2e1f',
                 'text': 'research complete\n' + marker,
                 'raw': {'payload': {'status': 'completed', 'display_text_ready': True}}}
        self.assertEqual(Muse.find_reply([reply], 6186, marker), reply)
        for changes in ({'seq': 6186}, {'role': 'user'}, {'text': '[HUB:other]'},
                        {'raw': {'payload': {'status': 'running', 'display_text_ready': True}}},
                        {'raw': {'payload': {'status': 'completed', 'display_text_ready': False}}}):
            with self.subTest(changes=changes):
                self.assertIsNone(Muse.find_reply([dict(reply, **changes)], 6186, marker))
    def test_muse_unwrap_preserves_uncertain_delivery(self):
        import builtins
        # Built in since 3.11; on 3.10 anyio already depends on the backport.
        ExceptionGroup = getattr(builtins, 'ExceptionGroup', None) or __import__('exceptiongroup').ExceptionGroup
        wrapped = ExceptionGroup('outer', [ExceptionGroup('inner', [HubError('DELIVERY_UNKNOWN', 'unknown')])])
        self.assertEqual(Muse.unwrap(wrapped).code, 'DELIVERY_UNKNOWN')

    def test_muse_inline_links_are_returned_without_duplicates(self):
        reply = {'seq': 10, 'text': '官方 [事务](https://www.sqlite.org/lang_transaction.html)。'}
        rows = [reply, {'seq': 11, 'event_name': 'delta.presentation',
                'raw': {'payload': {'kind': 'external_link',
                'data': {'url': 'https://www.sqlite.org/lang_transaction.html'}}}}]
        answer, links = Muse.answer_with_links([reply], reply)
        self.assertEqual(links, ['https://www.sqlite.org/lang_transaction.html'])
        answer, links = Muse.answer_with_links(rows, reply)
        self.assertEqual(len(links), 1)
        self.assertEqual(answer.count(links[0]), 1)
    def test_muse_disconnect_after_send_is_remote_unknown(self):
        events = []
        class Session:
            sent = False
            async def initialize(self): pass
            async def call_tool(self, name, args, **kw):
                if name == 'muse_raw': payload = {'result': {'session_id': 'sid'}}
                elif name == 'muse_send': self.sent=True; payload = {'ok': True, 'sent': True}
                elif self.sent: raise OSError('synthetic disconnected')
                else: payload = []
                return SimpleNamespace(isError=False, structuredContent={'result': payload})
        @asynccontextmanager
        async def transport(*args): yield (None, None)
        @asynccontextmanager
        async def session(*args): yield Session()
        with patch('mcp.client.stdio.stdio_client', transport), patch('mcp.ClientSession', session):
            with self.assertRaises(HubError) as error:
                asyncio.run(Muse('unused').execute(dict(id='123', prompt='hello', deadline=time.time()+10),
                                   threading.Event(), lambda *args: events.append(args)))
        self.assertEqual(error.exception.code, 'REMOTE_STATE_UNKNOWN')
        self.assertIn('session', [e[0] for e in events])
        self.assertIn('accepted', [e[0] for e in events])

if __name__ == '__main__': unittest.main()
