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
from contextlib import redirect_stdout
from pathlib import Path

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
            out_dir = Path(tmp) / 'out'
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

            # 2. Repeatable --work-item + default Markdown written via --out
            out_md = out_dir / 'retro.md'
            rc2 = retro.main(
                [
                    '--data-dir',
                    str(data_dir),
                    '--work-item',
                    wi1,
                    '--work-item',
                    wi2,
                    '--out',
                    str(out_md),
                ]
            )
            self.assertEqual(rc2, 0)
            md_text = out_md.read_text(encoding='utf-8')
            self.assertLessEqual(len(md_text.splitlines()), retro.MARKDOWN_MAX_LINES)
            self.assertIn('批次复盘摘要', md_text)
            self.assertIn('[recurring]', md_text)
            self.assertIn('r7:A:Item1', md_text)
            self.assertIn('r7:B:Item2', md_text)


if __name__ == '__main__':
    unittest.main()
