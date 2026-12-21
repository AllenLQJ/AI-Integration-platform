import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / 'scripts' / 'inspect_repo.py'


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        cwd=str(cwd or REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ['git', *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _snapshot_dir(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    for p in sorted(root.rglob('*')):
        if p.is_file():
            st = p.stat()
            snap[p.relative_to(root).as_posix()] = (st.st_mtime_ns, st.st_size)
    return snap


def _make_min_repo(root: Path) -> None:
    (root / 'src' / 'agent_hub').mkdir(parents=True)
    (root / 'src' / 'agent_hub' / '__init__.py').write_text('', encoding='utf-8')
    (root / 'src' / 'agent_hub' / '__main__.py').write_text(
        "import argparse\n"
        "def main():\n"
        "    p = argparse.ArgumentParser()\n"
        "    p.add_argument('command', choices=['status', 'wait'])\n"
        "    p.add_argument('--data-dir')\n"
        "    return p.parse_args()\n",
        encoding='utf-8',
    )
    (root / 'src' / 'agent_hub' / 'config.py').write_text(
        "def load(root):\n"
        "    config = {}\n"
        "    return config.get('concurrency', {})\n",
        encoding='utf-8',
    )
    (root / 'src' / 'agent_hub' / 'core.py').write_text(
        "def helper_ok(x):\n"
        "    return x + 1\n",
        encoding='utf-8',
    )
    (root / 'scripts').mkdir()
    (root / 'scripts' / 'demo.py').write_text(
        "import argparse\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--dry-run', action='store_true')\n",
        encoding='utf-8',
    )
    (root / 'tests').mkdir()
    (root / 'tests' / 'test_core.py').write_text(
        "import unittest\n"
        "from agent_hub.core import helper_ok\n"
        "from agent_hub.config import load\n"
        "class T(unittest.TestCase):\n"
        "    def test_ok(self):\n"
        "        self.assertEqual(helper_ok(1), 2)\n"
        "        self.assertEqual(load('.'), {})\n",
        encoding='utf-8',
    )
    (root / 'README.md').write_text(
        "See `src/agent_hub/core.py` and `agent_hub.core.helper_ok`.\n"
        "Run `agent-hub status --data-dir` or `scripts/demo.py --dry-run`.\n",
        encoding='utf-8',
    )


class InspectRepoTests(unittest.TestCase):
    def test_docs_detects_missing_path_symbol_and_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            _make_min_repo(repo)
            (repo / 'README.md').write_text(
                "Missing file `src/agent_hub/ghost.py`.\n"
                "Missing symbol `agent_hub.core.missing_fn`.\n"
                "Bad cmd `agent-hub bogus --nope`.\n"
                "Bad script flag `scripts/demo.py --unknown`.\n",
                encoding='utf-8',
            )
            proc = _run_cli('--repo', str(repo), '--only', 'docs', '--json')
            self.assertEqual(proc.returncode, 1, proc.stderr)
            report = json.loads(proc.stdout)
            findings = [f['finding'] for f in report['findings']]
            self.assertTrue(any('src/agent_hub/ghost.py' in x for x in findings))
            self.assertTrue(any('agent_hub.core.missing_fn' in x for x in findings))
            self.assertTrue(any('agent-hub bogus' in x for x in findings))
            self.assertTrue(any('--nope' in x for x in findings))
            self.assertTrue(any('--unknown' in x for x in findings))

    def test_dup_detects_identical_functions_and_unused_symbol(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            _make_min_repo(repo)
            (repo / 'src' / 'agent_hub' / 'core.py').write_text(
                "def helper_ok(x):\n"
                "    return x + 1\n\n"
                "def dup_one(items):\n"
                "    '''Docstring A.'''\n"
                "    total = 0\n"
                "    for item in items:\n"
                "        if item > 0:\n"
                "            total += item * 2\n"
                "    return total\n\n"
                "def dup_two(items):\n"
                "    # different comment\n"
                "    total = 0\n"
                "    for item in items:\n"
                "        if item > 0:\n"
                "            total += item * 2\n"
                "    return total\n\n"
                "def never_called_fn():\n"
                "    return 42\n",
                encoding='utf-8',
            )
            proc = _run_cli('--repo', str(repo), '--only', 'dup', '--json')
            self.assertEqual(proc.returncode, 1, proc.stderr)
            report = json.loads(proc.stdout)
            findings = [f['finding'] for f in report['findings']]
            self.assertTrue(any('dup_one' in x and 'dup_two' in x for x in findings))
            self.assertTrue(any('never_called_fn' in x for x in findings))

    def test_coverage_static_and_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            _make_min_repo(repo)
            (repo / 'src' / 'agent_hub' / 'untested_mod.py').write_text(
                "def uncovered_fn(x):\n"
                "    if x > 0:\n"
                "        return x + 1\n"
                "    return 0\n",
                encoding='utf-8',
            )
            proc_static = _run_cli('--repo', str(repo), '--only', 'coverage', '--json')
            self.assertEqual(proc_static.returncode, 1, proc_static.stderr)
            rep_static = json.loads(proc_static.stdout)
            self.assertTrue(any('agent_hub.untested_mod' in f['finding'] for f in rep_static['findings']))

            proc_cov = _run_cli('--repo', str(repo), '--only', 'coverage', '--coverage', '--json')
            self.assertIn(proc_cov.returncode, (0, 1), proc_cov.stderr)
            rep_cov = json.loads(proc_cov.stdout)
            if 'coverage.runtime' not in rep_cov['skipped']:
                self.assertTrue(any('untested_mod.py' in f['evidence'] for f in rep_cov['findings']))

    def test_config_detects_stale_pyproject_example_and_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            _make_min_repo(repo)
            (repo / 'pyproject.toml').write_text(
                '[tool.ruff.lint.per-file-ignores]\n'
                '"src/deleted_file.py" = ["E501"]\n',
                encoding='utf-8',
            )
            (repo / 'config.example.json').write_text(
                json.dumps({'concurrency': {'global': 4}, 'obsolete_key': True}),
                encoding='utf-8',
            )
            (repo / 'tests' / 'test_architecture.py').write_text(
                "ALLOWLIST = {'src/agent_hub/vanished.py'}\n",
                encoding='utf-8',
            )
            proc = _run_cli('--repo', str(repo), '--only', 'config', '--json')
            self.assertEqual(proc.returncode, 1, proc.stderr)
            report = json.loads(proc.stdout)
            findings = [f['finding'] for f in report['findings']]
            self.assertTrue(any('src/deleted_file.py' in x for x in findings))
            self.assertTrue(any('obsolete_key' in x for x in findings))
            self.assertTrue(any('src/agent_hub/vanished.py' in x for x in findings))

    def test_workspace_checks_and_strict_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / 'repo'
            data_dir = tmp_path / 'data'
            _make_min_repo(repo)
            data_dir.mkdir()

            _git(repo, 'init', '-b', 'main')
            _git(repo, 'config', 'user.email', 'test@example.com')
            _git(repo, 'config', 'user.name', 'Test')
            _git(repo, 'add', '.')
            _git(repo, 'commit', '-m', 'init')

            # Create a merged hub/ branch
            _git(repo, 'checkout', '-b', 'hub/merged-task')
            _git(repo, 'checkout', 'main')

            # Create an unmerged hub/ branch for stale terminal worktree check
            _git(repo, 'checkout', '-b', 'hub/old-terminal')
            (repo / 'dummy.txt').write_text('x', encoding='utf-8')
            _git(repo, 'add', 'dummy.txt')
            _git(repo, 'commit', '-m', 'work')
            _git(repo, 'checkout', 'main')

            # Create a missing git worktree registration
            gone_wt = tmp_path / 'gone_wt'
            _git(repo, 'worktree', 'add', '-b', 'hub/gone-wt', str(gone_wt))
            for p in sorted(gone_wt.rglob('*'), reverse=True):
                if p.is_file() or p.is_symlink():
                    p.unlink()
                elif p.is_dir():
                    p.rmdir()
            gone_wt.rmdir()

            # Create worktrees in data_dir
            (data_dir / 'worktrees' / 'orphan-dir').mkdir(parents=True)
            (data_dir / 'worktrees' / 'old-terminal').mkdir(parents=True)

            # Create SQLite tasks.db with WAL mode
            db_path = data_dir / 'tasks.db'
            now = time.time()
            conn = sqlite3.connect(str(db_path))
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute(
                'CREATE TABLE tasks (id TEXT PRIMARY KEY, request_id TEXT, digest TEXT, '
                'state TEXT, data TEXT, created REAL, updated REAL)'
            )
            conn.execute(
                'CREATE TABLE work_item_members (work_item_id TEXT, task_id TEXT PRIMARY KEY, '
                'relation TEXT, related_task_id TEXT, linked_at REAL, link_request_id TEXT)'
            )
            conn.execute(
                'INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?)',
                ('old-terminal', 'r1', 'd1', 'succeeded', '{}', now - 20 * 86400, now - 10 * 86400),
            )
            conn.execute(
                'INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?)',
                ('stuck-run', 'r2', 'd2', 'running', '{}', now - 48 * 3600, now - 48 * 3600),
            )
            conn.execute(
                'INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?)',
                ('legacy-wi', 'r3', 'd3', 'succeeded', json.dumps({'work_item_id': 'wi-1'}), now - 100, now - 100),
            )
            conn.commit()
            conn.close()

            before = _snapshot_dir(data_dir)
            proc = _run_cli('--repo', str(repo), '--data-dir', str(data_dir), '--only', 'workspace', '--json')
            after = _snapshot_dir(data_dir)

            self.assertEqual(before, after, 'data_dir files or mtimes were modified!')
            self.assertEqual(proc.returncode, 1, proc.stderr)
            report = json.loads(proc.stdout)
            findings = [f['finding'] for f in report['findings']]
            self.assertTrue(any('hub/merged-task' in x for x in findings))
            self.assertTrue(any('gone_wt' in x for x in findings))
            self.assertTrue(any('orphan-dir' in x for x in findings))
            self.assertTrue(any('已终态' in x for x in findings))
            self.assertTrue(any('running' in x for x in findings))
            self.assertTrue(any('work_item_members' in x for x in findings))

    def test_exit_codes_clean_and_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            _make_min_repo(repo)
            proc_clean = _run_cli('--repo', str(repo), '--only', 'docs')
            self.assertEqual(proc_clean.returncode, 0, proc_clean.stdout + proc_clean.stderr)

            proc_bad_repo = _run_cli('--repo', str(Path(tmp) / 'nonexistent'))
            self.assertEqual(proc_bad_repo.returncode, 2)

            proc_bad_only = _run_cli('--repo', str(repo), '--only', 'invalid_cat')
            self.assertEqual(proc_bad_only.returncode, 2)

    def test_ruff_checks_do_not_write_ruff_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            _make_min_repo(repo)
            before = _snapshot_dir(repo)
            proc = _run_cli('--repo', str(repo), '--only', 'dup,config', '--json')
            self.assertIn(proc.returncode, (0, 1), proc.stderr)
            self.assertFalse((repo / '.ruff_cache').exists(), '.ruff_cache should not be created in target repo')
            self.assertEqual(before, _snapshot_dir(repo))

    def test_coverage_runs_in_isolated_copy_without_pycache(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            _make_min_repo(repo)
            before = _snapshot_dir(repo)
            proc = _run_cli('--repo', str(repo), '--only', 'coverage', '--coverage', '--json')
            self.assertIn(proc.returncode, (0, 1), proc.stderr)
            pycache_dirs = list(repo.rglob('__pycache__'))
            self.assertEqual(pycache_dirs, [], f'__pycache__ created in target repo: {pycache_dirs}')
            self.assertEqual(before, _snapshot_dir(repo))

    def test_workspace_excludes_non_terminal_merged_branches(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / 'repo'
            data_dir = tmp_path / 'data'
            _make_min_repo(repo)
            data_dir.mkdir()

            _git(repo, 'init', '-b', 'main')
            _git(repo, 'config', 'user.email', 'test@example.com')
            _git(repo, 'config', 'user.name', 'Test')
            _git(repo, 'add', '.')
            _git(repo, 'commit', '-m', 'init')

            _git(repo, 'checkout', '-b', 'hub/active-task')
            _git(repo, 'checkout', 'main')
            _git(repo, 'checkout', '-b', 'hub/finished-task')
            _git(repo, 'checkout', 'main')

            db_path = data_dir / 'tasks.db'
            now = time.time()
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                'CREATE TABLE tasks (id TEXT PRIMARY KEY, request_id TEXT, digest TEXT, '
                'state TEXT, data TEXT, created REAL, updated REAL)'
            )
            conn.execute(
                'INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?)',
                ('active-task', 'r1', 'd1', 'running', '{}', now - 10, now - 10),
            )
            conn.execute(
                'INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?)',
                ('finished-task', 'r2', 'd2', 'succeeded', '{}', now - 100, now - 100),
            )
            conn.commit()
            conn.close()

            proc = _run_cli('--repo', str(repo), '--data-dir', str(data_dir), '--only', 'workspace', '--json')
            self.assertEqual(proc.returncode, 1, proc.stderr)
            report = json.loads(proc.stdout)
            findings = [f['finding'] for f in report['findings']]
            self.assertFalse(any('hub/active-task' in x for x in findings))
            self.assertTrue(any('hub/finished-task' in x for x in findings))

    def test_docs_downgrades_scaffold_path_to_info(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            _make_min_repo(repo)
            (repo / 'README.md').write_text(
                "To scaffold `docs/plan.md` from template, run init.\n",
                encoding='utf-8',
            )
            proc = _run_cli('--repo', str(repo), '--only', 'docs', '--json')
            self.assertEqual(proc.returncode, 1, proc.stderr)
            report = json.loads(proc.stdout)
            plan_findings = [f for f in report['findings'] if 'docs/plan.md' in f['finding']]
            self.assertEqual(len(plan_findings), 1)
            self.assertEqual(plan_findings[0]['severity'], 'info')

    def test_full_inspection_preserves_repo_git_status_and_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / 'repo'
            data_dir = tmp_path / 'data'
            _make_min_repo(repo)
            data_dir.mkdir()

            _git(repo, 'init', '-b', 'main')
            _git(repo, 'config', 'user.email', 'test@example.com')
            _git(repo, 'config', 'user.name', 'Test')
            _git(repo, 'add', '.')
            _git(repo, 'commit', '-m', 'init')

            before_status = _git(repo, 'status', '--porcelain')
            self.assertEqual(before_status, '')
            before_repo = {k: v for k, v in _snapshot_dir(repo).items() if not k.startswith('.git/')}

            proc = _run_cli(
                '--repo', str(repo),
                '--data-dir', str(data_dir),
                '--only', 'docs,dup,coverage,config,workspace',
                '--coverage',
                '--json',
            )
            self.assertIn(proc.returncode, (0, 1), proc.stderr)
            self.assertEqual(_git(repo, 'status', '--porcelain'), '')
            after_repo = {k: v for k, v in _snapshot_dir(repo).items() if not k.startswith('.git/')}
            self.assertEqual(before_repo, after_repo)


if __name__ == '__main__':
    unittest.main()
