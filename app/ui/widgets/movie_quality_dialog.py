"""Quality selection dialog (phase 2).

Lists only the qualities the clarity report actually found. Same-resolution
bitrate variants are already collapsed upstream; bitrate/codec detail stays in
the tooltip, not the ordinary row. No CDN/HLS/IPC terminology is shown.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QListWidget, QListWidgetItem, QPushButton, QHBoxLayout

from ..theme.colors import Colors
from ..theme.tokens import Tokens
from .glass_dialog import GlassDialog
from ...movie.clarity import (
    QualityOption, ClarityReport, EVIDENCE_PROBE, EVIDENCE_MANIFEST,
)

_EVIDENCE_TEXT = {
    EVIDENCE_PROBE: "已识别",
    EVIDENCE_MANIFEST: "清单标注",
}


def _bitrate_text(bps) -> str:
    if not bps:
        return ""
    try:
        kbps = int(bps) // 1000
    except (TypeError, ValueError):
        return ""
    if kbps >= 1000:
        return f"{kbps / 1000:.1f} Mbps"
    return f"{kbps} kbps"


class MovieQualityDialog(GlassDialog):
    """Modal picker over a :class:`ClarityReport`; returns the chosen option."""

    def __init__(self, report: ClarityReport, parent=None, current_label: str | None = None):
        super().__init__("选择清晰度", parent)
        self._option: QualityOption | None = None
        lay = self.body_layout

        tip = QLabel("选择本片可用的清晰度；无法确认时可直接尝试播放。")
        tip.setWordWrap(True)
        tip.setStyleSheet(f"color: {Colors.TEXT_SECONDARY}; font-size: {Tokens.FONT_SIZE_SUB}px;")
        lay.addWidget(tip)

        self._list = QListWidget()
        self._list.setObjectName("movieQualityList")
        for option in report.options:
            self._list.addItem(self._make_item(option, current_label))
        lay.addWidget(self._list, 1)

        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("取消")
        confirm = QPushButton("播放所选")
        cancel.clicked.connect(self.reject)
        confirm.clicked.connect(self._confirm)
        buttons.addWidget(cancel)
        buttons.addWidget(confirm)
        lay.addLayout(buttons)

        self._list.itemDoubleClicked.connect(self._pick)
        # Pre-select the tier currently playing when it is among the options.
        current_row = 0
        if current_label is not None:
            for i in range(self._list.count()):
                opt = self._list.item(i).data(Qt.UserRole)
                if opt is not None and opt.label == current_label:
                    current_row = i
                    break
        self._list.setCurrentRow(current_row)

    def _make_item(self, option: QualityOption, current_label: str | None) -> QListWidgetItem:
        if "×" in option.label:
            main = option.label  # non-standard tier already carries WxH
        else:
            size = f"{option.width}×{option.height}" if option.width and option.height else ""
            main = " · ".join(part for part in (option.label, size) if part)
        item = QListWidgetItem(main or "未知")
        detail_parts = []
        evidence = _EVIDENCE_TEXT.get(option.evidence)
        if evidence:
            detail_parts.append(evidence)
        bitrate = _bitrate_text(option.bandwidth_bps)
        if bitrate:
            detail_parts.append(bitrate)
        if option.codecs:
            detail_parts.append(option.codecs)
        if option.alt_count > 0:
            detail_parts.append(f"另有 {option.alt_count} 个相近版本")
        if option.note:
            detail_parts.append(option.note)
        if detail_parts:
            item.setToolTip("，".join(detail_parts))
        if current_label is not None and option.label == current_label:
            item.setText(f"{main}（当前）")
        item.setData(Qt.UserRole, option)
        return item

    def _pick(self, row: QListWidgetItem):
        self._option = row.data(Qt.UserRole)
        self.accept()

    def _confirm(self):
        row = self._list.currentItem()
        if row is not None:
            self._option = row.data(Qt.UserRole)
        self.accept()

    def selected_option(self) -> QualityOption | None:
        return self._option
