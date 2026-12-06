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

import appdirs_local
import messages
from messages import UserMessage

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
        "profile": "Chrome",  # folder name under data/browser-profiles
        "exe": r"Google\Chrome\Application\chrome.exe",
        # A new profile would otherwise open Chrome's sign-in/welcome page instead of Sijilat
        "args": ["--no-first-run", "--no-default-browser-check"],
    },
    EDGE: {
        "port": 9223,
        "profile": "Edge",
        "exe": r"Microsoft\Edge\Application\msedge.exe",
        "args": ["--no-first-run", "--no-default-browser-check"],
    },
}
FIREFOX_PROFILE = "Firefox"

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
        f"--user-data-dir={appdirs_local.browser_profile_dir(cfg['profile'])}",
        *cfg["args"],
        SIJILAT_URL,
    ])
    for _ in range(30):
        time.sleep(0.5)
        if is_debug_running(name):
            return
    print(f"[DETAIL] {name} started but port {cfg['port']} did not answer.")
    raise messages.UserMessage(
        f"{name} opened, but the app could not connect to it.\n\n"
        f"Close every {name} window that this app opened, then press 'Start filing' again."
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
            raise messages.UserMessage(f"The {name} window the app uses is not open.\n\n"
                                       "Press 'Start filing' again to open it.")
        launch_chromium(name)
        launched = True

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(_endpoint(name))
        try:
            if launched:
                input(f"\n[ACTION REQUIRED] Log into Sijilat via eKey in the opened {name} window, then press ENTER here to continue...")
            yield browser
        finally:
            _disconnect(browser)


def _disconnect(browser) -> None:
    """
    Detaches from the Chrome/Edge window without closing it.

    For a browser reached with connect_over_cdp, Playwright's close() only disconnects: the window and every
    tab (also tabs the app opened) stay open for the person to review and SUBMIT. It also removes the
    playwright-artifacts folder the connection made in TEMP, which leaving the 'with' block alone does not.
    """
    try:
        browser.close()
    except Exception as e:  # noqa: BLE001 - the window may already be gone; nothing to clean up then
        print(f"[BROWSER] Could not detach cleanly: {e}")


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

    def run(self, func, stop_event: threading.Event | None = None, cancel_in=None,
            cancel_exc: type[BaseException] = KeyboardInterrupt):
        """
        Runs func() on the Firefox thread and returns its result.

        If stop_event is set, cancel_exc is raised at the next line run in one of the cancel_in modules (the app's
        own code). Raising only there, never inside Playwright's internals, keeps the connection, and so the
        window, alive.
        """
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
        done = threading.Event()
        outcome: dict = {}
        self.busy = True
        try:
            self._jobs.put((func, stop_event, cancel_in, cancel_exc, outcome, done))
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
            raise messages.UserMessage("The Firefox window the app uses is not open.\n\n"
                                       "Press 'Start filing' again to open it.")
        return _FirefoxSession(self._context)

    def close(self):
        if self._thread is not None and self._thread.is_alive():
            self.run(self._shutdown)

    # ---- everything below runs on the Firefox thread ----

    def _loop(self):
        while True:
            try:
                func, stop_event, cancel_in, cancel_exc, outcome, done = self._jobs.get(timeout=0.1)
            except queue.Empty:
                self._pump()
                continue
            try:
                if stop_event is not None and cancel_in:
                    sys.settrace(cancel_tracer(stop_event, cancel_in, cancel_exc))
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

        # Firefox for automation is kept in the program's own data folder, like everything else the app stores
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = appdirs_local.playwright_browsers_dir()
        self._playwright = sync_playwright().start()
        try:
            if not os.path.isfile(self._playwright.firefox.executable_path):
                _install_firefox()
            context = self._playwright.firefox.launch_persistent_context(
                appdirs_local.browser_profile_dir(FIREFOX_PROFILE), headless=False, no_viewport=True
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


def cancel_tracer(stop_event: threading.Event, modules, cancel_exc: type[BaseException]):
    """
    A trace function for sys.settrace that makes Stop work safely.

    Once stop_event is set, cancel_exc is raised at the next line of the app's own code (the named modules),
    never inside Playwright or another library. Stopping in the middle of a library call can leave the browser
    connection hanging and the app stuck; between our own lines it ends cleanly. It is raised once only, so
    clean-up code that runs afterwards (finally blocks, the run log) is not interrupted again.
    Modules are matched by name, which also works in the packaged app.
    """
    names = {modules} if isinstance(modules, str) else set(modules)
    raised = [False]

    def local(frame, event, arg):
        if event == "line" and not raised[0] and stop_event.is_set():
            raised[0] = True
            raise cancel_exc()
        return local

    def tracer(frame, event, arg):
        if raised[0]:
            return None
        return local if frame.f_globals.get("__name__") in names else None

    return tracer


FIREFOX_DOWNLOAD_TIMEOUT = 15 * 60  # seconds; a stalled download must not hang the app for ever

FIREFOX_DOWNLOAD_FAILED = (
    "The app needs to download its own copy of Firefox (about 100 MB) the first time Firefox is used, "
    "and the download did not work.\n\n"
    "Check the internet connection and try again, or choose Google Chrome or Microsoft Edge instead."
)


def _install_firefox():
    """One-time download of Playwright's Firefox build (needs internet). Details go to the log only."""
    from playwright._impl._driver import compute_driver_executable, get_driver_env

    print("[FIREFOX] First use on this computer: downloading the automation copy of Firefox (about 100 MB)...")
    try:
        result = subprocess.run(
            [*compute_driver_executable(), "install", "firefox"],
            env=get_driver_env(),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=FIREFOX_DOWNLOAD_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        print(f"[FIREFOX] The download did not finish within {FIREFOX_DOWNLOAD_TIMEOUT // 60} minutes.")
        raise UserMessage(FIREFOX_DOWNLOAD_FAILED) from None
    except OSError as e:
        print(f"[FIREFOX] Could not start the download: {e}")
        raise UserMessage(FIREFOX_DOWNLOAD_FAILED) from None
    if result.returncode != 0:
        print("[FIREFOX] Download failed:\n" + (result.stderr or result.stdout or "").strip())
        raise UserMessage(FIREFOX_DOWNLOAD_FAILED)
    print("[FIREFOX] Download complete.")


firefox = FirefoxHost()
