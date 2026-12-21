"""Subprocess tests for scripts/batch.py using isolated temporary git repositories."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "batch.py"


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr}")
    return proc


def _init_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    (path / "src").mkdir()
    (path / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (path / "tests").mkdir()
    (path / "tests" / "test_app.py").write_text(
        "import unittest\n"
        "import app\n\n"
        "class TestApp(unittest.TestCase):\n"
        "    def test_value(self):\n"
        "        self.assertEqual(app.VALUE, 1)\n",
        encoding="utf-8",
    )
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def _commit_file(repo: Path, rel_path: str, content: str, message: str) -> str:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _run_batch(repo: Path, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )


class TestBatchCandidate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.base = _init_repo(self.repo)
        self.hub_data = self.root / "hub-data"
        self.hub_data.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_task_branch(self, task_id: str, files: dict[str, str], msg: str = "task change") -> str:
        _git(self.repo, "checkout", "-b", f"hub/{task_id}", self.base)
        for rel, content in files.items():
            target = self.repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            _git(self.repo, "add", rel)
        _git(self.repo, "commit", "--allow-empty", "-m", msg)
        sha = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "checkout", "main")
        return sha

    def test_candidate_passes_and_creates_checkout(self) -> None:
        cand = self._make_task_branch(
            "t1",
            {"src/app.py": "VALUE = 2\n", "docs/note.md": "notes\n"},
        )
        checkout = self.root / "checkouts" / "t1"
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", "t1",
            "--base", self.base,
            "--allow", "src/app.py",
            "--allow", "docs/",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(lines[-1], f"RESULT candidate C={cand} checkout={checkout}")
        self.assertTrue(checkout.is_dir())
        actual_head = _git(checkout, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(actual_head, cand)

    def test_candidate_disallowed_path_fails_without_checkout(self) -> None:
        self._make_task_branch("t2", {"src/app.py": "VALUE = 2\n", "README.md": "sneaky\n"})
        checkout = self.root / "checkouts" / "t2"
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", "t2",
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL allowlist", proc.stdout)
        self.assertFalse(checkout.exists())

    def test_candidate_empty_diff_fails(self) -> None:
        # Case 1: B == C
        _git(self.repo, "branch", "hub/t3a", self.base)
        checkout_a = self.root / "checkouts" / "t3a"
        proc_a = _run_batch(
            self.repo,
            "candidate",
            "--task", "t3a",
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout_a),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc_a.returncode, 0)
        self.assertIn("FAIL non-empty-diff", proc_a.stdout)
        self.assertFalse(checkout_a.exists())

        # Case 2: B != C but empty commit (no file diff)
        self._make_task_branch("t3b", {}, msg="empty commit")
        checkout_b = self.root / "checkouts" / "t3b"
        proc_b = _run_batch(
            self.repo,
            "candidate",
            "--task", "t3b",
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout_b),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc_b.returncode, 0)
        self.assertIn("FAIL non-empty-diff", proc_b.stdout)
        self.assertFalse(checkout_b.exists())

    def test_candidate_fails_with_replace_refs(self) -> None:
        cand = self._make_task_branch("t4", {"src/app.py": "VALUE = 2\n"})
        _git(self.repo, "update-ref", f"refs/replace/{cand}", self.base)
        checkout = self.root / "checkouts" / "t4"
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", "t4",
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL no-replace-or-grafts", proc.stdout)
        self.assertFalse(checkout.exists())

    def test_candidate_fails_when_hub_worktree_dirty(self) -> None:
        cand = self._make_task_branch("t5", {"src/app.py": "VALUE = 2\n"})
        hub_wt = self.hub_data / "worktrees" / "t5"
        hub_wt.parent.mkdir(parents=True, exist_ok=True)
        _git(self.repo, "worktree", "add", "--detach", str(hub_wt), cand)
        (hub_wt / "untracked.txt").write_text("dirty\n", encoding="utf-8")

        checkout = self.root / "checkouts" / "t5"
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", "t5",
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL hub-worktree-clean", proc.stdout)
        self.assertFalse(checkout.exists())

    def test_candidate_fails_if_checkout_exists(self) -> None:
        self._make_task_branch("t6", {"src/app.py": "VALUE = 2\n"})
        checkout = self.root / "checkouts" / "t6"
        checkout.mkdir(parents=True)
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", "t6",
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL checkout-absent", proc.stdout)


class TestBatchLand(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.base = _init_repo(self.repo)
        self.stage = "stage/trial-test"
        _git(self.repo, "branch", self.stage, self.base)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_candidate_from(self, base_sha: str, branch: str, files: dict[str, str], msg: str) -> str:
        _git(self.repo, "checkout", "-b", branch, base_sha)
        for rel, content in files.items():
            target = self.repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            _git(self.repo, "add", rel)
        _git(self.repo, "commit", "-m", msg)
        sha = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "checkout", "main")
        return sha

    def test_land_fast_forward_dry_run(self) -> None:
        cand = self._make_candidate_from(
            self.base,
            "hub/ff",
            {
                "src/app.py": "VALUE = 2\n",
                "tests/test_app.py": (
                    "import unittest\n"
                    "import app\n\n"
                    "class TestApp(unittest.TestCase):\n"
                    "    def test_value(self):\n"
                    "        self.assertEqual(app.VALUE, 2)\n"
                ),
            },
            "bump value to 2",
        )
        proc = _run_batch(
            self.repo,
            "land",
            "--stage", self.stage,
            "--commit", cand,
            "--base", self.base,
            "--allow", "src/app.py",
            "--allow", "tests/test_app.py",
            "--test", "test_app.py",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(lines[-1], f"RESULT land B={self.base} C'={cand} applied=no")
        self.assertIn("Ran 1 test", proc.stdout)
        # Stage must remain unchanged without --apply
        stage_head = _git(self.repo, "rev-parse", f"refs/heads/{self.stage}").stdout.strip()
        self.assertEqual(stage_head, self.base)

    def test_land_cherry_pick_and_apply(self) -> None:
        # Candidate is based on original self.base
        cand = self._make_candidate_from(
            self.base,
            "hub/cp",
            {
                "src/app.py": "VALUE = 3\n",
                "tests/test_app.py": (
                    "import unittest\n"
                    "import app\n\n"
                    "class TestApp(unittest.TestCase):\n"
                    "    def test_value(self):\n"
                    "        self.assertEqual(app.VALUE, 3)\n"
                ),
            },
            "bump value to 3",
        )
        # Advance stage on an unrelated file so cherry-pick is required
        _git(self.repo, "checkout", self.stage)
        stage_b = _commit_file(self.repo, "README.md", "updated stage\n", "stage advance")
        _git(self.repo, "checkout", "main")

        proc = _run_batch(
            self.repo,
            "land",
            "--stage", self.stage,
            "--commit", cand,
            "--base", self.base,
            "--allow", "src/app.py",
            "--allow", "tests/test_app.py",
            "--test", "test_app.py",
            "--apply",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertTrue(lines[-1].startswith(f"RESULT land B={stage_b} C'="), lines[-1])
        self.assertTrue(lines[-1].endswith(" applied=yes"), lines[-1])

        # Extract C' and verify parent is B and stage points to C'
        c_prime = lines[-1].split("C'=")[1].split()[0]
        self.assertNotEqual(c_prime, cand)
        parent = _git(self.repo, "rev-parse", f"{c_prime}^").stdout.strip()
        self.assertEqual(parent, stage_b)
        stage_head = _git(self.repo, "rev-parse", f"refs/heads/{self.stage}").stdout.strip()
        self.assertEqual(stage_head, c_prime)
        # Main must remain untouched
        main_head = _git(self.repo, "rev-parse", "refs/heads/main").stdout.strip()
        self.assertEqual(main_head, self.base)

    def test_land_cherry_pick_conflict_cleans_up_tempdir(self) -> None:
        cand = self._make_candidate_from(
            self.base,
            "hub/conflict",
            {"src/app.py": "VALUE = 100\n"},
            "candidate edit",
        )
        _git(self.repo, "checkout", self.stage)
        _commit_file(self.repo, "src/app.py", "VALUE = 200\n", "conflicting stage edit")
        _git(self.repo, "checkout", "main")

        custom_tmp = self.root / "isolated-tmp"
        custom_tmp.mkdir()
        proc = _run_batch(
            self.repo,
            "land",
            "--stage", self.stage,
            "--commit", cand,
            "--base", self.base,
            "--allow", "src/app.py",
            env_extra={"TMPDIR": str(custom_tmp)},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL cherry-pick", proc.stdout)
        # Temporary checkout directory must be deleted
        self.assertEqual(list(custom_tmp.iterdir()), [])

    def test_land_apply_detects_stage_drift(self) -> None:
        # Prepare another commit we will move stage to during the test run
        other = self._make_candidate_from(
            self.base,
            "hub/other",
            {"README.md": "concurrent landing\n"},
            "other landing",
        )
        # Candidate includes a test that advances refs/heads/<stage> while running
        cand = self._make_candidate_from(
            self.base,
            "hub/drift",
            {
                "tests/test_drift.py": (
                    "import subprocess, unittest\n\n"
                    "class TestDrift(unittest.TestCase):\n"
                    "    def test_move_stage(self):\n"
                    f"        subprocess.run(['git', 'update-ref', 'refs/heads/{self.stage}', '{other}'], check=True)\n"
                ),
            },
            "add drift test",
        )
        proc = _run_batch(
            self.repo,
            "land",
            "--stage", self.stage,
            "--commit", cand,
            "--base", self.base,
            "--allow", "tests/test_drift.py",
            "--test", "test_drift.py",
            "--apply",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("版本漂移", proc.stdout)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(lines[-1], f"RESULT land B={self.base} C'={cand} applied=no")
        stage_head = _git(self.repo, "rev-parse", f"refs/heads/{self.stage}").stdout.strip()
        self.assertEqual(stage_head, other)

    def test_land_fails_when_test_dirties_checkout(self) -> None:
        cand = self._make_candidate_from(
            self.base,
            "hub/dirty",
            {
                "tests/test_dirty.py": (
                    "import unittest\n"
                    "from pathlib import Path\n\n"
                    "class TestDirty(unittest.TestCase):\n"
                    "    def test_leaves_file(self):\n"
                    "        Path('leaked.txt').write_text('oops', encoding='utf-8')\n"
                ),
            },
            "add dirty test",
        )
        proc = _run_batch(
            self.repo,
            "land",
            "--stage", self.stage,
            "--commit", cand,
            "--base", self.base,
            "--allow", "tests/test_dirty.py",
            "--test", "test_dirty.py",
            "--apply",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL status-after-tests", proc.stdout)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(lines[-1], f"RESULT land B={self.base} C'={cand} applied=no")
        stage_head = _git(self.repo, "rev-parse", f"refs/heads/{self.stage}").stdout.strip()
        self.assertEqual(stage_head, self.base)


if __name__ == "__main__":
    unittest.main()
