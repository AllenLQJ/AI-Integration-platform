"""Unit tests for scripts/retro.py."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from agent_hub.store import Store
from agent_hub.work_items import WorkItems

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('retro', ROOT / 'scripts' / 'retro.py')
retro = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(retro)


def _snapshot_dir(directory: Path) -> dict[str, tuple[int, int, str]]:
    snap: dict[str, tuple[int, int, str]] = {}
    for path in sorted(directory.rglob('*')):
        if path.is_file():
            st = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            snap[str(path.relative_to(directory))] = (st.st_mtime_ns, st.st_size, digest)
    return snap


def _add_task(
    store: Store,
    *,
    request_id: str,
    state: str,
    agent: str = 'antigravity',
    work_item_id: str | None = None,
    relation: str = 'development',
    related_task_id: str | None = None,
    parent_id: str | None = None,
    result: dict | None = None,
    result_dir: Path | None = None,
    error: str | None = None,
    prompt: str = 'task prompt',
    created: float | None = None,
) -> dict:
    spec = {'agent': agent, 'prompt': prompt}
    if work_item_id:
        spec['work_item_id'] = work_item_id
    if parent_id:
        spec['parent_id'] = parent_id
    task = store.create(request_id, spec)
    tid = task['id']
    now = created if created is not None else time.time()

    stored_result = None
    if result is not None:
        if result_dir is not None:
            result_dir.mkdir(parents=True, exist_ok=True)
            res_path = result_dir / f'{tid}.json'
            res_path.write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
            stored_result = {'path': str(res_path)}
        else:
            stored_result = dict(result)

    with store.connection(write=True) as db:
        row = db.execute('SELECT data FROM tasks WHERE id=?', (tid,)).fetchone()
        data = json.loads(row['data'])
        if stored_result is not None:
            data['result'] = stored_result
        if error is not None:
            data['error'] = error
        db.execute(
            'UPDATE tasks SET state=?, data=?, created=?, updated=? WHERE id=?',
            (state, json.dumps(data, ensure_ascii=False), now, now, tid),
        )
        if work_item_id:
            db.execute(
                'INSERT INTO work_item_members(work_item_id, task_id, relation, related_task_id, linked_at) '
                'VALUES (?,?,?,?,?)',
                (work_item_id, tid, relation, related_task_id, now),
            )
    return store.get(tid)


class RetroParsingTests(unittest.TestCase):
    def test_parse_review_verdict(self):
        self.assertEqual(retro.parse_review_verdict('PASS\n\nAll good.'), 'PASS')
        self.assertEqual(retro.parse_review_verdict('FAIL\n- **P1** bug'), 'FAIL')
        self.assertEqual(
            retro.parse_review_verdict('我会先确认 HEAD，再只读核对。\nFAIL\n- **P1** issue'),
            'FAIL',
        )
        # Inline prose mentioning PASS must not mask a standalone FAIL line.
        self.assertEqual(
            retro.parse_review_verdict(
                '正文说明：PASS 是通过时的预期输出。\n\nFAIL\n- P1 `a.py:1` 缺陷'
            ),
            'FAIL',
        )
        self.assertEqual(retro.parse_review_verdict('PASS', state='failed'), 'UNKNOWN')
        self.assertEqual(retro.parse_review_verdict('没有明确结论的文本'), 'UNKNOWN')

    def test_parse_review_verdict_ignores_code_and_quotes_and_flags_ambiguity(self):
        # Fenced code block containing standalone PASS must not preempt real FAIL.
        code_then_fail = (
            '复现示例：\n'
            '```text\n'
            'PASS\n'
            '```\n\n'
            'FAIL\n'
            '- P1 `scripts/retro.py:286`：代码块误判。\n'
        )
        self.assertEqual(retro.parse_review_verdict(code_then_fail), 'FAIL')

        # Tilde fence and Markdown blockquote containing PASS must be ignored.
        quote_and_tilde = (
            '> PASS\n'
            '~~~md\n'
            'PASS\n'
            '~~~\n'
            'FAIL\n'
        )
        self.assertEqual(retro.parse_review_verdict(quote_and_tilde), 'FAIL')

        # Ambiguous standalone PASS and FAIL outside code/quotes must return UNKNOWN.
        ambiguous = 'PASS\n\n核对发现新问题：\n\nFAIL\n'
        self.assertEqual(retro.parse_review_verdict(ambiguous), 'UNKNOWN')

    def test_parse_review_findings_bare_line_start_severity(self):
        bare_reply = (
            'FAIL\n'
            'P0 src/agent_hub/store.py:120 终态被普通更新改写\n'
            'P1 scripts/retro.py:39-43：无列表符号的合法格式无法提取\n'
            '**P1** `docs/retro.md:10`：缺少说明\n'
            'P2 scripts/retro.py:900：可选优化\n'
            '```\n'
            'P1 fake/in_code.py:1：代码块内示例不应提取\n'
            '```\n'
        )
        findings, p2_count = retro.parse_review_findings(bare_reply)
        self.assertEqual(len(findings), 3)
        self.assertEqual([f['severity'] for f in findings], ['P0', 'P1', 'P1'])
        self.assertEqual(findings[0]['locations'], ['src/agent_hub/store.py:120'])
        self.assertEqual(findings[1]['locations'], ['scripts/retro.py:39-43'])
        self.assertEqual(findings[2]['locations'], ['docs/retro.md:10'])
        self.assertEqual(p2_count, 1)

    def test_parse_review_findings_and_p1_count(self):
        inline_reply = (
            'FAIL\n'
            '- **P0** `src/agent_hub/store.py:120`：终态被普通更新改写。\n'
            '- **P1（未完全修复）** `src/agent_hub/client.py:293-313`：截止时间附近丢弃响应。\n'
            '- P1 `scripts/retro.py:42`：缺少只读校验。\n'
            '- **P2 备注**：命名可微调。'
        )
        findings, p2_count = retro.parse_review_findings(inline_reply)
        self.assertEqual(len(findings), 3)
        self.assertEqual([f['severity'] for f in findings], ['P0', 'P1', 'P1'])
        self.assertEqual(p2_count, 1)
        self.assertEqual(findings[0]['files'], ['src/agent_hub/store.py'])
        self.assertEqual(findings[0]['locations'], ['src/agent_hub/store.py:120'])

        section_reply = (
            'FAIL\n'
            '**P1**\n'
            '- `tests/test_architecture.py:184–206`：先定义函数后导入别名时漏检。\n'
            '- `tests/test_architecture.py:229–239`：动态导入可绕过检测。\n'
            '**P2 备注**\n'
            '- `daemon.py:159`：建议保留异常链。\n'
            '**核对通过**\n'
            '- Ruff 全部通过。'
        )
        sec_findings, sec_p2 = retro.parse_review_findings(section_reply)
        self.assertEqual(len(sec_findings), 2)
        self.assertTrue(all(f['severity'] == 'P1' for f in sec_findings))
        self.assertEqual(sec_p2, 1)

    def test_classify_failure(self):
        self.assertEqual(
            retro.classify_failure('error: Individual quota reached. Resets in 2h.'),
            'quota',
        )
        self.assertEqual(
            retro.classify_failure('You’ve hit your usage limit. Upgrade to Pro.'),
            'quota',
        )
        self.assertEqual(
            retro.classify_failure('RESOURCE_EXHAUSTED: backend overloaded'),
            'quota',
        )
        self.assertEqual(
            retro.classify_failure('HTTP 429 Too Many Requests'),
            'quota',
        )
        self.assertEqual(
            retro.classify_failure('账号额度耗尽，请切换模型'),
            'quota',
        )
        # Non-quota mentions (bare 429 line number, general "额度" prose, config missing) must not map to quota.
        self.assertEqual(
            retro.classify_failure('SyntaxError at line 429 in foo.py'),
            'code',
        )
        self.assertEqual(
            retro.classify_failure('用户要求：Claude 借用额度不足，改派其他模型'),
            'other',
        )
        self.assertEqual(
            retro.classify_failure('PermissionError: Operation not permitted by seatbelt sandbox'),
            'permission',
        )
        self.assertEqual(
            retro.classify_failure('REMOTE_UNAVAILABLE: SSH connection timed out'),
            'env',
        )
        self.assertEqual(retro.classify_failure('', state='interrupted'), 'env')
        self.assertEqual(
            retro.classify_failure('AssertionError: expected 1 != 2 in unittest'),
            'code',
        )
        self.assertEqual(retro.classify_failure('unexpected cosmic ray event'), 'other')

    def test_cluster_findings_dedup_and_recurring(self):
        occurrences = [
            {
                'item': 'r7:A:R7-01',
                'round': 1,
                'task_id': 't1',
                'severity': 'P1',
                'text': '`src/agent_hub/client.py:293-313`：截止时间附近尚未收集的 needs_user 响应被丢弃',
                'files': ['src/agent_hub/client.py'],
                'locations': ['src/agent_hub/client.py:293-313'],
            },
            {
                'item': 'r7:A:R7-12b',
                'round': 2,
                'task_id': 't2',
                'severity': 'P1',
                'text': '`client.py:335-366`：截止时间附近尚未收集的 needs_user 响应可能被丢弃',
                'files': ['client.py'],
                'locations': ['client.py:335-366'],
            },
            {
                'item': 'r7:A:R7-08',
                'round': 1,
                'task_id': 't3',
                'severity': 'P1',
                'text': '`docs/architecture/batch-flow.md:12`：流程图与正文停批要求不一致',
                'files': ['docs/architecture/batch-flow.md'],
                'locations': ['docs/architecture/batch-flow.md:12'],
            },
        ]
        clusters = retro.cluster_findings(occurrences)
        self.assertEqual(len(clusters), 2)
        top = clusters[0]
        self.assertEqual(top['count'], 2)
        self.assertTrue(top['recurring'])
        self.assertEqual(top['items'], ['r7:A:R7-01', 'r7:A:R7-12b'])
        self.assertIn(top['recommendation']['type'], retro.ACTION_TYPES)

        second = clusters[1]
        self.assertEqual(second['count'], 1)
        self.assertFalse(second['recurring'])
        self.assertEqual(second['recommendation']['type'], 'guide_update')

    def test_cluster_splits_unfixed_repeats_and_cross_item_recurrences(self):
        occurrences = [
            # Same item, consecutive rounds 1 and 2 (unfixed repeat, not cross-item).
            {
                'item': 'r7:A:R7-01',
                'round': 1,
                'task_id': 't1',
                'severity': 'P1',
                'text': '`docs/architecture/batch-flow.md:12`：流程图与停批规则不一致',
                'files': ['docs/architecture/batch-flow.md'],
                'locations': ['docs/architecture/batch-flow.md:12'],
            },
            {
                'item': 'r7:A:R7-01',
                'round': 2,
                'task_id': 't2',
                'severity': 'P1',
                'text': '`docs/architecture/batch-flow.md:15`：流程图与停批规则仍不一致',
                'files': ['docs/architecture/batch-flow.md'],
                'locations': ['docs/architecture/batch-flow.md:15'],
            },
            # Cross-item recurrence across R7-02 and R7-03 (lint/arch rule).
            {
                'item': 'r7:A:R7-02',
                'round': 1,
                'task_id': 't3',
                'severity': 'P1',
                'text': '`tests/test_architecture.py:180`：AST 静态检查漏掉动态导入绕过检测',
                'files': ['tests/test_architecture.py'],
                'locations': ['tests/test_architecture.py:180'],
            },
            {
                'item': 'r7:A:R7-03',
                'round': 1,
                'task_id': 't4',
                'severity': 'P1',
                'text': '`tests/test_architecture.py:210`：AST 静态检查漏掉动态导入绕过检测',
                'files': ['tests/test_architecture.py'],
                'locations': ['tests/test_architecture.py:210'],
            },
        ]
        clusters = retro.cluster_findings(occurrences)
        self.assertEqual(len(clusters), 2)
        by_items = {tuple(c['items']): c for c in clusters}

        unfixed = by_items[('r7:A:R7-01',)]
        self.assertEqual(unfixed['unfixed_repeats'], 1)
        self.assertEqual(unfixed['cross_item_recurrences'], 0)
        self.assertFalse(unfixed['recurring'])
        self.assertEqual(unfixed['recommendation']['type'], 'prompt_template')

        cross = by_items[('r7:A:R7-02', 'r7:A:R7-03')]
        self.assertEqual(cross['unfixed_repeats'], 0)
        self.assertEqual(cross['cross_item_recurrences'], 1)
        self.assertTrue(cross['recurring'])
        self.assertEqual(cross['recommendation']['type'], 'lint_or_arch_rule')


class RetroIntegrationTests(unittest.TestCase):
    def _build_fixture_db(self, data_dir: Path) -> tuple[str, str]:
        store = Store(data_dir / 'tasks.db')
        work_items = WorkItems(store)
        wi1 = work_items.create('wi-req-1', title='Wave A')['work_item_id']
        wi2 = work_items.create('wi-req-2', title='Wave B')['work_item_id']
        results_dir = data_dir / 'results'
        base_ts = 1700000000.0

        # Item 1 (wi1): dev -> FAIL review (2 P1) -> rework -> PASS review
        dev1 = _add_task(
            store,
            request_id='r7:A:Item1:dev:0',
            state='succeeded',
            work_item_id=wi1,
            relation='development',
            result={'answer': 'done'},
            result_dir=results_dir,
            created=base_ts + 1,
        )
        _add_task(
            store,
            request_id='r7:A:Item1:review:1',
            state='succeeded',
            agent='codex',
            work_item_id=wi1,
            relation='review',
            related_task_id=dev1['id'],
            result={
                'answer': (
                    'FAIL\n'
                    '- **P1** `src/agent_hub/client.py:100`：截止时间附近未收集已完成的响应。\n'
                    '- **P1** `docs/architecture/task-state-machine.md:12`：终态说明与代码不一致。\n'
                    '- **P2 备注**：日志文案可优化。'
                )
            },
            result_dir=results_dir,
            created=base_ts + 2,
        )
        rw1 = _add_task(
            store,
            request_id='r7:A:Item1:rework:1',
            state='succeeded',
            work_item_id=wi1,
            relation='rework',
            related_task_id=dev1['id'],
            result={'answer': 'fixed'},
            result_dir=results_dir,
            created=base_ts + 3,
        )
        _add_task(
            store,
            request_id='r7:A:Item1:review:2',
            state='succeeded',
            agent='codex',
            work_item_id=wi1,
            relation='review',
            related_task_id=rw1['id'],
            result={'answer': 'PASS\n\n全部问题已修复。'},
            result_dir=results_dir,
            created=base_ts + 4,
        )

        # Item 2 (wi2): dev failed (quota) -> retry dev succeeded -> review FAIL (same recurring P1)
        _add_task(
            store,
            request_id='r7:B:Item2:dev:0',
            state='failed',
            work_item_id=wi2,
            relation='development',
            result={'error': 'Individual quota reached. Resets in 1h.'},
            result_dir=results_dir,
            created=base_ts + 5,
        )
        dev2 = _add_task(
            store,
            request_id='r7:B:Item2:dev:0b',
            state='succeeded',
            work_item_id=wi2,
            relation='development',
            result={'answer': 'done'},
            created=base_ts + 6,
        )
        _add_task(
            store,
            request_id='r7:B:Item2:review:1',
            state='succeeded',
            agent='codex',
            work_item_id=wi2,
            relation='review',
            related_task_id=dev2['id'],
            result={
                'answer': (
                    '先核对 HEAD。\n'
                    'FAIL\n'
                    '- **P1** `client.py:105`：截止时间附近未收集已完成的响应，存在漏报。'
                )
            },
            created=base_ts + 7,
        )

        # Unrelated prefix task (should be excluded by --request-prefix r7:)
        _add_task(
            store,
            request_id='r6:other:dev:0',
            state='failed',
            result={'error': 'AssertionError: unrelated'},
            created=base_ts + 8,
        )
        store.close()
        return wi1, wi2

    def test_readonly_snapshot_preserves_source_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'hub'
            self._build_fixture_db(data_dir)
            # Keep an active WAL writer open so -wal and -shm exist during retro run.
            con = sqlite3.connect(data_dir / 'tasks.db')
            con.execute('BEGIN IMMEDIATE')
            con.execute('SELECT count(*) FROM tasks').fetchone()
            con.rollback()
            try:
                before = _snapshot_dir(data_dir)
                report = retro.analyze(data_dir, request_prefix='r7:')
                self.assertEqual(report['summary']['total_items'], 2)
                after = _snapshot_dir(data_dir)
                self.assertEqual(before, after)
            finally:
                con.close()

    def test_json_markdown_and_cli_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'hub'
            wi1, wi2 = self._build_fixture_db(data_dir)

            # 1. --request-prefix + --json
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = retro.main(['--data-dir', str(data_dir), '--request-prefix', 'r7:', '--json'])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())

            self.assertEqual(
                set(payload.keys()),
                {'filter', 'summary', 'items', 'clusters', 'failures', 'recommendations'},
            )
            summary = payload['summary']
            self.assertEqual(summary['total_items'], 2)
            self.assertEqual(summary['total_tasks'], 7)
            self.assertEqual(summary['total_reviews'], 3)
            self.assertEqual(summary['total_reworks'], 1)
            self.assertEqual(summary['total_p0'], 0)
            self.assertEqual(summary['total_p1'], 3)
            self.assertEqual(summary['first_review_passed'], 0)
            self.assertEqual(summary['first_review_failed'], 2)
            self.assertEqual(summary['failure_counts']['quota'], 1)
            self.assertEqual(summary['recurring_cluster_count'], 1)

            # Recurring cluster merges Item1 and Item2
            recurring = [c for c in payload['clusters'] if c['recurring']]
            self.assertEqual(len(recurring), 1)
            self.assertEqual(recurring[0]['count'], 2)
            self.assertEqual(recurring[0]['items'], ['r7:A:Item1', 'r7:B:Item2'])

            # 2. Repeatable --work-item + default Markdown written to stdout
            md_buf = io.StringIO()
            with redirect_stdout(md_buf):
                rc2 = retro.main(
                    [
                        '--data-dir',
                        str(data_dir),
                        '--work-item',
                        wi1,
                        '--work-item',
                        wi2,
                    ]
                )
            self.assertEqual(rc2, 0)
            md_text = md_buf.getvalue()
            self.assertLessEqual(len(md_text.splitlines()), retro.MARKDOWN_MAX_LINES)
            self.assertIn('批次复盘摘要', md_text)
            self.assertIn('[recurring]', md_text)
            self.assertIn('r7:A:Item1', md_text)
            self.assertIn('r7:B:Item2', md_text)

    def test_snapshot_retries_and_fails_on_concurrent_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'hub'
            self._build_fixture_db(data_dir)
            real_copyfile = retro.shutil.copyfile

            # 1. Transient change on attempt 1 (WAL checkpoint/delete after db copy) -> succeeds on retry.
            calls = {'n': 0}

            def flaky_copy(src, dst, *args, **kwargs):
                res = real_copyfile(src, dst, *args, **kwargs)
                if Path(src).name == 'tasks.db' and calls['n'] == 0:
                    calls['n'] += 1
                    # Simulate concurrent WAL checkpoint mutating tasks.db mtime_ns/size.
                    con = sqlite3.connect(data_dir / 'tasks.db')
                    con.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                    con.close()
                    wal = data_dir / 'tasks.db-wal'
                    wal.write_bytes(b'transient-change')
                return res

            with mock.patch.object(retro.shutil, 'copyfile', side_effect=flaky_copy):
                report = retro.analyze(data_dir, request_prefix='r7:')
            self.assertEqual(report['summary']['total_items'], 2)
            self.assertEqual(calls['n'], 1)

            # 2. Persistent concurrent change across all retries -> fails explicitly (no silent output).
            counter = {'n': 0}

            def always_changing_copy(src, dst, *args, **kwargs):
                res = real_copyfile(src, dst, *args, **kwargs)
                if Path(src).name == 'tasks.db':
                    counter['n'] += 1
                    wal = data_dir / 'tasks.db-wal'
                    wal.write_bytes(b'x' * counter['n'])
                return res

            with (
                mock.patch.object(retro.shutil, 'copyfile', side_effect=always_changing_copy),
                self.assertRaises(OSError),
            ):
                retro.analyze(data_dir, request_prefix='r7:')
            # 1 initial attempt + 3 retries = 4 total attempts.
            self.assertEqual(counter['n'], 4)

    def test_cli_rejects_out_option_and_writes_no_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'hub'
            self._build_fixture_db(data_dir)
            target = data_dir / 'tasks.db'
            before_bytes = target.read_bytes()
            err_buf = io.StringIO()
            with redirect_stderr(err_buf), self.assertRaises(SystemExit) as ctx:
                retro.main(
                    [
                        '--data-dir',
                        str(data_dir),
                        '--request-prefix',
                        'r7:',
                        '--out',
                        str(target),
                    ]
                )
            self.assertEqual(ctx.exception.code, 2)
            self.assertEqual(target.read_bytes(), before_bytes)

    def test_continuation_and_switch_inherit_role_and_group_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'hub'
            store = Store(data_dir / 'tasks.db')
            wi = WorkItems(store).create('wi-cont', title='Cont Switch')['work_item_id']
            base_ts = 1700001000.0

            dev = _add_task(
                store,
                request_id='r7:C:Item3:dev:0',
                state='succeeded',
                work_item_id=wi,
                relation='development',
                result={'answer': 'done'},
                created=base_ts + 1,
            )
            # Round 1 review attempt 1 fails (quota), then switched without :review: suffix.
            rev1_a = _add_task(
                store,
                request_id='r7:C:Item3:review:1',
                state='failed',
                agent='claude',
                work_item_id=wi,
                relation='review',
                related_task_id=dev['id'],
                result={'error': 'Individual quota reached'},
                created=base_ts + 2,
            )
            _add_task(
                store,
                request_id='r7:C:Item3:alt-exec-1',
                state='succeeded',
                agent='codex',
                work_item_id=wi,
                relation='switch',
                parent_id=rev1_a['id'],
                result={'answer': 'FAIL\n- P1 `scripts/retro.py:400`：漏计切换审核。'},
                created=base_ts + 3,
            )
            # Rework attempt 1 fails, then continued without :rework: suffix.
            rw1_a = _add_task(
                store,
                request_id='r7:C:Item3:rework:1',
                state='failed',
                work_item_id=wi,
                relation='rework',
                related_task_id=dev['id'],
                result={'error': 'SSH connection reset'},
                created=base_ts + 4,
            )
            rw1_b = _add_task(
                store,
                request_id='r7:C:Item3:follow-up-1',
                state='succeeded',
                work_item_id=wi,
                relation='continuation',
                parent_id=rw1_a['id'],
                result={'answer': 'fixed'},
                created=base_ts + 5,
            )
            # Round 2 review passes.
            _add_task(
                store,
                request_id='r7:C:Item3:review:2',
                state='succeeded',
                agent='codex',
                work_item_id=wi,
                relation='review',
                related_task_id=rw1_b['id'],
                result={'answer': 'PASS\n全部修复。'},
                created=base_ts + 6,
            )
            store.close()

            report = retro.analyze(data_dir, work_items=[wi])
            self.assertEqual(report['summary']['total_items'], 1)
            self.assertEqual(report['summary']['total_reviews'], 2)
            self.assertEqual(report['summary']['total_reworks'], 1)
            self.assertEqual(report['summary']['first_review_failed'], 1)
            self.assertEqual(report['summary']['total_p1'], 1)
            self.assertEqual(report['summary']['failure_counts']['quota'], 1)
            self.assertEqual(report['summary']['failure_counts']['env'], 1)

            item = report['items'][0]
            self.assertEqual(item['review_rounds'], 2)
            self.assertEqual(item['rework_count'], 1)
            self.assertFalse(item['first_review_passed'])
            self.assertEqual(item['final_verdict'], 'PASS')
            self.assertEqual(item['reviews'][0]['verdict'], 'FAIL')
            self.assertEqual(item['reviews'][0]['attempts'], 2)
            self.assertEqual(item['reviews'][1]['verdict'], 'PASS')
            self.assertEqual(item['reviews'][1]['attempts'], 1)

    def test_timed_out_task_counted_and_classified_as_env(self):
        self.assertEqual(retro.classify_failure('', state='timed_out'), 'env')
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'hub'
            store = Store(data_dir / 'tasks.db')
            wi = WorkItems(store).create('wi-to', title='Timeout Item')['work_item_id']
            _add_task(
                store,
                request_id='r7:D:Item4:dev:0',
                state='timed_out',
                work_item_id=wi,
                relation='development',
                result={},
                created=1700002000.0,
            )
            store.close()

            report = retro.analyze(data_dir, work_items=[wi])
            self.assertEqual(report['summary']['failure_counts']['env'], 1)
            self.assertEqual(len(report['failures']), 1)
            self.assertEqual(report['failures'][0]['state'], 'timed_out')
            self.assertEqual(report['failures'][0]['category'], 'env')

    def test_json_preserves_untruncated_error_and_rework_reasons(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'hub'
            store = Store(data_dir / 'tasks.db')
            wi = WorkItems(store).create('wi-long', title='Long Text')['work_item_id']
            long_err = 'AssertionError: ' + ('E' * 300) + ' END_ERR'
            long_finding = '`scripts/retro.py:50`：' + ('F' * 200) + ' END_FINDING'
            dev = _add_task(
                store,
                request_id='r7:E:Item5:dev:0',
                state='failed',
                work_item_id=wi,
                relation='development',
                result={'error': long_err},
                created=1700003000.0,
            )
            _add_task(
                store,
                request_id='r7:E:Item5:review:1',
                state='succeeded',
                agent='codex',
                work_item_id=wi,
                relation='review',
                related_task_id=dev['id'],
                result={'answer': f'FAIL\n- P1 {long_finding}'},
                created=1700003001.0,
            )
            _add_task(
                store,
                request_id='r7:E:Item5:rework:1',
                state='succeeded',
                work_item_id=wi,
                relation='rework',
                related_task_id=dev['id'],
                result={'answer': 'fixed'},
                created=1700003002.0,
            )
            store.close()

            report = retro.analyze(data_dir, work_items=[wi])
            self.assertEqual(report['failures'][0]['error'], long_err)
            self.assertEqual(report['items'][0]['rework_reasons'][0], long_finding)

    def test_cancelled_not_counted_as_failure_or_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'hub'
            store = Store(data_dir / 'tasks.db')
            wi = WorkItems(store).create('wi-cancel', title='Wave Cancel')['work_item_id']
            base_ts = 1700004000.0
            dev = _add_task(
                store,
                request_id='r7:B:R7-07:dev:0',
                state='succeeded',
                work_item_id=wi,
                relation='development',
                result={'answer': 'done'},
                created=base_ts + 1,
            )
            _add_task(
                store,
                request_id='r7:B:R7-07:review:1',
                state='cancelled',
                agent='antigravity_claude',
                work_item_id=wi,
                relation='review',
                related_task_id=dev['id'],
                error='用户要求：Claude 借用额度不足，改派其他模型',
                created=base_ts + 2,
            )
            _add_task(
                store,
                request_id='r7:B:R7-07:review:1:s',
                state='succeeded',
                agent='codex_sol',
                work_item_id=wi,
                relation='review',
                related_task_id=dev['id'],
                result={'answer': 'FAIL\n- P1 `tests/test_x.py:10`：缺少边界断言。'},
                created=base_ts + 3,
            )
            store.close()

            report = retro.analyze(data_dir, request_prefix='r7:')
            self.assertEqual(report['failures'], [])
            self.assertEqual(report['summary']['failure_counts']['quota'], 0)
            self.assertEqual(sum(report['summary']['failure_counts'].values()), 0)
            item = report['items'][0]
            self.assertEqual(item['failures'], [])
            self.assertEqual(item['review_rounds'], 1)
            self.assertEqual(item['review_attempts'], 2)
            self.assertFalse(item['first_review_passed'])

    def test_concluded_review_rounds_attempts_and_first_review_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'hub'
            store = Store(data_dir / 'tasks.db')
            wi = WorkItems(store).create('wi-rounds', title='Wave Rounds')['work_item_id']
            base_ts = 1700005000.0

            # Item A: failed (quota) + timed_out + cancelled review attempts, then FAIL -> round 1, attempts 4, first=FAIL
            dev_a = _add_task(
                store,
                request_id='r7:B:R7-06:dev:0',
                state='succeeded',
                work_item_id=wi,
                relation='development',
                result={'answer': 'done'},
                created=base_ts + 1,
            )
            _add_task(
                store,
                request_id='r7:B:R7-06:review:1',
                state='failed',
                agent='antigravity_claude',
                work_item_id=wi,
                relation='review',
                related_task_id=dev_a['id'],
                result={'error': 'Third-party quota reached'},
                created=base_ts + 2,
            )
            _add_task(
                store,
                request_id='r7:B:R7-06:review:1b',
                state='timed_out',
                agent='antigravity_claude',
                work_item_id=wi,
                relation='review',
                related_task_id=dev_a['id'],
                result={},
                created=base_ts + 3,
            )
            _add_task(
                store,
                request_id='r7:B:R7-06:review:1c',
                state='cancelled',
                agent='antigravity_claude',
                work_item_id=wi,
                relation='review',
                related_task_id=dev_a['id'],
                error='cancelled by controller',
                created=base_ts + 4,
            )
            _add_task(
                store,
                request_id='r7:B:R7-06:review:1:s',
                state='succeeded',
                agent='codex_sol',
                work_item_id=wi,
                relation='review',
                related_task_id=dev_a['id'],
                result={'answer': 'FAIL\n- P1 `scripts/inspect_repo.py:20`：漏检异常。'},
                created=base_ts + 5,
            )

            # Item B: only cancelled review -> 0 rounds, 1 attempt, first=None, final=NONE
            dev_b = _add_task(
                store,
                request_id='r7:C:R7-03b:dev:0',
                state='succeeded',
                work_item_id=wi,
                relation='development',
                result={'answer': 'done'},
                created=base_ts + 6,
            )
            _add_task(
                store,
                request_id='r7:core:R7-03b:claude:1',
                state='cancelled',
                agent='antigravity_claude',
                work_item_id=wi,
                relation='review',
                related_task_id=dev_b['id'],
                error='cancelled',
                created=base_ts + 7,
            )
            store.close()

            report = retro.analyze(data_dir, request_prefix='r7:')
            by_item = {it['item']: it for it in report['items']}

            it_a = by_item['r7:B:R7-06']
            self.assertEqual(it_a['review_rounds'], 1)
            self.assertEqual(it_a['review_attempts'], 4)
            self.assertEqual(it_a['reviews'][0]['attempts'], 4)
            self.assertFalse(it_a['first_review_passed'])
            self.assertEqual(it_a['final_verdict'], 'FAIL')

            it_b = by_item['r7:C:R7-03b']
            self.assertEqual(it_b['review_rounds'], 0)
            self.assertEqual(it_b['review_attempts'], 1)
            self.assertIsNone(it_b['first_review_passed'])
            self.assertEqual(it_b['final_verdict'], 'NONE')

            self.assertEqual(report['summary']['total_reviews'], 1)
            self.assertEqual(report['summary']['total_review_attempts'], 5)

    def test_request_id_grouping_suffixes_core_reviews_and_root_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'hub'
            store = Store(data_dir / 'tasks.db')
            wi = WorkItems(store).create(
                'wi-wave-c', title='r7 波次C：快检/执行前检查/外部事件/复盘'
            )['work_item_id']
            base_ts = 1700006000.0

            # Work item root task and probe task must NOT become item rows.
            _add_task(
                store,
                request_id='r7:C:root',
                state='succeeded',
                work_item_id=wi,
                relation='root',
                result={'answer': 'wave container'},
                created=base_ts + 1,
            )
            _add_task(
                store,
                request_id='r7:probe:antigravity_claude:1016',
                state='succeeded',
                agent='antigravity_claude',
                work_item_id=wi,
                relation='development',
                result={'answer': 'OK'},
                created=base_ts + 2,
            )

            # Item with :s suffix, 3b suffix, and r7:core:<item>:<role>:<n> without related_task_id.
            _add_task(
                store,
                request_id='r7:C:R7-03c:dev:0',
                state='succeeded',
                work_item_id=wi,
                relation='development',
                result={'answer': 'done'},
                created=base_ts + 3,
            )
            _add_task(
                store,
                request_id='r7:C:R7-03c:review:1:s',
                state='succeeded',
                agent='codex_sol',
                work_item_id=wi,
                relation='review',
                result={'answer': 'FAIL\n- P1 `src/agent_hub/exec_guard.py:10`：漏检。'},
                created=base_ts + 4,
            )
            _add_task(
                store,
                request_id='r7:C:R7-03c:review:2b',
                state='succeeded',
                agent='codex_sol',
                work_item_id=wi,
                relation='review',
                result={'answer': 'PASS\n已修复。'},
                created=base_ts + 5,
            )
            _add_task(
                store,
                request_id='r7:core:R7-03c:claude:1',
                state='succeeded',
                agent='antigravity_claude',
                work_item_id=wi,
                relation='review',
                result={'answer': 'PASS\n核心审核通过。'},
                created=base_ts + 6,
            )
            store.close()

            report = retro.analyze(data_dir, request_prefix='r7:')
            self.assertEqual(report['summary']['total_items'], 1)
            self.assertEqual(report['summary']['total_tasks'], 4)
            item = report['items'][0]
            self.assertEqual(item['item'], 'r7:C:R7-03c')
            self.assertEqual(item['review_rounds'], 3)
            self.assertFalse(item['first_review_passed'])
            self.assertEqual(item['final_verdict'], 'PASS')

    def test_first_pass_rate_denominator_uses_only_decided_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / 'hub'
            store = Store(data_dir / 'tasks.db')
            wi = WorkItems(store).create('wi-rate', title='Wave Rate')['work_item_id']
            base_ts = 1700007000.0

            # Item 1: first concluded review PASS
            d1 = _add_task(
                store,
                request_id='r7:A:R7-101:dev:0',
                state='succeeded',
                work_item_id=wi,
                relation='development',
                result={'answer': 'done'},
                created=base_ts + 1,
            )
            _add_task(
                store,
                request_id='r7:A:R7-101:review:1',
                state='succeeded',
                agent='codex_sol',
                work_item_id=wi,
                relation='review',
                related_task_id=d1['id'],
                result={'answer': 'PASS\n无问题。'},
                created=base_ts + 2,
            )

            # Item 2: first attempt cancelled, second attempt FAIL -> decided FAIL
            d2 = _add_task(
                store,
                request_id='r7:A:R7-102:dev:0',
                state='succeeded',
                work_item_id=wi,
                relation='development',
                result={'answer': 'done'},
                created=base_ts + 3,
            )
            _add_task(
                store,
                request_id='r7:A:R7-102:review:1',
                state='cancelled',
                agent='antigravity_claude',
                work_item_id=wi,
                relation='review',
                related_task_id=d2['id'],
                created=base_ts + 4,
            )
            _add_task(
                store,
                request_id='r7:A:R7-102:review:1:s',
                state='succeeded',
                agent='codex_sol',
                work_item_id=wi,
                relation='review',
                related_task_id=d2['id'],
                result={'answer': 'FAIL\n- P1 `scripts/retro.py:1`：缺陷。'},
                created=base_ts + 5,
            )

            # Item 3: dev only (no review) -> undecided
            _add_task(
                store,
                request_id='r7:A:R7-103:dev:0',
                state='succeeded',
                work_item_id=wi,
                relation='development',
                result={'answer': 'done'},
                created=base_ts + 6,
            )

            # Item 4: only failed review (no verdict) -> undecided
            d4 = _add_task(
                store,
                request_id='r7:A:R7-104:dev:0',
                state='succeeded',
                work_item_id=wi,
                relation='development',
                result={'answer': 'done'},
                created=base_ts + 7,
            )
            _add_task(
                store,
                request_id='r7:A:R7-104:review:1',
                state='failed',
                agent='codex_sol',
                work_item_id=wi,
                relation='review',
                related_task_id=d4['id'],
                result={'error': 'Individual quota reached'},
                created=base_ts + 8,
            )
            store.close()

            report = retro.analyze(data_dir, request_prefix='r7:')
            s = report['summary']
            self.assertEqual(s['total_items'], 4)
            self.assertEqual(s['first_review_passed'], 1)
            self.assertEqual(s['first_review_failed'], 1)
            self.assertEqual(s['first_review_decided'], 2)
            self.assertEqual(s['first_review_unknown'], 2)
            self.assertEqual(s['first_pass_rate'], 0.5)

            md = retro.render_markdown(report)
            self.assertIn('首审通过率 50% (1/2)', md)


if __name__ == '__main__':
    unittest.main()
