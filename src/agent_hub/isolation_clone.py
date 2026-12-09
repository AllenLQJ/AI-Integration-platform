import logging
import os
import re
import shutil
import stat
import sys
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


def expected_alternates_bytes(expected_commondir):
    """Return the exact expected bytes for .git/objects/info/alternates."""
    objects_dir = Path(expected_commondir).resolve() / 'objects'
    rendered = objects_dir.as_posix() if os.name == 'nt' else str(objects_dir)
    return (rendered + '\n').encode('utf-8')


def _clone_git_config_template():
    """Return the clean Hub-owned .git/config template (whole overwrite, not blacklist)."""
    lines = [
        '[core]',
        '\trepositoryformatversion = 0',
        f'\tfilemode = {"false" if os.name == "nt" else "true"}',
        '\tbare = false',
        '\tlogallrefupdates = true',
    ]
    if sys.platform == 'darwin':
        lines.append('\tignorecase = true')
        lines.append('\tprecomposeunicode = true')
    elif os.name == 'nt':
        lines.append('\tsymlinks = false')
        lines.append('\tignorecase = true')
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


def overwrite_clone_git_config(workspace):
    """Atomically overwrite clone .git/config with Hub template and delete hooks/ and info/."""
    ws = Path(workspace)
    _require_real_dir(ws, '工作区目录')
    dot_git = ws / '.git'
    _require_real_dir(dot_git, '.git')

    payload = _clone_git_config_template()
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
        overwrite_clone_git_config(workspace)
    return _ws.run_safe_git(
        workspace,
        *args,
        timeout=timeout,
        check=check,
        extra_config=CLONE_EXTRA_GIT_CONFIG,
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
        overwrite_clone_git_config(workspace)
    return _ws.popen_safe_git(
        workspace,
        *args,
        extra_config=CLONE_EXTRA_GIT_CONFIG,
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


def _validate_task_id(clones_root, task_id):
    if (not isinstance(task_id, str)
            or not task_id
            or '/' in task_id
            or '\\' in task_id
            or task_id in {'.', '..'}
            or task_id.endswith('.partial')):
        raise HubError('INVALID_WORKSPACE', f'非法任务 ID，无法构造克隆目录: {task_id!r}')
    root = Path(clones_root)
    target = root / task_id
    partial = root / (task_id + '.partial')
    if target.parent != root or partial.parent != root:
        raise HubError('INVALID_WORKSPACE', f'克隆路径越界: {task_id!r}')
    return target, partial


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
            _ws.run_safe_git(cwd, 'update-ref', '-d', f'refs/heads/{branch}', baseline, timeout=30)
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

        overwrite_clone_git_config(partial)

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
        if isinstance(exc, HubError) and exc.code in {
            'WORKSPACE_PREPARE_FAILED', 'WORKSPACE_OBJECTS_MISSING',
            'DIRTY_WORKSPACE', 'INVALID_WORKSPACE',
        }:
            raise
        raise HubError('WORKSPACE_PREPARE_FAILED', f'克隆工作区准备失败：{exc}') from exc
