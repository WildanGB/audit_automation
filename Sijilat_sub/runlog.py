"""
Local record of each filing run: the audit trail, and the source of honest time-saved figures.

One run = one JSON object appended as a single line to runs_dir()/runs-YYYY-MM.jsonl when it ends.
Time spent waiting for a person (login, approval dialogs) is kept apart from machine time, so the
time-saved figures do not count the person's own reading as the tool's work.

Client figures never go into the log. Company name, CR and year are allowed (the audit trail needs them).
Event fields pass an allowlist (SAFE_KEYS; for "extracted" only EXTRACTED_KEYS): allowlisted plain values
are kept as they are. Anything else is scrubbed: digits in strings are masked as "#", bare numbers become
"#", and any dict, list or model (a SijilatSubmission, a "figures" dict) is replaced by <key>_sha256, the
sha256 of its canonical JSON. A Finding is kept field by field under the same rules.

Human time is the union of the time covered by human stages (*_wait) and by approval waits
(event("approval", seconds=s) covers the s seconds before the event). Time covered twice is counted
once, so it does not matter whether confirm.py logs the approval inside an approval_wait stage, after
it, or with no wait stage at all.

The log files may be written by more than one process (GUI and command line). Each append holds a
lock on runs_dir()/runs.lock, and starts on a new line if an earlier write was cut short.

Usage:
    run = Run.start("annual_report", pdf_path)
    with run.stage("extract"): ...
    with run.stage("browser_login_wait"): ...      # *_wait stages count as human time
    run.event("approval", title=..., message=..., answer=True, seconds=12.3)
    run.finish("ready_for_review")
Command line: python -B runlog.py summary [YYYY-MM]
"""
import atexit
import contextlib
import datetime as dt
import getpass
import glob
import hashlib
import json
import os
import platform
import re
import secrets
import statistics
import sys
import threading
import time
from typing import Any, Iterator

import appdirs_local
import context

APP_VERSION = "3.1"

KINDS = ("annual_report", "postpone_letter")
OUTCOMES = ("ready_for_review", "stopped_by_user", "error", "not_approved")
ABANDONED = "abandoned"
# Stages where the clock runs while a person acts. Any stage whose name ends in "_wait" counts too.
HUMAN_STAGES = {"browser_login_wait", "approval_wait", "dialog_wait", "review_wait"}

_lock = threading.RLock()
_current: "Run | None" = None
_unfinished: list["Run"] = []

_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")

# Event fields kept in clear text. None of them carries a statement figure.
SAFE_KEYS = frozenset({
    "company", "company_name", "cr", "cr_number", "year", "financial_year", "opinion", "auditor_opinion",
    "path", "file", "name", "sha256", "id", "source", "answer", "severity", "status", "verified", "seconds",
})
# The "extracted" event is the one most likely to be handed a whole extraction, so it keeps only these.
EXTRACTED_KEYS = frozenset({
    "company", "company_name", "cr", "cr_number", "year", "financial_year", "opinion", "auditor_opinion",
})

LOCK_NAME = "runs.lock"
LOCK_TIMEOUT = 30.0  # seconds; one append holds the lock for milliseconds


def _now_iso() -> str:
    """Local time with UTC offset, so runs from different machines sort and compare correctly."""
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def mask_numbers(text: str | None) -> str | None:
    """Messages may quote statement figures; keep the wording for the audit trail, drop the numbers."""
    if text is None:
        return None
    return _NUMBER.sub("#", str(text))


def canonical_sha256(data: Any) -> str:
    """Hash of the canonical JSON of an extraction, so a later re-extraction can be matched without storing figures."""
    if hasattr(data, "model_dump"):
        data = data.model_dump(mode="json")
    blob = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def file_sha256(path: str) -> str | None:
    """Content hash of a file, or None if it cannot be read (logging must not stop a filing)."""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _scrub_fields(fields: dict, allowed: frozenset) -> dict:
    """
    Allowlist, not denylist: a figure can arrive under any key (a list message, a "detail", a whole
    SijilatSubmission), so only known-safe plain values are kept and everything else loses its numbers.
    """
    out: dict = {}
    for k, v in fields.items():
        k = str(k)
        if hasattr(v, "as_dict"):  # a Finding: keep its id, severity, status and masked message
            out[k] = _scrub_fields(v.as_dict(), SAFE_KEYS)
        elif v is None or isinstance(v, bool):
            out[k] = v
        elif isinstance(v, (str, int, float)) and (k in allowed or (k.endswith("_sha256") and isinstance(v, str))):
            out[k] = v
        elif isinstance(v, str):
            out[k] = mask_numbers(v)
        elif isinstance(v, (int, float)):
            out[k] = "#"
        else:  # dict, list, pydantic model or anything else: only its hash is kept
            out[f"{k}_sha256"] = canonical_sha256(v) if v else None
    return out


def is_human_stage(name: str) -> bool:
    return name in HUMAN_STAGES or name.endswith("_wait")


def covered_seconds(spans: list[tuple[float, float]], lo: float, hi: float) -> float:
    """Length of the union of spans, clipped to [lo, hi]: overlapping waits are counted once."""
    total = 0.0
    end = lo
    for a, b in sorted(spans):
        a, b = max(a, end), min(b, hi)
        if b > a:
            total += b - a
            end = b
    return total


class Run:
    """One filing run. Create with Run.start(); end with finish(), or it is written as abandoned at exit."""

    def __init__(self, kind: str, pdf_path: str):
        if kind not in KINDS:
            raise ValueError(f"Unknown run kind: {kind!r}")
        self.started_at = _now_iso()
        self.run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
        self.kind = kind
        self.user = _safe(getpass.getuser)
        self.machine = _safe(platform.node)
        self.pdf = {
            "name": os.path.basename(pdf_path or ""),
            "sha256": file_sha256(pdf_path) if pdf_path else None,
            "size": _safe(lambda: os.path.getsize(pdf_path)),
        }
        self.stages: list[dict] = []
        self.events: list[dict] = []
        self.finished = False
        self._t0 = time.monotonic()
        self._open_stages: list[dict] = []
        # (start, end) on the monotonic clock of every human stage and approval wait; see covered_seconds
        self._human_spans: list[tuple[float, float]] = []

    @classmethod
    def start(cls, kind: str, pdf_path: str, exclusive: bool = True) -> "Run":
        """
        Starts a run. exclusive (single-file mode): it becomes the current run, and a run still open is closed
        as abandoned first. exclusive=False (batch mode, where one report is read while another is filed):
        other open runs are left alone and this run is not made the global current run; bind it to the
        thread with context.job(run=run) so runlog.current() finds it there. Either way a run nobody
        finishes is written as abandoned at exit.
        """
        global _current
        run = cls(kind, pdf_path)
        if not exclusive:
            with _lock:
                _unfinished.append(run)
            return run
        with _lock:
            previous = _current
        if previous is not None and not previous.finished:
            previous._finish(ABANDONED, "superseded by a new run")
        with _lock:
            _current = run
            _unfinished.append(run)
        return run

    def _elapsed(self) -> float:
        return time.monotonic() - self._t0

    @contextlib.contextmanager
    def stage(self, name: str, human: bool | None = None) -> Iterator[dict]:
        """Times a step and records ok or the error type; the error is re-raised, never swallowed."""
        human = is_human_stage(name) if human is None else human
        t = time.monotonic()
        rec = {"name": name, "human": human, "started_at": _now_iso(), "ended_at": None,
               "seconds": None, "outcome": "open", "_t": t}
        with _lock:
            self._open_stages.append(rec)
        try:
            yield rec
        except BaseException as e:  # also AutomationTerminated, which is a BaseException
            rec["outcome"] = type(e).__name__
            raise
        else:
            rec["outcome"] = "ok"
        finally:
            end = time.monotonic()
            with _lock:
                # If the run already ended, it recorded this stage as unfinished; leave that as written.
                if not self.finished and rec in self._open_stages:
                    rec.pop("_t", None)
                    rec["ended_at"] = _now_iso()
                    rec["seconds"] = round(end - t, 3)
                    self._open_stages.remove(rec)
                    if human:
                        self._human_spans.append((t, end))
                    self.stages.append(rec)

    def event(self, kind: str, **fields: Any) -> None:
        """
        Records something that happened. An approval's seconds mark the time before the event as human
        time; time already inside a *_wait stage is not counted again (see covered_seconds).
        """
        now = time.monotonic()
        rec = {"kind": kind, "at": _now_iso(), "t": round(now - self._t0, 3)}
        rec.update(_scrub_fields(fields, EXTRACTED_KEYS if kind == "extracted" else SAFE_KEYS))
        with _lock:
            if kind == "approval":
                try:
                    waited = max(0.0, float(fields.get("seconds") or 0.0))
                except (TypeError, ValueError):
                    waited = 0.0
                if waited:
                    self._human_spans.append((now - waited, now))
            self.events.append(rec)

    def evidence_dir(self) -> str:
        """Folder for this run's screenshots and saved pages, created on demand."""
        path = os.path.join(appdirs_local.runs_dir(), self.run_id)
        os.makedirs(path, exist_ok=True)
        return path

    def finish(self, outcome: str, error: str | None = None) -> str | None:
        """Ends the run and appends it to the month's log file. Returns the file path, or None if not written."""
        if outcome not in OUTCOMES:
            raise ValueError(f"Unknown run outcome: {outcome!r}")
        return self._finish(outcome, error)

    def _finish(self, outcome: str, error: str | None) -> str | None:
        global _current
        with _lock:
            if self.finished:
                return None
            self.finished = True
            now = time.monotonic()
            total = now - self._t0
            for rec in self._open_stages:  # stages cut short by the end of the run, oldest first
                t = rec.pop("_t", now)
                rec.update(outcome="unfinished", ended_at=_now_iso(), seconds=round(now - t, 3))
                if rec["human"]:
                    self._human_spans.append((t, now))
                self.stages.append(rec)
            self._open_stages = []
            human = min(covered_seconds(self._human_spans, self._t0, now), total)
            record = {
                "run_id": self.run_id,
                "kind": self.kind,
                "started_at": self.started_at,
                "ended_at": _now_iso(),
                "user": self.user,
                "machine": self.machine,
                "app_version": APP_VERSION,
                "pdf": self.pdf,
                "outcome": outcome,
                "error": mask_numbers(error),
                "total_seconds": round(total, 3),
                "human_seconds": round(human, 3),
                "machine_seconds": round(total - human, 3),
                "stages": self.stages,
                "events": self.events,
            }
            if _current is self:
                _current = None
            if self in _unfinished:
                _unfinished.remove(self)
            return _append(record, self.started_at[:7])


def _safe(fn: Any) -> Any:
    try:
        return fn()
    except Exception:  # noqa: BLE001 - a missing user or machine name must not stop a run
        return None


@contextlib.contextmanager
def _file_lock(folder: str) -> Iterator[None]:
    """
    Lock shared by every process that appends to the log. Windows does an append as seek-to-end then
    write, so two processes appending at once can overwrite each other's runs without any error.
    The lock is on a separate file so readers of the .jsonl files are never blocked by it.
    If the lock cannot be had within LOCK_TIMEOUT seconds, the write still goes ahead: a rare race
    is better than dropping the run for certain.
    """
    fd = os.open(os.path.join(folder, LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o666)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            # LK_LOCK retries only once a second, so a busy writer can starve; poll quickly instead.
            deadline = time.monotonic() + LOCK_TIMEOUT
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError as e:
                    if time.monotonic() > deadline:
                        print(f"[RUNLOG] Could not lock the run log, writing anyway: {e}")
                        break
                    time.sleep(0.01)
        else:
            try:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            except OSError as e:
                print(f"[RUNLOG] Could not lock the run log, writing anyway: {e}")
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass  # closing the handle below releases it anyway
        os.close(fd)


def _append(record: dict, month: str) -> str | None:
    """
    One write call of one line, flushed to disk, so a crash leaves whole lines only. If an earlier
    write was cut short (no closing newline), this one starts on a new line; otherwise it would be
    glued onto the torn line and this good run would be unreadable too.
    """
    line = (json.dumps(record, ensure_ascii=False, default=str) + "\n").encode("utf-8")
    try:
        folder = appdirs_local.runs_dir()
        path = os.path.join(folder, f"runs-{month}.jsonl")
        with _lock, _file_lock(folder), open(path, "a+b") as f:
            f.seek(0, os.SEEK_END)
            if f.tell() > 0:
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    line = b"\n" + line
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        return path
    except OSError as e:
        print(f"[RUNLOG] Could not write the run log: {e}")
        return None


def current() -> "Run | None":
    """
    The run in progress, so confirm.py can log approvals without passing objects around. A run bound to this
    thread (context.job(run=...)) comes first; once that run has finished this is None, never another
    report's run. With no run bound, the global current run (single-file mode).
    """
    bound = context.current_run()
    if bound is not None:
        return None if bound.finished else bound
    with _lock:
        return _current


def _abandon_open_runs() -> None:
    """At normal exit, runs nobody finished are still written, as abandoned."""
    with _lock:
        runs = list(_unfinished)
    for run in runs:
        run._finish(ABANDONED, None)


atexit.register(_abandon_open_runs)


# ---------- summary ----------

def read_runs(month: str | None = None) -> list[dict]:
    """
    All run records, or one month's (YYYY-MM). Damaged lines are skipped, not fatal: each line is
    decoded on its own, so a write cut off inside a multibyte character (an Arabic name) spoils only
    that line, not every later summary.
    """
    pattern = f"runs-{month}.jsonl" if month else "runs-*.jsonl"
    runs = []
    for path in sorted(glob.glob(os.path.join(appdirs_local.runs_dir(), pattern))):
        try:
            with open(path, "rb") as f:
                raw_lines = f.read().split(b"\n")
        except OSError as e:
            print(f"[RUNLOG] Could not read {os.path.basename(path)}: {e}")
            continue
        for raw in raw_lines:
            try:
                rec = json.loads(raw.decode("utf-8").strip() or "null")
            except ValueError:  # UnicodeDecodeError and JSONDecodeError are both ValueErrors
                continue
            if isinstance(rec, dict):
                runs.append(rec)
    return runs


def percentile(values: list[float], p: float) -> float:
    """Linear interpolation between closest ranks (same as numpy's default), defined for n >= 1."""
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    pos = (len(s) - 1) * p / 100.0
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _fmt(seconds: float) -> str:
    return f"{seconds:8.1f}s"


def summary(month: str | None = None) -> str:
    """Plain-text report: runs by outcome, and time figures for runs that reached ready_for_review."""
    runs = read_runs(month)
    title = f"Sijilat Assistant runs ({month or 'all months'})"
    lines = [title, "=" * len(title), f"Runs: {len(runs)}"]
    if not runs:
        return "\n".join(lines + ["No runs recorded."])

    lines.append("")
    lines.append("By outcome:")
    counts: dict[tuple[str, str], int] = {}
    for r in runs:
        key = (str(r.get("kind")), str(r.get("outcome")))
        counts[key] = counts.get(key, 0) + 1
    for (kind, outcome), n in sorted(counts.items()):
        lines.append(f"  {kind:<16} {outcome:<18} {n:>4}")

    lines.append("")
    lines.append("Ready for review, seconds per run (median / 90th percentile):")
    ready = [r for r in runs if r.get("outcome") == "ready_for_review"]
    if not ready:
        lines.append("  none")
    for kind in sorted({str(r.get("kind")) for r in ready}):
        group = [r for r in ready if str(r.get("kind")) == kind]
        lines.append(f"  {kind} (n={len(group)})")
        for label, key in (("total", "total_seconds"), ("human wait", "human_seconds"),
                           ("machine", "machine_seconds")):
            vals = [float(r.get(key) or 0.0) for r in group]
            lines.append(f"    {label:<11} median {_fmt(statistics.median(vals))}   p90 {_fmt(percentile(vals, 90))}")
    return "\n".join(lines)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "summary":
        print(summary(sys.argv[2] if len(sys.argv) > 2 else None))
    else:
        print("Usage: python -B runlog.py summary [YYYY-MM]")
        sys.exit(2)
