"""独立于执行状态的第一阶段验收。"""
import hashlib
import json
import os
import stat
import re
import threading
import time
import uuid
import weakref
from contextlib import ExitStack, contextmanager
from pathlib import Path, PureWindowsPath
from .models import HubError


def safe(value):
    if isinstance(value, dict):
        return {k: safe(v) for k, v in value.items() if k.lower() not in {'url', 'transfer'}}
    if isinstance(value, list):
        return [safe(v) for v in value]
    if isinstance(value, str):
        if '://' not in value:
            return value
        # Visit each scheme-character run only once. Preserve leading digits or
        # punctuation that the original letter-starting scheme did not consume.
        value = re.sub(r'(?<![A-Za-z0-9+.-])([0-9+.-]*)[A-Za-z][A-Za-z0-9+.-]*://[^\s/<>]+@[^\s<>]+',
                       lambda match: match.group(1) + '[URL]', value)
        return re.sub(r'https?://[^\s<>"\']+', '[URL]', value)
    return value


def relative_path(value):
    return (isinstance(value, str) and 0 < len(value) <= 4096 and '\x00' not in value
            and bool(Path(value).parts) and not Path(value).is_absolute() and not PureWindowsPath(value).anchor
            and '..' not in value.replace('\\', '/').split('/'))


def has_verifiable_acceptance(task):
    """True when Hub should run/await criterion checks (not explicit no_extra / absent)."""
    acceptance = task.get('acceptance') if isinstance(task, dict) else None
    if not isinstance(acceptance, dict):
        return False
    if acceptance.get('policy') == 'no_extra':
        return False
    return isinstance(acceptance.get('criteria'), list) and bool(acceptance['criteria'])


def validate(acceptance):
    if acceptance is None:
        return
    if not isinstance(acceptance, dict):
        raise HubError('INVALID_ARGUMENT', 'acceptance 需要对象')
    policy = acceptance.get('policy')
    if policy == 'no_extra':
        if set(acceptance) - {'policy'}:
            raise HubError('INVALID_ARGUMENT', 'policy=no_extra 不得附带 criteria')
        return
    if policy is not None and not isinstance(policy, str):
        raise HubError('INVALID_ARGUMENT', 'acceptance.policy 无效')
    if 'review' in acceptance:
        raise HubError('INVALID_ARGUMENT', 'acceptance.review（自动审核）已移除；content_review 条件由总控审核后用 record_verification 登记')
    if ('criteria' not in acceptance or set(acceptance) - {'criteria', 'policy'}
            or not isinstance(acceptance['criteria'], list) or not 1 <= len(acceptance['criteria']) <= 100):
        raise HubError('INVALID_ARGUMENT', 'acceptance.criteria 需要 1–100 条检查')
    ids = set()
    for c in acceptance['criteria']:
        if not isinstance(c, dict):
            raise HubError('INVALID_ARGUMENT', '验收条件需要对象')
        kind = c.get('kind')
        fields = {'artifact_required': set(), 'file_exists': {'path'},
                  'sha256': {'path', 'expected'}, 'content_review': {'description'}}
        if not isinstance(kind, str) or kind not in fields or set(c) - (fields[kind] | {'id', 'kind', 'required'}):
            raise HubError('INVALID_ARGUMENT', '未知检查类型或参数')
        ident = c.get('id')
        if not isinstance(ident, str) or not ident or len(ident) > 200 or ident in ids:
            raise HubError('INVALID_ARGUMENT', '检查 id 需要唯一非空字符串，最多 200 字符')
        ids.add(ident)
        if type(c.get('required', True)) is not bool:
            raise HubError('INVALID_ARGUMENT', 'required 需要布尔值')
        if kind in {'file_exists', 'sha256'} and not relative_path(c.get('path')):
            raise HubError('INVALID_ARGUMENT', 'path 需要工作区内相对路径，禁止绝对路径和 ..')
        if 'expected' in c and (not isinstance(c['expected'], str) or not re.fullmatch('[0-9a-fA-F]{64}', c['expected'])):
            raise HubError('INVALID_ARGUMENT', 'expected 需要 64 位 SHA-256')
        if kind == 'content_review' and (not isinstance(c.get('description'), str) or not 0 < len(c['description']) <= 10000):
            raise HubError('INVALID_ARGUMENT', 'description 需要非空字符串，最多 10000 字符')


class VerificationStopped(HubError):
    def __init__(self):
        super().__init__('VERIFICATION_STOPPED', '验收已停止，重启后重新检查')


class Verification:
    def __init__(self, store, gateway, stopping=None, notify=None):
        self.store, self.gateway = store, gateway
        self.lock = threading.RLock()
        self.task_locks, self.request_locks = weakref.WeakValueDictionary(), weakref.WeakValueDictionary()
        self.stopping = stopping or threading.Event()
        self.local = threading.local()
        self.max_files, self.max_total_bytes, self.max_entries = 1000, 256 * 1024 * 1024, 5000
        self.max_scan_seconds = 10
        self.pending_ids = set()
        self.notify = notify or (lambda: None)
        self.next_retry_at = None
        self.max_file_bytes = 64 * 1024 * 1024
        self.max_retries = 3
        self.use_dir_fd = os.name == 'posix'
        with store.connection(write=True) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS controllers (root_task_id TEXT PRIMARY KEY, controller_id TEXT NOT NULL, epoch INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS work_item_controllers (
                    work_item_id TEXT PRIMARY KEY, controller_id TEXT NOT NULL, epoch INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS work_items (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL,
                    created REAL NOT NULL, updated REAL NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS work_item_members (
                    work_item_id TEXT NOT NULL, task_id TEXT NOT NULL UNIQUE,
                    relation TEXT NOT NULL, related_task_id TEXT,
                    linked_at REAL NOT NULL, link_request_id TEXT,
                    PRIMARY KEY (work_item_id, task_id));
                CREATE INDEX IF NOT EXISTS work_item_members_item ON work_item_members(work_item_id);
                CREATE TABLE IF NOT EXISTS verifications (
                    task_id TEXT PRIMARY KEY, state TEXT NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS verification_inputs (
                    task_id TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS verification_checks (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS artifact_index (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS verification_requests (
                    request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, response TEXT);
                CREATE INDEX IF NOT EXISTS verification_state ON verifications(state);
                CREATE INDEX IF NOT EXISTS verification_check_task ON verification_checks(task_id);
                CREATE INDEX IF NOT EXISTS artifact_task ON artifact_index(task_id);
                UPDATE verifications SET state='awaiting_verification' WHERE state='verifying';
            ''')
        # 补齐历史任务及 finish 后尚未入队就退出的窗口。
        initial = []
        with store.connection(write=True) as db:
            for row in db.execute("SELECT id,state,json_extract(data,'$.acceptance') AS acceptance FROM tasks"):
                task = dict(id=row['id'], state=row['state'],
                            acceptance=json.loads(row['acceptance']) if row['acceptance'] else None)
                state = ('awaiting_verification' if task['state'] == 'succeeded' and has_verifiable_acceptance(task)
                         else 'not_requested')
                initial.append((task['id'], state, '{}'))
                self.track(task)
            db.executemany('INSERT OR IGNORE INTO verifications VALUES (?,?,?)', initial)
            db.executemany("UPDATE verifications SET state='awaiting_verification' WHERE task_id=? AND state='not_requested'",
                           [(ident,) for ident, state, _ in initial if state == 'awaiting_verification'])
            # 旧版对无 criteria 的验收（如 no_extra）会卡在 verifying，上面已被改成 awaiting_verification，这里纠正回来。
            db.executemany("UPDATE verifications SET state='not_requested' WHERE task_id=? AND state='awaiting_verification'",
                           [(ident,) for ident, state, _ in initial if state == 'not_requested'])

    def track(self, task):
        if has_verifiable_acceptance(task):
            with self.lock:
                self.pending_ids.add(task['id'])
            self.notify()

    def checkpoint(self):
        cancel = getattr(self.local, 'cancel', None)
        if self.stopping.is_set() or cancel is not None and cancel.is_set():
            raise VerificationStopped()
        budget = getattr(self.local, 'budget', None)
        if budget and (budget['files'] > self.max_files or budget['bytes'] > self.max_total_bytes or budget['entries'] > self.max_entries):
            raise HubError('VERIFICATION_UNCERTAIN', '文件扫描超过数量或总字节预算，请人工核对')
        if budget and time.monotonic() - budget['started'] > self.max_scan_seconds:
            raise HubError('VERIFICATION_UNCERTAIN', '文件扫描超过时间预算，请人工核对')

    def charge(self, key, amount, maximum):
        self.checkpoint()
        budget = getattr(self.local, 'budget', None)
        if budget is not None:
            budget[key] += amount
            if budget[key] > maximum:
                raise HubError('VERIFICATION_UNCERTAIN', '文件扫描超过数量或总字节预算，请人工核对')

    def task_lock(self, task_id):
        with self.lock:
            return self.task_locks.setdefault(task_id, threading.RLock())

    @contextmanager
    def lease_locks(self, resolve_keys, *, max_attempts=8):
        """Acquire lease locks in canonical sorted order and re-verify key stability.

        If task membership changes while waiting for a lock (e.g. concurrent link_task),
        release all held locks and retry up to max_attempts; fail closed if exceeded.
        """
        for _ in range(max_attempts):
            keys = tuple(sorted(set(resolve_keys())))
            with ExitStack() as stack:
                for key in keys:
                    stack.enter_context(self.task_lock(key))
                actual = tuple(sorted(set(resolve_keys())))
                if actual == keys:
                    yield keys
                    return
        raise HubError('CONTROLLER_STALE', '工作项归属持续变更，无法稳定获取租约锁，请重试')

    def ensure(self, task):
        state = ('awaiting_verification' if task['state'] == 'succeeded' and has_verifiable_acceptance(task)
                 else 'not_requested')
        with self.store.connection(write=True) as db:
            db.execute('INSERT OR IGNORE INTO verifications VALUES (?,?,?)', (task['id'], state, '{}'))
            if state == 'awaiting_verification':
                db.execute("UPDATE verifications SET state=? WHERE task_id=? AND state='not_requested'", (state, task['id']))

    def summary(self, task, infer=True):
        with self.store.connection() as db:
            row = db.execute('SELECT * FROM verifications WHERE task_id=?', (task['id'],)).fetchone()
        return self.summary_from_row(task, row, infer=infer)

    @staticmethod
    def summary_from_row(task, row, infer=True):
        if not row:
            return dict(state=('awaiting_verification' if task['state'] == 'succeeded' and has_verifiable_acceptance(task)
                               else 'not_requested'))
        state = row['state']
        if infer and state == 'not_requested' and task['state'] == 'succeeded' and has_verifiable_acceptance(task):
            state = 'awaiting_verification'
        return dict(json.loads(row['data']), state=state)

    def fields(self, task, summary=None):
        v = self.summary(task) if summary is None else dict(summary)
        state = task['state']
        acceptance = task.get('acceptance') if isinstance(task.get('acceptance'), dict) else {}
        # UI-oriented policy hint; does not invent passed for legacy tasks without criteria.
        if v['state'] == 'not_requested':
            if acceptance.get('policy') == 'no_extra':
                v = dict(v, verification_policy='no_extra', verification_label='completed_no_extra')
            elif not acceptance:
                v = dict(v, verification_policy='unset', verification_label='not_configured')
            else:
                v = dict(v, verification_policy=acceptance.get('policy') or 'custom',
                         verification_label='not_configured')
        work = state if state != 'succeeded' or v['state'] == 'not_requested' else (
            'completed' if v['state'] == 'passed' else v['state'])
        return dict(verification=v, work_status=work)

    def history(self, task_id):
        with self.store.connection() as db:
            return [json.loads(r['data']) for r in db.execute('SELECT data FROM verification_checks WHERE task_id=? ORDER BY seq', (task_id,))]

    def artifacts(self, task_id):
        with self.store.connection() as db:
            return [json.loads(r['data']) for r in db.execute('SELECT data FROM artifact_index WHERE task_id=? ORDER BY id', (task_id,))]

    def _answer_metadata(self, task):
        # Fingerprint the exact redacted get_result.answer, never a progress event or a claimed digest.
        result = self.store.read_result(task)
        answer = result.get('answer')
        if (result.get('result_available') is False or not isinstance(answer, str)
                or not answer.strip() or self.store.safe(answer) != answer):
            return None
        content = answer.encode('utf-8')
        return dict(sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content))

    def _review_artifacts(self, task):
        artifacts = self.artifacts(task['id'])
        if not any(a['source'] == 'answer' for a in artifacts):
            return artifacts
        # History retains earlier indexes, but an unavailable or changed answer cannot be cited.
        current = self._answer_metadata(task)
        return [a for a in artifacts if a['source'] != 'answer' or
                (current and a['sha256'] == current['sha256'] and a['size_bytes'] == current['size_bytes'])]

    def index(self, task, source, key, data):
        ident = uuid.uuid5(uuid.NAMESPACE_URL, task['id'] + ':' + source + ':' + key + ':' + data['sha256']).hex
        item = dict(data, artifact_id=ident, logical_id='artifact://' + ident, source=source)
        item.setdefault('change', 'reused')
        with self.store.connection(write=True) as db:
            old = db.execute('SELECT data FROM artifact_index WHERE id=?', (ident,)).fetchone()
            if old:
                item = dict(json.loads(old['data']), **item)
            db.execute('INSERT INTO artifact_index VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data', (ident, task['id'], json.dumps(item)))
        if not old:
            self.store.event(task['id'], 'artifact', safe(self.store.safe(item)))
        return item

    def read_file(self, root, name, limit=None, keep=False):
        self.checkpoint()
        self.charge("files", 1, self.max_files)
        if not relative_path(name):
            raise HubError('INVALID_ARGUMENT', '文件路径越界')
        root = Path(root).resolve()
        path = root / name
        cursor = root
        for part in Path(name).parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise HubError('INVALID_ARGUMENT', '符号链接路径不允许作为验收产物')
        if not path.resolve().is_relative_to(root):
            raise HubError('INVALID_ARGUMENT', '符号链接逃逸工作区')
        digest, size, content = hashlib.sha256(), 0, []
        try:
            before = path.stat()
            if not stat.S_ISREG(before.st_mode):
                raise HubError('ARTIFACT_NOT_FOUND', '不是普通文件：' + name)
            if limit is not None and before.st_size > limit:
                raise HubError('VERIFICATION_UNCERTAIN', '文件超过验收哈希上限，请人工核对：' + name)
            if self.use_dir_fd:
                # 逐级以目录描述符定位；拒绝检查期间被替换的符号链接。
                directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    parts = Path(name).parts
                    for part in parts[:-1]:
                        child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                        os.close(directory); directory = child
                    descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                finally:
                    os.close(directory)
                f = os.fdopen(descriptor, 'rb')
            else:
                f = path.open('rb')
            with f:
                opened = os.fstat(f.fileno())
                if ((before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
                        or not path.resolve().is_relative_to(root)):
                    raise HubError('VERIFICATION_UNCERTAIN', '打开期间文件身份或真实路径改变，请人工核对')
                if not stat.S_ISREG(opened.st_mode):
                    raise HubError('ARTIFACT_NOT_FOUND', '不是普通文件：' + name)
                for chunk in iter(lambda: f.read(1024 * 1024), b''):
                    self.charge("bytes", len(chunk), self.max_total_bytes)
                    digest.update(chunk); size += len(chunk)
                    if keep:
                        content.append(chunk)
                    if limit is not None and size > limit:
                        raise HubError('VERIFICATION_UNCERTAIN', '文件超过验收哈希上限，请人工核对')
                after = path.stat()
                if (not path.resolve().is_relative_to(root) or
                        (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) !=
                        (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
                    raise HubError('VERIFICATION_UNCERTAIN', '读取期间文件改变，请人工核对')
        except FileNotFoundError:
            raise HubError('ARTIFACT_NOT_FOUND', '文件不存在：' + name) from None
        result = dict(sha256=digest.hexdigest(), size_bytes=size, identity=[opened.st_dev, opened.st_ino])
        if keep:
            result['content'] = b''.join(content)
        return result

    def remote_workspace(self, task):
        from .adapters.remote import Remote
        if isinstance(getattr(self, 'adapters', {}).get(task.get('agent')), Remote):
            return True
        if task.get('permissions', {}).get('workspace') == 'remote_machine':
            return True
        if task.get('node_id'):
            with self.store.connection() as db:
                row = db.execute('SELECT transport FROM nodes WHERE node_id=?', (task['node_id'],)).fetchone()
            return bool(row and row['transport'] == 'ssh')
        return False

    def file(self, task, name, actual=None, change=None):
        if self.remote_workspace(task):
            raise HubError('REMOTE_WORKSPACE_UNAVAILABLE', '远端工作区不在本机验收范围')
        actual = dict(actual) if actual is not None else self.read_file(task.get('workspace') or task['cwd'], name)
        if change is None:
            with self.store.connection() as db:
                row = db.execute('SELECT data FROM verification_inputs WHERE task_id=?', (task['id'],)).fetchone()
            baseline = json.loads(row['data']) if row else {}
            try:
                values = {('workspace', k): v for k, v in baseline.get('files', {}).items()}
                values.update({('media', k): v for k, v in baseline.get('media', {}).items()})
                change = self.change(baseline.get('files', {}).get(name), actual, values) if row and not baseline.get('error') else 'reused'
            except HubError:
                change = 'reused'
        actual.pop('identity', None)
        claimed = {}
        result = task.get('result', {})
        if result.get('path'):
            result = json.loads(Path(result['path']).read_text(encoding='utf-8'))
        values = result.get('artifacts', {})
        for key in ('sha256', 'size_bytes'):
            value = values.get(key)
            if type(value) in (int, float) or isinstance(value, str) and re.fullmatch('[0-9a-fA-F]{64}', value):
                claimed[key] = value
        return self.index(task, 'workspace', name, dict(actual, path=name, claimed=claimed, change=change))

    def workspace_files(self, task):
        root = Path(task.get('workspace') or task['cwd']).resolve()
        data_root = Path(self.store.path).parent.resolve()
        owned_dirs = {'logs', 'results', 'media-artifacts', 'received-artifacts', 'worktrees', 'review-workspaces'}
        if any(root.is_relative_to(data_root / name) for name in {'logs', 'results'}):
            return
        directories = [root]
        while directories:
            directory = directories.pop()
            self.checkpoint()
            with os.scandir(directory) as entries:
                for entry in entries:
                    self.charge('entries', 1, self.max_entries)
                    name, path = entry.name, Path(entry.path)
                    if name == '.git' or entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if (path == data_root and not root.is_relative_to(data_root) or
                                directory == data_root and name in owned_dirs):
                            continue
                        directories.append(path)
                    elif entry.is_file(follow_symlinks=False):
                        if directory == data_root and (name.startswith('tasks.db') or
                                name in {'config.json', 'connection.json', 'connection.tmp', 'daemon.log', 'daemon.lock'}):
                            continue
                        yield str(path.relative_to(root))

    def snapshot_files(self, task):
        result = {}
        for name in self.workspace_files(task):
            try:
                result[name] = self.read_file(task.get('workspace') or task['cwd'], name, self.max_file_bytes)
            except VerificationStopped:
                raise
            except Exception as error:
                result[name] = {'error': type(error).__name__}
                try:
                    info = (Path(task.get('workspace') or task['cwd']) / name).stat()
                    result[name]['identity'] = [info.st_dev, info.st_ino]
                except OSError:
                    pass
        return result

    def snapshot(self, task, cancel=None):
        if self.remote_workspace(task):
            return
        criteria = (task.get('acceptance') or {}).get('criteria') or ()
        if not any(c['kind'] == 'artifact_required' for c in criteria):
            return
        self.local.cancel = cancel
        self.local.budget = dict(files=0, bytes=0, entries=0, started=time.monotonic())
        try:
            files = self.snapshot_files(task)
            root = self.gateway.artifact_root.resolve()
            media, owners = {}, []
            with self.store.connection() as db:
                # 登记行不重新哈希，不占读取文件额度；逐行检查时间/停止预算。
                for row in db.execute('SELECT data FROM media_artifacts'):
                    self.checkpoint()
                    data = json.loads(row['data']); path = Path(data['path'])
                    try:
                        info = path.stat()
                        owners.append([info.st_dev, info.st_ino])
                        media[str(path.relative_to(root))] = dict(sha256=data['sha256'], size_bytes=data['size_bytes'], identity=[info.st_dev, info.st_ino])
                    except FileNotFoundError:
                        pass
            if root.exists():
                for name in self.workspace_files(dict(cwd=str(root))):
                    if name not in media:
                        media[name] = self.read_file(root, name, self.max_file_bytes)
            data = dict(version=2, files=files, media=media, media_owners=owners)
            if any(item.get('error') for item in files.values()):
                data['error'] = '执行前基线不完整'
        except VerificationStopped:
            raise
        except Exception as error:
            data = dict(version=2, error=str(error))
        finally:
            self.local.budget = None
            self.local.cancel = None
        self.checkpoint()
        with self.store.connection(write=True) as db:
            db.execute('INSERT OR IGNORE INTO verification_inputs VALUES (?,?)', (task['id'], json.dumps(data)))

    @staticmethod
    def change(before, actual, baseline):
        if before is None:
            # 改名/硬链接仍是执行前的同一文件，不能仅凭新路径视为 created。
            before = next((item for item in baseline.values() if isinstance(item, dict)
                           and item.get('identity') == actual.get('identity')), None)
        if before is None:
            return 'copied' if any(item.get('sha256') == actual['sha256'] for item in baseline.values()) else 'created'
        if not isinstance(before, dict) or before.get('error') or 'sha256' not in before:
            raise HubError('VERIFICATION_UNCERTAIN', '执行前文件哈希未知，请人工核对')
        if before['sha256'] == actual['sha256']:
            return 'reused'
        return 'copied' if any(item.get('sha256') == actual['sha256'] for item in baseline.values()) else 'changed'

    def media(self, task, entries, registered):
        if not task.get('acceptance'):
            return
        with self.store.connection() as db:
            row = db.execute('SELECT data FROM verification_inputs WHERE task_id=?', (task['id'],)).fetchone()
        baseline = json.loads(row['data']) if row else {}
        for entry, actual in zip(entries, registered):
            claimed = {k: entry[k] for k in ('sha256', 'size_bytes', 'width', 'height')
                       if k in entry and (type(entry[k]) in (int, float) or
                                          isinstance(entry[k], str) and len(entry[k]) <= 64 and ':' not in entry[k])}
            self.index(task, 'media', actual['artifact_id'], dict(
                media_artifact_id=actual['artifact_id'], sha256=actual['sha256'],
                size_bytes=actual['size_bytes'], claimed=self.store.safe(claimed), change=self.media_change(dict(actual, path=entry['path']), baseline)))

    def media_change(self, actual, snapshot):
        try:
            name = str(Path(actual['path']).relative_to(self.gateway.artifact_root.resolve()))
            return self.change(snapshot.get('media', {}).get(name), actual,
                               {**{('workspace', k): v for k, v in snapshot.get('files', {}).items()}, **{('media', k): v for k, v in snapshot.get('media', {}).items()}})
        except (HubError, KeyError, ValueError):
            return 'reused'

    def owned_media(self, task_id, path):
        with self.store.connection() as db:
            rows = db.execute('SELECT data FROM media_artifacts WHERE task_id<>?', (task_id,)).fetchall()
        for row in rows:
            self.checkpoint()
            other = Path(json.loads(row['data'])['path'])
            try:
                if other == path or other.samefile(path):
                    return True
            except FileNotFoundError:
                pass
        return False

    def check(self, task, criterion):
        kind = criterion['kind']
        if kind in {'file_exists', 'sha256', 'artifact_required'} and self.remote_workspace(task):
            return 'inconclusive', '远端工作区不在本机验收范围，未检查本机 cwd 或判定远端产物缺失', {}
        if kind == 'content_review':
            return 'inconclusive', '请人工审核：' + criterion['description'], {}
        if kind in {'file_exists', 'sha256'}:
            evidence = self.file(task, criterion['path'])
            if kind == 'sha256' and criterion.get('expected') and evidence['sha256'] != criterion['expected'].lower():
                return 'fail', '文件 SHA-256 不匹配，请修正产物或验收条件', evidence
            return 'pass', 'Hub 已读取并检查文件', evidence
        with self.store.connection() as db:
            row = db.execute('SELECT data FROM verification_inputs WHERE task_id=?', (task['id'],)).fetchone()
            media_rows = db.execute('SELECT * FROM media_artifacts').fetchall()
        snapshot = json.loads(row['data']) if row else {'error': '没有执行前文件快照'}
        if snapshot.get('version') != 2:
            return 'inconclusive', '执行前快照缺少内容哈希或文件身份，请人工核对', {}
        if snapshot.get('error'):
            return 'inconclusive', '无法核对执行前文件，请人工核对：' + snapshot['error'], {}
        baseline = {('workspace', k): v for k, v in snapshot['files'].items()}
        baseline.update({('media', k): v for k, v in snapshot['media'].items()})
        uncertain = []
        for row in media_rows:
            if row['task_id'] != task['id']:
                continue
            registered = json.loads(row['data'])
            path = Path(registered['path'])
            # 已被其他任务登记的文件，即使内容改变也不算本次产物。
            try:
                info = path.stat()
                reused = [info.st_dev, info.st_ino] in snapshot.get('media_owners', [])
                for other in media_rows:
                    if other['task_id'] == task['id']:
                        continue
                    old_path = Path(json.loads(other['data'])['path'])
                    if old_path == path:
                        reused = True; break
                    try:
                        if old_path.samefile(path):
                            reused = True; break
                    except FileNotFoundError:
                        pass
                if reused:
                    self.index(task, 'media', row['id'], dict(media_artifact_id=row['id'], sha256=registered['sha256'], size_bytes=registered['size_bytes'], change='reused'))
                    continue
                name = str(path.relative_to(self.gateway.artifact_root.resolve()))
                actual = self.read_file(self.gateway.artifact_root, name, self.max_file_bytes)
                if 'media' not in snapshot:
                    raise HubError('VERIFICATION_UNCERTAIN', '没有执行前媒体快照，请人工核对')
                change = self.change(snapshot['media'].get(name), actual, baseline)
                item = self.index(task, 'media', row['id'], dict(media_artifact_id=row['id'], sha256=actual['sha256'], size_bytes=actual['size_bytes'], change=change))
                if self.owned_media(task['id'], path):
                    self.index(task, 'media', row['id'], dict(item, change='reused'))
                    continue
                if change in {'created', 'changed'} or change == 'copied' and self.expected_artifact(task, actual['sha256'], name):
                    data = registered
                    if data['sha256'] != actual['sha256']:
                        raise HubError('VERIFICATION_UNCERTAIN', '媒体在检查期间改变，请人工核对')
                    item = self.index(task, 'media', row['id'], dict(
                        media_artifact_id=row['id'], sha256=data['sha256'], size_bytes=data['size_bytes'], change=change))
                    return 'pass', 'Hub 已检查本次媒体产物', {'artifacts': [dict(item, change=change)]}
            except VerificationStopped:
                raise
            except Exception as error:
                uncertain.append(str(error))
        for name in self.workspace_files(task):
            # 运行数据内的媒体目录不能通过工作区扫描绕过媒体归属规则。
            path = Path(task.get('workspace') or task['cwd']) / name
            if path.resolve().is_relative_to(self.gateway.artifact_root.resolve()):
                continue
            try:
                actual = self.read_file(task.get('workspace') or task['cwd'], name, self.max_file_bytes)
                change = self.change(snapshot['files'].get(name), actual, baseline)
                if change in {'created', 'changed'} or change == 'copied' and self.expected_artifact(task, actual['sha256'], name):
                    item = self.file(task, name, actual, change)
                    if item['sha256'] != actual['sha256']:
                        raise HubError('VERIFICATION_UNCERTAIN', '产物在检查期间改变，请人工核对')
                    return 'pass', 'Hub 已检查本次工作区产物', {'artifacts': [dict(item, change=change)]}
            except VerificationStopped:
                raise
            except Exception as error:
                uncertain.append(str(error))
        if uncertain:
            return 'inconclusive', '无法确定产物内容变化，请人工核对：' + '; '.join(uncertain[:3]), {}
        return 'fail', '没有本次新增或内容改变的产物；请生成媒体附件或写入文件，声明路径或 touch 不能替代产物', {}

    @staticmethod
    def decision(criteria, checks):
        required = {c['id'] for c in criteria if c.get('required', True)}
        outcomes = [c['outcome'] for c in checks if c['criterion_id'] in required]
        return 'rework_required' if 'fail' in outcomes else 'needs_review' if 'inconclusive' in outcomes else 'passed'

    def save(self, task_id, state, checks, run_id, request_id=None, history=None, extra=None, expected_run=None, data_extra=None):
        self.checkpoint()
        data = dict(checks=checks, verification_run_id=run_id, checked_at=time.time(), **(data_extra or {}))
        response = dict(verification=dict(safe(self.store.safe(data)), state=state),
                        work_status='completed' if state == 'passed' else state, **(extra or {}))
        with self.lock, self.store.connection(write=True) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM verifications WHERE task_id=?', (task_id,)).fetchone()
            if expected_run and (not row or row['state'] != 'verifying' or
                                 json.loads(row['data']).get('verification_run_id') != expected_run):
                raise HubError('INVALID_STATE', '本次验收已被替代，结果未写入')
            for check in checks if history is None else history:
                db.execute('INSERT INTO verification_checks(task_id,data) VALUES (?,?)', (task_id, json.dumps(safe(self.store.safe(check)))))
            db.execute('UPDATE verifications SET state=?,data=? WHERE task_id=?', (state, json.dumps(safe(self.store.safe(data))), task_id))
            if request_id:
                db.execute('UPDATE verification_requests SET response=? WHERE request_id=?', (json.dumps(response), request_id))
            db.execute('INSERT INTO events(task_id,kind,data,timestamp) VALUES (?,?,?,?)',
                       (task_id, 'verification', json.dumps(safe(self.store.safe(dict(state=state, verification_run_id=run_id, checks=checks)))), time.time()))
            self.checkpoint()
        with self.lock:
            self.pending_ids.discard(task_id)
        return response

    def run(self, task_id, request_id=None, automatic=False):
        with self.task_lock(task_id):
            task = self.store.get(task_id)
            if task['state'] != 'succeeded' or not has_verifiable_acceptance(task):
                raise HubError('INVALID_STATE', '只有成功且请求验收的任务可以重验')
            current = self.summary(task, infer=False)
            run_id = uuid.uuid4().hex
            try:
                self.checkpoint()
                self.ensure(task)
                # The per-task lock excludes a live verifier. A verifying row
                # can survive a failed save followed by a failed retry write.
                if automatic and self.summary(task)['state'] not in {'awaiting_verification', 'verifying'}:
                    with self.lock:
                        self.pending_ids.discard(task_id)
                    return self.fields(task)
                with self.lock, self.store.connection(write=True) as db:
                    data = dict(current, verification_run_id=run_id)
                    data.pop('state', None)
                    db.execute("UPDATE verifications SET state='verifying',data=? WHERE task_id=?", (json.dumps(data), task_id))
                checks = []
                self.local.budget = dict(files=0, bytes=0, entries=0, started=time.monotonic())
                for c in task['acceptance']['criteria']:
                    try:
                        self.checkpoint()
                        outcome, reason, evidence = self.check(task, c)
                    except VerificationStopped:
                        raise
                    except HubError as error:
                        outcome = 'fail' if c['kind'] in {'file_exists', 'sha256'} and error.code in {'INVALID_ARGUMENT', 'ARTIFACT_NOT_FOUND'} else 'inconclusive'
                        reason, evidence = str(error), {}
                    except Exception as error:
                        outcome, reason, evidence = 'inconclusive', '检查异常，请人工核对：' + type(error).__name__, {}
                    checks.append(dict(criterion_id=c['id'], outcome=outcome, reason=reason, evidence=evidence,
                                       verifier={'name': 'hub-deterministic', 'version': '1'}, checked_at=time.time(), verification_run_id=run_id))
                self.local.budget = None
                # A text-only review needs a citable subject, not an automatic verdict.
                # Never substitute a self-report for a file/media check or its evidence.
                if (all(c['kind'] == 'content_review' for c in task['acceptance']['criteria'])
                        and not any(a['source'] != 'answer' for a in self.artifacts(task_id))):
                    metadata = self._answer_metadata(task)
                    if metadata:
                        self.checkpoint()
                        evidence = self.index(task, 'answer', 'answer', dict(metadata, change='created'))
                        for check in checks:
                            check['evidence'] = evidence
                state = self.decision(task['acceptance']['criteria'], checks)
                with self.lock:
                    return self.save(task_id, state, checks, run_id, request_id, expected_run=run_id)
            except VerificationStopped:
                with self.lock, self.store.connection(write=True) as db:
                    row = db.execute('SELECT * FROM verifications WHERE task_id=?', (task_id,)).fetchone()
                    if row and row['state'] == 'verifying' and json.loads(row['data']).get('verification_run_id') == run_id:
                        db.execute("UPDATE verifications SET state='awaiting_verification',data='{}' WHERE task_id=?", (task_id,))
                raise
            except Exception as error:
                self.retry(task, run_id, error, current)
                raise
            finally:
                self.local.budget = None

    def retry(self, task, run_id, error, previous):
        self.track(task)
        # 独立落盘，不依赖可能失败的 save；超限绝不接受已有 pass 结果。
        with self.lock, self.store.connection(write=True) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM verifications WHERE task_id=?', (task['id'],)).fetchone()
            data = json.loads(row['data']) if row else {}
            own_run = row and row['state'] == 'verifying' and data.get('verification_run_id') == run_id
            before_start = not row or (row['state'] == previous['state'] and
                                      data.get('verification_run_id') == previous.get('verification_run_id'))
            if not own_run and not before_start:
                return
            if not row:
                db.execute('INSERT INTO verifications VALUES (?,?,?)', (task['id'], 'awaiting_verification', '{}'))
            retries = data.get('retry_count', 0) + 1
            state = 'needs_review' if retries >= self.max_retries else 'awaiting_verification'
            reason = '验收落盘或状态切换失败，请人工核对：' + type(error).__name__
            checks = [dict(criterion_id=c['id'], outcome='inconclusive', reason=reason, evidence={},
                           verifier={'name': 'hub-recovery', 'version': '1'}, checked_at=time.time(),
                           verification_run_id=run_id) for c in task['acceptance']['criteria']]
            data = dict(retry_count=retries, next_retry_at=time.time() + .2 * 2 ** (retries - 1),
                        reason=reason, checks=checks, verification_run_id=run_id)
            db.execute('UPDATE verifications SET state=?,data=? WHERE task_id=?', (state, json.dumps(data), task['id']))
            if state == 'needs_review':
                for check in checks:
                    db.execute('INSERT INTO verification_checks(task_id,data) VALUES (?,?)', (task['id'], json.dumps(check)))
            db.execute('INSERT INTO events(task_id,kind,data,timestamp) VALUES (?,?,?,?)',
                       (task['id'], 'verification_retry', json.dumps(dict(state=state, reason=reason, retry_count=retries)), time.time()))

    def reads_workspace(self, task):
        return (has_verifiable_acceptance(task)
                and any(c['kind'] != 'content_review' for c in task['acceptance']['criteria'])
                and not self.remote_workspace(task))

    def held_workspaces(self):
        """Successful attempts still needing local file evidence, including retries.

        pending_ids covers the finish/ensure gap and is rebuilt at startup. Do
        not rely on live worker slots: discovery can be delayed or at capacity.
        """
        with self.lock:
            ids = list(self.pending_ids)
        if not ids:
            return set()
        paths = set()
        with self.store.connection() as db:
            for offset in range(0, len(ids), 400):
                group = ids[offset:offset + 400]
                marks = ','.join('?' for _ in group)
                rows = db.execute(f"""SELECT t.data FROM tasks t
                    LEFT JOIN verifications v ON v.task_id=t.id
                    WHERE t.id IN ({marks}) AND t.state='succeeded'
                    AND (v.state IS NULL OR v.state IN ('not_requested','awaiting_verification','verifying'))""", group)
                for row in rows:
                    task = json.loads(row['data'])
                    if self.reads_workspace(task):
                        paths.add(task.get('workspace') or task['cwd'])
        return paths

    def pending(self):
        with self.lock:
            ids = list(self.pending_ids)
            self.next_retry_at = None
            if not ids:
                return []
            candidates, found = [], set()
            with self.store.connection() as db:
                db.execute('BEGIN')
                for offset in range(0, len(ids), 400):
                    group = ids[offset:offset + 400]
                    marks = ','.join('?' for _ in group)
                    rows = db.execute(f"""SELECT t.id,t.state,json_extract(t.data,'$.acceptance') AS acceptance,
                        v.state AS verification_state,v.data AS verification_data
                        FROM tasks t LEFT JOIN verifications v ON v.task_id=t.id WHERE t.id IN ({marks})""", group)
                    for row in rows:
                        ident = row['id']; found.add(ident)
                        task = dict(id=ident, state=row['state'],
                                    acceptance=json.loads(row['acceptance']) if row['acceptance'] else None)
                        if task['state'] == 'succeeded':
                            record = (dict(state=row['verification_state'], data=row['verification_data'])
                                      if row['verification_state'] is not None else None)
                            summary = self.summary_from_row(task, record)
                            if summary['state'] == 'verifying' or (
                                    summary['state'] == 'awaiting_verification' and summary.get('next_retry_at', 0) <= time.time()):
                                candidates.append(ident)
                            elif summary['state'] == 'awaiting_verification':
                                retry_at = summary['next_retry_at']
                                self.next_retry_at = min(self.next_retry_at or retry_at, retry_at)
                            elif summary['state'] not in {'awaiting_verification', 'verifying'}:
                                self.pending_ids.discard(ident)
                        elif task['state'] in {'failed', 'cancelled', 'timed_out', 'interrupted', 'delivery_unknown'}:
                            self.pending_ids.discard(ident)
            self.pending_ids.difference_update(set(ids) - found)
            return candidates

    def request(self, request_id, content, operation, *, creates_task=False):
        if not isinstance(request_id, str) or not 0 < len(request_id) <= 200:
            raise HubError('INVALID_ARGUMENT', 'request_id 需要非空字符串，最多 200 字符')
        digest = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
        with self.lock:
            request_lock = self.request_locks.setdefault(request_id, threading.RLock())
        with request_lock:
            with self.store.connection(write=True) as db:
                row = db.execute('SELECT * FROM verification_requests WHERE request_id=?', (request_id,)).fetchone()
                if creates_task and not row and db.execute(
                        'SELECT 1 FROM tasks WHERE request_id=?', (request_id,)).fetchone():
                    raise HubError('REQUEST_CONFLICT', '该任务没有匹配的交接请求记录')
                if row and row['digest'] != digest:
                    raise HubError('IDEMPOTENCY_CONFLICT', '验收请求内容发生变化')
                if row and row['response']:
                    return json.loads(row['response'])
                db.execute('INSERT OR IGNORE INTO verification_requests VALUES (?,?,NULL)', (request_id, digest))
            try:
                response = operation()
            except Exception:
                with self.store.connection(write=True) as db:
                    # A switch may have committed the child before a later
                    # notification failed. Retain its exact intent for replay.
                    if not creates_task or not db.execute(
                            'SELECT 1 FROM tasks WHERE request_id=?', (request_id,)).fetchone():
                        db.execute('DELETE FROM verification_requests WHERE request_id=? AND response IS NULL', (request_id,))
                raise
            with self.store.connection(write=True) as db:
                db.execute('UPDATE verification_requests SET response=? WHERE request_id=?', (json.dumps(response), request_id))
            return response

    def work_item(self, task_id):
        from collections import defaultdict, deque
        # One snapshot, indexed traversal of this family only. UNION terminates
        # even for corrupt cyclic ancestry instead of following it forever.
        with self.store.connection() as db:
            db.execute('BEGIN')
            ancestors = db.execute("""WITH RECURSIVE ancestors(id,parent_id) AS (
                SELECT id,json_extract(data,'$.parent_id') FROM tasks WHERE id=?
                UNION SELECT t.id,json_extract(t.data,'$.parent_id') FROM tasks t
                JOIN ancestors a ON t.id=a.parent_id)
                SELECT id,parent_id FROM ancestors""", (task_id,)).fetchall()
            if not ancestors:
                raise HubError('TASK_NOT_FOUND', '任务不存在')
            root_row = next((row for row in ancestors if not row['parent_id']), None)
            if root_row is None:
                raise HubError('INVALID_TASK_GRAPH', '任务祖先缺失或存在循环，请核对历史数据')
            root = root_row['id']
            tasks = [self.store.decode(row) for row in db.execute("""WITH RECURSIVE family(id) AS (
                SELECT ? UNION SELECT t.id FROM tasks t
                JOIN family f ON json_extract(t.data,'$.parent_id')=f.id)
                SELECT t.* FROM tasks t JOIN family f ON t.id=f.id ORDER BY t.created""", (root,))]
            indexed = {t['id']: t for t in tasks}
            task = indexed[root]
            children = defaultdict(list)
            for t in tasks:
                children[t.get('parent_id')].append(t['id'])
            depths, pending = {root: 1}, deque([root])
            while pending:
                parent = pending.popleft()
                for child in children[parent]:
                    if child not in depths:
                        depths[child] = depths[parent] + 1
                        pending.append(child)
            summaries, checks, artifacts, events = {}, defaultdict(list), defaultdict(list), defaultdict(list)
            ids = list(indexed)
            for offset in range(0, len(ids), 100):
                group = ids[offset:offset + 100]
                marks = ','.join('?' for _ in group)
                for row in db.execute(f'SELECT * FROM verifications WHERE task_id IN ({marks})', group):
                    summaries[row['task_id']] = row
                for row in db.execute(f'SELECT task_id,data FROM verification_checks WHERE task_id IN ({marks}) ORDER BY seq', group):
                    checks[row['task_id']].append(json.loads(row['data']))
                for row in db.execute(f'SELECT task_id,data FROM artifact_index WHERE task_id IN ({marks}) ORDER BY id', group):
                    artifacts[row['task_id']].append(json.loads(row['data']))
                query = ' UNION ALL '.join('SELECT * FROM (SELECT * FROM events WHERE task_id=? '
                                           'ORDER BY seq DESC LIMIT 20)' for _ in group)
                for row in db.execute(query, group):
                    events[row['task_id']].append(dict(seq=row['seq'], kind=row['kind'],
                        data=json.loads(row['data']), timestamp=row['timestamp']))
            attempts = [dict(task_id=t['id'], parent_id=t.get('parent_id'), attempt=depths[t['id']], state=t['state'],
                session_id=t.get('session_id'), workspace=t.get('workspace'), criteria=(t.get('acceptance') or {}).get('criteria', []),
                **self.fields(t, self.summary_from_row(t, summaries.get(t['id']))),
                checks=checks[t['id']], artifacts=artifacts[t['id']], events=list(reversed(events[t['id']]))) for t in tasks]
            chain, cur, seen_chain = [], task_id, set()
            while cur and cur in indexed and cur not in seen_chain:
                seen_chain.add(cur)
                chain.append((cur, indexed[cur]))
                cur = indexed[cur].get('parent_id')
            wid = self._work_item_id_db(db, task_id, chain)
            controller_row = (db.execute('SELECT controller_id,epoch FROM work_item_controllers WHERE work_item_id=?', (wid,)).fetchone()
                              if wid else None)
            if not controller_row:
                controller_row = db.execute('SELECT controller_id,epoch FROM controllers WHERE root_task_id=?', (root,)).fetchone()
            controller = dict(controller_row) if controller_row else None
        parents = {a['parent_id'] for a in attempts}
        leaves = [a for a in attempts if a['task_id'] not in parents]
        current = leaves[-1] if task.get('acceptance') else attempts[-1]
        status = current['work_status']
        actions = ['人工审核并调用 record_verification'] if status == 'needs_review' else ['调用 continue_task 续接返工'] if status == 'rework_required' else []
        if status == 'rework_required' and current['verification'].get('auto_rework_reason'):
            actions.append(current['verification']['auto_rework_reason'] + '，请人工决定是否 continue_task')
        return safe(dict(controller=controller, root_task_id=root, current_task_id=current['task_id'], work_status=status, attempts=attempts, pending_actions=actions))

    def expected_artifact(self, task, digest, path):
        return any(c['kind'] == 'sha256' and c.get('expected', '').lower() == digest
                   and c['path'] == path for c in task['acceptance']['criteria'])

    def _task_chain_db(self, db, task_id):
        row = db.execute('SELECT id, data FROM tasks WHERE id=?', (task_id,)).fetchone()
        if not row:
            raise HubError('TASK_NOT_FOUND', '任务不存在')
        data = json.loads(row['data'])
        chain = [(row['id'], data)]
        parent_id = data.get('parent_id')
        seen = {row['id']}
        while parent_id:
            row = db.execute('SELECT id, data FROM tasks WHERE id=?', (parent_id,)).fetchone()
            if not row:
                raise HubError('TASK_NOT_FOUND', '任务不存在')
            current_id = row['id']
            if current_id in seen:
                raise HubError('INVALID_TASK_GRAPH', '任务祖先缺失或存在循环，请核对历史数据')
            seen.add(current_id)
            data = json.loads(row['data'])
            chain.append((current_id, data))
            parent_id = data.get('parent_id')
        return chain

    def _root_id_db(self, db, task_id):
        return self._task_chain_db(db, task_id)[-1][0]

    def root_id(self, task_id):
        with self.store.connection() as db:
            return self._root_id_db(db, task_id)

    def _work_item_id_db(self, db, task_id, chain=None):
        if chain is None:
            chain = self._task_chain_db(db, task_id)
        tids = [tid for tid, _ in chain]
        member_wids = set()
        for offset in range(0, len(tids), 400):
            group = tids[offset:offset + 400]
            marks = ','.join('?' for _ in group)
            for row in db.execute(f'SELECT work_item_id FROM work_item_members WHERE task_id IN ({marks})', group):
                if row['work_item_id']:
                    member_wids.add(row['work_item_id'])
        data_wids = set()
        for _, data in chain:
            raw_wid = data.get('work_item_id')
            if raw_wid is not None:
                if not isinstance(raw_wid, str) or not raw_wid:
                    raise HubError('WORK_ITEM_CONFLICT', '任务数据中的 work_item_id 无效，已拒绝操作')
                data_wids.add(raw_wid)
        all_wids = member_wids | data_wids
        if len(all_wids) > 1:
            raise HubError('WORK_ITEM_CONFLICT', '任务工作项归属记录不一致（成员表与任务数据/父链冲突），已拒绝操作')
        return next(iter(all_wids)) if all_wids else None

    def work_item_id_for_task(self, task_id):
        with self.store.connection() as db:
            return self._work_item_id_db(db, task_id)

    def _resolve_lease_target_db(self, db, target_id, *, allow_work_item=True):
        if allow_work_item:
            wi = db.execute('SELECT id FROM work_items WHERE id=?', (target_id,)).fetchone()
            if wi:
                return 'work_item', wi['id'], wi['id']
        chain = self._task_chain_db(db, target_id)
        root = chain[-1][0]
        wid = self._work_item_id_db(db, target_id, chain)
        if wid:
            return 'work_item', wid, root
        return 'root', None, root

    def _work_item_member_roots_db(self, db, work_item_id):
        """Resolve deduplicated root task IDs for all members of work_item_id
        (both work_item_members rows and legacy tasks.data.work_item_id) with memoized parent walks."""
        member_tids = {
            row['task_id'] for row in db.execute(
                'SELECT task_id FROM work_item_members WHERE work_item_id=?',
                (work_item_id,))
        }
        member_tids.update(
            row['id'] for row in db.execute(
                "SELECT id FROM tasks WHERE json_extract(data, '$.work_item_id') = ?",
                (work_item_id,))
        )
        root_cache = {}
        roots = set()
        for tid in member_tids:
            if tid in root_cache:
                roots.add(root_cache[tid])
                continue
            path = []
            seen = set()
            cur = tid
            resolved_root = None
            while cur:
                if cur in root_cache:
                    resolved_root = root_cache[cur]
                    break
                if cur in seen:
                    raise HubError('INVALID_TASK_GRAPH', '任务祖先缺失或存在循环，请核对历史数据')
                seen.add(cur)
                trow = db.execute(
                    "SELECT id, json_extract(data, '$.parent_id') AS parent_id FROM tasks WHERE id=?",
                    (cur,)).fetchone()
                if not trow:
                    resolved_root = tid
                    break
                path.append(trow['id'])
                parent_id = trow['parent_id']
                if not parent_id:
                    resolved_root = trow['id']
                    break
                cur = parent_id
            if resolved_root is None:
                resolved_root = path[-1] if path else tid
            for node in path:
                root_cache[node] = resolved_root
            roots.add(resolved_root)
        return roots

    def _lease_lock_keys_db(self, db, target_id=None, *, work_item_id=None,
                            allow_work_item=False, for_claim=False):
        """Unified lease lock-set computation: covers every lease that will be checked or updated."""
        keys = set()
        if isinstance(work_item_id, str) and work_item_id:
            keys.add('wi:' + work_item_id)
        if target_id is not None:
            kind, wid, root = self._resolve_lease_target_db(
                db, target_id, allow_work_item=allow_work_item)
            if wid:
                keys.add('wi:' + wid)
            if kind == 'work_item':
                if for_claim:
                    for member_root in self._work_item_member_roots_db(db, wid):
                        keys.add('task:' + member_root)
                if root != wid:
                    keys.add('task:' + root)
            else:
                keys.add('task:' + root)
        return tuple(sorted(keys))

    def lease_lock_keys(self, target_id=None, *, work_item_id=None,
                        allow_work_item=False, for_claim=False):
        with self.store.connection() as db:
            return self._lease_lock_keys_db(
                db, target_id, work_item_id=work_item_id,
                allow_work_item=allow_work_item, for_claim=for_claim)

    def _max_member_legacy_epoch_db(self, db, work_item_id, *, extra_roots=()):
        roots = self._work_item_member_roots_db(db, work_item_id)
        for root in extra_roots:
            if root:
                roots.add(root)
        if not roots:
            return 0
        max_epoch = 0
        root_list = list(roots)
        for offset in range(0, len(root_list), 400):
            group = root_list[offset:offset + 400]
            marks = ','.join('?' for _ in group)
            row = db.execute(f'SELECT MAX(epoch) AS m FROM controllers WHERE root_task_id IN ({marks})', group).fetchone()
            if row and row['m'] is not None and row['m'] > max_epoch:
                max_epoch = row['m']
        return max_epoch

    @staticmethod
    def _validate_lease(lease, controller_id, controller_epoch):
        if lease:
            if (not isinstance(controller_id, str) or controller_id != lease['controller_id']
                    or type(controller_epoch) is not int or controller_epoch != lease['epoch']):
                raise HubError('CONTROLLER_STALE', '总控租约已失效，请重新接管')
            return
        if ((controller_id is not None and not isinstance(controller_id, str))
                or (controller_epoch is not None and type(controller_epoch) is not int)):
            raise HubError('INVALID_ARGUMENT', 'controller_id 须为字符串，controller_epoch 须为整数')

    def controller(self, root):
        with self.store.connection() as db:
            row = db.execute('SELECT controller_id,epoch FROM controllers WHERE root_task_id=?', (root,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _work_item_controller_db(db, work_item_id):
        row = db.execute('SELECT controller_id,epoch FROM work_item_controllers WHERE work_item_id=?', (work_item_id,)).fetchone()
        return dict(row) if row else None

    def work_item_controller(self, work_item_id):
        with self.store.connection() as db:
            return self._work_item_controller_db(db, work_item_id)

    def check_work_item_controller_db(self, db, work_item_id, controller_id=None, controller_epoch=None):
        if not isinstance(work_item_id, str) or not work_item_id:
            raise HubError('INVALID_ARGUMENT', 'work_item_id 需要非空字符串')
        lease = self._work_item_controller_db(db, work_item_id)
        self._validate_lease(lease, controller_id, controller_epoch)

    def check_work_item_controller(self, work_item_id, controller_id=None, controller_epoch=None):
        with self.store.connection() as db:
            self.check_work_item_controller_db(db, work_item_id, controller_id, controller_epoch)

    def check_controller_db(self, db, task_id, controller_id=None, controller_epoch=None):
        chain = self._task_chain_db(db, task_id)
        root = chain[-1][0]
        wid = self._work_item_id_db(db, task_id, chain)
        if wid:
            wi_lease = self._work_item_controller_db(db, wid)
            if wi_lease:
                self._validate_lease(wi_lease, controller_id, controller_epoch)
                return
        row = db.execute('SELECT controller_id,epoch FROM controllers WHERE root_task_id=?', (root,)).fetchone()
        lease = dict(row) if row else None
        self._validate_lease(lease, controller_id, controller_epoch)

    def check_controller(self, task_id, controller_id=None, controller_epoch=None):
        with self.store.connection() as db:
            self.check_controller_db(db, task_id, controller_id, controller_epoch)

    def claim(self, request_id, task_id, controller_id):
        if not isinstance(controller_id, str) or not controller_id.strip() or len(controller_id) > 200:
            raise HubError('INVALID_ARGUMENT', 'controller_id 需要非空字符串，最多 200 字符')
        if not isinstance(task_id, str) or not task_id:
            raise HubError('INVALID_ARGUMENT', 'task_id 需要非空字符串')
        with self.store.connection() as db:
            self._resolve_lease_target_db(db, task_id, allow_work_item=True)

        def apply():
            with self.store.connection(write=True) as db:
                db.execute('BEGIN IMMEDIATE')
                kind, wid, root = self._resolve_lease_target_db(db, task_id, allow_work_item=True)
                if kind == 'work_item':
                    row = db.execute('SELECT epoch FROM work_item_controllers WHERE work_item_id=?', (wid,)).fetchone()
                    current_epoch = row['epoch'] if row else 0
                    legacy_max = self._max_member_legacy_epoch_db(
                        db, wid, extra_roots=(root,) if root != wid else ())
                    epoch = max(current_epoch, legacy_max) + 1
                    db.execute(
                        'INSERT INTO work_item_controllers(work_item_id,controller_id,epoch) VALUES (?,?,?) '
                        'ON CONFLICT(work_item_id) DO UPDATE SET controller_id=excluded.controller_id,epoch=excluded.epoch',
                        (wid, controller_id, epoch))
                    response = dict(root_task_id=root, work_item_id=wid,
                                    controller_id=controller_id, controller_epoch=epoch)
                else:
                    row = db.execute('SELECT epoch FROM controllers WHERE root_task_id=?', (root,)).fetchone()
                    epoch = row['epoch'] + 1 if row else 1
                    db.execute(
                        'INSERT INTO controllers VALUES (?,?,?) '
                        'ON CONFLICT(root_task_id) DO UPDATE SET controller_id=excluded.controller_id,epoch=excluded.epoch',
                        (root, controller_id, epoch))
                    response = dict(root_task_id=root, work_item_id=None,
                                    controller_id=controller_id, controller_epoch=epoch)
                db.execute('UPDATE verification_requests SET response=? WHERE request_id=?', (json.dumps(response), request_id))
            return response

        return self.request(request_id, dict(tool='claim_controller', task_id=task_id, controller_id=controller_id), apply)

    def external(self, request_id, task_id, verifier_id, checks):
        if (not isinstance(verifier_id, str) or not 0 < len(verifier_id) <= 200
                or not isinstance(checks, list) or not 1 <= len(checks) <= 100):
            raise HubError('INVALID_ARGUMENT', '外部验收参数不正确')
        def apply():
            task = self.store.get(task_id)
            criteria = (task.get('acceptance') or {}).get('criteria', [])
            ids = {c['id'] for c in criteria}
            registered = self._review_artifacts(task)
            artifacts = {a['artifact_id'] for a in registered}
            seen = set()
            for c in checks:
                if (not isinstance(c, dict) or set(c) != {'criterion_id', 'outcome', 'reason', 'evidence'}
                        or not isinstance(c['criterion_id'], str) or c['criterion_id'] not in ids or c['criterion_id'] in seen
                        or not isinstance(c['outcome'], str) or c['outcome'] not in {'pass', 'fail', 'inconclusive'}
                        or not isinstance(c['reason'], str) or not 0 < len(c['reason']) <= 10000
                        or not isinstance(c['evidence'], list) or not c['evidence']
                        or any(not isinstance(a, str) or a not in artifacts for a in c['evidence'])):
                    raise HubError('INVALID_ARGUMENT', '检查必须引用已登记产物，条件、结论或原因不正确')
                seen.add(c['criterion_id'])
            superseded = self.work_item(task_id)['current_task_id'] != task_id
            run_id = uuid.uuid4().hex
            incoming = [dict(c, evidence={'artifacts': [a for a in registered if a['artifact_id'] in c['evidence']]},
                             verifier={'name': verifier_id, 'version': 'external-1'}, checked_at=time.time(),
                             verification_run_id=run_id, superseded=superseded) for c in checks]
            if superseded:
                response = dict(task_id=task_id, superseded=True, **self.fields(task))
                with self.store.connection(write=True) as db:
                    db.execute('BEGIN IMMEDIATE')
                    for c in incoming:
                        db.execute('INSERT INTO verification_checks(task_id,data) VALUES (?,?)', (task_id, json.dumps(safe(self.store.safe(c)))))
                    db.execute('UPDATE verification_requests SET response=? WHERE request_id=?', (json.dumps(response), request_id))
                return response
            if task['state'] != 'succeeded' or not criteria:
                raise HubError('INVALID_STATE', '仅成功且请求验收的尝试可写入检查')
            old = {c['criterion_id']: c for c in self.summary(task).get('checks', [])}
            old.update({c['criterion_id']: c for c in incoming})
            for criterion in criteria:
                old.setdefault(criterion['id'], dict(criterion_id=criterion['id'], outcome='inconclusive', reason='缺少检查结果', evidence={}))
            merged = list(old.values())
            return self.save(task_id, self.decision(criteria, merged), merged, run_id, request_id,
                             history=incoming, extra=dict(task_id=task_id, superseded=False))
        def locked():
            with self.task_lock(task_id):
                return apply()
        return self.request(request_id, dict(tool='record_external_verification', task_id=task_id,
                            verifier_id=verifier_id, checks=checks), locked)

    def record(self, request_id, task_id, verifier_id, decision, reason, criterion_id=None, artifact_id=None):
        if (not isinstance(verifier_id, str) or not 0 < len(verifier_id) <= 200
                or not isinstance(decision, str) or decision not in {'pass', 'fail'}
                or not isinstance(reason, str) or not 0 < len(reason) <= 10000
                or (criterion_id is not None and (not isinstance(criterion_id, str) or not 0 < len(criterion_id) <= 200))
                or (artifact_id is not None and (not isinstance(artifact_id, str) or not 0 < len(artifact_id) <= 200))):
            raise HubError('INVALID_ARGUMENT', '人工裁决参数不正确')
        def apply():
            task = self.store.get(task_id)
            criteria = (task.get('acceptance') or {}).get('criteria', [])
            if criterion_id is not None and criterion_id not in {c['id'] for c in criteria}:
                raise HubError('INVALID_ARGUMENT', 'criterion_id 不存在')
            review_ids = {c['id'] for c in criteria if c['kind'] == 'content_review'}
            targets = {criterion_id} if criterion_id else {c['criterion_id'] for c in self.summary(task).get('checks', []) if c['outcome'] == 'inconclusive'}
            if targets & review_ids and artifact_id not in {a['artifact_id'] for a in self._review_artifacts(task)}:
                raise HubError('INVALID_ARGUMENT', 'content_review 必须引用已登记 evidence 的 artifact_id')
            superseded = self.work_item(task_id)['current_task_id'] != task_id
            summary = self.summary(task)
            if not superseded and summary['state'] != 'needs_review':
                raise HubError('INVALID_STATE', '只有 needs_review 的尝试可以人工裁决')
            run_id = uuid.uuid4().hex
            check = dict(criterion_id=criterion_id, outcome=decision, reason=reason, evidence={'artifact_id': artifact_id} if artifact_id else {},
                         verifier={'name': verifier_id, 'version': 'human-1'}, checked_at=time.time(),
                         verification_run_id=run_id, superseded=superseded)
            if superseded:
                response = dict(task_id=task_id, superseded=True, **self.fields(task))
                with self.store.connection(write=True) as db:
                    db.execute('INSERT INTO verification_checks(task_id,data) VALUES (?,?)', (task_id, json.dumps(safe(self.store.safe(check)))))
                    db.execute('UPDATE verification_requests SET response=? WHERE request_id=?', (json.dumps(response), request_id))
            else:
                checks = list(summary.get('checks', []))
                for old in checks:
                    if (criterion_id is None and old['outcome'] == 'inconclusive') or old['criterion_id'] == criterion_id:
                        old.update(outcome=decision, reason=reason, evidence=check['evidence'] or old.get('evidence', {}), verifier=check['verifier'], checked_at=check['checked_at'], verification_run_id=run_id)
                state = self.decision(criteria, checks)
                response = self.save(task_id, state, checks, run_id, request_id, history=[check],
                                     extra=dict(task_id=task_id, superseded=False))
            return response
        def apply_locked():
            with self.task_lock(task_id):
                return apply()
        return self.request(request_id, dict(tool='record_verification', task_id=task_id, verifier_id=verifier_id,
                            decision=decision, reason=reason, criterion_id=criterion_id, **({'artifact_id': artifact_id} if artifact_id is not None else {})), apply_locked)


def render(item):
    lines = [f"工作项 {item['root_task_id']}  当前 {item['current_task_id']}  {item['work_status']}"]
    for attempt in item['attempts']:
        lines.append(f"尝试 {attempt['attempt']} {attempt['task_id']} 执行={attempt['state']} 验收={attempt['verification']['state']}")
        for check in attempt['checks']:
            lines.append(f"  {check['criterion_id']}: {check['outcome']} {check['reason']}")
        for artifact in attempt['artifacts']:
            lines.append(f"  {artifact['logical_id']} sha256={artifact['sha256']} change={artifact.get('change', 'reused')}")
    return '\n'.join(lines)
