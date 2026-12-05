"""
Browser selection and startup for the Sijilat automation.

Chrome and Edge: the installed browser is started with a remote-debugging port and Playwright attaches to it,
so the window stays open on its own after the automation finishes.

Firefox: Playwright cannot attach to an installed Firefox. It uses its own Firefox build (downloaded once, on
first use), which only stays open while this program holds it. FirefoxHost therefore owns it on one long-lived
thread, and every Firefox step runs on that thread (Playwright objects cannot be shared between threads).
"""

import os
import sys
import time
import queue
import threading
import subprocess
import urllib.request
from contextlib import contextmanager

from playwright.sync_api import sync_playwright

CHROME = "Google Chrome"
EDGE = "Microsoft Edge"
FIREFOX = "Firefox"
ALL_BROWSERS = (CHROME, EDGE, FIREFOX)

SIJILAT_URL = "https://www.sijilat.bh"

_PROGRAM_FILES = os.environ.get("ProgramFiles", r"C:\Program Files")
_PROGRAM_FILES_X86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
_LOCAL_APPDATA = os.environ.get("LOCALAPPDATA", os.path.expanduser(r"~\AppData\Local"))
_INSTALL_ROOTS = (_PROGRAM_FILES, _PROGRAM_FILES_X86, _LOCAL_APPDATA)

# Each browser has its own port and profile, so choosing Edge never attaches to an open Chrome window
CHROMIUM = {
    CHROME: {
        "port": 9222,
        "profile": r"C:\Temp\ChromeSijilat",
        "exe": r"Google\Chrome\Application\chrome.exe",
        "args": [],
    },
    EDGE: {
        "port": 9223,
        "profile": r"C:\Temp\EdgeSijilat",
        "exe": r"Microsoft\Edge\Application\msedge.exe",
        "args": ["--no-first-run", "--no-default-browser-check"],
    },
}
FIREFOX_PROFILE = r"C:\Temp\FirefoxSijilat"

# The browser used by connect(); the GUI sets this before each run
selected = CHROME


def _endpoint(name: str) -> str:
    return f"http://localhost:{CHROMIUM[name]['port']}"


def is_debug_running(name: str) -> bool:
    """True if the Chrome/Edge automation window is already listening on its debugging port."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"{_endpoint(name)}/json/version", timeout=3):
            return True
    except OSError:
        return False


def launch_chromium(name: str):
    """Starts Chrome or Edge with its debugging port and waits until the port answers."""
    cfg = CHROMIUM[name]
    candidates = [os.path.join(root, cfg["exe"]) for root in _INSTALL_ROOTS]
    exe = next((c for c in candidates if os.path.isfile(c)), None)
    if not exe:
        raise FileNotFoundError(f"{name} not found. Looked in: {', '.join(candidates)}")

    subprocess.Popen([
        exe,
        f"--remote-debugging-port={cfg['port']}",
        f"--user-data-dir={cfg['profile']}",
        *cfg["args"],
        SIJILAT_URL,
    ])
    for _ in range(30):
        time.sleep(0.5)
        if is_debug_running(name):
            return
    raise RuntimeError(
        f"{name} was started but is not accepting automation on port {cfg['port']}. "
        f"Close every {name} window that was opened by this app and try again."
    )


@contextmanager
def connect():
    """Yields an object with .contexts for the selected browser's automation window."""
    if selected == FIREFOX:
        yield firefox.session()
        return

    name = selected
    launched = False
    if not is_debug_running(name):
        # Only the command-line entry point can prompt; the GUI opens the window and waits for login beforehand
        if sys.stdin is None or not sys.stdin.isatty():
            raise RuntimeError(f"The {name} automation window is not open. Click '1. Extract & Start Sijilat' again.")
        launch_chromium(name)
        launched = True

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(_endpoint(name))
        if launched:
            input(f"\n[ACTION REQUIRED] Log into Sijilat via eKey in the opened {name} window, then press ENTER here to continue...")
        yield browser


class _FirefoxSession:
    def __init__(self, context):
        self.contexts = [context]


class FirefoxHost:
    """Owns the Playwright Firefox window on a dedicated thread, for as long as the program runs."""

    def __init__(self):
        self._jobs: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._playwright = None
        self._context = None
        self.busy = False

    @property
    def is_open(self) -> bool:
        return self._context is not None

    def run(self, func, stop_event: threading.Event | None = None, cancel_file: str | None = None,
            cancel_exc: type[BaseException] = KeyboardInterrupt):
        """
        Runs func() on the Firefox thread and returns its result.

        If stop_event is set, cancel_exc is raised at the next line executed in cancel_file. Raising only in our
        own code (never inside Playwright's internals) keeps the connection, and so the window, alive.
        """
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
        done = threading.Event()
        outcome: dict = {}
        self.busy = True
        try:
            self._jobs.put((func, stop_event, cancel_file, cancel_exc, outcome, done))
            while not done.wait(0.2):
                pass
        finally:
            self.busy = False
        if "error" in outcome:
            raise outcome["error"]
        return outcome.get("result")

    def ensure_open(self) -> bool:
        """Opens Firefox on Sijilat if needed. Returns True if a new window was opened (staff must log in)."""
        return self.run(self._ensure_open)

    def session(self) -> _FirefoxSession:
        """Only valid from code running inside run()."""
        if self._context is None:
            raise RuntimeError("The Firefox automation window is not open. Click '1. Extract & Start Sijilat' again.")
        return _FirefoxSession(self._context)

    def close(self):
        if self._thread is not None and self._thread.is_alive():
            self.run(self._shutdown)

    # ---- everything below runs on the Firefox thread ----

    def _loop(self):
        while True:
            try:
                func, stop_event, cancel_file, cancel_exc, outcome, done = self._jobs.get(timeout=0.1)
            except queue.Empty:
                self._pump()
                continue
            try:
                if stop_event is not None and cancel_file:
                    sys.settrace(_cancel_tracer(stop_event, cancel_file, cancel_exc))
                outcome["result"] = func()
            except BaseException as e:
                outcome["error"] = e
            finally:
                sys.settrace(None)
                done.set()

    def _pump(self):
        """Lets Playwright process browser events while idle, so popups opened during manual use do not hang."""
        if self._context is None:
            if self._playwright is not None:
                self._shutdown()
            return
        try:
            pages = self._context.pages
            if pages:
                pages[-1].wait_for_timeout(50)
            else:
                self._shutdown()
        except Exception:
            pass  # a tab or the window was closed mid-wait; the next pass sorts it out

    def _ensure_open(self) -> bool:
        if self._context is not None:
            try:
                if self._context.pages:
                    self._context.pages[-1].evaluate("1")
                    return False
            except Exception:
                pass
        self._shutdown()

        # A packaged .exe would otherwise look for browsers inside its own folder
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", os.path.join(_LOCAL_APPDATA, "ms-playwright"))
        self._playwright = sync_playwright().start()
        try:
            if not os.path.isfile(self._playwright.firefox.executable_path):
                _install_firefox()
            context = self._playwright.firefox.launch_persistent_context(
                FIREFOX_PROFILE, headless=False, no_viewport=True
            )
        except BaseException:
            self._shutdown()
            raise
        context.on("close", self._on_context_closed)
        context.on("dialog", lambda dialog: None)  # leave confirm boxes for staff instead of auto-dismissing them
        self._context = context

        page = context.pages[0] if context.pages else context.new_page()
        try:
            page.goto(SIJILAT_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            print(f"[WARN] Sijilat did not finish loading in Firefox; reload the page there if needed. ({e})")
        return True

    def _on_context_closed(self, context):
        if context is self._context:
            self._context = None

    def _shutdown(self):
        context, self._context = self._context, None
        playwright, self._playwright = self._playwright, None
        for closer in (context.close if context else None, playwright.stop if playwright else None):
            if closer:
                try:
                    closer()
                except Exception:
                    pass


def _cancel_tracer(stop_event: threading.Event, cancel_file: str, cancel_exc: type[BaseException]):
    def local(frame, event, arg):
        if event == "line" and stop_event.is_set():
            raise cancel_exc()
        return local

    def tracer(frame, event, arg):
        return local if frame.f_code.co_filename == cancel_file else None

    return tracer


def _install_firefox():
    """One-time download of Playwright's Firefox build (needs internet)."""
    from playwright._impl._driver import compute_driver_executable, get_driver_env

    print("[FIREFOX] First use on this computer: downloading the automation copy of Firefox (about 100 MB)...")
    result = subprocess.run(
        [*compute_driver_executable(), "install", "firefox"],
        env=get_driver_env(),
        capture_output=True,
        text=True,
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0:
        raise RuntimeError(f"Firefox download failed:\n{(result.stderr or result.stdout).strip()[-800:]}")
    print("[FIREFOX] Download complete.")


firefox = FirefoxHost()
