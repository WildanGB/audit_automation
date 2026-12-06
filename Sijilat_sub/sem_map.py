import os
import re
import sys
import json
import time
import hashlib
import difflib
from typing import Literal
import pymupdf
from pydantic import BaseModel, Field
from dotenv import load_dotenv
from google import genai
from google.genai import types
from google.genai.errors import APIError
import appdirs_local
import messages
import review

def get_base_dir() -> str:
    return appdirs_local.program_dir()


BASE_DIR = get_base_dir()
# Everything the app stores lives in the program folder's "data" folder (appdirs_local). Nothing is created
# or copied when this module is imported, so a read-only folder cannot crash the app before its window opens.
CACHE_VERSION = 3  # raise this whenever the extracted fields or their checks change
UPLOAD_LIMIT_BYTES = int(1.95 * 1024 * 1024)  # Sijilat's cap is 2 MB
TOLERANCE = 0.05
CANDIDATE_MODELS = ["gemini-2.5-flash", "gemini-3.5-flash-lite"]


def __getattr__(name: str):
    """Old callers read sem_map.CACHE_DIR; it is worked out on first use so importing creates no folder."""
    if name == "CACHE_DIR":
        return appdirs_local.cache_dir()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def env_file() -> str:
    """The only .env the app reads: the one in the program folder, never one in a parent or working folder."""
    return os.path.join(appdirs_local.program_dir(), ".env")


def load_env() -> None:
    """Loads <program folder>/.env if it is there; values already set in the environment win."""
    path = env_file()
    if os.path.isfile(path):
        load_dotenv(path)


load_env()


def gemini_key() -> str:
    """The AI reading key; raises a plain message naming the one file it must be put in when it is missing."""
    load_env()  # read again, so a key added while the app is open is picked up
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    print(f"[SETUP] No AI reading key. Add a line GEMINI_API_KEY=<key> to {env_file()}")
    raise messages.UserMessage(
        "The app's AI reading key is missing, so it cannot read this document.\n\n"
        f"Ask whoever installed the app to put the key in this file:\n{env_file()}\n\n"
        "Then press 'Start filing' again.")

BalanceSheetSection = Literal[
    "Non-Current Assets",
    "Current Assets",
    "Equity",
    "Non-Current Liabilities",
    "Current Liabilities",
]

PnLSection = Literal[
    "Income Statement - Income",
    "Income Statement - Expenses",
]

SIJILAT_BS_LABELS = {
    "Non-Current Assets": [
        "Property, Plant and Equipment", "Land", "Building", "Plant & Machinery",
        "Vehicles & Equipment", "Capital Work in Progress", "Investment Property",
        "Intangible Assets", "Goodwill", "Development Costs", "Patents",
        "Investment In Associated", "Other Investments", "Deferred Tax Assets",
        "Biological Assets", "Investment", "Investment in capital protected funds", "others"
    ],
    "Current Assets": [
        "Investmnets", "Inventories", "Raw Materials", "Work in Progress", "Finished Goods",
        "Assets Held For Sale", "Available-For-Sale-Investment",
        "Construction Contract Work In Progress", "Income Tax Receivable",
        "Trade Receivable-Current", "Prepayments",
        "Due from Customers on Construction Contracts",
        "Receivables from Associated undertakings", "Other Receivable",
        "Available-For-Investment", "Trading Investment", "Cash And Cash Equivalents",
        "Account Recivables", "Advance/Prepayment/and Other Recivables",
        "Amount Due From Related Parties", "Short Term Bank Deposits",
        "Bank balance and cash", "Amount Due From Distrubutors", "others"
    ],
    "Equity": [
        "Share / Issued Capital", "Share Premium", "Statutory Reserve",
        "Accumelative change in fair value", "Proposed appropriation",
        "Exchange gain on consideration", "Training fund", "Capital Reserve",
        "General reserve", "Subordinated loans from shareholders",
        "Accumelated losses or deficit/Retained Earnings",
        "proposed directors remuneration", "Unappropriated profits",
        "Emergency Reserve", "General Reserve", "Treasury Shares",
        "Fair Value And Other Reserves", "Minority Interest",
        "Partners Current Account", "Others"
    ],
    "Non-Current Liabilities": [
        "Non-current portion of fianance lease", "Advance from parent company",
        "Trade payables", "Term loans", "Interest-Bearing Loans And Borrowings",
        "Provision for employees benefit", "Payables to shareholders",
        "Subordinated loans", "Employee Benefits", "Amount Due Related Parties",
        "Provisions", "Deferred Tax Liabilities", "Non Current Portion of Term Loan",
        "Bank Borrowings", "Loan from Ultimate Parent Ltd", "Convertible Bond",
        "Finance Lease Liabilities", "Loans from Shareholders", "Deferred Income", "Others"
    ],
    "Current Liabilities": [
        "Bank Overdraft", "Current portion of term loans", "Short term loans",
        "Deferred income", "Accout payables and accruals", "Foregin suppliers",
        "Amount due to affiliates", "Accrued expenses", "Direct current account",
        "Accrued expenses and other payables", "Interest-Bearing Loans And Borrowings",
        "Current Portion of Term Loan", "Trade Payable",
        "Amounts Due to Associated Undertakings", "Social Security and Other Taxes",
        "Accrued Expenses", "Provisions", "Current Tax Liabilities", "Borrowings",
        "Bank Borrowing- Current", "Debentures- Current",
        "Finance Lease Liabilities- Current", "Others"
    ],
}

SIJILAT_PNL_LABELS = {
    "Income Statement - Income": [
        "Sales / Revenue",
        "Gain/Loss on disposal of P, P & Equip",
        "Investment Income",
        "unrealised gain on avaliable for sale investment",
        "Interest Income",
        "Rental Income",
        "Gain/Loss on disposal of available for sale Investment",
        "Share Profit/loss from investment in an Associates",
        "Gain/loss in Changes in fair value of Investment Property",
        "Foreigne exchange income/loss",
        "Other",
    ],
    "Income Statement - Expenses": [
        "Cost of Sales",
        "Depreciation on Proparty, Plant & Equipment",
        "Impairment of P, P & Equip",
        "Amortization of Intangible Assets",
        "Impairment of Goodwill",
        "Distribution Costs",
        "Operating Lease Rentals Payable",
        "Adminstrative Expenses",
        "Staff Costs",
        "Termination Benefits",
        "Social Securtity Costs",
        "Restructuring Costs",
        "Professional Fees",
        "provision for bad and doubtful debt",
        "provision for bad and doubful debt written back",
        "pre incorporation expenses",
        "marketing and promotional expenses",
        "verhead Expenses",
        "Interest Expense",
        "Other",
    ],
}


class BSLineItem(BaseModel):
    section: BalanceSheetSection
    sijilat_label: str = Field(description="Exact matching label from SIJILAT_BS_LABELS for this section.")
    amount: float = Field(
        description="Numeric BHD value for the latest financial year. Convert parentheses like (1,695) to negative -1695.0."
    )


class PnLLineItem(BaseModel):
    section: PnLSection
    sijilat_label: str = Field(description="Exact matching label from SIJILAT_PNL_LABELS for this section.")
    amount: float = Field(
        description="Positive numeric BHD amount for both revenue and standard expenses."
    )



class SijilatSubmission(BaseModel):
    company_name: str = Field(description="Full legal name of the company.")
    cr_number: str = Field(description="Commercial registration number strictly WITHOUT '-1' suffix (e.g. '123456').")
    financial_year: str = Field(description="4-digit year of the latest reporting period, e.g. '2025'.")
    financial_year_end_date: str = Field(description="Period end date in DD/MM/YYYY format, e.g. '31/12/2025'.")
    audit_report_date: str = Field(description="Date the Independent Auditor's Report was signed, in DD/MM/YYYY format.")
    currency: Literal["Bahrain Dinar", "US Dollar", "Saudi Riyal", "UAE Dirham", "Euro"] = Field(
        description="Reporting currency of the financial statements ('Bahrain Dinar' for BD/BHD, 'US Dollar' for USD/$)."
    )
    auditor_opinion: Literal["Unqualified", "Qualified", "Adverse", "Disclaimer"] = Field(
        description=(
            "Opinion type strictly from the main Opinion section at the start of the Independent Auditor's Report: "
            "'Unqualified' if clean/unmodified (INCLUDING reports with Going Concern or Emphasis of Matter paragraphs); "
            "'Qualified' ONLY if the main Opinion heading/paragraph explicitly says 'Qualified opinion'; "
            "'Disclaimer' ONLY if it says 'Disclaimer of opinion' or 'unable to form an audit opinion'; "
            "'Adverse' ONLY if it says 'Adverse opinion'. "
            "IGNORE any mention of 'Basis for qualified opinion' inside the later 'Report on other legal and regulatory requirements' section."
        )
    )
    balance_sheet_items: list[BSLineItem] = Field(
        description="ONLY non-zero line items from the Statement of Financial Position (exclude subtotals and totals)."
    )
    income_statement_items: list[PnLLineItem] = Field(
        description="ONLY non-zero revenue and expense line items from the Statement of Profit or Loss (exclude subtotals/net profit totals)."
    )
    reported_total_assets: float = Field(description="Total assets figure stated on the Statement of Financial Position.")
    reported_total_equity_and_liabilities: float = Field(
        description="Total equity and liabilities figure stated on the Statement of Financial Position."
    )
    reported_net_profit: float = Field(
        description=(
            "Net profit or loss for the latest year exactly as printed on the Statement of Profit or Loss, "
            "BEFORE other comprehensive income. A loss is negative."
        )
    )


def build_prompt_payload(pdf_path: str, prompt_text: str) -> list:
    """
    Slices ONLY:
      1. Information about the Company (CR, company name)
      2. Auditor's Opinion first page + signature/date page
      3. Statement of Financial Position & Statement of Profit or Loss (digital OR scanned images)
    Explicitly ignores TOC, Changes in Equity, Cash Flows, and Notes pages.
    """
    if not os.path.isfile(pdf_path):
        raise FileNotFoundError(f"Audit PDF not found: {pdf_path}")

    # The smaller upload copy is made only at the upload step: reading the figures never depends on it.
    doc = pymupdf.open(pdf_path)
    total_pages = len(doc)

    info_triggers = ("commercial registration", "information about the company", "registered office")
    opinion_triggers = ("independent auditor", "in our opinion", "basis for qualified", "basis for adverse", "disclaimer of opinion")

    info_pages: set[int] = set()
    opinion_pages: list[int] = []
    digital_fs_pages: set[int] = set()

    for idx in range(total_pages):
        text_lower = doc[idx].get_text("text").lower()

        # Never exclude Independent Auditor's Report pages; only check the page header for TOC/Equity/Cash Flows/Notes
        header_lower = text_lower[:350]
        is_auditor_page = "independent auditor" in text_lower
        is_excluded = (not is_auditor_page) and (
            "contents" in header_lower
            or "table of" in header_lower
            or "notes to the financial statements" in header_lower
            or "statement of changes in equity" in header_lower
            or "statement of cash flows" in header_lower
        )
        if is_excluded:
            continue

        if any(kw in text_lower for kw in info_triggers):
            info_pages.add(idx)

        if any(kw in text_lower for kw in opinion_triggers):
            opinion_pages.append(idx)

        # Strict primary-statement check for digital BS and P&L pages
        is_digital_bs = "statement of financial position" in text_lower and "total assets" in text_lower
        is_digital_pnl = ("profit or loss" in text_lower or "statement of income" in text_lower) and (
            "revenue" in text_lower or "gross profit" in text_lower
        )
        if is_digital_bs or is_digital_pnl:
            digital_fs_pages.add(idx)

    selected_indices: set[int] = set(info_pages)

    last_opinion_idx: int | None = None
    if opinion_pages:
        selected_indices.add(opinion_pages[0])
        last_opinion_idx = opinion_pages[-1]
        selected_indices.add(last_opinion_idx)

    if digital_fs_pages:
        selected_indices.update(digital_fs_pages)

    # Always scan forward from the end of the Auditor's Opinion for scanned signature + signed BS/P&L pages
    if len(digital_fs_pages) < 3:
        scan_start = (last_opinion_idx + 1) if last_opinion_idx is not None else 2
        scanned_after_opinion = [
            idx for idx in range(scan_start, min(total_pages, scan_start + 6))
            if len(doc[idx].get_text("text").strip()) < 150
        ]
        selected_indices.update(scanned_after_opinion[:4])

    # Fallback if the entire PDF is scanned from cover to end
    if len(selected_indices) < 3:
        selected_indices.update(range(1, min(12, total_pages)))

    ordered_pages = sorted(selected_indices)[:7]
    contents: list = [prompt_text]
    text_pages, image_pages = [], []

    for p_idx in ordered_pages:
        page_text = doc[p_idx].get_text("text").strip()
        if len(page_text) >= 150:
            text_pages.append(p_idx + 1)
            contents.append(f"=== PAGE {p_idx + 1} (TEXT) ===\n{page_text}")
        else:
            image_pages.append(p_idx + 1)
            pix = doc[p_idx].get_pixmap(dpi=300, colorspace=pymupdf.csGRAY)
            contents.append(f"=== PAGE {p_idx + 1} (SCANNED IMAGE) ===")
            contents.append(types.Part.from_bytes(data=pix.tobytes("png"), mime_type="image/png"))

    doc.close()
    print(f"[PDF SLICER] Pages 1-indexed -> Text: {text_pages} | Scanned Images: {image_pages}")
    return contents

def normalize_labels(data: SijilatSubmission, guesses: list | None = None) -> SijilatSubmission:
    """
    Snaps labels to exact Sijilat spellings and merges duplicate (section, label) rows.
    Every label that is not an exact match is added to `guesses` as [Sijilat page, what to check].
    """
    guesses = [] if guesses is None else guesses

    def snap(item, allowed: list[str]) -> None:
        exact = [lbl for lbl in allowed if lbl.lower() == item.sijilat_label.lower()]
        if exact:
            item.sijilat_label = exact[0]
            return
        close = difflib.get_close_matches(item.sijilat_label, allowed, n=1, cutoff=0.6)
        if not close:  # no similar row: the section's catch-all row, as the prompt asks for
            close = [lbl for lbl in allowed if lbl.lower() in ("others", "other")]
        if not close:
            raise ValueError(f"'{item.sijilat_label}' is not a Sijilat label in section '{item.section}'.")
        page = review.INCOME if item.section.startswith("Income Statement") else review.BALANCE_SHEET
        guesses.append([page, f"The report line read as '{item.sijilat_label}' ({review.money(item.amount)}) was "
                              f"entered in the closest Sijilat row, '{close[0]}'. Check it belongs there."])
        item.sijilat_label = close[0]

    merged_bs: dict[tuple[str, str], BSLineItem] = {}
    for item in data.balance_sheet_items:
        snap(item, SIJILAT_BS_LABELS[item.section])

        key = (item.section, item.sijilat_label)
        if key in merged_bs:
            merged_bs[key].amount = round(merged_bs[key].amount + item.amount, 2)
        else:
            merged_bs[key] = item
    data.balance_sheet_items = list(merged_bs.values())

    merged_pnl: dict[tuple[str, str], PnLLineItem] = {}
    for item in data.income_statement_items:
        snap(item, SIJILAT_PNL_LABELS[item.section])

        key = (item.section, item.sijilat_label)
        if key in merged_pnl:
            merged_pnl[key].amount = round(merged_pnl[key].amount + item.amount, 2)
        else:
            merged_pnl[key] = item
    data.income_statement_items = list(merged_pnl.values())

    data.cr_number = data.cr_number.split("-")[0].strip()
    return data


def file_digest(pdf_path: str) -> str:
    """Identifies a file by its content, so two clients' files with the same name never share a cache entry."""
    sha = hashlib.sha256()
    with open(pdf_path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            sha.update(chunk)
    return sha.hexdigest()[:32]


def compress_pdf_under_2mb(pdf_path: str, out_path: str) -> str:
    """Writes a compressed copy under Sijilat's 2 MB cap to out_path, or raises if that is not possible."""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp_path = out_path + ".tmp"
    src = pymupdf.open(pdf_path)
    try:
        for dpi in (110, 90, 72):
            out = pymupdf.open()
            for page in src:
                pix = page.get_pixmap(dpi=dpi)
                img_page = out.new_page(width=page.rect.width, height=page.rect.height)
                img_page.insert_image(page.rect, stream=pix.tobytes("jpeg", jpg_quality=70))
            out.save(tmp_path, garbage=4, deflate=True)
            out.close()
            if os.path.getsize(tmp_path) <= UPLOAD_LIMIT_BYTES:
                break
        else:
            os.remove(tmp_path)
            raise RuntimeError(f"Could not compress {os.path.basename(pdf_path)} below Sijilat's 2 MB limit.")
    finally:
        src.close()
    os.replace(tmp_path, out_path)
    print(f"[COMPRESS] Ready for Sijilat upload ({os.path.getsize(out_path) / (1024 * 1024):.2f} MB): {out_path}")
    return out_path


def validate_balance(data: SijilatSubmission) -> None:
    if not data.balance_sheet_items:
        raise ValueError(
            "Extraction returned 0 Balance Sheet items. Check that the sliced pages include the Statement of Financial Position."
        )

    assets = round(sum(x.amount for x in data.balance_sheet_items if "Assets" in x.section), 2)
    eq_liab = round(sum(
        x.amount for x in data.balance_sheet_items if x.section in ("Equity", "Non-Current Liabilities", "Current Liabilities")
    ), 2)

    if abs(assets - eq_liab) > TOLERANCE:
        raise ValueError(
            f"Extracted Balance Sheet does not balance! Mapped Assets={assets} vs Equity+Liabilities={eq_liab}\n"
            f"Items: {[i.model_dump() for i in data.balance_sheet_items]}"
        )
    if abs(assets - data.reported_total_assets) > TOLERANCE:
        raise ValueError(
            f"Mapped Assets ({assets}) do not match PDF Total Assets ({data.reported_total_assets})."
        )
    if abs(eq_liab - data.reported_total_equity_and_liabilities) > TOLERANCE:
        raise ValueError(
            f"Mapped Equity+Liabilities ({eq_liab}) do not match PDF Total Equity and Liabilities "
            f"({data.reported_total_equity_and_liabilities})."
        )
    print(f"[OK] Balanced: Total Assets ({assets}) == Total Equity & Liabilities ({eq_liab})")


def net_profit(items: list[PnLLineItem]) -> float:
    income = sum(x.amount for x in items if x.section == "Income Statement - Income")
    expenses = sum(x.amount for x in items if x.section == "Income Statement - Expenses")
    return round(income - expenses, 2)


def validate_income_statement(data: SijilatSubmission) -> None:
    mapped = net_profit(data.income_statement_items)
    if abs(mapped - data.reported_net_profit) > TOLERANCE:
        raise ValueError(
            f"Income statement does not add up: mapped income minus expenses = {mapped}, "
            f"but the PDF's net profit/(loss) is {data.reported_net_profit}.\n"
            f"Items: {[i.model_dump() for i in data.income_statement_items]}"
        )
    print(f"[OK] Income statement adds up to net profit/(loss) {mapped}")


def validate_submission(data: SijilatSubmission, pdf_path: str | None = None) -> None:
    """
    Arithmetic checks, plus (with pdf_path) the block checks against the PDF's own equity statement and
    cash flow. Those catch a misread that still balances (e.g. profit and a current account off by the
    same amount). A failure raises ValueError, so the extraction is retried with the reason.
    """
    validate_balance(data)
    validate_income_statement(data)
    if pdf_path is not None:
        import reconcile  # imported here: reconcile imports sem_map

        failed = [f.line() for f in reconcile.cross_check(data, pdf_path) if f.blocks]
        if failed:
            raise ValueError(
                "Extracted figures disagree with the report's statement of changes in equity / cash flows:\n"
                + "\n".join(failed)
            )


def balance_sheet_problem(data: SijilatSubmission) -> str | None:
    """
    At most one plain-words item for the balance sheet, naming the side that disagrees with the report's printed
    total and by how much. One misread line must not look like two or three separate problems on the checklist.
    """
    money = review.money
    if not data.balance_sheet_items:
        return ("The app could not read any balance sheet figures from the report. "
                "Enter the balance sheet from the signed report.")
    assets = round(sum(x.amount for x in data.balance_sheet_items if "Assets" in x.section), 2)
    eq_liab = round(sum(
        x.amount for x in data.balance_sheet_items if x.section in ("Equity", "Non-Current Liabilities", "Current Liabilities")
    ), 2)
    printed_assets, printed_eq = data.reported_total_assets, data.reported_total_equity_and_liabilities
    assets_off = abs(assets - printed_assets) > TOLERANCE
    eq_off = abs(eq_liab - printed_eq) > TOLERANCE
    if assets_off and eq_off:
        return (f"Neither side of the balance sheet matches the report: the asset lines the app read add up to "
                f"{money(assets)} against printed total assets of {money(printed_assets)}, and the equity and "
                f"liability lines add up to {money(eq_liab)} against a printed {money(printed_eq)}. Compare each "
                "line with the signed report.")
    if assets_off:
        return (f"The asset lines the app read add up to {money(assets)}, but the report prints total assets of "
                f"{money(printed_assets)} (a difference of {money(abs(assets - printed_assets))}). Compare each "
                "asset line with the signed report.")
    if eq_off:
        return (f"The equity and liability lines the app read add up to {money(eq_liab)}, but the report prints "
                f"{money(printed_eq)} (a difference of {money(abs(eq_liab - printed_eq))}). Compare each equity "
                "and liability line with the signed report.")
    if abs(assets - eq_liab) > TOLERANCE:
        return (f"The figures the app read do not balance: total assets {money(assets)}, equity plus "
                f"liabilities {money(eq_liab)}. Compare each line with the signed report.")
    return None


def figure_problems(data: SijilatSubmission, pdf_path: str | None = None) -> list[tuple[str, str]]:
    """
    The arithmetic checks in plain words, as (Sijilat page, what to check). Empty when everything adds up.
    Used for the review checklist when the figures still disagree after the extraction has been retried.
    Both checks always run. With pdf_path the profit is judged against the report's own equity statement and
    cash flow (checks.trusted_profit), so this list and checks.to_review never contradict each other.
    """
    import checks  # imported here: checks imports reconcile, which reads sem_map.TOLERANCE

    problems = []
    bs = balance_sheet_problem(data)
    if bs:
        problems.append((review.BALANCE_SHEET, bs))
    profit = checks.profit_problem(data, pdf_path)
    if profit:
        problems.append((review.INCOME, profit))
    return problems


def get_cache_path(pdf_path: str) -> str:
    return os.path.join(appdirs_local.cache_dir(), f"{file_digest(pdf_path)}_v{CACHE_VERSION}.json")


def save_cache(cache_file: str, data: BaseModel) -> None:
    tmp_path = cache_file + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(data.model_dump_json(indent=2))
    os.replace(tmp_path, cache_file)


def save_extraction(cache_file: str, data: SijilatSubmission, guesses: list, checked: bool = False) -> None:
    """
    Saves the extraction with the row guesses made for it, so a later run can list them for review too.
    `checked` says whether it passed every check: only a checked reading is reused without asking Gemini again.
    """
    tmp_path = cache_file + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump({"submission": data.model_dump(), "guesses": guesses, "checked": bool(checked)}, f, indent=2)
    os.replace(tmp_path, cache_file)


def load_extraction(cache_file: str) -> tuple[SijilatSubmission, list, bool | None] | None:
    """(reading, guesses, checked); checked is None for a file saved before the flag existed."""
    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            saved = json.load(f)
        checked = saved.get("checked")
        return (SijilatSubmission.model_validate(saved["submission"]), list(saved.get("guesses", [])),
                None if checked is None else bool(checked))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        print(f"[CACHE] Ignoring an unreadable saved extraction: {e}")
        return None


def get_ready_upload_pdf(pdf_path: str) -> str:
    """Returns the original PDF if small enough, otherwise a compressed copy made from exactly this file's content."""
    size = os.path.getsize(pdf_path)
    if size <= UPLOAD_LIMIT_BYTES:
        return os.path.abspath(pdf_path)

    # One folder per file content; the file keeps its own name for Sijilat
    out_path = os.path.join(appdirs_local.cache_dir(), "upload", file_digest(pdf_path), os.path.basename(pdf_path))
    if os.path.isfile(out_path) and os.path.getsize(out_path) <= UPLOAD_LIMIT_BYTES:
        return out_path

    print(f"[COMPRESS] Original PDF is {size / (1024 * 1024):.2f} MB (Sijilat limit 2 MB). Compressing...")
    return compress_pdf_under_2mb(pdf_path, out_path)


# A heading is a line on its own, e.g. 'Our opinion', 'Qualified opinion', 'Disclaimer of opinion'
_OPINION_HEADING_RE = re.compile(
    r"^[ \t]*(?:our[ \t]+)?(qualified[ \t]+opinion|adverse[ \t]+opinion|disclaimer[ \t]+of[ \t]+opinion|"
    r"unqualified[ \t]+opinion|unmodified[ \t]+opinion|opinion)[ \t]*$",
    re.MULTILINE,
)


def _classify_opinion_page(text: str) -> set[str]:
    """Opinion types announced by a heading that is followed by the auditor's own opinion wording (lower-case text)."""
    text = text.split("report on other legal and regulatory requirements")[0]
    found: set[str] = set()
    for m in _OPINION_HEADING_RE.finditer(text):
        body = " ".join(text[m.end(): m.end() + 2500].split())
        if not re.search(r"\bin our opinion\b|\bwe do not express\b|\bwe were engaged\b|\bwe have audited\b", body):
            continue
        heading = " ".join(m.group(1).split())
        opening = body.split("basis for")[0]
        if heading.startswith("disclaimer") or "we do not express" in opening:
            found.add("Disclaimer")
        elif heading.startswith("adverse"):
            found.add("Adverse")
        elif heading.startswith("qualified") or re.search(r"\bexcept for\b", opening):
            found.add("Qualified")
        elif re.search(r"\bpresents? fairly\b|\btrue and fair\b", opening):
            found.add("Unqualified")
    return found


def detect_explicit_opinion(pdf_path: str) -> str | None:
    """
    Reads the opinion type from the auditor's report's own opinion heading and paragraph.
    Returns None when that section cannot be read as text (e.g. a scanned page) or is ambiguous.
    Mentions elsewhere (contents page, prior auditor's 'unqualified opinion', regulatory section) are ignored.
    """
    doc = pymupdf.open(pdf_path)
    found: set[str] = set()
    try:
        for page in doc:
            low = page.get_text("text").lower()
            if "independent auditor" in low:
                found |= _classify_opinion_page(low)
    finally:
        doc.close()

    if len(found) != 1:
        print("[OPINION CHECK] The opinion section could not be read with certainty from the PDF text.")
        return None
    result = found.pop()
    print(f"[OPINION CHECK] Opinion from the report's opinion section: {result}")
    return result


def _list_for_review(data: SijilatSubmission, guesses: list, explicit_op: str | None,
                     pdf_path: str | None = None) -> None:
    """Adds the extraction's doubts to the review checklist; the filing goes ahead either way."""
    for page, text in figure_problems(data, pdf_path):
        review.add(page, text)
    for page, text in guesses:
        review.add(page, text)
    if explicit_op is None:
        review.add(review.DETAILS,
                   f"Auditor's opinion: the app chose '{data.auditor_opinion}' but could not confirm it from the "
                   "report's text (the page may be scanned). Check it against the signed report.")


def _save_quietly(cache_file: str | None, data: SijilatSubmission, guesses: list, checked: bool) -> None:
    """A saved reading only spares a later Gemini call, so a folder that cannot be written never stops a filing."""
    if cache_file is None:
        return
    try:
        save_extraction(cache_file, data, guesses, checked)
    except OSError as e:
        print(f"[CACHE] Could not save this reading; the next run reads the report again. ({e})")


def _cache_file(pdf_path: str) -> str | None:
    """Where this report's reading is saved, or None when the data folder cannot be used."""
    try:
        return get_cache_path(pdf_path)
    except OSError as e:
        print(f"[CACHE] The data folder cannot be used; the reading will not be saved. ({e})")
        return None


def _reuse_older_reading(pdf_path: str, cache_file: str) -> None:
    """
    Keeps a reading saved by v2.2 if it agrees with the report's own equity statement and cash flow, so it is
    not sent to Gemini again. A reading that disagrees (like Sample E's) is left alone and read afresh.
    """
    old = os.path.join(os.path.dirname(cache_file), f"{file_digest(pdf_path)}_v2.json")
    if not os.path.isfile(old):
        return
    try:
        with open(old, "r", encoding="utf-8") as f:
            data = SijilatSubmission.model_validate_json(f.read())
        validate_submission(data, pdf_path)
    except (OSError, ValueError) as e:
        print(f"[SAVED] The earlier reading of this report disagrees with its statements; reading it again. ({e})")
        return
    _save_quietly(cache_file, data, [], checked=True)


def _passes_checks(data: SijilatSubmission, pdf_path: str) -> bool:
    try:
        validate_submission(data, pdf_path)
        return True
    except ValueError as e:
        print(f"[SAVED] The saved reading does not pass the checks: {e}")
        return False


def _load_saved(pdf_path: str, cache_file: str | None) -> tuple[SijilatSubmission, list, bool] | None:
    """This report's saved reading as (reading, guesses, checked), or None when there is none."""
    if cache_file is None:
        return None
    if not os.path.isfile(cache_file):
        _reuse_older_reading(pdf_path, cache_file)
    if not os.path.isfile(cache_file):
        return None
    saved = load_extraction(cache_file)
    if saved is None:
        return None
    data, guesses, checked = saved
    if checked is None:  # saved before the flag existed: check it once now instead of trusting it blindly
        checked = _passes_checks(data, pdf_path)
        _save_quietly(cache_file, data, guesses, checked)
    return data, guesses, checked


def _doubt_count(data: SijilatSubmission, pdf_path: str) -> int:
    """How many things look wrong in a reading; used to choose between a saved reading and a new one."""
    import reconcile  # imported here: reconcile imports sem_map

    failed = sum(1 for f in reconcile.cross_check(data, pdf_path) if f.blocks)
    return len(figure_problems(data, pdf_path)) + failed


def _build_prompt() -> str:
    prompt = f"""
    You are extracting financial statement figures from a Bahraini audit report to populate the Sijilat government portal.

    STRICT RULES:
    1. Extract figures ONLY from the LATEST financial year column (e.g., 2025). Ignore prior-year comparative columns (e.g., 2024).
    2. Ignore zero ('0'), dash ('-'), or blank rows. Only return non-zero line items.
    3. Do NOT include section subtotals or totals (such as 'Total current assets', 'Total equity', 'Loss for the period', or 'Total comprehensive loss') as line items—only individual line items.
    4. Balance Sheet signs: Assets and Liabilities are positive. Under Equity, Share Capital and positive reserves are positive, while losses/deficits/negative current accounts shown in brackets like (1,695) MUST be negative (-1695.0). CAUTION ON SCANNED BRACKETS: Do NOT misread an opening parenthesis '(' as a leading digit '3' or '1' (for example, '(3,778)' has 4 digits and equals -3778.0, NEVER -37778.0). Always verify that your extracted items sum to the printed section subtotals (Total Assets, Total Equity, Total Liabilities).
    5. Income Statement signs: Enter BOTH revenue and standard expense items as POSITIVE numbers (e.g., if General and administrative expenses is shown as (1,695), output +1695.0 under 'Income Statement - Expenses'). A loss or write-back that reduces its section is NEGATIVE.
       Income minus expenses must equal reported_net_profit (printed profit/loss, excluding other comprehensive income).
    6. Strip the '-1' suffix from the Commercial Registration Number (e.g., '123456-1' -> '123456').
    7. Map every non-zero row to the EXACT matching label from the allowed Sijilat dictionaries below. If no specific label fits, map it to 'Others' (or 'others') in that exact section.
       - auditor_opinion: Classify strictly from the main Opinion section at the start of the Independent Auditor's Report (ignore boilerplate under 'Report on other legal and regulatory requirements'). Return 'Disclaimer' if 'Disclaimer of opinion' or 'unable to form an audit opinion' is stated; 'Qualified' ONLY if 'Qualified opinion' is stated; 'Adverse' ONLY if 'Adverse opinion' is stated; otherwise 'Unqualified' (even if Going Concern or Emphasis of Matter is present).
    8. CANONICAL MAPPING PREFERENCES (use these exact Sijilat labels whenever the audit report uses standard IFRS combined lines):
       - "Trade and other receivables" -> "Account Recivables"
       - "Fixed deposits" / "Term deposits" -> "Short Term Bank Deposits"
       - "Cash and cash equivalents" -> "Cash And Cash Equivalents"
       - "Right-of-use assets" -> "others" (under Non-Current Assets)
       - "Trade and other payables" -> "Accout payables and accruals"
       - "Lease liabilities" -> "Finance Lease Liabilities" (Non-Current) / "Finance Lease Liabilities- Current" (Current)
       - "Employee's end of service benefits" -> "Provision for employees benefit"
       - "Shareholder's current account" / "Partner's current account" -> "Partners Current Account"
       - "General and administrative expenses" -> "Adminstrative Expenses"

    ALLOWED BALANCE SHEET LABELS:
    {json.dumps(SIJILAT_BS_LABELS, indent=2)}

    ALLOWED INCOME STATEMENT LABELS:
    {json.dumps(SIJILAT_PNL_LABELS, indent=2)}
    """
    return prompt


INCOMPLETE_NOTE = ("\nCORRECTION REQUIRED: your previous answer was cut off or empty. Return the complete JSON "
                   "object with every field.")


def _ask_gemini(client, contents: list, config, pass_no: int):
    """One answer from the first model that responds; a busy model is tried twice, then the next model."""
    last_err = None
    for model_name in CANDIDATE_MODELS:
        for attempt in range(2):
            try:
                print(f"[GEMINI] Querying {model_name} (pass {pass_no}, attempt {attempt + 1})...")
                return client.models.generate_content(model=model_name, contents=contents, config=config)
            except APIError as e:
                last_err = e
                if e.code == 404:
                    print(f"[WARN] {model_name} unavailable (404). Switching model...")
                    break
                if e.code in (429, 503):
                    print(f"[WARN] {model_name} returned {e.code}. Retrying/switching...")
                    time.sleep(2)
                    continue
                raise
    raise RuntimeError(f"All Gemini models temporarily unavailable. Last error: {last_err}")


def _correction_note(ve: ValueError, data: SijilatSubmission, pdf_path: str) -> str:
    """The reason the last reading failed, for the next pass. The profit target is the trusted one, so a
    misread printed profit never pushes Gemini to change income and expense lines that were right."""
    import checks  # imported here: checks imports reconcile, which reads sem_map.TOLERANCE

    assets_sum = sum(x.amount for x in data.balance_sheet_items if "Assets" in x.section)
    eq_liab_sum = sum(
        x.amount for x in data.balance_sheet_items
        if x.section in ("Equity", "Non-Current Liabilities", "Current Liabilities")
    )
    asset_diff = round(assets_sum - data.reported_total_assets, 2)
    eq_diff = round(eq_liab_sum - data.reported_total_equity_and_liabilities, 2)
    profit = checks.trusted_profit(data, pdf_path)
    profit_note = ""
    if abs(profit - data.reported_net_profit) > TOLERANCE:
        profit_note = (f" The report's statement of changes in equity / cash flows show {profit} for the year, but "
                       f"you read the printed profit as {data.reported_net_profit}; re-read the printed profit too.")

    print(f"[RETRY] {ve}\n[RETRY] Re-verifying scanned digits (Assets diff: {asset_diff:+}, Eq+Liab diff: {eq_diff:+})...")
    return (
        f"\nCORRECTION REQUIRED: Your previous extraction failed an accounting check:\n{ve}\n"
        f"- Extracted Assets sum = {assets_sum} vs Printed Total Assets = {data.reported_total_assets} (difference: {asset_diff:+})\n"
        f"- Extracted Equity+Liabilities sum = {eq_liab_sum} vs Printed Total Equity & Liabilities = {data.reported_total_equity_and_liabilities} (difference: {eq_diff:+})\n"
        "Re-examine every digit in the scanned Statement of Financial Position image carefully:\n"
        "1. Check if an opening parenthesis '(' was misread as a leading digit like '3' or '1' (e.g. '(3,778)' is -3778.0, NOT -37778.0).\n"
        "2. Check single-digit OCR confusions (5 vs 8, 6 vs 8, 3 vs 8, 8 vs 9, 1 vs 7) until Assets == Total Assets and Equity+Liabilities == Total Equity and Liabilities.\n"
        f"3. Income minus expenses must equal the net profit/(loss) for the year ({profit}); "
        f"currently {net_profit(data.income_statement_items)}. Do not include other comprehensive income.{profit_note}\n"
        "4. If the error above mentions the statement of changes in equity or cash flows, the profit and each "
        "equity line must match the CURRENT-year figures printed there."
    )


def read_with_gemini(pdf_path: str, explicit_op: str | None = None) -> tuple[SijilatSubmission, list, bool]:
    """
    Up to three readings, each retried with the reason the last one failed: a check, or an answer that came back
    cut off or empty. Returns the last usable reading, its row guesses, and whether it passed every check.
    Raises messages.UserMessage when no pass gave a usable answer at all.
    """
    api_key = gemini_key()
    contents = build_prompt_payload(pdf_path, _build_prompt())
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(api_version="v1beta"))
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=SijilatSubmission,
        temperature=0.0,
    )

    reading: tuple[SijilatSubmission, list] | None = None
    correction_note = ""
    for validation_pass in range(3):
        pass_contents = list(contents) + ([correction_note] if correction_note else [])
        response = _ask_gemini(client, pass_contents, config, validation_pass + 1)
        try:
            data = SijilatSubmission.model_validate_json(getattr(response, "text", None) or "")
        except ValueError as e:  # pydantic's ValidationError: the answer was cut off, empty or blocked
            print(f"[RETRY] The reading came back incomplete or empty; asking again. ({str(e)[:300]})")
            correction_note = INCOMPLETE_NOTE
            continue
        guesses: list = []
        try:
            data = normalize_labels(data, guesses)
            if explicit_op is not None:
                data.auditor_opinion = explicit_op
            reading = (data, guesses)
            validate_submission(data, pdf_path)
            return data, guesses, True
        except ValueError as ve:
            reading = (data, guesses)
            if validation_pass < 2:
                correction_note = _correction_note(ve, data, pdf_path)
            else:
                print(f"[CHECK] The figures still disagree after 3 readings; they will be filled in and listed "
                      f"for review. ({ve})")

    if reading is None:
        raise messages.UserMessage(
            "The reading service sent back an incomplete answer each time, so the app could not read the figures "
            "in this report.\n\nWait a minute, then press 'Start filing' again.")
    return reading[0], reading[1], False


def _read_or_fall_back(pdf_path: str, explicit_op: str | None, saved, cache_file: str | None):
    """
    A fresh reading, saved with whether it passed the checks. The saved (unchecked) reading is kept instead
    when the new one is no better, or when Gemini cannot be reached at all.
    """
    try:
        data, guesses, checked = read_with_gemini(pdf_path, explicit_op)
    except Exception as e:  # no internet, timeouts, busy service: an earlier reading is still worth filling in
        if saved is None:
            raise
        print(f"[SAVED] Could not read the report again ({e}); using its earlier reading.")
        return saved[0], saved[1]
    if not checked and saved is not None and _doubt_count(saved[0], pdf_path) <= _doubt_count(data, pdf_path):
        print("[SAVED] The new reading is no better than the earlier one; keeping the earlier reading.")
        return saved[0], saved[1]
    _save_quietly(cache_file, data, guesses, checked)
    return data, guesses


def extract_sijilat_data(pdf_path: str, use_cache: bool = True) -> SijilatSubmission:
    """
    Reads the report's figures (Gemini), retrying with the reason when they do not add up. It never stops
    because of a doubtful figure: what is still doubtful after the retries goes on the review checklist.
    A saved reading is reused without Gemini only if it passed every check; one that did not is read again.
    """
    explicit_op = detect_explicit_opinion(pdf_path)
    cache_file = _cache_file(pdf_path) if use_cache else None
    saved = _load_saved(pdf_path, cache_file)
    if saved is not None and saved[2]:
        data, guesses = saved[0], saved[1]
        print(f"[SAVED] Using this report's earlier checked reading: {data.company_name} (CR: {data.cr_number})")
    else:
        if saved is not None:
            print("[SAVED] The earlier reading of this report did not pass the checks; reading it again.")
        data, guesses = _read_or_fall_back(pdf_path, explicit_op, saved, cache_file)

    if explicit_op is not None:
        data.auditor_opinion = explicit_op
    _list_for_review(data, guesses, explicit_op, pdf_path)
    print(f"[EXTRACTED] {data.company_name} | CR: {data.cr_number} | Year: {data.financial_year} | Opinion: {data.auditor_opinion}")
    return data


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python sem_map.py <path_to_audit_report.pdf>")
        sys.exit(1)
    extracted = extract_sijilat_data(sys.argv[1])
    print(extracted.model_dump_json(indent=2))