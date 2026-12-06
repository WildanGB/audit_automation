"""
Tests for batch filing against Sijilat's saved drafts (browser_auto.py, part C of the v3.1 batch spec).

Local mock pages in headless Edge: an Annual Report page with a DataTables-like drafts table (10 rows a page,
Previous/Next, a search box, CR No. | Submission Date | Financial Year | Commercial Name | Application Status |
Action, 'Fill in' drafts whose CR is a link), and a one-page wizard with an Upload Documents page that really
attaches a file. Made-up companies and figures only; every sijilat.bh request is answered locally.

Run with:  python -B tests/test_drafts.py
"""
import atexit
import contextlib
import json
import os
import re
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.environ.setdefault("SIJILAT_DATA_DIR", tempfile.mkdtemp(prefix="sijilat_test_"))  # nothing written to data/

from playwright.sync_api import sync_playwright  # noqa: E402

import browser_auto as ba  # noqa: E402
import messages  # noqa: E402
import review  # noqa: E402
import runlog  # noqa: E402
from messages import UserMessage  # noqa: E402
from postpone_letter import PostponeLetter  # noqa: E402
from sem_map import BSLineItem, PnLLineItem, SijilatSubmission  # noqa: E402

SITE = "https://www.sijilat.bh/annual-report/index.aspx"
CR = "123456"
NAME = "Example Co W.L.L"
YEAR = "2025"
HEADER = f"CR No: {CR}-1 {NAME}"
ALL_STEPS = ("company", "details", "bs", "pnl")

PROGRESS_BAR = """<div class="noprint"><ul class="steps d-flex align-items-start">
<li class="done trigger-link"><div class="number">1</div><div class="desc">Select a Service</div></li>
<li class="done trigger-link" id="step2"><div class="number">2</div><div class="desc">Add Annual
Report Details</div></li>
<li class="trigger-link"><div class="number">3</div><div class="desc">Upload Documents</div></li>
<li><div class="number">4</div><div class="desc">Review and Submit</div></li></ul></div>"""

# A small DataTables look-alike: same class names, 10 rows a page, a search box that filters as you type
# (after a short delay, as DataTables' searchDelay does), and rows that can arrive late (like an AJAX load).
DRAFTS_JS = r"""
const DT = {rows: [], q: '', page: 0, size: 10};
function dtFiltered() {
 const q = DT.q.toLowerCase();
 return DT.rows.filter(r => !q || [r.cr, r.date, r.year, r.name, r.status].join(' ').toLowerCase().includes(q));
}
function dtRender() {
 const rows = dtFiltered(); const pages = Math.max(1, Math.ceil(rows.length / DT.size));
 DT.page = Math.min(DT.page, pages - 1);
 const shown = rows.slice(DT.page * DT.size, DT.page * DT.size + DT.size);
 document.getElementById('drafts_body').innerHTML = shown.length ? shown.map(r =>
   '<tr><td class="dtr-control"><a href="index.aspx?draft=' + r.id + '">' + r.cr + '</a></td><td>' + r.date +
   '</td><td>' + r.year + '</td><td>' + r.name + '</td><td>' + r.status + '</td><td>' +
   (r.status === 'Fill in' ? '<button class="del">DELETE</button>' : '') + '</td></tr>').join('')
   : '<tr class="odd"><td colspan="6" class="dataTables_empty">No matching records found</td></tr>';
 document.getElementById('drafts_info').textContent = rows.length ?
   'Showing ' + (DT.page * DT.size + 1) + ' to ' + (DT.page * DT.size + shown.length) + ' of ' + rows.length + ' entries'
   : 'Showing 0 to 0 of 0 entries';
 let pg = '<li class="paginate_button page-item previous' + (DT.page === 0 ? ' disabled' : '') +
          '"><a href="#" class="page-link" data-go="prev">Previous</a></li>';
 for (let i = 0; i < pages; i++)
  pg += '<li class="paginate_button page-item' + (i === DT.page ? ' active' : '') + '"><a href="#" class="page-link" data-go="' + i + '">' + (i + 1) + '</a></li>';
 pg += '<li class="paginate_button page-item next' + (DT.page >= pages - 1 ? ' disabled' : '') +
       '"><a href="#" class="page-link" data-go="next">Next</a></li>';
 document.getElementById('drafts_pages').innerHTML = pg;
}
function draftsTable() {
 return '<div id="drafts_wrapper" class="dataTables_wrapper dt-bootstrap5"><div class="dataTables_filter">' +
  '<label><input type="search" class="form-control" placeholder="Search" aria-controls="drafts"></label></div>' +
  '<table id="drafts" class="dataTable"><thead><tr><th>CR No.</th><th>Submission Date</th><th>Financial Year</th>' +
  '<th>Commercial Name</th><th>Application Status</th><th>Action</th></tr></thead><tbody id="drafts_body"></tbody></table>' +
  '<div class="dataTables_info" id="drafts_info"></div><div class="dataTables_paginate"><ul class="pagination" id="drafts_pages"></ul></div></div>';
}
function wireDrafts() {
 const box = document.querySelector('#drafts_wrapper input[type=search]');
 box.addEventListener('input', () => { DT.q = box.value; DT.page = 0; setTimeout(dtRender, 300); });
 document.getElementById('drafts_pages').addEventListener('click', e => {
  e.preventDefault();
  const a = e.target.closest('a'); if (!a || a.parentElement.classList.contains('disabled')) return;
  const go = a.dataset.go;
  DT.page = go === 'prev' ? DT.page - 1 : go === 'next' ? DT.page + 1 : parseInt(go, 10);
  setTimeout(dtRender, 100);
 });
 dtRender();
 setTimeout(() => { DT.rows = CFG.drafts; dtRender(); }, CFG.loadDelay);
}
"""

# A one-page wizard like Sijilat's: the progress bar stays, the part below it changes on SAVE AND CONTINUE.
WIZARD_JS = r"""
const R = document.getElementById('root'); let st = CFG.start;
const sc = '<button id="sc">SAVE AND CONTINUE</button>';
const PREV = {details: 'cr', bs: 'details', pnl: 'bs', upload: 'pnl'};
function go(s) { st = s; window.__steps = (window.__steps || []).concat(s); render(); }
function hdr() { return CFG.header ? '<div class="applicant">' + CFG.header + '</div>' : ''; }
function back() { return CFG.back ? '<button id="bk">Back</button>' : ''; }
function onSave(f) {
 document.getElementById('sc').onclick = f;
 const b = document.getElementById('bk'); if (b) b.onclick = () => go(PREV[st]);
}
if (CFG.stepLink) document.getElementById('step2').onclick = () => { if (st !== 'svc') go('details'); };
function render() {
 if (st === 'svc') {
  R.innerHTML = '<input type=radio id="itemService-A" name=s> Annual Report Submission <span id=b></span>' +
                (CFG.noTable ? '' : draftsTable());
  document.getElementById('itemService-A').onclick = () => { document.getElementById('b').innerHTML = sc; onSave(() => go('cr')); };
  if (!CFG.noTable) wireDrafts();
 }
 if (st === 'cr') {
  R.innerHTML = '<h4>Select Commercial Registration</h4><input type=text placeholder="Commercial Registration No">' +
                '<button id=s>SEARCH</button><div id=res></div>';
  document.getElementById('s').onclick = () => {
   document.getElementById('res').innerHTML = '<table><tr><td>' + CFG.cr + '-1</td><td>' + CFG.crName + '</td></tr></table>' +
     '<button id=sel>SELECT COMMERCIAL REGISTRATION</button><div id=after></div>';
   document.getElementById('sel').onclick = () => {
    document.getElementById('after').innerHTML = '<p>Selected Commercial Registration: ' + CFG.cr + '-1</p>' + sc;
    onSave(() => go('details'));
   };
  };
 }
 if (st === 'details') {
  R.innerHTML = hdr() + '<h4>Annual Report Details</h4>' +
   '<select><option>Select</option><option>2024</option><option>2025</option></select>' +
   '<select><option>Select</option><option>TRUST CIRCLE FOR ACCOUNTING AND AUDIT SERVICES</option></select>' +
   '<select><option>Select</option><option>Bahrain Dinar</option></select>' +
   '<select><option>Select</option><option>Audited</option></select>' +
   '<select><option>Select</option><option>Unqualified</option><option>Qualified</option></select>' + back() + sc;
  onSave(() => go('bs'));
 }
 if (st === 'bs') {
  R.innerHTML = hdr() + '<table>' +
   '<tr><td>Cash And Cash Equivalents</td><td><input id=cash value="0"></td><td>10</td></tr>' +
   '<tr><td>Total Current Assets</td><td>0</td></tr>' +
   '<tr><td>Total Assets</td><td>10</td></tr><tr><td>Total Equity and Liabilities</td><td>10</td></tr>' +
   '<tr><td><strong>Statement of Financial Position Logic</strong></td><td>Balance</td></tr></table>' + back() + sc;
  onSave(() => go('pnl'));
 }
 if (st === 'pnl') {
  R.innerHTML = hdr() + '<table><tr><td>Adminstrative Expenses</td><td><input id=adm value="0"></td><td>0</td></tr>' +
   '<tr><td>Profit/Loss for the year</td><td>(5)</td></tr></table>' + back() + sc;
  onSave(() => { window.__pnl = document.getElementById('adm').value; go('upload'); });
 }
 if (st === 'upload') {
  R.innerHTML = hdr() + '<h4>Upload Documents</h4><button id=att>ATTACH DOCUMENT</button><table id=docs>' +
   (CFG.attached ? '<tr><td>Annual Report</td><td><a>' + CFG.attached + '</a></td></tr>' : '') + '</table>' + back() + sc +
   '<div class="modal-content" id=modal style="display:none"><select id=dtype><option>Select</option>' +
   '<option>Annual Report *</option><option>Postpone Letter</option></select><input type=file id=file>' +
   '<div class="modal-footer"><button id=up>UPLOAD</button></div></div>';
  document.getElementById('att').onclick = () => { document.getElementById('modal').style.display = 'block'; };
  document.getElementById('up').onclick = () => {
   const f = document.getElementById('file').files[0]; if (!f) return;
   window.__uploaded = (window.__uploaded || []).concat(f.name);
   const t = document.getElementById('dtype'); const kind = t.options[t.selectedIndex].text.replace('*', '').trim();
   document.getElementById('docs').innerHTML += '<tr><td>' + kind + '</td><td><a>' + f.name + '</a></td></tr>';
   document.getElementById('modal').style.display = 'none';
  };
  onSave(() => go('review'));
 }
 if (st === 'review') {
  R.innerHTML = hdr() + '<h3>Review Application</h3><button>Back</button><button id=submit>Submit</button>';
  document.getElementById('submit').onclick = () => { window.__submitted = true; };
 }
}
render();
"""


def draft(cr=f"{CR}-1", date="01/12/2026 10:00", year=YEAR, name=NAME, status="Fill in") -> dict:
    return {"cr": cr, "date": date, "year": year, "name": name, "status": status}


def filler(count: int) -> list[dict]:
    """Other made-up companies' applications, to fill the table's pages."""
    return [draft(cr=f"{200000 + i}-1", date=f"{i % 28 + 1:02d}/11/2026 09:{i % 60:02d}",
                  name=f"Sample Trading {i} W.L.L", status="Fill in" if i % 2 else "Submitted") for i in range(count)]


class Site:
    """The mock Sijilat: the Annual Report page with its drafts, and each draft opened by its CR link."""

    def __init__(self, drafts=(), start="svc", draft_start="upload", attached="", back=True, step_link=False,
                 no_table=False, load_delay=0, draft_header=None):
        self.drafts = [dict(d, id=i) for i, d in enumerate(drafts)]
        self.start, self.draft_start, self.attached = start, draft_start, attached
        self.back, self.step_link, self.no_table, self.load_delay = back, step_link, no_table, load_delay
        self.draft_header = draft_header
        self.opened: list[int] = []

    def html(self, start: str, header: str, attached: str = "") -> str:
        cfg = json.dumps({"start": start, "header": header, "attached": attached, "back": self.back,
                          "stepLink": self.step_link, "noTable": self.no_table, "loadDelay": self.load_delay,
                          "drafts": self.drafts, "cr": CR, "crName": NAME})
        return (f"<html><body>{PROGRESS_BAR}<div id=root></div>"
                f"<script>const CFG = {cfg};\n{DRAFTS_JS}\n{WIZARD_JS}</script></body></html>")

    def answer(self, route):
        m = re.search(r"[?&]draft=(\d+)", route.request.url)
        if m:
            d = self.drafts[int(m.group(1))]
            self.opened.append(d["id"])
            header = self.draft_header or f"CR No: {d['cr']} {d['name']}"
            return route.fulfill(body=self.html(self.draft_start, header, self.attached), content_type="text/html")
        if not route.request.url.split("?")[0].endswith("index.aspx"):
            return route.fulfill(body="", content_type="text/plain")
        return route.fulfill(body=self.html(self.start, HEADER), content_type="text/html")


def submission(**changes) -> SijilatSubmission:
    values = dict(
        company_name=NAME, cr_number=CR, financial_year=YEAR, currency="Bahrain Dinar", auditor_opinion="Unqualified",
        balance_sheet_items=[BSLineItem.model_construct(section="Current Assets",
                                                        sijilat_label="Cash And Cash Equivalents", amount=10.0)],
        income_statement_items=[PnLLineItem.model_construct(section="Income Statement - Expenses",
                                                            sijilat_label="Adminstrative Expenses", amount=5.0)],
        reported_net_profit=-5.0, reported_total_assets=10.0, reported_total_equity_and_liabilities=10.0,
    )
    values.update(changes)
    return SijilatSubmission.model_construct(**values)


def letter() -> PostponeLetter:
    return PostponeLetter.model_construct(company_name=NAME, cr_number=CR, cr_branch="1", financial_year=YEAR,
                                          financial_year_end="31/12", letter_date="", expected_completion_date="",
                                          letter_type="Postpone", source="text")


_tmp = tempfile.mkdtemp(prefix="sijilat_drafts_")


def make_pdf(name: str) -> str:
    """A tiny synthetic report; only its name and hash matter to the upload."""
    path = os.path.join(_tmp, name)
    import pymupdf
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), f"{NAME} - synthetic report {name}")
    doc.save(path)
    doc.close()
    return path


PDF = make_pdf("Example Co 2025 report.pdf")
OTHER_PDF = make_pdf("Another Co 2025 report.pdf")  # another file in the same batch: must never be attached

_pw = {}


def browser():
    """One headless Edge for all tests, closed when the script ends."""
    if "browser" not in _pw:
        _pw["playwright"] = sync_playwright().start()
        _pw["browser"] = _pw["playwright"].chromium.launch(channel="msedge", headless=True)
        atexit.register(lambda: (_pw["browser"].close(), _pw["playwright"].stop()))
    return _pw["browser"]


@contextlib.contextmanager
def patched(obj, **attrs):
    old = {k: getattr(obj, k) for k in attrs}
    for k, v in attrs.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


class Recorder:
    """FilingHooks that write down every call, in order."""

    def __init__(self, own=False, steps_done=(), batch=True):
        self.calls: list[tuple] = []
        self.hooks = ba.FilingHooks(step_done=lambda s: self.calls.append(("step", s)),
                                    draft_started=lambda: self.calls.append(("draft_started",)),
                                    uploaded=lambda sha: self.calls.append(("uploaded", sha)),
                                    continue_own_draft=own, steps_done=tuple(steps_done), batch=batch)


@contextlib.contextmanager
def opened(site: Site):
    """A page on the mock site, for tests that call the drafts functions directly."""
    ctx = browser().new_context()
    ctx.route("https://www.sijilat.bh/**", site.answer)
    page = ctx.new_page()
    page.goto(SITE)
    try:
        yield page
    finally:
        ctx.close()


def run_filing(site: Site, hooks, data=None, pdf=PDF, postpone=False):
    """Runs the filer with the Sijilat tab on the mock site. Returns (ctx, page, error); close ctx afterwards."""
    ctx = browser().new_context()
    ctx.route("https://www.sijilat.bh/**", site.answer)
    page = ctx.new_page()
    page.goto(SITE)

    class FakeBrowser:
        contexts = [ctx]

    @contextlib.contextmanager
    def connect():
        yield FakeBrowser()

    review.reset()
    error = None
    with patched(ba.browsers, connect=connect), patched(ba, _launch_annual_report_service=lambda pg: pg.goto(SITE)):
        try:
            if postpone:
                ba.run_sijilat_postpone(data or letter(), pdf, hooks=hooks)
            else:
                ba.run_sijilat_draft(data or submission(), pdf_path=pdf, hooks=hooks)
        except Exception as e:  # noqa: BLE001 - the tests look at what the person would be told
            error = e
    return ctx, page, error


def js(page, expr):
    return page.evaluate(f"() => {expr}")


def texts(page_name: str) -> list[str]:
    return [i.text for i in review.items() if i.page == page_name]


# ---------------------------------------------------------------------------------------------- tests


def test_draft_dates_and_most_recent():
    assert ba._draft_date("05/12/2026 02:30 PM").hour == 14
    assert ba._draft_date("2026-12-05").day == 5
    assert ba._draft_date("5-Dec-2026").month == 12
    assert ba._draft_date("") is None
    rows = [ba.DraftRow(CR, "01/12/2026 10:00", YEAR, NAME, "Fill in", 0),
            ba.DraftRow(CR, "05/12/2026 09:00", YEAR, NAME, "Fill in", 1),
            ba.DraftRow(CR, "not shown", YEAR, NAME, "Fill in", 2)]
    assert ba.most_recent(rows).row_index == 1
    assert ba.most_recent([rows[2], ba.DraftRow(CR, "", YEAR, NAME, "Fill in", 3)]).row_index == 2  # table order
    assert rows[0].is_fill_in and not ba.DraftRow(CR, "", YEAR, NAME, "Submitted", 0).is_fill_in
    assert rows[0].has_year("2025") and not rows[0].has_year("202")


def test_list_drafts_reads_every_page_and_filters_by_cr():
    ours = [draft(date="03/12/2026 11:00"), draft(year="2024", status="Submitted"),
            draft(cr="1234567-1", name="Decoy Holdings W.L.L")]  # contains our CR's digits: not ours
    site = Site(drafts=filler(33) + ours, load_delay=1500)  # rows arrive late, as from Sijilat's server
    with opened(site) as page:
        rows = ba.list_drafts(page)
        assert len(rows) == 36, len(rows)
        assert [r.row_index for r in rows] == list(range(36))
        assert rows[0].cr == "200000-1" and rows[0].name == "Sample Trading 0 W.L.L" and rows[0].year == YEAR
        assert {r.status for r in rows} == {"Fill in", "Submitted"}
        mine = ba.list_drafts(page, CR)
        assert [(r.cr, r.year, r.status) for r in mine] == [(f"{CR}-1", YEAR, "Fill in"), (f"{CR}-1", "2024", "Submitted")]
        evidence = page.locator("#drafts_info").inner_text()
        assert "of 3 entries" in evidence, evidence  # the table's own search box was used


def test_open_draft_opens_the_chosen_row():
    older, newer = draft(date="01/12/2026 10:00"), draft(date="04/12/2026 16:45")
    site = Site(drafts=filler(12) + [older] + filler(3) + [newer], attached=os.path.basename(PDF))
    with opened(site) as page:
        rows = [r for r in ba.list_drafts(page, CR) if r.is_fill_in and r.has_year(YEAR)]
        assert len(rows) == 2
        chosen = ba.most_recent(rows)
        assert chosen.date == newer["date"]
        ba.open_draft(page, chosen)
        assert site.opened == [16], site.opened
        assert ba.current_screen(page) == "upload"


def test_foreign_draft_is_never_duplicated():
    site = Site(drafts=filler(5) + [draft(status="Submitted"), draft(year="2024"), draft()])
    rec = Recorder(own=False)
    ctx, page, error = run_filing(site, rec.hooks)
    try:
        assert isinstance(error, ba.DraftExists), f"{type(error).__name__}: {error}"
        assert isinstance(error, UserMessage)
        text = str(error)
        for words in (f"CR {CR}", f"year {YEAR}", "Annual Report page", messages.START_BUTTON):
            assert words in text, (words, text)
        assert "Traceback" not in text and "Error" not in text
        assert js(page, "window.__steps") is None  # no new application was started
        assert site.opened == [] and rec.calls == []
    finally:
        ctx.close()


def test_several_foreign_drafts_are_counted():
    site = Site(drafts=[draft(), draft(date="02/12/2026 08:00")])
    ctx, page, error = run_filing(site, Recorder(own=False).hooks)
    try:
        assert isinstance(error, ba.DraftExists) and "2 drafts" in str(error), error
    finally:
        ctx.close()


def test_new_application_calls_hooks_in_order_and_attaches_this_file():
    site = Site(drafts=filler(14) + [draft(year="2024")])  # only another year's draft for this CR
    rec = Recorder(own=False)
    ctx, page, error = run_filing(site, rec.hooks)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert js(page, "window.__steps") == ["cr", "details", "bs", "pnl", "upload", "review"]
        assert rec.calls == [("draft_started",), ("step", "company"), ("step", "details"), ("step", "bs"),
                             ("step", "pnl"), ("uploaded", runlog.file_sha256(PDF)), ("step", "upload"),
                             ("step", "review")], rec.calls
        assert js(page, "window.__uploaded") == [os.path.basename(PDF)]
        assert js(page, "window.__submitted") is None  # SUBMIT is never clicked
        assert site.opened == []
        assert [t for t in texts(review.NOTE) if "financial year 2024" in t], texts(review.NOTE)  # e.g. a wrong year
    finally:
        ctx.close()


def test_own_draft_is_continued_not_duplicated():
    site = Site(drafts=filler(11) + [draft()], attached=os.path.basename(PDF))
    rec = Recorder(own=True, steps_done=ALL_STEPS)
    ctx, page, error = run_filing(site, rec.hooks)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert site.opened == [11]
        assert js(page, "window.__steps") == ["review"]  # the attached document was kept, nothing refilled
        assert rec.calls == [("step", "upload"), ("step", "review")], rec.calls
        upload_notes = texts(review.UPLOAD)
        assert len(upload_notes) == 1 and "already attached" in upload_notes[0], upload_notes  # not 'named ...'
    finally:
        ctx.close()


def test_own_draft_with_another_file_attached_is_listed():
    site = Site(drafts=[draft()], attached=os.path.basename(OTHER_PDF))
    ctx, page, error = run_filing(site, Recorder(own=True, steps_done=ALL_STEPS).hooks)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        named = [t for t in texts(review.UPLOAD) if os.path.basename(OTHER_PDF).lower() in t]
        assert len(named) == 1 and os.path.basename(PDF) in named[0], texts(review.UPLOAD)
    finally:
        ctx.close()


def test_own_draft_goes_back_to_an_unfinished_page():
    site = Site(drafts=[draft()], draft_start="upload", back=True)
    rec = Recorder(own=True, steps_done=("company", "details", "bs"))
    ctx, page, error = run_filing(site, rec.hooks)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert js(page, "window.__steps") == ["pnl", "upload", "review"]  # Back to the income statement first
        assert js(page, "window.__pnl") == "5"
        assert rec.calls == [("step", "pnl"), ("uploaded", runlog.file_sha256(PDF)), ("step", "upload"),
                             ("step", "review")], rec.calls
        assert not [t for t in texts(review.INCOME) if "not finished" in t]
    finally:
        ctx.close()


def test_own_draft_uses_progress_bar_when_there_is_no_back_button():
    site = Site(drafts=[draft()], draft_start="upload", back=False, step_link=True)
    rec = Recorder(own=True, steps_done=("company",))
    ctx, page, error = run_filing(site, rec.hooks)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert js(page, "window.__steps") == ["details", "bs", "pnl", "upload", "review"]
        assert [c for c in rec.calls if c[0] == "step"] == [("step", s) for s in
                                                           ("details", "bs", "pnl", "upload", "review")]
        assert ("draft_started",) not in rec.calls  # the draft is not new
    finally:
        ctx.close()


def test_unfinished_page_that_cannot_be_reached_is_listed():
    site = Site(drafts=[draft()], draft_start="upload", back=False, step_link=False)
    ctx, page, error = run_filing(site, Recorder(own=True, steps_done=("company", "details", "bs")).hooks)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        notes = [t for t in texts(review.INCOME) if "not finished" in t]
        assert len(notes) == 1 and review.INCOME in notes[0], texts(review.INCOME)
        assert js(page, "window.__steps") == ["review"]
    finally:
        ctx.close()


def test_duplicate_own_drafts_continue_the_newest_and_note_the_rest():
    site = Site(drafts=[draft(date="05/12/2026 14:30"), draft(date="01/12/2026 09:00")],
                attached=os.path.basename(PDF))
    ctx, page, error = run_filing(site, Recorder(own=True, steps_done=ALL_STEPS).hooks)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert site.opened == [0]
        notes = [t for t in texts(review.NOTE) if "2 saved drafts" in t]
        assert len(notes) == 1 and "05/12/2026 14:30" in notes[0] and "DELETE" in notes[0], texts(review.NOTE)
    finally:
        ctx.close()


def test_blank_year_drafts_are_noted_for_a_new_application():
    site = Site(drafts=[draft(year="")])
    rec = Recorder(own=False)
    ctx, page, error = run_filing(site, rec.hooks)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert ("draft_started",) in rec.calls and site.opened == []
        assert [t for t in texts(review.NOTE) if "no financial year" in t]
    finally:
        ctx.close()


def test_upload_refuses_another_crs_application():
    site = Site(drafts=[draft()], draft_header="CR No: 654321-1 Other Example W.L.L")
    rec = Recorder(own=True, steps_done=ALL_STEPS)
    ctx, page, error = run_filing(site, rec.hooks)
    try:
        assert isinstance(error, UserMessage), f"{type(error).__name__}: {error}"
        assert "654321" in str(error) and CR in str(error) and "did not attach" in str(error)
        assert js(page, "window.__uploaded") is None
        assert not [c for c in rec.calls if c[0] == "uploaded"]
    finally:
        ctx.close()


def test_confirm_upload_target_cases():
    ctx = browser().new_context()
    try:
        page = ctx.new_page()
        page.set_content(f"<html><body><div>CR No: {CR}-1 Sample Trading Holdings W.L.L</div>"
                         "<button>ATTACH DOCUMENT</button></body></html>")
        review.reset()
        ba.confirm_upload_target(page, CR, NAME)  # the right CR: a name difference only goes on the checklist
        assert len(texts(review.COMPANY)) == 1
        page.set_content("<html><body><h4>Upload Documents</h4><button>ATTACH DOCUMENT</button></body></html>")
        ba.confirm_upload_target(page, CR, NAME)  # no CR on the page: the run opened this CR's application
        page.set_content("<html><body><a data-src='/public-search-cr/search-cr-3.aspx?cr_no=654321&branch_no=1'>x</a>"
                         "<button>ATTACH DOCUMENT</button></body></html>")
        try:
            ba.confirm_upload_target(page, CR, NAME)
            raise AssertionError("another CR's page was accepted")
        except UserMessage as e:
            assert "654321" in str(e)
    finally:
        ctx.close()


def test_unreadable_drafts_list_starts_nothing():
    site = Site(no_table=True)
    rec = Recorder(own=False)
    ctx, page, error = run_filing(site, rec.hooks)
    try:
        assert isinstance(error, ba.DraftsUnreadable) and isinstance(error, UserMessage), error
        assert "list of saved drafts" in str(error) and messages.START_BUTTON in str(error)
        assert js(page, "window.__steps") is None and rec.calls == []
    finally:
        ctx.close()


def test_drafts_page_is_kept_as_evidence_once_per_run():
    run = runlog.Run.start("annual_report", PDF)
    try:
        site = Site(drafts=[draft(year="2024")])
        ctx, page, error = run_filing(site, Recorder(own=False).hooks)
        ctx.close()
        assert error is None, f"{type(error).__name__}: {error}"
        saved = os.path.join(run.evidence_dir(), "drafts_page.html")
        assert os.path.isfile(saved)
        with open(saved, encoding="utf-8") as f:
            assert "Application Status" in f.read()
        with opened(site) as page2:
            ba.list_drafts(page2, CR)
        evidence = [e for e in run.events if e["kind"] == "evidence" and str(e.get("path", "")).endswith("drafts_page.html")]
        assert len(evidence) == 1, evidence
    finally:
        run.finish("ready_for_review")


def test_postpone_letter_respects_foreign_drafts():
    site = Site(drafts=[draft()])
    ctx, page, error = run_filing(site, Recorder(own=False).hooks, pdf=PDF, postpone=True)
    try:
        assert isinstance(error, ba.DraftExists), f"{type(error).__name__}: {error}"
    finally:
        ctx.close()


def test_single_file_mode_ignores_drafts():
    def must_not_run(*a, **k):
        raise AssertionError("single-file mode looked at the drafts list")

    site = Site(drafts=[draft()])  # a 'Fill in' draft for this very CR and year
    with patched(ba, list_drafts=must_not_run, confirm_upload_target=must_not_run):
        ctx, page, error = run_filing(site, None)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert js(page, "window.__steps") == ["cr", "details", "bs", "pnl", "upload", "review"]
        assert js(page, "window.__uploaded") == [os.path.basename(PDF)]
        assert site.opened == []
    finally:
        ctx.close()


def test_hooks_without_batch_rules_still_report_progress():
    site = Site(drafts=[draft()])
    rec = Recorder(own=False, batch=False)
    ctx, page, error = run_filing(site, rec.hooks)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert [c[0] for c in rec.calls].count("step") == 6 and rec.calls[0] == ("draft_started",)
    finally:
        ctx.close()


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
