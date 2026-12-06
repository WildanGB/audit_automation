"""
The review checklist: things a person should look at on Sijilat's review page before clicking SUBMIT.

The app never stops just because a figure looks wrong. It fills in its best reading, notes the doubt here
in plain words, and shows the whole list at the end. Stopping is kept for things the app cannot do at all.

Each item names the Sijilat page to look at, so a reviewer can go straight to it.
"""
import os
import threading
from dataclasses import dataclass

import runlog

# Sijilat pages, in the order they appear in the wizard
DETAILS = "Annual Report Details"
BALANCE_SHEET = "Balance Sheet (Financial Position)"
INCOME = "Income Statement"
UPLOAD = "Uploaded documents"
COMPANY = "Company (CR)"
LETTER = "Postpone letter"
NOTE = "For your information"

PAGE_ORDER = [COMPANY, DETAILS, BALANCE_SHEET, INCOME, UPLOAD, LETTER, NOTE]


@dataclass
class Item:
    page: str
    text: str


_lock = threading.Lock()
_items: list[Item] = []
_listeners: list = []


def add_listener(callback) -> None:
    """callback(item) is called for every new item (the window uses it to show the count as it grows)."""
    _listeners.append(callback)


def reset() -> None:
    with _lock:
        _items.clear()


def add(page: str, text: str) -> None:
    """Adds one thing to check (duplicates are ignored) and prints it to the log."""
    with _lock:
        if any(i.page == page and i.text == text for i in _items):
            return
        _items.append(Item(page, text))
    print(f"[TO CHECK] {page}: {text}")
    for callback in list(_listeners):
        try:
            callback(Item(page, text))
        except Exception as e:  # noqa: BLE001 - showing the count must never stop a filing
            print(f"[DETAIL] Checklist display error: {e}")
    run = runlog.current()
    if run:
        run.event("review_item", name=page)


def items() -> list[Item]:
    with _lock:
        return sorted(_items, key=lambda i: PAGE_ORDER.index(i.page) if i.page in PAGE_ORDER else len(PAGE_ORDER))


def checks_count() -> int:
    return sum(1 for i in items() if i.page != NOTE)


def as_text() -> str:
    lines, page = [], None
    for n, item in enumerate(items(), 1):
        if item.page != page:
            page = item.page
            lines.append(f"\n{page}")
        lines.append(f"  {n}. {item.text}")
    return "\n".join(lines).strip()


def save() -> str | None:
    """Saves the checklist next to the run's evidence, so it can be looked at again later."""
    run = runlog.current()
    if not run or not _items:
        return None
    try:
        path = os.path.join(run.evidence_dir(), "review_checklist.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(as_text() + "\n")
        run.event("evidence", path=path, sha256=runlog.file_sha256(path))
        return path
    except OSError as e:
        print(f"[WARN] Could not save the checklist: {e}")
        return None


def money(amount: float | None) -> str:
    """BHD amount as people write it: 1,234 or (1,234) for a negative; up to 3 decimals only when present."""
    if amount is None:
        return "?"
    text = f"{abs(amount):,.3f}".rstrip("0").rstrip(".")
    return f"({text})" if amount < 0 else text
