"""
Tests for start-up, data-folder housekeeping, plain error messages and browser packaging details
(app_gui.startup, appdirs_local, messages.explain, browsers). Synthetic data only; no network calls.

Run with:  python -B tests/test_app_packaging.py
"""
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import appdirs_local  # noqa: E402
import messages  # noqa: E402

DAY = 86400


class TempData:
    """Points SIJILAT_DATA_DIR at a fresh temp folder and restores TEMP/TMP/tempfile afterwards."""

    def __enter__(self) -> str:
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = {k: os.environ.get(k) for k in (appdirs_local.ENV_OVERRIDE, "TEMP", "TMP")}
        self._tempdir = tempfile.tempdir
        self._ready = appdirs_local._temp_ready
        os.environ[appdirs_local.ENV_OVERRIDE] = os.path.join(self._tmp.name, "data")
        return os.environ[appdirs_local.ENV_OVERRIDE]

    def __exit__(self, *exc) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        tempfile.tempdir = self._tempdir
        appdirs_local._temp_ready = self._ready
        self._tmp.cleanup()


class Patch:
    """Sets attributes for one test and puts the old values back."""

    def __init__(self, *triples):
        self.triples = triples

    def __enter__(self):
        self.old = [(obj, name, getattr(obj, name)) for obj, name, _ in self.triples]
        for obj, name, value in self.triples:
            setattr(obj, name, value)

    def __exit__(self, *exc):
        for obj, name, value in reversed(self.old):
            setattr(obj, name, value)


def no_raw_text(message: str, *raw: str) -> None:
    for r in raw:
        assert r.lower() not in message.lower(), (r, message)


# ---------- messages.explain ----------

def test_explain_no_internet():
    import httpx
    messages.step("reading the audit report")
    for err in (httpx.ConnectError("[Errno 11001] getaddrinfo failed"), httpx.ConnectTimeout("timed out")):
        title, msg = messages.explain(err)
        assert title == "No internet connection", title
        no_raw_text(msg, "errno", "getaddrinfo", "httpx")
        assert "carries on from the page Sijilat" not in msg  # Sijilat was not touched yet
    # Wrapped by another library: the cause is still found
    try:
        try:
            raise httpx.ConnectError("[Errno 11001] getaddrinfo failed")
        except httpx.ConnectError as inner:
            raise RuntimeError("request failed") from inner
    except RuntimeError as outer:
        assert messages.explain(outer)[0] == "No internet connection"


def test_explain_bad_key():
    from google.genai.errors import ClientError
    messages.step("reading the audit report")
    cases = [
        ClientError(400, {"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.",
                                    "status": "INVALID_ARGUMENT"}}),
        ClientError(400, {"error": {"code": 400, "message": "API key expired. Please renew the API key.",
                                    "status": "INVALID_ARGUMENT"}}),
        ClientError(403, {"error": {"code": 403, "message": "The caller does not have permission",
                                    "status": "PERMISSION_DENIED"}}),
        ClientError(401, {"error": {"code": 401, "message": "Request had invalid authentication credentials.",
                                    "status": "UNAUTHENTICATED"}}),
    ]
    for err in cases:
        title, msg = messages.explain(err)
        assert title == "The app's reading key is not valid", (title, err)
        assert appdirs_local.env_file() in msg
        no_raw_text(msg, "INVALID_ARGUMENT", "{'error'", "400", "403")


def test_explain_missing_key_names_env_file():
    messages.step("reading the audit report")
    title, msg = messages.explain(EnvironmentError("GEMINI_API_KEY not found. Add GEMINI_API_KEY=your_key"))
    assert title == "The app is not set up yet"
    expected = os.path.join(appdirs_local.program_dir(), ".env")
    assert expected in msg and expected.endswith("\\.env" if os.name == "nt" else "/.env"), msg


def test_explain_cannot_save_in_data_folder():
    with TempData() as data:
        messages.step("reading the audit report")
        path = os.path.join(data, "cache", "abc_v3.json.tmp")
        for err in (PermissionError(13, "Permission denied", path), OSError(22, "Invalid argument", path)):
            title, msg = messages.explain(err)
            assert title == "The app cannot save its work", (title, err)
            no_raw_text(msg, "errno", path, "_v3.json")
        # A PermissionError elsewhere (e.g. the client's PDF open in another program) is not about the folder
        title, msg = messages.explain(PermissionError(13, "Permission denied", "C:/Somewhere/report.pdf"))
        assert title == "A file could not be opened", title
        no_raw_text(msg, "errno", "report.pdf")


def test_explain_generic_shows_no_python_text():
    messages.step("reading the audit report")
    title, msg = messages.explain(KeyError("balance_sheet_items[3]['value']"))
    assert title == "Something went wrong"
    no_raw_text(msg, "keyerror", "balance_sheet_items", "traceback")
    assert "log" in msg and "carries on from the page Sijilat" not in msg
    messages.step("filling the balance sheet")
    title, msg = messages.explain(ValueError("Radios on page: [{'id': 'rb1'}]"))
    no_raw_text(msg, "radios on page", "rb1")
    assert messages.RETRY in msg  # on a Sijilat step the app does carry on from Sijilat's page


def test_explain_keeps_user_message_and_python_timeout_is_not_sijilat():
    messages.step("filling the balance sheet")
    assert messages.explain(messages.UserMessage("Choose the year and press 1."))[1] == "Choose the year and press 1."
    assert messages.explain(TimeoutError("timed out"))[0] != "Sijilat did not respond in time"


# ---------- browsers ----------

def test_firefox_download_failure_is_plain():
    import browsers
    stack = "at TCPConnectWrap.afterConnect [as oncomplete] (node:net:2083:16) { errno: -4078, code: 'ECONNREFUSED' }"
    failed = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr=stack)

    def hang(*a, **k):
        assert k.get("timeout"), "the download must have a timeout"
        raise subprocess.TimeoutExpired(cmd="install", timeout=k["timeout"])

    for fake in (lambda *a, **k: failed, hang):
        with Patch((browsers.subprocess, "run", fake)):
            try:
                browsers._install_firefox()
                raise AssertionError("expected UserMessage")
            except messages.UserMessage as e:
                title, msg = messages.explain(e)
                assert title == "Cannot continue"
                assert "Firefox" in msg and "Chrome" in msg and "internet" in msg
                no_raw_text(msg, "ECONNREFUSED", "TCPConnectWrap", "node:net", "TimeoutExpired")


def test_chrome_skips_first_run_pages():
    import browsers
    for name in (browsers.CHROME, browsers.EDGE):
        args = browsers.CHROMIUM[name]["args"]
        assert "--no-first-run" in args and "--no-default-browser-check" in args, name


def test_connect_disconnects_even_on_error():
    """close() over CDP only disconnects (the window stays open); it must run even when a step fails."""
    import browsers
    closed = []

    class FakeBrowser:
        contexts = []

        def close(self):
            closed.append(True)

    class FakePlaywright:
        def __init__(self):
            self.chromium = self

        def connect_over_cdp(self, endpoint):
            return FakeBrowser()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    with Patch((browsers, "selected", browsers.EDGE), (browsers, "is_debug_running", lambda name: True),
               (browsers, "sync_playwright", FakePlaywright)):
        try:
            with browsers.connect():
                raise ValueError("step failed")
        except ValueError:
            pass
    assert closed == [True]


# ---------- appdirs_local ----------

def test_prepare_temp_dir_points_temp_inside_data():
    with TempData() as data:
        leftover = os.path.join(data, "tmp", "playwright-artifacts-old")
        os.makedirs(leftover)
        path = appdirs_local.prepare_temp_dir()
        assert path == os.path.join(data, "tmp") and os.path.isdir(path)
        assert not os.path.exists(leftover)  # last session's leftovers are emptied
        assert os.environ["TEMP"] == path and os.environ["TMP"] == path
        assert tempfile.gettempdir() == path
        with tempfile.NamedTemporaryFile(delete=False) as f:
            made = f.name
        assert os.path.dirname(made) == path
        # Calling it again (e.g. startup twice) keeps what this session already made
        assert appdirs_local.prepare_temp_dir() == path and os.path.isfile(made)
        os.remove(made)
        # A child process (Playwright's driver, the browser) inherits it
        out = subprocess.run([sys.executable, "-B", "-c", "import tempfile; print(tempfile.gettempdir())"],
                             capture_output=True, text=True).stdout.strip()
        assert os.path.normcase(out) == os.path.normcase(path), out


def test_writable_check_fails_cleanly():
    with TempData() as data:
        assert appdirs_local.check_writable() is None
        assert not [n for n in os.listdir(data) if n.startswith(".write_test")]  # probe removed
    with tempfile.TemporaryDirectory() as tmp:
        blocker = os.path.join(tmp, "not_a_folder")
        with open(blocker, "w") as f:
            f.write("x")
        os.chmod(blocker, 0o444)  # read-only, and a file where the data folder should be
        old = os.environ.get(appdirs_local.ENV_OVERRIDE)
        os.environ[appdirs_local.ENV_OVERRIDE] = os.path.join(blocker, "data")
        try:
            problem = appdirs_local.check_writable()
            assert problem and isinstance(problem, str), problem
        finally:
            if old is None:
                os.environ.pop(appdirs_local.ENV_OVERRIDE, None)
            else:
                os.environ[appdirs_local.ENV_OVERRIDE] = old
            os.chmod(blocker, 0o666)


def test_onedrive_and_network_detection():
    with tempfile.TemporaryDirectory() as tmp:
        onedrive = os.path.join(tmp, "OneDrive")
        inside = os.path.join(onedrive, "Desktop", "SijilatAssistant")
        os.makedirs(inside)
        keep = {v: os.environ.pop(v, None) for v in appdirs_local._ONEDRIVE_VARS}
        try:
            assert appdirs_local.synced_or_network(inside) is None
            os.environ["OneDriveCommercial"] = onedrive
            assert appdirs_local.synced_or_network(inside) == "OneDrive"
            assert appdirs_local.synced_or_network(onedrive + "Other") is None  # not a prefix match
            assert appdirs_local.synced_or_network(tmp) is None
        finally:
            for k, v in keep.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v
    assert appdirs_local.synced_or_network(r"\\server\share\SijilatAssistant") == "network"
    assert appdirs_local.synced_or_network(r"\\?\UNC\server\share\app") == "network"


def test_housekeeping_deletes_only_old_upload_copies():
    with TempData() as data:
        old_time = time.time() - 8 * DAY

        def make(rel, aged):
            path = os.path.join(data, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write("x")
            if aged:
                os.utime(path, (old_time, old_time))
                os.utime(os.path.dirname(path), (old_time, old_time))
            return path

        old_copy = make("cache/upload/aaa111/report.pdf", True)
        new_copy = make("cache/upload/bbb222/report.pdf", False)
        kept = [make("runs/20260101-000000-abc/review_page.png", True),
                make("runs/runs-2026-01.jsonl", True),
                make("cache/aaa111_v3.json", True),
                make("browser-profiles/Chrome/Cookies", True)]
        assert appdirs_local.clean_upload_copies() == 1
        assert not os.path.exists(os.path.dirname(old_copy))
        assert os.path.isfile(new_copy)
        assert all(os.path.isfile(p) for p in kept)
        assert appdirs_local.clean_upload_copies() == 0


# ---------- app_gui ----------

def _tk_root():
    import tkinter as tk
    root = tk.Tk()
    root.withdraw()
    return root


def test_startup_migrates_notices_once_and_stops_when_not_writable():
    import app_gui
    shown = []
    with TempData() as data, tempfile.TemporaryDirectory() as prog:
        old_cache = os.path.join(prog, ".cache")
        os.makedirs(old_cache)
        for name in ("abc123_v2.json", "last_dir.txt", "browser.txt", "notes.txt"):
            with open(os.path.join(old_cache, name), "w", encoding="utf-8") as f:
                f.write("x")
        keep = {v: os.environ.pop(v, None) for v in appdirs_local._ONEDRIVE_VARS}
        os.environ["OneDrive"] = os.path.dirname(prog)
        root = _tk_root()
        try:
            with Patch((appdirs_local, "program_dir", lambda: prog),
                       (app_gui.messagebox, "showinfo", lambda *a, **k: shown.append(("info", a[0]))),
                       (app_gui.messagebox, "showerror", lambda *a, **k: shown.append(("error", a[0])))):
                assert app_gui.startup(root) is True
                assert sorted(os.listdir(os.path.join(data, "cache"))) == [
                    "abc123_v2.json", "browser.txt", "last_dir.txt", appdirs_local.SYNC_NOTICE_FILE]
                assert os.environ["TEMP"] == os.path.join(data, "tmp")
                assert shown == [("info", messages.SYNCED_TITLE)]
                assert app_gui.startup(root) is True  # safe to call twice; the notice is shown only once
                assert shown == [("info", messages.SYNCED_TITLE)]

                blocker = os.path.join(prog, "blocker")
                with open(blocker, "w") as f:
                    f.write("x")
                os.environ[appdirs_local.ENV_OVERRIDE] = os.path.join(blocker, "data")
                assert app_gui.startup(root) is False
                assert shown[-1] == ("error", messages.NOT_WRITABLE_TITLE)
        finally:
            root.destroy()
            for k, v in keep.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v


def test_app_builds_without_sem_map_cache_dir():
    import app_gui
    import sem_map
    with open(os.path.join(ROOT, "app_gui.py"), encoding="utf-8") as f:
        assert "CACHE_DIR" not in f.read()
    touched = []
    old_getattr = sem_map.__dict__.get("__getattr__")

    def trap(name):
        if name == "CACHE_DIR":
            touched.append(name)
        if old_getattr:
            return old_getattr(name)
        raise AttributeError(name)

    with TempData() as data:
        os.makedirs(os.path.join(data, "cache"))
        with open(os.path.join(data, "cache", "browser.txt"), "w", encoding="utf-8") as f:
            f.write("Microsoft Edge")
        sem_map.__getattr__ = trap
        out, err = sys.stdout, sys.stderr
        root = _tk_root()
        try:
            app = app_gui.SijilatApp(root)
            assert app.browser_name.get() == "Microsoft Edge"
            app_gui.save_setting(app_gui.LAST_DIR_FILE, "C:/Example")
            assert app_gui.load_setting(app_gui.LAST_DIR_FILE) == "C:/Example"
        finally:
            sys.stdout, sys.stderr = out, err
            _close(root)
            if old_getattr:
                sem_map.__getattr__ = old_getattr
            else:
                del sem_map.__getattr__
    assert not touched


def test_settings_write_failure_only_logs():
    import app_gui
    with tempfile.TemporaryDirectory() as tmp:
        blocker = os.path.join(tmp, "blocker")
        with open(blocker, "w") as f:
            f.write("x")
        old = os.environ.get(appdirs_local.ENV_OVERRIDE)
        os.environ[appdirs_local.ENV_OVERRIDE] = os.path.join(blocker, "data")
        try:
            app_gui.save_setting(app_gui.BROWSER_FILE, "Firefox")  # must not raise
            assert app_gui.load_setting(app_gui.BROWSER_FILE) == ""
        finally:
            if old is None:
                os.environ.pop(appdirs_local.ENV_OVERRIDE, None)
            else:
                os.environ[appdirs_local.ENV_OVERRIDE] = old


def _close(root) -> None:
    """Runs pending log-box updates first, so Tk does not complain about callbacks on a destroyed window."""
    root.update()
    root.destroy()


def _app_with(data):
    import app_gui
    root = _tk_root()
    app = app_gui.SijilatApp(root)
    return app_gui, root, app


def test_stop_with_items_shows_one_checklist_window():
    """A stop with things already on the checklist shows them in one window headed by the stop reason."""
    import tkinter as tk
    import review
    errors = []
    with TempData() as data:
        pdf = os.path.join(data, "..", "example.pdf")
        with open(pdf, "wb") as f:
            f.write(b"%PDF-1.4 synthetic")
        out, err = sys.stdout, sys.stderr
        app_gui, root, app = _app_with(data)

        noted = [True]

        def stops(path):
            if noted[0]:
                review.add(review.BALANCE_SHEET, "Example line: the figure differs from the report.")
            raise messages.UserMessage("Sijilat would not accept the balance sheet. Correct the lines below.")

        try:
            with Patch((app_gui, "extract_sijilat_data", stops),
                       (app_gui.messagebox, "showerror", lambda *a, **k: errors.append(a))):
                app.run_pipeline(pdf, app_gui.DOC_ANNUAL_REPORT)
                root.update()
                windows = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
                assert len(windows) == 1 and windows[0].title() == "Cannot continue", windows
                assert not errors  # no separate bare error dialog

                noted[0] = False  # no items: the plain error dialog as before
                app.run_pipeline(pdf, app_gui.DOC_ANNUAL_REPORT)
                root.update()
                assert len(errors) == 1 and errors[0][0] == "Cannot continue"
        finally:
            sys.stdout, sys.stderr = out, err
            _close(root)
            review.reset()


def test_postpone_passes_filing_year_as_hint():
    calls = []

    class Letter:
        financial_year = "2025"

    def fake_extract(pdf, year_hint=None):
        calls.append(year_hint)
        return Letter()

    with TempData() as data:
        out, err = sys.stdout, sys.stderr
        app_gui, root, app = _app_with(data)
        try:
            with Patch((app_gui, "extract_postpone_letter", fake_extract),
                       (app, "run_in_browser", lambda step: None)):
                app.run_postpone_pipeline("letter.pdf")
                app.year_override.set("2024")
                app.run_postpone_pipeline("letter.pdf")
            assert calls == [None, "2024"], calls
        finally:
            sys.stdout, sys.stderr = out, err
            _close(root)


if __name__ == "__main__":
    failed = 0
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {type(e).__name__}: {e}")
    print(f"{len(tests) - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
