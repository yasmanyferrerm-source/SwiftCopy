"""Copy engine for SwiftCopy.

Pure Python (no Qt). Copying runs on one worker thread (plus short-lived helper threads
for batches of small files); the UI reads `snapshot()` and `items` on a timer and answers
questions through `answer_prompt()`.

How a file is copied:
- Windows' own copy routine (CopyFileExW) when available - the same engine as Explorer,
  and copies between folders on the same server are done by the server itself.
- SwiftCopy's own pipelined loop for big files crossing the network between two different
  computers: it can pick up where it stopped if the connection drops.
- Many small files are copied several at a time (big win on shared folders).
"""
from __future__ import annotations

import collections
import contextlib
import hashlib
import itertools
import os
import queue
import stat
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Optional

from . import netpath

PART_SUFFIX = ".swcpart"
SMALL_FILE = 1024 * 1024            # files up to this size can be copied several at a time
BATCH_FILES = 64
BATCH_BYTES = 64 * 1024 * 1024
RESUME_MIN = 64 * 1024 * 1024       # cross-network files this big use the resumable copy
NET_BUFFER = 8 * 1024 * 1024        # chunk size for the resumable network copy
NET_WAITS_PER_FILE = 5
NET_POLL_S = 3.0                    # how often to look for a dropped share
NET_SETTLE_S = 1.0                  # pause after it's back before carrying on


# --------------------------------------------------------------------------- enums
class Status(str, Enum):
    PENDING = "Pending"
    COPYING = "Copying"
    VERIFYING = "Verifying"
    DONE = "Done"
    SKIPPED = "Skipped"
    ERROR = "Error"
    CANCELLED = "Cancelled"


FINAL_STATES = {Status.DONE, Status.SKIPPED, Status.ERROR, Status.CANCELLED}


class Collision(str, Enum):
    ASK = "ask"
    OVERWRITE = "overwrite"
    SKIP = "skip"
    NEWER = "newer"          # overwrite only if the source is newer
    DIFFERENT = "different"  # overwrite only if size or date differ
    RENAME = "rename"        # keep both: "name (2).ext"
    CANCEL = "cancel"        # only used as an answer to a prompt


class ErrorAction(str, Enum):
    ASK = "ask"
    SKIP = "skip"
    RETRY = "retry"          # retry a few times, then skip
    CANCEL = "cancel"


@dataclass
class Settings:
    collision: Collision = Collision.ASK
    on_error: ErrorAction = ErrorAction.ASK
    retries: int = 3
    buffer_kb: int = 1024
    speed_limit_kbps: int = 0        # 0 = unlimited
    verify: bool = True              # check every copy (the copy is read back from the disk)
    keep_timestamps: bool = True
    network_wait_s: int = 300        # wait this long for a dropped share to come back (0 = don't)
    parallel_small: bool = True      # copy small files several at a time
    fast_engine: bool = True         # use Windows' own copy routine when possible


# ----------------------------------------------------------------------- data types
@dataclass
class TransferItem:
    id: int
    job_id: int
    src: str
    dst: str
    size: int
    move: bool
    is_dir: bool = False
    status: Status = Status.PENDING
    error: str = ""
    done: int = 0
    final_dst: str = ""
    resume_from: int = 0             # bytes already safely in the .swcpart file
    started: float = 0.0             # time.monotonic() when this file started (0 = not yet)
    finished: float = 0.0            # time.monotonic() when it finished


@dataclass
class Job:
    id: int
    sources: list
    dest: str
    move: bool
    prune_dirs: list = field(default_factory=list)


@dataclass
class Prompt:
    kind: str                     # "collision" or "error"
    item: TransferItem
    message: str = ""
    target: str = ""
    src_size: int = 0
    src_mtime: float = 0.0
    dst_size: int = 0
    dst_mtime: float = 0.0
    answer: Optional[str] = None
    apply_all: bool = False
    event: threading.Event = field(default_factory=threading.Event)


class _SkipFile(Exception):
    pass


class _CancelAll(Exception):
    pass


# -------------------------------------------------------------------------- helpers
def lp(path: str) -> str:
    """Return a path usable on Windows even past the 260-character limit."""
    if os.name != "nt" or path.startswith("\\\\?\\") or len(path) < 240:
        return path
    path = os.path.abspath(path)
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def unique_name(path: str) -> str:
    """'C:/x/report.pdf' -> 'C:/x/report (2).pdf' (first free number)."""
    folder, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    if not stem:  # dot-files like ".env"
        stem, ext = name, ""
    for n in itertools.count(2):
        candidate = os.path.join(folder, f"{stem} ({n}){ext}")
        if not os.path.lexists(lp(candidate)):
            return candidate
    raise RuntimeError("unreachable")


def is_inside(child: str, parent: str) -> bool:
    child = os.path.normcase(os.path.abspath(child))
    parent = os.path.normcase(os.path.abspath(parent))
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:  # different drives
        return False


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def source_name(src: str) -> str:
    name = os.path.basename(src.rstrip("\\/"))
    if not name:  # a drive root such as "D:\\"
        name = src.strip(":\\/").replace(":", "") or "root"
    return name


def _make_writable(path: str) -> None:
    try:
        mode = os.stat(lp(path)).st_mode
        if not mode & stat.S_IWRITE:
            os.chmod(lp(path), mode | stat.S_IWRITE)
    except OSError:
        pass


def _remove(path: str) -> None:
    try:
        os.remove(lp(path))
    except PermissionError:
        _make_writable(path)
        os.remove(lp(path))


def format_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def format_eta(seconds: Optional[float]) -> str:
    if seconds is None or seconds == float("inf"):
        return "--:--"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# --------------------------------------------------------------------------- engine
class CopyEngine:
    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or Settings()
        self.items: list[TransferItem] = []
        self.errors: list[tuple[str, str]] = []
        self.prompt: Optional[Prompt] = None
        # Optional synchronous prompt handler (used by tests / headless runs).
        self.prompt_handler: Optional[Callable[[Prompt], tuple]] = None
        self.on_finished: Optional[Callable[[dict], None]] = None

        self._lock = threading.RLock()
        self._jobs: collections.deque[Job] = collections.deque()
        self._finished_moves: list[Job] = []
        self._ids = itertools.count(1)
        self._job_ids = itertools.count(1)
        self._thread: Optional[threading.Thread] = None
        self._unpaused = threading.Event()
        self._unpaused.set()
        self._cancel = False
        self._skip = False
        self._current: Optional[TransferItem] = None
        self._scanning = False
        self._collision_all: Optional[Collision] = None
        self._error_all: Optional[ErrorAction] = None
        self._transferred = 0
        self._samples: collections.deque = collections.deque()
        self._throttle_start = 0.0
        self._throttle_bytes = 0
        self.last_summary: dict = {}
        # Running totals so the window never has to walk the whole list (that froze it
        # on big copies). Recounted from scratch only after rare bulk changes.
        self.version = 0            # bumps whenever items are removed or reordered
        self._cursor = 0            # every item before this index is already finished
        self.current_index = -1     # position of the file being copied, for the queue view
        self._tot_bytes = 0
        self._tot_files = 0
        self._done_bytes = 0
        self._done_files = 0
        self._final_count = 0
        self._made_dirs: set = set()
        self._tls = threading.local()
        self._count_lock = threading.Lock()
        self.log: Optional[Callable[[str], None]] = None  # diagnostic log (set by the app)
        self.waiting_for = ""       # share we're waiting to come back ("" = not waiting)
        self.run_started: Optional[float] = None   # wall clock (time.time()) of this run
        self.run_ended: Optional[float] = None     # wall clock when it finished (None = running)

    # ------------------------------------------------------------- public API
    def add_job(self, sources: list, dest: str, move: bool = False) -> int:
        sources = [netpath.resolve(os.path.abspath(s)) for s in sources if s]
        job = Job(next(self._job_ids), sources, netpath.resolve(os.path.abspath(dest)), move)
        with self._lock:
            self._jobs.append(job)
            if not self.is_running:
                self._cancel = False
                self._skip = False
                self._thread = threading.Thread(target=self._run, name="SwiftCopy", daemon=True)
                self._thread.start()
        return job.id

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def is_paused(self) -> bool:
        return not self._unpaused.is_set()

    def pause(self) -> None:
        self._unpaused.clear()

    def resume(self) -> None:
        self._unpaused.set()

    def skip_current(self) -> None:
        if self._current is not None:
            self._skip = True
            self._unpaused.set()

    def cancel_all(self) -> None:
        with self._lock:
            self._jobs.clear()
            for it in self.items:
                if it.status == Status.PENDING:
                    it.status = Status.CANCELLED
            self._recount()
            if self.is_running:
                self._cancel = True
            p = self.prompt
        self._unpaused.set()
        if p is not None:
            p.answer = "cancel"
            p.event.set()

    def answer_prompt(self, answer: str, apply_all: bool = False) -> None:
        p = self.prompt
        if p is not None:
            p.answer = answer
            p.apply_all = apply_all
            p.event.set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        t = self._thread
        if t is not None:
            t.join(timeout)
        return not self.is_running

    def remove_items(self, ids: set) -> None:
        with self._lock:
            self.items = [it for it in self.items
                          if not (it.id in ids and it.status == Status.PENDING)]
            self._structure_changed()

    def pending_count(self) -> int:
        """Items still waiting (not counting the one being copied right now)."""
        with self._lock:
            cur = self._current
            busy = 1 if cur is not None and cur.status not in FINAL_STATES else 0
            return max(len(self.items) - self._final_count - busy, 0)

    def items_pending(self) -> bool:
        return self.pending_count() > 0

    def take_failed(self) -> list[TransferItem]:
        """Remove failed file items from the list (so they can be re-queued)."""
        with self._lock:
            failed = [it for it in self.items if it.status == Status.ERROR and not it.is_dir]
            ids = {it.id for it in failed}
            self.items = [it for it in self.items if it.id not in ids]
            self.errors.clear()
            self._structure_changed()
        return failed

    def clear_finished(self) -> None:
        with self._lock:
            self.items = [it for it in self.items if it.status not in FINAL_STATES]
            self.errors.clear()
            self._structure_changed()

    def _structure_changed(self) -> None:
        """Items were removed or reordered: recount and let the queue view reload."""
        self.version += 1
        self._cursor = 0
        cur = self._current
        self.current_index = -1
        if cur is not None:
            for i, it in enumerate(self.items):
                if it is cur:
                    self.current_index = i
                    break
        self._recount()

    def _recount(self) -> None:
        tb = tf = db = df = fc = 0
        for it in self.items:
            tb += it.size
            if not it.is_dir:
                tf += 1
            if it.status in FINAL_STATES:
                fc += 1
                if it.status != Status.CANCELLED:
                    db += it.size
                    if not it.is_dir:
                        df += 1
        self._tot_bytes, self._tot_files = tb, tf
        self._done_bytes, self._done_files, self._final_count = db, df, fc

    def _set_final(self, item: TransferItem, status: Status) -> None:
        """Move an item to a finished state and update the running totals."""
        if status == Status.DONE and item.started:
            item.finished = time.monotonic()
        with self._lock:
            was = item.status
            if was not in FINAL_STATES:
                self._final_count += 1
            counted = was in FINAL_STATES and was != Status.CANCELLED
            counts = status != Status.CANCELLED
            if counts and not counted:
                self._done_bytes += item.size
                if not item.is_dir:
                    self._done_files += 1
            elif counted and not counts:
                self._done_bytes -= item.size
                if not item.is_dir:
                    self._done_files -= 1
            item.status = status

    def move_items(self, ids: set, direction: int) -> None:
        """Move pending items up (-1) or down (+1) in the queue."""
        with self._lock:
            idx = [i for i, it in enumerate(self.items)
                   if it.id in ids and it.status == Status.PENDING]
            order = idx if direction < 0 else list(reversed(idx))
            for i in order:
                j = i + direction
                if 0 <= j < len(self.items) and self.items[j].status == Status.PENDING \
                        and self.items[j].id not in ids:
                    self.items[i], self.items[j] = self.items[j], self.items[i]
            self._structure_changed()

    def snapshot(self) -> dict:
        """Progress figures - O(1), safe to call many times a second."""
        with self._lock:
            cur = self._current
            total, files_total = self._tot_bytes, self._tot_files
            done_bytes, files_done = self._done_bytes, self._done_files
            if cur is not None and cur.status not in FINAL_STATES:
                done_bytes += cur.done
        speed = self._speed()
        remaining = max(total - done_bytes, 0)
        eta = remaining / speed if speed > 1 else None
        if self.prompt is not None:
            state = "Waiting for you"
        elif self.waiting_for:
            state = "Waiting for network"
        elif self._scanning:
            state = "Scanning"
        elif not self.is_running:
            state = "Idle"
        elif self.is_paused:
            state = "Paused"
        else:
            state = "Copying"
        return {
            "state": state,
            "total_bytes": total,
            "done_bytes": done_bytes,
            "files_total": files_total,
            "files_done": files_done,
            "speed": speed,
            "eta": eta,
            "current": cur,
            "errors": len(self.errors),
            "waiting_for": self.waiting_for,
            "started_at": self.run_started,
            "ended_at": self.run_ended,
        }

    # ---------------------------------------------------------------- worker
    def _run(self) -> None:
        start = time.monotonic()
        self.run_started, self.run_ended = time.time(), None
        moved_bytes_at_start = self._transferred
        try:
            while True:
                with self._lock:
                    job = self._jobs.popleft() if self._jobs else None
                if job is not None:
                    try:
                        self._scan(job)
                    except _CancelAll:
                        self._after_cancel()
                    continue
                item = self._next_pending()
                if item is None:
                    break
                try:
                    batch = self._take_batch(item)
                    if batch:
                        self._run_batch(batch)
                    else:
                        self._process(item)
                except _CancelAll:
                    if item.status not in FINAL_STATES:
                        self._set_final(item, Status.CANCELLED)
                    self._after_cancel()
                finally:
                    with self._lock:
                        self._current = None
            self._prune_moved_dirs()
        finally:
            with self._lock:
                self._collision_all = None
                self._error_all = None
                self._current = None
                self._scanning = False
                self._samples.clear()
                self.run_ended = time.time()
                self.last_summary = {
                    "seconds": time.monotonic() - start,
                    "bytes": self._transferred - moved_bytes_at_start,
                    "done": sum(1 for i in self.items if i.status == Status.DONE and not i.is_dir),
                    "skipped": sum(1 for i in self.items if i.status == Status.SKIPPED),
                    "errors": sum(1 for i in self.items if i.status == Status.ERROR),
                    "cancelled": sum(1 for i in self.items if i.status == Status.CANCELLED),
                }
            if self.on_finished:
                try:
                    self.on_finished(self.last_summary)
                except Exception:
                    pass

    def _after_cancel(self) -> None:
        with self._lock:
            for it in self.items:
                if it.status in (Status.PENDING, Status.COPYING, Status.VERIFYING):
                    it.status = Status.CANCELLED
            self._recount()
            self._jobs.clear()
            self._finished_moves.clear()
            self._cancel = False
            self._skip = False
        self._unpaused.set()

    def _next_pending(self) -> Optional[TransferItem]:
        # Resume from where the last search stopped instead of from the top: searching
        # from the start for every file made big copies slower and slower (and froze the window).
        with self._lock:
            items = self.items
            i = self._cursor
            n = len(items)
            while i < n:
                it = items[i]
                if it.status == Status.PENDING:
                    self._cursor = i
                    self.current_index = i
                    self._current = it
                    return it
                i += 1
            self._cursor = n
            self.current_index = -1
        return None

    # ------------------------------------------------------------------ scan
    def _add(self, job: Job, src: str, dst: str, size: int, is_dir=False,
             status=Status.PENDING, error="") -> None:
        it = TransferItem(next(self._ids), job.id, src, dst, size, job.move,
                          is_dir=is_dir, status=status, error=error)
        with self._lock:
            self.items.append(it)
            self._tot_bytes += size
            if not is_dir:
                self._tot_files += 1
            if status in FINAL_STATES:
                self._final_count += 1
                if status != Status.CANCELLED:
                    self._done_bytes += size
                    if not is_dir:
                        self._done_files += 1
            if status == Status.ERROR:
                self.errors.append((src, error))

    def _scan(self, job: Job) -> None:
        self._scanning = True
        self._made_dirs.clear()  # folders may have been deleted since the last job
        try:
            for src in job.sources:
                if self._cancel:
                    raise _CancelAll
                target = os.path.join(job.dest, source_name(src))
                if _same_path(os.path.dirname(src.rstrip("\\/")), job.dest) \
                        and os.path.lexists(lp(src)):
                    # Pasted into the folder it already lives in: a move does nothing,
                    # a copy makes "Name (2)" next to it (like Windows does).
                    if job.move:
                        self._add(job, src, target, 0, is_dir=os.path.isdir(lp(src)),
                                  status=Status.SKIPPED, error="Already in this folder")
                        continue
                    target = unique_name(target)
                if not os.path.lexists(lp(src)):
                    self._add(job, src, target, 0, status=Status.ERROR, error="Source not found")
                    continue
                if os.path.isdir(lp(src)):
                    if is_inside(job.dest, src):
                        self._add(job, src, target, 0, is_dir=True, status=Status.ERROR,
                                  error="Can't copy a folder into itself")
                        continue
                    self._scan_dir(job, src, target)
                    if job.move:
                        job.prune_dirs.append(src)
                else:
                    try:
                        size = os.stat(lp(src)).st_size
                        self._add(job, src, target, size)
                    except OSError as e:
                        self._add(job, src, target, 0, status=Status.ERROR, error=e.strerror or str(e))
            if job.move and job.prune_dirs:
                self._finished_moves.append(job)
        finally:
            self._scanning = False

    def _scan_dir(self, job: Job, src: str, target: str) -> None:
        def onerror(e: OSError):
            self._add(job, e.filename or src, target, 0, status=Status.ERROR,
                      error=e.strerror or str(e))

        for root, dirs, files in os.walk(lp(src), onerror=onerror):
            if self._cancel:
                raise _CancelAll
            root_plain = root[4:] if root.startswith("\\\\?\\") and not src.startswith("\\\\?\\") else root
            rel = os.path.relpath(root_plain, src)
            troot = os.path.normpath(os.path.join(target, rel))
            dirs.sort(key=str.lower)
            if not dirs and not files:
                self._add(job, root_plain, troot, 0, is_dir=True)
            for name in sorted(files, key=str.lower):
                path = os.path.join(root_plain, name)
                if name.endswith(PART_SUFFIX):
                    continue
                try:
                    size = os.stat(lp(path)).st_size
                except OSError as e:
                    self._add(job, path, os.path.join(troot, name), 0, status=Status.ERROR,
                              error=e.strerror or str(e))
                    continue
                self._add(job, path, os.path.join(troot, name), size)

    # --------------------------------------------------------------- process
    def _process(self, item: TransferItem) -> None:
        if item.is_dir:
            try:
                os.makedirs(lp(item.dst), exist_ok=True)
                item.final_dst = item.dst
                self._set_final(item, Status.DONE)
            except OSError as e:
                self._fail(item, e)
            return

        attempts = 0
        net_waits = 0
        if not item.started:
            item.started = time.monotonic()
        while True:
            item.status = Status.COPYING
            item.done = 0
            item.error = ""
            try:
                target = self._resolve_collision(item)
                if target is None:
                    self._set_final(item, Status.SKIPPED)
                    return
                self._transfer(item, target)
                item.final_dst = target
                self._set_final(item, Status.DONE)
                return
            except _SkipFile:
                self._set_final(item, Status.SKIPPED)
                return
            except _CancelAll:
                raise
            except OSError as e:
                if net_waits < NET_WAITS_PER_FILE and self._network_dropped(item, e):
                    net_waits += 1
                    if self._wait_for_network(item):
                        continue  # the share is back: carry on (big files resume where they stopped)
                item.resume_from = 0
                action = self._handle_error(item, e, attempts)
                attempts += 1
                if action == "retry":
                    continue
                if action == "cancel":
                    self._fail(item, e)
                    raise _CancelAll
                self._fail(item, e)
                return
            except Exception as e:  # never let the worker thread die
                self._fail(item, e)
                return

    def _fail(self, item: TransferItem, exc: BaseException) -> None:
        msg = getattr(exc, "strerror", None) or str(exc) or exc.__class__.__name__
        item.error = msg
        self._set_final(item, Status.ERROR)
        with self._lock:
            self.errors.append((item.src, msg))

    def _ask(self, prompt: Prompt) -> tuple:
        if self.prompt_handler is not None:
            return self.prompt_handler(prompt)
        with self._lock:
            self.prompt = prompt
        try:
            while not prompt.event.wait(0.1):
                if self._cancel:
                    return "cancel", False
            return prompt.answer, prompt.apply_all
        finally:
            with self._lock:
                self.prompt = None

    def _resolve_collision(self, item: TransferItem) -> Optional[str]:
        dst = item.dst
        if not os.path.lexists(lp(dst)):
            return dst
        try:
            a, b = os.stat(lp(item.src)), os.stat(lp(dst))
            # Some network shares report file id 0 for everything: never call those "the same file".
            same = a.st_ino != 0 and a.st_ino == b.st_ino and a.st_dev == b.st_dev
        except OSError:
            same = False
        if same:
            if item.move:
                return None  # already there
            return unique_name(dst)

        s = os.stat(lp(item.src))
        d = os.stat(lp(dst))
        policy = self._collision_all or self.settings.collision
        if policy == Collision.ASK:
            p = Prompt("collision", item, target=dst, src_size=s.st_size, src_mtime=s.st_mtime,
                       dst_size=d.st_size, dst_mtime=d.st_mtime)
            answer, apply_all = self._ask(p)
            policy = Collision(answer or "cancel")
            if apply_all and policy != Collision.CANCEL:
                self._collision_all = policy

        if policy == Collision.CANCEL:
            raise _CancelAll
        if policy == Collision.RENAME:
            return unique_name(dst)
        if os.path.isdir(lp(dst)):
            raise IsADirectoryError(21, "A folder with the same name already exists", dst)
        if policy == Collision.OVERWRITE:
            return dst
        if policy == Collision.SKIP:
            return None
        if policy == Collision.NEWER:
            return dst if s.st_mtime > d.st_mtime + 2 else None
        if policy == Collision.DIFFERENT:
            differs = s.st_size != d.st_size or abs(s.st_mtime - d.st_mtime) > 2
            return dst if differs else None
        return dst

    def _log(self, msg: str) -> None:
        try:
            if self.log:
                self.log(msg)
        except Exception:  # noqa: BLE001 - logging must never break a copy
            pass

    def _handle_error(self, item: TransferItem, exc: OSError, attempts: int) -> str:
        self._log(f"error copying {item.src} -> {item.dst}: {_describe(exc)}")
        policy = self._error_all or self.settings.on_error
        if policy == ErrorAction.RETRY:
            if attempts < max(self.settings.retries, 0):
                try:
                    self._sleep(1.0)
                except _SkipFile:
                    return "skip"
                return "retry"
            return "skip"
        if policy == ErrorAction.ASK:
            msg = _friendly(exc, item)
            answer, apply_all = self._ask(Prompt("error", item, message=msg))
            answer = answer or "cancel"
            if apply_all and answer in ("skip", "cancel"):
                self._error_all = ErrorAction(answer)
            return answer
        return policy.value

    def _check(self) -> None:
        if self._cancel:
            raise _CancelAll
        if self._skip:
            self._skip = False
            raise _SkipFile
        while not self._unpaused.wait(0.1):
            if self._cancel:
                raise _CancelAll
            if self._skip:
                self._skip = False
                raise _SkipFile

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while True:
            if self._cancel:
                raise _CancelAll
            if self._skip:
                self._skip = False
                raise _SkipFile
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.05, left))

    def _count(self, n: int) -> None:
        with self._count_lock:
            self._transferred += n
            now = time.monotonic()
            self._samples.append((now, self._transferred))
            while self._samples and now - self._samples[0][0] > 3.0:
                self._samples.popleft()

    def _speed(self) -> float:
        s = list(self._samples)
        if len(s) < 2:
            return 0.0
        dt = s[-1][0] - s[0][0]
        if time.monotonic() - s[-1][0] > 3.0 or dt <= 0:
            return 0.0
        return (s[-1][1] - s[0][1]) / dt

    def _throttle(self, n: int) -> None:
        limit = self.settings.speed_limit_kbps * 1024
        if limit <= 0:
            self._throttle_start = 0.0
            self._throttle_bytes = 0
            return
        now = time.monotonic()
        if not self._throttle_start or now - self._throttle_start > 2.0:
            self._throttle_start = now
            self._throttle_bytes = 0
        self._throttle_bytes += n
        wait = self._throttle_bytes / limit - (now - self._throttle_start)
        if wait > 0:
            self._sleep(wait)

    def _ensure_dir(self, folder: str) -> None:
        if folder not in self._made_dirs:
            os.makedirs(lp(folder), exist_ok=True)
            if len(self._made_dirs) > 20000:
                self._made_dirs.clear()
            self._made_dirs.add(folder)

    def _buffer(self) -> memoryview:
        """This thread's copy buffer (small-file batches copy on several threads at once)."""
        size = max(64, self.settings.buffer_kb) * 1024
        buf = getattr(self._tls, "buf", None)
        if buf is None or len(buf) != size:
            buf = self._tls.buf = memoryview(bytearray(size))
        return buf

    def _transfer(self, item: TransferItem, target: str) -> None:
        folder = os.path.dirname(target)
        self._ensure_dir(folder)

        # Fast path: a move on the same drive / share is just a rename.
        # (a rename moves no data, so there's nothing to verify)
        if item.move and self._try_rename(item, target, folder):
            return

        part = target + PART_SUFFIX
        try:
            src_hash = None
            if self._use_native(item, target):
                try:
                    self._copy_native(item, part, target)
                except OSError as e:
                    if netpath.is_network_error(e):
                        raise
                    # Windows' engine refused (e.g. "access denied" because it also tries to
                    # copy extra file data the destination won't take): try SwiftCopy's own
                    # plain copy before calling it a failure.
                    self._log(f"fast copy failed for {item.src} -> {target}: {_describe(e)}; "
                              "trying the plain copy")
                    if os.path.lexists(lp(part)):
                        _remove(part)
                    self._count(-item.done)
                    item.done = 0
                    src_hash = self._copy_stream(item, part, target)
            else:
                src_hash = self._copy_stream(item, part, target)
            if self.settings.verify:
                self._verify(item, part, src_hash)
            self._finish(part, target)
            item.resume_from = 0
        except BaseException as e:
            self._made_dirs.discard(folder)  # e.g. the folder was deleted meanwhile
            if not (item.resume_from and netpath.is_network_error(e)):
                item.resume_from = 0
                try:
                    if os.path.lexists(lp(part)):
                        _remove(part)
                except OSError:
                    pass
            raise

        if item.move:
            _remove(item.src)

    def _try_rename(self, item: TransferItem, target: str, folder: str) -> bool:
        try:
            same_drive = os.stat(lp(item.src)).st_dev == os.stat(lp(folder)).st_dev
        except OSError:
            same_drive = False
        if not same_drive:
            return False
        self._check()
        if os.path.lexists(lp(target)):
            _make_writable(target)
        try:
            os.replace(lp(item.src), lp(target))
        except OSError as e:
            if netpath.is_not_same_device(e):
                return False  # two shares on one disk look alike but can't rename - copy instead
            raise
        item.done = item.size
        self._count(item.size)
        return True

    def _use_native(self, item: TransferItem, target: str) -> bool:
        if not self.settings.fast_engine or item.resume_from or not netpath.native_available():
            return False
        if self.settings.verify and not netpath.same_server(item.src, target):
            # SwiftCopy's own copy fingerprints the original while copying, so verifying
            # only has to read the copy back - cheaper than Windows' copy + reading both.
            return False
        if item.size >= RESUME_MIN and (netpath.is_network(item.src) or netpath.is_network(target)) \
                and not netpath.same_server(item.src, target):
            return False  # big file between two computers: use the copy that can resume
        return True

    def _copy_native(self, item: TransferItem, part: str, target: str) -> None:
        if os.path.lexists(lp(part)):
            _remove(part)  # leftover from an earlier attempt
        last = [0]

        def progress(done: int) -> None:
            delta = done - last[0]
            if delta > 0:
                last[0] = done
                item.done = min(done, item.size) if item.size else done
                self._count(delta)
                self._throttle(delta)
            self._check()

        network = netpath.is_network(item.src) or netpath.is_network(target)
        netpath.native_copy(lp(item.src), lp(part), progress, size=item.size, network=network)
        if not self.settings.keep_timestamps:
            try:
                os.utime(lp(part), None)
            except OSError:
                pass

    def _copy_stream(self, item: TransferItem, part: str, target: str) -> Optional[bytes]:
        """SwiftCopy's own copy loop. Returns the source's hash when it could compute it on
        the way (verify on, not resumed). Keeps `item.resume_from` up to date so a dropped
        network copy can continue later instead of starting over."""
        network = netpath.is_network(item.src) or netpath.is_network(target)
        offset = 0
        if item.resume_from and os.path.lexists(lp(part)):
            offset = min(item.resume_from, os.path.getsize(lp(part)))
            offset -= offset % (1024 * 1024)  # step back to a whole MB to be safe
        item.resume_from = offset
        hasher = hashlib.blake2b(digest_size=32) if self.settings.verify and not offset else None
        bufsize = NET_BUFFER if network else max(64, self.settings.buffer_kb) * 1024
        with contextlib.ExitStack() as files:
            fi = files.enter_context(open(lp(item.src), "rb", buffering=0))
            mode = "r+b" if offset else "wb"
            try:
                fo = files.enter_context(open(lp(part), mode, buffering=0))
            except FileNotFoundError:  # the folder vanished since we made it - make it again
                os.makedirs(lp(os.path.dirname(part)), exist_ok=True)
                offset, mode, item.resume_from = 0, "wb", 0
                fo = files.enter_context(open(lp(part), mode, buffering=0))
            if offset:
                fi.seek(offset)
                fo.seek(offset)
                fo.truncate()
            item.done = offset
            st = os.fstat(fi.fileno())
            if item.size > 4 * bufsize:
                self._pump_pipelined(fi, fo, bufsize, item, hasher, track=network)
            else:
                self._pump(fi, fo, item, hasher, track=network)
        if self.settings.keep_timestamps:
            try:
                os.utime(lp(part), ns=(st.st_atime_ns, st.st_mtime_ns))
            except OSError:
                pass
        return hasher.digest() if hasher else None

    def _wrote(self, item: TransferItem, n: int, track: bool) -> None:
        item.done += n
        if track:
            item.resume_from = item.done
        self._count(n)
        self._throttle(n)

    def _pump(self, fi, fo, item: TransferItem, hasher, track: bool) -> None:
        buf = self._buffer()
        while True:
            self._check()
            n = fi.readinto(buf)
            if not n:
                return
            chunk = buf[:n]
            while chunk:  # unbuffered writes may be partial
                w = fo.write(chunk)
                chunk = chunk[w:]
            if hasher:
                hasher.update(buf[:n])
            self._wrote(item, n, track)

    def _pump_pipelined(self, fi, fo, bufsize: int, item: TransferItem, hasher, track: bool) -> None:
        """Read the next chunk while the last one is being written: on a network that
        roughly doubles the speed when reading and writing go to different places."""
        q: queue.Queue = queue.Queue(maxsize=3)
        stop = threading.Event()

        def put(x) -> bool:
            while not stop.is_set():
                try:
                    q.put(x, timeout=0.1)
                    return True
                except queue.Full:
                    continue
            return False

        def reader() -> None:
            try:
                while not stop.is_set():
                    b = bytearray(bufsize)
                    n = fi.readinto(b)
                    if not n:
                        put(None)
                        return
                    if not put((b, n)):
                        return
            except BaseException as e:  # noqa: BLE001 - handed to the writer to raise
                put(e)

        t = threading.Thread(target=reader, name="SwiftCopy-read", daemon=True)
        t.start()
        try:
            while True:
                self._check()
                try:
                    got = q.get(timeout=0.1)
                except queue.Empty:
                    continue
                if got is None:
                    return
                if isinstance(got, BaseException):
                    raise got
                b, n = got
                chunk = memoryview(b)[:n]
                while chunk:
                    w = fo.write(chunk)
                    chunk = chunk[w:]
                if hasher:
                    hasher.update(memoryview(b)[:n])
                self._wrote(item, n, track)
        finally:
            stop.set()
            while t.is_alive():
                try:
                    q.get_nowait()
                except queue.Empty:
                    t.join(0.05)

    def _hash_file(self, path: str) -> bytes:
        h = hashlib.blake2b(digest_size=32)
        buf = self._buffer()
        with open(lp(path), "rb", buffering=0) as f:
            while True:
                self._check()
                n = f.readinto(buf)
                if not n:
                    return h.digest()
                h.update(buf[:n])

    def _hash_from_disk(self, path: str) -> bytes:
        """Fingerprint a file read straight from the disk (not Windows' memory cache),
        reading the next chunk while the last one is being hashed."""
        h = hashlib.blake2b(digest_size=32)
        with netpath.UnbufferedReader(lp(path)) as r:
            bufs = [r.new_buffer(), r.new_buffer()]
            q: queue.Queue = queue.Queue(maxsize=1)
            free: queue.Queue = queue.Queue()
            for b in bufs:
                free.put(b)
            stop = threading.Event()

            def reader() -> None:
                try:
                    while not stop.is_set():
                        b = free.get()
                        if b is None:
                            return
                        n = r.read_into(b)
                        q.put((b, n))
                        if not n:
                            return
                except BaseException as e:  # noqa: BLE001
                    q.put(e)

            t = threading.Thread(target=reader, name="SwiftCopy-verify", daemon=True)
            t.start()
            try:
                while True:
                    self._check()
                    try:
                        got = q.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if isinstance(got, BaseException):
                        raise got
                    b, n = got
                    if not n:
                        return h.digest()
                    h.update(memoryview(b)[:n])
                    free.put(b)
            finally:
                stop.set()
                free.put(None)
                t.join(5)
                if not t.is_alive():
                    for b in bufs:
                        r.free_buffer(b)

    def _verify(self, item: TransferItem, part: str, src_hash: Optional[bytes]) -> None:
        item.status = Status.VERIFYING
        if src_hash is None:
            src_hash = self._hash_file(item.src)
        if self._hash_from_disk(part) != src_hash:
            try:
                _remove(part)
            except OSError:
                pass
            raise OSError(5, "Verification failed: the copy does not match the original")
        item.status = Status.COPYING

    def _finish(self, part: str, target: str) -> None:
        """Rename the finished .swcpart to its real name. Antivirus or the search indexer
        on a file server sometimes holds a brand-new file for a moment - wait that out."""
        if os.path.lexists(lp(target)):
            _make_writable(target)
        for attempt in range(8):
            try:
                os.replace(lp(part), lp(target))
                return
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.25)

    # ------------------------------------------------------- dropped network shares
    def _network_dropped(self, item: TransferItem, exc: OSError) -> bool:
        if self.settings.network_wait_s <= 0:
            return False
        if netpath.is_network_error(exc):
            return True
        for p in (item.src, item.dst):  # e.g. "path not found" because the share went away
            if netpath.is_network(p) and not netpath.reachable(netpath.share_root(p), 3.0):
                return True
        return False

    def _wait_for_network(self, item: TransferItem) -> bool:
        """Wait (up to network_wait_s) for the shares this file uses to come back.
        True = they're back, try again. Pause, Skip and Cancel keep working meanwhile."""
        roots = sorted({netpath.share_root(p) for p in (item.src, item.dst) if netpath.is_network(p)})
        if not roots:
            roots = [os.path.dirname(item.src)]
        deadline = time.monotonic() + self.settings.network_wait_s
        self.waiting_for = ", ".join(roots)
        try:
            while True:
                self._sleep(min(NET_POLL_S, max(deadline - time.monotonic(), 0.05)))
                self._check()
                if all(netpath.reachable(r, 5.0) for r in roots):
                    self._sleep(NET_SETTLE_S)  # let the connection settle
                    return True
                if time.monotonic() >= deadline:
                    return False
        finally:
            self.waiting_for = ""

    # ------------------------------------------------------- small files in parallel
    def _take_batch(self, first: TransferItem) -> list:
        """A run of small waiting files (starting with `first`) to copy together, or []."""
        st = self.settings
        if not st.parallel_small or st.speed_limit_kbps > 0 or first.is_dir \
                or first.size > SMALL_FILE:
            return []
        # While paused, leave the queue alone (it can still be reordered / trimmed) -
        # `first` then waits as the current file, like a normal copy does.
        if self.is_paused:
            return []
        batch, total = [], 0
        with self._lock:
            items = self.items
            i = self._cursor
            while i < len(items) and len(batch) < BATCH_FILES:
                it = items[i]
                i += 1
                if it.status != Status.PENDING:
                    continue
                if it.is_dir or it.size > SMALL_FILE or total + it.size > BATCH_BYTES:
                    break
                batch.append(it)
                total += it.size
            if len(batch) < 2:
                return []
            for it in batch:
                it.status = Status.COPYING
                it.done = 0
                it.error = ""
        return batch

    def _run_batch(self, batch: list) -> None:
        network = any(netpath.is_network(p) for p in (batch[0].src, batch[0].dst))
        workers = min(8 if network else 4, len(batch))
        results = ["later"] * len(batch)
        nxt = itertools.count()

        def work() -> None:  # daemon threads: a paused batch never keeps the app from closing
            while True:
                i = next(nxt)
                if i >= len(batch):
                    return
                results[i] = self._batch_one(batch[i])

        threads = [threading.Thread(target=work, name="SwiftCopy-small", daemon=True)
                   for _ in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if self._cancel or "cancel" in results:
            raise _CancelAll
        # Anything that needs a question or hit a problem goes through the normal path,
        # one at a time (prompts, retries, waiting for the network...).
        for it, r in zip(batch, results):
            if r != "later":
                continue
            if self._cancel:
                raise _CancelAll
            with self._lock:
                it.status = Status.PENDING
                self._current = it
            self._process(it)

    def _batch_one(self, item: TransferItem) -> str:
        try:
            while not self._unpaused.wait(0.1):
                if self._cancel:
                    return "cancel"
            if self._cancel:
                return "cancel"
            if os.path.lexists(lp(item.dst)):
                return "later"  # already exists: follow the "file already exists" rules
            with self._lock:
                self._current = item
            item.started = time.monotonic()
            self._transfer(item, item.dst)
            item.final_dst = item.dst
            self._set_final(item, Status.DONE)
            return "ok"
        except _SkipFile:
            self._set_final(item, Status.SKIPPED)
            return "ok"
        except _CancelAll:
            return "cancel"
        except Exception:  # noqa: BLE001 - retried one at a time with full error handling
            item.done = 0
            return "later"

    def _prune_moved_dirs(self) -> None:
        with self._lock:
            jobs = list(self._finished_moves)
            self._finished_moves.clear()
        for job in jobs:
            for top in job.prune_dirs:
                for root, _dirs, _files in os.walk(lp(top), topdown=False):
                    try:
                        os.rmdir(root)
                    except OSError:
                        pass  # not empty (something was skipped) - leave it


def _describe(exc: BaseException) -> str:
    """Error with its Windows code and the path involved, for the log."""
    code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
    where = getattr(exc, "filename", None)
    text = getattr(exc, "strerror", None) or str(exc)
    return f"[{code}] {text}" + (f" ({where})" if where else "")


def _friendly(exc: BaseException, item: "TransferItem") -> str:
    msg = getattr(exc, "strerror", None) or str(exc)
    code = getattr(exc, "winerror", None)
    if code == 5 or isinstance(exc, PermissionError):
        side = getattr(exc, "filename", "") or ""
        into = os.path.dirname(item.dst)
        if side and os.path.normcase(str(side)).startswith(os.path.normcase(into)) or not side:
            return (f"{msg}\n\nWindows won't let SwiftCopy write into {into}. On a shared "
                    "folder this usually means the account you connect with may only read "
                    "there, or the server's antivirus blocked this file.")
        return f"{msg}\n\nWindows won't let SwiftCopy open the original file (it may be in use or protected)."
    return msg


def item_speed(item: "TransferItem", now: Optional[float] = None) -> Optional[float]:
    """Bytes per second for one file: its average once done, live while copying.
    None when there's nothing meaningful to show (not started, folder, instant rename)."""
    if item.is_dir or not item.started:
        return None
    end = item.finished or (now if now is not None else time.monotonic())
    took = end - item.started
    amount = item.size if item.finished else item.done
    if took < 0.005 or amount <= 0:   # e.g. a move that was just a rename
        return None
    return amount / took

