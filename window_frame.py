"""제목줄을 화면에서 직접 그리는 창. 이동 · 크기 조절 · 창 나누기 · 최대화는 윈도우에 맡긴다.

pywebview 의 frameless 는 테두리까지 없애서 크기 조절과 창 나누기가 안 되고 최대화하면 작업
표시줄을 덮는다. 여기서는 보통 창을 만든 뒤 제목줄이 차지하던 자리만 화면으로 돌려준다.
모든 함수는 창을 만든 UI 스레드에서 부른다."""
from __future__ import annotations

import ctypes
import logging
import os
from ctypes import wintypes

log = logging.getLogger("ssakssak")

# 작업 표시줄이 이 프로그램을 알아보는 이름. installer.iss 의 바로가기에도 같은 값을 적는다.
APP_USER_MODEL_ID = "SsakKimchi.VideoDownloader"
HTCAPTION, HTTOP = 2, 12

_WM_NCCALCSIZE, _WM_NCDESTROY, _WM_NCLBUTTONDOWN = 0x83, 0x82, 0xA1
_WM_WINDOWPOSCHANGING, _WM_WINDOWPOSCHANGED = 0x46, 0x47
_SWP_NOSIZE_NOMOVE = 0x0001 | 0x0002
_SM_CYSIZEFRAME, _SM_CXPADDEDBORDER = 33, 92
_SWP_FRAMECHANGED_ONLY = 0x0020 | 0x0001 | 0x0002 | 0x0004 | 0x0010    # 크기 · 위치 · 순서 · 초점은 그대로

class _WindowPos(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("after", wintypes.HWND), ("x", ctypes.c_int), ("y", ctypes.c_int),
                ("cx", ctypes.c_int), ("cy", ctypes.c_int), ("flags", wintypes.UINT)]


_procs: dict[int, object] = {}          # 윈도우가 부르는 동안 함수가 사라지지 않게 붙든다


def set_app_id() -> None:
    """작업 표시줄에서 실행 도구가 아니라 이 앱으로 묶이고 앱 아이콘이 보이게 한다."""
    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
        except (AttributeError, OSError):
            log.warning("app user model id was not set")


def client_top(window_top: int, default_top: int, maximized: bool, border: int) -> int:
    """화면이 시작할 높이. 최대화한 창은 테두리만큼 화면 밖으로 나가 있어 그만큼 안으로 들인다."""
    return min(default_top, window_top + border) if maximized else window_top


def extend_into_title_bar(hwnd: int) -> bool:
    """제목줄 자리를 화면에 돌려준다. 실패하면 윈도우 제목줄이 그대로 보인다."""
    user, common = ctypes.WinDLL("user32"), ctypes.WinDLL("comctl32")
    proc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, ctypes.c_size_t,
                                   ctypes.c_ssize_t, ctypes.c_size_t, ctypes.c_size_t)
    common.DefSubclassProc.restype = ctypes.c_ssize_t
    common.DefSubclassProc.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
    common.SetWindowSubclass.argtypes = [wintypes.HWND, proc_type, ctypes.c_size_t, ctypes.c_size_t]
    common.RemoveWindowSubclass.argtypes = [wintypes.HWND, proc_type, ctypes.c_size_t]
    user.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]
    for check in (user.IsZoomed, user.IsIconic, user.GetDpiForWindow):
        check.argtypes = [wintypes.HWND]
    last = {"normal": True, "restoring": False}

    def proc(window, message, wparam, lparam, _id, _data):
        if message == _WM_NCCALCSIZE and wparam:
            area = ctypes.cast(lparam, ctypes.POINTER(wintypes.RECT))     # NCCALCSIZE_PARAMS 의 첫 사각형
            top = area[0].top
            result = common.DefSubclassProc(window, message, wparam, lparam)
            dpi = user.GetDpiForWindow(window) or 96
            border = sum(user.GetSystemMetricsForDpi(i, dpi) for i in (_SM_CYSIZEFRAME, _SM_CXPADDEDBORDER))
            area[0].top = client_top(top, area[0].top, bool(user.IsZoomed(window)), border)
            return result
        if message == _WM_WINDOWPOSCHANGED:
            # WinForms 는 이전 크기로 돌아올 때 없앤 제목줄 높이를 더해 창을 다시 키운다. 윈도우가
            # 이미 맞는 크기로 돌려놓았으므로 그 요청의 크기와 위치만 무시한다.
            normal = not (user.IsZoomed(window) or user.IsIconic(window))
            last["restoring"], last["normal"] = normal and not last["normal"], normal
            try:
                return common.DefSubclassProc(window, message, wparam, lparam)
            finally:
                last["restoring"] = False
        if message == _WM_WINDOWPOSCHANGING and last["restoring"]:
            ctypes.cast(lparam, ctypes.POINTER(_WindowPos))[0].flags |= _SWP_NOSIZE_NOMOVE
        if message == _WM_NCDESTROY:
            common.RemoveWindowSubclass(window, callback, 1)
            _procs.pop(window, None)
        return common.DefSubclassProc(window, message, wparam, lparam)

    callback = proc_type(proc)
    if not common.SetWindowSubclass(hwnd, callback, 1, 0):
        return False
    _procs[hwnd] = callback
    user.SetWindowPos(hwnd, None, 0, 0, 0, 0, _SWP_FRAMECHANGED_ONLY)
    return True


def begin_move(hwnd: int, edge: int) -> None:
    """화면에서 누른 마우스를 윈도우의 창 이동(HTCAPTION) · 위쪽 크기 조절(HTTOP)로 넘긴다."""
    user = ctypes.WinDLL("user32")
    if not any(user.GetAsyncKeyState(key) & 0x8000 for key in (1, 2)):
        return                           # 그사이 버튼을 놓았으면 창이 마우스에 붙어 버린다
    point = wintypes.POINT()
    user.GetCursorPos(ctypes.byref(point))
    user.ReleaseCapture()
    user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
    user.PostMessageW(hwnd, _WM_NCLBUTTONDOWN, edge, (point.y & 0xFFFF) << 16 | (point.x & 0xFFFF))
