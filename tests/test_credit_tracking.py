"""Purchased credit accounting across counter resets and asynchronous peers."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import time

from PySide6.QtWidgets import QInputDialog

from petnest.core.codex_usage import CodexCreditSummary, CodexDeviceUsageSnapshot, CodexDeviceUsageStore
from petnest.core.codex_usage_sync import CodexUsageSyncCoordinator
from petnest.core.credit_tracking import CreditTracker, Sample, summarize
from petnest.core.lan_service import LanInteractionService
from petnest.ui.codex_usage_dialog import CodexUsageDialog
from petnest.ui.credit_usage_dialog import credits
from tests.test_codex_usage_sync import _report


def point(t, device, balance, tokens, weight=None):
    return Sample(t, device, device, Decimal(str(balance)) if balance is not None else None, tokens, weight, 4, 0)


def test_same_balance_on_two_devices_is_counted_once_and_uses_only_increments():
    samples = [
        point(0, "A", 125, 100000, 900),
        point(0, "B", 125, 0, 0),
        point(300, "A", 125, 200000, 950),
        point(300, "B", 125, 2000, 10),
        point(600, "A", 105, 201000, 952),
        point(600, "B", 105, 3000, 18),
    ]
    usage = summarize(samples[::-1] + samples[-2:], {})
    assert usage.spent == 20
    assert usage.unassigned == 0
    assert usage.shares == {"A": 4, "B": 16}
    assert not usage.token_fallback


def test_top_up_and_missing_activity_never_become_device_charges():
    usage = summarize([point(0, "A", 10, 0), point(300, "A", 6, 40),
                       point(600, "A", 106, 100), point(900, "A", 100, 100),
                       point(2200, "A", 90, 130), point(2500, "A", 88, 5)], {})
    assert usage.spent == 22
    assert usage.unassigned == 18
    assert usage.shares == {"A": 4}
    assert usage.token_fallback


def test_delayed_peer_can_close_interval_without_sending_balance():
    samples = [point(0, "A", "44.55", 50, 1), point(300, "A", "44.45", 60, 2),
               point(0, "B", None, 100), point(600, "B", None, 160)]
    usage = summarize(samples, {})
    assert usage.spent == Decimal("0.10")
    assert usage.shares == {"A": Decimal("0.025"), "B": Decimal("0.075")}
    assert usage.token_fallback


def test_first_sample_no_activity_no_balance_and_tiny_amounts():
    assert not summarize([], {}).shares
    assert summarize([point(0, "A", None, 50)], {}).started is None
    single = summarize([point(0, "A", 50, 100)], {})
    assert not single.spent and single.people()[0][2] is None
    assert credits(Decimal("0.0001")) == "<0.01"
    assert credits(Decimal("1000.000")) == "1,000"
    assert credits(None) == "—"


def test_reassigned_pending_and_long_device_gap_are_not_distributed():
    a = replace(point(0, "A", 500, 60), pending=40)
    usage = summarize([a, point(300, "A", 450, 100), point(0, "B", None, 20),
                       point(1200, "B", None, 200)], {})
    assert usage.spent == usage.unassigned == 50


def snapshot(tmp_path, device, at, balance, tokens):
    report = _report(tmp_path, total_tokens=tokens, reset=datetime.now(UTC) + timedelta(days=5))
    return replace(CodexDeviceUsageSnapshot.from_report(report, device_id=device, device_label=device),
                   updated_at=datetime.fromtimestamp(at, UTC).isoformat(),
                   credit_summary=CodexCreditSummary(balance=balance))


def test_history_is_local_deduplicated_and_isolated(tmp_path):
    tracker = CreditTracker(tmp_path / "credits.db")
    now = int(time.time())
    initial = snapshot(tmp_path, "Home", now - 300, "100", 100)
    latest = snapshot(tmp_path, "Home", now, "90", 160)
    reset = initial.window_resets_at
    for sample in (latest, initial, latest, replace(latest, account_key="b" * 24),
                   replace(latest, window_resets_at=reset + 9999)):
        tracker.record(sample)
    tracker.set_owner(initial.account_key, "Home", "小明")
    reopened = CreditTracker(tracker.path)
    assert reopened.usage(initial.account_key, reset + 3).people() == [("小明", ["Home"], 10)]
    assert reopened.usage("b" * 24, reset).people() == [("Home", ["Home"], None)]
    assert reopened.usage(initial.account_key, reset + 9999).spent == 0
    assert b"@example.com" not in tracker.path.read_bytes()
    tracker.set_owner(initial.account_key, "Home", "")
    assert not tracker.usage(initial.account_key, reset).owners


def test_credit_dialog_merges_only_assigned_devices(qtbot, tmp_path, monkeypatch):
    path = tmp_path / "history.json"
    tracker = CreditTracker(tmp_path / "credits.db")
    now = int(time.time())
    for name in ("Home", "Office"):
        tracker.record(snapshot(tmp_path, name, now - 300, "150", 500))
        peer = snapshot(tmp_path, name, now, "125.50", 600)
        tracker.record(peer)
    dialog = CodexUsageDialog(path, auto_refresh=False, credit_tracker=tracker)
    qtbot.addWidget(dialog)
    dialog._show_remote_cycle((peer,))
    assert "24.5 Credits" in dialog.credit_spend_label.text()
    dialog.credit_usage_button.click()
    details = dialog._credit_dialog
    qtbot.addWidget(details)
    assert details.tree.topLevelItemCount() == 2
    monkeypatch.setattr(QInputDialog, "getText", lambda *args, **kwargs: ("小明", True))
    for name in ("Home", "Office"):
        row = next(details.tree.topLevelItem(i) for i in range(2) if details.tree.topLevelItem(i).text(0) == name)
        details.tree.setCurrentItem(row)
        details.assign.click()
    row = details.tree.topLevelItem(0)
    assert row.text(0) == "小明" and row.text(2) == "24.5"
    assert row.childCount() == 2 and row.child(0).text(2) == "12.25"
    dialog._show_remote_cycle((replace(peer, account_key="b" * 24),))
    assert details.tree.topLevelItemCount() == 0
    assert "暂无余额记录" in details.summary.text()


def test_background_tracking_when_unlocked_without_peers(qtbot, tmp_path, monkeypatch):
    tracker = CreditTracker(tmp_path / "credits.db")
    service = LanInteractionService(device_id="local", display_name="Mac", pet_name="Pet", port=0)
    sync = CodexUsageSyncCoordinator(service, CodexDeviceUsageStore(tmp_path / "devices.json"),
                                    device_label=lambda: "Mac", credit_tracker=tracker)
    try:
        calls = []
        monkeypatch.setattr(sync, "_start_fetch", lambda action, context: calls.append(action))
        sync.sync_now()
        assert calls == ["initiate"]
        report = _report(tmp_path, total_tokens=200, reset=datetime.now(UTC) + timedelta(days=5))
        report = replace(report, primary_limit=replace(report.primary_limit, credit_balance="42"))
        sync.sync_report(report)
        reset = int(report.primary_limit.primary.resets_at.timestamp())
        assert tracker.usage(report.account.key, reset).started is not None
        peer = snapshot(tmp_path, "Office", int(time.time()), "42", 200)
        sync._save_incoming_snapshot(peer)
        assert tracker.usage(report.account.key, reset).labels == {"local": "Mac", "Office": "Office"}
    finally:
        sync.stop()


def test_stale_peer_balance_cannot_duplicate_a_debit():
    usage = summarize([
        point(0, "A", 100, 0), point(1, "B", 100, 0),
        point(300, "A", 90, 50), point(303, "B", 100, 30),
        point(306, "B", 90, 40), point(310, "A", 120, 60),
        point(400, "A", 110, 90),
    ], {})
    assert usage.spent == 20
    assert sum(usage.shares.values()) + usage.unassigned == usage.spent
