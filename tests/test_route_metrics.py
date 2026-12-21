"""Tests for scripts/route_metrics.py (read-only routing effectiveness metrics)."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_hub.store import Store

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "route_metrics.py"


def _tid(n: int) -> str:
    return f"{n:032x}"


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def _insert_task(
    store: Store,
    *,
    task_id: str,
    request_id: str,
    state: str,
    agent: str,
    work_relation: str | None = None,
    work_item_id: str | None = None,
    created: float = 1_760_000_000.0,
    updated: float | None = None,
    error: str | None = None,
    result_inline: dict | None = None,
) -> None:
    if updated is None:
        updated = created + 60.0
    data: dict = {
        "agent": agent,
        "mode": "read_only" if work_relation == "review" else "edit_worktree",
        "request_id": request_id,
    }
    if work_relation is not None:
        data["work_relation"] = work_relation
    if work_item_id is not None:
        data["work_item_id"] = work_item_id
    if error is not None:
        data["error"] = error
    if result_inline is not None:
        data["result"] = result_inline
    with store.connection(write=True) as db:
        db.execute(
            "INSERT INTO tasks (id, request_id, digest, state, data, created, updated) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task_id, request_id, f"dig-{task_id[:8]}", state, json.dumps(data), created, updated),
        )


def _insert_event(
    store: Store,
    *,
    task_id: str,
    kind: str,
    data: dict,
    timestamp: float,
) -> None:
    with store.connection(write=True) as db:
        db.execute(
            "INSERT INTO events (task_id, kind, data, timestamp) VALUES (?, ?, ?, ?)",
            (task_id, kind, json.dumps(data, ensure_ascii=False), timestamp),
        )


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        check=False,
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )


class TestRouteMetrics(unittest.TestCase):
    def _build_rich_fixture(self, root: Path) -> None:
        store = Store(root / "tasks.db")
        store.close()
        store = Store(root / "tasks.db")

        _write_json(
            root / "config.json",
            {
                "agents": {
                    "antigravity": {"model": "gemini-4-neon"},
                    "codex": {"model": "gpt-6.3-astra"},
                    "codex_sol": {"model": "gpt-6.2-sol"},
                }
            },
        )

        wi_id = "wi-batch-1"
        base_ts = _dt.datetime(2026, 12, 20, 10, 0, 0).timestamp()

        # Item 1 (普通): antigravity dev -> codex review PASS on first try
        _insert_task(
            store,
            task_id=_tid(1),
            request_id="b1:1:dev:0",
            state="succeeded",
            agent="antigravity",
            work_relation="development",
            work_item_id=wi_id,
            created=base_ts,
            updated=base_ts + 120,
        )
        _insert_event(store, task_id=_tid(1), kind="state", data={"state": "running"}, timestamp=base_ts + 5)
        _insert_event(store, task_id=_tid(1), kind="state", data={"state": "succeeded"}, timestamp=base_ts + 105)
        _write_json(
            root / "results" / f"{_tid(1)}.json",
            {
                "answer": "done",
                "usage": {
                    "input_tokens": 1000,
                    "cache_read_tokens": 500,
                    "output_tokens": 200,
                    "thinking_tokens": 50,
                    "total_tokens": 1200,
                },
            },
        )
        # Manifest checkpoint defining tiers: item 1 普通, item 2 核心
        _insert_event(
            store,
            task_id=_tid(1),
            kind="activity",
            data={
                "title": "batch-checkpoint:batch:manifest",
                "text": json.dumps(
                    {
                        "batch": "b1",
                        "work_item": wi_id,
                        "items": [
                            {"id": "1", "risk": "普通"},
                            {"id": "2", "risk": "核心"},
                        ],
                    },
                    ensure_ascii=False,
                ),
            },
            timestamp=base_ts + 1,
        )
        _insert_task(
            store,
            task_id=_tid(2),
            request_id="b1:1:review:1",
            state="succeeded",
            agent="codex",
            work_relation="review",
            work_item_id=wi_id,
            created=base_ts + 130,
            updated=base_ts + 190,
        )
        _insert_event(store, task_id=_tid(2), kind="state", data={"state": "running"}, timestamp=base_ts + 135)
        _insert_event(store, task_id=_tid(2), kind="state", data={"state": "succeeded"}, timestamp=base_ts + 185)
        _write_json(
            root / "results" / f"{_tid(2)}.json",
            {"answer": "我会先核对 HEAD。\nPASS\n一切正常。"},
        )
        log2 = root / "logs" / _tid(2) / "stdout.log"
        log2.parent.mkdir(parents=True, exist_ok=True)
        log2.write_text(
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {
                        "input_tokens": 2000,
                        "cached_input_tokens": 1500,
                        "output_tokens": 100,
                        "reasoning_output_tokens": 20,
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # Item 2 (核心): antigravity dev -> codex review FAIL (1 P0 + 2 P1)
        # -> rework escalated to codex_sol (due to 429 quota) -> codex review PASS -> landed
        _insert_task(
            store,
            task_id=_tid(3),
            request_id="b1:2:dev:0",
            state="succeeded",
            agent="antigravity",
            work_relation="development",
            work_item_id=wi_id,
            created=base_ts + 200,
            updated=base_ts + 300,
        )
        # No state events on task 3 -> must fall back to created->updated (100s)
        _insert_task(
            store,
            task_id=_tid(4),
            request_id="b1:2:review:1",
            state="succeeded",
            agent="codex",
            work_relation="review",
            work_item_id=wi_id,
            created=base_ts + 310,
            updated=base_ts + 360,
        )
        _write_json(
            root / "results" / f"{_tid(4)}.json",
            {
                "answer": (
                    "先核对 HEAD。\n"
                    "FAIL\n"
                    "- P0 `a.py:10`：严重竞态\n"
                    "- P1 `a.py:20`：缺少校验\n"
                    "- **P1（第2项）** `b.py:5`：路径未转义\n"
                )
            },
        )
        _insert_event(
            store,
            task_id=_tid(1),
            kind="activity",
            data={
                "title": "batch-checkpoint:2:rework1-intent",
                "text": json.dumps(
                    {"item": "2", "reason": "antigravity 遇到 429 额度耗尽，改派 codex_sol"},
                    ensure_ascii=False,
                ),
            },
            timestamp=base_ts + 365,
        )
        _insert_task(
            store,
            task_id=_tid(5),
            request_id="b1:2:rework:1",
            state="succeeded",
            agent="codex_sol",
            work_relation="rework",
            work_item_id=wi_id,
            created=base_ts + 370,
            updated=base_ts + 470,
        )
        _insert_task(
            store,
            task_id=_tid(6),
            request_id="b1:2:review:2",
            state="succeeded",
            agent="codex",
            work_relation="review",
            work_item_id=wi_id,
            created=base_ts + 480,
            updated=base_ts + 520,
        )
        _write_json(root / "results" / f"{_tid(6)}.json", {"answer": "PASS\n全部修复。"})
        _insert_event(
            store,
            task_id=_tid(1),
            kind="activity",
            data={"title": "batch-checkpoint:2:landed", "text": json.dumps({"item": "2"})},
            timestamp=base_ts + 530,
        )

        # Failure classification tasks (quota, env, permission, unknown) in separate work items
        _insert_task(
            store,
            task_id=_tid(7),
            request_id="fail-quota",
            state="failed",
            agent="antigravity",
            work_relation="development",
            work_item_id="wi-fail-quota",
            created=base_ts + 600,
            error="HTTP 429 Third-party quota reached",
        )
        _insert_task(
            store,
            task_id=_tid(8),
            request_id="fail-env",
            state="timed_out",
            agent="codex",
            work_relation="development",
            work_item_id="wi-fail-env",
            created=base_ts + 610,
            error="本地执行进程树已停止",
        )
        _insert_task(
            store,
            task_id=_tid(9),
            request_id="fail-perm",
            state="failed",
            agent="codex",
            work_relation="development",
            work_item_id="wi-fail-perm",
            created=base_ts + 620,
            error="EPERM: sandbox permission denied",
        )
        _insert_task(
            store,
            task_id=_tid(10),
            request_id="fail-unknown",
            state="failed",
            agent="mystery_agent",
            work_relation="development",
            work_item_id="wi-fail-unknown",
            created=base_ts + 630,
            error="exit code 1",
        )
        store.close()

    def test_all_metrics_json_and_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._build_rich_fixture(root)

            db_path = root / "tasks.db"
            before_stat = db_path.stat()
            before_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()

            proc = _run_cli("--data-dir", str(root), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout)

            # Verify read-only: mtime & content unchanged
            after_stat = db_path.stat()
            after_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
            self.assertEqual(before_stat.st_mtime_ns, after_stat.st_mtime_ns)
            self.assertEqual(before_sha, after_sha)

            # Meta
            self.assertEqual(report["meta"]["total_tasks"], 10)

            # 1. First-review pass rate (historical tasks without recorded model -> unknown, never from config.json)
            fr = report["first_review_pass_rate"]
            self.assertEqual(fr["sample_size"], 2)
            by_key = {(g["agent"], g["model"], g["tier"]): g for g in fr["groups"]}
            self.assertEqual(by_key[("antigravity", "unknown", "普通")]["pass_rate"], 1.0)
            self.assertEqual(by_key[("antigravity", "unknown", "核心")]["pass_rate"], 0.0)

            # 2. Average rework count (普通 vs 核心)
            rw = report["avg_rework_count"]["by_tier"]
            self.assertEqual(rw["普通"]["items"], 1)
            self.assertEqual(rw["普通"]["avg_reworks"], 0.0)
            self.assertEqual(rw["核心"]["items"], 1)
            self.assertEqual(rw["核心"]["avg_reworks"], 1.0)

            # 3. Escalation rate
            esc = report["escalation_rate"]
            self.assertEqual(esc["escalated_count"], 1)
            self.assertEqual(len(esc["cases"]), 1)
            case = esc["cases"][0]
            self.assertEqual(case["agents"], ["antigravity", "codex_sol"])
            self.assertIn("429", case["reason"])
            self.assertEqual(case["outcome"], "PASS/landed")

            # 4. Execution duration (both running->terminal and created->updated)
            dur_map = {(g["agent"], g["relation"]): g for g in report["execution_duration"]["groups"]}
            ag_dev = dur_map[("antigravity", "development")]
            self.assertEqual(ag_dev["sources"].get("running->terminal"), 1)
            self.assertEqual(ag_dev["sources"].get("created->updated"), 2)

            # 5. Token usage & coverage
            tok_map = {g["agent"]: g for g in report["token_usage"]["by_agent"]}
            self.assertEqual(tok_map["antigravity"]["input"], 1000)
            self.assertEqual(tok_map["antigravity"]["cached_input"], 500)
            self.assertEqual(tok_map["antigravity"]["output"], 200)
            self.assertEqual(tok_map["antigravity"]["reasoning"], 50)
            self.assertEqual(tok_map["antigravity"]["covered_tasks"], 1)
            self.assertEqual(tok_map["antigravity"]["total_tasks"], 3)

            self.assertEqual(tok_map["codex"]["input"], 2000)
            self.assertEqual(tok_map["codex"]["cached_input"], 1500)
            self.assertEqual(tok_map["codex"]["output"], 100)
            self.assertEqual(tok_map["codex"]["reasoning"], 20)

            # mystery_agent has no config model and no usage -> unknown / None
            self.assertEqual(tok_map["mystery_agent"]["model"], "unknown")
            self.assertIsNone(tok_map["mystery_agent"]["input"])

            # 6. Failure reasons (1 quota, 1 env, 1 permission, 1 code from FAIL review, 1 unknown)
            cats = report["failure_reasons"]["categories"]
            self.assertEqual(report["failure_reasons"]["sample_size"], 5)
            self.assertEqual(cats["quota"]["count"], 1)
            self.assertEqual(cats["env"]["count"], 1)
            self.assertEqual(cats["permission"]["count"], 1)
            self.assertEqual(cats["code"]["count"], 1)
            self.assertEqual(cats["unknown"]["count"], 1)
            self.assertIn(_tid(7), cats["quota"]["sample_task_ids"])

            # 7. Review effectiveness
            rev = report["review_effectiveness"]
            self.assertEqual(rev["sample_size"], 1)
            self.assertEqual(rev["total_p0"], 1)
            self.assertEqual(rev["total_p1"], 2)
            self.assertEqual(rev["with_rework"], 1)
            self.assertEqual(rev["fail_rounds_followed_by_pass"], 1)
            self.assertEqual(rev["fail_rounds_followed_by_pass_rate"], 1.0)
            self.assertEqual(rev["confirmed_fixed_findings"], 0)
            self.assertIn("fail_rounds_followed_by_pass", rev["definitions"])
            self.assertIn("confirmed_fixed_findings", rev["definitions"])
            self.assertNotIn("discovered_and_fixed", rev)

            # Recommendations: sample size < 5 -> hold / 样本不足，不建议调整
            self.assertTrue(
                any("样本不足，不建议调整" in r["message"] for r in report["recommendations"])
            )
            self.assertFalse(any(r["action"] == "adjust" for r in report["recommendations"]))

    def test_missing_data_marks_unknown_and_table_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "tasks.db")
            # No config.json, no checkpoints, no results, no logs
            _insert_task(
                store,
                task_id=_tid(101),
                request_id="solo-dev",
                state="succeeded",
                agent="agent_x",
                work_relation="development",
                work_item_id="wi-x",
            )
            _insert_task(
                store,
                task_id=_tid(102),
                request_id="solo-rev",
                state="succeeded",
                agent="agent_y",
                work_relation="review",
                work_item_id="wi-x",
            )
            store.close()

            proc_json = _run_cli("--data-dir", str(root), "--json")
            self.assertEqual(proc_json.returncode, 0, proc_json.stderr)
            report = json.loads(proc_json.stdout)
            self.assertEqual(report["first_review_pass_rate"]["unknown_verdict_items"], 1)
            self.assertEqual(report["avg_rework_count"]["by_tier"]["unknown"]["items"], 1)
            tok_x = {g["agent"]: g for g in report["token_usage"]["by_agent"]}["agent_x"]
            self.assertEqual(tok_x["model"], "unknown")
            self.assertIsNone(tok_x["input"])

            proc_txt = _run_cli("--data-dir", str(root))
            self.assertEqual(proc_txt.returncode, 0, proc_txt.stderr)
            self.assertIn("unknown", proc_txt.stdout)
            self.assertIn("样本不足，不建议调整", proc_txt.stdout)

    def test_filters_and_recommendation_when_sample_sufficient(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "tasks.db")
            _write_json(
                root / "config.json",
                {"agents": {"ag_good": {"model": "m-good"}, "ag_bad": {"model": "m-bad"}}},
            )
            wi_id = "wi-large"
            base_ts = _dt.datetime(2026, 12, 20, 8, 0, 0).timestamp()

            items_manifest = []
            tid_seq = 1
            # 5 items for ag_good (all PASS), 5 items for ag_bad (all FAIL) in tier 普通
            for idx in range(5):
                item_g = f"g{idx}"
                item_b = f"b{idx}"
                items_manifest.append({"id": item_g, "risk": "普通"})
                items_manifest.append({"id": item_b, "risk": "普通"})

                for item_id, dev_agent, verdict in (
                    (item_g, "ag_good", "PASS"),
                    (item_b, "ag_bad", "FAIL\n- P1 `x.py:1`：bug"),
                ):
                    dev_tid = _tid(tid_seq)
                    tid_seq += 1
                    rev_tid = _tid(tid_seq)
                    tid_seq += 1
                    _insert_task(
                        store,
                        task_id=dev_tid,
                        request_id=f"b2:{item_id}:dev:0",
                        state="succeeded",
                        agent=dev_agent,
                        work_relation="development",
                        work_item_id=wi_id,
                        created=base_ts + tid_seq * 10,
                    )
                    _insert_task(
                        store,
                        task_id=rev_tid,
                        request_id=f"b2:{item_id}:review:1",
                        state="succeeded",
                        agent="reviewer",
                        work_relation="review",
                        work_item_id=wi_id,
                        created=base_ts + tid_seq * 10 + 5,
                    )
                    _write_json(root / "results" / f"{rev_tid}.json", {"answer": verdict})

            _insert_event(
                store,
                task_id=_tid(1),
                kind="activity",
                data={
                    "title": "batch-checkpoint:batch:manifest",
                    "text": json.dumps({"batch": "b2", "work_item": wi_id, "items": items_manifest}),
                },
                timestamp=base_ts,
            )

            # Add an older task before --since and another work_item to verify filtering
            old_ts = _dt.datetime(2026, 12, 10, 0, 0, 0).timestamp()
            _insert_task(
                store,
                task_id=_tid(999),
                request_id="old-task",
                state="succeeded",
                agent="old_agent",
                work_relation="development",
                work_item_id="wi-old",
                created=old_ts,
            )
            store.close()

            proc = _run_cli(
                "--data-dir",
                str(root),
                "--since",
                "2026-12-19",
                "--work-item",
                wi_id,
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["meta"]["total_tasks"], 20)
            self.assertEqual(report["first_review_pass_rate"]["sample_size"], 10)
            adjust_recs = [r for r in report["recommendations"] if r["action"] == "adjust"]
            self.assertTrue(adjust_recs)
            self.assertTrue(any("ag_bad" in r["message"] and "n=5" in r["message"] for r in adjust_recs))

    def test_cli_help(self) -> None:
        proc = _run_cli("--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--data-dir", proc.stdout)
        self.assertIn("--since", proc.stdout)
        self.assertIn("--work-item", proc.stdout)
        self.assertIn("--json", proc.stdout)
        self.assertIn("AGENT_TIER_RANK", proc.stdout)
        self.assertIn("antigravity_hydrogen < antigravity < codex_sol < codex < antigravity_claude", proc.stdout)
        self.assertIn("fail_rounds_followed_by_pass", proc.stdout)
        self.assertIn("confirmed_fixed_findings", proc.stdout)

    def test_three_fail_then_pass_attribution_and_prior_confirm_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "tasks.db")
            wi = "wi-3fail"
            ts = _dt.datetime(2026, 12, 20, 12, 0, 0).timestamp()

            # Item 1: dev -> review1 FAIL (3 P1) -> rework1 -> review2 FAIL (P1-1 已修复 + 2 new P1)
            # -> rework2 -> review3 FAIL (第 1 条已修 + 新增 P1) -> rework3 -> review4 PASS
            _insert_task(store, task_id=_tid(201), request_id="t6:3:dev:0", state="succeeded", agent="antigravity", work_relation="development", work_item_id=wi, created=ts)
            _insert_task(store, task_id=_tid(202), request_id="t6:3:review:1", state="succeeded", agent="codex", work_relation="review", work_item_id=wi, created=ts + 10)
            _write_json(
                root / "results" / f"{_tid(202)}.json",
                {"answer": "核对 HEAD。\nFAIL\nP1 `a.py:1`：问题一\nP1 `a.py:2`：问题二\nP1 `a.py:3`：问题三\n"},
            )
            _insert_task(store, task_id=_tid(203), request_id="t6:3:rework:1", state="succeeded", agent="antigravity", work_relation="rework", work_item_id=wi, created=ts + 20)
            _insert_task(store, task_id=_tid(204), request_id="t6:3:review:2", state="succeeded", agent="codex", work_relation="review", work_item_id=wi, created=ts + 30)
            _write_json(
                root / "results" / f"{_tid(204)}.json",
                {
                    "answer": (
                        "FAIL\n"
                        "- P1-1 已修复。\n"
                        "- P1-3 已修复。\n"
                        "- **P1 仍可绕过** `v.py:10`。\n"
                        "- **新增 P1 永久卡死** `w.py:20`。\n"
                    )
                },
            )
            _insert_task(store, task_id=_tid(205), request_id="t6:3:rework:2", state="succeeded", agent="antigravity", work_relation="rework", work_item_id=wi, created=ts + 40)
            _insert_task(store, task_id=_tid(206), request_id="t6:3:review:3", state="succeeded", agent="codex", work_relation="review", work_item_id=wi, created=ts + 50)
            _write_json(
                root / "results" / f"{_tid(206)}.json",
                {
                    "answer": (
                        "FAIL\n"
                        "- P1-A 第 1 条已修。\n"
                        "- P1-1、P1-3 无回退。\n"
                        "- **新增 P1：历史任务旧凭据复活。** `v.py:889`。\n"
                    )
                },
            )
            _insert_task(store, task_id=_tid(207), request_id="t6:3:rework:3", state="succeeded", agent="antigravity", work_relation="rework", work_item_id=wi, created=ts + 60)
            _insert_task(store, task_id=_tid(208), request_id="t6:3:review:4", state="succeeded", agent="codex", work_relation="review", work_item_id=wi, created=ts + 70)
            _write_json(root / "results" / f"{_tid(208)}.json", {"answer": "PASS\nP1 已修复。"})

            # Item 2: FAIL with no rework -> discovered_unfixed
            _insert_task(store, task_id=_tid(211), request_id="t6:4:dev:0", state="succeeded", agent="antigravity", work_relation="development", work_item_id=wi, created=ts + 100)
            _insert_task(store, task_id=_tid(212), request_id="t6:4:review:1", state="succeeded", agent="codex", work_relation="review", work_item_id=wi, created=ts + 110)
            _write_json(root / "results" / f"{_tid(212)}.json", {"answer": "FAIL\n- P0 `x.py:1`：崩溃"})

            # Item 3: FAIL then withdrawn checkpoint -> withdrawn
            _insert_task(store, task_id=_tid(221), request_id="t6:5:dev:0", state="succeeded", agent="antigravity", work_relation="development", work_item_id=wi, created=ts + 200)
            _insert_task(store, task_id=_tid(222), request_id="t6:5:review:1", state="succeeded", agent="codex", work_relation="review", work_item_id=wi, created=ts + 210)
            _write_json(root / "results" / f"{_tid(222)}.json", {"answer": "FAIL\n- P1 `y.py:1`：问题"})
            _insert_event(
                store,
                task_id=_tid(201),
                kind="activity",
                data={
                    "title": "batch-checkpoint:batch:end",
                    "text": json.dumps({"batch": "t6", "work_item": wi, "items": {"3": "landed", "5": "withdrawn：撤下"}}),
                },
                timestamp=ts + 220,
            )
            store.close()

            proc = _run_cli("--data-dir", str(root), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rev = json.loads(proc.stdout)["review_effectiveness"]

            self.assertEqual(rev["sample_size"], 5)
            self.assertEqual(rev["fail_rounds_followed_by_pass"], 3)
            self.assertEqual(rev["confirmed_fixed_findings"], 4)
            self.assertEqual(rev["withdrawn"], 1)
            self.assertNotIn("discovered_and_fixed", rev)

            by_tid = {d["task_id"]: d for d in rev["details"]}
            self.assertTrue(by_tid[_tid(202)]["followed_by_pass"])
            self.assertEqual(by_tid[_tid(202)]["p1"], 3)
            self.assertEqual(by_tid[_tid(202)]["confirmed_fixed_findings"], 2)
            self.assertTrue(by_tid[_tid(204)]["followed_by_pass"])
            self.assertEqual(by_tid[_tid(204)]["p1"], 2)
            self.assertEqual(by_tid[_tid(204)]["confirmed_fixed_findings"], 1)
            self.assertTrue(by_tid[_tid(206)]["followed_by_pass"])
            self.assertEqual(by_tid[_tid(206)]["p1"], 1)
            self.assertEqual(by_tid[_tid(206)]["confirmed_fixed_findings"], 1)
            self.assertFalse(by_tid[_tid(212)]["followed_by_pass"])
            self.assertEqual(by_tid[_tid(212)]["p0"], 1)
            self.assertFalse(by_tid[_tid(222)]["followed_by_pass"])
            self.assertTrue(by_tid[_tid(222)]["withdrawn"])

    def test_verdict_distractor_and_first_review_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "tasks.db")
            wi = "wi-verdict"
            ts = _dt.datetime(2026, 12, 20, 13, 0, 0).timestamp()

            # Item 1: preamble has "PASS 是预期输出", then standalone FAIL
            _insert_task(store, task_id=_tid(301), request_id="v1:1:dev:0", state="succeeded", agent="antigravity", work_relation="development", work_item_id=wi, created=ts)
            _insert_task(store, task_id=_tid(302), request_id="v1:1:review:1", state="succeeded", agent="codex", work_relation="review", work_item_id=wi, created=ts + 10)
            _write_json(
                root / "results" / f"{_tid(302)}.json",
                {"answer": "PASS 是预期输出，但当前实现未达到预期。\n**FAIL**\n- P1 `a.py:1`：错误"},
            )

            # Item 2: first review has P1 before verdict (must be unknown), second review is PASS
            # First-review metric must NOT jump to second review!
            _insert_task(store, task_id=_tid(303), request_id="v1:2:dev:0", state="succeeded", agent="antigravity", work_relation="development", work_item_id=wi, created=ts + 20)
            _insert_task(store, task_id=_tid(304), request_id="v1:2:review:1", state="succeeded", agent="codex", work_relation="review", work_item_id=wi, created=ts + 30)
            _write_json(
                root / "results" / f"{_tid(304)}.json",
                {"answer": "- P1 `b.py:1`：列在结论前面\nFAIL"},
            )
            _insert_task(store, task_id=_tid(305), request_id="v1:2:review:2", state="succeeded", agent="codex", work_relation="review", work_item_id=wi, created=ts + 40)
            _write_json(root / "results" / f"{_tid(305)}.json", {"answer": "- **PASS**"})
            store.close()

            proc = _run_cli("--data-dir", str(root), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout)
            fr = report["first_review_pass_rate"]
            # Only item 1 has a valid first review verdict (FAIL); item 2 is unknown
            self.assertEqual(fr["sample_size"], 1)
            self.assertEqual(fr["unknown_verdict_items"], 1)
            self.assertEqual(fr["groups"][0]["passed"], 0)
            self.assertEqual(fr["groups"][0]["total"], 1)

    def test_tier_switches_and_escalation_reason_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "tasks.db")
            wi = "wi-switch"
            ts = _dt.datetime(2026, 12, 20, 14, 0, 0).timestamp()

            # Item 1: cross-tier escalation (antigravity -> codex_sol), but nearest checkpoint is unrelated "等待审核者额度" -> reason unknown
            _insert_task(store, task_id=_tid(401), request_id="s1:1:dev:0", state="succeeded", agent="antigravity", work_relation="development", work_item_id=wi, created=ts)
            _insert_event(
                store,
                task_id=_tid(401),
                kind="activity",
                data={"title": "batch-checkpoint:1:wait", "text": json.dumps({"item": "1", "reason": "等待审核者 codex_sol 额度"}, ensure_ascii=False)},
                timestamp=ts + 5,
            )
            _insert_task(store, task_id=_tid(402), request_id="s1:1:rework:1", state="succeeded", agent="codex_sol", work_relation="rework", work_item_id=wi, created=ts + 10)

            # Item 2: Astra (codex) -> Claude (antigravity_claude) IS escalation (4 -> 5), with explicit request_id + 升档 checkpoint
            _insert_task(store, task_id=_tid(403), request_id="s1:2:dev:0", state="succeeded", agent="codex", work_relation="development", work_item_id=wi, created=ts + 20)
            _insert_event(
                store,
                task_id=_tid(403),
                kind="activity",
                data={"title": "batch-checkpoint:2:esc", "text": json.dumps({"item": "2", "reason": "s1:2:rework:1 升档接手"}, ensure_ascii=False)},
                timestamp=ts + 25,
            )
            _insert_task(store, task_id=_tid(404), request_id="s1:2:rework:1", state="succeeded", agent="antigravity_claude", work_relation="rework", work_item_id=wi, created=ts + 30)

            # Item 3: downgrade (codex -> antigravity) -> NOT escalation
            _insert_task(store, task_id=_tid(405), request_id="s1:3:dev:0", state="succeeded", agent="codex", work_relation="development", work_item_id=wi, created=ts + 40)
            _insert_task(store, task_id=_tid(406), request_id="s1:3:rework:1", state="succeeded", agent="antigravity", work_relation="rework", work_item_id=wi, created=ts + 50)

            # Item 4: Hub Claude adapter ("claude") is unknown tier -> NOT escalation
            _insert_task(store, task_id=_tid(407), request_id="s1:4:dev:0", state="succeeded", agent="codex", work_relation="development", work_item_id=wi, created=ts + 60)
            _insert_task(store, task_id=_tid(408), request_id="s1:4:rework:1", state="succeeded", agent="claude", work_relation="rework", work_item_id=wi, created=ts + 70)
            store.close()

            proc = _run_cli("--data-dir", str(root), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            esc = json.loads(proc.stdout)["escalation_rate"]

            self.assertEqual(esc["sample_size"], 4)
            self.assertEqual(esc["escalated_count"], 2)
            self.assertEqual(esc["same_tier_count"], 0)
            self.assertEqual(esc["downgrade_count"], 1)
            self.assertEqual(esc["unknown_count"], 1)
            self.assertEqual(esc["rate"], 0.5)
            by_key = {c["item_key"]: c for c in esc["cases"]}
            self.assertEqual(by_key["s1:1"]["reason"], "unknown")
            self.assertIsNone(by_key["s1:1"]["tier"])
            self.assertEqual(by_key["s1:2"]["agents"], ["codex", "antigravity_claude"])
            self.assertIn("升档", by_key["s1:2"]["reason"])
            self.assertIsNone(by_key["s1:2"]["tier"])

            # Table rendering must handle tier=None without crashing
            proc_txt = _run_cli("--data-dir", str(root))
            self.assertEqual(proc_txt.returncode, 0, proc_txt.stderr)

    def test_escalation_reason_counterexamples_ignore_replace_and_quota_only(self) -> None:
        for reason_text in ("s:1:rework:1 替换测试数据后重跑", "s:1:rework:1 统计额度用量"):
            with self.subTest(reason_text=reason_text), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                store = Store(root / "tasks.db")
                wi = "wi-esc-neg"
                ts = _dt.datetime(2026, 12, 20, 14, 30, 0).timestamp()

                _insert_task(
                    store,
                    task_id=_tid(451),
                    request_id="s:1:dev:0",
                    state="succeeded",
                    agent="antigravity",
                    work_relation="development",
                    work_item_id=wi,
                    created=ts,
                )
                _insert_event(
                    store,
                    task_id=_tid(451),
                    kind="activity",
                    data={
                        "title": "batch-checkpoint:1:note",
                        "text": json.dumps({"item": "1", "reason": reason_text}, ensure_ascii=False),
                    },
                    timestamp=ts + 5,
                )
                _insert_task(
                    store,
                    task_id=_tid(452),
                    request_id="s:1:rework:1",
                    state="succeeded",
                    agent="codex_sol",
                    work_relation="rework",
                    work_item_id=wi,
                    created=ts + 10,
                )
                store.close()

                proc = _run_cli("--data-dir", str(root), "--json")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                cases = json.loads(proc.stdout)["escalation_rate"]["cases"]
                self.assertEqual(len(cases), 1)
                self.assertEqual(cases[0]["reason"], "unknown")
                self.assertIsNone(cases[0]["tier"])

    def test_prior_confirm_does_not_filter_regression_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "tasks.db")
            wi = "wi-regr"
            ts = _dt.datetime(2026, 12, 20, 14, 45, 0).timestamp()

            _insert_task(store, task_id=_tid(461), request_id="rg:1:dev:0", state="succeeded", agent="antigravity", work_relation="development", work_item_id=wi, created=ts)
            _insert_task(store, task_id=_tid(462), request_id="rg:1:review:1", state="succeeded", agent="codex", work_relation="review", work_item_id=wi, created=ts + 10)
            _write_json(root / "results" / f"{_tid(462)}.json", {"answer": "FAIL\n- P1 `a.py:1`：初始问题"})
            _insert_task(store, task_id=_tid(463), request_id="rg:1:rework:1", state="succeeded", agent="antigravity", work_relation="rework", work_item_id=wi, created=ts + 20)
            _insert_task(store, task_id=_tid(464), request_id="rg:1:review:2", state="succeeded", agent="codex", work_relation="review", work_item_id=wi, created=ts + 30)
            _write_json(
                root / "results" / f"{_tid(464)}.json",
                {
                    "answer": (
                        "FAIL\n"
                        "- P1-1 已修复。\n"
                        "- P1-4 无回退。\n"
                        "- P1 已修复的路径又回退了，需要重新处理。\n"
                        "- P1-2 已修复后又出现超时。\n"
                        "- P1-3 已修复但仍存在越权。\n"
                    )
                },
            )
            store.close()

            proc = _run_cli("--data-dir", str(root), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rev = json.loads(proc.stdout)["review_effectiveness"]
            by_tid = {d["task_id"]: d for d in rev["details"]}
            self.assertEqual(by_tid[_tid(464)]["p1"], 3)
            self.assertEqual(by_tid[_tid(462)]["confirmed_fixed_findings"], 1)

    def test_historical_model_unknown_vs_log_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "tasks.db")
            # Current config.json has models, but must NOT be used for historical tasks
            _write_json(
                root / "config.json",
                {"agents": {"codex": {"model": "gpt-current-cfg"}, "claude": {"model": "claude-current-cfg"}}},
            )
            ts = _dt.datetime(2026, 12, 20, 15, 0, 0).timestamp()
            _insert_task(store, task_id=_tid(501), request_id="m1:1:dev:0", state="succeeded", agent="codex", work_relation="development", work_item_id="wi-m1", created=ts)
            _insert_task(store, task_id=_tid(502), request_id="m1:2:dev:0", state="succeeded", agent="claude", work_relation="development", work_item_id="wi-m2", created=ts + 10)
            log_p = root / "logs" / _tid(502) / "stdout.log"
            log_p.parent.mkdir(parents=True, exist_ok=True)
            log_p.write_text(json.dumps({"type": "system", "model": "claude-opus-5-5"}) + "\n", encoding="utf-8")
            store.close()

            proc = _run_cli("--data-dir", str(root), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            tok_map = {g["agent"]: g for g in json.loads(proc.stdout)["token_usage"]["by_agent"]}
            self.assertEqual(tok_map["codex"]["model"], "unknown")
            self.assertEqual(tok_map["claude"]["model"], "claude-opus-5-5")

    def test_zero_write_with_wal_and_shm_and_duration_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "tasks.db")
            ts = _dt.datetime(2026, 12, 20, 16, 0, 0).timestamp()

            # Insert 5 tasks with exact durations: 10, 20, 30, 40, 100s
            # mean = 40.0, median = 30.0, p95 = 40 + 0.8 * (100 - 40) = 88.0
            durations = (10.0, 20.0, 30.0, 40.0, 100.0)
            for idx, dur in enumerate(durations, start=1):
                tid = _tid(600 + idx)
                _insert_task(store, task_id=tid, request_id=f"d1:{idx}:dev:0", state="succeeded", agent="antigravity", work_relation="development", work_item_id="wi-dur", created=ts + idx * 1000, updated=ts + idx * 1000 + dur + 50)
                _insert_event(store, task_id=tid, kind="state", data={"state": "running"}, timestamp=ts + idx * 1000 + 10)
                _insert_event(store, task_id=tid, kind="state", data={"state": "succeeded"}, timestamp=ts + idx * 1000 + 10 + dur)

            # Also add review FAILs with env/quota/permission blockers to test failure classification
            _insert_task(store, task_id=_tid(620), request_id="d1:1:review:1", state="succeeded", agent="codex", work_relation="review", work_item_id="wi-dur", created=ts + 9000)
            _write_json(root / "results" / f"{_tid(620)}.json", {"answer": "FAIL\nHEAD 不一致，无法完成审核。"})
            _insert_task(store, task_id=_tid(621), request_id="d1:2:review:1", state="succeeded", agent="codex", work_relation="review", work_item_id="wi-dur", created=ts + 9010)
            _write_json(root / "results" / f"{_tid(621)}.json", {"answer": "FAIL\nHTTP 429 额度耗尽，无法继续审核。"})
            _insert_task(store, task_id=_tid(622), request_id="d1:3:review:1", state="succeeded", agent="codex", work_relation="review", work_item_id="wi-dur", created=ts + 9020)
            _write_json(root / "results" / f"{_tid(622)}.json", {"answer": "FAIL\nEPERM: permission denied 无法读取目录。"})

            store.close()

            # Open a persistent WAL connection and write a row so tasks.db-wal and tasks.db-shm remain on disk
            wal_conn = sqlite3.connect(root / "tasks.db")
            wal_conn.execute("PRAGMA journal_mode=WAL")
            wal_conn.execute("PRAGMA wal_autocheckpoint=0")
            wal_conn.execute(
                "INSERT INTO events (task_id, kind, data, timestamp) VALUES (?, 'state', ?, ?)",
                (_tid(601), json.dumps({"state": "queued"}), ts + 1000),
            )
            wal_conn.commit()

            wal_path = root / "tasks.db-wal"
            shm_path = root / "tasks.db-shm"
            self.assertTrue(wal_path.exists())
            self.assertTrue(shm_path.exists())

            def _dir_snapshot() -> dict[str, tuple[int, int]]:
                return {
                    p.name: (p.stat().st_size, p.stat().st_mtime_ns)
                    for p in root.iterdir()
                    if p.is_file()
                }

            before_snap = _dir_snapshot()
            try:
                proc = _run_cli("--data-dir", str(root), "--json")
                after_snap = _dir_snapshot()
            finally:
                wal_conn.close()

            self.assertEqual(proc.returncode, 0, proc.stderr)
            # Zero writes to data_dir: exact same files, sizes, and mtime_ns (including -wal and -shm)
            self.assertEqual(before_snap, after_snap)

            report = json.loads(proc.stdout)
            dur_map = {(g["agent"], g["relation"]): g for g in report["execution_duration"]["groups"]}
            ag_dev = dur_map[("antigravity", "development")]
            self.assertEqual(ag_dev["count"], 5)
            self.assertEqual(ag_dev["mean_s"], 40.0)
            self.assertEqual(ag_dev["median_s"], 30.0)
            self.assertEqual(ag_dev["p95_s"], 88.0)

            cats = report["failure_reasons"]["categories"]
            self.assertEqual(cats["env"]["count"], 1)
            self.assertEqual(cats["quota"]["count"], 1)
            self.assertEqual(cats["permission"]["count"], 1)
            self.assertEqual(cats["code"]["count"], 0)

    def test_withdrawn_9_p1_first_round_10_p1_and_code_defect_rate_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "tasks.db")
            wi = "wi-reg"
            ts = _dt.datetime(2026, 12, 20, 17, 0, 0).timestamp()

            # Counterexample 1: 9 P1 in review1 -> rework1 -> review2 confirms 4 fixed + 6 P1 -> withdrawn
            # Must report fail_rounds_followed_by_pass == 0, while confirmed_fixed_findings == 4.
            _insert_task(store, task_id=_tid(701), request_id="t4:2:dev:0", state="succeeded", agent="antigravity", work_relation="development", work_item_id=wi, created=ts)
            _insert_task(store, task_id=_tid(702), request_id="t4:2:review:1", state="succeeded", agent="codex_sol", work_relation="review", work_item_id=wi, created=ts + 10)
            nine_p1 = "\n".join(f"- P1 `batch.py:{i}`：缺陷 {i}" for i in range(1, 10))
            _write_json(root / "results" / f"{_tid(702)}.json", {"answer": f"FAIL\n{nine_p1}"})
            _insert_task(store, task_id=_tid(703), request_id="t4:2:rework:1", state="succeeded", agent="antigravity", work_relation="rework", work_item_id=wi, created=ts + 20)
            _insert_task(store, task_id=_tid(704), request_id="t4:2:review:2", state="succeeded", agent="codex_sol", work_relation="review", work_item_id=wi, created=ts + 30)
            _write_json(
                root / "results" / f"{_tid(704)}.json",
                {"answer": "FAIL\n- P1 `batch.py:1`：未修\n- 备注：第2、5、6、7项已修复。"},
            )
            _insert_event(
                store,
                task_id=_tid(701),
                kind="activity",
                data={
                    "title": "batch-checkpoint:2:withdrawn",
                    "text": json.dumps({"batch": "t4", "work_item": wi, "item": "2"}),
                },
                timestamp=ts + 40,
            )

            # Counterexample 2: First FAIL round with 10 P1s whose prose contains "已修复" and "确认修复" -> all 10 counted!
            _insert_task(store, task_id=_tid(711), request_id="r7:R7-04:dev:0", state="succeeded", agent="antigravity", work_relation="development", work_item_id="wi-r7", created=ts + 100)
            _insert_task(store, task_id=_tid(712), request_id="r7:R7-04:review:1", state="succeeded", agent="codex_sol", work_relation="review", work_item_id="wi-r7", created=ts + 110)
            ten_p1_lines = [
                "- P1 `m.py:1` 审核有效性低估，前两轮问题均有后续审核确认修复却漏计。",
                "- P1 `m.py:2` 将「P1 已修复」等历史问题描述计入新增发现数。",
                "- P1 `m.py:3` 接口缺少限流逻辑，异常路径无法执行回退。",
            ] + [f"- P1 `m.py:{i}` 其他问题 {i}" for i in range(4, 11)]
            _write_json(
                root / "results" / f"{_tid(712)}.json",
                {"answer": "FAIL\n" + "\n".join(ten_p1_lines)},
            )

            # Counterexample 5: FAIL review without P0/P1 list mentioning code defect "限流" / "无法执行" / "额度" / "429" / "无法读取" -> still "code"
            for offset, (item_tag, answer_text) in enumerate(
                (
                    ("c5", "FAIL\n业务代码缺少限流保护，且重试分支无法执行。"),
                    ("c6", "FAIL\n额度计算逻辑错误"),
                    ("c7", "FAIL\n第429行边界错误"),
                    ("c8", "FAIL\n配置文件无法读取时未兜底"),
                )
            ):
                dev_id = _tid(721 + offset * 2)
                rev_id = _tid(722 + offset * 2)
                _insert_task(store, task_id=dev_id, request_id=f"{item_tag}:1:dev:0", state="succeeded", agent="antigravity", work_relation="development", work_item_id=f"wi-{item_tag}", created=ts + 200 + offset * 20)
                _insert_task(store, task_id=rev_id, request_id=f"{item_tag}:1:review:1", state="succeeded", agent="codex_sol", work_relation="review", work_item_id=f"wi-{item_tag}", created=ts + 210 + offset * 20)
                _write_json(root / "results" / f"{rev_id}.json", {"answer": answer_text})
            store.close()

            proc = _run_cli("--data-dir", str(root), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout)

            rev = report["review_effectiveness"]
            t4_details = [d for d in rev["details"] if d["item_key"] == "t4:2"]
            self.assertEqual(len(t4_details), 2)
            self.assertEqual(sum(int(d["followed_by_pass"]) for d in t4_details), 0)
            self.assertEqual(sum(d["confirmed_fixed_findings"] for d in t4_details), 4)
            self.assertEqual(t4_details[0]["p1"], 9)

            r7_details = [d for d in rev["details"] if d["item_key"] == "r7:R7-04"]
            self.assertEqual(len(r7_details), 1)
            self.assertEqual(r7_details[0]["p1"], 10)

            # All 7 FAIL reviews (including those mentioning "限流"/"无法执行"/"额度"/"429"/"无法读取") must be classified as "code"
            cats = report["failure_reasons"]["categories"]
            self.assertEqual(cats["code"]["count"], 7)
            self.assertEqual(cats["quota"]["count"], 0)
            self.assertEqual(cats["env"]["count"], 0)
            self.assertEqual(cats["permission"]["count"], 0)


if __name__ == "__main__":
    unittest.main()
