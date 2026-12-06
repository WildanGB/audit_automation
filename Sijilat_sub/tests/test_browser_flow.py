"""
Tests for the Annual Report wizard flow in browser_auto.py, against local mock pages in headless Edge.

The mock pages carry Sijilat's real progress bar (ul.steps and .mobile-steps), which names every step on
every page, so a test fails if a page is ever recognised by a step name. Synthetic data only (made-up
companies, CRs and figures); nothing is sent over the network: every sijilat.bh request is answered locally.

Run with:  python -B tests/test_browser_flow.py
"""
import atexit
import contextlib
import os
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
from messages import UserMessage  # noqa: E402
from sem_map import BSLineItem, PnLLineItem, SijilatSubmission  # noqa: E402

SITE = "https://www.sijilat.bh/annual-report/index.aspx"
CR = "22222"
NAME = "Beta Services W.L.L"
HEADER = f"CR No: {CR}-1 {NAME}"
POPUP_TEXT = "Mock refusal text from the site"

# Sijilat's progress bar as it appears on the saved real review page (text only, no client data)
PROGRESS_BAR = """<div class="noprint"><ul class="steps d-flex align-items-start">
<li class="done trigger-link"><div class="number">1</div><div class="desc" style="white-space: pre-line;">Select a Service</div></li>
<li class="done trigger-link"><div class="number">2</div><div class="desc" style="white-space: pre-line;">Add Annual
Report Details</div></li>
<li class="trigger-link"><div class="number">3</div><div class="desc" style="white-space: pre-line;">Upload Documents</div></li>
<li><div class="number">4</div><div class="desc" style="white-space: pre-line;">Review and Submit</div></li></ul>
<div class="mobile-steps d-flex justify-content-start"><div><div class="pie">2 Of 4</div></div>
<div class="align-self-center"><h5>Add Annual Report Details</h5></div></div></div>"""

# A one-page wizard like Sijilat's: the progress bar stays, the part below it changes on SAVE AND CONTINUE
WIZARD_JS = r"""
const R = document.getElementById('root'); let st = CFG.start;
const sc = '<button id="sc">SAVE AND CONTINUE</button>';
function go(s) { st = s; window.__steps = (window.__steps || []).concat(s); render(); }
function hdr() { return CFG.header ? '<div class="applicant">' + CFG.header + '</div>' : ''; }
function onSave(f) { document.getElementById('sc').onclick = f; }
function render() {
 if (st === 'svc') {
  R.innerHTML = '<input type=radio id="itemService-A" name=s> Annual Report Submission <span id=b></span>';
  document.getElementById('itemService-A').onclick = () => { document.getElementById('b').innerHTML = sc; onSave(() => go('cr')); };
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
   '<select><option>Select</option><option>2025</option></select>' +
   '<select><option>Select</option><option>TRUST CIRCLE FOR ACCOUNTING AND AUDIT SERVICES</option></select>' +
   '<select><option>Select</option><option>Bahrain Dinar</option></select>' +
   '<select><option>Select</option><option>Audited</option></select>' +
   '<select><option>Select</option><option>Unqualified</option><option>Qualified</option></select>' + sc;
  onSave(() => go('bs'));
 }
 if (st === 'bs') {
  R.innerHTML = hdr() + '<table>' +
   '<tr><td>Cash And Cash Equivalents</td><td><input id=cash value="' + CFG.cash + '"></td><td>10</td></tr>' +
   '<tr><td>Other Current Assets</td><td><input id=other value="' + CFG.other + '"></td><td>0</td></tr>' +
   '<tr><td>Total Current Assets</td><td>0</td></tr>' +
   '<tr><td>Total Assets</td><td>10</td></tr><tr><td>Total Equity and Liabilities</td><td>10</td></tr>' +
   '<tr><td><strong>Statement of Financial Position Logic</strong></td><td>Balance</td></tr></table>' + sc;
  onSave(() => { window.__bs = {cash: document.getElementById('cash').value, other: document.getElementById('other').value}; go('pnl'); });
 }
 if (st === 'pnl') {
  R.innerHTML = hdr() + '<table><tr><td>Adminstrative Expenses</td><td><input id=adm value="0"></td><td>0</td></tr>' +
   '<tr><td>Profit/Loss for the year</td><td>' + CFG.siteProfit + '</td></tr></table>' + sc +
   '<div class="swal2-popup" id=pop style="display:none">' + CFG.popup + '</div>';
  onSave(() => {
   window.__pnl = document.getElementById('adm').value;
   if (CFG.popup) document.getElementById('pop').style.display = 'block'; else go('upload');
  });
 }
 if (st === 'upload') R.innerHTML = hdr() + '<h4>Upload Documents</h4><button>ATTACH DOCUMENT</button>';
}
render();
"""

REVIEW_OTHER_CR = f"""<html><body>{PROGRESS_BAR}<h3>Review Application</h3>
<div><b>Applicant Information</b> CR No: 11111-1 Alpha Trading W.L.L</div>
<h3><button>Annual Report Details</button></h3>
<table><tr><td>Total Assets</td><td>100</td></tr><tr><td><strong>Statement of Financial Position Logic</strong></td><td>Balance</td></tr></table>
<table><tr><td><strong>Adminstrative Expenses</strong></td><td>5</td></tr></table>
<button>Back</button><button>Submit</button></body></html>"""

ESERVICES = "<html><body><h5>E-Services</h5><p>Annual Report</p></body></html>"


def wizard(start: str, header: str = HEADER, cash: str = "0", other: str = "0", popup: str = "",
           site_profit: str = "0", cr_name: str = NAME) -> str:
    """The mock wizard, opened at one step."""
    import json
    cfg = json.dumps({"start": start, "header": header, "cash": cash, "other": other, "popup": popup,
                      "siteProfit": site_profit, "cr": CR, "crName": cr_name})
    return (f"<html><body>{PROGRESS_BAR}<div id=root></div>"
            f"<script>const CFG = {cfg};\n{WIZARD_JS}</script></body></html>")


def submission(**changes) -> SijilatSubmission:
    values = dict(
        company_name=NAME, cr_number=CR, financial_year="2025", currency="Bahrain Dinar",
        auditor_opinion="Unqualified",
        balance_sheet_items=[BSLineItem.model_construct(section="Current Assets",
                                                        sijilat_label="Cash And Cash Equivalents", amount=10.0)],
        income_statement_items=[PnLLineItem.model_construct(section="Income Statement - Expenses",
                                                            sijilat_label="Adminstrative Expenses", amount=5.0)],
        reported_net_profit=-5.0, reported_total_assets=10.0, reported_total_equity_and_liabilities=10.0,
    )
    values.update(changes)
    return SijilatSubmission.model_construct(**values)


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
    old = {k: getattr(obj, k, None) for k in attrs}
    missing = [k for k in attrs if not hasattr(obj, k)]
    for k, v in attrs.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            if k in missing:
                delattr(obj, k)
            else:
                setattr(obj, k, v)


def run_flow(first_page: str, data: SijilatSubmission, launch=None):
    """
    Runs run_sijilat_draft with the Sijilat tab showing first_page. The upload is recorded, not done (it has
    its own test). Returns (page, uploads, error); the page stays open for checks until the context closes.
    """
    ctx = browser().new_context()

    def answer(route):
        url = route.request.url
        if "Eservices" in url:
            return route.fulfill(body=ESERVICES, content_type="text/html")
        if "fresh=1" in url:
            return route.fulfill(body=wizard("svc"), content_type="text/html")
        return route.fulfill(body=first_page, content_type="text/html")

    ctx.route("https://www.sijilat.bh/**", answer)
    page = ctx.new_page()
    page.goto(SITE)

    class FakeBrowser:
        contexts = [ctx]

    @contextlib.contextmanager
    def connect():
        yield FakeBrowser()

    uploads = []

    def no_launch(pg):
        raise AssertionError("a new application was started, but the open one should have been continued")

    review.reset()
    error = None
    with patched(ba.browsers, connect=connect), \
            patched(ba, upload_annual_report_pdf=lambda pg, path, doc_type="Annual Report": uploads.append(path),
                    _launch_annual_report_service=launch or no_launch):
        try:
            ba.run_sijilat_draft(data, pdf_path="report.pdf")
        except Exception as e:  # noqa: BLE001 - the tests look at what the person would be told
            error = e
    return ctx, page, uploads, error


def texts(page_name: str) -> list[str]:
    return [i.text for i in review.items() if i.page == page_name]


# ---------------------------------------------------------------------------------------------- tests


def test_each_screen_is_recognised_despite_progress_bar():
    ctx = browser().new_context()
    try:
        expected = [(wizard(step), screen) for step, screen in
                    [("svc", "start"), ("cr", "cr"), ("details", "details"), ("bs", "bs"), ("pnl", "pnl"),
                     ("upload", "upload")]]
        expected += [(REVIEW_OTHER_CR, "review"),
                     (f"<html><body>{PROGRESS_BAR}<p>Loading</p></body></html>", "start"),  # step names are no page
                     (ESERVICES, "start")]
        for html, screen in expected:
            page = ctx.new_page()  # a fresh page each time: the wizard's script declares constants
            page.set_content(html)
            assert ba.current_screen(page) == screen, (screen, ba.current_screen(page))
            page.close()
    finally:
        ctx.close()


def test_review_page_of_same_cr_starts_new_application():
    ctx = browser().new_context()
    page = ctx.new_page()
    try:
        page.set_content(REVIEW_OTHER_CR.replace("11111-1 Alpha Trading W.L.L", HEADER))
        review.reset()
        assert ba._resume_from(page, submission()) == "start"
    finally:
        ctx.close()


def test_details_to_balance_sheet_is_not_a_refusal():
    ctx, page, uploads, error = run_flow(wizard("details"), submission())
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert page.evaluate("window.__steps") == ["bs", "pnl", "upload"]
        assert uploads == ["report.pdf"]
    finally:
        ctx.close()


def test_review_page_of_another_cr_starts_new_application():
    launched = []

    def launch(pg):
        launched.append(pg.url)
        pg.goto(SITE + "?fresh=1")

    ctx, page, uploads, error = run_flow(REVIEW_OTHER_CR, submission(), launch=launch)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert len(launched) == 1
        assert page.evaluate("window.__steps") == ["cr", "details", "bs", "pnl", "upload"]
        assert uploads == ["report.pdf"]
    finally:
        ctx.close()


def test_same_cr_with_other_name_continues_and_lists_name():
    shown = f"CR No: {CR}-1 BETA SERVICES HOLDINGS W.L.L"
    ctx, page, uploads, error = run_flow(wizard("bs", header=shown),
                                         submission(company_name="Beta Services Holding W.L.L"))
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert page.evaluate("window.__steps") == ["pnl", "upload"]
        company = texts(review.COMPANY)
        assert len(company) == 1 and "Beta Services Holding W.L.L" in company[0] and "HOLDINGS" in company[0], company
        assert "Cash" not in company[0], company  # quotes the CR line, not the page below it
        assert ba.cr_context(f"Applicant\nCR No: {CR}-1\nBeta Services\nCash 10", CR) == f"CR No: {CR}-1 Beta Services"
    finally:
        ctx.close()


def test_resume_on_balance_sheet_keeps_hand_corrected_boxes():
    items = [BSLineItem.model_construct(section="Current Assets", sijilat_label="Cash And Cash Equivalents",
                                        amount=10.0),
             BSLineItem.model_construct(section="Current Assets", sijilat_label="Prepaid Widgets", amount=500.0)]
    ctx, page, uploads, error = run_flow(wizard("bs", cash="12", other="500"),
                                         submission(balance_sheet_items=items))
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert page.evaluate("window.__bs") == {"cash": "12", "other": "500"}  # both left as the person typed them
        assert page.evaluate("window.__pnl") == "5"  # an empty box still gets the app's figure
        kept = [t for t in texts(review.BALANCE_SHEET) if "left the box as it was" in t]
        assert len(kept) == 2, texts(review.BALANCE_SHEET)
    finally:
        ctx.close()


def test_new_application_still_fills_every_box():
    ctx = browser().new_context()
    page = ctx.new_page()
    try:
        page.set_content(wizard("bs", cash="12", other="500"))
        review.reset()
        ba.fill_balance_sheet(page, submission().balance_sheet_items)  # keep_typed=False: the app's figures
        assert page.locator("#cash").input_value() == "10"
        assert page.locator("#other").input_value() == "0"
    finally:
        ctx.close()


def test_income_statement_popup_is_shown_in_plain_words():
    ctx, page, uploads, error = run_flow(wizard("pnl", popup=POPUP_TEXT), submission())
    try:
        assert isinstance(error, UserMessage), f"{type(error).__name__}: {error}"
        assert "income statement" in str(error) and POPUP_TEXT in str(error)
        assert messages.explain(error)[0] == "Cannot continue"
        assert uploads == []
    finally:
        ctx.close()


def test_site_profit_is_compared_with_trusted_profit():
    import checks
    data = submission(reported_net_profit=-8.0)  # a misread printed loss; the lines and statements say (5)
    with patched(checks, trusted_profit=lambda d, path: -5.0):
        ctx, page, uploads, error = run_flow(wizard("pnl", site_profit="(5)"), data)
    try:
        assert error is None, f"{type(error).__name__}: {error}"
        assert not [t for t in texts(review.INCOME) if "profit for the year" in t], texts(review.INCOME)
    finally:
        ctx.close()


def test_trusted_profit_falls_back_to_printed_profit():
    import checks
    data = submission(reported_net_profit=-8.0)

    def broken(d, path):
        raise ValueError("unreadable")

    with patched(checks, trusted_profit=broken):
        assert ba._trusted_profit(data, "report.pdf") == -8.0
    saved = checks.__dict__.pop("trusted_profit", None)  # as before the extraction group adds it
    try:
        assert ba._trusted_profit(data, "report.pdf") == -8.0
    finally:
        if saved is not None:
            checks.trusted_profit = saved


def test_compression_failure_says_how_to_attach_by_hand():
    def cannot_compress(path):
        raise RuntimeError("Could not compress report.pdf below Sijilat's 2 MB limit.")

    with patched(ba, get_ready_upload_pdf=cannot_compress):
        try:
            ba.upload_annual_report_pdf(None, os.path.join("C:\\", "reports", "report.pdf"))
            raise AssertionError("no message")
        except UserMessage as e:
            text = str(e)
    for words in ("already filled in", "2 MB", "smaller copy", "ATTACH DOCUMENT", "'Annual Report'",
                  "SAVE AND CONTINUE", "report.pdf"):
        assert words in text, words
    assert "RuntimeError" not in text and "Traceback" not in text


def test_sijilat_totals_item_only_when_new():
    lopsided = submission(balance_sheet_items=[
        BSLineItem.model_construct(section="Current Assets", sijilat_label="Cash And Cash Equivalents", amount=1000.0),
        BSLineItem.model_construct(section="Equity", sijilat_label="Share Capital", amount=900.0)])
    review.reset()
    ba.note_sijilat_totals(lopsided, 1000.0, 900.0)  # the same difference the app's reading already flagged
    assert texts(review.BALANCE_SHEET) == []
    ba.note_sijilat_totals(lopsided, 1000.0, 950.0)  # a different difference: new information
    assert len(texts(review.BALANCE_SHEET)) == 1
    review.reset()
    ba.note_sijilat_totals(submission(), 10.0, 9.0)  # the app's reading balances, Sijilat's does not
    assert len(texts(review.BALANCE_SHEET)) == 1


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
