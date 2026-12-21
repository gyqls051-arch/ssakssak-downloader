"""앱 안 업데이트에서 '이 앱만의 값'. publisher_update.py 는 앱마다 같은 파일이고, 이 파일만 앱마다 다르다.

여기에는 이름·저장소·파일 이름·공개키와, 이 앱이 '설치판인지' 알아보는 방법만 둔다. 확인·내려받기·설치 파일 실행 규칙은 전부
publisher_update.py 에 있다. 공개키는 개인키에서 나온 값이라 숨길 필요가 없다. 개인키는 저장소에도 GitHub 비밀값에도 두지 않고
오너 PC 에만 있다(채우는 절차: docs/AUTOMATIC-UPDATES.md).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

GITHUB_OWNER = "gyqls051-arch"
GITHUB_REPO = "ssakssak-downloader"
PRODUCT = "SsakSsakKimchiDownloader"  # 서명한 목록 안의 제품 이름. 다른 앱 목록은 이 앱이 받아들이지 않는다
REPOSITORY = f"{GITHUB_OWNER}/{GITHUB_REPO}"
ASSET_NAME = "SsakSsakKimchiDownloader-Setup.exe"  # 릴리스에 올리는 설치 파일 이름(고정). installer.iss 의 OutputBaseFilename 과 같다
EXE_NAME = "SsakSsakKimchiDownloader.exe"  # 설치 폴더 안의 앱 실행 파일 이름
CHANNEL_URL = f"https://raw.githubusercontent.com/{REPOSITORY}/main/updates/stable-v2.json"
# 64자리 16진수 Ed25519 공개키. 비어 있으면 앱 안 업데이트 꺼짐(다운로드 페이지 열기로만 동작).
# 공개 1.11.x/1.12.0 에 들어 있던 옛 열쇠는 다시 쓰지 않는다. 그 판은 서명된 목록을 helper 방식으로 설치하므로,
# 같은 열쇠로 서명하면 안전하지 않은 옛 설치 경로가 다시 살아난다. 새 열쇠를 만들고, 공개 1.11.x/1.12.0 은
# 한 번 릴리스 페이지에서 새 설치 파일을 직접 받게 한다.
PUBLIC_KEY = "551519508aaf1f4e3a30212c6476cc3c9ad7b997985a610a739b01c21d2f8104"
# 설치 프로그램(Inno)에 넘기는 인자. 오류 창을 숨기지 않는다(/SUPPRESSMSGBOXES 없음): 파일이 잠기면 '다시 시도'를 사용자가 고른다.
SETUP_ARGS = ("/SILENT", "/NORESTART", "/CLOSEAPPLICATIONS")
RELAUNCH_FLAG = "/RELAUNCH={}"  # 설치가 끝나면 설치 프로그램이 앱을 다시 켜게 하는 인자({} 는 normal 또는 minimized)
# 설치 프로그램이 모든 파일을 놓고 옛 파일 정리까지 마친 맨 끝에 설치 폴더에 남기는 완료 표시(안에 버전 글자). installer_common.iss 와 같은 이름
INSTALL_MARKER = "install-complete.txt"


def install_kind() -> str:
    """'installed'(설치판) · 'portable'(무설치 exe) · 'dev'(소스 실행).

    설치판 = 앱 실행 파일 옆에 Inno 제거 프로그램 짝(unins???.exe + .dat, 번호는 무관)이 있는 경우.
    """
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return "dev"
    try:
        exe = Path(sys.executable).resolve(strict=True)
    except OSError:
        return "dev"
    if exe.name != EXE_NAME:
        return "dev"
    try:
        paired = any(item.with_suffix(".dat").is_file() for item in exe.parent.glob("unins[0-9][0-9][0-9].exe"))
    except OSError:
        paired = False
    return "installed" if paired else "portable"
