"""Subprocess and targeted tests for scripts/batch.py using isolated temporary git repositories."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "batch.py"


def _load_batch_module():
    spec = importlib.util.spec_from_file_location("batch_script_mod", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _task_id(n: int) -> str:
    return f"{n:032x}"


def _seed_hub_task(
    hub_data: Path,
    task_id: str,
    *,
    state: str = "succeeded",
    col_quarantined: int = 0,
    json_quarantined: bool = False,
) -> Path:
    hub_data.mkdir(parents=True, exist_ok=True)
    db_path = hub_data / "tasks.db"
    data: dict[str, object] = {"id": task_id, "state": state}
    if json_quarantined:
        data["workspace_quarantined"] = True
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                request_id TEXT UNIQUE NOT NULL,
                digest TEXT NOT NULL,
                state TEXT NOT NULL,
                data TEXT NOT NULL,
                created REAL NOT NULL,
                updated REAL NOT NULL,
                workspace_quarantined INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            "INSERT OR REPLACE INTO tasks (id, request_id, digest, state, data, created, updated, workspace_quarantined) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, f"req-{task_id}", "digest", state, json.dumps(data), 1.0, 1.0, col_quarantined),
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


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
        self.root = Path(self._tmp.name).resolve()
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
        _seed_hub_task(self.hub_data, task_id)
        return sha

    def test_candidate_passes_and_creates_checkout(self) -> None:
        tid = _task_id(1)
        cand = self._make_task_branch(
            tid,
            {"src/app.py": "VALUE = 2\n", "docs/note.md": "notes\n"},
        )
        checkout = self.root / "checkouts" / tid
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", tid,
            "--base", self.base,
            "--allow", "src/app.py",
            "--allow", "docs/",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(lines[-1], f"RESULT candidate C={cand} checkout={checkout.resolve()} cleanup=none")
        self.assertTrue(checkout.is_dir())
        actual_head = _git(checkout, "rev-parse", "HEAD").stdout.strip()
        self.assertEqual(actual_head, cand)

    def test_candidate_disallowed_path_fails_without_checkout(self) -> None:
        tid = _task_id(2)
        cand = self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n", "README.md": "sneaky\n"})
        checkout = self.root / "checkouts" / tid
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", tid,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL allowlist", proc.stdout)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(lines[-1], f"RESULT candidate C={cand} checkout={checkout.resolve()} cleanup=none")
        self.assertFalse(checkout.exists())

    def test_candidate_empty_diff_fails(self) -> None:
        tid_a = _task_id(3)
        _git(self.repo, "branch", f"hub/{tid_a}", self.base)
        checkout_a = self.root / "checkouts" / tid_a
        proc_a = _run_batch(
            self.repo,
            "candidate",
            "--task", tid_a,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout_a),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc_a.returncode, 0)
        self.assertIn("FAIL non-empty-diff", proc_a.stdout)
        self.assertFalse(checkout_a.exists())

        tid_b = _task_id(4)
        self._make_task_branch(tid_b, {}, msg="empty commit")
        checkout_b = self.root / "checkouts" / tid_b
        proc_b = _run_batch(
            self.repo,
            "candidate",
            "--task", tid_b,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout_b),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc_b.returncode, 0)
        self.assertIn("FAIL non-empty-diff", proc_b.stdout)
        self.assertFalse(checkout_b.exists())

    def test_candidate_fails_with_replace_refs(self) -> None:
        tid = _task_id(5)
        cand = self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        _git(self.repo, "update-ref", f"refs/replace/{cand}", self.base)
        checkout = self.root / "checkouts" / tid
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", tid,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL no-replace-or-grafts", proc.stdout)
        self.assertFalse(checkout.exists())

    def test_candidate_fails_with_grafts_file(self) -> None:
        tid = _task_id(6)
        self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        grafts = self.repo / ".git" / "info" / "grafts"
        grafts.parent.mkdir(parents=True, exist_ok=True)
        grafts.write_text(f"{self.base}\n", encoding="utf-8")
        checkout = self.root / "checkouts" / tid
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", tid,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL no-replace-or-grafts", proc.stdout)
        self.assertFalse(checkout.exists())

    def test_candidate_fails_with_merge_commit(self) -> None:
        tid = _task_id(7)
        _git(self.repo, "checkout", "-b", "side", self.base)
        _commit_file(self.repo, "src/app.py", "VALUE = 9\n", "side change")
        _git(self.repo, "checkout", "-b", f"hub/{tid}", self.base)
        _git(self.repo, "merge", "--no-ff", "side", "-m", "merge side")
        _git(self.repo, "checkout", "main")
        checkout = self.root / "checkouts" / tid
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", tid,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL no-merges", proc.stdout)
        self.assertFalse(checkout.exists())

    def test_candidate_fails_when_hub_worktree_dirty_even_if_untracked_hidden(self) -> None:
        tid = _task_id(8)
        cand = self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        hub_wt = self.hub_data / "worktrees" / tid
        hub_wt.parent.mkdir(parents=True, exist_ok=True)
        _git(self.repo, "worktree", "add", "--detach", str(hub_wt), cand)
        _git(self.repo, "config", "status.showUntrackedFiles", "no")
        (hub_wt / "untracked.txt").write_text("dirty\n", encoding="utf-8")

        checkout = self.root / "checkouts" / tid
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", tid,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL hub-worktree-clean", proc.stdout)
        self.assertFalse(checkout.exists())

    def test_candidate_fails_if_checkout_exists(self) -> None:
        tid = _task_id(9)
        cand = self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        checkout = self.root / "checkouts" / tid
        checkout.mkdir(parents=True)
        sentinel = checkout / "keep.txt"
        sentinel.write_text("precious\n", encoding="utf-8")
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", tid,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL checkout-absent", proc.stdout)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(lines[-1], f"RESULT candidate C={cand} checkout={checkout.resolve()} cleanup=none")
        self.assertTrue(sentinel.exists())

    def test_candidate_raced_mkdir_fails_without_deleting_existing_dir(self) -> None:
        tid = _task_id(13)
        cand = self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        checkout = self.root / "checkouts" / tid
        batch = _load_batch_module()
        real_mkdir = os.mkdir

        def racing_mkdir(path, *args, **kwargs):
            # Simulate another process creating checkout + a file right before our os.mkdir
            if Path(path).resolve() == checkout.resolve():
                real_mkdir(path)
                (Path(path) / "keep_me.txt").write_text("do not delete\n", encoding="utf-8")
                raise FileExistsError(f"File exists: {path}")
            return real_mkdir(path, *args, **kwargs)

        old_cwd = Path.cwd()
        buf = io.StringIO()
        try:
            os.chdir(self.repo)
            with mock.patch.object(batch.os, "mkdir", side_effect=racing_mkdir):
                with contextlib.redirect_stdout(buf):
                    rc = batch.main([
                        "candidate",
                        "--task", tid,
                        "--base", self.base,
                        "--allow", "src/app.py",
                        "--checkout", str(checkout),
                        "--hub-data", str(self.hub_data),
                    ])
        finally:
            os.chdir(old_cwd)

        out = buf.getvalue()
        self.assertNotEqual(rc, 0)
        self.assertIn("FAIL checkout-mkdir", out)
        lines = [line for line in out.splitlines() if line.strip()]
        self.assertEqual(lines[-1], f"RESULT candidate C={cand} checkout={checkout.resolve()} cleanup=none")
        self.assertTrue((checkout / "keep_me.txt").exists())

    def test_candidate_rejects_invalid_task_id_and_prints_result(self) -> None:
        checkout = self.root / "checkouts" / "bad"
        for bad_id in ("t1", "A" * 32, "0" * 31, "0" * 33, "../" + "0" * 29):
            proc = _run_batch(
                self.repo,
                "candidate",
                "--task", bad_id,
                "--base", self.base,
                "--allow", "src/app.py",
                "--checkout", str(checkout),
                "--hub-data", str(self.hub_data),
            )
            self.assertNotEqual(proc.returncode, 0, bad_id)
            lines = [line for line in proc.stdout.splitlines() if line.strip()]
            self.assertEqual(lines[-1], f"RESULT candidate C=none checkout={checkout.resolve()} cleanup=none")
            self.assertFalse(checkout.exists())

    def test_candidate_rejects_short_sha_ref_and_tag_shadowing(self) -> None:
        tid = _task_id(14)
        cand = self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        checkout = self.root / "checkouts" / tid

        # Short SHA and ref name rejected for --base
        for bad_base in (self.base[:12], "main", "HEAD"):
            proc = _run_batch(
                self.repo,
                "candidate",
                "--task", tid,
                "--base", bad_base,
                "--allow", "src/app.py",
                "--checkout", str(checkout),
                "--hub-data", str(self.hub_data),
            )
            self.assertNotEqual(proc.returncode, 0, bad_base)
            self.assertIn("expected full commit SHA", proc.stderr)
            self.assertFalse(checkout.exists())

        # Tag named hub/<tid_tag> without matching refs/heads/hub/<tid_tag> must be rejected
        tid_tag = _task_id(15)
        _git(self.repo, "tag", f"hub/{tid_tag}", cand)
        proc_tag = _run_batch(
            self.repo,
            "candidate",
            "--task", tid_tag,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc_tag.returncode, 0)
        self.assertIn("FAIL resolve task branch", proc_tag.stderr)
        self.assertFalse(checkout.exists())

    def test_candidate_rename_requires_both_old_and_new_paths_allowed(self) -> None:
        tid = _task_id(10)
        _git(self.repo, "checkout", "-b", f"hub/{tid}", self.base)
        (self.repo / "docs").mkdir(exist_ok=True)
        _git(self.repo, "mv", "README.md", "docs/README.md")
        _git(self.repo, "commit", "-m", "rename readme")
        _git(self.repo, "checkout", "main")
        _seed_hub_task(self.hub_data, tid)

        checkout = self.root / "checkouts" / tid
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", tid,
            "--base", self.base,
            "--allow", "docs/",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL allowlist", proc.stdout)
        self.assertIn("README.md", proc.stdout)
        self.assertFalse(checkout.exists())

    def test_candidate_checkout_resolves_relative_and_dash_prefix(self) -> None:
        tid = _task_id(11)
        cand = self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        rel_checkout = "../-dash-checkout"
        expected_abs = (self.repo / rel_checkout).resolve()
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", tid,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", rel_checkout,
            "--hub-data", str(self.hub_data),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(lines[-1], f"RESULT candidate C={cand} checkout={expected_abs} cleanup=none")
        self.assertTrue(expected_abs.is_dir())

    def test_candidate_rolls_back_worktree_on_head_mismatch(self) -> None:
        tid = _task_id(12)
        cand = self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        checkout = self.root / "checkouts" / tid
        batch = _load_batch_module()
        real_resolve = batch._resolve_commit

        def fake_resolve(ref: str, *, cwd: Path) -> str | None:
            if ref == "HEAD" and cwd.resolve() == checkout.resolve():
                return "0" * 40
            return real_resolve(ref, cwd=cwd)

        old_cwd = Path.cwd()
        buf = io.StringIO()
        try:
            os.chdir(self.repo)
            with mock.patch.object(batch, "_resolve_commit", side_effect=fake_resolve):
                with contextlib.redirect_stdout(buf):
                    rc = batch.main([
                        "candidate",
                        "--task", tid,
                        "--base", self.base,
                        "--allow", "src/app.py",
                        "--checkout", str(checkout),
                        "--hub-data", str(self.hub_data),
                    ])
        finally:
            os.chdir(old_cwd)

        out = buf.getvalue()
        self.assertNotEqual(rc, 0)
        self.assertIn("FAIL checkout-head", out)
        lines = [line for line in out.splitlines() if line.strip()]
        self.assertEqual(lines[-1], f"RESULT candidate C={cand} checkout={checkout.resolve()} cleanup=ok")
        self.assertFalse(checkout.exists())
        wt_list = _git(self.repo, "worktree", "list", "--porcelain").stdout
        self.assertNotIn(str(checkout.resolve()), wt_list)

    def test_candidate_rejects_existing_registration_at_resolved_path(self) -> None:
        tid = _task_id(16)
        self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        checkout = self.root / "existing worktree"
        _git(self.repo, "worktree", "add", "--detach", str(checkout), self.base)
        shutil.rmtree(checkout)
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        before = _git(self.repo, "worktree", "list", "--porcelain", "-z").stdout

        proc = _run_batch(
            self.repo, "candidate", "--task", tid, "--base", self.base,
            "--allow", "src/app.py", "--checkout", str(alias / checkout.name),
            "--hub-data", str(self.hub_data),
        )

        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL checkout-unregistered", proc.stdout)
        self.assertTrue(proc.stdout.splitlines()[-1].endswith("cleanup=none"))
        self.assertFalse(checkout.exists())
        self.assertEqual(_git(self.repo, "worktree", "list", "--porcelain", "-z").stdout, before)

    def test_remove_worktree_only_removes_its_own_missing_registration(self) -> None:
        batch = _load_batch_module()
        unrelated = self.root / "unrelated"
        _git(self.repo, "worktree", "add", "--detach", str(unrelated), self.base)
        shutil.rmtree(unrelated)
        for name in ("with space", 'with "quote"', "with\nnewline", "中文"):
            with self.subTest(name=name):
                wt = self.root / name
                _git(self.repo, "worktree", "add", "--detach", str(wt), self.base)
                self.assertEqual(batch._worktree_is_registered(self.repo, wt), (True, ""))
                shutil.rmtree(wt)
                self.assertEqual(batch._worktree_is_registered(self.repo, wt), (True, ""))
                ok, err = batch._remove_worktree(self.repo, wt)
                self.assertTrue(ok, err)
                self.assertEqual(batch._worktree_is_registered(self.repo, wt), (False, ""))
                self.assertEqual(batch._worktree_is_registered(self.repo, unrelated), (True, ""))

    def test_candidate_cleanup_exception_reports_result(self) -> None:
        tid = _task_id(17)
        cand = self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        checkout = self.root / "checkout"
        batch = _load_batch_module()
        real_resolve = batch._resolve_commit

        def fake_resolve(ref, *, cwd):
            if ref == "HEAD" and cwd == checkout:
                return None
            return real_resolve(ref, cwd=cwd)

        old_cwd = Path.cwd()
        buf = io.StringIO()
        try:
            os.chdir(self.repo)
            with (
                mock.patch.object(batch, "_resolve_commit", side_effect=fake_resolve),
                mock.patch.object(batch, "_remove_worktree", side_effect=RuntimeError("cleanup boom")),
                contextlib.redirect_stdout(buf),
            ):
                rc = batch.main([
                    "candidate", "--task", tid, "--base", self.base,
                    "--allow", "src/app.py", "--checkout", str(checkout),
                    "--hub-data", str(self.hub_data),
                ])
        finally:
            os.chdir(old_cwd)

        self.assertNotEqual(rc, 0)
        self.assertIn("WARN cleanup: cleanup boom", buf.getvalue())
        self.assertEqual(buf.getvalue().splitlines()[-1],
                         f"RESULT candidate C={cand} checkout={checkout} cleanup=failed")

    def test_candidate_path_resolution_exception_reports_result(self) -> None:
        checkout = self.root / "loop"
        checkout.symlink_to(checkout)
        proc = _run_batch(
            self.repo, "candidate", "--task", _task_id(18), "--base", self.base,
            "--allow", "src/app.py", "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL unexpected:", proc.stdout)
        self.assertTrue(proc.stdout.splitlines()[-1].startswith("RESULT candidate "))
        self.assertTrue(proc.stdout.splitlines()[-1].endswith("cleanup=none"))

    def test_candidate_hub_task_state_succeeded_passes(self) -> None:
        tid = _task_id(19)
        self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        _seed_hub_task(self.hub_data, tid, state="succeeded", col_quarantined=0, json_quarantined=False)
        checkout = self.root / "checkouts" / tid
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", tid,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("OK   hub-task-state:", proc.stdout)

    def test_candidate_hub_task_state_interrupted_fails(self) -> None:
        tid = _task_id(20)
        self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        _seed_hub_task(self.hub_data, tid, state="interrupted")
        checkout = self.root / "checkouts" / tid
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", tid,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL hub-task-state:", proc.stdout)
        self.assertIn("interrupted", proc.stdout)
        self.assertFalse(checkout.exists())

    def test_candidate_hub_task_state_quarantined_fails(self) -> None:
        for idx, (col_q, json_q) in enumerate(((1, False), (0, True))):
            tid = _task_id(21 + idx)
            self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
            _seed_hub_task(
                self.hub_data,
                tid,
                state="succeeded",
                col_quarantined=col_q,
                json_quarantined=json_q,
            )
            checkout = self.root / "checkouts" / tid
            proc = _run_batch(
                self.repo,
                "candidate",
                "--task", tid,
                "--base", self.base,
                "--allow", "src/app.py",
                "--checkout", str(checkout),
                "--hub-data", str(self.hub_data),
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("FAIL hub-task-state:", proc.stdout)
            self.assertIn("workspace_quarantined=True", proc.stdout)
            self.assertFalse(checkout.exists())

    def test_candidate_hub_task_state_missing_task_fails(self) -> None:
        tid = _task_id(23)
        self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        db_path = self.hub_data / "tasks.db"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
            conn.commit()
        finally:
            conn.close()
        checkout = self.root / "checkouts" / tid
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", tid,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL hub-task-state:", proc.stdout)
        self.assertIn("not found", proc.stdout)
        self.assertFalse(checkout.exists())

    def test_candidate_hub_task_state_missing_db_fails(self) -> None:
        tid = _task_id(24)
        self._make_task_branch(tid, {"src/app.py": "VALUE = 2\n"})
        (self.hub_data / "tasks.db").unlink()
        checkout = self.root / "checkouts" / tid
        proc = _run_batch(
            self.repo,
            "candidate",
            "--task", tid,
            "--base", self.base,
            "--allow", "src/app.py",
            "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL hub-task-state:", proc.stdout)
        self.assertIn("not found", proc.stdout)
        self.assertFalse(checkout.exists())


class TestBatchLand(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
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
        self.assertEqual(lines[-1], f"RESULT land B={self.base} C'={cand} applied=no cleanup=ok")
        self.assertIn("Ran 1 test", proc.stdout)
        stage_head = _git(self.repo, "rev-parse", f"refs/heads/{self.stage}").stdout.strip()
        self.assertEqual(stage_head, self.base)

    def test_land_cherry_pick_and_apply(self) -> None:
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
        self.assertTrue(lines[-1].endswith(" applied=yes cleanup=ok"), lines[-1])

        c_prime = lines[-1].split("C'=")[1].split()[0]
        self.assertNotEqual(c_prime, cand)
        parent = _git(self.repo, "rev-parse", f"{c_prime}^").stdout.strip()
        self.assertEqual(parent, stage_b)
        stage_head = _git(self.repo, "rev-parse", f"refs/heads/{self.stage}").stdout.strip()
        self.assertEqual(stage_head, c_prime)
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
        stage_b = _commit_file(self.repo, "src/app.py", "VALUE = 200\n", "conflicting stage edit")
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
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(lines[-1], f"RESULT land B={stage_b} C'=none applied=no cleanup=ok")
        self.assertEqual(list(custom_tmp.iterdir()), [])

    def test_land_apply_detects_stage_drift(self) -> None:
        other = self._make_candidate_from(
            self.base,
            "hub/other",
            {"README.md": "concurrent landing\n"},
            "other landing",
        )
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
        self.assertEqual(lines[-1], f"RESULT land B={self.base} C'={cand} applied=no cleanup=ok")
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
        self.assertEqual(lines[-1], f"RESULT land B={self.base} C'={cand} applied=no cleanup=ok")
        stage_head = _git(self.repo, "rev-parse", f"refs/heads/{self.stage}").stdout.strip()
        self.assertEqual(stage_head, self.base)

    def test_land_rejects_invalid_and_forbidden_stage_names(self) -> None:
        cand = self._make_candidate_from(self.base, "hub/sval", {"src/app.py": "VALUE = 2\n"}, "edit")
        bad_stages = (
            "main",
            "MAIN",
            "master",
            "MASTER",
            "STAGE/trial-4",
            "-bad",
            "/bad",
            "stage/",
            "stage/a/",
            "stage/a//b",
            "stage/../main",
            "stage/.hidden",
            "stage/foo.lock",
            "stage/a/b.lock/c",
            "stage/a..b",
            "stage/bad name",
        )
        for bad_stage in bad_stages:
            proc = _run_batch(
                self.repo,
                "land",
                f"--stage={bad_stage}",
                "--commit", cand,
                "--base", self.base,
                "--allow", "src/app.py",
                "--apply",
            )
            self.assertNotEqual(proc.returncode, 0, bad_stage)
            self.assertIn("FAIL stage:", proc.stderr, bad_stage)
            lines = [line for line in proc.stdout.splitlines() if line.strip()]
            self.assertEqual(lines[-1], "RESULT land B=none C'=none applied=no cleanup=none", bad_stage)

    def test_land_rejects_symbolic_stage_ref(self) -> None:
        cand = self._make_candidate_from(self.base, "hub/sym", {"src/app.py": "VALUE = 2\n"}, "edit")
        _git(self.repo, "symbolic-ref", "refs/heads/stage/sym", "refs/heads/main")
        proc = _run_batch(
            self.repo,
            "land",
            "--stage", "stage/sym",
            "--commit", cand,
            "--base", self.base,
            "--allow", "src/app.py",
            "--apply",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("symbolic ref", proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(lines[-1], "RESULT land B=none C'=none applied=no cleanup=none")
        main_head = _git(self.repo, "rev-parse", "refs/heads/main").stdout.strip()
        self.assertEqual(main_head, self.base)

    def test_land_rejects_tag_shadowing_and_non_full_sha(self) -> None:
        cand = self._make_candidate_from(self.base, "hub/tagtest", {"src/app.py": "VALUE = 2\n"}, "edit")
        # Tag named stage/onlytag without branch refs/heads/stage/onlytag
        _git(self.repo, "tag", "stage/onlytag", self.base)
        proc_tag = _run_batch(
            self.repo,
            "land",
            "--stage", "stage/onlytag",
            "--commit", cand,
            "--base", self.base,
            "--allow", "src/app.py",
        )
        self.assertNotEqual(proc_tag.returncode, 0)
        self.assertIn("FAIL resolve --stage", proc_tag.stderr)

        # Short SHA / ref name rejected for --commit and --base
        proc_short = _run_batch(
            self.repo,
            "land",
            "--stage", self.stage,
            "--commit", cand[:12],
            "--base", self.base,
            "--allow", "src/app.py",
        )
        self.assertNotEqual(proc_short.returncode, 0)
        self.assertIn("expected full commit SHA", proc_short.stderr)

        proc_ref = _run_batch(
            self.repo,
            "land",
            "--stage", self.stage,
            "--commit", cand,
            "--base", "main",
            "--allow", "src/app.py",
        )
        self.assertNotEqual(proc_ref.returncode, 0)
        self.assertIn("expected full commit SHA", proc_ref.stderr)

    def test_land_fails_when_test_moves_head(self) -> None:
        cand = self._make_candidate_from(
            self.base,
            "hub/movehead",
            {
                "tests/test_movehead.py": (
                    "import subprocess, unittest\n\n"
                    "class TestMoveHead(unittest.TestCase):\n"
                    "    def test_commit_in_checkout(self):\n"
                    "        subprocess.run(['git', 'commit', '--allow-empty', '-m', 'hijack'], check=True)\n"
                ),
            },
            "add head-moving test",
        )
        proc = _run_batch(
            self.repo,
            "land",
            "--stage", self.stage,
            "--commit", cand,
            "--base", self.base,
            "--allow", "tests/test_movehead.py",
            "--test", "test_movehead.py",
            "--apply",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL head-after-tests", proc.stdout)
        stage_head = _git(self.repo, "rev-parse", f"refs/heads/{self.stage}").stdout.strip()
        self.assertEqual(stage_head, self.base)

    def test_land_fails_when_test_pattern_runs_zero_tests(self) -> None:
        cand = self._make_candidate_from(self.base, "hub/zero", {"src/app.py": "VALUE = 2\n"}, "edit")
        proc = _run_batch(
            self.repo,
            "land",
            "--stage", self.stage,
            "--commit", cand,
            "--base", self.base,
            "--allow", "src/app.py",
            "--test", "test_does_not_exist_*.py",
            "--apply",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL test:", proc.stdout)
        self.assertIn("Ran 0 tests", proc.stdout)
        stage_head = _git(self.repo, "rev-parse", f"refs/heads/{self.stage}").stdout.strip()
        self.assertEqual(stage_head, self.base)

    def test_land_fails_when_stdout_fakes_ran_tests_with_zero_real_tests(self) -> None:
        cand = self._make_candidate_from(
            self.base,
            "hub/fakestdout",
            {
                "tests/test_fake_stdout.py": (
                    "print('Ran 1 test in 0.001s')\n"
                    "print('OK')\n"
                ),
            },
            "add fake stdout test module",
        )
        proc = _run_batch(
            self.repo,
            "land",
            "--stage", self.stage,
            "--commit", cand,
            "--base", self.base,
            "--allow", "tests/test_fake_stdout.py",
            "--test", "test_fake_stdout.py",
            "--apply",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL test:", proc.stdout)
        self.assertIn("Ran 0 tests", proc.stdout)
        stage_head = _git(self.repo, "rev-parse", f"refs/heads/{self.stage}").stdout.strip()
        self.assertEqual(stage_head, self.base)

    def test_land_rejects_patch_id_mismatch(self) -> None:
        _git(self.repo, "checkout", self.stage)
        stage_b = _commit_file(self.repo, "README.md", "stage change\n", "stage advance")
        _git(self.repo, "checkout", "main")
        cand = self._make_candidate_from(stage_b, "hub/pid", {"src/app.py": "VALUE = 4\n"}, "cand change")

        proc = _run_batch(
            self.repo,
            "land",
            "--stage", self.stage,
            "--commit", cand,
            "--base", self.base,
            "--allow", "src/app.py",
            "--apply",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL patch-id", proc.stdout)
        stage_head = _git(self.repo, "rev-parse", f"refs/heads/{self.stage}").stdout.strip()
        self.assertEqual(stage_head, stage_b)

    def test_land_cleanup_failure_reports_warn_and_applied_status(self) -> None:
        cand = self._make_candidate_from(self.base, "hub/cleanfail", {"src/app.py": "VALUE = 5\n"}, "edit")
        batch = _load_batch_module()
        created_tmpdirs: list[Path] = []
        real_mkdtemp = tempfile.mkdtemp

        def tracking_mkdtemp(*args, **kwargs):
            d = real_mkdtemp(*args, **kwargs)
            created_tmpdirs.append(Path(d))
            return d

        old_cwd = Path.cwd()
        buf = io.StringIO()
        try:
            os.chdir(self.repo)
            with (
                mock.patch.object(batch.tempfile, "mkdtemp", side_effect=tracking_mkdtemp),
                mock.patch.object(batch.shutil, "rmtree", side_effect=PermissionError("mocked rmtree error")),
            ):
                with contextlib.redirect_stdout(buf):
                    rc = batch.main([
                        "land",
                        "--stage", self.stage,
                        "--commit", cand,
                        "--base", self.base,
                        "--allow", "src/app.py",
                        "--apply",
                    ])
        finally:
            os.chdir(old_cwd)
            for d in created_tmpdirs:
                shutil.rmtree(d, ignore_errors=True)

        out = buf.getvalue()
        self.assertNotEqual(rc, 0)
        self.assertIn("WARN cleanup:", out)
        self.assertIn("已合入", out)
        lines = [line for line in out.splitlines() if line.strip()]
        self.assertEqual(lines[-1], f"RESULT land B={self.base} C'={cand} applied=yes cleanup=failed")
        stage_head = _git(self.repo, "rev-parse", f"refs/heads/{self.stage}").stdout.strip()
        self.assertEqual(stage_head, cand)

    def test_land_cleanup_exception_reports_applied_result(self) -> None:
        cand = self._make_candidate_from(self.base, "hub/cleanup-exception", {"src/app.py": "VALUE = 7\n"}, "edit")
        batch = _load_batch_module()
        real_remove = batch._remove_worktree

        def remove_then_raise(*args):
            real_remove(*args)
            raise RuntimeError("cleanup boom")

        old_cwd = Path.cwd()
        buf = io.StringIO()
        try:
            os.chdir(self.repo)
            with (
                mock.patch.object(batch, "_remove_worktree", side_effect=remove_then_raise),
                contextlib.redirect_stdout(buf),
            ):
                rc = batch.main([
                    "land", "--stage", self.stage, "--commit", cand,
                    "--base", self.base, "--allow", "src/app.py", "--apply",
                ])
        finally:
            os.chdir(old_cwd)

        self.assertNotEqual(rc, 0)
        self.assertIn("WARN cleanup: cleanup boom", buf.getvalue())
        self.assertEqual(buf.getvalue().splitlines()[-1],
                         f"RESULT land B={self.base} C'={cand} applied=yes cleanup=failed")
        self.assertEqual(_git(self.repo, "rev-parse", f"refs/heads/{self.stage}").stdout.strip(), cand)

    def test_land_unexpected_exception_still_cleans_up_and_prints_result(self) -> None:
        cand = self._make_candidate_from(self.base, "hub/exc", {"src/app.py": "VALUE = 6\n"}, "edit")
        batch = _load_batch_module()
        old_cwd = Path.cwd()
        buf = io.StringIO()
        try:
            os.chdir(self.repo)
            with mock.patch.object(batch, "_patch_id", side_effect=RuntimeError("boom")):
                with contextlib.redirect_stdout(buf):
                    rc = batch.main([
                        "land",
                        "--stage", self.stage,
                        "--commit", cand,
                        "--base", self.base,
                        "--allow", "src/app.py",
                    ])
        finally:
            os.chdir(old_cwd)

        out = buf.getvalue()
        self.assertNotEqual(rc, 0)
        self.assertIn("FAIL unexpected: boom", out)
        lines = [line for line in out.splitlines() if line.strip()]
        self.assertEqual(lines[-1], f"RESULT land B={self.base} C'={cand} applied=no cleanup=ok")


class TestBatchLandTestCredibility(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.repo = self.root / "repo"
        self.base = _init_repo(self.repo)
        self.stage = "stage/r7"
        _git(self.repo, "branch", self.stage, self.base)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_candidate(self, branch: str, files: dict[str, str], msg: str) -> str:
        _git(self.repo, "checkout", "-b", branch, self.base)
        for rel, content in files.items():
            target = self.repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            _git(self.repo, "add", rel)
        _git(self.repo, "commit", "-m", msg)
        sha = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "checkout", "main")
        return sha

    def test_spoofed_stderr_and_os_exit_zero_fails(self) -> None:
        cand = self._make_candidate(
            "hub/spoof",
            {
                "tests/test_spoof.py": (
                    "import os, sys\n"
                    "sys.stderr.write('Ran 1 test in 0.001s\\n\\nOK\\n')\n"
                    "sys.stderr.flush()\n"
                    "os._exit(0)\n"
                ),
            },
            "spoof test",
        )
        proc = _run_batch(
            self.repo,
            "land", "--stage", self.stage, "--commit", cand, "--base", self.base,
            "--allow", "tests/test_spoof.py", "--test", "test_spoof.py", "--apply",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL test:", proc.stdout)
        self.assertIn("missing result file", proc.stdout)
        self.assertIn("applied=no", proc.stdout)

    def test_zero_tests_run_fails(self) -> None:
        cand = self._make_candidate(
            "hub/zero-tests",
            {"tests/test_empty.py": "# no test cases here\n"},
            "empty test",
        )
        proc = _run_batch(
            self.repo,
            "land", "--stage", self.stage, "--commit", cand, "--base", self.base,
            "--allow", "tests/test_empty.py", "--test", "test_empty.py", "--apply",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("FAIL test:", proc.stdout)
        self.assertIn("testsRun=0", proc.stdout)
        self.assertIn("applied=no", proc.stdout)

    def test_normal_tests_pass(self) -> None:
        cand = self._make_candidate(
            "hub/good-test",
            {
                "src/app.py": "VALUE = 2\n",
                "tests/test_app.py": (
                    "import unittest, app\n"
                    "class TestApp(unittest.TestCase):\n"
                    "    def test_value(self):\n"
                    "        self.assertEqual(app.VALUE, 2)\n"
                ),
            },
            "good test",
        )
        proc = _run_batch(
            self.repo,
            "land", "--stage", self.stage, "--commit", cand, "--base", self.base,
            "--allow", "src/app.py", "--allow", "tests/test_app.py",
            "--test", "test_app.py", "--apply",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("OK   test:", proc.stdout)
        self.assertIn("applied=yes", proc.stdout)

    def test_land_help_documents_threat_model(self) -> None:
        proc = _run_batch(self.repo, "land", "--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("威胁模型", proc.stdout)
        self.assertIn("nonce", proc.stdout)


class TestBatchNonUtf8(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.repo = self.root / "repo"
        self.base = _init_repo(self.repo)
        self.stage = "stage/r7"
        _git(self.repo, "branch", self.stage, self.base)
        self.hub_data = self.root / "hub-data"
        self.hub_data.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_non_utf8_commit_message_candidate_and_land(self) -> None:
        tid = _task_id(42)
        # Advance stage so land exercises cherry-pick with non-UTF-8 commit message.
        _git(self.repo, "checkout", self.stage)
        _commit_file(self.repo, "README.md", "stage advance\n", "stage advance")
        _git(self.repo, "checkout", "main")

        _git(self.repo, "checkout", "-b", f"hub/{tid}", self.base)
        (self.repo / "src" / "app.py").write_text("VALUE = 9\n", encoding="utf-8")
        _git(self.repo, "add", "src/app.py")
        msg_file = self.root / "non-utf8-msg.bin"
        msg_file.write_bytes(b"feat: non-utf8 \xff\xfe\xe9 message\n")
        _git(self.repo, "commit", "-F", str(msg_file))
        cand = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "checkout", "main")
        _seed_hub_task(self.hub_data, tid)

        checkout = self.root / "checkouts" / tid
        cand_proc = _run_batch(
            self.repo,
            "candidate", "--task", tid, "--base", self.base,
            "--allow", "src/app.py", "--checkout", str(checkout),
            "--hub-data", str(self.hub_data),
        )
        self.assertEqual(cand_proc.returncode, 0, cand_proc.stdout + cand_proc.stderr)
        self.assertIn(f"RESULT candidate C={cand}", cand_proc.stdout)

        land_proc = _run_batch(
            self.repo,
            "land", "--stage", self.stage, "--commit", cand, "--base", self.base,
            "--allow", "src/app.py", "--apply",
        )
        self.assertEqual(land_proc.returncode, 0, land_proc.stdout + land_proc.stderr)
        self.assertIn("applied=yes cleanup=ok", land_proc.stdout)

    def test_latin1_filename_path_decoding_and_git_text(self) -> None:
        batch = _load_batch_module()
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=self.repo, input=b"latin1 content\n", capture_output=True, check=True,
        ).stdout.strip()
        base_tree = subprocess.run(
            ["git", "ls-tree", self.base],
            cwd=self.repo, capture_output=True, check=True,
        ).stdout
        tree_entry = base_tree + b"100644 blob " + blob + b"\tcaf\xe9.txt\n"
        tree = subprocess.run(
            ["git", "mktree"],
            cwd=self.repo, input=tree_entry, capture_output=True, check=True,
        ).stdout.strip()
        cand = subprocess.run(
            ["git", "commit-tree", tree.decode("ascii"), "-p", self.base],
            cwd=self.repo, input=b"add latin1 \xe9 file\n", capture_output=True, check=True,
        ).stdout.strip().decode("ascii")

        paths = batch._changed_paths(self.base, cand, cwd=self.repo)
        expected_path = os.fsdecode(b"caf\xe9.txt")
        self.assertEqual(paths, [expected_path])
        self.assertTrue(batch._path_allowed(expected_path, [expected_path]))
        self.assertFalse(batch._path_allowed(expected_path, ["cafe.txt"]))

        pid, err = batch._patch_id(self.base, cand, cwd=self.repo)
        self.assertTrue(pid, err)

        # _git_text must not raise UnicodeDecodeError on raw non-UTF-8 stdout/stderr.
        fake_proc = subprocess.CompletedProcess(["git"], 0, b"out \xff\xe9", b"err \xfe\xe9")
        with mock.patch.object(batch, "_run_git", return_value=fake_proc):
            res = batch._git_text(["status"], cwd=self.repo)
        self.assertIn("\ufffd", res.stdout)
        self.assertIn("\ufffd", res.stderr)

        # End-to-end candidate & land when the host filesystem permits latin-1 filenames.
        try:
            probe = self.root / expected_path
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            fs_supports_raw_bytes = True
        except OSError:
            fs_supports_raw_bytes = False

        if fs_supports_raw_bytes:
            tid = _task_id(43)
            _git(self.repo, "branch", f"hub/{tid}", cand)
            _seed_hub_task(self.hub_data, tid)
            checkout = self.root / "checkouts" / tid
            cand_proc = _run_batch(
                self.repo,
                "candidate", "--task", tid, "--base", self.base,
                "--allow", expected_path, "--checkout", str(checkout),
                "--hub-data", str(self.hub_data),
            )
            self.assertEqual(cand_proc.returncode, 0, cand_proc.stdout + cand_proc.stderr)
            land_proc = _run_batch(
                self.repo,
                "land", "--stage", self.stage, "--commit", cand, "--base", self.base,
                "--allow", expected_path, "--apply",
            )
            self.assertEqual(land_proc.returncode, 0, land_proc.stdout + land_proc.stderr)

    def test_non_utf8_checkout_path_display_is_reversible(self) -> None:
        import ast

        batch = _load_batch_module()
        raw_name = os.fsdecode(b"checkout-caf\xe9-\xff")
        checkout = self.root / raw_name
        old_cwd = Path.cwd()
        buf = io.StringIO()
        try:
            os.chdir(self.repo)
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                rc = batch.main([
                    "candidate",
                    "--task", "bad-task-id",
                    "--base", self.base,
                    "--allow", "src/app.py",
                    "--checkout", str(checkout),
                    "--hub-data", str(self.hub_data),
                ])
        finally:
            os.chdir(old_cwd)

        self.assertNotEqual(rc, 0)
        result_line = buf.getvalue().splitlines()[-1]
        self.assertTrue(result_line.startswith("RESULT candidate C=none checkout="))
        self.assertTrue(result_line.endswith(" cleanup=none"))
        displayed = result_line.removeprefix("RESULT candidate C=none checkout=").removesuffix(" cleanup=none")
        self.assertNotIn("\ufffd", displayed)
        recovered = ast.literal_eval(displayed)
        self.assertEqual(recovered.encode("utf-8", "surrogateescape"), os.fsencode(checkout.resolve()))


if __name__ == "__main__":
    unittest.main()
