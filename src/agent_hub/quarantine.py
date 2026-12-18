"""Find and explicitly clear workspace quarantine.

Daemon recovery quarantines a workspace whose old execution state is unknown
and blocks new submissions there. Submission errors name the blocking tasks;
an operator inspects them and clears the mark with `agent-hub clear-quarantine`.
"""
from pathlib import Path
from .models import DEFAULT_WORKSPACE_ISOLATION, HubError, TERMINAL
from .workspaces import Workspaces, workspace_key

CLEAR_HINT = '人工核对旧任务的工作区与进程后，运行 agent-hub clear-quarantine <task_id 或路径> --apply 解除'


def isolation_workspace(workspaces, task):
    """Workspace a task occupies for admission and quarantine checks."""
    try:
        return workspaces.planned_workspace(
            task, isolation=task.get('workspace_isolation', DEFAULT_WORKSPACE_ISOLATION))
    except HubError:
        if task.get('workspace_isolation') != 'clone':
            raise
        # Clone isolation was removed. A legacy record without a stored workspace
        # must not break scheduling; holding its source checkout is the safe side.
        return task.get('workspace') or task['cwd']


def blockers(store, workspaces, path):
    """Quarantined tasks that block submissions into path (same rule as submit)."""
    key = workspace_key(path)
    return [t for t in store.list_quarantined() if workspace_key(isolation_workspace(workspaces, t)) == key]


def summary(task):
    return {'task_id': task['id'], 'agent': task.get('agent'), 'state': task['state'],
            'created': task.get('created'), 'cwd': task.get('cwd')}


def clear(store, data_dir, target, reason, apply_changes=False):
    """Dry run by default. target is a quarantined task id or a workspace path."""
    if not isinstance(target, str) or not target:
        raise HubError('INVALID_ARGUMENT', '需要 task_id 或工作区路径')
    workspaces = Workspaces(Path(data_dir))
    quarantined = store.list_quarantined()
    matched = [t for t in quarantined if t['id'] == target]
    if not matched:
        if not Path(target).exists():
            raise HubError('NOT_FOUND', '没有匹配的隔离任务，路径也不存在')
        matched = blockers(store, workspaces, target)
    running = [summary(t) for t in matched if t['state'] not in TERMINAL]
    if running:
        raise HubError('WORKSPACE_BUSY', '仍有未结束的任务，不能解除隔离', {'tasks': running})
    tasks = [summary(t) for t in matched]
    cleared = store.clear_workspace_quarantine([t['task_id'] for t in tasks], reason) if apply_changes and tasks else []
    return {'applied': bool(apply_changes), 'tasks': tasks, 'cleared': cleared}
