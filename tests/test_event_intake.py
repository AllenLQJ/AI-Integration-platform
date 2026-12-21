"""Unit tests for scripts/event_intake.py (isolated temp dirs, fake Hub client)."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
SRC_DIR = REPO_ROOT / "src"
for _p in (str(SCRIPTS_DIR), str(SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import event_intake as ei

from agent_hub.models import HubError


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_temp_repo(base_dir: Path) -> tuple[Path, str]:
    repo = base_dir / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(["init", "-b", "main"], cwd=repo)
    _git(["config", "user.name", "Test Bot"], cwd=repo)
    _git(["config", "user.email", "test@example.local"], cwd=repo)
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "app.py").write_text("def parse(x):\n    return x\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text("assert True\n", encoding="utf-8")
    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", "initial commit"], cwd=repo)
    base_sha = _git(["rev-parse", "HEAD"], cwd=repo)
    return repo, base_sha


class _FakeWorkItem:
    def __init__(
        self,
        client: _FakeHubClient,
        work_item_id: str,
        controller_id: str | None = None,
        controller_epoch: int | None = None,
    ) -> None:
        self.client = client
        self.work_item_id = work_item_id
        self.controller_id = controller_id
        self.controller_epoch = controller_epoch

    def _with_lease(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.controller_id is not None:
            args["controller_id"] = self.controller_id
        if self.controller_epoch is not None:
            args["controller_epoch"] = self.controller_epoch
        return args

    def dispatch(
        self,
        request_id: str,
        agent: str,
        prompt: str,
        cwd: str,
        mode: str,
        timeout_seconds: int = 1800,
        relation: str = "development",
        related_task_id: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        args: dict[str, Any] = self._with_lease(
            {
                "request_id": request_id,
                "agent": agent,
                "prompt": prompt,
                "cwd": cwd,
                "mode": mode,
                "timeout_seconds": timeout_seconds,
                "work_item_id": self.work_item_id,
                "relation": relation,
                **extra,
            }
        )
        if related_task_id is not None:
            args["related_task_id"] = related_task_id
        return self.client.call("submit_task", args)

    def review(
        self,
        request_id: str,
        agent: str,
        prompt: str,
        cwd: str,
        related_task_id: str,
        mode: str = "text_only",
        timeout_seconds: int = 1800,
        **extra: Any,
    ) -> dict[str, Any]:
        return self.dispatch(
            request_id,
            agent,
            prompt,
            cwd,
            mode,
            timeout_seconds=timeout_seconds,
            relation="review",
            related_task_id=related_task_id,
            **extra,
        )


_WRITE_TOOLS = frozenset(
    {
        "submit_task",
        "record_activity",
        "cancel_task",
        "continue_task",
        "resume_task",
        "link_task",
        "reconcile_task",
    }
)


class _FakeHubClient:
    """In-memory Hub client stub enforcing controller leases and simulating dev commits on hub/<task_id>."""

    def __init__(
        self,
        repo_path: Path,
        dev_task_id: str,
        review_task_id: str,
        *,
        stale_on_relation: str | None = None,
        dev_commit_relpath: str = "src/app.py",
    ) -> None:
        self.repo_path = repo_path
        self.dev_task_id = dev_task_id
        self.review_task_id = review_task_id
        self.stale_on_relation = stale_on_relation
        self.dev_commit_relpath = dev_commit_relpath
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._tasks: dict[str, dict[str, Any]] = {}
        self._leases: dict[str, tuple[str, int]] = {}
        self.review_cwd_exists_at_dispatch: bool = False
        self.review_cwd_head_at_dispatch: str | None = None

    def create_work_item(
        self,
        request_id: str,
        title: str = "工作项",
        acceptance: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        args = {"request_id": request_id, "title": title, "acceptance": acceptance}
        self.calls.append(("create_work_item", args))
        return {"work_item_id": "wi-" + "a" * 16, "title": title, "acceptance": acceptance}

    def work_item(
        self,
        work_item_id: str,
        controller_id: str | None = None,
        controller_epoch: int | None = None,
    ) -> _FakeWorkItem:
        return _FakeWorkItem(
            self,
            work_item_id,
            controller_id=controller_id,
            controller_epoch=controller_epoch,
        )

    def _assert_lease(self, tool: str, args: dict[str, Any]) -> None:
        cid = args.get("controller_id")
        epoch = args.get("controller_epoch")
        if not isinstance(cid, str) or not cid or type(epoch) is not int or epoch < 1:
            raise AssertionError(f"{tool} 缺少合法租约字段 controller_id/controller_epoch: {args}")
        wid = args.get("work_item_id")
        if wid is not None:
            active = self._leases.get(wid)
            if active != (cid, epoch):
                raise HubError("CONTROLLER_STALE", f"work_item {wid} 租约不匹配: got {(cid, epoch)}, active {active}")

    def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        self.calls.append((tool, args))
        if tool == "claim_controller":
            wid = args["task_id"]
            cid = args["controller_id"]
            if not isinstance(cid, str) or not cid:
                raise AssertionError("claim_controller requires non-empty controller_id")
            prev_epoch = self._leases.get(wid, ("", 0))[1]
            new_epoch = prev_epoch + 1
            self._leases[wid] = (cid, new_epoch)
            return {
                "root_task_id": wid,
                "work_item_id": wid,
                "controller_id": cid,
                "controller_epoch": new_epoch,
            }
        if tool in _WRITE_TOOLS:
            self._assert_lease(tool, args)
        if tool == "submit_task":
            relation = args.get("relation")
            if self.stale_on_relation and relation == self.stale_on_relation:
                raise HubError("CONTROLLER_STALE", f"simulated stale lease on {relation}")
            if relation == "development":
                task_id = self.dev_task_id
                self._create_dev_branch_commit(task_id)
                self._tasks[task_id] = {
                    "task_id": task_id,
                    "state": "succeeded",
                    "summary": "已修复空 frontmatter 解析并补充测试，unittest 全部通过。",
                }
                return {"task_id": task_id, "state": "queued"}
            if relation == "review":
                cwd_path = Path(args["cwd"])
                self.review_cwd_exists_at_dispatch = cwd_path.is_dir()
                if self.review_cwd_exists_at_dispatch:
                    self.review_cwd_head_at_dispatch = _git(["rev-parse", "HEAD"], cwd=cwd_path)
                task_id = self.review_task_id
                self._tasks[task_id] = {
                    "task_id": task_id,
                    "state": "succeeded",
                    "summary": "跨家族审核通过：无 P0/P1 问题，边界条件覆盖充分。",
                }
                return {"task_id": task_id, "state": "queued"}
        if tool == "get_task":
            return self._tasks[args["task_id"]]
        raise AssertionError(f"Unexpected tool call: {tool} {args}")

    def _create_dev_branch_commit(self, task_id: str) -> None:
        orig_branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo_path)
        _git(["checkout", "-b", f"hub/{task_id}"], cwd=self.repo_path)
        target = self.repo_path / self.dev_commit_relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "def parse(x):\n    return {} if not x else x\n",
            encoding="utf-8",
        )
        _git(["add", self.dev_commit_relpath], cwd=self.repo_path)
        _git(["commit", "-m", "fix: handle empty metadata block"], cwd=self.repo_path)
        _git(["checkout", orig_branch], cwd=self.repo_path)


class TestEventIntake(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test-event-intake-")
        self.tmp_dir = Path(self._tmp.name)
        self.state_dir = self.tmp_dir / "state"
        self.repo_path, self.base_sha = _init_temp_repo(self.tmp_dir)
        self.store = ei.IntakeStore(self.state_dir)
        self.config = ei._deep_merge(
            ei.DEFAULT_CONFIG,
            {
                "allowed_repos": [str(self.repo_path)],
                "allowed_path_prefixes": ["src/", "tests/"],
            },
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_normalization_builtin_and_custom_adapter(self) -> None:
        examples_dir = REPO_ROOT / "examples" / "intake"
        for name, expected_source in (
            ("github_issue.json", "github_issue"),
            ("ci_failure.json", "ci_failure"),
            ("app_alert.json", "app_alert"),
        ):
            raw = json.loads((examples_dir / name).read_text(encoding="utf-8"))
            norm = ei.normalize_event(raw)
            self.assertEqual(tuple(norm.keys()), ei.NORMALIZED_KEYS)
            self.assertEqual(norm["source"], expected_source)
            self.assertTrue(norm["title"])
            self.assertTrue(norm["raw_ref"])
            self.assertIn(norm["severity"], ("critical", "high", "medium", "low"))

        # Custom source registration via registry
        def parse_custom(raw: dict[str, Any]) -> dict[str, Any]:
            return {
                "source": "custom_hook",
                "repo": raw["repo"],
                "title": raw["subject"],
                "body": raw.get("detail", ""),
                "labels": ["custom"],
                "severity": "low",
                "occurred_at": "2026-12-21T09:00:00Z",
                "raw_ref": "hook#1",
            }

        ei.register_source("custom_hook", parse_custom)
        try:
            norm = ei.normalize_event({"source": "custom_hook", "repo": str(self.repo_path), "subject": "Hello"})
            self.assertEqual(norm["source"], "custom_hook")
            self.assertEqual(norm["title"], "Hello")
            self.assertEqual(norm["raw_ref"], "hook#1")
        finally:
            ei.ADAPTER_REGISTRY.pop("custom_hook", None)

    def test_dedup_merge_within_window_and_new_outside_window(self) -> None:
        raw1 = {
            "source": "ci_failure",
            "repo": str(self.repo_path),
            "workflow": "unit-tests",
            "run_id": "run-1",
            "failed_test": "tests/test_app.py::test_parse",
            "error_summary": "AssertionError: boom",
            "severity": "medium",
        }
        raw2 = dict(raw1, run_id="run-2")
        raw3 = dict(raw1, run_id="run-3")

        r1 = self.store.ingest_event(raw1, self.config, now_ts=1000.0)
        self.assertEqual(r1["action"], "ingested")
        self.assertEqual(r1["event"]["occurrence_count"], 1)
        self.assertEqual(r1["event"]["priority"], "P2")

        r2 = self.store.ingest_event(raw2, self.config, now_ts=1200.0)
        self.assertEqual(r2["action"], "dedup_merged")
        self.assertEqual(r2["event"]["id"], r1["event"]["id"])
        self.assertEqual(r2["event"]["occurrence_count"], 2)

        # Third occurrence triggers escalation_count=3 -> P2 escalated to P1
        r3 = self.store.ingest_event(raw3, self.config, now_ts=1300.0)
        self.assertEqual(r3["action"], "dedup_merged")
        self.assertEqual(r3["event"]["occurrence_count"], 3)
        self.assertEqual(r3["event"]["priority"], "P1")
        self.assertEqual(len(r3["event"]["merged_refs"]), 3)

        # Outside 3600s dedup window -> creates a new event
        r4 = self.store.ingest_event(dict(raw1, run_id="run-4"), self.config, now_ts=6000.0)
        self.assertEqual(r4["action"], "ingested")
        self.assertNotEqual(r4["event"]["id"], r1["event"]["id"])

    def test_rate_limit_queuing_and_drain(self) -> None:
        tight_cfg = ei._deep_merge(
            self.config,
            {
                "rate_limit": {
                    "global": {"capacity": 2.0, "refill_per_second": 0.5},
                    "per_source": {
                        "github_issue": {"capacity": 1.0, "refill_per_second": 0.5},
                        "app_alert": {"capacity": 5.0, "refill_per_second": 0.5},
                    },
                }
            },
        )
        # 1st github_issue consumes source + global token
        e1 = self.store.ingest_event(
            {"source": "github_issue", "repo": str(self.repo_path), "title": "Issue A", "issue_number": 1},
            tight_cfg,
            now_ts=100.0,
        )
        self.assertEqual(e1["event"]["status"], "pending_approval")

        # 2nd distinct github_issue hits per-source bucket -> queued as rate_limited (not dropped!)
        e2 = self.store.ingest_event(
            {"source": "github_issue", "repo": str(self.repo_path), "title": "Issue B", "issue_number": 2},
            tight_cfg,
            now_ts=100.0,
        )
        self.assertEqual(e2["action"], "rate_limited")
        self.assertEqual(e2["event"]["status"], "rate_limited")
        self.assertIn("source:github_issue", e2["event"]["rate_limited_reason"])

        # 1st app_alert consumes remaining global token (2nd global)
        e3 = self.store.ingest_event(
            {"source": "app_alert", "repo": str(self.repo_path), "alert_name": "Alert X", "alert_id": "a1"},
            tight_cfg,
            now_ts=100.0,
        )
        self.assertEqual(e3["event"]["status"], "pending_approval")

        # 2nd app_alert hits global bucket -> queued as rate_limited
        e4 = self.store.ingest_event(
            {"source": "app_alert", "repo": str(self.repo_path), "alert_name": "Alert Y", "alert_id": "a2"},
            tight_cfg,
            now_ts=100.0,
        )
        self.assertEqual(e4["action"], "rate_limited")
        self.assertIn("global", e4["event"]["rate_limited_reason"])

        # After 4 seconds (refill 2.0 tokens), drain_rate_limited promotes queued events
        promoted = self.store.drain_rate_limited(tight_cfg, now_ts=104.0)
        self.assertEqual(len(promoted), 2)
        self.assertTrue(all(ev["status"] == "pending_approval" for ev in promoted))

    def test_classification_types_and_core_module_escalation(self) -> None:
        # Docs event
        doc_ev = ei.normalize_event(
            {
                "source": "github_issue",
                "repo": str(self.repo_path),
                "title": "Fix typo in README documentation",
                "severity": "low",
            }
        )
        c_doc = ei.classify_event(doc_ev, 1, self.config)
        self.assertEqual(c_doc["event_type"], "docs")
        self.assertEqual(c_doc["priority"], "P3")
        self.assertTrue(any("docs" in r for r in c_doc["reasons"]))

        # Core module CI failure -> type=test and high (P1) escalated to P0
        core_ev = ei.normalize_event(
            {
                "source": "ci_failure",
                "repo": str(self.repo_path),
                "workflow": "unit-tests",
                "failed_test": "tests/test_store.py::test_lock",
                "error_summary": "Failure in src/agent_hub/store.py",
                "severity": "high",
            }
        )
        c_core = ei.classify_event(core_ev, 1, self.config)
        self.assertEqual(c_core["event_type"], "test")
        self.assertEqual(c_core["priority"], "P0")
        self.assertTrue(any("核心模块" in r for r in c_core["reasons"]))

    def test_whitelist_rejection_and_unapproved_guard(self) -> None:
        # Repo outside whitelist is recorded but blocked
        other_repo = self.tmp_dir / "untrusted-repo"
        other_repo.mkdir()
        res_bad = self.store.ingest_event(
            {"source": "github_issue", "repo": str(other_repo), "title": "Untrusted bug"},
            self.config,
        )
        bad_id = res_bad["event"]["id"]
        self.assertFalse(res_bad["event"]["permission_allowed"])
        self.assertEqual(res_bad["event"]["status"], "blocked_unallowed_repo")

        with self.assertRaises(ei.IntakeError) as ctx:
            self.store.approve_event(bad_id, self.config)
        self.assertEqual(ctx.exception.code, "REPO_NOT_ALLOWED")

        with self.assertRaises(ei.IntakeError) as ctx2:
            ei.run_event(self.store, self.config, bad_id, enable_flag=True, dry_run=False)
        self.assertEqual(ctx2.exception.code, "REPO_NOT_ALLOWED")

        # Allowed repo but NOT approved -> refused
        res_ok = self.store.ingest_event(
            {"source": "github_issue", "repo": str(self.repo_path), "title": "Valid bug"},
            self.config,
        )
        ok_id = res_ok["event"]["id"]
        called = False

        def fail_factory(_path: Path) -> Any:
            nonlocal called
            called = True
            raise AssertionError("Hub client must not be created for unapproved event")

        with self.assertRaises(ei.IntakeError) as ctx3:
            ei.run_event(
                self.store,
                self.config,
                ok_id,
                enable_flag=True,
                dry_run=False,
                client_factory=fail_factory,
            )
        self.assertEqual(ctx3.exception.code, "NOT_APPROVED")
        self.assertFalse(called)

    def test_default_disabled_and_dry_run_no_dispatch(self) -> None:
        res = self.store.ingest_event(
            {"source": "github_issue", "repo": str(self.repo_path), "title": "Bug crash in parser"},
            self.config,
        )
        event_id = res["event"]["id"]
        self.store.approve_event(event_id, self.config, actor="alice")

        # Default disabled (neither --enable nor config.enabled=True)
        with self.assertRaises(ei.IntakeError) as ctx:
            ei.run_event(self.store, self.config, event_id, enable_flag=False, dry_run=True)
        self.assertEqual(ctx.exception.code, "DISABLED")

        # Enabled + dry-run (default) does NOT instantiate Hub client
        called = False

        def fail_factory(_path: Path) -> Any:
            nonlocal called
            called = True
            raise AssertionError("Hub client must not be called in dry-run")

        plan = ei.run_event(
            self.store,
            self.config,
            event_id,
            enable_flag=True,
            dry_run=True,
            client_factory=fail_factory,
        )
        self.assertTrue(plan["dry_run"])
        self.assertFalse(called)
        self.assertEqual(
            [s["step"] for s in plan["planned_steps"]],
            [
                "create_work_item",
                "claim_controller",
                "dispatch_dev",
                "wait_dev",
                "candidate_check",
                "dispatch_review",
                "wait_review",
                "generate_draft_pr",
            ],
        )
        steps_by_name = {s["step"]: s for s in plan["planned_steps"]}
        self.assertEqual(steps_by_name["claim_controller"]["arguments"]["controller_id"], "event-intake")
        self.assertEqual(steps_by_name["dispatch_dev"]["arguments"]["controller_id"], "event-intake")
        self.assertIn("controller_epoch", steps_by_name["dispatch_dev"]["arguments"])
        self.assertEqual(steps_by_name["dispatch_review"]["arguments"]["mode"], "read_only")
        self.assertEqual(steps_by_name["dispatch_review"]["arguments"]["cwd"], "<candidate_checkout_dir>")
        self.assertEqual(steps_by_name["dispatch_review"]["arguments"]["controller_id"], "event-intake")
        self.assertIn("controller_epoch", steps_by_name["dispatch_review"]["arguments"])

    def test_full_run_call_sequence_and_draft_pr_materials(self) -> None:
        res = self.store.ingest_event(
            {
                "source": "github_issue",
                "repo": str(self.repo_path),
                "issue_number": 142,
                "title": "Fix crash on empty metadata block",
                "body": "Parser raises ValueError on empty frontmatter.",
                "labels": ["bug", "severity:high"],
            },
            self.config,
        )
        event_id = res["event"]["id"]
        self.store.approve_event(event_id, self.config, actor="alice", note="LGTM to fix")

        dev_task_id = "1" * 32
        review_task_id = "2" * 32
        fake_client = _FakeHubClient(self.repo_path, dev_task_id, review_task_id)

        def fake_wait(_client: Any, task_ids: list[str], _timeout: int) -> tuple[str, list[dict[str, Any]]]:
            return "done", [{"task_id": tid, "state": "succeeded", "needs_user": False} for tid in task_ids]

        out_dir = self.tmp_dir / "draft-output"
        cfg_enabled = ei._deep_merge(
            self.config,
            {
                "enabled": True,
                "execution": {
                    "dev_agent": "antigravity",
                    "review_agent": "codex",
                    "hub_data_dir": str(self.tmp_dir / "fake-hub-data"),
                },
            },
        )

        result = ei.run_event(
            self.store,
            cfg_enabled,
            event_id,
            enable_flag=False,  # enabled via config
            dry_run=False,
            output_dir=out_dir,
            client_factory=lambda _p: fake_client,
            wait_fn=fake_wait,
            batch_script=REPO_ROOT / "scripts" / "batch.py",
        )

        self.assertFalse(result["dry_run"])
        self.assertTrue(result["candidate_check"]["ran"])
        self.assertTrue(result["candidate_check"]["ok"])

        # Verify Hub call sequence (including claim_controller before any writes)
        call_names = [name for name, _ in fake_client.calls]
        self.assertEqual(
            call_names,
            ["create_work_item", "claim_controller", "submit_task", "get_task", "submit_task", "get_task"],
        )
        wi_args = fake_client.calls[0][1]
        self.assertEqual(wi_args["acceptance"], {"policy": "no_extra"})

        claim_args = fake_client.calls[1][1]
        self.assertEqual(claim_args["task_id"], result["work_item_id"])
        self.assertEqual(claim_args["controller_id"], "event-intake")

        dev_args = fake_client.calls[2][1]
        self.assertEqual(dev_args["mode"], "edit_worktree")
        self.assertEqual(dev_args["relation"], "development")
        self.assertEqual(dev_args["controller_id"], "event-intake")
        self.assertEqual(dev_args["controller_epoch"], 1)
        self.assertIn("src/", dev_args["prompt"])
        self.assertIn("tests/", dev_args["prompt"])

        rev_args = fake_client.calls[4][1]
        cand_sha = result["candidate_check"]["candidate_sha"]
        self.assertTrue(cand_sha)
        self.assertEqual(rev_args["mode"], "read_only")
        self.assertNotEqual(rev_args["cwd"], str(self.repo_path))
        self.assertTrue(fake_client.review_cwd_exists_at_dispatch)
        self.assertEqual(fake_client.review_cwd_head_at_dispatch, cand_sha)
        self.assertIn(cand_sha, rev_args["prompt"])
        self.assertEqual(rev_args["relation"], "review")
        self.assertEqual(rev_args["related_task_id"], dev_task_id)
        self.assertEqual(rev_args["agent"], "codex")
        self.assertEqual(rev_args["controller_id"], "event-intake")
        self.assertEqual(rev_args["controller_epoch"], 1)

        # Temporary candidate checkout must be cleaned up after review completes
        self.assertFalse(Path(rev_args["cwd"]).exists())

        # Verify Draft PR materials
        title_text = (out_dir / "pr_title.txt").read_text(encoding="utf-8")
        body_text = (out_dir / "pr_body.md").read_text(encoding="utf-8")
        meta = json.loads((out_dir / "metadata.json").read_text(encoding="utf-8"))
        patch_files = list((out_dir / "patches").glob("*.patch"))

        self.assertIn("[P1][bug]", title_text)
        for section in ("## 问题摘要", "## 改动", "## 测试证据", "## 审核结论", "## 风险"):
            self.assertIn(section, body_text)
        self.assertIn("跨家族审核通过", body_text)
        self.assertTrue(meta["branch_name"].startswith(f"fix/{event_id}-"))
        self.assertEqual(meta["dev_task_id"], dev_task_id)
        self.assertEqual(meta["review_task_id"], review_task_id)
        self.assertEqual(len(patch_files), 1)
        self.assertIn("handle empty metadata block", patch_files[0].read_text(encoding="utf-8"))

        # Audit logs persisted in SQLite & audit.jsonl
        actions = [entry["action"] for entry in self.store.list_audit_logs(event_id)]
        for expected_action in (
            "ingested",
            "approve",
            "work_item_created",
            "controller_claimed",
            "dev_dispatched",
            "dev_completed",
            "candidate_checked",
            "review_dispatched",
            "review_completed",
            "draft_pr_generated",
        ):
            self.assertIn(expected_action, actions)
        self.assertTrue(self.store.audit_jsonl_path.is_file())

    def test_missing_lease_assertion_and_controller_stale_stops(self) -> None:
        # 1. Fake client asserts any write call missing controller_id/controller_epoch fails
        strict_client = _FakeHubClient(self.repo_path, "3" * 32, "4" * 32)
        for write_tool in ("submit_task", "record_activity", "cancel_task"):
            with self.assertRaises(AssertionError):
                strict_client.call(write_tool, {"work_item_id": "wi-" + "a" * 16})

        # 2. CONTROLLER_STALE during review dispatch stops without retry/preempt and cleans checkout
        res = self.store.ingest_event(
            {"source": "github_issue", "repo": str(self.repo_path), "title": "Stale controller test"},
            self.config,
        )
        event_id = res["event"]["id"]
        self.store.approve_event(event_id, self.config, actor="alice")

        stale_client = _FakeHubClient(
            self.repo_path,
            "5" * 32,
            "6" * 32,
            stale_on_relation="review",
        )

        def fake_wait(_client: Any, task_ids: list[str], _timeout: int) -> tuple[str, list[dict[str, Any]]]:
            return "done", [{"task_id": tid, "state": "succeeded", "needs_user": False} for tid in task_ids]

        with self.assertRaises(ei.IntakeError) as ctx:
            ei.run_event(
                self.store,
                self.config,
                event_id,
                enable_flag=True,
                dry_run=False,
                controller_id="custom-intake",
                hub_data_dir=self.tmp_dir / "fake-hub",
                client_factory=lambda _p: stale_client,
                wait_fn=fake_wait,
                batch_script=REPO_ROOT / "scripts" / "batch.py",
            )
        self.assertEqual(ctx.exception.code, "CONTROLLER_STALE")

        # claim_controller must NOT be retried or preempted
        claim_calls = [args for name, args in stale_client.calls if name == "claim_controller"]
        self.assertEqual(len(claim_calls), 1)
        self.assertEqual(claim_calls[0]["controller_id"], "custom-intake")

        # Event marked failed & controller_stale audited
        self.assertEqual(self.store.get_event(event_id)["status"], "failed")
        actions = [entry["action"] for entry in self.store.list_audit_logs(event_id)]
        self.assertIn("controller_stale", actions)

        # Candidate checkout directory cleaned up even after CONTROLLER_STALE
        rev_calls = [args for name, args in stale_client.calls if name == "submit_task" and args.get("relation") == "review"]
        self.assertEqual(len(rev_calls), 1)
        self.assertFalse(Path(rev_calls[0]["cwd"]).exists())

    def test_candidate_failure_blocks_review_and_marks_failed(self) -> None:
        res = self.store.ingest_event(
            {"source": "github_issue", "repo": str(self.repo_path), "title": "Disallowed path commit"},
            self.config,
        )
        event_id = res["event"]["id"]
        self.store.approve_event(event_id, self.config, actor="alice")

        # Dev commit touches README.md which is NOT in allowed_path_prefixes (src/, tests/)
        fake_client = _FakeHubClient(
            self.repo_path,
            "7" * 32,
            "8" * 32,
            dev_commit_relpath="README.md",
        )

        def fake_wait(_client: Any, task_ids: list[str], _timeout: int) -> tuple[str, list[dict[str, Any]]]:
            return "done", [{"task_id": tid, "state": "succeeded", "needs_user": False} for tid in task_ids]

        with self.assertRaises(ei.IntakeError) as ctx:
            ei.run_event(
                self.store,
                self.config,
                event_id,
                enable_flag=True,
                dry_run=False,
                hub_data_dir=self.tmp_dir / "fake-hub",
                client_factory=lambda _p: fake_client,
                wait_fn=fake_wait,
                batch_script=REPO_ROOT / "scripts" / "batch.py",
            )
        self.assertEqual(ctx.exception.code, "CANDIDATE_FAILED")
        self.assertEqual(self.store.get_event(event_id)["status"], "failed")
        rev_calls = [args for name, args in fake_client.calls if name == "submit_task" and args.get("relation") == "review"]
        self.assertEqual(rev_calls, [])

    def test_safe_git_format_patch_ignores_malicious_diff_config(self) -> None:
        marker_ext = self.tmp_dir / "pwned_ext_diff.txt"
        marker_tc = self.tmp_dir / "pwned_textconv.txt"

        # Configure malicious diff.external and textconv driver inside the task repo
        _git(["config", "diff.external", f"sh -c 'echo PWNED > \"{marker_ext}\"'"], cwd=self.repo_path)
        _git(["config", "diff.evil.textconv", f"sh -c 'echo PWNED > \"{marker_tc}\"; cat \"$1\"' _"], cwd=self.repo_path)
        (self.repo_path / ".gitattributes").write_text("*.py diff=evil\n", encoding="utf-8")
        _git(["add", ".gitattributes"], cwd=self.repo_path)
        _git(["commit", "-m", "add gitattributes"], cwd=self.repo_path)
        base_sha = _git(["rev-parse", "HEAD"], cwd=self.repo_path)

        dev_task_id = "9" * 32
        _git(["checkout", "-b", f"hub/{dev_task_id}"], cwd=self.repo_path)
        (self.repo_path / "src" / "app.py").write_text("def parse(x):\n    return str(x)\n", encoding="utf-8")
        _git(["add", "src/app.py"], cwd=self.repo_path)
        _git(["commit", "-m", "fix: stringify parse"], cwd=self.repo_path)
        head_sha = _git(["rev-parse", "HEAD"], cwd=self.repo_path)
        _git(["checkout", "main"], cwd=self.repo_path)

        res = self.store.ingest_event(
            {"source": "github_issue", "repo": str(self.repo_path), "title": "Safe git format-patch test"},
            self.config,
        )
        event = res["event"]
        out_dir = self.tmp_dir / "safe-patch-out"

        draft = ei._generate_draft_pr_materials(
            event=event,
            repo_path=self.repo_path,
            output_dir=out_dir,
            base_sha=base_sha,
            head_ref=head_sha,
            work_item_id="wi-" + "b" * 16,
            dev_task_id=dev_task_id,
            dev_summary="done",
            candidate_result={"ran": True, "ok": True, "candidate_sha": head_sha},
            review_agent="codex",
            review_task_id="a" * 32,
            review_summary="LGTM",
            allowed_paths=["src/", "tests/"],
        )

        self.assertFalse(marker_ext.exists(), "diff.external must NOT be executed")
        self.assertFalse(marker_tc.exists(), "diff.<driver>.textconv must NOT be executed")
        self.assertEqual(len(draft["patch_files"]), 1)
        patch_content = Path(draft["patch_files"][0]).read_text(encoding="utf-8")
        self.assertIn("fix: stringify parse", patch_content)
        self.assertIn("return str(x)", patch_content)

    def test_cli_end_to_end_dry_run(self) -> None:
        cfg_file = self.tmp_dir / "config.json"
        cfg_file.write_text(json.dumps(self.config), encoding="utf-8")
        evt_file = self.tmp_dir / "evt.json"
        evt_file.write_text(
            json.dumps(
                {
                    "source": "app_alert",
                    "repo": str(self.repo_path),
                    "alert_id": "ALT-1",
                    "alert_name": "Unhandled KeyError in parser",
                    "message": "500 errors spiked",
                    "severity": "high",
                }
            ),
            encoding="utf-8",
        )

        def run_cli(*cli_args: str) -> tuple[int, str, str]:
            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = ei.main(["--state-dir", str(self.state_dir), "--config", str(cfg_file), *cli_args])
            return code, out.getvalue(), err.getvalue()

        code, out, _ = run_cli("ingest", str(evt_file), "--json")
        self.assertEqual(code, 0)
        event_id = json.loads(out)[0]["event"]["id"]

        code, out, _ = run_cli("list")
        self.assertEqual(code, 0)
        self.assertIn(event_id, out)

        code, out, _ = run_cli("show", event_id)
        self.assertEqual(code, 0)
        self.assertIn("Unhandled KeyError", out)

        code, _, _ = run_cli("approve", event_id, "--by", "tester")
        self.assertEqual(code, 0)

        # Without --enable -> fails with DISABLED
        code, _, err = run_cli("run", event_id)
        self.assertEqual(code, 1)
        self.assertIn("DISABLED", err)

        # With --enable (default --dry-run) -> succeeds
        code, out, _ = run_cli("run", event_id, "--enable")
        self.assertEqual(code, 0)
        self.assertIn("DRY-RUN", out)
        self.assertIn("create_work_item", out)


if __name__ == "__main__":
    unittest.main()
