"""
Postpone / Extension letter parser for Sijilat.

The letters are short, typed and follow a fixed layout, so everything Sijilat needs
(CR number, financial year) is read straight from the PDF text layer with regular
expressions -- no Gemini call and no tokens.

Gemini is only used as a fallback when the letter has no usable text layer (a scanned
copy) or the subject line cannot be understood, and only if GEMINI_API_KEY is set.
A typed letter whose only problem is the year is never sent to Gemini: the year chosen under
'Filing Year' is used, or the person is asked to choose it.
"""
import os
import re
import sys
from datetime import date
from typing import Literal

import pymupdf
from pydantic import BaseModel, Field, ValidationError

import messages
import review

NO_YEAR_MESSAGE = ("The app could not find the financial year in this letter. Choose the year under 'Filing Year' "
                   "and press 'Start filing' again.")


class NoYearError(ValueError):
    """A typed letter was read, but no financial year was found in it."""

# The audit firm's own CR appears on the letterhead and in the board resolution; never treat it as the client's.
AUDITOR_CR_NUMBERS = {"183862"}

MIN_TEXT_CHARS = 150          # below this a page is treated as a scanned image
MAX_LETTER_PAGES = 4          # letter + board resolution; audit reports are far longer

MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}
_MONTH_RE = "|".join(sorted(MONTHS, key=len, reverse=True))

# "31 December 2025", "31st Dec, 2025"
DATE_WORDS_RE = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_RE})\.?,?\s+(20\d{{2}})\b", re.IGNORECASE
)
# "December 31, 2025"
DATE_US_RE = re.compile(
    rf"\b({_MONTH_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(20\d{{2}})\b", re.IGNORECASE
)
# "31/12/2025", "31-12-2025", "31.12.2025"
DATE_NUM_RE = re.compile(r"\b(\d{1,2})[/.\-](\d{1,2})[/.\-](20\d{2})\b")

CR_RE = re.compile(
    r"\bC\.?\s*R\.?\s*(?:No\.?|Number|#)?\s*[:.]?\s*(\d{3,7})(?:\s*[-/]\s*(\d{1,2}))?", re.IGNORECASE
)
LETTER_KIND_RE = re.compile(r"\b(postpone(?:ment)?|extension)\b", re.IGNORECASE)
LETTER_SNIFF_RE = re.compile(r"\b(postpone(?:ment)?|extension)\s+(letter|request)\b", re.IGNORECASE)


class PostponeLetter(BaseModel):
    company_name: str = Field(description="Legal name of the main company named first in the subject line.")
    cr_number: str = Field(description="Main commercial registration number WITHOUT the branch suffix, e.g. '654321'.")
    cr_branch: str = Field(default="1", description="Branch suffix of the main CR, e.g. '1' for 654321-1.")
    financial_year: str = Field(description="4-digit financial year the audit relates to, e.g. '2025'.")
    financial_year_end: str = Field(default="", description="Financial year end as DD/MM, e.g. '31/12'. Empty if not stated.")
    letter_date: str = Field(default="", description="Date of the letter in DD/MM/YYYY. Empty if not stated.")
    expected_completion_date: str = Field(
        default="", description="Date the audit report is expected to be issued, in DD/MM/YYYY. Empty if not stated."
    )
    letter_type: Literal["Postpone", "Extension"] = Field(default="Postpone")
    source: str = Field(default="text", description="'text' = parsed locally, 'gemini' = scanned-letter fallback.")

    @property
    def cr_full(self) -> str:
        return f"{self.cr_number}-{self.cr_branch}"


def _clean(text: str) -> str:
    """Normalises the dashes, quotes and odd spaces Word/PDF24 produce so the patterns stay simple."""
    text = text.replace(" ", " ").replace("‑", "-")
    text = re.sub(r"[‒–—―]", " - ", text)
    text = text.replace("‘", "'").replace("’", "'").replace("“", '"').replace("”", '"')
    return text


def _flat(text: str) -> str:
    return " ".join(_clean(text).split())


def _find_dates(text: str) -> list[tuple[int, date]]:
    """Returns every date in the text as (position, date), in reading order."""
    found: list[tuple[int, date]] = []
    for m in DATE_WORDS_RE.finditer(text):
        found.append((m.start(), (int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1)))))
    for m in DATE_US_RE.finditer(text):
        found.append((m.start(), (int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2)))))
    for m in DATE_NUM_RE.finditer(text):
        found.append((m.start(), (int(m.group(3)), int(m.group(2)), int(m.group(1)))))

    out: list[tuple[int, date]] = []
    for pos, (y, mth, d) in sorted(found):
        try:
            out.append((pos, date(y, mth, d)))
        except ValueError:
            continue
    return out


def _fmt(d: date | None) -> str:
    return d.strftime("%d/%m/%Y") if d else ""


def read_letter_pages(pdf_path: str) -> list[str]:
    if not os.path.isfile(pdf_path):
        raise FileNotFoundError(f"Letter PDF not found: {pdf_path}")
    doc = pymupdf.open(pdf_path)
    try:
        return [page.get_text("text") for page in doc]
    finally:
        doc.close()


def looks_like_postpone_letter(pdf_path: str) -> bool:
    """Cheap local check used by the GUI to pre-select the document type. Never raises."""
    try:
        doc = pymupdf.open(pdf_path)
        try:
            if len(doc) > MAX_LETTER_PAGES:
                return False
            first = _flat(doc[0].get_text("text"))
        finally:
            doc.close()
    except Exception:
        return False

    if LETTER_SNIFF_RE.search(first):
        return True
    # A short scanned PDF cannot be an audit report, so fall back on the file name.
    return len(first) < MIN_TEXT_CHARS and bool(LETTER_KIND_RE.search(os.path.basename(pdf_path)))


def _subject_of(letter_text: str) -> str:
    """Returns the subject paragraph ('Subject: ... year 2025') as one line, or '' if there is none."""
    cleaned = _clean(letter_text)
    m = re.search(r"\b(?:Subject|Sub|Re|Ref)\s*[:\-]\s*", cleaned, re.IGNORECASE)
    if not m:
        return ""
    tail = cleaned[m.end():]
    # The subject ends at the salutation, a blank line, or the first sentence of the body.
    end = re.search(
        r"\n\s*\n|\n\s*(?:Dear\b|Based on\b|We refer\b|We confirm\b|We have\b|With reference\b|Reference is\b)",
        tail,
        re.IGNORECASE,
    )
    subject = tail[: end.start()] if end else tail[:600]
    return " ".join(subject.split())


# "year ended 31 December 2025" first; "as at 31 December 2025" only when there is no such phrase
YEAR_END_RES = (
    re.compile(r"\b(?:year|period)\s+(?:ended|ending|end(?:ed)?\s+on)\s+(?:on\s+)?(.{0,30})", re.IGNORECASE),
    re.compile(r"\bas\s+(?:at|of)\s+(.{0,30})", re.IGNORECASE),
)
# "for the year 2025", "FY 2025", "financial statements for 2025"
YEAR_RE = re.compile(
    r"\b(?:(?:financial\s+|fiscal\s+)?(?:year|FY)|financial\s+statements\s+for(?:\s+the)?)\s*[:\-]?\s*(20\d{2})\b",
    re.IGNORECASE,
)


def _year_end(subject: str, flat: str, pattern: re.Pattern) -> date | None:
    """The year-end date found by one phrase pattern, from the subject before the body."""
    for scope in (subject, flat):
        for m in pattern.finditer(scope):
            hits = _find_dates(m.group(1))
            if hits and hits[0][0] <= 3:
                return hits[0][1]
    return None


def parse_letter_text(page_texts: list[str], year_hint: str | None = None,
                      notes: list[str] | None = None) -> PostponeLetter:
    """
    Pure-Python extraction from the letter's text layer.
    Raises ValueError (with the reason) if the CR number cannot be determined, and NoYearError if the
    financial year cannot be found and no year_hint (the 'Filing Year' choice) was given.
    Things for the reviewer go into `notes`, not on the checklist: the caller adds them only if this
    reading is the one used.
    """
    notes = [] if notes is None else notes
    letter_text = next((t for t in page_texts if len(t.strip()) >= MIN_TEXT_CHARS), "")
    if not letter_text:
        raise ValueError("The PDF has no text layer (scanned letter).")

    flat = _flat(letter_text)
    subject = _subject_of(letter_text)

    # --- CR number: the FIRST CR in the subject line is the main registration -------------------
    def client_crs(text: str) -> list[tuple[str, str, int]]:
        return [
            (m.group(1), m.group(2) or "1", m.start())
            for m in CR_RE.finditer(text)
            if m.group(1) not in AUDITOR_CR_NUMBERS
        ]

    subject_crs = client_crs(subject)
    body_crs = client_crs(flat)
    if subject_crs:
        cr_number, cr_branch, cr_pos = subject_crs[0]
    elif body_crs:
        cr_number, cr_branch, cr_pos = body_crs[0]
        notes.append(f"The letter's subject line has no CR number, so the first CR in the letter "
                     f"({cr_number}-{cr_branch}) was used. Check it is the right company.")
    else:
        raise ValueError("No client CR number found in the letter (expected e.g. '(CR 654321-1)' in the subject).")

    other_bases = {c[0] for c in (subject_crs or body_crs)} - {cr_number}
    if other_bases:
        notes.append(f"The letter mentions other CR numbers too ({', '.join(sorted(other_bases))}); "
                     f"the first one, {cr_number}, was used. Check it is the right company.")

    # --- Company name: subject text in front of the first '(CR ...' ------------------------------
    company_name = ""
    if subject_crs:
        company_name = subject[:cr_pos].rstrip(" (,-").strip()

    # --- Financial year + year end --------------------------------------------------------------
    # Strongest evidence first: 'year 2025' in the subject, then 'year ended <date>', then 'year 2025' in the
    # body, and only then an 'as at <date>' (which can be any date, so it is listed for review).
    year_end = _year_end(subject, flat, YEAR_END_RES[0])
    weak_end = None if year_end else _year_end(subject, flat, YEAR_END_RES[1])

    financial_year = ""
    m = YEAR_RE.search(subject)
    body_year = YEAR_RE.search(flat)
    if m:
        financial_year = m.group(1)
    elif year_end:
        financial_year = str(year_end.year)
    elif body_year:
        financial_year = body_year.group(1)
    elif weak_end:
        year_end = weak_end
        financial_year = str(weak_end.year)
        notes.append(f"The financial year {financial_year} was taken from the date 'as at {_fmt(weak_end)}' in the "
                     "letter. Check it is the year being audited.")
    if not financial_year:
        if not year_hint:
            raise NoYearError("Could not find the financial year (expected e.g. 'for the year 2025' or "
                              "'year ended 31 December 2025').")
        financial_year = str(year_hint).strip()
        notes.append(f"The letter does not state the financial year in a form the app recognises, so "
                     f"{financial_year} was used from 'Filing Year'. Check it against the letter.")

    if year_end and str(year_end.year) != financial_year:
        notes.append(f"The letter gives the year as {financial_year}, but also a year end of "
                     f"{_fmt(year_end)}. {financial_year} was used; check the year.")

    # --- Dates (informational, shown in the log for the reviewer) --------------------------------
    all_dates = _find_dates(flat)
    subj_pos = flat.lower().find("subject")
    head_dates = [d for pos, d in all_dates if subj_pos < 0 or pos < subj_pos]
    letter_date = head_dates[0] if head_dates else None

    expected: date | None = None
    m = re.search(
        r"\b(?:report|audit|work|statements)\b[^.]{0,80}?\b(?:by|before|on or before|no later than|not later than)\s+(.{0,30})",
        flat,
        re.IGNORECASE,
    )
    if m:
        hits = _find_dates(m.group(1))
        if hits and hits[0][0] <= 3:
            expected = hits[0][1]

    kind = LETTER_KIND_RE.search(subject) or LETTER_KIND_RE.search(flat)
    letter_type = "Extension" if kind and kind.group(1).lower().startswith("ext") else "Postpone"

    return PostponeLetter(
        company_name=company_name or f"CR {cr_number}",
        cr_number=cr_number,
        cr_branch=cr_branch,
        financial_year=financial_year,
        financial_year_end=year_end.strftime("%d/%m") if year_end else "",
        letter_date=_fmt(letter_date),
        expected_completion_date=_fmt(expected),
        letter_type=letter_type,
        source="text",
    )


def _load_cached_letter(cache_file: str) -> PostponeLetter | None:
    """A saved AI reading of this letter, checked again; a bad or unreadable one is deleted so it is read afresh."""
    if not os.path.isfile(cache_file):
        return None
    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            data = PostponeLetter.model_validate_json(f.read())
        validate_letter(data)
    except (OSError, ValueError) as e:
        print(f"[CACHE] Ignoring the saved reading of this letter; reading it again. ({e})")
        try:
            os.remove(cache_file)
        except OSError:
            pass
        return None
    print(f"[CACHE HIT] Loaded scanned-letter extraction for {data.company_name} (CR: {data.cr_number})")
    return data


def _plain_reason(local_err: Exception) -> str:
    if isinstance(local_err, ValueError) and "no text layer" in str(local_err):
        return "it looks like a scanned copy with no readable text"
    return str(local_err).rstrip(".")


def _extract_with_gemini(pdf_path: str, local_err: Exception | None = None) -> PostponeLetter:
    """
    Fallback when the letter cannot be read from its text: sends page 1 as one low-res image with a tiny schema.
    Every answer is checked (validate_letter) before it is used or saved, so a wrong reading is never kept
    and the second model still gets its turn. Raises messages.UserMessage in plain words if nothing usable came back.
    """
    import sem_map  # imported here so the normal (no-Gemini) path stays light

    why = _plain_reason(local_err) if local_err else "it could not be read from its text"
    cache_file = None
    try:
        cache_file = sem_map.get_cache_path(pdf_path).replace(".json", "_letter.json")
    except OSError as e:
        print(f"[CACHE] The data folder cannot be used; the letter reading will not be saved. ({e})")
    data = _load_cached_letter(cache_file) if cache_file else None
    if data is not None:
        return data

    try:
        api_key = sem_map.gemini_key()
    except messages.UserMessage as e:
        raise messages.UserMessage(
            f"The app could not read this letter by itself ({why}), and it needs its AI reading key for that.\n\n"
            f"{e}\n\nOr use the typed PDF of the letter instead.") from None

    from google import genai
    from google.genai import types

    doc = pymupdf.open(pdf_path)
    pix = doc[0].get_pixmap(dpi=150, colorspace=pymupdf.csGRAY)
    doc.close()

    prompt = (
        "This is page 1 of an auditor's Postpone/Extension letter addressed to the Bahrain Ministry of "
        "Industry and Commerce. Extract the fields from the 'Subject:' line and body.\n"
        "- cr_number: the FIRST client CR in the subject line, WITHOUT its branch suffix ('654321-1' -> '654321'). "
        "Never use the audit firm's own CR printed on the letterhead.\n"
        "- cr_branch: the suffix of that CR ('1').\n"
        "- financial_year: the 4-digit year being audited (e.g. '2025'), NOT the year the letter was written.\n"
        "- financial_year_end: DD/MM. letter_date and expected_completion_date: DD/MM/YYYY.\n"
        "- letter_type: 'Extension' if the subject says Extension Letter, otherwise 'Postpone'."
    )
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(api_version="v1beta"))
    config = types.GenerateContentConfig(
        response_mime_type="application/json", response_schema=PostponeLetter, temperature=0.0
    )
    contents = [prompt, types.Part.from_bytes(data=pix.tobytes("png"), mime_type="image/png")]

    check_err: ValueError | None = None
    for model_name in sem_map.CANDIDATE_MODELS:
        try:
            print(f"[GEMINI] Letter -> querying {model_name} (1 page)...")
            response = client.models.generate_content(model=model_name, contents=contents, config=config)
            data = PostponeLetter.model_validate_json(getattr(response, "text", None) or "")
            data.cr_number = data.cr_number.split("-")[0].strip()
            data.source = "gemini"
        except ValidationError as e:  # the answer was cut off, empty or blocked
            print(f"[WARN] {model_name} gave an incomplete answer: {e}")
            continue
        except Exception as e:  # the service failed; try the next model, then report
            print(f"[WARN] {model_name} failed: {e}")
            continue
        try:
            validate_letter(data)
        except ValueError as e:  # a reading that fails the checks is never used or saved
            check_err = e
            print(f"[WARN] {model_name} gave a reading that fails the checks: {e}")
            continue
        if cache_file:
            try:
                sem_map.save_cache(cache_file, data)  # temp file + rename: never a half-written file
            except OSError as e:
                print(f"[CACHE] Could not save the letter reading: {e}")
        return data

    if check_err is not None:
        raise messages.UserMessage(
            f"The app could not read this letter by itself ({why}), and the AI's reading of it does not look "
            f"right: {check_err}\n\nCheck that this is the right letter, or use the typed PDF of the letter.")
    raise messages.UserMessage(
        f"The app could not read this letter by itself ({why}), and the service that reads letters from an image "
        "did not answer.\n\nWait a minute, then press 'Start filing' again, or use the typed PDF "
        "of the letter.")


def validate_letter(data: PostponeLetter) -> None:
    if not re.fullmatch(r"\d{3,7}", data.cr_number):
        raise ValueError(f"Extracted CR number looks wrong: '{data.cr_number}'.")
    if data.cr_number in AUDITOR_CR_NUMBERS:
        raise ValueError(f"Extracted CR {data.cr_number} is the audit firm's own CR, not the client's.")
    if not re.fullmatch(r"20\d{2}", data.financial_year):
        raise ValueError(f"Extracted financial year looks wrong: '{data.financial_year}'.")
    this_year = date.today().year
    if not (this_year - 6 <= int(data.financial_year) <= this_year):
        raise ValueError(f"Extracted financial year {data.financial_year} is outside the expected range.")


def extract_postpone_letter(pdf_path: str, allow_gemini: bool = True, year_hint: str | None = None) -> PostponeLetter:
    """
    Local text parse first; Gemini only if that fails and allow_gemini is True.
    year_hint is the year chosen under 'Filing Year' (None for 'Auto'); it is used only when the letter states no
    year the app recognises. A typed letter whose only problem is the year is never sent to Gemini.
    Checklist notes are added only for the reading that is finally used.
    """
    pages = read_letter_pages(pdf_path)
    if len(pages) > MAX_LETTER_PAGES:
        raise messages.UserMessage(
            f"This PDF has {len(pages)} pages, which looks like an audit report rather than a postpone/extension "
            "letter. Switch the document type to 'Annual Report'."
        )

    notes: list[str] = []
    try:
        data = parse_letter_text(pages, year_hint, notes)
        validate_letter(data)
        print("[LETTER] Parsed locally from the PDF text (no Gemini call).")
    except NoYearError as e:
        print(f"[LETTER] {e}")
        raise messages.UserMessage(NO_YEAR_MESSAGE) from None
    except ValueError as local_err:
        if not allow_gemini:
            raise
        print(f"[LETTER] Local parse not possible: {local_err}")
        data = _extract_with_gemini(pdf_path, local_err)
        notes = [f"The app could not read this letter on its own ({local_err}), so the AI read it from an image "
                 f"of the first page. "
                 f"Check the CR number ({data.cr_full}) and the financial year ({data.financial_year}) against "
                 "the letter."]

    for note in notes:
        review.add(review.LETTER, note)
    print(
        f"[EXTRACTED] {data.letter_type} letter | {data.company_name} | CR: {data.cr_full} | "
        f"Year: {data.financial_year} | Year end: {data.financial_year_end or '?'} | "
        f"Letter dated: {data.letter_date or '?'} | Report expected by: {data.expected_completion_date or '?'}"
    )
    return data


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python postpone_letter.py <letter.pdf> [more.pdf ...]")
        sys.exit(1)
    for path in sys.argv[1:]:
        print(f"=== {os.path.basename(path)} ===")
        print(extract_postpone_letter(path, allow_gemini=False).model_dump_json(indent=2))
