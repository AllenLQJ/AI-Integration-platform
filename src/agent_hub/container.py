"""Optional container isolation backend for CLI executors (default off).

Wraps CLI adapter invocations in ``docker run`` with least-privilege mounts,
hardened container flags, credential-stripped environment forwarding (reusing
``processes.environment()``), fail-closed preflight checks, and explicit
``docker kill`` / ``docker rm -f`` cleanup on cancel or timeout.
"""

import json
import math
import os
import re
import secrets
import shutil
import stat
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .models import HubError
from .processes import environment as process_environment

SUPPORTED_RUNTIMES = frozenset({'docker'})
SUPPORTED_NETWORKS = frozenset({'none', 'bridge'})

DEFAULT_RUNTIME = 'docker'
DEFAULT_NETWORK = 'none'
DEFAULT_MEMORY = '4g'
DEFAULT_CPUS = 2
DEFAULT_PIDS_LIMIT = 256
DEFAULT_PREFLIGHT_TIMEOUT = 10.0
DEFAULT_PREFLIGHT_CACHE_TTL = 30.0
DEFAULT_CLEANUP_RETRIES = 3
DEFAULT_CLEANUP_RETRY_DELAY = 0.2

CONTAINER_LABEL_MANAGED_KEY = 'agent-hub.managed'
CONTAINER_LABEL_MANAGED_VALUE = 'true'
CONTAINER_LABEL_TASK_ID_KEY = 'agent-hub.task-id'
CONTAINER_LABEL_INSTANCE_KEY = 'agent-hub.instance'

_COMMON_DIR_RO_SUBPATHS = ('hooks', 'config', 'info', 'worktrees')
_DOCKER_CLIENT_ENV_KEYS = (
    'DOCKER_HOST',
    'DOCKER_CONTEXT',
    'DOCKER_CONFIG',
    'DOCKER_CERT_PATH',
    'DOCKER_TLS_VERIFY',
    'DOCKER_API_VERSION',
    'XDG_RUNTIME_DIR',
    'USER',
    'LOGNAME',
)
_HARDLINK_SCAN_LIMIT = 1000

_CONTAINER_ALLOWED_KEYS = frozenset({
    'kind',
    'runtime',
    'image',
    'network',
    'memory',
    'cpus',
    'pids_limit',
    'extra_ro_mounts',
})
_HOST_ALLOWED_KEYS = frozenset({'kind'})

_MEMORY_RE = re.compile(r'^[1-9][0-9]*[bkmgBKMG]?$')
_PRIVATE_PREFIX_ROOTS = ('/tmp', '/var', '/etc')

# Testable mount denylist:
# - Exact-only root / system paths that must never be mounted.
DENIED_EXACT_PATHS = frozenset({'/'})

# - System paths whose subtrees (and ancestors) must never be exposed to containers.
DENIED_SYSTEM_SUBPATHS = (
    '/etc/shadow',
    '/etc/gshadow',
    '/etc/sudoers',
    '/etc/sudoers.d',
    '/var/run/docker.sock',
    '/run/docker.sock',
    '/proc',
    '/sys',
    '/dev',
)

# - Home-relative credential/secret/Hub-state paths whose subtrees (and ancestors,
#   including the home directory itself and ~/.config) must never be mounted.
DENIED_HOME_SUBPATHS = (
    '.ssh',
    '.aws',
    '.gnupg',
    '.config/gh',
    '.config/gcloud',
    '.kube',
    '.docker',
    '.netrc',
    '.npmrc',
    '.pypirc',
    '.git-credentials',
    '.agent-hub',
    'Library/Keychains',
)

_preflight_lock = threading.Lock()
_preflight_cache = {}  # (runtime_bin, image) -> (ok: bool, detail: str, timestamp: float)


def clear_preflight_cache():
    """Clear cached container runtime preflight results (intended for tests)."""
    with _preflight_lock:
        _preflight_cache.clear()


@dataclass(frozen=True)
class ContainerConfig:
    runtime: str
    image: str
    network: str = DEFAULT_NETWORK
    memory: str = DEFAULT_MEMORY
    cpus: float = DEFAULT_CPUS
    pids_limit: int = DEFAULT_PIDS_LIMIT
    extra_ro_mounts: tuple[str, ...] = ()


def _private_alias(norm_path):
    """Return the macOS /private-prefixed or stripped alias for /tmp, /var, /etc."""
    for root in _PRIVATE_PREFIX_ROOTS:
        if norm_path == root or norm_path.startswith(root + '/'):
            return '/private' + norm_path
        priv_root = '/private' + root
        if norm_path == priv_root or norm_path.startswith(priv_root + '/'):
            return norm_path[len('/private'):]
    return None


def _path_forms(path):
    """Return deduplicated realpath and /private-alias forms for comparison."""
    real = os.path.realpath(path)
    forms = [real]
    alias = _private_alias(real)
    if alias and alias not in forms:
        forms.append(alias)
    return forms


def _is_same_or_under(path, base):
    if base == '/':
        return path.startswith('/')
    return path == base or path.startswith(base + '/')


def _norm_casefold(path):
    """Casefold a canonical path for case-insensitive filesystem comparison."""
    norm = os.path.normpath(path)
    if norm != '/' and norm.endswith('/'):
        norm = norm.rstrip('/')
    return norm.casefold()


def _safe_stat(path):
    try:
        return os.stat(path)
    except OSError:
        return None


def _stat_id(st):
    return (st.st_dev, st.st_ino)


def _ancestor_stat_ids(path):
    """Return {(st_dev, st_ino)} for *path* and all its existing ancestors."""
    ids = set()
    cur = os.path.realpath(path)
    while True:
        st = _safe_stat(cur)
        if st is not None:
            ids.add(_stat_id(st))
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        cur = parent
    return ids


def _matches_denied_hardlink(cand_id, home_dir=None):
    """Check whether a regular file with nlink > 1 shares an inode with a denied secret file."""
    home = str(Path.home() if home_dir is None else home_dir)
    roots = [os.path.join(home, rel) for rel in DENIED_HOME_SUBPATHS]
    roots.extend(p for p in DENIED_SYSTEM_SUBPATHS if p not in {'/proc', '/sys', '/dev'})
    checked = 0
    for target in roots:
        st = _safe_stat(target)
        if st is None:
            continue
        if _stat_id(st) == cand_id:
            return target
        if stat.S_ISDIR(st.st_mode):
            for dirpath, _, filenames in os.walk(target, followlinks=False):
                for fname in filenames:
                    checked += 1
                    if checked > _HARDLINK_SCAN_LIMIT:
                        return None
                    fpath = os.path.join(dirpath, fname)
                    fst = _safe_stat(fpath)
                    if fst is not None and _stat_id(fst) == cand_id:
                        return fpath
    return None


def _validate_mount_path_syntax(path, label, error_code='INVALID_CONFIG'):
    if not isinstance(path, str) or not path:
        raise HubError(error_code, f'{label} 必须为非空绝对路径字符串')
    if any(ch in path for ch in ('\x00', '\n', '\r', ',')):
        raise HubError(error_code, f'{label} 包含非法字符（控制字符或逗号）: {path!r}')
    if not os.path.isabs(path) or not path.startswith('/'):
        raise HubError(error_code, f'{label} 必须为绝对路径（不支持相对路径或 ~ 简写）: {path!r}')
    return path


def _denied_targets(home_dir=None):
    """Return (exact_only_targets, subtree_targets) with realpath + /private aliases."""
    home = str(Path.home() if home_dir is None else home_dir)
    exact = set(DENIED_EXACT_PATHS)
    subtrees = set()

    for form in _path_forms(home):
        exact.add(form)

    for sys_path in DENIED_SYSTEM_SUBPATHS:
        for form in _path_forms(sys_path):
            subtrees.add(form)

    for rel in DENIED_HOME_SUBPATHS:
        raw = os.path.join(home, rel)
        for form in _path_forms(raw):
            subtrees.add(form)

    return exact, subtrees


def validate_extra_ro_mount(path, *, home_dir=None, label='isolation.extra_ro_mounts'):
    """Validate and canonicalize an extra read-only mount path against the denylist.

    Rejects:
      - non-absolute paths (including ``~`` shorthand) or control chars / commas;
      - ``/`` and the home directory itself;
      - any path inside or equal to a denied credential/system path (after
        ``os.path.realpath``, ``casefold()``, macOS ``/private`` normalization,
        and ``os.stat`` ``(st_dev, st_ino)`` identity verification);
      - any ancestor of a denied credential/system path (e.g. ``~/.config`` or
        ``/var/run``) that would expose denied subdirectories inside the container;
      - hard links pointing to denied credential files.
    """
    raw = _validate_mount_path_syntax(path, label, error_code='INVALID_CONFIG')
    candidate_forms = _path_forms(raw)
    exact_denied, subtree_denied = _denied_targets(home_dir=home_dir)

    exact_denied_cf = {_norm_casefold(p): p for p in exact_denied}
    subtree_denied_cf = [(_norm_casefold(p), p) for p in subtree_denied]

    for cand in candidate_forms:
        cand_cf = _norm_casefold(cand)
        if cand_cf in exact_denied_cf:
            raise HubError('INVALID_CONFIG', f'{label} 拒绝挂载敏感根/家目录路径: {raw} (realpath={candidate_forms[0]})')
        for denied_cf, denied in subtree_denied_cf:
            if _is_same_or_under(cand_cf, denied_cf):
                raise HubError(
                    'INVALID_CONFIG',
                    f'{label} 拒绝挂载敏感凭据/系统路径: {raw} (realpath={candidate_forms[0]}, 命中拒绝项={denied})',
                )
            if _is_same_or_under(denied_cf, cand_cf):
                raise HubError(
                    'INVALID_CONFIG',
                    f'{label} 拒绝挂载包含敏感路径的父目录: {raw} (realpath={candidate_forms[0]}, 包含={denied})',
                )

    # Filesystem identity check via (st_dev, st_ino) to defeat case-insensitive
    # aliases, firmlinks, and hard links on existing paths.
    cand_stat = _safe_stat(candidate_forms[0])
    if cand_stat is not None:
        cand_id = _stat_id(cand_stat)
        for denied in exact_denied:
            dst = _safe_stat(denied)
            if dst is not None and _stat_id(dst) == cand_id:
                raise HubError(
                    'INVALID_CONFIG',
                    f'{label} 拒绝挂载敏感根/家目录路径（文件系统身份匹配）: {raw} (realpath={candidate_forms[0]})',
                )
        cand_ancestors = _ancestor_stat_ids(candidate_forms[0])
        for denied in subtree_denied:
            dst = _safe_stat(denied)
            if dst is None:
                continue
            denied_id = _stat_id(dst)
            if denied_id in cand_ancestors:
                raise HubError(
                    'INVALID_CONFIG',
                    f'{label} 拒绝挂载敏感凭据/系统路径（文件系统身份匹配）: {raw} (realpath={candidate_forms[0]}, 命中拒绝项={denied})',
                )
            if cand_id in _ancestor_stat_ids(denied):
                raise HubError(
                    'INVALID_CONFIG',
                    f'{label} 拒绝挂载包含敏感路径的父目录（文件系统身份匹配）: {raw} (realpath={candidate_forms[0]}, 包含={denied})',
                )
        if stat.S_ISREG(cand_stat.st_mode) and cand_stat.st_nlink > 1:
            matched_file = _matches_denied_hardlink(cand_id, home_dir=home_dir)
            if matched_file is not None:
                raise HubError(
                    'INVALID_CONFIG',
                    f'{label} 拒绝挂载指向敏感凭据文件的硬链接: {raw} (命中={matched_file})',
                )

    return candidate_forms[0]


def parse_container_isolation(raw, *, name='agent', home_dir=None):
    """Validate an agent's dict ``isolation`` section.

    Returns ``None`` for ``{"kind": "host"}`` and a :class:`ContainerConfig`
    for ``{"kind": "container", ...}``. Fails closed on any unknown key or
    invalid value with ``HubError('INVALID_CONFIG', ...)``.
    """
    if not isinstance(raw, dict):
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation 必须为对象或 worktree')
    kind = raw.get('kind')
    if kind == 'host':
        extra = set(raw) - _HOST_ALLOWED_KEYS
        if extra:
            raise HubError(
                'INVALID_CONFIG',
                f'agents.{name}.isolation kind=host 不支持额外字段: {", ".join(sorted(extra))}',
            )
        return None
    if kind != 'container':
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation.kind 必须为 host 或 container')

    extra = set(raw) - _CONTAINER_ALLOWED_KEYS
    if extra:
        raise HubError(
            'INVALID_CONFIG',
            f'agents.{name}.isolation 包含不支持的字段: {", ".join(sorted(extra))}',
        )

    runtime = raw.get('runtime', DEFAULT_RUNTIME)
    if not isinstance(runtime, str) or runtime not in SUPPORTED_RUNTIMES:
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation.runtime 必须为 docker')

    image = raw.get('image')
    if (
        not isinstance(image, str)
        or not image
        or image != image.strip()
        or image.startswith('-')
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in image)
    ):
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation.image 必须为非空且不含空白/控制字符/前导连字符的镜像名')

    network = raw.get('network', DEFAULT_NETWORK)
    if not isinstance(network, str) or network not in SUPPORTED_NETWORKS:
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation.network 必须为 none 或 bridge')

    memory = raw.get('memory', DEFAULT_MEMORY)
    if not isinstance(memory, str) or not _MEMORY_RE.fullmatch(memory):
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation.memory 格式无效（示例："4g"、"512m"）')

    cpus = raw.get('cpus', DEFAULT_CPUS)
    if isinstance(cpus, bool) or not isinstance(cpus, (int, float)) or not math.isfinite(cpus) or not (0 < cpus <= 128):
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation.cpus 必须为 (0, 128] 范围内的数值')

    pids_limit = raw.get('pids_limit', DEFAULT_PIDS_LIMIT)
    if type(pids_limit) is not int or not (16 <= pids_limit <= 65536):
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation.pids_limit 必须为 16–65536 的整数')

    raw_mounts = raw.get('extra_ro_mounts', [])
    if not isinstance(raw_mounts, list):
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation.extra_ro_mounts 必须为绝对路径字符串列表')
    validated_mounts = []
    seen_mounts = set()
    for item in raw_mounts:
        canonical = validate_extra_ro_mount(
            item,
            home_dir=home_dir,
            label=f'agents.{name}.isolation.extra_ro_mounts',
        )
        if canonical not in seen_mounts:
            seen_mounts.add(canonical)
            validated_mounts.append(canonical)

    return ContainerConfig(
        runtime=runtime,
        image=image,
        network=network,
        memory=memory,
        cpus=cpus,
        pids_limit=pids_limit,
        extra_ro_mounts=tuple(validated_mounts),
    )


def resolve_runtime_bin(runtime=DEFAULT_RUNTIME, *, search_path=None):
    """Locate the container runtime CLI on PATH (returns absolute path or None)."""
    if runtime not in SUPPORTED_RUNTIMES:
        return None
    return shutil.which(runtime, path=search_path) if search_path is not None else shutil.which(runtime)


def check_container_runtime(
    config,
    *,
    timeout=DEFAULT_PREFLIGHT_TIMEOUT,
    cache_ttl=DEFAULT_PREFLIGHT_CACHE_TTL,
    use_cache=True,
    search_path=None,
):
    """Verify container runtime CLI, daemon availability, and image existence.

    Fails closed with ``HubError('CONTAINER_UNAVAILABLE', ...)`` if the CLI is
    missing, ``docker info`` fails/times out, or ``docker image inspect`` fails.
    """
    runtime_bin = resolve_runtime_bin(config.runtime, search_path=search_path)
    if not runtime_bin:
        raise HubError(
            'CONTAINER_UNAVAILABLE',
            f'容器运行时不可用：未在 PATH 中找到 {config.runtime} 可执行文件',
            {'runtime': config.runtime, 'image': config.image},
        )

    cache_key = (os.path.realpath(runtime_bin), config.image)
    now = time.monotonic()
    if use_cache and cache_ttl > 0:
        with _preflight_lock:
            cached = _preflight_cache.get(cache_key)
        if cached is not None and (now - cached[2]) < cache_ttl:
            ok, detail, _ = cached
            if ok:
                return runtime_bin
            raise HubError(
                'CONTAINER_UNAVAILABLE',
                detail,
                {'runtime': config.runtime, 'runtime_bin': runtime_bin, 'image': config.image, 'cached': True},
            )

    def _fail(message):
        if use_cache and cache_ttl > 0:
            with _preflight_lock:
                _preflight_cache[cache_key] = (False, message, time.monotonic())
        raise HubError(
            'CONTAINER_UNAVAILABLE',
            message,
            {'runtime': config.runtime, 'runtime_bin': runtime_bin, 'image': config.image},
        )

    try:
        info = subprocess.run(
            [runtime_bin, 'info'],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _fail(f'容器运行时不可用：{config.runtime} info 超时（>{timeout}s）')
    except OSError as error:
        _fail(f'容器运行时不可用：无法执行 {config.runtime} info（{error}）')
    if info.returncode != 0:
        detail = (info.stderr or info.stdout or '').strip()[:300]
        _fail(f'容器运行时不可用：{config.runtime} info 返回 {info.returncode}' + (f'（{detail}）' if detail else ''))

    try:
        inspect = subprocess.run(
            [runtime_bin, 'image', 'inspect', config.image],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _fail(f'容器镜像预检超时：{config.runtime} image inspect {config.image} 超时（>{timeout}s）')
    except OSError as error:
        _fail(f'容器镜像预检失败：无法执行 {config.runtime} image inspect（{error}）')
    if inspect.returncode != 0:
        detail = (inspect.stderr or inspect.stdout or '').strip()[:300]
        _fail(f'容器镜像不存在或不可访问：{config.image}' + (f'（{detail}）' if detail else ''))

    if use_cache and cache_ttl > 0:
        with _preflight_lock:
            _preflight_cache[cache_key] = (True, '', time.monotonic())
    return runtime_bin


def diagnose_container(config, *, timeout=DEFAULT_PREFLIGHT_TIMEOUT, cache_ttl=DEFAULT_PREFLIGHT_CACHE_TTL):
    """Return container diagnostics without running any container."""
    info = {
        'runtime': config.runtime,
        'image': config.image,
        'network': config.network,
        'memory': config.memory,
        'cpus': config.cpus,
        'pids_limit': config.pids_limit,
        'extra_ro_mounts': list(config.extra_ro_mounts),
    }
    try:
        runtime_bin = check_container_runtime(config, timeout=timeout, cache_ttl=cache_ttl)
    except HubError as error:
        info.update(available=False, error_code=error.code, reason=str(error))
        return info
    info.update(available=True, runtime_bin=runtime_bin)
    return info


def make_container_name(task_id=None):
    """Build a Docker-valid container name containing the task ID and a short nonce."""
    raw = str(task_id or 'task')
    safe_id = re.sub(r'[^a-zA-Z0-9_.-]+', '-', raw).strip('.-')[:40] or 'task'
    nonce = secrets.token_hex(4)
    return f'agent-hub-{safe_id}-{nonce}'


def make_container_labels(task_id, container_name):
    """Build deterministic container identity labels for stop/cleanup verification."""
    return {
        CONTAINER_LABEL_MANAGED_KEY: CONTAINER_LABEL_MANAGED_VALUE,
        CONTAINER_LABEL_TASK_ID_KEY: str(task_id or 'task'),
        CONTAINER_LABEL_INSTANCE_KEY: str(container_name),
    }


def _mount_spec(path, *, readonly):
    spec = f'type=bind,source={path},target={path}'
    if readonly:
        spec += ',readonly'
    return spec


def _verified_git_dirs(ws_real, task, *, mode):
    """Return ``(commondir_real, gitdir_real)`` solely from Hub-verified task metadata.

    Never reads workspace ``.git`` or ``commondir`` pointers. Fails closed with
    ``CONTAINER_UNAVAILABLE`` when verified metadata is required or incomplete.
    """
    gitdir_raw = task.get('workspace_gitdir')
    commondir_raw = task.get('workspace_commondir')
    has_gitdir = isinstance(gitdir_raw, str) and bool(gitdir_raw.strip())
    has_commondir = isinstance(commondir_raw, str) and bool(commondir_raw.strip())

    if mode == 'edit_worktree':
        if not (has_gitdir and has_commondir):
            raise HubError(
                'CONTAINER_UNAVAILABLE',
                'edit_worktree 容器模式缺少宿主侧已验证的 workspace_gitdir/workspace_commondir，拒绝启动',
            )
    else:
        if has_gitdir != has_commondir:
            raise HubError(
                'CONTAINER_UNAVAILABLE',
                '缺少完整的宿主侧已验证 Git 元数据（workspace_gitdir/workspace_commondir），拒绝启动',
            )
        if not has_gitdir:
            dot_git = os.path.join(ws_real, '.git')
            if os.path.lexists(dot_git):
                if os.path.islink(dot_git) or not os.path.isdir(dot_git):
                    raise HubError(
                        'CONTAINER_UNAVAILABLE',
                        '工作区包含 .git 指针或符号链接但缺少宿主侧已验证的 workspace_gitdir/workspace_commondir，拒绝挂载未验证外部路径',
                    )
                if os.path.lexists(os.path.join(dot_git, 'commondir')):
                    raise HubError(
                        'CONTAINER_UNAVAILABLE',
                        '工作区 .git 包含 commondir 指针但缺少宿主侧已验证的 workspace_gitdir/workspace_commondir，拒绝挂载未验证外部路径',
                    )
            return None, None

    _validate_mount_path_syntax(gitdir_raw, 'task.workspace_gitdir', error_code='CONTAINER_UNAVAILABLE')
    _validate_mount_path_syntax(commondir_raw, 'task.workspace_commondir', error_code='CONTAINER_UNAVAILABLE')
    gitdir_real = os.path.realpath(gitdir_raw)
    commondir_real = os.path.realpath(commondir_raw)
    _validate_mount_path_syntax(gitdir_real, 'task.workspace_gitdir', error_code='CONTAINER_UNAVAILABLE')
    _validate_mount_path_syntax(commondir_real, 'task.workspace_commondir', error_code='CONTAINER_UNAVAILABLE')
    if not os.path.isdir(gitdir_real) or not os.path.isdir(commondir_real):
        raise HubError(
            'CONTAINER_UNAVAILABLE',
            '宿主侧已验证的 workspace_gitdir/workspace_commondir 目录不存在，拒绝启动',
        )
    return commondir_real, gitdir_real


def _collect_mounts(config, task):
    """Compute minimal bind mounts as ``[(canonical_path, readonly), ...]``."""
    workspace_raw = task.get('workspace')
    _validate_mount_path_syntax(workspace_raw, 'task.workspace', error_code='INVALID_WORKSPACE')
    ws_real = os.path.realpath(workspace_raw)
    _validate_mount_path_syntax(ws_real, 'task.workspace', error_code='INVALID_WORKSPACE')

    mode = task.get('mode')
    workspace_ro = mode != 'edit_worktree'

    mounts = []
    seen = set()

    def add_mount(path, readonly):
        if path in seen:
            return
        seen.add(path)
        mounts.append((path, readonly))

    add_mount(ws_real, workspace_ro)

    commondir_real, gitdir_real = _verified_git_dirs(ws_real, task, mode=mode)
    if commondir_real and gitdir_real:
        if not workspace_ro:
            # edit_worktree: mount common dir rw, overlay protected subpaths ro,
            # then re-mount this task's own worktree gitdir rw (nested mounts).
            if not _is_same_or_under(commondir_real, ws_real):
                add_mount(commondir_real, False)
            for sub in _COMMON_DIR_RO_SUBPATHS:
                sub_path = os.path.join(commondir_real, sub)
                if not os.path.lexists(sub_path):
                    continue
                if os.path.islink(sub_path):
                    sub_real = os.path.realpath(sub_path)
                    if not os.path.exists(sub_path) or not _is_same_or_under(sub_real, commondir_real):
                        raise HubError(
                            'CONTAINER_UNAVAILABLE',
                            f'Git common dir 子路径 {sub} 为无效或越界符号链接，拒绝启动',
                        )
                    add_mount(sub_real, True)
                else:
                    add_mount(sub_path, True)
            if gitdir_real != commondir_real and not _is_same_or_under(gitdir_real, ws_real):
                add_mount(gitdir_real, False)
        else:
            if not _is_same_or_under(commondir_real, ws_real):
                add_mount(commondir_real, True)
            if gitdir_real != commondir_real and not _is_same_or_under(gitdir_real, ws_real):
                add_mount(gitdir_real, True)

    for extra_path in config.extra_ro_mounts:
        canonical = validate_extra_ro_mount(extra_path, label='isolation.extra_ro_mounts')
        add_mount(canonical, True)

    return ws_real, mounts


def build_docker_command(
    config,
    inner_argv,
    task,
    env,
    *,
    runtime_bin,
    container_name,
    explicit_env_keys=(),
):
    """Build ``(docker_argv, docker_env)`` for executing *inner_argv* in a container.

    Environment variables are forwarded by name only (``-e KEY``) so secret values
    never appear in the ``docker`` command line / process table and are never
    written to ``--env-file`` on disk. The filtered values are injected solely
    via the returned *docker_env* mapping for the ``docker`` subprocess.
    """
    ws_real, mounts = _collect_mounts(config, task)
    cpus_str = str(int(config.cpus)) if float(config.cpus).is_integer() else str(config.cpus)
    labels = make_container_labels(task.get('id'), container_name)

    argv = [
        runtime_bin,
        'run',
        '--rm',
        '--name', container_name,
        '--read-only',
        '--tmpfs', '/tmp:rw,nosuid,nodev',
        '--cap-drop', 'ALL',
        '--security-opt', 'no-new-privileges',
        '--pids-limit', str(config.pids_limit),
        '--memory', str(config.memory),
        '--cpus', cpus_str,
        '--network', config.network,
    ]
    for label_key in sorted(labels):
        argv += ['--label', f'{label_key}={labels[label_key]}']
    if hasattr(os, 'getuid') and hasattr(os, 'getgid'):
        argv += ['--user', f'{os.getuid()}:{os.getgid()}']
    argv += ['-w', ws_real]

    for path, readonly in mounts:
        argv += ['--mount', _mount_spec(path, readonly=readonly)]

    explicit_set = set(explicit_env_keys or ())
    container_env = {}
    for key, value in (env or {}).items():
        # Preserve the container image's PATH unless explicitly overridden by adapter config.
        if key == 'PATH' and 'PATH' not in explicit_set:
            continue
        # Host temp dirs (e.g. macOS /var/folders/...) do not exist inside the container.
        if key in {'TMPDIR', 'TEMP', 'TMP'} and key not in explicit_set:
            continue
        container_env[key] = str(value)
    container_env.setdefault('TMPDIR', '/tmp')

    # Pass -e KEY (name only, never values in argv); inject values via docker subprocess env.
    for key in sorted(container_env):
        argv += ['-e', key]

    docker_env = process_environment(None)
    for client_key in _DOCKER_CLIENT_ENV_KEYS:
        if client_key in os.environ and client_key not in docker_env:
            docker_env[client_key] = os.environ[client_key]
    docker_env.update(container_env)

    argv.append(config.image)
    argv.extend(str(part) for part in inner_argv)
    return argv, docker_env


def _inspect_container(runtime_bin, container_name, *, timeout=10.0):
    """Inspect a container's labels.

    Returns ``(status, labels, detail)`` where *status* is one of:
      - ``'gone'``: Docker confirmed the container does not exist.
      - ``'present'``: Container exists; *labels* is its ``Config.Labels`` dict.
      - ``'error'``: Inspection failed or timed out (state unknown).
    """
    try:
        proc = subprocess.run(
            [runtime_bin, 'inspect', '--format', '{{json .Config.Labels}}', container_name],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return 'error', None, str(error)

    if proc.returncode != 0:
        combined = ((proc.stderr or '') + '\n' + (proc.stdout or '')).strip()
        lower = combined.lower()
        if 'no such' in lower or 'not found' in lower:
            return 'gone', None, combined[:300]
        return 'error', None, combined[:300] or f'exit {proc.returncode}'

    raw = (proc.stdout or '').strip()
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        return 'error', None, f'invalid inspect JSON: {raw[:200]}'
    if parsed is None:
        parsed = {}
    if not isinstance(parsed, dict):
        return 'error', None, f'unexpected inspect labels type: {type(parsed).__name__}'
    return 'present', parsed, ''


def _labels_match(actual_labels, expected_labels):
    if not expected_labels:
        return True
    if not isinstance(actual_labels, dict):
        return False
    return all(actual_labels.get(k) == v for k, v in expected_labels.items())


def stop_container(
    runtime_bin,
    container_name,
    *,
    expected_labels=None,
    timeout=10.0,
    max_retries=DEFAULT_CLEANUP_RETRIES,
    retry_delay=DEFAULT_CLEANUP_RETRY_DELAY,
):
    """Verify container identity, kill/rm with retries, and confirm removal via inspect.

    Returns a dict ``{'stopped': bool, 'container_name': str, 'attempts': int,
    'reason': str, 'identity_mismatch': bool}``. Callers must quarantine the
    workspace and log an error event whenever ``stopped`` is ``False``.
    """
    if not runtime_bin or not container_name:
        return {
            'stopped': False,
            'container_name': str(container_name or ''),
            'attempts': 0,
            'reason': '缺少容器运行时或容器名，无法执行清理',
            'identity_mismatch': False,
        }

    retries = max(1, int(max_retries))
    last_error = ''

    for attempt in range(1, retries + 1):
        status, labels, detail = _inspect_container(runtime_bin, container_name, timeout=timeout)
        if status == 'gone':
            return {
                'stopped': True,
                'container_name': container_name,
                'attempts': attempt,
                'reason': 'container_not_found',
                'identity_mismatch': False,
            }
        if status == 'error':
            last_error = f'docker inspect 失败: {detail}'
            if attempt < retries and retry_delay > 0:
                time.sleep(retry_delay)
            continue

        if not _labels_match(labels, expected_labels):
            return {
                'stopped': False,
                'container_name': container_name,
                'attempts': attempt,
                'reason': f'容器身份校验失败（label 不匹配），拒绝误杀: {container_name}',
                'identity_mismatch': True,
            }

        for subcmd in (['kill', container_name], ['rm', '-f', container_name]):
            try:
                proc = subprocess.run(
                    [runtime_bin, *subcmd],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as error:
                last_error = f'docker {subcmd[0]} 异常: {error}'
                continue
            if proc.returncode != 0:
                msg = ((proc.stderr or '') + ' ' + (proc.stdout or '')).strip()[:200]
                last_error = f'docker {subcmd[0]} 返回 {proc.returncode}' + (f' ({msg})' if msg else '')

        after_status, _, after_detail = _inspect_container(runtime_bin, container_name, timeout=timeout)
        if after_status == 'gone':
            return {
                'stopped': True,
                'container_name': container_name,
                'attempts': attempt,
                'reason': 'stopped_and_removed',
                'identity_mismatch': False,
            }
        if after_status == 'present':
            last_error = last_error or 'docker inspect 确认容器仍存在'
        else:
            last_error = f'docker inspect 确认失败: {after_detail}'
        if attempt < retries and retry_delay > 0:
            time.sleep(retry_delay)

    return {
        'stopped': False,
        'container_name': container_name,
        'attempts': retries,
        'reason': last_error or '容器清理重试耗尽，无法确认容器已退出',
        'identity_mismatch': False,
    }


def container_permission_policy(config, mode, *, base_policy=None):
    """Build a truthful permission_policy dict for container isolation mode."""
    allows_commands = True
    if isinstance(base_policy, dict) and 'allows_commands' in base_policy:
        allows_commands = base_policy['allows_commands']

    if mode == 'edit_worktree':
        mount_note = (
            '工作区以 rw 挂载到相同绝对路径；仅使用宿主侧已验证的 workspace_gitdir/workspace_commondir，'
            'git common dir 以 rw 挂载并用只读嵌套挂载覆盖 hooks/config/info/worktrees'
            '（本任务 gitdir 保持 rw；嵌套覆盖尚未在真实 Docker 上验证）；'
            '剩余风险：共享 objects/refs 仍可写，由宿主侧 ref_integrity 事后校验兜底。'
        )
    else:
        mount_note = (
            '工作区与宿主侧已验证的外部 .git（workspace_gitdir/workspace_commondir）均以只读（ro）挂载到相同绝对路径；'
            '缺少已验证元数据时不读取工作区 .git/commondir 指针并失败关闭。'
        )

    if config.extra_ro_mounts:
        extra_note = '额外只读挂载（已通过大小写无关+realpath+inode 拒绝表校验）：' + ', '.join(config.extra_ro_mounts) + '。'
    else:
        extra_note = '默认不挂载宿主机家目录（extra_ro_mounts 为空）。'

    if config.network == 'none':
        net_note = (
            '网络隔离：network=none（完全断网；需要访问外部模型 API 的 CLI 执行器在此模式下无法工作，'
            '请改配 network=bridge 并接受网络放开，或不对该执行器启用容器模式）。'
        )
    else:
        net_note = '网络放开：network=bridge（容器可访问外网与模型 API，未做域名白名单限制）。'

    hardening_note = (
        f'容器隔离（runtime={config.runtime}, image={config.image}, memory={config.memory}, '
        f'cpus={config.cpus}, pids_limit={config.pids_limit}）：'
        '--read-only 根文件系统 + --tmpfs /tmp（容器内 TMPDIR=/tmp，不挂载宿主机任务独占 TMPDIR）、'
        '--cap-drop ALL、--security-opt no-new-privileges、'
        '--user <uid>:<gid>、--rm；环境变量仅透传 processes.environment() 剔除凭据后的结果'
        '（仅向 docker argv 传递 -e KEY，值经过滤后的 docker 子进程环境注入，不落盘 --env-file）；'
        '容器模式下宿主机 git_guard shim 与 macOS Seatbelt 均停用。'
    )

    return {
        'enforced_by': 'container',
        'enforced': True,
        'allows_file_read': mode != 'text_only',
        'allows_write': mode == 'edit_worktree',
        'allows_commands': allows_commands,
        'os_sandbox': True,
        'network_isolated': config.network == 'none',
        'workspace': 'git_worktree' if mode == 'edit_worktree' else 'original',
        'scope_note': f'{hardening_note} {mount_note} {extra_note} {net_note}',
    }
