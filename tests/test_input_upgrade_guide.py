"""Use legacy profile data and a simulated helper, never the user's permissions."""

import json
from dataclasses import replace

import pytest
from PySide6.QtCore import Qt

from petnest.models.settings import Settings
from petnest.platforms import macos_input
from tests.test_pet_action_exchange_app import _application


def test_only_existing_typing_preferences_need_a_migration():
    assert not Settings().macos_input_guide_pending
    assert not Settings.from_dict({}).macos_input_guide_pending
    assert not Settings.from_dict(
        {"keyboard_working_enabled": False}
    ).macos_input_guide_pending
    assert Settings.from_dict(
        {"keyboard_working_enabled": True}
    ).macos_input_guide_pending
    inactive = {"pet_preferences": {"keyboard_cat": {"keys": True}}}
    assert Settings.from_dict(inactive).macos_input_guide_pending
    # Enabling the feature in the new app doesn't make a new user a legacy user.
    saved = Settings(keyboard_working_enabled=True).to_dict()
    assert not Settings.from_dict(saved).macos_input_guide_pending


@pytest.fixture
def upgraded(qtbot, tmp_path, monkeypatch):
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "schema_version": Settings.SCHEMA_VERSION,
                "keyboard_working_enabled": True,
            }
        )
    )
    app = _application(tmp_path, qtbot)
    app.keyboard_permission_timer.stop()
    app.keyboard_activity_monitor = macos_input.InstalledInputMonitor()
    monkeypatch.setattr(
        app.keyboard_activity_monitor,
        "request_permission",
        lambda: pytest.fail("the guide must never request consent automatically"),
    )
    app.window.show()
    yield app
    if app._pet_action_exchange_dialog is not None:
        app._pet_action_exchange_dialog.close()
    app.shutdown()


def test_guide_only_after_definitive_denial_and_visible_pet(upgraded, qtbot):
    app = upgraded
    for status in (macos_input.PENDING, macos_input.FAILED, macos_input.INVALID):
        app.keyboard_activity_monitor.status_message = status
        app._poll_keyboard_permission()
        assert app.window.input_guide is None
        assert app.settings.macos_input_guide_pending
    app.window.hide()
    app.keyboard_activity_monitor.status_message = macos_input.DENIED
    app._poll_keyboard_permission()
    assert app.window.input_guide is None
    app.window.show()
    app._poll_keyboard_permission()
    guide = app.window.input_guide
    assert guide.isVisible()
    assert "PetNest Input" in guide.message_label.text()
    assert not app.settings_manager.load().macos_input_guide_pending
    app._poll_keyboard_permission()
    assert app.window.input_guide is guide
    qtbot.mouseClick(guide.message_label, Qt.MouseButton.LeftButton)
    assert app.window.input_guide is None
    dialog = app._pet_action_exchange_dialog
    assert dialog.current_page_name() == "我的宠物"
    page = dialog.my_pets_page
    assert page.selected_package().identifier == app.package.identifier
    qtbot.waitUntil(
        lambda: (
            page.detail_scroll.viewport()
            .rect()
            .contains(
                page.input_card.mapTo(
                    page.detail_scroll.viewport(), page.input_card.rect().center()
                )
            )
        )
    )
    app._poll_keyboard_permission()
    assert app.window.input_guide is None


@pytest.mark.parametrize("action", ["dismiss", "connected", "disabled"])
def test_guide_clears_without_repeating(upgraded, action):
    app = upgraded
    app.keyboard_activity_monitor.status_message = macos_input.DENIED
    app._poll_keyboard_permission()
    assert app.window.input_guide.isVisible()
    if action == "dismiss":
        app.window.input_guide.close_button.click()
    elif action == "connected":
        app.keyboard_activity_monitor.status_message = macos_input.READY
    else:
        app.apply_settings(replace(app.settings, keyboard_working_enabled=False))
    app._poll_keyboard_permission()
    assert app.window.input_guide is None
    assert app._pet_action_exchange_dialog is None
    assert not app.settings_manager.load().macos_input_guide_pending


def test_connected_upgrade_never_prompts_on_later_revocation(upgraded):
    app = upgraded
    for status in (macos_input.READY, macos_input.DENIED):
        app.keyboard_activity_monitor.status_message = status
        app._poll_keyboard_permission()
        assert app.window.input_guide is None
    assert not app.settings_manager.load().macos_input_guide_pending


def test_stale_settings_cannot_reopen_upgrade_notice(upgraded):
    app = upgraded
    snapshot = app.settings
    app.keyboard_activity_monitor.status_message = macos_input.DENIED
    app._poll_keyboard_permission()
    app.window.input_guide.close_button.click()
    app.apply_settings(snapshot)
    app._poll_keyboard_permission()
    assert app.window.input_guide is None
    assert not app.settings_manager.load().macos_input_guide_pending


def test_source_monitor_without_helper_does_not_consume_guide(upgraded):
    from types import SimpleNamespace

    app = upgraded
    app.keyboard_activity_monitor = SimpleNamespace(
        status_message="需要允许 PetNest 的输入监控"
    )
    app._poll_keyboard_permission()
    assert app.window.input_guide is None
    assert app.settings.macos_input_guide_pending
