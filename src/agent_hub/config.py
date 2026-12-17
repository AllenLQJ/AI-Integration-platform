import json
import os
from pathlib import Path
from .adapters.codex import Codex
from .adapters.antigravity import Antigravity
from .adapters.claude import Claude
from .adapters.muse import Muse
from .adapters.grok_build import GrokBuild
from .adapters.grokbot import GrokBot
from .adapters.remote import Remote
from .models import (DEFAULT_GLOBAL_CONCURRENCY, DEFAULT_WORKSPACE_ISOLATION,
                     WORKSPACE_ISOLATIONS, HubError)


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
    if 'cursor_cli' in per_agent:
        per_agent.setdefault('grok_build', per_agent.pop('cursor_cli'))
    return {'concurrency': global_limit, 'per_agent_concurrency': per_agent}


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
    'sandbox': 'grok_build',
    'os_sandbox': 'antigravity',
}


def _sandbox_agent_type(name, item):
    kind = item.get('kind')
    if kind in {'plugin', 'command', 'codex', 'antigravity', 'grok_build', 'muse', 'remote'}:
        return kind
    if kind is None:
        return name
    return kind


def _validate_sandbox_keys(name, item, agent_type):
    for raw_key in item:
        if not isinstance(raw_key, str):
            continue
        canonical = raw_key.casefold()
        owner = _SANDBOX_KEY_OWNERS.get(canonical)
        if owner is None:
            continue
        if raw_key != canonical:
            raise HubError('INVALID_CONFIG',
                           f'agents.{name} 不支持 {raw_key}；规范键名为 {canonical}，且只能写在 {owner} 类型的执行器配置里')
        if agent_type != owner:
            raise HubError('INVALID_CONFIG',
                           f'agents.{name} 不支持 {canonical}；{canonical} 只能写在 {owner} 类型的执行器配置里')


def adapters(root):
    path = Path(root) / 'config.json'
    config = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    if not isinstance(config, dict):
        raise HubError('INVALID_CONFIG', 'config must be an object')
    for raw_key in config:
        if not isinstance(raw_key, str):
            continue
        canonical = raw_key.casefold()
        owner = _SANDBOX_KEY_OWNERS.get(canonical)
        if owner is None:
            continue
        if raw_key != canonical:
            raise HubError('INVALID_CONFIG',
                           f'顶层配置不支持 {raw_key}；规范键名为 {canonical}，且只能写在 {owner} 类型的执行器配置里（agents.<name>.{canonical}）')
        raise HubError('INVALID_CONFIG',
                       f'顶层配置不支持 {canonical}；{canonical} 只能写在 {owner} 类型的执行器配置里（agents.<name>.{canonical}）')
    from .plugins import BUILTIN_NAMES, load_plugin, validate_instance_name
    items = config.get('agents', {})
    if not isinstance(items, dict):
        raise HubError('INVALID_CONFIG', 'agents must be an object')
    items = dict(items)
    legacy_ide = items.get('cursor')
    if isinstance(legacy_ide, dict) and legacy_ide.get('kind') == 'ide':
        items.pop('cursor')
    legacy_cli = items.pop('cursor_cli', None)
    if legacy_cli is not None:
        items.setdefault('grok_build', legacy_cli)
    result = {}
    for name, item in items.items():
        if not isinstance(item, dict) or type(item.get('enabled', True)) is not bool:
            raise HubError('INVALID_CONFIG', 'Each agent requires an object and boolean enabled')
        _validate_sandbox_keys(name, item, _sandbox_agent_type(name, item))
        if not item.get('enabled', True):
            continue
        kind = item.get('kind')
        if name == 'codex' and kind in (None, 'codex'):
            item.setdefault('model', DEFAULT_CODEX_MODEL)
        if kind == 'plugin':
            # Type, enum, and unimplemented isolation must fail before plugin create().
            _configured_isolation(name, item)
            result[name] = load_plugin(name, item, root)
        elif kind == 'command':
            from .adapters.command import Command
            from .plugins import ValidatedExecutor, plugin_context
            options = {k: v for k, v in item.items() if k not in {'kind', 'enabled', 'isolation'}}
            result[name] = ValidatedExecutor(Command(options, plugin_context(name, root)), 'command')
        elif kind == 'codex':
            if name != 'codex':
                validate_instance_name(name)
            executable = item.get('executable')
            if not isinstance(executable, str) or not executable.strip():
                raise HubError('INVALID_CONFIG', 'Codex executable 必须为非空字符串')
            result[name] = Codex(executable, item.get('env'), item.get('windows_sandbox', 'mxc'),
                                 item.get('model'), item.get('reasoning_effort'),
                                 item.get('sandbox_mode', 'workspace-write'),
                                 item.get('readonly_sandbox', 'enabled'))
        elif kind == 'antigravity' or (name == 'antigravity' and kind is None):
            if name != 'antigravity':
                validate_instance_name(name)
            executable = item.get('executable')
            if not isinstance(executable, str) or not executable.strip():
                raise HubError('INVALID_CONFIG', 'Antigravity executable 必须为非空字符串')
            result[name] = Antigravity(executable, item.get('env'), item.get('args'), model=item.get('model'),
                                       os_sandbox=item.get('os_sandbox'))
        elif kind == 'muse' or (name == 'muse' and kind is None):
            if name != 'muse':
                validate_instance_name(name)
            result[name] = Muse(
                item.get('bridge_url'),
                token_file=item.get('token_file'),
                token=item.get('token'),
                session_id=item.get('session_id'),
                poll_interval=item.get('poll_interval', 1.0),
            )
        elif kind == 'grok_build' or (name == 'grok_build' and kind is None):
            if name != 'grok_build':
                validate_instance_name(name)
                executable = item.get('executable')
                if not isinstance(executable, str) or not executable.strip():
                    raise HubError('INVALID_CONFIG', 'Grok Build executable 必须为非空字符串')
                result[name] = GrokBuild(executable, item.get('env'), item.get('args'), item.get('credentials_file'),
                                         item.get('sandbox', 'enabled'), name)
        elif kind not in {None, 'remote'} or name not in BUILTIN_NAMES and kind != 'remote':
            raise HubError('INVALID_CONFIG', 'Unknown executor; configure kind=plugin, command or remote: ' + name)
        if kind == 'remote' and item.get('enabled', True):
            _, platform, _ = remote_node_declaration(name, item, item['ssh_host'])
            result[name] = Remote(item['ssh_host'], item['python'], item['data_dir'],
                                  item['agent'], item['cwd'], item['mode'],
                                  platform=platform, shell=item.get('shell'))
    for name, cls in [('codex', Codex), ('claude', Claude),
                      ('grok_build', GrokBuild), ('grokbot', GrokBot)]:
        item = items.get(name)
        if item and item.get('enabled', True) and item.get('kind') not in {'remote', 'plugin', 'command', 'codex'}:
            if name == 'grokbot':
                result[name] = cls(item['bot_name'], item.get('credentials_file'),
                                   item.get('state_file'), item.get('env'), item.get('session_id'))
            elif name == 'codex':
                result[name] = cls(item['executable'], item.get('env'), item.get('windows_sandbox', 'mxc'),
                                   item.get('model'), item.get('reasoning_effort'),
                                   item.get('sandbox_mode', 'workspace-write'),
                                   item.get('readonly_sandbox', 'enabled'))
            elif name == 'grok_build':
                result[name] = cls(item['executable'], item.get('env'), item.get('args'), item.get('credentials_file'),
                                   item.get('sandbox', 'enabled'), name)
            else: result[name] = cls(item['executable'], item.get('env'))
    for name, adapter in result.items():
        adapter.isolation = resolve_agent_isolation(name, items[name], adapter)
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


def _configured_isolation(name, item):
    """Return an explicit isolation string, or None when the key is absent.

    Explicit null and any non-string fail closed. Container is rejected here so
    plugin create() is not reached; adapter supported_isolation is checked in
    resolve_agent_isolation().
    """
    if 'isolation' not in item:
        return None
    raw = item['isolation']
    if not isinstance(raw, str) or raw not in WORKSPACE_ISOLATIONS:
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation 必须为 worktree、clone 或 container')
    if raw == 'container':
        raise HubError('INVALID_CONFIG', f'agents.{name}.isolation=container 尚未实现')
    return raw


def resolve_agent_isolation(name, item, adapter):
    """Validate agents.<name>.isolation against valid enum values and adapter capabilities."""
    raw = _configured_isolation(name, item)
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
        from .adapters.base import CLI
        if isolation == 'clone' and isinstance(adapter, CLI):
            raise HubError('INVALID_CONFIG',
                           f'执行器 {name} 不支持 isolation=clone：T5 完成前不支持 CLI 执行器使用 clone（沙箱尚未适配克隆）')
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
