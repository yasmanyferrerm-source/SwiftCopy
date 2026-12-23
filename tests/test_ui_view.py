"""The copy-start chooser, times and per-file speed in the window, and the themes."""
import os
import sys
import tempfile
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtGui import QIcon  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from swiftcopy import APP_NAME, theme  # noqa: E402
from swiftcopy import ui  # noqa: E402
from swiftcopy.engine import Status, item_speed  # noqa: E402

app = QApplication.instance() or QApplication([])


@pytest.fixture
def win(monkeypatch):
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, tempfile.mkdtemp())
    QSettings(APP_NAME, APP_NAME).clear()
    w = ui.MainWindow(QIcon())
    yield w
    w.engine.cancel_all()
    w.engine.wait(10)
    if w._view_dialog is not None:
        w._view_dialog.done(0)
    w.mini.hide()
    w.hide()


def pump(w, sec=0.3):
    end = time.time() + sec
    while time.time() < end:
        app.processEvents()
        w.tick()
        time.sleep(0.02)


def make_files(n=3, size=200_000):
    src = tempfile.mkdtemp()
    for i in range(n):
        with open(os.path.join(src, f"f{i}.bin"), "wb") as f:
            f.write(os.urandom(size))
    return [os.path.join(src, x) for x in sorted(os.listdir(src))], tempfile.mkdtemp()


def slow_copy(win, n=3, size=2_000_000):
    """Start a paste that keeps running for a few seconds."""
    paths, dest = make_files(n, size)
    win.engine.settings.speed_limit_kbps = 1500
    win.helper_paste(paths, dest, False)
    return paths, dest


def test_paste_opens_the_copy_window_without_asking(win):
    assert int(win.store.value("paste_view")) == ui.VIEW_ASK
    paths, dest = make_files()
    win.helper_paste(paths, dest, False)
    assert win.copy_win.isVisible()
    assert win._view_dialog is None           # no question when the copy starts
    assert win.engine.wait(30)
    pump(win, 0.3)
    assert sorted(os.listdir(dest)) == ["f0.bin", "f1.bin", "f2.bin"]
    assert win.copy_win.title.text() == "All done"
    assert win.copy_win.close_btn.isVisibleTo(win.copy_win)


def test_copy_window_shows_details(win):
    slow_copy(win)
    pump(win, 1.2)
    cw = win.copy_win
    assert cw.title.text().startswith("Copying")
    assert cw.from_lbl.text().startswith("From:") and cw.to_lbl.text().startswith("To:")
    assert cw.file.text().startswith("f")
    assert "of" in cw.file_amount.text() and "%" in cw.total_amount.text()
    assert cw.tiles["speed"].value.text().endswith("/s")
    assert ":" in cw.tiles["start"].value.text()
    assert cw.pause_btn.isVisibleTo(cw) and cw.cancel_btn.isVisibleTo(cw)


def test_minimizing_asks_where_to_watch(win):
    slow_copy(win)
    pump(win, 0.3)
    win.copy_win.min_btn.click()
    pump(win, 0.1)
    assert not win.copy_win.isVisible()
    assert win._view_dialog is not None and win._view_dialog.isVisible()


def test_closing_the_copy_window_does_not_stop_the_copy(win):
    slow_copy(win)
    pump(win, 0.3)
    win.copy_win.close()
    pump(win, 0.1)
    assert win.engine.is_running
    assert win._view_dialog is not None


@pytest.mark.parametrize("choice", ["corner", "tray", "full"])
def test_each_choice(win, choice):
    paths, dest = slow_copy(win)
    win.show()
    pump(win, 0.2)
    win.copy_win.min_btn.click()
    dlg = win._view_dialog
    dlg.remember.setChecked(True)
    dlg._pick(choice)
    pump(win)
    assert win._view_dialog is None
    if choice == "corner":
        assert win.mini.isVisible()
    elif choice == "full":
        assert win.isVisible() and not win.mini.isVisible()
    elif win.tray is not None:
        assert not win.mini.isVisible()
    else:  # no tray on this machine: falls back to the corner card
        assert win.mini.isVisible()
    want = {"corner": ui.VIEW_CORNER, "full": ui.VIEW_FULL, "tray": ui.VIEW_TRAY}[choice]
    assert int(win.store.value("paste_view")) == want
    assert win.set_paste_view.currentIndex() == want
    # remembered: the next minimize doesn't ask
    win.engine.settings.speed_limit_kbps = 0
    win.engine.wait(30)
    slow_copy(win)
    pump(win, 0.2)
    win.copy_win.min_btn.click()
    assert win._view_dialog is None


def test_no_answer_means_corner(win):
    slow_copy(win)
    pump(win, 0.2)
    win.copy_win.min_btn.click()
    win._view_dialog._left = 1
    win._view_dialog._tick()
    pump(win)
    assert win.mini.isVisible()
    assert int(win.store.value("paste_view")) == ui.VIEW_ASK  # timing out remembers nothing


def test_times_and_speed_shown(win):
    paths, dest = make_files(2, 3_000_000)
    win.engine.settings.speed_limit_kbps = 4000
    win.engine.add_job(paths, dest)
    win.show()
    win.go(1)
    pump(win, 0.8)
    assert win.times_widget.isVisible()
    assert ":" in win.time_tiles["start"].value.text()
    assert win.time_tiles["elapsed"].cap.text() == "ELAPSED"
    win.engine.settings.speed_limit_kbps = 0
    assert win.engine.wait(30)
    pump(win, 0.3)
    assert win.time_tiles["end"].cap.text() == "FINISHED"
    assert win.time_tiles["elapsed"].cap.text() == "TOOK"
    done = [i for i in win.engine.items if i.status == Status.DONE]
    assert done and all(i.started and i.finished >= i.started for i in done)
    assert all(ui.speed_text(i).endswith("/s") or ui.speed_text(i) == "instant" for i in done)
    assert item_speed(done[0]) is None or item_speed(done[0]) > 0


def test_every_theme_applies(win):
    win.show()
    for key in theme.ORDER:
        win.set_theme(key)
        pump(win, 0.05)
        assert theme.current["key"] == key
        assert win.grab().width() > 0
