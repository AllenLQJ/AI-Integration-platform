"""Subscription quota lookup, caching, evaluation and Antigravity account switching.

Only structured numeric/timestamp fields are extracted from the quota source.
Raw CLI output, Orca error text, emails and accountIds are never logged, stored
in events/errors, or returned over RPC. Accounts are exposed only by 1-based
list order ("账号 1", "账号 2", ...).
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time

from .orca_board import resolve_orca_cli
from .processes import SpawnError, spawn_process, terminate_tree

QUOTA_POOLS = frozenset({
    'codex',
    'claude',
    'antigravity_gemini',
    'antigravity_claude_gpt',
})

ANTIGRAVITY_POOLS = frozenset({
    'antigravity_gemini',
    'antigravity_claude_gpt',
})

_POOL_PROVIDERS = {
    'codex': 'codex',
    'claude': 'claude',
    'antigravity_gemini': 'antigravity',
    'antigravity_claude_gpt': 'antigravity',
}

_ANTIGRAVITY_GROUPS = {
    'Gemini Models': 'antigravity_gemini',
    'Claude and GPT models': 'antigravity_claude_gpt',
}

STALE_SECONDS = 1800
FAIL_CACHE_SECONDS = 60
MAX_ORCA_STDOUT_BYTES = 2 * 1024 * 1024

DEFAULT_QUOTA_OPTIONS = {
    'enabled': False,
    'warn_percent': 80,
    'block_percent': 95,
    'cache_seconds': 300,
    'timeout_seconds': 10,
    'orca_cli': None,
    'auto_switch': False,
    'switch_below_percent': 80,
    'switch_cooldown_seconds': 1800,
}

# Narrow patterns for explicit quota/rate-limit failures; avoid matching bare "429".
_QUOTA_ERROR_PATTERNS = (
    re.compile(r'\busage\s+limit\b', re.IGNORECASE),
    re.compile(r'\bquota\s+(?:exceeded|reached|exhausted|limit)\b', re.IGNORECASE),
    re.compile(r'\brate\s*limit(?:ed|s|\s+exceeded|\s+reached)?\b', re.IGNORECASE),
    re.compile(r'\btoo\s+many\s+requests\b', re.IGNORECASE),
    re.compile(r'\b(?:http(?:/\d(?:\.\d)?)?\s*|status(?:\s+code)?\s*[:=]?\s*|error\s+)429\b', re.IGNORECASE),
    re.compile(r'\bRESOURCE_EXHAUSTED\b', re.IGNORECASE),
)


def pool_provider(pool: str | None) -> str | None:
    if not isinstance(pool, str):
        return None
    return _POOL_PROVIDERS.get(pool)


def adapter_quota_pool(adapter) -> str | None:
    if adapter is None:
        return None
    pool = getattr(adapter, 'quota_pool', None)
    if pool in QUOTA_POOLS:
        return pool
    return None


def is_quota_error_text(text: str | None) -> bool:
    if not isinstance(text, str) or not text.strip():
        return False
    return any(pattern.search(text) for pattern in _QUOTA_ERROR_PATTERNS)


def _valid_nonneg_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _local_iso(timestamp_seconds: float | None) -> str | None:
    if timestamp_seconds is None or not _valid_nonneg_number(timestamp_seconds):
        return None
    try:
        tz = datetime.now().astimezone().tzinfo
        return datetime.fromtimestamp(timestamp_seconds, tz=tz).isoformat(timespec='seconds')
    except (OSError, OverflowError, ValueError):
        return None


@dataclass(frozen=True)
class WindowReading:
    used_percent: int | float
    window_minutes: int | float
    resets_at_ms: int | float


@dataclass(frozen=True)
class PoolReading:
    status: str | None
    updated_at_ms: int | float | None
    windows: tuple[WindowReading, ...] = ()
    malformed: bool = False


@dataclass(frozen=True)
class AccountReading:
    account_id: str = field(repr=False)
    label: str
    active: bool
    pools: dict[str, PoolReading] = field(default_factory=dict)


@dataclass(frozen=True)
class Snapshot:
    checked_at: float
    pools: dict[str, PoolReading] = field(default_factory=dict)
    antigravity_accounts: tuple[AccountReading, ...] = ()
    reason: str | None = None


@dataclass(frozen=True)
class SwitchPlan:
    pool: str
    provider: str
    target_account_id: str = field(repr=False)
    from_account_id: str | None = field(repr=False)
    from_label: str
    to_label: str


class QuotaSource:
    """Pluggable quota backend."""

    def read(self) -> Snapshot:
        raise NotImplementedError

    def select_account(self, account_id: str) -> tuple[bool, str | None]:
        raise NotImplementedError


def _parse_window(raw) -> tuple[WindowReading | None, bool]:
    if raw is None:
        return None, False
    if not isinstance(raw, dict):
        return None, True
    used = raw.get('usedPercent')
    window_minutes = raw.get('windowMinutes')
    resets_at = raw.get('resetsAt')
    if not (_valid_nonneg_number(used) and _valid_nonneg_number(window_minutes) and _valid_nonneg_number(resets_at)):
        return None, True
    wm = int(window_minutes) if isinstance(window_minutes, float) and window_minutes.is_integer() else window_minutes
    return WindowReading(used_percent=used, window_minutes=wm, resets_at_ms=resets_at), False


def _parse_standard_pool(raw) -> PoolReading:
    if not isinstance(raw, dict):
        return PoolReading(status=None, updated_at_ms=None, malformed=True)
    status = raw.get('status')
    updated_at = raw.get('updatedAt')
    if not isinstance(status, str):
        return PoolReading(status=None, updated_at_ms=None, malformed=True)
    if status != 'ok':
        return PoolReading(status=status, updated_at_ms=updated_at if _valid_nonneg_number(updated_at) else None)
    if not _valid_nonneg_number(updated_at):
        return PoolReading(status=status, updated_at_ms=None, malformed=True)
    windows = []
    for key in ('session', 'weekly'):
        if key not in raw:
            continue
        window, bad = _parse_window(raw.get(key))
        if bad:
            return PoolReading(status=status, updated_at_ms=updated_at, malformed=True)
        if window is not None:
            windows.append(window)
    return PoolReading(status=status, updated_at_ms=updated_at, windows=tuple(windows))


def _parse_antigravity_pools(raw) -> dict[str, PoolReading]:
    if not isinstance(raw, dict):
        return {p: PoolReading(status=None, updated_at_ms=None, malformed=True) for p in ANTIGRAVITY_POOLS}
    status = raw.get('status')
    updated_at = raw.get('updatedAt')
    if not isinstance(status, str):
        return {p: PoolReading(status=None, updated_at_ms=None, malformed=True) for p in ANTIGRAVITY_POOLS}
    if status != 'ok':
        ts = updated_at if _valid_nonneg_number(updated_at) else None
        return {p: PoolReading(status=status, updated_at_ms=ts) for p in ANTIGRAVITY_POOLS}
    if not _valid_nonneg_number(updated_at):
        return {p: PoolReading(status=status, updated_at_ms=None, malformed=True) for p in ANTIGRAVITY_POOLS}
    buckets = raw.get('buckets')
    if not isinstance(buckets, list):
        return {p: PoolReading(status=status, updated_at_ms=updated_at, malformed=True) for p in ANTIGRAVITY_POOLS}
    grouped: dict[str, list[WindowReading]] = {p: [] for p in ANTIGRAVITY_POOLS}
    bad_pools: set[str] = set()
    for bucket in buckets:
        if not isinstance(bucket, dict):
            return {p: PoolReading(status=status, updated_at_ms=updated_at, malformed=True) for p in ANTIGRAVITY_POOLS}
        pool = _ANTIGRAVITY_GROUPS.get(bucket.get('group'))
        if pool is None:
            continue
        window, bad = _parse_window(bucket)
        if bad or window is None:
            bad_pools.add(pool)
        else:
            grouped[pool].append(window)
    readings: dict[str, PoolReading] = {}
    for pool in ANTIGRAVITY_POOLS:
        if pool in bad_pools:
            readings[pool] = PoolReading(status=status, updated_at_ms=updated_at, malformed=True)
        elif grouped[pool]:
            readings[pool] = PoolReading(status=status, updated_at_ms=updated_at, windows=tuple(grouped[pool]))
        else:
            readings[pool] = PoolReading(status=status, updated_at_ms=updated_at, windows=())
    return readings


def parse_orca_snapshot(data, checked_at: float) -> Snapshot:
    """Extract only whitelisted quota fields from `orca account list --json` output."""
    if not isinstance(data, dict):
        return Snapshot(checked_at=checked_at, reason='bad_data')
    if data.get('ok') is not True:
        return Snapshot(checked_at=checked_at, reason='source_unavailable')
    result = data.get('result')
    if not isinstance(result, dict):
        return Snapshot(checked_at=checked_at, reason='bad_data')
    rate_limits = result.get('rateLimits')
    if not isinstance(rate_limits, dict):
        return Snapshot(checked_at=checked_at, reason='bad_data')

    pools: dict[str, PoolReading] = {}
    for pool_id in ('codex', 'claude'):
        if pool_id in rate_limits and rate_limits[pool_id] is not None:
            pools[pool_id] = _parse_standard_pool(rate_limits[pool_id])

    accounts: list[AccountReading] = []
    raw_accounts = rate_limits.get('antigravityAccounts')
    if isinstance(raw_accounts, list):
        for idx, entry in enumerate(raw_accounts, start=1):
            label = f'账号 {idx}'
            if not isinstance(entry, dict):
                continue
            account_id = entry.get('accountId')
            if not isinstance(account_id, str) or not account_id:
                continue
            active = entry.get('active') is True
            acc_pools = _parse_antigravity_pools(entry.get('rateLimits')) if 'rateLimits' in entry else {}
            accounts.append(AccountReading(account_id=account_id, label=label, active=active, pools=acc_pools))

    if 'antigravity' in rate_limits and rate_limits['antigravity'] is not None:
        pools.update(_parse_antigravity_pools(rate_limits['antigravity']))
    else:
        active_acc = next((acc for acc in accounts if acc.active), None)
        if active_acc is not None and active_acc.pools:
            pools.update(active_acc.pools)

    return Snapshot(checked_at=checked_at, pools=pools, antigravity_accounts=tuple(accounts), reason=None)


class OrcaQuotaSource(QuotaSource):
    """QuotaSource backed by the local Orca CLI."""

    def __init__(self, orca_cli: str | None = None, timeout_seconds: float = 10,
                 clock: Callable[[], float] = time.time):
        self.orca_cli = orca_cli
        self.timeout_seconds = timeout_seconds
        self.clock = clock

    def _run_orca(self, args: list[str]) -> tuple[dict | None, str | None]:
        cli = resolve_orca_cli(self.orca_cli)
        if not cli:
            return None, 'source_unavailable'
        cwd = str(Path.home()) if Path.home().is_dir() else os.getcwd()
        env = os.environ.copy()
        try:
            process = spawn_process([cli, *args, '--json'], cwd, env)
        except SpawnError:
            return None, 'source_unavailable'
        stdout_bytes = b''
        timed_out = False
        rc = None
        try:
            if isinstance(process, subprocess.Popen):
                try:
                    stdout_bytes, _ = process.communicate(timeout=self.timeout_seconds)
                    rc = process.returncode
                except subprocess.TimeoutExpired:
                    timed_out = True
                    try:
                        terminate_tree(process)
                    except (OSError, subprocess.SubprocessError):
                        pass
                    try:
                        process.communicate(timeout=2)
                    except (OSError, subprocess.SubprocessError, ValueError):
                        pass
            else:
                # WindowsProcess path
                chunks: list[bytes] = []

                def drain(stream, collect):
                    try:
                        while True:
                            chunk = stream.read(65536)
                            if not chunk:
                                break
                            if collect and sum(len(c) for c in chunks) < MAX_ORCA_STDOUT_BYTES:
                                chunks.append(chunk)
                    except OSError:
                        pass

                out_t = threading.Thread(target=drain, args=(process.stdout, True), daemon=True)
                err_t = threading.Thread(target=drain, args=(process.stderr, False), daemon=True)
                out_t.start()
                err_t.start()
                try:
                    rc = process.wait(self.timeout_seconds)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    try:
                        terminate_tree(process)
                    except (OSError, subprocess.SubprocessError):
                        pass
                out_t.join(2)
                err_t.join(2)
                stdout_bytes = b''.join(chunks)
        except (OSError, subprocess.SubprocessError):
            try:
                terminate_tree(process)
            except (OSError, subprocess.SubprocessError):
                pass
            return None, 'source_unavailable'
        finally:
            if not isinstance(process, subprocess.Popen):
                try:
                    process.close_tree()
                except Exception:
                    pass
                try:
                    process.close()
                except Exception:
                    pass

        if timed_out:
            return None, 'timeout'
        if rc != 0:
            return None, 'source_unavailable'
        if len(stdout_bytes) > MAX_ORCA_STDOUT_BYTES:
            return None, 'bad_data'
        try:
            data = json.loads(stdout_bytes.decode('utf-8', errors='replace'))
        except ValueError:
            return None, 'bad_data'
        if not isinstance(data, dict):
            return None, 'bad_data'
        return data, None

    def read(self) -> Snapshot:
        checked_at = self.clock()
        data, reason = self._run_orca(['account', 'list'])
        if reason is not None:
            return Snapshot(checked_at=checked_at, reason=reason)
        return parse_orca_snapshot(data, checked_at)

    def select_account(self, account_id: str) -> tuple[bool, str | None]:
        if not isinstance(account_id, str) or not account_id:
            return False, 'switch_failed'
        data, reason = self._run_orca(['account', 'select', '--agent', 'antigravity', '--account', account_id])
        if reason is not None:
            return False, reason if reason in {'timeout', 'source_unavailable'} else 'switch_failed'
        if data and data.get('ok') is True:
            return True, None
        return False, 'switch_failed'


class QuotaManager:
    """Thread-safe cache, single-flight refresher, evaluator and switch coordinator."""

    def __init__(self, source: QuotaSource, options: dict | None = None,
                 clock: Callable[[], float] = time.time):
        cfg = dict(DEFAULT_QUOTA_OPTIONS)
        if options:
            cfg.update(options)
        self.source = source
        self.clock = clock
        self.warn_percent = cfg['warn_percent']
        self.block_percent = cfg['block_percent']
        self.cache_seconds = cfg['cache_seconds']
        self.fail_cache_seconds = min(FAIL_CACHE_SECONDS, cfg['cache_seconds'])
        self.timeout_seconds = cfg['timeout_seconds']
        self.auto_switch = bool(cfg['auto_switch'])
        self.switch_below_percent = cfg['switch_below_percent']
        self.switch_cooldown_seconds = cfg['switch_cooldown_seconds']

        self._cond = threading.Condition()
        self._snapshot: Snapshot | None = None
        self._cache_expires_at: float = 0.0
        self._inflight: bool = False
        self._generation: int = 0
        self._invalidated_pools: set[str] = set()
        self._closed: bool = False
        self._last_switch_at: float | None = None

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def invalidate(self, pool: str | None = None) -> None:
        with self._cond:
            if pool is None:
                self._snapshot = None
                self._cache_expires_at = 0.0
                self._invalidated_pools.clear()
            elif pool in QUOTA_POOLS:
                self._invalidated_pools.add(pool)

    def _is_cache_valid_locked(self, now: float, pool: str | None = None) -> bool:
        if self._snapshot is None:
            return False
        if now >= self._cache_expires_at:
            return False
        if pool is not None and pool in self._invalidated_pools:
            return False
        return True

    @staticmethod
    def _has_expired_window(snapshot: Snapshot | None, pool: str, now: float) -> bool:
        if snapshot is None or snapshot.reason is not None:
            return False
        reading = snapshot.pools.get(pool)
        if reading is None or reading.malformed or reading.status != 'ok':
            return False
        return any((w.resets_at_ms / 1000.0) <= now for w in reading.windows)

    def _refresh(self, *, force: bool = False, pool: str | None = None) -> tuple[Snapshot | None, str | None]:
        """Single-flight refresh. Never raises; total wait bounded by timeout_seconds."""
        deadline = time.monotonic() + self.timeout_seconds
        with self._cond:
            now = self.clock()
            if not force and self._is_cache_valid_locked(now, pool):
                if pool is None or not self._has_expired_window(self._snapshot, pool, now):
                    return self._snapshot, None
            if self._inflight:
                start_gen = self._generation
                while self._inflight and self._generation == start_gen and not self._closed:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None, 'timeout'
                    self._cond.wait(timeout=remaining)
                if self._closed:
                    return None, 'source_unavailable'
                if self._generation == start_gen:
                    return None, 'timeout'
                return self._snapshot, None
            if self._closed:
                return None, 'source_unavailable'
            self._inflight = True

        # Execute external read outside the condition lock.
        try:
            snap = self.source.read()
            if not isinstance(snap, Snapshot):
                snap = Snapshot(checked_at=self.clock(), reason='bad_data')
        except Exception:
            snap = Snapshot(checked_at=self.clock(), reason='source_unavailable')

        with self._cond:
            now = self.clock()
            ttl = self.cache_seconds if snap.reason is None else self.fail_cache_seconds
            self._snapshot = snap
            self._cache_expires_at = now + ttl
            self._invalidated_pools.clear()
            self._generation += 1
            self._inflight = False
            self._cond.notify_all()
            return snap, None

    def refresh_for_pool(self, pool: str) -> dict:
        """Refresh cache if needed (expired, invalidated, or expired resetsAt window), then evaluate."""
        if pool not in QUOTA_POOLS:
            return self._unknown_result(pool, 'bad_data', self.clock())
        snap, wait_reason = self._refresh(force=False, pool=pool)
        now = self.clock()
        if wait_reason is not None:
            return self._unknown_result(pool, wait_reason, now)
        return self._evaluate_snapshot(snap, pool, now)

    def refresh_async(self) -> bool:
        """Trigger a single background refresh if cache is expired or invalidated."""
        with self._cond:
            if self._closed or self._inflight:
                return False
            now = self.clock()
            if self._snapshot is not None and now < self._cache_expires_at and not self._invalidated_pools:
                return False

        def worker():
            try:
                self._refresh(force=False)
            except Exception:
                pass

        threading.Thread(target=worker, name='agent-hub-quota-refresh', daemon=True).start()
        return True

    def peek(self, pool: str) -> dict:
        """Read-only cache lookup; never starts an external process."""
        now = self.clock()
        if pool not in QUOTA_POOLS:
            return self._unknown_result(pool, 'bad_data', now)
        with self._cond:
            snap = self._snapshot
            if snap is None:
                return self._unknown_result(pool, 'source_unavailable', now)
            if pool in self._invalidated_pools or now >= self._cache_expires_at:
                return self._unknown_result(pool, 'stale', snap.checked_at)
        return self._evaluate_snapshot(snap, pool, now)

    def _active_account(self, snapshot: Snapshot | None) -> AccountReading | None:
        if snapshot is None:
            return None
        return next((acc for acc in snapshot.antigravity_accounts if acc.active), None)

    def _unknown_result(self, pool: str, reason: str, checked_at: float, account: str | None = None) -> dict:
        result = {
            'pool': pool,
            'state': 'unknown',
            'used_percent': None,
            'window_minutes': None,
            'resets_at': None,
            'checked_at': _local_iso(checked_at),
            'reason': reason,
        }
        if pool in ANTIGRAVITY_POOLS:
            result['account'] = account
        return result

    def _evaluate_reading(self, pool: str, reading: PoolReading | None, now: float,
                          checked_at: float, account_label: str | None) -> dict:
        if reading is None:
            return self._unknown_result(pool, 'source_unavailable', checked_at, account_label)
        if reading.malformed:
            return self._unknown_result(pool, 'bad_data', checked_at, account_label)
        if reading.status != 'ok':
            reason = 'source_unavailable' if reading.status == 'unavailable' else 'bad_data'
            return self._unknown_result(pool, reason, checked_at, account_label)
        if not _valid_nonneg_number(reading.updated_at_ms):
            return self._unknown_result(pool, 'bad_data', checked_at, account_label)
        updated_s = reading.updated_at_ms / 1000.0
        if now - updated_s > STALE_SECONDS:
            return self._unknown_result(pool, 'stale', checked_at, account_label)

        active_windows = []
        for w in reading.windows:
            if not (_valid_nonneg_number(w.used_percent)
                    and _valid_nonneg_number(w.window_minutes)
                    and _valid_nonneg_number(w.resets_at_ms)):
                return self._unknown_result(pool, 'bad_data', checked_at, account_label)
            if (w.resets_at_ms / 1000.0) > now:
                active_windows.append(w)
        if not active_windows:
            return self._unknown_result(pool, 'stale', checked_at, account_label)

        tightest = max(active_windows, key=lambda w: w.used_percent)
        if tightest.used_percent >= self.block_percent:
            state = 'exhausted'
        elif tightest.used_percent >= self.warn_percent:
            state = 'tight'
        else:
            state = 'normal'

        result = {
            'pool': pool,
            'state': state,
            'used_percent': tightest.used_percent,
            'window_minutes': tightest.window_minutes,
            'resets_at': _local_iso(tightest.resets_at_ms / 1000.0),
            'checked_at': _local_iso(checked_at),
        }
        if pool in ANTIGRAVITY_POOLS:
            result['account'] = account_label
        return result

    def _evaluate_snapshot(self, snapshot: Snapshot | None, pool: str, now: float) -> dict:
        if snapshot is None:
            return self._unknown_result(pool, 'source_unavailable', now)
        active = self._active_account(snapshot) if pool in ANTIGRAVITY_POOLS else None
        account_label = active.label if active is not None else None
        if snapshot.reason is not None:
            return self._unknown_result(pool, snapshot.reason, snapshot.checked_at, account_label)
        reading = snapshot.pools.get(pool)
        return self._evaluate_reading(pool, reading, now, snapshot.checked_at, account_label)

    def plan_switch(self, pool: str, used_pools: set[str] | frozenset[str]) -> tuple[SwitchPlan | None, str | None]:
        """Decide whether an exhausted Antigravity pool can auto-switch to another account.

        Cache-only; never runs external commands. Returns (SwitchPlan, None) or (None, reason_or_None).
        """
        if not self.auto_switch or pool not in ANTIGRAVITY_POOLS:
            return None, None
        now = self.clock()
        with self._cond:
            if self._closed:
                return None, None
            snap = self._snapshot
            if snap is None or snap.reason is not None or now >= self._cache_expires_at or pool in self._invalidated_pools:
                return None, None
            if self._last_switch_at is not None and (now - self._last_switch_at) < self.switch_cooldown_seconds:
                return None, 'cooldown'

        current_status = self._evaluate_snapshot(snap, pool, now)
        if current_status['state'] != 'exhausted':
            return None, None
        active = self._active_account(snap)
        from_id = active.account_id if active is not None else None
        from_label = active.label if active is not None else '账号 ?'

        other_used_pools = [p for p in ANTIGRAVITY_POOLS if p != pool and p in used_pools]
        current_other_states = {
            op: self._evaluate_snapshot(snap, op, now)['state']
            for op in other_used_pools
        }

        best_candidate: tuple[float, AccountReading] | None = None
        for candidate in snap.antigravity_accounts:
            if candidate.active or (from_id is not None and candidate.account_id == from_id):
                continue
            cand_status = self._evaluate_reading(
                pool, candidate.pools.get(pool), now, snap.checked_at, candidate.label)
            if cand_status['state'] == 'unknown':
                continue
            if cand_status['used_percent'] >= self.switch_below_percent:
                continue
            # Do not degrade another Antigravity pool currently used by a configured local executor
            # from available (normal/tight) to exhausted.
            hurts_other = False
            for op in other_used_pools:
                if current_other_states[op] in {'normal', 'tight'}:
                    cand_op = self._evaluate_reading(
                        op, candidate.pools.get(op), now, snap.checked_at, candidate.label)
                    if cand_op['state'] == 'exhausted':
                        hurts_other = True
                        break
            if hurts_other:
                continue
            if best_candidate is None or cand_status['used_percent'] < best_candidate[0]:
                best_candidate = (cand_status['used_percent'], candidate)

        if best_candidate is None:
            return None, None
        target = best_candidate[1]
        return SwitchPlan(
            pool=pool,
            provider='antigravity',
            target_account_id=target.account_id,
            from_account_id=from_id,
            from_label=from_label,
            to_label=target.label,
        ), None

    def execute_switch(self, plan: SwitchPlan) -> dict:
        """Execute account switch outside Service.lock, then invalidate and verify via fresh read."""
        with self._cond:
            if self._closed:
                return {'ok': False, 'reason': 'source_unavailable',
                        'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}
            now = self.clock()
            if self._last_switch_at is not None and (now - self._last_switch_at) < self.switch_cooldown_seconds:
                return {'ok': False, 'reason': 'cooldown',
                        'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}
            # Cooldown starts on every attempt so failed/unclear switches do not flap.
            self._last_switch_at = now

        try:
            ok, reason = self.source.select_account(plan.target_account_id)
        except Exception:
            ok, reason = False, 'switch_failed'

        self.invalidate()
        if not ok:
            return {'ok': False, 'reason': reason or 'switch_failed',
                    'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}

        snap, wait_reason = self._refresh(force=True, pool=plan.pool)
        if wait_reason is not None or snap is None or snap.reason is not None:
            return {'ok': False, 'reason': wait_reason or (snap.reason if snap else 'switch_unconfirmed'),
                    'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}

        active = self._active_account(snap)
        if active is None or active.account_id != plan.target_account_id:
            return {'ok': False, 'reason': 'switch_unconfirmed',
                    'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}

        new_status = self.peek(plan.pool)
        if new_status['state'] == 'exhausted':
            return {'ok': False, 'reason': 'still_exhausted',
                    'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}

        return {'ok': True, 'reason': None,
                'from_label': plan.from_label, 'to_label': active.label, 'pool': plan.pool}
