import json
import os
import subprocess
import tempfile
from pathlib import Path

from ..models import HubError
from ..workspaces import run_safe_git
from .base import CLI


_READONLY_PROMPT_CONSTRAINT = (
    '[Hub read_only] 本任务为只读模式：禁止修改任何文件、执行写操作或变更仓库状态。'
    'OS 沙箱未强制执行，请严格遵守只读约束。'
)


def _toml_inline_table(mapping):
    return '{' + ', '.join(f'{json.dumps(k)}={json.dumps(v)}' for k, v in mapping.items()) + '}'


def _resolve_git_path(base_real, raw_output):
    raw = (raw_output or '').strip()
    if not raw:
        return None
    candidate = Path(raw) if Path(raw).is_absolute() else (Path(base_real) / raw)
    return os.path.realpath(str(candidate))


def _resolve_worktree_git_dirs(workspace):
    """Resolve realpath of (git_common_dir, git_dir) via hardened git; fail closed on error."""
    if not workspace or not isinstance(workspace, (str, os.PathLike)):
        raise HubError('SANDBOX_UNAVAILABLE',
                       'Codex workspace-write 沙箱需要有效的 workspace 路径以解析 git common dir')
    ws_real = os.path.realpath(str(workspace))
    if not Path(ws_real).is_dir():
        raise HubError('SANDBOX_UNAVAILABLE', f'Codex workspace-write 沙箱工作区不存在: {ws_real}')
    try:
        common_res = run_safe_git(ws_real, 'rev-parse', '--git-common-dir')
        gitdir_res = run_safe_git(ws_real, 'rev-parse', '--git-dir')
    except (HubError, OSError, subprocess.SubprocessError) as error:
        raise HubError('SANDBOX_UNAVAILABLE',
                       f'Codex workspace-write 沙箱无法解析 git common dir（失败关闭）: {error}') from None
    if common_res.returncode != 0 or gitdir_res.returncode != 0:
        detail = (common_res.stderr or gitdir_res.stderr or '').strip()
        raise HubError('SANDBOX_UNAVAILABLE',
                       f'Codex workspace-write 沙箱无法解析 git common dir（失败关闭）: {detail or "not a git repository"}')
    common_real = _resolve_git_path(ws_real, common_res.stdout)
    gitdir_real = _resolve_git_path(ws_real, gitdir_res.stdout)
    if not common_real or not Path(common_real).is_dir():
        raise HubError('SANDBOX_UNAVAILABLE',
                       f'Codex workspace-write 沙箱解析到的 git common dir 无效: {common_real}')
    if not gitdir_real or not Path(gitdir_real).is_dir():
        raise HubError('SANDBOX_UNAVAILABLE',
                       f'Codex workspace-write 沙箱解析到的 git dir 无效: {gitdir_real}')
    return common_real, gitdir_real


def _try_resolve_git_dirs(workspace):
    """Best-effort resolution of (git_common_dir, git_dir) for read_only defense-in-depth."""
    if not workspace or not isinstance(workspace, (str, os.PathLike)):
        return None, None
    ws_real = os.path.realpath(str(workspace))
    if not Path(ws_real).is_dir():
        return None, None
    try:
        common_res = run_safe_git(ws_real, 'rev-parse', '--git-common-dir')
        gitdir_res = run_safe_git(ws_real, 'rev-parse', '--git-dir')
    except (HubError, OSError, subprocess.SubprocessError):
        return None, None
    if common_res.returncode != 0 or gitdir_res.returncode != 0:
        return None, None
    return _resolve_git_path(ws_real, common_res.stdout), _resolve_git_path(ws_real, gitdir_res.stdout)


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
    """Codex CLI adapter with OS-sandboxed edit_worktree and read_only modes.

    Sandbox design (verified on codex-cli 0.179):
    - ``edit_worktree`` + ``sandbox_mode="workspace-write"``:
      Resolves the worktree's ``git common dir`` (``git rev-parse --git-common-dir``
      realpath) and ``git dir`` (``git rev-parse --git-dir`` realpath) via hardened
      ``run_safe_git``, plus ``realpath(tempfile.gettempdir())``, and passes them via
      ``-c sandbox_workspace_write.writable_roots=[...]`` (which works on both
      ``codex exec`` and ``codex exec resume``; ``--add-dir`` is unavailable on
      ``resume``). Including ``git dir`` explicitly is required because Codex's
      worktree sandbox otherwise carves out ``<common>/worktrees/<name>`` as
      read-only and blocks ``index.lock`` during ``git add``/``git commit``.
      Network access is disabled by default via
      ``-c sandbox_workspace_write.network_access=false`` (opt-in via
      ``network_access=True``). Resolution failure fails closed with
      ``SANDBOX_UNAVAILABLE`` and never falls back to ``danger-full-access``.
      Residual risk: making ``git common dir`` writable allows a task to modify
      main-repo ``refs``, ``config``, or ``hooks``; Hub mitigates this via
      host-side ``run_safe_git`` (neutralizing hooks/config/filters),
      ``ref_integrity`` (quarantining and blocking merge on out-of-branch ref
      changes), and controller SHA review / pre-push gates.
    - ``read_only`` + ``readonly_sandbox="enabled"``:
      Passes ``-c sandbox_mode="read-only"`` together with Codex 0.179's named
      permission profile ``-c default_permissions="hub_readonly"`` granting
      ``:root=read``, ``:tmpdir=write``, ``:slash_tmp=write`` (and explicit ``read``
      on the workspace realpath and its git dirs if any) with
      ``permissions.hub_readonly.network.enabled=false``. Thus the reviewed cwd
      and its ``.git`` stay non-writable while ``python -m unittest`` using temp
      directories succeeds; tests that write into cwd fail as expected.
    """

    def _effective_sandbox_mode(self, mode):
        if mode == 'read_only':
            return 'danger-full-access' if self._unsandboxed_readonly() else 'read-only'
        return self.sandbox_mode

    def permission_policy(self, mode):
        effective = self._effective_sandbox_mode(mode)
        workspace = 'git_worktree' if mode == 'edit_worktree' else 'original'
        if effective == 'danger-full-access':
            if mode == 'read_only':
                scope_note = (
                    '无沙箱 read_only：CLI 使用 danger-full-access，写入限制未强制；'
                    '只读约束仅由提示词约束，执行器拥有与用户终端相同的权限，仅用于可信代码'
                )
            elif mode == 'edit_worktree':
                scope_note = '无沙箱：执行器拥有与用户终端相同的权限，仅用于可信代码'
            else:
                scope_note = (
                    f'无沙箱 {mode}：CLI 使用 danger-full-access，写入限制未强制；'
                    '执行器拥有与用户终端相同的权限，仅用于可信代码'
                )
            return {'enforced_by': 'none', 'enforced': False,
                    'allows_file_read': True, 'allows_write': True,
                    'allows_commands': True, 'os_sandbox': False,
                    'workspace': workspace,
                    'scope_note': scope_note}
        if effective == 'read-only':
            return {'enforced_by': 'codex_sandbox', 'enforced': True,
                    'allows_file_read': True, 'allows_write': False,
                    'allows_commands': True, 'os_sandbox': True,
                    'workspace': workspace,
                    'scope_note': ('由 Codex 沙箱执行（只读权限配置）：工作区与 .git 不可写，'
                                   '系统临时目录可写，网络关闭；只读模式下测试若需写 cwd 会失败')}
        network_note = '网络已开启（network_access=true）' if self.network_access else '网络默认关闭'
        return {'enforced_by': 'codex_sandbox', 'enforced': True,
                'allows_file_read': True, 'allows_write': True,
                'allows_commands': True, 'os_sandbox': True,
                'workspace': workspace,
                'scope_note': (f'由 Codex 沙箱执行（workspace-write）：仅工作区、worktree 对应 git common dir '
                               f'与系统临时目录可写，{network_note}；剩余风险：git common dir 可写意味着任务可改主仓库 '
                               f'refs/config/hooks（由 Hub ref_integrity 与宿主侧安全 git 兜底）')}

    def __init__(self, executable, env=None, windows_sandbox='mxc', model=None, reasoning_effort=None,
                 sandbox_mode='workspace-write', readonly_sandbox='enabled', network_access=False):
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
        if type(network_access) is not bool:
            raise HubError('INVALID_CONFIG', 'Codex network_access 必须为布尔值')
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
        self.network_access = network_access

    def _unsandboxed_readonly(self):
        return self.readonly_sandbox == 'disabled'

    def diagnose(self):
        result = super().diagnose()
        result['sandbox_mode'] = self.sandbox_mode
        result['readonly_sandbox'] = self.readonly_sandbox
        result['network_access'] = self.network_access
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

    def _readonly_sandbox_args(self, task):
        fs_rules = {
            ':root': 'read',
            ':tmpdir': 'write',
            ':slash_tmp': 'write',
        }
        sys_tmp_real = os.path.realpath(tempfile.gettempdir())
        if sys_tmp_real and sys_tmp_real != os.sep:
            fs_rules[sys_tmp_real] = 'write'
        workspace = task.get('workspace')
        if workspace:
            ws_real = os.path.realpath(str(workspace))
            fs_rules[ws_real] = 'read'
            common_real, gitdir_real = _try_resolve_git_dirs(ws_real)
            if common_real:
                fs_rules[common_real] = 'read'
            if gitdir_real:
                fs_rules[gitdir_real] = 'read'
        return [
            '-c', 'default_permissions="hub_readonly"',
            '-c', 'permissions.hub_readonly.filesystem=' + _toml_inline_table(fs_rules),
            '-c', 'permissions.hub_readonly.network.enabled=false',
        ]

    def _workspace_write_sandbox_args(self, task):
        common_real, gitdir_real = _resolve_worktree_git_dirs(task.get('workspace'))
        sys_tmp_real = os.path.realpath(tempfile.gettempdir())
        writable_roots = list(dict.fromkeys(p for p in (common_real, gitdir_real, sys_tmp_real) if p))
        net_val = 'true' if self.network_access else 'false'
        return [
            '-c', 'sandbox_workspace_write.writable_roots=' + json.dumps(writable_roots),
            '-c', 'sandbox_workspace_write.network_access=' + net_val,
        ]

    def command(self, task):
        args = [self.executable, 'exec']
        if task.get('resume_session'):
            args += ['resume']
        policy = self._effective_sandbox_mode(task['mode'])
        args += ['--ignore-user-config', '--ignore-rules', '--skip-git-repo-check', '--json',
                 '-c', 'sandbox_mode=' + json.dumps(policy), '-c', 'approval_policy="never"',
                 '-c', 'features.apps=false']
        if policy == 'workspace-write':
            args += self._workspace_write_sandbox_args(task)
        elif policy == 'read-only':
            args += self._readonly_sandbox_args(task)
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
