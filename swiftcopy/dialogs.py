"""Collision and error dialogs."""
from __future__ import annotations

import datetime as dt
import os

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QGridLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout,
)

from .engine import Prompt, format_size


def _when(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%m/%d/%Y  %I:%M %p")


class CollisionDialog(QDialog):
    """'A file with this name already exists' - returns (answer, apply_all)."""

    def __init__(self, prompt: Prompt, parent=None):
        super().__init__(parent)
        self.setWindowTitle("File already exists")
        self.setMinimumWidth(640)
        self.answer = "cancel"
        lay = QVBoxLayout(self)
        lay.setSpacing(12)

        title = QLabel(f"<b>{os.path.basename(prompt.target)}</b> already exists in the destination.")
        title.setWordWrap(True)
        lay.addWidget(title)

        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        newer_src = prompt.src_mtime > prompt.dst_mtime + 2
        rows = [
            ("", "<b>Size</b>", "<b>Modified</b>"),
            ("<b>Copying</b>", format_size(prompt.src_size),
             _when(prompt.src_mtime) + ("  (newer)" if newer_src else "")),
            ("<b>Existing</b>", format_size(prompt.dst_size),
             _when(prompt.dst_mtime) + ("" if newer_src else "  (newer)")),
        ]
        for r, row in enumerate(rows):
            for c, text in enumerate(row):
                grid.addWidget(QLabel(text), r, c)
        lay.addLayout(grid)

        path = QLabel(prompt.target)
        path.setObjectName("muted")
        path.setWordWrap(True)
        path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(path)

        self.all_box = QCheckBox("Do this for all conflicts in this transfer")
        lay.addWidget(self.all_box)

        buttons = QHBoxLayout()
        for label, answer, primary in [
            ("Overwrite", "overwrite", True),
            ("Overwrite if newer", "newer", False),
            ("Keep both", "rename", False),
            ("Skip", "skip", False),
            ("Cancel all", "cancel", False),
        ]:
            b = QPushButton(label)
            if primary:
                b.setObjectName("primary")
                b.setDefault(True)
            b.clicked.connect(lambda _=False, a=answer: self._done(a))
            buttons.addWidget(b)
        lay.addLayout(buttons)

    def _done(self, answer: str) -> None:
        self.answer = answer
        self.accept()

    def result_tuple(self):
        return self.answer, self.all_box.isChecked()


class ErrorDialog(QDialog):
    def __init__(self, prompt: Prompt, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Couldn't copy a file")
        self.setMinimumWidth(500)
        self.answer = "cancel"
        lay = QVBoxLayout(self)
        lay.setSpacing(12)

        head = QLabel(f"<b>{os.path.basename(prompt.item.src)}</b> couldn't be copied.")
        head.setWordWrap(True)
        lay.addWidget(head)
        msg = QLabel(prompt.message)
        msg.setObjectName("error")
        msg.setWordWrap(True)
        lay.addWidget(msg)
        path = QLabel(f"From: {prompt.item.src}\nTo: {os.path.dirname(prompt.item.dst)}")
        path.setObjectName("muted")
        path.setWordWrap(True)
        path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(path)

        self.all_box = QCheckBox("Skip every file that fails in this transfer")
        lay.addWidget(self.all_box)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        for label, answer, primary in [("Retry", "retry", True), ("Skip", "skip", False),
                                       ("Cancel all", "cancel", False)]:
            b = QPushButton(label)
            if primary:
                b.setObjectName("primary")
                b.setDefault(True)
            b.clicked.connect(lambda _=False, a=answer: self._done(a))
            buttons.addWidget(b)
        lay.addLayout(buttons)

    def _done(self, answer: str) -> None:
        self.answer = answer
        self.accept()

    def result_tuple(self):
        if self.all_box.isChecked() and self.answer == "retry":
            return "retry", False
        return self.answer, self.all_box.isChecked()


class ViewChoiceDialog(QDialog):
    """Shown when the copy window is minimized (the copy keeps going): where to watch it?

    - corner: the small progress card in the bottom-right corner of the screen
    - tray:   nothing on screen - just the tray icon (and a note when it's done)
    - full:   the full SwiftCopy window
    Picks the corner card by itself if nobody answers in a few seconds."""

    chosen = Signal(str, bool)   # (choice, remember)
    CHOICES = [("corner", "corner", "Corner window", "Small progress card, bottom-right"),
               ("tray", "tray", "Tray icon", "Hidden - a note when it's done"),
               ("full", "window", "Full window", "Times and speed of every file")]

    def __init__(self, files: int, into: str, moving: bool, parent=None, timeout_s: int = 12):
        super().__init__(parent)
        from .widgets import make_icon
        from . import theme
        self.setWindowTitle("SwiftCopy")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.setMinimumWidth(600)
        self._left = timeout_s
        self._done = False
        lay = QVBoxLayout(self)
        lay.setSpacing(12)
        lay.setContentsMargins(20, 18, 20, 16)
        verb = "Moving" if moving else "Copying"
        head = QLabel(f"{verb} {files:,} item{'s' if files != 1 else ''} into <b>{into}</b>")
        head.setObjectName("h2")
        head.setWordWrap(True)
        lay.addWidget(head)
        sub = QLabel("It keeps going in the background. Where do you want to keep an eye on it?")
        sub.setObjectName("muted")
        lay.addWidget(sub)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.buttons = {}
        t = theme.current
        for key, icon, title, note in self.CHOICES:
            b = QPushButton()
            b.setObjectName("choiceCard")
            b.setCursor(Qt.PointingHandCursor)
            b.setMinimumSize(176, 124)
            inner = QVBoxLayout(b)
            inner.setContentsMargins(14, 12, 14, 12)
            inner.setSpacing(4)
            pic = QLabel()
            pic.setPixmap(make_icon(icon, t["copy"], 32).pixmap(32, 32))
            name = QLabel(title)
            name.setObjectName("choiceTitle")
            info = QLabel(note)
            info.setObjectName("muted")
            info.setWordWrap(True)
            for w in (pic, name, info):
                w.setAttribute(Qt.WA_TransparentForMouseEvents)
                w.setStyleSheet("background: transparent;")
                inner.addWidget(w)
            inner.addStretch(1)
            b.clicked.connect(lambda _=False, k=key: self._pick(k))
            self.buttons[key] = b
            row.addWidget(b, 1)
        lay.addLayout(row)

        bottom = QHBoxLayout()
        self.remember = QCheckBox("Remember my choice")
        self.remember.setToolTip("You can change it later in Settings → When a copy starts, show")
        bottom.addWidget(self.remember)
        bottom.addStretch(1)
        self.count_lbl = QLabel("")
        self.count_lbl.setObjectName("muted")
        bottom.addWidget(self.count_lbl)
        lay.addLayout(bottom)

        self.buttons["corner"].setDefault(True)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(1000)
        self._tick(first=True)

    def _tick(self, first: bool = False) -> None:
        if not first:
            self._left -= 1
        if self._left <= 0:
            self._pick("corner", auto=True)
            return
        self.count_lbl.setText(f"Corner window in {self._left} s")

    def _pick(self, key: str, auto: bool = False) -> None:
        if self._done:
            return
        self._done = True
        self._timer.stop()
        self.chosen.emit(key, False if auto else self.remember.isChecked())
        self.accept()

    def reject(self) -> None:  # closed with X / Esc: same as letting it time out
        self._pick("corner", auto=True)

