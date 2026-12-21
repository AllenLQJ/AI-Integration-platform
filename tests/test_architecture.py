"""Static AST architecture tests for Agent Hub invariants.

Parses source files with `ast` without importing any module under test.
"""
import ast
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
})


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _parse_tree(source: str, filename: str) -> ast.AST:
    return ast.parse(source, filename=filename)


def _iter_py_files(directory: Path):
    return sorted(directory.rglob('*.py'))


def _find_mcp_imports(source: str, rel_path: str) -> list[str]:
    tree = _parse_tree(source, rel_path)
    violations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'mcp' or alias.name.startswith('mcp.'):
                    violations.append(
                        f'{rel_path}:{node.lineno}: forbidden import `{alias.name}` '
                        f'(keep `mcp` SDK usage inside src/agent_hub/mcp_server.py; '
                        f'if a new entrypoint truly requires it, register it in '
                        f'ALLOWED_MCP_IMPORTERS in tests/test_architecture.py)'
                    )
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ''
            if node.level == 0 and (mod == 'mcp' or mod.startswith('mcp.')):
                violations.append(
                    f'{rel_path}:{node.lineno}: forbidden import from `{mod}` '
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


class _DirectGitSubprocessVisitor(ast.NodeVisitor):
    def __init__(self, rel_path: str, allowlist: frozenset[tuple[str, str]]):
        self.rel_path = rel_path
        self.allowlist = allowlist
        self.scope_stack: list[str] = []
        self.subprocess_aliases: set[str] = {'subprocess'}
        self.subprocess_funcs: set[str] = set()
        self.violations: list[str] = []

    def visit_Import(self, node: ast.Import):
        for alias in node.names:
            if alias.name == 'subprocess':
                self.subprocess_aliases.add(alias.asname or 'subprocess')

    def visit_ImportFrom(self, node: ast.ImportFrom):
        if node.level == 0 and node.module == 'subprocess':
            for alias in node.names:
                if alias.name in SUBPROCESS_CALL_NAMES:
                    self.subprocess_funcs.add(alias.asname or alias.name)

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self.scope_stack.append(node.name)
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        self.scope_stack.append(node.name)
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_Call(self, node: ast.Call):
        if self._is_subprocess_call(node) and self._argv0_is_git(node):
            enclosing = self.scope_stack[-1] if self.scope_stack else '<module>'
            if (self.rel_path, enclosing) not in self.allowlist:
                self.violations.append(
                    f'{self.rel_path}:{node.lineno} (in {enclosing}): direct subprocess call with "git" as argv[0] '
                    f'(use run_safe_git / popen_safe_git / git from agent_hub.workspaces instead; '
                    f'if a low-level git wrapper truly requires direct subprocess invocation, register '
                    f'({self.rel_path!r}, {enclosing!r}) in ALLOWED_DIRECT_GIT_SUBPROCESS in tests/test_architecture.py)'
                )
        self.generic_visit(node)

    def _is_subprocess_call(self, node: ast.Call) -> bool:
        if isinstance(node.func, ast.Attribute):
            return (
                isinstance(node.func.value, ast.Name)
                and node.func.value.id in self.subprocess_aliases
                and node.func.attr in SUBPROCESS_CALL_NAMES
            )
        if isinstance(node.func, ast.Name):
            return node.func.id in self.subprocess_funcs
        return False

    @staticmethod
    def _argv0_is_git(node: ast.Call) -> bool:
        cmd = node.args[0] if node.args else None
        if cmd is None:
            for kw in node.keywords:
                if kw.arg == 'args':
                    cmd = kw.value
                    break
        if isinstance(cmd, (ast.List, ast.Tuple)) and cmd.elts:
            first = cmd.elts[0]
            return isinstance(first, ast.Constant) and first.value == 'git'
        return False


def _find_direct_git_subprocess(
    source: str,
    rel_path: str,
    allowlist: frozenset[tuple[str, str]] = ALLOWED_DIRECT_GIT_SUBPROCESS,
) -> list[str]:
    tree = _parse_tree(source, rel_path)
    visitor = _DirectGitSubprocessVisitor(rel_path, allowlist)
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


if __name__ == '__main__':
    unittest.main()
