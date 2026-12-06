"""
Stop, then start again without closing the app.

Uses a hidden window, made-up files and a local test page in headless Edge; nothing is sent anywhere.
Run: python -B tests/test_stop.py
"""
import os
import sys
import tempfile
import threading
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["SIJILAT_DATA_DIR"] = tempfile.mkdtemp(prefix="stop_test_")

import tkinter as tk  # noqa: E402
import app_gui  # noqa: E402
import browser_auto  # noqa: E402
import browsers  # noqa: E402
import runlog  # noqa: E402

REAL_OUT = sys.stdout
results = []

# A stand-in for a library (like Playwright): its code is not the app's own, so Stop must never fire inside it
fakelib = types.ModuleType("fakelib")
exec("import time\ndef slow_call(seconds):\n    time.sleep(seconds)\n    return True\n", fakelib.__dict__)


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""), file=REAL_OUT)


def make_app():
    root = tk.Tk()
    root.withdraw()
    app = app_gui.SijilatApp(root)
    sys.stdout = sys.__stdout__ = REAL_OUT
    app.pdf_path.set(__file__)  # any existing file; the work itself is replaced below
    app_gui.messagebox.showerror = lambda *a, **k: None
    app.show_checklist = lambda *a, **k: None
    return root, app


def pump(root, until, timeout=30.0):
    """Runs the window's real event loop (as in the app) until the condition holds or the time is up."""
    end = time.time() + timeout

    def poll():
        if until() or time.time() > end:
            root.quit()
        else:
            root.after(20, poll)

    root.after(0, poll)
    root.mainloop()
    return until()


def test_stop_between_library_calls_and_start_again():
    root, app = make_app()
    calls = []

    class FakePage:  # browser_auto._wait_until (the app's own loop) around a slow library call
        def wait_for_timeout(self, ms):
            calls.append(1)
            fakelib.slow_call(ms / 1000)

    app._run_pipeline = lambda pdf, doc_type, token, stop: browser_auto._wait_until(
        FakePage(), lambda: False, timeout_ms=20000, step_ms=50)
    app.start_worker()
    pump(root, lambda: len(calls) > 3)
    started = time.time()
    app.terminate_worker()
    ended = pump(root, lambda: not app.worker_thread.is_alive(), timeout=5)
    check("Stop ends the run within a second", ended and time.time() - started < 1.5,
          f"{time.time() - started:.2f}s")
    pump(root, lambda: str(app.run_btn.cget("state")) == "normal", timeout=2)
    check("Start is available again after Stop", str(app.run_btn.cget("state")) == "normal")
    check("Stop greys out again", str(app.term_btn.cget("state")) == "disabled")

    # second run in the same window completes
    finished = threading.Event()
    app._run_pipeline = lambda pdf, doc_type, token, stop: finished.set()
    app.start_worker()
    check("a new run starts in the same window", pump(root, finished.is_set, timeout=5))
    pump(root, lambda: str(app.run_btn.cget("state")) == "normal", timeout=3)
    check("and the window is ready afterwards", str(app.run_btn.cget("state")) == "normal")
    root.destroy()


def test_stop_never_fires_inside_a_library():
    stop = threading.Event()
    stop.set()
    raised = []
    tracer = browsers.cancel_tracer(stop, app_gui.OWN_MODULES, app_gui.AutomationTerminated)
    sys.settrace(tracer)
    try:
        fakelib.slow_call(0.01)  # library code: must run to the end
        raised.append("library finished")
        x = 1  # noqa: F841 - first line of our own code: Stop happens here
    except app_gui.AutomationTerminated:
        raised.append("stopped")
    finally:
        sys.settrace(None)
    # this function is in the test module, not the app, so emulate by calling app code
    sys.settrace(browsers.cancel_tracer(stop, app_gui.OWN_MODULES, app_gui.AutomationTerminated))
    try:
        app_gui.load_setting("nothing.txt")
        raised.append("app code finished")
    except app_gui.AutomationTerminated:
        raised.append("stopped in app code")
    finally:
        sys.settrace(None)
    check("Stop never interrupts library code", raised[0] == "library finished", str(raised))
    check("Stop takes effect in the app's own code", "stopped in app code" in raised, str(raised))


def test_stop_during_a_real_browser_wait():
    """The case from the screenshot: Stop while the app waits on a Sijilat page. It must end, not hang."""
    from playwright.sync_api import sync_playwright

    root, app = make_app()
    waiting = threading.Event()
    outcome = {}

    def work():
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page()
            page.set_content("<h1>Upload Documents</h1>")
            waiting.set()
            browser_auto._wait_until(page, lambda: False, timeout_ms=20000)  # a page that never changes
            browser.close()
        outcome["left"] = "normally"

    def fake_pipeline(pdf, doc_type, token, stop):
        try:
            work()
        except app_gui.AutomationTerminated:
            outcome["left"] = "stopped"
            raise

    app._run_pipeline = fake_pipeline
    app.start_worker()
    pump(root, waiting.is_set, timeout=30)
    time.sleep(0.5)
    started = time.time()
    app.terminate_worker()
    ended = pump(root, lambda: not app.worker_thread.is_alive(), timeout=10)
    check("Stop during a real browser wait ends the run (no hang)", ended and outcome.get("left") == "stopped",
          f"{time.time() - started:.2f}s, {outcome}")
    pump(root, lambda: str(app.run_btn.cget("state")) == "normal", timeout=2)
    check("and Start is available again", str(app.run_btn.cget("state")) == "normal")
    root.destroy()


def test_window_freed_if_a_run_never_answers():
    root, app = make_app()
    app_gui.STOP_GRACE_MS = 500
    release = threading.Event()
    second_done = threading.Event()

    def stuck(pdf, doc_type, token, stop):
        fakelib.slow_call(0)  # library code that then blocks: simulated by waiting outside our modules
        fakelib.__dict__["release"] = release
        exec("release.wait(20)", fakelib.__dict__)

    app._run_pipeline = stuck
    app.start_worker()
    first = app.worker_thread
    pump(root, lambda: True, timeout=0.3)
    app.terminate_worker()
    pump(root, lambda: str(app.run_btn.cget("state")) == "normal", timeout=3)
    check("window is freed after the grace period even if Sijilat never answers",
          str(app.run_btn.cget("state")) == "normal" and first.is_alive())

    app._run_pipeline = lambda pdf, doc_type, token, stop: (second_done.set(), time.sleep(0.5))
    app.start_worker()
    pump(root, second_done.is_set, timeout=3)
    release.set()  # the old run now ends late
    pump(root, lambda: not first.is_alive(), timeout=5)
    pump(root, lambda: True, timeout=0.2)
    check("a late ending of the old run does not reset the new run",
          app.worker_thread.is_alive() is False or str(app.term_btn.cget("state")) == "normal")
    root.destroy()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                check(name, False, f"{type(e).__name__}: {e}")
    print(f"\n{sum(results)} passed, {len(results) - sum(results)} failed", file=REAL_OUT)
    sys.exit(0 if all(results) else 1)
