"""Decisions behind drag & drop and Paste-menu takeover (the Windows hook is in hookhelper)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from swiftcopy import dragdrop as dd  # noqa: E402


def test_drop_operation_matches_windows_rules():
    assert dd.drop_operation(False, False, False, same_volume=True) == "move"
    assert dd.drop_operation(False, False, False, same_volume=False) == "copy"
    assert dd.drop_operation(True, False, False, same_volume=True) == "copy"     # Ctrl
    assert dd.drop_operation(False, True, False, same_volume=False) == "move"    # Shift
    assert dd.drop_operation(True, True, False, same_volume=True) is None        # Ctrl+Shift = shortcut
    assert dd.drop_operation(False, False, True, same_volume=False) is None      # Alt = shortcut


def test_only_file_lists_count_as_drop_targets():
    assert dd.is_file_view("DirectUIHWND", "CabinetWClass")
    assert dd.is_file_view("SysListView32", "Progman")              # desktop icons
    assert not dd.is_file_view("SysTreeView32", "CabinetWClass")    # navigation pane
    assert not dd.is_file_view("DirectUIHWND", "Chrome_WidgetWin_1")  # a browser
    assert not dd.is_file_view("Edit", "CabinetWClass")             # address bar


def test_what_the_drop_lands_on():
    LI, ED, LIST, PANE = dd.UIA_LISTITEM, 50004, dd.UIA_LIST, 50033
    assert dd.pick_drop_item([("Photos", ED, ""), ("Photos", LI, ""), ("Items View", LIST, "")]) == ("item", "Photos")
    assert dd.pick_drop_item([("Items View", LIST, ""), ("", PANE, "")]) == ("background", "")
    assert dd.pick_drop_item([]) == ("background", "")
    assert dd.pick_drop_item([("Name", dd.UIA_DATAITEM, "")]) == ("item", "Name")


def test_paste_element_detection():
    assert dd.is_paste_element([("Paste", dd.UIA_MENUITEM, "")])
    assert dd.is_paste_element([("&Paste", dd.UIA_MENUITEM, "")])
    assert dd.is_paste_element([("Paste", dd.UIA_BUTTON, "AppBarButton")])
    assert dd.is_paste_element([("Pegar", dd.UIA_MENUITEM, "")])                 # Spanish Windows
    assert dd.is_paste_element([("", 50020, ""), ("Paste", dd.UIA_BUTTON, "")])  # icon inside the button
    assert not dd.is_paste_element([("Paste shortcut", dd.UIA_MENUITEM, "")])
    assert not dd.is_paste_element([("Copy", dd.UIA_MENUITEM, "")])
    assert not dd.is_paste_element([("Paste", 50020, "")])                     # just text


def test_drop_refusals(tmp_path):
    a = tmp_path / "a"
    sub = a / "sub"
    sub.mkdir(parents=True)
    f = a / "f.txt"
    f.write_text("x")
    other = tmp_path / "other"
    other.mkdir()
    assert dd.drop_refusal([str(f)], str(other)) == ""
    assert "same folder" in dd.drop_refusal([str(f)], str(a))
    assert "itself" in dd.drop_refusal([str(a)], str(sub))
    assert "itself" in dd.drop_refusal([str(a)], str(a))
    assert dd.drop_refusal([str(f)], None)


def test_real_paths_only(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("x")
    assert dd.real_paths([str(f)]) == [str(f)]
    assert dd.real_paths([str(f), str(tmp_path / "inside.zip" / "x.txt")]) == []  # in a zip
    assert dd.real_paths([]) == []


def test_same_volume(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("x")
    assert dd.same_volume([str(f)], str(tmp_path))
    assert not dd.same_volume([str(tmp_path / "missing")], str(tmp_path))
