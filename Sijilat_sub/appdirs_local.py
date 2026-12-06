"""
Where the app keeps its own data: a "data" folder inside the program folder, so everything the app
uses or writes stays together (simple to package, move, back up or remove).

    data/cache                 extraction cache, compressed upload copies, small GUI settings
    data/runs                  run log and per-run evidence (review page screenshots)
    data/browser-profiles/...  the automation browser windows' own profiles (Sijilat sign-in)
    data/playwright-browsers   Firefox for automation, downloaded on first use
    data/tmp                   temporary files (Playwright, downloads); emptied when the app starts

The program folder is the folder of the .exe when packaged, or of these .py files when run from source.
Set SIJILAT_DATA_DIR to use another folder (tests point it at a temp folder).

Nothing here creates folders when the module is imported: a read-only program folder must reach the
start-up check (check_writable) and its plain message, not crash with a traceback.
"""
import glob
import os
import shutil
import sys
import tempfile
import time

ENV_OVERRIDE = "SIJILAT_DATA_DIR"
DATA_FOLDER = "data"

# Only these files are carried over from the old ".cache" folder; anything else there is left alone.
MIGRATE_PATTERNS = ("*_v2.json", "last_dir.txt", "browser.txt")

UPLOAD_KEEP_DAYS = 7  # compressed upload copies are only needed while a filing is in progress
SYNC_NOTICE_FILE = "synced_folder_notice_shown.txt"
_ONEDRIVE_VARS = ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")

_temp_ready: str | None = None  # the temp folder prepare_temp_dir() set up in this process


def _ensure(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def program_dir() -> str:
    """The folder the app runs from: the .exe's folder when packaged, otherwise this file's folder."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def data_path() -> str:
    """Where the data folder is, without creating it (for messages and path checks)."""
    override = os.environ.get(ENV_OVERRIDE, "").strip()
    if override:
        return os.path.abspath(override)
    return os.path.join(program_dir(), DATA_FOLDER)


def env_file() -> str:
    """The one place the app's reading key is kept: <program folder>\\.env."""
    return os.path.join(program_dir(), ".env")


def data_dir() -> str:
    """Base folder for all app data, created on first use."""
    return _ensure(data_path())


def cache_dir() -> str:
    """Extraction cache and small GUI settings (last folder, chosen browser)."""
    return _ensure(os.path.join(data_dir(), "cache"))


def runs_dir() -> str:
    """Run log files and per-run evidence folders."""
    return _ensure(os.path.join(data_dir(), "runs"))


def browser_profile_dir(name: str) -> str:
    """Profile folder for one automation browser (e.g. 'Chrome'); keeps its Sijilat sign-in between runs."""
    return _ensure(os.path.join(data_dir(), "browser-profiles", name))


def playwright_browsers_dir() -> str:
    """Where the automation copy of Firefox is downloaded on first use."""
    return _ensure(os.path.join(data_dir(), "playwright-browsers"))


def migrate_old_cache(old_dir: str) -> int:
    """
    Copies cache files from the old ".cache" folder into cache_dir().

    Copy only, never move or delete: an older build may still use the old folder, and a failed
    migration must not lose anything. Files already in the new folder are kept as they are.
    Never raises, because a failed migration only costs a fresh extraction; returns the number copied.
    """
    copied = 0
    try:
        if not old_dir or not os.path.isdir(old_dir):
            return 0
        target = cache_dir()
        if os.path.normcase(os.path.abspath(old_dir)) == os.path.normcase(os.path.abspath(target)):
            return 0
        names = set()
        for pattern in MIGRATE_PATTERNS:
            names.update(os.path.basename(p) for p in glob.glob(os.path.join(glob.escape(old_dir), pattern)))
        for name in sorted(names):
            src = os.path.join(old_dir, name)
            dst = os.path.join(target, name)
            try:
                if not os.path.isfile(src) or os.path.exists(dst):
                    continue
                tmp = dst + ".migrating"
                shutil.copy2(src, tmp)
                os.replace(tmp, dst)  # a half-copied file never appears under the real name
                copied += 1
            except OSError as e:
                print(f"[DATA] Could not copy {name} to the new cache folder: {e}")
                try:
                    os.remove(dst + ".migrating")  # our own partial copy, never the source
                except OSError:
                    pass
        if copied:
            print(f"[DATA] Copied {copied} cache file(s) to {target}")
    except Exception as e:  # noqa: BLE001 - migration must never stop the app
        print(f"[DATA] Cache migration skipped: {e}")
    return copied


def _is_under(path: str, folder: str) -> bool:
    """True if path is folder itself or inside it (case-insensitive on Windows)."""
    try:
        path = os.path.normcase(os.path.abspath(path))
        folder = os.path.normcase(os.path.abspath(folder))
        return os.path.commonpath([path, folder]) == folder
    except ValueError:  # different drives
        return False


def is_data_path(path) -> bool:
    """True if path is inside the data folder (used to explain a failed save in plain words)."""
    return bool(path) and isinstance(path, str) and _is_under(path, data_path())


def check_writable() -> str | None:
    """
    Makes sure the data folder can be created and written to. Returns None if so, else the reason (for the log).

    Run once at start-up, so a copy in a folder the app cannot write to (e.g. under Program Files) gets one
    plain message, instead of failing later in the middle of a filing.
    """
    try:
        for folder in (data_dir(), cache_dir()):
            probe = os.path.join(folder, f".write_test_{os.getpid()}.tmp")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe)
        return None
    except OSError as e:
        return f"{type(e).__name__}: {e}"


def prepare_temp_dir() -> str:
    """
    Empties data/tmp (left from the last session) and points TEMP, TMP and Python's tempfile at it.

    Playwright's driver, the browsers it starts and the first-time Firefox download write their temporary
    files to TEMP; this keeps them inside the program folder. Files a still-open browser holds are left.
    Safe to call twice: the folder is only emptied the first time in a process.
    """
    global _temp_ready
    path = os.path.join(data_dir(), "tmp")
    if _temp_ready != path:
        shutil.rmtree(path, ignore_errors=True)
        _temp_ready = path
    _ensure(path)
    os.environ["TEMP"] = os.environ["TMP"] = path
    tempfile.tempdir = path
    return path


def synced_or_network(path: str) -> str | None:
    """'OneDrive' or 'network' if path is in a OneDrive folder or on a network drive, otherwise None."""
    for var in _ONEDRIVE_VARS:
        root = os.environ.get(var, "").strip()
        if root and _is_under(path, root):
            return "OneDrive"
    full = os.path.abspath(path)
    if full.startswith("\\\\?\\"):  # long-path form: \\?\C:\... is local, \\?\UNC\... is a share
        if full[4:].upper().startswith("UNC\\"):
            return "network"
        full = full[4:]
    if full.startswith(("\\\\", "//")):
        return "network"
    drive = os.path.splitdrive(full)[0]
    if sys.platform == "win32" and drive:
        try:
            import ctypes
            if ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 4:  # DRIVE_REMOTE: a mapped network drive
                return "network"
        except (OSError, AttributeError):
            pass
    return None


def sync_notice_due() -> str | None:
    """'OneDrive'/'network' if the program folder is synced or shared and the notice was not shown yet."""
    kind = synced_or_network(program_dir())
    if kind and not os.path.isfile(os.path.join(data_path(), "cache", SYNC_NOTICE_FILE)):
        return kind
    return None


def remember_sync_notice() -> None:
    """Notes that the synced-folder notice was shown, so it is shown only once. Never raises."""
    try:
        with open(os.path.join(cache_dir(), SYNC_NOTICE_FILE), "w", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S"))
    except OSError as e:
        print(f"[DATA] Could not note that the folder notice was shown: {e}")


def clean_upload_copies(max_age_days: float = UPLOAD_KEEP_DAYS) -> int:
    """
    Deletes compressed upload copies (data/cache/upload/<file id>/) not made or used in max_age_days.

    They are copies of client PDFs, only needed while a filing is in progress, and would otherwise pile up
    (and sync, if the folder is on OneDrive). Run logs, evidence and the extraction cache are never touched.
    Never raises; returns the number of copies deleted.
    """
    root = os.path.join(data_path(), "cache", "upload")
    cutoff = time.time() - max_age_days * 86400
    removed = 0
    try:
        entries = list(os.scandir(root)) if os.path.isdir(root) else []
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            times = [entry.stat().st_mtime]
            times += [os.path.getmtime(os.path.join(entry.path, n)) for n in os.listdir(entry.path)]
            if max(times) < cutoff:
                shutil.rmtree(entry.path)
                removed += 1
        except OSError as e:
            print(f"[DATA] Could not delete an old upload copy: {e}")
    if removed:
        print(f"[DATA] Deleted {removed} upload cop{'y' if removed == 1 else 'ies'} older than {max_age_days:g} days")
    return removed
