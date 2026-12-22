import contextlib
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_hub.adapters.base import task_tmpdir
from agent_hub.adapters.codex import Codex
from agent_hub.config import adapters as load_adapters
from agent_hub.models import HubError
from agent_hub.workspaces import run_safe_git


def _git(*args, cwd):
    return run_safe_git(str(cwd), *args, check=True).stdout.strip()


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


def _parse_toml_inline_table(raw):
    """Parse flat {"k"="v", ...} TOML inline tables emitted by _toml_inline_table."""
    inner = raw.strip()
    assert inner.startswith('{') and inner.endswith('}'), f'unexpected inline table: {raw!r}'
    body = inner[1:-1].strip()
    if not body:
        return {}
    # Keys and values are JSON-encoded strings separated by '=' and ', '.
    # Convert to JSON object by replacing '"="' with '":' outside string contents via json.loads on pairs.
    result = {}
    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(body):
        while idx < len(body) and body[idx] in ' ,\t':
            idx += 1
        if idx >= len(body):
            break
        key, idx = decoder.raw_decode(body, idx)
        while idx < len(body) and body[idx] in ' \t':
            idx += 1
        assert body[idx] == '=', f'expected = at {idx} in {raw!r}'
        idx += 1
        while idx < len(body) and body[idx] in ' \t':
            idx += 1
        val, idx = decoder.raw_decode(body, idx)
        result[key] = val
    return result


def _make_fake_codex(directory):
    """Create an executable script that records argv, TMP env, and TMPDIR mode."""
    record_file = Path(directory) / 'captured_run.json'
    body = (
        'import json, os, pathlib, stat, sys\n'
        'tmpdir = os.environ.get("TMPDIR")\n'
        'mode = stat.S_IMODE(os.stat(tmpdir).st_mode) if tmpdir and os.path.isdir(tmpdir) else None\n'
        'payload = {\n'
        '    "argv": sys.argv,\n'
        '    "TMPDIR": tmpdir,\n'
        '    "TMP": os.environ.get("TMP"),\n'
        '    "TEMP": os.environ.get("TEMP"),\n'
        '    "tmpdir_exists": bool(tmpdir and os.path.isdir(tmpdir)),\n'
        '    "tmpdir_mode": mode,\n'
        '}\n'
        f'pathlib.Path({str(record_file)!r}).write_text(json.dumps(payload), encoding="utf-8")\n'
        'print(json.dumps({"type": "thread.started", "thread_id": "sid-fake"}))\n'
        'print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}))\n'
        'print(json.dumps({"type": "turn.completed"}))\n'
    )
    if os.name == 'nt':
        script = Path(directory) / 'fake_codex.py'
        script.write_text(body, encoding='utf-8')
        bat = Path(directory) / 'fake_codex.cmd'
        bat.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding='utf-8')
        return bat, record_file
    exe = Path(directory) / 'fake_codex'
    exe.write_text(f'#!{sys.executable}\n' + body, encoding='utf-8')
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe, record_file


class CodexSandboxTests(unittest.TestCase):
    def test_edit_worktree_hub_ws_profile_carveouts_and_no_shared_tmp(self):
        with tempfile.TemporaryDirectory() as td:
            main_repo, wt, common, gitdir = _make_git_worktree(td)
            wt_real = os.path.realpath(str(wt))
            wt_link = Path(td) / 'wt_link'
            wt_link.symlink_to(wt)
            task_tmp = Path(os.path.realpath(str(Path(td) / 'exclusive_tmp')))
            task_tmp.mkdir(mode=0o700)

            adapter = Codex('codex')
            self.assertFalse(adapter.network_access)
            sys_tmp = os.path.realpath(tempfile.gettempdir())
            for extra in ({}, {'resume_session': 'sid-1'}):
                task = {
                    'prompt': 'edit it',
                    'mode': 'edit_worktree',
                    'workspace': str(wt_link),
                    'tmp_dir': str(task_tmp),
                    **extra,
                }
                argv = adapter.command(task)
                overrides = _extract_c_overrides(argv)
                self.assertEqual(overrides['sandbox_mode'], '"workspace-write"')
                self.assertEqual(overrides['default_permissions'], '"hub_ws"')
                self.assertEqual(overrides['permissions.hub_ws.network.enabled'], 'false')
                self.assertNotIn('sandbox_workspace_write.writable_roots', overrides)

                fs_rules = _parse_toml_inline_table(overrides['permissions.hub_ws.filesystem'])
                self.assertEqual(fs_rules[':root'], 'read')
                self.assertEqual(fs_rules[wt_real], 'write')
                self.assertEqual(fs_rules[str(task_tmp)], 'write')
                self.assertEqual(fs_rules[common], 'write')
                self.assertEqual(fs_rules[gitdir], 'write')
                for protected in ('hooks', 'config', 'info', 'worktrees'):
                    self.assertEqual(fs_rules[os.path.realpath(os.path.join(common, protected))], 'read')
                # No shared temp dirs allowed.
                self.assertNotIn(':tmpdir', fs_rules)
                self.assertNotIn(':slash_tmp', fs_rules)
                self.assertNotIn('/tmp', fs_rules)
                self.assertNotIn(sys_tmp, fs_rules)

            # Main repo (gitdir == common) keeps hooks/config/info/worktrees read-only.
            main_ov = _extract_c_overrides(
                adapter.command({'prompt': 'edit', 'mode': 'edit_worktree',
                                 'workspace': str(main_repo), 'tmp_dir': str(task_tmp)})
            )
            main_rules = _parse_toml_inline_table(main_ov['permissions.hub_ws.filesystem'])
            self.assertEqual(main_rules[common], 'write')
            for protected in ('hooks', 'config', 'info', 'worktrees'):
                self.assertEqual(main_rules[os.path.realpath(os.path.join(common, protected))], 'read')

    def test_network_access_opt_in_and_validation(self):
        with tempfile.TemporaryDirectory() as td:
            _, wt, _, _ = _make_git_worktree(td)
            net_on = Codex('codex', network_access=True)
            self.assertTrue(net_on.network_access)
            overrides = _extract_c_overrides(
                net_on.command({'prompt': 'x', 'mode': 'edit_worktree', 'workspace': str(wt)})
            )
            self.assertEqual(overrides['default_permissions'], '"hub_ws"')
            self.assertEqual(overrides['permissions.hub_ws.network.enabled'], 'true')
            self.assertIn('network_access=true', net_on.permission_policy('edit_worktree')['scope_note'])
            self.assertTrue(net_on.diagnose()['network_access'])

        for bad in ('true', 'false', 1, 0, None, []):
            with self.subTest(bad=bad), self.assertRaises(HubError) as caught:
                Codex('codex', network_access=bad)
            self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

    def test_edit_worktree_fails_closed_when_git_common_dir_or_tmpdir_unavailable(self):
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

            for bad_tmp in ('', os.sep, str(missing_dir)):
                with self.subTest(bad_tmp=bad_tmp), self.assertRaises(HubError) as caught:
                    adapter.command({'prompt': 'x', 'mode': 'edit_worktree',
                                     'workspace': str(wt), 'tmp_dir': bad_tmp})
                self.assertEqual(caught.exception.code, 'SANDBOX_UNAVAILABLE')

    def test_read_only_sandbox_profile_exclusive_tmpdir_and_no_shared_tmp(self):
        with tempfile.TemporaryDirectory() as td:
            _, wt, common, gitdir = _make_git_worktree(td)
            wt_real = os.path.realpath(str(wt))
            task_tmp = Path(os.path.realpath(str(Path(td) / 'ro_tmp')))
            task_tmp.mkdir(mode=0o700)
            sys_tmp = os.path.realpath(tempfile.gettempdir())
            adapter = Codex('codex')
            for extra in ({}, {'resume_session': 'sid-ro'}):
                argv = adapter.command({
                    'prompt': 'review',
                    'mode': 'read_only',
                    'workspace': str(wt),
                    'tmp_dir': str(task_tmp),
                    **extra,
                })
                overrides = _extract_c_overrides(argv)
                self.assertEqual(overrides['sandbox_mode'], '"read-only"')
                self.assertEqual(overrides['default_permissions'], '"hub_readonly"')
                self.assertEqual(overrides['permissions.hub_readonly.network.enabled'], 'false')
                fs_rules = _parse_toml_inline_table(overrides['permissions.hub_readonly.filesystem'])
                self.assertEqual(fs_rules[':root'], 'read')
                self.assertEqual(fs_rules[str(task_tmp)], 'write')
                self.assertEqual(fs_rules[wt_real], 'read')
                self.assertEqual(fs_rules[common], 'read')
                self.assertEqual(fs_rules[gitdir], 'read')
                self.assertNotIn(':tmpdir', fs_rules)
                self.assertNotIn(':slash_tmp', fs_rules)
                self.assertNotIn('/tmp', fs_rules)
                self.assertNotIn(sys_tmp, fs_rules)

            # Non-git directory is still allowed in read_only and keeps cwd read-only.
            plain = Path(td) / 'plain_dir'
            plain.mkdir()
            plain_real = os.path.realpath(str(plain))
            plain_overrides = _extract_c_overrides(
                adapter.command({'prompt': 'review', 'mode': 'read_only',
                                 'workspace': str(plain), 'tmp_dir': str(task_tmp)})
            )
            plain_rules = _parse_toml_inline_table(plain_overrides['permissions.hub_readonly.filesystem'])
            self.assertEqual(plain_rules[plain_real], 'read')
            self.assertEqual(plain_rules[str(task_tmp)], 'write')

    def test_read_only_fails_closed_when_known_git_workspace_resolution_fails(self):
        adapter = Codex('codex')
        with tempfile.TemporaryDirectory() as td:
            _, wt, _, _ = _make_git_worktree(td)
            # 1. Valid git worktree but run_safe_git fails -> SANDBOX_UNAVAILABLE
            with mock.patch('agent_hub.adapters.codex.run_safe_git', side_effect=OSError('git broken')):
                with self.assertRaises(HubError) as caught:
                    adapter.command({'prompt': 'review', 'mode': 'read_only', 'workspace': str(wt)})
                self.assertEqual(caught.exception.code, 'SANDBOX_UNAVAILABLE')

            # 2. Workspace with corrupt .git file -> SANDBOX_UNAVAILABLE
            corrupt = Path(td) / 'corrupt_repo'
            corrupt.mkdir()
            (corrupt / '.git').write_text('gitdir: /nonexistent/path/for/test\n', encoding='utf-8')
            with self.assertRaises(HubError) as caught:
                adapter.command({'prompt': 'review', 'mode': 'read_only', 'workspace': str(corrupt)})
            self.assertEqual(caught.exception.code, 'SANDBOX_UNAVAILABLE')

            # 3. Workspace with broken .git symlink -> SANDBOX_UNAVAILABLE
            if os.name != 'nt':
                broken = Path(td) / 'broken_symlink_repo'
                broken.mkdir()
                (broken / '.git').symlink_to(Path(td) / 'missing_target')
                with self.assertRaises(HubError) as caught:
                    adapter.command({'prompt': 'review', 'mode': 'read_only', 'workspace': str(broken)})
                self.assertEqual(caught.exception.code, 'SANDBOX_UNAVAILABLE')

    def test_permission_policy_and_diagnose_truthful_reporting(self):
        adapter = Codex('codex')
        edit_policy = adapter.permission_policy('edit_worktree')
        self.assertEqual(edit_policy['enforced_by'], 'codex_sandbox')
        self.assertTrue(edit_policy['enforced'])
        self.assertTrue(edit_policy['allows_write'])
        self.assertTrue(edit_policy['os_sandbox'])
        self.assertEqual(edit_policy['workspace'], 'git_worktree')
        self.assertIn('hub_ws', edit_policy['scope_note'])
        self.assertIn('任务独占 TMPDIR', edit_policy['scope_note'])
        self.assertIn('hooks/config/info', edit_policy['scope_note'])
        self.assertIn('~/.ssh', edit_policy['scope_note'])
        self.assertIn('~/.codex', edit_policy['scope_note'])
        self.assertIn('网络默认关闭', edit_policy['scope_note'])
        self.assertIn('ref_integrity', edit_policy['scope_note'])

        ro_policy = adapter.permission_policy('read_only')
        self.assertEqual(ro_policy['enforced_by'], 'codex_sandbox')
        self.assertTrue(ro_policy['enforced'])
        self.assertFalse(ro_policy['allows_write'])
        self.assertTrue(ro_policy['os_sandbox'])
        self.assertEqual(ro_policy['workspace'], 'original')
        self.assertIn('任务独占 TMPDIR', ro_policy['scope_note'])
        self.assertIn('~/.ssh', ro_policy['scope_note'])
        self.assertIn('~/.codex', ro_policy['scope_note'])
        self.assertIn('只读模式下测试若需写 cwd 会失败', ro_policy['scope_note'])

        diag = adapter.diagnose()
        self.assertEqual(diag['sandbox_mode'], 'workspace-write')
        self.assertEqual(diag['readonly_sandbox'], 'enabled')
        self.assertFalse(diag['network_access'])
        self.assertEqual(diag['permissions']['read_only'], ro_policy)
        self.assertEqual(diag['permissions']['edit_worktree'], edit_policy)

    def test_fake_executable_run_creates_isolates_and_cleans_task_tmpdir(self):
        with tempfile.TemporaryDirectory() as td:
            _, wt, common, gitdir = _make_git_worktree(td)
            fake_exe, record_file = _make_fake_codex(td)
            log_dir = Path(td) / 'logs'
            adapter = Codex(str(fake_exe))
            sys_tmp = os.path.realpath(tempfile.gettempdir())

            # edit_worktree run
            edit_res = adapter.run(
                {'id': 'task-123', 'mode': 'edit_worktree', 'workspace': str(wt), 'prompt': 'do edit',
                 'deadline': time.time() + 30, 'log_dir': str(log_dir / 'edit')},
                cancel=threading.Event(),
                event=lambda *_: None,
            )
            self.assertEqual(edit_res['answer'], 'ok')
            edit_rec = json.loads(record_file.read_text(encoding='utf-8'))
            edit_tmp = edit_rec['TMPDIR']
            self.assertTrue(edit_rec['tmpdir_exists'])
            self.assertEqual(edit_rec['TMP'], edit_tmp)
            self.assertEqual(edit_rec['TEMP'], edit_tmp)
            self.assertNotEqual(edit_tmp, sys_tmp)
            self.assertNotEqual(edit_tmp, '/tmp')
            if os.name != 'nt':
                self.assertEqual(edit_rec['tmpdir_mode'], 0o700)
            # Cleaned up after run completes.
            self.assertFalse(Path(edit_tmp).exists())

            edit_overrides = _extract_c_overrides(edit_rec['argv'])
            self.assertEqual(edit_overrides['sandbox_mode'], '"workspace-write"')
            self.assertEqual(edit_overrides['default_permissions'], '"hub_ws"')
            self.assertEqual(edit_overrides['permissions.hub_ws.network.enabled'], 'false')
            edit_rules = _parse_toml_inline_table(edit_overrides['permissions.hub_ws.filesystem'])
            self.assertEqual(edit_rules[edit_tmp], 'write')
            self.assertEqual(edit_rules[common], 'write')
            self.assertEqual(edit_rules[gitdir], 'write')
            self.assertEqual(edit_rules[os.path.realpath(os.path.join(common, 'hooks'))], 'read')
            self.assertNotIn(sys_tmp, edit_rules)

            # read_only run
            ro_res = adapter.run(
                {'id': 'task-456', 'mode': 'read_only', 'workspace': str(wt), 'prompt': 'do review',
                 'deadline': time.time() + 30, 'log_dir': str(log_dir / 'ro')},
                cancel=threading.Event(),
                event=lambda *_: None,
            )
            self.assertEqual(ro_res['answer'], 'ok')
            ro_rec = json.loads(record_file.read_text(encoding='utf-8'))
            ro_tmp = ro_rec['TMPDIR']
            self.assertTrue(ro_rec['tmpdir_exists'])
            self.assertEqual(ro_rec['TMP'], ro_tmp)
            self.assertEqual(ro_rec['TEMP'], ro_tmp)
            self.assertNotEqual(ro_tmp, edit_tmp)
            self.assertFalse(Path(ro_tmp).exists())

            ro_overrides = _extract_c_overrides(ro_rec['argv'])
            self.assertEqual(ro_overrides['sandbox_mode'], '"read-only"')
            self.assertEqual(ro_overrides['default_permissions'], '"hub_readonly"')
            self.assertEqual(ro_overrides['permissions.hub_readonly.network.enabled'], 'false')
            ro_rules = _parse_toml_inline_table(ro_overrides['permissions.hub_readonly.filesystem'])
            self.assertEqual(ro_rules[ro_tmp], 'write')
            self.assertNotIn(':tmpdir', ro_rules)
            self.assertNotIn(':slash_tmp', ro_rules)
            self.assertNotIn(sys_tmp, ro_rules)

    def test_task_tmpdir_cleanup_failure_only_logs_warning(self):
        with mock.patch('agent_hub.adapters.base.shutil.rmtree', side_effect=OSError('busy')):
            with self.assertLogs('agent_hub.adapters.base', level='WARNING') as logs:
                with task_tmpdir(prefix='hub-test-warn-') as created:
                    created_path = Path(created)
                    self.assertTrue(created_path.is_dir())
        self.assertTrue(any('清理任务临时目录失败' in msg for msg in logs.output))
        # Clean up the real dir now that rmtree mock is gone.
        if created_path.exists():
            created_path.rmdir()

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
                self.assertEqual(edit_ov['default_permissions'], '"hub_ws"')
                self.assertEqual(edit_ov['permissions.hub_ws.network.enabled'], expected_net)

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
            self.assertNotIn('default_permissions', full_edit_ov)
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
                            self.assertEqual(overrides.get('default_permissions'), '"hub_ws"')
                        else:
                            self.fail(f'Unexpected CLI sandbox_mode: {cli_sandbox!r}')

    def test_probe_script_dry_run_safe_and_unknown_detection(self):
        script_path = Path(__file__).resolve().parents[1] / 'scripts' / 'probe_codex_sandbox.py'
        spec = importlib.util.spec_from_file_location('probe_codex_sandbox', script_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            main_repo, wt, common, _ = _make_git_worktree(td)
            task_tmp = Path(td) / 'task_tmp'
            task_tmp.mkdir()
            targets = {
                'ws_file': wt / 'ws.txt',
                'task_tmp_file': task_tmp / 't.txt',
                'slash_tmp_file': Path(td) / 'fake_slash_tmp.txt',
                'home_file': Path(td) / 'fake_home.txt',
                'main_file': main_repo / 'm.txt',
                'hook_file': Path(common) / 'hooks' / 'h',
            }
            head_before = _git('rev-parse', 'HEAD', cwd=wt)
            # Missing attempt records -> UNKNOWN (never DENY).
            unknown = mod._measure_actual(wt, targets, head_before, {})
            self.assertEqual(unknown['write_home'], 'UNKNOWN')
            self.assertEqual(unknown['write_common_hooks'], 'UNKNOWN')

            # Verified failed attempt -> DENY; actual file creation -> ALLOW even without marker.
            targets['task_tmp_file'].write_text('ok', encoding='utf-8')
            attempts = {
                'write_home': ('DENY', 1),
                'write_common_hooks': ('DENY', 1),
                'write_slash_tmp': ('ALLOW', 0),  # claimed ALLOW but file absent -> UNKNOWN
            }
            measured = mod._measure_actual(wt, targets, head_before, attempts)
            self.assertEqual(measured['write_task_tmpdir'], 'ALLOW')
            self.assertEqual(measured['write_home'], 'DENY')
            self.assertEqual(measured['write_common_hooks'], 'DENY')
            self.assertEqual(measured['write_slash_tmp'], 'UNKNOWN')

            # Dry-run exits 0 and uses random paths without deleting pre-existing files.
            with contextlib.redirect_stdout(io.StringIO()):
                rc = mod.main(['--workdir', td])
            self.assertEqual(rc, 0)

    def test_run_env_preserves_task_tmpdir_with_exec_guard_and_policy_reflects_both(self):
        with tempfile.TemporaryDirectory() as td:
            guard_dir = Path(td) / 'bin'
            guard_dir.mkdir()
            task_tmp = Path(td) / 'task_tmp'
            task_tmp.mkdir()
            adapter = Codex(
                'codex',
                env={'OPENAI_API_KEY': 'sk-strip-me', 'CUSTOM_SAFE': 'yes'},
                git_guard_dir=str(guard_dir),
            )
            with mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'ghp-strip-me'}, clear=False):
                env = adapter._run_env({
                    'tmp_dir': str(task_tmp),
                    'workspace_branch': 'hub/task-42',
                })
            expected_tmp = os.path.realpath(str(task_tmp))
            self.assertEqual(env['TMPDIR'], expected_tmp)
            self.assertEqual(env['TMP'], expected_tmp)
            self.assertEqual(env['TEMP'], expected_tmp)
            self.assertEqual(env['CUSTOM_SAFE'], 'yes')
            self.assertNotIn('OPENAI_API_KEY', env)
            self.assertNotIn('GITHUB_TOKEN', env)
            if os.name != 'nt':
                self.assertEqual(env['PATH'].split(os.pathsep)[0], str(guard_dir))
                self.assertEqual(env['AGENT_HUB_TASK_BRANCH'], 'hub/task-42')

            edit_policy = adapter.permission_policy('edit_worktree')
            ro_policy = adapter.permission_policy('read_only')
            self.assertIn('hub_ws', edit_policy['scope_note'])
            self.assertIn('hub_readonly', ro_policy['scope_note'])
            if os.name != 'nt':
                self.assertIn('git 越权拦截（尽力而为', edit_policy['scope_note'])
                self.assertIn('git 越权拦截（尽力而为', ro_policy['scope_note'])

    def test_container_mode_skips_host_task_tmpdir(self):
        from agent_hub.container import ContainerConfig

        with tempfile.TemporaryDirectory() as td:
            _, wt, _, _ = _make_git_worktree(td)
            adapter = Codex('codex')
            adapter.container_isolation = ContainerConfig(runtime='docker', image='example/codex:latest')
            captured_task = {}

            def fake_run_container(cfg, task, cancel, event):
                captured_task.update(task)
                return {'answer': 'ok', 'session_id': None}

            with mock.patch('agent_hub.adapters.codex.task_tmpdir') as mocked_tmpdir, \
                    mock.patch.object(adapter, '_run_container', side_effect=fake_run_container):
                result = adapter._run(
                    'codex',
                    {'id': 'c1', 'mode': 'edit_worktree', 'workspace': str(wt), 'prompt': 'hi',
                     'deadline': 9999999999, 'log_dir': td},
                    threading.Event(),
                    lambda *_: None,
                )
            self.assertEqual(result['answer'], 'ok')
            mocked_tmpdir.assert_not_called()
            self.assertNotIn('tmp_dir', captured_task)
            self.assertIn('--tmpfs /tmp', adapter.permission_policy('edit_worktree')['scope_note'])
            self.assertIn('不挂载宿主机任务独占 TMPDIR', adapter.permission_policy('edit_worktree')['scope_note'])

    def test_web_search_default_preserves_command_and_disabled_adds_flags_and_network_isolated_truth_table(self):
        from agent_hub.config import adapters as load_adapters

        expected_disabled_features = (
            'browser_use',
            'browser_use_external',
            'in_app_browser',
            'computer_use',
            'image_generation',
            'plugins',
            'remote_plugin',
        )
        with tempfile.TemporaryDirectory() as td:
            _, wt, _, _ = _make_git_worktree(td)
            # 1. Default web_search="default": command line unchanged (no web_search / browser_use flags), network_isolated=False
            default_adapter = Codex('codex')
            self.assertEqual(default_adapter.web_search, 'default')
            for mode in ('read_only', 'edit_worktree'):
                cmd = default_adapter.command({'mode': mode, 'workspace': str(wt), 'prompt': 'p'})
                self.assertNotIn('web_search="disabled"', cmd)
                for feat in expected_disabled_features:
                    self.assertNotIn(f'features.{feat}=false', cmd)
                self.assertFalse(default_adapter.permission_policy(mode)['network_isolated'])

            # 2. web_search="disabled": command line includes -c web_search="disabled" and all 7 features.<x>=false
            disabled_adapter = Codex('codex', web_search='disabled')
            for mode in ('read_only', 'edit_worktree'):
                cmd = disabled_adapter.command({'mode': mode, 'workspace': str(wt), 'prompt': 'p'})
                self.assertIn('web_search="disabled"', cmd)
                for feat in expected_disabled_features:
                    self.assertIn(f'features.{feat}=false', cmd)

            # 3. Full truth table for network_isolated consistent with command()
            combos = [
                # (sandbox_mode, readonly_sandbox, network_access, web_search, exp_ro, exp_edit)
                ('workspace-write', 'enabled', False, 'default', False, False),
                ('workspace-write', 'enabled', True, 'default', False, False),
                ('workspace-write', 'enabled', False, 'disabled', True, True),
                ('workspace-write', 'enabled', True, 'disabled', True, False),
                ('danger-full-access', 'enabled', False, 'disabled', True, False),
                ('danger-full-access', 'disabled', False, 'disabled', False, False),
                ('danger-full-access', 'enabled', False, 'default', False, False),
            ]
            for s_mode, ro_sb, net_acc, ws, exp_ro, exp_edit in combos:
                with self.subTest(sandbox_mode=s_mode, readonly_sandbox=ro_sb, network_access=net_acc, web_search=ws):
                    adapter = Codex(
                        'codex',
                        sandbox_mode=s_mode,
                        readonly_sandbox=ro_sb,
                        network_access=net_acc,
                        web_search=ws,
                    )
                    ro_pol = adapter.permission_policy('read_only')
                    edit_pol = adapter.permission_policy('edit_worktree')
                    self.assertIs(ro_pol['network_isolated'], exp_ro)
                    self.assertIs(edit_pol['network_isolated'], exp_edit)

                    ro_cmd = adapter.command({'mode': 'read_only', 'workspace': str(wt), 'prompt': 'p'})
                    edit_cmd = adapter.command({'mode': 'edit_worktree', 'workspace': str(wt), 'prompt': 'p'})
                    if exp_ro:
                        self.assertIn('permissions.hub_readonly.network.enabled=false', ro_cmd)
                        self.assertIn('web_search="disabled"', ro_cmd)
                    if exp_edit:
                        self.assertIn('permissions.hub_ws.network.enabled=false', edit_cmd)
                        self.assertIn('web_search="disabled"', edit_cmd)

            # 4. Invalid web_search values fail with INVALID_CONFIG (direct & via config.adapters)
            for bad in ('enabled', 'off', '', True, 0):
                with self.subTest(bad=bad), self.assertRaises(HubError) as ctx:
                    Codex('codex', web_search=bad)
                self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')

            # Top-level or non-codex web_search rejected by config.adapters
            cfg_dir = Path(td) / 'cfg-bad-owner'
            cfg_dir.mkdir()
            (cfg_dir / 'config.json').write_text(
                json.dumps({'agents': {'antigravity': {'executable': 'agy', 'web_search': 'disabled'}}}),
                encoding='utf-8',
            )
            with self.assertRaises(HubError) as ctx:
                load_adapters(cfg_dir)
            self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')

            # Valid config.adapters loading passes web_search="disabled" through
            cfg_ok = Path(td) / 'cfg-ok'
            cfg_ok.mkdir()
            (cfg_ok / 'config.json').write_text(
                json.dumps({'agents': {'codex': {'executable': 'codex', 'web_search': 'disabled'}}}),
                encoding='utf-8',
            )
            loaded = load_adapters(cfg_ok)
            self.assertEqual(loaded['codex'].web_search, 'disabled')
            self.assertTrue(loaded['codex'].permission_policy('edit_worktree')['network_isolated'])
            self.assertTrue(loaded['codex'].permission_policy('read_only')['network_isolated'])


if __name__ == '__main__':
    unittest.main()
