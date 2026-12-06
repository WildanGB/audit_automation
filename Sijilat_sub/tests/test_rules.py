"""
Tests for rules.py on synthetic data only (made-up company, made-up figures).

Runs under pytest, or as a plain script: python -B tests/test_rules.py
"""
import datetime
import os
import sys
import tempfile
import types
from dataclasses import dataclass, field

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pymupdf  # noqa: E402

try:  # the real reconcile.column_role when it exists; otherwise a stand-in with the same contract
    import reconcile  # noqa: F401,E402
except ImportError:
    def _column_role(header: str) -> str:
        h = header.lower()
        if "statutory" in h or "legal reserve" in h:
            return "statutory_reserve"
        if "capital" in h:
            return "share_capital"
        if "retained" in h or "accumulated" in h:
            return "retained_earnings"
        if "current account" in h:
            return "current_account"
        if h.strip() == "total":
            return "total"
        return "other"

    _fake = types.ModuleType("reconcile")
    _fake.column_role = _column_role
    sys.modules["reconcile"] = _fake

import rules  # noqa: E402
from findings import Finding  # noqa: E402
from sem_map import SijilatSubmission, BSLineItem, PnLLineItem  # noqa: E402

TODAY = datetime.date(2026, 3, 1)


@dataclass
class FakeEquity:
    """Same attributes as reconcile.EquityStatement."""
    opening: dict = field(default_factory=dict)
    closing: dict = field(default_factory=dict)
    profit: float | None = None
    transfer_to_statutory_reserve: float | None = None
    first_period: bool = False


def make_data(
    equity_items: dict[str, float] | None = None,
    net_profit: float = 0.0,
    name: str = "Example Co W.L.L",
    year_end: str = "31/12/2025",
    report_date: str = "15/03/2026",
) -> SijilatSubmission:
    """A balanced made-up submission; cash makes the balance sheet balance."""
    equity_items = equity_items if equity_items is not None else {"Share / Issued Capital": 100_000.0}
    bs = [BSLineItem(section="Equity", sijilat_label=k, amount=v) for k, v in equity_items.items()]
    total_equity = sum(equity_items.values())
    bs.append(BSLineItem(section="Current Liabilities", sijilat_label="Trade Payable", amount=200_000.0))
    bs.append(BSLineItem(section="Current Assets", sijilat_label="Cash And Cash Equivalents", amount=total_equity + 200_000.0))
    pnl = [PnLLineItem(section="Income Statement - Income", sijilat_label="Sales / Revenue", amount=max(net_profit, 0) + 50_000.0),
           PnLLineItem(section="Income Statement - Expenses", sijilat_label="Cost of Sales", amount=50_000.0 - min(net_profit, 0))]
    return SijilatSubmission(
        company_name=name, cr_number="000000", financial_year=year_end[-4:],
        financial_year_end_date=year_end, audit_report_date=report_date, currency="Bahrain Dinar",
        auditor_opinion="Unqualified", balance_sheet_items=bs, income_statement_items=pnl,
        reported_total_assets=total_equity + 200_000.0, reported_total_equity_and_liabilities=total_equity + 200_000.0,
        reported_net_profit=net_profit,
    )


def soce(open_sr: float | None, open_re: float = 0.0, transfer: float | None = None,
         capital: float = 100_000.0, close_sr: float | None = None, first_period: bool = False) -> FakeEquity:
    opening = {"Share capital": capital, "Retained earnings": open_re}
    closing = {"Share capital": capital, "Retained earnings": 0.0}
    if open_sr is not None:
        opening["Statutory reserve"] = open_sr
        closing["Statutory reserve"] = close_sr if close_sr is not None else open_sr + (transfer or 0.0)
    return FakeEquity(opening=opening, closing=closing, transfer_to_statutory_reserve=transfer, first_period=first_period)


# ---------- violation #68 ----------

def v68(items: dict[str, float]) -> Finding:
    return rules.check_violation_68(make_data(items))


def test_v68_equity_just_below_half_fails():
    f = v68({"Share / Issued Capital": 100_000.0, "Accumelated losses or deficit/Retained Earnings": -50_001.0})
    assert f.status == "fail" and f.severity == "warn" and f.verified
    assert f.figures["test_a_equity_below_half"] is True
    assert "capital_used" in f.figures and "not confirmed" in f.message
    assert "action plan" in f.message and "after it reviews" in f.message


def test_v68_equity_exactly_half_passes():
    f = v68({"Share / Issued Capital": 100_000.0, "Accumelated losses or deficit/Retained Earnings": -50_000.0})
    assert f.status == "pass", f.message
    assert f.figures["total_equity"] == 50_000.0


def test_v68_losses_test_b_only():
    # losses 60,000 but equity 70,000 thanks to a shareholder loan in equity
    f = v68({"Share / Issued Capital": 100_000.0, "Accumelated losses or deficit/Retained Earnings": -60_000.0,
             "Subordinated loans from shareholders": 30_000.0})
    assert f.figures["total_equity"] == 70_000.0
    assert f.figures["test_a_equity_below_half"] is False
    assert f.figures["test_b_losses_withdrawals_above_half"] is True
    assert f.status == "fail"


def test_v68_debit_current_account_counts_credit_does_not():
    debit = v68({"Share / Issued Capital": 100_000.0, "Accumelated losses or deficit/Retained Earnings": -30_000.0,
                 "Partners Current Account": -25_000.0, "Subordinated loans from shareholders": 60_000.0})
    assert debit.figures["withdrawals"] == 25_000.0 and debit.status == "fail"
    credit = v68({"Share / Issued Capital": 100_000.0, "Accumelated losses or deficit/Retained Earnings": -30_000.0,
                  "Partners Current Account": 25_000.0})
    assert credit.figures["withdrawals"] == 0.0 and credit.status == "pass"


def test_v68_missing_or_zero_capital_not_run():
    assert v68({"Accumelated losses or deficit/Retained Earnings": 5_000.0}).status == "not_run"
    assert v68({"Share / Issued Capital": 0.0, "Partners Current Account": 1_000.0}).status == "not_run"


def test_v68_negative_capital_is_sign_error_not_run():
    f = v68({"Share / Issued Capital": -100_000.0, "Accumelated losses or deficit/Retained Earnings": 20_000.0})
    assert f.status == "not_run" and "sign" in f.message


def test_v68_deficit_under_unappropriated_profits_counts():
    f = v68({"Share / Issued Capital": 100_000.0, "Unappropriated profits": -60_000.0,
             "Subordinated loans from shareholders": 30_000.0})
    assert f.figures["accumulated_losses"] == 60_000.0
    assert f.figures["test_b_losses_withdrawals_above_half"] is True and f.status == "fail"


def test_v68_negative_others_row_not_settled():
    f = v68({"Share / Issued Capital": 100_000.0, "Others": -60_000.0, "Subordinated loans from shareholders": 30_000.0})
    assert f.status == "not_run" and "'Others'" in f.message
    assert f.figures["test_b_if_negative_others_are_losses"] is True
    # a small negative 'Others' that cannot change the result does not block the pass
    assert v68({"Share / Issued Capital": 100_000.0, "Others": -1_000.0}).status == "pass"


# ---------- statutory reserve ----------

def sr(net_profit: float, equity: FakeEquity | None, items: dict[str, float] | None = None,
       name: str = "Example Co W.L.L") -> Finding:
    items = items if items is not None else {"Share / Issued Capital": 100_000.0}
    return rules.check_statutory_reserve(make_data(items, net_profit, name=name), equity)


def test_sr_loss_year_and_zero_profit_pass():
    for np_ in (-5_000.0, 0.0):
        f = sr(np_, None)
        assert f.status == "pass" and "no transfer required in a loss year" in f.message


def test_sr_missing_capital_not_run():
    f = sr(10_000.0, soce(0.0, transfer=1_000.0), items={"Statutory Reserve": 1_000.0})
    # capital falls back to the SOCE closing share capital column
    assert f.status == "pass" and f.figures["capital_from"] == "statement of changes in equity"
    f = sr(10_000.0, None, items={"Statutory Reserve": 1_000.0})
    assert f.status == "not_run"


def test_sr_no_soce_not_run():
    f = sr(10_000.0, None, items={"Share / Issued Capital": 100_000.0, "Statutory Reserve": 1_000.0})
    assert f.status == "not_run"


def test_sr_ten_percent_met_and_short():
    ok = sr(10_000.0, soce(0.0, transfer=1_000.0))
    assert ok.status == "pass" and ok.figures["required_transfer"] == 1_000.0
    short = sr(10_000.0, soce(0.0, transfer=900.0))
    assert short.status == "fail" and short.severity == "warn"
    assert "articles of association" in short.message


def test_sr_whole_dinar_rounding_allowed():
    f = sr(12_345.0, soce(0.0, transfer=1_234.0))  # 10% = 1,234.5 rounded down in a whole-dinar statement
    assert f.status == "pass", f.message


def test_sr_cap_limits_required():
    f = sr(10_000.0, soce(49_500.0, transfer=500.0))
    assert f.status == "pass" and f.figures["required_transfer"] == 500.0
    assert sr(10_000.0, soce(49_000.0, transfer=400.0)).status == "fail"


def test_sr_reserve_already_at_or_above_cap():
    assert sr(10_000.0, soce(50_000.0, transfer=0.0)).status == "pass"
    f = sr(10_000.0, soce(60_000.0, transfer=0.0))
    assert f.status == "pass" and "at or above 50%" in f.message


def test_sr_losses_brought_forward_two_bases():
    # NP 10,000; opening losses 6,000 -> 1,000 on the gross basis, 400 on the net basis
    one_basis = sr(10_000.0, soce(0.0, open_re=-6_000.0, transfer=500.0))
    assert one_basis.status == "pass"
    assert one_basis.figures["short_on_gross_basis"] is True and one_basis.figures["short_on_net_basis"] is False
    assert "does not settle" in one_basis.message
    both = sr(10_000.0, soce(0.0, open_re=-6_000.0, transfer=300.0))
    assert both.status == "fail" and "both bases" in both.message
    wiped = sr(10_000.0, soce(0.0, open_re=-20_000.0, transfer=0.0))
    assert wiped.status == "pass" and wiped.figures["required_transfer_after_losses"] == 0.0


def test_sr_opening_from_balance_sheet_minus_transfer():
    eq = FakeEquity(opening={"Share capital": 100_000.0}, closing={"Share capital": 100_000.0, "Statutory reserve": 3_000.0},
                    transfer_to_statutory_reserve=1_000.0)
    f = sr(10_000.0, eq, items={"Share / Issued Capital": 100_000.0, "Statutory Reserve": 3_000.0})
    assert f.status == "pass" and f.figures["reserve_open"] == 2_000.0


def test_sr_actual_from_closing_minus_opening():
    eq = soce(2_000.0, transfer=None, close_sr=2_600.0)
    f = sr(10_000.0, eq)
    assert f.figures["actual_transfer"] == 600.0 and f.status == "fail"


def test_sr_transfer_sign_positive_into_reserve():
    # reconcile reads the transfer from the statutory reserve column, where a transfer in is positive
    assert sr(10_000.0, soce(0.0, transfer=1_000.0)).status == "pass"
    neg = sr(10_000.0, soce(0.0, transfer=-1_000.0))
    assert neg.status == "not_run" and "negative" in neg.message
    eq = FakeEquity(opening={"Share capital": 100_000.0}, closing={"Share capital": 100_000.0},
                    transfer_to_statutory_reserve=-1_000.0)
    bs_path = sr(10_000.0, eq, items={"Share / Issued Capital": 100_000.0, "Statutory Reserve": 3_000.0})
    assert bs_path.status == "not_run"


def test_sr_reserve_decreased_not_run():
    f = sr(10_000.0, soce(5_000.0, transfer=None, close_sr=3_000.0))
    assert f.status == "not_run" and "decreased" in f.message and "less than required" not in f.message


def test_sr_soce_profit_disagrees_not_run():
    eq = soce(0.0, transfer=1_000.0)
    eq.profit = 10_000.0
    f = sr(14_000.0, eq)
    assert f.status == "not_run" and "does not agree" in f.message
    assert f.figures["soce_profit"] == 10_000.0 and f.figures["net_profit"] == 14_000.0
    assert sr(10_000.0, eq).status == "pass"  # same SOCE, agreeing profit


def test_sr_no_reserve_anywhere_fails_in_profit_year():
    f = sr(10_000.0, soce(None))
    assert f.status == "fail" and f.figures["reserve_open"] == 0.0


def test_sr_first_period():
    eq = FakeEquity(opening={}, closing={"Share capital": 100_000.0, "Statutory reserve": 1_000.0},
                    transfer_to_statutory_reserve=1_000.0, first_period=True)
    f = sr(10_000.0, eq, items={"Share / Issued Capital": 100_000.0, "Statutory Reserve": 1_000.0})
    assert f.status == "pass", f.message


def test_sr_branch_not_run():
    f = sr(10_000.0, soce(0.0, transfer=0.0), name="Example Co W.L.L (Bahrain Branch)")
    assert f.status == "not_run"
    eq = FakeEquity(opening={"Head office account": 5_000.0}, closing={"Head office account": 15_000.0})
    assert sr(10_000.0, eq).status == "not_run"


# ---------- filing deadline ----------

def deadline(year_end: str, today: datetime.date) -> Finding:
    return rules.check_filing_deadline(make_data(year_end=year_end), today)


def test_deadline_due_date_and_before_after():
    on_day = deadline("31/12/2025", datetime.date(2026, 6, 30))
    assert on_day.status == "pass" and on_day.figures["due_date"] == "30/06/2026" and on_day.severity == "info"
    late = deadline("31/12/2025", datetime.date(2026, 7, 3))
    assert late.status == "fail" and late.figures["days_late"] == 3
    assert deadline("31/12/2025", datetime.date(2026, 1, 15)).status == "pass"


def test_deadline_month_arithmetic():
    assert rules.add_six_months(datetime.date(2025, 3, 31)) == datetime.date(2025, 9, 30)
    assert rules.add_six_months(datetime.date(2025, 6, 30)) == datetime.date(2025, 12, 31)
    assert rules.add_six_months(datetime.date(2025, 8, 31)) == datetime.date(2026, 2, 28)
    assert rules.add_six_months(datetime.date(2025, 1, 15)) == datetime.date(2025, 7, 15)


def test_deadline_bad_date_not_run():
    assert deadline("2025-12-31", TODAY).status == "not_run"
    assert deadline("31/02/2025", TODAY).status == "not_run"


# ---------- report date ----------

def report_date(year_end: str, signed: str) -> Finding:
    return rules.check_report_dated_after_year_end(make_data(year_end=year_end, report_date=signed))


def test_report_date():
    assert report_date("31/12/2025", "20/03/2026").status == "pass"
    same = report_date("31/12/2025", "31/12/2025")
    assert same.status == "fail" and same.verified is False
    assert report_date("31/12/2025", "15/12/2025").status == "fail"
    assert report_date("31/12/2025", "").status == "not_run"
    assert report_date("31/13/2025", "20/03/2026").status == "not_run"


# ---------- going concern / emphasis of matter ----------

def make_pdf(folder: str, name: str, pages: list[str], image_pages: tuple[int, ...] = ()) -> str:
    """A tiny synthetic PDF, one text block per page; pages in image_pages are pictures only, like a scan."""
    path = os.path.join(folder, name)
    doc = pymupdf.open()
    for i, text in enumerate(pages):
        page = doc.new_page()
        if i in image_pages:
            src = pymupdf.open()
            src.new_page().insert_textbox(pymupdf.Rect(50, 50, 550, 800), text, fontsize=10)
            page.insert_image(page.rect, pixmap=src[0].get_pixmap(dpi=72))
            src.close()
        elif text:
            page.insert_textbox(pymupdf.Rect(50, 50, 550, 800), text, fontsize=10)
    doc.save(path)
    doc.close()
    return path


REPORT_HEAD = (
    "INDEPENDENT AUDITOR'S REPORT TO THE PARTNERS OF EXAMPLE CO W.L.L\n"
    "Opinion\nWe have audited the financial statements of Example Co W.L.L.\n"
    "In our opinion, the financial statements present fairly, in all material respects, the financial position.\n"
)


def test_report_paragraphs_present():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = make_pdf(tmp, "present.pdf", [
            "Contents\nIndependent auditor's report 1\nStatement of financial position 3",
            REPORT_HEAD + "Material uncertainty related to\ngoing concern\nWe draw attention to note 2.\n"
                          "Emphasis of matter\nWe draw attention to note 9.\n",
            "Example Co W.L.L\nIndependent auditor's report (continued)\n"
            "Report on other legal and regulatory requirements\nNothing came to our attention.",
        ])
        gc, eom = rules.check_report_paragraphs(pdf)
    assert gc.id == "report.going_concern" and gc.status == "fail" and gc.severity == "info" and not gc.verified
    assert eom.id == "report.emphasis_of_matter" and eom.status == "fail"


def test_report_paragraphs_absent_or_only_after_regulatory_section():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = make_pdf(tmp, "absent.pdf", [
            REPORT_HEAD + "Basis for opinion\nThe going concern basis of accounting is appropriate; "
                          "no emphasis of matter is needed.\n"
                          "Report on other legal and regulatory requirements\n"
                          "Emphasis of matter\nMaterial uncertainty related to going concern\n",
            "Statement of financial position\nEmphasis of matter\n",
        ])
        gc, eom = rules.check_report_paragraphs(pdf)
    assert gc.status == "pass" and eom.status == "pass"


def test_report_paragraphs_not_run():
    gc, eom = rules.check_report_paragraphs(None)
    assert gc.status == "not_run" and eom.status == "not_run"
    with tempfile.TemporaryDirectory() as tmp:
        pdf = make_pdf(tmp, "scanned.pdf", ["", ""])  # no text layer at all
        assert all(f.status == "not_run" for f in rules.check_report_paragraphs(pdf))
        missing = os.path.join(tmp, "missing.pdf")
        assert all(f.status == "not_run" for f in rules.check_report_paragraphs(missing))


CONTENTS = ("Example Co W.L.L\nContents\nPage\nIndependent auditor's report 1 - 3\n"
            "Statement of financial position 4\nStatement of profit or loss 5\nNotes to the financial statements 6 - 20")
GC_PARA = "Material uncertainty related to going concern\nWe draw attention to note 2.\n"


def report_findings(tmp: str, pages: list[str], image_pages: tuple[int, ...] = ()) -> tuple[str, str]:
    pdf = make_pdf(tmp, "r.pdf", pages, image_pages)
    gc, eom = rules.check_report_paragraphs(pdf)
    return gc.status, eom.status


def test_report_scanned_body_with_digital_contents_not_run():
    with tempfile.TemporaryDirectory() as tmp:
        statuses = report_findings(tmp, [CONTENTS, REPORT_HEAD + GC_PARA + "Emphasis of matter\nNote 9.\n"],
                                   image_pages=(1,))
    assert statuses == ("not_run", "not_run")


def test_report_regulatory_heading_wrapped_or_double_spaced():
    after = "Emphasis of matter\nMaterial uncertainty related to going concern\n"
    with tempfile.TemporaryDirectory() as tmp:
        wrapped = report_findings(tmp, [REPORT_HEAD + "Basis for opinion\nFine.\nReport on other legal and\n"
                                        "regulatory requirements\n" + after])
        spaced = report_findings(tmp, [REPORT_HEAD + "Report on other legal  and regulatory requirements\n" + after])
    assert wrapped == ("pass", "pass") and spaced == ("pass", "pass")


def test_report_continuation_header_wrapped():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = make_pdf(tmp, "c.pdf", [REPORT_HEAD + "Basis for opinion\nFine.\n",
                                      "Example Co W.L.L\nIndependent\nauditor's report (continued)\n" + GC_PARA])
        gc, _ = rules.check_report_paragraphs(pdf)
        assert rules.auditor_report_text(pdf)[1] == [1, 2]
    assert gc.status == "fail"


def test_report_going_concern_wordings():
    for heading in ("Material uncertainty relating to going concern", "Material uncertainty related to the going concern",
                    "Material Uncertainty Related to Going-Concern", "Material uncertainty in relation to going concern"):
        with tempfile.TemporaryDirectory() as tmp:
            gc, _ = report_findings(tmp, [REPORT_HEAD + heading + "\nWe draw attention to note 2.\n"])
        assert gc == "fail", heading


def test_report_emphasis_heading_wordings():
    for heading in ("Emphasis of Matter - Going concern", "1. Emphasis of matter", "Emphasis of matter paragraph",
                    "EMPHASIS OF MATTERS:"):
        with tempfile.TemporaryDirectory() as tmp:
            _, eom = report_findings(tmp, [REPORT_HEAD + heading + "\nWe draw attention to note 9.\n"])
        assert eom == "fail", heading


def test_report_negated_going_concern_on_notes_page_not_flagged():
    with tempfile.TemporaryDirectory() as tmp:
        statuses = report_findings(tmp, [
            REPORT_HEAD + "Basis for opinion\nFine.\n",
            "Notes to the financial statements\n2 Going concern\nManagement concluded no material uncertainty "
            "related to going concern exists.\nThe independent auditor's report is set out on pages 1 to 3.\n",
        ])
    assert statuses == ("pass", "pass")


# ---------- evaluate ----------

def test_evaluate_ids_and_never_block():
    data = make_data({"Share / Issued Capital": 100_000.0, "Statutory Reserve": 1_000.0}, net_profit=10_000.0)
    found = rules.evaluate(data, soce(0.0, transfer=1_000.0), None, TODAY)
    assert [f.id for f in found] == [
        "moic.violation_68", "ccl.statutory_reserve", "moic.filing_deadline",
        "report.dated_after_year_end", "report.going_concern", "report.emphasis_of_matter",
    ]
    assert all(isinstance(f, Finding) and f.severity in ("warn", "info") and f.source for f in found)
    assert not any(f.blocks for f in found)
    assert all(isinstance(f.figures, dict) for f in found)


def _run_all() -> int:
    failed = 0
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_") and callable(fn)]
    for name, fn in tests:
        try:
            fn()
        except Exception as e:  # report every failure, not just the first
            failed += 1
            print(f"FAIL {name}: {type(e).__name__}: {e}")
    print(f"{len(tests) - failed} passed, {failed} failed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)
