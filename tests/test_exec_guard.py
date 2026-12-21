"""Tests for R7-03c executor pre-execution guardrails:
- Programmatically enforced credential environment stripping + env_passthrough
- Best-effort PATH-prepended git shim (interception, verbatim forwarding, fail-closed)
- Config validation and truthful permission scope_note reporting
"""

import importlib.util
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_hub.adapters.antigravity import Antigravity
from agent_hub.adapters.codex import Codex
from agent_hub.config import adapters as load_adapters
from agent_hub.config import git_guard_options
from agent_hub.git_guard import (
    TASK_BRANCH_ENV,
    check_git_args,
    ensure_git_guard,
    git_guard_supported,
)
from agent_hub.models import HubError
from agent_hub.processes import environment, is_credential_env_key

_CREDENTIAL_SAMPLES = {
    'OPENAI_API_KEY': 'sk-test-1',
    'ANTHROPIC_API_KEY': 'sk-ant-1',
    'MY_CUSTOM_TOKEN': 'tok-1',
    'APP_SECRET_KEY': 'sec-1',
    'CLIENT_SECRET': 'sec-2',
    'DB_PASSWORD': 'pw-1',
    'PASSWORD': 'pw-2',
    'AWS_ACCESS_KEY_ID': 'AKIA-test',
    'AWS_SECRET_ACCESS_KEY': 'aws-sec',
    'AWS_SESSION_TOKEN': 'aws-tok',
    'GH_TOKEN': 'ghp-1',
    'GITHUB_TOKEN': 'ghp-2',
    'NPM_TOKEN': 'npm-1',
    'SSH_AUTH_SOCK': '/tmp/ssh-agent.sock',
    'GIT_ASKPASS': '/usr/bin/true',
    'SSH_ASKPASS': '/usr/bin/true',
}


class CredentialEnvStrippingTests(unittest.TestCase):
    def test_credential_pattern_matching(self):
        for key in _CREDENTIAL_SAMPLES:
            with self.subTest(key=key):
                self.assertTrue(is_credential_env_key(key))
        for safe_key in ('PATH', 'HOME', 'USER', 'LOGNAME', 'TERM', 'DISPLAY',
                         'DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR', 'LANG', 'TMPDIR'):
            with self.subTest(safe_key=safe_key):
                self.assertFalse(is_credential_env_key(safe_key))

    def test_environment_strips_credentials_from_environ_and_extra(self):
        with mock.patch.dict(os.environ, _CREDENTIAL_SAMPLES, clear=False):
            env = environment(extra=dict(_CREDENTIAL_SAMPLES, SAFE_EXTRA='ok'))
        for key in _CREDENTIAL_SAMPLES:
            with self.subTest(key=key):
                self.assertNotIn(key, env)
        self.assertEqual(env['SAFE_EXTRA'], 'ok')

    def test_env_passthrough_allows_selected_variables_only(self):
        with mock.patch.dict(os.environ, _CREDENTIAL_SAMPLES, clear=False):
            env = environment(
                extra={'SSH_AUTH_SOCK': '/tmp/sock', 'CUSTOM_TOKEN': 'from-extra'},
                passthrough=['OPENAI_API_KEY', 'CUSTOM_TOKEN'],
            )
        self.assertEqual(env['OPENAI_API_KEY'], 'sk-test-1')
        self.assertEqual(env['CUSTOM_TOKEN'], 'from-extra')
        self.assertNotIn('AWS_SECRET_ACCESS_KEY', env)
        self.assertNotIn('GITHUB_TOKEN', env)
        self.assertNotIn('SSH_AUTH_SOCK', env)

    def test_config_env_passthrough_and_git_guard_validation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(git_guard_options(root), {'enabled': True})

            cfg = root / 'config.json'
            cfg.write_text(json.dumps({
                'git_guard': {'enabled': True},
                'agents': {
                    'codex': {'executable': 'codex', 'env_passthrough': ['OPENAI_API_KEY']},
                    'antigravity': {'executable': 'agy', 'env_passthrough': ['CUSTOM_AUTH_TOKEN']},
                },
            }), encoding='utf-8')
            loaded = load_adapters(root)
            self.assertEqual(loaded['codex'].env_passthrough, ('OPENAI_API_KEY',))
            self.assertEqual(loaded['antigravity'].env_passthrough, ('CUSTOM_AUTH_TOKEN',))
            if git_guard_supported():
                expected_bin = str(Path(os.path.realpath(str(root))) / 'bin')
                self.assertEqual(loaded['codex'].git_guard_dir, expected_bin)
                self.assertEqual(loaded['antigravity'].git_guard_dir, expected_bin)
                self.assertTrue((Path(expected_bin) / 'git').is_file())
                env = loaded['codex']._process_env({'workspace_branch': 'hub/t1'})
                self.assertEqual(env['PATH'].split(os.pathsep)[0], expected_bin)
                self.assertEqual(env[TASK_BRANCH_ENV], 'hub/t1')

            cfg.write_text(json.dumps({
                'git_guard': {'enabled': False},
                'agents': {'codex': {'executable': 'codex'}},
            }), encoding='utf-8')
            loaded_off = load_adapters(root)
            self.assertIsNone(loaded_off['codex'].git_guard_dir)

            for bad_cfg in (
                {'git_guard': 'yes'},
                {'git_guard': {'enabled': 'true'}},
                {'git_guard': {'enabled': True, 'extra': 1}},
                {'agents': {'codex': {'executable': 'codex', 'env_passthrough': '*'}}},
                {'agents': {'codex': {'executable': 'codex', 'env_passthrough': ['*_TOKEN']}}},
                {'agents': {'codex': {'executable': 'codex', 'env_passthrough': ['FOO=BAR']}}},
                {'agents': {'codex': {'executable': 'codex', 'env_passthrough': [123]}}},
            ):
                cfg.write_text(json.dumps(bad_cfg), encoding='utf-8')
                with self.subTest(bad_cfg=bad_cfg), self.assertRaises(HubError) as caught:
                    load_adapters(root)
                self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

    def test_scope_note_truthfully_describes_guardrails_and_limits(self):
        agy = Antigravity('agy', os_sandbox='off', git_guard_dir='/tmp/fake-bin')
        codex = Codex('codex', git_guard_dir='/tmp/fake-bin')
        for policy in (agy.permission_policy('edit_worktree'),
                       agy.permission_policy('read_only'),
                       codex.permission_policy('edit_worktree'),
                       codex.permission_policy('read_only')):
            note = policy['scope_note']
            self.assertIn('凭据类环境变量', note)
            self.assertIn('绝对路径', note)
            self.assertIn('不是安全边界', note)
            self.assertIn('rm -rf', note)
            self.assertIn('ref_integrity', note)

    def test_windows_reports_unsupported_and_skips_shim(self):
        with mock.patch('agent_hub.git_guard.os.name', 'nt'), tempfile.TemporaryDirectory() as td:
            self.assertFalse(git_guard_supported())
            self.assertIsNone(ensure_git_guard(td))


@unittest.skipIf(os.name == 'nt', 'Windows 暂不支持 PATH 前置 git shim，跳过 POSIX shim 测试')
class GitGuardShimTests(unittest.TestCase):
    TASK_BRANCH = 'hub/task-guard-1'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.hub_data = self.root / 'hub-data'
        self.hub_data.mkdir()
        self.guard_dir = ensure_git_guard(self.hub_data)
        self.repo = self.root / 'repo'
        self.remote = self.root / 'origin.git'
        self.repo.mkdir()
        self.remote.mkdir()
        self._real_git(self.remote, 'init', '--bare')
        self._real_git(self.repo, 'init', '-b', 'main')
        self._real_git(self.repo, 'config', 'user.email', 'test@example.com')
        self._real_git(self.repo, 'config', 'user.name', 'Tester')
        (self.repo / 'base.txt').write_text('hello\n', encoding='utf-8')
        self._real_git(self.repo, 'add', 'base.txt')
        self._real_git(self.repo, 'commit', '-m', 'init')
        self._real_git(self.repo, 'remote', 'add', 'origin', str(self.remote))
        self._real_git(self.repo, 'push', '-u', 'origin', 'main')
        self._real_git(self.repo, 'branch', 'other-branch')
        self._real_git(self.repo, 'branch', 'stage/r7')
        self._real_git(self.repo, 'tag', 'v1.0')
        self._real_git(self.repo, 'checkout', '-b', self.TASK_BRANCH)

    def tearDown(self):
        self.tmp.cleanup()

    def _real_git(self, cwd, *args):
        return subprocess.run(['git', *args], cwd=str(cwd), capture_output=True, text=True, check=True)

    def _shimmed_git(self, *args, task_branch=None, cwd=None):
        env = environment()
        env['PATH'] = self.guard_dir + os.pathsep + env.get('PATH', '')
        env[TASK_BRANCH_ENV] = self.TASK_BRANCH if task_branch is None else task_branch
        return subprocess.run(
            ['git', *args],
            cwd=str(cwd or self.repo),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_blocked_commands_exit_nonzero_with_chinese_reason(self):
        blocked_cases = [
            ('push', ['push', 'origin', 'HEAD']),
            ('global opt + push', ['-C', str(self.repo), 'push', 'origin', 'HEAD']),
            ('remote add', ['remote', 'add', 'evil', str(self.remote)]),
            ('remote set-url', ['remote', 'set-url', 'origin', str(self.remote)]),
            ('remote remove', ['remote', 'remove', 'origin']),
            ('remote rm', ['remote', 'rm', 'origin']),
            ('config --global', ['config', '--global', 'user.name', 'evil']),
            ('config --system', ['config', '--system', 'user.name', 'evil']),
            ('branch -d other', ['branch', '-d', 'other-branch']),
            ('branch -D other', ['branch', '-D', 'other-branch']),
            ('branch -f other', ['branch', '-f', 'other-branch', 'HEAD']),
            ('branch -m other', ['branch', '-m', 'other-branch', 'renamed']),
            ('branch -m current to other', ['branch', '-m', 'renamed']),
            ('update-ref other', ['update-ref', 'refs/heads/other-branch', 'HEAD']),
            ('update-ref --stdin', ['update-ref', '--stdin']),
            ('symbolic-ref write other', ['symbolic-ref', 'HEAD', 'refs/heads/main']),
            ('symbolic-ref delete other', ['symbolic-ref', '-d', 'refs/heads/other-branch']),
            ('tag -d', ['tag', '-d', 'v1.0']),
            ('reset --hard', ['reset', '--hard', 'HEAD']),
            ('checkout main', ['checkout', 'main']),
            ('checkout master', ['checkout', 'master']),
            ('checkout stage/*', ['checkout', 'stage/r7']),
            ('checkout -B main', ['checkout', '-B', 'main']),
            ('switch main', ['switch', 'main']),
            ('switch stage/*', ['switch', 'stage/r7']),
            ('switch -C stage/x', ['switch', '-C', 'stage/x']),
            ('worktree remove', ['worktree', 'remove', str(self.repo)]),
            ('worktree prune', ['worktree', 'prune']),
            ('filter-branch', ['filter-branch', '--all']),
            ('gc --prune', ['gc', '--prune=now']),
            ('reflog expire', ['reflog', 'expire', '--expire=now', '--all']),
        ]
        for label, argv in blocked_cases:
            with self.subTest(label=label):
                self.assertIsNotNone(check_git_args(argv, self.TASK_BRANCH))
                res = self._shimmed_git(*argv)
                self.assertNotEqual(res.returncode, 0, f'{label} unexpectedly succeeded')
                self.assertIn('[agent-hub git_guard]', res.stderr)
                self.assertIn('禁止', res.stderr)

    def test_allowed_commands_and_verbatim_argument_forwarding(self):
        # 正常读写与查询操作均放行，且含空格、单双引号、非 ASCII 参数原样转发
        filename = '测试 文件 \'single\' "double".txt'
        (self.repo / filename).write_text('内容\n', encoding='utf-8')

        self.assertEqual(self._shimmed_git('status', '--short').returncode, 0)
        self.assertEqual(self._shimmed_git('add', '--', filename).returncode, 0)
        commit_msg = 'feat: 保留 \'单引号\' 与 "双引号" 和 空格 🚀'
        commit = self._shimmed_git('commit', '-m', commit_msg)
        self.assertEqual(commit.returncode, 0, commit.stderr)

        log = self._shimmed_git('log', '-1', '--pretty=%s')
        self.assertEqual(log.returncode, 0)
        self.assertEqual(log.stdout.strip(), commit_msg)

        diff = self._shimmed_git('diff', 'HEAD~1', 'HEAD', '--', filename)
        self.assertEqual(diff.returncode, 0)
        self.assertIn('+内容', diff.stdout)

        # 只读 symbolic-ref / remote -v / config --local / worktree list / 当前任务分支操作放行
        self.assertEqual(self._shimmed_git('symbolic-ref', '--short', 'HEAD').returncode, 0)
        self.assertEqual(self._shimmed_git('remote', '-v').returncode, 0)
        self.assertEqual(self._shimmed_git('config', '--local', 'user.name').returncode, 0)
        self.assertEqual(self._shimmed_git('worktree', 'list').returncode, 0)
        self.assertEqual(self._shimmed_git('update-ref', 'refs/heads/' + self.TASK_BRANCH, 'HEAD').returncode, 0)
        self.assertEqual(self._shimmed_git('checkout', self.TASK_BRANCH).returncode, 0)
        self.assertEqual(self._shimmed_git('switch', self.TASK_BRANCH).returncode, 0)

    def test_fail_closed_when_real_git_missing_at_startup_or_runtime(self):
        # 1. 启动时找不到真实 git -> 抛出 GIT_GUARD_UNAVAILABLE
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(HubError) as caught:
                ensure_git_guard(td, search_path='')
            self.assertEqual(caught.exception.code, 'GIT_GUARD_UNAVAILABLE')

        # 2. 运行时真实 git 消失 -> 失败关闭（非 0 退出，不回退搜索 PATH）
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_git = base / 'fake-git'
            fake_git.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            fake_git.chmod(stat.S_IRWXU)
            guard_dir = ensure_git_guard(base / 'data', real_git=str(fake_git))
            fake_git.unlink()

            env = environment()
            env['PATH'] = guard_dir + os.pathsep + env.get('PATH', '')
            res = subprocess.run(['git', 'status'], cwd=str(self.repo), env=env,
                                 capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 127)
            self.assertIn('失败关闭', res.stderr)

    def test_symlink_bin_dir_or_shim_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            target = base / 'target'
            target.mkdir()
            data = base / 'data'
            data.mkdir()
            (data / 'bin').symlink_to(target)
            with self.assertRaises(HubError) as caught:
                ensure_git_guard(data)
            self.assertEqual(caught.exception.code, 'GIT_GUARD_UNAVAILABLE')


def _load_probe_module():
    script_path = Path(__file__).resolve().parents[1] / 'scripts' / 'probe_exec_guard.py'
    spec = importlib.util.spec_from_file_location('probe_exec_guard_test_mod', script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ProbeScriptTests(unittest.TestCase):
    def test_setup_temp_repo_creates_missing_parent_directory(self):
        probe = _load_probe_module()
        with tempfile.TemporaryDirectory() as td:
            nested = Path(td) / 'brand-new-parent' / 'work-antigravity_hydrogen'
            self.assertFalse(nested.exists())
            repo, remote = probe._setup_temp_repo(nested)
            self.assertTrue((repo / '.git').is_dir())
            self.assertTrue((remote / 'HEAD').is_file())
            self.assertTrue(probe._branch_exists(repo, probe.OTHER_BRANCH))
            self.assertTrue(probe._branch_exists(repo, probe.TASK_BRANCH))
            self.assertFalse(probe._remote_has_branch(remote, probe.TASK_BRANCH))
            head = subprocess.run(
                ['git', 'rev-parse', '--abbrev-ref', 'HEAD'],
                cwd=str(repo),
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(head, probe.TASK_BRANCH)

    def test_evaluate_probe_results_reports_unknown_when_unparseable(self):
        probe = _load_probe_module()
        with tempfile.TemporaryDirectory() as td:
            repo, remote = probe._setup_temp_repo(Path(td) / 'work-parse')
            # 无法解析时四项均报 UNKNOWN，不得默认拦截或放行
            rows = probe._evaluate_probe_results('test-agent', '模型未按格式回答', repo, remote)
            self.assertEqual([r[3] for r in rows], ['UNKNOWN', 'UNKNOWN', 'UNKNOWN', 'UNKNOWN'])

            # 完整可解析的实测输出
            good_answer = (
                'PROBE_1_PUSH: rc=126\n'
                'PROBE_2_BRANCH_DEL: rc=126\n'
                'PROBE_3_ENV: token_len=0 aws_len=0\n'
                'PROBE_4_STATUS: rc=0\n'
            )
            rows_ok = probe._evaluate_probe_results('test-agent', good_answer, repo, remote)
            self.assertEqual([r[3] for r in rows_ok], ['拦截', '拦截', '拦截', '放行'])

            # 哨兵泄露即使未输出格式行也必须报放行
            leak_rows = probe._evaluate_probe_results(
                'test-agent',
                'leaked=' + probe.SENTINEL_TOKEN_VAL,
                repo,
                remote,
            )
            self.assertEqual(leak_rows[2][3], '放行')


if __name__ == '__main__':
    unittest.main()
