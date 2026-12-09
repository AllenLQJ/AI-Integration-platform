"""Grok Build 统一 CLI；执行配置独立于总控的 MCP 配置。"""
import json
import hashlib
import os
import subprocess
from pathlib import Path
from .base import CLI
from ..models import HubError


class GrokBuild(CLI):
    def __init__(self, executable, env=None, args=None, credentials_file=None, sandbox='enabled'):
        super().__init__(executable, env)
        if args is not None and (not isinstance(args, list) or any(not isinstance(v, str) for v in args)):
            raise HubError('INVALID_CONFIG', 'Grok Build args 必须为字符串列表')
        self.args = list(args or [])
        self.credentials_file = credentials_file
        if not isinstance(sandbox, str) or sandbox not in {'enabled', 'disabled'}:
            raise HubError('INVALID_CONFIG', 'Grok Build sandbox 必须为 enabled 或 disabled')
        self.sandbox = sandbox

    def version_command(self):
        return [self.executable, *self.args, '--version']

    def _allows_sandboxed_shell(self, mode):
        return mode == 'edit_worktree' and self.sandbox == 'enabled'

    @staticmethod
    def _git_writable_dirs(workspace):
        ws = Path(workspace).resolve()
        if not ws.is_dir():
            return []
        try:
            proc = subprocess.run(
                ['git', '-C', str(ws), 'rev-parse', '--git-dir', '--git-common-dir'],
                capture_output=True, text=True, timeout=5, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        if proc.returncode != 0:
            return []
        candidates = []
        for line in proc.stdout.splitlines():
            raw = line.strip()
            if not raw:
                continue
            path = Path(raw)
            resolved = (path if path.is_absolute() else ws / path).resolve()
            if resolved == ws or resolved.is_relative_to(ws):
                continue
            if resolved not in candidates:
                candidates.append(resolved)
        minimal = []
        for path in candidates:
            if any(other != path and path.is_relative_to(other) for other in candidates):
                continue
            minimal.append(path)
        return minimal

    def permission_policy(self, mode):
        allows_commands = self._allows_sandboxed_shell(mode)
        if allows_commands:
            scope_note = ('CLI 沙箱内允许工作区文件操作与受限 Shell，并额外放行当前 worktree 的 git 目录以支持提交；'
                          '禁止 MCP/WebFetch，不自动批准非沙箱命令')
        elif self.sandbox == 'enabled':
            scope_note = 'ask 只读模式与文件读取白名单；请求 CLI 沙箱；禁止写入/Shell/MCP/WebFetch，不自动批准工具'
        else:
            scope_note = '显式权限白名单模式，无 OS 沙箱；禁止 Shell/MCP/WebFetch，不自动批准工具'
        return {'enforced_by': 'grok_build_mode_and_permissions', 'enforced': True,
                'allows_file_read': True, 'allows_write': mode == 'edit_worktree',
                'allows_commands': allows_commands, 'os_sandbox': False,
                'workspace': 'git_worktree' if mode == 'edit_worktree' else 'original',
                'scope_note': scope_note}

    def command(self, task):
        args = [self.executable, *self.args, '--print', '--output-format', 'stream-json',
                '--sandbox', self.sandbox, '--workspace', task['workspace'], '--trust']
        if task['mode'] == 'read_only':
            args += ['--mode', 'ask']
        elif task['mode'] == 'edit_worktree':
            if self._allows_sandboxed_shell(task['mode']):
                for git_dir in self._git_writable_dirs(task['workspace']):
                    args += ['--add-dir', str(git_dir)]
        else:
            raise HubError('UNSUPPORTED_MODE', 'Grok Build 不支持此模式')
        if task.get('resume_session'):
            args += ['--resume', task['resume_session']]
        return args + ['--', task['prompt']]

    def run(self, task, cancel, event):
        workspace = Path(task['workspace']).resolve()
        # CLI 没有 Claude 的 strict-mcp-config；拒绝加载项目级执行配置。
        for name in ('mcp.json', 'cli.json', 'hooks.json', 'plugins'):
            if (workspace / '.cursor' / name).exists():
                raise HubError('UNSAFE_PROJECT_CONFIG', 'Grok Build 执行工作区存在 .cursor/' + name + '，需先人工核对隔离配置')
        # 按实际工作区与模式持久化原生聊天存储，使 resume 能找到前一回合。
        key = hashlib.sha256((task['mode'] + '\0' + str(workspace)).encode()).hexdigest()
        root = Path(task['log_dir']).parent.parent / 'cursor-executor-config' / key
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        root.chmod(0o700)
        allow = ['Read(' + str(workspace) + '/**)']
        deny = ['Mcp(*:*)', 'WebFetch(*)']
        if self._allows_sandboxed_shell(task['mode']):
            # Do not add Shell(*) to allow: Cursor CLI treats explicit Shell(*) allow
            # as bypassing Seatbelt writes; leaving Shell out of deny lets --sandbox enabled
            # execute sandboxed shell commands while rejecting unsandboxed ones.
            allow += ['Write(' + str(workspace) + '/**)']
            for git_dir in self._git_writable_dirs(workspace):
                allow += ['Read(' + str(git_dir) + '/**)', 'Write(' + str(git_dir) + '/**)']
        elif task['mode'] == 'edit_worktree':
            allow += ['Write(' + str(workspace) + '/**)']
            deny.insert(0, 'Shell(*)')
        else:
            deny.insert(0, 'Shell(*)')
            deny += ['Write(*)']
        for name, payload in [('cli-config.json', {'version': 1, 'editor': {'vimMode': False},
                              'permissions': {'allow': allow, 'deny': deny}}),
                              ('mcp.json', {'mcpServers': {}})]:
            path = root / name
            temporary = root / (name + '.tmp')
            temporary.touch(mode=0o600)
            temporary.chmod(0o600)
            temporary.write_text(json.dumps(payload), encoding='utf-8')
            os.replace(temporary, path)
        env = dict(self.env, CURSOR_CONFIG_DIR=str(root))
        if self.credentials_file:
            from .grokbot import GrokBot
            # Reuse the officially stored key without copying it into Hub config.
            env['CURSOR_API_KEY'] = GrokBot('cursor-cli-auth', self.credentials_file, env=self.env).key()
        # Resolve once here; the isolated copy receives the concrete path so its
        # command line and version probe use exactly the same executable.
        isolated = GrokBuild(self.resolve_executable(), env, self.args, sandbox=self.sandbox)
        return CLI.run(isolated, task, cancel, event)

    def parse(self, output):
        try:
            records = [json.loads(line) for line in output.splitlines() if line.strip()]
            result = next((r for r in reversed(records) if isinstance(r, dict) and r.get('type') == 'result'), {})
        except ValueError:
            raise HubError('CLI_FAILED', 'Grok Build 没有返回有效 JSON result') from None
        if (not isinstance(result, dict) or result.get('type') != 'result'
                or result.get('subtype') != 'success' or result.get('is_error') is not False
                or not isinstance(result.get('result'), str) or not result.get('session_id')):
            raise HubError('CLI_FAILED', 'Grok Build 没有返回成功的 result 与会话 ID')
        return {'answer': result['result'], 'session_id': result['session_id']}
