"""User-visible library selection, permission guidance and layout regressions."""

from itertools import pairwise
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, Qt

from petnest.core.package_loader import PackageLoader
from petnest.ui.pet_action_exchange_dialog import PetActionExchangeDialog


@pytest.fixture
def library(qtbot, tmp_path):
    cat = PackageLoader().load(
        Path(__file__).resolve().parents[1] / "pets/keyboard_cat"
    )
    saved = {"keys": True, "coat": "black", "keyboard": "cream"}
    status = ["监听正常"]
    dialog = PetActionExchangeDialog(
        [cat],
        tmp_path,
        current_pet_id=cat.identifier,
        preferences=lambda _: dict(saved),
        save_preferences=lambda _, value: saved.update(value),
        input_status=lambda: status[0],
    )
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.wait(10)
    return dialog, saved, status


def test_visual_choices_apply_without_switching_pet(library, qtbot):
    dialog, saved, _ = library
    page = dialog.my_pets_page
    before = page.preview._pixmap.toImage()
    qtbot.mouseClick(page.coat.buttons[1], Qt.MouseButton.LeftButton)
    qtbot.mouseClick(page.keyboard.buttons[1], Qt.MouseButton.LeftButton)
    assert saved["coat"] == "siamese"
    assert saved["keyboard"] == "dark"
    assert page.preview._pixmap.toImage() != before
    assert not page.footer_state().primary_enabled
    assert sum(b.isChecked() for b in page.coat.buttons) == 1
    assert all(not b.icon().isNull() for b in page.keyboard.buttons)


def test_permission_guidance_changes_with_actual_state(library):
    dialog, _, status = library
    page = dialog.my_pets_page
    assert "已连接" in page.permission_status.text()
    assert page.permission_button.isHidden() and page.retry_button.isHidden()
    page.keys.setChecked(False)
    assert "已关闭" in page.permission_status.text()
    status[0] = "需要允许 PetNest 的输入监控"
    page.keys.setChecked(True)
    if __import__("sys").platform == "darwin":
        assert not page.permission_button.isHidden()
        assert "输入监控" in page.input_explanation.text()
    page._current_id = "another-pet"
    page._sync_status()
    assert "使用这只宠物后生效" == page.permission_status.text()
    assert page.permission_button.isHidden() and page.retry_button.isHidden()


@pytest.mark.parametrize("size", [(1220, 760), (1180, 680)])
def test_preview_and_controls_never_overlap_in_permission_flow(library, qtbot, size):
    dialog, _, status = library
    page = dialog.my_pets_page
    status[0] = "需要允许 PetNest 的输入监控"
    page._sync_status()
    dialog.resize(*size)
    qtbot.wait(10)
    cards = [page.preview_card, page.outfit, page.interaction_card, page.input_card]
    for index, card in enumerate(cards):
        assert page.detail.rect().contains(card.geometry())
        for other in cards[index + 1 :]:
            assert not card.geometry().intersects(other.geometry())
    for widget in (
        page.preview,
        page.scale,
        page.permission_status,
        page.permission_button,
        page.retry_button,
        page.privacy,
    ):
        rect = widget.rect().translated(widget.mapTo(widget.parentWidget(), QPoint()))
        assert widget.parentWidget().rect().contains(rect)
    assert page.detail_scroll.horizontalScrollBar().maximum() == 0
    # Content below the viewport remains reachable instead of being clipped.
    page.detail_scroll.ensureWidgetVisible(page.privacy)
    qtbot.wait(10)
    viewport = page.detail_scroll.viewport()
    assert viewport.rect().contains(
        page.privacy.mapTo(viewport, page.privacy.rect().center())
    )


@pytest.mark.parametrize("size", [(1180, 680), (1220, 760)])
def test_pet_list_rows_fit_long_names_before_show_and_after_refresh(
    library, qtbot, size
):
    from dataclasses import replace

    dialog, _, _ = library
    page = dialog.my_pets_page
    cat = page.selected_package()
    long_name = "奶茶小猫的超长名字" * 20
    pets = [
        cat,
        replace(cat, identifier="second", name="水豚噜噜-表情包版"),
        replace(cat, identifier="long", name=long_name),
    ]
    dialog.hide()
    dialog.resize(*size)
    page.refresh_packages(pets, cat.identifier)
    dialog.show()
    listing = page.pet_list
    for row in (0, 2, 1):
        listing.setCurrentRow(row)
        qtbot.wait(10)
        rects = [listing.visualItemRect(listing.item(i)) for i in range(3)]
        for rect in rects:
            assert rect.height() >= 2 * listing.fontMetrics().height() + 24
            assert listing.viewport().rect().contains(rect)
        assert not any(a.intersects(b) for a, b in pairwise(rects))
        assert listing.horizontalScrollBar().maximum() == 0
        assert page.detail_scroll.horizontalScrollBar().maximum() == 0
        if row == 2:
            assert listing.item(2).toolTip() == page.title.toolTip() == long_name
            assert page.title.text().endswith("…")
        page.refresh_packages(pets, cat.identifier)


@pytest.fixture
def permission_page(library, monkeypatch, tmp_path):
    import sys

    from petnest.platforms.macos_input import DENIED, NAME, InstalledInputMonitor

    dialog, _, status = library
    page = dialog.my_pets_page
    monkeypatch.setattr(sys, "platform", "darwin")
    path = tmp_path / "Input" / "v1" / NAME
    binary = path / "Contents/MacOS/PetNestInput"
    binary.parent.mkdir(parents=True)
    binary.touch()
    monkeypatch.setattr(
        InstalledInputMonitor, "authorization_target", staticmethod(lambda: path)
    )
    requests = []
    monkeypatch.setattr(page, "_request_permission", lambda: requests.append("open"))
    status[0] = DENIED
    page.focus_input_card(page.selected_package().identifier)
    return page, status, requests, path


def test_input_helper_permission_names_component(permission_page, qtbot):
    from petnest.platforms.macos_input import FAILED, PENDING, READY

    page, status, requests, _ = permission_page
    qtbot.wait(20)
    assert page.input_card.property("needsInput")
    assert "PetNest Input" in page.permission_status.text()
    assert "旧版" in page.input_explanation.text()
    assert "不用点" in page.input_explanation.text()
    assert page.detail_scroll.horizontalScrollBar().maximum() == 0
    assert page.permission_button.isVisible()
    assert page.locate_button.isHidden() and page.retry_button.isHidden()
    assert page.window().focusWidget() is page.permission_button
    viewport = page.detail_scroll.viewport()
    assert viewport.rect().contains(
        page.permission_button.rect().translated(
            page.permission_button.mapTo(viewport, QPoint())
        )
    )
    assert not requests and page.input_guide is None
    page.permission_button.click()
    guide = page.input_guide
    assert requests == ["open"]
    assert guide.isVisible() and guide.tile.isVisible()
    assert guide.copy_button.isHidden() and "退出并重新打开" in guide.note.text()
    guide.fallback.click()
    assert guide.copy_button.isVisible() and "⇧⌘G" in guide.steps.text()
    guide.close()
    page.permission_button.click()
    assert page.input_guide is guide and guide.copy_button.isHidden()
    status[0] = PENDING
    page._sync_status()
    assert guide.isVisible() and page.retry_button.isHidden()
    for value in (READY, FAILED):
        status[0] = value
        page._sync_status()
        assert guide.isHidden()
        assert not page.input_card.property("needsInput")
        assert page.permission_button.isHidden() and page.locate_button.isHidden()
        assert page.retry_button.isVisible() == (value == FAILED)


def test_input_drag_offers_only_installed_app(permission_page, qtbot, monkeypatch):
    from petnest.ui import input_permission_guide

    page, _, _, target = permission_page
    page.permission_button.click()
    tile = page.input_guide.tile
    drags = []

    class TestDrag(input_permission_guide.QDrag):
        def exec(self, action):
            drags.append((action, [Path(u.toLocalFile()) for u in self.mimeData().urls()]))

    monkeypatch.setattr(input_permission_guide, "QDrag", TestDrag)
    qtbot.mousePress(tile, Qt.MouseButton.LeftButton, pos=QPoint(5, 5))
    qtbot.mouseMove(tile, QPoint(7, 5))
    assert not drags
    qtbot.mouseMove(tile, QPoint(60, 10))
    qtbot.mouseRelease(tile, Qt.MouseButton.LeftButton)
    assert drags == [(Qt.DropAction.CopyAction, [target])]


def test_missing_helper_never_opens_an_empty_authorization_flow(permission_page):
    page, _, requests, target = permission_page
    (target / "Contents/MacOS/PetNestInput").unlink()
    page.permission_button.click()
    guide = page.input_guide
    assert guide.missing.isVisible()
    assert guide.tile.isHidden() and guide.fallback.isHidden()
    assert not requests


def test_windows_never_displays_mac_guide(library, monkeypatch):
    from types import SimpleNamespace

    from petnest.ui import my_pets_page

    monkeypatch.setattr(my_pets_page, "sys", SimpleNamespace(platform="win32"))
    dialog, _, status = library
    page = dialog.my_pets_page
    status[0] = "无法安装 Windows 键盘监听"
    page._sync_status()
    assert page.retry_button.isVisible()
    assert page.permission_button.isHidden() and page.locate_button.isHidden()
    assert page.input_guide is None


@pytest.mark.parametrize("event", ["disable", "leave", "close", "select"])
def test_guide_dismisses_when_no_longer_relevant(permission_page, event):
    from dataclasses import replace

    page, _, _, _ = permission_page
    cat = page.selected_package()
    page.refresh_packages([cat, replace(cat, identifier="other")], cat.identifier)
    page.permission_button.click()
    assert page.input_guide.isVisible()
    if event == "disable":
        page.keys.setChecked(False)
    elif event == "leave":
        page.deactivate()
    elif event == "close":
        page.window().close()
    else:
        page.pet_list.setCurrentRow(1)
    assert page.input_guide.isHidden()
