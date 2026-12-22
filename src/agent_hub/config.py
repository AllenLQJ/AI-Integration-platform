import json
import math
import re
import os
from pathlib import Path
from .adapters.base import CLI
from .adapters.codex import Codex
from .adapters.antigravity import Antigravity
from .adapters.claude import Claude
from .adapters.muse import Muse
from .adapters.remote import Remote
from .container import parse_container_isolation
from .git_guard import ensure_git_guard, git_guard_supported
from .models import (DEFAULT_GLOBAL_CONCURRENCY, DEFAULT_WORKSPACE_ISOLATION,
                     WORKSPACE_ISOLATIONS, HubError)
from .quota import DEFAULT_QUOTA_OPTIONS, QUOTA_POOLS


DEFAULT_CODEX_MODEL = 'gpt-6.3-astra'


def scheduler_options(root):
    path = Path(root) / 'config.json'
    config = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    limits = config.get('concurrency', {})
    if not isinstance(limits, dict):
        raise HubError('INVALID_CONFIG', 'concurrency 必须为对象')
    global_limit = limits.get('global', DEFAULT_GLOBAL_CONCURRENCY)
    per_agent = limits.get('per_agent', {})
    if (type(global_limit) is not int or not 1 <= global_limit <= 32 or
            not isinstance(per_agent, dict) or
            any(type(v) is not int or not 1 <= v <= 32 for v in per_agent.values())):
        raise HubError('INVALID_CONFIG', '并发额度必须为 1–32 的整数')
    shared = limits.get('shared_read_only', 'safe')
    if shared not in SHARED_READ_ONLY:
        raise HubError('INVALID_CONFIG', 'concurrency.shared_read_only 须为 safe、all 或 off')
    return {'concurrency': global_limit, 'per_agent_concurrency': per_agent, 'shared_read_only': shared}


# Which read-only tasks may run side by side in one directory:
#   safe: those that cannot write the original directory (enforced read-only, or a disposable copy)
#   all:  also read-only tasks held back by prompt only (e.g. Codex read_only without a sandbox)
#   off:  every task holds its workspace exclusively
SHARED_READ_ONLY = ('safe', 'all', 'off')


def verification_options(root):
    path = Path(root) / 'config.json'
    config = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    values = config.get('verification', {})
    ranges = {'max_files': (1000, 1, 1000000), 'max_bytes': (256 * 1024 * 1024, 1, 1024 ** 4),
              'max_entries': (5000, 1, 10000000), 'max_seconds': (10, 1, 3600),
              'join_seconds': (20, 1, 300), 'max_auto_rework': (2, 0, 5)}
    if not isinstance(values, dict) or set(values) - set(ranges):
        raise HubError('INVALID_CONFIG', 'verification 必须为对象，且仅含支持的预算字段')
    result = {}
    for key, (default, minimum, maximum) in ranges.items():
        value = values.get(key, default)
        if type(value) is not int or not minimum <= value <= maximum:
            raise HubError('INVALID_CONFIG', f'verification.{key} 必须为 {minimum}–{maximum} 的整数')
        result[key] = value
    return result


def data_dir():
    return Path(os.environ.get('AGENT_HUB_DATA_DIR', str(Path.home() / '.agent-hub'))).resolve()


def private_dir(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        import win32api, win32con, win32security, ntsecuritycon
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try: sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        finally: token.Close()
        acl = win32security.ACL()
        acl.AddAccessAllowedAceEx(win32security.ACL_REVISION,
            win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE,
            ntsecuritycon.FILE_ALL_ACCESS, sid)
        win32security.SetNamedSecurityInfo(str(root), win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            None, None, acl, None)
        # Runtime files created before this version may carry explicit broad ACEs.
        files = [root / name for name in ('connection.json', 'config.json', 'daemon.log', 'tasks.db',
                                         'tasks.db-wal', 'tasks.db-shm')]
        for directory in ('logs', 'results'):
            folder = root / directory
            if folder.exists():
                files.append(folder)
                files.extend(folder.rglob('*'))
        for file in files:
            if file.exists():
                import stat
                if getattr(file.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError('runtime data directory must not contain reparse points')
                win32security.SetNamedSecurityInfo(str(file), win32security.SE_FILE_OBJECT,
                    win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
                    None, None, acl, None)
    else:
        root.chmod(0o700)


_SANDBOX_KEY_OWNERS = {
    'sandbox_mode': 'codex',
    'readonly_sandbox': 'codex',
    'network_access': 'codex',
    'web_search': 'codex',
    'os_sandbox': 'antigravity',
}


def _sandbox_agent_type(name, item):
    kind = item.get('kind')
    if kind in {'plugin', 'command', 'codex', 'antigravity', 'muse', 'remote'}:
        return kind
    if kind is None:
        return name
    return kind


def _sandbox_keys(item):
    for raw_key in item:
        if not isinstance(raw_key, str):
            continue
        canonical = raw_key.casefold()
        owner = _SANDBOX_KEY_OWNERS.get(canonical)
        if owner is None:
            continue
        yield raw_key, canonical, owner


def _validate_sandbox_keys(name, item, agent_type):
    for raw_key, canonical, owner in _sandbox_keys(item):
        if raw_key != canonical:
            raise HubError('INVALID_CONFIG',
                           f'agents.{name} 不支持 {raw_key}；规范键名为 {canonical}，且只能写在 {owner} 类型的执行器配置里')
        if agent_type != owner:
            raise HubError('INVALID_CONFIG',
                           f'agents.{name} 不支持 {canonical}；{canonical} 只能写在 {owner} 类型的执行器配置里')


def _executable(item, label):
    executable = item.get('executable')
    if not isinstance(executable, str) or not executable.strip():
        raise HubError('INVALID_CONFIG', f'{label} executable 必须为非空字符串')
    return executable


def _env_passthrough(name, item):
    if 'env_passthrough' not in item:
        return ()
    raw = item['env_passthrough']
    if (not isinstance(raw, list)
            or any(not isinstance(k, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', k) for k in raw)):
        raise HubError('INVALID_CONFIG', f'agents.{name}.env_passthrough 必须为合法环境变量名列表')
    return tuple(dict.fromkeys(raw))


def git_guard_options(root):
    """git_guard.enabled: prepend Hub-managed git shim to executor PATH (default True)."""
    path = Path(root) / 'config.json'
    config = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    values = config.get('git_guard', {})
    if not isinstance(values, dict) or set(values) - {'enabled'} or type(values.get('enabled', True)) is not bool:
        raise HubError('INVALID_CONFIG', 'git_guard 必须为对象，且仅含布尔值 enabled')
    return {'enabled': values.get('enabled', True)}


def _build_codex(name, item, root, git_guard_dir=None):
    sandbox_mode = item.get('sandbox_mode', 'workspace-write')
    readonly_sandbox = item.get('readonly_sandbox', 'enabled')
    network_access = item.get('network_access', False)
    if type(network_access) is not bool:
        raise HubError('INVALID_CONFIG', 'Codex network_access 必须为布尔值')
    web_search = item.get('web_search', 'default')
    return Codex(_executable(item, 'Codex'), item.get('env'), item.get('windows_sandbox', 'mxc'),
                 item.get('model'), item.get('reasoning_effort'), sandbox_mode,
                 readonly_sandbox, network_access=network_access, web_search=web_search,
                 env_passthrough=_env_passthrough(name, item), git_guard_dir=git_guard_dir)


def _build_claude(name, item, root, git_guard_dir=None):
    return Claude(_executable(item, 'Claude'), item.get('env'),
                  env_passthrough=_env_passthrough(name, item), git_guard_dir=git_guard_dir)


def _build_antigravity(name, item, root, git_guard_dir=None):
    os_sandbox = item.get('os_sandbox')
    container_cfg = _configured_container_isolation(name, item)
    if container_cfg is not None:
        if os_sandbox == 'seatbelt':
            raise HubError(
                'INVALID_CONFIG',
                f'agents.{name} 不能同时配置 isolation.kind=container 与 os_sandbox=seatbelt（容器隔离与 Seatbelt 互斥，请移除 os_sandbox 或设为 off）',
            )
        if os_sandbox is None:
            os_sandbox = 'off'
    return Antigravity(_executable(item, 'Antigravity'), item.get('env'), item.get('args'),
                       model=item.get('model'), os_sandbox=os_sandbox,
                       env_passthrough=_env_passthrough(name, item), git_guard_dir=git_guard_dir,
                       container_isolation=container_cfg)


def _build_muse(name, item, root, git_guard_dir=None):
    return Muse(item.get('bridge_url'), token_file=item.get('token_file'), token=item.get('token'),
                session_id=item.get('session_id'), poll_interval=item.get('poll_interval', 1.0))


def _build_plugin(name, item, root, git_guard_dir=None):
    from .plugins import load_plugin
    # Type, enum, and unimplemented isolation must fail before plugin create().
    _configured_isolation(name, item)
    if _configured_container_isolation(name, item) is not None:
        raise HubError('INVALID_CONFIG', f'执行器 {name} 不支持容器隔离（仅 CLI 执行器支持 isolation.kind=container）')
    return load_plugin(name, item, root)


def _build_command(name, item, root, git_guard_dir=None):
    from .adapters.command import Command
    from .plugins import ValidatedExecutor, plugin_context
    options = {k: v for k, v in item.items() if k not in {'kind', 'enabled', 'isolation', 'quota_pool'}}
    return ValidatedExecutor(Command(options, plugin_context(name, root)), 'command')


def _build_remote(name, item, root, git_guard_dir=None):
    _, platform, _ = remote_node_declaration(name, item, item['ssh_host'])
    return Remote(item['ssh_host'], item['python'], item['data_dir'], item['agent'], item['cwd'], item['mode'],
                  platform=platform, shell=item.get('shell'))


# A built-in name without `kind` gets its own executor (plugins.BUILTIN_NAMES). Its kind,
# where it has one, may also be set explicitly on another, portable instance name.
_BUILTIN_BUILDERS = {'codex': _build_codex, 'claude': _build_claude,
                     'antigravity': _build_antigravity, 'muse': _build_muse}
_KIND_BUILDERS = {'codex': _build_codex, 'antigravity': _build_antigravity, 'muse': _build_muse,
                  'plugin': _build_plugin, 'command': _build_command, 'remote': _build_remote}


def adapters(root):
    path = Path(root) / 'config.json'
    config = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    if not isinstance(config, dict):
        raise HubError('INVALID_CONFIG', 'config must be an object')
    for raw_key, canonical, owner in _sandbox_keys(config):
        if raw_key != canonical:
            raise HubError('INVALID_CONFIG',
                           f'顶层配置不支持 {raw_key}；规范键名为 {canonical}，且只能写在 {owner} 类型的执行器配置里（agents.<name>.{canonical}）')
        raise HubError('INVALID_CONFIG',
                       f'顶层配置不支持 {canonical}；{canonical} 只能写在 {owner} 类型的执行器配置里（agents.<name>.{canonical}）')
    from .plugins import RETIRED_EXECUTORS, validate_instance_name
    items = config.get('agents', {})
    if not isinstance(items, dict):
        raise HubError('INVALID_CONFIG', 'agents must be an object')
    items = dict(items)
    legacy_ide = items.get('cursor')
    if isinstance(legacy_ide, dict) and legacy_ide.get('kind') == 'ide':
        items.pop('cursor')
    git_guard_cfg = git_guard_options(root)
    guard_dir = ensure_git_guard(root) if (git_guard_cfg['enabled'] and git_guard_supported()) else None
    result = {}
    for name, item in items.items():
        if not isinstance(item, dict) or type(item.get('enabled', True)) is not bool:
            raise HubError('INVALID_CONFIG', 'Each agent requires an object and boolean enabled')
        _validate_sandbox_keys(name, item, _sandbox_agent_type(name, item))
        if 'quota_pool' in item:
            pool_val = item['quota_pool']
            if pool_val is not None and (not isinstance(pool_val, str) or pool_val not in QUOTA_POOLS):
                raise HubError('INVALID_CONFIG',
                               f'agents.{name}.quota_pool 必须为 null 或支持的池 ID（{", ".join(sorted(QUOTA_POOLS))}）')
        if not item.get('enabled', True):
            continue
        if name in RETIRED_EXECUTORS and item.get('kind') is None:
            raise HubError('INVALID_CONFIG',
                           f'执行器 {name} 已停用（Cursor / Grok Bot 已于 2026-12-17 移除）；'
                           f'请从 config.json 删除 agents.{name}，或设为 "enabled": false')
        kind = item.get('kind')
        if kind is None:
            builder = _BUILTIN_BUILDERS.get(name)
        else:
            builder = _KIND_BUILDERS.get(kind)
            if kind in _BUILTIN_BUILDERS and name != kind:
                validate_instance_name(name)
        if builder is None:
            raise HubError('INVALID_CONFIG', 'Unknown executor; configure kind=plugin, command or remote: ' + name)
        if name == 'codex' and kind in (None, 'codex'):
            item.setdefault('model', DEFAULT_CODEX_MODEL)
        result[name] = builder(name, item, root, git_guard_dir=guard_dir)
    for name, adapter in result.items():
        adapter.isolation = resolve_agent_isolation(name, items[name], adapter)
        container_cfg = _configured_container_isolation(name, items[name])
        if container_cfg is not None:
            adapter.container_isolation = container_cfg
        if 'quota_pool' in items[name]:
            adapter.quota_pool = items[name]['quota_pool']
    return result


def _adapter_isolation_spec(adapter):
    inner = getattr(adapter, '_executor', None)
    default = getattr(adapter, 'default_isolation', None)
    if default is None and inner is not None:
        default = getattr(inner, 'default_isolation', None)
    if default is None:
        default = DEFAULT_WORKSPACE_ISOLATION
    supported = getattr(adapter, 'supported_isolation', None)
    if supported is None and inner is not None:
        supported = getattr(inner, 'supported_isolation', None)
    if supported is None:
        supported = (DEFAULT_WORKSPACE_ISOLATION,)
    return default, supported


def _configured_container_isolation(name, item):
    raw = item.get('isolation')
    if isinstance(raw, dict):
        return parse_container_isolation(raw, name=name)
    return None


def _configured_isolation(name, item):
    """Return an explicit isolation string, or None when the key is absent.

    Explicit null and any non-string (other than a validated isolation dict) fail
    closed. Bare string ``"container"`` is rejected here so plugin create() is
    not reached; adapter supported_isolation is checked in resolve_agent_isolation().
    """
    if 'isolation' not in item:
        return None
    raw = item['isolation']
    if isinstance(raw, dict):
        parse_container_isolation(raw, name=name)
        return None
    if raw == 'clone':
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation=clone 已移除（2026-12-18，从未启用）；请删除该项或改为 worktree')
    if not isinstance(raw, str) or raw not in WORKSPACE_ISOLATIONS:
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation 必须为 worktree 或配置对象')
    if raw == 'container':
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation=container 尚未实现')
    return raw


def resolve_agent_isolation(name, item, adapter):
    """Validate agents.<name>.isolation against valid enum values and adapter capabilities."""
    raw = _configured_isolation(name, item)
    container_cfg = _configured_container_isolation(name, item)
    if container_cfg is not None and not isinstance(adapter, CLI):
        raise HubError('INVALID_CONFIG', f'执行器 {name} 不支持容器隔离（仅 CLI 执行器支持 isolation.kind=container）')
    default_isolation, supported_isolation = _adapter_isolation_spec(adapter)
    if not isinstance(default_isolation, str) or default_isolation not in WORKSPACE_ISOLATIONS:
        raise HubError('INVALID_CONFIG', f'执行器 {name} 声明的 default_isolation 无效')
    if (not isinstance(supported_isolation, (list, tuple, set, frozenset))
            or any(not isinstance(v, str) or v not in WORKSPACE_ISOLATIONS for v in supported_isolation)):
        raise HubError('INVALID_CONFIG', f'执行器 {name} 声明的 supported_isolation 无效')
    isolation = default_isolation if raw is None else raw
    if isolation == 'container':
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation=container 尚未实现')
    if isolation not in supported_isolation:
        raise HubError('INVALID_CONFIG', f'执行器 {name} 不支持 isolation={isolation}')
    return isolation


def remote_node_declaration(name, item, host):
    """Configuration declares identity only; never probes or verifies SSH."""
    import hashlib
    os_platform = item.get('platform')
    if not isinstance(os_platform, str) or os_platform not in {'darwin', 'windows', 'linux'}:
        raise HubError('INVALID_CONFIG', 'remote 节点必须显式声明 platform 为 darwin/windows/linux')
    return (item.get('node_id', 'ssh-' + name), os_platform,
            item.get('host_id', 'ssh-host-' + hashlib.sha256(host.encode()).hexdigest()[:32]))


def orca_options(root):
    """orca.auto_board: open the live dashboard in the Orca pane on a session's first dispatch (default on)."""
    path = Path(root) / 'config.json'
    config = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    values = config.get('orca', {})
    if not isinstance(values, dict) or set(values) - {'auto_board'} or type(values.get('auto_board', True)) is not bool:
        raise HubError('INVALID_CONFIG', 'orca 必须为对象，且仅含布尔值 auto_board')
    return {'auto_board': values.get('auto_board', True)}


def daemon_options(root):
    """daemon.port: fixed 127.0.0.1 port (1024–65535), or 0 for a random free port."""
    path = Path(root) / 'config.json'
    config = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    values = config.get('daemon', {})
    if not isinstance(values, dict) or set(values) - {'port'}:
        raise HubError('INVALID_CONFIG', 'daemon 必须为对象，且仅含 port')
    port = values.get('port', 0)
    if type(port) is not int or not (port == 0 or 1024 <= port <= 65535):
        raise HubError('INVALID_CONFIG', 'daemon.port 须为 0（随机）或 1024–65535 的整数')
    return {'port': port}


DEFAULT_CONTROLLER_REF_PREFIXES = ('review/', 'stage/')


def ref_integrity_options(root):
    """Branch namespaces the controller owns; their add/delete never blocks a merge."""
    path = Path(root) / 'config.json'
    config = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    values = config.get('ref_integrity', {})
    if not isinstance(values, dict) or set(values) - {'controller_ref_prefixes'}:
        raise HubError('INVALID_CONFIG', 'ref_integrity 必须为对象，且仅含 controller_ref_prefixes')
    prefixes = values.get('controller_ref_prefixes', list(DEFAULT_CONTROLLER_REF_PREFIXES))
    if (not isinstance(prefixes, list) or len(prefixes) > 20
            or any(not isinstance(p, str) or not re.fullmatch(r'[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*/', p)
                   or p.startswith('hub/') for p in prefixes)):
        raise HubError('INVALID_CONFIG',
                       'ref_integrity.controller_ref_prefixes 须为最多 20 个以 / 结尾的分支前缀（不含 refs/heads/，不得为 hub/）')
    return {'controller_ref_prefixes': tuple(prefixes)}


def artifact_transfer_options(root):
    path = Path(root) / 'config.json'
    config = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    values = config.get('artifact_transfer', {})
    ranges = {'max_received_bytes': (1024 ** 3, 1, 1024 ** 4),
              'max_received_files': (10000, 1, 1000000)}
    if not isinstance(values, dict) or set(values) - set(ranges):
        raise HubError('INVALID_CONFIG', 'artifact_transfer 字段不正确')
    result = {}
    for key, (default, low, high) in ranges.items():
        value = values.get(key, default)
        if type(value) is not int or not low <= value <= high:
            raise HubError('INVALID_CONFIG', 'artifact_transfer.' + key + ' 必须为范围内整数')
        result[key] = value
    return result


DEFAULT_QUICK_CHECK = {'enabled': True, 'timeout_seconds': 60, 'ruff': True}


def quick_check_options(root):
    """quick_check: post-edit Python syntax (py_compile) and ruff static check (report-only)."""
    path = Path(root) / 'config.json'
    config = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    values = config.get('quick_check', {})
    allowed = {'enabled', 'timeout_seconds', 'ruff'}
    if not isinstance(values, dict) or set(values) - allowed:
        raise HubError('INVALID_CONFIG', 'quick_check 必须为对象，且仅含 enabled、timeout_seconds、ruff')
    enabled = values.get('enabled', DEFAULT_QUICK_CHECK['enabled'])
    if type(enabled) is not bool:
        raise HubError('INVALID_CONFIG', 'quick_check.enabled 必须为布尔值')
    timeout_seconds = values.get('timeout_seconds', DEFAULT_QUICK_CHECK['timeout_seconds'])
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 600:
        raise HubError('INVALID_CONFIG', 'quick_check.timeout_seconds 必须为 1–600 的整数')
    ruff = values.get('ruff', DEFAULT_QUICK_CHECK['ruff'])
    if type(ruff) is not bool:
        raise HubError('INVALID_CONFIG', 'quick_check.ruff 必须为布尔值')
    return {'enabled': enabled, 'timeout_seconds': timeout_seconds, 'ruff': ruff}


def _quota_number(value, label, low, high, *, allow_low=True, allow_high=True):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise HubError('INVALID_CONFIG', f'{label} 必须为有限数值')
    if (value < low if allow_low else value <= low) or (value > high if allow_high else value >= high):
        raise HubError('INVALID_CONFIG', f'{label} 超出允许范围')
    return value


def quota_options(root):
    """quota: subscription quota pre-dispatch check and optional Antigravity account switch."""
    path = Path(root) / 'config.json'
    config = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    if not isinstance(config, dict):
        raise HubError('INVALID_CONFIG', 'config must be an object')
    values = config.get('quota', {})
    allowed = set(DEFAULT_QUOTA_OPTIONS)
    if not isinstance(values, dict) or set(values) - allowed:
        raise HubError('INVALID_CONFIG', 'quota 必须为对象，且仅含受支持的额度配置字段')
    enabled = values.get('enabled', DEFAULT_QUOTA_OPTIONS['enabled'])
    if type(enabled) is not bool:
        raise HubError('INVALID_CONFIG', 'quota.enabled 必须为布尔值')
    auto_switch = values.get('auto_switch', DEFAULT_QUOTA_OPTIONS['auto_switch'])
    if type(auto_switch) is not bool:
        raise HubError('INVALID_CONFIG', 'quota.auto_switch 必须为布尔值')
    warn_percent = _quota_number(
        values.get('warn_percent', DEFAULT_QUOTA_OPTIONS['warn_percent']),
        'quota.warn_percent', 0, 100, allow_low=False, allow_high=False)
    block_percent = _quota_number(
        values.get('block_percent', DEFAULT_QUOTA_OPTIONS['block_percent']),
        'quota.block_percent', 0, 100, allow_low=False, allow_high=True)
    if not warn_percent < block_percent:
        raise HubError('INVALID_CONFIG', 'quota.warn_percent 必须严格小于 quota.block_percent')
    switch_below_percent = _quota_number(
        values.get('switch_below_percent', DEFAULT_QUOTA_OPTIONS['switch_below_percent']),
        'quota.switch_below_percent', 0, 100, allow_low=False, allow_high=True)
    if not switch_below_percent <= warn_percent:
        raise HubError('INVALID_CONFIG', 'quota.switch_below_percent 必须小于等于 quota.warn_percent')
    cache_seconds = values.get('cache_seconds', DEFAULT_QUOTA_OPTIONS['cache_seconds'])
    if type(cache_seconds) is not int or not 1 <= cache_seconds <= 86400:
        raise HubError('INVALID_CONFIG', 'quota.cache_seconds 必须为 1–86400 的整数')
    if 'near_limit_cache_seconds' in values:
        near_limit_cache_seconds = values['near_limit_cache_seconds']
        if type(near_limit_cache_seconds) is not int or not 1 <= near_limit_cache_seconds <= cache_seconds:
            raise HubError('INVALID_CONFIG', 'quota.near_limit_cache_seconds 必须为 1–cache_seconds 的整数')
    else:
        near_limit_cache_seconds = min(DEFAULT_QUOTA_OPTIONS['near_limit_cache_seconds'], cache_seconds)
    timeout_seconds = _quota_number(
        values.get('timeout_seconds', DEFAULT_QUOTA_OPTIONS['timeout_seconds']),
        'quota.timeout_seconds', 1, 10)
    switch_cooldown_seconds = values.get('switch_cooldown_seconds', DEFAULT_QUOTA_OPTIONS['switch_cooldown_seconds'])
    if type(switch_cooldown_seconds) is not int or not 0 <= switch_cooldown_seconds <= 86400:
        raise HubError('INVALID_CONFIG', 'quota.switch_cooldown_seconds 必须为 0–86400 的整数')
    orca_cli = values.get('orca_cli', DEFAULT_QUOTA_OPTIONS['orca_cli'])
    if orca_cli is not None and (not isinstance(orca_cli, str) or not orca_cli.strip()):
        raise HubError('INVALID_CONFIG', 'quota.orca_cli 必须为 null 或非空字符串')
    return {
        'enabled': enabled,
        'warn_percent': warn_percent,
        'block_percent': block_percent,
        'cache_seconds': cache_seconds,
        'near_limit_cache_seconds': near_limit_cache_seconds,
        'timeout_seconds': timeout_seconds,
        'orca_cli': orca_cli,
        'auto_switch': auto_switch,
        'switch_below_percent': switch_below_percent,
        'switch_cooldown_seconds': switch_cooldown_seconds,
    }
