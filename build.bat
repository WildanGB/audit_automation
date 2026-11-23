@echo off
REM ──────────────────────────────────────────────────────────
REM  Build Bank-POS Audit Tool as a single .exe
REM  Run this from the project folder (automate_excel_audit_tool)
REM ──────────────────────────────────────────────────────────

echo.
echo ========================================
echo   Building Bank-POS Audit Tool (.exe)
echo ========================================
echo.

REM 1. Install requirements
pip install openpyxl pyinstaller

REM 2. Build with PyInstaller
pyinstaller ^
    --noconfirm ^
    --onefile ^
    --windowed ^
    --name "BankPOS_AuditTool" ^
    --add-data "bank_pos_audit.py;." ^
    --icon "NONE" ^
    audit_gui.py

echo.
echo ========================================
echo   Build complete!
echo   .exe is at: dist\BankPOS_AuditTool.exe
echo ========================================
pause
