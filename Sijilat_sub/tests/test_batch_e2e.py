"""
End-to-end test of batch filing through the real code: the app window (hidden), batch.Runner, context, review,
runlog and browser_auto, with a real headless Microsoft Edge driven over its debugging port exactly as the app
does (browsers.connect).

Nothing is sent anywhere:
  - Gemini is replaced by a fake genai.Client that answers from made-up figures;
  - Sijilat is a local mock built with Playwright route() (and set_content for a page replaced in place): the
    E-Services page, the Annual Report page (a React-like one-page app with the ul.steps progress bar, the
    service choice, the 'Annual Report Status Enquiry' drafts list as a DataTables look-alike with paging, a
    search box and its own row data: crNo, anulSeq, anulAppTyp, fnYear, status, workPage ...), every wizard
    page, the Upload Documents modal (which hashes the file it is given) and the Review page;
  - every other address is refused by the browser (and a dead proxy catches anything not routed).

Made-up companies only ("Example Co W.L.L", CR 123456 ...). The mock "server" keeps every draft it is given, so
the test can check what really ended up on Sijilat: one draft per report, the right year, the right figures,
and the PDF of that very report attached to it.

Scenarios:
  1. a full run to the batch summary (3 annual reports, 1 postpone letter, 1 unrecognised file, 1 exact
     duplicate, 2 reports for the same CR and year);
  2. Stop while the balance sheet of report 2 is being filled, then Start: report 2 continues from there (its
     own draft, back to the balance sheet), report 1 is never redone;
  3. Sijilat signs the person out between two reports: the batch pauses, 'I've signed in' carries on;
  4. Sijilat signs the person out in the middle of a report (the page is replaced by the sign-in page);
  5. a draft from earlier for one CR gives 'Needs attention'; an Upload Documents page showing another CR is
     refused (nothing attached); the batch moves on.

Run with:  python -B tests/test_batch_e2e.py        (takes several minutes)
"""
import contextlib
import hashlib
import json
import os
import queue
import shutil
import socket
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "tests")):
    if path not in sys.path:
        sys.path.insert(0, path)
TMP = tempfile.mkdtemp(prefix="batch_e2e_")
os.environ["SIJILAT_DATA_DIR"] = os.path.join(TMP, "data")   # nothing is written to the program's data folder
os.environ["GEMINI_API_KEY"] = "test-key-not-real"           # the fake client never uses it

import tkinter as tk  # noqa: E402

import pymupdf  # noqa: E402
from google import genai  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

import app_gui  # noqa: E402
import batch  # noqa: E402
import browsers  # noqa: E402
import messages  # noqa: E402
import review  # noqa: E402
import runlog  # noqa: E402
import sem_map  # noqa: E402
from test_batch import TempData  # noqa: E402

REAL_OUT = sys.stdout
results: list[bool] = []
failures: list[str] = []


def check(name: str, ok, detail: str = "") -> None:
    results.append(bool(ok))
    if not ok:
        failures.append(name)
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail and not ok else ""), file=REAL_OUT,
          flush=True)


class _Log:
    """Everything the app prints goes to one file (the console only shows PASS/FAIL)."""

    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()

    def write(self, text: str):
        with self.lock, open(self.path, "a", encoding="utf-8", errors="replace") as f:
            f.write(text)

    def flush(self):
        pass


LOG = _Log(os.path.join(TMP, "e2e.log"))


def note(text: str) -> None:
    LOG.write(f"\n\n######## {text} ########\n")


# ---------------------------------------------------------------- made-up documents and the fake Gemini

YEAR = "2025"
FIRM = "TRUST CIRCLE FOR ACCOUNTING AND AUDIT SERVICES"
COMPANIES = {  # what the mock Sijilat account holds: CR -> commercial name
    "123456": "Example Co W.L.L", "234567": "Sample Trading W.L.L", "345678": "Demo Holdings W.L.L",
    "456789": "Letter Example W.L.L",
}
FIGURES = {  # CR -> made-up figures (balanced, profit = revenue - admin)
    "123456": dict(cash=10000, capital=5000, retained=2000, payables=3000, revenue=5000, admin=3000),
    "234567": dict(cash=8000, capital=4000, retained=1500, payables=2500, revenue=6000, admin=4500),
    "345678": dict(cash=12000, capital=6000, retained=3000, payables=3000, revenue=9000, admin=6000),
}


def _pdf(path: str, pages: list[list[str]]) -> str:
    doc = pymupdf.open()
    for lines in pages:
        page = doc.new_page()
        for i, line in enumerate(lines):
            page.insert_text((60, 72 + 16 * i), line, fontsize=10)
    doc.save(path)
    doc.close()
    return path


def money_text(n: float) -> str:
    return f"({abs(n):,.0f})" if n < 0 else f"{n:,.0f}"


def report_pdf(folder: str, name: str, cr: str, extra: str = "") -> str:
    """A five-page made-up audit report whose text agrees with FIGURES[cr]."""
    company, f = COMPANIES[cr], FIGURES[cr]
    filler = "These made-up pages exist only to test the filing assistant; no real company is described. " * 2
    return _pdf(os.path.join(folder, name), [
        [company, "Information about the company", f"Commercial registration number: {cr}-1",
         "Registered office: Manama, Kingdom of Bahrain", filler, extra],
        [f"Independent auditor's report to the shareholders of {company}", "Opinion",
         "In our opinion, the financial statements present fairly, in all material respects, the financial",
         f"position of the company as at 31 December {YEAR} and its financial performance for the year then ended.",
         "Example Auditors, 15 March 2026", filler],
        [f"Statement of financial position as at 31 December {YEAR}",
         f"Cash and cash equivalents   {money_text(f['cash'])}", f"Total assets   {money_text(f['cash'])}",
         f"Share capital   {money_text(f['capital'])}", f"Retained earnings   {money_text(f['retained'])}",
         f"Trade and other payables   {money_text(f['payables'])}",
         f"Total equity and liabilities   {money_text(f['capital'] + f['retained'] + f['payables'])}", filler],
        [f"Statement of profit or loss for the year ended 31 December {YEAR}",
         f"Revenue   {money_text(f['revenue'])}",
         f"General and administrative expenses   {money_text(-f['admin'])}",
         f"Profit for the year   {money_text(f['revenue'] - f['admin'])}", filler],
        ["Notes to the financial statements", filler, filler],
    ])


def letter_pdf(folder: str, name: str) -> str:
    """A one-page made-up postpone letter, read locally (no Gemini)."""
    path = os.path.join(folder, name)
    doc = pymupdf.open()
    body = ("Date: 10 January 2026\n\nThe Ministry of Industry and Commerce\nKingdom of Bahrain\n\n"
            f"Subject: {COMPANIES['456789']} (CR 456789-1) - postponement of the audited financial statements for "
            f"the financial year {YEAR}\n\nDear Sir,\nThis postponement request is made because the audit is still "
            "in progress. We expect to issue the audit report by 30 June 2026. We kindly request you to accept "
            "this letter and grant the company the time needed to complete the audit.\n\nYours faithfully,\n"
            "Example Auditors")
    doc.new_page().insert_textbox(pymupdf.Rect(72, 72, 540, 760), body, fontsize=10)
    doc.save(path)
    doc.close()
    return path


def invoice_pdf(folder: str, name: str) -> str:
    return _pdf(os.path.join(folder, name), [[
        "Invoice number 42 for office supplies delivered to Example Co W.L.L.",
        "Paper, pens and printer toner. Payment is due within thirty days of the invoice date.",
        "Thank you for your business. Please quote the invoice number with your payment."]])


def sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def gemini_answer(cr: str) -> str:
    f = FIGURES[cr]
    return json.dumps({
        "company_name": COMPANIES[cr], "cr_number": cr, "financial_year": YEAR,
        "financial_year_end_date": f"31/12/{YEAR}", "audit_report_date": "15/03/2026", "currency": "Bahrain Dinar",
        "auditor_opinion": "Unqualified",
        "balance_sheet_items": [
            {"section": "Current Assets", "sijilat_label": "Cash And Cash Equivalents", "amount": f["cash"]},
            {"section": "Equity", "sijilat_label": "Share / Issued Capital", "amount": f["capital"]},
            {"section": "Equity", "sijilat_label": "Accumelated losses or deficit/Retained Earnings",
             "amount": f["retained"]},
            {"section": "Current Liabilities", "sijilat_label": "Accout payables and accruals",
             "amount": f["payables"]}],
        "income_statement_items": [
            {"section": "Income Statement - Income", "sijilat_label": "Sales / Revenue", "amount": f["revenue"]},
            {"section": "Income Statement - Expenses", "sijilat_label": "Adminstrative Expenses",
             "amount": f["admin"]}],
        "reported_total_assets": f["cash"],
        "reported_total_equity_and_liabilities": f["capital"] + f["retained"] + f["payables"],
        "reported_net_profit": f["revenue"] - f["admin"]})


def expected_bs(cr: str) -> dict:
    f = FIGURES[cr]
    return {"Current Assets|Cash And Cash Equivalents": f["cash"], "Equity|Share / Issued Capital": f["capital"],
            "Equity|Accumelated losses or deficit/Retained Earnings": f["retained"],
            "Current Liabilities|Accout payables and accruals": f["payables"]}


def expected_pnl(cr: str) -> dict:
    f = FIGURES[cr]
    return {"Income|Sales / Revenue": f["revenue"], "Expenses|Adminstrative Expenses": f["admin"]}


class FakeGemini:
    """Stands in for genai.Client: answers with the made-up reading of whichever report it is shown."""

    def __init__(self):
        self.calls: list[str] = []   # the CR of each document read
        self.lock = threading.Lock()
        fake = self

        class Models:
            def generate_content(self, model, contents, config):
                text = "\n".join(c for c in contents[1:] if isinstance(c, str))  # [0] is the prompt
                found = [cr for cr in FIGURES if f"{cr}-1" in text]
                with fake.lock:
                    fake.calls.append(found[0] if found else "?")
                if len(found) != 1 or "invoice" in text.lower():
                    raise AssertionError("an unexpected document was sent to the reading service")
                return type("Response", (), {"text": gemini_answer(found[0])})()

        class Client:
            def __init__(self, **kwargs):
                self.models = Models()

        self.client = Client

    def install(self) -> "FakeGemini":
        sem_map.genai.Client = self.client
        genai.Client = self.client
        return self


# ---------------------------------------------------------------- the mock Sijilat

SITE = "https://www.sijilat.bh"
ESERVICES = SITE + "/my-account/Eservices.aspx"
INDEX = SITE + "/annual-report/index.aspx"
BS_SECTIONS = [
    ["Non-Current Assets", sem_map.SIJILAT_BS_LABELS["Non-Current Assets"], "Total Non-Current Assets"],
    ["Current Assets", sem_map.SIJILAT_BS_LABELS["Current Assets"], "Total Current Assets"],
    ["Equity", sem_map.SIJILAT_BS_LABELS["Equity"], "Total Equity"],
    ["Non-Current Liabilities", sem_map.SIJILAT_BS_LABELS["Non-Current Liabilities"],
     "Total Non-Current Liabilities"],
    ["Current Liabilities", sem_map.SIJILAT_BS_LABELS["Current Liabilities"], "Total Current Liabilities"],
]
PNL_SECTIONS = [["Income", sem_map.SIJILAT_PNL_LABELS["Income Statement - Income"], None],
                ["Expenses", sem_map.SIJILAT_PNL_LABELS["Income Statement - Expenses"], None]]
STATUS_NAMES = {"1610": "Fill in", "1620": "Submitted", "1670": "Approved", "1690": "Rejected"}

ESERVICES_HTML = """<!DOCTYPE html><html><head><title>Sijilat - E-Services</title></head><body>
<h2>E-Services</h2>
<div class="row">
 <div class="card" id="c1"><div class="card-body"><h5 class="card-title">Commercial Registration</h5></div></div>
 <div class="card" id="c2"><div class="card-body"><h5 class="card-title">Annual Report</h5>
  <p>Submit the company's annual financial report.</p>
  <div id="launch" style="display:none"><a class="btn" href="/annual-report/index.aspx">Launch Service</a></div>
 </div></div>
</div>
<script>document.getElementById('c2').addEventListener('click', () =>
  document.getElementById('launch').style.display = 'block');</script>
</body></html>"""

LOGIN_HTML = """<!DOCTYPE html><html><head><title>Sijilat</title></head><body>
<h2>Welcome to Sijilat</h2><p>Sign in to continue.</p>
<button type="button">LOGIN</button> <button type="button">E-KEY 2.0 LOGIN</button>
</body></html>"""

PROGRESS_BAR = """<div class="noprint"><ul class="steps d-flex align-items-start">
<li class="done trigger-link"><div class="number">1</div><div class="desc">Select a Service</div></li>
<li class="trigger-link" id="step2"><div class="number">2</div><div class="desc">Add Annual Report Details</div></li>
<li class="trigger-link"><div class="number">3</div><div class="desc">Upload Documents</div></li>
<li><div class="number">4</div><div class="desc">Review and Submit</div></li></ul></div>"""

INDEX_HTML = """<!DOCTYPE html><html><head><title>Sijilat - Annual Report</title>
<style>.modal{position:fixed;top:40px;left:40px;background:#fff;border:1px solid #888;padding:12px}
.swal2-popup{position:fixed;top:80px;left:80px;background:#fee;border:1px solid #c00;padding:12px}
input.fig{width:90px}</style></head><body>
<header><h1>Sijilat</h1></header>
__PROGRESS__
<div id="rootyElem"><div id="root"></div></div>
<script>const CFG = __CFG__;
__APP__</script></body></html>"""

# The Annual Report page: one page whose middle part changes, like Sijilat's React app (AnnualReportIndex.js)
APP_JS = r"""
const R = document.getElementById('root');
const SC_HTML = '<button type="button" class="main-btn btn-med filled-btn sc">SAVE AND CONTINUE</button>';
const BK_HTML = '<button type="button" class="main-btn btn-med filled-btn bk">BACK</button>';
let svc = 'E', st = 'svc', app = null, picked = null;

async function api(path, body) {
  const opts = body === undefined ? {} :
    {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)};
  const r = await fetch('/api/' + path, opts);
  return r.json();
}
function popup(text) {
  const d = document.createElement('div');
  d.className = 'swal2-popup';
  d.innerHTML = '<div class="swal2-html-container"></div><button type="button" class="swal2-confirm">OK</button>';
  d.firstChild.textContent = text;
  d.querySelector('button').onclick = () => d.remove();
  document.body.appendChild(d);
}
function on(sel, ev, fn) { const e = R.querySelector(sel); if (e) e.addEventListener(ev, fn); }
function money(n) { const a = Math.abs(n).toLocaleString('en-US'); return n < 0 ? '(' + a + ')' : a; }
function num(s) {
  s = String(s || '').replace(/,/g, '').trim();
  if (!s || s === '-') return 0;
  const neg = /^\(.*\)$/.test(s); const v = parseFloat(s.replace(/[()]/g, ''));
  return isNaN(v) ? NaN : (neg ? -v : v);
}
async function go(step) { st = step; await render(); }
async function refresh() { if (app && app.seq) app = await api('draft?seq=' + app.seq); }
async function save(step, values) {
  const r = await api('save', {seq: app.seq, step: step, values: values});
  if (r.error) return false;   // the session ended: Sijilat shows its sign-in page instead
  app = r; return true;
}
function header(upload) {
  return '<div class="applicant">' + (upload && app.uploadHeader ? app.uploadHeader : app.header) + '</div>';
}
function sel(id, label, opts, chosen) {
  return '<label>' + label + '</label><select id="' + id + '">' + ['Select'].concat(opts).map(o =>
    '<option' + (o === chosen ? ' selected' : '') + '>' + o + '</option>').join('') + '</select>';
}
function chosen(id) { const s = R.querySelector('#' + id); return s.options[s.selectedIndex].text; }

async function render() {
  window.__screen = st;
  if (st === 'svc') return renderSvc();
  if (st === 'cr') return renderCr();
  if (st === 'p2') return renderLetterDetails();
  await refresh();
  if (st === 'details') return renderDetails();
  if (st === 'bs' || st === 'pnl') return renderFigures(st);
  if (st === 'upload') return renderUpload();
  if (st === 'review') return renderReview();
}

// ---- Step 1: the service choice; 'Annual Report Status Enquiry' (the default) lists the applications
function radio(k, text) {
  return '<div class="form-check"><input class="form-check-input" type="radio" name="itemService" id="itemService-' +
    k + '"' + (svc === k ? ' checked' : '') + '> <label class="form-check-label">' + text + '</label></div>';
}
function renderSvc() {
  R.innerHTML = '<h3>Annual Report</h3><div class="services">' + radio('E', 'Annual Report Status Enquiry') +
    radio('A', 'Annual Report Submission') + radio('P', 'Annual Report Postpone Letter') + '</div><div id="below"></div>';
  for (const k of ['E', 'A', 'P'])
    document.getElementById('itemService-' + k).addEventListener('click', () => { svc = k; renderBelow(); });
  renderBelow();
}
function renderBelow() {
  const b = document.getElementById('below');
  if (svc === 'E') {
    b.innerHTML = '<div class="search-form"><h5>Start Your Search</h5><label>CR No.</label><input type="text" name="crNo">' +
      '<label>Submission date from</label><input type="text" name="fromDate" value="' + CFG.from + '">' +
      '<label>to</label><input type="text" name="toDate" value="' + CFG.to + '"><button type="button">SEARCH</button></div>' +
      '<div id="tblAnnualReportList_17_wrapper" class="dataTables_wrapper dt-bootstrap5">' +
      '<div class="dataTables_filter"><label>Search:<input type="search" class="form-control form-control-sm" ' +
      'aria-controls="tblAnnualReportList_17"></label></div>' +
      '<table id="tblAnnualReportList_17" class="table dataTable"><thead><tr><th>CR No.</th><th>Submission Date</th>' +
      '<th>Financial Year</th><th>Commercial Name</th><th>Application Status</th><th>Action</th></tr></thead><tbody></tbody></table>' +
      '<div class="dataTables_info" role="status"></div><div class="dataTables_paginate paging_simple_numbers">' +
      '<ul class="pagination"></ul></div><div class="dataTables_processing" style="display:none">Processing...</div></div>';
    loadDrafts();
  } else {
    b.innerHTML = SC_HTML;
    b.querySelector('.sc').onclick = () => go(svc === 'A' ? 'cr' : 'p2');
  }
}

// ---- a small jQuery DataTables look-alike: $(el).DataTable(), row(tr).data(), search().draw(), paging
class DataTable {
  constructor(t) {
    this.t = t; this.all = []; this.q = ''; this.page = 0; this.size = 10; t.__dt = this;
    this.w = t.closest('.dataTables_wrapper');
    const box = this.w.querySelector('.dataTables_filter input');
    const later = () => setTimeout(() => {
      if (this.q !== box.value) { this.q = box.value; this.page = 0; this.draw(); } }, 250);
    for (const ev of ['input', 'keyup', 'search']) box.addEventListener(ev, later);
    this.w.querySelector('.pagination').addEventListener('click', e => {
      e.preventDefault();
      const a = e.target.closest('a');
      if (!a || a.parentElement.classList.contains('disabled')) return;
      const g = a.dataset.dtIdx;
      this.page = g === 'previous' ? this.page - 1 : g === 'next' ? this.page + 1 : parseInt(g, 10);
      setTimeout(() => this.draw(), 120);
    });
    this.draw();
  }
  processing(on) { this.w.querySelector('.dataTables_processing').style.display = on ? 'block' : 'none'; }
  filtered() {
    const q = this.q.toLowerCase();
    return this.all.filter(r => !q || [r.crNo, r.smitDate, r.fnYear, r.crEnnm, r.cdNm].join(' ').toLowerCase().includes(q));
  }
  search(q) { if (q === undefined) return this.q; this.q = String(q); this.page = 0; return this; }
  rows(opts) {
    const list = opts && opts.search === 'applied' ? this.filtered() : this.all;
    return {data: () => ({toArray: () => list.slice()}), count: () => list.length};
  }
  row(x) {
    const tr = typeof x === 'number' ? this.t.tBodies[0].rows[x] : x;
    return {data: () => (tr ? tr.__data : undefined), node: () => tr};
  }
  draw() {
    const rows = this.filtered(), pages = Math.max(1, Math.ceil(rows.length / this.size));
    this.page = Math.max(0, Math.min(this.page, pages - 1));
    const first = this.page * this.size, shown = rows.slice(first, first + this.size);
    const tb = this.t.tBodies[0];
    tb.innerHTML = shown.length ? '' :
      '<tr class="odd"><td valign="top" colspan="6" class="dataTables_empty">No data available in table</td></tr>';
    shown.forEach((r, i) => {
      const tr = document.createElement('tr');
      tr.className = i % 2 ? 'even' : 'odd';
      tr.innerHTML = '<td><strong><a class="link" role="button"></a></strong></td><td></td><td></td><td></td><td></td>' +
        '<td><button type="button" class="btn btn-sm"></button></td>';
      const td = tr.children;
      td[0].querySelector('a').textContent = r.crNo; td[1].textContent = r.smitDate; td[2].textContent = r.fnYear;
      td[3].textContent = r.crEnnm; td[4].textContent = r.cdNm;
      td[5].querySelector('button').textContent = r.status === '1610' ? 'DELETE' :
        (['1620', '1650', '1670'].includes(r.status) ? 'CANCEL' : 'DETAILS');
      tr.__data = r;
      td[0].querySelector('a').addEventListener('click', () => handleDetailClick(r));
      tb.appendChild(tr);
    });
    this.w.querySelector('.dataTables_info').textContent = rows.length ?
      'Showing ' + (first + 1) + ' to ' + (first + shown.length) + ' of ' + rows.length + ' entries' +
      (this.q ? ' (filtered from ' + this.all.length + ' total entries)' : '') : 'Showing 0 to 0 of 0 entries';
    const li = (cls, idx, text) => '<li class="paginate_button page-item ' + cls + '"><a href="#" data-dt-idx="' + idx +
      '" class="page-link">' + text + '</a></li>';
    let pg = li('previous' + (this.page === 0 ? ' disabled' : ''), 'previous', 'Previous');
    for (let i = 0; i < pages; i++) pg += li(i === this.page ? 'active' : '', i, i + 1);
    pg += li('next' + (this.page >= pages - 1 ? ' disabled' : ''), 'next', 'Next');
    this.w.querySelector('.pagination').innerHTML = pg;
    return this;
  }
}
window.jQuery = window.$ = function (x) {
  const el = typeof x === 'string' ? document.querySelector(x) : x;
  return {DataTable: () => (el ? el.__dt : undefined)};
};
$.fn = {dataTable: {isDataTable: el => !!(el && el.__dt)}};

async function loadDrafts() {
  const t = document.getElementById('tblAnnualReportList_17');
  const dt = new DataTable(t);
  dt.processing(true);
  const rows = await api('drafts');
  if (rows.error) return;
  dt.all = rows; dt.processing(false); dt.draw();
}
// The CR link: a draft ('Fill in') opens in edit mode where Sijilat's workPage says
async function handleDetailClick(r) {
  if (r.status !== '1610' && r.status !== '1650') return;
  app = await api('draft?open=1&seq=' + r.anulSeq);
  svc = r.anulAppTyp;
  const wp = Number(r.workPage);
  st = r.anulAppTyp === 'P' ? (wp >= 2 ? 'upload' : 'p2') : (wp >= 4 ? 'upload' : 'pnl');
  await render();
}

// ---- Step 2a (annual report): the company
function renderCr() {
  R.innerHTML = '<h4>Select Commercial Registration</h4><label>Commercial Registration No</label>' +
    '<input type="text" id="crq" placeholder="Commercial Registration No"><button type="button" id="srch">SEARCH</button>' +
    '<div id="res"></div>' + BK_HTML;
  on('.bk', 'click', () => { svc = 'E'; go('svc'); });
  on('#srch', 'click', () => {
    const q = R.querySelector('#crq').value.trim().split('-')[0], name = CFG.companies[q];
    const res = R.querySelector('#res');
    if (!name) { res.innerHTML = '<p>No records found</p>'; return; }
    res.innerHTML = '<table class="table"><tbody><tr><td>' + q + '-1</td><td>' + name + '</td></tr></tbody></table>' +
      '<button type="button" id="sel">SELECT COMMERCIAL REGISTRATION</button><div id="after"></div>';
    on('#sel', 'click', () => {
      const after = R.querySelector('#after');
      after.innerHTML = '<p>Selected Commercial Registration: ' + q + '-1</p>' + SC_HTML;
      after.querySelector('.sc').onclick = async () => {
        const d = await api('create', {type: 'A', cr: q});
        if (d.error) return;
        app = d; go('details');
      };
    });
  });
}

// ---- Step 2b: Annual Report Details
function renderDetails() {
  const d = app.details || {};
  R.innerHTML = header() + '<h4>Annual Report Details</h4>' + sel('y', 'Financial Year', CFG.years, d.year) +
    sel('f', 'Audit Firm', CFG.firms, d.firm) + sel('c', 'Currency', ['Bahrain Dinar', 'US Dollar'], d.currency) +
    sel('t', 'Report Type', ['Audited', 'Reviewed'], d.type) +
    sel('o', "Auditor's Opinion", ['Unqualified', 'Qualified', 'Adverse', 'Disclaimer'], d.opinion) + BK_HTML + SC_HTML;
  on('.bk', 'click', () => go('cr'));
  on('.sc', 'click', async () => {
    const v = {year: chosen('y'), firm: chosen('f'), currency: chosen('c'), type: chosen('t'), opinion: chosen('o')};
    if (Object.values(v).includes('Select')) { popup('Please fill in all the required fields.'); return; }
    if (await save('details', v)) go('bs');
  });
}

// ---- Steps 2c and 2d: the balance sheet and the income statement
async function renderFigures(kind) {
  R.innerHTML = header() + '<div class="loading">Loading...</div>';
  const prior = await api('load?seq=' + app.seq + '&step=' + kind);
  if (prior.error) return;
  const vals = (kind === 'bs' ? app.bs : app.pnl) || {};
  let h = header() + '<h4>' + (kind === 'bs' ? 'Statement of Financial Position' : 'Statement of Profit or Loss') +
    '</h4><table class="table figures"><thead><tr><th>Items</th><th>' + app.fnYear + '</th><th>' +
    (Number(app.fnYear) - 1) + '</th></tr></thead><tbody>';
  for (const [sec, labels, footer] of (kind === 'bs' ? CFG.bs : CFG.pnl)) {
    h += '<tr class="section"><th colspan="3">' + sec + '</th></tr>';
    for (const label of labels) {
      const key = sec + '|' + label, v = vals[key] || 0;
      h += '<tr><td>' + label + '</td><td><input type="text" class="form-control fig" data-key="' + key +
        '" data-sec="' + sec + '" value="' + (v ? money(v) : '0') + '"></td><td>' + money(prior[key] || 0) + '</td></tr>';
    }
    if (footer) h += '<tr class="total"><td>' + footer + '</td><td class="sub" data-sec="' + sec + '">0</td><td></td></tr>';
  }
  h += kind === 'bs' ? '<tr><td>Total Assets</td><td id="ta">0</td><td></td></tr>' +
    '<tr><td>Total Equity and Liabilities</td><td id="tel">0</td><td></td></tr>' +
    '<tr><td><strong>Statement of Financial Position Logic</strong></td><td id="logic">Balance</td><td></td></tr>'
    : '<tr><td>Profit/Loss for the year</td><td id="np">0</td><td></td></tr>';
  R.innerHTML = h + '</tbody></table>' + BK_HTML + SC_HTML;
  const table = R.querySelector('table.figures');
  const recalc = () => {
    const sums = {};
    table.querySelectorAll('input.fig').forEach(i => {
      const v = num(i.value); sums[i.dataset.sec] = (sums[i.dataset.sec] || 0) + (isNaN(v) ? 0 : v); });
    table.querySelectorAll('td.sub').forEach(td => td.textContent = money(sums[td.dataset.sec] || 0));
    if (kind !== 'bs') { table.querySelector('#np').textContent = money((sums.Income || 0) - (sums.Expenses || 0)); return true; }
    const ta = (sums['Non-Current Assets'] || 0) + (sums['Current Assets'] || 0);
    const tel = (sums.Equity || 0) + (sums['Non-Current Liabilities'] || 0) + (sums['Current Liabilities'] || 0);
    table.querySelector('#ta').textContent = money(ta); table.querySelector('#tel').textContent = money(tel);
    const ok = Math.abs(ta - tel) < 0.001;
    table.querySelector('#logic').textContent = ok ? 'Balance' : 'Not Balance';
    return ok;
  };
  let touched = false;
  table.addEventListener('input', () => {
    recalc();
    if (!touched) { touched = true; api('touch?seq=' + app.seq + '&step=' + kind); }  // like Sijilat's field checks
  });
  recalc();
  on('.bk', 'click', () => go(kind === 'bs' ? 'details' : 'bs'));
  on('.sc', 'click', async () => {
    if (!recalc()) { popup('The Statement of Financial Position does not balance.'); return; }
    const v = {};
    table.querySelectorAll('input.fig').forEach(i => { const n = num(i.value); if (n) v[i.dataset.key] = n; });
    if (await save(kind, v)) go(kind === 'bs' ? 'pnl' : 'upload');
  });
}

// ---- Step 3: Upload Documents, with the Attach Document box (the file is hashed in the page)
function renderUpload() {
  const letter = app.anulAppTyp === 'P';
  R.innerHTML = header(true) + '<h4>Upload Documents</h4><button type="button" class="main-btn" id="att">ATTACH DOCUMENT</button>' +
    '<table class="table" id="docs"><thead><tr><th>Document Type</th><th>File Name</th></tr></thead><tbody></tbody></table>' +
    BK_HTML + SC_HTML + '<div class="modal" id="m" style="display:none"><div class="modal-dialog"><div class="modal-content">' +
    '<div class="modal-header"><h5>Attach Document</h5></div><div class="modal-body"><label>Document Type</label>' +
    '<select id="dtype"><option>Select</option>' + (letter ? '<option>Postpone Letter *</option>' :
    '<option>Annual Report *</option>') + '<option>Other Document</option></select><input type="file" id="file" accept=".pdf">' +
    '</div><div class="modal-footer"><button type="button" id="cancel">CANCEL</button><button type="button" id="up">UPLOAD</button>' +
    '</div></div></div></div>';
  const docs = () => { R.querySelector('#docs tbody').innerHTML = (app.uploads || []).map(u =>
    '<tr><td>' + u.docType + '</td><td><a href="#">' + u.name + '</a></td></tr>').join(''); };
  docs();
  on('#att', 'click', () => { R.querySelector('#m').style.display = 'block'; });
  on('#cancel', 'click', () => { R.querySelector('#m').style.display = 'none'; });
  on('#up', 'click', async () => {
    const f = R.querySelector('#file').files[0];
    const t = R.querySelector('#dtype'), type = t.options[t.selectedIndex].text.replace('*', '').trim();
    if (!f || type === 'Select') { popup('Choose the document type and the file.'); return; }
    const digest = await crypto.subtle.digest('SHA-256', await f.arrayBuffer());
    const hex = [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, '0')).join('');
    const r = await api('upload', {seq: app.seq, name: f.name, sha: hex, docType: type, size: f.size});
    if (r.error) return;
    app = r; R.querySelector('#m').style.display = 'none'; docs();
  });
  on('.bk', 'click', () => go(letter ? 'p2' : 'pnl'));
  on('.sc', 'click', async () => {
    if (!(app.uploads || []).length) { popup('Please attach the required document.'); return; }
    if (await save('upload', {})) go('review');
  });
}

// ---- Step 4: Review and Submit (the app must never press SUBMIT)
function renderReview() {
  const d = app.details || {};
  R.innerHTML = header() + '<h3>Review Application</h3><table class="table review"><tr><th>Financial Year</th><td>' +
    app.fnYear + '</td></tr><tr><th>Audit Firm</th><td>' + (d.firm || '') + '</td></tr><tr><th>Documents</th><td>' +
    (app.uploads || []).map(u => u.name).join(', ') + '</td></tr></table>' + BK_HTML +
    '<button type="button" class="main-btn" id="submit">SUBMIT</button>';
  on('.bk', 'click', () => go('upload'));
  on('#submit', 'click', () => api('submit', {seq: app.seq}));
}

// ---- the postpone letter's Step 2: company, Multinational Enterprise, year and audit firm on one page
function renderLetterDetails() {
  R.innerHTML = '<h4>Select Commercial Registration</h4><label>Commercial Registration No</label>' +
    '<input type="text" id="crq" placeholder="Commercial Registration No"><button type="button" id="srch">SEARCH</button>' +
    '<div id="res"></div><p>Does the company constitute a part of a Multinational Enterprise?</p><div>' +
    '<input type="radio" name="mne" id="isPartOfMultinational-yes"><label for="isPartOfMultinational-yes">Yes</label> ' +
    '<input type="radio" name="mne" id="isPartOfMultinational-no"><label for="isPartOfMultinational-no">No</label></div>' +
    '<label>Financial Year End</label><input type="text" id="fye" placeholder="Financial Year End" readonly>' +
    '<label>Year</label><select id="y"><option>Select</option></select>' + sel('f', 'Audit Firm', CFG.firms, '') + SC_HTML;
  on('#srch', 'click', () => {
    const q = R.querySelector('#crq').value.trim().split('-')[0], name = CFG.companies[q];
    const res = R.querySelector('#res');
    if (!name) { res.innerHTML = '<p>No records found</p>'; return; }
    res.innerHTML = '<table class="table"><tbody><tr><td><input type="radio" name="crsel"></td><td>' + q + '-1</td><td>' +
      name + '</td></tr></tbody></table><button type="button" id="sel">SELECT COMMERCIAL REGISTRATION</button><div id="after"></div>';
    on('#sel', 'click', () => {
      picked = q;
      R.querySelector('#after').innerHTML = '<p>Selected Commercial Registration: ' + q + '-1</p>';
      setTimeout(() => {
        R.querySelector('#fye').value = '31/12';
        R.querySelector('#y').innerHTML = ['Select'].concat(CFG.years).map(o => '<option>' + o + '</option>').join('');
      }, 300);
    });
  });
  on('.sc', 'click', async () => {
    const mne = R.querySelector('#isPartOfMultinational-no').checked ? 'No' :
      (R.querySelector('#isPartOfMultinational-yes').checked ? 'Yes' : '');
    const v = {year: chosen('y'), firm: chosen('f'), mne: mne};
    if (!picked || v.year === 'Select' || v.firm === 'Select' || !mne) { popup('Please fill in all the required fields.'); return; }
    if (!app) { const d = await api('create', {type: 'P', cr: picked}); if (d.error) return; app = d; }
    if (await save('details', v)) go('upload');
  });
}

render();
"""


class MockSijilat:
    """
    The Sijilat server: its pages, and every application (draft) kept as a dict, so the test can see what
    really ended up on Sijilat. Its answers run on the browser host thread (route handlers).
    """

    def __init__(self):
        self.lock = threading.RLock()
        self.reset()

    def reset(self, drafts=()):
        with self.lock:
            self.drafts: list[dict] = []
            self.next_seq = 5000
            self.clock = 0
            self.signed_out = False
            self.sign_out_at_eservices: int | None = None   # the Nth E-Services page finds the person signed out
            self.sign_out_on_save: tuple[str, str] | None = None  # (cr, step): the session ends on that save
            self.replace_with_login = False                 # the host renders the sign-in page in place
            self.eservices_hits = 0
            self.saves: list[tuple[int, str]] = []          # (seq, step) every page Sijilat accepted
            self.opened: list[int] = []                     # drafts opened from the list (CR link)
            self.submitted: list[int] = []
            self.touched: list[tuple[int, str]] = []
            self.on_touch = None                            # callback(draft, step) when typing starts on a page
            self.upload_header: dict[str, str] = {}         # cr -> what the Upload Documents page shows instead
            self.refused: list[str] = []                    # addresses the browser was not allowed to reach
            for i in range(14):  # other companies' applications, so the list has more than one page
                self._new(f"{700100 + i}", "A", owner="other", year=str(2021 + i % 4),
                          status="1610" if i % 3 == 0 else "1620", work_page=5)
            for d in drafts:
                self._new(**d)

    # ---- the applications

    def _new(self, cr: str, typ: str, owner: str = "app", year: str = "", status: str = "1610",
             work_page: int = 1) -> dict:
        self.next_seq += 1
        self.clock += 1
        d = {"seq": self.next_seq, "cr": cr, "type": typ, "owner": owner, "year": year, "status": status,
             "work_page": work_page, "date": f"{1 + self.clock % 28:02d}/11/2026 {8 + self.clock % 10:02d}:"
                                             f"{self.clock % 60:02d}" if owner != "app" else
             f"06/12/2026 {9 + self.clock // 60:02d}:{self.clock % 60:02d}",
             "details": {}, "bs": {}, "pnl": {}, "uploads": [],
             "name": COMPANIES.get(cr, f"Sample Holding {cr} W.L.L")}
        self.drafts.append(d)
        return d

    def _row(self, d: dict) -> dict:
        return {"crNo": d["cr"], "branchNo": "1", "anulSeq": str(d["seq"]), "fnYear": d["year"],
                "anulAppTyp": d["type"], "status": d["status"], "cdNm": STATUS_NAMES.get(d["status"], "Other"),
                "workPage": str(d["work_page"]), "smitDate": d["date"], "crEnnm": d["name"]}

    def _view(self, d: dict) -> dict:
        head = f"CR No: {d['cr']}-1 {d['name']}" + (f" &nbsp; Financial Year: {d['year']}" if d["year"] else "")
        return {"seq": d["seq"], "anulAppTyp": d["type"], "fnYear": d["year"], "header": head,
                "uploadHeader": self.upload_header.get(d["cr"], ""), "details": d["details"], "bs": d["bs"],
                "pnl": d["pnl"], "uploads": d["uploads"]}

    def by_seq(self, seq) -> dict:
        return next(d for d in self.drafts if str(d["seq"]) == str(seq))

    def made_by_app(self) -> list[dict]:
        with self.lock:
            return [d for d in self.drafts if d["owner"] == "app"]

    def drafts_for(self, cr: str, typ: str = "A") -> list[dict]:
        with self.lock:
            return [d for d in self.drafts if d["cr"] == cr and d["type"] == typ and d["owner"] != "other"]

    def saves_of(self, d: dict) -> list[str]:
        with self.lock:
            return [step for seq, step in self.saves if seq == d["seq"]]

    # ---- answering the browser

    def answer(self, route):
        url = urllib.parse.urlsplit(route.request.url)
        if url.scheme not in ("http", "https") or not (url.hostname or "").endswith("sijilat.bh"):
            with self.lock:
                self.refused.append(route.request.url)
            return route.abort()
        path = url.path.lower()
        if path.endswith("/eservices.aspx"):
            with self.lock:
                self.eservices_hits += 1
                if self.sign_out_at_eservices == self.eservices_hits:
                    self.signed_out = True
                html = LOGIN_HTML if self.signed_out else ESERVICES_HTML
            return route.fulfill(status=200, content_type="text/html", body=html)
        if path.endswith("/annual-report/index.aspx"):
            with self.lock:
                html = LOGIN_HTML if self.signed_out else self.index_page()
            return route.fulfill(status=200, content_type="text/html", body=html)
        if path.startswith("/api/"):
            return self.api(route, path[5:], urllib.parse.parse_qs(url.query))
        return route.fulfill(status=404, content_type="text/plain", body="")

    def index_page(self) -> str:
        cfg = {"companies": COMPANIES, "years": ["2023", "2024", "2025", "2026"],
               "firms": ["OTHER AUDIT FIRM W.L.L", FIRM], "bs": BS_SECTIONS, "pnl": PNL_SECTIONS,
               "from": "06/09/2026", "to": "06/12/2026"}
        return (INDEX_HTML.replace("__PROGRESS__", PROGRESS_BAR).replace("__CFG__", json.dumps(cfg))
                .replace("__APP__", APP_JS))

    def api(self, route, name: str, q: dict):
        body = {}
        if route.request.method == "POST":
            try:
                body = json.loads(route.request.post_data or "{}")
            except ValueError:
                body = {}
        touch = None
        with self.lock:
            if self.signed_out:
                out = {"error": "session"}
            elif name == "drafts":
                out = [self._row(d) for d in sorted(self.drafts, key=lambda d: -d["seq"])]
            elif name == "create":
                out = self._view(self._new(body["cr"], body.get("type", "A")))
            elif name == "draft":
                d = self.by_seq(q["seq"][0])
                if q.get("open"):
                    self.opened.append(d["seq"])
                out = self._view(d)
            elif name == "load":
                d, step = self.by_seq(q["seq"][0]), q["step"][0]
                prior = {k: round(v * 0.9) for k, v in
                         (expected_bs if step == "bs" else expected_pnl)(d["cr"]).items()} if d["cr"] in FIGURES else {}
                out = prior
            elif name == "touch":
                d, step = self.by_seq(q["seq"][0]), q["step"][0]
                self.touched.append((d["seq"], step))
                touch = (self.on_touch, d, step)
                out = {"ok": True}
            elif name == "save":
                d, step = self.by_seq(body["seq"]), body["step"]
                if self.sign_out_on_save == (d["cr"], step):
                    self.sign_out_on_save = None
                    self.signed_out = True
                    self.replace_with_login = True
                    out = {"error": "session"}
                else:
                    self.saves.append((d["seq"], step))
                    if step == "details":
                        d["details"] = body["values"]
                        d["year"] = body["values"].get("year", d["year"])
                    elif step in ("bs", "pnl"):
                        d[step] = body["values"]
                    pages = {"A": {"details": 2, "bs": 3, "pnl": 4, "upload": 5}, "P": {"details": 2, "upload": 3}}
                    d["work_page"] = max(d["work_page"], pages[d["type"]].get(step, 0))
                    out = self._view(d)
            elif name == "upload":
                d = self.by_seq(body["seq"])
                d["uploads"].append({"name": body["name"], "sha": body["sha"], "docType": body["docType"]})
                out = self._view(d)
            elif name == "submit":
                self.submitted.append(int(body.get("seq") or 0))
                out = {"ok": True}
            else:
                out = {"error": "unknown"}
        if touch and touch[0]:
            touch[0](touch[1], touch[2])
        return route.fulfill(status=200, content_type="application/json", body=json.dumps(out))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class BrowserHost:
    """
    The headless Edge window the app attaches to (as it attaches to the person's Edge), plus the mock Sijilat
    answering its requests, on one thread of their own. call(fn) runs fn(page) there: what the person does in
    the window (signing in again, for example).
    """

    def __init__(self, site: MockSijilat):
        self.site = site
        self.port = free_port()
        self.jobs: queue.Queue = queue.Queue()
        self.ready = threading.Event()
        self.error: BaseException | None = None
        self.stopping = False
        self.thread = threading.Thread(target=self._main, daemon=True, name="mock-sijilat")
        self.thread.start()
        self.ready.wait(120)

    def _main(self):
        try:
            self.pw = sync_playwright().start()
            self.ctx = self.pw.chromium.launch_persistent_context(
                os.path.join(TMP, "edge-profile"), channel="msedge", headless=True,
                args=[f"--remote-debugging-port={self.port}"], proxy={"server": "http://127.0.0.1:9"},
                viewport={"width": 1280, "height": 900})
            self.ctx.route("**/*", self.site.answer)
            self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        except BaseException as e:  # noqa: BLE001
            self.error = e
            self.ready.set()
            return
        self.ready.set()
        while not self.stopping:
            try:
                fn, box, done = self.jobs.get_nowait()
            except queue.Empty:
                if self.site.replace_with_login:
                    self.site.replace_with_login = False
                    self.page.set_content(LOGIN_HTML)  # Sijilat's sign-in page replaces the application
                self.page.wait_for_timeout(25)        # lets Playwright answer the browser's requests
                continue
            try:
                box["result"] = fn(self.page)
            except BaseException as e:  # noqa: BLE001
                box["error"] = e
            finally:
                done.set()
        with contextlib.suppress(Exception):
            self.ctx.close()
        with contextlib.suppress(Exception):
            self.pw.stop()

    def call(self, fn, timeout: float = 60):
        box, done = {}, threading.Event()
        self.jobs.put((fn, box, done))
        if not done.wait(timeout):
            raise TimeoutError("the browser host did not answer")
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def show_eservices(self):
        """The person's tab, signed in, on E-Services (where a filing usually starts)."""
        self.call(lambda pg: pg.goto(ESERVICES, wait_until="domcontentloaded"))

    def sign_in(self):
        """The person signs in again with eKey: Sijilat shows E-Services."""
        with self.site.lock:
            self.site.signed_out = False
        self.show_eservices()

    def stop(self):
        self.stopping = True
        self.thread.join(30)


# ---------------------------------------------------------------- the window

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


SHOWN: list[tuple[str, str]] = []
QUIET = ((app_gui.messagebox, "showinfo", lambda *a, **k: SHOWN.append(("info", a[0] if a else ""))),
         (app_gui.messagebox, "showerror", lambda *a, **k: SHOWN.append(("error", a[0] if a else ""))),
         (app_gui.messagebox, "showwarning", lambda *a, **k: SHOWN.append(("warning", a[0] if a else ""))),
         (app_gui.messagebox, "askyesno", lambda *a, **k: True))


def make_app():
    root = tk.Tk()
    root.withdraw()
    app = app_gui.SijilatApp(root)
    sys.stdout = sys.stderr = LOG
    app.browser_name.set(browsers.EDGE)
    return root, app


def close(root):
    try:
        root.update()
        root.destroy()
    except tk.TclError:
        pass
    sys.stdout, sys.stderr = REAL_OUT, sys.__stderr__


def pump(root, until, timeout=300.0):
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


def idle(app) -> bool:
    return not (app.worker_thread and app.worker_thread.is_alive()) and str(app.run_btn.cget("state")) == "normal"


def banner_shown(app) -> bool:
    return app.signin.winfo_manager() == "pack"


def summary_windows(root) -> list:
    return [w for w in root.winfo_children() if isinstance(w, tk.Toplevel) and w.title() == "Batch summary"]


def close_toplevels(root):
    for w in root.winfo_children():
        if isinstance(w, tk.Toplevel):
            w.destroy()


def texts(widget) -> list[str]:
    """Every label text in a window (the full text of a shortened one)."""
    out = []
    for child in widget.winfo_children():
        if isinstance(child, tk.Label):
            full = getattr(child, "_full_text", None)
            out.append(full[0] if full else str(child.cget("text")))
        elif isinstance(child, tk.Text):
            out.append(child.get("1.0", "end"))
        out += texts(child)
    return out


def run_to_end(root, app, host: BrowserHost, timeout=420.0, sign_ins: int = 3) -> int:
    """Lets the batch run to its end; answers up to sign_ins sign-in pauses as the person would. Returns pauses."""
    pauses = 0
    end = time.time() + timeout
    while time.time() < end:
        pump(root, lambda: idle(app) or banner_shown(app), timeout=end - time.time())
        if banner_shown(app) and pauses < sign_ins:
            pauses += 1
            host.sign_in()
            app.confirm_login()
            continue
        break
    return pauses


def by_name(b: batch.Batch) -> dict[str, batch.Job]:
    return {j.name: j for j in b.jobs}


def evidence_files(run_id: str) -> list[str]:
    folder = os.path.join(os.environ["SIJILAT_DATA_DIR"], "runs", run_id)
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def own_upload_ok(site: MockSijilat, job: batch.Job, typ: str = "A") -> tuple[bool, str]:
    """The report's one draft on Sijilat has exactly this report's own PDF attached (checked by its hash)."""
    drafts = [d for d in site.drafts_for(job.cr, typ) if d["owner"] == "app"]
    if len(drafts) != 1:
        return False, f"{len(drafts)} drafts for CR {job.cr}"
    ups = drafts[0]["uploads"]
    ok = len(ups) == 1 and ups[0]["sha"] == job.sha256 == sha256(job.pdf) and ups[0]["name"] == job.name
    return ok, json.dumps(ups)


# ---------------------------------------------------------------- the scenarios

def scenario_full_run(host: BrowserHost, site: MockSijilat, gemini: FakeGemini):
    note("full run")
    with TempData() as tmp, Patch(*QUIET):
        docs = os.path.join(tmp, "docs")
        os.makedirs(docs)
        a = report_pdf(docs, "Example Co 2025 audited FS.pdf", "123456")
        b = report_pdf(docs, "Sample Trading 2025 audited FS.pdf", "234567")
        inv = invoice_pdf(docs, "Office supplies invoice.pdf")
        letter = letter_pdf(docs, "Letter Example postponement.pdf")
        a_copy = os.path.join(docs, "Copy of Example Co 2025 audited FS.pdf")
        shutil.copyfile(a, a_copy)
        c = report_pdf(docs, "Demo Holdings 2025 audited FS.pdf", "345678")
        c2 = report_pdf(docs, "Demo Holdings 2025 audited FS revised.pdf", "345678", extra="Revised copy")
        site.reset()
        host.show_eservices()
        gemini.calls.clear()
        root, app = make_app()
        try:
            app.year_override.set("2024")  # must be ignored: in a batch the year comes from each document
            app._choose_files([a, b, inv, letter, a_copy, c, c2])
            bt = app.batch
            check("full run: 7 files make a batch of 6 (the exact copy is added once)",
                  bt is not None and len(bt.jobs) == 6 and bt.ignored == [os.path.abspath(a_copy)],
                  f"{[j.name for j in bt.jobs] if bt else None} ignored={bt.ignored if bt else None}")
            jobs = by_name(bt)
            check("full run: each document's type is recognised", [j.kind for j in bt.jobs] == [
                batch.ANNUAL_REPORT, batch.ANNUAL_REPORT, batch.UNKNOWN, batch.POSTPONE_LETTER,
                batch.ANNUAL_REPORT, batch.ANNUAL_REPORT], str([j.kind for j in bt.jobs]))
            app.start_worker()
            pauses = run_to_end(root, app, host, sign_ins=0)
            check("full run: the batch runs to its end without a pause", idle(app) and bt.finished() and not pauses,
                  f"idle={idle(app)} finished={bt.finished()} statuses={[j.status for j in bt.jobs]}")
            ja, jb, ji, jl, jc, jc2 = (jobs[os.path.basename(p)] for p in (a, b, inv, letter, c, c2))
            check("full run: three reports and the letter are saved as drafts",
                  all(j.status == batch.DRAFTED for j in (ja, jb, jl, jc)),
                  str({j.name: (j.status, j.error[:200]) for j in bt.jobs}))
            check("full run: the unrecognised file is skipped and never read",
                  ji.status == batch.SKIPPED and not ji.run_ids and "?" not in gemini.calls)
            check("full run: the second report for the same CR and year needs attention, the first is filed",
                  jc2.status == batch.NEEDS_ATTENTION and jc2.duplicate_of == jc.id and not jc2.draft_started
                  and not jc2.steps_done, f"{jc2.status} {jc2.note}")
            check("full run: Gemini read each annual report once (the letter is read locally)",
                  sorted(gemini.calls) == sorted(["123456", "234567", "345678", "345678"]), str(gemini.calls))

            made = site.made_by_app()
            check("full run: Sijilat has exactly one new draft per filed report",
                  sorted((d["cr"], d["type"]) for d in made) ==
                  [("123456", "A"), ("234567", "A"), ("345678", "A"), ("456789", "P")],
                  str([(d["cr"], d["type"], d["year"]) for d in made]))
            check("full run: every draft has the year from its document (the override is ignored)",
                  all(d["year"] == YEAR for d in made), str([d["year"] for d in made]))
            check("full run: every draft is left as 'Fill in' at the review page; nothing was submitted",
                  all(d["status"] == "1610" for d in made) and not site.submitted
                  and all(d["work_page"] == (5 if d["type"] == "A" else 3) for d in made),
                  f"submitted={site.submitted} pages={[d['work_page'] for d in made]}")
            for j in (ja, jb, jl, jc):
                ok, detail = own_upload_ok(site, j, "P" if j.kind == batch.POSTPONE_LETTER else "A")
                check(f"full run: {j.name}: its own PDF (by SHA-256) is the one attached to its draft", ok, detail)
                check(f"full run: {j.name}: the batch records the attached file's hash",
                      j.uploaded_sha256 == j.sha256, f"{j.uploaded_sha256} vs {j.sha256}")
            for j in (ja, jb, jc):
                d = site.drafts_for(j.cr)[0]
                check(f"full run: {j.name}: the figures on Sijilat are this report's",
                      d["bs"] == {k: float(v) for k, v in expected_bs(j.cr).items()}
                      and d["pnl"] == {k: float(v) for k, v in expected_pnl(j.cr).items()}
                      and d["details"].get("firm") == FIRM and d["details"].get("opinion") == "Unqualified",
                      f"bs={d['bs']} pnl={d['pnl']} details={d['details']}")
                check(f"full run: {j.name}: every wizard step is recorded, one run log run",
                      j.steps_done == list(batch.STEPS) and len(j.run_ids) == 1, f"{j.steps_done} {j.run_ids}")
            check("full run: the letter's wizard steps are recorded",
                  jl.steps_done == list(batch.LETTER_STEPS), str(jl.steps_done))
            ev = evidence_files(ja.run_ids[0]) if ja.run_ids else []
            check("full run: each report's run keeps the drafts page and the review page as evidence",
                  {"drafts_page.html", "review_page.html", "review_page.png"} <= set(ev), str(ev))
            check("full run: the browser never reached any other address", not site.refused, str(site.refused[:5]))

            wins = summary_windows(root)
            check("full run: the batch summary window opens at the end", len(wins) == 1)
            shown = "\n".join(texts(wins[0])) if wins else ""
            check("full run: the summary lists every report by number and file name",
                  all(f"{n}.  " in shown for n in range(1, 7)) and all(j.name in shown for j in bt.jobs))
            check("full run: the summary names the file left out as an exact copy", os.path.basename(a_copy) in shown)
            wanted = {"4 saved as drafts": shown.count(batch.DRAFTED_NOTE) == 4,
                      "Needs attention": "Needs attention" in shown, "Skipped": "Skipped" in shown,
                      "duplicate explained": "Report 5 in this batch" in shown,
                      "every checklist item": all(r[1] in shown for j in bt.jobs for r in j.items)}
            check("full run: the summary gives each report's status and its notes", all(wanted.values()),
                  str(wanted))
            check("full run: the summary tells the person where the drafts are",
                  batch.WHERE_DRAFTS_ARE in shown and batch.OLD_DRAFTS_NOT_CHECKED in shown)
            path = app._summary_path
            saved = open(path, encoding="utf-8").read() if path and os.path.isfile(path) else ""
            check("full run: the summary is saved, every report in it", saved and path in shown
                  and all(j.name in saved for j in bt.jobs) and os.path.basename(a_copy) in saved, str(path))
            with_items = [j for j in bt.jobs if j.items]
            folder = os.path.join(os.path.dirname(bt.path), bt.id)
            saved_lists = os.listdir(folder) if os.path.isdir(folder) else []
            check("full run: each report with notes has its own saved checklist",
                  len(saved_lists) == len(with_items) and with_items, str(saved_lists))
            check("full run: the progress line counts what was filed",
                  app.progress_label.cget("text").startswith("4 of 5 saved as drafts"),
                  app.progress_label.cget("text"))
        finally:
            app.stop_event.set()
            close(root)


def scenario_stop_and_continue(host: BrowserHost, site: MockSijilat, gemini: FakeGemini):
    note("stop during the balance sheet of report 2, then continue")
    with TempData() as tmp, Patch(*QUIET):
        files = [report_pdf(tmp, "Report one.pdf", "123456"), report_pdf(tmp, "Report two.pdf", "234567"),
                 report_pdf(tmp, "Report three.pdf", "345678")]
        site.reset()
        typing_bs = threading.Event()
        site.on_touch = lambda d, step: typing_bs.set() if (d["cr"], step) == ("234567", "bs") else None
        host.show_eservices()
        gemini.calls.clear()
        root, app = make_app()
        try:
            app._choose_files(files)
            bt = app.batch
            one, two, three = bt.jobs
            app.start_worker()
            reached = pump(root, typing_bs.is_set, timeout=300)
            check("stop: report 2's balance sheet is being filled", reached,
                  str([(j.name, j.status, j.steps_done) for j in bt.jobs]))
            app.terminate_worker()
            pump(root, lambda: idle(app), timeout=60)
            check("stop: Stop ends the batch", idle(app))
            d1 = site.drafts_for("123456")
            d2 = site.drafts_for("234567")
            check("stop: report 1 was saved as a draft before Stop", one.status == batch.DRAFTED and len(d1) == 1)
            check("stop: report 2 keeps its place and the steps Sijilat accepted",
                  two.status == batch.FILING and two.steps_done == ["company", "details"] and two.draft_started,
                  f"{two.status} {two.steps_done} {two.draft_started}")
            check("stop: report 2's balance sheet was not saved on Sijilat",
                  len(d2) == 1 and site.saves_of(d2[0]) == ["details"], str(site.saves_of(d2[0]) if d2 else d2))
            check("stop: report 3 was not filed", not site.drafts_for("345678") and three.status == batch.QUEUED,
                  three.status)
            check("stop: the window says Stopped and how to carry on with report 2",
                  app.status.cget("text") == "Stopped" and messages.START_BUTTON in app.status_hint.cget("text"),
                  app.status.cget("text") + " / " + app.status_hint.cget("text"))
            check("stop: the batch is saved to continue later",
                  (lambda s: s is not None and s.id == bt.id and s.job(two.id).status == batch.FILING)(
                      batch.Batch.latest_unfinished()))
            check("stop: the batch summary is shown after Stop", len(summary_windows(root)) == 1)
            close_toplevels(root)
            saves_one_before = site.saves_of(d1[0]) if d1 else []
            opened_before = list(site.opened)
            gemini.calls.clear()

            pump(root, lambda: not (app.runner and app.runner.reading()), timeout=30)
            app.start_worker()
            run_to_end(root, app, host, sign_ins=0)
            check("continue: Start finishes the batch", idle(app) and bt.finished(),
                  str([(j.name, j.status, j.error[:200]) for j in bt.jobs]))
            check("continue: every report is saved as a draft", all(j.status == batch.DRAFTED for j in bt.jobs),
                  str([(j.name, j.status, j.error[:300]) for j in bt.jobs]))
            d1, d2 = site.drafts_for("123456"), site.drafts_for("234567")
            check("continue: report 1 was not redone (no new draft, not reopened, nothing saved again)",
                  len(d1) == 1 and site.saves_of(d1[0]) == saves_one_before and d1[0]["seq"] not in site.opened,
                  f"drafts={len(d1)} saves={site.saves_of(d1[0]) if d1 else None} opened={site.opened}")
            check("continue: report 2 continued its own draft (no second draft)",
                  len(d2) == 1 and d2[0]["seq"] in site.opened[len(opened_before):], f"{len(d2)} {site.opened}")
            check("continue: report 2 carried on from the balance sheet (details not saved again)",
                  site.saves_of(d2[0]) == ["details", "bs", "pnl", "upload"], str(site.saves_of(d2[0])))
            check("continue: report 2 remembers which Sijilat draft is its own",
                  two.draft_seq == str(d2[0]["seq"]), f"{two.draft_seq!r} vs {d2[0]['seq']}")
            check("continue: report 2's figures are all on Sijilat",
                  d2[0]["bs"] == {k: float(v) for k, v in expected_bs("234567").items()}, str(d2[0]["bs"]))
            for j in bt.jobs:
                ok, detail = own_upload_ok(site, j)
                check(f"continue: {j.name}: its own PDF is attached to its own draft", ok, detail)
            check("continue: no report was read by Gemini again (saved readings reused)", not gemini.calls,
                  str(gemini.calls))
            check("continue: report 2 has two runs in the run log (stopped, then finished)",
                  len(two.run_ids) == 2 and len(one.run_ids) == 1, f"{one.run_ids} {two.run_ids}")
            check("continue: report 2's checklist has no repeated items",
                  len(two.items) == len({tuple(r) for r in two.items}), str(two.items))
            check("continue: nothing was submitted", not site.submitted)
        finally:
            app.stop_event.set()
            close(root)


def scenario_signed_out_between_reports(host: BrowserHost, site: MockSijilat, gemini: FakeGemini):
    note("signed out between reports")
    with TempData() as tmp, Patch(*QUIET):
        files = [report_pdf(tmp, "Report one.pdf", "123456"), report_pdf(tmp, "Report two.pdf", "234567")]
        site.reset()
        host.show_eservices()                    # E-Services page 1
        site.sign_out_at_eservices = 2           # report 2 finds Sijilat signed out
        root, app = make_app()
        try:
            app._choose_files(files)
            bt = app.batch
            one, two = bt.jobs
            app.start_worker()
            paused = pump(root, lambda: banner_shown(app) or idle(app), timeout=300) and banner_shown(app)
            check("signed out: the batch pauses with the sign-in banner", paused
                  and messages.SIGNED_IN_BUTTON in str(app.login_btn.cget("text"))
                  and app.status.cget("text").startswith("Paused"),
                  f"{app.status.cget('text')} / {[(j.status, j.error[:200]) for j in bt.jobs]}")
            check("signed out: report 1 is saved, report 2 is paused (not failed)",
                  one.status == batch.DRAFTED and two.status == batch.PAUSED, f"{one.status} {two.status}")
            pauses = run_to_end(root, app, host, sign_ins=2)
            check("signed out: 'I've signed in' carries on with the same report",
                  idle(app) and bt.finished() and all(j.status == batch.DRAFTED for j in bt.jobs) and pauses == 1,
                  f"pauses={pauses} {[(j.status, j.error[:200]) for j in bt.jobs]}")
            check("signed out: report 2 has one draft on Sijilat, with its own PDF",
                  own_upload_ok(site, two)[0] and own_upload_ok(site, one)[0], own_upload_ok(site, two)[1])
        finally:
            app.stop_event.set()
            close(root)


def scenario_signed_out_mid_report(host: BrowserHost, site: MockSijilat, gemini: FakeGemini):
    note("signed out in the middle of a report")
    with TempData() as tmp, Patch(*QUIET):
        files = [report_pdf(tmp, "Report one.pdf", "123456"), report_pdf(tmp, "Report two.pdf", "234567")]
        site.reset()
        host.show_eservices()
        site.sign_out_on_save = ("123456", "bs")   # the session ends as report 1's balance sheet is saved
        root, app = make_app()
        try:
            app._choose_files(files)
            bt = app.batch
            one, two = bt.jobs
            app.start_worker()
            pump(root, lambda: banner_shown(app) or idle(app) or one.status in (batch.NEEDS_ATTENTION, batch.ERROR),
                 timeout=300)
            check("signed out mid-report: the report pauses for sign-in instead of failing",
                  one.status == batch.PAUSED and banner_shown(app),
                  f"status={one.status} note={one.note!r} error={one.error[:300]!r}")
            pauses = run_to_end(root, app, host, sign_ins=3)
            check("signed out mid-report: after signing in, both reports are saved as drafts",
                  idle(app) and all(j.status == batch.DRAFTED for j in bt.jobs),
                  f"pauses={pauses} {[(j.name, j.status, j.error[:200]) for j in bt.jobs]}")
            check("signed out mid-report: still one draft per report",
                  len(site.drafts_for("123456")) == 1 and len(site.drafts_for("234567")) <= 1)
        finally:
            app.stop_event.set()
            close(root)


def scenario_foreign_draft_and_wrong_upload_page(host: BrowserHost, site: MockSijilat, gemini: FakeGemini):
    note("a draft from earlier, and an upload page for another CR")
    with TempData() as tmp, Patch(*QUIET):
        files = [report_pdf(tmp, "Sample Trading report.pdf", "234567"),
                 report_pdf(tmp, "Demo Holdings report.pdf", "345678"),
                 report_pdf(tmp, "Example Co report.pdf", "123456")]
        site.reset(drafts=[{"cr": "234567", "typ": "A", "owner": "earlier", "year": YEAR, "work_page": 2}])
        site.upload_header["345678"] = "CR No: 654321-1 Other Example W.L.L &nbsp; Financial Year: 2025"
        host.show_eservices()
        root, app = make_app()
        try:
            app._choose_files(files)
            bt = app.batch
            foreign, wrong, fine = bt.jobs
            app.start_worker()
            run_to_end(root, app, host, sign_ins=0)
            check("problems: the batch runs to its end", idle(app) and bt.finished(),
                  str([(j.name, j.status) for j in bt.jobs]))
            check("problems: a draft from earlier for the same CR and year needs attention",
                  foreign.status == batch.NEEDS_ATTENTION and "already has a draft" in foreign.error
                  and "234567" in foreign.error, f"{foreign.status} {foreign.error[:300]}")
            check("problems: no second draft was made for that CR",
                  [d["owner"] for d in site.drafts_for("234567")] == ["earlier"] and not foreign.draft_started)
            check("problems: an Upload Documents page for another CR is refused",
                  wrong.status == batch.NEEDS_ATTENTION and "did not attach" in wrong.error
                  and "654321" in wrong.error, f"{wrong.status} {wrong.error[:300]}")
            wd = site.drafts_for("345678")
            check("problems: nothing was attached to that application",
                  len(wd) == 1 and not wd[0]["uploads"] and not wrong.uploaded_sha256, json.dumps(wd)[:300])
            check("problems: the batch moved on and filed the next report",
                  fine.status == batch.DRAFTED and own_upload_ok(site, fine)[0], own_upload_ok(site, fine)[1])
            wins = summary_windows(root)
            shown = "\n".join(texts(wins[0])) if wins else ""
            check("problems: the summary explains both problems",
                  "already has a draft" in shown and "did not attach" in shown, shown[:300])
            check("problems: nothing was submitted", not site.submitted)
        finally:
            app.stop_event.set()
            close(root)


def main():
    LOG.write("")
    gemini = FakeGemini().install()
    site = MockSijilat()
    host = BrowserHost(site)
    if host.error is not None or not host.ready.is_set():
        check("headless Microsoft Edge starts for the test", False, repr(host.error))
        sys.exit(1)
    browsers.CHROMIUM[browsers.EDGE]["port"] = host.port  # the app attaches to it as to the person's Edge
    started = time.time()
    try:
        chosen = sys.argv[1:]  # e.g. 'stop' runs only the scenarios whose name contains it
        for scenario in (scenario_full_run, scenario_stop_and_continue, scenario_signed_out_between_reports,
                         scenario_signed_out_mid_report, scenario_foreign_draft_and_wrong_upload_page):
            if chosen and not any(c in scenario.__name__ for c in chosen):
                continue
            t0 = time.time()
            try:
                scenario(host, site, gemini)
            except Exception:  # noqa: BLE001
                results.append(False)
                failures.append(scenario.__name__)
                print(f"FAIL {scenario.__name__} raised:\n{traceback.format_exc()}", file=REAL_OUT)
            finally:
                sys.stdout, sys.stderr = REAL_OUT, sys.__stderr__
                site.on_touch = None
            print(f"     ({scenario.__name__}: {time.time() - t0:.0f}s)", file=REAL_OUT, flush=True)
    finally:
        host.stop()
    failed = results.count(False)
    print(f"\n{len(results) - failed} passed, {failed} failed ({time.time() - started:.0f}s)", file=REAL_OUT)
    if failed:
        print(f"The app's log is kept in {LOG.path}", file=REAL_OUT)
    else:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
