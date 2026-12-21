"""Manual cleanup of finished work: bulky events, result files, logs and task worktrees.

Task rows, state events, verification records and idempotency receipts are kept,
so history and replayed requests keep working. Nothing runs unless the user asks.
"""
import json
import shutil
import subprocess
import sqlite3
import time
from pathlib import Path
from .models import HubError, TERMINAL
from .store import Store
from .verification import Verification
from .workspaces import git_common_dir, run_safe_git, verify_worktree_git_pointers, workspace_key

# Verification states that need no further action; anything else keeps the group.
SETTLED_VERIFICATION = frozenset({'passed', 'failed', 'superseded', 'not_requested'})
KEEP_EVENT_KIND = 'state'


def _groups(store):
    """Tasks connected by parent, review or work item membership form one group."""
    tasks = {task['id']: task for task in store.list()}
    parent = {ident: ident for ident in tasks}

    def find(ident):
        while parent[ident] != ident:
            parent[ident] = parent[parent[ident]]
            ident = parent[ident]
        return ident

    def join(left, right):
        if left in tasks and right in tasks:
            parent[find(left)] = find(right)

    for ident, task in tasks.items():
        join(ident, task.get('parent_id'))
    try:
        with store.connection() as db:
            members = db.execute('SELECT work_item_id, task_id FROM work_item_members').fetchall()
    except sqlite3.OperationalError:
        members = []
    first = {}
    for member in members:
        if member['task_id'] in tasks:
            join(member['task_id'], first.setdefault(member['work_item_id'], member['task_id']))
    grouped = {}
    for ident in tasks:
        grouped.setdefault(find(ident), []).append(tasks[ident])
    return list(grouped.values())


def _verification_states(store):
    try:
        with store.connection() as db:
            return {row['task_id']: row for row in db.execute('SELECT * FROM verifications')}
    except sqlite3.OperationalError:
        return {}


def _tree_size(path):
    path = Path(path)
    try:
        if path.is_file():
            return path.stat().st_size
        return sum(item.stat().st_size for item in path.rglob('*') if item.is_file())
    except OSError:
        return 0


def _result_files(root, ident):
    directory = Path(root) / 'results'
    if not directory.is_dir():
        return []
    return [directory / (ident + '.json'), *directory.glob(ident + '.reconciled.*.json')]


def _git(cwd, *args, expected_gitdir=None, expected_commondir=None):
    return run_safe_git(cwd, *args, timeout=60,
                        expected_gitdir=expected_gitdir,
                        expected_commondir=expected_commondir)


def _worktree(root, task):
    """The task's own worktree under the data directory, or None."""
    workspace = task.get('workspace')
    if task.get('mode') != 'edit_worktree' or not workspace:
        return None
    path = Path(workspace)
    owned = Path(root).resolve() / 'worktrees'
    try:
        if path.resolve().parent != owned:
            return None
    except OSError:
        return None
    return path


def _recover_group_workspace_meta(tasks, task):
    """Recover missing workspace_gitdir/workspace_commondir/workspace_branch within the task group."""
    ws = task.get('workspace')
    if not ws:
        return {}
    target_key = workspace_key(ws)
    by_id = {t['id']: t for t in tasks}
    needed = ('workspace_gitdir', 'workspace_commondir', 'workspace_branch')
    found = {k: task[k] for k in needed if task.get(k)}
    visited = set()
    cur = task
    while cur and cur.get('id') not in visited and len(found) < len(needed):
        visited.add(cur.get('id'))
        cur_ws = cur.get('workspace')
        if not cur_ws or workspace_key(cur_ws) != target_key:
            break
        for k in needed:
            if k not in found and cur.get(k):
                found[k] = cur[k]
        cur = by_id.get(cur.get('parent_id'))
    return found


def _worktree_problem(path, task=None, meta=None):
    """Why this worktree must be kept, or None when it is clean (or already gone)."""
    if not path.is_dir():
        return None
    source = meta if isinstance(meta, dict) else (task if isinstance(task, dict) else {})
    expected_gitdir = source.get('workspace_gitdir')
    expected_commondir = source.get('workspace_commondir')
    if expected_commondir is None and isinstance(task, dict) and task.get('cwd'):
        try:
            expected_commondir = str(git_common_dir(task['cwd']))
        except HubError:
            return 'worktree 所属主仓库无法读取'
    try:
        status = _git(path, 'status', '--porcelain', '--untracked-files=all',
                      expected_gitdir=expected_gitdir,
                      expected_commondir=expected_commondir)
    except HubError as error:
        if error.code == 'WORKSPACE_GIT_TAMPERED':
            return 'worktree Git 指针异常（WORKSPACE_GIT_TAMPERED）'
        return 'worktree 状态无法读取'
    except (OSError, subprocess.SubprocessError):
        return 'worktree 状态无法读取'
    if status.returncode:
        return 'worktree 状态无法读取'
    if status.stdout.strip():
        return 'worktree 有未提交改动'
    return None


def plan(store, root, older_than_days, now=None):
    if type(older_than_days) is not int or older_than_days < 1:
        raise HubError('INVALID_ARGUMENT', '--older-than 需要不小于 1 的整数天数')
    cutoff = (time.time() if now is None else now) - older_than_days * 86400
    verifications = _verification_states(store)
    selected, skipped = [], []
    for tasks in _groups(store):
        tasks.sort(key=lambda task: task['created'])
        label = tasks[0]['id']
        reason = None
        if any(task['state'] not in TERMINAL for task in tasks):
            reason = '有未结束的任务'
        elif max(task['updated'] for task in tasks) >= cutoff:
            reason = '最近仍有活动'
        elif any(task.get('workspace_quarantined') for task in tasks):
            reason = '工作区已隔离（workspace_quarantined）'
        else:
            for task in tasks:
                state = Verification.summary_from_row(task, verifications.get(task['id']))['state']
                if state not in SETTLED_VERIFICATION:
                    reason = '验收未完成：' + state
                    break
        worktrees = []
        if reason is None:
            for task in tasks:
                path = _worktree(root, task)
                if path is None:
                    continue
                meta = _recover_group_workspace_meta(tasks, task)
                problem = _worktree_problem(path, task, meta=meta)
                if problem:
                    reason = problem + '：' + task['id']
                    break
                expected_commondir = meta.get('workspace_commondir')
                if expected_commondir is None and task.get('cwd'):
                    try:
                        expected_commondir = str(git_common_dir(task['cwd']))
                    except HubError:
                        expected_commondir = None
                worktrees.append(dict(
                    task_id=task['id'],
                    path=str(path),
                    cwd=task['cwd'],
                    expected_gitdir=meta.get('workspace_gitdir'),
                    expected_commondir=expected_commondir,
                    workspace_branch=meta.get('workspace_branch'),
                ))
        if reason:
            skipped.append(dict(root_task_id=label, tasks=len(tasks), reason=reason))
            continue
        ids = [task['id'] for task in tasks]
        with store.connection() as db:
            marks = ','.join('?' * len(ids))
            count, size = db.execute(
                f'SELECT COUNT(*), COALESCE(SUM(LENGTH(data)), 0) FROM events '
                f'WHERE task_id IN ({marks}) AND kind != ?', (*ids, KEEP_EVENT_KIND)).fetchone()
        files = [path for ident in ids for path in _result_files(root, ident) if path.exists()]
        logs = [Path(root) / 'logs' / ident for ident in ids if (Path(root) / 'logs' / ident).is_dir()]
        selected.append(dict(root_task_id=label, task_ids=ids, events=count, bytes=size
                             + sum(_tree_size(path) for path in files + logs),
                             result_files=[str(path) for path in files], log_dirs=[str(path) for path in logs],
                             worktrees=worktrees))
    return dict(older_than_days=older_than_days, groups=selected, skipped=skipped,
                total_events=sum(group['events'] for group in selected),
                total_bytes=sum(group['bytes'] for group in selected))


def _persist_quarantine(store, task_id, workspace_path):
    """Persist workspace_quarantined=True even on terminal tasks (Store.update ignores TERMINAL)."""
    with store.connection(write=True) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT data FROM tasks WHERE id=?', (task_id,)).fetchone()
        if not row:
            return
        data = json.loads(row['data'])
        data['workspace'] = str(workspace_path)
        data['workspace_quarantined'] = True
        db.execute(
            'UPDATE tasks SET data=?, updated=?, workspace_quarantined=1 WHERE id=?',
            (json.dumps(data, ensure_ascii=False), time.time(), task_id),
        )


def _remove_worktree(item, store=None):
    path = Path(item['path'])
    if store is not None:
        try:
            task = store.get(item['task_id'])
        except HubError:
            task = None
        if task and task.get('workspace_quarantined'):
            return '移除 worktree 失败：工作区已隔离（workspace_quarantined）'
    if path.is_dir():
        expected_gitdir = item.get('expected_gitdir')
        expected_commondir = item.get('expected_commondir')
        if expected_commondir is None and item.get('cwd'):
            try:
                expected_commondir = str(git_common_dir(item['cwd']))
            except HubError:
                return '移除 worktree 失败：worktree 所属主仓库无法读取'
        try:
            verify_worktree_git_pointers(
                path,
                expected_gitdir=expected_gitdir,
                expected_commondir=expected_commondir,
            )
        except HubError as error:
            if error.code == 'WORKSPACE_GIT_TAMPERED':
                if store is not None:
                    _persist_quarantine(store, item['task_id'], path)
                    store.event(item['task_id'], 'system', {
                        'event': 'workspace_git_tampered',
                        'error_code': 'WORKSPACE_GIT_TAMPERED',
                        'message': str(error),
                    })
                return '移除 worktree 失败：worktree Git 指针异常（WORKSPACE_GIT_TAMPERED）'
            return '移除 worktree 失败：' + str(error)[:200]
        try:
            removed = _git(item['cwd'], 'worktree', 'remove', str(path))
        except (HubError, OSError, subprocess.SubprocessError) as error:
            # e.g. the filter-config probe failed closed: skip this group, keep sweeping the rest.
            return '移除 worktree 失败：' + (str(error).strip()[:200] or type(error).__name__)
        if removed.returncode:
            return '移除 worktree 失败：' + removed.stderr.strip()[:200]
    # The branch only holds the baseline unless the agent committed; -d refuses unmerged work.
    branch_name = item.get('workspace_branch') or ('hub/' + item['task_id'])
    try:
        branch = _git(item['cwd'], 'branch', '-d', branch_name)
    except (HubError, OSError, subprocess.SubprocessError) as error:
        # The branch state is unknown: keep the whole group (results, logs, events) for a later run.
        return '移除分支 ' + branch_name + ' 失败：' + (str(error).strip()[:200] or type(error).__name__)
    return None if not branch.returncode else '保留分支 ' + branch_name + '：' + branch.stderr.strip()[:200]


def _delete(path):
    path = Path(path)
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    except OSError as error:
        return '无法删除 ' + str(path) + '：' + type(error).__name__
    return None


def apply(store, root, report):
    """Carry out a plan() report. Worktrees go first; a failure keeps the rest of the group."""
    done, warnings = [], []
    for group in report['groups']:
        blocked = None
        for item in group['worktrees']:
            message = _remove_worktree(item, store=store)
            if message and message.startswith('移除'):
                blocked = message
                break
            if message:
                warnings.append(message)
        if blocked:
            warnings.append(group['root_task_id'] + ' 已跳过：' + blocked)
            continue
        for path in group['result_files'] + group['log_dirs']:
            message = _delete(path)
            if message:
                warnings.append(message)
        ids = group['task_ids']
        with store.connection(write=True) as db:
            db.execute('BEGIN IMMEDIATE')
            marks = ','.join('?' * len(ids))
            db.execute(f'DELETE FROM events WHERE task_id IN ({marks}) AND kind != ?', (*ids, KEEP_EVENT_KIND))
        done.append(group['root_task_id'])
    return dict(pruned=done, warnings=warnings)


def vacuum(path):
    connection = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    try:
        connection.execute('VACUUM')
    finally:
        connection.close()


def run(root, older_than_days, apply_changes=False, compact=False):
    root = Path(root)
    path = root / 'tasks.db'
    if not path.is_file():
        raise HubError('NO_DATA', '数据目录里没有 tasks.db：' + str(root))
    store = Store(path)
    report = plan(store, root, older_than_days)
    report['dry_run'] = not apply_changes
    if apply_changes:
        report.update(apply(store, root, report))
        if compact:
            try:
                vacuum(path)
                report['vacuumed'] = True
            except sqlite3.Error as error:
                report['vacuumed'] = False
                report.setdefault('warnings', []).append('VACUUM 失败：' + type(error).__name__)
    return report
