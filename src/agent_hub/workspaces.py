import atexit
import logging
import os
import re
import stat
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from .models import DEFAULT_WORKSPACE_ISOLATION, WORKSPACE_ISOLATIONS, HubError

_log = logging.getLogger(__name__)

_POINTER_MAX_BYTES = 4096
_SAFE_GIT_CONFIG = (
    # `--no-pager` disables both `core.pager` and per-command `pager.<cmd>` overrides from
    # repo config; `core.pager=` avoids bare command names like `cat`.
    '--no-pager',
    '-c', 'core.fsmonitor=false',
    '-c', f'core.hooksPath={os.devnull}',
    '-c', f'core.attributesFile={os.devnull}',
    '-c', 'core.pager=',
    # Empty strings are git's documented disable/reset values for these three keys
    # (`credential.helper=` clears earlier helpers; setting a path would add one instead).
    '-c', 'diff.external=',
    '-c', 'core.askPass=',
    '-c', 'credential.helper=',
    # Neutralize external command hooks (SSH transport and signature verification/signing
    # helpers) without trusting PATH or relying on ambiguous empty-string semantics: bare
    # names like `false` perform a PATH lookup, while empty strings on some keys/versions
    # reset to defaults (falling back to ssh/gpg/gpgsm/ssh-keygen on PATH).
    # - POSIX: os.devnull is `/dev/null`, an absolute unexecutable device path that bypasses
    #   PATH and fails exec immediately.
    # - Git for Windows: os.devnull is the bare device name `nul` (no path separator). For
    #   command-valued keys (`core.sshCommand`, `gpg.*program`, `gpg.ssh.defaultKeyCommand`),
    #   Git for Windows may still perform PATH lookup or shell resolution on `nul`; exact
    #   Git for Windows behavior for `nul` on both command keys and file-path keys
    #   (`core.hooksPath`, `core.attributesFile`, `GIT_GRAFT_FILE`) is unverified here.
    # `log.showSignature=false` additionally avoids spawning any verifier during log/show.
    '-c', f'core.sshCommand={os.devnull}',
    '-c', f'gpg.program={os.devnull}',
    '-c', f'gpg.openpgp.program={os.devnull}',
    '-c', f'gpg.x509.program={os.devnull}',
    '-c', f'gpg.ssh.program={os.devnull}',
    '-c', f'gpg.ssh.defaultKeyCommand={os.devnull}',
    '-c', 'log.showSignature=false',
    # GIT_GRAFT_FILE points at the empty null device (safe_git_env); opening it would
    # otherwise print git's multi-line "grafts are deprecated" hint on every commit walk.
    '-c', 'advice.graftFileDeprecated=false',
)
_HUB_WORKSPACE_DIRNAMES = ('clones', 'worktrees')


def workspace_key(path):
    """Canonical identity shared by admission, quarantine and scheduling."""
    return os.path.normcase(str(Path(path).resolve()))

# Total UTF-8 budget for edit_worktree review payload (diff + untracked excerpts).
# Boundary: artifact_omitted path list / metadata is NOT counted against this budget;
# only diff text and untracked file body excerpts are. The result JSON as a whole is not capped.
MAX_ARTIFACT_BYTES = 1024 * 1024
_READ_CHUNK = 64 * 1024
_SINGLE_FILE_LIMIT = 1024 * 1024
_STDERR_LIMIT = 64 * 1024
_DIFF_READ_TIMEOUT = 30


# Line-ending settings are the only user/system git config Hub carries over. Git for
# Windows sets core.autocrlf=true system-wide by default; ignoring it made every normal
# Windows checkout (CRLF on disk, LF in the index) look dirty to Hub.
_EOL_CONFIG = {'core.autocrlf': frozenset({'true', 'false', 'input'}),
               'core.eol': frozenset({'lf', 'crlf', 'native'})}
_eol_lock = threading.Lock()
_eol_global = []


def _read_user_eol_config():
    """Effective system+global values of the allowlisted line-ending keys (global wins).

    `git config --get` only reads files; no hooks, filters or helpers run. It is run
    outside any repository so a workspace's local config is not consulted here.
    """
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
    env['GIT_TERMINAL_PROMPT'] = '0'
    values = {}
    for key, allowed in _EOL_CONFIG.items():
        for scope in ('--system', '--global'):
            try:
                result = subprocess.run(['git', 'config', scope, '--get', key], capture_output=True,
                                        encoding='utf-8', errors='replace', timeout=10,
                                        cwd=tempfile.gettempdir(), env=env)
            except (OSError, subprocess.SubprocessError):
                continue
            value = result.stdout.strip().lower() if result.returncode == 0 else ''
            if value in allowed:
                values[key] = value
    return values


def _remove_quietly(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _eol_global_config():
    """Path of a Hub-written global config holding only the user's line-ending keys.

    Global scope keeps a workspace's own local config in charge, as with plain git.
    Falls back to os.devnull when nothing is set or the file cannot be written.
    """
    with _eol_lock:
        if _eol_global:
            return _eol_global[0]
        path = os.devnull
        values = _read_user_eol_config()
        if values:
            try:
                fd, name = tempfile.mkstemp(prefix='agent-hub-git-eol-', suffix='.gitconfig')
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    handle.write('[core]\n' + ''.join(
                        f'\t{key.split(".", 1)[1]} = {value}\n' for key, value in sorted(values.items())))
                path = name
                atexit.register(_remove_quietly, name)
            except OSError:
                path = os.devnull
        _eol_global.append(path)
        return path


def safe_git_env(base_env=None, ceiling=None):
    """Build an isolated environment for Hub git invocations outside the sandbox."""
    source = os.environ if base_env is None else base_env
    env = {k: v for k, v in source.items() if not k.upper().startswith('GIT_')}
    env['GIT_CONFIG_NOSYSTEM'] = '1'
    env['GIT_CONFIG_GLOBAL'] = _eol_global_config()
    env['GIT_TERMINAL_PROMPT'] = '0'
    # Disable replace refs and grafts so an executor with write access to the shared
    # .git directory cannot forge commit ancestry (e.g. tricking is_fast_forward or
    # commit_reachable_from_branches). GIT_GRAFT_FILE points at os.devnull (/dev/null on
    # POSIX; `nul` on Windows, unverified on Git for Windows) so git reads an empty graft
    # list; _SAFE_GIT_CONFIG silences the deprecation hint.
    env['GIT_NO_REPLACE_OBJECTS'] = '1'
    env['GIT_GRAFT_FILE'] = os.devnull
    # Block partialClone/promisor lazy fetches (which can invoke `ext::` or
    # `remote.<name>.uploadpack` on missing objects) and forbid all transport protocols.
    # Hub performs no clone/fetch/push on the host; as an env var, GIT_ALLOW_PROTOCOL
    # takes precedence over repo-level `protocol.<name>.allow=always`.
    env['GIT_NO_LAZY_FETCH'] = '1'
    env['GIT_ALLOW_PROTOCOL'] = ''
    if ceiling is not None:
        env['GIT_CEILING_DIRECTORIES'] = str(ceiling)
    return env


def _git_location_args(cwd, git_dir=None, work_tree=None):
    location = ['-C', str(cwd)]
    if git_dir is not None:
        location.append(f'--git-dir={git_dir}')
    if work_tree is not None:
        location.append(f'--work-tree={work_tree}')
    return location


def _filter_disable_config(cwd, extra_config=(), git_dir=None, work_tree=None, ceiling=None):
    """Discover configured filter.<name>.* drivers safely and return -c overrides to disable them.

    Fails closed (raises HubError('INVALID_WORKSPACE', ...)) on subprocess errors, timeouts,
    or unexpected git config exit codes so the main git command never runs with unprobed
    filter drivers. Exit code 1 means no matching filter.* entries and returns ().

    Known limitation: probing and running the main git command are two separate processes,
    so a TOCTOU window remains if repository config is replaced between them.
    """
    try:
        result = subprocess.run(
            ['git', *_SAFE_GIT_CONFIG, *extra_config, *_git_location_args(cwd, git_dir, work_tree),
             'config', '--name-only', '--null', '--get-regexp', r'^filter\.'],
            capture_output=True,
            encoding='utf-8',
            errors='replace',
            timeout=10,
            env=safe_git_env(ceiling=ceiling),
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise HubError('INVALID_WORKSPACE', f'Git filter 配置探测失败：{error}') from None
    if result.returncode == 1:
        return ()
    if result.returncode != 0:
        detail = (result.stderr or '').strip()[:500] or f'exit={result.returncode}'
        raise HubError('INVALID_WORKSPACE', f'Git filter 配置探测失败：{detail}')
    if not result.stdout:
        return ()
    drivers = set()
    for entry in result.stdout.split('\0'):
        if not entry.startswith('filter.'):
            continue
        rest = entry[len('filter.'):]
        if '.' not in rest:
            continue
        driver, _ = rest.rsplit('.', 1)
        if driver:
            drivers.add(driver)
    overrides = []
    for driver in sorted(drivers):
        overrides.extend((
            '-c', f'filter.{driver}.clean=',
            '-c', f'filter.{driver}.smudge=',
            '-c', f'filter.{driver}.process=',
            '-c', f'filter.{driver}.required=false',
        ))
    return tuple(overrides)


# Subcommands that only read or write refs and the commit graph: they never convert file
# content, so no clean/smudge/process filter can run and the filter-config probe (a second
# git process, about half the cost of a call) is skipped. Anything else is probed; commands
# that can touch content under some flags (ls-files -m, cat-file --filters, worktree add,
# status, diff, checkout…) must stay out of this set.
_FILTER_FREE_COMMANDS = frozenset({
    'config', 'rev-parse', 'for-each-ref', 'merge-base', 'rev-list', 'show-ref', 'symbolic-ref', 'update-ref',
})


# Patch-capable subcommands that can invoke `diff.external` or `diff.<driver>.textconv`.
# Hub production paths currently only invoke `diff`, but any patch-capable subcommand routed
# through `safe_git_command` receives `--no-ext-diff --no-textconv` so `log -p`, `show`,
# `diff-tree`, etc. cannot execute repo-configured textconv/external diff helpers.
_PATCH_DIFF_COMMANDS = frozenset({
    'diff', 'diff-files', 'diff-index', 'diff-tree', 'log', 'show', 'whatchanged',
})


def safe_git_command(cwd, *args, extra_config=(), git_dir=None, work_tree=None, ceiling=None):
    """Construct a hardened git argv with safe -c overrides, filter disables, and diff protections."""
    normalized = list(args)
    if normalized and normalized[0] in _PATCH_DIFF_COMMANDS:
        extra = []
        if '--no-ext-diff' not in normalized:
            extra.append('--no-ext-diff')
        if '--no-textconv' not in normalized:
            extra.append('--no-textconv')
        if extra:
            normalized = [normalized[0], *extra, *normalized[1:]]
    filter_overrides = () if (normalized and normalized[0] in _FILTER_FREE_COMMANDS) else _filter_disable_config(
        cwd, extra_config=extra_config, git_dir=git_dir, work_tree=work_tree, ceiling=ceiling)
    return ['git', *_SAFE_GIT_CONFIG, *extra_config, *filter_overrides,
            *_git_location_args(cwd, git_dir, work_tree), *normalized]


def _same_path(left, right):
    return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(str(Path(right).resolve()))


def _is_under_dir(path, root):
    """Return True if path (lexically or after resolve) sits inside root."""
    root_raw = Path(os.path.normpath(str(root)))
    root_res = Path(root).resolve()
    target_raw = Path(os.path.normpath(str(path)))
    try:
        target_res = Path(path).resolve()
    except OSError:
        target_res = target_raw
    for candidate, base in (
        (target_raw, root_raw),
        (target_res, root_res),
        (target_raw, root_res),
        (target_res, root_raw),
    ):
        if candidate != base and candidate.is_relative_to(base):
            return True
    return False


def reject_cwd_in_hub_workspaces(cwd, data_dir):
    """Refuse a task cwd inside Hub-owned clones/ or worktrees/ before any git runs against it.

    Those trees are task-controlled; git there would read executor-written config outside the
    sandbox. Checked lexically, after symlink resolution, and by dev/ino of every ancestor.
    """
    if not cwd:
        raise HubError('INVALID_WORKSPACE', '任务目录为空')
    data_dir = Path(data_dir)
    roots = [data_dir / name for name in _HUB_WORKSPACE_DIRNAMES]
    message = '任务目录位于 Hub 数据目录的 clones/ 或 worktrees/ 之下，已拒绝'
    for root in roots:
        if _same_path(cwd, root) or _is_under_dir(cwd, root):
            raise HubError('INVALID_WORKSPACE', message, {'cwd': str(cwd)})
    root_ids = set()
    for root in roots:
        try:
            info = os.stat(root)
        except OSError:
            continue
        root_ids.add((info.st_dev, info.st_ino))
    if not root_ids:
        return
    try:
        current = Path(cwd).resolve()
    except OSError:
        current = Path(os.path.abspath(cwd))
    for candidate in (current, *current.parents):
        try:
            info = os.stat(candidate)
        except OSError:
            continue
        if (info.st_dev, info.st_ino) in root_ids:
            raise HubError('INVALID_WORKSPACE', message, {'cwd': str(cwd)})


def _check_workspace_backend_match(workspace, backend_name, data_dir):
    """Reject records whose workspace directory belongs to a different isolation backend."""
    if not workspace:
        return
    data_dir = Path(data_dir)
    if backend_name == 'worktree' and _is_under_dir(workspace, data_dir / 'clones'):
        raise HubError('INVALID_WORKSPACE', '工作区位于 clones 目录，与 worktree 隔离类型不匹配')


def _read_pointer_file(path, label, prefix=None):
    """Read a git pointer file (.git / commondir / gitdir) using strict git-consistent byte semantics.

    Strips only a single trailing LF or CRLF; rejects NUL bytes, non-UTF-8, multiple lines,
    missing required prefix, empty values, or any leading/trailing whitespace ambiguity.
    """
    path = Path(path)
    if path.is_symlink():
        raise HubError('WORKSPACE_GIT_TAMPERED', f'工作区 {label} 为符号链接，已拒绝执行 git')
    try:
        info = path.lstat()
    except OSError:
        raise HubError('WORKSPACE_GIT_TAMPERED', f'工作区缺少 {label}，已拒绝执行 git') from None
    if not stat.S_ISREG(info.st_mode):
        raise HubError('WORKSPACE_GIT_TAMPERED', f'工作区 {label} 不是普通文件，已拒绝执行 git')
    if info.st_size > _POINTER_MAX_BYTES:
        raise HubError('WORKSPACE_GIT_TAMPERED', f'工作区 {label} 大小异常，已拒绝执行 git')
    try:
        raw = path.read_bytes()
    except OSError:
        raise HubError('WORKSPACE_GIT_TAMPERED', f'工作区 {label} 无法读取，已拒绝执行 git') from None
    if b'\x00' in raw:
        raise HubError('WORKSPACE_GIT_TAMPERED', f'工作区 {label} 含非法空字节，已拒绝执行 git')
    if raw.endswith(b'\r\n'):
        body = raw[:-2]
    elif raw.endswith(b'\n'):
        body = raw[:-1]
    else:
        body = raw
    if b'\n' in body or b'\r' in body:
        raise HubError('WORKSPACE_GIT_TAMPERED', f'工作区 {label} 含多行或非法换行，已拒绝执行 git')
    try:
        text = body.decode('utf-8')
    except UnicodeDecodeError:
        raise HubError('WORKSPACE_GIT_TAMPERED', f'工作区 {label} 编码无效，已拒绝执行 git') from None
    if prefix is not None:
        if not text.startswith(prefix):
            raise HubError('WORKSPACE_GIT_TAMPERED', f'工作区 {label} 缺少预期前缀 {prefix!r}，已拒绝执行 git')
        value = text[len(prefix):]
    else:
        value = text
    if not value or value != value.strip():
        raise HubError('WORKSPACE_GIT_TAMPERED', f'工作区 {label} 存在首尾空白或为空，已拒绝执行 git')
    return value


def verify_worktree_git_pointers(workspace, expected_gitdir=None, expected_commondir=None):
    """Verify worktree .git -> gitdir -> commondir/gitdir pointers before running git.

    Rejects tampered pointers, symlinks, mismatched commondir, and any config.worktree
    file (which git would read when extensions.worktreeConfig=true regardless of -c).
    Returns (resolved_gitdir, resolved_commondir).
    """
    ws = Path(workspace)
    if not ws.is_dir():
        raise HubError('WORKSPACE_GIT_TAMPERED', '工作区目录不存在，已拒绝执行 git')
    ws_resolved = ws.resolve()
    dot_git = ws_resolved / '.git'
    raw_gitdir = _read_pointer_file(dot_git, '.git', prefix='gitdir: ')
    gitdir_path = Path(raw_gitdir) if Path(raw_gitdir).is_absolute() else (ws_resolved / raw_gitdir)
    if gitdir_path.is_symlink() or not gitdir_path.is_dir():
        raise HubError('WORKSPACE_GIT_TAMPERED', '工作区 gitdir 不存在或为符号链接，已拒绝执行 git')
    actual_gitdir = gitdir_path.resolve()

    if expected_gitdir is not None and not _same_path(actual_gitdir, expected_gitdir):
        raise HubError(
            'WORKSPACE_GIT_TAMPERED',
            '工作区 .git 指向非预期 gitdir，已拒绝执行 git',
            {'expected_gitdir': str(Path(expected_gitdir).resolve()),
             'actual_gitdir': str(actual_gitdir)},
        )

    if expected_commondir is not None:
        expected_common = Path(expected_commondir).resolve()
        worktrees_root = expected_common / 'worktrees'
        if not worktrees_root.is_dir() or not _same_path(actual_gitdir.parent, worktrees_root):
            raise HubError(
                'WORKSPACE_GIT_TAMPERED',
                '工作区 gitdir 不在主仓库 worktrees 目录下，已拒绝执行 git',
                {'expected_commondir': str(expected_common), 'actual_gitdir': str(actual_gitdir)},
            )
    else:
        if actual_gitdir.parent.name != 'worktrees':
            raise HubError('WORKSPACE_GIT_TAMPERED', '工作区 gitdir 不在 worktrees 目录下，已拒绝执行 git')
        expected_common = actual_gitdir.parent.parent.resolve()

    raw_common = _read_pointer_file(actual_gitdir / 'commondir', 'gitdir/commondir')
    common_path = Path(raw_common) if Path(raw_common).is_absolute() else (actual_gitdir / raw_common)
    if common_path.is_symlink() or not common_path.is_dir():
        raise HubError('WORKSPACE_GIT_TAMPERED', '工作区 commondir 无效，已拒绝执行 git')
    actual_common = common_path.resolve()
    if not _same_path(actual_common, expected_common):
        raise HubError(
            'WORKSPACE_GIT_TAMPERED',
            '工作区 commondir 与主仓库 common dir 不一致，已拒绝执行 git',
            {'expected_commondir': str(expected_common), 'actual_commondir': str(actual_common)},
        )

    raw_backref = _read_pointer_file(actual_gitdir / 'gitdir', 'gitdir/gitdir')
    backref_path = Path(raw_backref) if Path(raw_backref).is_absolute() else (actual_gitdir / raw_backref)
    if backref_path.is_symlink() or not _same_path(backref_path, dot_git):
        raise HubError('WORKSPACE_GIT_TAMPERED', '工作区 gitdir 反向指针与工作区 .git 不一致，已拒绝执行 git')

    # Git ignores `-c extensions.worktreeConfig=false` once repo config enables it.
    # Refuse any config.worktree (or unexpected config) inside the worktree gitdir so an
    # executor with write access to .git/worktrees/<name>/ cannot inject git config.
    for forbidden in ('config.worktree', 'config'):
        probe = actual_gitdir / forbidden
        if probe.exists() or probe.is_symlink():
            raise HubError(
                'WORKSPACE_GIT_TAMPERED',
                f'检测到未授权的 {forbidden}，已拒绝执行 git',
                {'forbidden_path': str(probe)},
            )

    return actual_gitdir, actual_common


def run_safe_git(cwd, *args, timeout=30, check=False, expected_gitdir=None, expected_commondir=None, extra_config=(),
                 git_dir=None, work_tree=None, ceiling=None):
    """Run git outside the sandbox with hardened config, isolated env, and optional pointer check."""
    if expected_gitdir is not None or expected_commondir is not None:
        verify_worktree_git_pointers(cwd, expected_gitdir=expected_gitdir,
                                     expected_commondir=expected_commondir)
    result = subprocess.run(
        safe_git_command(cwd, *args, extra_config=extra_config,
                         git_dir=git_dir, work_tree=work_tree, ceiling=ceiling),
        capture_output=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout,
        env=safe_git_env(ceiling=ceiling),
    )
    if check and result.returncode:
        raise HubError('INVALID_WORKSPACE', 'Git 操作失败：' + result.stderr[:500])
    return result


def popen_safe_git(cwd, *args, expected_gitdir=None, expected_commondir=None, extra_config=(),
                   git_dir=None, work_tree=None, ceiling=None, **popen_kwargs):
    """Launch a hardened git subprocess with isolated env and optional pointer check."""
    if expected_gitdir is not None or expected_commondir is not None:
        verify_worktree_git_pointers(cwd, expected_gitdir=expected_gitdir,
                                     expected_commondir=expected_commondir)
    popen_kwargs = dict(popen_kwargs)
    popen_kwargs['env'] = safe_git_env(popen_kwargs.get('env'), ceiling=ceiling)
    return subprocess.Popen(
        safe_git_command(cwd, *args, extra_config=extra_config,
                         git_dir=git_dir, work_tree=work_tree, ceiling=ceiling),
        **popen_kwargs)


def git(cwd, *args, expected_gitdir=None, expected_commondir=None):
    return run_safe_git(
        cwd, *args, timeout=30, check=True,
        expected_gitdir=expected_gitdir,
        expected_commondir=expected_commondir,
    ).stdout


_SHA_RE = re.compile(r'[0-9a-f]{40}([0-9a-f]{24})?')


def commit_reachable_from_branches(cwd, sha):
    """True when some refs/heads/* still contains sha, i.e. deleting a branch lost no commits."""
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        return False
    result = run_safe_git(cwd, 'for-each-ref', '--contains', sha, '--format=%(refname)', 'refs/heads')
    return result.returncode == 0 and bool(result.stdout.strip())


def is_fast_forward(cwd, old, new):
    """True when new descends from old (a branch moved forward without rewriting history)."""
    if not all(isinstance(v, str) and _SHA_RE.fullmatch(v) for v in (old, new)):
        return False
    return run_safe_git(cwd, 'merge-base', '--is-ancestor', old, new).returncode == 0


_BASE_REF_FORBIDDEN = re.compile(r'[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{')


def validate_base_ref(base_ref):
    """Reject base_ref values that are not plain git ref names or SHAs (raises INVALID_ARGUMENT)."""
    if (not isinstance(base_ref, str) or not base_ref or len(base_ref) > 200
            or base_ref.startswith('-') or _BASE_REF_FORBIDDEN.search(base_ref)):
        raise HubError('INVALID_ARGUMENT',
                       'base_ref 须为 1–200 字符的 git ref 名或提交 SHA，不能以 - 开头，'
                       '不能含空白、控制字符、..、@{ 或 ~^:?*[\\')
    return base_ref


def resolve_base_ref(cwd, base_ref):
    """Resolve base_ref to a full commit SHA with hardened git; INVALID_ARGUMENT when it is not a commit."""
    validate_base_ref(base_ref)
    result = run_safe_git(cwd, 'rev-parse', '--verify', '--quiet', '--end-of-options', base_ref + '^{commit}')
    sha = result.stdout.strip() if result.returncode == 0 else ''
    if not _SHA_RE.fullmatch(sha):
        raise HubError('INVALID_ARGUMENT', 'base_ref 无法解析为提交：' + base_ref,
                       {'base_ref': base_ref})
    return sha


def git_common_dir(cwd):
    """Resolve the repository's git common directory using a hardened git call."""
    base = Path(cwd).resolve()
    raw = git(base, 'rev-parse', '--git-common-dir').strip()
    path = Path(raw) if Path(raw).is_absolute() else (base / raw)
    return path.resolve()


_worktree_locks = {}
_worktree_locks_guard = threading.Lock()


@contextmanager
def worktree_admin_lock(common_dir):
    """Serialize `git worktree add/remove` on one repository within this process.

    Concurrent adds race on .git/worktrees: one add can read another's half-written
    entry (`failed to read .git/worktrees/<x>/commondir`), 2 of 240 adds at 30-way.
    Edit tasks and read-only Antigravity copies on the same repository run at once.
    """
    key = str(Path(common_dir).resolve())
    with _worktree_locks_guard:
        lock = _worktree_locks.setdefault(key, threading.Lock())
    with lock:
        yield


def snapshot_refs(cwd):
    """Snapshot refs/heads/* and refs/replace/* (including packed-refs) using a hardened git call."""
    output = git(cwd, 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads', 'refs/replace')
    refs = {}
    # Split on '\n' only: ref names may legally contain U+2028/U+2029 and other characters
    # str.splitlines() treats as line breaks, but never ASCII control characters or spaces.
    for line in output.split('\n'):
        if not line.strip():
            continue
        ref, sha = line.rsplit(' ', 1)
        refs[ref] = sha
    return refs


READONLY_STATUS_LIMIT = 500


def _in_git_worktree(cwd):
    """Return True when cwd or any ancestor contains a .git file or directory."""
    try:
        current = Path(cwd).resolve()
    except OSError:
        current = Path(os.path.abspath(cwd))
    for directory in (current, *current.parents):
        dot_git = directory / '.git'
        try:
            if dot_git.exists() or dot_git.is_symlink():
                return True
        except OSError:
            continue
    return False


def readonly_state(cwd):
    """What a read-only run must leave as it was, or None outside a git work tree.

    HEAD, branch refs and every `git status` entry with the size and mtime of its path,
    so a further write to a file that was already modified is noticed too. Ignored
    files are not covered. Inside a git work tree, git errors fail closed by returning
    {'unverified': <summary>} instead of None.
    """
    if not _in_git_worktree(cwd):
        return None
    try:
        status = git(cwd, 'status', '--porcelain=v1', '-z', '--untracked-files=normal')
        head_res = run_safe_git(cwd, 'rev-parse', '--verify', '-q', 'HEAD', timeout=30)
        if head_res.returncode not in (0, 1):
            detail = (head_res.stderr or '').strip()[:500] or f'exit={head_res.returncode}'
            return {'unverified': f'Git HEAD 读取失败：{detail}'}
        head = (head_res.stdout.strip() or None) if head_res.returncode == 0 else None
        refs = snapshot_refs(cwd)
    except (HubError, OSError, subprocess.SubprocessError) as error:
        summary = str(error).strip()[:500] or type(error).__name__
        return {'unverified': summary}
    files, tokens = {}, iter(status.split('\0'))
    truncated = False
    for token in tokens:
        if len(token) < 4:
            continue
        code, name = token[:2], token[3:]
        if code[0] in 'RC':
            next(tokens, None)  # the rename/copy source follows as its own entry
        if len(files) >= READONLY_STATUS_LIMIT:
            truncated = True
            break
        try:
            info = os.lstat(os.path.join(cwd, name))
            files[name] = (code, info.st_size, info.st_mtime_ns)
        except OSError:
            files[name] = (code, None, None)
    return {'head': head, 'refs': refs, 'files': files, 'truncated': truncated}


def readonly_changes(before, after, limit=50):
    """Differences between two readonly_state() snapshots; empty when nothing changed."""
    report = {}
    paths = sorted(p for p in before['files'].keys() | after['files'].keys()
                   if before['files'].get(p) != after['files'].get(p))
    if paths:
        report['paths'] = paths[:limit]
        if len(paths) > limit:
            report['path_count'] = len(paths)
    if before['head'] != after['head']:
        report['head'] = {'before': before['head'], 'after': after['head']}
    refs = sorted(r for r in before['refs'].keys() | after['refs'].keys()
                  if before['refs'].get(r) != after['refs'].get(r))
    if refs:
        report['refs'] = refs[:limit]
    if report and (before['truncated'] or after['truncated']):
        report['status_truncated'] = True
    return report


def compare_ref_snapshots(before, after, allowed_refs=()):
    """Return unexpected added/deleted/moved refs between two snapshots."""
    allowed = set(allowed_refs)
    changed = []
    for ref in sorted((set(before) | set(after)) - allowed):
        old = before.get(ref)
        new = after.get(ref)
        if old == new:
            continue
        if old is None:
            change = 'added'
        elif new is None:
            change = 'deleted'
        else:
            change = 'moved'
        changed.append({'ref': ref, 'change': change, 'before': old, 'after': new})
    return changed


def _utf8_len(text):
    return len(text.encode('utf-8'))


def task_isolation(task_or_name, default=DEFAULT_WORKSPACE_ISOLATION):
    """Resolve the solidified workspace isolation backend name for a task or explicit name.

    Only a task record missing workspace_isolation falls back to default.
    Explicit null, an empty string, or a non-string fails closed.
    """
    if isinstance(task_or_name, dict):
        if 'workspace_isolation' not in task_or_name:
            return default
        raw = task_or_name['workspace_isolation']
    else:
        raw = task_or_name
    if not isinstance(raw, str) or raw not in WORKSPACE_ISOLATIONS:
        raise HubError('INVALID_WORKSPACE', f'不支持的工作区隔离方式: {raw!r}')
    return raw


class IsolationBackend:
    """Base interface for pluggable workspace isolation backends."""
    name = None

    def __init__(self, data_dir, max_artifact_bytes=MAX_ARTIFACT_BYTES):
        self.data_dir = Path(data_dir)
        self.max_artifact_bytes = max_artifact_bytes
        self.on_event = None

    def _guard_cwd(self, cwd):
        reject_cwd_in_hub_workspaces(cwd, self.data_dir)

    def prepare(self, task):
        raise NotImplementedError

    def artifacts(self, task):
        raise NotImplementedError

    def verify(self, workspace, *, expected_gitdir=None, expected_commondir=None, task=None):
        raise NotImplementedError

    def check_ref_integrity(self, task):
        if task.get('mode') != 'edit_worktree':
            return None
        before = task.get('ref_snapshot')
        cwd = task.get('cwd')
        if not isinstance(before, dict) or not cwd:
            if task.get('workspace'):
                return {
                    'status': 'not_checked',
                    'reason': 'ref_snapshot_unavailable',
                    'changed': [],
                    'note': '缺少起始引用快照，已跳过引用完整性比对（仅报告、不归责、不回滚）',
                }
            return None
        branch = task.get('workspace_branch')
        if not isinstance(branch, str) or not branch:
            return {
                'status': 'not_checked',
                'reason': 'workspace_branch_unavailable',
                'changed': [],
                'note': '无法恢复工作区所属分支，已跳过引用完整性比对（仅报告、不归责、不回滚）',
            }
        self._guard_cwd(cwd)
        after = snapshot_refs(cwd)
        allowed = {branch if branch.startswith('refs/heads/') else 'refs/heads/' + branch}
        changed = compare_ref_snapshots(before, after, allowed_refs=allowed)
        if not changed:
            return {
                'status': 'unchanged',
                'changed': [],
                'merge_blocked': False,
            }
        return {
            'status': 'changed',
            'changed': changed,
            'merge_blocked': True,
            'note': (
                '其他分支在任务期间被改动，可能是任务所为，也可能是同期的正常操作如总控合并 main'
                '或其他任务建分支；合并前需人工核对，Hub 不回滚'
            ),
        }

    def cleanup(self, item):
        raise NotImplementedError

    def _bounded_diff_with(self, baseline, budget, popen_fn, git_fn):
        """Stream git diff under a byte budget; kill before any blocking stderr EOF on overflow.

        Accumulates raw stdout bytes and decodes UTF-8 once (errors=replace) so codepoints
        split across read chunks are not corrupted, and non-UTF-8 bytes stay readable.
        A module-level read deadline watchdog kills a silent stalled child even while a
        blocking stdout.read is in progress. On overflow / replace-expansion past budget /
        timeout: empty diff + name-only omitted entries (diff_budget_exceeded).
        """
        import threading
        import time as _time

        process = popen_fn('diff', baseline, '--', stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        chunks, size = [], 0
        truncated = False
        timed_out = False
        stderr_buf = bytearray()
        deadline = _time.monotonic() + _DIFF_READ_TIMEOUT
        stop_watch = threading.Event()
        kill_lock = threading.Lock()

        def _kill_child():
            with kill_lock:
                if process.poll() is None:
                    try:
                        process.kill()
                    except OSError:
                        pass

        def _watchdog():
            nonlocal timed_out, truncated
            # Wait until deadline; if still running, kill so blocking reads unblock.
            remaining = deadline - _time.monotonic()
            if remaining > 0 and stop_watch.wait(remaining):
                return
            if stop_watch.is_set():
                return
            timed_out = True
            truncated = True
            _kill_child()

        def _drain_stderr():
            try:
                while True:
                    block = process.stderr.read(8192)
                    if not block:
                        break
                    remain = _STDERR_LIMIT - len(stderr_buf)
                    if remain > 0:
                        stderr_buf.extend(block[:remain])
            except Exception:
                _log.debug('diff stderr 读取中断', exc_info=True)

        watch = threading.Thread(target=_watchdog, name='hub-diff-watchdog', daemon=True)
        stderr_thread = threading.Thread(target=_drain_stderr, name='hub-diff-stderr', daemon=True)
        watch.start()
        stderr_thread.start()
        code = 0
        try:
            while True:
                if timed_out or truncated:
                    break
                if _time.monotonic() > deadline:
                    timed_out = True
                    truncated = True
                    _kill_child()
                    break
                block = process.stdout.read(_READ_CHUNK)
                if not block:
                    break
                if size + len(block) > budget:
                    truncated = True
                    _kill_child()
                    break
                chunks.append(block)
                size += len(block)
            if truncated or timed_out:
                try:
                    while process.stdout.read(_READ_CHUNK):
                        if _time.monotonic() > deadline + 2:
                            break
                except Exception:
                    _log.debug('截断后排空 diff 输出失败', exc_info=True)
                try:
                    code = process.wait(timeout=5)
                except Exception:
                    code = process.poll() if process.poll() is not None else -1
            else:
                try:
                    code = process.wait(timeout=max(0.1, deadline - _time.monotonic()))
                except subprocess.TimeoutExpired:
                    timed_out = True
                    truncated = True
                    _kill_child()
                    try:
                        code = process.wait(timeout=5)
                    except Exception:
                        code = -1
        finally:
            stop_watch.set()
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        _log.debug('关闭 diff 输出流失败', exc_info=True)
            if process.poll() is None:
                _kill_child()
                try:
                    process.wait(timeout=5)
                except Exception:
                    _log.debug('等待 diff 进程退出失败', exc_info=True)
            stderr_thread.join(timeout=2)
            watch.join(timeout=1)

        stderr = bytes(stderr_buf).decode('utf-8', errors='replace')
        if timed_out:
            truncated = True
        if code and not truncated:
            raise HubError('INVALID_WORKSPACE', 'Git 操作失败：' + stderr[:500])
        if truncated:
            names = [line for line in git_fn('diff', '--name-only', baseline, '--').splitlines() if line]
            omitted = [{'path': name, 'reason': 'diff_budget_exceeded'} for name in names]
            return '', 0, True, omitted
        # Decode once after the full bounded byte buffer is collected.
        raw = b''.join(chunks)
        text = raw.decode('utf-8', errors='replace')
        used = _utf8_len(text)
        # Replacement chars are 3 UTF-8 bytes; if expansion exceeds the documented UTF-8
        # budget, treat as truncated rather than returning an over-budget "complete" diff.
        if used > budget:
            names = [line for line in git_fn('diff', '--name-only', baseline, '--').splitlines() if line]
            omitted = [{'path': name, 'reason': 'diff_budget_exceeded'} for name in names]
            return '', 0, True, omitted
        return text, used, False, []

    def _collect_artifacts_with(self, task, cwd, popen_fn, git_fn):
        budget = self.max_artifact_bytes
        diff, used, truncated, omitted = self._bounded_diff_with(task['baseline'], budget, popen_fn, git_fn)
        untracked = git_fn('ls-files', '--others', '--exclude-standard', '-z').split('\0')
        # Include untracked files in the review record without staging them.
        for name in filter(None, untracked):
            file = Path(cwd) / name
            if file.is_symlink():
                omitted.append({'path': name, 'reason': 'symlink'})
                truncated = True
                continue
            try:
                if not file.resolve().is_relative_to(Path(cwd).resolve()):
                    omitted.append({'path': name, 'reason': 'outside_workspace'})
                    truncated = True
                    continue
            except OSError:
                omitted.append({'path': name, 'reason': 'unreadable'})
                truncated = True
                continue
            if not file.is_file():
                continue
            try:
                size = file.stat().st_size
            except OSError:
                omitted.append({'path': name, 'reason': 'unreadable'})
                truncated = True
                continue
            if size > _SINGLE_FILE_LIMIT:
                omitted.append({'path': name, 'reason': 'file_too_large', 'size_bytes': size})
                truncated = True
                continue
            remaining = budget - used
            header = '\n--- /dev/null\n+++ ' + name + '\n'
            header_bytes = _utf8_len(header)
            if size + header_bytes > remaining:
                omitted.append({'path': name, 'reason': 'budget_exceeded', 'size_bytes': size})
                truncated = True
                continue
            # Bound the read: never file.read_bytes() the whole file after a stale stat.
            body_limit = min(remaining - header_bytes, _SINGLE_FILE_LIMIT)
            try:
                with file.open('rb') as handle:
                    raw = handle.read(body_limit + 1)
            except OSError:
                omitted.append({'path': name, 'reason': 'unreadable'})
                truncated = True
                continue
            if len(raw) > body_limit:
                omitted.append({'path': name, 'reason': 'budget_exceeded',
                                'size_bytes': max(size, len(raw))})
                truncated = True
                continue
            if b'\x00' in raw:
                omitted.append({'path': name, 'reason': 'binary', 'size_bytes': size})
                truncated = True
                continue
            try:
                body = raw.decode('utf-8')
            except UnicodeDecodeError:
                omitted.append({'path': name, 'reason': 'binary', 'size_bytes': size})
                truncated = True
                continue
            piece = header + body
            piece_bytes = _utf8_len(piece)
            if used + piece_bytes > budget:
                omitted.append({'path': name, 'reason': 'budget_exceeded', 'size_bytes': size})
                truncated = True
                continue
            diff += piece
            used += piece_bytes
        result = {'workspace': cwd, 'baseline': task['baseline'],
                  'excluded_untracked_files': task.get('excluded_untracked_files', []),
                  'changed_files': git_fn('status', '--porcelain'),
                  'diff': diff,
                  'artifact_budget_bytes': budget}
        if truncated:
            result['artifact_truncated'] = True
            result['artifact_omitted'] = omitted
            if any(item.get('reason') == 'diff_budget_exceeded' for item in omitted):
                result['diff'] = ''
        return result


def diff_stat(diff):
    """Per-file added/removed line counts for an artifact diff (git diff + untracked excerpts).

    Untracked excerpts are written by _collect_artifacts_with as
    `\n--- /dev/null\n+++ <path>\n<body>`; every body line counts as added.
    """
    text = diff if isinstance(diff, str) else ''
    files, current, body, in_header = [], None, None, False

    def close_untracked():
        if current is not None and body is not None:
            while body and body[-1] == '':
                body.pop()
            current['added'] = len(body)

    lines = text.split('\n')
    index = 0
    while index < len(lines):
        line = lines[index]
        nxt = lines[index + 1] if index + 1 < len(lines) else None
        if body is None and line.startswith('diff --git '):
            name = line.split(' b/', 1)[1] if ' b/' in line else line[len('diff --git '):]
            current = {'path': name, 'added': 0, 'removed': 0}
            files.append(current)
            in_header = True
        elif (line == '--- /dev/null' and nxt is not None and nxt.startswith('+++ ')
              and not nxt.startswith('+++ b/') and not in_header):
            close_untracked()
            current, body = {'path': nxt[4:], 'added': 0, 'removed': 0, 'untracked': True}, []
            files.append(current)
            index += 2
            continue
        elif body is not None:
            body.append(line)
        elif current is not None:
            if line.startswith('@@'):
                in_header = False
            elif not in_header and line.startswith('+'):
                current['added'] += 1
            elif not in_header and line.startswith('-'):
                current['removed'] += 1
        index += 1
    close_untracked()
    return {'files': files, 'added': sum(f['added'] for f in files),
            'removed': sum(f['removed'] for f in files), 'diff_bytes': _utf8_len(text)}


class WorktreeBackend(IsolationBackend):
    name = 'worktree'

    def __init__(self, data_dir, max_artifact_bytes=MAX_ARTIFACT_BYTES):
        super().__init__(data_dir, max_artifact_bytes=max_artifact_bytes)
        self.root = self.data_dir / 'worktrees'

    def prepare(self, task):
        self._guard_cwd(task['cwd'])
        cwd = Path(task['cwd']).resolve()
        if not cwd.is_dir():
            raise HubError('INVALID_WORKSPACE', '目录不存在')
        if task.get('workspace'):
            _check_workspace_backend_match(task['workspace'], self.name, self.data_dir)
            workspace = Path(task['workspace'])
            if not workspace.is_dir():
                raise HubError('INVALID_WORKSPACE', '原工作区已不存在')
            preserved = {
                k: task[k]
                for k in ('workspace', 'baseline', 'excluded_untracked_files',
                          'workspace_gitdir', 'workspace_commondir', 'workspace_branch',
                          'workspace_isolation')
                if k in task
            }
            preserved['workspace_isolation'] = task_isolation(preserved, default=self.name)
            if task['mode'] == 'edit_worktree':
                managed = (
                    'workspace_gitdir' in preserved
                    or 'workspace_commondir' in preserved
                    or _same_path(workspace.resolve().parent, self.root)
                )
                if managed:
                    expected_commondir = preserved.get('workspace_commondir') or str(git_common_dir(cwd))
                    actual_gitdir, actual_common = verify_worktree_git_pointers(
                        workspace,
                        expected_gitdir=preserved.get('workspace_gitdir'),
                        expected_commondir=expected_commondir,
                    )
                    preserved['workspace_gitdir'] = str(actual_gitdir)
                    preserved['workspace_commondir'] = str(actual_common)
                    ref_snapshot = snapshot_refs(cwd)
                    preserved['ref_snapshot'] = ref_snapshot
                    if not preserved.get('workspace_branch') and _same_path(workspace.resolve().parent, self.root):
                        candidate = 'hub/' + workspace.resolve().name
                        if ('refs/heads/' + candidate) in ref_snapshot:
                            preserved['workspace_branch'] = candidate
            return preserved
        if task['mode'] in {'read_only', 'text_only', 'delegate'}:
            return {'workspace': str(cwd), 'workspace_isolation': self.name}
        if git(cwd, 'status', '--porcelain', '--untracked-files=no').strip():
            raise HubError('DIRTY_WORKSPACE', '已跟踪文件存在未提交修改；edit_worktree 从 HEAD 或 base_ref 指定的提交建工作区，不复制本地修改')
        excluded = list(filter(None, git(cwd, 'ls-files', '--others', '--exclude-standard', '-z').split('\0')))
        base_ref = task.get('base_ref')
        if base_ref is None:
            baseline = git(cwd, 'rev-parse', 'HEAD').strip()
        else:
            baseline = resolve_base_ref(cwd, base_ref)
        expected_commondir = git_common_dir(cwd)
        self.root.mkdir(parents=True, exist_ok=True)
        target = self.root / task['id']
        branch = 'hub/' + task['id']
        with worktree_admin_lock(expected_commondir):
            git(cwd, 'worktree', 'add', '-b', branch, str(target), baseline)
        actual_gitdir, actual_common = verify_worktree_git_pointers(
            target, expected_commondir=expected_commondir)
        ref_snapshot = snapshot_refs(cwd)
        return {
            'workspace': str(target),
            'baseline': baseline,
            'excluded_untracked_files': excluded,
            'workspace_gitdir': str(actual_gitdir),
            'workspace_commondir': str(actual_common),
            'workspace_branch': branch,
            'ref_snapshot': ref_snapshot,
            'workspace_isolation': self.name,
        }

    def verify(self, workspace, *, expected_gitdir=None, expected_commondir=None, task=None):
        _check_workspace_backend_match(workspace, self.name, self.data_dir)
        return verify_worktree_git_pointers(
            workspace, expected_gitdir=expected_gitdir, expected_commondir=expected_commondir)

    def cleanup(self, item):
        _check_workspace_backend_match(item.get('path'), self.name, self.data_dir)
        self._guard_cwd(item.get('cwd'))
        path = Path(item['path'])
        if path.is_symlink():
            raise HubError('WORKSPACE_GIT_TAMPERED', '工作区目录为符号链接，已拒绝清理')
        if path.is_dir():
            expected_gitdir = item.get('expected_gitdir')
            expected_commondir = item.get('expected_commondir')
            if expected_commondir is None and item.get('cwd'):
                expected_commondir = str(git_common_dir(item['cwd']))
            self.verify(
                path,
                expected_gitdir=expected_gitdir,
                expected_commondir=expected_commondir,
            )
            with worktree_admin_lock(expected_commondir or git_common_dir(item['cwd'])):
                removed = run_safe_git(item['cwd'], 'worktree', 'remove', str(path), timeout=60)
            if removed.returncode:
                return '移除 worktree 失败：' + removed.stderr.strip()[:200]
        branch_name = item.get('workspace_branch') or ('hub/' + item['task_id'])
        branch = run_safe_git(item['cwd'], 'branch', '-d', branch_name, timeout=60)
        return None if not branch.returncode else '保留分支 ' + branch_name + '：' + branch.stderr.strip()[:200]

    def _bounded_diff(self, cwd, baseline, budget, expected_gitdir=None, expected_commondir=None):
        return self._bounded_diff_with(
            baseline,
            budget,
            lambda *args, **kw: popen_safe_git(
                cwd, *args, expected_gitdir=expected_gitdir,
                expected_commondir=expected_commondir, **kw),
            lambda *args: git(
                cwd, *args, expected_gitdir=expected_gitdir,
                expected_commondir=expected_commondir),
        )

    def artifacts(self, task):
        if task['mode'] != 'edit_worktree':
            return {}
        cwd = task['workspace']
        _check_workspace_backend_match(cwd, self.name, self.data_dir)
        expected_gitdir = task.get('workspace_gitdir')
        expected_commondir = task.get('workspace_commondir')
        if expected_commondir is None and task.get('cwd'):
            self._guard_cwd(task['cwd'])
            expected_commondir = str(git_common_dir(task['cwd']))
        actual_gitdir, actual_common = verify_worktree_git_pointers(
            cwd, expected_gitdir=expected_gitdir, expected_commondir=expected_commondir)
        expected_gitdir = str(actual_gitdir)
        expected_commondir = str(actual_common)
        return self._collect_artifacts_with(
            task,
            cwd,
            lambda *args, **kw: popen_safe_git(
                cwd, *args, expected_gitdir=expected_gitdir,
                expected_commondir=expected_commondir, **kw),
            lambda *args: git(
                cwd, *args, expected_gitdir=expected_gitdir,
                expected_commondir=expected_commondir),
        )


ISOLATION_BACKENDS = {
    'worktree': WorktreeBackend,
}


class Workspaces:
    """Facade dispatching workspace lifecycle operations by task.workspace_isolation."""

    def __init__(self, data_dir, max_artifact_bytes=MAX_ARTIFACT_BYTES, backends=None, on_event=None):
        self.data_dir = Path(data_dir)
        self.root = self.data_dir / 'worktrees'
        self.max_artifact_bytes = max_artifact_bytes
        registry = ISOLATION_BACKENDS if backends is None else backends
        self._backends = {
            name: cls(self.data_dir, max_artifact_bytes=max_artifact_bytes)
            for name, cls in registry.items()
        }
        for backend in self._backends.values():
            backend.on_event = on_event

    def backend_for(self, task_or_name):
        name = task_isolation(task_or_name)
        if isinstance(task_or_name, dict):
            ws_path = task_or_name.get('workspace') or task_or_name.get('path')
            _check_workspace_backend_match(ws_path, name, self.data_dir)
        backend = self._backends.get(name)
        if backend is None:
            if name == 'container':
                raise HubError('ISOLATION_NOT_IMPLEMENTED', 'container 工作区隔离后端尚未实现')
            raise HubError('INVALID_WORKSPACE', f'未注册的工作区隔离后端: {name}')
        return backend

    def planned_workspace(self, task, isolation=None):
        """Return the concrete workspace path used for scheduling occupancy and quarantine checks."""
        if task.get('workspace'):
            return task['workspace']
        if task.get('mode') != 'edit_worktree':
            return task['cwd']
        backend = self.backend_for(isolation if isolation is not None else task)
        return str(backend.root / task['id'])

    def cleanup_orphan_partials(self, records=None, on_event=None):
        """Startup scan: let each backend remove its own interrupted partial state."""
        removed = []
        for backend in self._backends.values():
            hook = getattr(backend, 'cleanup_orphan_partials', None)
            if callable(hook):
                removed.extend(hook(records=records, on_event=on_event))
        return removed

    def prepare(self, task):
        return self.backend_for(task).prepare(task)

    def _bounded_diff(self, cwd, baseline, budget, expected_gitdir=None, expected_commondir=None):
        return self.backend_for(DEFAULT_WORKSPACE_ISOLATION)._bounded_diff(
            cwd, baseline, budget,
            expected_gitdir=expected_gitdir,
            expected_commondir=expected_commondir,
        )

    def verify(self, task, workspace=None, *, expected_gitdir=None, expected_commondir=None):
        target = workspace if workspace is not None else (task.get('workspace') if isinstance(task, dict) else None)
        exp_gitdir = expected_gitdir if expected_gitdir is not None else (task.get('workspace_gitdir') if isinstance(task, dict) else None)
        exp_common = expected_commondir if expected_commondir is not None else (task.get('workspace_commondir') if isinstance(task, dict) else None)
        return self.backend_for(task).verify(
            target,
            expected_gitdir=exp_gitdir,
            expected_commondir=exp_common,
            task=task if isinstance(task, dict) else None,
        )

    def check_ref_integrity(self, task):
        return self.backend_for(task).check_ref_integrity(task)

    def artifacts(self, task):
        return self.backend_for(task).artifacts(task)

    def cleanup(self, item):
        return self.backend_for(item).cleanup(item)
