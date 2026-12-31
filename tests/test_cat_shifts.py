"""Keyboard cat integration on the desktop, in the pet library and in the macOS Dock."""

import shutil
import sys
from dataclasses import replace
from pathlib import Path
from time import monotonic

import pytest
from PySide6.QtCore import QPoint, QTimer
from PySide6.QtWidgets import QApplication

from petnest.core.cat_shifts import (
    DEFAULT_MEMBERS,
    SHIFT_SECONDS,
    Roster,
)
from petnest.core.settings_manager import SettingsManager
from petnest.models.settings import Settings
from petnest.ui.cat_shift_controls import RosterDialog
from petnest.ui.cat_shift_scene import sitting

BLACK, LATTE, ORANGE = DEFAULT_MEMBERS


@pytest.fixture
def pet_app(qtbot, tmp_path):
    from petnest.app import PetNest
    from petnest.platforms.keyboard import UnsupportedKeyboardActivityMonitor
    from tools.create_sample_pet import create_sample_pet

    pets = tmp_path / "pets"
    create_sample_pet(pets / "sample_pet")
    shutil.copytree(Path(__file__).resolve().parents[1] / "pets/keyboard_cat", pets / "keyboard_cat")
    manager = SettingsManager(tmp_path / "settings.json")
    manager.save(
        Settings(
            current_pet_id="keyboard_cat", work_countdown_enabled=False, keyboard_working_enabled=False
        )
    )
    app = PetNest(
        pets_root=pets,
        settings_manager=manager,
        enable_tray=False,
        keyboard_activity_monitor=UnsupportedKeyboardActivityMonitor("test"),
    )
    # Stop the app before Qt closes the window and deletes its child tools.
    qtbot.addWidget(app.window, before_close_func=lambda _: app.shutdown())
    app.window.show()
    return app


@pytest.mark.parametrize("scale", [0.7, 1.0, 1.5])
def test_shift_mask_is_ready_before_window_paints(pet_app, scale):
    window = pet_app.window
    window.set_scale(scale)
    window.set_countdown_text("01:23:45")
    pet_app._change_partner(LATTE)
    window.set_paused(True)
    shift = window.cat_shift
    for t in (1.52, 1.68, 1.85, 2.25, 3.85, 5.52, 6.25, 7.62, 8.27, 9.05, 9.5):
        shift.started = shift.paused_at - t
        window._set_current_frame()
        # A grab triggers paintEvent. Updating the mask there is already
        # too late for Qt's window clip on this frame.
        before = window.mask()
        assert before.contains(window._countdown_rect().center())
        assert not before.contains(QPoint(0, 0))
        window.grab()
        assert before == window.mask(), t


def test_desktop_menu_animation_pause_skip_and_switch(pet_app):
    app = pet_app
    window = app.window
    app._sync_pet_context_menu()
    assert app.partner_menu.menuAction().isVisible()
    app._populate_partners()
    actions = app.partner_menu.actions()
    assert "✓" in actions[0].text() and not actions[0].isEnabled()
    assert not next(a for a in actions if a.text() == "随机换一只").isCheckable()
    actions[2].trigger()
    assert window.cat_shift
    assert Roster(app.settings_manager.load().pet_preferences["keyboard_cat"]).current == ORANGE
    window.cat_shift.started = monotonic() - 3.84
    window.set_paused(True)
    window._set_current_frame()
    window.grab()
    assert window.is_opaque_at(135, 48) and window.mask().contains(QPoint(135, 48))
    assert not window.is_opaque_at(1, 1) and not window.mask().contains(QPoint(1, 1))
    window.set_paused(False)
    app._populate_partners()
    assert app.partner_menu.actions()[0].text() == "跳过动画"
    app.partner_menu.actions()[0].trigger()
    assert not window.cat_shift
    app._change_partner(LATTE)
    assert window.cat_shift
    assert app.switch_pet("sample_pet")
    assert not window.cat_shift and not window.shift_timer.isActive()
    assert not app.partner_menu.menuAction().isVisible() and not app.partner_separator.isVisible()
    assert app.switch_pet("keyboard_cat")
    assert window.cat_preferences["coat"] == "siamese" and not window.cat_shift


@pytest.mark.parametrize("on_desktop", [True, False])
@pytest.mark.parametrize("greeting", ["MEOW", "LOVE U"])
def test_library_keeps_whole_greeting_visible(pet_app, monkeypatch, on_desktop, greeting):
    if not on_desktop:
        assert pet_app.switch_pet("sample_pet")
    pet_app.show_pet_action_exchange_dialog()
    dialog = pet_app._pet_action_exchange_dialog
    page = dialog.my_pets_page
    page.focus_shift_settings("keyboard_cat")
    page._choose_partner(LATTE)
    shift = pet_app.window.cat_shift if on_desktop else page._preview_shift
    shift.greeting = greeting
    now = monotonic()
    shift.started = now - 9.45
    monkeypatch.setattr("petnest.ui.my_pets_page.monotonic", lambda: now)
    if on_desktop:
        shift.set_paused(True, now)
        pet_app.window._set_current_frame()
    page._draw_preview()
    assert page.change_button.text() == "跳过动画"
    for badge in sitting(9.45, False, greeting).floatingKeycaps:
        x, y = round(badge.position.x), round(badge.position.y)
        assert page.preview._source.contains(QPoint(x, y - 12))
        assert page.preview._pixmap.toImage().pixelColor(x, y).alpha() > 128
    page.change_button.click()
    assert page.preview._source.top() == 50
    assert page._preview_shift is None and pet_app.window.cat_shift is None
    if not on_desktop:
        assert pet_app.package.identifier == "sample_pet"
    dialog.close()


def test_saving_open_settings_preserves_latest_partner_and_roster(pet_app):
    pet_app.show_settings_dialog()
    dialog = pet_app._settings_center_dialog
    raw = pet_app._pet_preferences("keyboard_cat")
    raw["shift"] = {"members": [BLACK, LATTE], "animate": False}
    pet_app._save_pet_preferences("keyboard_cat", raw)
    pet_app._change_partner(LATTE)
    dialog.accept()
    roster = Roster(pet_app.settings_manager.load().pet_preferences["keyboard_cat"])
    assert roster.current == LATTE
    assert roster.plan.members == (BLACK, LATTE)
    assert not roster.plan.animate
    assert pet_app.window.cat_preferences["coat"] == "siamese"


def test_shift_settings_route_automatic_and_input(pet_app, qtbot):
    app = pet_app
    app._populate_partners()
    app.partner_menu.actions()[-1].trigger()
    dialog = app._pet_action_exchange_dialog
    page = dialog.my_pets_page
    panel = page.shifts
    qtbot.wait(20)
    assert panel.isVisible() and not panel.auto.isChecked()
    assert not page.detail_scroll.horizontalScrollBar().maximum()

    def choose():
        picker = QApplication.activeModalWidget()
        assert isinstance(picker, RosterDialog)
        picker.tiles[ORANGE].click()
        picker.tiles[LATTE].click()
        assert not picker.done_button.isEnabled()
        picker.tiles["三花布丁"].click()
        picker.done_button.click()

    QTimer.singleShot(30, choose)
    panel.manage()
    assert panel.roster.plan.members == (BLACK, "三花布丁")
    panel.auto.click()
    panel.interval.button(3).click()
    panel.custom.setValue(7)
    panel.order.button(1).click()
    window = app.window
    assert window.shift_plan.shuffle and window.shift_timer.interval() == 420000
    app._populate_partners()
    assert "7 分钟 · 随机" in app.partner_menu.actions()[-2].text()
    window.cat_key_event("A", True)
    app._automatic_shift()
    assert not window.cat_shift and window.shift_timer.interval() == 500
    window.cat_key_event("A", False)
    app._automatic_shift()
    assert not window.cat_shift
    window.last_typing -= 4
    app._automatic_shift()
    assert window.cat_shift and not window.shift_timer.isActive()
    assert page.coat.currentData() == "calico"
    assert page.change_button.text() == "跳过动画"
    page.change_button.click()
    assert not window.cat_shift and window.shift_timer.interval() == 420000
    page.random_button.click()
    assert window.cat_shift and window.cat_preferences["coat"] == "black"
    window.cat_key_event("Q", True)
    assert not window.cat_shift and "Q" in window.cat_state.keys
    window.cat_key_event("Q", False)
    page._draw_preview()
    panel.animation.click()
    panel.members.itemAt(1).widget().click()
    assert not window.cat_shift and window.cat_preferences["coat"] == "calico"
    assert window.shift_timer.isActive()
    panel.auto.click()
    assert not window.shift_timer.isActive()
    page.cat_tabs.button(0).click()
    page.coat.buttons[1].click()
    assert not window.cat_shift
    dialog.close()


def test_natural_finish_and_paused_time(pet_app):
    window = pet_app.window
    raw = pet_app._pet_preferences("keyboard_cat")
    raw["shift"] = {"members": list(DEFAULT_MEMBERS), "minutes": 2, "automatic": True}
    pet_app._save_pet_preferences("keyboard_cat", raw)
    pet_app._change_partner(ORANGE)
    shift = window.cat_shift
    window.set_paused(True)
    assert shift.elapsed(monotonic()) == shift.elapsed(monotonic() + 25)
    window.set_paused(False)
    shift.started -= SHIFT_SECONDS + 1
    window._set_current_frame()
    assert window.cat_shift is None
    assert window.shift_timer.isActive() and window.shift_timer.interval() == 120_000
    assert Roster(pet_app.settings_manager.load().pet_preferences["keyboard_cat"]).current == ORANGE
    assert pet_app.switch_pet("sample_pet")
    assert not window.shift_timer.isActive()


def test_dock_action_only_for_macos_keyboard_cat(pet_app):
    app = pet_app
    if sys.platform != "darwin":
        assert app.dock_action is None
        return
    assert app.dock_action.isVisible()
    assert app.switch_pet("sample_pet")
    assert not app.dock_action.isVisible()
    assert app.switch_pet("keyboard_cat")
    assert app.dock_action.isVisible()


@pytest.fixture
def docked_cat(pet_app, monkeypatch):
    if sys.platform != "darwin":
        pytest.skip("macOS Dock")

    class Tile:
        def __init__(self, restore):
            self.restore = restore
            self.frames = []
            self.closed = False

        def display(self, image, shift_time):
            self.frames.append((image, shift_time))

        def close(self):
            self.closed = True

    monkeypatch.setattr("petnest.app.MacDockTile", Tile)
    app = pet_app
    app.window.move(125, 137)
    position = app.window.pos()
    app.dock_action.trigger()
    assert not app.window.isVisible()
    assert app._dock_tile.frames
    return app, app._dock_tile, position


def test_dock_keeps_physical_keys_and_restores_in_place(docked_cat, qtbot):
    app, tile, position = docked_cat
    window = app.window
    generation = app._physical_key_generation
    app._keyboard_activity_relay.key_event.emit(generation, "X", True)
    assert not window.cat_state.keys  # The user has keyboard interaction off.
    app.settings = replace(app.settings, keyboard_working_enabled=True)
    for key in ("K", "S", "MouseLeft"):
        app._keyboard_activity_relay.key_event.emit(generation, key, True)
    qtbot.waitUntil(lambda: window.cat_state.motion.keys == ["K", "S"])
    motion = window.cat_state.motion
    assert motion.leftMouse and motion.keyGlow.keys() >= {"K", "S"}
    assert [badge.label for badge in motion.floatingKeycaps] == ["K", "S"]
    assert tile.frames[-1][0] == window._cat_image
    tile.restore()
    assert tile.closed and app._dock_tile is None
    assert window.isVisible() and window.pos() == position and not window.mask().isEmpty()
    assert window.cat_state.motion is motion
    app._keyboard_activity_relay.key_event.emit(generation, "reset", False)
    qtbot.waitUntil(lambda: not motion.keys and not motion.leftMouse)


def _opacity(image):
    from PySide6.QtGui import QImage

    alpha = image.convertToFormat(QImage.Format.Format_Alpha8)
    return sum(alpha.constBits())


def test_dock_keeps_mouse_and_outer_keycaps_in_frame():
    from petnest.core.keyboard_cat import CatState
    from petnest.platforms.macos_dock import dock_frame
    from petnest.ui.keyboard_cat_renderer import render_cat

    state = CatState()
    # The sixth key in a burst drifts furthest to the right.
    for key in ("Back", "Right", "K", "S", "Enter", "Esc"):
        state.key_event(key, True)
    for _ in range(15):
        frame = render_cat(state, {}, dt=1 / 30)
        cropped = dock_frame(frame, None)
        assert _opacity(cropped) == _opacity(frame)


def test_dock_shift_and_return_via_tray(docked_cat):
    from petnest.platforms.macos_dock import dock_frame

    app, tile, _ = docked_cat
    window = app.window
    assert dock_frame(*tile.frames[-1]).size().toTuple() == (280, 280)
    window.shift_plan = replace(window.shift_plan, automatic=True)
    app._automatic_shift()
    assert window.cat_shift
    window.cat_shift.started = monotonic() - 3.84
    window._set_current_frame()
    wide = dock_frame(*tile.frames[-1])
    assert wide.size().toTuple() == (360, 360)
    assert wide.copy(0, 20, 360, 320) == window._cat_image
    window.cat_shift.started = monotonic() - 9.45
    window._set_current_frame()
    assert _opacity(dock_frame(*tile.frames[-1])) == _opacity(window._cat_image)
    app._set_pet_visibility(True)
    assert tile.closed and window.cat_shift and window.isVisible()


def test_dock_paused_cat_can_be_revealed_without_resuming(docked_cat):
    app, first, position = docked_cat
    first.restore()
    app.window.set_paused(True)
    app.dock_action.trigger()
    tile = app._dock_tile
    assert tile.frames and not app.window.animation_timer.isActive()
    app.reveal()
    assert tile.closed and app.window.pos() == position
    assert app.window.isVisible() and app.window.player.is_paused


def test_dock_restore_handles_disconnected_screen(docked_cat):
    app, tile, _ = docked_cat
    # Simulate a change to the display layout while the desktop cat is hidden.
    app.window.move(-30000, -30000)
    tile.restore()
    assert any(
        screen.availableGeometry().contains(app.window.geometry().center())
        for screen in QApplication.screens()
    )


def test_dock_cleanup_switch_failure_and_shutdown(docked_cat, monkeypatch):
    app, tile, _ = docked_cat
    assert app.switch_pet("sample_pet")
    assert tile.closed and app.window.isVisible()
    assert app.switch_pet("keyboard_cat")
    app.dock_action.trigger()
    failed = app._dock_tile

    def fail(*args):
        raise RuntimeError("Dock unavailable")

    monkeypatch.setattr(failed, "display", fail)
    app.window._set_current_frame()
    assert failed.closed and app.window.isVisible()
    app.dock_action.trigger()
    last = app._dock_tile
    app.shutdown()
    assert last.closed and app._dock_tile is None


def test_dock_zone_excludes_menu_bar_and_corners():
    from PySide6.QtCore import QRect

    from petnest.ui.dock_snap import dock_zone

    screen = QRect(-1920, 40, 1920, 1080)
    desktop = screen.adjusted(0, 30, 0, 0)
    assert dock_zone(screen, desktop).isEmpty()
    for work, target in (
        (desktop.adjusted(0, 0, 0, -88), QPoint(-950, 1030)),
        (desktop.adjusted(64, 0, 0, 0), QPoint(-1900, 540)),
        (desktop.adjusted(0, 0, -1, 0), QPoint(-2, 540)),
    ):
        zone = dock_zone(screen, work)
        assert zone.contains(target)
        assert not zone.contains(screen.bottomLeft())
        assert not zone.contains(screen.bottomRight())
        assert not zone.contains(screen.center())


def test_dock_hint_paints_its_own_background(qtbot):
    from PySide6.QtWidgets import QWidget

    from petnest.ui.dock_snap import DockHint

    parent = QWidget()
    qtbot.addWidget(parent)
    hint = DockHint(parent)
    image = hint.grab().toImage()
    # On a translucent top-level label Qt can omit the stylesheet background.
    assert image.pixelColor(0, 0).alpha() == 0
    assert image.pixelColor(image.width() // 2, image.height() // 4).alpha() >= 220
    # Only the centered tip extends below the rounded label.
    y = round(33 * image.devicePixelRatio())
    assert image.pixelColor(image.width() // 2, y).alpha() >= 220
    assert image.pixelColor(image.width() // 4, y).alpha() < 80


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Dock")
def test_drag_dwell_cancel_and_restore(pet_app, qtbot, monkeypatch):
    from PySide6.QtCore import QEvent, QRect, Qt
    from PySide6.QtGui import QMouseEvent

    window = pet_app.window
    window.move(125, 137)
    saved = []
    window._position_saved = saved.append
    zone = QRect(250, 520, 300, 40)
    monkeypatch.setattr("petnest.ui.dock_snap.dock_zone", lambda *_: zone)
    calls = []
    window.dock_requested.disconnect(pet_app._move_to_dock)
    window.dock_requested.connect(lambda: calls.append(window.pos()))

    def mouse(kind, point):
        button = Qt.NoButton if kind == QEvent.MouseMove else Qt.LeftButton
        held = Qt.NoButton if kind == QEvent.MouseButtonRelease else Qt.LeftButton
        event = QMouseEvent(
            kind, window.mapFromGlobal(point).toPointF(), point.toPointF(), button, held, Qt.NoModifier
        )
        QApplication.sendEvent(window, event)

    def drag():
        window.move(125, 137)
        mouse(QEvent.MouseButtonPress, window.mapToGlobal(window.rect().center()))
        mouse(QEvent.MouseMove, zone.center())
        return window._dock_snap

    snap = drag()
    mouse(QEvent.MouseButtonRelease, zone.center())
    assert not calls and len(saved) == 1
    assert not snap._dwell.isActive()
    drag()
    qtbot.waitUntil(lambda: snap.scale < 1)
    assert snap._hint.geometry().bottom() < window.y() + window.height() // 4
    mouse(QEvent.MouseMove, QPoint(350, 400))
    assert snap.scale == 1 and not snap._hint.isVisible()
    mouse(QEvent.MouseButtonRelease, QPoint(350, 400))
    assert not calls and len(saved) == 2
    drag()
    qtbot.waitUntil(snap._hint.isVisible)
    mouse(QEvent.MouseButtonRelease, zone.center())
    assert calls == [QPoint(125, 137)] and len(saved) == 2
    assert not snap._hint.isVisible() and snap.scale == 1
    drag()
    window.hide()
    assert not snap._dwell.isActive()
