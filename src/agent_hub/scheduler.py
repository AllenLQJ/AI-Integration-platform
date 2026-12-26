"""Scheduling and the execution watchdog, mixed into Service.

Starts queued tasks within the global, per-agent and per-workspace limits, starts
verification and review workers, and watches running executions: lost runner
threads, stalls, and thread diagnostics. State lives on Service (lock, active,
store, adapters, concurrency limits); this module holds only the behaviour.
"""
import json
import logging
import math
import sys
import threading
import time
import traceback
from pathlib import Path
from .models import DEFAULT_PER_AGENT_CONCURRENCY, HubError, TERMINAL, redact
from .quota import adapter_quota_provider
from .store import WORKER_HELD_STATES
from .workspaces import workspace_key


# 执行线程尚未登记进 active 时的误判宽限。active 先于 state=running 写入。
EXECUTION_LOST_GRACE_SECONDS = 5.0
DEFAULT_STALL_WARN_SECONDS = 600.0
DIAGNOSTICS_LIMIT = 8192
EXECUTION_LOST_ERROR = '执行线程已丢失，任务未得到确认的结果；工作区状态不确定'


def _utf8_prefix(text, limit):
    """Cut text to at most `limit` UTF-8 bytes without splitting a codepoint."""
    raw = text.encode('utf-8')
    if len(raw) <= limit:
        return text
    raw = raw[:max(limit, 0)]
    while raw:
        try:
            return raw.decode('utf-8')
        except UnicodeDecodeError:
            raw = raw[:-1]
    return ''


def _bound_diagnostics(parts, limit):
    """Keep the innermost frames whose redacted UTF-8 fits in `limit` bytes."""
    kept = []
    used = 0
    for part in reversed(parts):
        redacted = redact(part)
        size = len(redacted.encode('utf-8'))
        if used + size <= limit:
            kept.append(redacted)
            used += size
            continue
        if not kept:
            kept.append(_utf8_prefix(redacted, limit - used))
        break
    return ''.join(reversed(kept))


def _positive_seconds(value, label):
    if isinstance(value, bool) or type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise HubError('INVALID_CONFIG', f'{label} 必须为正数')
    return float(value)


class SchedulerMixin:
    def schedule(self):
        while not self.stopping.is_set():
            # Clear before discovery, never between discovery and waiting: a
            # notification arriving during a scan must trigger another pass.
            self.scheduler_wakeup.clear()
            try:
                self._dispatch_verification()
                self._dispatch_tasks()
            except Exception:
                logging.getLogger(__name__).exception('任务调度失败，将短暂退避后重试')
                self.stopping.wait(.2)
            # Direct DB writes and crash-recovery fixtures still become visible
            # within one second, without depending on an in-memory notification.
            self.scheduler_wakeup.wait(self._scheduler_delay())

    def busy(self):
        """Runners and verification/review workers still in flight (what a drain waits for).

        Lock-free (len() of a dict is atomic) so /health never queues behind dispatch or a submit.
        """
        return {'running': len(self.active), 'verifying': len(self.verification_active) + len(self.manual_readers)}

    def _dispatch_verification(self):
        """Start verification and auto-rework workers; discovery failures back off without blocking execution."""
        try:
            with self.lock:
                rework_pending = [i for i in self.auto_rework_pending if time.monotonic() >= self.auto_rework_retry_at.get(i, 0)]
                verification_room = len(self.verification_active) < self.concurrency
            # While draining, pending verification stays recorded for the next daemon to pick up.
            pending = (self.verification.pending() + rework_pending
                       if verification_room and time.monotonic() >= self.verification_retry_at
                       and not self.draining.is_set() else [])
            with self.lock:
                # Discovery runs outside this lock. A drain may have begun meanwhile.
                if self.draining.is_set():
                    return
                for ident in pending:
                    if self.stopping.is_set() or len(self.verification_active) >= self.concurrency:
                        break
                    if ident not in self.verification_active:
                        worker = threading.Thread(target=self.verify, args=(
                            ident, ident in self.auto_rework_pending), daemon=True)
                        self.verification_active[ident] = worker
                        try:
                            worker.start()
                        except Exception:
                            self.verification_active.pop(ident, None)
                            raise
        except Exception as error:
            # 全局发现失败退避，执行调度仍继续；可用时记录受影响任务。
            self.verification_retry_at = time.monotonic() + 1
            logging.getLogger(__name__).warning('验收任务发现失败，1 秒后重试', exc_info=True)
            try:
                for task in self.store.list_with_acceptance({'succeeded'}):
                    if self.verification.summary(task)['state'] == 'awaiting_verification':
                        self.store.event(task['id'], 'verification_dispatch_error', {'reason': type(error).__name__})
            except Exception:
                logging.getLogger(__name__).debug('无法记录验收发现失败事件', exc_info=True)

    def _load_stall_warn_seconds(self):
        """Per-executor stall_warn_seconds. Missing key keeps the 600s default."""
        default = DEFAULT_STALL_WARN_SECONDS
        path = self.root / 'config.json'
        if not path.exists():
            return default, {}
        config = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(config, dict):
            raise HubError('INVALID_CONFIG', 'config.json 必须为对象')
        per_agent = {}
        raw = config.get('stall_warn_seconds')
        if isinstance(raw, dict):
            for name, value in raw.items():
                if not isinstance(name, str) or not name:
                    raise HubError('INVALID_CONFIG', 'stall_warn_seconds 的执行器名不正确')
                per_agent[name] = _positive_seconds(value, f'stall_warn_seconds.{name}')
        elif raw is not None:
            default = _positive_seconds(raw, 'stall_warn_seconds')
        agents = config.get('agents') or {}
        if isinstance(agents, dict):
            for name, item in agents.items():
                if not isinstance(item, dict) or 'stall_warn_seconds' not in item:
                    continue
                per_agent[name] = _positive_seconds(
                    item['stall_warn_seconds'], f'agents.{name}.stall_warn_seconds')
        return default, per_agent

    def _stall_threshold(self, task):
        return self.stall_warn_seconds.get(task.get('agent'), self.stall_warn_default)

    def _shares_workspace(self, task):
        """Whether this task may run alongside other readers of the same directory.

        Readers never write the original directory: enforced read-only executors and
        adapters that run read_only in a disposable copy. With shared_read_only=all,
        prompt-only read-only tasks count as readers too.
        """
        if self.shared_read_only == 'off' or task.get('mode') not in {'read_only', 'text_only'}:
            return False
        if task.get('node_id'):
            return False
        if self.shared_read_only == 'all':
            return True
        policy = task.get('permissions') if isinstance(task.get('permissions'), dict) else self.permissions(task)
        if policy.get('enforced') is True and policy.get('allows_write') is False:
            return True
        adapter = self.adapters.get(task.get('agent'))
        inner = getattr(adapter, '_executor', None)
        return task.get('mode') == 'read_only' and bool(
            getattr(adapter, 'readonly_workspace_copy', False) or getattr(inner, 'readonly_workspace_copy', False))

    def _dispatch_tasks(self):
        """Start queued tasks within global, per-agent and per-workspace limits.

        A workspace is held exclusively, or shared by readers (_shares_workspace).
        A writer waiting for readers to finish keeps new readers out, so it cannot starve.
        """
        with self.lock:
            try:
                self._watch_executions()
                # In-flight rows whose runner already left `active` still occupy
                # the workspace until isolation is durable. A failed scan cannot
                # prove that set, so this round starts nothing.
                pending_isolation = self._workspaces_pending_isolation()
            except Exception:
                logging.getLogger(__name__).exception('任务看门狗扫描失败，本轮暂停派发新任务')
                return
            if self.draining.is_set():
                # Queued tasks persist and start under the next daemon.
                return
            from collections import Counter
            used_agents = Counter(a['agent'] for a in self.active.values())
            exclusive = {a['workspace'] for a in self.active.values() if not a.get('shared')} | pending_isolation
            readers = Counter(a['workspace'] for a in self.active.values() if a.get('shared'))
            writer_waiting = set()
            queued = self.store.list({'queued'}) if len(self.active) < self.concurrency else []
            # Skip quarantine lookup when idle or concurrency is already full.
            quarantined = set()
            if queued and len(self.active) < self.concurrency:
                # A verifier reads the completed attempt's files. Keep later
                # writers out until the evidence is durable, without taking a slot.
                readers.update(self.manual_readers.values())
                readers.update(workspace_key(path) for path in self.verification.held_workspaces())
                quarantined = {
                    workspace_key(self._isolation_workspace(t))
                    for t in self.store.list_quarantined()}
            for task in queued:
                if len(self.active) >= self.concurrency:
                    break
                agent = task['agent']
                try:
                    actual_workspace = self._isolation_workspace(task)
                except HubError as err:
                    self.store.finish(task['id'], 'failed', {
                            'error_code': err.code, 'error': str(err)})
                    continue
                workspace_id = workspace_key(actual_workspace)
                if workspace_id in quarantined:
                    self.store.update(task['id'], workspace=actual_workspace, workspace_quarantined=True)
                    self.store.finish(task['id'], 'interrupted', {
                            'error_code': 'WORKSPACE_UNCERTAIN',
                            'error': '工作区旧执行状态不确定，排队任务未启动；请人工核对后使用新工作区'})
                    continue
                if agent not in self.adapters:
                    self.store.finish(task['id'], 'failed', {
                            'error_code': 'AGENT_UNAVAILABLE', 'error': '排队任务的执行器未配置'})
                    continue
                if self._switching_providers and (not task.get('node_id') or task.get('node_id') == self.nodes.local_id):
                    adapter = self.adapters.get(agent)
                    if adapter is not None and getattr(adapter, 'cancel_scope', None) != 'remote_hub_task':
                        provider = adapter_quota_provider(adapter)
                        if provider in self._switching_providers:
                            continue
                shared = self._shares_workspace(task)
                if shared:
                    blocked = workspace_id in exclusive or workspace_id in writer_waiting
                else:
                    blocked = workspace_id in exclusive or readers[workspace_id] > 0
                    if blocked and workspace_id not in exclusive:
                        writer_waiting.add(workspace_id)
                if (used_agents[agent] >= self.per_agent_concurrency.get(agent, DEFAULT_PER_AGENT_CONCURRENCY)
                        or blocked):
                    continue
                cancel = threading.Event()
                worker = threading.Thread(target=self.execute, args=(task, cancel), daemon=True)
                launched_at = time.monotonic()
                # Register active before state=running so a concurrent watch pass
                # cannot treat a task as lost in the gap before the thread exists.
                self.active[task['id']] = dict(agent=agent, workspace=workspace_id, shared=shared,
                                               cancel=cancel, thread=worker, launched_at=launched_at)
                self._watch_launched[task['id']] = launched_at
                used_agents[agent] += 1
                if shared:
                    readers[workspace_id] += 1
                else:
                    exclusive.add(workspace_id)
                try:
                    # The model that actually runs it: cross-family review depends on this, not on later config.
                    self.store.update(task['id'], state='running',
                                      model=getattr(self.adapters[task['agent']], 'model', None))
                    worker.start()
                except Exception:
                    if worker.ident is None:
                        self.active.pop(task['id'], None)
                        if self.store.get(task['id'])['state'] == 'running':
                            self.store.update(task['id'], state='queued')
                        if self.store.get(task['id'])['state'] != 'running':
                            self._clear_watch(task['id'])
                    raise

    def _scheduler_delay(self):
        with self.lock:
            now = time.monotonic()
            deadlines = [self.verification_retry_at, *self.auto_rework_retry_at.values()]
            delays = [deadline - now for deadline in deadlines if deadline > now]
            retry_at = self.verification.next_retry_at
            if retry_at is not None and retry_at > time.time():
                delays.append(retry_at - time.time())
        return min(1.0, *delays) if delays else 1.0

    def _release_execution_slot(self, task):
        with self.lock:
            if self.active.pop(task['id'], None) is not None:
                self.scheduler_wakeup.set()
            try:
                terminal = self.store.get(task['id'])['state'] in TERMINAL
            except HubError:
                terminal = True
            if terminal:
                self._clear_watch(task['id'])

    def _clear_watch(self, task_id):
        self._watch_launched.pop(task_id, None)
        self._stall_warned_at.pop(task_id, None)

    def _watch_executions(self):
        """Caller holds self.lock. Lost runners fail closed; silence only warns.

        Listing in-flight tasks is part of the scan: a failure propagates so
        the dispatcher starts nothing this round.
        """
        running = self.store.list(WORKER_HELD_STATES)
        seen = set()
        for task in running:
            seen.add(task['id'])
            try:
                self._watch_running_task(task['id'])
            except Exception:
                logging.getLogger(__name__).exception('任务看门狗处理失败：%s', task.get('id'))
        for task_id in list(self.active):
            if task_id in seen:
                continue
            try:
                current = self.store.get(task_id)
            except HubError:
                self.active.pop(task_id, None)
                self._clear_watch(task_id)
                continue
            if current['state'] in TERMINAL:
                # 正常收尾已落终态：只清名额，不再改写成 EXECUTION_LOST。
                self._release_execution_slot(current)

    def _watch_running_task(self, task_id):
        current = self.store.get(task_id)
        if current['state'] in TERMINAL:
            self._release_execution_slot(current)
            return
        if current['state'] not in WORKER_HELD_STATES:
            return
        active = self.active.get(task_id)
        if active is not None:
            thread = active.get('thread')
            if self._thread_alive(thread):
                self._warn_if_stalled(current, thread)
                return
            if self._within_start_grace(active, thread):
                return
            self._fail_execution_lost(current, thread)
            return
        if task_id not in self._watch_launched and self._within_unregistered_grace(current):
            return
        self._fail_execution_lost(current, None)

    @staticmethod
    def _thread_alive(thread):
        try:
            return thread is not None and thread.is_alive()
        except Exception:
            return False

    def _within_start_grace(self, active, thread):
        """Thread object is in active but start() has not registered it yet."""
        if getattr(thread, 'ident', None) is not None:
            return False
        launched_at = active.get('launched_at', 0)
        return time.monotonic() - launched_at < self.execution_lost_grace

    def _within_unregistered_grace(self, task):
        updated = task.get('updated')
        if isinstance(updated, bool) or not isinstance(updated, (int, float)):
            return False
        return time.time() - updated < self.execution_lost_grace

    def _fail_execution_lost(self, task, thread):
        evidence = {'error_code': 'EXECUTION_LOST', 'error': EXECUTION_LOST_ERROR}
        try:
            self._record_execution_lost_once(task, thread)
            try:
                self._quarantine_uncertain_workspace(task, 'failed', evidence)
            except Exception:
                self._log_watchdog_failure_once(task, 'quarantine')
                return
            self.store.finish(task['id'], 'failed', evidence)
        finally:
            # The runner is already gone. Keeping its slot blocks every workspace
            # when concurrency is 1; occupancy stays with the in-flight row until
            # isolation is persisted.
            self._release_execution_slot(task)

    def _record_execution_lost_once(self, task, thread):
        """One execution_lost event per task while the loss is still unresolved.

        A failed write is retried on a later pass, but the error is logged once.
        """
        key = (task['id'], 'EXECUTION_LOST')
        if key in self._execution_lost_recorded:
            return
        try:
            self.store.event(task['id'], 'execution_lost', {
                'error_code': 'EXECUTION_LOST',
                'diagnostics': self._thread_diagnostics(thread),
            })
        except Exception:
            self._log_watchdog_failure_once(task, 'execution_lost')
            return
        self._execution_lost_recorded.add(key)

    def _log_watchdog_failure_once(self, task, reason):
        """Same task and reason: one ERROR per unresolved failure, not one per watchdog pass."""
        key = (task.get('id'), reason)
        if key in self._watchdog_failure_logged:
            return
        self._watchdog_failure_logged.add(key)
        logging.getLogger(__name__).exception('任务看门狗处理失败：%s', task.get('id'))

    def _warn_if_stalled(self, task, thread):
        progress_at = self._latest_progress_at(task)
        if progress_at is None:
            return
        threshold = self._stall_threshold(task)
        if time.time() - progress_at <= threshold:
            self._stall_warned_at.pop(task['id'], None)
            return
        now = time.monotonic()
        last = self._stall_warned_at.get(task['id'])
        if last is not None and now - last < threshold:
            return
        self._stall_warned_at[task['id']] = now
        self.store.event(task['id'], 'stalled', {
            'diagnostics': self._thread_diagnostics(thread),
            'idle_seconds': int(time.time() - progress_at),
        })

    def _latest_progress_at(self, task):
        stamps = []
        event_at = self.store.latest_event_timestamp(task['id'])
        if type(event_at) in (int, float):
            stamps.append(event_at)
        stamps.extend(self._log_mtimes(task))
        return max(stamps) if stamps else None

    def _log_mtimes(self, task):
        directories = []
        if isinstance(task.get('log_dir'), str) and task['log_dir']:
            directories.append(Path(task['log_dir']))
        directories.append(self.root / 'logs' / task['id'])
        mtimes = []
        seen = set()
        for directory in directories:
            key = str(directory)
            if key in seen:
                continue
            seen.add(key)
            for name in ('stdout.log', 'stderr.log'):
                try:
                    mtimes.append((directory / name).stat().st_mtime)
                except OSError:
                    continue
        return mtimes

    def _thread_diagnostics(self, thread):
        ident = getattr(thread, 'ident', None) if thread is not None else None
        if ident is not None and self._thread_alive(thread):
            frame = sys._current_frames().get(ident)
            if frame is not None:
                text = _bound_diagnostics(traceback.format_stack(frame), DIAGNOSTICS_LIMIT)
                return text or '无活动线程'
        return _utf8_prefix(redact('无活动线程'), DIAGNOSTICS_LIMIT)
