import inspect
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.client import HTTPException
from urllib.parse import urlsplit
from pathlib import Path
from .config import data_dir, private_dir
from .launch_agent import start_if_installed
from .models import TERMINAL, HubError
from .quota import QUOTA_POOLS

# Variables that belong to the agent session which happened to start the daemon. The
# daemon outlives that session: it must not keep the session's tokens, and hosts such
# as Orca treat any process holding a session's spawn token as that session still alive.
# Executors never see these either way (processes.environment() is an allowlist).
SESSION_ENV_PREFIXES = ('CLAUDE', 'ORCA_', 'CODEX_', 'ANTIGRAVITY_')
SESSION_ENV_NAMES = frozenset({'AI_AGENT'})


def daemon_environment(environ=None):
    environ = os.environ if environ is None else environ
    return {key: value for key, value in environ.items()
            if key.upper() not in SESSION_ENV_NAMES and not key.upper().startswith(SESSION_ENV_PREFIXES)}


def _http_error_to_hub_error(exc):
    """Convert an urllib HTTPError into a HubError, preserving daemon JSON error payloads."""
    try:
        raw = exc.read()
    except OSError:
        raw = b''
    text = raw.decode('utf-8', 'replace') if isinstance(raw, (bytes, bytearray)) else str(raw or '')
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get('error'), dict):
        err = payload['error']
        code, message = err.get('code'), err.get('message')
        if isinstance(code, str) and code and isinstance(message, str):
            return HubError(code, message, err.get('details'))
    snippet = text.strip()[:200]
    detail = f'HTTP {exc.code}: {snippet}' if snippet else f'HTTP {exc.code}'
    return HubError('HTTP_ERROR', detail)


class Client:
    def __init__(self, root=None):
        self.root = Path(root) if root else data_dir()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def request(self, path, body=None, timeout=15, *, expected_pid=None):
        connection = json.loads((self.root / 'connection.json').read_text(encoding='utf-8'))
        if expected_pid is not None and connection.get('pid') != expected_pid:
            raise HubError('DAEMON_CHANGED', '后台实例已变化，未发送原实例的停止请求')
        url = connection['url']
        parsed = urlsplit(url)
        if (parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or not parsed.port
                or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
            raise HubError('INVALID_CONNECTION', '服务地址必须为回环地址')
        request = urllib.request.Request(url + path,
                         data=json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None,
                         headers={'Authorization': 'Bearer ' + connection['token'], 'Content-Type': 'application/json'})
        with self.opener.open(request, timeout=timeout) as response: return json.load(response)
    def ensure(self, timeout=None):
        ensure_deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        if ensure_deadline is not None:
            remaining = ensure_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('health check timed out')
            health_timeout = min(15.0, remaining)
        else:
            health_timeout = 15
        try:
            if self.request('/health', timeout=health_timeout).get('ok'): return
        except (OSError, ValueError) as exc:
            if ensure_deadline is not None and (_is_transport_timeout(exc) or time.monotonic() >= ensure_deadline):
                raise TimeoutError('health check timed out') from exc
        if ensure_deadline is not None and time.monotonic() >= ensure_deadline:
            raise TimeoutError('health check timed out')
        private_dir(self.root)
        argv = [sys.executable, '-m', 'agent_hub', 'daemon', '--data-dir', str(self.root)]
        budget = 8 if ensure_deadline is None else max(.001, ensure_deadline - time.monotonic())
        if start_if_installed(self.root, budget):
            pass  # launchd owns this worker. Wait for the same /health check below.
        elif os.name == 'nt':
            # WMI creates the daemon outside the MCP client's kill-on-close Job Object.
            # DETACHED_PROCESS alone still inherits that job and is insufficient.
            import pythoncom
            import win32com.client
            pythoncom.CoInitialize()
            try:
                wmi = win32com.client.GetObject('winmgmts:root/cimv2')
                startup = wmi.Get('Win32_ProcessStartup').SpawnInstance_()
                startup.ShowWindow = 0
                process_class = wmi.Get('Win32_Process')
                parameters = process_class.Methods_('Create').InParameters.SpawnInstance_()
                parameters.Properties_('CommandLine').Value = subprocess.list2cmdline(argv)
                parameters.Properties_('ProcessStartupInformation').Value = startup
                response = wmi.ExecMethod('Win32_Process', 'Create', parameters)
                return_code = response.Properties_('ReturnValue').Value
                if return_code:
                    raise HubError('DAEMON_UNAVAILABLE', 'Windows 后台进程创建失败')
                response = parameters = process_class = startup = wmi = None
            finally: pythoncom.CoUninitialize()
        else:
            log = (self.root / 'daemon.log').open('ab')
            try:
                process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                           env=daemon_environment(), start_new_session=True, close_fds=True)
                # Retain the handle while this frontend lives; daemon itself outlives it.
                self._process = process
            finally: log.close()
        for _ in range(100):
            if ensure_deadline is not None:
                remaining = ensure_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('daemon startup timed out')
                time.sleep(min(.1, remaining))
                remaining = ensure_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('daemon startup timed out')
                health_timeout = min(15.0, remaining)
            else:
                time.sleep(.1)
                health_timeout = 15
            try:
                if self.request('/health', timeout=health_timeout).get('ok'): return
            except (OSError, ValueError) as exc:
                if ensure_deadline is not None and (_is_transport_timeout(exc) or time.monotonic() >= ensure_deadline):
                    raise TimeoutError('daemon startup timed out') from exc
        if ensure_deadline is not None and time.monotonic() >= ensure_deadline:
            raise TimeoutError('daemon startup timed out')
        message = '后台服务未启动，请检查私有目录中的 daemon.log'
        try: tail = (self.root / 'daemon.log').read_bytes()[-2000:].decode('utf-8', 'replace').strip()
        except OSError: tail = ''
        if tail: message += '\n--- daemon.log (末尾) ---\n' + tail
        raise HubError('DAEMON_UNAVAILABLE', message)
    def call(self, tool, arguments=None, timeout=None):
        # Mutating calls are never automatically retried after uncertain transport errors.
        # reconcile_task probe deadline is up to 24s; HTTP timeout must exceed the service bound.
        if timeout is None:
            self.ensure()
            if tool in {'submit_task', 'continue_task', 'switch_executor'}:
                req_timeout = 60
            elif tool == 'reconcile_task':
                req_timeout = 45
            else:
                req_timeout = 15
        else:
            call_deadline = time.monotonic() + max(0.0, timeout)
            self.ensure(timeout=timeout)
            remaining = call_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('RPC timeout budget exhausted')
            req_timeout = remaining
        try:
            response = self.request('/rpc', {'tool': tool, 'arguments': arguments or {}}, timeout=req_timeout)
        except urllib.error.HTTPError as exc:
            raise _http_error_to_hub_error(exc) from None
        except OSError as exc:
            if timeout is not None and (_is_transport_timeout(exc) or time.monotonic() >= call_deadline):
                raise TimeoutError('RPC timed out') from exc
            raise
        if 'error' in response:
            raise HubError(response['error']['code'], response['error']['message'], response['error'].get('details'))
        return response['result']
    def stop(self, drain=False, timeout_seconds=3600, poll=.5):
        """Stop the daemon. drain=True waits for running work and returns once it has exited.

        A drain that times out leaves the daemon running and raises DRAIN_TIMEOUT.
        """
        if not drain:
            return self.request('/shutdown', {})
        pid = self._connection_pid(strict=True)
        if pid is None:
            raise HubError('DAEMON_UNAVAILABLE', '没有正在运行的后台服务')
        return self._drain(pid, timeout_seconds, poll)

    def _drain(self, pid, timeout_seconds, poll=.5):
        started = time.monotonic()
        try:
            reply = self.request('/shutdown', {'drain': True, 'timeout_seconds': timeout_seconds},
                                 expected_pid=pid)
        except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
            raise HubError('DAEMON_UNAVAILABLE', '未能确认排空请求，请核对后台服务状态') from exc
        if not isinstance(reply, dict) or not reply.get('ok') or not reply.get('draining'):
            raise HubError('DAEMON_UNAVAILABLE', '后台未确认排空请求')
        # Keep polling through brief outages. Give cleanup 120 s from the last
        # healthy response, bounded overall even if the daemon stays draining.
        silence_deadline = time.monotonic() + 120
        deadline = silence_deadline + timeout_seconds
        while True:
            same = self._connection_pid() == pid
            if not same and self._process_exited(pid):
                break
            remaining = min(deadline, silence_deadline) - time.monotonic()
            if remaining <= 0:
                raise HubError('STOP_TIMEOUT', '未确认旧后台进程退出，请核对服务状态', {'pid': pid})
            time.sleep(min(poll, remaining))
            if not same:
                continue  # connection.json is removed just before process exit
            try:
                health = self.request('/health', timeout=min(5, remaining))
            except (OSError, HTTPException, ValueError, KeyError, TypeError):
                continue
            if not isinstance(health, dict) or not health.get('ok') or health.get('pid', pid) != pid:
                continue
            if health.get('draining') is False:
                raise HubError('DRAIN_TIMEOUT', '排空超时：仍有在途工作，服务继续运行',
                               {k: health.get(k) for k in ('running', 'verifying')})
            if health.get('draining') is True:
                silence_deadline = time.monotonic() + 120
        return dict(reply, stopped=True, waited_seconds=round(time.monotonic() - started, 1))

    def restart(self, timeout_seconds=3600):
        """Drain and stop the running daemon (if any), then start one from the current code."""
        old_pid = self._connection_pid(strict=True)
        if old_pid is not None and not self._process_exited(old_pid):
            result = self._drain(old_pid, timeout_seconds)
        else:
            result = {'stopped': False, 'note': '没有正在运行的后台服务'}
        self.ensure()
        try:
            health = self.request('/health')
        except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
            raise HubError('DAEMON_UNAVAILABLE', '无法确认重启后的后台服务状态') from exc
        pid = health.get('pid') if isinstance(health, dict) else None
        if (type(pid) is not int or pid <= 0 or pid == old_pid or not health.get('ok')
                or health.get('draining') or self._connection_pid() != pid):
            raise HubError('DAEMON_UNAVAILABLE', '未确认新的后台实例已就绪')
        return dict(result, restarted=True, pid=pid, build=health.get('build'))

    def _process_exited(self, pid):
        process = getattr(self, '_process', None)
        if process is not None and process.pid == pid:
            return process.poll() is not None  # also reaps a child we started
        if os.name == 'nt':
            # os.kill(pid, 0) on Windows would terminate the process.
            import win32api, win32con, win32event
            try:
                handle = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
            except win32api.error as exc:
                return exc.winerror == 87  # ERROR_INVALID_PARAMETER: no such process
            try:
                return win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_OBJECT_0
            finally:
                handle.Close()
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False  # not evidence of exit
        # Another live frontend may own the child and not have called wait().
        # A zombie has exited and released the instance lock but still has a PID.
        try:
            if sys.platform.startswith('linux'):
                stat = Path(f'/proc/{pid}/stat').read_bytes()
                return stat.rpartition(b') ')[2].startswith(b'Z ')
            state = subprocess.check_output(
                ['/bin/ps', '-p', str(pid), '-o', 'stat='], timeout=1, env={'LC_ALL': 'C'},
                stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return state.strip().startswith(b'Z')
        except (OSError, subprocess.SubprocessError):
            return False  # unavailable process status is not evidence of exit

    def _connection_pid(self, *, strict=False):
        try:
            pid = json.loads((self.root / 'connection.json').read_text(encoding='utf-8')).get('pid')
            if type(pid) is not int or not 0 < pid <= 2**31 - 1:
                raise ValueError('invalid pid')
            return pid
        except FileNotFoundError:
            return None
        except (OSError, ValueError, AttributeError) as exc:
            if strict:
                raise HubError('INVALID_CONNECTION', '无法确认后台实例 PID') from exc
            return None

    def create_work_item(self, request_id, title='工作项', acceptance=None):
        """Create a stable collaboration container; prefer this before dispatch.

        acceptance templates: software_dashboard_acceptance() / conversation_acceptance()
        from agent_hub.work_items (tests+ui+review content_review, or policy=no_extra).
        """
        args = dict(request_id=request_id, title=title)
        if acceptance is not None:
            args['acceptance'] = acceptance
        return self.call('create_work_item', args)

    def work_item(self, work_item_id, controller_id=None, controller_epoch=None):
        """Bind work_item_id so dispatch/review/rework always carry the same container."""
        return WorkItemClient(self, work_item_id, controller_id=controller_id, controller_epoch=controller_epoch)

    @staticmethod
    def software_dashboard_acceptance():
        from .work_items import software_dashboard_acceptance
        return software_dashboard_acceptance()

    @staticmethod
    def conversation_acceptance():
        from .work_items import conversation_acceptance
        return conversation_acceptance()


class WorkItemClient:
    """Controller helper: bind work_item_id; never infers chat identity."""

    def __init__(self, client, work_item_id, controller_id=None, controller_epoch=None):
        if not isinstance(work_item_id, str) or not work_item_id:
            raise HubError('INVALID_ARGUMENT', 'work_item_id 需要非空字符串')
        self.client = client
        self.work_item_id = work_item_id
        self.controller_id = controller_id
        self.controller_epoch = controller_epoch

    def _lease(self, arguments):
        args = dict(arguments)
        if self.controller_id is not None:
            args['controller_id'] = self.controller_id
        if self.controller_epoch is not None:
            args['controller_epoch'] = self.controller_epoch
        return args

    def dispatch(self, request_id, agent, prompt, cwd, mode, timeout_seconds=1800,
                 relation='development', related_task_id=None, **extra):
        args = self._lease(dict(request_id=request_id, agent=agent, prompt=prompt, cwd=cwd, mode=mode,
                                timeout_seconds=timeout_seconds, work_item_id=self.work_item_id,
                                relation=relation))
        args.update(extra)
        if related_task_id is not None:
            args['related_task_id'] = related_task_id
        return self.client.call('submit_task', args)

    def review(self, request_id, agent, prompt, cwd, related_task_id, mode='text_only',
               timeout_seconds=1800, **extra):
        return self.dispatch(request_id, agent, prompt, cwd, mode, timeout_seconds,
                             relation='review', related_task_id=related_task_id, **extra)

    def rework(self, request_id, agent, prompt, cwd, related_task_id, mode='edit_worktree',
               timeout_seconds=1800, **extra):
        return self.dispatch(request_id, agent, prompt, cwd, mode, timeout_seconds,
                             relation='rework', related_task_id=related_task_id, **extra)

    def link(self, request_id, task_id, relation='linked', related_task_id=None):
        args = self._lease(dict(request_id=request_id, work_item_id=self.work_item_id,
                                task_id=task_id, relation=relation))
        if related_task_id is not None:
            args['related_task_id'] = related_task_id
        return self.client.call('link_task', args)

    def reconcile(self, request_id, task_id):
        return self.client.call('reconcile_task', self._lease(dict(request_id=request_id, task_id=task_id)))


def _supports_timeout_arg(call_fn):
    try:
        params = inspect.signature(call_fn).parameters
    except (TypeError, ValueError):
        return False
    return 'timeout' in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _call_rpc(client, tool, arguments, timeout, pass_timeout):
    if pass_timeout:
        return client.call(tool, arguments, timeout=timeout)
    return client.call(tool, arguments)


_FINAL_COLLECT_GRACE_SECONDS = 0.5


def _is_transport_timeout(exc):
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError):
        return True
    if isinstance(exc, HubError) and isinstance(exc.details, dict) and exc.details.get('transport_timeout') is True:
        return True
    return False


def _apply_task_info(status, ident, info):
    if not isinstance(info, dict):
        raise HubError('INVALID_RESPONSE', 'get_task 返回格式不正确')
    state = info.get('state')
    needs_user = bool(info.get('needs_user')) or state == 'waiting_for_user'
    status[ident].update(state=state, needs_user=needs_user)


def _apply_wait_snapshot(cursors, status, ident, snapshot):
    if not isinstance(snapshot, dict):
        raise HubError('INVALID_RESPONSE', 'wait_for_task 返回格式不正确')
    if type(snapshot.get('next_seq')) is int:
        cursors[ident] = snapshot['next_seq']
    state = snapshot.get('state')
    needs_user = bool(snapshot.get('needs_user')) or state == 'waiting_for_user'
    status[ident].update(state=state, needs_user=needs_user)


def _collect_non_terminal(client, task_ids, cursors, status, clock, pass_timeout,
                          start_after=None, grace_seconds=_FINAL_COLLECT_GRACE_SECONDS):
    pending = [i for i in task_ids if status[i]['state'] not in TERMINAL]
    if not pending:
        return
    if start_after in pending:
        pos = pending.index(start_after)
        order = pending[pos + 1:] + pending[:pos + 1]
    else:
        order = pending
    collect_deadline = clock() + grace_seconds
    for ident in order:
        remaining = collect_deadline - clock()
        if remaining <= 0:
            break
        http_timeout = min(15.0, remaining)
        try:
            snapshot = _call_rpc(
                client,
                'wait_for_task',
                {'task_id': ident, 'after_seq': cursors[ident], 'timeout_seconds': 0},
                http_timeout,
                pass_timeout,
            )
        except (TimeoutError, urllib.error.URLError, HubError) as exc:
            if _is_transport_timeout(exc):
                break
            raise
        _apply_wait_snapshot(cursors, status, ident, snapshot)


def _resolve_outcome(task_ids, status):
    tasks = [status[i] for i in task_ids]
    if any(t['needs_user'] for t in tasks):
        return 'needs_user', tasks
    if all(t['state'] in TERMINAL for t in tasks):
        return 'done', tasks
    return 'timeout', tasks


def _finalize_wait(client, task_ids, cursors, status, clock, pass_timeout, start_after=None):
    _collect_non_terminal(client, task_ids, cursors, status, clock, pass_timeout,
                          start_after=start_after)
    return _resolve_outcome(task_ids, status)


def wait_for_tasks(client, task_ids, timeout_seconds, clock=None):
    """Block until every task is terminal, any task needs the user, or the deadline passes.

    For background shells: one process replaces a controller polling
    wait_for_task (10 s per call). Only incremental events are fetched.
    Multiple tasks are validated up front via get_task and then polled in
    single-threaded short slices so deadlines and priorities are enforced
    without lingering threads.
    Returns (outcome, tasks) with outcome 'done' | 'needs_user' | 'timeout'
    (priority: needs_user > timeout > done).
    """
    if clock is None:
        clock = time.monotonic
    deadline = clock() + timeout_seconds
    cursors = {ident: 0 for ident in task_ids}
    status = {ident: {'task_id': ident, 'state': None, 'needs_user': False} for ident in task_ids}
    if not task_ids:
        return 'done', []
    pass_timeout = _supports_timeout_arg(client.call)

    if len(task_ids) == 1:
        ident = task_ids[0]
        while status[ident]['state'] not in TERMINAL:
            remaining = deadline - clock()
            if remaining <= 0:
                return _finalize_wait(client, task_ids, cursors, status, clock, pass_timeout)
            response_margin = min(1.0, remaining * 0.2)
            slice_seconds = min(10.0, max(0.0, remaining - response_margin))
            http_timeout = min(15.0, remaining)
            try:
                snapshot = _call_rpc(
                    client,
                    'wait_for_task',
                    {'task_id': ident, 'after_seq': cursors[ident], 'timeout_seconds': slice_seconds},
                    http_timeout,
                    pass_timeout,
                )
            except (TimeoutError, urllib.error.URLError, HubError) as exc:
                if _is_transport_timeout(exc):
                    return _finalize_wait(client, task_ids, cursors, status, clock, pass_timeout)
                raise
            _apply_wait_snapshot(cursors, status, ident, snapshot)
            if status[ident]['needs_user']:
                return 'needs_user', [status[ident]]
        return 'done', [status[ident]]

    # Validate existence of all tasks up front so a missing ID is never masked
    # by another task's needs_user or terminal state.
    for ident in task_ids:
        remaining = deadline - clock()
        if remaining <= 0:
            return _resolve_outcome(task_ids, status)
        http_timeout = min(15.0, remaining)
        try:
            info = _call_rpc(client, 'get_task', {'task_id': ident}, http_timeout, pass_timeout)
        except (TimeoutError, urllib.error.URLError, HubError) as exc:
            if _is_transport_timeout(exc):
                return _resolve_outcome(task_ids, status)
            raise
        _apply_task_info(status, ident, info)

    while True:
        if any(status[i]['needs_user'] for i in task_ids):
            return _finalize_wait(client, task_ids, cursors, status, clock, pass_timeout)
        pending = [i for i in task_ids if status[i]['state'] not in TERMINAL]
        if not pending:
            return 'done', [status[i] for i in task_ids]
        if deadline - clock() <= 0:
            return _finalize_wait(client, task_ids, cursors, status, clock, pass_timeout)

        for idx, ident in enumerate(pending):
            remaining = deadline - clock()
            if remaining <= 0:
                return _finalize_wait(client, task_ids, cursors, status, clock, pass_timeout,
                                      start_after=pending[idx - 1] if idx > 0 else None)
            left_in_round = len(pending) - idx
            response_margin = min(1.0, remaining * 0.2)
            slice_seconds = max(0.0, min(2.0, remaining / left_in_round, remaining - response_margin))
            http_timeout = min(15.0, remaining)
            try:
                snapshot = _call_rpc(
                    client,
                    'wait_for_task',
                    {'task_id': ident, 'after_seq': cursors[ident], 'timeout_seconds': slice_seconds},
                    http_timeout,
                    pass_timeout,
                )
            except (TimeoutError, urllib.error.URLError, HubError) as exc:
                if _is_transport_timeout(exc):
                    return _finalize_wait(client, task_ids, cursors, status, clock, pass_timeout,
                                          start_after=ident)
                raise
            _apply_wait_snapshot(cursors, status, ident, snapshot)
            if status[ident]['needs_user']:
                return _finalize_wait(client, task_ids, cursors, status, clock, pass_timeout,
                                      start_after=ident)


QUOTA_POLL_SECONDS = 300
QUOTA_UNREADABLE_POLL_SECONDS = 60
# Longer than the source's own refresh interval (about 5 minutes), which also covers
# the gap right after a reset when only expired windows are available.
QUOTA_UNREADABLE_GRACE_SECONDS = 900


def _quota_for_target(agents, target):
    """Reading for an executor name or pool ID; None when the Hub reports no quota for it."""
    if target in agents:
        return agents[target].get('quota')
    return next((info['quota'] for info in agents.values()
                 if isinstance(info.get('quota'), dict) and info['quota'].get('pool') == target), None)


def wait_for_quota(client, targets, timeout_seconds, clock=time.monotonic, wall_clock=time.time, sleep=time.sleep):
    """Block until any target (executor or pool) can be dispatched to again.

    Every decision uses a fresh Hub reading: a passed reset time only triggers a re-read,
    because other machines may already have used the new window.
    Returns (outcome, quota by target) with outcome 'ready' | 'timeout' | 'unreadable';
    'unreadable' means some target had no usable reading for the whole grace period.
    """
    deadline = clock() + timeout_seconds
    unreadable_since = {}
    quotas = {}
    while True:
        try:
            agents = client.call('list_agents', {})
        except (HubError, OSError, ValueError):
            agents = None  # e.g. the daemon is restarting
        if agents is None:
            quotas = {t: {'state': 'unknown', 'reason': 'hub_unavailable'} for t in targets}
        else:
            quotas = {t: _quota_for_target(agents, t) for t in targets}
            missing = [t for t in targets if t not in agents and t not in QUOTA_POOLS]
            if missing:
                raise HubError('INVALID_ARGUMENT', '未知的执行器或额度池：' + ', '.join(missing))
        if any(q and (q['state'] in {'normal', 'tight'} or q.get('switchable')) for q in quotas.values()):
            return 'ready', quotas
        if any(q is None for q in quotas.values()):
            return 'unreadable', quotas  # quota checks are off or the executor has no pool
        now = clock()
        for target, quota in quotas.items():
            if quota['state'] == 'unknown':
                unreadable_since.setdefault(target, now)
            else:
                unreadable_since.pop(target, None)
        if any(now - since >= QUOTA_UNREADABLE_GRACE_SECONDS for since in unreadable_since.values()):
            return 'unreadable', quotas
        if now >= deadline:
            return 'timeout', quotas
        delay = QUOTA_UNREADABLE_POLL_SECONDS if unreadable_since else QUOTA_POLL_SECONDS
        for quota in quotas.values():
            try:
                until_reset = datetime.fromisoformat(quota['resets_at']).timestamp() - wall_clock()
            except (KeyError, TypeError, ValueError):
                continue
            if until_reset > 0:
                delay = min(delay, until_reset + 1)
        sleep(min(delay, max(0.0, deadline - now)))
