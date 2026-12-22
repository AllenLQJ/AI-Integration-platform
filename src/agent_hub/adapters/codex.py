import json
import os
import re
import subprocess
from pathlib import Path

from ..models import HubError
from ..workspaces import run_safe_git
from .base import CLI, task_tmpdir


_READONLY_PROMPT_CONSTRAINT = (
    '[Hub read_only] 本任务为只读模式：禁止修改任何文件、执行写操作或变更仓库状态。'
    'OS 沙箱未强制执行，请严格遵守只读约束。'
)

_CODEX_WEB_SEARCH_DISABLED_FEATURES = (
    'browser_use',
    'browser_use_external',
    'in_app_browser',
    'computer_use',
    'image_generation',
    'plugins',
    'remote_plugin',
)


def _toml_inline_table(mapping):
    return '{' + ', '.join(f'{json.dumps(k)}={json.dumps(v)}' for k, v in mapping.items()) + '}'


def _resolve_git_path(base_real, raw_output):
    raw = (raw_output or '').strip()
    if not raw:
        return None
    candidate = Path(raw) if Path(raw).is_absolute() else (Path(base_real) / raw)
    return os.path.realpath(str(candidate))


def _resolve_worktree_git_dirs(workspace, *, mode_label='workspace-write'):
    """Resolve realpath of (git_common_dir, git_dir) via hardened git; fail closed on error."""
    if not workspace or not isinstance(workspace, (str, os.PathLike)):
        raise HubError('SANDBOX_UNAVAILABLE',
                       f'Codex {mode_label} 沙箱需要有效的 workspace 路径以解析 git common dir')
    ws_real = os.path.realpath(str(workspace))
    if not Path(ws_real).is_dir():
        raise HubError('SANDBOX_UNAVAILABLE', f'Codex {mode_label} 沙箱工作区不存在: {ws_real}')
    try:
        common_res = run_safe_git(ws_real, 'rev-parse', '--git-common-dir')
        gitdir_res = run_safe_git(ws_real, 'rev-parse', '--git-dir')
    except (HubError, OSError, subprocess.SubprocessError) as error:
        raise HubError('SANDBOX_UNAVAILABLE',
                       f'Codex {mode_label} 沙箱无法解析 git common dir（失败关闭）: {error}') from None
    if common_res.returncode != 0 or gitdir_res.returncode != 0:
        detail = (common_res.stderr or gitdir_res.stderr or '').strip()
        raise HubError('SANDBOX_UNAVAILABLE',
                       f'Codex {mode_label} 沙箱无法解析 git common dir（失败关闭）: {detail or "not a git repository"}')
    common_real = _resolve_git_path(ws_real, common_res.stdout)
    gitdir_real = _resolve_git_path(ws_real, gitdir_res.stdout)
    if not common_real or not Path(common_real).is_dir():
        raise HubError('SANDBOX_UNAVAILABLE',
                       f'Codex {mode_label} 沙箱解析到的 git common dir 无效: {common_real}')
    if not gitdir_real or not Path(gitdir_real).is_dir():
        raise HubError('SANDBOX_UNAVAILABLE',
                       f'Codex {mode_label} 沙箱解析到的 git dir 无效: {gitdir_real}')
    return common_real, gitdir_real


def _resolve_task_tmp_dir(task):
    """Validate and realpath-normalize an optional per-task exclusive temp dir."""
    raw = task.get('tmp_dir')
    if raw is None:
        return None
    if not isinstance(raw, (str, os.PathLike)) or not str(raw).strip():
        raise HubError('SANDBOX_UNAVAILABLE', 'Codex 沙箱任务临时目录无效')
    tmp_real = os.path.realpath(str(raw))
    if not tmp_real or tmp_real == os.sep or not Path(tmp_real).is_dir():
        raise HubError('SANDBOX_UNAVAILABLE', f'Codex 沙箱任务临时目录不存在或无效: {tmp_real}')
    return tmp_real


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
    - Both sandboxed modes create a dedicated ``0700`` per-task temporary directory
      (via ``task_tmpdir``), point ``TMPDIR``/``TMP``/``TEMP`` to it in the child
      environment, and grant write access ONLY to that directory — never to system
      ``/tmp``, ``:tmpdir``, ``:slash_tmp``, or shared ``$TMPDIR``.
    - ``edit_worktree`` + ``sandbox_mode="workspace-write"``:
      Uses Codex 0.179's named permission profile ``-c default_permissions="hub_ws"``
      with ``:root=read``, workspace realpath=``write``, per-task tmpdir=``write``,
      ``git common dir``=``write``, explicit ``read`` carve-outs on
      ``<common>/hooks``, ``<common>/config``, ``<common>/info``, and
      ``<common>/worktrees``, and ``git dir``=``write`` (when distinct from
      ``common dir``) so ``git add`` / ``git commit`` work while protecting main-repo
      hooks, config, info, and sibling worktrees. Network access is controlled via
      ``permissions.hub_ws.network.enabled`` (default ``false``). Resolution failure
      fails closed with ``SANDBOX_UNAVAILABLE`` and never falls back to
      ``danger-full-access``.
      Known limitations / residual risks:
      - ``:root=read`` allows reading user-readable files such as ``~/.ssh`` and
        ``~/.codex`` credentials.
      - ``<common>/objects`` and ``<common>/refs`` remain writable for ``git commit``;
        Hub mitigates this via host-side ``run_safe_git``, ``ref_integrity``
        (blocking merge on unattributable out-of-branch ref changes), and controller
        SHA-pinned review.
    - ``read_only`` + ``readonly_sandbox="enabled"``:
      Passes ``-c sandbox_mode="read-only"`` with ``-c default_permissions="hub_readonly"``
      granting ``:root=read``, per-task tmpdir=``write``, and explicit ``read`` on
      the workspace realpath and its git dirs, with
      ``permissions.hub_readonly.network.enabled=false``. If the workspace contains
      ``.git`` (file, dir, or symlink) and git dir resolution fails, Hub fails closed
      with ``SANDBOX_UNAVAILABLE`` rather than silently skipping protection.
    """

    quota_pool = 'codex'
    quota_provider = 'codex'

    def _effective_sandbox_mode(self, mode):
        if mode == 'read_only':
            return 'danger-full-access' if self._unsandboxed_readonly() else 'read-only'
        return self.sandbox_mode

    def _effective_network_isolated(self, mode):
        effective = self._effective_sandbox_mode(mode)
        if self.web_search != 'disabled':
            return False
        if effective == 'read-only':
            return True
        if effective == 'workspace-write':
            return not self.network_access
        return False

    def _web_search_note(self):
        if self.web_search == 'disabled':
            return '已禁用内置 web_search 及浏览器/插件类联网特性（web_search=disabled）'
        return '内置 web_search 等工具不受命令沙箱约束（web_search=default，network_isolated=False）'

    def permission_policy(self, mode):
        effective = self._effective_sandbox_mode(mode)
        network_isolated = self._effective_network_isolated(mode)
        workspace = 'git_worktree' if mode == 'edit_worktree' else 'original'
        guard_note = ' ' + self._exec_guard_note()
        web_note = self._web_search_note()
        if effective == 'danger-full-access':
            if mode == 'read_only':
                scope_note = (
                    '无沙箱 read_only：CLI 使用 danger-full-access，写入与网络限制未强制；'
                    f'{web_note}；'
                    '只读约束仅由提示词约束，执行器拥有与用户终端相同的权限，仅用于可信代码'
                )
            elif mode == 'edit_worktree':
                scope_note = f'无沙箱：执行器拥有与用户终端相同的权限（{web_note}），仅用于可信代码'
            else:
                scope_note = (
                    f'无沙箱 {mode}：CLI 使用 danger-full-access，写入与网络限制未强制（{web_note}）；'
                    '执行器拥有与用户终端相同的权限，仅用于可信代码'
                )
            return {'enforced_by': 'none', 'enforced': False,
                    'allows_file_read': True, 'allows_write': True,
                    'allows_commands': True, 'os_sandbox': False,
                    'network_isolated': False,
                    'workspace': workspace,
                    'scope_note': scope_note + guard_note}
        if effective == 'read-only':
            return {'enforced_by': 'codex_sandbox', 'enforced': True,
                    'allows_file_read': True, 'allows_write': False,
                    'allows_commands': True, 'os_sandbox': True,
                    'network_isolated': network_isolated,
                    'workspace': workspace,
                    'scope_note': ('由 Codex 沙箱执行（hub_readonly 只读权限配置）：工作区与 .git 不可写，'
                                   f'仅任务独占 TMPDIR 可写（不放行系统 /tmp 与共享临时目录），命令网络关闭，{web_note}；'
                                   '只读模式下测试若需写 cwd 会失败；'
                                   '已知限制：:root=read 下用户可读的 ~/.ssh、~/.codex 等凭据对任务可读' + guard_note)}
        network_note = '命令网络已开启（network_access=true）' if self.network_access else '命令网络默认关闭'
        return {'enforced_by': 'codex_sandbox', 'enforced': True,
                'allows_file_read': True, 'allows_write': True,
                'allows_commands': True, 'os_sandbox': True,
                'network_isolated': network_isolated,
                'workspace': workspace,
                'scope_note': (f'由 Codex 沙箱执行（hub_ws 权限配置）：仅工作区、任务独占 TMPDIR、'
                               f'worktree git dir 与 git common dir（已排除 hooks/config/info 及其他 worktrees）可写，'
                               f'不放行系统 /tmp 与共享临时目录，{network_note}，{web_note}；'
                               f'已知限制：:root=read 下用户可读的 ~/.ssh、~/.codex 等凭据对任务可读；'
                               f'剩余风险：<common>/objects 与 <common>/refs 仍可写'
                               f'（由 Hub ref_integrity 拦截不可归因分支变更，并由宿主侧安全 git 兜底）' + guard_note)}

    def __init__(self, executable, env=None, windows_sandbox='mxc', model=None, reasoning_effort=None,
                 sandbox_mode='workspace-write', readonly_sandbox='enabled', network_access=False, *,
                 web_search='default', env_passthrough=None, git_guard_dir=None):
        super().__init__(executable, env, env_passthrough=env_passthrough, git_guard_dir=git_guard_dir)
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
        if not isinstance(web_search, str) or web_search not in {'default', 'disabled'}:
            raise HubError('INVALID_CONFIG', 'Codex web_search 必须为 default 或 disabled')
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
        self.web_search = web_search

    def _unsandboxed_readonly(self):
        return self.readonly_sandbox == 'disabled'

    def diagnose(self):
        result = super().diagnose()
        result['sandbox_mode'] = self.sandbox_mode
        result['readonly_sandbox'] = self.readonly_sandbox
        result['network_access'] = self.network_access
        result['web_search'] = self.web_search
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

    def _run_env(self, task):
        env = super()._run_env(task)
        tmp_dir = task.get('tmp_dir')
        if tmp_dir:
            tmp_real = os.path.realpath(str(tmp_dir))
            env['TMPDIR'] = tmp_real
            env['TMP'] = tmp_real
            env['TEMP'] = tmp_real
        return env

    def _run(self, resolved, task, cancel, event):
        if getattr(self, 'container_isolation', None) is not None:
            # Container mode uses --tmpfs /tmp (TMPDIR=/tmp) and does not mount host TMPDIR.
            return super()._run(resolved, task, cancel, event)
        raw_id = str(task.get('id') or '')
        safe_id = re.sub(r'[^A-Za-z0-9_-]+', '', raw_id)[:16]
        prefix = f'hub-task-{safe_id}-' if safe_id else 'hub-task-'
        with task_tmpdir(prefix=prefix) as tmp_dir:
            run_task = dict(task, tmp_dir=tmp_dir)
            return super()._run(resolved, run_task, cancel, event)

    def _readonly_sandbox_args(self, task):
        fs_rules = {
            ':root': 'read',
        }
        tmp_real = _resolve_task_tmp_dir(task)
        if tmp_real:
            fs_rules[tmp_real] = 'write'
        workspace = task.get('workspace')
        if workspace:
            ws_real = os.path.realpath(str(workspace))
            fs_rules[ws_real] = 'read'
            if os.path.lexists(os.path.join(ws_real, '.git')):
                common_real, gitdir_real = _resolve_worktree_git_dirs(ws_real, mode_label='read-only')
                fs_rules[common_real] = 'read'
                fs_rules[gitdir_real] = 'read'
            else:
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
        workspace = task.get('workspace')
        common_real, gitdir_real = _resolve_worktree_git_dirs(workspace, mode_label='workspace-write')
        ws_real = os.path.realpath(str(workspace))
        tmp_real = _resolve_task_tmp_dir(task)
        fs_rules = {
            ':root': 'read',
            ws_real: 'write',
        }
        if tmp_real:
            fs_rules[tmp_real] = 'write'
        fs_rules[common_real] = 'write'
        for protected in ('hooks', 'config', 'info', 'worktrees'):
            lexical = os.path.join(common_real, protected)
            resolved = os.path.realpath(lexical)
            fs_rules[resolved] = 'read'
            if lexical != resolved:
                fs_rules[lexical] = 'read'
        if gitdir_real != common_real:
            fs_rules[gitdir_real] = 'write'
        net_val = 'true' if self.network_access else 'false'
        return [
            '-c', 'default_permissions="hub_ws"',
            '-c', 'permissions.hub_ws.filesystem=' + _toml_inline_table(fs_rules),
            '-c', 'permissions.hub_ws.network.enabled=' + net_val,
        ]

    def command(self, task):
        args = [self.executable, 'exec']
        if task.get('resume_session'):
            args += ['resume']
        policy = self._effective_sandbox_mode(task['mode'])
        args += ['--ignore-user-config', '--ignore-rules', '--skip-git-repo-check', '--json',
                 '-c', 'sandbox_mode=' + json.dumps(policy), '-c', 'approval_policy="never"',
                 '-c', 'features.apps=false']
        if self.web_search == 'disabled':
            args += ['-c', 'web_search="disabled"']
            for feature in _CODEX_WEB_SEARCH_DISABLED_FEATURES:
                args += ['-c', f'features.{feature}=false']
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
        answer, session, completed, usage = [], None, False, None
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get('type') == 'thread.started': session = event.get('thread_id')
            if event.get('type') == 'turn.completed':
                completed = True
                raw_usage = event.get('usage')
                if isinstance(raw_usage, dict):
                    usage = {k: v for k, v in raw_usage.items() if type(v) is int}
            if event.get('type') == 'turn.failed':
                msg = _extract_error_message(event)
                raise HubError('CLI_FAILED', f'Codex turn.failed: {msg}' if msg else 'Codex turn.failed')
            item = event.get('item', {})
            if isinstance(item, dict) and item.get('type') == 'agent_message':
                answer.append(item.get('text', ''))
        if not completed:
            raise HubError('INVALID_OUTPUT', 'Codex 没有返回完成事件')
        parsed = {'answer': '\n'.join(answer), 'session_id': session}
        if usage is not None:
            parsed['usage'] = usage
        return parsed
