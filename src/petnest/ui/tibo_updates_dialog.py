"""Non-modal reader for Tibo's public X posts and replies."""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime, timedelta, timezone
from math import ceil
from pathlib import Path
from threading import Thread

from PySide6.QtCore import QDateTime, QSize, Qt, QTimer, QTimeZone, QUrl
from PySide6.QtGui import QDesktopServices, QHideEvent, QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QScrollArea, QSizePolicy, QTextEdit, QVBoxLayout, QWidget,
)

from petnest.core import tibo_updates as tibo
from petnest.ui.lucide_icons import lucide_icon
from petnest.ui.theme import FONT_FAMILY


_PAGE_SIZE = 6
_BEIJING = timezone(timedelta(hours=8))
_PACIFIC = QTimeZone(b"America/Los_Angeles")
_CACHE_LIFETIME = timedelta(minutes=10)

_STYLE = """
QDialog, QWidget#posts, QScrollArea, QScrollArea > QWidget {
    background: #0B1210; border: none;
}
QLabel, QPushButton, QComboBox, QLineEdit { font-size: 13px; color: #E1EDE7; }
QLabel { background: transparent; border: none; }
QLabel#title { font-size: 23px; font-weight: 700; }
QLabel#muted { color: #9EB4A8; font-size: 12px; }
QLabel#clock { font: 13px "Menlo", "Consolas", monospace; color: #C0D9CD; }
QLabel#field { color: #8FB3A2; font-weight: 600; font-size: 12px; }
QTextEdit { background: transparent; border: 0; padding: 0; selection-background-color: #23513D; }
QTextEdit#original { color: #F0F6F2; font-size: 14px; }
QTextEdit#translation { color: #C0D6CA; font-size: 14px; }
QFrame#card { background: #111E19; border: 1px solid #264238; border-radius: 12px; }
QFrame#line { background: #263D33; border: none; }
QPushButton, QLineEdit, QComboBox {
    background: #13221C; border: 1px solid #2B493D; border-radius: 7px; padding: 6px 12px;
}
QLineEdit { background: #101B17; selection-background-color: #216347; }
QPushButton:hover, QComboBox:hover, QLineEdit:focus { border-color: #55D8A0; }
QPushButton:pressed { background: #24553F; }
QPushButton:disabled { color: #688477; border-color: #20362B; }
QPushButton#link, QPushButton#fold {
    background: transparent; border: none; color: #60E5AE; padding: 3px 0;
}
QPushButton#fold { color: #9EB4A8; font-size: 12px; }
QPushButton#link:hover, QPushButton#fold:hover { color: #B2FFDE; }
QPushButton#refresh { color: #69EDB4; background: #153528; border-color: #2A684B; font-weight: 600; }
QPushButton#refresh:hover { background: #224C38; }
QPushButton#refresh:disabled { color: #94B7A7; background: #15241F; }
QComboBox { combobox-popup: 0; padding: 6px 8px; }
QComboBox::drop-down { border: none; width: 18px; }
QComboBox QAbstractItemView {
    background: #13221C; color: #E1EDE7; selection-background-color: #23513D;
    selection-color: #FFFFFF; border: 1px solid #38644F; outline: none;
}
QScrollBar:vertical { width: 9px; background: transparent; margin: 0; }
QScrollBar::handle:vertical { background: #365346; border-radius: 4px; min-height: 36px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
"""


def _label(text: str, name: str = "muted") -> QLabel:
    label = QLabel()
    label.setObjectName(name)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    return label


def _button(text: str, name: str = "") -> QPushButton:
    button = QPushButton(text)
    button.setObjectName(name)
    button.setAutoDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    return button


def _link(text: str, url: str) -> QPushButton:
    button = _button(text + " ↗", "link")
    button.setToolTip(url)
    button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(url)))
    return button


class _PostText(QTextEdit):
    """Selectable plain text that wraps even unbroken URLs inside a narrow card."""

    def __init__(self, text: str, name: str) -> None:
        super().__init__()
        self.setObjectName(name)
        self.setReadOnly(True)
        self.setPlainText(text)
        self.document().setDocumentMargin(0)
        # Qt probes multiple widths while deciding whether the outer view needs a scrollbar.
        # Measuring on the live document would leave it wrapped to the last trial width.
        self._measure = self.document().clone(self)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setMinimumHeight(1)

    def heightForWidth(self, width: int) -> int:
        self._measure.setDefaultFont(self.font())
        self._measure.setTextWidth(max(1, width))
        return ceil(self._measure.size().height())


class _PostCard(QFrame):
    def __init__(self, post: tibo.TiboPost) -> None:
        super().__init__()
        self.post = post
        self.setObjectName("card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(17, 15, 17, 15)
        layout.setSpacing(9)
        head = QHBoxLayout()
        head.addWidget(_link("Tibo X", post.url))
        if post.is_reply:
            head.addWidget(_label("回复"))
        head.addStretch()
        stamp = post.published_at.astimezone(_BEIJING)
        head.addWidget(_label(stamp.strftime("%Y-%m-%d  %H:%M")))
        self.toggle = _button("收起全文", "fold")
        self.toggle.setCheckable(True)
        self.toggle.toggled.connect(self._collapse)
        head.setSpacing(10)
        head.addWidget(self.toggle)
        layout.addLayout(head)
        line = QFrame()
        line.setObjectName("line")
        line.setFixedHeight(1)
        layout.addWidget(line)

        self.body = QWidget()
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(6)
        for title, text, name in (
            ("原文", post.original, "original"), ("中文翻译", post.translation, "translation")
        ):
            if not text:
                continue
            if body.count():
                body.addSpacing(6)
            body.addWidget(_label(title, "field"))
            body.addWidget(_PostText(text, name))
        layout.addWidget(self.body)
        preview = post.translation or post.original
        self.preview = _PostText(preview[:90].strip() + ("…" if len(preview) > 90 else ""), "translation")
        self.preview.hide()
        layout.addWidget(self.preview)

    def _collapse(self, collapsed: bool) -> None:
        self.toggle.setText("展开全文" if collapsed else "收起全文")
        self.body.setVisible(not collapsed)
        self.preview.setVisible(collapsed)


_Result = tuple[tibo.TiboFeed | None, bool, str]


def _fetch(path: Path, previous: tibo.TiboFeed | None, results: deque[_Result]) -> None:
    """The worker holds no Qt objects, even if the application exits mid-download."""
    try:
        feed = tibo.fetch_feed(previous, lambda partial: results.append((partial, False, "")))
    except Exception:
        results.append((None, True, "刷新失败，请稍后重试"))
        return
    try:
        tibo.save_cache(path, feed)
    except (OSError, ValueError):
        results.append((feed, True, "本次更新未能保存到本机"))
    else:
        results.append((feed, True, ""))


class TiboUpdatesDialog(QDialog):
    def __init__(self, cache_path: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowTitle("Tibo 动态")
        self.setMinimumSize(580, 430)
        self.resize(QSize(1170, 760).boundedTo(self.screen().availableSize() - QSize(40, 60)))
        self.setStyleSheet("QWidget { font-family: " + FONT_FAMILY + "; }" + _STYLE)
        self._path = cache_path
        self._feed = tibo.load_cache(cache_path)
        self._results: deque[_Result] = deque(maxlen=1)
        self._loading = False
        self._page = 0
        self._columns = 0
        self._matches: tuple[tibo.TiboPost, ...] = ()
        self._cards: list[_PostCard] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 14)
        root.setSpacing(12)
        header = QHBoxLayout()
        header.setSpacing(12)
        header.addWidget(_label("Tibo 动态", "title"))
        header.addWidget(_link("@thsottiaux", tibo.PROFILE_URL + "/with_replies"))
        header.addStretch()
        header.addWidget(_label("Tibo 时间"))
        self.clock = _label("", "clock")
        header.addWidget(self.clock)
        self.refresh_button = _button("刷新", "refresh")
        self.refresh_button.clicked.connect(self.refresh)
        header.addWidget(self.refresh_button)
        root.addLayout(header)

        tools = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索原文或译文")
        self.search.setClearButtonEnabled(True)
        self.search.setMaximumWidth(330)
        self.search.textChanged.connect(self._filter)
        tools.addWidget(self.search, 1)
        self.count = _label("")
        tools.addWidget(self.count)
        tools.addStretch()
        self.previous_button = self._arrow("left", "上一页", -1)
        self.next_button = self._arrow("right", "下一页", 1)
        self.pages = QComboBox()
        self.pages.setAccessibleName("选择页码")
        self.pages.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.pages.setMaxVisibleItems(12)
        self.pages.currentIndexChanged.connect(self._show_page)
        tools.addWidget(self.previous_button)
        tools.addWidget(self.pages)
        tools.addWidget(self.next_button)
        root.addLayout(tools)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        posts = QWidget()
        posts.setObjectName("posts")
        self.grid = QHBoxLayout(posts)
        self._stacks = [QVBoxLayout() for _ in range(3)]
        for stack in self._stacks:
            stack.setSpacing(13)
            self.grid.addLayout(stack)
        self.grid.setContentsMargins(0, 0, 3, 0)
        self.grid.setSpacing(13)
        self.scroll.setWidget(posts)
        root.addWidget(self.scroll, 1)
        self.empty = _label("正在读取公开动态…")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.empty, 1)

        self.status = _label("")
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        links = QHBoxLayout()
        links.setSpacing(12)
        links.addWidget(_link("Data: codex-reset.com", tibo.RESET_URL))
        links.addWidget(_link("Codex Reset News", tibo.NEWS_URL + "tibo"))
        links.addWidget(_link("Codex 雷达站", tibo.TIMELINE_URL))
        links.addStretch()
        links.addWidget(_link("更多历史", "https://tiboreset.com/zh/X-posts"))
        root.addLayout(links)

        self._clock_timer = QTimer(self)
        self._clock_timer.setInterval(1000)
        self._clock_timer.timeout.connect(self._tick)
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(100)
        self._poll_timer.timeout.connect(self._poll)
        self._filter()
        self._status("本机缓存" if self._feed else "")

    def _arrow(self, direction: str, title: str, step: int) -> QPushButton:
        button = _button("")
        button.setIcon(lucide_icon(f"chevron-{direction}", color="#BEEBD6"))
        button.setToolTip(title)
        button.setAccessibleName(title)
        button.clicked.connect(lambda: self._show_page(self._page + step))
        return button

    def _filter(self, *, keep_page: bool = False) -> None:
        query = self.search.text().strip().casefold()
        posts = self._feed.posts if self._feed else ()
        self._matches = tuple(
            p for p in posts if not query or query in p.original.casefold() or query in p.translation.casefold()
        )
        n = len(self._matches)
        self.count.setText((f"找到 {n} 条" if query else f"已收录 {n} 条") + "  ·  北京时间")
        pages = (n + _PAGE_SIZE - 1) // _PAGE_SIZE
        self.pages.blockSignals(True)
        if self.pages.count() != pages:
            self.pages.clear()
            self.pages.addItems([f"{i + 1} / {pages} 页" for i in range(pages)])
        self.pages.blockSignals(False)
        self.pages.setEnabled(bool(n))
        self.scroll.setVisible(bool(n))
        self.empty.setVisible(not n)
        if posts and not n:
            self.empty.setText("未找到匹配的动态，试试其他关键词。")
        self._show_page(min(self._page, pages - 1) if keep_page and pages else 0, keep_position=keep_page)

    def _show_page(self, index: int, *, keep_position: bool = False) -> None:
        self._page = index
        self.pages.blockSignals(True)
        self.pages.setCurrentIndex(index)
        self.pages.blockSignals(False)
        self.previous_button.setEnabled(index > 0)
        self.next_button.setEnabled(index + 1 < self.pages.count())
        start = index * _PAGE_SIZE
        visible = self._matches[start:start + _PAGE_SIZE]
        if visible == tuple(card.post for card in self._cards):
            return
        collapsed = {card.post.post_id for card in self._cards if card.toggle.isChecked()}
        for card in self._cards:
            card.hide()
            card.deleteLater()
        self._cards = [_PostCard(post) for post in visible]
        if keep_position:
            for card in self._cards:
                card.toggle.setChecked(card.post.post_id in collapsed)
        self._layout_cards()
        if not keep_position:
            self.scroll.verticalScrollBar().setValue(0)

    def _column_count(self) -> int:
        return max(1, min(3, (self.width() - 50) // 320))

    def _layout_cards(self) -> None:
        self._columns = self._column_count()
        for i, stack in enumerate(self._stacks):
            while stack.count():
                stack.takeAt(0)
            self.grid.setStretch(i, int(i < self._columns))
        # Fill the shortest column next so long posts don't leave large gaps beside them.
        heights = [0] * self._columns
        width = (self.width() - 60) // self._columns - self.grid.spacing()
        for card in self._cards:
            column = heights.index(min(heights))
            self._stacks[column].addWidget(card)
            card.ensurePolished()
            heights[column] += card.heightForWidth(width) + self.grid.spacing()
        for stack in self._stacks[:self._columns]:
            stack.addStretch()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self._columns != self._column_count():
            self._layout_cards()

    def _tick(self) -> None:
        now = QDateTime.currentDateTimeUtc().toTimeZone(_PACIFIC)
        self.clock.setText(now.toString("MM-dd  HH:mm:ss t"))
        if self._loading:
            return
        if self._feed:
            age = datetime.now(UTC) - self._feed.fetched_at
            cooldown = timedelta(0) <= age < timedelta(minutes=1)
            self.refresh_button.setEnabled(not cooldown)
            self.refresh_button.setToolTip("每分钟可刷新一次" if cooldown else "刷新动态")

    def _status(self, message: str) -> None:
        parts = [message]
        if self._feed:
            parts.append(self._feed.fetched_at.astimezone(_BEIJING).strftime("%m-%d %H:%M 获取"))
            parts.extend(self._feed.warnings)
        parts.append("公开来源可能漏收，图片和视频请打开原帖查看。")
        self.status.setText("  ·  ".join(filter(None, parts)))

    def refresh(self) -> None:
        if self._loading:
            return
        self._loading = True
        self.refresh_button.setEnabled(False)
        self.refresh_button.setText("刷新中")
        self._status("正在同步动态…")
        if not self._feed:
            self.empty.setText("正在读取公开动态…")
        Thread(
            target=_fetch, args=(self._path, self._feed, self._results),
            name="petnest-tibo", daemon=True,
        ).start()
        self._poll_timer.start()

    def _poll(self) -> None:
        if not self._results:
            return
        feed, done, message = self._results.popleft()
        if feed:
            self._feed = feed
            self._filter(keep_page=True)
        if not done:
            self._status("正在同步历史记录…")
            return
        self._loading = False
        self._poll_timer.stop()
        self.refresh_button.setText("刷新")
        self.refresh_button.setEnabled(True)
        self._tick()
        if not self._feed:
            self.empty.setText("暂时无法读取动态，请检查网络后重试。")
        self._status(message)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._tick()
        self._clock_timer.start()
        if self._loading:
            self._poll_timer.start()
        elif not self._feed or not timedelta(0) <= datetime.now(UTC) - self._feed.fetched_at < _CACHE_LIFETIME:
            self.refresh()

    def hideEvent(self, event: QHideEvent) -> None:
        self._clock_timer.stop()
        self._poll_timer.stop()
        super().hideEvent(event)
