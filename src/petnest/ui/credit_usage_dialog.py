"""Read-only account deductions and locally editable device ownership."""

from decimal import Decimal
from datetime import datetime
import sqlite3

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QMessageBox,
    QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from petnest.core.credit_tracking import CreditTracker, CreditUsage
from petnest.ui.theme import dialog_stylesheet


def credits(value: Decimal | None) -> str:
    if value is None:
        return "—"
    if 0 < value < Decimal("0.01"):
        return "<0.01"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def summary_text(usage: CreditUsage) -> str:
    if usage.started is None:
        return "暂无余额记录"
    if usage.started == usage.ended:
        return "已记录起始余额，等待下次同步"
    return f"本周期已观察扣减  {credits(usage.spent)} Credits    ·    未归属  {credits(usage.unassigned)}"


class CreditUsageDialog(QDialog):
    owners_changed = Signal()

    def __init__(self, tracker: CreditTracker, parent: QWidget):
        super().__init__(parent, Qt.WindowType.Window)
        self.tracker = tracker
        self.setWindowTitle("个人 Credits 用量")
        self.setStyleSheet(dialog_stylesheet())
        self.resize(710, 480)
        self.setMinimumSize(590, 405)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(10)
        self.summary = QLabel()
        self.summary.setStyleSheet("font-size: 18px; font-weight: 700; color: #854426;")
        self.summary.setWordWrap(True)
        self.period = QLabel()
        self.period.setTextFormat(Qt.TextFormat.PlainText)
        self.period.setWordWrap(True)
        layout.addWidget(self.summary)
        layout.addWidget(self.period)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["使用人 / 设备", "设备数", "预估 Credits", "占总扣减"])
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3):
            self.tree.header().setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.setAlternatingRowColors(True)
        self.tree.setStyleSheet("""
            QTreeWidget {background: #fffdf9; alternate-background-color: #f7f1ea;
                         color: #39322e; border: 1px solid #e6ddd3; font-size: 14px;}
            QTreeWidget::item {padding: 7px 10px;}
            QTreeWidget::item:selected {background: #fae1d3; color: #62351f;}
            QHeaderView::section {background: #f1e9df; color: #453b34;
                                  padding: 8px; border: none; font-weight: 600;}
        """)
        layout.addWidget(self.tree, 1)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setStyleSheet("color: #645850; font-size: 13px;")
        layout.addWidget(self.note)
        footer = QHBoxLayout()
        self.assign = QPushButton("指定使用人…")
        self.assign.clicked.connect(self._assign)
        self.tree.itemSelectionChanged.connect(self._selection_changed)
        footer.addWidget(self.assign)
        footer.addStretch()
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        footer.addWidget(close)
        layout.addLayout(footer)

    def _selected(self) -> str | None:
        item = self.tree.currentItem()
        return item.data(0, Qt.ItemDataRole.UserRole) if item else None

    def _selection_changed(self) -> None:
        self.assign.setEnabled(bool(self._selected()))

    def _assign(self) -> None:
        device = self._selected()
        if not device:
            return
        account = self.account
        name, ok = QInputDialog.getText(
            self, "指定使用人", "同一账号下同名设备会合并计算，适用于所有已记录周期。\n"
            "仅保存在本机，清空可恢复按设备统计。", text=self.usage.owners.get(device, ""),
        )
        if ok:
            try:
                self.tracker.set_owner(account, device, name)
            except (OSError, sqlite3.Error, ValueError) as error:
                QMessageBox.warning(self, "保存失败", str(error))
            else:
                self.owners_changed.emit()

    def display(self, account: str, label: str, usage: CreditUsage) -> None:
        selected = self._selected()
        self.account, self.usage = account, usage
        self.summary.setText(summary_text(usage))
        period = "等待有余额数据的设备同步"
        if usage.started is not None and usage.ended is not None:
            start = datetime.fromtimestamp(usage.started)
            end = datetime.fromtimestamp(usage.ended)
            period = f"观测时间  {start:%Y-%m-%d %H:%M} 至 {end:%m-%d %H:%M}"
        self.period.setText(f"{label}    ·    {period}")
        self.tree.clear()

        def add_row(parent, name, count, value, device=None):
            pct = f"{value * 100 / usage.spent:.1f}%" if usage.spent and value is not None else "—"
            row = QTreeWidgetItem(parent, [name, str(count) if count else "", credits(value), pct])
            for col in (1, 2, 3):
                row.setTextAlignment(col, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if device:
                row.setData(0, Qt.ItemDataRole.UserRole, device)
                row.setToolTip(0, f"{usage.labels[device]} · {device[:6]}")
                if selected == device:
                    self.tree.setCurrentItem(row)
            return row

        for name, devices, amount in usage.people():
            if len(devices) == 1:
                device = devices[0]
                if device in usage.owners:
                    name += f"  ·  {usage.labels[device]}"
                add_row(self.tree, name, 1, amount, device)
            else:
                row = add_row(self.tree, name, len(devices), amount)
                for device in devices:
                    add_row(row, usage.labels[device], None, usage.shares.get(device), device)
                row.setExpanded(True)
        if usage.unassigned:
            add_row(self.tree, "未归属", None, usage.unassigned)
        self._selection_changed()
        self.note.setText(
            "选中设备可指定使用人。余额下降时，按同期新增模型用量分摊。"
            + ("部分时段缺少模型权重，已按新增 Token 分摊。" if usage.token_fallback else "")
            + "“—”表示样本不足。未同步设备、其他产品的消费或余额调整都可能影响估算。"
        )
