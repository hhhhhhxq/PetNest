"""应用装配与平台安全降级的回归测试。"""

from __future__ import annotations

import json
import hashlib
import os
import socket
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Event, Thread, current_thread
from time import monotonic
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox
from PySide6.QtCore import QObject, QPoint, QRect, QThread, Qt, Signal

from petnest.app import PetNest, _codex_thread_url, effect_directories_for, resource_directory_for_cache
from petnest.core.animation_action_synchronizer import AnimationActionSyncError
from petnest.core.app_update import AppUpdateCheckResult
from petnest.core.cursor_style_catalog import CursorStyleCatalog
from petnest.core.codex_link import CodexHookManager, CodexLinkSnapshot
from petnest.core.codex_discovery import (
    CodexAvailabilityState,
    CodexLinkAvailability,
)
from petnest.core.codex_plugin import CodexPluginStatus
from petnest.core.codex_session_log import CodexLogSourceStatus, CodexSessionLogWatcher
from petnest.core.codex_thread_index import ThreadIdClassification
from petnest.core.remote_resource_cache import RemoteResourceCache
from petnest.core.remote_resource_manifest import ResourceManifest
from petnest.core.remote_resource_update import RemoteResourceApplyResult, RemoteResourceCheckResult
from petnest.core.quick_notebook_store import ReminderItem
from petnest.core.settings_manager import SettingsManager
from petnest.core.windows_lan_firewall import LanFirewallStatus
from petnest.models.event import EventName, PetEvent
from petnest.models.lan_interaction import ChatMessageKind, DangerAlert, InteractionKind, LanPeer
from petnest.models.pet_package import InteractionItemDefinition
from petnest.models.settings import Settings
from petnest.platforms.base import StartupRegistrationResult
from petnest.platforms.unsupported import UnsupportedPlatformAdapter
from petnest.ui.settings_dialog import SettingsDialog
from tools.create_sample_pet import create_sample_pet


class _IdleAdapter:
    def __init__(self, idle_seconds: float = 0) -> None:
        self.idle_seconds = idle_seconds

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def get_idle_seconds(self) -> float:
        return self.idle_seconds


class _StartupAdapter(_IdleAdapter):
    startup_supported = True

    def __init__(self, result: StartupRegistrationResult) -> None:
        super().__init__()
        self.result = result
        self.startup_calls: list[bool] = []
        self.startup_threads: list[Thread] = []

    def register_startup(self, enabled: bool) -> StartupRegistrationResult:
        self.startup_calls.append(enabled)
        self.startup_threads.append(current_thread())
        return self.result


class _CodexLogWatcher:
    def __init__(self) -> None:
        self.started = 0
        self.stopped = 0
        self.events: list[PetEvent] = []
        self.status = CodexLogSourceStatus("stopped", "未启动")
        self.configured_home: Path | None = None
        self.root = Path("C:/unused-codex-home/sessions")
        self.global_state_path = self.root.parent / ".codex-global-state.json"
        self.child_ids: set[str] = set()

    @property
    def is_running(self) -> bool:
        return self.started > self.stopped

    def start(self) -> None:
        self.started += 1
        self.status = CodexLogSourceStatus("waiting", "等待新的 Codex 任务")

    def reconfigure(self, codex_home: Path) -> None:
        home = codex_home.expanduser().resolve()
        self.configured_home = home
        self.root = home / "sessions"
        self.global_state_path = home / ".codex-global-state.json"

    def stop(self) -> None:
        self.stopped += 1
        self.status = CodexLogSourceStatus("stopped", "未启动")

    def poll(self) -> tuple[PetEvent, ...]:
        events, self.events = tuple(self.events), []
        if events:
            self.status = CodexLogSourceStatus("active", "已联动 · 本地日志回退")
        return events

    def classify_thread_ids(self, candidate_ids: set[str]) -> ThreadIdClassification:
        children = candidate_ids & self.child_ids
        return ThreadIdClassification(
            top_level_ids=frozenset(candidate_ids - children),
            child_ids=frozenset(children),
            unknown_ids=frozenset(),
        )


class _CodexPluginManager:
    def __init__(self, status: CodexPluginStatus | None = None) -> None:
        self.status = status or CodexPluginStatus.missing()
        self.codex_home: Path | None = None
        self.inspected = 0
        self.configured = 0
        self.removed = 0

    def inspect(self) -> CodexPluginStatus:
        self.inspected += 1
        return self.status

    def install_or_repair(self) -> CodexPluginStatus:
        self.configured += 1
        self.status = CodexPluginStatus.pending()
        return self.status

    def remove(self) -> CodexPluginStatus:
        self.removed += 1
        self.status = CodexPluginStatus.missing()
        return self.status

    def has_install_receipt(self) -> bool:
        return self.status.installed

    def set_codex_home(self, codex_home: Path) -> None:
        self.codex_home = codex_home.expanduser().resolve()


class _CodexDiscoveryService:
    def __init__(self, *results: CodexLinkAvailability) -> None:
        self.results = list(results)
        self.calls: list[Path | None] = []

    def discover(self, manual_home: Path | None) -> CodexLinkAvailability:
        self.calls.append(manual_home)
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]


class _KeyboardActivityMonitor:
    def __init__(self, *, supported: bool = True, start_ok: bool = True) -> None:
        self.supported = supported
        self.start_ok = start_ok
        self.started = 0
        self.stopped = 0
        self.callback = None
        self.status_message = "已关闭" if supported else "当前版本仅支持 Windows"

    def start(self, callback) -> bool:
        self.started += 1
        self.callback = callback
        self.status_message = "监听正常" if self.start_ok else "监听不可用"
        return self.start_ok

    def stop(self) -> None:
        self.stopped += 1
        self.callback = None
        self.status_message = "已关闭" if self.supported else "当前版本仅支持 Windows"


class _LanFirewallAdvisor(QObject):
    status_changed = Signal(object)
    repair_finished = Signal(bool, str)

    def __init__(self) -> None:
        super().__init__()
        self.status = LanFirewallStatus()
        self.started: list[bool] = []
        self.enabled: list[bool] = []
        self.repairs = 0
        self.checks = 0
        self.stopped = 0
        self.accept_repairs = True

    def start(self, *, enabled: bool) -> None:
        self.started.append(enabled)

    def set_enabled(self, enabled: bool) -> None:
        self.enabled.append(enabled)

    def request_check(self) -> None:
        self.checks += 1

    def request_repair(self) -> bool:
        if not self.accept_repairs:
            return False
        self.repairs += 1
        return True

    def stop(self) -> None:
        self.stopped += 1


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _send_codex_hook(port: int, token: str, event_name: str, *, session: str = "s", turn: str = "t") -> None:
    message = {
        "event": "codex.hook",
        "source": "codex-hook",
        "token": token,
        "payload": {"hook_event_name": event_name, "session_id": session, "turn_id": turn},
    }
    with socket.create_connection(("127.0.0.1", port), timeout=1) as client:
        client.sendall(json.dumps(message).encode() + b"\n")


def _keyboard_test_application(
    tmp_path: Path,
    monitor: _KeyboardActivityMonitor,
    *,
    keyboard_enabled: bool,
    codex_enabled: bool = False,
    platform_adapter: object | None = None,
) -> PetNest:
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(
        Settings(
            keyboard_working_enabled=keyboard_enabled,
            codex_link_enabled=codex_enabled,
            work_countdown_enabled=False,
            system_idle_enabled=True,
            system_bored_seconds=1,
            system_sleep_seconds=2,
        )
    )
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    return PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        platform_adapter=platform_adapter,
        keyboard_activity_monitor=monitor,
        codex_discovery=(
            _CodexDiscoveryService(
                CodexLinkAvailability(
                    CodexAvailabilityState.NOT_DETECTED,
                    "未检测到 Codex",
                    False,
                )
            )
            if codex_enabled
            else None
        ),
        enable_tray=False,
    )


def _codex_log_event(event_name: str) -> PetEvent:
    return PetEvent(
        "codex.hook",
        source="codex-log",
        payload={
            "hook_event_name": event_name,
            "session_id": "session-keyboard",
            "turn_id": "turn-keyboard",
        },
    )


def test_app_wires_peer_registry_alert_action_and_overlay(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    manager = SettingsManager(tmp_path / "config" / "settings.json")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    assert application.peer_registry.path == manager.path.parent / "known-lan-peers.json"
    assert application.lan_pool_roster.path == manager.path.parent / "lan-alert-pool-roster.json"
    assert application.lan_pool_sync.roster is application.lan_pool_roster
    assert application.danger_alert_action.text() == "⚠  发送危险预警"
    assert application.danger_alert_overlay is not None
    application.shutdown()


def test_application_toggles_notebook_and_saves_on_shutdown(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    manager = SettingsManager(tmp_path / "settings.json")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.window.show()
    application.apply_settings(
        replace(application.settings, quick_notebook_enabled=True)
    )

    application._toggle_quick_notebook()
    assert application.quick_notebook_window.isVisible()
    assert application.window.interaction_toolbox.notebook_launcher.isChecked()
    application.quick_notebook_window.note_editor.setPlainText("退出前保存")
    application._toggle_quick_notebook()
    assert not application.quick_notebook_window.isVisible()
    assert not application.window.interaction_toolbox.notebook_launcher.isChecked()

    application.shutdown()

    assert (tmp_path / "quick-notebook.json").exists()


def test_due_notebook_reminder_shows_once_and_records_trigger(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.apply_settings(replace(application.settings, quick_notebook_enabled=True))
    page = application.quick_notebook_store.create_page("reminder")
    reminder = ReminderItem(
        "r1",
        "把方案发给小林",
        due_at=(datetime.now().astimezone() - timedelta(minutes=1)).isoformat(),
    )
    application.quick_notebook_store.update_page(replace(page, reminders=[reminder]))
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(
        application.quick_notebook_reminder,
        "show_reminder",
        lambda reminder_id, text, _anchor: shown.append((reminder_id, text)),
    )
    application.window.show()

    application._poll_quick_notebook_reminders()
    application._poll_quick_notebook_reminders()

    assert shown == [("r1", "把方案发给小林")]
    located = application._find_quick_notebook_reminder("r1")
    assert located is not None
    assert located[2].last_triggered_at is not None
    application.shutdown()


def test_unresolved_due_notebook_reminder_is_replayed_once_in_a_new_session(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.apply_settings(replace(application.settings, quick_notebook_enabled=True))
    page = application.quick_notebook_store.create_page("reminder")
    due_at = (datetime.now().astimezone() - timedelta(minutes=1)).isoformat()
    reminder = ReminderItem(
        "unresolved",
        "仍未处理的提醒",
        due_at=due_at,
        last_triggered_at=due_at,
    )
    application.quick_notebook_store.update_page(replace(page, reminders=[reminder]))
    shown: list[str] = []
    monkeypatch.setattr(
        application.quick_notebook_reminder,
        "show_reminder",
        lambda reminder_id, _text, _anchor: shown.append(reminder_id),
    )
    application.window.show()

    application._poll_quick_notebook_reminders()
    application._poll_quick_notebook_reminders()

    assert shown == ["unresolved"]
    application.shutdown()


def test_visible_notebook_reminder_is_not_overwritten_by_next_due_item(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.window.show()
    application.apply_settings(replace(application.settings, quick_notebook_enabled=True))
    page = application.quick_notebook_store.create_page("reminder")
    due_at = (datetime.now().astimezone() - timedelta(minutes=1)).isoformat()
    reminders = [
        ReminderItem("first", "第一条提醒", due_at=due_at),
        ReminderItem("second", "第二条提醒", due_at=due_at),
    ]
    application.quick_notebook_store.update_page(replace(page, reminders=reminders))

    application._poll_quick_notebook_reminders()
    assert application.quick_notebook_reminder.message_label.text() == "第一条提醒"
    application._poll_quick_notebook_reminders()
    assert application.quick_notebook_reminder.message_label.text() == "第一条提醒"

    application.quick_notebook_reminder.complete_button.click()
    application._poll_quick_notebook_reminders()
    assert application.quick_notebook_reminder.message_label.text() == "第二条提醒"
    application.shutdown()


@pytest.mark.parametrize("due_at", ["not-a-date", "2026-09-01T10:00:00"])
def test_invalid_notebook_reminder_is_disabled_instead_of_retried_forever(
    qtbot: pytest.QtBot, tmp_path: Path, due_at: str
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.apply_settings(replace(application.settings, quick_notebook_enabled=True))
    page = application.quick_notebook_store.create_page("reminder")
    reminder = ReminderItem("broken", "错误时间", due_at=due_at)
    application.quick_notebook_store.update_page(replace(page, reminders=[reminder]))

    application._poll_quick_notebook_reminders()

    located = application._find_quick_notebook_reminder("broken")
    assert located is not None
    assert located[2].enabled is False
    application.shutdown()


def test_escape_closing_notebook_clears_hover_launcher_state(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.window.show()
    application.apply_settings(replace(application.settings, quick_notebook_enabled=True))
    application._toggle_quick_notebook()

    qtbot.keyClick(application.quick_notebook_window, Qt.Key.Key_Escape)

    assert not application.window.interaction_toolbox.notebook_launcher.isChecked()
    application.shutdown()


def test_notebook_blank_reminder_never_notifies(qtbot, tmp_path, monkeypatch) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.window.show()
    application.apply_settings(replace(application.settings, quick_notebook_enabled=True))
    page = application.quick_notebook_store.create_page("reminder")
    item = ReminderItem("blank", "  ", enabled=True, due_at=(datetime.now().astimezone() - timedelta(minutes=1)).isoformat())
    application.quick_notebook_store.update_page(replace(page, reminders=[item]))
    shown = []
    monkeypatch.setattr(application.quick_notebook_reminder, "show_reminder", lambda *args: shown.append(args))
    application._poll_quick_notebook_reminders()
    assert shown == []
    assert application._find_quick_notebook_reminder("blank")[2].last_triggered_at is None
    application.shutdown()


def test_notebook_completion_updates_open_editor_without_losing_pending_text(qtbot, tmp_path) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    page = application.quick_notebook_store.create_page("reminder")
    item = ReminderItem("pending", "原始内容", due_at=(datetime.now().astimezone() - timedelta(minutes=1)).isoformat())
    application.quick_notebook_store.update_page(replace(page, reminders=[item]))
    editor = application.quick_notebook_window
    editor.show_page(page.id)
    row = editor.reminder_editor._rows[0]
    row.text.setText("尚未自动保存的编辑")
    application._complete_quick_notebook_reminder("pending")
    assert row.completed
    assert not row.enabled.isChecked()
    assert row.text.text() == "尚未自动保存的编辑"
    editor.flush_current_page()
    saved = application._find_quick_notebook_reminder("pending")[2]
    assert saved.completed and not saved.enabled
    assert saved.text == "尚未自动保存的编辑"
    application.shutdown()


def test_notebook_launcher_does_not_hide_failed_save(qtbot, tmp_path, monkeypatch) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.apply_settings(replace(application.settings, quick_notebook_enabled=True))
    application._toggle_quick_notebook()
    application.quick_notebook_window.note_editor.setPlainText("写盘失败时保留")
    with monkeypatch.context() as patch:
        def fail_save():
            raise OSError("simulated disk full")
        patch.setattr(application.quick_notebook_store, "save", fail_save)
        application._toggle_quick_notebook()
        assert application.quick_notebook_window.isVisible()
        assert application.quick_notebook_window.save_hint.text() == "保存失败"
    application.shutdown()


def test_start_syncs_tray_visibility_label_after_showing_pet(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(work_countdown_enabled=False))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=True,
    )
    qtbot.addWidget(application.window)
    monkeypatch.setattr(application, "_schedule_resource_check", lambda force=False: None)
    assert application.tray is not None
    assert application.tray.toggle_visibility_action.text() == "显示"

    application.start()

    assert application.window.isVisible()
    assert application.tray.toggle_visibility_action.text() == "隐藏"
    application.shutdown()


def test_app_shows_and_remembers_dismissed_public_firewall_notice(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    manager = SettingsManager(tmp_path / "settings.json")
    advisor = _LanFirewallAdvisor()
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        lan_firewall_advisor=advisor,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.window.show()
    warning = LanFirewallStatus(
        applicable=True,
        public_network_active=True,
        public_network_key="network-a",
        firewall_enabled=True,
        udp_allowed=False,
        tcp_allowed=True,
        can_repair=True,
    )

    advisor.status_changed.emit(warning)
    assert application.window.lan_firewall_notice.isVisible()

    application.window.lan_firewall_notice.close_button.click()
    assert manager.load().lan_firewall_dismissed_public_networks == ("network-a",)
    advisor.status_changed.emit(warning)
    assert not application.window.lan_firewall_notice.isVisible()

    advisor.status_changed.emit(replace(warning, public_network_key="network-b"))
    assert application.window.lan_firewall_notice.isVisible()
    application.shutdown()
    assert advisor.stopped == 1


def test_firewall_notice_stays_hidden_while_interaction_dialog_is_open(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    advisor = _LanFirewallAdvisor()
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        lan_firewall_advisor=advisor,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.window.show()
    warning = LanFirewallStatus(
        applicable=True,
        public_network_active=True,
        public_network_key="network-a",
        firewall_enabled=True,
        udp_allowed=False,
        tcp_allowed=True,
        can_repair=True,
    )
    states_while_open: list[bool] = []

    def exec_dialog(_dialog: object) -> int:
        advisor.status_changed.emit(warning)
        states_while_open.append(application.window.lan_firewall_notice.isVisible())
        return 0

    monkeypatch.setattr("petnest.app.LanInteractionDialog.exec", exec_dialog)
    advisor.status_changed.emit(warning)
    application.window.lan_firewall_notice._activate()

    assert states_while_open == [False]
    assert application.window.lan_firewall_notice.isVisible()
    application.shutdown()


def test_disabling_lan_during_firewall_repair_allows_a_later_retry(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    advisor = _LanFirewallAdvisor()
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        lan_firewall_advisor=advisor,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application._lan_firewall_repairing = True

    application.apply_settings(replace(application.settings, lan_interaction_enabled=False))

    assert application._lan_firewall_repairing is False
    assert advisor.enabled == [False]
    application.shutdown()


def test_app_does_not_enter_repairing_when_coordinator_rejects_request(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    advisor = _LanFirewallAdvisor()
    advisor.accept_repairs = False
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        lan_firewall_advisor=advisor,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    advisor.status_changed.emit(
        LanFirewallStatus(
            applicable=True,
            public_network_active=True,
            firewall_enabled=True,
            udp_allowed=False,
            tcp_allowed=True,
            can_repair=True,
        )
    )

    application._request_lan_firewall_repair()

    assert application._lan_firewall_repairing is False
    assert advisor.repairs == 0
    application.shutdown()


def test_opening_interaction_dialog_requests_fresh_firewall_check(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    advisor = _LanFirewallAdvisor()
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        lan_firewall_advisor=advisor,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    monkeypatch.setattr("petnest.app.LanInteractionDialog.exec", lambda _dialog: 0)

    application.show_lan_interaction_dialog()

    assert advisor.checks == 1
    application.shutdown()


def test_app_repairs_then_refreshes_lan_only_after_verified_status(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    advisor = _LanFirewallAdvisor()
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        lan_firewall_advisor=advisor,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    refreshed: list[bool] = []
    monkeypatch.setattr(application.lan_service, "refresh_connections", lambda: refreshed.append(True))
    application.settings = replace(
        application.settings,
        lan_firewall_dismissed_public_networks=("network-a",),
    )
    warning = LanFirewallStatus(
        applicable=True,
        public_network_active=True,
        public_network_key="network-a",
        firewall_enabled=True,
        udp_allowed=False,
        tcp_allowed=True,
        can_repair=True,
    )
    fixed = replace(warning, udp_allowed=True, tcp_allowed=True)
    advisor.status_changed.emit(warning)

    application._request_lan_firewall_repair()
    assert advisor.repairs == 1
    advisor.repair_finished.emit(False, "已取消")
    assert refreshed == []

    application._request_lan_firewall_repair()
    advisor.status_changed.emit(fixed)
    advisor.repair_finished.emit(True, "已更新")
    assert refreshed == [True]
    assert application.settings.lan_firewall_dismissed_public_networks == ()
    assert not application.window.lan_firewall_notice.isVisible()
    application.shutdown()


def test_app_shows_received_alert_on_pet_screen(qtbot: pytest.QtBot, tmp_path: Path, monkeypatch) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    shown = []
    monkeypatch.setattr(application.danger_alert_overlay, "show_alert", lambda *args: shown.append(args))
    monkeypatch.setattr(application, "_pet_screen_geometry", lambda: QRect(10, 20, 800, 600))

    application._handle_danger_alert(
        DangerAlert(
            "alert-1",
            "peer",
            "小林",
            application.settings.device_id,
            1_800_000_000,
            "请立即撤离",
        )
    )

    assert shown == [("alert-1", "小林", QRect(10, 20, 800, 600), "请立即撤离")]
    application.shutdown()


def test_app_confirms_context_alert_and_persists_membership(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch,
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    manager = SettingsManager(tmp_path / "settings.json")
    application = PetNest(pets_root=tmp_path / "pets", settings_manager=manager, enable_tray=False)
    qtbot.addWidget(application.window)
    application._set_lan_alert_group_joined(True)
    application.lan_service._peers["peer"] = LanPeer(
        "peer",
        "小林",
        ip_address="127.0.0.1",
        port=19000,
        alert_group_supported=True,
        alert_group_joined=True,
    )
    sent = []
    monkeypatch.setattr(
        application.lan_service,
        "send_danger_alert",
        lambda message="": sent.append(message) or True,
    )
    monkeypatch.setattr(
        "petnest.app.DangerAlertConfirmDialog.exec",
        lambda _dialog: QDialog.DialogCode.Accepted,
    )
    monkeypatch.setattr(
        "petnest.app.DangerAlertConfirmDialog.alert_message",
        lambda _dialog: "请立即撤离",
    )

    application._confirm_danger_alert()

    assert sent == ["请立即撤离"]
    assert manager.load().lan_alert_group_joined is True
    assert application.lan_service.alert_group_joined is True
    application.shutdown()


def test_effect_directories_include_custom_pets_and_installation_resources(tmp_path: Path) -> None:
    pets_root = tmp_path / "custom" / "pets"
    resource_root = tmp_path / "cache" / "resources"
    bundled_root = tmp_path / "bundle"
    application_root = tmp_path / "installed"

    roots = effect_directories_for(
        pets_root=pets_root,
        resource_directory=resource_root,
        bundled_root=bundled_root,
        application_root=application_root,
    )

    assert roots == (
        (pets_root.parent / "effects").resolve(),
        (resource_root / "effects").resolve(),
        (application_root / "effects").resolve(),
        (bundled_root / "effects").resolve(),
    )


def test_settings_and_cursor_entries_reuse_one_settings_center(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.show_settings_dialog()
    first = application._settings_center_dialog
    assert first is not None

    application.show_cursor_style_dialog()

    assert application._settings_center_dialog is first
    assert first.section_list.currentRow() == 1
    first.reject()
    assert application._settings_center_dialog is None
    application.shutdown()


def test_macos_settings_center_is_modeless_and_not_owned_by_pet_panel(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    monkeypatch.setattr("petnest.app.sys.platform", "darwin")

    application.show_settings_dialog()

    dialog = application._settings_center_dialog
    assert dialog is not None
    assert dialog.parentWidget() is None
    assert dialog.windowModality() is Qt.WindowModality.NonModal
    assert dialog.isVisible()
    dialog.reject()
    assert application._settings_center_dialog is None
    application.shutdown()


def test_settings_center_suppresses_always_on_top_codex_bubble(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.settings = replace(
        application.settings,
        codex_link_enabled=True,
        codex_link_show_attention_bubbles=True,
    )
    waiting = CodexLinkSnapshot("waiting", 1, 0, "Codex 正在等待你处理")
    application._handle_codex_snapshot(waiting)
    assert application.window.codex_status_bubble.isVisible()
    monkeypatch.setattr("petnest.app.sys.platform", "darwin")

    application.show_settings_dialog()
    dialog = application._settings_center_dialog
    assert dialog is not None
    assert not application.window.codex_status_bubble.isVisible()

    application._handle_codex_snapshot(waiting)

    assert not application.window.codex_status_bubble.isVisible()
    dialog.reject()
    application.shutdown()


def test_codex_usage_reopening_reuses_existing_window(qtbot, tmp_path, monkeypatch) -> None:
    from PySide6.QtWidgets import QDialog

    created = []
    class UsageDialog(QDialog):
        def __init__(self, _history_path, parent=None, **_kwargs):
            super().__init__(parent)
            created.append(self)

    monkeypatch.setattr("petnest.app.CodexUsageDialog", UsageDialog)
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    try:
        application.show_codex_usage_dialog()
        first = application._codex_usage_dialog
        first.close()
        application.show_codex_usage_dialog()
        assert application._codex_usage_dialog is first
        assert len(created) == 1
    finally:
        for dialog in created:
            dialog.close()
        application.shutdown()


def test_tibo_tray_opens_one_reusable_window_without_codex(qtbot, tmp_path, monkeypatch) -> None:
    created = []

    class UpdatesDialog(QDialog):
        def __init__(self, cache_path, parent):
            super().__init__(parent, Qt.WindowType.Window)
            created.append(cache_path)

    monkeypatch.setattr("petnest.app.TiboUpdatesDialog", UpdatesDialog)
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=True,
    )
    qtbot.addWidget(application.window)
    try:
        assert not created
        assert application.tray is not None
        action = application.tray.tibo_updates_action
        assert action.isVisible()
        action.trigger()
        dialog = application._tibo_updates_dialog
        assert dialog is not None and dialog.isVisible()
        assert dialog.parentWidget() is application.window
        dialog.showMinimized()
        action.trigger()
        assert not dialog.isMinimized()
        dialog.close()
        action.trigger()
        assert application._tibo_updates_dialog is dialog and dialog.isVisible()
        assert created == [tmp_path / "tibo-updates.json"]
        assert application._codex_usage_dialog is None
        assert not application.settings.codex_usage_unlocked
    finally:
        application.shutdown()
    assert not dialog.isVisible()


def test_unlocking_codex_usage_persists_and_shows_tray_action(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=True,
    )
    qtbot.addWidget(application.window)
    assert application.tray is not None
    assert not application.tray.codex_usage_action.isVisible()

    application._unlock_codex_usage()

    assert application.settings.codex_usage_unlocked is True
    assert settings_manager.load().codex_usage_unlocked is True
    assert application.tray.codex_usage_action.isVisible()
    application.shutdown()


def test_version_click_unlock_survives_applying_the_open_settings_dialog(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=True,
    )
    qtbot.addWidget(application.window)
    application._show_settings_center("app_update")
    dialog = application._settings_center_dialog
    assert dialog is not None

    for _ in range(7):
        qtbot.mouseClick(dialog.current_version_label, Qt.MouseButton.LeftButton)
    dialog.button_box.button(QDialogButtonBox.StandardButton.Ok).click()

    assert application.settings.codex_usage_unlocked is True
    assert settings_manager.load().codex_usage_unlocked is True
    assert application.tray is not None
    assert application.tray.codex_usage_action.isVisible()
    application.shutdown()


def test_codex_usage_unlock_is_restored_when_application_restarts(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(codex_usage_unlocked=True))

    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=True,
    )
    qtbot.addWidget(application.window)

    assert application.tray is not None
    assert application.tray.codex_usage_action.isVisible()
    application.shutdown()


def test_countdown_click_opens_work_countdown_settings(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.window.countdown_clicked.emit()

    dialog = application._settings_center_dialog
    assert dialog is not None
    assert dialog.section_list.currentRow() == 4
    dialog.reject()
    application.shutdown()


def test_work_finish_choice_persists_and_reminder_closes_on_shutdown(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(daily_work_end_times={str(day): "18:00" for day in range(7)}))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    qtbot.addWidget(application.work_finish_reminder.animation_window)
    qtbot.addWidget(application.work_finish_reminder.control_window)
    application._configure_work_countdown()

    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 17, 59, 59))
    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 18, 0))
    assert application.work_finish_reminder.control_window.isVisible()

    application.work_finish_reminder.control_window.continue_button.click()

    assert application.settings.work_finish_state is not None
    assert application.settings.work_finish_state["status"] == "overtime"
    assert not application.work_finish_reminder.control_window.isVisible()
    assert settings_manager.load().work_finish_state == application.settings.work_finish_state

    application.shutdown()
    assert not application.work_finish_reminder.animation_window.isVisible()
    assert not application.work_finish_reminder.control_window.isVisible()


def test_work_finish_prompt_temporarily_hides_and_restores_visible_pet(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(daily_work_end_times={str(day): "18:00" for day in range(7)}))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    qtbot.addWidget(application.work_finish_reminder.animation_window)
    qtbot.addWidget(application.work_finish_reminder.control_window)
    application._configure_work_countdown()
    application.window.show()

    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 17, 59, 59))
    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 18, 0))
    assert not application.window.isVisible()

    application.work_finish_reminder.control_window.continue_button.click()

    assert application.window.isVisible()
    application.shutdown()


def test_work_finish_prompt_does_not_restore_pet_hidden_before_prompt(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(daily_work_end_times={str(day): "18:00" for day in range(7)}))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    qtbot.addWidget(application.work_finish_reminder.animation_window)
    qtbot.addWidget(application.work_finish_reminder.control_window)
    application._configure_work_countdown()
    application.window.hide()

    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 17, 59, 59))
    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 18, 0))
    application.work_finish_reminder.control_window.finish_button.click()

    assert not application.window.isVisible()
    application.shutdown()


def test_work_finish_timeout_keeps_countdown_running_and_restores_pet(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(daily_work_end_times={str(day): "18:00" for day in range(7)}))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    qtbot.addWidget(application.work_finish_reminder.animation_window)
    qtbot.addWidget(application.work_finish_reminder.control_window)
    application._configure_work_countdown()
    application.window.show()

    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 17, 59, 59))
    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 18, 0))
    assert not application.window.isVisible()
    assert application.work_countdown.timer.isActive()

    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 18, 30))

    assert application.window.isVisible()
    assert application.work_countdown.work_finish_state is not None
    assert application.work_countdown.work_finish_state.status == "finished"
    application.shutdown()


def test_tray_show_during_prompt_takes_over_restore(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(daily_work_end_times={str(day): "18:00" for day in range(7)}))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=True,
    )
    qtbot.addWidget(application.window)
    qtbot.addWidget(application.work_finish_reminder.animation_window)
    qtbot.addWidget(application.work_finish_reminder.control_window)
    application._configure_work_countdown()
    application.window.show()

    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 17, 59, 59))
    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 18, 0))
    assert application.tray is not None
    assert application.tray.toggle_visibility_action.text() == "显示"
    application.tray.toggle_visibility_action.trigger()
    assert application.window.isVisible()

    application.work_finish_reminder.control_window.continue_button.click()

    assert application.window.isVisible()
    assert application.tray.toggle_visibility_action.text() == "隐藏"
    application.shutdown()


def test_repeated_prompt_and_pet_switch_keep_pet_hidden_until_close(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    second_root = create_sample_pet(tmp_path / "pets" / "second_pet")
    second_config = json.loads((second_root / "pet.json").read_text(encoding="utf-8"))
    second_config["id"] = "second_pet"
    second_config["name"] = "Second Pet"
    (second_root / "pet.json").write_text(json.dumps(second_config), encoding="utf-8")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(
        Settings(
            current_pet_id="sample_pet",
            daily_work_end_times={str(day): "18:00" for day in range(7)},
        )
    )
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    qtbot.addWidget(application.work_finish_reminder.animation_window)
    qtbot.addWidget(application.work_finish_reminder.control_window)
    application._configure_work_countdown()
    application.window.show()

    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 17, 59, 59))
    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 18, 0))
    state = application.work_countdown.work_finish_state
    assert state is not None
    application._show_work_finish_prompt(state)
    assert application.switch_pet("second_pet")
    assert not application.window.isVisible()

    application.work_finish_reminder.control_window.finish_button.click()

    assert application.window.isVisible()
    assert application.package.identifier == "second_pet"
    application.shutdown()


def test_restore_failure_leaves_tray_show_action(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(daily_work_end_times={str(day): "18:00" for day in range(7)}))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=True,
    )
    qtbot.addWidget(application.window)
    qtbot.addWidget(application.work_finish_reminder.animation_window)
    qtbot.addWidget(application.work_finish_reminder.control_window)
    application._configure_work_countdown()
    application.window.show()
    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 17, 59, 59))
    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 18, 0))
    original = application._apply_pet_visibility

    def fail_only_when_showing(visible: bool, *, sync_countdown: bool = True) -> None:
        if visible:
            raise RuntimeError("simulated restore failure")
        original(visible, sync_countdown=sync_countdown)

    monkeypatch.setattr(application, "_apply_pet_visibility", fail_only_when_showing)

    application.work_finish_reminder.control_window.finish_button.click()

    assert application.tray is not None
    assert application.tray.toggle_visibility_action.text() == "显示"
    application.shutdown()


def test_prompt_show_failure_restores_pet_and_releases_lease(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(daily_work_end_times={str(day): "18:00" for day in range(7)}))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application._configure_work_countdown()
    application.window.show()
    monkeypatch.setattr(
        application.work_finish_reminder,
        "show_for",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("simulated show failure")),
    )

    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 17, 59, 59))
    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 18, 0))

    assert application.window.isVisible()
    assert not application._work_finish_visibility_lease.is_active
    application.shutdown()


def test_shutdown_cancels_lease_without_showing_pet(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(daily_work_end_times={str(day): "18:00" for day in range(7)}))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    qtbot.addWidget(application.work_finish_reminder.animation_window)
    qtbot.addWidget(application.work_finish_reminder.control_window)
    application._configure_work_countdown()
    application.window.show()
    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 17, 59, 59))
    application.work_countdown.refresh(__import__("datetime").datetime(2026, 8, 14, 18, 0))
    assert not application.window.isVisible()

    application.shutdown()

    assert not application.window.isVisible()
    assert not application._work_finish_visibility_lease.is_active


def test_empty_app_update_check_clears_stale_available_update(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application._pending_app_update = object()  # type: ignore[assignment]
    application._app_update_results.put(("check", AppUpdateCheckResult(True, False)))

    application._drain_app_update_results()

    assert application._pending_app_update is None
    application.shutdown()

    def register_startup(self, enabled: bool) -> bool:
        del enabled
        return False


def test_startup_update_delay_is_owned_and_stopped_with_application(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    monkeypatch.setattr(application, "_schedule_resource_check", lambda force=False: None)

    application.start()

    assert application.app_update_startup_timer.parent() is application.window
    assert application.app_update_startup_timer.isSingleShot()
    assert application.app_update_startup_timer.isActive()
    application.shutdown()
    assert not application.app_update_startup_timer.isActive()


class _FailingStopAdapter(_IdleAdapter):
    def stop(self) -> None:
        raise RuntimeError("simulated shutdown failure")


class _ExitOrderServer:
    def __init__(self, application: PetNest) -> None:
        self.application = application
        self.stopped_after_ui_hidden = False

    def stop(self) -> None:
        tray = self.application.tray
        self.stopped_after_ui_hidden = not self.application.window.isVisible() and (
            tray is None or not tray.isVisible()
        )


class _CursorController:
    def __init__(self, *, restore_result: bool = True) -> None:
        self.applied_paths: list[Path] = []
        self.applied_roles: list[tuple[str, Path]] = []
        self.restore_calls = 0
        self.restore_system_calls = 0
        self.restored_roles: list[str] = []
        self.restore_result = restore_result

    def apply(self, path: Path) -> bool:
        self.applied_paths.append(path)
        return True

    def apply_role(self, role: str, path: Path) -> bool:
        self.applied_roles.append((role, path))
        return True

    def restore_normal(self) -> bool:
        self.restore_calls += 1
        return self.restore_result

    def restore_role(self, role: str) -> bool:
        self.restored_roles.append(role)
        return self.restore_result

    def restore_system_defaults(self) -> bool:
        self.restore_system_calls += 1
        return self.restore_result


def _create_animation_frames(root: Path, action: str, count: int) -> None:
    directory = root / "animations" / action
    directory.mkdir(parents=True)
    for index in range(count):
        Image.new("RGBA", (16, 16), (index, 0, 0, 255)).save(directory / f"{index + 1:03d}.png")


def _create_reloadable_pet(root: Path) -> Path:
    root.mkdir(parents=True)
    (root / "pet.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "reloadable_pet",
                "name": "Reloadable Pet",
                "version": "1.0.0",
                "canvas": {"width": 16, "height": 16},
                "animations": {
                    "idle": {"path": "animations/idle", "fps": 8, "loop": True, "priority": 10},
                    "hover": {"path": "animations/hover", "fps": 8, "loop": True, "priority": 20},
                },
                "bindings": {"mouse.enter": "hover"},
                "fallbacks": {},
            }
        ),
        encoding="utf-8",
    )
    _create_animation_frames(root, "idle", 1)
    _create_animation_frames(root, "hover", 1)
    return root


def _write_cursor_style(root: Path, identifier: str, roles: tuple[str, ...]) -> None:
    style_root = root / identifier
    style_root.mkdir(parents=True)
    (style_root / "style.json").write_text(
        json.dumps(
            {
                "id": identifier,
                "name": identifier,
                "preview": "arrow.png",
                "arrow": "arrow.cur",
                "hotspot": [0, 0],
            }
        ),
        encoding="utf-8",
    )
    (style_root / "arrow.png").write_bytes(b"preview")
    for role in roles:
        (style_root / f"{role}.cur").write_bytes(role.encode())


def test_resource_directory_uses_verified_current_generation(tmp_path: Path) -> None:
    cache_root = tmp_path / "remote-resources"
    version_root = cache_root / "versions" / "2026.8.12-0123456789ab"
    resources = version_root / "resources"
    (resources / "cursors").mkdir(parents=True)
    manifest_payload = json.dumps(
        {"schema_version": 1, "catalog_version": "2026.8.12", "resources": []}
    ).encode("utf-8")
    (version_root / "manifest.json").write_bytes(manifest_payload)
    cache_root.joinpath("current.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "version_id": version_root.name,
                "catalog_version": "2026.8.12",
                "manifest_sha256": hashlib.sha256(manifest_payload).hexdigest(),
            }
        ),
        encoding="utf-8",
    )

    cache = RemoteResourceCache(cache_root, "https://resources.example")

    assert resource_directory_for_cache(cache) == cache_root / "versions" / version_root.name / "resources"


def test_resource_directory_rejects_linked_current_resource_tree(tmp_path: Path) -> None:
    cache_root = tmp_path / "remote-resources"
    version_root = cache_root / "versions" / "2026.8.12-0123456789ab"
    version_root.mkdir(parents=True)
    external = tmp_path / "external-resources"
    external.mkdir()
    try:
        os.symlink(external, version_root / "resources", target_is_directory=True)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"当前平台不允许创建目录符号链接: {error}")
    manifest_payload = json.dumps(
        {"schema_version": 1, "catalog_version": "2026.8.12", "resources": []}
    ).encode("utf-8")
    (version_root / "manifest.json").write_bytes(manifest_payload)
    cache_root.joinpath("current.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "version_id": version_root.name,
                "catalog_version": "2026.8.12",
                "manifest_sha256": hashlib.sha256(manifest_payload).hexdigest(),
            }
        ),
        encoding="utf-8",
    )

    assert resource_directory_for_cache(RemoteResourceCache(cache_root, "https://resources.example")) is None


def test_resource_directory_falls_back_when_current_generation_is_missing(tmp_path: Path) -> None:
    cache = RemoteResourceCache(tmp_path / "remote-resources", "https://resources.example")

    assert resource_directory_for_cache(cache) is None


def test_resource_directory_falls_back_when_current_manifest_is_missing(tmp_path: Path) -> None:
    cache_root = tmp_path / "remote-resources"
    version_root = cache_root / "versions" / "2026.8.12-0123456789ab"
    (version_root / "resources" / "cursors").mkdir(parents=True)
    cache_root.joinpath("current.json").write_text(
        json.dumps({"schema_version": 1, "version_id": version_root.name}), encoding="utf-8"
    )

    cache = RemoteResourceCache(cache_root, "https://resources.example")

    assert resource_directory_for_cache(cache) is None


def test_resource_directory_falls_back_when_current_file_hash_is_invalid(tmp_path: Path) -> None:
    cache_root = tmp_path / "remote-resources"
    version_root = cache_root / "versions" / "2026.8.12-0123456789ab"
    relative = "resources/countdown/cream.png"
    (version_root / relative).parent.mkdir(parents=True)
    (version_root / relative).write_bytes(b"corrupt")
    manifest_payload = json.dumps(
        {
            "schema_version": 1,
            "catalog_version": "2026.8.12",
            "resources": [
                {
                    "id": "cream",
                    "type": "countdown_background",
                    "version": "1.0.0",
                    "files": [
                        {
                            "path": relative,
                            "size": 7,
                            "sha256": hashlib.sha256(b"expected").hexdigest(),
                        }
                    ],
                    "metadata": {},
                }
            ],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    (version_root / "manifest.json").write_bytes(manifest_payload)
    cache_root.joinpath("current.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "catalog_version": "2026.8.12",
                "version_id": version_root.name,
                "manifest_sha256": hashlib.sha256(manifest_payload).hexdigest(),
            }
        ),
        encoding="utf-8",
    )

    cache = RemoteResourceCache(cache_root, "https://resources.example")

    assert resource_directory_for_cache(cache) is None


def test_resource_directory_materializes_bundled_fallbacks_for_old_current_views(tmp_path: Path) -> None:
    cache_root = tmp_path / "remote-resources"
    version_root = cache_root / "versions" / "2026.8.12-0123456789ab"
    relative = "resources/cursors/demo/arrow.cur"
    (version_root / relative).parent.mkdir(parents=True)
    cursor = b"cached cursor"
    (version_root / relative).write_bytes(cursor)
    manifest_payload = json.dumps(
        {
            "schema_version": 1,
            "catalog_version": "2026.8.12",
            "resources": [
                {
                    "id": "demo",
                    "type": "cursor_theme",
                    "version": "1.0.0",
                    "files": [
                        {"path": relative, "size": len(cursor), "sha256": hashlib.sha256(cursor).hexdigest()}
                    ],
                    "metadata": {},
                }
            ],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    (version_root / "manifest.json").write_bytes(manifest_payload)
    cache_root.joinpath("current.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "catalog_version": "2026.8.12",
                "version_id": version_root.name,
                "manifest_sha256": hashlib.sha256(manifest_payload).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    seed_root = tmp_path / "bundle"
    seed_skin = seed_root / "assets" / "countdown" / "night.png"
    seed_skin.parent.mkdir(parents=True)
    seed_skin.write_bytes(b"bundled night")

    cache = RemoteResourceCache(cache_root, "https://resources.example", seed_root=seed_root)
    directory = resource_directory_for_cache(cache)

    assert directory is not None
    assert (directory / "countdown" / "night.png").read_bytes() == b"bundled night"
    assert cache.current_root is not None and cache.current_root != version_root


def test_resource_directory_repairs_stale_unlisted_files_from_old_views(tmp_path: Path) -> None:
    cache_root = tmp_path / "remote-resources"
    version_root = cache_root / "versions" / "2026.8.12-0123456789ab"
    stale_relative = "resources/countdown/night.png"
    extra_relative = "resources/countdown/removed.png"
    (version_root / stale_relative).parent.mkdir(parents=True)
    (version_root / stale_relative).write_bytes(b"stale remote bytes")
    (version_root / extra_relative).write_bytes(b"removed extra")
    manifest_payload = json.dumps(
        {"schema_version": 1, "catalog_version": "2026.8.12", "resources": []}
    ).encode("utf-8")
    (version_root / "manifest.json").write_bytes(manifest_payload)
    cache_root.joinpath("current.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "version_id": version_root.name,
                "catalog_version": "2026.8.12",
                "manifest_sha256": hashlib.sha256(manifest_payload).hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    seed_root = tmp_path / "bundle"
    seed_file = seed_root / "assets" / "countdown" / "night.png"
    seed_file.parent.mkdir(parents=True)
    seed_file.write_bytes(b"bundled night")

    cache = RemoteResourceCache(cache_root, "https://resources.example", seed_root=seed_root)
    directory = resource_directory_for_cache(cache)

    assert directory is not None
    assert (directory / "countdown" / "night.png").read_bytes() == b"bundled night"
    assert not (directory / "countdown" / "removed.png").exists()


def test_resource_directory_uses_verified_legacy_cache(tmp_path: Path) -> None:
    relative = "resources/countdown/cream.png"
    content = b"legacy countdown"
    legacy_file = tmp_path / relative
    legacy_file.parent.mkdir(parents=True)
    legacy_file.write_bytes(content)
    manifest = {
        "schema_version": 1,
        "catalog_version": "2026.8.11",
        "resources": [
            {
                "id": "cream",
                "type": "countdown_background",
                "version": "1.0.0",
                "files": [{"path": relative, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}],
                "metadata": {},
            }
        ],
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    cache = RemoteResourceCache(tmp_path, "https://resources.example")

    assert resource_directory_for_cache(cache) == tmp_path / "resources"


def test_tray_omits_resource_update_and_cursor_style_actions(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=True,
    )
    assert application.tray is not None
    qtbot.addWidget(application.window)

    texts = [action.text() for action in application.tray.menu.actions()]
    assert all("鼠标样式" not in text and "资源更新" not in text for text in texts)
    assert not hasattr(application.tray, "cursor_styles_action")
    assert not hasattr(application.tray, "resource_update_action")
    application.shutdown()


def test_only_resource_sections_schedule_a_throttled_check(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    checks: list[bool] = []
    application._schedule_resource_check = lambda force=False: checks.append(force)  # type: ignore[method-assign]

    application._handle_resource_section_opened("display")
    application._handle_resource_section_opened("mouse_behavior")

    assert checks == [False]
    application.shutdown()


def test_contextual_resource_check_starts_download_when_update_is_found(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    applies: list[bool] = []
    application._schedule_resource_apply = lambda: applies.append(True)  # type: ignore[method-assign]

    application._handle_resource_check_result(
        RemoteResourceCheckResult(True, False, True, catalog_version="2026.8.13"),
    )

    assert applies == [True]
    application.shutdown()


def test_draining_a_check_result_releases_its_worker_before_scheduling_apply(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    worker_token = object()
    application._resource_worker = worker_token  # type: ignore[assignment]
    released_before_apply: list[bool] = []
    application._schedule_resource_apply = lambda: released_before_apply.append(  # type: ignore[method-assign]
        application._resource_worker is None
    )
    application._resource_results.put(
        (
            "check",
            worker_token,
            RemoteResourceCheckResult(True, False, True, catalog_version="2026.8.13"),
        )
    )

    application._drain_resource_results()

    assert released_before_apply == [True]
    application.shutdown()


def test_resource_stage_changes_keep_overall_progress_monotonic(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    resource = ResourceManifest.from_dict(
        {
            "schema_version": 1,
            "catalog_version": "2026.8.13",
            "resources": [
                {
                    "id": "spark",
                    "type": "interaction_effect",
                    "version": "1.0.0",
                    "files": [
                        {
                            "path": "resources/effects/spark/frame.png",
                            "size": 1,
                            "sha256": "0" * 64,
                        }
                    ],
                    "metadata": {"name": "星光"},
                }
            ],
        }
    ).resources[0]

    class _ProgressCoordinator:
        def apply(self, *, progress, on_resource_applied, on_resource_started):
            del on_resource_applied
            progress(65)
            on_resource_started(resource)
            progress(70)
            return RemoteResourceApplyResult(True, "2026.8.13")

    application.remote_resource_update = _ProgressCoordinator()  # type: ignore[assignment]

    application._resource_apply_worker()

    percentages: list[int] = []
    while not application._resource_results.empty():
        kind, _worker, payload = application._resource_results.get_nowait()
        if kind == "progress":
            percentages.append(payload[0])
    assert percentages == [65, 65, 70]
    application.shutdown()


def test_resource_section_applies_an_already_known_update_without_checking(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    checks: list[bool] = []
    applies: list[bool] = []
    application.remote_resource_update.state = replace(
        application.remote_resource_update.state,
        update_available=True,
    )
    application._schedule_resource_check = lambda force=False: checks.append(force)  # type: ignore[method-assign]
    application._schedule_resource_apply = lambda: applies.append(True)  # type: ignore[method-assign]

    application._handle_resource_section_opened("countdown")

    assert checks == []
    assert applies == [True]
    application.shutdown()


def test_resource_check_without_update_reports_resources_are_current(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application._schedule_resource_check = lambda force=False: None  # type: ignore[method-assign]
    application.show_cursor_style_dialog()
    dialog = application._settings_center_dialog
    assert dialog is not None

    application._handle_resource_check_result(
        RemoteResourceCheckResult(True, False, False, catalog_version="2026.8.25")
    )

    assert application._resource_status == "ready"
    assert dialog.resource_status_label.text() == "资源已是最新"
    application.shutdown()


def test_resource_progress_updates_the_open_settings_page_with_resource_context(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application._schedule_resource_check = lambda force=False: None  # type: ignore[method-assign]
    application.show_cursor_style_dialog()
    dialog = application._settings_center_dialog
    assert dialog is not None

    application._handle_resource_progress((43, "interaction_effect", "星光", False))

    assert dialog.resource_status_label.text() == "正在获取互动动效「星光」… 43%"
    application.shutdown()


def test_draining_a_fast_resource_update_yields_progress_before_ready(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application._schedule_resource_check = lambda force=False: None  # type: ignore[method-assign]
    application.show_cursor_style_dialog()
    dialog = application._settings_center_dialog
    assert dialog is not None
    worker_token = object()
    application._resource_worker = worker_token  # type: ignore[assignment]
    application._resource_results.put(
        ("progress", worker_token, (43, "cursor_theme", "奶霜猫爪", False))
    )
    application._resource_results.put(
        ("apply", worker_token, RemoteResourceApplyResult(True, "2026.8.25"))
    )

    application._drain_resource_results()

    assert application._resource_status == "downloading"
    assert dialog.resource_status_label.text() == "正在获取鼠标主题「奶霜猫爪」… 43%"

    application._drain_resource_results()

    assert application._resource_status == "ready"
    assert dialog.resource_status_label.text() == "资源已是最新"
    application.shutdown()


def test_resource_view_refresh_is_not_repeated_when_apply_arrives_next_poll(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    refreshes: list[bool] = []
    application._refresh_resource_directories = (  # type: ignore[method-assign]
        lambda verify_files=True: refreshes.append(verify_files)
    )
    worker_token = object()
    application._resource_worker = worker_token  # type: ignore[assignment]
    application._resource_results.put(("view", worker_token, None))

    application._drain_resource_results()
    application._resource_results.put(
        (
            "apply",
            worker_token,
            RemoteResourceApplyResult(
                True,
                "2026.8.25",
                updated_resource_ids=("cursor-set-6",),
            ),
        )
    )
    application._drain_resource_results()

    assert refreshes == [False]
    application.shutdown()


def test_reopening_settings_replays_an_active_resource_download(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    class _AliveWorker:
        @staticmethod
        def is_alive() -> bool:
            return True

    application._resource_worker = _AliveWorker()  # type: ignore[assignment]
    application._resource_status = "downloading"
    application._resource_progress = (43, "interaction_effect", "星光", False)
    application.show_cursor_style_dialog()
    first = application._settings_center_dialog
    assert first is not None
    first.reject()
    assert application._settings_center_dialog is None

    application.show_cursor_style_dialog()
    reopened = application._settings_center_dialog

    assert reopened is not None and reopened is not first
    assert reopened.resource_status_label.text() == "正在获取互动动效「星光」… 43%"
    application._resource_worker = None
    application.shutdown()


def test_start_does_not_check_resources_until_a_relevant_page_opens(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    checks: list[bool] = []
    application._schedule_resource_check = lambda force=False: checks.append(force)  # type: ignore[method-assign]

    application.start()

    assert checks == []
    assert not hasattr(application, "resource_update_timer")
    application.shutdown()


def test_startup_registration_result_distinguishes_approval_from_failure() -> None:
    approved = StartupRegistrationResult(True)
    pending = StartupRegistrationResult(True, requires_approval=True)
    failed = StartupRegistrationResult(False, message="not supported")

    assert approved.success is True
    assert pending.requires_approval is True
    assert failed.success is False


def test_unsupported_adapter_is_a_safe_noop(caplog: pytest.LogCaptureFixture) -> None:
    adapter = UnsupportedPlatformAdapter("test")

    adapter.start()
    adapter.start()

    assert adapter.get_idle_seconds() is None
    assert adapter.startup_supported is False
    assert adapter.register_startup(True).success is False
    assert adapter.register_startup(False).success is False
    assert sum("暂不支持" in record.message for record in caplog.records) == 1


def test_enabling_auto_start_registers_and_persists(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    manager = SettingsManager(tmp_path / "settings.json")
    adapter = _StartupAdapter(StartupRegistrationResult(True))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        platform_adapter=adapter,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.apply_settings(replace(application.settings, run_at_startup=True))

    assert adapter.startup_calls == [True]
    assert application.settings.run_at_startup is True
    assert manager.load().run_at_startup is True
    application.shutdown()


def test_failed_auto_start_change_reverts_only_that_field(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    manager = SettingsManager(tmp_path / "settings.json")
    adapter = _StartupAdapter(StartupRegistrationResult(False, message="access denied"))
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "petnest.app.QMessageBox.warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        platform_adapter=adapter,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.apply_settings(replace(application.settings, run_at_startup=True, scale=1.1))

    assert adapter.startup_calls == [True]
    assert application.settings.run_at_startup is False
    assert application.settings.scale == 1.1
    assert manager.load().run_at_startup is False
    assert manager.load().scale == 1.1
    assert warnings == [("无法修改自动启动", "access denied")]
    application.shutdown()


def test_macos_approval_result_is_saved_and_explained(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    manager = SettingsManager(tmp_path / "settings.json")
    adapter = _StartupAdapter(StartupRegistrationResult(True, requires_approval=True))
    notices: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "petnest.app.QMessageBox.information",
        lambda _parent, title, message: notices.append((title, message)),
    )
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        platform_adapter=adapter,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.apply_settings(replace(application.settings, run_at_startup=True))

    assert application.settings.run_at_startup is True
    assert manager.load().run_at_startup is True
    assert notices and "系统设置 → 通用 → 登录项" in notices[0][1]
    application.shutdown()


def test_enabled_auto_start_is_silently_repaired_after_start_returns(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(Settings(run_at_startup=True))
    adapter = _StartupAdapter(StartupRegistrationResult(False, message="temporary failure"))
    warnings: list[bool] = []
    monkeypatch.setattr("petnest.app.QMessageBox.warning", lambda *_args: warnings.append(True))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        platform_adapter=adapter,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    monkeypatch.setattr(application, "_schedule_resource_check", lambda force=False: None)

    application.start()

    assert adapter.startup_calls == []
    qtbot.waitUntil(lambda: adapter.startup_calls == [True])
    assert adapter.startup_calls == [True]
    assert adapter.startup_threads[0] is not current_thread()
    assert warnings == []
    application.shutdown()


def test_startup_repair_reconciles_a_concurrent_user_change(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BlockingStartupAdapter(_IdleAdapter):
        startup_supported = True

        def __init__(self) -> None:
            super().__init__()
            self.calls: list[bool] = []
            self.first_enable_started = Event()
            self.release_first_enable = Event()
            self.system_enabled = False

        def register_startup(self, enabled: bool) -> StartupRegistrationResult:
            self.calls.append(enabled)
            if enabled and len(self.calls) == 1:
                self.first_enable_started.set()
                self.release_first_enable.wait(timeout=2)
            self.system_enabled = enabled
            return StartupRegistrationResult(True)

    create_sample_pet(tmp_path / "pets" / "sample_pet")
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(Settings(run_at_startup=True))
    adapter = _BlockingStartupAdapter()
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        platform_adapter=adapter,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    monkeypatch.setattr(application, "_schedule_resource_check", lambda force=False: None)
    application.start()
    qtbot.waitUntil(adapter.first_enable_started.is_set)

    application.apply_settings(replace(application.settings, run_at_startup=False))
    adapter.release_first_enable.set()

    qtbot.waitUntil(lambda: adapter.calls == [True, False, False])
    assert application.settings.run_at_startup is False
    assert manager.load().run_at_startup is False
    assert adapter.system_enabled is False
    application.shutdown()


def test_unrelated_settings_change_does_not_touch_auto_start(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    adapter = _StartupAdapter(StartupRegistrationResult(True))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        platform_adapter=adapter,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.apply_settings(replace(application.settings, scale=1.1))

    assert adapter.startup_calls == []
    application.shutdown()


def test_application_shutdown_stops_server_and_persists_window_position(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    del app  # Qt 应用由 pytest-qt 生命周期管理。
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(work_countdown_enabled=False))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.window.move(123, 234)
    application.start()

    assert application.window.isVisible()
    application.shutdown()

    saved = settings_manager.load()
    assert (saved.window_x, saved.window_y) == (123, 234)
    assert application.external_server is None


def test_codex_link_alone_does_not_start_hook_server_or_edit_hooks(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    port = _free_loopback_port()
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(
        Settings(
            work_countdown_enabled=False,
            external_event_server_enabled=False,
            external_event_port=port,
            codex_link_enabled=True,
        )
    )
    hook_manager = CodexHookManager(
        tmp_path / "codex-home",
        settings_manager.path.parent,
        port=port,
        command_prefix=("PetNest.exe",),
    )
    hook_manager.hooks_path.parent.mkdir(parents=True)
    original_hooks = '{"hooks":{"Stop":[]},"keep":true}\n'
    hook_manager.hooks_path.write_text(original_hooks, encoding="utf-8")
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        codex_hook_manager=hook_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.start()

    assert application.external_server is None
    assert hook_manager.hooks_path.read_text(encoding="utf-8") == original_hooks
    assert not hook_manager.metadata_path.exists()
    application.shutdown()


def test_codex_hook_reaches_pet_and_ui_on_qt_main_thread(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    port = _free_loopback_port()
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(external_event_port=port, codex_link_enabled=True, work_countdown_enabled=False))
    hook_manager = CodexHookManager(
        tmp_path / "codex-home",
        settings_manager.path.parent,
        port=port,
        command_prefix=("PetNest.exe",),
    )
    hook_manager.install()
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        codex_hook_manager=hook_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    handled_on: list[QThread] = []
    application.event_bus.subscribe(
        lambda event: handled_on.append(QThread.currentThread()) if event.event_name == "codex.hook" else None
    )
    application.start()
    token = hook_manager.ensure_metadata().token

    _send_codex_hook(port, token, "PermissionRequest")
    qtbot.waitUntil(lambda: application.codex_link.snapshot.state == "waiting", timeout=2_000)

    assert handled_on and handled_on[-1] == application.window.thread()
    assert application.window.current_action == "waiting"
    assert application.window.codex_status_text == "Codex 正在等待你处理"
    assert application.codex_hook_status.state == "connected"
    assert application.codex_availability.state is CodexAvailabilityState.ACTIVE
    application.shutdown()


def test_disabling_codex_link_clears_state_and_stops_unneeded_server(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    port = _free_loopback_port()
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(external_event_port=port, codex_link_enabled=True, work_countdown_enabled=False))
    hook_manager = CodexHookManager(
        tmp_path / "codex-home",
        settings_manager.path.parent,
        port=port,
        command_prefix=("PetNest.exe",),
    )
    hook_manager.install()
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        codex_hook_manager=hook_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.start()
    _send_codex_hook(port, hook_manager.ensure_metadata().token, "PermissionRequest")
    qtbot.waitUntil(lambda: application.codex_link.snapshot.state == "waiting", timeout=2_000)

    application.apply_settings(replace(application.settings, codex_link_enabled=False))

    assert application.codex_link.snapshot.state == "idle"
    assert application.window.codex_status_text is None
    assert application.external_server is None
    assert application.window.current_action == "idle"
    application.shutdown()


def test_settings_center_detects_configures_and_removes_petnest_codex_plugin(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_manager = SettingsManager(tmp_path / "settings.json")
    port = _free_loopback_port()
    hook_manager = CodexHookManager(
        tmp_path / "codex-home",
        settings_manager.path.parent,
        port=port,
        command_prefix=("PetNest.exe",),
    )
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    plugin_manager = _CodexPluginManager()
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        codex_hook_manager=hook_manager,
        codex_plugin_manager=plugin_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application._show_settings_center("codex_link")
    dialog = application._settings_center_dialog
    assert dialog is not None
    assert plugin_manager.inspected == 1
    assert dialog.codex_plugin_primary_button.text() == "启用精确连接"
    qtbot.mouseClick(dialog.codex_plugin_primary_button, Qt.MouseButton.LeftButton)
    assert plugin_manager.configured == 1
    assert dialog.codex_plugin_primary_button.text() == "我已完成，重新检查"
    monkeypatch.setattr(
        "petnest.ui.settings_center_dialog.QMessageBox.question",
        lambda *_args, **_kwargs: __import__("PySide6").QtWidgets.QMessageBox.StandardButton.Yes,
    )
    dialog.codex_advanced_details_button.click()
    qtbot.mouseClick(dialog.codex_plugin_remove_button, Qt.MouseButton.LeftButton)
    assert plugin_manager.removed == 1
    assert dialog.codex_plugin_primary_button.text() == "启用精确连接"
    dialog.reject()
    application.shutdown()


def test_keyboard_monitor_default_off_and_enable_disable_lifecycle(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    monitor = _KeyboardActivityMonitor()
    application = _keyboard_test_application(
        tmp_path,
        monitor,
        keyboard_enabled=False,
    )
    qtbot.addWidget(application.window)
    application.start()

    assert monitor.started == 0
    application.apply_settings(replace(application.settings, keyboard_working_enabled=True))
    assert monitor.started == 1
    application.apply_settings(replace(application.settings, keyboard_working_enabled=False))
    assert monitor.stopped == 1
    application.shutdown()


def test_keyboard_activity_uses_1500ms_window(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    monitor = _KeyboardActivityMonitor()
    application = _keyboard_test_application(tmp_path, monitor, keyboard_enabled=True)
    qtbot.addWidget(application.window)
    application.start()
    assert monitor.callback is not None

    monitor.callback()
    qtbot.waitUntil(lambda: application.window.current_action == "working")
    assert application.keyboard_activity_timer.interval() == 1_500
    monitor.callback()
    assert application.window.current_action == "working"

    application._finish_keyboard_activity()
    assert application.window.current_action == "idle"
    application.shutdown()


def test_second_keypress_restarts_the_full_1500ms_window(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    monitor = _KeyboardActivityMonitor()
    application = _keyboard_test_application(tmp_path, monitor, keyboard_enabled=True)
    qtbot.addWidget(application.window)
    application.start()
    assert monitor.callback is not None

    monitor.callback()
    qtbot.wait(1_000)
    monitor.callback()
    qtbot.wait(700)
    assert application.window.current_action == "working"

    qtbot.waitUntil(lambda: application.window.current_action == "idle", timeout=1_200)
    application.shutdown()


def test_worker_thread_keyboard_pulse_is_handled_on_qt_thread(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    monitor = _KeyboardActivityMonitor()
    application = _keyboard_test_application(tmp_path, monitor, keyboard_enabled=True)
    qtbot.addWidget(application.window)
    handled_on: list[QThread] = []
    application.event_bus.subscribe(
        lambda event: handled_on.append(QThread.currentThread())
        if event.source == "work-activity"
        else None
    )
    application.start()
    assert monitor.callback is not None

    worker = Thread(target=monitor.callback)
    worker.start()
    worker.join(timeout=1)
    qtbot.waitUntil(lambda: application.window.current_action == "working")

    assert handled_on[-1] == application.window.thread()
    application.shutdown()


def test_keyboard_monitor_failure_does_not_activate_working(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    monitor = _KeyboardActivityMonitor(start_ok=False)
    application = _keyboard_test_application(tmp_path, monitor, keyboard_enabled=True)
    qtbot.addWidget(application.window)

    application.start()

    assert monitor.started == 1
    assert application._keyboard_monitor_running is False
    assert application.work_activity.keyboard_active is False
    assert application.window.current_action == "idle"
    application.shutdown()


def test_shutdown_stops_running_keyboard_monitor(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    monitor = _KeyboardActivityMonitor()
    application = _keyboard_test_application(tmp_path, monitor, keyboard_enabled=True)
    qtbot.addWidget(application.window)
    application.start()

    application.shutdown()

    assert monitor.stopped == 1
    assert application._keyboard_monitor_running is False


def test_keyboard_timeout_does_not_cancel_codex_working(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    monitor = _KeyboardActivityMonitor()
    application = _keyboard_test_application(
        tmp_path,
        monitor,
        keyboard_enabled=True,
        codex_enabled=True,
    )
    qtbot.addWidget(application.window)
    application.start()
    application.codex_link.consume(_codex_log_event("UserPromptSubmit"))
    assert monitor.callback is not None
    monitor.callback()
    qtbot.waitUntil(lambda: application.window.current_action == "working")

    application._finish_keyboard_activity()

    assert application.window.current_action == "working"
    application.shutdown()


def test_codex_review_finishes_back_to_active_keyboard(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    monitor = _KeyboardActivityMonitor()
    application = _keyboard_test_application(
        tmp_path,
        monitor,
        keyboard_enabled=True,
        codex_enabled=True,
    )
    qtbot.addWidget(application.window)
    application.start()
    assert monitor.callback is not None
    monitor.callback()
    application.codex_link.consume(_codex_log_event("Stop"))
    assert application.window.current_action == application.package.bindings.get("agent.success", "review")
    assert application.work_activity.keyboard_active is True
    assert application.work_activity.effective_event == "agent.success"

    qtbot.wait(60)
    application._finish_codex_review_animation()

    assert application.work_activity.effective_event == "agent.working"
    assert application.window.current_action == application.package.bindings.get("agent.success", "review")
    assert application.codex_link.snapshot.unread_review_count == 0
    application.shutdown()


def test_keyboard_activity_from_sleep_suppresses_duplicate_wake(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    adapter = _IdleAdapter(idle_seconds=3)
    monitor = _KeyboardActivityMonitor()
    application = _keyboard_test_application(
        tmp_path,
        monitor,
        keyboard_enabled=True,
        platform_adapter=adapter,
    )
    qtbot.addWidget(application.window)
    system_events: list[str] = []
    application.event_bus.subscribe(
        lambda event: system_events.append(event.event_name) if event.source == "system" else None
    )
    application.start()
    assert "system.sleep" in system_events
    system_events.clear()
    adapter.idle_seconds = 0
    assert monitor.callback is not None

    monitor.callback()
    application._check_system_idle()

    assert application.window.current_action == "working"
    assert "system.wake" not in system_events
    application.shutdown()


def test_mouse_recovery_without_keyboard_still_plays_wake(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    adapter = _IdleAdapter(idle_seconds=3)
    monitor = _KeyboardActivityMonitor()
    application = _keyboard_test_application(
        tmp_path,
        monitor,
        keyboard_enabled=True,
        platform_adapter=adapter,
    )
    qtbot.addWidget(application.window)
    system_events: list[str] = []
    application.event_bus.subscribe(
        lambda event: system_events.append(event.event_name) if event.source == "system" else None
    )
    application.start()
    assert "system.sleep" in system_events
    system_events.clear()
    adapter.idle_seconds = 0

    application._check_system_idle()

    assert system_events == ["system.wake"]
    application.shutdown()


def test_codex_working_suppresses_system_bored_and_sleep(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    adapter = _IdleAdapter(idle_seconds=0)
    monitor = _KeyboardActivityMonitor()
    application = _keyboard_test_application(
        tmp_path,
        monitor,
        keyboard_enabled=False,
        codex_enabled=True,
        platform_adapter=adapter,
    )
    qtbot.addWidget(application.window)
    application.start()
    application.codex_link.consume(_codex_log_event("UserPromptSubmit"))
    assert application.window.current_action == "working"
    adapter.idle_seconds = 3

    application._check_system_idle()

    assert application.window.current_action == "working"
    assert application._system_idle_monitor.state.value == "active"
    application.shutdown()


def test_settings_pet_action_entry_opens_interactive_child_dialog(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        codex_plugin_manager=_CodexPluginManager(),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application._show_settings_center("codex_link")
    settings_dialog = application._settings_center_dialog
    assert settings_dialog is not None
    expected_modality = (
        Qt.WindowModality.NonModal
        if sys.platform == "darwin"
        else Qt.WindowModality.WindowModal
    )
    assert settings_dialog.windowModality() == expected_modality

    settings_dialog.codex_open_pet_actions_button.click()

    action_dialog = application._pet_action_exchange_dialog
    assert action_dialog is not None
    assert action_dialog.parentWidget() is settings_dialog
    assert action_dialog.windowModality() == Qt.WindowModality.WindowModal
    assert action_dialog.isVisible()
    assert action_dialog.isEnabled()
    destroyed: list[bool] = []
    action_dialog.destroyed.connect(lambda *_args: destroyed.append(True))
    action_dialog.reject()
    qtbot.waitUntil(lambda: bool(destroyed))
    assert application._pet_action_exchange_dialog is None

    application.show_pet_action_exchange_dialog("导入动作")
    tray_dialog = application._pet_action_exchange_dialog
    assert tray_dialog is not None
    assert tray_dialog.parentWidget() is (None if sys.platform == "darwin" else application.window)
    assert tray_dialog.windowModality() == Qt.WindowModality.NonModal
    tray_dialog.reject()
    settings_dialog.reject()
    application.shutdown()


def test_failed_precise_connection_does_not_stop_basic_codex_log_link(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    watcher = _CodexLogWatcher()
    plugin = _CodexPluginManager(CodexPluginStatus.error("CET 不兼容"))
    home = tmp_path / "codex-home"
    discovery = _CodexDiscoveryService(
        CodexLinkAvailability(
            CodexAvailabilityState.READY,
            "联动已准备好，等待新的任务",
            True,
            ("app-server",),
            home,
            home / "sessions",
            False,
            True,
        )
    )
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(codex_link_enabled=True, codex_link_log_fallback_enabled=True))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        codex_log_watcher=watcher,
        codex_plugin_manager=plugin,
        codex_discovery=discovery,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.start()
    application._show_settings_center("codex_link")

    assert watcher.is_running
    assert application.codex_log_timer.isActive()
    assert application._settings_center_dialog is not None
    assert "基础联动仍可使用" in application._settings_center_dialog.codex_plugin_summary_label.text()
    watcher.events.append(
        PetEvent(
            "codex.hook",
            source="codex-log",
            payload={"hook_event_name": "UserPromptSubmit", "session_id": "s", "turn_id": "t"},
        )
    )
    application._poll_codex_logs()
    assert application._settings_center_dialog.codex_link_runtime_label.text() == "Codex 正在工作"
    application._settings_center_dialog.reject()
    application.shutdown()


def test_codex_discovery_starts_only_verified_log_source(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    home = tmp_path / "verified-codex-home"
    availability = CodexLinkAvailability(
        CodexAvailabilityState.READY,
        "联动已准备好，等待新的任务",
        True,
        ("app-server",),
        home,
        home / "sessions",
        False,
        True,
    )
    discovery = _CodexDiscoveryService(availability)
    watcher = _CodexLogWatcher()
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(
        Settings(
            codex_link_enabled=True,
            external_event_port=_free_loopback_port(),
            work_countdown_enabled=False,
        )
    )
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        codex_discovery=discovery,
        codex_log_watcher=watcher,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.start()

    assert discovery.calls == [None]
    assert watcher.configured_home == home.resolve()
    assert watcher.started == 1
    assert application.codex_log_timer.isActive()
    assert not application.codex_discovery_timer.isActive()
    assert application.external_server is None
    application.shutdown()


def test_codex_not_detected_retries_without_fast_log_poll_or_hook_server(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    availability = CodexLinkAvailability(
        CodexAvailabilityState.NOT_DETECTED,
        "未检测到 Codex，安装或启动后会自动连接",
        False,
    )
    discovery = _CodexDiscoveryService(availability)
    watcher = _CodexLogWatcher()
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(Settings(codex_link_enabled=True, work_countdown_enabled=False))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        codex_discovery=discovery,
        codex_log_watcher=watcher,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.start()

    assert application.codex_discovery_timer.interval() == 30_000
    assert application.codex_discovery_timer.isActive()
    assert watcher.started == 0
    assert not application.codex_log_timer.isActive()
    assert application.external_server is None
    assert application.window.codex_status_text is None
    application.shutdown()


def test_default_app_home_probe_does_not_block_qt_startup(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CODEX_HOME", raising=False)
    home = tmp_path / "app-server-home"
    current = date.today()
    day = home / "sessions" / f"{current:%Y}" / f"{current:%m}" / f"{current:%d}"
    day.mkdir(parents=True)
    (day / "rollout-current.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"session_id": "session-current"}})
        + "\n"
        + json.dumps(
            {
                "type": "event_msg",
                "payload": {"type": "task_started", "turn_id": "turn-current"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    entered = Event()
    release = Event()

    def slow_app_home() -> Path:
        entered.set()
        release.wait(5.0)
        return home

    monkeypatch.setattr("petnest.app._fetch_codex_home_for_discovery", slow_app_home)
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(Settings(codex_link_enabled=True, work_countdown_enabled=False))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    started_at = monotonic()
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.start()
    elapsed = monotonic() - started_at

    assert elapsed < 1.5
    assert entered.wait(1.0)
    release.set()
    qtbot.waitUntil(
        lambda: application.codex_availability.selected_home == home.resolve(),
        timeout=3_000,
    )
    assert application.codex_availability.state is CodexAvailabilityState.READY
    application.shutdown()


def test_codex_waiting_for_sessions_runs_watcher_and_keeps_discovery_retry(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    home = tmp_path / "empty-codex-home"
    availability = CodexLinkAvailability(
        CodexAvailabilityState.WAITING_FOR_SESSIONS,
        "已检测到 Codex，等待创建本地任务",
        True,
        ("desktop",),
        home,
        home / "sessions",
        False,
        True,
    )
    discovery = _CodexDiscoveryService(availability)
    watcher = _CodexLogWatcher()
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(Settings(codex_link_enabled=True, work_countdown_enabled=False))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        codex_discovery=discovery,
        codex_log_watcher=watcher,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.start()

    assert watcher.started == 1
    assert application.codex_log_timer.isActive()
    assert application.codex_discovery_timer.isActive()
    application.shutdown()


def test_disabled_codex_link_does_not_run_discovery(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    discovery = _CodexDiscoveryService(
        CodexLinkAvailability(
            CodexAvailabilityState.NOT_DETECTED,
            "未检测到 Codex",
            False,
        )
    )
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(Settings(codex_link_enabled=False, work_countdown_enabled=False))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        codex_discovery=discovery,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.start()

    assert discovery.calls == []
    assert not application.codex_discovery_timer.isActive()
    assert not application.codex_log_timer.isActive()
    application.shutdown()


def test_manual_codex_home_is_persisted_applied_and_restored(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    manual = tmp_path / "manual-home"
    automatic = tmp_path / "automatic-home"
    discovery = _CodexDiscoveryService(
        CodexLinkAvailability(
            CodexAvailabilityState.NOT_DETECTED,
            "未检测到 Codex",
            False,
        ),
        CodexLinkAvailability(
            CodexAvailabilityState.READY,
            "联动已准备好，等待新的任务",
            True,
            ("manual",),
            manual,
            manual / "sessions",
            True,
            True,
        ),
        CodexLinkAvailability(
            CodexAvailabilityState.READY,
            "联动已准备好，等待新的任务",
            True,
            ("app-server",),
            automatic,
            automatic / "sessions",
            False,
            True,
        ),
    )
    watcher = _CodexLogWatcher()
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(Settings(codex_link_enabled=True, work_countdown_enabled=False))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        codex_discovery=discovery,
        codex_log_watcher=watcher,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.start()

    selected = application._set_codex_home_override(manual)

    assert selected.manual_override is True
    assert discovery.calls[-1] == manual
    assert watcher.configured_home == manual.resolve()
    assert manager.load().codex_home_override == str(manual)

    restored = application._set_codex_home_override(None)

    assert restored.manual_override is False
    assert discovery.calls[-1] is None
    assert watcher.configured_home == automatic.resolve()
    assert manager.load().codex_home_override is None
    application.shutdown()


def test_invalid_manual_codex_home_is_not_persisted(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    invalid = tmp_path / "ordinary-folder"
    invalid.mkdir()
    unavailable = CodexLinkAvailability(
        CodexAvailabilityState.NOT_DETECTED,
        "所选目录不是 Codex 数据目录",
        False,
        ("manual",),
        invalid,
        invalid / "sessions",
        True,
        False,
        "未找到 sessions 或 Codex 配置标记",
    )
    discovery = _CodexDiscoveryService(unavailable)
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(Settings(codex_link_enabled=True, work_countdown_enabled=False))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        codex_discovery=discovery,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.start()

    with pytest.raises(ValueError, match="Codex 数据目录"):
        application._set_codex_home_override(invalid)

    assert manager.load().codex_home_override is None
    assert application.settings.codex_home_override is None
    application.shutdown()


def test_discovered_profile_rechecks_legacy_hook_before_starting_server(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    port = _free_loopback_port()
    first = tmp_path / "first-home"
    second = tmp_path / "second-home"
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(
        Settings(
            codex_link_enabled=True,
            external_event_port=port,
            work_countdown_enabled=False,
        )
    )
    hook_manager = CodexHookManager(
        first,
        manager.path.parent,
        port=port,
        command_prefix=("PetNest.exe",),
    )
    hook_manager.set_codex_home(second)
    hook_manager.install()
    hook_manager.set_codex_home(first)
    availability = CodexLinkAvailability(
        CodexAvailabilityState.READY,
        "联动已准备好，等待新的任务",
        True,
        ("app-server",),
        second,
        second / "sessions",
        False,
        True,
    )
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        codex_hook_manager=hook_manager,
        codex_discovery=_CodexDiscoveryService(availability),
        codex_log_watcher=_CodexLogWatcher(),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.start()

    assert application.codex_hook_status.installed is True
    assert application.external_server is not None
    assert application.external_server.is_running
    application.shutdown()


def test_incompatible_manual_profile_still_syncs_hook_and_plugin_home(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    selected = tmp_path / "incompatible-home"
    selected.mkdir()
    unavailable = CodexLinkAvailability(
        CodexAvailabilityState.NOT_DETECTED,
        "未检测到 Codex",
        False,
    )
    incompatible = CodexLinkAvailability(
        CodexAvailabilityState.INCOMPATIBLE,
        "当前 Codex 版本暂不支持基础联动",
        True,
        ("manual",),
        selected,
        selected / "sessions",
        True,
        False,
        "未知格式",
    )
    discovery = _CodexDiscoveryService(unavailable, incompatible)
    watcher = _CodexLogWatcher()
    plugin = _CodexPluginManager()
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(Settings(codex_link_enabled=True, work_countdown_enabled=False))
    hook = CodexHookManager(
        tmp_path / "initial-home",
        manager.path.parent,
        port=_free_loopback_port(),
        command_prefix=("PetNest.exe",),
    )
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        codex_hook_manager=hook,
        codex_plugin_manager=plugin,
        codex_discovery=discovery,
        codex_log_watcher=watcher,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.start()

    availability = application._set_codex_home_override(selected)

    assert availability.state is CodexAvailabilityState.INCOMPATIBLE
    assert watcher.configured_home == selected.resolve()
    assert watcher.started == 0
    assert hook.codex_home == selected.resolve()
    assert plugin.codex_home == selected.resolve()
    assert manager.load().codex_home_override == str(selected)
    application.shutdown()


def test_removing_precise_plugin_restores_basic_discovery(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    not_detected = CodexLinkAvailability(
        CodexAvailabilityState.NOT_DETECTED,
        "未检测到 Codex，安装或启动后会自动连接",
        False,
    )
    discovery = _CodexDiscoveryService(not_detected)
    plugin = _CodexPluginManager(CodexPluginStatus.pending())
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(
        Settings(
            codex_link_enabled=True,
            external_event_port=_free_loopback_port(),
            work_countdown_enabled=False,
        )
    )
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        codex_plugin_manager=plugin,
        codex_discovery=discovery,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.start()
    application.codex_availability = replace(
        not_detected,
        state=CodexAvailabilityState.ACTIVE,
        message="联动正常",
        codex_detected=True,
    )
    application.codex_discovery_timer.stop()
    calls_before = len(discovery.calls)

    status = application._remove_codex_plugin()

    assert status.installed is False
    assert len(discovery.calls) == calls_before + 1
    assert application.codex_availability.state is CodexAvailabilityState.NOT_DETECTED
    assert application.codex_discovery_timer.isActive()
    application.shutdown()


def test_discovery_and_log_events_drive_plain_runtime_states(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    home = tmp_path / "codex-home"
    availability = CodexLinkAvailability(
        CodexAvailabilityState.READY,
        "联动已准备好，等待新的任务",
        True,
        ("app-server",),
        home,
        home / "sessions",
        False,
        True,
    )
    watcher = _CodexLogWatcher()
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(Settings(codex_link_enabled=True, work_countdown_enabled=False))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        codex_discovery=_CodexDiscoveryService(availability),
        codex_log_watcher=watcher,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.start()
    application._show_settings_center("codex_link")
    dialog = application._settings_center_dialog
    assert dialog is not None
    assert dialog.codex_link_runtime_label.text() == "联动已准备好，等待新的任务"

    watcher.events.append(
        PetEvent(
            "codex.hook",
            source="codex-log",
            payload={
                "hook_event_name": "UserPromptSubmit",
                "session_id": "session-1",
                "turn_id": "turn-1",
            },
        )
    )
    application._poll_codex_logs()
    assert dialog.codex_link_runtime_label.text() == "Codex 正在工作"
    assert application.codex_availability.state is CodexAvailabilityState.ACTIVE

    watcher.events.append(
        PetEvent(
            "codex.hook",
            source="codex-log",
            payload={
                "hook_event_name": "Stop",
                "session_id": "session-1",
                "turn_id": "turn-1",
            },
        )
    )
    application._poll_codex_logs()
    assert dialog.codex_link_runtime_label.text() == "任务已完成"
    assert application.codex_link.snapshot.unread_review_count == 0
    if sys.platform == "darwin":
        assert application.window.codex_status_text is None
    else:
        assert application.window.codex_status_text == "Codex 任务已完成"

    watcher.events.append(
        PetEvent(
            "codex.hook",
            source="codex-log",
            payload={
                "hook_event_name": "ThreadUnread",
                "session_id": "session-1",
            },
        )
    )
    application._poll_codex_logs()
    assert application.codex_link.snapshot.unread_review_count == 1
    if sys.platform == "darwin":
        assert application.window.codex_status_text is None
        dialog.reject()
    assert application.window.codex_status_text == "Codex 任务已完成"

    application._finish_codex_review_animation()
    assert application.codex_link.snapshot.state == "idle"
    assert application.codex_link.snapshot.unread_review_count == 1
    assert application.window.codex_status_bubble.isVisible()
    assert "待查看" in application.window.codex_status_bubble.text()

    watcher.events.append(
        PetEvent(
            "codex.hook",
            source="codex-log",
            payload={"hook_event_name": "ThreadRead", "session_id": "session-1"},
        )
    )
    application._poll_codex_logs()
    assert application.codex_link.snapshot.unread_review_count == 0
    assert application.window.codex_status_text is None
    if application._settings_center_dialog is not None:
        application._settings_center_dialog.reject()
    application.shutdown()


def test_runtime_incompatible_log_stops_fast_poll_and_retries_discovery(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    today = date(2026, 8, 20)
    home = tmp_path / "codex-home"
    discovery = _CodexDiscoveryService(
        CodexLinkAvailability(
            CodexAvailabilityState.READY,
            "联动已准备好，等待新的任务",
            True,
            ("app-server",),
            home,
            home / "sessions",
            False,
            True,
        )
    )
    watcher = CodexSessionLogWatcher(home / "sessions", today=lambda: today)
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(Settings(codex_link_enabled=True, work_countdown_enabled=False))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    day = home / "sessions" / "2026" / "08" / "20"
    day.mkdir(parents=True)
    path = day / "rollout-bad.jsonl"
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"session_id": "session-1"}})
        + "\n",
        encoding="utf-8",
    )
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=manager,
        codex_discovery=discovery,
        codex_log_watcher=watcher,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.start()
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps({"type": "event_msg", "payload": {"type": "task_started"}})
            + "\n"
        )

    application._poll_codex_logs()

    assert application.codex_availability.state is CodexAvailabilityState.INCOMPATIBLE
    assert not application.codex_log_timer.isActive()
    assert application.codex_discovery_timer.isActive()
    assert application.codex_link.snapshot.state == "idle"
    application.shutdown()


def test_codex_log_fallback_starts_with_link_and_stops_when_disabled(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    port = _free_loopback_port()
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(
        Settings(
            external_event_port=port,
            codex_link_enabled=True,
            codex_link_log_fallback_enabled=True,
            work_countdown_enabled=False,
        )
    )
    watcher = _CodexLogWatcher()
    home = tmp_path / "codex-home"
    discovery = _CodexDiscoveryService(
        CodexLinkAvailability(
            CodexAvailabilityState.READY,
            "联动已准备好，等待新的任务",
            True,
            ("app-server",),
            home,
            home / "sessions",
            False,
            True,
        )
    )
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        codex_log_watcher=watcher,
        codex_discovery=discovery,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.start()
    assert watcher.started == 1
    assert application.codex_log_timer.isActive()

    application.apply_settings(replace(application.settings, codex_link_log_fallback_enabled=False))
    assert watcher.stopped == 1
    assert not application.codex_log_timer.isActive()
    application.shutdown()


def test_codex_log_events_drive_pet_and_hook_upgrades_runtime_source(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    port = _free_loopback_port()
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(
        Settings(
            external_event_port=port,
            codex_link_enabled=True,
            codex_link_log_fallback_enabled=True,
            work_countdown_enabled=False,
        )
    )
    watcher = _CodexLogWatcher()
    home = tmp_path / "codex-home"
    discovery = _CodexDiscoveryService(
        CodexLinkAvailability(
            CodexAvailabilityState.READY,
            "联动已准备好，等待新的任务",
            True,
            ("app-server",),
            home,
            home / "sessions",
            False,
            True,
        )
    )
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        codex_log_watcher=watcher,
        codex_discovery=discovery,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.start()
    watcher.events.append(
        PetEvent(
            "codex.hook",
            source="codex-log",
            payload={"hook_event_name": "UserPromptSubmit", "session_id": "s", "turn_id": "t"},
        )
    )

    application._poll_codex_logs()
    assert application.window.current_action == "working"
    assert application.codex_link_source == "log"

    application._handle_codex_hook_event(
        PetEvent(
            "codex.hook",
            source="codex-hook",
            payload={"hook_event_name": "PermissionRequest", "session_id": "s"},
        )
    )
    assert application.window.current_action == "waiting"
    assert application.codex_link_source == "hook"
    application.shutdown()


def test_codex_log_fallback_does_not_scan_in_hook_only_mode(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(codex_link_enabled=True, codex_link_log_fallback_enabled=False))
    watcher = _CodexLogWatcher()
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        codex_log_watcher=watcher,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.start()

    assert watcher.started == 0
    assert not application.codex_log_timer.isActive()
    application.shutdown()


def test_default_codex_log_watcher_honors_codex_home_override(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured_home = tmp_path / "portable-codex"
    monkeypatch.setenv("CODEX_HOME", str(configured_home))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    assert application.codex_log_watcher.root == (configured_home / "sessions").resolve()
    assert application.codex_log_watcher.global_state_path == (
        configured_home / ".codex-global-state.json"
    ).resolve()
    assert application.codex_hook_manager.codex_home == configured_home.resolve()
    assert application.codex_plugin_manager.codex_home == configured_home.resolve()
    application.shutdown()


def test_codex_thread_url_encodes_session_id_as_one_path_segment() -> None:
    assert bytes(_codex_thread_url("thread /?#").toEncoded()).decode("ascii") == (
        "codex://threads/thread%20%2F%3F%23"
    )


def test_clicking_codex_bubble_opens_exact_thread_and_marks_only_it_read(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr("petnest.app._open_codex_thread", lambda session_id: calls.append(session_id) or True)
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(codex_link_enabled=True))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    for session_id in ("first", "second"):
        application.codex_link.consume(
            PetEvent(
                "codex.hook",
                source="codex-log",
                payload={"hook_event_name": "Stop", "session_id": session_id, "turn_id": "t"},
            )
        )
        application.codex_link.consume(
            PetEvent(
                "codex.hook",
                source="codex-log",
                payload={"hook_event_name": "ThreadUnread", "session_id": session_id},
            )
        )

    assert application.window.codex_status_bubble.isVisible()
    assert application.codex_link.snapshot.unread_review_count == 2

    application._activate_codex_status()

    assert calls == ["second"]
    assert application.codex_link.snapshot.unread_review_count == 1
    assert application.codex_link.snapshot.target_session_id == "first"
    assert application.window.codex_status_bubble.isVisible()
    application.shutdown()


def test_failed_codex_deep_link_keeps_unread_bubble(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("petnest.app._open_codex_thread", lambda _session_id: False)
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(codex_link_enabled=True))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.codex_link.consume(
        PetEvent(
            "codex.hook",
            source="codex-log",
            payload={"hook_event_name": "Stop", "session_id": "session", "turn_id": "turn"},
        )
    )
    application.codex_link.consume(
        PetEvent(
            "codex.hook",
            source="codex-log",
            payload={"hook_event_name": "ThreadUnread", "session_id": "session"},
        )
    )

    application._activate_codex_status()

    assert application.codex_link.snapshot.unread_review_count == 1
    assert application.codex_link.snapshot.target_session_id == "session"
    assert application.window.codex_status_bubble.isVisible()
    application.shutdown()


def test_review_animation_returns_to_context_after_one_cycle_while_unread_remains(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(codex_link_enabled=True))
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    monkeypatch.setattr(application, "_codex_review_animation_duration_ms", lambda: 20)

    application.codex_link.consume(
        PetEvent(
            "codex.hook",
            source="codex-log",
            payload={"hook_event_name": "Stop", "session_id": "s", "turn_id": "t"},
        )
    )
    application.codex_link.consume(
        PetEvent(
            "codex.hook",
            source="codex-log",
            payload={"hook_event_name": "ThreadUnread", "session_id": "s"},
        )
    )
    assert application.codex_review_animation_timer.isActive()
    qtbot.waitUntil(lambda: application.window.current_action == "idle", timeout=500)

    assert application.codex_link.snapshot.state == "idle"
    assert application.codex_link.snapshot.unread_review_count == 1
    application.shutdown()


def test_tray_quit_still_hides_window_when_cleanup_fails(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        platform_adapter=_FailingStopAdapter(),
        enable_tray=True,
    )
    qtbot.addWidget(application.window)
    application.start()

    application.tray.quit_action.trigger()

    assert application._shutdown is True
    assert not application.window.isVisible()
    assert not application.tray.isVisible()


def test_tray_quit_hides_the_ui_before_stopping_external_services(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=True,
    )
    qtbot.addWidget(application.window)
    application.start()
    server = _ExitOrderServer(application)
    application.external_server = server  # type: ignore[assignment]

    application.tray.quit_action.trigger()

    assert server.stopped_after_ui_hidden is True


def test_application_restores_pending_cursor_before_showing_window(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(cursor_restore_pending=True))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    cursor_controller = _CursorController()

    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        cursor_controller=cursor_controller,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    assert cursor_controller.restore_system_calls == 1
    assert settings_manager.load().cursor_restore_pending is False


def test_application_applies_selected_cursor_and_restores_it_on_shutdown(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(cursor_style_enabled=True, cursor_style_id="petnest-paw"))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    cursor_controller = _CursorController()
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        cursor_controller=cursor_controller,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.start()
    application.shutdown()

    assert [path.name for path in cursor_controller.applied_paths] == ["arrow.cur"]
    assert {role for role, _path in cursor_controller.applied_roles} == {
        "busy",
        "move",
        "resize_diag_1",
        "resize_diag_2",
        "resize_horizontal",
        "resize_vertical",
        "text",
    }
    assert cursor_controller.restore_system_calls == 1
    assert settings_manager.load().cursor_restore_pending is False


def test_switching_to_theme_without_busy_restores_system_busy_cursor(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(cursor_style_enabled=True, cursor_style_id="complete"))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    styles_root = tmp_path / "cursor_styles"
    _write_cursor_style(styles_root, "complete", ("arrow", "busy"))
    _write_cursor_style(styles_root, "partial", ("arrow",))
    cursor_controller = _CursorController()
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        cursor_controller=cursor_controller,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.cursor_catalog = CursorStyleCatalog(styles_root)
    application.start()

    restore_calls_before_switch = cursor_controller.restore_system_calls
    application.apply_settings(replace(application.settings, cursor_style_id="partial"))

    assert cursor_controller.restore_system_calls == restore_calls_before_switch + 1


def test_failed_cursor_recovery_keeps_the_pending_marker_for_the_next_start(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(cursor_restore_pending=True))
    create_sample_pet(tmp_path / "pets" / "sample_pet")

    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        cursor_controller=_CursorController(restore_result=False),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.start()

    assert application.settings.cursor_restore_pending is True
    assert settings_manager.load().cursor_restore_pending is True


def test_application_reveal_restores_a_hidden_pet_window(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=SettingsManager(tmp_path / "settings.json"), enable_tray=False
    )
    qtbot.addWidget(application.window)
    application.start()
    screen = QApplication.primaryScreen()
    assert screen is not None
    cursor_position = screen.availableGeometry().center()
    application.window.move(screen.availableGeometry().topLeft())
    application.window.hide()

    application.reveal()

    assert application.window.isVisible()
    assert application.window.frameGeometry().contains(cursor_position)
    saved = application.settings_manager.load()
    assert (saved.window_x, saved.window_y) == (
        application.window.pos().x(),
        application.window.pos().y(),
    )


def test_pet_context_menu_updates_scale_pause_and_always_on_top(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    settings_manager = SettingsManager(tmp_path / "settings.json")
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=settings_manager, enable_tray=False
    )
    qtbot.addWidget(application.window)

    application._sync_pet_context_menu()
    application.zoom_in_action.trigger()
    application.pause_context_action.trigger()
    application.always_on_top_context_action.trigger()

    assert application.window.scale == 1.1
    assert application.window.player.is_paused
    assert application.settings.always_on_top is False
    assert settings_manager.load().scale == 1.1
    assert settings_manager.load().animation_paused is True
    assert settings_manager.load().always_on_top is False


def test_click_through_setting_and_tray_stay_in_sync(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(click_through_enabled=True))
    application = PetNest(pets_root=tmp_path / "pets", settings_manager=settings_manager)
    qtbot.addWidget(application.window)
    assert application.tray is not None
    action = application.tray.toggle_click_through_action
    assert action.isChecked()
    assert application.window.windowFlags() & Qt.WindowType.WindowTransparentForInput

    action.trigger()
    assert not settings_manager.load().click_through_enabled
    assert application.window.windowOpacity() == 1.0

    dialog = SettingsDialog(application.settings)
    qtbot.addWidget(dialog)
    dialog.click_through_input.setChecked(True)
    application.apply_settings(dialog.updated_settings())

    assert action.isChecked()
    assert settings_manager.load().click_through_enabled
    assert application.window.windowFlags() & Qt.WindowType.WindowTransparentForInput


def test_pet_context_menu_exposes_toolbox_only_for_resolved_items(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    try:
        application._sync_pet_context_menu()

        assert application.interaction_items_action.text() == "打开道具盒"
        assert not application.interaction_items_action.isVisible()

        package = replace(
            application.package,
            interaction_items=(
                InteractionItemDefinition(
                    "toy_ball",
                    "玩具球",
                    application.package.animations["idle"].frames[0],
                ),
            ),
            bindings={
                **application.package.bindings,
                "interaction.item.toy_ball": "idle",
            },
        )
        application.window.load_package(package)
        calls: list[str] = []
        monkeypatch.setattr(
            application.window,
            "open_interaction_toolbox",
            lambda: calls.append("opened"),
        )

        application._sync_pet_context_menu()
        application.interaction_items_action.trigger()

        assert application.interaction_items_action.isVisible()
        assert calls == ["opened"]
    finally:
        application.shutdown()


def test_pet_context_menu_hides_toolbox_when_item_binding_does_not_resolve(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    try:
        package = replace(
            application.package,
            interaction_items=(
                InteractionItemDefinition(
                    "toy_ball",
                    "玩具球",
                    application.package.animations["idle"].frames[0],
                ),
            ),
            bindings={
                **application.package.bindings,
                "interaction.item.toy_ball": "missing_action",
            },
        )
        application.window.load_package(package)

        application._sync_pet_context_menu()

        assert not application.interaction_items_action.isVisible()
    finally:
        application.shutdown()


def test_switch_pet_syncs_interaction_items_action(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    try:
        application._sync_pet_context_menu()
        item_package = replace(
            application.package,
            identifier="item_pet",
            name="Item Pet",
            interaction_items=(
                InteractionItemDefinition(
                    "toy_ball",
                    "玩具球",
                    application.package.animations["idle"].frames[0],
                ),
            ),
            bindings={
                **application.package.bindings,
                "interaction.item.toy_ball": "idle",
            },
        )
        application.packages.append(item_package)

        assert application.switch_pet("item_pet")

        assert application.interaction_items_action.isVisible()
    finally:
        application.shutdown()


def test_reload_current_pet_syncs_interaction_items_action(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)

    try:
        application._sync_pet_context_menu()
        item_package = replace(
            application.package,
            interaction_items=(
                InteractionItemDefinition(
                    "toy_ball",
                    "玩具球",
                    application.package.animations["idle"].frames[0],
                ),
            ),
            bindings={
                **application.package.bindings,
                "interaction.item.toy_ball": "idle",
            },
        )
        monkeypatch.setattr(application.loader, "load", lambda _root: item_package)

        assert application.reload_current_pet(synchronize=False)

        assert application.interaction_items_action.isVisible()
    finally:
        application.shutdown()


def test_mouse_follow_moves_pet_without_replacing_its_saved_resting_position(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    settings_manager = SettingsManager(tmp_path / "settings.json")
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(pets_root=tmp_path / "pets", settings_manager=settings_manager, enable_tray=False)
    qtbot.addWidget(application.window)
    application.window.move(100, 100)
    application.start()

    application.apply_settings(replace(application.settings, mouse_follow_enabled=True, mouse_follow_scale=0.55))
    application.update_mouse_follow(QPoint(500, 400), now_ms=0)
    application.update_mouse_follow(QPoint(510, 400), now_ms=33)

    assert application.mouse_follow_timer.isActive()
    assert application.window.pos() != QPoint(100, 100)

    application.apply_settings(replace(application.settings, mouse_follow_enabled=False))

    assert not application.mouse_follow_timer.isActive()
    assert application.window.pos() == QPoint(100, 100)


def test_mouse_follow_does_not_move_window_when_target_is_unchanged(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    settings_manager = SettingsManager(tmp_path / "settings.json")
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(pets_root=tmp_path / "pets", settings_manager=settings_manager, enable_tray=False)
    qtbot.addWidget(application.window)
    application.start()
    application.apply_settings(replace(application.settings, mouse_follow_enabled=True, mouse_follow_scale=0.55))

    move_calls: list[QPoint] = []
    original_move = application.window.move

    def record_move(position: QPoint) -> None:
        move_calls.append(QPoint(position))
        original_move(position)

    monkeypatch.setattr(application.window, "move", record_move)
    cursor = QPoint(500, 400)
    application.update_mouse_follow(cursor, now_ms=0)
    move_calls.clear()
    application.update_mouse_follow(cursor, now_ms=20)

    assert move_calls == []


def test_application_clamps_saved_position_that_is_outside_all_screens(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(window_x=1_000_000, window_y=1_000_000))
    create_sample_pet(tmp_path / "pets" / "sample_pet")

    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    available = QApplication.primaryScreen().availableGeometry()

    assert application.window.x() <= available.right()
    assert application.window.y() <= available.bottom()


def test_check_mode_can_load_bundled_sample_package() -> None:
    assert PetNest.check_installation() == 0


def test_application_assigns_a_stable_device_id_for_lan_identity(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    settings_manager = SettingsManager(tmp_path / "settings.json")
    create_sample_pet(tmp_path / "pets" / "sample_pet")

    application = PetNest(pets_root=tmp_path / "pets", settings_manager=settings_manager, enable_tray=False)
    qtbot.addWidget(application.window)

    first_id = application.settings.device_id
    assert len(first_id) == 32
    assert SettingsManager(tmp_path / "settings.json").load().device_id == first_id

    application.shutdown()
    second = SettingsManager(tmp_path / "settings.json").load()
    assert second.device_id == first_id


def test_lan_service_follows_the_user_presence_toggle(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    monkeypatch.delenv("PETNEST_TEST_DISABLE_LAN", raising=False)
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(lan_interaction_enabled=True))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(pets_root=tmp_path / "pets", settings_manager=settings_manager, enable_tray=False)
    qtbot.addWidget(application.window)
    monkeypatch.setattr(application.lan_service, "discover", lambda: None)
    application.start()

    assert application.lan_service.is_running
    application.apply_settings(replace(application.settings, lan_interaction_enabled=False))
    assert not application.lan_service.is_running


def test_configure_lan_starts_discovery_before_pool_sync(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PETNEST_TEST_DISABLE_LAN", raising=False)
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(lan_interaction_enabled=True))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=settings_manager,
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    calls: list[str] = []
    monkeypatch.setattr(
        application.lan_service, "start", lambda: calls.append("lan") or True
    )
    monkeypatch.setattr(
        application.lan_peer_discovery,
        "start",
        lambda: calls.append("discovery"),
    )
    monkeypatch.setattr(
        application.lan_pool_sync, "start", lambda: calls.append("pool")
    )
    monkeypatch.setattr(
        application.lan_pool_sync,
        "set_local_joined",
        lambda *_args, **_kwargs: None,
    )

    application._configure_lan_service()

    assert calls == ["lan", "discovery", "pool"]
    application.shutdown()


def test_disabling_lan_stops_pool_then_discovery_then_transport(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    application.settings = replace(
        application.settings,
        lan_interaction_enabled=False,
    )
    calls: list[str] = []
    monkeypatch.setattr(
        application.lan_pool_sync, "stop", lambda: calls.append("pool")
    )
    monkeypatch.setattr(
        application.lan_peer_discovery,
        "stop",
        lambda: calls.append("discovery"),
    )
    monkeypatch.setattr(
        application.lan_service, "stop", lambda: calls.append("lan")
    )

    application._configure_lan_service()

    assert calls == ["pool", "discovery", "lan"]
    application.shutdown()


def test_test_network_isolation_skips_app_lan_services(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PETNEST_TEST_DISABLE_LAN", "1")
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    started: list[str] = []
    monkeypatch.setattr(
        application.lan_service,
        "start",
        lambda: started.append("lan") or True,
    )
    monkeypatch.setattr(
        application.lan_pool_sync,
        "start",
        lambda: started.append("pool"),
    )
    monkeypatch.setattr(
        application.lan_peer_discovery,
        "start",
        lambda: started.append("discovery"),
    )

    application._configure_lan_service()

    assert started == []
    application.shutdown()


def test_shutdown_clears_remote_interaction_overlay(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(pets_root=tmp_path / "pets", settings_manager=SettingsManager(tmp_path / "settings.json"), enable_tray=False)
    qtbot.addWidget(application.window)
    application.window.show_interaction_bubble("测试提示")

    application.shutdown()

    assert application.window.interaction_bubble_text is None


def test_received_lan_interaction_publishes_message_pet_event(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    events: list[str] = []
    application.event_bus.subscribe(lambda event: events.append(event.event_name))

    application._handle_lan_interaction(
        SimpleNamespace(
            sender_name="小林",
            draft=SimpleNamespace(kind=InteractionKind.GREETING),
        )
    )

    assert events == [EventName.INTERACTION_MESSAGE]
    application.shutdown()


def test_received_lan_chat_publishes_message_pet_event(
    qtbot: pytest.QtBot,
    tmp_path: Path,
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    events: list[str] = []
    application.event_bus.subscribe(lambda event: events.append(event.event_name))

    application._handle_lan_chat(
        SimpleNamespace(
            sender_name="小林",
            kind=ChatMessageKind.TEXT,
            text="收到一条消息",
            is_group=False,
        )
    )

    assert events == [EventName.INTERACTION_MESSAGE]
    application.shutdown()


def test_group_chat_pet_bubble_can_be_disabled_without_silencing_private_chat(
    qtbot: pytest.QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets",
        settings_manager=SettingsManager(tmp_path / "settings.json"),
        enable_tray=False,
    )
    qtbot.addWidget(application.window)
    bubbles: list[str] = []
    monkeypatch.setattr(application.window, "show_interaction_bubble", bubbles.append)
    application.settings = replace(
        application.settings,
        lan_group_chat_notifications_enabled=False,
    )

    application._handle_lan_chat(
        SimpleNamespace(
            sender_name="小林",
            kind=ChatMessageKind.TEXT,
            text="群里见",
            is_group=True,
        )
    )
    application._handle_lan_chat(
        SimpleNamespace(
            sender_name="小林",
            kind=ChatMessageKind.TEXT,
            text="私聊仍提醒",
            is_group=False,
        )
    )

    assert bubbles == ["小林：私聊仍提醒"]
    application.settings = replace(
        application.settings,
        lan_group_chat_notifications_enabled=True,
    )
    application._handle_lan_chat(
        SimpleNamespace(
            sender_name="小林",
            kind=ChatMessageKind.EMOJI,
            text="😊",
            is_group=True,
        )
    )
    assert bubbles[-1] == "群聊 · 小林：😊"
    application.shutdown()


def test_frozen_application_bootstraps_the_configured_writable_pets_root(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    bundled = tmp_path / "bundled"
    create_sample_pet(bundled / "sample_pet")
    custom_root = tmp_path / "custom-pets"
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(pets_root=str(custom_root)))
    monkeypatch.setattr("petnest.app.bundled_pets_directory", lambda: bundled)
    monkeypatch.setattr("petnest.app.sys.frozen", True, raising=False)

    application = PetNest(settings_manager=settings_manager, enable_tray=False)
    qtbot.addWidget(application.window)

    assert application.pets_root == custom_root
    assert application.package.identifier == "sample_pet"
    assert (custom_root / "sample_pet" / "pet.json").exists()


def test_application_migrates_legacy_animation_override_into_shareable_pet_json(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.path.write_text(json.dumps({
        "schema_version": 5,
        "animation_overrides": {
            "sample_pet": {
                "idle": {"mode": "per_frame", "speed_multiplier": 1.0, "frame_durations_ms": [200, 80, 120, 160]}
            }
        },
    }), encoding="utf-8")
    create_sample_pet(tmp_path / "pets" / "sample_pet")

    application = PetNest(pets_root=tmp_path / "pets", settings_manager=settings_manager, enable_tray=False)
    qtbot.addWidget(application.window)

    saved_package = json.loads((tmp_path / "pets" / "sample_pet" / "pet.json").read_text(encoding="utf-8"))
    saved_settings = json.loads(settings_manager.path.read_text(encoding="utf-8"))

    assert application.package.animations["idle"].frame_durations_ms == (200, 80, 120, 160)
    assert saved_package["animations"]["idle"]["frame_durations_ms"] == [200, 80, 120, 160]
    assert "animation_overrides" not in saved_settings


def test_animation_editor_shows_a_clear_error_when_pet_json_cannot_be_written(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=SettingsManager(tmp_path / "settings.json"), enable_tray=False
    )
    qtbot.addWidget(application.window)

    monkeypatch.setattr(
        application.action_synchronizer,
        "update_frame_durations",
        lambda *_args: (_ for _ in ()).throw(AnimationActionSyncError("访问被拒绝")),
    )

    result = application._save_animation_timelines(application.package, {"idle": (200, 80, 120, 160)})

    assert not result.success
    assert result.message == "无法保存动画时长：访问被拒绝"
    application.shutdown()


def test_reload_current_pet_syncs_new_action_and_notifies_tray(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    package_root = _create_reloadable_pet(tmp_path / "pets" / "reloadable_pet")
    _create_animation_frames(package_root, "sleep", 1)
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=SettingsManager(tmp_path / "settings.json"), enable_tray=True
    )
    qtbot.addWidget(application.window)
    messages: list[tuple[str, str]] = []
    assert application.tray is not None
    application.tray.showMessage = lambda title, message: messages.append((title, message))

    assert application.reload_current_pet() is True

    assert "sleep" in application.package.animations
    assert messages == [("PetNest", "已自动登记：sleep（1 帧）")]


def test_reload_current_pet_notifies_added_actions_in_sync_order(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    package_root = _create_reloadable_pet(tmp_path / "pets" / "reloadable_pet")
    _create_animation_frames(package_root, "sleep", 6)
    _create_animation_frames(package_root, "bored", 2)
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=SettingsManager(tmp_path / "settings.json"), enable_tray=True
    )
    qtbot.addWidget(application.window)
    messages: list[tuple[str, str]] = []
    assert application.tray is not None
    application.tray.showMessage = lambda title, message: messages.append((title, message))

    assert application.reload_current_pet() is True

    assert messages == [("PetNest", "已自动登记：bored（2 帧）、sleep（6 帧）")]


def test_reload_current_pet_without_added_actions_does_not_notify_tray(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    _create_reloadable_pet(tmp_path / "pets" / "reloadable_pet")
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=SettingsManager(tmp_path / "settings.json"), enable_tray=True
    )
    qtbot.addWidget(application.window)
    messages: list[tuple[str, str]] = []
    assert application.tray is not None
    application.tray.showMessage = lambda title, message: messages.append((title, message))

    assert application.reload_current_pet() is True

    assert messages == []


def test_animation_editor_legacy_entry_routes_to_exchange_page(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    package_root = _create_reloadable_pet(tmp_path / "pets" / "reloadable_pet")
    config = json.loads((package_root / "pet.json").read_text(encoding="utf-8"))
    config["animations"]["idle"]["frame_durations_ms"] = [120]
    (package_root / "pet.json").write_text(json.dumps(config), encoding="utf-8")
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=SettingsManager(tmp_path / "settings.json"), enable_tray=False
    )
    qtbot.addWidget(application.window)
    application.show_animation_editor_dialog()

    assert application._pet_action_exchange_dialog is not None
    assert application._pet_action_exchange_dialog.current_page_name() == "编辑动作"
    application._pet_action_exchange_dialog.close()
    application.shutdown()


def test_refresh_pets_syncs_frames_added_to_a_newly_copied_pet_before_discovery(
    qtbot: pytest.QtBot, tmp_path: Path
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=SettingsManager(tmp_path / "settings.json"), enable_tray=False
    )
    qtbot.addWidget(application.window)
    package_root = _create_reloadable_pet(tmp_path / "pets" / "pingan")
    config = json.loads((package_root / "pet.json").read_text(encoding="utf-8"))
    config["id"] = "pingan"
    config["name"] = "平安"
    config["animations"]["idle"]["frame_durations_ms"] = [120]
    (package_root / "pet.json").write_text(json.dumps(config), encoding="utf-8")
    Image.new("RGBA", (16, 16), (1, 0, 0, 255)).save(package_root / "animations" / "idle" / "002.png")

    application.refresh_pets()

    assert {package.identifier for package in application.packages} == {"sample_pet", "pingan"}
    saved = json.loads((package_root / "pet.json").read_text(encoding="utf-8"))
    assert saved["animations"]["idle"]["frame_durations_ms"] == [120, 120]


def test_reload_current_pet_preserves_current_package_when_sync_fails(qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    _create_reloadable_pet(tmp_path / "pets" / "reloadable_pet")
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=SettingsManager(tmp_path / "settings.json"), enable_tray=False
    )
    qtbot.addWidget(application.window)
    previous_package = application.package
    monkeypatch.setattr(
        application.action_synchronizer,
        "sync",
        lambda root: (_ for _ in ()).throw(AnimationActionSyncError(f"cannot sync {root}")),
    )

    assert application.reload_current_pet() is False

    assert application.package is previous_package
    assert application.window.package is previous_package


def test_reload_current_pet_rolls_back_window_and_stays_silent_when_loading_partially_fails(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    package_root = _create_reloadable_pet(tmp_path / "pets" / "reloadable_pet")
    _create_animation_frames(package_root, "sleep", 1)
    config_path = package_root / "pet.json"
    original_config = config_path.read_bytes()
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=SettingsManager(tmp_path / "settings.json"), enable_tray=True
    )
    qtbot.addWidget(application.window)
    application.window.move(123, 234)
    application.window.handle_pet_event(PetEvent("mouse.enter", source="test"))
    application.window.set_paused(True)
    previous_package = application.package
    previous_position = application.window.pos()
    messages: list[tuple[str, str]] = []
    assert application.tray is not None
    application.tray.showMessage = lambda title, message: messages.append((title, message))
    original_load_package = application.window.load_package
    calls = 0

    def partially_failing_load_package(package: object) -> None:
        nonlocal calls
        calls += 1
        original_load_package(package)
        if calls == 1:
            raise RuntimeError("simulated partial load failure")

    monkeypatch.setattr(application.window, "load_package", partially_failing_load_package)

    assert application.reload_current_pet() is False

    assert calls == 2
    assert application.package is previous_package
    assert application.window.package is previous_package
    assert application.window.pos() == previous_position
    assert application.window.current_action == "hover"
    assert application.window.player.current_frame is not None
    assert application.window.player.is_paused
    assert messages == []
    assert config_path.read_bytes() == original_config

    assert application.reload_current_pet() is True

    assert messages == [("PetNest", "已自动登记：sleep（1 帧）")]


def test_reload_current_pet_rolls_back_window_when_position_move_fails(
    qtbot: pytest.QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    package_root = _create_reloadable_pet(tmp_path / "pets" / "reloadable_pet")
    _create_animation_frames(package_root, "sleep", 1)
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=SettingsManager(tmp_path / "settings.json"), enable_tray=False
    )
    qtbot.addWidget(application.window)
    application.window.move(123, 234)
    application.window.handle_pet_event(PetEvent("mouse.enter", source="test"))
    application.window.set_paused(True)
    previous_package = application.package
    previous_position = application.window.pos()
    original_move = application.window.move
    calls = 0

    def move_then_fail(position: object) -> None:
        nonlocal calls
        calls += 1
        original_move(position)
        if calls == 2:
            raise RuntimeError("simulated position failure")

    monkeypatch.setattr(application.window, "move", move_then_fail)

    assert application.reload_current_pet() is False

    # Reload and rollback both restore the visible scale, and set_scale()
    # reclamps the window before the explicit saved-position restore.
    assert calls == 5
    assert application.package is previous_package
    assert application.window.package is previous_package
    assert application.window.pos() == previous_position
    assert application.window.current_action == "hover"
    assert application.window.player.is_paused


def test_application_publishes_system_idle_events_only_on_boundaries(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(system_idle_enabled=True, system_bored_seconds=30, system_sleep_seconds=180))
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    adapter = _IdleAdapter()
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=settings_manager, platform_adapter=adapter, enable_tray=False
    )
    qtbot.addWidget(application.window)
    events: list[str] = []
    application.event_bus.subscribe(lambda event: events.append(event.event_name))

    adapter.idle_seconds = 30
    application._check_system_idle()
    adapter.idle_seconds = 180
    application._check_system_idle()
    adapter.idle_seconds = 1
    application._check_system_idle()

    assert events == ["system.bored", "system.sleep", "system.wake"]


def test_enabling_system_idle_in_settings_starts_monitor_immediately(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(system_idle_enabled=False))
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=settings_manager,
        platform_adapter=_IdleAdapter(), enable_tray=False,
    )
    qtbot.addWidget(application.window)

    application.apply_settings(replace(application.settings, system_idle_enabled=True))

    assert application.system_idle_timer.isActive()


def test_unrelated_settings_change_does_not_republish_current_idle_state(qtbot: pytest.QtBot, tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    del app
    create_sample_pet(tmp_path / "pets" / "sample_pet")
    adapter = _IdleAdapter(30)
    settings_manager = SettingsManager(tmp_path / "settings.json")
    settings_manager.save(Settings(system_idle_enabled=False))
    application = PetNest(
        pets_root=tmp_path / "pets", settings_manager=settings_manager,
        platform_adapter=adapter, enable_tray=False,
    )
    qtbot.addWidget(application.window)
    events: list[str] = []
    application.event_bus.subscribe(lambda event: events.append(event.event_name))
    application.apply_settings(replace(application.settings, system_idle_enabled=True))

    application.apply_settings(replace(application.settings, scale=1.1))

    assert events == ["system.bored"]
