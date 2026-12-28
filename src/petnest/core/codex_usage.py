"""Read Codex account quota and local token usage without handling auth secrets.

The installed Codex app-server supplies the signed-in account snapshot, rolling
rate limits, and account token totals. Local per-computer tokens are derived
from Codex's own token-count events under the returned ``codexHome`` directory.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
from queue import Empty, Queue
import re
import shutil
import subprocess
import sys
from threading import RLock, Thread
from time import monotonic
from typing import Any, Callable, Iterable, TextIO
import uuid


from petnest.core import codex_pricing

# Bundled version for callers constructing legacy fixtures. Live scans record
# the actual catalog used, even when a price update arrives mid-scan.
CODEX_USAGE_WEIGHT_VERSION = codex_pricing.active.version


class CodexUsageError(RuntimeError):
    """A safe, user-facing Codex usage lookup failure."""


class _TransientCodexUsageError(CodexUsageError):
    """An app-server transport failure that is safe to retry once."""


@dataclass(frozen=True, slots=True)
class CodexAccount:
    key: str
    label: str
    plan_type: str


@dataclass(frozen=True, slots=True)
class CodexRateWindow:
    used_percent: float
    window_duration_minutes: int | None
    resets_at: datetime | None

    @property
    def remaining_percent(self) -> float:
        return max(0.0, 100.0 - self.used_percent)

    @property
    def starts_at(self) -> datetime | None:
        if self.resets_at is None or self.window_duration_minutes is None:
            return None
        return self.resets_at - timedelta(minutes=self.window_duration_minutes)


@dataclass(frozen=True, slots=True)
class CodexRateLimit:
    limit_id: str
    limit_name: str | None
    plan_type: str | None
    primary: CodexRateWindow | None
    secondary: CodexRateWindow | None
    credit_balance: str | None
    has_credits: bool
    unlimited_credits: bool


@dataclass(frozen=True, slots=True)
class CodexRateLimitResetCredit:
    """One earned Codex rate-limit reset returned by app-server."""

    credit_id: str
    reset_type: str
    status: str
    granted_at: datetime | None = None
    expires_at: datetime | None = None
    title: str | None = None
    description: str | None = None


@dataclass(frozen=True, slots=True)
class CodexRateLimitResetAvailability:
    """Authoritative available count plus any reset-credit detail rows."""

    available_count: int
    credits: tuple[CodexRateLimitResetCredit, ...] = ()

    @property
    def expiry_epochs(self) -> tuple[int, ...]:
        dates = sorted(
            int(item.expires_at.timestamp()) for item in self.credits
            if item.status.casefold() == "available" and item.expires_at is not None
            and 0 < item.expires_at.timestamp() <= 4_102_444_800
        )
        return tuple(dates[:self.available_count])


@dataclass(frozen=True, slots=True)
class CodexTokenUsage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0
    total_tokens: int = 0
    requests: int = 0

    def __add__(self, other: "CodexTokenUsage") -> "CodexTokenUsage":
        return CodexTokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            cached_input_tokens=self.cached_input_tokens + other.cached_input_tokens,
            cache_write_input_tokens=self.cache_write_input_tokens + other.cache_write_input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            reasoning_output_tokens=self.reasoning_output_tokens + other.reasoning_output_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            requests=self.requests + other.requests,
        )


@dataclass(frozen=True, slots=True)
class CodexApiPricingBucket:
    """Aggregated, non-secret per-request pricing evidence for one model."""

    speed: str
    context: str
    requests: int
    total_tokens: int
    priced_tokens: int
    reference_usd: float


@dataclass(frozen=True, slots=True)
class CodexModelUsage:
    """One model's local usage within a quota window."""

    model: str
    uses: int = 0
    total_tokens: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    weighted_credits: float | None = None
    api_pricing: tuple[CodexApiPricingBucket, ...] = ()


@dataclass(frozen=True, slots=True)
class CodexReasoningUsage:
    """One reasoning-effort setting's model-turn count within a quota window."""

    effort: str
    uses: int = 0


@dataclass(frozen=True, slots=True)
class _UsageDetails:
    model_usage: tuple[CodexModelUsage, ...] = ()
    reasoning_usage: tuple[CodexReasoningUsage, ...] = ()
    fast_uses: int = 0
    standard_uses: int = 0
    weighted_credits: float | None = None
    weighted_complete: bool = False


@dataclass(frozen=True, slots=True)
class LocalCodexUsage:
    tokens: CodexTokenUsage = CodexTokenUsage()
    model_usage: tuple[CodexModelUsage, ...] = ()
    reasoning_usage: tuple[CodexReasoningUsage, ...] = ()
    weighted_credits: float | None = None
    weighted_complete: bool = True
    pending_tokens: CodexTokenUsage = CodexTokenUsage()
    anomaly_tokens: CodexTokenUsage = CodexTokenUsage()
    duplicate_events: int = 0
    fast_uses: int = 0
    standard_uses: int = 0
    observed_start_used_percent: float | None = None
    observed_end_used_percent: float | None = None
    files_scanned: int = 0
    files_skipped: int = 0
    pending_event_ids: tuple[str, ...] = ()
    pending_details: _UsageDetails = _UsageDetails()
    weight_version: int = field(default_factory=lambda: codex_pricing.active.version)

    @property
    def scan_status(self) -> str:
        if self.tokens.requests > 0 or self.tokens.total_tokens > 0:
            return "matched"
        if self.files_scanned > 0:
            return "no_matching_events"
        if self.files_skipped > 0:
            return "unreadable_files"
        return "no_session_files"

    @property
    def observed_quota_change(self) -> float | None:
        if self.observed_start_used_percent is None or self.observed_end_used_percent is None:
            return None
        return max(0.0, self.observed_end_used_percent - self.observed_start_used_percent)


@dataclass(frozen=True, slots=True)
class AccountTokenSummary:
    lifetime_tokens: int | None = None
    peak_daily_tokens: int | None = None
    current_streak_days: int | None = None
    longest_streak_days: int | None = None
    longest_running_turn_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class DailyTokenUsage:
    start_date: date
    tokens: int


@dataclass(frozen=True, slots=True)
class CodexUsageReport:
    account: CodexAccount
    rate_limits: tuple[CodexRateLimit, ...]
    primary_limit: CodexRateLimit
    account_tokens: AccountTokenSummary
    daily_usage: tuple[DailyTokenUsage, ...]
    local_usage: LocalCodexUsage
    fetched_at: datetime
    codex_home: Path
    rate_limit_reset_credits: CodexRateLimitResetAvailability | None = None
    account_tokens_warning: str | None = None
    device_claims: tuple[CodexDeviceUsageSnapshot, ...] = ()


@dataclass(frozen=True, slots=True)
class CodexCreditSummary:
    """Account-wide snapshot. Never persist or send reset IDs or descriptions."""

    reset_count: int | None = None
    reset_expiries: tuple[int, ...] = ()
    balance: str | None = None
    unlimited: bool = False

    @classmethod
    def from_report(cls, report: CodexUsageReport) -> "CodexCreditSummary":
        availability = report.rate_limit_reset_credits
        limit = report.primary_limit
        return cls(
            reset_count=availability.available_count if availability is not None else None,
            reset_expiries=availability.expiry_epochs if availability is not None else (),
            balance=_credit_balance(limit.credit_balance),
            unlimited=limit.unlimited_credits,
        )

    @classmethod
    def parse(cls, raw: object) -> "CodexCreditSummary | None":
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ValueError("Codex 余额信息无效")
        count = raw.get("reset_count")
        expiries = raw.get("reset_expiries", ())
        balance = raw.get("balance")
        unlimited = raw.get("unlimited", False)
        if count is not None and (type(count) is not int or not 0 <= count <= 10**9):
            raise ValueError("重置卡数量无效")
        if (
            not isinstance(expiries, (list, tuple)) or len(expiries) > min(count or 0, 50)
            or any(type(t) is not int or not 0 < t <= 4_102_444_800 for t in expiries)
        ):
            raise ValueError("重置卡到期时间无效")
        if not isinstance(unlimited, bool) or (balance is not None and _credit_balance(balance) is None):
            raise ValueError("Credits 余额无效")
        return cls(count, tuple(sorted(expiries)), balance, unlimited)


def _stored_credit_summary(raw: object) -> CodexCreditSummary | None:
    try:
        return CodexCreditSummary.parse(raw)
    except ValueError:
        # Keep older token history usable even if this optional field is damaged.
        return None


def _credit_balance(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,20}(?:\.[0-9]{1,20})?", value):
        return value
    return None


@dataclass(frozen=True, slots=True)
class CodexAccountInterval:
    """A period during which PetNest directly observed one signed-in account."""

    account_key: str
    started_at: datetime
    last_seen_at: datetime
    ended_at: datetime | None = None
    observer_id: str = ""


class CodexAccountObservationStore:
    """Persist non-secret account observation intervals for local attribution."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = RLock()
        self._observer_id = uuid.uuid4().hex

    def load(self) -> tuple[CodexAccountInterval, ...]:
        with self._lock:
            if not self.path.exists():
                return ()
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return ()
        values = raw.get("intervals") if isinstance(raw, dict) else None
        if not isinstance(values, list):
            return ()
        intervals: list[CodexAccountInterval] = []
        for value in values[-500:]:
            if not isinstance(value, dict):
                continue
            account_key = str(value.get("account_key") or "")
            started_at = _timestamp(value.get("started_at"))
            last_seen_at = _timestamp(value.get("last_seen_at"))
            ended_at = _timestamp(value.get("ended_at")) if value.get("ended_at") else None
            observer_id = str(value.get("observer_id") or "")
            if (
                not re.fullmatch(r"[0-9a-f]{24}", account_key)
                or started_at is None
                or last_seen_at is None
                or last_seen_at < started_at
                or (ended_at is not None and ended_at < started_at)
                or len(observer_id) > 64
            ):
                continue
            intervals.append(
                CodexAccountInterval(
                    account_key=account_key,
                    started_at=started_at,
                    last_seen_at=last_seen_at,
                    ended_at=ended_at,
                    observer_id=observer_id,
                )
            )
        intervals.sort(key=lambda item: item.started_at)
        return tuple(intervals)

    def observe(
        self,
        account_key: str | None,
        observed_at: datetime,
        *,
        inferred_started_at: datetime | None = None,
    ) -> tuple[CodexAccountInterval, ...]:
        with self._lock:
            observed = _aware_utc(observed_at)
            inferred = _aware_utc(inferred_started_at) if inferred_started_at is not None else None
            intervals = list(self.load())
            open_index = next(
                (
                    index
                    for index in range(len(intervals) - 1, -1, -1)
                    if intervals[index].ended_at is None
                    and intervals[index].observer_id == self._observer_id
                ),
                None,
            )
            current = intervals[open_index] if open_index is not None else None
            if account_key is not None and not re.fullmatch(r"[0-9a-f]{24}", account_key):
                raise ValueError("Codex 账号匿名键无效")
            if current is not None and current.account_key == account_key:
                intervals[open_index] = replace(
                    current,
                    last_seen_at=max(current.last_seen_at, observed),
                )
            else:
                if current is not None and open_index is not None:
                    intervals[open_index] = replace(current, ended_at=current.last_seen_at)
                if account_key is not None:
                    start = observed
                    if not intervals and inferred is not None:
                        start = min(observed, inferred)
                    intervals.append(
                        CodexAccountInterval(
                            account_key=account_key,
                            started_at=start,
                            last_seen_at=observed,
                            observer_id=self._observer_id,
                        )
                    )
            self._save(intervals)
            return tuple(intervals)

    def _save(self, intervals: list[CodexAccountInterval]) -> None:
        payload = {
            "schema_version": 1,
            "intervals": [
                {
                    "account_key": item.account_key,
                    "started_at": item.started_at.isoformat(),
                    "last_seen_at": item.last_seen_at.isoformat(),
                    "ended_at": item.ended_at.isoformat() if item.ended_at is not None else None,
                    "observer_id": item.observer_id,
                }
                for item in intervals[-500:]
            ],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            temporary.replace(self.path)
        finally:
            if temporary.exists():
                temporary.unlink()


class CodexManualAttributionStore:
    """Persist explicit user claims for otherwise-unattributable token events."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = RLock()

    def _cycle(self, raw: dict, key: str) -> tuple[set[str], list[dict]]:
        claims = raw.get("claims", {})
        devices = raw.get("device_claims", {})
        if not isinstance(claims, dict) or not isinstance(devices, dict):
            raise ValueError("补登记录无法读取")
        local = claims.get(key, [])
        batches = devices.get(key, [])
        if not isinstance(local, list) or not isinstance(batches, list):
            raise ValueError("补登记录格式无效")
        return {value for value in local if isinstance(value, str) and value}, batches

    def read_cycle(
        self, account_key: str, reset_epoch: int,
    ) -> tuple[frozenset[str], frozenset[str], tuple[CodexDeviceUsageSnapshot, ...]]:
        """Read event exclusions and outgoing totals from one atomic revision."""
        with self._lock:
            local, batches = self._cycle(self._load(), f"{account_key}:{reset_epoch}")
        assigned: set[str] = set()
        claims: list[CodexDeviceUsageSnapshot] = []
        for batch in batches:
            try:
                events = batch["events"]
                usage = _stored_device_snapshot(batch["usage"])
                if (
                    not isinstance(events, list) or not all(isinstance(e, str) and e for e in events)
                    or len(set(events)) != usage.requests or assigned.intersection(events)
                    or local.intersection(events) or usage.account_key != account_key
                    or usage.window_resets_at != reset_epoch or usage.device_claims
                    or not _valid_device_snapshot(usage, local_claim=True)
                ):
                    raise ValueError("设备补登记录不匹配")
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError("设备补登记录无效，已保留原文件") from error
            assigned.update(events)
            claims.append(usage)
        return frozenset(local), frozenset(assigned), tuple(claims)

    def event_sets(self, account_key: str, reset_epoch: int) -> tuple[frozenset[str], frozenset[str]]:
        return self.read_cycle(account_key, reset_epoch)[:2]

    def claimed_event_ids(self, account_key: str, reset_epoch: int) -> frozenset[str]:
        return self.event_sets(account_key, reset_epoch)[0]

    def device_claims(self, account_key: str, reset_epoch: int) -> tuple[CodexDeviceUsageSnapshot, ...]:
        return self.read_cycle(account_key, reset_epoch)[2]

    def display_devices(
        self, devices: tuple[CodexDeviceUsageSnapshot, ...],
        claims: tuple[CodexDeviceUsageSnapshot, ...],
    ) -> tuple[CodexDeviceUsageSnapshot, ...]:
        # A snapshot corrected for a legacy client already includes a batch.
        # Recover its source only while that exact snapshot is still present.
        with self._lock:
            originals = self._load().get("legacy_snapshots", {})
        peers = []
        for device in devices:
            entry = originals.get(_device_cycle_key(device)) if isinstance(originals, dict) else None
            if isinstance(entry, dict):
                try:
                    if device == _stored_device_snapshot(entry["display"]):
                        device = _stored_device_snapshot(entry["original"])
                except (KeyError, TypeError, ValueError):
                    pass
            peers.append(device)
        return apply_device_claims(tuple(peers), claims)

    def claim(
        self, account_key: str, reset_epoch: int, event_ids: Iterable[str],
        *, device_usage: CodexDeviceUsageSnapshot | None = None,
    ) -> int:
        if re.fullmatch(r"[0-9a-f]{24}", account_key) is None or reset_epoch <= 0:
            raise ValueError("补登账号或额度周期无效")
        additions = {str(value) for value in event_ids if str(value)}
        if not additions:
            return 0
        key = f"{account_key}:{reset_epoch}"
        with self._lock:
            raw = self._load()
            if not raw and self.path.exists():
                raise ValueError("补登文件为空或无法读取，已保留原文件")
            local, batches = self._cycle(raw, key)
            assigned = {e for batch in batches for e in batch["events"]}
            if additions & assigned or (device_usage is not None and additions & local):
                raise ValueError("部分记录已补登，请刷新后再试")
            if device_usage is None:
                additions -= local
                raw.setdefault("claims", {})[key] = sorted(local | additions)
            else:
                if (
                    device_usage.account_key != account_key
                    or device_usage.window_resets_at != reset_epoch
                    or device_usage.requests != len(additions)
                    or device_usage.device_claims
                    or not _valid_device_snapshot(device_usage, local_claim=True)
                ):
                    raise ValueError("设备或待归属记录不匹配，请刷新后再试")
                batches.append({"events": sorted(additions), "usage": asdict(device_usage)})
                raw.setdefault("device_claims", {})[key] = batches
            self._save(raw)
            return len(additions)

    def undo_device_claim(self, expected: CodexDeviceUsageSnapshot) -> None:
        key = f"{expected.account_key}:{expected.window_resets_at}"
        with self._lock:
            raw = self._load()
            _, batches = self._cycle(raw, key)
            if not batches or _stored_device_snapshot(batches[-1]["usage"]) != expected:
                raise ValueError("补登记录已变化，请刷新后再试")
            batches.pop()
            self._save(raw)

    def _save(self, payload: dict) -> None:
        payload["schema_version"] = 2
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

RpcTransport = Callable[
    [Path, list[dict[str, Any]], frozenset[int], float],
    dict[int, dict[str, Any]],
]


class CodexUsageClient:
    """Query the installed Codex app-server and correlate its local logs."""

    def __init__(
        self,
        executable: Path | None = None,
        *,
        timeout: float = 20.0,
        transport: RpcTransport | None = None,
        observation_store: CodexAccountObservationStore | None = None,
        manual_attribution_store: CodexManualAttributionStore | None = None,
    ) -> None:
        self._executables = (executable,) if executable is not None else discover_codex_executables()
        self.executable = self._executables[0]
        self.timeout = timeout
        self._transport = transport or _stdio_rpc_transport
        self._observation_store = observation_store
        self._manual_attribution_store = manual_attribution_store

    def _request(
        self,
        executable: Path,
        messages: list[dict[str, Any]],
        expected_ids: frozenset[int],
        timeout: float,
    ) -> dict[int, dict[str, Any]]:
        """Retry one short-lived app-server transport failure."""
        try:
            return self._transport(executable, messages, expected_ids, timeout)
        except _TransientCodexUsageError:
            return self._transport(executable, messages, expected_ids, timeout)

    def observe_account(self) -> CodexAccount | None:
        """Record the current login without fetching quota or scanning logs."""
        responses = self._request(
            self.executable,
            [
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {"name": "petnest", "version": "0.1.0"},
                        "capabilities": {"experimentalApi": True},
                    },
                },
                {"method": "initialized"},
                {
                    "id": 2,
                    "method": "account/read",
                    "params": {"refreshToken": False},
                },
            ],
            frozenset({1, 2}),
            self.timeout,
        )
        observed_at = datetime.now(UTC)
        try:
            account = _parse_account(responses[2], {})
        except CodexUsageError:
            if self._observation_store is not None:
                self._observation_store.observe(None, observed_at)
            return None
        if self._observation_store is not None:
            raw_home = responses[1].get("codexHome")
            codex_home = Path(raw_home).expanduser() if isinstance(raw_home, str) else Path()
            self._observation_store.observe(
                account.key,
                observed_at,
                inferred_started_at=_auth_modified_at(codex_home, observed_at),
            )
        return account

    def fetch_codex_home(self) -> Path:
        """只初始化 app-server，读取当前实际生效的 codexHome。"""
        failures: list[str] = []
        for executable in self._executables:
            try:
                responses = self._request(
                    executable,
                    [
                        {
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "clientInfo": {"name": "petnest", "version": "0.1.0"},
                                "capabilities": {"experimentalApi": True},
                            },
                        },
                        {"method": "initialized"},
                    ],
                    frozenset({1}),
                    min(self.timeout, 5.0),
                )
                raw_home = responses[1].get("codexHome")
                if isinstance(raw_home, str) and raw_home.strip():
                    self.executable = executable
                    return Path(raw_home).expanduser().resolve()
                failures.append("app-server 未返回 codexHome")
            except (CodexUsageError, OSError, ValueError) as error:
                failures.append(str(error))
        raise CodexUsageError(failures[-1] if failures else "无法读取 codexHome")

    def fetch_report(self) -> CodexUsageReport:
        failures: list[tuple[Path, str]] = []
        candidates = (self.executable,) + tuple(
            candidate for candidate in self._executables if candidate != self.executable
        )
        for executable in candidates:
            try:
                report = self._fetch_report(executable)
            except CodexUsageError as error:
                failures.append((executable, str(error)))
                continue
            self.executable = executable
            return report
        if len(failures) == 1:
            raise CodexUsageError(failures[0][1])
        attempted = "、".join(path.name for path, _message in failures)
        detail = failures[-1][1] if failures else "未找到可启动文件"
        raise CodexUsageError(f"无法启动可用的 Codex（已尝试 {attempted}）：{detail}")

    def _fetch_report(self, executable: Path) -> CodexUsageReport:
        requests = [
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "petnest", "version": "0.1.0"},
                    "capabilities": {"experimentalApi": True},
                },
            },
            {"method": "initialized"},
            {
                "id": 2,
                "method": "account/read",
                "params": {"refreshToken": False},
            },
            {"id": 3, "method": "account/rateLimits/read"},
            {"id": 4, "method": "account/usage/read"},
        ]
        responses = self._request(
            executable,
            requests,
            frozenset({1, 2, 3, 4}),
            self.timeout,
        )
        fetched_at = datetime.now(UTC)
        initialize = responses[1]
        try:
            account = _parse_account(responses[2], responses[3])
        except CodexUsageError:
            if self._observation_store is not None:
                self._observation_store.observe(None, fetched_at)
            raise
        availability = _parse_rate_limit_reset_availability(responses[3])
        if availability and len(availability.expiry_epochs) < availability.available_count:
            # The count can arrive without all card rows. Retry just the read-only
            # account/limit calls once. Keep the original report on any failure.
            try:
                retry = self._transport(
                    executable, [item for item in requests if item.get("id") != 4],
                    frozenset({1, 2, 3}), min(6.0, self.timeout),
                )
                fresh = _parse_rate_limit_reset_availability(retry[3])
                if (
                    fresh and fresh.available_count == availability.available_count
                    and len(fresh.expiry_epochs) > len(availability.expiry_epochs)
                    and _parse_account(retry[2], retry[3]).key == account.key
                    and retry[3].get("accountId") == responses[3].get("accountId")
                ):
                    availability = fresh
            except (CodexUsageError, OSError, KeyError, ValueError, TypeError):
                pass
        limits = _parse_rate_limits(responses[3])
        primary = next((item for item in limits if item.limit_id == "codex"), limits[0])
        summary, daily = _parse_account_tokens(responses[4])
        raw_home = initialize.get("codexHome")
        if not isinstance(raw_home, str) or not raw_home:
            raise CodexUsageError("Codex app-server 未返回本地数据目录")
        codex_home = Path(raw_home).expanduser()
        intervals: tuple[CodexAccountInterval, ...] = ()
        if self._observation_store is not None:
            intervals = self._observation_store.observe(
                account.key,
                fetched_at,
                inferred_started_at=_inferred_account_start(codex_home, primary, fetched_at),
            )
        claimed, assigned, device_claims = (), (), ()
        if self._manual_attribution_store and primary.primary and primary.primary.resets_at:
            claimed, assigned, device_claims = self._manual_attribution_store.read_cycle(
                account.key, int(primary.primary.resets_at.timestamp())
            )
        local = scan_local_codex_usage(
            codex_home,
            primary,
            account_key=account.key,
            account_intervals=intervals,
            now=fetched_at,
            claimed_event_ids=claimed,
            assigned_event_ids=assigned,
        )
        return CodexUsageReport(
            account=account,
            rate_limits=limits,
            primary_limit=primary,
            account_tokens=summary,
            daily_usage=daily,
            local_usage=local,
            fetched_at=fetched_at,
            codex_home=codex_home,
            rate_limit_reset_credits=availability,
            account_tokens_warning=responses[4].get("_usage_warning"),
            device_claims=device_claims,
        )


def discover_codex_executable() -> Path:
    """Return the first discovered Codex executable for compatibility."""
    return discover_codex_executables()[0]


def discover_codex_executables() -> tuple[Path, ...]:
    """Find all plausible Codex launchers in fallback order."""
    candidates: list[Path] = []
    for name in ("PETNEST_CODEX_EXECUTABLE", "CODEX_BIN"):
        value = os.environ.get(name)
        if value:
            candidates.append(Path(value).expanduser())
    if sys.platform == "darwin":
        for root in (Path("/Applications"), Path.home() / "Applications"):
            for app_name in ("ChatGPT.app", "Codex.app"):
                resources = root / app_name / "Contents/Resources"
                candidates.extend(
                    (
                        resources / "codex",
                        resources / "codex-cli/CodexCLI.app/Contents/MacOS/codex",
                    )
                )
    elif sys.platform == "win32":
        local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
        user_codex_root = local_app_data / "OpenAI/Codex/bin"
        if user_codex_root.is_dir():
            try:
                user_binaries = sorted(
                    user_codex_root.glob("*/codex.exe"),
                    key=lambda item: item.stat().st_mtime,
                    reverse=True,
                )
            except OSError:
                user_binaries = []
            candidates.extend(user_binaries)
        candidates.extend(
            (
                local_app_data / "Programs/ChatGPT/resources/codex.exe",
                local_app_data / "Programs/OpenAI/ChatGPT/resources/codex.exe",
                local_app_data / "Programs/Codex/resources/codex.exe",
            )
        )
    executable_names = ("codex.exe", "codex.cmd", "codex") if sys.platform == "win32" else ("codex",)
    for executable_name in executable_names:
        path_match = shutil.which(executable_name)
        if path_match:
            candidates.append(Path(path_match))
    discovered: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        normalized = str(candidate.absolute()).casefold() if sys.platform == "win32" else str(candidate.absolute())
        if normalized in seen:
            continue
        seen.add(normalized)
        if candidate.is_file() and (sys.platform == "win32" or os.access(candidate, os.X_OK)):
            discovered.append(candidate)
    if discovered:
        return tuple(discovered)
    raise CodexUsageError("未找到 Codex。请先安装或更新 ChatGPT/Codex 桌面应用。")


def locate_codex_home(
    *,
    environment: dict[str, str] | None = None,
    user_home: Path | None = None,
    client_factory: Callable[[], CodexUsageClient] = CodexUsageClient,
) -> Path:
    """定位当前 Codex 数据根目录，失败时保守回退到用户默认目录。"""
    values = os.environ if environment is None else environment
    configured = values.get("CODEX_HOME")
    if isinstance(configured, str) and configured.strip():
        return Path(configured).expanduser().resolve()
    default = ((user_home or Path.home()) / ".codex").expanduser().resolve()
    if default.is_dir():
        return default
    try:
        return client_factory().fetch_codex_home().expanduser().resolve()
    except (CodexUsageError, OSError, ValueError):
        return default


def _inferred_account_start(
    codex_home: Path,
    rate_limit: CodexRateLimit,
    observed_at: datetime,
) -> datetime:
    window_start = rate_limit.primary.starts_at if rate_limit.primary is not None else None
    inferred = _auth_modified_at(codex_home, observed_at)
    if window_start is not None:
        inferred = max(window_start, inferred)
    return inferred


def _auth_modified_at(codex_home: Path, observed_at: datetime) -> datetime:
    try:
        modified = datetime.fromtimestamp((codex_home / "auth.json").stat().st_mtime, UTC)
    except OSError:
        return observed_at
    return min(observed_at, modified)


class _UsageTotals:
    """Aggregate a set of events or combine saved per-device breakdowns."""

    def __init__(self) -> None:
        self.tokens = CodexTokenUsage()
        self.models: dict[str, CodexModelUsage] = {}
        self.reasoning: dict[str, int] = {}
        self.fast = self.standard = 0
        self.weight = 0.0
        self.complete = True

    def add_model(self, item: CodexModelUsage) -> None:
        previous = self.models.get(item.model)
        if previous is None:
            self.models[item.model] = item
            return
        prices = {(b.speed, b.context): b for b in previous.api_pricing}
        for bucket in item.api_pricing:
            key = bucket.speed, bucket.context
            old = prices.get(key)
            prices[key] = bucket if old is None else replace(
                bucket,
                requests=old.requests + bucket.requests,
                total_tokens=old.total_tokens + bucket.total_tokens,
                priced_tokens=old.priced_tokens + bucket.priced_tokens,
                reference_usd=old.reference_usd + bucket.reference_usd,
            )
        self.models[item.model] = CodexModelUsage(
            model=item.model,
            uses=previous.uses + item.uses,
            total_tokens=previous.total_tokens + item.total_tokens,
            input_tokens=previous.input_tokens + item.input_tokens,
            cached_input_tokens=previous.cached_input_tokens + item.cached_input_tokens,
            output_tokens=previous.output_tokens + item.output_tokens,
            weighted_credits=(
                previous.weighted_credits + item.weighted_credits
                if previous.weighted_credits is not None and item.weighted_credits is not None else None
            ),
            api_pricing=tuple(prices[key] for key in sorted(prices)),
        )

    def add_event(
        self, event: _LocalTokenEvent, model: str | None, speed: str, effort: str,
        first_use: bool, prices: codex_pricing.PriceList,
    ) -> None:
        self.tokens += event.usage
        if model is None:
            self.complete = False
            return
        if first_use:
            self.fast += int(speed in {"fast", "priority", "ultrafast"})
            self.standard += int(speed == "default")
            self.reasoning[effort] = self.reasoning.get(effort, 0) + 1
        weight = _weighted_credits(model, event.usage, speed, prices)
        self.complete &= weight is not None
        self.weight += weight or 0
        self.add_model(CodexModelUsage(
            model=model, uses=int(first_use), total_tokens=event.usage.total_tokens,
            input_tokens=event.usage.input_tokens, cached_input_tokens=event.usage.cached_input_tokens,
            output_tokens=event.usage.output_tokens, weighted_credits=weight,
            api_pricing=(_api_pricing_for_event(model, event, speed, prices),),
        ))

    def details(self) -> _UsageDetails:
        return _UsageDetails(
            model_usage=tuple(sorted(self.models.values(), key=lambda m: (-m.uses, -m.total_tokens, m.model.casefold()))),
            reasoning_usage=tuple(
                CodexReasoningUsage(effort, uses) for effort, uses in sorted(
                    self.reasoning.items(), key=lambda x: (-x[1], _reasoning_effort_sort_key(x[0]))
                )[:20]
            ),
            fast_uses=self.fast, standard_uses=self.standard,
            weighted_credits=self.weight, weighted_complete=self.complete,
        )


def scan_local_codex_usage(
    codex_home: Path,
    rate_limit: CodexRateLimit,
    *,
    account_key: str | None = None,
    account_intervals: Iterable[CodexAccountInterval] = (),
    now: datetime | None = None,
    claimed_event_ids: Iterable[str] = (),
    assigned_event_ids: Iterable[str] = (),
) -> LocalCodexUsage:
    """Sum local token events attributable to an account's current quota window.

    The enclosing ``turn_context.model`` is the source of truth for the model.
    Embedded rate-limit data is supporting evidence because Codex can attach a
    Spark/Bengalfox limit snapshot to an ordinary model token event.
    """
    prices = codex_pricing.active
    window = rate_limit.primary
    if window is None or window.resets_at is None or window.starts_at is None:
        return LocalCodexUsage()
    reset_epoch = int(window.resets_at.timestamp())
    start = window.starts_at
    end = min(
        _aware_utc(now or datetime.now(UTC)) + timedelta(minutes=1),
        window.resets_at,
    )
    intervals = tuple(account_intervals)
    claimed = frozenset(claimed_event_ids)
    assigned = frozenset(assigned_event_ids)
    local = _UsageTotals()
    pending = _UsageTotals()
    anomalies = CodexTokenUsage()
    observations: list[tuple[datetime, float]] = []
    scanned = 0
    skipped = 0
    paths = tuple(_session_files(codex_home, start))
    fingerprint_paths = _session_ancestry_files(codex_home, paths)
    first_occurrence, duplicates = _token_fingerprint_index(fingerprint_paths, end)
    processed_events: set[str] = set()
    pending_event_ids: list[str] = []
    for path in paths:
        try:
            stream = path.open("r", encoding="utf-8")
        except OSError:
            skipped += 1
            continue
        scanned += 1
        current_model: str | None = None
        current_turn_id: str | None = None
        current_speed = "unknown"
        current_reasoning_effort: str | None = None
        current_turn_speed = "unknown"
        current_turn_reasoning_effort = "unknown"
        counted: set[_UsageTotals] = set()
        previous_cumulative_total: int | None = None
        with stream:
            for line in stream:
                raw = _json_line(line)
                if raw is None:
                    continue
                settings = _local_thread_settings(raw, end)
                if settings is not None:
                    speed, reasoning_effort = settings
                    if speed is not None:
                        current_speed = speed
                    if reasoning_effort is not None:
                        current_reasoning_effort = reasoning_effort
                    continue
                context = _local_model_context(raw, end)
                if context is not None:
                    current_model, current_turn_id, turn_reasoning_effort = context
                    current_turn_speed = current_speed
                    current_turn_reasoning_effort = (
                        turn_reasoning_effort or current_reasoning_effort or "unknown"
                    )
                    counted.clear()
                    continue
                event = _local_token_event(raw, end, turn_id=current_turn_id)
                if event is None:
                    continue
                repeats_cumulative_total = (
                    event.cumulative_total_tokens is not None
                    and previous_cumulative_total is not None
                    and event.cumulative_total_tokens == previous_cumulative_total
                )
                if event.cumulative_total_tokens is not None:
                    previous_cumulative_total = event.cumulative_total_tokens
                if repeats_cumulative_total and _has_total_without_breakdown(event):
                    continue
                if (
                    event.timestamp < start
                    or event.timestamp >= window.resets_at
                    or first_occurrence.get(event.fingerprint) != event.timestamp
                    or event.fingerprint in processed_events
                    or event.fingerprint in assigned
                ):
                    continue
                processed_events.add(event.fingerprint)
                attribution, anomalous = _event_attribution(
                    event,
                    current_model,
                    reset_epoch,
                    account_key,
                    intervals,
                )
                group = pending if attribution != "current" and event.fingerprint not in claimed else local
                group.add_event(
                    event, current_model, current_turn_speed, current_turn_reasoning_effort,
                    group not in counted, prices,
                )
                counted.add(group)
                if group is pending:
                    pending_event_ids.append(event.fingerprint)
                    continue
                if anomalous:
                    anomalies += event.usage
                if (
                    event.used_percent is not None
                    and event.limit_id == rate_limit.limit_id
                    and event.reset_epoch is not None
                    and abs(event.reset_epoch - reset_epoch) <= 10
                ):
                    observations.append((event.timestamp, event.used_percent))
    observations.sort(key=lambda item: item[0])
    observed_start = observations[0][1] if observations else None
    observed_end = window.used_percent if observations else None
    details = local.details()
    return LocalCodexUsage(
        tokens=local.tokens,
        model_usage=details.model_usage,
        reasoning_usage=details.reasoning_usage,
        weighted_credits=details.weighted_credits,
        weighted_complete=details.weighted_complete and skipped == 0,
        pending_tokens=pending.tokens,
        pending_details=pending.details(),
        anomaly_tokens=anomalies,
        duplicate_events=duplicates,
        fast_uses=details.fast_uses,
        standard_uses=details.standard_uses,
        observed_start_used_percent=observed_start,
        observed_end_used_percent=observed_end,
        files_scanned=scanned,
        files_skipped=skipped,
        pending_event_ids=tuple(pending_event_ids),
        weight_version=prices.version,
    )


@dataclass(frozen=True, slots=True)
class CodexAccountSnapshot:
    account_key: str
    account_label: str
    plan_type: str
    updated_at: str
    used_percent: float
    remaining_percent: float
    window_duration_minutes: int | None
    resets_at: str | None
    local_tokens: int
    local_input_tokens: int
    local_cached_input_tokens: int
    local_output_tokens: int
    local_requests: int
    observed_quota_change: float | None
    account_lifetime_tokens: int | None
    local_model_usage: tuple[CodexModelUsage, ...] = ()
    local_reasoning_usage: tuple[CodexReasoningUsage, ...] = ()
    local_fast_uses: int = 0
    local_standard_uses: int = 0
    local_files_scanned: int = 0
    local_files_skipped: int = 0
    local_scan_status: str = "unknown"
    local_weighted_credits: float | None = None
    local_weighted_complete: bool = True
    local_weight_version: int | None = None
    local_pending_tokens: int = 0
    local_anomaly_tokens: int = 0
    finalized: bool = False
    credit_summary: CodexCreditSummary | None = None

    @classmethod
    def from_report(cls, report: CodexUsageReport) -> "CodexAccountSnapshot":
        window = report.primary_limit.primary
        if window is None:
            raise ValueError("Codex 主额度没有可保存的时间窗口")
        local = report.local_usage.tokens
        return cls(
            credit_summary=CodexCreditSummary.from_report(report),
            account_key=report.account.key,
            account_label=report.account.label,
            plan_type=report.account.plan_type,
            updated_at=report.fetched_at.isoformat(),
            used_percent=window.used_percent,
            remaining_percent=window.remaining_percent,
            window_duration_minutes=window.window_duration_minutes,
            resets_at=window.resets_at.isoformat() if window.resets_at is not None else None,
            local_tokens=local.total_tokens,
            local_input_tokens=local.input_tokens,
            local_cached_input_tokens=local.cached_input_tokens,
            local_output_tokens=local.output_tokens,
            local_requests=local.requests,
            observed_quota_change=report.local_usage.observed_quota_change,
            account_lifetime_tokens=report.account_tokens.lifetime_tokens,
            local_model_usage=report.local_usage.model_usage,
            local_reasoning_usage=report.local_usage.reasoning_usage,
            local_fast_uses=report.local_usage.fast_uses,
            local_standard_uses=report.local_usage.standard_uses,
            local_files_scanned=report.local_usage.files_scanned,
            local_files_skipped=report.local_usage.files_skipped,
            local_scan_status=report.local_usage.scan_status,
            local_weighted_credits=report.local_usage.weighted_credits,
            local_weighted_complete=report.local_usage.weighted_complete,
            local_weight_version=report.local_usage.weight_version,
            local_pending_tokens=report.local_usage.pending_tokens.total_tokens,
            local_anomaly_tokens=report.local_usage.anomaly_tokens.total_tokens,
            finalized=False,
        )


class CodexUsageHistoryStore:
    """Persist non-secret snapshots by account and quota-reset cycle."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> tuple[CodexAccountSnapshot, ...]:
        """Return the newest cycle for each account for the account selector."""
        newest: dict[str, CodexAccountSnapshot] = {}
        for snapshot in self._load_all():
            previous = newest.get(snapshot.account_key)
            if previous is None or snapshot.updated_at > previous.updated_at:
                newest[snapshot.account_key] = snapshot
        return tuple(sorted(newest.values(), key=lambda item: item.updated_at, reverse=True))

    def load_cycles(self, account_key: str) -> tuple[CodexAccountSnapshot, ...]:
        snapshots = [item for item in self._load_all() if item.account_key == account_key]
        snapshots.sort(
            key=lambda item: (item.resets_at or "", item.updated_at),
            reverse=True,
        )
        return tuple(snapshots)

    def _load_all(self) -> list[CodexAccountSnapshot]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return []
        if not isinstance(raw, dict):
            return []
        # Schema 1 stored only the latest account snapshot. Treat those entries
        # as ordinary cycles so upgrading does not discard existing history.
        containers = [raw.get("cycles"), raw.get("accounts")]
        snapshots: list[CodexAccountSnapshot] = []
        seen: set[tuple[str, str | None]] = set()
        for container in containers:
            if not isinstance(container, dict):
                continue
            for value in container.values():
                if not isinstance(value, dict):
                    continue
                try:
                    normalized = dict(value)
                    normalized["local_model_usage"] = _parse_model_usage(
                        normalized.get("local_model_usage")
                    )
                    normalized["local_reasoning_usage"] = _parse_reasoning_usage(
                        normalized.get("local_reasoning_usage")
                    )
                    normalized["credit_summary"] = _stored_credit_summary(normalized.get("credit_summary"))
                    snapshot = CodexAccountSnapshot(**normalized)
                except (TypeError, ValueError):
                    continue
                key = (snapshot.account_key, snapshot.resets_at)
                if key not in seen:
                    snapshots.append(snapshot)
                    seen.add(key)
        return snapshots

    def save_report(self, report: CodexUsageReport) -> CodexAccountSnapshot:
        snapshot = CodexAccountSnapshot.from_report(report)
        cycles = self._finalize_expired_cycles(self._load_all(), report)
        cycles = [
            item
            for item in cycles
            if not _same_account_cycle(item, snapshot)
        ]
        by_cycle = {_account_cycle_key(item): item for item in cycles}
        by_cycle[_account_cycle_key(snapshot)] = snapshot
        # Keep enough weekly cycles for several accounts without unbounded state.
        ordered = sorted(
            by_cycle.values(),
            key=lambda item: (item.resets_at or "", item.updated_at),
            reverse=True,
        )[:200]
        payload = {
            "schema_version": 5,
            "cycles": {_account_cycle_key(item): asdict(item) for item in ordered},
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            try:
                temporary.chmod(0o600)
            except OSError:
                # Windows ACLs and some packaged filesystems do not implement
                # POSIX modes; the snapshot contains no credentials or raw email.
                pass
            temporary.replace(self.path)
        finally:
            if temporary.exists():
                temporary.unlink()
        return snapshot

    def _finalize_expired_cycles(
        self,
        snapshots: list[CodexAccountSnapshot],
        report: CodexUsageReport,
    ) -> list[CodexAccountSnapshot]:
        finalized: list[CodexAccountSnapshot] = []
        for snapshot in snapshots:
            if snapshot.account_key != report.account.key or snapshot.finalized or not snapshot.resets_at:
                finalized.append(snapshot)
                continue
            try:
                reset = datetime.fromisoformat(snapshot.resets_at)
            except ValueError:
                finalized.append(snapshot)
                continue
            if reset.tzinfo is None:
                reset = reset.replace(tzinfo=UTC)
            if reset > report.fetched_at:
                finalized.append(snapshot)
                continue
            window = CodexRateWindow(
                used_percent=snapshot.used_percent,
                window_duration_minutes=snapshot.window_duration_minutes,
                resets_at=reset,
            )
            historical_limit = CodexRateLimit(
                limit_id="codex",
                limit_name="Codex",
                plan_type=snapshot.plan_type,
                primary=window,
                secondary=None,
                credit_balance=None,
                has_credits=False,
                unlimited_credits=False,
            )
            claimed, assigned = CodexManualAttributionStore(
                codex_manual_attribution_path(self.path)
            ).event_sets(report.account.key, int(reset.timestamp()))
            local_usage = scan_local_codex_usage(
                report.codex_home,
                historical_limit,
                account_key=report.account.key,
                account_intervals=CodexAccountObservationStore(
                    codex_account_observation_path(self.path)
                ).load(),
                now=report.fetched_at,
                claimed_event_ids=claimed,
                assigned_event_ids=assigned,
            )
            local = local_usage.tokens
            if local.total_tokens <= 0 and snapshot.local_tokens > 0:
                finalized.append(replace(snapshot, finalized=True))
                continue
            finalized.append(
                replace(
                    snapshot,
                    local_tokens=local.total_tokens,
                    local_input_tokens=local.input_tokens,
                    local_cached_input_tokens=local.cached_input_tokens,
                    local_output_tokens=local.output_tokens,
                    local_requests=local.requests,
                    local_model_usage=local_usage.model_usage,
                    local_reasoning_usage=local_usage.reasoning_usage,
                    local_fast_uses=local_usage.fast_uses,
                    local_standard_uses=local_usage.standard_uses,
                    local_files_scanned=local_usage.files_scanned,
                    local_files_skipped=local_usage.files_skipped,
                    local_scan_status=local_usage.scan_status,
                    local_weighted_credits=local_usage.weighted_credits,
                    local_weighted_complete=local_usage.weighted_complete,
                    local_weight_version=local_usage.weight_version,
                    local_pending_tokens=local_usage.pending_tokens.total_tokens,
                    local_anomaly_tokens=local_usage.anomaly_tokens.total_tokens,
                    finalized=True,
                )
            )
        return finalized


def _account_cycle_key(snapshot: CodexAccountSnapshot) -> str:
    reset = snapshot.resets_at or snapshot.updated_at
    return f"{snapshot.account_key}:{reset}"


def _same_account_cycle(first: CodexAccountSnapshot, second: CodexAccountSnapshot) -> bool:
    if first.account_key != second.account_key:
        return False
    first_reset = _timestamp(first.resets_at)
    second_reset = _timestamp(second.resets_at)
    if first_reset is None or second_reset is None:
        return first.resets_at == second.resets_at
    return abs((first_reset - second_reset).total_seconds()) <= 10


@dataclass(frozen=True, slots=True)
class CodexDeviceUsageSnapshot:
    """One computer's non-secret contribution to an account quota window."""

    account_key: str
    device_id: str
    device_label: str
    window_resets_at: int
    window_duration_minutes: int | None
    updated_at: str
    input_tokens: int
    cached_input_tokens: int
    cache_write_input_tokens: int
    output_tokens: int
    reasoning_output_tokens: int
    total_tokens: int
    requests: int
    model_usage: tuple[CodexModelUsage, ...] = ()
    reasoning_usage: tuple[CodexReasoningUsage, ...] = ()
    account_label: str = ""
    plan_type: str = ""
    account_used_percent: float | None = None
    fast_uses: int = 0
    standard_uses: int = 0
    files_scanned: int = 0
    files_skipped: int = 0
    scan_status: str = "unknown"
    weighted_credits: float | None = None
    weighted_complete: bool = True
    weight_version: int | None = None
    pending_tokens: int = 0
    anomaly_tokens: int = 0
    credit_summary: CodexCreditSummary | None = None
    # Only the sender's own adjustments. Never include adjustments received from peers.
    device_claims: tuple[CodexDeviceUsageSnapshot, ...] = ()

    @property
    def tokens(self) -> CodexTokenUsage:
        return CodexTokenUsage(
            input_tokens=self.input_tokens,
            cached_input_tokens=self.cached_input_tokens,
            cache_write_input_tokens=self.cache_write_input_tokens,
            output_tokens=self.output_tokens,
            reasoning_output_tokens=self.reasoning_output_tokens,
            total_tokens=self.total_tokens,
            requests=self.requests,
        )

    @classmethod
    def from_report(
        cls,
        report: CodexUsageReport,
        *,
        device_id: str,
        device_label: str,
    ) -> "CodexDeviceUsageSnapshot":
        window = report.primary_limit.primary
        if window is None or window.resets_at is None:
            raise ValueError("Codex 主额度没有可同步的重置时间")
        normalized_device_id = str(device_id).strip()
        normalized_label = str(device_label).strip()
        if not normalized_device_id or len(normalized_device_id) > 64:
            raise ValueError("本机设备 ID 无效")
        if not normalized_label:
            raise ValueError("本机设备名称无效")
        tokens = report.local_usage.tokens
        return cls(
            credit_summary=CodexCreditSummary.from_report(report),
            account_key=report.account.key,
            device_id=normalized_device_id,
            device_label=normalized_label[:40],
            device_claims=apply_device_claims((), tuple(
                claim for claim in report.device_claims
                if claim.account_key == report.account.key
                and claim.window_resets_at == int(window.resets_at.timestamp())
                and claim.device_id != normalized_device_id
            )),
            window_resets_at=int(window.resets_at.timestamp()),
            window_duration_minutes=window.window_duration_minutes,
            updated_at=report.fetched_at.isoformat(),
            input_tokens=tokens.input_tokens,
            cached_input_tokens=tokens.cached_input_tokens,
            cache_write_input_tokens=tokens.cache_write_input_tokens,
            output_tokens=tokens.output_tokens,
            reasoning_output_tokens=tokens.reasoning_output_tokens,
            total_tokens=tokens.total_tokens,
            requests=tokens.requests,
            # The LAN protocol accepts at most 20 models. The local report and
            # account history retain all models independently of this cap.
            model_usage=report.local_usage.model_usage[:20],
            reasoning_usage=report.local_usage.reasoning_usage,
            account_label=report.account.label,
            plan_type=report.account.plan_type,
            account_used_percent=(window.used_percent if window is not None else None),
            fast_uses=report.local_usage.fast_uses,
            standard_uses=report.local_usage.standard_uses,
            files_scanned=report.local_usage.files_scanned,
            files_skipped=report.local_usage.files_skipped,
            scan_status=report.local_usage.scan_status,
            weighted_credits=report.local_usage.weighted_credits,
            weighted_complete=report.local_usage.weighted_complete,
            weight_version=report.local_usage.weight_version,
            pending_tokens=report.local_usage.pending_tokens.total_tokens,
            anomaly_tokens=report.local_usage.anomaly_tokens.total_tokens,
        )


def pending_device_usage(
    report: CodexUsageReport, device: CodexDeviceUsageSnapshot,
) -> CodexDeviceUsageSnapshot:
    """Capture only the pending events shown at confirmation, without peer quota data."""
    window = report.primary_limit.primary
    if (
        not window or not window.resets_at
        or device.account_key != report.account.key
        or abs(device.window_resets_at - window.resets_at.timestamp()) > 10
    ):
        raise ValueError("设备不属于当前账号和额度周期")
    local = report.local_usage
    details = local.pending_details
    return CodexDeviceUsageSnapshot(
        account_key=report.account.key,
        device_id=device.device_id,
        device_label=device.device_label,
        window_resets_at=int(window.resets_at.timestamp()),
        window_duration_minutes=window.window_duration_minutes,
        updated_at=report.fetched_at.isoformat(),
        **asdict(local.pending_tokens),
        model_usage=details.model_usage,
        reasoning_usage=details.reasoning_usage,
        fast_uses=details.fast_uses,
        standard_uses=details.standard_uses,
        weighted_credits=details.weighted_credits,
        weighted_complete=details.weighted_complete,
        weight_version=local.weight_version,
        scan_status="matched",
    )


def apply_device_claims(
    devices: tuple[CodexDeviceUsageSnapshot, ...],
    claims: tuple[CodexDeviceUsageSnapshot, ...],
) -> tuple[CodexDeviceUsageSnapshot, ...]:
    """Build display rows from raw peer snapshots. Never write these back to LAN history."""
    if not claims:
        return devices
    rows = {d.device_id: d for d in devices}
    for claim in claims:
        peer = rows.get(claim.device_id)
        if peer is None:
            rows[claim.device_id] = claim
            continue
        totals = _UsageTotals()
        for part in (peer, claim):
            for model in part.model_usage:
                totals.add_model(model)
            for reason in part.reasoning_usage:
                totals.reasoning[reason.effort] = totals.reasoning.get(reason.effort, 0) + reason.uses
        details = totals.details()
        same_version = peer.weight_version == claim.weight_version
        rows[claim.device_id] = replace(
            peer,
            **asdict(peer.tokens + claim.tokens),
            model_usage=details.model_usage,
            reasoning_usage=details.reasoning_usage,
            fast_uses=peer.fast_uses + claim.fast_uses,
            standard_uses=peer.standard_uses + claim.standard_uses,
            weighted_credits=(
                peer.weighted_credits + claim.weighted_credits
                if same_version and peer.weighted_credits is not None and claim.weighted_credits is not None
                else None
            ),
            weighted_complete=same_version and peer.weighted_complete and claim.weighted_complete,
            weight_version=peer.weight_version if same_version else None,
            scan_status="matched",
        )
    return tuple(rows.values())


def is_codex_unstarted_device_cycle(snapshot: CodexDeviceUsageSnapshot) -> bool:
    """Recognize an empty window whose reset moves forward with each observation."""
    updated = _timestamp(snapshot.updated_at)
    duration = snapshot.window_duration_minutes
    if (
        updated is None
        or duration is None
        or snapshot.account_used_percent != 0
        or snapshot.total_tokens != 0
        or snapshot.requests != 0
        or snapshot.device_claims
        or snapshot.pending_tokens != 0
        or snapshot.anomaly_tokens != 0
    ):
        return False
    return abs(snapshot.window_resets_at - updated.timestamp() - duration * 60) <= 15


class CodexDeviceUsageStore:
    """Persist the latest direct-LAN contribution per account and device."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(
        self,
        *,
        account_key: str | None = None,
        window_resets_at: int | None = None,
        exclude_device_id: str | None = None,
    ) -> tuple[CodexDeviceUsageSnapshot, ...]:
        snapshots = self._load_all()
        if account_key is not None:
            snapshots = [item for item in snapshots if item.account_key == account_key]
        if window_resets_at is not None:
            snapshots = [
                item
                for item in snapshots
                if abs(item.window_resets_at - window_resets_at) <= 10
            ]
        if exclude_device_id is not None:
            snapshots = [item for item in snapshots if item.device_id != exclude_device_id]
        snapshots.sort(key=lambda item: item.updated_at, reverse=True)
        return tuple(snapshots)

    def save(self, snapshot: CodexDeviceUsageSnapshot) -> None:
        if not _valid_device_snapshot(snapshot):
            raise ValueError("Codex 设备用量快照无效")
        previous = self._load_all()
        # A delayed UDP response must not bring back a withdrawn correction.
        if any(
            old.device_id == snapshot.device_id and old.account_key == snapshot.account_key
            and abs(old.window_resets_at - snapshot.window_resets_at) <= 10
            and _timestamp(old.updated_at) > _timestamp(snapshot.updated_at)
            for old in previous
        ):
            return
        replace_idle: CodexDeviceUsageSnapshot | None = None
        if is_codex_unstarted_device_cycle(snapshot):
            idle = [
                item for item in previous
                if item.account_key == snapshot.account_key
                and item.device_id == snapshot.device_id
                and item.window_duration_minutes == snapshot.window_duration_minutes
                and is_codex_unstarted_device_cycle(item)
            ]
            if idle:
                replace_idle = max(
                    idle,
                    key=lambda item: _timestamp(item.updated_at) or datetime.min.replace(tzinfo=UTC),
                )
                latest_at = _timestamp(replace_idle.updated_at)
                incoming_at = _timestamp(snapshot.updated_at)
                if latest_at is not None and incoming_at is not None and incoming_at < latest_at:
                    return
        existing = [
            item
            for item in previous
            if item is not replace_idle and not (
                item.account_key == snapshot.account_key
                and item.device_id == snapshot.device_id
                and abs(item.window_resets_at - snapshot.window_resets_at) <= 10
            )
        ]
        snapshots = {
            _device_cycle_key(item): item
            for item in existing
        }
        snapshots[_device_cycle_key(snapshot)] = snapshot
        ordered = sorted(
            snapshots.values(),
            key=lambda item: item.updated_at,
            reverse=True,
        )[:500]
        payload = {
            "schema_version": 6,
            "devices": {
                _device_cycle_key(item): asdict(item)
                for item in ordered
            },
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            try:
                temporary.chmod(0o600)
            except OSError:
                pass
            temporary.replace(self.path)
        finally:
            if temporary.exists():
                temporary.unlink()

    def _load_all(self) -> list[CodexDeviceUsageSnapshot]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return []
        devices = raw.get("devices") if isinstance(raw, dict) else None
        if not isinstance(devices, dict):
            return []
        snapshots: list[CodexDeviceUsageSnapshot] = []
        for value in devices.values():
            if not isinstance(value, dict):
                continue
            try:
                snapshot = _stored_device_snapshot(value)
            except (TypeError, ValueError):
                continue
            if _valid_device_snapshot(snapshot):
                snapshots.append(snapshot)
        return snapshots


def _stored_device_snapshot(value: dict) -> CodexDeviceUsageSnapshot:
    normalized = dict(value)
    claims = normalized.pop("device_claims", [])
    if not isinstance(claims, list) or any(
        not isinstance(c, dict) or c.get("device_claims") for c in claims
    ):
        raise ValueError("设备补登记录无效")
    normalized["device_claims"] = tuple(_stored_device_snapshot(c) for c in claims)
    normalized["model_usage"] = _parse_model_usage(normalized.get("model_usage"))
    normalized["reasoning_usage"] = _parse_reasoning_usage(normalized.get("reasoning_usage"))
    normalized["credit_summary"] = _stored_credit_summary(normalized.get("credit_summary"))
    return CodexDeviceUsageSnapshot(**normalized)


def codex_device_usage_path(account_history_path: Path) -> Path:
    """Derive a sibling file so existing account-history schema stays stable."""
    suffix = account_history_path.suffix or ".json"
    stem = account_history_path.stem if account_history_path.suffix else account_history_path.name
    return account_history_path.with_name(f"{stem}-devices{suffix}")


def codex_account_observation_path(account_history_path: Path) -> Path:
    """Derive a sibling non-secret account-observation file."""
    suffix = account_history_path.suffix or ".json"
    stem = account_history_path.stem if account_history_path.suffix else account_history_path.name
    return account_history_path.with_name(f"{stem}-accounts{suffix}")


def codex_manual_attribution_path(account_history_path: Path) -> Path:
    """Derive the local-only manual token attribution file."""
    suffix = account_history_path.suffix or ".json"
    stem = account_history_path.stem if account_history_path.suffix else account_history_path.name
    return account_history_path.with_name(f"{stem}-manual-attributions{suffix}")


def _device_cycle_key(snapshot: CodexDeviceUsageSnapshot) -> str:
    return f"{snapshot.account_key}:{snapshot.window_resets_at}:{snapshot.device_id}"


def _valid_device_snapshot(snapshot: CodexDeviceUsageSnapshot, *, local_claim: bool = False) -> bool:
    if snapshot.device_claims:
        seen = {snapshot.device_id}
        for claim in snapshot.device_claims:
            if (
                claim.device_id in seen or claim.account_key != snapshot.account_key
                or claim.window_resets_at != snapshot.window_resets_at
                or claim.device_claims or not _valid_device_snapshot(claim, local_claim=True)
            ):
                return False
            seen.add(claim.device_id)
    if not re.fullmatch(r"[0-9a-f]{24}", snapshot.account_key):
        return False
    if not snapshot.device_id or len(snapshot.device_id) > 64:
        return False
    if any(char in snapshot.device_id for char in "\\/\r\n\x00"):
        return False
    if not snapshot.device_label or len(snapshot.device_label) > 40:
        return False
    if len(snapshot.account_label) > 100 or any(
        char in snapshot.account_label for char in "\r\n\x00"
    ):
        return False
    if len(snapshot.plan_type) > 40 or any(char in snapshot.plan_type for char in "\r\n\x00"):
        return False
    if snapshot.account_used_percent is not None and (
        isinstance(snapshot.account_used_percent, bool)
        or not isinstance(snapshot.account_used_percent, (int, float))
        or not 0 <= snapshot.account_used_percent <= 100
    ):
        return False
    if not isinstance(snapshot.window_resets_at, int) or snapshot.window_resets_at <= 0:
        return False
    if snapshot.window_duration_minutes is not None and (
        not isinstance(snapshot.window_duration_minutes, int)
        or not 0 < snapshot.window_duration_minutes <= 525_600
    ):
        return False
    try:
        datetime.fromisoformat(snapshot.updated_at)
    except (TypeError, ValueError):
        return False
    counters = (
        snapshot.input_tokens,
        snapshot.cached_input_tokens,
        snapshot.cache_write_input_tokens,
        snapshot.output_tokens,
        snapshot.reasoning_output_tokens,
        snapshot.total_tokens,
        snapshot.requests,
        snapshot.fast_uses,
        snapshot.standard_uses,
        snapshot.files_scanned,
        snapshot.files_skipped,
        snapshot.pending_tokens,
        snapshot.anomaly_tokens,
    )
    return (
        all(isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 10**18 for value in counters)
        and (
            snapshot.weighted_credits is None
            or (
                isinstance(snapshot.weighted_credits, (int, float))
                and not isinstance(snapshot.weighted_credits, bool)
                and 0 <= snapshot.weighted_credits <= 10**18
            )
        )
        and isinstance(snapshot.weighted_complete, bool)
        and (
            snapshot.weight_version is None
            or (
                isinstance(snapshot.weight_version, int)
                and not isinstance(snapshot.weight_version, bool)
                and 0 < snapshot.weight_version <= 1_000_000
            )
        )
        and snapshot.scan_status
        in {"unknown", "matched", "no_matching_events", "unreadable_files", "no_session_files"}
        and (local_claim or len(snapshot.model_usage) <= 20)
        and snapshot.model_usage == _parse_model_usage(snapshot.model_usage)
        and snapshot.reasoning_usage == _parse_reasoning_usage(snapshot.reasoning_usage)
    )


def _stdio_rpc_transport(
    executable: Path,
    messages: list[dict[str, Any]],
    expected_ids: frozenset[int],
    timeout: float,
) -> dict[int, dict[str, Any]]:
    creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        process = subprocess.Popen(
            _codex_app_server_command(executable),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=creation_flags,
        )
    except OSError as error:
        raise CodexUsageError(f"无法启动 Codex app-server：{error}") from error
    if process.stdin is None or process.stdout is None:
        process.kill()
        raise CodexUsageError("无法连接 Codex app-server 标准输入输出")
    lines: Queue[str | None] = Queue()

    def read_stdout(stream: TextIO) -> None:
        try:
            for line in stream:
                lines.put(line)
        finally:
            lines.put(None)

    reader = Thread(target=read_stdout, args=(process.stdout,), daemon=True)
    reader.start()
    try:
        for message in messages:
            process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
        process.stdin.flush()
        responses: dict[int, dict[str, Any]] = {}
        deadline = monotonic() + timeout
        while not expected_ids.issubset(responses):
            remaining = deadline - monotonic()
            if remaining <= 0:
                missing = sorted(expected_ids - responses.keys())
                raise CodexUsageError(f"等待 Codex 用量响应超时（缺少 {missing}）")
            try:
                line = lines.get(timeout=min(remaining, 0.5))
            except Empty:
                if process.poll() is not None:
                    raise _TransientCodexUsageError("Codex app-server 提前退出，请更新 Codex 后重试")
                continue
            if line is None:
                raise _TransientCodexUsageError("Codex app-server 未返回完整用量数据")
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict) or not isinstance(payload.get("id"), int):
                continue
            identifier = int(payload["id"])
            if identifier not in expected_ids:
                continue
            error = payload.get("error")
            if isinstance(error, dict):
                message = error.get("message")
                method = next((item.get("method") for item in messages if item.get("id") == identifier), None)
                if method == "account/usage/read":
                    responses[identifier] = {
                        "_usage_warning": "账号累计 Token 暂时无法读取，可稍后刷新；剩余额度和本机统计不受影响。"
                    }
                    continue
                if method == "account/rateLimits/read":
                    raise CodexUsageError(
                        "账号额度读取失败，请稍后重试或检查 Codex 登录状态"
                    )
                raise CodexUsageError(str(message or "Codex 请求失败"))
            result = payload.get("result")
            if not isinstance(result, dict):
                raise CodexUsageError("Codex app-server 返回格式无效")
            responses[identifier] = result
        return responses
    except (BrokenPipeError, OSError) as error:
        raise _TransientCodexUsageError(f"与 Codex app-server 通信失败：{error}") from error
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)


def _codex_app_server_command(executable: Path) -> list[str]:
    arguments = [str(executable), "app-server", "--stdio"]
    if sys.platform != "win32" or executable.suffix.casefold() not in {".cmd", ".bat"}:
        return arguments
    command_processor = os.environ.get("COMSPEC", "cmd.exe")
    return [command_processor, "/d", "/s", "/c", subprocess.list2cmdline(arguments)]


def _parse_account(account_payload: dict[str, Any], rate_payload: dict[str, Any]) -> CodexAccount:
    raw = account_payload.get("account")
    if not isinstance(raw, dict):
        raise CodexUsageError("Codex 尚未登录 ChatGPT 账号")
    account_type = str(raw.get("type", "unknown"))
    email = raw.get("email")
    plan = str(raw.get("planType") or _legacy_plan_type(rate_payload) or "unknown")
    if account_type == "chatgpt" and isinstance(email, str) and email.strip():
        normalized = email.strip().casefold()
        key = hashlib.sha256(f"chatgpt\0{normalized}".encode()).hexdigest()[:24]
        label = _mask_email(email.strip())
    else:
        key = hashlib.sha256(f"{account_type}\0{plan}".encode()).hexdigest()[:24]
        label = "API Key 登录" if account_type == "apiKey" else "当前 Codex 账号"
    return CodexAccount(key=key, label=label, plan_type=plan)


def _legacy_plan_type(payload: dict[str, Any]) -> str | None:
    raw = payload.get("rateLimits")
    if isinstance(raw, dict) and isinstance(raw.get("planType"), str):
        return raw["planType"]
    return None


def _parse_rate_limits(payload: dict[str, Any]) -> tuple[CodexRateLimit, ...]:
    by_id = payload.get("rateLimitsByLimitId")
    raw_limits: list[tuple[str, dict[str, Any]]] = []
    if isinstance(by_id, dict):
        for key, value in by_id.items():
            if isinstance(key, str) and isinstance(value, dict):
                raw_limits.append((key, value))
    if not raw_limits:
        legacy = payload.get("rateLimits")
        if isinstance(legacy, dict):
            raw_limits.append((str(legacy.get("limitId") or "codex"), legacy))
    if not raw_limits:
        raise CodexUsageError("当前账号没有可读取的 Codex 用量窗口")
    limits = [_rate_limit(key, value) for key, value in raw_limits]
    limits.sort(key=lambda item: (item.limit_id != "codex", (item.limit_name or item.limit_id).casefold()))
    return tuple(limits)


def _parse_rate_limit_reset_availability(
    payload: dict[str, Any],
) -> CodexRateLimitResetAvailability | None:
    raw = payload.get("rateLimitResetCredits")
    if not isinstance(raw, dict):
        return None
    available_count = raw.get("availableCount")
    if type(available_count) is not int or not 0 <= available_count <= 10**9:
        return None
    parsed: list[CodexRateLimitResetCredit] = []
    credits = raw.get("credits")
    if isinstance(credits, list):
        for item in credits[:50]:
            if not isinstance(item, dict):
                continue
            credit_id = str(item.get("id") or "").strip()
            reset_type = str(item.get("resetType") or "").strip()
            status = str(item.get("status") or "").strip()
            if (
                not credit_id
                or len(credit_id) > 200
                or not reset_type
                or len(reset_type) > 80
                or not status
                or len(status) > 40
            ):
                continue
            parsed.append(
                CodexRateLimitResetCredit(
                    credit_id=credit_id,
                    reset_type=reset_type,
                    status=status,
                    granted_at=_optional_epoch_datetime(item.get("grantedAt")),
                    expires_at=_optional_epoch_datetime(item.get("expiresAt")),
                    title=_optional_text(item.get("title"), 200),
                    description=_optional_text(item.get("description"), 500),
                )
            )
    return CodexRateLimitResetAvailability(
        available_count=available_count,
        credits=tuple(parsed),
    )


def _rate_limit(key: str, raw: dict[str, Any]) -> CodexRateLimit:
    credits = raw.get("credits")
    if not isinstance(credits, dict):
        credits = {}
    return CodexRateLimit(
        limit_id=str(raw.get("limitId") or key),
        limit_name=str(raw["limitName"]) if isinstance(raw.get("limitName"), str) else None,
        plan_type=str(raw["planType"]) if isinstance(raw.get("planType"), str) else None,
        primary=_rate_window(raw.get("primary")),
        secondary=_rate_window(raw.get("secondary")),
        credit_balance=str(credits["balance"]) if credits.get("balance") is not None else None,
        has_credits=bool(credits.get("hasCredits", False)),
        unlimited_credits=credits.get("unlimited") is True,
    )


def _rate_window(raw: object) -> CodexRateWindow | None:
    if not isinstance(raw, dict):
        return None
    used = _number(raw.get("usedPercent"))
    if used is None:
        return None
    duration = _integer(raw.get("windowDurationMins"))
    reset_epoch = _integer(raw.get("resetsAt"))
    reset = datetime.fromtimestamp(reset_epoch, UTC) if reset_epoch is not None else None
    return CodexRateWindow(
        used_percent=max(0.0, min(100.0, used)),
        window_duration_minutes=max(0, duration) if duration is not None else None,
        resets_at=reset,
    )


def _optional_epoch_datetime(value: object) -> datetime | None:
    epoch = _integer(value)
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(epoch, UTC)
    except (OSError, OverflowError, ValueError):
        return None


def _optional_text(value: object, maximum: int) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized[:maximum] or None


def _parse_account_tokens(
    payload: dict[str, Any],
) -> tuple[AccountTokenSummary, tuple[DailyTokenUsage, ...]]:
    raw_summary = payload.get("summary")
    if not isinstance(raw_summary, dict):
        raw_summary = {}
    summary = AccountTokenSummary(
        lifetime_tokens=_integer(raw_summary.get("lifetimeTokens")),
        peak_daily_tokens=_integer(raw_summary.get("peakDailyTokens")),
        current_streak_days=_integer(raw_summary.get("currentStreakDays")),
        longest_streak_days=_integer(raw_summary.get("longestStreakDays")),
        longest_running_turn_seconds=_integer(raw_summary.get("longestRunningTurnSec")),
    )
    daily: list[DailyTokenUsage] = []
    buckets = payload.get("dailyUsageBuckets")
    if isinstance(buckets, list):
        for raw in buckets:
            if not isinstance(raw, dict):
                continue
            try:
                start_date = date.fromisoformat(str(raw.get("startDate")))
            except ValueError:
                continue
            tokens = _integer(raw.get("tokens"))
            if tokens is not None:
                daily.append(DailyTokenUsage(start_date, max(0, tokens)))
    daily.sort(key=lambda item: item.start_date)
    return summary, tuple(daily)


def _session_files(codex_home: Path, start: datetime) -> Iterable[Path]:
    earliest_date = (start - timedelta(days=1)).date()
    chosen: dict[str, Path] = {}
    for root_name in ("sessions", "archived_sessions"):
        root = codex_home / root_name
        if not root.is_dir():
            continue
        try:
            paths = root.rglob("*.jsonl")
            for path in paths:
                match = re.match(r"rollout-(\d{4}-\d{2}-\d{2})", path.name)
                file_date: date | None = None
                if match:
                    try:
                        file_date = date.fromisoformat(match.group(1))
                    except ValueError:
                        pass
                try:
                    modified = datetime.fromtimestamp(path.stat().st_mtime, UTC)
                except OSError:
                    continue
                if file_date is not None and file_date < earliest_date and modified < start:
                    continue
                session_id = path.stem[-36:]
                existing = chosen.get(session_id)
                if existing is None:
                    chosen[session_id] = path
                    continue
                try:
                    if path.stat().st_mtime > existing.stat().st_mtime:
                        chosen[session_id] = path
                except OSError:
                    continue
        except OSError:
            continue
    return tuple(sorted(chosen.values()))


def _all_session_paths(codex_home: Path) -> dict[str, Path]:
    chosen: dict[str, Path] = {}
    for root_name in ("sessions", "archived_sessions"):
        root = codex_home / root_name
        if not root.is_dir():
            continue
        try:
            for path in root.rglob("*.jsonl"):
                session_id = path.stem[-36:]
                existing = chosen.get(session_id)
                if existing is None:
                    chosen[session_id] = path
                    continue
                try:
                    if path.stat().st_mtime > existing.stat().st_mtime:
                        chosen[session_id] = path
                except OSError:
                    continue
        except OSError:
            continue
    return chosen


def _session_ancestry_files(codex_home: Path, paths: tuple[Path, ...]) -> tuple[Path, ...]:
    """Include parent/fork origins so replayed history can be deduplicated cheaply."""
    by_id = _all_session_paths(codex_home)
    selected: dict[str, Path] = {path.stem[-36:]: path for path in paths}
    pending = list(paths)
    while pending:
        path = pending.pop()
        for parent_id in _session_parent_ids(path):
            if parent_id in selected:
                continue
            parent = by_id.get(parent_id)
            if parent is not None:
                selected[parent_id] = parent
                pending.append(parent)
    return tuple(sorted(selected.values()))


def _session_parent_ids(path: Path) -> tuple[str, ...]:
    try:
        stream = path.open("r", encoding="utf-8")
    except OSError:
        return ()
    with stream:
        for line in stream:
            raw = _json_line(line)
            if raw is None or raw.get("type") != "session_meta":
                continue
            payload = raw.get("payload")
            if not isinstance(payload, dict):
                return ()
            identifiers: list[str] = []
            for key in ("parent_thread_id", "forked_from_id"):
                value = str(payload.get(key) or "").strip()
                if re.fullmatch(r"[0-9a-fA-F-]{36}", value):
                    identifiers.append(value)
            return tuple(dict.fromkeys(identifiers))
    return ()


def _json_line(line: str) -> dict[str, Any] | None:
    try:
        raw = json.loads(line)
    except json.JSONDecodeError:
        return None
    return raw if isinstance(raw, dict) else None


def _local_model_context(
    raw: dict[str, Any],
    end: datetime,
) -> tuple[str, str | None, str | None] | None:
    if raw.get("type") != "turn_context":
        return None
    timestamp = _timestamp(raw.get("timestamp"))
    payload = raw.get("payload")
    if timestamp is None or timestamp > end or not isinstance(payload, dict):
        return None
    model = str(payload.get("model") or "").strip()
    if not _valid_model_name(model):
        return None
    turn_id = str(payload.get("turn_id") or "").strip()
    return model, turn_id[:80] or None, _reasoning_effort_from_settings(payload)


def _local_thread_settings(
    raw: dict[str, Any],
    end: datetime,
) -> tuple[str | None, str | None] | None:
    payload = raw.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "thread_settings_applied":
        return None
    timestamp = _timestamp(raw.get("timestamp"))
    settings = payload.get("thread_settings")
    if timestamp is None or timestamp > end or not isinstance(settings, dict):
        return None
    service_tier = settings.get("service_tier")
    if "service_tier" not in settings:
        speed = None
    elif service_tier is None:
        speed = "default"
    elif isinstance(service_tier, str) and service_tier in {"fast", "priority", "default", "ultrafast", "batch", "flex"}:
        speed = str(service_tier)
    else:
        speed = "unknown"
    reasoning_effort = _reasoning_effort_from_settings(settings)
    return (speed, reasoning_effort) if speed is not None or reasoning_effort is not None else None


def _reasoning_effort_from_settings(settings: dict[str, Any]) -> str | None:
    direct = _valid_reasoning_effort(settings.get("reasoning_effort"))
    if direct is not None:
        return direct
    collaboration_mode = settings.get("collaboration_mode")
    if not isinstance(collaboration_mode, dict):
        return None
    nested = collaboration_mode.get("settings")
    if not isinstance(nested, dict):
        return None
    return _valid_reasoning_effort(nested.get("reasoning_effort"))


@dataclass(frozen=True, slots=True)
class _LocalTokenEvent:
    timestamp: datetime
    usage: CodexTokenUsage
    limit_id: str | None
    reset_epoch: int | None
    used_percent: float | None
    cumulative_total_tokens: int | None
    fingerprint: str
    last_usage: dict[str, Any]


def _local_token_event(
    raw: dict[str, Any],
    end: datetime,
    *,
    turn_id: str | None = None,
) -> _LocalTokenEvent | None:
    payload = raw.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "token_count":
        return None
    timestamp = _timestamp(raw.get("timestamp"))
    if timestamp is None or timestamp > end:
        return None
    limits = payload.get("rate_limits")
    limit_id = str(limits.get("limit_id") or "codex") if isinstance(limits, dict) else None
    primary = limits.get("primary") if isinstance(limits, dict) else None
    event_reset = _integer(primary.get("resets_at")) if isinstance(primary, dict) else None
    used_percent = _number(primary.get("used_percent")) if isinstance(primary, dict) else None
    info = payload.get("info")
    last = info.get("last_token_usage") if isinstance(info, dict) else None
    if not isinstance(last, dict):
        return None
    # Responses usage: cache counters are input subsets, reasoning is an
    # output subset. Codex rollouts traditionally flatten these details.
    # https://developers.openai.com/api/docs/guides/prompt-caching
    # https://developers.openai.com/api/docs/guides/reasoning
    input_details = last.get("input_tokens_details")
    output_details = last.get("output_tokens_details")
    input_details = input_details if isinstance(input_details, dict) else {}
    output_details = output_details if isinstance(output_details, dict) else {}
    input_tokens = _nonnegative_integer(last.get("input_tokens"))
    output_tokens = _nonnegative_integer(last.get("output_tokens"))
    reported_total = _integer(last.get("total_tokens"))
    usage = CodexTokenUsage(
        input_tokens=input_tokens,
        cached_input_tokens=_nonnegative_integer(last.get("cached_input_tokens", input_details.get("cached_tokens"))),
        cache_write_input_tokens=_nonnegative_integer(last.get("cache_write_input_tokens", input_details.get("cache_write_tokens"))),
        output_tokens=output_tokens,
        reasoning_output_tokens=_nonnegative_integer(last.get("reasoning_output_tokens", output_details.get("reasoning_tokens"))),
        total_tokens=(reported_total if reported_total is not None and reported_total >= 0 else input_tokens + output_tokens),
        requests=1,
    )
    cumulative = info.get("total_token_usage") if isinstance(info, dict) else None
    cumulative_total = _integer(cumulative.get("total_tokens")) if isinstance(cumulative, dict) else None
    if cumulative_total is not None and cumulative_total < 0:
        cumulative_total = None
    fingerprint_source: dict[str, object] = {"last": last}
    if turn_id:
        fingerprint_source["turn_id"] = turn_id
    if isinstance(cumulative, dict):
        fingerprint_source["total"] = cumulative
    else:
        # Old logs without cumulative usage cannot be safely matched across
        # writes; include their timestamp to avoid collapsing legitimate twins.
        fingerprint_source["timestamp"] = timestamp.isoformat()
    fingerprint = hashlib.sha256(
        json.dumps(
            fingerprint_source,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    return _LocalTokenEvent(
        timestamp=timestamp,
        usage=usage,
        limit_id=limit_id,
        reset_epoch=event_reset,
        used_percent=(max(0.0, min(100.0, used_percent)) if used_percent is not None else None),
        cumulative_total_tokens=cumulative_total,
        fingerprint=fingerprint,
        last_usage=last,
    )


def _has_total_without_breakdown(event: _LocalTokenEvent) -> bool:
    usage = event.usage
    return (
        usage.total_tokens > 0
        and not any(
            (
                usage.input_tokens,
                usage.cached_input_tokens,
                usage.cache_write_input_tokens,
                usage.output_tokens,
                usage.reasoning_output_tokens,
            )
        )
    )


def _token_fingerprint_index(
    paths: tuple[Path, ...],
    end: datetime,
) -> tuple[dict[str, datetime], int]:
    first: dict[str, datetime] = {}
    occurrences = 0
    for path in paths:
        try:
            stream = path.open("r", encoding="utf-8")
        except OSError:
            continue
        with stream:
            turn_id: str | None = None
            for line in stream:
                raw = _json_line(line)
                if raw is None:
                    continue
                context = _local_model_context(raw, end)
                if context is not None:
                    _model, turn_id, _reasoning_effort = context
                    continue
                event = _local_token_event(raw, end, turn_id=turn_id)
                if event is None:
                    continue
                occurrences += 1
                earliest = first.get(event.fingerprint)
                if earliest is None or event.timestamp < earliest:
                    first[event.fingerprint] = event.timestamp
    return first, max(0, occurrences - len(first))


def _event_attribution(
    event: _LocalTokenEvent,
    model: str | None,
    reset_epoch: int,
    account_key: str | None,
    intervals: tuple[CodexAccountInterval, ...],
) -> tuple[str, bool]:
    if account_key is not None and intervals and not _inside_account_interval(
        event.timestamp,
        account_key,
        intervals,
    ):
        return "pending", False
    reset_matches = event.reset_epoch is not None and abs(event.reset_epoch - reset_epoch) <= 10
    if model is None:
        return ("current", False) if event.limit_id == "codex" and reset_matches else ("pending", False)
    if event.limit_id == "codex" and event.reset_epoch is not None and not reset_matches:
        # A normal-Codex snapshot for another reset cycle is strong evidence of
        # replayed history or another account, so keep it visible but pending.
        return "pending", False
    anomalous = not _is_codex_limit_id(event.limit_id)
    return "current", anomalous


def _is_codex_limit_id(limit_id: str | None) -> bool:
    """Accept Codex-owned sub-limit labels when the model context is explicit."""
    return limit_id is None or limit_id == "codex" or limit_id.startswith("codex_")


def _inside_account_interval(
    timestamp: datetime,
    account_key: str,
    intervals: tuple[CodexAccountInterval, ...],
) -> bool:
    for interval in intervals:
        if interval.account_key != account_key or timestamp < interval.started_at:
            continue
        confirmed_end = interval.ended_at or interval.last_seen_at
        if timestamp <= confirmed_end:
            return True
    return False


# Per million noncached input, cached input and output tokens.
# https://learn.chatgpt.com/docs/pricing and https://developers.openai.com/api/docs/pricing
def codex_model_api_rates(model: str) -> tuple[float, float, float] | None:
    """Standard short-context USD rates per 1M tokens for a known model."""
    price = codex_pricing.active.models.get(model.strip().casefold())
    return price.usd if price else None


def estimate_codex_standard_api_usd(model: CodexModelUsage) -> float | None:
    """Estimate known model tokens at standard API rates, without surcharges."""
    rates = codex_model_api_rates(model.model)
    if rates is None or model.cached_input_tokens > model.input_tokens:
        return None
    if model.total_tokens != model.input_tokens + model.output_tokens:
        return None
    input_rate, cached_rate, output_rate = rates
    return (
        (model.input_tokens - model.cached_input_tokens) * input_rate
        + model.cached_input_tokens * cached_rate
        + model.output_tokens * output_rate
    ) / 1_000_000


_API_ULTRAFAST_PROMOTION_END = datetime(2027, 3, 1, 8, tzinfo=UTC)


def _api_usage_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 10**18:
        return None
    return value


def _api_pricing_for_event(
    model: str, event: _LocalTokenEvent, speed: str, prices: codex_pricing.PriceList | None = None,
) -> CodexApiPricingBucket:
    """Price only fields supported by the event; the result is not a bill.

    https://developers.openai.com/api/docs/models/gpt-6.2-sol
    https://developers.openai.com/api/docs/guides/prompt-caching
    """
    model = model.strip().casefold()
    normalized_speed = {
        "default": "standard", "fast": "fast", "priority": "fast",
        "ultrafast": "ultrafast", "batch": "batch", "flex": "flex",
    }.get(speed, "unknown")
    last = event.last_usage
    details = last.get("input_tokens_details")
    details = details if isinstance(details, dict) else {}
    input_tokens = _api_usage_int(last.get("input_tokens"))
    output_tokens = _api_usage_int(last.get("output_tokens"))
    cached = _api_usage_int(last.get("cached_input_tokens", details.get("cached_tokens")))
    cache_write = _api_usage_int(last.get("cache_write_input_tokens", details.get("cache_write_tokens")))
    price = (prices or codex_pricing.active).models.get(model)
    threshold = price.context if price else None
    context = (
        ("long" if input_tokens > threshold else "short")
        if input_tokens is not None and threshold is not None
        else "unknown"
    )
    rates = price.usd if price else None
    multiplier = {
        "standard": 1.0, "fast": 2.0, "batch": 0.5, "flex": 0.5,
    }.get(normalized_speed)
    if normalized_speed == "flex" and (not price or not price.flex):
        multiplier = None
    if normalized_speed == "ultrafast" and price and price.ultrafast:
        multiplier = (
            3.0 if model in {"gpt-6.2-astra", "gpt-6.2-sol"}
            and event.timestamp < _API_ULTRAFAST_PROMOTION_END else 6.0
        )
    total = event.usage.total_tokens
    priced_tokens = 0
    amount = 0.0
    if (rates is not None and threshold is not None and multiplier is not None
            and input_tokens is not None and output_tokens is not None
            and total == input_tokens + output_tokens):
        input_rate, cached_rate, output_rate = rates
        input_factor = 2.0 if context == "long" else 1.0
        output_factor = 1.5 if context == "long" else 1.0
        amount = output_tokens * output_rate * output_factor
        priced_tokens = output_tokens
        if cached is not None and cached <= input_tokens:
            amount += cached * cached_rate * input_factor
            priced_tokens += cached
            if cache_write is not None and cached + cache_write <= input_tokens:
                ordinary = input_tokens - cached - cache_write
                amount += ordinary * input_rate * input_factor
                priced_tokens += ordinary
                if cache_write:
                    retention = details.get("cache_write_tokens_details")
                    if isinstance(retention, dict):
                        short_write = _api_usage_int(retention.get("ttl_30m_tokens"))
                        long_write = _api_usage_int(retention.get("ttl_12h_tokens"))
                        if short_write is not None and long_write is not None and short_write + long_write == cache_write:
                            amount += (short_write * 1.25 + long_write * 2.5) * input_rate * input_factor
                            priced_tokens += cache_write
        amount = amount * multiplier / 1_000_000
    return CodexApiPricingBucket(
        normalized_speed, context, 1, total, priced_tokens, amount,
    )


def estimate_codex_api_usd(model: CodexModelUsage) -> tuple[float | None, int]:
    """Return known API-reference cost and tokens without sufficient evidence."""
    priced = sum(item.priced_tokens for item in model.api_pricing)
    if priced <= 0:
        return None, model.total_tokens
    return sum(item.reference_usd for item in model.api_pricing), max(0, model.total_tokens - priced)


@dataclass(frozen=True, slots=True)
class CodexApiReferenceEstimate:
    """API-price comparison, with aggregate fallback clearly identified."""

    value: float | None
    unknown_tokens: int
    aggregate_estimate: bool = False
    speed_basis: str | None = None
    token_basis: str | None = None


def estimate_codex_api_reference(
    model: CodexModelUsage, *, fast_uses: int = 0, standard_uses: int = 0,
    device_tokens: CodexTokenUsage | None = None,
) -> CodexApiReferenceEstimate:
    """Prefer request details; estimate legacy totals without claiming a bill.

    Older peers record fast and ultrafast together, and speed by device rather
    than model. Assume their recorded turn mix applies to this model's tokens,
    charge the combined fast group at the API Fast rate, and use short-context
    rates. If per-model token categories are missing, allocate device categories
    proportionally to the model's total. Cache writes cannot be separated from
    ordinary input in old model totals. These are aggregate estimates, not bills.
    """
    known, unknown_tokens = estimate_codex_api_usd(model)
    if known is not None:
        return CodexApiReferenceEstimate(known, unknown_tokens)
    if model.total_tokens <= 0:
        return CodexApiReferenceEstimate(None, model.total_tokens)
    standard = estimate_codex_standard_api_usd(model)
    if standard is None:
        rates = codex_model_api_rates(model.model)
        if (
            rates is None or device_tokens is None
            or device_tokens.total_tokens <= 0
            or model.total_tokens > device_tokens.total_tokens
            or device_tokens.total_tokens != device_tokens.input_tokens + device_tokens.output_tokens
            or device_tokens.cached_input_tokens > device_tokens.input_tokens
            or min(device_tokens.input_tokens, device_tokens.cached_input_tokens, device_tokens.output_tokens) < 0
        ):
            return CodexApiReferenceEstimate(None, model.total_tokens)
        input_rate, cached_rate, output_rate = rates
        device_standard = (
            (device_tokens.input_tokens - device_tokens.cached_input_tokens) * input_rate
            + device_tokens.cached_input_tokens * cached_rate
            + device_tokens.output_tokens * output_rate
        ) / 1_000_000
        standard = device_standard * model.total_tokens / device_tokens.total_tokens
        token_basis = "device_mix"
    else:
        token_basis = "model"

    fast = max(0, fast_uses)
    normal = max(0, standard_uses)
    speed_total = fast + normal
    price = codex_pricing.active.models.get(model.model.strip().casefold())
    if speed_total and price and price.context:
        # The supported models have a Fast API rate of 2x standard. A legacy
        # fast_uses count can also include Ultrafast and is not per-model.
        return CodexApiReferenceEstimate(
            standard * (1.0 + fast / speed_total), 0, True, "device_mix", token_basis,
        )
    return CodexApiReferenceEstimate(standard, 0, True, "standard", token_basis)


def _weighted_credits(
    model: str, usage: CodexTokenUsage, speed: str, prices: codex_pricing.PriceList | None = None,
) -> float | None:
    """Return a quota-comparison weight, not a paid-credit charge or bill.

    Speed multipliers are for included subscription usage. Purchased credits
    and API-key sessions have different billing rules.
    """
    price = (prices or codex_pricing.active).models.get(model.strip().casefold())
    if not price:
        return None
    factor = {"default": 1.0, "fast": price.fast, "priority": price.fast, "ultrafast": price.ultrafast}.get(speed)
    if factor is None:
        return None
    rates = price.credits
    if usage.total_tokens > 0 and not any(
        (usage.input_tokens, usage.cached_input_tokens, usage.output_tokens)
    ):
        return None
    input_rate, cached_rate, output_rate = rates
    noncached_input = max(0, usage.input_tokens - usage.cached_input_tokens)
    weighted = (
        noncached_input * input_rate
        + usage.cached_input_tokens * cached_rate
        + usage.output_tokens * output_rate
    ) / 1_000_000
    return weighted * factor


@dataclass(frozen=True, slots=True)
class CodexWeightEstimate:
    """Comparable weight and whether it required assumptions about the logs."""

    value: float | None
    approximate: bool


def _reconstructed_model_weight(
    item: CodexModelUsage, tokens: CodexTokenUsage, fast_fraction: float,
) -> float | None:
    if item.total_tokens <= 0:
        return None
    if item.input_tokens or item.output_tokens or item.cached_input_tokens:
        usage = CodexTokenUsage(
            input_tokens=item.input_tokens,
            cached_input_tokens=item.cached_input_tokens,
            output_tokens=item.output_tokens,
            total_tokens=item.total_tokens,
        )
    elif tokens.input_tokens or tokens.output_tokens or tokens.cached_input_tokens:
        fraction = item.total_tokens / tokens.total_tokens
        usage = CodexTokenUsage(
            input_tokens=round(tokens.input_tokens * fraction),
            cached_input_tokens=round(tokens.cached_input_tokens * fraction),
            output_tokens=round(tokens.output_tokens * fraction),
            total_tokens=item.total_tokens,
        )
    else:
        return None
    standard = _weighted_credits(item.model, usage, "default")
    if standard is None or standard <= 0:
        return None
    fast = _weighted_credits(item.model, usage, "fast")
    return standard + ((fast if fast is not None else standard) - standard) * fast_fraction


def estimate_codex_device_weight(
    tokens: CodexTokenUsage,
    models: tuple[CodexModelUsage, ...],
    *,
    fast_uses: int,
    standard_uses: int,
    weighted_credits: float | None,
    weighted_complete: bool,
    weight_version: int | None,
) -> CodexWeightEstimate:
    """Recalculate older snapshots from their per-model token breakdown.

    Older snapshots record speed counts for the device as a whole, not per
    model. Apply that mix to each known model. Unpriced or missing models are
    estimated using this device's average known-model weight per token.
    """
    if (
        weight_version == codex_pricing.active.version
        and weighted_complete
        and weighted_credits is not None
        and weighted_credits > 0
    ):
        return CodexWeightEstimate(weighted_credits, False)
    if tokens.total_tokens <= 0:
        return CodexWeightEstimate(None, True)

    speed_total = max(0, fast_uses) + max(0, standard_uses)
    fast_fraction = max(0, fast_uses) / speed_total if speed_total else 0.0
    known_tokens = 0
    known_weight = 0.0
    for item in models:
        weight = _reconstructed_model_weight(item, tokens, fast_fraction)
        if weight is None:
            continue
        known_weight += weight
        known_tokens += item.total_tokens

    if known_tokens <= 0 or known_weight <= 0:
        return CodexWeightEstimate(None, True)
    # This also accounts for unpriced models and model rows omitted from a
    # capped snapshot, without treating their usage as free.
    return CodexWeightEstimate(known_weight * tokens.total_tokens / known_tokens, True)


@dataclass(frozen=True, slots=True)
class CodexWeightBreakdown:
    """Model contributions aligned with model rows and any unlisted remainder."""

    per_model: tuple[float | None, ...]
    other_weight: float | None
    approximate: bool


def breakdown_codex_device_weight(
    tokens: CodexTokenUsage,
    models: tuple[CodexModelUsage, ...],
    *,
    fast_uses: int,
    standard_uses: int,
    weighted_credits: float | None,
    weighted_complete: bool,
    weight_version: int | None,
) -> CodexWeightBreakdown:
    """Explain the same weight used by the device ranking."""
    estimate = estimate_codex_device_weight(
        tokens, models, fast_uses=fast_uses, standard_uses=standard_uses,
        weighted_credits=weighted_credits, weighted_complete=weighted_complete,
        weight_version=weight_version,
    )
    if estimate.value is None:
        return CodexWeightBreakdown(tuple(None for _ in models), None, True)

    if not estimate.approximate and all(
        item.weighted_credits is not None or item.total_tokens == 0 for item in models
    ):
        values = tuple(float(item.weighted_credits or 0) for item in models)
        remainder = estimate.value - sum(values)
        if remainder >= -1e-7:
            return CodexWeightBreakdown(values, max(0.0, remainder), False)

    if tokens.total_tokens <= 0:
        return CodexWeightBreakdown(tuple(None for _ in models), estimate.value, True)
    speed_total = max(0, fast_uses) + max(0, standard_uses)
    fast_fraction = max(0, fast_uses) / speed_total if speed_total else 0.0
    known = tuple(_reconstructed_model_weight(item, tokens, fast_fraction) for item in models)
    known_tokens = sum(item.total_tokens for item, weight in zip(models, known) if weight is not None)
    known_weight = sum(weight for weight in known if weight is not None)
    if known_tokens <= 0 or known_weight <= 0:
        return CodexWeightBreakdown(tuple(None for _ in models), estimate.value, True)
    average = known_weight / known_tokens
    values = tuple(
        weight if weight is not None else item.total_tokens * average
        for item, weight in zip(models, known)
    )
    other_tokens = max(0, tokens.total_tokens - sum(item.total_tokens for item in models))
    other_weight = other_tokens * average
    parts_total = sum(values) + other_weight
    if parts_total <= 0:
        return CodexWeightBreakdown(tuple(None for _ in models), estimate.value, True)
    scale = estimate.value / parts_total
    return CodexWeightBreakdown(tuple(value * scale for value in values), other_weight * scale, True)


def _valid_model_name(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value.strip()) <= 80
        and not any(char in value for char in "\r\n\x00")
    )


def _parse_api_pricing(value: object) -> tuple[CodexApiPricingBucket, ...]:
    if not isinstance(value, (list, tuple)) or len(value) > 18:
        return ()
    buckets: list[CodexApiPricingBucket] = []
    seen: set[tuple[str, str]] = set()
    for raw in value:
        try:
            if isinstance(raw, CodexApiPricingBucket):
                item = raw
            elif isinstance(raw, dict):
                item = CodexApiPricingBucket(**raw)
            elif isinstance(raw, (list, tuple)) and len(raw) == 6:
                item = CodexApiPricingBucket(*raw)
            else:
                return ()
        except (TypeError, ValueError):
            return ()
        key = (item.speed, item.context)
        counters = (item.requests, item.total_tokens, item.priced_tokens)
        if (
            not isinstance(item.speed, str)
            or item.speed not in {"standard", "fast", "ultrafast", "batch", "flex", "unknown"}
            or not isinstance(item.context, str)
            or item.context not in {"short", "long", "unknown"}
            or key in seen
            or any(isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= 10**18 for n in counters)
            or item.priced_tokens > item.total_tokens
            or isinstance(item.reference_usd, bool)
            or not isinstance(item.reference_usd, (int, float))
            or not 0 <= item.reference_usd <= 10**18
            or not math.isfinite(item.reference_usd)
            or (item.priced_tokens == 0 and item.reference_usd != 0)
        ):
            return ()
        seen.add(key)
        buckets.append(item)
    return tuple(sorted(buckets, key=lambda item: (item.speed, item.context)))


def _parse_model_usage(value: object) -> tuple[CodexModelUsage, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    parsed: list[CodexModelUsage] = []
    seen: set[str] = set()
    for raw in value:
        if isinstance(raw, CodexModelUsage):
            item = raw
        elif isinstance(raw, dict):
            raw_uses = raw.get("uses", 0)
            raw_tokens = raw.get("total_tokens", 0)
            if (
                isinstance(raw_uses, bool)
                or not isinstance(raw_uses, int)
                or isinstance(raw_tokens, bool)
                or not isinstance(raw_tokens, int)
            ):
                continue
            try:
                item = CodexModelUsage(
                    model=str(raw.get("model") or "").strip(),
                    uses=raw_uses,
                    total_tokens=raw_tokens,
                    input_tokens=_nonnegative_integer(raw.get("input_tokens")),
                    cached_input_tokens=_nonnegative_integer(raw.get("cached_input_tokens")),
                    output_tokens=_nonnegative_integer(raw.get("output_tokens")),
                    weighted_credits=(
                        float(raw["weighted_credits"])
                        if isinstance(raw.get("weighted_credits"), (int, float))
                        and not isinstance(raw.get("weighted_credits"), bool)
                        else None
                    ),
                    api_pricing=_parse_api_pricing(raw.get("api_pricing")),
                )
            except (TypeError, ValueError):
                continue
        else:
            continue
        if (
            not _valid_model_name(item.model)
            or item.model in seen
            or isinstance(item.uses, bool)
            or isinstance(item.total_tokens, bool)
            or not 0 <= item.uses <= 10**12
            or not 0 <= item.total_tokens <= 10**18
            or not 0 <= item.input_tokens <= 10**18
            or not 0 <= item.cached_input_tokens <= 10**18
            or not 0 <= item.output_tokens <= 10**18
            or (item.weighted_credits is not None and not 0 <= item.weighted_credits <= 10**18)
            or item.api_pricing != _parse_api_pricing(item.api_pricing)
            or sum(bucket.total_tokens for bucket in item.api_pricing) > item.total_tokens
        ):
            continue
        seen.add(item.model)
        parsed.append(item)
    parsed.sort(key=lambda item: (-item.uses, -item.total_tokens, item.model.casefold()))
    return tuple(parsed)


def _parse_reasoning_usage(value: object) -> tuple[CodexReasoningUsage, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    parsed: list[CodexReasoningUsage] = []
    seen: set[str] = set()
    for raw in value[:20]:
        if isinstance(raw, CodexReasoningUsage):
            item = raw
        elif isinstance(raw, dict):
            raw_uses = raw.get("uses", 0)
            effort = _valid_reasoning_effort(raw.get("effort"))
            if (
                effort is None
                or isinstance(raw_uses, bool)
                or not isinstance(raw_uses, int)
            ):
                continue
            item = CodexReasoningUsage(effort=effort, uses=raw_uses)
        else:
            continue
        effort = _valid_reasoning_effort(item.effort)
        if (
            effort is None
            or effort != item.effort
            or effort in seen
            or isinstance(item.uses, bool)
            or not 0 <= item.uses <= 10**12
        ):
            continue
        seen.add(effort)
        parsed.append(item)
    parsed.sort(key=lambda item: (-item.uses, _reasoning_effort_sort_key(item.effort)))
    return tuple(parsed)


_REASONING_EFFORT_ORDER = {
    "max": 0,
    "xhigh": 1,
    "high": 2,
    "medium": 3,
    "low": 4,
    "minimal": 5,
    "none": 6,
    "unknown": 8,
}


def _reasoning_effort_sort_key(effort: str) -> tuple[int, str]:
    return _REASONING_EFFORT_ORDER.get(effort, 7), effort


def _valid_reasoning_effort(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().casefold()
    return normalized if re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", normalized) else None


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=UTC)
    return result.astimezone(UTC)


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _mask_email(email: str) -> str:
    local, separator, domain = email.partition("@")
    if not separator:
        return "当前 ChatGPT 账号"
    if len(local) <= 1:
        masked_local = "*"
    elif len(local) == 2:
        masked_local = f"{local[0]}*"
    else:
        # Fixed-width masking avoids leaking the original local-part length.
        masked_local = f"{local[:2]}*****"
    return f"{masked_local}@{domain}"


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _integer(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _nonnegative_integer(value: object) -> int:
    parsed = _integer(value)
    return max(0, parsed) if parsed is not None else 0


__all__ = [
    "AccountTokenSummary",
    "CodexAccount",
    "CodexAccountInterval",
    "CodexAccountObservationStore",
    "CodexApiReferenceEstimate",
    "CodexManualAttributionStore",
    "CodexAccountSnapshot",
    "CodexCreditSummary",
    "CodexDeviceUsageSnapshot",
    "CodexDeviceUsageStore",
    "CodexModelUsage",
    "CodexReasoningUsage",
    "CodexRateLimit",
    "CodexRateLimitResetAvailability",
    "CodexRateLimitResetCredit",
    "CodexRateWindow",
    "CodexTokenUsage",
    "CodexUsageClient",
    "CodexUsageError",
    "CodexUsageHistoryStore",
    "CodexUsageReport",
    "CodexWeightBreakdown",
    "CodexWeightEstimate",
    "DailyTokenUsage",
    "LocalCodexUsage",
    "apply_device_claims",
    "pending_device_usage",
    "breakdown_codex_device_weight",
    "codex_model_api_rates",
    "discover_codex_executable",
    "discover_codex_executables",
    "estimate_codex_device_weight",
    "estimate_codex_api_reference",
    "estimate_codex_standard_api_usd",
    "is_codex_unstarted_device_cycle",
    "locate_codex_home",
    "scan_local_codex_usage",
    "codex_account_observation_path",
    "codex_manual_attribution_path",
    "codex_device_usage_path",
]
