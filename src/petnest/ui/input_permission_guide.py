"""Keep the installed helper within dragging distance of macOS System Settings."""

from PySide6.QtCore import QMimeData, Qt, QUrl
from PySide6.QtGui import QDrag
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from petnest.platforms.macos_input import NAME, InstalledInputMonitor
from petnest.ui.tray_icon import application_icon


class HelperTile(QFrame):
    """A file drag, never an invitation to move or launch the installed helper."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("helperTile")
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setAccessibleName("拖动 PetNest Input 到输入监控列表")
        self._start = None
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 12, 14, 12)
        row.setSpacing(10)
        icon = QLabel(self)
        icon.setPixmap(application_icon().pixmap(40, 40))
        row.addWidget(icon)
        text = QVBoxLayout()
        text.setSpacing(2)
        name = QLabel("PetNest Input", self)
        name.setObjectName("helperName")
        text.addWidget(name)
        text.addWidget(QLabel("按住这里拖动", self))
        row.addLayout(text, 1)
        for label in self.findChildren(QLabel):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    @staticmethod
    def target():
        path = InstalledInputMonitor.authorization_target()
        binary = path / "Contents/MacOS/PetNestInput"
        if (
            path.name == NAME
            and binary.is_file()
            and not any(
                part.is_symlink()
                for part in (
                    path.parent.parent,
                    path.parent,
                    path,
                    path / "Contents",
                    binary.parent,
                    binary,
                )
            )
        ):
            return path
        return None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._start = event.position().toPoint()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        self._start = None
        super().mouseReleaseEvent(event)

    def mouseMoveEvent(self, event):
        if self._start is None or not event.buttons() & Qt.MouseButton.LeftButton:
            return
        if (
            event.position().toPoint() - self._start
        ).manhattanLength() < QApplication.startDragDistance():
            return
        start, self._start = self._start, None
        path = self.target()
        if path is None:
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path))])
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.setPixmap(self.grab())
        drag.setHotSpot(start)
        drag.exec(Qt.DropAction.CopyAction)


class InputPermissionGuide(QWidget):
    def __init__(self, parent):
        super().__init__(
            parent, Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setWindowTitle("PetNest · 键盘互动")
        self.setObjectName("inputGuide")
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedWidth(310)
        self.setStyleSheet("""
            QWidget#inputGuide { background: #fffaf5; }
            QWidget#inputGuide QLabel { background: transparent; color: #574940; font-size: 13px; }
            QWidget#inputGuide QLabel#headline { font-size: 17px; font-weight: 700; }
            QWidget#inputGuide QLabel#helperName { color: #9b4825; font-size: 15px; font-weight: 600; }
            QWidget#inputGuide QLabel#note { color: #78685e; font-size: 12px; }
            QFrame#helperTile { background: #ffecdc; border: 2px dashed #d78956; border-radius: 12px; }
            QFrame#helperTile:hover { background: #ffe4cd; }
            QWidget#inputGuide QPushButton { color: #a34f2b; font-size: 12px; background: transparent;
                border: none; padding: 3px 0; text-align: left; min-height: 18px; }
            QWidget#inputGuide QPushButton:hover, QWidget#inputGuide QPushButton:focus {
                text-decoration: underline;
            }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 14)
        layout.setSpacing(12)

        def label(text, name=""):
            widget = QLabel(text, self)
            widget.setObjectName(name)
            widget.setWordWrap(True)
            layout.addWidget(widget)
            return widget

        label("在「输入监控」中开启", "headline")
        self.existing = label("已有 PetNest Input？打开它右侧的开关即可。")
        self.instructions = label(
            "列表里没有？不用点「＋」。把这张卡片拖进列表，松开后打开开关。"
        )
        self.tile = HelperTile(self)
        layout.addWidget(self.tile)
        self.missing = label("没有找到 PetNest Input，请重启 PetNest 后重试。")
        self.note = label(
            "如有提示，选「退出并重新打开」。连接成功后此窗口会自动关闭。", "note"
        )
        self.fallback = QPushButton("拖不进去？查看其他方法", self)
        self.fallback.setCheckable(True)
        self.fallback.toggled.connect(self._toggle_fallback)
        layout.addWidget(self.fallback)
        self.steps = label(
            "先复制路径，再点列表左下角的「＋」。在弹窗按 ⇧⌘G，粘贴路径并按回车，再点「打开」。",
            "note",
        )
        self.copy_button = QPushButton("复制组件路径", self)
        self.copy_button.clicked.connect(self._copy)
        layout.addWidget(self.copy_button)
        for button in (self.fallback, self.copy_button):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_fallback(False)

    def _toggle_fallback(self, expanded):
        self.steps.setVisible(expanded)
        self.copy_button.setVisible(expanded)
        self.fallback.setText("收起其他方法" if expanded else "拖不进去？查看其他方法")
        self.copy_button.setText("复制组件路径")
        self.adjustSize()

    def _copy(self):
        path = self.tile.target()
        if path is not None:
            QApplication.clipboard().setText(str(path))
            self.copy_button.setText("路径已复制")

    def present(self):
        available = self.tile.target() is not None
        for widget in (
            self.existing,
            self.tile,
            self.fallback,
            self.instructions,
            self.note,
        ):
            widget.setVisible(available)
        self.missing.setVisible(not available)
        self.fallback.setChecked(False)
        self.adjustSize()
        area = self.parentWidget().screen().availableGeometry()
        self.move(
            area.right() - self.width() - 16,
            area.top() + max(32, (area.height() - self.height()) // 3),
        )
        self.show()
        return available
