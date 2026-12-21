"""Read-only repository and runtime data-dir engineering inspection tool.

Usage:
    python scripts/inspect_repo.py [--repo .] [--data-dir ~/.agent-hub]
                                   [--only docs,dup,coverage,config,workspace]
                                   [--coverage] [--json]

Exit codes:
    0: No findings
    1: Findings / suggestions reported (not an execution failure)
    2: Runtime error
"""
from __future__ import annotations

import argparse
import ast
import difflib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

import tomllib

ALL_CATEGORIES = ('docs', 'dup', 'coverage', 'config', 'workspace')
TERMINAL_STATES = frozenset({
    'succeeded', 'failed', 'timed_out', 'cancelled', 'interrupted', 'delivery_unknown',
})
DEFAULT_STALE_TASK_SECONDS = 24 * 3600
DEFAULT_STALE_WORKTREE_SECONDS = 7 * 24 * 3600
DEFAULT_DUP_THRESHOLD = 0.88


@dataclass
class Finding:
    category: str
    finding: str
    evidence: str
    suggestion: str
    severity: str  # 'high' | 'medium' | 'low' | 'info'


def _tool_bin(name: str) -> str | None:
    """Locate an external CLI tool next to sys.executable first, then PATH."""
    for base in (Path(sys.executable).parent, Path(sys.executable).resolve().parent):
        candidate = base / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which(name)


def _run_cmd(argv: list[str], cwd: Path, env: dict[str, str] | None = None,
             timeout: int = 120) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        argv,
        cwd=str(cwd),
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _parse_ast(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None


def _iter_py_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return sorted(p for p in root.rglob('*.py') if '__pycache__' not in p.parts)


# ---------------------------------------------------------------------------
# 1. Docs vs Code consistency
# ---------------------------------------------------------------------------

_PATH_PREFIXES = ('src/', 'scripts/', 'tests/', 'docs/', 'skills/', '.agents/', '.github/', 'examples/')
_PATH_EXACT = {'README.md', 'README.zh-CN.md', 'pyproject.toml', 'config.example.json', 'AGENTS.md', 'MANIFEST.in'}
_EXT_RE = re.compile(r'\.(?:py|md|json|toml|mjs|html|css|sh|ya?ml)$')
_SYMBOL_RE = re.compile(r'\b(agent_hub(?:\.[A-Za-z_][A-Za-z0-9_]*){1,5})\b')
_BACKTICK_RE = re.compile(r'`([^`\n]+)`')
_GENERATED_PATH_HINT_RE = re.compile(r'(?:scaffold|template|templates|初始化|模板|待生成|生成)', re.IGNORECASE)


def _collect_doc_files(repo: Path) -> list[Path]:
    files: list[Path] = []
    for p in sorted(repo.glob('README*.md')):
        if p.is_file():
            files.append(p)
    for sub in ('docs', 'skills'):
        base = repo / sub
        if base.is_dir():
            files.extend(sorted(p for p in base.rglob('*.md') if p.is_file()))
    agents_md = repo / 'AGENTS.md'
    if agents_md.is_file():
        files.append(agents_md)
    return files


def _extract_cli_spec(main_py: Path) -> tuple[set[str], set[str]]:
    """Extract subcommands and --flags from src/agent_hub/__main__.py using AST."""
    tree = _parse_ast(main_py)
    if tree is None:
        return set(), set()
    commands: set[str] = set()
    flags: set[str] = {'--help'}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'add_argument':
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith('--'):
                    flags.add(arg.value)
            if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == 'command':
                for kw in node.keywords:
                    if kw.arg == 'choices' and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                        for elt in kw.value.elts:
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                commands.add(elt.value)
    return commands, flags


def _extract_script_flags(script_py: Path) -> set[str]:
    tree = _parse_ast(script_py)
    if tree is None:
        return set()
    flags: set[str] = {'--help'}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'add_argument':
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith('--'):
                    flags.add(arg.value)
    return flags


def _module_symbols_from_ast(py_file: Path) -> tuple[set[str], dict[str, set[str]]]:
    tree = _parse_ast(py_file)
    if tree is None:
        return set(), {}
    top: set[str] = set()
    classes: dict[str, set[str]] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            top.add(node.name)
        elif isinstance(node, ast.ClassDef):
            top.add(node.name)
            methods: set[str] = set()
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    methods.add(item.name)
                elif isinstance(item, ast.Assign):
                    for t in item.targets:
                        if isinstance(t, ast.Name):
                            methods.add(t.id)
            classes[node.name] = methods
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    top.add(t.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            top.add(node.target.id)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                top.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top.add(alias.asname or alias.name.split('.')[0])
    return top, classes


def _resolve_agent_hub_symbol(repo: Path, dotted: str,
                              cache: dict[Path, tuple[set[str], dict[str, set[str]]]]) -> bool:
    parts = dotted.split('.')
    if parts[0] != 'agent_hub' or len(parts) < 2:
        return True
    src_pkg = repo / 'src' / 'agent_hub'
    if not src_pkg.is_dir():
        return True

    # Try longest prefix as module path: file.py or pkg/__init__.py
    for split_idx in range(len(parts), 1, -1):
        rel_parts = parts[1:split_idx]
        candidate_file = src_pkg.joinpath(*rel_parts).with_suffix('.py')
        candidate_init = src_pkg.joinpath(*rel_parts, '__init__.py')
        mod_file = candidate_file if candidate_file.is_file() else (candidate_init if candidate_init.is_file() else None)
        if mod_file is None:
            continue
        rem = parts[split_idx:]
        if not rem:
            return True
        if mod_file not in cache:
            cache[mod_file] = _module_symbols_from_ast(mod_file)
        top, classes = cache[mod_file]
        if len(rem) == 1:
            return rem[0] in top
        if len(rem) == 2 and rem[0] in classes:
            return rem[1] in classes[rem[0]]
        if rem[0] in top:
            return True
    return False


def _looks_like_repo_path(token: str) -> str | None:
    if any(ch in token for ch in (' ', '*', '<', '>', '{', '}', '$', '(', ')', '[', ']', '|', '=', '?', ',')):
        return None
    if token.startswith(('/', '~', 'http://', 'https://', './', '../', '-')):
        return None
    if '...' in token or 'your-' in token or 'example-' in token:
        return None
    cleaned = re.sub(r'(?::\d+(?:-\d+)?|#L\d+(?:-L\d+)?)$', '', token).rstrip('/')
    if not cleaned:
        return None
    if cleaned in _PATH_EXACT:
        return cleaned
    if cleaned.startswith(_PATH_PREFIXES) and (_EXT_RE.search(cleaned) or '/' in cleaned):
        return cleaned
    return None


def check_docs(repo: Path) -> list[Finding]:
    findings: list[Finding] = []
    doc_files = _collect_doc_files(repo)
    cli_cmds, cli_flags = _extract_cli_spec(repo / 'src' / 'agent_hub' / '__main__.py')
    script_flags_cache: dict[Path, set[str]] = {}
    symbol_cache: dict[Path, tuple[set[str], dict[str, set[str]]]] = {}
    seen: set[tuple[str, str]] = set()

    for doc in doc_files:
        rel_doc = doc.relative_to(repo).as_posix()
        try:
            lines = doc.read_text(encoding='utf-8').splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        in_fence = False
        for lineno, line in enumerate(lines, start=1):
            stripped = line.strip()
            if stripped.startswith('```'):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for match in _BACKTICK_RE.finditer(line):
                snippet = match.group(1).strip()
                if not snippet:
                    continue

                # 1a. Path reference
                repo_path = _looks_like_repo_path(snippet)
                if repo_path and not (repo / repo_path).exists():
                    key = ('path', f'{rel_doc}:{lineno}:{repo_path}')
                    if key not in seen:
                        seen.add(key)
                        is_generated_hint = bool(_GENERATED_PATH_HINT_RE.search(line))
                        findings.append(Finding(
                            category='docs',
                            finding=f'文档引用的路径不存在: `{repo_path}`',
                            evidence=f'{rel_doc}:{lineno}',
                            suggestion=(
                                '该路径疑似模板/待生成文件，核实是否为按需生成产物'
                                if is_generated_hint
                                else f'核实 `{repo_path}` 是否已重命名或删除，并更新文档'
                            ),
                            severity='info' if is_generated_hint else 'medium',
                        ))

                # 1b. agent_hub.<module>.<symbol> reference
                for sym_match in _SYMBOL_RE.finditer(snippet):
                    sym = sym_match.group(1)
                    if not _resolve_agent_hub_symbol(repo, sym, symbol_cache):
                        key = ('sym', f'{rel_doc}:{lineno}:{sym}')
                        if key not in seen:
                            seen.add(key)
                            findings.append(Finding(
                                category='docs',
                                finding=f'文档引用的符号不存在: `{sym}`',
                                evidence=f'{rel_doc}:{lineno}',
                                suggestion=f'检查 `src/agent_hub/` 中 `{sym}` 是否已重构或移除',
                                severity='medium',
                            ))

                # 1c. CLI command: agent-hub / agent_hub <cmd> [--flag]
                cli_m = re.match(r'^(?:agent-hub|agent_hub)\s+([a-z][a-z0-9-]*)(.*)$', snippet)
                if cli_m and cli_cmds:
                    subcmd, rest = cli_m.group(1), cli_m.group(2)
                    if subcmd not in cli_cmds:
                        key = ('cli', f'{rel_doc}:{lineno}:{subcmd}')
                        if key not in seen:
                            seen.add(key)
                            findings.append(Finding(
                                category='docs',
                                finding=f'文档中的 CLI 子命令不存在: `agent-hub {subcmd}`',
                                evidence=f'{rel_doc}:{lineno}',
                                suggestion=f'更新文档为有效子命令之一: {", ".join(sorted(cli_cmds))}',
                                severity='medium',
                            ))
                    for flag in re.findall(r'(--[a-z][a-z0-9-]*)', rest):
                        if cli_flags and flag not in cli_flags:
                            key = ('cli-flag', f'{rel_doc}:{lineno}:{flag}')
                            if key not in seen:
                                seen.add(key)
                                findings.append(Finding(
                                    category='docs',
                                    finding=f'文档中的 CLI 参数不存在: `{flag}`',
                                    evidence=f'{rel_doc}:{lineno}',
                                    suggestion='核对 `src/agent_hub/__main__.py` 中的参数定义并更新文档',
                                    severity='low',
                                ))

                # 1d. scripts/x.py --flag
                scr_m = re.search(r'(scripts/[A-Za-z0-9_]+\.py)\b(.*)$', snippet)
                if scr_m:
                    scr_rel, rest = scr_m.group(1), scr_m.group(2)
                    scr_path = repo / scr_rel
                    if not scr_path.is_file():
                        key = ('scr', f'{rel_doc}:{lineno}:{scr_rel}')
                        if key not in seen:
                            seen.add(key)
                            findings.append(Finding(
                                category='docs',
                                finding=f'文档引用的脚本不存在: `{scr_rel}`',
                                evidence=f'{rel_doc}:{lineno}',
                                suggestion=f'确认 `{scr_rel}` 路径或移除过期文档示例',
                                severity='medium',
                            ))
                    else:
                        if scr_path not in script_flags_cache:
                            script_flags_cache[scr_path] = _extract_script_flags(scr_path)
                        sflags = script_flags_cache[scr_path]
                        if sflags:
                            for flag in re.findall(r'(--[a-z][a-z0-9-]*)', rest):
                                if flag not in sflags:
                                    key = ('scr-flag', f'{rel_doc}:{lineno}:{scr_rel}:{flag}')
                                    if key not in seen:
                                        seen.add(key)
                                        findings.append(Finding(
                                            category='docs',
                                            finding=f'脚本 `{scr_rel}` 不支持参数 `{flag}`',
                                            evidence=f'{rel_doc}:{lineno}',
                                            suggestion=f'更新文档参数或检查 `{scr_rel}` 的 argparse 定义',
                                            severity='low',
                                        ))
    return findings


# ---------------------------------------------------------------------------
# 2. Duplicates & Dead Code
# ---------------------------------------------------------------------------

def _normalized_func_dump(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, int]:
    body = list(node.body)
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        body = body[1:]
    mod = ast.Module(body=body, type_ignores=[])
    node_count = sum(1 for _ in ast.walk(mod))
    return ast.dump(mod, include_attributes=False), node_count


def _collect_defined_and_referenced(repo: Path) -> tuple[list[tuple[str, str, int, str]], set[str]]:
    """Minimal AST indexer (fallback when scripts/codemap.py is absent)."""
    codemap_path = repo / 'scripts' / 'codemap.py'
    if codemap_path.is_file():
        spec = importlib.util.spec_from_file_location('codemap', codemap_path)
        if spec and spec.loader:
            try:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                if hasattr(mod, 'collect_index'):
                    return mod.collect_index(repo)
            except (OSError, ImportError, AttributeError):
                return [], set()

    defs: list[tuple[str, str, int, str]] = []  # (rel_path, name, lineno, kind)
    refs: set[str] = set()

    for py_file in _iter_py_files(repo / 'src'):
        rel = py_file.relative_to(repo).as_posix()
        tree = _parse_ast(py_file)
        if tree is None:
            continue
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defs.append((rel, node.name, node.lineno, 'function'))
            elif isinstance(node, ast.ClassDef):
                defs.append((rel, node.name, node.lineno, 'class'))
        for sub in ast.walk(tree):
            if isinstance(sub, ast.Name):
                refs.add(sub.id)
            elif isinstance(sub, ast.Attribute):
                refs.add(sub.attr)
            elif isinstance(sub, ast.alias):
                refs.add(sub.name.split('.')[-1])
                if sub.asname:
                    refs.add(sub.asname)

    for folder in (repo / 'scripts', repo / 'tests'):
        for py_file in _iter_py_files(folder):
            tree = _parse_ast(py_file)
            if tree is None:
                continue
            for sub in ast.walk(tree):
                if isinstance(sub, ast.Name):
                    refs.add(sub.id)
                elif isinstance(sub, ast.Attribute):
                    refs.add(sub.attr)
                elif isinstance(sub, ast.alias):
                    refs.add(sub.name.split('.')[-1])
                    if sub.asname:
                        refs.add(sub.asname)

    pyproject = repo / 'pyproject.toml'
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding='utf-8'))
            for target in (data.get('project', {}).get('scripts') or {}).values():
                if ':' in target:
                    refs.add(target.split(':', 1)[1].strip())
        except (OSError, tomllib.TOMLDecodeError):
            pass

    return defs, refs


def check_dup(repo: Path, skipped: dict[str, str],
              dup_threshold: float = DEFAULT_DUP_THRESHOLD) -> list[Finding]:
    findings: list[Finding] = []

    # 2a. Duplicate / highly similar functions
    funcs: list[tuple[str, int, str, str, set[str]]] = []  # (rel, lineno, qualname, dump, tokens)
    for py_file in _iter_py_files(repo / 'src'):
        rel = py_file.relative_to(repo).as_posix()
        tree = _parse_ast(py_file)
        if tree is None:
            continue
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                dump, nodes = _normalized_func_dump(node)
                if nodes >= 25:
                    funcs.append((rel, node.lineno, node.name, dump, set(re.findall(r'[A-Za-z_][A-Za-z0-9_]*', dump))))
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        dump, nodes = _normalized_func_dump(item)
                        if nodes >= 25:
                            funcs.append((rel, item.lineno, f'{node.name}.{item.name}', dump, set(re.findall(r'[A-Za-z_][A-Za-z0-9_]*', dump))))

    exact_groups: dict[str, list[tuple[str, int, str]]] = {}
    for rel, lineno, qname, dump, _ in funcs:
        exact_groups.setdefault(dump, []).append((rel, lineno, qname))

    reported_pairs: set[tuple[str, str]] = set()
    for items in exact_groups.values():
        if len(items) > 1:
            base = items[0]
            for other in items[1:]:
                pair_key = tuple(sorted([f'{base[0]}:{base[1]}', f'{other[0]}:{other[1]}']))
                reported_pairs.add(pair_key)
                findings.append(Finding(
                    category='dup',
                    finding=f'函数体 AST 完全相同: `{base[2]}` 与 `{other[2]}`',
                    evidence=f'{base[0]}:{base[1]} <-> {other[0]}:{other[1]}',
                    suggestion='抽取公共辅助函数，消除重复实现',
                    severity='medium',
                ))

    # Near-duplicate check on non-identical functions of comparable size & token overlap
    for i in range(len(funcs)):
        r1, l1, q1, d1, t1 = funcs[i]
        for j in range(i + 1, len(funcs)):
            r2, l2, q2, d2, t2 = funcs[j]
            if d1 == d2:
                continue
            if min(len(d1), len(d2)) / max(len(d1), len(d2)) < dup_threshold:
                continue
            union_len = len(t1 | t2)
            if union_len == 0 or len(t1 & t2) / union_len < 0.70:
                continue
            pair_key = tuple(sorted([f'{r1}:{l1}', f'{r2}:{l2}']))
            if pair_key in reported_pairs:
                continue
            ratio = difflib.SequenceMatcher(None, d1, d2).quick_ratio()
            if ratio >= dup_threshold:
                exact_ratio = difflib.SequenceMatcher(None, d1, d2).ratio()
                if exact_ratio >= dup_threshold:
                    findings.append(Finding(
                        category='dup',
                        finding=f'函数体高度相似 ({exact_ratio:.0%}): `{q1}` 与 `{q2}`',
                        evidence=f'{r1}:{l1} <-> {r2}:{l2}',
                        suggestion='考虑合并或参数化共享逻辑',
                        severity='low',
                    ))

    # 2b. Unused module-level functions/classes
    defs, refs = _collect_defined_and_referenced(repo)
    for rel, name, lineno, kind in defs:
        if name.startswith('_') or name in {'main', 'create'}:
            continue
        if name not in refs:
            findings.append(Finding(
                category='dup',
                finding=f'未被引用的模块级{kind}: `{name}`',
                evidence=f'{rel}:{lineno}',
                suggestion=f'确认 `{name}` 是否为外部入口或已废弃代码，必要时清理',
                severity='low',
            ))

    # 2c. Ruff F401 / F841
    ruff = _tool_bin('ruff')
    if not ruff:
        skipped['dup.ruff'] = 'ruff executable not found'
    else:
        targets = [d for d in ('src', 'scripts', 'tests') if (repo / d).exists()]
        if targets:
            proc = _run_cmd(
                [ruff, 'check', '--no-cache', '--no-fix', '--select', 'F401,F841', '--output-format', 'json', *targets],
                cwd=repo,
            )
            try:
                items = json.loads(proc.stdout or '[]')
            except json.JSONDecodeError:
                items = []
            for item in items:
                filename = item.get('filename', '')
                try:
                    filename = Path(filename).resolve().relative_to(repo.resolve()).as_posix()
                except ValueError:
                    pass
                row = (item.get('location') or {}).get('row', 1)
                code = item.get('code', '')
                msg = item.get('message', '')
                findings.append(Finding(
                    category='dup',
                    finding=f'Ruff {code}: {msg}',
                    evidence=f'{filename}:{row}',
                    suggestion='移除未使用的导入或局部变量',
                    severity='low',
                ))

    return findings


# ---------------------------------------------------------------------------
# 3. Test coverage blind spots
# ---------------------------------------------------------------------------

def _static_coverage_blindspots(repo: Path) -> list[Finding]:
    findings: list[Finding] = []
    src_pkg = repo / 'src' / 'agent_hub'
    if not src_pkg.is_dir():
        return findings

    imported_modules: set[str] = set()
    test_names: set[str] = set()
    for py_file in _iter_py_files(repo / 'tests'):
        tree = _parse_ast(py_file)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module)
                for alias in node.names:
                    imported_modules.add(f'{node.module}.{alias.name}')
                    test_names.add(alias.name)
            elif isinstance(node, ast.Name):
                test_names.add(node.id)
            elif isinstance(node, ast.Attribute):
                test_names.add(node.attr)

    for py_file in _iter_py_files(src_pkg):
        if py_file.name in {'__init__.py', '__main__.py'}:
            continue
        rel = py_file.relative_to(repo).as_posix()
        mod_name = 'agent_hub.' + '.'.join(py_file.relative_to(src_pkg).with_suffix('').parts)
        mod_parts = mod_name.split('.')
        is_imported = any(
            imp == mod_name or imp.startswith(mod_name + '.')
            or (len(mod_parts) >= 2 and imp == '.'.join(mod_parts[:-1]))
            for imp in imported_modules
        )
        if not is_imported:
            findings.append(Finding(
                category='coverage',
                finding=f'模块未被任何测试文件直接导入: `{mod_name}`',
                evidence=f'{rel}:1',
                suggestion=f'为 `{mod_name}` 补充单元测试',
                severity='medium',
            ))
            continue

        tree = _parse_ast(py_file)
        if tree is None:
            continue
        untested_funcs = [
            node.name for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and not node.name.startswith('_') and node.name not in test_names
        ]
        if untested_funcs:
            preview = ', '.join(untested_funcs[:5])
            extra = f' 等 {len(untested_funcs)} 个' if len(untested_funcs) > 5 else ''
            findings.append(Finding(
                category='coverage',
                finding=f'模块公开函数未在测试中出现: {preview}{extra}',
                evidence=f'{rel}:1',
                suggestion='补充对应公开函数的测试覆盖',
                severity='low',
            ))
    return findings


def check_coverage(repo: Path, use_coverage: bool, skipped: dict[str, str]) -> list[Finding]:
    if not use_coverage:
        return _static_coverage_blindspots(repo)

    cov_bin = _tool_bin('coverage')
    if not cov_bin:
        skipped['coverage.runtime'] = 'coverage executable not found; falling back to static check'
        return _static_coverage_blindspots(repo)

    findings: list[Finding] = []
    with tempfile.TemporaryDirectory(prefix='inspect_cov_') as tmp:
        tmp_path = Path(tmp)
        copy_repo = tmp_path / 'repo'
        shutil.copytree(
            repo,
            copy_repo,
            symlinks=True,
            ignore=shutil.ignore_patterns(
                '.git', '__pycache__', '.pytest_cache', '.ruff_cache', '.mypy_cache', '.venv', '.coverage*',
            ),
        )
        cov_file = tmp_path / '.coverage'
        cov_json = tmp_path / 'coverage.json'
        env = {
            'COVERAGE_FILE': str(cov_file),
            'PYTHONPATH': str(copy_repo / 'src'),
            'PYTHONDONTWRITEBYTECODE': '1',
        }
        run_proc = _run_cmd(
            [sys.executable, '-m', 'coverage', 'run', f'--source={copy_repo / "src"}',
             '-m', 'unittest', 'discover', '-s', 'tests'],
            cwd=copy_repo,
            env=env,
            timeout=600,
        )
        if run_proc.returncode != 0 and not cov_file.exists():
            skipped['coverage.runtime'] = f'coverage run failed (exit {run_proc.returncode})'
            return _static_coverage_blindspots(repo)

        json_proc = _run_cmd([sys.executable, '-m', 'coverage', 'json', '-o', str(cov_json)], cwd=copy_repo, env=env)
        if json_proc.returncode != 0 or not cov_json.is_file():
            skipped['coverage.runtime'] = 'coverage json generation failed'
            return _static_coverage_blindspots(repo)

        data = json.loads(cov_json.read_text(encoding='utf-8'))
        files_data = data.get('files', {})
        ranked = sorted(
            ((info.get('summary', {}).get('percent_covered', 0.0), path, info)
             for path, info in files_data.items()),
            key=lambda x: x[0],
        )
        copy_root_resolved = copy_repo.resolve()
        for pct, path_str, info in ranked[:10]:
            if pct >= 80.0:
                continue
            p = Path(path_str)
            abs_p = p if p.is_absolute() else (copy_repo / p)
            try:
                rel = abs_p.resolve().relative_to(copy_root_resolved).as_posix()
                parse_target = repo / rel
            except ValueError:
                rel = path_str
                parse_target = abs_p
            missing = set(info.get('missing_lines', []))
            uncovered_fns: list[str] = []
            tree = _parse_ast(parse_target)
            if tree is not None:
                for node in tree.body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.end_lineno:
                        lines = set(range(node.lineno, node.end_lineno + 1))
                        if lines & missing:
                            uncovered_fns.append(node.name)
            fn_note = f'；未覆盖函数: {", ".join(uncovered_fns[:5])}' if uncovered_fns else ''
            findings.append(Finding(
                category='coverage',
                finding=f'模块覆盖率较低 ({pct:.1f}%){fn_note}',
                evidence=f'{rel}:1',
                suggestion='针对未覆盖分支与函数补充测试',
                severity='medium' if pct < 50.0 else 'low',
            ))
    return findings


# ---------------------------------------------------------------------------
# 4. Stale rules & redundant config
# ---------------------------------------------------------------------------

def _extract_config_keys_from_code(repo: Path) -> tuple[set[str], set[str]]:
    """Extract top-level keys and agent subkeys read by config.py and adapters."""
    top_keys: set[str] = set()
    agent_keys: set[str] = {'enabled', 'kind', 'isolation', 'env'}

    targets = [repo / 'src' / 'agent_hub' / 'config.py']
    targets.extend(_iter_py_files(repo / 'src' / 'agent_hub' / 'adapters'))
    for path in targets:
        tree = _parse_ast(path)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'get' and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                key = node.args[0].value
                if isinstance(node.func.value, ast.Name) and node.func.value.id == 'config':
                    top_keys.add(key)
                else:
                    agent_keys.add(key)
            elif (isinstance(node, ast.Subscript)
                  and isinstance(node.slice, ast.Constant)
                  and isinstance(node.slice.value, str)):
                agent_keys.add(node.slice.value)
            elif isinstance(node, ast.Dict):
                for k in node.keys:
                    if isinstance(k, ast.Constant) and isinstance(k.value, str):
                        agent_keys.add(k.value)
    return top_keys, agent_keys


def check_config(repo: Path, skipped: dict[str, str]) -> list[Finding]:
    findings: list[Finding] = []

    # 4a. pyproject.toml ruff per-file-ignores
    pyproject = repo / 'pyproject.toml'
    if pyproject.is_file():
        try:
            pdata = tomllib.loads(pyproject.read_text(encoding='utf-8'))
        except (OSError, tomllib.TOMLDecodeError):
            pdata = {}
        ruff_cfg = pdata.get('tool', {}).get('ruff', {})
        pfi = {}
        pfi.update(ruff_cfg.get('per-file-ignores', {}) or {})
        pfi.update((ruff_cfg.get('lint') or {}).get('per-file-ignores', {}) or {})
        for pattern in pfi:
            if not list(repo.glob(pattern)):
                findings.append(Finding(
                    category='config',
                    finding=f'pyproject.toml per-file-ignores 指向不存在的文件模式: `{pattern}`',
                    evidence='pyproject.toml:1',
                    suggestion='移除已失效的 per-file-ignores 规则',
                    severity='low',
                ))

    # 4b. Unused noqa directives via ruff RUF100
    ruff = _tool_bin('ruff')
    if not ruff:
        skipped['config.noqa'] = 'ruff executable not found'
    else:
        targets = [d for d in ('src', 'scripts', 'tests') if (repo / d).exists()]
        if targets:
            proc = _run_cmd(
                [ruff, 'check', '--no-cache', '--no-fix', '--select', 'RUF100', '--output-format', 'json', *targets],
                cwd=repo,
            )
            try:
                items = json.loads(proc.stdout or '[]')
            except json.JSONDecodeError:
                items = []
            for item in items:
                filename = item.get('filename', '')
                try:
                    filename = Path(filename).resolve().relative_to(repo.resolve()).as_posix()
                except ValueError:
                    pass
                row = (item.get('location') or {}).get('row', 1)
                findings.append(Finding(
                    category='config',
                    finding=f'冗余 # noqa 注释: {item.get("message", "unused noqa")}',
                    evidence=f'{filename}:{row}',
                    suggestion='删除不再触发的 # noqa 注释',
                    severity='low',
                ))

    # 4c. config.example.json keys vs config.py
    example_cfg = repo / 'config.example.json'
    if example_cfg.is_file() and (repo / 'src' / 'agent_hub' / 'config.py').is_file():
        try:
            ex = json.loads(example_cfg.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            ex = {}
        top_keys, agent_keys = _extract_config_keys_from_code(repo)
        if isinstance(ex, dict):
            for k, val in ex.items():
                if k not in top_keys:
                    findings.append(Finding(
                        category='config',
                        finding=f'config.example.json 顶层键未被 config.py 读取: `{k}`',
                        evidence='config.example.json:1',
                        suggestion=f'确认 `{k}` 是否已废弃，若已废弃请从示例配置移除',
                        severity='medium',
                    ))
                if k == 'agents' and isinstance(val, dict):
                    for agent_name, agent_cfg in val.items():
                        if isinstance(agent_cfg, dict):
                            for ak in agent_cfg:
                                if ak not in agent_keys:
                                    findings.append(Finding(
                                        category='config',
                                        finding=f'config.example.json 中 `agents.{agent_name}.{ak}` 未被代码读取',
                                        evidence='config.example.json:1',
                                        suggestion=f'检查 `{ak}` 是否为过期配置字段',
                                        severity='low',
                                    ))

    # 4d. tests/test_architecture*.py allowlist entries
    for arch_name in ('test_architecture.py', 'test_architecture_docs.py'):
        arch_file = repo / 'tests' / arch_name
        if not arch_file.is_file():
            continue
        tree = _parse_ast(arch_file)
        if tree is None:
            continue
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and ('ALLOW' in target.id or 'IGNORE' in target.id):
                        for sub in ast.walk(node.value):
                            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                                s = sub.value
                                if '/' in s and s.endswith('.py') and not (repo / s).exists():
                                    findings.append(Finding(
                                        category='config',
                                        finding=f'{arch_name} 允许清单 `{target.id}` 引用不存在的路径: `{s}`',
                                        evidence=f'tests/{arch_name}:{node.lineno}',
                                        suggestion='清理允许清单中已不存在的条目',
                                        severity='low',
                                    ))
    return findings


# ---------------------------------------------------------------------------
# 5. Stale workspaces & abnormal tasks (strictly read-only on data_dir)
# ---------------------------------------------------------------------------

def _open_readonly_db_copy(db_path: Path, tmp_dir: Path) -> sqlite3.Connection:
    """Copy tasks.db (+ wal/shm if present) to tmp_dir and open mode=ro."""
    copied_db = tmp_dir / 'tasks.db'
    shutil.copy2(db_path, copied_db)
    for suffix in ('-wal', '-shm'):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.is_file():
            shutil.copy2(sidecar, tmp_dir / ('tasks.db' + suffix))
    return sqlite3.connect(f'file:{copied_db}?mode=ro', uri=True)


def _append_merged_branch_findings(
    findings: list[Finding],
    merged_hub_branches: list[tuple[str, str]],
    tasks_by_id: dict[str, tuple[str, float, str]],
) -> None:
    for br, base_branch in merged_hub_branches:
        tid = br.removeprefix('hub/')
        task_info = tasks_by_id.get(tid)
        if task_info is not None and task_info[0] not in TERMINAL_STATES:
            continue
        findings.append(Finding(
            category='workspace',
            finding=f'已合入 `{base_branch}` 但未删除的分支: `{br}`',
            evidence=br,
            suggestion=f'确认无未合入改动后删除分支: `git branch -d {br}`',
            severity='low',
        ))


def check_workspace(repo: Path, data_dir: Path, skipped: dict[str, str],
                    now: float | None = None,
                    stale_task_seconds: int = DEFAULT_STALE_TASK_SECONDS,
                    stale_worktree_seconds: int = DEFAULT_STALE_WORKTREE_SECONDS) -> list[Finding]:
    findings: list[Finding] = []
    now = time.time() if now is None else now

    # 5a. Git branches & worktrees in repo
    hub_branches: set[str] = set()
    merged_hub_branches: list[tuple[str, str]] = []
    if (repo / '.git').exists():
        br_proc = _run_cmd(['git', 'for-each-ref', '--format=%(refname:short)', 'refs/heads/hub/'], cwd=repo)
        if br_proc.returncode == 0:
            hub_branches = {line.strip().removeprefix('hub/') for line in br_proc.stdout.splitlines() if line.strip()}

        # git worktree list --porcelain -> missing dirs
        wt_proc = _run_cmd(['git', 'worktree', 'list', '--porcelain'], cwd=repo)
        if wt_proc.returncode == 0:
            for line in wt_proc.stdout.splitlines():
                if line.startswith('worktree '):
                    wt_path = Path(line[len('worktree '):].strip())
                    if not wt_path.exists():
                        findings.append(Finding(
                            category='workspace',
                            finding=f'git worktree 登记目录已不存在: `{wt_path}`',
                            evidence=str(wt_path),
                            suggestion='在仓库执行 `git worktree prune` 清理失效登记',
                            severity='medium',
                        ))

        # Merged hub/ branches into main (or master); filtered against task state after DB load
        merged_hub_branches: list[tuple[str, str]] = []
        base_branch = None
        for candidate in ('main', 'master'):
            chk = _run_cmd(['git', 'rev-parse', '--verify', f'refs/heads/{candidate}'], cwd=repo)
            if chk.returncode == 0:
                base_branch = candidate
                break
        if base_branch:
            cur_proc = _run_cmd(['git', 'rev-parse', '--abbrev-ref', 'HEAD'], cwd=repo)
            cur_branch = cur_proc.stdout.strip() if cur_proc.returncode == 0 else ''
            merged_proc = _run_cmd(['git', 'branch', '--merged', base_branch, '--list', 'hub/*'], cwd=repo)
            if merged_proc.returncode == 0:
                for line in merged_proc.stdout.splitlines():
                    br = line.lstrip('*+ ').strip()
                    if br and br != cur_branch:
                        merged_hub_branches.append((br, base_branch))

    # 5b. Data dir tasks.db (copied to temp dir, read-only)
    tasks_by_id: dict[str, tuple[str, float, str]] = {}
    db_path = data_dir / 'tasks.db'
    if not data_dir.exists():
        _append_merged_branch_findings(findings, merged_hub_branches, tasks_by_id)
        skipped['workspace.data_dir'] = f'data_dir does not exist: {data_dir}'
        return findings

    if db_path.is_file():
        with tempfile.TemporaryDirectory(prefix='inspect_db_') as tmp:
            conn = _open_readonly_db_copy(db_path, Path(tmp))
            try:
                conn.row_factory = sqlite3.Row
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if 'tasks' in tables:
                    for row in conn.execute('SELECT id, state, updated, data FROM tasks'):
                        tid = row['id']
                        state = row['state']
                        updated = float(row['updated'] or 0.0)
                        tasks_by_id[tid] = (state, updated, row['data'] or '{}')

                        # Stuck in running / queued
                        if state in ('running', 'queued') and (now - updated) > stale_task_seconds:
                            age_h = (now - updated) / 3600.0
                            findings.append(Finding(
                                category='workspace',
                                finding=f'任务长时间停留在 `{state}` ({age_h:.1f}h)',
                                evidence=f'task:{tid}',
                                suggestion='检查对应执行器进程/日志，必要时执行 reconcile 或 cancel',
                                severity='high',
                            ))

                    # data.work_item_id set but missing from work_item_members
                    if 'work_item_members' in tables:
                        rows = conn.execute(
                            "SELECT id, json_extract(data, '$.work_item_id') AS wid "
                            "FROM tasks "
                            "WHERE json_extract(data, '$.work_item_id') IS NOT NULL "
                            "AND id NOT IN (SELECT task_id FROM work_item_members)"
                        ).fetchall()
                        for row in rows:
                            findings.append(Finding(
                                category='workspace',
                                finding=f'任务设了 data.work_item_id (`{row["wid"]}`) 但缺少 work_item_members 记录',
                                evidence=f'task:{row["id"]}',
                                suggestion='检查历史任务归属迁移一致性或补充 work_item_members 关联',
                                severity='low',
                            ))
            finally:
                conn.close()
    else:
        skipped['workspace.db'] = f'tasks.db not found in {data_dir}'

    _append_merged_branch_findings(findings, merged_hub_branches, tasks_by_id)

    # 5c. worktrees/ directory under data_dir
    wt_root = data_dir / 'worktrees'
    if wt_root.is_dir():
        for entry in sorted(wt_root.iterdir()):
            if not entry.is_dir():
                continue
            tid = entry.name
            has_branch = tid in hub_branches
            task_info = tasks_by_id.get(tid)
            if not has_branch:
                findings.append(Finding(
                    category='workspace',
                    finding=f'worktrees/ 目录无对应 `hub/{tid}` 分支',
                    evidence=str(entry),
                    suggestion='确认是否可清理该遗留工作区目录',
                    severity='medium',
                ))
            elif task_info and task_info[0] in TERMINAL_STATES and (now - task_info[1]) > stale_worktree_seconds:
                age_d = (now - task_info[1]) / 86400.0
                findings.append(Finding(
                    category='workspace',
                    finding=f'worktrees/ 对应任务已终态 `{task_info[0]}` 超过 {age_d:.1f} 天',
                    evidence=f'{entry} (task:{tid})',
                    suggestion='可使用 `agent-hub prune` 或清理已结束任务的工作区',
                    severity='low',
                ))

    return findings


# ---------------------------------------------------------------------------
# Runner & CLI
# ---------------------------------------------------------------------------

def run_inspection(
    repo: Path,
    data_dir: Path,
    only: Iterable[str] = ALL_CATEGORIES,
    use_coverage: bool = False,
    now: float | None = None,
) -> dict:
    selected = list(only)
    findings: list[Finding] = []
    skipped: dict[str, str] = {}

    if 'docs' in selected:
        findings.extend(check_docs(repo))
    if 'dup' in selected:
        findings.extend(check_dup(repo, skipped))
    if 'coverage' in selected:
        findings.extend(check_coverage(repo, use_coverage, skipped))
    if 'config' in selected:
        findings.extend(check_config(repo, skipped))
    if 'workspace' in selected:
        findings.extend(check_workspace(repo, data_dir, skipped, now=now))

    by_cat: dict[str, int] = {c: 0 for c in selected}
    for f in findings:
        by_cat[f.category] = by_cat.get(f.category, 0) + 1

    return {
        'repo': str(repo),
        'data_dir': str(data_dir),
        'categories': selected,
        'total_findings': len(findings),
        'by_category': by_cat,
        'skipped': skipped,
        'findings': [asdict(f) for f in findings],
    }


def _format_text(report: dict) -> str:
    lines = [
        f'Repo: {report["repo"]}',
        f'Data dir: {report["data_dir"]}',
        f'Total findings: {report["total_findings"]}',
    ]
    if report['skipped']:
        lines.append('Skipped:')
        for k, reason in report['skipped'].items():
            lines.append(f'  - {k}: {reason}')
    for cat in report['categories']:
        cat_items = [f for f in report['findings'] if f['category'] == cat]
        lines.append(f'\n[{cat}] ({len(cat_items)})')
        for item in cat_items:
            lines.append(
                f'  - [{item["severity"]}] {item["finding"]} | 证据: {item["evidence"]} | 建议: {item["suggestion"]}'
            )
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Read-only repository & data-dir inspection tool.')
    parser.add_argument('--repo', default='.', help='Target repository path (default: .)')
    parser.add_argument('--data-dir', default='~/.agent-hub', help='Agent Hub data directory (default: ~/.agent-hub)')
    parser.add_argument('--only', default=','.join(ALL_CATEGORIES),
                        help=f'Comma-separated categories from: {",".join(ALL_CATEGORIES)}')
    parser.add_argument('--coverage', action='store_true', help='Run dynamic coverage measurement in a temp dir')
    parser.add_argument('--json', action='store_true', dest='as_json', help='Emit JSON report')
    args = parser.parse_args(argv)

    try:
        repo = Path(args.repo).expanduser().resolve()
        if not repo.is_dir():
            print(f'error: repo directory does not exist: {repo}', file=sys.stderr)
            return 2
        data_dir = Path(args.data_dir).expanduser().resolve()
        selected = [c.strip() for c in args.only.split(',') if c.strip()]
        invalid = [c for c in selected if c not in ALL_CATEGORIES]
        if not selected or invalid:
            print(f'error: invalid --only categories: {invalid}', file=sys.stderr)
            return 2

        report = run_inspection(repo=repo, data_dir=data_dir, only=selected, use_coverage=args.coverage)
        if args.as_json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(_format_text(report))
        return 1 if report['total_findings'] > 0 else 0
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
