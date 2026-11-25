"""
Tests for bank_pos_audit.py

    pip install pytest openpyxl
    python -m pytest tests -v

Synthetic workbooks cover each matching rule and the bugs found in the
November run.  If real settlement files are placed in tests/data/
(Oct_input.xlsx, Nov_input.xlsx) the end-to-end checks run on them too, and
if LibreOffice is installed the written formulas are recalculated and
compared with the program's own totals.
"""
import os
import shutil
import subprocess
import sys

import pytest
from openpyxl import Workbook, load_workbook

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import bank_pos_audit as A  # noqa: E402

DATA = os.path.join(HERE, "data")
SOFFICE = shutil.which("soffice") or shutil.which("libreoffice")

# ─── helpers ────────────────────────────────────────────────────────────────

BANK_HDR = ["MERCHANT_CODE", "TXN_DATE_TIME", "CARD_TYPE", "CARD_NO", "CARD #",
            "TXN_AMOUNT", "COMM_AMOUNT", "VAT_AMOUNT", "NET_AMOUNT"]
POS_HDR = ["Patient", "Bill No.", "Transaction No.", "Amount", "Service Charge_x000D_\n Type",
           "Service _x000D_\n Charge %", "Service _x000D_\n Charge", "VAT %", "VAT", "Charge Total",
           "Received _x000D_\n Amount"]


def bank(last4, amount, rate=1.2, card_type="BENEFIT"):
    comm = round(amount * rate / 100, 3)
    vat = round(comm * 0.1, 3)
    return {"card": f"451396XXXXXX{last4}", "amount": amount, "comm": comm,
            "net": round(amount - comm - vat, 3), "type": card_type}


def pos(txn, amount, rate=1.2, bill="B1", patient="PATIENT", vat_pct=10, received=None):
    sc = round(amount * rate / 100, 3)
    vat = round(sc * vat_pct / 100, 4)
    rec = round(amount - sc - vat, 3) if received is None else received
    return {"txn": txn, "amount": amount, "rate": rate, "bill": bill, "patient": patient,
            "sc": sc, "vat_pct": vat_pct, "vat": vat, "rec": rec}


def make_book(days, path, gap=1, extra=None):
    """days: {'1-11': ([bank...], [pos...]), ...}.  gap = empty columns between blocks."""
    wb = Workbook()
    wb.remove(wb.active)
    for name, (brows, prows) in days.items():
        ws = wb.create_sheet(name)
        if not brows and not prows:
            continue
        for i, h in enumerate(BANK_HDR, 1):
            ws.cell(row=1, column=i, value=h)
        p0 = len(BANK_HDR) + gap + 1
        if prows:
            for i, h in enumerate(POS_HDR):
                ws.cell(row=1, column=p0 + i, value=h)
        for r, b in enumerate(brows, 2):
            vals = ["183658199", "11/1/2026 10:00:00 AM", b["type"], b["card"], f"=RIGHT(D{r},4)",
                    b["amount"], b["comm"], round(b["comm"] * 0.1, 3), b["net"]]
            for i, v in enumerate(vals, 1):
                ws.cell(row=r, column=i, value=v)
        for r, p in enumerate(prows, 2):
            vals = [p["patient"], p["bill"], p["txn"], p["amount"],
                    "DEBIT CARD" if p["rate"] == 1.2 else "CREDIT CARD", p["rate"], p["sc"],
                    p["vat_pct"], p["vat"], round(p["sc"] + p["vat"], 3), p["rec"]]
            for i, v in enumerate(vals):
                ws.cell(row=r, column=p0 + i, value=v)
        if extra:
            extra(ws)
    wb.save(path)
    return path


def run(path):
    out = path.replace(".xlsx", "_out.xlsx")
    return A.run_audit(path, output_path=out, return_result=True)


@pytest.fixture
def tmp(tmp_path):
    return str(tmp_path)


def discs(res, day=None, main=None):
    out = [d for d in res.discrepancies if day is None or d.sheet == day]
    return [d for d in out if main is None or d.main == main]


# ─── unit tests ─────────────────────────────────────────────────────────────

def test_clean_header_handles_excel_escaped_line_breaks():
    assert A.clean_header("Received _x000D_\n Amount") == "Received Amount"
    assert A.clean_header("Received \n Amount") == "Received Amount"
    assert A.clean_header("CARD  #") == "CARD #"
    assert A.header_key("Service _x000D_\n Charge %") == A.header_key("Service Charge %")


def test_keys():
    assert A.bank_key("446614XXXXXX3319") == "3319"
    assert A.bank_key("432586XXXXXX0009") == "9"
    assert A.bank_key("=RIGHT(G2,4)") == ""
    assert A.pos_keys(1470.0) == {"1470"}
    assert A.pos_keys("0825") == {"825"}
    assert A.pos_keys("*047") == {"47"}
    assert A.pos_keys("2829-7052") == {"2829", "7052"}
    assert A.pos_keys("071 /320") == {"71", "320"}
    assert A.pos_keys("=RIGHT(H2,4)") == set()


def test_key_similarity():
    assert A.key_similarity("7676", {"767", "123"}) == 2      # partial number
    assert A.key_similarity("2041", {"2014"}) == 2            # transposed
    assert A.key_similarity("9793", {"993"}) == 2             # digit dropped
    assert A.key_similarity("8432", {"8182"}) == 1            # two digits off
    assert A.key_similarity("5424", {"25"}) == 0


def test_to_number_and_sum_formula():
    assert A.to_number("=10+54") == 64
    assert A.to_number("=RIGHT(H2,4)") is None
    assert A.to_number("1,234.5") == 1234.5
    assert A.sum_formula("U", [2, 3, 4, 7, 9, 10]) == "=SUM(U2:U4,U7,U9:U10)"


def test_tab_dates_year_rollover():
    d = A.tab_dates(["31-12", "1-1", "30-12"])
    assert sorted(d, key=d.get) == ["30-12", "31-12", "1-1"]


# ─── scenario tests ─────────────────────────────────────────────────────────

def test_all_matched(tmp):
    p = make_book({"1-11": ([bank("1111", 25), bank("2222", 5)],
                            [pos(1111, 25), pos("2222", 5)])}, f"{tmp}/a.xlsx")
    res = run(p)
    assert discs(res) == []


def test_amount_mismatch_is_one_discrepancy_not_two(tmp):
    """Regression: bank and POS halves of one mismatch were counted as 2 flags."""
    p = make_book({"1-11": ([bank("4732", 10.026), bank("1111", 25)],
                            [pos(4732, 19.287, bill="22459"), pos(1111, 25)])}, f"{tmp}/a.xlsx")
    res = run(p)
    d = discs(res, "1-11")
    assert len(d) == 1
    assert d[0].category == A.CAT_AMOUNT
    assert abs(d[0].gross_diff - 9.261) < 1e-6          # POS - Bank, same sign as the day diff
    assert "50%" in d[0].reason                         # ~half paid -> discount hint
    assert "22459" in d[0].reason


def test_received_amount_with_x000d_header_used_for_net(tmp):
    """Regression for the November 13.08 vs 8.94 error: Received Amount header
    contains _x000D_, so it was never found and POS net was taken as POS gross."""
    p = make_book({"1-11": ([bank("1111", 25), bank("2222", 10)],
                            [pos(1111, 25), pos(2222, 10)])}, f"{tmp}/a.xlsx")
    res = run(p)
    day = res.days["1-11"]
    assert "RECEIVED" in day.cols
    assert abs(day.pos_net - day.bank_net) < 0.002     # nets agree, not ~0.47 apart
    assert abs(day.pos_net - day.pos_gross) > 0.3


def test_service_charge_type_column_not_overwritten(tmp):
    """Regression: POS status was written into 'Service Charge Type'."""
    p = make_book({"1-11": ([bank("1111", 25)], [pos(1111, 30)])}, f"{tmp}/a.xlsx")
    res = run(p)
    wb = load_workbook(res.output_path)
    ws = wb["1-11"]
    hdrs = [A.clean_header(c.value) for c in ws[1]]
    assert "Service Charge Type" in hdrs
    col = hdrs.index("Service Charge Type") + 1
    assert ws.cell(row=2, column=col).value == "DEBIT CARD"
    assert A.BANK_STATUS_HDR in hdrs and A.POS_STATUS_HDR in hdrs


def test_duplicate_card_no_header_uses_masked_column(tmp):
    """Regression for 1-10: a second CARD_NO column holding =RIGHT() formulas
    was picked and every row on the day was flagged."""
    def add_formula_col(ws):
        ws.insert_cols(5)
        ws.cell(row=1, column=5, value="CARD_NO")
        for r in range(2, ws.max_row + 1):
            if ws.cell(row=r, column=4).value:
                ws.cell(row=r, column=5, value=f"=RIGHT(D{r},4)")
    p = make_book({"1-10": ([bank("1111", 25), bank("2222", 5)],
                            [pos(1111, 25), pos(2222, 5)])}, f"{tmp}/a.xlsx", extra=add_formula_col)
    res = run(p)
    assert discs(res) == []
    assert any("CARD_NO" in w for w in res.warnings)


def test_missing_both_sides(tmp):
    p = make_book({"1-11": ([bank("1111", 25), bank("2247", 5)],
                            [pos(1111, 25), pos(3891, 11.335, bill="22563")])}, f"{tmp}/a.xlsx")
    res = run(p)
    cats = sorted(d.category for d in discs(res))
    assert cats == [A.CAT_MISSING_BANK, A.CAT_MISSING_POS]


def test_wrong_transaction_number(tmp):
    p = make_book({"1-11": ([bank("7676", 55), bank("1111", 5)],
                            [pos("767-123", 55), pos(1111, 5)])}, f"{tmp}/a.xlsx")
    res = run(p)
    d = discs(res)
    assert len(d) == 1 and d[0].category == A.CAT_WRONG_TXN and not d[0].main
    assert "7676" in d[0].reason


def test_split_payments(tmp):
    p = make_book({"1-11": ([bank("8524", 23), bank("2829", 8.097), bank("7052", 0.043)],
                            [pos(8524, 13), pos(8524, 10), pos("2829-7052", 8.14)])}, f"{tmp}/a.xlsx")
    res = run(p)
    assert discs(res, main=True) == []


def test_many_to_many_group(tmp):
    """Bills '6792' 3.070 and '6792-7052' 0.879 paid by swipes 3.415 + 0.534."""
    p = make_book({"15-11": ([bank("6792", 3.415), bank("7052", 0.534)],
                             [pos(6792, 3.07), pos("6792-7052", 0.879)])}, f"{tmp}/a.xlsx")
    res = run(p)
    assert discs(res, main=True) == []


def test_one_swipe_two_bills_one_mistyped(tmp):
    p = make_book({"15-11": ([bank("8432", 54, 1.8), bank("8182", 25)],
                             [pos(8432, 29, 1.8, patient="KIRA"), pos(8182, 25, patient="JENAN"),
                              pos(8182, 25, patient="KIRA", bill="ANMC/807")])}, f"{tmp}/a.xlsx")
    res = run(p)
    d = discs(res)
    assert len(d) == 1 and d[0].category == A.CAT_WRONG_TXN
    assert "ANMC/807" in d[0].reason and "8432" in d[0].reason


def test_timing_difference_across_days(tmp):
    p = make_book({"12-10": ([bank("1111", 25), bank("8973", 7.467)], [pos(1111, 25)]),
                   "13-10": ([bank("2222", 5)], [pos(2222, 5), pos(8973, 7.467, bill="22247")])},
                  f"{tmp}/a.xlsx")
    res = run(p)
    assert [d.category for d in discs(res, "12-10")] == [A.CAT_TIMING]
    assert [d.category for d in discs(res, "13-10")] == [A.CAT_TIMING]
    assert "13-10" in discs(res, "12-10")[0].reason


def test_cross_day_group(tmp):
    """Card 9736: bank 7 (8-11) + 28.8 (9-11) = POS 16 (9-11) + 19.8 (10-11)."""
    p = make_book({"8-11": ([bank("1111", 5), bank("9736", 7)], [pos(1111, 5)]),
                   "9-11": ([bank("9736", 28.8)], [pos(9736, 16)]),
                   "10-11": ([bank("2222", 5)], [pos(2222, 5), pos(9736, 19.8, bill="22535")])},
                  f"{tmp}/a.xlsx")
    res = run(p)
    for day in ("8-11", "9-11", "10-11"):
        d = discs(res, day)
        assert len(d) == 1 and d[0].category == A.CAT_TIMING
        assert "35.800" in d[0].reason


def test_duplicate_bill(tmp):
    p = make_book({"19-10": ([bank("7409", 25)],
                             [pos(7409, 25, bill="22300", patient="REHANA"),
                              pos(7409, 25, bill="22305", patient="REHANA")])}, f"{tmp}/a.xlsx")
    res = run(p)
    d = discs(res)
    assert [x.category for x in d] == [A.CAT_DUPLICATE]


def test_family_bills_same_txn_are_not_duplicates(tmp):
    """Two different patients' bills typed with the same partial number '368-803'
    paid by one swipe on card 3681 are not duplicates."""
    p = make_book({"4-10": ([bank("3681", 10)],
                            [pos("368-803", 5, bill="ANMC/403", patient="SAJEEDA"),
                             pos("368-803", 5, bill="ANMC/404", patient="HAWRAA")])}, f"{tmp}/a.xlsx")
    res = run(p)
    d = discs(res)
    assert len(d) == 1 and d[0].category == A.CAT_WRONG_TXN


def test_commission_rules(tmp):
    p = make_book({"5-11": ([bank("5705", 18, 1.5), bank("7057", 10, 1.2), bank("1", 5), bank("2", 5),
                             bank("3", 5, 1.8)],
                            [pos(5705, 18, 1.2), pos(7057, 10, 1.8), pos(1, 5), pos(2, 5),
                             pos(3, 5, 1.8)])}, f"{tmp}/a.xlsx")
    res = run(p)
    d = {x.ref(): x for x in discs(res)}
    assert d["Card 5705"].main and "1.50%" in d["Card 5705"].reason       # non-standard rate
    assert not d["Card 7057"].main and "Card type mismatch" in d["Card 7057"].reason


def test_zero_rated_pos_bill(tmp):
    p = make_book({"3-11": ([bank("5526", 25, 1.8)], [pos(5526, 25, 0, vat_pct=0, received=24.7)])},
                  f"{tmp}/a.xlsx")
    res = run(p)
    d = discs(res)
    assert len(d) == 1 and d[0].main and "zero-rated" in d[0].reason


def test_bill_included_in_other_bill_formula(tmp):
    def formula(ws):
        if ws.title == "20-10":
            ws.cell(row=2, column=len(BANK_HDR) + 2 + 3, value="=10+54")
    p = make_book({"20-10": ([bank("1381", 64)], [pos(1381, 64, bill="ANMC/562", received=9.868)]),
                   "21-10": ([bank("1111", 5)], [pos(1111, 5), pos(1381, 54, bill="22330")])},
                  f"{tmp}/a.xlsx", extra=formula)
    res = run(p)
    d21 = discs(res, "21-10")
    assert len(d21) == 1 and "already included" in d21[0].reason and "=10+54" in d21[0].reason
    d20 = discs(res, "20-10")
    assert len(d20) == 1 and "Received Amount" in d20[0].reason


def test_bank_only_and_empty_sheets(tmp):
    p = make_book({"21-11": ([bank("1111", 25), bank("2222", 5)], []), "23-11": ([], [])},
                  f"{tmp}/a.xlsx")
    res = run(p)
    assert [d.category for d in discs(res, "21-11")] == [A.CAT_NO_POS]
    assert discs(res, "23-11") == [] and res.days["23-11"].empty
    wb = load_workbook(res.output_path)
    assert wb["23-11"].max_row == 1 and wb["23-11"]["A1"].value is None   # nothing written


def test_existing_content_preserved_and_totals_below(tmp):
    def staff(ws):
        ws["U2"] = "staff note"
        ws["A9"] = "Total TXN Amount:"
        ws["F9"] = "=SUM(F2:F3)"
        ws["I10"] = "=I9-F9"
    p = make_book({"1-11": ([bank("1111", 25), bank("2222", 5)],
                            [pos(1111, 25), pos(2222, 6)])}, f"{tmp}/a.xlsx", extra=staff)
    before = {(c.coordinate): c.value for row in load_workbook(p)["1-11"].iter_rows() for c in row
              if c.value is not None}
    res = run(p)
    ws = load_workbook(res.output_path)["1-11"]
    for coord, v in before.items():
        assert ws[coord].value == v, coord
    labels = [c for row in ws.iter_rows() for c in row if c.value in A.TOTAL_LABELS]
    assert labels and min(c.row for c in labels) > 10
    status_cols = [c.column for c in ws[1] if c.value in (A.BANK_STATUS_HDR, A.POS_STATUS_HDR)]
    assert min(status_cols) > 21    # right of the staff note in column U


def test_rerun_on_audited_output_is_stable(tmp):
    p = make_book({"1-11": ([bank("4732", 10.026), bank("2222", 5)],
                            [pos(4732, 19.287), pos(2222, 5)])}, f"{tmp}/a.xlsx")
    r1 = run(p)
    r2 = A.run_audit(r1.output_path, output_path=f"{tmp}/again.xlsx", return_result=True)
    assert [(d.category, round(d.gross_diff, 3)) for d in r1.discrepancies] == \
           [(d.category, round(d.gross_diff, 3)) for d in r2.discrepancies]
    ws = load_workbook(f"{tmp}/again.xlsx")["1-11"]
    hdrs = [c.value for c in ws[1]]
    assert hdrs.count(A.BANK_STATUS_HDR) == 1 and hdrs.count(A.POS_STATUS_HDR) == 1
    labels = [c.value for row in ws.iter_rows() for c in row if c.value in A.TOTAL_LABELS]
    assert len(labels) == len(set(labels))


def test_source_file_never_overwritten(tmp):
    p = make_book({"1-11": ([bank("1111", 25)], [pos(1111, 25)])}, f"{tmp}/a.xlsx")
    out1 = A.run_audit(p)
    out2 = A.run_audit(p)
    assert out1.endswith("a_Audited.xlsx") and out2.endswith("a_Audited_1.xlsx")


def test_staff_report_remarks_attached(tmp):
    p = make_book({"1-11": ([bank("4732", 10.026), bank("2247", 5)], [pos(4732, 19.287, bill="22459")])},
                  f"{tmp}/a.xlsx")
    wb = load_workbook(p)
    rs = wb.create_sheet("Report")
    rs.append(["Date", "Source Name", "TXN #", "Remark"])
    import datetime as dt
    rs.append([dt.datetime(2026, 11, 1), "Bill No.", 22459, "Discount 50% of copayment"])
    rs.append([dt.datetime(2026, 11, 1), "CARD #", "2247", "Not in sales"])
    wb.save(p)
    res = run(p)
    remarks = {d.category: d.staff_remark for d in res.discrepancies}
    assert remarks[A.CAT_AMOUNT] == "Discount 50% of copayment"
    assert remarks[A.CAT_MISSING_POS] == "Not in sales"


# ─── report integrity (synthetic + real files) ──────────────────────────────

def _check_reconciles(res):
    """Every day's gross difference must be fully explained by its report rows."""
    for name in res.order:
        day = res.days[name]
        explained = sum(d.gross_diff for d in day.discrepancies if d.count_in_diff)
        assert abs(explained - (day.pos_gross - day.bank_gross)) < 0.002, name
        explained_net = sum(d.net_diff for d in day.discrepancies)
        # matched pairs may differ by up to the tolerance in net
        assert abs(explained_net - (day.pos_net - day.bank_net)) < 0.006 * max(1, len(day.bank)), name


def _recalc(path, outdir):
    outdir = os.path.join(outdir, "recalc")
    os.makedirs(outdir, exist_ok=True)
    subprocess.run([SOFFICE, "--headless", "--convert-to", "xlsx", "--outdir", outdir, path],
                   check=True, capture_output=True, timeout=180)
    return load_workbook(os.path.join(outdir, os.path.basename(path)), data_only=True)


def _check_formulas(res, tmp):
    wb = _recalc(res.output_path, tmp)
    ss = wb[A.SUMMARY_SHEET]
    rows = {r[0]: r for r in ss.iter_rows(min_row=2, values_only=True) if r[0] in res.days}
    for name in res.order:
        day = res.days[name]
        if day.empty:
            continue
        r = rows[name]
        for got, want in ((r[1], day.bank_gross), (r[2], day.pos_gross), (r[4], day.bank_net),
                          (r[5], day.pos_net), (r[3], day.pos_gross - day.bank_gross),
                          (r[6], day.pos_net - day.bank_net)):
            assert abs((got or 0) - want) < 0.0005, (name, got, want)
        assert r[7] == sum(1 for d in day.discrepancies if d.main)


def test_synthetic_month_reconciles(tmp):
    p = make_book({"8-11": ([bank("1111", 5), bank("9736", 7), bank("2247", 5)], [pos(1111, 5)]),
                   "9-11": ([bank("9736", 28.8), bank("4732", 10.026)], [pos(9736, 16), pos(4732, 19.287)]),
                   "10-11": ([bank("2222", 5)], [pos(2222, 5), pos(9736, 19.8), pos(3891, 11.335)])},
                  f"{tmp}/a.xlsx")
    res = run(p)
    _check_reconciles(res)
    if SOFFICE:
        _check_formulas(res, tmp)


REAL = [f for f in ("Oct_input.xlsx", "Nov_input.xlsx") if os.path.exists(os.path.join(DATA, f))]


@pytest.mark.parametrize("fname", REAL)
def test_real_month(fname, tmp):
    src = os.path.join(tmp, fname)
    shutil.copy(os.path.join(DATA, fname), src)
    before = load_workbook(src)
    res = run(src)
    _check_reconciles(res)
    # no existing value on any day tab may change
    after = load_workbook(res.output_path)
    for name in res.order:
        for row in before[name].iter_rows():
            for c in row:
                if c.value not in (None, ""):      # openpyxl drops empty strings on save
                    assert after[name][c.coordinate].value == c.value, (name, c.coordinate)
    if SOFFICE:
        _check_formulas(res, tmp)


@pytest.mark.skipif(not os.path.exists(os.path.join(DATA, "Nov_input.xlsx")), reason="no November file")
def test_november_first_day_matches_staff(tmp):
    src = os.path.join(tmp, "nov.xlsx")
    shutil.copy(os.path.join(DATA, "Nov_input.xlsx"), src)
    res = run(src)
    day = res.days["1-11"]
    assert abs((day.pos_net - day.bank_net) - 8.942) < 0.0005      # staff: =+AK22-X21 = 8.94
    d = discs(res, "1-11")
    assert len(d) == 2                                            # not 4
    assert {x.bill for x in d for x in x.pos} == {"22459", "22456"}


@pytest.mark.skipif(not (os.path.exists(os.path.join(DATA, "Nov_old_program_output.xlsx"))
                         and os.path.exists(os.path.join(DATA, "Nov_input.xlsx"))),
                    reason="no November files")
def test_rerun_on_old_program_output(tmp):
    """Running on a file already processed by the old version (and edited by
    staff) gives the same findings as the clean file and keeps staff formulas."""
    clean = os.path.join(tmp, "clean.xlsx")
    old = os.path.join(tmp, "old.xlsx")
    shutil.copy(os.path.join(DATA, "Nov_input.xlsx"), clean)
    shutil.copy(os.path.join(DATA, "Nov_old_program_output.xlsx"), old)
    r1, r2 = run(clean), run(old)
    key = lambda r: [(d.sheet, d.category, round(d.gross_diff, 3), round(d.net_diff, 3))
                     for d in r.discrepancies]
    assert key(r1) == key(r2)
    ws = load_workbook(r2.output_path)["1-11"]
    assert ws["AK24"].value == "=+AK22-X21" and ws["AK22"].value == "=SUM(AK2:AK21)"
    assert "Monthly Discrepancy Report" not in load_workbook(r2.output_path).sheetnames


def test_randomised_months_reconcile(tmp):
    """Fuzz: random clean months with injected errors; every day must reconcile,
    every injected missing / mismatched item must be reported, nothing crashes."""
    import random
    rnd = random.Random(42)
    for trial in range(15):
        days, injected = {}, []
        for d in range(1, 8):
            name = f"{d}-11"
            b, p = [], []
            for i in range(rnd.randint(5, 25)):
                k = str(rnd.randint(1000, 9999))
                amt = rnd.choice([5, 10, 20, 25, 30, 55]) + rnd.choice([0, 0, 0.5, 0.25])
                rate = rnd.choice([1.2, 1.8])
                b.append(bank(k, amt, rate))
                p.append(pos(k, amt, rate, bill=f"{d}{i}", patient=f"P{d}{i}"))
            r = rnd.random()
            if r < 0.3:
                x = b.pop()
                injected.append((name, A.CAT_MISSING_BANK, x["card"][-4:]))
            elif r < 0.6:
                x = p.pop()
                injected.append((name, A.CAT_MISSING_POS, x["txn"]))
            elif r < 0.8:
                p[-1]["amount"] = round(p[-1]["amount"] + 3.5, 3)
                injected.append((name, A.CAT_AMOUNT, p[-1]["txn"]))
            days[name] = (b, p)
        path = make_book(days, f"{tmp}/fuzz{trial}.xlsx")
        res = run(path)
        _check_reconciles(res)
        for name, cat, key in injected:
            hits = [d for d in discs(res, name, main=True)
                    if key.lstrip("0") in d.ref() or any(key.lstrip("0") in t.keys for t in d.pos)]
            assert hits, (trial, name, cat, key)
