"""Read-only routing effectiveness metrics for Agent Hub.

Usage:
    python scripts/route_metrics.py [--data-dir ~/.agent-hub] [--since YYYY-MM-DD] [--work-item ID]... [--json]

Standard library only; does not import agent_hub and never modifies Hub data or config.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import os
import re
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any

UNKNOWN = "unknown"
MIN_SAMPLE_SIZE = 5
TERMINAL_STATES = frozenset({"succeeded", "failed", "timed_out", "interrupted", "cancelled"})
TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")

# Batch request_id patterns:
#   <batch>:<wave>:<item>:<dev|review|rework|continuation>:<round>
#   <batch>:<item>:<dev|review|rework|continuation>:<round>
#   <batch>:<dev|review|rework|continuation>:<round>
REQ_5PART_RE = re.compile(
    r"^([^:]+):([^:]+):([^:]+):(dev|review|rework|continuation):(\d+)$"
)
REQ_4PART_RE = re.compile(r"^([^:]+):([^:]+):(dev|review|rework|continuation):(\d+)$")
REQ_3PART_RE = re.compile(r"^([^:]+):(dev|review|rework|continuation):(\d+)$")

VERDICT_RE = re.compile(r"^(?:\*\*)?(PASS|FAIL)(?:\*\*)?(?:$|[：:\s（(])")
P01_RE = re.compile(
    r"^(?:[-*•]|\d+[.)]|#{1,4})?\s*(?:\*\*|\[)?(P[01])(?:-[A-Za-z0-9]+)?(?:\*\*|\])?(?=[\s：:—\-`(\[（]|$)"
)

QUOTA_PATTERNS = (
    "429",
    "quota",
    "usage limit",
    "rate limit",
    "too many requests",
    "额度",
    "限流",
    "resource exhausted",
    "capacity",
)
PERMISSION_PATTERNS = (
    "eperm",
    "eacces",
    "permission denied",
    "operation not permitted",
    "sandbox",
    "seatbelt",
    "权限",
    "沙箱",
    "forbidden",
    "unauthorized",
    "403",
    "401",
    "workspace_quarantine",
)
ENV_PATTERNS = (
    "timeout",
    "timed out",
    "timed_out",
    "超时",
    "中断",
    "interrupted",
    "enoent",
    "not found",
    "no such file",
    "找不到",
    "network",
    "socket",
    "tls",
    "connection",
    "econn",
    "dns",
    "进程树已停止",
    "服务重启",
    "delivery_unknown",
    "broken pipe",
    "sigterm",
    "sigkill",
    "退出码 143",
    "退出码 137",
    "reading additional input from stdin",
)
CODE_PATTERNS = (
    "test failed",
    "tests failed",
    "assertionerror",
    "syntaxerror",
    "traceback",
    "测试失败",
    "lint",
    "ruff",
    "pytest",
    "unittest",
)
ESCALATION_KEYWORDS = (
    "429",
    "quota",
    "额度",
    "升档",
    "改派",
    "切换",
    "换",
    "fallback",
    "escalat",
    "不可用",
    "无额度",
    "降级",
)


def _open_db_ro(data_dir: Path) -> sqlite3.Connection:
    db_path = data_dir / "tasks.db"
    if not db_path.exists():
        raise FileNotFoundError(f"tasks.db not found in {data_dir}")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _parse_since(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        day = _dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"无效日期格式 {value!r}，应为 YYYY-MM-DD") from exc
    return _dt.datetime(day.year, day.month, day.day, 0, 0, 0).timestamp()


def _load_models(data_dir: Path) -> dict[str, str]:
    cfg_path = data_dir / "config.json"
    if not cfg_path.exists():
        return {}
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    if not isinstance(cfg, dict):
        return {}
    agents = cfg.get("agents")
    if not isinstance(agents, dict):
        return {}
    models: dict[str, str] = {}
    for name, entry in agents.items():
        if isinstance(entry, dict):
            model = entry.get("model")
            if isinstance(model, str) and model.strip():
                models[name] = model.strip()
    return models


def _parse_request_id(request_id: str | None) -> tuple[str | None, str | None, str | None, int | None]:
    if not request_id:
        return None, None, None, None
    m = REQ_5PART_RE.match(request_id)
    if m:
        return m.group(1), m.group(3), m.group(4), int(m.group(5))
    m = REQ_4PART_RE.match(request_id)
    if m:
        return m.group(1), m.group(2), m.group(3), int(m.group(4))
    m = REQ_3PART_RE.match(request_id)
    if m:
        return m.group(1), m.group(1), m.group(2), int(m.group(3))
    return None, None, None, None


def _normalize_tier(raw: Any) -> str:
    if not isinstance(raw, str):
        return UNKNOWN
    text = raw.strip()
    if not text:
        return UNKNOWN
    lower = text.lower()
    if "小改动" in text or "small" in lower or "trivial" in lower:
        return "小改动"
    if "核心" in text or "core" in lower or "critical" in lower or "high" in lower:
        return "核心"
    if "普通" in text or "normal" in lower or "medium" in lower or "standard" in lower:
        return "普通"
    return UNKNOWN


def _load_result_json(data_dir: Path, task_id: str, inline_result: Any) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    if isinstance(inline_result, dict):
        merged.update(inline_result)
    candidates: list[Path] = []
    if TASK_ID_RE.fullmatch(task_id):
        candidates.append(data_dir / "results" / f"{task_id}.json")
    raw_path = merged.get("path")
    if isinstance(raw_path, str) and raw_path:
        p = Path(raw_path)
        if not p.is_absolute():
            p = data_dir / p
        candidates.append(p)
    for path in candidates:
        try:
            if path.is_file():
                loaded = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, dict):
                    merged.update(loaded)
                    break
        except (OSError, ValueError):
            continue
    return merged


def _int_or_none(val: Any) -> int | None:
    if type(val) is int and val >= 0:
        return val
    return None


def _normalize_usage_dict(raw: dict[str, Any]) -> dict[str, int | None] | None:
    inp = _int_or_none(raw.get("input_tokens"))
    if inp is None:
        inp = _int_or_none(raw.get("inputTokens"))

    cached = _int_or_none(raw.get("cached_input_tokens"))
    if cached is None:
        cached = _int_or_none(raw.get("cache_read_tokens"))
    if cached is None:
        cached = _int_or_none(raw.get("cache_read_input_tokens"))
    if cached is None:
        cached = _int_or_none(raw.get("cacheReadTokens"))

    out = _int_or_none(raw.get("output_tokens"))
    if out is None:
        out = _int_or_none(raw.get("outputTokens"))

    reasoning = _int_or_none(raw.get("reasoning_output_tokens"))
    if reasoning is None:
        reasoning = _int_or_none(raw.get("thinking_tokens"))
    if reasoning is None:
        reasoning = _int_or_none(raw.get("reasoningTokens"))
    if reasoning is None and isinstance(raw.get("output_tokens_details"), dict):
        reasoning = _int_or_none(raw["output_tokens_details"].get("thinking_tokens"))

    if inp is None and out is None and cached is None and reasoning is None:
        return None
    return {
        "input": inp,
        "cached_input": cached,
        "output": out,
        "reasoning": reasoning,
    }


def _extract_usage(
    data_dir: Path, task_id: str, result_json: dict[str, Any]
) -> dict[str, int | None] | None:
    res_usage = result_json.get("usage")
    if isinstance(res_usage, dict):
        norm = _normalize_usage_dict(res_usage)
        if norm is not None:
            return norm

    if not TASK_ID_RE.fullmatch(task_id):
        return None
    log_path = data_dir / "logs" / task_id / "stdout.log"
    if not log_path.is_file():
        return None

    totals: dict[str, int | None] = {
        "input": None,
        "cached_input": None,
        "output": None,
        "reasoning": None,
    }
    found = False
    try:
        with log_path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if "usage" not in line:
                    continue
                try:
                    ev = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(ev, dict) or not isinstance(ev.get("usage"), dict):
                    continue
                if ev.get("type") not in ("turn.completed", "result"):
                    continue
                norm = _normalize_usage_dict(ev["usage"])
                if norm is None:
                    continue
                found = True
                for key, val in norm.items():
                    if val is not None:
                        totals[key] = (totals[key] or 0) + val
    except OSError:
        return None
    return totals if found else None


def _parse_verdict(answer: str) -> str:
    if not isinstance(answer, str) or not answer.strip():
        return UNKNOWN
    lines = [ln.strip() for ln in answer.splitlines() if ln.strip()]
    if not lines:
        return UNKNOWN
    # Check first non-empty line first.
    m = VERDICT_RE.match(lines[0])
    if m:
        return m.group(1)
    # Codex adapters often prepend 1-2 progress/preamble lines before a standalone PASS/FAIL line.
    for ln in lines[1:]:
        m = VERDICT_RE.match(ln)
        if m:
            return m.group(1)
    return UNKNOWN


def _count_p0_p1(answer: str) -> tuple[int, int]:
    if not isinstance(answer, str) or not answer:
        return 0, 0
    p0 = 0
    p1 = 0
    for raw_line in answer.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = P01_RE.match(line)
        if not m:
            continue
        if m.group(1) == "P0":
            p0 += 1
        else:
            p1 += 1
    return p0, p1


def _classify_failure(task: dict[str, Any], result_json: dict[str, Any], verdict: str) -> str:
    state = task["state"]
    if state == "succeeded" and verdict == "FAIL":
        return "code"

    parts = [
        str(task.get("error") or ""),
        str(result_json.get("error") or ""),
        str(result_json.get("error_code") or ""),
        str(result_json.get("warning") or ""),
        str(result_json.get("workspace_quarantine_reason") or ""),
    ]
    blob = " ".join(parts).lower()

    if any(pat in blob for pat in QUOTA_PATTERNS):
        return "quota"
    if any(pat in blob for pat in PERMISSION_PATTERNS):
        return "permission"
    if state in ("timed_out", "interrupted", "cancelled") or any(
        pat in blob for pat in ENV_PATTERNS
    ):
        return "env"
    if any(pat in blob for pat in CODE_PATTERNS):
        return "code"
    return UNKNOWN


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (len(sorted_vals) - 1) * pct
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (rank - lo)


def _load_checkpoints(
    conn: sqlite3.Connection, task_to_wi: dict[str, str | None]
) -> dict[str, Any]:
    tier_by_batch_item: dict[tuple[str, str], str] = {}
    tier_by_wi_item: dict[tuple[str, str], str] = {}
    tier_by_task: dict[str, str] = {}
    landed_batch_items: set[tuple[str, str]] = set()
    landed_wi_items: set[tuple[str, str]] = set()
    checkpoints_by_wi: dict[str, list[dict[str, Any]]] = defaultdict(list)

    if not _table_exists(conn, "events"):
        return {
            "tier_by_batch_item": tier_by_batch_item,
            "tier_by_wi_item": tier_by_wi_item,
            "tier_by_task": tier_by_task,
            "landed_batch_items": landed_batch_items,
            "landed_wi_items": landed_wi_items,
            "checkpoints_by_wi": checkpoints_by_wi,
        }

    rows = conn.execute(
        "SELECT task_id, data, timestamp FROM events WHERE kind = 'activity' ORDER BY seq ASC"
    ).fetchall()

    for row in rows:
        try:
            ev_data = json.loads(row["data"])
        except (TypeError, ValueError):
            continue
        if not isinstance(ev_data, dict):
            continue
        title = ev_data.get("title")
        if not isinstance(title, str) or not title.startswith("batch-checkpoint:"):
            continue
        raw_text = ev_data.get("text")
        text_obj: dict[str, Any] | None = None
        if isinstance(raw_text, str):
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    text_obj = parsed
            except ValueError:
                text_obj = None
        elif isinstance(raw_text, dict):
            text_obj = raw_text

        task_id = row["task_id"]
        wi = (text_obj.get("work_item") if text_obj else None) or task_to_wi.get(task_id)
        batch = text_obj.get("batch") if text_obj else None
        if isinstance(wi, str) and wi:
            checkpoints_by_wi[wi].append(
                {
                    "title": title,
                    "text": raw_text if isinstance(raw_text, str) else json.dumps(raw_text, ensure_ascii=False),
                    "obj": text_obj,
                    "timestamp": row["timestamp"],
                }
            )

        if not text_obj:
            continue

        # Extract tier from items[].risk / items[].tier
        items_field = text_obj.get("items")
        if isinstance(items_field, list):
            for entry in items_field:
                if not isinstance(entry, dict):
                    continue
                item_id = entry.get("id")
                if item_id is None:
                    continue
                item_str = str(item_id)
                tier = _normalize_tier(entry.get("risk") or entry.get("tier"))
                if tier != UNKNOWN:
                    if isinstance(batch, str) and batch:
                        tier_by_batch_item[(batch, item_str)] = tier
                    if isinstance(wi, str) and wi:
                        tier_by_wi_item[(wi, item_str)] = tier
        elif isinstance(items_field, dict):
            # e.g. batch:end {"items": {"1": "landed ...", "3": "withdrawn ..."}}
            # or manifest {"items": {"1": "核心：...", "2": "普通：..."}}
            for k, v in items_field.items():
                if not isinstance(v, str):
                    continue
                if "landed" in v.lower() or "integrated" in v.lower():
                    if isinstance(batch, str) and batch:
                        landed_batch_items.add((batch, str(k)))
                    if isinstance(wi, str) and wi:
                        landed_wi_items.add((wi, str(k)))
                tier = _normalize_tier(v)
                if tier != UNKNOWN:
                    if isinstance(batch, str) and batch:
                        tier_by_batch_item.setdefault((batch, str(k)), tier)
                    if isinstance(wi, str) and wi:
                        tier_by_wi_item.setdefault((wi, str(k)), tier)

        # Extract tier from tiers dict (e.g. trial-1 manifest: {"C": "核心：...", "A": "普通功能：..."})
        tiers_field = text_obj.get("tiers")
        if isinstance(tiers_field, dict):
            for k, v in tiers_field.items():
                tier = _normalize_tier(v)
                if tier != UNKNOWN:
                    if isinstance(batch, str) and batch:
                        tier_by_batch_item[(batch, str(k))] = tier
                    if isinstance(wi, str) and wi:
                        tier_by_wi_item[(wi, str(k))] = tier

        # Check landed/integrated checkpoint title: batch-checkpoint:<item>:landed
        parts = title.split(":")
        if len(parts) >= 3 and parts[-1] in ("landed", "integrated"):
            item_str = str(text_obj.get("item") or parts[1])
            if isinstance(batch, str) and batch:
                landed_batch_items.add((batch, item_str))
            if isinstance(wi, str) and wi:
                landed_wi_items.add((wi, item_str))

        # Check task mapping inside manifest
        tasks_map = text_obj.get("tasks")
        if isinstance(tasks_map, dict) and isinstance(items_field, list):
            item_tier_local = {
                str(e["id"]): _normalize_tier(e.get("risk") or e.get("tier"))
                for e in items_field
                if isinstance(e, dict) and "id" in e
            }
            for req_or_item, tid in tasks_map.items():
                if isinstance(tid, str):
                    t_tier = item_tier_local.get(str(req_or_item), UNKNOWN)
                    if t_tier != UNKNOWN:
                        tier_by_task[tid] = t_tier

    return {
        "tier_by_batch_item": tier_by_batch_item,
        "tier_by_wi_item": tier_by_wi_item,
        "tier_by_task": tier_by_task,
        "landed_batch_items": landed_batch_items,
        "landed_wi_items": landed_wi_items,
        "checkpoints_by_wi": checkpoints_by_wi,
    }


def _find_escalation_reason(
    checkpoints: list[dict[str, Any]], item_id: str | None, task_ids: set[str]
) -> str:
    for ckpt in checkpoints:
        text = ckpt.get("text") or ""
        title = ckpt.get("title") or ""
        obj = ckpt.get("obj")
        relevant = False
        if item_id and (f":{item_id}:" in title or (isinstance(obj, dict) and str(obj.get("item")) == item_id)):
            relevant = True
        if any(tid[:8] in text for tid in task_ids):
            relevant = True
        if not relevant and item_id is not None:
            continue
        lower = text.lower()
        if any(kw in lower for kw in ESCALATION_KEYWORDS):
            if isinstance(obj, dict):
                for field in ("reason", "note", "user_decision", "escalation_reason"):
                    val = obj.get(field)
                    if isinstance(val, str) and val.strip():
                        return val.strip()[:120]
                    if isinstance(val, dict):
                        return json.dumps(val, ensure_ascii=False)[:120]
            return f"{title}: {text[:100]}"
    return UNKNOWN


def _build_recommendations(report: dict[str, Any]) -> list[dict[str, Any]]:
    recs: list[dict[str, Any]] = []
    insufficient_notes: list[str] = []

    # Rule 1: Compare first-review pass rate across executors within the same tier.
    by_tier: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for grp in report["first_review_pass_rate"]["groups"]:
        if grp["agent"] == UNKNOWN:
            continue
        by_tier[grp["tier"]].append(grp)

    for tier, groups in sorted(by_tier.items()):
        small = [g for g in groups if g["total"] < MIN_SAMPLE_SIZE]
        large = [g for g in groups if g["total"] >= MIN_SAMPLE_SIZE]
        if small:
            labels = ", ".join(f"{g['agent']}(n={g['total']})" for g in small)
            insufficient_notes.append(f"首审通过率[{tier}] {labels}")
            # Prompt rule: if any group has sample size < 5, do not suggest adjustment for that comparison.
            continue
        if len(large) >= 2:
            best = max(large, key=lambda g: g["pass_rate"])
            for g in large:
                if g is best:
                    continue
                gap = best["pass_rate"] - g["pass_rate"]
                if gap >= 0.25:
                    recs.append(
                        {
                            "scope": f"first_review_pass_rate:{tier}",
                            "sample_size": g["total"],
                            "action": "adjust",
                            "message": (
                                f"档位「{tier}」中 {g['agent']} 首审通过率 {g['pass_rate']:.0%} (n={g['total']}) "
                                f"显著低于同档 {best['agent']} 的 {best['pass_rate']:.0%} (n={best['total']})，"
                                f"建议评估将「{tier}」默认路由向 {best['agent']} 倾斜。"
                            ),
                        }
                    )

    # Rule 2: High average rework count in a tier (when n >= 5).
    for tier in ("普通", "核心"):
        info = report["avg_rework_count"]["by_tier"].get(tier)
        if not info or info["items"] == 0:
            continue
        if info["items"] < MIN_SAMPLE_SIZE:
            insufficient_notes.append(f"平均返工[{tier}](n={info['items']})")
        elif info["avg_reworks"] >= 1.5:
            recs.append(
                {
                    "scope": f"avg_rework:{tier}",
                    "sample_size": info["items"],
                    "action": "adjust",
                    "message": (
                        f"档位「{tier}」平均返工 {info['avg_reworks']:.2f} 次 (n={info['items']})，"
                        f"建议检查前置约束或适当提高初始执行器档位。"
                    ),
                }
            )

    # Rule 3: High quota failure share (when n >= 5).
    fail_total = report["failure_reasons"]["sample_size"]
    quota_cnt = report["failure_reasons"]["categories"]["quota"]["count"]
    if fail_total > 0 and fail_total < MIN_SAMPLE_SIZE:
        insufficient_notes.append(f"失败原因分布(n={fail_total})")
    elif fail_total >= MIN_SAMPLE_SIZE and quota_cnt / fail_total >= 0.30:
        recs.append(
            {
                "scope": "failure_reasons:quota",
                "sample_size": fail_total,
                "action": "adjust",
                "message": (
                    f"额度类失败占比 {quota_cnt}/{fail_total} ({quota_cnt / fail_total:.0%}, n={fail_total})，"
                    f"建议为高频 429 执行器配置降级/备选路由。"
                ),
            }
        )

    if insufficient_notes:
        recs.append(
            {
                "scope": "sample_size_guard",
                "sample_size": report["meta"]["total_items"],
                "action": "hold",
                "message": f"样本不足，不建议调整（样本数 < {MIN_SAMPLE_SIZE} 的分组：{'; '.join(insufficient_notes)}）。",
            }
        )
    elif not recs:
        if report["meta"]["total_items"] < MIN_SAMPLE_SIZE:
            recs.append(
                {
                    "scope": "overall",
                    "sample_size": report["meta"]["total_items"],
                    "action": "hold",
                    "message": f"样本不足，不建议调整（总条目数 n={report['meta']['total_items']} < {MIN_SAMPLE_SIZE}）。",
                }
            )
        else:
            recs.append(
                {
                    "scope": "overall",
                    "sample_size": report["meta"]["total_items"],
                    "action": "keep",
                    "message": f"当前各达标分组未发现显著异常（总条目数 n={report['meta']['total_items']}），暂维持现有路由。",
                }
            )
    return recs


def analyze(
    data_dir: Path,
    *,
    since: str | None = None,
    work_items: list[str] | None = None,
) -> dict[str, Any]:
    since_ts = _parse_since(since)
    wi_filter = set(work_items) if work_items else None
    models = _load_models(data_dir)

    with closing(_open_db_ro(data_dir)) as conn:
        # Load work_item_members mapping if table exists.
        member_wi: dict[str, str] = {}
        member_rel: dict[str, str] = {}
        if _table_exists(conn, "work_item_members"):
            for r in conn.execute(
                "SELECT task_id, work_item_id, relation FROM work_item_members"
            ):
                if r["work_item_id"]:
                    member_wi[r["task_id"]] = r["work_item_id"]
                if r["relation"]:
                    member_rel[r["task_id"]] = r["relation"]

        # Load all tasks first so checkpoint->work_item mapping is complete, then filter.
        raw_rows = conn.execute(
            "SELECT id, request_id, state, data, created, updated FROM tasks ORDER BY created ASC"
        ).fetchall()

        task_to_wi: dict[str, str | None] = {}
        parsed_tasks: list[dict[str, Any]] = []
        for row in raw_rows:
            try:
                data = json.loads(row["data"])
            except (TypeError, ValueError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            tid = row["id"]
            wi = data.get("work_item_id") or member_wi.get(tid)
            task_to_wi[tid] = wi

            if since_ts is not None and (row["created"] is None or row["created"] < since_ts):
                continue
            if wi_filter is not None and wi not in wi_filter:
                continue

            req_id = row["request_id"] or data.get("request_id") or ""
            batch, item_id, req_role, req_round = _parse_request_id(req_id)
            relation = data.get("work_relation") or member_rel.get(tid) or UNKNOWN
            agent = data.get("agent") or UNKNOWN
            model = models.get(agent, UNKNOWN)

            is_review = relation == "review" or req_role == "review"
            is_rework = (
                relation == "rework"
                or req_role == "rework"
                or ("-rework-" in req_id.lower())
            )
            is_dev = (
                (relation == "development" and not is_review and not is_rework)
                or req_role == "dev"
            )

            if batch and item_id:
                item_key = f"{batch}:{item_id}"
            elif wi:
                item_key = f"wi:{wi}"
            else:
                item_key = f"task:{tid}"

            result_json = _load_result_json(data_dir, tid, data.get("result"))
            answer = result_json.get("answer")
            if not isinstance(answer, str):
                answer = ""
            verdict = _parse_verdict(answer) if is_review and row["state"] == "succeeded" else UNKNOWN
            usage = _extract_usage(data_dir, tid, result_json)

            parsed_tasks.append(
                {
                    "id": tid,
                    "request_id": req_id,
                    "state": row["state"] or UNKNOWN,
                    "agent": agent,
                    "model": model,
                    "mode": data.get("mode") or UNKNOWN,
                    "relation": relation,
                    "work_item_id": wi,
                    "batch": batch,
                    "item_id": item_id,
                    "item_key": item_key,
                    "req_role": req_role,
                    "req_round": req_round,
                    "is_review": is_review,
                    "is_rework": is_rework,
                    "is_dev": is_dev,
                    "created": row["created"],
                    "updated": row["updated"],
                    "error": data.get("error"),
                    "result_json": result_json,
                    "answer": answer,
                    "verdict": verdict,
                    "usage": usage,
                }
            )

        # Load state events for filtered tasks.
        state_events: dict[str, list[tuple[str, float]]] = defaultdict(list)
        if parsed_tasks and _table_exists(conn, "events"):
            task_ids = {t["id"] for t in parsed_tasks}
            for ev in conn.execute(
                "SELECT task_id, data, timestamp FROM events WHERE kind = 'state' ORDER BY seq ASC"
            ):
                if ev["task_id"] not in task_ids:
                    continue
                try:
                    ed = json.loads(ev["data"])
                except (TypeError, ValueError):
                    continue
                st = ed.get("state") if isinstance(ed, dict) else None
                if isinstance(st, str) and ev["timestamp"] is not None:
                    state_events[ev["task_id"]].append((st, float(ev["timestamp"])))

        ckpts = _load_checkpoints(conn, task_to_wi)

    # Group tasks by item_key.
    items_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in parsed_tasks:
        items_map[t["item_key"]].append(t)

    # Resolve tier per item.
    item_tier: dict[str, str] = {}
    for ikey, tasks in items_map.items():
        tier = UNKNOWN
        for t in tasks:
            if t["id"] in ckpts["tier_by_task"]:
                tier = ckpts["tier_by_task"][t["id"]]
                break
            if t["batch"] and t["item_id"]:
                found = ckpts["tier_by_batch_item"].get((t["batch"], t["item_id"]))
                if found:
                    tier = found
                    break
            if t["work_item_id"] and t["item_id"]:
                found = ckpts["tier_by_wi_item"].get((t["work_item_id"], t["item_id"]))
                if found:
                    tier = found
                    break
        item_tier[ikey] = tier

    # Metric 1: First-review pass rate grouped by (author_agent, author_model, tier).
    fr_groups: dict[tuple[str, str, str], dict[str, int]] = defaultdict(
        lambda: {"passed": 0, "total": 0}
    )
    fr_total_items = 0
    fr_unknown_verdict_items = 0
    for ikey, tasks in items_map.items():
        reviews = [t for t in tasks if t["is_review"]]
        if not reviews:
            continue
        verdict_reviews = [t for t in reviews if t["verdict"] in ("PASS", "FAIL")]
        if not verdict_reviews:
            fr_unknown_verdict_items += 1
            continue
        first_rev = verdict_reviews[0]
        dev_tasks = [t for t in tasks if t["is_dev"]]
        author_agent = dev_tasks[0]["agent"] if dev_tasks else UNKNOWN
        author_model = models.get(author_agent, UNKNOWN) if author_agent != UNKNOWN else UNKNOWN
        tier = item_tier[ikey]
        grp = fr_groups[(author_agent, author_model, tier)]
        grp["total"] += 1
        fr_total_items += 1
        if first_rev["verdict"] == "PASS":
            grp["passed"] += 1

    first_review_groups = [
        {
            "agent": ag,
            "model": md,
            "tier": tr,
            "passed": stats["passed"],
            "total": stats["total"],
            "pass_rate": round(stats["passed"] / stats["total"], 4),
        }
        for (ag, md, tr), stats in sorted(fr_groups.items())
    ]

    # Metric 2: Average rework count per item, distinguishing 普通 / 核心 (and 小改动 / unknown / all).
    rework_by_tier: dict[str, dict[str, Any]] = {
        k: {"items": 0, "total_reworks": 0, "avg_reworks": None}
        for k in ("小改动", "普通", "核心", UNKNOWN, "all")
    }
    dev_item_keys: list[str] = []
    for ikey, tasks in items_map.items():
        has_dev_or_rework = any(t["is_dev"] or t["is_rework"] for t in tasks)
        if not has_dev_or_rework:
            continue
        dev_item_keys.append(ikey)
        rework_cnt = sum(1 for t in tasks if t["is_rework"])
        tier = item_tier[ikey]
        for bucket in (tier, "all"):
            rework_by_tier[bucket]["items"] += 1
            rework_by_tier[bucket]["total_reworks"] += rework_cnt
    for bucket in rework_by_tier.values():
        if bucket["items"] > 0:
            bucket["avg_reworks"] = round(bucket["total_reworks"] / bucket["items"], 4)

    # Metric 3: Escalation rate (executor change across dev/rework tasks of the same item).
    escalation_cases: list[dict[str, Any]] = []
    for ikey in dev_item_keys:
        tasks = items_map[ikey]
        exec_tasks = [t for t in tasks if t["is_dev"] or t["is_rework"]]
        agents_seq: list[str] = []
        for t in exec_tasks:
            if not agents_seq or agents_seq[-1] != t["agent"]:
                agents_seq.append(t["agent"])
        if len(agents_seq) <= 1:
            continue

        wi = next((t["work_item_id"] for t in tasks if t["work_item_id"]), None)
        batch = next((t["batch"] for t in tasks if t["batch"]), None)
        item_id = next((t["item_id"] for t in tasks if t["item_id"]), None)
        tids = {t["id"] for t in tasks}
        reason = _find_escalation_reason(
            ckpts["checkpoints_by_wi"].get(wi, []) if wi else [], item_id, tids
        )
        rev_verdicts = [t["verdict"] for t in tasks if t["is_review"] and t["verdict"] in ("PASS", "FAIL")]
        last_verdict = rev_verdicts[-1] if rev_verdicts else None
        is_landed = (
            (batch is not None and item_id is not None and (batch, item_id) in ckpts["landed_batch_items"])
            or (wi is not None and item_id is not None and (wi, item_id) in ckpts["landed_wi_items"])
        )
        if last_verdict == "PASS" and is_landed:
            outcome = "PASS/landed"
        elif last_verdict == "PASS":
            outcome = "PASS"
        elif is_landed:
            outcome = "landed"
        elif last_verdict == "FAIL":
            outcome = "FAIL"
        else:
            outcome = UNKNOWN

        escalation_cases.append(
            {
                "item_key": ikey,
                "tier": item_tier[ikey],
                "agents": agents_seq,
                "reason": reason,
                "outcome": outcome,
            }
        )

    esc_denom = len(dev_item_keys)
    esc_rate = round(len(escalation_cases) / esc_denom, 4) if esc_denom > 0 else None

    # Metric 4: Execution duration by (agent, relation).
    dur_buckets: dict[tuple[str, str], list[tuple[float, str]]] = defaultdict(list)
    excluded_non_terminal = 0
    for t in parsed_tasks:
        evs = state_events.get(t["id"], [])
        running_ts = next((ts for st, ts in evs if st == "running"), None)
        terminal_ts = None
        if running_ts is not None:
            term_after = [ts for st, ts in evs if st in TERMINAL_STATES and ts >= running_ts]
            if term_after:
                terminal_ts = term_after[-1]
        if running_ts is not None and terminal_ts is not None:
            dur_buckets[(t["agent"], t["relation"])].append(
                (terminal_ts - running_ts, "running->terminal")
            )
        elif (
            t["state"] in TERMINAL_STATES
            and t["created"] is not None
            and t["updated"] is not None
            and t["updated"] >= t["created"]
        ):
            dur_buckets[(t["agent"], t["relation"])].append(
                (float(t["updated"]) - float(t["created"]), "created->updated")
            )
        else:
            excluded_non_terminal += 1

    duration_groups: list[dict[str, Any]] = []
    dur_total_samples = 0
    for (ag, rel), pairs in sorted(dur_buckets.items()):
        vals = sorted(v for v, _ in pairs)
        src_counts = Counter(src for _, src in pairs)
        dur_total_samples += len(vals)
        duration_groups.append(
            {
                "agent": ag,
                "relation": rel,
                "count": len(vals),
                "mean_s": round(statistics.fmean(vals), 2),
                "median_s": round(statistics.median(vals), 2),
                "p95_s": round(_percentile(vals, 0.95), 2),
                "sources": dict(sorted(src_counts.items())),
            }
        )

    # Metric 5: Token usage by agent.
    tok_groups: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "total_tasks": 0,
            "covered_tasks": 0,
            "input": None,
            "cached_input": None,
            "output": None,
            "reasoning": None,
        }
    )
    for t in parsed_tasks:
        g = tok_groups[t["agent"]]
        g["total_tasks"] += 1
        usage = t["usage"]
        if usage is not None:
            g["covered_tasks"] += 1
            for field in ("input", "cached_input", "output", "reasoning"):
                val = usage.get(field)
                if val is not None:
                    g[field] = (g[field] or 0) + val

    token_by_agent = [
        {
            "agent": ag,
            "model": models.get(ag, UNKNOWN),
            "covered_tasks": g["covered_tasks"],
            "total_tasks": g["total_tasks"],
            "coverage_rate": round(g["covered_tasks"] / g["total_tasks"], 4)
            if g["total_tasks"] > 0
            else 0.0,
            "input": g["input"],
            "cached_input": g["cached_input"],
            "output": g["output"],
            "reasoning": g["reasoning"],
        }
        for ag, g in sorted(tok_groups.items())
    ]

    # Metric 6: Failure reasons (terminal non-succeeded tasks + FAIL reviews).
    fail_cats: dict[str, dict[str, Any]] = {
        k: {"count": 0, "ratio": 0.0, "sample_task_ids": []}
        for k in ("quota", "env", "permission", "code", UNKNOWN)
    }
    fail_total = 0
    for t in parsed_tasks:
        is_non_succeeded = t["state"] in TERMINAL_STATES and t["state"] != "succeeded"
        is_fail_review = t["state"] == "succeeded" and t["is_review"] and t["verdict"] == "FAIL"
        if not (is_non_succeeded or is_fail_review):
            continue
        cat = _classify_failure(t, t["result_json"], t["verdict"])
        fail_total += 1
        entry = fail_cats[cat]
        entry["count"] += 1
        if len(entry["sample_task_ids"]) < 5:
            entry["sample_task_ids"].append(t["id"])
    if fail_total > 0:
        for entry in fail_cats.values():
            entry["ratio"] = round(entry["count"] / fail_total, 4)

    # Metric 7: Review effectiveness (FAIL reviews: P0/P1 count + rework & next review PASS).
    fail_review_details: list[dict[str, Any]] = []
    by_reviewer: dict[str, dict[str, int]] = defaultdict(
        lambda: {"fail_reviews": 0, "p0": 0, "p1": 0, "with_rework": 0, "discovered_and_fixed": 0}
    )
    for ikey, tasks in items_map.items():
        for idx, t in enumerate(tasks):
            if not (t["is_review"] and t["state"] == "succeeded" and t["verdict"] == "FAIL"):
                continue
            p0, p1 = _count_p0_p1(t["answer"])
            subsequent = tasks[idx + 1 :]
            next_review_idx = next(
                (i for i, st in enumerate(subsequent) if st["is_review"] and st["verdict"] in ("PASS", "FAIL")),
                None,
            )
            between = subsequent[:next_review_idx] if next_review_idx is not None else subsequent
            has_rework = any(st["is_rework"] for st in between)
            next_pass = (
                next_review_idx is not None and subsequent[next_review_idx]["verdict"] == "PASS"
            )
            fixed = has_rework and next_pass

            fail_review_details.append(
                {
                    "task_id": t["id"],
                    "item_key": ikey,
                    "reviewer": t["agent"],
                    "p0": p0,
                    "p1": p1,
                    "has_rework": has_rework,
                    "next_review_pass": next_pass,
                    "discovered_and_fixed": fixed,
                }
            )
            rv = by_reviewer[t["agent"]]
            rv["fail_reviews"] += 1
            rv["p0"] += p0
            rv["p1"] += p1
            rv["with_rework"] += int(has_rework)
            rv["discovered_and_fixed"] += int(fixed)

    rev_fail_cnt = len(fail_review_details)
    total_p0 = sum(d["p0"] for d in fail_review_details)
    total_p1 = sum(d["p1"] for d in fail_review_details)
    with_rework_cnt = sum(int(d["has_rework"]) for d in fail_review_details)
    fixed_cnt = sum(int(d["discovered_and_fixed"]) for d in fail_review_details)

    report: dict[str, Any] = {
        "meta": {
            "data_dir": str(data_dir),
            "since": since,
            "work_items": work_items or [],
            "total_tasks": len(parsed_tasks),
            "total_items": len(items_map),
            "min_sample_size": MIN_SAMPLE_SIZE,
        },
        "first_review_pass_rate": {
            "denominator": "有明确首审结论(PASS/FAIL)的条目数（按开发执行器/模型/档位分组）",
            "sample_size": fr_total_items,
            "unknown_verdict_items": fr_unknown_verdict_items,
            "groups": first_review_groups,
        },
        "avg_rework_count": {
            "denominator": "含开发或返工任务的条目数",
            "sample_size": len(dev_item_keys),
            "by_tier": rework_by_tier,
        },
        "escalation_rate": {
            "denominator": "含开发或返工任务的条目数",
            "sample_size": esc_denom,
            "escalated_count": len(escalation_cases),
            "rate": esc_rate,
            "cases": escalation_cases,
        },
        "execution_duration": {
            "denominator": "已到达终态且可计算耗时的任务数",
            "sample_size": dur_total_samples,
            "excluded_non_terminal": excluded_non_terminal,
            "groups": duration_groups,
        },
        "token_usage": {
            "denominator": "全部统计范围内任务数（覆盖率 = 有 usage 任务数 / 总任务数）",
            "sample_size": len(parsed_tasks),
            "by_agent": token_by_agent,
        },
        "failure_reasons": {
            "denominator": "已结束非 succeeded 任务 + 审核 FAIL 任务数",
            "sample_size": fail_total,
            "categories": fail_cats,
        },
        "review_effectiveness": {
            "denominator": "结论为 FAIL 的审核任务数",
            "sample_size": rev_fail_cnt,
            "total_p0": total_p0,
            "total_p1": total_p1,
            "total_p0_p1": total_p0 + total_p1,
            "with_rework": with_rework_cnt,
            "discovered_and_fixed": fixed_cnt,
            "fix_rate": round(fixed_cnt / rev_fail_cnt, 4) if rev_fail_cnt > 0 else None,
            "by_reviewer": dict(sorted(by_reviewer.items())),
            "details": fail_review_details,
        },
    }
    report["recommendations"] = _build_recommendations(report)
    return report


def _fmt_table(headers: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return "（无数据）"
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    lines = [
        " | ".join(h.ljust(widths[i]) for i, h in enumerate(headers)),
        "-+-".join("-" * w for w in widths),
    ]
    for row in rows:
        lines.append(" | ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))
    return "\n".join(lines)


def _fmt_pct(val: float | None) -> str:
    return UNKNOWN if val is None else f"{val * 100:.1f}%"


def _fmt_opt(val: Any) -> str:
    return UNKNOWN if val is None else str(val)


def format_report(report: dict[str, Any]) -> str:
    meta = report["meta"]
    out: list[str] = []
    out.append(
        f"=== 路由效能统计（只读）=== 数据目录: {meta['data_dir']} | "
        f"since: {meta['since'] or '全部'} | "
        f"work_items: {','.join(meta['work_items']) or '全部'} | "
        f"任务数: {meta['total_tasks']} | 条目数: {meta['total_items']}"
    )

    # 1. 首审通过率
    fr = report["first_review_pass_rate"]
    out.append(
        f"\n[1] 首审通过率（分母：{fr['denominator']}，n={fr['sample_size']}，未知结论条目={fr['unknown_verdict_items']}）"
    )
    out.append(
        _fmt_table(
            ["执行器", "模型", "档位", "通过/样本", "首审通过率"],
            [
                [g["agent"], g["model"], g["tier"], f"{g['passed']}/{g['total']}", _fmt_pct(g["pass_rate"])]
                for g in fr["groups"]
            ],
        )
    )

    # 2. 平均返工次数
    rw = report["avg_rework_count"]
    out.append(f"\n[2] 平均返工次数（分母：{rw['denominator']}，n={rw['sample_size']}）")
    rw_rows = []
    for tier in ("普通", "核心", "小改动", UNKNOWN, "all"):
        b = rw["by_tier"][tier]
        if b["items"] == 0 and tier not in ("普通", "核心", "all"):
            continue
        label = "全部" if tier == "all" else tier
        avg_str = UNKNOWN if b["avg_reworks"] is None else f"{b['avg_reworks']:.2f}"
        rw_rows.append([label, str(b["items"]), str(b["total_reworks"]), avg_str])
    out.append(_fmt_table(["档位", "条目数(n)", "返工总数", "平均返工次数"], rw_rows))

    # 3. 升档率
    esc = report["escalation_rate"]
    out.append(
        f"\n[3] 升档/执行器变更率（分母：{esc['denominator']}，n={esc['sample_size']}，"
        f"变更条目={esc['escalated_count']}，比例={_fmt_pct(esc['rate'])}）"
    )
    out.append(
        _fmt_table(
            ["条目", "档位", "执行器路径", "原因", "结果"],
            [
                [c["item_key"], c["tier"], " -> ".join(c["agents"]), c["reason"], c["outcome"]]
                for c in esc["cases"]
            ],
        )
    )

    # 4. 执行耗时
    dur = report["execution_duration"]
    out.append(
        f"\n[4] 执行耗时（分母：{dur['denominator']}，n={dur['sample_size']}，排除未终态={dur['excluded_non_terminal']}）"
    )
    out.append(
        _fmt_table(
            ["执行器", "relation", "样本(n)", "均值(s)", "中位数(s)", "P95(s)", "口径"],
            [
                [
                    g["agent"],
                    g["relation"],
                    str(g["count"]),
                    f"{g['mean_s']:.1f}",
                    f"{g['median_s']:.1f}",
                    f"{g['p95_s']:.1f}",
                    ", ".join(f"{k}({v})" for k, v in g["sources"].items()),
                ]
                for g in dur["groups"]
            ],
        )
    )

    # 5. Token
    tok = report["token_usage"]
    out.append(f"\n[5] Token 汇总（分母：{tok['denominator']}，n={tok['sample_size']}）")
    out.append(
        _fmt_table(
            ["执行器", "模型", "覆盖率", "input", "cached_input", "output", "reasoning"],
            [
                [
                    g["agent"],
                    g["model"],
                    f"{g['covered_tasks']}/{g['total_tasks']} ({_fmt_pct(g['coverage_rate'])})",
                    _fmt_opt(g["input"]),
                    _fmt_opt(g["cached_input"]),
                    _fmt_opt(g["output"]),
                    _fmt_opt(g["reasoning"]),
                ]
                for g in tok["by_agent"]
            ],
        )
    )

    # 6. 失败原因
    fail = report["failure_reasons"]
    out.append(f"\n[6] 失败原因分类（分母：{fail['denominator']}，n={fail['sample_size']}）")
    out.append(
        _fmt_table(
            ["类别", "计数", "占比", "示例 task_id"],
            [
                [
                    cat,
                    str(info["count"]),
                    _fmt_pct(info["ratio"]) if fail["sample_size"] > 0 else UNKNOWN,
                    ", ".join(tid[:8] for tid in info["sample_task_ids"]) or "-",
                ]
                for cat, info in fail["categories"].items()
            ],
        )
    )

    # 7. 审核有效性
    rev = report["review_effectiveness"]
    out.append(
        f"\n[7] 审核有效性（分母：{rev['denominator']}，n={rev['sample_size']}，"
        f"P0={rev['total_p0']}，P1={rev['total_p1']}，有返工={rev['with_rework']}，"
        f"发现并修复={rev['discovered_and_fixed']}，修复率={_fmt_pct(rev['fix_rate'])}）"
    )
    out.append(
        _fmt_table(
            ["审核执行器", "FAIL数(n)", "P0", "P1", "有返工", "发现并修复"],
            [
                [
                    ag,
                    str(v["fail_reviews"]),
                    str(v["p0"]),
                    str(v["p1"]),
                    str(v["with_rework"]),
                    str(v["discovered_and_fixed"]),
                ]
                for ag, v in rev["by_reviewer"].items()
            ],
        )
    )

    # 建议
    out.append("\n[建议] 路由优化建议（只读参考，不修改任何配置）：")
    for rec in report["recommendations"]:
        out.append(f"- {rec['message']}")

    return "\n".join(out)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="只读统计 Agent Hub 各执行器/模型/档位的路由效能，不修改任何 Hub 数据或配置。"
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.getenv("AGENT_HUB_DATA_DIR", str(Path.home() / ".agent-hub"))),
        help="Hub 数据目录（默认 ~/.agent-hub 或 AGENT_HUB_DATA_DIR）",
    )
    parser.add_argument(
        "--since",
        help="仅统计此日期（含）之后创建的任务，格式 YYYY-MM-DD",
    )
    parser.add_argument(
        "--work-item",
        action="append",
        dest="work_items",
        default=[],
        help="仅统计指定 work_item_id（可重复传入）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="输出结构化 JSON（含各指标样本数）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze(
            args.data_dir.expanduser(),
            since=args.since,
            work_items=args.work_items or None,
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
