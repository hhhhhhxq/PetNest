"""Codex weekly quota and per-computer token dashboard."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from queue import Empty, Queue
import sqlite3
from threading import Thread
from time import monotonic
from typing import Callable

from PySide6.QtCore import QSize, QTimer, Qt
from PySide6.QtGui import QColor, QPalette, QShowEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLayout,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from petnest.core import codex_pricing
from petnest.core.codex_usage import (
    CodexAccountSnapshot,
    CodexCreditSummary,
    CodexDeviceUsageSnapshot,
    CodexDeviceUsageStore,
    CodexModelUsage,
    CodexReasoningUsage,
    CodexManualAttributionStore,
    CodexRateLimit,
    CodexRateWindow,
    CodexTokenUsage,
    CodexUsageClient,
    CodexUsageHistoryStore,
    CodexUsageReport,
    CodexWeightEstimate,
    apply_device_claims,
    breakdown_codex_device_weight,
    codex_device_usage_path,
    codex_manual_attribution_path,
    codex_model_api_rates,
    estimate_codex_device_weight,
    estimate_codex_api_reference,
    is_codex_unstarted_device_cycle,
    pending_device_usage,
)
from petnest.core.credit_tracking import CreditTracker
from petnest.ui.credit_usage_dialog import CreditUsageDialog, summary_text
from petnest.ui.theme import dialog_stylesheet


ClientFactory = Callable[[], CodexUsageClient]
ReportCallback = Callable[[CodexUsageReport], object]
REOPEN_REFRESH_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class _ModelDetailDevice:
    label: str
    tokens: CodexTokenUsage
    models: tuple[CodexModelUsage, ...]
    fast_uses: int
    standard_uses: int
    weighted_credits: float | None
    weighted_complete: bool
    weight_version: int | None
    estimate: CodexWeightEstimate


class CodexUsageDialog(QDialog):
    """Display the signed-in Codex account without reading its auth file."""

    def __init__(
        self,
        history_path: Path,
        parent: QWidget | None = None,
        *,
        client_factory: ClientFactory = CodexUsageClient,
        auto_refresh: bool = True,
        device_id: str = "",
        device_label: str = "",
        on_connect_device: Callable[[], object] | None = None,
        on_report: ReportCallback | None = None,
        credit_tracker: CreditTracker | None = None,
    ) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Window
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowSystemMenuHint
            | Qt.WindowType.WindowMinMaxButtonsHint
            | Qt.WindowType.WindowCloseButtonHint,
        )
        self.setWindowModality(Qt.WindowModality.NonModal)
        self._history = CodexUsageHistoryStore(history_path)
        self._manual_attributions = CodexManualAttributionStore(codex_manual_attribution_path(history_path))
        self._device_history = CodexDeviceUsageStore(codex_device_usage_path(history_path))
        self._client_factory = (
            (lambda: CodexUsageClient(manual_attribution_store=self._manual_attributions))
            if client_factory is CodexUsageClient else client_factory
        )
        self._device_id = str(device_id)
        self._device_label = str(device_label).strip() or "当前电脑"
        self._on_connect_device = on_connect_device
        self._on_report = on_report
        self._credit_tracker = credit_tracker or CreditTracker(history_path.with_suffix(".credits.sqlite3"))
        self._credit_cycle: tuple[str, int, str] | None = None
        self._credit_dialog: CreditUsageDialog | None = None
        self._results: Queue[tuple[str, object, str]] = Queue()
        self._worker: Thread | None = None
        self._price_refresh = False
        self._auto_refresh = auto_refresh
        self._last_refresh_at: float | None = None
        self._live_report: CodexUsageReport | None = None
        self._cycle_snapshots: dict[str, CodexAccountSnapshot] = {}
        self._remote_cycles: dict[str, tuple[CodexDeviceUsageSnapshot, ...]] = {}
        self._cycle_user_selected = False
        self._model_detail_devices: tuple[_ModelDetailDevice, ...] = ()
        self._model_details_weighted = False
        self._model_details_dialog: CodexModelDetailsDialog | None = None
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(100)
        self._poll_timer.timeout.connect(self._poll_result)

        self.setObjectName("codexUsageDialog")
        self.setWindowTitle("Codex 用量")
        self.setMinimumSize(820, 650)
        self.resize(920, 730)
        self.setStyleSheet(dialog_stylesheet())

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.content_scroll = QScrollArea(self)
        self.content_scroll.setObjectName("codexUsageScroll")
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.content_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget(self.content_scroll)
        content.setObjectName("codexUsageContent")
        root = QVBoxLayout(content)
        root.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        root.setContentsMargins(24, 22, 24, 22)
        root.setSpacing(14)
        self.content_scroll.setWidget(content)
        outer.addWidget(self.content_scroll)

        header = QHBoxLayout()
        titles = QVBoxLayout()
        title = QLabel("Codex 额度与本机 Token", self)
        title.setObjectName("contentTitle")
        subtitle = QLabel(
            "读取当前 ChatGPT/Codex 账号的滚动用量，并从本机 Codex 会话统计 Token。",
            self,
        )
        subtitle.setObjectName("contentDescription")
        subtitle.setWordWrap(True)
        titles.addWidget(title)
        titles.addWidget(subtitle)
        header.addLayout(titles, 1)
        self.connect_device_button = QPushButton("连接电脑…", self)
        self.connect_device_button.clicked.connect(self._connect_device)
        self.connect_device_button.setVisible(on_connect_device is not None)
        header.addWidget(self.connect_device_button, 0, Qt.AlignmentFlag.AlignTop)
        self.refresh_button = QPushButton("刷新", self)
        self.refresh_button.setObjectName("primaryButton")
        self.refresh_button.clicked.connect(self.refresh_usage)
        header.addWidget(self.refresh_button, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(header)

        account_card = QFrame(self)
        account_card.setObjectName("surfaceCard")
        account_layout = QHBoxLayout(account_card)
        account_layout.setContentsMargins(18, 14, 18, 14)
        account_label = QLabel("账号", account_card)
        account_label.setStyleSheet("font-weight: 700; color: #4B4641;")
        account_layout.addWidget(account_label)
        self.account_selector = QComboBox(account_card)
        self.account_selector.setMinimumWidth(330)
        self.account_selector.currentIndexChanged.connect(self._show_selected_account)
        account_layout.addWidget(self.account_selector)
        cycle_label = QLabel("周期", account_card)
        cycle_label.setStyleSheet("font-weight: 700; color: #4B4641;")
        account_layout.addWidget(cycle_label)
        self.cycle_selector = QComboBox(account_card)
        self.cycle_selector.setMinimumWidth(235)
        self.cycle_selector.currentIndexChanged.connect(self._cycle_selection_changed)
        account_layout.addWidget(self.cycle_selector)
        account_layout.addStretch(1)
        self.current_account_label = QLabel("正在识别…", account_card)
        self.current_account_label.setObjectName("mutedLabel")
        self.current_account_label.setWordWrap(True)
        self.current_account_label.setMaximumWidth(170)
        account_layout.addWidget(self.current_account_label)
        root.addWidget(account_card)

        self.status_label = QLabel("尚未读取 Codex 用量。", self)
        self.status_label.setObjectName("mutedLabel")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)
        self.loading_bar = QProgressBar(self)
        self.loading_bar.setRange(0, 0)
        self.loading_bar.setTextVisible(False)
        self.loading_bar.hide()
        root.addWidget(self.loading_bar)

        self.reset_status_card = QFrame(self)
        self.reset_status_card.setObjectName("codexResetStatusCard")
        reset_status_layout = QHBoxLayout(self.reset_status_card)
        reset_status_layout.setContentsMargins(18, 14, 18, 14)
        reset_status_layout.setSpacing(14)
        reset_status_copy = QVBoxLayout()
        reset_status_copy.setSpacing(4)
        self.reset_status_title_label = QLabel(self.reset_status_card)
        self.reset_status_title_label.setWordWrap(True)
        self.reset_status_title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.reset_status_detail_label = QLabel(
            "刷新后查看重置卡到期时间和 Credits 余额。",
            self.reset_status_card,
        )
        self.reset_status_detail_label.setWordWrap(True)
        self.reset_status_detail_label.setTextFormat(Qt.TextFormat.PlainText)
        reset_status_copy.addWidget(self.reset_status_title_label)
        reset_status_copy.addWidget(self.reset_status_detail_label)
        self.credit_spend_label = QLabel()
        self.credit_spend_label.setWordWrap(True)
        self.credit_spend_label.setStyleSheet("color: #514840; font-weight: 600;")
        reset_status_copy.addWidget(self.credit_spend_label)
        reset_status_layout.addLayout(reset_status_copy, 1)
        self.reset_status_badge = QLabel("等待刷新", self.reset_status_card)
        self.reset_status_badge.setAlignment(
            Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter
        )
        reset_status_layout.addWidget(self.reset_status_badge)
        self.credit_usage_button = QPushButton("个人用量…")
        self.credit_usage_button.setEnabled(False)
        self.credit_usage_button.clicked.connect(self._show_credit_usage)
        reset_status_layout.addWidget(self.credit_usage_button)
        self._set_reset_credit_status(
            "pending",
            "等待刷新",
            "刷新后查看重置卡到期时间和 Credits 余额。",
        )
        root.addWidget(self.reset_status_card)

        quota_card, quota_layout = self._card(
            "剩余用量",
            "与 Codex 界面中的 1 周百分比和重置时间采用同一数据源。",
        )
        self.quota_rows = QVBoxLayout()
        self.quota_rows.setSpacing(10)
        quota_layout.addLayout(self.quota_rows)
        root.addWidget(quota_card)

        metrics = QGridLayout()
        metrics.setHorizontalSpacing(14)
        metrics.setVerticalSpacing(14)
        account_tokens_card, account_tokens_layout = self._card(
            "当前账号 Token",
            "账号汇总由 Codex app-server 返回，会随登录账号切换。",
        )
        self.account_lifetime_label = self._metric("累计  —", account_tokens_card)
        self.account_recent_label = QLabel("最近记录  —", account_tokens_card)
        self.account_recent_label.setObjectName("mutedLabel")
        self.account_streak_label = QLabel("连续使用  —", account_tokens_card)
        self.account_streak_label.setObjectName("mutedLabel")
        account_tokens_layout.addWidget(self.account_lifetime_label)
        account_tokens_layout.addWidget(self.account_recent_label)
        account_tokens_layout.addWidget(self.account_streak_label)
        metrics.addWidget(account_tokens_card, 0, 0)

        local_card, local_layout = self._card(
            "当前电脑 · 本周期",
            "按账号已确认登录时间段和当前额度周期归属；日志不含账号 ID，不能确认的记录单列为待归属。",
        )
        self.local_total_label = self._metric("Token  —", local_card)
        self.local_breakdown_label = QLabel("输入 / 输出 / 缓存  —", local_card)
        self.local_breakdown_label.setObjectName("mutedLabel")
        self.local_breakdown_label.setWordWrap(True)
        self.local_requests_label = QLabel("模型请求  —", local_card)
        self.local_requests_label.setObjectName("mutedLabel")
        self.local_weighted_label = QLabel("加权  —", local_card)
        self.local_weighted_label.setObjectName("mutedLabel")
        self.local_weighted_label.setToolTip(
            "参考 Codex 标准 Credit 价格及订阅速度倍率估算，仅用于设备间比较，不代表实际扣费或额度。"
        )
        self.local_attribution_label = QLabel("待归属 / 标签异常  —", local_card)
        self.local_attribution_label.setObjectName("mutedLabel")
        self.local_attribution_label.setWordWrap(True)
        self.claim_device_selector = QComboBox(local_card)
        self.claim_device_selector.setAccessibleName("补登设备")
        self.claim_device_selector.setToolTip("仅显示当前账号、本周期已同步的设备")
        self.claim_device_selector.setMinimumContentsLength(8)
        self.claim_device_selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.claim_device_selector.hide()
        self.undo_claim_button = QPushButton(local_card)
        self.undo_claim_button.clicked.connect(self._undo_device_claim)
        self.undo_claim_button.hide()
        self._last_device_claim: CodexDeviceUsageSnapshot | None = None
        self.claim_pending_button = QPushButton("补登到当前账号", local_card)
        self.claim_pending_button.setToolTip("将当前待归属日志事件人工绑定到当前登录账号和本额度周期")
        self.claim_pending_button.clicked.connect(self._claim_pending_tokens)
        self.claim_pending_button.setEnabled(False)
        self.local_models_label = QLabel("常用模型  —", local_card)
        self.local_models_label.setObjectName("mutedLabel")
        self.local_models_label.setWordWrap(True)
        self.local_speed_label = QLabel("速度占比  —", local_card)
        self.local_speed_label.setObjectName("mutedLabel")
        self.local_speed_label.setWordWrap(True)
        self.local_speed_label.setToolTip(
            "按日志中的用量事件统计：priority/fast 为快速，ultrafast 为极快；"
            "未记录速度的部分显示为未知，旧版数据可能无法细分。"
        )
        self.local_reasoning_label = QLabel("推理强度  —", local_card)
        self.local_reasoning_label.setObjectName("mutedLabel")
        self.local_reasoning_label.setWordWrap(True)
        self.local_reasoning_label.setToolTip(
            "按本额度周期内实际产生 Token 的模型回合统计；旧版日志未记录该字段时会显示“未记录”。"
        )
        self.local_scan_label = QLabel("日志匹配  —", local_card)
        self.local_scan_label.setObjectName("mutedLabel")
        self.local_scan_label.setWordWrap(True)
        self.local_quota_change_label = QLabel("账号额度变化  —", local_card)
        self.local_quota_change_label.setObjectName("mutedLabel")
        self.local_quota_change_label.setWordWrap(True)
        self.local_quota_change_label.setToolTip(
            "Codex 只提供账号级额度百分比。这里展示本机请求期间观察到的账号已用额度变化；"
            "若同一账号也在其他电脑使用，无法精确拆分到单台电脑。"
        )
        self.synced_devices_label = QLabel("局域网同步  尚未连接其他电脑", local_card)
        self.synced_devices_label.setObjectName("mutedLabel")
        self.synced_devices_label.setWordWrap(True)
        self.all_devices_total_label = QLabel("多电脑合计  —", local_card)
        self.all_devices_total_label.setStyleSheet("font-weight: 700; color: #4B4641;")
        self.all_devices_total_label.setWordWrap(True)
        self.quota_attribution_label = QLabel("额度归属  —", local_card)
        self.quota_attribution_label.setObjectName("mutedLabel")
        self.quota_attribution_label.setWordWrap(True)
        self.device_ranking_title = QLabel("同账号设备用量排名（预估）", local_card)
        self.device_ranking_title.setStyleSheet("font-weight: 700; color: #4B4641;")
        self.model_details_button = QPushButton("模型 Token / 费用…", local_card)
        self.model_details_button.setEnabled(False)
        self.model_details_button.clicked.connect(self._show_model_details)
        ranking_header = QHBoxLayout()
        ranking_header.addWidget(self.device_ranking_title, 1)
        ranking_header.addWidget(self.model_details_button)
        self.device_ranking_hint = QLabel(
            "按已同步设备的模型权重估算额度；旧版速度和未知模型按已有明细近似。"
            "结果不代表实际扣费；未同步设备和缺失日志无法计入。",
            local_card,
        )
        self.device_ranking_hint.setObjectName("mutedLabel")
        self.device_ranking_hint.setWordWrap(True)
        self.device_ranking_list = QListWidget(local_card)
        self.device_ranking_list.setObjectName("deviceRankingList")
        self.device_ranking_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.device_ranking_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.device_ranking_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.device_ranking_list.setMinimumHeight(52)
        self.device_ranking_list.setMaximumHeight(338)
        self.device_ranking_list.setStyleSheet(
            "QListWidget#deviceRankingList {"
            "background: #FBF7F2; color: #4B4641; border: 1px solid #E8DED5;"
            "border-radius: 8px; padding: 4px; outline: none;"
            "}"
            "QListWidget#deviceRankingList::item {"
            "background: transparent; color: #4B4641; padding: 5px 6px; border: none;"
            "}"
        )
        local_layout.addWidget(self.local_total_label)
        local_layout.addWidget(self.local_breakdown_label)
        local_layout.addWidget(self.local_requests_label)
        local_layout.addWidget(self.local_weighted_label)
        local_layout.addWidget(self.local_attribution_label)
        claim_row = QHBoxLayout()
        claim_row.addWidget(self.claim_device_selector, 1)
        claim_row.addWidget(self.claim_pending_button)
        local_layout.addLayout(claim_row)
        local_layout.addWidget(self.undo_claim_button)
        local_layout.addWidget(self.local_models_label)
        local_layout.addWidget(self.local_speed_label)
        local_layout.addWidget(self.local_reasoning_label)
        local_layout.addWidget(self.local_scan_label)
        local_layout.addWidget(self.local_quota_change_label)
        local_layout.addWidget(self.synced_devices_label)
        local_layout.addWidget(self.all_devices_total_label)
        local_layout.addWidget(self.quota_attribution_label)
        local_layout.addLayout(ranking_header)
        local_layout.addWidget(self.device_ranking_hint)
        local_layout.addWidget(self.device_ranking_list)
        metrics.addWidget(local_card, 0, 1)
        metrics.setColumnStretch(0, 1)
        metrics.setColumnStretch(1, 1)
        root.addLayout(metrics)

        note = QLabel(
            "说明：设备额度占用按已同步的模型和 Token 明细估算，不是 Codex 官方的单机精确归因。"
            "局域网只交换各账号的脱敏汇总，不传输会话内容和凭据。",
            self,
        )
        note.setObjectName("mutedLabel")
        note.setWordWrap(True)
        root.addWidget(note)
        root.addStretch(1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        close_button = QPushButton("关闭", self)
        close_button.clicked.connect(self.close)
        footer.addWidget(close_button)
        root.addLayout(footer)

        self._reload_account_selector()
        self._show_selected_cycle()
        if auto_refresh:
            QTimer.singleShot(0, self._refresh_if_stale)

    @staticmethod
    def _card(title: str, description: str) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("surfaceCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(8)
        title_label = QLabel(title, card)
        title_label.setStyleSheet("font-size: 16px; font-weight: 700; color: #4B4641;")
        description_label = QLabel(description, card)
        description_label.setObjectName("mutedLabel")
        description_label.setWordWrap(True)
        layout.addWidget(title_label)
        layout.addWidget(description_label)
        return card, layout

    @staticmethod
    def _metric(text: str, parent: QWidget) -> QLabel:
        label = QLabel(text, parent)
        label.setStyleSheet("font-size: 20px; font-weight: 700; color: #A85D3E;")
        label.setWordWrap(True)
        return label

    def refresh_prices(self) -> None:
        self._price_refresh = True
        if self.isVisible():
            self.refresh_usage()
        else:
            self._last_refresh_at = None

    def refresh_usage(self) -> None:
        # A finished worker may still have an undelivered result in the queue.
        if self._worker is not None:
            return
        self.refresh_button.setEnabled(False)
        self.claim_pending_button.setEnabled(False)
        self.undo_claim_button.setEnabled(False)
        self.loading_bar.show()
        self.status_label.setStyleSheet("")
        self.status_label.setText("正在读取当前 Codex 账号、周额度和本机会话…")
        self._set_reset_credit_status(
            "pending",
            "检查中",
            "正在读取重置卡和 Credits 余额…",
        )
        self._worker = Thread(target=self._fetch_worker, name="petnest-codex-usage", daemon=True)
        self._worker.start()
        self._poll_timer.start()

    def _show_claim_controls(
        self, devices: tuple[CodexDeviceUsageSnapshot, ...],
        claims: tuple[CodexDeviceUsageSnapshot, ...],
    ) -> None:
        selector = self.claim_device_selector
        previous = selector.currentData()
        selector.clear()
        selector.addItem(f"{self._device_label}（本机）", "")
        names = Counter(peer.device_label for peer in devices)
        for peer in devices:
            label = peer.device_label
            if names[label] > 1:
                label += f"（{peer.device_id[-6:]}）"
            selector.addItem(label, peer.device_id)
        if previous:
            selector.setCurrentIndex(max(0, selector.findData(previous)))
        selector.setVisible(bool(devices) and self.claim_pending_button.isEnabled())
        self.claim_pending_button.setText("补登到所选设备" if devices else "补登到当前账号")
        self._last_device_claim = claims[-1] if claims else None
        self.undo_claim_button.setVisible(bool(claims))
        self.undo_claim_button.setEnabled(bool(claims) and self._worker is None)
        if claims:
            last = claims[-1]
            self.undo_claim_button.setText(f"撤销上次补登 · {last.device_label} · {last.total_tokens:,} Token")

    def _undo_device_claim(self) -> None:
        last = self._last_device_claim
        if not last or self._worker is not None:
            return
        choice = QMessageBox.question(
            self, "撤销设备补登",
            f"撤销给 {last.device_label} 的 {last.total_tokens:,} Token 补登？\n"
            "将按本机日志重新判断归属，并在下次同步时撤回这笔补登。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if choice != QMessageBox.StandardButton.Yes:
            return
        try:
            self._manual_attributions.undo_device_claim(last)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "撤销失败", str(error))
            return
        self.refresh_usage()

    def _claim_pending_tokens(self, _checked: bool = False) -> None:
        report = self._live_report
        if report is None:
            QMessageBox.information(self, "无法补登", "请先刷新当前登录账号的用量数据。")
            return
        if not report.local_usage.pending_event_ids:
            QMessageBox.information(
                self,
                "无需补登",
                "当前没有可补登的待归属日志事件。请先刷新；历史快照中的汇总数字不能直接补登。",
            )
            return
        window = report.primary_limit.primary
        if window is None or window.resets_at is None:
            QMessageBox.warning(self, "无法补登", "当前账号没有可确认的额度周期。")
            return
        reset_epoch = int(window.resets_at.timestamp())
        device_id = self.claim_device_selector.currentData()
        device_usage = None
        target = f"{self._device_label}（本机）"
        note = "只保存本地归属，不会修改 Codex 官方额度或原始会话日志。"
        if device_id:
            devices = self._device_history.load(
                account_key=report.account.key, window_resets_at=reset_epoch,
                exclude_device_id=self._device_id or None,
            )
            peer = next((d for d in devices if d.device_id == device_id), None)
            if peer is None:
                QMessageBox.warning(self, "无法补登", "该设备的同步记录已变化，请刷新后再试。")
                return
            device_usage = pending_device_usage(report, peer)
            target = f"{peer.device_label}（设备尾号 {peer.device_id[-6:]}）"
            note = (
                "补登汇总将同步给同账号同周期的局域网设备，不会修改官方额度。"
                "请确认对方未统计过这批记录，跨设备无法自动去重。"
            )
        pending = report.local_usage.pending_tokens
        choice = QMessageBox.question(
            self,
            "补登待归属 Token",
            f"将本次全部 {pending.total_tokens:,} 个待归属 Token（{pending.requests:,} 次请求）"
            f"补登到 {target}？\n账号 {report.account.label} · 本周期\n\n{note}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if choice != QMessageBox.StandardButton.Yes:
            return
        try:
            count = self._manual_attributions.claim(
                report.account.key,
                reset_epoch,
                report.local_usage.pending_event_ids,
                device_usage=device_usage,
            )
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "补登失败", str(error))
            return
        self.claim_pending_button.setEnabled(False)
        self.status_label.setStyleSheet("color: #4E7A51;")
        self.status_label.setText(f"已记录 {count} 条人工归属，正在重新扫描…")
        self.refresh_usage()

    def _fetch_worker(self) -> None:
        try:
            report = self._client_factory().fetch_report()
            # Saving can rescan whole session logs to archive expired cycles.
            # Keep that work off the Qt thread, just like the live query.
            try:
                self._history.save_report(report)
            except (OSError, ValueError) as error:
                history_warning = f"；账号历史未保存：{error}"
            else:
                history_warning = ""
        except Exception as error:  # noqa: BLE001 - pass safe failure to the Qt thread.
            self._results.put(("error", error, ""))
        else:
            self._results.put(("report", report, history_warning))

    def _poll_result(self) -> None:
        try:
            kind, payload, history_warning = self._results.get_nowait()
        except Empty:
            return
        self._poll_timer.stop()
        self._worker = None
        self.refresh_button.setEnabled(True)
        self.loading_bar.hide()
        if kind == "error":
            message = str(payload) or payload.__class__.__name__
            self.status_label.setText(f"读取失败：{message}")
            self.status_label.setStyleSheet("color: #B34D3F;")
            self._set_reset_credit_status(
                "unknown",
                "无法读取",
                "Codex 用量读取失败，暂时无法查看重置卡和 Credits 余额。",
            )
            return
        if not isinstance(payload, CodexUsageReport):
            self.status_label.setText("读取失败：Codex 用量结果格式无效。")
            self.status_label.setStyleSheet("color: #B34D3F;")
            self._set_reset_credit_status(
                "unknown",
                "无法读取",
                "Codex 用量结果格式无效，暂时无法查看重置卡和 Credits 余额。",
            )
            return
        if self._price_refresh and payload.local_usage.weight_version != codex_pricing.active.version:
            # The worker began before the new prices arrived.
            self.refresh_usage()
            return
        self.claim_device_selector.clear()
        self._live_report = payload
        self._last_refresh_at = monotonic()
        if self._price_refresh:
            self._price_refresh = False
            self.reload_synced_usage()
        else:
            self._cycle_user_selected = False
            self._reload_account_selector(current_key=payload.account.key)
            self._show_selected_cycle()
        if self._on_report is not None:
            try:
                self._on_report(payload)
            except Exception:  # noqa: BLE001 - usage remains visible if LAN sync fails.
                pass
        fetched = payload.fetched_at.astimezone()
        self.status_label.setText(
            f"当前登录账号已更新 · {fetched:%Y-%m-%d %H:%M:%S} · {payload.account.label}{history_warning}"
        )
        self.status_label.setStyleSheet("")

    def _reload_account_selector(
        self,
        *,
        current_key: str | None = None,
        selected_key: str | None = None,
        selected_cycle: str | None = None,
    ) -> None:
        snapshots = self._history.load()
        local_keys = {item.account_key for item in snapshots}
        remote_latest: dict[str, CodexDeviceUsageSnapshot] = {}
        for snapshot in self._device_history.load():
            previous = remote_latest.get(snapshot.account_key)
            if previous is None or snapshot.updated_at > previous.updated_at:
                remote_latest[snapshot.account_key] = snapshot
        self.account_selector.blockSignals(True)
        self.account_selector.clear()
        for snapshot in snapshots:
            current = snapshot.account_key == current_key
            suffix = "（当前）" if current else ""
            account = self._live_report.account if current and self._live_report is not None else None
            label = account.label if account is not None else snapshot.account_label
            plan = account.plan_type if account is not None else snapshot.plan_type
            self.account_selector.addItem(
                f"{label} · {_plan_label(plan)}{suffix}",
                snapshot.account_key,
            )
        for account_key, snapshot in sorted(
            remote_latest.items(),
            key=lambda item: item[1].updated_at,
            reverse=True,
        ):
            if account_key in local_keys:
                continue
            label = snapshot.account_label or f"局域网账号 {account_key[:6]}…"
            plan = f" · {_plan_label(snapshot.plan_type)}" if snapshot.plan_type else ""
            if account_key == current_key and self._live_report is not None:
                label = self._live_report.account.label
                plan = f" · {_plan_label(self._live_report.account.plan_type)}"
            suffix = "（当前）" if account_key == current_key else "（局域网）"
            self.account_selector.addItem(f"{label}{plan}{suffix}", account_key)
        if (
            self._live_report is not None
            and self._live_report.account.key == current_key
            and self.account_selector.findData(current_key) < 0
        ):
            account = self._live_report.account
            self.account_selector.addItem(
                f"{account.label} · {_plan_label(account.plan_type)}（当前）",
                account.key,
            )
        if self.account_selector.count() == 0:
            self.account_selector.addItem("尚无账号记录", None)
        preferred_key = selected_key or current_key
        if preferred_key is not None:
            index = self.account_selector.findData(preferred_key)
            if index >= 0:
                self.account_selector.setCurrentIndex(index)
        self.account_selector.blockSignals(False)
        self.account_selector.setEnabled(self.account_selector.currentData() is not None)
        selected_key = self.account_selector.currentData()
        self._reload_cycle_selector(
            selected_key if isinstance(selected_key, str) else None,
            prefer_live=current_key is not None,
            selected_cycle=selected_cycle,
        )

    def _show_selected_account(self) -> None:
        key = self.account_selector.currentData()
        if not isinstance(key, str):
            return
        self._cycle_user_selected = False
        self._reload_cycle_selector(
            key,
            prefer_live=self._live_report is not None and key == self._live_report.account.key,
        )
        self._show_selected_cycle()

    def _reload_cycle_selector(
        self,
        account_key: str | None,
        *,
        prefer_live: bool,
        selected_cycle: str | None = None,
    ) -> None:
        self.cycle_selector.blockSignals(True)
        self.cycle_selector.clear()
        self._cycle_snapshots = {}
        self._remote_cycles = {}
        live_reset: str | None = None
        known_reset_epochs: set[int] = set()
        cycles: list[tuple[float, float, str, str]] = []
        if (
            account_key is not None
            and self._live_report is not None
            and self._live_report.account.key == account_key
        ):
            window = self._live_report.primary_limit.primary
            live_reset = window.resets_at.isoformat() if window is not None and window.resets_at else None
            if window is not None and window.resets_at is not None:
                known_reset_epochs.add(int(window.resets_at.timestamp()))
            self.cycle_selector.addItem(
                _live_cycle_label(window),
                "__live__",
            )
        if account_key is not None:
            for snapshot in self._history.load_cycles(account_key):
                reset = _parse_snapshot_time(snapshot.resets_at)
                reset_epoch = int(reset.timestamp()) if reset is not None else 0
                if live_reset is not None and any(abs(reset_epoch - known) <= 10 for known in known_reset_epochs):
                    continue
                if reset is not None:
                    known_reset_epochs.add(reset_epoch)
                identifier = f"snapshot:{snapshot.resets_at or snapshot.updated_at}"
                self._cycle_snapshots[identifier] = snapshot
                updated = _parse_snapshot_time(snapshot.updated_at)
                cycles.append((reset_epoch, updated.timestamp() if updated else 0, _snapshot_cycle_label(snapshot), identifier))

            remote_groups: list[list[CodexDeviceUsageSnapshot]] = []
            seen_idle_devices: set[tuple[str, int | None]] = set()
            for snapshot in self._device_history.load(
                account_key=account_key,
                exclude_device_id=self._device_id or None,
            ):
                idle_key = (snapshot.device_id, snapshot.window_duration_minutes)
                if is_codex_unstarted_device_cycle(snapshot):
                    if idle_key in seen_idle_devices:
                        continue
                    seen_idle_devices.add(idle_key)
                if any(abs(snapshot.window_resets_at - known) <= 10 for known in known_reset_epochs):
                    continue
                group = next(
                    (items for items in remote_groups
                     if abs(items[0].window_resets_at - snapshot.window_resets_at) <= 10),
                    None,
                )
                if group is None:
                    remote_groups.append([snapshot])
                elif not any(item.device_id == snapshot.device_id for item in group):
                    group.append(snapshot)
            for devices in remote_groups:
                ordered = tuple(sorted(devices, key=lambda item: item.updated_at, reverse=True))
                reset_epoch = ordered[0].window_resets_at
                identifier = f"remote:{reset_epoch}"
                self._remote_cycles[identifier] = ordered
                reset = datetime.fromtimestamp(reset_epoch, UTC)
                updated = _parse_snapshot_time(ordered[0].updated_at)
                label = f"局域网 · {_cycle_range(reset, ordered[0].window_duration_minutes)} · 最后同步"
                cycles.append((reset_epoch, updated.timestamp() if updated else 0, label, identifier))
            for _, _, label, identifier in sorted(cycles, reverse=True):
                self.cycle_selector.addItem(label, identifier)
        if self.cycle_selector.count() == 0:
            self.cycle_selector.addItem("尚无周期记录", None)
        elif selected_cycle is not None and self.cycle_selector.findData(selected_cycle) >= 0:
            self.cycle_selector.setCurrentIndex(self.cycle_selector.findData(selected_cycle))
        elif prefer_live:
            live_index = self.cycle_selector.findData("__live__")
            if live_index >= 0:
                selected_index = live_index
                live_time = _parse_snapshot_time(live_reset)
                if live_time is not None and self._live_report is not None:
                    newer = [
                        cycle for cycle in cycles
                        if cycle[0] > live_time.timestamp() + 10
                        and cycle[1] > self._live_report.fetched_at.timestamp()
                    ]
                    if newer:
                        selected_index = self.cycle_selector.findData(max(newer)[3])
                self.cycle_selector.setCurrentIndex(selected_index)
        if selected_cycle is not None and self.cycle_selector.findData(selected_cycle) < 0:
            self._cycle_user_selected = False
        self.cycle_selector.setEnabled(self.cycle_selector.currentData() is not None)
        self.cycle_selector.blockSignals(False)

    def _cycle_selection_changed(self) -> None:
        self._cycle_user_selected = True
        self._show_selected_cycle()

    def _show_selected_cycle(self) -> None:
        identifier = self.cycle_selector.currentData()
        if identifier == "__live__" and self._live_report is not None:
            self._show_report(self._live_report)
            return
        if isinstance(identifier, str):
            snapshot = self._cycle_snapshots.get(identifier)
            if snapshot is not None:
                self._show_snapshot(snapshot)
                return
            devices = self._remote_cycles.get(identifier)
            if devices:
                self._show_remote_cycle(devices)
                return
        self._set_credit_cycle("", None, "")
        self._model_detail_devices = ()
        self.model_details_button.setEnabled(False)
        if self._model_details_dialog is not None:
            self._model_details_dialog.set_devices((), weighted_available=False)

    def _show_report(self, report: CodexUsageReport) -> None:
        self.current_account_label.setText(
            f"当前登录 · {report.account.label} · {_plan_label(report.account.plan_type)}"
        )
        summary = CodexCreditSummary.from_report(report)
        window = report.primary_limit.primary
        reset_epoch = int(window.resets_at.timestamp()) if window and window.resets_at else None
        references = []
        if reset_epoch and (summary.reset_count or 0) > len(summary.reset_expiries):
            references = [
                (peer.updated_at, "局域网同步", peer.credit_summary)
                for peer in self._device_history.load(
                    account_key=report.account.key, window_resets_at=reset_epoch,
                    exclude_device_id=self._device_id or None,
                )
                if peer.credit_summary is not None
            ]
        self._show_credit_summary(
            summary, "当前账号", report.fetched_at.isoformat(), live=True, references=references,
        )
        self._clear_quota_rows()
        for limit in report.rate_limits:
            self._add_limit_rows(limit)
        summary = report.account_tokens
        self.account_lifetime_label.setText(
            "累计  " + (_number(summary.lifetime_tokens) if summary.lifetime_tokens is not None else "—")
        )
        recent_tokens = sum(item.tokens for item in report.daily_usage[-7:])
        self.account_recent_label.setText(
            f"最近 {min(7, len(report.daily_usage))} 个有记录日  {_number(recent_tokens)}"
            if report.daily_usage
            else "最近记录  —"
        )
        if report.account_tokens_warning:
            self.account_recent_label.setText(report.account_tokens_warning)
        self.account_recent_label.setWordWrap(True)
        self.account_streak_label.setText(
            f"连续使用  {summary.current_streak_days} 天"
            if summary.current_streak_days is not None
            else "连续使用  —"
        )
        local = report.local_usage
        tokens = local.tokens
        self.local_total_label.setText(
            f"Token  {_number(tokens.total_tokens)}"
            if _has_device_usage(local.scan_status, tokens.total_tokens, tokens.requests)
            else "Token  —（未发现当前账号/周期匹配记录）"
        )
        self.local_breakdown_label.setText(
            "输入 / 输出 / 缓存  "
            f"{_number(tokens.input_tokens)} / {_number(tokens.output_tokens)} / "
            f"{_number(tokens.cached_input_tokens)}"
        )
        self.local_breakdown_label.setToolTip(
            "缓存 Token 已包含在输入中，推理 Token 已包含在输出中，不重复累加。\n"
            f"缓存写入：{_number(tokens.cache_write_input_tokens)}；"
            f"推理输出：{_number(tokens.reasoning_output_tokens)}。\n"
            "总量优先采用日志报告值，缺失时使用输入 + 输出。"
        )
        self.local_requests_label.setText(f"模型请求  {_number(tokens.requests)}")
        self.local_weighted_label.setText(_weighted_usage_label(local.weighted_credits, local.weighted_complete))
        self.local_attribution_label.setText(
            f"待归属 {_number(local.pending_tokens.total_tokens)} Token · "
            f"标签异常 {_number(local.anomaly_tokens.total_tokens)} Token"
        )
        self.claim_pending_button.setEnabled(bool(local.pending_event_ids) and self._worker is None)
        self.claim_pending_button.setVisible(True)
        self.local_models_label.setText(_model_usage_label(local.model_usage))
        self.local_speed_label.setText(
            "速度占比  " + _speed_usage_label(local.fast_uses, local.standard_uses, local.model_usage, local.tokens.requests)
        )
        self.local_reasoning_label.setText(
            "推理强度  " + _reasoning_usage_label(local.reasoning_usage)
        )
        self.local_scan_label.setText(
            "日志匹配  "
            + _scan_status_label(local.scan_status, local.files_scanned, local.files_skipped)
        )
        change = local.observed_quota_change
        if change is None:
            self.local_quota_change_label.setText("本机记录期间的账号整体额度变化  —")
        else:
            self.local_quota_change_label.setText(
                f"本机记录期间，账号整体已用额度 +{_percent(change)} 个百分点"
                "（非单机归因）"
            )
        self._set_credit_cycle(report.account.key, reset_epoch, report.account.label)
        self._show_synced_devices(
            account_key=report.account.key,
            reset_epoch=reset_epoch,
            live=True,
            local_tokens=tokens,
            local_models=local.model_usage,
            local_fast_uses=local.fast_uses,
            local_standard_uses=local.standard_uses,
            local_reasoning_usage=local.reasoning_usage,
            local_scan_status=local.scan_status,
            local_files_scanned=local.files_scanned,
            local_files_skipped=local.files_skipped,
            local_weighted_credits=local.weighted_credits,
            local_weighted_complete=local.weighted_complete,
            local_weight_version=local.weight_version,
            account_used_percent=(window.used_percent if window is not None else None),
        )

    def _show_snapshot(self, snapshot: CodexAccountSnapshot) -> None:
        self.claim_device_selector.hide()
        self.undo_claim_button.hide()
        self.claim_pending_button.setVisible(False)
        self.claim_pending_button.setEnabled(False)
        self.current_account_label.setText(
            f"历史快照 · {snapshot.account_label} · {_plan_label(snapshot.plan_type)}"
        )
        self._clear_quota_rows()
        reset = _parse_snapshot_time(snapshot.resets_at)
        remote_quota = None
        candidates = ()
        if reset is not None:
            local_updated = _parse_snapshot_time(snapshot.updated_at)
            candidates = self._device_history.load(
                account_key=snapshot.account_key,
                window_resets_at=int(reset.timestamp()),
                exclude_device_id=self._device_id or None,
            )
            for candidate in candidates:
                updated = _parse_snapshot_time(candidate.updated_at)
                if candidate.account_used_percent is not None and updated is not None and (
                    local_updated is None or updated > local_updated
                ) and (remote_quota is None or updated > _parse_snapshot_time(remote_quota.updated_at)):
                    remote_quota = candidate
        self._set_credit_cycle(snapshot.account_key, int(reset.timestamp()) if reset else None, snapshot.account_label)
        self._show_saved_credits(candidates, snapshot)
        used_percent = remote_quota.account_used_percent if remote_quota else snapshot.used_percent
        if remote_quota is not None:
            self.current_account_label.setText(
                f"局域网额度 · {snapshot.account_label} · 本机 Token 为历史记录"
            )
        window = CodexRateWindow(
            used_percent=used_percent,
            window_duration_minutes=snapshot.window_duration_minutes,
            resets_at=reset,
        )
        self._add_window_row("Codex", window, historical=True)
        self.account_lifetime_label.setText(
            "累计  "
            + (_number(snapshot.account_lifetime_tokens) if snapshot.account_lifetime_tokens is not None else "—")
        )
        self.account_recent_label.setText(f"最后更新  {_format_snapshot_date(snapshot.updated_at)}")
        self.account_streak_label.setText("切换回该账号后可刷新最新数据")
        if remote_quota is not None:
            self.account_streak_label.setText(
                f"额度同步于 {_format_snapshot_date(remote_quota.updated_at)} · {remote_quota.device_label}"
            )
        self.local_total_label.setText(
            f"Token  {_number(snapshot.local_tokens)}"
            if _has_device_usage(
                snapshot.local_scan_status,
                snapshot.local_tokens,
                snapshot.local_requests,
            )
            else "Token  —（无可确认的匹配记录）"
        )
        self.local_breakdown_label.setText(
            "输入 / 输出 / 缓存  "
            f"{_number(snapshot.local_input_tokens)} / {_number(snapshot.local_output_tokens)} / "
            f"{_number(snapshot.local_cached_input_tokens)}"
        )
        self.local_requests_label.setText(f"模型请求  {_number(snapshot.local_requests)}")
        self.local_weighted_label.setText(
            _weighted_usage_label(
                (
                    snapshot.local_weighted_credits
                    if snapshot.local_weight_version == codex_pricing.active.version
                    else None
                ),
                snapshot.local_weighted_complete,
            )
        )
        self.local_attribution_label.setText(
            f"待归属 {_number(snapshot.local_pending_tokens)} Token · "
            f"标签异常 {_number(snapshot.local_anomaly_tokens)} Token"
        )
        self.local_models_label.setText(_model_usage_label(snapshot.local_model_usage))
        self.local_speed_label.setText(
            "速度占比  "
            + _speed_usage_label(snapshot.local_fast_uses, snapshot.local_standard_uses, snapshot.local_model_usage, snapshot.local_requests)
        )
        self.local_reasoning_label.setText(
            "推理强度  " + _reasoning_usage_label(snapshot.local_reasoning_usage)
        )
        self.local_scan_label.setText(
            "日志匹配  "
            + _scan_status_label(
                snapshot.local_scan_status,
                snapshot.local_files_scanned,
                snapshot.local_files_skipped,
                tokens=snapshot.local_tokens,
                requests=snapshot.local_requests,
            )
        )
        if snapshot.observed_quota_change is None:
            self.local_quota_change_label.setText("本机记录期间的账号整体额度变化  —")
        else:
            self.local_quota_change_label.setText(
                "本机记录期间，账号整体已用额度 "
                f"+{_percent(snapshot.observed_quota_change)} 个百分点（非单机归因）"
            )
        self._show_synced_devices(
            account_key=snapshot.account_key,
            reset_epoch=int(reset.timestamp()) if reset is not None else None,
            local_tokens=CodexTokenUsage(
                input_tokens=snapshot.local_input_tokens,
                cached_input_tokens=snapshot.local_cached_input_tokens,
                output_tokens=snapshot.local_output_tokens,
                total_tokens=snapshot.local_tokens,
                requests=snapshot.local_requests,
            ),
            local_models=snapshot.local_model_usage,
            local_fast_uses=snapshot.local_fast_uses,
            local_standard_uses=snapshot.local_standard_uses,
            local_reasoning_usage=snapshot.local_reasoning_usage,
            local_scan_status=snapshot.local_scan_status,
            local_files_scanned=snapshot.local_files_scanned,
            local_files_skipped=snapshot.local_files_skipped,
            local_weighted_credits=snapshot.local_weighted_credits,
            local_weighted_complete=snapshot.local_weighted_complete,
            local_weight_version=snapshot.local_weight_version,
            account_used_percent=used_percent,
        )

    def _show_remote_cycle(
        self,
        devices: tuple[CodexDeviceUsageSnapshot, ...],
    ) -> None:
        self.claim_device_selector.hide()
        self.undo_claim_button.hide()
        self.claim_pending_button.setVisible(False)
        self.claim_pending_button.setEnabled(False)
        latest = max(devices, key=lambda item: item.updated_at)
        label = latest.account_label or f"局域网账号 {latest.account_key[:6]}…"
        self.current_account_label.setText(f"局域网同步 · {label}")
        self._clear_quota_rows()
        reset = datetime.fromtimestamp(latest.window_resets_at, UTC)
        self._set_credit_cycle(latest.account_key, latest.window_resets_at, label)
        self._show_saved_credits(devices)
        used_percent = latest.account_used_percent
        if used_percent is not None:
            self._add_window_row(
                "Codex",
                CodexRateWindow(
                    used_percent=used_percent,
                    window_duration_minutes=latest.window_duration_minutes,
                    resets_at=reset,
                ),
                historical=reset <= datetime.now(UTC),
            )
        self.account_lifetime_label.setText("累计  —")
        self.account_recent_label.setText(f"最后同步  {_format_snapshot_date(latest.updated_at)}")
        self.account_streak_label.setText("该账号无需在本机登录即可查看局域网汇总")
        self.local_total_label.setText("Token  —（本机无该账号记录）")
        self.local_breakdown_label.setText("输入 / 输出 / 缓存  —")
        self.local_requests_label.setText("模型请求  —")
        self.local_weighted_label.setText("加权  —")
        self.local_attribution_label.setText("待归属 / 标签异常  —")
        self.local_models_label.setText("常用模型  —")
        self.local_speed_label.setText("速度占比  —")
        self.local_reasoning_label.setText("推理强度  —")
        self.local_scan_label.setText("日志匹配  本机未登录该账号")
        self.local_quota_change_label.setText("账号额度来自最近一次局域网同步")
        incoming = tuple(c for source in devices for c in source.device_claims)
        devices = apply_device_claims(devices, incoming)
        known_devices = tuple(
            item
            for item in devices
            if _has_device_usage(item.scan_status, item.total_tokens, item.requests)
        )
        total_tokens = sum(item.total_tokens for item in known_devices)
        total_requests = sum(item.requests for item in known_devices)
        self.synced_devices_label.setText(f"局域网同步  已同步 {len(devices)} 台设备")
        self.synced_devices_label.setToolTip("、".join(item.device_label for item in devices))
        self.all_devices_total_label.setText(
            f"已知设备合计  {_number(total_tokens)} Token · {_number(total_requests)} 次模型请求"
            if known_devices
            else "已知设备合计  —（无可确认 Token）"
        )
        self._show_device_ranking(
            local_tokens=CodexTokenUsage(),
            local_models=(),
            local_fast_uses=0,
            local_standard_uses=0,
            local_reasoning_usage=(),
            local_scan_status="unknown",
            local_files_scanned=0,
            local_files_skipped=0,
            local_weighted_credits=None,
            local_weighted_complete=False,
            local_weight_version=None,
            devices=devices,
            account_used_percent=used_percent,
            include_local=False,
        )

    def reload_synced_usage(self, account_key: str | None = None) -> None:
        selected = self.account_selector.currentData()
        cycle = self.cycle_selector.currentData() if self._cycle_user_selected else None
        current_key = self._live_report.account.key if self._live_report is not None else None
        self._reload_account_selector(
            current_key=current_key,
            selected_key=selected if isinstance(selected, str) else account_key,
            selected_cycle=cycle if isinstance(cycle, str) else None,
        )
        if self._live_report is None:
            self._show_selected_cycle()
            return
        if (
            self.account_selector.currentData() == self._live_report.account.key
            and self.cycle_selector.currentData() == "__live__"
        ):
            self._show_report(self._live_report)
        else:
            self._show_selected_cycle()

    def _show_synced_devices(
        self,
        *,
        live: bool = False,
        account_key: str,
        reset_epoch: int | None,
        local_tokens: CodexTokenUsage,
        local_models: tuple[CodexModelUsage, ...],
        local_fast_uses: int,
        local_standard_uses: int,
        local_reasoning_usage: tuple[CodexReasoningUsage, ...],
        local_scan_status: str,
        local_files_scanned: int,
        local_files_skipped: int,
        local_weighted_credits: float | None,
        local_weighted_complete: bool,
        local_weight_version: int | None,
        account_used_percent: float | None,
    ) -> None:
        if reset_epoch is None:
            self.claim_device_selector.hide()
            self.undo_claim_button.hide()
            self.synced_devices_label.setText("局域网同步  当前额度周期未知")
            self.all_devices_total_label.setText("多电脑合计  —")
            self.quota_attribution_label.setText("额度归属  当前额度周期未知")
            self._model_detail_devices = ()
            self.model_details_button.setEnabled(False)
            if self._model_details_dialog is not None:
                self._model_details_dialog.set_devices((), weighted_available=False)
            self._set_device_ranking_lines(("当前额度周期未知，无法生成排名",))
            return
        devices = self._device_history.load(
            account_key=account_key,
            window_resets_at=reset_epoch,
            exclude_device_id=self._device_id or None,
        )
        try:
            claims = self._manual_attributions.device_claims(account_key, reset_epoch)
        except ValueError as error:
            claims = ()
            self.local_attribution_label.setText(str(error))
            self.claim_pending_button.setEnabled(False)
        if live:
            self._show_claim_controls(devices, claims)
        synced_count = len(devices)
        incoming = tuple(c for source in devices for c in source.device_claims)
        for_local = tuple(c for c in incoming if c.device_id == self._device_id)
        for_others = tuple(c for c in incoming if c.device_id != self._device_id)
        devices = self._manual_attributions.display_devices(devices, claims + for_others)
        if for_local:
            # Merge only for display. Keep the report sent to peers and the raw history intact.
            base = CodexDeviceUsageSnapshot(
                account_key=account_key, window_resets_at=reset_epoch,
                window_duration_minutes=for_local[0].window_duration_minutes,
                updated_at=for_local[0].updated_at, device_id=self._device_id,
                device_label=self._device_label, **asdict(local_tokens),
                model_usage=local_models, reasoning_usage=local_reasoning_usage,
                fast_uses=local_fast_uses, standard_uses=local_standard_uses,
                weight_version=local_weight_version, weighted_credits=local_weighted_credits,
                weighted_complete=local_weighted_complete, scan_status=local_scan_status,
            )
            adjusted, = apply_device_claims((base,), for_local)
            local_tokens = adjusted.tokens
            local_models = adjusted.model_usage
            local_reasoning_usage = adjusted.reasoning_usage
            local_fast_uses, local_standard_uses = adjusted.fast_uses, adjusted.standard_uses
            local_weight_version = adjusted.weight_version
            local_weighted_complete = adjusted.weighted_complete
            local_weighted_credits = adjusted.weighted_credits
            local_scan_status = adjusted.scan_status
            self.local_total_label.setText(f"Token  {adjusted.total_tokens:,}")
            self.local_breakdown_label.setText(
                f"输入 / 输出 / 缓存  {adjusted.input_tokens:,} / {adjusted.output_tokens:,} / "
                f"{adjusted.cached_input_tokens:,}"
            )
            self.local_breakdown_label.setToolTip(
                f"本机日志 {base.total_tokens:,} Token，收到补登 {adjusted.total_tokens - base.total_tokens:,} Token"
            )
            self.local_requests_label.setText(f"模型请求  {adjusted.requests:,}")
            self.local_weighted_label.setText(_weighted_usage_label(
                adjusted.weighted_credits, adjusted.weighted_complete,
            ))
            self.local_models_label.setText(_model_usage_label(local_models))
            self.local_speed_label.setText("速度占比  " + _speed_usage_label(
                local_fast_uses, local_standard_uses, local_models, adjusted.requests,
            ))
            self.local_reasoning_label.setText("推理强度  " + _reasoning_usage_label(local_reasoning_usage))
            self.local_attribution_label.setText(
                self.local_attribution_label.text() + f" · 收到补登 {adjusted.total_tokens - base.total_tokens:,} Token"
            )
        if not devices:
            self.synced_devices_label.setText("局域网同步  尚未同步其他电脑")
            self.all_devices_total_label.setText(
                f"已知设备合计  {_number(local_tokens.total_tokens)} Token（仅本机）"
                if _has_device_usage(
                    local_scan_status,
                    local_tokens.total_tokens,
                    local_tokens.requests,
                )
                else "已知设备合计  —（本机无可确认 Token）"
            )
            self.synced_devices_label.setToolTip("点击“连接电脑”并输入对方局域网 IPv4")
            self._show_device_ranking(
                local_tokens=local_tokens,
                local_models=local_models,
                local_fast_uses=local_fast_uses,
                local_standard_uses=local_standard_uses,
                local_reasoning_usage=local_reasoning_usage,
                local_scan_status=local_scan_status,
                local_files_scanned=local_files_scanned,
                local_files_skipped=local_files_skipped,
                local_weighted_credits=local_weighted_credits,
                local_weighted_complete=local_weighted_complete,
                local_weight_version=local_weight_version,
                devices=(),
                account_used_percent=account_used_percent,
            )
            return
        combined = CodexTokenUsage()
        known_count = 0
        if _has_device_usage(local_scan_status, local_tokens.total_tokens, local_tokens.requests):
            combined += local_tokens
            known_count += 1
        for device in devices:
            if _has_device_usage(device.scan_status, device.total_tokens, device.requests):
                combined += device.tokens
                known_count += 1
        labels = "、".join(device.device_label for device in devices)
        for source in devices:
            for correction in source.device_claims:
                labels += f"\n{source.device_label} → {correction.device_label}  {correction.total_tokens:,} Token"
        sync_text = f"局域网同步  已同步 {synced_count} 台其他电脑"
        if claims or incoming:
            sync_text += f" · 含设备补登 {sum(c.total_tokens for c in claims + incoming):,} Token"
        self.synced_devices_label.setText(sync_text)
        self.synced_devices_label.setToolTip(labels)
        self.all_devices_total_label.setText(
            (
                f"已知设备合计  {_number(combined.total_tokens)} Token · "
                f"{_number(combined.requests)} 次模型请求"
            )
            if known_count
            else "已知设备合计  —（无可确认 Token）"
        )
        self._show_device_ranking(
            local_tokens=local_tokens,
            local_models=local_models,
            local_fast_uses=local_fast_uses,
            local_standard_uses=local_standard_uses,
            local_reasoning_usage=local_reasoning_usage,
            local_scan_status=local_scan_status,
            local_files_scanned=local_files_scanned,
            local_files_skipped=local_files_skipped,
            local_weighted_credits=local_weighted_credits,
            local_weighted_complete=local_weighted_complete,
            local_weight_version=local_weight_version,
            devices=devices,
            account_used_percent=account_used_percent,
        )

    def _show_device_ranking(
        self,
        *,
        local_tokens: CodexTokenUsage,
        local_models: tuple[CodexModelUsage, ...],
        local_fast_uses: int,
        local_standard_uses: int,
        local_reasoning_usage: tuple[CodexReasoningUsage, ...],
        local_scan_status: str,
        local_files_scanned: int,
        local_files_skipped: int,
        local_weighted_credits: float | None,
        local_weighted_complete: bool,
        local_weight_version: int | None,
        devices: tuple[CodexDeviceUsageSnapshot, ...],
        account_used_percent: float | None,
        include_local: bool = True,
    ) -> None:
        entries = []
        if include_local:
            entries.append(
                (
                    self._device_label + "（本机）",
                    local_tokens.total_tokens,
                    local_tokens.requests,
                    local_models,
                    local_fast_uses,
                    local_standard_uses,
                    local_reasoning_usage,
                    local_scan_status,
                    local_files_scanned,
                    local_files_skipped,
                    local_weighted_credits,
                    local_weighted_complete,
                    local_weight_version,
                    local_tokens,
                )
            )
        entries.extend(
            (
                device.device_label,
                device.total_tokens,
                device.requests,
                device.model_usage,
                device.fast_uses,
                device.standard_uses,
                device.reasoning_usage,
                device.scan_status,
                device.files_scanned,
                device.files_skipped,
                device.weighted_credits,
                device.weighted_complete,
                device.weight_version,
                device.tokens,
            )
            for device in devices
        )
        entries = [
            (
                *item,
                estimate_codex_device_weight(
                    item[13],
                    item[3],
                    fast_uses=item[4],
                    standard_uses=item[5],
                    weighted_credits=item[10],
                    weighted_complete=item[11],
                    weight_version=item[12],
                ),
            )
            for item in entries
        ]
        lines: list[str] = []
        known_entries = [
            item for item in entries if _has_device_usage(item[7], item[1], item[2])
        ]
        known_total = sum(item[1] for item in known_entries)
        incomplete = len(known_entries) != len(entries)
        self.quota_attribution_label.setText(
            _quota_attribution_label(account_used_percent, known_total, incomplete)
        )
        weighted_available = bool(known_entries) and all(item[14].value is not None for item in known_entries)
        known_weighted = (
            sum(float(item[14].value or 0) for item in known_entries)
            if weighted_available
            else 0.0
        )
        weighted_available = weighted_available and known_weighted > 0
        approximate = weighted_available and any(item[14].approximate for item in known_entries)
        can_rank = weighted_available or known_total > 0
        entries.sort(
            key=lambda item: (
                not _has_device_usage(item[7], item[1], item[2]),
                -float(item[14].value or 0) if weighted_available else -item[1],
                item[0].casefold(),
            )
        )
        self._model_detail_devices = tuple(
            _ModelDetailDevice(
                label=(
                    f"{_device_rank_icon(rank)} {item[0]}"
                    if can_rank and _has_device_usage(item[7], item[1], item[2])
                    else f"• {item[0]}"
                ),
                tokens=item[13],
                models=item[3],
                fast_uses=item[4],
                standard_uses=item[5],
                weighted_credits=item[10],
                weighted_complete=item[11],
                weight_version=item[12],
                estimate=item[14],
            )
            for rank, item in enumerate(entries, 1)
        )
        self._model_details_weighted = weighted_available
        self.model_details_button.setEnabled(bool(self._model_detail_devices))
        if self._model_details_dialog is not None:
            self._model_details_dialog.set_devices(
                self._model_detail_devices, weighted_available=weighted_available,
            )
        if can_rank and not weighted_available:
            self.device_ranking_title.setText("同账号设备 Token 排名（权重不足）")
            if account_used_percent is not None:
                self.quota_attribution_label.setText(
                    f"额度归属  账号已用 {_percent(account_used_percent)}%；模型明细不足，暂无法分配"
                )
        elif known_entries and not can_rank:
            self.device_ranking_title.setText("同账号设备用量（暂无法排名）")
            if account_used_percent is not None:
                self.quota_attribution_label.setText(
                    f"额度归属  账号已用 {_percent(account_used_percent)}%；加权数据不足，无法分配"
                )
        else:
            self.device_ranking_title.setText("同账号设备用量排名（预估）")
        for rank, (
            label,
            tokens,
            requests,
            models,
            fast_uses,
            standard_uses,
            reasoning_usage,
            scan_status,
            files_scanned,
            files_skipped,
            weighted,
            weighted_complete,
            weight_version,
            token_details,
            weight_estimate,
        ) in enumerate(
            entries[:8],
            1,
        ):
            has_usage = _has_device_usage(scan_status, tokens, requests)
            medal = (
                _device_rank_icon(rank)
                if can_rank and has_usage else "•"
            )
            estimate = _estimated_quota_share(
                float(weight_estimate.value or 0) if weighted_available else 0,
                known_weighted if weighted_available else 0,
                account_used_percent,
            )
            token_share = _share_percent(tokens, known_total) if has_usage else "—"
            if not has_usage:
                weighted_share = "—"
            elif not weighted_available:
                weighted_share = "不可用（模型明细不足）"
            else:
                weighted_share = _share_percent(float(weight_estimate.value or 0), known_weighted)
                if approximate:
                    weighted_share += "（近似）"
            model = models[0] if models else None
            model_suffix = (
                f"常用 {model.model}（{_number(model.uses)} 次）"
                if model is not None
                else "常用模型 —"
            )
            quota_suffix = (
                f"按已知设备折算约 {estimate} 额度" if estimate != "—" and has_usage else "预估额度 —"
            )
            token_summary = (
                f"{_number(tokens)} Token"
                if has_usage
                else f"Token —（{_scan_status_short(scan_status)}）"
            )
            line = (
                f"{medal} {label}  {token_summary} · {quota_suffix}\n"
                f"    Token 占比 {token_share} · 加权占比 {weighted_share}\n"
                f"    {_number(requests)} 次模型请求 · {model_suffix} · "
                f"速度 {_speed_usage_label(fast_uses, standard_uses, models, requests)}\n"
                f"    推理强度 {_reasoning_usage_label(reasoning_usage)}"
            )
            if not has_usage:
                line += "\n    日志 " + _scan_status_label(
                    scan_status,
                    files_scanned,
                    files_skipped,
                    tokens=tokens,
                    requests=requests,
                )
            lines.append(line)
        if len(entries) > 8:
            lines.append(f"…还有 {len(entries) - 8} 台设备")
        self._set_device_ranking_lines(tuple(lines))

    def _show_model_details(self) -> None:
        if self._model_details_dialog is None:
            dialog = CodexModelDetailsDialog(self)
            dialog.finished.connect(self._clear_model_details)
            self._model_details_dialog = dialog
        dialog = self._model_details_dialog
        dialog.set_devices(self._model_detail_devices, weighted_available=self._model_details_weighted)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _clear_model_details(self, _result: int) -> None:
        self._model_details_dialog = None

    def _set_device_ranking_lines(self, lines: tuple[str, ...]) -> None:
        self.device_ranking_list.clear()
        for line in lines:
            item = QListWidgetItem(line, self.device_ranking_list)
            item.setSizeHint(QSize(0, 100 if line.count("\n") >= 3 else 84 if "\n" in line else 30))
        visible_rows = max(1, min(len(lines), 4))
        self.device_ranking_list.setFixedHeight(min(418, 10 + visible_rows * 102))

    def _connect_device(self) -> None:
        if self._on_connect_device is not None:
            self._on_connect_device()

    def _set_credit_cycle(self, account: str, reset: int | None, label: str) -> None:
        self._credit_cycle = (account, reset, label) if reset else None
        self.refresh_credit_usage()

    def refresh_credit_usage(self) -> None:
        self.credit_usage_button.setEnabled(False)
        if self._credit_cycle is None:
            self.credit_spend_label.clear()
            if self._credit_dialog:
                self._credit_dialog.hide()
            return
        account, reset, label = self._credit_cycle
        try:
            usage = self._credit_tracker.usage(account, reset)
        except (sqlite3.Error, OSError, ValueError):
            self.credit_spend_label.setText("Credits 记录暂时无法读取")
            if self._credit_dialog:
                self._credit_dialog.hide()
            return
        self.credit_spend_label.setText(summary_text(usage))
        self.credit_usage_button.setEnabled(True)
        if self._credit_dialog:
            self._credit_dialog.display(account, label, usage)

    def _show_credit_usage(self) -> None:
        if self._credit_dialog is None:
            self._credit_dialog = CreditUsageDialog(self._credit_tracker, self)
            self._credit_dialog.owners_changed.connect(self.refresh_credit_usage)
        self.refresh_credit_usage()
        if self.credit_usage_button.isEnabled():
            self._credit_dialog.show()
            self._credit_dialog.raise_()
            self._credit_dialog.activateWindow()

    def _show_saved_credits(
        self,
        devices: tuple[CodexDeviceUsageSnapshot, ...],
        local: CodexAccountSnapshot | None = None,
    ) -> None:
        # Credits belong to the account. Never sum balances across devices or
        # let an older client without these fields hide a dated observation.
        observations = [
            (item.updated_at, "局域网同步", item.credit_summary)
            for item in devices if item.credit_summary is not None
        ]
        if local is not None and local.credit_summary is not None:
            observations.append((local.updated_at, "历史快照", local.credit_summary))
        if not observations:
            self._set_reset_credit_status(
                "historical", "未同步" if devices else "无记录",
                "请将登录该账号的电脑更新到新版并刷新用量。" if devices
                else "该周期未记录重置卡和 Credits 余额。",
            )
            return
        updated, source, summary = max(
            observations, key=lambda row: (_parse_snapshot_time(row[0]) or datetime.min.replace(tzinfo=UTC)).timestamp(),
        )
        self._show_credit_summary(summary, source, updated, references=observations)

    def _show_credit_summary(
        self, summary: CodexCreditSummary, source: str, updated: str, *, live: bool = False,
        references: list[tuple[str, str, CodexCreditSummary]] | None = None,
    ) -> None:
        count = summary.reset_count
        cards = "未提供" if count is None else f"{count:,} 张"
        balance = "未提供"
        if summary.unlimited:
            balance = "不限量"
        elif summary.balance is not None:
            amount = Decimal(summary.balance)
            balance = f"{amount:,.2f}".rstrip("0").rstrip(".")
            if 0 < abs(amount) < Decimal("0.01"):
                balance = format(amount, "f").rstrip("0")

        if count is None:
            state = "unknown"
            detail = "Codex 未返回重置卡数量，可能尚未向该账号提供。"
        elif count == 0:
            state = "empty"
            detail = "暂无可用重置卡。"
        else:
            state = "available"
            expiries = summary.reset_expiries
            note = ""
            if len(expiries) < count and references:
                # The snapshots contain no card IDs. Show corroborating dates
                # only as a labelled reference, never as a new primary reading.
                stamp = _parse_snapshot_time(updated)
                latest = None
                for when, origin, other in references:
                    seen = _parse_snapshot_time(when)
                    if (not stamp or not seen or other.reset_count != count
                            or len(other.reset_expiries) != count
                            or abs(seen.timestamp() - stamp.timestamp()) > 3600
                            or min(other.reset_expiries) <= max(seen.timestamp(), stamp.timestamp())
                            or not Counter(summary.reset_expiries) <= Counter(other.reset_expiries)):
                        continue
                    if latest is None or seen.timestamp() > latest:
                        latest = seen.timestamp()
                        expiries = other.reset_expiries
                        note = f"（参考{origin} {seen.astimezone():%H:%M}）"
            dates = [
                datetime.fromtimestamp(epoch, UTC).astimezone().strftime("%Y-%m-%d %H:%M")
                for epoch in expiries
            ]
            if not dates:
                detail = "重置卡到期时间暂未查到，下次刷新时会重新查询。"
            else:
                if count > len(dates):
                    dates.append(f"{count - len(dates)} 张未提供到期时间")
                detail = "到期时间  " + "   ·   ".join(dates) + note

        self._set_reset_credit_status(
            state if live else "historical",
            f"{source}\n{_format_snapshot_date(updated)}",
            detail,
            title=f"重置卡  {cards}     ·     Credits 余额  {balance}",
        )
        tip = "仅展示记录时的余额和可用重置卡。请在登录该账号的 Codex 官方客户端使用重置卡。"
        if summary.balance is not None and not summary.unlimited:
            tip += f"\nCredits 原始余额  {summary.balance}"
        self.reset_status_card.setToolTip(tip)

    def _set_reset_credit_status(
        self,
        state: str,
        badge: str,
        detail: str,
        *,
        title: str = "重置卡  —     ·     Credits 余额  —",
    ) -> None:
        self.reset_status_card.setToolTip("")
        self.reset_status_title_label.setText(title)
        palette = {
            "pending": ("#FBF7F2", "#E8DED5", "#4B4641", "#8F8680", "#F0E8E1"),
            "available": ("#F1F7F2", "#BDD3C1", "#3F6746", "#55765B", "#DDEBDF"),
            "empty": ("#FBF7F2", "#E8DED5", "#4B4641", "#8F8680", "#F0E8E1"),
            "unknown": ("#FFF8E8", "#DFC78E", "#7A6232", "#887044", "#F3E6BD"),
            "historical": ("#F4F1F8", "#CEC5DC", "#665A77", "#756A83", "#E6E0EE"),
        }
        background, border, title_color, detail_color, badge_background = palette.get(
            state,
            palette["unknown"],
        )
        self.reset_status_card.setProperty("resetState", state)
        self.reset_status_card.setStyleSheet(
            "QFrame#codexResetStatusCard {"
            f"background: {background}; border: 1px solid {border}; border-radius: 15px;"
            "}"
        )
        self.reset_status_title_label.setStyleSheet(
            f"font-size: 16px; font-weight: 700; color: {title_color};"
        )
        self.reset_status_detail_label.setText(detail)
        self.reset_status_detail_label.setStyleSheet(f"color: {detail_color};")
        self.reset_status_badge.setText(badge)
        self.reset_status_badge.setStyleSheet(
            f"background: {badge_background}; color: {title_color}; border-radius: 10px; "
            "padding: 6px 11px; font-weight: 700;"
        )

    def _add_limit_rows(self, limit: CodexRateLimit) -> None:
        prefix = limit.limit_name or ("Codex" if limit.limit_id == "codex" else limit.limit_id)
        if limit.primary is not None:
            self._add_window_row(prefix, limit.primary)
        if limit.secondary is not None:
            self._add_window_row(f"{prefix} · 次级窗口", limit.secondary)

    def _add_window_row(
        self,
        name: str,
        window: CodexRateWindow,
        *,
        historical: bool = False,
    ) -> None:
        row = QFrame(self)
        row.setObjectName("statusCard")
        layout = QGridLayout(row)
        layout.setContentsMargins(14, 10, 14, 10)
        title = QLabel(f"{name} · {_window_label(window.window_duration_minutes)}", row)
        title.setStyleSheet("font-weight: 700; color: #4B4641;")
        layout.addWidget(title, 0, 0)
        layout.setColumnStretch(0, 1)
        remaining_label = QLabel(f"剩余 {_percent(window.remaining_percent)}%", row)
        remaining_label.setObjectName("quotaRemainingLabel")
        remaining_label.setStyleSheet("font-weight: 700; color: #A85D3E;")
        remaining_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(remaining_label, 0, 1)
        reset_text = "重置时间未知"
        if window.resets_at is not None:
            reset = window.resets_at.astimezone()
            reset_text = f"{reset:%m月%d日 %H:%M} 重置"
        if historical:
            reset_text = f"历史快照 · {reset_text}"
        reset_label = QLabel(reset_text, row)
        reset_label.setObjectName("mutedLabel")
        reset_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(reset_label, 0, 2)
        progress = QProgressBar(row)
        progress.setRange(0, 100)
        progress.setValue(round(window.remaining_percent))
        progress.setFormat(f"剩余 {_percent(window.remaining_percent)}%")
        # macOS native progress bars intentionally do not paint their format text.
        # Keep the format for accessibility/tests and show the value in a label above.
        progress.setTextVisible(False)
        layout.addWidget(progress, 1, 0, 1, 3)
        self.quota_rows.addWidget(row)

    def _clear_quota_rows(self) -> None:
        while self.quota_rows.count():
            item = self.quota_rows.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

    def _refresh_if_stale(self) -> None:
        if self._auto_refresh and (
            self._last_refresh_at is None
            or monotonic() - self._last_refresh_at >= REOPEN_REFRESH_SECONDS
        ):
            self.refresh_usage()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        self.refresh_credit_usage()
        # Closing only hides this reusable window; a pending query stays alive.
        if self._worker is not None:
            self._poll_timer.start()
        self._refresh_if_stale()

    def closeEvent(self, event: object) -> None:  # noqa: N802 - Qt override signature
        self._poll_timer.stop()
        super().closeEvent(event)  # type: ignore[arg-type]


class CodexModelDetailsDialog(QDialog):
    """Explain each device's ranking weight and standard-price USD reference."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowTitle("各设备模型 Token 与费用")
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setMinimumSize(760, 450)
        self.resize(1100, 620)
        self.setStyleSheet(dialog_stylesheet())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        heading = QLabel("各设备模型明细", self)
        heading.setObjectName("contentTitle")
        layout.addWidget(heading)
        self.explanation_label = QLabel(
            "排名权重按模型、Token 类型和速度估算，未知模型使用已知模型的平均权重近似。"
            "参考美元优先按逐次速度和上下文计算；缺少模型分类时按设备分类比例分配。"
            "缺少逐次明细时按设备速度比例、短上下文粗估，"
            "快速／极快合并按快速费率，未知速度按标准、缓存写入按普通输入。速度设置未必等于实际计费档。"
            "逐次明细只能部分计算时，其余部分不计入；不含工具费和区域加价，不是订阅账单，也不是排名的计算口径。",
            self,
        )
        self.explanation_label.setObjectName("mutedLabel")
        self.explanation_label.setWordWrap(True)
        self.explanation_label.setStyleSheet("color: #5F5650; font-size: 14px;")
        layout.addWidget(self.explanation_label)
        self.model_tree = QTreeWidget(self)
        self.model_tree.setObjectName("codexModelDetailsTree")
        self.model_tree.setColumnCount(7)
        self.model_tree.setHeaderLabels(
            ["设备 / 模型", "Token", "未缓存输入", "缓存输入", "输出", "排名权重", "参考美元"]
        )
        self.model_tree.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.model_tree.setAlternatingRowColors(True)
        self.model_tree.setUniformRowHeights(True)
        palette = self.model_tree.palette()
        palette.setColor(QPalette.ColorRole.Base, QColor("#FFFDF9"))
        palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#F6F0EA"))
        palette.setColor(QPalette.ColorRole.Text, QColor("#302B28"))
        palette.setColor(QPalette.ColorRole.WindowText, QColor("#302B28"))
        palette.setColor(QPalette.ColorRole.ButtonText, QColor("#302B28"))
        self.model_tree.setPalette(palette)
        self.model_tree.setStyleSheet(
            "QTreeWidget#codexModelDetailsTree {"
            " background-color: #FFFDF9; alternate-background-color: #F6F0EA;"
            " color: #302B28; border: 1px solid #DED4CB; border-radius: 8px;"
            " font-size: 15px; outline: none; }"
            "QTreeWidget#codexModelDetailsTree::item { color: #302B28; padding: 7px 9px; }"
            "QTreeWidget#codexModelDetailsTree QHeaderView::section {"
            " background-color: #F4EBE4; color: #3D3733; font-size: 14px;"
            " font-weight: 600; padding: 8px 10px; border: none; border-bottom: 1px solid #DED4CB; }"
        )
        header = self.model_tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, 7):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.model_tree, 1)
        self.summary_label = QLabel("", self)
        self.summary_label.setObjectName("mutedLabel")
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet("color: #5F5650; font-size: 14px;")
        layout.addWidget(self.summary_label)
        footer = QHBoxLayout()
        source = self.price_source = QLabel(self)
        source.setOpenExternalLinks(True)
        source.setStyleSheet("color: #5F5650; font-size: 14px;")
        footer.addWidget(source)
        footer.addStretch(1)
        close = QPushButton("关闭", self)
        close.clicked.connect(self.close)
        footer.addWidget(close)
        layout.addLayout(footer)

    def set_devices(self, devices: tuple[_ModelDetailDevice, ...], *, weighted_available: bool) -> None:
        self.price_source.setText(
            '<a href="https://developers.openai.com/api/docs/pricing">OpenAI API 价格表</a>'
            f" · 价格核对日期 {codex_pricing.active.reviewed}"
        )
        self.model_tree.clear()
        total_weight = sum(float(item.estimate.value or 0) for item in devices) if weighted_available else 0.0
        known_total = 0.0
        has_known_price = False
        any_partial = False
        any_aggregate_estimate = False
        for device in devices:
            costs = tuple(
                estimate_codex_api_reference(
                    model, fast_uses=device.fast_uses, standard_uses=device.standard_uses,
                    device_tokens=device.tokens,
                )
                for model in device.models
            )
            known_costs = [item.value for item in costs if item.value is not None]
            has_aggregate_estimate = any(item.aggregate_estimate for item in costs)
            model_tokens = sum(model.total_tokens for model in device.models)
            other_tokens = max(0, device.tokens.total_tokens - model_tokens)
            partial = (
                model_tokens != device.tokens.total_tokens
                or any(item.unknown_tokens > 0 for item in costs)
            )
            any_partial = any_partial or partial
            any_aggregate_estimate = any_aggregate_estimate or has_aggregate_estimate
            known_total += sum(known_costs)
            has_known_price = has_known_price or bool(known_costs)
            cost_text = _usd_reference(sum(known_costs)) if known_costs else "—"
            if known_costs and has_aggregate_estimate:
                cost_text += "（含粗估）"
            if known_costs and partial:
                cost_text += "（部分）"

            weight_text = "—"
            if weighted_available and device.estimate.value is not None:
                weight_text = _detail_weight(device.estimate.value, device.estimate.approximate)
                if total_weight > 0:
                    weight_text += f" · {_share_percent(device.estimate.value, total_weight)}"
            input_text, cached_text, output_text = _detail_token_parts(device.tokens)
            parent = QTreeWidgetItem(
                self.model_tree,
                [device.label, _number(device.tokens.total_tokens), input_text, cached_text,
                 output_text, weight_text, cost_text],
            )
            parent.setExpanded(True)
            for column in range(7):
                font = parent.font(column)
                font.setBold(True)
                parent.setFont(column, font)
            breakdown = breakdown_codex_device_weight(
                device.tokens,
                device.models,
                fast_uses=device.fast_uses,
                standard_uses=device.standard_uses,
                weighted_credits=device.weighted_credits,
                weighted_complete=device.weighted_complete,
                weight_version=device.weight_version,
            )
            for index, (model, estimate) in enumerate(zip(device.models, costs)):
                cost, unknown_tokens = estimate.value, estimate.unknown_tokens
                model_tokens_usage = CodexTokenUsage(
                    input_tokens=model.input_tokens,
                    cached_input_tokens=model.cached_input_tokens,
                    output_tokens=model.output_tokens,
                    total_tokens=model.total_tokens,
                )
                input_text, cached_text, output_text = _detail_token_parts(model_tokens_usage)
                model_weight = breakdown.per_model[index] if weighted_available else None
                rates = codex_model_api_rates(model.model)
                model_cost_text = (
                    _usd_reference(cost)
                    + ("（粗估）" if estimate.aggregate_estimate else "")
                    + ("（部分）" if unknown_tokens else "")
                    if cost is not None
                    else "无单价" if rates is None else "缺少 Token 分类"
                )
                child = QTreeWidgetItem(
                    parent,
                    [model.model, _number(model.total_tokens), input_text, cached_text, output_text,
                     _detail_weight(model_weight, breakdown.approximate), model_cost_text],
                )
                if rates is None:
                    child.setToolTip(6, "没有可确认的公开单价，美元参考值未计算。")
                elif cost is None:
                    child.setToolTip(6, "缺少完整的模型输入、缓存或输出 Token 分类，无法估算。")
                elif estimate.aggregate_estimate:
                    if estimate.speed_basis == "device_mix":
                        speed_note = (
                            f"按设备 {_number(device.fast_uses)} 次快速／极快、"
                            f"{_number(device.standard_uses)} 次标准的比例估算所有模型；"
                            "快速／极快统一按快速费率。"
                        )
                    else:
                        speed_note = "速度比例或该模型快速费率不可确认，按标准速度估算。"
                    token_note = (
                        "模型缺少完整 Token 分类，按设备的输入、缓存和输出比例分配。"
                        if estimate.token_basis == "device_mix"
                        else "使用该模型的输入、缓存和输出汇总。"
                    )
                    child.setToolTip(
                        6,
                        f"按标准短上下文单价（每百万 Token：输入 ${rates[0]:g}，"
                        f"缓存 ${rates[1]:g}，输出 ${rates[2]:g}）粗估。"
                        f"{token_note}{speed_note}逐次上下文未知，假设短上下文；缓存写入按普通输入。"
                        "结果并非订阅账单。",
                    )
                else:
                    child.setToolTip(
                        6,
                        f"标准短上下文每百万 Token：输入 ${rates[0]:g}，缓存 ${rates[1]:g}，输出 ${rates[2]:g}。"
                        f" 未能定价 {_number(unknown_tokens)} Token。",
                    )
                for bucket in model.api_pricing:
                    speed_name = {"standard": "标准", "fast": "快速", "ultrafast": "极快",
                                  "batch": "Batch", "flex": "Flex", "unknown": "未知速度"}[bucket.speed]
                    context_name = {"short": "短上下文", "long": "长上下文", "unknown": "上下文未知"}[bucket.context]
                    amount = _usd_reference(bucket.reference_usd) if bucket.priced_tokens else "—"
                    if bucket.priced_tokens and bucket.priced_tokens < bucket.total_tokens:
                        amount += "（部分）"
                    detail = QTreeWidgetItem(
                        child,
                        [f"{speed_name} · {context_name}（{_number(bucket.requests)} 条）",
                         _number(bucket.total_tokens), "—", "—", "—", "—", amount],
                    )
                    detail.setToolTip(6, f"未能定价 {_number(bucket.total_tokens - bucket.priced_tokens)} Token。")
            if other_tokens or (breakdown.other_weight is not None and breakdown.other_weight > 1e-7):
                other = QTreeWidgetItem(
                    parent,
                    ["其他 / 未记录模型", _number(other_tokens) if other_tokens else "—", "—", "—", "—",
                     _detail_weight(breakdown.other_weight if weighted_available else None, breakdown.approximate), "—"],
                )
                other.setToolTip(0, "这部分模型未提供明细；局域网同步最多包含 20 个模型。")
            for item in [parent, *(parent.child(i) for i in range(parent.childCount()))]:
                for column in range(1, 7):
                    item.setTextAlignment(column, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if not devices:
            self.summary_label.setText("当前周期暂无可展示的设备明细。")
        elif not has_known_price:
            self.summary_label.setText("已知模型参考美元合计：—（缺少公开单价或 Token 分类）")
        else:
            suffix = ("（含粗估）" if any_aggregate_estimate else "") + ("（仅已知部分）" if any_partial else "")
            self.summary_label.setText(f"已知模型参考美元合计：{_usd_reference(known_total)}{suffix}")


def _device_rank_icon(rank: int) -> str:
    return {1: "👑", 2: "🥈", 3: "🥉"}.get(rank, f"{rank}.")


def _detail_token_parts(tokens: CodexTokenUsage) -> tuple[str, str, str]:
    if tokens.total_tokens > 0 and not (tokens.input_tokens or tokens.output_tokens):
        return "—", "—", "—"
    if tokens.cached_input_tokens > tokens.input_tokens:
        return "—", "—", "—"
    return (
        _number(tokens.input_tokens - tokens.cached_input_tokens),
        _number(tokens.cached_input_tokens),
        _number(tokens.output_tokens),
    )


def _detail_weight(value: float | None, approximate: bool) -> str:
    if value is None:
        return "—"
    return ("约 " if approximate else "") + f"{value:,.2f}"


def _usd_reference(value: float | None) -> str:
    if value is None:
        return "—"
    if 0 < value < 0.01:
        return "< $0.01"
    amount = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"约 ${amount:,.2f}"


def _window_label(minutes: int | None) -> str:
    if minutes is None:
        return "滚动窗口"
    if minutes % (7 * 24 * 60) == 0:
        return f"{minutes // (7 * 24 * 60)} 周"
    if minutes % (24 * 60) == 0:
        return f"{minutes // (24 * 60)} 天"
    if minutes % 60 == 0:
        return f"{minutes // 60} 小时"
    return f"{minutes} 分钟"


def _live_cycle_label(window: CodexRateWindow | None) -> str:
    if window is None:
        return "当前周期"
    return f"当前 · {_cycle_range(window.resets_at, window.window_duration_minutes)}"


def _snapshot_cycle_label(snapshot: CodexAccountSnapshot) -> str:
    reset = _parse_snapshot_time(snapshot.resets_at)
    state = "已归档" if snapshot.finalized else "最后快照"
    return f"往期 · {_cycle_range(reset, snapshot.window_duration_minutes)} · {state}"


def _cycle_range(reset: datetime | None, minutes: int | None) -> str:
    if reset is None:
        return "重置时间未知"
    local_reset = reset.astimezone()
    if minutes is None:
        return f"{local_reset:%m/%d} 重置"
    start = (reset - timedelta(minutes=minutes)).astimezone()
    return f"{start:%m/%d}–{local_reset:%m/%d}"


def _plan_label(plan: str) -> str:
    labels = {
        "free": "Free",
        "go": "Go",
        "plus": "Plus",
        "pro": "Pro",
        "team": "Team",
        "business": "Business",
        "enterprise": "Enterprise",
        "edu": "Edu",
    }
    return labels.get(plan, plan.replace("_", " ").title() if plan else "Unknown")


def _number(value: int | None) -> str:
    return "—" if value is None else f"{value:,}"


def _percent(value: float) -> str:
    rounded = round(value, 1)
    return f"{rounded:g}"


def _estimated_quota_share(
    device_tokens: float,
    known_tokens: float,
    account_used_percent: float | None,
) -> str:
    if account_used_percent is None or known_tokens <= 0:
        return "—"
    share = max(0.0, account_used_percent) * max(0, device_tokens) / known_tokens
    return f"{_percent(share)}%"


def _has_device_usage(scan_status: str, tokens: int, requests: int) -> bool:
    return scan_status == "matched" or tokens > 0 or requests > 0


def _scan_status_short(scan_status: str) -> str:
    return {
        "no_matching_events": "当前账号/周期无匹配记录",
        "unreadable_files": "会话日志不可读取",
        "no_session_files": "未发现本机会话日志",
        "unknown": "旧版快照无扫描状态",
    }.get(scan_status, "无可确认的匹配记录")


def _scan_status_label(
    scan_status: str,
    files_scanned: int,
    files_skipped: int,
    *,
    tokens: int = 0,
    requests: int = 0,
) -> str:
    if _has_device_usage(scan_status, tokens, requests) or scan_status == "matched":
        detail = f"已扫描 {_number(files_scanned)} 个会话文件"
        if files_skipped:
            detail += f"，{_number(files_skipped)} 个无法读取"
        return f"已匹配 · {detail}"
    if scan_status == "no_matching_events":
        return f"已扫描 {_number(files_scanned)} 个会话文件，但当前账号/周期无匹配事件"
    if scan_status == "unreadable_files":
        return f"{_number(files_skipped)} 个会话文件无法读取"
    if scan_status == "no_session_files":
        return "未发现本机 Codex 会话日志"
    return "旧版设备未提供扫描诊断；重新同步后更新"


def _quota_attribution_label(
    account_used_percent: float | None,
    known_tokens: int,
    incomplete: bool,
) -> str:
    if account_used_percent is None:
        return "额度归属  账号已用额度未知"
    used = f"{_percent(account_used_percent)}%"
    if known_tokens <= 0:
        return f"额度归属  账号已用 {used}；已同步设备没有可确认的 Token，无法分配"
    if incomplete:
        return f"额度归属  账号已用 {used}；部分设备记录缺失，未归属额度无法判断"
    return f"额度归属  账号已用 {used}；仅按已同步设备折算，未同步设备占用无法判断"


def _weighted_number(value: float | None, complete: bool) -> str:
    if not complete and (value is None or value == 0):
        return "不可用（模型权重或明细不完整）"
    if value is None:
        return "—"
    rounded = Decimal(str(value)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    rendered = f"{rounded:.4f}（参考权重）"
    return rendered + ("（仅已知部分）" if not complete else "")


def _weighted_usage_label(value: float | None, complete: bool) -> str:
    rendered = _weighted_number(value, complete)
    return f"加权 {rendered}"


def _share_percent(value: float, total: float) -> str:
    if total <= 0:
        return "—"
    return f"{_percent(max(0.0, value) * 100 / total)}%"


def _speed_usage_label(
    fast_uses: int, standard_uses: int,
    models: tuple[CodexModelUsage, ...] = (), requests: int = 0,
) -> str:
    buckets = tuple(bucket for model in models for bucket in model.api_pricing)
    if buckets:
        counts = {speed: 0 for speed in ("standard", "fast", "ultrafast", "batch", "flex", "unknown")}
        for bucket in buckets:
            counts[bucket.speed] += bucket.requests
        observed = sum(counts.values())
        counts["unknown"] += max(0, requests - observed)
        total = sum(counts.values())
        if total <= 0:
            return "—"
        labels = {"standard": "标准", "fast": "快速", "ultrafast": "极快",
                  "batch": "Batch", "flex": "Flex", "unknown": "未知"}
        return " · ".join(
            f"{labels[speed]} {_percent(counts[speed] * 100 / total)}%"
            for speed in counts if counts[speed] or speed in {"standard", "fast", "ultrafast"}
        )
    fast = max(0, fast_uses)
    standard = max(0, standard_uses)
    total = fast + standard
    if total <= 0:
        return "未知 100%" if requests > 0 else "—"
    fast_percent = fast * 100 / total
    standard_percent = 100 - fast_percent
    return f"快速/极快 {_percent(fast_percent)}% · 标准 {_percent(standard_percent)}%（旧版未细分）"


_REASONING_EFFORT_LABELS = {
    "none": "无",
    "minimal": "最低",
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "超高",
    "max": "最高",
    "unknown": "未记录",
}


def _reasoning_usage_label(usage: tuple[CodexReasoningUsage, ...]) -> str:
    total = sum(max(0, item.uses) for item in usage)
    if total <= 0:
        return "—"
    return " · ".join(
        f"{_REASONING_EFFORT_LABELS.get(item.effort, item.effort)} "
        f"{_percent(max(0, item.uses) * 100 / total)}%"
        for item in usage
        if item.uses > 0
    )


def _model_usage_label(models: tuple[CodexModelUsage, ...]) -> str:
    if not models:
        return "常用模型  —"
    summary = " · ".join(
        f"{item.model}（{_number(item.uses)} 次）"
        for item in models[:3]
    )
    return f"常用模型  {summary}"


def _parse_snapshot_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _format_snapshot_date(value: str) -> str:
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


__all__ = ["CodexUsageDialog"]
