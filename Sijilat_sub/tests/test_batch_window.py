"""
The window in batch mode (more than one document): choosing files, Start / Stop / Start again, the sign-in pause,
'Continue last batch', the batch summary, and the wiring to the reader and the filer.

A hidden window, made-up PDFs ("Example Co W.L.L", CR 123456) and fake reading and filing: no browser, no Gemini,
nothing is sent anywhere.

Run with:  python -B tests/test_batch_window.py
"""
import os
import sys
import tempfile
import threading
import time
import traceback
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "tests")):
    if path not in sys.path:
        sys.path.insert(0, path)
os.environ["SIJILAT_DATA_DIR"] = tempfile.mkdtemp(prefix="batch_window_test_")

import tkinter as tk  # noqa: E402

import app_gui  # noqa: E402
import batch  # noqa: E402
import browser_auto  # noqa: E402
import browsers  # noqa: E402
import context  # noqa: E402
import messages  # noqa: E402
import postpone_letter  # noqa: E402
import review  # noqa: E402
from test_batch import TempData, annual_report, letter, not_a_report  # noqa: E402

REAL_OUT = sys.stdout
results: list[bool] = []


def check(name: str, ok, detail: str = "") -> None:
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail and not ok else ""), file=REAL_OUT)


class Patch:
    """Replaces attributes for the duration of a with-block."""

    def __init__(self, *triples):
        self.triples = triples

    def __enter__(self):
        self.old = [(obj, name, getattr(obj, name)) for obj, name, _ in self.triples]
        for obj, name, value in self.triples:
            setattr(obj, name, value)

    def __exit__(self, *exc):
        for obj, name, value in reversed(self.old):
            setattr(obj, name, value)


QUIET = ((app_gui.messagebox, "showinfo", lambda *a, **k: None),
         (app_gui.messagebox, "showerror", lambda *a, **k: None),
         (app_gui.messagebox, "showwarning", lambda *a, **k: None))


def make_app():
    root = tk.Tk()
    root.withdraw()
    app = app_gui.SijilatApp(root)
    sys.stdout = sys.__stdout__ = REAL_OUT
    sys.stderr = sys.__stderr__
    return root, app


def close(root):
    try:
        root.update()
        root.destroy()
    except tk.TclError:
        pass
    sys.stdout = REAL_OUT


def pump(root, until, timeout=20.0):
    """Runs the window's real event loop until the condition holds or the time is up."""
    end = time.time() + timeout

    def poll():
        if until() or time.time() > end:
            root.quit()
        else:
            root.after(20, poll)

    root.after(0, poll)
    root.mainloop()
    return until()


def idle(app):
    return not (app.worker_thread and app.worker_thread.is_alive()) and str(app.run_btn.cget("state")) == "normal"


def toplevels(root):
    return [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]


def texts(widget) -> list[str]:
    """Every label text in a window (the shown text, or the full text of a shortened one)."""
    out = []
    for child in widget.winfo_children():
        if isinstance(child, tk.Label):
            full = getattr(child, "_full_text", None)
            out.append(full[0] if full else str(child.cget("text")))
        elif isinstance(child, tk.Text):
            out.append(child.get("1.0", "end"))
        out += texts(child)
    return out


def three_reports(folder):
    return [annual_report(folder, "Report A.pdf", "Example Co W.L.L"),
            annual_report(folder, "Report B.pdf", "Sample Trading W.L.L"),
            annual_report(folder, "Report C.pdf", "Demo Holdings W.L.L")]


def fake_data(job):
    """What reading gives: a different made-up CR per file, the year always from the document."""
    n = {"Report A.pdf": "1", "Report B.pdf": "2", "Report C.pdf": "3"}.get(job.name, "9")
    return {"company_name": f"Company {n}", "cr_number": f"12345{n}", "financial_year": "2025", "pdf": job.pdf}


# ---------------------------------------------------------------- choosing documents

def test_choosing_several_files_makes_a_batch():
    with TempData() as tmp, Patch(*QUIET):
        docs = os.path.join(tmp, "docs")
        os.makedirs(docs)
        files = three_reports(docs)[:2] + [not_a_report(docs, "Invoice.pdf")]
        root, app = make_app()
        try:
            with Patch((app_gui.filedialog, "askopenfilenames", lambda **k: tuple(files))):
                app.browse_pdf()
            b = app.batch
            check("several files make a batch", b is not None and len(b.jobs) == 3)
            check("the left card counts the documents",
                  app.file_name._full_text[0] == "3 documents"
                  and "2 annual reports, 1 not recognised" in app.file_hint._full_text[0])
            check("the list shows one row per document", list(app.queue.rows) == [j.id for j in b.jobs])
            check("the Financial year option is off in a batch",
                  str(app.year_box.cget("state")) == "disabled" and app.year_note.winfo_manager() == "pack")
            check("the document type is set per document", app.doc_row.winfo_manager() == ""
                  and app.doc_batch_note.winfo_manager() == "pack")
            skipped = b.jobs[2]
            check("an unrecognised file is skipped", skipped.status == batch.SKIPPED
                  and app.queue.rows[skipped.id].state == "skipped")
            check("its type can be changed before starting", app.queue.rows[skipped.id].kind_changeable)
            app._set_kind(skipped.id, batch.ANNUAL_REPORT)
            check("changing the type queues it", skipped.status == batch.QUEUED
                  and app.queue.rows[skipped.id].state == "queued")

            first_path = b.path
            with Patch((app_gui.filedialog, "askdirectory", lambda **k: docs)):
                app.add_folder()
            check("Add a folder adds the folder's PDFs to the files not started yet (no duplicates)",
                  app.batch is not b and [j.name for j in app.batch.jobs] == ["Report A.pdf", "Report B.pdf",
                                                                               "Invoice.pdf", "Report C.pdf"]
                  and not os.path.exists(first_path))

            batch_path = app.batch.path
            with Patch((app_gui.filedialog, "askopenfilenames", lambda **k: (files[0],))):
                app.browse_pdf()
            check("one file is single-file mode, as before", app.batch is None and app.pdf_path.get() == files[0]
                  and app.steps.winfo_manager() == "pack" and str(app.year_box.cget("state")) == "readonly")
            check("a batch never started is forgotten (no 'Continue last batch' for it)",
                  not os.path.exists(batch_path) and batch.Batch.latest_unfinished() is None)
        finally:
            close(root)


# ---------------------------------------------------------------- Start, Stop, Start again

def test_stop_then_start_continues_the_same_report():
    with TempData() as tmp, Patch(*QUIET):
        files = three_reports(tmp)
        root, app = make_app()
        filed = []          # (job name, steps_done given, continue_own_draft given)
        second_blocks = threading.Event()
        second_blocks.set()
        waiting = threading.Event()

        def fake_file(job, data, hooks):
            filed.append((job.name, tuple(hooks.steps_done), hooks.continue_own_draft, data["pdf"]))
            if job.name == "Report B.pdf" and second_blocks.is_set():
                hooks.draft_started()
                hooks.step_done("company")
                hooks.step_done("details")
                waiting.set()
                while True:  # like waiting on a Sijilat page: Stop ends it at the app's next own step
                    app.check_cancelled()
                    time.sleep(0.02)
            for step in batch.STEPS:
                hooks.step_done(step)

        try:
            app._batch_read = fake_data
            app._batch_file = fake_file
            app._choose_files(files)
            b = app.batch
            app.start_worker()
            check("Start runs the batch", pump(root, waiting.is_set))
            check("the report being filed is marked current",
                  app.queue.rows[b.jobs[1].id].state == "current" and str(app.term_btn.cget("state")) == "normal")
            app.terminate_worker()
            check("Stop ends the batch", pump(root, lambda: idle(app)))
            a, bb, c = b.jobs
            check("the report saved before Stop stays saved", a.status == batch.DRAFTED)
            check("the stopped report keeps its place and steps",
                  bb.status == batch.FILING and bb.steps_done == ["company", "details"] and bb.draft_started)
            check("reports not reached are still to do", c.status in (batch.QUEUED, batch.READ, batch.READING))
            check("the window says how to carry on", app.status.cget("text") == "Stopped"
                  and "Start filing" in app.status_hint.cget("text"))
            check("the stopped report shows as stopped part-way", app.queue.rows[bb.id].state == "partial")
            wins = [w for w in toplevels(root) if w.title() == "Batch summary"]
            check("the batch summary is shown after Stop", len(wins) == 1)
            for w in wins:
                w.destroy()

            second_blocks.clear()
            filed.clear()
            app.start_worker()
            check("Start again finishes the batch", pump(root, lambda: idle(app) and b.finished()))
            names = [f[0] for f in filed]
            check("Start again continues the stopped report first, and never refiles a saved one",
                  names == ["Report B.pdf", "Report C.pdf"], str(names))
            check("it continues the same draft from the steps already done",
                  filed[0][1] == ("company", "details") and filed[0][2] is True)
            check("each report is filed with its own PDF", all(f[3] == os.path.join(tmp, f[0]) for f in filed))
            check("every report is saved as a draft", all(j.status == batch.DRAFTED for j in b.jobs))
            check("the progress reads '3 of 3 saved as drafts'",
                  app.progress_label.cget("text").startswith("3 of 3 saved as drafts"))
        finally:
            app.stop_event.set()
            close(root)


def test_choosing_the_same_files_after_stop_offers_the_stopped_batch():
    """
    After Stop, choosing the same PDFs again must not quietly start a new batch: that batch would take the stopped
    batch's own part-filled draft for someone else's. The person is asked to continue the stopped batch instead.
    """
    asked = []
    with TempData() as tmp, Patch(*QUIET, (app_gui.messagebox, "askyesno",
                                           lambda *a, **k: asked.append(a[0]) or True)):
        files = three_reports(tmp)
        root, app = make_app()
        waiting = threading.Event()

        def fake_file(job, data, hooks):
            if job.name == "Report B.pdf":
                hooks.draft_started()
                hooks.step_done("company")
                waiting.set()
                while True:
                    app.check_cancelled()
                    time.sleep(0.02)
            for step in batch.STEPS:
                hooks.step_done(step)

        try:
            app._batch_read = fake_data
            app._batch_file = fake_file
            app._choose_files(files)
            stopped = app.batch
            app.start_worker()
            pump(root, waiting.is_set)
            app.terminate_worker()
            pump(root, lambda: idle(app))
            for w in toplevels(root):
                w.destroy()
            before = set(os.listdir(batch.batches_dir()))
            app._choose_files(files)
            check("choosing the same files after Stop asks to continue the stopped batch",
                  asked == ["Continue the unfinished batch?"], str(asked))
            check("Yes shows the stopped batch, its part-filled report still its own",
                  app.batch is stopped and stopped.jobs[1].status == batch.FILING and stopped.jobs[1].draft_started)
            check("the unused new batch is not kept", set(os.listdir(batch.batches_dir())) <= before)
            asked.clear()
            others = [annual_report(tmp, "Report D.pdf", "Other Example W.L.L"),
                      annual_report(tmp, "Report E.pdf", "Another Example W.L.L")]
            app._choose_files(others)
            check("other files make a new batch without a question", not asked and app.batch is not stopped)
            asked.clear()
            app._choose_files(others + [annual_report(tmp, "Report F.pdf", "Third Example W.L.L")])
            check("files only chosen (not started) are not offered as a batch to continue",
                  not asked, str(asked))
        finally:
            app.stop_event.set()
            close(root)


def test_start_waits_for_the_old_reading():
    """After Stop the old reader may still be inside a reading: Start waits for it instead of reading twice."""
    shown = []
    with TempData() as tmp, Patch(*QUIET, (app_gui.messagebox, "showinfo", lambda *a, **k: shown.append(a[0]))):
        files = three_reports(tmp)
        root, app = make_app()
        try:
            app._choose_files(files)
            app.runner = types.SimpleNamespace(reading=lambda: True)
            app.start_batch()
            check("Start is refused while the stopped run is still reading",
                  shown == ["Still finishing the last reading"] and not app._batch_running
                  and not (app.worker_thread and app.worker_thread.is_alive()), str(shown))
        finally:
            app.stop_event.set()
            close(root)


def test_signed_out_pauses_and_carries_on():
    with TempData() as tmp, Patch(*QUIET):
        files = three_reports(tmp)[:2]
        root, app = make_app()
        attempts = []

        def fake_file(job, data, hooks):
            attempts.append(job.name)
            if job.name == "Report A.pdf" and attempts.count("Report A.pdf") == 1:
                raise RuntimeError("You have been logged out of Sijilat: the session has expired.")

        try:
            app._batch_read = fake_data
            app._batch_file = fake_file
            app._choose_files(files)
            b = app.batch
            app.start_worker()
            paused = pump(root, lambda: app.signin.winfo_manager() == "pack")
            check("signed out: the batch pauses with the sign-in banner", paused
                  and messages.SIGNED_IN_BUTTON in str(app.login_btn.cget("text"))
                  and app.status.cget("text").startswith("Paused"))
            check("the paused report is not failed", b.jobs[0].status == batch.PAUSED
                  and app.queue.rows[b.jobs[0].id].state == "partial")
            app.confirm_login()
            check("'I've signed in' carries on", pump(root, lambda: idle(app) and b.finished()))
            check("the same report is filed again, then the next",
                  attempts == ["Report A.pdf", "Report A.pdf", "Report B.pdf"], str(attempts))
            check("both are saved as drafts", all(j.status == batch.DRAFTED for j in b.jobs))
        finally:
            app.stop_event.set()
            close(root)


# ---------------------------------------------------------------- Continue last batch

def test_continue_last_batch_banner():
    with TempData() as tmp, Patch(*QUIET):
        files = three_reports(tmp)
        old = batch.Batch.new(files)
        old.jobs[0].status = batch.DRAFTED
        old.jobs[1].status, old.jobs[1].steps_done, old.jobs[1].draft_started = batch.FILING, ["company"], True
        old.save()
        root, app = make_app()
        try:
            check("an unfinished batch is offered at start-up", app.resume_bar.winfo_manager() == "pack"
                  and app.resume_title.cget("text") == "Continue last batch (1 of 3 done)")
            with Patch((app_gui.messagebox, "askyesno", lambda *a, **k: True)):
                app.discard_last_batch()
            check("Discard forgets the batch (and only the app's list)", app.resume_bar.winfo_manager() == ""
                  and batch.Batch.latest_unfinished() is None and batch.Batch.load(old.path).discarded)
        finally:
            close(root)

        again = batch.Batch.new(files)
        again.jobs[0].status = batch.DRAFTED
        again.jobs[1].status, again.jobs[1].steps_done, again.jobs[1].draft_started = batch.FILING, ["company"], True
        again.save()
        root, app = make_app()
        filed = []
        try:
            app._batch_read = fake_data
            app._batch_file = lambda job, data, hooks: filed.append((job.name, tuple(hooks.steps_done)))
            check("the newest unfinished batch is offered", app._offered is not None
                  and app._offered.id == again.id)
            app.continue_last_batch()
            check("Continue loads the batch and carries on", pump(root, lambda: idle(app) and app.batch.finished()))
            check("it continues the part-filed report first, from its steps, and skips the saved one",
                  filed == [("Report B.pdf", ("company",)), ("Report C.pdf", ())], str(filed))
        finally:
            app.stop_event.set()
            close(root)

        third = batch.Batch.new(files)
        third.jobs[0].status = batch.DRAFTED
        third.save()
        root, app = make_app()
        try:
            before = set(os.listdir(batch.batches_dir()))
            with Patch((app_gui.messagebox, "askyesno", lambda *a, **k: True)):
                app._choose_files(files)
            check("choosing the same documents again offers the unfinished batch instead",
                  app.batch is not None and app.batch.id == third.id and not app._batch_running
                  and set(os.listdir(batch.batches_dir())) == before)
        finally:
            close(root)


# ---------------------------------------------------------------- the notes at the end

def test_summary_window_lists_every_report():
    with TempData() as tmp, Patch(*QUIET):
        files = three_reports(tmp) + [not_a_report(tmp, "Invoice.pdf")]
        root, app = make_app()

        def fake_read(job):
            review.add(review.BALANCE_SHEET, f"Check the total assets of {job.name}.")
            return fake_data(job)

        def fake_file(job, data, hooks):
            review.add(review.NOTE, f"Filed from {job.name}.")
            if job.name == "Report B.pdf":
                raise browser_auto.DraftExists("Sijilat already has a draft for CR 123452, year 2025.")
            if job.name == "Report C.pdf":
                raise ValueError("an unexpected problem")

        try:
            app._batch_read = fake_read
            app._batch_file = fake_file
            app._choose_files(files)
            b = app.batch
            app.start_worker()
            check("the batch runs to the end", pump(root, lambda: idle(app) and b.finished()))
            a, bb, c, d = b.jobs
            check("one error never stops the others", a.status == batch.DRAFTED
                  and bb.status == batch.NEEDS_ATTENTION and c.status == batch.ERROR and d.status == batch.SKIPPED)
            check("each report keeps its own notes", any("Report A.pdf" in r[1] for r in a.items)
                  and not any("Report A.pdf" in r[1] for r in bb.items + c.items))
            wins = [w for w in toplevels(root) if w.title() == "Batch summary"]
            check("the batch summary window opens at the end", len(wins) == 1)
            shown = "\n".join(texts(wins[0])) if wins else ""
            check("it lists every report", all(f"{n}.  " in shown for n in range(1, 5))
                  and all(j.name in shown for j in b.jobs))
            check("with each report's status and checklist", batch.DRAFTED_NOTE in shown
                  and "Needs attention" in shown and "Skipped" in shown
                  and "Check the total assets of Report A.pdf." in shown and "Filed from Report A.pdf." in shown)
            check("it says where the drafts are", batch.WHERE_DRAFTS_ARE in shown)
            path = app._summary_path
            check("the summary is saved, and its full path is shown", path and os.path.isfile(path) and path in shown)
            with open(path, encoding="utf-8") as f:
                saved = f.read()
            check("the saved copy covers every report", all(j.name in saved for j in b.jobs))
            check("the header counts what needs the person", "1 needs attention" in app.progress_label.cget("text")
                  and "1 error" in app.progress_label.cget("text"))

            for w in wins:
                w.destroy()
            app.open_job_checklist(bb.id)
            boxes = toplevels(root)
            check("clicking a report opens its own checklist with what to do",
                  len(boxes) == 1 and "Sijilat already has a draft" in "\n".join(texts(boxes[0])))
        finally:
            app.stop_event.set()
            close(root)


def test_numbers_agree_and_read_plainly():
    """The figures people read first: no report counted twice, singular/plural right, old drafts mentioned."""
    with TempData() as tmp, Patch(*QUIET):
        files = [not_a_report(tmp, "Invoice.pdf")] + three_reports(tmp)
        old = batch.Batch.new(files)
        _, a, bb, c = old.jobs
        a.status = batch.DRAFTED
        bb.status, bb.draft_started, bb.steps_done = batch.ERROR, True, ["company"]
        c.status, c.steps_done, c.draft_started = batch.FILING, ["company"], True
        old.save()
        root, app = make_app()
        try:
            check("the banner counts an error to retry once ('1 of 3 done', '2 still to file')",
                  app.resume_title.cget("text") == "Continue last batch (1 of 3 done)"
                  and "2 still to file" in app.resume_text.cget("text"),
                  app.resume_title.cget("text") + " / " + app.resume_text.cget("text"))
            app._enter_batch_mode(app._offered)
            app._show_running_status()
            check("the heading counts the reports to file, as the progress line does",
                  app.status.cget("text").startswith("Filing 3 of 3:")
                  and app.progress_label.cget("text").startswith("1 of 3 saved as drafts"),
                  app.status.cget("text") + " / " + app.progress_label.cget("text"))
            app._show_batch_end(app.batch, "finished", None)
            check("one report: 'saved as a draft'", "1 report saved as a draft on Sijilat." in
                  app.status_hint.cget("text"), app.status_hint.cget("text"))
            wins = [w for w in toplevels(root) if w.title() == "Batch summary"]
            shown = "\n".join(texts(wins[0])) if wins else ""
            check("summary header: '1 saved as a draft'", "1 saved as a draft," in shown, shown[:200])
            check("summary says drafts older than 3 months are not checked", batch.OLD_DRAFTS_NOT_CHECKED in shown)
        finally:
            app.stop_event.set()
            close(root)

        old.jobs[2].status = batch.DRAFTED
        old.save()  # every report has an outcome, but the error (with its half-filled draft) is to be tried again
        root, app = make_app()
        try:
            check("a batch ending with an error is still offered after a restart",
                  app._offered is not None and app._offered.id == old.id
                  and app.resume_title.cget("text") == "Continue last batch (2 of 3 done)",
                  app.resume_title.cget("text"))
        finally:
            app.stop_event.set()
            close(root)


# ---------------------------------------------------------------- wiring to the reader and the filer

def test_reading_and_filing_wiring():
    """The real read_fn/file_fn of the window, with Sijilat and Gemini replaced: Firefox's thread keeps each
    report's binding, each report's own PDF is attached, and the year always comes from the document."""
    with TempData() as tmp, Patch(*QUIET):
        files = three_reports(tmp)[:2] + [letter(tmp, "Letter.pdf"), letter(tmp, "Letter no year.pdf")]
        root, app = make_app()
        seen = []

        def fake_extract(pdf):
            n = "1" if pdf.endswith("Report A.pdf") else "2"
            return types.SimpleNamespace(company_name=f"Company {n}", cr_number=f"12345{n}", financial_year="2025")

        def fake_letter(pdf, year_hint=None):
            if pdf.endswith("no year.pdf"):
                raise messages.UserMessage(postpone_letter.NO_YEAR_MESSAGE)
            return types.SimpleNamespace(company_name="Company 3", cr_number="123453", financial_year="2025",
                                         hint=year_hint)

        def fake_checks(data, pdf):
            review.add(review.INCOME, f"Figure check for {os.path.basename(pdf)}")

        def firefox_run(func, stop_event=None, cancel_in=None, cancel_exc=None):
            box = {}

            def body():
                try:
                    box["result"] = func()
                except BaseException as e:  # noqa: BLE001
                    box["error"] = e
            t = threading.Thread(target=body)
            t.start()
            t.join()
            if "error" in box:
                raise box["error"]
            return box.get("result")

        def fake_draft(data, pdf_path=None, hooks=None):
            review.add(review.UPLOAD, f"Attached {os.path.basename(pdf_path)}")
            seen.append(("draft", context.current_tag(), pdf_path, type(hooks).__name__, hooks.batch,
                         data.financial_year))
            for step in batch.STEPS:
                hooks.step_done(step)
            hooks.uploaded("abc")

        def fake_postpone(data, pdf_path, hooks=None):
            seen.append(("letter", context.current_tag(), pdf_path, type(hooks).__name__, hooks.batch, data.hint))

        try:
            with Patch((app_gui, "extract_sijilat_data", fake_extract),
                       (app_gui, "extract_postpone_letter", fake_letter),
                       (app_gui.checks, "run", fake_checks), (browsers.firefox, "run", firefox_run),
                       (app, "ensure_browser_ready", lambda: None),
                       (browser_auto, "run_sijilat_draft", fake_draft),
                       (browser_auto, "run_sijilat_postpone", fake_postpone)):
                app.browser_name.set(browsers.FIREFOX)
                app.year_override.set("2024")  # must be ignored in a batch
                app._choose_files(files)
                b = app.batch
                app.start_worker()
                check("the batch runs with the window's own reader and filer",
                      pump(root, lambda: idle(app) and b.finished()))
            a, bb, lt, no_year = b.jobs
            check("the filer runs on Firefox's thread with the report's own binding",
                  [s[1] for s in seen] == [a.id, bb.id, lt.id], str(seen))
            check("each report attaches its own PDF", [s[2] for s in seen] == [a.pdf, bb.pdf, lt.pdf])
            check("the filer gets FilingHooks with batch rules", all(s[3] == "FilingHooks" and s[4] for s in seen))
            check("the year comes from the document, never the override",
                  seen[0][5] == "2025" and a.year == "2025" and seen[2][5] is None)
            check("notes from Firefox's thread land in the right report",
                  ["Upload".lower() in r[0].lower() and "Report A.pdf" in r[1] for r in a.items].count(True) == 1
                  and not any("Report A.pdf" in r[1] for r in bb.items))
            check("figure checks land in their own report", any("Figure check for Report B.pdf" in r[1]
                                                                for r in bb.items))
            check("the uploaded file is recorded", a.uploaded_sha256 == "abc" and a.steps_done == list(batch.STEPS))
            check("a letter without a year needs attention, with batch wording",
                  no_year.status == batch.NEEDS_ATTENTION and no_year.error == app_gui.BATCH_NO_YEAR)
        finally:
            app.stop_event.set()
            close(root)


def test_single_file_mode_unchanged():
    with TempData() as tmp, Patch(*QUIET):
        pdf = annual_report(tmp, "Report A.pdf")
        root, app = make_app()
        ran = threading.Event()
        try:
            app._run_pipeline = lambda pdf, doc_type, token, stop: ran.set()
            with Patch((app_gui.filedialog, "askopenfilenames", lambda **k: (pdf,))):
                app.browse_pdf()
            app.start_worker()
            check("one file runs the single-file pipeline", pump(root, ran.is_set) and app.batch is None)
            check("no batch file is made for one file", not os.listdir(batch.batches_dir()))
        finally:
            close(root)


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for test in tests:
        try:
            test()
        except Exception:  # noqa: BLE001
            results.append(False)
            print(f"FAIL {test.__name__} raised:\n{traceback.format_exc()}", file=REAL_OUT)
    failed = results.count(False)
    print(f"\n{len(results) - failed} passed, {failed} failed", file=REAL_OUT)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
