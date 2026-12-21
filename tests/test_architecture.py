"""Static AST architecture tests for Agent Hub invariants.

Parses source files with `ast` without importing any module under test.

Coverage:
- Two-pass import/alias collection (module-level and inside functions) before
  inspecting call sites, so functions defined above imports or using aliases /
  from-imports are still checked.
- Simple constant propagation for module-level constants and same-function
  local variable assignments (strings, lists, and tuples) used as argv or
  command strings.
- String-command runners (`os.system`, `os.popen`, `subprocess.getoutput`,
  `subprocess.getstatusoutput`, and string argv in `subprocess.*`) whose
  command string starts with `git`.
- Dynamic `mcp` imports via `importlib.import_module('mcp...')` and
  `__import__('mcp...')` when given literal string arguments.

Known static-analysis limitations (cannot be reliably decided without running
the code):
- Runtime string/argv construction or mutation (concatenation such as
  `'g' + 'it'`, f-strings, `.format()`, `shlex.split(...)`, `cmd.append(...)`,
  or cross-function/cross-module data flow).
- Dynamic attribute lookup or indirection (`getattr(subprocess, 'run')`,
  `getattr(importlib, 'import_module')`, passing `subprocess.run` through
  callbacks/variables, `exec`/`eval`).
- Non-literal arguments to `importlib.import_module(...)` / `__import__(...)`,
  or `shell=...` when the value is not a literal `True`.
- Explicit executable paths such as `/usr/bin/git` or `shutil.which('git')`.
"""
import ast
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
    'scripts/batch.py',
    'scripts/check.py',
    'scripts/sync_skills.py',
)

# Direct subprocess calls with "git" as argv[0] are allowed only inside the
# low-level git config probing helpers in workspaces.py.
ALLOWED_DIRECT_GIT_SUBPROCESS = frozenset({
    ('src/agent_hub/workspaces.py', '_read_user_eol_config'),
    ('src/agent_hub/workspaces.py', '_filter_disable_config'),
})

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

_GIT_CMD_RE = re.compile(r'^\s*git(?:\s|$|[;&|])')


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


def _command_string_starts_with_git(cmd: str) -> bool:
    return bool(_GIT_CMD_RE.match(cmd))


def _collect_module_bindings(stmts: list[ast.stmt], bindings: dict[str, ast.expr]) -> None:
    """Collect simple module-level constant bindings without entering defs/classes."""
    for stmt in stmts:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    bindings[target.id] = stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.value is not None:
                bindings[stmt.target.id] = stmt.value
        elif isinstance(stmt, (ast.If, ast.Try, ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)):
            for attr in ('body', 'orelse', 'finalbody'):
                branch = getattr(stmt, attr, None)
                if branch:
                    _collect_module_bindings(branch, bindings)
            for handler in getattr(stmt, 'handlers', ()):
                _collect_module_bindings(handler.body, bindings)


class _DirectGitSubprocessVisitor(ast.NodeVisitor):
    def __init__(
        self,
        rel_path: str,
        allowlist: frozenset[tuple[str, str]],
        subprocess_aliases: set[str],
        subprocess_funcs: set[str],
        os_aliases: set[str],
        os_funcs: set[str],
        module_bindings: dict[str, ast.expr],
    ):
        self.rel_path = rel_path
        self.allowlist = allowlist
        self.scope_stack: list[str] = []
        self.env_stack: list[dict[str, ast.expr]] = [module_bindings]
        self.subprocess_aliases = subprocess_aliases
        self.subprocess_funcs = subprocess_funcs
        self.os_aliases = os_aliases
        self.os_funcs = os_funcs
        self.violations: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self.scope_stack.append(node.name)
        self.env_stack.append({})
        self.generic_visit(node)
        self.env_stack.pop()
        self.scope_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        self.scope_stack.append(node.name)
        self.env_stack.append({})
        self.generic_visit(node)
        self.env_stack.pop()
        self.scope_stack.pop()

    def visit_Assign(self, node: ast.Assign):
        self.generic_visit(node)
        if len(self.env_stack) > 1:
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self.env_stack[-1][target.id] = node.value

    def visit_AnnAssign(self, node: ast.AnnAssign):
        self.generic_visit(node)
        if len(self.env_stack) > 1 and isinstance(node.target, ast.Name) and node.value is not None:
            self.env_stack[-1][node.target.id] = node.value

    def visit_Call(self, node: ast.Call):
        if self._is_git_runner_call(node) and self._command_invokes_git(node):
            enclosing = self.scope_stack[-1] if self.scope_stack else '<module>'
            if (self.rel_path, enclosing) not in self.allowlist:
                self.violations.append(
                    f'{self.rel_path}:{node.lineno} (in {enclosing}): direct subprocess/shell call invoking "git" '
                    f'(use run_safe_git / popen_safe_git / git from agent_hub.workspaces instead; '
                    f'if a low-level git wrapper truly requires direct subprocess invocation, register '
                    f'({self.rel_path!r}, {enclosing!r}) in ALLOWED_DIRECT_GIT_SUBPROCESS in tests/test_architecture.py)'
                )
        self.generic_visit(node)

    def _is_git_runner_call(self, node: ast.Call) -> bool:
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            base = node.func.value.id
            attr = node.func.attr
            if base in self.subprocess_aliases and attr in SUBPROCESS_CALL_NAMES:
                return True
            if base in self.os_aliases and attr in OS_SHELL_CALL_NAMES:
                return True
            return False
        if isinstance(node.func, ast.Name):
            return node.func.id in self.subprocess_funcs or node.func.id in self.os_funcs
        return False

    def _resolve_expr(self, expr: ast.expr, seen: frozenset[str] = frozenset()) -> ast.expr:
        if isinstance(expr, ast.Name) and expr.id not in seen:
            for env in reversed(self.env_stack):
                if expr.id in env:
                    return self._resolve_expr(env[expr.id], seen | {expr.id})
        return expr

    def _command_invokes_git(self, node: ast.Call) -> bool:
        cmd = node.args[0] if node.args else None
        if cmd is None:
            for kw in node.keywords:
                if kw.arg in ('args', 'cmd', 'command'):
                    cmd = kw.value
                    break
        if cmd is None:
            return False
        resolved = self._resolve_expr(cmd)
        if isinstance(resolved, (ast.List, ast.Tuple)) and resolved.elts:
            first = self._resolve_expr(resolved.elts[0])
            return isinstance(first, ast.Constant) and first.value == 'git'
        if isinstance(resolved, ast.Constant) and isinstance(resolved.value, str):
            return _command_string_starts_with_git(resolved.value)
        return False


def _find_direct_git_subprocess(
    source: str,
    rel_path: str,
    allowlist: frozenset[tuple[str, str]] = ALLOWED_DIRECT_GIT_SUBPROCESS,
) -> list[str]:
    tree = _parse_tree(source, rel_path)
    subprocess_aliases: set[str] = {'subprocess'}
    subprocess_funcs: set[str] = set()
    os_aliases: set[str] = {'os'}
    os_funcs: set[str] = set()

    # Pass 1: collect all import aliases (module-level and inside functions)
    # and module-level constant bindings before inspecting any calls.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'subprocess':
                    subprocess_aliases.add(alias.asname or 'subprocess')
                elif alias.name == 'os':
                    os_aliases.add(alias.asname or 'os')
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == 'subprocess':
                for alias in node.names:
                    if alias.name in SUBPROCESS_CALL_NAMES:
                        subprocess_funcs.add(alias.asname or alias.name)
            elif node.module == 'os':
                for alias in node.names:
                    if alias.name in OS_SHELL_CALL_NAMES:
                        os_funcs.add(alias.asname or alias.name)

    module_bindings: dict[str, ast.expr] = {}
    if isinstance(tree, ast.Module):
        _collect_module_bindings(tree.body, module_bindings)

    # Pass 2: traverse call nodes with collected aliases and constant bindings.
    visitor = _DirectGitSubprocessVisitor(
        rel_path=rel_path,
        allowlist=allowlist,
        subprocess_aliases=subprocess_aliases,
        subprocess_funcs=subprocess_funcs,
        os_aliases=os_aliases,
        os_funcs=os_funcs,
        module_bindings=module_bindings,
    )
    visitor.visit(tree)
    return visitor.violations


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

    def test_direct_git_detector_handles_constant_propagation_for_argv(self):
        module_const_elem = _find_direct_git_subprocess(
            'import subprocess\nGIT = "git"\ndef bad():\n    subprocess.run([GIT, "status"])\n',
            'src/agent_hub/const_elem.py',
        )
        self.assertEqual(len(module_const_elem), 1)
        self.assertIn('src/agent_hub/const_elem.py:4', module_const_elem[0])

        module_const_list = _find_direct_git_subprocess(
            'import subprocess\nCMD = ["git", "status"]\ndef bad():\n    subprocess.run(CMD)\n',
            'src/agent_hub/const_list.py',
        )
        self.assertEqual(len(module_const_list), 1)
        self.assertIn('src/agent_hub/const_list.py:4', module_const_list[0])

        local_var_list_and_tuple = _find_direct_git_subprocess(
            'import subprocess\n'
            'def bad():\n'
            '    git_bin = "git"\n'
            '    cmd: list[str] = [git_bin, "status"]\n'
            '    subprocess.run(cmd)\n'
            '    tup = ("git", "diff")\n'
            '    subprocess.call(args=tup)\n',
            'src/agent_hub/local_const.py',
        )
        self.assertEqual(len(local_var_list_and_tuple), 2)
        self.assertIn('src/agent_hub/local_const.py:5', local_var_list_and_tuple[0])
        self.assertIn('src/agent_hub/local_const.py:7', local_var_list_and_tuple[1])

        safe_non_git = _find_direct_git_subprocess(
            'import subprocess\nCMD = ["echo", "git"]\nsubprocess.run(CMD)\n',
            'src/agent_hub/safe.py',
        )
        self.assertEqual(safe_non_git, [])

    def test_direct_git_detector_handles_string_command_runners(self):
        os_system_hit = _find_direct_git_subprocess(
            'import os\ndef bad():\n    os.system("git status")\n',
            'src/agent_hub/os_sys.py',
        )
        self.assertEqual(len(os_system_hit), 1)
        self.assertIn('src/agent_hub/os_sys.py:3', os_system_hit[0])

        os_popen_hit = _find_direct_git_subprocess(
            'from os import popen as run_popen\ndef bad():\n    cmd = "  git diff"\n    run_popen(cmd)\n',
            'src/agent_hub/os_pop.py',
        )
        self.assertEqual(len(os_popen_hit), 1)
        self.assertIn('src/agent_hub/os_pop.py:4', os_popen_hit[0])

        getoutput_hit = _find_direct_git_subprocess(
            'import subprocess\nCMD = "git rev-parse HEAD"\nsubprocess.getoutput(CMD)\n'
            'subprocess.getstatusoutput("git status")\n',
            'src/agent_hub/getout.py',
        )
        self.assertEqual(len(getoutput_hit), 2)
        self.assertIn('src/agent_hub/getout.py:3', getoutput_hit[0])
        self.assertIn('src/agent_hub/getout.py:4', getoutput_hit[1])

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


if __name__ == '__main__':
    unittest.main()
