"""Read-only "live" projection for a dashboard kept open beside the controller chat.

One request returns everything a side pane needs: what needs attention, what is
running (current step, recent steps, latest message, branch and diff stats),
what is queued and why, what finished recently, and Hub capacity. Tasks can be
filtered by the controller label set at submit time (e.g. an Orca worktree).
No adapters are probed and no controller state is written.
"""
import json
import re
import threading
import time
from collections import Counter

from .dashboard import _text, review_verdict, scoped_reviews
from .models import DEFAULT_PER_AGENT_CONCURRENCY
from .workspaces import run_safe_git, workspace_key

ACTIVE = ('queued', 'running', 'cancelling', 'waiting_for_user')
ATTENTION_STATES = frozenset({'failed', 'timed_out', 'interrupted', 'delivery_unknown', 'waiting_for_user'})
MAX_ROWS = 300
ATTENTION_LIMIT = 50
RECENT_LIMIT = 20
GIT_TIMEOUT = 3
OUTCOME_CACHE = 500
STEP_LIMIT = 6
DIFF_TTL = 10.0
_PRIORITY = re.compile(r'\bP([01])\b')
# A controller closes an attention item it handled without a follow-up task (accepted a
# finding, merged after checking a block) with record_activity(kind=system, operation_id=this).
RESOLVED_OPERATION = 'attention.resolved'
# Deployment of c9e3eda on MBP, 2026-12-24 23:02:51 Asia/Shanghai.
EXPLICIT_REVIEW_SINCE = 1798124571
_RECHECK = re.compile(r'复审|复核|复查|重新审核|\bre-review\b', re.I)
_REJECTED = {'REVISION_REQUIRED', 'REJECT', 'REJECTED', 'FAIL', 'FAILED'}
SUMMARY_SCAN_LINES = 8
_SUMMARY_HEADING = re.compile(r'(?:改动摘要|变更摘要|修改摘要|摘要|总结|结论|结果|summary|changes|result)\s*(?:[:：]\s*(.*)|$)',
                              re.IGNORECASE)
_MD_LINK = re.compile(r'\[([^\]]*)\]\((?:\[[^\]]*\]|[^)\s])*\)?')


def _plain(text):
    """Display text for one markdown line: links become their label, emphasis/code marks and list markers go."""
    text = _MD_LINK.sub(r'\1', text).replace('**', '').replace('__', '').replace('`', '')
    return ' '.join(text.split()).strip(' #*>-')


def _summary_head(lines):
    """First content of a summary section (改动摘要/Summary…) near the top, skipping progress chatter before it."""
    seen = 0
    for index, line in enumerate(lines):
        plain = _plain(line)
        if not plain:
            continue
        seen += 1
        if seen > SUMMARY_SCAN_LINES:
            break
        match = _SUMMARY_HEADING.fullmatch(plain)
        if match:
            return match.group(1) or next((p for p in map(_plain, lines[index + 1:]) if p), '')
    return ''


def _clip(value, limit):
    return _text(value if value is not None else '')[:limit]


class LiveView:
    def __init__(self, service, diff_cache=None, lock=None, outcome_cache=None):
        self.service = service
        self.store = service.store
        self.diff_cache = diff_cache if diff_cache is not None else {}
        self.outcome_cache = outcome_cache if outcome_cache is not None else {}
        self.lock = lock or threading.Lock()

    # ---- capacity ---------------------------------------------------------
    def capacity(self):
        service = self.service
        with service.lock:
            active = [dict(agent=a.get('agent'), workspace=a.get('workspace')) for a in service.active.values()]
            adapters = sorted(service.adapters.items())
        used = Counter(a['agent'] for a in active)
        with self.store.connection() as db:
            queued = Counter(row['agent'] for row in db.execute(
                "SELECT json_extract(data, '$.agent') AS agent FROM tasks WHERE state='queued'"))
        quota = getattr(service, 'quota_manager', None)
        if quota is not None:
            quota.refresh_async()  # Background only: a dashboard poll never waits for the quota source.
        agents = []
        readings = {}
        for name, adapter in adapters:
            item = dict(name=_text(name), used=used.get(name, 0), queued=queued.get(name, 0),
                        limit=service.per_agent_concurrency.get(name, DEFAULT_PER_AGENT_CONCURRENCY),
                        modes=[_text(m) for m in getattr(adapter, 'capabilities', []) if m != 'continue'])
            model = getattr(adapter, 'model', None)
            if isinstance(model, str) and model:
                item['model'] = _clip(model, 120)
            policy = None
            for mode in ('edit_worktree', 'read_only', 'delegate'):
                if mode in item['modes'] and hasattr(adapter, 'permission_policy'):
                    try:
                        policy = adapter.permission_policy(mode)
                    except Exception:
                        policy = None
                    break
            if isinstance(policy, dict) and isinstance(policy.get('os_sandbox'), bool):
                item['os_sandbox'] = policy['os_sandbox']
            pool = service._local_adapter_pool(name) if quota is not None else None
            provider = service._local_adapter_provider(name)
            if provider:
                item['provider'] = _text(provider)
            if pool:
                if pool not in readings:
                    readings[pool] = quota.peek(pool, include_windows=True)
                item['quota'] = readings[pool]
            agents.append(item)
        return {'global': {'limit': service.concurrency, 'used': len(active), 'queued': sum(queued.values())},
                'agents': agents, 'active_workspaces': [a['workspace'] for a in active if a['workspace']]}

    # ---- per-task details ---------------------------------------------------
    def _recent_events(self, task_id, limit=60):
        with self.store.connection() as db:
            rows = db.execute("SELECT kind, data, timestamp FROM events WHERE task_id=? AND kind IN "
                              "('activity', 'message', 'stalled') ORDER BY seq DESC LIMIT ?", (task_id, limit)).fetchall()
        events = []
        for row in rows:
            try:
                data = json.loads(row['data'])
            except ValueError:
                continue
            events.append((row['kind'], data if isinstance(data, dict) else {}, row['timestamp']))
        return events

    @staticmethod
    def _step(data, at):
        operation = data.get('operation') if isinstance(data.get('operation'), dict) else {}
        target = (operation.get('command_display') or operation.get('path_display')
                  or operation.get('tool_name') or data.get('title') or data.get('kind'))
        step = dict(kind=_clip(data.get('kind'), 40), tool=_clip(operation.get('tool_name') or data.get('title'), 80),
                    target=_clip(target, 240), status=_clip(data.get('status'), 20), at=at)
        if type(operation.get('exit_code')) is int:
            step['exit_code'] = operation['exit_code']
        return step

    def _activity(self, task):
        steps, seen, message, stalled_at, last_event = [], set(), None, None, None
        for kind, data, at in self._recent_events(task['id']):
            last_event = last_event or at
            if kind == 'message' and message is None and data.get('role', 'assistant') == 'assistant':
                text = _clip(data.get('message'), 400).strip()
                if text:
                    message = {'text': text, 'at': at}
            elif kind == 'stalled' and stalled_at is None:
                stalled_at = at
            elif kind == 'activity':
                ident = data.get('operation_id') or id(data)
                if ident in seen:
                    continue
                seen.add(ident)
                if len(steps) < STEP_LIMIT:
                    steps.append(self._step(data, at))
        steps.reverse()
        current = steps[-1] if steps and steps[-1]['status'] == 'started' else None
        return dict(steps=steps, current=current, message=message, stalled_at=stalled_at, last_event_at=last_event)

    def _branch(self, task, live):
        branch = task.get('workspace_branch')
        if task.get('mode') != 'edit_worktree' or not isinstance(branch, str):
            return None
        info = {'name': _clip(branch, 120)}
        baseline = task.get('baseline')
        if isinstance(baseline, str) and re.fullmatch(r'[0-9a-f]{40}', baseline):
            info['baseline'] = baseline[:7]
        if live and isinstance(baseline, str) and task.get('workspace') and not task.get('workspace_quarantined'):
            stats = self._diffstat(task)
            if stats:
                info.update(stats)
        return info

    def _diffstat(self, task):
        key = task['id']
        now = time.monotonic()
        with self.lock:
            cached = self.diff_cache.get(key)
            if cached and now - cached[0] < DIFF_TTL:
                return cached[1]
        stats = None
        try:
            pointers = dict(expected_gitdir=task.get('workspace_gitdir'), expected_commondir=task.get('workspace_commondir'))
            numstat = run_safe_git(task['workspace'], 'diff', '--numstat', task['baseline'], timeout=GIT_TIMEOUT, **pointers)
            commits = run_safe_git(task['workspace'], 'rev-list', '--count', task['baseline'] + '..HEAD',
                                   timeout=GIT_TIMEOUT, **pointers)
            if numstat.returncode == 0:
                files, added, deleted = [], 0, 0
                for line in numstat.stdout.splitlines():
                    parts = line.split('\t', 2)
                    if len(parts) != 3:
                        continue
                    files.append(_clip(parts[2].rsplit('/', 1)[-1], 120))
                    added += int(parts[0]) if parts[0].isdigit() else 0
                    deleted += int(parts[1]) if parts[1].isdigit() else 0
                untracked = run_safe_git(task['workspace'], 'ls-files', '--others', '--exclude-standard', '-z',
                                         timeout=GIT_TIMEOUT, **pointers)
                new_files = [name for name in untracked.stdout.split('\0') if name] if untracked.returncode == 0 else []
                files += [_clip(name.rsplit('/', 1)[-1], 120) for name in new_files]
                stats = dict(files=len(files), file_names=files[:5], insertions=added, deletions=deleted,
                             new_files=len(new_files))
                if commits.returncode == 0 and commits.stdout.strip().isdigit():
                    stats['commits'] = int(commits.stdout.strip())
        except Exception:
            stats = None
        with self.lock:
            self.diff_cache[key] = (now, stats)
            for stale in [k for k, (t, _) in self.diff_cache.items() if now - t > 10 * DIFF_TTL]:
                del self.diff_cache[stale]
        return stats

    def _outcome(self, task, *, review):
        """First line of the answer and, for reviews, the verdict and P0/P1 count (cached per update)."""
        # Historical links can change a descendant's role without touching its timestamp.
        key = (task['id'], task['updated'], review)
        with self.lock:
            cached = self.outcome_cache.get(key)
        if cached is not None:
            return cached
        outcome = self._read_outcome(task, review=review)
        with self.lock:
            if len(self.outcome_cache) >= OUTCOME_CACHE:
                self.outcome_cache.pop(next(iter(self.outcome_cache)))
            self.outcome_cache[key] = outcome
        return outcome

    def _read_outcome(self, task, *, review):
        try:
            result = self.store.read_result(task)
        except Exception:
            result = None
        if not isinstance(result, dict):
            return {}
        outcome = {}
        answer = result.get('answer') if isinstance(result.get('answer'), str) else ''
        lines = answer.splitlines()
        head = ''
        if review and answer:
            verdict, index = review_verdict(lines, task.get('prompt'))
            if verdict:
                outcome['verdict'] = verdict
                head = next((p for p in map(_plain, lines[index + 1:]) if p), '') or _plain(lines[index])
            outcome['blocking_findings'] = len(_PRIORITY.findall(answer))
        if not head:
            # Executors often open with progress chatter ("测试正在后台运行…") before the report.
            head = _summary_head(lines) or next((p for p in map(_plain, lines) if p), '')
        if head:
            outcome['answer_head'] = _clip(head, 200)
        if isinstance(result.get('error'), str):
            outcome['error'] = _clip(result['error'], 300)
        if isinstance(result.get('error_code'), str):
            outcome['error_code'] = _clip(result['error_code'], 64)
        return outcome

    def _card(self, task, live, now, *, review):
        prompt = _text(task.get('prompt', '')).strip()
        card = dict(id=task['id'], agent=_text(task.get('agent', '')), mode=_text(task.get('mode', '')),
                    state=_text(task['state']), relation='review' if review else _clip(task.get('work_relation'), 32),
                    related_task_id=_clip(task.get('work_related_task_id'), 64) or None,
                    work_item_id=_clip(task.get('work_item_id'), 64) or None,
                    controller=_clip(task.get('controller'), 64) or None,
                    title=prompt.splitlines()[0][:160] if prompt else task['id'],
                    created=task['created'], updated=task['updated'],
                    timeout_seconds=task.get('timeout_seconds'))
        if task.get('merge_blocked') or (task.get('ref_integrity') or {}).get('merge_blocked'):
            card['merge_blocked'] = True
        if task.get('workspace_quarantined'):
            card['quarantined'] = True
        if live:
            card.update(self._activity(task))
            card['elapsed'] = max(0, int(now - task['created']))
        else:
            card.update(self._outcome(task, review=review))
            card['duration'] = max(0, int(task['updated'] - task['created']))
        branch = self._branch(task, live)
        if branch:
            card['branch'] = branch
        return card

    def _queue_reason(self, task, capacity):
        service = self.service
        agent = task.get('agent')
        used = next((a['used'] for a in capacity['agents'] if a['name'] == agent), 0)
        limit = service.per_agent_concurrency.get(agent, DEFAULT_PER_AGENT_CONCURRENCY)
        if capacity['global']['used'] >= capacity['global']['limit']:
            return '全局并发已满（%d/%d）' % (capacity['global']['used'], capacity['global']['limit'])
        if used >= limit:
            return '%s 并发已满（%d/%d）' % (agent, used, limit)
        try:
            from .quarantine import isolation_workspace
            key = workspace_key(isolation_workspace(service.workspaces, task))
            if key in {workspace_key(w) for w in capacity['active_workspaces']}:
                return '等待同目录的任务释放'
        except Exception:
            pass
        return '等待调度'

    @staticmethod
    def _followup(task, followups):
        """Earliest task created after this one ended that targets it, its target or its parent; else None."""
        updated, best = task['updated'], None
        for ref in (task.get('id'), task.get('work_related_task_id'), task.get('parent_id')):
            if not ref:
                continue
            for created, uid in followups.get(ref, ()):
                if uid != task['id'] and created > updated and (best is None or created < best[0]):
                    best = (created, uid)
        return best[1] if best else None

    def _resolutions(self, ids):
        """Latest controller-registered resolution note per task (activity operation_id=attention.resolved)."""
        found = {}
        ids = list(ids)
        with self.store.connection() as db:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                rows = db.execute(
                    "SELECT task_id, data FROM events WHERE kind = 'activity' AND task_id IN (%s) "
                    "AND json_extract(data, '$.operation_id') = ? "
                    "AND json_extract(data, '$.provenance') = 'controller_reported' ORDER BY seq"
                    % ','.join('?' * len(chunk)), (*chunk, RESOLVED_OPERATION)).fetchall()
                for task_id, data in rows:
                    try:
                        activity = json.loads(data)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(activity, dict):
                        note = _text(activity.get('text') or activity.get('title') or '').strip()
                        found[task_id] = _clip(note, 200) or '已处理'
        return found

    def _legacy_rereviews(self, classified, passed, notes):
        """Infer only unambiguous old review pairs. Never write task links or verdicts."""
        items = {t['work_item_id'] for t, reason in classified
                 if reason == '审核未通过' and t.get('work_item_id') and t['updated'] < EXPLICIT_REVIEW_SINCE
                 and not t.get('work_related_task_id') and not t.get('parent_id') and t['id'] not in notes}
        if not items:
            return {}
        # A narrow time filter must not make two unresolved failures look like one.
        with self.store.connection() as db:
            rows = db.execute(
                "SELECT * FROM tasks WHERE state='succeeded' AND updated < ? "
                "AND json_extract(data,'$.work_relation')='review' "
                "AND json_extract(data,'$.work_item_id') IN (%s) ORDER BY updated LIMIT ?"
                % ','.join('?' * len(items)), (EXPLICIT_REVIEW_SINCE, *items, MAX_ROWS + 1)).fetchall()
        if len(rows) > MAX_ROWS:
            return {}
        reviews = [self.store.decode(row) for row in rows]
        handled = self._resolutions(t['id'] for t in reviews)
        pending, matches = {}, {}
        for task in reviews:
            if task.get('merge_blocked') or (task.get('ref_integrity') or {}).get('merge_blocked'):
                continue
            key = (task['work_item_id'], task.get('controller'), task.get('agent'))
            if not all(key):
                continue
            verdict = self._outcome(task, review=True).get('verdict')
            if verdict in _REJECTED and task['id'] not in handled:
                pending.setdefault(key, []).append(task)
                continue
            if verdict != 'PASS' or task.get('parent_id') or task.get('work_related_task_id'):
                continue
            title = _text(task.get('prompt', '')).strip().partition('\n')[0][:160]
            if not _RECHECK.search(title) or re.search(r'(?:不是|不需|不用|无需|非|禁止)\s*(?:复审|复核|复查|重新审核)', title):
                continue
            # A quoted PASS in a discussion of a failed review is not a verdict.
            try:
                answer = self.store.read_result(task).get('answer')
            except (OSError, ValueError, AttributeError):
                continue
            if not isinstance(answer, str) or not re.match(r'^(?:结论[：:]\s*)?PASS\b', _plain(answer.strip().split('\n', 1)[0])):
                continue
            candidates = pending.get(key, [])
            if len(candidates) != 1:
                continue
            original = candidates[0]
            if (original['updated'] >= task['created'] or original.get('work_related_task_id')
                    or original.get('parent_id') or (key[0], original['id']) in passed):
                continue
            matches[original['id']] = task['id']
            candidates.clear()
        return matches

    # ---- snapshot -----------------------------------------------------------
    @staticmethod
    def _peaks(db, rows, since, now):
        # Bucket maxima, not sums: two sequential runs in one bucket never overlap.
        points = []
        tasks = {row['id']: row for row in rows if row['state'] != 'queued'}
        if not tasks:
            return [0] * 48
        marks = ','.join('?' for _ in tasks)
        events = db.execute(
            f"SELECT task_id, timestamp, json_extract(data, '$.state') AS phase FROM events "
            f"WHERE task_id IN ({marks}) AND kind='state' ORDER BY seq", tuple(tasks))
        starts, ends = {}, {}
        for event in events:
            if event['phase'] == 'running':
                starts.setdefault(event['task_id'], event['timestamp'])
            elif event['phase'] not in ACTIVE:
                ends.setdefault(event['task_id'], event['timestamp'])
        for ident, start in starts.items():
            row = tasks[ident]
            end = ends.get(ident, now if row['state'] in ACTIVE else row['updated'])
            if start is not None and end > max(start, since):
                points.extend([(max(start, since), 1), (end, -1)])
        peaks = [0] * 48
        active = cursor = 0
        for at, delta in sorted(points):
            bucket = min(47, int((at - since) * 48 / (now - since)))
            while cursor < bucket:
                cursor += 1
                peaks[cursor] = active
            active += delta
            peaks[cursor] = max(active, peaks[cursor])
        return peaks

    def snapshot(self, controller=None, hours=2):
        now = time.time()
        since = now - hours * 3600
        label = " AND json_extract(data, '$.controller') = ?" if controller else ''
        extra = (controller,) if controller else ()
        marks = ','.join('?' * len(ACTIVE))
        with self.store.connection() as db:
            db.execute('BEGIN')  # Keep the bounded rows and interval count on the same snapshot.
            # Filter by controller in SQL so other sessions' traffic can never push this
            # controller's running or failed tasks out of the bounded window.
            active = db.execute('SELECT * FROM tasks WHERE state IN (%s)%s ORDER BY created LIMIT ?' % (marks, label),
                                (*ACTIVE, *extra, MAX_ROWS)).fetchall()
            scope = 'FROM tasks WHERE state NOT IN (%s) AND updated >= ?%s' % (marks, label)
            params = (*ACTIVE, since, *extra)
            finished = db.execute('SELECT * ' + scope + ' ORDER BY updated DESC LIMIT ?',
                                  (*params, MAX_ROWS)).fetchall()
            finished_total = len(finished)
            if finished_total == MAX_ROWS:
                finished_total = db.execute('SELECT count(*) ' + scope, params).fetchone()[0]
            peaks = self._peaks(db, active + finished, since, now)
            reviews = scoped_reviews(db, [row['id'] for row in active + finished])
            controllers = sorted(row[0] for row in db.execute(
                "SELECT DISTINCT json_extract(data, '$.controller') FROM tasks WHERE (state IN (%s) OR updated >= ?) "
                "AND json_extract(data, '$.controller') IS NOT NULL LIMIT 100" % marks, (*ACTIVE, since))
                if isinstance(row[0], str))
        active_tasks = [self.store.decode(row) for row in active]
        finished_tasks = [self.store.decode(row) for row in finished]
        followups = {}
        for task in active_tasks + finished_tasks:
            created = task['created']
            for ref in (task.get('parent_id'), task.get('work_related_task_id')):
                if ref:
                    followups.setdefault(ref, []).append((created, task['id']))
        capacity = self.capacity()
        running, queued, attention, recent = [], [], [], []
        for task in active_tasks:
            is_review = task['id'] in reviews
            if task['state'] in {'running', 'cancelling'}:
                running.append(self._card(task, True, now, review=is_review))
            elif task['state'] == 'queued':
                card = self._card(task, False, now, review=is_review)
                card['queue_reason'] = self._queue_reason(task, capacity)
                card['waiting'] = max(0, int(now - task['created']))
                queued.append(card)
            else:
                card = self._card(task, True, now, review=is_review)
                card['attention'] = '需要人工介入'
                attention.append(card)
        # Explicit links take precedence over historical inference.
        passed = {}
        classified = []
        for task in finished_tasks:
            state = task['state']
            reason = None
            if state in ATTENTION_STATES:
                reason = {'failed': '执行失败', 'timed_out': '执行超时', 'interrupted': '执行中断',
                          'delivery_unknown': '投递状态不确定'}.get(state, state)
            elif task.get('merge_blocked') or (task.get('ref_integrity') or {}).get('merge_blocked'):
                reason = '合并被阻断'
            elif task['id'] in reviews:
                verdict = self._outcome(task, review=True).get('verdict')
                if verdict in _REJECTED:
                    reason = '审核未通过'
                # A continuation/switch points to its parent, not an explicit re-review target.
                elif (state == 'succeeded' and verdict == 'PASS' and task.get('work_relation') == 'review'
                      and task.get('work_item_id') and task.get('work_related_task_id')):
                    target = (task['work_item_id'], task['work_related_task_id'])
                    if target not in passed or task['created'] > passed[target]['created']:
                        passed[target] = task
            classified.append((task, reason))
        notes = self._resolutions(task['id'] for task, reason in classified if reason)
        legacy = self._legacy_rereviews(classified, passed, notes)
        for task, reason in classified:
            resolution = None
            if reason and task['id'] in notes:
                resolution = {'by': 'controller', 'note': notes[task['id']]}
            elif reason == '审核未通过':
                # Rework and sibling reviews are not proof that this finding was resolved.
                review = passed.get((reviews[task['id']], task['id']))
                if review and review['created'] > task['updated']:
                    resolution = {'by': 'rereview', 'task_id': review['id']}
                elif task['id'] in legacy:
                    resolution = {'by': 'rereview', 'task_id': legacy[task['id']], 'inferred': True}
            elif reason:
                followup = self._followup(task, followups)
                if followup:
                    resolution = {'by': 'followup', 'task_id': followup}
            need_recent = len(recent) < RECENT_LIMIT
            need_attention = bool(reason) and resolution is None and len(attention) < ATTENTION_LIMIT
            if not need_recent and not need_attention:
                continue
            card = self._card(task, False, now, review=task['id'] in reviews)
            if need_recent:
                recent.append(dict(card, resolution=resolution) if resolution else card)
            if need_attention:
                attention_card = dict(card) if need_recent else card
                attention_card['attention'] = reason
                attention.append(attention_card)
        capacity.pop('active_workspaces', None)
        return dict(generated_at=now, peaks=peaks, peaks_limited=max(len(active), len(finished)) >= MAX_ROWS,
                    controller=controller, hours=hours, controllers=controllers, finished_total=finished_total,
                    capacity=capacity, attention=attention, running=running, queued=queued, recent=recent)
