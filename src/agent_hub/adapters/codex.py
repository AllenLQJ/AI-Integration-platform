import json
import os
from .base import CLI
from ..models import HubError


class Codex(CLI):
    def permission_policy(self, mode):
        if mode == 'edit_worktree' and self.sandbox_mode == 'danger-full-access':
            return {'enforced_by': 'none', 'enforced': False,
                    'allows_file_read': True, 'allows_write': True,
                    'allows_commands': True, 'os_sandbox': False,
                    'workspace': 'git_worktree',
                    'scope_note': '无沙箱：执行器拥有与用户终端相同的权限，仅用于可信代码'}
        return {'enforced_by': 'codex_sandbox', 'enforced': True,
                'allows_file_read': True, 'allows_write': mode == 'edit_worktree',
                'allows_commands': True, 'os_sandbox': True,
                'workspace': 'git_worktree' if mode == 'edit_worktree' else 'original',
                'scope_note': '由 Codex 沙箱执行；写入按沙箱允许目录控制'}

    def __init__(self, executable, env=None, windows_sandbox='mxc', model=None, reasoning_effort=None,
                 sandbox_mode='workspace-write'):
        super().__init__(executable, env)
        if windows_sandbox not in {'mxc', 'elevated', 'unelevated'}:
            raise ValueError('unsupported Windows sandbox')
        if not isinstance(sandbox_mode, str) or sandbox_mode not in {'workspace-write', 'danger-full-access'}:
            raise HubError('INVALID_CONFIG', 'Codex sandbox_mode 必须为 workspace-write 或 danger-full-access')
        if model is not None:
            if (not isinstance(model, str) or not model or model != model.strip()
                    or model.startswith('-')
                    or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in model)):
                raise HubError('INVALID_CONFIG', 'Codex model 必须为不含空白、控制字符或前导连字符的非空字符串')
        if reasoning_effort is not None:
            if (not isinstance(reasoning_effort, str) or not reasoning_effort or reasoning_effort != reasoning_effort.strip()
                    or reasoning_effort.startswith('-')
                    or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in reasoning_effort)):
                raise HubError('INVALID_CONFIG', 'Codex reasoning_effort 必须为不含空白、控制字符或前导连字符的非空字符串')
        self.windows_sandbox = windows_sandbox
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.sandbox_mode = sandbox_mode

    def diagnose(self):
        result = super().diagnose()
        if self.model is not None:
            result['model'] = self.model
        if self.reasoning_effort is not None:
            result['reasoning_effort'] = self.reasoning_effort
        return result

    def command(self, task):
        args = [self.executable, 'exec']
        if task.get('resume_session'):
            args += ['resume']
        policy = 'read-only' if task['mode'] == 'read_only' else self.sandbox_mode
        args += ['--ignore-user-config', '--ignore-rules', '--skip-git-repo-check', '--json',
                 '-c', 'sandbox_mode=' + json.dumps(policy), '-c', 'approval_policy="never"',
                 '-c', 'features.apps=false']
        if self.model is not None:
            args += ['-m', self.model]
        if self.reasoning_effort is not None:
            args += ['-c', 'model_reasoning_effort=' + json.dumps(self.reasoning_effort)]
        if os.name == 'nt':
            args += ['-c', 'windows.sandbox=' + json.dumps(self.windows_sandbox)]
        if task.get('resume_session'):
            return args + ['--', task['resume_session'], task['prompt']]
        return args + ['--', task['prompt']]

    def parse(self, output):
        answer, session, completed = [], None, False
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get('type') == 'thread.started': session = event.get('thread_id')
            if event.get('type') == 'turn.completed': completed = True
            if event.get('type') == 'turn.failed':
                raise HubError('CLI_FAILED', 'Codex turn.failed')
            item = event.get('item', {})
            if item.get('type') == 'agent_message': answer.append(item.get('text', ''))
        if not completed:
            raise HubError('INVALID_OUTPUT', 'Codex 没有返回完成事件')
        return {'answer': '\n'.join(answer), 'session_id': session}
