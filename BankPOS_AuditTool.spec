# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['C:/Users/Zephy/.gemini/antigravity/worktrees/BankPOS_aud/automate_excel_audit_tool/audit_gui.py'],
    pathex=[],
    binaries=[],
    datas=[('C:/Users/Zephy/.gemini/antigravity/worktrees/BankPOS_aud/automate_excel_audit_tool/bank_pos_audit.py', '.')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='BankPOS_AuditTool',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
