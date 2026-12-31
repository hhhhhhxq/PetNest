"""Drag-to-Dock affordance in Qt screen coordinates, without Accessibility access."""

import logging
from collections.abc import Callable

from PySide6.QtCore import (
    QEasingCurve,
    QPoint,
    QRect,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import QWidget

from petnest.platforms.macos_dock import install_dock_hint


class DockHint(QWidget):
    """A small Dock-style label with a continuous curved pointer."""

    message = "松手收进程序坞"

    def __init__(self, parent: QWidget):
        super().__init__(
            parent,
            Qt.Tool
            | Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.WindowDoesNotAcceptFocus
            | Qt.WindowTransparentForInput
            | Qt.NoDropShadowWindowHint,
        )
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_MacAlwaysShowToolWindow)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAccessibleName(self.message)
        font = self.font()
        font.setPixelSize(14)
        font.setWeight(QFont.Weight.Light)
        self.setFont(font)
        self.setFixedSize(self.fontMetrics().horizontalAdvance(self.message) + 40, 42)

        # The 26-point label and its six-point tip share one outline.
        self._body = body = QRectF(6.5, 4.5, self.width() - 13, 25)
        center, y = body.center().x(), body.bottom()
        bubble = QPainterPath()
        bubble.addRoundedRect(body, 12.5, 12.5)
        tip = QPainterPath()
        tip.moveTo(center - 14, y - 1)
        tip.lineTo(center - 14, y)
        tip.cubicTo(center - 4, y, center - 4, y + 3, center - 1, y + 6)
        tip.quadTo(center, y + 7, center + 1, y + 6)
        tip.cubicTo(center + 4, y + 3, center + 4, y, center + 14, y)
        tip.lineTo(center + 14, y - 1)
        self._bubble = bubble.united(tip)
        self._native = False
        if QGuiApplication.platformName() == "cocoa":
            try:
                mask = QImage(self.size() * 2, QImage.Format_ARGB32_Premultiplied)
                mask.setDevicePixelRatio(2)
                mask.fill(Qt.transparent)
                with QPainter(mask) as p:
                    p.setRenderHint(QPainter.Antialiasing)
                    p.fillPath(self._bubble, Qt.white)
                reflection = QImage(mask.size(), mask.format())
                reflection.setDevicePixelRatio(2)
                reflection.fill(Qt.transparent)
                with QPainter(reflection) as p:
                    self._paint_reflection(p)
                install_dock_hint(
                    int(self.winId()), mask, reflection, self.message, body.center().y()
                )
                self._native = True
            except Exception:
                logging.getLogger(__name__).exception(
                    "无法加载程序坞提示材质，改用普通背景"
                )

    def _paint_reflection(self, p: QPainter) -> None:
        # Softer on the vertical sides, with narrow glints along both lips.
        p.setRenderHint(QPainter.Antialiasing)
        light = QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Light
        wash = QLinearGradient(self._body.topLeft(), self._body.bottomLeft())
        for pos, alpha in ((0, 40), (0.1, 30), (0.32, 24), (0.7, 24), (0.9, 29), (1, 37)):
            wash.setColorAt(pos, QColor(255, 255, 255, alpha))
        p.fillPath(self._bubble, wash)
        rim = QLinearGradient(
            self._body.topLeft(), self._body.bottomLeft() + QPoint(0, 6)
        )
        for pos, alpha in (
            (0, 69),
            (0.18, 18),
            (0.5, 9),
            (0.67, 19),
            (0.805, 65),
            (0.86, 14),
            (1, 29),
        ):
            rim.setColorAt(
                pos,
                QColor(0, 0, 0, alpha // 2) if light else QColor(255, 255, 255, alpha),
            )
        p.strokePath(self._bubble, QPen(rim, 1))

    def paintEvent(self, event) -> None:
        body, bubble = self._body, self._bubble
        light = QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Light
        fill = QLinearGradient(body.topLeft(), body.bottomLeft())
        fill.setColorAt(
            0, QColor(255, 255, 255, 242) if light else QColor(69, 69, 70, 242)
        )
        fill.setColorAt(
            1, QColor(240, 240, 242, 242) if light else QColor(55, 55, 56, 242)
        )
        with QPainter(self) as p:
            p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
            shadow = bubble.translated(0, 1.5)
            for width in (6, 4, 2):
                p.strokePath(shadow, QPen(QColor(0, 0, 0, 8), width))
            if self._native:
                return
            p.fillPath(bubble, fill)
            self._paint_reflection(p)
            p.setPen(QColor("#252526" if light else "#fafafa"))
            p.drawText(body, Qt.AlignCenter, self.message)


def dock_zone(bounds: QRect, work: QRect) -> QRect:
    # The menu bar also reduces the work area. Only consider left/right/bottom.
    # A hidden Dock can leave a very thin strip. Ignore ambiguous/full screens.
    gaps = (
        bounds.bottom() - work.bottom(),
        work.left() - bounds.left(),
        bounds.right() - work.right(),
    )
    gap = max(gaps)
    if gap <= 0 or gaps.count(gap) != 1:
        return QRect()
    # macOS reserves a whole edge, not just the icons. Keep the corners free.
    depth = gap + 16
    if gap == gaps[0]:
        width = bounds.width() * 2 // 3
        return QRect(
            bounds.center().x() - width // 2, bounds.bottom() - depth + 1, width, depth
        )
    height = work.height() * 2 // 3
    x = bounds.left() if gap == gaps[1] else bounds.right() - depth + 1
    return QRect(x, work.center().y() - height // 2, depth, height)


class DockSnap:
    def __init__(self, parent: QWidget, redraw: Callable[[], None]):
        self._zone = QRect()
        self._dwell = QTimer(parent)
        self._dwell.setTimerType(Qt.TimerType.PreciseTimer)
        self._dwell.setSingleShot(True)
        self._dwell.setInterval(300)
        self._dwell.timeout.connect(self._arm)
        self._animation = QVariantAnimation(parent)
        self._animation.setStartValue(1.0)
        self._animation.setEndValue(0.83)
        self._animation.setDuration(130)
        self._animation.setEasingCurve(QEasingCurve.OutCubic)
        self._animation.valueChanged.connect(lambda _: redraw())
        self._hint = DockHint(parent)

    @property
    def scale(self) -> float:
        return self._animation.currentValue() if self._hint.isVisible() else 1.0

    def track(self, point: QPoint) -> None:
        screen = QGuiApplication.screenAt(point)
        if screen is None:
            self.cancel()
            return
        work = screen.availableGeometry()
        zone = dock_zone(screen.geometry(), work)
        if not zone.contains(point):
            self.cancel()
            return
        if zone != self._zone:
            self.cancel()
            self._zone = zone
            self._dwell.start()
        hint = self._hint
        # Anchor above the ears even if the user grabbed a paw or the keyboard.
        pet = hint.parentWidget().frameGeometry()
        x = max(
            work.left(),
            min(pet.center().x() - hint.width() // 2, work.right() - hint.width()),
        )
        y = (
            min(pet.top() + round(pet.height() * 0.23), point.y() - 4, work.bottom())
            - hint.height()
        )
        y = max(work.top(), y)
        hint.move(x, y)

    def _arm(self) -> None:
        if not self._zone.isEmpty():
            self._hint.show()
            self._animation.start()

    def release(self, point: QPoint) -> bool:
        accepted = self._hint.isVisible() and self._zone.contains(point)
        self.cancel()
        return accepted

    def cancel(self) -> None:
        if self._zone.isEmpty():
            return
        self._zone = QRect()
        self._dwell.stop()
        self._hint.hide()
        self._animation.stop()
        self._animation.setCurrentTime(0)
