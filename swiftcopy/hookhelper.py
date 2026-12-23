"""SwiftCopy's Ctrl+V helper: a tiny separate process that owns the keyboard hook.

Why a separate process: Windows gives a low-level keyboard hook less than a second to
answer each key press and silently removes the hook if it is late even once. Inside the
main app the hook had to share Python with the window and the copy engine, so on a busy
PC it was sometimes late and Windows dropped it ("Ctrl+V stops working after a few
minutes"). Here the hook thread does nothing else, so it always answers instantly.

It also checks itself: every CHECK_MS it sends an invisible F24 key press to itself. If the
hook doesn't see it, Windows removed the hook, so it is installed again straight away.

Started by SwiftCopy as:  SwiftCopy.exe --hook-helper --parent <pid> --pipe <name>
It exits by itself when SwiftCopy closes. No Qt here: only ctypes and pywin32.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

from . import dragdrop, integration
from .log import log

WM_TIMER, WM_APP = 0x113, 0x8000
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105
VK_V, VK_F24 = 0x56, 0x87
VK_CONTROL, VK_SHIFT, VK_MENU, VK_LWIN, VK_RWIN = 0x11, 0x10, 0x12, 0x5B, 0x5C
LLKHF_INJECTED = 0x10
CF_HDROP = 15
CANARY_FAMILY = 0x5357_0000  # "SW" + this helper's process id: marks our own F24 check presses
CHECK_MS = 5_000
WM_PASSED = WM_APP + 1  # a Ctrl+V in Explorer we left to Windows (logged outside the hook)
REASONS = {1: "no focused control", 2: "focus wasn't on the file list", 3: "clipboard had no files"}
NAV_PANE_FOCUS = {"SysTreeView32"}  # Explorer's left-hand folder tree

# Mouse: drag & drop and Paste-button takeover (see dragdrop.py)
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN, WM_RBUTTONUP = 0x200, 0x201, 0x202, 0x204, 0x205
LLMHF_INJECTED = 0x1
MOUSE_TAG = 0x5357_FFFD           # our own replayed clicks - the mouse watcher lets them through
WM_DRAG_START = WM_APP + 2        # a drag began in Explorer: find out what's selected
WM_DROP_CHECK = WM_APP + 3        # a drop is being held: decide who copies
WM_CLICK_CHECK = WM_APP + 4       # a click on a menu / command bar is held: is it Paste?
MOUSE_REARM_MS = 30_000


# --------------------------------------------------------------------- talking to SwiftCopy
def send_to_app(pipe: str, message: dict) -> bool:
    """Send one JSON message to the main SwiftCopy window (its QLocalServer named pipe)."""
    path = r"\\.\pipe" + "\\" + pipe
    data = json.dumps(message).encode("utf-8")
    for _ in range(40):
        try:
            with open(path, "wb", buffering=0) as f:
                f.write(data)
            return True
        except OSError:
            time.sleep(0.05)  # pipe busy (another message in flight) - try again
    log(f"helper: couldn't reach SwiftCopy on pipe {pipe}")
    return False


def read_clipboard_files() -> tuple[list[str], bool]:
    """Files copied/cut in Explorer: (paths, was_cut)."""
    import win32clipboard
    for _ in range(20):
        try:
            win32clipboard.OpenClipboard()
            break
        except Exception:  # noqa: BLE001 - another app has the clipboard open
            time.sleep(0.05)
    else:
        return [], False
    try:
        if not win32clipboard.IsClipboardFormatAvailable(CF_HDROP):
            return [], False
        paths = list(win32clipboard.GetClipboardData(CF_HDROP))
        cut = False
        fmt = win32clipboard.RegisterClipboardFormat("Preferred DropEffect")
        if win32clipboard.IsClipboardFormatAvailable(fmt):
            raw = win32clipboard.GetClipboardData(fmt)
            if isinstance(raw, (bytes, bytearray)) and len(raw) >= 4:
                cut = bool(int.from_bytes(raw[:4], "little") & 2)
        return paths, cut
    finally:
        win32clipboard.CloseClipboard()


def clear_clipboard() -> None:
    import win32clipboard
    try:
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
        finally:
            win32clipboard.CloseClipboard()
    except Exception:  # noqa: BLE001
        pass


def handle_paste(pipe: str, root_hwnd: int, status) -> None:
    """Runs on a worker thread so the hook thread stays free."""
    try:
        paths, cut = read_clipboard_files()
        if not paths:
            status("clipboard had no files after all - left to Windows")
            integration.send_native_paste()
            return
        folder, result, detail = integration.explorer_folder(root_hwnd)
        if result == integration.NOT_A_FOLDER:
            status(f"{detail} - left to Windows")
            integration.send_native_paste()  # This PC, a phone, a zip... Windows handles those
            return
        if result == integration.LOOKUP_FAILED:
            status(f"couldn't read Explorer's folder ({detail}) - asked in SwiftCopy")
            send_to_app(pipe, {"type": "explorer_paste", "paths": paths, "dest": None, "move": cut})
            return
        if send_to_app(pipe, {"type": "explorer_paste", "paths": paths, "dest": folder, "move": cut}):
            status(f"{len(paths)} item(s) {'moved' if cut else 'copied'} into {folder} ({detail})")
            if cut:
                clear_clipboard()  # same as Explorer: cut files paste once
        else:
            status("SwiftCopy didn't answer - left to Windows")
            integration.send_native_paste()
    except Exception as e:  # noqa: BLE001
        status(f"error: {e!r} - left to Windows")
        integration.send_native_paste()


# ---------------------------------------------------------------------------- the hook loop
class HookLoop:
    def __init__(self, pipe: str, parent_pid: int):
        self.pipe = pipe
        self.parent_pid = parent_pid
        self.canary_sent = 0.0
        self.canary_seen = True
        self.holding_v = False
        self.rearms = 0
        self.misses = 0          # check presses in a row that never arrived
        self.blind = False       # True while Windows won't deliver our check presses at all
        self.blind_ticks = 0
        self.tag = CANARY_FAMILY | (os.getpid() & 0xFFFF)
        self.passed_focus = ""
        self.drag_on = True       # take over drag and drop
        self.menus_on = True      # take over Windows' Paste menu item / button
        self.press = None         # the button press that may become a drag
        self.held = None          # a drop or click we're holding while we decide
        self.swallow_up = 0.0     # swallow the matching button-up until this time
        self.last_rclick = None   # (root, x, y, time) of the last right-click in a file list

    def status_drag(self, text: str) -> None:
        log("Drag & drop: " + text)
        threading.Thread(target=send_to_app, args=(self.pipe, {"type": "helper_status", "text": text}),
                         daemon=True).start()

    def status(self, text: str) -> None:
        log("Ctrl+V " + text)
        threading.Thread(target=send_to_app, args=(self.pipe, {"type": "helper_status", "text": text}),
                         daemon=True).start()

    def run(self) -> int:  # noqa: C901 - one self-contained Win32 loop
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        LRESULT = ctypes.c_ssize_t
        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                        ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("dwExtraInfo", ctypes.c_size_t)]

        class GUITHREADINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("hwndActive", wintypes.HWND), ("hwndFocus", wintypes.HWND),
                        ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
                        ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND),
                        ("rcCaret", wintypes.RECT)]

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        class MOUSEINPUT(ctypes.Structure):  # only here so the INPUT union has the right size
            _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("dwExtraInfo", ctypes.c_size_t)]

        class _U(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("u", _U)]

        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
        user32.SetTimer.restype = ctypes.c_size_t
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]

        tid = kernel32.GetCurrentThreadId()
        keep_responsive(kernel32)
        parent = kernel32.OpenProcess(0x00100000, False, self.parent_pid) if self.parent_pid else None  # SYNCHRONIZE

        def down(vk):
            return user32.GetAsyncKeyState(vk) & 0x8000

        def cls(hwnd):
            buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, buf, 256)
            return buf.value

        def target():
            """(root Explorer/desktop window, 0) if Ctrl+V should go to SwiftCopy,
            else (None, reason) - reason 0 means 'not Explorer at all'."""
            fg = user32.GetForegroundWindow()
            if not fg:
                return None, 0
            root = user32.GetAncestor(fg, 2) or fg  # GA_ROOT
            root_cls = cls(root)
            if root_cls not in integration.EXPLORER_CLASSES and root_cls not in integration.DESKTOP_CLASSES:
                return None, 0
            info = GUITHREADINFO()
            info.cbSize = ctypes.sizeof(GUITHREADINFO)
            ftid = user32.GetWindowThreadProcessId(fg, None)
            if not user32.GetGUIThreadInfo(ftid, ctypes.byref(info)) or not info.hwndFocus:
                return None, 1
            focus = cls(info.hwndFocus)
            if focus not in integration.FILE_VIEW_FOCUS and focus not in NAV_PANE_FOCUS:
                self.passed_focus = focus
                return None, 2  # typing in the address bar, search box or a rename box
            if not user32.IsClipboardFormatAvailable(CF_HDROP):
                return None, 3
            return int(root), 0

        # The hook callback must be quick and must never do I/O: it only looks at the
        # key and posts a message; everything else happens outside it.
        def proc(n_code, w_param, l_param):
            try:
                if n_code == 0:
                    kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    if kb.vkCode == VK_F24 and kb.dwExtraInfo == self.tag:
                        self.canary_seen = True
                        return 1  # our own check press - nobody else needs to see it
                    # Any Ctrl+V counts - typed here or arriving through a remote-control
                    # app - except the one we send ourselves to hand a paste to Explorer.
                    if kb.vkCode == VK_V and kb.dwExtraInfo != integration.PASSTHROUGH_TAG:
                        if w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                            if self.holding_v:
                                return 1  # key repeat of a paste we already took
                            if (down(VK_CONTROL) and not down(VK_SHIFT) and not down(VK_MENU)
                                    and not down(VK_LWIN) and not down(VK_RWIN)):
                                root, reason = target()
                                if root:
                                    self.holding_v = True
                                    user32.PostThreadMessageW(tid, WM_APP, root, 0)
                                    return 1  # Explorer never sees this Ctrl+V
                                if reason:
                                    user32.PostThreadMessageW(tid, WM_PASSED, reason, 0)
                        elif w_param in (WM_KEYUP, WM_SYSKEYUP) and self.holding_v:
                            self.holding_v = False
            except Exception:  # noqa: BLE001 - a hook must never raise
                pass
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        cb = HOOKPROC(proc)  # keep a reference for the life of the hook
        hmod = kernel32.GetModuleHandleW(None)

        def arm(old):
            if old:
                user32.UnhookWindowsHookEx(old)
            h = user32.SetWindowsHookExW(13, cb, hmod, 0)  # WH_KEYBOARD_LL
            if not h:
                log(f"helper: SetWindowsHookEx failed, error {ctypes.get_last_error()}")
            return h

        def send_canary():
            inputs = (INPUT * 2)()
            for i, flags in enumerate((0, 2)):  # key down, KEYEVENTF_KEYUP
                inputs[i].type = 1  # INPUT_KEYBOARD
                inputs[i].u.ki = KEYBDINPUT(VK_F24, 0, flags, 0, self.tag)
            self.canary_seen = False
            self.canary_sent = time.monotonic()
            return user32.SendInput(2, inputs, ctypes.sizeof(INPUT)) == 2

        hook = arm(None)
        if not hook:
            return 2
        log(f"Ctrl+V takeover is on (helper process {os.getpid()})")
        mouse = MouseWatcher(self, user32, kernel32, INPUT, MOUSEINPUT, KEYBDINPUT, tid, cls)
        mhook = mouse.arm(None) if (self.drag_on or self.menus_on) else None
        if mhook:
            log("drag & drop / Paste-button takeover is on")
        last_mouse_arm = time.monotonic()
        user32.SetTimer(None, 0, CHECK_MS, None)
        sent_ok = send_canary()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_APP:
                threading.Thread(target=handle_paste, args=(self.pipe, int(msg.wParam), self.status),
                                 name="SwiftCopy-Paste", daemon=True).start()
                continue
            if msg.message in (WM_DRAG_START, WM_DROP_CHECK, WM_CLICK_CHECK):
                mouse.dispatch(int(msg.message))
                continue
            if msg.message == WM_PASSED:
                why = REASONS.get(int(msg.wParam), "unknown")
                if int(msg.wParam) == 2 and self.passed_focus:
                    why += f" ({self.passed_focus})"
                self.status(f"left to Windows: {why}")
                continue
            if msg.message == WM_TIMER:
                if parent and kernel32.WaitForSingleObject(parent, 0) == 0:  # SwiftCopy has closed
                    break
                if mhook and time.monotonic() - last_mouse_arm > MOUSE_REARM_MS / 1000:
                    mhook = mouse.arm(mhook) or mhook   # Windows can drop a slow hook silently
                    last_mouse_arm = time.monotonic()
                # Self-check: if our last F24 check press never reached the hook,
                # Windows may have removed the hook - put it back. But Windows also drops
                # synthetic key presses (never the real ones) while an admin window is in
                # front, the screen is locked or a remote session is disconnected. Then
                # every check "fails" although the hook is fine, so don't thrash.
                why_not = check_blocked()
                if why_not:
                    if not self.blind:
                        self.blind = True
                        log(f"helper: self-check paused ({why_not}); Ctrl+V still watched")
                    sent_ok = False
                    self.misses = 0
                    self.blind_ticks += 1
                    if self.blind_ticks % 12 == 0:
                        hook = arm(hook) or hook  # quiet safety re-arm about once a minute
                    continue
                if sent_ok and not self.canary_seen:
                    self.misses += 1
                    if self.misses == 1:
                        self.rearms += 1
                        log(f"helper: check press wasn't seen - keyboard watcher turned back on (#{self.rearms})")
                        hook = arm(hook) or hook
                    else:
                        # Still unseen right after a fresh re-arm: it's the check press that
                        # is blocked, not the hook. Stay quiet, re-arm about once a minute.
                        if not self.blind:
                            self.blind = True
                            log("helper: check presses are being blocked by Windows; "
                                "self-check paused, re-arming once a minute")
                        self.blind_ticks += 1
                        if self.blind_ticks % 12 == 0:
                            hook = arm(hook) or hook
                elif sent_ok:
                    if self.blind:
                        log("helper: self-check working again")
                    self.misses = 0
                    self.blind = False
                    self.blind_ticks = 0
                elif not self.blind:
                    hook = arm(hook) or hook  # couldn't send a check press - re-arm anyway
                sent_ok = send_canary()
                continue
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        user32.UnhookWindowsHookEx(hook)
        if mhook:
            user32.UnhookWindowsHookEx(mhook)
        log("Ctrl+V takeover is off (helper closed)")
        return 0


class MouseWatcher:
    """Low-level mouse hook for drag & drop and Paste-menu takeover.

    The hook callback only looks at window classes and posts messages - anything slow
    (asking Explorer what's selected, what's under the mouse) runs on worker threads.
    A drop or click we're unsure about is *held* (its button event swallowed) while a
    worker decides; then we either replay it so Windows gets it exactly as before, or
    cancel Windows' drag (Esc) and let SwiftCopy do the copy."""

    def __init__(self, loop, user32, kernel32, INPUT, MOUSEINPUT, KEYBDINPUT, tid, cls):
        import ctypes
        from ctypes import wintypes
        self.loop, self.u, self.k = loop, user32, kernel32
        self.INPUT, self.MI, self.KI = INPUT, MOUSEINPUT, KEYBDINPUT
        self.tid, self.cls = tid, cls
        LRESULT = ctypes.c_ssize_t
        self.HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD),
                        ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("dwExtraInfo", ctypes.c_size_t)]

        self.MS = MSLLHOOKSTRUCT
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        user32.WindowFromPoint.restype = wintypes.HWND
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        self.cx = max(4, user32.GetSystemMetrics(68))  # SM_CXDRAG
        self.cy = max(4, user32.GetSystemMetrics(69))  # SM_CYDRAG
        self.cb = self.HOOKPROC(self.proc)
        self._explorer_pids: dict = {}

    # ---------------------------------------------------------------- hook plumbing
    def arm(self, old):
        import ctypes
        if old:
            self.u.UnhookWindowsHookEx(old)
        h = self.u.SetWindowsHookExW(14, self.cb, self.k.GetModuleHandleW(None), 0)  # WH_MOUSE_LL
        if not h:
            log(f"helper: mouse hook failed, error {ctypes.get_last_error()}")
        return h

    def _post(self, msg):
        self.u.PostThreadMessageW(self.tid, msg, 0, 0)

    def _at(self, x, y):
        from ctypes import wintypes
        hwnd = self.u.WindowFromPoint(wintypes.POINT(x, y))
        if not hwnd:
            return 0, "", 0, ""
        root = self.u.GetAncestor(hwnd, 2) or hwnd
        return hwnd, self.cls(hwnd), root, self.cls(root)

    def _is_explorer(self, hwnd) -> bool:
        """Does this window belong to explorer.exe? (cached per process id)"""
        import ctypes
        from ctypes import wintypes
        pid = wintypes.DWORD()
        self.u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pid = pid.value
        if pid not in self._explorer_pids:
            name = ""
            h = self.k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if h:
                buf = ctypes.create_unicode_buffer(520)
                size = wintypes.DWORD(520)
                if ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    name = os.path.basename(buf.value).lower()
                ctypes.windll.kernel32.CloseHandle(h)
            if len(self._explorer_pids) > 64:
                self._explorer_pids.clear()
            self._explorer_pids[pid] = name == "explorer.exe"
        return self._explorer_pids[pid]

    def _down(self, vk) -> bool:
        return bool(self.u.GetAsyncKeyState(vk) & 0x8000)

    def proc(self, n_code, w_param, l_param):  # noqa: C901 - one quick state machine
        import ctypes
        lp = self.loop
        try:
            if n_code != 0:
                return self.u.CallNextHookEx(None, n_code, w_param, l_param)
            ms = ctypes.cast(l_param, ctypes.POINTER(self.MS)).contents
            if ms.flags & LLMHF_INJECTED and ms.dwExtraInfo == MOUSE_TAG:
                return self.u.CallNextHookEx(None, n_code, w_param, l_param)
            x, y = ms.pt.x, ms.pt.y
            if w_param in (WM_LBUTTONDOWN, WM_RBUTTONDOWN):
                if lp.held is not None:
                    return self.u.CallNextHookEx(None, n_code, w_param, l_param)
                hwnd, c, root, rc = self._at(x, y)
                left = w_param == WM_LBUTTONDOWN
                if (left and lp.menus_on and c in dragdrop.MENU_CLASSES
                        and self.u.IsClipboardFormatAvailable(CF_HDROP) and self._is_explorer(hwnd)):
                    fg = self.u.GetForegroundWindow()
                    fg_root = self.u.GetAncestor(fg, 2) or fg if fg else 0
                    lp.held = {"kind": "click", "x": x, "y": y, "cls": c,
                               "root": int(fg_root or 0), "up": False}
                    self._post(WM_CLICK_CHECK)
                    return 1
                if not left and dragdrop.is_file_view(c, rc):
                    lp.last_rclick = (int(root), x, y, time.monotonic())
                if lp.drag_on and dragdrop.is_file_view(c, rc) and rc in integration.EXPLORER_CLASSES:
                    lp.press = {"left": left, "x": x, "y": y, "root": int(root),
                                "dragging": False, "paths": None}
                else:
                    lp.press = None
            elif w_param == WM_MOUSEMOVE:
                p = lp.press
                if p is not None and not p["dragging"] and (
                        abs(x - p["x"]) > self.cx or abs(y - p["y"]) > self.cy):
                    p["dragging"] = True
                    self._post(WM_DRAG_START)
            elif w_param in (WM_LBUTTONUP, WM_RBUTTONUP):
                left = w_param == WM_LBUTTONUP
                h = lp.held
                if h is not None and h["kind"] == "click" and left and not h["up"]:
                    h["up"] = True
                    return 1  # the click is on hold: hold its release too
                if left and time.monotonic() < lp.swallow_up:
                    lp.swallow_up = 0.0
                    return 1  # release of a Paste click SwiftCopy already handled
                p, lp.press = lp.press, None
                if (p is not None and p["dragging"] and p["left"] == left and p["paths"]
                        and h is None):
                    hwnd, c, root, rc = self._at(x, y)
                    if dragdrop.is_file_view(c, rc):
                        lp.held = {"kind": "drop", "left": left, "x": x, "y": y, "root": int(root),
                                   "paths": p["paths"], "ctrl": self._down(VK_CONTROL),
                                   "shift": self._down(VK_SHIFT), "alt": self._down(VK_MENU)}
                        self._post(WM_DROP_CHECK)
                        return 1  # Windows' drag waits while we decide
        except Exception:  # noqa: BLE001 - a hook must never raise
            pass
        return self.u.CallNextHookEx(None, n_code, w_param, l_param)

    # ---------------------------------------------------------------- input helpers
    def send_mouse(self, *flags):
        import ctypes
        arr = (self.INPUT * len(flags))()
        for i, f in enumerate(flags):
            arr[i].type = 0  # INPUT_MOUSE
            arr[i].u.mi = self.MI(0, 0, 0, f, 0, MOUSE_TAG)
        self.u.SendInput(len(flags), arr, ctypes.sizeof(self.INPUT))

    def send_key(self, vk):
        import ctypes
        arr = (self.INPUT * 2)()
        for i, f in enumerate((0, 2)):
            arr[i].type = 1
            arr[i].u.ki = self.KI(vk, 0, f, 0, integration.PASSTHROUGH_TAG)
        self.u.SendInput(2, arr, ctypes.sizeof(self.INPUT))

    def release(self, left: bool):
        self.send_mouse(0x0004 if left else 0x0010)  # MOUSEEVENTF_LEFTUP / RIGHTUP

    def cancel_drag(self, left: bool):
        """Esc while the button is still (as far as Windows knows) down cancels Windows'
        drag; then let go of the button."""
        self.send_key(0x1B)  # VK_ESCAPE
        time.sleep(0.03)
        self.release(left)

    # ---------------------------------------------------------------- the decisions
    def dispatch(self, msg):
        target = {WM_DRAG_START: self._fetch_selection, WM_DROP_CHECK: self._decide_drop,
                  WM_CLICK_CHECK: self._decide_click}[msg]
        threading.Thread(target=target, name="SwiftCopy-mouse", daemon=True).start()

    def _fetch_selection(self):
        p = self.loop.press
        if p is None:
            return
        paths = dragdrop.selected_paths(p["root"])
        if self.loop.press is p:
            p["paths"] = paths

    def _decide_drop(self):
        lp = self.loop
        h = lp.held
        if h is None:
            return
        try:
            paths = h["paths"]
            folder, detail = dragdrop.folder_under_point(h["root"], h["x"], h["y"])
            why = dragdrop.drop_refusal(paths, folder)
            if why or folder is None:
                lp.status_drag(f"drop left to Windows: {why or detail}")
                self.release(h["left"])
                return
            if h["left"]:
                op = dragdrop.drop_operation(h["ctrl"], h["shift"], h["alt"],
                                             dragdrop.same_volume(paths, folder))
                if op is None:
                    lp.status_drag("drop left to Windows: making shortcuts")
                    self.release(True)
                    return
                self.cancel_drag(True)
                self._hand_over(paths, folder, op == "move", detail)
            else:
                self.cancel_drag(False)
                choice = dragdrop.right_drag_menu(h["x"], h["y"])
                if choice in ("copy", "move"):
                    self._hand_over(paths, folder, choice == "move", detail)
                elif choice in ("win_copy", "win_move"):
                    dragdrop.windows_copy(paths, folder, move=choice == "win_move")
                elif choice == "shortcut":
                    dragdrop.make_shortcuts(paths, folder)
        except Exception as e:  # noqa: BLE001
            lp.status_drag(f"drop error {e!r} - left to Windows")
            try:
                self.release(h["left"])
            except Exception:  # noqa: BLE001
                pass
        finally:
            lp.held = None

    def _hand_over(self, paths, folder, move, detail):
        if send_to_app(self.loop.pipe, {"type": "explorer_paste", "paths": paths,
                                        "dest": folder, "move": move}):
            self.loop.status_drag(f"{len(paths)} item(s) dragged - SwiftCopy is "
                                  f"{'moving' if move else 'copying'} them into {folder} ({detail})")
        else:  # SwiftCopy didn't answer: do it the Windows way so nothing is lost
            dragdrop.windows_copy(paths, folder, move=move)

    def _decide_click(self):
        lp = self.loop
        h = lp.held
        if h is None:
            return
        handled = False
        try:
            if dragdrop.is_paste_element(dragdrop.chain_at(h["x"], h["y"])):
                paths, cut = read_clipboard_files()
                root = h["root"]
                rc = lp.last_rclick
                use_rc = (rc is not None and rc[0] == root and time.monotonic() - rc[3] < 60
                          and h["cls"] != "Microsoft.UI.Content.DesktopChildSiteBridge"
                          and h["cls"] != "NetUIHWND")  # command bar / ribbon: no right-click
                folder, detail = dragdrop.paste_target(root, (rc[1], rc[2]) if use_rc else None)
                if paths and folder:
                    handled = True
                    if h["cls"] not in ("Microsoft.UI.Content.DesktopChildSiteBridge", "NetUIHWND"):
                        self.send_key(0x1B)  # close the menu
                    if not h["up"]:
                        lp.swallow_up = time.monotonic() + 2
                    if send_to_app(lp.pipe, {"type": "explorer_paste", "paths": paths,
                                             "dest": folder, "move": cut}):
                        lp.status(f"Paste click: {len(paths)} item(s) "
                                  f"{'moved' if cut else 'copied'} into {folder} ({detail})")
                        if cut:
                            clear_clipboard()
                    else:
                        handled = False
                        lp.swallow_up = 0.0
                else:
                    lp.status(f"Paste click left to Windows ({detail})")
        except Exception as e:  # noqa: BLE001
            lp.status(f"Paste click check failed ({e!r}) - left to Windows")
        finally:
            if not handled:
                if h["up"]:
                    self.send_mouse(0x0002, 0x0004)  # replay the whole click
                else:
                    self.send_mouse(0x0002)          # replay the press; the release follows
            lp.held = None


def check_blocked() -> str:
    """Why Windows would drop our check press right now ('' if it should arrive)."""
    import ctypes
    from ctypes import wintypes
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        desk = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
        if not desk:
            return "screen locked or remote session disconnected"
        user32.CloseDesktop(desk)
        user32.GetForegroundWindow.restype = wintypes.HWND
        fg = user32.GetForegroundWindow()
        if not fg:
            return "no window in front"
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
        if pid.value and _is_elevated(kernel32, advapi32, pid.value) and \
                not _is_elevated(kernel32, advapi32, os.getpid()):
            return "an administrator window is in front"
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _is_elevated(kernel32, advapi32, pid: int) -> bool:
    import ctypes
    from ctypes import wintypes
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                             wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.get_last_error() == 5  # access denied: a protected/admin process
    try:
        tok = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(h, 0x0008, ctypes.byref(tok)):  # TOKEN_QUERY
            return False
        try:
            elev = wintypes.DWORD()
            size = wintypes.DWORD()
            ok = advapi32.GetTokenInformation(tok, 20, ctypes.byref(elev), 4, ctypes.byref(size))  # TokenElevation
            return bool(ok and elev.value)
        finally:
            kernel32.CloseHandle(tok)
    finally:
        kernel32.CloseHandle(h)


def keep_responsive(kernel32) -> None:
    """Stop Windows 11 putting this windowless background process into efficiency mode
    (EcoQoS), which delays it enough for Windows to drop the keyboard hook, and run it at
    high priority so it always answers a key press in time."""
    import ctypes
    from ctypes import wintypes

    class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
        _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG),
                    ("StateMask", wintypes.ULONG)]

    try:
        proc = kernel32.GetCurrentProcess()
        state = PROCESS_POWER_THROTTLING_STATE(1, 0x1 | 0x4, 0)  # EXECUTION_SPEED | IGNORE_TIMER_RESOLUTION: off
        kernel32.SetProcessInformation(proc, 4, ctypes.byref(state), ctypes.sizeof(state))  # ProcessPowerThrottling
        kernel32.SetPriorityClass(proc, 0x80)  # HIGH_PRIORITY_CLASS
        kernel32.SetThreadPriority(kernel32.GetCurrentThread(), 15)  # THREAD_PRIORITY_TIME_CRITICAL
    except Exception as e:  # noqa: BLE001
        log(f"helper: couldn't raise priority: {e!r}")


def single_helper():
    """Only one helper may watch Ctrl+V. Returns a mutex handle to keep, or None if one is already running."""
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, "Local\\SwiftCopy-CtrlV-helper")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        return None
    return handle


def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--hook-helper", action="store_true")
    p.add_argument("--parent", type=int, default=0)
    p.add_argument("--pipe", required=True)
    p.add_argument("--drag", default="on")
    p.add_argument("--menus", default="on")
    args = p.parse_args(sys.argv[1:] if argv is None else argv)
    if not integration.IS_WIN:
        return 1
    mutex = single_helper()
    if mutex is None:
        log("helper: another SwiftCopy helper is already watching Ctrl+V - this one isn't needed")
        return 3
    try:
        import pythoncom
        pythoncom.CoInitialize()
    except Exception:  # noqa: BLE001
        pass
    set_dpi_aware()
    loop = HookLoop(args.pipe, args.parent)
    loop.drag_on = args.drag != "off"
    loop.menus_on = args.menus != "off"
    return loop.run()


def set_dpi_aware() -> None:
    """Mouse positions from the hook and UI Automation must use the same (real pixel)
    coordinates on scaled / multi-monitor screens."""
    import ctypes
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main())
