import os
import re
import sys
import difflib
import datetime as dt
from dataclasses import dataclass
from typing import Callable
from playwright.sync_api import Page, Browser, Error as PlaywrightError
from sem_map import extract_sijilat_data, SijilatSubmission, get_ready_upload_pdf
from postpone_letter import PostponeLetter
import browsers
import messages
import review
import runlog
from messages import UserMessage


def goto(page: Page, url: str):
    """
    Opens a Sijilat page. Sijilat often redirects or reloads while a page is opening (for example right after
    an eKey sign-in), which makes the browser report the load as aborted. That is not an error: wait for
    whatever page it settled on and try again, and only give up after three attempts.
    """
    for attempt in range(3):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            return
        except PlaywrightError as e:
            if attempt == 2:
                raise
            print(f"[RETRY] Sijilat interrupted the page load ({str(e).splitlines()[0][:120]}); trying again...")
            try:
                page.wait_for_load_state("domcontentloaded", timeout=15000)
            except PlaywrightError:
                pass
            if url.split("?")[0].lower() in page.url.lower():
                return
            page.wait_for_timeout(1500)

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
    """The CR number already matched exactly; a different name is usually a spelling difference, so it is listed."""
    shown = " ".join(shown_text.split())
    if company_name_matches(company_name, shown):
        print(f"[OK] Company name on Sijilat matches the PDF: {company_name}")
        return
    review.add(review.COMPANY,
               f"The report is for '{company_name}' (CR {cr_number}), and Sijilat's row for that CR reads "
               f"'{shown}'. Make sure this is the same company.")


def cr_context(page_text: str, cr_number: str) -> str:
    """
    The line showing the CR, to quote a name difference on the checklist. When that line holds only the CR
    (e.g. 'CR No: 12345-1'), the name is usually on the next line, so that is added.
    """
    lines = [" ".join(line.split()) for line in page_text.splitlines()]
    lines = [line for line in lines if line]
    for i, line in enumerate(lines):
        if cr_pattern(cr_number).search(line):
            words = re.findall(r"[a-z]{2,}", cr_pattern(cr_number).sub("", line).lower())
            if not [w for w in words if w not in ("cr", "no", "number", "commercial", "registration")]:
                line = " ".join(lines[i:i + 2])
            return line[:200]
    return ""


def draft_matches(page: Page, company_name: str, cr_number: str) -> bool:
    """
    An application already open part-way is continued only if it shows this report's CR exactly. A different
    spelling of the name does not start a second application: it goes on the checklist, as on the CR step.
    """
    text = page.locator("body").inner_text()
    if not cr_pattern(cr_number).search(text):
        return False
    if not company_name_matches(company_name, text):
        check_company(cr_context(text, cr_number), company_name, cr_number)
    return True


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
    print(f"[DETAIL] No CR search box found on {page.url}. Visible inputs: {inputs_info}")
    raise UserMessage("The app could not find the Commercial Registration search box on Sijilat.\n\n"
                      "Look at the Sijilat window: if a message is showing, close it. " + messages.RETRY)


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


def verify_boxes(entries: list[tuple[str, any, float]], page_name: str):
    """Re-reads every box after filling; any box that does not show the intended figure goes on the checklist."""
    wrong = 0
    for name, inp, intended in entries:
        try:
            actual = read_box(inp)
            shown = review.money(actual)
        except ValueError:
            actual, shown = None, f"'{inp.input_value()}'"
        if actual is None or abs(actual - intended) > 0.005:
            wrong += 1
            review.add(page_name, f"Row '{name}' shows {shown} on Sijilat, but the app entered "
                                  f"{review.money(intended)}. Correct the box.")
    if not wrong:
        print(f"[OK] Re-read {len(entries)} boxes; all match the intended figures.")


def write_boxes(boxes: list[tuple[str, any, float]], page_name: str, keep_typed: bool) -> list:
    """
    Puts the app's figure in each box and returns the boxes to re-read. With keep_typed (an application that was
    already open), a box holding some other non-zero figure may have been corrected by hand: it is left alone
    and listed on the checklist, so pressing 1 again never undoes a person's correction.
    """
    to_verify = []
    for name, inp, desired in boxes:
        existing = parse_numeric_str(inp.input_value())
        if abs(existing - desired) <= 0.005:
            to_verify.append((name, inp, desired))
            continue
        if keep_typed and existing != 0.0:
            print(f"[KEPT] {name}: left {existing} as it was (the app's figure is {desired})")
            if desired != 0.0:
                review.add(page_name, f"'{name}' shows {review.money(existing)} on Sijilat, but the report gives "
                                      f"{review.money(desired)}. The app left the box as it was, in case it was "
                                      "corrected by hand. Check which is right.")
            else:
                review.add(page_name, f"'{name}' shows {review.money(existing)} on Sijilat, but the app has no "
                                      "figure from the report for that row. The app left the box as it was, in case "
                                      "it was entered by hand. Check it is right.")
            continue
        shown = enter_numeric_value(inp, desired)
        print(f"{'Filled' if desired else 'Cleared stale'} {name} -> box shows '{shown}'")
        to_verify.append((name, inp, desired))
    return to_verify


def match_row_label(wanted: str, labels: list[str], page_name: str) -> str | None:
    """Exact (case-insensitive) match, or the closest row, which is then put on the checklist."""
    for label in labels:
        if label.lower() == wanted.lower():
            return label
    close = difflib.get_close_matches(wanted, labels, n=1, cutoff=0.75)
    if not close:
        return None
    review.add(page_name, f"Sijilat has no row '{wanted}', so the figure was entered in '{close[0]}'. "
                          "Check it belongs there.")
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
            review.add(review.INCOME, f"Sijilat's '{label}' shows {raw.strip() or 'nothing'}, but the report's "
                                      f"profit for the year is {review.money(expected)}.")
        return
    print(f"[INFO] No profit total recognised on this Sijilat page; the report says {review.money(expected)}.")


def get_table_total(page: Page, row_label: str) -> float:
    pattern = re.compile(rf"^\s*{re.escape(row_label)}\s*$", re.IGNORECASE)
    cell = page.locator("td", has_text=pattern).first.locator("xpath=following-sibling::td[1]")
    val_text = cell.inner_text().strip().replace(",", "")
    if val_text.startswith("(") and val_text.endswith(")"):
        return -float(val_text[1:-1])
    return float(val_text)


def fill_balance_sheet(page: Page, items: list, keep_typed: bool = False):
    """Fills the balance sheet. keep_typed: the application was already open, so keep figures a person may have typed."""
    page.locator("tr", has_text="Statement of Financial Position Logic").wait_for(state="visible", timeout=15000)
    sections = parse_sijilat_sections(page)
    nonzero_2024 = sum(1 for sec in sections.values() for _, p24 in sec.values() if p24 != 0.0)
    print(f"[2024 CHECK] Sijilat loaded {nonzero_2024} non-zero 2024 comparative rows.")
    if nonzero_2024 == 0:
        print("[WARN] 2024 column is all 0s (likely opened via 'Edit' from Review screen); synonym alignment skipped.")
    target_amounts: dict[str, dict[str, float]] = {sec: {} for sec in sections}

    for item in items:
        bucket = sections.get(item.section, {})
        matched_label = match_row_label(item.sijilat_label, list(bucket.keys()), review.BALANCE_SHEET) if bucket else None
        if matched_label is None:
            print(f"[DETAIL] Row '{item.sijilat_label}' not found in '{item.section}'. Sections: {list(sections.keys())}")
            review.add(review.BALANCE_SHEET,
                       f"The app could not find the row '{item.sijilat_label}' under {item.section}. Enter "
                       f"{review.money(item.amount)} there by hand.")
            continue

        # Snap to the prior-year (2024) Sijilat row if this row has 0 in 2024 and a synonym holds the 2024 balance
        if bucket[matched_label][1] == 0.0:
            for group in SYNONYM_GROUPS:
                if matched_label in group:
                    prior_matches = [
                        lbl for lbl in group
                        if lbl in bucket and bucket[lbl][1] != 0.0
                    ]
                    if len(prior_matches) == 1 and prior_matches[0] != matched_label:
                        review.add(review.BALANCE_SHEET,
                                   f"{review.money(item.amount)} was entered in '{prior_matches[0]}' (where last "
                                   f"year's figure is) instead of '{matched_label}'. Check that is the right row.")
                        matched_label = prior_matches[0]
                    break

        target_amounts[item.section][matched_label] = round(
            target_amounts[item.section].get(matched_label, 0.0) + item.amount, 2
        )

    # Write 2025 values; stale boxes go to 0 unless a person may have typed them (keep_typed)
    boxes = [
        (f"{lbl} ({sec_name})", inp, target_amounts[sec_name].get(lbl, 0.0))
        for sec_name, rows_map in sections.items()
        for lbl, (inp, _) in rows_map.items()
    ]
    verify_boxes(write_boxes(boxes, review.BALANCE_SHEET, keep_typed), review.BALANCE_SHEET)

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

def fill_income_statement(page: Page, items: list, keep_typed: bool = False):
    """Fills the income statement. keep_typed: as for fill_balance_sheet."""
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
        matched = match_row_label(item.sijilat_label, all_labels, review.INCOME)
        if matched is None:
            review.add(review.INCOME, f"The app could not find the row '{item.sijilat_label}'. Enter "
                                      f"{review.money(item.amount)} there by hand.")
            continue

        indices = [idx for idx, lbl in enumerate(all_labels) if lbl == matched]
        chosen_idx = indices[-1] if "Expenses" in item.section else indices[0]
        if row_sections.setdefault(chosen_idx, item.section) != item.section:
            review.add(review.INCOME, f"An income figure and an expense figure both belong in the row '{matched}'; "
                                      f"{review.money(item.amount)} was not entered. Enter it by hand.")
            continue
        row_targets[chosen_idx] = round(row_targets.get(chosen_idx, 0.0) + item.amount, 2)

    boxes = [(lbl, inp, row_targets.get(idx, 0.0)) for idx, (lbl, inp, _) in enumerate(editable_rows)]
    verify_boxes(write_boxes(boxes, review.INCOME, keep_typed), review.INCOME)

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


def _attach_by_hand(doc_type: str, path: str) -> str:
    return (f"The app could not attach the file on Sijilat's Upload Documents page.\n\n"
            f"In the Sijilat window: click ATTACH DOCUMENT, choose '{doc_type}', attach this file, then click "
            f"SAVE AND CONTINUE:\n{path}")


def _too_big_to_attach(doc_type: str, path: str) -> str:
    """Plain steps for a file over Sijilat's 2 MB limit that the app could not make smaller."""
    done = "The figures and details" if doc_type == "Annual Report" else "The details"
    return (f"{done} are already filled in on Sijilat. Only the file is missing: the report is larger than "
            "Sijilat's 2 MB limit, and the app could not make it small enough.\n\n"
            "1. Make a smaller copy of the file, for example with a PDF tool's 'Reduce file size' or 'Compress' "
            "option, or ask the auditor for a smaller copy.\n"
            f"2. In the Sijilat window: click ATTACH DOCUMENT, choose '{doc_type}', attach the smaller copy, click "
            "UPLOAD, then click SAVE AND CONTINUE.\n"
            "3. Check the Review and Submit page before clicking SUBMIT.\n\n"
            f"The file that is too large:\n{path}")


def _pdf_names(text: str) -> list[str]:
    """File names ending in .pdf in a line of Sijilat's documents table (to compare with the report's own file)."""
    return [n.strip().lower() for n in re.findall(r"[^\\/:*?\"<>|\r\n\t]+?\.pdf\b", text, re.IGNORECASE)]


def _note_attached_file(row_text: str, doc_type: str, expected: list[str]):
    """
    A document attached earlier (an earlier run, or by hand) is kept. If its name shows on the page and is not
    this report's file, the checklist says so plainly, because a batch must never leave another report's file.
    """
    shown = _pdf_names(row_text)
    wanted = {os.path.basename(p).lower() for p in expected if p}
    if shown and not any(name in entry for name in wanted for entry in shown):
        review.add(review.UPLOAD, f"The '{doc_type}' document already attached on Sijilat is named '{shown[0]}', but "
                                  f"this report's file is '{os.path.basename(expected[0])}'. Open the attached "
                                  "document: if it is not this report, delete it and attach the right file.")


def upload_annual_report_pdf(page: Page, pdf_path: str, doc_type: str = "Annual Report") -> str | None:
    """
    Automates Step 3 (Upload Documents).
    Scopes to '.modal-content' (not '.modal-body') so the modal footer's UPLOAD button is visible.
    doc_type is the Document Type option to pick ('Annual Report' or 'Postpone Letter').
    Attaches exactly pdf_path (or its compressed copy). Returns the SHA-256 of the file attached, or None when a
    document was already attached and nothing new was attached.
    """
    doc_type_low = doc_type.lower()
    doc_type_pattern = re.compile(re.escape(doc_type), re.IGNORECASE)
    try:
        upload_ready_path = get_ready_upload_pdf(pdf_path)
    except RuntimeError as e:  # the report cannot be made small enough; everything before the upload is filled in
        print(f"[DETAIL] {e}")
        raise UserMessage(_too_big_to_attach(doc_type, pdf_path))
    print(f"\n--- Uploading Stored File: {upload_ready_path} ---")

    # Resumed on this page with the document already attached (an earlier run, or by hand): do not attach it twice
    already = page.locator("table tr", has_text=doc_type_pattern).locator("visible=true")
    if already.count() > 0 and not page.locator(".modal-content:visible, [role='dialog']:visible").count():
        print(f"[UPLOAD] A '{doc_type}' document is already attached; not attaching it again.")
        review.add(review.UPLOAD, f"A '{doc_type}' document was already attached, so the app did not attach "
                                  "it again. Open it on the review page and check it is this report.")
        _note_attached_file(" ".join(already.all_inner_texts()), doc_type, [pdf_path, upload_ready_path])
        click_btn(page, "SAVE AND CONTINUE")
        page.get_by_text("Review Application", exact=False).wait_for(state="visible", timeout=15000)
        return None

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
        raise UserMessage(_attach_by_hand(doc_type, upload_ready_path))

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

    uploaded_sha256 = runlog.file_sha256(upload_ready_path)
    run = runlog.current()
    if run:
        run.event("upload", file=os.path.basename(upload_ready_path), sha256=uploaded_sha256, name=doc_type)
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
            print(f"[DETAIL] No confirm button in the upload box. Visible buttons: {btn_texts}")
            raise UserMessage(_attach_by_hand(doc_type, upload_ready_path))

        btn_label = (confirm_btn.inner_text() or confirm_btn.get_attribute("value") or "").strip()
        print(f"[UPLOAD 4/4] Clicking '{btn_label}' (enabled={confirm_btn.is_enabled()})...")
        confirm_btn.click()

    uploaded_row.wait_for(state="visible", timeout=15000)
    page.wait_for_timeout(800)

    click_btn(page, "SAVE AND CONTINUE")
    page.get_by_text("Review Application", exact=False).wait_for(state="visible", timeout=15000)
    return uploaded_sha256

def _select_detail(select_loc, value: str, what: str, fuzzy: bool = False):
    """Sets one Annual Report Details dropdown; if Sijilat has no such option, it goes on the checklist."""
    try:
        if fuzzy:
            select_option_fuzzy(select_loc, value)
        else:
            select_loc.select_option(label=value, timeout=5000)
        return True
    except (PlaywrightError, RuntimeError) as e:
        print(f"[DETAIL] Could not set {what} to '{value}': {str(e).splitlines()[0][:200]}")
        review.add(review.DETAILS, f"{what}: the app could not choose '{value}'. Choose it by hand.")
        return False


def _reached(page: Page, wanted: str, page_name: str) -> bool:
    """
    Waits after SAVE AND CONTINUE until Sijilat shows the next page (wanted). A loading moment in between does
    not count as accepted. A Sijilat popup means the page was refused: its own words are shown to the person.
    """
    _wait_until(page, lambda: current_screen(page) == wanted or bool(_popup_message(page)) or _signed_out(page),
                timeout_ms=20000)
    if current_screen(page) == wanted:
        return True
    raise_if_logged_out(page)  # a session that ended on SAVE AND CONTINUE is not a refused page
    popup = _popup_message(page)
    if popup:
        raise UserMessage(f"Sijilat did not accept the {page_name}. Sijilat's message:\n\n{popup}\n\n"
                          "Close the message in the Sijilat window, correct the page, click SAVE AND CONTINUE there, "
                          "then press 'Start filing' to let the app fill the rest.")
    return False


# Sijilat's progress bar (ul.steps, and .mobile-steps in a narrow window) shows every step's name on every page,
# so a page is never recognised by a step name, only by controls that page alone has.
_OUTSIDE_PROGRESS_BAR = (
    "xpath=self::*[not(ancestor::ul[contains(concat(' ', normalize-space(@class), ' '), ' steps ')])"
    " and not(ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' mobile-steps ')])]"
)
_EDITABLE_BOX = "input:not([disabled]):not([readonly]):not([type='hidden'])"
_REVIEW_HEADING_RE = re.compile(r"^\s*Review Application\s*$", re.IGNORECASE)
_HAS_YEAR_OPTION_JS = "els => els.some(s => [...s.options].some(o => /^\\s*20\\d{2}\\s*$/.test(o.text)))"
WIZARD_STEPS = ("start", "cr", "details", "bs", "pnl", "upload")

BS_REFUSED = ("Sijilat did not accept the balance sheet, probably because it does not balance.\n\n"
              "Correct the figures in the Sijilat window (see the list shown), click SAVE AND CONTINUE there, then "
              "press 'Start filing' to let the app fill the rest.")


def _shows(locator) -> bool:
    """True if the locator has a visible match outside the progress bar."""
    return locator.locator(_OUTSIDE_PROGRESS_BAR).locator("visible=true").count() > 0


def _on_review_page(page: Page) -> bool:
    """Review and Submit has a 'Review Application' heading (the progress bar's step is 'Review and Submit')."""
    return _shows(page.locator("h1, h2, h3, h4", has_text=_REVIEW_HEADING_RE))


def current_screen(page: Page) -> str:
    """
    Which Annual Report wizard page Sijilat shows: review, upload, pnl, bs, details, cr, or start (Step 1,
    E-Services or anything else). Checked from the last page back, so a page that also shows an earlier
    page's figures read-only (as Review and Submit does) is never taken for that earlier page.
    """
    if _on_review_page(page):
        return "review"
    if _on_upload_step(page):
        return "upload"
    if _shows(page.locator("tr", has_text="Adminstrative Expenses").locator(_EDITABLE_BOX)):  # Sijilat's spelling
        return "pnl"
    if (_shows(page.locator("tr", has_text="Statement of Financial Position Logic"))
            and _shows(page.locator(f"table tr {_EDITABLE_BOX}"))):
        return "bs"
    if page.locator("select:visible").evaluate_all(_HAS_YEAR_OPTION_JS):
        return "details"
    if page.locator("#itemService-A:visible").count() == 0 and _shows(
            page.get_by_text("Select Commercial Registration", exact=False)):
        return "cr"
    return "start"


def _resume_from(page: Page, data: SijilatSubmission) -> str:
    """
    The wizard step to start from. An application already open is continued from the page Sijilat shows when
    it shows this report's CR. Review and Submit is a finished application, so it, or another CR, starts a new one.
    """
    screen = current_screen(page)
    print(f"[RESUME] Sijilat is showing: {screen}")
    if screen in ("start", "cr"):
        return screen
    if screen == "review":
        print("[RESUME] That is the Review and Submit page of an application already filled in; starting a new one.")
        return "start"
    if not draft_matches(page, data.company_name, data.cr_number):
        print(f"[RESUME] The open application does not show CR {data.cr_number}; starting a new one.")
        return "start"
    print(f"[RESUME] Continuing the open application for CR {data.cr_number}.")
    return screen


def _app_balance_difference(data: SijilatSubmission) -> float:
    """Total assets minus equity and liabilities in the app's own reading, added up as sem_map.figure_problems does."""
    assets = sum(x.amount for x in data.balance_sheet_items if "Assets" in x.section)
    eq_liab = sum(x.amount for x in data.balance_sheet_items
                  if x.section in ("Equity", "Non-Current Liabilities", "Current Liabilities"))
    return round(assets - eq_liab, 2)


def note_sijilat_totals(data: SijilatSubmission, total_assets: float, total_eq_liab: float):
    """
    Lists Sijilat's totals when they do not balance, unless the app's own reading is out by the same amount:
    that is one problem, already on the checklist from reading the report.
    """
    diff = round(total_assets - total_eq_liab, 2)
    if abs(diff) < 0.005:
        return
    own = _app_balance_difference(data)
    if abs(own) > 0.05 and abs(own - diff) <= 0.05:
        print(f"[INFO] Sijilat's totals are out by {diff}, as in the app's own reading (already on the checklist).")
        return
    review.add(review.BALANCE_SHEET,
               f"Sijilat's totals do not balance: total assets {review.money(total_assets)}, total "
               f"equity and liabilities {review.money(total_eq_liab)}.")


def _trusted_profit(data: SijilatSubmission, pdf_path: str) -> float:
    """
    The profit to compare with Sijilat's own total. checks.trusted_profit prefers the equity statement or cash
    flow figure, because the AI's reading of the printed profit can be the misread one. Imported here to avoid
    an import cycle; without it, the printed profit is used.
    """
    try:
        from checks import trusted_profit
    except ImportError:
        return data.reported_net_profit
    try:
        return float(trusted_profit(data, pdf_path))
    except Exception as e:  # a figure for the checklist must never stop the filing
        print(f"[DETAIL] Could not work out the report's profit from its text ({e}); using the printed profit.")
        return data.reported_net_profit


def _wait_for_upload_page(page: Page):
    """After the income statement's SAVE AND CONTINUE: wait for Upload Documents, or say why Sijilat refused."""
    _wait_until(page, lambda: _on_upload_step(page) or bool(_popup_message(page)) or _signed_out(page),
                timeout_ms=20000)
    if _on_upload_step(page):
        return
    raise_if_logged_out(page)
    then = ("click SAVE AND CONTINUE there, then press 'Start filing' to let the app fill the rest.")
    popup_text = _popup_message(page)
    if popup_text:
        raise UserMessage(f"Sijilat did not accept the income statement. Sijilat's message:\n\n{popup_text}\n\n"
                          "Close the message in the Sijilat window, correct the income statement (see the list "
                          "shown), " + then)
    print(f"[DETAIL] Messages on page: {_visible_validation_messages(page) or 'none'}")
    raise UserMessage("Sijilat did not accept the income statement.\n\nThe Sijilat window is showing the income "
                      "statement. Correct any field marked in red (see the list shown), " + then)


def run_sijilat_draft(data: SijilatSubmission, pdf_path: str | None = None, hooks: "FilingHooks | None" = None):
    """
    Fills the Annual Report wizard up to Sijilat's review page (never clicks SUBMIT).
    Doubtful figures are filled in and put on the review checklist; it only stops when Sijilat itself
    will not move on, and then says what to do in the Sijilat window.
    hooks None is single-file mode. A batch passes FilingHooks: it is told each page Sijilat accepts, and with
    hooks.batch the app checks Sijilat's saved drafts first so it never makes a second draft for one report.
    """
    if pdf_path is None:
        pdf_path = pick_pdf_file()
    progress = _Progress(hooks)

    print("\n--- Figures to enter ---")
    for item in data.balance_sheet_items:
        print(f"  [BS]  {item.section} -> {item.sijilat_label}: {item.amount}")
    for item in data.income_statement_items:
        print(f"  [P&L] {item.section} -> {item.sijilat_label}: {item.amount}")

    with browsers.connect() as browser:
        messages.step("finding the Sijilat window")
        page = get_sijilat_page(browser)
        raise_if_logged_out(page)

        # Dismiss any alert modal if present
        ok_btn = page.locator("button, a").filter(has_text=re.compile(r"^\s*OK\s*$", re.IGNORECASE))
        if ok_btn.count() > 0 and ok_btn.first.is_visible():
            ok_btn.first.click()
            page.wait_for_timeout(400)

        if progress.batch:
            start, new_application = _batch_start_annual(page, data, hooks)
        else:
            start, new_application = _resume_from(page, data), True
        first = _SCREEN_ORDER.index(start)
        resumed = first > _SCREEN_ORDER.index("cr")  # an application opened earlier: keep figures typed by hand

        def due(step: str) -> bool:
            return _SCREEN_ORDER.index(step) >= first

        # Step 1: Select Service
        if due("start"):
            messages.step("opening the Annual Report service")
            if page.locator("#itemService-A:visible").count() == 0:  # never decided by the address: every step shares it
                _launch_annual_report_service(page)

            radio_sub = page.locator("#itemService-A")
            radio_sub.wait_for(state="visible", timeout=20000)
            save_btn = _visible_save_continue(page)
            for _ in range(12):
                if save_btn.count() > 0:
                    break
                radio_sub.click(force=True)
                page.wait_for_timeout(750)

            # Click SAVE AND CONTINUE and verify Step 1 actually transitions
            for _ in range(3):
                click_btn(page, "SAVE AND CONTINUE")
                page.wait_for_timeout(1000)
                if page.locator("#itemService-A:visible").count() == 0:
                    break

        # Step 2a: Search & Select CR
        if due("cr"):
            messages.step("selecting the company (CR)")
            cr_input = find_visible_cr_input(page)
            cr_input.fill(data.cr_number)
            click_btn(page, "SEARCH")

            cr_row = page.locator("table tr", has_text=cr_pattern(data.cr_number)).first
            if not _wait_until(page, lambda: cr_row.count() > 0 and cr_row.is_visible(), timeout_ms=15000):
                raise UserMessage(
                    f"Sijilat did not find CR {data.cr_number} (read from the report) among the companies on this "
                    "eKey account.\n\nCheck the CR number in the report, and that this company is linked to your "
                    "Sijilat account.")
            check_company(cr_row.inner_text(), data.company_name, data.cr_number)
            cr_row.locator("td").first.click()
            click_btn(page, "SELECT COMMERCIAL REGISTRATION")

            page.get_by_text("Selected Commercial Registration", exact=False).wait_for(state="visible", timeout=15000)
            if new_application:
                progress.draft_started()
            click_btn(page, "SAVE AND CONTINUE")

        # Step 2b: Annual Report Details
        if due("details"):
            messages.step("filling the Annual Report Details")
            selects = page.locator("select")
            selects.nth(0).wait_for(state="visible", timeout=15000)
            progress.done("company")  # Sijilat moved on from the company page

            year_options = selects.nth(0).locator("option").evaluate_all("els => els.map(o => o.innerText.trim())")
            if data.financial_year not in year_options:
                raise UserMessage(
                    f"Sijilat does not offer the year {data.financial_year} for CR {data.cr_number}.\n\n"
                    "The annual report for that year may already have been submitted, or another application for it "
                    f"may be open. Years Sijilat offers: {', '.join(o for o in year_options if o[:2] == '20') or 'none'}.")
            _select_detail(selects.nth(0), data.financial_year, "Year")
            _select_detail(selects.nth(1), AUDIT_FIRM_NAME, "Audit firm")
            _select_detail(selects.nth(2), data.currency, "Currency")
            _select_detail(selects.nth(3), "Audited", "Report type")
            _select_detail(selects.nth(4), data.auditor_opinion, "Auditor's opinion", fuzzy=True)

            comm_radio = page.get_by_text("Commercial Companies", exact=True)
            if comm_radio.count() > 0 and comm_radio.first.is_visible():
                comm_radio.first.click()

            click_btn(page, "SAVE AND CONTINUE")
            if not _reached(page, "bs", "Annual Report Details page"):
                raise UserMessage(
                    "Sijilat did not accept the Annual Report Details page.\n\nIn the Sijilat window, fill in any "
                    "field marked in red and click SAVE AND CONTINUE. " + messages.RETRY)
            progress.done("details")

        # Step 2c: Financial Position Statement
        if due("bs"):
            messages.step("filling the balance sheet")
            fill_balance_sheet(page, data.balance_sheet_items, keep_typed=resumed)

            try:
                total_assets = get_table_total(page, "Total Assets")
                total_eq_liab = get_table_total(page, "Total Equity and Liabilities")
                print(f"Sijilat totals -> Total Assets: {total_assets} | Total Equity & Liabilities: {total_eq_liab}")
                note_sijilat_totals(data, total_assets, total_eq_liab)
            except (PlaywrightError, ValueError) as e:
                print(f"[DETAIL] Could not read Sijilat's balance sheet totals: {e}")

            click_btn(page, "SAVE AND CONTINUE")
            if not _reached(page, "pnl", "balance sheet"):
                raise UserMessage(BS_REFUSED)
            progress.done("bs")

        # Step 2d: Income Statement
        if due("pnl"):
            messages.step("filling the income statement")
            fill_income_statement(page, data.income_statement_items, keep_typed=resumed)
            check_site_net_result(page, _trusted_profit(data, pdf_path))
            click_btn(page, "SAVE AND CONTINUE")
            _wait_for_upload_page(page)
            progress.done("pnl")

        # Step 3: Attach, upload, and advance to Review Application
        if due("upload"):
            messages.step("uploading the audit report")
            if progress.active:  # a batch holds many files: attach only to this report's own application
                confirm_upload_target(page, data.cr_number, data.company_name, data.financial_year)
            uploaded = upload_annual_report_pdf(page, pdf_path)
            if uploaded:
                progress.uploaded(uploaded)
            progress.done("upload")

        save_review_evidence(page)
        progress.done("review")
        print("\n[DONE - READY FOR FINAL REVIEW]")
        print("All figures and the Annual Report PDF have been entered.")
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
        goto(page, ESERVICES_URL)
    page.bring_to_front()
    page.wait_for_timeout(300)
    print(f"[TAB] Using Sijilat tab: {page.url.split('?')[0]}  ({len(pages)} tab(s) open)")
    return page


def _signed_out(page: Page) -> bool:
    """Sijilat shows LOGIN / E-KEY 2.0 LOGIN buttons only when the session has expired."""
    try:
        return page.locator("button, a").filter(has_text=_LOGIN_BTN_RE).locator("visible=true").count() > 0
    except Exception:  # noqa: BLE001 - a page that is still loading is not a sign-out
        return False


def raise_if_logged_out(page: Page):
    """Raises the 'logged out' error (which pauses a batch) when Sijilat shows its sign-in page."""
    if _signed_out(page):
        raise RuntimeError(
            f"Sijilat is logged out in the automation {browsers.selected} window (the session has expired).\n"
            "Log in again with eKey in that window, then click 'Start filing' again."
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
    """Step 1 shows the service name as a choice; Review and Submit can show it too, as the chosen service."""
    pattern = re.compile(rf"^\s*{re.escape(POSTPONE_SERVICE_LABEL)}\s*$", re.IGNORECASE)
    return _shows(page.get_by_text(pattern)) and not _on_review_page(page)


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
    review.add(review.DETAILS, f"'Part of a Multinational Enterprise?': the app could not tick '{wanted.title()}'. "
                              "Check it by hand.")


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
            goto(page, ESERVICES_URL)
            page.wait_for_timeout(1000)
        raise_if_logged_out(page)
        try:
            card.first.wait_for(state="visible", timeout=20000)
        except Exception:
            print(f"[DETAIL] No 'Annual Report' card on {page.url.split('?')[0]}")
            raise UserMessage("The app could not find the 'Annual Report' service on Sijilat's E-Services page.\n\n"
                              "Check that you are signed in to Sijilat in the automation browser window. " + messages.RETRY)
        print("Opening the Annual Report service...")
        card.first.scroll_into_view_if_needed()
        card.first.click()
        launch_btn.first.wait_for(state="visible", timeout=20000)

    raise_if_logged_out(page)
    print("Clicking LAUNCH SERVICE...")
    launch_btn.first.scroll_into_view_if_needed()
    launch_btn.first.click()
    page.wait_for_url("**/annual-report/index.aspx**", timeout=20000)


def run_sijilat_postpone(data: PostponeLetter, pdf_path: str, hooks: "FilingHooks | None" = None):
    """
    Files a Postpone/Extension letter up to the Review and Submit screen (never clicks SUBMIT).
    hooks: as for run_sijilat_draft (None is single-file mode).
    """
    progress = _Progress(hooks)
    print("\n--- Postpone Letter Summary ---")
    print(f"  Company : {data.company_name}")
    print(f"  CR      : {data.cr_full}  (searching Sijilat for {data.cr_number})")
    print(f"  Year    : {data.financial_year}" + (f"  (year end {data.financial_year_end})" if data.financial_year_end else ""))
    if data.expected_completion_date:
        print(f"  Audit report expected by: {data.expected_completion_date}")

    with browsers.connect() as browser:
        messages.step("finding the Sijilat window")
        page = get_sijilat_page(browser)
        raise_if_logged_out(page)

        # Dismiss any alert modal if present
        ok_btn = page.locator("button, a").filter(has_text=re.compile(r"^\s*OK\s*$", re.IGNORECASE))
        if ok_btn.count() > 0 and ok_btn.first.is_visible():
            ok_btn.first.click()
            page.wait_for_timeout(400)

        # Where to start: "new" (Step 1), "step2" (company and details), "upload" or "review"
        if progress.batch:
            start, new_application = _batch_start_postpone(page, data, hooks)
        else:
            start, new_application = ("step2" if _on_postpone_step2(page) else "new"), True

        # Step 1: Select Service. Anything other than Step 1/Step 2 of this wizard (e.g. the previous
        # letter's review screen) starts a fresh application, so one company's draft is never reused for another.
        if start == "new":
            _postpone_choose_service(page)

        if start in ("new", "step2"):
            _postpone_company_and_details(page, data, progress, new_application)

        # Step 3: Attach the letter as 'Postpone Letter', upload, and advance to Review and Submit
        if start != "review":
            messages.step("uploading the letter")
            if progress.active:  # a batch holds many files: attach only to this letter's own application
                confirm_upload_target(page, data.cr_number, data.company_name, data.financial_year)
            uploaded = upload_annual_report_pdf(page, pdf_path, doc_type=POSTPONE_DOC_TYPE)
            if uploaded:
                progress.uploaded(uploaded)
            progress.done("upload")

        save_review_evidence(page)
        progress.done("review")
        print("\n[DONE - READY FOR FINAL REVIEW]")
        print(f"{data.letter_type} letter for {data.company_name} (CR {data.cr_full}, year {data.financial_year}) is uploaded.")
        print("Review the summary on Sijilat and click SUBMIT when ready.")


def _postpone_choose_service(page: Page):
    """Step 1 of the postpone wizard: open the service, tick 'Annual Report Postpone Letter', move to Step 2."""
    if not _on_postpone_step1(page):
        _launch_annual_report_service(page)

    messages.step("choosing the 'Annual Report Postpone Letter' service")
    _select_postpone_service(page)

    # Click SAVE AND CONTINUE and verify Step 1 actually transitions
    for _ in range(3):
        if _visible_save_continue(page).count() == 0:
            break  # already left Step 1
        click_btn(page, "SAVE AND CONTINUE")
        if _wait_until(page, lambda: not _on_postpone_step1(page), timeout_ms=5000):
            break
    if not _wait_until(page, lambda: _on_postpone_step2(page), timeout_ms=15000):
        print(f"[DETAIL] CR search page did not open; URL={page.url}")
        raise UserMessage("After choosing 'Annual Report Postpone Letter', Sijilat did not open the company "
                          "search page.\n\nLook at the Sijilat window: if a message is showing, close it. "
                          + messages.RETRY)


def _postpone_company_and_details(page: Page, data: PostponeLetter, progress: "_Progress", new_application: bool):
    """Step 2 of the postpone wizard: the company (CR), Multinational Enterprise and Year/Audit firm, one page."""
    # Step 2a: Search & Select CR
    messages.step("selecting the company (CR)")
    cr_input = find_visible_cr_input(page)
    cr_input.fill(data.cr_number)
    click_btn(page, "SEARCH")

    any_cr_row = page.locator("table tr", has_text=cr_pattern(data.cr_number)).first
    try:
        any_cr_row.wait_for(state="visible", timeout=15000)
    except Exception:
        raise UserMessage(
            f"Sijilat did not find CR {data.cr_number} (read from the letter) among the companies on this eKey "
            "account.\n\nCheck the CR number in the letter, and that this company is linked to your Sijilat account."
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
    if new_application:
        progress.draft_started()
    # Selecting a CR makes Sijilat load its year end and reset the Year dropdown; let that finish first
    fye_loaded = page.get_by_placeholder(re.compile(r"Financial Year End", re.IGNORECASE)).locator("visible=true")
    _wait_until(page, lambda: fye_loaded.count() > 0 and fye_loaded.first.input_value().strip() != "", timeout_ms=6000)
    page.wait_for_timeout(1000)

    # Step 2b: Multinational Enterprise + Annual Report Details
    messages.step("filling the Annual Report Details")
    _set_multinational_answer(page, PART_OF_MULTINATIONAL)

    year_select = _find_select_with_option(page, re.compile(r"^\s*20\d{2}\s*$"))
    if year_select is None:
        raise UserMessage("The app could not find the Year list on Sijilat's Annual Report Details page.\n\n" + messages.RETRY)
    year_options = year_select.locator("option").evaluate_all("els => els.map(o => o.innerText.trim())")
    if data.financial_year not in year_options:
        raise UserMessage(
            f"Sijilat does not offer the year {data.financial_year} for CR {data.cr_number}.\n\n"
            "The annual report or a postpone letter for that year may already have been submitted. Years Sijilat "
            f"offers: {', '.join(o for o in year_options if o[:2] == '20') or 'none'}."
        )
    select_option_fuzzy(year_select, data.financial_year)
    page.wait_for_timeout(800)
    print(f"Year -> {_selected_text(year_select)}")

    firm_select = _find_select_with_option(page, re.compile(r"TRUST\s+CIRCLE", re.IGNORECASE))
    if firm_select is None:
        review.add(review.DETAILS, f"Audit firm: '{AUDIT_FIRM_NAME}' was not in Sijilat's list. Choose it by hand.")
    elif _select_detail(firm_select, AUDIT_FIRM_NAME, "Audit firm", fuzzy=True):  # a doubt goes on the checklist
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
        review.add(review.DETAILS, f"Year: Sijilat kept changing it to '{_selected_text(year_select)}'. "
                                  f"It should be {data.financial_year}.")

    # Cross-check Sijilat's own (read-only) Financial Year End against the letter
    fye_box = page.get_by_placeholder(re.compile(r"Financial Year End", re.IGNORECASE)).locator("visible=true")
    if fye_box.count() > 0:
        site_fye = fye_box.first.input_value().strip()
        if site_fye:
            print(f"Financial Year End on Sijilat -> {site_fye}")
            if data.financial_year_end and re.sub(r"\D", "", site_fye)[:4] != re.sub(r"\D", "", data.financial_year_end):
                review.add(review.DETAILS, f"Sijilat's financial year end ({site_fye}) differs from the letter "
                                          f"({data.financial_year_end}). Confirm the year.")

    leftovers = _unfilled_fields(page)
    for field_name in leftovers:
        review.add(review.DETAILS, f"A field was left empty: {field_name}. Fill it in by hand.")

    click_btn(page, "SAVE AND CONTINUE")
    _wait_until(page, lambda: _on_upload_step(page) or bool(_popup_message(page)) or _signed_out(page),
                timeout_ms=20000)
    if not _on_upload_step(page):
        raise_if_logged_out(page)
    popup_text = _popup_message(page)
    if popup_text and not _on_upload_step(page):
        raise UserMessage(
            f"Sijilat did not accept the postpone request for CR {data.cr_full}, year {data.financial_year}. "
            f"Sijilat's message:\n\n{popup_text}"
        )
    if not _on_upload_step(page):
        print(f"[DETAIL] Messages on page: {_visible_validation_messages(page) or 'none'}; empty: {leftovers or 'none'}")
        raise UserMessage(
            "Sijilat did not accept the Annual Report Details page.\n\nIn the Sijilat window, fill in any field "
            "marked in red and click SAVE AND CONTINUE. " + messages.RETRY
        )
    progress.done("company")
    progress.done("details")


# ----------------------------------------------------------------------------------------------
# Batch filing: Sijilat's saved drafts, and the hooks a batch uses to follow each report's progress
#   Sijilat keeps every unfinished application as a draft on its Annual Report page (CR No. | Submission Date |
#   Financial Year | Commercial Name | Application Status | Action). Unfinished ones read 'Fill in'; the CR No.
#   is a link that opens the draft. A batch files every report as a draft and a person submits them later.
# ----------------------------------------------------------------------------------------------
BATCH_STEPS = ("company", "details", "bs", "pnl", "upload", "review")
_FIGURE_STEPS = ("details", "bs", "pnl")  # wizard pages a resumed draft may need to go back to
_SCREEN_ORDER = WIZARD_STEPS + ("review",)
_STEP_PAGE_NAMES = {"details": review.DETAILS, "bs": review.BALANCE_SHEET, "pnl": review.INCOME}
_FILL_IN_RE = re.compile(r"^\s*fill[\s-]*in\s*$", re.IGNORECASE)
_LABELLED_CR_RE = re.compile(r"\bCR\s*(?:No\.?|Number)?\s*[:#.]?\s*(\d{3,8})(?:-\d+)?", re.IGNORECASE)
_BACK_BTN_RE = re.compile(r"^\s*(BACK|PREVIOUS)\s*$", re.IGNORECASE)
_drafts_page_saved: set[str] = set()  # run ids whose drafts page HTML is already in the evidence folder


@dataclass
class FilingHooks:
    """
    How a batch follows one report's filing. Every callback is optional; a failing callback is logged and never
    stops the filing (a Stop still does).
    """
    step_done: Callable[[str], None] = lambda step: None  # "company","details","bs","pnl","upload","review"
    draft_started: Callable[[], None] = lambda: None  # once the CR has been selected in a NEW application
    continue_own_draft: bool = False  # this batch created this report's draft earlier and may continue it
    steps_done: tuple[str, ...] = ()  # steps already finished in an earlier attempt of this report
    batch: bool = False  # batch rules: never create a second draft for the same CR + year
    uploaded: Callable[[str], None] = lambda sha256: None  # SHA-256 of the file attached on Upload Documents
    draft_seq: str = ""  # Sijilat's id (anulSeq) of this report's own draft, when an earlier attempt opened it
    draft_opened: Callable[[str], None] = lambda seq: None  # the id of the draft opened as this report's own


class _Progress:
    """Passes progress to the hooks, once per step; does nothing in single-file mode (no hooks)."""

    def __init__(self, hooks: FilingHooks | None):
        self.hooks = hooks
        self.active = hooks is not None
        self.batch = bool(hooks and hooks.batch)
        self._reported = set(hooks.steps_done) if hooks else set()

    def _call(self, fn, *args):
        try:
            fn(*args)
        except Exception as e:  # noqa: BLE001 - keeping the batch's notes must never stop a filing
            print(f"[DETAIL] Batch progress note failed: {e}")

    def done(self, step: str):
        if self.active and step not in self._reported:
            self._reported.add(step)
            self._call(self.hooks.step_done, step)

    def draft_started(self):
        if self.active:
            self._call(self.hooks.draft_started)

    def uploaded(self, sha256: str):
        if self.active:
            self._call(self.hooks.uploaded, sha256)


@dataclass
class DraftRow:
    """
    One line of Sijilat's drafts table. row_index is its place in the list list_drafts returned. seq, app_type
    and status_code come from the table's own (DataTables) row data when the page has it, else they are empty:
    seq is Sijilat's id of the application (anulSeq), app_type 'A' (annual report) or 'P' (postpone letter),
    which look the same in the visible table.
    """
    cr: str
    date: str
    year: str
    name: str
    status: str
    row_index: int
    seq: str = ""
    app_type: str = ""
    status_code: str = ""

    @property
    def is_fill_in(self) -> bool:
        """'Fill in' (code 1610) is Sijilat's status for an application that was never submitted."""
        if self.status_code:
            return self.status_code == "1610"
        return bool(_FILL_IN_RE.match(self.status))

    def is_type(self, app_type: str) -> bool:
        """False only when the row is known to be the other kind of application (annual report vs letter)."""
        return not (self.app_type and app_type) or self.app_type.strip().upper() == app_type.upper()

    def has_year(self, year: str) -> bool:
        return bool(re.search(rf"(?<!\d){re.escape(year)}(?!\d)", self.year))

    def when(self) -> dt.datetime | None:
        return _draft_date(self.date)


class DraftExists(UserMessage):
    """Sijilat already holds a draft for this report that this batch did not make. The report needs a person."""


class DraftsUnreadable(UserMessage):
    """The drafts table could not be read. A batch then starts nothing rather than risk a second draft."""


def _drafts_unreadable() -> DraftsUnreadable:
    return DraftsUnreadable(
        "The app could not read Sijilat's list of saved drafts (on Sijilat's Annual Report page), so it did not "
        "start a new application: that could leave a second draft for the same report.\n\n"
        "Check that the Sijilat window shows the Annual Report page with its list of applications, then press "
        f"'{messages.START_BUTTON}' again.")


def _draft_exists_text(cr: str, year: str, count: int) -> str:
    if count == 1:
        return (f"Sijilat already has a draft for CR {cr}, year {year}, that this batch did not make, so the app did "
                "not start another one.\n\nFinish that draft by hand from Sijilat's Annual Report page (open it by "
                f"its CR number), or delete it there and press '{messages.START_BUTTON}' to include this report.")
    return (f"Sijilat already has {count} drafts for CR {cr}, year {year}, that this batch did not make, so the app "
            "did not start another one.\n\nOn Sijilat's Annual Report page, keep one and delete the others (Action: "
            "DELETE), then finish it by hand; or delete them all and press "
            f"'{messages.START_BUTTON}' to include this report.")


_DATE_DMY_RE = re.compile(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})")
_DATE_YMD_RE = re.compile(r"(\d{4})[/.-](\d{1,2})[/.-](\d{1,2})")
_DATE_NAMED_RE = re.compile(r"(\d{1,2})[\s-]([A-Za-z]{3})[A-Za-z]*[\s,-]+(\d{4})")
_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp][Mm])?")


def _draft_date(text: str) -> dt.datetime | None:
    """Sijilat's Submission Date (day first, as written in Bahrain), with its time when shown; None if unreadable."""
    text = text or ""
    try:
        if m := _DATE_YMD_RE.search(text):
            y, mo, d = (int(g) for g in m.groups())
        elif m := _DATE_DMY_RE.search(text):
            d, mo, y = (int(g) for g in m.groups())
        elif m := _DATE_NAMED_RE.search(text):
            d, y = int(m.group(1)), int(m.group(3))
            mo = dt.datetime.strptime(m.group(2).title(), "%b").month
        else:
            return None
        when = dt.datetime(y, mo, d)
    except ValueError:
        return None
    if t := _TIME_RE.search(text[m.end():]):
        hour, minute, second = int(t.group(1)), int(t.group(2)), int(t.group(3) or 0)
        if t.group(4):
            hour = hour % 12 + (12 if t.group(4).lower() == "pm" else 0)
        if hour < 24 and minute < 60 and second < 60:
            when = when.replace(hour=hour, minute=minute, second=second)
    return when


def most_recent(rows: list[DraftRow]) -> DraftRow:
    """
    The newest draft by its date; rows without a readable date count as oldest. Ties go to the higher Sijilat id
    (a later application) when known, else keep table order.
    """
    return max(rows, key=lambda r: (r.when() or dt.datetime.min, int(r.seq) if r.seq.isdigit() else -1,
                                    -r.row_index))


# Finds the drafts table by its column headings, wherever on the page it is. With DataTables' scrolling the
# headings sit in a separate table, so the rows are read from the table under them.
_DRAFTS_TABLE_JS = r"""() => {
  const norm = s => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const tables = [...document.querySelectorAll('table')];
  const found = [];
  for (const t of tables) {
    const heads = [...t.querySelectorAll('thead th, thead td')].map(th => norm(th.textContent));
    const find = test => heads.findIndex(test);
    const cols = {cr: find(h => /\bcr\b|commercial registration/.test(h)), date: find(h => /date/.test(h)),
                  year: find(h => /year/.test(h) && !/\bend\b/.test(h)), name: find(h => /name/.test(h)),
                  status: find(h => /status/.test(h))};
    if (cols.cr < 0 || cols.year < 0 || cols.status < 0) continue;
    let body = t;
    const head = t.closest('.dataTables_scrollHead, .dt-scroll-head');
    if (head && head.parentElement) {
      const b = head.parentElement.querySelector('.dataTables_scrollBody table, .dt-scroll-body table');
      if (b) body = b;
    }
    const visible = !!(body.offsetWidth || body.offsetHeight || body.getClientRects().length);
    found.push({index: tables.indexOf(body), cols: cols, visible: visible,
                best: heads.some(h => /application status/.test(h))});
  }
  return found.find(f => f.best) || found[0] || null;
}"""

# Rows of the page shown, as text (hidden responsive columns included); 'dom' is the row's place in tbody.
# 'data' is the row's own DataTables data when the page has it (Sijilat's list does: anulSeq, anulAppTyp, fnYear,
# status ...), which tells apart drafts that look the same and annual reports from postpone letters.
_DRAFT_ROWS_JS = r"""(t, cols) => {
  const need = Math.max(cols.cr, cols.year, cols.status);
  let dt = null;
  try {
    const $ = window.jQuery, f = $ && $.fn && $.fn.dataTable;
    if (f && typeof f.isDataTable === 'function') {
      const el = f.isDataTable(t) ? t
        : [...document.querySelectorAll('table[id^="tblAnnualReportList_"]')].find(x => f.isDataTable(x));
      if (el) dt = $(el).DataTable();
    }
  } catch (e) { dt = null; }
  const out = [];
  [...t.querySelectorAll(':scope > tbody > tr')].forEach((tr, i) => {
    if (tr.classList.contains('child')) return;
    const cells = [...tr.children].map(td => (td.textContent || '').replace(/\s+/g, ' ').trim());
    let data = null;
    try {
      const d = dt ? dt.row(tr).data() : null;
      if (d && typeof d === 'object') {
        data = {};
        for (const k in d) if (d[k] == null || ['string', 'number', 'boolean'].includes(typeof d[k]))
          data[k] = d[k] == null ? '' : String(d[k]);
      }
    } catch (e) { data = null; }
    if (cells.length > need || (data && data.crNo)) out.push({dom: i, cells: cells, data: data});
  });
  return out;
}"""

_DT_DISABLED_JS = ("e => e.classList.contains('disabled') || e.getAttribute('aria-disabled') === 'true' "
                   "|| e.hasAttribute('disabled')")


class _DraftsTable:
    """Sijilat's drafts table (a DataTables table: search box, 10 rows a page, Previous/Next)."""

    def __init__(self, page: Page, table, cols: dict):
        self.page = page
        self.table = table
        self.cols = cols
        self.wrapper = table.locator(
            "xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' dataTables_wrapper ') or "
            "contains(concat(' ', normalize-space(@class), ' '), ' dt-container ')][1]")

    def rows(self) -> list[dict]:
        return self.table.evaluate(_DRAFT_ROWS_JS, self.cols)

    def cell(self, cells: list[str], key: str) -> str:
        idx = self.cols.get(key, -1)
        return cells[idx] if 0 <= idx < len(cells) else ""

    def signature(self) -> str:
        try:
            info = self.wrapper.locator(".dataTables_info, .dt-info").first.text_content(timeout=1000) \
                if self.wrapper.count() else ""
        except PlaywrightError:
            info = ""
        return repr((self.rows(), info))

    def settle(self, timeout_ms: int = 12000):
        """
        Waits until the rows stop changing, so rows still loading are never taken for 'no drafts': a second of
        quiet when rows show, three when the table is empty (an empty list looks the same as one still loading).
        """
        try:
            self.page.wait_for_load_state("networkidle", timeout=5000)
        except PlaywrightError:
            pass  # a page that keeps a connection open never goes idle; the quiet period below still applies
        busy = self.wrapper.locator(".dataTables_processing:visible, .dt-processing:visible")
        last, quiet, waited = None, 0, 0
        while waited <= timeout_ms:
            now = self.signature()
            loading = self.wrapper.count() > 0 and busy.count() > 0
            quiet = quiet + 500 if (now == last and not loading) else 0
            last = now
            if quiet >= (1000 if self.rows() else 3000):
                return
            self.page.wait_for_timeout(500)
            waited += 500

    def _button(self, which: str):
        if self.wrapper.count() == 0:
            return None
        btn = self.wrapper.locator(f".paginate_button.{which}, .dt-paging-button.{which}").first
        if btn.count() == 0 or btn.evaluate(_DT_DISABLED_JS):
            return None
        link = btn.locator("a").first
        return link if link.count() > 0 else btn

    def _turn(self, which: str) -> bool:
        """Clicks Next or Previous. False at the last/first page; an unchanged page cannot be read reliably."""
        btn = self._button(which)
        if btn is None:
            return False
        before = self.signature()
        _press(btn)
        if not _wait_until(self.page, lambda: self.signature() != before, timeout_ms=10000, step_ms=250):
            print(f"[DETAIL] The drafts table did not change after '{which}'.")
            raise _drafts_unreadable()
        return True

    def search(self, text: str) -> bool:
        """Types into the table's own search box (DataTables filters as you type). False if there is none."""
        if self.wrapper.count() == 0:
            return False
        box = self.wrapper.locator(".dataTables_filter input, .dt-search input, input[type='search']").first
        if box.count() == 0:
            return False
        box.evaluate("""(e, v) => { e.value = v;
            for (const t of ['input', 'keyup', 'search', 'change']) e.dispatchEvent(new Event(t, {bubbles: true})); }""",
                     text)
        _wait_until(self.page, lambda: all(text in " ".join(r["cells"]) for r in self.rows()),
                    timeout_ms=10000, step_ms=250)
        self.settle(timeout_ms=6000)
        return True

    def first_page(self):
        for _ in range(200):
            if not self._turn("previous"):
                return

    def walk(self):
        """Yields the rows of every page, from the page shown now to the last."""
        for _ in range(200):
            yield self.rows()
            if not self._turn("next"):
                return


def _press(locator):
    """A real click when it can be seen; otherwise the element's own click (a table kept in a hidden panel)."""
    if locator.is_visible():
        locator.scroll_into_view_if_needed()
        locator.click()
    else:
        locator.evaluate("e => e.click()")


def _find_drafts_table(page: Page, timeout_ms: int = 15000) -> _DraftsTable | None:
    """
    Looks for the drafts table on the page. Its exact place on Sijilat's Annual Report page is not confirmed, so
    if it is not showing, the service choices on Step 1 are tried (Status Enquiry, then Annual Report Submission).
    """
    found = {}

    def look() -> bool:
        info = page.evaluate(_DRAFTS_TABLE_JS)
        if info:
            found["info"] = info
        return bool(info)

    if not _wait_until(page, look, timeout_ms=timeout_ms):
        for radio_id in ("#itemService-E", "#itemService-A"):
            radio = page.locator(f"{radio_id}:visible")
            if radio.count() == 0:
                continue
            radio.first.click(force=True)
            if _wait_until(page, look, timeout_ms=6000):
                break
    if "info" not in found:
        return None
    return _DraftsTable(page, page.locator("table").nth(found["info"]["index"]), found["info"]["cols"])


def _drafts_showing(page: Page) -> bool:
    """True while Sijilat's drafts table is on screen (so the page is the drafts list, not an application)."""
    try:
        info = page.evaluate(_DRAFTS_TABLE_JS)
    except PlaywrightError:
        return False
    return bool(info and info.get("visible"))


def _save_drafts_page(page: Page):
    """Keeps the drafts page's HTML once per run, so the table's real structure can be checked later."""
    run = runlog.current()
    if not run or run.run_id in _drafts_page_saved:
        return
    try:
        path = os.path.join(run.evidence_dir(), "drafts_page.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write(page.content())
        run.event("evidence", path=path, sha256=runlog.file_sha256(path))
        _drafts_page_saved.add(run.run_id)
    except Exception as e:  # evidence must never stop a filing
        print(f"[WARN] Could not save the drafts page: {e}")


def list_drafts(page: Page, cr: str | None = None) -> list[DraftRow]:
    """
    Reads Sijilat's drafts table on the page shown (every page of it). With cr, the table's own search box
    narrows it first and only rows for exactly that CR are returned. Raises DraftsUnreadable when the table
    cannot be found or read: the caller must not guess.
    """
    table = _find_drafts_table(page)
    _save_drafts_page(page)
    if table is None:
        print(f"[DETAIL] No table with CR / Financial Year / Application Status headings on {page.url.split('?')[0]}")
        raise_if_logged_out(page)  # signed out: the batch pauses for sign-in rather than giving up on the report
        raise _drafts_unreadable()
    table.settle()
    if not (cr and table.search(cr)):
        table.first_page()

    out: list[DraftRow] = []
    for page_rows in table.walk():
        for r in page_rows:
            row = _row_from(table, r)
            if cr and not cr_pattern(cr).search(row.cr):
                continue
            row.row_index = len(out)
            out.append(row)
    print(f"[DRAFTS] Sijilat lists {len(out)} application(s){f' for CR {cr}' if cr else ''}: "
          f"{sum(1 for r in out if r.is_fill_in)} still 'Fill in'.")
    return out


def _row_from(table: _DraftsTable, r: dict) -> DraftRow:
    """A DraftRow from one table row: the text of its cells, with Sijilat's own row data (id, type) when present."""
    cells, d = r["cells"], r.get("data") or {}
    name_key = next((k for k in d if re.fullmatch(r"cr[A-Z][a-z]nm", k)), "")

    def text(cell_key: str, data_key: str) -> str:
        return table.cell(cells, cell_key) or str(d.get(data_key) or "").strip()

    return DraftRow(cr=text("cr", "crNo"), date=text("date", "smitDate"), year=text("year", "fnYear"),
                    name=text("name", name_key), status=text("status", "cdNm"), row_index=0,
                    seq=str(d.get("anulSeq") or "").strip(), app_type=str(d.get("anulAppTyp") or "").strip(),
                    status_code=str(d.get("status") or "").strip())


def _safe_screen(page: Page) -> str:
    """current_screen, or 'start' while the page is in the middle of loading."""
    try:
        return current_screen(page)
    except PlaywrightError:
        return "start"


def open_draft(page: Page, row: DraftRow) -> None:
    """
    Opens a draft by clicking its CR link in the drafts table, and waits until Sijilat shows the application
    (often its Upload Documents page). A row with Sijilat's id (seq) is found by that id; without one, rows that
    look identical cannot be told apart, so the first is used.
    """
    table = _find_drafts_table(page, timeout_ms=10000)
    if table is None:
        raise _drafts_unreadable()

    def wanted(found: DraftRow) -> bool:
        if row.seq:
            return found.seq == row.seq and found.is_type(row.app_type)
        return (found.cr, found.date, found.year, found.name, found.status) == key

    key = (row.cr, row.date, row.year, row.name, row.status)
    cr_digits = re.sub(r"\D", "", row.cr.split("-")[0]) or row.cr
    if not table.search(cr_digits):
        table.first_page()

    target = None
    for page_rows in table.walk():
        for r in page_rows:
            if wanted(_row_from(table, r)):
                target = r["dom"]
                break
        if target is not None:
            break
    if target is None:
        raise UserMessage(f"The app could not find the saved draft for CR {row.cr}, year {row.year} in Sijilat's "
                          f"list any more. It may have been deleted or submitted.\n\n{messages.TRY_AGAIN}")

    cell = table.table.locator(":scope > tbody > tr").nth(target).locator(":scope > td").nth(table.cols["cr"])
    link = cell.locator("a").first
    if link.count() == 0:
        link = cell
    link.evaluate("e => e.removeAttribute && e.removeAttribute('target')")  # open it in this same tab
    print(f"[DRAFTS] Opening the saved draft for CR {row.cr}, year {row.year} ({row.date}).")
    before = page.url
    _press(link)

    def application_open() -> bool:  # the drafts list has gone (or the address changed) and a wizard page shows
        return (page.url != before or not _drafts_showing(page)) and _safe_screen(page) != "start"

    if not _wait_until(page, application_open, timeout_ms=20000):
        raise UserMessage(f"Sijilat did not open the saved draft for CR {row.cr}, year {row.year}.\n\n"
                          "Look at the Sijilat window: if a message is showing, close it. " + messages.RETRY)
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15000)
    except PlaywrightError:
        pass


def _open_drafts_page(page: Page):
    """Opens Sijilat's Annual Report page (where the drafts are listed) unless it is showing already."""
    messages.step("checking Sijilat's saved drafts")
    if page.locator("#itemService-A:visible").count() == 0:
        _launch_annual_report_service(page)
    raise_if_logged_out(page)


def _open_own_draft(page: Page, cr: str, year: str, hooks: FilingHooks, app_type: str = "A") -> bool:
    """
    Checks Sijilat's saved drafts before anything new is started. Opens this report's own draft and returns True;
    returns False when a new application should be started. A draft this batch did not make raises DraftExists.
    app_type 'A' (annual report) or 'P' (postpone letter): drafts of the other kind are not this report's. Once the
    report's own draft has been opened, its Sijilat id (hooks.draft_seq) is the only draft it continues.
    """
    _open_drafts_page(page)
    rows = [r for r in list_drafts(page, cr) if r.is_fill_in and r.is_type(app_type)]
    same_year = [r for r in rows if r.has_year(year)]
    no_year = [r for r in rows if not re.search(r"\d", r.year)]

    if same_year and not hooks.continue_own_draft:
        raise DraftExists(_draft_exists_text(cr, year, len(same_year)))
    own_seq = hooks.draft_seq if hooks.continue_own_draft else ""
    known = bool(own_seq) and any(r.seq for r in rows)  # the list shows Sijilat's ids, so 'own' can be proven
    extras = [r for r in same_year if r.seq != own_seq] if known else []
    if known:
        candidates = [r for r in rows if r.seq == own_seq]
        no_year = [r for r in no_year if r.seq != own_seq]
        if extras and not candidates:  # this report's own draft is gone; the ones left are not this batch's
            raise DraftExists(_draft_exists_text(cr, year, len(extras)))
    else:
        candidates = same_year
    if not candidates and no_year:
        if hooks.continue_own_draft and not known and "details" not in hooks.steps_done:
            candidates = no_year  # this batch's draft, stopped before Sijilat had its year
        else:
            review.add(review.NOTE, f"Sijilat also has {len(no_year)} saved draft(s) for CR {cr} with no financial "
                                    "year filled in. If they are not needed, delete them on Sijilat's Annual Report "
                                    "page (Action: DELETE).")
    other_years = sorted({r.year for r in rows if re.search(r"\d", r.year) and not r.has_year(year)})
    if other_years:  # e.g. an earlier draft made with the wrong financial year
        review.add(review.NOTE, f"Sijilat also has saved draft(s) for CR {cr} for financial year "
                                f"{', '.join(other_years)}. If one was meant for this {year} report, delete it on "
                                "Sijilat's Annual Report page (Action: DELETE) so it is not submitted by mistake.")
    if not candidates:
        return False

    chosen = most_recent(candidates)
    if len(candidates) > 1:
        review.add(review.NOTE, f"Sijilat has {len(candidates)} saved drafts for CR {cr}, year {year}. The app "
                                f"continued the most recent one ({chosen.date or 'no date shown'}). Delete the other "
                                f"{len(candidates) - 1} on Sijilat's Annual Report page (Action: DELETE), so only one "
                                "is submitted.")
    if extras:
        review.add(review.NOTE, f"Sijilat also has {len(extras)} other saved draft(s) for CR {cr}, year {year}. The "
                                f"app continued this report's own draft ({chosen.date or 'no date shown'}). Delete the "
                                "others on Sijilat's Annual Report page (Action: DELETE), so only one is submitted.")
    open_draft(page, chosen)
    if chosen.seq:
        try:
            hooks.draft_opened(chosen.seq)
        except Exception as e:  # noqa: BLE001 - keeping the batch's notes must never stop a filing
            print(f"[DETAIL] Batch progress note failed: {e}")
    return True


def _press_back(page: Page) -> bool:
    """One step back in the wizard: a Back/Previous button, else the progress bar's 'Annual Report Details' step."""
    back = page.locator("button, a").filter(has_text=_BACK_BTN_RE).locator(_OUTSIDE_PROGRESS_BAR).locator("visible=true")
    if back.count() > 0:
        back.first.click()
        return True
    step = page.locator("ul.steps li.trigger-link", has_text=re.compile(r"Annual\s+Report\s+Details", re.IGNORECASE))
    step = step.locator("visible=true")
    if step.count() > 0:
        step.first.click()
        return True
    return False


def _step_back_to(page: Page, target: str) -> bool:
    """Goes back through the wizard until Sijilat shows the target page or an earlier one. False if it cannot."""
    for _ in range(6):
        screen = _safe_screen(page)
        if _SCREEN_ORDER.index(screen) <= _SCREEN_ORDER.index(target):
            return True
        if not _press_back(page):
            return False
        if not _wait_until(page, lambda: _safe_screen(page) != screen, timeout_ms=10000):
            return False
    return _SCREEN_ORDER.index(_safe_screen(page)) <= _SCREEN_ORDER.index(target)


def _resume_own_draft(page: Page, steps_done: tuple[str, ...]) -> str:
    """
    The page to carry on from in this report's own draft. Sijilat often opens a draft at Upload Documents; if a
    figure page was not finished, the app goes back to it, or lists it on the checklist when it cannot.
    """
    screen = _safe_screen(page)
    if screen == "review":
        return "review"  # Sijilat only shows Review once every page was accepted
    target = next((s for s in _FIGURE_STEPS if s not in steps_done), None)
    if target and _SCREEN_ORDER.index(screen) > _SCREEN_ORDER.index(target):
        print(f"[RESUME] The draft opened at '{screen}', but '{target}' was not finished; going back.")
        if _step_back_to(page, target):
            screen = _safe_screen(page)
        else:
            review.add(_STEP_PAGE_NAMES[target],
                       f"This draft's {_STEP_PAGE_NAMES[target]} page was not finished when the app last stopped, "
                       "and the app could not go back to it. Open that page of the draft on Sijilat and check it.")
    print(f"[RESUME] Continuing this report's own draft from: {screen}")
    return screen


def _details_year(page: Page) -> str:
    """The year chosen on the Annual Report Details page, or '' when none is chosen yet."""
    for sel in page.locator("select:visible").all():
        if sel.evaluate("s => [...s.options].some(o => /^\\s*20\\d{2}\\s*$/.test(o.text))"):
            text = _selected_text(sel)
            return text if re.fullmatch(r"20\d{2}", text) else ""
    return ""


def _batch_start_annual(page: Page, data: SijilatSubmission, hooks: FilingHooks) -> tuple[str, bool]:
    """
    Batch mode: where to start this report, and whether that is a new application. Its own application still on
    screen is continued only on the Details page showing this report's CR and year: the later pages show no year,
    and another year's application of the same company looks the same there. Otherwise this report's own draft is
    opened from Sijilat's saved drafts (checked before anything new is started).
    """
    screen = current_screen(page)
    if (hooks.continue_own_draft and screen == "details" and not _drafts_showing(page)
            and draft_matches(page, data.company_name, data.cr_number)
            and _details_year(page) == data.financial_year):
        print(f"[RESUME] This report's own application for CR {data.cr_number}, year {data.financial_year} is open "
              "on Sijilat.")
        return _resume_own_draft(page, hooks.steps_done), False
    if _open_own_draft(page, data.cr_number, data.financial_year, hooks, app_type="A"):
        return _resume_own_draft(page, hooks.steps_done), False
    return "start", True


def _letter_screen(page: Page) -> str:
    if _on_review_page(page):
        return "review"
    if _on_upload_step(page):
        return "upload"
    if _on_postpone_step2(page):
        return "step2"
    return "new"


def _resume_own_letter(page: Page, steps_done: tuple[str, ...]) -> str:
    """As _resume_own_draft, for the postpone wizard (company and details are one page there)."""
    screen = _letter_screen(page)
    if screen == "upload" and "details" not in steps_done:
        print("[RESUME] The letter's draft opened at Upload Documents, but its details were not finished; going back.")
        if _press_back(page) and _wait_until(page, lambda: _on_postpone_step2(page), timeout_ms=10000):
            return "step2"
        review.add(review.DETAILS, "This draft's Annual Report Details page was not finished when the app last "
                                   "stopped, and the app could not go back to it. Open that page of the draft on "
                                   "Sijilat and check it.")
    return screen


def _batch_start_postpone(page: Page, data: PostponeLetter, hooks: FilingHooks) -> tuple[str, bool]:
    """
    Batch mode for a letter: as _batch_start_annual (only a details page showing this CR and year is trusted as
    the letter's own). Returns ('new'|'step2'|'upload'|'review', new application).
    """
    screen = _letter_screen(page)
    if (hooks.continue_own_draft and screen == "step2" and not _drafts_showing(page)
            and cr_pattern(data.cr_number).search(page.locator("body").inner_text())
            and _details_year(page) == data.financial_year):
        print(f"[RESUME] This letter's own application for CR {data.cr_number}, year {data.financial_year} is open "
              "on Sijilat.")
        return _resume_own_letter(page, hooks.steps_done), False
    if _open_own_draft(page, data.cr_number, data.financial_year, hooks, app_type="P"):
        return _resume_own_letter(page, hooks.steps_done), False
    return "new", True


_LABELLED_YEAR_RE = re.compile(r"\bFinancial\s+Year\b(?!\s*End)\s*(?:No\.?)?\s*[:#.-]?\s*(20\d{2})\b", re.IGNORECASE)


def confirm_upload_target(page: Page, cr: str, company: str, year: str = ""):
    """
    Before a file is attached: the application on screen must be this report's. A page that shows another CR, or
    (with year) a labelled financial year other than this report's, is refused (nothing is attached). The company
    name, when it differs, goes on the checklist as on the CR step.
    """
    text = page.locator("body").inner_text()
    years = set(_LABELLED_YEAR_RE.findall(text))
    if year and years and year not in years:
        others = ", ".join(sorted(years))
        print(f"[DETAIL] Upload page shows financial year {others}; this report is for {year}.")
        raise UserMessage(
            f"Sijilat's Upload Documents page is for financial year {others}, but this report (CR {cr}) is for "
            f"{year}. The app did not attach the file, so nothing went to the wrong application.\n\n"
            f"Open the right draft from Sijilat's Annual Report page, then press '{messages.START_BUTTON}' again.")
    shown = set(_LABELLED_CR_RE.findall(text))
    try:
        shown |= set(re.findall(r"cr_no=(\d+)", page.content()))
    except PlaywrightError:
        pass
    if cr_pattern(cr).search(text) or any(cr_pattern(cr).fullmatch(n) for n in shown):
        if company and cr_pattern(cr).search(text) and not company_name_matches(company, text):
            check_company(cr_context(text, cr), company, cr)
        print(f"[UPLOAD] The application on screen is for CR {cr}.")
        return
    if shown:
        others = ", ".join(sorted(shown))
        print(f"[DETAIL] Upload page shows CR {others}; this report is for CR {cr}.")
        raise UserMessage(
            f"Sijilat's Upload Documents page is for CR {others}, but this report is for CR {cr}. The app did not "
            "attach the file, so nothing went to the wrong application.\n\n"
            f"Open the right draft from Sijilat's Annual Report page, then press '{messages.START_BUTTON}' again.")
    # Nothing on the page names a CR: this run opened the application for this CR itself (CR step, its own
    # draft's link, or a page that showed this CR), so the file goes to it.
    print(f"[UPLOAD] Sijilat's upload page names no CR; the application was opened for CR {cr} in this run.")


def save_review_evidence(page: Page):
    """Keeps a screenshot and the HTML of the Review page, as filled, before a person clicks SUBMIT."""
    run = runlog.current()
    if not run:
        return
    try:
        folder = run.evidence_dir()
        shot = os.path.join(folder, "review_page.png")
        html = os.path.join(folder, "review_page.html")
        page.screenshot(path=shot, full_page=True)
        with open(html, "w", encoding="utf-8") as f:
            f.write(page.content())
        for path in (shot, html):
            run.event("evidence", path=path, sha256=runlog.file_sha256(path))
        print(f"[EVIDENCE] Review page saved: {folder}")
    except Exception as e:  # evidence must never stop a filing that is otherwise ready
        print(f"[WARN] Could not save the review page as evidence: {e}")


def pick_pdf_file() -> str:
    if len(sys.argv) > 1 and os.path.isfile(sys.argv[1]):
        return os.path.abspath(sys.argv[1])

    import tkinter as tk
    from tkinter import filedialog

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
    import appdirs_local
    if hasattr(appdirs_local, "prepare_temp_dir"):  # keeps temporary files inside the program's data folder
        appdirs_local.prepare_temp_dir()
    pdf_path = pick_pdf_file()
    submission_data = extract_sijilat_data(pdf_path)
    run_sijilat_draft(submission_data, pdf_path)