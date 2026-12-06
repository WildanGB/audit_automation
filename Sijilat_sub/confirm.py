"""
Human approval for anything the automation is not certain about.

The GUI replaces `handler` with a Yes/No dialog. From the command line the question is asked in the terminal.
With no way to ask, the answer is always No.
"""
import sys
import time

import runlog


def _ask_in_terminal(title: str, message: str) -> bool:
    if sys.stdin is None or not sys.stdin.isatty():
        return False
    return input(f"\n[CONFIRM] {title}\n{message}\nContinue? [y/N] ").strip().lower() in ("y", "yes")


handler = _ask_in_terminal


def require(title: str, message: str) -> None:
    """Continues only if a person approves; otherwise stops the run."""
    print(f"[CONFIRM] {title}: {message}")
    started = time.monotonic()
    approved = handler(title, message)
    run = runlog.current()
    if run:
        run.event("approval", title=title, message=message, answer=approved, seconds=round(time.monotonic() - started, 3))
    if not approved:
        raise RuntimeError(f"Stopped, not approved: {title}. {message}")
    print("[CONFIRM] Approved.")
