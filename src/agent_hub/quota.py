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
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time

from .orca_board import resolve_orca_cli
from .processes import SpawnError, spawn_process, stop_descendants, terminate_tree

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
CANDIDATE_STALE_SECONDS = 6 * 3600
FAIL_CACHE_SECONDS = 60
QUOTA_FLOW_MAX_SECONDS = 55.0
MAX_ORCA_STDOUT_BYTES = 2 * 1024 * 1024

LOGGER = logging.getLogger(__name__)

DEFAULT_QUOTA_OPTIONS = {
    'enabled': False,
    'warn_percent': 80,
    'block_percent': 95,
    'cache_seconds': 120,
    'near_limit_cache_seconds': 15,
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


# The source reports this for a few seconds after an account change, before the new reading arrives.
REFRESHING_STATUS = 'fetching'
REFRESHING_RECHECK_SECONDS = 1.0
SWITCH_SETTLE_SECONDS = 15.0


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


def adapter_quota_provider(adapter) -> str | None:
    if adapter is None:
        return None
    provider = getattr(adapter, 'quota_provider', None)
    if isinstance(provider, str) and provider:
        return provider
    return pool_provider(adapter_quota_pool(adapter))


def is_quota_error_text(text: str | None) -> bool:
    if not isinstance(text, str) or not text.strip():
        return False
    return any(pattern.search(text) for pattern in _QUOTA_ERROR_PATTERNS)


def _valid_nonneg_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _valid_percent(value) -> bool:
    return _valid_nonneg_number(value) and value <= 100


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
    idle_minutes: tuple[int | float, ...] = ()  # Display only: zero usage without a reset time.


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
    protected_other_pools: tuple[str, ...] = ()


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
    if not (_valid_percent(used) and _valid_nonneg_number(window_minutes) and _valid_nonneg_number(resets_at)):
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
    idle = {p: [] for p in ANTIGRAVITY_POOLS}
    bad_pools: set[str] = set()
    for bucket in buckets:
        if not isinstance(bucket, dict):
            return {p: PoolReading(status=status, updated_at_ms=updated_at, malformed=True) for p in ANTIGRAVITY_POOLS}
        pool = _ANTIGRAVITY_GROUPS.get(bucket.get('group'))
        if pool is None:
            continue
        minutes = bucket.get('windowMinutes')
        if (bucket.get('resetsAt') is None and _valid_percent(bucket.get('usedPercent'))
                and bucket['usedPercent'] == 0 and _valid_nonneg_number(minutes) and minutes > 0):
            idle[pool].append(minutes)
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
        elif idle[pool]:
            # Keep missing resets invalid for dispatch and account switching.
            readings[pool] = PoolReading(status, updated_at, windows=tuple(grouped[pool]),
                                         malformed=True, idle_minutes=tuple(idle[pool]))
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
        self._call_deadline = threading.local()

    def _effective_timeout(self) -> float | None:
        dl = getattr(self._call_deadline, 'value', None)
        if dl is None:
            return self.timeout_seconds
        remaining = dl - time.monotonic()
        if remaining <= 0:
            return None
        return min(self.timeout_seconds, remaining)

    def _run_orca(self, args: list[str]) -> tuple[dict | None, str | None]:
        timeout = self._effective_timeout()
        if timeout is None:
            return None, 'timeout'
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
                    stdout_bytes, _ = process.communicate(timeout=timeout)
                    rc = process.returncode
                except subprocess.TimeoutExpired:
                    timed_out = True
                    try:
                        terminate_tree(process)
                    except (OSError, subprocess.SubprocessError):
                        pass
                    # terminate_tree stops once the leader exits; members that ignore SIGTERM or
                    # outlive the leader still hold the group (and our pipes).
                    stop_descendants({}, process.pid)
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
                    rc = process.wait(timeout)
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
        self.near_limit_cache_seconds = min(cfg['near_limit_cache_seconds'], self.cache_seconds)
        self.fail_cache_seconds = min(FAIL_CACHE_SECONDS, cfg['cache_seconds'])
        self.timeout_seconds = cfg['timeout_seconds']
        self.auto_switch = bool(cfg['auto_switch'])
        self.switch_below_percent = cfg['switch_below_percent']
        self.switch_cooldown_seconds = cfg['switch_cooldown_seconds']

        self._cond = threading.Condition()
        self._good_snapshot: Snapshot | None = None
        self._good_fetched_at: float = 0.0
        self._good_expires_at: float = 0.0
        self._good_epoch: int = -1
        self._last_fail_snap: Snapshot | None = None
        self._fail_backoff_until: float = 0.0
        self._inflight: bool = False
        self._inflight_epoch: int = -1
        self._generation: int = 0
        self._epoch: int = 0
        self._last_completed_epoch: int = -1
        self._last_completed_snap: Snapshot | None = None
        self._invalidated_pools: set[str] = set()
        self._closed: bool = False
        self._last_switch_at: float | None = None

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def invalidate(self, pool: str | None = None) -> None:
        with self._cond:
            self._epoch += 1
            self._fail_backoff_until = 0.0
            if pool is None:
                self._good_snapshot = None
                self._good_fetched_at = 0.0
                self._good_expires_at = 0.0
                self._good_epoch = -1
                self._last_fail_snap = None
                self._invalidated_pools.clear()
            elif pool in QUOTA_POOLS:
                self._invalidated_pools.add(pool)
            self._cond.notify_all()

    def _is_good_valid_locked(self, now: float, pool: str | None = None) -> bool:
        if self._good_snapshot is None or now >= self._good_expires_at:
            return False
        if pool is not None and pool in self._invalidated_pools:
            return False
        return True

    def _needs_early_refresh_locked(self, pool: str | None, now: float) -> bool:
        if pool is None or self._good_snapshot is None:
            return False
        age = now - self._good_fetched_at
        reading = self._good_snapshot.pools.get(pool)
        if reading is not None and reading.status == REFRESHING_STATUS:
            return age >= REFRESHING_RECHECK_SECONDS
        if reading is not None and not reading.malformed and reading.status == 'ok':
            for w in reading.windows:
                resets_s = w.resets_at_ms / 1000.0
                if resets_s <= now:
                    if self._good_fetched_at < resets_s:
                        return True
                    if age >= self.near_limit_cache_seconds:
                        return True
        status = self._evaluate_snapshot(self._good_snapshot, pool, now)
        if status['state'] == 'unknown' and age >= self.fail_cache_seconds:
            return True
        if status['state'] in {'tight', 'exhausted'} and age >= self.near_limit_cache_seconds:
            return True
        return False

    def _call_source_read(self, deadline: float | None) -> Snapshot:
        local = getattr(self.source, '_call_deadline', None)
        if local is not None:
            prev = getattr(local, 'value', None)
            local.value = deadline
            try:
                return self.source.read()
            finally:
                local.value = prev
        return self.source.read()

    def _call_source_select(self, account_id: str, deadline: float | None) -> tuple[bool, str | None]:
        local = getattr(self.source, '_call_deadline', None)
        if local is not None:
            prev = getattr(local, 'value', None)
            local.value = deadline
            try:
                return self.source.select_account(account_id)
            finally:
                local.value = prev
        return self.source.select_account(account_id)

    def _wait_timed_out_locked(self) -> tuple[None, str]:
        # Same rule as a failed read: the reading that needed a refresh must not be used any more.
        self._good_snapshot = None
        return None, 'timeout'

    def _refresh(self, *, force: bool = False, pool: str | None = None,
                 deadline: float | None = None) -> tuple[Snapshot | None, str | None]:
        """Single-flight refresh with epoch fencing. Never raises; total wait bounded."""
        max_wait = time.monotonic() + self.timeout_seconds
        effective_deadline = max_wait if deadline is None else min(max_wait, deadline)
        with self._cond:
            target_epoch = self._epoch
            while True:
                if self._closed:
                    return None, 'source_unavailable'
                now = self.clock()
                if not force:
                    if self._is_good_valid_locked(now, pool) and self._good_epoch >= target_epoch:
                        if not self._needs_early_refresh_locked(pool, now):
                            return self._good_snapshot, None
                    elif now < self._fail_backoff_until and self._last_fail_snap is not None:
                        return self._last_fail_snap, None
                if self._inflight:
                    start_gen = self._generation
                    inflight_epoch = self._inflight_epoch
                    while self._inflight and self._generation == start_gen and not self._closed:
                        remaining = effective_deadline - time.monotonic()
                        if remaining <= 0:
                            return self._wait_timed_out_locked()
                        self._cond.wait(timeout=remaining)
                    if self._closed:
                        return None, 'source_unavailable'
                    if self._inflight:
                        return self._wait_timed_out_locked()
                    if (inflight_epoch >= target_epoch
                            and self._last_completed_epoch == inflight_epoch
                            and self._epoch == inflight_epoch):
                        return self._last_completed_snap, None
                    # The in-flight read started before our target epoch or was superseded; loop to re-check/start fresh.
                    target_epoch = max(target_epoch, self._epoch)
                    continue
                if effective_deadline - time.monotonic() <= 0:
                    return self._wait_timed_out_locked()
                read_epoch = self._epoch
                self._inflight = True
                self._inflight_epoch = read_epoch
                break

        # Execute external read outside the condition lock.
        try:
            snap = self._call_source_read(effective_deadline)
            if not isinstance(snap, Snapshot):
                snap = Snapshot(checked_at=self.clock(), reason='bad_data')
        except Exception:
            snap = Snapshot(checked_at=self.clock(), reason='source_unavailable')

        with self._cond:
            now = self.clock()
            self._inflight = False
            self._inflight_epoch = -1
            self._generation += 1
            if self._epoch == read_epoch:
                self._last_completed_epoch = read_epoch
                self._last_completed_snap = snap
                if snap.reason is None:
                    self._good_snapshot = snap
                    self._good_fetched_at = now
                    self._good_expires_at = now + self.cache_seconds
                    self._good_epoch = read_epoch
                    self._last_fail_snap = None
                    self._fail_backoff_until = 0.0
                    self._invalidated_pools.clear()
                else:
                    # A failed query means "unknown": never keep blocking on the previous reading.
                    self._good_snapshot = None
                    self._last_fail_snap = snap
                    self._fail_backoff_until = now + self.fail_cache_seconds
            else:
                # Epoch changed while read was in flight: do not cache or clear invalidation.
                self._last_completed_epoch = -1
                self._last_completed_snap = None
            self._cond.notify_all()
            return snap, None

    def refresh_for_pool(self, pool: str, *, deadline: float | None = None) -> dict:
        """Refresh cache if needed (expired, invalidated, near-limit, or expired resetsAt), then evaluate."""
        if pool not in QUOTA_POOLS:
            return self._unknown_result(pool, 'bad_data', self.clock())
        snap, wait_reason = self._refresh(force=False, pool=pool, deadline=deadline)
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
            if self._is_good_valid_locked(now) and not self._invalidated_pools:
                return False
            if now < self._fail_backoff_until:
                return False

        def worker():
            try:
                self._refresh(force=False)
            except Exception:
                pass

        threading.Thread(target=worker, name='agent-hub-quota-refresh', daemon=True).start()
        return True

    def peek(self, pool: str, *, include_windows: bool = False) -> dict:
        """Read-only cache lookup; never starts an external process."""
        now = self.clock()
        if pool not in QUOTA_POOLS:
            return self._unknown_result(pool, 'bad_data', now)
        with self._cond:
            if self._is_good_valid_locked(now, pool):
                snap = self._good_snapshot
            elif self._last_fail_snap is not None and now < self._fail_backoff_until:
                snap = self._last_fail_snap
            elif self._good_snapshot is not None:
                return self._unknown_result(pool, 'stale', self._good_snapshot.checked_at)
            else:
                return self._unknown_result(pool, 'source_unavailable', now)
        result = self._evaluate_snapshot(snap, pool, now)
        reading = snap.pools.get(pool) if include_windows and snap.reason is None else None
        if reading and (result['state'] != 'unknown' or
                        (reading.idle_minutes and now - reading.updated_at_ms / 1000 <= STALE_SECONDS)):
            # The validated snapshot is shared with dispatch. Only project public window fields.
            result['windows'] = [
                {'used_percent': w.used_percent, 'window_minutes': w.window_minutes,
                 'resets_at': _local_iso(w.resets_at_ms / 1000.0),
                 'state': ('exhausted' if w.used_percent >= self.block_percent else
                           'tight' if w.used_percent >= self.warn_percent else 'normal')}
                for w in reading.windows
                if w.resets_at_ms / 1000.0 > now
            ]
            result['windows'].extend({'used_percent': 0, 'window_minutes': minutes,
                                      'resets_at': None, 'state': 'normal'} for minutes in reading.idle_minutes)
            result['windows'].sort(key=lambda w: w['window_minutes'])
        return result

    def _active_account(self, snapshot: Snapshot | None) -> AccountReading | None:
        if snapshot is None:
            return None
        return next((acc for acc in snapshot.antigravity_accounts if acc.active), None)

    def _unknown_result(self, pool: str, reason: str, checked_at: float,
                        account: str | None = None, updated_at: float | None = None) -> dict:
        result = {
            'pool': pool,
            'state': 'unknown',
            'used_percent': None,
            'window_minutes': None,
            'resets_at': None,
            'checked_at': _local_iso(checked_at),
            'updated_at': _local_iso(updated_at),
            'reason': reason,
        }
        if pool in ANTIGRAVITY_POOLS:
            result['account'] = account
        return result

    def _evaluate_reading(self, pool: str, reading: PoolReading | None, now: float,
                          checked_at: float, account_label: str | None) -> dict:
        if reading is None:
            return self._unknown_result(pool, 'source_unavailable', checked_at, account_label)
        updated_s = (reading.updated_at_ms / 1000.0) if _valid_nonneg_number(reading.updated_at_ms) else None
        if reading.malformed:
            return self._unknown_result(pool, 'bad_data', checked_at, account_label, updated_at=updated_s)
        if reading.status != 'ok':
            reason = 'source_unavailable' if reading.status == 'unavailable' else 'bad_data'
            return self._unknown_result(pool, reason, checked_at, account_label, updated_at=updated_s)
        if updated_s is None:
            return self._unknown_result(pool, 'bad_data', checked_at, account_label)
        if now - updated_s > STALE_SECONDS:
            return self._unknown_result(pool, 'stale', checked_at, account_label, updated_at=updated_s)

        active_windows = []
        for w in reading.windows:
            if not (_valid_percent(w.used_percent)
                    and _valid_nonneg_number(w.window_minutes)
                    and _valid_nonneg_number(w.resets_at_ms)):
                return self._unknown_result(pool, 'bad_data', checked_at, account_label, updated_at=updated_s)
            if (w.resets_at_ms / 1000.0) > now:
                active_windows.append(w)
        if not active_windows:
            return self._unknown_result(pool, 'stale', checked_at, account_label, updated_at=updated_s)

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
            'updated_at': _local_iso(updated_s),
        }
        if pool in ANTIGRAVITY_POOLS:
            result['account'] = account_label
        return result

    def _evaluate_candidate_reading(self, pool: str, reading: PoolReading | None, now: float,
                                    checked_at: float, account_label: str | None) -> dict:
        """Preliminary candidate evaluation: allows up to 6h staleness; expired windows count as 0%."""
        if reading is None:
            return self._unknown_result(pool, 'source_unavailable', checked_at, account_label)
        updated_s = (reading.updated_at_ms / 1000.0) if _valid_nonneg_number(reading.updated_at_ms) else None
        if reading.malformed:
            return self._unknown_result(pool, 'bad_data', checked_at, account_label, updated_at=updated_s)
        if reading.status != 'ok':
            reason = 'source_unavailable' if reading.status == 'unavailable' else 'bad_data'
            return self._unknown_result(pool, reason, checked_at, account_label, updated_at=updated_s)
        if updated_s is None:
            return self._unknown_result(pool, 'bad_data', checked_at, account_label)
        if now - updated_s > CANDIDATE_STALE_SECONDS:
            return self._unknown_result(pool, 'stale', checked_at, account_label, updated_at=updated_s)
        if not reading.windows:
            return self._unknown_result(pool, 'stale', checked_at, account_label, updated_at=updated_s)

        effective = []
        for w in reading.windows:
            if not (_valid_percent(w.used_percent)
                    and _valid_nonneg_number(w.window_minutes)
                    and _valid_nonneg_number(w.resets_at_ms)):
                return self._unknown_result(pool, 'bad_data', checked_at, account_label, updated_at=updated_s)
            used = 0 if (w.resets_at_ms / 1000.0) <= now else w.used_percent
            effective.append((used, w))

        max_used, tightest = max(effective, key=lambda pair: pair[0])
        if max_used >= self.block_percent:
            state = 'exhausted'
        elif max_used >= self.warn_percent:
            state = 'tight'
        else:
            state = 'normal'

        result = {
            'pool': pool,
            'state': state,
            'used_percent': max_used,
            'window_minutes': tightest.window_minutes,
            'resets_at': _local_iso(tightest.resets_at_ms / 1000.0),
            'checked_at': _local_iso(checked_at),
            'updated_at': _local_iso(updated_s),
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
            if not self._is_good_valid_locked(now, pool):
                return None, None
            snap = self._good_snapshot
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
        protected_other_pools = tuple(op for op in other_used_pools if current_other_states[op] != 'exhausted')

        best_candidate: tuple[float, AccountReading] | None = None
        for candidate in snap.antigravity_accounts:
            if candidate.active or (from_id is not None and candidate.account_id == from_id):
                continue
            cand_status = self._evaluate_candidate_reading(
                pool, candidate.pools.get(pool), now, snap.checked_at, candidate.label)
            if cand_status['state'] == 'unknown':
                continue
            if cand_status['used_percent'] >= self.switch_below_percent:
                continue
            # Do not switch if another locally-used Antigravity pool is not exhausted (including unknown)
            # and the candidate's reading for that pool is exhausted.
            hurts_other = False
            for op in protected_other_pools:
                cand_op = self._evaluate_candidate_reading(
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
            protected_other_pools=protected_other_pools,
        ), None

    def _rollback_account(self, plan: SwitchPlan, verify_fail_reason: str,
                          deadline: float | None) -> dict:
        """Attempt a single rollback to the original account and confirm it."""
        if not plan.from_account_id or (deadline is not None and deadline - time.monotonic() <= 0):
            self.invalidate()
            LOGGER.warning('quota switch rollback failed: account_uncertain (pool=%s)', plan.pool)
            return {'ok': False, 'reason': 'account_uncertain',
                    'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}

        try:
            rb_ok, _ = self._call_source_select(plan.from_account_id, deadline)
        except Exception:
            rb_ok = False
        self.invalidate()
        if not rb_ok:
            LOGGER.warning('quota switch rollback failed: account_uncertain (pool=%s)', plan.pool)
            return {'ok': False, 'reason': 'account_uncertain',
                    'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}

        rb_snap, rb_wait = self._read_settled(plan.pool, deadline)
        rb_active = (self._active_account(rb_snap)
                     if (rb_wait is None and rb_snap is not None and rb_snap.reason is None)
                     else None)
        if rb_active is None or rb_active.account_id != plan.from_account_id:
            self.invalidate()
            LOGGER.warning('quota switch rollback unconfirmed: account_uncertain (pool=%s)', plan.pool)
            return {'ok': False, 'reason': 'account_uncertain',
                    'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}

        return {'ok': False, 'reason': verify_fail_reason, 'rolled_back': True,
                'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}

    def _read_settled(self, pool: str, deadline: float | None) -> tuple[Snapshot | None, str | None]:
        """Force a read after a switch, waiting briefly while the source is still fetching."""
        settle_until = time.monotonic() + SWITCH_SETTLE_SECONDS
        if deadline is not None:
            settle_until = min(settle_until, deadline)
        while True:
            snap, wait_reason = self._refresh(force=True, pool=pool, deadline=settle_until)
            if wait_reason is not None or snap is None or snap.reason is not None:
                return snap, wait_reason
            reading = snap.pools.get(pool)
            if reading is None or reading.status != REFRESHING_STATUS:
                return snap, None
            pause_until = time.monotonic() + REFRESHING_RECHECK_SECONDS
            if pause_until >= settle_until:
                return snap, None
            with self._cond:
                while not self._closed and (remaining := pause_until - time.monotonic()) > 0:
                    self._cond.wait(timeout=remaining)
                if self._closed:
                    return None, 'source_unavailable'

    def execute_switch(self, plan: SwitchPlan, *, deadline: float | None = None) -> dict:
        """Execute account switch outside Service.lock, then immediately re-read and verify."""
        with self._cond:
            if self._closed:
                return {'ok': False, 'reason': 'source_unavailable',
                        'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}
            now = self.clock()
            if self._last_switch_at is not None and (now - self._last_switch_at) < self.switch_cooldown_seconds:
                return {'ok': False, 'reason': 'cooldown',
                        'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}
            if deadline is not None and deadline - time.monotonic() <= 0:
                return {'ok': False, 'reason': 'timeout',
                        'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}
            # Cooldown starts on every attempt so failed/unclear switches do not flap.
            self._last_switch_at = now
            self._epoch += 1

        try:
            ok, reason = self._call_source_select(plan.target_account_id, deadline)
        except Exception:
            ok, reason = False, 'switch_failed'

        self.invalidate()
        if not ok:
            return {'ok': False, 'reason': reason or 'switch_failed',
                    'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}

        snap, wait_reason = self._read_settled(plan.pool, deadline)
        if wait_reason is not None or snap is None or snap.reason is not None:
            # Query failed after switch succeeded: keep new account and allow dispatch, marking unverified.
            return {'ok': True, 'reason': None, 'verified': False,
                    'verify_reason': wait_reason or (snap.reason if snap else 'source_unavailable'),
                    'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}

        active = self._active_account(snap)
        if active is not None and active.account_id != plan.target_account_id:
            return {'ok': False, 'reason': 'switch_unconfirmed',
                    'from_label': plan.from_label, 'to_label': plan.to_label, 'pool': plan.pool}

        now = self.clock()
        to_label = active.label if active is not None else plan.to_label
        new_status = self._evaluate_snapshot(snap, plan.pool, now)
        verify_fail_reason = None
        if new_status['state'] == 'exhausted':
            verify_fail_reason = 'still_exhausted'
        else:
            for op in plan.protected_other_pools:
                if self._evaluate_snapshot(snap, op, now)['state'] == 'exhausted':
                    verify_fail_reason = 'other_pool_exhausted'
                    break

        if verify_fail_reason is not None:
            return self._rollback_account(plan, verify_fail_reason, deadline)
        if new_status['state'] == 'unknown':
            return {'ok': True, 'reason': None, 'verified': False,
                    'verify_reason': new_status.get('reason') or 'unknown',
                    'from_label': plan.from_label, 'to_label': to_label, 'pool': plan.pool}

        return {'ok': True, 'reason': None, 'verified': True,
                'from_label': plan.from_label, 'to_label': to_label, 'pool': plan.pool}
