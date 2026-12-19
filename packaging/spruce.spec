# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the Spruce desktop app. Same codebase as the Docker image."""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
ICON_DIR = ROOT / "packaging" / "icons"
icon = str(ICON_DIR / ("spruce.icns" if sys.platform == "darwin" else "spruce.ico"))

datas = collect_data_files("spruce") + collect_data_files("keeper")
hidden = collect_submodules("uvicorn") + [
    "spruce.desktop",
    "spruce.app",
    "spruce.config",
    "keeper",
    "pystray",
]

a = Analysis(
    [str(ROOT / "src" / "spruce" / "desktop.py")],
    pathex=[str(ROOT / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Spruce",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=icon if Path(icon).is_file() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Spruce",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="Spruce.app",
        icon=icon if Path(icon).is_file() else None,
        bundle_identifier="com.spruce.desktop",
        info_plist={"CFBundleName": "Spruce", "CFBundleShortVersionString": "1.0.0"},
    )
