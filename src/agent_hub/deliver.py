"""agent-hub deliver: take one batch item from finished task to landed commit in one command.

wait for the task -> check the candidate -> put it on the stage head -> run the acceptance
commands in a sandbox -> cross-family review for core items -> fast-forward the stage.

Runs in the controller's shell; nothing runs in the daemon and no database table is added.
State lives in <data dir>/deliveries/<batch>/ and is keyed by commit, so repeating the
command resumes: passed checks are not re-run, a review is never dispatched twice, and a
landed item is only reported. Landing trusts those records alone and runs no repository code.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from .client import Client, wait_for_quota, wait_for_tasks
from .config import data_dir, private_dir
from .models import HubError, redact
from .quota import is_quota_error_text
from .seatbelt import (build_acceptance_profile, cleanup_task_tmpdir, create_task_tmpdir, seatbelt_unavailable_reason,
                       sensitive_read_conflict, wrap_command)
from .workspaces import run_safe_git

POLICY_VERSION = 1  # bump when the sandbox or the landing rules change: older records stop counting
EXIT_CODES = {'done': 0, 'failed': 1, 'timeout': 2, 'needs_controller': 3}
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
_SHA = re.compile(r'[0-9a-f]{40}')
_VERDICT = re.compile(r'^[\s*`]*VERDICT:\s*(PASS|FAIL)\s+([0-9a-f]{40})[\s*`]*$', re.M)
_FAMILIES = (('gemini', 'gemini'), ('claude', 'claude'), ('gpt', 'gpt'))
_POOL_FAMILY = {'codex': 'gpt', 'claude': 'claude'}  # CLIs that only ever run their own vendor's models
_ITEM_DEFAULTS = {'goal': '', 'protect': [], 'check_timeout': 1800, 'network': 'none', 'read': [], 'links': {},
                  'env': {}, 'core': False, 'authors': [], 'reviewers': [], 'review_focus': ''}


class Stop(Exception):
    """Ends the run with an outcome from EXIT_CODES and a reason for the report."""

    def __init__(self, outcome, reason):
        self.outcome, self.reason = outcome, reason
        super().__init__(reason)


# ---- manifest ---------------------------------------------------------------

def _bad(message):
    raise HubError('INVALID_ARGUMENT', '清单无效：' + message)


def _strings(value, label, *, required=False):
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() or '\0' in v for v in value):
        _bad(f'{label} 须为非空字符串列表')
    if required and not value:
        _bad(f'{label} 不能为空')
    return value


def _relative(value, label):
    if value.startswith(('/', '~')) or any(part in {'', '.', '..'} for part in value.rstrip('/').split('/')):
        _bad(f'{label} 须为仓库内相对路径（目录以 / 结尾）：{value}')


def _check_item(raw):
    if not isinstance(raw, dict):
        _bad('条目须为对象')
    unknown = set(raw) - set(_ITEM_DEFAULTS) - {'id', 'base', 'allow', 'checks'}
    if unknown:
        _bad('条目含未知字段 ' + ', '.join(sorted(unknown)))
    item = {**_ITEM_DEFAULTS, **raw}
    if not isinstance(item.get('id'), str) or not _NAME.fullmatch(item['id']):
        _bad('条目 id 须为 1–64 位字母、数字、点、下划线或连字符')
    if not isinstance(item.get('base'), str) or not _SHA.fullmatch(item['base']):
        _bad(f'{item["id"]}.base 须为 40 位完整 SHA')
    for path in _strings(item.get('allow'), 'allow', required=True) + _strings(item['protect'], 'protect'):
        _relative(path, 'allow / protect')
    _strings(item.get('checks'), 'checks', required=True)
    if type(item['check_timeout']) is not int or not 1 <= item['check_timeout'] <= 14400:
        _bad('check_timeout 须为 1–14400 秒')
    if item['network'] not in {'none', 'loopback'}:
        _bad('network 只能是 none 或 loopback')
    if type(item['core']) is not bool or not all(isinstance(item[k], str) for k in ('goal', 'review_focus')):
        _bad('core 须为布尔值，goal / review_focus 须为字符串')
    for field in ('links', 'env'):
        if not isinstance(item[field], dict) or not all(isinstance(v, str) and v for v in item[field].values()):
            _bad(f'{field} 须为字符串到字符串的对象')
    for name in item['links']:
        _relative(name, 'links')
    for path in _strings(item['read'], 'read') + list(item['links'].values()):
        if not os.path.isabs(path) or not os.path.exists(path):
            _bad(f'read / links 指向的路径须为存在的绝对路径：{path}')
        conflict = sensitive_read_conflict(path)
        if conflict:
            _bad(f'read / links 不能放行凭据或会话目录：{path}（{conflict}）')
    if set(_strings(item['authors'], 'authors')) - {'gemini', 'claude', 'gpt'}:
        _bad('authors 只能是 gemini、claude、gpt')
    _strings(item['reviewers'], 'reviewers', required=item['core'])
    return item


def parse_manifest(raw):
    if not isinstance(raw, dict) or set(raw) - {'batch', 'repo', 'stage', 'work_item_id', 'items'}:
        _bad('顶层只能有 batch、repo、stage、work_item_id、items')
    if not isinstance(raw.get('batch'), str) or not _NAME.fullmatch(raw['batch']):
        _bad('batch 须为 1–64 位字母、数字、点、下划线或连字符')
    repo = raw.get('repo')
    if not isinstance(repo, str) or not os.path.isabs(repo) or not Path(repo).is_dir():
        _bad('repo 须为存在的绝对路径')
    stage = raw.get('stage')
    if (not isinstance(stage, str) or not re.fullmatch(r'stage/[A-Za-z0-9][A-Za-z0-9._/-]*', stage)
            or run_safe_git(repo, 'check-ref-format', 'refs/heads/' + stage).returncode):
        _bad('stage 须为 stage/<名称>')
    if not isinstance(raw.get('items'), list) or not raw['items']:
        _bad('items 不能为空')
    items = [_check_item(item) for item in raw['items']]
    if len({item['id'].lower() for item in items}) != len(items):  # they name files on a case-insensitive disk
        _bad('条目 id 重复')
    if any(item['core'] for item in items) and not isinstance(raw.get('work_item_id'), str):
        _bad('有核心条目时必须填 work_item_id')
    return dict(batch=raw['batch'], repo=str(Path(repo).resolve()), stage=stage,
                work_item_id=raw.get('work_item_id'), items=items)


def _write_json(path, value):
    temporary = path.with_name(path.name + '.tmp')
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w', encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False, indent=1)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


@contextmanager
def _locked(path, wait=time.sleep):
    import fcntl
    with open(path, 'a') as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                wait(1)
        yield


def init_batch(raw, root, replace=False):
    """Freeze the manifest before dispatch; later runs only read this copy."""
    manifest = parse_manifest(raw)
    directory = Path(root) / 'deliveries' / manifest['batch']
    private_dir(directory)
    path = directory / 'manifest.json'
    with _locked(directory / '.manifest.lock'):  # shared with land: a replaced manifest never lands old evidence
        if path.exists() and not replace and json.loads(path.read_text(encoding='utf-8')) != manifest:
            raise HubError('REQUEST_CONFLICT',
                           '批次清单已冻结且内容不同；确认要换新版时加 --replace（旧的验收和审核记录随之失效）')
        _write_json(path, manifest)
    return {'batch': manifest['batch'], 'items': [item['id'] for item in manifest['items']], 'manifest': str(path)}


# ---- git --------------------------------------------------------------------

def _git(repo, *args, **kwargs):
    result = run_safe_git(repo, *args, timeout=120, **kwargs)
    if result.returncode:
        raise Stop('needs_controller', f'git {args[0]} 失败：{redact(result.stderr.strip())[:300]}')
    return result.stdout


def _resolve(repo, ref):
    result = run_safe_git(repo, 'rev-parse', '--verify', '--quiet', '--end-of-options', ref + '^{commit}')
    return result.stdout.strip() if result.returncode == 0 else None


def _is_ancestor(repo, old, new):
    return run_safe_git(repo, 'merge-base', '--is-ancestor', old, new).returncode == 0


def _matches(path, rules):
    return any(path.startswith(rule) if rule.endswith('/') else path == rule for rule in rules)


def check_range(repo, old, new, item):
    """Changed paths of old..new, or Stop when the range is not something this item may land."""
    if not _is_ancestor(repo, old, new):
        raise Stop('needs_controller', f'{old[:12]} 不是 {new[:12]} 的祖先')
    if _git(repo, 'rev-list', '--merges', f'{old}..{new}').strip():
        raise Stop('needs_controller', '候选含合并提交')
    paths = [p for p in _git(repo, 'diff', '--name-only', '--no-renames', '-z', old, new).split('\0') if p]
    if not paths:
        raise Stop('failed', '候选没有实际改动')
    protected = [p for p in paths if _matches(p, item['protect'])]
    outside = [p for p in paths if not _matches(p, item['allow'])]
    if protected or outside:
        raise Stop('needs_controller', '改动超出范围：' + ', '.join((protected or outside)[:10]))
    return paths


def rebase_onto(repo, base, stage_head, candidate):
    """One commit with base..candidate applied on stage_head; no checkout, hooks or merge drivers.

    The commit is a pure function of its inputs, so a repeated run finds its own records again.
    """
    drivers = run_safe_git(repo, 'config', '--get-regexp', r'^merge\..*\.driver$')
    if drivers.returncode != 1:
        raise Stop('needs_controller', '仓库配置了 merge 驱动，拒绝自动合并')
    merged = run_safe_git(repo, 'merge-tree', '--write-tree', '--no-messages', '--name-only',
                          f'--merge-base={base}', stage_head, candidate, timeout=120)
    if merged.returncode == 1:
        raise Stop('needs_controller', '与 stage 冲突：' + ', '.join(merged.stdout.splitlines()[1:11]))
    if merged.returncode:
        raise Stop('needs_controller', 'git merge-tree 失败：' + redact(merged.stderr.strip())[:300])
    header = _git(repo, 'cat-file', 'commit', candidate).split('\n\n', 1)[0].splitlines()
    people = [line for line in header if line.startswith(('author ', 'committer '))]
    message = _git(repo, 'log', '--reverse', '--format=%B', f'{base}..{candidate}').strip()
    text = '\n'.join([f'tree {merged.stdout.split()[0]}', f'parent {stage_head}', *people, '',
                      message, '', f'Delivered-From: {candidate}', ''])
    managed = create_task_tmpdir('agent-hub-deliver', prefix='commit-')
    try:
        source = managed.path / 'commit'
        source.write_text(text, encoding='utf-8')
        return _git(repo, 'hash-object', '-t', 'commit', '-w', '--no-filters', str(source)).strip()
    finally:
        cleanup_task_tmpdir(managed)


def materialize(repo, commit, tree, git_dir):
    """Check commit out in a stand-alone repository that borrows objects and copies no config, refs or hooks."""
    tree.mkdir(mode=0o700)
    objects = Path(_git(repo, 'rev-parse', '--path-format=absolute', '--git-path', 'objects').rstrip('\n'))
    _git(tree, 'init', '--quiet', '--template=', f'--separate-git-dir={git_dir}')
    (git_dir / 'objects' / 'info').mkdir(parents=True, exist_ok=True)
    (git_dir / 'objects' / 'info' / 'alternates').write_text(str(objects) + '\n', encoding='utf-8')
    _git(tree, 'checkout', '--quiet', '--force', '--detach', commit)
    return objects


def _tree_state(tree, git_dir):
    return _git(tree, 'status', '--porcelain', '-z', '--untracked-files=all', '--ignore-submodules=all',
                git_dir=git_dir, work_tree=tree)


# ---- acceptance -------------------------------------------------------------

def _make_links(tree, links):
    for name, target in links.items():
        path = tree / name.rstrip('/')
        for parent in list(path.relative_to(tree).parents)[-2::-1]:
            if (tree / parent).is_symlink() or not (tree / parent).is_dir():
                raise Stop('needs_controller', f'links 的上级目录不存在或是软链：{name}')
        if os.path.lexists(path):
            raise Stop('needs_controller', f'links 的位置已被仓库占用：{name}')
        path.symlink_to(target)


def _run_sandboxed(argv, profile, cwd, env, timeout, log):
    """Exit code, or None on timeout. Whatever is left in the process group is killed either way."""
    process = subprocess.Popen(wrap_command(argv, profile), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                               stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        return process.wait(timeout)
    except subprocess.TimeoutExpired:
        return None
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.wait()


def run_acceptance(repo, commit, item, log_path, deadline):
    """Run the item's commands on a clean checkout of commit, inside the sandbox or not at all."""
    record = {'passed': False, 'checks': [], 'finished': None, 'reason': ''}
    unavailable = seatbelt_unavailable_reason()
    if unavailable:
        return dict(record, reason=f'沙箱不可用：{unavailable}')
    managed = create_task_tmpdir('agent-hub-deliver', prefix='check-')
    try:
        root = Path(os.path.realpath(managed.path))
        tree, git_dir, home = root / 'tree', root / 'git', root / 'home'
        (home / 'tmp').mkdir(parents=True)
        objects = materialize(repo, commit, tree, git_dir)
        _make_links(tree, item['links'])
        before = _tree_state(tree, git_dir)
        # Kept where the sandbox may stat it: node, for one, aborts when fstat on its stdout is denied.
        output_path = root / 'output.log'
        profile = build_acceptance_profile(
            writable=[tree, home], readable=[git_dir, objects, output_path, *item['read'], *item['links'].values()],
            loopback=item['network'] == 'loopback')
        env = {'PATH': os.environ.get('PATH', os.defpath), 'LANG': 'en_US.UTF-8', **item['env'],
               'HOME': str(home), 'TMPDIR': str(home / 'tmp')}
        with open(output_path, 'wb') as log:
            # Proves the policy is enforced, not only that sandbox-exec starts.
            probe = ['/bin/sh', '-c', '! /bin/ls "$0" && ! /usr/bin/touch "$1" && ! /usr/bin/nc -z -G 1 1.1.1.1 443',
                     str(Path.home()), str(git_dir / 'probe')]
            if _run_sandboxed(probe, profile, tree, env, 30, subprocess.DEVNULL) != 0:
                return dict(record, reason='沙箱不可用：探测命令没有按策略运行')
            for command in item['checks']:
                log.write(f'\n$ {command}\n'.encode())
                log.flush()
                start = log.seek(0, os.SEEK_END)
                began, remaining = time.monotonic(), deadline - time.monotonic()
                limit = min(item['check_timeout'], remaining)
                code = _run_sandboxed(['/bin/sh', '-c', command], profile, tree, env, limit, log) if limit > 0 else None
                if code is None and limit < item['check_timeout']:
                    raise Stop('timeout', '时限已到，验收没跑完')
                size = log.seek(0, os.SEEK_END)
                with open(output_path, 'rb') as output:
                    output.seek(max(start, size - 8000))
                    tail = redact(output.read().decode('utf-8', 'replace')).splitlines()[-15:]
                record['checks'].append(dict(command=command, exit_code=code, tail=tail,
                                             seconds=round(time.monotonic() - began, 1)))
                if code != 0:
                    return dict(record, reason='验收命令超时' if code is None else f'验收命令退出码 {code}')
        if _tree_state(tree, git_dir) != before:
            return dict(record, reason='验收命令改动了检出里的文件')
        return dict(record, passed=True, finished=time.time())
    finally:
        if (managed.path / 'output.log').exists():
            shutil.copyfile(managed.path / 'output.log', log_path)
        cleanup_task_tmpdir(managed)


# ---- one item ---------------------------------------------------------------

def model_family(model, info):
    """Family of a model name; without one, only what the executor's own CLI implies."""
    if model:
        return next((family for key, family in _FAMILIES if key in str(model).lower()), None)
    return _POOL_FAMILY.get((info.get('quota') or {}).get('pool'))


REVIEW_PROMPT = '''代码审核（只读）。你与作者不是同一模型家族。当前目录检出的提交应为 {commit}，先用 git rev-parse HEAD 核对。

被审改动：`git diff {base} {commit}`
目标：{goal}
重点：{focus}
验收命令已由主控在沙箱里对这个提交跑过并通过，不用重跑：
{checks}

只把会造成错误结果、数据丢失、安全问题或防护失效，且能给出具体触发步骤的问题列为 P0/P1，附文件和行号；其余为 P2，最多 3 条；无法判断的列「未核实」。
回复不超过 15 行。最后单独一行写结论，没有 P0/P1 才能写 PASS：
VERDICT: PASS {commit}
或
VERDICT: FAIL {commit}'''


class Delivery:
    def __init__(self, client, root, batch, item_id, timeout, lease=None):
        if not _NAME.fullmatch(batch) or not _NAME.fullmatch(item_id):
            raise HubError('INVALID_ARGUMENT', '批次或条目名称无效')
        self.client, self.lease = client, lease or {}
        self.directory = Path(root) / 'deliveries' / batch
        self.state_path = self.directory / f'item-{item_id}.json'
        self.item_id = item_id
        self.deadline = time.monotonic() + timeout
        self.load()

    def load(self):
        try:
            self.manifest = json.loads((self.directory / 'manifest.json').read_text(encoding='utf-8'))
        except FileNotFoundError:
            raise HubError('NOT_FOUND', '批次清单不存在，请先运行 agent-hub deliver init') from None
        self.repo, self.stage = self.manifest['repo'], 'refs/heads/' + self.manifest['stage']
        self.item = next((i for i in self.manifest['items'] if i['id'] == self.item_id), None)
        if self.item is None:
            raise HubError('NOT_FOUND', '清单里没有这个条目')
        self.digest = hashlib.sha256(json.dumps(
            [POLICY_VERSION, self.repo, self.stage, self.item], sort_keys=True).encode()).hexdigest()
        try:
            self.state = json.loads(self.state_path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            self.state = {'candidates': {}, 'records': {}}

    def save(self):
        _write_json(self.state_path, self.state)

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise Stop('timeout', '时限已到，重跑同一条命令会从断点继续')
        return left

    def pause(self, seconds):
        time.sleep(min(seconds, self.remaining()))

    @contextmanager
    def lock(self, *scope):
        """Held for a whole run per item, and per stage between reading its head and moving it."""
        name = hashlib.sha256('\0'.join(scope).encode()).hexdigest()[:16]
        with _locked(self.directory.parent / f'.{name}.lock', self.pause):
            self.load()
            yield

    # -- candidate

    def candidate_from_task(self, task_id):
        """Commit of a finished Hub task plus the model families that wrote it."""
        if task_id in self.state['candidates']:
            return self.state['candidates'][task_id]
        outcome, _ = wait_for_tasks(self.client, [task_id], self.remaining())
        if outcome != 'done':
            raise Stop('needs_controller' if outcome == 'needs_user' else 'timeout',
                       '任务需要用户处理' if outcome == 'needs_user' else '等任务结束超时')
        task = self.client.call('get_task', {'task_id': task_id})
        result = self.client.call('get_result', {'task_id': task_id})
        if task.get('state') != 'succeeded' or task.get('mode') != 'edit_worktree':
            raise Stop('needs_controller', f'任务状态为 {task.get("state")}，不能作为候选')
        if task.get('workspace_quarantined') or result.get('merge_blocked'):
            raise Stop('needs_controller', '任务工作区已隔离，或其他分支有未说明的变化（merge_blocked）')
        if Path(task.get('workspace_commondir') or '').resolve() != Path(_git(
                self.repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()).resolve():
            raise Stop('needs_controller', '任务不属于清单里的仓库')
        dirty = {line[3:] for line in _git(
            task['workspace'], 'status', '--porcelain', '-z', '--untracked-files=all', '--ignore-submodules=all',
            expected_gitdir=task.get('workspace_gitdir'), expected_commondir=task.get('workspace_commondir'),
        ).split('\0') if line}
        if dirty - set(task.get('excluded_untracked_files') or ()):
            raise Stop('needs_controller', '任务工作区有未提交的改动')
        commit = _resolve(self.repo, 'refs/heads/' + str(task.get('workspace_branch')))
        if commit is None:
            raise Stop('needs_controller', '找不到任务分支')
        agents, families = self.client.call('list_agents', {'verbose': True}), set()
        seen = set()
        while task and task['id'] not in seen:
            seen.add(task['id'])
            families.add(self.task_family(task, agents) or f'unknown:{task["agent"]}')
            previous = task.get('parent_id') or (task.get('work_related_task_id')
                                                 if task.get('work_relation') != 'review' else None)
            task = self.client.call('get_task', {'task_id': previous}) if previous else None
        self.state['candidates'][task_id] = dict(commit=commit, authors=sorted(families), task_id=task_id)
        self.save()
        return self.state['candidates'][task_id]

    @staticmethod
    def task_family(task, agents):
        """From the model recorded when the task ran: the executor may be configured differently by now."""
        return model_family(task.get('model'), agents.get(task.get('agent')) or {})

    def proven(self, record):
        """Landing evidence for exactly this commit under the current manifest entry."""
        if record.get('digest') != self.digest or not (record.get('acceptance') or {}).get('passed'):
            return False
        return not self.item['core'] or (record.get('review') or {}).get('verdict') == 'PASS'

    def prepare(self, candidate):
        """(stage head, commit to land, already landed)."""
        if run_safe_git(self.repo, 'symbolic-ref', '-q', self.stage).returncode == 0:
            raise Stop('needs_controller', 'stage 是符号引用')
        if f'branch {self.stage}\0' in _git(self.repo, 'worktree', 'list', '--porcelain', '-z'):
            raise Stop('needs_controller', 'stage 正被某个工作区检出，请先移走再合入')
        head = _resolve(self.repo, self.stage)
        if head is None:
            raise Stop('needs_controller', 'stage 分支不存在')
        source = candidate['commit']
        for commit, record in self.state['records'].items():
            if record['source'] == source and self.proven(record) and _is_ancestor(self.repo, commit, head):
                return head, commit, True
        # Other items may have landed between freezing the manifest and dispatching this one: what the
        # candidate already shares with the stage is not its own change.
        fork = run_safe_git(self.repo, 'merge-base', head, source).stdout.strip()
        if not fork or not _is_ancestor(self.repo, self.item['base'], fork):
            raise Stop('needs_controller', '候选或 stage 不包含条目的 base')
        check_range(self.repo, fork, source, self.item)
        target = source
        if not _is_ancestor(self.repo, head, source):
            target = rebase_onto(self.repo, fork, head, source)
            _git(self.repo, 'update-ref', f'refs/heads/review/{self.manifest["batch"]}/{self.item_id}-{target[:12]}',
                 target)
        paths = check_range(self.repo, head, target, self.item)
        record = self.state['records'].get(target)
        if record is None or record['digest'] != self.digest or record['authors'] != candidate['authors']:
            self.state['records'][target] = dict(digest=self.digest, source=source, base=head, paths=paths,
                                                 authors=candidate['authors'])
            self.save()
        return head, target, False

    def accept(self, commit):
        record = self.state['records'][commit]
        if not (record.get('acceptance') or {}).get('passed'):
            record['acceptance'] = run_acceptance(self.repo, commit, self.item,
                                                  self.directory / f'{self.item_id}-{commit[:12]}.log', self.deadline)
            self.save()
        if not record['acceptance']['passed']:
            raise Stop('failed', record['acceptance']['reason'])

    # -- review

    def reviewers(self, record):
        agents = self.client.call('list_agents', {'verbose': True})
        authors = set(record['authors']) | set(self.item['authors'])
        for name in self.item['reviewers']:
            info = agents.get(name) or {}
            family = model_family(info.get('model'), info)
            if not authors or family is None or family in authors or any(a.startswith('unknown:') for a in authors):
                raise Stop('needs_controller', f'无法确认审核方 {name}（{family or "家族未知"}）与作者'
                                               f'（{", ".join(sorted(authors)) or "未填"}）不同家族')
        return self.item['reviewers']

    def review_checkout(self, commit):
        """Fresh checkout at a fixed path. Only called before the request that names it is stored."""
        tree = self.directory / 'review' / commit
        private_dir(tree.parent)
        self.drop_review_checkout(tree)
        materialize(self.repo, commit, tree, tree.parent / f'{commit}.git')
        return tree

    @staticmethod
    def drop_review_checkout(tree):
        for path in (tree, tree.parent / f'{tree.name}.git'):
            shutil.rmtree(path, ignore_errors=True)

    def dispatch_review(self, commit, record, task_id):
        """Dispatch or re-attach to the review; False when every reviewer is out of quota."""
        review = record.setdefault('review', {'round': 1})
        for agent in self.reviewers(record):
            if review.get('task_id'):
                return True
            if not review.get('request'):
                prompt = REVIEW_PROMPT.format(
                    commit=commit, base=record['base'], goal=self.item['goal'] or '见提交说明',
                    focus=self.item['review_focus'] or '正确性、失败路径、重试和并发、数据安全',
                    checks='\n'.join('- ' + c for c in self.item['checks']))
                request = dict(request_id=f'deliver:{self.manifest["batch"]}:{self.item_id}:{commit[:12]}:'
                                          f'{self.digest[:8]}:{agent}:{review["round"]}',
                               agent=agent, prompt=prompt, cwd=str(self.review_checkout(commit)), mode='read_only',
                               work_item_id=self.manifest['work_item_id'], relation='review', timeout_seconds=3600)
                if task_id:
                    request['related_task_id'] = task_id
                review['request'] = request
                self.save()  # before the call: a repeated run replays exactly this request
            while True:
                try:
                    review['task_id'] = self.client.call('submit_task', {**review['request'], **self.lease})['id']
                    self.save()
                    return True
                except HubError as error:
                    if error.code == 'QUOTA_EXHAUSTED':
                        break
                    if error.code != 'QUOTA_SWITCHING':
                        raise
                except OSError:
                    pass  # the daemon may be restarting; the same request finds the task if it was accepted
                self.pause(15)
            del review['request']  # refused: no task exists
            self.save()
        return False

    def collect_review(self, commit, record):
        """True on PASS, None when the attempt died of quota; anything else stops."""
        review = record['review']
        outcome, _ = wait_for_tasks(self.client, [review['task_id']], self.remaining())
        if outcome != 'done':
            raise Stop('timeout' if outcome == 'timeout' else 'needs_controller', '审核还没结束')
        result = self.client.call('get_result', {'task_id': review['task_id']})
        answer = str(result.get('answer') or '')
        if result.get('state') != 'succeeded':
            errors = json.dumps([result.get('errors'), result.get('error')], ensure_ascii=False)
            record['review'] = {'round': review['round'] + 1}
            self.save()
            if is_quota_error_text(errors):
                return None
            raise Stop('needs_controller', f'审核任务 {review["task_id"]} 状态为 {result.get("state")}，重跑会重新派发')
        verdicts = {match.groups() for match in _VERDICT.finditer(answer)}
        tree = Path(review['request']['cwd'])
        untouched = (not result.get('workspace_modified') and _resolve(tree, 'HEAD') == commit
                     and not _tree_state(tree, tree.parent / f'{commit}.git'))
        ran_as = self.task_family(self.client.call('get_task', {'task_id': review['task_id']}),
                                  self.client.call('list_agents', {'verbose': True}))
        independent = ran_as and ran_as not in {*record['authors'], *self.item['authors']}
        valid = len(verdicts) == 1 and next(iter(verdicts))[1] == commit and untouched and independent
        review.update(verdict=next(iter(verdicts))[0] if valid else 'INCONCLUSIVE', answer=redact(answer)[-6000:])
        self.save()
        self.drop_review_checkout(tree)
        return self.check_verdict(review)

    @staticmethod
    def check_verdict(review):
        if review['verdict'] == 'PASS':
            return True
        raise Stop('failed' if review['verdict'] == 'FAIL' else 'needs_controller',
                   '审核不通过' if review['verdict'] == 'FAIL' else '审核结论缺失、与提交号不符、审核检出被改动，或实际审核模型与作者同家族')

    # -- flow

    def land(self, head, commit):
        with _locked(self.directory / '.manifest.lock', self.pause):
            self.load()  # judge by what is on disk now
            if commit not in self.state['records'] or not self.proven(self.state['records'][commit]):
                raise Stop('needs_controller', f'{commit[:12]} 没有通过的验收（或审核）记录，拒绝合入')
            moved = run_safe_git(self.repo, 'update-ref', '--no-deref', self.stage, commit, head)
        if moved.returncode:
            raise Stop('needs_controller', 'stage 已被改动，合入失败')

    def run(self, task_id=None, commit=None, land=False):
        try:
            with self.lock('item', str(self.state_path)):
                return self.advance(task_id, commit, land)
        except Stop as stop:
            return self.report(stop.outcome, stop.reason, None)

    def advance(self, task_id, commit, land):
        candidate = None
        try:
            if task_id:
                candidate = self.candidate_from_task(task_id)
            elif _SHA.fullmatch(commit or '') and _resolve(self.repo, commit) == commit:
                candidate = dict(commit=commit, authors=[], task_id=None)
            else:
                raise Stop('needs_controller', '--commit 须为仓库里存在的 40 位完整 SHA')
            while True:
                with self.lock('stage', self.repo, self.stage):
                    head, target, landed = self.prepare(candidate)
                    if landed:
                        return self.report('done', '已合入', target, landed=True)
                    self.accept(target)
                    record = self.state['records'][target]
                    ready = not self.item['core'] or 'verdict' in record.get('review', {})
                    if ready and self.item['core']:
                        self.check_verdict(record['review'])
                    if not ready and self.dispatch_review(target, record, task_id):
                        ready = self.collect_review(target, record)
                    if ready:
                        if land:
                            self.land(head, target)
                        return self.report('done', '已合入' if land else '可以合入', target, landed=land)
                # Out of quota: wait without the lock so items that need no review can go on. An unreadable
                # quota (reported after about 15 minutes) just means trying the dispatch again.
                self.pause(60)
                if wait_for_quota(self.client, self.item['reviewers'], self.remaining())[0] == 'timeout':
                    raise Stop('timeout', '审核方额度还没恢复')
        except Stop as stop:
            source = candidate and candidate['commit']
            target = next((sha for sha, record in reversed(self.state['records'].items())
                           if record['source'] == source), source)
            return self.report(stop.outcome, stop.reason, target)

    def report(self, outcome, reason, commit, landed=False):
        record = self.state['records'].get(commit) or {}
        review = record.get('review') or {}
        return dict(outcome=outcome, reason=reason, batch=self.manifest['batch'], item=self.item_id, landed=landed,
                    commit=commit, source=record.get('source'), stage=self.manifest['stage'], core=self.item['core'],
                    base=record.get('base'), paths=record.get('paths', []),
                    checks=(record.get('acceptance') or {}).get('checks', []),
                    log=str(self.directory / f'{self.item_id}-{(commit or "")[:12]}.log'),
                    review={k: review.get(k) for k in ('verdict', 'task_id', 'answer')})


def render(report):
    """The one page a controller reads."""
    lines = [f'# {report["batch"]}/{report["item"]}：{report["reason"]}（{report["outcome"]}）',
             f'提交：{report["commit"] or "无"}' + (f'（来自 {report["source"]}）'
                                                  if report['source'] not in {None, report['commit']} else ''),
             f'stage：{report["stage"]}，{"已合入" if report["landed"] else "未合入"}；接在 {report["base"] or "无"} 之后',
             f'改动文件（{len(report["paths"])}）：' + ', '.join(report['paths'][:30])
             + (' …' if len(report['paths']) > 30 else ''), '验收：' + ('' if report['checks'] else '没有跑')]
    for check in report['checks']:
        lines.append(f'- 退出码 {check["exit_code"]}，{check["seconds"]} 秒：{check["command"]}')
        if check['exit_code'] != 0:
            lines += ['    ' + line[:300] for line in check['tail']] + [f'    完整输出：{report["log"]}']
    review = report['review']
    if not report['core']:
        lines.append('审核：非核心条目，不送审')
    else:
        lines.append(f'审核：{review["verdict"] or "没有结论"}' + (f'（任务 {review["task_id"]}）'
                                                             if review['task_id'] else ''))
        lines += ['    ' + line for line in (review['answer'] or '').strip().splitlines()[-20:]]
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='agent-hub deliver', description='批次条目：沙箱验收、核心送审、合入 stage')
    commands = parser.add_subparsers(dest='action', required=True)
    init = commands.add_parser('init', help='派发前冻结批次清单（格式见 docs/deliver.md）')
    init.add_argument('manifest', help='JSON 文件')
    init.add_argument('--replace', action='store_true', help='用新清单换掉已冻结的；条目有变的旧记录失效')
    run = commands.add_parser('run', help='推进一个条目；放后台运行，重跑从断点继续。退出码 0 完成，1 未通过，2 超时，3 要主控处理')
    run.add_argument('batch')
    run.add_argument('item')
    source = run.add_mutually_exclusive_group(required=True)
    source.add_argument('--task', help='Hub 任务 ID，会先等它结束')
    source.add_argument('--commit', help='主控自己写的提交，40 位 SHA（核心条目须在清单填 authors）')
    run.add_argument('--land', action='store_true', help='通过后快进 stage；不加则只出结论')
    run.add_argument('--timeout', type=int, default=14400, metavar='SECONDS')
    run.add_argument('--controller-id')
    run.add_argument('--controller-epoch', type=int)
    run.add_argument('--json', action='store_true', help='输出 JSON 而不是一页文字')
    args = parser.parse_args(argv)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # unwind: kill the check, remove its checkout
    try:
        if args.action == 'init':
            raw = json.loads(Path(args.manifest).read_text(encoding='utf-8'))
            print(json.dumps(init_batch(raw, data_dir(), args.replace), ensure_ascii=False, indent=2))
            return 0
        lease = {k: v for k, v in (('controller_id', args.controller_id), ('controller_epoch', args.controller_epoch))
                 if v is not None}
        report = Delivery(Client(), data_dir(), args.batch, args.item, args.timeout, lease).run(
            args.task, args.commit, args.land)
    except (HubError, OSError, ValueError, subprocess.SubprocessError) as error:
        payload = error.payload() if isinstance(error, HubError) else {'code': type(error).__name__,
                                                                      'message': redact(error)[:300]}
        print(json.dumps({'error': payload}, ensure_ascii=False))
        return EXIT_CODES['needs_controller']
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render(report))
    return EXIT_CODES[report['outcome']]


if __name__ == '__main__':
    sys.exit(main())
