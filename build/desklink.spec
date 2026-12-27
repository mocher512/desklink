# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir build spec for DeskLink (Windows & Linux)."""
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
SRC = ROOT / "src"
VENDOR = ROOT / "vendor"

datas = [
    (str(ROOT / "config.example.json"), "."),
]
if VENDOR.exists():
    datas.append((str(VENDOR), "vendor"))

hiddenimports = [
    "paho.mqtt.client",
    "pystray",
    "PIL._tkinter_finder",
]
if sys.platform == "win32":
    hiddenimports.extend([
        "pystray._win32",
        "pycaw",
        "comtypes",
        "win32gui",
        "win32com.client",
        "screen_brightness_control",
        "pythonnet",
        "clr",
    ])
else:
    hiddenimports.extend([
        "dbus_fast",
        "dbus_fast.aio",
        "dbus_fast.service",
        "pystray._appindicator",
        "pystray._xorg",
    ])

a = Analysis(
    [str(SRC / "desklink" / "__main__.py")],
    pathex=[str(SRC)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "unittest"],
    noarchive=False,
)

# On Windows ensure _internal/sqlite3.dll always comes from Python's own DLLs/
# (otherwise PyInstaller may pick up HyperHDR's vendor/hyperhdr/bin/sqlite3.dll
# which lacks symbols required by Python's _sqlite3.pyd).
if sys.platform == "win32":
    py_sqlite = Path(sys.base_prefix) / "DLLs" / "sqlite3.dll"
    if py_sqlite.is_file():
        a.binaries = [
            b for b in a.binaries if b[0].replace("\\", "/").lower() != "sqlite3.dll"
        ]
        a.binaries.append(("sqlite3.dll", str(py_sqlite), "BINARY"))

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DeskLink" if sys.platform == "win32" else "desklink",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=(sys.platform != "win32"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="DeskLink" if sys.platform == "win32" else "desklink",
)
