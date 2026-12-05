import re
import difflib
from playwright.sync_api import Page, Browser
from sem_map import extract_sijilat_data, SijilatSubmission, get_ready_upload_pdf, validate_submission
from postpone_letter import PostponeLetter
import browsers
import confirm

def click_btn(page: Page, label: str):
    pattern = re.compile(re.escape(label), re.IGNORECASE)
    # First VISIBLE match, so a hidden button left in the DOM by another wizard step is never picked
    btn = page.locator("button, input[type='submit'], input[type='button'], a").filter(has_text=pattern).locator("visible=true").first
    btn.wait_for(state="visible", timeout=15000)
    btn.scroll_into_view_if_needed()
    page.wait_for_timeout(250)
    btn.click()

_NAME_NOISE = {"w", "l", "wll", "bsc", "co", "company", "spc", "the", "closed", "c"}


def _name_words(name: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", name.lower().replace(".", ""))
    return [w for w in words if w not in _NAME_NOISE]


def company_name_matches(expected: str, page_text: str) -> bool:
    """True if every distinctive word of the company name from the PDF appears in the Sijilat text."""
    wanted = _name_words(expected)
    shown = set(_name_words(page_text))
    return bool(wanted) and all(w in shown for w in wanted)


def cr_pattern(cr_number: str) -> re.Pattern:
    """The CR as a whole number, so '12345' never matches '123456'."""
    return re.compile(rf"(?<!\d){re.escape(cr_number)}(?!\d)")


def check_company(shown_text: str, company_name: str, cr_number: str):
    shown = " ".join(shown_text.split())
    if company_name_matches(company_name, shown):
        print(f"[OK] Company name on Sijilat matches the PDF: {company_name}")
        return
    confirm.require(
        "Check the company",
        f"The PDF says '{company_name}' (CR {cr_number}), but the Sijilat row reads:\n{shown}",
    )


def check_resumed_draft(page: Page, company_name: str, cr_number: str):
    """When resuming part-way through a wizard, make sure the open draft belongs to this PDF's company."""
    text = page.locator("body").inner_text()
    if cr_pattern(cr_number).search(text) and company_name_matches(company_name, text):
        print(f"[OK] The open Sijilat draft shows CR {cr_number} and {company_name}.")
        return
    confirm.require(
        "Check the open draft",
        f"An application is already open, and its page does not show both CR {cr_number} and "
        f"'{company_name}'. Is this draft for that company and this PDF's year?",
    )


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

def read_box(input_box) -> float:
    """Strict read of a filled box: unreadable content is an error, not zero."""
    raw = input_box.input_value().strip().replace(",", "")
    if raw in ("", "-"):
        return 0.0
    if raw.startswith("(") and raw.endswith(")"):
        return -float(raw[1:-1])
    return float(raw)


def verify_boxes(entries: list[tuple[str, any, float]]):
    """Re-reads every box after filling; entries are (description, input, intended value)."""
    wrong = []
    for name, inp, intended in entries:
        try:
            actual = read_box(inp)
        except ValueError:
            wrong.append(f"{name}: unreadable '{inp.input_value()}', intended {intended:,.2f}")
            continue
        if abs(actual - intended) > 0.005:
            wrong.append(f"{name}: shows {actual:,.2f}, intended {intended:,.2f}")
    if wrong:
        raise RuntimeError("Sijilat boxes do not hold the intended figures:\n" + "\n".join(wrong))
    print(f"[OK] Re-read {len(entries)} boxes; all match the intended figures.")


def match_row_label(wanted: str, labels: list[str]) -> str | None:
    """Exact (case-insensitive) match, or a close one that a person has approved."""
    for label in labels:
        if label.lower() == wanted.lower():
            return label
    close = difflib.get_close_matches(wanted, labels, n=1, cutoff=0.75)
    if not close:
        return None
    confirm.require("Check a guessed row", f"Sijilat has no row '{wanted}'. Use '{close[0]}' instead?")
    return close[0]


_NET_RESULT_RE = re.compile(
    r"^(total )?net (profit|loss|income)\b|^(total )?(profit|loss)\b.*\b(year|period)\b", re.IGNORECASE
)


def check_site_net_result(page: Page, expected: float):
    """Compares Sijilat's own net profit/(loss) total, if the page shows one, with the PDF."""
    rows = page.locator("table tr")
    for i in range(rows.count()):
        row = rows.nth(i)
        cells = row.locator("td, th")
        if cells.count() < 2 or row.locator("input:not([disabled]):not([readonly])").count() > 0:
            continue
        label = " ".join(cells.first.inner_text().split())
        if not _NET_RESULT_RE.search(label):
            continue
        box = cells.nth(1).locator("input")
        raw = box.first.input_value() if box.count() > 0 else cells.nth(1).inner_text()
        if re.search(r"\d", raw) and abs(parse_numeric_str(raw) - expected) <= 0.05:
            print(f"[OK] Sijilat '{label}' = {raw.strip()} matches the PDF.")
        else:
            confirm.require("Net result differs", f"Sijilat shows '{label}' = '{raw}', but the PDF says {expected:,.2f}.")
        return
    confirm.require(
        "Check the net result",
        f"No net profit/loss total was recognised on this Sijilat page. The PDF says {expected:,.2f}. "
        "Check the figures on screen.",
    )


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

        matched_label = match_row_label(item.sijilat_label, list(bucket.keys()))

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
                        confirm.require(
                            "Move a figure to last year's row",
                            f"[{item.section}] {item.amount:,.2f}: use '{prior_matches[0]}' (it has the prior-year "
                            f"balance) instead of '{matched_label}'?",
                        )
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

    verify_boxes([
        (f"[{sec_name}] {lbl}", inp, target_amounts[sec_name].get(lbl, 0.0))
        for sec_name, rows_map in sections.items()
        for lbl, (inp, _) in rows_map.items()
    ])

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
    row_sections: dict[int, str] = {}
    all_labels = [lbl for lbl, _, _ in editable_rows]
    for item in items:
        matched = match_row_label(item.sijilat_label, all_labels)
        if matched is None:
            raise RuntimeError(f"Could not locate P&L row '{item.sijilat_label}'.")

        indices = [idx for idx, lbl in enumerate(all_labels) if lbl == matched]
        chosen_idx = indices[-1] if "Expenses" in item.section else indices[0]
        if row_sections.setdefault(chosen_idx, item.section) != item.section:
            raise RuntimeError(f"Income and expense figures both map to the single Sijilat row '{matched}'.")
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

    verify_boxes([(f"[P&L] {lbl}", inp, row_targets.get(idx, 0.0)) for idx, (lbl, inp, _) in enumerate(editable_rows)])

    print("\n=== SIJILAT INCOME STATEMENT RECONCILIATION (2025 vs 2024) ===")
    for idx, (lbl, _, v24) in enumerate(editable_rows):
        v25 = row_targets.get(idx, 0.0)
        if v25 != 0.0 or v24 != 0.0:
            flag = "  <-- CHECK ROW SHIFT" if (v25 == 0.0 or v24 == 0.0) else ""
            print(f"  {lbl:<48} | 2025: {v25:>10,.2f} | 2024: {v24:>10,.2f}{flag}")

def select_option_fuzzy(select_loc, target: str):
    """Instant exact-or-substring dropdown selection (no 30s exact-match stall)."""
    options = select_loc.locator("option").evaluate_all(
        "els => els.map(o => ({val: o.value, text: o.innerText.trim()}))"
    )
    def norm(text: str) -> str:
        return " ".join(text.replace("*", " ").lower().split())

    wanted = norm(target)
    matches = [o for o in options if norm(o["text"]) == wanted]
    if not matches:
        # Whole words only: 'Qualified' must never pick 'Unqualified'
        word_re = re.compile(rf"(?<!\w){re.escape(wanted)}(?!\w)")
        matches = [o for o in options if word_re.search(norm(o["text"]))]
    if len(matches) == 1:
        select_loc.select_option(value=matches[0]["val"])
        return

    problem = "Several options match" if matches else "Could not match"
    raise RuntimeError(f"{problem} '{target}' in dropdown options: {[o['text'] for o in options]}")


def upload_annual_report_pdf(page: Page, pdf_path: str, doc_type: str = "Annual Report"):
    """
    Automates Step 3 (Upload Documents).
    Scopes to '.modal-content' (not '.modal-body') so the modal footer's UPLOAD button is visible.
    doc_type is the Document Type option to pick ('Annual Report' or 'Postpone Letter').
    """
    doc_type_low = doc_type.lower()
    doc_type_pattern = re.compile(re.escape(doc_type), re.IGNORECASE)
    upload_ready_path = get_ready_upload_pdf(pdf_path)
    print(f"\n--- Uploading Stored File: {upload_ready_path} ---")

    # 1. Open the Attach Document modal
    attach_btn = page.locator("button, input[type='button'], a").filter(
        has_text=re.compile(r"(ATTACH|ADD)\s*DOCUMENT", re.IGNORECASE)
    ).locator("visible=true").first
    attach_btn.wait_for(state="visible", timeout=15000)
    print("[UPLOAD 1/4] Clicking ATTACH DOCUMENT...")
    attach_btn.click()
    page.wait_for_timeout(1000)

    # Locate the visible Document Type <select> containing the wanted document type
    doc_select = None
    for _ in range(15):
        visible_selects = page.locator("select:visible")
        for idx in range(visible_selects.count()):
            cand = visible_selects.nth(idx)
            opts = cand.locator("option").evaluate_all(
                "els => els.map(o => o.innerText.trim().toLowerCase())"
            )
            if any(doc_type_low in o for o in opts):
                doc_select = cand
                break
        if doc_select is not None:
            break
        page.wait_for_timeout(300)

    if doc_select is None:
        raise RuntimeError(f"Upload modal opened, but Document Type dropdown with '{doc_type}' was not found.")

    # Match modal-content or role=dialog (NOT modal-body) so header, body, and footer are all included
    modal = doc_select.locator("xpath=ancestor::*[contains(@class,'modal-content') or @role='dialog'][1]")
    container = modal if modal.count() > 0 else page

    # 2. Select the document type (e.g. 'Annual Report *') instantaneously by option value
    print(f"[UPLOAD 2/4] Selecting '{doc_type}'...")
    select_option_fuzzy(doc_select, doc_type)
    page.wait_for_timeout(800)

    # 3. Attach the stored PDF directly to <input type='file'>
    print("[UPLOAD 3/4] Attaching PDF file...")
    file_input = container.locator("input[type='file']").first
    if file_input.count() == 0:
        file_input = page.locator("input[type='file']").last

    if file_input.count() > 0:
        file_input.set_input_files(upload_ready_path)
    else:
        picker_trigger = container.locator("button, label, a, input[type='button']").filter(
            has_text=re.compile(r"Choose\s*File|Browse|Select\s*File|Upload\s*File", re.IGNORECASE)
        ).locator("visible=true").first
        with page.expect_file_chooser(timeout=10000) as fc_info:
            picker_trigger.click()
        fc_info.value.set_files(upload_ready_path)

    page.wait_for_timeout(1000)

    # 4. Click the modal's confirm button (in modal-footer) unless attaching already auto-uploaded
    uploaded_row = page.locator("table tr", has_text=doc_type_pattern).first
    if not uploaded_row.is_visible():
        btn_pattern = re.compile(r"^\s*(UPLOAD|ATTACH|ADD|SAVE|SUBMIT|OK|CONFIRM)(\s+DOCUMENT|\s+FILE)?\s*$", re.IGNORECASE)
        confirm_btn = container.locator("button, input[type='submit'], input[type='button'], a").filter(
            has_text=btn_pattern
        ).locator("visible=true").last

        if confirm_btn.count() == 0:
            confirm_btn = page.locator(".modal-footer button:visible, .modal-footer a:visible").last

        if confirm_btn.count() == 0:
            btn_texts = container.locator("button:visible, a:visible, input[type='button']:visible, input[type='submit']:visible").evaluate_all(
                "els => els.map(e => (e.innerText || e.value || '').trim()).filter(Boolean)"
            )
            raise RuntimeError(f"Could not find modal confirm button. Visible buttons: {btn_texts}")

        btn_label = (confirm_btn.inner_text() or confirm_btn.get_attribute("value") or "").strip()
        print(f"[UPLOAD 4/4] Clicking '{btn_label}' (enabled={confirm_btn.is_enabled()})...")
        confirm_btn.click()

    uploaded_row.wait_for(state="visible", timeout=15000)
    page.wait_for_timeout(800)

    click_btn(page, "SAVE AND CONTINUE")
    page.get_by_text("Review Application", exact=False).wait_for(state="visible", timeout=15000)

def run_sijilat_draft(data: SijilatSubmission, pdf_path: str | None = None):
    if pdf_path is None:
        pdf_path = pick_pdf_file()

    if not data.balance_sheet_items:
        raise ValueError("No Balance Sheet items in extracted payload; aborting Sijilat fill.")

    print("\n--- Extracted Payload Summary ---")
    for item in data.balance_sheet_items:
        print(f"  [BS]  {item.section} -> {item.sijilat_label}: {item.amount}")
    for item in data.income_statement_items:
        print(f"  [P&L] {item.section} -> {item.sijilat_label}: {item.amount}")

    validate_submission(data)

    with browsers.connect() as browser:
        page = get_sijilat_page(browser)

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

        if any([on_details_page, on_bs_page, on_pnl_page, on_upload_page]) and not on_cr_page:
            check_resumed_draft(page, data.company_name, data.cr_number)

        # Step 2a: Search & Select CR
        if on_cr_page:
            print("\n--- Selecting Commercial Registration ---")
            cr_input = find_visible_cr_input(page)
            cr_input.fill(data.cr_number)
            click_btn(page, "SEARCH")

            cr_row = page.locator("table tr", has_text=cr_pattern(data.cr_number)).first
            cr_row.wait_for(state="visible", timeout=15000)
            check_company(cr_row.inner_text(), data.company_name, data.cr_number)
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
            select_option_fuzzy(selects.nth(4), data.auditor_opinion)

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
            check_site_net_result(page, data.reported_net_profit)
            click_btn(page, "SAVE AND CONTINUE")

        # Step 3: Attach, upload, and advance to Review Application
        upload_annual_report_pdf(page, pdf_path)

        print("\n[DONE - READY FOR FINAL REVIEW]")
        print("All figures and the Annual Report PDF have been uploaded.")
        print("Review the summary on Sijilat and click SUBMIT when ready.")

# ----------------------------------------------------------------------------------------------
# Postpone / Extension letter flow
#   Step 1: Annual Report service -> 'Annual Report Postpone Letter'
#   Step 2: CR search + select, Multinational Enterprise = No, Year + Audit firm
#   Step 3: Upload the letter as 'Postpone Letter', then stop on Review and Submit
# ----------------------------------------------------------------------------------------------
ESERVICES_URL = "https://www.sijilat.bh/my-account/Eservices.aspx"
SIJILAT_HOST = "sijilat.bh"
AUDIT_FIRM_NAME = "TRUST CIRCLE FOR ACCOUNTING AND AUDIT SERVICES"
POSTPONE_SERVICE_LABEL = "Annual Report Postpone Letter"
POSTPONE_DOC_TYPE = "Postpone Letter"
POSTPONE_SERVICE_RADIO = "#itemService-P"  # Submission is #itemService-A, Status Enquiry (the default) is #itemService-E
PART_OF_MULTINATIONAL = False  # answer to 'Does the company constitute a part of a Multinational Enterprise?'

_ATTACH_BTN_RE = re.compile(r"(ATTACH|ADD)\s*DOCUMENT", re.IGNORECASE)
_SAVE_CONTINUE_RE = re.compile(r"SAVE AND CONTINUE", re.IGNORECASE)
_CR_PLACEHOLDER_RE = re.compile(r"Commercial Registration|CR\s*No|CR\s*Number", re.IGNORECASE)


_SERVICE_RADIOS_JS = """() => [...document.querySelectorAll("input[type='radio']")].map((r, i) => {
    const b = r.getBoundingClientRect();
    const lab = r.id ? document.querySelector('label[for="' + r.id + '"]') : null;
    return {idx: i, id: r.id, name: r.name, value: r.value, checked: r.checked,
            x: b.x, y: b.y, w: b.width, h: b.height,
            label_for_text: lab ? lab.innerText.replace(/\\s+/g, ' ').trim() : ''};
})"""


_LOGIN_BTN_RE = re.compile(r"^\s*(lock\s*)?(E-KEY\s*2\.0\s*|GCC\s*)?LOG\s*IN\s*$", re.IGNORECASE)


def get_sijilat_page(browser: Browser) -> Page:
    """
    Returns the Sijilat tab the user is looking at, brought to the front.

    browser.contexts[0].pages[0] is just the first tab the browser opened. With several tabs open it is usually a
    background tab, and browsers pause animation frames in background tabs, so Playwright's
    'visible, enabled and stable' check on a click never finishes (Locator.click: Timeout 30000ms exceeded).
    """
    pages = [pg for ctx in browser.contexts for pg in ctx.pages]

    def visibility(pg: Page) -> str:
        try:
            return pg.evaluate("document.visibilityState")
        except Exception:
            return "unknown"

    sijilat = [pg for pg in pages if SIJILAT_HOST in pg.url]
    front = [pg for pg in sijilat if visibility(pg) == "visible"]
    if front:
        page = front[-1]
    elif sijilat:
        page = sijilat[-1]
    else:
        page = browser.contexts[0].new_page()
        page.goto(ESERVICES_URL)
    page.bring_to_front()
    page.wait_for_timeout(300)
    print(f"[TAB] Using Sijilat tab: {page.url.split('?')[0]}  ({len(pages)} tab(s) open)")
    return page


def raise_if_logged_out(page: Page):
    """Sijilat shows LOGIN / E-KEY 2.0 LOGIN buttons only when the session has expired."""
    login_btns = page.locator("button, a").filter(has_text=_LOGIN_BTN_RE).locator("visible=true")
    if login_btns.count() > 0:
        raise RuntimeError(
            f"Sijilat is logged out in the automation {browsers.selected} window (the session has expired).\n"
            "Log in again with eKey in that window, then click '1. Extract & Start Sijilat' again."
        )


def _visible_save_continue(page: Page):
    return page.locator("button, input[type='submit'], input[type='button'], a").filter(
        has_text=_SAVE_CONTINUE_RE
    ).locator("visible=true")


def _select_postpone_service(page: Page):
    """
    Ticks 'Annual Report Postpone Letter' on Step 1 the same way the annual-report flow ticks '#itemService-A':
    a forced click on the radio <input> itself ('#itemService-P'). The label text is never clicked -- on
    Sijilat the labels are not wired to their radios, so clicking the text does nothing. The result is
    verified from the page: the radio is checked, SAVE AND CONTINUE is showing, and the default Status
    Enquiry search form ('Start Your Search') is gone.
    """
    status_form = page.get_by_text("Start Your Search", exact=False).locator("visible=true")
    save_btn = _visible_save_continue(page)

    # Primary path -- identical to the annual-report flow, just with the Postpone radio's id.
    # Status Enquiry is ticked by default and shows no SAVE AND CONTINUE button until this radio is clicked.
    radio_p = page.locator(POSTPONE_SERVICE_RADIO)
    try:
        radio_p.wait_for(state="visible", timeout=15000)
    except Exception:
        radio_p = None
    if radio_p is not None:
        for _ in range(12):
            if radio_p.is_checked() and save_btn.count() > 0 and status_form.count() == 0:
                print(f"Service option selected -> radio {POSTPONE_SERVICE_RADIO}")
                return
            radio_p.click(force=True)
            page.wait_for_timeout(750)
        print(f"[WARN] Clicking {POSTPONE_SERVICE_RADIO} did not take effect; trying the radio next to the label text...")

    # Fallback if Sijilat ever renames the radio: the radio sitting immediately left of the label text
    pattern = re.compile(rf"^\s*{re.escape(POSTPONE_SERVICE_LABEL)}\s*$", re.IGNORECASE)
    text_el = page.get_by_text(pattern).locator("visible=true").first
    text_el.wait_for(state="visible", timeout=15000)
    text_el.scroll_into_view_if_needed()
    page.wait_for_timeout(300)

    all_radios = page.locator("input[type='radio']")

    def snapshot():
        return page.evaluate(_SERVICE_RADIOS_JS)

    def describe(info) -> str:
        return ", ".join(
            f"[{r['idx']}] id='{r['id']}' checked={r['checked']} x={r['x']:.0f} y={r['y']:.0f} label-for='{r['label_for_text']}'"
            for r in info
        )

    def candidates():
        """Radios on the same line as the text: the nearest one to its left first, then the rest (never Submission)."""
        box = text_el.bounding_box()
        if not box:
            return [], None
        text_cy = box["y"] + box["height"] / 2
        row = [
            r for r in snapshot()
            if r["w"] > 0 and r["h"] > 0 and abs((r["y"] + r["h"] / 2) - text_cy) <= max(30, box["height"])
        ]
        service_group = [r for r in row if r["id"].lower().startswith("itemservice")]
        if service_group:
            row = service_group
        left = sorted((r for r in row if r["x"] + r["w"] / 2 <= box["x"] + 5), key=lambda r: -r["x"])
        ordered = left[:1] + [r for r in sorted(row, key=lambda r: r["x"]) if r not in left[:1]]
        return [r for r in ordered if r["id"] != "itemService-A"], box

    def is_postpone_selected(idx: int | None) -> bool:
        if status_form.count() > 0 or save_btn.count() == 0:
            return False
        return idx is None or all_radios.nth(idx).is_checked()

    for attempt in range(6):  # the page wires up its radio handlers a moment after it renders
        cands, box = candidates()
        for cand in cands:
            if is_postpone_selected(cand["idx"]):
                print(f"Service option selected -> radio #{cand['id'] or cand['idx']}")
                return
            all_radios.nth(cand["idx"]).click(force=True)
            if _wait_until(page, lambda: is_postpone_selected(cand["idx"]), timeout_ms=2500, step_ms=250):
                print(f"Service option selected -> radio #{cand['id'] or cand['idx']}")
                return
            if all_radios.nth(cand["idx"]).is_checked() and status_form.count() > 0:
                continue  # this circle belongs to Status Enquiry; try the next one

        if not cands and box:
            # Custom-drawn radio with no measurable <input>: click where the circle is drawn, left of the text
            page.mouse.click(max(box["x"] - 22, 1), box["y"] + box["height"] / 2)
            if _wait_until(page, lambda: is_postpone_selected(None), timeout_ms=2500, step_ms=250):
                print("Service option selected -> clicked the circle left of the label")
                return
        page.wait_for_timeout(750)

    raise RuntimeError(
        "Could not select the 'Annual Report Postpone Letter' service option on Step 1.\n"
        f"Status Enquiry form showing: {status_form.count() > 0} | SAVE AND CONTINUE showing: {save_btn.count() > 0}\n"
        f"Radios on page: {describe(snapshot())}"
    )


def _on_postpone_step1(page: Page) -> bool:
    pattern = re.compile(rf"^\s*{re.escape(POSTPONE_SERVICE_LABEL)}\s*$", re.IGNORECASE)
    return page.get_by_text(pattern).locator("visible=true").count() > 0


def _on_postpone_step2(page: Page) -> bool:
    """Step 2 of the postpone wizard: CR search box and the Multinational Enterprise question on one page."""
    return (
        not _on_postpone_step1(page)
        and page.get_by_placeholder(_CR_PLACEHOLDER_RE).locator("visible=true").count() > 0
        and page.get_by_text("Multinational Enterprise", exact=False).locator("visible=true").count() > 0
    )


def _on_upload_step(page: Page) -> bool:
    return (
        page.locator("button, input[type='button'], a").filter(has_text=_ATTACH_BTN_RE).locator("visible=true").count()
        > 0
    )


def _wait_until(page: Page, check, timeout_ms: int = 15000, step_ms: int = 400) -> bool:
    waited = 0
    while waited <= timeout_ms:
        if check():
            return True
        page.wait_for_timeout(step_ms)
        waited += step_ms
    return False


def _find_select_with_option(page: Page, option_pattern: re.Pattern, timeout_ms: int = 15000):
    """Returns the first visible, enabled <select> that has an option matching the pattern (waits for AJAX fills)."""
    waited = 0
    while waited <= timeout_ms:
        visible_selects = page.locator("select:visible:not([disabled])")
        for idx in range(visible_selects.count()):
            cand = visible_selects.nth(idx)
            texts = cand.locator("option").evaluate_all("els => els.map(o => o.innerText.trim())")
            if any(option_pattern.search(t) for t in texts):
                return cand
        page.wait_for_timeout(400)
        waited += 400
    return None


def _selected_text(select_loc) -> str:
    return select_loc.evaluate("s => s.selectedIndex >= 0 ? s.options[s.selectedIndex].innerText.trim() : ''")


def _set_multinational_answer(page: Page, is_multinational: bool):
    """Ticks Yes/No under 'Does the company constitute a part of a Multinational Enterprise?'."""
    wanted = "yes" if is_multinational else "no"
    by_id = page.locator(f"#isPartOfMultinational-{wanted}")
    if by_id.count() > 0:
        if not by_id.first.is_checked():
            by_id.first.click(force=True)
            page.wait_for_timeout(500)
        if by_id.first.is_checked():
            print(f"Multinational Enterprise -> {wanted.title()}")
            return
    radios = page.locator(
        "xpath=(//*[contains(normalize-space(text()),'Multinational Enterprise')])[last()]"
        "/following::input[@type='radio'][position()<=2]"
    )
    for idx in range(radios.count()):
        radio = radios.nth(idx)
        label = radio.evaluate(
            """r => {
                const byFor = r.id ? document.querySelector('label[for="' + r.id + '"]') : null;
                const lbl = byFor || r.closest('label') || r.nextElementSibling || r.parentElement;
                return ((lbl && lbl.innerText) || r.value || '').trim().toLowerCase();
            }"""
        )
        if label == wanted or label.startswith(wanted):
            if radio.is_checked():
                print(f"Multinational Enterprise: '{wanted.title()}' already selected.")
                return
            radio.click(force=True)
            page.wait_for_timeout(500)
            if not radio.is_checked():
                radio_id = radio.get_attribute("id")
                if radio_id:
                    page.locator(f"label[for='{radio_id}']").first.click()
                    page.wait_for_timeout(500)
            if radio.is_checked():
                print(f"Multinational Enterprise: selected '{wanted.title()}'.")
                return
            break
    print(f"[CHECK] Could not find the Multinational Enterprise Yes/No option; please confirm it is set to '{wanted.title()}'.")


def _unfilled_fields(page: Page) -> list[str]:
    """Lists visible, enabled dropdowns still on their 'Select ...' placeholder, so a new Sijilat field is reported by name."""
    return page.evaluate(
        """() => {
            const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
            const nameOf = e => {
                const byFor = e.id ? document.querySelector('label[for="' + e.id + '"]') : null;
                const lbl = byFor || e.closest('label');
                const txt = (lbl && lbl.innerText) || e.placeholder || e.getAttribute('aria-label') || e.name || e.id || e.tagName;
                return txt.replace(/\\s+/g, ' ').trim();
            };
            const out = [];
            document.querySelectorAll('select').forEach(e => {
                if (!visible(e) || e.disabled || e.readOnly) return;
                if (e.tagName === 'SELECT') {
                    if (e.options.length > 1 && e.selectedIndex <= 0 && /^\\s*(select|choose|--|$)/i.test(e.options[0].innerText))
                        out.push('dropdown: ' + (nameOf(e) || e.options[0].innerText.trim()));
                }
            });
            return out;
        }"""
    )


def _visible_validation_messages(page: Page) -> list[str]:
    return page.evaluate(
        """() => {
            const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
            const sel = '.invalid-feedback, .text-danger, .error, .field-validation-error, .alert-danger, .validation-summary-errors, [role="alert"]';
            const out = new Set();
            document.querySelectorAll(sel).forEach(e => {
                const t = (e.innerText || '').replace(/\\s+/g, ' ').trim();
                if (visible(e) && t.length > 2 && t !== '*') out.add(t.slice(0, 200));
            });
            return [...out];
        }"""
    )


def _popup_message(page: Page) -> str:
    """Text of a visible Sijilat (SweetAlert) popup, e.g. 'This CR has already applied for postponement twice'."""
    popup = page.locator(".swal2-popup:visible")
    if popup.count() == 0:
        return ""
    return " ".join(popup.first.inner_text().split())


def _launch_annual_report_service(page: Page):
    """Opens the Annual Report wizard from wherever the tab is: its landing page, E-Services, or anywhere else."""
    launch_btn = page.locator("a, button").filter(has_text=re.compile(r"^\s*Launch Service", re.IGNORECASE)).locator(
        "visible=true"
    )
    on_annual_landing = (
        "landing-page.aspx" in page.url
        and page.get_by_text(re.compile(r"Annual Financial Report|Annual Report", re.IGNORECASE))
        .locator("visible=true")
        .count()
        > 0
        and launch_btn.count() > 0
    )

    if not on_annual_landing:
        card = page.locator("h5.card-title", has_text=re.compile(r"^\s*Annual Report\s*$")).locator("visible=true")
        if card.count() == 0:
            page.goto(ESERVICES_URL)
            page.wait_for_load_state("domcontentloaded")
            page.wait_for_timeout(1000)
        raise_if_logged_out(page)
        try:
            card.first.wait_for(state="visible", timeout=20000)
        except Exception:
            raise RuntimeError(f"The 'Annual Report' service card was not found on {page.url.split('?')[0]}.")
        print("Opening the Annual Report service...")
        card.first.scroll_into_view_if_needed()
        card.first.click()
        launch_btn.first.wait_for(state="visible", timeout=20000)

    raise_if_logged_out(page)
    print("Clicking LAUNCH SERVICE...")
    launch_btn.first.scroll_into_view_if_needed()
    launch_btn.first.click()
    page.wait_for_url("**/annual-report/index.aspx**", timeout=20000)


def run_sijilat_postpone(data: PostponeLetter, pdf_path: str):
    """Files a Postpone/Extension letter up to the Review and Submit screen (never clicks SUBMIT)."""
    print("\n--- Postpone Letter Summary ---")
    print(f"  Company : {data.company_name}")
    print(f"  CR      : {data.cr_full}  (searching Sijilat for {data.cr_number})")
    print(f"  Year    : {data.financial_year}" + (f"  (year end {data.financial_year_end})" if data.financial_year_end else ""))
    if data.expected_completion_date:
        print(f"  Audit report expected by: {data.expected_completion_date}")

    with browsers.connect() as browser:
        page = get_sijilat_page(browser)
        raise_if_logged_out(page)

        # Dismiss any alert modal if present
        ok_btn = page.locator("button, a").filter(has_text=re.compile(r"^\s*OK\s*$", re.IGNORECASE))
        if ok_btn.count() > 0 and ok_btn.first.is_visible():
            ok_btn.first.click()
            page.wait_for_timeout(400)

        # Step 1: Select Service. Anything other than Step 1/Step 2 of this wizard (e.g. the previous
        # letter's review screen) starts a fresh application, so one company's draft is never reused for another.
        on_step2 = _on_postpone_step2(page)
        if not on_step2:
            if not _on_postpone_step1(page):
                _launch_annual_report_service(page)

            print("\n--- Selecting 'Annual Report Postpone Letter' ---")
            _select_postpone_service(page)

            # Click SAVE AND CONTINUE and verify Step 1 actually transitions
            for _ in range(3):
                if _visible_save_continue(page).count() == 0:
                    break  # already left Step 1
                click_btn(page, "SAVE AND CONTINUE")
                if _wait_until(page, lambda: not _on_postpone_step1(page), timeout_ms=5000):
                    break
            if not _wait_until(page, lambda: _on_postpone_step2(page), timeout_ms=15000):
                raise RuntimeError(
                    "After choosing 'Annual Report Postpone Letter', the CR search page did not open. "
                    f"URL={page.url}"
                )

        # Step 2a: Search & Select CR
        print("\n--- Selecting Commercial Registration ---")
        cr_input = find_visible_cr_input(page)
        cr_input.fill(data.cr_number)
        click_btn(page, "SEARCH")

        any_cr_row = page.locator("table tr", has_text=cr_pattern(data.cr_number)).first
        try:
            any_cr_row.wait_for(state="visible", timeout=15000)
        except Exception:
            raise RuntimeError(
                f"CR {data.cr_number} did not appear in Sijilat's search results. Check the CR in the letter, "
                "and that this company is linked to your Sijilat account."
            )
        exact_row = page.locator("table tr", has_text=data.cr_full).first
        cr_row = exact_row if exact_row.count() > 0 and exact_row.is_visible() else any_cr_row
        print(f"Selecting row: {' | '.join(cr_row.inner_text().split())}")
        check_company(cr_row.inner_text(), data.company_name, data.cr_full)

        cr_row.locator("td").first.click()
        page.wait_for_timeout(500)
        row_radio = cr_row.locator("input[type='radio'], input[type='checkbox']")
        if row_radio.count() > 0 and not row_radio.first.is_checked():
            row_radio.first.click(force=True)
            page.wait_for_timeout(500)

        # The annual-report flow needs a 'SELECT COMMERCIAL REGISTRATION' click; do it here too if the button exists
        select_cr_btn = page.locator("button, input[type='submit'], input[type='button'], a").filter(
            has_text=re.compile(r"SELECT COMMERCIAL REGISTRATION", re.IGNORECASE)
        ).locator("visible=true")
        if _wait_until(page, lambda: select_cr_btn.count() > 0, timeout_ms=6000):
            select_cr_btn.first.click()
            page.get_by_text("Selected Commercial Registration", exact=False).locator("visible=true").first.wait_for(
                state="visible", timeout=15000
            )
        # Selecting a CR makes Sijilat load its year end and reset the Year dropdown; let that finish first
        fye_loaded = page.get_by_placeholder(re.compile(r"Financial Year End", re.IGNORECASE)).locator("visible=true")
        _wait_until(page, lambda: fye_loaded.count() > 0 and fye_loaded.first.input_value().strip() != "", timeout_ms=6000)
        page.wait_for_timeout(1000)

        # Step 2b: Multinational Enterprise + Annual Report Details
        print("\n--- Filling Annual Report Details ---")
        _set_multinational_answer(page, PART_OF_MULTINATIONAL)

        year_select = _find_select_with_option(page, re.compile(r"^\s*20\d{2}\s*$"))
        if year_select is None:
            raise RuntimeError("Could not find the Year dropdown under Annual Report Details.")
        year_options = year_select.locator("option").evaluate_all("els => els.map(o => o.innerText.trim())")
        if data.financial_year not in year_options:
            raise RuntimeError(
                f"Year {data.financial_year} is not offered by Sijilat for CR {data.cr_number} "
                f"(available: {[o for o in year_options if o[:2] == '20']}). "
                "The annual report or a postpone letter for that year may already have been filed."
            )
        select_option_fuzzy(year_select, data.financial_year)
        page.wait_for_timeout(800)
        print(f"Year -> {_selected_text(year_select)}")

        firm_select = _find_select_with_option(page, re.compile(r"TRUST\s+CIRCLE", re.IGNORECASE))
        if firm_select is None:
            raise RuntimeError(f"Could not find '{AUDIT_FIRM_NAME}' in the Audit firm dropdown.")
        select_option_fuzzy(firm_select, AUDIT_FIRM_NAME)
        page.wait_for_timeout(800)
        print(f"Audit firm -> {_selected_text(firm_select)}")

        # Sijilat sets the Year itself when a CR is selected, so make sure our choice is still there
        for _ in range(3):
            if _selected_text(year_select) == data.financial_year:
                break
            print(f"[WARN] Year dropdown changed to '{_selected_text(year_select)}'; setting {data.financial_year} again.")
            select_option_fuzzy(year_select, data.financial_year)
            page.wait_for_timeout(1000)
        if _selected_text(year_select) != data.financial_year:
            raise RuntimeError(f"Sijilat keeps resetting the Year dropdown to '{_selected_text(year_select)}'.")

        # Cross-check Sijilat's own (read-only) Financial Year End against the letter
        fye_box = page.get_by_placeholder(re.compile(r"Financial Year End", re.IGNORECASE)).locator("visible=true")
        if fye_box.count() > 0:
            site_fye = fye_box.first.input_value().strip()
            if site_fye:
                print(f"Financial Year End on Sijilat -> {site_fye}")
                if data.financial_year_end and re.sub(r"\D", "", site_fye)[:4] != re.sub(r"\D", "", data.financial_year_end):
                    print(
                        f"[CHECK] Sijilat's Financial Year End ({site_fye}) differs from the letter "
                        f"({data.financial_year_end}). Confirm the year before submitting."
                    )

        leftovers = _unfilled_fields(page)
        for field in leftovers:
            print(f"[CHECK] Field left empty on Annual Report Details -> {field}")

        click_btn(page, "SAVE AND CONTINUE")
        _wait_until(page, lambda: _on_upload_step(page) or bool(_popup_message(page)), timeout_ms=20000)
        popup_text = _popup_message(page)
        if popup_text and not _on_upload_step(page):
            raise RuntimeError(
                f"Sijilat refused the postpone request for CR {data.cr_full}, year {data.financial_year}:\n{popup_text}"
            )
        if not _on_upload_step(page):
            raise RuntimeError(
                "Sijilat did not move on to Upload Documents after the Annual Report Details step.\n"
                f"Messages on page: {_visible_validation_messages(page) or 'none found'}\n"
                f"Fields still empty: {leftovers or 'none found'}"
            )

        # Step 3: Attach the letter as 'Postpone Letter', upload, and advance to Review and Submit
        upload_annual_report_pdf(page, pdf_path, doc_type=POSTPONE_DOC_TYPE)

        print("\n[DONE - READY FOR FINAL REVIEW]")
        print(f"{data.letter_type} letter for {data.company_name} (CR {data.cr_full}, year {data.financial_year}) is uploaded.")
        print("Review the summary on Sijilat and click SUBMIT when ready.")


def pick_pdf_file() -> str:
    if len(sys.argv) > 1 and os.path.isfile(sys.argv[1]):
        return os.path.abspath(sys.argv[1])

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    selected = filedialog.askopenfilename(
        title="Select Client Audit Report PDF",
        filetypes=[("PDF Files", "*.pdf")],
    )
    root.destroy()
    if not selected:
        raise SystemExit("No PDF selected. Exiting.")
    return os.path.abspath(selected)


if __name__ == "__main__":
    import sys
    import tkinter as tk
    from tkinter import filedialog

    pdf_path = pick_pdf_file()
    submission_data = extract_sijilat_data(pdf_path)
    run_sijilat_draft(submission_data, pdf_path)