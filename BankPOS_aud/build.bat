@echo off
setlocal
cd /d "%~dp0"

echo.
echo ========================================
echo   Building Bank-POS Audit Tool (.exe)
echo ========================================
echo.

REM Find Python: "python" first, then the Windows launcher "py"
set PY=python
%PY% --version >nul 2>nul
if errorlevel 1 (
    set PY=py
    %PY% --version >nul 2>nul
    if errorlevel 1 (
        echo ERROR: Python was not found. Install it from python.org and tick "Add Python to PATH".
        goto :fail
    )
)

echo [1/3] Installing openpyxl and pyinstaller...
%PY% -m pip install --upgrade openpyxl pyinstaller
if errorlevel 1 (
    echo ERROR: pip install failed - check the internet connection.
    goto :fail
)

echo.
echo [2/3] Building single-file exe (takes 1-3 minutes)...
if exist dist\BankPOS_AuditTool.exe del /q dist\BankPOS_AuditTool.exe
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed --name BankPOS_AuditTool audit_gui.py
if errorlevel 1 (
    echo ERROR: PyInstaller failed - see the messages above.
    goto :fail
)

echo.
echo [3/3] Checking the result...
if not exist dist\BankPOS_AuditTool.exe (
    echo ERROR: PyInstaller finished but dist\BankPOS_AuditTool.exe was not created.
    goto :fail
)

echo.
echo ========================================
echo   Build complete!
echo   %CD%\dist\BankPOS_AuditTool.exe
echo ========================================
pause
exit /b 0

:fail
echo.
echo BUILD FAILED. Copy the red/error text above and send it to get help.
pause
exit /b 1
