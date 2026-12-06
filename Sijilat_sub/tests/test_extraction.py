"""
Tests for reading an audit report (sem_map), the checklist wording (checks) and reading a postpone letter
(postpone_letter), on synthetic PDFs drawn with pymupdf (made-up company, made-up figures).

Gemini is never called: genai.Client is replaced by a fake that returns prepared answers. Everything the app
saves goes to a temp folder (SIJILAT_DATA_DIR).

Runs as a plain script (python -B tests/test_extraction.py), like the other tests here.
"""
import atexit
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile

import pymupdf

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

TMP = tempfile.mkdtemp(prefix="extraction_test_")
atexit.register(shutil.rmtree, TMP, True)
os.environ["SIJILAT_DATA_DIR"] = os.path.join(TMP, "data")
os.environ["GEMINI_API_KEY"] = "test-key-not-real"

from google import genai  # noqa: E402

import appdirs_local  # noqa: E402
import checks  # noqa: E402
import messages  # noqa: E402
import postpone_letter  # noqa: E402
import review  # noqa: E402
import sem_map  # noqa: E402
import test_reconcile as tr  # noqa: E402  (its PDF drawing helpers)

THIS_YEAR = datetime.date.today().year
YEAR = str(THIS_YEAR - 1)


# ---------------------------------------------------------------- fake Gemini

class FakeGemini:
    """Stands in for genai.Client: hands out the prepared answers in turn and counts the calls."""

    def __init__(self, answers: list):
        self.answers = list(answers)
        self.calls = 0
        fake = self

        class Models:
            def generate_content(self, model, contents, config):
                fake.calls += 1
                answer = fake.answers[min(fake.calls - 1, len(fake.answers) - 1)]
                if isinstance(answer, Exception):
                    raise answer
                return type("Response", (), {"text": answer})()

        class Client:
            def __init__(self, **kwargs):
                self.models = Models()

        self.client = Client

    def install(self) -> "FakeGemini":
        sem_map.genai.Client = self.client
        genai.Client = self.client
        return self


def no_gemini() -> FakeGemini:
    return FakeGemini([AssertionError("Gemini must not be called")]).install()


# ---------------------------------------------------------------- made-up readings and PDFs

def reading(equity: float = 1000, assets: float = 1000, printed_assets: float = 1000, printed_eq: float = 1000,
            revenue: float = 50, printed_profit: float = 50) -> str:
    """A Gemini answer as JSON text."""
    return json.dumps({
        "company_name": "Example Co W.L.L", "cr_number": "000000", "financial_year": YEAR,
        "financial_year_end_date": f"31/12/{YEAR}", "audit_report_date": f"01/03/{THIS_YEAR}",
        "currency": "Bahrain Dinar", "auditor_opinion": "Unqualified",
        "balance_sheet_items": [
            {"section": "Current Assets", "sijilat_label": "Cash And Cash Equivalents", "amount": assets},
            {"section": "Equity", "sijilat_label": "Share / Issued Capital", "amount": equity}],
        "income_statement_items": [
            {"section": "Income Statement - Income", "sijilat_label": "Sales / Revenue", "amount": revenue}],
        "reported_total_assets": printed_assets, "reported_total_equity_and_liabilities": printed_eq,
        "reported_net_profit": printed_profit})


GOOD = reading()
BAD = reading(equity=900)                                   # one equity line misread: one side off
WORSE = reading(equity=900, assets=1100, revenue=40)         # both sides and the profit off


def submission(text: str) -> sem_map.SijilatSubmission:
    return sem_map.SijilatSubmission.model_validate_json(text)


def report_pdf(name: str) -> str:
    """A report whose pages have text but no readable equity statement or cash flow."""
    doc = pymupdf.open()
    for i in range(3):
        doc.new_page().insert_text((72, 72), f"Example page {i}. " + "Sample wording " * 20)
    doc.new_page().insert_text((72, 72), "Statement of financial position  Total assets 1,000")
    path = os.path.join(TMP, name)
    doc.save(path)
    doc.close()
    return path


def saved_file(pdf: str) -> dict:
    with open(sem_map.get_cache_path(pdf), encoding="utf-8") as f:
        return json.load(f)


def letter_pdf(name: str, body: str | None) -> str:
    """A one-page letter; body None draws a page with no text layer, like a scanned copy."""
    doc = pymupdf.open()
    page = doc.new_page()
    if body is None:
        pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 60, 80), False)
        pix.clear_with(200)
        page.insert_image(page.rect, pixmap=pix)
    else:
        page.insert_textbox(pymupdf.Rect(72, 72, 540, 760), body, fontsize=10)
    path = os.path.join(TMP, name)
    doc.save(path)
    doc.close()
    return path


def letter_body(subject: str, text: str) -> str:
    return (f"Date: 10 January {THIS_YEAR}\n\nThe Ministry of Industry and Commerce\nKingdom of Bahrain\n\n"
            f"Subject: {subject}\n\nDear Sir,\n{text} We kindly request you to accept this letter and grant "
            "the company the time needed to complete the audit.\n\nYours faithfully,\nExample Auditors")


def letter_answer(cr: str, year: str = YEAR) -> str:
    return json.dumps({"company_name": "Example Trading W.L.L", "cr_number": cr, "cr_branch": "1",
                       "financial_year": year, "letter_type": "Postpone"})


def letter_cache(pdf: str) -> str:
    return sem_map.get_cache_path(pdf).replace(".json", "_letter.json")


# ---------------------------------------------------------------- saved readings (finding 6)

def test_unchecked_reading_is_read_again_and_a_worse_one_falls_back():
    pdf = report_pdf("unchecked.pdf")
    review.reset()
    first = FakeGemini([BAD]).install()
    sem_map.extract_sijilat_data(pdf)
    assert first.calls == 3
    assert saved_file(pdf)["checked"] is False

    review.reset()
    second = FakeGemini([WORSE]).install()
    data = sem_map.extract_sijilat_data(pdf)
    assert second.calls == 3, "an unchecked reading must be read again"
    assert [x.amount for x in data.balance_sheet_items if x.section == "Equity"] == [900.0], \
        "a worse new reading must not replace the saved one"

    review.reset()
    third = FakeGemini([GOOD]).install()
    data = sem_map.extract_sijilat_data(pdf)
    assert third.calls == 1
    assert [x.amount for x in data.balance_sheet_items if x.section == "Equity"] == [1000.0]
    assert saved_file(pdf)["checked"] is True


def test_checked_reading_is_reused_without_gemini():
    pdf = report_pdf("checked.pdf")
    FakeGemini([GOOD]).install()
    sem_map.extract_sijilat_data(pdf)
    review.reset()
    no_gemini()
    data = sem_map.extract_sijilat_data(pdf)
    assert data.reported_total_assets == 1000


def test_saved_reading_used_when_gemini_cannot_be_reached():
    pdf = report_pdf("unreachable.pdf")
    FakeGemini([BAD]).install()
    sem_map.extract_sijilat_data(pdf)
    FakeGemini([RuntimeError("service down")]).install()
    data = sem_map.extract_sijilat_data(pdf)
    assert [x.amount for x in data.balance_sheet_items if x.section == "Equity"] == [900.0]


def test_reading_saved_before_the_flag_is_checked_once():
    pdf = report_pdf("legacy.pdf")
    with open(sem_map.get_cache_path(pdf), "w", encoding="utf-8") as f:
        json.dump({"submission": json.loads(GOOD), "guesses": []}, f)
    no_gemini()
    sem_map.extract_sijilat_data(pdf)
    assert saved_file(pdf)["checked"] is True


# ---------------------------------------------------------------- incomplete answers (finding 7)

def test_truncated_or_empty_answer_is_retried():
    pdf = report_pdf("truncated.pdf")
    fake = FakeGemini([GOOD[:200], None, GOOD]).install()
    data = sem_map.extract_sijilat_data(pdf)
    assert fake.calls == 3
    assert data.reported_total_assets == 1000


def test_no_usable_answer_gives_a_plain_message():
    pdf = report_pdf("never_complete.pdf")
    FakeGemini([GOOD[:200]]).install()
    try:
        sem_map.extract_sijilat_data(pdf)
    except messages.UserMessage as e:
        title, text = messages.explain(e)
        assert title == "Cannot continue" and "incomplete answer" in text and "pydantic" not in text
    else:
        raise AssertionError("expected a UserMessage")
    assert not os.path.isfile(sem_map.get_cache_path(pdf))


# ---------------------------------------------------------------- figure checks (findings 9, 11, 17)

def test_profit_wording_does_not_contradict_itself():
    pdf = tr.build_pdf("profit_misread.pdf", tr.soce_rows(), tr.cf_rows())
    data = tr.submission(profit=30000)
    data.reported_net_profit = 80000          # the printed profit misread; the lines are right
    assert checks.trusted_profit(data, pdf) == 30000
    assert checks.trusted_profit(data, None) == 80000

    review.reset()
    for page, text in sem_map.figure_problems(data, pdf):
        review.add(page, text)
    checks.run(data, pdf, datetime.date(2026, 3, 5))
    income = [i.text for i in review.items() if i.page == review.INCOME]
    assert len(income) == 1, income
    assert "looks wrong" in income[0] and "need no change" in income[0], income[0]
    assert "Compare each" not in income[0]


def test_profit_lines_wrong_point_at_the_statements():
    pdf = tr.build_pdf("lines_wrong.pdf", tr.soce_rows(), tr.cf_rows())
    data = tr.submission(profit=30000)
    data.income_statement_items[0].amount += 5000   # a misread income line; printed profit read right
    review.reset()
    for page, text in sem_map.figure_problems(data, pdf):
        review.add(page, text)
    checks.run(data, pdf, datetime.date(2026, 3, 5))
    income = [i.text for i in review.items() if i.page == review.INCOME]
    assert len(income) == 1, income
    assert "35,000" in income[0] and "30,000" in income[0] and "Compare each" in income[0]


def test_one_balance_sheet_item_per_discrepancy():
    problems = sem_map.figure_problems(submission(BAD))
    bs = [t for p, t in problems if p == review.BALANCE_SHEET]
    assert len(bs) == 1, bs
    assert "equity and liability" in bs[0] and "difference of 100" in bs[0]

    bs = [t for p, t in sem_map.figure_problems(submission(WORSE)) if p == review.BALANCE_SHEET]
    assert len(bs) == 1 and "Neither side" in bs[0], bs


def test_empty_balance_sheet_still_checks_income():
    data = submission(reading(printed_profit=999))
    data.balance_sheet_items = []
    pages = [p for p, _ in sem_map.figure_problems(data)]
    assert pages == [review.BALANCE_SHEET, review.INCOME], pages


# ---------------------------------------------------------------- rule doubts (finding 10)

def test_negative_share_capital_reaches_the_checklist():
    data = submission(reading(equity=-1000, printed_eq=-1000, assets=-1000, printed_assets=-1000))
    review.reset()
    checks.run(data, report_pdf("negative_capital.pdf"), datetime.date(2026, 3, 5))
    texts = [i.text for i in review.items()]
    assert any("Share capital was read as (1,000)" in t for t in texts), texts
    assert any("statement of changes in equity as text" in t for t in texts), texts


def test_equity_statement_not_run_names_the_line_and_reason():
    from findings import Finding
    review.reset()
    checks.to_review([
        Finding("soce.equity.current_account", "block", "not_run",
                "Closing current account: 2 SOCE columns read as this line, so the reading is not certain.",
                "PDF page 9, statement of changes in equity", figures={"pdf": None, "extracted": 6500.0}),
        Finding("report.going_concern", "info", "not_run", "Going concern paragraph not checked: no PDF given.",
                "", False),
    ])
    texts = [i.text for i in review.items()]
    assert len(texts) == 1, texts
    assert texts[0].startswith("Partners' / shareholder's current account") and "more than one column" in texts[0]
    assert "page 9" in texts[0] and "scanned" not in texts[0]


# ---------------------------------------------------------------- postpone letters (findings 12, 13, 14)

def test_letter_reading_is_checked_before_and_after_saving():
    pdf = letter_pdf("scanned_letter.pdf", None)
    cache = letter_cache(pdf)
    with open(cache, "w", encoding="utf-8") as f:   # a bad saved reading: the audit firm's own CR
        f.write(postpone_letter.PostponeLetter.model_validate_json(letter_answer("183862")).model_dump_json())
    fake = FakeGemini([letter_answer("183862"), letter_answer("654321")]).install()
    review.reset()
    data = postpone_letter.extract_postpone_letter(pdf)
    assert data.cr_number == "654321" and fake.calls == 2, (data.cr_number, fake.calls)
    with open(cache, encoding="utf-8") as f:
        assert json.load(f)["cr_number"] == "654321"
    notes = [i.text for i in review.items()]
    assert len(notes) == 1 and "654321-1" in notes[0] and "AI" in notes[0], notes

    os.remove(cache)
    FakeGemini([letter_answer("183862")]).install()
    try:
        postpone_letter.extract_postpone_letter(pdf)
    except messages.UserMessage as e:
        assert "audit firm" in str(e)
    else:
        raise AssertionError("expected a UserMessage")
    assert not os.path.isfile(cache), "a reading that fails the checks must never be saved"


def test_notes_come_only_from_the_reading_used():
    body = letter_body("Postponement letter - Example Trading W.L.L",
                       "The audit of Example Trading W.L.L, CR 654321-1, for the year 2010 is in progress.")
    pdf = letter_pdf("old_year_letter.pdf", body)
    FakeGemini([letter_answer("777777")]).install()
    review.reset()
    data = postpone_letter.extract_postpone_letter(pdf)
    assert data.cr_full == "777777-1"
    notes = [i.text for i in review.items()]
    assert len(notes) == 1 and "777777-1" in notes[0] and "654321" not in notes[0], notes


def test_year_hint_is_used_when_the_letter_has_no_year():
    body = letter_body("Example Trading W.L.L (CR 654321-1) Postponement Letter",
                       "We confirm that the audit of the company is in progress.")
    pdf = letter_pdf("no_year_letter.pdf", body)
    no_gemini()
    review.reset()
    data = postpone_letter.extract_postpone_letter(pdf, year_hint=YEAR)
    assert data.financial_year == YEAR and data.cr_full == "654321-1"
    notes = [i.text for i in review.items()]
    assert len(notes) == 1 and "Filing Year" in notes[0], notes

    review.reset()
    try:
        postpone_letter.extract_postpone_letter(pdf)
    except messages.UserMessage as e:
        assert "Filing Year" in str(e)
    else:
        raise AssertionError("expected a UserMessage asking for the year")
    assert not review.items()


def test_as_at_and_statements_for_phrases_give_the_year():
    body = letter_body("Example Trading W.L.L (CR 654321-1) Postponement Letter",
                       f"The audit of the financial statements as at 31 December {YEAR} is in progress.")
    no_gemini()
    data = postpone_letter.extract_postpone_letter(letter_pdf("as_at_letter.pdf", body))
    assert data.financial_year == YEAR and data.financial_year_end == "31/12"

    body = letter_body("Example Trading W.L.L (CR 654321-1) Postponement Letter",
                       f"The audit of the financial statements for {YEAR} is in progress.")
    data = postpone_letter.extract_postpone_letter(letter_pdf("statements_for_letter.pdf", body))
    assert data.financial_year == YEAR


# ---------------------------------------------------------------- .env and import (findings 15, 18, 19)

def test_env_is_read_only_from_the_program_folder():
    assert not hasattr(sem_map, "find_dotenv")
    parent = os.path.join(TMP, "env_parent")
    program = os.path.join(parent, "program")
    os.makedirs(program)
    with open(os.path.join(parent, ".env"), "w", encoding="utf-8") as f:
        f.write("GEMINI_API_KEY=from-the-parent-folder\n")
    saved_key = os.environ.pop("GEMINI_API_KEY", None)
    real_program_dir = appdirs_local.program_dir
    appdirs_local.program_dir = lambda: program
    try:
        try:
            sem_map.gemini_key()
        except messages.UserMessage as e:
            assert os.path.join(program, ".env") in str(e)
            assert messages.explain(e)[0] == "Cannot continue"
        else:
            raise AssertionError("a .env in a parent folder must not be read")
        with open(os.path.join(program, ".env"), "w", encoding="utf-8") as f:
            f.write("GEMINI_API_KEY=from-the-program-folder\n")
        assert sem_map.gemini_key() == "from-the-program-folder"
    finally:
        appdirs_local.program_dir = real_program_dir
        os.environ.pop("GEMINI_API_KEY", None)
        if saved_key is not None:
            os.environ["GEMINI_API_KEY"] = saved_key


def test_importing_creates_no_files():
    empty = os.path.join(TMP, "empty_data")
    os.makedirs(empty)
    env = dict(os.environ, SIJILAT_DATA_DIR=empty)
    result = subprocess.run([sys.executable, "-B", "-c", "import sem_map, checks, postpone_letter, review"],
                            cwd=ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-500:]
    assert os.listdir(empty) == [], os.listdir(empty)


if __name__ == "__main__":
    failed = 0
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as e:   # report every failure, not only the first
            failed += 1
            print(f"FAIL {name}: {type(e).__name__}: {e}")
    print(f"{len(tests) - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
