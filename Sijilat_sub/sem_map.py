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

load_dotenv(find_dotenv())

CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache")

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
    cr_number: str = Field(description="Commercial registration number strictly WITHOUT '-1' suffix (e.g. '170459').")
    financial_year: str = Field(description="4-digit year of the latest reporting period, e.g. '2025'.")
    auditor_opinion: Literal["Unqualified", "Qualified", "Adverse", "Disclaimer"] = Field(
        description="Opinion type from the Independent Auditor's Report ('Unqualified' if clean/unmodified opinion)."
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
    Inspects each sliced page individually: sends embedded text when present,
    and renders scanned pages (such as signed FS pages) as PNG images.
    """
    if not os.path.isfile(pdf_path):
        raise FileNotFoundError(f"Audit PDF not found: {pdf_path}")

    doc = pymupdf.open(pdf_path)
    section_triggers = (
        "commercial registration",
        "information about the company",
        "independent auditor",
        "in our opinion",
        "statement of financial position",
        "total equity and liabilities",
        "profit or loss",
        "comprehensive income",
    )

    selected_indices: set[int] = set()
    for idx in range(len(doc)):
        text_lower = doc[idx].get_text("text").lower()
        if any(kw in text_lower for kw in section_triggers):
            selected_indices.add(idx)

    # Always include pages 2–8 if keyword matching finds fewer than 3 pages (e.g., fully scanned PDFs)
    if len(selected_indices) < 3:
        selected_indices.update(range(1, min(8, len(doc))))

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
            pix = doc[p_idx].get_pixmap(dpi=150)
            contents.append(f"=== PAGE {p_idx + 1} (SCANNED IMAGE) ===")
            contents.append(types.Part.from_bytes(data=pix.tobytes("png"), mime_type="image/png"))

    doc.close()
    print(f"[PDF SLICER] Pages 1-indexed -> Text: {text_pages} | Scanned Images: {image_pages}")
    return contents


def normalize_labels(data: SijilatSubmission) -> SijilatSubmission:
    for item in data.balance_sheet_items:
        allowed = SIJILAT_BS_LABELS[item.section]
        exact = [lbl for lbl in allowed if lbl.lower() == item.sijilat_label.lower()]
        if exact:
            item.sijilat_label = exact[0]
        else:
            close = difflib.get_close_matches(item.sijilat_label, allowed, n=1, cutoff=0.6)
            if close:
                item.sijilat_label = close[0]

    for item in data.income_statement_items:
        allowed = SIJILAT_PNL_LABELS[item.section]
        exact = [lbl for lbl in allowed if lbl.lower() == item.sijilat_label.lower()]
        if exact:
            item.sijilat_label = exact[0]
        else:
            close = difflib.get_close_matches(item.sijilat_label, allowed, n=1, cutoff=0.6)
            if close:
                item.sijilat_label = close[0]

    data.cr_number = data.cr_number.split("-")[0].strip()
    return data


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
    4. Balance Sheet signs: Assets and Liabilities are positive. Under Equity, Share Capital and positive reserves are positive, while losses/deficits/negative current accounts shown in brackets like (1,695) MUST be negative (-1695.0).
    5. Income Statement signs: Enter BOTH revenue and standard expense items as POSITIVE numbers (e.g., if General and administrative expenses is shown as (1,695), output +1695.0 under 'Income Statement - Expenses').
    6. Strip the '-1' suffix from the Commercial Registration Number (e.g., '170459-1' -> '170459').
    7. Map every non-zero row to the EXACT matching label from the allowed Sijilat dictionaries below. If no specific label fits, map it to 'Others' (or 'others') in that exact section:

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

    candidate_models = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"]
    response = None
    last_err = None

    for model_name in candidate_models:
        for attempt in range(2):
            try:
                print(f"[GEMINI] Querying {model_name} (attempt {attempt + 1})...")
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
                break
            except APIError as e:
                last_err = e
                if e.code in (429, 503):
                    print(f"[WARN] {model_name} returned {e.code} (high demand / rate limit). Switching/retrying...")
                    time.sleep(2)
                    continue
                raise
        if response is not None:
            break

    if response is None:
        raise RuntimeError(f"All Gemini models temporarily unavailable. Last error: {last_err}")

    data = SijilatSubmission.model_validate_json(response.text)
    data = normalize_labels(data)
    validate_balance(data)

    with open(cache_file, "w", encoding="utf-8") as f:
        f.write(data.model_dump_json(indent=2))

    print(f"[EXTRACTED] {data.company_name} | CR: {data.cr_number} | Year: {data.financial_year} | Opinion: {data.auditor_opinion}")
    return data


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python sem_map.py <path_to_audit_report.pdf>")
        sys.exit(1)
    extracted = extract_sijilat_data(sys.argv[1])
    print(extracted.model_dump_json(indent=2))