"""
Bank ↔ POS Settlement Audit Tool — GUI
========================================
Lightweight Tkinter front-end that wraps bank_pos_audit.run_audit().
1. File Picker → select the monthly .xlsx
2. "Run Audit" → processes every date tab, shows live progress
3. "Open Audited File" → launches the finished file in Excel
"""

import os
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext

# Ensure we can import the engine from the same directory
script_dir = os.path.dirname(os.path.abspath(__file__))
if script_dir not in sys.path:
    sys.path.insert(0, script_dir)

from bank_pos_audit import run_audit


class AuditApp(tk.Tk):
    def __init__(self):
        super().__init__()

        self.title("Bank ↔ POS Settlement Audit Tool")
        self.geometry("720x520")
        self.resizable(True, True)
        self.configure(bg="#f0f0f0")

        # State
        self.selected_file = tk.StringVar(value="")
        self.output_file = None
        self.running = False

        self._build_ui()

    # ── UI Construction ───────────────────────────────────────────────────

    def _build_ui(self):
        # Title banner
        banner = tk.Frame(self, bg="#2c3e50", height=56)
        banner.pack(fill=tk.X)
        tk.Label(
            banner, text="🏦  Bank ↔ POS Settlement Audit",
            bg="#2c3e50", fg="white", font=("Segoe UI", 16, "bold"),
            pady=12,
        ).pack()

        # Main content frame
        content = tk.Frame(self, bg="#f0f0f0", padx=20, pady=16)
        content.pack(fill=tk.BOTH, expand=True)

        # ── Row 1: File picker ────────────────────────────────────────────
        file_frame = tk.LabelFrame(
            content, text="  Step 1: Select Monthly Settlement (.xlsx)  ",
            bg="#f0f0f0", font=("Segoe UI", 10, "bold"), padx=10, pady=8,
        )
        file_frame.pack(fill=tk.X, pady=(0, 10))

        entry_frame = tk.Frame(file_frame, bg="#f0f0f0")
        entry_frame.pack(fill=tk.X)

        self.file_entry = tk.Entry(
            entry_frame, textvariable=self.selected_file,
            font=("Segoe UI", 10), state="readonly", readonlybackground="white",
        )
        self.file_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

        self.browse_btn = tk.Button(
            entry_frame, text="Browse…", command=self._browse,
            font=("Segoe UI", 10), bg="#3498db", fg="white",
            activebackground="#2980b9", activeforeground="white",
            relief=tk.FLAT, padx=14, pady=2, cursor="hand2",
        )
        self.browse_btn.pack(side=tk.RIGHT)

        # ── Row 2: Action buttons ─────────────────────────────────────────
        btn_frame = tk.Frame(content, bg="#f0f0f0")
        btn_frame.pack(fill=tk.X, pady=(0, 10))

        self.run_btn = tk.Button(
            btn_frame, text="▶  Run Audit", command=self._run_audit,
            font=("Segoe UI", 11, "bold"), bg="#27ae60", fg="white",
            activebackground="#219a52", activeforeground="white",
            relief=tk.FLAT, padx=20, pady=6, cursor="hand2",
            state=tk.DISABLED,
        )
        self.run_btn.pack(side=tk.LEFT, padx=(0, 10))

        self.open_btn = tk.Button(
            btn_frame, text="📂  Open Audited File", command=self._open_file,
            font=("Segoe UI", 11, "bold"), bg="#8e44ad", fg="white",
            activebackground="#7d3c98", activeforeground="white",
            relief=tk.FLAT, padx=20, pady=6, cursor="hand2",
            state=tk.DISABLED,
        )
        self.open_btn.pack(side=tk.LEFT)

        # ── Row 3: Status / progress log ──────────────────────────────────
        log_frame = tk.LabelFrame(
            content, text="  Audit Log  ",
            bg="#f0f0f0", font=("Segoe UI", 10, "bold"), padx=10, pady=8,
        )
        log_frame.pack(fill=tk.BOTH, expand=True)

        self.log_box = scrolledtext.ScrolledText(
            log_frame, font=("Consolas", 10), bg="#1e1e1e", fg="#d4d4d4",
            insertbackground="white", wrap=tk.WORD, state=tk.DISABLED,
            height=12,
        )
        self.log_box.pack(fill=tk.BOTH, expand=True)

        # Tag for coloring
        self.log_box.tag_config("success", foreground="#27ae60")
        self.log_box.tag_config("error", foreground="#e74c3c")
        self.log_box.tag_config("info", foreground="#3498db")

    # ── Event Handlers ────────────────────────────────────────────────────

    def _browse(self):
        path = filedialog.askopenfilename(
            title="Select Monthly Settlement Workbook",
            filetypes=[("Excel Workbooks", "*.xlsx"), ("All Files", "*.*")],
        )
        if path:
            self.selected_file.set(path)
            self.run_btn.config(state=tk.NORMAL)
            self.open_btn.config(state=tk.DISABLED)
            self.output_file = None
            self._log(f"Selected: {os.path.basename(path)}", "info")

    def _run_audit(self):
        if self.running:
            return
        filepath = self.selected_file.get()
        if not filepath or not os.path.isfile(filepath):
            messagebox.showerror("Error", "Please select a valid .xlsx file first.")
            return

        # Clear log
        self.log_box.config(state=tk.NORMAL)
        self.log_box.delete("1.0", tk.END)
        self.log_box.config(state=tk.DISABLED)

        self.running = True
        self.run_btn.config(state=tk.DISABLED, text="⏳  Running…")
        self.browse_btn.config(state=tk.DISABLED)
        self.open_btn.config(state=tk.DISABLED)

        # Run in background thread to keep GUI responsive
        thread = threading.Thread(target=self._audit_worker, args=(filepath,), daemon=True)
        thread.start()

    def _audit_worker(self, filepath):
        """Runs in a background thread."""
        try:
            result_path = run_audit(filepath, progress_callback=self._thread_safe_log)
            self.output_file = result_path
            self.after(0, self._audit_done, True, "")
        except Exception as e:
            self.after(0, self._audit_done, False, str(e))

    def _audit_done(self, success, error_msg):
        self.running = False
        self.run_btn.config(state=tk.NORMAL, text="▶  Run Audit")
        self.browse_btn.config(state=tk.NORMAL)

        if success:
            self.open_btn.config(state=tk.NORMAL)
            self._log("", "")
            self._log("═" * 50, "success")
            self._log("  AUDIT COMPLETE — file saved successfully!", "success")
            self._log("═" * 50, "success")
        else:
            self._log("", "")
            self._log(f"❌  ERROR: {error_msg}", "error")
            messagebox.showerror("Audit Failed", f"An error occurred:\n\n{error_msg}")

    def _open_file(self):
        if self.output_file and os.path.isfile(self.output_file):
            os.startfile(self.output_file)
        else:
            messagebox.showinfo("Info", "No audited file available yet.")

    # ── Logging helpers ───────────────────────────────────────────────────

    def _thread_safe_log(self, msg):
        """Called from the worker thread; schedules the actual log on the main thread."""
        self.after(0, self._log, msg, "info")

    def _log(self, msg, tag=""):
        self.log_box.config(state=tk.NORMAL)
        if tag:
            self.log_box.insert(tk.END, msg + "\n", tag)
        else:
            self.log_box.insert(tk.END, msg + "\n")
        self.log_box.see(tk.END)
        self.log_box.config(state=tk.DISABLED)


# ─── Main ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = AuditApp()
    app.mainloop()
