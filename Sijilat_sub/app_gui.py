import os
import sys
import time
import inspect
import threading
import subprocess
import tkinter as tk
from tkinter import filedialog, scrolledtext, messagebox
from playwright.sync_api import sync_playwright

from sem_map import extract_sijilat_data
import browser_auto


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
        self.root.geometry("680x480")
        self.root.resizable(False, False)

        self.pdf_path = tk.StringVar()
        self.login_confirmed = threading.Event()

        # Header
        tk.Label(root, text="Sijilat Annual Report Automation", font=("Segoe UI", 14, "bold")).pack(pady=(14, 4))
        tk.Label(root, text="Extracts audited financial statements and populates Sijilat up to document upload.", fg="#555").pack()

        # File Picker Row
        file_frame = tk.Frame(root)
        file_frame.pack(fill="x", padx=20, pady=14)
        tk.Entry(file_frame, textvariable=self.pdf_path, state="readonly", width=62).pack(side="left", padx=(0, 8), ipady=4)
        tk.Button(file_frame, text="Browse PDF...", command=self.browse_pdf, width=14).pack(side="right")

        # Action Buttons
        btn_frame = tk.Frame(root)
        btn_frame.pack(pady=4)

        self.run_btn = tk.Button(
            btn_frame, text="1. Extract & Start Sijilat", command=self.start_worker,
            bg="#1f6feb", fg="white", font=("Segoe UI", 10, "bold"), width=24, height=2
        )
        self.run_btn.pack(side="left", padx=6)

        self.login_btn = tk.Button(
            btn_frame, text="2. I've Logged In (Continue)", command=self.confirm_login,
            bg="#2da44e", fg="white", font=("Segoe UI", 10, "bold"), width=24, height=2, state="disabled"
        )
        self.login_btn.pack(side="left", padx=6)

        # Live Log Box
        self.log_box = scrolledtext.ScrolledText(root, height=17, state="disabled", font=("Consolas", 9), bg="#111", fg="#e6edf3")
        self.log_box.pack(fill="both", expand=True, padx=20, pady=14)

        sys.stdout = TextRedirector(self.log_box)
        sys.stderr = TextRedirector(self.log_box)

    def browse_pdf(self):
        path = filedialog.askopenfilename(title="Select Signed Audit Report PDF", filetypes=[("PDF Files", "*.pdf")])
        if path:
            self.pdf_path.set(path)

    def confirm_login(self):
        self.login_btn.configure(state="disabled")
        self.login_confirmed.set()

    def ensure_chrome_ready(self):
        """Checks if debug Chrome is running on 9222; if not, launches it and waits for staff eKey login."""
        with sync_playwright() as p:
            try:
                b = p.chromium.connect_over_cdp("http://localhost:9222")
                b.close()
                return
            except Exception:
                pass

        chrome_paths = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ]
        chrome_exe = next((c for c in chrome_paths if os.path.isfile(c)), None)
        if not chrome_exe:
            raise FileNotFoundError("Google Chrome not found in standard Program Files directories.")

        subprocess.Popen([
            chrome_exe,
            "--remote-debugging-port=9222",
            r"--user-data-dir=C:\Temp\ChromeSijilat",
            "https://www.sijilat.bh",
        ])
        time.sleep(2.5)

        print("\n[ACTION REQUIRED] Log into Sijilat via eKey in the Chrome window that just opened.")
        print("Once you are on the Sijilat home/E-Services page, click '2. I've Logged In (Continue)' above.\n")
        self.login_confirmed.clear()
        self.root.after(0, lambda: self.login_btn.configure(state="normal"))
        self.login_confirmed.wait()

    def start_worker(self):
        pdf = self.pdf_path.get()
        if not pdf or not os.path.isfile(pdf):
            messagebox.showwarning("Missing File", "Please select an audit report PDF first.")
            return

        self.run_btn.configure(state="disabled")
        threading.Thread(target=self.run_pipeline, args=(pdf,), daemon=True).start()

    def run_pipeline(self, pdf: str):
        try:
            print(f"=== Processing: {os.path.basename(pdf)} ===")
            submission_data = extract_sijilat_data(pdf)
            self.ensure_chrome_ready()

            sig = inspect.signature(browser_auto.run_sijilat_draft)
            if len(sig.parameters) >= 2:
                browser_auto.run_sijilat_draft(submission_data, pdf)
            else:
                browser_auto.run_sijilat_draft(submission_data)

        except Exception as e:
            print(f"\n[ERROR] {e}")
            self.root.after(0, lambda: messagebox.showerror("Automation Error", str(e)))
        finally:
            self.root.after(0, lambda: self.run_btn.configure(state="normal"))
            self.root.after(0, lambda: self.login_btn.configure(state="disabled"))


if __name__ == "__main__":
    root = tk.Tk()
    app = SijilatApp(root)
    root.mainloop()