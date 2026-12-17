# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for a standalone Windows build. onedir (not onefile) --
# more reliable for the pywebview+Tkinter combo, faster startup, and keeps
# individual files replaceable if a self-updater gets built later.
#
# Build with:  pyinstaller swtor_parser.spec --noconfirm
# (or just run build.ps1, which does this and zips the result)

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    # The three non-.py runtime data locations the app actually reads from
    # (confirmed via grep of Path(__file__).parent-style references):
    # web_ui/ (the pywebview UI), analysis/static/ (app.css is shared with the
    # main UI; the rest is the legacy standalone corpus browser), boss_definitions_bundled/ (every bundled boss encounter JSON).
    datas=[
        ('web_ui', 'web_ui'),
        ('analysis/static', 'analysis/static'),
        ('boss_definitions_bundled', 'boss_definitions_bundled'),
    ],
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
    [],
    exclude_binaries=True,
    name='DPS-Dynamic-Parse-System',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='assets/icon.ico',
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='DPS-Dynamic-Parse-System',
)

# Legal notices, placed at the TOP of the app folder (not inside PyInstaller's
# _internal/ with the data files) so a user who opens the install directory
# can find them. This is the one place both distribution routes share --
# build.ps1's zip, the CI release zip and installer.iss all package this
# folder -- so adding them here covers all three.
#   LICENSE                       this project (MIT)
#   NOTICE-CHILDREN-OF-NUL.md     attribution for the two CC BY-SA 4.0 boss files
#   licenses/CC-BY-SA-4.0.txt     the license text that notice points to
import os as _os
import shutil as _shutil

_app_dir = _os.path.join(DISTPATH, 'DPS-Dynamic-Parse-System')
for _src, _dest in (
    ('LICENSE', 'LICENSE'),
    ('NOTICE-CHILDREN-OF-NUL.md', 'NOTICE-CHILDREN-OF-NUL.md'),
    (_os.path.join('licenses', 'CC-BY-SA-4.0.txt'), _os.path.join('licenses', 'CC-BY-SA-4.0.txt')),
):
    _target = _os.path.join(_app_dir, _dest)
    _os.makedirs(_os.path.dirname(_target), exist_ok=True)
    _shutil.copyfile(_os.path.join(SPECPATH, _src), _target)
