# -*- mode: python ; coding: utf-8 -*-
#
# Build:  pyinstaller SijilatAssistant.spec   ->   dist/SijilatAssistant/SijilatAssistant.exe
#
# Where things go in the built folder (appdirs_local.program_dir() is the .exe's own folder when packaged):
#
#   dist/SijilatAssistant/
#       SijilatAssistant.exe
#       _internal/            the bundled Python code and libraries (made by this build)
#       .env                  THE KEY FILE: put it here by hand, one line  GEMINI_API_KEY=<key>
#                             It is never bundled into the build, so the key is not baked into the program
#                             and each install can have its own. The app reads only this file.
#       data/                 created by the app on first start (cache, run logs, browser profiles,
#                             Firefox for automation, temporary files). Never bundled.
#
# Copy the whole SijilatAssistant folder to a place the user can write to (e.g. Documents or
# C:\SijilatAssistant), not Program Files and preferably not a OneDrive folder; the app checks this when it
# starts and explains it in plain words.

import os

a = Analysis(
    ['app_gui.py'],
    pathex=[],
    binaries=[],
    datas=[('assets', 'assets')],   # logo, icon (the app finds them via ui_theme.asset)
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # Large libraries that happen to be installed on the build PC but are never used by the app; leaving them
    # out keeps the download small (the v2.1 build was about 400 MB because torch was swept in)
    excludes=['torch', 'torchvision', 'torchaudio', 'tensorflow', 'scipy', 'sklearn', 'onnxruntime',
              'matplotlib', 'IPython', 'notebook', 'streamlit',
              # pulled in through optional imports only (checked: importing every app module loads none of them)
              'pandas', 'pyarrow', 'sqlalchemy', 'zmq', 'numpy', 'jedi'],
    noarchive=False,
    optimize=0,
)


def _private(dest):
    """The key file and the app's own data folder must never end up inside the build."""
    parts = dest.replace('\\', '/').split('/')
    return parts[-1] == '.env' or parts[0] in ('data', '.cache')


a.datas = [d for d in a.datas if not _private(d[0])]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='SijilatAssistant',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    # Start-up problems are shown in plain words by app_gui.startup(); no raw Python traceback dialogs
    disable_windowed_traceback=True,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='assets/app_icon.ico',   # Trust Circle 'tca' mark
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='SijilatAssistant',
)
