import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub.workspaces import MAX_ARTIFACT_BYTES, Workspaces
from hub_fixtures import git


class WorkspaceArtifactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init')
        git(self.repo, 'config', 'user.email', 'test@example.com')
        git(self.repo, 'config', 'user.name', 'test')
        (self.repo / 'tracked.txt').write_text('base\n', encoding='utf-8')
        git(self.repo, 'add', 'tracked.txt')
        git(self.repo, 'commit', '-m', 'init')

    def test_small_untracked_remains_compatible(self):
        ws = Workspaces(self.root / 'data')
        prepared = ws.prepare(dict(id='t1', cwd=str(self.repo), mode='edit_worktree'))
        target = Path(prepared['workspace'])
        (target / 'note.txt').write_text('hello budget\n', encoding='utf-8')
        artifacts = ws.artifacts(dict(prepared, mode='edit_worktree'))
        self.assertIn('hello budget', artifacts['diff'])
        self.assertEqual(artifacts['artifact_budget_bytes'], MAX_ARTIFACT_BYTES)
        self.assertNotIn('artifact_truncated', artifacts)

    def test_budget_marks_truncation_without_partial_diff(self):
        ws = Workspaces(self.root / 'data', max_artifact_bytes=200)
        prepared = ws.prepare(dict(id='t2', cwd=str(self.repo), mode='edit_worktree'))
        target = Path(prepared['workspace'])
        (target / 'tracked.txt').write_text('base\n' + ('x' * 500) + '\n', encoding='utf-8')
        artifacts = ws.artifacts(dict(prepared, mode='edit_worktree'))
        self.assertTrue(artifacts.get('artifact_truncated'))
        self.assertEqual(artifacts['diff'], '')
        self.assertTrue(any(item.get('reason') == 'diff_budget_exceeded'
                            for item in artifacts['artifact_omitted']))
        self.assertTrue(any(item.get('path') == 'tracked.txt'
                            for item in artifacts['artifact_omitted']))

    def test_untracked_budget_lists_omitted_files(self):
        ws = Workspaces(self.root / 'data', max_artifact_bytes=80)
        prepared = ws.prepare(dict(id='t3', cwd=str(self.repo), mode='edit_worktree'))
        target = Path(prepared['workspace'])
        (target / 'big.txt').write_text('y' * 200, encoding='utf-8')
        artifacts = ws.artifacts(dict(prepared, mode='edit_worktree'))
        self.assertTrue(artifacts.get('artifact_truncated'))
        omitted = {item['path']: item for item in artifacts['artifact_omitted']}
        self.assertIn('big.txt', omitted)
        self.assertEqual(omitted['big.txt']['reason'], 'budget_exceeded')

    def test_skips_symlink_and_binary_with_markers(self):
        ws = Workspaces(self.root / 'data')
        prepared = ws.prepare(dict(id='t4', cwd=str(self.repo), mode='edit_worktree'))
        target = Path(prepared['workspace'])
        (target / 'bin.dat').write_bytes(b'hello\x00world')
        link = target / 'link.txt'
        try:
            link.symlink_to(target / 'tracked.txt')
            linked = True
        except OSError:
            linked = False
        artifacts = ws.artifacts(dict(prepared, mode='edit_worktree'))
        omitted = {item['path']: item['reason'] for item in artifacts.get('artifact_omitted', [])}
        self.assertEqual(omitted.get('bin.dat'), 'binary')
        if linked:
            self.assertEqual(omitted.get('link.txt'), 'symlink')
        self.assertTrue(artifacts.get('artifact_truncated'))

    def test_large_diff_overflow_returns_without_hang(self):
        ws = Workspaces(self.root / "data", max_artifact_bytes=1024)
        prepared = ws.prepare(dict(id="hang", cwd=str(self.repo), mode="edit_worktree"))
        target = Path(prepared["workspace"])
        (target / "tracked.txt").write_text("base\n" + ("A" * 2_000_000) + "\n", encoding="utf-8")
        box = {}

        def run():
            try:
                box["artifacts"] = ws.artifacts(dict(prepared, mode="edit_worktree"))
            except Exception as error:
                box["error"] = error

        worker = threading.Thread(target=run, daemon=True)
        started = time.monotonic()
        worker.start()
        worker.join(timeout=5)
        elapsed = time.monotonic() - started
        self.assertFalse(worker.is_alive(), f"artifacts hung for {elapsed:.2f}s")
        self.assertNotIn("error", box, box.get("error"))
        artifacts = box["artifacts"]
        self.assertTrue(artifacts.get("artifact_truncated"))
        self.assertEqual(artifacts["diff"], "")
        self.assertTrue(any(item.get("reason") == "diff_budget_exceeded"
                            for item in artifacts["artifact_omitted"]))

    def test_utf8_diff_exact_across_64kib_boundary(self):
        han = chr(0x4e00) * 50_000
        ws = Workspaces(self.root / "data", max_artifact_bytes=2 * 1024 * 1024)
        prepared = ws.prepare(dict(id="utf8", cwd=str(self.repo), mode="edit_worktree"))
        target = Path(prepared["workspace"])
        (target / "tracked.txt").write_text("base\n" + han + "\n", encoding="utf-8")
        expected = git(target, "diff", prepared["baseline"], "--").decode("utf-8")
        self.assertGreater(len(expected.encode("utf-8")), 64 * 1024)
        artifacts = ws.artifacts(dict(prepared, mode="edit_worktree"))
        self.assertFalse(artifacts.get("artifact_truncated", False))
        self.assertNotIn("\ufffd", artifacts["diff"])
        self.assertEqual(artifacts["diff"], expected)

    def test_untracked_bounded_read_growing_file(self):
        """After stat says file fits, a grown file must not be absorbed unbounded."""
        import io
        ws = Workspaces(self.root / "data", max_artifact_bytes=10_000)
        prepared = ws.prepare(dict(id="grow", cwd=str(self.repo), mode="edit_worktree"))
        target = Path(prepared["workspace"])
        grow = target / "grow.txt"
        grow.write_text("small\n", encoding="utf-8")
        real_open = Path.open

        def fake_open(self, *a, **k):
            if self.name == "grow.txt" and (not a or a[0] == "rb" or k.get("mode") == "rb"):
                # Stat already saw small size; return a large payload on read.
                return io.BytesIO(("Z" * 50_000).encode("utf-8"))
            return real_open(self, *a, **k)

        with patch.object(Path, "open", fake_open):
            artifacts = ws.artifacts(dict(prepared, mode="edit_worktree"))
        self.assertTrue(artifacts.get("artifact_truncated"))
        omitted = {item["path"]: item["reason"] for item in artifacts.get("artifact_omitted", [])}
        self.assertEqual(omitted.get("grow.txt"), "budget_exceeded")
        self.assertLess(len(artifacts.get("diff", "")), 40_000)


if __name__ == '__main__':
    unittest.main()
