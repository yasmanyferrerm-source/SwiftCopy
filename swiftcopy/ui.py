"""Main window for SwiftCopy."""
from __future__ import annotations

import math
import os
import random
import struct
import sys

from PySide6.QtCore import (
    QAbstractTableModel, QModelIndex, QPointF, QRectF, QSettings, QSize, Qt, QTimer, Signal,
)
from PySide6.QtGui import (
    QAction, QColor, QConicalGradient, QFont, QIcon, QKeySequence, QLinearGradient, QPainter,
    QPainterPath, QPen, QRadialGradient,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QComboBox, QFileDialog, QFrame,
    QGridLayout, QHBoxLayout, QHeaderView, QLabel, QListWidget, QMainWindow, QMenu, QMessageBox,
    QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget,
    QStyle, QStyledItemDelegate, QSystemTrayIcon, QTableView, QTableWidget, QTableWidgetItem, QVBoxLayout,
    QWidget,
)

from . import APP_NAME, __version__, integration, shell, theme
from .helperproc import HelperProcess
from .log import log, log_path, log_path_for_explorer
from .dialogs import CollisionDialog, ErrorDialog, ViewChoiceDialog
from .widgets import CopyWindow, IconButton, MiniWindow, ProgressRing, SpeedGraph, Tile, make_icon
from .engine import (
    Collision, CopyEngine, ErrorAction, FINAL_STATES, Settings, Status, format_eta, format_size,
    item_speed,
)


# "When a copy starts, show" (Settings) - stored as these numbers
VIEW_CORNER, VIEW_FULL, VIEW_TRAY, VIEW_ASK = 0, 1, 2, 3


def clipboard_files() -> tuple[list[str], bool]:
    """Files copied (or cut) in Explorer: (paths, was_cut)."""
    md = QApplication.clipboard().mimeData()
    if md is None:
        return [], False
    paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile()]
    cut = False
    for fmt in md.formats():  # Explorer marks Ctrl+X with "Preferred DropEffect" = 2
        if "Preferred DropEffect" in fmt:
            raw = bytes(md.data(fmt))
            if len(raw) >= 4 and struct.unpack("<I", raw[:4])[0] & 2:
                cut = True
    return paths, cut


def _truthy(v) -> bool:
    return str(v).lower() in ("1", "true", "yes")


def repolish(w: QWidget) -> None:
    w.style().unpolish(w)
    w.style().polish(w)
    w.update()


def label(text: str = "", name: str | None = None, wrap=False) -> QLabel:
    lb = QLabel(text)
    if name:
        lb.setObjectName(name)
    lb.setWordWrap(wrap)
    return lb


def status_color(st: Status) -> QColor:
    t = theme.current
    return QColor({
        Status.PENDING: t["faint"], Status.COPYING: t["copy"], Status.VERIFYING: t["copy"],
        Status.DONE: t["ok"], Status.SKIPPED: t["move"], Status.ERROR: t["bad"],
        Status.CANCELLED: t["faint"],
    }.get(st, t["text"]))


# --------------------------------------------------------------------- widgets
class ElideLabel(QLabel):
    """Label that shortens long paths in the middle instead of stretching the window."""

    def __init__(self, text="", name=None, mode=Qt.ElideMiddle):
        super().__init__()
        if name:
            self.setObjectName(name)
        self._full = text
        self._mode = mode
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setText(text)

    def setText(self, text):  # noqa: N802
        self._full = text or ""
        self.setToolTip(self._full)
        super().setText(self.fontMetrics().elidedText(self._full, self._mode, max(self.width(), 40)))

    def resizeEvent(self, e):
        super().setText(self.fontMetrics().elidedText(self._full, self._mode, max(self.width(), 40)))
        super().resizeEvent(e)


class SourceList(QListWidget):
    """Files and folders waiting to be copied; accepts drops from Explorer."""

    changed = Signal()

    def __init__(self):
        super().__init__()
        self.setObjectName("sources")
        self.setAcceptDrops(True)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setMinimumHeight(150)

    def paths(self) -> list[str]:
        return [self.item(i).data(Qt.UserRole) for i in range(self.count())]

    def add_paths(self, paths) -> None:
        existing = {os.path.normcase(p) for p in self.paths()}
        for p in paths:
            p = os.path.normpath(p)
            if not p or os.path.normcase(p) in existing:
                continue
            existing.add(os.path.normcase(p))
            kind = "Folder" if os.path.isdir(p) else "File"
            self.addItem(f"{os.path.basename(p) or p}    —    {os.path.dirname(p)}")
            it = self.item(self.count() - 1)
            it.setData(Qt.UserRole, p)
            it.setToolTip(f"{kind}: {p}")
        self.changed.emit()

    def remove_selected(self) -> None:
        for it in self.selectedItems():
            self.takeItem(self.row(it))
        self.changed.emit()

    def clear_all(self) -> None:
        self.clear()
        self.changed.emit()

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dragMoveEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        self.add_paths(u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile())
        e.acceptProposedAction()

    def paintEvent(self, e):
        super().paintEvent(e)
        if self.count():
            return
        t = theme.current
        p = QPainter(self.viewport())
        p.setRenderHint(QPainter.Antialiasing)
        r = self.viewport().rect().adjusted(10, 10, -10, -10)
        pen = QPen(QColor(t["faint"]), 1.4, Qt.DashLine)
        p.setPen(pen)
        p.drawRoundedRect(QRectF(r), t["radius"] * 1.5, t["radius"] * 1.5)
        # tray-with-arrow glyph
        cx, cy = r.center().x(), r.center().y() - 20
        p.setPen(QPen(QColor(t["copy"]), 2.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawLine(QPointF(cx, cy - 14), QPointF(cx, cy + 4))
        p.drawPolyline([QPointF(cx - 7, cy - 3), QPointF(cx, cy + 4), QPointF(cx + 7, cy - 3)])
        p.drawPolyline([QPointF(cx - 14, cy + 2), QPointF(cx - 14, cy + 10),
                        QPointF(cx + 14, cy + 10), QPointF(cx + 14, cy + 2)])
        p.setPen(QColor(t["text"]))
        f = QFont(self.font())
        f.setPointSizeF(f.pointSizeF() + 1)
        f.setBold(True)
        p.setFont(f)
        p.drawText(QRectF(r.left(), cy + 18, r.width(), 24), Qt.AlignCenter, "Drop files and folders here")
        p.setFont(self.font())
        p.setPen(QColor(t["muted"]))
        p.drawText(QRectF(r.left(), cy + 42, r.width(), 22), Qt.AlignCenter,
                   "or use the buttons below — Ctrl+V pastes files you copied in Explorer")


class HeroPanel(QFrame):
    """The progress panel. Paints a little theme decoration behind its contents:
    Aero gloss, a neon grid, or falling Matrix code."""

    GLYPHS = "ｱｲｳｴｵｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾅﾆﾇﾈﾉﾊﾋﾌﾍﾎﾏﾐﾑﾒﾓﾔﾕﾖﾗﾘﾙﾚﾛﾜ0123456789Z:.=*+-<>¦"

    def __init__(self):
        super().__init__()
        self.setObjectName("hero")
        self._drops: list[list] = []
        self._rain = QTimer(self)
        self._rain.timeout.connect(self._step_rain)
        self.busy = False

    ANIMATED = {"rain": 70, "radar": 40, "waves": 60}

    def theme_changed(self):
        self._drops = []
        self._phase = 0.0
        ms = self.ANIMATED.get(theme.current["decor"])
        if ms:
            self._rain.start(ms)
        else:
            self._rain.stop()
        self.update()

    def _step_rain(self):
        if not self.isVisible():
            return
        if theme.current["decor"] != "rain":
            # radar sweep / waves: just move on (faster while copying)
            self._phase = getattr(self, "_phase", 0.0) + (2.2 if self.busy else 0.7)
            self.update()
            return
        col_w = 14
        cols = max(1, self.width() // col_w)
        if len(self._drops) != cols:
            self._drops = [[random.uniform(-self.height(), 0), random.uniform(2.5, 6.5),
                            [random.choice(self.GLYPHS) for _ in range(18)]] for _ in range(cols)]
        speed = 1.6 if self.busy else 0.6  # rains harder while copying
        for d in self._drops:
            d[0] += d[1] * speed
            if random.random() < 0.08:
                d[2][random.randrange(len(d[2]))] = random.choice(self.GLYPHS)
            if d[0] - len(d[2]) * 14 > self.height():
                d[0] = random.uniform(-80, 0)
                d[1] = random.uniform(2.5, 6.5)
        self.update()

    def paintEvent(self, e):
        super().paintEvent(e)
        decor = theme.current["decor"]
        if decor == "none":
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        rad = theme.current["radius"] * 2 + 2
        clip = QPainterPath()
        clip.addRoundedRect(r, rad, rad)
        p.setClipPath(clip)
        if decor == "gloss":
            g = QLinearGradient(0, 0, 0, r.height() * 0.5)
            g.setColorAt(0, QColor(255, 255, 255, 70 if theme.current["dark"] else 150))
            g.setColorAt(1, QColor(255, 255, 255, 8))
            p.fillRect(QRectF(r.left(), r.top(), r.width(), r.height() * 0.45), g)
        elif decor == "grid":
            c = QColor(theme.current["copy"])
            horizon = r.height() * 0.42
            for i in range(1, 9):  # receding horizontal lines
                y = horizon + (r.height() - horizon) * (i / 8) ** 1.8
                c.setAlpha(18 + i * 5)
                p.setPen(QPen(c, 1))
                p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
            cx = r.center().x()
            c.setAlpha(34)
            p.setPen(QPen(c, 1))
            for i in range(-14, 15):  # lines converging on the horizon
                p.drawLine(QPointF(cx + i * 12, horizon), QPointF(cx + i * 110, r.bottom()))
            m = QColor(theme.current["move"])
            m.setAlpha(60)
            p.setPen(QPen(m, 1.2))
            p.drawLine(QPointF(r.left(), horizon), QPointF(r.right(), horizon))
        elif decor == "glass":
            self._paint_glass(p, r)
        elif decor == "camo":
            self._paint_camo(p, r)
        elif decor == "radar":
            self._paint_radar(p, r)
        elif decor == "waves":
            self._paint_waves(p, r)
        elif decor == "crt":
            self._paint_crt(p, r)
        elif decor == "rain":
            f = QFont("Consolas")
            f.setPixelSize(13)
            p.setFont(f)
            base = QColor(theme.current["copy"])
            for i, (y, _speed, chars) in enumerate(self._drops):
                x = i * 14 + 2
                for j, ch in enumerate(chars):
                    cy = y - j * 14
                    if cy < -14 or cy > r.height() + 14:
                        continue
                    if j == 0:
                        col = QColor(200, 255, 210, 80)
                    else:
                        col = QColor(base)
                        col.setAlpha(max(0, 48 - j * 3))
                    p.setPen(col)
                    p.drawText(QPointF(x, cy), ch)
        p.end()


    # ---- decorations for the newer themes (all faint: they sit behind the text)
    @staticmethod
    def _paint_glass(p, r):
        for fx, fy, rad, col in ((0.12, 0.15, 0.55, "#8FD3FF"), (0.78, 0.05, 0.45, "#B58CFF"),
                                 (0.55, 1.05, 0.6, "#FFB4D9")):
            c = QColor(col)
            g = QRadialGradient(QPointF(r.left() + r.width() * fx, r.top() + r.height() * fy),
                                r.height() * rad + 40)
            c.setAlpha(70)
            g.setColorAt(0, c)
            c.setAlpha(0)
            g.setColorAt(1, c)
            p.fillRect(r, g)
        sheen = QLinearGradient(r.topLeft(), QPointF(r.left() + r.width() * 0.6, r.bottom()))
        sheen.setColorAt(0, QColor(255, 255, 255, 40))
        sheen.setColorAt(0.35, QColor(255, 255, 255, 8))
        sheen.setColorAt(0.36, QColor(255, 255, 255, 0))
        p.fillRect(r, sheen)

    @staticmethod
    def _paint_camo(p, r):
        rnd = random.Random(7)  # same pattern every time
        shades = [QColor(98, 112, 58, 38), QColor(64, 74, 38, 46), QColor(140, 128, 86, 26)]
        p.setPen(Qt.NoPen)
        for _ in range(26):
            p.setBrush(rnd.choice(shades))
            cx, cy = r.left() + rnd.random() * r.width(), r.top() + rnd.random() * r.height()
            path = QPainterPath()
            n = 7
            pts = []
            for k in range(n):
                a = k / n * 2 * math.pi
                rad = rnd.uniform(18, 54)
                pts.append(QPointF(cx + math.cos(a) * rad * 1.5, cy + math.sin(a) * rad))
            path.moveTo(pts[0])
            for k in range(n):
                a, b = pts[k], pts[(k + 1) % n]
                path.quadTo(a, QPointF((a.x() + b.x()) / 2, (a.y() + b.y()) / 2))
            p.drawPath(path)
        # corner brackets, like a targeting display
        c = QColor(theme.current["copy"])
        c.setAlpha(90)
        p.setPen(QPen(c, 2))
        L = 16
        for x, y, dx, dy in ((r.left() + 8, r.top() + 8, 1, 1), (r.right() - 8, r.top() + 8, -1, 1),
                             (r.left() + 8, r.bottom() - 8, 1, -1), (r.right() - 8, r.bottom() - 8, -1, -1)):
            p.drawLine(QPointF(x, y), QPointF(x + L * dx, y))
            p.drawLine(QPointF(x, y), QPointF(x, y + L * dy))

    def _paint_radar(self, p, r):
        t = theme.current
        red = QColor(t["copy"])
        rad = min(r.height() * 0.46, 120)
        cx, cy = r.left() + r.width() * 0.56, r.center().y()
        ring = QColor(red)
        ring.setAlpha(34)
        p.setPen(QPen(ring, 1))
        p.setBrush(Qt.NoBrush)
        for k in (1, 2, 3):
            p.drawEllipse(QPointF(cx, cy), rad * k / 3, rad * k / 3)
        p.drawLine(QPointF(cx - rad, cy), QPointF(cx + rad, cy))
        p.drawLine(QPointF(cx, cy - rad), QPointF(cx, cy + rad))
        angle = (getattr(self, "_phase", 0.0) * 3) % 360
        sweep = QConicalGradient(QPointF(cx, cy), angle)
        c = QColor(red)
        c.setAlpha(70)
        sweep.setColorAt(0, c)
        c.setAlpha(0)
        sweep.setColorAt(0.18, c)
        sweep.setColorAt(1, c)
        p.setPen(Qt.NoPen)
        p.setBrush(sweep)
        p.drawEllipse(QPointF(cx, cy), rad, rad)
        rnd = random.Random(3)
        for _ in range(4):  # a few "contacts"
            a, d = rnd.uniform(0, 2 * math.pi), rnd.uniform(0.25, 0.9) * rad
            blip = QColor(red)
            behind = (math.degrees(a) - angle) % 360
            blip.setAlpha(int(max(0, 160 - behind * 0.6)))
            p.setBrush(blip)
            p.drawEllipse(QPointF(cx + math.cos(a) * d, cy - math.sin(a) * d), 2.5, 2.5)
        # rubber stamp
        p.save()
        p.translate(r.right() - 150, r.bottom() - 26)
        p.rotate(-8)
        stamp = QColor(red)
        stamp.setAlpha(60)
        p.setPen(QPen(stamp, 2))
        p.setBrush(Qt.NoBrush)
        p.drawRect(QRectF(-4, -18, 128, 24))
        f = QFont("Courier New")
        f.setPixelSize(15)
        f.setBold(True)
        f.setLetterSpacing(QFont.AbsoluteSpacing, 2)
        p.setFont(f)
        p.drawText(QRectF(-4, -18, 128, 24), Qt.AlignCenter, "CLASSIFIED")
        p.restore()

    def _paint_waves(self, p, r):
        ph = getattr(self, "_phase", 0.0) * 0.04
        base = QColor(theme.current["copy"])
        p.setPen(Qt.NoPen)
        for k, (amp, wl, alpha, lift) in enumerate(((10, 240, 30, 0.62), (8, 180, 24, 0.74),
                                                    (6, 130, 30, 0.86))):
            path = QPainterPath(QPointF(r.left(), r.bottom()))
            y0 = r.top() + r.height() * lift
            x = r.left()
            while x <= r.right() + 8:
                y = y0 + math.sin(x / wl * 2 * math.pi + ph * (1 + k * 0.6)) * amp
                path.lineTo(x, y)
                x += 8
            path.lineTo(r.right(), r.bottom())
            path.closeSubpath()
            c = QColor(base)
            c.setAlpha(alpha)
            p.setBrush(c)
            p.drawPath(path)

    @staticmethod
    def _paint_crt(p, r):
        c = QColor(theme.current["copy"])
        c.setAlpha(14)
        p.setPen(QPen(c, 1))
        y = r.top()
        while y < r.bottom():
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
            y += 3
        glow = QRadialGradient(r.center(), max(r.width(), r.height()) * 0.7)
        g = QColor(theme.current["copy"])
        g.setAlpha(26)
        glow.setColorAt(0, g)
        glow.setColorAt(1, QColor(0, 0, 0, 90))
        p.fillRect(r, glow)


class NavButton(QPushButton):
    def __init__(self, text: str, icon: str):
        super().__init__()
        self.setObjectName("nav")
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.icon_name = icon
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 0, 10, 0)
        lay.setSpacing(11)
        self.icon_lbl = QLabel()
        self.icon_lbl.setFixedSize(18, 18)
        self.icon_lbl.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.icon_lbl.setStyleSheet("background: transparent;")
        self.text_lbl = QLabel(text)
        self.text_lbl.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.text_lbl.setStyleSheet("background: transparent; color: inherit;")
        self.badge = QLabel("")
        self.badge.setObjectName("badge")
        self.badge.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.badge.hide()
        lay.addWidget(self.icon_lbl)
        lay.addWidget(self.text_lbl)
        lay.addStretch(1)
        lay.addWidget(self.badge, 0, Qt.AlignVCenter)
        self.setMinimumHeight(40)
        self.toggled.connect(lambda _: self._sync())

    def _sync(self):
        t = theme.current
        on = self.isChecked()
        col = t["side_checked_text"] if on else t["side_text"]
        self.text_lbl.setStyleSheet(
            f"background: transparent; color: {col}; font-weight: {600 if on else 400};")
        icol = t["side_checked_text"] if on else t["side_muted"]
        self.icon_lbl.setPixmap(make_icon(self.icon_name, icol, 18).pixmap(18, 18))

    def set_badge(self, n: int, bad: bool = False):
        self.badge.setVisible(n > 0)
        text = f"{n:,}" if n < 100_000 else f"{n // 1000:,}k"
        if self.badge.text() != text:
            self.badge.setText(text)
        tone = "bad" if bad else ""
        if self.badge.property("tone") != tone:
            self.badge.setProperty("tone", tone)
            repolish(self.badge)


class ThemeCard(QPushButton):
    """A small preview of a theme for the picker."""

    def __init__(self, key: str):
        super().__init__()
        self.key = key
        self.setObjectName("themeCard")
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(150, 112)
        self.setToolTip(theme.THEMES[key]["label"] if key in theme.THEMES else "Match Windows")

    def paintEvent(self, e):
        super().paintEvent(e)
        key = self.key if self.key in theme.THEMES else theme.resolve(self.key)[0]
        t = theme.THEMES[key]
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        box = QRectF(6, 6, self.width() - 12, 68)
        rad = min(t["radius"], 6)
        path = QPainterPath()
        path.addRoundedRect(box, rad, rad)
        p.setClipPath(path)
        p.fillRect(box, QColor(t["bg"]))
        side = QRectF(box.left(), box.top(), 34, box.height())
        sc = QColor(t["side_text"]) if self.key == "xp" else QColor(t["side_text"])
        p.fillRect(side, QColor("#6F8EDF") if key == "xp" else
                   QColor("#8BB6E6") if key == "win7" else
                   QColor("#0A1A24") if key == "vista" else QColor(t["bg"]).darker(115))
        p.fillRect(QRectF(side.left() + 5, side.top() + 10, 24, 6), sc)
        p.fillRect(QRectF(side.left() + 5, side.top() + 22, 18, 4), QColor(t["side_muted"]))
        panel = QRectF(box.left() + 40, box.top() + 8, box.width() - 46, box.height() - 16)
        p.setPen(QPen(QColor(t["border"]), 1))
        p.setBrush(QColor(t["panel"]) if key not in ("matrix",) else QColor("#000000"))
        p.drawRoundedRect(panel, rad, rad)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(t["copy"]))
        p.drawRect(QRectF(panel.left() + 6, panel.top() + 8, 26, 9))
        tr = QRectF(panel.left() + 6, panel.bottom() - 16, panel.width() - 12, 7)
        p.setBrush(QColor(t["line"]))
        p.drawRect(tr)
        p.setBrush(QColor(t["ok"] if key in ("xp", "vista", "win7") else t["copy"]))
        p.drawRect(QRectF(tr.left(), tr.top(), tr.width() * 0.62, tr.height()))
        p.setClipping(False)
        p.setPen(QColor(theme.current["text"]))
        f = QFont(self.font())
        f.setBold(self.isChecked())
        p.setFont(f)
        name = "Match Windows" if self.key == "system" else t["label"]
        p.drawText(QRectF(0, 80, self.width(), 24), Qt.AlignCenter, name)
        p.end()


# ----------------------------------------------------------------- queue model
def speed_text(it) -> str:
    """Speed for one file in the queue: live while copying, its average once done."""
    if it.is_dir or it.status in (Status.PENDING, Status.CANCELLED, Status.SKIPPED):
        return ""
    sp = item_speed(it)
    if sp is None:
        return "instant" if it.status == Status.DONE and it.started else ""
    return f"{format_size(sp)}/s"


def clock(ts) -> str:
    """'1:04:09 AM' for a time.time() value."""
    import time as _t
    if not ts:
        return "–"
    lt = _t.localtime(ts)
    return f"{(lt.tm_hour % 12) or 12}:{lt.tm_min:02d}:{lt.tm_sec:02d} {'AM' if lt.tm_hour < 12 else 'PM'}"


class QueueModel(QAbstractTableModel):
    HEADERS = ["Status", "Name", "Size", "Progress", "Speed", "From", "To"]

    def __init__(self, engine: CopyEngine):
        super().__init__()
        self.engine = engine
        self._rows: list = []
        self._version = -1

    def refresh(self) -> None:
        """Sync with the engine cheaply: new files are appended, and the whole table
        only reloads when files were removed or reordered (rare)."""
        eng = self.engine
        items = eng.items
        if eng.version != self._version or len(items) < len(self._rows):
            self.beginResetModel()
            self._rows = list(items)
            self._version = eng.version
            self.endResetModel()
            return
        old, new = len(self._rows), len(items)
        if new > old:
            self.beginInsertRows(QModelIndex(), old, new - 1)
            self._rows.extend(items[old:new])
            self.endInsertRows()

    def touch_rows(self, first: int, last: int) -> None:
        """Repaint only the rows on screen (not the whole list)."""
        first = max(first, 0)
        last = min(last, len(self._rows) - 1)
        if first <= last:
            self.dataChanged.emit(self.index(first, 0), self.index(last, len(self.HEADERS) - 1))

    def item_at(self, row: int):
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()):
        return len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self.HEADERS[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        it = self.item_at(index.row())
        if it is None:
            return None
        col = index.column()
        if role == Qt.DisplayRole:
            if col == 0:
                return it.status.value
            if col == 1:
                return os.path.basename(it.src) + ("\\" if it.is_dir else "")
            if col == 2:
                return "" if it.is_dir else format_size(it.size)
            if col == 4:
                return speed_text(it)
            if col == 5:
                return os.path.dirname(it.src)
            if col == 6:
                return os.path.dirname(it.final_dst or it.dst)
        if role == Qt.UserRole:
            return it
        if role == Qt.ToolTipRole:
            tip = f"{it.src}\n→ {it.final_dst or it.dst}"
            if it.started and it.finished:
                tip += f"\n\nTook {format_eta(it.finished - it.started) if it.finished - it.started >= 1 else 'under a second'}"
            return tip + (f"\n\n{it.error}" if it.error else "")
        if role == Qt.TextAlignmentRole and col in (2, 4):
            return int(Qt.AlignRight | Qt.AlignVCenter)
        return None


class QueueDelegate(QStyledItemDelegate):
    """Draws a whole queue cell in one Python call, reading the item directly.
    (The default path asks the model for ~10 roles per cell, which made big queues sluggish.)"""

    def __init__(self, model: "QueueModel", parent=None):
        super().__init__(parent)
        self.model = model

    def paint(self, p, opt, index):
        it = self.model.item_at(index.row())
        widget = opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        style.drawPrimitive(QStyle.PE_PanelItemViewItem, opt, p, widget)
        if it is None:
            return
        t = theme.current
        col = index.column()
        rect = opt.rect.adjusted(8, 0, -8, 0)
        selected = bool(opt.state & QStyle.State_Selected)
        text_color = QColor(t["sel_text"] if selected else t["text"])
        if col == 3:
            self._bar(p, opt, it, t)
            return
        align = Qt.AlignVCenter | Qt.AlignLeft
        elide = Qt.ElideRight
        if col == 0:  # a coloured status pill
            p.save()
            p.setRenderHint(QPainter.Antialiasing)
            c = status_color(it.status)
            text = it.status.value
            fm = opt.fontMetrics
            w = fm.horizontalAdvance(text) + 24
            h = min(20, rect.height() - 8)
            pill = QRectF(rect.left(), rect.center().y() - h / 2 + 0.5, w, h)
            bg = QColor(c)
            bg.setAlpha(46 if t["dark"] else 34)
            p.setPen(Qt.NoPen)
            p.setBrush(bg)
            rad = h / 2 if t["radius"] >= 4 else min(t["radius"], 3)
            p.drawRoundedRect(pill, rad, rad)
            p.setBrush(c)
            p.drawEllipse(QRectF(pill.left() + 7, pill.center().y() - 3, 6, 6))
            p.setPen(c)
            p.setFont(opt.font)
            p.drawText(pill.adjusted(17, 0, -5, 0), int(Qt.AlignVCenter | Qt.AlignLeft), text)
            p.restore()
            return
        elif col == 1:
            text = os.path.basename(it.src) + ("\\" if it.is_dir else "")
        elif col == 2:
            text = "" if it.is_dir else format_size(it.size)
            align = Qt.AlignVCenter | Qt.AlignRight
        elif col == 4:
            text = speed_text(it)
            align = Qt.AlignVCenter | Qt.AlignRight
            if it.status != Status.COPYING and not selected:
                text_color = QColor(t["muted"])
        elif col == 5:
            text, elide = os.path.dirname(it.src), Qt.ElideMiddle
        else:
            text, elide = os.path.dirname(it.final_dst or it.dst), Qt.ElideMiddle
        if not text:
            return
        p.save()
        p.setFont(opt.font)
        p.setPen(text_color)
        p.drawText(rect, int(align), opt.fontMetrics.elidedText(text, elide, rect.width()))
        p.restore()

    @staticmethod
    def _bar(p, opt, it, t):
        if it.is_dir or it.status in (Status.PENDING, Status.CANCELLED):
            return
        if it.status == Status.DONE:
            frac = 1.0
        elif it.status in (Status.COPYING, Status.VERIFYING):
            frac = it.done / it.size if it.size else 1.0
        else:
            return
        r = QRectF(opt.rect).adjusted(8, opt.rect.height() / 2 - 3, -8, -(opt.rect.height() / 2 - 3))
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(t["line"]))
        rad = min(t["radius"], 3)
        p.drawRoundedRect(r, rad, rad)
        p.setBrush(QColor(t["ok"] if it.status == Status.DONE else (t["move"] if it.move else t["copy"])))
        p.drawRoundedRect(QRectF(r.left(), r.top(), max(r.width() * frac, 3), r.height()), rad, rad)
        p.restore()


# ----------------------------------------------------------------- main window
def group(title: str | None = None, sub: str | None = None) -> tuple[QFrame, QVBoxLayout]:
    f = QFrame()
    f.setObjectName("group")
    lay = QVBoxLayout(f)
    lay.setContentsMargins(18, 14, 18, 16)
    lay.setSpacing(8)
    if title:
        lay.addWidget(label(title, "h2"))
    if sub:
        lay.addWidget(label(sub, "muted", wrap=True))
    return f, lay


class MainWindow(QMainWindow):
    PAGES = ["New transfer", "Queue", "Problems", "Settings"]

    def __init__(self, icon: QIcon):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(icon)
        self.icon = icon
        self.resize(1080, 780)
        self.setMinimumSize(QSize(900, 640))

        # The copy thread and the window share Python's interpreter lock. A shorter
        # switch interval lets the window get its turn quickly, so it never looks frozen.
        sys.setswitchinterval(0.001)
        self.store = QSettings(APP_NAME, APP_NAME)
        self.engine = CopyEngine(self._load_settings())
        self.engine.log = log  # problems and fallbacks go to SwiftCopy.log
        self._showing_prompt = False
        self._view_dialog = None
        self._was_running = False
        self._error_rows = 0
        self._quitting = False
        self._tray_hint_shown = False
        self._last_cur = None

        self.mini = MiniWindow(icon)
        self.mini.open_main.connect(self._open_from_mini)
        self.mini.pause_clicked.connect(self.toggle_pause)
        self.mini.cancel_clicked.connect(self.cancel_all)
        # The copy window a paste / drop opens (SuperCopier-style details).
        self.copy_win = CopyWindow(icon)
        self.copy_win.minimized.connect(self._copy_win_minimized)
        self.copy_win.open_main.connect(self._open_from_copy_win)
        self.copy_win.pause_clicked.connect(self.toggle_pause)
        self.copy_win.skip_clicked.connect(self.engine.skip_current)
        self.copy_win.cancel_clicked.connect(self.cancel_all)
        self.copy_win.problems_clicked.connect(self._problems_from_copy_win)

        self.tray = QSystemTrayIcon(icon, self) if QSystemTrayIcon.isSystemTrayAvailable() else None
        if self.tray:
            self.tray.setToolTip(APP_NAME)
            self.tray.activated.connect(self._tray_clicked)
            menu = QMenu(self)
            menu.addAction("Open SwiftCopy", self.bring_to_front)
            self.tray_pause = menu.addAction("Pause", self.toggle_pause)
            menu.addSeparator()
            menu.addAction("Quit SwiftCopy", self.quit_app)
            self.tray.setContextMenu(menu)
            self.tray.show()

        # Ctrl+V in File Explorer goes through SwiftCopy. The keyboard watcher lives in a
        # small helper process (see hookhelper.py) so Windows never drops it for being slow;
        # the helper sends each paste here over the app's local pipe.
        self.paste_hook = HelperProcess(integration.pipe_name())
        self.paste_hook.options = {"drag": _truthy(self.store.value("take_drag", True)),
                                   "menus": _truthy(self.store.value("take_menus", True))}
        if integration.IS_WIN and _truthy(self.store.value("intercept_paste", True)):
            self.paste_hook.install()
        self.helper_timer = QTimer(self)
        self.helper_timer.timeout.connect(self.paste_hook.check)  # restart it if it ever closes
        self.helper_timer.start(5000)
        self.packaged = integration.is_packaged()
        if integration.IS_WIN and integration.frozen() and not self.packaged:
            try:  # keep startup / right-click entries pointing at this copy of the app
                integration.refresh_registered_paths()
            except OSError:
                pass

        central = QWidget()
        central.setObjectName("central")
        outer = QHBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.setCentralWidget(central)

        outer.addWidget(self._build_sidebar())
        main = QWidget()
        main.setObjectName("page")
        ml = QVBoxLayout(main)
        ml.setContentsMargins(22, 20, 22, 14)
        ml.setSpacing(18)
        ml.addWidget(self._build_hero())
        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_new_page())
        self.stack.addWidget(self._build_queue_page())
        self.stack.addWidget(self._build_problems_page())
        self.stack.addWidget(self._build_settings_page())
        ml.addWidget(self.stack, 1)
        outer.addWidget(main, 1)
        self.go(0)

        paste = QAction(self)
        paste.setShortcut(QKeySequence.Paste)
        paste.triggered.connect(self.paste_from_clipboard)
        self.addAction(paste)

        self.theme_changed()
        try:  # follow Windows light/dark when "Match Windows" is picked
            QApplication.styleHints().colorSchemeChanged.connect(self._system_scheme_changed)
        except AttributeError:
            pass

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(250)
        self.tick()

    # ---------------------------------------------------------------- sidebar
    def _build_sidebar(self) -> QWidget:
        side = QFrame()
        side.setObjectName("sidebar")
        side.setFixedWidth(220)
        lay = QVBoxLayout(side)
        lay.setContentsMargins(14, 18, 14, 16)
        lay.setSpacing(4)
        brand = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(self.icon.pixmap(30, 30))
        logo.setStyleSheet("background: transparent;")
        brand.addWidget(logo)
        names = QVBoxLayout()
        names.setSpacing(0)
        names.addWidget(label(APP_NAME, "brand"))
        names.addWidget(label("file copy manager", "sideNote"))
        brand.addLayout(names)
        brand.addStretch(1)
        lay.addLayout(brand)
        lay.addSpacing(22)

        self.nav_group = QButtonGroup(self)
        self.nav: list[NavButton] = []
        for i, (name, icon) in enumerate(zip(self.PAGES, ("transfer", "queue", "problems", "settings"))):
            b = NavButton(name, icon)
            b.clicked.connect(lambda _=False, i=i: self.go(i))
            self.nav_group.addButton(b, i)
            self.nav.append(b)
            lay.addWidget(b)
        lay.addStretch(1)
        pill = QFrame()
        pill.setObjectName("statusPill")
        pl = QVBoxLayout(pill)
        pl.setContentsMargins(12, 10, 12, 10)
        pl.setSpacing(2)
        self.hook_lbl = label("", "hookOn", wrap=True)
        pl.addWidget(self.hook_lbl)
        self.hook_sub = label("", "sideNote", wrap=True)
        pl.addWidget(self.hook_sub)
        lay.addWidget(pill)
        self.status_pill = pill
        lay.addSpacing(8)
        lay.addWidget(label(f"Version {__version__}", "sideNote"))
        return side

    def go(self, i: int):
        self.stack.setCurrentIndex(i)
        if hasattr(self, "timer"):
            QTimer.singleShot(0, self.tick)
        if i == 1 and hasattr(self, "model"):
            self.model.refresh()
        self.nav[i].setChecked(True)
        for b in self.nav:
            b._sync()

    # ------------------------------------------------------------------- hero
    def _build_hero(self) -> QWidget:
        """The transfer deck: progress ring, what's happening, live speed graph, stat tiles."""
        self.hero = HeroPanel()
        lay = QVBoxLayout(self.hero)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(14)

        top = QHBoxLayout()
        top.setSpacing(20)
        self.ring = ProgressRing(124)
        top.addWidget(self.ring, 0, Qt.AlignTop)

        mid = QVBoxLayout()
        mid.setSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(6)
        titles = QVBoxLayout()
        titles.setSpacing(1)
        self.kicker = label("", "kicker")
        self.title_lbl = label("Ready", "heroTitle")
        self.sub_lbl = ElideLabel("", "heroSub", Qt.ElideRight)
        self.sub_lbl.setMinimumWidth(200)
        titles.addWidget(self.kicker)
        titles.addWidget(self.title_lbl)
        titles.addWidget(self.sub_lbl)
        head.addLayout(titles, 1)
        self.pause_btn = IconButton("pause", "Pause")
        self.pause_btn.clicked.connect(self.toggle_pause)
        self.skip_btn = IconButton("skip", "Skip")
        self.skip_btn.setToolTip("Skip the file being copied")
        self.skip_btn.clicked.connect(self.engine.skip_current)
        self.cancel_btn = IconButton("stop", "Cancel", "danger", tone="bad")
        self.cancel_btn.clicked.connect(self.cancel_all)
        mid.addLayout(head)

        self.detail = QWidget()
        self.detail.setStyleSheet("background: transparent;")
        dl = QVBoxLayout(self.detail)
        dl.setContentsMargins(0, 8, 0, 0)
        dl.setSpacing(6)
        lane = QHBoxLayout()
        lane.setSpacing(6)
        self.lane_icons = [QLabel(), QLabel(), QLabel()]
        for ic in self.lane_icons:
            ic.setFixedSize(16, 16)
            ic.setStyleSheet("background: transparent;")
        lane.addWidget(self.lane_icons[0])
        self.from_lbl = ElideLabel("", "lanePath")
        lane.addWidget(self.from_lbl, 1)
        lane.addWidget(self.lane_icons[1])
        lane.addWidget(self.lane_icons[2])
        self.to_lbl = ElideLabel("", "lanePath")
        lane.addWidget(self.to_lbl, 1)
        dl.addLayout(lane)
        frow = QHBoxLayout()
        self.file_lbl = ElideLabel("", "fileName")
        frow.addWidget(self.file_lbl, 1)
        self.file_pct = label("", "statLabel")
        frow.addWidget(self.file_pct)
        dl.addLayout(frow)
        self.file_bar = QProgressBar()
        self.file_bar.setObjectName("fileBar")
        self.file_bar.setRange(0, 1000)
        dl.addWidget(self.file_bar)
        mid.addWidget(self.detail)

        # Shown when nothing has been copied yet: the quickest ways to start.
        self.quick = QWidget()
        self.quick.setStyleSheet("background: transparent;")
        ql = QHBoxLayout(self.quick)
        ql.setContentsMargins(0, 10, 0, 0)
        ql.setSpacing(8)
        for icon, text, slot in (("file", "Add files", self.add_files),
                                 ("folder", "Add folder", self.add_folder),
                                 ("paste", "Paste from Explorer", self.paste_from_clipboard)):
            b = IconButton(icon, text)
            b.clicked.connect(slot)
            ql.addWidget(b)
        ql.addStretch(1)
        mid.addWidget(self.quick)
        mid.addStretch(1)
        top.addLayout(mid, 1)

        right = QVBoxLayout()
        right.setSpacing(8)
        self.graph = SpeedGraph()
        right.addWidget(self.graph, 1)
        ctl = QHBoxLayout()
        ctl.setSpacing(6)
        for b in (self.pause_btn, self.skip_btn, self.cancel_btn):
            ctl.addWidget(b, 1)
        right.addLayout(ctl)
        self.right_col = QWidget()
        self.right_col.setStyleSheet("background: transparent;")
        self.right_col.setFixedWidth(290)
        self.right_col.setLayout(right)
        top.addWidget(self.right_col)
        lay.addLayout(top)

        self.stats = {}
        self.stats_widget = QWidget()
        self.stats_widget.setStyleSheet("background: transparent;")
        stats_box = QHBoxLayout(self.stats_widget)
        stats_box.setContentsMargins(0, 0, 0, 0)
        stats_box.setSpacing(10)
        for key, name in (("speed", "Speed"), ("eta", "Time left"), ("size", "Copied"),
                          ("files", "Files"), ("problems", "Problems")):
            tile = Tile(name)
            self.stats[key] = tile
            stats_box.addWidget(tile, 1)
        lay.addWidget(self.stats_widget)

        # When: started, ends (estimate) / finished, and how long it has been going.
        self.times_widget = QWidget()
        self.times_widget.setStyleSheet("background: transparent;")
        times_box = QHBoxLayout(self.times_widget)
        times_box.setContentsMargins(0, 0, 0, 0)
        times_box.setSpacing(10)
        self.time_tiles = {}
        for key, name in (("start", "Started"), ("end", "Ends (estimate)"), ("elapsed", "Elapsed")):
            tile = Tile(name)
            self.time_tiles[key] = tile
            times_box.addWidget(tile, 1)
        times_box.addStretch(2)
        lay.addWidget(self.times_widget)

        self.total_bar = QProgressBar()  # thin overall bar under the tiles
        self.total_bar.setObjectName("totalBar")
        self.total_bar.setRange(0, 1000)
        lay.addWidget(self.total_bar)
        self.pct_lbl = self.ring  # kept for _set_mode
        return self.hero

    def _refresh_lane_icons(self):
        t = theme.current
        for lbl, name, col in zip(self.lane_icons, ("folder", "arrow", "folder"),
                                  (t["muted"], t["faint"], t["copy"])):
            lbl.setPixmap(make_icon(name, col, 16).pixmap(16, 16))

    # ------------------------------------------------------------------ pages
    def _page(self, title: str, sub: str) -> tuple[QWidget, QVBoxLayout]:
        w = QWidget()
        w.setObjectName("page")
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        head = QVBoxLayout()
        head.setSpacing(2)
        head.addWidget(label(title, "h1"))
        head.addWidget(label(sub, "muted"))
        lay.addLayout(head)
        return w, lay

    def _build_new_page(self) -> QWidget:
        w, lay = self._page("New transfer", "Pick what to copy and where it goes.")
        zone = QFrame()
        zone.setObjectName("dropZone")
        zl = QVBoxLayout(zone)
        zl.setContentsMargins(8, 8, 8, 8)
        zl.setSpacing(6)
        self.sources = SourceList()
        self.sources.changed.connect(self._update_buttons)
        zl.addWidget(self.sources, 1)
        tools = QHBoxLayout()
        tools.setSpacing(6)
        for icon, text, slot in [("file", "Add files…", self.add_files), ("folder", "Add folder…", self.add_folder),
                                 ("paste", "Paste", self.paste_from_clipboard)]:
            b = IconButton(icon, text)
            b.clicked.connect(slot)
            tools.addWidget(b)
        tools.addStretch(1)
        self.remove_btn = QPushButton("Remove selected")
        self.remove_btn.clicked.connect(lambda: self.sources.remove_selected())
        self.clear_btn = QPushButton("Clear list")
        self.clear_btn.clicked.connect(lambda: self.sources.clear_all())
        tools.addWidget(self.remove_btn)
        tools.addWidget(self.clear_btn)
        zl.addLayout(tools)
        lay.addWidget(zone, 1)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(label("Copy into", "h2"))
        self.dest = QComboBox()
        self.dest.setEditable(True)
        self.dest.setInsertPolicy(QComboBox.NoInsert)
        self.dest.lineEdit().setPlaceholderText("Choose a destination folder")
        for d in self.store.value("recent_destinations", [], list) or []:
            self.dest.addItem(d)
        self.dest.setCurrentText("")
        self.dest.editTextChanged.connect(self._update_buttons)
        row.addWidget(self.dest, 1)
        browse = IconButton("folder", "Browse…")
        browse.clicked.connect(self.browse_dest)
        row.addWidget(browse)
        row.addSpacing(10)
        self.move_btn = IconButton("arrow", "Move", "moveBtn", tone="accent_text")
        self.move_btn.clicked.connect(lambda: self.start(move=True))
        self.copy_btn = IconButton("transfer", "Copy", "copyBtn", tone="accent_text")
        self.copy_btn.clicked.connect(lambda: self.start(move=False))
        row.addWidget(self.move_btn)
        row.addWidget(self.copy_btn)
        lay.addLayout(row)
        return w

    def _build_queue_page(self) -> QWidget:
        w, lay = self._page("Queue", "Everything SwiftCopy is doing or has done. "
                                     "Double-click a file to show it in Explorer.")
        self.model = QueueModel(self.engine)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideMiddle)
        self.table.setItemDelegate(QueueDelegate(self.model, self.table))
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        hh = self.table.horizontalHeader()
        hh.setHighlightSections(False)
        hh.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        for col, width in enumerate([118, 230, 84, 120, 96, 200]):
            self.table.setColumnWidth(col, width)
        hh.setStretchLastSection(True)
        hh.setSectionResizeMode(5, QHeaderView.Stretch)
        hh.setSectionResizeMode(6, QHeaderView.Stretch)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.queue_menu)
        self.table.doubleClicked.connect(self._open_row)
        lay.addWidget(self.table, 1)
        qb = QHBoxLayout()
        for text, slot in [("Move up", lambda: self._move_sel(-1)),
                           ("Move down", lambda: self._move_sel(1)),
                           ("Remove from queue", self._remove_sel)]:
            b = QPushButton(text)
            b.clicked.connect(slot)
            qb.addWidget(b)
        qb.addStretch(1)
        clear = QPushButton("Clear finished")
        clear.clicked.connect(self._clear_finished)
        qb.addWidget(clear)
        lay.addLayout(qb)
        return w

    def _build_problems_page(self) -> QWidget:
        w, lay = self._page("Problems", "Files that couldn't be copied. Fix the cause, then retry them.")
        self.err_table = QTableWidget(0, 2)
        self.err_table.setHorizontalHeaderLabels(["File", "What went wrong"])
        self.err_table.verticalHeader().hide()
        self.err_table.verticalHeader().setDefaultSectionSize(30)
        self.err_table.setShowGrid(False)
        self.err_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.err_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.err_table.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.err_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.err_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.err_empty = label("No problems. Files that can't be copied will show up here.", "muted")
        self.err_empty.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.err_table, 1)
        lay.addWidget(self.err_empty, 1)
        eb = QHBoxLayout()
        self.retry_btn = QPushButton("Retry failed files")
        self.retry_btn.setObjectName("primary")
        self.retry_btn.clicked.connect(self.retry_failed)
        self.save_err_btn = QPushButton("Save list…")
        self.save_err_btn.clicked.connect(self.save_errors)
        eb.addWidget(self.retry_btn)
        eb.addWidget(self.save_err_btn)
        eb.addStretch(1)
        lay.addLayout(eb)
        return w

    def _build_settings_page(self) -> QWidget:
        outer_w, outer = self._page("Settings", "Saved automatically.")
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget()
        body.setObjectName("page")
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 10, 10)
        lay.setSpacing(14)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        s = self.engine.settings

        # Appearance
        g, gl = group("Look", "Pick a theme. It changes right away.")
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        self.theme_group = QButtonGroup(self)
        self.theme_cards = []
        current_key = self.store.value("theme", "system")
        for i, key in enumerate(["system"] + theme.ORDER):
            card = ThemeCard(key)
            card.setChecked(key == current_key)
            card.clicked.connect(lambda _=False, k=key: self.set_theme(k))
            self.theme_group.addButton(card)
            self.theme_cards.append(card)
            grid.addWidget(card, i // 4, i % 4)
        grid.setColumnStretch(4, 1)
        gl.addLayout(grid)
        lay.addWidget(g)

        # Copying
        g, gl = group("Copying")
        form = QGridLayout()
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(10)
        self.set_collision = QComboBox()
        for text, val in [("Ask me", Collision.ASK), ("Overwrite", Collision.OVERWRITE),
                          ("Overwrite if newer", Collision.NEWER),
                          ("Overwrite if size or date differ", Collision.DIFFERENT),
                          ("Keep both (rename the new one)", Collision.RENAME), ("Skip it", Collision.SKIP)]:
            self.set_collision.addItem(text, val.value)
        self.set_collision.setCurrentIndex(self.set_collision.findData(s.collision.value))
        self.set_error = QComboBox()
        for text, val in [("Ask me", ErrorAction.ASK), ("Retry, then skip", ErrorAction.RETRY),
                          ("Skip it and list it under Problems", ErrorAction.SKIP),
                          ("Stop everything", ErrorAction.CANCEL)]:
            self.set_error.addItem(text, val.value)
        self.set_error.setCurrentIndex(self.set_error.findData(s.on_error.value))
        self.set_retries = QSpinBox()
        self.set_retries.setRange(1, 20)
        self.set_retries.setValue(s.retries)
        self.set_buffer = QComboBox()
        for kb in (256, 512, 1024, 4096, 8192, 16384):
            self.set_buffer.addItem(f"{kb // 1024} MB" if kb >= 1024 else f"{kb} KB", kb)
        idx = self.set_buffer.findData(s.buffer_kb)
        self.set_buffer.setCurrentIndex(idx if idx >= 0 else 2)
        self.set_speed = QSpinBox()
        self.set_speed.setRange(0, 10_000_000)
        self.set_speed.setSingleStep(1024)
        self.set_speed.setSuffix(" KB/s")
        self.set_speed.setSpecialValueText("No limit")
        self.set_speed.setValue(s.speed_limit_kbps)
        self.set_finish = QComboBox()
        self.set_finish.addItems(["Show a notification", "Do nothing", "Close the window"])
        self.set_finish.setCurrentIndex(int(self.store.value("when_finished", 0)))
        self.set_netwait = QComboBox()
        for text, secs in [("Don't wait - treat it as an error", 0), ("1 minute", 60),
                           ("5 minutes", 300), ("15 minutes", 900), ("1 hour", 3600)]:
            self.set_netwait.addItem(text, secs)
        idx = self.set_netwait.findData(s.network_wait_s)
        self.set_netwait.setCurrentIndex(idx if idx >= 0 else 2)
        self.set_paste_view = QComboBox()
        self.set_paste_view.addItems(["Small progress window (corner of the screen)",
                                      "The full SwiftCopy window", "Nothing - just the tray icon",
                                      "Ask me each time"])
        if not _truthy(self.store.value("view_choice_v2", False)):
            # 1.8: asking is the new default, once, for everyone
            self.store.setValue("paste_view", VIEW_ASK)
            self.store.setValue("view_choice_v2", True)
        self.set_paste_view.setCurrentIndex(int(self.store.value("paste_view", VIEW_ASK)))
        rows = [("When a file already exists", self.set_collision),
                ("When a file can't be copied", self.set_error),
                ("Retries", self.set_retries), ("Copy buffer", self.set_buffer),
                ("Speed limit", self.set_speed),
                ("If a shared folder drops", self.set_netwait),
                ("When everything is done", self.set_finish),
                ("When I minimize a copy, show", self.set_paste_view)]
        for r, (text, wdg) in enumerate(rows):
            form.addWidget(label(text), r, 0)
            form.addWidget(wdg, r, 1)
        form.setColumnStretch(2, 1)
        gl.addLayout(form)
        self.set_verify = QCheckBox("Check every copy against the original, read back from the disk "
                                    "(recommended - catches bad copies)")
        self.set_verify.setChecked(s.verify)
        self.set_times = QCheckBox("Keep the original modified dates")
        self.set_times.setChecked(s.keep_timestamps)
        self.set_fast = QCheckBox("Use Windows' fast copy engine (copies inside one server are "
                                  "done by the server itself)")
        self.set_fast.setChecked(s.fast_engine)
        self.set_parallel = QCheckBox("Copy small files several at a time (much faster on shared folders)")
        self.set_parallel.setChecked(s.parallel_small)
        gl.addWidget(self.set_verify)
        gl.addWidget(self.set_times)
        gl.addWidget(self.set_fast)
        gl.addWidget(self.set_parallel)
        lay.addWidget(g)
        for wdg in (self.set_collision, self.set_error, self.set_buffer, self.set_finish,
                    self.set_paste_view, self.set_netwait):
            wdg.currentIndexChanged.connect(self._apply_settings)
        for wdg in (self.set_retries, self.set_speed):
            wdg.valueChanged.connect(self._apply_settings)
        for wdg in (self.set_verify, self.set_times, self.set_fast, self.set_parallel):
            wdg.toggled.connect(self._apply_settings)

        # Windows
        g, gl = group("Windows", "These only affect your user account. No admin rights needed.")
        win = integration.IS_WIN
        self.int_paste = QCheckBox("Use SwiftCopy when I press Ctrl+V in File Explorer or on the desktop")
        self.int_paste.setChecked(win and self.paste_hook.active)
        self.int_drag = QCheckBox("Use SwiftCopy when I drag files between folders (right-drag shows "
                                  "SwiftCopy's menu)")
        self.int_drag.setChecked(win and self.paste_hook.options["drag"])
        self.int_menus = QCheckBox("Use SwiftCopy for Windows' own Paste (right-click menu and the "
                                   "Paste button)")
        self.int_menus.setChecked(win and self.paste_hook.options["menus"])
        self.int_menu = QCheckBox("Show “Paste with SwiftCopy” when I right-click a folder")
        self.int_menu.setChecked(integration.context_menu_enabled())
        self.int_sendto = QCheckBox("Show SwiftCopy in the right-click “Send to” menu")
        self.int_sendto.setChecked(shell.is_installed())
        self.int_startup = QCheckBox("Start SwiftCopy when Windows starts (in the tray)")
        self.int_startup.setChecked(integration.autostart_enabled())
        self.int_tray = QCheckBox("Keep SwiftCopy running in the tray when I close the window")
        self.int_tray.setChecked(_truthy(self.store.value("keep_in_tray", True)))
        for cb in (self.int_paste, self.int_drag, self.int_menus, self.int_menu, self.int_sendto,
                   self.int_startup, self.int_tray):
            cb.setEnabled(win if cb is not self.int_tray else self.tray is not None)
            gl.addWidget(cb)
        if self.packaged:
            # Store installs can't change Explorer's menus or the Run list; Windows manages startup.
            for cb in (self.int_menu, self.int_sendto, self.int_startup):
                cb.hide()
            row = QHBoxLayout()
            row.addWidget(label("SwiftCopy starts with Windows in the tray. Turn that on or off in "
                                "Windows Settings → Apps → Startup.", "muted", wrap=True), 1)
            startup_btn = QPushButton("Open startup settings")
            startup_btn.clicked.connect(integration.open_startup_settings)
            row.addWidget(startup_btn)
            gl.addLayout(row)
        self.int_paste.toggled.connect(self._toggle_paste_hook)
        self.int_drag.toggled.connect(lambda on: self._set_takeover("drag", on))
        self.int_menus.toggled.connect(lambda on: self._set_takeover("menus", on))
        self.int_menu.toggled.connect(lambda on: self._apply_integration(integration.set_context_menu, on))
        self.int_sendto.toggled.connect(self._toggle_sendto)
        self.int_startup.toggled.connect(lambda on: self._apply_integration(integration.set_autostart, on))
        self.int_tray.toggled.connect(lambda on: self.store.setValue("keep_in_tray", on))
        gl.addWidget(label("When SwiftCopy isn't sure where a drop or paste should go (a zip, This "
                           "PC, a phone, another program...) it hands it to Windows' own copier. "
                           "Dragging from the desktop also stays with Windows.", "muted", wrap=True))
        lay.addWidget(g)

        g, gl = group("Troubleshooting")
        self.hook_status = label("", wrap=True)
        gl.addWidget(self.hook_status)
        self.hook_last = label("", "muted", wrap=True)
        gl.addWidget(self.hook_last)
        row = QHBoxLayout()
        open_log = QPushButton("Open log")
        open_log.clicked.connect(self.open_log)
        rearm = QPushButton("Restart Ctrl+V takeover")
        rearm.clicked.connect(self.restart_hook)
        row.addWidget(open_log)
        row.addWidget(rearm)
        row.addStretch(1)
        gl.addLayout(row)
        lay.addWidget(g)
        lay.addStretch(1)
        return outer_w

    # ----------------------------------------------------------------- theming
    def set_theme(self, key: str):
        self.store.setValue("theme", key)
        for c in getattr(self, "theme_cards", []):
            c.setChecked(c.key == key)
        theme.apply(QApplication.instance(), key)
        self.theme_changed()

    def _system_scheme_changed(self, *_):
        if self.store.value("theme", "system") == "system":
            self.set_theme("system")

    def theme_changed(self):
        for b in self.nav:
            b._sync()
        self.hero.theme_changed()
        for c in getattr(self, "theme_cards", []):
            c.update()
        for w in (self.file_bar, self.total_bar):
            repolish(w)
        for b in self.findChildren(IconButton):
            b.refresh_icon()
        self._refresh_lane_icons()
        self.ring.update()
        self.graph.update()
        self.mini.theme_changed()
        self.copy_win.theme_changed()
        theme.dark_title_bar(self.copy_win, theme.current["dark"])
        theme.dark_title_bar(self, theme.current["dark"])
        self.table.viewport().update()
        self.sources.viewport().update()

    def showEvent(self, e):
        super().showEvent(e)
        theme.dark_title_bar(self, theme.current["dark"])
        QTimer.singleShot(0, self.tick)  # catch up right away after being hidden in the tray

    # --------------------------------------------------------------- settings
    def _load_settings(self) -> Settings:
        st = self.store
        d = Settings()

        def get(key, default, typ):
            try:
                return typ(st.value(key, default))
            except (TypeError, ValueError):
                return default

        try:
            collision = Collision(st.value("collision", d.collision.value))
            on_error = ErrorAction(st.value("on_error", d.on_error.value))
        except ValueError:
            collision, on_error = d.collision, d.on_error
        return Settings(
            collision=collision,
            on_error=on_error,
            retries=get("retries", d.retries, int),
            buffer_kb=get("buffer_kb", d.buffer_kb, int),
            speed_limit_kbps=get("speed_limit_kbps", d.speed_limit_kbps, int),
            verify=_truthy(st.value("verify", d.verify)) or not _truthy(st.value("verify_v2", False)),
            keep_timestamps=_truthy(st.value("keep_timestamps", d.keep_timestamps)),
            network_wait_s=get("network_wait_s", d.network_wait_s, int),
            parallel_small=_truthy(st.value("parallel_small", d.parallel_small)),
            fast_engine=_truthy(st.value("fast_engine", d.fast_engine)),
        )

    def _apply_settings(self, *_):
        s = self.engine.settings
        s.collision = Collision(self.set_collision.currentData())
        s.on_error = ErrorAction(self.set_error.currentData())
        s.retries = self.set_retries.value()
        s.buffer_kb = int(self.set_buffer.currentData())
        s.speed_limit_kbps = self.set_speed.value()
        s.verify = self.set_verify.isChecked()
        s.keep_timestamps = self.set_times.isChecked()
        s.network_wait_s = int(self.set_netwait.currentData())
        s.parallel_small = self.set_parallel.isChecked()
        s.fast_engine = self.set_fast.isChecked()
        st = self.store
        st.setValue("collision", s.collision.value)
        st.setValue("on_error", s.on_error.value)
        st.setValue("retries", s.retries)
        st.setValue("buffer_kb", s.buffer_kb)
        st.setValue("speed_limit_kbps", s.speed_limit_kbps)
        st.setValue("verify", s.verify)
        st.setValue("verify_v2", True)  # 1.8: verify became the default once for everyone
        st.setValue("keep_timestamps", s.keep_timestamps)
        st.setValue("network_wait_s", s.network_wait_s)
        st.setValue("parallel_small", s.parallel_small)
        st.setValue("fast_engine", s.fast_engine)
        st.setValue("when_finished", self.set_finish.currentIndex())
        st.setValue("paste_view", self.set_paste_view.currentIndex())

    def _apply_integration(self, fn, on: bool):
        try:
            fn(on)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, APP_NAME, f"Couldn't change that setting:\n{e}")

    def _toggle_sendto(self, on: bool):
        self._apply_integration(lambda v: shell.install_sendto() if v else shell.uninstall_sendto(), on)

    def _toggle_paste_hook(self, on: bool):
        self.store.setValue("intercept_paste", on)
        if on:
            if not self.paste_hook.install():
                QMessageBox.warning(self, APP_NAME, "Windows didn't allow SwiftCopy to watch for "
                                    "Ctrl+V. Right-click → Paste with SwiftCopy still works.")
                self.int_paste.blockSignals(True)
                self.int_paste.setChecked(False)
                self.int_paste.blockSignals(False)
                self.store.setValue("intercept_paste", False)
            elif not self.int_tray.isChecked():
                self.int_tray.setChecked(True)  # the takeover needs SwiftCopy to stay running
        else:
            self.paste_hook.uninstall()

    def _set_takeover(self, key: str, on: bool) -> None:
        """Drag & drop / Paste-menu takeover live in the helper: restart it with the change."""
        self.store.setValue({"drag": "take_drag", "menus": "take_menus"}[key], on)
        self.paste_hook.options[key] = on
        if self.paste_hook.enabled:
            self.paste_hook.uninstall()
            self.paste_hook.install()
        if on and not self.int_paste.isChecked():
            self.int_paste.setChecked(True)  # the takeover runs in the same helper as Ctrl+V

    def open_log(self):
        if not os.path.exists(log_path()):
            log("log opened")
        path = log_path_for_explorer()
        shell.open_in_explorer(path if os.path.exists(path) else os.path.dirname(path))

    def restart_hook(self):
        if not integration.IS_WIN:
            return
        self.paste_hook.uninstall()
        ok = self.paste_hook.install()
        self.int_paste.blockSignals(True)
        self.int_paste.setChecked(ok)
        self.int_paste.blockSignals(False)
        self.store.setValue("intercept_paste", ok)
        self.statusBar().showMessage("Ctrl+V takeover restarted." if ok else
                                     "Windows didn't allow the Ctrl+V takeover. See the log.", 6000)

    def _update_hook_status(self):
        if not hasattr(self, "hook_status"):
            return
        if not integration.IS_WIN:
            self.hook_status.setText("Ctrl+V takeover is only available on Windows.")
            self.hook_last.setText("")
            return
        if self.paste_hook.active:
            extra = f" It has restarted itself {self.paste_hook.restarts} time(s)." if self.paste_hook.restarts else ""
            where = " (handled by another open SwiftCopy)" if self.paste_hook.elsewhere else ""
            self.hook_status.setText("Ctrl+V takeover is running" + where + ". It checks itself every 5 "
                                     "seconds and switches itself back on if Windows turns it off." + extra)
        elif self.int_paste.isChecked():
            self.hook_status.setText("Ctrl+V takeover should be on but isn't running. "
                                     "Press Restart, and send the log if it keeps happening.")
        else:
            self.hook_status.setText("Ctrl+V takeover is turned off.")
        last = self.paste_hook.last_decision
        self.hook_last.setText(f"Last Ctrl+V in Explorer: {last}" if last else
                               "No Ctrl+V in Explorer yet since SwiftCopy started.")

    # ---------------------------------------------------------------- sources
    def add_files(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Add files")
        self.sources.add_paths(files)

    def add_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Add folder")
        if d:
            self.sources.add_paths([d])

    def browse_dest(self):
        d = QFileDialog.getExistingDirectory(self, "Copy into", self.dest.currentText())
        if d:
            self.dest.setCurrentText(os.path.normpath(d))

    def paste_from_clipboard(self):
        paths, cut = clipboard_files()
        if not paths:
            self.statusBar().showMessage("Nothing to paste. Copy files in File Explorer first (Ctrl+C).", 4000)
            return
        self.go(0)
        self.sources.add_paths(paths)
        if cut:
            self.statusBar().showMessage("These files were cut in Explorer, so Move is probably what you want.", 6000)

    def helper_paste(self, paths, dest, move):
        """Ctrl+V caught in File Explorer by the helper process."""
        if not paths:
            return
        if not dest:
            # The helper couldn't tell which folder Explorer shows - let the user pick it.
            self.set_sources(paths)
            self.statusBar().showMessage("SwiftCopy couldn't tell which folder Explorer is showing. "
                                         "Choose where to copy, then press Copy or Move.", 12000)
            return
        was_running = self.engine.is_running
        self.engine.add_job(paths, dest, move=move)
        self.go(1)
        if self.isVisible() and not self.isMinimized() and self.isActiveWindow():
            return  # already looking at SwiftCopy - the queue shows it
        if was_running and (self.mini.isVisible() or self.copy_win.isVisible()
                            or self._view_dialog is not None):
            return  # joins the copy you're already watching
        self.present_copy(len(paths), dest, move)

    def present_copy(self, count: int, dest: str, move: bool) -> None:
        """A copy just started (paste, drop...): open the copy window with all the details."""
        self.mini.hide()
        self._last_copy = (count, dest, move)
        self.copy_win.show_for_copy()
        theme.dark_title_bar(self.copy_win, theme.current["dark"])
        QTimer.singleShot(0, self.tick)

    def _copy_win_minimized(self) -> None:
        """The copy window was minimized: keep watching the way the user likes (or ask)."""
        if not self.engine.is_running:
            return
        count, dest, move = getattr(self, "_last_copy", (0, "", False))
        count = count or self.engine.snapshot()["files_total"]
        view = int(self.store.value("paste_view", VIEW_ASK))
        if view == VIEW_ASK:
            if self._view_dialog is not None:
                return
            into = os.path.basename(os.path.normpath(dest)) or dest or "the destination"
            dlg = ViewChoiceDialog(count, into, move, None)
            theme.dark_title_bar(dlg, theme.current["dark"])
            dlg.setWindowIcon(self.windowIcon())
            dlg.chosen.connect(self._view_chosen)
            dlg.finished.connect(lambda _=0: setattr(self, "_view_dialog", None))
            self._view_dialog = dlg
            scr = QApplication.primaryScreen()
            dlg.adjustSize()
            if scr is not None:
                g = scr.availableGeometry()
                dlg.move(g.center().x() - dlg.width() // 2, g.center().y() - dlg.height() // 2)
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            return
        self._show_view({VIEW_FULL: "full", VIEW_TRAY: "tray"}.get(view, "corner"))

    def _view_chosen(self, choice: str, remember: bool) -> None:
        if remember:
            idx = {"corner": VIEW_CORNER, "full": VIEW_FULL, "tray": VIEW_TRAY}[choice]
            self.store.setValue("paste_view", idx)
            self.set_paste_view.blockSignals(True)
            self.set_paste_view.setCurrentIndex(idx)
            self.set_paste_view.blockSignals(False)
        self._show_view(choice)

    def _show_view(self, choice: str) -> None:
        self.copy_win.hide()
        if choice == "full":
            self.mini.hide()
            self.go(1)
            self.bring_to_front()
        elif choice == "tray" and self.tray is not None:
            self.mini.hide()
            if self.isVisible() and not self.isActiveWindow():
                self.hide()
            self.tray.showMessage(APP_NAME, "Copying in the background. Click the tray icon to "
                                  "see how it's going.", QSystemTrayIcon.Information, 4000)
        else:  # corner (also the fallback when there's no tray)
            if self.isVisible() and not self.isActiveWindow():
                self.hide()
            self.mini.show_for_paste()
        QTimer.singleShot(0, self.tick)

    def _open_from_mini(self):
        self.mini.hide()
        self.go(1)
        self.bring_to_front()

    def _open_from_copy_win(self):
        self.copy_win.hide()
        self.go(1)
        self.bring_to_front()

    def _problems_from_copy_win(self):
        self.copy_win.hide()
        self.go(2)
        self.bring_to_front()

    def set_sources(self, paths, dest=None, move=False, autostart=False):
        self.go(0)
        self.sources.add_paths(paths)
        if dest:
            self.dest.setCurrentText(dest)
        if autostart and dest and self.sources.count():
            was_running = self.engine.is_running
            n = self.sources.count()
            self.start(move=move)
            if self.engine.is_running and not (self.isVisible() and self.isActiveWindow()):
                if not (was_running and (self.mini.isVisible() or self.copy_win.isVisible()
                                     or self._view_dialog is not None)):
                    self.present_copy(n, dest, move)
                return
        self.bring_to_front()

    def _update_buttons(self, *_):
        ok = self.sources.count() > 0 and bool(self.dest.currentText().strip())
        self.copy_btn.setEnabled(ok)
        self.move_btn.setEnabled(ok)
        has = self.sources.count() > 0
        self.remove_btn.setEnabled(has)
        self.clear_btn.setEnabled(has)

    # --------------------------------------------------------------- transfers
    def start(self, move: bool):
        dest = self.dest.currentText().strip().strip('"')
        srcs = self.sources.paths()
        if not srcs or not dest:
            return
        if not os.path.isdir(dest):
            r = QMessageBox.question(self, APP_NAME, f"This folder doesn't exist yet:\n{dest}\n\nCreate it?")
            if r != QMessageBox.Yes:
                return
            try:
                os.makedirs(dest, exist_ok=True)
            except OSError as e:
                QMessageBox.warning(self, APP_NAME, f"Couldn't create the folder:\n{e}")
                return
        self._remember_dest(dest)
        self.engine.add_job(srcs, dest, move=move)
        self.sources.clear_all()
        self.go(1)

    def _remember_dest(self, dest: str):
        recent = [dest] + [d for d in (self.store.value("recent_destinations", [], list) or [])
                           if os.path.normcase(d) != os.path.normcase(dest)]
        recent = recent[:10]
        self.store.setValue("recent_destinations", recent)
        self.dest.blockSignals(True)
        self.dest.clear()
        self.dest.addItems(recent)
        self.dest.setCurrentText(dest)
        self.dest.blockSignals(False)

    def toggle_pause(self):
        if self.engine.is_paused:
            self.engine.resume()
        else:
            self.engine.pause()
        self.tick()

    def cancel_all(self):
        if not self.engine.is_running:
            return
        if QMessageBox.question(self, APP_NAME, "Stop all remaining copies?") == QMessageBox.Yes:
            self.engine.cancel_all()

    def retry_failed(self):
        failed = self.engine.take_failed()
        groups: dict = {}
        for it in failed:
            if os.path.exists(it.src):  # each file goes back to its own folder
                groups.setdefault((os.path.dirname(it.dst), it.move), []).append(it.src)
        for (dest, move), srcs in groups.items():
            self.engine.add_job(srcs, dest, move=move)
        if groups:
            self.go(1)

    def save_errors(self):
        if not self.engine.errors:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Save list", "SwiftCopy problems.txt",
                                              "Text files (*.txt)")
        if path:
            with open(path, "w", encoding="utf-8") as f:
                for src, msg in self.engine.errors:
                    f.write(f"{src}\t{msg}\n")

    # ------------------------------------------------------------------ queue
    def _selected_ids(self) -> set:
        rows = {i.row() for i in self.table.selectionModel().selectedRows()}
        return {self.model.item_at(r).id for r in rows if self.model.item_at(r)}

    def _move_sel(self, direction):
        self.engine.move_items(self._selected_ids(), direction)
        self.model.refresh()

    def _remove_sel(self):
        self.engine.remove_items(self._selected_ids())
        self.model.refresh()

    def _clear_finished(self):
        self.engine.clear_finished()
        self.model.refresh()

    def _open_row(self, index):
        it = self.model.item_at(index.row())
        if it:
            target = it.final_dst if it.status == Status.DONE else it.src
            if os.path.exists(target):
                shell.open_in_explorer(target)

    def queue_menu(self, pos):
        index = self.table.indexAt(pos)
        it = self.model.item_at(index.row()) if index.isValid() else None
        m = QMenu(self)
        if it:
            m.addAction("Show the original in Explorer",
                        lambda: shell.open_in_explorer(it.src) if os.path.exists(it.src) else None)
            if it.status == Status.DONE:
                m.addAction("Show the copy in Explorer", lambda: shell.open_in_explorer(it.final_dst))
            m.addSeparator()
        m.addAction("Move up", lambda: self._move_sel(-1))
        m.addAction("Move down", lambda: self._move_sel(1))
        m.addAction("Remove from queue", self._remove_sel)
        m.addSeparator()
        m.addAction("Clear finished", self._clear_finished)
        m.exec(self.table.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------------- tick
    def _set_mode(self, mode: str):
        self._mode = mode
        for w in (self.file_bar, self.total_bar):
            if w.property("mode") != mode:
                w.setProperty("mode", mode)
                repolish(w)

    def tick(self):
        snap = self.engine.snapshot()
        running = self.engine.is_running
        if running and not self._was_running:
            self.graph.clear()  # a fresh run gets a fresh speed graph
        if self.mini.isVisible():
            self.mini.update_from(snap, running, self.engine.is_paused, self.engine.last_summary or {})
        if self.copy_win.isVisible():
            self.copy_win.update_from(snap, running, self.engine.is_paused, self.engine.last_summary or {})
        if not self.isVisible() or self.isMinimized():
            # Hidden in the tray: skip all drawing work, just keep the essentials going.
            if self.tray:
                total = snap["total_bytes"]
                pct = snap["done_bytes"] / total * 100 if total else 0
                self.tray.setToolTip(f"{APP_NAME}: {pct:.0f}%" if running else APP_NAME)
            if self.engine.prompt is not None and not self._showing_prompt:
                self._show_prompt()
            if self._was_running and not running:
                self._finished()
            self._was_running = running
            return
        queue_visible = self.stack.currentIndex() == 1
        if queue_visible:
            self.model.refresh()
            vp = self.table.viewport()
            top = self.table.rowAt(0)
            bottom = self.table.rowAt(vp.height() - 1)
            if top >= 0:
                self.model.touch_rows(top, bottom if bottom >= 0 else self.model.rowCount() - 1)
        summary = self.engine.last_summary or {}
        total, done = snap["total_bytes"], snap["done_bytes"]
        frac = done / total if total else 0.0
        cur = snap["current"]
        pending = self.engine.pending_count()
        paused = self.engine.is_paused
        self.hero.busy = running and not paused
        self.stats["problems"].setText(f"{snap['errors']:,}" if snap["errors"] else "None")
        self.stats["problems"].setProperty("bad", bool(snap["errors"]))

        if running:
            moving = cur is not None and cur.move
            mode = "move" if moving else "copy"
            self._set_mode(mode)
            self.graph.add(snap["speed"], mode, paused)
            self.graph.show()
            self.quick.hide()
            state = snap["state"]
            verb = "Moving" if moving else "Copying"
            self.kicker.setText(("MOVE" if moving else "COPY") + (" · PAUSED" if paused else ""))
            if state == "Copying":
                n = snap["files_done"] + (1 if cur is not None and not cur.is_dir else 0)
                self.title_lbl.setText(f"{verb} file {min(max(n, 1), max(snap['files_total'], 1)):,} "
                                       f"of {snap['files_total']:,}")
            else:
                self.title_lbl.setText(state)
            if state == "Waiting for network":
                self.sub_lbl.setText(f"{snap['waiting_for']} isn't answering - "
                                     "SwiftCopy carries on as soon as it's back")
            else:
                self.sub_lbl.setText(f"Into {os.path.basename(os.path.dirname(cur.dst)) or cur.dst}"
                                     if cur is not None else "Getting the file list ready…")
            self.ring.set(frac, mode, format_eta(snap["eta"]) + " left" if snap["eta"] else "",
                          busy=not paused)
            self.stats["speed"].setText(f"{format_size(snap['speed'])}/s" if snap["speed"] else "–")
            self.stats["eta"].setText(format_eta(snap["eta"]))
            self.stats["size"].setText(f"{format_size(done)} / {format_size(total)}")
            self.stats["files"].setText(f"{snap['files_done']:,} / {snap['files_total']:,}")
            self._set_times(snap)
            self.stats_widget.show()
            self.total_bar.show()
            self.total_bar.setValue(int(frac * 1000))
            if cur is not None:
                self.detail.show()
                self.from_lbl.setText(os.path.dirname(cur.src))
                self.to_lbl.setText(os.path.dirname(cur.dst))
                self.file_lbl.setText(os.path.basename(cur.src))
                f = cur.done / cur.size if cur.size else 1.0
                self.file_bar.setValue(int(f * 1000))
                self.file_pct.setText(f"{format_size(cur.done)} of {format_size(cur.size)}")
                if cur is not self._last_cur:
                    self._last_cur = cur
                    row = self.engine.current_index
                    if (queue_visible and row >= 0 and row < self.model.rowCount()
                            and not self.table.selectionModel().hasSelection()):
                        self.table.scrollTo(self.model.index(row, 0))
            else:
                self.detail.hide()
        else:
            self.detail.hide()
            if snap["files_total"]:
                self.quick.hide()
                self.stats_widget.show()
                self.total_bar.hide()
                self.graph.setVisible(len(self.graph.data) > 1)
                self.stats["speed"].setText("–")
                self.stats["eta"].setText("–")
                self.stats["size"].setText(format_size(done))
                self.stats["files"].setText(f"{snap['files_done']:,} / {snap['files_total']:,}")
                self._set_times(snap)
                secs = summary.get("seconds") or 0
                took = f" in {format_eta(secs)}" if secs >= 1 else ""
                if summary.get("cancelled"):
                    self._set_mode("copy")
                    self.kicker.setText("STOPPED")
                    self.ring.set(frac, "copy", "stopped")
                    self.title_lbl.setText("Stopped")
                    self.sub_lbl.setText(f"{snap['files_done']:,} of {snap['files_total']:,} files finished "
                                         "before you cancelled.")
                elif snap["errors"]:
                    self._set_mode("move")
                    self.kicker.setText("FINISHED")
                    self.ring.set(frac, "bad", "problems")
                    self.title_lbl.setText("Finished with problems")
                    self.sub_lbl.setText(f"{snap['errors']} file(s) couldn't be copied. "
                                         "Open Problems to see why and retry.")
                else:
                    self._set_mode("done")
                    self.kicker.setText("FINISHED")
                    self.ring.set(1.0, "done", "all done")
                    self.title_lbl.setText("All done")
                    self.sub_lbl.setText(f"{snap['files_done']:,} files, {format_size(total)}{took}.")
            else:
                self.total_bar.hide()
                self.stats_widget.hide()
                self.times_widget.hide()
                self.graph.hide()
                self.quick.setVisible(self.stack.currentIndex() != 0)
                self.kicker.setText("READY")
                self.ring.set(0, "copy", idle=True)
                self.title_lbl.setText("Ready when you are")
                self.sub_lbl.setText("Copy files in File Explorer and press Ctrl+V, or start here."
                                     if self.paste_hook.active else
                                     ("Add files below, or drop them on this window." if self.packaged else
                                      "Add files below, or right-click a folder → Paste with SwiftCopy."))

        self.pause_btn.setText("Resume" if paused else "Pause")
        self.pause_btn.set_icon_name("play" if paused else "pause")
        for b in (self.pause_btn, self.skip_btn, self.cancel_btn):
            b.setVisible(running)
        self.skip_btn.setEnabled(cur is not None)
        if self.tray:
            self.tray_pause.setText(self.pause_btn.text())
            self.tray_pause.setEnabled(running)
            self.tray.setToolTip(f"{APP_NAME}: {frac * 100:.0f}%" if running else APP_NAME)
        self._update_buttons()

        self.nav[1].set_badge(pending + (1 if running and cur is not None and cur.status not in FINAL_STATES else 0))
        self.nav[2].set_badge(snap["errors"], bad=True)
        if integration.IS_WIN:
            name = "hookOn" if self.paste_hook.active else "hookOff"
            if self.hook_lbl.objectName() != name:
                self.hook_lbl.setObjectName(name)
                self.hook_lbl.setText("●  Ctrl+V takeover on" if self.paste_hook.active
                                      else "○  Ctrl+V takeover off")
                self.hook_sub.setText("Pastes in File Explorer use SwiftCopy." if self.paste_hook.active
                                      else "Turn it on in Settings.")
                repolish(self.hook_lbl)
        else:
            self.status_pill.hide()

        self.right_col.setVisible(running or self.graph.isVisibleTo(self.right_col))
        self.setWindowTitle(f"{frac * 100:.0f}% · {APP_NAME}" if running else APP_NAME)
        if self.stack.currentIndex() == 3:
            self._update_hook_status()
        if len(self.engine.errors) != self._error_rows:
            self._fill_errors()

        if self.engine.prompt is not None and not self._showing_prompt:
            self._show_prompt()

        if self._was_running and not running:
            self._finished()
        self._was_running = running

    def _set_times(self, snap: dict) -> None:
        import time as _t
        start, end = snap.get("started_at"), snap.get("ended_at")
        if not start:
            self.times_widget.hide()
            return
        self.times_widget.show()
        self.time_tiles["start"].setText(clock(start))
        if end:
            self.time_tiles["end"].set_caption("Finished")
            self.time_tiles["end"].setText(clock(end))
        else:
            self.time_tiles["end"].set_caption("Ends (estimate)")
            eta = snap.get("eta")
            self.time_tiles["end"].setText(clock(_t.time() + eta) if eta else "–")
        took = (end or _t.time()) - start
        self.time_tiles["elapsed"].set_caption("Took" if end else "Elapsed")
        self.time_tiles["elapsed"].setText(format_eta(took) if took >= 1 else "under a second")

    def _fill_errors(self):
        errs = self.engine.errors
        n = len(errs)
        start = self._error_rows if n >= self._error_rows else 0
        if start == 0:
            self.err_table.setRowCount(0)
        self.err_table.setUpdatesEnabled(False)
        self.err_table.setRowCount(n)
        for r in range(start, n):
            src, msg = errs[r]
            self.err_table.setItem(r, 0, QTableWidgetItem(src))
            self.err_table.setItem(r, 1, QTableWidgetItem(msg))
        self.err_table.setUpdatesEnabled(True)
        self._error_rows = n
        has = n > 0
        self.err_table.setVisible(has)
        self.err_empty.setVisible(not has)
        self.retry_btn.setEnabled(has)
        self.save_err_btn.setEnabled(has)

    def _show_prompt(self):
        p = self.engine.prompt
        if p is None:
            return
        self._showing_prompt = True
        try:
            self.bring_to_front()
            QApplication.alert(self)
            dlg = CollisionDialog(p, self) if p.kind == "collision" else ErrorDialog(p, self)
            theme.dark_title_bar(dlg, theme.current["dark"])
            # Keep the question on top: it used to end up behind other windows (or on
            # another monitor) and the copy looked stuck on "Waiting for you".
            dlg.setWindowFlag(Qt.WindowStaysOnTopHint, True)
            scr = (self.screen() if self.isVisible() else None) or QApplication.primaryScreen()
            dlg.adjustSize()
            if scr is not None:
                g = scr.availableGeometry()
                dlg.move(g.center().x() - dlg.width() // 2, g.center().y() - dlg.height() // 2)
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            dlg.exec()
            if self.engine.prompt is p:
                self.engine.answer_prompt(*dlg.result_tuple())
        finally:
            self._showing_prompt = False

    def _finished(self):
        s = self.engine.last_summary
        if not s:
            return
        msg = f"{s['done']:,} file(s) finished"
        if s["skipped"]:
            msg += f", {s['skipped']} skipped"
        if s["errors"]:
            msg += f", {s['errors']} failed"
        if s["cancelled"]:
            msg += f", {s['cancelled']} cancelled"
        self.statusBar().showMessage(msg, 15000)
        choice = self.set_finish.currentIndex()
        if choice == 0 and self.tray and not self.isActiveWindow() and not self.mini.isVisible():
            self.tray.showMessage(APP_NAME, msg, QSystemTrayIcon.Information, 6000)
        elif choice == 2 and not s["errors"] and not self.engine.items_pending():
            self.close()

    # ------------------------------------------------------------------ close
    def bring_to_front(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _tray_clicked(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            if self.isVisible() and not self.isMinimized():
                self.hide()
            else:
                self.bring_to_front()

    def keeps_running_in_tray(self) -> bool:
        return self.tray is not None and _truthy(self.store.value("keep_in_tray", True))

    def quit_app(self):
        self._quitting = True
        if self.close():
            QApplication.quit()
        else:
            self._quitting = False

    def closeEvent(self, e):
        if not self._quitting and self.keeps_running_in_tray():
            # Closing the window just hides it; copies keep going and Ctrl+V keeps working.
            e.ignore()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self.tray.showMessage(APP_NAME, "SwiftCopy is still running in the tray. "
                                      "Right-click its icon to quit.",
                                      QSystemTrayIcon.Information, 4000)
            return
        if self.engine.is_running:
            r = QMessageBox.question(self, APP_NAME, "Copies are still running. Stop them and quit?")
            if r != QMessageBox.Yes:
                e.ignore()
                return
            self.engine.cancel_all()
            self.engine.wait(5)
        self.paste_hook.uninstall()
        self.mini.hide()
        self.copy_win._running = False
        self.copy_win.hide()
        if self.tray:
            self.tray.hide()
        e.accept()
        QApplication.quit()
