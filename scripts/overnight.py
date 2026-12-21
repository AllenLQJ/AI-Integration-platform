"""Low-risk overnight queue runner for Agent Hub.

Runs in the foreground (no launchd/cron/systemd) and defaults to dry-run.
Use --run to connect to Hub, claim a controller lease, dispatch low-risk
tasks with budget/quota/staleness guards, run `scripts/batch.py candidate`
into an external checkout directory, and write morning reports.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from agent_hub.client import Client
from agent_hub.models import TERMINAL, HubError

CONTROLLER_ID = "overnight"
ALLOWED_KINDS = frozenset({"docs", "tests", "lint_fix", "review_readonly", "inspect"})
ALLOWED_MODE_BY_KIND: dict[str, str] = {
    "docs": "edit_worktree",
    "tests": "edit_worktree",
    "lint_fix": "edit_worktree",
    "review_readonly": "read_only",
    "inspect": "read_only",
}
FORBIDDEN_AGENTS = frozenset({"claude"})
CODING_ALLOWED_AGENTS = frozenset({"antigravity_hydrogen", "antigravity"})
READONLY_ALLOWED_AGENTS = frozenset(
    {"codex", "codex_sol", "antigravity_hydrogen", "antigravity", "antigravity_claude"}
)
ALLOWED_AGENTS_BY_KIND: dict[str, frozenset[str]] = {
    "docs": CODING_ALLOWED_AGENTS,
    "tests": CODING_ALLOWED_AGENTS,
    "lint_fix": CODING_ALLOWED_AGENTS,
    "review_readonly": READONLY_ALLOWED_AGENTS,
    "inspect": READONLY_ALLOWED_AGENTS,
}
CORE_MODULES = (
    "src/agent_hub/service.py",
    "src/agent_hub/store.py",
    "src/agent_hub/workspaces.py",
    "src/agent_hub/workspace_integrity.py",
    "src/agent_hub/verification.py",
    "src/agent_hub/processes.py",
    "src/agent_hub/windows_process.py",
    "src/agent_hub/seatbelt.py",
    "src/agent_hub/quarantine.py",
    "src/agent_hub/plugins.py",
    "src/agent_hub/scheduler.py",
    "src/agent_hub/daemon.py",
    "src/agent_hub/gateway.py",
    "src/agent_hub/mcp_server.py",
    "src/agent_hub/config.py",
    "src/agent_hub/adapters/",
    "src/agent_hub/git_guard.py",
    "src/agent_hub/container.py",
    "scripts/check.py",
)

_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_FULL_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_STAGE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CANDIDATE_RESULT_RE = re.compile(r"^RESULT candidate C=(\S+)", re.MULTILINE)
_CHECKOUT_NONCE_RE = re.compile(r"^[0-9a-f]{8}$")

# Heuristic text check for dangerous git/branch instructions in prompts.
_DANGEROUS_PROMPT_RE = re.compile(
    r"(?:\bpush\b|\bmerge\b|\bbranch\s+-[dD]\b|\bdelete\s+branch\b|删除分支|推送|合并分支)",
    re.IGNORECASE,
)

_QUOTA_MARKERS = ("usage limit", "429", "quota", "rate limit", "rate_limit")
_DEFAULT_CANDIDATE_TIMEOUT = 300.0
_DEFAULT_CANCEL_GRACE = 30.0


def _validate_stage_ref(ref: str) -> bool:
    if not ref.startswith("stage/"):
        return False
    rest = ref[len("stage/") :]
    if not rest or ".." in ref:
        return False
    for seg in rest.split("/"):
        if not _STAGE_SEGMENT_RE.fullmatch(seg):
            return False
        if seg.startswith(".") or seg.endswith(".lock"):
            return False
    return True


def validate_base_ref(base_ref: object) -> tuple[bool, str]:
    if not isinstance(base_ref, str) or not base_ref.strip():
        return False, "base_ref must be a non-empty string"
    ref = base_ref.strip()
    if ref in ("main", "master", "refs/heads/main", "refs/heads/master"):
        return False, f"base_ref {ref!r} is forbidden; must be stage/... or full SHA"
    if _FULL_SHA_RE.fullmatch(ref) or _validate_stage_ref(ref):
        return True, ""
    return False, f"base_ref {ref!r} must be a stage/ branch or full SHA"


def _normalize_rel_path(raw: str) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/"):
        return None
    raw_parts = [p for p in cleaned.split("/") if p]
    if not raw_parts or ".." in raw_parts or ":" in raw_parts[0]:
        return None
    is_dir = cleaned.endswith("/")
    norm = posixpath.normpath(cleaned)
    if norm in ("", "..") or norm.startswith(("/", "../")):
        return None
    if norm == ".":
        return "."
    return f"{norm}/" if is_dir else norm


def _touches_core_module(norm_path: str) -> str | None:
    lower = norm_path.lower()
    if lower in (".", "./"):
        return "repo root"
    stripped = lower.rstrip("/")
    for core in CORE_MODULES:
        core_lower = core.lower()
        core_stripped = core_lower.rstrip("/")
        if core_lower.endswith("/"):
            if stripped == core_stripped or lower.startswith(core_lower):
                return core
            if core_stripped.startswith(stripped + "/"):
                return core
        else:
            if stripped == core_stripped:
                return core
            if lower.endswith("/") and core_lower.startswith(lower):
                return core
            if core_lower.startswith(stripped + "/"):
                return core
    return None


def validate_allowed_paths(allowed_paths: object, mode: str) -> tuple[bool, str]:
    if not isinstance(allowed_paths, list):
        return False, "allowed_paths must be a list"
    if mode == "edit_worktree" and not allowed_paths:
        return False, "allowed_paths must be non-empty for edit_worktree"
    for entry in allowed_paths:
        norm = _normalize_rel_path(entry)
        if norm is None:
            return False, f"invalid allowed_path: {entry!r}"
        core = _touches_core_module(norm)
        if core is not None:
            return False, f"allowed_path {entry!r} covers forbidden core module {core!r}"
    return True, ""


def validate_item(item: object) -> tuple[bool, str]:
    if not isinstance(item, dict):
        return False, "queue item must be a JSON object"
    item_id = item.get("id")
    if not isinstance(item_id, str) or not _ID_RE.fullmatch(item_id):
        return False, f"invalid item id: {item_id!r}"
    kind = item.get("kind")
    if kind not in ALLOWED_KINDS:
        return False, f"kind {kind!r} not in allowlist {sorted(ALLOWED_KINDS)}"
    agent = item.get("agent")
    if not isinstance(agent, str) or not agent.strip():
        return False, "agent must be a non-empty string"
    agent_norm = agent.strip().lower()
    if agent_norm in FORBIDDEN_AGENTS:
        return False, f"agent {agent_norm!r} is forbidden for all kinds in overnight mode"
    allowed_agents = ALLOWED_AGENTS_BY_KIND[kind]
    if agent_norm not in allowed_agents:
        allowed_list = sorted(allowed_agents)
        return False, f"agent {agent_norm!r} is not allowed for kind {kind!r}; allowed: {allowed_list}"
    mode = item.get("mode")
    if not isinstance(mode, str) or not mode.strip():
        return False, "mode must be a non-empty string"
    expected_mode = ALLOWED_MODE_BY_KIND[kind]
    if mode != expected_mode:
        return False, f"mode {mode!r} is not allowed for kind {kind!r}; expected {expected_mode!r}"
    prompt = item.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return False, "prompt must be a non-empty string"
    match = _DANGEROUS_PROMPT_RE.search(prompt)
    if match:
        return False, f"prompt matched heuristic forbidden keyword: {match.group(0)!r}"
    timeout = item.get("timeout_seconds")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        return False, f"timeout_seconds must be a positive integer, got {timeout!r}"
    base_ref = item.get("base_ref")
    if mode == "edit_worktree" or base_ref is not None:
        ok_ref, ref_err = validate_base_ref(base_ref)
        if not ok_ref:
            return False, ref_err
    ok_paths, paths_err = validate_allowed_paths(item.get("allowed_paths"), mode)
    if not ok_paths:
        return False, paths_err
    return True, ""


def load_queue(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data["items"]
    if isinstance(data, list):
        return data
    raise ValueError(f"Queue file {path} must be a JSON array or an object with 'items'")


def _collect_text_blobs(obj: object) -> list[str]:
    if not isinstance(obj, dict):
        return []
    blobs: list[str] = []
    for key in ("error", "message", "answer", "summary", "errors"):
        val = obj.get(key)
        if val:
            blobs.append(json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else str(val))
    nested = obj.get("result")
    if isinstance(nested, dict):
        blobs.extend(_collect_text_blobs(nested))
    return blobs


def is_quota_failure(task: dict | None, result: dict | None = None) -> bool:
    blobs = _collect_text_blobs(task) + _collect_text_blobs(result)
    if not blobs:
        return False
    lower = " ".join(blobs).lower()
    return any(marker in lower for marker in _QUOTA_MARKERS)


def classify_failure(
    status: str,
    task: dict | None,
    candidate_ok: bool | None,
    result: dict | None = None,
) -> str:
    if status == "skipped":
        return ""
    if is_quota_failure(task, result):
        return "quota_exhausted"
    if status == "timed_out":
        return "timeout"
    if status == "cancelled":
        return "cancelled"
    if status == "cancelling":
        return "cancel_pending"
    if status in ("interrupted", "delivery_unknown"):
        return "interrupted"
    if status == "failed":
        return "task_failed"
    if status == "succeeded" and candidate_ok is False:
        return "candidate_failed"
    return ""


def parse_until_deadline(until_str: str | None, now_dt: datetime) -> datetime | None:
    if not until_str:
        return None
    parts = until_str.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid --until format {until_str!r}; expected HH:MM")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid --until time {until_str!r}")
    target = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now_dt:
        target += timedelta(days=1)
    return target


def _resolve_sha_in_repo(ref: str, repo_root: Path) -> str | None:
    if _FULL_SHA_RE.fullmatch(ref):
        return ref
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
            check=False,
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def run_batch_candidate(
    repo_root: Path,
    task_id: str,
    base_ref: str,
    allowed_paths: list[str],
    checkout_dir: Path,
    hub_data: Path | None = None,
    *,
    timeout_seconds: float = _DEFAULT_CANDIDATE_TIMEOUT,
) -> tuple[bool, str | None, str]:
    base_sha = _resolve_sha_in_repo(base_ref, repo_root)
    if not base_sha:
        return False, None, f"cannot resolve base_ref {base_ref!r} to commit SHA"
    cmd = [
        sys.executable,
        str(repo_root / "scripts" / "batch.py"),
        "candidate",
        "--task",
        task_id,
        "--base",
        base_sha,
        "--checkout",
        str(checkout_dir),
    ]
    for path in allowed_paths:
        cmd.extend(["--allow", path])
    if hub_data is not None:
        cmd.extend(["--hub-data", str(hub_data)])
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return False, None, f"candidate timed out after {timeout_seconds}s"
    match = _CANDIDATE_RESULT_RE.search(proc.stdout)
    cand_sha = match.group(1) if match and match.group(1) != "none" else None
    detail = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else proc.stderr.strip()
    return proc.returncode == 0, cand_sha, detail or f"exit {proc.returncode}"


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib_suppress_oserror():
            tmp_path.unlink(missing_ok=True)
        raise


class contextlib_suppress_oserror:
    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, exc, tb) -> bool:
        return exc_type is not None and issubclass(exc_type, OSError)


class _ControllerStaleStop(Exception):
    """Raised internally when Hub returns CONTROLLER_STALE."""


class OvernightRunner:
    def __init__(
        self,
        *,
        queue_items: list[dict],
        repo_root: Path,
        output_dir: Path,
        date_str: str,
        dry_run: bool = True,
        max_parallel: int = 1,
        until: str | None = None,
        max_tasks: int | None = None,
        max_hours: float | None = None,
        poll_interval: float = 5.0,
        cancel_grace_seconds: float = _DEFAULT_CANCEL_GRACE,
        candidate_timeout_seconds: float = _DEFAULT_CANDIDATE_TIMEOUT,
        client: object | None = None,
        hub_data: Path | None = None,
        now_fn=datetime.now,
        sleep_fn=time.sleep,
        candidate_fn=run_batch_candidate,
    ) -> None:
        if not 1 <= max_parallel <= 2:
            raise ValueError("--max-parallel must be 1 or 2")
        self.queue_items = queue_items
        self.repo_root = repo_root.resolve()
        self.output_dir = output_dir.resolve()
        if self.output_dir == self.repo_root or self.repo_root in self.output_dir.parents:
            raise ValueError("--output-dir must be outside the git repository")
        self.date_str = date_str
        self.dry_run = dry_run
        self.max_parallel = max_parallel
        self.max_tasks = max_tasks
        self.max_hours = max_hours
        self.poll_interval = poll_interval
        self.cancel_grace_seconds = cancel_grace_seconds
        self.candidate_timeout_seconds = candidate_timeout_seconds
        self.client = client
        self.hub_data = hub_data
        self.now_fn = now_fn
        self.sleep_fn = sleep_fn
        self.candidate_fn = candidate_fn

        self.start_dt = self.now_fn()
        self.until_dt = parse_until_deadline(until, self.start_dt)
        self.max_hours_dt = (
            self.start_dt + timedelta(hours=max_hours) if max_hours is not None else None
        )

        self.work_item_id: str | None = None
        self.controller_epoch: int | None = None
        self.stopped_reason = "dry_run" if dry_run else "completed"
        self.stopped_note = ""
        self.exhausted_agents: set[str] = set()
        self.dispatched_count = 0
        self._event_seq = 0
        self._state_path = self.output_dir / "state.json"
        self._state = self._load_state()
        self.results: dict[str, dict] = {}

    def _load_state(self) -> dict:
        if self._state_path.exists():
            try:
                data = json.loads(self._state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("date") == self.date_str:
                    data.setdefault("tasks", {})
                    return data
            except (OSError, ValueError):
                pass
        return {"date": self.date_str, "tasks": {}}

    def _save_state(self) -> None:
        if self.dry_run:
            return
        self._state["date"] = self.date_str
        _atomic_write_text(
            self._state_path,
            json.dumps(self._state, ensure_ascii=False, indent=2),
        )

    def _deadline_reached(self) -> str | None:
        now = self.now_fn()
        if self.until_dt is not None and now >= self.until_dt:
            return "budget_until"
        if self.max_hours_dt is not None and now >= self.max_hours_dt:
            return "budget_max_hours"
        return None

    def _candidate_timeout(self) -> float | None:
        timeout = float(self.candidate_timeout_seconds)
        now = self.now_fn()
        for dt in (self.until_dt, self.max_hours_dt):
            if dt is not None:
                rem = (dt - now).total_seconds()
                if rem <= 0:
                    return None
                timeout = min(timeout, rem)
        return timeout

    def _mark_controller_stale(
        self,
        message: str = "lease taken over",
        *,
        reason: str = "controller_stale",
        note: str = "已被在线主控接管/租约无效",
    ) -> None:
        self.stopped_reason = reason
        self.stopped_note = note
        raise _ControllerStaleStop(message)

    def _call_write(self, tool: str, arguments: dict) -> dict:
        args = dict(arguments)
        args["controller_id"] = CONTROLLER_ID
        args["controller_epoch"] = self.controller_epoch
        try:
            return self.client.call(tool, args)
        except HubError as exc:
            if exc.code == "CONTROLLER_STALE":
                self._mark_controller_stale(str(exc))
            raise

    def _record_activity(self, task_id: str, kind: str, title: str) -> None:
        if not task_id:
            return
        self._event_seq += 1
        req_id = f"overnight-act:{self.date_str}:{task_id}:{self._event_seq}:{uuid.uuid4().hex[:6]}"
        self._call_write(
            "record_activity",
            {
                "request_id": req_id,
                "task_id": task_id,
                "event_id": f"evt-{self._event_seq}",
                "activity": {"kind": kind, "title": title},
            },
        )

    def _setup_lease(self) -> None:
        if self.client is None:
            self.client = Client(self.hub_data)

        saved_wid = self._state.get("work_item_id")
        raw_tasks = self._state.get("tasks")
        saved_tasks: list[tuple[str, str]] = []
        if isinstance(raw_tasks, dict):
            for item_id, rec in raw_tasks.items():
                if isinstance(rec, dict):
                    known_tid = rec.get("task_id")
                    if isinstance(known_tid, str) and known_tid:
                        saved_tasks.append((str(item_id), known_tid))

        if isinstance(saved_wid, str) and saved_wid and saved_tasks:
            saved_epoch = self._state.get("controller_epoch")
            self.work_item_id = saved_wid
            if type(saved_epoch) is not int:
                self._mark_controller_stale("missing saved controller_epoch on restart")
            self.controller_epoch = saved_epoch
            # Verify all previously recorded tasks belong to this work_item_id before probing
            for item_id, known_tid in saved_tasks:
                try:
                    existing = self.client.call("get_task", {"task_id": known_tid})
                except (HubError, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                    self._mark_controller_stale(
                        f"failed to verify recorded task {known_tid}: {exc}",
                    )
                if not isinstance(existing, dict) or existing.get("work_item_id") != self.work_item_id:
                    self._mark_controller_stale(
                        f"recorded task {known_tid} work_item_id mismatch",
                        reason="work_item_mismatch",
                        note=f"状态记录任务 {item_id}({known_tid}) 不属于工作项 {self.work_item_id}；已被在线主控接管/租约无效",
                    )
            # Probe lease against a verified real task with saved controller_id/epoch
            probe_task_id = saved_tasks[0][1]
            try:
                self._record_activity(probe_task_id, "system", "overnight 恢复核验")
            except _ControllerStaleStop:
                raise
            except (HubError, OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                self._mark_controller_stale(f"restart lease probe failed: {exc}")
            return

        # Fresh run or saved work item without dispatched tasks: create a new work item and claim a fresh lease.
        run_nonce = uuid.uuid4().hex[:8]
        wi_req = f"overnight-wi:{self.date_str}:{run_nonce}"
        wi = self.client.call(
            "create_work_item",
            {"request_id": wi_req, "title": f"Overnight {self.date_str}"},
        )
        self.work_item_id = wi["work_item_id"]
        self._state["work_item_id"] = self.work_item_id
        claim_req = f"overnight-claim:{self.date_str}:{run_nonce}"
        try:
            lease = self.client.call(
                "claim_controller",
                {
                    "request_id": claim_req,
                    "task_id": self.work_item_id,
                    "controller_id": CONTROLLER_ID,
                },
            )
        except HubError as exc:
            if exc.code == "CONTROLLER_STALE":
                self._mark_controller_stale(str(exc))
            raise
        self.controller_epoch = lease["controller_epoch"]
        self._state["controller_epoch"] = self.controller_epoch
        self._state.pop("root_task_id", None)
        self._save_state()

    def _make_entry(self, item: dict, **overrides) -> dict:
        item_id = str(item.get("id", "<unknown>"))
        entry = {
            "id": item_id,
            "kind": item.get("kind", ""),
            "agent": item.get("agent", ""),
            "mode": item.get("mode", ""),
            "base_ref": item.get("base_ref") or "",
            "request_id": f"overnight:{self.date_str}:{item_id}",
            "task_id": None,
            "status": "pending",
            "candidate_sha": None,
            "candidate_result": "not_applicable",
            "checkout_dir": None,
            "previous_checkouts": [],
            "failure_category": "",
            "skip_reason": "",
            "still_running": False,
        }
        entry.update(overrides)
        return entry

    def _fetch_result_safe(self, task_id: str | None) -> dict | None:
        if not task_id:
            return None
        try:
            res = self.client.call("get_result", {"task_id": task_id})
            return res if isinstance(res, dict) else None
        except HubError:
            return None

    def _list_previous_checkouts(self, item_id: str) -> list[str]:
        checkouts_root = self.output_dir / "checkouts"
        if not checkouts_root.is_dir():
            return []
        prefix = f"{item_id}-"
        return [
            str(p)
            for p in sorted(checkouts_root.iterdir(), key=lambda x: x.name)
            if p.name.startswith(prefix) and _CHECKOUT_NONCE_RE.fullmatch(p.name[len(prefix) :]) is not None
        ]

    def _finalize_task(self, item: dict, entry: dict, task: dict) -> None:
        state = task.get("state", "failed")
        entry["task_id"] = task.get("id") or task.get("task_id") or entry.get("task_id")
        entry["status"] = state
        entry["still_running"] = state not in TERMINAL

        result_payload = self._fetch_result_safe(entry["task_id"]) if state in TERMINAL else None
        if is_quota_failure(task, result_payload):
            self.exhausted_agents.add(item["agent"])

        cand_ok: bool | None = None
        if item["mode"] == "edit_worktree" and state == "succeeded":
            prev_dirs = self._list_previous_checkouts(item["id"])
            if prev_dirs:
                entry["previous_checkouts"] = prev_dirs
            cand_timeout = self._candidate_timeout()
            if cand_timeout is None:
                entry["candidate_result"] = "skipped_deadline"
            else:
                checkouts_root = self.output_dir / "checkouts"
                checkout_dir = checkouts_root / f"{item['id']}-{uuid.uuid4().hex[:8]}"
                while checkout_dir.exists():
                    checkout_dir = checkouts_root / f"{item['id']}-{uuid.uuid4().hex[:8]}"
                entry["checkout_dir"] = str(checkout_dir)
                cand_ok, cand_sha, cand_detail = self.candidate_fn(
                    self.repo_root,
                    entry["task_id"],
                    item["base_ref"],
                    item["allowed_paths"],
                    checkout_dir,
                    self.hub_data,
                    timeout_seconds=cand_timeout,
                )
                entry["candidate_sha"] = cand_sha
                entry["candidate_result"] = "passed" if cand_ok else f"failed: {cand_detail}"
                self._record_activity(
                    entry["task_id"],
                    "system",
                    f"overnight candidate check: {entry['candidate_result']}",
                )
        entry["failure_category"] = classify_failure(state, task, cand_ok, result_payload)

    def run(self) -> dict:
        valid_items: list[dict] = []
        seen_ids: set[str] = set()
        for idx, raw in enumerate(self.queue_items):
            ok, reason = validate_item(raw)
            entry = self._make_entry(raw if isinstance(raw, dict) else {"id": f"invalid-{idx}"})
            if ok and entry["id"] in seen_ids:
                ok = False
                reason = f"duplicate item id: {entry['id']!r}"
                entry["id"] = f"{entry['id']}#dup-{idx}"
            if not ok:
                entry["status"] = "skipped"
                entry["skip_reason"] = reason
                self.results[entry["id"]] = entry
            else:
                seen_ids.add(entry["id"])
                if self.dry_run:
                    entry["status"] = "dry_run_valid"
                self.results[entry["id"]] = entry
                valid_items.append(raw)

        if self.dry_run:
            return self.write_reports()

        try:
            self._setup_lease()
            self._run_loop(valid_items)
        except _ControllerStaleStop:
            pass
        return self.write_reports()

    def _run_loop(self, valid_items: list[dict]) -> None:
        in_flight: list[dict] = []
        reconciled_ids: set[str] = set()

        # 0. Reconcile all previously recorded tasks BEFORE budget/quota checks
        for item in valid_items:
            known_task_id = self._state.get("tasks", {}).get(item["id"], {}).get("task_id")
            if not known_task_id:
                continue
            reconciled_ids.add(item["id"])
            entry = self.results[item["id"]]
            entry["task_id"] = known_task_id
            existing = self.client.call("get_task", {"task_id": known_task_id})
            if existing.get("state") in TERMINAL:
                self._finalize_task(item, entry, existing)
            else:
                in_flight.append(
                    {
                        "item": item,
                        "entry": entry,
                        "started_mono": time.monotonic(),
                        "cancel_requested_mono": (
                            time.monotonic() if existing.get("state") == "cancelling" else None
                        ),
                    }
                )

        pending_items = [item for item in valid_items if item["id"] not in reconciled_ids]
        idx = 0

        while idx < len(pending_items) or in_flight:
            # 1. Poll in-flight tasks
            still_running: list[dict] = []
            cancel_pending_exceeded = False
            for rec in in_flight:
                item = rec["item"]
                entry = rec["entry"]
                task = self.client.call("get_task", {"task_id": entry["task_id"]})
                state = task.get("state")
                if state in TERMINAL:
                    self._finalize_task(item, entry, task)
                    continue

                if rec["cancel_requested_mono"] is not None:
                    if time.monotonic() - rec["cancel_requested_mono"] >= self.cancel_grace_seconds:
                        entry["status"] = state or "cancelling"
                        entry["still_running"] = True
                        entry["failure_category"] = "cancel_pending"
                        cancel_pending_exceeded = True
                    still_running.append(rec)
                    continue

                deadline_reason = self._deadline_reached()
                elapsed = time.monotonic() - rec["started_mono"]
                if deadline_reason or elapsed >= item["timeout_seconds"]:
                    cancel_reason = (
                        f"overnight {deadline_reason}" if deadline_reason else "overnight timeout"
                    )
                    cancelled = self._call_write(
                        "cancel_task",
                        {"task_id": entry["task_id"], "reason": cancel_reason},
                    )
                    if deadline_reason:
                        self.stopped_reason = deadline_reason
                        idx = self._skip_remaining(pending_items, idx, f"budget reached ({deadline_reason})")
                    if cancelled.get("state") in TERMINAL:
                        self._finalize_task(item, entry, cancelled)
                    else:
                        rec["cancel_requested_mono"] = time.monotonic()
                        still_running.append(rec)
                else:
                    still_running.append(rec)
            in_flight = still_running

            if cancel_pending_exceeded:
                self.stopped_reason = "cancel_pending"
                idx = self._skip_remaining(
                    pending_items, idx, "cancel_pending: cancelling task still running after grace period"
                )
                for rec in in_flight:
                    ent = rec["entry"]
                    if ent["status"] == "pending":
                        ent["status"] = "running"
                    ent["still_running"] = True
                break

            # 2. Dispatch more if capacity & budget allow
            while idx < len(pending_items) and len(in_flight) < self.max_parallel:
                deadline_reason = self._deadline_reached()
                if deadline_reason:
                    self.stopped_reason = deadline_reason
                    idx = self._skip_remaining(pending_items, idx, f"budget reached ({deadline_reason})")
                    break
                if self.max_tasks is not None and self.dispatched_count >= self.max_tasks:
                    self.stopped_reason = "budget_max_tasks"
                    idx = self._skip_remaining(pending_items, idx, "budget reached (budget_max_tasks)")
                    break

                item = pending_items[idx]
                idx += 1
                entry = self.results[item["id"]]
                if item["agent"] in self.exhausted_agents:
                    entry["status"] = "skipped"
                    entry["skip_reason"] = f"agent quota exhausted: {item['agent']}"
                    continue

                submit_args = {
                    "request_id": entry["request_id"],
                    "work_item_id": self.work_item_id,
                    "agent": item["agent"],
                    "prompt": item["prompt"],
                    "cwd": str(self.repo_root),
                    "mode": item["mode"],
                    "timeout_seconds": item["timeout_seconds"],
                    "controller": CONTROLLER_ID,
                }
                if item["mode"] == "edit_worktree":
                    submit_args["base_ref"] = item["base_ref"]

                try:
                    task = self._call_write("submit_task", submit_args)
                except HubError as exc:
                    if exc.code == "REQUEST_CONFLICT":
                        entry["status"] = "needs_manual"
                        entry["failure_category"] = "needs_manual"
                        self._skip_remaining(
                            pending_items,
                            idx,
                            f"needs_manual: REQUEST_CONFLICT on {item['id']}",
                        )
                        for rec in in_flight:
                            ent = rec["entry"]
                            if ent["status"] == "pending":
                                ent["status"] = "running"
                            ent["still_running"] = True
                        self._mark_controller_stale(
                            str(exc),
                            reason="needs_manual",
                            note=f"任务 {item['id']} 提交返回 REQUEST_CONFLICT，可能已在旧工作项提交，需人工核查",
                        )
                    raise
                self.dispatched_count += 1
                task_id = task["id"]
                entry["task_id"] = task_id
                self._state.setdefault("tasks", {})[item["id"]] = {
                    "request_id": entry["request_id"],
                    "task_id": task_id,
                }
                self._save_state()

                current = self.client.call("get_task", {"task_id": task_id})
                if current.get("state") in TERMINAL:
                    self._finalize_task(item, entry, current)
                else:
                    self._record_activity(task_id, "system", f"overnight dispatched {item['id']}")
                    in_flight.append(
                        {
                            "item": item,
                            "entry": entry,
                            "started_mono": time.monotonic(),
                            "cancel_requested_mono": None,
                        }
                    )

            if in_flight:
                self.sleep_fn(self.poll_interval)

    def _skip_remaining(self, valid_items: list[dict], start_idx: int, reason: str) -> int:
        for pos in range(start_idx, len(valid_items)):
            entry = self.results[valid_items[pos]["id"]]
            if entry["status"] == "pending":
                entry["status"] = "skipped"
                entry["skip_reason"] = reason
        return len(valid_items)

    def build_report(self) -> dict:
        ordered = [
            self.results[item["id"]]
            for item in self.queue_items
            if isinstance(item, dict) and item.get("id") in self.results
        ]
        # Include any malformed entries that lacked a valid id
        for val in self.results.values():
            if val not in ordered:
                ordered.append(val)
        return {
            "date": self.date_str,
            "dry_run": self.dry_run,
            "stopped_reason": self.stopped_reason,
            "stopped_note": self.stopped_note,
            "work_item_id": self.work_item_id,
            "controller_id": CONTROLLER_ID,
            "controller_epoch": self.controller_epoch,
            "exhausted_agents": sorted(self.exhausted_agents),
            "items": ordered,
        }

    def write_reports(self) -> dict:
        report = self.build_report()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            self.output_dir / "report.json",
            json.dumps(report, ensure_ascii=False, indent=2),
        )
        _atomic_write_text(
            self.output_dir / "report.md",
            format_report_md(report),
        )
        return report


def format_report_md(report: dict) -> str:
    stopped_suffix = f"（{report['stopped_note']}）" if report.get("stopped_note") else ""
    unfinished = [
        item.get("id")
        for item in report.get("items", [])
        if item.get("still_running") or item.get("failure_category") == "cancel_pending"
    ]
    lines = [
        f"# Overnight Report ({report['date']})",
        "",
        f"- Mode: `{'dry-run' if report['dry_run'] else 'run'}` | Stopped: `{report['stopped_reason']}`{stopped_suffix}",
        f"- WorkItem: `{report['work_item_id'] or 'none'}` | Epoch: `{report['controller_epoch']}`",
        f"- Exhausted agents: `{', '.join(report['exhausted_agents']) or 'none'}`",
    ]
    if unfinished:
        lines.append(f"- Unfinished/cancelling tasks: `{', '.join(str(x) for x in unfinished)}`")
    prev_checkout_items = [
        f"{item.get('id')}: {', '.join(Path(p).name for p in item.get('previous_checkouts', []))}"
        for item in report.get("items", [])
        if item.get("previous_checkouts")
    ]
    if prev_checkout_items:
        lines.append(f"- Previous checkouts (not reused): `{'; '.join(prev_checkout_items)}`")
    lines.extend(
        [
            "",
            "| ID | Kind | Agent | Status | Candidate SHA | Candidate Check | Failure | Skip Reason |",
            "|---|---|---|---|---|---|---|---|",
        ]
    )
    max_rows = 60
    items = report.get("items", [])
    for item in items[:max_rows]:
        sha = (item.get("candidate_sha") or "")[:12] or "-"
        lines.append(
            f"| {item.get('id')} | {item.get('kind')} | {item.get('agent')} | "
            f"{item.get('status')} | {sha} | {item.get('candidate_result')} | "
            f"{item.get('failure_category') or '-'} | {item.get('skip_reason') or '-'} |"
        )
    if len(items) > max_rows:
        lines.append(f"\n_Truncated {len(items) - max_rows} more item(s); see report.json._")
    return "\n".join(lines[:80]) + "\n"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Low-risk overnight queue runner (dry-run by default).")
    parser.add_argument("--queue", required=True, type=Path, help="Path to queue JSON file")
    parser.add_argument("--run", action="store_true", help="Actually connect to Hub and dispatch tasks")
    parser.add_argument("--max-parallel", type=int, default=1, help="Max concurrent tasks (1 or 2)")
    parser.add_argument("--until", default=None, help="Local stop time HH:MM")
    parser.add_argument("--max-tasks", type=int, default=None, help="Max new tasks to dispatch")
    parser.add_argument("--max-hours", type=float, default=None, help="Max runtime in hours")
    parser.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"), help="Queue date YYYY-MM-DD")
    parser.add_argument("--output-dir", type=Path, default=None, help="External output directory for reports & checkouts")
    parser.add_argument("--hub-data", type=Path, default=None, help="Optional Hub data directory")
    parser.add_argument("--poll-interval", type=float, default=5.0, help="Polling interval in seconds")
    return parser.parse_args(argv)


def format_dry_run_plan(report: dict) -> list[str]:
    lines: list[str] = []
    for item in report.get("items", []):
        status = item.get("status", "")
        verdict = "valid" if status == "dry_run_valid" else f"skip: {item.get('skip_reason') or status}"
        lines.append(
            f"[dry-run] id={item.get('id')} kind={item.get('kind')} "
            f"agent={item.get('agent')} mode={item.get('mode')} "
            f"base_ref={item.get('base_ref') or '-'} -> {verdict}"
        )
    return lines


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    items = load_queue(args.queue)
    out_dir = args.output_dir or (Path(tempfile.gettempdir()) / f"agent-hub-overnight-{args.date}")
    runner = OvernightRunner(
        queue_items=items,
        repo_root=_REPO_ROOT,
        output_dir=out_dir,
        date_str=args.date,
        dry_run=not args.run,
        max_parallel=args.max_parallel,
        until=args.until,
        max_tasks=args.max_tasks,
        max_hours=args.max_hours,
        poll_interval=args.poll_interval,
        hub_data=args.hub_data,
    )
    report = runner.run()
    if report["dry_run"]:
        for line in format_dry_run_plan(report):
            print(line)
    print(f"Overnight {'dry-run' if report['dry_run'] else 'run'} finished: {report['stopped_reason']}")
    print(f"Reports written to: {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
