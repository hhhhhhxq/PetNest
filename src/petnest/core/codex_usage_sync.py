"""Direct-LAN synchronization of per-device Codex token contributions."""

from __future__ import annotations

from dataclasses import dataclass, replace
import os
import sqlite3
from queue import Empty, Queue
from threading import Thread
from time import monotonic
from typing import Callable
import uuid

from PySide6.QtCore import QObject, QTimer, Signal

from petnest.core.codex_usage import (
    CodexDeviceUsageSnapshot,
    CodexDeviceUsageStore,
    CodexUsageClient,
    CodexUsageReport,
)
from petnest.core.credit_tracking import CreditTracker
from petnest.core.lan_interaction import ReceivedCodexUsageSync
from petnest.core.lan_service import LanInteractionService
from petnest.models.lan_interaction import LanPeer


ClientFactory = Callable[[], CodexUsageClient]
DeviceLabelFactory = Callable[[], str]


@dataclass(frozen=True, slots=True)
class _PendingRequest:
    peer_id: str
    deadline: float


class CodexUsageSyncCoordinator(QObject):
    """Fetch local usage off-thread and exchange direct device snapshots."""

    status_changed = Signal(str)
    snapshots_changed = Signal(str)
    credits_changed = Signal()

    def __init__(
        self,
        service: LanInteractionService,
        store: CodexDeviceUsageStore,
        *,
        device_label: DeviceLabelFactory,
        client_factory: ClientFactory = CodexUsageClient,
        auto_sync_discovered: bool | None = None,
        credit_tracker: CreditTracker | None = None,
        tracking_enabled: Callable[[], bool] = lambda: True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.service = service
        self.store = store
        self.credit_tracker = credit_tracker
        self._tracking_enabled = tracking_enabled
        self._device_label = device_label
        self._client_factory = client_factory
        if auto_sync_discovered is None:
            auto_sync_discovered = os.environ.get("PETNEST_LAN_AUTO_SYNC", "1").strip() != "0"
        self._trusted_peer_ids: set[str] = set()
        self._workers: set[Thread] = set()
        self._results: Queue[tuple[str, object, object]] = Queue()
        self._pending: dict[str, _PendingRequest] = {}
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(100)
        self._poll_timer.timeout.connect(self._drain_results)
        self._poll_timer.start()
        self._periodic_timer = QTimer(self)
        self._periodic_timer.setInterval(5 * 60 * 1000)
        self._periodic_timer.timeout.connect(self.sync_now)
        self._periodic_timer.start()
        self._startup_timer = QTimer(self)
        self._startup_timer.setSingleShot(True)
        self._startup_timer.setInterval(15_000)
        self._startup_timer.timeout.connect(self.sync_now)
        self._startup_timer.start()

        if auto_sync_discovered:
            service.peer_changed.connect(self._lan_peer_connected)
        else:
            service.manual_probe_succeeded.connect(self._lan_peer_connected)
        service.peer_removed.connect(self._peer_removed)
        service.codex_usage_sync_requested.connect(self._sync_requested)
        service.codex_usage_sync_received.connect(self._sync_received)

    def stop(self) -> None:
        self._poll_timer.stop()
        self._periodic_timer.stop()
        self._startup_timer.stop()
        self._trusted_peer_ids.clear()
        self._pending.clear()

    def sync_now(self) -> None:
        peer_ids = tuple(
            peer_id
            for peer_id in self._trusted_peer_ids
            if any(peer.device_id == peer_id for peer in self.service.peers())
        )
        track = self.credit_tracker is not None and self._tracking_enabled()
        self._start_fetch("initiate" if peer_ids or track else "observe", peer_ids)

    def sync_report(self, report: CodexUsageReport) -> None:
        """Reuse a report already fetched by the usage dialog."""
        peer_ids = tuple(
            peer_id
            for peer_id in self._trusted_peer_ids
            if any(peer.device_id == peer_id for peer in self.service.peers())
        )
        if peer_ids or (self.credit_tracker is not None and self._tracking_enabled()):
            self._send_report(report, peer_ids)

    def _lan_peer_connected(self, peer: LanPeer) -> None:
        """首次发现或手动连接一台设备时立即互换一次用量。"""
        if peer.device_id in self._trusted_peer_ids:
            return
        self._trusted_peer_ids.add(peer.device_id)
        if not self._periodic_timer.isActive():
            self._periodic_timer.start()
        self.status_changed.emit(f"已发现 {peer.display_name}，正在同步 Codex 用量…")
        self._start_fetch("initiate", (peer.device_id,))

    def _peer_removed(self, device_id: str) -> None:
        self._trusted_peer_ids.discard(device_id)

    def _sync_requested(self, received: ReceivedCodexUsageSync) -> None:
        self._save_incoming_snapshot(received.snapshot)
        self._start_fetch("respond", received)

    def _sync_received(self, received: ReceivedCodexUsageSync) -> None:
        pending = self._pending.pop(received.request_id, None)
        snapshot = received.snapshot
        if pending is None:
            return
        if snapshot.device_id != pending.peer_id:
            self.status_changed.emit("已忽略来源设备不匹配的同步结果")
            return
        self._save_incoming_snapshot(snapshot)

    def _record_credits(self, snapshot: CodexDeviceUsageSnapshot) -> None:
        if self.credit_tracker is None or not self._tracking_enabled():
            return
        try:
            self.credit_tracker.record(snapshot)
        except (OSError, sqlite3.Error, ValueError, OverflowError) as error:
            self.status_changed.emit(f"无法记录 Credits 用量：{error}")
            return
        self.credits_changed.emit()

    def _save_incoming_snapshot(self, snapshot: CodexDeviceUsageSnapshot) -> None:
        try:
            self.store.save(snapshot)
        except (OSError, ValueError) as error:
            self.status_changed.emit(f"无法保存 Codex 同步结果：{error}")
            return
        self._record_credits(snapshot)
        self.snapshots_changed.emit(snapshot.account_key)
        self.status_changed.emit(f"已与 {snapshot.device_label} 同步 Codex 用量")

    def _start_fetch(self, action: str, context: object) -> None:
        self._workers = {worker for worker in self._workers if worker.is_alive()}
        if len(self._workers) >= 4:
            self.status_changed.emit("Codex 用量同步请求较多，将在下次刷新时重试")
            return
        worker = Thread(
            target=self._fetch_worker,
            args=(action, context),
            daemon=True,
            name="petnest-codex-lan-sync",
        )
        self._workers.add(worker)
        worker.start()

    def _fetch_worker(self, action: str, context: object) -> None:
        try:
            client = self._client_factory()
            report: object = (
                client.observe_account()
                if action == "observe"
                else client.fetch_report()
            )
        except Exception as error:  # noqa: BLE001 - delivered safely to the Qt thread.
            report = error
        self._results.put((action, context, report))

    def _drain_results(self) -> None:
        self._workers = {worker for worker in self._workers if worker.is_alive()}
        now = monotonic()
        expired = [request_id for request_id, item in self._pending.items() if item.deadline <= now]
        for request_id in expired:
            self._pending.pop(request_id, None)
        if expired:
            self.status_changed.emit("等待对方用量回复超时；可能读取较慢、读取失败或网络不通")
        while True:
            try:
                action, context, result = self._results.get_nowait()
            except Empty:
                return
            if not isinstance(result, CodexUsageReport):
                if action == "observe":
                    continue
                message = str(result) or result.__class__.__name__
                self.status_changed.emit(f"Codex 用量同步失败：{message}")
                continue
            if action == "respond" and isinstance(context, ReceivedCodexUsageSync):
                self._respond_with_report(result, context)
                continue
            if action == "observe":
                continue
            if action == "initiate" and isinstance(context, tuple):
                self._send_report(result, tuple(str(item) for item in context))

    def _send_report(self, report: CodexUsageReport, peer_ids: tuple[str, ...]) -> None:
        try:
            snapshot = CodexDeviceUsageSnapshot.from_report(
                report,
                device_id=self.service.device_id,
                device_label=self._device_label(),
            )
        except ValueError as error:
            self.status_changed.emit(f"Codex 用量同步失败：{error}")
            return
        self._record_credits(snapshot)
        # Send target identities only to peers already seen in the same account window.
        eligible: set[str] = set()
        if snapshot.device_claims:
            latest: dict[str, CodexDeviceUsageSnapshot] = {}
            for peer in self.store.load():
                latest.setdefault(peer.device_id, peer)
            eligible = {
                peer.device_id for peer in latest.values()
                if peer.account_key == snapshot.account_key
                and abs(peer.window_resets_at - snapshot.window_resets_at) <= 10
            }
        for peer_id in peer_ids:
            request_id = uuid.uuid4().hex
            self._pending[request_id] = _PendingRequest(
                peer_id=peer_id,
                deadline=monotonic() + 120,
            )
            if not self.service.send_codex_usage_sync(
                target_device_id=peer_id,
                request_id=request_id,
                snapshot=(
                    snapshot if not snapshot.device_claims or peer_id in eligible
                    else replace(snapshot, device_claims=())
                ),
            ):
                self._pending.pop(request_id, None)

    def _respond_with_report(
        self,
        report: CodexUsageReport,
        received: ReceivedCodexUsageSync,
    ) -> None:
        incoming = received.snapshot
        try:
            local = CodexDeviceUsageSnapshot.from_report(
                report,
                device_id=self.service.device_id,
                device_label=self._device_label(),
            )
        except (OSError, ValueError) as error:
            self.status_changed.emit(f"Codex 用量同步失败：{error}")
            return
        if local.account_key != incoming.account_key or abs(local.window_resets_at - incoming.window_resets_at) > 10:
            local = replace(local, device_claims=())
        self._record_credits(local)
        self._trusted_peer_ids.add(incoming.device_id)
        if not self._periodic_timer.isActive():
            self._periodic_timer.start()
        if self.service.send_codex_usage_sync(
            target_device_id=incoming.device_id,
            request_id=received.request_id,
            snapshot=local,
            response=True,
        ):
            self.status_changed.emit(f"已与 {incoming.device_label} 互换 Codex 用量")


__all__ = ["CodexUsageSyncCoordinator"]
