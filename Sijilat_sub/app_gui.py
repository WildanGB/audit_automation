import os
import sys
import datetime
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from sem_map import extract_sijilat_data
from postpone_letter import extract_postpone_letter, looks_like_postpone_letter
import appdirs_local
import browser_auto
import browsers
import checks
import confirm
import contextlib
import messages
import review
import runlog
import ui_theme
from ui_theme import (CARD, CREAM, DEEP, FOREST, GOLD, GOLD_SOFT, INK, LINE, MIST, RED, RED_SOFT, SAGE, SLATE,
                      SUBTLE, ICON, StepList)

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

        self._build_header()
        self._build_body()
        self._build_log()

        sys.stdout = LogRedirector(self.log_box)
        sys.stderr = LogRedirector(self.log_box)
        messages.add_listener(lambda description: self._ui(self._on_step, description))
        review.add_listener(lambda item: self._ui(self._update_count))

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        confirm.handler = self.ask_user
        ui_theme.color_title_bar(root)
        ui_theme.set_window_icon(root)
        self.doc_type.trace_add("write", lambda *_: self._idle_refresh())
        self._show_idle()

    def _idle_refresh(self):
        """Choosing another document type shows its steps, unless a run is going on."""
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
        body.columnconfigure(0, weight=0, minsize=px(440))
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
        self.file_name = t.label(texts, "No file chosen yet", "body_bold", anchor="w", cursor="hand2")
        self.file_name.pack(fill="x")
        self.file_hint = t.label(texts, "The signed audit report or the postpone letter (PDF)", "small", fg=SAGE,
                                 anchor="w", cursor="hand2")
        self.file_hint.pack(fill="x")
        self.browse_btn = ttk.Button(zone_in, text="Choose PDF…", style="Secondary.TButton", command=self.browse_pdf)
        self.browse_btn.pack(side="right")
        for widget in (zone, zone_in, doc_icon, texts, self.file_name, self.file_hint):
            widget.bind("<Button-1>", lambda e: self.browse_pdf())

        t.label(inner, "Document type", "small", fg=SAGE).pack(anchor="w")
        self.doc_buttons = self._segmented(inner, self.doc_type, [(v, DOC_LABELS[v]) for v in DOC_LABELS])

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
        self.year_box.pack(anchor="w", pady=(px(4), 0))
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
                "small", fg=SAGE, fit=True, justify="left", anchor="w").pack(fill="x", pady=(px(10), 0))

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
        self.steps = StepList(inner, self.theme)
        self.steps.pack(fill="both", expand=True)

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
        try:
            self.root.after(0, lambda: fn(*args))
        except (RuntimeError, tk.TclError):
            pass

    def _steps_for(self, doc_type: str):
        return LETTER_STEPS if doc_type == DOC_POSTPONE_LETTER else ANNUAL_STEPS

    def _show_idle(self):
        self.steps.set_steps(self._steps_for(self.doc_type.get()))
        self.progress["value"] = 0
        self.status.configure(text="Ready when you are", fg=INK)
        self.status_hint.configure(text="Choose a PDF, check the options, then press "
                                        f"'{messages.START_BUTTON}'.")
        self._update_count()

    def _advance_to(self, key: str, status: str | None = None, hint: str = ""):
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
        self.signin_text.configure(
            text=f"Sign in to Sijilat with your eKey in the {browser_name} window that just opened. "
                 f"When you can see the Sijilat home or E-Services page, press '{messages.SIGNED_IN_BUTTON}'.")
        self.signin.pack(fill="x", pady=(self.theme.px(14), 0), after=self._progress_top)
        self.login_btn.configure(state="normal")
        self.status.configure(text="Waiting for you to sign in to Sijilat", fg=INK)
        self.status_hint.configure(text="")
        try:
            self.root.bell()
        except tk.TclError:
            pass

    def _hide_signin(self):
        self.signin.pack_forget()
        self.login_btn.configure(state="disabled")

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
        if browsers.firefox.is_open:
            if not messagebox.askokcancel(
                "Close Firefox too?",
                "Closing this app also closes the Firefox window it opened.\n"
                "If you still need to review or SUBMIT on Sijilat, press Cancel.",
            ):
                return
            if not browsers.firefox.busy:
                browsers.firefox.close()
        self.root.destroy()

    def browse_pdf(self):
        if str(self.browse_btn.cget("state")) == "disabled":
            return
        saved = load_setting(LAST_DIR_FILE)
        start_dir = saved if saved and os.path.isdir(saved) else None

        path = filedialog.askopenfilename(
            initialdir=start_dir,
            title="Choose the signed audit report or the postpone / extension letter",
            filetypes=[("PDF Files", "*.pdf")],
        )
        if path:
            abs_path = os.path.abspath(path)
            self.pdf_path.set(abs_path)
            kind = DOC_POSTPONE_LETTER if looks_like_postpone_letter(abs_path) else DOC_ANNUAL_REPORT
            self.doc_type.set(kind)
            self.file_name.configure(text=os.path.basename(abs_path))
            self.file_hint.configure(text=f"Looks like: {DOC_LABELS[kind].lower()}   ·   {os.path.dirname(abs_path)}")
            save_setting(LAST_DIR_FILE, os.path.dirname(abs_path))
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
        self.status_hint.configure(text="The app stops as soon as Sijilat finishes the current step.")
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
        self.year_box.configure(state="readonly" if state == "normal" else "disabled")
        self.browse_btn.configure(state=state)

    def start_worker(self):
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

    def _open_checklist(self, doc_type, saved_path, stopped, items):
        px, t, f = self.theme.px, self.theme, self.theme.fonts
        what = "letter" if doc_type == DOC_POSTPONE_LETTER else "annual report"
        to_check = sum(1 for i in items if i.page != review.NOTE)

        win = tk.Toplevel(self.root)
        win.title(stopped[0] if stopped else "Ready for your review")
        win.configure(bg=CREAM)
        win.geometry(f"{px(760)}x{px(640)}")
        win.minsize(px(560), px(420))
        win.transient(self.root)
        ui_theme.color_title_bar(win)
        ui_theme.set_window_icon(win)

        head = tk.Frame(win, bg=FOREST)
        head.pack(fill="x")
        t.label(head, stopped[0] if stopped else "Ready for your review", "title", fg=CREAM).pack(
            anchor="w", padx=px(24), pady=(px(16), 0))
        if stopped:
            sub = "The app stopped. What it noted so far is below."
        elif to_check:
            sub = (f"The {what} is filled in on Sijilat. Before you click SUBMIT there, check "
                   f"{'this item' if to_check == 1 else f'these {to_check} items'}. Tick each one as you go.")
        else:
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
            banner = tk.Frame(win, bg=RED_SOFT)
            banner.pack(fill="x", padx=px(24), pady=(px(16), 0))
            tk.Frame(banner, bg=RED, width=px(4)).pack(side="left", fill="y")
            t.label(banner, stopped[1], "body", fg=RED, bg=RED_SOFT, fit=True, justify="left", anchor="w").pack(
                side="left", fill="x", expand=True, padx=px(14), pady=px(12))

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
