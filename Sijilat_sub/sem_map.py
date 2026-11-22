import os
import sys
import json
import time
import hashlib
import difflib
from typing import Literal
import pymupdf
from pydantic import BaseModel, Field
from dotenv import load_dotenv, find_dotenv
from google import genai
from google.genai import types
from google.genai.errors import APIError

def get_base_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


BASE_DIR = get_base_dir()
CACHE_DIR = os.path.join(BASE_DIR, ".cache")

local_env = os.path.join(BASE_DIR, ".env")
if os.path.isfile(local_env):
    load_dotenv(local_env)
else:
    load_dotenv(find_dotenv())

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

    size_mb = os.path.getsize(pdf_path) / (1024 * 1024)
    if size_mb > 2.0:
        print(f"[WARN] PDF is {size_mb:.2f} MB — Sijilat's upload limit is 2.0 MB. Compressing copy to .cache/...")
        compress_pdf_under_2mb(pdf_path)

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

def normalize_labels(data: SijilatSubmission) -> SijilatSubmission:
    """Snaps labels to exact Sijilat spellings and merges duplicate (section, label) rows."""
    merged_bs: dict[tuple[str, str], BSLineItem] = {}
    for item in data.balance_sheet_items:
        allowed = SIJILAT_BS_LABELS[item.section]
        exact = [lbl for lbl in allowed if lbl.lower() == item.sijilat_label.lower()]
        if exact:
            item.sijilat_label = exact[0]
        else:
            close = difflib.get_close_matches(item.sijilat_label, allowed, n=1, cutoff=0.6)
            if close:
                item.sijilat_label = close[0]

        key = (item.section, item.sijilat_label)
        if key in merged_bs:
            merged_bs[key].amount = round(merged_bs[key].amount + item.amount, 2)
        else:
            merged_bs[key] = item
    data.balance_sheet_items = list(merged_bs.values())

    merged_pnl: dict[tuple[str, str], PnLLineItem] = {}
    for item in data.income_statement_items:
        allowed = SIJILAT_PNL_LABELS[item.section]
        exact = [lbl for lbl in allowed if lbl.lower() == item.sijilat_label.lower()]
        if exact:
            item.sijilat_label = exact[0]
        else:
            close = difflib.get_close_matches(item.sijilat_label, allowed, n=1, cutoff=0.6)
            if close:
                item.sijilat_label = close[0]

        key = (item.section, item.sijilat_label)
        if key in merged_pnl:
            merged_pnl[key].amount = round(merged_pnl[key].amount + item.amount, 2)
        else:
            merged_pnl[key] = item
    data.income_statement_items = list(merged_pnl.values())

    data.cr_number = data.cr_number.split("-")[0].strip()
    return data


def compress_pdf_under_2mb(pdf_path: str) -> str:
    """Saves a compressed <2MB copy inside .cache/ when the original audit PDF exceeds Sijilat's 2MB cap."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    out_path = os.path.join(CACHE_DIR, f"compressed_{os.path.basename(pdf_path)}")
    src = pymupdf.open(pdf_path)

    for dpi in (110, 90, 72):
        out = pymupdf.open()
        for page in src:
            pix = page.get_pixmap(dpi=dpi)
            img_page = out.new_page(width=page.rect.width, height=page.rect.height)
            img_page.insert_image(page.rect, stream=pix.tobytes("jpeg", jpg_quality=70))
        out.save(out_path, garbage=4, deflate=True)
        out.close()
        if os.path.getsize(out_path) <= 1.95 * 1024 * 1024:
            break

    src.close()
    print(f"[COMPRESS] Ready for Sijilat upload ({os.path.getsize(out_path) / (1024 * 1024):.2f} MB): {out_path}")
    return out_path

def validate_balance(data: SijilatSubmission) -> None:
    if not data.balance_sheet_items:
        raise ValueError(
            "Extraction returned 0 Balance Sheet items. Check that the sliced pages include the Statement of Financial Position."
        )

    assets = sum(x.amount for x in data.balance_sheet_items if "Assets" in x.section)
    eq_liab = sum(
        x.amount for x in data.balance_sheet_items if x.section in ("Equity", "Non-Current Liabilities", "Current Liabilities")
    )

    if abs(round(assets, 2) - round(eq_liab, 2)) > 0.05:
        raise ValueError(
            f"Extracted Balance Sheet does not balance! Mapped Assets={assets} vs Equity+Liabilities={eq_liab}\n"
            f"Items: {[i.model_dump() for i in data.balance_sheet_items]}"
        )
    if abs(round(assets, 2) - round(data.reported_total_assets, 2)) > 0.05:
        raise ValueError(
            f"Mapped Assets ({assets}) do not match PDF Total Assets ({data.reported_total_assets})."
        )
    print(f"[OK] Balanced: Total Assets ({assets}) == Total Equity & Liabilities ({eq_liab})")


def get_cache_path(pdf_path: str) -> str:
    stat = os.stat(pdf_path)
    sig = f"{os.path.abspath(pdf_path)}:{stat.st_size}:{stat.st_mtime}".encode("utf-8")
    digest = hashlib.md5(sig).hexdigest()
    os.makedirs(CACHE_DIR, exist_ok=True)
    return os.path.join(CACHE_DIR, f"{digest}.json")

def get_ready_upload_pdf(pdf_path: str) -> str:
    """Returns the original PDF path if <= 1.95 MB, or a compressed < 2MB copy in .cache/."""
    size_mb = os.path.getsize(pdf_path) / (1024 * 1024)
    if size_mb <= 1.95:
        return os.path.abspath(pdf_path)

    os.makedirs(CACHE_DIR, exist_ok=True)
    out_path = os.path.join(CACHE_DIR, f"compressed_{os.path.basename(pdf_path)}")
    if os.path.isfile(out_path) and os.path.getsize(out_path) <= 1.95 * 1024 * 1024:
        return out_path

    print(f"[COMPRESS] Original PDF is {size_mb:.2f} MB (> 2.0 MB Sijilat limit). Compressing...")
    return compress_pdf_under_2mb(pdf_path)


def detect_explicit_opinion(pdf_path: str) -> str | None:
    """
    Classifies the opinion strictly from the audit opinion section (ignoring regulatory
    boilerplate at the end of the report that may contain template typos).
    """
    doc = pymupdf.open(pdf_path)
    opinion_chunks: list[str] = []
    for page in doc:
        low = page.get_text("text").lower()
        if any(k in low for k in (
            "independent auditor",
            "basis for disclaimer",
            "disclaimer of opinion",
            "unable to form an audit opinion",
            "basis for qualified",
            "qualified opinion",
            "basis for adverse",
            "adverse opinion",
            "basis for opinion",
        )):
            # Strip the regulatory boilerplate section at the end of the auditor's report
            cleaned = low.split("report on other legal and regulatory requirements")[0]
            opinion_chunks.append(cleaned)
    doc.close()

    combined = "\n".join(opinion_chunks)
    if len(combined.strip()) < 150:
        return None  # Scanned opinion page -> let Gemini Vision classify it

    if any(k in combined for k in ("disclaimer of opinion", "basis for disclaimer", "unable to form an audit opinion", "do not express an opinion")):
        res = "Disclaimer"
    elif any(k in combined for k in ("qualified opinion", "basis for qualified opinion")):
        res = "Qualified"
    elif any(k in combined for k in ("adverse opinion", "basis for adverse opinion")):
        res = "Adverse"
    else:
        res = "Unqualified"

    print(f"[OPINION CHECK] Deterministic opinion from report text: {res}")
    return res

def extract_sijilat_data(pdf_path: str, use_cache: bool = True) -> SijilatSubmission:
    cache_file = get_cache_path(pdf_path)
    if use_cache and os.path.isfile(cache_file):
        with open(cache_file, "r", encoding="utf-8") as f:
            data = SijilatSubmission.model_validate_json(f.read())
        validate_balance(data)
        print(f"[CACHE HIT] Loaded validated extraction for {data.company_name} (CR: {data.cr_number})")
        return data

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise EnvironmentError("GEMINI_API_KEY not found. Add GEMINI_API_KEY=your_key to your .env file.")

    prompt = f"""
    You are extracting financial statement figures from a Bahraini audit report to populate the Sijilat government portal.

    STRICT RULES:
    1. Extract figures ONLY from the LATEST financial year column (e.g., 2025). Ignore prior-year comparative columns (e.g., 2024).
    2. Ignore zero ('0'), dash ('-'), or blank rows. Only return non-zero line items.
    3. Do NOT include section subtotals or totals (such as 'Total current assets', 'Total equity', 'Loss for the period', or 'Total comprehensive loss') as line items—only individual line items.
    4. Balance Sheet signs: Assets and Liabilities are positive. Under Equity, Share Capital and positive reserves are positive, while losses/deficits/negative current accounts shown in brackets like (1,695) MUST be negative (-1695.0). CAUTION ON SCANNED BRACKETS: Do NOT misread an opening parenthesis '(' as a leading digit '3' or '1' (for example, '(3,778)' has 4 digits and equals -3778.0, NEVER -37778.0). Always verify that your extracted items sum to the printed section subtotals (Total Assets, Total Equity, Total Liabilities).
    5. Income Statement signs: Enter BOTH revenue and standard expense items as POSITIVE numbers (e.g., if General and administrative expenses is shown as (1,695), output +1695.0 under 'Income Statement - Expenses').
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

    contents = build_prompt_payload(pdf_path, prompt)
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(api_version="v1beta"),
    )
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=SijilatSubmission,
        temperature=0.0,
    )

    candidate_models = ["gemini-2.5-flash", "gemini-3.5-flash-lite"]
    last_err = None
    correction_note = ""

    for validation_pass in range(3):
        pass_contents = list(contents)
        if correction_note:
            pass_contents.append(correction_note)

        response = None
        for model_name in candidate_models:
            for attempt in range(2):
                try:
                    print(f"[GEMINI] Querying {model_name} (pass {validation_pass + 1}, attempt {attempt + 1})...")
                    response = client.models.generate_content(
                        model=model_name,
                        contents=pass_contents,
                        config=config,
                    )
                    break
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
            if response is not None:
                break

        if response is None:
            raise RuntimeError(f"All Gemini models temporarily unavailable. Last error: {last_err}")

        data = SijilatSubmission.model_validate_json(response.text)
        data = normalize_labels(data)
        explicit_op = detect_explicit_opinion(pdf_path)
        if explicit_op is not None:
            data.auditor_opinion = explicit_op

        try:
            validate_balance(data)
            break
        except ValueError as ve:
            last_err = ve
            if validation_pass < 2:
                assets_sum = sum(x.amount for x in data.balance_sheet_items if "Assets" in x.section)
                eq_liab_sum = sum(
                    x.amount for x in data.balance_sheet_items
                    if x.section in ("Equity", "Non-Current Liabilities", "Current Liabilities")
                )
                asset_diff = round(assets_sum - data.reported_total_assets, 2)
                eq_diff = round(eq_liab_sum - data.reported_total_equity_and_liabilities, 2)

                print(f"[RETRY] {ve}\n[RETRY] Re-verifying scanned digits (Assets diff: {asset_diff:+}, Eq+Liab diff: {eq_diff:+})...")
                correction_note = (
                    f"\nCORRECTION REQUIRED: Your previous extraction failed the accounting balance check:\n{ve}\n"
                    f"- Extracted Assets sum = {assets_sum} vs Printed Total Assets = {data.reported_total_assets} (difference: {asset_diff:+})\n"
                    f"- Extracted Equity+Liabilities sum = {eq_liab_sum} vs Printed Total Equity & Liabilities = {data.reported_total_equity_and_liabilities} (difference: {eq_diff:+})\n"
                    "Re-examine every digit in the scanned Statement of Financial Position image carefully:\n"
                    "1. Check if an opening parenthesis '(' was misread as a leading digit like '3' or '1' (e.g. '(3,778)' is -3778.0, NOT -37778.0).\n"
                    "2. Check single-digit OCR confusions (5 vs 8, 6 vs 8, 3 vs 8, 8 vs 9, 1 vs 7) until Assets == Total Assets and Equity+Liabilities == Total Equity and Liabilities."
                )
            else:
                raise

    cache_file = get_cache_path(pdf_path)
    if use_cache and os.path.isfile(cache_file):
        with open(cache_file, "r", encoding="utf-8") as f:
            data = SijilatSubmission.model_validate_json(f.read())
        explicit_op = detect_explicit_opinion(pdf_path)
        if explicit_op is not None and data.auditor_opinion != explicit_op:
            data.auditor_opinion = explicit_op
            with open(cache_file, "w", encoding="utf-8") as f:
                f.write(data.model_dump_json(indent=2))
        validate_balance(data)
        print(f"[CACHE HIT] Loaded validated extraction for {data.company_name} (CR: {data.cr_number}) | Opinion: {data.auditor_opinion}")
        return data
    
    print(f"[EXTRACTED] {data.company_name} | CR: {data.cr_number} | Year: {data.financial_year} | Opinion: {data.auditor_opinion}")
    return data


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python sem_map.py <path_to_audit_report.pdf>")
        sys.exit(1)
    extracted = extract_sijilat_data(sys.argv[1])
    print(extracted.model_dump_json(indent=2))