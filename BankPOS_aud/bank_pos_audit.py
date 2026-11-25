"""
Bank <-> POS Settlement Audit Tool
==================================
Reads a monthly settlement .xlsx with one tab per day (e.g. '1-11', '30-9'),
reconciles the Bank (NBB) rows against the POS (clinic system) rows on each
tab, and writes:

  * a "Bank Audit Status" and a "POS Audit Status" column on every day tab
    (placed in empty columns to the right, so no existing data is touched),
  * colour highlights on the key cells (green matched, red discrepancy,
    amber timing / commission difference),
  * a totals block under each day's data with live SUM / variance formulas,
  * a "Discrepancy Report" tab: one row per discrepancy with the reason,
  * a "Daily Summary" tab: one row per day, linked to the day-tab totals.

The source file is never overwritten; output is saved as <name>_Audited.xlsx.

Matching passes, per day:
  1. Exact match            same card last-4 / Transaction No. and same amount
  2. Split payments         one swipe = several POS bills, or several swipes
                            (same or different cards, e.g. '2829-7052') = one bill
  3. Wrong Transaction No.  same amount, different key (POS typing error)
  4. Amount mismatch        same key, different amount
  5. Timing difference      same key + amount found on another day (+/-3 days)
  6. Duplicate bill         POS bill repeated (same bill no. or same key+amount)
  7. Leftovers              Missing in POS / Missing in Bank
  + Net check on every matched pair: bank NET_AMOUNT vs POS Received Amount
    (commission / VAT deduction differences).
"""

import os
import re
import sys
from datetime import date, datetime
from itertools import combinations

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter, quote_sheetname

# ─── Styling ────────────────────────────────────────────────────────────────
GREEN_FILL = PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid")
RED_FILL = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
AMBER_FILL = PatternFill(start_color="FFEB9C", end_color="FFEB9C", fill_type="solid")
GREY_FILL = PatternFill(start_color="EDEDED", end_color="EDEDED", fill_type="solid")
HEADER_FILL = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
BOLD_FONT = Font(bold=True, size=11)
LINK_FONT = Font(color="0563C1", underline="single")
THIN_BORDER = Border(left=Side(style="thin"), right=Side(style="thin"),
                     top=Side(style="thin"), bottom=Side(style="thin"))
PROGRAM_FILL_COLOURS = {"C6EFCE", "FFC7CE", "FFEB9C"}

TOLERANCE = 0.005        # BHD tolerance for "same amount"
TIMING_WINDOW_DAYS = 3   # how far to look for timing differences
MAX_SPLIT_PARTS = 6      # largest group tried for split payments
NUM_FMT = "#,##0.000"

REPORT_SHEET = "Discrepancy Report"
SUMMARY_SHEET = "Daily Summary"
OLD_REPORT_SHEETS = {"Monthly Discrepancy Report", REPORT_SHEET, SUMMARY_SHEET}
BANK_STATUS_HDR = "Bank Audit Status"
POS_STATUS_HDR = "POS Audit Status"
OLD_STATUS_HDRS = {"Audit Status", BANK_STATUS_HDR, POS_STATUS_HDR}
TOTAL_LABELS = [
    "Audit: Bank Gross Total", "Audit: Bank Net Total",
    "Audit: POS Gross Total", "Audit: POS Net Total",
    "Audit: Gross Variance (POS - Bank)", "Audit: Net Variance (POS - Bank)",
]
OLD_TOTAL_LABELS = set(TOTAL_LABELS) | {
    "Bank Gross Total:", "Bank Net Total:", "POS Gross Total:", "POS Net Total:",
    "Gross Variance (POS - Bank):",
}

# Discrepancy categories
CAT_AMOUNT = "Amount Mismatch"
CAT_WRONG_TXN = "Wrong Transaction No."
CAT_MISSING_POS = "Missing in POS"
CAT_MISSING_BANK = "Missing in Bank"
CAT_TIMING = "Timing Difference"
CAT_DUPLICATE = "Duplicate Bill"
CAT_COMMISSION = "Commission / Net Difference"
CAT_NO_POS = "No POS Data"
CAT_NO_BANK = "No Bank Data"


# ─── Small helpers ──────────────────────────────────────────────────────────

def clean_header(value):
    """Header text with Excel's escaped carriage return (_x000D_), CR/LF and
    repeated spaces removed.  'Received _x000D_\\n Amount' -> 'Received Amount'."""
    if value is None:
        return ""
    s = str(value).replace("_x000D_", " ").replace("\r", " ").replace("\n", " ")
    return " ".join(s.split())


def header_key(value):
    """Comparison key for a header: lower-case, no spaces/underscores."""
    return re.sub(r"[\s_]", "", clean_header(value).lower())


def to_number(val):
    """Float from a cell value, or None if it is not numeric."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", "")
    if s.startswith("="):
        expr = s[1:].lstrip("+")
        if re.fullmatch(r"[\d.+\-*/() ]+", expr):
            try:
                return float(eval(expr, {"__builtins__": {}}, {}))  # literals only
            except Exception:
                return None
        return None
    try:
        return float(s)
    except ValueError:
        return None


def fmt(x):
    return f"{x:,.3f}"


def is_date_tab(name):
    return bool(re.fullmatch(r"\s*\d{1,2}-\d{1,2}\s*", name))


def tab_day_month(name):
    d, m = name.strip().split("-")
    return int(d), int(m)


def tab_dates(names):
    """Map each date-tab name to a real date (handles Dec -> Jan rollover)."""
    dm = {n: tab_day_month(n) for n in names}
    months = {m for _, m in dm.values()}
    year = 2000
    out = {}
    for n, (d, m) in dm.items():
        y = year + 1 if (12 in months and m == 1) else year
        try:
            out[n] = date(y, m, d)
        except ValueError:
            out[n] = date(y, m, 1)
    return out


def bank_key(card_value):
    """Last 4 digits of the bank CARD_NO ('446614XXXXXX3319' -> '3319'),
    leading zeros stripped so it lines up with POS ('0009' -> '9')."""
    if card_value is None:
        return ""
    s = str(card_value).strip()
    if s.startswith("="):
        return ""
    if s.endswith(".0"):
        s = s[:-2]
    digits = re.sub(r"\D", "", s[-4:]) if re.search(r"[Xx*]", s) else re.sub(r"\D", "", s)[-4:]
    return digits.lstrip("0") or ("0" if digits else "")


def pos_keys(txn_value):
    """POS Transaction No. -> set of keys.  '0825' -> {'825'};
    '2829-7052' -> {'2829', '7052'} (bill paid with two cards); '*047' -> {'47'}."""
    if txn_value is None:
        return set()
    s = str(txn_value).strip()
    if s.startswith("="):
        return set()
    if re.fullmatch(r"\d+\.0", s):
        s = s[:-2]
    parts = re.split(r"[-/,&+\s]+", s)
    keys = set()
    for p in parts:
        d = re.sub(r"\D", "", p)
        if d:
            keys.add(d.lstrip("0") or "0")
    return keys


def key_similarity(bkey, pkeys):
    """How alike a bank key and a POS key set are (0 = unrelated .. 3 = equal).
    Used to pair same-amount rows whose Transaction No. was typed wrongly."""
    best = 0
    for p in pkeys:
        if p == bkey:
            return 3
        if len(p) >= 3 and len(bkey) >= 3 and (bkey.startswith(p) or bkey.endswith(p)
                                               or p.startswith(bkey) or p.endswith(bkey)):
            best = max(best, 2)
        elif len(p) == len(bkey) and len(p) >= 3:
            diff = sum(1 for a, b in zip(p, bkey) if a != b)
            if diff == 1 or sorted(p) == sorted(bkey):
                best = max(best, 2)
            elif diff == 2:
                best = max(best, 1)
        elif abs(len(p) - len(bkey)) == 1 and min(len(p), len(bkey)) >= 3:
            longer, shorter = (p, bkey) if len(p) > len(bkey) else (bkey, p)
            if any(longer[:i] + longer[i + 1:] == shorter for i in range(len(longer))):
                best = max(best, 2)   # one digit dropped / added, e.g. 993 vs 9793
    return best


def sum_formula(col_letter, rows):
    """=SUM over exactly the given rows, compressed into ranges."""
    rows = sorted(set(rows))
    if not rows:
        return "=0"
    parts, start, prev = [], rows[0], rows[0]
    for r in rows[1:] + [None]:
        if r is not None and r == prev + 1:
            prev = r
            continue
        parts.append(f"{col_letter}{start}" if start == prev else f"{col_letter}{start}:{col_letter}{prev}")
        if r is not None:
            start = prev = r
    return f"=SUM({','.join(parts)})"


def cell_fill_rgb(cell):
    try:
        if cell.fill is None or cell.fill.fill_type != "solid":
            return None
        rgb = cell.fill.fgColor.rgb
        return rgb[-6:].upper() if isinstance(rgb, str) else None
    except Exception:
        return None


# ─── Data model ─────────────────────────────────────────────────────────────

class Txn:
    """One bank or POS line."""
    __slots__ = ("side", "sheet", "row", "key", "keys", "raw_key", "gross", "net",
                 "comm", "patient", "bill", "card_type", "time", "status", "fill",
                 "partner", "disc", "svc_pct", "vat_pct", "amount_formula")

    def __init__(self, side, sheet, row, gross, net):
        self.side = side            # 'bank' or 'pos'
        self.sheet = sheet
        self.row = row
        self.gross = gross
        self.net = net
        self.key = ""               # bank: last-4 ; pos: primary key
        self.keys = set()           # pos: all keys in Transaction No.
        self.raw_key = ""
        self.comm = None
        self.patient = ""
        self.bill = ""
        self.card_type = ""
        self.time = ""
        self.status = None          # text written to the Audit Status column
        self.fill = None
        self.partner = None
        self.disc = None            # Discrepancy this row belongs to
        self.svc_pct = None         # pos: Service Charge %
        self.vat_pct = None         # pos: VAT %
        self.amount_formula = ""    # pos: e.g. '=10+54' when the Amount cell is a formula

    @property
    def done(self):
        return self.status is not None

    def label(self):
        if self.side == "bank":
            return f"card ...{self.raw_key[-4:] if self.raw_key else self.key}"
        bill = f"Bill {self.bill}" if self.bill else f"row {self.row}"
        return f"{bill} (Txn No. {self.raw_key})"


class Discrepancy:
    """One line of the Discrepancy Report (bank and POS sides combined)."""

    def __init__(self, sheet, category, bank=None, pos=None, reason="", fill=RED_FILL,
                 bank_gross=None, pos_gross=None, bank_net=None, pos_net=None,
                 count_in_diff=True, main=True):
        self.sheet = sheet
        self.main = main            # False -> minor note (does not change the day's totals much)
        self.category = category
        self.bank = list(bank or [])
        self.pos = list(pos or [])
        self.reason = reason
        self.fill = fill
        self.staff_remark = ""
        self.count_in_diff = count_in_diff
        self.bank_gross = sum(t.gross for t in self.bank) if bank_gross is None else bank_gross
        self.pos_gross = sum(t.gross for t in self.pos) if pos_gross is None else pos_gross
        self.bank_net = sum(t.net for t in self.bank) if bank_net is None else bank_net
        self.pos_net = sum(t.net for t in self.pos) if pos_net is None else pos_net
        for t in self.bank + self.pos:
            t.disc = self

    @property
    def gross_diff(self):
        return self.pos_gross - self.bank_gross

    @property
    def net_diff(self):
        return self.pos_net - self.bank_net

    def ref(self):
        b = ", ".join(sorted({t.key for t in self.bank}))
        p = ", ".join(t.raw_key for t in self.pos if t.raw_key)
        if b and p and b != p:
            return f"Card {b} / POS {p}"
        return f"Card {b}" if b else (f"POS {p}" if p else "")

    def first_row(self):
        rows = [t.row for t in self.bank + self.pos]
        return min(rows) if rows else 1


class DayResult:
    def __init__(self, name):
        self.name = name
        self.date = None
        self.bank = []
        self.pos = []
        self.cols = {}
        self.discrepancies = []
        self.notes = []
        self.totals_cells = {}   # label -> cell coordinate on the day sheet
        self.empty = False

    @property
    def bank_gross(self):
        return sum(t.gross for t in self.bank)

    @property
    def bank_net(self):
        return sum(t.net for t in self.bank)

    @property
    def pos_gross(self):
        return sum(t.gross for t in self.pos)

    @property
    def pos_net(self):
        return sum(t.net for t in self.pos)


# ─── Parsing ────────────────────────────────────────────────────────────────

CARD_RE = re.compile(r"^\s*\d{4,8}[Xx*]{2,}\d{2,4}\s*$")


def _headers(ws):
    """List of (column, cleaned text, key) for row 1, duplicates kept."""
    out = []
    for c in range(1, ws.max_column + 1):
        v = ws.cell(row=1, column=c).value
        if v is None or str(v).strip() == "":
            continue
        out.append((c, clean_header(v), header_key(v)))
    return out


def _cols(headers, *keys):
    keys = {header_key(k) for k in keys}
    return [c for c, _, k in headers if k in keys]


def _nearest(cands, anchor, prefer_right=True):
    if not cands:
        return None
    if anchor is None:
        return cands[0]
    right = [c for c in cands if c > anchor]
    if prefer_right and right:
        return min(right)
    return min(cands, key=lambda c: abs(c - anchor))


def map_columns(ws, wsv, headers, warn):
    """Work out which column holds which field.  Copes with columns moving
    from day to day, duplicate headers (two CARD_NO / TXN_AMOUNT columns),
    and Excel's escaped line breaks in headers."""
    cols = {}
    pos_markers = _cols(headers, "Transaction No.", "Patient", "Bill No.")
    pos_start = min(pos_markers) if pos_markers else ws.max_column + 1

    # Bank side (left of the POS block)
    card_cands = [c for c in _cols(headers, "CARD_NO") if c < pos_start]
    if card_cands:
        def masked_count(c):
            return sum(1 for r in range(2, ws.max_row + 1)
                       if CARD_RE.match(str(wsv.cell(row=r, column=c).value or "")))
        scored = sorted(card_cands, key=lambda c: (-masked_count(c), c))
        cols["CARD_NO"] = scored[0]
        if len(card_cands) > 1:
            warn(f"{ws.title}: {len(card_cands)} CARD_NO columns; using "
                 f"{get_column_letter(scored[0])} (the one holding masked card numbers)")
    anchor = cols.get("CARD_NO")
    for field in ("TXN_AMOUNT", "NET_AMOUNT", "COMM_AMOUNT", "VAT_AMOUNT", "CARD_TYPE",
                  "TXN_DATE_TIME"):
        cands = [c for c in _cols(headers, field) if c < pos_start]
        col = _nearest(cands, anchor)
        if col:
            cols[field] = col
            if len(cands) > 1:
                warn(f"{ws.title}: {len(cands)} {field} columns; using {get_column_letter(col)}")

    # POS side
    txn = [c for c in _cols(headers, "Transaction No.")]
    if txn:
        cols["TXN_NO"] = txn[0]
        amt = [c for c in _cols(headers, "Amount") if c > txn[0]]
        if amt:
            cols["AMOUNT"] = amt[0]
        for field, names in (("RECEIVED", ("Received Amount",)),
                             ("PATIENT", ("Patient",)), ("BILL", ("Bill No.",)),
                             ("SVC_PCT", ("Service Charge %",)),
                             ("VAT_PCT", ("VAT %",)),
                             ("SVC_TYPE", ("Service Charge Type",))):
            cands = [c for c in _cols(headers, *names) if c >= pos_start]
            if cands:
                cols[field] = cands[0]
        if "AMOUNT" in cols and "RECEIVED" not in cols:
            warn(f"{ws.title}: no 'Received Amount' column found - POS net taken as POS gross")
    return cols


def read_day(ws, wsv, warn):
    day = DayResult(ws.title.strip())
    headers = _headers(ws)
    if not headers:
        day.empty = True
        return day
    cols = map_columns(ws, wsv, headers, warn)
    day.cols = cols

    def v(r, field):
        c = cols.get(field)
        if not c:
            return None
        val = wsv.cell(row=r, column=c).value
        if val is None:
            val = ws.cell(row=r, column=c).value
        return val

    if "CARD_NO" in cols and "TXN_AMOUNT" in cols:
        for r in range(2, ws.max_row + 1):
            raw = v(r, "CARD_NO")
            gross = to_number(v(r, "TXN_AMOUNT"))
            if raw is None or str(raw).strip() == "" or gross is None:
                continue
            key = bank_key(raw)
            if not key:
                continue
            net = to_number(v(r, "NET_AMOUNT"))
            t = Txn("bank", day.name, r, gross, gross if net is None else net)
            t.key, t.keys, t.raw_key = key, {key}, str(raw).strip()
            t.comm = to_number(v(r, "COMM_AMOUNT"))
            t.card_type = str(v(r, "CARD_TYPE") or "").strip()
            t.time = str(v(r, "TXN_DATE_TIME") or "").strip()
            day.bank.append(t)

    if "TXN_NO" in cols and "AMOUNT" in cols:
        for r in range(2, ws.max_row + 1):
            raw = v(r, "TXN_NO")
            gross = to_number(v(r, "AMOUNT"))
            patient = str(v(r, "PATIENT") or "").strip()
            bill = v(r, "BILL")
            bill = "" if bill is None else str(bill).strip()
            if bill.endswith(".0"):
                bill = bill[:-2]
            has_key = raw is not None and str(raw).strip() != ""
            if gross is None or not (has_key or patient or bill):
                continue
            net = to_number(v(r, "RECEIVED")) if "RECEIVED" in cols else None
            t = Txn("pos", day.name, r, gross, gross if net is None else net)
            t.keys = pos_keys(raw)
            t.key = sorted(t.keys)[0] if t.keys else ""
            raw_s = "" if raw is None else str(raw).strip()
            t.raw_key = raw_s[:-2] if re.fullmatch(r"\d+\.0", raw_s) else raw_s
            t.patient, t.bill = patient, bill
            t.card_type = str(v(r, "SVC_TYPE") or "").strip()
            t.svc_pct = to_number(v(r, "SVC_PCT"))
            t.vat_pct = to_number(v(r, "VAT_PCT"))
            f = ws.cell(row=r, column=cols["AMOUNT"]).value
            t.amount_formula = f if isinstance(f, str) and f.startswith("=") else ""
            day.pos.append(t)

    if not day.bank and not day.pos:
        day.empty = True
    return day


# ─── Matching ───────────────────────────────────────────────────────────────

STANDARD_RATES = {1.2, 1.8}   # replaced at run time by the POS rates actually used


def same(a, b):
    return abs(a - b) <= TOLERANCE


def open_rows(rows):
    return [t for t in rows if not t.done]


def set_status(t, status, fill, partner=None):
    t.status, t.fill = status, fill
    if partner is not None:
        t.partner = partner


def who(p):
    return f"{p.label()}, {p.patient}" if p.patient else p.label()


def link_all(rows, status_bank, status_pos, fill):
    bank = [t for t in rows if t.side == "bank"]
    pos = [t for t in rows if t.side == "pos"]
    for t in bank:
        set_status(t, status_bank, fill, pos[0] if pos else None)
    for t in pos:
        set_status(t, status_pos, fill, bank[0] if bank else None)


# -- explanations ----------------------------------------------------------

def bank_comm_rate(bank):
    """Bank commission % (before VAT) for a group of bank rows."""
    g = sum(t.gross for t in bank)
    if not g:
        return None
    if all(t.comm is not None for t in bank):
        return sum(t.comm for t in bank) / g * 100
    return (g - sum(t.net for t in bank)) / g / 1.10 * 100


def net_analysis(bank, pos):
    """Explain why bank NET differs from POS Received for rows whose gross
    amounts already agree.  Returns (text, is_main) or (None, False)."""
    bg, bn = sum(t.gross for t in bank), sum(t.net for t in bank)
    pg, pn = sum(t.gross for t in pos), sum(t.net for t in pos)
    diff = (pg - pn) - (bg - bn)          # POS expected deduction - bank deduction
    if abs(diff) <= TOLERANCE:
        return None, False
    for p in pos:
        if (p.svc_pct == 0 or p.vat_pct == 0) and p.gross:
            return (f"POS {who(p)} is zero-rated (service charge {p.svc_pct or 0:g}%, VAT {p.vat_pct or 0:g}%), "
                    f"so POS expects BHD {fmt(p.net)} but the bank paid net BHD {fmt(bn)} after "
                    f"commission + VAT - wrong tax/charge rate (0%) on the bill in the system."), True
    for p in pos:
        if p.gross > 0:
            implied = (p.gross - p.net) / p.gross * 100
            if implied < -0.01 or implied > 3.0:
                extra = f" (Amount entered as {p.amount_formula})" if p.amount_formula else ""
                return (f"POS Received Amount for {who(p)} is BHD {fmt(p.net)} against an Amount of "
                        f"BHD {fmt(p.gross)}{extra} - Received Amount not updated / entered wrongly; "
                        f"bank net is BHD {fmt(bn)}."), True
    rb = bank_comm_rate(bank)
    rates = {p.svc_pct for p in pos if p.svc_pct is not None}
    rp = rates.pop() if len(rates) == 1 else None
    card = ", ".join(sorted({t.card_type for t in bank if t.card_type})) or "card"
    ptype = ", ".join(sorted({p.card_type for p in pos if p.card_type})) or "n/a"
    if rb is not None and not any(abs(rb - r) < 0.05 for r in STANDARD_RATES):
        return (f"Bank charged {rb:.2f}% commission ({card}) but the POS service charge is "
                f"{rp if rp is not None else 'n/a'}% - non-standard commission rate; net differs by "
                f"BHD {fmt(-diff)}."), True
    if rb is not None and rp is not None and abs(rb - rp) >= 0.05:
        return (f"Card type mismatch: bank charged {rb:.2f}% ({card}) but POS recorded {ptype} at "
                f"{rp:g}% - net differs by BHD {fmt(-diff)}."), False
    return (f"Bank deducted BHD {fmt(bg - bn)} but POS expected BHD {fmt(pg - pn)} "
            f"(net differs by BHD {fmt(-diff)})."), abs(diff) >= 0.05


def nearby_same_key(t, days, dates, exclude=()):
    """Same card / Transaction No. on other days within the timing window."""
    out = []
    for name, day in days.items():
        if name == t.sheet or abs((dates[name] - dates[t.sheet]).days) > TIMING_WINDOW_DAYS:
            continue
        for o in day.bank + day.pos:
            if o in exclude:
                continue
            if (t.side == "bank" and o.side == "pos" and t.key in o.keys) or \
               (t.side == "pos" and o.side == "bank" and o.key in t.keys) or \
               (o.side == t.side and (t.keys & o.keys)):
                out.append(o)
    out.sort(key=lambda o: abs((dates[o.sheet] - dates[t.sheet]).days))
    return out


def describe_other(o):
    if o.side == "bank":
        return f"bank card ...{o.key} BHD {fmt(o.gross)} on {o.sheet} ({o.status or 'open'})"
    f = f" = {o.amount_formula}" if o.amount_formula else ""
    return f"POS {who(o)} BHD {fmt(o.gross)}{f} on {o.sheet} ({o.status or 'open'})"


def included_in_formula(p, days, dates):
    """Is this POS amount already inside another bill's Amount formula, e.g. '=10+54'?"""
    for o in nearby_same_key(p, days, dates) + [x for x in days[p.sheet].pos if x is not p]:
        if o.side != "pos" or not o.amount_formula:
            continue
        terms = re.findall(r"\d+(?:\.\d+)?", o.amount_formula)
        if any(same(float(x), p.gross) for x in terms):
            return o
    return None


def explain_amount(b, p, day):
    """Best data-driven explanation for a same-card amount difference."""
    diff = p.gross - b.gross   # POS - Bank
    hints = []
    if b.gross and same(b.gross, round(p.gross * 1.10, 3)):
        hints.append("bank amount = POS amount + 10% VAT -> VAT missing from the POS bill (bill zero-rated / VAT error)")
    elif p.gross and same(p.gross, round(b.gross * 1.10, 3)):
        hints.append("POS amount = bank amount + 10% VAT -> VAT added in POS but not charged on the card")
    elif b.gross and p.gross and abs(b.gross / p.gross - 0.5) <= 0.03:
        hints.append("card paid about 50% of the bill -> possible 50% discount / co-payment not reflected in POS")
    if p.amount_formula:
        hints.append(f"POS Amount is a formula ({p.amount_formula})")
    for o in open_rows(day.pos):
        if o is not p and same(o.gross, -diff):
            hints.append(f"difference equals {who(o)} BHD {fmt(o.gross)}")
            break
    for o in open_rows(day.bank):
        if o is not b and same(o.gross, diff):
            hints.append(f"difference equals another swipe, card ...{o.key} BHD {fmt(o.gross)}")
            break
    if diff > 0:
        base = (f"POS bill is BHD {fmt(diff)} more than the card payment - patient paid less by card "
                f"(discount / co-payment / balance paid in cash) or the bill amount in POS is wrong")
    else:
        base = (f"Card was charged BHD {fmt(-diff)} more than the POS bill - overpayment (refund may be due), "
                f"an older or other bill paid on the same swipe but not in POS, or wrong amount keyed on the terminal")
    return base + (". Note: " + "; ".join(hints) if hints else "") + "."


# -- same-day passes ------------------------------------------------------

def pass_exact(day):
    for b in day.bank:
        if b.done:
            continue
        cands = [p for p in open_rows(day.pos) if b.key in p.keys and same(b.gross, p.gross)]
        if cands:
            # prefer the POS row with a single key (plain number) first
            p = min(cands, key=lambda c: (len(c.keys), c.row))
            set_status(b, "Matched", GREEN_FILL, p)
            set_status(p, "Matched", GREEN_FILL, b)


def _subset_matching(target, cands, must=None):
    cands = cands[:14]
    for size in range(2, min(len(cands), MAX_SPLIT_PARTS) + 1):
        for combo in combinations(cands, size):
            if must and not any(c in must for c in combo):
                continue
            if same(sum(c.gross for c in combo), target):
                return list(combo)
    return None


def pass_split(day):
    # one bank swipe paying several POS bills (same card)
    for b in open_rows(day.bank):
        cands = [p for p in open_rows(day.pos) if b.key in p.keys]
        combo = _subset_matching(b.gross, cands) if len(cands) >= 2 else None
        if combo:
            set_status(b, f"Matched - one swipe covers {len(combo)} POS bills", GREEN_FILL)
            for p in combo:
                set_status(p, f"Matched - part of BHD {fmt(b.gross)} swipe (card {b.key})", GREEN_FILL, b)
    # several swipes paying one POS bill (same card, or cards listed as '2829-7052')
    for p in open_rows(day.pos):
        cands = [b for b in open_rows(day.bank) if b.key in p.keys]
        combo = _subset_matching(p.gross, cands) if len(cands) >= 2 else None
        if combo:
            set_status(p, f"Matched - paid with {len(combo)} card swipes", GREEN_FILL)
            for b in combo:
                set_status(b, f"Matched - part of {p.label()} (BHD {fmt(p.gross)})", GREEN_FILL, p)


def pass_group(day):
    """Several swipes <-> several bills linked by card numbers (e.g. bills '6792'
    and '6792-7052' paid by swipes on cards 6792 and 7052) whose totals agree."""
    rows = open_rows(day.bank) + open_rows(day.pos)
    parent = {id(t): id(t) for t in rows}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a in rows:
        for b in rows:
            if a is b:
                continue
            linked = (a.side == "bank" and b.side == "pos" and a.key in b.keys) or \
                     (a.side == "pos" and b.side == "pos" and a.keys & b.keys)
            if linked:
                parent[find(id(a))] = find(id(b))
    groups = {}
    for t in rows:
        groups.setdefault(find(id(t)), []).append(t)
    for g in groups.values():
        bank = [t for t in g if t.side == "bank"]
        pos = [t for t in g if t.side == "pos"]
        if bank and pos and len(g) >= 3 and same(sum(t.gross for t in bank), sum(t.gross for t in pos)):
            keys = ", ".join(sorted({t.key for t in bank}))
            link_all(g, f"Matched - {len(bank)} swipes = {len(pos)} bills (cards {keys})",
                     f"Matched - {len(pos)} bills = {len(bank)} swipes (cards {keys})", GREEN_FILL)


def pass_wrong_txn(day):
    """Same amount on both sides, different key -> Transaction No. typed wrongly.
    Also one swipe covering several bills where some bills carry a mistyped number."""
    pairs = []
    for b in open_rows(day.bank):
        for p in open_rows(day.pos):
            if same(b.gross, p.gross) and b.key not in p.keys:
                pairs.append((key_similarity(b.key, p.keys), b, p))
    pairs.sort(key=lambda x: -x[0])
    for score, b, p in pairs:
        if b.done or p.done:
            continue
        if score == 0:
            # unrelated numbers: only pair when the amount is unique on both sides
            nb = sum(1 for x in open_rows(day.bank) if same(x.gross, b.gross))
            npos = sum(1 for x in open_rows(day.pos) if same(x.gross, p.gross))
            if nb != 1 or npos != 1:
                continue
        likely = "typing error" if score >= 2 else "wrong card/transaction number entered"
        set_status(b, f"{CAT_WRONG_TXN} - POS has '{p.raw_key}'", AMBER_FILL, p)
        set_status(p, f"{CAT_WRONG_TXN} - bank card ends {b.key}", AMBER_FILL, b)
        _wrong_txn_disc(day, [b], [p], f"Same amount (BHD {fmt(b.gross)}) but POS Transaction No. "
                        f"'{p.raw_key}' does not match the bank card ending {b.key} - {likely} in POS "
                        f"({who(p)}). Correct the Transaction No. to {b.key}.")

    # one swipe = several bills, some with a mistyped / partial Transaction No.
    for b in open_rows(day.bank):
        op = open_rows(day.pos)
        anchors = [p for p in op if b.key in p.keys or key_similarity(b.key, p.keys) >= 2]
        if not anchors:
            continue
        akeys = set().union(*(a.keys for a in anchors))
        apat = {a.patient for a in anchors if a.patient}
        cands = [p for p in op if p in anchors or key_similarity(b.key, p.keys) >= 1
                 or (p.keys & akeys) or (p.patient and p.patient in apat)]
        if len(cands) < 2:
            continue
        combo = _subset_matching(b.gross, cands, must=anchors)
        if not combo:
            continue
        wrong = [p for p in combo if b.key not in p.keys]
        set_status(b, f"Matched - one swipe covers {len(combo)} POS bills (Txn No. typed wrongly)", AMBER_FILL)
        for p in combo:
            set_status(p, f"Part of BHD {fmt(b.gross)} swipe, card {b.key}"
                       + (" - Txn No. wrong" if p in wrong else ""), AMBER_FILL, b)
        bills = ", ".join(f"{who(p)} BHD {fmt(p.gross)}" for p in combo)
        _wrong_txn_disc(day, [b], combo,
                        f"One card swipe (card ...{b.key}, BHD {fmt(b.gross)}) pays {len(combo)} POS bills "
                        f"({bills}), but " + ", ".join(f"'{p.raw_key}'" for p in wrong)
                        + f" {'is' if len(wrong) == 1 else 'are'} not the card number - Transaction No. typed "
                        f"wrongly in POS; should be {b.key}.")


def _wrong_txn_disc(day, bank, pos, reason):
    note, net_main = net_analysis(bank, pos)
    if note:
        reason += " Net: " + note
    day.discrepancies.append(Discrepancy(day.name, CAT_WRONG_TXN, bank, pos, reason,
                                         RED_FILL if net_main else AMBER_FILL, main=net_main))


def pass_amount_mismatch(day):
    for b in open_rows(day.bank):
        cands = [p for p in open_rows(day.pos) if b.key in p.keys]
        if not cands:
            continue
        p = min(cands, key=lambda c: abs(c.gross - b.gross))
        set_status(b, f"{CAT_AMOUNT} - POS BHD {fmt(p.gross)}", RED_FILL, p)
        set_status(p, f"{CAT_AMOUNT} - bank BHD {fmt(b.gross)}", RED_FILL, b)
        reason = (f"Card ...{b.key}: bank BHD {fmt(b.gross)} vs POS {who(p)} BHD {fmt(p.gross)}. "
                  + explain_amount(b, p, day))
        day.discrepancies.append(Discrepancy(day.name, CAT_AMOUNT, [b], [p], reason, RED_FILL))


# -- cross-day passes -----------------------------------------------------

def pass_timing(days, dates):
    """Unmatched rows that match an unmatched row on another day (+/-3 days)."""
    names = list(days)
    for name in names:
        day = days[name]
        for t in day.bank + day.pos:
            if t.done:
                continue
            other_side = "pos" if t.side == "bank" else "bank"
            cands = []
            for other in names:
                if other == name:
                    continue
                gap = (dates[other] - dates[name]).days
                if abs(gap) > TIMING_WINDOW_DAYS:
                    continue
                for o in getattr(days[other], other_side):
                    if o.done or not same(o.gross, t.gross):
                        continue
                    if (t.side == "bank" and t.key in o.keys) or (t.side == "pos" and o.key in t.keys):
                        cands.append((abs(gap), gap, o))
            if not cands:
                continue
            _, gap, o = min(cands, key=lambda x: (x[0], x[1]))
            b, p = (t, o) if t.side == "bank" else (o, t)
            set_status(b, f"{CAT_TIMING} - in POS on {p.sheet}", AMBER_FILL, p)
            set_status(p, f"{CAT_TIMING} - in bank on {b.sheet}", AMBER_FILL, b)
            when = "after" if dates[b.sheet] > dates[p.sheet] else "before"
            days[b.sheet].discrepancies.append(Discrepancy(
                b.sheet, CAT_TIMING, [b], [],
                f"Card ...{b.key} BHD {fmt(b.gross)} settled by the bank on {b.sheet} but the POS bill "
                f"({who(p)}) is recorded on {p.sheet} - payment taken {when} the bill date; "
                f"nets off across the two days.", AMBER_FILL))
            days[p.sheet].discrepancies.append(Discrepancy(
                p.sheet, CAT_TIMING, [], [p],
                f"POS {who(p)} BHD {fmt(p.gross)} is reflected in the bank on {b.sheet} "
                f"(card ...{b.key}); nets off across the two days.", AMBER_FILL))


def pass_cross_day_groups(days, dates):
    """Same card used over several days where total payments = total bills
    (e.g. a patient paying 7 + 28.8 BHD over two days for bills of 16 + 19.8)."""
    keys = {}
    for day in days.values():
        for t in open_rows(day.bank):
            keys.setdefault(t.key, []).append(t)
        for t in open_rows(day.pos):
            for k in t.keys:
                keys.setdefault(k, []).append(t)
    for k, rows in keys.items():
        rows = [t for t in rows if not t.done]
        sheets = sorted({t.sheet for t in rows}, key=lambda n: dates[n])
        if len(sheets) < 2:
            continue
        found = None
        for i, s0 in enumerate(sheets):
            for s1 in sheets[i + 1:]:
                if (dates[s1] - dates[s0]).days > TIMING_WINDOW_DAYS:
                    break
                win = [t for t in rows if dates[s0] <= dates[t.sheet] <= dates[s1]]
                bank = [t for t in win if t.side == "bank"]
                pos = [t for t in win if t.side == "pos"]
                if bank and pos and same(sum(t.gross for t in bank), sum(t.gross for t in pos)):
                    found = (bank, pos)
                    break
            if found:
                break
        if not found:
            continue
        bank, pos = found
        total = sum(t.gross for t in bank)
        story = ("; ".join(f"bank {t.sheet} BHD {fmt(t.gross)}" for t in bank) + " vs "
                 + "; ".join(f"POS {t.sheet} {t.label()} BHD {fmt(t.gross)}" for t in pos))
        span = sorted({t.sheet for t in bank + pos}, key=lambda n: dates[n])
        for t in bank + pos:
            set_status(t, f"{CAT_TIMING} - card {k} spread over {', '.join(span)}", AMBER_FILL)
        for s in span:
            b = [t for t in bank if t.sheet == s]
            p = [t for t in pos if t.sheet == s]
            days[s].discrepancies.append(Discrepancy(
                s, CAT_TIMING, b, p,
                f"Card ...{k}: payments and bills recorded on different days ({', '.join(span)}). "
                f"Total paid BHD {fmt(total)} = total billed BHD {fmt(total)} ({story}) - "
                f"nets to zero across these days.", AMBER_FILL))


def pass_duplicates(days, dates):
    """Open POS rows that repeat a bill already recorded (same bill no., or same
    Transaction No., amount and patient)."""
    for name, day in days.items():
        for p in open_rows(day.pos):
            hit = None
            for other_name, other in days.items():
                if abs((dates[other_name] - dates[name]).days) > TIMING_WINDOW_DAYS:
                    continue
                for o in other.pos:
                    if o is p or (o.status or "").startswith(CAT_DUPLICATE):
                        continue
                    same_bill = bool(p.bill) and o.bill == p.bill
                    same_txn = (bool(p.keys) and o.keys == p.keys and same(o.gross, p.gross)
                                and bool(p.patient) and o.patient == p.patient)
                    if same_bill or same_txn:
                        hit = o
                        break
                if hit:
                    break
            if not hit:
                continue
            where = "the same day" if hit.sheet == name else hit.sheet
            set_status(p, f"{CAT_DUPLICATE} - also on {where} row {hit.row}", RED_FILL, hit)
            reason = (f"POS {who(p)} BHD {fmt(p.gross)} is recorded again on {where} (row {hit.row}) "
                      f"but there is only one card payment - duplicated bill in POS.")
            day.discrepancies.append(Discrepancy(name, CAT_DUPLICATE, [], [p], reason, RED_FILL))


def pass_leftovers(day, days, dates):
    for b in open_rows(day.bank):
        set_status(b, CAT_MISSING_POS, RED_FILL)
        when = f" at {b.time.split(' ', 1)[1]}" if " " in b.time else ""
        reason = (f"Card ...{b.key} ({b.card_type or 'card'}) charged BHD {fmt(b.gross)}{when} and settled "
                  f"by the bank, but no POS bill has this card number/amount - payment not entered in sales "
                  f"(or bill cancelled / recorded under another payment method).")
        near = nearby_same_key(b, days, dates)
        if near:
            reason += " Same card also: " + "; ".join(describe_other(o) for o in near[:3]) + "."
        day.discrepancies.append(Discrepancy(day.name, CAT_MISSING_POS, [b], [], reason, RED_FILL))
    for p in open_rows(day.pos):
        set_status(p, CAT_MISSING_BANK, RED_FILL)
        inc = included_in_formula(p, days, dates)
        if inc:
            reason = (f"POS {who(p)} BHD {fmt(p.gross)} has no bank payment of its own - the amount is already "
                      f"included in {who(inc)} on {inc.sheet} (Amount {inc.amount_formula}), which the bank paid. "
                      f"The bill is counted twice in POS.")
        else:
            reason = (f"POS {who(p)} BHD {fmt(p.gross)} is recorded as a card payment but no bank transaction "
                      f"matches - check the Transaction No., whether it was paid by cash/another method, or "
                      f"whether the card payment failed / was not settled.")
            near = nearby_same_key(p, days, dates)
            if near:
                reason += " Same card number also: " + "; ".join(describe_other(o) for o in near[:3]) + "."
        day.discrepancies.append(Discrepancy(day.name, CAT_MISSING_BANK, [], [p], reason, RED_FILL))


def pass_net_check(day):
    """Gross matched, but bank NET (after commission/VAT) differs from POS Received."""
    seen = set()
    rows = day.bank + day.pos
    for t in rows:
        if t.fill is not GREEN_FILL or id(t) in seen:
            continue
        group = {id(t): t}
        frontier = [t]
        while frontier:
            x = frontier.pop()
            for y in rows:
                if id(y) in group or y.fill is not GREEN_FILL:
                    continue
                if y.partner is x or x.partner is y or (x.partner is not None and y.partner is x.partner):
                    group[id(y)] = y
                    frontier.append(y)
        seen.update(group)
        bank = [g for g in group.values() if g.side == "bank"]
        pos = [g for g in group.values() if g.side == "pos"]
        if not bank or not pos:
            continue
        note, is_main = net_analysis(bank, pos)
        if not note:
            continue
        bg = sum(g.gross for g in bank)
        reason = (f"Gross matches (BHD {fmt(bg)}, card ...{', '.join(sorted({g.key for g in bank}))}, "
                  f"{', '.join(who(p) for p in pos)}), but the net differs. " + note)
        for g in group.values():
            g.status = (g.status or "Matched") + " - net differs"
            g.fill = AMBER_FILL
        day.discrepancies.append(Discrepancy(day.name, CAT_COMMISSION, bank, pos, reason,
                                             RED_FILL if is_main else AMBER_FILL,
                                             count_in_diff=False, main=is_main))


# ─── Staff remarks (optional) ──────────────────────────────────────────────

def read_staff_remarks(wb):
    """If the workbook already has a staff 'Report' tab (Date | Source | TXN # | Remark,
    or the older Date | Ref | Amount | Remark layout) return its rows so the
    program's findings can be shown next to the staff's remarks."""
    out = []
    for name in wb.sheetnames:
        if name.strip().lower() not in ("report", "staff report", "audit report"):
            continue
        ws = wb[name]
        hdr = {header_key(c.value): c.column for c in ws[1] if c.value}
        dcol = hdr.get("date")
        tcol = hdr.get("txn#") or hdr.get("txn") or hdr.get("transactionno.")
        rcol = hdr.get("remark") or hdr.get("remarks") or hdr.get("reason")
        acol = hdr.get("amount")
        if not (dcol and rcol):
            dcol, tcol, acol, rcol = 1, 2, 3, 4   # layout without headers
        for r in range(1, ws.max_row + 1):
            dv, rv = ws.cell(row=r, column=dcol).value, ws.cell(row=r, column=rcol).value
            if dv is None or rv is None:
                continue
            if isinstance(dv, datetime):
                d, m = dv.day, dv.month
            else:
                mt = re.match(r"\s*(\d{1,2})[-/](\d{1,2})", str(dv))
                if not mt:
                    continue
                d, m = int(mt.group(1)), int(mt.group(2))
            ref = str(ws.cell(row=r, column=tcol).value or "").strip() if tcol else ""
            amt = to_number(ws.cell(row=r, column=acol).value) if acol else None
            out.append({"day": d, "month": m, "ref": ref, "amount": amt,
                        "remark": " ".join(str(rv).split()), "matched": False})
    return out


def attach_staff_remarks(days, remarks):
    for rm in remarks:
        tab = next((n for n in days if tab_day_month(n) == (rm["day"], rm["month"])), None)
        if not tab:
            continue
        ref = rm["ref"]
        ref_clean = re.sub(r"(?i)^bill\s*", "", ref).strip()
        ref_keys = pos_keys(ref) if re.search(r"\d", ref) else set()
        best, best_score = None, 0
        for disc in days[tab].discrepancies:
            ids = set()
            for t in disc.bank + disc.pos:
                ids |= t.keys | {t.key}
                if t.bill:
                    ids |= {t.bill, re.sub(r"\D", "", t.bill).lstrip("0")}
            score = 0
            if ref_clean and (ref_clean in ids or ref_keys & ids):
                score += 4
            if rm["amount"] is not None and any(same(rm["amount"], x) for x in
                                                [abs(disc.gross_diff), abs(disc.net_diff)]
                                                + [t.gross for t in disc.bank + disc.pos]):
                score += 2
            if score and disc.main:
                score += 1
            if score > best_score:
                best, best_score = disc, score
        if best is None or best_score < 4 and rm["amount"] is None:
            continue
        best.staff_remark = (best.staff_remark + " | " if best.staff_remark else "") + rm["remark"]
        rm["matched"] = True
    return [rm for rm in remarks if not rm["matched"]]


# ─── Writing ────────────────────────────────────────────────────────────────

def _last_used(ws):
    """(last row, last column) that actually contain a value."""
    lr = lc = 0
    for row in ws.iter_rows():
        for c in row:
            if c.value is not None and str(c.value).strip() != "":
                lr = max(lr, c.row)
                lc = max(lc, c.column)
    return lr, lc


def _clear_previous_audit(ws, cols):
    """Make re-running on an already-audited file safe: remove our own status
    columns, totals block and highlight fills from a previous run."""
    for c in list(ws[1]):
        if clean_header(c.value) in OLD_STATUS_HDRS:
            # Only clear if every value below looks like ours (old versions
            # overwrote 'Service Charge Type'; leave such columns to the user).
            vals = [ws.cell(row=r, column=c.column).value for r in range(2, ws.max_row + 1)]
            ours = all(v is None or str(v).startswith((
                "Matched", CAT_AMOUNT, CAT_WRONG_TXN, "Missing in", CAT_TIMING, CAT_DUPLICATE,
                "No POS", "No bank", "Amount Mismatch", "Timing Difference")) for v in vals)
            if ours:
                for r in range(1, ws.max_row + 1):
                    ws.cell(row=r, column=c.column).value = None
                    ws.cell(row=r, column=c.column).fill = PatternFill(fill_type=None)
    # Totals block from a previous run: clear the label and only the one value
    # cell that run wrote on that row (staff formulas on the same row are kept).
    c_txn, c_net = cols.get("TXN_AMOUNT"), cols.get("NET_AMOUNT")
    c_amt, c_rcv = cols.get("AMOUNT"), cols.get("RECEIVED")
    for row in ws.iter_rows():
        for c in row:
            if not (isinstance(c.value, str) and c.value.strip() in OLD_TOTAL_LABELS):
                continue
            lab = c.value.strip()
            if lab in ("Bank Gross Total:", "POS Gross Total:", "Gross Variance (POS - Bank):"):
                targets = [c.column + 1]                       # old program layout
            elif lab == "Bank Net Total:":
                targets = [c_net]
            elif lab == "POS Net Total:":
                targets = [c_rcv]
            else:                                               # this program's labels
                targets = {TOTAL_LABELS[0]: [c_txn], TOTAL_LABELS[1]: [c_net or c_txn],
                           TOTAL_LABELS[2]: [c_amt], TOTAL_LABELS[3]: [c_rcv or c_amt],
                           TOTAL_LABELS[4]: [c_amt or c_txn],
                           TOTAL_LABELS[5]: [c_rcv or c_net or c_amt or c_txn]}[lab]
            for col in targets:
                if col:
                    cell = ws.cell(row=c.row, column=col)
                    if isinstance(cell.value, str) and cell.value.startswith("="):
                        cell.value = None
            c.value = None


def write_day(ws, day):
    _clear_previous_audit(ws, day.cols)
    if day.empty:
        return
    cols = day.cols
    last_row, last_col = _last_used(ws)
    bank_status_col, pos_status_col = last_col + 2, last_col + 3

    def paint(cell, fill):
        cur = cell_fill_rgb(cell)
        if cur is None or cur in PROGRAM_FILL_COLOURS:   # never cover the staff's own highlights
            cell.fill = fill

    for hdr_col, hdr in ((bank_status_col, BANK_STATUS_HDR), (pos_status_col, POS_STATUS_HDR)):
        cell = ws.cell(row=1, column=hdr_col, value=hdr)
        cell.font = BOLD_FONT
        ws.column_dimensions[get_column_letter(hdr_col)].width = 42

    for t in day.bank:
        for f in ("CARD_NO", "TXN_AMOUNT", "NET_AMOUNT"):
            if f in cols and t.fill:
                paint(ws.cell(row=t.row, column=cols[f]), t.fill)
        c = ws.cell(row=t.row, column=bank_status_col, value=t.status)
        if t.fill:
            c.fill = t.fill
    for t in day.pos:
        for f in ("TXN_NO", "AMOUNT", "RECEIVED"):
            if f in cols and t.fill:
                paint(ws.cell(row=t.row, column=cols[f]), t.fill)
        c = ws.cell(row=t.row, column=pos_status_col, value=t.status)
        if t.fill:
            c.fill = t.fill

    # Totals block, below everything already on the sheet (never overwrites)
    start = last_row + 3
    cells = {}

    def put(offset, label, col, formula):
        r = start + offset
        ws.cell(row=r, column=max(1, col - 1), value=label).font = BOLD_FONT
        c = ws.cell(row=r, column=col, value=formula)
        c.font = BOLD_FONT
        c.number_format = NUM_FMT
        cells[label] = f"{get_column_letter(col)}{r}"

    bank_rows = [t.row for t in day.bank]
    pos_rows = [t.row for t in day.pos]
    if day.bank:
        put(0, TOTAL_LABELS[0], cols["TXN_AMOUNT"], sum_formula(get_column_letter(cols["TXN_AMOUNT"]), bank_rows))
        net_col = cols.get("NET_AMOUNT", cols["TXN_AMOUNT"])
        put(1, TOTAL_LABELS[1], net_col, sum_formula(get_column_letter(net_col), bank_rows))
    if day.pos:
        put(2, TOTAL_LABELS[2], cols["AMOUNT"], sum_formula(get_column_letter(cols["AMOUNT"]), pos_rows))
        rcv_col = cols.get("RECEIVED", cols["AMOUNT"])
        put(3, TOTAL_LABELS[3], rcv_col, sum_formula(get_column_letter(rcv_col), pos_rows))
    g = lambda k: cells.get(k, "0")
    var_col = cols.get("AMOUNT") or cols.get("TXN_AMOUNT")
    rcv_var_col = cols.get("RECEIVED") or cols.get("NET_AMOUNT") or var_col
    put(4, TOTAL_LABELS[4], var_col, f"={g(TOTAL_LABELS[2])}-{g(TOTAL_LABELS[0])}")
    put(5, TOTAL_LABELS[5], rcv_var_col, f"={g(TOTAL_LABELS[3])}-{g(TOTAL_LABELS[1])}")
    day.totals_cells = cells


def _link(ws_name, row):
    return f"#{quote_sheetname(ws_name)}!A{row}"


def _header_row(ws, headers, widths):
    for i, (h, w) in enumerate(zip(headers, widths), 1):
        c = ws.cell(row=1, column=i, value=h)
        c.fill, c.font, c.border = HEADER_FILL, HEADER_FONT, THIN_BORDER
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = w


def write_report(wb, days, order, unmatched_remarks=(), warnings=()):
    for name in list(wb.sheetnames):
        if name in OLD_REPORT_SHEETS:
            del wb[name]

    # ── Discrepancy Report: one row per discrepancy (bank + POS side together) ──
    ws = wb.create_sheet(REPORT_SHEET, 0)
    headers = ["Date", "Severity", "Type", "Card / Txn No.", "Bill No.", "Patient",
               "Bank Amount", "POS Amount", "Difference (POS - Bank)",
               "Bank Net", "POS Net", "Net Difference (POS - Bank)",
               "Reason", "Staff Remark", "Go to row"]
    _header_row(ws, headers, [9, 12, 22, 18, 12, 26, 12, 12, 14, 12, 12, 14, 90, 40, 11])
    r = 2
    for name in order:
        for d in days[name].discrepancies:
            bills = ", ".join(t.bill for t in d.pos if t.bill)
            patients = ", ".join(sorted({t.patient for t in d.pos if t.patient}))
            vals = [name, "Discrepancy" if d.main else "Minor", d.category, d.ref(), bills, patients,
                    round(d.bank_gross, 3) if d.bank else None,
                    round(d.pos_gross, 3) if d.pos else None,
                    round(d.gross_diff, 3),
                    round(d.bank_net, 3) if d.bank else None,
                    round(d.pos_net, 3) if d.pos else None,
                    round(d.net_diff, 3),
                    d.reason, d.staff_remark, "Open"]
            for i, val in enumerate(vals, 1):
                c = ws.cell(row=r, column=i, value=val)
                c.border = THIN_BORDER
                c.alignment = Alignment(vertical="top", wrap_text=i in (6, 13, 14))
                if 7 <= i <= 12:
                    c.number_format = NUM_FMT
                if i <= 4:
                    c.fill = d.fill
            link = ws.cell(row=r, column=15)
            link.hyperlink = _link(name, d.first_row())
            link.font = LINK_FONT
            r += 1
    for rm in unmatched_remarks:
        vals = [f"{rm['day']}-{rm['month']}", "Staff note", "Not found by audit", rm["ref"], None, None,
                None, None, rm["amount"], None, None, None,
                "Staff remark that does not correspond to any open discrepancy in the current data "
                "(the item may already have been corrected in the sheet).", rm["remark"], None]
        for i, val in enumerate(vals, 1):
            c = ws.cell(row=r, column=i, value=val)
            c.border = THIN_BORDER
            c.fill = GREY_FILL
            c.alignment = Alignment(vertical="top", wrap_text=i in (13, 14))
        r += 1
    if r == 2:
        ws.cell(row=2, column=1, value="No discrepancies found.")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(r - 1, 1)}"

    # ── Daily Summary: one row per day, linked to the totals on each day tab ──
    ss = wb.create_sheet(SUMMARY_SHEET, 1)
    sh = ["Date", "Bank Gross", "POS Gross", "Gross Diff (POS - Bank)", "Bank Net", "POS Net",
          "Net Diff (POS - Bank)", "Discrepancies", "Minor notes", "Summary"]
    _header_row(ss, sh, [9, 13, 13, 14, 13, 13, 14, 13, 11, 80])
    row = 2
    for name in order:
        day = days[name]
        q = quote_sheetname(name)
        tc = day.totals_cells

        def ref(label):
            return f"={q}!{tc[label]}" if label in tc else 0

        main = [d for d in day.discrepancies if d.main]
        minor = [d for d in day.discrepancies if not d.main]
        if day.empty:
            summary = "Empty sheet - no data"
        elif not day.discrepancies:
            summary = "All matched"
        else:
            parts = []
            for group, tag in ((main, ""), (minor, " (minor)")):
                counts = {}
                for d in group:
                    counts[d.category] = counts.get(d.category, 0) + 1
                parts += [f"{n} x {cat}{tag}" for cat, n in counts.items()]
            summary = "; ".join(parts)
        vals = [name, ref(TOTAL_LABELS[0]), ref(TOTAL_LABELS[2]), f"=C{row}-B{row}",
                ref(TOTAL_LABELS[1]), ref(TOTAL_LABELS[3]), f"=F{row}-E{row}",
                len(main), len(minor), summary]
        fill = GREY_FILL if day.empty else (RED_FILL if main else (AMBER_FILL if minor else GREEN_FILL))
        for i, val in enumerate(vals, 1):
            c = ss.cell(row=row, column=i, value=val)
            c.border = THIN_BORDER
            c.fill = fill
            if 2 <= i <= 7:
                c.number_format = NUM_FMT
            if i == 10:
                c.alignment = Alignment(wrap_text=True, vertical="top")
        if not day.empty:
            ss.cell(row=row, column=1).hyperlink = _link(name, 1)
            ss.cell(row=row, column=1).font = LINK_FONT
        row += 1
    total_row = row + 1
    ss.cell(row=total_row, column=1, value="TOTALS").font = BOLD_FONT
    for ci in range(2, 10):
        L = get_column_letter(ci)
        c = ss.cell(row=total_row, column=ci, value=f"=SUM({L}2:{L}{row - 1})")
        c.font, c.border = BOLD_FONT, THIN_BORDER
        if ci <= 7:
            c.number_format = NUM_FMT
    n_main = sum(1 for n in order for d in days[n].discrepancies if d.main)
    n_minor = sum(1 for n in order for d in days[n].discrepancies if not d.main)
    ss.cell(row=total_row, column=10,
            value=f"{n_main} discrepancies and {n_minor} minor notes").font = BOLD_FONT
    if warnings:
        wr = total_row + 2
        ss.cell(row=wr, column=1, value="Notes on the file layout:").font = BOLD_FONT
        for i, w in enumerate(warnings, 1):
            ss.cell(row=wr + i, column=1, value=w)
    ss.freeze_panes = "A2"


# ─── Orchestration ──────────────────────────────────────────────────────────

class AuditResult:
    def __init__(self, days, order, warnings, output_path=None):
        self.days = days
        self.order = order
        self.warnings = warnings
        self.output_path = output_path
        self.unmatched_remarks = []

    @property
    def discrepancies(self):
        return [d for n in self.order for d in self.days[n].discrepancies]


def audit_workbook(wb, wbv, status=print):
    """Run the reconciliation on loaded workbooks (formula + cached-value copies).
    Modifies wb in place and returns an AuditResult."""
    warnings = []

    def warn(msg):
        warnings.append(msg)
        status("  ! " + msg)

    tabs = [n for n in wb.sheetnames if is_date_tab(n)]
    dates = tab_dates(tabs)
    order = sorted(tabs, key=lambda n: dates[n])
    status(f"Found {len(order)} date sheets: {', '.join(order)}")

    days = {}
    for name in order:
        status(f"Reading: {name}")
        days[name] = read_day(wb[name], wbv[name], warn)
        days[name].date = dates[name]

    # POS service-charge rates in normal use (e.g. 1.2% debit, 1.8% credit)
    global STANDARD_RATES
    counts = {}
    for d in days.values():
        for p in d.pos:
            if p.svc_pct:
                counts[round(p.svc_pct, 2)] = counts.get(round(p.svc_pct, 2), 0) + 1
    common = {r for r, n in counts.items() if n >= 3}
    if common:
        STANDARD_RATES = common

    full = {n: d for n, d in days.items() if d.bank and d.pos}
    for name in order:
        day = days[name]
        if day.empty:
            continue
        if day.bank and not day.pos:
            for b in day.bank:
                set_status(b, "No POS data on this sheet", AMBER_FILL)
        elif day.pos and not day.bank:
            for p in day.pos:
                set_status(p, "No bank data on this sheet", AMBER_FILL)
    for day in full.values():
        pass_exact(day)
        pass_split(day)
        pass_group(day)
    pass_timing(full, dates)
    for day in full.values():
        pass_wrong_txn(day)
    pass_cross_day_groups(full, dates)
    for day in full.values():
        pass_amount_mismatch(day)
    pass_duplicates(full, dates)
    for day in full.values():
        pass_leftovers(day, full, dates)
        pass_net_check(day)
    for name in order:
        day = days[name]
        if day.bank and not day.pos:
            day.discrepancies.append(Discrepancy(
                name, CAT_NO_POS, day.bank, [],
                f"{len(day.bank)} bank transactions (BHD {fmt(day.bank_gross)}) but no POS data on this "
                f"sheet - POS sales for this day not entered yet (or this is a previous-month settlement).",
                AMBER_FILL))
        elif day.pos and not day.bank:
            day.discrepancies.append(Discrepancy(
                name, CAT_NO_BANK, [], day.pos,
                f"{len(day.pos)} POS card bills (BHD {fmt(day.pos_gross)}) but no bank data on this sheet - "
                f"bank statement for this day not pasted yet.", AMBER_FILL))
        # real discrepancies first, then minor notes; each in sheet-row order
        day.discrepancies.sort(key=lambda d: (not d.main, d.first_row()))

    unmatched = attach_staff_remarks(days, read_staff_remarks(wb))
    res = AuditResult(days, order, warnings)
    res.unmatched_remarks = unmatched
    return res


def output_path_for(filepath):
    base, ext = os.path.splitext(filepath)
    if base.endswith("_Audited"):
        base = base[: -len("_Audited")]
    out = f"{base}_Audited{ext}"
    n = 1
    while os.path.exists(out):
        out = f"{base}_Audited_{n}{ext}"
        n += 1
    return out


def run_audit(filepath, progress_callback=None, output_path=None, return_result=False):
    """Main entry point (used by the GUI).  Returns the saved file path
    (or the AuditResult when return_result=True)."""
    def status(msg):
        if progress_callback:
            progress_callback(msg)

    status("Loading workbook...")
    wb = load_workbook(filepath)
    wbv = load_workbook(filepath, data_only=True)

    result = audit_workbook(wb, wbv, status)

    for name in result.order:
        status(f"Writing: {name}")
        write_day(wb[name], result.days[name])
    status("Creating Discrepancy Report and Daily Summary...")
    write_report(wb, result.days, result.order, result.unmatched_remarks, result.warnings)
    try:
        wb.calculation.fullCalcOnLoad = True   # Excel recalculates the new formulas on open
    except Exception:
        pass

    output_path = output_path or output_path_for(filepath)
    status(f"Saving: {output_path}")
    wb.save(output_path)
    n_main = sum(1 for d in result.discrepancies if d.main)
    n_minor = len(result.discrepancies) - n_main
    status(f"Audit complete - {n_main} discrepancies, {n_minor} minor notes. Saved to:\n{output_path}")
    result.output_path = output_path
    return result if return_result else output_path


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python bank_pos_audit.py <path_to_settlement.xlsx>")
        sys.exit(1)
    fp = sys.argv[1]
    if not os.path.exists(fp):
        print(f"File not found: {fp}")
        sys.exit(1)
    print(f"\nDone. Output: {run_audit(fp, progress_callback=print)}")
