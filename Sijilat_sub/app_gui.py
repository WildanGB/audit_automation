import os
import sys
import datetime
import functools
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from sem_map import extract_sijilat_data
from postpone_letter import extract_postpone_letter, looks_like_postpone_letter
import appdirs_local
import batch
import browser_auto
import browsers
import checks
import confirm
import context
import contextlib
import messages
import postpone_letter
import review
import runlog
import ui_theme
from ui_theme import (CARD, CREAM, DEEP, FOREST, GOLD, GOLD_SOFT, GOLD_TEXT, INK, LINE, MIST, RED, RED_SOFT, SAGE,
                      SLATE, SUBTLE, ICON, QueueList, ScrollArea, StepList)

LAST_DIR_FILE = "last_dir.txt"  # small GUI settings, kept in data/cache
BROWSER_FILE = "browser.txt"
AUTO_YEAR = "Auto (from PDF)"

DOC_ANNUAL_REPORT = "Annual Report"
DOC_POSTPONE_LETTER = "Postpone / Extension Letter"
DOC_LABELS = {DOC_ANNUAL_REPORT: "Annual report", DOC_POSTPONE_LETTER: "Postpone / extension letter"}
BROWSER_LABELS = {"Google Chrome": "Chrome", "Microsoft Edge": "Edge", "Firefox": "Firefox"}

# The steps shown in the progress panel, and which step each messages.step() description belongs to
ANNUAL_STEPS = [
    ("read", "Read the audit report"), ("check", "Check the figures"), ("signin", "Sign in to Sijilat"),
    ("company", "Choose the company"), ("details", "Annual report details"), ("bs", "Balance sheet"),
    ("pnl", "Income statement"), ("upload", "Upload the report"), ("review", "Ready for your review"),
]
LETTER_STEPS = [
    ("read", "Read the letter"), ("signin", "Sign in to Sijilat"), ("company", "Choose the company"),
    ("details", "Letter details"), ("upload", "Upload the letter"), ("review", "Ready for your review"),
]
STEP_FOR = (
    ("checking the figures", "check"), ("reading", "read"), ("finding the sijilat window", "company"),
    ("opening the annual report service", "company"), ("choosing the", "company"), ("selecting the company", "company"),
    ("annual report details", "details"), ("balance sheet", "bs"), ("income statement", "pnl"), ("uploading", "upload"),
)

# Batch mode (more than one document): the mark each report's status gets in the list
BATCH_MARKS = {
    batch.QUEUED: "queued", batch.READING: "reading", batch.READ: "read", batch.FILING: "partial",
    batch.PAUSED: "partial", batch.DRAFTED: "drafted", batch.NEEDS_ATTENTION: "attention", batch.ERROR: "error",
    batch.SKIPPED: "skipped",
}
KIND_SHORT = {batch.ANNUAL_REPORT: "Annual report", batch.POSTPONE_LETTER: "Postpone letter",
              batch.UNKNOWN: "Not recognised"}
KIND_CHOICES = [(batch.ANNUAL_REPORT, "Annual report"), (batch.POSTPONE_LETTER, "Postpone / extension letter"),
                (batch.UNKNOWN, "Not a report or letter (skip it)")]
STATUS_COLOURS = {batch.DRAFTED: FOREST, batch.NEEDS_ATTENTION: GOLD_TEXT, batch.ERROR: RED, batch.SKIPPED: SAGE}
# In a batch the Financial year option is off, so the letter's own 'choose a year' advice would be wrong
BATCH_NO_YEAR = ("The app could not find the financial year in this letter, so it did not file it.\n\n"
                 "File this letter on its own: choose just this file, pick the year under 'Financial year', and "
                 f"press '{messages.START_BUTTON}'.")
PAUSE_TEXTS = {
    "signed_out": ("Sijilat signed you out",
                   "Sijilat signed you out while the app was filing {label}. Sign in again with eKey in the {browser} "
                   f"window, then press '{messages.SIGNED_IN_BUTTON}'. The batch carries on with the same report.",
                   messages.SIGNED_IN_BUTTON),
    "window_closed": ("The Sijilat window was closed",
                      "The {browser} window the app uses was closed while it was filing {label}. Press 'Carry on' "
                      "to open a new one; sign in there with eKey when asked. The batch carries on with the same "
                      "report.", "Carry on"),
    "offline": ("No internet connection",
                "The internet connection dropped while the app was filing {label}. Check the connection, then press "
                "'Carry on'. The batch carries on with the same report.", "Carry on"),
}


def load_setting(name: str) -> str:
    """Reads a small GUI setting from data/cache; '' if it is missing or cannot be read."""
    try:
        with open(os.path.join(appdirs_local.cache_dir(), name), "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def save_setting(name: str, value: str) -> None:
    """Saves a small GUI setting. A convenience only: a failed save is logged and never stops a filing."""
    try:
        with open(os.path.join(appdirs_local.cache_dir(), name), "w", encoding="utf-8") as f:
            f.write(value)
    except OSError as e:
        print(f"[SETTINGS] Could not save {name}: {e}")


def startup(root: tk.Tk) -> bool:
    """
    Checks and housekeeping before the main window is built. Returns False if the app cannot run here.

    Safe to call twice. Only the write check can stop the app: everything else is a convenience and is
    skipped (with a line in the log) if it fails.
    """
    problem = appdirs_local.check_writable()
    if problem:
        print(f"[STARTUP] The data folder cannot be written to: {problem}")
        messagebox.showerror(messages.NOT_WRITABLE_TITLE, messages.not_writable_text(), parent=root)
        return False
    steps = (
        ("copy the old cache", lambda: appdirs_local.migrate_old_cache(
            os.path.join(appdirs_local.program_dir(), ".cache"))),
        ("set up the temporary folder", appdirs_local.prepare_temp_dir),
        ("delete old upload copies", appdirs_local.clean_upload_copies),
    )
    for what, action in steps:
        try:
            action()
        except Exception as e:  # noqa: BLE001 - housekeeping must never stop the app
            print(f"[STARTUP] Could not {what}: {e}")
    kind = appdirs_local.sync_notice_due()
    if kind:
        messagebox.showinfo(messages.SYNCED_TITLE, messages.synced_text(kind), parent=root)
        appdirs_local.remember_sync_notice()
    return True


class AutomationTerminated(BaseException):
    """Inherits from BaseException so retry wrappers (e.g., tenacity) do not swallow it."""
    pass


# Stop takes effect only in these modules (the app's own code), between browser commands: see browsers.cancel_tracer
OWN_MODULES = {"__main__", "app_gui", "browser_auto", "browsers", "sem_map", "postpone_letter", "checks",
               "reconcile", "rules", "review", "runlog", "messages", "confirm", "appdirs_local"}
STOP_GRACE_MS = 15000  # if a run has not wound down by then, the window is freed anyway so a new run can start


class LogRedirector:
    """
    Sends print() output to the technical details panel, one line at a time, coloured by kind
    (OK, to check, stopped, detail). Works when the app is packaged without a console.
    """

    def __init__(self, widget: tk.Text):
        self.widget = widget
        self.buffer = ""
        self.lock = threading.Lock()

    @staticmethod
    def kind(line: str) -> str:
        s = line.lstrip()
        if s.startswith("[OK]") or s.startswith("[DONE"):
            return "ok"
        if s.startswith("[TO CHECK]") or s.startswith("[CHECK]"):
            return "check"
        if s.startswith(("[STOPPED]", "[ERROR]", "Traceback")):
            return "stop"
        if s.startswith(("[RETRY]", "[WARN]", "[RESUME]")):
            return "warn"
        if s.startswith("--- "):
            return "step"
        if s.startswith(("[DETAIL]", "[DEBUG")):
            return "detail"
        return "plain"

    def write(self, text: str):
        if not text:
            return
        with self.lock:
            self.buffer += text
            lines = self.buffer.split("\n")
            self.buffer = lines.pop()
        for line in lines:
            self._emit(line + "\n")

    def _emit(self, line: str):
        try:
            self.widget.after(0, self._append, line)
        except (RuntimeError, tk.TclError):
            pass  # window already closed

    def _append(self, line: str):
        try:
            self.widget.configure(state="normal")
            self.widget.insert(tk.END, line, self.kind(line))
            self.widget.see(tk.END)
            self.widget.configure(state="disabled")
        except tk.TclError:
            pass

    def flush(self):
        with self.lock:
            rest, self.buffer = self.buffer, ""
        if rest:
            self._emit(rest)


class SijilatApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.theme = ui_theme.Theme(root)
        px, f = self.theme.px, self.theme.fonts
        self.root.title("Trust Circle — Sijilat Filing Assistant")
        self.width, self.height, self.log_height = px(1020), px(700), px(240)
        self.root.geometry(f"{self.width}x{self.height}")
        self.root.minsize(px(900), px(640))

        self.pdf_path = tk.StringVar()
        self.year_override = tk.StringVar(value=AUTO_YEAR)
        self.doc_type = tk.StringVar(value=DOC_ANNUAL_REPORT)
        self.browser_name = tk.StringVar(value=self.load_browser_choice())
        self.login_confirmed = threading.Event()
        self.stop_event = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self._run_token = 0          # which run the window is showing; a run that ended late cannot touch a newer one
        self._this_run = threading.local()
        self._last_checklist = None
        self._log_shown = False
        self._doc_running = DOC_ANNUAL_REPORT

        # Batch mode: more than one document chosen. None = single-file mode, exactly as before.
        self.batch: batch.Batch | None = None
        self._batch_running = False      # a batch run is showing in the window (Start pressed, not ended yet)
        self._live_step: dict[str, str] = {}             # report id -> what the app is doing on it right now
        self._live_checks: dict[str, tuple[int, int]] = {}  # report id -> (to check, all items) as they are noted
        self._pause_reason: dict[str, str] = {}
        self._offered: batch.Batch | None = None         # the unfinished batch offered by 'Continue last batch'
        self._closed = False
        self._resume_shown = False
        self._summary_path: str | None = None
        self._summary_win: tk.Toplevel | None = None
        self.runner: batch.Runner | None = None
        # The batch's updates come from its work threads; handed to the window through ui_theme.post (see there)
        self._job_changed = functools.partial(ui_theme.post, root, self._on_job_changed)

        self._build_header()
        self._build_body()
        self._build_log()

        sys.stdout = LogRedirector(self.log_box)
        sys.stderr = LogRedirector(self.log_box)
        messages.add_listener(self._step_listener)
        review.add_listener(self._item_listener)

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.bind("<Destroy>", lambda e: self._on_destroyed() if e.widget is root else None, add="+")
        confirm.handler = self.ask_user
        ui_theme.color_title_bar(root)
        ui_theme.set_window_icon(root)
        self.doc_type.trace_add("write", lambda *_: self._idle_refresh())
        self._show_idle()
        self._offer_last_batch()

    def _on_destroyed(self):
        """The window is gone: work threads must stop calling Tk (a call into a closed window can hang them)."""
        self._closed = True
        self.root._closed = True  # read by ui_theme.post

    def _step_listener(self, description: str):
        """A step from any thread: in a batch it belongs to the report bound to that thread (its row shows it)."""
        tag = context.current_tag()
        if tag is None:
            self._ui(self._on_step, description)
        else:
            self._ui(self._on_batch_step, tag, description)

    def _item_listener(self, item):
        """A checklist item from any thread. In a batch, the report's own counts are taken on that thread."""
        tag = context.current_tag()
        if tag is None:
            self._ui(self._update_count)
        else:
            counts = (review.checks_count(), len(review.items()))
            self._ui(self._on_batch_item, tag, counts)

    def _idle_refresh(self):
        """Choosing another document type shows its steps, unless a run is going on."""
        if self.batch is not None:
            return
        if not (self.worker_thread and self.worker_thread.is_alive()):
            self._doc_running = self.doc_type.get()
            hint = self.status_hint.cget("text")
            self._show_idle()
            self.status_hint.configure(text=hint)

    # ------------------------------------------------------------------ layout

    def _build_header(self):
        px, t = self.theme.px, self.theme
        header = tk.Frame(self.root, bg=FOREST, height=px(72))
        header.pack(fill="x")
        header.pack_propagate(False)
        self._logo = t.logo(36)
        if self._logo:
            tk.Label(header, image=self._logo, bg=FOREST).pack(side="left", padx=(px(28), 0))
        else:
            t.label(header, "Trust Circle", "title", fg=CREAM).pack(side="left", padx=(px(28), 0))
        right = tk.Frame(header, bg=FOREST)
        right.pack(side="right", padx=px(28))
        t.label(right, "Sijilat Filing Assistant", "h2", fg=CREAM).pack(anchor="e")
        t.label(right, "Annual reports and postponement letters", "small", fg=MIST).pack(anchor="e")
        tk.Frame(self.root, bg=GOLD, height=max(2, px(3))).pack(fill="x")

    def _build_body(self):
        px, t = self.theme.px, self.theme
        body = tk.Frame(self.root, bg=CREAM)
        body.pack(fill="both", expand=True, padx=px(24), pady=(px(20), px(8)))
        self.body = body
        # A fixed width for the left column: long file names and paths wrap instead of squeezing the progress panel
        body.columnconfigure(0, weight=0, minsize=px(500))
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        left = tk.Frame(body, bg=CREAM)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, px(20)))
        right = tk.Frame(body, bg=CREAM)
        right.grid(row=0, column=1, sticky="nsew")

        # --- 1. Document
        card = t.card(left, fill="x")
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=px(20), pady=px(18))
        self._section_title(inner, "1", "Choose the document")
        zone = tk.Frame(inner, bg=SUBTLE, highlightthickness=1, highlightbackground=LINE, cursor="hand2")
        zone.pack(fill="x", pady=(px(12), px(12)))
        zone_in = tk.Frame(zone, bg=SUBTLE, cursor="hand2")
        zone_in.pack(fill="x", padx=px(14), pady=px(12))
        doc_icon = tk.Label(zone_in, text=ICON["document"], font=(t.icon_font, 20), fg=SLATE, bg=SUBTLE, cursor="hand2")
        doc_icon.pack(side="left")
        texts = tk.Frame(zone_in, bg=SUBTLE, cursor="hand2")
        texts.pack(side="left", fill="x", expand=True, padx=(px(12), px(8)))
        self.file_name = t.label(texts, "", "body_bold", anchor="w", cursor="hand2", width=1)
        self.file_name.pack(fill="x")
        self.file_hint = t.label(texts, "", "small", fg=SAGE, anchor="w", cursor="hand2", width=1)
        self.file_hint.pack(fill="x")
        self._set_file_text("No file chosen yet", "One PDF, or several to file a batch")
        buttons = tk.Frame(zone_in, bg=SUBTLE)
        buttons.pack(side="right")
        self.browse_btn = ttk.Button(buttons, text="Choose PDF…", style="Secondary.TButton", command=self.browse_pdf)
        self.browse_btn.pack(fill="x")
        self.folder_btn = ttk.Button(buttons, text="Add a folder…", style="ZoneLink.TButton", command=self.add_folder)
        self.folder_btn.pack(pady=(px(2), 0))
        for widget in (zone, zone_in, doc_icon, texts, self.file_name, self.file_hint):
            widget.bind("<Button-1>", lambda e: self.browse_pdf())

        self.doc_row = tk.Frame(inner, bg=CARD)
        self.doc_row.pack(fill="x")
        t.label(self.doc_row, "Document type", "small", fg=SAGE).pack(anchor="w")
        self.doc_buttons = self._segmented(self.doc_row, self.doc_type, [(v, DOC_LABELS[v]) for v in DOC_LABELS])
        self.doc_batch_note = tk.Frame(inner, bg=CARD)
        t.label(self.doc_batch_note, "Document type", "small", fg=SAGE).pack(anchor="w")
        t.label(self.doc_batch_note, "Set per document: click its type in the list to change it.", "body",
                fg=SLATE, anchor="w", justify="left",
                fit=True, width=1).pack(fill="x", pady=(px(4), 0))

        # --- 2. Options
        card = t.card(left, fill="x", pady=(px(16), 0))
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=px(20), pady=px(18))
        self._section_title(inner, "2", "Options")
        row = tk.Frame(inner, bg=CARD)
        row.pack(fill="x", pady=(px(12), 0))
        t.label(row, "Financial year", "small", fg=SAGE).pack(anchor="w")
        this_year = datetime.date.today().year
        years = [AUTO_YEAR] + [str(y) for y in range(this_year, this_year - 5, -1)]
        self.year_box = ttk.Combobox(row, textvariable=self.year_override, values=years, state="readonly",
                                     width=18, font=self.theme.fonts["body"])
        self.year_box.pack(side="left", anchor="w", pady=(px(4), 0))
        self.year_note = t.label(row, "Taken from each document", "small", fg=SAGE, anchor="w")
        t.label(inner, "Browser for Sijilat", "small", fg=SAGE).pack(anchor="w", pady=(px(12), 0))
        self.browser_buttons = self._segmented(inner, self.browser_name,
                                               [(b, BROWSER_LABELS.get(b, b)) for b in browsers.ALL_BROWSERS])

        # --- Actions
        actions = tk.Frame(left, bg=CREAM)
        actions.pack(fill="x", pady=(px(18), 0))
        self.run_btn = ttk.Button(actions, text=messages.START_BUTTON, style="Primary.TButton",
                                  command=self.start_worker)
        self.run_btn.pack(side="left")
        self.term_btn = ttk.Button(actions, text="Stop", style="Secondary.TButton", command=self.terminate_worker,
                                   state="disabled")
        self.term_btn.pack(side="left", padx=(px(10), 0))
        t.label(left, "The app fills Sijilat up to the review page. You check it there and click SUBMIT yourself.",
                "small", fg=SAGE, fit=True, justify="left", anchor="w", width=1).pack(fill="x", pady=(px(10), 0))

        # --- Progress
        card = t.card(right, fill="both", expand=True)
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="both", expand=True, padx=px(22), pady=px(18))
        top = tk.Frame(inner, bg=CARD)
        top.pack(fill="x")
        self._progress_top = top
        t.label(top, "Progress", "h2").pack(side="left")
        self.count_badge = tk.Label(top, text="", font=self.theme.fonts["small"], bg=GOLD_SOFT, fg=INK,
                                    padx=px(10), pady=px(2))
        self.checklist_btn = ttk.Button(top, text="Show checklist", style="Small.TButton",
                                        command=self.reopen_checklist)
        self.summary_btn = ttk.Button(top, text="Batch summary", style="Small.TButton",
                                      command=self.open_batch_summary)
        self._build_resume_bar(inner)

        self.signin = tk.Frame(inner, bg=GOLD_SOFT)
        tk.Frame(self.signin, bg=GOLD, width=px(4)).pack(side="left", fill="y")
        sign_in = tk.Frame(self.signin, bg=GOLD_SOFT)
        sign_in.pack(side="left", fill="both", expand=True, padx=px(14), pady=px(12))
        self.signin_text = t.label(sign_in, "", "body", justify="left", anchor="w", fit=True)
        self.signin_text.pack(fill="x")
        self.login_btn = ttk.Button(sign_in, text=messages.SIGNED_IN_BUTTON + "  →", style="Forest.TButton",
                                    command=self.confirm_login, state="disabled")
        self.login_btn.pack(anchor="w", pady=(px(10), 0))

        self.status = t.label(inner, "", "status", anchor="w", justify="left", fit=True)
        self.status.pack(fill="x", pady=(px(14), px(4)))
        self.status_hint = t.label(inner, "", "small", fg=SAGE, anchor="w", justify="left", fit=True)
        self.status_hint.pack(fill="x")
        self.progress = ttk.Progressbar(inner, style="Brand.Horizontal.TProgressbar", mode="determinate",
                                        maximum=100)
        self.progress.pack(fill="x", pady=(px(12), px(14)))
        self.progress_label = t.label(inner, "", "small", fg=SLATE, anchor="w")
        self.steps = StepList(inner, self.theme)
        self.steps.pack(fill="both", expand=True)
        self.queue = QueueList(inner, self.theme, on_open=self.open_job_checklist, on_kind=self._choose_kind)

    def _build_resume_bar(self, parent: tk.Misc):
        """'Continue last batch (5 of 12 done)': shown at start-up when a batch was left unfinished."""
        px, t = self.theme.px, self.theme
        self.resume_bar = tk.Frame(parent, bg=GOLD_SOFT)
        tk.Frame(self.resume_bar, bg=GOLD, width=px(4)).pack(side="left", fill="y")
        box = tk.Frame(self.resume_bar, bg=GOLD_SOFT)
        box.pack(side="left", fill="both", expand=True, padx=px(14), pady=px(12))
        self.resume_title = t.label(box, "", "body_bold", anchor="w")
        self.resume_title.pack(fill="x")
        self.resume_text = t.label(box, "", "small", fg=SLATE, anchor="w", justify="left", fit=True)
        self.resume_text.pack(fill="x", pady=(px(2), 0))
        row = tk.Frame(box, bg=GOLD_SOFT)
        row.pack(anchor="w", pady=(px(10), 0))
        self.resume_btn = ttk.Button(row, text="Continue  →", style="Forest.TButton",
                                     command=self.continue_last_batch)
        self.resume_btn.pack(side="left")
        ttk.Button(row, text="Discard", style="Banner.TButton", command=self.discard_last_batch).pack(
            side="left", padx=(px(10), 0))

    def _build_log(self):
        px, t = self.theme.px, self.theme
        bar = tk.Frame(self.root, bg=CREAM)
        bar.pack(fill="x", padx=px(24), pady=(0, px(10)))
        self.log_toggle = ttk.Button(bar, text="Show technical details  ▾", style="Link.TButton",
                                     command=self.toggle_log)
        self.log_toggle.pack(side="left")
        t.label(bar, "Nothing is submitted without you.", "small", fg=SAGE).pack(side="right")

        self.log_panel = tk.Frame(self.root, bg=DEEP)
        head = tk.Frame(self.log_panel, bg=DEEP)
        head.pack(fill="x", padx=px(16), pady=(px(10), 0))
        t.label(head, "Technical details (for support)", "small", fg=MIST).pack(side="left")
        ttk.Button(head, text="Open data folder", style="Small.TButton", command=self.open_data_folder).pack(
            side="right")
        ttk.Button(head, text="Copy", style="Small.TButton", command=self.copy_log).pack(side="right",
                                                                                       padx=(0, px(8)))
        body = tk.Frame(self.log_panel, bg=DEEP)
        body.pack(fill="both", expand=True, padx=px(16), pady=px(10))
        self.log_box = tk.Text(body, bg=DEEP, fg="#DCE3DC", insertbackground=CREAM, relief="flat",
                               font=self.theme.fonts["mono"], wrap="word", padx=px(4), pady=px(4),
                               highlightthickness=0, state="disabled")
        scroll = ttk.Scrollbar(body, orient="vertical", style="Log.Vertical.TScrollbar", command=self.log_box.yview)
        self.log_box.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log_box.pack(side="left", fill="both", expand=True)
        mono = self.theme.fonts["mono"]
        for tag, colour in (("ok", "#8FD3A5"), ("check", GOLD), ("stop", "#FF8A80"), ("warn", "#F6D58A"),
                            ("detail", "#8FA39E"), ("plain", "#DCE3DC")):
            self.log_box.tag_configure(tag, foreground=colour)
        self.log_box.tag_configure("step", foreground=CREAM, font=(mono[0], mono[1], "bold"))

    def _set_file_text(self, name: str, hint: str, keep: int | None = None):
        """The chosen file (or batch) and the line under it, each kept to one line so the layout never moves.
        keep: the hint ends with a folder; its first keep characters stay and the folder path is shortened."""
        ui_theme.elide(self.file_name, name)
        ui_theme.elide(self.file_hint, hint, keep=keep)

    def _section_title(self, parent: tk.Misc, number: str, text: str):
        px, t = self.theme.px, self.theme
        row = tk.Frame(parent, bg=CARD)
        row.pack(fill="x")
        size = px(24)
        badge = tk.Canvas(row, width=size, height=size, bg=CARD, highlightthickness=0)
        badge.create_oval(1, 1, size - 1, size - 1, fill=FOREST, outline=FOREST)
        badge.create_text(size / 2, size / 2, text=number, fill=GOLD, font=self.theme.fonts["body_bold"])
        badge.pack(side="left")
        t.label(row, text, "h2").pack(side="left", padx=(px(10), 0))

    def _segmented(self, parent: tk.Misc, variable: tk.StringVar, options: list[tuple[str, str]]) -> list:
        # One outlined group, so the options read as a single choice
        row = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=LINE)
        row.pack(anchor="w", pady=(self.theme.px(4), 0))
        buttons = []
        for value, text in options:
            b = ttk.Radiobutton(row, text=text, value=value, variable=variable, style="Seg.TRadiobutton")
            b.pack(side="left")
            buttons.append(b)
        return buttons

    # ------------------------------------------------------------------ progress display

    def _ui(self, fn, *args):
        """Runs fn on the window's thread (the work runs on a background thread)."""
        if self._closed:
            return  # the window is gone: Tk must not be called any more (it can hang a work thread)
        try:
            self.root.after(0, lambda: fn(*args))
        except (RuntimeError, tk.TclError):
            pass

    def _steps_for(self, doc_type: str):
        return LETTER_STEPS if doc_type == DOC_POSTPONE_LETTER else ANNUAL_STEPS

    def _show_idle(self):
        if self.batch is not None:
            self._show_batch_idle()
            return
        self.steps.set_steps(self._steps_for(self.doc_type.get()))
        self.progress["value"] = 0
        self.status.configure(text="Ready when you are", fg=INK)
        self.status_hint.configure(text="Choose a PDF (or several, to file them one after another), check the "
                                        f"options, then press '{messages.START_BUTTON}'.")
        self._update_count()

    def _advance_to(self, key: str, status: str | None = None, hint: str = ""):
        if self.batch is not None:
            return  # a batch shows its progress per report, in the list
        keys = [k for k, _ in self._steps_for(self._doc_running)]
        if key not in keys:
            return
        index = keys.index(key)
        for i, k in enumerate(keys):
            state = self.steps.states.get(k)
            if i < index and state != "problem":
                self.steps.set_state(k, "done")
            elif i == index:
                self.steps.set_state(k, "current")
        self.progress["value"] = round(100 * index / (len(keys) - 1))
        if status:
            self.status.configure(text=status, fg=INK)
            self.status_hint.configure(text=hint)

    def _on_step(self, description: str):
        low = description.lower()
        key = next((k for words, k in STEP_FOR if words in low), None)
        if key:
            self._advance_to(key, description[0].upper() + description[1:] + "…")

    def _update_count(self):
        if self.batch is not None:
            self._refresh_batch_header()
            return
        items = review.items()
        to_check = review.checks_count()
        notes = len(items) - to_check
        if to_check:
            self.count_badge.configure(text=f"{to_check} to check", bg=GOLD_SOFT)
        elif notes:
            self.count_badge.configure(text=f"{notes} note{'s' if notes > 1 else ''}", bg=SUBTLE)
        if items:
            self.count_badge.pack(side="right")
        else:
            self.count_badge.pack_forget()

    def _show_signin(self, browser_name: str):
        self._show_banner(
            f"Sign in to Sijilat with your eKey in the {browser_name} window that just opened. "
            f"When you can see the Sijilat home or E-Services page, press '{messages.SIGNED_IN_BUTTON}'.",
            messages.SIGNED_IN_BUTTON, "Waiting for you to sign in to Sijilat")

    def _show_banner(self, text: str, button: str, status: str):
        """The gold banner that waits for the person: signing in, or a batch paused (signed out, offline)."""
        self.signin_text.configure(text=text)
        self.login_btn.configure(text=button + "  →", state="normal")
        self.signin.pack(fill="x", pady=(self.theme.px(14), 0), after=self._progress_top)
        self.status.configure(text=status, fg=INK)
        self.status_hint.configure(text="")
        try:
            self.root.bell()
        except tk.TclError:
            pass

    def _hide_signin(self):
        self.signin.pack_forget()
        self.login_btn.configure(state="disabled", text=messages.SIGNED_IN_BUTTON + "  →")

    def _finished(self, doc_type: str):
        keys = [k for k, _ in self._steps_for(doc_type)]
        for k in keys:
            if self.steps.states.get(k) != "problem":
                self.steps.set_state(k, "done")
        self.progress["value"] = 100
        to_check = review.checks_count()
        self.status.configure(text="Ready for your review on Sijilat", fg=FOREST)
        self.status_hint.configure(
            text=(f"Check the {to_check} item{'s' if to_check != 1 else ''} on the checklist, " if to_check else
                  "Nothing was flagged. ") + "then look over Sijilat's review page and click SUBMIT there.")

    def _stopped(self, title: str, by_user: bool = False):
        key = self.steps.current()
        if key and not by_user:
            self.steps.set_state(key, "problem")
        elif key:
            self.steps.set_state(key, "pending")
        self.status.configure(text="Stopped" if by_user else title, fg=SAGE if by_user else RED)
        self.status_hint.configure(text=f"You stopped the run. Your browser window was left open; press "
                                        f"'{messages.START_BUTTON}' to carry on from the page Sijilat is showing."
                                   if by_user else
                                   "The message explains what to do next. Details are under 'Show technical "
                                   "details'.")

    # ------------------------------------------------------------------ technical details

    def toggle_log(self):
        """Shows or hides the technical details below the main panels, growing the window only as far as the
        screen allows (the panels give up the rest), and restoring the earlier size when hidden."""
        px = self.theme.px
        self._log_shown = not self._log_shown
        self.root.update_idletasks()
        w, h = self.root.winfo_width(), self.root.winfo_height()
        if self._log_shown:
            self._height_before_log = h
            self.log_panel.configure(height=self.log_height)
            self.log_panel.pack_propagate(False)
            self.log_panel.pack(fill="x", side="bottom")
            self.log_toggle.configure(text="Hide technical details  ▴")
            room = self.root.winfo_screenheight() - self.root.winfo_rooty() - px(60)
            self.root.geometry(f"{w}x{max(h, min(h + self.log_height, room))}")
            self.log_box.see(tk.END)
        else:
            self.log_panel.pack_forget()
            self.log_toggle.configure(text="Show technical details  ▾")
            self.root.geometry(f"{w}x{getattr(self, '_height_before_log', h)}")

    def copy_log(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.log_box.get("1.0", tk.END))

    def open_data_folder(self):
        try:
            os.startfile(appdirs_local.data_dir())  # noqa: S606 - opens Explorer on the app's own folder
        except OSError as e:
            print(f"[DETAIL] Could not open the data folder: {e}")

    # ------------------------------------------------------------------ actions

    def load_browser_choice(self) -> str:
        saved = load_setting(BROWSER_FILE)
        return saved if saved in browsers.ALL_BROWSERS else browsers.CHROME

    def chosen_year(self) -> str | None:
        """The year picked under Financial year, or None for 'Auto (from PDF)'."""
        year = self.year_override.get()
        return None if year == AUTO_YEAR else year

    def on_close(self):
        if self._batch_running and self.worker_thread and self.worker_thread.is_alive():
            if not messagebox.askokcancel(
                "Stop the batch and close?",
                "The app is filing a batch. If you close it now, it stops where it is.\n\n"
                "Where it got to is saved: next time, press 'Continue' to carry on. Reports already saved as "
                "drafts on Sijilat are not filed again.",
            ):
                return
            self.stop_event.set()
            self.login_confirmed.set()
        if browsers.firefox.is_open:
            if not messagebox.askokcancel(
                "Close Firefox too?",
                "Closing this app also closes the Firefox window it opened.\n"
                "If you still need to review or SUBMIT on Sijilat, press Cancel.",
            ):
                return
            if not browsers.firefox.busy:
                browsers.firefox.close()
        if not self._batch_running:
            self._forget_if_unstarted(self.batch)
        self.root.destroy()

    def browse_pdf(self):
        """Choose PDF…: one file is filed as before; several become a batch (each left as a draft on Sijilat)."""
        if str(self.browse_btn.cget("state")) == "disabled":
            return
        saved = load_setting(LAST_DIR_FILE)
        start_dir = saved if saved and os.path.isdir(saved) else None

        chosen = filedialog.askopenfilenames(
            initialdir=start_dir,
            title="Choose the audit report or postpone letter (choose several to file them one after another)",
            filetypes=[("PDF Files", "*.pdf")],
        )
        if isinstance(chosen, str):  # some Tk versions give one string
            chosen = self.root.tk.splitlist(chosen)
        paths = [os.path.abspath(p) for p in chosen or () if p]
        if paths:
            save_setting(LAST_DIR_FILE, os.path.dirname(paths[0]))
            self._choose_files(paths)

    def add_folder(self):
        """Add a folder…: every PDF directly in it (not in sub-folders), added to the documents not started yet."""
        if str(self.folder_btn.cget("state")) == "disabled":
            return
        saved = load_setting(LAST_DIR_FILE)
        folder = filedialog.askdirectory(
            initialdir=saved if saved and os.path.isdir(saved) else None, mustexist=True,
            title="Choose a folder of PDFs (files in its sub-folders are not included)")
        if not folder:
            return
        folder = os.path.abspath(folder)
        try:
            names = sorted(os.listdir(folder), key=str.lower)
        except OSError as e:
            messagebox.showerror("The folder could not be opened", f"The app could not open this folder:\n{folder}"
                                                                    f"\n\n{e.strerror or e}")
            return
        pdfs = [os.path.join(folder, n) for n in names
                if n.lower().endswith(".pdf") and os.path.isfile(os.path.join(folder, n))]
        if not pdfs:
            messagebox.showinfo("No PDFs in this folder", f"There are no PDF files directly in this folder:\n{folder}"
                                                          "\n\nFiles in its sub-folders are not included.")
            return
        save_setting(LAST_DIR_FILE, folder)
        earlier = self._chosen_paths()
        self._choose_files(earlier + [p for p in pdfs if os.path.normcase(p) not in
                                      {os.path.normcase(e) for e in earlier}])

    def _chosen_paths(self) -> list[str]:
        """The documents chosen so far that a new folder may be added to (none once a batch has started)."""
        if self.batch is not None:
            return [] if self._started(self.batch) else [j.pdf for j in self.batch.jobs]
        pdf = self.pdf_path.get()
        return [pdf] if pdf and os.path.isfile(pdf) else []

    def _choose_files(self, paths: list[str]):
        """One document: single-file mode, as before. More than one: a new batch."""
        if self.worker_thread and self.worker_thread.is_alive():
            return
        if len(paths) == 1:
            self._choose_single(paths[0])
            return
        self.root.configure(cursor="watch")
        self.root.update_idletasks()
        try:
            new = batch.Batch.new(paths)
        except OSError as e:
            print(f"[BATCH] Could not save the new batch: {e}")
            title, message = messages.explain(e)
            messagebox.showerror(title, message)
            return
        finally:
            self.root.configure(cursor="")
        if len(new.jobs) == 1:  # the same file chosen twice: nothing to batch
            self._forget_if_unstarted(new)
            self._choose_single(new.jobs[0].pdf)
            return
        if new.ignored:
            print("[BATCH] Left out: " + ", ".join(os.path.basename(p) for p in new.ignored))
        if self._offer_instead(new):
            return
        self._enter_batch_mode(new)

    def _unfinished_with(self, new: "batch.Batch") -> "tuple[batch.Batch, set[str]] | None":
        """
        An unfinished batch that already holds some of the documents just chosen, and which ones (by SHA-256): the
        batch on show (e.g. just stopped), the one offered at start-up, or any other unfinished batch saved.
        """
        mine = [b for b in (self.batch, self._offered) if b is not None]
        try:
            saved = batch.Batch.all_unfinished()
        except Exception as e:  # noqa: BLE001 - the question is a help; never stop the choice over it
            print(f"[BATCH] Could not look for unfinished batches: {e}")
            saved = []
        wanted = {j.sha256 for j in new.jobs}
        seen: set[str] = set()
        for b in mine + saved:
            b = next((m for m in mine if m.id == b.id), b)  # the batch the window already has, if it is that one
            if b.id == new.id or b.id in seen or b.discarded or not b.has_work():
                continue
            if b is not self._offered and not self._started(b):  # documents only chosen so far: nothing to carry on
                continue
            seen.add(b.id)
            shared = {j.sha256 for j in b.jobs} & wanted
            if shared:
                return b, shared
        return None

    def _offer_instead(self, new: "batch.Batch") -> bool:
        """
        The documents chosen are already in an unfinished batch (the one just stopped, the one offered at start-up,
        or another saved one): continuing that batch carries on its part-filled drafts, while a new batch would
        find them on Sijilat and set them aside. True if the person chose the unfinished batch (shown, not started).
        """
        found = self._unfinished_with(new)
        if found is None:
            return False
        old, shared = found
        if not messagebox.askyesno(
                "Continue the unfinished batch?",
                f"{self._plural(len(shared), 'of these documents is', 'of these documents are')} in the batch you "
                "started earlier, which is not finished.\n\nContinue that batch instead? It carries on where it "
                "stopped, and reports already saved as drafts are not filed again.\n\n"
                "Choose No to start a new batch with the documents you chose.", icon="question"):
            return False
        self._forget_if_unstarted(new)
        self._enter_batch_mode(old)
        return True

    def _choose_single(self, abs_path: str):
        self._leave_batch_mode()
        self.pdf_path.set(abs_path)
        self._hide_resume_bar()
        kind = DOC_POSTPONE_LETTER if looks_like_postpone_letter(abs_path) else DOC_ANNUAL_REPORT
        self.doc_type.set(kind)
        looks = f"Looks like: {DOC_LABELS[kind].lower()}   ·   "
        self._set_file_text(os.path.basename(abs_path), looks + os.path.dirname(abs_path), keep=len(looks))
        if not self.worker_thread or not self.worker_thread.is_alive():
            self._show_idle()
            self.status_hint.configure(text=f"Press '{messages.START_BUTTON}' when ready.")

    def confirm_login(self):
        self.login_btn.configure(state="disabled")
        self._hide_signin()
        self.login_confirmed.set()

    def ask_user(self, title: str, message: str) -> bool:
        """Yes/No dialog requested by the worker thread; the dialog itself runs on the GUI thread."""
        answered = threading.Event()
        reply = {"ok": False}

        def show():
            try:
                reply["ok"] = messagebox.askyesno(title, f"{message}\n\nContinue?", default="no", icon="warning")
            finally:
                answered.set()

        self.root.after(0, show)
        while not answered.wait(0.2):
            self.check_cancelled()
        self.check_cancelled()
        return reply["ok"]

    def terminate_worker(self):
        """
        Stop: the run ends at the next step of the app's own code (usually within a second or two; at most when
        Sijilat answers the current click). The window is freed for a new run even if Sijilat never answers.
        """
        self.term_btn.configure(state="disabled")
        self.stop_event.set()
        self.login_confirmed.set()
        self._hide_signin()
        self.status.configure(text="Stopping…", fg=SAGE)
        self.status_hint.configure(text="The app stops as soon as Sijilat finishes the current step."
                                   + (" Reports already saved as drafts are kept." if self.batch is not None else ""))
        print("\n[STOPPED] Stopping at your request...")
        token = self._run_token
        self.root.after(STOP_GRACE_MS, lambda: self._stop_overdue(token))

    def _stop_overdue(self, token: int):
        """The run has not wound down (Sijilat did not answer): free the window so a new run can start."""
        if token != self._run_token or not (self.worker_thread and self.worker_thread.is_alive()):
            return
        print("[STOPPED] The stopped run is still waiting for Sijilat and will close in the background. "
              "You can start again now.")
        self._run_token += 1  # the old run can no longer change the window
        if self.batch is not None:
            self._batch_running = False
            self._show_batch_stopped()
        else:
            self._stopped("Stopped", True)
        self._reset_buttons()

    def check_cancelled(self):
        stop = getattr(self._this_run, "stop", None) or self.stop_event
        if stop.is_set():
            raise AutomationTerminated()

    def _ui_for(self, token: int, fn, *args):
        """Like _ui, but only while the window is still showing that run."""
        self._ui(lambda: fn(*args) if token == self._run_token else None)

    def ensure_browser_ready(self):
        """Makes sure the chosen browser's automation window is open; a new window waits for staff eKey login."""
        self.check_cancelled()
        self._ui(self._advance_to, "signin", "Opening Sijilat…")
        name = browsers.selected
        if name == browsers.FIREFOX:
            if not browsers.firefox.ensure_open():
                return
        else:
            if browsers.is_debug_running(name):
                return
            self.check_cancelled()
            browsers.launch_chromium(name)
        self.check_cancelled()

        print(f"\n[ACTION] Sign in to Sijilat with eKey in the {name} window that just opened, "
              f"then press '{messages.SIGNED_IN_BUTTON}'.")
        self.login_confirmed.clear()
        self._ui(self._show_signin, BROWSER_LABELS.get(name, name))
        run = runlog.current()
        with run.stage("browser_login_wait") if run else contextlib.nullcontext():
            self.login_confirmed.wait()
        self._ui(self._hide_signin)
        self.check_cancelled()

    def run_in_browser(self, step):
        """Runs a Sijilat step on the thread the chosen browser needs."""
        self.ensure_browser_ready()
        self.check_cancelled()
        if browsers.selected == browsers.FIREFOX:
            browsers.firefox.run(
                step,
                stop_event=getattr(self._this_run, "stop", None) or self.stop_event,
                cancel_in=OWN_MODULES,
                cancel_exc=AutomationTerminated,
            )
        else:
            step()

    def _set_inputs(self, state: str):
        for button in self.browser_buttons + self.doc_buttons:
            button.configure(state=state)
        # In a batch the year always comes from each document (the override once gave 2025 reports year 2026)
        self.year_box.configure(state="readonly" if state == "normal" and self.batch is None else "disabled")
        self.browse_btn.configure(state=state)
        self.folder_btn.configure(state=state)
        self.resume_btn.configure(state=state)

    def start_worker(self):
        if self.batch is not None:
            self.start_batch()
            return
        pdf = self.pdf_path.get()
        if not pdf or not os.path.isfile(pdf):
            messagebox.showwarning("Choose a PDF first",
                                   "Choose the signed audit report or the postpone / extension letter first.")
            return

        self.stop_event = threading.Event()  # each run has its own, so stopping an old run never stops a new one
        self.login_confirmed.clear()
        self._run_token += 1
        browsers.selected = self.browser_name.get()
        save_setting(BROWSER_FILE, browsers.selected)
        self._set_inputs("disabled")
        self.run_btn.configure(state="disabled")
        self.term_btn.configure(state="normal")
        self.checklist_btn.pack_forget()
        doc_type = self.doc_type.get()
        self._doc_running = doc_type
        self.steps.set_steps(self._steps_for(doc_type))
        self.progress["value"] = 0
        self.worker_thread = threading.Thread(target=self.run_pipeline, args=(pdf, doc_type), daemon=True)
        self.worker_thread.start()

    def run_postpone_pipeline(self, pdf: str):
        """Postpone/Extension letter: parsed locally (no Gemini), then filed up to the review page."""
        # The Financial year also helps reading: it is used when the letter does not state the year clearly
        chosen_year = self.chosen_year()
        letter = extract_postpone_letter(pdf, year_hint=chosen_year)

        if chosen_year and letter.financial_year != chosen_year:
            print(f"[YEAR] Using the year chosen in the app ({chosen_year}) instead of {letter.financial_year}")
            letter.financial_year = chosen_year

        self.check_cancelled()
        run = runlog.current()
        with run.stage("browser") if run else contextlib.nullcontext():
            self.run_in_browser(lambda: browser_auto.run_sijilat_postpone(letter, pdf))

    def run_pipeline(self, pdf: str, doc_type: str = DOC_ANNUAL_REPORT):
        token = self._run_token
        stop = self.stop_event
        self._this_run.stop = stop
        previous_trace = sys.gettrace()
        sys.settrace(browsers.cancel_tracer(stop, OWN_MODULES, AutomationTerminated))
        try:
            self._run_pipeline(pdf, doc_type, token, stop)
        except AutomationTerminated:
            pass  # a stop that landed after the run's own handling; already shown
        finally:
            sys.settrace(previous_trace)
            self._this_run.stop = None
            self._ui_for(token, self._reset_buttons)  # always, so Start is never left greyed out

    def _run_pipeline(self, pdf: str, doc_type: str, token: int, stop: threading.Event):
        self._doc_running = doc_type
        kind = "postpone_letter" if doc_type == DOC_POSTPONE_LETTER else "annual_report"
        run = runlog.Run.start(kind, pdf)
        review.reset()
        self._ui(self._update_count)
        messages.step("reading the document")
        outcome, error = "error", None
        try:
            print(f"=== Processing ({doc_type}): {os.path.basename(pdf)} ===")
            self.check_cancelled()
            if doc_type == DOC_POSTPONE_LETTER:
                self.run_postpone_pipeline(pdf)
            else:
                messages.step("reading the audit report")
                with run.stage("extract"):
                    submission_data = extract_sijilat_data(pdf)
                run.event("extracted", company=submission_data.company_name, cr=submission_data.cr_number,
                          year=submission_data.financial_year, opinion=submission_data.auditor_opinion)

                chosen_year = self.chosen_year()
                if chosen_year:
                    print(f"[YEAR] Using the year chosen in the app ({chosen_year}) instead of "
                          f"{submission_data.financial_year}")
                    submission_data.financial_year = chosen_year

                self.check_cancelled()
                messages.step("checking the figures against the report")
                with run.stage("checks"):
                    checks.run(submission_data, pdf)

                self.check_cancelled()
                with run.stage("browser"):
                    self.run_in_browser(lambda: browser_auto.run_sijilat_draft(submission_data, pdf))
            outcome = "ready_for_review"
            saved = review.save()
            self._ui_for(token, self._finished, doc_type)
            self._ui_for(token, self.show_checklist, doc_type, saved)

        except AutomationTerminated:
            outcome = "stopped_by_user"
            print(f"[STOPPED] Stopped at your request. Your {browsers.selected} window was left open; press "
                  f"'{messages.START_BUTTON}' to continue from the page Sijilat is showing.\n")
            self._ui_for(token, self._stopped, "Stopped", True)
        except Exception as e:
            if stop.is_set():
                outcome = "stopped_by_user"
                print("[STOPPED] Stopped at your request.\n")
                self._ui_for(token, self._stopped, "Stopped", True)
            else:
                error = type(e).__name__ + ": " + str(e)[:300]
                title, message = messages.explain(e)
                print(f"\n[STOPPED] {title}\n[DETAIL] {type(e).__name__}: {e}\n")
                self._ui_for(token, self._stopped, title)
                if review.items():
                    # One window: why it stopped and the lines to correct (the stop often refers to them)
                    saved = review.save()
                    print("Things noted before it stopped (check these too):\n" + review.as_text() + "\n")
                    self._ui_for(token, lambda t=title, m=message, s=saved:
                                 self.show_checklist(doc_type, s, stopped=(t, m)))
                else:
                    self._ui_for(token, lambda t=title, m=message: messagebox.showerror(t, m))
        finally:
            run.finish(outcome, error)

    # ------------------------------------------------------------------ batch mode: choosing and showing

    @staticmethod
    def _started(b: "batch.Batch | None") -> bool:
        """True once any report of the batch was worked on (so its file must be kept for 'Continue')."""
        return b is not None and any(
            j.run_ids or j.draft_started or j.steps_done or j.status not in (batch.QUEUED, batch.SKIPPED)
            for j in b.jobs)

    def _forget_if_unstarted(self, b: "batch.Batch | None"):
        """A batch chosen but never started is not worth a 'Continue last batch' offer later: its file goes."""
        if b is None or self._started(b) or b is self._offered:
            return
        try:
            os.remove(b.path)
        except OSError:
            try:
                b.discard()
            except OSError as e:
                print(f"[BATCH] Could not forget the unused batch {b.id}: {e}")

    def _enter_batch_mode(self, b: "batch.Batch"):
        """Shows a batch: its summary on the left (year option off), its list of documents on the right."""
        px = self.theme.px
        if self.batch is not b:
            self._forget_if_unstarted(self.batch)
        self.batch = b
        self.pdf_path.set("")
        self._live_step.clear()
        self._live_checks.clear()
        self._pause_reason.clear()
        self._summary_path = None
        self._last_checklist = None
        self.doc_row.pack_forget()
        self.doc_batch_note.pack(fill="x")
        self.year_note.pack(side="left", padx=(px(12), 0), pady=(px(4), 0))
        self.year_box.configure(state="disabled")
        self.checklist_btn.pack_forget()
        self.steps.pack_forget()
        self.progress_label.pack(fill="x", after=self.progress)
        self.queue.pack(fill="both", expand=True, pady=(px(12), 0), after=self.progress_label)
        if self._offered is b:
            self._offered = None
        self._hide_resume_bar()
        self._refresh_queue(rebuild=True)
        self._show_batch_idle()

    def _leave_batch_mode(self):
        """Back to single-file mode (one document chosen)."""
        if self.batch is None:
            return
        self._forget_if_unstarted(self.batch)
        self.batch = None
        self._summary_path = None
        self.doc_batch_note.pack_forget()
        self.doc_row.pack(fill="x")
        self.year_note.pack_forget()
        if not (self.worker_thread and self.worker_thread.is_alive()):
            self.year_box.configure(state="readonly")
        self.queue.pack_forget()
        self.progress_label.pack_forget()
        self.summary_btn.pack_forget()
        self.count_badge.pack_forget()
        self.steps.pack(fill="both", expand=True)
        self._set_file_text("No file chosen yet", "One PDF, or several to file a batch")
        self._show_idle()

    @staticmethod
    def _title(job: "batch.Job") -> str:
        """The company once the report is read, else its file name without '.pdf'."""
        return job.company or os.path.splitext(job.name)[0]

    @staticmethod
    def _plural(n: int, one: str, many: str | None = None) -> str:
        return f"{n} {one if n == 1 else (many or one + 's')}"

    @staticmethod
    def _drafts(n: int) -> str:
        """'a draft' or 'drafts', for '1 report saved as a draft' / '2 reports saved as drafts'."""
        return "a draft" if n == 1 else "drafts"

    def _batch_line(self, c: dict, short: bool = False) -> str:
        """'12 documents: 9 annual reports, 2 letters, 1 not recognised' (short: '12 documents')"""
        if short:
            return self._plural(c["total"], "document")
        parts = [self._plural(c["annual_report"], "annual report")] if c["annual_report"] else []
        if c["postpone_letter"]:
            parts.append(self._plural(c["postpone_letter"], "letter"))
        if c["unknown"]:
            parts.append(f"{c['unknown']} not recognised")
        return f"{self._plural(c['total'], 'document')}: " + ", ".join(parts)

    def _batch_hint(self, b: "batch.Batch") -> str:
        """'7 annual reports, 1 letter, 1 not recognised  ·  from Client reports 2025'"""
        c = b.counts()
        parts = [self._plural(c["annual_report"], "annual report")] if c["annual_report"] else []
        if c["postpone_letter"]:
            parts.append(self._plural(c["postpone_letter"], "letter"))
        if c["unknown"]:
            parts.append(f"{c['unknown']} not recognised")
        folders = sorted({os.path.dirname(j.pdf) for j in b.jobs})
        where = (f"from {os.path.basename(folders[0]) or folders[0]}" if len(folders) == 1
                 else f"from {len(folders)} folders")
        hint = ", ".join(parts) + "   ·   " + where
        if b.ignored:
            hint += f"   ·   {len(b.ignored)} left out (the same file twice, or could not be opened)"
        return hint

    def _show_batch_idle(self):
        b = self.batch
        c = b.counts()
        self._set_file_text(self._batch_line(c, short=True), self._batch_hint(b))
        todo = [j for j in b.unfinished() if j.kind != batch.UNKNOWN]
        if not c["to_file"]:
            self.status.configure(text="None of these documents was recognised", fg=INK)
            self.status_hint.configure(text="Click a document's type in the list to choose it, or choose other "
                                            "files.")
        elif not self._started(b):
            self.status.configure(text=f"{self._plural(c['to_file'], 'document')} ready to file", fg=INK)
            self.status_hint.configure(
                text=f"Press '{messages.START_BUTTON}'. Each one is filled in on Sijilat and left there as a draft "
                     "for you to check and submit. Click a document to see its notes.")
        elif todo:
            self.status.configure(text="Ready to carry on", fg=INK)
            self.status_hint.configure(
                text=f"{self._plural(len(todo), 'report')} still to file. Press '{messages.START_BUTTON}' to carry "
                     "on; reports already saved as drafts are not filed again.")
        else:
            self.status.configure(text="Batch finished", fg=FOREST)
            self.status_hint.configure(text="Every report has an outcome. Open 'Batch summary' for the notes.")
        self._refresh_batch_header()

    def _job_counts(self, job: "batch.Job") -> tuple[int, int]:
        """(to check, all items) for a report: the larger of what is saved and what was noted just now."""
        live = self._live_checks.get(job.id, (0, 0))
        return max(job.checks_count(), live[0]), max(len(job.items), live[1])

    def _can_change_kind(self, job: "batch.Job") -> bool:
        return (not self._batch_running and not (self.worker_thread and self.worker_thread.is_alive())
                and not job.draft_started and not job.steps_done
                and job.status in (batch.QUEUED, batch.SKIPPED, batch.ERROR, batch.NEEDS_ATTENTION))

    def _row_info(self, job: "batch.Job", number: int) -> dict:
        mark = BATCH_MARKS.get(job.status, "queued")
        current = self._batch_running and job.status == batch.FILING
        if current:
            mark = "current"
        live = self._live_step.get(job.id) if self._batch_running and job.status in (
            batch.READING, batch.FILING) else None
        if job.status == batch.PAUSED:
            line = PAUSE_TEXTS[self._pause_reason.get(job.id, "signed_out")][0] + " - waiting for you"
        elif live:
            line = live[0].upper() + live[1:] + "…"
        elif job.status == batch.DRAFTED:
            line = "Saved as a draft on Sijilat"
        else:
            line = job.note or job.status_label
        checks, total = self._job_counts(job)
        notes = total - checks
        badge, badge_kind = "", "note"
        if checks:
            badge, badge_kind = f"{checks} to check", "check"
        elif notes:
            badge = self._plural(notes, "note")
        if job.status in (batch.ERROR, batch.NEEDS_ATTENTION) and len(line) > 90:
            line = line[:89].rstrip() + "…"  # the full message is one click away
        return {"key": job.id, "title": f"{number}.  {self._title(job)}",
                "kind": KIND_SHORT.get(job.kind, job.kind_label),
                "line": line, "line_fg": {batch.ERROR: RED, batch.NEEDS_ATTENTION: GOLD_TEXT}.get(job.status, SAGE),
                "mark": mark, "badge": badge, "badge_kind": badge_kind, "highlight": current,
                "kind_changeable": self._can_change_kind(job)}

    def _refresh_queue(self, rebuild: bool = False):
        b = self.batch
        if b is None:
            return
        infos = [self._row_info(j, n) for n, j in enumerate(b.jobs, 1)]
        if rebuild or [i["key"] for i in infos] != list(self.queue.rows):
            self.queue.set_rows(infos)
        else:
            for info in infos:
                self.queue.set_row(info)
        self._refresh_batch_header()

    def _refresh_row(self, job: "batch.Job"):
        if self.batch is None or job not in self.batch.jobs:
            return
        self.queue.set_row(self._row_info(job, self.batch.jobs.index(job) + 1))

    def _refresh_batch_header(self):
        """Progress bar ('5 of 12 saved as drafts'), the '7 to check' badge and, while running, the status line."""
        b = self.batch
        if b is None:
            return
        c = b.counts()
        to_file = c["to_file"]
        self.progress["value"] = round(100 * c["drafted"] / to_file) if to_file else 0
        parts = [f"{c['drafted']} of {to_file} saved as drafts"]
        if c[batch.NEEDS_ATTENTION]:
            parts.append(f"{c[batch.NEEDS_ATTENTION]} need{'s' if c[batch.NEEDS_ATTENTION] == 1 else ''} attention")
        if c[batch.ERROR]:
            parts.append(self._plural(c[batch.ERROR], "error"))
        self.progress_label.configure(text="    ·    ".join(parts))
        self._set_file_text(self._batch_line(c, short=True), self._batch_hint(b))
        checks = sum(self._job_counts(j)[0] for j in b.jobs)
        if checks:
            self.count_badge.configure(text=f"{checks} to check", bg=GOLD_SOFT)
            self.count_badge.pack(side="right")
        else:
            self.count_badge.pack_forget()
        has_outcome = any(j.status in (batch.DRAFTED, batch.NEEDS_ATTENTION, batch.ERROR) for j in b.jobs)
        if has_outcome or self._summary_path:
            if not self.summary_btn.winfo_ismapped():
                self.summary_btn.pack(side="right", padx=(0, self.theme.px(8)))
        else:
            self.summary_btn.pack_forget()
        if self._batch_running and not self.signin.winfo_ismapped():
            self._show_running_status()

    def _show_running_status(self):
        b = self.batch
        current = next((j for j in b.jobs if j.status in (batch.FILING, batch.PAUSED)), None)
        if current is not None:
            live = self._live_step.get(current.id)
            fileable = [j for j in b.jobs if j.kind != batch.UNKNOWN]  # as the '1 of 8 saved as drafts' line
            number = fileable.index(current) + 1 if current in fileable else b.jobs.index(current) + 1
            self.status.configure(text=f"Filing {number} of {len(fileable)}:  {self._title(current)}",
                                  fg=INK)
            self.status_hint.configure(text=(live[0].upper() + live[1:] + "…") if live else
                                       "Filling it in on Sijilat…")
            return
        reading = next((j for j in b.jobs if j.status == batch.READING), None)
        if reading is not None:
            self.status.configure(text="Reading the documents…", fg=INK)
            self.status_hint.configure(text=f"Now reading: {self._title(reading)}. Filing starts as soon as the "
                                            "first one is read.")

    def _on_job_changed(self, job: "batch.Job"):
        """A report's status changed (from a work thread, via ui_theme.post)."""
        if self.batch is None or job not in self.batch.jobs:
            return  # an update from a batch no longer shown
        if job.status not in (batch.READING, batch.FILING, batch.PAUSED):
            self._live_step.pop(job.id, None)
        self._refresh_row(job)
        self._refresh_batch_header()
        if self._batch_running and job.status == batch.FILING:
            self.queue.show(job.id)

    def _on_batch_step(self, tag: str, description: str):
        """What the app is doing on one report right now: shown in that report's row (and the status line)."""
        b = self.batch
        job = b.job(tag) if b is not None else None
        if job is None:
            return
        self._live_step[tag] = description
        self._refresh_row(job)
        if self._batch_running and not self.signin.winfo_ismapped():
            self._show_running_status()

    def _on_batch_item(self, tag: str, counts: tuple[int, int]):
        b = self.batch
        job = b.job(tag) if b is not None else None
        if job is None:
            return
        self._live_checks[tag] = counts
        self._refresh_row(job)
        self._refresh_batch_header()

    def _choose_kind(self, job_id: str, widget: tk.Misc):
        """Clicking a document's type in the list: a small menu to change it (before it is started on Sijilat)."""
        job = self.batch.job(job_id) if self.batch is not None else None
        if job is None or not self._can_change_kind(job):
            return
        f = self.theme.fonts
        menu = tk.Menu(self.root, tearoff=0, bg=CARD, fg=INK, activebackground=FOREST, activeforeground=CREAM,
                       font=f["body"], bd=0, relief="flat")
        chosen = tk.StringVar(master=menu, value=job.kind)
        for kind, text in KIND_CHOICES:
            menu.add_radiobutton(label=text, value=kind, variable=chosen,
                                 command=lambda k=kind: self._set_kind(job_id, k))
        try:
            menu.tk_popup(widget.winfo_rootx(), widget.winfo_rooty() + widget.winfo_height())
        finally:
            menu.grab_release()

    def _set_kind(self, job_id: str, kind: str):
        try:
            changed = self.batch.set_kind(job_id, kind)
        except OSError as e:
            messagebox.showerror(*messages.explain(e))
            return
        if not changed:
            messagebox.showinfo("The type cannot be changed now",
                                "The app has already started this document on Sijilat, so its type cannot be "
                                "changed. Finish or delete its draft on Sijilat, then start a new batch with it.")
        self._refresh_queue()
        if not self._batch_running:
            self._show_batch_idle()

    # ------------------------------------------------------------------ batch mode: continue last batch

    def _offer_last_batch(self):
        """At start-up: a batch left unfinished (Stop, closed window, crash) is offered with Continue / Discard."""
        try:
            b = batch.Batch.latest_unfinished()
        except Exception as e:  # noqa: BLE001 - an unreadable batch file must never stop the app from opening
            print(f"[BATCH] Could not look for an unfinished batch: {e}")
            return
        if b is None:
            return
        self._offered = b
        c = b.counts()
        left = len([j for j in b.unfinished() if j.kind != batch.UNKNOWN])
        try:
            when = datetime.datetime.fromisoformat(b.created_at).strftime("%d %b %Y, %H:%M").lstrip("0")
        except ValueError:
            when = b.created_at[:16]
        # done + still to file = the reports to file, so an error to retry is not counted as both
        self.resume_title.configure(text=f"Continue last batch ({c['to_file'] - left} of {c['to_file']} done)")
        self.resume_text.configure(
            text=f"Started {when}  ·  {left} still to file. Reports already saved as drafts on Sijilat are not "
                 "filed again.")
        self.resume_bar.pack(fill="x", pady=(self.theme.px(14), 0), after=self._progress_top)
        self._resume_shown = True
        self._sync_idle_steps()

    def _hide_resume_bar(self):
        """The offer goes once the person chooses other documents or starts; it comes back at the next start-up."""
        self.resume_bar.pack_forget()
        self._resume_shown = False
        self._sync_idle_steps()

    def _sync_idle_steps(self):
        """Nothing chosen yet and the offer showing: the offer takes the place of the (empty) step list."""
        if self.batch is not None:
            return
        if self._resume_shown and not self.pdf_path.get():
            self.steps.pack_forget()
        elif not self.steps.winfo_manager():
            self.steps.pack(fill="both", expand=True)

    def continue_last_batch(self):
        b = self._offered
        if b is None or (self.worker_thread and self.worker_thread.is_alive()):
            return
        self._enter_batch_mode(b)
        self.start_batch()

    def discard_last_batch(self):
        b = self._offered
        if b is None:
            return
        if not messagebox.askyesno(
                "Forget the last batch?",
                "The app will forget its list of this batch, so it is not offered again.\n\n"
                "Drafts already saved on Sijilat stay there: nothing on Sijilat is deleted. You can still open "
                "them from Sijilat's Annual Report page.\n\nForget the batch?", icon="question"):
            return
        try:
            b.discard()
        except OSError as e:
            messagebox.showerror(*messages.explain(e))
            return
        self._offered = None
        self._hide_resume_bar()

    # ------------------------------------------------------------------ batch mode: running

    def start_batch(self):
        """Start, or continue after Stop: reports already saved as drafts are never filed again."""
        b = self.batch
        if self.worker_thread and self.worker_thread.is_alive():
            messagebox.showinfo("Still finishing the last step",
                                "The app is still waiting for Sijilat to finish the last step of the stopped run. "
                                f"Wait a few seconds, then press '{messages.START_BUTTON}' again.\n\n"
                                "If this keeps happening, close the app and open it again: the batch is saved.")
            return
        if self.runner is not None and self.runner.reading():
            # After Stop the last run may still be reading a report (Gemini answers in its own time): a second
            # reading of the same report at once would duplicate the work and its notes
            messagebox.showinfo("Still finishing the last reading",
                                "The app is still finishing the reading of a report from the stopped run. Wait a "
                                f"few seconds, then press '{messages.START_BUTTON}' again.\n\n"
                                "If this keeps happening, close the app and open it again: the batch is saved.")
            return
        todo = [j for j in b.unfinished() if j.kind != batch.UNKNOWN]
        if not todo:
            if not b.counts()["to_file"]:
                messagebox.showinfo("Nothing to file",
                                    "None of these documents was recognised as an annual report or a postpone "
                                    "letter. Click a document's type in the list to choose it, or choose other "
                                    "files.")
            else:
                messagebox.showinfo("Nothing left to file",
                                    "Every report in this batch already has an outcome (see the batch summary). "
                                    "To file other documents, choose them with 'Choose PDF…'.")
                self.show_batch_summary(self._summary_path)
            return
        self.stop_event = threading.Event()
        self.login_confirmed.clear()
        self._run_token += 1
        browsers.selected = self.browser_name.get()
        save_setting(BROWSER_FILE, browsers.selected)
        self._batch_running = True
        self._pause_reason.clear()
        self._live_step.clear()
        self._set_inputs("disabled")
        self.run_btn.configure(state="disabled")
        self.term_btn.configure(state="normal")
        self._hide_resume_bar()
        self.status.configure(text="Starting the batch…", fg=INK)
        self.status_hint.configure(text="")
        self._refresh_queue()
        self.worker_thread = threading.Thread(target=self.run_batch, args=(b,), daemon=True, name="batch-filing")
        self.worker_thread.start()

    def run_batch(self, b: "batch.Batch"):
        """The batch's work thread. Stop works as in single-file mode (cancel tracer on the app's own code)."""
        token = self._run_token
        stop = self.stop_event
        self._this_run.stop = stop
        previous_trace = sys.gettrace()
        sys.settrace(browsers.cancel_tracer(stop, OWN_MODULES, AutomationTerminated))
        outcome = "error"
        try:
            outcome = self._run_batch(b, stop)
        except AutomationTerminated:
            outcome = "stopped"  # a stop that landed after the run's own handling
        finally:
            sys.settrace(previous_trace)
            self._this_run.stop = None
        try:
            self._batch_ended(b, token, outcome)
        except AutomationTerminated:
            pass

    def _run_batch(self, b: "batch.Batch", stop: threading.Event) -> str:
        # The reading thread gets the Stop tracer too, so Stop ends a reading at the app's next own line
        runner = batch.Runner(b, self._batch_read, self._batch_file, self._job_changed, stop, self._batch_pause,
                              stop_exc=AutomationTerminated, reader_init=lambda: sys.settrace(
                                  browsers.cancel_tracer(stop, OWN_MODULES, AutomationTerminated)))
        self.runner = runner
        print(f"=== Batch: {self._batch_line(b.counts())} ===")
        try:
            runner.run()
            return "finished"
        except AutomationTerminated:
            print(f"[STOPPED] Stopped at your request. Where the batch got to is saved; press "
                  f"'{messages.START_BUTTON}' to carry on.\n")
            return "stopped"
        except Exception as e:  # noqa: BLE001 - a fault in the batch itself; each report's own errors never get here
            if stop.is_set():
                return "stopped"
            print(f"\n[ERROR] The batch stopped unexpectedly.\n[DETAIL] {type(e).__name__}: {e}\n")
            return "error"

    def _batch_ended(self, b: "batch.Batch", token: int, outcome: str):
        """Saves the combined notes (and each report's checklist), then shows them."""
        path = None
        try:
            path = b.save_summary()
            print(f"[BATCH] Summary saved: {path}")
        except OSError as e:
            print(f"[BATCH] Could not save the batch summary: {e}")
        self._ui_for(token, self._show_batch_end, b, outcome, path)
        self._ui_for(token, self._reset_buttons)

    def _batch_read(self, job: "batch.Job"):
        """
        Reads one report on the batch's reading thread. The year always comes from the document (no override),
        and the figure checks run here, so their notes go to this report's own checklist.
        """
        if job.kind == batch.POSTPONE_LETTER:
            messages.step("reading the letter")
            try:
                return extract_postpone_letter(job.pdf, year_hint=None)
            except messages.UserMessage as e:
                if str(e) == postpone_letter.NO_YEAR_MESSAGE:
                    raise messages.UserMessage(BATCH_NO_YEAR) from None
                raise
        messages.step("reading the audit report")
        data = extract_sijilat_data(job.pdf)
        messages.step("checking the figures against the report")
        checks.run(data, job.pdf)
        return data

    def _batch_file(self, job: "batch.Job", data, hooks):
        """
        Files one report up to Sijilat's review page and leaves it as a draft. Always this report's own PDF
        (job.pdf) and its own data: the upload can never pick up another file of the batch.
        """
        filing_hooks = hooks.to(browser_auto.FilingHooks)
        pdf = job.pdf
        if job.kind == batch.POSTPONE_LETTER:
            def step():
                browser_auto.run_sijilat_postpone(data, pdf, hooks=filing_hooks)
        else:
            def step():
                browser_auto.run_sijilat_draft(data, pdf, hooks=filing_hooks)
        # wrap: on Firefox the step runs on another thread; it keeps this report's checklist, run and step
        self.run_in_browser(context.wrap(step))

    def _batch_pause(self, job: "batch.Job", error: BaseException) -> bool:
        """Signed out, window closed or offline: the batch waits for the person, then carries on with the same
        report. Stop (or closing the app) ends the wait."""
        reason = batch.pause_reason(error) or "signed_out"
        self._pause_reason[job.id] = reason
        title, text, button = PAUSE_TEXTS[reason]
        browser = BROWSER_LABELS.get(browsers.selected, browsers.selected)
        print(f"\n[ACTION] {title}. The batch is paused; press '{button}' to carry on.")
        self.login_confirmed.clear()
        self._ui(self._refresh_row, job)
        self._ui(self._show_banner, text.format(label=self._title(job), browser=browser), button, f"Paused: {title}")
        while not self.login_confirmed.wait(0.2):
            self.check_cancelled()
        self._ui(self._hide_signin)
        self.check_cancelled()
        self._pause_reason.pop(job.id, None)
        return True

    def _show_batch_end(self, b: "batch.Batch", outcome: str, path: str | None):
        if b is not self.batch:
            return
        self._batch_running = False
        self._summary_path = path
        self._hide_signin()
        self._refresh_queue()
        c = b.counts()
        if outcome == "stopped":
            self._show_batch_stopped()
        elif outcome == "error":
            self.status.configure(text="The batch stopped unexpectedly", fg=RED)
            self.status_hint.configure(text=f"Where it got to is saved. Press '{messages.START_BUTTON}' to carry on. "
                                            "Details are under 'Show technical details'.")
        else:
            needs = c[batch.NEEDS_ATTENTION] + c[batch.ERROR]
            self.status.configure(text="Batch finished" if not needs else "Batch finished - some reports need you",
                                  fg=FOREST if not needs else INK)
            hint = f"{self._plural(c['drafted'], 'report')} saved as {self._drafts(c['drafted'])} on Sijilat. "
            if needs:
                hint += f"{self._plural(needs, 'report')} could not be filed: see the batch summary. "
            hint += "Check each draft against its notes, then submit it on Sijilat."
            self.status_hint.configure(text=hint)
        self.show_batch_summary(path)

    def _show_batch_stopped(self):
        b = self.batch
        current = next((j for j in b.jobs if j.status in (batch.FILING, batch.PAUSED)), None)
        self.status.configure(text="Stopped", fg=SAGE)
        where = (f"Press '{messages.START_BUTTON}' to carry on with {self._title(current)} from where it stopped. "
                 if current is not None else f"Press '{messages.START_BUTTON}' to carry on. ")
        self.status_hint.configure(text=where + "Reports already saved as drafts are not filed again.")

    # ------------------------------------------------------------------ batch mode: the notes

    def _job_rows(self, job: "batch.Job") -> list:
        """A report's checklist rows: the live checklist while it is being worked on, else what was saved."""
        collector = getattr(getattr(self, "runner", None), "_collectors", {}).get(job.id)
        rows = job.items
        if collector is not None and self._batch_running:
            try:
                rows = collector.to_list()
            except Exception:  # noqa: BLE001
                rows = job.items
        items = [review.Item(r[0], r[1]) for r in rows if r and len(r) >= 2]
        order = review.PAGE_ORDER
        return sorted(items, key=lambda i: order.index(i.page) if i.page in order else len(order))

    @staticmethod
    def _status_text(job: "batch.Job") -> str:
        if job.status == batch.DRAFTED:
            return batch.DRAFTED_NOTE
        if job.status == batch.ERROR and job.error_title:
            return f"Error: {job.error_title}"
        if job.status in (batch.NEEDS_ATTENTION, batch.SKIPPED, batch.QUEUED):
            return job.status_label
        return job.note or job.status_label

    @staticmethod
    def _facts(job: "batch.Job") -> str:
        facts = [f"CR {job.cr}" if job.cr else "", f"Year {job.year}" if job.year else "", job.kind_label, job.name]
        return "   ·   ".join(f for f in facts if f)

    def open_job_checklist(self, job_id: str):
        """Clicking a report in the list: its own checklist (and why it stopped, if it did)."""
        b = self.batch
        job = b.job(job_id) if b is not None else None
        if job is None:
            return
        number = b.jobs.index(job) + 1
        items = self._job_rows(job)
        checks = sum(1 for i in items if i.page != review.NOTE)
        heading = f"{number}.  {self._title(job)}"
        stopped, tone = None, "error"
        if job.status in (batch.ERROR, batch.NEEDS_ATTENTION) and job.error:
            stopped = (job.error_title or job.status_label, job.error)
            tone = "attention" if job.status == batch.NEEDS_ATTENTION else "error"
        if job.status == batch.DRAFTED:
            if checks:
                sub = (f"Saved as a draft on Sijilat. Before you submit it there, check "
                       f"{'this item' if checks == 1 else f'these {checks} items'}. Tick each one as you go.")
            elif items:
                sub = "Saved as a draft on Sijilat. Nothing needs correcting; for your information:"
            else:
                sub = "Saved as a draft on Sijilat. The app noted nothing to check."
        else:
            sub = self._status_text(job) + "." + (" What the app noted so far is below." if items else "")
        sub = self._facts(job) + "\n" + sub
        if not items and not stopped:
            messagebox.showinfo(heading, sub + ("" if job.status == batch.DRAFTED else
                                                "\n\nNothing has been noted for this report yet."))
            return
        doc_type = DOC_POSTPONE_LETTER if job.kind == batch.POSTPONE_LETTER else DOC_ANNUAL_REPORT
        self._open_checklist(doc_type, None, stopped, items, heading=heading, sub=sub, tone=tone)

    def open_batch_summary(self):
        """'Batch summary' button: saves the notes as they are now, then shows them."""
        if self.batch is None:
            return
        try:
            self._summary_path = self.batch.save_summary()
        except OSError as e:
            print(f"[BATCH] Could not save the batch summary: {e}")
        self.show_batch_summary(self._summary_path)

    def show_batch_summary(self, saved_path: str | None = None):
        """
        The 'Batch summary' window: every report with its status and its checklist, where the drafts are on
        Sijilat, and where the summary is saved.
        """
        b = self.batch
        if b is None:
            return
        px, t, f = self.theme.px, self.theme, self.theme.fonts
        old = getattr(self, "_summary_win", None)
        if old is not None:
            try:
                old.destroy()
            except tk.TclError:
                pass
        c = b.counts()
        win = tk.Toplevel(self.root)
        self._summary_win = win
        win.title("Batch summary")
        win.configure(bg=CREAM)
        win.geometry(f"{px(820)}x{px(720)}")
        win.minsize(px(600), px(460))
        win.transient(self.root)
        ui_theme.color_title_bar(win)
        ui_theme.set_window_icon(win)

        head = tk.Frame(win, bg=FOREST)
        head.pack(fill="x")
        t.label(head, "Batch summary", "title", fg=CREAM, anchor="w").pack(fill="x", padx=px(24), pady=(px(16), 0))
        parts = [f"{c['drafted']} saved as {self._drafts(c['drafted'])}"]
        if c[batch.NEEDS_ATTENTION]:
            n = c[batch.NEEDS_ATTENTION]
            parts.append(f"{n} need{'s' if n == 1 else ''} attention")
        if c[batch.ERROR]:
            parts.append(self._plural(c[batch.ERROR], "error"))
        if c[batch.SKIPPED]:
            parts.append(f"{c[batch.SKIPPED]} skipped")
        pending = sum(c[s] for s in batch.PENDING)
        if pending:
            parts.append(f"{pending} not filed yet")
        t.label(head, f"{self._plural(c['total'], 'document')}:  " + ",  ".join(parts) + ".", "body", fg=MIST,
                anchor="w", justify="left", fit=True).pack(fill="x", padx=px(24), pady=(px(4), px(16)))
        tk.Frame(win, bg=GOLD, height=max(2, px(3))).pack(fill="x")

        footer = tk.Frame(win, bg=CREAM)
        footer.pack(side="bottom", fill="x", padx=px(24), pady=px(16))
        ttk.Button(footer, text="Close", style="Primary.TButton", command=win.destroy).pack(side="right")
        if saved_path:
            ttk.Button(footer, text="Open folder", style="Secondary.TButton",
                       command=lambda: self._open_file(os.path.dirname(saved_path))).pack(side="right",
                                                                                         padx=(0, px(10)))
            ttk.Button(footer, text="Open saved copy", style="Secondary.TButton",
                       command=lambda: self._open_file(saved_path)).pack(side="right", padx=(0, px(10)))
        t.label(footer, "Nothing has been submitted. You submit each draft on Sijilat.", "small", fg=SAGE,
                anchor="w", justify="left", fit=True).pack(side="left", fill="x", expand=True, padx=(0, px(16)))
        if saved_path:
            where = tk.Frame(win, bg=CREAM)
            where.pack(side="bottom", fill="x", padx=px(24), pady=(px(10), 0))
            t.label(where, "This summary (and each report's checklist) is saved in:", "small", fg=SAGE,
                    anchor="w").pack(fill="x")
            path_box = tk.Text(where, height=1, wrap="char", font=f["small"], fg=SLATE, bg=CREAM, relief="flat",
                               highlightthickness=0, bd=0, cursor="xterm")
            path_box.insert("1.0", saved_path)
            path_box.configure(state="disabled")  # read-only but selectable
            path_box.pack(fill="x")
            win.update_idletasks()
            shown = path_box.count("1.0", "end", "displaylines")
            path_box.configure(height=max(1, min(int(shown[0]) if shown else 1, 3)))

        holder = t.card(win, fill="both", expand=True, padx=px(24), pady=(px(16), 0))
        area = ScrollArea(holder, bg=CARD)
        area.pack(fill="both", expand=True)
        content = area.content

        info = tk.Frame(content, bg=GOLD_SOFT)
        info.pack(fill="x", padx=px(20), pady=(px(18), px(4)))
        tk.Frame(info, bg=GOLD, width=px(4)).pack(side="left", fill="y")
        box = tk.Frame(info, bg=GOLD_SOFT)
        box.pack(side="left", fill="x", expand=True, padx=px(14), pady=px(10))
        t.label(box, "Where your drafts are", "body_bold", anchor="w").pack(fill="x")
        t.label(box, batch.WHERE_DRAFTS_ARE, "body", anchor="w", justify="left", fit=True).pack(fill="x")
        t.label(box, batch.OLD_DRAFTS_NOT_CHECKED, "body", anchor="w", justify="left", fit=True).pack(
            fill="x", pady=(self.theme.px(6), 0))
        if b.ignored:
            t.label(content, "Left out of the batch (the same file twice, or a file that could not be opened): "
                    + ", ".join(os.path.basename(p) for p in b.ignored), "small", fg=SAGE, anchor="w",
                    justify="left", fit=True).pack(fill="x", padx=px(20), pady=(px(8), 0))
        for number, job in enumerate(b.jobs, 1):
            self._summary_section(content, number, job)
        tk.Frame(content, bg=CARD, height=px(14)).pack()

    def _summary_section(self, parent: tk.Misc, number: int, job: "batch.Job"):
        """One report in the batch summary: status, facts, what to do, then its checklist."""
        px, t = self.theme.px, self.theme
        tk.Frame(parent, bg=LINE, height=1).pack(fill="x", padx=px(20), pady=(px(14), 0))
        top = tk.Frame(parent, bg=CARD)
        top.pack(fill="x", padx=px(20), pady=(px(14), 0))
        size = px(20)
        mark = tk.Canvas(top, width=size, height=size, bg=CARD, highlightthickness=0)
        mark.pack(side="left", anchor="n", pady=(px(2), 0))
        ui_theme.draw_mark(mark, BATCH_MARKS.get(job.status, "queued"), self.theme.fonts)
        texts = tk.Frame(top, bg=CARD)
        texts.pack(side="left", fill="x", expand=True, padx=(px(12), 0))
        t.label(texts, f"{number}.  {self._title(job)}", "body_bold", anchor="w", justify="left",
                fit=True).pack(fill="x")
        t.label(texts, self._status_text(job), "body", fg=STATUS_COLOURS.get(job.status, SLATE), anchor="w",
                justify="left", fit=True).pack(fill="x")
        t.label(texts, self._facts(job), "small", fg=SAGE, anchor="w", justify="left", fit=True).pack(fill="x")

        body = tk.Frame(parent, bg=CARD)
        body.pack(fill="x", padx=(px(20) + size, 0))
        if job.status in (batch.ERROR, batch.NEEDS_ATTENTION) and job.error:
            soft, strong, ink = ((GOLD_SOFT, GOLD, INK) if job.status == batch.NEEDS_ATTENTION else
                                 (RED_SOFT, RED, RED))
            box = tk.Frame(body, bg=soft)
            box.pack(fill="x", padx=(px(12), px(20)), pady=(px(8), 0))
            tk.Frame(box, bg=strong, width=px(4)).pack(side="left", fill="y")
            t.label(box, job.error.strip(), "body", fg=ink, bg=soft, anchor="w", justify="left", fit=True).pack(
                side="left", fill="x", expand=True, padx=px(12), pady=px(8))
        extra = ""
        if job.draft_started and job.status != batch.DRAFTED:
            extra = ("An unfinished draft for this report is on Sijilat (status 'Fill in'). " +
                     (f"Press '{messages.START_BUTTON}' to continue it, or finish or delete it on Sijilat."
                      if job.to_redo() else "Finish it there; the app will not file this report again."))
        elif job.status == batch.FILING and job.steps_done:
            extra = "Done so far: " + ", ".join(batch.STEP_LABELS.get(s, s) for s in job.steps_done) + "."
        elif job.status == batch.SKIPPED:
            extra = ("Not read and not filed. If it is an annual report or a postpone letter, choose its type in "
                     f"the list, then press '{messages.START_BUTTON}'.")
        if extra:
            t.label(body, extra, "small", fg=SLATE, anchor="w", justify="left", fit=True).pack(
                fill="x", padx=(px(12), px(20)), pady=(px(6), 0))
        page = None
        for item in self._job_rows(job):
            if item.page != page:
                page = item.page
                t.label(body, page, "body_bold", fg=SLATE if page == review.NOTE else FOREST, anchor="w").pack(
                    fill="x", padx=(px(12), 0), pady=(px(10), px(2)))
            self._checklist_row(body, item.text, note=item.page == review.NOTE)

    # ------------------------------------------------------------------ checklist window

    def reopen_checklist(self):
        if self._last_checklist:
            self._open_checklist(*self._last_checklist)

    def show_checklist(self, doc_type: str, saved_path: str | None, stopped: tuple[str, str] | None = None):
        """
        The checklist window: what to look at on Sijilat before clicking SUBMIT.

        Shown at the end of every successful run. When a run stops with things already noted, stopped is the
        (title, message) of the stop and becomes the heading, so the reason and the lines to correct are in
        one window instead of an error box plus a list hidden in the log.
        """
        what = "letter" if doc_type == DOC_POSTPONE_LETTER else "annual report"
        items = review.items()
        if stopped and not items:
            messagebox.showerror(*stopped)
            return
        if not items:
            messagebox.showinfo(
                "Ready for your review",
                f"The {what} has been filled in on Sijilat, and the app found nothing to flag.\n\n"
                "Please still look over Sijilat's review page before you click SUBMIT.",
            )
            return
        self._last_checklist = (doc_type, saved_path, stopped, items)
        try:
            self.checklist_btn.pack(side="right", padx=(0, self.theme.px(8)))
        except tk.TclError:
            pass
        self._open_checklist(*self._last_checklist)

    def _open_checklist(self, doc_type, saved_path, stopped, items, heading: str | None = None,
                        sub: str | None = None, tone: str = "error"):
        """
        The checklist window. heading and sub replace the usual title and line under it (a batch report's own
        checklist); tone 'attention' shows the stop message in gold instead of red (the person has a step to do).
        """
        px, t, f = self.theme.px, self.theme, self.theme.fonts
        what = "letter" if doc_type == DOC_POSTPONE_LETTER else "annual report"
        to_check = sum(1 for i in items if i.page != review.NOTE)

        win = tk.Toplevel(self.root)
        win.title(heading or (stopped[0] if stopped else "Ready for your review"))
        win.configure(bg=CREAM)
        win.geometry(f"{px(760)}x{px(640)}")
        win.minsize(px(560), px(420))
        win.transient(self.root)
        ui_theme.color_title_bar(win)
        ui_theme.set_window_icon(win)

        head = tk.Frame(win, bg=FOREST)
        head.pack(fill="x")
        t.label(head, heading or (stopped[0] if stopped else "Ready for your review"), "title", fg=CREAM,
                anchor="w", justify="left", fit=True).pack(fill="x", padx=px(24), pady=(px(16), 0))
        if sub is None and stopped:
            sub = "The app stopped. What it noted so far is below."
        elif sub is None and to_check:
            sub = (f"The {what} is filled in on Sijilat. Before you click SUBMIT there, check "
                   f"{'this item' if to_check == 1 else f'these {to_check} items'}. Tick each one as you go.")
        elif sub is None:
            sub = f"The {what} is filled in on Sijilat. Nothing needs correcting; for your information:"
        t.label(head, sub, "body", fg=MIST, fit=True, justify="left", anchor="w").pack(
            fill="x", padx=px(24), pady=(px(4), px(16)))
        tk.Frame(win, bg=GOLD, height=max(2, px(3))).pack(fill="x")

        footer = tk.Frame(win, bg=CREAM)
        footer.pack(side="bottom", fill="x", padx=px(24), pady=px(16))
        ttk.Button(footer, text="Close", style="Primary.TButton", command=win.destroy).pack(side="right")
        if saved_path:
            ttk.Button(footer, text="Open folder", style="Secondary.TButton",
                       command=lambda: self._open_file(os.path.dirname(saved_path))).pack(side="right",
                                                                                         padx=(0, px(10)))
            ttk.Button(footer, text="Open saved copy", style="Secondary.TButton",
                       command=lambda: self._open_file(saved_path)).pack(side="right", padx=(0, px(10)))
        t.label(footer, "Nothing has been submitted. You submit on Sijilat when you are happy.", "small",
                fg=SAGE, anchor="w", justify="left", fit=True).pack(side="left", fill="x", expand=True,
                                                                    padx=(0, px(16)))
        if saved_path:
            # Its own full-width line above the buttons, so the whole location is visible (and can be copied)
            where = tk.Frame(win, bg=CREAM)
            where.pack(side="bottom", fill="x", padx=px(24), pady=(px(10), 0))
            t.label(where, "A copy of this list is saved in:", "small", fg=SAGE, anchor="w").pack(fill="x")
            path_box = tk.Text(where, height=2, wrap="char", font=f["small"], fg=SLATE, bg=CREAM, relief="flat",
                               highlightthickness=0, bd=0, cursor="xterm")
            path_box.insert("1.0", saved_path)
            path_box.configure(state="disabled")  # read-only but selectable
            path_box.pack(fill="x")
            lines = int(path_box.count("1.0", "end", "displaylines")[0]) if path_box.count("1.0", "end", "displaylines") else 1
            path_box.configure(height=max(1, min(lines, 3)))

        if stopped:
            soft, strong, ink = (GOLD_SOFT, GOLD, INK) if tone == "attention" else (RED_SOFT, RED, RED)
            banner = tk.Frame(win, bg=soft)
            banner.pack(fill="x", padx=px(24), pady=(px(16), 0))
            tk.Frame(banner, bg=strong, width=px(4)).pack(side="left", fill="y")
            t.label(banner, stopped[1], "body", fg=ink, bg=soft, fit=True, justify="left", anchor="w").pack(
                side="left", fill="x", expand=True, padx=px(14), pady=px(12))
        if not items:
            win.geometry(f"{px(760)}x{px(420)}")
            return

        holder = t.card(win, fill="both", expand=True, padx=px(24), pady=(px(16), 0))
        canvas = tk.Canvas(holder, bg=CARD, highlightthickness=0)
        scroll = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
        content = tk.Frame(canvas, bg=CARD)
        content.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        window_id = canvas.create_window((0, 0), window=content, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(window_id, width=e.width))
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)

        def fit_scrollbar(_event=None):
            """The scrollbar only appears when the list is longer than the window."""
            canvas.configure(scrollregion=canvas.bbox("all"))
            if content.winfo_reqheight() > canvas.winfo_height():
                scroll.pack(side="right", fill="y", before=canvas)
            else:
                scroll.pack_forget()

        content.bind("<Configure>", fit_scrollbar, add="+")
        canvas.bind("<Configure>", fit_scrollbar, add="+")
        win.bind("<MouseWheel>", lambda e: canvas.yview_scroll(int(-e.delta / 120), "units"))

        page = None
        for item in items:
            if item.page != page:
                page = item.page
                is_note = page == review.NOTE
                t.label(content, page, "body_bold", fg=SLATE if is_note else FOREST).pack(
                    anchor="w", padx=px(20), pady=(px(18) if page != items[0].page else px(16), px(6)))
            self._checklist_row(content, item.text, note=item.page == review.NOTE)
        tk.Frame(content, bg=CARD, height=px(12)).pack()

    def _checklist_row(self, parent: tk.Misc, text: str, note: bool):
        """One item: a tick box a reviewer can check off (notes get an info mark instead)."""
        px, t = self.theme.px, self.theme
        row = tk.Frame(parent, bg=CARD)
        row.pack(fill="x", padx=(px(20), px(16)), pady=px(5))
        size = px(18)
        box = tk.Canvas(row, width=size, height=size, bg=CARD, highlightthickness=0, cursor="hand2")
        box.pack(side="left", anchor="n", pady=(px(2), 0))
        label = t.label(row, text, "body", justify="left", anchor="w", fit=True)
        label.pack(side="left", fill="x", expand=True, padx=(px(12), 0))
        if note:
            box.configure(cursor="arrow")
            box.create_text(size / 2, size / 2, text=ICON["info"], fill=SAGE, font=self.theme.fonts["icon_small"])
            label.configure(fg=SLATE)
            return
        ticked = {"on": False}

        def draw():
            box.delete("all")
            if ticked["on"]:
                box.create_rectangle(1, 1, size - 1, size - 1, fill=FOREST, outline=FOREST)
                box.create_text(size / 2, size / 2, text=ICON["check"], fill=CREAM, font=self.theme.fonts["icon_small"])
                label.configure(fg=SAGE)
            else:
                box.create_rectangle(1, 1, size - 1, size - 1, fill=CARD, outline=MIST, width=max(1, px(1.5)))
                label.configure(fg=INK)

        def toggle(_event=None):
            ticked["on"] = not ticked["on"]
            draw()

        for widget in (box, label):
            widget.bind("<Button-1>", toggle)
        label.configure(cursor="hand2")
        draw()

    @staticmethod
    def _open_file(path: str):
        try:
            os.startfile(path)  # noqa: S606 - the app's own saved checklist
        except OSError as e:
            print(f"[DETAIL] Could not open {path}: {e}")

    def _reset_buttons(self):
        self._set_inputs("normal")
        self.run_btn.configure(state="normal")
        self.login_btn.configure(state="disabled")
        self.term_btn.configure(state="disabled")
        self._hide_signin()
        if self.batch is not None:
            self._batch_running = False
            self._refresh_queue()


def main():
    ui_theme.enable_sharp_text()  # before the first Tk(): crisp text on scaled screens
    root = tk.Tk()
    root.withdraw()  # start-up messages appear on their own, before the main window
    if not startup(root):
        root.destroy()
        sys.exit(1)
    SijilatApp(root)
    root.deiconify()
    root.mainloop()


if __name__ == "__main__":
    main()
