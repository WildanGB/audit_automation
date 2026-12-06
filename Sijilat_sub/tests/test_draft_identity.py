"""
Tests that a batch report only ever continues, and attaches its file to, its OWN Sijilat application:
- another year's application of the same company left on screen is not taken for this report's;
- the Upload Documents page is refused when it names another financial year;
- Sijilat's own row data (DataTables: anulSeq, anulAppTyp) tells annual reports from postpone letters and
  identical-looking drafts apart, and the batch remembers which draft is its own;
- two reports for the same CR and year: only one is filed, even when the first one's reading failed once.

Reuses the mock Sijilat of tests/test_drafts.py (headless Edge, local pages only, made-up data).
Run with:  python -B tests/test_draft_identity.py
"""
import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.dirname(os.path.abspath(__file__))):
    if path not in sys.path:
        sys.path.insert(0, path)
os.environ.setdefault("SIJILAT_DATA_DIR", tempfile.mkdtemp(prefix="sijilat_test_"))  # nothing written to data/

import pymupdf  # noqa: E402

import batch  # noqa: E402
import browser_auto as ba  # noqa: E402
import test_drafts as T  # noqa: E402
from messages import UserMessage  # noqa: E402

# A stand-in for jQuery + DataTables on the mock drafts table: dt.row(tr).data() gives the row's own data, as
# Sijilat's list does (crNo, fnYear, anulSeq, anulAppTyp, status, cdNm, smitDate, crEnnm).
FAKE_DATATABLES = r"""
window.jQuery = window.$ = function (el) { return { DataTable: function () { return {
  row: function (tr) { return { data: function () {
    const a = tr.querySelector('a[href*="draft="]'); if (!a) return undefined;
    const r = CFG.drafts[+a.getAttribute('href').split('draft=')[1]];
    return {crNo: r.cr.split('-')[0], branchNo: '1', anulSeq: r.seq, anulAppTyp: r.typ, fnYear: r.year,
            status: r.code, cdNm: r.status, smitDate: r.date, crEnnm: r.name, workPage: '3', extra: {x: 1}};
  } }; } }; } }; };
window.jQuery.fn = {dataTable: {isDataTable: el => !!el && el.id === 'drafts'}};
"""


class DataTablesSite(T.Site):
    """The mock site with DataTables row data behind the drafts table."""

    def html(self, start, header, attached=""):
        return super().html(start, header, attached).replace(
            "<script>const CFG", f"<script>{FAKE_DATATABLES}</script><script>const CFG", 1)


class OtherApplicationShowing(T.Site):
    """
    The Sijilat tab first shows another application of the same company (e.g. the 2024 report's Upload
    Documents page, as the previous report left it); the Annual Report page opens normally after that.
    """

    def __init__(self, showing="upload", **kw):
        super().__init__(**kw)
        self.showing = showing
        self.main_loads = 0

    def html(self, start, header, attached=""):
        if start == self.start:  # the Annual Report page itself (not a draft opened by its link)
            self.main_loads += 1
            if self.main_loads == 1:
                start = self.showing
        return super().html(start, header, attached)


def row(seq, typ="A", year=T.YEAR, date="01/12/2026 10:00", code="1610", status="Fill in"):
    return dict(T.draft(year=year, date=date, status=status), seq=seq, typ=typ, code=code)


class SeqRecorder(T.Recorder):
    def __init__(self, own=False, steps_done=(), draft_seq=""):
        super().__init__(own=own, steps_done=steps_done)
        self.hooks.draft_seq = draft_seq
        self.hooks.draft_opened = lambda seq: self.calls.append(("draft_opened", seq))


# ------------------------------------------------------------------ another year's application on screen

def test_other_years_application_on_screen_is_not_continued():
    site = OtherApplicationShowing(drafts=[T.draft(year="2025"), T.draft(year="2024", date="05/12/2026 11:00")])
    rec = T.Recorder(own=True, steps_done=("company", "details"))
    ctx, page, error = T.run_filing(site, rec.hooks, data=T.submission(financial_year="2025"))
    try:
        assert site.main_loads >= 2, "the app carried on in the application that was on screen"
        assert error is None, f"{type(error).__name__}: {error}"
        assert site.opened == [0], site.opened  # this report's own 2025 draft, opened from Sijilat's list
        assert T.js(page, "window.__uploaded") == [os.path.basename(T.PDF)]
    finally:
        ctx.close()


def test_letter_other_years_application_on_screen_is_not_continued():
    site = OtherApplicationShowing(drafts=[T.draft(year="2025"), T.draft(year="2024", date="05/12/2026 11:00")])
    rec = T.Recorder(own=True, steps_done=("company", "details"))
    ctx, page, error = T.run_filing(site, rec.hooks, postpone=True)
    try:
        assert site.main_loads >= 2, "the app carried on in the letter application that was on screen"
        assert site.opened == [0], (site.opened, error)
    finally:
        ctx.close()


def test_upload_refuses_another_financial_year():
    ctx = T.browser().new_context()
    try:
        page = ctx.new_page()
        page.set_content(f"<html><body><div>CR No: {T.CR}-1 {T.NAME}</div><div>Financial Year: 2024</div>"
                         "<button>ATTACH DOCUMENT</button></body></html>")
        try:
            ba.confirm_upload_target(page, T.CR, T.NAME, "2025")
            raise AssertionError("another year's application was accepted")
        except UserMessage as e:
            assert "2024" in str(e) and "2025" in str(e) and "did not attach" in str(e), str(e)
        ba.confirm_upload_target(page, T.CR, T.NAME, "2024")  # its own year
        ba.confirm_upload_target(page, T.CR, T.NAME)  # no year given: as before
        page.set_content(f"<html><body><div>CR No: {T.CR}-1 {T.NAME}</div><div>Financial Year End: 31/12</div>"
                         "<button>ATTACH DOCUMENT</button></body></html>")
        ba.confirm_upload_target(page, T.CR, T.NAME, "2025")  # a year end is not a financial year
    finally:
        ctx.close()


# ------------------------------------------------------------------ Sijilat's own row data

def test_list_drafts_reads_sijilat_row_data():
    site = DataTablesSite(drafts=T.filler(12) + [row(501), row(777, typ="P", date="03/12/2026 10:00")])
    with T.opened(site) as page:
        mine = ba.list_drafts(page, T.CR)
        assert [(r.seq, r.app_type, r.status_code) for r in mine] == [("501", "A", "1610"), ("777", "P", "1610")], mine
        assert all(r.is_fill_in for r in mine)
        assert mine[0].is_type("A") and not mine[1].is_type("A") and mine[1].is_type("P")
    assert ba.DraftRow(T.CR, "", T.YEAR, T.NAME, "Fill in", 0).is_type("A")  # no row data: kept, as before


def test_a_letter_draft_does_not_block_an_annual_report():
    site = DataTablesSite(drafts=[row(777, typ="P")])  # only a postpone letter's draft for this CR and year
    rec = SeqRecorder(own=False)
    ctx, page, error = T.run_filing(site, rec.hooks)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert ("draft_started",) in rec.calls and site.opened == []
    finally:
        ctx.close()


def test_own_annual_draft_never_continues_a_letter_draft():
    newer_letter = row(777, typ="P", date="05/12/2026 14:00")
    site = DataTablesSite(drafts=[newer_letter, row(501)], attached=os.path.basename(T.PDF))
    rec = SeqRecorder(own=True, steps_done=T.ALL_STEPS)
    ctx, page, error = T.run_filing(site, rec.hooks)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert site.opened == [1], site.opened  # the annual report's draft, not the newer letter's
        assert ("draft_opened", "501") in rec.calls, rec.calls  # the batch learns which draft is its own
    finally:
        ctx.close()


def test_known_own_draft_is_opened_by_its_id():
    same = "02/12/2026"  # no time shown: the two drafts look identical in the table
    site = DataTablesSite(drafts=[row(502, date=same), row(501, date=same)], attached=os.path.basename(T.PDF))
    rec = SeqRecorder(own=True, steps_done=T.ALL_STEPS, draft_seq="501")
    ctx, page, error = T.run_filing(site, rec.hooks)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert site.opened == [1], site.opened
        notes = [t for t in T.texts(ba.review.NOTE) if "1 other saved draft" in t]
        assert len(notes) == 1 and "DELETE" in notes[0], T.texts(ba.review.NOTE)
    finally:
        ctx.close()


def test_known_own_draft_gone_means_the_others_are_not_ours():
    site = DataTablesSite(drafts=[row(502)])  # this report's draft (501) was deleted; 502 is someone else's
    rec = SeqRecorder(own=True, steps_done=T.ALL_STEPS, draft_seq="501")
    ctx, page, error = T.run_filing(site, rec.hooks)
    try:
        assert isinstance(error, ba.DraftExists), f"{type(error).__name__}: {error}"
        assert site.opened == [] and T.js(page, "window.__uploaded") is None
    finally:
        ctx.close()


def test_most_recent_breaks_ties_by_sijilat_id():
    rows = [ba.DraftRow(T.CR, "02/12/2026", T.YEAR, T.NAME, "Fill in", 0, seq="9"),
            ba.DraftRow(T.CR, "02/12/2026", T.YEAR, T.NAME, "Fill in", 1, seq="12")]
    assert ba.most_recent(rows).seq == "12"


# ------------------------------------------------------------------ the batch: one filing per CR and year

_tmp = tempfile.mkdtemp(prefix="sijilat_identity_")


def _report_pdf(name: str) -> str:
    path = os.path.join(_tmp, name)
    doc = pymupdf.open()
    for _ in range(3):
        pg = doc.new_page()
        for i, line in enumerate(["Independent auditor's report to Example Co W.L.L",
                                  "In our opinion the financial statements present fairly",
                                  "Statement of financial position", name]):
            pg.insert_text((72, 72 + 18 * i), line)
    doc.save(path)
    doc.close()
    return path


def test_same_cr_and_year_filed_once_when_the_first_read_failed():
    b = batch.Batch.new([_report_pdf("first.pdf"), _report_pdf("second.pdf")])
    failed_once, filed = [], []

    def read_fn(job):
        if job.name == "first.pdf" and not failed_once:
            failed_once.append(job.id)
            raise RuntimeError("temporary reading failure")
        return {"company_name": T.NAME, "cr_number": T.CR, "financial_year": T.YEAR}

    def file_fn(job, data, hooks):
        filed.append(job.name)
        hooks.draft_started()
        for s in batch.STEPS:
            hooks.step_done(s)

    for _ in range(2):  # the first Start, then Start again to retry the report whose reading failed
        batch.Runner(b, read_fn, file_fn, lambda j: None, threading.Event(), lambda j, e: True).run()
    first, second = b.jobs
    assert filed == ["second.pdf"], filed  # never a second application for the same CR and year
    assert second.status == batch.DRAFTED
    assert first.status == batch.NEEDS_ATTENTION and first.duplicate_of == second.id, (first.status, first.duplicate_of)


def test_draft_id_is_remembered_and_passed_back():
    b = batch.Batch.new([_report_pdf("own.pdf")])
    seen = []

    def file_fn(job, data, hooks):
        h = hooks.to(ba.FilingHooks)
        seen.append((h.draft_seq, h.continue_own_draft))
        h.draft_started()
        h.draft_opened("501")
        if len(seen) == 1:
            raise UserMessage("Sijilat did not accept the balance sheet.")
        for s in batch.STEPS:
            h.step_done(s)

    read = lambda job: {"company_name": T.NAME, "cr_number": T.CR, "financial_year": T.YEAR}  # noqa: E731
    for _ in range(2):
        batch.Runner(b, read, file_fn, lambda j: None, threading.Event(), lambda j, e: True).run()
    assert seen == [("", False), ("501", True)], seen
    assert batch.Batch.load(b.path).jobs[0].draft_seq == "501"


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
