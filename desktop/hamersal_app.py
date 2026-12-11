"""FastDrop Desktop App (Windows) - Flagship Animated Offline File Transfer v2."""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import winsound
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import qrcode
from PyQt6.QtCore import (
    QEasingCurve,
    QObject,
    QParallelAnimationGroup,
    QPoint,
    QPropertyAnimation,
    QSize,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAction,
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QFontDatabase,
    QIcon,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
    QRadialGradient,
    QShortcut,
)
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from core.network import LocalInterface, is_wifi_connected
from core.protocol import HamErsalEngine, PeerSession, TransferItem, build_qr_uri

IPC_PORT = 45896


def resource_path(rel_path: str) -> str:
    base = getattr(sys, "_MEIPASS", str(Path(__file__).resolve().parent))
    return os.path.join(base, rel_path)


def format_bytes(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    for unit in ("KB", "MB", "GB", "TB"):
        num /= 1024.0
        if num < 1024.0:
            return f"{num:.1f} {unit}"
    return f"{num:.1f} PB"


def format_speed(bps: float) -> str:
    if bps <= 0:
        return ""
    return f"{format_bytes(int(bps))}/s"


def apply_glow(widget: QWidget, color_hex: str = "#E3651D", blur: int = 24, y_off: int = 4) -> None:
    eff = QGraphicsDropShadowEffect(widget)
    eff.setBlurRadius(blur)
    eff.setOffset(0, y_off)
    c = QColor(color_hex)
    c.setAlpha(105)
    eff.setColor(c)
    widget.setGraphicsEffect(eff)


def make_qr_pixmap(payload: str, size_px: int = 260) -> QPixmap:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#000000", back_color="#FFFFFF").convert("RGBA")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    pm = QPixmap()
    pm.loadFromData(buf.getvalue(), "PNG")
    return pm.scaled(size_px, size_px, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation)


def play_chime() -> None:
    try:
        winsound.MessageBeep(winsound.MB_OK)
    except Exception:
        pass


_DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def normalize_digits(text: str) -> str:
    return "".join(c for c in text.translate(_DIGIT_TRANS) if "0" <= c <= "9")


class EngineBridge(QObject):
    network_updated = pyqtSignal(list, int)
    code_changed = pyqtSignal(str)
    connected = pyqtSignal(str, str, str, str, str)
    disconnected = pyqtSignal()
    sessions_changed = pyqtSignal(list)
    transfer_updated = pyqtSignal(object)
    pair_result = pyqtSignal(bool, str)
    incoming_request = pyqtSignal(str, str, str, str, int)
    clipboard_received = pyqtSignal(str, str)
    file_received = pyqtSignal(object)
    ipc_files_received = pyqtSignal(list)


class RadarPulseWidget(QWidget):
    """Smooth 60fps concentric glowing radar pulse behind the FastDrop logo."""

    def __init__(self, icon_path: str, size_px: int = 164, logo_px: int = 74, parent=None):
        super().__init__(parent)
        self.setFixedSize(size_px, size_px)
        self._phase = 0.0
        self._logo_px = logo_px
        self._pixmap = (
            QPixmap(icon_path).scaled(
                logo_px, logo_px, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            if os.path.exists(icon_path)
            else QPixmap()
        )
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(16)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.0085) % 1.0
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        max_r = min(cx, cy) - 4.0
        min_r = self._logo_px * 0.48

        grad = QRadialGradient(cx, cy, max_r)
        grad.setColorAt(0.0, QColor(117, 14, 33, 95))
        grad.setColorAt(0.6, QColor(227, 101, 29, 25))
        grad.setColorAt(1.0, QColor(25, 25, 25, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(grad)
        p.drawEllipse(int(cx - max_r), int(cy - max_r), int(max_r * 2), int(max_r * 2))

        for i in range(3):
            t = (self._phase + i / 3.0) % 1.0
            r = min_r + (max_r - min_r) * t
            alpha = int(175 * (1.0 - t) ** 1.4)
            color = QColor("#BED754") if i == 1 else QColor("#E3651D")
            color.setAlpha(max(0, min(255, alpha)))
            p.setPen(QPen(color, 2.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(int(cx - r), int(cy - r), int(r * 2), int(r * 2))

        core_r = self._logo_px * 0.58
        p.setPen(QPen(QColor("#E3651D"), 2.0))
        p.setBrush(QColor("#1F1819"))
        p.drawEllipse(int(cx - core_r), int(cy - core_r), int(core_r * 2), int(core_r * 2))

        if not self._pixmap.isNull():
            x = int(cx - self._pixmap.width() / 2)
            y = int(cy - self._pixmap.height() / 2)
            p.drawPixmap(x, y, self._pixmap)


class PinDigitBox(QLineEdit):
    backspace_empty = pyqtSignal()
    paste_code = pyqtSignal(str)
    move_prev = pyqtSignal()
    move_next = pyqtSignal()
    digit_entered = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMaxLength(1)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setObjectName("PinDigit")
        self.setFixedSize(46, 56)

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        QTimer.singleShot(0, self.selectAll)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if key == Qt.Key.Key_Left:
            self.move_prev.emit()
            return
        if key == Qt.Key.Key_Right:
            self.move_next.emit()
            return
        if key == Qt.Key.Key_Backspace and not self.text():
            self.backspace_empty.emit()
            return
        if event.matches(QKeySequence.StandardKey.Paste) or (
            (event.modifiers() & Qt.KeyboardModifier.ControlModifier) and key == Qt.Key.Key_V
        ):
            clip = QApplication.clipboard().text() or ""
            digits = normalize_digits(clip)
            if digits:
                self.paste_code.emit(digits[:6])
            return
        txt = normalize_digits(event.text() or "")
        if txt:
            self.setText(txt[0])
            self.digit_entered.emit(txt[0])
            return
        super().keyPressEvent(event)


class PinCodeInput(QWidget):
    """6-digit segmented OTP-style code input (LTR, clean uniform spacing)."""

    submitted = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.boxes: List[PinDigitBox] = []
        lay.addStretch(1)
        for idx in range(6):
            box = PinDigitBox()
            box.digit_entered.connect(lambda _d, i=idx: self._advance(i))
            box.textEdited.connect(lambda txt, i=idx: self._on_edited(i, txt))
            box.backspace_empty.connect(lambda i=idx: self._on_backspace(i))
            box.move_prev.connect(lambda i=idx: self._focus_index(max(0, i - 1)))
            box.move_next.connect(lambda i=idx: self._focus_index(min(5, i + 1)))
            box.paste_code.connect(self.set_code)
            box.returnPressed.connect(self.submitted.emit)
            self.boxes.append(box)
            lay.addWidget(box)
        lay.addStretch(1)

    def _focus_index(self, idx: int) -> None:
        self.boxes[idx].setFocus()
        self.boxes[idx].selectAll()

    def _advance(self, idx: int) -> None:
        if idx < 5:
            self._focus_index(idx + 1)

    def _on_edited(self, idx: int, txt: str) -> None:
        clean = normalize_digits(txt)
        if clean != txt:
            self.boxes[idx].setText(clean[:1])
        if clean and idx < 5:
            self._focus_index(idx + 1)

    def _on_backspace(self, idx: int) -> None:
        if idx > 0:
            self.boxes[idx - 1].clear()
            self.boxes[idx - 1].setFocus()

    def set_code(self, digits: str) -> None:
        clean = normalize_digits(digits)[:6]
        for i, b in enumerate(self.boxes):
            b.setText(clean[i] if i < len(clean) else "")
        self._focus_index(min(len(clean), 5))

    def code(self) -> str:
        return normalize_digits("".join(b.text().strip() for b in self.boxes))

    def clear_code(self) -> None:
        for b in self.boxes:
            b.clear()
        self.boxes[0].setFocus()


class AnimatedStack(QStackedWidget):
    def slide_to(self, index: int) -> None:
        if index == self.currentIndex() or index < 0 or index >= self.count():
            return
        next_w = self.widget(index)
        self.setCurrentIndex(index)

        eff = QGraphicsOpacityEffect(next_w)
        next_w.setGraphicsEffect(eff)

        fade = QPropertyAnimation(eff, b"opacity", self)
        fade.setDuration(340)
        fade.setStartValue(0.0)
        fade.setEndValue(1.0)
        fade.setEasingCurve(QEasingCurve.Type.OutCubic)

        orig_pos = next_w.pos()
        slide = QPropertyAnimation(next_w, b"pos", self)
        slide.setDuration(340)
        slide.setStartValue(QPoint(orig_pos.x(), orig_pos.y() + 18))
        slide.setEndValue(orig_pos)
        slide.setEasingCurve(QEasingCurve.Type.OutCubic)

        grp = QParallelAnimationGroup(self)
        grp.addAnimation(fade)
        grp.addAnimation(slide)

        def cleanup():
            next_w.setGraphicsEffect(None)

        grp.finished.connect(cleanup)
        grp.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)


class AnimatedButton(QPushButton):
    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)


class DropZoneFrame(QFrame):
    files_dropped = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setObjectName("DropZone")

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            for u in event.mimeData().urls():
                if u.isLocalFile() and os.path.isfile(u.toLocalFile()):
                    event.acceptProposedAction()
                    self.setProperty("dragActive", True)
                    self.style().unpolish(self)
                    self.style().polish(self)
                    return
        event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self.setProperty("dragActive", False)
        self.style().unpolish(self)
        self.style().polish(self)

    def dropEvent(self, event: QDropEvent) -> None:
        self.setProperty("dragActive", False)
        self.style().unpolish(self)
        self.style().polish(self)
        paths = [
            u.toLocalFile()
            for u in event.mimeData().urls()
            if u.isLocalFile() and os.path.isfile(u.toLocalFile())
        ]
        if paths:
            self.files_dropped.emit(paths)


class TransferRowWidget(QWidget):
    cancel_requested = pyqtSignal(str)
    pause_requested = pyqtSignal(str)
    resume_requested = pyqtSignal(str)

    def __init__(self, item: TransferItem, parent=None):
        super().__init__(parent)
        self.item_id = item.file_id
        self.local_path = item.local_path
        self.direction = item.direction

        card = QFrame(self)
        card.setObjectName("TxRowCard")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(2, 3, 2, 3)
        outer.addWidget(card)

        root = QVBoxLayout(card)
        root.setContentsMargins(14, 10, 14, 10)
        root.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(8)

        dir_txt = "ارسال ↑" if item.direction == "send" else "دریافت ↓"
        self.badge = QLabel(dir_txt)
        self.badge.setObjectName("SendBadge" if item.direction == "send" else "RecvBadge")
        self.badge.setFixedWidth(74)
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)

        peer_tag = f" ({item.peer_name})" if item.peer_name else ""
        self.name_lbl = QLabel(f"{item.file_name}{peer_tag}")
        self.name_lbl.setObjectName("FileName")

        self.meta_lbl = QLabel(format_bytes(item.file_size))
        self.meta_lbl.setObjectName("FileMeta")
        self.meta_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self.open_btn = AnimatedButton("نمایش در پوشه")
        self.open_btn.setObjectName("LimePillBtn")
        self.open_btn.setVisible(False)
        self.open_btn.clicked.connect(self._reveal_file)

        self.pause_btn = AnimatedButton("⏸")
        self.pause_btn.setObjectName("PauseBtn")
        self.pause_btn.setFixedSize(28, 28)
        self.pause_btn.setToolTip("توقف موقت")
        self.pause_btn.clicked.connect(lambda: self.pause_requested.emit(self.item_id))

        self.resume_btn = AnimatedButton("▶")
        self.resume_btn.setObjectName("ResumeBtn")
        self.resume_btn.setFixedSize(28, 28)
        self.resume_btn.setToolTip("ادامه انتقال")
        self.resume_btn.clicked.connect(lambda: self.resume_requested.emit(self.item_id))

        self.cancel_btn = AnimatedButton("✕")
        self.cancel_btn.setObjectName("CancelXBtn")
        self.cancel_btn.setFixedSize(28, 28)
        self.cancel_btn.setToolTip("لغو انتقال")
        self.cancel_btn.clicked.connect(lambda: self.cancel_requested.emit(self.item_id))

        top.addWidget(self.badge)
        top.addWidget(self.name_lbl, 1)
        top.addWidget(self.meta_lbl)
        top.addWidget(self.open_btn)
        top.addWidget(self.pause_btn)
        top.addWidget(self.resume_btn)
        top.addWidget(self.cancel_btn)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(7)

        self.status_lbl = QLabel("در صف انتظار...")
        self.status_lbl.setObjectName("TransferStatus")

        root.addLayout(top)
        root.addWidget(self.progress)
        root.addWidget(self.status_lbl)

        self.update_item(item)

    def _reveal_file(self) -> None:
        if self.local_path and os.path.exists(self.local_path):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(self.local_path)])

    def update_item(self, item: TransferItem) -> None:
        self.local_path = item.local_path
        total = max(0, item.file_size)
        done = max(0, item.transferred)
        pct = 100 if (item.status == "done") else (int((done / total) * 100) if total > 0 else 0)
        self.progress.setValue(max(0, min(100, pct)))

        self.pause_btn.setVisible(item.status == "transferring")
        self.resume_btn.setVisible(item.status == "paused")
        self.cancel_btn.setVisible(item.status in ("queued", "waiting_accept", "transferring", "paused"))
        self.open_btn.setVisible(item.status == "done" and item.direction == "receive" and bool(self.local_path))

        if item.status == "queued":
            self.status_lbl.setText("در صف ارسال...")
            self.status_lbl.setStyleSheet("color: #E3651D; font-weight: bold;")
            self.meta_lbl.setText(format_bytes(total))
        elif item.status == "waiting_accept":
            self.status_lbl.setText("در انتظار تایید گیرنده...")
            self.status_lbl.setStyleSheet("color: #FBBF24; font-weight: bold;")
            self.meta_lbl.setText(format_bytes(total))
        elif item.status == "transferring":
            spd = format_speed(item.speed_bps)
            self.status_lbl.setText(f"در حال انتقال... {pct}٪" + (f"  •  {spd}" if spd else ""))
            self.status_lbl.setStyleSheet("color: #E3651D; font-weight: bold;")
            self.meta_lbl.setText(f"{format_bytes(done)} / {format_bytes(total)}")
        elif item.status == "paused":
            self.status_lbl.setText(f"متوقف شد ({pct}٪) — برای ادامه ▶ بزنید")
            self.status_lbl.setStyleSheet("color: #FBBF24; font-weight: bold;")
            self.meta_lbl.setText(f"{format_bytes(done)} / {format_bytes(total)}")
        elif item.status == "done":
            spd = format_speed(item.speed_bps)
            self.status_lbl.setText("تکمیل شد ✓" + (f"  •  میانگین سرعت {spd}" if spd else ""))
            self.status_lbl.setStyleSheet("color: #BED754; font-weight: bold;")
            self.meta_lbl.setText(format_bytes(total))
        elif item.status == "declined":
            self.status_lbl.setText("توسط گیرنده رد شد ✕")
            self.status_lbl.setStyleSheet("color: #F87171; font-weight: bold;")
        elif item.status == "cancelled":
            self.status_lbl.setText("لغو شد ✕")
            self.status_lbl.setStyleSheet("color: #F87171; font-weight: bold;")
        else:
            self.status_lbl.setText(f"خطا: {item.error or 'انتقال ناموفق'}")
            self.status_lbl.setStyleSheet("color: #F87171;")


class AddPeerDialog(QDialog):
    """Sleek modal dialog to pair an additional device without disconnecting existing ones."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("اتصال دستگاه جدید")
        self.setModal(True)
        self.setFixedSize(440, 230)
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.setStyleSheet(
            "QDialog { background-color: #1F1B1C; border: 1.5px solid #E3651D; border-radius: 16px; }"
            "QLabel { color: #F5F5F5; }"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(12)

        t = QLabel("اتصال دستگاه هم‌زمان جدید")
        t.setStyleSheet("font-size: 16px; font-weight: bold; color: #FFFFFF;")
        d = QLabel("کد ۶ رقمی دستگاه بعدی را وارد کنید (دستگاه‌های قبلی متصل باقی می‌مانند):")
        d.setStyleSheet("font-size: 12px; color: #B8B8B8;")
        d.setWordWrap(True)

        self.pin = PinCodeInput()
        self.pin.submitted.connect(self.accept)

        row = QHBoxLayout()
        ok_b = AnimatedButton("اتصال ⚡")
        ok_b.setObjectName("PrimaryBtn")
        ok_b.setMinimumHeight(40)
        ok_b.clicked.connect(self.accept)

        can_b = AnimatedButton("انصراف")
        can_b.setObjectName("SkipBtn")
        can_b.setMinimumHeight(40)
        can_b.clicked.connect(self.reject)
        row.addWidget(ok_b, 1)
        row.addWidget(can_b, 1)

        lay.addWidget(t)
        lay.addWidget(d)
        lay.addWidget(self.pin)
        lay.addLayout(row)


class FastDropWindow(QMainWindow):
    PAGE_SPLASH = 0
    PAGE_WIFI_PROMPT = 1
    PAGE_MAIN = 2

    def __init__(self, initial_files: Optional[List[str]] = None):
        super().__init__()
        self.setWindowTitle("FastDrop — انتقال سریع و آفلاین فایل")
        self.setMinimumSize(900, 720)
        self.resize(980, 760)
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.setAcceptDrops(True)

        self.icon_file = resource_path(os.path.join("assets", "icon.png"))
        if os.path.exists(self.icon_file):
            self.setWindowIcon(QIcon(self.icon_file))

        self.vazir_family, self.nazanin_family = self._load_custom_fonts()

        self.bridge = EngineBridge()
        self.bridge.network_updated.connect(self._on_network_updated)
        self.bridge.code_changed.connect(self._on_code_changed)
        self.bridge.connected.connect(self._on_connected)
        self.bridge.disconnected.connect(self._on_disconnected)
        self.bridge.sessions_changed.connect(self._on_sessions_changed)
        self.bridge.transfer_updated.connect(self._on_transfer_updated)
        self.bridge.pair_result.connect(self._on_pair_result)
        self.bridge.incoming_request.connect(self._on_incoming_request)
        self.bridge.clipboard_received.connect(self._on_clipboard_received)
        self.bridge.file_received.connect(self._on_file_received)
        self.bridge.ipc_files_received.connect(self._on_ipc_files)

        self.transfer_widgets: Dict[str, Tuple[QListWidgetItem, TransferRowWidget, int]] = {}
        self._current_session_seq: int = 0
        self._latest_ifaces: List[LocalInterface] = []
        self._splash_finished = False
        self._wifi_skipped = False
        self._pending_share_files: List[str] = [p for p in (initial_files or []) if os.path.isfile(p)]
        self._pending_requests: List[dict] = []
        self._tray_hint_shown = False
        self._force_quit = False

        pc_name = socket.gethostname() or "کامپیوتر ویندوز"
        self.engine = HamErsalEngine(
            device_name=pc_name,
            on_event=self._handle_engine_event,
        )

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None

        self._build_ui()
        self._apply_styles()
        self._setup_tray()
        self._paste_shortcut = QShortcut(QKeySequence.StandardKey.Paste, self)
        self._paste_shortcut.activated.connect(self._on_global_paste)
        self._start_ipc_server()
        self._start_engine_thread()
        self._play_splash_animation()

    def _load_custom_fonts(self) -> tuple[str, str]:
        vazir = "Tahoma"
        nazanin = "Tahoma"
        fonts_dir = Path(resource_path(os.path.join("assets", "fonts")))
        for fname in ("vazirmatn_regular.ttf", "vazirmatn_bold.ttf"):
            p = fonts_dir / fname
            if p.exists():
                fid = QFontDatabase.addApplicationFont(str(p))
                fams = QFontDatabase.applicationFontFamilies(fid)
                if fams:
                    vazir = fams[0]
        bn = fonts_dir / "b_nazanin.ttf"
        if bn.exists():
            fid = QFontDatabase.addApplicationFont(str(bn))
            fams = QFontDatabase.applicationFontFamilies(fid)
            if fams:
                nazanin = fams[0]
        return vazir, nazanin

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)

        self.root_stack = AnimatedStack()
        outer.addWidget(self.root_stack)

        # ==================== PAGE 0: SPLASH SCREEN ====================
        splash = QWidget()
        splash.setObjectName("SplashBg")
        sp_lay = QVBoxLayout(splash)
        sp_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sp_lay.setSpacing(14)

        self.splash_radar = RadarPulseWidget(self.icon_file, size_px=190, logo_px=86)
        self.splash_brand = QLabel("FastDrop")
        self.splash_brand.setObjectName("SplashBrand")
        self.splash_brand.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.splash_tag = QLabel("انتقال پرسرعت و بی‌سیم فایل بدون مصرف اینترنت")
        self.splash_tag.setObjectName("SplashTag")
        self.splash_tag.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.splash_bar = QProgressBar()
        self.splash_bar.setObjectName("SplashBar")
        self.splash_bar.setFixedSize(240, 6)
        self.splash_bar.setRange(0, 100)
        self.splash_bar.setTextVisible(False)

        sp_lay.addStretch(2)
        sp_lay.addWidget(self.splash_radar, 0, Qt.AlignmentFlag.AlignCenter)
        sp_lay.addWidget(self.splash_brand)
        sp_lay.addWidget(self.splash_tag)
        sp_lay.addSpacing(10)
        sp_lay.addWidget(self.splash_bar, 0, Qt.AlignmentFlag.AlignCenter)
        sp_lay.addStretch(2)
        self.root_stack.addWidget(splash)

        # ==================== PAGE 1: WI-FI PROMPT ====================
        wifi_page = QWidget()
        wp_lay = QVBoxLayout(wifi_page)
        wp_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        wp_lay.setContentsMargins(40, 40, 40, 40)

        wifi_card = QFrame()
        wifi_card.setObjectName("HeroStage")
        wifi_card.setMaximumWidth(540)
        apply_glow(wifi_card, "#750E21", blur=38, y_off=8)
        wc_lay = QVBoxLayout(wifi_card)
        wc_lay.setContentsMargins(34, 34, 34, 34)
        wc_lay.setSpacing(14)

        wifi_badge = QLabel("Wi-Fi")
        wifi_badge.setObjectName("WifiEmblem")
        wifi_badge.setFixedSize(88, 88)
        wifi_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)

        w_title = QLabel("وای‌فای خود را روشن کنید")
        w_title.setObjectName("WifiTitle")
        w_title.setAlignment(Qt.AlignmentFlag.AlignCenter)

        w_desc = QLabel(
            "برای پیدا کردن خودکار دستگاه‌ها، وای‌فای را روشن کرده و هر دو دستگاه را به یک شبکه مشترک وصل کنید.\n"
            "اگر از هات‌اسپات یا کابل شبکه استفاده می‌کنید، گزینه Skip را بزنید."
        )
        w_desc.setObjectName("NazaninDesc")
        w_desc.setWordWrap(True)
        w_desc.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.wifi_check_lbl = QLabel("")
        self.wifi_check_lbl.setObjectName("PairStatus")
        self.wifi_check_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)

        open_wifi_btn = AnimatedButton("باز کردن تنظیمات وای‌فای")
        open_wifi_btn.setObjectName("PrimaryBtn")
        open_wifi_btn.setMinimumHeight(46)
        apply_glow(open_wifi_btn, "#E3651D", blur=20, y_off=3)
        open_wifi_btn.clicked.connect(self._open_windows_wifi_settings)

        hotspot_w_btn = AnimatedButton("ساخت / باز کردن هات‌اسپات ویندوز")
        hotspot_w_btn.setObjectName("LimeOutlineBtn")
        hotspot_w_btn.setMinimumHeight(42)
        hotspot_w_btn.clicked.connect(self._open_windows_hotspot)

        btn_row_w = QHBoxLayout()
        btn_row_w.setSpacing(12)
        recheck_btn = AnimatedButton("بررسی مجدد")
        recheck_btn.setObjectName("CrimsonBtn")
        recheck_btn.setMinimumHeight(44)
        recheck_btn.clicked.connect(self._recheck_wifi)

        skip_btn = AnimatedButton("رد کردن (Skip)")
        skip_btn.setObjectName("SkipBtn")
        skip_btn.setMinimumHeight(44)
        skip_btn.clicked.connect(self._skip_wifi_prompt)

        btn_row_w.addWidget(recheck_btn, 1)
        btn_row_w.addWidget(skip_btn, 1)

        wc_lay.addWidget(wifi_badge, 0, Qt.AlignmentFlag.AlignCenter)
        wc_lay.addWidget(w_title)
        wc_lay.addWidget(w_desc)
        wc_lay.addWidget(self.wifi_check_lbl)
        wc_lay.addWidget(open_wifi_btn)
        wc_lay.addWidget(hotspot_w_btn)
        wc_lay.addLayout(btn_row_w)

        wp_lay.addWidget(wifi_card)
        self.root_stack.addWidget(wifi_page)

        # ==================== PAGE 2: MAIN APP ====================
        main_page = QWidget()
        main_layout = QVBoxLayout(main_page)
        main_layout.setContentsMargins(20, 14, 20, 16)
        main_layout.setSpacing(12)

        # Minimal Sleek Top Bar
        topbar = QFrame()
        topbar.setObjectName("TopBar")
        tb_lay = QHBoxLayout(topbar)
        tb_lay.setContentsMargins(16, 10, 16, 10)
        tb_lay.setSpacing(10)

        tb_logo = QLabel()
        if os.path.exists(self.icon_file):
            tb_logo.setPixmap(
                QPixmap(self.icon_file).scaled(
                    38, 38, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                )
            )

        brand_lbl = QLabel("FastDrop")
        brand_lbl.setObjectName("BrandWordmark")

        self.chk_tray = QCheckBox("بستن به کنار ساعت")
        self.chk_tray.setObjectName("HistoryCheck")
        self.chk_tray.setChecked(True)

        self.net_pill = QLabel("● در حال بررسی شبکه...")
        self.net_pill.setObjectName("NetPill")
        self.net_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)

        tb_lay.addWidget(tb_logo)
        tb_lay.addWidget(brand_lbl)
        tb_lay.addStretch(1)
        tb_lay.addWidget(self.chk_tray)
        tb_lay.addWidget(self.net_pill)
        main_layout.addWidget(topbar)

        # Pending right-click/SendTo share banner
        self.pending_share_bar = QFrame()
        self.pending_share_bar.setObjectName("GuideBanner")
        self.pending_share_bar.setVisible(False)
        ps_lay = QHBoxLayout(self.pending_share_bar)
        ps_lay.setContentsMargins(14, 8, 14, 8)
        self.pending_share_lbl = QLabel("")
        self.pending_share_lbl.setStyleSheet("color: #BED754; font-weight: bold;")
        ps_lay.addWidget(self.pending_share_lbl)
        main_layout.addWidget(self.pending_share_bar)
        self._refresh_pending_share_banner()

        self.inner_stack = AnimatedStack()
        main_layout.addWidget(self.inner_stack, 1)

        # --- Subpage 0: Hero Pairing Hub (with QR Code + 6-digit OTP) ---
        pair_page = QWidget()
        pair_outer = QVBoxLayout(pair_page)
        pair_outer.setContentsMargins(0, 0, 0, 0)
        pair_outer.setSpacing(12)

        hero_stage = QFrame()
        hero_stage.setObjectName("HeroStage")
        apply_glow(hero_stage, "#750E21", blur=34, y_off=8)
        hs_lay = QHBoxLayout(hero_stage)
        hs_lay.setContentsMargins(26, 22, 26, 22)
        hs_lay.setSpacing(24)

        # Right side (RTL): Radar + Code Capsule + Action Buttons
        radar_col = QVBoxLayout()
        radar_col.setAlignment(Qt.AlignmentFlag.AlignCenter)
        radar_col.setSpacing(10)

        self.pair_radar = RadarPulseWidget(self.icon_file, size_px=144, logo_px=64)

        my_code_lbl_title = QLabel("کد اختصاصی این دستگاه")
        my_code_lbl_title.setObjectName("SectionSubTitle")
        my_code_lbl_title.setAlignment(Qt.AlignmentFlag.AlignCenter)

        code_capsule = QFrame()
        code_capsule.setObjectName("CodeCapsule")
        cc_lay = QVBoxLayout(code_capsule)
        cc_lay.setContentsMargins(16, 8, 16, 8)
        self.my_code_lbl = QLabel(self._format_code(self.engine.code))
        self.my_code_lbl.setObjectName("BigCode")
        self.my_code_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        cc_lay.addWidget(self.my_code_lbl)

        mini_btns = QHBoxLayout()
        mini_btns.setSpacing(10)
        copy_btn = AnimatedButton("کپی کد")
        copy_btn.setObjectName("LimeOutlineBtn")
        copy_btn.setMinimumHeight(36)
        copy_btn.clicked.connect(self._copy_code)

        regen_btn = AnimatedButton("کد جدید")
        regen_btn.setObjectName("CrimsonBtn")
        regen_btn.setMinimumHeight(36)
        regen_btn.clicked.connect(self._regen_code)

        mini_btns.addWidget(copy_btn, 1)
        mini_btns.addWidget(regen_btn, 1)

        bottom_tools = QHBoxLayout()
        bottom_tools.setSpacing(10)
        show_qr_btn = AnimatedButton("نمایش QR Code 📷")
        show_qr_btn.setObjectName("LimeOutlineBtn")
        show_qr_btn.setMinimumHeight(38)
        show_qr_btn.clicked.connect(self._show_qr_dialog)

        hotspot_btn = AnimatedButton("هات‌اسپات ویندوز 📡")
        hotspot_btn.setObjectName("CrimsonBtn")
        hotspot_btn.setMinimumHeight(38)
        hotspot_btn.clicked.connect(self._open_windows_hotspot)

        bottom_tools.addWidget(show_qr_btn, 1)
        bottom_tools.addWidget(hotspot_btn, 1)

        self.local_ips_lbl = QLabel("در حال شناسایی شبکه...")
        self.local_ips_lbl.setObjectName("MutedHint")
        self.local_ips_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.local_ips_lbl.setWordWrap(True)

        radar_col.addWidget(self.pair_radar, 0, Qt.AlignmentFlag.AlignCenter)
        radar_col.addWidget(my_code_lbl_title)
        radar_col.addWidget(code_capsule)
        radar_col.addLayout(mini_btns)
        radar_col.addLayout(bottom_tools)
        radar_col.addWidget(self.local_ips_lbl)

        v_sep = QFrame()
        v_sep.setFixedWidth(1)
        v_sep.setStyleSheet("background-color: #3A2227;")

        # Left side (RTL): 6-digit OTP Entry + Connect CTA
        action_col = QVBoxLayout()
        action_col.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        action_col.setSpacing(14)

        act_title = QLabel("اتصال فوری با کد دستگاه مقابل")
        act_title.setObjectName("HeroTitle")
        act_desc = QLabel(
            "کد ۶ رقمی نمایش‌داده‌شده در گوشی یا لپ‌تاپ دیگر را در خانه‌های زیر وارد کنید تا مسیر انتقال مستقیم باز شود:"
        )
        act_desc.setObjectName("NazaninDesc")
        act_desc.setWordWrap(True)

        self.pin_input = PinCodeInput()
        self.pin_input.submitted.connect(self._connect_clicked)

        self.connect_btn = AnimatedButton("شروع اتصال سریع ⚡")
        self.connect_btn.setObjectName("PrimaryBtn")
        self.connect_btn.setMinimumHeight(52)
        apply_glow(self.connect_btn, "#E3651D", blur=24, y_off=4)
        self.connect_btn.clicked.connect(self._connect_clicked)

        self.pair_status_lbl = QLabel("")
        self.pair_status_lbl.setObjectName("PairStatus")
        self.pair_status_lbl.setWordWrap(True)
        self.pair_status_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)

        action_col.addStretch(1)
        action_col.addWidget(act_title)
        action_col.addWidget(act_desc)
        action_col.addSpacing(4)
        action_col.addWidget(self.pin_input)
        action_col.addSpacing(6)
        action_col.addWidget(self.connect_btn)
        action_col.addWidget(self.pair_status_lbl)
        action_col.addStretch(1)

        hs_lay.addLayout(radar_col, 4)
        hs_lay.addWidget(v_sep)
        hs_lay.addLayout(action_col, 5)
        pair_outer.addWidget(hero_stage, 1)

        steps_bar = QFrame()
        steps_bar.setObjectName("StepsBar")
        sb_lay = QHBoxLayout(steps_bar)
        sb_lay.setContentsMargins(18, 10, 18, 10)
        sb_lay.setSpacing(12)
        for num, txt in (
            ("۱", "وای‌فای یا هات‌اسپات مشترک"),
            ("۲", "اسکن QR یا ورود کد ۶ رقمی"),
            ("۳", "ارسال هم‌زمان به یک یا چند دستگاه"),
        ):
            pill = QLabel(f"  {num}  ")
            pill.setObjectName("StepNum")
            lbl = QLabel(txt)
            lbl.setObjectName("StepTxt")
            sb_lay.addWidget(pill)
            sb_lay.addWidget(lbl)
            if num != "۳":
                sb_lay.addStretch(1)
        pair_outer.addWidget(steps_bar)
        self.inner_stack.addWidget(pair_page)

        # --- Subpage 1: Connected Transfer Studio ---
        tx_page = QWidget()
        tx_lay = QVBoxLayout(tx_page)
        tx_lay.setContentsMargins(0, 0, 0, 0)
        tx_lay.setSpacing(10)

        # Connected Multi-Device Bar
        conn_bar = QFrame()
        conn_bar.setObjectName("ConnectedBar")
        cb_lay = QHBoxLayout(conn_bar)
        cb_lay.setContentsMargins(14, 10, 14, 10)
        cb_lay.setSpacing(8)

        live_dot = QLabel("●")
        live_dot.setStyleSheet("color: #BED754; font-size: 14px;")
        self.conn_info_lbl = QLabel("متصل به دستگاه")
        self.conn_info_lbl.setObjectName("ConnInfo")

        add_peer_btn = AnimatedButton("+ اتصال دستگاه دیگر")
        add_peer_btn.setObjectName("LimeOutlineBtn")
        add_peer_btn.setMinimumHeight(34)
        add_peer_btn.clicked.connect(self._open_add_peer_dialog)

        open_dir_btn = AnimatedButton("پوشه دریافتی‌ها")
        open_dir_btn.setObjectName("LimeOutlineBtn")
        open_dir_btn.setMinimumHeight(34)
        open_dir_btn.clicked.connect(self._open_downloads)

        disc_btn = AnimatedButton("قطع همه")
        disc_btn.setObjectName("CrimsonBtn")
        disc_btn.setMinimumHeight(34)
        disc_btn.clicked.connect(lambda: self._disconnect_clicked(None))

        cb_lay.addWidget(live_dot)
        cb_lay.addWidget(self.conn_info_lbl, 1)
        cb_lay.addWidget(add_peer_btn)
        cb_lay.addWidget(open_dir_btn)
        cb_lay.addWidget(disc_btn)
        tx_lay.addWidget(conn_bar)

        # Incoming File Approval Card (visible only when a file requests permission)
        self.approval_bar = QFrame()
        self.approval_bar.setObjectName("ApprovalBar")
        self.approval_bar.setVisible(False)
        ab_lay = QHBoxLayout(self.approval_bar)
        ab_lay.setContentsMargins(14, 10, 14, 10)
        ab_lay.setSpacing(10)
        self.approval_lbl = QLabel("درخواست دریافت فایل...")
        self.approval_lbl.setStyleSheet("color: #FFFFFF; font-weight: bold;")
        self.approval_lbl.setWordWrap(True)

        accept_btn = AnimatedButton("پذیرفتن ✓")
        accept_btn.setObjectName("LimePillBtn")
        accept_btn.setMinimumHeight(34)
        accept_btn.clicked.connect(lambda: self._respond_current_request(True))

        decline_btn = AnimatedButton("رد کردن ✕")
        decline_btn.setObjectName("CrimsonBtn")
        decline_btn.setMinimumHeight(34)
        decline_btn.clicked.connect(lambda: self._respond_current_request(False))

        ab_lay.addWidget(self.approval_lbl, 1)
        ab_lay.addWidget(accept_btn)
        ab_lay.addWidget(decline_btn)
        tx_lay.addWidget(self.approval_bar)

        # Clipboard Sync Bar (Two-way)
        clip_bar = QFrame()
        clip_bar.setObjectName("ClipBar")
        cl_lay = QHBoxLayout(clip_bar)
        cl_lay.setContentsMargins(12, 8, 12, 8)
        cl_lay.setSpacing(8)

        send_clip_btn = AnimatedButton("ارسال کلیپ‌بورد 📋")
        send_clip_btn.setObjectName("CrimsonBtn")
        send_clip_btn.setMinimumHeight(32)
        send_clip_btn.clicked.connect(self._send_clipboard_clicked)

        self.clip_recv_lbl = QLabel("همگام‌سازی کلیپ‌بورد: هر متن یا لینکی کپی کنید با یک کلیک ارسال می‌شود")
        self.clip_recv_lbl.setObjectName("MutedHint")

        self.copy_recv_clip_btn = AnimatedButton("کپی متن دریافتی")
        self.copy_recv_clip_btn.setObjectName("LimePillBtn")
        self.copy_recv_clip_btn.setVisible(False)
        self.copy_recv_clip_btn.clicked.connect(self._copy_received_clip)
        self._last_received_clip = ""

        self.chk_auto_clip = QCheckBox("کپی خودکار")
        self.chk_auto_clip.setObjectName("HistoryCheck")
        self.chk_auto_clip.setChecked(True)

        cl_lay.addWidget(send_clip_btn)
        cl_lay.addWidget(self.clip_recv_lbl, 1)
        cl_lay.addWidget(self.copy_recv_clip_btn)
        cl_lay.addWidget(self.chk_auto_clip)
        tx_lay.addWidget(clip_bar)

        # Dropzone
        self.drop_zone = DropZoneFrame()
        self.drop_zone.files_dropped.connect(self._send_paths)
        dz_lay = QHBoxLayout(self.drop_zone)
        dz_lay.setContentsMargins(18, 14, 18, 14)
        dz_lay.setSpacing(12)

        dz_col = QVBoxLayout()
        dz_col.setSpacing(3)
        dz_badge = QLabel("✨ پشتیبانی از Drag & Drop (تکی/گروهی)، Ctrl+V و پخش هم‌زمان به چند دستگاه")
        dz_badge.setObjectName("DragBadge")
        dz_title = QLabel("یک یا چند فایل را به اینجا بکشید و رها کنید")
        dz_title.setObjectName("HeroTitle")
        dz_sub = QLabel("قابلیت مکث و ادامه (Pause/Resume) برای فایل‌های حجیم فعال است")
        dz_sub.setObjectName("NazaninDesc")
        dz_col.addWidget(dz_badge, 0, Qt.AlignmentFlag.AlignRight)
        dz_col.addWidget(dz_title)
        dz_col.addWidget(dz_sub)

        dz_btns = QVBoxLayout()
        dz_btns.setSpacing(7)
        pick_btn = AnimatedButton("انتخاب و ارسال فایل")
        pick_btn.setObjectName("PrimaryBtn")
        pick_btn.setMinimumHeight(42)
        pick_btn.setMinimumWidth(184)
        apply_glow(pick_btn, "#E3651D", blur=20, y_off=3)
        pick_btn.clicked.connect(self._pick_files)

        paste_btn = AnimatedButton("چسباندن فایل (Ctrl+V)")
        paste_btn.setObjectName("LimeOutlineBtn")
        paste_btn.setMinimumHeight(34)
        paste_btn.setMinimumWidth(184)
        paste_btn.clicked.connect(self._paste_from_clipboard)

        dz_btns.addWidget(pick_btn)
        dz_btns.addWidget(paste_btn)
        dz_lay.addLayout(dz_col, 1)
        dz_lay.addLayout(dz_btns)
        tx_lay.addWidget(self.drop_zone)

        # Options + History Filter Row
        opts_bar = QHBoxLayout()
        opts_bar.setContentsMargins(4, 0, 4, 0)
        opts_bar.setSpacing(16)
        list_hdr = QLabel("لیست انتقال فایل‌ها")
        list_hdr.setObjectName("SectionSubTitle")

        self.chk_require_approval = QCheckBox("تایید قبل از دریافت")
        self.chk_require_approval.setObjectName("HistoryCheck")
        self.chk_require_approval.setChecked(True)
        self.chk_require_approval.toggled.connect(self._on_approval_toggled)

        self.chk_show_history = QCheckBox("نمایش فایل‌های قبلی")
        self.chk_show_history.setObjectName("HistoryCheck")
        self.chk_show_history.setChecked(False)
        self.chk_show_history.toggled.connect(self._refresh_transfer_visibility)

        opts_bar.addWidget(list_hdr)
        opts_bar.addStretch(1)
        opts_bar.addWidget(self.chk_require_approval)
        opts_bar.addWidget(self.chk_show_history)
        tx_lay.addLayout(opts_bar)

        self.tx_list = QListWidget()
        self.tx_list.setObjectName("TxList")
        self.tx_list.setSpacing(4)
        self.tx_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        tx_lay.addWidget(self.tx_list, 1)

        footer_lbl = QLabel(f"مسیر ذخیره فایل‌های دریافتی: {self.engine.save_dir}")
        footer_lbl.setObjectName("MutedHint")
        tx_lay.addWidget(footer_lbl)

        self.inner_stack.addWidget(tx_page)
        self.root_stack.addWidget(main_page)
        self._refresh_qr_code()

    def _apply_styles(self) -> None:
        v = self.vazir_family
        n = self.nazanin_family
        self.setFont(QFont(v, 10))
        self.setStyleSheet(
            f"""
            QMainWindow {{ background-color: #191919; }}
            QWidget {{ background-color: transparent; font-family: '{v}', 'Tahoma', sans-serif; }}
            QLabel {{ color: #F5F5F5; }}
            #SplashBg {{ background: qradialgradient(cx:0.5, cy:0.42, radius:0.65, stop:0 #3A1019, stop:0.55 #191919, stop:1 #121212); }}
            #SplashBrand {{ font-size: 38px; font-weight: bold; color: #FFFFFF; letter-spacing: 2px; }}
            #SplashTag {{ font-family: '{n}', '{v}', sans-serif; font-size: 16px; color: #BED754; font-weight: bold; }}
            #SplashBar {{ background-color: #262626; border-radius: 3px; }}
            #SplashBar::chunk {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #750E21, stop:0.5 #E3651D, stop:1 #BED754); border-radius: 3px; }}
            #TopBar {{ background-color: #201C1D; border: 1px solid #3A2227; border-radius: 16px; }}
            #BrandWordmark {{ font-size: 20px; font-weight: bold; color: #FFFFFF; }}
            #NetPill {{ background-color: #191919; border: 1px solid #BED754; color: #BED754; padding: 6px 13px; border-radius: 11px; font-size: 12px; font-weight: bold; }}
            #HeroStage {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #221D1E, stop:1 #1B1819); border: 1.5px solid #4A2028; border-radius: 22px; }}
            #QrBox {{ background-color: #FFFFFF; border: 2px solid #BED754; border-radius: 14px; }}
            #WifiEmblem {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #750E21, stop:1 #E3651D); color: #FFFFFF; border-radius: 44px; font-size: 20px; font-weight: bold; border: 2px solid #BED754; }}
            #WifiTitle {{ font-size: 21px; font-weight: bold; color: #FFFFFF; }}
            #HeroTitle {{ font-size: 16px; font-weight: bold; color: #FFFFFF; }}
            #SectionSubTitle {{ font-size: 13px; font-weight: bold; color: #E3651D; }}
            #NazaninDesc {{ font-family: '{n}', '{v}', sans-serif; font-size: 14.5px; color: #D4D4D4; }}
            #CodeCapsule {{ background-color: #161414; border: 2px solid #E3651D; border-radius: 14px; }}
            #BigCode {{ color: #BED754; font-size: 28px; font-weight: bold; letter-spacing: 5px; }}
            #PinDigit {{ background-color: #151414; border: 2px solid #4F212B; border-radius: 12px; color: #FFFFFF; font-size: 23px; font-weight: bold; }}
            #PinDigit:focus {{ border-color: #E3651D; background-color: #1F1819; color: #BED754; }}
            #PrimaryBtn {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #750E21, stop:0.45 #E3651D, stop:1 #F97316); color: #FFFFFF; border: 1px solid #F97316; border-radius: 13px; font-size: 13.5px; font-weight: bold; padding: 9px 18px; }}
            #PrimaryBtn:hover {{ border-color: #BED754; }}
            #PrimaryBtn:disabled {{ background: #2C2C2C; border-color: #3D3D3D; color: #888888; }}
            #CrimsonBtn {{ background-color: #750E21; color: #FFFFFF; border: 1px solid #9D1730; border-radius: 11px; font-size: 12px; font-weight: bold; padding: 7px 12px; }}
            #CrimsonBtn:hover {{ background-color: #93132B; border-color: #E3651D; }}
            #LimeOutlineBtn {{ background-color: #202517; color: #BED754; border: 1.5px solid #BED754; border-radius: 11px; font-size: 12px; font-weight: bold; padding: 7px 12px; }}
            #LimeOutlineBtn:hover {{ background-color: #BED754; color: #191919; }}
            #SkipBtn {{ background-color: #252525; color: #E5E5E5; border: 1px solid #444444; border-radius: 11px; font-size: 12px; font-weight: bold; padding: 7px 12px; }}
            #SkipBtn:hover {{ border-color: #BED754; color: #BED754; }}
            #LimePillBtn {{ background-color: #BED754; color: #191919; border: none; border-radius: 9px; font-size: 11px; font-weight: bold; padding: 5px 11px; }}
            #PauseBtn {{ background-color: #2B1F14; color: #FBBF24; border: 1px solid #E3651D; border-radius: 14px; font-size: 12px; font-weight: bold; }}
            #ResumeBtn {{ background-color: #202517; color: #BED754; border: 1px solid #BED754; border-radius: 14px; font-size: 12px; font-weight: bold; }}
            #CancelXBtn {{ background-color: #750E21; color: #FFFFFF; border: 1px solid #E3651D; border-radius: 14px; font-size: 13px; font-weight: bold; }}
            #CancelXBtn:hover {{ background-color: #E3651D; }}
            #StepsBar {{ background-color: #201C1D; border: 1px solid #352226; border-radius: 14px; }}
            #StepNum {{ background-color: #E3651D; color: #FFFFFF; border-radius: 8px; font-size: 11px; font-weight: bold; padding: 2px 4px; }}
            #StepTxt {{ font-family: '{n}', '{v}', sans-serif; font-size: 14px; color: #D4D4D4; }}
            #MutedHint {{ font-size: 11px; color: #9E9E9E; }}
            #PairStatus {{ font-size: 12.5px; color: #BED754; font-weight: bold; }}
            #ConnectedBar {{ background-color: #202516; border: 1.5px solid #BED754; border-radius: 14px; }}
            #ApprovalBar {{ background-color: #2E1318; border: 1.5px solid #E3651D; border-radius: 14px; }}
            #ClipBar {{ background-color: #211D1E; border: 1px solid #3A2227; border-radius: 12px; }}
            #ConnInfo {{ font-size: 13.5px; font-weight: bold; color: #BED754; }}
            #DropZone {{ background-color: #211B1C; border: 2px dashed #E3651D; border-radius: 16px; }}
            #DropZone[dragActive="true"] {{ background-color: #2E161B; border-color: #BED754; }}
            #DragBadge {{ background-color: #2B1419; color: #BED754; border: 1px solid #750E21; border-radius: 8px; padding: 3px 10px; font-size: 11px; font-weight: bold; }}
            #HistoryCheck {{ color: #E5E5E5; font-size: 11.5px; font-weight: bold; spacing: 6px; }}
            #HistoryCheck::indicator {{ width: 16px; height: 16px; border-radius: 5px; border: 1.5px solid #E3651D; background-color: #191919; }}
            #HistoryCheck::indicator:checked {{ background-color: #BED754; border-color: #BED754; }}
            #GuideBanner {{ background-color: #221A1B; border: 1px solid #750E21; border-radius: 12px; }}
            #TxList {{ background-color: #1C1A1B; border: 1px solid #352125; border-radius: 16px; padding: 6px; }}
            #TxRowCard {{ background-color: #242021; border: 1px solid #3D2429; border-radius: 12px; }}
            #SendBadge {{ background-color: #E3651D; color: #FFFFFF; border-radius: 8px; padding: 3px 6px; font-size: 11px; font-weight: bold; }}
            #RecvBadge {{ background-color: #BED754; color: #191919; border-radius: 8px; padding: 3px 6px; font-size: 11px; font-weight: bold; }}
            #FileName {{ font-size: 12.5px; font-weight: bold; color: #FFFFFF; }}
            #FileMeta {{ font-size: 11px; color: #A3A3A3; }}
            #TransferStatus {{ font-size: 11.5px; color: #E3651D; font-weight: bold; }}
            QProgressBar {{ background-color: #171717; border-radius: 3px; }}
            QProgressBar::chunk {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #750E21, stop:0.5 #E3651D, stop:1 #BED754); border-radius: 3px; }}
            """
        )

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = None
            return
        self.tray = QSystemTrayIcon(self)
        if os.path.exists(self.icon_file):
            self.tray.setIcon(QIcon(self.icon_file))
        self.tray.setToolTip("FastDrop — انتقال سریع فایل")

        menu = QMenu()
        act_show = QAction("نمایش FastDrop", self)
        act_show.triggered.connect(self._restore_from_tray)
        self.tray_code_act = QAction(f"کد شما: {self.engine.code}", self)
        self.tray_code_act.setEnabled(False)
        act_folder = QAction("باز کردن پوشه دریافتی‌ها", self)
        act_folder.triggered.connect(self._open_downloads)
        act_quit = QAction("خروج کامل", self)
        act_quit.triggered.connect(self._quit_completely)

        menu.addAction(act_show)
        menu.addAction(self.tray_code_act)
        menu.addAction(act_folder)
        menu.addSeparator()
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self._restore_from_tray()

    def _restore_from_tray(self) -> None:
        self.showNormal()
        self.activateWindow()
        self.raise_()

    def _quit_completely(self) -> None:
        self._force_quit = True
        self.close()

    def _start_ipc_server(self) -> None:
        def server_loop():
            try:
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind(("127.0.0.1", IPC_PORT))
                srv.listen(5)
                while True:
                    conn, _ = srv.accept()
                    try:
                        data = conn.recv(65536).decode("utf-8", errors="ignore")
                        if data:
                            files = json.loads(data)
                            if isinstance(files, list):
                                self.bridge.ipc_files_received.emit(files)
                    except Exception:
                        pass
                    finally:
                        conn.close()
            except OSError:
                pass

        threading.Thread(target=server_loop, daemon=True).start()

    def _on_ipc_files(self, files: List[str]) -> None:
        self._restore_from_tray()
        valid = [p for p in files if os.path.isfile(p)]
        if not valid:
            return
        if self.engine.sessions:
            self._send_paths(valid)
        else:
            self._pending_share_files.extend(valid)
            self._refresh_pending_share_banner()

    def _refresh_pending_share_banner(self) -> None:
        if self._pending_share_files:
            self.pending_share_lbl.setText(
                f"📤 {len(self._pending_share_files)} فایل از منوی راست‌کلیک آماده ارسال است — به محض اتصال ارسال می‌شوند."
            )
            self.pending_share_bar.setVisible(True)
        else:
            self.pending_share_bar.setVisible(False)

    def _refresh_qr_code(self) -> None:
        pass

    def _show_qr_dialog(self) -> None:
        ip = self._latest_ifaces[0].ip if self._latest_ifaces else "127.0.0.1"
        payload = build_qr_uri(self.engine.code, ip, self.engine.tcp_port)
        dlg = QDialog(self)
        dlg.setWindowTitle("اسکن QR Code — FastDrop")
        dlg.setModal(True)
        dlg.setFixedSize(360, 420)
        dlg.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        dlg.setStyleSheet(
            "QDialog { background-color: #1F1B1C; border: 2px solid #E3651D; border-radius: 18px; }"
            "QLabel { color: #F5F5F5; }"
        )
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(12)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)

        title = QLabel("با دوربین گوشی اسکن کنید")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #FFFFFF;")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)

        qr_box = QFrame()
        qr_box.setStyleSheet("background-color: #FFFFFF; border-radius: 16px; border: 2px solid #BED754;")
        ql = QVBoxLayout(qr_box)
        ql.setContentsMargins(12, 12, 12, 12)
        img_lbl = QLabel()
        img_lbl.setPixmap(make_qr_pixmap(payload, 260))
        img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ql.addWidget(img_lbl)

        code_lbl = QLabel(f"کد اتصال: {self._format_code(self.engine.code)}")
        code_lbl.setStyleSheet("font-size: 15px; font-weight: bold; color: #BED754;")
        code_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)

        close_b = AnimatedButton("بستن")
        close_b.setObjectName("CrimsonBtn")
        close_b.setMinimumHeight(38)
        close_b.clicked.connect(dlg.accept)

        lay.addWidget(title)
        lay.addWidget(qr_box, 0, Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(code_lbl)
        lay.addWidget(close_b)
        dlg.exec()

    def _play_splash_animation(self) -> None:
        brand_eff = QGraphicsOpacityEffect(self.splash_brand)
        self.splash_brand.setGraphicsEffect(brand_eff)
        brand_eff.setOpacity(0.0)
        tag_eff = QGraphicsOpacityEffect(self.splash_tag)
        self.splash_tag.setGraphicsEffect(tag_eff)
        tag_eff.setOpacity(0.0)

        a_brand = QPropertyAnimation(brand_eff, b"opacity", self)
        a_brand.setDuration(650)
        a_brand.setStartValue(0.0)
        a_brand.setEndValue(1.0)
        a_brand.setEasingCurve(QEasingCurve.Type.OutCubic)

        a_tag = QPropertyAnimation(tag_eff, b"opacity", self)
        a_tag.setDuration(750)
        a_tag.setStartValue(0.0)
        a_tag.setEndValue(1.0)
        a_tag.setEasingCurve(QEasingCurve.Type.OutCubic)

        a_bar = QPropertyAnimation(self.splash_bar, b"value", self)
        a_bar.setDuration(1450)
        a_bar.setStartValue(0)
        a_bar.setEndValue(100)
        a_bar.setEasingCurve(QEasingCurve.Type.InOutCubic)

        grp = QParallelAnimationGroup(self)
        grp.addAnimation(a_brand)
        grp.addAnimation(a_tag)
        grp.addAnimation(a_bar)
        grp.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)
        QTimer.singleShot(1600, self._finish_splash)

    def _finish_splash(self) -> None:
        self._splash_finished = True
        if is_wifi_connected(self._latest_ifaces) or self._wifi_skipped or self.engine.sessions:
            self.root_stack.slide_to(self.PAGE_MAIN)
        else:
            self.root_stack.slide_to(self.PAGE_WIFI_PROMPT)

    def _open_windows_wifi_settings(self) -> None:
        try:
            os.startfile("ms-settings:network-wifi")
        except Exception:
            pass

    def _open_windows_hotspot(self) -> None:
        try:
            os.startfile("ms-settings:network-mobilehotspot")
        except Exception:
            pass

    def _recheck_wifi(self) -> None:
        if is_wifi_connected(self._latest_ifaces):
            self.wifi_check_lbl.setText("")
            self.root_stack.slide_to(self.PAGE_MAIN)
        else:
            self.wifi_check_lbl.setText("هنوز اتصال وای‌فای فعال تشخیص داده نشد! می‌توانید Skip بزنید.")

    def _skip_wifi_prompt(self) -> None:
        self._wifi_skipped = True
        self.root_stack.slide_to(self.PAGE_MAIN)

    @staticmethod
    def _format_code(code: str) -> str:
        return f"{code[:3]}  {code[3:]}" if len(code) == 6 else code

    def _start_engine_thread(self) -> None:
        def runner():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                loop.run_until_complete(self.engine.start())
                loop.run_forever()
            finally:
                loop.run_until_complete(self.engine.stop())
                loop.close()

        self._thread = threading.Thread(target=runner, daemon=True)
        self._thread.start()

    def _handle_engine_event(self, event_type: str, data: dict) -> None:
        if event_type == "network_updated":
            self.bridge.network_updated.emit(data["interfaces"], data["port"])
        elif event_type == "code_changed":
            self.bridge.code_changed.emit(data["code"])
        elif event_type == "connected":
            self.bridge.connected.emit(
                data["token"], data["peer_name"], data["peer_platform"], data["peer_ip"], data["role"]
            )
        elif event_type == "disconnected":
            self.bridge.disconnected.emit()
        elif event_type == "sessions_changed":
            self.bridge.sessions_changed.emit(data["sessions"])
        elif event_type == "transfer_updated":
            self.bridge.transfer_updated.emit(data["item"])
        elif event_type == "incoming_request":
            self.bridge.incoming_request.emit(
                data["file_id"], data["token"], data["peer_name"], data["file_name"], int(data["file_size"])
            )
        elif event_type == "clipboard_received":
            self.bridge.clipboard_received.emit(data["peer_name"], data["text"])
        elif event_type == "file_received":
            self.bridge.file_received.emit(data["item"])

    def _on_network_updated(self, ifaces: List[LocalInterface], port: int) -> None:
        self._latest_ifaces = ifaces
        if not ifaces:
            self.net_pill.setText("● وای‌فای / هات‌اسپات متصل نیست")
            self.local_ips_lbl.setText("شبکه فعالی یافت نشد. به یک وای‌فای وصل شوید یا هات‌اسپات را روشن کنید.")
        else:
            primary = ifaces[0]
            mode = "هات‌اسپات فعال" if primary.is_hotspot else ("وای‌فای متصل" if primary.is_wifi else "شبکه محلی")
            self.net_pill.setText(f"● {mode}: {primary.ip}")
            ips_str = "  |  ".join(f"{i.ip}" for i in ifaces[:3])
            self.local_ips_lbl.setText(f"IP شبکه: {ips_str}")
        self._refresh_qr_code()

        if (
            self._splash_finished
            and self.root_stack.currentIndex() == self.PAGE_WIFI_PROMPT
            and is_wifi_connected(ifaces)
        ):
            self.root_stack.slide_to(self.PAGE_MAIN)

    def _on_code_changed(self, code: str) -> None:
        self.my_code_lbl.setText(self._format_code(code))
        if getattr(self, "tray_code_act", None):
            self.tray_code_act.setText(f"کد شما: {code}")
        self._refresh_qr_code()

    def _copy_code(self) -> None:
        QApplication.clipboard().setText(self.engine.code)
        self.pair_status_lbl.setText("کد شما با موفقیت کپی شد ✓")

    def _regen_code(self) -> None:
        self.engine.regenerate_code()

    def _connect_clicked(self) -> None:
        code = self.pin_input.code()
        if len(code) < 6:
            self.pair_status_lbl.setText("لطفاً هر ۶ رقم کد دستگاه مقابل را وارد کنید.")
            return
        self.connect_btn.setEnabled(False)
        self.pair_status_lbl.setText("در حال جستجو و اتصال در شبکه محلی...")

        def do_connect():
            async def task():
                ok, msg = await self.engine.connect_with_code(code, None)
                self.bridge.pair_result.emit(ok, msg)

            if self._loop:
                asyncio.run_coroutine_threadsafe(task(), self._loop)

        do_connect()

    def _open_add_peer_dialog(self) -> None:
        dlg = AddPeerDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            code = dlg.pin.code()
            if len(code) == 6 and self._loop:
                async def task():
                    ok, msg = await self.engine.connect_with_code(code, None)
                    self.bridge.pair_result.emit(ok, msg)

                asyncio.run_coroutine_threadsafe(task(), self._loop)

    def _on_pair_result(self, ok: bool, msg: str) -> None:
        self.connect_btn.setEnabled(True)
        self.pair_status_lbl.setText("" if ok else msg)

    def _on_connected(self, token: str, name: str, platform: str, ip: str, role: str) -> None:
        play_chime()
        self.pair_status_lbl.setText("")
        was_disconnected = self.inner_stack.currentIndex() == 0
        self._current_session_seq = self.engine.session_seq
        if was_disconnected:
            self.chk_show_history.setChecked(False)
            self._refresh_transfer_visibility()
        if self.root_stack.currentIndex() != self.PAGE_MAIN:
            self.root_stack.slide_to(self.PAGE_MAIN)
        self.inner_stack.slide_to(1)

        if self._pending_share_files:
            to_send = list(self._pending_share_files)
            self._pending_share_files.clear()
            self._refresh_pending_share_banner()
            self._send_paths(to_send)

    def _on_sessions_changed(self, sessions: List[PeerSession]) -> None:
        if not sessions:
            self.conn_info_lbl.setText("متصل نیست")
        elif len(sessions) == 1:
            s = sessions[0]
            plat_fa = "موبایل" if s.peer_platform == "android" else "کامپیوتر"
            self.conn_info_lbl.setText(f"متصل به: {s.peer_name} ({plat_fa} • {s.peer_ip})")
        else:
            names = "، ".join(s.peer_name for s in sessions[:3])
            extra = f" (+{len(sessions) - 3})" if len(sessions) > 3 else ""
            self.conn_info_lbl.setText(f"متصل به {len(sessions)} دستگاه هم‌زمان: {names}{extra}")

    def _on_disconnected(self) -> None:
        self._pending_requests.clear()
        self.approval_bar.setVisible(False)
        self.inner_stack.slide_to(0)
        self.pair_status_lbl.setText("اتصال قطع شد. می‌توانید دوباره کد را وارد کنید.")
        QTimer.singleShot(380, lambda: self.pin_input.boxes[0].setFocus())

    def _disconnect_clicked(self, token: Optional[str]) -> None:
        if self._loop:
            asyncio.run_coroutine_threadsafe(self.engine.disconnect(token=token, notify_peer=True), self._loop)

    def _on_approval_toggled(self, checked: bool) -> None:
        self.engine.require_approval = checked

    def _on_incoming_request(self, file_id: str, token: str, peer_name: str, file_name: str, file_size: int) -> None:
        play_chime()
        self._pending_requests.append(
            {
                "file_id": file_id,
                "token": token,
                "peer_name": peer_name,
                "file_name": file_name,
                "file_size": file_size,
            }
        )
        self._show_next_approval()
        if self.tray and not self.isActiveWindow():
            self.tray.showMessage("درخواست دریافت فایل", f"{peer_name}: {file_name}", QSystemTrayIcon.MessageIcon.Information, 3000)

    def _show_next_approval(self) -> None:
        if not self._pending_requests:
            self.approval_bar.setVisible(False)
            return
        req = self._pending_requests[0]
        extra = f"  ({len(self._pending_requests) - 1} مورد دیگر در صف)" if len(self._pending_requests) > 1 else ""
        self.approval_lbl.setText(
            f"📥 درخواست فایل از {req['peer_name']}:  {req['file_name']} ({format_bytes(req['file_size'])}){extra}"
        )
        self.approval_bar.setVisible(True)

    def _respond_current_request(self, accept: bool) -> None:
        if not self._pending_requests:
            self.approval_bar.setVisible(False)
            return
        req = self._pending_requests.pop(0)
        self._show_next_approval()
        if self._loop:
            asyncio.run_coroutine_threadsafe(
                self.engine.respond_to_request(req["file_id"], accept), self._loop
            )

    def _send_clipboard_clicked(self) -> None:
        txt = QApplication.clipboard().text() or ""
        if not txt.strip():
            self.clip_recv_lbl.setText("متنی در کلیپ‌بورد شما نیست!")
            return
        if self._loop:
            asyncio.run_coroutine_threadsafe(self.engine.send_clipboard_text(txt), self._loop)
            self.clip_recv_lbl.setText("متن کلیپ‌بورد ارسال شد ✓")

    def _on_clipboard_received(self, peer_name: str, text: str) -> None:
        play_chime()
        self._last_received_clip = text
        preview = text.replace("\n", " ")[:65] + ("..." if len(text) > 65 else "")
        if self.chk_auto_clip.isChecked():
            QApplication.clipboard().setText(text)
            self.clip_recv_lbl.setText(f"📋 از {peer_name} کپی شد: {preview}")
        else:
            self.clip_recv_lbl.setText(f"📋 متن جدید از {peer_name}: {preview}")
        self.copy_recv_clip_btn.setVisible(True)

    def _copy_received_clip(self) -> None:
        if self._last_received_clip:
            QApplication.clipboard().setText(self._last_received_clip)
            self.clip_recv_lbl.setText("متن دریافتی در کلیپ‌بورد کپی شد ✓")

    def _on_file_received(self, item: TransferItem) -> None:
        play_chime()
        if self.tray and not self.isActiveWindow():
            self.tray.showMessage("فایل دریافت شد ✓", f"{item.file_name} ذخیره شد.", QSystemTrayIcon.MessageIcon.Information, 3000)

    def _pick_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "انتخاب فایل‌ها برای ارسال", str(Path.home()), "همه فایل‌ها (*.*)"
        )
        if paths:
            self._send_paths(paths)

    def _on_global_paste(self) -> None:
        if self.root_stack.currentIndex() == self.PAGE_MAIN and self.inner_stack.currentIndex() == 1:
            self._paste_from_clipboard()

    def _paste_from_clipboard(self) -> None:
        if not self.engine.sessions:
            return
        mime = QApplication.clipboard().mimeData()
        if mime is None:
            return
        if mime.hasUrls():
            paths = [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and os.path.isfile(u.toLocalFile())]
            if paths:
                self._send_paths(paths)
                return
        if mime.hasImage():
            img = QApplication.clipboard().image()
            if not img.isNull():
                clip_dir = Path(tempfile.gettempdir()) / "FastDrop_Clipboard"
                clip_dir.mkdir(parents=True, exist_ok=True)
                out_file = clip_dir / f"clipboard_{int(time.time() * 1000)}.png"
                if img.save(str(out_file), "PNG"):
                    self._send_paths([str(out_file)])
                    return
        if mime.hasText():
            txt = mime.text().strip().strip('"')
            if txt and os.path.isfile(txt):
                self._send_paths([txt])

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if (
            self.root_stack.currentIndex() == self.PAGE_MAIN
            and self.inner_stack.currentIndex() == 1
            and event.mimeData().hasUrls()
        ):
            for u in event.mimeData().urls():
                if u.isLocalFile() and os.path.isfile(u.toLocalFile()):
                    event.acceptProposedAction()
                    self.drop_zone.setProperty("dragActive", True)
                    self.drop_zone.style().unpolish(self.drop_zone)
                    self.drop_zone.style().polish(self.drop_zone)
                    return
        event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self.drop_zone.setProperty("dragActive", False)
        self.drop_zone.style().unpolish(self.drop_zone)
        self.drop_zone.style().polish(self.drop_zone)

    def dropEvent(self, event: QDropEvent) -> None:
        self.drop_zone.setProperty("dragActive", False)
        self.drop_zone.style().unpolish(self.drop_zone)
        self.drop_zone.style().polish(self.drop_zone)
        if self.root_stack.currentIndex() == self.PAGE_MAIN and self.inner_stack.currentIndex() == 1:
            paths = [
                u.toLocalFile()
                for u in event.mimeData().urls()
                if u.isLocalFile() and os.path.isfile(u.toLocalFile())
            ]
            if paths:
                self._send_paths(paths)

    def _send_paths(self, paths: List[str]) -> None:
        if self._loop:
            self._loop.call_soon_threadsafe(self.engine.enqueue_files, paths)

    def _pause_transfer(self, file_id: str) -> None:
        if self._loop:
            asyncio.run_coroutine_threadsafe(self.engine.pause_transfer(file_id), self._loop)

    def _resume_transfer(self, file_id: str) -> None:
        if self._loop:
            asyncio.run_coroutine_threadsafe(self.engine.resume_transfer(file_id), self._loop)

    def _cancel_transfer(self, file_id: str) -> None:
        if self._loop:
            asyncio.run_coroutine_threadsafe(self.engine.cancel_transfer(file_id), self._loop)

    def _refresh_transfer_visibility(self) -> None:
        show_prev = self.chk_show_history.isChecked()
        for list_item, _widget, seq in self.transfer_widgets.values():
            list_item.setHidden(not show_prev and seq != self._current_session_seq)

    def _on_transfer_updated(self, item: TransferItem) -> None:
        entry = self.transfer_widgets.get(item.file_id)
        if entry is None:
            widget = TransferRowWidget(item)
            widget.cancel_requested.connect(self._cancel_transfer)
            widget.pause_requested.connect(self._pause_transfer)
            widget.resume_requested.connect(self._resume_transfer)
            list_item = QListWidgetItem()
            list_item.setSizeHint(QSize(0, 92))
            self.tx_list.insertItem(0, list_item)
            self.tx_list.setItemWidget(list_item, widget)
            seq = item.session_seq or self._current_session_seq
            self.transfer_widgets[item.file_id] = (list_item, widget, seq)
            show_prev = self.chk_show_history.isChecked()
            list_item.setHidden(not show_prev and seq != self._current_session_seq)

            eff = QGraphicsOpacityEffect(widget)
            widget.setGraphicsEffect(eff)
            fade = QPropertyAnimation(eff, b"opacity", widget)
            fade.setDuration(240)
            fade.setStartValue(0.0)
            fade.setEndValue(1.0)
            fade.setEasingCurve(QEasingCurve.Type.OutCubic)
            fade.finished.connect(lambda: widget.setGraphicsEffect(None))
            fade.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)
        else:
            _list_item, widget, _seq = entry
            widget.update_item(item)

    def _open_downloads(self) -> None:
        self.engine.save_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(str(self.engine.save_dir))

    def closeEvent(self, event) -> None:
        if (
            not self._force_quit
            and self.tray is not None
            and self.tray.isVisible()
            and self.chk_tray.isChecked()
        ):
            event.ignore()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self.tray.showMessage(
                    "FastDrop در کنار ساعت فعال است",
                    "برای باز کردن دوباره یا خروج کامل، روی آیکون FastDrop در کنار ساعت کلیک کنید.",
                    QSystemTrayIcon.MessageIcon.Information,
                    3000,
                )
            return

        if self._loop and self._loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self.engine.stop(), self._loop)
            try:
                fut.result(timeout=2.0)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self.tray:
            self.tray.hide()
        event.accept()


def _try_forward_to_running_instance(files: List[str]) -> bool:
    if not files:
        return False
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.8)
        s.connect(("127.0.0.1", IPC_PORT))
        s.sendall(json.dumps(files).encode("utf-8"))
        s.close()
        return True
    except OSError:
        return False


def main() -> None:
    def _excepthook(exc_type, exc_value, exc_tb):
        import traceback
        traceback.print_exception(exc_type, exc_value, exc_tb)

    sys.excepthook = _excepthook
    cli_files = [os.path.abspath(a) for a in sys.argv[1:] if os.path.isfile(a)]
    if cli_files and _try_forward_to_running_instance(cli_files):
        sys.exit(0)

    app = QApplication(sys.argv)
    app.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    win = FastDropWindow(initial_files=cli_files)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
