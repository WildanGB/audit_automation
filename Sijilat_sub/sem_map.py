import os
import json
from typing import Literal
from pydantic import BaseModel, Field
from dotenv import load_dotenv

load_dotenv()

USE_MOCK_DATA = True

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

# Exact live labels captured from Sijilat's Income Statement page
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
    sijilat_label: str
    amount: float = Field(description="Numeric BHD value; negative if in parentheses like (1,695).")


class PnLLineItem(BaseModel):
    section: PnLSection
    sijilat_label: str
    amount: float = Field(description="Positive numeric BHD amount for both revenue and standard expenses.")


class SijilatSubmission(BaseModel):
    cr_number: str = Field(description="CR number without '-1' suffix, e.g. '170459'.")
    financial_year: str
    auditor_opinion: Literal["Unqualified", "Qualified", "Adverse", "Disclaimer"]
    balance_sheet_items: list[BSLineItem]
    income_statement_items: list[PnLLineItem]
    reported_total_assets: float
    reported_total_equity_and_liabilities: float


def validate_balance(data: SijilatSubmission) -> None:
    assets = sum(x.amount for x in data.balance_sheet_items if "Assets" in x.section)
    eq_liab = sum(x.amount for x in data.balance_sheet_items if x.section in ("Equity", "Non-Current Liabilities", "Current Liabilities"))
    if round(assets, 2) != round(eq_liab, 2):
        raise ValueError(f"Unbalanced! Assets={assets} vs Equity+Liabilities={eq_liab}")
    print(f"[OK] Balanced: Total Assets ({assets}) == Total Equity & Liabilities ({eq_liab})")


def slice_relevant_pdf_pages(pdf_path: str) -> list[bytes]:
    """Extracts ONLY the 3 relevant pages (Company Info, P&L, Financial Position) as PNG bytes to save AI tokens."""
    import fitz  # PyMuPDF

    doc = fitz.open(pdf_path)
    keywords = ("commercial registration", "profit or loss", "financial position")
    matched_pages = []

    for page_num in range(len(doc)):
        text_lower = doc[page_num].get_text("text").lower()
        if any(k in text_lower for k in keywords):
            pix = doc[page_num].get_pixmap(dpi=150)
            matched_pages.append(pix.tobytes("png"))

    return matched_pages[:4]


def extract_sijilat_data(pdf_path: str | None = None) -> SijilatSubmission:
    if USE_MOCK_DATA:
        # OMA Consulting Company W.L.L (CR 170459-1)
        data = SijilatSubmission(
            cr_number="170459",
            financial_year="2026",
            auditor_opinion="Unqualified",
            balance_sheet_items=[
                BSLineItem(section="Current Assets", sijilat_label="Account Recivables", amount=500.0),
                BSLineItem(section="Current Assets", sijilat_label="Amount Due From Related Parties", amount=1087.0),
                BSLineItem(section="Equity", sijilat_label="Share / Issued Capital", amount=3000.0),
                BSLineItem(section="Equity", sijilat_label="Accumelated losses or deficit/Retained Earnings", amount=-1695.0),
                BSLineItem(section="Equity", sijilat_label="Partners Current Account", amount=-18.0),
                BSLineItem(section="Current Liabilities", sijilat_label="Accrued expenses and other payables", amount=300.0),
            ],
            income_statement_items=[
                PnLLineItem(section="Income Statement - Expenses", sijilat_label="Adminstrative Expenses", amount=1695.0),
            ],
            reported_total_assets=1587.0,
            reported_total_equity_and_liabilities=1587.0,
        )
        validate_balance(data)
        return data

    from google import genai
    from google.genai import types

    if not pdf_path:
        raise ValueError("pdf_path is required when USE_MOCK_DATA is False.")

    page_pngs = slice_relevant_pdf_pages(pdf_path)
    image_parts = [types.Part.from_bytes(data=b, mime_type="image/png") for b in page_pngs]

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    prompt = f"""
    Extract Company Info, Statement of Financial Position, and Statement of Profit or Loss from these audit report pages.
    Map every non-zero line item to the EXACT matching label in these dictionaries:
    Balance Sheet Labels: {json.dumps(SIJILAT_BS_LABELS, indent=2)}
    Income Statement Labels: {json.dumps(SIJILAT_PNL_LABELS, indent=2)}
    """
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=[prompt, *image_parts],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=SijilatSubmission,
            temperature=0.0,
        ),
    )
    data = SijilatSubmission.model_validate_json(response.text)
    validate_balance(data)
    return data