"""
A second, independent reading of the statement of changes in equity (SOCE) and the statement of cash flows,
taken from the PDF text layer, used to cross-check what Gemini read from the (often scanned) balance sheet and P&L.

Why: a misread can move the same amount between net profit and an equity account (e.g. the current account).
The balance sheet still balances and the P&L still adds up, so only a reading from another statement catches it.
The SOCE and cash flow pages carry a text layer far more often than the balance sheet and P&L.

Rule: never guess. A value that cannot be placed in a column is left out, and the check that needs it is not_run.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pymupdf

from findings import Finding

if TYPE_CHECKING:
    from sem_map import SijilatSubmission

MIN_TEXT_CHARS = 150      # below this a page is treated as scanned (same threshold as sem_map's slicer)
TITLE_ROWS = 8            # the statement title must be within the first rows of the page

SOCE_TITLE_RE = re.compile(r"changes\s+in\s+(?:[a-z'’]+\s+){0,2}equity")
CF_TITLE_RE = re.compile(r"statement\s+of\s+cash\s+flows?|cash\s+flows?\s+statement")
AMOUNT_RE = re.compile(r"^(\()?([-−–]?)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(\))?$")
DASHES = {"-", "–", "—", "−"}
YEAR_RE = re.compile(r"^(19|20)\d\d$")
MONTHS = {
    "january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
    "november", "december", "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
}
CURRENCY_WORDS = {"bd", "bhd", "bd'000", "bhd'000", "bahraini", "dinars", "dinar", "us$", "usd"}

ROLE_LABELS = {
    "share_capital": ("Share / Issued Capital",),
    "statutory_reserve": ("Statutory Reserve",),
    # 'Unappropriated profits' is the other Sijilat label for the same balance; leaving it out turned a correct
    # extraction into a hard block whenever Gemini chose it.
    "retained_earnings": ("Accumelated losses or deficit/Retained Earnings", "Unappropriated profits"),
    "current_account": ("Partners Current Account",),
}
CASH_LABELS = ("Cash And Cash Equivalents", "Bank balance and cash")

SOCE_IDS = ["soce.net_profit"] + [f"soce.equity.{r}" for r in ROLE_LABELS] + ["soce.total_equity"]
CF_IDS = ["cashflow.net_profit", "cashflow.closing_cash"]


# ---------------------------------------------------------------- public data shapes

@dataclass
class Movement:
    label: str
    values: dict[str, float]
    complete: bool = True     # False if a figure on this row could not be placed in a column


@dataclass
class EquityStatement:
    columns: list[str]
    opening: dict[str, float]
    closing: dict[str, float]
    profit: float | None
    transfer_to_statutory_reserve: float | None
    page: int
    first_period: bool
    movements: list[Movement] = field(default_factory=list)
    profit_label: str = ""
    decimals: int = 0


@dataclass
class CashFlow:
    profit: float | None
    closing_cash: float | None
    page: int
    decimals: int = 0


# ---------------------------------------------------------------- words and rows

@dataclass
class Tok:
    x0: float
    x1: float
    value: float
    dash: bool
    decimals: int
    col: int = -1


@dataclass
class Row:
    y: float
    raw: str                  # label text as printed
    label: str                # lower-case, normalised label
    toks: list[Tok]
    words: list[tuple]        # (x0, y0, x1, y1, text) in reading orientation


def _norm(text: str) -> str:
    return " ".join(text.replace("’", "'").replace("‘", "'").lower().split())


def _dominant_dir(page: pymupdf.Page) -> tuple[int, int]:
    """Text direction most characters run in, so pages printed sideways can be read like upright ones."""
    counts: dict[tuple[int, int], int] = {}
    for block in page.get_text("dict").get("blocks", []):
        for line in block.get("lines", []):
            d = (round(line["dir"][0]), round(line["dir"][1]))
            n = sum(len(s.get("text", "")) for s in line.get("spans", []))
            counts[d] = counts.get(d, 0) + n
    return max(counts, key=counts.get) if counts else (1, 0)


def _upright(box: tuple, direction: tuple[int, int]) -> tuple[float, float, float, float]:
    """Maps a word box so its text runs left to right and lines run top to bottom."""
    x0, y0, x1, y1 = box
    if direction == (0, -1):
        return -y1, x0, -y0, x1
    if direction == (0, 1):
        return y0, -x1, y1, -x0
    if direction == (-1, 0):
        return -x1, -y1, -x0, -y0
    return x0, y0, x1, y1


def page_words(page: pymupdf.Page) -> list[tuple]:
    """Words in reading orientation. get_text works in unrotated page space, so /Rotate needs no handling;
    text drawn sideways on the page does."""
    direction = _dominant_dir(page)
    out = []
    for w in page.get_text("words"):
        out.append((*_upright(w[:4], direction), w[4]))
    return out


def parse_amount(text: str) -> tuple[float, int] | None:
    """1,234 / (1,234) / -1,234 / 1,234.567 -> (value, decimals). Brackets must be paired."""
    m = AMOUNT_RE.match(text.strip())
    if not m:
        return None
    open_b, minus, digits, frac, close_b = m.groups()
    if bool(open_b) != bool(close_b):
        return None
    value = float(digits.replace(",", "") + ("." + frac if frac else ""))
    if open_b or minus:
        value = -value
    return value, len(frac or "")


def _merge_brackets(words: list[tuple]) -> list[tuple]:
    """Joins '(' '1,234' ')' or '(1,234' ')' printed as separate words into one token."""
    out: list[tuple] = []
    for w in words:
        if out:
            prev = out[-1]
            joinable = prev[4].startswith("(") and ")" not in prev[4] and w[0] - prev[2] < 4
            if joinable and (w[4] == ")" or w[4][:1].isdigit()):
                out[-1] = (prev[0], min(prev[1], w[1]), w[2], max(prev[3], w[3]), prev[4] + w[4])
                continue
        out.append(w)
    return out


def _is_date_part(words: list[tuple], i: int) -> bool:
    """'31' and '2025' in 'At 31 December 2025' belong to the label, not to a column."""
    text = words[i][4]
    if not (re.fullmatch(r"\d{1,2}", text) or YEAR_RE.match(text)):
        return False
    near = [words[j][4].lower().strip(",.") for j in (i - 1, i + 1) if 0 <= j < len(words)]
    return any(n in MONTHS for n in near)


def make_rows(words: list[tuple]) -> list[Row]:
    """Groups words into printed lines by their vertical centre, then splits each line into label and figures."""
    if not words:
        return []
    heights = sorted(w[3] - w[1] for w in words)
    gap = max(2.0, 0.3 * heights[len(heights) // 2])
    words = sorted(words, key=lambda w: ((w[1] + w[3]) / 2, w[0]))
    groups: list[list[tuple]] = []
    ys: list[float] = []
    for w in words:
        yc = (w[1] + w[3]) / 2
        if groups and abs(ys[-1] - yc) <= gap:
            groups[-1].append(w)
        else:
            groups.append([w])
            ys.append(yc)
    rows = []
    for y, group in zip(ys, groups):
        group = _merge_brackets(sorted(group, key=lambda w: w[0]))
        label_words, toks = [], []
        for i, w in enumerate(group):
            text = w[4]
            parsed = None if _is_date_part(group, i) else parse_amount(text)
            if text in DASHES:
                toks.append(Tok(w[0], w[2], 0.0, True, 0))
            elif parsed is not None:
                toks.append(Tok(w[0], w[2], parsed[0], False, parsed[1]))
            else:
                label_words.append(text)
        raw = " ".join(label_words)
        rows.append(Row(y, raw, _norm(raw), toks, group))
    return rows


def _continues(label: str, above: str) -> bool:
    """A wrapped label goes on in lower case, or a date follows 'Balance at' / 'As at' printed on the line above."""
    if label[:1].islower():
        return True
    return label[:1].isdigit() and re.search(r"\b(at|on)$", _norm(above)) is not None


def full_label(rows: list[Row], i: int) -> str:
    """A label that wraps puts its first line on a text-only row above; the figures sit on the line that
    continues it."""
    label = rows[i].raw
    j = i - 1
    while j >= 0 and not rows[j].toks and rows[j].raw and _continues(label, rows[j].raw):
        label = rows[j].raw + " " + label
        j -= 1
    return _norm(label)


def _title_index(rows: list[Row], pattern: re.Pattern) -> int | None:
    """Row of the statement title near the top of the page; a contents page lists every title, so it is skipped."""
    top = rows[:TITLE_ROWS]
    if any(re.search(r"\bcontents\b|table of", r.label) for r in top):
        return None
    for i, r in enumerate(top):
        if pattern.search(r.label):
            return i
    return None


def _is_preamble(label: str) -> bool:
    """Lines under the title that are not column headers; a centred 'For the year ended ...' would otherwise
    be read into the names of the columns it happens to sit over."""
    return any(k in label for k in ("expressed in", "unless otherwise stated", "all amounts in",
                                    "year ended", "period ended"))


# ---------------------------------------------------------------- columns

@dataclass
class Col:
    x0: float
    x1: float
    name: str = ""


def cluster_columns(toks: list[Tok]) -> list[Col]:
    """Figures of one column overlap horizontally whether right-aligned or centred; columns never overlap."""
    cols: list[Col] = []
    for t in sorted(toks, key=lambda t: t.x0):
        if cols and t.x0 <= cols[-1].x1 + 1:
            cols[-1].x1 = max(cols[-1].x1, t.x1)
        else:
            cols.append(Col(t.x0, t.x1))
    for t in toks:
        t.col = next(i for i, c in enumerate(cols) if c.x0 <= t.x0 <= c.x1)
    return cols


def _span_distance(x: float, col: Col) -> float:
    return 0.0 if col.x0 <= x <= col.x1 else min(abs(x - col.x0), abs(x - col.x1))


SEGMENT_GAP = 0.4   # x word height. Words of one header are a space apart (about 0.25); headers of
                    # neighbouring columns were at least 0.59 apart on every sample.
RIGHT_EDGE_SLACK = 8.0   # a bracket ')' hanging past right-aligned figures


def header_segments(words: list[tuple]) -> list[tuple]:
    """Splits one printed header line into the phrases of separate columns, at gaps wider than a space.
    Assigning whole phrases, not single words, stops a centred 'Partners' current account' being cut in two."""
    words = sorted((w for w in words if _norm(w[4]) not in CURRENCY_WORDS), key=lambda w: w[0])
    if not words:
        return []
    height = sorted(w[3] - w[1] for w in words)[len(words) // 2]
    segs = [list(words[0])]
    for w in words[1:]:
        if w[0] - segs[-1][2] > SEGMENT_GAP * height:
            segs.append(list(w))
        else:
            segs[-1][2] = w[2]
            segs[-1][4] += " " + w[4]
    return [tuple(s) for s in segs]


def header_column(seg: tuple, cols: list[Col]) -> int | None:
    """Column a header phrase belongs to. Headers end at a column's right edge or sit centred over it,
    so: the column whose right edge the phrase ends at, else the one whose figures span its centre,
    else the nearest one."""
    for k, c in enumerate(cols):
        if abs(seg[2] - c.x1) <= RIGHT_EDGE_SLACK:
            return k
    xc = (seg[0] + seg[2]) / 2
    for k, c in enumerate(cols):
        if c.x0 <= xc <= c.x1:
            return k
    if seg[2] < cols[0].x0 - 40:
        return None   # label area, e.g. 'Note'
    return min(range(len(cols)), key=lambda k: _span_distance(xc, cols[k]))


def name_columns(cols: list[Col], header_rows: list[Row]) -> None:
    """Gives each column the header phrases printed above it, read top to bottom, left to right."""
    parts: dict[int, list[tuple]] = {}
    for r in header_rows:
        for seg in header_segments(r.words):
            k = header_column(seg, cols)
            if k is not None:
                parts.setdefault(k, []).append((r.y, seg[0], seg[4]))
    for k, ws in parts.items():
        cols[k].name = " ".join(t for _, _, t in sorted(ws)).replace("’", "'")
        cols[k].name = " ".join(cols[k].name.split())


KNOWN_OTHER_RE = re.compile(r"fair value|revaluation|premium|capital reserve|application|pending|advance|"
                            r"contribution|general reserve|treasury|minority|non-controlling|translation|hedg")


def _roles_in(name: str) -> set[str]:
    n = _norm(name)
    roles = set()
    if "current account" in n or "current a/c" in n:
        roles.add("current_account")
    if n == "total" or n.startswith("total"):
        roles.add("total")
    if "statutory" in n or "legal reserve" in n:
        roles.add("statutory_reserve")
    if re.search(r"retained|accumulated|deficit|net loss|losses|unappropriated", n):
        roles.add("retained_earnings")
    if "capital" in n and not re.search(r"capital reserve|application|pending|premium|advance|contribution", n):
        roles.add("share_capital")
    return roles


def column_role(name: str) -> str:
    """Maps a printed SOCE column header to the equity line it must agree with on the balance sheet.
    A header that reads as two roles (e.g. words of a neighbouring column attached to it) is 'other', never a guess."""
    n = _norm(name)
    if "fair value" in n or "revaluation" in n:
        return "other"
    roles = _roles_in(n)
    return roles.pop() if len(roles) == 1 else "other"


def header_unclear(name: str) -> bool:
    """An 'other' column that is not a known other reserve: its header may be a misread equity column,
    so a balance sheet line missing from the SOCE cannot be called absent."""
    if column_role(name) != "other":
        return False
    return len(_roles_in(name)) >= 2 or not KNOWN_OTHER_RE.search(_norm(name))


# ---------------------------------------------------------------- statement of changes in equity

BALANCE_RE = re.compile(r"^(balance\s+)?(as\s+)?(at|on)\b|^(opening|closing)\s+balance\b")
PROFIT_WORDS_RE = re.compile(r"\b(profit|loss|losses|income)\b")
PROFIT_SCOPE_RE = re.compile(r"for the (year|period)|comprehensive|^net (profit|loss)")
NOT_PROFIT_RE = re.compile(r"transfer|current account|dividend|distribut|appropriat|reserve|capital|other comprehensive|absorb")


def _year_of(label: str) -> int | None:
    years = [int(y) for y in re.findall(r"\b((?:19|20)\d\d)\b", label)]
    return max(years) if years else None


def _row_values(row: Row, cols: list[Col], junk: set[int]) -> Movement:
    """Places each figure of a row in its column; a figure in an unnamed column or a doubled cell is left out."""
    values: dict[str, float] = {}
    doubled: set[str] = set()
    complete = True
    for t in row.toks:
        if t.col in junk:
            continue
        name = cols[t.col].name
        if not name:
            complete = False
        elif name in values or name in doubled:
            values.pop(name, None)
            doubled.add(name)
            complete = False
        else:
            values[name] = t.value
    return Movement(row.label, values, complete)


def _is_profit_label(label: str) -> bool:
    return bool(PROFIT_WORDS_RE.search(label) and PROFIT_SCOPE_RE.search(label) and not NOT_PROFIT_RE.search(label))


def _plain_profit_rows(moves: list[Movement]) -> list[Movement]:
    """Profit rows that are not total comprehensive income; one test for both reading and tying the columns."""
    return [m for m in moves if _is_profit_label(m.label) and "comprehensive" not in m.label]


def _pick_profit_row(moves: list[Movement]) -> Movement | None:
    """Profit for the year if shown, else total comprehensive income; None if ambiguous."""
    plain = _plain_profit_rows(moves)
    tci = [m for m in moves if _is_profit_label(m.label) and "comprehensive" in m.label]
    if len(plain) == 1:
        return plain[0]
    if not plain and len(tci) == 1:
        return tci[0]
    return None


def _transfer_to_sr(moves: list[Movement], sr_names: list[str]) -> float | None:
    rows = [m for m in moves if "transfer" in m.label and ("statutory" in m.label or "legal reserve" in m.label)]
    if len(rows) != 1:
        return None
    row = rows[0]
    if len(sr_names) == 1:
        return row.values.get(sr_names[0])
    if not sr_names and row.complete and row.values and all(v == 0.0 for v in row.values.values()):
        return 0.0
    return None


def _make_unique(cols: list[Col]) -> None:
    seen: dict[str, int] = {}
    for c in cols:
        if c.name:
            seen[c.name] = seen.get(c.name, 0) + 1
            if seen[c.name] > 1:
                c.name = f"{c.name} ({seen[c.name]})"


FOOTNOTE_RE = re.compile(r"integral part|accompanying notes|forms? part of|notes on pages|see note")


def _is_page_number(row: Row) -> bool:
    figs = [t for t in row.toks if not t.dash]
    return (row.label in ("", "page") and len(figs) == 1 and figs[0].decimals == 0
            and 0 < figs[0].value < 1000)


def _figures_after(rows: list[Row]) -> bool:
    """Figures below the closing row mean a later balance row was not recognised (e.g. its label wraps oddly);
    reading on would take the prior-year block as the current year. Page numbers and footnotes do not count."""
    return any(r.toks and not _is_page_number(r) and not FOOTNOTE_RE.search(r.label) for r in rows)


def _closing_not_latest(body: list[Row], closing: int) -> bool:
    """The closing row must carry the latest year printed down to it; otherwise the layout was not understood."""
    closing_year = _year_of(body[closing].label)
    if not closing_year:
        return False
    return any((_year_of(r.label) or 0) > closing_year for r in body[:closing + 1])


def _is_first_period(bal: list[int], data: list[Row], junk: set[int]) -> bool:
    """Only the period's own figures: no opening row, or an opening row of nothing (all zero or dashes, or
    dated at incorporation). A one-year SOCE that opens with real balances is not a first period."""
    if len(bal) == 1:
        return True
    if len(bal) != 2 or bal[0] != 0:
        return False
    row = data[bal[0]]
    if re.search(r"incorporat|commence|inception|establish|formation", row.label):
        return True
    return all(t.value == 0.0 for t in row.toks if t.col not in junk)


def parse_soce_rows(rows: list[Row], page_no: int) -> EquityStatement | None:
    """Reads the current-year block (the last balance row and the balance row before it) of an SOCE page."""
    t = _title_index(rows, SOCE_TITLE_RE)
    if t is None:
        return None
    body = rows[t + 1:]
    for i in range(len(body)):
        body[i].label = full_label(body, i)
    bal = [i for i, r in enumerate(body) if r.toks and BALANCE_RE.search(r.label)]
    first_fig = next((i for i, r in enumerate(body) if r.toks), None)
    if not bal or first_fig is None or first_fig > bal[0]:
        return None
    if _figures_after(body[bal[-1] + 1:]) or _closing_not_latest(body, bal[-1]):
        return None   # the last balance row read is not the current-year closing: layout not understood
    data = body[first_fig: bal[-1] + 1]
    cols = cluster_columns([tok for r in data for tok in r.toks])
    name_columns(cols, [r for r in body[:first_fig] if not _is_preamble(r.label)])
    named = [k for k, c in enumerate(cols) if c.name]
    if not named:
        return None
    junk = {k for k in range(len(cols)) if k < named[0] and not cols[k].name}  # numbers inside the label area
    _make_unique(cols)
    names = [c.name for c in cols if c.name]

    bal = [i - first_fig for i in bal]
    first_period = _is_first_period(bal, data, junk)
    closing = _row_values(data[bal[-1]], cols, junk)
    if len(bal) >= 2:
        opening_row = _row_values(data[bal[-2]], cols, junk)
        opening = opening_row.values
        moves = [_row_values(r, cols, junk) for r in data[bal[-2] + 1: bal[-1]] if r.toks]
        if not opening_row.complete:
            moves.append(Movement("(opening row had an unplaced figure)", {}, False))
    else:
        opening = {n: 0.0 for n in names}
        moves = [_row_values(r, cols, junk) for r in data[:bal[-1]] if r.toks]

    totals = [n for n in names if column_role(n) == "total"]
    profit_row = _pick_profit_row(moves)
    profit = profit_row.values.get(totals[-1]) if (profit_row and totals) else None
    sr_names = [n for n in names if column_role(n) == "statutory_reserve"]
    decimals = max((tok.decimals for r in data for tok in r.toks), default=0)
    return EquityStatement(
        columns=names, opening=opening, closing=closing.values, profit=profit,
        transfer_to_statutory_reserve=_transfer_to_sr(moves, sr_names), page=page_no,
        first_period=first_period, movements=moves,
        profit_label=profit_row.label if profit_row else "", decimals=decimals,
    )


def _text_pages(pdf_path: str):
    """Yields (1-based page number, rows) for pages that have a usable text layer."""
    doc = pymupdf.open(pdf_path)
    try:
        for i, page in enumerate(doc):
            if len(page.get_text("text").strip()) < MIN_TEXT_CHARS:
                continue
            yield i + 1, make_rows(page_words(page))
    finally:
        doc.close()


def read_equity_statement(pdf_path: str) -> EquityStatement | None:
    """The SOCE read from the text layer; None when it is not found or the page is scanned."""
    try:
        for page_no, rows in _text_pages(pdf_path):
            stmt = parse_soce_rows(rows, page_no)
            if stmt is not None:
                return stmt
    except (RuntimeError, ValueError, OSError):
        return None
    return None


def column_ties(stmt: EquityStatement) -> dict[str, bool | None]:
    """Per column: opening + movements == closing. None when a figure could not be placed."""
    tol = 0.5 * 10 ** -stmt.decimals
    if not all(m.complete for m in stmt.movements):
        return {c: None for c in stmt.columns}
    moves = stmt.movements
    if _plain_profit_rows(moves):   # 'total comprehensive income' is then a subtotal of rows already counted
        moves = [m for m in moves if "total comprehensive" not in m.label]
    out: dict[str, bool | None] = {}
    for c in stmt.columns:
        if c not in stmt.opening or c not in stmt.closing:
            out[c] = None
            continue
        total = stmt.opening[c] + sum(m.values.get(c, 0.0) for m in moves)
        out[c] = abs(total - stmt.closing[c]) <= tol
    return out


# ---------------------------------------------------------------- statement of cash flows

CLOSING_CASH_RE = re.compile(r"\bcash\b.*\b(at|as at)\b.*\b(end|close|closing|31|30|28|29)\b|^closing cash")
OPENING_CASH_RE = re.compile(r"beginning|start|opening|\b1 january\b|\b01 january\b")


def _year_header(rows: list[Row]) -> list[tuple[float, int]]:
    """(x centre, year) of the column headings; the row with the most years wins, the lowest on a tie."""
    best: list[tuple[float, int]] = []
    for r in rows:
        years = [((w[0] + w[2]) / 2, int(w[4])) for w in r.words if YEAR_RE.match(w[4])]
        if len(years) >= len(best) and years:
            best = years
    return best


def _note_like(col_toks: list[Tok]) -> bool:
    return all(not t.dash and t.decimals == 0 and t.value >= 0 and t.value < 100 for t in col_toks)


def _current_column(cols: list[Col], toks: list[Tok], header: list[Row]) -> int | None:
    """The current-year figures column: under the latest year heading, or the only figures column."""
    note_x = [(w[0] + w[2]) / 2 for r in header for w in r.words if _norm(w[4]) in ("note", "notes")]
    note_cols = {k for k in range(len(cols)) for x in note_x if _span_distance(x, cols[k]) <= 20}
    years = _year_header(header)
    if years:
        x, _ = max(years, key=lambda p: p[1])
        cands = [k for k in range(len(cols)) if k not in note_cols and _span_distance(x, cols[k]) <= 25]
        others = [px for px, y in years if y != max(p[1] for p in years)]
        if len(cands) != 1 or any(_span_distance(px, cols[cands[0]]) <= 25 for px in others):
            return None
        return cands[0]
    cands = [k for k in range(len(cols)) if k not in note_cols
             and not _note_like([t for t in toks if t.col == k])]
    return cands[0] if len(cands) == 1 else None


def _cell(row: Row, col: int) -> float | None:
    vals = [t.value for t in row.toks if t.col == col]
    return vals[0] if len(vals) == 1 else None


CF_PROFIT_ONLY_RE = re.compile(r"(net )?(profit|loss|income)( ?/ ?(profit|loss))?")


def _closing_cash_row(body: list[Row], op: int, latest_year: int | None) -> tuple[int | None, int | None]:
    """(row to read closing cash from, last row of the statement's figures). An opening row dated at the prior
    year end ('at 31 December 2024') also matches the closing pattern, so a row dated before the latest year
    is never the closing row, and two rows left over are not guessed between."""
    cands = [i for i in range(op, len(body)) if body[i].toks and CLOSING_CASH_RE.search(body[i].label)
             and not OPENING_CASH_RE.search(body[i].label)]
    if not cands:
        return None, None
    years = [_year_of(body[i].label) for i in cands]
    latest = max([y for y in years if y] + ([latest_year] if latest_year else []), default=None)
    kept = [i for i, y in zip(cands, years) if not (y and latest and y < latest)]
    return (kept[0] if len(kept) == 1 else None), cands[-1]


def _is_cf_profit_label(label: str) -> bool:
    """The top line of operating activities when it is the year's profit or loss, not profit before tax."""
    if "before" in label or not PROFIT_WORDS_RE.search(label):
        return False
    return "for the year" in label or "for the period" in label or bool(
        CF_PROFIT_ONLY_RE.fullmatch(re.sub(r"[()]", "", label).strip()))


def parse_cash_flow_rows(rows: list[Row], page_no: int) -> CashFlow | None:
    t = _title_index(rows, CF_TITLE_RE)
    if t is None:
        return None
    body = rows[t + 1:]
    for i in range(len(body)):
        body[i].label = full_label(body, i)
    op = next((i for i, r in enumerate(body) if "operating activities" in r.label), None)
    if op is None:
        return None
    years = _year_header(body[:op])
    end, last = _closing_cash_row(body, op, max((y for _, y in years), default=None))
    data = body[op: (last + 1 if last is not None else len(body))]
    toks = [tok for r in data for tok in r.toks]
    if not toks:
        return None
    cols = cluster_columns(toks)
    cur = _current_column(cols, toks, body[:op])
    if cur is None:
        return None
    # only the first figures row: a later 'Loss on disposal' must never stand in for the year's profit
    first = next(r for r in data if r.toks)
    profit = _cell(first, cur) if _is_cf_profit_label(first.label) else None
    closing = _cell(body[end], cur) if end is not None else None
    decimals = max((tok.decimals for tok in toks if tok.col == cur), default=0)
    return CashFlow(profit=profit, closing_cash=closing, page=page_no, decimals=decimals)


def read_cash_flow(pdf_path: str) -> CashFlow | None:
    """The cash flow statement read from the text layer; None when it is not found or the page is scanned."""
    try:
        for page_no, rows in _text_pages(pdf_path):
            cf = parse_cash_flow_rows(rows, page_no)
            if cf is not None:
                return cf
    except (RuntimeError, ValueError, OSError):
        return None
    return None


# ---------------------------------------------------------------- cross-check

def tolerance_for(decimals: int) -> float:
    """Whole-dinar statements: sem_map.TOLERANCE (any real difference is at least 1 BHD).
    Statements with fils: a fifth of it, since sem_map merges duplicate rows rounded to 2 decimals."""
    from sem_map import TOLERANCE   # imported here so sem_map can import this module without a cycle
    return TOLERANCE if decimals == 0 else TOLERANCE / 5


def _equity_sum(data: "SijilatSubmission", labels: tuple[str, ...] | None) -> tuple[float, bool]:
    """Sum of balance sheet equity items with these labels (all equity if None), and whether any exist."""
    items = [x for x in data.balance_sheet_items
             if x.section == "Equity" and (labels is None or x.sijilat_label in labels)]
    return round(sum(x.amount for x in items), 3), bool(items)


def _not_run(fid: str, what: str, source: str, extracted: float | None, severity: str = "block") -> Finding:
    return Finding(fid, severity, "not_run",
                   f"{what} could not be read from the PDF text; a person must check those figures against "
                   f"the signed statements.", source, figures={"pdf": None, "extracted": extracted})


def _compare(fid: str, what: str, pdf_val: float | None, extracted: float, tol: float, source: str,
             severity: str = "block") -> Finding:
    if pdf_val is None:
        return _not_run(fid, what, source, extracted, severity)
    ok = abs(pdf_val - extracted) <= tol
    msg = (f"{what}: PDF {pdf_val:,.3f} matches extracted {extracted:,.3f}." if ok else
           f"{what}: PDF shows {pdf_val:,.3f} but the extraction has {extracted:,.3f} "
           f"(difference {extracted - pdf_val:+,.3f}).")
    return Finding(fid, severity, "pass" if ok else "fail", msg, source,
                   figures={"pdf": pdf_val, "extracted": extracted})


def _soce_profit_finding(stmt: EquityStatement, cf: CashFlow | None, reported: float, tol: float,
                         source: str) -> Finding:
    """The SOCE row may be total comprehensive income; if only that differs and the cash flow agrees,
    the gap is other comprehensive income, not a misread."""
    f = _compare("soce.net_profit", "Net profit, statement of changes in equity", stmt.profit, reported, tol, source)
    cf_agrees = cf is not None and cf.profit is not None and abs(cf.profit - reported) <= tol
    if f.status == "fail" and "comprehensive" in stmt.profit_label and cf_agrees:
        f.status = "pass"
        f.message = (f"SOCE total comprehensive income {stmt.profit:,.3f} differs from net profit "
                     f"{reported:,.3f}, but the cash flow profit agrees; other comprehensive income may explain it.")
    return f


def _role_finding(role: str, stmt: EquityStatement, data: "SijilatSubmission", tol: float,
                  source: str) -> Finding | None:
    """SOCE closing for one equity column vs the balance sheet items mapped to it; None when absent on both sides."""
    fid = f"soce.equity.{role}"
    what = f"Closing {role.replace('_', ' ')}"
    cols = [c for c in stmt.columns if column_role(c) == role]
    bs_val, bs_present = _equity_sum(data, ROLE_LABELS[role])
    if not cols:
        if not bs_present:
            return None
        if any(header_unclear(c) for c in stmt.columns):
            return Finding(fid, "block", "not_run",
                           f"{what}: the extraction has {bs_val:,.3f}; the statement of changes in equity has a "
                           f"column whose header could not be read as an equity line, so it may be this one. "
                           f"A person must check it against the signed statements.", source,
                           figures={"pdf": None, "extracted": bs_val})
        return Finding(fid, "block", "fail",
                       f"{what}: the extraction has {bs_val:,.3f} but the statement of changes in equity has "
                       f"no such column.", source, figures={"pdf": None, "extracted": bs_val})
    if len(cols) > 1:
        return Finding(fid, "block", "not_run",
                       f"{what}: {len(cols)} SOCE columns read as this line, so the reading is not certain; "
                       f"a person must check it against the signed statements.", source,
                       figures={"pdf": None, "extracted": bs_val})
    if any(c not in stmt.closing for c in cols):
        return _not_run(fid, what, source, bs_val)
    return _compare(fid, what, round(sum(stmt.closing[c] for c in cols), 3), bs_val, tol, source)


def soce_findings(stmt: EquityStatement | None, cf: CashFlow | None, data: "SijilatSubmission") -> list[Finding]:
    if stmt is None:
        src = "PDF, statement of changes in equity (not found as text)"
        return [_not_run(fid, "The statement of changes in equity", src, None) for fid in SOCE_IDS]
    source = f"PDF page {stmt.page}, statement of changes in equity"
    tol = tolerance_for(stmt.decimals)
    out = [_soce_profit_finding(stmt, cf, data.reported_net_profit, tol, source)]
    for role in ROLE_LABELS:
        f = _role_finding(role, stmt, data, tol, source)
        if f is not None:
            out.append(f)
    totals = [c for c in stmt.columns if column_role(c) == "total"]
    total_pdf = stmt.closing.get(totals[-1]) if totals else None
    out.append(_compare("soce.total_equity", "Closing total equity", total_pdf, _equity_sum(data, None)[0], tol, source))
    if any(v is False for v in column_ties(stmt).values()):
        for f in out:
            if f.status == "fail":
                f.message += " Note: the SOCE columns do not add up as read here, so this reading may itself be wrong."
    return out


def cash_flow_findings(cf: CashFlow | None, data: "SijilatSubmission") -> list[Finding]:
    cash = round(sum(x.amount for x in data.balance_sheet_items
                     if x.section == "Current Assets" and x.sijilat_label in CASH_LABELS), 3)
    if cf is None:
        src = "PDF, statement of cash flows (not found as text)"
        return [_not_run("cashflow.net_profit", "The statement of cash flows", src, data.reported_net_profit),
                _not_run("cashflow.closing_cash", "The statement of cash flows", src, cash, "warn")]
    source = f"PDF page {cf.page}, statement of cash flows"
    tol = tolerance_for(cf.decimals)
    closing = _compare("cashflow.closing_cash", "Closing cash and cash equivalents", cf.closing_cash, cash, tol,
                       source, "warn")
    if closing.status == "fail":
        closing.message += " Bank overdrafts or deposits can explain a difference; check the cash note."
    return [_compare("cashflow.net_profit", "Net profit, statement of cash flows", cf.profit,
                     data.reported_net_profit, tol, source), closing]


def cross_check(data: "SijilatSubmission", pdf_path: str) -> list[Finding]:
    """Checks the extraction against the SOCE and cash flow read locally from the PDF text."""
    stmt = read_equity_statement(pdf_path)
    cf = read_cash_flow(pdf_path)
    return soce_findings(stmt, cf, data) + cash_flow_findings(cf, data)
