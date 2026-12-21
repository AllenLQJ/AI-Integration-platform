import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_hub.adapters.codex import Codex
from agent_hub.config import adapters as load_adapters
from agent_hub.models import HubError


def _git(*args, cwd):
    return subprocess.run(
        ['git', *args], cwd=str(cwd), check=True, capture_output=True, text=True
    ).stdout.strip()


def _make_git_worktree(root):
    root_real = Path(os.path.realpath(str(root)))
    main_repo = root_real / 'main_repo'
    wt = root_real / 'wt'
    main_repo.mkdir()
    _git('init', '-b', 'main', cwd=main_repo)
    _git('config', 'user.email', 'test@example.com', cwd=main_repo)
    _git('config', 'user.name', 'Test User', cwd=main_repo)
    (main_repo / 'README.md').write_text('hello\n', encoding='utf-8')
    _git('add', 'README.md', cwd=main_repo)
    _git('commit', '-m', 'init', cwd=main_repo)
    _git('worktree', 'add', '-b', 'hub/test-task', str(wt), 'main', cwd=main_repo)
    common = os.path.realpath(str(main_repo / '.git'))
    gitdir = os.path.realpath(str(main_repo / '.git' / 'worktrees' / 'wt'))
    return main_repo, wt, common, gitdir


def _extract_c_overrides(argv):
    overrides = {}
    i = 0
    while i < len(argv):
        if argv[i] == '-c' and i + 1 < len(argv):
            key, _, val = argv[i + 1].partition('=')
            overrides[key] = val
            i += 2
        else:
            i += 1
    return overrides


def _make_fake_codex(directory):
    """Create an executable script that records its argv to a file and emits valid Codex JSONL."""
    args_file = Path(directory) / 'captured_argv.json'
    if os.name == 'nt':
        script = Path(directory) / 'fake_codex.py'
        script.write_text(
            'import json, pathlib, sys\n'
            f'pathlib.Path({str(args_file)!r}).write_text(json.dumps(sys.argv), encoding="utf-8")\n'
            'print(json.dumps({"type": "thread.started", "thread_id": "sid-fake"}))\n'
            'print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}))\n'
            'print(json.dumps({"type": "turn.completed"}))\n',
            encoding='utf-8',
        )
        bat = Path(directory) / 'fake_codex.cmd'
        bat.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding='utf-8')
        return bat, args_file
    exe = Path(directory) / 'fake_codex'
    exe.write_text(
        f'#!{sys.executable}\n'
        'import json, pathlib, sys\n'
        f'pathlib.Path({str(args_file)!r}).write_text(json.dumps(sys.argv), encoding="utf-8")\n'
        'print(json.dumps({"type": "thread.started", "thread_id": "sid-fake"}))\n'
        'print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}))\n'
        'print(json.dumps({"type": "turn.completed"}))\n',
        encoding='utf-8',
    )
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe, args_file


class CodexSandboxTests(unittest.TestCase):
    def test_edit_worktree_workspace_write_cli_args_and_realpath(self):
        with tempfile.TemporaryDirectory() as td:
            _, wt, common, gitdir = _make_git_worktree(td)
            # Access worktree through a symlink to verify realpath normalization.
            wt_link = Path(td) / 'wt_link'
            wt_link.symlink_to(wt)

            adapter = Codex('codex')
            self.assertFalse(adapter.network_access)
            for extra in ({}, {'resume_session': 'sid-1'}):
                task = {'prompt': 'edit it', 'mode': 'edit_worktree', 'workspace': str(wt_link), **extra}
                argv = adapter.command(task)
                overrides = _extract_c_overrides(argv)
                self.assertEqual(overrides['sandbox_mode'], '"workspace-write"')
                self.assertEqual(overrides['sandbox_workspace_write.network_access'], 'false')
                self.assertNotIn('default_permissions', overrides)
                roots = json.loads(overrides['sandbox_workspace_write.writable_roots'])
                sys_tmp = os.path.realpath(tempfile.gettempdir())
                self.assertIn(common, roots)
                self.assertIn(gitdir, roots)
                self.assertIn(sys_tmp, roots)
                self.assertEqual(len(roots), len(set(roots)))
                for r in roots:
                    self.assertEqual(r, os.path.realpath(r))

    def test_network_access_opt_in_and_validation(self):
        with tempfile.TemporaryDirectory() as td:
            _, wt, _, _ = _make_git_worktree(td)
            net_on = Codex('codex', network_access=True)
            self.assertTrue(net_on.network_access)
            overrides = _extract_c_overrides(
                net_on.command({'prompt': 'x', 'mode': 'edit_worktree', 'workspace': str(wt)})
            )
            self.assertEqual(overrides['sandbox_workspace_write.network_access'], 'true')
            self.assertIn('network_access=true', net_on.permission_policy('edit_worktree')['scope_note'])
            self.assertTrue(net_on.diagnose()['network_access'])

        for bad in ('true', 'false', 1, 0, None, []):
            with self.subTest(bad=bad), self.assertRaises(HubError) as caught:
                Codex('codex', network_access=bad)
            self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

    def test_edit_worktree_fails_closed_when_git_common_dir_unavailable(self):
        adapter = Codex('codex')
        with tempfile.TemporaryDirectory() as td:
            plain_dir = Path(td) / 'not_a_repo'
            plain_dir.mkdir()
            missing_dir = Path(td) / 'does_not_exist'
            for bad_task in (
                {'prompt': 'x', 'mode': 'edit_worktree'},
                {'prompt': 'x', 'mode': 'edit_worktree', 'workspace': ''},
                {'prompt': 'x', 'mode': 'edit_worktree', 'workspace': str(missing_dir)},
                {'prompt': 'x', 'mode': 'edit_worktree', 'workspace': str(plain_dir)},
            ):
                with self.subTest(bad_task=bad_task), self.assertRaises(HubError) as caught:
                    adapter.command(bad_task)
                self.assertEqual(caught.exception.code, 'SANDBOX_UNAVAILABLE')

            _, wt, _, _ = _make_git_worktree(td)
            with mock.patch('agent_hub.adapters.codex.run_safe_git', side_effect=OSError('git missing')):
                with self.assertRaises(HubError) as caught:
                    adapter.command({'prompt': 'x', 'mode': 'edit_worktree', 'workspace': str(wt)})
                self.assertEqual(caught.exception.code, 'SANDBOX_UNAVAILABLE')

    def test_read_only_sandbox_profile_protects_cwd_and_allows_tmpdir(self):
        with tempfile.TemporaryDirectory() as td:
            _, wt, common, gitdir = _make_git_worktree(td)
            wt_real = os.path.realpath(str(wt))
            adapter = Codex('codex')
            for extra in ({}, {'resume_session': 'sid-ro'}):
                argv = adapter.command({'prompt': 'review', 'mode': 'read_only', 'workspace': str(wt), **extra})
                overrides = _extract_c_overrides(argv)
                self.assertEqual(overrides['sandbox_mode'], '"read-only"')
                self.assertEqual(overrides['default_permissions'], '"hub_readonly"')
                self.assertEqual(overrides['permissions.hub_readonly.network.enabled'], 'false')
                fs_raw = overrides['permissions.hub_readonly.filesystem']
                self.assertIn('":root"="read"', fs_raw)
                self.assertIn('":tmpdir"="write"', fs_raw)
                self.assertIn('":slash_tmp"="write"', fs_raw)
                self.assertIn(f'{json.dumps(wt_real)}="read"', fs_raw)
                self.assertIn(f'{json.dumps(common)}="read"', fs_raw)
                self.assertIn(f'{json.dumps(gitdir)}="read"', fs_raw)

            # Non-git directory is still allowed in read_only and keeps cwd read-only.
            plain = Path(td) / 'plain_dir'
            plain.mkdir()
            plain_real = os.path.realpath(str(plain))
            plain_overrides = _extract_c_overrides(
                adapter.command({'prompt': 'review', 'mode': 'read_only', 'workspace': str(plain)})
            )
            self.assertIn(f'{json.dumps(plain_real)}="read"',
                          plain_overrides['permissions.hub_readonly.filesystem'])

    def test_permission_policy_and_diagnose_truthful_reporting(self):
        adapter = Codex('codex')
        edit_policy = adapter.permission_policy('edit_worktree')
        self.assertEqual(edit_policy['enforced_by'], 'codex_sandbox')
        self.assertTrue(edit_policy['enforced'])
        self.assertTrue(edit_policy['allows_write'])
        self.assertTrue(edit_policy['os_sandbox'])
        self.assertEqual(edit_policy['workspace'], 'git_worktree')
        self.assertIn('git common dir', edit_policy['scope_note'])
        self.assertIn('网络默认关闭', edit_policy['scope_note'])
        self.assertIn('ref_integrity', edit_policy['scope_note'])

        ro_policy = adapter.permission_policy('read_only')
        self.assertEqual(ro_policy['enforced_by'], 'codex_sandbox')
        self.assertTrue(ro_policy['enforced'])
        self.assertFalse(ro_policy['allows_write'])
        self.assertTrue(ro_policy['os_sandbox'])
        self.assertEqual(ro_policy['workspace'], 'original')
        self.assertIn('只读模式下测试若需写 cwd 会失败', ro_policy['scope_note'])

        diag = adapter.diagnose()
        self.assertEqual(diag['sandbox_mode'], 'workspace-write')
        self.assertEqual(diag['readonly_sandbox'], 'enabled')
        self.assertFalse(diag['network_access'])
        self.assertEqual(diag['permissions']['read_only'], ro_policy)
        self.assertEqual(diag['permissions']['edit_worktree'], edit_policy)

    def test_fake_executable_run_captures_sandbox_argv(self):
        with tempfile.TemporaryDirectory() as td:
            _, wt, common, gitdir = _make_git_worktree(td)
            fake_exe, args_file = _make_fake_codex(td)
            log_dir = Path(td) / 'logs'
            adapter = Codex(str(fake_exe))

            # edit_worktree run
            edit_res = adapter.run(
                {'mode': 'edit_worktree', 'workspace': str(wt), 'prompt': 'do edit',
                 'deadline': time.time() + 30, 'log_dir': str(log_dir / 'edit')},
                cancel=threading.Event(),
                event=lambda *_: None,
            )
            self.assertEqual(edit_res['answer'], 'ok')
            edit_argv = json.loads(args_file.read_text(encoding='utf-8'))
            edit_overrides = _extract_c_overrides(edit_argv)
            self.assertEqual(edit_overrides['sandbox_mode'], '"workspace-write"')
            self.assertEqual(edit_overrides['sandbox_workspace_write.network_access'], 'false')
            roots = json.loads(edit_overrides['sandbox_workspace_write.writable_roots'])
            self.assertIn(common, roots)
            self.assertIn(gitdir, roots)

            # read_only run
            ro_res = adapter.run(
                {'mode': 'read_only', 'workspace': str(wt), 'prompt': 'do review',
                 'deadline': time.time() + 30, 'log_dir': str(log_dir / 'ro')},
                cancel=threading.Event(),
                event=lambda *_: None,
            )
            self.assertEqual(ro_res['answer'], 'ok')
            ro_argv = json.loads(args_file.read_text(encoding='utf-8'))
            ro_overrides = _extract_c_overrides(ro_argv)
            self.assertEqual(ro_overrides['sandbox_mode'], '"read-only"')
            self.assertEqual(ro_overrides['default_permissions'], '"hub_readonly"')
            self.assertEqual(ro_overrides['permissions.hub_readonly.network.enabled'], 'false')

    def test_config_network_access_parsing_and_cli_args(self):
        with tempfile.TemporaryDirectory() as td:
            _, wt, _, _ = _make_git_worktree(td)
            cfg_dir = Path(td) / 'hub_cfg'
            cfg_dir.mkdir()
            cfg = cfg_dir / 'config.json'

            cfg.write_text(json.dumps({'agents': {
                'codex': {'executable': 'codex'},
                'codex_false': {'kind': 'codex', 'executable': 'codex', 'network_access': False},
                'codex_true': {'kind': 'codex', 'executable': 'codex', 'network_access': True},
            }}), encoding='utf-8')
            loaded = load_adapters(cfg_dir)

            self.assertFalse(loaded['codex'].network_access)
            self.assertFalse(loaded['codex_false'].network_access)
            self.assertTrue(loaded['codex_true'].network_access)

            for name, expected_net in (('codex', 'false'), ('codex_false', 'false'), ('codex_true', 'true')):
                edit_ov = _extract_c_overrides(
                    loaded[name].command({'prompt': 'edit', 'mode': 'edit_worktree', 'workspace': str(wt)})
                )
                self.assertEqual(edit_ov['sandbox_mode'], '"workspace-write"')
                self.assertEqual(edit_ov['sandbox_workspace_write.network_access'], expected_net)

                ro_ov = _extract_c_overrides(
                    loaded[name].command({'prompt': 'review', 'mode': 'read_only', 'workspace': str(wt)})
                )
                self.assertEqual(ro_ov['sandbox_mode'], '"read-only"')
                self.assertEqual(ro_ov['default_permissions'], '"hub_readonly"')
                self.assertEqual(ro_ov['permissions.hub_readonly.network.enabled'], 'false')

            for bad in ('true', 'false', 1, 0, None, [], {}):
                cfg.write_text(json.dumps({'agents': {
                    'codex': {'executable': 'codex', 'network_access': bad},
                }}), encoding='utf-8')
                with self.subTest(bad=bad), self.assertRaises(HubError) as caught:
                    load_adapters(cfg_dir)
                self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

            for misplaced in (
                {'network_access': True, 'agents': {'codex': {'executable': 'codex'}}},
                {'agents': {'antigravity': {'executable': 'agy', 'network_access': True}}},
                {'agents': {'codex': {'executable': 'codex', 'Network_Access': True}}},
            ):
                cfg.write_text(json.dumps(misplaced), encoding='utf-8')
                with self.subTest(misplaced=misplaced), self.assertRaises(HubError) as caught:
                    load_adapters(cfg_dir)
                self.assertEqual(caught.exception.code, 'INVALID_CONFIG')
                self.assertIn('network_access', str(caught.exception))
                self.assertIn('codex', str(caught.exception))

    def test_config_sandbox_mode_and_readonly_sandbox_passthrough(self):
        with tempfile.TemporaryDirectory() as td:
            _, wt, _, _ = _make_git_worktree(td)
            cfg_dir = Path(td) / 'hub_cfg'
            cfg_dir.mkdir()
            cfg = cfg_dir / 'config.json'

            cfg.write_text(json.dumps({'agents': {
                'codex': {'executable': 'codex'},
                'codex_full_ro_on': {'kind': 'codex', 'executable': 'codex',
                                     'sandbox_mode': 'danger-full-access'},
                'codex_full_ro_off': {'kind': 'codex', 'executable': 'codex',
                                      'sandbox_mode': 'danger-full-access',
                                      'readonly_sandbox': 'disabled',
                                      'network_access': True},
            }}), encoding='utf-8')
            loaded = load_adapters(cfg_dir)

            self.assertEqual(loaded['codex'].sandbox_mode, 'workspace-write')
            self.assertEqual(loaded['codex'].readonly_sandbox, 'enabled')
            self.assertEqual(loaded['codex_full_ro_on'].sandbox_mode, 'danger-full-access')
            self.assertEqual(loaded['codex_full_ro_on'].readonly_sandbox, 'enabled')
            self.assertEqual(loaded['codex_full_ro_off'].sandbox_mode, 'danger-full-access')
            self.assertEqual(loaded['codex_full_ro_off'].readonly_sandbox, 'disabled')
            self.assertTrue(loaded['codex_full_ro_off'].network_access)

            # danger-full-access with default readonly_sandbox=enabled keeps read_only sandboxed.
            full_edit_ov = _extract_c_overrides(
                loaded['codex_full_ro_on'].command({'prompt': 'edit', 'mode': 'edit_worktree', 'workspace': str(wt)})
            )
            self.assertEqual(full_edit_ov['sandbox_mode'], '"danger-full-access"')
            self.assertNotIn('sandbox_workspace_write.writable_roots', full_edit_ov)
            full_ro_ov = _extract_c_overrides(
                loaded['codex_full_ro_on'].command({'prompt': 'review', 'mode': 'read_only', 'workspace': str(wt)})
            )
            self.assertEqual(full_ro_ov['sandbox_mode'], '"read-only"')
            self.assertEqual(full_ro_ov['default_permissions'], '"hub_readonly"')

            # danger-full-access + readonly_sandbox=disabled turns off sandbox in read_only too.
            open_ro_ov = _extract_c_overrides(
                loaded['codex_full_ro_off'].command({'prompt': 'review', 'mode': 'read_only', 'workspace': str(wt)})
            )
            self.assertEqual(open_ro_ov['sandbox_mode'], '"danger-full-access"')
            self.assertNotIn('default_permissions', open_ro_ov)

            for bad_codex in (
                {'executable': 'codex', 'sandbox_mode': 'read-only'},
                {'executable': 'codex', 'sandbox_mode': None},
                {'executable': 'codex', 'readonly_sandbox': 'disabled'},
                {'executable': 'codex', 'sandbox_mode': 'danger-full-access', 'readonly_sandbox': False},
            ):
                cfg.write_text(json.dumps({'agents': {'codex': bad_codex}}), encoding='utf-8')
                with self.subTest(bad_codex=bad_codex), self.assertRaises(HubError) as caught:
                    load_adapters(cfg_dir)
                self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

    def test_permission_policy_matches_command_across_all_sandbox_and_mode_combinations(self):
        combos = (
            ('workspace-write', 'enabled'),
            ('danger-full-access', 'enabled'),
            ('danger-full-access', 'disabled'),
        )
        modes = ('read_only', 'edit_worktree', 'text_only', 'delegate')
        with tempfile.TemporaryDirectory() as td:
            _, wt, _, _ = _make_git_worktree(td)
            for sandbox_mode, readonly_sandbox in combos:
                adapter = Codex(
                    'codex',
                    sandbox_mode=sandbox_mode,
                    readonly_sandbox=readonly_sandbox,
                )
                for mode in modes:
                    with self.subTest(
                        sandbox_mode=sandbox_mode,
                        readonly_sandbox=readonly_sandbox,
                        mode=mode,
                    ):
                        policy = adapter.permission_policy(mode)
                        argv = adapter.command({'prompt': 'probe', 'mode': mode, 'workspace': str(wt)})
                        overrides = _extract_c_overrides(argv)
                        cli_sandbox = json.loads(overrides['sandbox_mode'])

                        expected_ws = 'git_worktree' if mode == 'edit_worktree' else 'original'
                        self.assertEqual(policy['workspace'], expected_ws)

                        if cli_sandbox == 'danger-full-access':
                            self.assertEqual(policy['enforced_by'], 'none')
                            self.assertFalse(policy['enforced'])
                            self.assertFalse(policy['os_sandbox'])
                            self.assertTrue(policy['allows_write'])
                            self.assertIn('无沙箱', policy['scope_note'])
                            self.assertNotIn('default_permissions', overrides)
                            self.assertNotIn('sandbox_workspace_write.writable_roots', overrides)
                            if mode != 'edit_worktree':
                                self.assertIn('danger-full-access', policy['scope_note'])
                        elif cli_sandbox == 'read-only':
                            self.assertEqual(policy['enforced_by'], 'codex_sandbox')
                            self.assertTrue(policy['enforced'])
                            self.assertTrue(policy['os_sandbox'])
                            self.assertFalse(policy['allows_write'])
                            self.assertEqual(overrides.get('default_permissions'), '"hub_readonly"')
                        elif cli_sandbox == 'workspace-write':
                            self.assertEqual(policy['enforced_by'], 'codex_sandbox')
                            self.assertTrue(policy['enforced'])
                            self.assertTrue(policy['os_sandbox'])
                            self.assertTrue(policy['allows_write'])
                            self.assertIn('sandbox_workspace_write.writable_roots', overrides)
                        else:
                            self.fail(f'Unexpected CLI sandbox_mode: {cli_sandbox!r}')


if __name__ == '__main__':
    unittest.main()
