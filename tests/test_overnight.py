from __future__ import annotations

import contextlib
import inspect
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import overnight

from agent_hub import mcp_server
from agent_hub.activity import normalize_activity
from agent_hub.models import HubError
from agent_hub.store import Store
from agent_hub.work_items import WorkItems


def _make_item(
    item_id: str = "t1",
    *,
    kind: str = "docs",
    agent: str = "antigravity_hydrogen",
    mode: str | None = None,
    base_ref: str | None = "stage/r7",
    allowed_paths: list[str] | None = None,
    prompt: str = "Update docs/overnight.md safely.",
    timeout_seconds: int = 300,
) -> dict:
    if mode is None:
        mode = "read_only" if kind in ("review_readonly", "inspect") else "edit_worktree"
    item: dict = {
        "id": item_id,
        "kind": kind,
        "agent": agent,
        "prompt": prompt,
        "mode": mode,
        "allowed_paths": ["docs/overnight.md"] if allowed_paths is None else allowed_paths,
        "timeout_seconds": timeout_seconds,
    }
    if base_ref is not None:
        item["base_ref"] = base_ref
    return item


class FakeClient:
    """Fake Hub client mirroring real Hub API contracts."""

    def __init__(self, *, epoch: int = 7, controller_id: str = "overnight") -> None:
        self.epoch = epoch
        self.lease_controller_id: str | None = None
        self.lease_epoch: int | None = None
        self.initial_controller_id = controller_id
        self.work_item_id = "wi" + "0" * 30
        self.wi_seq = 0
        self.wi_requests: dict[str, tuple[dict, dict]] = {}
        self.calls: list[tuple[str, dict]] = []
        self.tasks: dict[str, dict] = {}
        self.results: dict[str, dict] = {}
        self.req_to_task: dict[str, str] = {}
        self.req_to_params: dict[str, dict] = {}
        self.seq = 0
        self.stale_on_tool: str | None = None
        self.stale_after_calls: int | None = None
        self.next_task_results: dict[str, dict] = {}
        self.cancel_stays_cancelling_polls: dict[str, int] = {}

    def _check_lease(self, args: dict) -> None:
        if self.lease_controller_id is None:
            return
        cid = args.get("controller_id")
        cepoch = args.get("controller_epoch")
        if cid != self.lease_controller_id or cepoch != self.lease_epoch:
            raise HubError("CONTROLLER_STALE", "lease taken over")

    def call(self, tool: str, arguments: dict | None = None) -> dict:
        args = dict(arguments or {})
        self.calls.append((tool, args))

        if self.stale_on_tool == tool:
            if self.stale_after_calls is None or self.stale_after_calls <= 0:
                raise HubError("CONTROLLER_STALE", "lease taken over")
            self.stale_after_calls -= 1

        if tool == "create_work_item":
            req_id = args["request_id"]
            wi_sig = {"title": args.get("title", "工作项"), "acceptance": args.get("acceptance")}
            if req_id in self.wi_requests:
                prev_sig, prev_resp = self.wi_requests[req_id]
                if prev_sig != wi_sig:
                    raise HubError("REQUEST_CONFLICT", "request_id 已用于不同工作项内容")
                return dict(prev_resp)
            wid = self.work_item_id if self.wi_seq == 0 else f"wi{self.wi_seq:030x}"
            self.wi_seq += 1
            resp = {
                "work_item_id": wid,
                "title": wi_sig["title"],
                "created": 1700000000.0,
                "updated": 1700000000.0,
                "acceptance": wi_sig["acceptance"],
            }
            self.wi_requests[req_id] = (wi_sig, resp)
            return dict(resp)
        if tool == "claim_controller":
            self.lease_controller_id = args["controller_id"]
            self.lease_epoch = self.epoch
            return {
                "root_task_id": args["task_id"],
                "work_item_id": args["task_id"],
                "controller_id": self.lease_controller_id,
                "controller_epoch": self.lease_epoch,
            }
        if tool == "get_work_item":
            tid = args["task_id"]
            if tid not in self.tasks:
                raise HubError("TASK_NOT_FOUND", "任务不存在")
            controller = (
                {"controller_id": self.lease_controller_id, "epoch": self.lease_epoch}
                if self.lease_controller_id is not None
                else None
            )
            return {
                "controller": controller,
                "root_task_id": tid,
                "current_task_id": tid,
                "work_status": self.tasks[tid]["state"],
                "attempts": [],
                "pending_actions": [],
            }
        if tool == "submit_task":
            if "base_ref" in args and args["base_ref"] is not None and args.get("mode") != "edit_worktree":
                raise HubError("INVALID_ARGUMENT", "base_ref 仅适用于 edit_worktree 模式")
            req_id = args["request_id"]
            submit_sig = {
                k: args.get(k)
                for k in (
                    "work_item_id",
                    "agent",
                    "prompt",
                    "cwd",
                    "mode",
                    "timeout_seconds",
                    "base_ref",
                    "controller",
                )
            }
            if req_id in self.req_to_task:
                if req_id in self.req_to_params and self.req_to_params[req_id] != submit_sig:
                    raise HubError("REQUEST_CONFLICT", "request_id 已用于不同任务参数")
                tid = self.req_to_task[req_id]
                return dict(self.tasks[tid])
            self._check_lease(args)
            self.seq += 1
            tid = f"{self.seq:032x}"
            self.req_to_task[req_id] = tid
            self.req_to_params[req_id] = submit_sig
            preset = self.next_task_results.get(req_id, {})
            nested_result: dict = {}
            if "result" in preset and isinstance(preset["result"], dict):
                nested_result = dict(preset["result"])
            else:
                if preset.get("error"):
                    nested_result["error"] = preset["error"]
                if "answer" in preset:
                    nested_result["answer"] = preset["answer"]
            task = {
                "id": tid,
                "work_item_id": args.get("work_item_id"),
                "state": preset.get("state", "succeeded"),
                "result": nested_result,
                "contract_version": "1.0",
            }
            self.tasks[tid] = task
            if "get_result" in preset:
                self.results[tid] = dict(preset["get_result"])
            else:
                errors = []
                if nested_result.get("error"):
                    errors.append({"code": "TASK_FAILED", "message": nested_result["error"]})
                self.results[tid] = {
                    "ready": task["state"] in overnight.TERMINAL,
                    "state": task["state"],
                    "error": nested_result.get("error"),
                    "answer": nested_result.get("answer", "ok"),
                    "errors": errors,
                    "contract_version": "1.0",
                }
            return dict(task)
        if tool == "get_task":
            tid = args["task_id"]
            if tid not in self.tasks:
                raise HubError("TASK_NOT_FOUND", "任务不存在")
            task = self.tasks[tid]
            if task["state"] == "cancelling" and tid in self.cancel_stays_cancelling_polls:
                remaining = self.cancel_stays_cancelling_polls[tid]
                if remaining <= 0:
                    task["state"] = "cancelled"
                else:
                    self.cancel_stays_cancelling_polls[tid] = remaining - 1
            return dict(task)
        if tool == "get_result":
            tid = args["task_id"]
            task = self.tasks[tid]
            if tid in self.results:
                res = dict(self.results[tid])
                res["state"] = task["state"]
                res["ready"] = task["state"] in overnight.TERMINAL
                return res
            nested = task.get("result") or {}
            errors = [{"code": "TASK_FAILED", "message": nested["error"]}] if nested.get("error") else []
            return {
                "ready": task["state"] in overnight.TERMINAL,
                "state": task["state"],
                "error": nested.get("error"),
                "answer": nested.get("answer", ""),
                "errors": errors,
                "contract_version": "1.0",
            }
        if tool == "record_activity":
            tid = args.get("task_id")
            if tid not in self.tasks:
                raise HubError("TASK_NOT_FOUND", "任务不存在")
            self._check_lease(args)
            normalize_activity(args.get("activity"), "", force_provenance="controller_reported")
            return {"ok": True}
        if tool == "cancel_task":
            self._check_lease(args)
            tid = args["task_id"]
            if tid in self.cancel_stays_cancelling_polls:
                self.tasks[tid]["state"] = "cancelling"
            else:
                self.tasks[tid]["state"] = "cancelled"
            return {
                "contract_version": "1.0",
                "task_id": tid,
                "state": self.tasks[tid]["state"],
                "remote_cancelled": False,
                "cancel_scope": "local_process_tree",
            }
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

    def test_kind_mode_binding_and_readonly_base_ref(self) -> None:
        # Read-only kinds must reject edit_worktree (prevents codex from bypassing via review_readonly)
        for kind, agent in (("review_readonly", "codex"), ("review_readonly", "codex_sol"), ("inspect", "codex")):
            ok, reason = overnight.validate_item(_make_item(kind=kind, agent=agent, mode="edit_worktree"))
            self.assertFalse(ok)
            self.assertIn("mode", reason)
        # Coding kinds must reject read_only
        for kind in ("docs", "tests", "lint_fix"):
            ok, reason = overnight.validate_item(_make_item(kind=kind, agent="antigravity_hydrogen", mode="read_only"))
            self.assertFalse(ok)
            self.assertIn("mode", reason)
        # Read-only items may omit base_ref
        ok, reason = overnight.validate_item(
            _make_item(kind="review_readonly", agent="codex_sol", mode="read_only", base_ref=None)
        )
        self.assertTrue(ok, reason)

    def test_core_path_normalization_and_bypass_rejection(self) -> None:
        bypass_cases = [
            ("src/./agent_hub/store.py", "core module"),
            ("SRC/Agent_Hub/Store.PY", "core module"),
            ("src/agent_hub/seatbelt.py", "core module"),
            ("src/agent_hub/SEATBELT.PY", "core module"),
            ("src/agent_hub/workspace_integrity.py", "core module"),
            ("src/agent_hub/quarantine.py", "core module"),
            ("src/agent_hub/store.py/.", "core module"),
            ("docs/../src/agent_hub/store.py", "invalid allowed_path"),
            ("docs/../docs/overnight.md", "invalid allowed_path"),
        ]
        for bad_path, expected_substr in bypass_cases:
            ok, reason = overnight.validate_item(_make_item(allowed_paths=[bad_path]))
            self.assertFalse(ok, f"Expected rejection for {bad_path!r}")
            self.assertIn(expected_substr, reason)

    def test_mcp_and_real_hub_interface_contract(self) -> None:
        # Verify tool parameter names used by overnight.py match mcp_server signatures
        expected_params = {
            "create_work_item": {"request_id", "title"},
            "claim_controller": {"request_id", "task_id", "controller_id"},
            "submit_task": {
                "request_id",
                "work_item_id",
                "agent",
                "prompt",
                "cwd",
                "mode",
                "timeout_seconds",
                "base_ref",
                "controller",
                "controller_id",
                "controller_epoch",
            },
            "get_task": {"task_id"},
            "get_result": {"task_id"},
            "get_work_item": {"task_id", "include_events"},
            "cancel_task": {"task_id", "reason", "controller_id", "controller_epoch"},
            "record_activity": {
                "request_id",
                "task_id",
                "event_id",
                "activity",
                "controller_id",
                "controller_epoch",
            },
        }
        for tool_name, required_args in expected_params.items():
            fn = getattr(mcp_server, tool_name)
            sig = inspect.signature(fn)
            missing = required_args - set(sig.parameters)
            self.assertEqual(missing, set(), f"Tool {tool_name} missing params: {missing}")

        # Verify real WorkItems.create returns work_item_id (not id)
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "hub.db")
            wi = WorkItems(store).create("contract-req-1", title="Contract Test")
            self.assertIn("work_item_id", wi)
            self.assertNotIn("id", wi)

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

        def fake_candidate(repo_root, task_id, base_ref, allowed_paths, checkout_dir, hub_data, **kwargs):
            candidate_calls.append((task_id, base_ref, allowed_paths, checkout_dir, kwargs))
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
        self.assertEqual(report["work_item_id"], client.work_item_id)
        self.assertEqual(report["items"][0]["candidate_result"], "passed")
        self.assertEqual(len(candidate_calls), 1)
        self.assertTrue(str(candidate_calls[0][3]).startswith(str(self.out / "checkouts")))

        write_tools = {"submit_task", "record_activity", "cancel_task"}
        write_calls = [(t, a) for t, a in client.calls if t in write_tools]
        self.assertGreaterEqual(len(write_calls), 2)
        for tool, args in write_calls:
            self.assertEqual(args.get("controller_id"), "overnight", tool)
            self.assertEqual(args.get("controller_epoch"), 12, tool)

    def test_readonly_submit_omits_base_ref(self) -> None:
        client = FakeClient()
        items = [
            _make_item("ro-1", kind="review_readonly", agent="codex_sol", mode="read_only", base_ref=None),
            _make_item("ro-2", kind="inspect", agent="codex", mode="read_only", base_ref="stage/r7"),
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
        self.assertEqual(report["stopped_reason"], "completed")
        submits = [args for tool, args in client.calls if tool == "submit_task"]
        self.assertEqual(len(submits), 2)
        for args in submits:
            self.assertNotIn("base_ref", args)

    def test_idempotent_restart_reconciles_terminal_without_redispatch(self) -> None:
        client = FakeClient(epoch=7)
        client.lease_controller_id = "overnight"
        client.lease_epoch = 7
        tid = "a" * 32
        client.tasks[tid] = {
            "id": tid,
            "work_item_id": client.work_item_id,
            "state": "succeeded",
            "result": {"answer": "done"},
        }
        self.out.mkdir(parents=True)
        (self.out / "state.json").write_text(
            json.dumps(
                {
                    "date": "2026-12-21",
                    "work_item_id": client.work_item_id,
                    "controller_epoch": 7,
                    "tasks": {"doc-1": {"request_id": "overnight:2026-12-21:doc-1", "task_id": tid}},
                }
            ),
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
        self.assertEqual([t for t, _ in client.calls if t == "submit_task"], [])
        self.assertEqual([t for t, _ in client.calls if t == "claim_controller"], [])
        self.assertEqual([t for t, _ in client.calls if t == "create_work_item"], [])

    def test_restart_stops_without_reclaiming_when_online_controller_took_over(self) -> None:
        client = FakeClient(epoch=9)
        # Online controller took over lease (epoch bumped to 9, different controller_id)
        client.lease_controller_id = "mini-03"
        client.lease_epoch = 9
        tid = "b" * 32
        client.tasks[tid] = {
            "id": tid,
            "work_item_id": client.work_item_id,
            "state": "succeeded",
            "result": {"answer": "done"},
        }
        self.out.mkdir(parents=True)
        (self.out / "state.json").write_text(
            json.dumps(
                {
                    "date": "2026-12-21",
                    "work_item_id": client.work_item_id,
                    "controller_epoch": 7,
                    "tasks": {"doc-1": {"request_id": "overnight:2026-12-21:doc-1", "task_id": tid}},
                }
            ),
            encoding="utf-8",
        )

        runner = overnight.OvernightRunner(
            queue_items=[
                _make_item("doc-1", mode="read_only", kind="inspect"),
                _make_item("doc-2", mode="read_only", kind="inspect"),
            ],
            repo_root=self.repo,
            output_dir=self.out,
            date_str="2026-12-21",
            dry_run=False,
            client=client,
        )
        report = runner.run()
        self.assertEqual(report["stopped_reason"], "controller_stale")
        self.assertEqual([t for t, _ in client.calls if t == "claim_controller"], [])
        self.assertEqual([t for t, _ in client.calls if t == "submit_task"], [])
        md_text = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("已被在线主控接管", md_text)

    def test_state_date_binding_atomic_write_and_reconcile_before_budget(self) -> None:
        # 1. Stale date state.json is ignored
        client_date = FakeClient()
        self.out.mkdir(parents=True)
        (self.out / "state.json").write_text(
            json.dumps(
                {
                    "date": "2026-12-20",
                    "work_item_id": "wi-old",
                    "controller_epoch": 3,
                    "tasks": {"t1": {"request_id": "overnight:2026-12-20:t1", "task_id": "c" * 32}},
                }
            ),
            encoding="utf-8",
        )
        with mock.patch("os.replace", wraps=overnight.os.replace) as mock_replace:
            runner_date = overnight.OvernightRunner(
                queue_items=[_make_item("t1", mode="read_only", kind="inspect")],
                repo_root=self.repo,
                output_dir=self.out,
                date_str="2026-12-21",
                dry_run=False,
                client=client_date,
            )
            rep_date = runner_date.run()
        self.assertEqual(rep_date["work_item_id"], client_date.work_item_id)
        self.assertGreaterEqual(mock_replace.call_count, 1)
        saved = json.loads((self.out / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["date"], "2026-12-21")

        # 2. Existing in-flight task is reconciled & cancelled even if --until already passed
        out2 = self.root / "out_reconcile"
        out2.mkdir(parents=True)
        client_rec = FakeClient(epoch=7)
        client_rec.lease_controller_id = "overnight"
        client_rec.lease_epoch = 7
        tid_run = "d" * 32
        client_rec.tasks[tid_run] = {
            "id": tid_run,
            "work_item_id": client_rec.work_item_id,
            "state": "running",
            "result": {},
        }
        (out2 / "state.json").write_text(
            json.dumps(
                {
                    "date": "2026-12-21",
                    "work_item_id": client_rec.work_item_id,
                    "controller_epoch": 7,
                    "tasks": {"t1": {"request_id": "overnight:2026-12-21:t1", "task_id": tid_run}},
                }
            ),
            encoding="utf-8",
        )
        t0 = datetime(2026, 12, 21, 23, 0, 0)
        clock_calls = [0]

        def past_deadline_now() -> datetime:
            clock_calls[0] += 1
            return t0 if clock_calls[0] == 1 else t0 + timedelta(minutes=10)

        runner_rec = overnight.OvernightRunner(
            queue_items=[
                _make_item("t1", mode="read_only", kind="inspect"),
                _make_item("t2", mode="read_only", kind="inspect"),
            ],
            repo_root=self.repo,
            output_dir=out2,
            date_str="2026-12-21",
            dry_run=False,
            until="23:05",
            poll_interval=0.0,
            sleep_fn=lambda _: None,
            now_fn=past_deadline_now,
            client=client_rec,
        )
        rep_rec = runner_rec.run()
        by_id = {i["id"]: i for i in rep_rec["items"]}
        self.assertEqual(by_id["t1"]["status"], "cancelled")
        self.assertEqual(by_id["t2"]["status"], "skipped")
        self.assertEqual([t for t, _ in client_rec.calls if t == "cancel_task"], ["cancel_task"])

    def test_immediately_terminal_task_counts_toward_max_tasks(self) -> None:
        client = FakeClient()
        runner = overnight.OvernightRunner(
            queue_items=[
                _make_item("a1", mode="read_only", kind="inspect"),
                _make_item("a2", mode="read_only", kind="inspect"),
            ],
            repo_root=self.repo,
            output_dir=self.out,
            date_str="2026-12-21",
            dry_run=False,
            max_tasks=1,
            client=client,
        )
        report = runner.run()
        self.assertEqual(report["stopped_reason"], "budget_max_tasks")
        self.assertEqual(report["items"][0]["status"], "succeeded")
        self.assertEqual(report["items"][1]["status"], "skipped")
        submits = [t for t, _ in client.calls if t == "submit_task"]
        self.assertEqual(len(submits), 1)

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

    def test_nested_result_error_triggers_quota_circuit_breaker(self) -> None:
        # 1. Nested task["result"]["error"] (real Hub get_task shape)
        client = FakeClient()
        client.next_task_results["overnight:2026-12-21:t1"] = {
            "state": "failed",
            "result": {"error": "HTTP 429: usage limit reached"},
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

        # 2. Error only present in get_result().errors[]
        client2 = FakeClient()
        client2.next_task_results["overnight:2026-12-21:q1"] = {
            "state": "failed",
            "result": {},
            "get_result": {
                "ready": True,
                "state": "failed",
                "errors": [{"code": "TASK_FAILED", "message": "API quota exceeded"}],
            },
        }
        runner2 = overnight.OvernightRunner(
            queue_items=[
                _make_item("q1", agent="codex", mode="read_only", kind="inspect"),
                _make_item("q2", agent="codex", mode="read_only", kind="inspect"),
            ],
            repo_root=self.repo,
            output_dir=self.root / "out_quota2",
            date_str="2026-12-21",
            dry_run=False,
            client=client2,
        )
        rep2 = runner2.run()
        self.assertEqual(rep2["exhausted_agents"], ["codex"])
        self.assertEqual(rep2["items"][0]["failure_category"], "quota_exhausted")
        self.assertEqual(rep2["items"][1]["status"], "skipped")

    def test_cancel_task_cancelling_tracks_until_terminal_or_marks_pending(self) -> None:
        # Sub-case A: cancel_task returns cancelling, then transitions to cancelled on poll
        client_a = FakeClient()
        tid_a = f"{1:032x}"
        client_a.next_task_results["overnight:2026-12-21:c1"] = {"state": "running"}
        client_a.cancel_stays_cancelling_polls[tid_a] = 1

        t0 = datetime(2026, 12, 21, 23, 0, 0)
        calls_a = [0]

        def now_a() -> datetime:
            calls_a[0] += 1
            return t0 if calls_a[0] <= 2 else t0 + timedelta(minutes=10)

        runner_a = overnight.OvernightRunner(
            queue_items=[_make_item("c1", mode="read_only", kind="inspect")],
            repo_root=self.repo,
            output_dir=self.out,
            date_str="2026-12-21",
            dry_run=False,
            until="23:05",
            poll_interval=0.0,
            sleep_fn=lambda _: None,
            now_fn=now_a,
            client=client_a,
        )
        rep_a = runner_a.run()
        self.assertEqual(rep_a["items"][0]["status"], "cancelled")
        self.assertEqual(rep_a["items"][0]["failure_category"], "cancelled")
        self.assertEqual([t for t, _ in client_a.calls if t == "cancel_task"], ["cancel_task"])

        # Sub-case B: stays cancelling past grace window -> clearly marked in morning report
        client_b = FakeClient()
        tid_b = f"{1:032x}"
        client_b.next_task_results["overnight:2026-12-21:c2"] = {"state": "running"}
        client_b.cancel_stays_cancelling_polls[tid_b] = 999
        calls_b = [0]

        def now_b() -> datetime:
            calls_b[0] += 1
            return t0 if calls_b[0] <= 2 else t0 + timedelta(minutes=10)

        runner_b = overnight.OvernightRunner(
            queue_items=[_make_item("c2", mode="read_only", kind="inspect")],
            repo_root=self.repo,
            output_dir=self.root / "out_cancel_pending",
            date_str="2026-12-21",
            dry_run=False,
            until="23:05",
            poll_interval=0.0,
            cancel_grace_seconds=0.0,
            sleep_fn=lambda _: None,
            now_fn=now_b,
            client=client_b,
        )
        rep_b = runner_b.run()
        self.assertEqual(rep_b["items"][0]["status"], "cancelling")
        self.assertEqual(rep_b["items"][0]["failure_category"], "cancel_pending")
        md_b = (self.root / "out_cancel_pending" / "report.md").read_text(encoding="utf-8")
        self.assertIn("cancelling", md_b)
        self.assertIn("cancel_pending", md_b)

    def test_run_batch_candidate_timeout(self) -> None:
        with (
            mock.patch.object(overnight, "_resolve_sha_in_repo", return_value="a" * 40),
            mock.patch(
                "subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["batch.py"], timeout=15),
            ) as mock_run,
        ):
            ok, sha, detail = overnight.run_batch_candidate(
                self.repo,
                "a" * 32,
                "stage/r7",
                ["docs/overnight.md"],
                self.out / "checkouts" / "t1",
                timeout_seconds=15,
            )
        self.assertFalse(ok)
        self.assertIsNone(sha)
        self.assertIn("timed out", detail)
        self.assertEqual(mock_run.call_args.kwargs.get("timeout"), 15)

    def test_fake_client_enforces_task_not_found_and_request_conflict(self) -> None:
        client = FakeClient(epoch=5)
        client.lease_controller_id = "overnight"
        client.lease_epoch = 5
        # record_activity against nonexistent task_id (including work_item_id) must raise TASK_NOT_FOUND
        with self.assertRaises(HubError) as ctx_act:
            client.call(
                "record_activity",
                {
                    "request_id": "act-1",
                    "task_id": client.work_item_id,
                    "event_id": "evt-1",
                    "activity": {"kind": "system", "title": "probe"},
                    "controller_id": "overnight",
                    "controller_epoch": 5,
                },
            )
        self.assertEqual(ctx_act.exception.code, "TASK_NOT_FOUND")

        base_submit = {
            "request_id": "overnight:2026-12-21:t1",
            "work_item_id": client.work_item_id,
            "agent": "codex",
            "prompt": "inspect",
            "cwd": str(self.repo),
            "mode": "read_only",
            "timeout_seconds": 60,
            "controller": "overnight",
            "controller_id": "overnight",
            "controller_epoch": 5,
        }
        first = client.call("submit_task", base_submit)
        # Replaying identical params returns the same task
        replay = client.call("submit_task", dict(base_submit))
        self.assertEqual(replay["id"], first["id"])
        # Reusing request_id with different params (e.g. different work_item_id) raises REQUEST_CONFLICT
        conflict_submit = dict(base_submit, work_item_id="wi" + "1" * 30)
        with self.assertRaises(HubError) as ctx_sub:
            client.call("submit_task", conflict_submit)
        self.assertEqual(ctx_sub.exception.code, "REQUEST_CONFLICT")

    def test_restart_probes_real_task_and_rejects_mismatched_work_item_id(self) -> None:
        # Case A: recorded task belongs to a DIFFERENT work item -> stop before record_activity
        client = FakeClient(epoch=7)
        client.lease_controller_id = "overnight"
        client.lease_epoch = 7
        tid = "f" * 32
        client.tasks[tid] = {
            "id": tid,
            "work_item_id": "wi" + "9" * 30,
            "state": "succeeded",
            "result": {"answer": "done"},
        }
        self.out.mkdir(parents=True)
        (self.out / "state.json").write_text(
            json.dumps(
                {
                    "date": "2026-12-21",
                    "work_item_id": client.work_item_id,
                    "controller_epoch": 7,
                    "tasks": {"doc-1": {"request_id": "overnight:2026-12-21:doc-1", "task_id": tid}},
                }
            ),
            encoding="utf-8",
        )
        runner = overnight.OvernightRunner(
            queue_items=[
                _make_item("doc-1", mode="read_only", kind="inspect"),
                _make_item("doc-2", mode="read_only", kind="inspect"),
            ],
            repo_root=self.repo,
            output_dir=self.out,
            date_str="2026-12-21",
            dry_run=False,
            client=client,
        )
        report = runner.run()
        self.assertEqual(report["stopped_reason"], "work_item_mismatch")
        self.assertEqual([t for t, _ in client.calls if t == "submit_task"], [])
        self.assertEqual([t for t, _ in client.calls if t == "record_activity"], [])
        md_text = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("已被在线主控接管/租约无效", md_text)

        # Case B: recorded task matches work_item_id -> probes that real task; error stops with stale note
        out_b = self.root / "out_probe_real"
        out_b.mkdir(parents=True)
        client_b = FakeClient(epoch=7)
        client_b.lease_controller_id = "overnight"
        client_b.lease_epoch = 7
        tid_b = "e" * 32
        client_b.tasks[tid_b] = {
            "id": tid_b,
            "work_item_id": client_b.work_item_id,
            "state": "succeeded",
            "result": {"answer": "done"},
        }
        orig_call_b = client_b.call

        def fail_probe_b(tool: str, arguments: dict | None = None) -> dict:
            if tool == "record_activity":
                client_b.calls.append((tool, dict(arguments or {})))
                raise HubError("INTERNAL_ERROR", "probe failed")
            return orig_call_b(tool, arguments)

        client_b.call = fail_probe_b  # type: ignore[method-assign]
        (out_b / "state.json").write_text(
            json.dumps(
                {
                    "date": "2026-12-21",
                    "work_item_id": client_b.work_item_id,
                    "controller_epoch": 7,
                    "tasks": {"doc-1": {"request_id": "overnight:2026-12-21:doc-1", "task_id": tid_b}},
                }
            ),
            encoding="utf-8",
        )
        runner_b = overnight.OvernightRunner(
            queue_items=[_make_item("doc-1", mode="read_only", kind="inspect")],
            repo_root=self.repo,
            output_dir=out_b,
            date_str="2026-12-21",
            dry_run=False,
            client=client_b,
        )
        rep_b = runner_b.run()
        self.assertEqual(rep_b["stopped_reason"], "controller_stale")
        self.assertEqual([t for t, _ in client_b.calls if t == "submit_task"], [])
        act_calls_b = [args for tool, args in client_b.calls if tool == "record_activity"]
        self.assertEqual(len(act_calls_b), 1)
        self.assertEqual(act_calls_b[0]["task_id"], tid_b)
        self.assertEqual(act_calls_b[0]["activity"], {"kind": "system", "title": "overnight 恢复核验"})
        md_b = (out_b / "report.md").read_text(encoding="utf-8")
        self.assertIn("已被在线主控接管/租约无效", md_b)

    def test_restart_without_saved_tasks_creates_new_work_item_and_handles_request_conflict(self) -> None:
        # Case A: saved work_item_id with no dispatched tasks -> creates NEW work item and claims new lease
        client_a = FakeClient(epoch=9)
        old_wid = "wi" + "a" * 30
        self.out.mkdir(parents=True)
        (self.out / "state.json").write_text(
            json.dumps(
                {
                    "date": "2026-12-21",
                    "work_item_id": old_wid,
                    "controller_epoch": 7,
                    "tasks": {},
                }
            ),
            encoding="utf-8",
        )
        runner_a = overnight.OvernightRunner(
            queue_items=[_make_item("doc-1", mode="read_only", kind="inspect")],
            repo_root=self.repo,
            output_dir=self.out,
            date_str="2026-12-21",
            dry_run=False,
            client=client_a,
        )
        rep_a = runner_a.run()
        self.assertEqual(rep_a["stopped_reason"], "completed")
        self.assertNotEqual(rep_a["work_item_id"], old_wid)
        self.assertEqual([t for t, _ in client_a.calls if t == "create_work_item"], ["create_work_item"])
        self.assertEqual([t for t, _ in client_a.calls if t == "claim_controller"], ["claim_controller"])
        self.assertEqual([t for t, _ in client_a.calls if t == "record_activity"], [])

        # Case B: prior run crashed after submitting doc-1 to old_wid before saving state.json ->
        # new work item submit_task hits REQUEST_CONFLICT -> stops with needs_manual, no retry.
        out_b = self.root / "out_conflict"
        out_b.mkdir(parents=True)
        client_b = FakeClient(epoch=10)
        old_wid_b = "wi" + "b" * 30
        # Seed Hub with a prior submission of doc-1 under old_wid_b
        client_b.lease_controller_id = "overnight"
        client_b.lease_epoch = 7
        client_b.call(
            "submit_task",
            {
                "request_id": "overnight:2026-12-21:doc-1",
                "work_item_id": old_wid_b,
                "agent": "antigravity_hydrogen",
                "prompt": "Update docs/overnight.md safely.",
                "cwd": str(self.repo),
                "mode": "read_only",
                "timeout_seconds": 300,
                "controller": "overnight",
                "controller_id": "overnight",
                "controller_epoch": 7,
            },
        )
        client_b.calls.clear()
        (out_b / "state.json").write_text(
            json.dumps(
                {
                    "date": "2026-12-21",
                    "work_item_id": old_wid_b,
                    "controller_epoch": 7,
                    "tasks": {},
                }
            ),
            encoding="utf-8",
        )
        runner_b = overnight.OvernightRunner(
            queue_items=[
                _make_item("doc-1", mode="read_only", kind="inspect"),
                _make_item("doc-2", mode="read_only", kind="inspect"),
            ],
            repo_root=self.repo,
            output_dir=out_b,
            date_str="2026-12-21",
            dry_run=False,
            client=client_b,
        )
        rep_b = runner_b.run()
        self.assertEqual(rep_b["stopped_reason"], "needs_manual")
        self.assertNotEqual(rep_b["work_item_id"], old_wid_b)
        submits_b = [args for tool, args in client_b.calls if tool == "submit_task"]
        self.assertEqual(len(submits_b), 1)
        by_id_b = {i["id"]: i for i in rep_b["items"]}
        self.assertEqual(by_id_b["doc-1"]["status"], "needs_manual")
        self.assertEqual(by_id_b["doc-1"]["failure_category"], "needs_manual")
        self.assertEqual(by_id_b["doc-2"]["status"], "skipped")
        md_b = (out_b / "report.md").read_text(encoding="utf-8")
        self.assertIn("needs_manual", md_b)

    def test_cancelling_task_keeps_concurrency_slot_and_stops_dispatch_after_grace(self) -> None:
        client = FakeClient()
        tid_1 = f"{1:032x}"
        client.next_task_results["overnight:2026-12-21:c1"] = {"state": "running"}
        client.cancel_stays_cancelling_polls[tid_1] = 999

        mono = [100.0]

        def fake_monotonic() -> float:
            val = mono[0]
            mono[0] += 5.0
            return val

        with mock.patch.object(overnight.time, "monotonic", side_effect=fake_monotonic):
            runner = overnight.OvernightRunner(
                queue_items=[
                    _make_item("c1", mode="read_only", kind="inspect", timeout_seconds=1),
                    _make_item("c2", mode="read_only", kind="inspect", timeout_seconds=300),
                ],
                repo_root=self.repo,
                output_dir=self.out,
                date_str="2026-12-21",
                dry_run=False,
                max_parallel=1,
                poll_interval=0.0,
                cancel_grace_seconds=10.0,
                sleep_fn=lambda _: None,
                client=client,
            )
            report = runner.run()

        submits = [args["request_id"] for tool, args in client.calls if tool == "submit_task"]
        self.assertEqual(submits, ["overnight:2026-12-21:c1"])
        by_id = {i["id"]: i for i in report["items"]}
        self.assertEqual(by_id["c1"]["status"], "cancelling")
        self.assertEqual(by_id["c1"]["failure_category"], "cancel_pending")
        self.assertEqual(by_id["c2"]["status"], "skipped")
        self.assertEqual(report["stopped_reason"], "cancel_pending")

    def test_candidate_always_uses_unique_checkout_dir_and_lists_old_dirs(self) -> None:
        client = FakeClient()
        old_match = self.out / "checkouts" / "doc-1-deadbeef"
        other_bare = self.out / "checkouts" / "doc-1"
        other_prefix = self.out / "checkouts" / "doc-10-deadbeef"
        other_nested = self.out / "checkouts" / "doc-1-sub-deadbeef"
        for d in (old_match, other_bare, other_prefix, other_nested):
            d.mkdir(parents=True)
        seen_dirs: list[Path] = []

        def fake_candidate(repo_root, task_id, base_ref, allowed_paths, checkout_dir, hub_data, **kwargs):
            seen_dirs.append(checkout_dir)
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
        self.assertEqual(len(seen_dirs), 1)
        new_dir = seen_dirs[0]
        self.assertNotEqual(new_dir, old_match)
        self.assertTrue(new_dir.name.startswith("doc-1-"))
        self.assertTrue(old_match.exists())
        item_rep = report["items"][0]
        self.assertEqual(item_rep["candidate_result"], "passed")
        self.assertEqual(item_rep.get("previous_checkouts", []), [str(old_match)])
        md_text = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("doc-1-deadbeef", md_text)
        self.assertNotIn("doc-10-deadbeef", md_text)
        self.assertNotIn("doc-1-sub-deadbeef", md_text)

    def test_candidate_timeout_respects_deadline_and_skips_when_expired(self) -> None:
        # Case A: 4s left before --until -> timeout_seconds <= 4.0 (not 10.0 or 300.0)
        client_a = FakeClient()
        seen_timeouts: list[float] = []

        def fake_candidate_a(repo_root, task_id, base_ref, allowed_paths, checkout_dir, hub_data, **kwargs):
            seen_timeouts.append(kwargs["timeout_seconds"])
            return True, "deadbeef" * 5, "ok"

        t0 = datetime(2026, 12, 21, 23, 0, 0)
        # Start at 23:00:00 with until=23:01, then when candidate runs it's 23:00:56 (4s remaining)
        now_calls_a = [0]

        def now_a() -> datetime:
            now_calls_a[0] += 1
            return t0 if now_calls_a[0] <= 2 else t0 + timedelta(seconds=56)

        runner_a = overnight.OvernightRunner(
            queue_items=[_make_item("doc-1")],
            repo_root=self.repo,
            output_dir=self.out,
            date_str="2026-12-21",
            dry_run=False,
            until="23:01",
            now_fn=now_a,
            client=client_a,
            candidate_fn=fake_candidate_a,
        )
        rep_a = runner_a.run()
        self.assertEqual(rep_a["items"][0]["candidate_result"], "passed")
        self.assertEqual(len(seen_timeouts), 1)
        self.assertAlmostEqual(seen_timeouts[0], 4.0, places=3)

        # Case B: deadline already expired (rem <= 0) -> candidate not run, marked skipped_deadline
        client_b = FakeClient()
        cand_called_b = [0]

        def fake_candidate_b(*args, **kwargs):
            cand_called_b[0] += 1
            return True, "deadbeef" * 5, "ok"

        now_calls_b = [0]

        def now_b() -> datetime:
            now_calls_b[0] += 1
            return t0 if now_calls_b[0] <= 2 else t0 + timedelta(seconds=65)

        out_b = self.root / "out_cand_expired"
        runner_b = overnight.OvernightRunner(
            queue_items=[_make_item("doc-1")],
            repo_root=self.repo,
            output_dir=out_b,
            date_str="2026-12-21",
            dry_run=False,
            until="23:01",
            now_fn=now_b,
            client=client_b,
            candidate_fn=fake_candidate_b,
        )
        rep_b = runner_b.run()
        self.assertEqual(cand_called_b[0], 0)
        self.assertEqual(rep_b["items"][0]["candidate_result"], "skipped_deadline")
        md_b = (out_b / "report.md").read_text(encoding="utf-8")
        self.assertIn("skipped_deadline", md_b)


if __name__ == "__main__":
    unittest.main()
