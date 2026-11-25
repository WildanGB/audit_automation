# Bank ↔ POS Settlement Audit Tool

A one-click desktop application that reconciles monthly bank (NBB) settlement data against clinic POS system records. It processes Excel workbooks with daily date tabs (`1-11`, `30-9`, …), explains every discrepancy, highlights rows in place, and writes a report.

## What you get in the `_Audited.xlsx` file

| Tab | Contents |
|---|---|
| **Discrepancy Report** (first tab) | One row per discrepancy, with the bank and POS sides of the same item on one row: date, severity, type, card/Txn No., bill, patient, bank and POS amounts, gross and net difference (POS − Bank), **the reason**, the staff remark (if the file already has a staff `Report` tab) and a link to the row. |
| **Daily Summary** | One row per day: bank/POS gross and net totals, linked to the totals block on each day tab (live formulas), number of discrepancies, minor notes and a short summary. |
| Each day tab | Two new columns at the far right, **Bank Audit Status** and **POS Audit Status**, with green/red/amber fills on the key cells. A totals block below everything already on the sheet: Bank Gross/Net, POS Gross/Net, Gross and Net Variance (POS − Bank). Nothing already in the sheet is overwritten. |

**Severity:** *Discrepancy* = changes the day's totals or needs action. *Minor* = nets to zero but should be corrected (a mistyped Transaction No., or debit/credit card type chosen wrongly so the commission differs slightly).

## Matching rules (per day, then across days)

1. **Exact** – same card last-4 / Transaction No. and same amount.
2. **Split payments** – one swipe for several bills, several swipes for one bill (including `2829-7052` style numbers), and several swipes ↔ several bills linked by card numbers.
3. **Timing difference** – same card and amount on another day within ±3 days.
4. **Wrong Transaction No.** – same amount but the POS number doesn't match the card (`767-123` for card 7676, `993` for 9793, `2014` for 2041), including one swipe covering bills where one has a mistyped number.
5. **Cross-day spread** – same card used over several days where total paid = total billed.
6. **Amount mismatch** – same card, different amount. The reason flags ~50% payment (discount/co-pay), missing 10% VAT, a POS amount entered as a formula, and differences equal to another open item.
7. **Duplicate bill** – same bill number again, or same Txn No. + amount + patient.
8. **Missing in POS / Missing in Bank** – with any use of the same card on nearby days, and bills already included in another bill's amount (e.g. `=10+54`).
9. **Net check** on every matched pair – bank NET vs POS Received: non-standard commission (e.g. 1.5%), zero-rated bill (0% service charge/VAT), Received Amount not updated, or debit/credit card type mismatch.

Days with bank data but no POS data show as a single "No POS Data" line. Empty tabs are skipped.

## Quick start

```bash
pip install -r requirements.txt
python audit_gui.py                                  # GUI
python bank_pos_audit.py path/to/settlement.xlsx     # command line
```

The source file is never overwritten. Re-running on an `_Audited` file (or on a file processed by the old version) gives the same result: previous status columns, totals blocks and report tabs are replaced, and staff edits are kept.

## Building the .exe (Windows)

Run `build.bat`, or:

```bash
pip install openpyxl pyinstaller
python -m PyInstaller --noconfirm --onefile --windowed --name "BankPOS_AuditTool" --add-data "bank_pos_audit.py;." audit_gui.py
```

**The existing `ExcelAuditAssistant_v1.0\BankPOS_AuditTool.exe` contains the old engine. Rebuild it before sending it to staff.**

## Tests

```bash
pip install pytest
python -m pytest tests -v
```

The tests cover each matching rule, the November regressions (Received Amount header, flag count, overwritten Service Charge Type column, duplicate CARD_NO column), cell preservation, re-runs, the staff-remark link, and randomised months. If `tests/data/` holds real month files, the tests also check them end to end. If LibreOffice is installed, the tests recalculate the written formulas and compare them with the program's totals.

## Changelog

**v1.1**
- Fixed: headers containing Excel's escaped line break (`Received _x000D_ Amount`) were not recognised. POS net was taken as POS gross, which gave the wrong Net Diff (November 1-11 showed 13.08 instead of 8.942).
- Fixed: the POS status was written into the *Service Charge Type* column, overwriting it, and bank and POS status shared one cell per row.
- Fixed: duplicate headers (two `CARD_NO` / `TXN_AMOUNT` columns) made it pick the `=RIGHT()` formula column, so every row on the day was flagged (October 1-10: 27 flags).
- Fixed: one discrepancy was counted twice (bank row + POS row). The report now has one row per discrepancy.
- Fixed: the totals block could overwrite staff formulas. It now goes below all existing content, with both gross and net variance.
- Fixed: timing differences matched against rows that were already matched, and only looked at the adjacent tab.
- New: a written reason for every discrepancy, the Daily Summary tab, a severity column, staff remarks shown side by side, and a test suite.
