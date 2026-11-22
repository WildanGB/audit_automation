import re
import difflib
from playwright.sync_api import sync_playwright, Page, Playwright, Browser
from sem_map import extract_sijilat_data, SijilatSubmission
import subprocess
import time

def get_debug_browser(p: Playwright) -> Browser:
    """Connects to an existing debug Chrome session, or launches one and waits for eKey login."""
    try:
        return p.chromium.connect_over_cdp("http://localhost:9222")
    except Exception:
        chrome_path = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        subprocess.Popen([
            chrome_path,
            "--remote-debugging-port=9222",
            r"--user-data-dir=C:\Temp\ChromeSijilat",
            "https://www.sijilat.bh",
        ])
        time.sleep(3)
        browser = p.chromium.connect_over_cdp("http://localhost:9222")
        input("\n[ACTION REQUIRED] Log into Sijilat via eKey in the opened Chrome window, then press ENTER here to continue...")
        return browser


def click_btn(page: Page, label: str):
    pattern = re.compile(re.escape(label), re.IGNORECASE)
    btn = page.locator("button, input[type='submit'], input[type='button'], a").filter(has_text=pattern).first
    btn.wait_for(state="visible", timeout=15000)
    btn.scroll_into_view_if_needed()
    page.wait_for_timeout(250)
    btn.click()

def find_visible_cr_input(page: Page):
    """Finds the active, visible CR text box on Step 2a without matching hidden Step 1 inputs."""
    candidates = [
        page.get_by_placeholder(re.compile(r"Commercial Registration|CR\s*No|CR\s*Number", re.IGNORECASE)).locator("visible=true"),
        page.get_by_label(re.compile(r"Commercial Registration|CR\s*No|CR\s*Number", re.IGNORECASE)).locator("visible=true"),
        page.locator("input[type='text']:not([disabled]):not([readonly]):visible"),
    ]
    for _ in range(30):
        for loc in candidates:
            if loc.count() > 0:
                return loc.first
        page.wait_for_timeout(500)

    inputs_info = page.locator("input:visible").evaluate_all(
        "els => els.map(e => ({id: e.id, name: e.name, type: e.type, placeholder: e.placeholder}))"
    )
    raise RuntimeError(f"Could not find visible CR input on URL={page.url}. Visible inputs: {inputs_info}")


def enter_numeric_value(input_box, amount: float) -> str:
    """Formats negative numbers in accounting parentheses so Sijilat's mask accepts them."""
    abs_val = abs(amount)
    num_str = str(int(abs_val) if abs_val.is_integer() else abs_val)
    formatted = f"({num_str})" if amount < 0 else num_str

    input_box.scroll_into_view_if_needed()
    input_box.click()
    input_box.press("Control+a")
    input_box.press("Backspace")
    input_box.press_sequentially(formatted, delay=35)
    input_box.press("Tab")
    return input_box.input_value()

SYNONYM_GROUPS = [
    {"Account Recivables", "Other Receivable", "Advance/Prepayment/and Other Recivables"},
    {"Short Term Bank Deposits", "others"},
    {"Cash And Cash Equivalents", "Bank balance and cash"},
    {"Accout payables and accruals", "Trade Payable", "Accrued expenses and other payables"},
    {"Provision for employees benefit", "Employee Benefits"},
    {"Accrued expenses and other payables", "Accrued expenses", "Accrued Expenses"}
]

def parse_numeric_str(raw: str) -> float:
    cleaned = raw.strip().replace(",", "")
    if not cleaned or cleaned == "-":
        return 0.0
    try:
        if cleaned.startswith("(") and cleaned.endswith(")"):
            return -float(cleaned[1:-1])
        return float(cleaned)
    except ValueError:
        return 0.0


def parse_sijilat_sections(page: Page) -> dict[str, dict[str, tuple[any, float]]]:
    """
    Returns {section: {row_label: (editable_2025_input, prior_year_2024_value)}}.
    Reads the 2024 comparative column from cell index 2 (whether plain <td> text or <input>).
    """
    footer_to_section = {
        "total non-current assets": "Non-Current Assets",
        "total current assets": "Current Assets",
        "total equity": "Equity",
        "total non-current liabilities": "Non-Current Liabilities",
        "total current liabilities": "Current Liabilities",
    }

    sections: dict[str, dict[str, tuple[any, float]]] = {}
    current_bucket: dict[str, tuple[any, float]] = {}

    rows = page.locator("table tr")
    for i in range(rows.count()):
        row = rows.nth(i)
        cells = row.locator("td, th")
        if cells.count() == 0:
            continue

        first_cell = " ".join(cells.first.inner_text().split()).strip()
        key = first_cell.lower()

        if key in footer_to_section:
            sections[footer_to_section[key]] = current_bucket
            current_bucket = {}
            continue

        editable = row.locator("input:not([disabled]):not([readonly])")
        if editable.count() > 0 and first_cell and key != "items":
            prior_val = 0.0
            for c_idx in range(1, cells.count()):
                cell = cells.nth(c_idx)
                # Skip the cell containing the editable 2025 input
                if cell.locator("input:not([disabled]):not([readonly])").count() > 0:
                    continue
                disabled_inp = cell.locator("input")
                raw_2024 = disabled_inp.first.input_value() if disabled_inp.count() > 0 else cell.inner_text()
                val = parse_numeric_str(raw_2024)
                if val != 0.0:
                    prior_val = val
                    break
            if prior_val != 0.0:
                print(f"[DEBUG 2024] {first_cell} -> 2024={prior_val}")
            current_bucket[first_cell] = (editable.first, prior_val)
    return sections

def get_table_total(page: Page, row_label: str) -> float:
    pattern = re.compile(rf"^\s*{re.escape(row_label)}\s*$", re.IGNORECASE)
    cell = page.locator("td", has_text=pattern).first.locator("xpath=following-sibling::td[1]")
    val_text = cell.inner_text().strip().replace(",", "")
    if val_text.startswith("(") and val_text.endswith(")"):
        return -float(val_text[1:-1])
    return float(val_text)


def fill_balance_sheet(page: Page, items: list):
    page.locator("tr", has_text="Statement of Financial Position Logic").wait_for(state="visible", timeout=15000)
    sections = parse_sijilat_sections(page)
    nonzero_2024 = sum(1 for sec in sections.values() for _, p24 in sec.values() if p24 != 0.0)
    print(f"[2024 CHECK] Sijilat loaded {nonzero_2024} non-zero 2024 comparative rows.")
    if nonzero_2024 == 0:
        print("[WARN] 2024 column is all 0s (likely opened via 'Edit' from Review screen); synonym alignment skipped.")
    target_amounts: dict[str, dict[str, float]] = {sec: {} for sec in sections}

    for item in items:
        bucket = sections.get(item.section, {})
        if not bucket:
            raise RuntimeError(f"Section '{item.section}' not found. Parsed: {list(sections.keys())}")

        matched_label = None
        for live_label in bucket:
            if live_label.lower() == item.sijilat_label.lower():
                matched_label = live_label
                break

        if matched_label is None:
            close = difflib.get_close_matches(item.sijilat_label, list(bucket.keys()), n=1, cutoff=0.75)
            if close:
                matched_label = close[0]

        if matched_label is None:
            raise RuntimeError(f"Could not locate '{item.sijilat_label}' inside '{item.section}'.")

        # Snap to the prior-year (2024) Sijilat row if this row has 0 in 2024 and a synonym holds the 2024 balance
        if bucket[matched_label][1] == 0.0:
            for group in SYNONYM_GROUPS:
                if matched_label in group:
                    prior_matches = [
                        lbl for lbl in group
                        if lbl in bucket and bucket[lbl][1] != 0.0
                    ]
                    if len(prior_matches) == 1 and prior_matches[0] != matched_label:
                        print(f"[ALIGN 2024] Redirecting '{matched_label}' -> '{prior_matches[0]}' to match 2024 comparative row")
                        matched_label = prior_matches[0]
                    break

        target_amounts[item.section][matched_label] = round(
            target_amounts[item.section].get(matched_label, 0.0) + item.amount, 2
        )

    # Write 2025 values and reset any stale non-zero boxes from prior runs to 0
    for sec_name, rows_map in sections.items():
        for lbl, (inp, _) in rows_map.items():
            desired = target_amounts[sec_name].get(lbl, 0.0)
            existing = parse_numeric_str(inp.input_value())
            if desired != 0.0:
                actual_box_val = enter_numeric_value(inp, desired)
                print(f"Filled [{sec_name}] {lbl} -> box shows '{actual_box_val}'")
            elif existing != 0.0:
                enter_numeric_value(inp, 0)
                print(f"Cleared stale [{sec_name}] {lbl} -> 0")

    # Print full side-by-side 2025 vs 2024 comparison across every section
    print("\n=== SIJILAT BALANCE SHEET RECONCILIATION (2025 vs 2024) ===")
    for sec_name, rows_map in sections.items():
        active_rows = [
            (lbl, target_amounts[sec_name].get(lbl, 0.0), prior_val)
            for lbl, (_, prior_val) in rows_map.items()
            if target_amounts[sec_name].get(lbl, 0.0) != 0.0 or prior_val != 0.0
        ]
        if active_rows:
            print(f"[{sec_name}]")
            for lbl, v25, v24 in active_rows:
                flag = "  <-- CHECK ROW SHIFT" if (v25 == 0.0 or v24 == 0.0) else ""
                print(f"  {lbl:<48} | 2025: {v25:>10,.2f} | 2024: {v24:>10,.2f}{flag}")

def fill_income_statement(page: Page, items: list):
    page.locator("tr", has_text="Adminstrative Expenses").wait_for(state="visible", timeout=15000)

    # List of (label, editable_input, prior_2024_value)
    editable_rows: list[tuple[str, any, float]] = []
    rows = page.locator("table tr")
    for i in range(rows.count()):
        row = rows.nth(i)
        cells = row.locator("td, th")
        editable = row.locator("input:not([disabled]):not([readonly])")
        if editable.count() > 0 and cells.count() > 0:
            label = " ".join(cells.first.inner_text().split()).strip()
            prior_val = 0.0
            if cells.count() >= 3:
                col_2024 = cells.nth(2)
                inp_2024 = col_2024.locator("input")
                raw_2024 = inp_2024.first.input_value() if inp_2024.count() > 0 else col_2024.inner_text()
                prior_val = parse_numeric_str(raw_2024)
            editable_rows.append((label, editable.first, prior_val))

    row_targets: dict[int, float] = {}
    for item in items:
        matches = [
            (idx, lbl, inp, p24)
            for idx, (lbl, inp, p24) in enumerate(editable_rows)
            if lbl.lower() == item.sijilat_label.lower()
        ]

        if not matches:
            all_labels = [lbl for lbl, _, _ in editable_rows]
            close = difflib.get_close_matches(item.sijilat_label, all_labels, n=1, cutoff=0.75)
            if close:
                matches = [
                    (idx, lbl, inp, p24)
                    for idx, (lbl, inp, p24) in enumerate(editable_rows)
                    if lbl == close[0]
                ]

        if not matches:
            raise RuntimeError(f"Could not locate P&L row '{item.sijilat_label}'.")

        chosen_idx, matched_label, _, _ = matches[-1] if (len(matches) > 1 and "Expenses" in item.section) else matches[0]
        row_targets[chosen_idx] = round(row_targets.get(chosen_idx, 0.0) + item.amount, 2)

    for idx, (lbl, inp, _) in enumerate(editable_rows):
        desired = row_targets.get(idx, 0.0)
        existing = parse_numeric_str(inp.input_value())
        if desired != 0.0:
            actual_box_val = enter_numeric_value(inp, desired)
            print(f"Filled [P&L] {lbl} -> box shows '{actual_box_val}'")
        elif existing != 0.0:
            enter_numeric_value(inp, 0)
            print(f"Cleared stale [P&L] {lbl} -> 0")

    print("\n=== SIJILAT INCOME STATEMENT RECONCILIATION (2025 vs 2024) ===")
    for idx, (lbl, _, v24) in enumerate(editable_rows):
        v25 = row_targets.get(idx, 0.0)
        if v25 != 0.0 or v24 != 0.0:
            flag = "  <-- CHECK ROW SHIFT" if (v25 == 0.0 or v24 == 0.0) else ""
            print(f"  {lbl:<48} | 2025: {v25:>10,.2f} | 2024: {v24:>10,.2f}{flag}")

def run_sijilat_draft(data: SijilatSubmission):
    if not data.balance_sheet_items:
        raise ValueError("No Balance Sheet items in extracted payload; aborting Sijilat fill.")

    print("\n--- Extracted Payload Summary ---")
    for item in data.balance_sheet_items:
        print(f"  [BS]  {item.section} -> {item.sijilat_label}: {item.amount}")
    for item in data.income_statement_items:
        print(f"  [P&L] {item.section} -> {item.sijilat_label}: {item.amount}")

    with sync_playwright() as p:
        browser = get_debug_browser(p)
        page = browser.contexts[0].pages[0]

        # Dismiss any alert modal if present
        ok_btn = page.locator("button, a").filter(has_text=re.compile(r"^\s*OK\s*$", re.IGNORECASE))
        if ok_btn.count() > 0 and ok_btn.first.is_visible():
            ok_btn.first.click()
            page.wait_for_timeout(400)

        # Detect which wizard screen is currently open so the script can resume from anywhere
        on_cr_page = (
            page.locator("#itemService-A:visible").count() == 0
            and page.get_by_text("Select Commercial Registration", exact=False).locator("visible=true").count() > 0
        )
        on_details_page = page.get_by_text("Annual Report Details", exact=False).locator("visible=true").count() > 0
        on_bs_page = page.locator("tr", has_text="Statement of Financial Position Logic").count() > 0
        on_pnl_page = page.locator("tr", has_text="Adminstrative Expenses").count() > 0
        on_upload_page = page.get_by_text("Upload Documents", exact=False).locator("visible=true").count() > 0

        # Step 1: Select Service
        if not any([on_cr_page, on_details_page, on_bs_page, on_pnl_page, on_upload_page]):
            if "annual-report/index.aspx" not in page.url:
                annual_report_card = page.locator("h5.card-title", has_text=re.compile(r"^\s*Annual Report\s*$"))
                if annual_report_card.count() == 0:
                    page.goto("https://www.sijilat.bh/my-account/Eservices.aspx")
                annual_report_card.click()
                click_btn(page, "LAUNCH SERVICE")
                page.wait_for_url("**/annual-report/index.aspx**", timeout=15000)

            radio_sub = page.locator("#itemService-A")
            radio_sub.wait_for(state="visible", timeout=15000)

            save_btn = page.locator("button, input[type='submit'], input[type='button'], a").filter(
                has_text=re.compile(r"SAVE AND CONTINUE", re.IGNORECASE)
            ).first

            for _ in range(12):
                if save_btn.is_visible():
                    break
                radio_sub.click(force=True)
                page.wait_for_timeout(750)

            # Click SAVE AND CONTINUE and verify Step 1 actually transitions
            for _ in range(3):
                click_btn(page, "SAVE AND CONTINUE")
                page.wait_for_timeout(1000)
                if page.locator("#itemService-A:visible").count() == 0:
                    break
            on_cr_page = True

        # Step 2a: Search & Select CR
        if on_cr_page:
            print("\n--- Selecting Commercial Registration ---")
            cr_input = find_visible_cr_input(page)
            cr_input.fill(data.cr_number)
            click_btn(page, "SEARCH")

            cr_row = page.locator("table tr", has_text=data.cr_number).first
            cr_row.wait_for(state="visible", timeout=15000)
            cr_row.locator("td").first.click()
            click_btn(page, "SELECT COMMERCIAL REGISTRATION")

            page.get_by_text("Selected Commercial Registration", exact=False).wait_for(state="visible", timeout=15000)
            click_btn(page, "SAVE AND CONTINUE")
            on_details_page = True

        # Step 2b: Annual Report Details
        if on_details_page:
            print("\n--- Filling Annual Report Details ---")
            selects = page.locator("select")
            selects.nth(0).wait_for(state="visible", timeout=15000)

            selects.nth(0).select_option(label=data.financial_year)
            selects.nth(1).select_option(label="TRUST CIRCLE FOR ACCOUNTING AND AUDIT SERVICES")
            selects.nth(2).select_option(label=data.currency)
            selects.nth(3).select_option(label="Audited")
            selects.nth(4).select_option(label=data.auditor_opinion)

            comm_radio = page.get_by_text("Commercial Companies", exact=True)
            if comm_radio.count() > 0 and comm_radio.first.is_visible():
                comm_radio.first.click()

            click_btn(page, "SAVE AND CONTINUE")
            on_bs_page = True

        # Step 2c: Financial Position Statement
        if on_bs_page:
            print("\n--- Filling Balance Sheet ---")
            fill_balance_sheet(page, data.balance_sheet_items)

            total_assets = get_table_total(page, "Total Assets")
            total_eq_liab = get_table_total(page, "Total Equity and Liabilities")
            print(f"Live Sijilat Totals -> Total Assets: {total_assets} | Total Equity & Liabilities: {total_eq_liab}")

            if round(total_assets, 2) != round(total_eq_liab, 2):
                raise RuntimeError(f"Live Sijilat totals unbalanced: {total_assets} != {total_eq_liab}")

            click_btn(page, "SAVE AND CONTINUE")
            on_pnl_page = True

        # Step 2d: Income Statement
        if on_pnl_page:
            print("\n--- Filling Income Statement ---")
            fill_income_statement(page, data.income_statement_items)
            click_btn(page, "SAVE AND CONTINUE")

        # Step 3: Open 'Attach Document' modal & pre-select 'Annual Report *' for the auditor
        print("\n--- Opening Upload Documents Modal ---")
        click_btn(page, "ATTACH DOCUMENT")
        try:
            doc_select = page.locator(".modal select, select").last
            doc_select.wait_for(state="visible", timeout=5000)
            doc_select.select_option(label="Annual Report *")
        except Exception:
            pass

        print("\n[DONE - HANDING OVER TO HUMAN AUDITOR]")
        print("1. Drop/select the signed Audit Report PDF (< 2MB) in the modal.")
        print("2. Click UPLOAD -> SAVE AND CONTINUE -> Review all figures -> SUBMIT.")


if __name__ == "__main__":
    import sys
    import tkinter as tk
    from tkinter import filedialog

    if len(sys.argv) > 1:
        pdf_file = sys.argv[1]
    else:
        root = tk.Tk()
        root.withdraw()
        pdf_file = filedialog.askopenfilename(
            title="Select Signed Audit Report PDF",
            filetypes=[("PDF Files", "*.pdf")],
        )

    if not pdf_file:
        print("No PDF selected. Exiting.")
        sys.exit(0)

    submission_data = extract_sijilat_data(pdf_file)
    run_sijilat_draft(submission_data)