import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from agent_hub.adapters.codex import Codex
from agent_hub.adapters.claude import Claude
from agent_hub.adapters.muse import Muse
from agent_hub.models import HubError


class AdapterTests(unittest.TestCase):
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
        repo_root = str(Path(__file__).resolve().parents[1])
        adapter = Codex('codex.exe', model='test-model')
        init_args = adapter.command({'prompt': 'hi', 'mode': 'read_only'})
        resume_args = adapter.command({'prompt': 'hi', 'mode': 'edit_worktree',
                                       'resume_session': 'sid', 'workspace': repo_root})
        for argv in (init_args, resume_args):
            idx = argv.index('-m')
            self.assertEqual(argv[idx + 1], 'test-model')
            self.assertIn('--', argv)
        self.assertEqual(init_args[-2:], ['--', 'hi'])
        self.assertEqual(resume_args[-3:], ['--', 'sid', 'hi'])
        dash_init = adapter.command({'prompt': '--dangerously-bypass-approvals-and-sandbox', 'mode': 'read_only'})
        dash_resume = adapter.command({'prompt': '-m foo', 'mode': 'edit_worktree',
                                       'resume_session': '-sid', 'workspace': repo_root})
        self.assertEqual(dash_init[-2:], ['--', '--dangerously-bypass-approvals-and-sandbox'])
        self.assertEqual(dash_resume[-3:], ['--', '-sid', '-m foo'])
        self.assertEqual(adapter.diagnose()['model'], 'test-model')
        for bad in ('', '  ', '-m', '--dangerously-bypass-approvals-and-sandbox', 'gpt 6.2', 'gpt\n6', 123):
            with self.subTest(bad=bad), self.assertRaises(HubError) as caught:
                Codex('codex.exe', model=bad)
            self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

    def test_retired_executor_config_has_clear_error_and_disabled_entry_is_ignored(self):
        from agent_hub.config import adapters
        for name in ('cursor_cli', 'grok_build', 'grokbot'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'config.json').write_text(json.dumps({'agents': {name: {'enabled': True}}}), encoding='utf-8')
                with self.assertRaises(HubError) as caught:
                    adapters(root)
                self.assertEqual(caught.exception.code, 'INVALID_CONFIG')
                self.assertIn('已停用', str(caught.exception))
                (root / 'config.json').write_text(json.dumps({'agents': {name: {'enabled': False}}}), encoding='utf-8')
                self.assertNotIn(name, adapters(root))

    def test_ref_integrity_controller_prefixes_config(self):
        from agent_hub.config import ref_integrity_options
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(ref_integrity_options(root)['controller_ref_prefixes'], ('review/', 'stage/'))
            (root / 'config.json').write_text(json.dumps({'ref_integrity': {'controller_ref_prefixes': ['ops/snap/']}}), encoding='utf-8')
            self.assertEqual(ref_integrity_options(root)['controller_ref_prefixes'], ('ops/snap/',))
            bad_sections = [
                {'controller_ref_prefixes': ['review']},      # must end with /
                {'controller_ref_prefixes': ['hub/']},        # Hub task namespace is never ignorable
                {'controller_ref_prefixes': ['bad name/']},
                {'controller_ref_prefixes': ['']},
                {'controller_ref_prefixes': 'review/'},       # not a list
                {'controller_ref_prefixes': [1]},
                {'controller_ref_prefixes': [], 'extra': 1},  # unknown key
            ]
            for section in bad_sections:
                with self.subTest(section=section):
                    (root / 'config.json').write_text(json.dumps({'ref_integrity': section}), encoding='utf-8')
                    with self.assertRaises(HubError) as caught:
                        ref_integrity_options(root)
                    self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

    def test_codex_reasoning_effort_option_and_example_config(self):
        from agent_hub.config import DEFAULT_CODEX_MODEL, adapters as load_adapters
        repo_root = str(Path(__file__).resolve().parents[1])
        adapter = Codex('codex.exe', model='test-model', reasoning_effort='medium')
        for task in ({'prompt': 'hi', 'mode': 'read_only'},
                     {'prompt': 'hi', 'mode': 'edit_worktree', 'resume_session': 'sid', 'workspace': repo_root}):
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
        repo_root = str(Path(__file__).resolve().parents[1])
        default = Codex('codex.exe')
        self.assertEqual(default.sandbox_mode, 'workspace-write')
        self.assertEqual(default.readonly_sandbox, 'enabled')
        self.assertIn('sandbox_mode="workspace-write"',
                      default.command({'prompt': 'hi', 'mode': 'edit_worktree', 'workspace': repo_root}))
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
                'antigravity': {'executable': 'agy'},
            }}), encoding='utf-8')
            loaded = load_adapters(td)
            self.assertEqual(loaded['codex'].sandbox_mode, 'workspace-write')
            self.assertEqual(loaded['codex'].readonly_sandbox, 'enabled')
            self.assertEqual(loaded['codex_full'].sandbox_mode, 'danger-full-access')
            self.assertEqual(loaded['codex_full'].readonly_sandbox, 'enabled')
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
                ({'os_sandbox': 'off', 'agents': {'antigravity': {'executable': 'agy'}}},
                 'os_sandbox', 'antigravity'),
                ({'agents': {'codex': {'executable': 'codex', 'os_sandbox': 'off'}}},
                 'os_sandbox', 'antigravity'),
                ({'agents': {'codex_full': {'kind': 'codex', 'executable': 'codex', 'os_sandbox': 'off'}}},
                 'os_sandbox', 'antigravity'),
                ({'agents': {'cmd_tool': {'kind': 'command', 'args': ['-c', 'print(1)'], 'os_sandbox': 'off'}}},
                 'os_sandbox', 'antigravity'),
                ({'agents': {'cmd_tool': {'kind': 'command', 'args': ['-c', 'print(1)'],
                                          'sandbox_mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'agents': {'plug_tool': {'kind': 'plugin', 'plugin': 'echo', 'os_sandbox': 'off'}}},
                 'os_sandbox', 'antigravity'),
                ({'agents': {'plug_tool': {'kind': 'plugin', 'plugin': 'echo',
                                           'sandbox_mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'agents': {'claude': {'executable': 'claude', 'sandbox_mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'readonly_sandbox': 'disabled', 'agents': {'codex': {'executable': 'codex'}}},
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
                'antigravity': {'executable': 'agy', 'os_sandbox': 'off'},
            }}), encoding='utf-8')
            loaded = load_adapters(td)
            self.assertEqual(loaded['codex'].sandbox_mode, 'danger-full-access')
            self.assertEqual(loaded['codex'].readonly_sandbox, 'disabled')
            self.assertEqual(loaded['codex_ws'].sandbox_mode, 'workspace-write')
            self.assertEqual(loaded['codex_ws'].readonly_sandbox, 'enabled')
            self.assertEqual(loaded['antigravity'].os_sandbox, 'off')

    def test_sandbox_key_case_variants_and_disabled_instances(self):
        from agent_hub.config import adapters as load_adapters
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / 'config.json'
            case_variants = [
                ({'Sandbox_Mode': 'danger-full-access', 'agents': {'codex': {'executable': 'codex'}}},
                 'sandbox_mode', 'codex'),
                ({'Os_Sandbox': 'off', 'agents': {'antigravity': {'executable': 'agy'}}},
                 'os_sandbox', 'antigravity'),
                ({'agents': {'codex': {'executable': 'codex', 'Sandbox_Mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'agents': {'codex': {'executable': 'codex', 'Readonly_Sandbox': 'disabled'}}},
                 'readonly_sandbox', 'codex'),
                ({'agents': {'antigravity': {'executable': 'agy', 'Os_Sandbox': 'off'}}},
                 'os_sandbox', 'antigravity'),
                ({'agents': {'claude': {'executable': 'claude', 'enabled': False,
                                        'sandbox_mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'agents': {'codex': {'executable': 'codex', 'enabled': False,
                                       'Sandbox_Mode': 'danger-full-access'}}},
                 'sandbox_mode', 'codex'),
                ({'agents': {'codex_sol': {'kind': 'codex', 'executable': 'codex', 'enabled': False,
                                           'os_sandbox': 'off'}}},
                 'os_sandbox', 'antigravity'),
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
                'antigravity_claude': {'kind': 'antigravity', 'executable': 'agy', 'enabled': False,
                                       'os_sandbox': 'off'},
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

    def test_codex_failure_detail_from_stdout_and_fallback(self):
        adapter = Codex('codex.exe')
        real_stdout = '\n'.join([
            json.dumps({'type': 'error', 'message': 'You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro) or try again at 4:32 AM.'}),
            json.dumps({'type': 'turn.failed', 'error': {'message': 'You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro) or try again at 4:32 AM.'}}),
        ])
        real_stderr = 'Reading additional input from stdin. Close stdin to start the turn.'
        logs = {'stdout': 'out.log', 'stderr': 'err.log'}
        with tempfile.TemporaryDirectory() as td:
            task = {'workspace': td, 'deadline': None, 'log_dir': td, 'prompt': 'hi', 'mode': 'read_only'}

            with mock.patch('agent_hub.adapters.base.executable_available', return_value=True), \
                 mock.patch('agent_hub.adapters.base.run_process', return_value=(1, real_stdout, real_stderr, logs)):
                with self.assertRaises(HubError) as caught:
                    adapter.run(task, cancel=None, event=lambda *_: None)
            self.assertEqual(caught.exception.code, 'CLI_FAILED')
            self.assertIn('usage limit', str(caught.exception))
            self.assertNotIn('Reading additional input', str(caught.exception))
            self.assertEqual(caught.exception.details['exit_code'], 1)
            self.assertEqual(caught.exception.details['artifacts']['logs'], logs)

            # stdout 无 error 事件时退回 stderr 末尾
            no_err_stdout = '\n'.join([json.dumps({'type': 'thread.started', 'thread_id': 't1'}), 'plain text'])
            with mock.patch('agent_hub.adapters.base.executable_available', return_value=True), \
                 mock.patch('agent_hub.adapters.base.run_process', return_value=(2, no_err_stdout, 'x' * 1200 + 'TAIL', logs)):
                with self.assertRaises(HubError) as caught:
                    adapter.run(task, cancel=None, event=lambda *_: None)
            self.assertEqual(caught.exception.code, 'CLI_FAILED')
            self.assertTrue(str(caught.exception).endswith('TAIL'))
            self.assertEqual(len(str(caught.exception).split(': ', 1)[1]), 1000)

        # 优先级（最后一条 turn.failed > 最后一条 error）与异常行容错、截断
        mixed_stdout = '\n'.join([
            'not json',
            '{bad json',
            '123',
            '["list"]',
            json.dumps({'type': 'error', 'message': 'first error'}),
            json.dumps({'type': 'error', 'message': 999}),
            json.dumps({'type': 'turn.failed', 'error': 'not a dict'}),
            json.dumps({'type': 'turn.failed', 'error': {'message': 'first fail'}}),
            json.dumps({'type': 'error', 'message': 'second error'}),
            json.dumps({'type': 'turn.failed', 'error': {'message': 'last fail ' + 'a' * 1050}}),
        ])
        detail = adapter.failure_detail(mixed_stdout, 'stderr fallback')
        self.assertTrue(detail.startswith('last fail '))
        self.assertEqual(len(detail), 1000)

        error_only_stdout = '\n'.join([
            json.dumps({'type': 'error', 'message': 'e1'}),
            json.dumps({'type': 'error', 'message': 'e2'}),
            json.dumps({'type': 'turn.failed'}),
        ])
        self.assertEqual(adapter.failure_detail(error_only_stdout, 'stderr fallback'), 'e2')

    def test_codex_parse_turn_failed_message(self):
        adapter = Codex('codex.exe')
        with self.assertRaises(HubError) as caught:
            adapter.parse(json.dumps({'type': 'turn.failed', 'error': {'message': 'usage limit reached'}}))
        self.assertEqual(caught.exception.code, 'CLI_FAILED')
        self.assertIn('usage limit reached', str(caught.exception))

        with self.assertRaises(HubError) as caught_empty:
            adapter.parse(json.dumps({'type': 'turn.failed'}))
        self.assertEqual(caught_empty.exception.code, 'CLI_FAILED')
        self.assertEqual(str(caught_empty.exception), 'Codex turn.failed')

    def test_other_adapter_rc_nonzero_keeps_stderr_behavior(self):
        claude = Claude('claude.exe')
        stdout = json.dumps({'type': 'turn.failed', 'error': {'message': 'should be ignored by Claude'}})
        stderr = 'claude stderr reason'
        logs = {'stdout': 'out.log', 'stderr': 'err.log'}
        with tempfile.TemporaryDirectory() as td:
            task = {'workspace': td, 'deadline': None, 'log_dir': td, 'prompt': 'hi', 'mode': 'read_only'}
            with mock.patch('agent_hub.adapters.base.executable_available', return_value=True), \
                 mock.patch('agent_hub.adapters.base.run_process', return_value=(1, stdout, stderr, logs)):
                with self.assertRaises(HubError) as caught:
                    claude.run(task, cancel=None, event=lambda *_: None)
        self.assertEqual(caught.exception.code, 'CLI_FAILED')
        self.assertEqual(str(caught.exception), '执行器退出码 1: claude stderr reason')

if __name__ == '__main__': unittest.main()
