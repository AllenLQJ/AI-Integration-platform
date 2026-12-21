"""Tests for scripts/route_metrics.py (read-only routing effectiveness metrics)."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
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

            # 1. First-review pass rate
            fr = report["first_review_pass_rate"]
            self.assertEqual(fr["sample_size"], 2)
            by_key = {(g["agent"], g["model"], g["tier"]): g for g in fr["groups"]}
            self.assertEqual(by_key[("antigravity", "gemini-4-neon", "普通")]["pass_rate"], 1.0)
            self.assertEqual(by_key[("antigravity", "gemini-4-neon", "核心")]["pass_rate"], 0.0)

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
            self.assertEqual(rev["discovered_and_fixed"], 1)
            self.assertEqual(rev["fix_rate"], 1.0)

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


if __name__ == "__main__":
    unittest.main()
