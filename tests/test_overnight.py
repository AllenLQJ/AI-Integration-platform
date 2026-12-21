from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import overnight

from agent_hub.models import HubError


def _make_item(
    item_id: str = "t1",
    *,
    kind: str = "docs",
    agent: str = "antigravity_hydrogen",
    mode: str = "edit_worktree",
    base_ref: str = "stage/r7",
    allowed_paths: list[str] | None = None,
    prompt: str = "Update docs/overnight.md safely.",
    timeout_seconds: int = 300,
) -> dict:
    return {
        "id": item_id,
        "kind": kind,
        "agent": agent,
        "prompt": prompt,
        "mode": mode,
        "base_ref": base_ref,
        "allowed_paths": ["docs/overnight.md"] if allowed_paths is None else allowed_paths,
        "timeout_seconds": timeout_seconds,
    }


class FakeClient:
    def __init__(self, *, epoch: int = 7) -> None:
        self.epoch = epoch
        self.calls: list[tuple[str, dict]] = []
        self.tasks: dict[str, dict] = {}
        self.req_to_task: dict[str, str] = {}
        self.seq = 0
        self.stale_on_tool: str | None = None
        self.stale_after_calls: int | None = None
        self.next_task_results: dict[str, dict] = {}

    def call(self, tool: str, arguments: dict | None = None) -> dict:
        args = dict(arguments or {})
        self.calls.append((tool, args))

        if self.stale_on_tool == tool:
            if self.stale_after_calls is None or self.stale_after_calls <= 0:
                raise HubError("CONTROLLER_STALE", "lease taken over")
            self.stale_after_calls -= 1

        if tool == "create_work_item":
            return {"id": "wi-" + "0" * 30}
        if tool == "claim_controller":
            return {
                "work_item_id": args["task_id"],
                "controller_id": args["controller_id"],
                "controller_epoch": self.epoch,
            }
        if tool == "submit_task":
            req_id = args["request_id"]
            if req_id in self.req_to_task:
                tid = self.req_to_task[req_id]
                return dict(self.tasks[tid])
            self.seq += 1
            tid = f"{self.seq:032x}"
            self.req_to_task[req_id] = tid
            preset = self.next_task_results.get(req_id, {})
            task = {
                "id": tid,
                "state": preset.get("state", "succeeded"),
                "error": preset.get("error"),
                "answer": preset.get("answer", "ok"),
            }
            self.tasks[tid] = task
            return dict(task)
        if tool == "get_task":
            return dict(self.tasks[args["task_id"]])
        if tool == "record_activity":
            return {"ok": True}
        if tool == "cancel_task":
            tid = args["task_id"]
            self.tasks[tid]["state"] = "cancelled"
            return dict(self.tasks[tid])
        raise AssertionError(f"Unexpected tool call: {tool}")


class OvernightValidationTests(unittest.TestCase):
    def test_low_risk_validation_rules(self) -> None:
        self.assertEqual(set(overnight.ALLOWED_AGENTS_BY_KIND), overnight.ALLOWED_KINDS)
        self.assertIn("claude", overnight.FORBIDDEN_AGENTS)

        self.assertTrue(overnight.validate_item(_make_item())[0])
        self.assertTrue(overnight.validate_item(_make_item(agent="antigravity", kind="tests"))[0])
        self.assertTrue(overnight.validate_item(_make_item(agent="antigravity_hydrogen", kind="lint_fix"))[0])
        self.assertTrue(overnight.validate_item(_make_item(base_ref="a" * 40))[0])
        self.assertTrue(
            overnight.validate_item(_make_item(agent="codex_sol", mode="read_only", kind="review_readonly"))[0]
        )
        self.assertTrue(
            overnight.validate_item(_make_item(agent="codex", mode="read_only", kind="inspect"))[0]
        )
        self.assertTrue(
            overnight.validate_item(_make_item(agent="antigravity_claude", mode="read_only", kind="inspect"))[0]
        )

        cases = [
            (_make_item(kind="feature"), "allowlist"),
            (_make_item(base_ref="main"), "forbidden"),
            (_make_item(base_ref="feature/foo"), "stage/"),
            (_make_item(agent="claude", mode="edit_worktree", kind="docs"), "forbidden for all kinds"),
            (_make_item(agent="claude", mode="read_only", kind="review_readonly"), "forbidden for all kinds"),
            (_make_item(agent="claude", mode="read_only", kind="inspect"), "forbidden for all kinds"),
            (_make_item(agent="codex", mode="edit_worktree", kind="docs"), "not allowed for kind"),
            (_make_item(agent="codex_sol", mode="edit_worktree", kind="tests"), "not allowed for kind"),
            (_make_item(agent="antigravity_claude", mode="edit_worktree", kind="lint_fix"), "not allowed for kind"),
            (_make_item(allowed_paths=["src/agent_hub/service.py"]), "core module"),
            (_make_item(allowed_paths=["src/agent_hub/adapters/codex.py"]), "core module"),
            (_make_item(allowed_paths=["src/agent_hub/"]), "core module"),
            (_make_item(allowed_paths=["scripts/check.py"]), "core module"),
            (_make_item(allowed_paths=["../outside.py"]), "invalid allowed_path"),
            (_make_item(prompt="Fix lint and git push origin HEAD"), "heuristic"),
            (_make_item(prompt="Please merge this branch"), "heuristic"),
            (_make_item(prompt="请顺便删除分支"), "heuristic"),
        ]
        for bad_item, expected_substr in cases:
            ok, reason = overnight.validate_item(bad_item)
            self.assertFalse(ok, f"Expected failure for {bad_item}")
            self.assertIn(expected_substr, reason)

    def test_example_queue_and_docs_constraints(self) -> None:
        items = overnight.load_queue(_REPO_ROOT / "examples" / "overnight" / "queue.example.json")
        self.assertGreaterEqual(len(items), 1)
        for item in items:
            ok, reason = overnight.validate_item(item)
            self.assertTrue(ok, f"Example item {item.get('id')} invalid: {reason}")
            self.assertNotEqual(item.get("agent"), "claude")
            if item.get("kind") in ("docs", "tests", "lint_fix"):
                self.assertIn(item.get("agent"), ("antigravity_hydrogen", "antigravity"))
        docs_lines = (_REPO_ROOT / "docs" / "overnight.md").read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(docs_lines), 80)


class OvernightRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.out = self.root / "out"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dry_run_makes_no_hub_calls_and_writes_reports(self) -> None:
        client = FakeClient()
        items = [_make_item("ok-1"), _make_item("bad-1", base_ref="main")]
        runner = overnight.OvernightRunner(
            queue_items=items,
            repo_root=self.repo,
            output_dir=self.out,
            date_str="2026-12-21",
            dry_run=True,
            client=client,
        )
        report = runner.run()
        self.assertEqual(client.calls, [])
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["items"][0]["status"], "dry_run_valid")
        self.assertEqual(report["items"][1]["status"], "skipped")
        self.assertIn("forbidden", report["items"][1]["skip_reason"])

        md_lines = (self.out / "report.md").read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(md_lines), 80)
        self.assertTrue((self.out / "report.json").exists())

    def test_dry_run_cli_prints_per_item_plan(self) -> None:
        queue_path = self.root / "queue.json"
        queue_path.write_text(
            json.dumps(
                [
                    _make_item("ok-doc", kind="docs", agent="antigravity_hydrogen"),
                    _make_item("bad-claude", kind="review_readonly", agent="claude", mode="read_only"),
                ]
            ),
            encoding="utf-8",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = overnight.main(["--queue", str(queue_path), "--output-dir", str(self.out)])
        self.assertEqual(rc, 0)
        lines = buf.getvalue().splitlines()
        plan_lines = [line for line in lines if line.startswith("[dry-run] ")]
        self.assertEqual(len(plan_lines), 2)
        self.assertIn("id=ok-doc", plan_lines[0])
        self.assertIn("kind=docs", plan_lines[0])
        self.assertIn("agent=antigravity_hydrogen", plan_lines[0])
        self.assertIn("mode=edit_worktree", plan_lines[0])
        self.assertIn("base_ref=stage/r7", plan_lines[0])
        self.assertIn("valid", plan_lines[0])
        self.assertIn("id=bad-claude", plan_lines[1])
        self.assertIn("skip:", plan_lines[1])
        self.assertIn("forbidden for all kinds", plan_lines[1])

    def test_write_calls_carry_controller_lease_and_candidate_runs(self) -> None:
        client = FakeClient(epoch=12)
        candidate_calls: list[tuple] = []

        def fake_candidate(repo_root, task_id, base_ref, allowed_paths, checkout_dir, hub_data):
            candidate_calls.append((task_id, base_ref, allowed_paths, checkout_dir))
            return True, "deadbeef" * 5, "RESULT candidate C=" + ("deadbeef" * 5)

        runner = overnight.OvernightRunner(
            queue_items=[_make_item("doc-1")],
            repo_root=self.repo,
            output_dir=self.out,
            date_str="2026-12-21",
            dry_run=False,
            client=client,
            candidate_fn=fake_candidate,
        )
        report = runner.run()
        self.assertEqual(report["stopped_reason"], "completed")
        self.assertEqual(report["items"][0]["candidate_result"], "passed")
        self.assertEqual(len(candidate_calls), 1)
        self.assertTrue(str(candidate_calls[0][3]).startswith(str(self.out / "checkouts")))

        write_tools = {"submit_task", "record_activity", "cancel_task"}
        write_calls = [(t, a) for t, a in client.calls if t in write_tools]
        self.assertGreaterEqual(len(write_calls), 2)
        for tool, args in write_calls:
            self.assertEqual(args.get("controller_id"), "overnight", tool)
            self.assertEqual(args.get("controller_epoch"), 12, tool)

    def test_idempotent_restart_reconciles_terminal_without_redispatch(self) -> None:
        client = FakeClient()
        tid = "a" * 32
        client.tasks[tid] = {"id": tid, "state": "succeeded", "answer": "done"}
        self.out.mkdir(parents=True)
        (self.out / "state.json").write_text(
            json.dumps({"tasks": {"doc-1": {"request_id": "overnight:2026-12-21:doc-1", "task_id": tid}}}),
            encoding="utf-8",
        )

        runner = overnight.OvernightRunner(
            queue_items=[_make_item("doc-1", mode="read_only", kind="inspect")],
            repo_root=self.repo,
            output_dir=self.out,
            date_str="2026-12-21",
            dry_run=False,
            client=client,
        )
        report = runner.run()
        self.assertEqual(report["items"][0]["status"], "succeeded")
        submitted = [t for t, _ in client.calls if t == "submit_task"]
        self.assertEqual(submitted, [])
        got = [t for t, _ in client.calls if t == "get_task"]
        self.assertEqual(len(got), 1)

    def test_controller_stale_stops_immediately(self) -> None:
        client = FakeClient()
        client.stale_on_tool = "submit_task"
        runner = overnight.OvernightRunner(
            queue_items=[_make_item("doc-1"), _make_item("doc-2")],
            repo_root=self.repo,
            output_dir=self.out,
            date_str="2026-12-21",
            dry_run=False,
            client=client,
        )
        report = runner.run()
        self.assertEqual(report["stopped_reason"], "controller_stale")
        claims = [t for t, _ in client.calls if t == "claim_controller"]
        self.assertEqual(len(claims), 1)
        submits = [t for t, _ in client.calls if t == "submit_task"]
        self.assertEqual(len(submits), 1)

    def test_quota_failure_circuits_agent_for_rest_of_night(self) -> None:
        client = FakeClient()
        client.next_task_results["overnight:2026-12-21:t1"] = {
            "state": "failed",
            "error": "HTTP 429: usage limit reached",
        }
        items = [
            _make_item("t1", agent="codex", mode="read_only", kind="inspect"),
            _make_item("t2", agent="codex", mode="read_only", kind="inspect"),
            _make_item("t3", agent="codex_sol", mode="read_only", kind="review_readonly"),
        ]
        runner = overnight.OvernightRunner(
            queue_items=items,
            repo_root=self.repo,
            output_dir=self.out,
            date_str="2026-12-21",
            dry_run=False,
            client=client,
        )
        report = runner.run()
        self.assertEqual(report["exhausted_agents"], ["codex"])
        by_id = {i["id"]: i for i in report["items"]}
        self.assertEqual(by_id["t1"]["failure_category"], "quota_exhausted")
        self.assertEqual(by_id["t2"]["status"], "skipped")
        self.assertIn("quota exhausted", by_id["t2"]["skip_reason"])
        self.assertEqual(by_id["t3"]["status"], "succeeded")

    def test_budget_max_tasks_and_until_deadline(self) -> None:
        client = FakeClient()
        t0 = datetime(2026, 12, 21, 23, 0, 0)
        clock_calls = [0]

        def fake_now() -> datetime:
            clock_calls[0] += 1
            # Jump past --until after initial start_dt capture
            return t0 if clock_calls[0] == 1 else t0 + timedelta(minutes=10)

        runner_until = overnight.OvernightRunner(
            queue_items=[_make_item("t1", mode="read_only", kind="inspect")],
            repo_root=self.repo,
            output_dir=self.out,
            date_str="2026-12-21",
            dry_run=False,
            until="23:05",
            client=client,
            now_fn=fake_now,
        )
        rep_until = runner_until.run()
        self.assertEqual(rep_until["stopped_reason"], "budget_until")
        self.assertEqual(rep_until["items"][0]["status"], "skipped")

        # Test max_tasks=1 with in-flight task
        client2 = FakeClient()
        tid1 = f"{1:032x}"
        client2.next_task_results["overnight:2026-12-21:a1"] = {"state": "running"}

        # First get_task returns running, second returns succeeded
        orig_call = client2.call
        get_count = [0]

        def wrapped_call(tool: str, arguments: dict | None = None) -> dict:
            res = orig_call(tool, arguments)
            if tool == "get_task" and arguments and arguments.get("task_id") == tid1:
                get_count[0] += 1
                if get_count[0] >= 2:
                    client2.tasks[tid1]["state"] = "succeeded"
                    res["state"] = "succeeded"
            return res

        client2.call = wrapped_call  # type: ignore[method-assign]
        runner_max = overnight.OvernightRunner(
            queue_items=[
                _make_item("a1", mode="read_only", kind="inspect"),
                _make_item("a2", mode="read_only", kind="inspect"),
            ],
            repo_root=self.repo,
            output_dir=self.root / "out2",
            date_str="2026-12-21",
            dry_run=False,
            max_tasks=1,
            poll_interval=0.0,
            sleep_fn=lambda _: None,
            client=client2,
        )
        rep_max = runner_max.run()
        self.assertEqual(rep_max["stopped_reason"], "budget_max_tasks")
        self.assertEqual(rep_max["items"][0]["status"], "succeeded")
        self.assertEqual(rep_max["items"][1]["status"], "skipped")


if __name__ == "__main__":
    unittest.main()
