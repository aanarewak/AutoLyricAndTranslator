import numpy as np
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor, QImage, QLinearGradient, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QColorDialog, QPushButton, QWidget

from outputs import render_overlay_rgba

BROADCAST_QSS = """
* {
    font-family: "Segoe UI", Arial, sans-serif;
    color: #e2e8f0;
}
QMainWindow, QWidget#root, QDialog {
    background-color: #0b0f17;
}
QFrame#topbar {
    background-color: #0f1623;
    border-bottom: 1px solid #1e293b;
}
QFrame#audiostrip {
    background-color: #111927;
    border-bottom: 1px solid #1e293b;
}
QFrame#card {
    background-color: #121a29;
    border: 1px solid #223047;
    border-radius: 12px;
}
QFrame#modeCardMusic {
    background-color: #13182b;
    border: 1px solid #3730a3;
    border-radius: 16px;
}
QFrame#modeCardMusic:hover {
    background-color: #1a2140;
    border: 1px solid #8b5cf6;
}
QFrame#modeCardTranslate {
    background-color: #0f1c2e;
    border: 1px solid #0369a1;
    border-radius: 16px;
}
QFrame#modeCardTranslate:hover {
    background-color: #132840;
    border: 1px solid #38bdf8;
}
QFrame#previewBox {
    background-color: #080c14;
    border: 1px solid #24324a;
    border-radius: 10px;
}
QScrollArea {
    background: transparent;
    border: none;
}
QScrollArea > QWidget > QWidget {
    background: transparent;
}
QLabel#sectionTitle {
    color: #94a3b8;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.6px;
}
QLabel#heroTitle {
    color: #f8fafc;
    font-size: 28px;
    font-weight: 700;
}
QLabel#heroSub {
    color: #94a3b8;
    font-size: 14px;
}
QLabel#pillLive {
    background-color: #064e3b;
    color: #6ee7b7;
    border: 1px solid #10b981;
    border-radius: 10px;
    padding: 4px 12px;
    font-size: 11px;
    font-weight: 700;
}
QLabel#pillIdle {
    background-color: #1e293b;
    color: #94a3b8;
    border: 1px solid #334155;
    border-radius: 10px;
    padding: 4px 12px;
    font-size: 11px;
    font-weight: 700;
}
QPushButton {
    background-color: #1e293b;
    border: 1px solid #334155;
    border-radius: 8px;
    padding: 6px 12px;
    min-height: 18px;
    font-weight: 600;
    font-size: 12px;
}
QPushButton:hover {
    background-color: #273549;
    border-color: #475569;
}
QPushButton:pressed {
    background-color: #0f172a;
}
QPushButton#navBtn {
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 7px 16px;
    color: #94a3b8;
    font-size: 13px;
    font-weight: 600;
}
QPushButton#navBtn:hover {
    background-color: #1e293b;
    color: #e2e8f0;
}
QPushButton#navBtn:checked {
    background-color: #1e3a5f;
    border-color: #38bdf8;
    color: #f8fafc;
}
QPushButton#navBtnMusic:checked {
    background-color: #2e1f5e;
    border-color: #a78bfa;
    color: #f8fafc;
}
QPushButton#btnStart {
    background-color: #059669;
    border: 1px solid #10b981;
    color: #ffffff;
    font-weight: 700;
    padding: 7px 16px;
}
QPushButton#btnStart:hover { background-color: #10b981; }
QPushButton#btnStop {
    background-color: #b91c1c;
    border: 1px solid #ef4444;
    color: #ffffff;
    font-weight: 700;
    padding: 7px 16px;
}
QPushButton#btnStop:hover { background-color: #dc2626; }
QPushButton#btnClear {
    background-color: #dc2626;
    border: 1px solid #f87171;
    color: #ffffff;
    font-weight: 700;
    padding: 7px 16px;
}
QPushButton#btnClear:hover { background-color: #ef4444; }
QPushButton#btnAccentMusic {
    background-color: #6d28d9;
    border: 1px solid #8b5cf6;
    color: #ffffff;
    font-weight: 700;
    padding: 10px 18px;
    font-size: 13px;
}
QPushButton#btnAccentMusic:hover { background-color: #7c3aed; }
QPushButton#btnAccentTrans {
    background-color: #0284c7;
    border: 1px solid #38bdf8;
    color: #ffffff;
    font-weight: 700;
    padding: 10px 18px;
    font-size: 13px;
}
QPushButton#btnAccentTrans:hover { background-color: #0ea5e9; }

/* Input & Dropdown — mencegah teks terpotong vertikal di Fusion Windows */
QLineEdit, QSpinBox, QDoubleSpinBox {
    background-color: #0d1420;
    border: 1px solid #2a3a54;
    border-radius: 7px;
    padding: 3px 9px;
    min-height: 24px;
    font-size: 12px;
    selection-background-color: #0284c7;
}
QComboBox {
    background-color: #0d1420;
    border: 1px solid #2a3a54;
    border-radius: 7px;
    padding: 3px 26px 3px 10px;
    min-height: 24px;
    font-size: 12px;
    combobox-popup: 0;
    selection-background-color: #0284c7;
}
QComboBox:hover, QLineEdit:hover, QSpinBox:hover, QDoubleSpinBox:hover {
    border-color: #475569;
}
QComboBox:focus, QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus {
    border-color: #38bdf8;
}
QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 24px;
    border: none;
}
QComboBox QAbstractItemView {
    background-color: #0f172a;
    border: 1px solid #334155;
    outline: 0;
    padding: 4px;
    selection-background-color: #0284c7;
    selection-color: #ffffff;
}
QComboBox QAbstractItemView::item {
    min-height: 26px;
    padding: 4px 10px;
    border-radius: 4px;
}
QComboBox QAbstractItemView::item:hover {
    background-color: #1e3a5f;
}

QListWidget, QPlainTextEdit {
    background-color: #0a101a;
    border: 1px solid #1e2d45;
    border-radius: 8px;
    padding: 4px;
    font-size: 12px;
}
QListWidget::item {
    padding: 7px 9px;
    border-radius: 6px;
}
QListWidget::item:hover {
    background-color: #162238;
}
QListWidget::item:selected {
    background-color: #1e3a5f;
    color: #ffffff;
}
QProgressBar#vuBar {
    background-color: #090e17;
    border: 1px solid #1e293b;
    border-radius: 6px;
    text-align: center;
    font-size: 10px;
    font-weight: 700;
    color: #f8fafc;
}
QProgressBar#vuBar::chunk {
    border-radius: 5px;
    background: qlineargradient(
        x1:0, y1:0, x2:1, y2:0,
        stop:0.0 #10b981,
        stop:0.65 #22c55e,
        stop:0.84 #eab308,
        stop:1.0 #ef4444
    );
}
QSlider::groove:horizontal {
    height: 6px;
    background: #1e293b;
    border-radius: 3px;
}
QSlider::sub-page:horizontal {
    background: #0ea5e9;
    border-radius: 3px;
}
QSlider::handle:horizontal {
    width: 14px;
    height: 14px;
    margin: -4px 0;
    background: #f8fafc;
    border: 2px solid #0ea5e9;
    border-radius: 7px;
}
QTabWidget::pane {
    background-color: #121a29;
    border: 1px solid #223047;
    border-radius: 10px;
    top: -1px;
}
QTabBar::tab {
    background-color: #0d1420;
    border: 1px solid #223047;
    border-bottom: none;
    border-top-left-radius: 8px;
    border-top-right-radius: 8px;
    padding: 8px 18px;
    color: #94a3b8;
    font-weight: 600;
    margin-right: 4px;
}
QTabBar::tab:selected {
    background-color: #121a29;
    color: #38bdf8;
}
QCheckBox {
    spacing: 7px;
    font-size: 12px;
    min-height: 22px;
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border-radius: 4px;
    border: 1px solid #334155;
    background: #0d1420;
}
QCheckBox::indicator:checked {
    background: #0ea5e9;
    border-color: #38bdf8;
}
QScrollBar:vertical {
    background: #0a101a;
    width: 10px;
    border-radius: 5px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: #283750;
    border-radius: 5px;
    min-height: 24px;
}
QScrollBar::handle:vertical:hover {
    background: #3b4f70;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
"""


class ColorButton(QPushButton):
    colorChanged = Signal(str)

    def __init__(self, initial_hex: str = "#ffffff", parent=None):
        super().__init__(parent)
        qc = QColor(initial_hex)
        self._hex = qc.name() if qc.isValid() else "#ffffff"
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(96)
        self.clicked.connect(self._pick)
        self._refresh()

    def color(self) -> str:
        return self._hex

    def setColor(self, hex_val: str):
        qc = QColor(hex_val)
        self._hex = qc.name() if qc.isValid() else "#ffffff"
        self._refresh()

    def _refresh(self):
        qc = QColor(self._hex)
        lum = 0.299 * qc.red() + 0.587 * qc.green() + 0.114 * qc.blue()
        fg = "#0f172a" if lum > 155 else "#f8fafc"
        self.setText(self._hex.upper())
        self.setStyleSheet(
            f"background-color: {self._hex}; color: {fg}; "
            f"border: 1px solid #475569; border-radius: 7px; padding: 4px 10px; "
            f"min-height: 22px; font-weight: 700;"
        )

    def _pick(self):
        chosen = QColorDialog.getColor(QColor(self._hex), self, "Pilih Warna")
        if chosen.isValid():
            self._hex = chosen.name()
            self._refresh()
            self.colorChanged.emit(self._hex)


class PreviewCanvas(QWidget):
    """Live 16:9 preview yang memakai mesin render yang sama persis dengan NDI."""

    def __init__(self, render_w: int = 960, render_h: int = 540, parent=None):
        super().__init__(parent)
        self.render_w = render_w
        self.render_h = render_h
        self._bg_mode = "stage"  # alpha / stage / light
        self._overlay_qimg: QImage | None = None
        self._scaled_cache: tuple[int, int, QImage] | None = None
        self._state: dict = {"visible": False}
        self._style: dict = {}
        self._checker_brush = self._make_checker_brush()
        self.setMinimumHeight(200)

    @staticmethod
    def _make_checker_brush() -> QBrush:
        sq = 12
        pm = QPixmap(sq * 2, sq * 2)
        cp = QPainter(pm)
        c1 = QColor("#2a3242")
        c2 = QColor("#181e29")
        cp.fillRect(0, 0, sq, sq, c1)
        cp.fillRect(sq, sq, sq, sq, c1)
        cp.fillRect(sq, 0, sq, sq, c2)
        cp.fillRect(0, sq, sq, sq, c2)
        cp.end()
        return QBrush(pm)

    def set_bg_mode(self, mode: str):
        self._bg_mode = mode
        self.update()

    def update_content(self, state: dict, style: dict):
        self._state = state or {"visible": False}
        self._style = style or {}
        rgba = render_overlay_rgba(self._state, self._style, self.render_w, self.render_h)
        buf = np.ascontiguousarray(rgba)
        self._overlay_qimg = QImage(
            buf.data, self.render_w, self.render_h, self.render_w * 4, QImage.Format.Format_RGBA8888
        ).copy()
        self._scaled_cache = None
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

            avail_w = max(16, self.width() - 4)
            avail_h = max(9, self.height() - 4)
            target_ratio = 16.0 / 9.0
            if avail_w / float(avail_h) > target_ratio:
                h = avail_h
                w = int(h * target_ratio)
            else:
                w = avail_w
                h = int(w / target_ratio)
            x0 = (self.width() - w) // 2
            y0 = (self.height() - h) // 2

            if self._bg_mode == "alpha":
                p.setBrushOrigin(x0, y0)
                p.fillRect(x0, y0, w, h, self._checker_brush)
            elif self._bg_mode == "light":
                grad = QLinearGradient(x0, y0, x0, y0 + h)
                grad.setColorAt(0.0, QColor("#dbeafe"))
                grad.setColorAt(1.0, QColor("#94a3b8"))
                p.fillRect(x0, y0, w, h, grad)
            else:
                grad = QLinearGradient(x0, y0, x0 + w, y0 + h)
                grad.setColorAt(0.0, QColor("#131c31"))
                grad.setColorAt(0.55, QColor("#1f1636"))
                grad.setColorAt(1.0, QColor("#0d2233"))
                p.fillRect(x0, y0, w, h, grad)

            if self._overlay_qimg is not None:
                if self._scaled_cache is None or self._scaled_cache[0] != w or self._scaled_cache[1] != h:
                    scaled = self._overlay_qimg.scaled(
                        w,
                        h,
                        Qt.AspectRatioMode.IgnoreAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                    self._scaled_cache = (w, h, scaled)
                p.drawImage(x0, y0, self._scaled_cache[2])

            p.setPen(QPen(QColor("#334155"), 1))
            p.drawRect(x0, y0, max(1, w - 1), max(1, h - 1))
        finally:
            p.end()