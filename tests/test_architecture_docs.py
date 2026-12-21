import ast
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ARCH_DIR = REPO_ROOT / 'docs' / 'architecture'


def _extract_frozenset_strings(path: Path, name: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    call = node.value
                    if (isinstance(call, ast.Call)
                            and isinstance(call.func, ast.Name)
                            and call.func.id == 'frozenset'
                            and len(call.args) == 1
                            and isinstance(call.args[0], (ast.Set, ast.List, ast.Tuple))):
                        return {
                            elt.value
                            for elt in call.args[0].elts
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                        }
    raise AssertionError(f'无法在 {path.relative_to(REPO_ROOT)} 中通过 AST 解析 {name}')


def _has_string_literal_in_method(path: Path, class_name: str, method_name: str, literal: str) -> bool:
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == method_name:
                    for sub in ast.walk(item):
                        if isinstance(sub, ast.Constant) and sub.value == literal:
                            return True
    return False


def _extract_state_diagram_edges(doc_path: Path) -> set[tuple[str, str]]:
    text = doc_path.read_text(encoding='utf-8')
    match = re.search(r'```mermaid\s*\n\s*stateDiagram-v2\b(.*?)```', text, re.DOTALL)
    if not match:
        raise AssertionError(f'{doc_path.relative_to(REPO_ROOT)} 缺少 stateDiagram-v2 Mermaid 代码块')
    body = match.group(1)
    edges: set[tuple[str, str]] = set()
    transition_re = re.compile(r'^\s*([A-Za-z0-9_\[\]\*]+)\s*-->\s*([A-Za-z0-9_\[\]\*]+)(?:\s*:.*)?$')
    for line in body.splitlines():
        m = transition_re.match(line)
        if not m:
            continue
        edges.add((m.group(1), m.group(2)))
    return edges


def _extract_result_fields_states(gateway_path: Path) -> set[str]:
    tree = ast.parse(gateway_path.read_text(encoding='utf-8'), filename=str(gateway_path))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == 'result_fields':
            for sub in ast.walk(node):
                if isinstance(sub, ast.Compare) and any(isinstance(op, ast.NotIn) for op in sub.ops):
                    for comp in sub.comparators:
                        if isinstance(comp, ast.Set):
                            return {
                                elt.value
                                for elt in comp.elts
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                            }
    raise AssertionError(f'无法在 {gateway_path.relative_to(REPO_ROOT)} 的 result_fields 中解析状态集合')


# 经源码核实的完整允许状态迁移边集合（含终态收敛到 [*]）；
# 代码新增或删除状态迁移时，必须同步更新 docs/architecture/task-state-machine.md 与此集合。
ALLOWED_STATE_TRANSITIONS = {
    ('[*]', 'queued'),  # store.py:264 Store.create
    ('queued', 'running'),  # scheduler.py:249 _dispatch_tasks
    ('running', 'queued'),  # scheduler.py:255 _dispatch_tasks 线程启动失败回退
    ('queued', 'cancelled'),  # service.py:926 Service.cancel
    ('queued', 'failed'),  # scheduler.py:211,222 隔离不支持 / AGENT_UNAVAILABLE
    ('queued', 'interrupted'),  # scheduler.py:217 WORKSPACE_UNCERTAIN
    ('running', 'waiting_for_user'),  # service.py:1071 _execute_task waiting_for_user 事件
    ('waiting_for_user', 'running'),  # service.py:917,1071 / adapters/muse_wait.py:87
    ('running', 'cancelling'),  # service.py:929 Service.cancel
    ('waiting_for_user', 'cancelling'),  # service.py:929 Service.cancel
    ('running', 'succeeded'),  # service.py:1107,1274 _execute_task / _finish_execution
    ('running', 'failed'),  # service.py:996,1114,1135,1254,1274 / scheduler.py:362
    ('running', 'timed_out'),  # service.py:1107,1114,1117,1274
    ('running', 'cancelled'),  # service.py:1107,1114,1274
    ('running', 'delivery_unknown'),  # service.py:1114,1274 DELIVERY_UNKNOWN
    ('running', 'interrupted'),  # store.py:664 Store.recover / service.py:1114,1124,1274
    ('waiting_for_user', 'timed_out'),  # adapters/muse_wait.py:84 / service.py:1107,1114,1117,1274
    ('waiting_for_user', 'cancelled'),  # service.py:1107,1114,1274
    ('waiting_for_user', 'failed'),  # scheduler.py:362 / service.py:1135,1274
    ('waiting_for_user', 'interrupted'),  # store.py:664 Store.recover / service.py:1114,1124,1274
    ('cancelling', 'cancelled'),  # service.py:1107,1114,1262-1263,1274
    ('cancelling', 'timed_out'),  # service.py:1107,1114,1117,1262-1263,1274
    ('cancelling', 'failed'),  # scheduler.py:362 / service.py:1135,1274
    ('cancelling', 'interrupted'),  # store.py:664 Store.recover / service.py:1114,1124,1274
    ('cancelling', 'delivery_unknown'),  # service.py:1114,1274 DELIVERY_UNKNOWN
    ('interrupted', 'succeeded'),  # service.py:426,463 / store.py:586 apply_reconcile
    ('delivery_unknown', 'succeeded'),  # service.py:426,463 / store.py:586 apply_reconcile
    ('interrupted', '[*]'),  # models.py TERMINAL
    ('delivery_unknown', '[*]'),  # models.py TERMINAL
    ('succeeded', '[*]'),  # models.py TERMINAL
    ('failed', '[*]'),  # models.py TERMINAL
    ('timed_out', '[*]'),  # models.py TERMINAL
    ('cancelled', '[*]'),  # models.py TERMINAL
}


def _defined_symbols_in_file(path: Path) -> tuple[set[str], dict[str, set[str]]]:
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    top_level: set[str] = set()
    classes: dict[str, set[str]] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            top_level.add(node.name)
        elif isinstance(node, ast.ClassDef):
            top_level.add(node.name)
            members: set[str] = set()
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    members.add(item.name)
                elif isinstance(item, ast.Assign):
                    for target in item.targets:
                        if isinstance(target, ast.Name):
                            members.add(target.id)
                elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    members.add(item.target.id)
            classes[node.name] = members
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    top_level.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            top_level.add(node.target.id)
    return top_level, classes


class ArchitectureDocsTests(unittest.TestCase):
    def test_state_machine_matches_code_states(self):
        models_path = REPO_ROOT / 'src' / 'agent_hub' / 'models.py'
        store_path = REPO_ROOT / 'src' / 'agent_hub' / 'store.py'
        gateway_path = REPO_ROOT / 'src' / 'agent_hub' / 'gateway.py'
        doc_path = ARCH_DIR / 'task-state-machine.md'

        terminal = _extract_frozenset_strings(models_path, 'TERMINAL')
        worker_held = _extract_frozenset_strings(store_path, 'WORKER_HELD_STATES')
        self.assertTrue(
            _has_string_literal_in_method(store_path, 'Store', 'create', 'queued'),
            'src/agent_hub/store.py 的 Store.create 中未找到初始状态 queued',
        )
        code_states = terminal | worker_held | {'queued'}
        gateway_states = _extract_result_fields_states(gateway_path)
        self.assertEqual(
            code_states,
            gateway_states,
            f'gateway.result_fields 状态集合与 models/store 不一致：'
            f'仅在 models/store={sorted(code_states - gateway_states)}，'
            f'仅在 gateway={sorted(gateway_states - code_states)}',
        )

        doc_edges = _extract_state_diagram_edges(doc_path)
        doc_states = {ep for edge in doc_edges for ep in edge if ep != '[*]'}

        missing = sorted(code_states - doc_states)
        extra = sorted(doc_states - code_states)
        self.assertEqual(
            (missing, extra),
            ([], []),
            f'请同步更新 docs/architecture/task-state-machine.md 的 stateDiagram-v2 状态图：'
            f'文档缺失状态={missing}，文档多出不存在的状态={extra}',
        )

        missing_edges = sorted(ALLOWED_STATE_TRANSITIONS - doc_edges)
        extra_edges = sorted(doc_edges - ALLOWED_STATE_TRANSITIONS)
        self.assertEqual(
            (missing_edges, extra_edges),
            ([], []),
            f'docs/architecture/task-state-machine.md 的 stateDiagram-v2 迁移边与 '
            f'tests/test_architecture_docs.py 中的 ALLOWED_STATE_TRANSITIONS 不一致；'
            f'若源码有真实变更请同步更新文档与 ALLOWED_STATE_TRANSITIONS，否则请修正文档状态图：'
            f'文档缺少迁移边={missing_edges}，文档多出非法迁移边={extra_edges}',
        )

    def test_backtick_paths_and_symbols_exist(self):
        code_docs = sorted(ARCH_DIR.glob('*.md'))
        self.assertTrue(code_docs, 'docs/architecture/ 下未找到任何文档')

        symbol_cache: dict[Path, tuple[set[str], dict[str, set[str]]]] = {}
        backtick_re = re.compile(r'`([^`\n]+)`')

        for doc in code_docs:
            rel_doc = doc.relative_to(REPO_ROOT)
            text = doc.read_text(encoding='utf-8')
            for token in backtick_re.findall(text):
                if '<' in token or '>' in token:
                    continue
                if '/' in token and token.endswith(('.py', '.md')):
                    target = REPO_ROOT / token
                    self.assertTrue(
                        target.is_file(),
                        f'{rel_doc} 中的路径引用 `{token}` 不存在，请更新文档或修正路径',
                    )
                elif token.startswith(('agent_hub.', 'scripts.')):
                    parts = token.split('.')
                    if parts[0] == 'agent_hub':
                        self.assertGreaterEqual(
                            len(parts), 3,
                            f'{rel_doc} 中的符号引用 `{token}` 格式不正确，应为 agent_hub.<module>.<symbol>',
                        )
                        mod_path = REPO_ROOT / 'src' / 'agent_hub' / f'{parts[1]}.py'
                        member_parts = parts[2:]
                    else:
                        self.assertGreaterEqual(
                            len(parts), 3,
                            f'{rel_doc} 中的符号引用 `{token}` 格式不正确，应为 scripts.<module>.<symbol>',
                        )
                        mod_path = REPO_ROOT / 'scripts' / f'{parts[1]}.py'
                        member_parts = parts[2:]

                    self.assertTrue(
                        mod_path.is_file(),
                        f'{rel_doc} 中的符号引用 `{token}` 对应源文件 {mod_path.relative_to(REPO_ROOT)} 不存在',
                    )
                    if mod_path not in symbol_cache:
                        symbol_cache[mod_path] = _defined_symbols_in_file(mod_path)
                    top_level, classes = symbol_cache[mod_path]

                    if len(member_parts) == 1:
                        self.assertIn(
                            member_parts[0], top_level,
                            f'{rel_doc} 中的符号 `{token}` 未在 {mod_path.relative_to(REPO_ROOT)} 顶层定义',
                        )
                    elif len(member_parts) == 2:
                        cls_name, method_name = member_parts
                        self.assertIn(
                            cls_name, classes,
                            f'{rel_doc} 中的类 `{token}` 未在 {mod_path.relative_to(REPO_ROOT)} 中定义',
                        )
                        self.assertIn(
                            method_name, classes[cls_name],
                            f'{rel_doc} 中的成员 `{token}` 未在类 {cls_name} 中定义',
                        )
                    else:
                        self.fail(f'{rel_doc} 中的符号引用 `{token}` 层级过深，最多支持 Class.method')

    def test_readme_index_covers_all_architecture_docs(self):
        readme = ARCH_DIR / 'README.md'
        self.assertTrue(readme.is_file(), '缺少 docs/architecture/README.md')
        text = readme.read_text(encoding='utf-8')
        listed = set(re.findall(r'\[[^\]]+\]\(([A-Za-z0-9_.-]+\.md)\)', text))
        self.assertTrue(listed, 'docs/architecture/README.md 中未列出任何文档链接')

        for name in sorted(listed):
            self.assertTrue(
                (ARCH_DIR / name).is_file(),
                f'docs/architecture/README.md 索引中的 {name} 不存在',
            )

        actual = {p.name for p in ARCH_DIR.glob('*.md') if p.name != 'README.md'}
        missing_from_index = sorted(actual - listed)
        self.assertEqual(
            missing_from_index,
            [],
            f'以下 docs/architecture/ 文档未在 README.md 中索引：{missing_from_index}',
        )


if __name__ == '__main__':
    unittest.main()
