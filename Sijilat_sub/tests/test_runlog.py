"""
Tests for runlog.py and appdirs_local.py. Synthetic data only (made-up "Example Co W.L.L").

Run with:  python -B -m pytest -q tests/test_runlog.py   (if pytest is installed)
      or:  python -B tests/test_runlog.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import appdirs_local  # noqa: E402
import runlog  # noqa: E402

TOL = 0.05  # seconds; timings and summary figures are compared with a tolerance


class TempData:
    """Points SIJILAT_DATA_DIR at a fresh temp folder for one test, and restores it afterwards."""

    def __enter__(self) -> str:
        self._tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get(appdirs_local.ENV_OVERRIDE)
        os.environ[appdirs_local.ENV_OVERRIDE] = self._tmp.name
        return self._tmp.name

    def __exit__(self, *exc) -> None:
        cur = runlog.current()
        if cur is not None:  # do not leak a run into the next test or into atexit
            cur.finish("error", "test cleanup")
        if self._old is None:
            os.environ.pop(appdirs_local.ENV_OVERRIDE, None)
        else:
            os.environ[appdirs_local.ENV_OVERRIDE] = self._old
        self._tmp.cleanup()


def make_pdf(folder: str) -> str:
    """A tiny synthetic statement; pymupdf if available, else plain bytes (only its hash is used)."""
    path = os.path.join(folder, "example_co_fs.pdf")
    try:
        import pymupdf
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((72, 72), "Example Co W.L.L - Statement of financial position")
        page.insert_text((72, 96), "Total assets 1,234.500")
        doc.save(path)
        doc.close()
    except ImportError:
        with open(path, "wb") as f:
            f.write(b"%PDF-1.4 synthetic Example Co W.L.L")
    return path


def read_lines(data: str) -> list[str]:
    runs = os.path.join(data, "runs")
    out = []
    for name in sorted(os.listdir(runs)):
        if name.endswith(".jsonl"):
            with open(os.path.join(runs, name), encoding="utf-8") as f:
                out += [ln for ln in f.read().splitlines() if ln.strip()]
    return out


# ---------- appdirs_local ----------

def test_dirs_follow_override():
    with TempData() as data:
        assert os.path.samefile(appdirs_local.data_dir(), data)
        assert os.path.isdir(appdirs_local.cache_dir())
        assert os.path.isdir(appdirs_local.runs_dir())
        assert appdirs_local.cache_dir().startswith(appdirs_local.data_dir())


def test_default_dir_is_inside_program_folder():
    """Everything the app stores stays in a data folder next to the program, never elsewhere."""
    old = os.environ.pop(appdirs_local.ENV_OVERRIDE, None)
    old_program_dir = appdirs_local.program_dir
    with tempfile.TemporaryDirectory() as tmp:
        try:
            appdirs_local.program_dir = lambda: tmp
            assert appdirs_local.data_dir() == os.path.join(tmp, "data")
            for folder in (appdirs_local.cache_dir(), appdirs_local.runs_dir(),
                           appdirs_local.browser_profile_dir("Chrome"), appdirs_local.playwright_browsers_dir()):
                assert folder.startswith(os.path.join(tmp, "data")) and os.path.isdir(folder)
        finally:
            appdirs_local.program_dir = old_program_dir
            if old is not None:
                os.environ[appdirs_local.ENV_OVERRIDE] = old


def test_migrate_copies_only_allowed_and_never_deletes():
    with TempData() as data, tempfile.TemporaryDirectory() as old:
        files = {
            "abc123_v2.json": "{}",
            "def456_v2.json": "{\"a\": 1}",
            "old999_v1.json": "{}",          # old cache version: not copied
            "last_dir.txt": "C:/somewhere",
            "browser.txt": "edge",
            "notes.txt": "x",                # unrelated: not copied
            "abc_v2.json.tmp": "partial",    # temp file: not copied
        }
        for name, text in files.items():
            with open(os.path.join(old, name), "w", encoding="utf-8") as f:
                f.write(text)
        os.makedirs(os.path.join(old, "sub_v2.json"))  # a folder matching the pattern: skipped
        # Already present in the new folder: must be kept, not overwritten.
        with open(os.path.join(appdirs_local.cache_dir(), "browser.txt"), "w", encoding="utf-8") as f:
            f.write("firefox")

        n = appdirs_local.migrate_old_cache(old)
        assert n == 3, n
        new = sorted(os.listdir(appdirs_local.cache_dir()))
        assert new == ["abc123_v2.json", "browser.txt", "def456_v2.json", "last_dir.txt"], new
        with open(os.path.join(appdirs_local.cache_dir(), "browser.txt"), encoding="utf-8") as f:
            assert f.read() == "firefox"
        assert sorted(os.listdir(old)) == sorted(list(files) + ["sub_v2.json"])  # nothing deleted
        assert appdirs_local.migrate_old_cache(old) == 0  # second run copies nothing
        assert os.path.isdir(data)


def test_migrate_never_raises():
    with TempData():
        assert appdirs_local.migrate_old_cache("") == 0
        assert appdirs_local.migrate_old_cache(os.path.join(tempfile.gettempdir(), "no_such_dir_xyz")) == 0
        assert appdirs_local.migrate_old_cache(None) == 0  # type: ignore[arg-type]


# ---------- runlog ----------

def test_full_run_writes_one_json_line():
    with TempData() as data:
        pdf = make_pdf(data)
        run = runlog.Run.start("annual_report", pdf)
        assert runlog.current() is run
        with run.stage("extract"):
            time.sleep(0.05)
        with run.stage("browser_login_wait"):
            time.sleep(0.2)
        with run.stage("fill"):
            time.sleep(0.3)  # the dialog was open this long
            run.event("approval", title="Totals differ by 12.5", message="Assets 1,234.500 vs 1,234.000",
                      answer=True, seconds=0.3)
        run.event("extracted", company="Example Co W.L.L", cr="12345-1", year=2025, opinion="unqualified",
                  figures_sha256=runlog.canonical_sha256({"total_assets": 1234.5}))
        run.event("upload", file="example_co_fs.pdf", sha256=runlog.file_sha256(pdf))
        ev = run.evidence_dir()
        assert os.path.isdir(ev) and ev.startswith(os.path.join(data, "runs"))
        run.event("evidence", path=ev)
        path = run.finish("ready_for_review")

        assert runlog.current() is None
        assert path and os.path.basename(path).startswith("runs-") and path.endswith(".jsonl")
        lines = read_lines(data)
        assert len(lines) == 1
        rec = json.loads(lines[0])
        assert rec["outcome"] == "ready_for_review" and rec["kind"] == "annual_report"
        assert rec["app_version"] == runlog.APP_VERSION
        assert rec["pdf"]["name"] == "example_co_fs.pdf"
        assert rec["pdf"]["sha256"] == runlog.file_sha256(pdf)
        assert rec["pdf"]["size"] == os.path.getsize(pdf)
        assert [s["name"] for s in rec["stages"]] == ["extract", "browser_login_wait", "fill"]
        assert all(s["outcome"] == "ok" for s in rec["stages"])
        assert all("_t" not in s for s in rec["stages"])
        assert rec["stages"][1]["human"] is True and rec["stages"][0]["human"] is False
        # human = login wait (0.2) + approval outside a wait stage (0.3)
        assert abs(rec["human_seconds"] - 0.5) < TOL * 2, rec["human_seconds"]
        assert abs(rec["total_seconds"] - rec["human_seconds"] - rec["machine_seconds"]) < 0.002
        assert rec["started_at"][-6] in "+-"  # local time with UTC offset
        assert rec["run_id"] and rec["user"]
        # No figures in the log: numbers in messages are masked
        assert "1,234" not in lines[0] and "12.5" not in lines[0]
        appr = [e for e in rec["events"] if e["kind"] == "approval"][0]
        assert appr["message"] == "Assets # vs #" and appr["answer"] is True


def test_finding_figures_are_hashed_not_stored():
    from findings import Finding
    with TempData() as data:
        run = runlog.Run.start("annual_report", make_pdf(data))
        f = Finding(id="bs_balances", severity="block", status="fail",
                    message="Assets 9,876.125 do not equal liabilities plus equity 9,870.000",
                    source="statement page 3", figures={"assets": 9876.125, "liab_eq": 9870.0})
        run.event("finding", **f.as_dict())
        run.finish("not_approved")
        line = read_lines(data)[0]
        assert "9876" not in line and "9,876" not in line and "9870" not in line
        ev = json.loads(line)["events"][0]
        assert ev["figures_sha256"] == runlog.canonical_sha256(f.figures)
        assert "figures" not in ev and ev["id"] == "bs_balances"


def test_stage_exception_recorded_and_reraised():
    with TempData() as data:
        run = runlog.Run.start("postpone_letter", make_pdf(data))
        try:
            with run.stage("upload"):
                raise ValueError("upload failed")
        except ValueError:
            pass
        else:
            raise AssertionError("the error was swallowed")

        class Terminated(BaseException):
            pass

        try:
            with run.stage("fill"):
                raise Terminated()
        except Terminated:
            pass
        else:
            raise AssertionError("BaseException was swallowed")
        run.finish("error", "Upload failed at row 17")
        rec = json.loads(read_lines(data)[0])
        assert [s["outcome"] for s in rec["stages"]] == ["ValueError", "Terminated"]
        assert rec["error"] == "Upload failed at row #"


def test_finish_twice_and_bad_values():
    with TempData() as data:
        run = runlog.Run.start("annual_report", make_pdf(data))
        try:
            run.finish("done")
        except ValueError:
            pass
        else:
            raise AssertionError("unknown outcome accepted")
        assert run.finish("stopped_by_user") is not None
        assert run.finish("ready_for_review") is None
        assert len(read_lines(data)) == 1
        try:
            runlog.Run.start("invoice", "x.pdf")
        except ValueError:
            pass
        else:
            raise AssertionError("unknown kind accepted")


def test_new_run_abandons_previous():
    with TempData() as data:
        first = runlog.Run.start("annual_report", make_pdf(data))
        second = runlog.Run.start("postpone_letter", make_pdf(data))
        assert runlog.current() is second and first.finished
        second.finish("ready_for_review")
        outcomes = [json.loads(ln)["outcome"] for ln in read_lines(data)]
        assert outcomes == ["abandoned", "ready_for_review"]


ABANDON_SCRIPT = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
import runlog
run = runlog.Run.start("annual_report", sys.argv[2])
with run.stage("extract"):
    pass
cm = run.stage("browser_login_wait")
cm.__enter__()          # still waiting for the person when the program closes
time.sleep(0.1)
print("exiting")
"""


def test_abandoned_run_written_at_exit():
    with TempData() as data:
        pdf = make_pdf(data)
        env = dict(os.environ)
        env[appdirs_local.ENV_OVERRIDE] = data
        res = subprocess.run([sys.executable, "-B", "-c", ABANDON_SCRIPT, ROOT, pdf],
                             env=env, capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, res.stderr
        lines = read_lines(data)
        assert len(lines) == 1, lines
        rec = json.loads(lines[0])
        assert rec["outcome"] == "abandoned"
        assert [(s["name"], s["outcome"]) for s in rec["stages"]] == [
            ("extract", "ok"), ("browser_login_wait", "unfinished")]
        assert rec["human_seconds"] >= 0.1 - TOL


def _fake(kind: str, outcome: str, total: float, human: float, month: str = "2026-11") -> dict:
    return {"run_id": f"r{total}", "kind": kind, "outcome": outcome, "started_at": f"{month}-03T10:00:00+03:00",
            "total_seconds": total, "human_seconds": human, "machine_seconds": total - human}


def test_summary_numbers():
    with TempData() as data:
        runs = [
            _fake("annual_report", "ready_for_review", 100, 40),
            _fake("annual_report", "ready_for_review", 200, 50),
            _fake("annual_report", "ready_for_review", 300, 60),
            _fake("annual_report", "ready_for_review", 400, 70),
            _fake("annual_report", "error", 999, 1),
            _fake("postpone_letter", "ready_for_review", 50, 10),
            _fake("postpone_letter", "stopped_by_user", 20, 5),
        ]
        path = os.path.join(appdirs_local.runs_dir(), "runs-2026-11.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            for r in runs:
                f.write(json.dumps(r) + "\n")
            f.write("{not json\n")  # a damaged line is skipped
        other = os.path.join(appdirs_local.runs_dir(), "runs-2026-10.jsonl")
        with open(other, "w", encoding="utf-8") as f:
            f.write(json.dumps(_fake("annual_report", "ready_for_review", 1000, 500, "2026-10")) + "\n")

        # percentile: linear interpolation; for 100..400, p90 = 300 + 0.7*100 = 370
        assert abs(runlog.percentile([100, 200, 300, 400], 90) - 370) < TOL
        assert abs(runlog.percentile([50], 90) - 50) < TOL

        text = runlog.summary("2026-11")
        assert "Runs: 7" in text
        assert "annual_report (n=4)" in text and "postpone_letter (n=1)" in text
        ar = text.split("annual_report (n=4)")[1].split("postpone_letter")[0]
        total_line = [ln for ln in ar.splitlines() if "total" in ln][0]
        assert "median    250.0s" in total_line and "p90    370.0s" in total_line, total_line
        human_line = [ln for ln in ar.splitlines() if "human wait" in ln][0]
        assert "median     55.0s" in human_line and "p90     67.0s" in human_line, human_line
        machine_line = [ln for ln in ar.splitlines() if "machine" in ln][0]
        assert "median    195.0s" in machine_line and "p90    303.0s" in machine_line, machine_line
        assert "error" in text and "stopped_by_user" in text

        assert "Runs: 8" in runlog.summary()  # all months
        res = subprocess.run([sys.executable, "-B", os.path.join(ROOT, "runlog.py"), "summary", "2026-10"],
                             env=dict(os.environ), capture_output=True, text=True, timeout=60)
        assert res.returncode == 0 and "annual_report (n=1)" in res.stdout, res.stdout + res.stderr


def test_summary_empty():
    with TempData():
        assert "No runs recorded." in runlog.summary()


# ---------- review findings ----------

def test_summary_skips_line_with_invalid_utf8():
    """A write cut off inside a 2-byte character (an Arabic name) must spoil only its own line."""
    with TempData():
        path = os.path.join(appdirs_local.runs_dir(), "runs-2026-01.jsonl")
        with open(path, "wb") as f:
            f.write(json.dumps(_fake("annual_report", "ready_for_review", 100, 40, "2026-01")).encode() + b"\n")
            f.write(b'{"run_id": "cut", "company": "\xd8\n')  # first byte of a 2-byte character, then cut
            f.write(json.dumps(_fake("postpone_letter", "error", 10, 1, "2026-01")).encode() + b"\n")
        assert len(runlog.read_runs("2026-01")) == 2
        assert "Runs: 2" in runlog.summary("2026-01")
        assert "Runs: 2" in runlog.summary()


def test_append_after_torn_line_keeps_next_run():
    """A torn earlier write (no closing newline) must not swallow the next good run."""
    with TempData():
        first = runlog.Run.start("postpone_letter", "")
        path = first.finish("ready_for_review")
        with open(path, "ab") as f:
            f.write(b'{"run_id": "torn", "kind": "annual_re')  # cut short, no newline
        second = runlog.Run.start("postpone_letter", "")
        second.finish("ready_for_review")
        ids = [r["run_id"] for r in runlog.read_runs(first.started_at[:7])]
        assert ids == [first.run_id, second.run_id], ids


WRITER_SCRIPT = r"""
import sys
sys.path.insert(0, sys.argv[1])
import runlog
for i in range(int(sys.argv[2])):
    run = runlog.Run.start("annual_report", "")
    run.event("note", detail="x" * 3000)  # about 3 KB per run, like a real run with stages and events
    run.finish("ready_for_review")
"""


def test_concurrent_processes_lose_no_runs():
    """Two app instances (or GUI and command line) appending at once must not overwrite each other."""
    procs, per_proc = 4, 150
    with TempData() as data:
        env = dict(os.environ)
        env[appdirs_local.ENV_OVERRIDE] = data
        writers = [subprocess.Popen([sys.executable, "-B", "-c", WRITER_SCRIPT, ROOT, str(per_proc)], env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                   for _ in range(procs)]
        for w in writers:
            out, err = w.communicate(timeout=300)
            assert w.returncode == 0, err
            assert "Could not lock" not in out, out
        runs = runlog.read_runs()
        assert len(runs) == procs * per_proc, len(runs)
        assert len({r["run_id"] for r in runs}) == procs * per_proc


def test_approval_logged_after_wait_stage_is_not_counted_twice():
    """confirm.py may time the dialog in an approval_wait stage and log the approval after it closes."""
    with TempData() as data:
        run = runlog.Run.start("annual_report", make_pdf(data))
        with run.stage("extract"):
            time.sleep(0.2)
        with run.stage("approval_wait"):
            time.sleep(0.3)
        run.event("approval", title="Check totals", answer=True, seconds=0.3)
        with run.stage("dialog_wait"):  # and logged inside the wait stage: also counted once
            time.sleep(0.2)
            run.event("approval", title="Upload?", answer=True, seconds=0.2)
        run.finish("ready_for_review")
        rec = json.loads(read_lines(data)[0])
        assert abs(rec["human_seconds"] - 0.5) < TOL, rec
        assert abs(rec["machine_seconds"] - 0.2) < TOL, rec


def test_covered_seconds_union():
    spans = [(0.0, 1.0), (0.5, 2.0), (3.0, 4.0), (3.2, 3.5)]
    assert abs(runlog.covered_seconds(spans, 0.0, 10.0) - 3.0) < 1e-9
    assert abs(runlog.covered_seconds(spans, 1.5, 3.5) - 1.0) < 1e-9
    assert runlog.covered_seconds([], 0.0, 1.0) == 0.0


def _synthetic_submission():
    """A full SijilatSubmission for made-up Example Co W.L.L, with amounts easy to search for."""
    data = {
        "company_name": "Example Co W.L.L", "cr_number": "99999", "financial_year": "2025",
        "financial_year_end_date": "31/12/2025", "audit_report_date": "15/03/2026",
        "currency": "Bahrain Dinar", "auditor_opinion": "Unqualified",
        "balance_sheet_items": [
            {"section": "Non-Current Assets", "sijilat_label": "Property, Plant and Equipment", "amount": 731942.125},
            {"section": "Current Assets", "sijilat_label": "Cash and Bank Balances", "amount": 58613.5},
            {"section": "Equity", "sijilat_label": "Share Capital", "amount": 404871.25},
        ],
        "income_statement_items": [
            {"section": "Income Statement - Income", "sijilat_label": "Sales / Revenue", "amount": 862417.0},
            {"section": "Income Statement - Expenses", "sijilat_label": "Staff Costs", "amount": 317265.375},
        ],
        "reported_total_assets": 790555.625,
        "reported_total_equity_and_liabilities": 790555.625,
        "reported_net_profit": -46283.875,
    }
    try:
        import sem_map
        return sem_map.SijilatSubmission.model_validate(data)
    except ImportError:  # sem_map needs the Gemini client library; the shape is what matters here
        from pydantic import BaseModel

        class Submission(BaseModel):
            company_name: str
            cr_number: str
            financial_year: str
            financial_year_end_date: str
            audit_report_date: str
            currency: str
            auditor_opinion: str
            balance_sheet_items: list[dict]
            income_statement_items: list[dict]
            reported_total_assets: float
            reported_total_equity_and_liabilities: float
            reported_net_profit: float
        return Submission.model_validate(data)


AMOUNT_DIGITS = ("731942", "731,942", "58613", "58,613", "404871", "404,871", "862417", "862,417",
                 "317265", "317,265", "790555", "790,555", "46283", "46,283", "612345", "612,345", "987123", "987,123",
                 "534219", "534,219")


def test_no_figures_reach_the_log_under_any_key():
    from findings import Finding
    with TempData() as data:
        sub = _synthetic_submission()
        run = runlog.Run.start("annual_report", make_pdf(data))
        run.event("extracted", **sub.model_dump())
        run.event("extracted", company="Example Co W.L.L", cr="99999", year=2025, opinion="Unqualified",
                  figures_sha256=runlog.canonical_sha256(sub), submission=sub, total_assets=534219.75)
        run.event("note", submission=sub, dump=sub.model_dump(), amount=790555.625)
        run.event("approval", message=["Assets 612,345.500"], detail="Assets 987,123.125", reason="diff 534219.75",
                  answer=False, seconds=0.0)
        f = Finding(id="bs_balances", severity="block", status="fail", message="Assets 731,942.125 vs 790,555.625",
                    source="statement page 3", figures={"assets": 731942.125})
        run.event("finding", finding=f)
        run.finish("not_approved")
        line = read_lines(data)[0]
        leaked = [d for d in AMOUNT_DIGITS if d in line]
        assert not leaked, leaked

        events = json.loads(line)["events"]
        ext = events[0]  # the audit trail still has who and which year
        assert ext["company_name"] == "Example Co W.L.L" and ext["cr_number"] == "99999"
        assert ext["financial_year"] == "2025" and ext["auditor_opinion"] == "Unqualified"
        assert ext["balance_sheet_items_sha256"] and "balance_sheet_items" not in ext
        assert events[1]["figures_sha256"] == runlog.canonical_sha256(sub) and events[1]["year"] == 2025
        assert events[1]["submission_sha256"] == runlog.canonical_sha256(sub)
        appr = events[3]
        assert appr["detail"] == "Assets #" and appr["answer"] is False and "message_sha256" in appr
        fnd = events[4]["finding"]
        assert fnd["id"] == "bs_balances" and fnd["message"] == "Assets # vs #"
        assert fnd["figures_sha256"] == runlog.canonical_sha256(f.figures)


if __name__ == "__main__":
    failed = 0
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {type(e).__name__}: {e}")
    print(f"{len(tests) - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
