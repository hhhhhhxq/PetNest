"""Shared partner picker and compact shift settings for the pet library."""

from dataclasses import asdict
from functools import partial

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from petnest.core.cat_shifts import Roster
from petnest.core.keyboard_cat import CatState
from petnest.ui.keyboard_cat_renderer import render_cat
from petnest.ui.pet_appearance_controls import PetToggle


def avatar(options):
    face = QPixmap(128, 128)
    face.fill(Qt.GlobalColor.transparent)
    with QPainter(face) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        clip = QPainterPath()
        clip.addEllipse(QRectF(0, 0, 128, 128))
        painter.fillPath(clip, QColor("#f5e4d2"))
        painter.setClipPath(clip)
        painter.drawImage(0, 0, render_cat(CatState(), options, dt=0).copy(120, 54, 128, 128))
    return QIcon(face)


def populate_partners(menu: QMenu, roster: Roster, choose, settings=None):
    """The check identifies the active look. Random is always a one-shot action."""
    menu.clear()
    if roster.current not in roster.plan.members:
        menu.addAction(
            "当前 · " + (roster.current or "自定义配色").replace("&", "&&") + "（名单外）"
        ).setEnabled(False)
        menu.addSeparator()
    for name in roster.plan.members:
        action = menu.addAction(
            avatar(roster.choices[name]),
            name.replace("&", "&&") + ("    ✓" if name == roster.current else ""),
        )
        action.setEnabled(name != roster.current)
        action.triggered.connect(lambda checked=False, n=name: choose(n))
    menu.addSeparator()
    menu.addAction("随机换一只", lambda: choose(roster.next_member(once=True)))
    menu.addSeparator()
    menu.addAction(roster.plan.status()).setEnabled(False)
    if settings:
        menu.addAction("换班设置…", settings)


def option_group(labels, callback):
    group = QButtonGroup()
    row = QHBoxLayout()
    row.setSpacing(4)
    for index, name in enumerate(labels):
        button = QPushButton(name)
        button.setCheckable(True)
        button.setAutoDefault(False)
        button.setObjectName("shiftOption")
        button.setMinimumHeight(32)
        group.addButton(button, index)
        row.addWidget(button, 1)
    group.idClicked.connect(callback)
    return group, row


def tile(name, options, width=88):
    button = QToolButton()
    button.setObjectName("appearanceChoice")
    button.setFixedSize(width, 88)
    button.setCheckable(True)
    button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
    button.setIcon(avatar(options))
    button.setIconSize(QSize(48, 48))
    button.setToolTip(name)
    button.setAccessibleName(name)
    button.setText(
        button.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, width - 12).replace("&", "&&")
    )
    return button


class RosterDialog(QDialog):
    def __init__(self, roster, parent):
        super().__init__(parent)
        self.setWindowTitle("管理换班名单")
        self.setFixedSize(560, 476)
        self.members = list(roster.plan.members)
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.addWidget(QLabel("至少选两只，按勾选顺序接班。取消再选可移到末尾。"))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        root.addWidget(scroll)
        scroll.setStyleSheet("QScrollArea, QWidget#rosterGrid { background: transparent; }")
        grid = QWidget()
        grid.setObjectName("rosterGrid")
        scroll.setWidget(grid)
        layout = QGridLayout(grid)
        layout.setSpacing(6)
        self.tiles = {}
        for i, (name, options) in enumerate(roster.choices.items()):
            button = tile(name, options, 114)
            button.clicked.connect(partial(self.toggle_member, name))
            layout.addWidget(button, i // 4, i % 4)
            self.tiles[name] = button
        self.buttons = QDialogButtonBox()
        self.done_button = self.buttons.addButton("完成", QDialogButtonBox.ButtonRole.AcceptRole)
        self.buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)
        self.refresh()

    def toggle_member(self, name):
        if name in self.members:
            self.members.remove(name)
        else:
            self.members.append(name)
        self.refresh()

    def refresh(self):
        for name, button in self.tiles.items():
            active = name in self.members
            button.setChecked(active)
            text = (f"{self.members.index(name) + 1}  " if active else "") + name
            button.setText(
                button.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, 101).replace("&", "&&")
            )
        self.done_button.setEnabled(len(self.members) >= 2)


class ShiftPanel(QWidget):
    changed = Signal(dict)
    chosen = Signal(str)
    intervals = (30, 60, 120)

    def __init__(self, parent):
        super().__init__(parent)
        self.roster = Roster({})
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        row = QHBoxLayout()
        title = QLabel("换班名单")
        title.setObjectName("petSectionTitle")
        row.addWidget(title, 1)
        manage = QPushButton("管理")
        manage.clicked.connect(self.manage)
        row.addWidget(manage)
        layout.addLayout(row)
        self.members = QHBoxLayout()
        self.members.setSpacing(5)
        layout.addLayout(self.members)
        self.hint = QLabel()
        self.hint.setObjectName("petHint")
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        self.auto = PetToggle("自动换班")
        layout.addWidget(self.auto)
        self.timing = QLabel("开启键盘互动后，会等你停止打字 3 秒再换")
        self.timing.setObjectName("petHint")
        self.timing.setWordWrap(True)
        layout.addWidget(self.timing)
        self.interval, row = option_group(["30 分钟", "1 小时", "2 小时", "自定义"], self.change_interval)
        layout.addLayout(row)
        self.custom = QSpinBox()
        self.custom.setRange(1, 1440)
        self.custom.setSuffix(" 分钟")
        self.custom.setKeyboardTracking(False)
        self.custom.valueChanged.connect(lambda value: self.update_plan(minutes=value))
        layout.addWidget(self.custom)
        self.order, row = option_group(
            ["按名单顺序", "随机选"], lambda i: self.update_plan(shuffle=bool(i))
        )
        layout.addLayout(row)
        self.animation = PetToggle("播放换班动画")
        layout.addWidget(self.animation)
        layout.addStretch()
        self.auto.clicked.connect(lambda enabled: self.update_plan(automatic=enabled))
        self.animation.clicked.connect(lambda enabled: self.update_plan(animate=enabled))

    def load(self, raw):
        self.roster = Roster(raw)
        plan = self.roster.plan
        self.auto.setChecked(plan.automatic)
        self.animation.setChecked(plan.animate)
        self.order.button(int(plan.shuffle)).setChecked(True)
        i = self.intervals.index(plan.minutes) if plan.minutes in self.intervals else 3
        self.interval.button(i).setChecked(True)
        self.custom.blockSignals(True)
        self.custom.setValue(plan.minutes if i == 3 else 15)
        self.custom.blockSignals(False)
        self.custom.setVisible(i == 3)
        for button in self.order.buttons() + self.interval.buttons():
            button.setEnabled(plan.automatic)
        self.custom.setEnabled(plan.automatic)
        self.hint.setText("点击头像立即换班 · " + plan.status())
        while self.members.count():
            widget = self.members.takeAt(0).widget()
            if widget is None:
                continue
            widget.hide()
            widget.deleteLater()
        count = 4 if len(plan.members) == 4 else 3
        for name in plan.members[:count]:
            button = tile(name, self.roster.choices[name], 78 if count == 4 else 88)
            button.setAutoExclusive(True)
            button.setChecked(name == self.roster.current)
            button.clicked.connect(lambda _, n=name: self.chosen.emit(n))
            self.members.addWidget(button)
        if len(plan.members) > count:
            more = QPushButton(f"+{len(plan.members) - 3}")
            more.setFixedWidth(48)
            more.clicked.connect(self.popup)
            self.members.addWidget(more)
        self.members.addStretch()

    def popup(self, checked=False, *, anchor=None):
        anchor = anchor or self.sender()
        menu = QMenu(self)
        populate_partners(menu, self.roster, self.chosen.emit)
        menu.exec(anchor.mapToGlobal(anchor.rect().bottomLeft()))
        menu.deleteLater()

    def manage(self):
        dialog = RosterDialog(self.roster, self)
        if dialog.exec():
            self.update_plan(members=dialog.members)
        dialog.deleteLater()

    def change_interval(self, i):
        self.custom.setVisible(i == 3)
        self.update_plan(minutes=self.intervals[i] if i < 3 else self.custom.value())
        if i == 3:
            self.custom.setFocus()
            self.custom.selectAll()

    def update_plan(self, **changes):
        plan = {**asdict(self.roster.plan), **changes}
        plan["members"] = list(plan["members"])
        self.changed.emit(plan)
