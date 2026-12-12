import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scripts.token_usage import read_usage, report


class TokenUsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_missing_database_is_not_created(self):
        with self.assertRaises(sqlite3.OperationalError):
            report(self.root)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_stream_skips_noise_and_sums_turns(self):
        path = self.root / 'stdout.log'
        path.write_text('''not json
{"type":"turn.completed","usage":{"input_tokens":8,"cached_input_tokens":6,"output_tokens":3}}
{"type":"turn.completed","usage":{"input_tokens":2,"output_tokens":0,"reasoning_output_tokens":0}}
{"type":"progress","usage":{"input_tokens":100,"output_tokens":100}}
{"type":"turn.completed","usage":{"input_tokens":true,"output_tokens":2}}
{"type":"result","usage":{"inputTokens":-1,"outputTokens":1}}
{"type":"result","usage":''', encoding='utf-8')
        self.assertEqual(read_usage(path), dict(input=10, output=3, cache_read=6, reasoning=0))

    def test_coverage_filter_details_and_no_writes(self):
        db_path = self.root / 'tasks.db'
        with closing(sqlite3.connect(db_path)) as db:
            db.execute('CREATE TABLE tasks(id TEXT, data TEXT, state TEXT, created INTEGER)')
            for i, agent in enumerate(['grok_build', 'grok_build', 'other']):
                db.execute('INSERT INTO tasks VALUES (?, ?, ?, ?)',
                           (str(i) * 32, json.dumps(dict(agent=agent, prompt='private')),
                            'succeeded', i))
            db.commit()
        path = self.root / 'logs' / ('0' * 32) / 'stdout.log'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(type='result', usage=dict(inputTokens=0,
                        outputTokens=0, cacheWriteTokens=0))), encoding='utf-8')
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        result = report(self.root, 'grok_build', details=True)
        self.assertEqual(result['agents'], {'grok_build': dict(tasks=2, covered=1,
                         input=0, output=0, cache_write=0)})
        self.assertIsNone(result['tasks'][1]['usage'])
        self.assertNotIn('private', json.dumps(result))
        self.assertNotIn('tasks', report(self.root))
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
