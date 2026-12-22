"""Static AST architecture tests for Agent Hub invariants.

Parses source files with `ast` without importing any module under test.

Threat model:
- These tests guard against *accidental* invariant/boundary violations by
  executors and developers. They do not promise to block deliberate evasion
  (such as `getattr`, `exec`/`eval`, or callback indirection).

Coverage:
- Two-pass import/alias collection (module-level and inside functions) before
  inspecting call sites, so functions defined above imports or using aliases /
  from-imports are still checked.
- Conservative external-command policy across `subprocess.*` (`run`, `Popen`,
  `call`, `check_call`, `check_output`, `getoutput`, `getstatusoutput`,
  including `executable=...` keyword overrides), `os.*` (`system`, `popen`,
  `exec*`, `spawn*`, `posix_spawn`, `posix_spawnp`), and `asyncio`
  (`create_subprocess_exec`, `create_subprocess_shell`) with no data-flow
  tracking:
  - Wildcard imports (`from subprocess import *`, `from asyncio import *`) are
    rejected directly; explicit imports are required.
  - Literal list/tuple argv whose first element is a string literal (and for
    `os.posix_spawn`/`os.posix_spawnp`, both literal `path` and `argv[0]`; for
    `subprocess.*(..., executable=...)`, literal `executable` as well): if its
    basename is `git` or `git.exe` (including absolute POSIX/Windows paths),
    the call site `(path, qualname)` must be in `ALLOWED_DIRECT_GIT_SUBPROCESS`;
    otherwise it is allowed.
  - Literal command string (e.g., `os.system`, `os.popen`, `os.exec*`,
    `subprocess.getoutput`, `asyncio.create_subprocess_shell`, or string argv
    in `subprocess.*`): if its leading token basename is `git` or `git.exe`,
    it must be in `ALLOWED_DIRECT_GIT_SUBPROCESS`; otherwise it is allowed.
  - Literal program string in `asyncio.create_subprocess_exec`: checked by
    executable basename (`git` / `git.exe`).
  - All other command forms (variables, expressions, concatenations, call
    results, lists with non-literal first element, non-literal `executable=`,
    `os.spawn*`, etc.) are conservatively rejected unless the call site
    `(path, qualname)` is registered with a reason in `ALLOWED_DYNAMIC_COMMANDS`.
- Dynamic `mcp` imports via `importlib.import_module('mcp...')` and
  `__import__('mcp...')` when given literal string arguments.

Known static-analysis limitations (cannot be reliably decided without running
the code):
- Dynamic attribute lookup or indirection (`getattr(subprocess, 'run')`,
  `getattr(importlib, 'import_module')`, passing `subprocess.run` through
  callbacks/variables, `exec`/`eval`).
- Non-literal arguments to `importlib.import_module(...)` / `__import__(...)`,
  `shell=...` when the value is not a literal `True`, or `**kwargs` unpacking
  hiding `executable=` / `shell=True`.
- Non-standard executable wrappers/symlinks or prefixed shell invocations
  (e.g., `env git status` or `git-wrapper`).
- Other process-spawning APIs outside the checked sets (e.g., `pty.spawn`,
  `asyncio.subprocess` submodule imports, `multiprocessing`, `ctypes`/`cffi`,
  or `from os import *`).
"""
import ast
from collections.abc import Mapping
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / 'src'
ADAPTERS_DIR = SRC_DIR / 'agent_hub' / 'adapters'
WORK_ITEM_VIEW_PATH = SRC_DIR / 'agent_hub' / 'work_item_view.py'

# Allowlists for intentional architectural exceptions.
ALLOWED_MCP_IMPORTERS = frozenset({
    'src/agent_hub/mcp_server.py',
})

FORBIDDEN_ADAPTER_MODULES = frozenset({
    'service',
    'daemon',
    'mcp_server',
})

STDLIB_ONLY_SCRIPTS = (
    'scripts/check.py',
    'scripts/sync_skills.py',
)

# Direct subprocess calls with "git" as argv[0] are allowed only inside the
# low-level git config probing helpers in workspaces.py.
ALLOWED_DIRECT_GIT_SUBPROCESS = frozenset({
    ('src/agent_hub/workspaces.py', '_read_user_eol_config'),
    ('src/agent_hub/workspaces.py', '_filter_disable_config'),
})

# Non-literal external command call sites must be explicitly registered with a
# justification because the static check conservatively avoids data-flow tracking.
ALLOWED_DYNAMIC_COMMANDS: dict[tuple[str, str], str] = {
    ('src/agent_hub/adapters/base.py', 'CLI._diagnose'):
        '运行各 CLI 适配器自报的 --version 探测命令（非 git）',
    ('src/agent_hub/client.py', 'Client.ensure'):
        '使用 sys.executable 启动 agent_hub daemon 后台进程（非 git）',
    ('src/agent_hub/container.py', '_inspect_container'):
        '使用已校验的容器运行时（docker）执行 inspect 校验容器标签身份与退出状态（非 git）',
    ('src/agent_hub/container.py', 'check_container_runtime'):
        '使用经 SUPPORTED_RUNTIMES 白名单与 shutil.which 解析的容器运行时（docker）执行 info / image inspect 预检（非 git）',
    ('src/agent_hub/container.py', 'stop_container'):
        '使用已校验的容器运行时（docker）在身份校验后执行 kill / rm -f 重试清理任务容器（非 git）',
    ('src/agent_hub/deliver.py', '_run_sandboxed'):
        '经 wrap_command 在默认拒绝的 seatbelt 策略内运行清单里的验收命令；沙箱起不来就判失败（非宿主 git）',
    ('src/agent_hub/orca_board.py', '_orca'):
        '调用 ORCA_CLI_COMMAND 环境变量指向的 orca CLI（非 git）',
    ('src/agent_hub/processes.py', 'spawn_process'):
        '通用子进程启动封装，供各 CLI 适配器运行被调度 Agent',
    ('src/agent_hub/quick_check.py', '_run_bounded'):
        '仅运行 sys.executable -I（py_compile / -m ruff）及工作区外解析的 ruff 可执行文件；ruff 强制 --isolated --no-cache --no-fix --select E9,F 且全部文件参数为 realpath 校验后的绝对路径（非 git、无任务可控配置或 @参数文件展开）',
    ('src/agent_hub/ssh_client.py', 'SshClient.call'):
        '调用 ssh 客户端执行远端 agent_hub rpc 转发（非 git）',
    ('src/agent_hub/workspaces.py', 'run_safe_git'):
        'argv 由 safe_git_command 构造，已经过安全配置与环境包装',
    ('src/agent_hub/workspaces.py', 'popen_safe_git'):
        'argv 由 safe_git_command 构造，已经过安全配置与环境包装',
}

SUBPROCESS_CALL_NAMES = frozenset({
    'run',
    'Popen',
    'call',
    'check_call',
    'check_output',
    'getoutput',
    'getstatusoutput',
})

OS_SHELL_CALL_NAMES = frozenset({
    'system',
    'popen',
})

OS_POSIX_SPAWN_CALL_NAMES = frozenset({
    'posix_spawn',
    'posix_spawnp',
})

ASYNCIO_EXEC_CALL_NAME = 'create_subprocess_exec'
ASYNCIO_SHELL_CALL_NAME = 'create_subprocess_shell'

_FIRST_CMD_TOKEN_RE = re.compile(r'^\s*(?:"([^"]+)"|\'([^\']+)\'|([^\s;&|]+))')


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _parse_tree(source: str, filename: str) -> ast.AST:
    return ast.parse(source, filename=filename)


def _iter_py_files(directory: Path):
    return sorted(directory.rglob('*.py'))


def _is_mcp_module_name(name: str) -> bool:
    return name == 'mcp' or name.startswith('mcp.')


def _find_mcp_imports(source: str, rel_path: str) -> list[str]:
    tree = _parse_tree(source, rel_path)
    importlib_aliases: set[str] = {'importlib'}
    import_module_funcs: set[str] = set()
    builtins_aliases: set[str] = {'builtins'}
    dunder_import_funcs: set[str] = {'__import__'}

    # Pass 1: collect dynamic-import aliases across the whole module.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'importlib':
                    importlib_aliases.add(alias.asname or 'importlib')
                elif alias.name == 'builtins':
                    builtins_aliases.add(alias.asname or 'builtins')
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == 'importlib':
                for alias in node.names:
                    if alias.name == 'import_module':
                        import_module_funcs.add(alias.asname or 'import_module')
            elif node.module == 'builtins':
                for alias in node.names:
                    if alias.name == '__import__':
                        dunder_import_funcs.add(alias.asname or '__import__')

    # Pass 2: detect static and literal dynamic mcp imports.
    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_mcp_module_name(alias.name):
                    violations.append(
                        f'{rel_path}:{node.lineno}: forbidden import `{alias.name}` '
                        f'(keep `mcp` SDK usage inside src/agent_hub/mcp_server.py; '
                        f'if a new entrypoint truly requires it, register it in '
                        f'ALLOWED_MCP_IMPORTERS in tests/test_architecture.py)'
                    )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ''
            if node.level == 0 and _is_mcp_module_name(mod):
                violations.append(
                    f'{rel_path}:{node.lineno}: forbidden import from `{mod}` '
                    f'(keep `mcp` SDK usage inside src/agent_hub/mcp_server.py; '
                    f'if a new entrypoint truly requires it, register it in '
                    f'ALLOWED_MCP_IMPORTERS in tests/test_architecture.py)'
                )
        elif isinstance(node, ast.Call):
            is_import_module = (
                (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in importlib_aliases
                    and node.func.attr == 'import_module'
                )
                or (isinstance(node.func, ast.Name) and node.func.id in import_module_funcs)
            )
            is_dunder_import = (
                (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in builtins_aliases
                    and node.func.attr == '__import__'
                )
                or (isinstance(node.func, ast.Name) and node.func.id in dunder_import_funcs)
            )
            if not (is_import_module or is_dunder_import):
                continue
            target_arg = node.args[0] if node.args else None
            if target_arg is None:
                for kw in node.keywords:
                    if kw.arg == 'name':
                        target_arg = kw.value
                        break
            if (
                isinstance(target_arg, ast.Constant)
                and isinstance(target_arg.value, str)
                and _is_mcp_module_name(target_arg.value)
            ):
                caller = 'importlib.import_module' if is_import_module else '__import__'
                violations.append(
                    f'{rel_path}:{node.lineno}: forbidden dynamic import `{caller}({target_arg.value!r})` '
                    f'(keep `mcp` SDK usage inside src/agent_hub/mcp_server.py; '
                    f'if a new entrypoint truly requires it, register it in '
                    f'ALLOWED_MCP_IMPORTERS in tests/test_architecture.py)'
                )
    return violations


def _find_adapter_boundary_violations(source: str, rel_path: str) -> list[str]:
    tree = _parse_tree(source, rel_path)
    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split('.')
                hit = next((p for p in parts if p in FORBIDDEN_ADAPTER_MODULES), None)
                if hit:
                    violations.append(
                        f'{rel_path}:{node.lineno}: adapter must not import `{alias.name}` '
                        f'(adapters should depend only on lower-level modules such as models/processes/workspaces; '
                        f'inject callbacks or data instead; if an exception is ever unavoidable, document and update '
                        f'FORBIDDEN_ADAPTER_MODULES in tests/test_architecture.py)'
                    )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ''
            mod_parts = [p for p in mod.split('.') if p]
            imported_names = [a.name for a in node.names]
            hits = [p for p in mod_parts if p in FORBIDDEN_ADAPTER_MODULES]
            if not hits:
                # Handles `from .. import service` or `from agent_hub import daemon`
                is_hub_parent = (
                    (node.level >= 2 and not mod_parts)
                    or mod == 'agent_hub'
                )
                if is_hub_parent:
                    hits = [n for n in imported_names if n in FORBIDDEN_ADAPTER_MODULES]
            if hits:
                target = '.' * node.level + mod
                violations.append(
                    f'{rel_path}:{node.lineno}: adapter must not import `{", ".join(hits)}` via `{target}` '
                    f'(adapters should depend only on lower-level modules such as models/processes/workspaces; '
                    f'inject callbacks or data instead; if an exception is ever unavoidable, document and update '
                    f'FORBIDDEN_ADAPTER_MODULES in tests/test_architecture.py)'
                )
    return violations


def _find_non_stdlib_imports(source: str, rel_path: str) -> list[str]:
    tree = _parse_tree(source, rel_path)
    stdlib = sys.stdlib_module_names
    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split('.')[0]
                if top not in stdlib:
                    violations.append(
                        f'{rel_path}:{node.lineno}: non-stdlib import `{alias.name}` '
                        f'(scripts in STDLIB_ONLY_SCRIPTS must use only the Python standard library and never '
                        f'import agent_hub; replace with stdlib or move logic out of {rel_path}; '
                        f'if a script intentionally leaves this set, update STDLIB_ONLY_SCRIPTS in '
                        f'tests/test_architecture.py)'
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                violations.append(
                    f'{rel_path}:{node.lineno}: relative import `{ "." * node.level }{node.module or ""}` '
                    f'(scripts in STDLIB_ONLY_SCRIPTS must be standalone and use only stdlib; '
                    f'update STDLIB_ONLY_SCRIPTS in tests/test_architecture.py if this changes)'
                )
            elif node.module:
                top = node.module.split('.')[0]
                if top not in stdlib:
                    violations.append(
                        f'{rel_path}:{node.lineno}: non-stdlib import from `{node.module}` '
                        f'(scripts in STDLIB_ONLY_SCRIPTS must use only the Python standard library and never '
                        f'import agent_hub; replace with stdlib or move logic out of {rel_path}; '
                        f'if a script intentionally leaves this set, update STDLIB_ONLY_SCRIPTS in '
                        f'tests/test_architecture.py)'
                    )
    return violations


def _find_shell_true_calls(source: str, rel_path: str) -> list[str]:
    tree = _parse_tree(source, rel_path)
    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == 'shell' and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    violations.append(
                        f'{rel_path}:{node.lineno}: forbidden `shell=True` call '
                        f'(pass an explicit argv list without shell=True to prevent command injection; '
                        f'src/ has no allowlist for shell=True — redesign without a shell)'
                    )
    return violations


def _is_os_command_name(name: str) -> bool:
    return (
        name in OS_SHELL_CALL_NAMES
        or name in OS_POSIX_SPAWN_CALL_NAMES
        or name.startswith(('exec', 'spawn'))
    )


def _get_kwarg(node: ast.Call, names: tuple[str, ...]) -> ast.expr | None:
    for kw in node.keywords:
        if kw.arg in names:
            return kw.value
    return None


def _is_literal_str_argv(node: ast.expr | None) -> str | None:
    if (
        isinstance(node, (ast.List, ast.Tuple))
        and node.elts
        and isinstance(node.elts[0], ast.Constant)
        and isinstance(node.elts[0].value, str)
    ):
        return node.elts[0].value
    return None


def _is_git_executable(token: str) -> bool:
    base = token.rsplit('/', 1)[-1].rsplit('\\', 1)[-1].lower()
    return base in ('git', 'git.exe')


def _command_string_starts_with_git(cmd: str) -> bool:
    match = _FIRST_CMD_TOKEN_RE.match(cmd)
    if not match:
        return False
    token = match.group(1) or match.group(2) or match.group(3)
    return _is_git_executable(token)


class _ExternalCommandVisitor(ast.NodeVisitor):
    def __init__(
        self,
        rel_path: str,
        allowlist: frozenset[tuple[str, str]],
        dynamic_allowlist: Mapping[tuple[str, str], str],
        subprocess_aliases: set[str],
        subprocess_funcs: set[str],
        os_aliases: set[str],
        os_funcs: set[str],
        os_posix_spawn_funcs: set[str],
        asyncio_aliases: set[str],
        asyncio_exec_funcs: set[str],
        asyncio_shell_funcs: set[str],
    ):
        self.rel_path = rel_path
        self.allowlist = allowlist
        self.dynamic_allowlist = dynamic_allowlist
        self.scope_stack: list[str] = []
        self.subprocess_aliases = subprocess_aliases
        self.subprocess_funcs = subprocess_funcs
        self.os_aliases = os_aliases
        self.os_funcs = os_funcs
        self.os_posix_spawn_funcs = os_posix_spawn_funcs
        self.asyncio_aliases = asyncio_aliases
        self.asyncio_exec_funcs = asyncio_exec_funcs
        self.asyncio_shell_funcs = asyncio_shell_funcs
        self.violations: list[str] = []

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        for default in node.args.defaults:
            self.visit(default)
        for default in node.args.kw_defaults:
            if default is not None:
                self.visit(default)

        self.scope_stack.append(node.name)
        for stmt in node.body:
            self.visit(stmt)
        self.scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef):
        for dec in node.decorator_list:
            self.visit(dec)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)
        self.scope_stack.append(node.name)
        for stmt in node.body:
            self.visit(stmt)
        self.scope_stack.pop()

    def visit_Call(self, node: ast.Call):
        kind = self._classify_command_call(node)
        if kind is not None:
            self._check_command_call(node, kind)
        self.generic_visit(node)

    def _classify_command_call(self, node: ast.Call) -> str | None:
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            base = node.func.value.id
            attr = node.func.attr
            if base in self.subprocess_aliases and attr in SUBPROCESS_CALL_NAMES:
                return 'subprocess'
            if base in self.os_aliases:
                if attr in OS_POSIX_SPAWN_CALL_NAMES:
                    return 'os_posix_spawn'
                if _is_os_command_name(attr):
                    return 'os_other'
            if base in self.asyncio_aliases:
                if attr == ASYNCIO_EXEC_CALL_NAME:
                    return 'asyncio_exec'
                if attr == ASYNCIO_SHELL_CALL_NAME:
                    return 'asyncio_shell'
            return None
        if isinstance(node.func, ast.Name):
            name = node.func.id
            if name in self.subprocess_funcs:
                return 'subprocess'
            if name in self.os_posix_spawn_funcs:
                return 'os_posix_spawn'
            if name in self.os_funcs:
                return 'os_other'
            if name in self.asyncio_exec_funcs:
                return 'asyncio_exec'
            if name in self.asyncio_shell_funcs:
                return 'asyncio_shell'
        return None

    def _report_git_violation(self, node: ast.Call, enclosing: str) -> None:
        if (self.rel_path, enclosing) not in self.allowlist:
            self.violations.append(
                f'{self.rel_path}:{node.lineno} (in {enclosing}): direct subprocess/shell call invoking "git" '
                f'(use run_safe_git / popen_safe_git / git from agent_hub.workspaces instead; '
                f'if a low-level git wrapper truly requires direct subprocess invocation, register '
                f'({self.rel_path!r}, {enclosing!r}) in ALLOWED_DIRECT_GIT_SUBPROCESS in tests/test_architecture.py)'
            )

    def _report_dynamic_violation(self, node: ast.Call, enclosing: str) -> None:
        if not self.dynamic_allowlist.get((self.rel_path, enclosing)):
            self.violations.append(
                f'{self.rel_path}:{node.lineno} (in {enclosing}): unregistered dynamic external command call '
                f'(literal argv list/tuple with string executable or literal command string is required unless '
                f'registered; for git, use run_safe_git / popen_safe_git / git from agent_hub.workspaces; otherwise '
                f'verify the command and register ({self.rel_path!r}, {enclosing!r}): "<reason>" in '
                f'ALLOWED_DYNAMIC_COMMANDS in tests/test_architecture.py)'
            )

    def _check_command_call(self, node: ast.Call, kind: str) -> None:
        enclosing = '.'.join(self.scope_stack) if self.scope_stack else '<module>'

        if kind == 'os_posix_spawn':
            path_arg = node.args[0] if len(node.args) >= 1 else _get_kwarg(node, ('path', 'file'))
            argv_arg = node.args[1] if len(node.args) >= 2 else _get_kwarg(node, ('argv',))
            if not (isinstance(path_arg, ast.Constant) and isinstance(path_arg.value, str)):
                self._report_dynamic_violation(node, enclosing)
                return
            if _is_git_executable(path_arg.value):
                self._report_git_violation(node, enclosing)
                return
            argv0 = _is_literal_str_argv(argv_arg)
            if argv0 is None:
                self._report_dynamic_violation(node, enclosing)
                return
            if _is_git_executable(argv0):
                self._report_git_violation(node, enclosing)
            return

        if kind == 'asyncio_exec':
            program = node.args[0] if node.args else _get_kwarg(node, ('program',))
            if isinstance(program, ast.Constant) and isinstance(program.value, str):
                if _is_git_executable(program.value):
                    self._report_git_violation(node, enclosing)
                return
            self._report_dynamic_violation(node, enclosing)
            return

        if kind == 'asyncio_shell':
            cmd = node.args[0] if node.args else _get_kwarg(node, ('cmd',))
            if isinstance(cmd, ast.Constant) and isinstance(cmd.value, str):
                if _command_string_starts_with_git(cmd.value):
                    self._report_git_violation(node, enclosing)
                return
            self._report_dynamic_violation(node, enclosing)
            return

        if kind == 'subprocess':
            exe_kw = _get_kwarg(node, ('executable',))
            if exe_kw is not None and not (isinstance(exe_kw, ast.Constant) and exe_kw.value is None):
                if isinstance(exe_kw, ast.Constant) and isinstance(exe_kw.value, str):
                    if _is_git_executable(exe_kw.value):
                        self._report_git_violation(node, enclosing)
                        return
                else:
                    self._report_dynamic_violation(node, enclosing)
                    return

        cmd = node.args[0] if node.args else _get_kwarg(node, ('args', 'cmd', 'command', 'path', 'file'))
        argv0 = _is_literal_str_argv(cmd)
        if argv0 is not None:
            if _is_git_executable(argv0):
                self._report_git_violation(node, enclosing)
            return

        if isinstance(cmd, ast.Constant) and isinstance(cmd.value, str):
            if _command_string_starts_with_git(cmd.value):
                self._report_git_violation(node, enclosing)
            return

        self._report_dynamic_violation(node, enclosing)


def _find_direct_git_subprocess(
    source: str,
    rel_path: str,
    allowlist: frozenset[tuple[str, str]] = ALLOWED_DIRECT_GIT_SUBPROCESS,
    dynamic_allowlist: Mapping[tuple[str, str], str] = ALLOWED_DYNAMIC_COMMANDS,
) -> list[str]:
    tree = _parse_tree(source, rel_path)
    subprocess_aliases: set[str] = {'subprocess'}
    subprocess_funcs: set[str] = set()
    os_aliases: set[str] = {'os'}
    os_funcs: set[str] = set()
    os_posix_spawn_funcs: set[str] = set()
    asyncio_aliases: set[str] = {'asyncio'}
    asyncio_exec_funcs: set[str] = set()
    asyncio_shell_funcs: set[str] = set()
    violations: list[str] = []

    # Pass 1: collect all import aliases (module-level and inside functions)
    # and reject wildcard imports before inspecting any calls.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'subprocess':
                    subprocess_aliases.add(alias.asname or 'subprocess')
                elif alias.name == 'os':
                    os_aliases.add(alias.asname or 'os')
                elif alias.name == 'asyncio':
                    asyncio_aliases.add(alias.asname or 'asyncio')
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module in ('subprocess', 'asyncio') and any(a.name == '*' for a in node.names):
                violations.append(
                    f'{rel_path}:{node.lineno}: wildcard import `from {node.module} import *` is forbidden '
                    f'(use explicit imports instead so external command calls can be statically audited)'
                )
                continue
            if node.module == 'subprocess':
                for alias in node.names:
                    if alias.name in SUBPROCESS_CALL_NAMES:
                        subprocess_funcs.add(alias.asname or alias.name)
            elif node.module == 'os':
                for alias in node.names:
                    if alias.name in OS_POSIX_SPAWN_CALL_NAMES:
                        os_posix_spawn_funcs.add(alias.asname or alias.name)
                    elif _is_os_command_name(alias.name):
                        os_funcs.add(alias.asname or alias.name)
            elif node.module == 'asyncio':
                for alias in node.names:
                    if alias.name == ASYNCIO_EXEC_CALL_NAME:
                        asyncio_exec_funcs.add(alias.asname or alias.name)
                    elif alias.name == ASYNCIO_SHELL_CALL_NAME:
                        asyncio_shell_funcs.add(alias.asname or alias.name)

    # Pass 2: inspect external command calls with enclosing qualified names.
    visitor = _ExternalCommandVisitor(
        rel_path=rel_path,
        allowlist=allowlist,
        dynamic_allowlist=dynamic_allowlist,
        subprocess_aliases=subprocess_aliases,
        subprocess_funcs=subprocess_funcs,
        os_aliases=os_aliases,
        os_funcs=os_funcs,
        os_posix_spawn_funcs=os_posix_spawn_funcs,
        asyncio_aliases=asyncio_aliases,
        asyncio_exec_funcs=asyncio_exec_funcs,
        asyncio_shell_funcs=asyncio_shell_funcs,
    )
    visitor.visit(tree)
    violations.extend(visitor.violations)
    return violations


class ArchitectureInvariantsTest(unittest.TestCase):
    def test_only_allowlisted_modules_import_mcp(self):
        violations = []
        for path in _iter_py_files(SRC_DIR):
            rel = _rel(path)
            if rel in ALLOWED_MCP_IMPORTERS:
                continue
            violations.extend(_find_mcp_imports(path.read_text(encoding='utf-8'), rel))
        self.assertEqual(violations, [], '\n'.join(violations))

    def test_work_item_view_does_not_import_mcp(self):
        rel = _rel(WORK_ITEM_VIEW_PATH)
        violations = _find_mcp_imports(WORK_ITEM_VIEW_PATH.read_text(encoding='utf-8'), rel)
        self.assertEqual(violations, [], '\n'.join(violations))

    def test_adapters_do_not_import_higher_layers(self):
        violations = []
        for path in _iter_py_files(ADAPTERS_DIR):
            rel = _rel(path)
            violations.extend(_find_adapter_boundary_violations(path.read_text(encoding='utf-8'), rel))
        self.assertEqual(violations, [], '\n'.join(violations))

    def test_standalone_scripts_use_stdlib_only(self):
        violations = []
        for rel in STDLIB_ONLY_SCRIPTS:
            path = ROOT / rel
            self.assertTrue(path.is_file(), f'Expected standalone script missing: {rel}')
            violations.extend(_find_non_stdlib_imports(path.read_text(encoding='utf-8'), rel))
        self.assertEqual(violations, [], '\n'.join(violations))

    def test_src_forbids_shell_true(self):
        violations = []
        for path in _iter_py_files(SRC_DIR):
            rel = _rel(path)
            violations.extend(_find_shell_true_calls(path.read_text(encoding='utf-8'), rel))
        self.assertEqual(violations, [], '\n'.join(violations))

    def test_src_direct_git_subprocess_only_in_allowlist(self):
        violations = []
        for path in _iter_py_files(SRC_DIR):
            rel = _rel(path)
            violations.extend(_find_direct_git_subprocess(path.read_text(encoding='utf-8'), rel))
        self.assertEqual(violations, [], '\n'.join(violations))

    def test_detectors_catch_new_violations_with_actionable_messages(self):
        mcp_hits = _find_mcp_imports('from mcp.types import Tool\n', 'src/agent_hub/work_item_view.py')
        self.assertEqual(len(mcp_hits), 1)
        self.assertIn('src/agent_hub/work_item_view.py:1', mcp_hits[0])
        self.assertIn('ALLOWED_MCP_IMPORTERS', mcp_hits[0])

        adapter_hits = _find_adapter_boundary_violations(
            'from .. import service\nimport agent_hub.daemon\nfrom ..mcp_server import run\n',
            'src/agent_hub/adapters/fake.py',
        )
        self.assertEqual(len(adapter_hits), 3)
        self.assertIn('src/agent_hub/adapters/fake.py:1', adapter_hits[0])
        self.assertIn('FORBIDDEN_ADAPTER_MODULES', adapter_hits[0])

        script_hits = _find_non_stdlib_imports(
            'import agent_hub\nfrom httpx import get\n',
            'scripts/check.py',
        )
        self.assertEqual(len(script_hits), 2)
        self.assertIn('scripts/check.py:1', script_hits[0])
        self.assertIn('STDLIB_ONLY_SCRIPTS', script_hits[0])

        shell_hits = _find_shell_true_calls(
            'import subprocess\nsubprocess.run("echo hi", shell=True)\n',
            'src/agent_hub/example.py',
        )
        self.assertEqual(len(shell_hits), 1)
        self.assertIn('src/agent_hub/example.py:2', shell_hits[0])
        self.assertIn('shell=True', shell_hits[0])

        git_hits = _find_direct_git_subprocess(
            'import subprocess\ndef bad():\n    subprocess.run(["git", "status"])\n',
            'src/agent_hub/example.py',
        )
        self.assertEqual(len(git_hits), 1)
        self.assertIn('src/agent_hub/example.py:3', git_hits[0])
        self.assertIn('run_safe_git', git_hits[0])
        self.assertIn('ALLOWED_DIRECT_GIT_SUBPROCESS', git_hits[0])

    def test_direct_git_detector_handles_late_imports_aliases_and_from_imports(self):
        before_import = _find_direct_git_subprocess(
            'def bad():\n    subprocess.run(["git", "status"])\n\nimport subprocess\n',
            'src/agent_hub/late.py',
        )
        self.assertEqual(len(before_import), 1)
        self.assertIn('src/agent_hub/late.py:2', before_import[0])

        aliased_before_import = _find_direct_git_subprocess(
            'def bad():\n    sp.Popen(("git", "diff"))\n\nimport subprocess as sp\n',
            'src/agent_hub/alias.py',
        )
        self.assertEqual(len(aliased_before_import), 1)
        self.assertIn('src/agent_hub/alias.py:2', aliased_before_import[0])

        from_import_before = _find_direct_git_subprocess(
            'def bad():\n    run(["git", "log"])\n\nfrom subprocess import run\n',
            'src/agent_hub/from_import.py',
        )
        self.assertEqual(len(from_import_before), 1)
        self.assertIn('src/agent_hub/from_import.py:2', from_import_before[0])

        from_import_alias_in_func = _find_direct_git_subprocess(
            'def bad():\n    from subprocess import check_output as co\n    co(["git", "rev-parse", "HEAD"])\n',
            'src/agent_hub/local_import.py',
        )
        self.assertEqual(len(from_import_alias_in_func), 1)
        self.assertIn('src/agent_hub/local_import.py:3', from_import_alias_in_func[0])

        os_exec_and_spawn = _find_direct_git_subprocess(
            'import os as _os\n'
            'from os import spawnvp as sp_spawn\n'
            'def bad(argv):\n'
            '    _os.execvp("git", ["git", "status"])\n'
            '    sp_spawn(_os.P_WAIT, "echo", argv)\n',
            'src/agent_hub/os_exec_spawn.py',
        )
        self.assertEqual(len(os_exec_and_spawn), 2)
        self.assertIn('src/agent_hub/os_exec_spawn.py:4', os_exec_and_spawn[0])
        self.assertIn('ALLOWED_DIRECT_GIT_SUBPROCESS', os_exec_and_spawn[0])
        self.assertIn('src/agent_hub/os_exec_spawn.py:5', os_exec_and_spawn[1])
        self.assertIn('ALLOWED_DYNAMIC_COMMANDS', os_exec_and_spawn[1])

    def test_external_command_detector_requires_registration_for_dynamic_argv(self):
        unregistered = _find_direct_git_subprocess(
            'import subprocess\n'
            'class Runner:\n'
            '    def run_cmd(self, argv, tool):\n'
            '        subprocess.run(argv)\n'
            '        subprocess.run([tool, "status"])\n'
            '        subprocess.run(args=self.build())\n'
            '        subprocess.run("echo " + tool)\n',
            'src/agent_hub/dyn.py',
            dynamic_allowlist={},
        )
        self.assertEqual(len(unregistered), 4)
        self.assertIn('src/agent_hub/dyn.py:4', unregistered[0])
        self.assertIn('Runner.run_cmd', unregistered[0])
        self.assertIn('ALLOWED_DYNAMIC_COMMANDS', unregistered[0])
        self.assertIn('src/agent_hub/dyn.py:5', unregistered[1])
        self.assertIn('src/agent_hub/dyn.py:6', unregistered[2])
        self.assertIn('src/agent_hub/dyn.py:7', unregistered[3])

        registered = _find_direct_git_subprocess(
            'import subprocess\n'
            'class Runner:\n'
            '    def run_cmd(self, argv):\n'
            '        subprocess.run(argv)\n',
            'src/agent_hub/dyn.py',
            dynamic_allowlist={
                ('src/agent_hub/dyn.py', 'Runner.run_cmd'): 'verified non-git runner',
            },
        )
        self.assertEqual(registered, [])

        safe_literal_non_git = _find_direct_git_subprocess(
            'import subprocess\n'
            'def ok():\n'
            '    subprocess.run(["echo", "git"])\n'
            '    subprocess.call(args=("ps", "-axo", "pid="))\n',
            'src/agent_hub/safe_lit.py',
            dynamic_allowlist={},
        )
        self.assertEqual(safe_literal_non_git, [])

    def test_direct_git_detector_handles_string_command_runners(self):
        os_system_hit = _find_direct_git_subprocess(
            'import os\ndef bad():\n    os.system("git status")\n',
            'src/agent_hub/os_sys.py',
        )
        self.assertEqual(len(os_system_hit), 1)
        self.assertIn('src/agent_hub/os_sys.py:3', os_system_hit[0])
        self.assertIn('ALLOWED_DIRECT_GIT_SUBPROCESS', os_system_hit[0])

        os_popen_hit = _find_direct_git_subprocess(
            'from os import popen as run_popen\ndef bad():\n    run_popen("  git diff")\n',
            'src/agent_hub/os_pop.py',
        )
        self.assertEqual(len(os_popen_hit), 1)
        self.assertIn('src/agent_hub/os_pop.py:3', os_popen_hit[0])

        getoutput_hit = _find_direct_git_subprocess(
            'import subprocess\nsubprocess.getoutput("git rev-parse HEAD")\n'
            'subprocess.getstatusoutput("git status")\n',
            'src/agent_hub/getout.py',
        )
        self.assertEqual(len(getoutput_hit), 2)
        self.assertIn('src/agent_hub/getout.py:2', getoutput_hit[0])
        self.assertIn('src/agent_hub/getout.py:3', getoutput_hit[1])

        safe_strings = _find_direct_git_subprocess(
            'import os, subprocess\nos.system("github --version")\nsubprocess.getoutput("echo git")\n',
            'src/agent_hub/safe_str.py',
        )
        self.assertEqual(safe_strings, [])

    def test_mcp_detector_handles_dynamic_literal_imports(self):
        importlib_hits = _find_mcp_imports(
            'def bad():\n'
            '    il.import_module("mcp.server.fastmcp")\n'
            '    im(name="mcp")\n'
            'import importlib as il\n'
            'from importlib import import_module as im\n',
            'src/agent_hub/dyn_mcp.py',
        )
        self.assertEqual(len(importlib_hits), 2)
        self.assertIn('src/agent_hub/dyn_mcp.py:2', importlib_hits[0])
        self.assertIn('ALLOWED_MCP_IMPORTERS', importlib_hits[0])
        self.assertIn('src/agent_hub/dyn_mcp.py:3', importlib_hits[1])

        dunder_hits = _find_mcp_imports(
            'import builtins\n__import__("mcp")\nbuiltins.__import__("mcp.types")\n',
            'src/agent_hub/dunder_mcp.py',
        )
        self.assertEqual(len(dunder_hits), 2)
        self.assertIn('src/agent_hub/dunder_mcp.py:2', dunder_hits[0])
        self.assertIn('ALLOWED_MCP_IMPORTERS', dunder_hits[0])
        self.assertIn('src/agent_hub/dunder_mcp.py:3', dunder_hits[1])

        safe_dyn = _find_mcp_imports(
            'import importlib\nimportlib.import_module("json")\n__import__("os")\n',
            'src/agent_hub/safe_dyn.py',
        )
        self.assertEqual(safe_dyn, [])

    def test_direct_git_detector_handles_git_exe_and_absolute_paths(self):
        hits = _find_direct_git_subprocess(
            'import os, subprocess\n'
            'subprocess.run(["/usr/bin/git", "status"])\n'
            'subprocess.run(["git.exe", "diff"])\n'
            'subprocess.run([r"C:\\Program Files\\Git\\bin\\git.exe", "log"])\n'
            'os.system("/usr/local/bin/git status")\n'
            'subprocess.getoutput("git.exe rev-parse HEAD")\n',
            'src/agent_hub/paths.py',
        )
        self.assertEqual(len(hits), 5)
        self.assertIn('src/agent_hub/paths.py:2', hits[0])
        self.assertIn('src/agent_hub/paths.py:3', hits[1])
        self.assertIn('src/agent_hub/paths.py:4', hits[2])
        self.assertIn('src/agent_hub/paths.py:5', hits[3])
        self.assertIn('src/agent_hub/paths.py:6', hits[4])

        safe = _find_direct_git_subprocess(
            'import os, subprocess\n'
            'subprocess.run(["/usr/bin/github", "status"])\n'
            'os.system("echo /usr/bin/git")\n',
            'src/agent_hub/paths_safe.py',
        )
        self.assertEqual(safe, [])

    def test_external_command_detector_handles_posix_spawn(self):
        hits = _find_direct_git_subprocess(
            'import os as _os\n'
            'from os import posix_spawnp as psp\n'
            'def bad(path, argv):\n'
            '    _os.posix_spawn("/usr/bin/git", ["git", "status"], {})\n'
            '    psp("sh", ["git", "diff"], {})\n'
            '    _os.posix_spawn(path, ["echo", "hi"], {})\n'
            '    psp("/bin/echo", argv, {})\n',
            'src/agent_hub/posix_spawn_bad.py',
            dynamic_allowlist={},
        )
        self.assertEqual(len(hits), 4)
        self.assertIn('src/agent_hub/posix_spawn_bad.py:4', hits[0])
        self.assertIn('ALLOWED_DIRECT_GIT_SUBPROCESS', hits[0])
        self.assertIn('src/agent_hub/posix_spawn_bad.py:5', hits[1])
        self.assertIn('ALLOWED_DIRECT_GIT_SUBPROCESS', hits[1])
        self.assertIn('src/agent_hub/posix_spawn_bad.py:6', hits[2])
        self.assertIn('ALLOWED_DYNAMIC_COMMANDS', hits[2])
        self.assertIn('src/agent_hub/posix_spawn_bad.py:7', hits[3])
        self.assertIn('ALLOWED_DYNAMIC_COMMANDS', hits[3])

        safe = _find_direct_git_subprocess(
            'import os\n'
            'from os import posix_spawnp\n'
            'def ok(argv):\n'
            '    os.posix_spawn("/bin/echo", ["echo", "hi"], {})\n'
            '    posix_spawnp("python3", ("python3", "-V"), {})\n'
            '    os.posix_spawn("/bin/echo", argv, {})\n',
            'src/agent_hub/posix_spawn_ok.py',
            dynamic_allowlist={
                ('src/agent_hub/posix_spawn_ok.py', 'ok'): 'verified non-git posix_spawn',
            },
        )
        self.assertEqual(safe, [])

    def test_external_command_detector_handles_asyncio_subprocesses(self):
        hits = _find_direct_git_subprocess(
            'async def bad(prog, cmd):\n'
            '    import asyncio as aio\n'
            '    from asyncio import create_subprocess_exec as cse\n'
            '    await aio.create_subprocess_exec("git", "status")\n'
            '    await cse(prog, "status")\n'
            '    await aio.create_subprocess_shell("  /usr/bin/git diff")\n'
            '    await css(cmd)\n'
            'from asyncio import create_subprocess_shell as css\n',
            'src/agent_hub/asyncio_bad.py',
            dynamic_allowlist={},
        )
        self.assertEqual(len(hits), 4)
        self.assertIn('src/agent_hub/asyncio_bad.py:4', hits[0])
        self.assertIn('ALLOWED_DIRECT_GIT_SUBPROCESS', hits[0])
        self.assertIn('src/agent_hub/asyncio_bad.py:5', hits[1])
        self.assertIn('ALLOWED_DYNAMIC_COMMANDS', hits[1])
        self.assertIn('src/agent_hub/asyncio_bad.py:6', hits[2])
        self.assertIn('ALLOWED_DIRECT_GIT_SUBPROCESS', hits[2])
        self.assertIn('src/agent_hub/asyncio_bad.py:7', hits[3])
        self.assertIn('ALLOWED_DYNAMIC_COMMANDS', hits[3])

        safe = _find_direct_git_subprocess(
            'import asyncio\n'
            'from asyncio import create_subprocess_exec, create_subprocess_shell\n'
            'async def ok(prog):\n'
            '    await asyncio.create_subprocess_exec("echo", "hi")\n'
            '    await create_subprocess_shell("echo git")\n'
            '    await create_subprocess_exec(prog, "--version")\n',
            'src/agent_hub/asyncio_ok.py',
            dynamic_allowlist={
                ('src/agent_hub/asyncio_ok.py', 'ok'): 'verified non-git asyncio command',
            },
        )
        self.assertEqual(safe, [])

    def test_external_command_detector_handles_subprocess_executable_kwarg(self):
        hits = _find_direct_git_subprocess(
            'import subprocess\n'
            'def bad(exe):\n'
            '    subprocess.run(["echo", "hi"], executable="/usr/bin/git")\n'
            '    subprocess.Popen(["echo", "hi"], executable=exe)\n'
            '    subprocess.run(["git", "status"], executable="/bin/echo")\n',
            'src/agent_hub/exe_bad.py',
            dynamic_allowlist={},
        )
        self.assertEqual(len(hits), 3)
        self.assertIn('src/agent_hub/exe_bad.py:3', hits[0])
        self.assertIn('ALLOWED_DIRECT_GIT_SUBPROCESS', hits[0])
        self.assertIn('src/agent_hub/exe_bad.py:4', hits[1])
        self.assertIn('ALLOWED_DYNAMIC_COMMANDS', hits[1])
        self.assertIn('src/agent_hub/exe_bad.py:5', hits[2])
        self.assertIn('ALLOWED_DIRECT_GIT_SUBPROCESS', hits[2])

        safe = _find_direct_git_subprocess(
            'import subprocess\n'
            'def ok(exe):\n'
            '    subprocess.run(["echo", "hi"], executable="/bin/echo")\n'
            '    subprocess.run(["echo", "hi"], executable=None)\n'
            '    subprocess.run(["echo", "hi"], executable=exe)\n',
            'src/agent_hub/exe_ok.py',
            dynamic_allowlist={
                ('src/agent_hub/exe_ok.py', 'ok'): 'verified non-git executable override',
            },
        )
        self.assertEqual(safe, [])

    def test_external_command_detector_rejects_wildcard_imports(self):
        hits = _find_direct_git_subprocess(
            'from subprocess import *\n'
            'def inner():\n'
            '    from asyncio import *\n',
            'src/agent_hub/wildcard.py',
        )
        self.assertEqual(len(hits), 2)
        self.assertIn('src/agent_hub/wildcard.py:1', hits[0])
        self.assertIn('explicit imports', hits[0])
        self.assertIn('src/agent_hub/wildcard.py:3', hits[1])
        self.assertIn('explicit imports', hits[1])

        safe = _find_direct_git_subprocess(
            'from subprocess import DEVNULL, PIPE\n'
            'from asyncio import sleep\n',
            'src/agent_hub/explicit.py',
        )
        self.assertEqual(safe, [])


if __name__ == '__main__':
    unittest.main()
