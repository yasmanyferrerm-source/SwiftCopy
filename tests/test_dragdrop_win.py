"""Windows-only pieces of drag & drop takeover: UI Automation, shortcuts, Windows' copier."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows only")

from swiftcopy import dragdrop as dd  # noqa: E402


def test_ui_automation_works():
    chain = dd.chain_at(5, 5)  # whatever is at the top-left of the screen
    assert isinstance(chain, list)
    for name, ctype, cls in chain:
        assert isinstance(name, str) and isinstance(ctype, int)


def test_make_shortcuts(tmp_path):
    f = tmp_path / "doc.txt"
    f.write_text("x")
    out = tmp_path / "links"
    out.mkdir()
    dd.make_shortcuts([str(f)], str(out))
    dd.make_shortcuts([str(f)], str(out))
    names = sorted(os.listdir(out))
    assert names == ["doc.txt - Shortcut (2).lnk", "doc.txt - Shortcut.lnk"]


def test_windows_copier_fallback(tmp_path):
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("A")
    b.write_text("B")
    dst = tmp_path / "dst"
    dst.mkdir()
    dd.windows_copy([str(a), str(b)], str(dst), move=False)
    assert (dst / "a.txt").read_text() == "A" and (dst / "b.txt").read_text() == "B"
    mv = tmp_path / "mv"
    mv.mkdir()
    dd.windows_copy([str(a)], str(mv), move=True)
    assert (mv / "a.txt").exists() and not a.exists()


def test_helper_starts_with_mouse_watcher(tmp_path):
    import subprocess
    import time
    from swiftcopy import helperproc
    cmd = helperproc.helper_command("SwiftCopy-test-dd", {"drag": True, "menus": True})
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = subprocess.Popen(cmd, env=env)
    try:
        time.sleep(3)
        assert p.poll() is None or p.returncode == 3  # running (or another helper is on duty)
    finally:
        p.terminate()
        p.wait(5)
