# Sijilat Assistant: To-Do List

Goal: a complete filing pipeline (intake, extraction, reconciliation, statutory checks,
review, browser filing, record keeping).

Work top to bottom. Builds made before the P0 fixes can put wrong data in front of the Ministry.

## P0: Fix before building anything new

- [x] Compressed upload copies are keyed by file content; old name-keyed copies deleted
- [x] Opinion is read from the report's own opinion heading, or reported as unknown for approval.
      This also fixed clean reports being read as "Qualified" ("unqualified opinion" matched).
- [x] Extraction results are cached after validation and approval
- [x] Income statement must add up to the printed net profit/loss
- [x] Equity + Liabilities must match the printed total
- [x] Boxes are re-read after filling; company name, resumed drafts and net result are checked
- [x] Guessed rows need approval
- [x] Current work committed (before these fixes)

### Still open from P0

- [ ] Run one real annual report and one postpone letter against live Sijilat (tested on mock pages only)
- [ ] Confirm how Sijilat labels its net profit/loss total, so that check stops asking when it should pass
- [ ] Upload step: if a document of the same type is already attached, the new file may not be uploaded
- [ ] Review filings made with earlier versions: opinion type and uploaded PDF
- [ ] Rebuild the .exe so it includes these fixes

## P1: Foundations

- [ ] Package layout: `intake/`, `extract/`, `reconcile/`, `rules/`, `filing/`, `ui/`
- [ ] `requirements.txt` with pinned versions, README, setup steps
- [ ] Settings file for audit firm name, firm CR, models, ports, file size limit (now hard-coded)
- [ ] Remove year-specific wording and the fixed year dropdown
- [ ] Tests: golden extractions for the sample reports, and saved Sijilat pages as a mock portal
- [ ] Log files per run, screenshot and Playwright trace on failure
- [ ] Replace fixed sleeps and positional selectors (`selects.nth(0..4)`) with page objects
- [ ] Replace thread exception injection used by Terminate with a cooperative cancel flag
- [ ] Stop committing `dist/` to git; publish builds as GitHub releases
- [ ] Do not ship `.env` next to the .exe; keep the API key in Windows Credential Manager

## P2: Accounting reconciliation

- [ ] Extract both years, plus changes in equity, cash flows and the relevant notes
- [ ] Balance sheet balances; subtotals add up (both years)
- [ ] Net profit ties to the movement in retained earnings
- [ ] Equity statement closing balances tie to the balance sheet
- [ ] Cash flow closing cash ties to the balance sheet
- [ ] Notes tie to face figures
- [ ] PDF prior year ties to the comparatives Sijilat already holds (flag restatements)
- [ ] Editable mapping table (report line to Sijilat row) with per-client memory, replacing `SYNONYM_GROUPS`
- [ ] Confidence score and source page for every figure
- [ ] Decimals (BHD has three) and non-BHD currencies handled explicitly
- [ ] Optional: trial balance import (Excel, accounting software) reconciled to the audited FS
- [ ] Reconciliation workpaper export (Excel/PDF)

## P3: MOIC statutory rule checks

Rules go in a versioned data file: rule, legal source, effective date, severity (block or warn),
and who last verified it. An auditor must confirm each against the current law or MOIC notice.

- [ ] Filing deadline: 6 months after year end (Sijilat FAQ). Confirm exceptions by company type.
- [ ] Postponement letter eligibility: one time only; reportedly not accepted for Economic
      Substance entities since March 2024
- [ ] Statutory reserve: 10% of net profit, may stop at 50% of paid-up capital (Art. 224;
      check articles of association and company type)
- [ ] Accumulated losses against capital: confirm thresholds and required actions (not verified)
- [ ] Required signatories by company type
- [ ] Shareholders' resolution appointing the auditor attached (reportedly required since 2023)
- [ ] Audit report date after year end, signed, not before the FS approval date
- [ ] Opinion type, going concern and emphasis of matter flags
- [ ] CR number, company name and year consistent across all documents
- [ ] Upload limits: file size, page count, readable after compression
- [ ] Penalty exposure shown only from an official schedule (secondary sources disagree)

## P4: Browser automation

- [ ] Explicit step state machine with safe resume
- [ ] Detect session expiry at every step, in both flows
- [ ] Detect an existing draft or earlier filing for the same CR and year
- [ ] Dry-run mode that fills nothing and reports what it would do
- [ ] Detect Sijilat page changes early and stop with a clear message
- [ ] Batch queue: many clients per eKey login, one failure does not stop the rest
- [ ] Save the review page as PDF; after a person submits, capture the reference number
- [ ] Keep the final SUBMIT manual
- [ ] Close the debugging port when finished (any local program can drive the logged-in window)

## P5: Product features

- [ ] Review screen: PDF page beside extracted figures, editable, approve before filing
- [ ] Preparer and reviewer approval, with an audit trail
- [ ] Client register: CR, year end, company type, status, history
- [ ] Deadline dashboard and reminders
- [ ] Generate postponement/extension letters from the client register
- [ ] Missing document chase list and client email drafts (sent only after approval)
- [ ] Bulk folder import with automatic document classification
- [ ] Arabic reports and letters
- [ ] User accounts and roles, shared database instead of per-PC cache
- [ ] Installer, code signing, auto-update, in-app error reporting

## P6: Compliance and security

- [ ] Client financial data goes to Gemini: use a paid tier whose terms exclude training,
      get client consent, and check Bahrain PDPL rules on cross-border transfer
- [ ] Check Sijilat terms of use on automation (nothing found in a quick search)
- [ ] Encrypt cached client data and set a retention period
- [ ] Keep client PDFs out of the code folder and OneDrive sync unless that is intended

## Later, if useful

- [ ] Economic Substance Return, VAT and DMTT deadline tracking
- [ ] Year-on-year analytics and unusual movement flags
- [ ] Other MOIC services on Sijilat (CR renewal checks)

## Suggested order

1. All of P0
2. Tests, settings and logging from P1
3. Review screen and client register
4. Reconciliation, then the rules engine
5. Batch filing and receipts
6. Packaging and multi-user

## Sources for P3 (secondary unless noted; verify before encoding)

- Sijilat FAQ (official): https://www.sijilat.bh/faq.aspx?id=manage
- Postponement letters and ESR entities: https://gccbdi.org/legal-updates/deadline-reminder-submission-audited-financial-statements-and-non-acceptance
- Commercial Companies Law text: https://www.wipo.int/wipolex/en/legislation/details/7318
- MOIC legal requirements for companies: https://www.moic.gov.bh/sites/default/files/2021-10/amended%20Legal%20Requirements%20Relating%20to%20Companies%202-Sep28_0.pdf
