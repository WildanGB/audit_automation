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


def parse_sijilat_sections(page: Page) -> dict[str, dict[str, any]]:
    footer_to_section = {
        "total non-current assets": "Non-Current Assets",
        "total current assets": "Current Assets",
        "total equity": "Equity",
        "total non-current liabilities": "Non-Current Liabilities",
        "total current liabilities": "Current Liabilities",
    }

    sections: dict[str, dict[str, any]] = {}
    current_bucket: dict[str, any] = {}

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
            current_bucket[first_cell] = editable.first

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

    for item in items:
        bucket = sections.get(item.section, {})
        if not bucket:
            raise RuntimeError(f"Section '{item.section}' not found. Parsed: {list(sections.keys())}")

        target_input = None
        matched_label = None
        for live_label, inp in bucket.items():
            if live_label.lower() == item.sijilat_label.lower():
                target_input = inp
                matched_label = live_label
                break

        if target_input is None:
            close = difflib.get_close_matches(item.sijilat_label, list(bucket.keys()), n=1, cutoff=0.75)
            if close:
                matched_label = close[0]
                target_input = bucket[matched_label]

        if target_input is None:
            raise RuntimeError(f"Could not locate '{item.sijilat_label}' inside '{item.section}'.")

        actual_box_val = enter_numeric_value(target_input, item.amount)
        print(f"Filled [{item.section}] {matched_label} -> box shows '{actual_box_val}'")


def fill_income_statement(page: Page, items: list):
    page.locator("tr", has_text="Adminstrative Expenses").wait_for(state="visible", timeout=15000)

    editable_rows = []
    rows = page.locator("table tr")
    for i in range(rows.count()):
        row = rows.nth(i)
        editable = row.locator("input:not([disabled]):not([readonly])")
        if editable.count() > 0:
            label = " ".join(row.locator("td, th").first.inner_text().split()).strip()
            editable_rows.append((label, editable.first))

    for item in items:
        matches = [(lbl, inp) for lbl, inp in editable_rows if lbl.lower() == item.sijilat_label.lower()]

        if not matches:
            all_labels = [lbl for lbl, _ in editable_rows]
            close = difflib.get_close_matches(item.sijilat_label, all_labels, n=1, cutoff=0.75)
            if close:
                matches = [(lbl, inp) for lbl, inp in editable_rows if lbl == close[0]]

        if not matches:
            raise RuntimeError(f"Could not locate P&L row '{item.sijilat_label}'.")

        if len(matches) > 1 and "Expenses" in item.section:
            matched_label, target_input = matches[-1]
        else:
            matched_label, target_input = matches[0]

        actual_box_val = enter_numeric_value(target_input, item.amount)
        print(f"Filled [{item.section}] {matched_label} -> box shows '{actual_box_val}'")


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
        on_cr_page = page.get_by_text("Commercial Registration Details", exact=False).count() > 0
        on_details_page = page.get_by_text("Annual Report Details", exact=False).count() > 0
        on_bs_page = page.locator("tr", has_text="Statement of Financial Position Logic").count() > 0
        on_pnl_page = page.locator("tr", has_text="Adminstrative Expenses").count() > 0
        on_upload_page = page.get_by_text("Upload Documents", exact=False).count() > 0

        # Step 1: Select Service (only if not already inside Step 2 or Step 3)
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

            click_btn(page, "SAVE AND CONTINUE")
            on_cr_page = True

        # Step 2a: Search & Select CR
        if on_cr_page:
            print("\n--- Selecting Commercial Registration ---")
            cr_input = page.get_by_placeholder("Commercial Registration Number").first
            cr_input.wait_for(state="visible", timeout=15000)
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
            page.locator("select").nth(0).wait_for(state="visible", timeout=15000)

            # Log visible selects & text/date inputs on Step 2b to verify across different CR types
            selects = page.locator("select")
            selects.nth(0).select_option(label=data.financial_year)
            selects.nth(1).select_option(label="TRUST CIRCLE FOR ACCOUNTING AND AUDIT SERVICES")
            selects.nth(2).select_option(label=data.currency)
            selects.nth(3).select_option(label="Audited")
            selects.nth(4).select_option(label=data.auditor_opinion)

            # Fill Audit Date or Financial Year End input if present on this CR's form
            for inp_label, date_val in [
                ("Audit Date", data.audit_report_date),
                ("Report Date", data.audit_report_date),
                ("Financial Year End", data.financial_year_end_date),
            ]:
                date_inp = page.locator(
                    f"input[placeholder*='{inp_label}' i], input[aria-label*='{inp_label}' i]"
                ).first
                if date_inp.count() > 0 and date_inp.is_visible():
                    date_inp.fill(date_val)
                    date_inp.press("Tab")
                    print(f"Filled [{inp_label}] -> {date_val}")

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