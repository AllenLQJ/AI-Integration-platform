#!/usr/bin/env python3
"""Lightweight AST-based code analysis tool for Agent Hub.

Indexes Python files under ``src/``, ``tests/``, and ``scripts/`` using only
the Python standard library (``ast``), without importing ``agent_hub`` or
writing any files into the repository.

Subcommands:
  defs NAME        Locate function, class, method, and constant definitions
  refs NAME        Locate references (names, attributes, imports)
  deps MODULE      Show project-internal imports and reverse dependents
  impact FILE...   Compute affected modules and tests (supports --git BASE)
  outline FILE     Print class/function/constant outline with line numbers
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import shlex
import subprocess
import sys
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
INDEX_DIRS = ("src", "tests", "scripts")
STATIC_LIMITATIONS = (
    "Static AST analysis cannot resolve dynamic getattr()/setattr(), "
    "exec()/eval(), string-based dispatch, runtime monkey-patching, or "
    "arbitrary duck-typed attribute receivers."
)
IMPACT_LIMITATIONS = (
    "Static AST import graph is augmented with subprocess (-m / script path) "
    "entry-point transitive closures, literal importlib resolution, conservative "
    "all-module dependencies for unresolvable dynamic loading (non-literal "
    "importlib/runpy, exec/eval), and full-path/module-name text fallback on "
    "test files; missing or unparseable files fall back to the full suite."
)
_PYTHON_BIN_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)?)?|py)(?:\.exe)?$", re.IGNORECASE)
_SHELL_PY_M_RE = re.compile(
    r"(?:^|[\s;|&'\"])(?:python(?:\d+(?:\.\d+)?)?|py)\b[^\n;|&]*?\s-m\s+([A-Za-z_][A-Za-z0-9_.]*)"
)
_SHELL_PY_SCRIPT_RE = re.compile(
    r"(?:^|[\s;|&'\"])(?:python(?:\d+(?:\.\d+)?)?|py)\b(?:\s+-[A-Za-z0-9]+)*\s+([^\s'\";|&]+\.py)"
)


@dataclass(frozen=True)
class SymbolDef:
    """A symbol definition found in a Python file."""

    name: str
    qualname: str
    module: str
    fullname: str
    kind: str  # class | function | async_function | method | async_method | constant
    path: str
    line: int
    end_line: int
    signature: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "qualname": self.qualname,
            "module": self.module,
            "fullname": self.fullname,
            "kind": self.kind,
            "path": self.path,
            "line": self.line,
            "end_line": self.end_line,
            "signature": self.signature,
        }


@dataclass(frozen=True)
class SymbolRef:
    """A symbol reference found in a Python file."""

    name: str
    kind: str  # name | attr | import
    path: str
    line: int
    context: str
    module: str
    target: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "path": self.path,
            "line": self.line,
            "context": self.context,
            "module": self.module,
            "target": self.target,
        }


@dataclass(frozen=True)
class ImportEdge:
    """A directed import edge from one project module to another."""

    source_module: str
    target_module: str
    path: str
    line: int
    statement: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_module": self.source_module,
            "target_module": self.target_module,
            "path": self.path,
            "line": self.line,
            "statement": self.statement,
        }


@dataclass
class ModuleInfo:
    """Indexed metadata for a single Python file."""

    module: str
    path: str
    is_package: bool
    is_test: bool
    defs: list[SymbolDef] = field(default_factory=list)
    imports: list[ImportEdge] = field(default_factory=list)


class CodeIndex:
    """In-memory AST index of Python files under src/, tests/, and scripts/."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.modules: dict[str, ModuleInfo] = {}
        self.path_to_module: dict[str, str] = {}
        self.defs: list[SymbolDef] = []
        self.refs: list[SymbolRef] = []
        self.outgoing: dict[str, dict[str, list[ImportEdge]]] = {}
        self.incoming: dict[str, dict[str, list[ImportEdge]]] = {}
        self.runtime_outgoing: dict[str, set[str]] = {}
        self.runtime_incoming: dict[str, set[str]] = {}
        self.conservative_deps: dict[str, list[str]] = {}
        self.aliases_by_module: dict[str, dict[str, str]] = {}
        self.test_sources: dict[str, str] = {}
        self.parse_errors: list[dict[str, Any]] = []
        self._build()

    def _iter_python_files(self) -> list[tuple[str, Path]]:
        files: list[tuple[str, Path]] = []
        for top in INDEX_DIRS:
            base = self.root / top
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                if "__pycache__" in path.parts:
                    continue
                files.append((top, path))
        return files

    @staticmethod
    def _module_name_for(top: str, rel_path: Path) -> tuple[str, bool]:
        """Compute dotted module name and whether the file is a package __init__.py."""
        parts = list(rel_path.parts)
        if top == "src":
            parts = parts[1:]  # strip leading 'src'
        is_pkg = parts[-1] == "__init__.py"
        if is_pkg:
            parts = parts[:-1]
        else:
            parts[-1] = parts[-1][:-3]  # strip .py
        return ".".join(parts), is_pkg

    def _build(self) -> None:
        parsed: list[tuple[str, Path, str, bool, ast.Module]] = []
        for top, path in self._iter_python_files():
            rel = path.relative_to(self.root)
            rel_str = rel.as_posix()
            mod_name, is_pkg = self._module_name_for(top, rel)
            if not mod_name:
                continue
            try:
                source = path.read_text(encoding="utf-8")
                tree = ast.parse(source, filename=rel_str)
            except (OSError, SyntaxError, UnicodeDecodeError) as exc:
                self.parse_errors.append({"path": rel_str, "error": str(exc)})
                continue
            is_test = top == "tests" and path.name.startswith("test_")
            if is_test:
                self.test_sources[mod_name] = source
            info = ModuleInfo(
                module=mod_name,
                path=rel_str,
                is_package=is_pkg,
                is_test=is_test,
            )
            self.modules[mod_name] = info
            self.path_to_module[rel_str] = mod_name
            self.outgoing[mod_name] = {}
            self.incoming[mod_name] = {}
            self.runtime_outgoing[mod_name] = set()
            self.runtime_incoming[mod_name] = set()
            self.aliases_by_module[mod_name] = {}
            parsed.append((mod_name, path, rel_str, is_pkg, tree))

        for mod_name, _path, rel_str, is_pkg, tree in parsed:
            self._index_defs(mod_name, rel_str, tree)
            self._index_imports(mod_name, rel_str, is_pkg, tree)
            self._index_refs(mod_name, rel_str, tree)
            if rel_str.startswith("tests/"):
                self._index_runtime_deps(mod_name, rel_str, tree)

    @staticmethod
    def _format_args(args: ast.arguments) -> str:
        parts: list[str] = []
        pos_only = [a.arg for a in args.posonlyargs]
        regular = [a.arg for a in args.args]
        if pos_only:
            parts.extend(pos_only)
            parts.append("/")
        parts.extend(regular)
        if args.vararg:
            parts.append(f"*{args.vararg.arg}")
        elif args.kwonlyargs:
            parts.append("*")
        parts.extend(a.arg for a in args.kwonlyargs)
        if args.kwarg:
            parts.append(f"**{args.kwarg.arg}")
        return ", ".join(parts)

    def _index_defs(self, mod_name: str, rel_str: str, tree: ast.Module) -> None:
        info = self.modules[mod_name]

        def add_def(
            name: str,
            qual_parts: list[str],
            kind: str,
            node: ast.AST,
            signature: str = "",
        ) -> None:
            qualname = ".".join([*qual_parts, name])
            fullname = f"{mod_name}.{qualname}"
            sym = SymbolDef(
                name=name,
                qualname=qualname,
                module=mod_name,
                fullname=fullname,
                kind=kind,
                path=rel_str,
                line=getattr(node, "lineno", 1),
                end_line=getattr(node, "end_lineno", getattr(node, "lineno", 1)),
                signature=signature,
            )
            info.defs.append(sym)
            self.defs.append(sym)

        def visit_body(stmts: list[ast.stmt], class_stack: list[str]) -> None:
            for stmt in stmts:
                if isinstance(stmt, ast.ClassDef):
                    bases = [ast.unparse(b) for b in stmt.bases]
                    sig = f"class {stmt.name}({', '.join(bases)})" if bases else f"class {stmt.name}"
                    add_def(stmt.name, class_stack, "class", stmt, sig)
                    visit_body(stmt.body, [*class_stack, stmt.name])
                elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    is_async = isinstance(stmt, ast.AsyncFunctionDef)
                    if class_stack:
                        kind = "async_method" if is_async else "method"
                    else:
                        kind = "async_function" if is_async else "function"
                    prefix = "async def" if is_async else "def"
                    sig = f"{prefix} {stmt.name}({self._format_args(stmt.args)})"
                    add_def(stmt.name, class_stack, kind, stmt, sig)
                elif not class_stack:
                    if isinstance(stmt, ast.Assign):
                        for target in stmt.targets:
                            for name in self._extract_target_names(target):
                                add_def(name, [], "constant", stmt, name)
                    elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                        ann = ast.unparse(stmt.annotation)
                        add_def(stmt.target.id, [], "constant", stmt, f"{stmt.target.id}: {ann}")

        visit_body(tree.body, [])

    @staticmethod
    def _extract_target_names(target: ast.expr) -> list[str]:
        if isinstance(target, ast.Name):
            return [target.id]
        if isinstance(target, (ast.Tuple, ast.List)):
            names: list[str] = []
            for elt in target.elts:
                names.extend(CodeIndex._extract_target_names(elt))
            return names
        return []

    def _resolve_module_candidate(self, current_mod: str, candidate: str) -> str | None:
        if candidate in self.modules:
            return candidate
        # Allow tests/ modules to import sibling helpers like `import hub_fixtures`
        if current_mod.startswith("tests.") and f"tests.{candidate}" in self.modules:
            return f"tests.{candidate}"
        return None

    def _resolve_relative_base(self, current_mod: str, is_pkg: bool, level: int) -> list[str]:
        parts = current_mod.split(".")
        pkg_parts = parts if is_pkg else parts[:-1]
        up = level - 1
        if up > len(pkg_parts):
            return []
        return pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts

    def _record_import_edge(
        self,
        source_mod: str,
        target_mod: str,
        rel_str: str,
        line: int,
        statement: str,
    ) -> None:
        if target_mod == source_mod:
            return
        edge = ImportEdge(
            source_module=source_mod,
            target_module=target_mod,
            path=rel_str,
            line=line,
            statement=statement,
        )
        self.modules[source_mod].imports.append(edge)
        self.outgoing[source_mod].setdefault(target_mod, []).append(edge)
        self.incoming[target_mod].setdefault(source_mod, []).append(edge)

    def _add_import_edge(
        self,
        source_mod: str,
        target_mod: str,
        rel_str: str,
        line: int,
        statement: str,
    ) -> None:
        self._record_import_edge(source_mod, target_mod, rel_str, line, statement)
        # Importing a submodule executes all parent package __init__.py files.
        parts = target_mod.split(".")
        for idx in range(1, len(parts)):
            parent_mod = ".".join(parts[:idx])
            if parent_mod in self.modules:
                self._record_import_edge(source_mod, parent_mod, rel_str, line, statement)

    def _index_imports(
        self, mod_name: str, rel_str: str, is_pkg: bool, tree: ast.Module
    ) -> None:
        aliases = self.aliases_by_module[mod_name]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    stmt = f"import {alias.name}" + (f" as {alias.asname}" if alias.asname else "")
                    local_name = alias.asname or alias.name.split(".")[0]
                    resolved = self._resolve_module_candidate(mod_name, alias.name)
                    if resolved:
                        aliases[local_name] = resolved
                        self._add_import_edge(mod_name, resolved, rel_str, node.lineno, stmt)
                    else:
                        # Check dotted prefixes e.g. import agent_hub.service.HubService
                        parts = alias.name.split(".")
                        for idx in range(len(parts) - 1, 0, -1):
                            prefix = ".".join(parts[:idx])
                            resolved_prefix = self._resolve_module_candidate(mod_name, prefix)
                            if resolved_prefix:
                                self._add_import_edge(
                                    mod_name, resolved_prefix, rel_str, node.lineno, stmt
                                )
                                break
            elif isinstance(node, ast.ImportFrom):
                base_parts = (
                    self._resolve_relative_base(mod_name, is_pkg, node.level)
                    if node.level > 0
                    else []
                )
                if node.level > 0 and node.module:
                    target_base = ".".join([*base_parts, node.module])
                elif node.level > 0:
                    target_base = ".".join(base_parts)
                else:
                    target_base = node.module or ""

                for alias in node.names:
                    dots = "." * node.level
                    mod_part = node.module or ""
                    as_part = f" as {alias.asname}" if alias.asname else ""
                    stmt = f"from {dots}{mod_part} import {alias.name}{as_part}"
                    local_name = alias.asname or alias.name

                    if alias.name == "*":
                        resolved = self._resolve_module_candidate(mod_name, target_base)
                        if resolved:
                            self._add_import_edge(mod_name, resolved, rel_str, node.lineno, stmt)
                        continue

                    sub_candidate = f"{target_base}.{alias.name}" if target_base else alias.name
                    resolved_sub = self._resolve_module_candidate(mod_name, sub_candidate)
                    if resolved_sub:
                        aliases[local_name] = resolved_sub
                        self._add_import_edge(mod_name, resolved_sub, rel_str, node.lineno, stmt)
                    else:
                        resolved_base = self._resolve_module_candidate(mod_name, target_base)
                        if resolved_base:
                            aliases[local_name] = f"{resolved_base}.{alias.name}"
                            self._add_import_edge(
                                mod_name, resolved_base, rel_str, node.lineno, stmt
                            )

    def _index_refs(self, mod_name: str, rel_str: str, tree: ast.Module) -> None:
        aliases = self.aliases_by_module[mod_name]
        # Collect definition node/position keys so we don't duplicate defs as refs.
        def_positions: set[tuple[int, str]] = set()
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    for name in self._extract_target_names(target):
                        def_positions.add((stmt.lineno, name))
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                def_positions.add((stmt.lineno, stmt.target.id))

        class RefVisitor(ast.NodeVisitor):
            def __init__(self, outer: CodeIndex) -> None:
                self.outer = outer
                self.class_stack: list[str] = []

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                for dec in node.decorator_list:
                    self.visit(dec)
                for base in node.bases:
                    self.visit(base)
                for kw in node.keywords:
                    self.visit(kw)
                self.class_stack.append(node.name)
                for item in node.body:
                    self.visit(item)
                self.class_stack.pop()

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self._visit_func(node)

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                self._visit_func(node)

            def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
                for dec in node.decorator_list:
                    self.visit(dec)
                self.visit(node.args)
                if node.returns:
                    self.visit(node.returns)
                for item in node.body:
                    self.visit(item)

            def visit_Import(self, node: ast.Import) -> None:
                for alias in node.names:
                    stmt = f"import {alias.name}" + (f" as {alias.asname}" if alias.asname else "")
                    target = aliases.get(alias.asname or alias.name.split(".")[0], alias.name)
                    self.outer.refs.append(
                        SymbolRef(
                            name=alias.name.split(".")[-1],
                            kind="import",
                            path=rel_str,
                            line=node.lineno,
                            context=stmt,
                            module=mod_name,
                            target=target,
                        )
                    )

            def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
                dots = "." * node.level
                mod_part = node.module or ""
                for alias in node.names:
                    as_part = f" as {alias.asname}" if alias.asname else ""
                    stmt = f"from {dots}{mod_part} import {alias.name}{as_part}"
                    local_name = alias.asname or alias.name
                    target = aliases.get(local_name, f"{mod_part}.{alias.name}" if mod_part else alias.name)
                    self.outer.refs.append(
                        SymbolRef(
                            name=alias.name,
                            kind="import",
                            path=rel_str,
                            line=node.lineno,
                            context=stmt,
                            module=mod_name,
                            target=target,
                        )
                    )

            def visit_Attribute(self, node: ast.Attribute) -> None:
                self.visit(node.value)
                receiver = ""
                if isinstance(node.value, ast.Name):
                    if node.value.id in ("self", "cls") and self.class_stack:
                        receiver = self.class_stack[-1]
                    else:
                        receiver = aliases.get(node.value.id, node.value.id)
                elif isinstance(node.value, ast.Attribute):
                    receiver = ast.unparse(node.value)
                target = f"{receiver}.{node.attr}" if receiver else node.attr
                ctx = ast.unparse(node)
                self.outer.refs.append(
                    SymbolRef(
                        name=node.attr,
                        kind="attr",
                        path=rel_str,
                        line=node.lineno,
                        context=ctx,
                        module=mod_name,
                        target=target,
                    )
                )

            def visit_Name(self, node: ast.Name) -> None:
                if (node.lineno, node.id) in def_positions and isinstance(node.ctx, ast.Store):
                    return
                target = aliases.get(node.id, node.id)
                self.outer.refs.append(
                    SymbolRef(
                        name=node.id,
                        kind="name",
                        path=rel_str,
                        line=node.lineno,
                        context=node.id,
                        module=mod_name,
                        target=target,
                    )
                )

        RefVisitor(self).visit(tree)

    # ------------------------------------------------------------------
    # Query methods
    # ------------------------------------------------------------------

    def find_defs(self, query: str) -> list[SymbolDef]:
        if "." in query:
            matches = [
                d
                for d in self.defs
                if d.fullname == query
                or d.qualname == query
                or d.fullname.endswith(f".{query}")
            ]
        else:
            matches = [d for d in self.defs if d.name == query]
        return sorted(matches, key=lambda d: (d.path, d.line, d.qualname))

    def find_refs(self, query: str) -> list[SymbolRef]:
        if "." in query:
            short = query.rsplit(".", 1)[-1]
            matches: list[SymbolRef] = []
            for r in self.refs:
                if (
                    r.target == query
                    or r.target.endswith(f".{query}")
                    or (r.kind == "attr" and r.name == short)
                ):
                    matches.append(r)
        else:
            matches = [
                r
                for r in self.refs
                if r.name == query
                or r.target == query
                or r.target.endswith(f".{query}")
            ]
        # Deduplicate identical (path, line, kind, context)
        seen: set[tuple[str, int, str, str]] = set()
        unique: list[SymbolRef] = []
        for r in sorted(matches, key=lambda r: (r.path, r.line, r.kind)):
            key = (r.path, r.line, r.kind, r.context)
            if key not in seen:
                seen.add(key)
                unique.append(r)
        return unique

    def resolve_module_name(self, spec: str) -> str | None:
        if spec in self.modules:
            return spec
        normalized = spec.replace("\\", "/").lstrip("./")
        if normalized in self.path_to_module:
            return self.path_to_module[normalized]
        # Try matching by suffix path or module suffix
        path_matches = [m for p, m in self.path_to_module.items() if p.endswith(f"/{normalized}")]
        if len(path_matches) == 1:
            return path_matches[0]
        mod_matches = [m for m in self.modules if m.endswith(f".{spec}")]
        if len(mod_matches) == 1:
            return mod_matches[0]
        return None

    def _bfs_edges(
        self,
        start: str,
        graph: dict[str, dict[str, list[ImportEdge]]],
        transitive: bool,
    ) -> list[ImportEdge]:
        if not transitive:
            edges = [e for edge_list in graph.get(start, {}).values() for e in edge_list]
            return sorted(edges, key=lambda e: (e.path, e.line, e.target_module, e.source_module))

        visited: set[str] = {start}
        queue: deque[str] = deque([start])
        collected: list[ImportEdge] = []
        while queue:
            cur = queue.popleft()
            for nxt, edge_list in sorted(graph.get(cur, {}).items()):
                collected.extend(edge_list)
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        return sorted(collected, key=lambda e: (e.path, e.line, e.source_module, e.target_module))

    def find_deps(self, module_spec: str, transitive: bool = False) -> dict[str, Any]:
        mod = self.resolve_module_name(module_spec)
        if mod is None:
            raise KeyError(f"Unknown module: {module_spec}")
        imports_edges = self._bfs_edges(mod, self.outgoing, transitive=transitive)
        imported_by_edges = self._bfs_edges(mod, self.incoming, transitive=transitive)
        imports_mods = sorted({e.target_module for e in imports_edges if e.target_module != mod})
        imported_by_mods = sorted(
            {e.source_module for e in imported_by_edges if e.source_module != mod}
        )
        return {
            "module": mod,
            "path": self.modules[mod].path,
            "transitive": transitive,
            "imports": imports_mods,
            "imported_by": imported_by_mods,
            "import_edges": [e.to_dict() for e in imports_edges],
            "imported_by_edges": [e.to_dict() for e in imported_by_edges],
        }

    def _record_runtime_dep(self, source_mod: str, target_mod: str) -> None:
        if target_mod == source_mod or target_mod not in self.modules:
            return
        self.runtime_outgoing[source_mod].add(target_mod)
        self.runtime_incoming[target_mod].add(source_mod)

    def _add_runtime_dep(
        self, source_mod: str, target_mod: str, *, include_main: bool = False
    ) -> None:
        if target_mod not in self.modules:
            return
        self._record_runtime_dep(source_mod, target_mod)
        parts = target_mod.split(".")
        for idx in range(1, len(parts)):
            parent_mod = ".".join(parts[:idx])
            if parent_mod in self.modules:
                self._record_runtime_dep(source_mod, parent_mod)
        if include_main and self.modules[target_mod].is_package:
            main_mod = f"{target_mod}.__main__"
            if main_mod in self.modules:
                self._record_runtime_dep(source_mod, main_mod)

    def _record_conservative_dep(self, mod_name: str, reason: str) -> None:
        reasons = self.conservative_deps.setdefault(mod_name, [])
        if reason not in reasons:
            reasons.append(reason)

    def _resolve_project_path(self, path_str: str) -> str | None:
        norm = path_str.replace("\\", "/").lstrip("./")
        if not norm:
            return None
        if norm in self.path_to_module:
            return self.path_to_module[norm]
        if f"src/{norm}" in self.path_to_module:
            return self.path_to_module[f"src/{norm}"]
        if "/" in norm and norm.endswith(".py"):
            matches = [m for p, m in self.path_to_module.items() if p.endswith(f"/{norm}")]
            if len(matches) == 1:
                return matches[0]
        return None

    @staticmethod
    def _extract_path_string(node: ast.AST, bindings: dict[str, str]) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return bindings.get(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            right = CodeIndex._extract_path_string(node.right, bindings)
            if right is None:
                return None
            left = CodeIndex._extract_path_string(node.left, bindings)
            if left:
                return f"{left.rstrip('/')}/{right.lstrip('/')}"
            return right.lstrip("/")
        if isinstance(node, ast.Call):
            func_name = ""
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
            if func_name in ("str", "Path") and len(node.args) == 1 and not node.keywords:
                return CodeIndex._extract_path_string(node.args[0], bindings)
            if func_name == "join" and node.args:
                parts: list[str] = []
                for arg in node.args:
                    val = CodeIndex._extract_path_string(arg, bindings)
                    if val is None:
                        if parts:
                            return None
                        continue
                    parts.append(val.strip("/"))
                return "/".join(p for p in parts if p) if parts else None
        return None

    @staticmethod
    def _is_python_argv(elts: list[ast.expr]) -> bool:
        if not elts:
            return False
        first = elts[0]
        if isinstance(first, ast.Attribute) and first.attr == "executable":
            return True
        if isinstance(first, ast.Name) and first.id in (
            "executable",
            "python",
            "PYTHON",
            "PY",
            "sys_executable",
        ):
            return True
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return bool(_PYTHON_BIN_RE.match(Path(first.value).name))
        return False

    @staticmethod
    def _call_fullname(func: ast.expr, local_aliases: dict[str, str]) -> str:
        if isinstance(func, ast.Name):
            return local_aliases.get(func.id, func.id)
        if isinstance(func, ast.Attribute):
            base = CodeIndex._call_fullname(func.value, local_aliases)
            return f"{base}.{func.attr}" if base else func.attr
        return ""

    @staticmethod
    def _get_call_arg(
        node: ast.Call, pos: int, kw_name: str
    ) -> ast.expr | None:
        if len(node.args) > pos:
            return node.args[pos]
        for kw in node.keywords:
            if kw.arg == kw_name:
                return kw.value
        return None

    def _index_runtime_deps(self, mod_name: str, rel_str: str, tree: ast.Module) -> None:
        # Collect stdlib/local import aliases for resolving importlib/runpy/builtins calls.
        local_aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    local = alias.asname or alias.name.split(".")[0]
                    if alias.asname:
                        local_aliases[local] = alias.name
                    else:
                        local_aliases[local] = alias.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    local = alias.asname or alias.name
                    local_aliases[local] = f"{node.module}.{alias.name}"

        # Collect simple top-level constant path bindings (e.g. SCRIPT = ROOT / "scripts" / "batch.py").
        bindings: dict[str, str] = {}
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                target = stmt.targets[0]
                if isinstance(target, ast.Name):
                    val = self._extract_path_string(stmt.value, bindings)
                    if val is not None:
                        bindings[target.id] = val
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value:
                val = self._extract_path_string(stmt.value, bindings)
                if val is not None:
                    bindings[stmt.target.id] = val

        for node in ast.walk(tree):
            if isinstance(node, (ast.List, ast.Tuple)):
                elts = node.elts
                is_py = self._is_python_argv(elts)
                for idx, elt in enumerate(elts):
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        if elt.value == "-m" and idx + 1 < len(elts):
                            nxt = elts[idx + 1]
                            if isinstance(nxt, ast.Constant) and isinstance(nxt.value, str):
                                resolved = self._resolve_module_candidate(mod_name, nxt.value)
                                if resolved:
                                    self._add_runtime_dep(mod_name, resolved, include_main=True)
                            elif is_py:
                                self._record_conservative_dep(
                                    mod_name,
                                    f"{rel_str}:{elt.lineno}: unresolvable python -m invocation ({ast.unparse(node)})",
                                )
                        elif elt.value.startswith("-m") and len(elt.value) > 2:
                            resolved = self._resolve_module_candidate(mod_name, elt.value[2:])
                            if resolved:
                                self._add_runtime_dep(mod_name, resolved, include_main=True)
                    if is_py and idx > 0:
                        p_str = self._extract_path_string(elt, bindings)
                        if p_str:
                            target_mod = self._resolve_project_path(p_str)
                            if target_mod:
                                self._add_runtime_dep(mod_name, target_mod)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = node.value
                if "-m" in text:
                    for m in _SHELL_PY_M_RE.finditer(text):
                        resolved = self._resolve_module_candidate(mod_name, m.group(1))
                        if resolved:
                            self._add_runtime_dep(mod_name, resolved, include_main=True)
                if ".py" in text:
                    for m in _SHELL_PY_SCRIPT_RE.finditer(text):
                        target_mod = self._resolve_project_path(m.group(1))
                        if target_mod:
                            self._add_runtime_dep(mod_name, target_mod)
            elif isinstance(node, ast.Call):
                call_name = self._call_fullname(node.func, local_aliases)
                if call_name in ("importlib.import_module", "__import__", "builtins.__import__"):
                    arg = self._get_call_arg(node, 0, "name")
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        target_name = arg.value
                        if target_name.startswith("."):
                            pkg_arg = self._get_call_arg(node, 1, "package")
                            if isinstance(pkg_arg, ast.Constant) and isinstance(pkg_arg.value, str):
                                dots = len(target_name) - len(target_name.lstrip("."))
                                tail = target_name.lstrip(".")
                                pkg_parts = pkg_arg.value.split(".")
                                base = pkg_parts[: len(pkg_parts) - (dots - 1)] if dots > 1 else pkg_parts
                                target_name = ".".join([*base, tail]) if tail else ".".join(base)
                            else:
                                self._record_conservative_dep(
                                    mod_name,
                                    f"{rel_str}:{node.lineno}: unresolvable relative dynamic import ({ast.unparse(node)})",
                                )
                                continue
                        resolved = self._resolve_module_candidate(mod_name, target_name)
                        if resolved:
                            self._add_runtime_dep(mod_name, resolved)
                    else:
                        self._record_conservative_dep(
                            mod_name,
                            f"{rel_str}:{node.lineno}: unresolvable dynamic import ({ast.unparse(node)})",
                        )
                elif call_name == "importlib.util.spec_from_file_location":
                    loc = self._get_call_arg(node, 1, "location")
                    p_str = self._extract_path_string(loc, bindings) if loc is not None else None
                    if p_str is not None:
                        target_mod = self._resolve_project_path(p_str)
                        if target_mod:
                            self._add_runtime_dep(mod_name, target_mod)
                    else:
                        self._record_conservative_dep(
                            mod_name,
                            f"{rel_str}:{node.lineno}: unresolvable dynamic file load ({ast.unparse(node)})",
                        )
                elif call_name == "importlib.util.find_spec":
                    arg = self._get_call_arg(node, 0, "name")
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        resolved = self._resolve_module_candidate(mod_name, arg.value)
                        if resolved:
                            self._add_runtime_dep(mod_name, resolved)
                    else:
                        self._record_conservative_dep(
                            mod_name,
                            f"{rel_str}:{node.lineno}: unresolvable dynamic find_spec ({ast.unparse(node)})",
                        )
                elif call_name == "runpy.run_module":
                    arg = self._get_call_arg(node, 0, "mod_name")
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        resolved = self._resolve_module_candidate(mod_name, arg.value)
                        if resolved:
                            self._add_runtime_dep(mod_name, resolved, include_main=True)
                    else:
                        self._record_conservative_dep(
                            mod_name,
                            f"{rel_str}:{node.lineno}: unresolvable dynamic runpy.run_module ({ast.unparse(node)})",
                        )
                elif call_name == "runpy.run_path":
                    arg = self._get_call_arg(node, 0, "path_name")
                    p_str = self._extract_path_string(arg, bindings) if arg is not None else None
                    if p_str is not None:
                        target_mod = self._resolve_project_path(p_str)
                        if target_mod:
                            self._add_runtime_dep(mod_name, target_mod)
                    else:
                        self._record_conservative_dep(
                            mod_name,
                            f"{rel_str}:{node.lineno}: unresolvable dynamic runpy.run_path ({ast.unparse(node)})",
                        )
                elif call_name in ("exec", "builtins.exec", "eval", "builtins.eval"):
                    self._record_conservative_dep(
                        mod_name,
                        f"{rel_str}:{node.lineno}: dynamic code execution ({ast.unparse(node)})",
                    )

    @staticmethod
    def _text_fallback_needles(
        file_spec: str, mod_name: str | None
    ) -> tuple[list[str], list[str]]:
        """Return (strong_needles, weak_basename_needles) for text fallback matching."""
        norm = file_spec.replace("\\", "/").lstrip("./")
        strong: list[str] = []
        weak: list[str] = []
        if norm:
            strong.append(norm)
            if norm.startswith("src/"):
                strong.append(norm[4:])
            basename = Path(norm).name
            if basename and basename not in ("__init__.py", "__main__.py"):
                weak.append(basename)
        if mod_name:
            strong.append(mod_name)
        return list(dict.fromkeys(strong)), list(dict.fromkeys(weak))

    @staticmethod
    def _needle_matches_source(needle: str, source: str) -> bool:
        if "/" in needle or needle.endswith(".py"):
            pattern = rf"(?<![A-Za-z0-9_.-]){re.escape(needle)}(?![A-Za-z0-9_.-])"
        else:
            pattern = rf"(?<![A-Za-z0-9_]){re.escape(needle)}(?![A-Za-z0-9_])"
        return bool(re.search(pattern, source))

    def compute_impact(self, files: list[str]) -> dict[str, Any]:
        changed_modules: list[str] = []
        unmatched_files: list[str] = []
        parse_error_by_path = {e["path"]: e["error"] for e in self.parse_errors}
        changed_parse_errors: list[dict[str, Any]] = []
        fallback_reasons: list[str] = []

        for f in files:
            norm = f.replace("\\", "/").lstrip("./")
            if norm in parse_error_by_path:
                err_info = {"path": norm, "error": parse_error_by_path[norm]}
                changed_parse_errors.append(err_info)
                fallback_reasons.append(f"parse error in {norm}: {parse_error_by_path[norm]}")
                continue
            mod = self.resolve_module_name(f)
            if mod is not None:
                if mod not in changed_modules:
                    changed_modules.append(mod)
            else:
                unmatched_files.append(f)
                fallback_reasons.append(f"deleted or unmatched file: {f}")

        if self.parse_errors and not changed_parse_errors:
            for err in self.parse_errors:
                fallback_reasons.append(f"index parse error in {err['path']}: {err['error']}")

        visited: set[str] = set(changed_modules)
        queue: deque[str] = deque(changed_modules)
        while queue:
            cur = queue.popleft()
            for dep in sorted(self.incoming.get(cur, {})):
                if dep not in visited:
                    visited.add(dep)
                    queue.append(dep)
            for dep in sorted(self.runtime_incoming.get(cur, set())):
                if dep not in visited:
                    visited.add(dep)
                    queue.append(dep)

        # Tests with unresolvable dynamic loading conservatively depend on all project modules.
        conservative_reasons: list[str] = []
        has_project_change = any(not self.modules[m].is_test for m in changed_modules)
        if has_project_change and self.conservative_deps:
            cons_queue: deque[str] = deque()
            for mod_name, reasons in sorted(self.conservative_deps.items()):
                conservative_reasons.extend(reasons)
                if mod_name not in visited:
                    visited.add(mod_name)
                    cons_queue.append(mod_name)
            while cons_queue:
                cur = cons_queue.popleft()
                for dep in sorted(self.incoming.get(cur, {})):
                    if dep not in visited:
                        visited.add(dep)
                        cons_queue.append(dep)

        # Conservative text-matching fallback: strong needles (full relative path or module/package
        # name) count as affected; basename-only matches are downgraded to possible_tests.
        fallback_matched_tests: list[str] = []
        possible_tests: list[str] = []
        strong_needles: list[str] = []
        weak_needles: list[str] = []
        for f in files:
            mod = self.resolve_module_name(f)
            s_needles, w_needles = self._text_fallback_needles(f, mod)
            strong_needles.extend(s_needles)
            weak_needles.extend(w_needles)
        strong_needles = list(dict.fromkeys(strong_needles))
        weak_needles = list(dict.fromkeys(weak_needles))

        if strong_needles:
            for test_mod, source in self.test_sources.items():
                if test_mod not in visited and any(
                    self._needle_matches_source(n, source) for n in strong_needles
                ):
                    visited.add(test_mod)
                    fallback_matched_tests.append(self.modules[test_mod].path)

        if weak_needles:
            for test_mod, source in self.test_sources.items():
                if test_mod not in visited and any(
                    self._needle_matches_source(n, source) for n in weak_needles
                ):
                    possible_tests.append(self.modules[test_mod].path)

        recommend_full_suite = bool(fallback_reasons)
        if recommend_full_suite:
            for mod_name, info in self.modules.items():
                if info.is_test:
                    visited.add(mod_name)
            possible_tests = []

        affected_modules = sorted(visited)
        affected_tests = sorted(
            self.modules[m].path for m in affected_modules if self.modules[m].is_test
        )
        patterns = [Path(p).name for p in affected_tests]
        src_dir = (self.root / "src").resolve() if (self.root / "src").is_dir() else self.root.resolve()
        env_prefix = f"env PYTHONPATH={shlex.quote(str(src_dir))} PYTHONDONTWRITEBYTECODE=1"
        py_exec = shlex.quote(sys.executable)
        if recommend_full_suite:
            suggested_commands = [f"{env_prefix} {py_exec} -m unittest discover -s tests"]
        else:
            suggested_commands = [
                f"{env_prefix} {py_exec} -m unittest discover -s tests -p {shlex.quote(pat)}"
                for pat in patterns
            ]

        limitations = IMPACT_LIMITATIONS
        if conservative_reasons:
            limitations = (
                f"{IMPACT_LIMITATIONS} Conservative dynamic-load dependencies applied: "
                + "; ".join(conservative_reasons)
            )

        return {
            "input_files": files,
            "changed_modules": changed_modules,
            "unmatched_files": unmatched_files,
            "parse_errors": changed_parse_errors or self.parse_errors,
            "recommend_full_suite": recommend_full_suite,
            "fallback_reasons": fallback_reasons,
            "conservative_reasons": conservative_reasons,
            "fallback_matched_tests": sorted(fallback_matched_tests),
            "possible_tests": sorted(possible_tests),
            "affected_modules": [
                {"module": m, "path": self.modules[m].path} for m in affected_modules
            ],
            "affected_tests": affected_tests,
            "test_patterns": patterns,
            "suggested_commands": suggested_commands,
            "limitations": limitations,
        }

    def get_outline(self, file_spec: str) -> dict[str, Any]:
        mod = self.resolve_module_name(file_spec)
        if mod is None:
            raise KeyError(f"Unknown file: {file_spec}")
        info = self.modules[mod]
        items = sorted(info.defs, key=lambda d: (d.line, d.qualname))
        return {
            "module": mod,
            "path": info.path,
            "items": [d.to_dict() for d in items],
        }


def _git_diff_files(root: Path, base: str) -> list[str]:
    rev = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{base}^{{commit}}"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    if rev.returncode != 0 or not rev.stdout.strip():
        raise ValueError(f"Invalid git base revision: {base}")
    commit_sha = rev.stdout.strip().splitlines()[0]
    completed = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", commit_sha, "--"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return [line.strip() for line in completed.stdout.splitlines() if line.strip()]


def _format_defs_text(defs: list[SymbolDef]) -> str:
    if not defs:
        return "(no definitions found)"
    return "\n".join(
        f"{d.path}:{d.line}  {d.kind} {d.qualname} ({d.signature})"
        if d.signature and d.kind != "constant"
        else f"{d.path}:{d.line}  {d.kind} {d.qualname}"
        for d in defs
    )


def _format_refs_text(refs: list[SymbolRef]) -> str:
    lines = [f"{r.path}:{r.line}  {r.kind}: {r.context}" for r in refs]
    if not lines:
        lines.append("(no references found)")
    lines.append(f"# Note: {STATIC_LIMITATIONS}")
    return "\n".join(lines)


def _format_deps_text(data: dict[str, Any], index: CodeIndex) -> str:
    lines: list[str] = []
    for edge in data["import_edges"]:
        target_path = index.modules[edge["target_module"]].path
        lines.append(f"{edge['path']}:{edge['line']}  imports {edge['target_module']} ({target_path})")
    for edge in data["imported_by_edges"]:
        lines.append(f"{edge['path']}:{edge['line']}  imported_by {edge['source_module']}")
    if not lines:
        lines.append(f"{data['path']}:1  (no project-internal dependencies)")
    return "\n".join(lines)


def _format_impact_text(data: dict[str, Any]) -> str:
    lines: list[str] = []
    for reason in data.get("fallback_reasons", []):
        lines.append(f"# WARNING: {reason}")
    for reason in data.get("conservative_reasons", []):
        lines.append(f"# conservative: {reason}")
    if data.get("recommend_full_suite"):
        lines.append("# fallback: recommend full test suite")
    for item in data["affected_modules"]:
        lines.append(f"{item['path']}:1  affected module: {item['module']}")
    for test_path in data["affected_tests"]:
        pat = Path(test_path).name
        lines.append(f"{test_path}:1  test (-p {pat})")
    if data.get("possible_tests"):
        lines.append("# possibly related tests (basename match only, not required):")
        for test_path in data["possible_tests"]:
            lines.append(f"  {test_path}:1  possible test")
    if data.get("suggested_commands"):
        lines.append("# suggested unittest commands:")
        for cmd in data["suggested_commands"]:
            lines.append(f"  {cmd}")
    if not data["affected_modules"] and not data.get("fallback_reasons"):
        lines.append("(no affected modules)")
    lines.append(f"# Note: {data.get('limitations', IMPACT_LIMITATIONS)}")
    return "\n".join(lines)


def _format_outline_text(data: dict[str, Any]) -> str:
    items = data["items"]
    if not items:
        return f"{data['path']}:1  (no top-level symbols)"
    lines: list[str] = []
    for item in items:
        indent = "  " * item["qualname"].count(".")
        desc = item["signature"] if item["signature"] else item["qualname"]
        lines.append(f"{item['path']}:{item['line']}  {indent}{desc} (L{item['line']}-L{item['end_line']})")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="Emit JSON output")
    common.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help="Repository root containing src/, tests/, scripts/",
    )

    parser = argparse.ArgumentParser(
        description="Lightweight AST-based codemap for src/, tests/, and scripts/."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_defs = sub.add_parser("defs", parents=[common], help="Find symbol definitions")
    p_defs.add_argument("name", help="Symbol name, Class.method, or module.symbol")

    p_refs = sub.add_parser("refs", parents=[common], help="Find symbol references")
    p_refs.add_argument("name", help="Symbol name, Class.method, or module.symbol")

    p_deps = sub.add_parser("deps", parents=[common], help="Show module dependencies")
    p_deps.add_argument("module", help="Module name or file path")
    p_deps.add_argument("--transitive", action="store_true", help="Include transitive closure")

    p_impact = sub.add_parser(
        "impact", parents=[common], help="Compute affected modules and tests"
    )
    p_impact.add_argument("files", nargs="*", help="Changed file paths")
    p_impact.add_argument("--git", dest="git_base", help="Use git diff --name-only BASE")

    p_outline = sub.add_parser("outline", parents=[common], help="Show file symbol outline")
    p_outline.add_argument("file", help="Python file path or module name")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = args.root.resolve()
    index = CodeIndex(root)

    if args.command == "defs":
        defs = index.find_defs(args.name)
        if args.json:
            print(json.dumps({"query": args.name, "defs": [d.to_dict() for d in defs]}, indent=2))
        else:
            print(_format_defs_text(defs))
        return 0

    if args.command == "refs":
        refs = index.find_refs(args.name)
        if args.json:
            print(
                json.dumps(
                    {
                        "query": args.name,
                        "refs": [r.to_dict() for r in refs],
                        "limitations": STATIC_LIMITATIONS,
                    },
                    indent=2,
                )
            )
        else:
            print(_format_refs_text(refs))
        return 0

    if args.command == "deps":
        try:
            data = index.find_deps(args.module, transitive=args.transitive)
        except KeyError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(data, indent=2))
        else:
            print(_format_deps_text(data, index))
        return 0

    if args.command == "impact":
        files = list(args.files)
        if args.git_base:
            try:
                files.extend(_git_diff_files(root, args.git_base))
            except (subprocess.CalledProcessError, ValueError) as exc:
                print(f"git diff failed: {exc}", file=sys.stderr)
                return 1
        data = index.compute_impact(files)
        if args.json:
            print(json.dumps(data, indent=2))
        else:
            print(_format_impact_text(data))
        return 0

    if args.command == "outline":
        try:
            data = index.get_outline(args.file)
        except KeyError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(data, indent=2))
        else:
            print(_format_outline_text(data))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
