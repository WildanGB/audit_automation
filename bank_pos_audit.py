"""
Bank ↔ POS Settlement Audit Tool
=================================
Reads a monthly settlement .xlsx with daily date tabs,
reconciles Bank (NBB) rows against POS (Clinic system) rows
using a 4-pass matching engine, highlights discrepancies,
adds SUM/variance formulas, and writes a Monthly Discrepancy Report tab.

Saves output as <OriginalName>_Audited.xlsx — never overwrites the source.
"""

import os
import re
import sys
import copy
from collections import defaultdict
from itertools import combinations
from openpyxl import load_workbook
from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
from openpyxl.utils import get_column_letter

# ─── Colour Palette ──────────────────────────────────────────────────────────
GREEN_FILL  = PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid")
RED_FILL    = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
AMBER_FILL  = PatternFill(start_color="FFEB9C", end_color="FFEB9C", fill_type="solid")
HEADER_FILL = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
BOLD_FONT   = Font(bold=True, size=11)
THIN_BORDER = Border(
    left=Side(style="thin"), right=Side(style="thin"),
    top=Side(style="thin"), bottom=Side(style="thin"),
)

TOLERANCE = 0.005  # BHD tolerance for amount matching


# ─── Helpers ──────────────────────────────────────────────────────────────────

def normalize_key(raw_value):
    """
    Clean matching key: strip spaces, asterisks, leading zeros.
    Extract last 4 digits from bank CARD_NO (e.g. '446614XXXXXX3319' → '3319')
    or clean POS Transaction No. (e.g. 1470.0 → '1470', '0825' → '825').
    Returns a string.
    """
    if raw_value is None:
        return ""
    s = str(raw_value).strip().replace(" ", "").replace("*", "")
    # Remove trailing .0 from floats read by openpyxl
    if s.endswith(".0"):
        s = s[:-2]
    # If it looks like a masked card number (contains X), take last 4 digits
    if "X" in s.upper() and len(s) >= 4:
        s = s[-4:]
    # Strip leading zeros
    s = s.lstrip("0") or "0"
    return s


def safe_float(val):
    """Convert cell value to float, return 0.0 on failure."""
    if val is None:
        return 0.0
    try:
        f = float(val)
        return f
    except (ValueError, TypeError):
        return 0.0


def is_date_tab(name):
    """Return True if sheet name looks like a date tab (e.g. '26-10', '1-10', '30-9')."""
    return bool(re.match(r"^\d{1,2}-\d{1,2}$", name.strip()))


def parse_date_tab(name):
    """Parse '26-10' into (day, month) tuple for ordering."""
    parts = name.strip().split("-")
    return (int(parts[1]), int(parts[0]))  # (month, day) for sorting


def find_header_columns(ws):
    """
    Scan Row 1 of the worksheet and return a dict mapping header names
    to column numbers.  Handles whitespace and newlines in header text.
    """
    headers = {}
    for col in range(1, ws.max_column + 1):
        val = ws.cell(row=1, column=col).value
        if val is not None:
            # Normalize: strip, collapse whitespace/newlines
            clean = " ".join(str(val).split()).strip()
            headers[clean] = col
    return headers


def find_data_end(ws, key_cols, start_row=2):
    """
    Find the last row that has data in any of the key_cols.
    Avoids reading past the data into summary/formula rows the user may
    have already added manually.
    """
    last_data_row = start_row - 1
    for row in range(start_row, ws.max_row + 1):
        has_data = False
        for c in key_cols:
            v = ws.cell(row=row, column=c).value
            if v is not None and str(v).strip() != "":
                has_data = True
                break
        if has_data:
            last_data_row = row
        else:
            # Allow up to 2 blank rows before stopping (some sheets have small gaps)
            lookahead_blank = True
            for la in range(1, 3):
                if row + la <= ws.max_row:
                    for c in key_cols:
                        v = ws.cell(row=row + la, column=c).value
                        if v is not None and str(v).strip() != "":
                            lookahead_blank = False
                            break
                if not lookahead_blank:
                    break
            if lookahead_blank:
                break
    return last_data_row


# ─── Core Audit Engine ───────────────────────────────────────────────────────

class SheetAuditResult:
    """Holds the reconciliation results for one daily sheet."""
    def __init__(self, sheet_name):
        self.sheet_name = sheet_name
        self.bank_rows = []   # list of dicts {row, key, gross, net, matched, reason, fill}
        self.pos_rows = []    # list of dicts {row, key, gross, net, matched, reason, fill}
        self.has_discrepancy = False
        self.flagged_count = 0
        self.bank_gross_total = 0.0
        self.bank_net_total = 0.0
        self.pos_gross_total = 0.0
        self.pos_net_total = 0.0
        self.summary_reasons = []
        # Column map for writing
        self.col_map = {}
        self.last_bank_row = 0
        self.last_pos_row = 0
        self.last_data_row = 0
        self.reason_col = 0  # column where we write the auto-reason


def build_rows(ws, col_map, start_row=2):
    """
    Extract bank rows and POS rows from the worksheet.
    Returns (bank_rows, pos_rows) where each is a list of dicts.
    """
    bank_rows = []
    pos_rows = []

    # --- Bank side ---
    card_no_col = col_map.get("CARD_NO")
    txn_amount_col = col_map.get("TXN_AMOUNT")
    net_amount_col = col_map.get("NET_AMOUNT")

    if card_no_col and txn_amount_col and net_amount_col:
        for row in range(start_row, ws.max_row + 1):
            raw_card = ws.cell(row=row, column=card_no_col).value
            if raw_card is None or str(raw_card).strip() == "":
                continue
            key = normalize_key(raw_card)
            if not key or key == "0":
                continue
            bank_rows.append({
                "row": row,
                "key": key,
                "gross": safe_float(ws.cell(row=row, column=txn_amount_col).value),
                "net": safe_float(ws.cell(row=row, column=net_amount_col).value),
                "matched": False,
                "reason": "",
                "fill": None,
            })

    # --- POS side ---
    txn_no_col = col_map.get("Transaction No.")
    pos_amount_col = col_map.get("Amount")
    received_col = col_map.get("Received Amount")

    if txn_no_col and pos_amount_col:
        for row in range(start_row, ws.max_row + 1):
            raw_txn = ws.cell(row=row, column=txn_no_col).value
            if raw_txn is None or str(raw_txn).strip() == "":
                continue
            key = normalize_key(raw_txn)
            if not key or key == "0":
                continue
            gross = safe_float(ws.cell(row=row, column=pos_amount_col).value)
            net = safe_float(ws.cell(row=row, column=received_col).value) if received_col else gross
            pos_rows.append({
                "row": row,
                "key": key,
                "gross": gross,
                "net": net,
                "matched": False,
                "reason": "",
                "fill": None,
            })

    return bank_rows, pos_rows


def pass1_exact_match(bank_rows, pos_rows):
    """
    Pass 1: Exact 1-to-1 match.
    Same last-4 key AND |bank_gross - pos_gross| <= TOLERANCE.
    Marks both rows as matched (green).
    """
    unmatched_bank = [b for b in bank_rows if not b["matched"]]
    unmatched_pos = [p for p in pos_rows if not p["matched"]]

    for b in unmatched_bank:
        if b["matched"]:
            continue
        for p in unmatched_pos:
            if p["matched"]:
                continue
            if b["key"] == p["key"] and abs(b["gross"] - p["gross"]) <= TOLERANCE:
                b["matched"] = True
                b["reason"] = "Matched"
                b["fill"] = GREEN_FILL
                p["matched"] = True
                p["reason"] = "Matched"
                p["fill"] = GREEN_FILL
                break


def pass2_grouped_split_bill(bank_rows, pos_rows):
    """
    Pass 2: Grouped / Split-Bill match.
    One bank swipe key matches multiple POS bills if sum of POS grosses == bank gross.
    """
    unmatched_bank = [b for b in bank_rows if not b["matched"]]
    unmatched_pos = [p for p in pos_rows if not p["matched"]]

    # Group unmatched POS by key
    pos_by_key = defaultdict(list)
    for p in unmatched_pos:
        pos_by_key[p["key"]].append(p)

    for b in unmatched_bank:
        if b["matched"]:
            continue
        candidates = pos_by_key.get(b["key"], [])
        # Filter to only unmatched candidates
        candidates = [c for c in candidates if not c["matched"]]
        if len(candidates) < 2:
            continue

        # Try all subsets of size 2..len(candidates) to find one whose sum matches
        found = False
        for size in range(2, len(candidates) + 1):
            for combo in combinations(candidates, size):
                total = sum(c["gross"] for c in combo)
                if abs(total - b["gross"]) <= TOLERANCE:
                    # Match the whole group
                    b["matched"] = True
                    b["reason"] = f"Matched (split into {size} POS bills)"
                    b["fill"] = GREEN_FILL
                    for c in combo:
                        c["matched"] = True
                        c["reason"] = f"Matched (part of split bill, bank total {b['gross']:.3f})"
                        c["fill"] = GREEN_FILL
                    found = True
                    break
            if found:
                break

    # Also check reverse: multiple bank rows summing to one POS bill
    unmatched_bank2 = [b for b in bank_rows if not b["matched"]]
    unmatched_pos2 = [p for p in pos_rows if not p["matched"]]

    bank_by_key = defaultdict(list)
    for b in unmatched_bank2:
        bank_by_key[b["key"]].append(b)

    for p in unmatched_pos2:
        if p["matched"]:
            continue
        candidates = bank_by_key.get(p["key"], [])
        candidates = [c for c in candidates if not c["matched"]]
        if len(candidates) < 2:
            continue

        found = False
        for size in range(2, len(candidates) + 1):
            for combo in combinations(candidates, size):
                total = sum(c["gross"] for c in combo)
                if abs(total - p["gross"]) <= TOLERANCE:
                    p["matched"] = True
                    p["reason"] = f"Matched (split into {size} bank txns)"
                    p["fill"] = GREEN_FILL
                    for c in combo:
                        c["matched"] = True
                        c["reason"] = f"Matched (part of split, POS total {p['gross']:.3f})"
                        c["fill"] = GREEN_FILL
                    found = True
                    break
            if found:
                break


def pass3_amount_mismatch(bank_rows, pos_rows):
    """
    Pass 3: Same-card, different amount.
    If the same last-4 key exists on both sides but amounts differ.
    """
    unmatched_bank = [b for b in bank_rows if not b["matched"]]
    unmatched_pos = [p for p in pos_rows if not p["matched"]]

    pos_by_key = defaultdict(list)
    for p in unmatched_pos:
        pos_by_key[p["key"]].append(p)

    for b in unmatched_bank:
        if b["matched"]:
            continue
        candidates = pos_by_key.get(b["key"], [])
        candidates = [c for c in candidates if not c["matched"]]
        if candidates:
            # Match to the closest-amount POS row
            best = min(candidates, key=lambda c: abs(c["gross"] - b["gross"]))
            diff = b["gross"] - best["gross"]
            reason = f"Amount Mismatch (Diff: {diff:+.3f} BHD)"
            b["matched"] = True
            b["reason"] = reason
            b["fill"] = RED_FILL
            best["matched"] = True
            best["reason"] = reason
            best["fill"] = RED_FILL


def pass4_orphan_crossday(bank_rows, pos_rows, all_sheet_data, current_sheet, ordered_sheets):
    """
    Pass 4: Orphan & Cross-Day Timing Check.
    For anything still unmatched, look at adjacent day sheets.
    """
    # Find adjacent sheet names
    idx = ordered_sheets.index(current_sheet) if current_sheet in ordered_sheets else -1
    prev_sheet = ordered_sheets[idx - 1] if idx > 0 else None
    next_sheet = ordered_sheets[idx + 1] if idx < len(ordered_sheets) - 1 else None

    adjacent_names = [s for s in [prev_sheet, next_sheet] if s is not None]

    # Build lookup of keys+amounts from adjacent days
    adjacent_bank_keys = {}  # key -> set of (gross,) tuples, with sheet names
    adjacent_pos_keys = {}

    for adj_name in adjacent_names:
        adj_data = all_sheet_data.get(adj_name)
        if adj_data is None:
            continue
        for b in adj_data.bank_rows:
            k = (b["key"], round(b["gross"], 3))
            if k not in adjacent_bank_keys:
                adjacent_bank_keys[k] = adj_name
        for p in adj_data.pos_rows:
            k = (p["key"], round(p["gross"], 3))
            if k not in adjacent_pos_keys:
                adjacent_pos_keys[k] = adj_name

    # Check unmatched bank rows
    for b in bank_rows:
        if b["matched"]:
            continue
        k = (b["key"], round(b["gross"], 3))
        if k in adjacent_pos_keys:
            matched_on = adjacent_pos_keys[k]
            b["matched"] = True
            b["reason"] = f"Timing Difference (Matched on {matched_on})"
            b["fill"] = AMBER_FILL
        else:
            b["matched"] = True
            b["reason"] = "Missing in POS"
            b["fill"] = RED_FILL

    # Check unmatched POS rows
    for p in pos_rows:
        if p["matched"]:
            continue
        k = (p["key"], round(p["gross"], 3))
        if k in adjacent_bank_keys:
            matched_on = adjacent_bank_keys[k]
            p["matched"] = True
            p["reason"] = f"Timing Difference (Matched on {matched_on})"
            p["fill"] = AMBER_FILL
        else:
            p["matched"] = True
            p["reason"] = "Missing in Bank"
            p["fill"] = RED_FILL


# ─── Main Audit Orchestrator ─────────────────────────────────────────────────

def run_audit(filepath, progress_callback=None):
    """
    Main entry point.  Runs the full audit on the given .xlsx file.
    Returns the path to the saved _Audited.xlsx file.

    progress_callback(message: str) is called with status updates for the GUI.
    """
    def status(msg):
        if progress_callback:
            progress_callback(msg)

    status("Loading workbook…")
    wb = load_workbook(filepath)

    # Identify date tabs and sort them chronologically
    date_tabs = [name for name in wb.sheetnames if is_date_tab(name)]
    date_tabs.sort(key=parse_date_tab)

    status(f"Found {len(date_tabs)} date sheets: {', '.join(date_tabs)}")

    # ── Phase 1: Parse all sheets and build row data ──────────────────────
    all_sheet_data = {}

    for sheet_name in date_tabs:
        status(f"Parsing: {sheet_name}")
        ws = wb[sheet_name]
        headers = find_header_columns(ws)

        # Map to our canonical names
        col_map = {}

        # Bank side
        # CARD_NO can appear multiple times (e.g. col G and I on 1-10).
        # We want the one with actual masked card data (contains 'X').
        # Strategy: if there's a 'CARD #' or 'CARD#' or 'CARD  #' column,
        # the CARD_NO that matters is the one next to it (usually just before).
        # Alternatively, pick the CARD_NO whose data row 2 contains 'X'.
        card_no_candidates = []
        for h, c in headers.items():
            if h.upper() == "CARD_NO":
                card_no_candidates.append(c)
        
        if len(card_no_candidates) == 1:
            col_map["CARD_NO"] = card_no_candidates[0]
        elif len(card_no_candidates) > 1:
            # Pick the one whose row-2 value contains 'X'
            for c in card_no_candidates:
                val = ws.cell(row=2, column=c).value
                if val and "X" in str(val).upper():
                    col_map["CARD_NO"] = c
                    break
            if "CARD_NO" not in col_map:
                col_map["CARD_NO"] = card_no_candidates[0]
        
        for h, c in headers.items():
            if h.upper() == "TXN_AMOUNT":
                col_map["TXN_AMOUNT"] = c
            elif h.upper() == "NET_AMOUNT":
                col_map["NET_AMOUNT"] = c

        # POS side — headers may contain newlines: 'Received \n Amount'
        for h, c in headers.items():
            h_clean = h.replace("\n", " ").strip()
            h_clean = " ".join(h_clean.split())  # collapse multiple spaces
            if h_clean == "Transaction No.":
                col_map["Transaction No."] = c
            elif h_clean == "Amount" and "POS" not in col_map.get("Amount_note", ""):
                # Avoid confusing bank TXN_AMOUNT with POS Amount
                # POS 'Amount' is always to the right of 'Transaction No.'
                if "Transaction No." in col_map and c > col_map["Transaction No."]:
                    col_map["Amount"] = c
                elif "Transaction No." not in col_map:
                    # Haven't found Transaction No. yet; store tentatively
                    col_map["Amount"] = c
            elif h_clean == "Received Amount":
                col_map["Received Amount"] = c
            elif h_clean == "Patient":
                col_map["Patient"] = c
            elif h_clean == "Bill No.":
                col_map["Bill No."] = c

        # Verify Amount is correctly the POS one (should be right of Transaction No.)
        if "Amount" in col_map and "Transaction No." in col_map:
            if col_map["Amount"] < col_map["Transaction No."]:
                # This 'Amount' is probably a bank column; remove it
                del col_map["Amount"]
                # Try to find the real one
                for h, c in headers.items():
                    h_clean = " ".join(h.replace("\n", " ").split()).strip()
                    if h_clean == "Amount" and c > col_map["Transaction No."]:
                        col_map["Amount"] = c
                        break

        # Build row lists
        has_bank = all(k in col_map for k in ["CARD_NO", "TXN_AMOUNT", "NET_AMOUNT"])
        has_pos = "Transaction No." in col_map and "Amount" in col_map

        result = SheetAuditResult(sheet_name)
        result.col_map = col_map

        if has_bank and has_pos:
            bank_rows, pos_rows = build_rows(ws, col_map)
            result.bank_rows = bank_rows
            result.pos_rows = pos_rows
        elif has_bank:
            bank_rows, _ = build_rows(ws, col_map)
            result.bank_rows = bank_rows
            result.pos_rows = []
        else:
            result.bank_rows = []
            result.pos_rows = []

        # Compute totals
        result.bank_gross_total = sum(b["gross"] for b in result.bank_rows)
        result.bank_net_total = sum(b["net"] for b in result.bank_rows)
        result.pos_gross_total = sum(p["gross"] for p in result.pos_rows)
        result.pos_net_total = sum(p["net"] for p in result.pos_rows)

        all_sheet_data[sheet_name] = result

    # ── Phase 2: Run the 4-pass matching engine on each sheet ─────────────
    for sheet_name in date_tabs:
        status(f"Reconciling: {sheet_name}")
        result = all_sheet_data[sheet_name]

        if not result.bank_rows and not result.pos_rows:
            status(f"  {sheet_name}: No data to reconcile")
            continue

        if result.bank_rows and not result.pos_rows:
            # Bank-only sheet — mark all bank rows as "Missing in POS (no POS data on this sheet)"
            for b in result.bank_rows:
                b["matched"] = True
                b["reason"] = "No POS data on this sheet"
                b["fill"] = AMBER_FILL
            result.has_discrepancy = True
            result.flagged_count = len(result.bank_rows)
            result.summary_reasons.append(f"No POS data ({len(result.bank_rows)} bank rows)")
            continue

        # Pass 1
        pass1_exact_match(result.bank_rows, result.pos_rows)

        # Pass 2
        pass2_grouped_split_bill(result.bank_rows, result.pos_rows)

        # Pass 3
        pass3_amount_mismatch(result.bank_rows, result.pos_rows)

        # Pass 4
        pass4_orphan_crossday(
            result.bank_rows, result.pos_rows,
            all_sheet_data, sheet_name, date_tabs
        )

        # Count discrepancies
        flagged = 0
        reasons = []
        for b in result.bank_rows:
            if b["fill"] != GREEN_FILL:
                flagged += 1
                if b["reason"] and b["reason"] not in reasons:
                    reasons.append(b["reason"])
        for p in result.pos_rows:
            if p["fill"] != GREEN_FILL:
                flagged += 1
                if p["reason"] and p["reason"] not in reasons:
                    reasons.append(p["reason"])

        result.flagged_count = flagged
        result.has_discrepancy = flagged > 0
        result.summary_reasons = reasons

    # ── Phase 3: Write highlights, formulas, and reasons back to Excel ────
    for sheet_name in date_tabs:
        status(f"Writing highlights: {sheet_name}")
        result = all_sheet_data[sheet_name]
        ws = wb[sheet_name]
        col_map = result.col_map

        # Determine the reason column (right after the last POS column, or last bank column)
        all_used_cols = list(col_map.values())
        if all_used_cols:
            reason_col = max(all_used_cols) + 1
        else:
            reason_col = ws.max_column + 1
        result.reason_col = reason_col

        # Write reason header
        ws.cell(row=1, column=reason_col, value="Audit Status")
        ws.cell(row=1, column=reason_col).font = BOLD_FONT

        # Apply fills and write reasons — Bank rows
        for b in result.bank_rows:
            r = b["row"]
            if b["fill"]:
                # Apply fill to bank columns
                for col_key in ["CARD_NO", "TXN_AMOUNT", "NET_AMOUNT"]:
                    if col_key in col_map:
                        ws.cell(row=r, column=col_map[col_key]).fill = b["fill"]
            if b["reason"]:
                ws.cell(row=r, column=reason_col, value=b["reason"])
                if b["fill"]:
                    ws.cell(row=r, column=reason_col).fill = b["fill"]

        # Apply fills and write reasons — POS rows
        for p in result.pos_rows:
            r = p["row"]
            if p["fill"]:
                for col_key in ["Transaction No.", "Amount", "Received Amount"]:
                    if col_key in col_map:
                        ws.cell(row=r, column=col_map[col_key]).fill = p["fill"]
            if p["reason"]:
                # Write POS reason in a column right after the POS Received Amount,
                # or in the shared reason_col if no Received Amount
                pos_reason_col = reason_col
                if "Received Amount" in col_map:
                    pos_reason_col = col_map["Received Amount"] + 1
                    ws.cell(row=1, column=pos_reason_col, value="POS Audit Status")
                    ws.cell(row=1, column=pos_reason_col).font = BOLD_FONT

                ws.cell(row=r, column=pos_reason_col, value=p["reason"])
                if p["fill"]:
                    ws.cell(row=r, column=pos_reason_col).fill = p["fill"]

        # ── Add daily totals table below the data ─────────────────────────
        all_data_rows = [b["row"] for b in result.bank_rows] + [p["row"] for p in result.pos_rows]
        if all_data_rows:
            last_data_row = max(all_data_rows)
        else:
            last_data_row = 1
        result.last_data_row = last_data_row

        summary_start = last_data_row + 2

        if result.bank_rows and "TXN_AMOUNT" in col_map and "NET_AMOUNT" in col_map:
            txn_col = col_map["TXN_AMOUNT"]
            net_col = col_map["NET_AMOUNT"]
            txn_letter = get_column_letter(txn_col)
            net_letter = get_column_letter(net_col)

            first_data_row = min(b["row"] for b in result.bank_rows)

            # Labels and SUM formulas
            label_col = txn_col - 1 if txn_col > 1 else txn_col
            ws.cell(row=summary_start, column=label_col, value="Bank Gross Total:").font = BOLD_FONT
            ws.cell(row=summary_start, column=txn_col,
                    value=f"=SUM({txn_letter}{first_data_row}:{txn_letter}{last_data_row})")
            ws.cell(row=summary_start, column=txn_col).font = BOLD_FONT

            ws.cell(row=summary_start + 1, column=label_col, value="Bank Net Total:").font = BOLD_FONT
            ws.cell(row=summary_start + 1, column=net_col,
                    value=f"=SUM({net_letter}{first_data_row}:{net_letter}{last_data_row})")
            ws.cell(row=summary_start + 1, column=net_col).font = BOLD_FONT

        if result.pos_rows and "Amount" in col_map:
            pos_amt_col = col_map["Amount"]
            pos_amt_letter = get_column_letter(pos_amt_col)
            first_pos_row = min(p["row"] for p in result.pos_rows)

            pos_label_col = pos_amt_col - 1 if pos_amt_col > 1 else pos_amt_col
            ws.cell(row=summary_start + 2, column=pos_label_col, value="POS Gross Total:").font = BOLD_FONT
            ws.cell(row=summary_start + 2, column=pos_amt_col,
                    value=f"=SUM({pos_amt_letter}{first_pos_row}:{pos_amt_letter}{last_data_row})")
            ws.cell(row=summary_start + 2, column=pos_amt_col).font = BOLD_FONT

            if "Received Amount" in col_map:
                rcv_col = col_map["Received Amount"]
                rcv_letter = get_column_letter(rcv_col)
                ws.cell(row=summary_start + 3, column=pos_label_col, value="POS Net Total:").font = BOLD_FONT
                ws.cell(row=summary_start + 3, column=rcv_col,
                        value=f"=SUM({rcv_letter}{first_pos_row}:{rcv_letter}{last_data_row})")
                ws.cell(row=summary_start + 3, column=rcv_col).font = BOLD_FONT

            # Variance formula
            if "TXN_AMOUNT" in col_map:
                txn_col = col_map["TXN_AMOUNT"]
                txn_letter = get_column_letter(txn_col)
                ws.cell(row=summary_start + 4, column=pos_label_col, value="Gross Variance (POS - Bank):").font = BOLD_FONT
                ws.cell(row=summary_start + 4, column=pos_amt_col).font = BOLD_FONT
                # Variance = POS total - Bank total
                bank_sum_cell = f"{txn_letter}{summary_start}"
                pos_sum_cell = f"{pos_amt_letter}{summary_start + 2}"
                ws.cell(row=summary_start + 4, column=pos_amt_col,
                        value=f"={pos_sum_cell}-{bank_sum_cell}")

    # ── Phase 4: Create the Monthly Discrepancy Report ────────────────────
    status("Creating Monthly Discrepancy Report…")

    # Remove existing report sheet if it exists
    if "Monthly Discrepancy Report" in wb.sheetnames:
        del wb["Monthly Discrepancy Report"]

    report_ws = wb.create_sheet("Monthly Discrepancy Report", 0)

    # Header row
    report_headers = [
        "Date", "Bank Gross", "POS Gross", "Gross Diff",
        "Bank Net", "POS Net", "Net Diff",
        "Flagged Rows", "Auto-Summary"
    ]
    for ci, h in enumerate(report_headers, 1):
        cell = report_ws.cell(row=1, column=ci, value=h)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", wrap_text=True)
        cell.border = THIN_BORDER

    # Set column widths
    col_widths = [12, 14, 14, 14, 14, 14, 14, 12, 50]
    for ci, w in enumerate(col_widths, 1):
        report_ws.column_dimensions[get_column_letter(ci)].width = w

    # Write data rows — one per day WITH discrepancies (or all days for a full view)
    report_row = 2
    total_flagged = 0

    for sheet_name in date_tabs:
        result = all_sheet_data[sheet_name]
        
        # Always include every day in the report for completeness
        gross_diff = result.pos_gross_total - result.bank_gross_total
        net_diff = result.pos_net_total - result.bank_net_total
        summary = "; ".join(result.summary_reasons) if result.summary_reasons else "All matched"

        report_ws.cell(row=report_row, column=1, value=sheet_name).border = THIN_BORDER
        report_ws.cell(row=report_row, column=2, value=round(result.bank_gross_total, 3)).border = THIN_BORDER
        report_ws.cell(row=report_row, column=3, value=round(result.pos_gross_total, 3)).border = THIN_BORDER
        report_ws.cell(row=report_row, column=4, value=round(gross_diff, 3)).border = THIN_BORDER
        report_ws.cell(row=report_row, column=5, value=round(result.bank_net_total, 3)).border = THIN_BORDER
        report_ws.cell(row=report_row, column=6, value=round(result.pos_net_total, 3)).border = THIN_BORDER
        report_ws.cell(row=report_row, column=7, value=round(net_diff, 3)).border = THIN_BORDER
        report_ws.cell(row=report_row, column=8, value=result.flagged_count).border = THIN_BORDER
        report_ws.cell(row=report_row, column=9, value=summary).border = THIN_BORDER
        report_ws.cell(row=report_row, column=9).alignment = Alignment(wrap_text=True)

        # Highlight discrepancy rows
        if result.has_discrepancy:
            for ci in range(1, 10):
                report_ws.cell(row=report_row, column=ci).fill = RED_FILL
            total_flagged += result.flagged_count
        else:
            for ci in range(1, 10):
                report_ws.cell(row=report_row, column=ci).fill = GREEN_FILL

        # Number formatting for currency columns
        for ci in [2, 3, 4, 5, 6, 7]:
            report_ws.cell(row=report_row, column=ci).number_format = "#,##0.000"

        report_row += 1

    # Summary row at bottom
    report_row += 1
    report_ws.cell(row=report_row, column=1, value="TOTALS").font = BOLD_FONT
    report_ws.cell(row=report_row, column=1).border = THIN_BORDER
    for ci in range(2, 8):
        letter = get_column_letter(ci)
        report_ws.cell(row=report_row, column=ci,
                       value=f"=SUM({letter}2:{letter}{report_row - 2})")
        report_ws.cell(row=report_row, column=ci).font = BOLD_FONT
        report_ws.cell(row=report_row, column=ci).border = THIN_BORDER
        report_ws.cell(row=report_row, column=ci).number_format = "#,##0.000"
    report_ws.cell(row=report_row, column=8,
                   value=f"=SUM(H2:H{report_row - 2})")
    report_ws.cell(row=report_row, column=8).font = BOLD_FONT
    report_ws.cell(row=report_row, column=8).border = THIN_BORDER
    report_ws.cell(row=report_row, column=9, value=f"Total flagged: {total_flagged}").font = BOLD_FONT
    report_ws.cell(row=report_row, column=9).border = THIN_BORDER

    # Freeze top row
    report_ws.freeze_panes = "A2"

    # ── Phase 5: Save ─────────────────────────────────────────────────────
    base, ext = os.path.splitext(filepath)
    output_path = f"{base}_Audited{ext}"
    # If output file already exists, add a number
    counter = 1
    while os.path.exists(output_path):
        output_path = f"{base}_Audited_{counter}{ext}"
        counter += 1

    status(f"Saving: {output_path}")
    wb.save(output_path)
    status(f"✅ Audit complete! Saved to:\n{output_path}")

    return output_path


# ─── CLI Entry Point ──────────────────────────────────────────────────────────

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python bank_pos_audit.py <path_to_settlement.xlsx>")
        sys.exit(1)
    filepath = sys.argv[1]
    if not os.path.exists(filepath):
        print(f"File not found: {filepath}")
        sys.exit(1)
    result_path = run_audit(filepath, progress_callback=print)
    print(f"\nDone. Output: {result_path}")
