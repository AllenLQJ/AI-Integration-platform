import contextlib
import glob
import logging
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from ..container import (
    ContainerConfig,
    build_docker_command,
    check_container_runtime,
    container_permission_policy,
    diagnose_container,
    make_container_labels,
    make_container_name,
    stop_container,
)
from ..git_guard import TASK_BRANCH_ENV
from ..models import HubError
from ..processes import SpawnError, environment, run_process


@contextlib.contextmanager
def task_tmpdir(prefix='hub-task-'):
    """Create a 0700 per-task temporary directory and clean it up on exit."""
    path = os.path.realpath(tempfile.mkdtemp(prefix=prefix))
    if os.name != 'nt':
        os.chmod(path, 0o700)
    try:
        yield path
    finally:
        try:
            shutil.rmtree(path)
        except OSError as error:
            logging.getLogger(__name__).warning('清理任务临时目录失败 %s: %s', path, error)


def _mtime(path):
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return None  # file vanished between glob() and stat()


def resolve_executable(spec, env=None):
    """Resolve a configured executable that may change location on upgrade.

    * environment variables (``$VAR`` / ``%VAR%``) and ``~`` are expanded;
    * glob patterns pick the newest matching *file* by modification time, e.g.
      ``%LOCALAPPDATA%/OpenAI/Codex/bin/*/codex.exe``. Tie-break: when mtimes are
      equal the lexicographically greatest path wins (``max`` over ``(mtime, path)``),
      so the choice is deterministic. Files that disappear during the scan are skipped;
    * bare command names (no path separator) are resolved with ``shutil.which``
      against PATH (the adapter's ``env['PATH']`` when given, else the process PATH);
    * anything unresolvable is returned expanded but otherwise unchanged.
    """
    spec = str(spec)
    expanded = os.path.expanduser(os.path.expandvars(spec))
    if glob.has_magic(expanded):
        candidates = []
        for match in glob.glob(expanded):
            if Path(match).is_file():
                mtime = _mtime(match)
                if mtime is not None:
                    candidates.append((mtime, match))
        return max(candidates)[1] if candidates else expanded
    if os.sep not in expanded and '/' not in expanded:
        path = (env or {}).get('PATH')
        found = shutil.which(expanded, path=path) if path else shutil.which(expanded)
        return found or expanded
    return expanded


def executable_available(executable):
    """True only for an existing regular file (directories do not count)."""
    return Path(executable).is_file()


class CLI:
    remote_cancel = True
    capabilities = ['read_only', 'edit_worktree', 'continue']
    default_isolation = 'worktree'
    supported_isolation = ('worktree',)
    quota_pool = None
    quota_provider = None

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        orig_policy = cls.__dict__.get('permission_policy')
        if callable(orig_policy):
            def _wrapped_permission_policy(self, mode, _orig=orig_policy):
                base = _orig(self, mode)
                cfg = getattr(self, 'container_isolation', None)
                if cfg is not None:
                    return container_permission_policy(cfg, mode, base_policy=base)
                return base
            cls.permission_policy = _wrapped_permission_policy

    def __init__(self, executable, env=None, *, env_passthrough=None, git_guard_dir=None, container_isolation=None):
        self._pin = threading.local()
        self.env = env or {}
        self.env_passthrough = tuple(env_passthrough or ())
        self.git_guard_dir = str(git_guard_dir) if git_guard_dir else None
        if container_isolation is not None and not isinstance(container_isolation, ContainerConfig):
            raise HubError('INVALID_CONFIG', 'container_isolation 必须为 ContainerConfig 或 None')
        self.container_isolation = container_isolation
        self.executable = executable

    def _process_env(self, task=None):
        env = environment(self.env, passthrough=self.env_passthrough)
        if self.git_guard_dir and os.name != 'nt' and getattr(self, 'container_isolation', None) is None:
            current_path = env.get('PATH', '')
            parts = [p for p in current_path.split(os.pathsep) if p]
            guard = self.git_guard_dir
            if not parts or parts[0] != guard:
                env['PATH'] = os.pathsep.join([guard, *parts])
            if task is not None:
                env[TASK_BRANCH_ENV] = str(task.get('workspace_branch') or '')
        return env

    def _exec_guard_note(self):
        if self.git_guard_dir and os.name != 'nt':
            return (
                '执行前防护：已强制剔除凭据类环境变量（可通过 env_passthrough 放行）；'
                '已启用 PATH 前置 git 越权拦截（尽力而为，可被绝对路径调用真实 git 绕过，不是安全边界；'
                '无沙箱时无法拦截任意 rm -rf；真正边界为 Codex 沙箱/容器隔离与事后 ref_integrity）。'
            )
        if os.name == 'nt':
            return (
                '执行前防护：已强制剔除凭据类环境变量（可通过 env_passthrough 放行）；'
                'Windows 暂不支持 PATH 前置 git 越权拦截；'
                '无沙箱时无法拦截任意 rm -rf；真正边界为沙箱/容器隔离与事后 ref_integrity。'
            )
        return (
            '执行前防护：已强制剔除凭据类环境变量（可通过 env_passthrough 放行）；'
            'PATH 前置 git 越权拦截未启用；'
            '无沙箱时无法拦截任意 rm -rf；真正边界为 Codex 沙箱/容器隔离与事后 ref_integrity。'
        )

    @property
    def executable(self):
        # Inside run()/diagnose() the path resolved once at entry is reused so the
        # version probe / command line never mix two different upgrades. Outside of
        # them it is re-resolved on every use so a long-running daemon follows upgrades.
        pinned = getattr(self._pin, 'value', None)
        return pinned if pinned is not None else self.resolve_executable()

    def resolve_executable(self):
        return resolve_executable(self.executable_spec, self.env)

    @contextlib.contextmanager
    def pinned_executable(self):
        if getattr(self._pin, 'value', None) is not None:
            yield self._pin.value
            return
        if getattr(self, 'container_isolation', None) is not None:
            self._pin.value = self.executable_spec
        else:
            self._pin.value = self.resolve_executable()
        try:
            yield self._pin.value
        finally:
            self._pin.value = None

    def unavailable(self, resolved, reason=None):
        message = '\u6267\u884c\u5668\u8def\u5f84\u4e0d\u53ef\u7528: spec=' + self.executable_spec + ', resolved=' + str(resolved)
        if reason:
            message += ' (' + str(reason) + ')'
        return HubError('AGENT_UNAVAILABLE', message,
                        {'executable_spec': self.executable_spec, 'resolved_executable': str(resolved)})

    @executable.setter
    def executable(self, value):
        self.executable_spec = str(value)

    def permission_policy(self, mode):
        base = {'enforced_by': 'unknown', 'enforced': False, 'allows_write': None, 'network_isolated': False}
        cfg = getattr(self, 'container_isolation', None)
        if cfg is not None:
            return container_permission_policy(cfg, mode, base_policy=base)
        return base

    def version_command(self):
        return [self.executable, '--version']

    def diagnose(self):
        with self.pinned_executable() as resolved:
            result = self._diagnose(resolved)
        if isinstance(getattr(self, 'model', None), str):
            result['model'] = self.model
        return result

    def _diagnose(self, resolved):
        cfg = getattr(self, 'container_isolation', None)
        if cfg is not None:
            container_diag = diagnose_container(cfg)
            return {
                'available': container_diag['available'],
                'version': None,
                'platform': os.name,
                'executable_spec': self.executable_spec,
                'resolved_executable': self.executable_spec,
                'authentication': '容器模式：仅按 extra_ro_mounts 挂载认证目录；默认不挂载宿主机家目录',
                'capabilities': self.capabilities,
                'isolation': 'container',
                'container': container_diag,
                'permissions': {mode: self.permission_policy(mode) for mode in self.capabilities if mode != 'continue'},
            }
        exists = executable_available(resolved)
        version = None
        if exists:
            try:
                version = subprocess.run(self.version_command(),
                                         env=environment(self.env, passthrough=self.env_passthrough),
                                         capture_output=True, text=True, timeout=10).stdout.strip()[:100]
            except (OSError, subprocess.TimeoutExpired):
                pass
        return {'available': exists, 'version': version, 'platform': os.name,
                'executable_spec': self.executable_spec, 'resolved_executable': resolved,
                'authentication': '使用 CLI 现有认证；有效性由实际任务确认',
                'capabilities': self.capabilities,
                'permissions': {mode: self.permission_policy(mode) for mode in self.capabilities if mode != 'continue'}}

    def run(self, task, cancel, event):
        with self.pinned_executable() as resolved:
            return self._run(resolved, task, cancel, event)

    def failure_detail(self, out, err):
        return err[-1000:]

    def _run_env(self, task):
        return self._process_env(task)

    def _run_container(self, cfg, task, cancel, event):
        # Fail closed before launching anything; never fall back to host execution.
        runtime_bin = check_container_runtime(cfg)
        session_id = None

        def observed(kind, data):
            nonlocal session_id
            if kind == 'session':
                if data.get('source') != 'cli_init' or session_id is not None:
                    return
                session_id = data['session_id']
            event(kind, data)

        inner_argv = self.command(task)
        container_env = self._process_env(task)
        container_name = make_container_name(task.get('id'))
        expected_labels = make_container_labels(task.get('id'), container_name)
        argv, docker_env = build_docker_command(
            cfg,
            inner_argv,
            task,
            container_env,
            runtime_bin=runtime_bin,
            container_name=container_name,
            explicit_env_keys=self.env.keys(),
        )
        try:
            rc, out, err, logs = run_process(
                argv,
                task['workspace'],
                docker_env,
                cancel,
                task['deadline'],
                task['log_dir'],
                observed,
                allow_hub_events=False,
            )
        except SpawnError as error:
            raise HubError(
                'CONTAINER_UNAVAILABLE',
                f'容器运行时启动失败: {error}',
                {'runtime': cfg.runtime, 'runtime_bin': runtime_bin, 'image': cfg.image},
            ) from error.cause
        except BaseException as exc:
            cleanup = stop_container(
                runtime_bin,
                container_name,
                expected_labels=expected_labels,
            )
            if not cleanup.get('stopped'):
                reason = cleanup.get('reason') or '容器清理失败，无法确认容器已退出'
                try:
                    event('error', {
                        'event': 'container_cleanup_failed',
                        'code': 'CONTAINER_CLEANUP_FAILED',
                        'container_name': container_name,
                        'attempts': cleanup.get('attempts', 0),
                        'reason': reason,
                        'identity_mismatch': bool(cleanup.get('identity_mismatch')),
                        'workspace_quarantined': True,
                    })
                except Exception:
                    pass
                if isinstance(exc, HubError):
                    exc.details['local_process_stopped'] = False
                    exc.details['container_cleanup_failed'] = True
                    exc.details['container_name'] = container_name
                    exc.details['container_cleanup_error'] = reason
                    exc.details['workspace_quarantined'] = True
                    exc.details['workspace_quarantine_reason'] = (
                        f'容器清理失败（{reason}），已隔离工作区以防残留容器继续写入'
                    )
            raise
        if rc:
            raise HubError('CLI_FAILED', '执行器退出码 ' + str(rc) + ': ' + self.failure_detail(out, err),
                           {'exit_code': rc, 'artifacts': {'logs': logs}})
        try:
            result = self.parse(out)
        except HubError as error:
            error.details.update(exit_code=rc, artifacts={'logs': logs})
            raise
        result['session_id'] = session_id
        if 'blocked by policy' in err or 'Failed to write' in err or 'Failed to delete' in err:
            result['warnings'] = ['执行日志包含工具失败，请检查差异和日志；CLI 回合结束不等于任务目标已完成']
        if logs.get('stderr_truncated'):
            result.setdefault('warnings', []).append('stderr 返回内容已截断，完整已采集记录见任务日志')
        result.update(exit_code=rc, artifacts={'logs': logs})
        return result

    def _run(self, resolved, task, cancel, event):
        cfg = getattr(self, 'container_isolation', None)
        if cfg is not None:
            return self._run_container(cfg, task, cancel, event)
        if not executable_available(resolved):
            raise self.unavailable(resolved, 'not found')
        session_id = None
        def observed(kind, data):
            nonlocal session_id
            if kind == 'session':
                if data.get('source') != 'cli_init' or session_id is not None:
                    return
                session_id = data['session_id']
            event(kind, data)
        argv = self.command(task)
        try:
            rc, out, err, logs = run_process(argv, task['workspace'], self._run_env(task),
                                           cancel, task['deadline'], task['log_dir'], observed, allow_hub_events=False)
        except SpawnError as error:
            # Only process creation is mapped (file vanished mid-upgrade, not executable,
            # bad format; OSError or Windows pywintypes.error). Log-dir / workspace / log IO
            # failures propagate with their own codes.
            raise self.unavailable(resolved, str(error)) from error.cause
        if rc:
            raise HubError('CLI_FAILED', '执行器退出码 ' + str(rc) + ': ' + self.failure_detail(out, err),
                           {'exit_code': rc, 'artifacts': {'logs': logs}})
        try: result = self.parse(out)
        except HubError as error:
            error.details.update(exit_code=rc, artifacts={'logs': logs})
            raise
        # Final result records cannot replace the stdout initialization session.
        result['session_id'] = session_id
        if 'blocked by policy' in err or 'Failed to write' in err or 'Failed to delete' in err:
            result['warnings'] = ['执行日志包含工具失败，请检查差异和日志；CLI 回合结束不等于任务目标已完成']
        if logs.get('stderr_truncated'):
            result.setdefault('warnings', []).append('stderr 返回内容已截断，完整已采集记录见任务日志')
        result.update(exit_code=rc, artifacts={'logs': logs})
        return result
