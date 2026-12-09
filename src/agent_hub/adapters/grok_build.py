"""Grok Build 统一 CLI；执行配置独立于总控的 MCP 配置。"""
import json
import hashlib
import os
import subprocess
import tempfile
from pathlib import Path
from .base import CLI
from ..models import HubError
from ..workspaces import run_safe_git


_FORBIDDEN_ARGS = frozenset({
    '--', '-f', '--force', '--yolo', '--auto-review', '--approve-mcps',
    '--sandbox', '--mode', '--plan', '--add-dir', '--plugin-dir', '--workspace',
    '-w', '--worktree', '--worktree-base', '--skip-worktree-setup',
})


class GrokBuild(CLI):
    def __init__(self, executable, env=None, args=None, credentials_file=None, sandbox='enabled',
                 name='grok_build'):
        super().__init__(executable, env)
        if args is not None and (not isinstance(args, list) or any(not isinstance(v, str) for v in args)):
            raise HubError('INVALID_CONFIG', 'Grok Build args 必须为字符串列表')
        self.args = list(args or [])
        for arg in self.args:
            opt = arg.split('=', 1)[0]
            is_short = opt.startswith('-') and not opt.startswith('--')
            if (opt in _FORBIDDEN_ARGS
                    or (is_short and (opt.startswith('-w')
                                      or (opt[1:].isalpha() and any(ch in opt[1:] for ch in ('f', 'w')))))):
                raise HubError('INVALID_CONFIG',
                               f'Grok Build args 不允许包含 {arg}：批准/沙箱/模式/工作区边界参数由 Hub 配置控制')
        self.credentials_file = credentials_file
        self.name = name
        if not isinstance(sandbox, str) or sandbox not in {'enabled', 'disabled'}:
            raise HubError('INVALID_CONFIG', 'Grok Build sandbox 必须为 enabled 或 disabled')
        self.sandbox = sandbox

    def version_command(self):
        return [self.executable, *self.args, '--version']

    def _allows_sandboxed_shell(self, mode):
        return mode == 'edit_worktree' and self.sandbox == 'enabled'

    def _allows_unsandboxed_shell(self, mode):
        return mode == 'edit_worktree' and self.sandbox == 'disabled'

    @staticmethod
    def _worktree_config_enabled(workspace):
        # Cursor's sandbox lets Shell write .git/worktrees/<name>/config.worktree, which git
        # only reads when extensions.worktreeConfig is on; then Hub's own git calls outside the
        # sandbox would honour task-written config, so keep Shell denied (fail closed).
        try:
            result = run_safe_git(workspace, 'config', '--bool', '--get',
                                  'extensions.worktreeConfig', timeout=10)
        except (HubError, OSError, subprocess.SubprocessError):
            return True
        if result.returncode == 1 and not result.stdout.strip():
            return False
        return result.stdout.strip() != 'false'

    @staticmethod
    def _user_temp_dir():
        # macOS user temp (getconf DARWIN_USER_TEMP_DIR) is writable inside Seatbelt;
        # Python's tempfile falls back to /tmp when TMPDIR is unset, and /tmp is not.
        base = ''
        try:
            base = os.confstr('CS_DARWIN_USER_TEMP_DIR') or ''
        except ValueError:
            # CPython's confstr_names omits this key; Darwin libc still serves 65537.
            try:
                base = os.confstr(65537) or ''
            except (AttributeError, OSError, ValueError):
                base = ''
        except (AttributeError, OSError):
            base = ''
        return base or tempfile.gettempdir()

    @staticmethod
    def _sandboxed_shell_tmpdir(key):
        path = Path(GrokBuild._user_temp_dir()) / 'agent-hub-cursor' / key
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.chmod(0o700)
        return path

    def permission_policy(self, mode):
        if self._allows_unsandboxed_shell(mode):
            return {'enforced_by': 'none', 'enforced': False,
                    'allows_file_read': True, 'allows_write': True,
                    'allows_commands': True, 'os_sandbox': False,
                    'workspace': 'git_worktree',
                    'scope_note': ('无沙箱：允许工作区读写并自动批准 Shell 命令（--force）；'
                                   '已写入 Mcp(*:*)/WebFetch(*) 拒绝规则，但在 --force（无沙箱）下是否生效未经验证，请勿依赖；'
                                   '执行器拥有与用户终端相同的权限，仅用于可信代码')}
        allows_commands = self._allows_sandboxed_shell(mode)
        if allows_commands:
            scope_note = ('可在 Seatbelt 沙箱内于工作区进行文件操作、运行命令并 git commit；Hub 不额外放行任何目录。'
                          'Cursor 内置沙箱拦截 .git 的 config/hooks/info 及其他工作区外普通路径，但允许写 git 对象、'
                          '分支引用（含其他分支）与 .git/worktrees/<name> 元数据，合并前须核对提交 SHA；'
                          '仓库启用 extensions.worktreeConfig 时该任务仍禁止 Shell；禁止 MCP/WebFetch，不自动批准非沙箱命令')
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
        elif task['mode'] != 'edit_worktree':
            raise HubError('UNSUPPORTED_MODE', 'Grok Build 不支持此模式')
        elif self._allows_unsandboxed_shell(task['mode']):
            args += ['--force']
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
        # 本名 grok_build 沿用 mode+workspace，已有会话目录不变；其他实例把名字纳入哈希，避免同工作区串号。
        material = task['mode'] + '\0' + str(workspace)
        if self.name != 'grok_build':
            material = self.name + '\0' + material
        key = hashlib.sha256(material.encode()).hexdigest()
        root = Path(task['log_dir']).parent.parent / 'cursor-executor-config' / key
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        root.chmod(0o700)
        allow = ['Read(' + str(workspace) + '/**)']
        deny = ['Mcp(*:*)', 'WebFetch(*)']
        unsandboxed_shell = self._allows_unsandboxed_shell(task['mode'])
        sandboxed_shell = (not unsandboxed_shell
                           and self._allows_sandboxed_shell(task['mode'])
                           and not self._worktree_config_enabled(workspace))
        if unsandboxed_shell:
            allow += ['Write(' + str(workspace) + '/**)', 'Shell(*)']
        elif sandboxed_shell:
            # Do not add Shell(*) to allow: Cursor CLI treats explicit Shell(*) allow
            # as bypassing Seatbelt writes; leaving Shell out of deny lets --sandbox enabled
            # execute sandboxed shell commands within the workspace without opening .git.
            allow += ['Write(' + str(workspace) + '/**)']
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
        if sandboxed_shell and 'TMPDIR' not in self.env:
            env['TMPDIR'] = str(self._sandboxed_shell_tmpdir(key))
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
