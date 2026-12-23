"""Network-share helpers: shared folders (\\\\server\\share), mapped drive letters, network
errors, and Windows' own fast copy routine (CopyFileExW).

Everything here is safe to import on any OS: on Linux/macOS the Windows-only parts report
"not available" and the engine falls back to its own copy loop.
"""
from __future__ import annotations

import errno
import os
import re
import threading
import time
from typing import Callable, Optional

IS_WIN = os.name == "nt"

# Windows error codes that mean "the network / share went away" (not "you aren't allowed").
NETWORK_WINERRORS = {
    51,    # ERROR_REM_NOT_LIST - remote computer not available
    53,    # ERROR_BAD_NETPATH - network path not found
    54,    # ERROR_NETWORK_BUSY
    55,    # ERROR_DEV_NOT_EXIST - network resource no longer available
    58,    # ERROR_BAD_NET_RESP
    59,    # ERROR_UNEXP_NET_ERR
    64,    # ERROR_NETNAME_DELETED - "the specified network name is no longer available"
    67,    # ERROR_BAD_NET_NAME
    121,   # ERROR_SEM_TIMEOUT - SMB time-out
    1222,  # ERROR_NO_NETWORK
    1231,  # ERROR_NETWORK_UNREACHABLE
    1232,  # ERROR_HOST_UNREACHABLE
    1236,  # ERROR_CONNECTION_ABORTED
    2250,  # ERROR_NOT_CONNECTED
}
NETWORK_ERRNOS = {
    getattr(errno, n) for n in ("ENETDOWN", "ENETUNREACH", "EHOSTUNREACH", "EHOSTDOWN",
                                "ECONNRESET", "ECONNABORTED", "ETIMEDOUT", "ENOTCONN", "ESTALE")
    if hasattr(errno, n)
}
NOT_SAME_DEVICE_WINERRORS = {17}  # ERROR_NOT_SAME_DEVICE: rename across drives/shares
SHARING_WINERRORS = {32, 33}      # file in use (antivirus, indexer...) - usually brief


# ----------------------------------------------------------------------------- paths
def plain(path: str) -> str:
    """Drop the \\\\?\\ long-path prefix: '\\\\?\\UNC\\srv\\sh\\x' -> '\\\\srv\\sh\\x'."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def unc_parts(path: str) -> Optional[tuple[str, str]]:
    """('server', 'share') for a \\\\server\\share\\... path, else None."""
    p = plain(path).replace("/", "\\")
    if not p.startswith("\\\\") or p.startswith("\\\\.\\"):
        return None
    bits = p[2:].split("\\")
    if len(bits) < 2 or not bits[0] or not bits[1]:
        return None
    return bits[0], bits[1]


def is_unc_server_only(path: str) -> bool:
    """'\\\\SERVER' or '\\\\SERVER\\' - the list of shares, not a folder you can paste into."""
    p = plain(path).replace("/", "\\").rstrip("\\")
    return p.startswith("\\\\") and not p.startswith("\\\\.") and "\\" not in p[2:] and len(p) > 2


def _drive(path: str) -> str:
    p = plain(path)
    return p[0].upper() if len(p) >= 2 and p[1] == ":" and p[0].isalpha() else ""


_drive_cache: dict = {}


def _drive_is_remote(letter: str) -> bool:
    if not IS_WIN or not letter:
        return False
    hit = _drive_cache.get(letter)
    now = time.monotonic()
    if hit and now - hit[1] < 30:
        return hit[0]
    import ctypes
    remote = ctypes.windll.kernel32.GetDriveTypeW(f"{letter}:\\") == 4  # DRIVE_REMOTE
    _drive_cache[letter] = (remote, now)
    return remote


def mapped_target(letter: str) -> Optional[str]:
    """'\\\\server\\share' behind a mapped drive letter, or None."""
    if not IS_WIN or not letter:
        return None
    import ctypes
    from ctypes import wintypes
    buf = ctypes.create_unicode_buffer(1024)
    size = wintypes.DWORD(len(buf))
    try:
        if ctypes.windll.mpr.WNetGetConnectionW(f"{letter}:", buf, ctypes.byref(size)) == 0:
            return buf.value or None
    except Exception:  # noqa: BLE001
        pass
    # Saved ("reconnect at sign-in") mappings - also readable when this process can't see
    # the drive letter itself (e.g. it runs elevated while the drive was mapped normally).
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"Network\\{letter}") as k:
            return str(winreg.QueryValueEx(k, "RemotePath")[0]) or None
    except Exception:  # noqa: BLE001
        return None


def is_network(path: str) -> bool:
    return unc_parts(path) is not None or _drive_is_remote(_drive(path))


def server_of(path: str) -> Optional[str]:
    """Lower-case name of the computer that holds this path (None for local disks)."""
    parts = unc_parts(path)
    if parts:
        return parts[0].lower()
    letter = _drive(path)
    if letter and _drive_is_remote(letter):
        target = mapped_target(letter)
        parts = unc_parts(target) if target else None
        return parts[0].lower() if parts else f"drive {letter}"
    return None


def same_server(a: str, b: str) -> bool:
    sa, sb = server_of(a), server_of(b)
    return sa is not None and sa == sb


def share_root(path: str) -> str:
    """'\\\\srv\\share' for UNC paths, 'Z:\\' for drive letters, else the path itself."""
    parts = unc_parts(path)
    if parts:
        return f"\\\\{parts[0]}\\{parts[1]}"
    letter = _drive(path)
    return f"{letter}:\\" if letter else path


def resolve(path: str) -> str:
    """Make a path this process can open: a mapped drive letter it can't see (elevated /
    different session) is swapped for the \\\\server\\share it points to."""
    if not IS_WIN or not path:
        return path
    letter = _drive(path)
    if not letter:
        return path
    try:
        if os.path.exists(f"{letter}:\\"):
            return path
    except OSError:
        pass
    target = mapped_target(letter)
    if not target:
        return path
    rest = plain(path)[2:].lstrip("\\/")
    return os.path.join(target, rest) if rest else target


def reachable(path: str, timeout: float = 3.0) -> Optional[bool]:
    """Is this folder there? None when the answer didn't come in time (a slow or dead
    share can make Windows think for 20+ seconds)."""
    box: list = []

    def look():
        try:
            box.append(os.path.isdir(path))
        except OSError:
            box.append(False)

    t = threading.Thread(target=look, daemon=True)
    t.start()
    t.join(timeout)
    return box[0] if box else None


# ----------------------------------------------------------------------------- errors
def is_network_error(exc: BaseException) -> bool:
    if not isinstance(exc, OSError):
        return False
    if getattr(exc, "winerror", None) in NETWORK_WINERRORS:
        return True
    return exc.errno in NETWORK_ERRNOS


def is_not_same_device(exc: BaseException) -> bool:
    return isinstance(exc, OSError) and (
        getattr(exc, "winerror", None) in NOT_SAME_DEVICE_WINERRORS or exc.errno == errno.EXDEV)


def is_sharing_violation(exc: BaseException) -> bool:
    return isinstance(exc, OSError) and getattr(exc, "winerror", None) in SHARING_WINERRORS


# ------------------------------------------------------------- Explorer folder addresses
_GUID = re.compile(r"^::\{[0-9A-Fa-f-]{36}\}$")


def folder_from_shell(path: str, url: str = "") -> str:
    """Turn what Explorer reports for a folder into a normal path.

    Network folders sometimes come back as '::{GUID}\\SERVER\\Share\\Folder' (opened
    through "Network") or only as a 'file://SERVER/Share/Folder' address."""
    p = (path or "").strip()
    if p.startswith("::"):
        bits = p.split("\\")
        while bits and _GUID.match(bits[0]):
            bits.pop(0)
        if len(bits) >= 2 and bits[0] and ":" not in bits[0]:
            p = "\\\\" + "\\".join(bits)
        else:
            p = ""
    if not p and url.lower().startswith("file:"):
        from urllib.parse import unquote, urlparse
        u = urlparse(url)
        rest = unquote(u.path).replace("/", "\\")
        if u.netloc:                                  # file://server/share/dir
            p = "\\\\" + u.netloc + rest
        elif re.match(r"^\\[A-Za-z]:", rest):         # file:///C:/dir
            p = rest[1:]
        elif rest.startswith("\\\\"):                 # file:////server/share
            p = rest
    if not p:
        return ""
    p = p.rstrip("\\")
    return p + "\\" if re.match(r"^[A-Za-z]:$", p) else p


# ------------------------------------------------------------------ native fast copy
COPY_FILE_ALLOW_DECRYPTED_DESTINATION = 0x8
COPY_FILE_NO_BUFFERING = 0x1000
COPY_FILE_REQUEST_COMPRESSED_TRAFFIC = 0x10000000
ERROR_REQUEST_ABORTED = 1235
ERROR_INVALID_PARAMETER = 87
NO_BUFFERING_MIN = 256 * 1024 * 1024  # unbuffered I/O only pays off for big files

_native = None
_compression_ok = True


def native_available() -> bool:
    return _setup_native() is not None


def _setup_native():
    global _native
    if _native is not None or not IS_WIN:
        return _native or None
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        progress = ctypes.WINFUNCTYPE(
            wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_longlong,
            ctypes.c_longlong, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
            wintypes.HANDLE, wintypes.LPVOID)
        fn = k32.CopyFileExW
        fn.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, progress, wintypes.LPVOID,
                       ctypes.POINTER(wintypes.BOOL), wintypes.DWORD]
        fn.restype = wintypes.BOOL
        _native = (fn, progress)
    except Exception:  # noqa: BLE001
        _native = False
    return _native or None


def native_copy(src: str, dst: str, on_progress: Callable[[int], None], *,
                size: int = 0, network: bool = False) -> None:
    """Copy one file with Windows' own engine (the one Explorer uses).

    - Copies between folders on the same server are done by the server itself
      (SMB server-side copy): the data never crosses the network.
    - `on_progress(total_bytes_copied)` is called as it goes; if it raises, the copy is
      stopped, the half-written file is removed by Windows and the exception re-raised.
    Raises OSError on failure.
    """
    global _compression_ok
    setup = _setup_native()
    if setup is None:
        raise OSError(errno.ENOSYS, "Windows copy engine not available")
    import ctypes
    fn, progress_type = setup
    raised: list = []

    def cb(total, done, _ss, _sd, _n, _reason, _hs, _hd, _data):
        try:
            on_progress(int(done))
            return 0          # PROGRESS_CONTINUE
        except BaseException as e:  # noqa: BLE001 - must never leave the callback
            raised.append(e)
            return 1          # PROGRESS_CANCEL: Windows stops and deletes the copy

    callback = progress_type(cb)
    flags = COPY_FILE_ALLOW_DECRYPTED_DESTINATION
    if size >= NO_BUFFERING_MIN:
        flags |= COPY_FILE_NO_BUFFERING
    if network and _compression_ok:
        flags |= COPY_FILE_REQUEST_COMPRESSED_TRAFFIC
    ok = fn(src, dst, callback, None, None, flags)
    if not ok:
        err = ctypes.get_last_error()
        if raised:
            raise raised[0]
        if err == ERROR_INVALID_PARAMETER and flags & COPY_FILE_REQUEST_COMPRESSED_TRAFFIC:
            _compression_ok = False   # older Windows: no SMB compression - copy without it
            return native_copy(src, dst, on_progress, size=size, network=network)
        raise ctypes.WinError(err)
    if raised:  # the callback failed on the very last report - honour it anyway
        try:
            os.remove(dst)
        except OSError:
            pass
        raise raised[0]


# ------------------------------------------------ reading a copy back from the disk
class UnbufferedReader:
    """Read a file straight from the disk (FILE_FLAG_NO_BUFFERING), never from Windows'
    memory cache - so verifying a copy checks what really landed on the disk.
    Falls back to a normal read on other systems or if Windows refuses."""

    CHUNK = 4 * 1024 * 1024  # multiple of any sector size

    def __init__(self, path: str):
        self.path = path
        self._h = None
        self._f = None
        if IS_WIN:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateFileW.restype = wintypes.HANDLE
            k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                        wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                        wintypes.HANDLE]
            k32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                     ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
            k32.VirtualAlloc.restype = wintypes.LPVOID
            k32.VirtualAlloc.argtypes = [wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD,
                                         wintypes.DWORD]
            k32.VirtualFree.argtypes = [wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD]
            self._k32 = k32
            GENERIC_READ, SHARE_RW, OPEN_EXISTING = 0x80000000, 0x3, 3
            NO_BUFFERING, SEQUENTIAL = 0x20000000, 0x08000000
            h = k32.CreateFileW(path, GENERIC_READ, SHARE_RW, None, OPEN_EXISTING,
                                NO_BUFFERING | SEQUENTIAL, None)
            if h and h != wintypes.HANDLE(-1).value:
                self._h = h
        if self._h is None:
            self._f = open(path, "rb", buffering=0)  # noqa: SIM115
        self.unbuffered = self._h is not None
        self.size = os.path.getsize(path)
        self.pos = 0

    def new_buffer(self):
        """A buffer the right shape for read_into (page-aligned when unbuffered)."""
        if self._h is None:
            return memoryview(bytearray(self.CHUNK))
        import ctypes
        addr = self._k32.VirtualAlloc(None, self.CHUNK, 0x3000, 0x04)  # COMMIT|RESERVE, RW
        if not addr:
            raise MemoryError("no memory for the verify buffer")
        arr = (ctypes.c_char * self.CHUNK).from_address(addr)
        arr._swc_addr = addr  # freed in free_buffer
        return arr

    def free_buffer(self, buf) -> None:
        addr = getattr(buf, "_swc_addr", None)
        if addr:
            self._k32.VirtualFree(addr, 0, 0x8000)  # MEM_RELEASE

    def read_into(self, buf) -> int:
        if self.pos >= self.size:
            return 0  # don't ask past the end: unaligned reads there fail on some shares
        if self._h is None:
            n = self._f.readinto(buf)
            self.pos += n
            return n
        import ctypes
        from ctypes import wintypes
        got = wintypes.DWORD(0)
        if not self._k32.ReadFile(self._h, ctypes.addressof(buf), self.CHUNK, ctypes.byref(got), None):
            err = ctypes.get_last_error()
            if err == 38:  # ERROR_HANDLE_EOF
                return 0
            raise ctypes.WinError(err)
        self.pos += got.value
        return got.value

    def close(self) -> None:
        if self._h is not None:
            self._k32.CloseHandle(wintypes_handle(self._h))  # noqa
            self._h = None
        if self._f is not None:
            self._f.close()
            self._f = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def wintypes_handle(h):
    from ctypes import wintypes
    return wintypes.HANDLE(h)
