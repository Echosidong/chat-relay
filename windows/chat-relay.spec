# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for single-file GUI-less chat-relay.exe on Windows 10/11."""

from pathlib import Path

SPEC_DIR = Path(SPECPATH).resolve()
ROOT_DIR = SPEC_DIR.parent
SRC_DIR = ROOT_DIR / "src"

a = Analysis(
    [str(SRC_DIR / "win_daemon.py")],
    pathex=[str(SRC_DIR)],
    binaries=[],
    datas=[],
    hiddenimports=["config", "splitter", "state", "win32_backend"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "unittest",
        "pydoc",
        "doctest",
        "xmlrpc",
        "http",
        "email",
        "multiprocessing",
        "asyncio",
        "concurrent",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="chat-relay",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(SPEC_DIR / "chat-relay.ico"),
)
