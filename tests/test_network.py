"""Shared folders / network behaviour: resume after a drop, waiting for a share, many
small files at once, renames across shares, and the path helpers."""
import builtins
import errno
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from swiftcopy import engine as eng  # noqa: E402
from swiftcopy import netpath  # noqa: E402
from swiftcopy.engine import Collision, CopyEngine, ErrorAction, Settings, Status  # noqa: E402


def write(path, data=b"hello"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


class WinErr(OSError):
    def __init__(self, code):
        super().__init__(None, "net error")
        self.winerror = code


# ------------------------------------------------------------------------- path helpers
def test_unc_helpers():
    assert netpath.unc_parts(r"\\SERVER\Vault\Movies\a.mkv") == ("SERVER", "Vault")
    assert netpath.unc_parts(r"\\?\UNC\SERVER\Vault\x") == ("SERVER", "Vault")
    assert netpath.unc_parts(r"\\SERVER") is None
    assert netpath.unc_parts(r"C:\x") is None
    assert netpath.unc_parts(r"\\.\pipe\x") is None
    assert netpath.is_unc_server_only(r"\\SERVER")
    assert netpath.is_unc_server_only("\\\\SERVER\\")
    assert not netpath.is_unc_server_only(r"\\SERVER\Vault")
    assert netpath.share_root(r"\\SERVER\Vault\Movies") == r"\\SERVER\Vault"
    assert netpath.share_root(r"Z:\Movies") == "Z:\\"
    assert netpath.plain(r"\\?\UNC\srv\sh\f") == r"\\srv\sh\f"
    assert netpath.is_network(r"\\SERVER\Vault\x")
    assert netpath.server_of(r"\\YasmanyServer\Vault\x") == "yasmanyserver"
    assert netpath.same_server(r"\\srv\a\x", r"\\SRV\b\y")
    assert not netpath.same_server(r"\\srv\a\x", r"\\other\a\y")


def test_folder_from_shell():
    f = netpath.folder_from_shell
    assert f(r"\\SERVER\Vault\Movies") == r"\\SERVER\Vault\Movies"
    assert f(r"::{F02C1A0D-BE21-4350-88B0-7367FC96EF3C}\SERVER\Vault\Movies") == r"\\SERVER\Vault\Movies"
    assert f("", "file://SERVER/Vault/My%20Movies") == r"\\SERVER\Vault\My Movies"
    assert f("", "file:///C:/Users/me/Desktop") == r"C:\Users\me\Desktop"
    assert f("::{20D04FE0-3AEA-1069-A2D8-08002B30309D}") == ""  # This PC
    assert f("D:\\") == "D:\\"
    assert f("") == ""


def test_network_error_detection():
    assert netpath.is_network_error(WinErr(64))
    assert netpath.is_network_error(WinErr(53))
    assert not netpath.is_network_error(WinErr(5))  # access denied is not a network drop
    assert netpath.is_network_error(ConnectionResetError(errno.ECONNRESET, "reset"))
    assert not netpath.is_network_error(PermissionError(13, "denied"))
    assert netpath.is_not_same_device(OSError(errno.EXDEV, "cross-device"))
    assert netpath.is_not_same_device(WinErr(17))


# ------------------------------------------------------------------- resume after a drop
class DroppingFile:
    """A .swcpart file that loses its 'network connection' once after `fail_after` bytes."""
    state = {"written": 0, "failed": False, "fail_after": 0}

    def __init__(self, f):
        self.f = f

    def write(self, b):
        st = DroppingFile.state
        if not st["failed"] and st["written"] >= st["fail_after"]:
            st["failed"] = True
            raise ConnectionResetError(errno.ECONNRESET, "The specified network name is no longer available")
        n = self.f.write(b)
        st["written"] += n
        return n

    def __getattr__(self, name):
        return getattr(self.f, name)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.f.close()


@pytest.fixture
def fake_network(monkeypatch, tmp_path):
    """Pretend everything under tmp_path/net is on a network share."""
    net = str(tmp_path / "net")
    monkeypatch.setattr(netpath, "is_network", lambda p: str(p).startswith(net))
    monkeypatch.setattr(netpath, "share_root", lambda p: net)
    monkeypatch.setattr(netpath, "same_server", lambda a, b: False)
    monkeypatch.setattr(eng, "NET_POLL_S", 0.05)
    monkeypatch.setattr(eng, "NET_SETTLE_S", 0.01)
    monkeypatch.setattr(eng, "RESUME_MIN", 1024 * 1024)
    monkeypatch.setattr(eng, "NET_BUFFER", 1024 * 1024)
    return net


def test_big_network_copy_resumes_after_drop(tmp_path, monkeypatch, fake_network):
    data = os.urandom(12 * 1024 * 1024)
    src = write(str(tmp_path / "local" / "movie.mkv"), data)
    DroppingFile.state.update(written=0, failed=False, fail_after=6 * 1024 * 1024)
    real_open = builtins.open

    def opener(path, mode="r", *a, **k):
        f = real_open(path, mode, *a, **k)
        return DroppingFile(f) if str(path).endswith(".swcpart") else f

    monkeypatch.setattr(builtins, "open", opener)
    monkeypatch.setattr(netpath, "reachable", lambda p, timeout=3.0: True)
    e = CopyEngine(Settings(network_wait_s=5))
    e.add_job([src], os.path.join(fake_network, "Movies"))
    assert e.wait(30)
    monkeypatch.setattr(builtins, "open", real_open)
    out = os.path.join(fake_network, "Movies", "movie.mkv")
    assert e.items[0].status == Status.DONE, e.items[0].error
    with open(out, "rb") as f:
        assert f.read() == data
    assert DroppingFile.state["failed"]
    # It continued from where it stopped instead of starting over.
    assert DroppingFile.state["written"] < len(data) + 2 * 1024 * 1024
    assert not [n for n in os.listdir(os.path.dirname(out)) if n.endswith(".swcpart")]


def test_waits_for_share_to_come_back(tmp_path, monkeypatch, fake_network):
    src = write(str(tmp_path / "local" / "a.txt"), b"data")
    calls = {"n": 0}
    states = []

    def flaky_reachable(p, timeout=3.0):
        calls["n"] += 1
        return calls["n"] > 6  # down for a while, then back

    monkeypatch.setattr(netpath, "reachable", flaky_reachable)
    real_open = builtins.open
    dropped = {"done": False}

    def opener(path, mode="r", *a, **k):
        if str(path).endswith(".swcpart") and not dropped["done"]:
            dropped["done"] = True
            raise WinErr(64)
        return real_open(path, mode, *a, **k)

    monkeypatch.setattr(builtins, "open", opener)
    e = CopyEngine(Settings(network_wait_s=10, fast_engine=False, parallel_small=False))
    e.add_job([src], fake_network)
    while e.is_running:
        states.append(e.snapshot()["state"])
        time.sleep(0.01)
    monkeypatch.setattr(builtins, "open", real_open)
    assert "Waiting for network" in states
    assert e.items[0].status == Status.DONE
    assert open(os.path.join(fake_network, "a.txt"), "rb").read() == b"data"


def test_gives_up_when_share_stays_away(tmp_path, monkeypatch, fake_network):
    src = write(str(tmp_path / "local" / "a.txt"), b"data")
    monkeypatch.setattr(netpath, "reachable", lambda p, timeout=3.0: False)
    real_open = builtins.open

    def opener(path, mode="r", *a, **k):
        if str(path).endswith(".swcpart"):
            raise WinErr(64)
        return real_open(path, mode, *a, **k)

    monkeypatch.setattr(builtins, "open", opener)
    e = CopyEngine(Settings(network_wait_s=1, fast_engine=False, on_error=ErrorAction.SKIP))
    e.add_job([src], fake_network)
    assert e.wait(30)
    monkeypatch.setattr(builtins, "open", real_open)
    assert e.items[0].status == Status.ERROR


# ------------------------------------------------------------------ many small files
def test_many_small_files_copied_in_parallel(tmp_path):
    src = tmp_path / "photos"
    expect = {}
    for i in range(300):
        data = os.urandom(i * 37 % 5000 + 1)
        write(str(src / f"d{i % 7}" / f"p{i}.jpg"), data)
        expect[f"d{i % 7}/p{i}.jpg"] = data
    write(str(src / "big.bin"), os.urandom(3 * 1024 * 1024))  # breaks a batch in the middle
    e = CopyEngine()
    e.add_job([str(src)], str(tmp_path / "out"))
    assert e.wait(60)
    assert all(i.status == Status.DONE for i in e.items), [i.error for i in e.items if i.error]
    for rel, data in expect.items():
        assert (tmp_path / "out" / "photos" / rel).read_bytes() == data
    snap = e.snapshot()
    assert snap["files_done"] == snap["files_total"] == 301
    assert snap["done_bytes"] == snap["total_bytes"]
    assert not list((tmp_path / "out").rglob("*.swcpart"))


def test_small_files_that_already_exist_follow_the_rules(tmp_path):
    src = tmp_path / "s"
    for i in range(20):
        write(str(src / f"f{i}.txt"), b"NEW")
    for i in range(0, 20, 2):
        write(str(tmp_path / "d" / "s" / f"f{i}.txt"), b"OLD")
    e = CopyEngine(Settings(collision=Collision.SKIP))
    e.add_job([str(src)], str(tmp_path / "d"))
    assert e.wait(30)
    for i in range(20):
        got = (tmp_path / "d" / "s" / f"f{i}.txt").read_bytes()
        assert got == (b"OLD" if i % 2 == 0 else b"NEW")
    st = {it.status for it in e.items if not it.is_dir}
    assert st <= {Status.DONE, Status.SKIPPED}


def test_cancel_during_small_files(tmp_path):
    src = tmp_path / "s"
    for i in range(2000):
        write(str(src / f"f{i}.txt"), b"x" * 2000)
    e = CopyEngine()
    e.add_job([str(src)], str(tmp_path / "d"))
    time.sleep(0.05)
    e.cancel_all()
    assert e.wait(30)
    assert not list((tmp_path / "d").rglob("*.swcpart"))
    assert all(i.status in (Status.DONE, Status.CANCELLED, Status.SKIPPED) for i in e.items)


# --------------------------------------------------------------- move across shares
def test_move_falls_back_to_copy_when_rename_crosses_shares(tmp_path, monkeypatch):
    src = write(str(tmp_path / "s" / "f.txt"), b"payload")
    real_replace = os.replace

    def replace(a, b):
        if os.path.abspath(a) == os.path.abspath(src):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(a, b)

    monkeypatch.setattr(os, "replace", replace)
    e = CopyEngine(Settings(fast_engine=False))
    e.add_job([src], str(tmp_path / "d"), move=True)
    assert e.wait(30)
    assert e.items[0].status == Status.DONE, e.items[0].error
    assert (tmp_path / "d" / "f.txt").read_bytes() == b"payload"
    assert not os.path.exists(src)


# ------------------------------------------------------------ Ctrl+V: which folder?
def test_classify_explorer_folder(tmp_path, monkeypatch):
    from swiftcopy import integration as i
    assert i.classify_folder("Docs", str(tmp_path))[1] == i.FOLDER_OK
    assert i.classify_folder("SERVER", r"\\SERVER")[1] == i.NOT_A_FOLDER       # list of shares
    assert i.classify_folder("This PC", "::{20D04FE0-3AEA-1069-A2D8-08002B30309D}")[1] == i.NOT_A_FOLDER
    # A share opened through "Network": Explorer reports a ::{GUID}\SERVER\Share path.
    monkeypatch.setattr(netpath, "reachable", lambda p, timeout=3.0: True)
    folder, result, _ = i.classify_folder(
        "Vault", r"::{F02C1A0D-BE21-4350-88B0-7367FC96EF3C}\YASMANYSERVER\ServerVault")
    assert result == i.FOLDER_OK and folder == r"\\YASMANYSERVER\ServerVault"
    # A slow server: still SwiftCopy's job (it waits for the share itself).
    monkeypatch.setattr(netpath, "reachable", lambda p, timeout=3.0: None)
    assert i.classify_folder("Movies", "", "file://SRV/Media/Movies")[0] == r"\\SRV\Media\Movies"
    # Gone for real: hand the paste back to Windows, which shows its own message.
    monkeypatch.setattr(netpath, "reachable", lambda p, timeout=3.0: False)
    assert i.classify_folder("Movies", r"\\SRV\Media\Movies")[1] == i.NOT_A_FOLDER


# ------------------------------------------------- fast engine refuses -> plain copy
def test_fast_engine_refusal_falls_back_to_plain_copy(tmp_path, monkeypatch):
    src = write(str(tmp_path / "s" / "old.doc"), b"doc" * 1000)
    monkeypatch.setattr(netpath, "native_available", lambda: True)

    def refuse(*a, **k):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(netpath, "native_copy", refuse)
    lines = []
    e = CopyEngine(Settings(verify=False))  # with verify on, SwiftCopy's own copy is used anyway
    e.log = lines.append
    e.add_job([src], str(tmp_path / "d"))
    assert e.wait(30)
    assert e.items[0].status == Status.DONE, e.items[0].error
    assert (tmp_path / "d" / "old.doc").read_bytes() == b"doc" * 1000
    assert any("trying the plain copy" in ln for ln in lines)


def test_errors_are_logged_with_code(tmp_path, monkeypatch):
    src = write(str(tmp_path / "s" / "f.txt"))
    real_open = builtins.open

    def opener(path, mode="r", *a, **k):
        if str(path).endswith(".swcpart"):
            raise PermissionError(13, "Access is denied", str(path))
        return real_open(path, mode, *a, **k)

    monkeypatch.setattr(builtins, "open", opener)
    lines = []
    e = CopyEngine(Settings(fast_engine=False, on_error=ErrorAction.SKIP))
    e.log = lines.append
    e.add_job([src], str(tmp_path / "d"))
    assert e.wait(30)
    monkeypatch.setattr(builtins, "open", real_open)
    assert any("Access is denied" in ln and "f.txt" in ln for ln in lines)


# ------------------------------------------------------------------ verification
def test_verify_is_on_by_default_and_reads_copy_from_disk(tmp_path, monkeypatch):
    assert Settings().verify
    src = write(str(tmp_path / "s" / "a.bin"), os.urandom(3 * 1024 * 1024))
    reads = []
    real = netpath.UnbufferedReader

    class Spy(real):
        def __init__(self, path):
            reads.append(path)
            super().__init__(path)

    monkeypatch.setattr(netpath, "UnbufferedReader", Spy)
    e = CopyEngine()
    e.add_job([src], str(tmp_path / "d"))
    assert e.wait(30)
    assert e.items[0].status == Status.DONE
    assert len(reads) == 1 and reads[0].endswith(".swcpart")  # only the copy is read back


def test_verify_catches_a_bad_copy(tmp_path, monkeypatch):
    src = write(str(tmp_path / "s" / "a.bin"), os.urandom(500_000))
    monkeypatch.setattr(CopyEngine, "_hash_from_disk", lambda self, p: b"not the same")
    e = CopyEngine(Settings(on_error=ErrorAction.SKIP))
    e.add_job([src], str(tmp_path / "d"))
    assert e.wait(30)
    assert e.items[0].status == Status.ERROR
    assert "Verification failed" in e.items[0].error
    assert not (tmp_path / "d" / "a.bin").exists()
    assert not list((tmp_path / "d").glob("*.swcpart"))


def test_move_on_same_drive_is_still_a_rename_with_verify(tmp_path, monkeypatch):
    src = write(str(tmp_path / "s" / "big.bin"), os.urandom(2_000_000))
    called = []
    monkeypatch.setattr(CopyEngine, "_hash_from_disk", lambda self, p: called.append(p) or b"")
    e = CopyEngine()
    e.add_job([src], str(tmp_path / "d"), move=True)
    assert e.wait(30)
    assert e.items[0].status == Status.DONE
    assert not called and not os.path.exists(src)
