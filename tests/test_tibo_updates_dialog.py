from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QLabel, QPlainTextEdit, QPushButton, QTextEdit

from petnest.core import tibo_updates as tibo
from petnest.ui.tibo_updates_dialog import TiboUpdatesDialog


def _feed() -> tibo.TiboFeed:
    now = datetime.now(UTC)
    posts = tuple(
        tibo.TiboPost(str(i), now - timedelta(hours=i), f"Message {i}", f"译文 {i}", is_reply=i == 7)
        for i in range(1, 8)
    )
    return tibo.TiboFeed(now, posts)


def _visible_text(dialog: TiboUpdatesDialog) -> set[str]:
    return {
        widget.text() if isinstance(widget, QLabel) else widget.toPlainText()
        for kind in (QLabel, QTextEdit, QPlainTextEdit)
        for widget in dialog.findChildren(kind)
        if widget.isVisible()
    }


def test_posts_can_be_paged_searched_and_opened_on_x(qtbot, tmp_path, monkeypatch) -> None:
    path = tmp_path / "tibo-updates.json"
    tibo.save_cache(path, _feed())
    fetch = Mock(return_value=_feed())
    monkeypatch.setattr(tibo, "fetch_feed", fetch)
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url.toString()))
    dialog = TiboUpdatesDialog(path)
    qtbot.addWidget(dialog)
    dialog.show()

    assert not dialog.isModal()
    assert dialog.pages.count() == 2
    assert {"Message 1", "译文 1"} <= _visible_text(dialog)
    assert "Message 7" not in _visible_text(dialog)
    dialog.next_button.click()
    qtbot.waitUntil(lambda: {"Message 7", "译文 7", "回复"} <= _visible_text(dialog))
    assert not dialog.next_button.isEnabled()
    link, = [b for b in dialog.findChildren(QPushButton) if b.isVisible() and b.text().startswith("Tibo X")]
    link.click()
    assert opened == ["https://x.com/thsottiaux/status/7"]

    dialog.search.setText("mESSage 3")
    qtbot.waitUntil(lambda: "译文 3" in _visible_text(dialog))
    assert dialog.pages.count() == 1 and not dialog.previous_button.isEnabled()
    dialog.search.setText("译文 5")
    qtbot.waitUntil(lambda: "Message 5" in _visible_text(dialog))
    dialog.search.setText("missing")
    assert dialog.empty.isVisible() and not dialog.pages.isEnabled()
    dialog.search.clear()
    assert dialog.pages.count() == 2
    fetch.assert_not_called()


def test_reopening_during_and_after_fetch_reuses_result(qtbot, tmp_path, monkeypatch) -> None:
    path = tmp_path / "tibo-updates.json"
    feed = _feed()
    fetch = Mock(return_value=feed)
    monkeypatch.setattr(tibo, "fetch_feed", fetch)
    dialog = TiboUpdatesDialog(path)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.close()
    dialog.show()
    qtbot.waitUntil(lambda: "Message 1" in _visible_text(dialog))
    assert tibo.load_cache(path) == feed
    dialog.close()
    dialog.show()
    assert "译文 1" in _visible_text(dialog)
    fetch.assert_called_once()


def test_failed_refresh_keeps_cached_posts_readable(qtbot, tmp_path, monkeypatch) -> None:
    path = tmp_path / "tibo-updates.json"
    stale = tibo.TiboFeed(datetime.now(UTC) - timedelta(days=1), _feed().posts)
    tibo.save_cache(path, stale)
    monkeypatch.setattr(tibo, "fetch_feed", Mock(side_effect=OSError("offline")))
    dialog = TiboUpdatesDialog(path)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitUntil(lambda: "失败" in dialog.status.text())
    assert dialog.refresh_button.isEnabled()
    assert {"Message 1", "译文 1"} <= _visible_text(dialog)
    assert tibo.load_cache(path) == stale


def test_long_posts_wrap_and_can_be_collapsed_without_losing_text(qtbot, tmp_path) -> None:
    path = tmp_path / "tibo-updates.json"
    text = "Long " + "x" * 250 + "\n<b>show literally</b>"
    now = datetime.now(UTC)
    post = tibo.TiboPost("1234", now, text, "中文翻译")
    tibo.save_cache(path, tibo.TiboFeed(now, (post,)))
    dialog = TiboUpdatesDialog(path)
    qtbot.addWidget(dialog)
    dialog.show()
    original = dialog.findChild(QTextEdit, "original")
    toggle = dialog.findChild(QPushButton, "fold")
    for width in (1170, 780, 580):
        dialog.resize(width, 510)
        qtbot.waitUntil(lambda: original.isVisible() and original.verticalScrollBar().maximum() == 0)
        assert not dialog.scroll.horizontalScrollBar().maximum()
        assert original.toPlainText() == text
    toggle.click()
    assert not original.isVisible()
    toggle.click()
    assert original.isVisible() and original.toPlainText() == text
