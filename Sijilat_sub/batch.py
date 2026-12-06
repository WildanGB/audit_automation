"""
Batch filing: many reports in one go, each left as a draft on Sijilat for a person to check and submit.

Sijilat keeps every unfinished application as a draft on its Annual Report page, so the app fills every
report in turn and the person submits them later. This module keeps the queue and its state:

    Batch   the list of reports (Job), saved to data/batches/<id>.json after every change, so Stop, a closed
            window or a crash never loses track of what is already on Sijilat;
    Runner  reads the next report in the background while the current one is filed, files them one at a time,
            pauses when Sijilat signs the person out, and keeps one report's error from stopping the others.

The Runner does not know Sijilat or Gemini: the window passes read_fn and file_fn. That keeps this module
testable without a browser, and keeps the single-file mode exactly as it was.

A report saved as a draft (DRAFTED) is never filed again: filing it twice would leave two drafts on Sijilat.
"""
import contextlib
import dataclasses
import datetime as dt
import glob
import hashlib
import inspect
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import appdirs_local
import messages

# ---------------------------------------------------------------- statuses and steps

QUEUED = "queued"                    # waiting its turn
READING = "reading"                  # being read in the background
READ = "read"                        # read, waiting for its turn to be filed
FILING = "filing"                    # being filled in on Sijilat (also: stopped part-way, continues first)
DRAFTED = "drafted"                  # saved as a draft on Sijilat; never filed again
NEEDS_ATTENTION = "needs_attention"  # the person must do something (see Job.error); batch moved on
ERROR = "error"                      # went wrong; the next Start tries it again
SKIPPED = "skipped"                  # not recognised as a report or letter; never read, never filed
PAUSED = "paused"                    # waiting for the person to sign in to Sijilat again

STATUSES = (QUEUED, READING, READ, FILING, DRAFTED, NEEDS_ATTENTION, ERROR, SKIPPED, PAUSED)
PENDING = (QUEUED, READING, READ, FILING, PAUSED)  # the batch still has work to do on these

STATUS_LABELS = {
    QUEUED: "Waiting", READING: "Reading", READ: "Read - waiting its turn", FILING: "Filing on Sijilat",
    DRAFTED: "Saved as a draft", NEEDS_ATTENTION: "Needs attention", ERROR: "Error",
    SKIPPED: "Skipped - not recognised", PAUSED: "Paused - sign in to Sijilat",
}

ANNUAL_REPORT = "annual_report"
POSTPONE_LETTER = "postpone_letter"
UNKNOWN = "unknown"
KIND_LABELS = {ANNUAL_REPORT: "Annual report", POSTPONE_LETTER: "Postpone / extension letter",
               UNKNOWN: "Not recognised"}

STEPS = ("company", "details", "bs", "pnl", "upload", "review")   # annual report wizard
LETTER_STEPS = ("company", "details", "upload", "review")         # postpone letter wizard
STEP_LABELS = {"company": "company chosen", "details": "details page", "bs": "balance sheet",
               "pnl": "income statement", "upload": "report uploaded", "review": "review page reached"}

DRAFTED_NOTE = "Saved as a draft on Sijilat - ready for your review"
STOPPED_NOTE = f"Stopped part-way - press '{messages.START_BUTTON}' to continue from here"
WHERE_DRAFTS_ARE = ("Open Sijilat > E-Services > Annual Report; your drafts are listed with status 'Fill in'. "
                    "Open each by its CR number, check it against its notes here, and submit.")
# Sijilat's list shows the last 3 months by default and the app does not widen it, so older drafts are not seen
OLD_DRAFTS_NOT_CHECKED = ("The app checked Sijilat's drafts from the last 3 months only. Older drafts with status "
                          "'Fill in' are not checked: look for them on Sijilat's Annual Report page (widen the date "
                          "range) and delete any you do not need.")

# Phrases in an error that mean the person must sign in again (or the window/internet is gone): pause, not fail
_SIGNED_OUT = ("logged out", "session has expired")
_WINDOW_GONE = ("has been closed", "target closed", "browser has been disconnected", "window the app uses is not open")
_OFFLINE = ("net::err_internet_disconnected", "net::err_name_not_resolved", "net::err_network_changed",
            "net::err_connection_reset", "net::err_connection_refused", "net::err_connection_timed_out",
            "net::err_address_unreachable")
_TOO_BIG = "2 mb limit"  # browser_auto's plain message for a file it could not compress: attach by hand

_SAVE_RETRIES = 5        # Windows: another program (OneDrive, antivirus) may hold the file for a moment
FORMAT_VERSION = 1


class BatchStopped(BaseException):
    """
    Raised by Runner.run() when it notices Stop itself (between reports). A BaseException, like the window's own
    stop, so retry wrappers do not swallow it. The window passes its own exception class as stop_exc instead.
    """


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def batches_dir() -> str:
    path = os.path.join(appdirs_local.data_dir(), "batches")
    os.makedirs(path, exist_ok=True)
    return path


def file_sha256(path: str) -> str | None:
    """Content hash, or None if the file cannot be read. Identifies the same PDF under two names."""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def norm_cr(cr: Any) -> str:
    """'123456-1', ' 123456 ' and 123456 all mean the same company for duplicate checks."""
    return str(cr or "").strip().split("-")[0].split("/")[0].strip()


def norm_year(year: Any) -> str:
    m = re.search(r"(19|20)\d{2}", str(year or ""))
    return m.group(0) if m else str(year or "").strip()


# ---------------------------------------------------------------- recognising a document

ANNUAL_SIGNS = (
    re.compile(r"independent\s+auditor", re.I), re.compile(r"auditor'?s?\s+report", re.I),
    re.compile(r"statement\s+of\s+financial\s+position", re.I), re.compile(r"balance\s+sheet", re.I),
    re.compile(r"statement\s+of\s+(?:profit|comprehensive\s+income)", re.I), re.compile(r"income\s+statement", re.I),
    re.compile(r"financial\s+statements", re.I), re.compile(r"in\s+our\s+opinion", re.I),
)
ANNUAL_NAME_RE = re.compile(r"audit|financial|annual|accounts|(?<![a-z])fs(?![a-z])", re.I)
SNIFF_PAGES = 12          # an audit report's opinion and statements are near the front
MIN_TEXT_CHARS = 150      # less text than this in the pages read: a scanned copy


def classify(pdf_path: str) -> str:
    """
    'annual_report', 'postpone_letter' or 'unknown', read locally from the PDF (never sent anywhere).

    Unknown files are skipped, never sent to Gemini: a stray invoice in the folder must not be read or filed.
    A scanned copy has no text to go by, so its file name decides; the window lets the person change the type.
    Never raises.
    """
    try:
        import pymupdf
        from postpone_letter import looks_like_postpone_letter
        if looks_like_postpone_letter(pdf_path):
            return POSTPONE_LETTER
        doc = pymupdf.open(pdf_path)
        try:
            text = " ".join(doc[i].get_text("text") for i in range(min(len(doc), SNIFF_PAGES)))
        finally:
            doc.close()
    except Exception:  # noqa: BLE001 - a damaged or locked file is simply not recognised
        return UNKNOWN
    flat = " ".join(text.split())
    if len(flat) < MIN_TEXT_CHARS:
        return ANNUAL_REPORT if ANNUAL_NAME_RE.search(os.path.basename(pdf_path)) else UNKNOWN
    signs = sum(1 for rx in ANNUAL_SIGNS if rx.search(flat))
    if re.search(r"independent\s+auditor", flat, re.I) or signs >= 2:
        return ANNUAL_REPORT
    return UNKNOWN


# ---------------------------------------------------------------- the queue

@dataclass
class Job:
    """One document in the batch. Everything here is saved, so a later start knows exactly where it stands."""
    id: str
    pdf: str
    name: str
    sha256: str
    kind: str                       # "annual_report" | "postpone_letter" | "unknown"
    status: str = QUEUED
    company: str = ""
    cr: str = ""
    year: str = ""
    steps_done: list[str] = field(default_factory=list)  # wizard steps Sijilat accepted for this report
    draft_started: bool = False     # this batch created this report's Sijilat application (so it may continue it)
    items: list[list[str]] = field(default_factory=list)  # checklist rows [page, text]
    error: str = ""                 # the full plain-English message (for ERROR and NEEDS_ATTENTION)
    note: str = ""                  # one short status line for the window
    run_ids: list[str] = field(default_factory=list)
    uploaded_sha256: str = ""
    updated_at: str = ""
    retryable: bool = False         # NEEDS_ATTENTION only: the next Start tries this report again
    error_title: str = ""           # short heading of the error, e.g. "Sijilat did not respond in time"
    duplicate_of: str = ""          # id of the earlier report in the batch with the same CR and year
    draft_seq: str = ""             # Sijilat's id (anulSeq) of this report's own draft, once the app has opened it

    @property
    def label(self) -> str:
        """Company name once read, else the file name."""
        return self.company or self.name

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)

    def steps(self) -> tuple[str, ...]:
        return LETTER_STEPS if self.kind == POSTPONE_LETTER else STEPS

    def checks_count(self) -> int:
        """Things to check (notes 'For your information' are not counted, as in the single-file checklist)."""
        return sum(1 for row in self.items if row and row[0] != _note_page())

    def to_redo(self) -> bool:
        """True if the next Start should work on this report."""
        return self.status in PENDING or self.status == ERROR or (self.status == NEEDS_ATTENTION and self.retryable)


def _note_page() -> str:
    try:
        import review
        return review.NOTE
    except Exception:  # noqa: BLE001
        return "For your information"


def _page_order() -> list[str]:
    try:
        import review
        return list(review.PAGE_ORDER)
    except Exception:  # noqa: BLE001
        return []


class Batch:
    """The queue of documents, saved to data/batches/<id>.json after every change."""

    def __init__(self, id: str, created_at: str, jobs: list[Job], path: str, ignored: list[str] | None = None,
                 discarded: bool = False):
        self.id = id
        self.created_at = created_at
        self.jobs = jobs
        self.path = path
        self.ignored = ignored or []    # files left out: the same PDF added twice, or not a readable file
        self.discarded = discarded
        self._lock = threading.RLock()

    # ---- making and loading

    @classmethod
    def new(cls, pdf_paths: list[str]) -> "Batch":
        """
        A batch of the given PDFs in the given order: each one classified, the same file (same SHA-256) added
        once, files that cannot be read left out (named in .ignored). Saved at once.
        """
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
        jobs: list[Job] = []
        ignored: list[str] = []
        seen: set[str] = set()
        for path in pdf_paths:
            path = os.path.abspath(path)
            sha = file_sha256(path) if os.path.isfile(path) else None
            if not sha:
                print(f"[BATCH] Left out (could not open): {os.path.basename(path)}")
                ignored.append(path)
                continue
            if sha in seen:
                print(f"[BATCH] Left out (the same file is already in the batch): {os.path.basename(path)}")
                ignored.append(path)
                continue
            seen.add(sha)
            kind = classify(path)
            job = Job(id=f"r{len(jobs) + 1:03d}", pdf=path, name=os.path.basename(path), sha256=sha, kind=kind,
                      updated_at=_now())
            if kind == UNKNOWN:
                job.status, job.note = SKIPPED, STATUS_LABELS[SKIPPED]
            else:
                job.note = STATUS_LABELS[QUEUED]
            jobs.append(job)
        batch = cls(stamp, _now(), jobs, os.path.join(batches_dir(), f"{stamp}.json"), ignored)
        batch.save()
        return batch

    @classmethod
    def load(cls, path: str) -> "Batch":
        """Reads a saved batch. Work that was only in memory (a report read but not filed) is marked to redo."""
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        names = {fl.name for fl in dataclasses.fields(Job)}
        jobs = [Job(**{k: v for k, v in j.items() if k in names}) for j in raw.get("jobs", [])]
        batch = cls(raw["id"], raw.get("created_at", ""), jobs, os.path.abspath(path), raw.get("ignored", []),
                    bool(raw.get("discarded", False)))
        batch.settle_after_restart()
        return batch

    @classmethod
    def latest_unfinished(cls) -> "Batch | None":
        """
        The newest saved batch that still has work to do (not discarded), for 'Continue last batch'. A batch whose
        reports all have an outcome still counts while one of them is to be tried again (an error, or a half-filled
        draft of its own): its notes tell the person to press Start filing, and only this batch can continue
        that draft (a new batch would find it on Sijilat and set it aside).
        """
        found = cls.all_unfinished()
        return found[0] if found else None

    @classmethod
    def all_unfinished(cls) -> "list[Batch]":
        """Every saved batch with work to do (as latest_unfinished counts it), newest first."""
        try:
            paths = glob.glob(os.path.join(glob.escape(batches_dir()), "*.json"))
        except OSError:
            return []
        found: list[Batch] = []
        for path in paths:
            try:
                b = cls.load(path)
            except Exception as e:  # noqa: BLE001 - a damaged file must not stop the app from starting
                print(f"[BATCH] Could not read {os.path.basename(path)}: {e}")
                continue
            if not b.discarded and b.has_work():
                found.append(b)
        return sorted(found, key=lambda b: (b.created_at, b.id), reverse=True)

    def has_work(self) -> bool:
        """True while the next Start would file something (a report to file, part-filed, or to try again)."""
        return not self.finished() or any(j.kind != UNKNOWN for j in self.unfinished())

    def settle_after_restart(self) -> None:
        """
        Reading results live in memory only, so after a restart (or a Stop) a report that was being read, or read
        and waiting, goes back to the queue. A report paused or stopped while filing keeps FILING and its steps, so
        it is continued first.
        """
        with self._lock:
            for job in self.jobs:
                if _reached_review(job) and job.to_redo():
                    # Saved at the review page, then stopped or closed before it was marked: never file it again
                    job.status, job.note = DRAFTED, DRAFTED_NOTE
                    job.error = job.error_title = ""
                    job.retryable = False
                elif job.status in (READING, READ):
                    job.status, job.note = QUEUED, STATUS_LABELS[QUEUED]
                elif job.status == PAUSED:
                    job.status, job.note = FILING, STOPPED_NOTE

    # ---- saving

    def to_dict(self) -> dict:
        with self._lock:
            return {"version": FORMAT_VERSION, "id": self.id, "created_at": self.created_at,
                    "discarded": self.discarded, "ignored": list(self.ignored),
                    "jobs": [dataclasses.asdict(j) for j in self.jobs]}

    def save(self) -> None:
        """
        Atomic write: the new state goes to a temporary file that then replaces the old one, so a crash leaves
        either the old state or the new one, never half a file. Raises OSError if it cannot be saved.
        """
        with self._lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            data = json.dumps(self.to_dict(), ensure_ascii=False, indent=1)
            tmp = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            for attempt in range(_SAVE_RETRIES):
                try:
                    os.replace(tmp, self.path)
                    return
                except PermissionError:
                    if attempt == _SAVE_RETRIES - 1:
                        try:
                            os.remove(tmp)
                        except OSError:
                            pass
                        raise
                    time.sleep(0.1 * (attempt + 1))

    def discard(self) -> None:
        """Forgets the batch (no more 'Continue last batch'). Drafts on Sijilat are never touched."""
        self.discarded = True
        self.save()

    # ---- looking at it

    def job(self, job_id: str) -> Job | None:
        return next((j for j in self.jobs if j.id == job_id), None)

    def counts(self) -> dict:
        """Number of reports per status, plus total, drafted, done (no work left) and to_check (checklist items)."""
        with self._lock:
            out = {s: 0 for s in STATUSES}
            for j in self.jobs:
                out[j.status] = out.get(j.status, 0) + 1
            out["total"] = len(self.jobs)
            out["drafted"] = out[DRAFTED]
            out["done"] = sum(1 for j in self.jobs if j.status not in PENDING)
            out["to_file"] = sum(1 for j in self.jobs if j.kind != UNKNOWN)
            out["to_check"] = sum(j.checks_count() for j in self.jobs)
            out["annual_report"] = sum(1 for j in self.jobs if j.kind == ANNUAL_REPORT)
            out["postpone_letter"] = sum(1 for j in self.jobs if j.kind == POSTPONE_LETTER)
            out["unknown"] = sum(1 for j in self.jobs if j.kind == UNKNOWN)
            return out

    def unfinished(self) -> list[Job]:
        """Reports the next Start will work on: still queued or part-filed, errors, and retryable attention items."""
        with self._lock:
            return [j for j in self.jobs if j.to_redo()]

    def finished(self) -> bool:
        """True when every report has an outcome (drafted, needs attention, error or skipped)."""
        with self._lock:
            return not any(j.status in PENDING for j in self.jobs)

    def set_kind(self, job_id: str, kind: str) -> bool:
        """
        The person changes a document's type in the queue. Allowed only before Sijilat was touched for it, since
        a draft of one type cannot become the other. Returns False when not allowed.
        """
        if kind not in KIND_LABELS:
            raise ValueError(f"Unknown document type: {kind!r}")
        with self._lock:
            job = self.job(job_id)
            if job is None or job.draft_started or job.steps_done or job.status not in (
                    QUEUED, SKIPPED, ERROR, NEEDS_ATTENTION):
                return False
            job.kind = kind
            job.status = SKIPPED if kind == UNKNOWN else QUEUED
            job.note = STATUS_LABELS[job.status]
            job.error = job.error_title = ""
            job.retryable = False
            job.updated_at = _now()
            self.save()
            return True

    # ---- the combined notes

    def summary_text(self) -> str:
        """The batch's notes in one text: counts, where the drafts are, then every report with its checklist."""
        c = self.counts()
        created = self.created_at[:16].replace("T", " ")
        title = f"Batch summary - {c['total']} document{'s' if c['total'] != 1 else ''} (started {created})"
        lines = [title, "=" * len(title),
                 f"Saved as drafts: {c[DRAFTED]}   Needs attention: {c[NEEDS_ATTENTION]}   Errors: {c[ERROR]}   "
                 f"Skipped: {c[SKIPPED]}   Not filed yet: {sum(c[s] for s in PENDING)}",
                 "", "Where your drafts are: " + WHERE_DRAFTS_ARE, OLD_DRAFTS_NOT_CHECKED]
        if self.ignored:
            lines += ["", "Left out of the batch (the same file twice, or a file that could not be opened):"]
            lines += [f"  - {os.path.basename(p)}" for p in self.ignored]
        for n, job in enumerate(self.jobs, 1):
            lines += [""] + self.job_text(job, n)
        return "\n".join(lines).rstrip() + "\n"

    def job_text(self, job: Job, number: int | None = None) -> list[str]:
        """One report's section of the summary (also saved as that report's own checklist)."""
        head = f"{number}. " if number is not None else ""
        lines = [f"{head}{job.label} - {self._status_line(job)}"]
        facts = [f"CR {job.cr}" if job.cr else "", f"Year {job.year}" if job.year else "", job.kind_label,
                 f"File: {job.name}"]
        lines.append("   " + " | ".join(f for f in facts if f))
        if job.status in (ERROR, NEEDS_ATTENTION) and job.error:
            lines += ["   " + ln if ln.strip() else "" for ln in job.error.strip().splitlines()]
        if job.draft_started and job.status != DRAFTED:
            if job.to_redo():
                lines.append("   An unfinished draft for this report is on Sijilat (status 'Fill in'). Press "
                             f"'{messages.START_BUTTON}' to continue it, or finish or delete it on Sijilat.")
            else:
                lines.append("   An unfinished draft for this report is on Sijilat (status 'Fill in'). Finish it "
                             "there as described above; the app will not file this report again.")
        elif job.status == FILING and job.steps_done:
            done = ", ".join(STEP_LABELS.get(s, s) for s in job.steps_done)
            lines.append(f"   Done so far: {done}.")
        if job.items:
            lines.append(f"   Things to check ({job.checks_count()}):" if job.checks_count() else "   Notes:")
            lines += ["   " + ln for ln in items_text(job.items).splitlines()]
        return lines

    @staticmethod
    def _status_line(job: Job) -> str:
        if job.status == DRAFTED:
            return DRAFTED_NOTE
        if job.status == ERROR and job.error_title:
            return f"Error: {job.error_title}"
        return job.status_label

    def save_summary(self) -> str:
        """
        Writes the combined notes to data/batches/<id>_summary.txt and each report's own checklist to
        data/batches/<id>/; returns the summary's path. Raises OSError if the summary cannot be written.
        """
        folder = os.path.dirname(self.path) or batches_dir()
        path = os.path.join(folder, f"{self.id}_summary.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(self.summary_text())
        for n, job in enumerate(self.jobs, 1):
            if not job.items:
                continue
            try:
                self.save_job_checklist(job, n)
            except OSError as e:
                print(f"[BATCH] Could not save the checklist of {job.name}: {e}")
        return path

    def save_job_checklist(self, job: Job, number: int | None = None) -> str:
        """data/batches/<id>/<NN> <file name>_checklist.txt: one report's notes, to look at again later."""
        if number is None:
            number = self.jobs.index(job) + 1
        folder = os.path.join(os.path.dirname(self.path) or batches_dir(), self.id)
        os.makedirs(folder, exist_ok=True)
        stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", os.path.splitext(job.name)[0])[:80].strip() or job.id
        path = os.path.join(folder, f"{number:02d} {stem}_checklist.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(self.job_text(job, number)) + "\n")
        return path


def items_text(rows: list[list[str]]) -> str:
    """Checklist rows grouped by Sijilat page in wizard order, numbered like the single-file checklist."""
    order = _page_order()
    rows = [r for r in rows if r and len(r) >= 2]
    rows = sorted(rows, key=lambda r: order.index(r[0]) if r[0] in order else len(order))
    lines, page = [], None
    for n, (pg, text, *_) in enumerate(rows, 1):
        if pg != page:
            page = pg
            lines.append(pg)
        lines.append(f"  {n}. {text}")
    return "\n".join(lines)


# ---------------------------------------------------------------- what kind of error

def _chain(error: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    while error is not None and error not in seen and len(seen) < 6:
        seen.append(error)
        error = error.__cause__ or error.__context__
    return seen


def pause_reason(error: BaseException) -> str | None:
    """
    'signed_out', 'window_closed' or 'offline' when the person can fix the problem and the same report should
    then carry on; None for any other error. The window words its banner by this.
    """
    errors = _chain(error)
    texts = [str(e).lower() for e in errors]
    if any(p in t for t in texts for p in _SIGNED_OUT):
        return "signed_out"
    if any(p in t for t in texts for p in _WINDOW_GONE):
        return "window_closed"
    is_offline = getattr(messages, "_is_no_internet", None)
    if (is_offline and is_offline(errors)) or any(p in t for t in texts for p in _OFFLINE):
        return "offline"
    return None


def is_pause_error(error: BaseException) -> bool:
    """Signed out of Sijilat, browser window closed, or no internet: pause the batch, do not fail the report."""
    return pause_reason(error) is not None


def _is_user_message(error: BaseException) -> bool:
    """Already written for people (messages.UserMessage and its kinds, such as browser_auto.DraftExists)."""
    return isinstance(error, messages.UserMessage) or any(c.__name__ == "UserMessage" for c in type(error).__mro__)


def _is_draft_exists(error: BaseException) -> bool:
    return any(c.__name__ == "DraftExists" for c in type(error).__mro__)


def batch_advice(job: Job, message: str) -> str:
    """
    A report's message reworded for a batch. The single-file messages send the person to 'the Sijilat window' and
    say the app 'carries on from the page Sijilat is showing', but by the time they read a batch's notes the batch
    has moved on and that window shows another report: following them could attach this report's file to another
    report's draft. So the advice names this report's own draft, and Start filing reopens it.
    """
    if not message:
        return message
    text = re.sub(r"Look at the Sijilat window: if a message is showing, (?:read it and )?close it\. ?", "", message)
    again = (f"Press '{messages.START_BUTTON}' to try this report again"
             + ("; the app reopens its own draft." if job.draft_started else "."))
    for old in (getattr(messages, "RETRY", None), getattr(messages, "TRY_AGAIN", None)):
        if old:
            text = text.replace(old, again)
    if job.draft_started:
        where = f"CR {job.cr}" + (f" (year {job.year}, status 'Fill in')" if job.year else " (status 'Fill in')") \
            if job.cr else "its CR number (status 'Fill in')"
        open_it = f"Open this report's draft first: on Sijilat's Annual Report page, click {where}."
        for old, new in (("Close the message in the Sijilat window, correct", f"{open_it} Then correct"),
                         ("Correct the figures in the Sijilat window", f"{open_it} Then correct the figures"),
                         ("The Sijilat window is showing the income statement. Correct",
                          f"{open_it} Then go to its income statement and correct"),
                         ("In the Sijilat window, ", f"{open_it} Then "),
                         ("In the Sijilat window: ", f"{open_it} Then ")):
            text = text.replace(old, new)
        text = re.sub(r"\b[Ii]n the Sijilat window\b", "in this report's draft", text)
    return text


def _first_line(text: str, limit: int = 110) -> str:
    line = next((ln.strip() for ln in str(text).splitlines() if ln.strip()), "")
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


# ---------------------------------------------------------------- per-report state for each thread

def _bind(tag: str, run, collector):
    """context.job(...) from the context module; a no-op if that module is not there (single-file builds)."""
    try:
        import context
    except ImportError:
        import contextlib
        return contextlib.nullcontext()
    return context.job(tag=tag, run=run, collector=collector)


def _new_collector(job: Job):
    """The report's own checklist, starting from what earlier attempts noted (so nothing noted is lost)."""
    try:
        import review
        cls = review.Collector
    except (ImportError, AttributeError):
        return None
    if job.items and hasattr(cls, "from_list"):
        return cls.from_list(job.id, job.items)
    return cls(job.id)


def _start_run(job: Job):
    """One run-log run per report attempt, so time-saved figures stay per filing. None if it cannot start."""
    try:
        import runlog
    except ImportError:
        return None
    try:
        try:
            return runlog.Run.start(job.kind, job.pdf, exclusive=False)
        except TypeError:  # an older runlog without exclusive=: do not make it the global current run
            return runlog.Run(job.kind, job.pdf)
    except Exception as e:  # noqa: BLE001 - logging must never stop a filing
        print(f"[BATCH] Could not start the run log for {job.name}: {e}")
        return None


class _OpenStage:
    """
    A run-log stage opened on one thread and closed on another: the time a report waits, already read, for
    the report before it to finish filing. It is neither the app's work on this report nor the person's,
    so it is kept out of machine time (a *_wait stage) instead of inflating the time-saved figures.
    """

    def __init__(self, run, name: str):
        self._cm = run.stage(name) if run is not None else None
        if self._cm is not None:
            try:
                self._cm.__enter__()
            except Exception:  # noqa: BLE001
                self._cm = None

    def close(self) -> None:
        cm, self._cm = self._cm, None
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass


class Hooks:
    """
    What the filer is told about this report, and how it reports progress back. Same names as
    browser_auto.FilingHooks, so it can be passed as is, or converted with to(browser_auto.FilingHooks).
    Every callback updates the job and saves the batch at once, so a crash right after a step is not redone.
    """

    def __init__(self, runner: "Runner", job: Job):
        self._runner = runner
        self._job = job
        self.continue_own_draft = bool(job.draft_started)
        self.steps_done = tuple(job.steps_done)
        self.draft_seq = str(job.draft_seq or "")
        self.batch = True

    def step_done(self, step: str) -> None:
        def change(job: Job):
            if step not in job.steps_done:
                job.steps_done.append(step)
            job.note = f"Filing on Sijilat - {STEP_LABELS.get(step, step)} done"
        self._runner._update(self._job, change)

    def draft_started(self) -> None:
        def change(job: Job):
            job.draft_started = True
        self._runner._update(self._job, change)

    def uploaded(self, sha256: str) -> None:
        def change(job: Job):
            job.uploaded_sha256 = str(sha256 or "")
        self._runner._update(self._job, change)

    def draft_opened(self, seq: str) -> None:
        """Sijilat's id of the draft the filer opened as this report's own: later attempts continue only that one."""
        def change(job: Job):
            job.draft_seq = str(seq or "")
        self._runner._update(self._job, change)

    def as_kwargs(self) -> dict:
        return {"step_done": self.step_done, "draft_started": self.draft_started, "uploaded": self.uploaded,
                "continue_own_draft": self.continue_own_draft, "steps_done": self.steps_done, "batch": self.batch,
                "draft_seq": self.draft_seq, "draft_opened": self.draft_opened}

    def to(self, cls):
        """An instance of cls (e.g. browser_auto.FilingHooks) with the fields cls has."""
        kwargs = self.as_kwargs()
        if dataclasses.is_dataclass(cls):
            names = {f.name for f in dataclasses.fields(cls)}
            kwargs = {k: v for k, v in kwargs.items() if k in names}
        return cls(**kwargs)


def _accepts_hooks(fn) -> bool:
    """file_fn(job, data, hooks) or the plain file_fn(job, data)."""
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return True
    positional = [p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    return len(positional) >= 3 or any(p.kind == p.VAR_POSITIONAL for p in params)


# ---------------------------------------------------------------- running the batch

class Runner:
    """Reads ahead on one background thread and files one report at a time on the calling thread."""

    def __init__(self, batch: Batch, read_fn: Callable, file_fn: Callable, on_change: Callable,
                 stop_event: threading.Event, pause_fn: Callable, stop_exc: type[BaseException] = BatchStopped,
                 read_ahead: int = 2, reader_init: Callable[[], None] | None = None):
        """
        read_fn(job) -> data        runs on the reader thread, inside context.job(tag=job.id, run, collector)
        file_fn(job, data[, hooks]) runs on the calling thread, inside the same binding; raises on failure.
                                    hooks: a Hooks (step_done, draft_started, uploaded, continue_own_draft,
                                    steps_done, batch=True)
        on_change(job)              after every change; may come from any thread (marshal to Tk yourself)
        pause_fn(job, error) -> bool  blocks until the person has signed in again; False stops the batch
        stop_exc                    raised when run() notices Stop itself (pass the window's own stop class)
        read_ahead                  at most this many reports read and waiting to be filed
        reader_init()               called first on the reader thread (the window installs its Stop tracer there,
                                    so Stop also ends a reading at the app's next own line)
        """
        self.batch = batch
        self.read_fn = read_fn
        self.file_fn = file_fn
        self.on_change = on_change or (lambda job: None)
        self.stop_event = stop_event
        self.pause_fn = pause_fn
        self.stop_exc = stop_exc
        self.read_ahead = max(1, int(read_ahead))
        self.current: Job | None = None       # the report being filed now
        self._cond = threading.Condition(threading.RLock())
        self._data: dict[str, Any] = {}       # job id -> what read_fn returned, until it is filed
        self._read_done: set[str] = set()     # job ids the reader has finished with (read or failed)
        self._runs: dict[str, Any] = {}       # job id -> its open run-log run
        self._collectors: dict[str, Any] = {}
        self._waits: dict[str, _OpenStage] = {}
        self._closed = False                  # set on stop/end: the reader changes nothing after this
        self._reader: threading.Thread | None = None
        self.reader_init = reader_init

    # ---- bookkeeping shared by both threads

    def _update(self, job: Job, change: Callable[[Job], None] | None = None, notify: bool = True) -> None:
        """Applies a change to a job under the lock, saves the batch, then tells the window."""
        with self._cond:
            if change is not None:
                change(job)
            col = self._collectors.get(job.id)
            if col is not None and hasattr(col, "to_list"):
                try:
                    job.items = [list(r) for r in col.to_list()]
                except Exception as e:  # noqa: BLE001
                    print(f"[BATCH] Could not copy the checklist of {job.name}: {e}")
            job.updated_at = _now()
            self._save_quietly()
        if notify:
            try:
                self.on_change(job)
            except Exception as e:  # noqa: BLE001 - the display must never stop a filing
                print(f"[BATCH] Display error: {e}")

    def _save_quietly(self) -> None:
        """Filing goes on if the state cannot be saved; Sijilat's own draft check still prevents a duplicate."""
        try:
            self.batch.save()
        except OSError as e:
            print(f"[BATCH] Could not save the batch's progress: {e}")

    def _set(self, job: Job, status: str, note: str | None = None, **values) -> None:
        def change(j: Job):
            j.status = status
            j.note = STATUS_LABELS.get(status, status) if note is None else note
            for k, v in values.items():
                setattr(j, k, v)
        self._update(job, change)

    def _finish_run(self, job: Job, outcome: str, error: str | None = None) -> None:
        with self._cond:
            run = self._runs.pop(job.id, None)
            wait = self._waits.pop(job.id, None)
        if wait is not None:
            wait.close()
        if run is None:
            return
        if outcome == "ready_for_review" or job.items:
            self._save_run_checklist(run, job)
        try:
            run.finish(outcome, error)
        except Exception as e:  # noqa: BLE001
            print(f"[BATCH] Could not finish the run log for {job.name}: {e}")

    def _save_run_checklist(self, run, job: Job) -> None:
        """A copy of the report's checklist next to its run evidence, as the single-file mode keeps one."""
        if not job.items:
            return
        try:
            path = os.path.join(run.evidence_dir(), "review_checklist.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write(items_text(job.items) + "\n")
            run.event("evidence", path=path, sha256=file_sha256(path))
        except Exception as e:  # noqa: BLE001
            print(f"[BATCH] Could not save the checklist next to the run log: {e}")

    def _job_binding(self, job: Job):
        with self._cond:
            if job.id not in self._collectors:
                self._collectors[job.id] = _new_collector(job)
            if job.id not in self._runs and not self._closed:  # no new run once the batch has stopped
                run = _start_run(job)
                if run is not None:
                    self._runs[job.id] = run
                    job.run_ids.append(run.run_id)
            return self._runs.get(job.id), self._collectors[job.id]

    def _file_problem(self, job: Job) -> tuple[str, str, bool] | None:
        """(status, message, retryable) when the PDF is gone or changed since it was added; else None."""
        if not os.path.isfile(job.pdf):
            return (ERROR, f"The file is no longer where it was when it was added to the batch:\n{job.pdf}\n\n"
                           f"Put it back there, then press '{messages.START_BUTTON}'.", True)
        if file_sha256(job.pdf) != job.sha256:
            return (NEEDS_ATTENTION, "This file was changed after it was added to the batch, so the app did not use "
                                     f"it:\n{job.pdf}\n\nStart a new batch with the current file.", False)
        return None

    def _explain(self, error: BaseException) -> tuple[str, str]:
        """(title, message) in plain words. Kinds of UserMessage (DraftExists) are already written for people."""
        if _is_user_message(error):
            return ("Cannot continue", str(error))
        try:
            return messages.explain(error)
        except Exception:  # noqa: BLE001
            return ("Something went wrong", str(error)[:300])

    def _fail(self, job: Job, error: BaseException, title: str, message: str) -> None:
        """
        A report that cannot go on: NEEDS_ATTENTION for problems the person fixes (plain messages, a draft already
        on Sijilat, a file too big to attach), ERROR for the rest. The batch moves on either way.
        """
        if _is_draft_exists(error):
            status, retry = NEEDS_ATTENTION, True
        elif _TOO_BIG in message.lower():
            status, retry = NEEDS_ATTENTION, False   # attach by hand; filing again would stop at the same place
        elif _is_user_message(error):
            status, retry = NEEDS_ATTENTION, True
        else:
            status, retry = ERROR, True
        message = batch_advice(job, message)
        note = _first_line(message) if status == NEEDS_ATTENTION else f"Error: {title}"
        self._set(job, status, note, error=message, error_title=title,
                  retryable=retry if status == NEEDS_ATTENTION else False)
        detail = f"{type(error).__name__}: {str(error)[:300]}"
        print(f"[BATCH] {job.name}: {title}\n[DETAIL] {detail}")
        self._finish_run(job, "error", detail)

    # ---- the reader thread

    def reading(self) -> bool:
        """
        True while this runner's reader thread is still alive. After Stop it may still be inside read_fn (a Gemini
        call): a new Start must wait for it, or two readers would read (and cache) the same report at once.
        """
        return self._reader is not None and self._reader.is_alive()

    def _reader_main(self, order: list[Job]) -> None:
        """The reader thread: a Stop raised inside read_fn (the window's tracer) just ends it quietly."""
        try:
            if self.reader_init is not None:
                self.reader_init()
            self._reader_loop(order)
        except BaseException as e:  # noqa: BLE001
            if not (self.stop_event.is_set() or self._closed):
                print(f"[BATCH] The reading thread ended unexpectedly: {type(e).__name__}: {e}")
        finally:
            with self._cond:
                self._cond.notify_all()

    def _reader_loop(self, order: list[Job]) -> None:
        for job in order:
            with self._cond:
                while not self._closed and len(self._data) >= self.read_ahead:
                    self._cond.wait(0.1)
                if self._closed or self.stop_event.is_set():
                    return
            try:
                self._read_one(job)
            except Exception as e:  # noqa: BLE001 - a fault here must not leave the other reports unread
                print(f"[BATCH] Reading {job.name} failed unexpectedly: {type(e).__name__}: {e}")
                with self._cond:
                    if not self._closed and job.status != FILING:
                        title, message = self._explain(e)
                        self._fail(job, e, title, message)
        with self._cond:
            self._cond.notify_all()

    def _read_one(self, job: Job) -> None:
        try:
            problem = self._file_problem(job)
            if problem:
                status, message, retry = problem
                with self._cond:
                    if self._closed:
                        return
                    self._set(job, status, _first_line(message), error=message, error_title="File not found"
                              if status == ERROR else "", retryable=retry if status == NEEDS_ATTENTION else False)
                return
            with self._cond:
                if self._closed:
                    return
                filing_again = job.status == FILING
                if not filing_again:
                    self._set(job, READING)
            run, collector = self._job_binding(job)
            with _bind(job.id, run, collector):
                try:
                    with (run.stage("extract") if run is not None else contextlib.nullcontext()):
                        data = self.read_fn(job)
                    if data is None:
                        raise messages.UserMessage("The app could not read this document.")
                except Exception as e:  # noqa: BLE001 - one report's problem never stops the others
                    title, message = self._explain(e)
                    with self._cond:
                        if self._closed:
                            return
                        if filing_again:
                            self._fail_keep_filing(job, e, title, message)
                        else:
                            self._fail(job, e, title, message)
                    return
            self._after_read(job, data, run, filing_again)
        finally:
            with self._cond:
                self._read_done.add(job.id)
                self._cond.notify_all()

    def _fail_keep_filing(self, job: Job, error: BaseException, title: str, message: str) -> None:
        """
        Re-reading a part-filed report failed: it already has a draft from this batch, so it becomes ERROR with
        its steps kept (the next Start continues that draft), never NEEDS_ATTENTION without a way back.
        """
        self._set(job, ERROR, f"Error: {title}", error=batch_advice(job, message), error_title=title,
                  retryable=False)
        self._finish_run(job, "error", f"{type(error).__name__}: {str(error)[:300]}")

    def _after_read(self, job: Job, data: Any, run, filing_again: bool) -> None:
        company = _field(data, "company_name", "company")
        cr = norm_cr(_field(data, "cr_number", "cr"))
        year = norm_year(_field(data, "financial_year", "year"))
        if run is not None:
            try:
                run.event("extracted", company=company, cr=cr, year=year)
            except Exception:  # noqa: BLE001
                pass
        with self._cond:
            if self._closed:
                return
            if job.draft_started and job.cr and (cr != norm_cr(job.cr) or year != norm_year(job.year)):
                # Reading again gave another company or year than the draft this batch began: never guess
                message = (f"Reading this document again gave CR {cr or '?'}, year {year or '?'}, but the draft this "
                           f"batch started on Sijilat is for CR {job.cr}, year {job.year}. The app did not continue "
                           "it. Check the document, then finish or delete that draft on Sijilat by hand.")
                self._set(job, NEEDS_ATTENTION, _first_line(message), error=message, error_title="", retryable=False)
                self._finish_run(job, "error", "needs attention: reading changed after the draft was started")
                return
            job.company, job.cr, job.year = company or job.company, cr or job.cr, year or job.year
            earlier = None if job.draft_started else self._earlier_same(job)
            if earlier is not None:
                n = self.batch.jobs.index(earlier) + 1
                message = (f"Report {n} in this batch ({earlier.name}) is for the same company (CR {job.cr}) and year "
                           f"({job.year}). Only one of them is filed, so Sijilat does not get two applications. "
                           "If this file is the right one, delete the other report's draft on Sijilat and start a "
                           "new batch with this file.")
                self._set(job, NEEDS_ATTENTION, f"Same CR and year as report {n} - only the first is filed",
                          error=message, error_title="", retryable=False, duplicate_of=earlier.id)
                self._finish_run(job, "error", "needs attention: same CR and year as an earlier report")
                return
            self._data[job.id] = data
            if run is not None:
                self._waits[job.id] = _OpenStage(run, "batch_queue_wait")
            if filing_again:
                self._update(job)
            else:
                self._set(job, READ)
            self._cond.notify_all()

    def _earlier_same(self, job: Job) -> Job | None:
        """
        The report in the batch (not skipped) that is filed instead of this one for the same CR and year, if any.
        A report already filed, or with its draft started, wins wherever it is in the queue (e.g. a first report
        whose reading failed is read again after a later one was filed); otherwise the earlier one in the queue.
        """
        if not job.cr or not job.year:
            return None
        same = [o for o in self.batch.jobs
                if o is not job and o.status != SKIPPED and o.kind != UNKNOWN
                and not o.duplicate_of  # itself a duplicate of another report
                and norm_cr(o.cr) == norm_cr(job.cr) and norm_year(o.year) == norm_year(job.year)]
        filed = [o for o in same if o.status in (DRAFTED, FILING) or o.draft_started]
        if filed:
            return filed[0]
        place = {id(o): i for i, o in enumerate(self.batch.jobs)}
        return next((o for o in same if place[id(o)] < place[id(job)]), None)

    # ---- the filing (calling) thread

    def _check_stop(self) -> None:
        if self.stop_event.is_set():
            raise self.stop_exc()

    def _wait_for_read(self, job: Job) -> tuple[bool, Any]:
        """Blocks until the reader is done with job. (True, data) if it is ready to file, else (False, None)."""
        with self._cond:
            while job.id not in self._read_done:
                if self.stop_event.is_set():
                    raise self.stop_exc()
                if self._reader is not None and not self._reader.is_alive() and job.id not in self._read_done:
                    return False, None  # the reader ended early (stopped); nothing to file
                self._cond.wait(0.1)
            if job.id not in self._data:
                return False, None
            data = self._data.pop(job.id)
            self._cond.notify_all()  # a slot is free: the reader may read the next one
            return True, data

    def _file_one(self, job: Job, data: Any) -> None:
        wait = None
        with self._cond:
            wait = self._waits.pop(job.id, None)
        if wait is not None:
            wait.close()
        while True:
            self._check_stop()
            problem = self._file_problem(job)
            if problem:
                status, message, retry = problem
                self._set(job, status, _first_line(message), error=message,
                          error_title="File not found" if status == ERROR else "",
                          retryable=retry if status == NEEDS_ATTENTION else False)
                self._finish_run(job, "error", "the file is missing or changed")
                return
            self.current = job
            self._set(job, FILING, "Filing on Sijilat" + (f" - {STEP_LABELS[job.steps_done[-1]]} done"
                                                          if job.steps_done and job.steps_done[-1] in STEP_LABELS
                                                          else ""), error="", error_title="", retryable=False)
            run, collector = self._job_binding(job)
            hooks = Hooks(self, job)
            try:
                with _bind(job.id, run, collector):
                    try:
                        with (run.stage("browser") if run is not None else contextlib.nullcontext()):
                            if _accepts_hooks(self.file_fn):
                                self.file_fn(job, data, hooks)
                            else:
                                self.file_fn(job, data)
                    except Exception as e:
                        if self.stop_event.is_set():
                            raise self.stop_exc() from e
                        if _reached_review(job):
                            # The draft is complete on Sijilat; what failed came after (evidence, log lines)
                            print(f"[BATCH] {job.name}: a problem after the review page was reached (the draft is "
                                  f"saved): {type(e).__name__}: {str(e)[:200]}")
                            break
                        reason = pause_reason(e)
                        if reason is None:
                            title, message = self._explain(e)
                            self._fail(job, e, title, message)
                            return
                        print(f"[BATCH] Paused ({reason}): {type(e).__name__}: {str(e)[:200]}")
                        self._set(job, PAUSED, STATUS_LABELS[PAUSED])
                        with (run.stage("signin_pause_wait") if run is not None else contextlib.nullcontext()):
                            go_on = self.pause_fn(job, e)
                        if not go_on or self.stop_event.is_set():
                            raise self.stop_exc() from e
                        continue  # the same report again, from the steps Sijilat already accepted
            except BaseException:
                # A Stop that lands after the review page was reached (the filer's last lines, the run log's own
                # clean-up): the draft is complete, so it is never filed again and its run counts as finished
                if _reached_review(job) and job.status != DRAFTED:
                    self._mark_drafted(job)
                raise
            finally:
                self.current = None
            break
        self._mark_drafted(job)

    def _mark_drafted(self, job: Job) -> None:
        self._set(job, DRAFTED, DRAFTED_NOTE, error="", error_title="", retryable=False)
        self._finish_run(job, "ready_for_review")

    def _work_order(self) -> list[Job]:
        """The report stopped part-way first (it holds a draft open on Sijilat), then the rest in queue order."""
        todo = [j for j in self.batch.jobs if j.to_redo() and j.kind != UNKNOWN]
        return [j for j in todo if j.status == FILING] + [j for j in todo if j.status != FILING]

    def _prepare(self, order: list[Job]) -> None:
        """Puts errors and retryable attention items back in the queue; part-filed reports keep FILING."""
        self.batch.settle_after_restart()
        for job in order:
            if job.status in (ERROR, NEEDS_ATTENTION):
                if job.draft_started or job.steps_done:
                    self._set(job, FILING, STOPPED_NOTE, error="", error_title="", retryable=False)
                else:
                    self._set(job, QUEUED, error="", error_title="", retryable=False)
        self._save_quietly()

    def _shutdown(self, stopped: bool) -> None:
        """
        Ends the reader and leaves the batch ready for the next Start: the report being filed keeps FILING and
        its steps; reports read but not filed go back to the queue (their reading is redone from the cache).
        """
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            pending = list(self._runs)
            for job in self.batch.jobs:
                if job.status == PAUSED:
                    job.status, job.note = FILING, STOPPED_NOTE
                elif job.status == FILING and stopped:
                    job.note = STOPPED_NOTE
                elif job.status in (READING, READ):
                    job.status, job.note = QUEUED, STATUS_LABELS[QUEUED]
            self._data.clear()
        for job_id in pending:
            job = self.batch.job(job_id)
            if job is not None:
                self._update(job, notify=False)
                self._finish_run(job, "stopped_by_user" if stopped else "error",
                                 None if stopped else "the batch ended before this report was filed")
        self._save_quietly()
        for job in self.batch.jobs:
            try:
                self.on_change(job)
            except Exception:  # noqa: BLE001
                pass

    def run(self) -> None:
        """
        Files every report that still needs it. Returns when each has an outcome; on Stop (or pause_fn returning
        False) saves the state and raises stop_exc, or re-raises the stop the window's tracer raised.
        """
        order = self._work_order()
        self._prepare(order)
        to_read = [j for j in order if j.status in (QUEUED, FILING)]
        self._reader = threading.Thread(target=self._reader_main, args=(to_read,), daemon=True,
                                        name=f"batch-reader-{self.batch.id}")
        stopped = False
        try:
            self._check_stop()
            self._reader.start()
            for job in to_read:
                self._check_stop()
                ready, data = self._wait_for_read(job)
                if not ready:
                    continue
                self._file_one(job, data)
        except BaseException:
            stopped = True
            raise
        finally:
            self._shutdown(stopped)


def _reached_review(job: Job) -> bool:
    """Sijilat showed this report's review page: its draft is complete, whatever went wrong after that."""
    return "review" in job.steps_done


def _field(data: Any, *names: str) -> str:
    """A value from a pydantic model or a dict, '' if missing."""
    for name in names:
        value = data.get(name) if isinstance(data, dict) else getattr(data, name, None)
        if value not in (None, ""):
            return str(value).strip()
    return ""
