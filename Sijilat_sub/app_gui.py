import os
import sys
import ctypes
import inspect
import threading
import tkinter as tk
from tkinter import filedialog, scrolledtext, messagebox
from sem_map import extract_sijilat_data, CACHE_DIR
from postpone_letter import extract_postpone_letter, looks_like_postpone_letter
import browser_auto
import browsers
import confirm

LAST_DIR_FILE = os.path.join(CACHE_DIR, "last_dir.txt")
BROWSER_FILE = os.path.join(CACHE_DIR, "browser.txt")

DOC_ANNUAL_REPORT = "Annual Report"
DOC_POSTPONE_LETTER = "Postpone / Extension Letter"


class AutomationTerminated(BaseException):
    """Inherits from BaseException so retry wrappers (e.g., tenacity) do not swallow it."""
    pass


class TextRedirector:
    """Safely routes print() statements to the GUI log box when compiled without a console."""
    def __init__(self, widget: scrolledtext.ScrolledText):
        self.widget = widget

    def write(self, text: str):
        if text:
            self.widget.after(0, self._append, text)

    def _append(self, text: str):
        self.widget.configure(state="normal")
        self.widget.insert(tk.END, text)
        self.widget.see(tk.END)
        self.widget.configure(state="disabled")

    def flush(self):
        pass


class SijilatApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Trust Circle — Sijilat Annual Report Assistant")
        self.root.geometry("740x600")
        self.root.resizable(False, False)

        self.pdf_path = tk.StringVar()
        self.year_override = tk.StringVar(value="Auto (from PDF)")
        self.doc_type = tk.StringVar(value=DOC_ANNUAL_REPORT)
        self.browser_name = tk.StringVar(value=self.load_browser_choice())
        self.login_confirmed = threading.Event()
        self.stop_event = threading.Event()
        self.worker_thread: threading.Thread | None = None

        # Header
        tk.Label(root, text="Sijilat Annual Report Automation", font=("Segoe UI", 14, "bold")).pack(pady=(14, 4))
        tk.Label(
            root,
            text="Files audited financial statements or postpone/extension letters on Sijilat, up to the review page.",
            fg="#555",
        ).pack()

        # File Picker Row
        file_frame = tk.Frame(root)
        file_frame.pack(fill="x", padx=20, pady=14)
        tk.Entry(file_frame, textvariable=self.pdf_path, state="readonly", width=70).pack(
            side="left", padx=(0, 8), ipady=4
        )

        # Document Type Row (pre-selected automatically when a PDF is chosen; can be changed by hand)
        type_frame = tk.Frame(root)
        type_frame.pack(fill="x", padx=20, pady=(0, 8))
        tk.Label(type_frame, text="Document:", fg="#444").pack(side="left")
        for doc_label in (DOC_ANNUAL_REPORT, DOC_POSTPONE_LETTER):
            tk.Radiobutton(type_frame, text=doc_label, variable=self.doc_type, value=doc_label).pack(
                side="left", padx=(8, 0)
            )

        # Year Override Row (keep on 'Auto (from PDF)' for normal filings)
        opt_frame = tk.Frame(root)
        opt_frame.pack(fill="x", padx=20, pady=(0, 10))
        tk.Label(opt_frame, text="Filing Year:", fg="#444").pack(side="left")
        tk.OptionMenu(opt_frame, self.year_override, "Auto (from PDF)", "2026", "2025", "2024", "2023").pack(
            side="left", padx=(6, 0)
        )

        # Browser Row (try another one if Sijilat misbehaves; each browser needs its own eKey login)
        browser_frame = tk.Frame(root)
        browser_frame.pack(fill="x", padx=20, pady=(0, 8))
        tk.Label(browser_frame, text="Browser:", fg="#444").pack(side="left")
        self.browser_buttons = []
        for name in browsers.ALL_BROWSERS:
            button = tk.Radiobutton(browser_frame, text=name, variable=self.browser_name, value=name)
            button.pack(side="left", padx=(8, 0))
            self.browser_buttons.append(button)

        tk.Button(file_frame, text="Browse PDF...", command=self.browse_pdf, width=14).pack(side="right")

        # Action Buttons
        btn_frame = tk.Frame(root)
        btn_frame.pack(pady=4)

        self.run_btn = tk.Button(
            btn_frame,
            text="1. Extract & Start Sijilat",
            command=self.start_worker,
            bg="#1f6feb",
            fg="white",
            font=("Segoe UI", 10, "bold"),
            width=23,
            height=2,
        )
        self.run_btn.pack(side="left", padx=5)

        self.login_btn = tk.Button(
            btn_frame,
            text="2. I've Logged In (Continue)",
            command=self.confirm_login,
            bg="#2da44e",
            fg="white",
            font=("Segoe UI", 10, "bold"),
            width=24,
            height=2,
            state="disabled",
        )
        self.login_btn.pack(side="left", padx=5)

        self.term_btn = tk.Button(
            btn_frame,
            text="Terminate",
            command=self.terminate_worker,
            bg="#cf222e",
            fg="white",
            font=("Segoe UI", 10, "bold"),
            width=14,
            height=2,
            state="disabled",
        )
        self.term_btn.pack(side="left", padx=5)

        # Live Log Box
        self.log_box = scrolledtext.ScrolledText(
            root, height=18, state="disabled", font=("Consolas", 9), bg="#111", fg="#e6edf3"
        )
        self.log_box.pack(fill="both", expand=True, padx=20, pady=14)

        sys.stdout = TextRedirector(self.log_box)
        sys.stderr = TextRedirector(self.log_box)

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        confirm.handler = self.ask_user

    def load_browser_choice(self) -> str:
        try:
            with open(BROWSER_FILE, "r", encoding="utf-8") as f:
                saved = f.read().strip()
        except OSError:
            saved = ""
        return saved if saved in browsers.ALL_BROWSERS else browsers.CHROME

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
        start_dir = None
        if os.path.isfile(LAST_DIR_FILE):
            with open(LAST_DIR_FILE, "r", encoding="utf-8") as f:
                saved = f.read().strip()
                if os.path.isdir(saved):
                    start_dir = saved

        path = filedialog.askopenfilename(
            initialdir=start_dir,
            title="Select Signed Audit Report or Postpone/Extension Letter PDF",
            filetypes=[("PDF Files", "*.pdf")],
        )
        if path:
            abs_path = os.path.abspath(path)
            self.pdf_path.set(abs_path)
            self.doc_type.set(DOC_POSTPONE_LETTER if looks_like_postpone_letter(abs_path) else DOC_ANNUAL_REPORT)
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(LAST_DIR_FILE, "w", encoding="utf-8") as f:
                f.write(os.path.dirname(abs_path))

    def confirm_login(self):
        self.login_btn.configure(state="disabled")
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

    def _raise_in_worker(self):
        """Injects AutomationTerminated into the active worker thread on 64-bit Windows."""
        if not self.worker_thread or not self.worker_thread.is_alive() or self.worker_thread.ident is None:
            return
        set_async_exc = ctypes.pythonapi.PyThreadState_SetAsyncExc
        set_async_exc.argtypes = [ctypes.c_ulong, ctypes.py_object]
        set_async_exc.restype = ctypes.c_int
        res = set_async_exc(ctypes.c_ulong(self.worker_thread.ident), ctypes.py_object(AutomationTerminated))
        if res > 1:
            set_async_exc(ctypes.c_ulong(self.worker_thread.ident), None)

    def terminate_worker(self):
        self.term_btn.configure(state="disabled")
        self.login_btn.configure(state="disabled")
        self.stop_event.set()
        self.login_confirmed.set()
        print("\n[TERMINATING] Stopping automation...")
        # A running Firefox step watches stop_event itself (and may take a few seconds to notice)
        if not browsers.firefox.busy:
            self._raise_in_worker()

    def check_cancelled(self):
        if self.stop_event.is_set():
            raise AutomationTerminated()

    def ensure_browser_ready(self):
        """Makes sure the chosen browser's automation window is open; a new window waits for staff eKey login."""
        self.check_cancelled()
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

        print(f"\n[ACTION REQUIRED] Log into Sijilat via eKey in the {name} window that just opened.")
        print("Once you are on the Sijilat home/E-Services page, click '2. I've Logged In (Continue)' above.\n")
        self.login_confirmed.clear()
        self.root.after(0, lambda: self.login_btn.configure(state="normal"))
        self.login_confirmed.wait()
        self.check_cancelled()

    def run_in_browser(self, step):
        """Runs a Sijilat step on the thread the chosen browser needs."""
        self.ensure_browser_ready()
        self.check_cancelled()
        if browsers.selected == browsers.FIREFOX:
            browsers.firefox.run(
                step,
                stop_event=self.stop_event,
                cancel_file=browser_auto.click_btn.__code__.co_filename,
                cancel_exc=AutomationTerminated,
            )
        else:
            step()

    def start_worker(self):
        pdf = self.pdf_path.get()
        if not pdf or not os.path.isfile(pdf):
            messagebox.showwarning("Missing File", "Please select an audit report or postpone letter PDF first.")
            return

        self.stop_event.clear()
        browsers.selected = self.browser_name.get()
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(BROWSER_FILE, "w", encoding="utf-8") as f:
            f.write(browsers.selected)
        for button in self.browser_buttons:
            button.configure(state="disabled")
        self.run_btn.configure(state="disabled")
        self.term_btn.configure(state="normal")
        doc_type = self.doc_type.get()
        self.worker_thread = threading.Thread(target=self.run_pipeline, args=(pdf, doc_type), daemon=True)
        self.worker_thread.start()

    def run_postpone_pipeline(self, pdf: str):
        """Postpone/Extension letter: parsed locally (no Gemini), then filed up to the review page."""
        letter = extract_postpone_letter(pdf)

        chosen_year = self.year_override.get()
        if chosen_year != "Auto (from PDF)":
            print(f"[TEST OVERRIDE] Overriding extracted year ({letter.financial_year}) -> {chosen_year}")
            letter.financial_year = chosen_year

        self.check_cancelled()
        self.run_in_browser(lambda: browser_auto.run_sijilat_postpone(letter, pdf))

    def run_pipeline(self, pdf: str, doc_type: str = DOC_ANNUAL_REPORT):
        try:
            print(f"=== Processing ({doc_type}): {os.path.basename(pdf)} ===")
            self.check_cancelled()
            if doc_type == DOC_POSTPONE_LETTER:
                self.run_postpone_pipeline(pdf)
                return

            submission_data = extract_sijilat_data(pdf)

            chosen_year = self.year_override.get()
            if chosen_year != "Auto (from PDF)":
                print(f"[TEST OVERRIDE] Overriding extracted year ({submission_data.financial_year}) -> {chosen_year}")
                submission_data.financial_year = chosen_year

            self.check_cancelled()
            sig = inspect.signature(browser_auto.run_sijilat_draft)
            if len(sig.parameters) >= 2:
                self.run_in_browser(lambda: browser_auto.run_sijilat_draft(submission_data, pdf))
            else:
                self.run_in_browser(lambda: browser_auto.run_sijilat_draft(submission_data))

        except AutomationTerminated:
            print(f"[TERMINATED] Execution stopped by user. Your {browsers.selected} window was left open.\n")
        except Exception as e:
            if self.stop_event.is_set():
                print("[TERMINATED] Execution stopped by user.\n")
            else:
                err_msg = str(e)
                print(f"\n[ERROR] {err_msg}\n")
                self.root.after(0, lambda msg=err_msg: messagebox.showerror("Automation Error", msg))
        finally:
            self.root.after(0, self._reset_buttons)

    def _reset_buttons(self):
        for button in self.browser_buttons:
            button.configure(state="normal")
        self.run_btn.configure(state="normal")
        self.login_btn.configure(state="disabled")
        self.term_btn.configure(state="disabled")


if __name__ == "__main__":
    root = tk.Tk()
    app = SijilatApp(root)
    root.mainloop()