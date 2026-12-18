import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from . import workspaces as _ws
from .models import HubError

_log = logging.getLogger(__name__)

CLONE_EXTRA_GIT_CONFIG = (
    '-c', 'core.useReplaceRefs=false',
    '-c', 'core.commitGraph=false',
    '-c', 'core.multiPackIndex=false',
    '-c', 'diff.ignoreSubmodules=all',
    '-c', 'submodule.recurse=false',
    '-c', 'status.submoduleSummary=false',
)

CLONE_ALLOWED_HUB_COMMANDS = frozenset({'status', 'diff', 'ls-files'})
CLONE_DISK_MULTIPLIER = 1.2
CLONE_DISK_MARGIN_BYTES = 32 * 1024 * 1024
_ALTERNATES_MAX_BYTES = 4096
_HEX_SHA_RE = re.compile(r'^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$')
_FORBIDDEN_GIT_ENTRIES = (
    ('commondir',),
    ('gitdir',),
    ('shallow',),
    ('info', 'grafts'),
    ('objects', 'info', 'http-alternates'),
)
_CLONE_SUBMODULE_GUARDED_COMMANDS = frozenset({'status', 'diff'})
_MIRRORED_CORE_FLAGS = ('ignorecase', 'precomposeunicode', 'symlinks')
_JOURNAL_DIRNAME = '.journal'
_JOURNAL_MAX_BYTES = 16 * 1024
_JOURNAL_VERSION = 3
_JOURNAL_TMP_PREFIX = '.hub-journal-'
# intent: written before update-ref (anchor may or may not exist); anchor: update-ref succeeded;
# partial: .partial was created and its dev/ino journaled;
# reclaiming: directory identity consumed before removal, so a later scan cannot reuse it.
_JOURNAL_PHASES = ('intent', 'anchor', 'partial', 'reclaiming')
_ANCHOR_MESSAGE_PREFIX = 'agent-hub: clone anchor '
_NONCE_RE = re.compile(r'^[0-9a-f]{32}$')
_SHOW_REF_MISSING = 2
_REFNAME_FORBIDDEN_CHARS = frozenset(' ~^:?*[\\/')


def _safe_remove_path(path):
    """Remove a file, symlink, or directory without following symlinks."""
    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        path.unlink()
        return True
    shutil.rmtree(path)
    return True


def _is_real_dir(path):
    try:
        info = Path(path).lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _emit(on_event, task_id, kind, data):
    _log.warning('克隆工作区事件 %s（%s）：%s', kind, task_id, data)
    if on_event is None:
        return
    try:
        on_event(task_id, kind, data)
    except Exception:
        _log.warning('记录克隆工作区事件失败: %s', kind, exc_info=True)


def _journal_path(clones_root, task_id):
    return Path(clones_root) / _JOURNAL_DIRNAME / (task_id + '.json')


def _fsync_dir(path):
    """fsync a directory so a create/rename inside it is durable; any failure is raised.

    Windows cannot open a directory for fsync (NTFS journals metadata), so it is skipped there.
    """
    if os.name == 'nt':
        return
    dir_fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _write_prepare_journal(clones_root, journal):
    """Durably persist the prepare journal; any mkdir/open/write/fsync failure stops prepare."""
    journal_dir = Path(clones_root) / _JOURNAL_DIRNAME
    try:
        try:
            os.mkdir(journal_dir)
        except FileExistsError:
            pass
        if not _is_real_dir(journal_dir):
            raise HubError('WORKSPACE_PREPARE_FAILED', f'克隆准备日志目录不是真实目录: {journal_dir}')
        if journal['phase'] == 'intent':
            # A prior prepare may have created these directories and failed to sync them.
            _fsync_dir(clones_root)
            _fsync_dir(Path(clones_root).parent)
        payload = json.dumps(journal, ensure_ascii=False, sort_keys=True).encode('utf-8')
        fd, tmp_name = tempfile.mkstemp(prefix=_JOURNAL_TMP_PREFIX, dir=str(journal_dir))
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, _journal_path(clones_root, journal['task_id']))
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        try:
            _fsync_dir(journal_dir)
        except OSError:
            if journal['phase'] == 'intent':
                # No anchor write has run. Permit a retry of the entire durability check.
                _remove_prepare_journal(clones_root, journal['task_id'])
            raise
    except OSError as exc:
        raise HubError('WORKSPACE_PREPARE_FAILED', f'写入克隆准备日志失败：{exc}') from exc


def _remove_prepare_journal(clones_root, task_id):
    try:
        _safe_remove_path(_journal_path(clones_root, task_id))
    except OSError:
        _log.warning('清理克隆准备日志失败: %s', task_id, exc_info=True)


def _read_prepare_journal(path):
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > _JOURNAL_MAX_BYTES:
        return None
    try:
        data = json.loads(path.read_bytes().decode('utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get('version') != _JOURNAL_VERSION:
        return None
    if not all(isinstance(data.get(k), str) and data.get(k)
               for k in ('task_id', 'branch', 'baseline', 'target', 'partial', 'phase', 'nonce')):
        return None
    if data['phase'] not in _JOURNAL_PHASES or not _NONCE_RE.match(data['nonce']):
        return None
    repo = data.get('repo')
    if (not isinstance(repo, dict) or not isinstance(repo.get('commondir'), str) or not repo['commondir']
            or type(repo.get('dev')) is not int or type(repo.get('ino')) is not int):
        return None
    dev, ino = data.get('dir_dev'), data.get('dir_ino')
    if not ((dev is None and ino is None) or (type(dev) is int and type(ino) is int)):
        return None
    if (data['phase'] == 'partial') != (dev is not None):
        return None
    return data


def _referenced_workspaces(records):
    paths, branches = set(), set()
    for record in records:
        workspace = record.get('workspace')
        if isinstance(workspace, str) and workspace:
            try:
                paths.add(_ws.workspace_key(workspace))
            except OSError:
                paths.add(os.path.normcase(os.path.abspath(workspace)))
        branch = record.get('workspace_branch')
        if isinstance(branch, str) and branch:
            branches.add(branch[len('refs/heads/'):] if branch.startswith('refs/heads/') else branch)
    return paths, branches


def _main_repo_identity(cwd):
    commondir = _ws.git_common_dir(cwd)
    try:
        info = commondir.lstat()
    except OSError as exc:
        raise HubError('WORKSPACE_PREPARE_FAILED', f'无法读取主仓库 commondir：{exc}') from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise HubError('WORKSPACE_PREPARE_FAILED', f'主仓库 commondir 不是真实目录: {commondir}')
    return {'commondir': str(commondir), 'dev': info.st_dev, 'ino': info.st_ino}


def _pinned_main_git(commondir, *args, timeout=30):
    """Run git against the main repository's own gitdir, never via discovery from a path."""
    commondir = Path(commondir)
    return _ws.run_safe_git(commondir, *args, timeout=timeout,
                            git_dir=str(commondir), ceiling=str(commondir.parent))


def _anchor_message(nonce):
    return _ANCHOR_MESSAGE_PREFIX + nonce


def _ref_state(commondir, ref):
    """Return 'present', 'absent' or 'error'; only show-ref's documented missing code means absent."""
    probe = _pinned_main_git(commondir, 'show-ref', '--exists', ref)
    if probe.returncode == 0:
        return 'present'
    if probe.returncode == _SHOW_REF_MISSING and 'fatal' not in (probe.stderr or '').lower():
        return 'absent'
    return 'error'


def _anchor_owned(commondir, ref, journal):
    """Prove the anchor is the one this prepare created: its reflog must be exactly one entry,
    at the baseline, carrying this prepare's one-time nonce. Anything else is unproven.
    """
    log = _pinned_main_git(commondir, 'log', '-g', '--no-abbrev', '--format=%H %gs', ref, '--')
    if log.returncode != 0:
        return False
    lines = [line for line in log.stdout.splitlines() if line.strip()]
    expected = journal['baseline'].lower() + ' ' + _anchor_message(journal['nonce'])
    return len(lines) == 1 and lines[0].strip().lower() == expected.lower()


def _release_anchor(journal):
    """CAS-delete the journaled anchor in the identity-pinned main repository.

    Never dereferences a symref and never deletes an anchor whose reflog does not prove this
    prepare created it. Returns (outcome, details): deleted / missing / moved are settled;
    symref / unowned / failed leave the anchor in place and the journal must be kept.
    """
    repo = journal['repo']
    commondir = Path(repo['commondir'])
    branch, baseline = journal['branch'], journal['baseline']
    details = {'branch': branch, 'baseline': baseline, 'commondir': str(commondir)}
    if branch != 'hub/' + journal['task_id'] or not _HEX_SHA_RE.match(baseline):
        return 'failed', dict(details, reason='journal_invalid')
    try:
        info = commondir.lstat()
    except OSError:
        return 'failed', dict(details, reason='repo_missing')
    if (stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode)
            or (info.st_dev, info.st_ino) != (repo['dev'], repo['ino'])):
        return 'failed', dict(details, reason='repo_identity_mismatch')
    ref = 'refs/heads/' + branch
    symbolic = _pinned_main_git(commondir, 'symbolic-ref', '-q', ref)
    if symbolic.returncode == 0:
        return 'symref', dict(details, reason='anchor_is_symref', target=symbolic.stdout.strip())
    state = _ref_state(commondir, ref)
    if state == 'absent':
        return 'missing', details
    if state == 'error':
        return 'failed', dict(details, reason='ref_read_failed')
    if not _anchor_owned(commondir, ref, journal):
        return 'unowned', dict(details, reason='ownership_unproven')
    deleted = _pinned_main_git(commondir, 'update-ref', '--no-deref', '-d', ref, baseline)
    if deleted.returncode == 0:
        return 'deleted', details
    state = _ref_state(commondir, ref)
    if state == 'absent':
        return 'missing', details
    if state == 'error':
        return 'failed', dict(details, reason='ref_read_failed', stderr=deleted.stderr.strip()[:200])
    current = _pinned_main_git(commondir, 'rev-parse', '--verify', '--quiet', ref)
    actual = current.stdout.strip() if current.returncode == 0 else ''
    if not actual:
        return 'failed', dict(details, reason='ref_read_failed', stderr=current.stderr.strip()[:200])
    if actual.lower() == baseline.lower():
        return 'failed', dict(details, reason='update_ref_failed', stderr=deleted.stderr.strip()[:200])
    return 'moved', dict(details, reason='anchor_moved', actual=actual)


def _reclaim_owned_dir(path, dev, ino):
    """Remove a prepare-created directory only while lstat still shows the journaled dev/ino.

    Returns 'absent', 'removed', 'unrecorded' (no journaled identity: never removed, even
    when empty) or 'mismatch'.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 'absent'
    if dev is None:
        return 'unrecorded'
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return 'mismatch'
    if (info.st_dev, info.st_ino) != (dev, ino):
        return 'mismatch'
    shutil.rmtree(path)
    return 'removed'


def _rollback_journal(clones_root, journal, *, on_event):
    """Undo a failed prepare described by its journal; drop the journal only if fully settled."""
    task_id = journal['task_id']
    dev, ino = journal['dir_dev'], journal['dir_ino']
    if dev is not None:
        journal = dict(journal, phase='reclaiming', dir_dev=None, dir_ino=None)
        try:
            _write_prepare_journal(clones_root, journal)
        except HubError:
            _emit(on_event, task_id, 'workspace_prepare_journal_kept', {
                'journal': str(_journal_path(clones_root, task_id)), 'reason': 'reclaim_journal_failed'})
            return False
    settled = True
    for path in (Path(journal['target']), Path(journal['partial'])):
        try:
            state = _reclaim_owned_dir(path, dev, ino)
            if state == 'removed':
                dev = ino = None
            reason = 'identity_unrecorded' if state == 'unrecorded' else 'identity_unverified'
        except OSError:
            dev = ino = None
            _log.warning('回收克隆目录失败: %s', path, exc_info=True)
            state, reason = 'mismatch', 'remove_failed'
        if state in {'mismatch', 'unrecorded'}:
            settled = False
            _emit(on_event, task_id, 'workspace_orphan_kept', {'path': str(path), 'reason': reason})
    if settled:
        try:
            outcome, details = _release_anchor(journal)
        except Exception as exc:
            outcome, details = 'failed', {'branch': journal['branch'], 'reason': f'release_error: {exc}'}
        if outcome in {'moved', 'symref', 'unowned', 'failed'}:
            _emit(on_event, task_id, 'workspace_anchor_kept', dict(details, cwd=journal['repo']['commondir']))
        if outcome in {'symref', 'unowned', 'failed'}:
            settled = False
    if settled:
        _remove_prepare_journal(clones_root, task_id)
    else:
        _emit(on_event, task_id, 'workspace_prepare_journal_kept', {
            'journal': str(_journal_path(clones_root, task_id)), 'reason': 'rollback_incomplete'})
    return settled


def cleanup_orphan_clones(clones_root, records=None, on_event=None):
    """Startup scan: roll back crashed prepares that a journal proves Hub started.

    Without records nothing is touched. Only a journaled target/partial whose dev/ino still
    matches, with no task record referencing its path, .partial path or branch, is removed;
    everything else under clones/ (no journal, recorded, no or mismatched identity) is kept and
    reported. An anchor is deleted only when its reflog proves this prepare created it.
    """
    root = Path(clones_root)
    if records is None or not _is_real_dir(root):
        return []
    paths, branches = _referenced_workspaces(records)
    removed = []
    journaled = set()

    journal_dir = root / _JOURNAL_DIRNAME
    if _is_real_dir(journal_dir):
        for entry in sorted(journal_dir.iterdir()):
            name = entry.name
            if not name.endswith('.json'):
                if name.startswith(_JOURNAL_TMP_PREFIX):
                    try:
                        if stat.S_ISREG(entry.lstat().st_mode):
                            entry.unlink()
                    except OSError:
                        _log.warning('清理克隆准备日志临时文件失败: %s', entry, exc_info=True)
                continue
            task_id = name[:-len('.json')]
            journal = _read_prepare_journal(entry)
            target, partial = root / task_id, root / (task_id + '.partial')
            valid = (
                journal is not None
                and _is_valid_task_id(task_id)
                and journal['task_id'] == task_id
                and journal['branch'] == 'hub/' + task_id
                and journal['target'] == str(target)
                and journal['partial'] == str(partial)
            )
            if not valid:
                _emit(on_event, task_id, 'workspace_prepare_journal_kept',
                      {'journal': str(entry), 'reason': 'journal_invalid'})
                continue
            journaled.update({task_id, task_id + '.partial'})
            if _ws.workspace_key(partial) in paths:
                # A record pointing at the .partial path is never ours to settle.
                _emit(on_event, task_id, 'workspace_prepare_journal_kept',
                      {'journal': str(entry), 'reason': 'partial_referenced'})
                continue
            if _ws.workspace_key(target) in paths or journal['branch'] in branches:
                _remove_prepare_journal(root, task_id)
                continue
            # Every phase may own an anchor (intent: update-ref may have run before the crash);
            # _release_anchor only deletes one whose reflog carries this journal's nonce.
            if _rollback_journal(root, journal, on_event=on_event):
                removed.append(task_id)

    for entry in sorted(root.iterdir()):
        name = entry.name
        if name == _JOURNAL_DIRNAME or name in journaled:
            continue
        if _ws.workspace_key(entry) in paths:
            continue
        task_id = name[:-len('.partial')] if name.endswith('.partial') else name
        _emit(on_event, task_id, 'workspace_orphan_kept', {'path': str(entry), 'reason': 'no_prepare_journal'})
    return removed


def expected_alternates_bytes(expected_commondir):
    """Return the exact expected bytes for .git/objects/info/alternates."""
    objects_dir = Path(expected_commondir).resolve() / 'objects'
    rendered = objects_dir.as_posix() if os.name == 'nt' else str(objects_dir)
    return (rendered + '\n').encode('utf-8')


def main_repo_core_flags(expected_commondir):
    """Read filesystem-dependent core.* booleans from the main repository config file (no includes)."""
    if not expected_commondir:
        return {}
    common = Path(expected_commondir)
    pattern = r'^core\.(' + '|'.join(_MIRRORED_CORE_FLAGS) + r')$'
    try:
        result = _ws.run_safe_git(
            common, 'config', '--file', str(common / 'config'), '--bool', '--get-regexp', pattern,
            timeout=10,
        )
    except (OSError, ValueError):
        return {}
    if result.returncode != 0:
        return {}
    flags = {}
    for line in result.stdout.splitlines():
        key, _, value = line.strip().partition(' ')
        name = key.lower()[len('core.'):]
        if name in _MIRRORED_CORE_FLAGS and value in {'true', 'false'}:
            flags[name] = value
    return flags


def _clone_git_config_template(core_flags=None):
    """Return the clean Hub-owned .git/config template (whole overwrite, not blacklist)."""
    flags = core_flags or {}
    lines = [
        '[core]',
        '\trepositoryformatversion = 0',
        f'\tfilemode = {"false" if os.name == "nt" else "true"}',
        '\tbare = false',
        '\tlogallrefupdates = true',
        '\tuntrackedCache = false',
    ]
    for name in _MIRRORED_CORE_FLAGS:
        if flags.get(name) in {'true', 'false'}:
            lines.append(f'\t{name} = {flags[name]}')
    lines.extend([
        '[user]',
        '\tname = Agent Hub',
        '\temail = agent-hub@localhost',
        '',
    ])
    return '\n'.join(lines).encode('utf-8')


def _require_real_dir(path, label):
    """Verify path exists, is not a symlink, and is a real directory; return lstat result."""
    try:
        info = Path(path).lstat()
    except OSError:
        raise HubError('WORKSPACE_GIT_TAMPERED', f'克隆工作区缺少 {label}，已拒绝执行 git') from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise HubError('WORKSPACE_GIT_TAMPERED', f'克隆工作区 {label} 不是真实目录，已拒绝执行 git')
    return info


def _require_real_file(path, label):
    try:
        info = Path(path).lstat()
    except OSError:
        raise HubError('WORKSPACE_GIT_TAMPERED', f'克隆工作区缺少 {label}，已拒绝执行 git') from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise HubError('WORKSPACE_GIT_TAMPERED', f'克隆工作区 {label} 不是普通文件，已拒绝执行 git')
    return info


def clone_identity_from_record(task):
    """Strict clone identity from a task record; a missing or malformed field means tampered."""
    commondir = task.get('workspace_commondir')
    gitdir = task.get('workspace_gitdir')
    if not isinstance(commondir, str) or not commondir:
        raise HubError('WORKSPACE_GIT_TAMPERED', '任务记录缺少 workspace_commondir，已拒绝执行 git')
    if not isinstance(gitdir, str) or not gitdir:
        raise HubError('WORKSPACE_GIT_TAMPERED', '任务记录缺少 workspace_gitdir，已拒绝执行 git')
    for key in ('workspace_dev', 'workspace_ino'):
        if type(task.get(key)) is not int:
            raise HubError('WORKSPACE_GIT_TAMPERED', f'任务记录缺少或非法 {key}，已拒绝执行 git')
    return {
        'expected_commondir': commondir,
        'expected_gitdir': gitdir,
        'expected_dev': task['workspace_dev'],
        'expected_ino': task['workspace_ino'],
    }


def verify_clone_identity(
    workspace,
    *,
    expected_commondir,
    expected_gitdir=None,
    expected_dev=None,
    expected_ino=None,
    require_dev_ino=True,
):
    """Verify clone directory identity, .git structure, forbidden files, and alternates.

    Reusable by T2/T3/T4/T6. Fails closed with WORKSPACE_GIT_TAMPERED on any mismatch.
    In strict mode (require_dev_ino) the recorded gitdir and integer dev/ino are mandatory.
    Returns (resolved_gitdir, resolved_commondir, st_dev, st_ino).
    """
    if not workspace:
        raise HubError('WORKSPACE_GIT_TAMPERED', '克隆工作区路径为空，已拒绝执行 git')
    if not expected_commondir:
        raise HubError('WORKSPACE_GIT_TAMPERED', '缺少主仓库 commondir 记录，已拒绝执行 git')
    if require_dev_ino:
        if type(expected_dev) is not int or type(expected_ino) is not int:
            raise HubError('WORKSPACE_GIT_TAMPERED', '缺少克隆工作区 dev/ino 身份记录，已拒绝执行 git')
        if not isinstance(expected_gitdir, str) or not expected_gitdir:
            raise HubError('WORKSPACE_GIT_TAMPERED', '缺少克隆工作区 gitdir 记录，已拒绝执行 git')

    ws = Path(workspace)
    ws_info = _require_real_dir(ws, '工作区目录')

    if expected_dev is not None and ws_info.st_dev != expected_dev:
        raise HubError(
            'WORKSPACE_GIT_TAMPERED',
            '克隆工作区 st_dev 与准备时不一致，已拒绝执行 git',
            {'expected_dev': expected_dev, 'actual_dev': ws_info.st_dev},
        )
    if expected_ino is not None and ws_info.st_ino != expected_ino:
        raise HubError(
            'WORKSPACE_GIT_TAMPERED',
            '克隆工作区 st_ino 与准备时不一致，已拒绝执行 git',
            {'expected_ino': expected_ino, 'actual_ino': ws_info.st_ino},
        )
    actual_gitdir = ws.resolve() / '.git'
    if expected_gitdir is not None and (
            os.path.normcase(str(Path(expected_gitdir))) != os.path.normcase(str(actual_gitdir))):
        raise HubError(
            'WORKSPACE_GIT_TAMPERED',
            '克隆工作区 gitdir 与任务记录不一致，已拒绝执行 git',
            {'expected_gitdir': str(expected_gitdir), 'actual_gitdir': str(actual_gitdir)},
        )

    dot_git = ws / '.git'
    _require_real_dir(dot_git, '.git')
    # Without a real HEAD/refs git stops treating .git as a repository and searches upward.
    _require_real_file(dot_git / 'HEAD', '.git/HEAD')
    _require_real_dir(dot_git / 'refs', '.git/refs')

    # If .git/info exists, it must not be a symlink (prevents hiding info/grafts).
    info_dir = dot_git / 'info'
    try:
        info_stat = info_dir.lstat()
    except FileNotFoundError:
        info_stat = None
    except OSError:
        raise HubError('WORKSPACE_GIT_TAMPERED', '克隆工作区 .git/info 无法检查，已拒绝执行 git') from None
    if info_stat is not None and (stat.S_ISLNK(info_stat.st_mode) or not stat.S_ISDIR(info_stat.st_mode)):
        raise HubError('WORKSPACE_GIT_TAMPERED', '克隆工作区 .git/info 非真实目录，已拒绝执行 git')

    _require_real_dir(dot_git / 'objects', '.git/objects')
    _require_real_dir(dot_git / 'objects' / 'info', '.git/objects/info')

    for parts in _FORBIDDEN_GIT_ENTRIES:
        probe = dot_git.joinpath(*parts)
        try:
            probe.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise HubError(
                'WORKSPACE_GIT_TAMPERED',
                f'克隆工作区禁止项 .git/{"/".join(parts)} 无法检查，已拒绝执行 git',
            ) from None
        raise HubError(
            'WORKSPACE_GIT_TAMPERED',
            f'克隆工作区检测到禁止文件 .git/{"/".join(parts)}，已拒绝执行 git',
            {'forbidden_path': str(probe)},
        )

    alternates = dot_git / 'objects' / 'info' / 'alternates'
    try:
        alt_info = alternates.lstat()
    except OSError:
        raise HubError('WORKSPACE_GIT_TAMPERED', '克隆工作区缺少 alternates 文件，已拒绝执行 git') from None
    if stat.S_ISLNK(alt_info.st_mode) or not stat.S_ISREG(alt_info.st_mode):
        raise HubError('WORKSPACE_GIT_TAMPERED', '克隆工作区 alternates 不是普通文件，已拒绝执行 git')
    if alt_info.st_size > _ALTERNATES_MAX_BYTES:
        raise HubError('WORKSPACE_GIT_TAMPERED', '克隆工作区 alternates 大小异常，已拒绝执行 git')
    try:
        actual_bytes = alternates.read_bytes()
    except OSError:
        raise HubError('WORKSPACE_GIT_TAMPERED', '克隆工作区 alternates 无法读取，已拒绝执行 git') from None

    expected_bytes = expected_alternates_bytes(expected_commondir)
    if actual_bytes != expected_bytes:
        raise HubError(
            'WORKSPACE_GIT_TAMPERED',
            '克隆工作区 alternates 与主仓库 objects 路径不一致，已拒绝执行 git',
            {'expected_alternates': expected_bytes.decode('utf-8', errors='replace').strip()},
        )

    return actual_gitdir, Path(expected_commondir).resolve(), ws_info.st_dev, ws_info.st_ino


def overwrite_clone_git_config(workspace, expected_commondir=None):
    """Atomically overwrite clone .git/config with Hub template and delete hooks/ and info/."""
    ws = Path(workspace)
    _require_real_dir(ws, '工作区目录')
    dot_git = ws / '.git'
    _require_real_dir(dot_git, '.git')

    payload = _clone_git_config_template(main_repo_core_flags(expected_commondir))
    tmp_path = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix='.hub-config-', dir=str(dot_git))
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dot_git / 'config')
        tmp_path = None
    except OSError as exc:
        raise HubError('WORKSPACE_PREPARE_FAILED', f'覆写克隆 .git/config 失败：{exc}') from exc
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    for name in ('hooks', 'info'):
        try:
            _safe_remove_path(dot_git / name)
        except OSError as exc:
            raise HubError('WORKSPACE_PREPARE_FAILED', f'清理克隆 .git/{name} 失败：{exc}') from exc


def clone_git_location(workspace):
    """Pin git to the clone's own .git so a broken clone can never fall through to a parent repo."""
    ws = Path(os.path.abspath(workspace))
    return {'git_dir': str(ws / '.git'), 'work_tree': str(ws), 'ceiling': str(ws.parent)}


def _clone_git_args(args):
    if args[0] in _CLONE_SUBMODULE_GUARDED_COMMANDS and '--ignore-submodules=all' not in args:
        return (args[0], '--ignore-submodules=all', *args[1:])
    return args


def _prepare_clone_git(workspace, expected_commondir, expected_gitdir, expected_dev, expected_ino,
                       *, verify, overwrite_config):
    if verify:
        verify_clone_identity(
            workspace,
            expected_commondir=expected_commondir,
            expected_gitdir=expected_gitdir,
            expected_dev=expected_dev,
            expected_ino=expected_ino,
        )
    if overwrite_config:
        overwrite_clone_git_config(workspace, expected_commondir=expected_commondir)


def run_clone_git(
    workspace,
    *args,
    expected_commondir=None,
    expected_gitdir=None,
    expected_dev=None,
    expected_ino=None,
    timeout=30,
    check=False,
    verify=True,
    overwrite_config=True,
    allow_prepare_ops=False,
):
    """Run git inside a clone workspace with safety overrides, identity check, and config overwrite."""
    if not args:
        raise HubError('INVALID_WORKSPACE', 'git 命令参数为空')
    # hash-object is not a general allowlisted command. The only permitted form is the
    # fixed rehash used after checkout; allow_prepare_ops cannot widen it, and config is
    # always overwritten first so .gitattributes filter drivers have no command to run.
    if args[0] == 'hash-object':
        if not _is_fixed_hash_object_command(args):
            raise HubError('INVALID_WORKSPACE', 'Hub 禁止在克隆工作区执行该 git hash-object 形式')
        overwrite_config = True
    elif not allow_prepare_ops and args[0] not in CLONE_ALLOWED_HUB_COMMANDS:
        raise HubError('INVALID_WORKSPACE', f'Hub 禁止在克隆工作区执行 git {args[0]}')
    _prepare_clone_git(workspace, expected_commondir, expected_gitdir, expected_dev, expected_ino,
                       verify=verify, overwrite_config=overwrite_config)
    return _ws.run_safe_git(
        workspace,
        *_clone_git_args(args),
        timeout=timeout,
        check=check,
        extra_config=CLONE_EXTRA_GIT_CONFIG,
        **clone_git_location(workspace),
    )


def popen_clone_git(
    workspace,
    *args,
    expected_commondir=None,
    expected_gitdir=None,
    expected_dev=None,
    expected_ino=None,
    verify=True,
    overwrite_config=True,
    **popen_kwargs,
):
    """Launch a hardened git subprocess inside a clone workspace."""
    if not args:
        raise HubError('INVALID_WORKSPACE', 'git 命令参数为空')
    if args[0] not in CLONE_ALLOWED_HUB_COMMANDS:
        raise HubError('INVALID_WORKSPACE', f'Hub 禁止在克隆工作区执行 git {args[0]}')
    _prepare_clone_git(workspace, expected_commondir, expected_gitdir, expected_dev, expected_ino,
                       verify=verify, overwrite_config=overwrite_config)
    return _ws.popen_safe_git(
        workspace,
        *_clone_git_args(args),
        extra_config=CLONE_EXTRA_GIT_CONFIG,
        **clone_git_location(workspace),
        **popen_kwargs,
    )


def check_baseline_exists(repo_cwd, baseline):
    """Verify that the baseline commit object exists in the main repository."""
    if not isinstance(baseline, str) or not _HEX_SHA_RE.match(baseline):
        raise HubError(
            'WORKSPACE_OBJECTS_MISSING',
            f'基线对象标识无效或缺失: {baseline!r}',
            {'baseline': baseline},
        )
    result = _ws.run_safe_git(repo_cwd, 'cat-file', '-e', baseline, timeout=30)
    if result.returncode != 0:
        raise HubError(
            'WORKSPACE_OBJECTS_MISSING',
            f'主仓库缺少基线对象 {baseline}，已拒绝准备克隆工作区',
            {'baseline': baseline},
        )


def estimate_checkout_bytes(repo_cwd, baseline):
    """Estimate working-tree checkout size from git ls-tree -r -l -z <baseline>."""
    result = _ws.run_safe_git(repo_cwd, 'ls-tree', '-r', '-l', '-z', baseline, timeout=60)
    if result.returncode != 0:
        raise HubError(
            'WORKSPACE_PREPARE_FAILED',
            '计算基线检出体积失败：' + result.stderr.strip()[:500],
        )
    total = 0
    for entry in result.stdout.split('\0'):
        if not entry:
            continue
        meta = entry.split('\t', 1)[0]
        parts = meta.split()
        if len(parts) >= 4 and parts[1] == 'blob' and parts[3].isdigit():
            total += int(parts[3])
    return total


def check_disk_space(target_parent, checkout_bytes, multiplier=CLONE_DISK_MULTIPLIER, margin=CLONE_DISK_MARGIN_BYTES):
    """Pre-check free disk space before creating a clone workspace."""
    required = int(checkout_bytes * multiplier) + margin
    try:
        usage = shutil.disk_usage(target_parent)
    except OSError as exc:
        raise HubError('WORKSPACE_PREPARE_FAILED', f'无法检查目标磁盘剩余空间：{exc}') from exc
    if usage.free < required:
        raise HubError(
            'WORKSPACE_PREPARE_FAILED',
            f'磁盘剩余空间不足（剩余 {usage.free} 字节，至少需要 {required} 字节）',
            {
                'free_bytes': usage.free,
                'required_bytes': required,
                'checkout_bytes': checkout_bytes,
            },
        )
    return usage.free


def _is_valid_task_id(task_id):
    """Task IDs become both clones/<id> and refs/heads/hub/<id>; enforce path and refname rules."""
    if not isinstance(task_id, str) or not task_id or task_id == '@':
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f or ch.isspace() or ch in _REFNAME_FORBIDDEN_CHARS
           for ch in task_id):
        return False
    if '..' in task_id or '@{' in task_id:
        return False
    if task_id.startswith('.') or task_id.endswith('.'):
        return False
    return not (task_id.endswith('.lock') or task_id.endswith('.partial'))


def _validate_task_id(clones_root, task_id):
    if not _is_valid_task_id(task_id):
        raise HubError('INVALID_WORKSPACE', f'非法任务 ID，无法构造克隆目录: {task_id!r}')
    root = Path(clones_root)
    target = root / task_id
    partial = root / (task_id + '.partial')
    if target.parent != root or partial.parent != root:
        raise HubError('INVALID_WORKSPACE', f'克隆路径越界: {task_id!r}')
    return target, partial


def check_object_format(repo_cwd):
    """Reject repositories whose object format is not sha1 (the clone config template is v0/sha1)."""
    result = _ws.run_safe_git(repo_cwd, 'rev-parse', '--show-object-format', timeout=30)
    fmt = result.stdout.strip().lower() if result.returncode == 0 else ''
    if not fmt:
        configured = _ws.run_safe_git(repo_cwd, 'config', '--get', 'extensions.objectformat', timeout=30)
        fmt = (configured.stdout.strip().lower() if configured.returncode == 0 else '') or 'sha1'
    if fmt != 'sha1':
        raise HubError(
            'WORKSPACE_PREPARE_FAILED',
            f'主仓库对象格式为 {fmt}，clone 隔离仅支持 sha1 仓库；请改用 worktree 隔离',
            {'object_format': fmt},
        )
    return fmt


def _checkout_rel_path_ok(name):
    """True for a repo-relative path Hub may place after `--` (no option, no traversal)."""
    if not isinstance(name, str) or not name or os.path.splitdrive(name)[0]:
        return False
    if os.name == 'nt' and '\\' in name:
        return False
    return all(part not in {'', '.', '..'} for part in name.split('/'))


def _fixed_hash_object_argv(rel_path):
    """`hash-object -t blob --path=<ls-tree path> -- <same path>`. No other options."""
    return ('hash-object', '-t', 'blob', '--path=' + rel_path, '--', rel_path)


def _is_fixed_hash_object_command(args):
    if (len(args) != 6 or args[0] != 'hash-object' or args[1] != '-t'
            or args[2] != 'blob' or args[4] != '--'):
        return False
    path_opt, rel = args[3], args[5]
    prefix = '--path='
    if (not isinstance(path_opt, str) or not isinstance(rel, str)
            or not path_opt.startswith(prefix) or path_opt[len(prefix):] != rel):
        return False
    return _checkout_rel_path_ok(rel)


def _read_checkout_object(repo_cwd, *args):
    """Read tree records or symlink blob contents without decoding Git's output."""
    result = subprocess.run(
        _ws.safe_git_command(repo_cwd, *args, extra_config=CLONE_EXTRA_GIT_CONFIG),
        capture_output=True, timeout=120, env=_ws.safe_git_env(),
    )
    if result.returncode != 0:
        detail = result.stderr.decode('utf-8', errors='replace').strip()[:500]
        raise HubError('WORKSPACE_PREPARE_FAILED', '检出后读取基线对象失败：' + detail)
    return result.stdout


def _rehash_checkout_blob(workspace, rel_path, oid, expected_commondir):
    """Blob id of a checked-out regular file, using the repo's attributes (eol) and no filter driver.

    `hash-object --path` applies the same clean conversion checkout used, so a 4-byte `a\\n`
    blob that lands on disk as `a\\r\\n` still matches. Byte length is not a match.
    """
    argv = _fixed_hash_object_argv(rel_path)
    if not _is_fixed_hash_object_command(argv):
        raise HubError('WORKSPACE_PREPARE_FAILED', f'检出后无法核对基线路径: {rel_path!r}')
    result = run_clone_git(
        workspace, *argv,
        timeout=120, verify=False, overwrite_config=True, allow_prepare_ops=False,
        expected_commondir=expected_commondir,
    )
    digest = result.stdout.strip().lower()
    if result.returncode != 0 or _HEX_SHA_RE.fullmatch(digest) is None:
        raise HubError('WORKSPACE_PREPARE_FAILED', f'检出后无法核对基线文件: {rel_path!r}')
    return digest == oid.decode('ascii').lower()


def verify_checkout_complete(repo_cwd, workspace, baseline, *, expected_commondir=None):
    """Prove checkout really wrote the baseline tree (git can exit 0 after ENOSPC short writes).

    Re-hash each regular file from the baseline tree (`ls-tree -r -z`, raw path bytes).
    Equal size is not acceptance: `eol=crlf` changes the worktree length, and a short
    write can leave a prefix of that length while the index still looks clean.
    """
    workspace = Path(workspace)
    # Whole-file overwrite first, so a poisoned clone config cannot define filter.*.clean/smudge
    # for the status or hash-object calls below.
    overwrite_clone_git_config(workspace, expected_commondir=expected_commondir)
    status = run_clone_git(
        workspace, 'status', '--porcelain', '--untracked-files=no',
        timeout=120, verify=False, overwrite_config=True, allow_prepare_ops=True,
        expected_commondir=expected_commondir,
    )
    if status.returncode != 0:
        raise HubError('WORKSPACE_PREPARE_FAILED', '检出后核验工作区失败：' + status.stderr.strip()[:500])
    if status.stdout.strip():
        raise HubError(
            'WORKSPACE_PREPARE_FAILED',
            '检出后工作区与基线不一致（可能磁盘已满导致写入不完整）',
            {'status': status.stdout.strip()[:500]},
        )
    tree = _read_checkout_object(repo_cwd, 'ls-tree', '-r', '-z', baseline)
    entries = tree.split(b'\0')
    if entries.pop():
        raise HubError('WORKSPACE_PREPARE_FAILED', '检出后基线文件列表不完整')
    checked_dirs = set()
    for entry in entries:
        meta, sep, raw_name = entry.partition(b'\t')
        parts = meta.split()
        components = raw_name.split(b'/')
        try:
            name = os.fsdecode(raw_name)
        except UnicodeError as exc:
            raise HubError('WORKSPACE_PREPARE_FAILED', f'检出后无法核对基线路径: {raw_name!r}') from exc
        if (not sep or len(parts) != 3 or not _checkout_rel_path_ok(name)
                or (os.name == 'nt' and b'\\' in raw_name)
                or any(part in {b'', b'.', b'..'} for part in components)):
            raise HubError('WORKSPACE_PREPARE_FAILED', f'检出后无法核对基线路径: {name!r}')
        mode, kind, oid = parts
        if (kind, mode) == (b'commit', b'160000'):
            continue
        path = workspace / name
        try:
            for parent in reversed(path.parents[:len(components) - 1]):
                if parent not in checked_dirs:
                    if not stat.S_ISDIR(parent.lstat().st_mode):
                        raise HubError('WORKSPACE_PREPARE_FAILED', f'检出后基线目录类型不符: {name!r}')
                    checked_dirs.add(parent)
            info = path.lstat()
            if kind == b'blob' and mode in {b'100644', b'100755'}:
                # Size is intentionally not consulted: it neither accepts nor rejects.
                valid = (stat.S_ISREG(info.st_mode)
                         and bool(info.st_mode & stat.S_IXUSR) == (mode == b'100755')
                         and _rehash_checkout_blob(workspace, name, oid, expected_commondir))
            elif (kind, mode) == (b'blob', b'120000'):
                valid = (stat.S_ISLNK(info.st_mode)
                         and os.fsencode(os.readlink(path))
                         == _read_checkout_object(repo_cwd, 'cat-file', 'blob', oid.decode('ascii')))
            else:
                valid = False
        except (OSError, UnicodeError, ValueError) as exc:
            raise HubError('WORKSPACE_PREPARE_FAILED', f'检出后无法核对基线文件: {name!r}') from exc
        if not valid:
            raise HubError('WORKSPACE_PREPARE_FAILED', f'检出后文件与基线不符: {name!r}')


def prepare_clone_workspace(clones_root, task, on_event=None):
    """Prepare a new shared git clone workspace with anchor branch, config overwrite, and dev/ino capture.

    Order matters for crash recovery: the intent journal (repo identity + baseline) is durable
    before the anchor exists, and the partial directory's dev/ino is journaled before git
    writes into it, so the startup scan can prove which leftovers this prepare created.
    """
    clones_root = Path(clones_root)
    _ws.reject_cwd_in_hub_workspaces(task['cwd'], clones_root.parent)
    cwd = Path(task['cwd']).resolve()
    if not cwd.is_dir():
        raise HubError('INVALID_WORKSPACE', '目录不存在')

    if _ws.git(cwd, 'status', '--porcelain', '--untracked-files=no').strip():
        raise HubError('DIRTY_WORKSPACE', '已跟踪文件存在未提交修改；edit_worktree 使用 HEAD 基线，不复制本地修改')

    excluded = list(filter(None, _ws.git(cwd, 'ls-files', '--others', '--exclude-standard', '-z').split('\0')))
    check_object_format(cwd)
    baseline = task.get('baseline') or _ws.git(cwd, 'rev-parse', 'HEAD').strip()
    check_baseline_exists(cwd, baseline)

    repo = _main_repo_identity(cwd)
    expected_commondir = repo['commondir']
    clones_root.mkdir(parents=True, exist_ok=True)
    target, partial = _validate_task_id(clones_root, task['id'])

    for path, label in ((target, '克隆目标目录'), (partial, '克隆临时目录')):
        if os.path.lexists(path):
            raise HubError('WORKSPACE_PREPARE_FAILED', f'{label}已存在，未核实归属前不删除: {path}')
    if os.path.lexists(_journal_path(clones_root, task['id'])):
        raise HubError('WORKSPACE_PREPARE_FAILED', '存在未处理的克隆准备日志；重启 Hub 由启动扫描回收后再重试')

    checkout_bytes = estimate_checkout_bytes(cwd, baseline)
    check_disk_space(clones_root, checkout_bytes)

    branch = 'hub/' + task['id']
    ref = 'refs/heads/' + branch
    if _ref_state(expected_commondir, ref) != 'absent':
        raise HubError('WORKSPACE_PREPARE_FAILED', f'锚分支 {branch} 已存在或无法确认不存在，拒绝复用')

    nonce = secrets.token_hex(16)
    journal = {
        'version': _JOURNAL_VERSION,
        'phase': 'intent',
        'nonce': nonce,
        'task_id': task['id'],
        'branch': branch,
        'baseline': baseline,
        'repo': repo,
        'target': str(target),
        'partial': str(partial),
        'dir_dev': None,
        'dir_ino': None,
    }
    _write_prepare_journal(clones_root, journal)
    try:
        branch_res = _pinned_main_git(
            expected_commondir, 'update-ref', '--no-deref', '--create-reflog', '-m', _anchor_message(nonce),
            ref, baseline, '0' * 40,
        )
        if branch_res.returncode != 0:
            if (branch_res.returncode > 0
                    and branch_res.stderr.startswith(('error:', 'fatal:'))
                    and _ref_state(expected_commondir, ref) == 'absent'):
                _remove_prepare_journal(clones_root, task['id'])
            raise HubError('WORKSPACE_PREPARE_FAILED', '创建锚分支失败：' + branch_res.stderr.strip()[:500])
    except Exception as exc:
        # An interrupted write can already have committed. Leave intent for the startup
        # scan, which proves ownership by reflog nonce before touching the anchor.
        if isinstance(exc, HubError) and exc.code == 'WORKSPACE_PREPARE_FAILED':
            raise
        raise HubError('WORKSPACE_PREPARE_FAILED', f'创建锚分支结果未知：{exc}') from exc

    journal = dict(journal, phase='anchor')
    try:
        _write_prepare_journal(clones_root, journal)

        os.mkdir(partial)
        partial_info = partial.lstat()
        journal = dict(journal, phase='partial', dir_dev=partial_info.st_dev, dir_ino=partial_info.st_ino)
        _write_prepare_journal(clones_root, journal)

        with tempfile.TemporaryDirectory(prefix='hub-git-template-') as empty_template:
            clone_res = _ws.run_safe_git(
                cwd,
                'clone', '--shared', '--no-checkout', '--no-tags', '--single-branch',
                '--branch', branch,
                f'--template={empty_template}',
                '--', str(cwd), str(partial),
                timeout=120,
            )
            if clone_res.returncode != 0:
                raise HubError('WORKSPACE_PREPARE_FAILED', '创建共享克隆失败：' + clone_res.stderr.strip()[:500])

        checkout_res = run_clone_git(
            partial, 'checkout', '-B', branch, baseline,
            timeout=120, verify=False, overwrite_config=False, allow_prepare_ops=True,
        )
        if checkout_res.returncode != 0:
            raise HubError('WORKSPACE_PREPARE_FAILED', '检出克隆工作区失败：' + checkout_res.stderr.strip()[:500])
        # Remove origin before verification rewrites .git/config (that rewrite drops remotes).
        remote_res = run_clone_git(
            partial, 'remote', 'remove', 'origin',
            timeout=30, verify=False, overwrite_config=False, allow_prepare_ops=True,
        )
        if remote_res.returncode != 0:
            raise HubError('WORKSPACE_PREPARE_FAILED', '移除克隆 origin 失败：' + remote_res.stderr.strip()[:500])
        verify_checkout_complete(cwd, partial, baseline, expected_commondir=expected_commondir)

        overwrite_clone_git_config(partial, expected_commondir=expected_commondir)

        os.rename(partial, target)

        actual_gitdir, actual_common, dev, ino = verify_clone_identity(
            target,
            expected_commondir=expected_commondir,
            expected_gitdir=str(target.resolve() / '.git'),
            expected_dev=journal['dir_dev'],
            expected_ino=journal['dir_ino'],
        )
        ref_snapshot = _ws.snapshot_refs(cwd)
        # The journal stays until the startup scan sees a task record owning this clone.
        return {
            'workspace': str(target),
            'baseline': baseline,
            'excluded_untracked_files': excluded,
            'workspace_gitdir': str(actual_gitdir),
            'workspace_commondir': str(actual_common),
            'workspace_branch': branch,
            'workspace_dev': dev,
            'workspace_ino': ino,
            'ref_snapshot': ref_snapshot,
            'workspace_isolation': 'clone',
        }
    except Exception as exc:
        try:
            _rollback_journal(clones_root, journal, on_event=on_event)
        except Exception:
            _log.warning('回滚克隆准备失败，保留准备日志: %s', task['id'], exc_info=True)
        if isinstance(exc, HubError) and exc.code in {
            'WORKSPACE_PREPARE_FAILED', 'WORKSPACE_OBJECTS_MISSING',
            'DIRTY_WORKSPACE', 'INVALID_WORKSPACE',
        }:
            raise
        raise HubError('WORKSPACE_PREPARE_FAILED', f'克隆工作区准备失败：{exc}') from exc
