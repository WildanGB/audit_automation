"""
Pre-filing checks for an annual report, run after extraction and before the browser is touched.

1. Cross-check against the PDF's own equity statement and cash flow (reconcile.py). These pages have a text
   layer even when the balance sheet and P&L are scanned, so they are an independent second reading.
2. MOIC / Commercial Companies Law rule warnings (rules.py).

Nothing here stops the filing. The app fills in its best reading and every doubt goes on the review
checklist (review.py) in plain words, with the Sijilat page to look at. A person reviews every filing on
Sijilat's review page before clicking SUBMIT anyway.
"""
import datetime

import reconcile
import review
import rules
import runlog
from findings import Finding

money = review.money

ROLE_NAMES = {
    "soce.equity.share_capital": "Share capital",
    "soce.equity.statutory_reserve": "Statutory reserve",
    "soce.equity.retained_earnings": "Retained earnings / accumulated losses",
    "soce.equity.current_account": "Partners' / shareholder's current account",
    "soce.total_equity": "Total equity",
}


def run_all(data, pdf_path: str, today: datetime.date | None = None) -> list[Finding]:
    equity = reconcile.read_equity_statement(pdf_path)
    cash_flow = reconcile.read_cash_flow(pdf_path)
    return (
        reconcile.soce_findings(equity, cash_flow, data)
        + reconcile.cash_flow_findings(cash_flow, data)
        + rules.evaluate(data, equity, pdf_path, today or datetime.date.today())
    )


def _page_of(f: Finding) -> str:
    """'PDF page 9, statement of changes in equity' -> 'page 9'."""
    if f.source.startswith("PDF page "):
        return "page " + f.source.split(",")[0].replace("PDF page ", "")
    return "the signed report"


def _tolerance() -> float:
    from sem_map import TOLERANCE  # imported here: sem_map imports this module inside its functions
    return TOLERANCE


def statement_profit(pdf_path: str | None) -> tuple[float, str] | None:
    """
    The year's profit as the report's own text statements give it, with where it was read (for the checklist),
    or None when neither can be read or the two disagree with each other. A total comprehensive income row
    is not used: other comprehensive income would make it differ from the profit.
    """
    if not pdf_path:
        return None
    found: list[tuple[float, str]] = []
    equity = reconcile.read_equity_statement(pdf_path)
    if equity is not None and equity.profit is not None and "comprehensive" not in (equity.profit_label or ""):
        found.append((equity.profit, f"the statement of changes in equity (page {equity.page})"))
    cash_flow = reconcile.read_cash_flow(pdf_path)
    if cash_flow is not None and cash_flow.profit is not None:
        found.append((cash_flow.profit, f"the cash flow statement (page {cash_flow.page})"))
    if not found:
        return None
    if any(abs(value - found[0][0]) > _tolerance() for value, _ in found):
        return None
    return found[0][0], " and ".join(where for _, where in found)


def trusted_profit(data, pdf_path: str | None) -> float:
    """
    One profit figure for every check and message: the report's equity statement or cash flow when readable
    as text, otherwise the AI's reading of the printed profit. Using one figure everywhere keeps the checklist
    from contradicting itself when the printed profit is misread but the income and expense lines are right.
    """
    found = statement_profit(pdf_path)
    return found[0] if found else data.reported_net_profit


def profit_problem(data, pdf_path: str | None) -> str | None:
    """
    The one checklist item about the profit, or None when it adds up. figure_problems and to_review both use
    this text, so the item appears once (review.add ignores an exact duplicate).
    """
    from sem_map import net_profit

    tol = _tolerance()
    lines = net_profit(data.income_statement_items)
    printed = data.reported_net_profit
    found = statement_profit(pdf_path)
    if found is None:
        if abs(lines - printed) <= tol:
            return None
        return (f"The income and expense lines the app read give a profit of {money(lines)}, but the report "
                f"prints {money(printed)}. Compare each line with the signed report.")
    profit, where = found
    if abs(lines - profit) <= tol:
        if abs(printed - profit) <= tol:
            return None
        return (f"Profit for the year: the income and expense lines the app read give {money(lines)}, which "
                f"agrees with {where}. The app's reading of the printed profit ({money(printed)}) looks wrong, so "
                "the lines need no change. Check the profit for the year Sijilat shows against the signed report.")
    return (f"Profit for the year: the income and expense lines the app read give {money(lines)}, but {where} "
            f"show{'s' if ' and ' not in where else ''} {money(profit)}. Compare each income and expense line with "
            "the signed report.")


def _soce_not_run_reason(f: Finding) -> str:
    """Why an equity-statement check could not be done, in plain words (from reconcile's message)."""
    page = _page_of(f)
    if "header could not be read" in f.message:
        return f"a column heading in the report's statement of changes in equity ({page}) could not be read"
    if "columns read as this line" in f.message:
        return f"the report's statement of changes in equity ({page}) has more than one column that could be this line"
    return f"the app could not read this line's figure in the report's statement of changes in equity ({page})"


def _soce_not_run_items(findings: list[Finding]) -> None:
    """One item per equity-statement check that could not be done, naming the line and the real reason."""
    soce = [f for f in findings if f.id.startswith("soce.") and f.status == "not_run"]
    if not soce:
        return
    if any("not found as text" in f.source for f in soce):
        review.add(review.BALANCE_SHEET,
                   "The app could not find the report's statement of changes in equity as text (it may be "
                   "scanned), so it could not double-check the equity lines and profit. Compare them with the "
                   "signed report.")
        return
    passed = {f.id for f in findings if f.status == "pass"}
    for f in soce:
        if f.id == "soce.net_profit":
            if "cashflow.net_profit" not in passed:  # the cash flow did not confirm the profit either
                review.add(review.INCOME,
                           f"Profit for the year: the app could not read the profit in the report's statement of "
                           f"changes in equity ({_page_of(f)}). Compare the profit with the signed report.")
            continue
        name = ROLE_NAMES.get(f.id, f.id)
        review.add(review.BALANCE_SHEET,
                   f"{name}: {_soce_not_run_reason(f)}, so the app could not double-check this line (it entered "
                   f"{money(f.figures.get('extracted'))}). Compare it with the signed report.")


def _cash_flow_not_run_item(findings: list[Finding]) -> None:
    f = next((f for f in findings if f.id == "cashflow.net_profit" and f.status == "not_run"), None)
    if f is None or any(g.id == "soce.net_profit" and g.status == "pass" for g in findings):
        return
    if "not found as text" in f.source:
        why = "could not find the report's cash flow statement as text (it may be scanned)"
    else:
        why = f"could not read the profit line in the report's cash flow statement ({_page_of(f)})"
    review.add(review.INCOME, f"The app {why}, so it could not double-check the profit. Compare the profit with "
                              "the signed report.")


def _rule_not_run_item(f: Finding) -> tuple[str, str] | None:
    """
    A rules.py check that could not run, as (page, text) when it asks a person to look at something.
    Not doubts, so left out: no PDF given, a foreign branch, and the reserve check skipped because the profit
    disagrees with the equity statement (the profit item already covers that).
    """
    fig = f.figures
    if f.id == "moic.violation_68":
        capital, tol = fig.get("capital"), _tolerance()
        if capital is not None and capital < -tol:
            return (review.BALANCE_SHEET,
                    f"Share capital was read as {money(capital)}, a negative figure, and was entered that way. "
                    "Check the sign against the signed report.")
        if capital is None or capital <= tol:
            return (review.NOTE,
                    "The app found no share capital on the balance sheet, so it could not check MOIC violation 68 "
                    "(losses above half the capital). If the company has share capital, check that row.")
        return (review.NOTE,
                f"The 'Others' equity row is negative ({money(fig.get('others_equity'))}). If it is accumulated "
                "losses or withdrawals, MOIC may add violation 68 (losses above half the capital). Check what the "
                "row is; nothing to change on this form.")
    if f.id == "ccl.statutory_reserve":
        if "branch" in f.message or ("soce_profit" in fig and "capital" not in fig):
            return None
        if "capital" in fig and "balance_sheet_reserve" not in fig:
            return None  # no share capital: the violation 68 item already says so
        if "soce_transfer" in fig and "reserve_open" not in fig:
            return (review.NOTE,
                    f"The statement of changes in equity shows the transfer to the statutory reserve as negative "
                    f"({money(fig.get('soce_transfer'))}), so the app could not check the 10% reserve rule. Check "
                    "the sign in the report.")
        if fig.get("reserve_open") is None:
            return (review.NOTE,
                    "The app could not read the opening statutory reserve, so it could not check that 10% of the "
                    "profit went to the statutory reserve. Check the transfer by hand.")
        return (review.NOTE,
                f"The statutory reserve went down this year ({money(fig.get('reserve_open'))} to "
                f"{money(fig.get('reserve_close'))}), so the app could not check the 10% reserve rule. Check the "
                "statement of changes in equity.")
    if f.id == "report.dated_after_year_end":
        return (review.DETAILS,
                f"The year end date ('{fig.get('financial_year_end_date')}') or the audit report date "
                f"('{fig.get('audit_report_date')}') is not a valid date. Check both on the Annual Report Details "
                "page against the signed report.")
    if f.id in ("report.going_concern", "report.emphasis_of_matter") and fig:
        return (review.NOTE,
                "The auditor's report has no readable text (it may be scanned), so the app could not look for a "
                "going concern or emphasis of matter paragraph. Read the auditor's report.")
    return None


def to_review(findings: list[Finding], data=None, pdf_path: str | None = None) -> None:
    """
    Turns findings into plain-language checklist items (one per thing to look at).
    With the extraction (data) and the PDF, the profit item is judged against the same trusted profit as
    sem_map.figure_problems, so the two never contradict each other.
    """
    failed = {f.id: f for f in findings if f.status == "fail"}

    # Profit: one item even when both the equity statement and the cash flow disagree
    profit = [failed[i] for i in ("soce.net_profit", "cashflow.net_profit") if i in failed]
    trusted = data is not None and statement_profit(pdf_path) is not None
    if trusted:
        text = profit_problem(data, pdf_path)
        if text:
            review.add(review.INCOME, text)
    elif profit:
        f = profit[0]
        where = " and ".join(
            ("the statement of changes in equity" if p.id.startswith("soce") else "the cash flow statement")
            + f" ({_page_of(p)})" for p in profit)
        review.add(review.INCOME,
                   f"Profit for the year: the app read the report's profit as {money(f.figures.get('extracted'))}, "
                   f"but {where} show{'s' if len(profit) == 1 else ''} {money(f.figures.get('pdf'))}. Check the "
                   "profit and the income and expense lines against the signed report.")

    for fid, name in ROLE_NAMES.items():
        f = failed.get(fid)
        if not f:
            continue
        if f.figures.get("pdf") is None:
            review.add(review.BALANCE_SHEET,
                       f"{name}: the app entered {money(f.figures.get('extracted'))}, but the report's statement of "
                       f"changes in equity ({_page_of(f)}) has no matching column. Check this line.")
        else:
            review.add(review.BALANCE_SHEET,
                       f"{name}: the app entered {money(f.figures.get('extracted'))}, but the report's statement of "
                       f"changes in equity ({_page_of(f)}) shows {money(f.figures.get('pdf'))}.")

    f = failed.get("cashflow.closing_cash")
    if f:
        review.add(review.BALANCE_SHEET,
                   f"Cash: the app entered {money(f.figures.get('extracted'))}, but the cash flow statement "
                   f"({_page_of(f)}) ends with {money(f.figures.get('pdf'))}. Overdrafts or deposits can explain a "
                   "difference; check the cash note.")

    _soce_not_run_items(findings)
    _cash_flow_not_run_item(findings)
    for f in findings:
        if f.status == "not_run" and not (f.id.startswith("soce.") or f.id.startswith("cashflow.")):
            item = _rule_not_run_item(f)
            if item:
                review.add(*item)

    notes = {
        "moic.violation_68": "Equity is below half of the share capital (or losses and withdrawals exceed half). "
                             "MOIC may add violation 68 after its review, and the client may need to act (for "
                             "example a capital increase). Nothing to change on this form.",
        "ccl.statutory_reserve": "The transfer to the statutory reserve looks lower than the 10% of profit the "
                                 "Commercial Companies Law asks for. Raise it with the engagement team; nothing to "
                                 "change on this form.",
        "report.dated_after_year_end": "The audit report date is not after the financial year end. Check the dates "
                                       "in the report.",
        "report.going_concern": "The auditor's report has a going concern paragraph.",
        "report.emphasis_of_matter": "The auditor's report has an emphasis of matter paragraph.",
    }
    for fid, f in failed.items():
        if fid in notes:
            review.add(review.NOTE, notes[fid])
        elif fid == "moic.filing_deadline":
            due = f.figures.get("due_date", "")
            review.add(review.NOTE, f"This filing is late: it was due on {due} (six months after the year end), "
                                    "unless a postponement was approved.")
        elif not (fid.startswith("soce.") or fid.startswith("cashflow.")):
            review.add(review.NOTE, f.message)


def run(data, pdf_path: str, today: datetime.date | None = None) -> list[Finding]:
    """Runs every check, logs it, and puts anything doubtful on the review checklist. Never raises on a doubt."""
    findings = run_all(data, pdf_path, today)
    log = runlog.current()
    print("\n=== CHECKS AGAINST THE REPORT ===")
    for f in findings:
        print(f"  {f.id}: {f.line()}")
        if log:
            log.event("finding", id=f.id, severity=f.severity, status=f.status, verified=f.verified, source=f.source)
    to_review(findings, data, pdf_path)
    return findings
