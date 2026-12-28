"""Mutual Codex usage synchronization over a manually connected LAN peer."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication
import pytest

from petnest.core.codex_usage import (
    CODEX_USAGE_WEIGHT_VERSION,
    AccountTokenSummary,
    CodexApiPricingBucket,
    CodexAccount,
    CodexCreditSummary,
    CodexDeviceUsageSnapshot,
    CodexDeviceUsageStore,
    CodexModelUsage,
    CodexReasoningUsage,
    CodexRateLimit,
    CodexRateLimitResetAvailability,
    CodexRateLimitResetCredit,
    CodexRateWindow,
    CodexUsageHistoryStore,
    CodexTokenUsage,
    CodexUsageReport,
    LocalCodexUsage,
    apply_device_claims,
    pending_device_usage,
)
from petnest.core.codex_usage_sync import CodexUsageSyncCoordinator
from petnest.core.lan_interaction import LanPacketCodec, LanProtocolError
from petnest.core.lan_service import LanInteractionService
from petnest.models.lan_interaction import LanPeer


def _report(tmp_path, *, total_tokens: int, reset: datetime) -> CodexUsageReport:
    window = CodexRateWindow(4, 10_080, reset)
    limit = CodexRateLimit(
        limit_id="codex",
        limit_name="Codex",
        plan_type="pro",
        primary=window,
        secondary=None,
        credit_balance=None,
        has_credits=False,
        unlimited_credits=False,
    )
    return CodexUsageReport(
        account=CodexAccount("a" * 24, "us*****@example.com", "pro"),
        rate_limits=(limit,),
        primary_limit=limit,
        account_tokens=AccountTokenSummary(),
        daily_usage=(),
        local_usage=LocalCodexUsage(
            tokens=CodexTokenUsage(
                input_tokens=total_tokens - 100,
                output_tokens=100,
                total_tokens=total_tokens,
                requests=2,
            ),
            model_usage=(CodexModelUsage("gpt-5.6-sol", uses=2, total_tokens=total_tokens),),
            reasoning_usage=(CodexReasoningUsage("high", uses=2),),
            fast_uses=1,
            standard_uses=1,
        ),
        fetched_at=datetime.now(UTC),
        codex_home=tmp_path,
    )


def test_sync_packet_round_trip_keeps_only_validated_numeric_snapshot() -> None:
    snapshot = CodexDeviceUsageSnapshot(
        account_key="a" * 24,
        device_id="sender",
        device_label="MacBook",
        window_resets_at=2_000_000_000,
        window_duration_minutes=10_080,
        updated_at=datetime.now(UTC).replace(microsecond=0).isoformat(),
        input_tokens=900,
        cached_input_tokens=400,
        cache_write_input_tokens=0,
        output_tokens=100,
        reasoning_output_tokens=0,
        total_tokens=1_000,
        requests=2,
        model_usage=(CodexModelUsage(
            "gpt-5.6-sol", uses=2, total_tokens=1_000,
            api_pricing=(CodexApiPricingBucket("fast", "short", 2, 1_000, 700, 0.025),),
        ),),
        reasoning_usage=(
            CodexReasoningUsage("high", uses=1),
            CodexReasoningUsage("medium", uses=1),
        ),
        account_label="us*****@example.com",
        plan_type="pro",
        account_used_percent=12.5,
        fast_uses=7,
        standard_uses=3,
        files_scanned=12,
        files_skipped=1,
        scan_status="matched",
        weighted_credits=1.25,
        weighted_complete=True,
        weight_version=CODEX_USAGE_WEIGHT_VERSION,
        pending_tokens=250,
        anomaly_tokens=1_000,
    )
    packet = LanPacketCodec.codex_usage_sync(
        kind="codex_usage_sync_request",
        request_id="request-1",
        target_device_id="receiver",
        snapshot=snapshot,
    )

    decoded = LanPacketCodec.decode_codex_usage_sync(
        LanPacketCodec.encode(packet),
        local_device_id="receiver",
    )

    assert decoded.request_id == "request-1"
    assert decoded.snapshot == snapshot

    encoded_pricing = packet["usage"]["models"][0].pop("api_pricing")
    old_sender = LanPacketCodec.decode_codex_usage_sync(
        LanPacketCodec.encode(packet), local_device_id="receiver"
    )
    assert old_sender.snapshot.model_usage[0].api_pricing == ()
    packet["usage"]["models"][0]["api_pricing"] = [["fast", "short", 2, 1_000, 1_001, 0.025]]
    with pytest.raises(LanProtocolError, match="参考费用明细"):
        LanPacketCodec.decode_codex_usage_sync(LanPacketCodec.encode(packet), local_device_id="receiver")
    packet["usage"]["models"][0]["api_pricing"] = encoded_pricing

    del packet["usage"]["weight_version"]
    legacy = LanPacketCodec.decode_codex_usage_sync(
        LanPacketCodec.encode(packet), local_device_id="receiver"
    )
    assert legacy.snapshot.weight_version is None
    packet["usage"]["weight_version"] = True
    with pytest.raises(LanProtocolError, match="加权版本"):
        LanPacketCodec.decode_codex_usage_sync(
            LanPacketCodec.encode(packet), local_device_id="receiver"
        )
    packet["usage"]["weight_version"] = CODEX_USAGE_WEIGHT_VERSION

    packet["usage"]["total_tokens"] = -1
    with pytest.raises(LanProtocolError, match="Token"):
        LanPacketCodec.decode_codex_usage_sync(
            LanPacketCodec.encode(packet),
            local_device_id="receiver",
        )
    packet["usage"]["total_tokens"] = 1_000
    packet["usage"]["scan_status"] = "invented"
    with pytest.raises(LanProtocolError, match="扫描状态"):
        LanPacketCodec.decode_codex_usage_sync(
            LanPacketCodec.encode(packet),
            local_device_id="receiver",
        )
    packet["usage"]["scan_status"] = "matched"
    packet["usage"]["reasoning_efforts"][0]["effort"] = "../high"
    with pytest.raises(LanProtocolError, match="推理强度"):
        LanPacketCodec.decode_codex_usage_sync(
            LanPacketCodec.encode(packet),
            local_device_id="receiver",
        )


def test_credit_summary_round_trip_and_legacy_packets(tmp_path):
    now = datetime.now(UTC).replace(microsecond=0)
    report = _report(tmp_path, total_tokens=500, reset=now + timedelta(days=6))
    report = replace(
        report, fetched_at=now,
        primary_limit=replace(report.primary_limit, credit_balance="245.12500", has_credits=True),
        rate_limit_reset_credits=CodexRateLimitResetAvailability(2, (
            CodexRateLimitResetCredit("private-id", "reset", "available",
                                      expires_at=now + timedelta(days=2), description="private-note"),
            CodexRateLimitResetCredit("used-id", "reset", "used", expires_at=now),
            CodexRateLimitResetCredit("early-id", "reset", "available", expires_at=now + timedelta(days=1)),
        )),
    )
    expected = CodexCreditSummary(2, (int(now.timestamp()) + 86400, int(now.timestamp()) + 172800), "245.12500")
    history = CodexUsageHistoryStore(tmp_path / "history.json")
    history.save_report(report)
    assert history.load()[0].credit_summary == expected
    snapshot = CodexDeviceUsageSnapshot.from_report(report, device_id="sender", device_label="Home")
    packet = LanPacketCodec.codex_usage_sync(
        kind="codex_usage_sync_response", request_id="request-1", target_device_id="receiver", snapshot=snapshot,
    )

    def decode():
        return LanPacketCodec.decode_codex_usage_sync(
            LanPacketCodec.encode(packet), local_device_id="receiver",
        ).snapshot

    received = decode()
    assert received.credit_summary == expected
    store = CodexDeviceUsageStore(tmp_path / "devices.json")
    store.save(received)
    assert store.load()[0].credit_summary == expected
    for data in (LanPacketCodec.encode(packet), store.path.read_bytes(), history.path.read_bytes()):
        assert b"private-id" not in data and b"private-note" not in data and b"early-id" not in data
    summary = packet.pop("credit_summary")
    assert decode().credit_summary is None
    for bad in ({"reset_count": True}, {"reset_count": -1}, {"balance": "NaN"},
                {"balance": "arbitrary text"}, {"reset_expiries": [False]}, {"unlimited": 1},
                {"reset_expiries": [2_000_000_000] * 3}):
        packet["credit_summary"] = {**summary, **bad}
        with pytest.raises(LanProtocolError):
            decode()


def test_large_pricing_details_do_not_break_lan_sync() -> None:
    pricing = tuple(
        CodexApiPricingBucket(speed, context, 1, 1, 1, 0.001)
        for speed in ("batch", "fast", "flex", "standard", "ultrafast", "unknown")
        for context in ("long", "short", "unknown")
    )
    models = tuple(
        CodexModelUsage(f"model-{i:02d}-" + "x" * 65, uses=18, total_tokens=18,
                        input_tokens=18, api_pricing=pricing)
        for i in range(20)
    )
    snapshot = CodexDeviceUsageSnapshot(
        account_key="a" * 24, device_id="sender", device_label="Office",
        window_resets_at=2_000_000_000, window_duration_minutes=10_080,
        updated_at=datetime.now(UTC).isoformat(), input_tokens=360, cached_input_tokens=0,
        cache_write_input_tokens=0, output_tokens=0, reasoning_output_tokens=0,
        total_tokens=360, requests=360, model_usage=models,
    )
    packet = LanPacketCodec.codex_usage_sync(
        kind="codex_usage_sync_request", request_id="request-1",
        target_device_id="receiver", snapshot=snapshot,
    )
    encoded = LanPacketCodec.encode(packet)
    assert len(encoded) <= 8192
    decoded = LanPacketCodec.decode_codex_usage_sync(encoded, local_device_id="receiver")
    assert len(decoded.snapshot.model_usage) == 20
    assert any(not model.api_pricing for model in decoded.snapshot.model_usage)
    assert any(model.api_pricing for model in decoded.snapshot.model_usage)


def test_first_discovered_lan_peer_triggers_sync_once(qtbot, tmp_path, monkeypatch) -> None:
    service = LanInteractionService(
        device_id="local-device",
        display_name="Local Mac",
        pet_name="Pet",
        port=0,
    )
    coordinator = CodexUsageSyncCoordinator(
        service,
        CodexDeviceUsageStore(tmp_path / "devices.json"),
        device_label=lambda: "Local Mac",
        auto_sync_discovered=True,
    )
    started: list[tuple[str, object]] = []
    monkeypatch.setattr(
        coordinator,
        "_start_fetch",
        lambda action, context: started.append((action, context)),
    )
    peer = LanPeer("peer-device", "Office PC", "Pet", "192.168.1.20", 18_487)

    service.peer_changed.emit(peer)
    service.peer_changed.emit(peer)

    assert started == [("initiate", ("peer-device",))]
    assert coordinator._periodic_timer.isActive()
    coordinator.stop()


def test_periodic_check_observes_account_without_lan_peers(qtbot, tmp_path, monkeypatch) -> None:
    service = LanInteractionService(
        device_id="local-device",
        display_name="Local Mac",
        pet_name="Pet",
        port=0,
    )
    coordinator = CodexUsageSyncCoordinator(
        service,
        CodexDeviceUsageStore(tmp_path / "devices.json"),
        device_label=lambda: "Local Mac",
    )
    started: list[tuple[str, object]] = []
    monkeypatch.setattr(
        coordinator,
        "_start_fetch",
        lambda action, context: started.append((action, context)),
    )

    coordinator.sync_now()

    assert started == [("observe", ())]
    assert coordinator._periodic_timer.isActive()
    coordinator.stop()



def test_manual_ip_connection_mutually_syncs_same_account_device_totals(qtbot, tmp_path) -> None:
    app = QCoreApplication.instance() or QCoreApplication([])
    del app
    reset = (datetime.now(UTC) + timedelta(days=6)).replace(microsecond=0)
    first_report = _report(tmp_path / "first-home", total_tokens=1_000, reset=reset)
    second_report = _report(tmp_path / "second-home", total_tokens=2_000, reset=reset)

    class FirstClient:
        def fetch_report(self) -> CodexUsageReport:
            return first_report

    class SecondClient:
        def fetch_report(self) -> CodexUsageReport:
            return second_report

    first_service = LanInteractionService(
        device_id="first-device",
        display_name="First Mac",
        pet_name="Pet",
        port=0,
    )
    second_service = LanInteractionService(
        device_id="second-device",
        display_name="Second PC",
        pet_name="Pet",
        port=0,
    )
    first_store = CodexDeviceUsageStore(tmp_path / "first-devices.json")
    second_store = CodexDeviceUsageStore(tmp_path / "second-devices.json")
    first_sync = CodexUsageSyncCoordinator(
        first_service,
        first_store,
        device_label=lambda: "First Mac",
        client_factory=FirstClient,  # type: ignore[arg-type]
    )
    second_sync = CodexUsageSyncCoordinator(
        second_service,
        second_store,
        device_label=lambda: "Second PC",
        client_factory=SecondClient,  # type: ignore[arg-type]
    )
    assert first_service.start()
    assert second_service.start()

    assert first_service.probe_peer("127.0.0.1", second_service.port)
    qtbot.waitUntil(
        lambda: bool(first_store.load()) and bool(second_store.load()),
        timeout=5_000,
    )

    first_remote = first_store.load(
        account_key="a" * 24,
        window_resets_at=int(reset.timestamp()),
    )
    second_remote = second_store.load(
        account_key="a" * 24,
        window_resets_at=int(reset.timestamp()),
    )
    assert [(item.device_id, item.total_tokens) for item in first_remote] == [
        ("second-device", 2_000)
    ]
    assert [(item.device_id, item.total_tokens) for item in second_remote] == [
        ("first-device", 1_000)
    ]
    reopened = CodexDeviceUsageStore(tmp_path / "first-devices.json")
    assert reopened.load()[0].device_id == "second-device"

    # Send the correction twice over loopback, then reopen the receiving store.
    correction = pending_device_usage(replace(
        first_report, local_usage=replace(first_report.local_usage, pending_tokens=CodexTokenUsage(
            input_tokens=650, output_tokens=50, total_tokens=700, requests=1,
        )),
    ), first_remote[0])
    corrected = replace(first_report, fetched_at=datetime.now(UTC), device_claims=(correction,))
    first_sync.sync_report(corrected)
    first_sync.sync_report(corrected)
    qtbot.waitUntil(lambda: bool(second_store.load()[0].device_claims), timeout=5_000)
    received, = CodexDeviceUsageStore(second_store.path).load()
    assert received.total_tokens == 1000
    assert len(received.device_claims) == 1
    adjusted, = apply_device_claims(first_remote, received.device_claims)
    assert adjusted.total_tokens == 2700
    assert not first_store.load()[0].device_claims
    first_sync.sync_report(replace(first_report, fetched_at=datetime.now(UTC)))
    qtbot.waitUntil(lambda: not second_store.load()[0].device_claims, timeout=5_000)
    second_store.save(received)
    assert not second_store.load()[0].device_claims  # late response cannot resurrect undo

    first_sync.stop()
    second_sync.stop()
    first_service.stop()
    second_service.stop()


def test_lan_peers_exchange_different_accounts_without_merging_them(qtbot, tmp_path) -> None:
    app = QCoreApplication.instance() or QCoreApplication([])
    del app
    reset = (datetime.now(UTC) + timedelta(days=6)).replace(microsecond=0)
    first_report = _report(tmp_path / "first-home", total_tokens=1_000, reset=reset)
    second_report = replace(
        _report(tmp_path / "second-home", total_tokens=2_000, reset=reset),
        account=CodexAccount("b" * 24, "ot*****@example.com", "pro"),
        primary_limit=replace(first_report.primary_limit, credit_balance="42.50", has_credits=True),
        rate_limit_reset_credits=CodexRateLimitResetAvailability(1, (
            CodexRateLimitResetCredit("unused-id", "reset", "available", expires_at=reset),
        )),
    )

    class FirstClient:
        def fetch_report(self) -> CodexUsageReport:
            return first_report

    class SecondClient:
        def fetch_report(self) -> CodexUsageReport:
            return second_report

    first_service = LanInteractionService(
        device_id="first-device",
        display_name="First Mac",
        pet_name="Pet",
        port=0,
    )
    second_service = LanInteractionService(
        device_id="second-device",
        display_name="Second PC",
        pet_name="Pet",
        port=0,
    )
    first_store = CodexDeviceUsageStore(tmp_path / "first-devices.json")
    second_store = CodexDeviceUsageStore(tmp_path / "second-devices.json")
    first_sync = CodexUsageSyncCoordinator(
        first_service,
        first_store,
        device_label=lambda: "First Mac",
        client_factory=FirstClient,  # type: ignore[arg-type]
    )
    second_sync = CodexUsageSyncCoordinator(
        second_service,
        second_store,
        device_label=lambda: "Second PC",
        client_factory=SecondClient,  # type: ignore[arg-type]
    )
    assert first_service.start()
    assert second_service.start()

    assert first_service.probe_peer("127.0.0.1", second_service.port)
    qtbot.waitUntil(
        lambda: bool(first_store.load(account_key="b" * 24))
        and bool(second_store.load(account_key="a" * 24)),
        timeout=5_000,
    )

    assert first_store.load(account_key="a" * 24) == ()
    assert second_store.load(account_key="b" * 24) == ()
    assert first_store.load(account_key="b" * 24)[0].device_id == "second-device"
    assert first_store.load(account_key="b" * 24)[0].account_label == "ot*****@example.com"
    assert first_store.load(account_key="b" * 24)[0].account_used_percent == 4
    assert first_store.load(account_key="b" * 24)[0].credit_summary == CodexCreditSummary(
        1, (int(reset.timestamp()),), "42.50",
    )
    assert second_store.load(account_key="a" * 24)[0].device_id == "first-device"
    assert second_store.load(account_key="a" * 24)[0].credit_summary == CodexCreditSummary()

    first_sync.stop()
    second_sync.stop()
    first_service.stop()
    second_service.stop()


def test_claim_packet_scope_privacy_and_validation(tmp_path):
    reset = datetime.now(UTC) + timedelta(days=6)
    report = _report(tmp_path, total_tokens=1000, reset=reset)
    peer = CodexDeviceUsageSnapshot.from_report(report, device_id="other", device_label="Office")
    report = replace(report, local_usage=replace(
        report.local_usage,
        pending_event_ids=("secret-event",),
        pending_tokens=CodexTokenUsage(input_tokens=700, total_tokens=700, requests=1),
    ))
    correction = pending_device_usage(report, peer)
    report = replace(report, device_claims=(
        correction, replace(correction, updated_at=reset.isoformat()),
        replace(correction, account_key="b" * 24), replace(correction, window_resets_at=2_000_000_000),
        replace(correction, device_id="sender"),
    ))
    snapshot = CodexDeviceUsageSnapshot.from_report(report, device_id="sender", device_label="Home")
    assert len(snapshot.device_claims) == 1
    assert snapshot.device_claims[0].total_tokens == 1400
    packet = LanPacketCodec.codex_usage_sync(
        kind="codex_usage_sync_request", request_id="request", target_device_id="other", snapshot=snapshot,
    )
    encoded = LanPacketCodec.encode(packet)
    assert b"secret-event" not in encoded and b"pending_event_ids" not in encoded
    received = LanPacketCodec.decode_codex_usage_sync(encoded, local_device_id="other").snapshot
    assert received.device_claims[0].total_tokens == 1400
    packet["claims"][0]["usage"]["total_tokens"] = -1
    with pytest.raises(LanProtocolError):
        LanPacketCodec.decode_codex_usage_sync(LanPacketCodec.encode(packet), local_device_id="other")
    packet["claims"][0]["usage"]["total_tokens"] = 1400
    packet["claims"] *= 2
    with pytest.raises(LanProtocolError, match="重复"):
        LanPacketCodec.decode_codex_usage_sync(LanPacketCodec.encode(packet), local_device_id="other")
    packet.pop("claims")
    assert not LanPacketCodec.decode_codex_usage_sync(
        LanPacketCodec.encode(packet), local_device_id="other",
    ).snapshot.device_claims


def test_claim_targets_only_sent_to_matching_recent_peers(qtbot, tmp_path, monkeypatch):
    reset = datetime.now(UTC) + timedelta(days=6)
    report = _report(tmp_path, total_tokens=1000, reset=reset)
    target = CodexDeviceUsageSnapshot.from_report(report, device_id="office", device_label="Office")
    report = replace(report, device_claims=(target,))
    service = LanInteractionService(device_id="home", display_name="Home", pet_name="Pet", port=0)
    store = CodexDeviceUsageStore(tmp_path / "devices.json")
    store.save(target)
    store.save(replace(target, device_id="switched"))
    store.save(replace(target, device_id="switched", account_key="b" * 24,
                       updated_at=(report.fetched_at + timedelta(seconds=1)).isoformat()))
    store.save(replace(target, device_id="other-cycle", window_resets_at=target.window_resets_at - 200))
    sync = CodexUsageSyncCoordinator(service, store, device_label=lambda: "Home")
    sent = {}

    def send(**kwargs):
        sent[kwargs["target_device_id"]] = kwargs["snapshot"].device_claims
        return True

    monkeypatch.setattr(service, "send_codex_usage_sync", send)
    sync._send_report(report, ("office", "switched", "other-cycle", "unknown"))
    assert sent == {"office": (target,), "switched": (), "other-cycle": (), "unknown": ()}
    sync.stop()
