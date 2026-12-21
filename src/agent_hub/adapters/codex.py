import json
import os
from .base import CLI
from ..models import HubError


_READONLY_PROMPT_CONSTRAINT = (
    '[Hub read_only] 本任务为只读模式：禁止修改任何文件、执行写操作或变更仓库状态。'
    'OS 沙箱未强制执行，请严格遵守只读约束。'
)


def _extract_error_message(event):
    if not isinstance(event, dict):
        return None
    event_type = event.get('type')
    if event_type == 'turn.failed':
        err = event.get('error')
        if isinstance(err, dict):
            msg = err.get('message')
            if isinstance(msg, str) and msg.strip():
                return msg
    elif event_type == 'error':
        msg = event.get('message')
        if isinstance(msg, str) and msg.strip():
            return msg
    return None


class Codex(CLI):
    def permission_policy(self, mode):
        if mode == 'read_only' and self._unsandboxed_readonly():
            return {'enforced_by': 'none', 'enforced': False,
                    'allows_file_read': True, 'allows_write': True,
                    'allows_commands': True, 'os_sandbox': False,
                    'workspace': 'original',
                    'scope_note': ('无沙箱 read_only：CLI 使用 danger-full-access，写入限制未强制；'
                                   '只读约束仅由提示词约束，执行器拥有与用户终端相同的权限，仅用于可信代码')}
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
                 sandbox_mode='workspace-write', readonly_sandbox='enabled'):
        super().__init__(executable, env)
        if windows_sandbox not in {'mxc', 'elevated', 'unelevated'}:
            raise ValueError('unsupported Windows sandbox')
        if not isinstance(sandbox_mode, str) or sandbox_mode not in {'workspace-write', 'danger-full-access'}:
            raise HubError('INVALID_CONFIG', 'Codex sandbox_mode 必须为 workspace-write 或 danger-full-access')
        if not isinstance(readonly_sandbox, str) or readonly_sandbox not in {'enabled', 'disabled'}:
            raise HubError('INVALID_CONFIG', 'Codex readonly_sandbox 必须为 enabled 或 disabled')
        if readonly_sandbox == 'disabled' and sandbox_mode != 'danger-full-access':
            raise HubError('INVALID_CONFIG',
                           'Codex readonly_sandbox=disabled 仅在 sandbox_mode=danger-full-access 下合法')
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
        self.readonly_sandbox = readonly_sandbox

    def _unsandboxed_readonly(self):
        return self.readonly_sandbox == 'disabled'

    def diagnose(self):
        result = super().diagnose()
        if self.model is not None:
            result['model'] = self.model
        if self.reasoning_effort is not None:
            result['reasoning_effort'] = self.reasoning_effort
        return result

    def _prompt_for_task(self, task):
        prompt = task['prompt']
        if task['mode'] == 'read_only' and self._unsandboxed_readonly():
            return _READONLY_PROMPT_CONSTRAINT + '\n\n' + prompt
        return prompt

    def command(self, task):
        args = [self.executable, 'exec']
        if task.get('resume_session'):
            args += ['resume']
        if task['mode'] == 'read_only' and self._unsandboxed_readonly():
            policy = 'danger-full-access'
        elif task['mode'] == 'read_only':
            policy = 'read-only'
        else:
            policy = self.sandbox_mode
        args += ['--ignore-user-config', '--ignore-rules', '--skip-git-repo-check', '--json',
                 '-c', 'sandbox_mode=' + json.dumps(policy), '-c', 'approval_policy="never"',
                 '-c', 'features.apps=false']
        if self.model is not None:
            args += ['-m', self.model]
        if self.reasoning_effort is not None:
            args += ['-c', 'model_reasoning_effort=' + json.dumps(self.reasoning_effort)]
        if os.name == 'nt':
            args += ['-c', 'windows.sandbox=' + json.dumps(self.windows_sandbox)]
        prompt = self._prompt_for_task(task)
        if task.get('resume_session'):
            return args + ['--', task['resume_session'], prompt]
        return args + ['--', prompt]

    def failure_detail(self, out, err):
        last_turn_failed = None
        last_error = None
        if isinstance(out, str):
            for line in out.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                msg = _extract_error_message(event)
                if msg is None:
                    continue
                if event.get('type') == 'turn.failed':
                    last_turn_failed = msg
                else:
                    last_error = msg
        chosen = last_turn_failed if last_turn_failed is not None else last_error
        if chosen is not None:
            return chosen[:1000]
        return super().failure_detail(out, err)

    def parse(self, output):
        answer, session, completed = [], None, False
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get('type') == 'thread.started': session = event.get('thread_id')
            if event.get('type') == 'turn.completed': completed = True
            if event.get('type') == 'turn.failed':
                msg = _extract_error_message(event)
                raise HubError('CLI_FAILED', f'Codex turn.failed: {msg}' if msg else 'Codex turn.failed')
            item = event.get('item', {})
            if isinstance(item, dict) and item.get('type') == 'agent_message':
                answer.append(item.get('text', ''))
        if not completed:
            raise HubError('INVALID_OUTPUT', 'Codex 没有返回完成事件')
        return {'answer': '\n'.join(answer), 'session_id': session}
