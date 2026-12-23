"""Taking over Explorer's drag and drop and its Paste menu item / button.

Windows has no official way for another program to take over Explorer's own copying, so
SwiftCopy's helper watches the mouse (the same way it watches Ctrl+V):

- When files dragged out of an Explorer window are dropped onto an Explorer folder or
  the desktop, the helper holds the drop for a moment and works out where it was
  going. If it's a normal folder, it cancels Windows' copy (Esc) and SwiftCopy copies or
  moves the files instead - same rules as Windows: Ctrl = copy, Shift = move, otherwise
  move on the same drive and copy to another. Anything it isn't sure about (dropping on a
  file, a zip, This PC, another program...) is handed straight back to Windows.
- A right-button drag shows SwiftCopy's small menu: Copy here / Move here with SwiftCopy,
  or Windows' own menu.
- Clicking Windows' own "Paste" (right-click menu or Explorer's Paste button) while files
  are on the clipboard does a SwiftCopy paste instead.

This module has the decisions (plain Python, tested on any OS) and the Windows lookups
(UI Automation + Explorer's Shell windows). The mouse hook itself is in hookhelper.py.
"""
from __future__ import annotations

import os
import threading
from typing import Optional

from . import integration

IS_WIN = os.name == "nt"

# UI Automation control types
UIA_BUTTON, UIA_MENUITEM, UIA_SPLITBUTTON = 50000, 50011, 50031
UIA_LISTITEM, UIA_DATAITEM, UIA_TREEITEM, UIA_LIST = 50007, 50029, 50024, 50008

# Windows that show Explorer's Paste: the classic menu, Windows 11's menu and command
# bar (XAML islands), and the Windows 10 ribbon.
MENU_CLASSES = {"#32768", "Microsoft.UI.Content.PopupWindowSiteBridge",
                "Microsoft.UI.Content.DesktopChildSiteBridge",
                "Windows.UI.Composition.DesktopWindowContentBridge", "NetUIHWND",
                "Xaml_WindowedPopupClass"}
PASTE_NAMES = {"paste", "pegar", "coller", "einfügen", "incolla", "colar", "plakken",
               "wklej", "вставить"}  # Explorer's own word for Paste in common languages

FILE_VIEW_CLASSES = {"DirectUIHWND", "SysListView32"}   # the file list (folder or desktop)


# ------------------------------------------------------------------ plain decisions
def drop_operation(ctrl: bool, shift: bool, alt: bool, same_volume: bool) -> Optional[str]:
    """What Windows would do with a left-button drop: 'copy', 'move', or None for
    'make a shortcut' (which SwiftCopy leaves to Windows)."""
    if alt or (ctrl and shift):
        return None
    if ctrl:
        return "copy"
    if shift:
        return "move"
    return "move" if same_volume else "copy"


def is_file_view(child_cls: str, root_cls: str) -> bool:
    """Is this window an Explorer file list (or the desktop's icons)?"""
    roots = integration.EXPLORER_CLASSES | integration.DESKTOP_CLASSES
    return root_cls in roots and child_cls in FILE_VIEW_CLASSES


def pick_drop_item(chain: list) -> tuple[str, str]:
    """From the UI Automation elements under the mouse (innermost first, each
    (name, control_type, class)), decide what the drop lands on:
    ('item', name) - a file or folder icon; ('background', '') - empty space in the list."""
    for name, ctype, _cls in chain:
        if ctype in (UIA_LISTITEM, UIA_DATAITEM):
            return "item", name or ""
        if ctype == UIA_LIST:
            break
    return "background", ""


def is_paste_element(chain: list) -> bool:
    """Is the thing under the mouse Explorer's Paste menu item or Paste button?"""
    for name, ctype, _cls in chain[:3]:
        n = (name or "").replace("&", "").strip().lower()
        if n in PASTE_NAMES and ctype in (UIA_MENUITEM, UIA_BUTTON, UIA_SPLITBUTTON):
            return True
    return False


def same_volume(paths: list, folder: str) -> bool:
    try:
        dev = os.stat(folder).st_dev
        return all(os.stat(p).st_dev == dev for p in paths)
    except OSError:
        return False


def real_paths(paths: list) -> list:
    """Only take over drags of real files/folders (not items inside a zip, a phone,
    the Recycle Bin...): every path must exist on disk."""
    out = [str(p) for p in paths if p]
    if not out or not all(os.path.exists(p) for p in out):
        return []
    return out


# ----------------------------------------------------------- Windows: UI Automation
_tls = threading.local()


def _uia():
    a = getattr(_tls, "uia", None)
    if a is None:
        import comtypes
        import comtypes.client
        try:
            comtypes.CoInitialize()
        except OSError:
            pass
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen.UIAutomationClient import CUIAutomation, IUIAutomation
        a = comtypes.client.CreateObject(CUIAutomation, interface=IUIAutomation)
        _tls.uia = a
    return a


def chain_at(x: int, y: int, depth: int = 8) -> list:
    """UI Automation elements under a screen point, innermost first: (name, type, class)."""
    if not IS_WIN:
        return []
    from comtypes.gen.UIAutomationClient import tagPOINT
    a = _uia()
    el = a.ElementFromPoint(tagPOINT(int(x), int(y)))
    walker = a.ControlViewWalker
    out = []
    while el is not None and len(out) < depth:
        try:
            out.append((el.CurrentName or "", int(el.CurrentControlType), el.CurrentClassName or ""))
            el = walker.GetParentElement(el)
        except Exception:  # noqa: BLE001 - reached the top / element went away
            break
    return out


# ------------------------------------------------------ Windows: Explorer's folders
def _co_init() -> None:
    try:
        import pythoncom
        pythoncom.CoInitialize()
    except Exception:  # noqa: BLE001 - already initialised
        pass


def _shell_view(root_hwnd: int):
    """The Shell folder view (Document) of an Explorer window's active tab, or None."""
    import ctypes
    import win32com.client
    _co_init()
    title_buf = ctypes.create_unicode_buffer(512)
    ctypes.windll.user32.GetWindowTextW(root_hwnd, title_buf, 512)
    title = title_buf.value
    found = []
    windows = win32com.client.Dispatch("Shell.Application").Windows()
    for i in range(windows.Count):
        try:
            w = windows.Item(i)
            if w is not None and int(w.HWND) == int(root_hwnd):
                found.append(w)
        except Exception:  # noqa: BLE001
            continue
    if not found:
        return None
    pick = found[0]
    if len(found) > 1:
        for w in found:
            n = str(w.LocationName)
            if title == n or title.startswith(n + " - "):
                pick = w
                break
    try:
        return pick.Document
    except Exception:  # noqa: BLE001
        return None


def _is_desktop(root_hwnd: int) -> bool:
    return integration._class_name(root_hwnd) in integration.DESKTOP_CLASSES


def selected_paths(root_hwnd: int) -> list:
    """Files selected in an Explorer window (what is being dragged). [] when they aren't
    all real files on disk. (Drags that start on the desktop are left to Windows.)"""
    if not IS_WIN or _is_desktop(root_hwnd):
        return []
    try:
        doc = _shell_view(root_hwnd)
        if doc is None:
            return []
        sel = doc.SelectedItems()
        return real_paths([str(sel.Item(i).Path) for i in range(sel.Count)])
    except Exception:  # noqa: BLE001
        return []


def folder_under_point(root_hwnd: int, x: int, y: int) -> tuple[Optional[str], str]:
    """Where a drop at (x, y) in this Explorer window / the desktop would go:
    (folder, detail), or (None, why) when SwiftCopy should leave it to Windows."""
    if not IS_WIN:
        return None, "not Windows"
    try:
        kind, name = pick_drop_item(chain_at(x, y))
    except Exception as e:  # noqa: BLE001
        return None, f"couldn't see what's under the mouse ({e!r})"
    desktop = _is_desktop(root_hwnd)
    if kind == "background":
        if desktop:
            return integration.desktop_dir(), "desktop"
        folder, result, detail = integration.explorer_folder(root_hwnd)
        if result != integration.FOLDER_OK:
            return None, detail
        return folder, detail
    # Dropped on an icon: only a real folder counts (a file, zip, program... -> Windows).
    try:
        import win32com.client
        _co_init()
        if desktop:
            base = win32com.client.Dispatch("Shell.Application").NameSpace(integration.desktop_dir())
        else:
            doc = _shell_view(root_hwnd)
            base = doc.Folder if doc is not None else None
        if base is None:
            return None, "couldn't read the folder"
        item = base.ParseName(name)
        if item is None:  # display name differs (hidden extension...) - look it up
            for it in base.Items():
                if str(it.Name) == name:
                    item = it
                    break
        if item is None:
            return None, f"item {name!r} not found"
        path = str(item.Path)
        if item.IsFolder and not item.IsLink and os.path.isdir(path):
            return path, f"onto folder {name!r}"
        return None, f"dropped onto {name!r}, which isn't a folder"
    except Exception as e:  # noqa: BLE001
        return None, f"lookup failed ({e!r})"


def paste_target(root_hwnd: int, right_click_at: Optional[tuple]) -> tuple[Optional[str], str]:
    """Folder for a Paste clicked in a menu: the folder icon that was right-clicked, or
    the window's own folder (right-click on empty space, or the Paste button)."""
    if right_click_at:
        folder, detail = folder_under_point(root_hwnd, *right_click_at)
        return folder, detail
    if _is_desktop(root_hwnd):
        return integration.desktop_dir(), "desktop"
    folder, result, detail = integration.explorer_folder(root_hwnd)
    return (folder, detail) if result == integration.FOLDER_OK else (None, detail)


def drop_refusal(paths: list, folder: Optional[str]) -> str:
    """Why SwiftCopy should leave this drop to Windows ('' = SwiftCopy takes it)."""
    if not folder:
        return "no folder to drop into"
    f = os.path.normcase(os.path.abspath(folder))
    parents = {os.path.normcase(os.path.dirname(os.path.abspath(p))) for p in paths}
    if parents == {f}:
        return "dropped back into the same folder"
    for p in paths:
        q = os.path.normcase(os.path.abspath(p))
        if f == q or f.startswith(q.rstrip("\\/") + os.sep):
            return "can't drop a folder into itself"
    return ""


# ------------------------------------------------- Windows: right-drag menu & fallbacks
MENU_ITEMS = [(1, "copy", "Copy here with SwiftCopy"), (2, "move", "Move here with SwiftCopy"),
              (0, None, None),
              (3, "win_copy", "Copy here (Windows)"), (4, "win_move", "Move here (Windows)"),
              (5, "shortcut", "Create shortcuts here"), (0, None, None), (6, None, "Cancel")]


def right_drag_menu(x: int, y: int) -> Optional[str]:
    """SwiftCopy's menu for a right-button drag (Windows' own drag was already cancelled):
    returns 'copy', 'move', 'win_copy', 'win_move', 'shortcut' or None."""
    import ctypes
    import win32api
    import win32con
    import win32gui
    hinst = win32api.GetModuleHandle(None)
    cls_name = "SwiftCopyDragMenu"
    wc = win32gui.WNDCLASS()
    wc.lpfnWndProc = lambda h, m, w, l: win32gui.DefWindowProc(h, m, w, l)
    wc.lpszClassName = cls_name
    wc.hInstance = hinst
    try:
        win32gui.RegisterClass(wc)
    except win32gui.error:
        pass  # already registered
    hwnd = win32gui.CreateWindow(cls_name, "SwiftCopy", 0, 0, 0, 0, 0, 0, 0, hinst, None)
    menu = win32gui.CreatePopupMenu()
    try:
        for cmd, _key, text in MENU_ITEMS:
            if cmd == 0:
                win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            else:
                win32gui.AppendMenu(menu, win32con.MF_STRING, cmd, text)
        win32gui.SetMenuDefaultItem(menu, 1, 0)
        # A background process may only show a menu in front if it's attached to the
        # foreground window's input for a moment.
        u = ctypes.windll.user32
        fg = u.GetForegroundWindow()
        fg_tid = u.GetWindowThreadProcessId(fg, None)
        me = ctypes.windll.kernel32.GetCurrentThreadId()
        attached = bool(fg_tid and fg_tid != me and u.AttachThreadInput(me, fg_tid, True))
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:  # noqa: BLE001
            pass
        finally:
            if attached:
                u.AttachThreadInput(me, fg_tid, False)
        cmd = win32gui.TrackPopupMenu(
            menu, win32con.TPM_RETURNCMD | win32con.TPM_RIGHTBUTTON | win32con.TPM_NONOTIFY,
            int(x), int(y), 0, hwnd, None)
        win32gui.PostMessage(hwnd, win32con.WM_NULL, 0, 0)
    finally:
        win32gui.DestroyMenu(menu)
        win32gui.DestroyWindow(hwnd)
    return {c: k for c, k, _t in MENU_ITEMS if c}.get(cmd)


def windows_copy(paths: list, folder: str, move: bool) -> None:
    """Copy/move with Windows' own copier (its usual progress window and questions)."""
    from win32com.shell import shell, shellcon
    op = shellcon.FO_MOVE if move else shellcon.FO_COPY
    shell.SHFileOperation((0, op, "\0".join(paths), folder, shellcon.FOF_ALLOWUNDO, None, None))


def make_shortcuts(paths: list, folder: str) -> None:
    import pythoncom
    from win32com.shell import shell
    _co_init()
    for p in paths:
        base = os.path.basename(p.rstrip("\\/")) or p
        target = os.path.join(folder, f"{base} - Shortcut.lnk")
        n = 2
        while os.path.exists(target):
            target = os.path.join(folder, f"{base} - Shortcut ({n}).lnk")
            n += 1
        link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None,
                                          pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink)
        link.SetPath(p)
        link.QueryInterface(pythoncom.IID_IPersistFile).Save(target, 0)
