"""
MOIC and Commercial Companies Law checks on an extracted submission.

Every rule here only warns or informs; none blocks a filing, because the rules (or the figures they use)
are not yet signed off by an auditor. Each result names its legal source and whether the rule itself
has been verified, so a person can judge how much weight to give it.

Pure: no GUI, no prompts, no network. The statement of changes in equity (reconcile.EquityStatement)
is optional; reconcile is imported only when one is passed in.
"""
from __future__ import annotations

import calendar
import datetime
import re
from typing import TYPE_CHECKING

from findings import Finding

if TYPE_CHECKING:
    from reconcile import EquityStatement
    from sem_map import SijilatSubmission

CAPITAL_LABEL = "Share / Issued Capital"
RETAINED_LABEL = "Accumelated losses or deficit/Retained Earnings"
CURRENT_ACCOUNT_LABEL = "Partners Current Account"
RESERVE_LABEL = "Statutory Reserve"
UNAPPROPRIATED_LABEL = "Unappropriated profits"
OTHERS_LABEL = "Others"

V68_SOURCE = (
    "Sijilat Financial Statements guide: violation #68; "
    "MOIC Financial Statements Submission Guidelines 2024 p.25"
)
RESERVE_SOURCE = "Commercial Companies Law Arts 224 and 288; Implementing Regulation Art 129"
DEADLINE_SOURCE = "Sijilat FAQ; MOIC Guidelines 2024 p.12"
REPORT_DATE_SOURCE = "audit practice; to be confirmed"
REPORT_TEXT_SOURCE = "independent auditor's report (PDF text); rule to be confirmed"

V68_REMEDIES = (
    "a capital increase; a capital reduction or write-off of the losses; a bank statement showing the "
    "withdrawn capital re-deposited; a time-bound action plan; capitalising or writing off shareholder support"
)


# ---------- small helpers ----------

def _tolerance() -> float:
    """Same tolerance as the extraction checks; imported late so rules.py never drags sem_map in at import."""
    from sem_map import TOLERANCE
    return TOLERANCE


def _rounding_tolerance(*amounts: float) -> float:
    """Statements in whole dinars round every computed percentage, so allow 1 dinar there; else the normal tolerance."""
    if amounts and all(abs(a - round(a)) < 1e-9 for a in amounts):
        return 1.0
    return _tolerance()


def _fmt(amount: float) -> str:
    """BHD amounts: whole dinars without decimals, otherwise 3 decimals (fils)."""
    if abs(amount - round(amount)) < 1e-9:
        return f"{amount:,.0f}"
    return f"{amount:,.3f}"


def parse_date(text: str | None) -> datetime.date | None:
    """Reads DD/MM/YYYY (also with - or .); returns None rather than guessing on anything else."""
    if not text:
        return None
    m = re.fullmatch(r"\s*(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})\s*", text)
    if not m:
        return None
    day, month, year = (int(g) for g in m.groups())
    try:
        return datetime.date(year, month, day)
    except ValueError:
        return None


def _equity_item(data: "SijilatSubmission", label: str) -> float | None:
    """Sum of the balance-sheet Equity rows with this Sijilat label, or None when there is no such row."""
    rows = [x.amount for x in data.balance_sheet_items if x.section == "Equity" and x.sijilat_label == label]
    return round(sum(rows), 3) if rows else None


def _total_equity(data: "SijilatSubmission") -> float:
    return round(sum(x.amount for x in data.balance_sheet_items if x.section == "Equity"), 3)


def _role_sum(columns: dict | None, role: str) -> float | None:
    """Sum of the SOCE columns with this role; None when no such column has a value."""
    if not columns:
        return None
    from reconcile import column_role
    values = [v for header, v in columns.items() if column_role(header) == role and v is not None]
    return round(sum(values), 3) if values else None


def _has_role(equity: "EquityStatement | None", role: str) -> bool:
    if equity is None:
        return False
    from reconcile import column_role
    headers = list((equity.opening or {}).keys()) + list((equity.closing or {}).keys())
    return any(column_role(h) == role for h in headers)


# ---------- rule 1: violation #68 ----------

def check_violation_68(data: "SijilatSubmission") -> Finding:
    """MOIC adds violation #68 after review when losses/withdrawals eat more than half the capital; warn first."""
    capital = _equity_item(data, CAPITAL_LABEL)
    figures: dict = {"capital": capital, "capital_used": f"balance sheet '{CAPITAL_LABEL}'"}
    tol = _tolerance()
    if capital is not None and capital < -tol:
        # a negative capital is a sign error in the extraction, not a company with capital to lose
        return Finding(
            "moic.violation_68", "warn", "not_run",
            f"Violation #68 check not run: share capital reads as negative ({_fmt(capital)}); the sign looks "
            "wrong. Check the extraction, then check equity against capital by hand.",
            V68_SOURCE, True, figures,
        )
    if capital is None or capital <= tol:
        return Finding(
            "moic.violation_68", "warn", "not_run",
            "Violation #68 check not run: no share capital on the balance sheet. Check equity against capital by hand.",
            V68_SOURCE, True, figures,
        )

    equity = _total_equity(data)
    retained = _equity_item(data, RETAINED_LABEL) or 0.0
    unappropriated = _equity_item(data, UNAPPROPRIATED_LABEL) or 0.0
    current = _equity_item(data, CURRENT_ACCOUNT_LABEL) or 0.0
    others = _equity_item(data, OTHERS_LABEL) or 0.0
    # a deficit can be filed under either label; both are accumulated losses
    losses = max(0.0, -retained) + max(0.0, -unappropriated)
    withdrawals = max(0.0, -current)  # only a debit (negative) current account is a withdrawal
    half = 0.5 * capital

    test_a = equity < half - tol
    test_b = losses + withdrawals > half + tol
    negative_others = max(0.0, -others)
    test_b_with_others = losses + withdrawals + negative_others > half + tol
    figures.update({
        "total_equity": equity, "half_capital": half, "retained_earnings": retained,
        "unappropriated_profits": unappropriated, "others_equity": others,
        "partners_current_account": current, "accumulated_losses": losses, "withdrawals": withdrawals,
        "test_a_equity_below_half": test_a, "test_b_losses_withdrawals_above_half": test_b,
        "test_b_if_negative_others_are_losses": test_b_with_others,
    })
    if not (test_a or test_b) and test_b_with_others:
        # the result hangs on what the negative 'Others' row is, so a person must decide
        return Finding(
            "moic.violation_68", "warn", "not_run",
            f"Violation #68 check not settled: the 'Others' equity row is negative ({_fmt(others)}). If it is "
            f"accumulated losses or withdrawals, test B fails ({_fmt(losses + withdrawals + negative_others)} vs "
            f"50% of capital {_fmt(half)}); if not, both tests pass. Check what the row is.",
            V68_SOURCE, True, figures,
        )

    result_a = (
        f"Test A (total equity below 50% of capital): total equity {_fmt(equity)} vs 50% of capital "
        f"{_fmt(half)} -> {'FAILS' if test_a else 'passes'}."
    )
    result_b = (
        f"Test B (accumulated losses + withdrawals above 50% of capital): {_fmt(losses)} + {_fmt(withdrawals)} "
        f"= {_fmt(losses + withdrawals)} vs {_fmt(half)} -> {'FAILS' if test_b else 'passes'}."
    )
    capital_note = (
        f"Capital used: balance-sheet share capital {_fmt(capital)}. Which capital figure MOIC uses "
        "(balance sheet or the registered capital on the CR) is not confirmed."
    )
    if test_a or test_b:
        message = (
            f"Violation #68 risk. {result_a} {result_b} This is a warning only: MOIC may add violation #68 "
            f"after it reviews the filing. Remedies MOIC accepts: {V68_REMEDIES}. {capital_note}"
        )
        return Finding("moic.violation_68", "warn", "fail", message, V68_SOURCE, True, figures)
    return Finding(
        "moic.violation_68", "warn", "pass",
        f"Violation #68 tests pass. {result_a} {result_b} {capital_note}",
        V68_SOURCE, True, figures,
    )


# ---------- rule 2: statutory reserve ----------

def _looks_like_branch(data: "SijilatSubmission", equity: "EquityStatement | None") -> bool:
    """Foreign branches have no statutory reserve duty; spot them by name or by a head-office account."""
    if re.search(r"\bbranch\b", data.company_name, re.IGNORECASE):
        return True
    if equity is not None:
        headers = list((equity.opening or {}).keys()) + list((equity.closing or {}).keys())
        if any(re.search(r"head[\s-]*office", h, re.IGNORECASE) for h in headers):
            return True
    return False


def _required_transfer(profit: float, capital: float, reserve_open: float) -> float:
    """10% of the profit, but only up to the point where the reserve reaches half the capital."""
    return min(0.10 * max(0.0, profit), max(0.0, 0.5 * capital - reserve_open))


def check_statutory_reserve(data: "SijilatSubmission", equity: "EquityStatement | None") -> Finding:
    """CCL requires 10% of net profit to go to the statutory reserve until it reaches 50% of paid-up capital."""
    rid = "ccl.statutory_reserve"
    profit = data.reported_net_profit
    articles_note = "The articles of association may set a higher rate or cap; check them if the client has one."
    figures: dict = {"net_profit": profit}

    if _looks_like_branch(data, equity):
        return Finding(rid, "warn", "not_run",
                       "Statutory reserve check not run: this looks like a foreign branch, to which the rule does not apply.",
                       RESERVE_SOURCE, True, figures)
    tol = _tolerance()
    soce_profit = getattr(equity, "profit", None) if equity is not None else None
    if soce_profit is not None:
        figures["soce_profit"] = soce_profit
        if abs(soce_profit - profit) > max(tol, _rounding_tolerance(soce_profit, profit)):
            # a wrong extraction must show up as an extraction error, not as a statutory-reserve shortfall
            oci_note = (" The SOCE figure may be total comprehensive income; other comprehensive income would "
                        "explain a difference." if "comprehensive" in (getattr(equity, "profit_label", "") or "") else "")
            return Finding(rid, "warn", "not_run",
                           f"Statutory reserve check not run: net profit {_fmt(profit)} does not agree with the "
                           f"statement of changes in equity ({_fmt(soce_profit)}); check the extraction.{oci_note}",
                           RESERVE_SOURCE, True, figures)
    if profit <= tol:
        return Finding(rid, "warn", "pass",
                       f"Net result {_fmt(profit)}: no transfer required in a loss year.",
                       RESERVE_SOURCE, True, figures)

    capital = _equity_item(data, CAPITAL_LABEL)
    capital_from = "balance sheet"
    if capital is None and equity is not None:
        capital = _role_sum(equity.closing, "share_capital")
        capital_from = "statement of changes in equity"
    figures.update({"capital": capital, "capital_from": capital_from})
    if capital is None or capital <= tol:
        return Finding(rid, "warn", "not_run",
                       "Statutory reserve check not run: no paid-up share capital found.",
                       RESERVE_SOURCE, True, figures)

    bs_reserve = _equity_item(data, RESERVE_LABEL)
    transfer = equity.transfer_to_statutory_reserve if equity is not None else None
    soce_open = _role_sum(equity.opening, "statutory_reserve") if equity is not None else None
    soce_close = _role_sum(equity.closing, "statutory_reserve") if equity is not None else None
    has_column = _has_role(equity, "statutory_reserve")
    if transfer is not None and transfer < -tol:
        # reconcile reads the transfer from the reserve column, where a transfer in is positive
        figures.update({"balance_sheet_reserve": bs_reserve, "soce_transfer": transfer})
        return Finding(rid, "warn", "not_run",
                       f"Statutory reserve check not run: the SOCE transfer to the statutory reserve reads as "
                       f"negative ({_fmt(transfer)}). A transfer into the reserve is positive in the reserve column; "
                       "check the SOCE and the sign. " + articles_note,
                       RESERVE_SOURCE, True, figures)

    reserve_open: float | None = None
    open_from = ""
    if soce_open is not None:
        reserve_open, open_from = soce_open, "SOCE opening statutory reserve"
    elif equity is not None and has_column and equity.first_period:
        reserve_open, open_from = 0.0, "first period (no opening balance)"
    elif bs_reserve is not None and transfer is not None:
        reserve_open, open_from = round(bs_reserve - transfer, 3), "balance-sheet reserve minus SOCE transfer"
    elif equity is not None and not has_column and bs_reserve is None:
        # SOCE read, no reserve column anywhere and none on the balance sheet: the reserve is nil
        reserve_open, open_from = 0.0, "no statutory reserve in the SOCE or on the balance sheet"
    figures.update({"reserve_open": reserve_open, "reserve_open_from": open_from,
                    "balance_sheet_reserve": bs_reserve, "soce_transfer": transfer})
    if reserve_open is None:
        return Finding(rid, "warn", "not_run",
                       "Statutory reserve check not run: the opening statutory reserve could not be read "
                       "(no statement of changes in equity). Check the transfer by hand. " + articles_note,
                       RESERVE_SOURCE, True, figures)

    reserve_close = soce_close if soce_close is not None else (bs_reserve if bs_reserve is not None else reserve_open)
    if transfer is not None:
        actual, actual_from = transfer, "SOCE transfer"
    else:
        actual, actual_from = round(reserve_close - reserve_open, 3), "closing minus opening reserve"
    required = _required_transfer(profit, capital, reserve_open)
    tol = max(tol, _rounding_tolerance(profit, capital, reserve_open, actual))
    figures.update({"reserve_close": reserve_close, "actual_transfer": actual, "actual_from": actual_from,
                    "required_transfer": round(required, 3), "half_capital": 0.5 * capital, "tolerance": tol})

    # A reserve already at (or above) half the capital is never flagged
    if reserve_open >= 0.5 * capital - tol or reserve_close >= 0.5 * capital - tol:
        return Finding(rid, "warn", "pass",
                       f"Statutory reserve {_fmt(max(reserve_open, reserve_close))} is at or above 50% of capital "
                       f"({_fmt(0.5 * capital)}); no further transfer is required. " + articles_note,
                       RESERVE_SOURCE, True, figures)
    if actual < -tol:
        # the reserve may be used against losses (allowed since 2020); a fall is not a short transfer
        return Finding(rid, "warn", "not_run",
                       f"Statutory reserve check not run: the reserve decreased ({_fmt(reserve_open)} to "
                       f"{_fmt(reserve_close)}); the movement is not a transfer. Check the SOCE. " + articles_note,
                       RESERVE_SOURCE, True, figures)

    short_gross = actual < required - tol
    opening_retained = _role_sum(equity.opening, "retained_earnings") if equity is not None else None
    if opening_retained is not None and opening_retained < -tol:
        net_profit_after_losses = max(0.0, profit + opening_retained)
        required_net = _required_transfer(net_profit_after_losses, capital, reserve_open)
        short_net = actual < required_net - tol
        figures.update({"opening_retained_earnings": opening_retained,
                        "profit_after_losses_brought_forward": round(net_profit_after_losses, 3),
                        "required_transfer_after_losses": round(required_net, 3),
                        "short_on_gross_basis": short_gross, "short_on_net_basis": short_net})
        both = (
            f"Required on net profit: {_fmt(required)}; on net profit less losses brought forward "
            f"({_fmt(net_profit_after_losses)}): {_fmt(required_net)}. Transfer made: {_fmt(actual)}. "
            "The law does not settle which basis applies when losses are brought forward."
        )
        if short_gross and short_net:
            return Finding(rid, "warn", "fail",
                           f"Statutory reserve transfer is short on both bases. {both} " + articles_note,
                           RESERVE_SOURCE, True, figures)
        return Finding(rid, "warn", "pass",
                       f"Statutory reserve transfer is enough on at least one basis. {both} " + articles_note,
                       RESERVE_SOURCE, True, figures)

    if short_gross:
        return Finding(rid, "warn", "fail",
                       f"Statutory reserve transfer {_fmt(actual)} is less than required {_fmt(required)} "
                       f"(10% of net profit {_fmt(profit)}, capped at 50% of capital {_fmt(capital)} less opening "
                       f"reserve {_fmt(reserve_open)}). " + articles_note,
                       RESERVE_SOURCE, True, figures)
    return Finding(rid, "warn", "pass",
                   f"Statutory reserve transfer {_fmt(actual)} meets the required {_fmt(required)}. " + articles_note,
                   RESERVE_SOURCE, True, figures)


# ---------- rule 3: filing deadline ----------

def add_six_months(year_end: datetime.date) -> datetime.date:
    """Year end + 6 months; a month-end year end gives the month-end 6 months later (31/12 -> 30/06)."""
    month = year_end.month + 6
    year = year_end.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    is_month_end = year_end.day == calendar.monthrange(year_end.year, year_end.month)[1]
    return datetime.date(year, month, last_day if is_month_end else min(year_end.day, last_day))


def check_filing_deadline(data: "SijilatSubmission", today: datetime.date) -> Finding:
    """Statements are due within six months of the year end; show how late a filing is."""
    rid = "moic.filing_deadline"
    year_end = parse_date(data.financial_year_end_date)
    figures: dict = {"financial_year_end_date": data.financial_year_end_date, "today": today.isoformat()}
    if year_end is None:
        return Finding(rid, "info", "not_run",
                       f"Filing deadline not checked: year-end date '{data.financial_year_end_date}' is not DD/MM/YYYY.",
                       DEADLINE_SOURCE, True, figures)
    due = add_six_months(year_end)
    figures["due_date"] = due.strftime("%d/%m/%Y")
    days = (today - due).days
    if days > 0:
        figures["days_late"] = days
        return Finding(rid, "info", "fail",
                       f"Filing is {days} day(s) after the due date {due:%d/%m/%Y} (year end + 6 months), "
                       "unless a postponement was approved.",
                       DEADLINE_SOURCE, True, figures)
    figures["days_left"] = -days
    return Finding(rid, "info", "pass",
                   f"Filing is within the deadline: due by {due:%d/%m/%Y} ({-days} day(s) left).",
                   DEADLINE_SOURCE, True, figures)


# ---------- rule 4: report dated after year end ----------

def check_report_dated_after_year_end(data: "SijilatSubmission") -> Finding:
    """An audit report signed on or before the year end cannot cover that year; usually a misread date."""
    rid = "report.dated_after_year_end"
    year_end = parse_date(data.financial_year_end_date)
    signed = parse_date(data.audit_report_date)
    figures: dict = {"financial_year_end_date": data.financial_year_end_date, "audit_report_date": data.audit_report_date}
    if year_end is None or signed is None:
        return Finding(rid, "warn", "not_run",
                       "Report date check not run: the year-end or audit report date is not a valid DD/MM/YYYY date.",
                       REPORT_DATE_SOURCE, False, figures)
    figures["days_after_year_end"] = (signed - year_end).days
    if signed <= year_end:
        return Finding(rid, "warn", "fail",
                       f"Audit report date {signed:%d/%m/%Y} is not after the year end {year_end:%d/%m/%Y}. "
                       "Check both dates against the signed report.",
                       REPORT_DATE_SOURCE, False, figures)
    return Finding(rid, "warn", "pass",
                   f"Audit report date {signed:%d/%m/%Y} is after the year end {year_end:%d/%m/%Y}.",
                   REPORT_DATE_SOURCE, False, figures)


# ---------- rule 5: going concern and emphasis of matter ----------

# A heading line, optionally numbered ("1. Emphasis of matter") or with a subtitle ("Emphasis of matter - going concern")
_EOM_HEADING_RE = re.compile(
    r"^[ \t]*(?:\(?\d{1,2}[.)]?[ \t]*|\(?[a-z][.)][ \t]*)?emphasis[ \t]+of[ \t]+matters?(?:[ \t]+paragraph)?"
    r"[ \t]*(?:[:.]?[ \t]*$|[-–—:][ \t]*\S.*$)",
    re.MULTILINE,
)
_GC_RE = re.compile(
    r"material uncertaint(?:y|ies) (?:related|relating|in relation) to (?:the )?(?:\w+['’]s )?going[- ]?concern"
)
_NEGATION_RE = re.compile(r"\b(?:no|not|nor|without|none)\b")
# Whitespace-tolerant: a wrapped or double-spaced heading must still end the scanned text
_REGULATORY_RE = re.compile(r"report\s+on\s+other\s+legal\s+and\s+regulatory\s+requirements")
# Words that only the body of an audit report has; cover and contents pages name the report but have none of them
_REPORT_BODY_RE = re.compile(
    r"we have audited|in our opinion|basis for (?:qualified |adverse )?opinion|disclaimer of opinion"
    r"|basis for disclaimer"
)
_CONTINUED_TITLE_RE = re.compile(r"independent auditor|auditor\S{0,2} report")
_OTHER_STATEMENT_TITLE_RE = re.compile(r"notes to the|^statement of|^statements of")


def _flat(text: str) -> str:
    """Single-spaced lower-case text, so wrapped lines and double spaces do not hide a phrase."""
    return " ".join(text.lower().split())


def _title_lines(text: str, count: int = 4) -> list[str]:
    return [_flat(line) for line in text.splitlines() if line.strip()][:count]


def _is_report_continuation(text: str) -> bool:
    """A following page belongs to the report if it carries the report's name, unless it is titled as notes/statements."""
    titles = _title_lines(text)
    if any(_OTHER_STATEMENT_TITLE_RE.search(t) for t in titles) and not any("auditor" in t for t in titles):
        return False
    return _CONTINUED_TITLE_RE.search(_flat(text)) is not None


def auditor_report_text(pdf_path: str) -> tuple[str, list[int]]:
    """Lower-case text of the auditor's report pages, cut before the regulatory section (its boilerplate is not the opinion).

    Starts at the first page with report-body wording (cover and contents pages only name the report, so a scanned
    report must not be judged on them) and takes the pages that follow while they still carry the report's name.
    Returns ("", []) when no report body has a text layer.
    """
    import pymupdf
    doc = pymupdf.open(pdf_path)
    try:
        texts = [page.get_text("text").lower() for page in doc]
    finally:
        doc.close()

    start = next((i for i, t in enumerate(texts)
                  if "independent auditor" in _flat(t) and _REPORT_BODY_RE.search(_flat(t))), None)
    if start is None:
        return "", []
    parts = [texts[start]]
    pages = [start + 1]
    for i in range(start + 1, len(texts)):
        if _REGULATORY_RE.search("\n".join(parts)) or not _is_report_continuation(texts[i]):
            break
        parts.append(texts[i])
        pages.append(i + 1)
    return _REGULATORY_RE.split("\n".join(parts))[0], pages


def _has_going_concern(flat: str) -> bool:
    """The ISA 570 paragraph, in its common wordings; a negated mention ('no material uncertainty ...') is not one."""
    for m in _GC_RE.finditer(flat):
        clause = re.split(r"[.;:]", flat[:m.start()])[-1]
        if not _NEGATION_RE.search(" ".join(clause.split()[-8:])):
            return True
    return False


def check_report_paragraphs(pdf_path: str | None) -> list[Finding]:
    """Going-concern and emphasis-of-matter paragraphs change how the filing is read; show them when present."""
    gc_id, eom_id = "report.going_concern", "report.emphasis_of_matter"
    if pdf_path is None:
        msg = "not checked: no PDF given."
        return [Finding(gc_id, "info", "not_run", "Going concern paragraph " + msg, REPORT_TEXT_SOURCE, False),
                Finding(eom_id, "info", "not_run", "Emphasis of matter paragraph " + msg, REPORT_TEXT_SOURCE, False)]
    try:
        text, pages = auditor_report_text(pdf_path)
    except Exception as e:  # a damaged or missing file must not stop the other checks
        text, pages = "", []
        figures = {"error": str(e)}
    else:
        figures = {"report_pages": pages}
    if not pages or len(text.strip()) < 50:
        msg = ("not checked: no text layer found for the body of the independent auditor's report (scanned?). "
               "Read the report by hand.")
        return [Finding(gc_id, "info", "not_run", "Going concern paragraph " + msg, REPORT_TEXT_SOURCE, False, dict(figures)),
                Finding(eom_id, "info", "not_run", "Emphasis of matter paragraph " + msg, REPORT_TEXT_SOURCE, False, dict(figures))]

    has_gc = _has_going_concern(_flat(text))
    has_eom = _EOM_HEADING_RE.search(text) is not None
    gc = Finding(gc_id, "info", "fail" if has_gc else "pass",
                 "The auditor's report has a 'Material uncertainty related to going concern' paragraph."
                 if has_gc else "No material uncertainty related to going concern in the auditor's report.",
                 REPORT_TEXT_SOURCE, False, dict(figures, present=has_gc))
    eom = Finding(eom_id, "info", "fail" if has_eom else "pass",
                  "The auditor's report has an 'Emphasis of matter' paragraph."
                  if has_eom else "No emphasis of matter paragraph in the auditor's report.",
                  REPORT_TEXT_SOURCE, False, dict(figures, present=has_eom))
    return [gc, eom]


# ---------- entry point ----------

def evaluate(
    data: "SijilatSubmission",
    equity: "EquityStatement | None",
    pdf_path: str | None,
    today: datetime.date,
) -> list[Finding]:
    """Runs every rule; each returns a Finding (pass, fail or not_run) so nothing is silently skipped."""
    findings = [
        check_violation_68(data),
        check_statutory_reserve(data, equity),
        check_filing_deadline(data, today),
        check_report_dated_after_year_end(data),
    ]
    findings.extend(check_report_paragraphs(pdf_path))
    return findings
