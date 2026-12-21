"""Workspace isolation choice and integrity checks, mixed into Service.

Decides each task's isolation, recovers planned and lineage workspaces, and judges
what a stopped writer may have left: changed refs are attributed, uncertain
workspaces quarantined. State lives on Service; this module holds only the behaviour.
"""
import re
import subprocess
from .models import DEFAULT_WORKSPACE_ISOLATION, HubError
from . import quarantine
from .store import WORKER_HELD_STATES
from .workspaces import (commit_reachable_from_branches, is_fast_forward, readonly_changes, readonly_state,
                         task_isolation, workspace_key)


class WorkspaceIntegrityMixin:
    def _readonly_watch(self, task):
        """Snapshot the directory before a read-only run that nothing enforces, else None.

        Codex without a sandbox keeps read_only by prompt alone, and Antigravity's
        disposable copy does not stop writes by absolute path. Nothing is undone; the
        controller learns from result.workspace_modified that the directory changed.
        """
        if task.get('mode') not in {'read_only', 'delegate'} or task.get('node_id'):
            return None
        policy = self.permissions(task)
        if policy.get('enforced') is True and policy.get('allows_write') is False:
            return None
        if getattr(self.adapters.get(task.get('agent')), 'cancel_scope', None) == 'remote_hub_task':
            return None  # runs on another machine; its cwd is not this one's
        return readonly_state(task['cwd'])

    def _readonly_report(self, task, before, result):
        """Record in the result, and as an event, what changed during a watched read-only run."""
        if isinstance(before, dict) and 'unverified' in before:
            unverified_error = before['unverified']
            after = None
        else:
            after = readonly_state(task['cwd'])
            if after is None:
                # The start snapshot saw a git work tree and now there is none (.git deleted
                # or moved): nothing can be compared, so this is unverified, not "no change".
                unverified_error = '运行结束时工作目录已不在 git 工作树内（.git 被删除或移走）'
            else:
                unverified_error = after.get('unverified')
        if unverified_error is not None:
            report = {
                'status': 'unverified',
                'error': str(unverified_error or ''),
                'note': '无法核实只读任务是否改动了工作目录，请人工核对',
            }
            result['workspace_modified'] = report
            self.store.event(task['id'], 'system', {
                'message': '无法核实只读任务是否改动了工作目录',
                'workspace_modified': report,
            })
            return
        changes = readonly_changes(before, after) if after is not None else {}
        if changes:
            changes['note'] = '只读任务运行期间目录发生变化；可能来自本任务，也可能来自同时运行的其他任务或用户。未自动回滚'
            result['workspace_modified'] = changes
            self.store.event(task['id'], 'system', {'message': '只读任务运行期间工作目录发生变化',
                                                     'workspace_modified': changes})

    def _resolved_task_isolation(self, task):
        # Only submit() solidifies adapter.isolation; a legacy record without the key is worktree.
        return task.get('workspace_isolation', DEFAULT_WORKSPACE_ISOLATION)

    @staticmethod
    def _initial_isolation(spec, adapter):
        """Isolation solidified in the same INSERT as the task (outside the idempotency digest)."""
        if 'workspace_isolation' in spec or spec.get('workspace'):
            return None
        return {'workspace_isolation': getattr(adapter, 'isolation', None) or DEFAULT_WORKSPACE_ISOLATION}

    @staticmethod
    def _adapter_supported_isolation(adapter):
        supported = getattr(adapter, 'supported_isolation', None)
        inner = getattr(adapter, '_executor', None)
        if supported is None and inner is not None:
            supported = getattr(inner, 'supported_isolation', None)
        if supported is None:
            supported = (DEFAULT_WORKSPACE_ISOLATION,)
        if not isinstance(supported, (list, tuple, set, frozenset)):
            return ()
        return tuple(supported)

    def _check_task_isolation_supported(self, task):
        """Re-check the recorded isolation against the adapter that will actually run the task.

        A task queued under an older config must never reach an adapter that does not
        support its recorded isolation after a restart or config change.
        """
        isolation = task_isolation(task)
        adapter = self.adapters[task['agent']]
        if isolation not in self._adapter_supported_isolation(adapter):
            raise HubError('UNSUPPORTED_ISOLATION',
                           f'执行器 {task["agent"]} 不支持任务记录的工作区隔离方式 {isolation}，已拒绝准备工作区',
                           {'workspace_isolation': isolation})

    def _recover_planned_workspace(self, task):
        """edit_worktree with no persisted workspace: planned path, never the source checkout.

        Other modes return None so recover does not invent a workspace for them.
        """
        if task.get('mode') != 'edit_worktree' or task.get('workspace'):
            return None
        try:
            planned = self._isolation_workspace(task)
        except HubError:
            return None
        if not isinstance(planned, str) or not planned:
            return None
        cwd = task.get('cwd')
        if isinstance(cwd, str) and cwd and workspace_key(planned) == workspace_key(cwd):
            return None
        return planned

    def _isolation_workspace(self, task):
        """Workspace used for occupancy, admission and quarantine.

        Planned edit_worktree path when the row has no workspace yet, never the source checkout.
        """
        return quarantine.isolation_workspace(self.workspaces, task)

    def _workspaces_pending_isolation(self):
        """Workspaces of in-flight tasks whose runner is already gone.

        Held until isolation is persisted. Tasks still in `active` are counted
        from that map by the dispatcher.
        """
        held = set()
        for task in self.store.list(WORKER_HELD_STATES):
            if task['id'] in self.active:
                continue
            held.add(workspace_key(self._isolation_workspace(task)))
        return held

    def _recover_workspace_lineage(self, task):
        """Recover missing workspace_gitdir/workspace_commondir/workspace_branch from ancestor chain."""
        workspace = task.get('workspace')
        if task.get('mode') != 'edit_worktree' or not workspace:
            return {}
        # Lineage back-fill is a worktree-only legacy repair: a record missing identity
        # fields is tampered and must fail closed in the backend, never be patched from ancestors.
        if task_isolation(task) != 'worktree':
            return {}
        target_key = workspace_key(workspace)
        needed = ('workspace_gitdir', 'workspace_commondir', 'workspace_branch')
        recovered = {k: task[k] for k in needed if task.get(k)}
        if len(recovered) == len(needed):
            return {}
        visited = set()
        current = task
        while current and current.get('id') not in visited:
            visited.add(current.get('id'))
            cur_ws = current.get('workspace')
            if not cur_ws or workspace_key(cur_ws) != target_key:
                break
            for key in needed:
                if key not in recovered and current.get(key):
                    recovered[key] = current[key]
            if len(recovered) == len(needed):
                break
            parent_id = current.get('parent_id')
            if not parent_id:
                break
            try:
                current = self.store.get(parent_id)
            except HubError:
                break
        return {k: v for k, v in recovered.items() if not task.get(k)}

    def _writer_stop_uncertain(self, task, state, result):
        if result.get('error_code') == 'EXECUTION_LOST':
            return True
        if result.get('cancel_scope') == 'not_started':
            return False
        if result.get('local_process_stopped') is False:
            return True
        if state in {'interrupted', 'delivery_unknown'}:
            return True
        adapter = self.adapters[task['agent']]
        remote = (not adapter.remote_cancel or
                  getattr(adapter, 'cancel_scope', None) in {'remote_session', 'remote_hub_task'})
        if state in {'cancelled', 'timed_out'} and remote and result.get('remote_cancelled') is not True:
            return True
        return False

    def _quarantine_uncertain_workspace(self, task, state, result):
        if (result.get('error_code') == 'WORKSPACE_GIT_TAMPERED'
                or result.get('artifact_error_code') == 'WORKSPACE_GIT_TAMPERED'
                or self._writer_stop_uncertain(task, state, result)):
            # Called under Service.lock before terminal publication/slot release.
            # Persist the reservation so both queued work and new submissions see it.
            self._mark_workspace_quarantined(task)

    def _mark_workspace_quarantined(self, task):
        self.store.update(task['id'], workspace=self._isolation_workspace(task),
                          workspace_quarantined=True)

    def _quarantine_changed_refs(self, task, result):
        """Isolate the worktree when other branches moved; task state stays as executed."""
        info = result.get('ref_integrity') or {}
        if not isinstance(info, dict):
            return
        if str(info.get('source') or '').startswith('remote:'):
            return
        adapter = self.adapters.get(task['agent'])
        if getattr(adapter, 'cancel_scope', None) == 'remote_hub_task':
            return
        if info.get('status') == 'changed' and info.get('changed'):
            self._mark_workspace_quarantined(task)

    def _ref_change_reason(self, task, item):
        """Why another branch changed during this task, if Hub can tell; None otherwise.

        Only changes that cannot lose commits are attributed: an added branch, a
        deleted branch whose tip is still on another branch, a fast-forward of
        another active Hub task's branch, and a fast-forward of a branch in the
        controller namespaces (``controller_ref_prefixes``, e.g. review/ and
        stage/). Any other move (rewind, jump to an unrelated commit), and any
        git error, stays unexplained so it still blocks the merge.
        """
        ref, change = item.get('ref'), item.get('change')
        if not isinstance(ref, str) or not ref.startswith('refs/heads/'):
            return None
        name = ref[len('refs/heads/'):]
        cwd = task.get('cwd')
        try:
            other_id = name[len('hub/'):] if name.startswith('hub/') else None
            if other_id is not None:
                if not re.fullmatch(r'[0-9a-f]{32}', other_id) or other_id == task['id']:
                    return None
                try:
                    other = self.store.get(other_id)
                except HubError:
                    return None
                if change == 'added':
                    return 'hub_task_lifecycle'
                if change == 'deleted' and commit_reachable_from_branches(cwd, item.get('before')):
                    return 'hub_task_lifecycle'
                if (change == 'moved' and other.get('mode') == 'edit_worktree'
                        and other.get('updated', 0) >= task.get('created', 0)
                        and is_fast_forward(cwd, item.get('before'), item.get('after'))):
                    return 'hub_task_commits'
                return None
            if name.startswith(self.controller_ref_prefixes):
                if change == 'added':
                    return 'controller_namespace'
                if change == 'deleted' and commit_reachable_from_branches(cwd, item.get('before')):
                    return 'controller_namespace'
                if change == 'moved' and is_fast_forward(cwd, item.get('before'), item.get('after')):
                    return 'controller_namespace'
            return None
        except (HubError, OSError, subprocess.SubprocessError):
            return None

    def _attribute_ref_changes(self, task, info):
        """Split changed refs into attributable ones (no block) and unexplained ones."""
        if not isinstance(info, dict) or info.get('status') != 'changed' or not info.get('changed'):
            return info
        unexplained, attributed = [], []
        for item in info['changed']:
            reason = self._ref_change_reason(task, item) if isinstance(item, dict) else None
            if reason:
                attributed.append(dict(item, attributed_to=reason))
            else:
                unexplained.append(item)
        if not attributed:
            return info
        if unexplained:
            return dict(info, changed=unexplained, attributed=attributed)
        return {'status': 'attributed', 'changed': [], 'attributed': attributed, 'merge_blocked': False,
                'note': '其他分支的变化均来自 Hub 自身任务的分支，或总控命名空间内的新增、可达删除与快进，未阻断合并'}

    @staticmethod
    def _ref_integrity_summary(result):
        info = result.get('ref_integrity')
        if not isinstance(info, dict):
            return None
        changed_refs = []
        for item in info.get('changed') or []:
            if isinstance(item, dict) and isinstance(item.get('ref'), str):
                changed_refs.append(item['ref'])
            elif isinstance(item, str):
                changed_refs.append(item)
        summary = {
            'status': info.get('status'),
            'changed': changed_refs,
        }
        attributed = [item['ref'] for item in info.get('attributed') or []
                      if isinstance(item, dict) and isinstance(item.get('ref'), str)]
        if attributed:
            summary['attributed'] = attributed
        if isinstance(info.get('source'), str) and info['source']:
            summary['source'] = info['source']
        if 'merge_blocked' in info and isinstance(info['merge_blocked'], bool):
            summary['merge_blocked'] = info['merge_blocked']
        return summary
