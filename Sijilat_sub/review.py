"""
The review checklist: things a person should look at on Sijilat's review page before clicking SUBMIT.

The app never stops just because a figure looks wrong. It fills in its best reading, notes the doubt here
in plain words, and shows the whole list at the end. Stopping is kept for things the app cannot do at all.

Each item names the Sijilat page to look at, so a reviewer can go straight to it.
"""
import os
import threading
from dataclasses import dataclass

import context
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


class Collector:
    """
    One report's checklist. Single-file mode uses the module's default collector through the functions below;
    a batch gives each report its own and binds it to the thread with context.job(collector=...), so items
    noted while one report is read never land in another report's list.
    """

    def __init__(self, tag: str | None = None):
        self.tag = tag
        self.items: list[Item] = []  # in the order noted; use sorted_items() for the order of Sijilat's pages
        self._lock = threading.Lock()

    @classmethod
    def from_list(cls, tag: str | None, rows) -> "Collector":
        """Rebuilds a saved checklist (rows of [page, text], as to_list() gives). Nothing is printed or announced."""
        c = cls(tag)
        for row in rows or []:
            try:
                page, text = str(row[0]), str(row[1])
            except (TypeError, IndexError, KeyError):
                continue  # a damaged row in a saved batch must not stop the batch from loading
            if not any(i.page == page and i.text == text for i in c.items):
                c.items.append(Item(page, text))
        return c

    def to_list(self) -> list[list[str]]:
        """The items as plain [page, text] rows, for saving in a batch file."""
        with self._lock:
            return [[i.page, i.text] for i in self.items]

    def reset(self) -> None:
        with self._lock:
            self.items.clear()

    def add(self, page: str, text: str) -> None:
        """Adds one thing to check (duplicates are ignored), prints it to the log and tells the listeners."""
        with self._lock:
            if any(i.page == page and i.text == text for i in self.items):
                return
            self.items.append(Item(page, text))
        print(f"[TO CHECK] {page}: {text}")
        for callback in list(_listeners):
            try:
                callback(Item(page, text))
            except Exception as e:  # noqa: BLE001 - showing the count must never stop a filing
                print(f"[DETAIL] Checklist display error: {e}")
        run = runlog.current()
        if run:
            run.event("review_item", name=page)

    def sorted_items(self) -> list[Item]:
        """The items in the order of Sijilat's pages (items on the same page keep the order they were noted)."""
        with self._lock:
            snapshot = list(self.items)
        return sorted(snapshot, key=lambda i: PAGE_ORDER.index(i.page) if i.page in PAGE_ORDER else len(PAGE_ORDER))

    def checks_count(self) -> int:
        """Items a person must check; notes 'for your information' do not count."""
        return sum(1 for i in self.sorted_items() if i.page != NOTE)

    def as_text(self) -> str:
        lines, page = [], None
        for n, item in enumerate(self.sorted_items(), 1):
            if item.page != page:
                page = item.page
                lines.append(f"\n{page}")
            lines.append(f"  {n}. {item.text}")
        return "\n".join(lines).strip()

    def save(self, path: str | None = None) -> str | None:
        """
        Saves the checklist as text so it can be looked at again later. Without a path it goes next to the
        evidence of the run bound to this thread (runlog.current()). Returns the path, or None if nothing
        was saved (no items, no run to save it with, or the file could not be written).
        """
        with self._lock:
            empty = not self.items
        run = runlog.current()
        if empty or (path is None and not run):
            return None
        try:
            if path is None:
                path = os.path.join(run.evidence_dir(), "review_checklist.txt")
            folder = os.path.dirname(path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.as_text() + "\n")
            if run:
                run.event("evidence", path=path, sha256=runlog.file_sha256(path))
            return path
        except OSError as e:
            print(f"[WARN] Could not save the checklist: {e}")
            return None


_listeners: list = []
_default = Collector()
_items = _default.items  # kept for code that looked at the old module list; it is the default checklist


def collector() -> Collector:
    """The checklist the module functions act on: the one bound to this thread, else the default one."""
    bound = context.current_collector()
    return bound if bound is not None else _default


def add_listener(callback) -> None:
    """
    callback(item) is called for every new item (the window uses it to show the count as it grows). It runs on
    the thread that added the item; context.current_tag() there tells which report (None in single-file mode).
    """
    _listeners.append(callback)


def reset() -> None:
    collector().reset()


def add(page: str, text: str) -> None:
    """Adds one thing to check (duplicates are ignored) and prints it to the log."""
    collector().add(page, text)


def items() -> list[Item]:
    return collector().sorted_items()


def checks_count() -> int:
    return collector().checks_count()


def as_text() -> str:
    return collector().as_text()


def save(path: str | None = None) -> str | None:
    """Saves the checklist next to the run's evidence (or at path), so it can be looked at again later."""
    return collector().save(path)


def money(amount: float | None) -> str:
    """BHD amount as people write it: 1,234 or (1,234) for a negative; up to 3 decimals only when present."""
    if amount is None:
        return "?"
    text = f"{abs(amount):,.3f}".rstrip("0").rstrip(".")
    return f"({text})" if amount < 0 else text
