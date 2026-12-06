"""
Tests for batch.py: the queue of reports, its saved state, and the Runner that reads ahead and files in turn.

No browser and no Gemini: read_fn and file_fn are small fakes. PDFs are made up with pymupdf
("Example Co W.L.L", CR 123456). Nothing is sent anywhere.

Run with:  python -B tests/test_batch.py
"""
import dataclasses
import json
import os
import sys
import tempfile
import threading
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pymupdf  # noqa: E402

import appdirs_local  # noqa: E402
import batch  # noqa: E402
import messages  # noqa: E402
import review  # noqa: E402
import runlog  # noqa: E402

results: list[bool] = []


def check(name: str, ok, detail: str = "") -> None:
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail and not ok else ""))


class TempData:
    """Points SIJILAT_DATA_DIR at a fresh temp folder for one test, and restores it afterwards."""

    def __enter__(self) -> str:
        self._tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get(appdirs_local.ENV_OVERRIDE)
        os.environ[appdirs_local.ENV_OVERRIDE] = os.path.join(self._tmp.name, "data")
        return self._tmp.name

    def __exit__(self, *exc) -> None:
        with runlog._lock:
            leftover = list(runlog._unfinished)
        for run in leftover:  # do not leak runs into the next test or into atexit
            run.finish("error", "test cleanup")
        if self._old is None:
            os.environ.pop(appdirs_local.ENV_OVERRIDE, None)
        else:
            os.environ[appdirs_local.ENV_OVERRIDE] = self._old
        self._tmp.cleanup()


# ---------------------------------------------------------------- made-up documents

def make_pdf(folder: str, name: str, lines: list[str], pages: int = 1) -> str:
    path = os.path.join(folder, name)
    doc = pymupdf.open()
    for p in range(pages):
        page = doc.new_page()
        for i, line in enumerate(lines):
            page.insert_text((72, 72 + 18 * i), line)
    doc.save(path)
    doc.close()
    return path


def annual_report(folder: str, name: str, company: str = "Example Co W.L.L") -> str:
    return make_pdf(folder, name, [
        "Independent auditor's report to the shareholders of " + company,
        "In our opinion, the financial statements present fairly, in all material respects,",
        "the financial position of the company as at 31 December 2025.",
        "Statement of financial position as at 31 December 2025",
        "Total assets 1,234.500   Total equity 1,000.000",
        "Statement of profit or loss for the year ended 31 December 2025",
        f"{name}",  # makes each file's bytes (and so its SHA-256) differ
    ], pages=3)


def letter(folder: str, name: str) -> str:
    return make_pdf(folder, name, [
        "Subject: Extension request for the audit of Example Co W.L.L, C.R. No. 123456-1",
        "for the financial year ended 31 December 2025.",
        "We confirm that the audit is in progress and the report will be issued by 30 June 2026.",
        "This extension letter is issued at the request of the management.",
    ])


def not_a_report(folder: str, name: str) -> str:
    return make_pdf(folder, name, [
        "Invoice number 42 for office supplies delivered to Example Co W.L.L.",
        "Paper, pens and printer toner. Payment is due within thirty days of the invoice date.",
        "Thank you for your business. Please quote the invoice number with your payment.",
    ])


def scanned(folder: str, name: str) -> str:
    return make_pdf(folder, name, [], pages=6)


# ---------------------------------------------------------------- fakes for reading and filing

class Fake:
    """
    read_fn and file_fn stand-ins. Each report's 'data' carries the PDF path it was read from, so filing can
    prove it got the data of its own report. file_fn calls the hooks as browser_auto does.
    """

    def __init__(self, by_name: dict[str, tuple[str, str, str]], read_delay: float = 0.0):
        self.by_name = by_name           # file name -> (company, cr, year)
        self.read_delay = read_delay
        self.read_calls: list[str] = []
        self.file_calls: list[tuple[str, tuple, bool]] = []  # (name, steps_done given, continue_own_draft)
        self.steps_run: dict[str, list[str]] = {}
        self.read_errors: dict[str, BaseException] = {}
        self.file_errors: dict[tuple[str, str], list[BaseException]] = {}  # (name, before step) -> errors to raise
        self.stop_after: tuple[str, str] | None = None   # (name, step): set stop and raise after that step
        self.stop_exc: type[BaseException] | None = None
        self.stop_event: threading.Event | None = None
        self.wrong: list[str] = []
        self.max_waiting = 0
        self.runner: batch.Runner | None = None
        self.lock = threading.Lock()

    def read(self, job):
        with self.lock:
            self.read_calls.append(job.name)
            if self.runner is not None:
                self.max_waiting = max(self.max_waiting, len(self.runner._data))
        if self.read_delay:
            time.sleep(self.read_delay)
        if job.name in self.read_errors:
            raise self.read_errors[job.name]
        review.add(review.BALANCE_SHEET, f"Read note for {job.name}")
        company, cr, year = self.by_name[job.name]
        return {"company_name": company, "cr_number": cr, "financial_year": year, "pdf": job.pdf}

    def file(self, job, data, hooks):
        self.file_calls.append((job.name, tuple(hooks.steps_done), hooks.continue_own_draft))
        if data["pdf"] != job.pdf:
            self.wrong.append(job.name)
        if not hooks.continue_own_draft:
            hooks.draft_started()
        done = self.steps_run.setdefault(job.name, [])
        for step in job.steps():
            if step in hooks.steps_done:
                continue
            errs = self.file_errors.get((job.name, step))
            if errs:
                raise errs.pop(0)
            if step == "upload":
                hooks.uploaded(batch.file_sha256(job.pdf))
            review.add(review.UPLOAD if step == "upload" else review.NOTE, f"Filed {step} of {job.name}")
            done.append(step)
            hooks.step_done(step)
            if self.stop_after == (job.name, step):
                self.stop_event.set()
                raise self.stop_exc()


class Stop(BaseException):
    """Stands in for app_gui.AutomationTerminated (raised by the Stop tracer)."""


def make_runner(b, fake, stop=None, pause_fn=None, changes=None, read_ahead=2):
    stop = stop or threading.Event()
    fake.stop_event = stop
    fake.stop_exc = Stop
    changes = changes if changes is not None else []
    runner = batch.Runner(b, fake.read, fake.file, lambda job: changes.append((job.id, job.status)), stop,
                          pause_fn or (lambda job, err: True), stop_exc=Stop, read_ahead=read_ahead)
    fake.runner = runner
    return runner


def make_set(folder: str, n: int, crs=None) -> tuple[list[str], dict]:
    paths, by_name = [], {}
    for i in range(n):
        name = f"report_{i + 1}.pdf"
        paths.append(annual_report(folder, name, f"Example Co {i + 1} W.L.L"))
        cr = (crs[i] if crs else str(123450 + i))
        by_name[name] = (f"Example Co {i + 1} W.L.L", cr, "2025")
    return paths, by_name


def run_quietly(runner) -> BaseException | None:
    try:
        runner.run()
        return None
    except BaseException as e:  # noqa: BLE001
        return e


# ---------------------------------------------------------------- tests

def test_classification_and_dedupe():
    with TempData() as tmp:
        ar = annual_report(tmp, "Audit report.pdf")
        copy = os.path.join(tmp, "Same report again.pdf")
        with open(ar, "rb") as src, open(copy, "wb") as dst:
            dst.write(src.read())
        lt = letter(tmp, "Letter.pdf")
        inv = not_a_report(tmp, "Invoice.pdf")
        scan_named = scanned(tmp, "Audit FS scanned.pdf")
        scan_other = scanned(tmp, "Scan 001.pdf")
        missing = os.path.join(tmp, "missing.pdf")
        b = batch.Batch.new([ar, copy, lt, inv, scan_named, scan_other, missing])
        kinds = {j.name: j.kind for j in b.jobs}
        check("annual report recognised", kinds.get("Audit report.pdf") == batch.ANNUAL_REPORT, str(kinds))
        check("letter recognised", kinds.get("Letter.pdf") == batch.POSTPONE_LETTER, str(kinds))
        check("unrelated file not recognised", kinds.get("Invoice.pdf") == batch.UNKNOWN, str(kinds))
        check("scanned file named like an audit report counts as one",
              kinds.get("Audit FS scanned.pdf") == batch.ANNUAL_REPORT, str(kinds))
        check("scanned file with no clue is not recognised", kinds.get("Scan 001.pdf") == batch.UNKNOWN, str(kinds))
        check("the same PDF twice is added once", "Same report again.pdf" not in kinds and len(b.jobs) == 5,
              str(kinds))
        check("left-out files are listed", len(b.ignored) == 2 and copy in b.ignored and missing in b.ignored,
              str(b.ignored))
        skipped = [j for j in b.jobs if j.kind == batch.UNKNOWN]
        check("unrecognised files are skipped", all(j.status == batch.SKIPPED for j in skipped) and len(skipped) == 2)
        check("batch saved at once", os.path.isfile(b.path) and b.path.startswith(appdirs_local.data_path()))
        c = b.counts()
        check("counts by type", (c["annual_report"], c["postpone_letter"], c["unknown"], c["total"]) == (2, 1, 2, 5),
              str(c))

        fake = Fake({})
        runner = make_runner(b, fake)
        fake.by_name = {"Audit report.pdf": ("Example Co W.L.L", "123456", "2025"),
                        "Letter.pdf": ("Example Co W.L.L", "123457", "2025"),
                        "Audit FS scanned.pdf": ("Example Co B W.L.L", "123458", "2025")}
        err = run_quietly(runner)
        check("skipped files are never read or filed",
              err is None and "Invoice.pdf" not in fake.read_calls and "Scan 001.pdf" not in fake.read_calls
              and not any(n in ("Invoice.pdf", "Scan 001.pdf") for n, *_ in fake.file_calls),
              f"{err!r} {fake.read_calls}")
        check("letters follow the letter steps",
              fake.steps_run.get("Letter.pdf") == list(batch.LETTER_STEPS), str(fake.steps_run.get("Letter.pdf")))


def test_full_run_summary_and_runlog():
    with TempData() as tmp:
        paths, by_name = make_set(tmp, 4)
        b = batch.Batch.new(paths)
        fake = Fake(by_name, read_delay=0.05)
        changes: list = []
        runner = make_runner(b, fake, changes=changes)
        err = run_quietly(runner)
        check("full run returns normally", err is None, repr(err))
        check("every report saved as a draft", all(j.status == batch.DRAFTED for j in b.jobs),
              str([j.status for j in b.jobs]))
        check("filed in queue order", [n for n, *_ in fake.file_calls] == [os.path.basename(p) for p in paths])
        check("each filing got its own report's data", not fake.wrong, str(fake.wrong))
        check("read ahead keeps at most 2 reports waiting", fake.max_waiting <= 2, str(fake.max_waiting))
        check("drafted note", all(j.note == batch.DRAFTED_NOTE for j in b.jobs))
        check("company, CR and year taken from each document",
              [(j.company, j.cr, j.year) for j in b.jobs] == [by_name[j.name] for j in b.jobs])
        check("steps recorded", all(j.steps_done == list(batch.STEPS) for j in b.jobs))
        check("uploaded file's hash recorded", all(j.uploaded_sha256 == j.sha256 for j in b.jobs))
        own = all(all(row[1].endswith(j.name) for row in j.items) and len(j.items) == 1 + len(batch.STEPS)
                  for j in b.jobs)
        check("each report's checklist holds only its own notes", own, str([j.items for j in b.jobs][:1]))
        check("on_change called for each status", any(s == batch.READING for _, s in changes)
              and any(s == batch.FILING for _, s in changes) and any(s == batch.DRAFTED for _, s in changes))
        check("batch finished", b.finished() and not b.unfinished())

        text = b.summary_text()
        check("summary names every report", all(by_name[n][0] in text for n in by_name))
        check("summary has each report's checklist", all(f"Read note for {n}" in text for n in by_name))
        check("summary tells where the drafts are", batch.WHERE_DRAFTS_ARE in text)
        check("summary counts", "Saved as drafts: 4" in text, text[:300])
        path = b.save_summary()
        check("summary saved", os.path.isfile(path) and path.endswith(f"{b.id}_summary.txt"))
        per = os.listdir(os.path.join(os.path.dirname(b.path), b.id))
        check("a checklist saved per report", len(per) == 4 and all(p.endswith("_checklist.txt") for p in per),
              str(per))

        runs = runlog.read_runs()
        ready = [r for r in runs if r.get("outcome") == "ready_for_review"]
        check("one run-log run per filed report", len(ready) == 4 and len(runs) == 4, str(len(runs)))
        check("each report's run ids kept", all(len(j.run_ids) == 1 for j in b.jobs)
              and {r["run_id"] for r in runs} == {j.run_ids[0] for j in b.jobs})
        waited = all(any(s["name"] == "batch_queue_wait" for s in r["stages"]) for r in ready)
        check("time waiting in the queue is kept out of machine time", waited)
        check("run's checklist saved as evidence",
              all(any(e.get("kind") == "evidence" for e in r["events"]) for r in ready))


def test_never_redo_drafted():
    with TempData() as tmp:
        paths, by_name = make_set(tmp, 3)
        b = batch.Batch.new(paths)
        b.jobs[1].status = batch.DRAFTED
        b.jobs[1].note = batch.DRAFTED_NOTE
        b.save()
        fake = Fake(by_name)
        run_quietly(make_runner(b, fake))
        names = [n for n, *_ in fake.file_calls]
        check("a drafted report is not read or filed again",
              "report_2.pdf" not in names and "report_2.pdf" not in fake.read_calls and len(names) == 2, str(names))
        fake2 = Fake(by_name)
        err = run_quietly(make_runner(batch.Batch.load(b.path), fake2))
        check("starting a finished batch again files nothing", err is None and not fake2.file_calls
              and not fake2.read_calls, str(fake2.file_calls))


def test_resume_after_stop_at_each_step():
    for step in batch.STEPS:
        with TempData() as tmp:
            paths, by_name = make_set(tmp, 3)
            b = batch.Batch.new(paths)
            fake = Fake(by_name)
            fake.stop_after = ("report_2.pdf", step)
            err = run_quietly(make_runner(b, fake))
            j1, j2, j3 = b.jobs
            if step == "review":
                # The review page was reached: the draft is complete, so a Stop then never files it again
                check("stop after 'review': the report is saved as a draft, not filed again",
                      isinstance(err, Stop) and j2.status == batch.DRAFTED
                      and batch.Batch.load(b.path).jobs[1].status == batch.DRAFTED, f"{err!r} {j2.status}")
                fake2 = Fake(by_name)
                run_quietly(make_runner(batch.Batch.load(b.path), fake2))
                check("stop after 'review': the next Start files only the report not reached",
                      [n for n, *_ in fake2.file_calls] == ["report_3.pdf"], str(fake2.file_calls))
                continue
            ok_stop = isinstance(err, Stop) and j1.status == batch.DRAFTED and j2.status == batch.FILING
            ok_stop = ok_stop and j2.steps_done == list(batch.STEPS[: batch.STEPS.index(step) + 1])
            ok_stop = ok_stop and j3.status == batch.QUEUED and j2.draft_started
            check(f"stop after '{step}': state kept", ok_stop,
                  f"{err!r} {[(j.status, j.steps_done) for j in b.jobs]}")

            saved = batch.Batch.load(b.path)  # as after closing the app
            check(f"stop after '{step}': saved to disk", saved.jobs[1].status == batch.FILING
                  and saved.jobs[1].steps_done == j2.steps_done and saved.jobs[2].status == batch.QUEUED)
            check(f"stop after '{step}': offered as 'Continue last batch'",
                  (batch.Batch.latest_unfinished() or batch.Batch("x", "", [], "")).id == b.id)

            fake2 = Fake(by_name)
            err2 = run_quietly(make_runner(saved, fake2))
            first = fake2.file_calls[0] if fake2.file_calls else None
            check(f"stop after '{step}': continues that report first, from that step",
                  err2 is None and first == ("report_2.pdf", tuple(j2.steps_done), True),
                  f"{err2!r} {fake2.file_calls}")
            redone = [s for s in fake2.steps_run.get("report_2.pdf", []) if s in j2.steps_done]
            check(f"stop after '{step}': no step done twice", not redone, str(redone))
            check(f"stop after '{step}': all drafted, report 1 not redone",
                  all(j.status == batch.DRAFTED for j in saved.jobs)
                  and "report_1.pdf" not in [n for n, *_ in fake2.file_calls])


def test_stop_between_reports_and_from_errors():
    with TempData() as tmp:
        paths, by_name = make_set(tmp, 3)
        b = batch.Batch.new(paths)
        stop = threading.Event()
        fake = Fake(by_name)
        orig = fake.file

        def file_then_stop(job, data, hooks):
            orig(job, data, hooks)
            if job.name == "report_1.pdf":
                stop.set()  # Stop pressed just as report 1 finished

        runner = make_runner(b, fake, stop=stop)
        runner.file_fn = file_then_stop
        err = run_quietly(runner)
        check("stop between reports raises the stop exception", isinstance(err, Stop), repr(err))
        check("stop between reports: report 1 drafted, the rest waiting",
              [j.status for j in b.jobs] == [batch.DRAFTED, batch.QUEUED, batch.QUEUED],
              str([j.status for j in b.jobs]))

        # An ordinary error that happens because Stop was pressed counts as a stop, not as the report's error
        stop2 = threading.Event()
        fake2 = Fake(by_name)

        def broken_by_stop(job, data, hooks):
            stop2.set()
            raise RuntimeError("Target page, context or browser has been closed")

        runner2 = make_runner(b, fake2, stop=stop2)
        runner2.file_fn = broken_by_stop
        err2 = run_quietly(runner2)
        check("an error after Stop is a stop", isinstance(err2, Stop) and b.jobs[1].status == batch.FILING,
              f"{err2!r} {b.jobs[1].status}")

        stop3 = threading.Event()
        stop3.set()
        fake3 = Fake(by_name)
        err3 = run_quietly(make_runner(b, fake3, stop=stop3))
        check("Start with Stop already set does nothing", isinstance(err3, Stop) and not fake3.file_calls)


def test_stop_as_filing_ends_keeps_the_draft():
    """
    Stop pressed after the review page was reached but before file_fn returned (the filer's closing lines, the
    run log's clean-up): the report is DRAFTED and its run ready_for_review, and the next Start never files it.
    The window's real Stop tracer raises on the app's next own line, as it does on the filing thread.
    """
    import browsers
    with TempData() as tmp:
        paths, by_name = make_set(tmp, 2)
        b = batch.Batch.new(paths)
        stop = threading.Event()
        fake = Fake(by_name)
        orig = fake.file

        def file_fn(job, data, hooks):
            orig(job, data, hooks)          # every step done, 'review' reported
            if job.name == "report_1.pdf":
                stop.set()                  # Stop lands now; the tracer raises on the next own line
            _ = job.name                    # (an own line after the stop)

        runner = make_runner(b, fake, stop=stop)
        runner.file_fn = file_fn
        out = {}

        def work():
            sys.settrace(browsers.cancel_tracer(stop, {"__main__", __name__}, Stop))
            try:
                out["err"] = run_quietly(runner)
            finally:
                sys.settrace(None)

        t = threading.Thread(target=work)
        t.start()
        t.join(20)
        j1 = b.jobs[0]
        check("stop after the review page: the report is saved as a draft",
              isinstance(out.get("err"), Stop) and j1.status == batch.DRAFTED
              and batch.Batch.load(b.path).jobs[0].status == batch.DRAFTED, f"{out.get('err')!r} {j1.status}")
        runs = {r["run_id"]: r for r in runlog.read_runs()}
        check("its run is ready_for_review, not stopped_by_user",
              [runs[i]["outcome"] for i in j1.run_ids if i in runs] == ["ready_for_review"])
        fake2 = Fake(by_name)
        run_quietly(make_runner(batch.Batch.load(b.path), fake2))
        check("the next Start does not read or file it again",
              "report_1.pdf" not in fake2.read_calls and [n for n, *_ in fake2.file_calls] == ["report_2.pdf"],
              f"{fake2.read_calls} {fake2.file_calls}")

        # An ordinary error after the review page (e.g. saving the evidence) does not make it an error either
        os.makedirs(os.path.join(tmp, "two"))
        paths2, by_name2 = make_set(os.path.join(tmp, "two"), 1)
        b2 = batch.Batch.new(paths2)
        fake3 = Fake(by_name2)
        orig3 = fake3.file

        def file_then_fail(job, data, hooks):
            orig3(job, data, hooks)
            raise OSError("could not write the review page screenshot")

        runner3 = make_runner(b2, fake3)
        runner3.file_fn = file_then_fail
        err3 = run_quietly(runner3)
        check("an error after the review page leaves the report saved as a draft",
              err3 is None and b2.jobs[0].status == batch.DRAFTED, f"{err3!r} {b2.jobs[0].status}")

        # Saved at the review page, then the app closed before it was marked: loading marks it drafted
        b2.jobs[0].status = batch.FILING
        b2.save()
        check("a saved report that reached the review page loads as drafted",
              batch.Batch.load(b2.path).jobs[0].status == batch.DRAFTED)


def test_duplicate_found_later_in_queue():
    """
    A report whose reading failed is read again on the next Start, after a later report with the same CR and year
    was filed (or part-filed): it must not become a second application for that CR and year.
    """
    timeout = TimeoutError("The read operation timed out")
    with TempData() as tmp:
        paths, by_name = make_set(tmp, 2, crs=["123456", "123456"])
        b = batch.Batch.new(paths)
        fake = Fake(by_name)
        fake.read_errors["report_1.pdf"] = timeout
        run_quietly(make_runner(b, fake))
        j1, j2 = b.jobs
        check("run 1: the first report failed to read, the second was filed",
              j1.status == batch.ERROR and j2.status == batch.DRAFTED, str([j.status for j in b.jobs]))
        fake2 = Fake(by_name)
        run_quietly(make_runner(batch.Batch.load(b.path), fake2))
        saved = batch.Batch.load(b.path)
        check("run 2: the first report is not filed as a second application",
              not fake2.file_calls and saved.jobs[0].status == batch.NEEDS_ATTENTION
              and saved.jobs[0].duplicate_of == j2.id, f"{fake2.file_calls} {saved.jobs[0].status}")

    with TempData() as tmp:
        paths, by_name = make_set(tmp, 2, crs=["123456", "123456"])
        b = batch.Batch.new(paths)
        fake = Fake(by_name)
        fake.read_errors["report_1.pdf"] = timeout
        fake.stop_after = ("report_2.pdf", "details")
        run_quietly(make_runner(b, fake))
        check("part-filed variant: report 2 stopped part-way",
              b.jobs[1].status == batch.FILING and b.jobs[0].status == batch.ERROR)
        fake2 = Fake(by_name)
        run_quietly(make_runner(batch.Batch.load(b.path), fake2))
        check("part-filed variant: report 2 is continued and report 1 is not filed",
              [(n, c) for n, _, c in fake2.file_calls] == [("report_2.pdf", True)], str(fake2.file_calls))


def test_stop_ends_reading():
    """
    Stop also ends a reading in progress (the window's tracer runs on the reader thread through reader_init), and
    reading() says whether the old reader is still busy, so a new Start can wait for it.
    """
    import browsers
    with TempData() as tmp:
        paths, by_name = make_set(tmp, 2)
        b = batch.Batch.new(paths)
        stop = threading.Event()
        finished_reads = []

        def slow_read(job):
            for _ in range(150):  # about 3 s of the app's own lines (as between Gemini calls)
                time.sleep(0.02)
            finished_reads.append(job.name)
            return Fake(by_name).read(job)

        fake = Fake(by_name)
        runner = batch.Runner(b, slow_read, fake.file, lambda job: None, stop, lambda job, err: True, stop_exc=Stop,
                              reader_init=lambda: sys.settrace(
                                  browsers.cancel_tracer(stop, {"__main__", __name__}, Stop)))
        t = threading.Thread(target=lambda: run_quietly(runner))
        t.start()
        time.sleep(0.3)
        check("reading() is true while a report is being read", runner.reading())
        stop.set()
        t.join(5)
        end = time.time() + 2
        while runner.reading() and time.time() < end:
            time.sleep(0.02)
        check("Stop ends the reading at the next own line", not runner.reading() and not finished_reads,
              str(finished_reads))
        check("the report being read goes back to the queue", b.jobs[0].status == batch.QUEUED, b.jobs[0].status)


def test_pause_and_retry():
    with TempData() as tmp:
        paths, by_name = make_set(tmp, 2)
        b = batch.Batch.new(paths)
        fake = Fake(by_name)
        fake.file_errors[("report_1.pdf", "bs")] = [RuntimeError(
            "Sijilat is logged out in the automation Edge window (the session has expired).")]
        pauses: list = []
        statuses: list = []

        def pause_fn(job, error):
            pauses.append((job.name, batch.pause_reason(error)))
            statuses.append(job.status)
            return True

        err = run_quietly(make_runner(b, fake, pause_fn=pause_fn))
        check("signed out: paused once, then carried on", err is None and pauses == [("report_1.pdf", "signed_out")],
              f"{err!r} {pauses}")
        check("status was PAUSED while waiting", statuses == [batch.PAUSED])
        retry = [c for c in fake.file_calls if c[0] == "report_1.pdf"]
        check("the same report retried from where it was",
              len(retry) == 2 and retry[1] == ("report_1.pdf", ("company", "details"), True), str(retry))
        check("both drafted after the pause", all(j.status == batch.DRAFTED for j in b.jobs))
        runs = runlog.read_runs()
        r1 = next(r for r in runs if r["run_id"] == b.jobs[0].run_ids[0])
        check("the pause counts as the person's time",
              any(s["name"] == "signin_pause_wait" and s["human"] for s in r1["stages"]))

        # pause_fn False: the batch stops, the report keeps its place
        sub = os.path.join(tmp, "second")
        os.makedirs(sub)
        paths2, by2 = make_set(sub, 2)
        b2 = batch.Batch.new(paths2)
        fake2 = Fake(by2)
        fake2.file_errors[("report_1.pdf", "details")] = [RuntimeError("Browser has been disconnected")]
        err2 = run_quietly(make_runner(b2, fake2, pause_fn=lambda job, e: False))
        check("pause refused: the batch stops", isinstance(err2, Stop), repr(err2))
        check("pause refused: report keeps FILING and its steps",
              b2.jobs[0].status == batch.FILING and b2.jobs[0].steps_done == ["company"]
              and b2.jobs[1].status == batch.QUEUED, str([(j.status, j.steps_done) for j in b2.jobs]))

    check("pause reasons",
          batch.pause_reason(RuntimeError("Target closed")) == "window_closed"
          and batch.pause_reason(RuntimeError("page.goto: net::ERR_INTERNET_DISCONNECTED")) == "offline"
          and batch.pause_reason(ValueError("Balance sheet does not balance")) is None
          and batch.is_pause_error(RuntimeError("Sijilat is logged out")))


class DraftExists(messages.UserMessage):
    """Stands in for browser_auto.DraftExists."""


def test_error_isolation():
    with TempData() as tmp:
        paths, by_name = make_set(tmp, 6)
        b = batch.Batch.new(paths)
        fake = Fake(by_name)
        fake.read_errors["report_2.pdf"] = RuntimeError("unexpected reading fault")
        fake.read_errors["report_3.pdf"] = messages.UserMessage("The app could not read the figures in this report.")
        fake.file_errors[("report_4.pdf", "pnl")] = [ValueError("boom")]
        fake.file_errors[("report_5.pdf", "company")] = [DraftExists(
            "Sijilat already has a draft for CR 123454, year 2025. Open it from Sijilat's Annual Report page, or "
            "delete it there, then press Start filing to include this report.")]
        fake.file_errors[("report_6.pdf", "upload")] = [messages.UserMessage(
            "The figures and details are already filled in on Sijilat. Only the file is missing: the report is "
            "larger than Sijilat's 2 MB limit, and the app could not make it small enough.")]
        err = run_quietly(make_runner(b, fake))
        st = {j.name: j for j in b.jobs}
        check("errors do not stop the batch", err is None and st["report_1.pdf"].status == batch.DRAFTED, repr(err))
        check("reading fault -> Error with a plain message", st["report_2.pdf"].status == batch.ERROR
              and st["report_2.pdf"].error and "Traceback" not in st["report_2.pdf"].error)
        check("plain reading message -> Needs attention",
              st["report_3.pdf"].status == batch.NEEDS_ATTENTION and st["report_3.pdf"].retryable)
        check("filing fault -> Error, steps kept", st["report_4.pdf"].status == batch.ERROR
              and st["report_4.pdf"].steps_done == ["company", "details", "bs"])
        check("draft already on Sijilat -> Needs attention with its plain text",
              st["report_5.pdf"].status == batch.NEEDS_ATTENTION and "already has a draft" in st["report_5.pdf"].error
              and st["report_5.pdf"].retryable, st["report_5.pdf"].error)
        check("file too big -> Needs attention, not retried",
              st["report_6.pdf"].status == batch.NEEDS_ATTENTION and not st["report_6.pdf"].retryable)
        check("errored reports were not filed", not any(n in ("report_2.pdf", "report_3.pdf")
                                                         for n, *_ in fake.file_calls))
        text = b.summary_text()
        check("summary explains each problem", "already has a draft" in text and "2 MB limit" in text
              and "unfinished draft for this report is on Sijilat" in text)
        check("batch counts as finished (each report has an outcome)", b.finished())
        check("next Start retries errors and retryable notes only",
              {j.name for j in b.unfinished()} == {"report_2.pdf", "report_3.pdf", "report_4.pdf", "report_5.pdf"})

        fake2 = Fake(by_name)
        err2 = run_quietly(make_runner(b, fake2))
        filed = {n: (given, own) for n, given, own in fake2.file_calls}
        check("retry: all retried reports drafted", err2 is None and all(
            st[n].status == batch.DRAFTED for n in ("report_2.pdf", "report_3.pdf", "report_4.pdf", "report_5.pdf")),
            str({n: j.status for n, j in st.items()}))
        check("retry: a part-filed report continues its own draft",
              filed.get("report_4.pdf") == (("company", "details", "bs"), True), str(filed.get("report_4.pdf")))
        check("retry: the file-too-big report is left for the person", "report_6.pdf" not in filed
              and st["report_6.pdf"].status == batch.NEEDS_ATTENTION)
        check("retry: drafted reports not redone", "report_1.pdf" not in filed)


def test_duplicate_cr_and_year():
    with TempData() as tmp:
        paths, by_name = make_set(tmp, 4, crs=["123456-1", "123457", "123456", "123456"])
        by_name["report_4.pdf"] = ("Example Co W.L.L", "123456", "2024")  # another year: not a duplicate
        b = batch.Batch.new(paths)
        fake = Fake(by_name)
        run_quietly(make_runner(b, fake))
        j1, j2, j3, j4 = b.jobs
        check("same CR and year: only the first is filed",
              j1.status == batch.DRAFTED and j3.status == batch.NEEDS_ATTENTION and j3.duplicate_of == j1.id
              and "report_3.pdf" not in [n for n, *_ in fake.file_calls], str([j.status for j in b.jobs]))
        check("duplicate is not retried", not j3.retryable and j3 not in b.unfinished())
        check("same CR, other year is filed", j4.status == batch.DRAFTED)
        check("duplicate explained in the summary", "same company (CR 123456)" in b.summary_text())


def test_persistence_round_trip():
    with TempData() as tmp:
        paths, by_name = make_set(tmp, 2)
        b = batch.Batch.new(paths)
        j = b.jobs[0]
        j.status, j.steps_done, j.draft_started = batch.FILING, ["company", "details"], True
        j.items = [[review.BALANCE_SHEET, "Check total assets"], [review.NOTE, "For info"]]
        j.company, j.cr, j.year, j.run_ids = "Example Co W.L.L", "123456", "2025", ["run-1"]
        b.save()
        loaded = batch.Batch.load(b.path)
        check("round trip keeps every field", loaded.to_dict() == b.to_dict()
              and loaded.id == b.id and loaded.path == os.path.abspath(b.path))
        check("checks count skips information notes", loaded.jobs[0].checks_count() == 1)

        b.jobs[1].status = batch.READ
        b.save()
        check("a report read but not filed goes back to the queue after a restart",
              batch.Batch.load(b.path).jobs[1].status == batch.QUEUED)

        time.sleep(1.1)  # batch ids carry the second
        newer = batch.Batch.new([annual_report(tmp, "other.pdf")])
        check("latest unfinished batch is the newest", batch.Batch.latest_unfinished().id == newer.id)
        newer.discard()
        check("a discarded batch is not offered again", batch.Batch.latest_unfinished().id == b.id)
        for job in b.jobs:
            job.status = batch.DRAFTED
        b.save()
        with open(os.path.join(os.path.dirname(b.path), "broken.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        check("finished batches and damaged files are not offered", batch.Batch.latest_unfinished() is None)
        with open(b.path, encoding="utf-8") as f:
            raw = json.load(f)
        check("saved file is plain JSON with the jobs", raw["id"] == b.id and len(raw["jobs"]) == 2)
        check("no temporary files left", not [n for n in os.listdir(os.path.dirname(b.path)) if n.endswith(".tmp")])


def test_changed_or_missing_file():
    with TempData() as tmp:
        paths, by_name = make_set(tmp, 3)
        b = batch.Batch.new(paths)
        with open(paths[0], "ab") as f:
            f.write(b"\n% changed after it was added\n")
        os.remove(paths[1])
        fake = Fake(by_name)
        run_quietly(make_runner(b, fake))
        j1, j2, j3 = b.jobs
        check("a file changed after it was added is not filed",
              j1.status == batch.NEEDS_ATTENTION and "report_1.pdf" not in [n for n, *_ in fake.file_calls])
        check("a file that was moved is an error to retry", j2.status == batch.ERROR and j2 in b.unfinished())
        check("the others carry on", j3.status == batch.DRAFTED)


def test_hooks_and_set_kind():
    with TempData() as tmp:
        paths, by_name = make_set(tmp, 1)
        inv = not_a_report(tmp, "Invoice.pdf")
        b = batch.Batch.new(paths + [inv])

        @dataclasses.dataclass
        class FilingHooks:  # stands in for browser_auto.FilingHooks (no 'uploaded' field here)
            step_done: object = None
            draft_started: object = None
            continue_own_draft: bool = False
            steps_done: tuple = ()
            batch: bool = False

        runner = make_runner(b, Fake(by_name))
        b.jobs[0].steps_done = ["company"]
        b.jobs[0].draft_started = True
        h = batch.Hooks(runner, b.jobs[0]).to(FilingHooks)
        check("hooks convert to the filer's class", isinstance(h, FilingHooks) and h.batch
              and h.continue_own_draft and h.steps_done == ("company",))
        h.step_done("details")
        check("a step reported through the hooks is saved at once",
              batch.Batch.load(b.path).jobs[0].steps_done == ["company", "details"])

        skipped = b.jobs[1]
        check("an unrecognised file can be set to annual report",
              b.set_kind(skipped.id, batch.ANNUAL_REPORT) and skipped.status == batch.QUEUED)
        check("type cannot change once Sijilat was touched", not b.set_kind(b.jobs[0].id, batch.POSTPONE_LETTER))

        calls = []
        two_args = batch.Runner(b, lambda job: {}, lambda job, data: calls.append(job.id), None,
                                threading.Event(), lambda j, e: True)
        check("file_fn with two arguments is accepted", not batch._accepts_hooks(two_args.file_fn)
              and batch._accepts_hooks(lambda job, data, hooks: None))


def test_notes_name_the_reports_own_draft():
    """
    A batch moves on after a problem, so by the time the person reads a report's notes the Sijilat window shows
    another report. The notes must send them to this report's own draft, never 'the Sijilat window' or 'the page
    Sijilat is showing' (following that could attach one report's file to another report's draft).
    """
    import browser_auto

    class TimeoutError(Exception):  # noqa: A001 - stands in for Playwright's (not Python's OSError one)
        pass

    with TempData() as tmp:
        paths, by_name = make_set(tmp, 4)
        b = batch.Batch.new(paths)
        fake = Fake(by_name)
        fake.file_errors[("report_1.pdf", "bs")] = [TimeoutError("Timeout 30000ms exceeded.")]
        fake.file_errors[("report_2.pdf", "upload")] = [messages.UserMessage(
            browser_auto._attach_by_hand("Annual Report", paths[1]))]
        fake.file_errors[("report_3.pdf", "upload")] = [messages.UserMessage(
            browser_auto._too_big_to_attach("Annual Report", paths[2]))]
        err = run_quietly(make_runner(b, fake))
        j1, j2, j3, j4 = b.jobs
        check("the batch moved on to the next report", err is None and j4.status == batch.DRAFTED, repr(err))
        texts = [j1.error, j2.error, j3.error, b.summary_text()]
        check("no note sends the person to 'the Sijilat window'",
              not any("sijilat window" in t.lower() for t in texts), "\n---\n".join(texts))
        check("no note says the app carries on from the page Sijilat is showing",
              not any("carries on from the page" in t for t in texts))
        check("a timeout says Start filing reopens this report's own draft",
              "try this report again; the app reopens its own draft" in j1.error, j1.error)
        check("attach by hand: open this report's draft (its CR and year) first",
              f"click CR {j2.cr} (year {j2.year}, status 'Fill in')" in j2.error
              and "Then click ATTACH DOCUMENT" in j2.error and paths[1] in j2.error, j2.error)
        check("too big: step 2 opens this report's draft first",
              f"2. Open this report's draft first: on Sijilat's Annual Report page, click CR {j3.cr}" in j3.error
              and "2 MB limit" in j3.error and not j3.retryable, j3.error)
        check("the window's one-line note is the reworded text too", "Sijilat window" not in j2.note, j2.note)
        check("the summary says older drafts are not checked", batch.OLD_DRAFTS_NOT_CHECKED in b.summary_text())

        check("every report has an outcome", b.finished())
        offered = batch.Batch.latest_unfinished()
        check("a batch with reports to try again is still offered after a restart",
              offered is not None and offered.id == b.id and {j.name for j in offered.unfinished()}
              == {"report_1.pdf", "report_2.pdf"}, str(offered and [j.name for j in offered.unfinished()]))
        for job in (j1, j2):
            job.status, job.retryable = batch.DRAFTED, False
        b.save()
        check("only the file-too-big report left (the person attaches it): not offered",
              batch.Batch.latest_unfinished() is None)


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for test in tests:
        try:
            test()
        except Exception:  # noqa: BLE001
            results.append(False)
            print(f"FAIL {test.__name__} raised:\n{traceback.format_exc()}")
    failed = results.count(False)
    print(f"\n{len(results) - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
