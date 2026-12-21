# -*- mode: python -*-
# Windows 배포용 폴더형(onedir) 묶음 dist\SsakSsakKimchiDownloader\.
# 폴더형으로 바꾼 이유: 앱 안 업데이트가 설치 프로그램으로 파일을 바꾸고,
# 옛 파일을 목록(keep-list.txt)으로 정리할 수 있게 하려는 것이다.
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

ROOT = Path.cwd()
POT_DIR = Path(os.environ.get("SSAK_POT_BUNDLE_DIR", "potprovider"))
if not (POT_DIR / "node.exe").is_file() or not (POT_DIR / "server/build/ssak_guard.js").is_file():
    raise RuntimeError("pinned potprovider bundle is missing; run prepare_bundle.py first")

datas = [
    ("web_ui", "web_ui"),
    ("app.ico", "."),
    ("docs/licenses/pretendard", "docs/licenses/pretendard"),
    (str(POT_DIR), "potprovider"),
]
binaries = []
hiddenimports = ["clr", "yt_dlp_ejs"]
for package in ("webview", "pythonnet", "clr_loader"):
    d, b, h = collect_all(package)
    datas += d
    binaries += b
    hiddenimports += h
datas += collect_data_files("yt_dlp")
datas += collect_data_files("yt_dlp_ejs")
hiddenimports += collect_submodules("mutagen")

a = Analysis(
    ["main.py"],
    datas=datas,
    binaries=binaries,
    hiddenimports=hiddenimports,
    excludes=["playwright", "curl_cffi"],
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SsakSsakKimchiDownloader",
    console=False,
    upx=False,
    version="version_info.txt",
    icon="app.ico",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="SsakSsakKimchiDownloader",
)
