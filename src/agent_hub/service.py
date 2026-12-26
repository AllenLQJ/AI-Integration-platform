import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from pathlib import Path
from .models import DEFAULT_GLOBAL_CONCURRENCY, HubError, TERMINAL, redact
from . import quarantine
from .quota import QUOTA_FLOW_MAX_SECONDS, adapter_quota_pool, adapter_quota_provider, is_quota_error_text
from .store import Store
from .gateway import Gateway, result_fields
from .workspaces import Workspaces, reject_cwd_in_hub_workspaces, validate_base_ref, workspace_key
from .verification import Verification, validate
from .scheduler import EXECUTION_LOST_GRACE_SECONDS, SchedulerMixin
from .work_item_view import compact_work_item
from .workspace_integrity import WorkspaceIntegrityMixin


class _QuotaSwitchNeeded(Exception):
    """Raised by submit() under its locks; plan is None while another request is switching."""

    def __init__(self, plan, quota_status, mode):
        super().__init__(plan.pool if plan is not None else 'switching')
        self.plan = plan
        self.quota_status = quota_status
        self.mode = mode


class Service(SchedulerMixin, WorkspaceIntegrityMixin):
    def __init__(self, data_dir, adapters, concurrency=DEFAULT_GLOBAL_CONCURRENCY, per_agent_concurrency=None,
                 shared_read_only='safe', quota_manager=None):
        self.root = Path(data_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        # Set by the daemon at start-up (build_info.capture): the code this process loaded.
        self.build = None
        from .config import quick_check_options, ref_integrity_options, verification_options
        verification_config = verification_options(self.root)
        self.controller_ref_prefixes = ref_integrity_options(self.root)['controller_ref_prefixes']
        self.quick_check_config = quick_check_options(self.root)
        self.stall_warn_default, self.stall_warn_seconds = self._load_stall_warn_seconds()
        self.store = Store(self.root / 'tasks.db')
        self.event_condition = self.store.event_condition
        self.store.reuse_connections()
        self.gateway = Gateway(self.root, self.store)
        self.stopping = threading.Event()
        # Drain: running work finishes, queued tasks wait for the next daemon (see daemon.drain).
        self.draining = threading.Event()
        self.scheduler_wakeup = threading.Event()
        self.verification = Verification(self.store, self.gateway, self.stopping, notify=self.scheduler_wakeup.set)
        for key, attribute in {'max_files': 'max_files', 'max_bytes': 'max_total_bytes',
                               'max_entries': 'max_entries', 'max_seconds': 'max_scan_seconds'}.items():
            setattr(self.verification, attribute, verification_config[key])
        self.verification_join_seconds = verification_config['join_seconds']
        self.max_auto_rework = verification_config['max_auto_rework']
        self.workspaces = Workspaces(self.root, on_event=self.store.event)
        self.store.recover(self._recover_planned_workspace)
        self.workspaces.cleanup_orphan_partials(records=self.store.list(), on_event=self.store.event)
        self.adapters = adapters
        self.concurrency = concurrency
        self.per_agent_concurrency = dict(per_agent_concurrency or {})
        self.shared_read_only = shared_read_only
        self.quota_manager = quota_manager
        self._quota_switch_lock = threading.Lock()
        self._switching_providers = set()
        self.lock = threading.RLock()
        self.active = {}
        self.execution_lost_grace = EXECUTION_LOST_GRACE_SECONDS
        # close() waits this long in total for cancelled runners (remote ones get longer).
        self.worker_join_seconds = 20
        self.remote_worker_join_seconds = 30
        self._watch_launched = {}
        self._stall_warned_at = {}
        self._execution_lost_recorded = set()
        self._watchdog_failure_logged = set()
        self.verification_active = {}
        self.manual_readers = {}
        self.verification_retry_at = 0
        self.auto_rework_pending = set()
        self.auto_rework_failures = {}
        self.auto_rework_retry_at = {}
        from .nodes import Nodes
        self.nodes = Nodes(self)
        for node in self.nodes.list()['nodes']:
            if node['transport'] == 'ssh':
                for agent_name in node['capabilities']:
                    adapter = self.adapters.get(agent_name)
                    if adapter is not None and getattr(adapter, 'node_id', None) is None:
                        adapter.node_id = node['node_id']
        self.verification.adapters = self.adapters
        from .work_items import WorkItems
        self.work_items = WorkItems(self.store)
        self.recover_auto_rework()
        self._locked_tools = {
            'get_capabilities': self._tool_get_capabilities,
            'get_artifact': self._tool_get_artifact,
            'create_work_item': self._tool_create_work_item,
            'submit_task': self._tool_submit_task,
            'get_task': self._tool_get_task,
            'get_result': self._tool_get_result,
        }
        self.thread = threading.Thread(target=self.schedule, daemon=True)
        self.thread.start()

    # Tools that act on an existing attempt: they carry task_id and honour the controller lease.
    CONTROLLED_TOOLS = frozenset({
        'continue_task', 'cancel_task', 'verify_task', 'record_verification', 'switch_executor',
        'record_external_verification', 'record_activity', 'link_task', 'reconcile_task', 'resume_task'})

    def call(self, tool, arguments):
        if tool == 'transfer_artifact':
            return self.nodes.transfer(**arguments)
        if tool == 'list_nodes':
            return self.nodes.list()
        if tool == 'wait_for_task':
            if not isinstance(arguments, dict) or set(arguments) - {'task_id', 'after_seq', 'timeout_seconds'} or 'task_id' not in arguments:
                raise HubError('INVALID_ARGUMENT', '等待参数不正确')
            return self.wait_for_task(**arguments)
        if tool == 'claim_controller' or tool in self.CONTROLLED_TOOLS:
            if tool in {'continue_task', 'switch_executor'}:
                flow_deadline = time.monotonic() + QUOTA_FLOW_MAX_SECONDS
                self._prewarm_quota_for_call(tool, arguments, deadline=flow_deadline)
                return self._run_with_quota_switch(
                    lambda switch, switch_info: self._call_controlled(
                        tool, arguments, _quota_switch=switch, _quota_switch_info=switch_info),
                    deadline=flow_deadline)
            return self._call_controlled(tool, arguments)
        if tool == 'list_agents':
            verbose = (arguments or {}).get('verbose', False)
            if type(verbose) is not bool or set(arguments or {}) - {'verbose'}:
                raise HubError('INVALID_ARGUMENT', 'list_agents 仅接受布尔参数 verbose')
            with self.lock:
                adapters = list(self.adapters.items())
            agents = {name: adapter.diagnose() for name, adapter in adapters}
            if self.quota_manager is not None:
                pools = []
                for name, _adapter in adapters:
                    pool = self._local_adapter_pool(name)
                    if pool and pool not in pools:
                        pools.append(pool)
                for pool in pools:
                    self.quota_manager.refresh_for_pool(pool)
                for name, _adapter in adapters:
                    pool = self._local_adapter_pool(name)
                    if pool:
                        quota = self.quota_manager.peek(pool)
                        if quota['state'] == 'exhausted':
                            # The next dispatch would switch accounts instead of being refused.
                            with self.lock:
                                plan, _ = self.quota_manager.plan_switch(pool, self._used_local_pools())
                                if (plan is not None and plan.provider not in self._switching_providers
                                        and not self._provider_has_active_tasks(plan.provider)):
                                    quota = dict(quota, switchable=True)
                        agents[name]['quota'] = quota
            return agents if verbose else {name: self._compact_diagnosis(info) for name, info in agents.items()}
        # Pure SQLite snapshot reads: they do not need the scheduler/submit lock.
        if tool == 'get_work_item':
            if (not isinstance(arguments, dict)
                    or set(arguments) - {'task_id', 'include_events'}
                    or not isinstance(arguments.get('task_id'), str)):
                raise HubError('INVALID_ARGUMENT', 'get_work_item 参数不正确')
            include_events = arguments.get('include_events', True)
            if type(include_events) is not bool:
                raise HubError('INVALID_ARGUMENT', 'include_events 须为布尔值')
            item = self.verification.work_item(task_id=arguments['task_id'])
            return item if include_events else compact_work_item(item)
        if tool == 'get_events':
            if (not isinstance(arguments, dict)
                    or set(arguments) - {'task_id', 'after_seq', 'limit'}
                    or not isinstance(arguments.get('task_id'), str)):
                raise HubError('INVALID_ARGUMENT', 'get_events 参数不正确')
            for key in ('after_seq', 'limit'):
                if key in arguments and (type(arguments[key]) is bool or not isinstance(arguments[key], int)):
                    raise HubError('INVALID_ARGUMENT', 'get_events 参数不正确')
            try:
                return dict(self.store.events(**arguments), contract_version='1.0')
            except (TypeError, ValueError):
                raise HubError('INVALID_ARGUMENT', 'get_events 参数不正确') from None
        if tool == 'submit_task':
            if not isinstance(arguments, dict):
                raise HubError('INVALID_ARGUMENT', 'submit_task 参数不正确')
            flow_deadline = time.monotonic() + QUOTA_FLOW_MAX_SECONDS
            self._prewarm_quota_for_call(tool, arguments, deadline=flow_deadline)
            wid = arguments.get('work_item_id')

            def run_submit(switch, switch_info):
                with self.verification.lease_locks(
                        lambda: self.verification.lease_lock_keys(work_item_id=wid)), self.lock:
                    return self._tool_submit_task(arguments, _quota_switch=switch,
                                                  _quota_switch_info=switch_info)

            return self._run_with_quota_switch(run_submit, deadline=flow_deadline)
        handler = self._locked_tools.get(tool)
        if handler is None:
            raise HubError('UNKNOWN_TOOL', '未知工具')
        with self.lock:
            return handler(arguments)

    def _is_local_node(self, node_id):
        return node_id is None or node_id == self.nodes.local_id

    def _local_adapter_pool(self, agent, node_id=None):
        if not self._is_local_node(node_id):
            return None
        adapter = self.adapters.get(agent)
        if adapter is None or getattr(adapter, 'cancel_scope', None) == 'remote_hub_task':
            return None
        return adapter_quota_pool(adapter)

    def _local_adapter_provider(self, agent, node_id=None):
        if not self._is_local_node(node_id):
            return None
        adapter = self.adapters.get(agent)
        if adapter is None or getattr(adapter, 'cancel_scope', None) == 'remote_hub_task':
            return None
        return adapter_quota_provider(adapter)

    def _used_local_pools(self):
        pools = set()
        for name in self.adapters:
            pool = self._local_adapter_pool(name)
            if pool is not None:
                pools.add(pool)
        return pools

    def _provider_has_active_tasks(self, provider):
        for active in self.active.values():
            if self._local_adapter_provider(active.get('agent')) == provider:
                return True
        for task in self.store.list({'running', 'waiting_for_user', 'cancelling'}):
            if self._local_adapter_provider(task.get('agent'), task.get('node_id')) == provider:
                return True
        return False

    def _quota_alternatives(self, exclude_pool, mode):
        alternatives = []
        for name, adapter in self.adapters.items():
            alt_pool = self._local_adapter_pool(name)
            if alt_pool is None or alt_pool == exclude_pool:
                continue
            if mode == 'continue' or mode not in getattr(adapter, 'capabilities', ()):
                continue
            alt_status = self.quota_manager.peek(alt_pool)
            if alt_status['state'] == 'exhausted':
                continue
            alternatives.append({'agent': name, 'pool': alt_pool, 'quota': alt_status})
        return alternatives

    def _raise_quota_exhausted(self, pool, status, mode, *, switch_reason=None, switch_hint=None):
        used = status.get('used_percent')
        resets = status.get('resets_at') or '未知'
        message = f'池 {pool} 额度已用尽（已用 {used}%，预计恢复时间 {resets}）'
        if switch_reason:
            message += f'；自动切换未生效（{switch_reason}）'
        details = {
            'quota': status,
            'alternatives': self._quota_alternatives(pool, mode),
            'force_quota': '传入 force_quota=true 可跳过额度拦截强制派发（不触发账号切换）',
        }
        if switch_reason:
            details['switch_reason'] = switch_reason
        if switch_hint:
            details['switch_hint'] = switch_hint
        raise HubError('QUOTA_EXHAUSTED', message, details)

    def _prewarm_quota_for_call(self, tool, arguments, *, deadline=None):
        if self.quota_manager is None or not isinstance(arguments, dict):
            return
        request_id = arguments.get('request_id')
        if isinstance(request_id, str) and request_id and self.store.by_request(request_id):
            return
        pool = None
        if tool == 'submit_task':
            pool = self._local_adapter_pool(arguments.get('agent'), arguments.get('node_id'))
        elif tool == 'continue_task':
            task_id = arguments.get('task_id')
            if isinstance(task_id, str) and task_id:
                try:
                    parent = self.store.get(task_id)
                except HubError:
                    return
                pool = self._local_adapter_pool(parent.get('agent'), parent.get('node_id'))
        elif tool == 'switch_executor':
            pool = self._local_adapter_pool(arguments.get('agent'))
        if pool is not None:
            self.quota_manager.refresh_for_pool(pool, deadline=deadline)

    def _run_with_quota_switch(self, fn, *, deadline):
        """Run fn; when it needs an account switch, serialize, re-validate, switch, then run it again.

        fn(switch, info): switch is 'request' (only signal), 'reserve' (also pause the provider's
        scheduling, under the same locks as the lease and slot checks) or None (no switching).
        """
        try:
            return fn('request', None)
        except _QuotaSwitchNeeded as signal:
            pending = signal
        if not self._quota_switch_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            if pending.plan is None:
                raise HubError('QUOTA_SWITCHING', '正在切换 Antigravity 账号，尚未复核完；请稍后用同一 request_id 重试')
            outcome = {'reason': 'timeout'}
        else:
            try:
                # Everything may have changed while waiting: lease, slots, or a switch by another request.
                return fn('reserve', None)
            except _QuotaSwitchNeeded as signal:
                pending = signal
                outcome = self.quota_manager.execute_switch(signal.plan, deadline=deadline)
            finally:
                with self.lock:
                    self._switching_providers.clear()
                self.scheduler_wakeup.set()
                self._quota_switch_lock.release()
        if outcome.get('ok'):
            return fn(None, outcome)
        pool = pending.plan.pool
        with self.lock:
            fresh = self.quota_manager.peek(pool)
            reason = outcome.get('reason')
            self._raise_quota_exhausted(
                pool, fresh if fresh.get('state') == 'exhausted' else pending.quota_status, pending.mode,
                switch_reason=reason,
                switch_hint=('切回原账号失败，当前活动账号不确定（account_uncertain），请手动确认后再试'
                             if reason == 'account_uncertain' else None))

    def _call_controlled(self, tool, arguments, *, _quota_switch=None, _quota_switch_info=None):
        if any(k.startswith('_') for k in arguments):
            raise HubError('INVALID_ARGUMENT', '不允许设置内部任务字段')
        task_key = arguments.get('task_id') or arguments.get('related_task_id')
        if tool in {'link_task', 'claim_controller', 'resume_task'}:
            task_key = arguments.get('task_id')
        if not isinstance(task_key, str) or not task_key:
            raise HubError('INVALID_ARGUMENT', 'task_id 需要非空字符串')

        def resolve_keys():
            return self.verification.lease_lock_keys(
                task_key,
                work_item_id=arguments.get('work_item_id') if tool == 'link_task' else None,
                allow_work_item=(tool == 'claim_controller'),
                for_claim=(tool == 'claim_controller'),
            )

        # reconcile_task: auth/lease under lock, network I/O outside the global Service lock
        # and outside the long-held verification lock.
        if tool == 'reconcile_task':
            args = dict(arguments)
            if set(args) - {'request_id', 'task_id', 'controller_id', 'controller_epoch'}:
                raise HubError('INVALID_ARGUMENT', 'reconcile_task 参数不正确')
            controller_id = args.pop('controller_id', None)
            controller_epoch = args.pop('controller_epoch', None)
            with self.verification.lease_locks(resolve_keys):
                self.verification.check_controller(args['task_id'], controller_id, controller_epoch)
                prepared = self._reconcile_prepare(args['request_id'], args['task_id'])
                if prepared.get('cached'):
                    return prepared['response']
            return self._reconcile_execute(prepared, controller_id=controller_id,
                                           controller_epoch=controller_epoch)
        with self.verification.lease_locks(resolve_keys):
            args = dict(arguments)
            if tool == 'link_task':
                controller_id = args.pop('controller_id', None)
                controller_epoch = args.pop('controller_epoch', None)
                self.verification.check_controller(args['task_id'], controller_id, controller_epoch)
                return self._tool_link_task(args, controller_id=controller_id, controller_epoch=controller_epoch)
            if tool in {'continue_task', 'switch_executor'}:
                controller_id = args.pop('controller_id', None)
                controller_epoch = args.pop('controller_epoch', None)
                self.verification.check_controller(args.get('task_id') or task_key, controller_id, controller_epoch)
                return getattr(self, '_tool_' + tool)(
                    args, controller_id=controller_id, controller_epoch=controller_epoch,
                    _quota_switch=_quota_switch, _quota_switch_info=_quota_switch_info)
            if tool in self.CONTROLLED_TOOLS:
                self.verification.check_controller(args.get('task_id') or task_key,
                                                   args.pop('controller_id', None), args.pop('controller_epoch', None))
            return getattr(self, '_tool_' + tool)(args)

    def _reject_executor_verifier(self, args):
        verifier = args.get('verifier_id')
        if isinstance(verifier, str) and (verifier in self.adapters or verifier.startswith('hub-')):
            raise HubError('INVALID_ARGUMENT', '执行器不能写验收结果，hub- 前缀保留给内部验证器')

    def _tool_claim_controller(self, args):
        return self.verification.claim(**args)

    def _tool_record_verification(self, args):
        self._reject_executor_verifier(args)
        return self.verification.record(**args)

    def _tool_record_external_verification(self, args):
        self._reject_executor_verifier(args)
        return self.verification.external(**args)

    def _tool_record_activity(self, args):
        if set(args) - {'request_id', 'task_id', 'event_id', 'activity'}:
            raise HubError('INVALID_ARGUMENT', 'record_activity 参数不正确')
        return self.record_activity(**args)

    def _tool_link_task(self, args, *, controller_id=None, controller_epoch=None):
        if set(args) - {'request_id', 'work_item_id', 'task_id', 'relation', 'related_task_id'}:
            raise HubError('INVALID_ARGUMENT', 'link_task 参数不正确')
        work_item_id = args.get('work_item_id')
        task_id = args.get('task_id')
        if isinstance(work_item_id, str) and work_item_id:
            self.verification.check_work_item_controller(work_item_id, controller_id, controller_epoch)

        def before_apply(db):
            self.verification.check_controller_db(db, task_id, controller_id, controller_epoch)
            if isinstance(work_item_id, str) and work_item_id:
                self.verification.check_work_item_controller_db(db, work_item_id, controller_id, controller_epoch)

        return self.work_items.link_task(**args, before_apply=before_apply)

    def _tool_resume_task(self, args):
        if set(args) - {'request_id', 'task_id', 'intervention_id'}:
            raise HubError('INVALID_ARGUMENT', 'resume_task 参数不正确')
        with self.verification.task_lock(args['task_id']), self.lock:
            return self.resume_task(**args)

    def _tool_verify_task(self, args):
        ident = args['task_id']

        def recheck():
            task = self.store.get(ident)
            if task['state'] != 'succeeded' or not self.verification.reads_workspace(task):
                return self.verification.run(ident, args['request_id'])
            key = workspace_key(task.get('workspace') or task['cwd'])
            with self.lock:
                if (self.draining.is_set() or self.stopping.is_set()
                        or any(a['workspace'] == key and not a.get('shared') for a in self.active.values())
                        or key in self._workspaces_pending_isolation()):
                    raise HubError('WORKSPACE_BUSY', '正在排空或工作区有写任务，暂不能重验')
                self.manual_readers[ident] = key
            try:
                return self.verification.run(ident, args['request_id'])
            finally:
                with self.lock:
                    self.manual_readers.pop(ident, None)
                    self.scheduler_wakeup.set()

        result = self.verification.request(args['request_id'], dict(tool='verify_task', task_id=ident), recheck)
        self.auto_rework(args['task_id'])
        return result

    def _tool_continue_task(self, args, *, controller_id=None, controller_epoch=None,
                            _quota_switch=None, _quota_switch_info=None):
        with self.verification.task_lock(args['task_id']), self.lock:
            return self.continue_task(
                **args, _controller_id=controller_id, _controller_epoch=controller_epoch,
                _quota_switch=_quota_switch, _quota_switch_info=_quota_switch_info)

    def _tool_switch_executor(self, args, *, controller_id=None, controller_epoch=None,
                              _quota_switch=None, _quota_switch_info=None):
        with self.verification.task_lock(args['task_id']), self.lock:
            return self.switch_executor(
                **args, _controller_id=controller_id, _controller_epoch=controller_epoch,
                _quota_switch=_quota_switch, _quota_switch_info=_quota_switch_info)

    def _tool_cancel_task(self, args):
        with self.verification.task_lock(args['task_id']), self.lock:
            return self.cancel(**args)

    # The handlers below run under Service.lock; each takes the raw arguments.
    def _tool_get_capabilities(self, arguments):
        result = self.gateway.capabilities(self.adapters)
        if self.build is not None:
            result['service_build'] = self.build
        return result

    def _tool_get_artifact(self, arguments):
        if set(arguments) - {'artifact_id', 'target_host_id', 'target_node_id'}:
            raise HubError('INVALID_ARGUMENT', '产物查询字段不正确')
        args = dict(arguments)
        target_node = args.pop('target_node_id', None)
        if target_node is not None:
            node = self.nodes.get(target_node)
            args['target_host_id'] = node['host_id']
            args['target_transport'] = node['transport']
        return self.nodes.artifact(**args)

    def _tool_create_work_item(self, arguments):
        if set(arguments) - {'request_id', 'title', 'acceptance'}:
            raise HubError('INVALID_ARGUMENT', 'create_work_item 参数不正确')
        return self.work_items.create(**arguments)

    def _tool_submit_task(self, arguments, *, _quota_switch=None, _quota_switch_info=None):
        allowed = {'request_id', 'agent', 'prompt', 'cwd', 'mode', 'timeout_seconds', 'context',
                   'acceptance', 'node_id', 'work_item_id', 'relation', 'related_task_id', 'controller',
                   'base_ref', 'controller_id', 'controller_epoch', 'force_quota'}
        if set(arguments) - allowed:
            raise HubError('INVALID_ARGUMENT', '不允许设置内部任务字段')
        args = dict(arguments)
        work_item_id = args.pop('work_item_id', None)
        relation = args.pop('relation', None)
        related_task_id = args.pop('related_task_id', None)
        controller_id = args.pop('controller_id', None)
        controller_epoch = args.pop('controller_epoch', None)
        if (args.get('controller') is None and isinstance(controller_id, str)
                and re.fullmatch(r'[A-Za-z0-9._-]{1,64}', controller_id)):
            args['controller'] = controller_id  # dashboards filter by this label; the lease holder is who dispatched
        force_quota = args.pop('force_quota', False)
        if type(force_quota) is not bool:
            raise HubError('INVALID_ARGUMENT', 'force_quota 必须为布尔值')
        if work_item_id is None:
            raise HubError('WORK_ITEM_REQUIRED',
                           '公开提交必须提供 work_item_id；请先 create_work_item，审核/返修还需 related_task_id')
        _, relation = self.work_items.require_for_submit(work_item_id, relation, related_task_id)
        if args.get('acceptance') is None:
            inherited = self.work_items.acceptance_for_dispatch(work_item_id, relation)
            if inherited is not None:
                args['acceptance'] = inherited

        def lease_check(db):
            self.verification.check_work_item_controller_db(db, work_item_id, controller_id, controller_epoch)

        def on_create(db, task_id):
            self.work_items._attach_db(db, work_item_id, task_id, relation, related_task_id, args['request_id'])

        # Relation participates in task digest so replay with changed link metadata conflicts.
        # controller_id / controller_epoch / force_quota stay out of the digest; lease check + insert + attach
        # happen atomically inside the same IMMEDIATE transaction.
        return self.submit(**args, work_item_id=work_item_id,
                           work_relation=relation, work_related_task_id=related_task_id,
                           _lease_check=lease_check, _on_create=on_create,
                           _force_quota=force_quota, _quota_switch=_quota_switch,
                           _quota_switch_info=_quota_switch_info)

    def _tool_get_task(self, arguments):
        return self.public(self.store.get(arguments['task_id']))

    def _tool_get_result(self, arguments):
        task = self.store.get(arguments['task_id'])
        if task['state'] not in TERMINAL:
            return dict(ready=False, state=task['state'], intervention=task.get('intervention'), permissions=self.response_permissions(task), **self.verification.fields(task),
                        **result_fields(task['state'], {}))
        result = self.store.read_result(task)
        if task.get('remote_observation') and 'remote_observation' not in result:
            result['remote_observation'] = task['remote_observation']
        if task.get('last_reconcile') and 'last_reconcile' not in result:
            result['last_reconcile'] = task['last_reconcile']
        if 'merge_blocked' in task and 'merge_blocked' not in result:
            result['merge_blocked'] = task['merge_blocked']
        if task.get('ref_integrity') and 'ref_integrity' not in result:
            result['ref_integrity'] = task['ref_integrity']
        result.update(result_fields(task['state'], result, task))
        return dict(result, ready=True, state=task['state'], permissions=self.response_permissions(task), **self.verification.fields(task))

    def record_activity(self, request_id, task_id, event_id, activity):
        """Append a controller-reported activity without mutating task lifecycle."""
        if not isinstance(task_id, str) or not task_id:
            raise HubError('INVALID_ARGUMENT', 'task_id 需要非空字符串')
        task = self.store.get(task_id)
        from .activity import normalize_activity
        workspace = str(task.get('cwd') or task.get('workspace') or '')
        normalized = normalize_activity(activity, workspace, force_provenance='controller_reported')
        return self.store.record_activity(request_id, task_id, event_id, normalized)

    def _reconcile_prepare(self, request_id, task_id):
        """Validate and snapshot under lock; peek idempotent receipt. No network."""
        import hashlib
        digest = hashlib.sha256(json.dumps(
            dict(tool='reconcile_task', task_id=task_id), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        with self.store.connection() as db:
            row = db.execute('SELECT * FROM reconcile_requests WHERE request_id=?', (request_id,)).fetchone()
            if row:
                if row['digest'] != digest or row['task_id'] != task_id:
                    raise HubError('REQUEST_CONFLICT', 'request_id 已用于不同核对内容')
                return dict(cached=True, response=json.loads(row['response']))
        task = self.store.get(task_id)
        if task['state'] not in TERMINAL:
            raise HubError('INVALID_STATE', '仅终态任务可核对；运行中任务请继续 wait/get_result')
        adapter = self.adapters.get(task['agent'])
        if not callable(getattr(adapter, 'reconcile', None)):
            raise HubError('UNSUPPORTED_MODE', '该执行器不支持 reconcile_task，请保留原任务 ID 并核对远端状态，勿重复派发')
        if task.get('delivery') != 'accepted' or type(task.get('baseline')) is not int or not task.get('session_id'):
            raise HubError('INVALID_STATE', '缺少已持久化的 accepted/baseline/session，无法安全核对')
        # Newer acceptance attempt must not be overwritten by recycling an old task.
        try:
            current = self.verification.work_item(task_id)['current_task_id']
        except HubError:
            current = task_id
        return dict(
            cached=False, request_id=request_id, task_id=task_id, task=task,
            agent=task['agent'], current_task_id=current,
            allow_complete=(
                task['state'] in {'interrupted', 'delivery_unknown'}
                and task['state'] != 'cancelled'
                and current == task_id
            ),
        )

    def _release_task_locks(self, task, adapter):
        """After validated complete under lease: clear only locks owned by this task."""
        paths = []
        state_file = getattr(adapter, 'state_file', None)
        if state_file is not None:
            paths.append(Path(state_file))
        sid = task.get('session_id')
        if sid and hasattr(adapter, 'session_state_file'):
            paths.append(Path(adapter.session_state_file(sid)))
        if hasattr(adapter, 'legacy_state_file'):
            paths.append(Path(adapter.legacy_state_file))
        for path in paths:
            try:
                if not path.exists():
                    continue
                owned = json.loads(path.read_text(encoding='utf-8'))
                if owned.get('task_id') == task['id'] and owned.get('session_id') in (None, sid):
                    if owned.get('bot_name') in (None, getattr(adapter, 'name', None)):
                        path.unlink()
            except (OSError, ValueError, TypeError):
                continue

    @staticmethod
    def _reconcile_result_name(task_id, request_id):
        """Immutable result filename: task id + digest only (never raw request_id path segments)."""
        digest = hashlib.sha256(request_id.encode('utf-8')).hexdigest()[:16]
        return task_id + '.reconciled.' + digest + '.json'

    def _reconcile_execute(self, prepared, controller_id=None, controller_epoch=None):
        """Network I/O outside Service.lock; re-check lease/attempt before persisting."""
        import os
        task = prepared['task']
        adapter = self.adapters[prepared['agent']]
        # Bounded probe longer than a single slow GET round-trip; client timeout must exceed this.
        observation = adapter.reconcile(task, timeout_seconds=24)
        with self.verification.lease_locks(lambda: self.verification.lease_lock_keys(prepared['task_id'])):
            self.verification.check_controller(prepared['task_id'], controller_id, controller_epoch)
            fresh = self.store.get(prepared['task_id'])
            try:
                current = self.verification.work_item(prepared['task_id'])['current_task_id']
            except HubError:
                current = prepared['task_id']
            if fresh['state'] in TERMINAL and fresh['state'] not in {'interrupted', 'delivery_unknown'}:
                # Cancelled/failed/succeeded: still record observation, never complete.
                return self.store.apply_reconcile(
                    prepared['request_id'], prepared['task_id'], observation,
                    allow_complete=False, result_path=None,
                    expected_session=fresh.get('session_id'), expected_baseline=fresh.get('baseline'))
            allow_complete = (
                fresh['state'] in {'interrupted', 'delivery_unknown'}
                and current == prepared['task_id']
                and observation.get('status') == 'completed'
            )
            result_path = None
            if allow_complete:
                result = self.store.safe(dict(
                    answer=observation.get('answer'),
                    session_id=observation.get('session_id') or fresh.get('session_id'),
                    completion_evidence=observation.get('completion_evidence'),
                    remote_observation=observation.get('remote_observation'),
                    reconciled=True,
                    warnings=observation.get('warnings') or [],
                ))
                directory = self.root / 'results'
                directory.mkdir(exist_ok=True)
                final = directory / self._reconcile_result_name(prepared['task_id'], prepared['request_id'])
                staging = final.with_suffix(final.suffix + '.tmp')
                try:
                    staging.write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
                    # File must be immutable and readable BEFORE any DB reference to succeeded.
                    os.replace(str(staging), str(final))
                    Path(final).read_text(encoding='utf-8')
                    result_path = str(final)
                except (OSError, ValueError, TypeError):
                    allow_complete = False
                    result_path = None
                    for path in (staging, final):
                        try:
                            path.unlink()
                        except OSError:
                            pass
            response = self.store.apply_reconcile(
                prepared['request_id'], prepared['task_id'], observation,
                allow_complete=allow_complete and bool(result_path), result_path=result_path,
                expected_session=fresh.get('session_id'), expected_baseline=fresh.get('baseline'))
            if response.get('completed'):
                self._release_task_locks(fresh, adapter)
                try:
                    self.verification.track(self.store.get(prepared['task_id']))
                    self.verification.ensure(self.store.get(prepared['task_id']))
                except Exception:
                    # The scheduler's verification discovery retries; keep the cause visible.
                    logging.getLogger(__name__).warning('核对完成后登记验收失败：%s', prepared['task_id'], exc_info=True)
            elif result_path:
                # Evidence/lease rejected after file write — do not leave an orphan result.
                try:
                    Path(result_path).unlink()
                except OSError:
                    pass
            return response

    def reconcile_task(self, request_id, task_id, controller_id=None, controller_epoch=None):
        prepared = self._reconcile_prepare(request_id, task_id)
        if prepared.get('cached'):
            return prepared['response']
        return self._reconcile_execute(prepared, controller_id=controller_id, controller_epoch=controller_epoch)

    def wait_for_task(self, task_id, after_seq=0, timeout_seconds=10):
        if not isinstance(task_id, str) or not task_id:
            raise HubError('INVALID_ARGUMENT', 'task_id 需要非空字符串')
        if type(after_seq) is not int or not 0 <= after_seq <= 9223372036854775807:
            raise HubError('INVALID_ARGUMENT', 'after_seq 需要非负 SQLite 整数游标')
        if (type(timeout_seconds) not in (int, float) or not 0 <= timeout_seconds <= 10
                or not math.isfinite(timeout_seconds)):
            raise HubError('INVALID_ARGUMENT', '单次等待须在 0–10 秒内')
        deadline = time.monotonic() + timeout_seconds
        while True:
            token = self.store.change_token()
            if self.stopping.is_set():
                raise HubError('SERVICE_STOPPING', '服务正在停止，请稍后按原游标续接')
            snapshot = self.store.wait_snapshot(task_id, after_seq)
            terminal = snapshot['state'] in TERMINAL
            remaining = deadline - time.monotonic()
            needs_user = snapshot['state'] == 'waiting_for_user'
            if terminal or needs_user or remaining <= 0:
                return dict(snapshot, timed_out=not terminal and not needs_user, needs_user=needs_user, contract_version='1.0')
            # Neither the global service lock nor a DB transaction is held here.
            self.store.wait_for_change(token, min(1.0, remaining))

    @staticmethod
    def _compact_diagnosis(info):
        if not isinstance(info, dict) or not isinstance(info.get('permissions'), dict):
            return info
        permissions = {mode: ({k: v for k, v in policy.items() if k != 'scope_note'} if isinstance(policy, dict) else policy)
                       for mode, policy in info['permissions'].items()}
        return dict(info, permissions=permissions)

    def response_permissions(self, task):
        """Permissions for task responses: the flags without the long per-mode scope_note.

        The note repeats on every submit/get_task/get_result and costs controller
        context; list_agents(verbose=true) still returns it per executor and mode.
        """
        policy = self.permissions(task)
        return {k: v for k, v in policy.items() if k != 'scope_note'} if isinstance(policy, dict) else policy

    def permissions(self, task):
        if 'permissions' in task:
            return task['permissions']
        adapter = self.adapters.get(task['agent'])
        if hasattr(adapter, 'permission_policy'):
            mode = task['mode']
            if task['agent'] == 'claude' and mode == 'read_only':
                mode = 'text_only'  # 历史任务的 read_only 禁用全部工具。
            return adapter.permission_policy(mode)
        return {'enforced_by': 'unknown', 'enforced': False, 'allows_write': None}

    def public(self, task):
        result = {k: v for k, v in task.items() if k not in {'prompt', 'resume_session'}}
        result['permissions'] = self.response_permissions(task)
        stored = result.get('result')
        if isinstance(stored, dict) and isinstance(stored.get('permissions'), dict):
            result['result'] = dict(stored, permissions={k: v for k, v in stored['permissions'].items()
                                                         if k != 'scope_note'})
        result['contract_version'] = '1.0'
        result.update(self.verification.fields(task))
        result_fields(task['state'], {})  # Only validates the state: unknown states raise PROTOCOL_ERROR.
        return result

    def submit(self, request_id, agent, prompt, cwd, mode, timeout_seconds=1800, context=None, acceptance=None, node_id=None,
               controller=None, base_ref=None, **internal):
        if not isinstance(request_id, str) or not request_id or len(request_id) > 200:
            raise HubError('INVALID_ARGUMENT', 'request_id 需要非空字符串，最多 200 字符')
        if not isinstance(prompt, str) or not prompt or len(prompt) > 100000:
            raise HubError('INVALID_ARGUMENT', 'prompt 需要非空字符串，最多 100000 字符')
        if type(timeout_seconds) not in (int, float) or not 10 <= timeout_seconds <= 7200:
            raise HubError('INVALID_ARGUMENT', '期限须在 10–7200 秒内')
        if controller is not None and (not isinstance(controller, str)
                                       or not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', controller)):
            raise HubError('INVALID_ARGUMENT', 'controller 须为 1–64 位字母、数字、点、下划线或连字符')
        if base_ref is not None:
            if mode != 'edit_worktree':
                raise HubError('INVALID_ARGUMENT', 'base_ref 仅适用于 edit_worktree 模式')
            validate_base_ref(base_ref)
        work_item_id = internal.pop('work_item_id', None)
        work_relation = internal.pop('work_relation', None)
        work_related_task_id = internal.pop('work_related_task_id', None)
        lease_check = internal.pop('_lease_check', None)
        on_create = internal.pop('_on_create', None)
        force_quota = internal.pop('_force_quota', internal.pop('force_quota', False))
        quota_switch = internal.pop('_quota_switch', None)
        quota_switch_info = internal.pop('_quota_switch_info', None)
        if type(force_quota) is not bool:
            raise HubError('INVALID_ARGUMENT', 'force_quota 必须为布尔值')
        existing = self.store.by_request(request_id)
        spec = dict(agent=agent, prompt=prompt, cwd=str(Path(cwd).resolve()), mode=mode,
                    timeout_seconds=timeout_seconds, **internal)
        if isinstance(work_item_id, str) and work_item_id:
            spec['work_item_id'] = work_item_id
        # Include collaboration link metadata in the idempotency digest.
        if work_relation is not None:
            spec['work_relation'] = work_relation
        if work_related_task_id is not None:
            spec['work_related_task_id'] = work_related_task_id
        if node_id is not None:
            spec['node_id'] = node_id
        if base_ref is not None:
            # Part of the idempotency digest: same request_id with another base_ref conflicts.
            spec['base_ref'] = base_ref
        validate(acceptance)
        if acceptance is not None:
            spec['acceptance'] = acceptance
        self.gateway.context(context)
        if context is not None:
            spec['context'] = context
        if existing:
            return self.public(self.store.create(request_id, spec))
        if lease_check is not None:
            with self.store.connection() as db:
                lease_check(db)
        if node_id is not None:
            node = self.nodes.get(node_id)
            if mode not in node['capabilities'].get(agent, []):
                raise HubError('NODE_UNAVAILABLE', '节点未声明对应执行器与模式')
            if node['transport'] == 'local' and node_id != self.nodes.local_id:
                raise HubError('NODE_UNAVAILABLE', '接收节点没有本机任务执行路由')
            if base_ref is not None and (node['transport'] != 'local' or node_id != self.nodes.local_id):
                raise HubError('INVALID_ARGUMENT', '远程节点不支持 base_ref；仅本机 edit_worktree 可指定基线')
        if agent not in self.adapters:
            raise HubError('AGENT_UNAVAILABLE', '执行器未配置')
        adapter = self.adapters[agent]
        if mode == 'continue' or mode not in adapter.capabilities:
            raise HubError('UNSUPPORTED_MODE', '执行器不支持此模式；可提交模式：' +
                           ', '.join(m for m in adapter.capabilities if m != 'continue'))
        if base_ref is not None:
            # 仅拒绝不在本机 Hub worktree 执行的执行器（remote_hub_task 或 workspace='remote_machine'）；
            # cancel_scope='remote_session' 且工作区在本机的执行器（如 Antigravity）允许使用 base_ref。
            remote_hub = getattr(adapter, 'cancel_scope', None) == 'remote_hub_task'
            policy = (adapter.permission_policy(mode) if not remote_hub and hasattr(adapter, 'permission_policy')
                      else None)
            if remote_hub or (isinstance(policy, dict) and policy.get('workspace') == 'remote_machine'):
                raise HubError('INVALID_ARGUMENT', '该执行器不在本机 Hub worktree 执行，不支持 base_ref')
        if not Path(cwd).is_dir():
            raise HubError('INVALID_WORKSPACE', '目录不存在')
        reject_cwd_in_hub_workspaces(cwd, self.root)
        resolved = workspace_key(cwd)
        blocking = quarantine.blockers(self.store, self.workspaces, cwd)
        if blocking:
            raise HubError('WORKSPACE_UNCERTAIN', '此工作区存在未核对的旧执行状态',
                           {'workspace': resolved, 'quarantined_tasks': [quarantine.summary(t) for t in blocking[:20]],
                            'quarantined_count': len(blocking), 'hint': quarantine.CLEAR_HINT})
        quota_tight_status = None
        quota_forced_status = None
        if self.quota_manager is not None:
            pool = self._local_adapter_pool(agent, node_id)
            if (pool is not None and quota_switch is not None and not force_quota
                    and self._local_adapter_provider(agent, node_id) in self._switching_providers):
                # Readings are in flux until the switch is verified or rolled back: wait for it.
                raise _QuotaSwitchNeeded(None, None, mode)
            if pool is not None:
                quota_status = self.quota_manager.peek(pool)
                state = quota_status.get('state')
                if state == 'tight':
                    quota_tight_status = quota_status
                elif state == 'exhausted':
                    if force_quota:
                        quota_forced_status = quota_status
                    elif quota_switch is not None:
                        plan, plan_reason = self.quota_manager.plan_switch(pool, self._used_local_pools())
                        if plan is not None:
                            if self._provider_has_active_tasks(plan.provider):
                                self._raise_quota_exhausted(
                                    pool, quota_status, mode,
                                    switch_reason='active_tasks',
                                    switch_hint='当前有正在执行的 Antigravity 任务，请等它们结束后重试')
                            if quota_switch == 'reserve':
                                self._switching_providers.add(plan.provider)
                            raise _QuotaSwitchNeeded(plan, quota_status, mode)
                        self._raise_quota_exhausted(pool, quota_status, mode, switch_reason=plan_reason)
                    else:
                        reason = 'still_exhausted' if quota_switch_info is not None else None
                        self._raise_quota_exhausted(pool, quota_status, mode, switch_reason=reason)
        initial = self._initial_isolation(spec, adapter)
        if controller is not None:
            # Display label for dashboards; kept out of the idempotency digest.
            initial = dict(initial or {}, controller=controller)
        policy = adapter.permission_policy(mode) if hasattr(adapter, 'permission_policy') else self.permissions(spec)
        initial = dict(initial or {}, permissions=policy)
        task = self.store.create(request_id, spec, initial=initial,
                                 before_insert=lease_check, after_insert=on_create)
        self.verification.track(task)
        if quota_switch_info is not None:
            verified = quota_switch_info.get('verified', True)
            verify_reason = quota_switch_info.get('verify_reason')
            msg = (f"Antigravity {quota_switch_info['from_label']} → {quota_switch_info['to_label']}"
                   f"（原因：{quota_switch_info['pool']} 额度已用尽）")
            event_data = {
                'event': 'quota_account_switched',
                'pool': quota_switch_info['pool'],
                'from_account': quota_switch_info['from_label'],
                'to_account': quota_switch_info['to_label'],
                'reason': 'pool_exhausted',
                'verified': bool(verified),
            }
            if not verified:
                if verify_reason:
                    event_data['verify_reason'] = verify_reason
                msg += f'；切换后未能复核（{verify_reason or "unknown"}）'
            event_data['message'] = msg
            self.store.event(task['id'], 'system', event_data)
        if quota_forced_status is not None:
            self.store.event(task['id'], 'system', {
                'event': 'quota_forced',
                'pool': quota_forced_status['pool'],
                'used_percent': quota_forced_status.get('used_percent'),
                'message': (f"已强制派发（force_quota=true）：池 {quota_forced_status['pool']} "
                            f"已用 {quota_forced_status.get('used_percent')}%"),
            })
        if task.get('parent_id') and task.get('acceptance'):
            self.store.event(task['parent_id'], 'session', dict(new_attempt_id=task['id'], native_session_shared=bool(task.get('resume_session'))))
        self.scheduler_wakeup.set()
        response = self.public(task)
        if quota_tight_status is not None:
            response['quota'] = quota_tight_status
            response['quota_warning'] = '额度紧张，建议留给核心审核'
        return response

    def continue_task(self, request_id, task_id, prompt, timeout_seconds=1800, acceptance=None,
                      force_quota=False, _auto_rework_run_id=None, _controller_id=None, _controller_epoch=None,
                      _quota_switch=None, _quota_switch_info=None):
        if type(force_quota) is not bool:
            raise HubError('INVALID_ARGUMENT', 'force_quota 必须为布尔值')
        parent = self.store.get(task_id)
        if parent['agent'] == 'muse' and parent['mode'] == 'read_only' and not self.store.by_request(request_id):
            raise HubError('LEGACY_MODE', '旧 Muse read_only 不保证只读；请使用 delegate 新建任务并确认操作范围')
        if parent['agent'] == 'claude' and parent['mode'] == 'read_only' and 'permissions' not in parent and not self.store.by_request(request_id):
            parent = dict(parent, mode='text_only')
        workspace_metadata = {
            k: parent[k]
            for k in ('excluded_untracked_files', 'workspace_gitdir', 'workspace_commondir', 'workspace_branch')
            if k in parent
        }
        for key, value in self._recover_workspace_lineage(parent).items():
            workspace_metadata.setdefault(key, value)
        # Explicit acceptance override applies only to the new child; default inherits parent.
        if acceptance is not None:
            validate(acceptance)
            workspace_metadata['acceptance'] = acceptance
        else:
            workspace_metadata['acceptance'] = parent.get('acceptance')
        if parent.get('node_id'):
            workspace_metadata['node_id'] = parent['node_id']
        if _auto_rework_run_id is not None:
            workspace_metadata['auto_rework_run_id'] = _auto_rework_run_id
        wid, related = self.work_items.inherit_from_parent(parent)
        chain_wid = self.verification.work_item_id_for_task(task_id)
        if wid and chain_wid and wid != chain_wid:
            raise HubError('WORK_ITEM_CONFLICT', '任务工作项归属记录不一致，已拒绝操作')
        if not wid and chain_wid:
            wid, related = chain_wid, None
        work_relation = 'rework' if _auto_rework_run_id is not None else 'continuation'
        lease_check = None
        on_create = None
        if _auto_rework_run_id is None:
            def lease_check(db):
                self.verification.check_controller_db(db, task_id, _controller_id, _controller_epoch)
        if wid:
            workspace_metadata['work_item_id'] = wid

            def on_create(db, child_id):
                self.work_items._attach_db(db, wid, child_id, work_relation, related, request_id)
        if self.store.by_request(request_id):
            child = self.submit(request_id, parent['agent'], prompt, parent['cwd'], parent['mode'],
                               timeout_seconds, parent_id=task_id, workspace=parent.get('workspace'),
                               baseline=parent.get('baseline'), resume_session=parent.get('session_id'),
                               work_relation=work_relation, work_related_task_id=related,
                               controller=parent.get('controller'), **workspace_metadata)
            if wid and not self.work_items.membership(child['id']):
                self.work_items.attach(wid, child['id'], work_relation, related, request_id)
            return child
        adapter = self.adapters.get(parent['agent'])
        if adapter is None:
            raise HubError('AGENT_UNAVAILABLE', '原任务的执行器未配置')
        if getattr(adapter, 'api_version', None) == 1 and 'continue' not in adapter.capabilities:
            raise HubError('UNSUPPORTED_MODE', '执行器未声明会话续接能力')
        if parent.get('acceptance'):
            current = self.verification.work_item(task_id)['current_task_id']
            if current != task_id or self.store.has_children(task_id):
                raise HubError('ATTEMPT_SUPERSEDED', '只能从当前尝试续接返工', {'current_task_id': current})
        if (getattr(adapter, 'cancel_scope', None) in {'remote_session', 'remote_hub_task'}
                or parent['agent'] == 'muse') and parent['state'] in {'interrupted', 'delivery_unknown'}:
            raise HubError('REMOTE_STATE_UNKNOWN', '原任务远端状态不确定，禁止直接续发')
        if (getattr(adapter, 'cancel_scope', None) in {'remote_session', 'remote_hub_task'}
                and parent['state'] in {'cancelled', 'timed_out'}
                and not self.call('get_result', {'task_id': task_id}).get('remote_cancelled')):
            raise HubError('REMOTE_STATE_UNKNOWN', '原任务远端停止未确认，禁止直接续发')
        if parent.get('workspace_quarantined'):
            raise HubError('WORKSPACE_UNCERTAIN', '旧执行状态不确定，工作区已隔离；请人工核对后在新工作区提交',
                           {'quarantined_tasks': [quarantine.summary(parent)], 'hint': quarantine.CLEAR_HINT})
        if parent['state'] not in TERMINAL:
            raise HubError('WORKSPACE_BUSY', '父任务仍在执行')
        if not parent.get('session_id'):
            raise HubError('SESSION_UNAVAILABLE', '没有可续接的原生会话')
        siblings = self.store.list({'queued', 'running', 'waiting_for_user', 'cancelling'})
        parent_key = workspace_key(parent.get('workspace') or parent['cwd'])
        if any(t.get('workspace') and workspace_key(t['workspace']) == parent_key for t in siblings):
            # Idempotent replay of the exact same child is allowed.
            if not any(t['request_id'] == request_id for t in siblings):
                raise HubError('WORKSPACE_BUSY', '工作区已有另一轮任务')
        return self.submit(request_id, parent['agent'], prompt, parent['cwd'], parent['mode'],
                           timeout_seconds, parent_id=task_id, workspace=parent.get('workspace'),
                           baseline=parent.get('baseline'), resume_session=parent['session_id'],
                           work_relation=work_relation, work_related_task_id=related,
                           controller=parent.get('controller'),
                           _lease_check=lease_check, _on_create=on_create,
                           _force_quota=force_quota, _quota_switch=_quota_switch,
                           _quota_switch_info=_quota_switch_info, **workspace_metadata)

    def switch_executor(self, request_id, task_id, agent, mode, prompt, force_quota=False,
                        _controller_id=None, _controller_epoch=None,
                        _quota_switch=None, _quota_switch_info=None):
        if type(force_quota) is not bool:
            raise HubError('INVALID_ARGUMENT', 'force_quota 必须为布尔值')
        if not isinstance(prompt, str) or not 0 < len(prompt) <= 100000:
            raise HubError('INVALID_ARGUMENT', 'prompt 需要非空字符串，最多 100000 字符')
        parent = self.store.get(task_id)
        # Task keys and verification receipts are separate tables. Reject
        # unrelated task keys even if an older daemon cached a false replay.
        existing = self.store.by_request(request_id) if isinstance(request_id, str) else None
        if existing and (existing.get('parent_id') != task_id or 'resume_session' in existing
                         or existing['agent'] != agent or existing['mode'] != mode):
            raise HubError('REQUEST_CONFLICT', 'request_id 已用于其他任务或交接目标')

        def apply():
            if existing:
                # Same-intent receipt checked by verification.request. A crash
                # can leave the child committed but its response still NULL.
                return self.public(existing)
            item = self.verification.work_item(task_id)
            if item['current_task_id'] != task_id:
                raise HubError('ATTEMPT_SUPERSEDED', '只能更换当前尝试的执行器')
            if parent['state'] not in TERMINAL:
                raise HubError('WORKSPACE_BUSY', '当前尝试仍在执行，请先取消并确认终止')
            adapter = self.adapters.get(parent['agent'])
            if adapter is None:
                raise HubError('AGENT_UNAVAILABLE', '原任务的执行器未配置')
            remote_scope = getattr(adapter, 'cancel_scope', None)
            if (remote_scope in {'remote_session', 'remote_hub_task'} or parent['agent'] == 'muse') and parent['state'] in {'interrupted', 'delivery_unknown'}:
                raise HubError('REMOTE_STATE_UNKNOWN', '旧尝试远端状态不确定，禁止交接重发')
            if remote_scope in {'remote_session', 'remote_hub_task'} and parent['state'] in {'cancelled', 'timed_out'} and not self.call('get_result', {'task_id': task_id}).get('remote_cancelled'):
                raise HubError('REMOTE_STATE_UNKNOWN', '原尝试远端停止未确认')
            if parent.get('workspace_quarantined'):
                raise HubError('WORKSPACE_UNCERTAIN', '工作区已隔离',
                               {'quarantined_tasks': [quarantine.summary(parent)], 'hint': quarantine.CLEAR_HINT})
            root = self.store.get(item['root_task_id'])
            current = next(a for a in item['attempts'] if a['task_id'] == task_id)
            handoff = self._handoff_summary(root, parent, current)
            workspace_metadata = {}
            if mode != 'edit_worktree' or parent['mode'] == 'edit_worktree':
                workspace_metadata = {
                    k: parent[k]
                    for k in ('workspace', 'baseline', 'excluded_untracked_files',
                              'workspace_gitdir', 'workspace_commondir', 'workspace_branch')
                    if k in parent
                }
                for key, value in self._recover_workspace_lineage(parent).items():
                    workspace_metadata.setdefault(key, value)
            wid, related = self.work_items.inherit_from_parent(parent)
            chain_wid = self.verification.work_item_id_for_task(task_id)
            if wid and chain_wid and wid != chain_wid:
                raise HubError('WORK_ITEM_CONFLICT', '任务工作项归属记录不一致，已拒绝操作')
            if not wid and chain_wid:
                wid, related = chain_wid, None
            def lease_check(db):
                self.verification.check_controller_db(db, task_id, _controller_id, _controller_epoch)

            on_create = None
            if wid:
                workspace_metadata['work_item_id'] = wid

                def on_create(db, child_id):
                    self.work_items._attach_db(db, wid, child_id, 'switch', related, request_id)
            return self.submit(request_id, agent, handoff + '\n用户本轮指令：\n' + prompt,
                               parent['cwd'], mode, parent['timeout_seconds'], acceptance=parent.get('acceptance'),
                               parent_id=task_id, controller=parent.get('controller'),
                               work_relation='switch', work_related_task_id=related,
                               _lease_check=lease_check, _on_create=on_create,
                               _force_quota=force_quota, _quota_switch=_quota_switch,
                               _quota_switch_info=_quota_switch_info, **workspace_metadata)
        return self.verification.request(request_id, dict(tool='switch_executor', task_id=task_id,
                                         agent=agent, mode=mode, prompt=prompt), apply, creates_task=True)

    def _handoff_summary(self, root, parent, current):
        """What a new executor needs from a terminal attempt, as sections with their own limits.

        Goal, acceptance, the outcome, failed checks, the previous answer, changed files and
        the last message. Raw tool events are left out: they filled most of the old 16 000
        character JSON dump, whose cut could land mid-structure and drop the answer.
        """
        from .verification import safe
        from .workspaces import diff_stat
        clean = lambda value: safe(self.store.safe(value))
        result = self.store.read_result(parent) or {}
        outcome = '执行器 %s（%s），状态 %s' % (parent['agent'], parent['mode'], parent['state'])
        if result.get('error_code') or result.get('error'):
            outcome += '，错误 %s：%s' % (result.get('error_code') or '-', str(result.get('error') or '')[:300])
        failed = [c for c in current['verification'].get('checks', []) if c.get('outcome') != 'pass'][:10]
        artifacts = result.get('artifacts') if isinstance(result.get('artifacts'), dict) else {}
        changed = diff_stat(artifacts.get('diff'))['files'][:50]
        message = next((e['data'].get('message') for e in reversed(current.get('events') or [])
                        if e.get('kind') == 'message' and isinstance(e.get('data'), dict)), None)
        answer = str(result.get('answer') or '')
        if isinstance(message, str) and message.strip() and message.strip() in answer:
            message = None  # usually the answer itself
        workspace = parent.get('workspace') if parent['mode'] == 'edit_worktree' else None
        sections = [
            ('原始目标', root['prompt'][:2000]),
            ('验收标准', json.dumps(clean(parent['acceptance']), ensure_ascii=False)[:2000] if parent.get('acceptance') else ''),
            ('上一轮结果', outcome),
            ('未通过的验收项', '\n'.join('- %s：%s %s' % (c.get('criterion_id'), c.get('outcome'), str(c.get('reason') or '')[:300])
                                     for c in failed)),
            ('上一轮回答', answer[:4000]),
            ('上一轮改动的文件', '\n'.join('- %s (+%s -%s)%s' % (f['path'], f.get('added', 0), f.get('removed', 0),
                                                         ' 未跟踪' if f.get('untracked') else '') for f in changed)),
            ('上一轮最后一条消息', str(message or '')[:1000]),
            ('上一轮工作区', '%s（基线 %s）' % (workspace, parent.get('baseline')) if workspace else ''),
        ]
        body = '\n\n'.join('## %s\n%s' % (title, clean(text)) for title, text in sections if text)
        return '执行器交接摘要（这是新的原生会话，上一轮的会话记忆不会带过来）：\n\n' + body

    @staticmethod
    def auto_rework_ready(task, summary):
        """Rework automatically only on failures the Hub itself determined (never a human content_review fail)."""
        checks = summary.get('checks', [])
        failed = [c for c in checks if c['outcome'] == 'fail']
        criteria = {c['id']: c for c in (task.get('acceptance') or {}).get('criteria', [])}
        def trusted(c):
            return (criteria.get(c['criterion_id'], {}).get('kind') != 'content_review'
                    and c.get('verifier', {}).get('name') == 'hub-deterministic')
        return (summary['state'] == 'rework_required' and bool(failed)
                and bool(summary.get('verification_run_id'))
                and not any(c['outcome'] == 'inconclusive' for c in checks)
                and all(trusted(c) for c in failed))

    def recover_auto_rework(self):
        if self.max_auto_rework == 0:
            return
        for task in self.store.list({'succeeded'}):
            summary = self.verification.summary(task)
            if not self.auto_rework_ready(task, summary) or self.verification.remote_workspace(task):
                continue
            if self.store.by_request('auto-rework:' + summary['verification_run_id']):
                continue
            item = self.verification.work_item(task['id'])
            count = sum(bool(self.store.get(a['task_id']).get('auto_rework_run_id')) for a in item['attempts'])
            if item['current_task_id'] == task['id'] and count < self.max_auto_rework:
                with self.lock:
                    self.auto_rework_pending.add(task['id'])

    def auto_rework(self, task_id):
        with self.verification.lease_locks(lambda: self.verification.lease_lock_keys(task_id)), self.verification.task_lock(task_id), self.lock:
            task = self.store.get(task_id)
            summary = self.verification.summary(task)
            checks = summary.get('checks', [])
            failed = [c for c in checks if c['outcome'] == 'fail']
            if not self.auto_rework_ready(task, summary) or self.verification.remote_workspace(task):
                return
            item = self.verification.work_item(task_id)
            if item['current_task_id'] != task_id:
                return
            count = sum(bool(self.store.get(a['task_id']).get('auto_rework_run_id')) for a in item['attempts'])
            run_id = summary['verification_run_id']
            request_id = 'auto-rework:' + run_id
            if self.store.by_request(request_id):
                return
            if count >= self.max_auto_rework:
                if summary.get('auto_rework_reason') != '自动返工已达到配置上限':
                    summary['auto_rework_reason'] = '自动返工已达到配置上限'
                    with self.store.connection(write=True) as db:
                        data = dict(summary); data.pop('state', None)
                        db.execute('UPDATE verifications SET data=? WHERE task_id=?', (json.dumps(data), task_id))
                    self.store.event(task_id, 'verification', dict(state='rework_required', reason=summary['auto_rework_reason'], max_auto_rework=self.max_auto_rework))
                return
            prompt = json.dumps(dict(failures=[dict(criterion_id=c['criterion_id'], reason=c['reason'], evidence=c.get('evidence', {})) for c in failed],
                                     artifacts=[dict(logical_id=a['logical_id'], sha256=a['sha256']) for a in self.verification.artifacts(task_id)]), ensure_ascii=False)
            try:
                self.continue_task(request_id, task_id, prompt, task['timeout_seconds'], _auto_rework_run_id=run_id)
            except HubError as error:
                self.store.event(task_id, 'verification', dict(state='rework_required', reason='无法自动返工：' + error.code))

    def resume_task(self, request_id, task_id, intervention_id):
        """确认人工处理已完成；恢复同一任务，不创建子任务。"""
        if any(not isinstance(v, str) or not v or len(v) > 200
               for v in (request_id, task_id, intervention_id)):
            raise HubError('INVALID_ARGUMENT', '恢复参数需要非空字符串，最多 200 字符')
        task = self.store.get(task_id)
        receipts = task.get('resume_receipts', {})
        if request_id in receipts:
            if receipts[request_id] != intervention_id:
                raise HubError('IDEMPOTENCY_CONFLICT', '恢复请求内容发生变化')
            return dict(task_id=task_id, intervention_id=intervention_id, acknowledged=True)
        if intervention_id in receipts.values():
            receipts[request_id] = intervention_id
            self.store.update(task_id, resume_receipts=receipts)
            return dict(task_id=task_id, intervention_id=intervention_id, acknowledged=True)
        intervention = task.get('intervention') or {}
        adapter = self.adapters.get(task['agent'])
        if (task['state'] != 'waiting_for_user' or intervention.get('intervention_id') != intervention_id
                or task_id not in self.active
                or not (task['agent'] == 'muse' or getattr(adapter, 'supports_user_resume', False))):
            raise HubError('NOT_WAITING_FOR_USER', '任务没有等待此人工处理；请先查询原任务')
        if time.time() >= intervention['wait_deadline']:
            raise HubError('USER_WAIT_EXPIRED', '人工等待期限已到，不续发')
        # 相同介入的不同 request_id 已在上方按收据返回，这里只写一次；worker 在发送前移走指令。
        path = self.root / 'logs' / task_id / 'muse-resume.json'
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(dict(intervention_id=intervention_id)), encoding='utf-8')
        temporary.chmod(0o600)
        temporary.replace(path)
        receipts[request_id] = intervention_id
        self.store.update(task_id, state='running', resume_receipts=receipts,
                          intervention=dict(intervention, resume_pending=True))
        return dict(task_id=task_id, intervention_id=intervention_id, acknowledged=True)

    def cancel(self, task_id, reason='用户取消'):
        task = self.store.get(task_id)
        adapter = self.adapters.get(task['agent'])
        remote = getattr(adapter, 'remote_cancel', False)
        if task['state'] == 'queued':
            self.store.finish(task_id, 'cancelled', {'error': reason, 'remote_cancelled': False,
                                                    'cancel_scope': 'not_started'})
        elif task['state'] not in TERMINAL:
            self.store.update(task_id, state='cancelling', cancel_reason=reason)
            if task_id in self.active:
                self.active[task_id]['cancel'].set()
        scope = getattr(adapter, 'cancel_scope',
                        'local_process_tree' if remote else 'local_wait_only')
        if task['state'] == 'queued':
            scope = 'not_started'
        result = self.call('get_result', {'task_id': task_id}) if task['state'] in TERMINAL else {}
        response = {'contract_version': '1.0', 'task_id': task_id, 'state': self.store.get(task_id)['state'],
                    'remote_cancelled': result.get('remote_cancelled', False),
                    'cancel_scope': result.get('cancel_scope', scope)}
        self.scheduler_wakeup.set()
        return response

    def verify(self, task_id, rework_only=False):
        reworking = False
        try:
            with self.lock:
                if rework_only and self.auto_rework_failures.get(task_id, 0) >= 3:
                    return
            if not rework_only:
                self.verification.run(task_id, automatic=True)
            reworking = True
            self.auto_rework(task_id)
            with self.lock:
                self.auto_rework_pending.discard(task_id)
                self.auto_rework_failures.pop(task_id, None)
                self.auto_rework_retry_at.pop(task_id, None)
        except Exception as error:
            with self.lock:
                if reworking:
                    failures = self.auto_rework_failures.get(task_id, 0) + 1
                    self.auto_rework_failures[task_id] = failures
                    if failures >= 3:
                        self.auto_rework_pending.discard(task_id)
                        logging.getLogger(__name__).error('自动返工重试达到上限：%s', type(error).__name__)
                    else:
                        self.auto_rework_pending.add(task_id)
                        self.auto_rework_retry_at[task_id] = time.monotonic() + 2 ** failures
            self.verification_retry_at = time.monotonic() + .2
            try:
                self.store.event(task_id, 'verification_error', {'reason': type(error).__name__})
            except Exception:
                logging.getLogger(__name__).debug('无法记录验收失败事件：%s', task_id, exc_info=True)
        finally:
            with self.lock:
                self.verification_active.pop(task_id, None)
                self.scheduler_wakeup.set()

    def execute(self, task, cancel):
        outcome = None
        try:
            outcome = self._execute_task(task, cancel)
            if outcome is not None:
                self._finish_execution(task, *outcome)
        except Exception as error:
            logging.getLogger(__name__).exception('任务收尾失败：%s', task['id'])
            state, evidence = 'failed', {'error_code': 'EXECUTION_ERROR', 'error': '任务收尾失败，请核对任务日志'}
            if outcome is not None:
                execution_state, result, _ = outcome
                if execution_state != 'succeeded':
                    state, evidence = execution_state, self._failure_evidence(result)
                evidence['postprocessing_error'] = type(error).__name__
            try:
                with self.lock:
                    try:
                        self._quarantine_uncertain_workspace(task, state, evidence)
                        self.store.finish(task['id'], state, evidence)
                    finally:
                        self._release_execution_slot(task)
            except Exception:
                logging.getLogger(__name__).exception('无法持久化任务失败状态：%s', task['id'])
        finally:
            # Normal completion already released the slot under the lock.
            # Once removed, close() can stop waiting for us and close the store.
            with self.lock:
                if task['id'] in self.active:
                    self._release_execution_slot(task)

    @staticmethod
    def _failure_evidence(result):
        evidence = {key: result[key] for key in (
            'error', 'error_code', 'remote_cancelled', 'cancel_scope', 'permissions',
            'remote_observation', 'warning', 'interrupt_requested', 'interrupt_acknowledged',
            'local_process_stopped', 'wait_timeout')
            if key in result}
        if 'merge_blocked' in result and isinstance(result['merge_blocked'], bool):
            evidence['merge_blocked'] = result['merge_blocked']
        summary = Service._ref_integrity_summary(result)
        if summary is not None:
            evidence['ref_integrity'] = summary
        if isinstance(result.get('workspace_modified'), dict):
            # Read-only watch findings (bounded path list or "unverified") are integrity evidence too.
            evidence['workspace_modified'] = result['workspace_modified']
        return Store.safe(evidence)

    def _execute_task(self, task, cancel):
        ident = task['id']
        executor_started = False
        readonly_before = None
        deadline = time.time() + task['timeout_seconds']
        timed_out = threading.Event()
        task['deadline'] = deadline
        watchdog_stop = threading.Event()
        def expire():
            while not watchdog_stop.wait(.1):
                if time.time() >= task['deadline']:
                    timed_out.set(); cancel.set(); return
        timer = threading.Thread(target=expire)
        timer.daemon = True
        if not task.get("acceptance"):
            timer.start()
        try:
            if 'workspace_isolation' not in task and not task.get('workspace'):
                task['workspace_isolation'] = self._resolved_task_isolation(task)
            self._check_task_isolation_supported(task)
            recovered = self._recover_workspace_lineage(task)
            if recovered:
                task.update(recovered)
            prepared = self.workspaces.prepare(task)
            task.update(prepared, deadline=deadline, log_dir=str(self.root / 'logs' / ident),
                        media_artifact_root=str(self.gateway.artifact_root))
            self.store.update(ident, **prepared)
            self.store.event(ident, 'state', {'state': 'running'})
            from .adapters.base import CLI
            cli = isinstance(self.adapters[task['agent']], CLI)
            cli_session = None
            def event(kind, data):
                nonlocal cli_session
                if kind == 'session' and data.get('session_id'):
                    if cli:
                        if data.get('source') != 'cli_init' or cli_session is not None:
                            return
                        cli_session = data['session_id']
                    self.store.update(ident, session_id=data['session_id'])
                if kind == 'accepted':
                    self.store.update(ident, delivery='accepted', baseline=data.get('baseline'))
                if kind in {'waiting_for_user', 'user_wait_resumed'}:
                    with self.lock:
                        current = self.store.get(ident)
                        if current['state'] not in TERMINAL and current['state'] != 'cancelling':
                            task['deadline'] = data['execution_deadline']
                            self.store.update(ident, state='waiting_for_user' if kind == 'waiting_for_user' else 'running',
                                              intervention=self.store.safe(data) if kind == 'waiting_for_user' else None)
                if kind == 'activity':
                    from .activity import normalize_activity
                    try:
                        workspace = str(task.get('cwd') or task.get('workspace') or '')
                        data = normalize_activity(
                            data, workspace, force_provenance='executor_observed')
                    except HubError as error:
                        # Never abort a live executor run over a bad activity frame.
                        self.store.event(ident, 'system', {
                            'message': 'activity normalize failed',
                            'error_code': error.code,
                            'detail': str(error)[:500],
                        })
                        return
                self.store.event(ident, kind, data)
            if task.get("acceptance"):
                self.verification.snapshot(task, cancel)
                self.verification.checkpoint()
                if cancel.is_set():
                    raise HubError("CANCELLED", "任务已取消")
                task["deadline"] = time.time() + task["timeout_seconds"]
                timer.start()
            if cancel.is_set():
                raise HubError('CANCELLED', '任务已取消')
            readonly_before = self._readonly_watch(task)
            executor_started = True
            result = self.adapters[task['agent']].run(task, cancel, event)
            if cli:
                result['session_id'] = cli_session
            elif result.get('session_id'):
                self.store.update(ident, session_id=result['session_id'])
            media_entries = result.get('media_artifacts', [])
            result['media_artifacts'] = self.gateway.register(ident, media_entries)
            self.verification.media(task, media_entries, result['media_artifacts'])
            state = 'timed_out' if timed_out.is_set() else 'cancelled' if cancel.is_set() else 'succeeded'
            if not self._writer_stop_uncertain(task, state, result):
                result['artifacts'] = dict(result.get('artifacts', {}), **self.workspaces.artifacts(task))
        except HubError as error:
            if error.code == 'VERIFICATION_STOPPED' and self.stopping.is_set():
                # 停机时保留在途状态，由 recover 标 interrupted 并隔离工作区。
                return
            state = {'CANCELLED': 'cancelled', 'VERIFICATION_STOPPED': 'cancelled', 'TIMED_OUT': 'timed_out',
                     'DELIVERY_UNKNOWN': 'delivery_unknown', 'REMOTE_STATE_UNKNOWN': 'interrupted'}.get(error.code, 'failed')
            if timed_out.is_set() and state == 'cancelled':
                state = 'timed_out'
            result = dict(error.details, error=str(error), error_code=error.code)
            adapter = self.adapters[task['agent']]
            remote = not adapter.remote_cancel or getattr(adapter, 'cancel_scope', None) in {'remote_session', 'remote_hub_task'}
            if (error.code in {'PROCESS_STREAM_ERROR', 'OUTPUT_TOO_LARGE'}
                    and (result.get('local_process_stopped') is False
                         or (remote and result.get('remote_cancelled') is not True))):
                state = 'interrupted'
                result.setdefault('remote_cancelled', False)
                result.setdefault('cancel_scope', getattr(adapter, 'cancel_scope', None)
                                  or ('remote_session' if remote else 'local_process_tree'))
        except Exception as error:
            # An adapter or Hub bug, not an executor outcome: keep the traceback in daemon.log and a
            # redacted first line in the result; the type name alone left such failures undiagnosable.
            logging.getLogger(__name__).exception('任务执行异常：%s', ident)
            text = str(error).strip()
            detail = redact(text.splitlines()[0][:300]) if text else ''
            state, result = 'failed', {'error': type(error).__name__ + ('：' + detail if detail else ''),
                                       'error_code': 'EXECUTION_ERROR'}
        finally:
            watchdog_stop.set()
            if timer.ident is not None:
                timer.join(1)
        if not executor_started and state in {'cancelled', 'timed_out'}:
            result.update(cancel_scope='not_started', remote_cancelled=False)
        if readonly_before is not None:
            try:
                self._readonly_report(task, readonly_before, result)
            except Exception:
                logging.getLogger(__name__).exception('只读任务目录核对失败：%s', ident)
        return state, result, timed_out

    def _finish_execution(self, task, state, result, timed_out):
        ident = task['id']
        if (state == 'cancelled' and self.stopping.is_set() and not timed_out.is_set()
                and self.store.get(ident)['state'] != 'cancelling'):
            # Service.close() cancelled it, not a user: say so, so the controller can resubmit.
            result.update(error_code='SERVICE_STOPPED', error='服务停止，任务已取消；工作未完成，可重新提交')
        uncertain = self._writer_stop_uncertain(task, state, result)
        if uncertain:
            result.setdefault(
                'workspace_quarantine_reason',
                '执行器停止状态不确定，已隔离工作区并跳过工作区读取与 Git 操作',
            )
            if task.get('mode') == 'edit_worktree':
                result.setdefault(
                    'artifact_skipped_reason',
                    '执行器停止状态不确定，已隔离工作区并跳过产物采集',
                )
                result.setdefault('ref_integrity', {
                    'status': 'not_checked',
                    'reason': 'executor_stop_uncertain',
                    'changed': [],
                    'note': '执行器停止状态不确定，已隔离工作区并跳过引用快照比对（仅报告、不归责、不回滚）',
                })
        else:
            if state != 'succeeded' and task.get('workspace') and task['mode'] == 'edit_worktree':
                if result.get('error_code') != 'WORKSPACE_GIT_TAMPERED':
                    try:
                        result['artifacts'] = dict(result.get('artifacts', {}), **self.workspaces.artifacts(task))
                    except HubError as error:
                        result['artifact_error'] = str(error)
                        if error.code == 'WORKSPACE_GIT_TAMPERED':
                            result['artifact_error_code'] = error.code
            if (result.get('error_code') == 'WORKSPACE_GIT_TAMPERED'
                    or result.get('artifact_error_code') == 'WORKSPACE_GIT_TAMPERED'):
                self.store.event(ident, 'system', {
                    'event': 'workspace_git_tampered',
                    'error_code': 'WORKSPACE_GIT_TAMPERED',
                    'message': result.get('artifact_error') or result.get('error') or '工作区 Git 指针被篡改，已隔离工作区',
                })
            if task.get('mode') == 'edit_worktree' and (task.get('workspace') or task.get('ref_snapshot') is not None):
                try:
                    ref_integrity = self._attribute_ref_changes(task, self.workspaces.check_ref_integrity(task))
                except Exception as error:  # noqa: BLE001 - any failure (git, malformed output) fails closed
                    summary = str(error).strip()[:500] or type(error).__name__
                    ref_integrity = {
                        'status': 'error',
                        'error': summary,
                        'changed': [],
                        'merge_blocked': True,
                        'note': '引用快照比对失败，无法核实其他分支是否被改动；合并前须人工核对',
                    }
                if ref_integrity:
                    result['ref_integrity'] = ref_integrity
                    status = ref_integrity.get('status')
                    if status == 'changed' and ref_integrity.get('changed'):
                        result['merge_blocked'] = True
                        self.store.event(ident, 'system', {
                            'event': 'ref_integrity_changed',
                            'message': 'ref_integrity_changed',
                            'code': 'REF_INTEGRITY_CHANGED',
                            'merge_blocked': True,
                            'changed': ref_integrity.get('changed', []),
                            **({'note': ref_integrity['note']} if 'note' in ref_integrity else {}),
                        })
                    elif status == 'attributed':
                        self.store.event(ident, 'system', {
                            'event': 'ref_integrity_attributed',
                            'merge_blocked': False,
                            'attributed': ref_integrity.get('attributed', []),
                        })
                    elif status not in ('not_checked', 'unchanged', None):
                        if ref_integrity.get('merge_blocked') is True:
                            result['merge_blocked'] = True
                        self.store.event(ident, 'system', {
                            'event': 'ref_integrity_warning',
                            'code': 'REF_INTEGRITY_CHANGED',
                            'changed': ref_integrity.get('changed', []),
                            **({'merge_blocked': ref_integrity['merge_blocked']}
                               if 'merge_blocked' in ref_integrity else {}),
                            **({'note': ref_integrity['note']} if 'note' in ref_integrity else {}),
                            **({'error': ref_integrity['error']} if 'error' in ref_integrity else {}),
                        })
            if state == 'succeeded':
                self._run_quick_check(task, result)
        if result.get('cancel_scope') == 'not_started':
            pass
        elif not self.adapters[task['agent']].remote_cancel and state in {'cancelled', 'timed_out', 'interrupted', 'delivery_unknown'}:
            result.update(remote_cancelled=False, warning='仅停止本地等待；远端可能继续执行')
        elif getattr(self.adapters[task['agent']], 'cancel_scope', None) in {'remote_session', 'remote_hub_task'} and state in {'cancelled', 'timed_out', 'interrupted', 'delivery_unknown'}:
            result.setdefault('remote_cancelled', False)
            if not result['remote_cancelled']:
                result.setdefault('warning', '远端停止未确认；须核对专用 Bot 和私有状态文件')
        result['permissions'] = self.permissions(task)
        result = self.store.safe(result)
        path = self.root / 'results' / (ident + '.json')
        staging = path.with_suffix('.json.tmp')
        try:
            path.parent.mkdir(exist_ok=True)
            staging.write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
            os.replace(staging, path)
            stored_result = dict(self._failure_evidence(result), path=str(path))
        except (OSError, ValueError, TypeError):
            # Keep the failure readable even when the results directory is full.
            # Execution uncertainty/cancellation evidence must survive this fallback.
            stored_result = self._failure_evidence(result)
            stored_result['result_storage_error'] = 'RESULT_PERSISTENCE_ERROR'
            if state == 'succeeded':
                state = 'failed'
                stored_result.update(error_code='RESULT_PERSISTENCE_ERROR', error='无法保存执行结果，请检查数据目录')
        finally:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                pass
        with self.lock:
            if state == 'succeeded' and self.store.get(ident)['state'] == 'cancelling':
                state = 'timed_out' if timed_out.is_set() else 'cancelled'
            self._quarantine_uncertain_workspace(task, state, result)
            self._quarantine_changed_refs(task, result)
            task_fields = {}
            if 'merge_blocked' in result and isinstance(result['merge_blocked'], bool):
                task_fields['merge_blocked'] = result['merge_blocked']
            ref_summary = self._ref_integrity_summary(result)
            if ref_summary is not None:
                task_fields['ref_integrity'] = self.store.safe(ref_summary)
            if task_fields:
                self.store.update(ident, **task_fields)
            if state == 'failed' and self.quota_manager is not None:
                pool = self._local_adapter_pool(task.get('agent'), task.get('node_id'))
                if pool is not None:
                    error_candidates = (
                        result.get('error'),
                        result.get('error_code'),
                        result.get('agy_status'),
                    )
                    if any(is_quota_error_text(text) for text in error_candidates):
                        self.quota_manager.invalidate(pool)
            self.store.finish(ident, state, stored_result)
            try:
                self.verification.track(self.store.get(ident))
                self.verification.ensure(self.store.get(ident))
            except Exception as error:
                self.store.event(ident, 'verification_enqueue_error', {'reason': type(error).__name__})
            finally:
                # Public RPC reads use this same lock: terminal publication and
                # slot release must be observed together, before execute returns.
                self._release_execution_slot(task)

    def _run_quick_check(self, task, result):
        """Run report-only Python quick_check on succeeded local edit_worktree tasks."""
        if task.get('mode') != 'edit_worktree' or not task.get('workspace') or task.get('node_id'):
            return
        if not self.quick_check_config.get('enabled', True):
            return
        if (result.get('error_code') == 'WORKSPACE_GIT_TAMPERED'
                or result.get('artifact_error_code') == 'WORKSPACE_GIT_TAMPERED'):
            return
        adapter = self.adapters.get(task.get('agent'))
        if getattr(adapter, 'cancel_scope', None) == 'remote_hub_task':
            return
        from .quick_check import run_quick_check
        try:
            qc = run_quick_check(
                task['workspace'],
                task.get('baseline'),
                timeout_seconds=self.quick_check_config.get('timeout_seconds', 60),
                enable_ruff=self.quick_check_config.get('ruff', True),
                expected_gitdir=task.get('workspace_gitdir'),
                expected_commondir=task.get('workspace_commondir'),
                excluded_untracked=task.get('excluded_untracked_files', ()),
            )
        except Exception as error:
            logging.getLogger(__name__).exception('代码快检意外失败：%s', task['id'])
            qc = {
                'status': 'error',
                'checked_files': [],
                'findings': [],
                'duration_ms': 0,
                'tool_versions': {},
                'note': f'代码快检执行异常（不影响任务状态）：{type(error).__name__}',
            }
        try:
            qc = self.store.safe(qc)
            result['quick_check'] = qc
        except Exception:
            logging.getLogger(__name__).exception('代码快检结果序列化失败：%s', task['id'])
            return
        try:
            self.store.event(task['id'], 'system', {
                'event': 'quick_check',
                'status': qc.get('status'),
                'message': f"代码快检（{qc.get('status')}）：{qc.get('note', '')}",
                'quick_check': qc,
            })
        except Exception:
            logging.getLogger(__name__).exception('代码快检事件写入失败：%s', task['id'])

    def close(self):
        with self.verification.lock:
            self.stopping.set()
            self.store.notify_change()
            self.scheduler_wakeup.set()
        self.thread.join(5)
        with self.lock:
            workers = list(self.active.values())
            for active in workers:
                active['cancel'].set()
        # Runners stop concurrently, so they share one budget instead of 20-30 s each in turn.
        started = time.monotonic()
        for active in workers:
            remote = getattr(self.adapters[active['agent']], 'cancel_scope', None) in {'remote_session', 'remote_hub_task'}
            budget = self.remote_worker_join_seconds if remote else self.worker_join_seconds
            active['thread'].join(max(0, started + budget - time.monotonic()))
        with self.lock:
            verifiers = list(self.verification_active.values())
        end = time.monotonic() + getattr(self, "verification_join_seconds", 20)
        for worker in verifiers:
            worker.join(max(0, end - time.monotonic()))
        if self.quota_manager is not None:
            self.quota_manager.close()
        # Release pooled SQLite handles so the data directory can be removed (Windows).
        self.store.close()
