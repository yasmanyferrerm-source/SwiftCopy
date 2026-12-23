"""Windows-only: Windows' copy engine and real shared-folder (\\\\localhost\\C$) copies."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows only")

from swiftcopy import netpath  # noqa: E402
from swiftcopy.engine import CopyEngine, ErrorAction, Settings, Status  # noqa: E402


def as_unc(path) -> str:
    """C:\\x\\y -> \\\\localhost\\C$\\x\\y (the drive's admin share)."""
    p = os.path.abspath(str(path))
    return f"\\\\localhost\\{p[0]}$" + p[2:]


@pytest.fixture
def share(tmp_path):
    unc = as_unc(tmp_path)
    if not netpath.reachable(unc, 10):
        pytest.skip("admin share \\\\localhost\\C$ not available here")
    return unc


def test_native_copy_and_progress(tmp_path):
    assert netpath.native_available()
    data = os.urandom(5 * 1024 * 1024)
    src = tmp_path / "a.bin"
    src.write_bytes(data)
    seen = []
    netpath.native_copy(str(src), str(tmp_path / "b.bin"), seen.append, size=len(data))
    assert (tmp_path / "b.bin").read_bytes() == data
    assert seen and seen[-1] == len(data)


def test_native_copy_stopped_by_callback(tmp_path):
    src = tmp_path / "a.bin"
    src.write_bytes(os.urandom(8 * 1024 * 1024))

    class Stop(Exception):
        pass

    def progress(done):
        if done:
            raise Stop()

    with pytest.raises(Stop):
        netpath.native_copy(str(src), str(tmp_path / "b.bin"), progress, size=8 * 1024 * 1024)
    assert not (tmp_path / "b.bin").exists()


def test_unc_helpers_on_real_share(share):
    assert netpath.is_network(share)
    assert netpath.server_of(share) == "localhost"
    assert netpath.share_root(share).lower().startswith("\\\\localhost\\")


def test_copy_to_and_from_shared_folder(tmp_path, share):
    src = tmp_path / "local"
    files = {}
    for i in range(150):  # small files -> copied several at a time
        data = os.urandom(i * 11 + 1)
        (src / f"d{i % 5}").mkdir(parents=True, exist_ok=True)
        (src / f"d{i % 5}" / f"f{i}.txt").write_bytes(data)
        files[f"d{i % 5}/f{i}.txt"] = data
    big = os.urandom(70 * 1024 * 1024)  # over RESUME_MIN
    (src / "big.bin").write_bytes(big)

    # local -> share (problems are skipped, not asked about, so a failure shows up at once)
    e = CopyEngine(Settings(on_error=ErrorAction.SKIP))
    e.add_job([str(src)], share + "\\up")
    assert e.wait(120)
    assert all(i.status == Status.DONE for i in e.items), [(i.src, i.error) for i in e.items if i.error]
    for rel, data in files.items():
        assert (tmp_path / "up" / "local" / rel).read_bytes() == data
    assert (tmp_path / "up" / "local" / "big.bin").read_bytes() == big

    # share -> share (same server: the server does the copy)
    e = CopyEngine(Settings(verify=True, on_error=ErrorAction.SKIP))
    e.add_job([share + "\\up\\local"], share + "\\copy2")
    assert e.wait(120)
    assert all(i.status == Status.DONE for i in e.items), [(i.src, i.error) for i in e.items if i.error]
    assert (tmp_path / "copy2" / "local" / "big.bin").read_bytes() == big

    # move within the share
    e = CopyEngine(Settings(on_error=ErrorAction.SKIP))
    e.add_job([share + "\\copy2\\local"], share + "\\moved", move=True)
    assert e.wait(120)
    assert all(i.status == Status.DONE for i in e.items)
    assert not (tmp_path / "copy2" / "local").exists()
    assert (tmp_path / "moved" / "local" / "d0" / "f0.txt").read_bytes() == files["d0/f0.txt"]
    assert not list(tmp_path.rglob("*.swcpart"))


def test_explorer_folder_check_accepts_share(share):
    from swiftcopy import integration as i
    folder, result, _ = i.classify_folder("share", share)
    assert result == i.FOLDER_OK and folder == share
    folder, result, _ = i.classify_folder("share", "", "file://localhost/" + share[12:].replace("\\", "/"))
    assert result == i.FOLDER_OK


def test_read_back_from_disk_on_share(tmp_path, share):
    """The verify read (unbuffered) must handle odd sizes and empty files on a share."""
    for size in (0, 1, 511, 4096, 5 * 1024 * 1024 + 7):
        data = os.urandom(size)
        (tmp_path / f"f{size}.bin").write_bytes(data)
        for root in (str(tmp_path), share):
            with netpath.UnbufferedReader(os.path.join(root, f"f{size}.bin")) as r:
                buf = r.new_buffer()
                got = bytearray()
                while True:
                    n = r.read_into(buf)
                    if not n:
                        break
                    got += bytes(memoryview(buf)[:n])
                r.free_buffer(buf)
            assert bytes(got) == data, (root, size)
