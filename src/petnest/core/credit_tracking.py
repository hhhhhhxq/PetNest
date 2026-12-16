"""Local account balance observations and approximate per-device credit shares."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import sqlite3
import time

from petnest.core.codex_usage import CodexDeviceUsageSnapshot, _credit_balance

# The normal LAN polling interval is five minutes. Don't infer activity across
# a long outage, an account switch, a reset or a scan that lost prior events.
MAX_GAP = 15 * 60
RETENTION = 90 * 86400
ZERO = Decimal(0)


@dataclass(frozen=True)
class Sample:
    at: int
    device: str
    label: str
    balance: Decimal | None
    tokens: int
    weight: float | None
    version: int | None
    pending: int


@dataclass(frozen=True)
class CreditUsage:
    started: int | None
    ended: int | None
    spent: Decimal
    unassigned: Decimal
    labels: dict[str, str]
    owners: dict[str, str]
    shares: dict[str, Decimal]
    token_fallback: bool

    def people(self) -> list[tuple[str, list[str], Decimal | None]]:
        groups: dict[tuple[str, str], list[str]] = defaultdict(list)
        for device in self.labels:
            owner = self.owners.get(device)
            groups[("owner", owner) if owner else ("device", device)].append(device)
        rows = []
        for (kind, key), devices in groups.items():
            amounts = [self.shares[d] for d in devices if d in self.shares]
            name = key if kind == "owner" else self.labels[key]
            rows.append((name, devices, sum(amounts, ZERO) if amounts else None))
        return sorted(rows, key=lambda row: (row[2] is None, -(row[2] or ZERO), row[0]))


def summarize(samples: list[Sample], owners: dict[str, str]) -> CreditUsage:
    """Count each account drop once, using only activity overlapping the drop."""
    balances: dict[int, Decimal] = {}
    devices: dict[str, dict[int, Sample]] = defaultdict(dict)
    last_seen: dict[str, Decimal] = {}
    previous: Decimal | None = None
    last_drop: int | None = None
    for point in sorted(samples, key=lambda s: s.at):
        devices[point.device][point.at] = point
        amount = point.balance
        if amount is None:
            continue
        # A second machine can still report its pre-debit balance during
        # the same sync round. Require evidence of a rise on that device
        # before treating a quick rebound as a top-up.
        prior = last_seen.get(point.device)
        last_seen[point.device] = amount
        if previous is not None:
            if (amount > previous and last_drop is not None and point.at - last_drop < 60
                    and (prior is None or amount == prior)):
                continue
            if amount < previous:
                last_drop = point.at
        balances[point.at] = previous = amount
    times = list(balances)
    labels = {key: next(reversed(rows.values())).label for key, rows in devices.items()}
    shares: dict[str, Decimal] = {}
    # Use one common unit per interval. Estimates can change as a peer's
    # closing sample arrives a few seconds later than the balance reading.
    activity: dict[int, list[tuple[str, float, float | None]]] = defaultdict(list)
    for device, rows in devices.items():
        points = list(rows.values())
        for first, last in zip(points, points[1:]):
            elapsed = last.at - first.at
            tokens = last.tokens - first.tokens
            if elapsed > MAX_GAP or tokens < 0 or last.pending < first.pending:
                continue
            weight = None
            if (first.version is not None and first.version == last.version
                    and first.weight is not None and last.weight is not None
                    and last.weight > first.weight):
                weight = last.weight - first.weight
            index = max(0, bisect_right(times, first.at) - 1)
            while index + 1 < len(times) and times[index] < last.at:
                start, end = times[index:index + 2]
                common = min(end, last.at) - max(start, first.at)
                if common > 0 and end - start <= MAX_GAP:
                    shares.setdefault(device, ZERO)
                    if tokens and balances[start] > balances[end]:
                        fraction = common / elapsed
                        activity[index].append((device, tokens * fraction, weight * fraction if weight else None))
                index += 1

    spent = unassigned = ZERO
    fallback = False
    for index, (start, end) in enumerate(zip(times, times[1:])):
        drop = balances[start] - balances[end]
        if drop <= 0:
            continue
        spent += drop
        contributors = activity.get(index)
        if not contributors:
            unassigned += drop
            continue
        use_tokens = any(weight is None for _, _, weight in contributors)
        fallback |= use_tokens
        amounts = [(device, Decimal(str(tokens if use_tokens else weight)))
                   for device, tokens, weight in contributors]
        total = sum((amount for _, amount in amounts), ZERO)
        remaining = drop
        for position, (device, amount) in enumerate(amounts):
            part = remaining if position == len(amounts) - 1 else drop * amount / total
            shares[device] += part
            remaining -= part
    return CreditUsage(times[0] if times else None, times[-1] if times else None,
                       spent, unassigned, labels, owners, shares, fallback)


class CreditTracker:
    """Local only. No account email, card ID, conversation or prompt content."""

    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def _open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch(mode=0o600)
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS samples (
                account TEXT, reset INTEGER, at INTEGER, device TEXT, label TEXT,
                balance TEXT, tokens INTEGER, weight REAL, version INTEGER, pending INTEGER,
                PRIMARY KEY(account, reset, at, device)) WITHOUT ROWID""")
            db.execute("CREATE INDEX IF NOT EXISTS by_time ON samples(at)")
            db.execute("""CREATE TABLE IF NOT EXISTS owners (
                account TEXT, device TEXT, name TEXT, PRIMARY KEY(account, device))""")
            yield db

    def record(self, snapshot: CodexDeviceUsageSnapshot) -> None:
        at = int(datetime.fromisoformat(snapshot.updated_at).timestamp())
        now = int(time.time())
        if not now - RETENTION <= at <= now + 60:
            return
        summary = snapshot.credit_summary
        balance = _credit_balance(summary.balance) if summary and not summary.unlimited else None
        weight = snapshot.weighted_credits
        if not snapshot.weighted_complete or weight is None:
            # Unknown review models can make the whole device total incomplete.
            # Retain known model contributions rather than historical estimates
            # that change whenever the device-wide speed mix changes.
            weight = sum(m.weighted_credits or 0 for m in snapshot.model_usage) or None
        if not snapshot.total_tokens:
            weight = 0.0
        with self._open() as db:
            db.execute("DELETE FROM samples WHERE at < ?", (now - RETENTION,))
            db.execute("""INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?)""",
                       (snapshot.account_key, snapshot.window_resets_at, at, snapshot.device_id,
                        snapshot.device_label, balance, snapshot.total_tokens, weight,
                        snapshot.weight_version, snapshot.pending_tokens))

    def set_owner(self, account: str, device: str, name: str) -> None:
        name = name.strip()
        if len(name) > 40 or not name.isprintable():
            raise ValueError("姓名最多 40 个可显示字符")
        with self._open() as db:
            if name:
                db.execute("INSERT OR REPLACE INTO owners VALUES (?,?,?)", (account, device, name))
            else:
                db.execute("DELETE FROM owners WHERE account=? AND device=?", (account, device))

    def usage(self, account: str, reset: int) -> CreditUsage:
        with self._open() as db:
            owners = dict(db.execute("SELECT device,name FROM owners WHERE account=?", (account,)))
            rows = db.execute("""SELECT at,device,label,balance,tokens,weight,version,pending FROM samples
                                 WHERE account=? AND reset BETWEEN ? AND ? ORDER BY at,device""",
                              (account, reset - 10, reset + 10))
            samples = [Sample(at, device, label, Decimal(balance) if balance is not None else None,
                              tokens, weight, version, pending)
                       for at, device, label, balance, tokens, weight, version, pending in rows]
        return summarize(samples, owners)
