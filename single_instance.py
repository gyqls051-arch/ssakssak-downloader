"""싹싹다운로더 단일 실행 잠금. pywebview 앱이라 Qt 없이 Windows named mutex 만 쓴다."""
from __future__ import annotations

import os

# installer.iss 의 MyAppMutex(Local\ 뒤의 이름)와 같아야 한다(앱 안 업데이트 때 설치 프로그램이 앱이 끝나기를 기다린다).
# SSAK_DOWNLOADER_INSTANCE_KEY 는 시험용: 실제로 쓰는 앱 창을 건드리지 않고 설치·다시 켜기를 시험할 때만 다른 이름을 준다.
# 기본 이름은 공개 1.11.x/1.12.0 이 쓰던 값과 같다. 새 설치 프로그램이 옛 실행 중 앱도 기다릴 수 있게 바꾸지 않는다.
INSTANCE_KEY = os.environ.get("SSAK_DOWNLOADER_INSTANCE_KEY") or "SsakSsakKimchiDownloader.Application"
ERROR_ALREADY_EXISTS = 183


def acquire(key: str = INSTANCE_KEY):
    """단일 실행 잠금을 잡는다. 이미 있으면 None. Windows 가 아니면 항상 새 잠금 객체를 돌려준다."""
    if os.name != "nt":
        return object()
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel.CreateMutexW(None, False, "Local\\" + key)
    if not handle:
        raise OSError("Cannot establish application instance lock")
    return handle if ctypes.get_last_error() != ERROR_ALREADY_EXISTS else None
