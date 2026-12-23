"""Custom-painted pieces of the SwiftCopy look: line icons, the progress ring, the live
speed graph and the compact "mini" progress window used for Explorer Ctrl+V pastes.

Everything is drawn with QPainter from the current theme's colours, so all seven themes
get them for free and no image files are needed.
"""
from __future__ import annotations

import collections
import math
import os

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QFont, QGuiApplication, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap,
)
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QProgressBar, QPushButton, QSizePolicy, QVBoxLayout,
    QWidget,
)

from . import theme
from .engine import format_eta, format_size


# ------------------------------------------------------------------------------- icons
def draw_icon(p: QPainter, name: str, r: QRectF, color: QColor, width: float = 1.8) -> None:
    """Simple 24x24-grid line icons, scaled into r."""
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    s = min(r.width(), r.height()) / 24.0
    p.translate(r.center().x() - 12 * s, r.center().y() - 12 * s)
    p.scale(s, s)
    pen = QPen(color, width / max(s, 0.01), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    P = QPointF

    if name == "transfer":  # two stacked sheets with an arrow
        p.drawRoundedRect(QRectF(4, 3, 11, 14), 2, 2)
        p.drawPolyline([P(9, 21), P(18, 21), P(20, 19), P(20, 8)])
        p.drawLine(P(8, 10), P(13.5, 10))
        p.drawPolyline([P(11, 7.5), P(13.5, 10), P(11, 12.5)])
    elif name == "queue":
        for y in (6, 12, 18):
            p.drawLine(P(9, y), P(20, y))
            p.setBrush(color)
            p.drawEllipse(P(4.5, y), 1.2, 1.2)
            p.setBrush(Qt.NoBrush)
    elif name == "problems":
        path = QPainterPath(P(12, 3.5))
        path.lineTo(21, 19.5)
        path.lineTo(3, 19.5)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(P(12, 9.5), P(12, 14))
        p.setBrush(color)
        p.drawEllipse(P(12, 16.8), 0.9, 0.9)
    elif name == "settings":
        p.drawEllipse(P(12, 12), 3.2, 3.2)
        for i in range(8):
            a = i * math.pi / 4
            p.drawLine(P(12 + 6.2 * math.cos(a), 12 + 6.2 * math.sin(a)),
                       P(12 + 8.6 * math.cos(a), 12 + 8.6 * math.sin(a)))
        p.drawEllipse(P(12, 12), 6.2, 6.2)
    elif name == "pause":
        p.drawLine(P(9, 6), P(9, 18))
        p.drawLine(P(15, 6), P(15, 18))
    elif name == "play":
        path = QPainterPath(P(8, 5.5))
        path.lineTo(18.5, 12)
        path.lineTo(8, 18.5)
        path.closeSubpath()
        p.drawPath(path)
    elif name == "skip":
        path = QPainterPath(P(6, 6))
        path.lineTo(14, 12)
        path.lineTo(6, 18)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(P(18, 6), P(18, 18))
    elif name == "stop":
        p.drawRoundedRect(QRectF(6.5, 6.5, 11, 11), 2, 2)
    elif name == "file":
        path = QPainterPath(P(6, 3))
        path.lineTo(14, 3)
        path.lineTo(19, 8)
        path.lineTo(19, 21)
        path.lineTo(6, 21)
        path.closeSubpath()
        p.drawPath(path)
        p.drawPolyline([P(14, 3), P(14, 8), P(19, 8)])
    elif name == "folder":
        path = QPainterPath(P(3, 7))
        path.lineTo(3, 19)
        path.lineTo(21, 19)
        path.lineTo(21, 8.5)
        path.lineTo(11.5, 8.5)
        path.lineTo(9.5, 5.5)
        path.lineTo(3, 5.5)
        path.closeSubpath()
        p.drawPath(path)
    elif name == "paste":
        p.drawRoundedRect(QRectF(5, 4.5, 14, 16.5), 2, 2)
        p.drawRoundedRect(QRectF(9, 2.5, 6, 4), 1, 1)
        p.drawLine(P(9, 12), P(15, 12))
        p.drawLine(P(9, 16), P(13, 16))
    elif name == "arrow":
        p.drawLine(P(4, 12), P(19, 12))
        p.drawPolyline([P(14, 7), P(19, 12), P(14, 17)])
    elif name == "check":
        p.drawPolyline([P(5, 12.5), P(10, 17.5), P(19.5, 7)])
    elif name == "open":
        p.drawPolyline([P(14, 4), P(20, 4), P(20, 10)])
        p.drawLine(P(20, 4), P(11, 13))
        p.drawPolyline([P(18, 14), P(18, 20), P(4, 20), P(4, 6), P(10, 6)])
    elif name == "close":
        p.drawLine(P(7, 7), P(17, 17))
        p.drawLine(P(17, 7), P(7, 17))
    elif name == "corner":  # a screen with a small card in the bottom-right corner
        p.drawRoundedRect(QRectF(2.5, 4, 19, 14), 2, 2)
        p.drawLine(P(9, 21), P(15, 21))
        p.setBrush(color)
        p.drawRoundedRect(QRectF(12.5, 11.5, 7, 4.5), 1, 1)
        p.setBrush(Qt.NoBrush)
    elif name == "tray":  # the taskbar with an icon in the notification area
        p.drawRoundedRect(QRectF(2.5, 14, 19, 6), 1.5, 1.5)
        p.setBrush(color)
        p.drawEllipse(P(17.5, 17), 1.3, 1.3)
        p.setBrush(Qt.NoBrush)
        p.drawLine(P(17.5, 4), P(17.5, 10.5))
        p.drawPolyline([P(14.5, 7.5), P(17.5, 10.5), P(20.5, 7.5)])
    elif name == "window":  # a full app window
        p.drawRoundedRect(QRectF(2.5, 3.5, 19, 17), 2, 2)
        p.drawLine(P(2.5, 8), P(21.5, 8))
        p.drawLine(P(8, 8), P(8, 20.5))
    elif name == "bolt":
        path = QPainterPath(P(13, 2.5))
        path.lineTo(5.5, 13.5)
        path.lineTo(11.5, 13.5)
        path.lineTo(10.5, 21.5)
        path.lineTo(18.5, 10)
        path.lineTo(12.5, 10)
        path.closeSubpath()
        p.drawPath(path)
    p.restore()


def make_icon(name: str, color, size: int = 18) -> QIcon:
    dpr = 2
    pm = QPixmap(size * dpr, size * dpr)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    draw_icon(p, name, QRectF(0, 0, size * dpr, size * dpr), QColor(color), 1.8 * dpr)
    p.end()
    pm.setDevicePixelRatio(dpr)
    return QIcon(pm)


def accent(mode: str) -> QColor:
    t = theme.current
    return QColor(t["ok"] if mode == "done" else t["move"] if mode == "move" else
                  t["bad"] if mode == "bad" else t["copy"])


# ------------------------------------------------------------------------- progress ring
class ProgressRing(QWidget):
    """Big circular progress with the percentage in the middle."""

    def __init__(self, size: int = 112):
        super().__init__()
        self.setFixedSize(size, size)
        self.value = 0.0
        self.mode = "copy"
        self.caption = ""
        self.idle = True
        self._spin = 0.0
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._step)

    def set(self, value: float, mode: str, caption: str = "", idle: bool = False, busy: bool = False):
        self.value, self.mode, self.caption, self.idle = max(0.0, min(1.0, value)), mode, caption, idle
        if busy and not self._timer.isActive():
            self._timer.start(40)
        elif not busy and self._timer.isActive():
            self._timer.stop()
        self.update()

    def _step(self):
        self._spin = (self._spin + 4.5) % 360
        if self.isVisible():
            self.update()

    def paintEvent(self, e):
        t = theme.current
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w = min(self.width(), self.height())
        thick = max(8.0, w * 0.085)
        r = QRectF(thick / 2 + 2, thick / 2 + 2, w - thick - 4, w - thick - 4)
        col = accent(self.mode)
        track = QColor(t["line"])
        segmented = t["segmented"]
        cap = Qt.FlatCap if segmented or t["radius"] <= 2 else Qt.RoundCap

        if segmented:  # XP / Matrix: a ring of blocks, like the old chunked progress bars
            n = 36
            done = int(round(self.value * n))
            for i in range(n):
                p.setPen(QPen(col if i < done else track, thick, Qt.SolidLine, Qt.FlatCap))
                p.drawArc(r, int((90 - i * 10 - 1) * 16), int(-7 * 16))
        else:
            p.setPen(QPen(track, thick, Qt.SolidLine, cap))
            p.drawEllipse(r)
            if self.value > 0:
                g = QColor(col)
                pen = QPen(g, thick, Qt.SolidLine, cap)
                p.setPen(pen)
                p.drawArc(r, 90 * 16, int(-self.value * 360 * 16))
            if self._timer.isActive():  # a soft comet running round while busy
                glow = QColor(255, 255, 255, 90 if t["dark"] else 150)
                p.setPen(QPen(glow, thick * 0.35, Qt.SolidLine, Qt.RoundCap))
                p.drawArc(r, int((90 - self._spin) * 16), int(-28 * 16))
            if t["decor"] == "gloss":
                hl = QColor(255, 255, 255, 60)
                p.setPen(QPen(hl, thick * 0.3, Qt.SolidLine, Qt.RoundCap))
                p.drawArc(r.adjusted(thick * 0.25, thick * 0.25, -thick * 0.25, -thick * 0.25),
                          40 * 16, 100 * 16)

        # text
        p.setPen(QColor(t["text"]))
        f = QFont(theme.current["display"])
        if self.idle and self.mode != "done":
            draw_icon(p, "bolt", QRectF(w / 2 - w * 0.17, w / 2 - w * 0.17, w * 0.34, w * 0.34), col, 1.8)
        elif self.mode == "done" and self.value >= 1:
            draw_icon(p, "check", QRectF(w / 2 - w * 0.2, w / 2 - w * 0.2 - 4, w * 0.4, w * 0.4), col, 2.4)
            f.setPixelSize(max(10, int(w * 0.1)))
            p.setFont(f)
            p.setPen(QColor(t["muted"]))
            p.drawText(QRectF(0, w * 0.62, w, w * 0.14), Qt.AlignCenter, self.caption or "Done")
        else:
            f.setPixelSize(int(w * 0.25))
            f.setBold(True)
            p.setFont(f)
            p.drawText(QRectF(0, w * 0.26, w, w * 0.32), Qt.AlignCenter, f"{self.value * 100:.0f}%")
            f.setBold(False)
            f.setPixelSize(max(9, int(w * 0.095)))
            p.setFont(f)
            p.setPen(QColor(t["muted"]))
            p.drawText(QRectF(0, w * 0.58, w, w * 0.14), Qt.AlignCenter, self.caption)
        p.end()


# ---------------------------------------------------------------------------- speed graph
class SpeedGraph(QWidget):
    """Area chart of the copy speed over the last minute."""

    SAMPLES = 240  # at 4 per second = one minute

    def __init__(self):
        super().__init__()
        self.setMinimumSize(200, 84)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.data: collections.deque = collections.deque(maxlen=self.SAMPLES)
        self.mode = "copy"
        self.paused = False

    def clear(self):
        self.data.clear()
        self.update()

    def add(self, speed: float, mode: str, paused: bool):
        self.data.append(max(0.0, speed))
        self.mode, self.paused = mode, paused
        if self.isVisible():
            self.update()

    def paintEvent(self, e):
        t = theme.current
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        rad = min(t["radius"] * 1.5, 10)
        bg = QColor(t["text"])
        bg.setAlpha(10 if t["dark"] else 8)
        p.setPen(QPen(QColor(t["line"]), 1))
        p.setBrush(bg)
        p.drawRoundedRect(r, rad, rad)
        plot = r.adjusted(10, 30, -10, -8)

        # faint grid
        grid = QColor(t["line"])
        grid.setAlpha(120)
        p.setPen(QPen(grid, 1, Qt.DotLine))
        for i in (1, 2, 3):
            y = plot.top() + plot.height() * i / 4
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))

        data = list(self.data)
        col = accent(self.mode)
        peak = max(data) if data else 0.0
        top = peak * 1.15 if peak > 0 else 1.0
        if len(data) >= 2:
            step = plot.width() / (self.SAMPLES - 1)
            x0 = plot.right() - (len(data) - 1) * step
            pts = [QPointF(x0 + i * step, plot.bottom() - plot.height() * (v / top)) for i, v in enumerate(data)]
            line = QPainterPath(pts[0])
            for a, b in zip(pts, pts[1:]):  # gentle smoothing
                mid = QPointF((a.x() + b.x()) / 2, (a.y() + b.y()) / 2)
                line.quadTo(a, mid)
            line.lineTo(pts[-1])
            area = QPainterPath(line)
            area.lineTo(pts[-1].x(), plot.bottom())
            area.lineTo(pts[0].x(), plot.bottom())
            area.closeSubpath()
            g = QLinearGradient(0, plot.top(), 0, plot.bottom())
            c1, c2 = QColor(col), QColor(col)
            c1.setAlpha(120 if t["dark"] else 90)
            c2.setAlpha(0)
            g.setColorAt(0, c1)
            g.setColorAt(1, c2)
            p.setPen(Qt.NoPen)
            p.setBrush(g)
            p.drawPath(area)
            p.setPen(QPen(col, 2 if not t["segmented"] else 1.6))
            p.setBrush(Qt.NoBrush)
            p.drawPath(line)
            p.setBrush(col)
            p.setPen(Qt.NoPen)
            p.drawEllipse(pts[-1], 3.2, 3.2)

        # labels
        f = QFont(t["font"])
        f.setPixelSize(11)
        p.setFont(f)
        p.setPen(QColor(t["muted"]))
        p.drawText(QRectF(r.left() + 12, r.top() + 6, 200, 18), Qt.AlignLeft | Qt.AlignVCenter,
                   "PAUSED" if self.paused else "SPEED · LAST MINUTE")
        if peak > 0:
            p.drawText(QRectF(r.right() - 160, r.top() + 6, 148, 18), Qt.AlignRight | Qt.AlignVCenter,
                       f"peak {format_size(peak)}/s")
        p.end()


# ------------------------------------------------------------------------- icon buttons
class IconButton(QPushButton):
    """Push button with a line icon that follows the theme colours."""

    def __init__(self, icon: str, text: str = "", name: str | None = None, tone: str = "btn_text"):
        super().__init__(text)
        self.icon_name = icon
        self.tone = tone
        if name:
            self.setObjectName(name)
        self.setCursor(Qt.PointingHandCursor)
        self.setIconSize(QSize(16, 16))
        self.refresh_icon()

    def set_icon_name(self, icon: str):
        if icon != self.icon_name:
            self.icon_name = icon
            self.refresh_icon()

    def refresh_icon(self):
        t = theme.current
        self.setIcon(make_icon(self.icon_name, t.get(self.tone, t["btn_text"])))


class Tile(QFrame):
    """A small stat: caption above, value below."""

    def __init__(self, caption: str):
        super().__init__()
        self.setObjectName("tile")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 9)
        lay.setSpacing(1)
        cap = QLabel(caption.upper())
        cap.setObjectName("tileCap")
        self.cap = cap
        self.value = QLabel("–")
        self.value.setObjectName("tileValue")
        lay.addWidget(cap)
        lay.addWidget(self.value)

    def setText(self, text: str):  # noqa: N802
        if self.value.text() != text:
            self.value.setText(text)

    def set_caption(self, caption: str) -> None:
        if self.cap.text() != caption.upper():
            self.cap.setText(caption.upper())


# ---------------------------------------------------------------------------- mini window
class MiniWindow(QFrame):
    """Compact always-on-top progress card for Ctrl+V pastes from File Explorer, so the
    big window doesn't jump in front of what you're doing (like Windows' own copy dialog,
    but SwiftCopy's)."""

    open_main = Signal()
    pause_clicked = Signal()
    cancel_clicked = Signal()

    def __init__(self, icon: QIcon):
        super().__init__(None, Qt.Tool | Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint)
        self.setObjectName("mini")
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFixedSize(380, 156)
        self._drag = None
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)
        self._placed = False

        card = QFrame(self)
        card.setObjectName("miniCard")
        card.setGeometry(6, 6, self.width() - 12, self.height() - 12)
        outer = QHBoxLayout(card)
        outer.setContentsMargins(14, 12, 12, 12)
        outer.setSpacing(14)
        self.ring = ProgressRing(86)
        outer.addWidget(self.ring, 0, Qt.AlignVCenter)

        col = QVBoxLayout()
        col.setSpacing(3)
        top = QHBoxLayout()
        top.setSpacing(4)
        self.title = QLabel("Copying")
        self.title.setObjectName("miniTitle")
        top.addWidget(self.title, 1)
        self.open_btn = IconButton("open", name="miniTool", tone="muted")
        self.open_btn.setToolTip("Open SwiftCopy")
        self.open_btn.clicked.connect(self.open_main.emit)
        self.close_btn = IconButton("close", name="miniTool", tone="muted")
        self.close_btn.setToolTip("Hide (the copy keeps going)")
        self.close_btn.clicked.connect(self.hide)
        top.addWidget(self.open_btn)
        top.addWidget(self.close_btn)
        col.addLayout(top)
        self.file = QLabel("")
        self.file.setObjectName("miniFile")
        self.file.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        col.addWidget(self.file)
        self.route = QLabel("")
        self.route.setObjectName("miniRoute")
        self.route.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        col.addWidget(self.route)
        self.bar = QProgressBar()
        self.bar.setObjectName("fileBar")
        self.bar.setRange(0, 1000)
        col.addWidget(self.bar)
        bottom = QHBoxLayout()
        bottom.setSpacing(6)
        self.stats = QLabel("")
        self.stats.setObjectName("miniStats")
        bottom.addWidget(self.stats, 1)
        self.pause_btn = IconButton("pause", name="miniTool")
        self.pause_btn.setToolTip("Pause")
        self.pause_btn.clicked.connect(self.pause_clicked.emit)
        self.cancel_btn = IconButton("stop", name="miniTool", tone="bad")
        self.cancel_btn.setToolTip("Cancel")
        self.cancel_btn.clicked.connect(self.cancel_clicked.emit)
        bottom.addWidget(self.pause_btn)
        bottom.addWidget(self.cancel_btn)
        col.addLayout(bottom)
        outer.addLayout(col, 1)

    def theme_changed(self):
        for b in (self.open_btn, self.close_btn, self.pause_btn, self.cancel_btn):
            b.refresh_icon()
        self.ring.update()

    def show_for_paste(self):
        self._hide_timer.stop()
        if not self._placed:
            scr = QGuiApplication.primaryScreen()
            if scr is not None:
                g = scr.availableGeometry()
                self.move(g.right() - self.width() - 16, g.bottom() - self.height() - 16)
            self._placed = True
        self.show()
        self.raise_()

    def finish_later(self, ms: int = 5000):
        if self.isVisible() and not self._hide_timer.isActive():
            self._hide_timer.start(ms)

    def update_from(self, snap: dict, running: bool, paused: bool, summary: dict) -> None:
        if not self.isVisible():
            return
        total, done = snap["total_bytes"], snap["done_bytes"]
        frac = done / total if total else 0.0
        cur = snap["current"]
        moving = cur is not None and cur.move
        fm = self.file.fontMetrics()
        if running:
            self._hide_timer.stop()
            verb = "Moving" if moving else "Copying"
            state = snap["state"]
            self.title.setText(f"{verb} {snap['files_total']:,} files" if state in ("Copying",)
                               else state)
            if state == "Waiting for network":
                self.title.setToolTip(f"{snap.get('waiting_for', '')} isn't answering - "
                                      "SwiftCopy carries on as soon as it's back")
            self.ring.set(frac, "move" if moving else "copy", format_eta(snap["eta"]),
                          busy=not paused)
            if cur is not None:
                name = os.path.basename(cur.src)
                self.file.setText(fm.elidedText(name, Qt.ElideMiddle, max(self.file.width(), 60)))
                dest = os.path.dirname(cur.dst)
                self.route.setText(self.route.fontMetrics().elidedText(
                    f"→ {dest}", Qt.ElideMiddle, max(self.route.width(), 60)))
                self.bar.setValue(int((cur.done / cur.size if cur.size else 1.0) * 1000))
            spd = f"{format_size(snap['speed'])}/s" if snap["speed"] else "–"
            self.stats.setText(f"{format_size(done)} of {format_size(total)}  ·  {spd}")
            self.pause_btn.set_icon_name("play" if paused else "pause")
            self.pause_btn.setToolTip("Resume" if paused else "Pause")
            self.pause_btn.show()
            self.cancel_btn.show()
        else:
            errors = snap["errors"]
            if summary.get("cancelled"):
                self.title.setText("Stopped")
                self.ring.set(frac, "copy", "stopped")
            elif errors:
                self.title.setText(f"Done · {errors} problem(s)")
                self.ring.set(frac, "bad", "problems")
            else:
                self.title.setText("All done")
                self.ring.set(1.0, "done", f"{summary.get('done', 0):,} files")
            self.file.setText("")
            self.route.setText("Click the open button to see details." if errors else "")
            self.bar.setValue(1000)
            self.stats.setText(format_size(total))
            self.pause_btn.hide()
            self.cancel_btn.hide()
            self.finish_later(9000 if errors else 4500)

    # drag the card around by any empty spot
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._drag is not None and e.buttons() & Qt.LeftButton:
            self.move(e.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, e):
        self._drag = None

    def mouseDoubleClickEvent(self, e):
        self.open_main.emit()


def _clock(ts) -> str:
    import time as _t
    if not ts:
        return "–"
    lt = _t.localtime(ts)
    return f"{(lt.tm_hour % 12) or 12}:{lt.tm_min:02d}:{lt.tm_sec:02d} {'AM' if lt.tm_hour < 12 else 'PM'}"


class CopyWindow(QWidget):
    """The copy window a paste opens (like SuperCopier's): where from and to, the file
    being copied, file and total progress, speed graph and every detail - with Pause,
    Skip and Cancel. Minimizing or closing it doesn't stop the copy: SwiftCopy asks
    where to keep watching (corner card, tray icon or the full window)."""

    minimized = Signal()        # the user wants it out of the way
    open_main = Signal()        # "More details" - the full SwiftCopy window
    pause_clicked = Signal()
    skip_clicked = Signal()
    cancel_clicked = Signal()
    problems_clicked = Signal()

    def __init__(self, icon: QIcon):
        super().__init__(None, Qt.Window)
        self.setObjectName("copyWin")
        self.setWindowIcon(icon)
        self.setWindowTitle("SwiftCopy")
        self.setMinimumSize(640, 430)
        self.resize(680, 450)
        self._done_timer = QTimer(self)
        self._done_timer.setSingleShot(True)
        self._done_timer.timeout.connect(self.hide)
        self._dest = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(14)
        self.ring = ProgressRing(92)
        top.addWidget(self.ring, 0, Qt.AlignTop)
        head = QVBoxLayout()
        head.setSpacing(2)
        self.kicker = QLabel("COPY")
        self.kicker.setObjectName("kicker")
        self.title = QLabel("Copying")
        self.title.setObjectName("h2")
        self.from_lbl = QLabel("")
        self.to_lbl = QLabel("")
        for w in (self.from_lbl, self.to_lbl):
            w.setObjectName("muted")
            w.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        head.addWidget(self.kicker)
        head.addWidget(self.title)
        head.addWidget(self.from_lbl)
        head.addWidget(self.to_lbl)
        head.addStretch(1)
        top.addLayout(head, 1)
        self.graph = SpeedGraph()
        self.graph.setMinimumSize(270, 90)
        self.graph.setMaximumWidth(300)
        top.addWidget(self.graph)
        lay.addLayout(top)

        self.file = QLabel("")
        self.file.setObjectName("fileName")
        self.file.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        lay.addWidget(self.file)
        row = QHBoxLayout()
        self.file_bar = QProgressBar()
        self.file_bar.setObjectName("fileBar")
        self.file_bar.setRange(0, 1000)
        self.file_bar.setTextVisible(False)
        self.file_amount = QLabel("")
        self.file_amount.setObjectName("muted")
        self.file_amount.setMinimumWidth(170)
        self.file_amount.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(self.file_bar, 1)
        row.addWidget(self.file_amount)
        lay.addLayout(row)
        row = QHBoxLayout()
        total_cap = QLabel("All files")
        total_cap.setObjectName("muted")
        self.total_bar = QProgressBar()
        self.total_bar.setObjectName("totalBar")
        self.total_bar.setRange(0, 1000)
        self.total_bar.setTextVisible(False)
        self.total_amount = QLabel("")
        self.total_amount.setObjectName("muted")
        self.total_amount.setMinimumWidth(170)
        self.total_amount.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(total_cap)
        row.addWidget(self.total_bar, 1)
        row.addWidget(self.total_amount)
        lay.addLayout(row)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        self.tiles = {}
        for i, (key, cap) in enumerate((("speed", "Speed"), ("left", "Time left"),
                                        ("elapsed", "Elapsed"), ("files", "Files"),
                                        ("start", "Started"), ("end", "Ends (estimate)"),
                                        ("size", "Copied"), ("problems", "Problems"))):
            t = Tile(cap)
            self.tiles[key] = t
            grid.addWidget(t, i // 4, i % 4)
        lay.addLayout(grid)
        lay.addStretch(1)

        buttons = QHBoxLayout()
        self.more_btn = QPushButton("More details")
        self.more_btn.setToolTip("Open the full SwiftCopy window: the queue, every file's speed")
        self.more_btn.clicked.connect(self.open_main.emit)
        self.min_btn = QPushButton("Minimize")
        self.min_btn.setToolTip("Keep copying out of the way")
        self.min_btn.clicked.connect(self._minimize)
        buttons.addWidget(self.more_btn)
        buttons.addWidget(self.min_btn)
        buttons.addStretch(1)
        self.pause_btn = QPushButton("Pause")
        self.pause_btn.clicked.connect(self.pause_clicked.emit)
        self.skip_btn = QPushButton("Skip file")
        self.skip_btn.clicked.connect(self.skip_clicked.emit)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setObjectName("danger")
        self.cancel_btn.clicked.connect(self.cancel_clicked.emit)
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.hide)
        self.problems_btn = QPushButton("Show problems")
        self.problems_btn.clicked.connect(self.problems_clicked.emit)
        for b in (self.pause_btn, self.skip_btn, self.cancel_btn, self.problems_btn, self.close_btn):
            buttons.addWidget(b)
        lay.addLayout(buttons)
        self._running = False

    # ------------------------------------------------------------ show / minimize
    def show_for_copy(self) -> None:
        self._done_timer.stop()
        if not self.isVisible():
            self.graph.clear()
            scr = QGuiApplication.primaryScreen()
            if scr is not None:
                g = scr.availableGeometry()
                self.move(g.center().x() - self.width() // 2, g.center().y() - self.height() // 2)
        self.setWindowState(Qt.WindowNoState)
        self.show()
        self.raise_()
        self.activateWindow()

    def _minimize(self) -> None:
        self.hide()
        self.minimized.emit()

    def changeEvent(self, e):
        from PySide6.QtCore import QEvent
        if e.type() == QEvent.WindowStateChange and self.windowState() & Qt.WindowMinimized:
            # Not a taskbar button: hand the copy to the corner card / tray / full window.
            QTimer.singleShot(0, lambda: (self.setWindowState(Qt.WindowNoState), self._minimize()))
        super().changeEvent(e)

    def closeEvent(self, e):
        if self._running:
            e.ignore()
            self._minimize()  # closing never stops a copy - Cancel does
        else:
            super().closeEvent(e)

    def theme_changed(self):
        self.ring.update()
        self.graph.update()

    # ------------------------------------------------------------------- update
    def update_from(self, snap: dict, running: bool, paused: bool, summary: dict) -> None:
        import time as _t
        if not self.isVisible():
            return
        self._running = running
        total, done = snap["total_bytes"], snap["done_bytes"]
        frac = done / total if total else 0.0
        cur = snap["current"]
        moving = cur is not None and cur.move
        mode = "move" if moving else "copy"
        verb = "Moving" if moving else "Copying"
        t = self.tiles
        start, end = snap.get("started_at"), snap.get("ended_at")
        if running:
            self._done_timer.stop()
            state = snap["state"]
            self.kicker.setText(mode.upper())
            self.title.setText(f"{verb} {snap['files_total']:,} files" if state == "Copying" else state)
            self.setWindowTitle(f"{frac * 100:.0f}% · {verb} · SwiftCopy")
            self.ring.set(frac, mode, format_eta(snap["eta"]), busy=not paused)
            self.graph.add(snap["speed"], mode, paused)
            self.graph.show()
            if cur is not None:
                src_dir, dst_dir = os.path.dirname(cur.src), os.path.dirname(cur.dst)
                self._dest = dst_dir
                fm = self.from_lbl.fontMetrics()
                w = max(self.from_lbl.width(), 120)
                self.from_lbl.setText(fm.elidedText(f"From:  {src_dir}", Qt.ElideMiddle, w))
                self.to_lbl.setText(fm.elidedText(f"To:      {dst_dir}", Qt.ElideMiddle, w))
                self.file.setText(self.file.fontMetrics().elidedText(
                    os.path.basename(cur.src), Qt.ElideMiddle, max(self.file.width(), 120)))
                self.file_bar.setValue(int((cur.done / cur.size if cur.size else 1.0) * 1000))
                state_txt = " · checking" if cur.status.name == "VERIFYING" else ""
                self.file_amount.setText(f"{format_size(cur.done)} of {format_size(cur.size)}{state_txt}")
            self.total_bar.setValue(int(frac * 1000))
            self.total_amount.setText(f"{frac * 100:.0f}%  ·  {format_size(done)} of {format_size(total)}")
            t["speed"].setText(f"{format_size(snap['speed'])}/s" if snap["speed"] else "–")
            t["left"].setText(format_eta(snap["eta"]))
            t["end"].set_caption("Ends (estimate)")
            t["end"].setText(_clock(_t.time() + snap["eta"]) if snap["eta"] else "–")
            t["elapsed"].set_caption("Elapsed")
            self.pause_btn.setText("Resume" if paused else "Pause")
            for b in (self.pause_btn, self.skip_btn, self.cancel_btn, self.min_btn):
                b.show()
            self.close_btn.hide()
            self.problems_btn.hide()
        else:
            errors = snap["errors"]
            if summary.get("cancelled"):
                self.title.setText("Stopped")
                self.ring.set(frac, "copy", "stopped")
            elif errors:
                self.title.setText(f"Finished with {errors} problem(s)")
                self.ring.set(frac, "bad", "problems")
            else:
                self.title.setText("All done")
                self.ring.set(1.0, "done", f"{summary.get('done', 0):,} files")
            self.kicker.setText("FINISHED")
            self.setWindowTitle("Done · SwiftCopy")
            self.file.setText("")
            self.file_bar.setValue(1000)
            self.file_amount.setText("")
            self.total_bar.setValue(1000 if not summary.get("cancelled") else int(frac * 1000))
            self.total_amount.setText(format_size(done))
            took_s = (end - start) if start and end else 0
            t["speed"].setText(f"{format_size(done / took_s)}/s avg" if took_s >= 0.5 and done
                               else ("instant" if done else "–"))
            self.graph.setVisible(len(self.graph.data) > 1)
            t["left"].setText("–")
            t["end"].set_caption("Finished")
            t["end"].setText(_clock(end))
            t["elapsed"].set_caption("Took")
            for b in (self.pause_btn, self.skip_btn, self.cancel_btn, self.min_btn):
                b.hide()
            self.close_btn.show()
            self.problems_btn.setVisible(bool(errors))
            if not errors and not self._done_timer.isActive():
                self._done_timer.start(6000)  # like SuperCopier: it goes away by itself
        t["files"].setText(f"{snap['files_done']:,} / {snap['files_total']:,}")
        t["size"].setText(f"{format_size(done)} / {format_size(total)}")
        t["problems"].setText(f"{snap['errors']}" if snap["errors"] else "None")
        t["start"].setText(_clock(start))
        took = ((end or _t.time()) - start) if start else 0
        t["elapsed"].setText(format_eta(took) if took >= 1 else ("under a second" if start else "–"))

