"""Read-only batch retrospective tool for Agent Hub tasks.db.

Extracts review verdicts, P0/P1 findings, rework counts/reasons, and execution
failure classifications from a byte-copied read-only snapshot of tasks.db,
deduplicates recurring findings, and outputs actionable recommendations without
modifying any repository or Hub files.
"""
from __future__ import annotations

import argparse
import difflib
import itertools
import json
import re
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from pathlib import Path

ACTION_TYPES = (
    'new_test',
    'lint_or_arch_rule',
    'guide_update',
    'executor_limit',
    'prompt_template',
)
FAILURE_CATEGORIES = ('quota', 'permission', 'env', 'code', 'other')
FAILURE_STATES = frozenset({'failed', 'timed_out', 'interrupted', 'delivery_unknown'})
MARKDOWN_MAX_LINES = 80
_DB_SNAPSHOT_FILES = ('tasks.db', 'tasks.db-wal', 'tasks.db-shm')
_FENCE_RE = re.compile(r'^(`{3,}|~{3,})')

_STANDALONE_VERDICT_RE = re.compile(
    r'^\s*(?:#+\s*)?(?:\*{1,2}|`)?(PASS|FAIL)(?:\*{1,2}|`)?'
    r'(?:\s*[（(][^）)]*[）)])?\s*[。.!！:：]?\s*$'
)
_FIRST_LINE_VERDICT_RE = re.compile(
    r'^\s*(?:#+\s*)?(?:\*{1,2}|`)?(PASS|FAIL)(?:\*{1,2}|`)?'
    r'(?:\s*(?:$|[:：—\-（(]))'
)
_INLINE_SEVERITY_RE = re.compile(
    r'^\s*(?:(?:[-*+]|\d+[.)])\s*)?(?:\*{1,2}|`)?(P[012])(?:\s*[（(][^）)]*[）)])?(?:\*{1,2}|`)?'
    r'(?:\s*[:：—\-]\s*|\s+)(.+)$'
)
_SECTION_HEADER_RE = re.compile(
    r'^\s*(?:#{1,6}\s*|\*{1,2})?(P[012])(?:\s*(?:备注|问题|条目|缺陷|findings?))?(?:\*{1,2})?\s*[:：]?\s*$',
    re.IGNORECASE,
)
_NON_FINDING_HEADER_RE = re.compile(
    r'^\s*(?:#{1,6}\s+|\*{2})(?:P2|备注|既有问题|核对通过|验证结果|实际核对文件|核对文件|总结|结论|通过项)',
    re.IGNORECASE,
)
_BULLET_RE = re.compile(r'^\s*(?:[-*+]|\d+[.)])\s+(.+)$')

_KNOWN_EXTS = (
    'py', 'js', 'mjs', 'cjs', 'ts', 'tsx', 'jsx', 'md', 'json', 'yml', 'yaml',
    'toml', 'ini', 'cfg', 'sh', 'zsh', 'bash', 'sql', 'html', 'css', 'txt',
    'rs', 'go', 'java', 'kt', 'swift', 'c', 'h', 'cpp', 'hpp', 'rb', 'php',
)
_FILE_REF_RE = re.compile(
    r'(?<![A-Za-z0-9_/@:-])'
    r'([A-Za-z0-9_./-]+\.(?:' + '|'.join(_KNOWN_EXTS) + r'))'
    r'(?::(\d+(?:[–\-]\d+)?(?:,\d+(?:[–\-]\d+)?)*))?'
    r'(?![A-Za-z0-9_])'
)
_ITEM_ROLE_SUFFIX_RE = re.compile(
    r':(?:dev|development|review|rework|cont|continuation|switch|fix)(?::.*)?$',
    re.IGNORECASE,
)
_CORE_REVIEW_REQ_RE = re.compile(
    r'^([^:]+):core:([^:]+):[^:]+(?::.*)?$',
    re.IGNORECASE,
)
_WAVE_ITEM_KEY_RE = re.compile(r'^([^:]+):([^:]+):([^:]+)$')
_PROBE_REQ_RE = re.compile(r'(?:^|:)probe(?::|$)', re.IGNORECASE)

# Deterministic failure classification rules (evaluated in priority order).
_FAILURE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        'quota',
        re.compile(
            r'usage\s*limit|quota\s*(?:reached|exceeded|exhausted|limit)|'
            r'insufficient[_\s]+quota|rate\s*limit(?:ed)?|too\s*many\s*requests|'
            r'resource_exhausted|(?:http|status|code|error)\s*[:=]?\s*429\b|'
            r'\b429\s+too\s+many|'
            r'额度(?:耗尽|用尽|已满|已达上限|超限)|配额(?:耗尽|用尽|已满|已达上限|超限)|'
            r'触发限流|已限流|用量(?:上限|已达上限|耗尽)',
            re.IGNORECASE,
        ),
    ),
    (
        'permission',
        re.compile(
            r'permission\s*denied|operation\s*not\s*permitted|permissionerror|'
            r'unauthorized|forbidden|sandbox|seatbelt|access\s*denied|'
            r'read-only\s*file\s*system|\b401\b|\b403\b|\beacces\b|\beperm\b|'
            r'approval|权限|拒绝访问|禁止写',
            re.IGNORECASE,
        ),
    ),
    (
        'env',
        re.compile(
            r'remote_unavailable|timed?\s*out|timeouterror|etimedout|econnrefused|'
            r'connection\s*(?:refused|reset|error|closed)|dns|ssh|'
            r'command\s*not\s*found|no\s*such\s*file\s*or\s*directory|'
            r'modulenotfounderror|importerror|disk\s*full|no\s*space\s*left|'
            r'out\s*of\s*memory|\boom\b|network|socket|env(?:ironment)?|'
            r'超时|网络|环境|不可用|中断',
            re.IGNORECASE,
        ),
    ),
    (
        'code',
        re.compile(
            r'assertionerror|syntaxerror|typeerror|valueerror|keyerror|'
            r'attributeerror|nameerror|indexerror|runtimeerror|traceback|'
            r'unittest|pytest|ruff|lint|merge_blocked|ref_integrity|'
            r'merge\s*conflict|failed\s*\(|exit\s*code\s*1|编译|语法错误|测试失败|断言',
            re.IGNORECASE,
        ),
    ),
)


class SnapshotInconsistentError(OSError):
    """Raised when source SQLite files change during snapshot copy retries."""


def _stat_db_files(src_dir: Path) -> dict[str, tuple[int, int, int] | None]:
    stats: dict[str, tuple[int, int, int] | None] = {}
    for name in _DB_SNAPSHOT_FILES:
        try:
            st = (src_dir / name).stat()
            stats[name] = (st.st_size, st.st_mtime_ns, st.st_ino)
        except FileNotFoundError:
            stats[name] = None
    return stats


@contextmanager
def open_readonly_snapshot(data_dir: Path, max_retries: int = 3):
    """Copy tasks.db (and -wal/-shm if present) consistently and open read-only."""
    src_dir = Path(data_dir).expanduser()
    src_db = src_dir / 'tasks.db'
    if not src_db.is_file():
        raise FileNotFoundError(f'Hub database not found: {src_db}')
    with tempfile.TemporaryDirectory(prefix='agent_hub_retro_') as tmp:
        tmp_dir = Path(tmp)
        consistent = False
        for _attempt in range(max_retries + 1):
            for name in _DB_SNAPSHOT_FILES:
                (tmp_dir / name).unlink(missing_ok=True)
            before = _stat_db_files(src_dir)
            if before['tasks.db'] is None:
                raise FileNotFoundError(f'Hub database not found: {src_db}')
            vanished = False
            for name in _DB_SNAPSHOT_FILES:
                if before[name] is not None:
                    try:
                        shutil.copyfile(src_dir / name, tmp_dir / name)
                    except FileNotFoundError:
                        vanished = True
                        break
            if vanished:
                continue
            after = _stat_db_files(src_dir)
            if after == before:
                consistent = True
                break
        if not consistent:
            raise SnapshotInconsistentError(
                f'Hub database changed during snapshot copy after {max_retries} retries: {src_db}'
            )
        copied_db = tmp_dir / 'tasks.db'
        uri = copied_db.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only = ON')
            yield db


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def read_task_result(task_data: dict) -> dict:
    """Read task result JSON read-only from path if available, else inline dict."""
    ref = task_data.get('result')
    if not isinstance(ref, dict):
        return {}
    path_str = ref.get('path')
    if isinstance(path_str, str) and path_str:
        try:
            loaded = json.loads(Path(path_str).read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                merged = {k: v for k, v in ref.items() if k != 'path'}
                merged.update(loaded)
                return merged
        except (OSError, ValueError, TypeError):
            pass
    return {k: v for k, v in ref.items() if k != 'path'}


def load_tasks(
    db: sqlite3.Connection,
    work_items: list[str] | None = None,
    request_prefix: str | None = None,
) -> tuple[list[dict], dict[str, str]]:
    """Load matching tasks, their membership metadata, and work item titles."""
    has_members = _table_exists(db, 'work_item_members')
    has_work_items = _table_exists(db, 'work_items')
    has_events = _table_exists(db, 'events')

    members: dict[str, dict] = {}
    if has_members:
        for row in db.execute('SELECT * FROM work_item_members').fetchall():
            members[row['task_id']] = dict(row)

    work_item_titles: dict[str, str] = {}
    if has_work_items:
        for row in db.execute('SELECT id, title FROM work_items').fetchall():
            work_item_titles[row['id']] = row['title']

    rows = db.execute(
        'SELECT id, request_id, state, data, created, updated FROM tasks ORDER BY created, id'
    ).fetchall()

    wi_filter = set(work_items) if work_items else None
    matched: list[dict] = []
    for row in rows:
        req_id = row['request_id'] or ''
        if request_prefix and not req_id.startswith(request_prefix):
            continue
        data = json.loads(row['data']) if row['data'] else {}
        mem = members.get(row['id'], {})
        wi_id = mem.get('work_item_id') or data.get('work_item_id')
        if wi_filter is not None and wi_id not in wi_filter:
            continue
        task = {
            'id': row['id'],
            'request_id': req_id,
            'state': row['state'],
            'created': row['created'],
            'updated': row['updated'],
            'agent': data.get('agent') or '',
            'work_item_id': wi_id,
            'relation': mem.get('relation') or data.get('relation') or '',
            'related_task_id': mem.get('related_task_id') or data.get('related_task_id'),
            'parent_id': data.get('parent_id'),
            'prompt': data.get('prompt') or '',
            'error': data.get('error'),
            'result': read_task_result(data),
            'events': [],
        }
        matched.append(task)

    if has_events and matched:
        task_map = {t['id']: t for t in matched}
        placeholders = ','.join('?' for _ in task_map)
        ev_rows = db.execute(
            f'SELECT task_id, kind, data, timestamp FROM events '
            f'WHERE task_id IN ({placeholders}) ORDER BY seq',
            tuple(task_map.keys()),
        ).fetchall()
        for ev in ev_rows:
            ev_data = json.loads(ev['data']) if ev['data'] else {}
            task_map[ev['task_id']]['events'].append(
                {'kind': ev['kind'], 'data': ev_data, 'timestamp': ev['timestamp']}
            )

    return matched, work_item_titles


def _task_reply_text(task: dict) -> str:
    res = task.get('result') or {}
    for key in ('answer', 'output', 'reply', 'summary', 'message'):
        val = res.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ''


def _task_error_text(task: dict) -> str:
    parts: list[str] = []
    res = task.get('result') or {}
    for val in (
        res.get('error'),
        res.get('result_error'),
        task.get('error'),
        res.get('stderr'),
    ):
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
        elif isinstance(val, dict):
            msg = val.get('message') or val.get('code') or json.dumps(val, ensure_ascii=False)
            if msg:
                parts.append(str(msg))
    for ev in reversed(task.get('events') or []):
        if ev.get('kind') in ('failed', 'timed_out', 'error', 'cancelled', 'interrupted'):
            ev_data = ev.get('data') or {}
            for key in ('error', 'message', 'reason', 'code'):
                v = ev_data.get(key)
                if isinstance(v, str) and v.strip():
                    parts.append(v.strip())
                    break
            if parts:
                break
    if not parts:
        reply = _task_reply_text(task)
        if reply:
            parts.append(reply.splitlines()[0])
    return ' | '.join(dict.fromkeys(parts))


def _iter_non_code_lines(text: str, *, skip_quotes: bool = False) -> list[str]:
    """Return stripped non-empty lines outside fenced code blocks (and optionally blockquotes)."""
    lines: list[str] = []
    fence: tuple[str, int] | None = None
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        m = _FENCE_RE.match(stripped)
        if fence is None:
            if m:
                fence = (m.group(1)[0], len(m.group(1)))
                continue
        else:
            if (
                m
                and m.group(1)[0] == fence[0]
                and len(m.group(1)) >= fence[1]
                and stripped[len(m.group(1)) :].strip() == ''
            ):
                fence = None
            continue
        if not stripped:
            continue
        if skip_quotes and stripped.startswith('>'):
            continue
        lines.append(stripped)
    return lines


def parse_review_verdict(text: str, state: str = 'succeeded') -> str:
    """Parse PASS / FAIL / UNKNOWN from a review reply.

    Excludes fenced code blocks and blockquotes; returns UNKNOWN on ambiguity.
    """
    if state != 'succeeded' or not text or not text.strip():
        return 'UNKNOWN'
    non_empty = _iter_non_code_lines(text, skip_quotes=True)
    if not non_empty:
        return 'UNKNOWN'
    verdicts: set[str] = set()
    first_match = _FIRST_LINE_VERDICT_RE.match(non_empty[0])
    if first_match:
        verdicts.add(first_match.group(1))
    for line in non_empty:
        m = _STANDALONE_VERDICT_RE.match(line)
        if m:
            verdicts.add(m.group(1))
    if len(verdicts) == 1:
        return next(iter(verdicts))
    return 'UNKNOWN'


def extract_file_refs(text: str) -> tuple[list[str], list[str]]:
    """Extract unique file paths and file:line locations from finding text."""
    files: list[str] = []
    locations: list[str] = []
    seen_files: set[str] = set()
    seen_locs: set[str] = set()
    for match in _FILE_REF_RE.finditer(text):
        path = match.group(1).strip('./')
        line_spec = match.group(2)
        if path.startswith(('http', 'www.')) or '/' not in path and path[0].isdigit():
            continue
        if path not in seen_files:
            seen_files.add(path)
            files.append(path)
        loc = f'{path}:{line_spec}' if line_spec else path
        if loc not in seen_locs:
            seen_locs.add(loc)
            locations.append(loc)
    return files, locations


def parse_review_findings(text: str) -> tuple[list[dict], int]:
    """Extract P0/P1 findings and count P2 notes from a review reply."""
    if not text or not text.strip():
        return [], 0
    findings: list[dict] = []
    p2_count = 0
    current_section: str | None = None

    for line in _iter_non_code_lines(text, skip_quotes=True):
        sec = _SECTION_HEADER_RE.match(line)
        if sec:
            current_section = sec.group(1).upper()
            continue

        if _NON_FINDING_HEADER_RE.match(line):
            current_section = 'P2' if line.lstrip('#* ').upper().startswith('P2') else None
            continue

        inline = _INLINE_SEVERITY_RE.match(line)
        if inline:
            sev = inline.group(1).upper()
            body = inline.group(2).strip()
            if sev == 'P2':
                p2_count += 1
            else:
                files, locs = extract_file_refs(body)
                findings.append(
                    {
                        'severity': sev,
                        'text': body,
                        'files': files,
                        'locations': locs,
                    }
                )
            continue

        bullet = _BULLET_RE.match(line)
        if bullet and current_section in ('P0', 'P1', 'P2'):
            body = bullet.group(1).strip()
            if current_section == 'P2':
                p2_count += 1
            else:
                files, locs = extract_file_refs(body)
                findings.append(
                    {
                        'severity': current_section,
                        'text': body,
                        'files': files,
                        'locations': locs,
                    }
                )
            continue

        # A non-bullet heading-like line ends the current severity section.
        if line.startswith(('#', '**')) and not bullet:
            current_section = None

    return findings, p2_count


def classify_failure(text: str, state: str = '') -> str:
    """Classify an execution failure into code / env / quota / permission / other."""
    combined = (text or '').strip()
    if combined:
        for category, pattern in _FAILURE_PATTERNS:
            if pattern.search(combined):
                return category
    if state in ('timed_out', 'interrupted', 'delivery_unknown'):
        return 'env'
    return 'other'


def _direct_task_role(task: dict) -> str | None:
    rel = (task.get('relation') or '').lower()
    req = (task.get('request_id') or '').lower()
    if rel == 'review' or ':review:' in req or _CORE_REVIEW_REQ_RE.match(req):
        return 'review'
    if rel == 'rework' or ':rework:' in req:
        return 'rework'
    if rel in ('development', 'root'):
        return 'development'
    return None


def _resolve_task_role(task: dict, task_by_id: dict[str, dict]) -> str:
    """Resolve logical role, inheriting along parent_id for continuation/switch."""
    direct = _direct_task_role(task)
    if direct is not None:
        return direct
    cur = task
    visited = {task['id']}
    while True:
        rel = (cur.get('relation') or '').lower()
        parent_ref = cur.get('parent_id')
        if not parent_ref and rel in ('continuation', 'switch'):
            parent_ref = cur.get('related_task_id')
        if not parent_ref or parent_ref in visited or parent_ref not in task_by_id:
            return 'other'
        visited.add(parent_ref)
        cur = task_by_id[parent_ref]
        direct = _direct_task_role(cur)
        if direct is not None:
            return direct


def _attempt_root_id(task: dict, task_by_id: dict[str, dict]) -> str:
    """Return the root task_id of a continuation/switch attempt chain."""
    cur = task
    visited = {task['id']}
    while (cur.get('relation') or '').lower() in ('continuation', 'switch'):
        parent_ref = cur.get('parent_id') or cur.get('related_task_id')
        if not parent_ref or parent_ref in visited or parent_ref not in task_by_id:
            break
        visited.add(parent_ref)
        cur = task_by_id[parent_ref]
    return cur['id']


def _derive_core_item_ref(task: dict) -> tuple[str, str] | None:
    req_id = task.get('request_id') or ''
    m = _CORE_REVIEW_REQ_RE.match(req_id)
    if m:
        return m.group(1), m.group(2)
    return None


def _derive_item_key(task: dict) -> str | None:
    req_id = task.get('request_id') or ''
    core_ref = _derive_core_item_ref(task)
    if core_ref is not None:
        return f'{core_ref[0]}:core:{core_ref[1]}'
    if _ITEM_ROLE_SUFFIX_RE.search(req_id):
        return _ITEM_ROLE_SUFFIX_RE.sub('', req_id)
    return None


def _is_non_item_task(task: dict) -> bool:
    req_id = task.get('request_id') or ''
    if _PROBE_REQ_RE.search(req_id):
        return True
    rel = (task.get('relation') or '').lower()
    return rel == 'root' and _derive_item_key(task) is None


def group_tasks_into_items(
    tasks: list[dict], work_item_titles: dict[str, str]
) -> dict[str, list[dict]]:
    """Group tasks into logical items via lineage links and request_id prefixes."""
    if not tasks:
        return {}

    parent_of: dict[str, str] = {t['id']: t['id'] for t in tasks}

    def find(x: str) -> str:
        while parent_of[x] != x:
            parent_of[x] = parent_of[parent_of[x]]
            x = parent_of[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent_of[rb] = ra

    # 1. Link tasks connected by related_task_id or parent_id.
    for task in tasks:
        tid = task['id']
        for link in (task.get('related_task_id'), task.get('parent_id')):
            if link and link in parent_of:
                union(tid, link)

    # 2a. Merge tasks sharing (work_item_id, derived_item_key) (e.g. dev:0 / dev:0b / review:1:s).
    by_derived: dict[tuple[str | None, str], str] = {}
    wave_index: dict[tuple[str, str], list[tuple[str | None, str]]] = defaultdict(list)
    for task in tasks:
        if _derive_core_item_ref(task) is not None:
            continue
        derived = _derive_item_key(task)
        if derived:
            key = (task.get('work_item_id'), derived)
            if key in by_derived:
                union(by_derived[key], task['id'])
            else:
                by_derived[key] = task['id']
            m_wave = _WAVE_ITEM_KEY_RE.match(derived)
            if m_wave:
                wave_index[(m_wave.group(1).lower(), m_wave.group(3).lower())].append(
                    (task.get('work_item_id'), task['id'])
                )

    # 2b. Merge <prefix>:core:<item>:<role>:<n> reviews into their corresponding item.
    by_core_ref: dict[tuple[str, str], str] = {}
    for task in tasks:
        core_ref = _derive_core_item_ref(task)
        if core_ref is None:
            continue
        ref_key = (core_ref[0].lower(), core_ref[1].lower())
        candidates = wave_index.get(ref_key)
        if candidates:
            same_wi = [tid for wi, tid in candidates if wi == task.get('work_item_id')]
            target_tid = same_wi[0] if same_wi else candidates[0][1]
            union(target_tid, task['id'])
        elif ref_key in by_core_ref:
            union(by_core_ref[ref_key], task['id'])
        else:
            by_core_ref[ref_key] = task['id']

    # 3. Collect components and assign human-readable item labels.
    components: dict[str, list[dict]] = defaultdict(list)
    for task in tasks:
        components[find(task['id'])].append(task)

    items: dict[str, list[dict]] = {}
    used_keys: Counter[str] = Counter()
    for comp_tasks in components.values():
        if all(_is_non_item_task(t) for t in comp_tasks):
            continue
        comp_tasks.sort(key=lambda t: (t['created'], t['id']))
        non_core_keys = [
            k
            for t in comp_tasks
            if _derive_core_item_ref(t) is None and (k := _derive_item_key(t))
        ]
        derived_keys = [k for t in comp_tasks if (k := _derive_item_key(t))]
        if non_core_keys:
            label = non_core_keys[0]
        elif derived_keys:
            label = derived_keys[0]
        else:
            wi_id = comp_tasks[0].get('work_item_id')
            if wi_id and wi_id in work_item_titles:
                label = f'{work_item_titles[wi_id]} ({wi_id[:8]})'
            elif wi_id:
                label = wi_id[:12]
            else:
                label = comp_tasks[0]['request_id'] or comp_tasks[0]['id'][:12]
        used_keys[label] += 1
        final_label = label if used_keys[label] == 1 else f'{label}#{used_keys[label]}'
        items[final_label] = comp_tasks
    return items


def normalize_finding_text(text: str) -> str:
    """Normalize finding text for similarity-based deduplication."""
    s = text.lower()
    s = _FILE_REF_RE.sub(' ', s)
    s = re.sub(r'`([^`]*)`', r' \1 ', s)
    s = re.sub(r'\*\*|__|~~', ' ', s)
    s = re.sub(r'[^\w\u4e00-\u9fff]+', ' ', s)
    return ' '.join(s.split())


def _file_similarity(files_a: list[str], files_b: list[str]) -> float:
    if not files_a or not files_b:
        return 0.0
    set_a = {Path(f).name.lower() for f in files_a}
    set_b = {Path(f).name.lower() for f in files_b}
    inter = len(set_a & set_b)
    union = len(set_a | set_b)
    return inter / union if union else 0.0


def cluster_findings(occurrences: list[dict]) -> list[dict]:
    """Merge similar findings across items/rounds using text + file similarity."""
    clusters: list[dict] = []
    for occ in occurrences:
        norm = normalize_finding_text(occ['text'])
        files = occ.get('files') or []
        best_idx = -1
        best_score = 0.0
        for idx, cl in enumerate(clusters):
            text_sim = difflib.SequenceMatcher(None, norm, cl['_norm']).ratio()
            f_sim = _file_similarity(files, cl['files'])
            if files and cl['files'] and f_sim > 0.0:
                score = 0.65 * text_sim + 0.35 * f_sim
                matched = score >= 0.55 or text_sim >= 0.65
            else:
                score = text_sim
                matched = text_sim >= 0.72
            if matched and score > best_score:
                best_score = score
                best_idx = idx
        if best_idx >= 0:
            cl = clusters[best_idx]
            cl['occurrences'].append(occ)
            cl['count'] += 1
            if occ['severity'] == 'P0':
                cl['severity'] = 'P0'
            if occ['item'] not in cl['items']:
                cl['items'].append(occ['item'])
            for f in files:
                if f not in cl['files']:
                    cl['files'].append(f)
        else:
            clusters.append(
                {
                    '_norm': norm,
                    'severity': occ['severity'],
                    'representative': occ['text'],
                    'count': 1,
                    'items': [occ['item']],
                    'files': list(files),
                    'occurrences': [occ],
                }
            )

    for cl in clusters:
        by_item_rounds: dict[str, set[int]] = defaultdict(set)
        for occ in cl['occurrences']:
            by_item_rounds[occ['item']].add(occ['round'])
        unfixed_repeats = 0
        for rounds in by_item_rounds.values():
            ordered = sorted(rounds)
            unfixed_repeats += sum(1 for a, b in itertools.pairwise(ordered) if b == a + 1)
        cross_item_recurrences = max(0, len(cl['items']) - 1)
        cl['unfixed_repeats'] = unfixed_repeats
        cl['cross_item_recurrences'] = cross_item_recurrences
        cl['recurring'] = cross_item_recurrences > 0

    clusters.sort(
        key=lambda c: (
            -c['cross_item_recurrences'],
            -c['unfixed_repeats'],
            -c['count'],
            0 if c['severity'] == 'P0' else 1,
            c['representative'],
        )
    )
    result: list[dict] = []
    for idx, cl in enumerate(clusters, start=1):
        rec = recommend_for_cluster(cl)
        result.append(
            {
                'id': f'C{idx}',
                'severity': cl['severity'],
                'representative': cl['representative'],
                'count': cl['count'],
                'recurring': cl['recurring'],
                'unfixed_repeats': cl['unfixed_repeats'],
                'cross_item_recurrences': cl['cross_item_recurrences'],
                'items': sorted(cl['items']),
                'files': sorted(cl['files']),
                'recommendation': rec,
                'occurrences': cl['occurrences'],
            }
        )
    return result


def recommend_for_cluster(cluster: dict) -> dict:
    """Map a finding cluster to an action type and a concise rationale."""
    unfixed_repeats = cluster.get('unfixed_repeats', 0)
    cross_item_recurrences = cluster.get('cross_item_recurrences', 0)
    if unfixed_repeats > 0 and cross_item_recurrences == 0:
        return {
            'type': 'prompt_template',
            'reason': '同一条目连续轮次未修掉该问题，建议在返工提示词中明确复现条件、根因与验收标准。',
        }

    text = (cluster.get('representative') or '').lower()
    files = [f.lower() for f in (cluster.get('files') or [])]
    joined_files = ' '.join(files)

    if any(
        k in joined_files or k in text
        for k in ('test_architecture', 'ruff', 'lint', 'ast', 'mcp', '安全包装', '静态检查', '绕过检测')
    ):
        return {
            'type': 'lint_or_arch_rule',
            'reason': '静态/架构约束问题可通过补充 AST 或 lint 规则在提交前自动拦截。',
        }
    if any(
        f.startswith('docs/') or f.endswith(('agents.md', 'skill.md', 'readme.md'))
        for f in files
    ) or any(k in text for k in ('文档', '流程图', '状态机', '规范', '说明未', 'agents.md', 'skill')):
        return {
            'type': 'guide_update',
            'reason': '文档或流程口径偏差，建议同步更新 AGENTS.md / docs / skill 指引并附防过期校验。',
        }
    if any(
        k in text for k in ('超时', 'timeout', 'sandbox', 'seatbelt', '权限拦截', '限流重试', '配额耗尽')
    ) and not any(k in text for k in ('误判', '误作', '统计', '归因')):
        return {
            'type': 'executor_limit',
            'reason': '涉及执行器配额、权限或超时边界，建议在调度策略或超时预算中显式兜底。',
        }
    if any(k in text for k in ('口径', '提示词', '范围', '漏核对', '格式', '结论位置')):
        return {
            'type': 'prompt_template',
            'reason': '问题源于交付口径或审核格式不明确，建议在任务/审核提示词模板中固化要求。',
        }
    return {
        'type': 'new_test',
        'reason': '代码边界或回归缺陷，建议补充针对该场景的单元测试以防复发。',
    }


def _recommend_for_failures(
    failure_counts: dict[str, int], failure_items: dict[str, list[str]]
) -> list[dict]:
    recs: list[dict] = []
    mapping = {
        'quota': ('executor_limit', '多次触发执行器额度/限流，建议错峰调度、降并发或配置备用执行器。'),
        'permission': ('guide_update', '多次触发权限/沙箱拦截，建议在指引中明确只读边界与允许路径。'),
        'env': ('executor_limit', '多次出现环境/超时/连接失败，建议增加超时预算或预检运行环境。'),
        'code': ('new_test', '多次出现代码/测试失败，建议在提交前强化本地单测与静态检查。'),
        'other': ('prompt_template', '出现未归类执行失败，建议检查错误日志并补充前置约束说明。'),
    }
    for cat in FAILURE_CATEGORIES:
        cnt = failure_counts.get(cat, 0)
        if cnt <= 0:
            continue
        action_type, reason = mapping[cat]
        recs.append(
            {
                'source': f'failure:{cat}',
                'type': action_type,
                'count': cnt,
                'recurring': cnt >= 2,
                'items': sorted(failure_items.get(cat, [])),
                'reason': reason,
            }
        )
    return recs


def analyze(
    data_dir: Path,
    work_items: list[str] | None = None,
    request_prefix: str | None = None,
) -> dict:
    """Run full read-only retrospective analysis and return structured report."""
    with open_readonly_snapshot(data_dir) as db:
        tasks, work_item_titles = load_tasks(
            db, work_items=work_items, request_prefix=request_prefix
        )

    task_by_id = {t['id']: t for t in tasks}
    grouped = group_tasks_into_items(tasks, work_item_titles)
    items_report: list[dict] = []
    all_occurrences: list[dict] = []
    failure_counts: Counter[str] = Counter()
    failure_items: dict[str, set[str]] = defaultdict(set)
    all_failures: list[dict] = []

    first_pass_yes = 0
    first_pass_no = 0
    first_pass_unknown = 0
    total_reviews = 0
    total_review_attempts = 0
    total_reworks = 0
    total_rework_attempts = 0
    total_p0 = 0
    total_p1 = 0

    for item_key, item_tasks in grouped.items():
        reviews: list[dict] = []
        review_by_root: dict[str, dict] = {}
        pending_review_attempts: list[str] = []
        rework_by_root: dict[str, list[dict]] = {}
        item_failures: list[dict] = []
        rework_reasons: list[str] = []
        last_fail_findings: list[str] = []

        for task in item_tasks:
            state = task['state']
            if state in FAILURE_STATES:
                err_text = _task_error_text(task)
                cat = classify_failure(err_text, state=state)
                failure_counts[cat] += 1
                failure_items[cat].add(item_key)
                fail_entry = {
                    'item': item_key,
                    'task_id': task['id'],
                    'request_id': task['request_id'],
                    'agent': task['agent'],
                    'state': state,
                    'category': cat,
                    'error': err_text,
                }
                item_failures.append(fail_entry)
                all_failures.append(fail_entry)

            role = _resolve_task_role(task, task_by_id)
            root_id = _attempt_root_id(task, task_by_id)

            if role == 'review':
                reply = _task_reply_text(task)
                verdict = parse_review_verdict(reply, state=state)
                concluded = verdict in ('PASS', 'FAIL')
                findings, p2_count = (
                    parse_review_findings(reply) if concluded else ([], 0)
                )
                p0_cnt = sum(1 for f in findings if f['severity'] == 'P0')
                p1_cnt = sum(1 for f in findings if f['severity'] == 'P1')
                rev_files = sorted({f for fn in findings for f in fn['files']})

                existing = review_by_root.get(root_id)
                if existing is not None:
                    existing['attempts'] += 1
                    existing['attempt_task_ids'].append(task['id'])
                    if concluded:
                        existing['task_id'] = task['id']
                        existing['request_id'] = task['request_id']
                        existing['agent'] = task['agent']
                        existing['state'] = state
                        existing['verdict'] = verdict
                        existing['p0_count'] = p0_cnt
                        existing['p1_count'] = p1_cnt
                        existing['p2_count'] = p2_count
                        existing['files'] = rev_files
                        existing['findings'] = findings
                elif concluded:
                    attempt_ids = [*pending_review_attempts, task['id']]
                    pending_review_attempts.clear()
                    round_num = len(reviews) + 1
                    entry = {
                        'round': round_num,
                        'attempts': len(attempt_ids),
                        'attempt_task_ids': attempt_ids,
                        'task_id': task['id'],
                        'request_id': task['request_id'],
                        'agent': task['agent'],
                        'state': state,
                        'verdict': verdict,
                        'p0_count': p0_cnt,
                        'p1_count': p1_cnt,
                        'p2_count': p2_count,
                        'files': rev_files,
                        'findings': findings,
                    }
                    reviews.append(entry)
                    review_by_root[root_id] = entry
                else:
                    pending_review_attempts.append(task['id'])

                if verdict == 'FAIL':
                    last_fail_findings = [fn['text'] for fn in findings[:3]]
                elif verdict == 'PASS':
                    last_fail_findings = []

            elif role == 'rework':
                is_new_rework = root_id not in rework_by_root
                rework_by_root.setdefault(root_id, []).append(task)
                if is_new_rework:
                    if last_fail_findings:
                        rework_reasons.extend(last_fail_findings)
                    else:
                        prompt_first = (task.get('prompt') or '').strip().splitlines()
                        if prompt_first:
                            rework_reasons.append(prompt_first[0])

        for rev in reviews:
            total_p0 += rev['p0_count']
            total_p1 += rev['p1_count']
            for fn in rev['findings']:
                all_occurrences.append(
                    {
                        'item': item_key,
                        'round': rev['round'],
                        'task_id': rev['task_id'],
                        'severity': fn['severity'],
                        'text': fn['text'],
                        'files': fn['files'],
                        'locations': fn['locations'],
                    }
                )

        item_review_attempts = sum(r['attempts'] for r in reviews) + len(pending_review_attempts)
        item_rework_attempts = sum(len(attempts) for attempts in rework_by_root.values())
        total_reviews += len(reviews)
        total_review_attempts += item_review_attempts
        total_reworks += len(rework_by_root)
        total_rework_attempts += item_rework_attempts

        if not reviews:
            first_review_passed = None
            first_pass_unknown += 1
        elif reviews[0]['verdict'] == 'PASS':
            first_review_passed = True
            first_pass_yes += 1
        else:
            first_review_passed = False
            first_pass_no += 1

        items_report.append(
            {
                'item': item_key,
                'work_item_id': item_tasks[0].get('work_item_id'),
                'task_count': len(item_tasks),
                'review_rounds': len(reviews),
                'review_attempts': item_review_attempts,
                'first_review_passed': first_review_passed,
                'final_verdict': reviews[-1]['verdict'] if reviews else 'NONE',
                'rework_count': len(rework_by_root),
                'rework_attempts': item_rework_attempts,
                'rework_reasons': list(dict.fromkeys(rework_reasons))[:5],
                'p0_total': sum(r['p0_count'] for r in reviews),
                'p1_total': sum(r['p1_count'] for r in reviews),
                'files': sorted({f for r in reviews for f in r['files']}),
                'reviews': reviews,
                'failures': item_failures,
            }
        )

    clusters = cluster_findings(all_occurrences)
    recommendations: list[dict] = []
    for cl in clusters:
        recommendations.append(
            {
                'source': cl['id'],
                'type': cl['recommendation']['type'],
                'count': cl['count'],
                'recurring': cl['recurring'],
                'unfixed_repeats': cl['unfixed_repeats'],
                'cross_item_recurrences': cl['cross_item_recurrences'],
                'items': cl['items'],
                'reason': cl['recommendation']['reason'],
                'summary': cl['representative'],
            }
        )
    recommendations.extend(
        _recommend_for_failures(
            dict(failure_counts), {k: sorted(v) for k, v in failure_items.items()}
        )
    )
    recommendations.sort(key=lambda r: (not r['recurring'], -r['count'], r['source']))

    decided = first_pass_yes + first_pass_no
    first_pass_rate = round(first_pass_yes / decided, 3) if decided else None

    return {
        'filter': {
            'data_dir': str(Path(data_dir).expanduser()),
            'work_items': list(work_items) if work_items else [],
            'request_prefix': request_prefix,
        },
        'summary': {
            'total_tasks': sum(it['task_count'] for it in items_report),
            'total_items': len(items_report),
            'total_reviews': total_reviews,
            'total_review_attempts': total_review_attempts,
            'total_reworks': total_reworks,
            'total_rework_attempts': total_rework_attempts,
            'total_p0': total_p0,
            'total_p1': total_p1,
            'first_review_passed': first_pass_yes,
            'first_review_failed': first_pass_no,
            'first_review_unknown': first_pass_unknown,
            'first_review_decided': decided,
            'first_pass_rate': first_pass_rate,
            'failure_counts': {cat: failure_counts.get(cat, 0) for cat in FAILURE_CATEGORIES},
            'cluster_count': len(clusters),
            'recurring_cluster_count': sum(1 for c in clusters if c['recurring']),
            'unfixed_repeat_cluster_count': sum(1 for c in clusters if c['unfixed_repeats'] > 0),
            'total_unfixed_repeats': sum(c['unfixed_repeats'] for c in clusters),
            'total_cross_item_recurrences': sum(c['cross_item_recurrences'] for c in clusters),
        },
        'items': items_report,
        'clusters': clusters,
        'failures': all_failures,
        'recommendations': recommendations,
    }


def _short(text: str, limit: int = 64) -> str:
    clean = ' '.join((text or '').split())
    return clean if len(clean) <= limit else clean[: limit - 1] + '…'


def render_markdown(report: dict, max_lines: int = MARKDOWN_MAX_LINES) -> str:
    """Render a concise Markdown summary capped at max_lines (default <= 80)."""
    s = report['summary']
    flt = report['filter']
    scope_parts: list[str] = []
    if flt.get('request_prefix'):
        scope_parts.append(f"prefix=`{flt['request_prefix']}`")
    if flt.get('work_items'):
        scope_parts.append('work_items=' + ','.join(w[:8] for w in flt['work_items']))
    scope = ' '.join(scope_parts) or 'all'

    decided = s.get('first_review_decided', s['first_review_passed'] + s['first_review_failed'])
    rate_str = (
        f"{s['first_pass_rate'] * 100:.0f}% ({s['first_review_passed']}/{decided})"
        if s['first_pass_rate'] is not None
        else 'N/A (0/0)'
    )
    fail_parts = [f"{k}={v}" for k, v in s['failure_counts'].items() if v > 0]
    fail_str = ', '.join(fail_parts) if fail_parts else 'none'

    lines: list[str] = [
        f'# 批次复盘摘要 ({scope})',
        '',
        f"- 规模：条目 {s['total_items']} / 任务 {s['total_tasks']} / 审核 {s['total_reviews']} 轮 / 返工 {s['total_reworks']} 次",
        f"- 首审通过：{s['first_review_passed']} 通过 / {s['first_review_failed']} 未通过 / {s['first_review_unknown']} 无结论（首审通过率 {rate_str}）",
        f"- 缺陷与失败：P0={s['total_p0']}，P1={s['total_p1']}，去重归类 {s['cluster_count']} 类（跨条目复发 {s['recurring_cluster_count']} / 同条目未修复 {s['unfixed_repeat_cluster_count']}）；失败：{fail_str}",
    ]

    if report['items']:
        lines.extend(['', '## 条目概览', '| 条目 | 审核轮次 | 首审 | 终判 | P0/P1 | 返工 | 失败 |', '| --- | --- | --- | --- | --- | --- | --- |'])
        for it in report['items']:
            fp = 'PASS' if it['first_review_passed'] is True else ('FAIL' if it['first_review_passed'] is False else '-')
            fail_counter = Counter(f['category'] for f in it['failures'])
            fails = ','.join(
                f'{cat}×{cnt}' if cnt > 1 else cat for cat, cnt in fail_counter.items()
            ) or '-'
            lines.append(
                f"| {it['item']} | {it['review_rounds']} | {fp} | {it['final_verdict']} | "
                f"{it['p0_total']}/{it['p1_total']} | {it['rework_count']} | {fails} |"
            )

    if report['clusters']:
        lines.extend(['', '## 问题归类（去重）'])
        for cl in report['clusters'][:12]:
            tags: list[str] = []
            if cl['recurring']:
                tags.append('[recurring]')
            if cl.get('unfixed_repeats', 0) > 0:
                tags.append('[unfixed]')
            tag = (' ' + ' '.join(tags)) if tags else ''
            items_str = ', '.join(cl['items'][:3])
            if len(cl['items']) > 3:
                items_str += f' +{len(cl["items"]) - 3}'
            lines.append(
                f"- **{cl['id']}** ({cl['severity']} ×{cl['count']}{tag}) [{items_str}]：{_short(cl['representative'], 70)}"
            )
        if len(report['clusters']) > 12:
            lines.append(f"- … 其余 {len(report['clusters']) - 12} 类略，详见 `--json`")

    if report['recommendations']:
        lines.extend(['', '## 改进建议（只读建议，未改文件）'])
        for rec in report['recommendations'][:10]:
            tags = []
            if rec['recurring']:
                tags.append('[recurring]')
            if rec.get('unfixed_repeats', 0) > 0:
                tags.append('[unfixed]')
            tag = (' ' + ' '.join(tags)) if tags else ''
            lines.append(
                f"- `{rec['type']}` ({rec['source']} ×{rec['count']}{tag})：{rec['reason']}"
            )
        if len(report['recommendations']) > 10:
            lines.append(f"- … 其余 {len(report['recommendations']) - 10} 条略，详见 `--json`")

    if len(lines) > max_lines:
        omitted = len(lines) - (max_lines - 1)
        lines = lines[: max_lines - 1] + [f'- … 已截断 {omitted} 行以满足 ≤{max_lines} 行摘要限制，详见 `--json`。']

    return '\n'.join(lines) + '\n'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='只读批次复盘工具：从 Hub tasks.db 提取审核/返工/失败并生成改进建议。'
    )
    parser.add_argument(
        '--work-item',
        action='append',
        dest='work_items',
        help='按 work_item_id 筛选（可重复）',
    )
    parser.add_argument(
        '--request-prefix',
        help='按任务 request_id 前缀筛选（如 r7:）',
    )
    parser.add_argument(
        '--data-dir',
        type=Path,
        default=Path.home() / '.agent-hub',
        help='Hub 数据目录（默认 ~/.agent-hub，只读复制后打开）',
    )
    parser.add_argument('--json', action='store_true', dest='as_json', help='输出完整 JSON')
    args = parser.parse_args(argv)

    if not args.work_items and not args.request_prefix:
        parser.error('请至少指定 --work-item 或 --request-prefix')

    try:
        report = analyze(
            args.data_dir,
            work_items=args.work_items,
            request_prefix=args.request_prefix,
        )
    except (OSError, sqlite3.Error) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2

    output = (
        json.dumps(report, ensure_ascii=False, indent=2) + '\n'
        if args.as_json
        else render_markdown(report)
    )
    sys.stdout.write(output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
