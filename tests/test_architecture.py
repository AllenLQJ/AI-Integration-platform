"""Static AST architecture tests for Agent Hub invariants.

Parses source files with `ast` without importing any module under test.

Threat model:
- These tests guard against *accidental* invariant/boundary violations by
  executors and developers. They do not promise to block deliberate evasion
  (such as runtime string concatenation, `getattr`, `exec`/`eval`, or callback
  indirection).

Coverage:
- Two-pass import/alias collection (module-level and inside functions) before
  inspecting call sites, so functions defined above imports or using aliases /
  from-imports are still checked.
- Flow-sensitive constant propagation at both module level and inside functions:
  statements are traversed in order, RHS expressions are resolved into abstract
  values at assignment time (so later rebinding of a variable does not affect
  previously built commands), and `if`/`for`/`while`/`try` branches copy
  bindings on entry and merge assigned names into sets of possible values on
  exit (matching if any possible value invokes git; unknown values do not match
  and do not cause false positives).
- Literal executable basenames `git` and `git.exe` (including absolute POSIX or
  Windows paths such as `/usr/bin/git` or `C:\\Git\\bin\\git.exe`) in argv
  sequences and string-command runners (`os.system`, `os.popen`,
  `subprocess.getoutput`, `subprocess.getstatusoutput`, and string argv in
  `subprocess.*`).
- Dynamic `mcp` imports via `importlib.import_module('mcp...')` and
  `__import__('mcp...')` when given literal string arguments.

Known static-analysis limitations (cannot be reliably decided without running
the code):
- Runtime string/argv construction or mutation (concatenation such as
  `'g' + 'it'`, f-strings, `.format()`, `shlex.split(...)`, `shutil.which('git')`,
  `cmd.append(...)`, subscript mutation, or cross-function/cross-module data flow).
- Dynamic attribute lookup or indirection (`getattr(subprocess, 'run')`,
  `getattr(importlib, 'import_module')`, passing `subprocess.run` through
  callbacks/variables, `exec`/`eval`).
- Non-literal arguments to `importlib.import_module(...)` / `__import__(...)`,
  or `shell=...` when the value is not a literal `True`.
- Non-standard executable wrappers/symlinks or prefixed shell invocations
  (e.g., `env git status` or `git-wrapper`).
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

_FIRST_CMD_TOKEN_RE = re.compile(r'^\s*(?:"([^"]+)"|\'([^\']+)\'|([^\s;&|]+))')

_AbstractVal = tuple[str, str]
_Env = dict[str, set[_AbstractVal]]
_UNKNOWN: _AbstractVal = ('unknown', '')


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


def _is_git_executable(token: str) -> bool:
    base = token.rsplit('/', 1)[-1].rsplit('\\', 1)[-1].lower()
    return base in ('git', 'git.exe')


def _command_string_starts_with_git(cmd: str) -> bool:
    match = _FIRST_CMD_TOKEN_RE.match(cmd)
    if not match:
        return False
    token = match.group(1) or match.group(2) or match.group(3)
    return _is_git_executable(token)


def _copy_env(env: _Env) -> _Env:
    return {k: set(v) for k, v in env.items()}


def _merge_envs(envs: list[_Env]) -> _Env:
    merged: _Env = {}
    all_keys: set[str] = set()
    for env in envs:
        all_keys.update(env)
    for key in all_keys:
        combined: set[_AbstractVal] = set()
        for env in envs:
            if key in env:
                combined.update(env[key])
            else:
                combined.add(_UNKNOWN)
        merged[key] = combined
    return merged


def _bind_target_unknown(target: ast.AST, env: _Env) -> None:
    if isinstance(target, ast.Name):
        env[target.id] = {_UNKNOWN}
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _bind_target_unknown(elt, env)
    elif isinstance(target, ast.Starred):
        _bind_target_unknown(target.value, env)


class _DirectGitSubprocessVisitor(ast.NodeVisitor):
    def __init__(
        self,
        rel_path: str,
        allowlist: frozenset[tuple[str, str]],
        subprocess_aliases: set[str],
        subprocess_funcs: set[str],
        os_aliases: set[str],
        os_funcs: set[str],
    ):
        self.rel_path = rel_path
        self.allowlist = allowlist
        self.scope_stack: list[str] = []
        self.env_stack: list[_Env] = [{}]
        self.subprocess_aliases = subprocess_aliases
        self.subprocess_funcs = subprocess_funcs
        self.os_aliases = os_aliases
        self.os_funcs = os_funcs
        self.violations: list[str] = []

    def _visit_stmts(self, stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            self.visit(stmt)

    def visit_Module(self, node: ast.Module):
        self._visit_stmts(node.body)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        for default in node.args.defaults:
            self.visit(default)
        for default in node.args.kw_defaults:
            if default is not None:
                self.visit(default)

        local_env: _Env = {}
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            local_env[arg.arg] = {_UNKNOWN}
        if node.args.vararg is not None:
            local_env[node.args.vararg.arg] = {_UNKNOWN}
        if node.args.kwarg is not None:
            local_env[node.args.kwarg.arg] = {_UNKNOWN}

        self.scope_stack.append(node.name)
        self.env_stack.append(local_env)
        self._visit_stmts(node.body)
        self.env_stack.pop()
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
        self.env_stack.append({})
        self._visit_stmts(node.body)
        self.env_stack.pop()

    def visit_If(self, node: ast.If):
        self.visit(node.test)
        base = _copy_env(self.env_stack[-1])

        self.env_stack[-1] = _copy_env(base)
        self._visit_stmts(node.body)
        then_env = self.env_stack[-1]

        if node.orelse:
            self.env_stack[-1] = _copy_env(base)
            self._visit_stmts(node.orelse)
            else_env = self.env_stack[-1]
        else:
            else_env = base

        self.env_stack[-1] = _merge_envs([then_env, else_env])

    def _visit_for(self, node: ast.For | ast.AsyncFor) -> None:
        self.visit(node.iter)
        base = _copy_env(self.env_stack[-1])

        body_env = _copy_env(base)
        _bind_target_unknown(node.target, body_env)
        self.env_stack[-1] = body_env
        self._visit_stmts(node.body)
        body_env = self.env_stack[-1]

        branch_envs = [base, body_env]
        if node.orelse:
            self.env_stack[-1] = _merge_envs([base, body_env])
            self._visit_stmts(node.orelse)
            branch_envs.append(self.env_stack[-1])

        self.env_stack[-1] = _merge_envs(branch_envs)

    def visit_For(self, node: ast.For):
        self._visit_for(node)

    def visit_AsyncFor(self, node: ast.AsyncFor):
        self._visit_for(node)

    def visit_While(self, node: ast.While):
        self.visit(node.test)
        base = _copy_env(self.env_stack[-1])

        self.env_stack[-1] = _copy_env(base)
        self._visit_stmts(node.body)
        body_env = self.env_stack[-1]

        branch_envs = [base, body_env]
        if node.orelse:
            self.env_stack[-1] = _merge_envs([base, body_env])
            self._visit_stmts(node.orelse)
            branch_envs.append(self.env_stack[-1])

        self.env_stack[-1] = _merge_envs(branch_envs)

    def _visit_try(self, node: ast.Try | ast.TryStar) -> None:
        base = _copy_env(self.env_stack[-1])

        self.env_stack[-1] = _copy_env(base)
        self._visit_stmts(node.body)
        body_env = self.env_stack[-1]

        branch_envs: list[_Env] = []
        if node.orelse:
            self.env_stack[-1] = _copy_env(body_env)
            self._visit_stmts(node.orelse)
            branch_envs.append(self.env_stack[-1])
        else:
            branch_envs.append(body_env)

        handler_entry = _merge_envs([base, body_env])
        for handler in node.handlers:
            handler_env = _copy_env(handler_entry)
            self.env_stack[-1] = handler_env
            if handler.type is not None:
                self.visit(handler.type)
            if handler.name:
                self.env_stack[-1][handler.name] = {_UNKNOWN}
            self._visit_stmts(handler.body)
            branch_envs.append(self.env_stack[-1])

        self.env_stack[-1] = _merge_envs(branch_envs)
        if node.finalbody:
            self._visit_stmts(node.finalbody)

    def visit_Try(self, node: ast.Try):
        self._visit_try(node)

    def visit_TryStar(self, node: ast.TryStar):
        self._visit_try(node)

    def _visit_with(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                _bind_target_unknown(item.optional_vars, self.env_stack[-1])
        self._visit_stmts(node.body)

    def visit_With(self, node: ast.With):
        self._visit_with(node)

    def visit_AsyncWith(self, node: ast.AsyncWith):
        self._visit_with(node)

    def _assign_target(self, target: ast.expr, value_node: ast.expr, vals: set[_AbstractVal]) -> None:
        if isinstance(target, ast.Name):
            self.env_stack[-1][target.id] = set(vals)
        elif isinstance(target, (ast.Tuple, ast.List)):
            if (
                isinstance(value_node, (ast.Tuple, ast.List))
                and len(target.elts) == len(value_node.elts)
                and not any(isinstance(e, ast.Starred) for e in target.elts)
                and not any(isinstance(e, ast.Starred) for e in value_node.elts)
            ):
                for t_elt, v_elt in zip(target.elts, value_node.elts):
                    self._assign_target(t_elt, v_elt, self._eval_expr(v_elt))
            else:
                _bind_target_unknown(target, self.env_stack[-1])
        else:
            self.visit(target)

    def visit_Assign(self, node: ast.Assign):
        self.visit(node.value)
        vals = self._eval_expr(node.value)
        for target in node.targets:
            self._assign_target(target, node.value, vals)

    def visit_AnnAssign(self, node: ast.AnnAssign):
        if node.value is not None:
            self.visit(node.value)
            vals = self._eval_expr(node.value)
            self._assign_target(node.target, node.value, vals)

    def visit_AugAssign(self, node: ast.AugAssign):
        self.visit(node.value)
        _bind_target_unknown(node.target, self.env_stack[-1])

    def visit_Delete(self, node: ast.Delete):
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.env_stack[-1].pop(target.id, None)

    def visit_NamedExpr(self, node: ast.NamedExpr):
        self.visit(node.value)
        self.env_stack[-1][node.target.id] = set(self._eval_expr(node.value))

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

    def _eval_expr(self, expr: ast.expr) -> set[_AbstractVal]:
        if isinstance(expr, ast.Constant):
            if isinstance(expr.value, str):
                return {('str', expr.value)}
            return {_UNKNOWN}
        if isinstance(expr, ast.Name):
            for env in reversed(self.env_stack):
                if expr.id in env:
                    return set(env[expr.id])
            return {_UNKNOWN}
        if isinstance(expr, ast.NamedExpr):
            return self._eval_expr(expr.value)
        if isinstance(expr, (ast.List, ast.Tuple)):
            if not expr.elts:
                return {_UNKNOWN}
            first = expr.elts[0]
            if isinstance(first, ast.Starred):
                star_vals = self._eval_expr(first.value)
                out = {v for v in star_vals if v[0] == 'argv0'}
                return out or {_UNKNOWN}
            first_vals = self._eval_expr(first)
            out: set[_AbstractVal] = set()
            for kind, val in first_vals:
                if kind == 'str':
                    out.add(('argv0', val))
                else:
                    out.add(_UNKNOWN)
            return out or {_UNKNOWN}
        return {_UNKNOWN}

    def _command_invokes_git(self, node: ast.Call) -> bool:
        cmd = node.args[0] if node.args else None
        if cmd is None:
            for kw in node.keywords:
                if kw.arg in ('args', 'cmd', 'command'):
                    cmd = kw.value
                    break
        if cmd is None:
            return False
        for kind, val in self._eval_expr(cmd):
            if kind == 'argv0' and _is_git_executable(val):
                return True
            if kind == 'str' and _command_string_starts_with_git(val):
                return True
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
    # before inspecting any calls.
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

    # Pass 2: traverse statements in order with flow-sensitive bindings.
    visitor = _DirectGitSubprocessVisitor(
        rel_path=rel_path,
        allowlist=allowlist,
        subprocess_aliases=subprocess_aliases,
        subprocess_funcs=subprocess_funcs,
        os_aliases=os_aliases,
        os_funcs=os_funcs,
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

    def test_direct_git_detector_evaluates_rhs_at_assignment_time(self):
        rebound_after_build = _find_direct_git_subprocess(
            'import subprocess\n'
            'def bad():\n'
            '    tool = "git"\n'
            '    cmd = [tool, "status"]\n'
            '    tool = "echo"\n'
            '    subprocess.run(cmd)\n',
            'src/agent_hub/rebind_after.py',
        )
        self.assertEqual(len(rebound_after_build), 1)
        self.assertIn('src/agent_hub/rebind_after.py:6', rebound_after_build[0])

        safe_rebound_later = _find_direct_git_subprocess(
            'import subprocess\n'
            'def ok():\n'
            '    tool = "echo"\n'
            '    cmd = [tool, "status"]\n'
            '    tool = "git"\n'
            '    subprocess.run(cmd)\n',
            'src/agent_hub/rebind_safe.py',
        )
        self.assertEqual(safe_rebound_later, [])

    def test_direct_git_detector_module_level_order_and_branch_merging(self):
        module_rebind_hit_then_safe = _find_direct_git_subprocess(
            'import subprocess\n'
            'CMD = ["git", "status"]\n'
            'subprocess.run(CMD)\n'
            'CMD = ["echo", "hi"]\n'
            'subprocess.run(CMD)\n',
            'src/agent_hub/mod_order.py',
        )
        self.assertEqual(len(module_rebind_hit_then_safe), 1)
        self.assertIn('src/agent_hub/mod_order.py:3', module_rebind_hit_then_safe[0])

        module_rebind_safe_then_git = _find_direct_git_subprocess(
            'import subprocess\n'
            'CMD = ["echo", "hi"]\n'
            'subprocess.run(CMD)\n'
            'CMD = ["git", "status"]\n',
            'src/agent_hub/mod_safe_first.py',
        )
        self.assertEqual(module_rebind_safe_then_git, [])

        branch_possible_values = _find_direct_git_subprocess(
            'import subprocess\n'
            'def check_if(cond):\n'
            '    if cond:\n'
            '        tool = "git"\n'
            '    else:\n'
            '        tool = "echo"\n'
            '    subprocess.run([tool, "status"])\n'
            'def check_for(items):\n'
            '    tool = "echo"\n'
            '    for _ in items:\n'
            '        tool = "git"\n'
            '    subprocess.run([tool, "status"])\n'
            'def check_while(cond):\n'
            '    cmd = ["echo", "hi"]\n'
            '    while cond:\n'
            '        cmd = ["git", "diff"]\n'
            '    subprocess.run(cmd)\n'
            'def check_try():\n'
            '    try:\n'
            '        cmd = ["git", "log"]\n'
            '    except RuntimeError:\n'
            '        cmd = ["echo", "fallback"]\n'
            '    subprocess.run(cmd)\n',
            'src/agent_hub/branches.py',
        )
        self.assertEqual(len(branch_possible_values), 4)
        self.assertIn('src/agent_hub/branches.py:7', branch_possible_values[0])
        self.assertIn('src/agent_hub/branches.py:12', branch_possible_values[1])
        self.assertIn('src/agent_hub/branches.py:17', branch_possible_values[2])
        self.assertIn('src/agent_hub/branches.py:23', branch_possible_values[3])

        overwritten_and_unknown = _find_direct_git_subprocess(
            'import subprocess\n'
            'GIT = "git"\n'
            'def overwritten(cond):\n'
            '    tool = "git"\n'
            '    if cond:\n'
            '        tool = "echo"\n'
            '    else:\n'
            '        tool = "ls"\n'
            '    subprocess.run([tool, "status"])\n'
            'def unknown_only(get_tool):\n'
            '    tool = "git"\n'
            '    tool = get_tool()\n'
            '    subprocess.run([tool, "status"])\n'
            'def param_shadows(GIT):\n'
            '    subprocess.run([GIT, "status"])\n'
            'def finally_overrides():\n'
            '    try:\n'
            '        cmd = ["git", "status"]\n'
            '    except Exception:\n'
            '        cmd = ["echo", "err"]\n'
            '    finally:\n'
            '        cmd = ["echo", "done"]\n'
            '    subprocess.run(cmd)\n',
            'src/agent_hub/no_fp.py',
        )
        self.assertEqual(overwritten_and_unknown, [])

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


if __name__ == '__main__':
    unittest.main()
