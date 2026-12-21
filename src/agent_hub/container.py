"""Optional container isolation backend for CLI executors (default off).

Wraps CLI adapter invocations in ``docker run`` with least-privilege mounts,
hardened container flags, credential-stripped environment forwarding (reusing
``processes.environment()``), fail-closed preflight checks, and explicit
``docker kill`` / ``docker rm -f`` cleanup on cancel or timeout.
"""

import math
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .models import HubError
from .seatbelt import resolve_git_context

SUPPORTED_RUNTIMES = frozenset({'docker'})
SUPPORTED_NETWORKS = frozenset({'none', 'bridge'})

DEFAULT_RUNTIME = 'docker'
DEFAULT_NETWORK = 'none'
DEFAULT_MEMORY = '4g'
DEFAULT_CPUS = 2
DEFAULT_PIDS_LIMIT = 256
DEFAULT_PREFLIGHT_TIMEOUT = 10.0
DEFAULT_PREFLIGHT_CACHE_TTL = 30.0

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
        ``os.path.realpath`` and macOS ``/private`` normalization);
      - any ancestor of a denied credential/system path (e.g. ``~/.config`` or
        ``/var/run``) that would expose denied subdirectories inside the container.
    """
    raw = _validate_mount_path_syntax(path, label, error_code='INVALID_CONFIG')
    candidate_forms = _path_forms(raw)
    exact_denied, subtree_denied = _denied_targets(home_dir=home_dir)

    for cand in candidate_forms:
        if cand in exact_denied:
            raise HubError('INVALID_CONFIG', f'{label} 拒绝挂载敏感根/家目录路径: {raw} (realpath={candidate_forms[0]})')
        for denied in subtree_denied:
            if _is_same_or_under(cand, denied):
                raise HubError(
                    'INVALID_CONFIG',
                    f'{label} 拒绝挂载敏感凭据/系统路径: {raw} (realpath={candidate_forms[0]}, 命中拒绝项={denied})',
                )
            if _is_same_or_under(denied, cand):
                raise HubError(
                    'INVALID_CONFIG',
                    f'{label} 拒绝挂载包含敏感路径的父目录: {raw} (realpath={candidate_forms[0]}, 包含={denied})',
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


def _mount_spec(path, *, readonly):
    spec = f'type=bind,source={path},target={path}'
    if readonly:
        spec += ',readonly'
    return spec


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

    git_ctx = resolve_git_context(
        ws_real,
        gitdir=task.get('workspace_gitdir'),
        commondir=task.get('workspace_commondir'),
        branch=task.get('workspace_branch'),
    )
    if git_ctx:
        for key in ('commondir', 'gitdir'):
            git_path = git_ctx.get(key)
            if not git_path:
                continue
            git_real = os.path.realpath(git_path)
            _validate_mount_path_syntax(git_real, f'git.{key}', error_code='INVALID_WORKSPACE')
            if _is_same_or_under(git_real, ws_real):
                continue
            add_mount(git_real, workspace_ro)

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
    """Build the full ``docker run`` argv for executing *inner_argv* in a container.

    Environment variables are passed individually via ``-e KEY=VALUE`` (never via
    ``--env-file`` on disk) from *env*, which is expected to come from
    ``processes.environment()``.
    """
    ws_real, mounts = _collect_mounts(config, task)
    cpus_str = str(int(config.cpus)) if float(config.cpus).is_integer() else str(config.cpus)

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

    for key in sorted(container_env):
        argv += ['-e', f'{key}={container_env[key]}']

    argv.append(config.image)
    argv.extend(str(part) for part in inner_argv)
    return argv


def stop_container(runtime_bin, container_name, *, timeout=10.0):
    """Best-effort ``docker kill <name>`` followed by ``docker rm -f <name>``."""
    if not runtime_bin or not container_name:
        return
    for subcmd in (['kill', container_name], ['rm', '-f', container_name]):
        try:
            subprocess.run(
                [runtime_bin, *subcmd],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass


def container_permission_policy(config, mode, *, base_policy=None):
    """Build a truthful permission_policy dict for container isolation mode."""
    allows_commands = True
    if isinstance(base_policy, dict) and 'allows_commands' in base_policy:
        allows_commands = base_policy['allows_commands']

    if mode == 'edit_worktree':
        mount_note = (
            '工作区以 rw 挂载到相同绝对路径；若为 linked worktree，外部 gitdir 与 git common dir '
            '以 rw 挂载（共享 git 对象库可写，由宿主侧 ref_integrity 事后校验兜底）。'
        )
    else:
        mount_note = '工作区与外部 .git（gitdir/commondir）均以只读（ro）挂载到相同绝对路径。'

    if config.extra_ro_mounts:
        extra_note = '额外只读挂载（已通过敏感路径拒绝表校验）：' + ', '.join(config.extra_ro_mounts) + '。'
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
        '（逐个 -e，不写入 --env-file）。'
    )

    return {
        'enforced_by': 'container',
        'enforced': True,
        'allows_file_read': mode != 'text_only',
        'allows_write': mode == 'edit_worktree',
        'allows_commands': allows_commands,
        'os_sandbox': True,
        'workspace': 'git_worktree' if mode == 'edit_worktree' else 'original',
        'scope_note': f'{hardening_note} {mount_note} {extra_note} {net_note}',
    }
