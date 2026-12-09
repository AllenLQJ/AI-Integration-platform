import json
import logging
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path

from . import workspaces as _ws
from .models import HubError

_log = logging.getLogger(__name__)

CLONE_EXTRA_GIT_CONFIG = (
    '-c', 'core.useReplaceRefs=false',
    '-c', 'core.commitGraph=false',
    '-c', 'core.multiPackIndex=false',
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


def cleanup_orphan_partials(clones_root):
    """Remove leftover *.partial entries under clones_root without following symlinks."""
    root = Path(clones_root)
    try:
        root_info = root.lstat()
    except FileNotFoundError:
        return []
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        return []
    removed = []
    for entry in list(root.iterdir()):
        if not entry.name.endswith('.partial'):
            continue
        try:
            if _safe_remove_path(entry):
                removed.append(entry.name)
        except OSError:
            _log.warning('清理孤儿克隆临时目录失败: %s', entry, exc_info=True)
    return removed


def _is_real_dir(path):
    try:
        info = Path(path).lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _journal_path(clones_root, task_id):
    return Path(clones_root) / _JOURNAL_DIRNAME / (task_id + '.json')


def _write_prepare_journal(clones_root, task_id, *, cwd, branch, baseline):
    """Persist which anchor branch a prepare created so a crashed prepare can be undone at startup."""
    journal_dir = Path(clones_root) / _JOURNAL_DIRNAME
    journal_dir.mkdir(exist_ok=True)
    if not _is_real_dir(journal_dir):
        raise HubError('WORKSPACE_PREPARE_FAILED', f'克隆准备日志目录不是真实目录: {journal_dir}')
    payload = json.dumps(
        {'task_id': task_id, 'cwd': str(cwd), 'branch': branch, 'baseline': baseline},
        ensure_ascii=False,
    ).encode('utf-8')
    fd, tmp_name = tempfile.mkstemp(prefix='.hub-journal-', dir=str(journal_dir))
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, _journal_path(clones_root, task_id))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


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
    if not isinstance(data, dict):
        return None
    if not all(isinstance(data.get(k), str) and data.get(k) for k in ('task_id', 'cwd', 'branch', 'baseline')):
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


def _release_orphan_anchor(task_id, journal, on_event):
    """CAS-delete an orphan anchor branch only while it still points at the recorded baseline."""
    cwd = Path(journal['cwd'])
    branch = journal['branch']
    baseline = journal['baseline']
    ref = f'refs/heads/{branch}'
    if not cwd.is_dir() or not _HEX_SHA_RE.match(baseline):
        return 'skipped'
    deleted = _ws.run_safe_git(cwd, 'update-ref', '-d', ref, baseline, timeout=30)
    if deleted.returncode == 0:
        return 'deleted'
    current = _ws.run_safe_git(cwd, 'rev-parse', '--verify', '--quiet', ref, timeout=30)
    actual = current.stdout.strip() if current.returncode == 0 else ''
    if not actual:
        return 'missing'
    _log.warning('孤儿锚分支 %s 已被移动（%s -> %s），保留不删', branch, baseline, actual)
    if on_event is not None:
        try:
            on_event(task_id, 'workspace_anchor_kept', {
                'branch': branch, 'baseline': baseline, 'actual': actual,
                'reason': 'anchor_moved', 'cwd': str(cwd),
            })
        except Exception:
            _log.warning('记录锚分支保留事件失败: %s', branch, exc_info=True)
    return 'kept'


def cleanup_orphan_clones(clones_root, records=None, on_event=None):
    """Startup scan: drop *.partial, plus clones/<id> and hub/<id> anchors that no task record owns.

    Without records only *.partial entries are touched. A clone directory or anchor branch
    referenced by any task record (workspace / workspace_branch) is never removed; anchors are
    deleted via update-ref CAS against the journaled baseline and kept if someone moved them.
    """
    root = Path(clones_root)
    removed = cleanup_orphan_partials(root)
    if records is None or not _is_real_dir(root):
        return removed
    paths, branches = _referenced_workspaces(records)
    owned_ids = set()

    journal_dir = root / _JOURNAL_DIRNAME
    if _is_real_dir(journal_dir):
        for entry in list(journal_dir.iterdir()):
            if not entry.name.endswith('.json'):
                try:
                    _safe_remove_path(entry)
                except OSError:
                    _log.warning('清理克隆准备日志临时文件失败: %s', entry, exc_info=True)
                continue
            task_id = entry.name[:-len('.json')]
            journal = _read_prepare_journal(entry)
            valid = (
                journal is not None
                and _is_valid_task_id(task_id)
                and journal['task_id'] == task_id
                and journal['branch'] == 'hub/' + task_id
            )
            target = root / task_id
            owned = valid and (
                _ws.workspace_key(target) in paths or journal['branch'] in branches
            )
            if owned:
                owned_ids.add(task_id)
            elif valid:
                try:
                    if _safe_remove_path(target):
                        removed.append(task_id)
                except OSError:
                    _log.warning('清理孤儿克隆目录失败: %s', target, exc_info=True)
                    continue
                try:
                    _release_orphan_anchor(task_id, journal, on_event)
                except Exception:
                    _log.warning('清理孤儿锚分支失败: %s', journal['branch'], exc_info=True)
                    continue
            try:
                _safe_remove_path(entry)
            except OSError:
                _log.warning('清理克隆准备日志失败: %s', entry, exc_info=True)

    for entry in list(root.iterdir()):
        name = entry.name
        if name.startswith('.') or name.endswith('.partial') or name in removed or name in owned_ids:
            continue
        if _ws.workspace_key(entry) in paths:
            continue
        try:
            if _safe_remove_path(entry):
                removed.append(name)
        except OSError:
            _log.warning('清理孤儿克隆目录失败: %s', entry, exc_info=True)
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


def verify_clone_identity(
    workspace,
    *,
    expected_commondir,
    expected_dev=None,
    expected_ino=None,
    require_dev_ino=True,
):
    """Verify clone directory identity, .git structure, forbidden files, and alternates.

    Reusable by T2/T3/T4/T6. Fails closed with WORKSPACE_GIT_TAMPERED on any mismatch.
    Returns (resolved_gitdir, resolved_commondir, st_dev, st_ino).
    """
    if not workspace:
        raise HubError('WORKSPACE_GIT_TAMPERED', '克隆工作区路径为空，已拒绝执行 git')
    if not expected_commondir:
        raise HubError('WORKSPACE_GIT_TAMPERED', '缺少主仓库 commondir 记录，已拒绝执行 git')

    ws = Path(workspace)
    ws_info = _require_real_dir(ws, '工作区目录')

    if require_dev_ino and (expected_dev is None or expected_ino is None):
        raise HubError('WORKSPACE_GIT_TAMPERED', '缺少克隆工作区 dev/ino 身份记录，已拒绝执行 git')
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

    return ws.resolve() / '.git', Path(expected_commondir).resolve(), ws_info.st_dev, ws_info.st_ino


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


def run_clone_git(
    workspace,
    *args,
    expected_commondir=None,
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
    if not allow_prepare_ops and args[0] not in CLONE_ALLOWED_HUB_COMMANDS:
        raise HubError('INVALID_WORKSPACE', f'Hub 禁止在克隆工作区执行 git {args[0]}')
    if verify:
        verify_clone_identity(
            workspace,
            expected_commondir=expected_commondir,
            expected_dev=expected_dev,
            expected_ino=expected_ino,
        )
    if overwrite_config:
        overwrite_clone_git_config(workspace, expected_commondir=expected_commondir)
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
    if verify:
        verify_clone_identity(
            workspace,
            expected_commondir=expected_commondir,
            expected_dev=expected_dev,
            expected_ino=expected_ino,
        )
    if overwrite_config:
        overwrite_clone_git_config(workspace, expected_commondir=expected_commondir)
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


def _cleanup_failed_prepare(*, cwd, partial, target=None, branch=None, baseline=None):
    """Idempotent cleanup for a failed or interrupted clone prepare."""
    if partial is not None:
        try:
            _safe_remove_path(partial)
        except OSError:
            _log.warning('清理失败的克隆临时目录失败: %s', partial, exc_info=True)
    if target is not None:
        try:
            _safe_remove_path(target)
        except OSError:
            _log.warning('清理失败的克隆目标目录失败: %s', target, exc_info=True)
    if branch and baseline:
        try:
            # Atomic CAS delete: removes anchor branch only if it still points to baseline.
            deleted = _ws.run_safe_git(cwd, 'update-ref', '-d', f'refs/heads/{branch}', baseline, timeout=30)
            if deleted.returncode != 0:
                _log.warning('锚分支 %s 未删除（可能已被移动）：%s', branch, deleted.stderr.strip()[:200])
        except Exception:
            _log.warning('清理锚分支 %s 失败', branch, exc_info=True)


def prepare_clone_workspace(clones_root, task):
    """Prepare a new shared git clone workspace with anchor branch, config overwrite, and dev/ino capture."""
    cwd = Path(task['cwd']).resolve()
    if not cwd.is_dir():
        raise HubError('INVALID_WORKSPACE', '目录不存在')

    if _ws.git(cwd, 'status', '--porcelain', '--untracked-files=no').strip():
        raise HubError('DIRTY_WORKSPACE', '已跟踪文件存在未提交修改；edit_worktree 使用 HEAD 基线，不复制本地修改')

    excluded = list(filter(None, _ws.git(cwd, 'ls-files', '--others', '--exclude-standard', '-z').split('\0')))
    check_object_format(cwd)
    baseline = task.get('baseline') or _ws.git(cwd, 'rev-parse', 'HEAD').strip()
    check_baseline_exists(cwd, baseline)

    expected_commondir = _ws.git_common_dir(cwd)
    clones_root = Path(clones_root)
    clones_root.mkdir(parents=True, exist_ok=True)
    target, partial = _validate_task_id(clones_root, task['id'])

    if target.exists() or target.is_symlink():
        raise HubError('WORKSPACE_PREPARE_FAILED', f'克隆目标目录已存在: {target}')

    checkout_bytes = estimate_checkout_bytes(cwd, baseline)
    check_disk_space(clones_root, checkout_bytes)

    branch = 'hub/' + task['id']
    anchor_created = False
    renamed = False
    try:
        branch_res = _ws.run_safe_git(cwd, 'branch', branch, baseline, timeout=30)
        if branch_res.returncode != 0:
            raise HubError('WORKSPACE_PREPARE_FAILED', '创建锚分支失败：' + branch_res.stderr.strip()[:500])
        anchor_created = True
        _write_prepare_journal(clones_root, task['id'], cwd=cwd, branch=branch, baseline=baseline)

        _safe_remove_path(partial)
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

        remote_res = run_clone_git(
            partial, 'remote', 'remove', 'origin',
            timeout=30, verify=False, overwrite_config=False, allow_prepare_ops=True,
        )
        if remote_res.returncode != 0:
            raise HubError('WORKSPACE_PREPARE_FAILED', '移除克隆 origin 失败：' + remote_res.stderr.strip()[:500])

        overwrite_clone_git_config(partial, expected_commondir=expected_commondir)

        os.rename(partial, target)
        renamed = True

        st = target.lstat()
        actual_gitdir, actual_common, dev, ino = verify_clone_identity(
            target,
            expected_commondir=expected_commondir,
            expected_dev=st.st_dev,
            expected_ino=st.st_ino,
        )
        ref_snapshot = _ws.snapshot_refs(cwd)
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
        _cleanup_failed_prepare(
            cwd=cwd,
            partial=partial,
            target=target if renamed else None,
            branch=branch if anchor_created else None,
            baseline=baseline,
        )
        if anchor_created:
            _remove_prepare_journal(clones_root, task['id'])
        if isinstance(exc, HubError) and exc.code in {
            'WORKSPACE_PREPARE_FAILED', 'WORKSPACE_OBJECTS_MISSING',
            'DIRTY_WORKSPACE', 'INVALID_WORKSPACE',
        }:
            raise
        raise HubError('WORKSPACE_PREPARE_FAILED', f'克隆工作区准备失败：{exc}') from exc
