# SwiftCopy

A file copy manager for Windows, in the spirit of SuperCopier / TeraCopy. One portable `SwiftCopy.exe` — no installer, no admin rights.

## What it does

- **Queue** — add as many copy or move jobs as you like; they run one after another. Reorder or remove waiting files.
- **Pause / Resume / Skip file / Cancel all** at any time. A cancelled or skipped file never leaves a half-written copy behind (files are written as `name.swcpart` and renamed when complete).
- **Live progress** — current file and overall progress, speed, time left, files and bytes done.
- **File already exists?** Ask me, Overwrite, Overwrite if newer, Overwrite if size/date differ, Keep both (`name (2).ext`), or Skip — with "do this for all".
- **Errors don't stop the whole transfer** — Ask, Retry then skip, Skip and log, or Cancel. Failed files show on the Errors tab; retry them in one click or save the log.
- **Verify** (optional) — re-reads every copy and compares it with the original (BLAKE2 hash).
- **Move** — instant rename on the same drive; copy-then-delete across drives; empty source folders are cleaned up.
- **Shared folders** — works with `\\server\share` paths, mapped drives and shares opened through "Network" (Ctrl+V included).
- **Fast** — uses Windows' own copy engine (CopyFileEx, the one Explorer uses); copies inside one server are done by the server itself (SMB server-side copy), so the data never crosses your network. Small files are copied several at a time.
- **Survives network drops** — waits for a dropped shared folder to come back (Settings → "If a shared folder drops") and carries on; big files between two computers continue from where they stopped.
- **Speed limit** and copy buffer size.
- Keeps original modified dates; handles long paths (over 260 characters).
- **Explorer integration** — drag and drop onto the window, paste files you copied in Explorer (Ctrl+V), and an optional **Send to → SwiftCopy** entry (Settings tab).
- Single window: sending more files while it's open adds them to the running queue.
- **Default copier** — while SwiftCopy runs, Ctrl+V of copied/cut files in File Explorer or on the desktop goes through SwiftCopy (special places like "This PC" fall back to Windows). Plus a right-click **Paste with SwiftCopy** entry.
- **Themes** — Midnight, Daylight, Windows XP, Windows Vista, Windows 7, Futuristic, Matrix, Glass, Military, Spy, Ocean and Amber terminal (Settings → Look), or match Windows light/dark.
- **Takes over Explorer** — Ctrl+V, drag and drop between folders (right-drag shows SwiftCopy's Copy here / Move here menu), Windows' own Paste menu item and Paste button, plus "Paste with SwiftCopy" in the Windows 11 right-click menu (Store version). Anything it isn't sure about — a zip, This PC, a phone, another program — is handed back to Windows. A small helper process watches the keyboard and mouse ([hookhelper.py](swiftcopy/hookhelper.py), [dragdrop.py](swiftcopy/dragdrop.py)).
- **Every copy checked** — the original is fingerprinted while it's copied and the copy is read back straight from the disk (not from memory), so a bad copy is caught. On by default.
- **Copy window** — a paste or drop opens a SuperCopier-style window with every detail (from/to, current file, file and total progress, speed graph, start/end/elapsed time). Minimize it and choose a small card in the bottom-right corner, just the tray icon, or the full window (Settings → "When I minimize a copy, show"). The full window shows start, end (estimate, then actual) and elapsed time, and the speed of every file.
- **Starts with Windows** in the tray; closing the window keeps it running there (right-click the tray icon → Quit).

## Command line

```
SwiftCopy.exe [files/folders ...] [--dest FOLDER] [--move]
```

With `--dest` the transfer starts right away; without it the files are loaded and you pick the destination.

## Building

Run the **Build SwiftCopy** workflow (Actions tab → Run workflow, or the PC Build Tool). It runs the tests on Windows and publishes a GitHub Release with:

- `SwiftCopy-Setup-<version>.exe` — installer: installs for your user only (no admin rights), adds a Start menu shortcut, optional desktop shortcut and "Send to" entry, and an uninstaller in Settings → Apps. Running a newer Setup upgrades in place and keeps your settings.
- `SwiftCopy-Portable.exe` — single file, runs without installing.

Run from source: `pip install -r requirements.txt` then `python run_swiftcopy.py`. Tests: `pip install pytest` then `python -m pytest tests`.
