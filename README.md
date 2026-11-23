# Bank ↔ POS Settlement Audit Tool

A one-click desktop application that reconciles monthly bank (NBB) settlement data against clinic POS system records. It processes Excel workbooks with daily date tabs, identifies discrepancies, highlights them in-place, and generates a Monthly Discrepancy Report.

## Features

- **Dynamic Header Detection** — Automatically scans Row 1 to map column positions, handling the fact that POS columns shift (M, N, O, P, Z, AA, AB, etc.) across different days
- **4-Pass Matching Engine:**
  1. **Exact Match** — Same last-4 card digits AND amount within 0.005 BHD
  2. **Split-Bill Match** — One bank swipe covering 2–5 POS bills (detected by grouping)
  3. **Amount Mismatch** — Same card, different amounts (flagged with difference)
  4. **Cross-Day Timing** — Checks adjacent days for timing differences; orphans flagged as Missing
- **In-Place Highlighting** — Green for matched, Red for discrepancies, Amber for timing differences
- **Live Excel Formulas** — SUM totals and variance formulas added below each day's data
- **Monthly Report** — New sheet at the front with one row per day, gross/net diffs, and auto-summaries
- **Safe Saves** — Output saved as `<OriginalName>_Audited.xlsx`, never overwrites the original

## Quick Start

### Option 1: Run from Python
```bash
pip install openpyxl
python audit_gui.py
```

### Option 2: Run the .exe
Double-click `dist/BankPOS_AuditTool.exe` — no Python installation needed.

### Option 3: Command line (no GUI)
```bash
python bank_pos_audit.py path/to/settlement.xlsx
```

## Building the .exe
```bash
pip install openpyxl pyinstaller
python -m PyInstaller --noconfirm --onefile --windowed --name "BankPOS_AuditTool" --add-data "bank_pos_audit.py;." audit_gui.py
```
The `.exe` will be in `dist/BankPOS_AuditTool.exe`.

## File Structure

```
automate_excel_audit_tool/
├── bank_pos_audit.py      # Core audit engine (4-pass matching, highlighting, report)
├── audit_gui.py           # Tkinter GUI wrapper
├── build.bat              # One-click build script for Windows
├── requirements.txt       # Python dependencies
├── README.md              # This file
└── dist/
    └── BankPOS_AuditTool.exe  # Packaged executable (after build)
```

## How It Works

1. **Select** the monthly `.xlsx` file (e.g., `Merchant_183658199_October_Settlement.xlsx`)
2. **Click "Run Audit"** — the tool processes each daily tab, showing progress in the log
3. **Click "Open Audited File"** — launches the finished Excel file with all highlights and the report

### Matching Key Normalization
- Bank `CARD_NO` (e.g., `446614XXXXXX3319`) → extracts last 4 digits → `3319`
- POS `Transaction No.` (e.g., `0825` or `*047`) → strips spaces, asterisks, leading zeros → `825` / `47`
- Both sides normalized before comparison

### Output Structure
Each daily sheet gets:
- **Audit Status** column with match reason per row
- **Color fills** on key columns (green/red/amber)
- **SUM formulas** for Bank Gross/Net and POS Gross/Net totals
- **Variance formula** (POS - Bank)

The **Monthly Discrepancy Report** (first sheet) shows:
| Date | Bank Gross | POS Gross | Gross Diff | Bank Net | POS Net | Net Diff | Flagged Rows | Auto-Summary |
