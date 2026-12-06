"""
Tests for context.py and the per-report state in review.py, runlog.py and messages.py.
Synthetic data only (made-up "Example Co W.L.L", CR 123456). No browser, no internet.

Run with:  python -B tests/test_context.py
"""
import json
import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import appdirs_local  # noqa: E402
import context  # noqa: E402
import messages  # noqa: E402
import review  # noqa: E402
import runlog  # noqa: E402

TIMEOUT = 10  # seconds; a thread that hangs fails the test instead of the whole run


class TempData:
    """Points SIJILAT_DATA_DIR at a fresh temp folder for one test, and restores it afterwards."""

    def __enter__(self) -> str:
        self._tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get(appdirs_local.ENV_OVERRIDE)
        os.environ[appdirs_local.ENV_OVERRIDE] = self._tmp.name
        return self._tmp.name

    def __exit__(self, *exc) -> None:
        cur = runlog.current()
        if cur is not None:
            cur.finish("error", "test cleanup")
        with runlog._lock:
            leftover = list(runlog._unfinished)
        for run in leftover:  # do not leak runs into the next test or into atexit
            run.finish("error", "test cleanup")
        review.reset()
        messages._current = "starting"
        if self._old is None:
            os.environ.pop(appdirs_local.ENV_OVERRIDE, None)
        else:
            os.environ[appdirs_local.ENV_OVERRIDE] = self._old
        self._tmp.cleanup()


def runs_written(folder: str) -> list[dict]:
    """Every run record written under the temp data folder (the layout belongs to appdirs_local)."""
    out = []
    for root, _dirs, files in os.walk(folder):
        for name in files:
            if name.startswith("runs-") and name.endswith(".jsonl"):
                with open(os.path.join(root, name), encoding="utf-8") as f:
                    out += [json.loads(line) for line in f if line.strip()]
    return out


def make_pdf(folder: str, name: str = "report.pdf") -> str:
    path = os.path.join(folder, name)
    with open(path, "wb") as f:
        f.write(b"%PDF-1.4 example")
    return path


def run_threads(*targets) -> None:
    """Runs each target on its own thread and re-raises the first failure here."""
    errors: list[BaseException] = []

    def guard(fn):
        def inner():
            try:
                fn()
            except BaseException as e:  # noqa: BLE001 - reported below
                errors.append(e)
        return inner

    threads = [threading.Thread(target=guard(t), daemon=True) for t in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join(TIMEOUT)
        assert not t.is_alive(), "a test thread did not finish"
    if errors:
        raise errors[0]


# ---------------------------------------------------------------- single-file mode unchanged

def test_single_file_mode_unchanged():
    with TempData() as tmp:
        assert context.current() is None and context.current_tag() is None
        review.reset()
        review.add(review.NOTE, "A note")
        review.add(review.BALANCE_SHEET, "Check the totals")
        review.add(review.BALANCE_SHEET, "Check the totals")  # duplicate ignored
        assert [i.page for i in review.items()] == [review.BALANCE_SHEET, review.NOTE]
        assert review.checks_count() == 1
        assert review._items is review._default.items  # the old module list is the default checklist
        assert "1. Check the totals" in review.as_text()

        run = runlog.Run.start("annual_report", make_pdf(tmp))
        assert runlog.current() is run
        second = runlog.Run.start("annual_report", make_pdf(tmp))  # still abandons the open run
        assert run.finished and runlog.current() is second
        path = review.save()
        assert path and path.startswith(second.evidence_dir())
        assert any(e["kind"] == "evidence" for e in second.events)

        messages.step("filling the balance sheet")
        assert messages.current_step() == "filling the balance sheet"
        assert messages._current == "filling the balance sheet"
        Timeout = type("TimeoutError", (Exception,), {})  # looks like Playwright's TimeoutError
        _title, text = messages.explain(Timeout("Timeout 30000ms exceeded"))
        assert "filling the balance sheet" in text, text
        second.finish("ready_for_review")
        assert runlog.current() is None


# ---------------------------------------------------------------- two reports at once

def test_two_threads_each_have_their_own_state():
    with TempData() as tmp:
        review.reset()
        messages._current = "global step"
        seen: list[tuple[str | None, str]] = []
        steps_seen: list[tuple[str | None, str]] = []
        review_cb = lambda item: seen.append((context.current_tag(), item.text))  # noqa: E731
        step_cb = lambda d: steps_seen.append((context.current_tag(), d))  # noqa: E731
        review.add_listener(review_cb)
        messages.add_listener(step_cb)
        barrier = threading.Barrier(2, timeout=TIMEOUT)
        collectors = {"a": review.Collector("a"), "b": review.Collector("b")}
        runs = {k: runlog.Run.start("annual_report", make_pdf(tmp, f"{k}.pdf"), exclusive=False) for k in "ab"}
        results: dict[str, dict] = {}

        def worker(tag):
            def go():
                with context.job(tag=tag, run=runs[tag], collector=collectors[tag]):
                    barrier.wait()  # both bound at the same time
                    messages.step(f"step of {tag}")
                    review.add(review.DETAILS, f"item of {tag}")
                    barrier.wait()  # both have written before either reads
                    results[tag] = {"step": messages.current_step(), "run": runlog.current(),
                                    "items": [i.text for i in review.items()], "tag": context.current_tag()}
                results[tag]["after"] = (context.current(), runlog.current())
            return go

        try:
            run_threads(worker("a"), worker("b"))
        finally:
            review._listeners.remove(review_cb)
            messages._listeners.remove(step_cb)

        for tag in "ab":
            r = results[tag]
            assert r["step"] == f"step of {tag}", r
            assert r["run"] is runs[tag]
            assert r["items"] == [f"item of {tag}"], r
            assert r["tag"] == tag
            assert r["after"] == (None, None)
            assert collectors[tag].to_list() == [[review.DETAILS, f"item of {tag}"]]
            assert any(e["kind"] == "review_item" for e in runs[tag].events)
        assert review.items() == []  # the default (single-file) checklist was not touched
        assert messages.current_step() == "global step"
        assert runlog.current() is None  # non-exclusive runs never become the global current run
        assert sorted(seen) == [("a", "item of a"), ("b", "item of b")]
        assert sorted(steps_seen) == [("a", "step of a"), ("b", "step of b")]


def test_nested_job_inherits_and_restores():
    with TempData() as tmp:
        c = review.Collector("r1")
        run = runlog.Run.start("postpone_letter", make_pdf(tmp), exclusive=False)
        with context.job(tag="r1", collector=c):
            messages.step("reading the letter")
            assert runlog.current() is None  # no run bound, and no global run either
            with context.job(run=run):
                assert context.current_tag() == "r1" and context.current_collector() is c
                assert runlog.current() is run
                assert messages.current_step() == "reading the letter"
                review.add(review.LETTER, "Check the date")
            assert runlog.current() is None
            assert context.current_tag() == "r1"
        assert context.current() is None
        assert c.to_list() == [[review.LETTER, "Check the date"]]
        assert review.items() == []


def test_job_without_collector_uses_default():
    with TempData():
        review.reset()
        with context.job(tag="x"):
            review.add(review.NOTE, "falls back")
        assert [i.text for i in review.items()] == ["falls back"]


# ---------------------------------------------------------------- wrap()

def test_wrap_carries_binding_to_another_thread():
    with TempData() as tmp:
        c = review.Collector("w")
        run = runlog.Run.start("annual_report", make_pdf(tmp), exclusive=False)
        out: dict = {}
        with context.job(tag="w", run=run, collector=c):
            messages.step("opening Sijilat")

            def step_on_other_thread():
                out["tag"] = context.current_tag()
                out["run"] = runlog.current()
                out["step_before"] = messages.current_step()
                messages.step("filling the details page")
                review.add(review.DETAILS, "Choose the audit firm")

            wrapped = context.wrap(step_on_other_thread)
            run_threads(wrapped)
            # the step recorded on the other thread is seen here: one shared binding
            assert messages.current_step() == "filling the details page"
        assert out == {"tag": "w", "run": run, "step_before": "opening Sijilat"}
        assert c.to_list() == [[review.DETAILS, "Choose the audit firm"]]
        assert review.items() == []
        assert messages.current_step() == "starting"


def test_wrap_hides_the_other_threads_binding_when_nothing_was_bound():
    with TempData():
        out: dict = {}
        wrapped = context.wrap(lambda: out.setdefault("tag", context.current_tag()))
        with context.job(tag="other"):
            wrapped()  # runs with nothing bound, as captured
            assert context.current_tag() == "other"  # and the caller's binding comes back
        assert out == {"tag": None}


def test_wrap_restores_binding_after_an_error():
    with TempData():
        def boom():
            messages.step("uploading the report")
            raise RuntimeError("upload failed")

        with context.job(tag="e"):
            wrapped = context.wrap(boom)
        try:
            with context.job(tag="caller"):
                wrapped()
        except RuntimeError as e:
            assert context.error_step(e) == "uploading the report"
        else:
            raise AssertionError("the error was swallowed")
        assert context.current() is None


# ---------------------------------------------------------------- explain() names the right step

def test_explain_names_the_step_of_the_report_after_the_binding_ended():
    with TempData():
        messages._current = "something global"
        Timeout = type("TimeoutError", (Exception,), {})  # looks like Playwright's TimeoutError
        try:
            with context.job(tag="t"):
                messages.step("filling the income statement")
                raise Timeout("Timeout 30000ms exceeded")
        except Timeout as e:
            error = e
        _title, text = messages.explain(error)
        assert "filling the income statement" in text, text
        assert "something global" not in text

        # an error raised from it while handling keeps the step too
        try:
            try:
                raise error
            except Timeout as inner:
                raise ValueError("wrapped") from inner
        except ValueError as outer:
            assert context.error_step(outer) == "filling the income statement"


def test_innermost_step_wins():
    with TempData():
        try:
            with context.job(tag="outer"):
                messages.step("outer step")
                with context.job(tag="inner"):
                    messages.step("inner step")
                    raise KeyError("x")
        except KeyError as e:
            assert context.error_step(e) == "inner step"


# ---------------------------------------------------------------- Collector

def test_collector_round_trip_and_save():
    with TempData() as tmp:
        c = review.Collector("j1")
        with context.job(tag="j1", collector=c):
            review.add(review.NOTE, "For information")
            review.add(review.INCOME, "Check the profit")
            review.add(review.COMPANY, "Check the CR")
        rows = c.to_list()
        assert rows == [[review.NOTE, "For information"], [review.INCOME, "Check the profit"],
                        [review.COMPANY, "Check the CR"]]
        json.dumps(rows)  # plain data, ready for a batch file
        again = review.Collector.from_list("j1", rows + [["bad"], None, [review.NOTE, "For information"]])
        assert again.tag == "j1" and again.to_list() == rows
        assert [i.page for i in again.sorted_items()] == [review.COMPANY, review.INCOME, review.NOTE]
        assert again.checks_count() == 2
        assert again.as_text() == c.as_text()

        path = os.path.join(tmp, "batches", "j1_checklist.txt")
        assert again.save(path) == path
        with open(path, encoding="utf-8") as f:
            assert "Check the profit" in f.read()
        assert review.Collector("empty").save(os.path.join(tmp, "empty.txt")) is None
        assert review.Collector("x").save() is None  # no path and no run: nothing to save with
        c.reset()
        assert c.items == []


def test_collector_save_uses_bound_run():
    with TempData() as tmp:
        run = runlog.Run.start("annual_report", make_pdf(tmp), exclusive=False)
        c = review.Collector("s")
        with context.job(tag="s", run=run, collector=c):
            review.add(review.UPLOAD, "Check the attached file")
            path = review.save()
        assert path and os.path.dirname(path) == run.evidence_dir()
        assert any(e["kind"] == "evidence" for e in run.events)


# ---------------------------------------------------------------- runlog

def test_non_exclusive_runs_do_not_abandon_each_other():
    with TempData() as tmp:
        single = runlog.Run.start("annual_report", make_pdf(tmp, "single.pdf"))
        a = runlog.Run.start("annual_report", make_pdf(tmp, "a.pdf"), exclusive=False)
        b = runlog.Run.start("postpone_letter", make_pdf(tmp, "b.pdf"), exclusive=False)
        assert not single.finished and not a.finished and not b.finished
        assert runlog.current() is single
        with runlog._lock:
            assert a in runlog._unfinished and b in runlog._unfinished  # written as abandoned at exit if left open
        with context.job(run=a):
            assert runlog.current() is a
            a.finish("ready_for_review")
            assert runlog.current() is None  # a finished bound run never falls back to another report's run
        b.finish("error", "test")
        single.finish("ready_for_review")
        outcomes = sorted((r["pdf"]["name"], r["outcome"]) for r in runs_written(tmp))
        assert outcomes == [("a.pdf", "ready_for_review"), ("b.pdf", "error"),
                            ("single.pdf", "ready_for_review")], outcomes
        assert all(r["app_version"] == runlog.APP_VERSION for r in runs_written(tmp))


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
