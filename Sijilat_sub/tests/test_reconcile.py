"""
Tests for reconcile.py on synthetic PDFs drawn with pymupdf (made-up company, made-up figures).

Runs with pytest (python -B -m pytest -q tests/test_reconcile.py) or as a plain script
(python -B tests/test_reconcile.py) where pytest is not installed.
"""
import atexit
import os
import shutil
import sys
import tempfile

import pymupdf

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import reconcile  # noqa: E402
from sem_map import BSLineItem, PnLLineItem, SijilatSubmission  # noqa: E402

COMPANY = "Example Co W.L.L"
FONT = 9.0
LABEL_X = 50.0
TMP = tempfile.mkdtemp(prefix="reconcile_test_")
atexit.register(shutil.rmtree, TMP, True)


# ---------------------------------------------------------------- drawing helpers

class Sheet:
    """Writes text laid out on an upright landscape sheet onto a page, optionally printed sideways."""

    def __init__(self, page: pymupdf.Page, sideways: bool = False):
        self.page = page
        self.sideways = sideways

    def text(self, x: float, y: float, s: str) -> None:
        if self.sideways:   # portrait page, text running up the page; reads upright when turned
            self.page.insert_text((y, self.page.rect.height - x), s, fontsize=FONT, rotate=90)
        else:
            self.page.insert_text((x, y), s, fontsize=FONT)

    def right(self, x_right: float, y: float, s: str) -> None:
        if s in ("-", ""):
            if s:
                self.text(x_right - 12, y, s)
            return
        self.text(x_right - pymupdf.get_text_length(s, fontsize=FONT), y, s)


def new_page(doc: pymupdf.Document, sideways: bool = False) -> Sheet:
    page = doc.new_page(width=612, height=792) if sideways else doc.new_page(width=792, height=612)
    return Sheet(page, sideways)


def draw_title(sheet: Sheet, title: str) -> None:
    sheet.text(LABEL_X, 40, COMPANY)
    sheet.text(LABEL_X, 52, title)
    sheet.text(LABEL_X, 64, "(Expressed in Bahraini Dinars unless otherwise stated)")


def draw_soce(sheet: Sheet, headers: list[list[str]], rows: list[tuple[str, list[str]]],
              first_right: float = 360, step: float = 85, centred: bool = False, subtitle: str = "") -> None:
    """headers: per column, its header lines (bottom-aligned), right-aligned or centred over the figures.
    rows: (label, cells) with '' for a blank cell. subtitle: a line centred across the columns under the title."""
    draw_title(sheet, "Statement of changes in equity")
    rights = [first_right + step * k for k in range(len(headers))]
    if subtitle:
        mid = (rights[0] + rights[-1]) / 2
        sheet.text(mid - pymupdf.get_text_length(subtitle, fontsize=FONT) / 2, 76, subtitle)
    depth = max(len(h) for h in headers)
    for k, lines in enumerate(headers):
        for j, line in enumerate(lines):
            y = 90 + 11 * (depth - len(lines) + j)
            if centred:   # centre over figures about 28pt wide, right-aligned at rights[k]
                sheet.text(rights[k] - 14 - pymupdf.get_text_length(line, fontsize=FONT) / 2, y, line)
            else:
                sheet.right(rights[k], y, line)
    y = 90 + 11 * depth + 20
    for label, cells in rows:
        sheet.text(LABEL_X, y, label)
        for k, cell in enumerate(cells):
            sheet.right(rights[k], y, cell)
        y += 18
    sheet.text(LABEL_X, y + 20, "The accompanying notes form an integral part of these financial statements.")


def draw_cash_flow(sheet: Sheet, rows: list[tuple[str, list[str]]], years: tuple[str, ...] = ("2025", "2024"),
                   with_note: bool = True) -> None:
    """rows: (label, [note, current, prior]) ; years=() draws no year heading (first period, one column)."""
    draw_title(sheet, "Statement of cash flows")
    note_r, rights = 380, [470, 550]
    if with_note:
        sheet.right(note_r, 95, "Note")
    for k, yr in enumerate(years):
        sheet.right(rights[k], 95, yr)
    y = 120
    for label, cells in rows:
        sheet.text(LABEL_X, y, label)
        if cells:
            if cells[0]:
                sheet.right(note_r, y, cells[0])
            for k, cell in enumerate(cells[1:]):
                sheet.right(rights[k], y, cell)
        y += 14


def draw_toc(doc: pymupdf.Document) -> None:
    page = doc.new_page(width=612, height=792)
    lines = [COMPANY, "Financial statements for the year ended 31 December 2025", "Contents Page",
             "Information about the company 1", "Statement of financial position 7",
             "Statement of changes in equity 9", "Statement of cash flows 10", "Notes 11 - 20"]
    for i, s in enumerate(lines):
        page.insert_text((50, 60 + 14 * i), s, fontsize=FONT)


def draw_scan(doc: pymupdf.Document) -> None:
    """A page with only an image and no text layer, like a scanned statement."""
    page = doc.new_page(width=612, height=792)
    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 60, 80), False)
    pix.clear_with(200)
    page.insert_image(page.rect, pixmap=pix)


def save(doc: pymupdf.Document, name: str) -> str:
    path = os.path.join(TMP, name)
    doc.save(path)
    doc.close()
    return path


# ---------------------------------------------------------------- standard made-up statements

HEADERS = [["Share", "capital"], ["Statutory", "reserve"], ["Retained", "earnings"],
           ["Partners'", "current account"], ["Total"]]


def soce_rows(d: str = "") -> list[tuple[str, list[str]]]:
    """Two-year SOCE; d appends fils ('.250' etc.) to make a 3-decimal statement."""
    f = (lambda s: s + d if s not in ("-", "") else s)
    rows = [
        ("At 1 January 2024", ["50,000", "10,000", "40,000", "5,000", "105,000"]),
        ("Total comprehensive income for the year", ["-", "-", "20,000", "-", "20,000"]),
        ("Transfer to statutory reserve", ["-", "2,000", "(2,000)", "-", "-"]),
        ("Net movement in partners' current account", ["-", "-", "-", "(3,000)", "(3,000)"]),
        ("At 31 December 2024", ["50,000", "12,000", "58,000", "2,000", "122,000"]),
        ("Profit for the year", ["-", "-", "30,000", "-", "30,000"]),
        ("Transfer to statutory reserve", ["-", "3,000", "(3,000)", "-", "-"]),
        ("Net movement in partners' current account", ["-", "-", "-", "4,500", "4,500"]),
        ("At 31 December 2025", ["50,000", "15,000", "85,000", "6,500", "156,500"]),
    ]
    return [(label, [f(c) for c in cells]) for label, cells in rows]


def cf_rows(profit: str = "30,000", cash: str = "12,345", first_label: str = "Profit for the year"):
    return [
        ("Cash flows from operating activities", []),
        (first_label, ["", profit, "20,000"]),
        ("Adjustments for:", []),
        ("Depreciation", ["5", "2,000", "1,800"]),
        ("Net cash from operating activities", ["", "28,000", "19,000"]),
        ("Net change in cash and cash equivalents", ["", "2,469", "1,000"]),
        ("Cash and cash equivalents at beginning of the year", ["", "9,876", "8,876"]),
        ("Cash and cash equivalents at end of the year", ["6", cash, "9,876"]),
    ]


def build_pdf(name: str, soce=None, cf=None, sideways: bool = False, rotate: int = 0, scanned: bool = False,
              headers=HEADERS, **soce_layout) -> str:
    doc = pymupdf.open()
    draw_toc(doc)
    if scanned:
        draw_scan(doc)
        draw_scan(doc)
        return save(doc, name)
    if soce is not None:
        sheet = new_page(doc, sideways)
        draw_soce(sheet, headers, soce, **soce_layout)
        if rotate:
            sheet.page.set_rotation(rotate)
    if cf is not None:
        draw_cash_flow(new_page(doc), cf)
    return save(doc, name)


def submission(profit: float = 30000, capital: float = 50000, sr: float = 15000, re_: float = 85000,
               ca: float = 6500, cash: float = 12345) -> SijilatSubmission:
    equity = [("Share / Issued Capital", capital), ("Statutory Reserve", sr),
              ("Accumelated losses or deficit/Retained Earnings", re_), ("Partners Current Account", ca)]
    items = [BSLineItem(section="Equity", sijilat_label=lbl, amount=amt) for lbl, amt in equity if amt]
    eq_total = sum(a for _, a in equity)
    items += [BSLineItem(section="Current Assets", sijilat_label="Cash And Cash Equivalents", amount=cash),
              BSLineItem(section="Non-Current Assets", sijilat_label="Property, Plant and Equipment",
                         amount=eq_total + 1000 - cash),
              BSLineItem(section="Current Liabilities", sijilat_label="Accout payables and accruals", amount=1000)]
    return SijilatSubmission(
        company_name=COMPANY, cr_number="000000", financial_year="2025", financial_year_end_date="31/12/2025",
        audit_report_date="31/03/2026", currency="Bahrain Dinar", auditor_opinion="Unqualified",
        balance_sheet_items=items,
        income_statement_items=[
            PnLLineItem(section="Income Statement - Income", sijilat_label="Sales / Revenue", amount=profit + 50000),
            PnLLineItem(section="Income Statement - Expenses", sijilat_label="Cost of Sales", amount=50000)],
        reported_total_assets=eq_total + 1000, reported_total_equity_and_liabilities=eq_total + 1000,
        reported_net_profit=profit,
    )


def by_id(findings) -> dict:
    return {f.id: f for f in findings}


# ---------------------------------------------------------------- tests

def test_clean_statements_all_pass():
    path = build_pdf("clean.pdf", soce_rows(), cf_rows())
    stmt = reconcile.read_equity_statement(path)
    assert stmt is not None and stmt.page == 2 and not stmt.first_period
    assert [reconcile.column_role(c) for c in stmt.columns] == [
        "share_capital", "statutory_reserve", "retained_earnings", "current_account", "total"]
    assert stmt.profit == 30000 and stmt.transfer_to_statutory_reserve == 3000
    assert stmt.opening["Total"] == 122000 and stmt.closing["Total"] == 156500
    assert all(reconcile.column_ties(stmt).values())
    cf = reconcile.read_cash_flow(path)
    assert cf is not None and cf.page == 3 and cf.profit == 30000 and cf.closing_cash == 12345

    found = by_id(reconcile.cross_check(submission(), path))
    assert set(found) == set(reconcile.SOCE_IDS + reconcile.CF_IDS)
    assert all(f.status == "pass" for f in found.values()), [f.line() for f in found.values()]
    assert found["soce.net_profit"].source == "PDF page 2, statement of changes in equity"
    assert found["cashflow.closing_cash"].severity == "warn"
    assert found["soce.total_equity"].figures == {"pdf": 156500, "extracted": 156500}


def test_profit_moved_into_current_account_is_caught():
    """Profit read too low and the current account too high by the same amount: totals still agree."""
    path = build_pdf("moved.pdf", soce_rows(), cf_rows())
    data = submission(profit=30000 - 1850, re_=85000 - 1850, ca=6500 + 1850)
    found = by_id(reconcile.cross_check(data, path))
    for fid in ("soce.net_profit", "cashflow.net_profit", "soce.equity.current_account"):
        assert found[fid].status == "fail" and found[fid].blocks, fid
    assert found["soce.equity.current_account"].figures == {"pdf": 6500, "extracted": 8350}
    assert found["soce.total_equity"].status == "pass"
    assert found["soce.equity.share_capital"].status == "pass"


def test_scanned_statements_are_not_run():
    path = build_pdf("scanned.pdf", scanned=True)
    assert reconcile.read_equity_statement(path) is None
    assert reconcile.read_cash_flow(path) is None
    found = by_id(reconcile.cross_check(submission(), path))
    assert set(found) == set(reconcile.SOCE_IDS + reconcile.CF_IDS)
    assert all(f.status == "not_run" for f in found.values())
    assert all("person must check" in f.message for f in found.values())
    assert found["soce.net_profit"].needs_ack and not found["soce.net_profit"].blocks


def test_whole_dinar_difference_of_one_fails():
    path = build_pdf("whole.pdf", soce_rows(), cf_rows())
    stmt = reconcile.read_equity_statement(path)
    assert stmt.decimals == 0
    found = by_id(reconcile.cross_check(submission(sr=15001, cash=12344), path))
    assert found["soce.equity.statutory_reserve"].status == "fail"
    assert found["soce.total_equity"].status == "fail"
    assert found["cashflow.closing_cash"].status == "fail" and not found["cashflow.closing_cash"].blocks
    assert found["cashflow.closing_cash"].needs_ack


def test_three_decimal_statement():
    rows = soce_rows()
    rows = [(label, [c if c in ("-", "") else (c[:-1] + ".250)" if c.endswith(")") else c + ".250") for c in cells])
            for label, cells in rows]
    # keep the statement consistent: '.250' on every cell breaks ties, so check reading and comparison only
    path = build_pdf("fils.pdf", rows, cf_rows(profit="30,000.250", cash="12,345.678"))
    stmt = reconcile.read_equity_statement(path)
    assert stmt.decimals == 3 and abs(stmt.closing["Total"] - 156500.25) < 1e-9 and abs(stmt.profit - 30000.25) < 1e-9
    cf = reconcile.read_cash_flow(path)
    assert cf.decimals == 3 and abs(cf.closing_cash - 12345.678) < 1e-9
    good = submission(profit=30000.25, capital=50000.25, sr=15000.25, re_=85000.25, ca=6500.25, cash=12345.678)
    good.balance_sheet_items.append(BSLineItem(section="Equity", sijilat_label="Others", amount=156500.25 - 156501.0))
    found = by_id(reconcile.cross_check(good, path))
    assert all(f.status == "pass" for f in found.values()), [f.line() for f in found.values()]
    # 0.05 BHD is within sem_map.TOLERANCE but is a real difference on a statement shown in fils
    off = submission(profit=30000.20, capital=50000.25, sr=15000.25, re_=85000.25, ca=6500.25, cash=12345.628)
    found = by_id(reconcile.cross_check(off, path))
    assert found["soce.net_profit"].status == "fail"
    assert found["cashflow.net_profit"].status == "fail"
    assert found["cashflow.closing_cash"].status == "fail"


def test_negative_retained_earnings_in_brackets():
    headers = [["Share", "capital"], ["Accumulated", "losses"], ["Total"]]
    rows = [
        ("At 1 January 2024", ["20,000", "(4,000)", "16,000"]),
        ("Loss for the year", ["-", "(3,500)", "(3,500)"]),
        ("At 31 December 2024", ["20,000", "(7,500)", "12,500"]),
        ("Loss for the year", ["-", "(4,845)", "(4,845)"]),
        ("At 31 December 2025", ["20,000", "(12,345)", "7,655"]),
    ]
    path = build_pdf("losses.pdf", rows, cf_rows(profit="(4,845)", cash="1,000"), headers=headers)
    stmt = reconcile.read_equity_statement(path)
    assert stmt.closing["Accumulated losses"] == -12345 and stmt.profit == -4845
    assert all(reconcile.column_ties(stmt).values())
    data = submission(profit=-4845, capital=20000, sr=0, re_=-12345, ca=0, cash=1000)
    found = by_id(reconcile.cross_check(data, path))
    assert all(f.status == "pass" for f in found.values()), [f.line() for f in found.values()]
    assert "soce.equity.statutory_reserve" not in found and "soce.equity.current_account" not in found
    wrong_sign = submission(profit=-4845, capital=20000, sr=0, re_=12345, ca=0, cash=1000)
    assert by_id(reconcile.cross_check(wrong_sign, path))["soce.equity.retained_earnings"].status == "fail"


def test_role_on_one_side_only_fails():
    headers = [["Share", "capital"], ["Accumulated", "losses"], ["Total"]]
    rows = [("At 31 December 2024", ["20,000", "(7,500)", "12,500"]),
            ("Loss for the year", ["-", "(4,845)", "(4,845)"]),
            ("At 31 December 2025", ["20,000", "(12,345)", "7,655"])]
    path = build_pdf("one_side.pdf", rows, cf_rows(profit="(4,845)"), headers=headers)
    data = submission(profit=-4845, capital=20000, sr=500, re_=-12845, ca=0)
    found = by_id(reconcile.cross_check(data, path))
    assert found["soce.equity.statutory_reserve"].status == "fail"


def test_first_period_single_block():
    headers = [["Share", "capital"], ["Net", "losses"], ["Shareholder's", "current account"], ["Total"]]
    rows = [
        ("At 5 March 2025", ["-", "-", "-", "-"]),
        ("Share capital introduced", ["4,000", "-", "-", "4,000"]),
        ("Total comprehensive loss for the period", ["-", "(2,340)", "-", "(2,340)"]),
        ("Net movement in shareholder's current account", ["-", "-", "(75)", "(75)"]),
        ("At 31 December 2025", ["4,000", "(2,340)", "(75)", "1,585"]),
    ]
    path = build_pdf("first.pdf", rows, headers=headers)
    stmt = reconcile.read_equity_statement(path)
    assert stmt.first_period and stmt.profit == -2340 and stmt.closing["Total"] == 1585
    assert stmt.transfer_to_statutory_reserve is None
    assert all(reconcile.column_ties(stmt).values())
    no_opening = build_pdf("first_no_open.pdf", rows[1:], headers=headers)
    stmt2 = reconcile.read_equity_statement(no_opening)
    assert stmt2.first_period and stmt2.opening == {c: 0.0 for c in stmt2.columns}
    assert all(reconcile.column_ties(stmt2).values())
    assert reconcile.read_cash_flow(path) is None
    found = by_id(reconcile.cross_check(submission(profit=-2340, capital=4000, sr=0, re_=-2340, ca=-75), path))
    assert found["soce.net_profit"].status == "pass" and found["cashflow.net_profit"].status == "not_run"


def test_first_period_cash_flow_single_column():
    doc = pymupdf.open()
    sheet = new_page(doc)
    draw_cash_flow(sheet, [("Cash flows from operating activities", []),
                           ("Loss for the period", ["", "(2,340)"]),
                           ("Net cash outflows from operating activities", ["", "(2,340)"]),
                           ("Cash and cash equivalents at end of the period", ["9", "-"])], years=())
    cf = reconcile.read_cash_flow(save(doc, "cf_first.pdf"))
    assert cf is not None and cf.profit == -2340 and cf.closing_cash == 0.0


def test_rotated_pages():
    for name, kwargs in (("rot90.pdf", {"rotate": 90}), ("rot270.pdf", {"rotate": 270}),
                         ("sideways.pdf", {"sideways": True}), ("sideways270.pdf", {"sideways": True, "rotate": 270})):
        path = build_pdf(name, soce_rows(), cf_rows(), **kwargs)
        stmt = reconcile.read_equity_statement(path)
        assert stmt is not None, name
        assert stmt.profit == 30000 and stmt.closing["Total"] == 156500, name
        assert all(reconcile.column_ties(stmt).values()), name


def test_oci_explains_soce_difference():
    headers = [["Share", "capital"], ["Fair value", "reserve"], ["Retained", "earnings"], ["Total"]]
    rows = [("At 31 December 2024", ["10,000", "1,000", "5,000", "16,000"]),
            ("Total comprehensive income for the year", ["-", "500", "3,000", "3,500"]),
            ("At 31 December 2025", ["10,000", "1,500", "8,000", "19,500"])]
    path = build_pdf("oci.pdf", rows, cf_rows(profit="3,000"), headers=headers)
    data = submission(profit=3000, capital=10000, sr=0, re_=8000, ca=0)
    data.balance_sheet_items.append(BSLineItem(section="Equity", sijilat_label="Fair Value And Other Reserves",
                                               amount=1500))
    found = by_id(reconcile.cross_check(data, path))
    assert found["soce.net_profit"].status == "pass" and "other comprehensive income" in found["soce.net_profit"].message
    assert found["soce.total_equity"].status == "pass"
    # without the cash flow agreeing, the same gap is a failure
    data.reported_net_profit = 2000
    assert by_id(reconcile.cross_check(data, path))["soce.net_profit"].status == "fail"


def test_unplaced_values_are_not_guessed():
    rows = soce_rows()
    rows[-1] = ("At 31 December 2025", ["50,000", "15,000", "85,000", "6,500", ""])   # total cell blank
    path = build_pdf("blank_total.pdf", rows, cf_rows())
    stmt = reconcile.read_equity_statement(path)
    assert "Total" not in stmt.closing
    found = by_id(reconcile.cross_check(submission(), path))
    assert found["soce.total_equity"].status == "not_run"
    assert found["soce.equity.share_capital"].status == "pass"

    headers = HEADERS[:4] + [[""], ["Total"]]   # a figures column with no header between two named ones
    extra = [(label, cells[:4] + ["-"] + cells[4:]) for label, cells in soce_rows()]
    extra[5] = ("Profit for the year", ["-", "-", "30,000", "-", "999", "30,000"])
    path2 = build_pdf("unnamed_col.pdf", extra, cf_rows(), headers=headers)
    stmt2 = reconcile.read_equity_statement(path2)
    assert stmt2 is not None and len(stmt2.columns) == 5
    assert all(v is None for v in reconcile.column_ties(stmt2).values())


def test_profit_before_tax_is_not_compared():
    path = build_pdf("pbt.pdf", soce_rows(), cf_rows(first_label="Profit before tax"))
    cf = reconcile.read_cash_flow(path)
    assert cf.profit is None and cf.closing_cash == 12345
    assert by_id(reconcile.cross_check(submission(), path))["cashflow.net_profit"].status == "not_run"


PRIOR_YEAR_READ = dict(profit=20000, capital=50000, sr=12000, re_=58000, ca=2000, cash=9876)


def test_wrapped_closing_label_reads_current_year():
    """'Balance at' on one line and the date with the figures on the next: the prior-year block must not be
    taken as the current year, or an extraction that copied the comparative column passes."""
    rows = soce_rows()
    rows[-1:] = [("Balance at", []), ("31 December 2025", rows[-1][1])]
    rows.append(("The accompanying notes 1 to 20 form an integral part of these financial statements.", []))
    rows.append(("", ["", "", "9"]))   # page number under a figures column
    path = build_pdf("wrapped.pdf", rows, cf_rows())
    stmt = reconcile.read_equity_statement(path)
    assert stmt is not None and stmt.closing["Total"] == 156500 and stmt.profit == 30000 and not stmt.first_period
    found = by_id(reconcile.cross_check(submission(**PRIOR_YEAR_READ), path))
    for fid in ("soce.net_profit", "soce.equity.statutory_reserve", "soce.equity.retained_earnings",
                "soce.equity.current_account", "soce.total_equity"):
        assert found[fid].status == "fail", fid
    assert all(f.status == "pass" for f in reconcile.cross_check(submission(), path))


def test_unrecognised_closing_row_is_not_read():
    """A closing row the parser cannot recognise leaves figures below the last balance row it found."""
    rows = soce_rows()
    rows[-1] = ("Balance carried forward", rows[-1][1])
    path = build_pdf("cf_label.pdf", rows, cf_rows())
    assert reconcile.read_equity_statement(path) is None
    found = by_id(reconcile.cross_check(submission(**PRIOR_YEAR_READ), path))
    assert all(found[fid].status == "not_run" for fid in reconcile.SOCE_IDS)


def test_cash_flow_opening_dated_at_prior_year_end():
    """'Cash ... at 31 December 2024' is the opening balance even though it matches the closing pattern."""
    for name, prior, current in (("cf_dec.pdf", "31 December 2024", "31 December 2025"),
                                 ("cf_mar.pdf", "31 March 2024", "31 March 2025")):
        rows = cf_rows()
        rows[6] = (f"Cash and cash equivalents at {prior}", ["", "9,876", "8,876"])
        rows[7] = (f"Cash and cash equivalents at {current}", ["6", "12,345", "9,876"])
        path = build_pdf(name, soce_rows(), rows)
        assert reconcile.read_cash_flow(path).closing_cash == 12345, name
        found = by_id(reconcile.cross_check(submission(cash=9876), path))
        assert found["cashflow.closing_cash"].status == "fail", name
    rows = cf_rows()
    rows[6] = ("Cash and cash equivalents at the end of the year", ["", "9,876", "8,876"])
    assert reconcile.read_cash_flow(build_pdf("cf_two.pdf", soce_rows(), rows)).closing_cash is None


def test_cash_flow_profit_is_only_the_first_row():
    """A later 'Loss on disposal' row must never be read as the year's profit."""
    rows = [("Cash flows from operating activities", []),
            ("Net income for the year", ["", "30,000", "20,000"]),
            ("Depreciation", ["5", "2,000", "1,800"]),
            ("Loss on disposal of equipment", ["", "150", "-"]),
            ("Net cash from operating activities", ["", "28,000", "19,000"]),
            ("Cash and cash equivalents at end of the year", ["6", "12,345", "9,876"])]
    assert reconcile.read_cash_flow(build_pdf("cf_ni.pdf", soce_rows(), rows)).profit == 30000
    rows[1] = ("Interest received", ["", "30,000", "20,000"])
    cf = reconcile.read_cash_flow(build_pdf("cf_noprofit.pdf", soce_rows(), rows))
    assert cf.profit is None and cf.closing_cash == 12345


def test_centred_one_line_headers():
    """Centred headers wider than the figures: each phrase belongs to the column under its centre."""
    headers = [["Share capital"], ["Statutory reserve"], ["Retained earnings"], ["Partners' current account"],
               ["Total"]]
    path = build_pdf("centred.pdf", soce_rows(), cf_rows(), headers=headers, first_right=330, step=110,
                     centred=True, subtitle="For the year ended 31 December 2025")
    stmt = reconcile.read_equity_statement(path)
    assert stmt.columns == ["Share capital", "Statutory reserve", "Retained earnings", "Partners' current account",
                            "Total"]
    assert all(f.status == "pass" for f in reconcile.cross_check(submission(), path))


def test_unreadable_header_is_not_run_not_fail():
    """Headers so close that their words touch cannot be split; the line is then not_run, not a false block
    saying the SOCE has no such column."""
    headers = [["Share capital"], ["Statutory reserve"], ["Retained earnings"], ["Partners' current account"],
               ["Total"]]
    path = build_pdf("touching.pdf", soce_rows(), cf_rows(), headers=headers, first_right=360, step=85,
                     centred=True)
    found = by_id(reconcile.cross_check(submission(), path))
    assert found["soce.equity.current_account"].status == "not_run"
    assert "no such column" not in found["soce.equity.current_account"].message
    assert found["soce.total_equity"].status == "pass" and not any(f.blocks for f in found.values())
    # a known other reserve column does not excuse a balance sheet line that is missing from the SOCE
    headers = [["Share", "capital"], ["Fair value", "reserve"], ["Retained", "earnings"], ["Total"]]
    rows = [("At 31 December 2024", ["10,000", "1,000", "5,000", "16,000"]),
            ("Profit for the year", ["-", "-", "3,000", "3,000"]),
            ("At 31 December 2025", ["10,000", "1,000", "8,000", "19,000"])]
    path = build_pdf("fv_one_side.pdf", rows, cf_rows(profit="3,000"), headers=headers)
    data = submission(profit=3000, capital=10000, sr=1000, re_=8000, ca=0)
    assert by_id(reconcile.cross_check(data, path))["soce.equity.statutory_reserve"].status == "fail"


def test_one_year_soce_is_not_a_first_period():
    rows = [("At 1 January 2025", ["50,000", "12,000", "58,000", "2,000", "122,000"])] + soce_rows()[5:]
    stmt = reconcile.read_equity_statement(build_pdf("one_year.pdf", rows, cf_rows()))
    assert not stmt.first_period and stmt.opening["Total"] == 122000
    rows[0] = ("At date of incorporation", ["-", "-", "-", "-", "-"])
    assert reconcile.read_equity_statement(build_pdf("incorp.pdf", rows, cf_rows())).first_period


def test_net_profit_row_with_tci_subtotal_ties():
    """'Net profit' then 'Total comprehensive income': the subtotal must not be counted twice."""
    rows = soce_rows()
    rows[5:6] = [("Net profit", ["-", "-", "30,000", "-", "30,000"]),
                 ("Other comprehensive income", ["-", "-", "-", "-", "-"]),
                 ("Total comprehensive income", ["-", "-", "30,000", "-", "30,000"])]
    path = build_pdf("np_tci.pdf", rows, cf_rows())
    assert all(reconcile.column_ties(reconcile.read_equity_statement(path)).values())
    found = by_id(reconcile.cross_check(submission(profit=29000, re_=84000, ca=7500), path))
    assert found["soce.net_profit"].status == "fail" and "do not add up" not in found["soce.net_profit"].message


def test_unappropriated_profits_label():
    data = submission()
    for item in data.balance_sheet_items:
        if item.sijilat_label.startswith("Accumelated"):
            item.sijilat_label = "Unappropriated profits"
    found = by_id(reconcile.cross_check(data, build_pdf("unapp.pdf", soce_rows(), cf_rows())))
    assert found["soce.equity.retained_earnings"].status == "pass"


def test_column_roles():
    cases = {
        "Share capital": "share_capital", "Statutory reserve": "statutory_reserve",
        "Retained earnings / accumulated losses": "retained_earnings", "Accumulated losses": "retained_earnings",
        "Net losses": "retained_earnings", "Shareholder's current account": "current_account",
        "Partners' current account": "current_account", "Partners’ current account": "current_account",
        "Total": "total", "Total equity": "total", "Share application pending allotment": "other",
        "Share premium": "other", "Fair value reserve": "other", "Share capital Statutory reserve": "other",
        "Unappropriated profits": "retained_earnings",
    }
    for name, role in cases.items():
        assert reconcile.column_role(name) == role, name


def test_amount_parsing():
    assert reconcile.parse_amount("1,234") == (1234.0, 0)
    assert reconcile.parse_amount("(1,234)") == (-1234.0, 0)
    assert reconcile.parse_amount("1,234.567") == (1234.567, 3)
    assert reconcile.parse_amount("(1,234.5") is None
    assert reconcile.parse_amount("12,34") is None


if __name__ == "__main__":
    failed = 0
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as e:   # report every failure, not only the first
            failed += 1
            print(f"FAIL {name}: {type(e).__name__}: {e}")
    print(f"{len(tests) - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
