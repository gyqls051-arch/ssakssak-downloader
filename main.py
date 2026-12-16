# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-only
"""싹싹김치 비디오 다운로더 - 유튜브·인스타·비메오·틱톡 등 1800+ 사이트 지원 GUI

구조
----
- 상수/유틸    : 앱 메타데이터, 순수 함수
- 서비스 계층  : VideoAnalyzer / Downloader / UpdateChecker / FfmpegInstaller / Settings
                 (UI 비의존, 테스트 가능)
- UI 계층      : pywebview + web_ui/index.html (디자인·상태는 JS),
                 Api 클래스가 JS ↔ 파이썬 브리지 (window.pywebview.api)

사이드 이펙트는 서비스 계층과 Api 에 격리하고, UI(JS)는 콜백으로 결과만 받는다.
"""

from __future__ import annotations

import base64
from collections import deque
import contextlib
import errno
import functools
import hashlib
import http.client
import ipaddress
import io
import json
import logging
import logging.handlers
import math
import os
import re
import queue
import secrets
import shutil
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import weakref
import webbrowser
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

# Windows 의 tempfile 은 쓰기가 막힌 폴더(권한·랜섬웨어 방지)에서 이름을 바꿔 가며 약 21억 번
# 다시 시도해 사실상 멈춘다. 저장·목록·설정이 모두 쓰므로 여기서 줄여 바로 실패하게 한다.
tempfile.TMP_MAX = 100

# 한글 Windows 의 출력은 cp949 라 '—' 같은 글자를 못 쓴다. 로그 한 줄 때문에 앱이 켜지다 꺼지지 않게 한다.
# 창만 있는 exe 는 출력이 None 인데, 그대로 두면 pywebview 가 빈 출력을 cp949 로 연다.
for _name in ("stdout", "stderr"):
    if getattr(sys, _name) is None:
        setattr(sys, _name, open(os.devnull, "w", encoding="utf-8"))
    elif hasattr(getattr(sys, _name), "reconfigure"):
        getattr(sys, _name).reconfigure(errors="backslashreplace")

# ============================================================
#  다운로드 엔진(yt-dlp) 선택  ※ 반드시 `import yt_dlp` 보다 앞
# ============================================================
# 기본은 서명된 PyInstaller 앱 안의 requirements-lock 엔진이다. 사용자가 설정에서
# 명시적으로 새로 고친 엔진만, publisher 서명 manifest·휠 해시·압축 구조·추출물
# 해시·별도 프로세스 probe까지 통과한 뒤 다음 실행부터 활성화한다. 폴더가 있기만
# 한 외부 Python 코드는 절대 로드하지 않는다.
_ENGINE_APP_ID = "SsakSsakKimchiDownloader"   # APP_ID 와 동일 (아래에서 검증)
ENGINE_VERSION_FILE = "engine_version.txt"
ENGINE_CURRENT_FILE = "current.txt"
BUNDLED_ENGINE_VERSION = "2026.12.12"
EXTERNAL_ENGINE_LOADING_ENABLED = True
SIGNED_ENGINE_LOADING_ONLY = True
ENGINE_AUTO_UPDATE_ENABLED = False       # 자동·백그라운드 갱신은 계속 금지한다


# ── 유튜브 PO Token 공급자 (SABR 대응) ─────────────────────
# 유튜브가 SABR 스트리밍을 강제하면서, PO Token 없이는 어떤 재생 클라이언트로도
# 실제 스트림을 받을 수 없다(포맷 목록이 비거나, 받아도 10MB 즈음 403 Forbidden).
# bgutil POT 공급자를 로컬 HTTP 서버로 띄우고 yt-dlp 플러그인이 토큰을 받아온다.
# 번들 구성: potprovider/{node.exe, server/build/ssak_guard.js, server/node_modules,
#                        plugin/bgutil/yt_dlp_plugins/extractor}
# 서버 진입점은 pot_guard/ssak_guard.js 하나만 쓴다.
# 포트는 OS 가 매번 정하고, 인증 토큰은 인스턴스마다 새로 만든다.
POT_ENTRYPOINT = ("server", "build", "ssak_guard.js")
POT_HOST = "127.0.0.1"
# 서버가 없을 때 플러그인에 넘기는 주소. 생략하지 않고 항상 명시하며,
# 아래 transport 가 연결 전에 반드시 거부하는 주소여야 한다.
POT_UNAVAILABLE_URL = f"http://{POT_HOST}:0"
POT_STARTUP_TIMEOUT = 25.0        # 서버 기동 대기 상한(초)
# yt-dlp 는 등록한 폴더(plugin)의 '각 하위 항목'(bgutil) 아래에서 yt_dlp_plugins 를 찾는다.
POT_PLUGIN_PACKAGE = ("bgutil", "yt_dlp_plugins", "extractor")
POT_PLUGIN_VERSION = "1.3.1"
# 로드를 허용하는 플러그인 전부. prepare_bundle.py 의 PLUGIN_FILES 와 같아야 한다(release_gate 가 검사).
POT_PLUGIN_FILES = {
    "getpot_bgutil.py": "9f483b375be590d0e7dbfdf11a702a9324247c39cae072f3cd0ca34913766ce9",
    "getpot_bgutil_http.py": "af05a9eeb7a96a132fe79083b7e5f292d3115432eb5f557bfb8373a13be09501",
}


def _engine_store_dir() -> Path:
    """서명 검증을 통과한 갱신 엔진을 보관하는 앱 소유 폴더."""
    local = os.environ.get("LOCALAPPDATA")
    return Path(local or Path.home()) / _ENGINE_APP_ID / "engine"


def _engine_versions_dir() -> Path:
    return _engine_store_dir() / "versions"


def _read_engine_target() -> str | None:
    """활성화 포인터를 읽는다. 버전 문자열 외의 경로 입력은 아예 받지 않는다."""
    try:
        version = (_engine_store_dir() / ENGINE_CURRENT_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        publisher_update.version_tuple(version)
    except ValueError:
        return None
    return version


class _EngineFinder:
    """yt_dlp/yt_dlp_ejs 임포트만 검증된 엔진 payload로 돌리는 메타 경로 파인더.

    PyInstaller 배포본에서는 sys.path 를 앞에 끼워 넣어도 FrozenImporter 가
    번들 모듈을 먼저 집어간다. 그래서 meta_path 맨 앞에서 두 패키지만 낚아챈다.
    엔진 payload는 활성화 전에 전체 파일 해시를 다시 검증했으며, 실행 중에는
    바꾸지 않고 다음 실행에서만 교체한다."""

    def __init__(self, root: Path):
        self._root = [str(root)]

    def find_spec(self, fullname, path=None, target=None):
        top = fullname.split(".", 1)[0]
        if top not in ("yt_dlp", "yt_dlp_ejs"):
            return None
        from importlib.machinery import PathFinder
        return PathFinder.find_spec(
            fullname, self._root if fullname == top else path, target)


def _verified_external_engine() -> tuple[Path, str] | None:
    """다음 실행용으로 활성화된 엔진만 전수 검증 뒤 반환한다.

    어떤 검증이라도 실패하면 예외를 밖으로 던지지 않고 번들 엔진으로 되돌아간다.
    포인터를 지우지는 않는다(진단·재시도는 사용자 설정에서). 실행 중인 앱을
    죽이는 결과만은 피해야 하므로 fallback 이 자동 rollback 역할을 한다."""
    if not EXTERNAL_ENGINE_LOADING_ENABLED or not SIGNED_ENGINE_LOADING_ONLY:
        return None
    version = _read_engine_target()
    if version is None:
        return None
    try:
        if publisher_update.version_tuple(version) < publisher_update.version_tuple(BUNDLED_ENGINE_VERSION):
            return None
        root = _engine_versions_dir() / version
        verified = publisher_update.verify_installed_engine(
            root, expected_version=version, minimum=BUNDLED_ENGINE_VERSION,
            enforce_expiry=False)
        if verified.requires["bgutil"] != POT_PLUGIN_VERSION:
            raise ValueError("Engine application compatibility mismatch")
        return root / "payload", version
    except Exception as exc:
        global _ENGINE_BOOT_ERROR
        _ENGINE_BOOT_ERROR = type(exc).__name__
        return None


def _activate_engine() -> tuple[Path, str] | None:
    selected = _verified_external_engine()
    if selected is None:
        return None
    sys.meta_path.insert(0, _EngineFinder(selected[0]))
    return selected


def _disable_external_engine() -> None:
    """활성화한 외부 엔진 finder와 부분 import를 제거해 번들 엔진으로 돌아간다."""
    sys.meta_path[:] = [finder for finder in sys.meta_path
                        if not isinstance(finder, _EngineFinder)]
    for name in list(sys.modules):
        if (name in ("yt_dlp", "yt_dlp_ejs") or name.startswith("yt_dlp.")
                or name.startswith("yt_dlp_ejs.")):
            sys.modules.pop(name, None)


def _import_ytdlp_with_fallback():
    """갱신 엔진 import가 시작 단계에서 실패하면 같은 실행에서 번들 엔진을 쓴다."""
    global _ENGINE_BOOT_ERROR, _ENGINE_SELECTION, _ENGINE_PATH, _ENGINE_SELECTED_VERSION
    try:
        return __import__("yt_dlp")
    except Exception as exc:
        if _ENGINE_SELECTION is None:
            raise
        _ENGINE_BOOT_ERROR = type(exc).__name__
        _disable_external_engine()
        _ENGINE_SELECTION = None
        _ENGINE_PATH = None
        _ENGINE_SELECTED_VERSION = None
        return __import__("yt_dlp")


def _engine_probe_entry(argv) -> int:
    """새 엔진 payload만 import 해 보는 격리 프로세스 진입점.

    결과는 파일로만 돌려준다(windowed exe 는 stdout 이 없을 수 있다). 이 진입점은
    yt_dlp/webview 를 import 하기 전에 처리하며, 성공 여부와 버전·의존성 일치 값만
    부모가 해석한다."""
    result = {"ok": False, "version": "", "ejs": "", "node": "", "pot": False, "error": "bad arguments"}
    output = None
    try:
        if len(argv) != 8:
            return 2
        output, root, expected, expected_ejs, node, plugin_root = argv[2:8]
        result["error"] = ""
        sys.meta_path.insert(0, _EngineFinder(Path(root)))
        sys.dont_write_bytecode = True
        import yt_dlp
        import yt_dlp_ejs
        import yt_dlp_ejs.yt.solver
        from yt_dlp import globals as g, plugins
        g.plugin_dirs.value = [plugin_root]
        if not g.all_plugins_loaded.value:
            plugins.load_all_plugins()
        import yt_dlp.dependencies as dependencies
        from yt_dlp.extractor.youtube.jsc._builtin import vendor
        from yt_dlp.extractor.youtube.pot._registry import _pot_providers
        from yt_dlp.utils._jsruntime import NodeJsRuntime

        errors = []
        version = str(getattr(yt_dlp.version, "__version__", ""))
        ejs_version = str(getattr(yt_dlp_ejs, "version", ""))
        if version != expected:
            errors.append("yt-dlp version")
        if ejs_version != expected_ejs:
            errors.append("ejs version")
        if getattr(dependencies, "yt_dlp_ejs", None) is None:
            errors.append("ejs dependency")
        if tuple(str(vendor.VERSION).split(".")[:2]) != tuple(expected_ejs.split(".")[:2]):
            errors.append("solver version")
        try:
            scripts = {"yt.solver.core.min.js": yt_dlp_ejs.yt.solver.core(),
                       "yt.solver.lib.min.js": yt_dlp_ejs.yt.solver.lib()}
            for name, code in scripts.items():
                if hashlib.sha3_512(code.encode()).hexdigest() != vendor.HASHES.get(name):
                    errors.append("solver hash")
        except Exception:
            errors.append("solver unreadable")

        runtime_info = NodeJsRuntime(path=node).info
        node_version = runtime_info.version if runtime_info is not None else ""
        if (runtime_info is None or not runtime_info.supported
                or os.path.realpath(runtime_info.path) != os.path.realpath(node)):
            errors.append("node runtime")
        ydl = yt_dlp.YoutubeDL({
            "quiet": True, "no_warnings": True,
            "js_runtimes": {"node": {"path": node}}, "remote_components": []})
        runtime = ydl._js_runtimes.get("node")
        configured = runtime.info if runtime is not None else None
        if configured is None or not configured.supported:
            errors.append("runtime configuration")
        providers = {cls.PROVIDER_NAME for cls in _pot_providers.value.values()
                     if str(getattr(cls, "__module__", "")).startswith("yt_dlp_plugins.")}
        pot_ok = providers == {"bgutil:http"}
        if not pot_ok:
            errors.append("pot provider")
        result.update({"version": version, "ejs": ejs_version, "node": node_version,
                       "pot": pot_ok, "error": "; ".join(errors)[:240]})
        result["ok"] = not errors
    except Exception as exc:
        result["error"] = (type(exc).__name__ + ": " + str(exc))[:240]
    if output:
        try:
            target = Path(output)
            temporary = target.with_name(target.name + ".tmp")
            temporary.write_text(json.dumps(result, separators=(",", ":")), encoding="ascii")
            os.replace(temporary, target)
        except Exception:
            pass
    return 0


# 격리 probe는 엔진 활성화나 일반 모듈 import보다 먼저 끝낸다.
if len(sys.argv) > 1 and sys.argv[1] == "--engine-probe":
    raise SystemExit(_engine_probe_entry(sys.argv))


# publisher_update 는 yt_dlp 를 import 하지 않으므로 엔진 선택 전에 올려도 된다.
import publisher_update

_ENGINE_BOOT_ERROR = ""
_ENGINE_SELECTION = _activate_engine()
_ENGINE_PATH = str(_ENGINE_SELECTION[0]) if _ENGINE_SELECTION is not None else None
_ENGINE_SELECTED_VERSION = _ENGINE_SELECTION[1] if _ENGINE_SELECTION is not None else None

import webview
import window_frame

yt_dlp = _import_ytdlp_with_fallback()

# 단위 테스트나 예외적인 최소 stub이 download()만 제공할 때도 기존 경로를 쓸 수
# 있게, 모듈 import 시점의 정상 구현을 기억한다. 실제 앱에서는 extract_info()로
# 재생목록 항목별 결과를 받는다.
_YTDLP_STOCK_DOWNLOAD = getattr(yt_dlp.YoutubeDL, "download", None)


# ============================================================
#  메타데이터 / 설정
# ============================================================

APP_TITLE = "싹싹김치 비디오 다운로더"
APP_VERSION = "1.11.9"
# APP_ID 는 로그/ffmpeg 캐시/config.json 폴더 경로(%LOCALAPPDATA%\<APP_ID>)에
# 쓰인다. 브랜드 식별자라 한 번 정하면 유지한다(바꾸면 기존 사용자 데이터 고아).
APP_ID = "SsakSsakKimchiDownloader"
# 엔진 로더는 import 순서상 APP_ID 보다 먼저 정의돼야 해서 문자열을 따로 갖는다.
# 둘이 어긋나면 갱신본을 못 찾으므로 여기서 못 박아 둔다.
assert _ENGINE_APP_ID == APP_ID, "엔진 로더의 APP_ID 가 어긋났습니다"

# HTTP User-Agent 는 반드시 ASCII 여야 한다(헤더는 latin-1). 한글 APP_TITLE 을
# 넣으면 UnicodeEncodeError 로 모든 요청이 실패하므로 ASCII APP_ID 를 쓴다.
HTTP_UA = f"{APP_ID}/{APP_VERSION}"

# 첫 실행 때 보여 주는 이용 안내의 버전. 본문은 web_ui/index.html 의 '이용 안내 모달'에
# 있다. 본문을 바꾸면 이 버전을 올려 한 번 더 보여 준다. 사용 조건에 대한 동의가 아니다.
TOS_VERSION = "2"

# 광고 배너 링크는 정확히 고정된 OFFCUT 주소만 연다
# (배너 이미지는 web_ui/ 에 로컬 번들 — banner.png 등).
PROMO_URL = "https://www.offcut.dev/"

# 업데이트 채널. 브랜드 격리를 위해 OFFCUT 과 무관한 별도(가능하면 별도 계정/조직)
# 공개 저장소에 version.json 을 올리고 아래 <your-account> 자리를 채우세요.
# <your-account> 가 남아 있으면 업데이트 체크를 건너뜁니다(=배포 전 안전 기본값).
VERSION_INFO_URL = "https://raw.githubusercontent.com/gyqls051-arch/ssakssak-downloader/main/version.json"
VERSION_CHECK_TIMEOUT = 3.0   # 초
VERSION_JSON_MAX_BYTES = 10_000  # 응답 크기 제한 (메모리 보호)
# 설치본(.exe)이 올라가는 릴리스 저장소. 앱이 스스로 새 버전을 받을 때
# 이 저장소의 릴리스 API 에서 v<버전> 태그의 에셋을 찾는다(AppUpdater).
# version.json 과 같은 저장소여야 한다.
GITHUB_RELEASE_REPO = "gyqls051-arch/ssakssak-downloader"
CANONICAL_SETUP_NAME_FMT = "SsakSsakKimchiDownloader-Setup-v{version}.exe"
TRUSTED_UPDATE_HOSTS = frozenset({
    "github.com", "api.github.com", "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})
# FFmpeg는 배포 승인 때 immutable release tag/URL과 archive·추출 EXE의
# size/SHA-256을 독립적으로 확인해 모두 채운다. 하나라도 비어 있으면 기존 cache를
# 포함해 어떤 ffmpeg.exe도 실행하지 않는다. mutable "latest"는 허용하지 않는다.
FFMPEG_RELEASE_TAG = "ffmpeg-mirror-n9.1-20261215"
FFMPEG_UPSTREAM_TAG = "autobuild-2026-12-15-12-47"
FFMPEG_ASSET_NAME = "ffmpeg-n9.1-36-g6a99270c64-win64-lgpl-9.1.zip"
FFMPEG_ARCHIVE_URL = "https://github.com/gyqls051-arch/ssakssak-downloader/releases/download/ffmpeg-mirror-n9.1-20261215/ffmpeg-n9.1-36-g6a99270c64-win64-lgpl-9.1.zip"
FFMPEG_ARCHIVE_SIZE = 177979793
FFMPEG_ARCHIVE_SHA256 = "2dadbe8959a1f8cef4db6479f626a0845593c41b3904e94a06bc775ca3d38b2d"
FFMPEG_EXECUTABLE_SIZE = 138044928
FFMPEG_EXECUTABLE_SHA256 = "c70380f5d1423eff997a1a3a7e7776624fb2e6d4a169d7acc4652e27bdb3c86e"
# 1.11.9 까지 앱이 설치한 예전 GPL 빌드의 EXE (크기, SHA-256). 다시 내려받지 않는다.
# 이미 설치된 것만 새 빌드를 받을 때까지 쓰고, 새 빌드가 확인되면 지운다.
FFMPEG_LEGACY_EXECUTABLES = (
    (169953792, "0d6723a630f018591ef4cacab6386bbd3f8996ea638a1b19674e0c5b5a0b8553"),
    (169039360, "6a7f66957267ebe36c087036fa5e3e507c05c3b666416f3b5c2c8ba5de15bf96"),
)
# 파일 이름에 쓸 수 없는 글자라 실제로 있을 수 없는 경로다.
NO_FFMPEG = "<no-verified-ffmpeg>"
# MP4 호환 변환에 쓰는 H.264 인코더와 시도 순서. LGPL 빌드에는 libx264 가 없다.
# h264_mf 는 품질값을 빼면 화질이 크게 떨어지고, 프로필은 글자가 아니라 숫자만 받는다.
MP4_H264_ENCODERS = (
    ("-c:v:0", "h264_mf", "-hw_encoding", "0", "-rate_control", "quality",
     "-quality", "70", "-profile:v:0", "100"),
    ("-c:v:0", "libopenh264", "-rc_mode", "off", "-profile:v:0", "high"),
)
# 상업 릴리스 코드서명 인증서의 SHA-1 thumbprint를 대문자·공백 없이 넣는다.
# 비어 있으면 자동 설치는 fail-closed로 중단된다. 인증서 발급 후 앱/Setup을 모두
# 같은 인증서로 서명하고 이 목록을 릴리스 빌드에서 반드시 채워야 한다.
TRUSTED_SIGNER_THUMBPRINTS: tuple[str, ...] = ()
# 원격 version.json은 아직 독립 서명되지 않았으므로 killswitch는 신뢰하지 않는다.
REMOTE_KILLSWITCH_ENABLED = False
# 모든 yt-dlp 요청은 urllib 단일 handler, public-IP socket pinning, redirect 검사를
# 거친다. 이 경계를 만들 수 없는 curl_cffi/WebSocket/external downloader는 거부한다.
SECURE_YTDLP_TRANSPORT_ENABLED = True

# 화질 라벨 → 높이(px). None=최고화질 자동, -1=음성만
QUALITY_TABLE: list[tuple[str, int | None]] = [
    ("최고화질 (자동)", None),
    ("4320p (8K)",     4320),
    ("2160p (4K)",     2160),
    ("1440p (2K)",     1440),
    ("1080p (FHD)",    1080),
    ("720p (HD)",       720),
    ("480p",            480),
    ("360p",            360),
    ("음성만 (MP3)",    -1),
]

# 출력 포맷 라벨 → 컨테이너
FORMAT_TABLE: list[tuple[str, str]] = [
    ("MP4 (호환성 우선)",    "mp4"),
    ("MKV (최고화질·무손실)", "mkv"),
]

# 일반 동영상 링크 인식 (http/https). yt-dlp 가 지원하는 1800+ 사이트를 모두
# 시도할 수 있도록, 유튜브 전용이 아니라 모든 http(s) URL 을 받아들인다.
URL_RE = re.compile(r"^https?://[^\s]+", re.IGNORECASE)
MAX_URL_LENGTH = 4096
JOB_ID_RE = re.compile(r"^d[a-f0-9-]{16,64}$", re.IGNORECASE)
MAX_ACTIVE_DOWNLOADS = 3
ANALYSIS_TTL_SECONDS = 10 * 60
MAX_ANALYSIS_CONTEXTS = 32
SHUTDOWN_TIMEOUT_SECONDS = 8.0
COOKIE_BROWSERS = frozenset({
    "chrome", "edge", "whale", "brave", "firefox", "vivaldi", "opera",
})
MEDIA_EXTENSIONS = frozenset({
    ".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".opus", ".ogg",
    ".flac", ".wav", ".aac", ".mov", ".avi", ".ts", ".m2ts",
})

VIDEO_EXTENSIONS = frozenset({".mp4", ".mkv", ".webm", ".mov", ".avi", ".ts", ".m2ts"})

# 다운로드 목록 영속화. config.json 과 분리해 두어 목록이 커져도 앱 설정 읽기가
# 느려지지 않게 한다. URL 은 재시도에 필요한 값만 남기고 토큰·쿠키성 매개변수는
# 저장하지 않는다.
HISTORY_SCHEMA_VERSION = 1
MAX_HISTORY_ITEMS = 500
HISTORY_THUMB_MAX_BYTES = 256 * 1024
HISTORY_FLAGS = ("damaged", "compat_failed", "without_ffmpeg")     # Downloader 의 같은 이름 속성
RECOVERY_MISSING = ("보관해 둔 파일을 찾을 수 없습니다. 저장 드라이브가 연결되어 있는지 확인하거나 "
                    "다시 받아 주세요")
HISTORY_REMOVE_FAILED = ("목록 파일을 저장하지 못해 지우지 못했습니다. "
                         "디스크 여유 공간을 확인하고 다시 눌러 주세요")
HISTORY_ACTIVE_STATUSES = frozenset({"queued", "downloading", "merging", "retry"})
HISTORY_STATUSES = HISTORY_ACTIVE_STATUSES | frozenset({"done", "error", "cancelled", "interrupted"})

# 공용 ssak_update.py v1.2.0 과 같은 사용자 알림 정책 값.
UPDATE_SNOOZE_DAYS = 7
UPDATE_MAX_SNOOZE_DAYS = 30
_UPDATE_MAX_SNOOZE_HORIZON_SECONDS = (UPDATE_MAX_SNOOZE_DAYS + 1) * 86400.0

# ── 성공률 보강용 상수 ──────────────────────────────────────
# 일부 사이트는 우리 앱 UA(HTTP_UA)나 yt-dlp 기본 UA 를 막는다. 다운로드가
# 실패하면 흔한 데스크톱 브라우저 UA + Referer/Origin 헤더로 한 번 더 시도한다.
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 멈춘 연결에 무한 대기하지 않게 하는 네트워크 타임아웃(초).
SOCKET_TIMEOUT = 30

# 유튜브 재생 클라이언트 재시도 순서. None = yt-dlp 기본 선택(화질 목록이 가장
# 풍부하지만, 종종 스트림이 10MB 즈음 403 으로 끊긴다). 그다음부터는 실제
# 다운로드가 끝까지 되는 걸 확인한 클라이언트들로 내려간다.
# 어떤 게 살아 있는지는 유튜브가 수시로 바꾸므로 '하나 고정'이 아니라
# 순서대로 시도하는 사다리로 둔다.
YOUTUBE_CLIENT_LADDER: list[str | None] = [None, "tv_simply", "android", "tv", "web"]

# DRM(기술적 보호조치) 보호 콘텐츠로 보이는 오류 키워드. 감지되면 우회를
# 절대 시도하지 않고(불법) 즉시 명확히 안내한 뒤 중단한다.
DRM_HINTS = ("drm", "widevine", "playready", "fairplay")

# '받는 데'가 아니라 '저장하는 데'서 실패했음을 알리는 오류 키워드.
# (같은 이름의 파일이 재생기에 열려 있으면 마지막 이름 바꾸기가 WinError 5 로
#  죽는다. 예전엔 이걸 네트워크 실패로 착각해 방식을 10번 바꿔가며 재시도했고,
#  마지막 시도의 엉뚱한 메시지가 화면에 떴다.)
OUTPUT_ERROR_HINTS = (
    "액세스가 거부",             # WinError 5 (한국어 윈도우)
    "access is denied",
    "winerror 5",
    "winerror 32",
    "다른 프로세스가 사용",       # WinError 32
    "used by another process",
    "permission denied",
    "no space left",
    "디스크 공간",
)

# 2단계 폴백: yt-dlp 가 사이트를 인식 못 할 때, 페이지 HTML 에서 직접 찾을
# 스트리밍 매니페스트(HLS .m3u8 / DASH .mpd) 패턴.
MANIFEST_RE = re.compile(
    r"""https?://[^\s"'<>\\]+?\.(?:m3u8|mpd)(?:\?[^\s"'<>\\]*)?""",
    re.IGNORECASE,
)

# Playwright는 브라우저 내부의 모든 하위 요청/redirect를 검증된 IP에 고정하기
# 전에는 private-network 요청을 완전히 막을 수 없다. 상업 배포와 소스 실행 모두
# 안전 우선으로 비활성화한다.
ENABLE_PLAYWRIGHT = False


# ============================================================
#  로깅
# ============================================================

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def safe_url_for_log(value: object) -> str:
    """URL의 host만 남기고 credential/path/query/fragment를 로그에서 제거한다."""
    try:
        parsed = urllib.parse.urlsplit(str(value or ""))
        host = parsed.hostname or ""
        if not host or parsed.scheme.lower() not in ("http", "https"):
            return "<redacted-url>"
        display_host = f"[{host}]" if ":" in host else host
        port = parsed.port
        suffix = f":{port}" if port is not None else ""
        return f"{parsed.scheme.lower()}://{display_host}{suffix}/…"
    except (TypeError, ValueError):
        return "<redacted-url>"


def redact_urls_in_text(value: object) -> str:
    """외부 라이브러리 예외/로그 안 URL에서 비밀 query와 userinfo를 제거한다."""
    text = str(value or "")
    return _URL_IN_TEXT_RE.sub(lambda match: safe_url_for_log(match.group(0)), text)


class _RedactingLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_urls_in_text(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact_urls_in_text(v) if isinstance(v, str) else v
                                for v in record.args)
        elif isinstance(record.args, dict):
            record.args = {
                key: redact_urls_in_text(v) if isinstance(v, str) else v
                for key, v in record.args.items()
            }
        return True


class _RedactingFormatter(logging.Formatter):
    def formatException(self, exc_info) -> str:
        return redact_urls_in_text(super().formatException(exc_info))


def setup_logging() -> Path:
    """파일 로그 설정. URL credential/query/fragment는 저장 전에 제거한다."""
    log_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_ID
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "app.log"

    handler = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=512_000, backupCount=2, encoding="utf-8"
    )
    handler.addFilter(_RedactingLogFilter())
    handler.setFormatter(
        _RedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(handler)
    return log_file


log = logging.getLogger("ssakssak")


# ============================================================
#  순수 유틸
# ============================================================

def build_format_selector(container: str, url: str = "") -> str:
    """컨테이너·사이트에 맞춘 yt-dlp 포맷 셀렉터.

    해상도는 셀렉터에서 하드 필터링하지 않는다 — 'height<=N' 필터는 세로 영상
    (Shorts 1080×1920)을 480p로 떨어뜨렸고, 'vcodec^=avc1' 하드 필터는 4K(VP9/AV1)
    또는 고화질 VP9/AV1·HEVC 쇼츠·릴스가 있어도 360p·1080p H.264만 골라버리는
    문제가 있었다. 해상도 최우선 랭킹과 동일 해상도 내 H.264+AAC 선호는
    build_format_sort() 가 맡고, MP4 셀렉터는 무손실 병합이 잘 되는 AAC 오디오만
    우선 결합한다."""
    if url and is_tiktok(url):
        # 틱톡은 정상 영상+음성 스트림이 모두 단일 MP4(bytevc1/h264)이며,
        # 분리된 format_id='audio'(배경음악 단독)나 깨진 비디오 전용 트랙을 합치면
        # 원본 음성이 유실되거나 404가 난다.
        return "best[ext=mp4]/best" if container == "mp4" else "best"
    if container == "mp4":
        return (
            "bestvideo+bestaudio[acodec^=mp4a][format_id!=audio]/"
            "bestvideo+bestaudio[ext=m4a][format_id!=audio]/"
            "bestvideo+bestaudio[format_id!=audio]/"
            "best[ext=mp4]/best"
        )
    return "bestvideo+bestaudio/best"


def build_format_sort(height: int | None, container: str = "mkv") -> list[str]:
    """선택 화질·컨테이너의 format_sort 표현.

    yt-dlp 의 res 는 min(width,height) 즉 '짧은 변' 이라 가로든 세로든
    사람이 말하는 화질(1080p)과 같다. res:N 은 N 이하를 큰 것부터 먼저,
    없으면 N 초과 중 가장 작은 것을 고른다. MP4 컨테이너에서는 해상도를
    최우선으로 두고 같은 해상도 안에서 H.264+AAC 를 우선 선택한다."""
    if isinstance(height, int) and height <= 0:
        return []
    res_rule = f"res:{height}" if isinstance(height, int) and height > 0 else "res"
    if container == "mp4":
        return [res_rule, "vcodec:h264", "acodec:aac"]
    return [res_rule] if isinstance(height, int) and height > 0 else []


def parse_version(v: str) -> tuple[int, ...]:
    """'1.2.3' → (1,2,3). 잘못된 토큰은 0으로 떨어뜨려 안전."""
    parts: list[int] = []
    for p in (v or "0").strip().split("."):
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    return tuple(parts) or (0,)


def compare_versions(a: str, b: str) -> int:
    """버전 문자열 a, b 비교. a<b → -1, a==b → 0, a>b → 1.

    두 튜플을 동일 길이로 0 패딩한 뒤 비교하므로
    '1.0' 과 '1.0.0' 은 같은 버전으로 취급된다(오판 제거)."""
    ta, tb = parse_version(a), parse_version(b)
    n = max(len(ta), len(tb))
    ta += (0,) * (n - len(ta))
    tb += (0,) * (n - len(tb))
    if ta < tb:
        return -1
    if ta > tb:
        return 1
    return 0


def is_safe_http_url(url: str | None) -> bool:
    """외부 브라우저용 URL의 기본 문법 검사. 네트워크 출처 검사는 별도 수행."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
        return False
    if any(ord(ch) < 32 or ch.isspace() for ch in url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port
    except ValueError:
        return False
    return (parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname)
            and parsed.username is None and parsed.password is None)


def _require_global_ip(address: str) -> None:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError as exc:
        raise RuntimeError("주소의 IP를 확인할 수 없습니다") from exc
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if not ip.is_global:
        raise RuntimeError("내부·로컬 네트워크 주소는 사용할 수 없습니다")


def validate_public_http_url(url: object, *, require_https: bool = False,
                             resolve_dns: bool = True) -> str:
    """사용자/manifest URL이 public HTTP(S) 목적지만 가리키는지 검증한다."""
    if not isinstance(url, str) or not is_safe_http_url(url):
        raise RuntimeError("올바른 공개 링크(http/https)가 아닙니다")
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if require_https and scheme != "https":
        raise RuntimeError("HTTPS 공개 링크만 사용할 수 있습니다")
    host = (parsed.hostname or "").rstrip(".").lower()
    if (not host or host == "localhost" or host.endswith(".localhost")
            or host.endswith(".local") or host.endswith(".internal")):
        raise RuntimeError("내부·로컬 네트워크 주소는 사용할 수 없습니다")
    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        literal = None
    if literal is not None:
        _require_global_ip(str(literal))
    elif resolve_dns:
        try:
            infos = socket.getaddrinfo(
                host, parsed.port or (443 if scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        except (OSError, ValueError) as exc:
            raise RuntimeError("링크의 서버 주소를 확인할 수 없습니다") from exc
        addresses = {str(info[4][0]) for info in infos if info and info[4]}
        if not addresses:
            raise RuntimeError("링크의 서버 주소를 확인할 수 없습니다")
        for address in addresses:
            _require_global_ip(address)
    return url


def _is_owned_pot_url(url: object) -> bool:
    """앱이 직접 띄워 지금 살아 있는 PO-token 서버의 정확한 두 endpoint만 식별한다."""
    return POT.server_for(url) is not None


def _validate_ytdlp_request_url(url: object, *, allow_owned_pot: bool) -> str:
    if allow_owned_pot and _is_owned_pot_url(url):
        return str(url)
    return validate_public_http_url(url)


def _public_create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
                              source_address=None):
    """검증한 getaddrinfo 결과의 sockaddr에 직접 연결해 DNS rebinding을 막는다."""
    try:
        host, port = address
        port = int(port)
    except (TypeError, ValueError) as exc:
        raise OSError("invalid network address") from exc
    host_text = str(host).rstrip(".")
    pot_server = POT.current_server() if host_text == POT_HOST else None
    owned_pot = pot_server is not None and port == pot_server.port
    try:
        infos = socket.getaddrinfo(host_text, port, 0, socket.SOCK_STREAM)
    except (OSError, ValueError) as exc:
        raise OSError("network address resolution failed") from exc
    if not infos:
        raise OSError("network address resolution returned no results")

    approved = []
    for info in infos:
        address_text = str(info[4][0])
        if owned_pot and address_text == "127.0.0.1":
            approved.append(info)
            continue
        try:
            _require_global_ip(address_text)
        except RuntimeError as exc:
            raise OSError("private or non-global network destination blocked") from exc
        approved.append(info)

    last_error: OSError | None = None
    for family, socktype, proto, _canonname, sockaddr in approved:
        sock = socket.socket(family, socktype, proto)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            # 헤더를 보내기 전 마지막 확인. 서버는 살아 있는 동안 이 포트를 놓지 않으므로
            # 연결 뒤에도 같은 자식이 살아 있으면 상대는 그 자식이다.
            if owned_pot and POT.current_server() is not pot_server:
                raise OSError("PO-token server changed while connecting")
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    if last_error is not None:
        raise last_error
    raise OSError("no approved network address was connectable")


def _pinned_connection_factory(http_class, source_address, *args, **kwargs):
    connection = http_class(*args, **kwargs)
    connection._create_connection = _public_create_connection
    if source_address is not None:
        connection.source_address = (
            source_address if isinstance(source_address, tuple)
            else (source_address, 0)
        )
    return connection


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        factory = functools.partial(
            _pinned_connection_factory, http.client.HTTPConnection, None)
        return self.do_open(factory, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        factory = functools.partial(
            _pinned_connection_factory, http.client.HTTPSConnection, None)
        kwargs = {"context": self._context}
        if hasattr(self, "_check_hostname"):
            kwargs["check_hostname"] = self._check_hostname
        return self.do_open(factory, req, **kwargs)


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    """redirect Location을 연결 전에 검사해 private-network 이동을 차단한다."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        absolute = urllib.parse.urljoin(req.full_url, newurl)
        validate_public_http_url(absolute)
        return super().redirect_request(req, fp, code, msg, headers, absolute)


def _open_public_url(request: urllib.request.Request, timeout: float):
    validate_public_http_url(request.full_url)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(),
        _PublicRedirectHandler(),
    )
    response = opener.open(request, timeout=timeout)
    try:
        validate_public_http_url(response.geturl())
    except Exception:
        response.close()
        raise
    return response


_SECURE_YTDL_CLASS: type | None = None
_SECURE_YTDL_BASE: object | None = None


def _secure_ytdl_class():
    """urllib 단일 transport와 pinned connector를 강제한 YoutubeDL subclass."""
    global _SECURE_YTDL_CLASS, _SECURE_YTDL_BASE
    base = yt_dlp.YoutubeDL
    # test_main의 최소 stub은 networking package가 없다. 실제 yt-dlp package에서
    # import가 실패하면 조용히 약한 transport로 돌아가지 않고 즉시 중단한다.
    if not hasattr(yt_dlp, "__path__"):
        return base
    if _SECURE_YTDL_CLASS is not None and _SECURE_YTDL_BASE is base:
        return _SECURE_YTDL_CLASS
    try:
        from yt_dlp.downloader import (DashSegmentsFD, HlsFD, HttpFD,
                                       get_suitable_downloader)
        from yt_dlp.networking import _urllib as ytdlp_urllib
        from yt_dlp.networking.exceptions import UnsupportedRequest
        from yt_dlp.postprocessor import EmbedThumbnailPP, FFmpegExtractAudioPP
        from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
    except ImportError as exc:
        raise RuntimeError("안전한 yt-dlp 네트워크 transport를 구성할 수 없습니다") from exc

    class PinnedYtdlpHTTPHandler(ytdlp_urllib.HTTPHandler):
        def http_open(self, req):
            # bgutil 플러그인은 커스텀 헤더를 지원하지 않는다. 앱이 띄운 서버로 가는
            # 요청에만 소켓 직전에 인증을 붙인다(unredirected → redirect 로 새지 않음).
            authorization = POT.authorization_for(req.full_url)
            if authorization:
                req.add_unredirected_header("Authorization", authorization)
            factory = functools.partial(
                _pinned_connection_factory, http.client.HTTPConnection,
                self._source_address)
            return self.do_open(factory, req)

        def https_open(self, req):
            factory = functools.partial(
                _pinned_connection_factory, http.client.HTTPSConnection,
                self._source_address)
            return self.do_open(factory, req, context=self._context)

    class PublicYtdlpRedirectHandler(ytdlp_urllib.RedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            absolute = urllib.parse.urljoin(req.full_url, newurl)
            # 원격 응답의 redirect는 앱 소유 localhost endpoint도 절대 사용할 수 없다.
            _validate_ytdlp_request_url(absolute, allow_owned_pot=False)
            return super().redirect_request(req, fp, code, msg, headers, absolute)

    class PublicUrllibRH(ytdlp_urllib.UrllibRH):
        _SUPPORTED_URL_SCHEMES = ("http", "https")
        _SUPPORTED_PROXY_SCHEMES = ()
        _SUPPORTED_FEATURES = ()

        def _check_proxies(self, proxies):
            if proxies and any(value for value in proxies.values()):
                raise UnsupportedRequest("Proxies are disabled by the public-network policy")

        def _create_instance(self, proxies, cookiejar, legacy_ssl_support=None):
            opener = urllib.request.OpenerDirector()
            handlers = [
                PinnedYtdlpHTTPHandler(
                    debuglevel=int(bool(self.verbose)),
                    context=self._make_sslcontext(
                        legacy_ssl_support=legacy_ssl_support),
                    source_address=self.source_address,
                ),
                ytdlp_urllib.HTTPCookieProcessor(cookiejar),
                ytdlp_urllib.UnknownHandler(),
                ytdlp_urllib.HTTPDefaultErrorHandler(),
                ytdlp_urllib.HTTPErrorProcessor(),
                PublicYtdlpRedirectHandler(),
            ]
            for handler in handlers:
                opener.add_handler(handler)
            opener.addheaders = []
            return opener

        def _send(self, request):
            _validate_ytdlp_request_url(request.url, allow_owned_pot=True)
            response = super()._send(request)
            try:
                _validate_ytdlp_request_url(response.url, allow_owned_pot=True)
            except Exception:
                response.close()
                raise
            return response

    allowed_downloaders = (HttpFD, HlsFD, DashSegmentsFD)

    class SecureYoutubeDL(base):
        def build_request_director(self, handlers, preferences=None):
            return super().build_request_director((PublicUrllibRH,), preferences)

        def urlopen(self, req):
            if _is_set(getattr(self, "_ssak_cancel", None)):
                raise yt_dlp.utils.DownloadCancelled("분석을 취소했습니다")
            url = req if isinstance(req, str) else (
                getattr(req, "url", None) or getattr(req, "full_url", None))
            _validate_ytdlp_request_url(url, allow_owned_pot=True)
            return super().urlopen(req)

        def process_info(self, info_dict):
            candidates = info_dict.get("requested_formats") or [info_dict]
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    raise yt_dlp.utils.DownloadError(
                        "검증할 수 없는 다운로드 형식이 차단되었습니다")
                downloader = get_suitable_downloader(
                    dict(candidate), self.params)
                if downloader not in allowed_downloaders:
                    raise yt_dlp.utils.DownloadError(
                        "외부 네트워크 downloader가 필요한 형식은 안전상 지원하지 않습니다")
            marks = self._ssak_damaged, self._ssak_bad_timescale
            result = super().process_info(info_dict)
            if not info_dict.get("__write_download_archive"):     # 저장하지 못한 항목의 손상은 세지 않는다
                self._ssak_damaged, self._ssak_bad_timescale = marks
            # 후처리와 MoveFilesAfterDownload까지 끝난 지점이다. 플레이리스트에서는
            # 다음 항목이 실패해도 이 항목만은 즉시 저장할 수 있도록 Downloader에 알린다.
            callback = getattr(self, "_ssak_item_complete", None)
            if (callable(callback) and info_dict.get("filepath")
                    and info_dict.get("__write_download_archive")):
                callback(info_dict)
            return result

        def run_pp(self, pp, infodict):
            if "__ssak_broken" not in infodict:
                # 후처리가 파일을 새로 쓰면 잘린 흔적이 사라지므로 받은 직후에 본다.
                merging = infodict.get("__files_to_merge")
                problems = {broken_download(Path(p)) for p in
                            merging or [infodict.get("filepath") or ""]} - {""}
                # 시간 단위만 깨진 파일은 뒤에서 _ensure_mp4_compatible 이 고쳐 본다.
                self._ssak_damaged |= bool(problems - {"timescale"} or merging and problems)
                self._ssak_bad_timescale |= "timescale" in problems
                infodict["__ssak_broken"] = bool(problems - {"unreadable"} and not merging)
                if problems:
                    log.warning("broken download: %s", sorted(problems))
            if (infodict["__ssak_broken"] and isinstance(pp, FFmpegPostProcessor)
                    and not isinstance(pp, FFmpegExtractAudioPP)):
                return infodict             # 원본을 그대로 남긴다
            if not isinstance(pp, EmbedThumbnailPP):
                return super().run_pp(pp, infodict)
            if infodict.get("ext") in ("mkv", "mka"):
                # yt-dlp 는 ffprobe 로 기존 첨부를 찾는데 앱은 ffmpeg.exe 만 확인하고 실행한다.
                pp.get_stream_number = functools.partial(_mkv_stream_number, pp)
            try:
                _readable_cover(pp, infodict)
                return super().run_pp(pp, infodict)
            except (yt_dlp.utils.PostProcessingError, OSError, subprocess.SubprocessError) as e:
                # 표지 그림 하나 때문에 다 받은 영상을 버리지 않는다.
                log.warning("cover skipped: %s", redact_urls_in_text(e)[:200])
                return infodict

    _SECURE_YTDL_CLASS = SecureYoutubeDL
    _SECURE_YTDL_BASE = base
    return SecureYoutubeDL


def _readable_cover(pp, infodict: dict) -> None:
    """yt-dlp 가 표지로 읽지 못하는 그림(AVIF 등)을 PNG 로 바꿔 둔다."""
    cover = next((t for t in reversed(infodict.get("thumbnails") or []) if t.get("filepath")), None)
    if cover is None or not os.path.exists(cover["filepath"]):
        return
    source = cover["filepath"]
    with open(source, "rb") as f:
        head = f.read(12)
    if head.startswith((b"\xff\xd8", b"\x89PNG", b"GIF8")) or head[8:12] == b"WEBP":
        return
    png = os.path.splitext(source)[0] + ".cover.png"
    pp.real_run_ffmpeg([(source, [])], [(png, ["-frames:v", "1", "-update", "1"])])
    cover["filepath"] = png
    moves = infodict.get("__files_to_move") or {}
    moves[png] = os.path.splitext(moves.pop(source, source))[0] + ".png"
    os.remove(source)


def _mkv_stream_number(pp, path: str, keys, mimetype: str) -> tuple[int | None, int]:
    """yt-dlp get_stream_number 대신: 같은 종류의 첨부 그림 번호와 전체 스트림 수를 ffmpeg 로 읽는다."""
    res = subprocess.run(
        [pp.executable, "-hide_banner", "-i", os.path.abspath(path)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=60, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    streams = re.split(r"(?m)^ *Stream #0:\d+", res.stderr)[1:]
    if not streams:
        raise yt_dlp.utils.PostProcessingError("MKV 스트림을 읽지 못했습니다")
    tag = re.compile(rf"(?mi)^ *mimetype *: *{re.escape(mimetype)} *$")
    return next((i for i, s in enumerate(streams) if tag.search(s)), None), len(streams)


def _is_set(cancel: threading.Event | None) -> bool:
    return cancel is not None and cancel.is_set()


def _guarded_youtube_dl(opts: dict, cancel: threading.Event | None = None):
    """cancel 이 켜지면 다음 네트워크 요청부터 거부한다(이미 보낸 요청은 끊지 못한다)."""
    if not SECURE_YTDLP_TRANSPORT_ENABLED:
        raise RuntimeError("안전한 yt-dlp 네트워크 transport가 비활성화되었습니다")
    _track_ytdlp_children()
    if hasattr(yt_dlp, "__path__"):
        POT.activate_plugin()
    secured = dict(opts)
    secured.update({
        "proxy": "",
        "external_downloader": {"default": "native"},
        "hls_prefer_native": True,
    })
    # 확인한 FFmpeg 가 없으면 없는 경로를 준다. 비워 두면 yt-dlp 가 PATH 에서, 캐시 폴더를
    # 주면 그 안의 거부된 파일을 찾아 자동 보정(비율·m4a 등)에 실행한다.
    # 폴더 대신 실행 파일을 주고, 실행도 그 파일만 허용한다(_track_ytdlp_children).
    folder = secured.get("ffmpeg_location")
    secured["ffmpeg_location"] = (
        str(Path(folder) / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"))
        if folder else NO_FFMPEG)
    if folder:
        _YTDLP_EXECUTABLES.add(secured["ffmpeg_location"])
    # 최신 엔진의 YouTube n-challenge는 JavaScript runtime이 필요하다. PATH 에서
    # 아무 node/deno 나 찾지 못하게 하고, POT 과 같은 번들 node.exe 하나만 정확히
    # 지정한다. 외부 EJS 스크립트 다운로드는 끄고 서명된 wheel 안의 스크립트만 쓴다.
    node = pot_node_path()
    if node is not None:
        node_text = str(node)
        secured["js_runtimes"] = {"node": {"path": node_text}}
        _YTDLP_EXECUTABLES.add(node_text)
    else:
        secured["js_runtimes"] = {}
    secured["remote_components"] = []
    if hasattr(yt_dlp, "__path__"):
        from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
        FFmpegPostProcessor._ffmpeg_location.set(secured["ffmpeg_location"])
    ydl = _secure_ytdl_class()(secured)
    ydl._ssak_cancel = cancel
    ydl._ssak_damaged = ydl._ssak_bad_timescale = False
    return ydl


_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_RELEASE_VERSION_RE = re.compile(r"^\d+(?:\.\d+){1,3}$")


def _valid_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256_RE.fullmatch(value.strip()) is not None


def _normalize_release_version(value: object) -> str:
    """앱 릴리스 버전을 canonical 파일명/PE 버전 비교용으로 정규화한다."""
    version = str(value or "").strip()
    if version.lower().startswith("v"):
        version = version[1:]
    if _RELEASE_VERSION_RE.fullmatch(version) is None:
        raise RuntimeError("업데이트 버전 형식이 올바르지 않습니다")
    return version


def _require_trusted_https_url(url: object, hosts: frozenset[str],
                               label: str = "다운로드 주소") -> str:
    """실행 코드/엔진을 받을 URL을 HTTPS exact-host allowlist로 제한한다."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
        raise RuntimeError(f"{label}가 올바르지 않습니다")
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError(f"{label}가 올바르지 않습니다") from exc
    host = (parsed.hostname or "").lower()
    if (parsed.scheme.lower() != "https" or not host or parsed.username is not None
            or parsed.password is not None or (port is not None and port != 443)
            or host not in hosts):
        raise RuntimeError(f"{label}의 출처를 신뢰할 수 없습니다")
    return url


def _require_trusted_response_url(response, requested_url: str,
                                  hosts: frozenset[str],
                                  label: str = "리디렉션 주소") -> None:
    """urllib 자동 redirect 뒤 최종 URL도 동일한 allowlist인지 확인한다."""
    getter = getattr(response, "geturl", None)
    final_url = getter() if callable(getter) else requested_url
    _require_trusted_https_url(final_url or requested_url, hosts, label)


PROMO_HOSTS = frozenset({"offcut.dev", "www.offcut.dev"})


def open_promo_url(url: str) -> bool:
    """홍보 링크는 https 의 지정 호스트로만 연다."""
    try:
        _require_trusted_https_url(url, PROMO_HOSTS, "홍보 주소")
    except RuntimeError:
        log.warning("promo url blocked: %s", safe_url_for_log(url))
        return False
    webbrowser.open(url)
    return True


def safe_open_url(url: str | None) -> bool:
    try:
        public_url = validate_public_http_url(url)
    except RuntimeError:
        log.warning("opening unsafe url blocked: %s", safe_url_for_log(url))
        return False
    webbrowser.open(public_url)
    return True


def ffmpeg_cache_dir() -> Path:
    """자동 설치된 ffmpeg.exe 가 저장되는 위치. 릴리스마다 폴더를 나눠, 예전 파일로
    합치는 중에도 새 파일을 받을 수 있게 한다."""
    return (Path(os.environ.get("LOCALAPPDATA") or Path.home())
            / APP_ID / "ffmpeg" / FFMPEG_RELEASE_TAG / "bin")


def legacy_ffmpeg_path() -> Path:
    """1.11.9 까지 앱이 ffmpeg.exe 를 설치하던 위치."""
    return (Path(os.environ.get("LOCALAPPDATA") or Path.home())
            / APP_ID / "ffmpeg" / "bin" / "ffmpeg.exe")


def remove_stale_ffmpeg_parts() -> None:
    """설치 중에 앱이 꺼져 남은 임시 파일을 지운다. 다른 창이 받는 중일 수 있어 오래된 것만 본다."""
    root = legacy_ffmpeg_path().parent.parent
    for pattern in ("ffmpeg-*.zip.part", "*/ffmpeg-*.zip.part",
                    "bin/ffmpeg-*.part.exe", "*/bin/ffmpeg-*.part.exe"):
        for path in root.glob(pattern):
            with contextlib.suppress(OSError):
                if time.time() - path.stat().st_mtime > 3600:
                    path.unlink()


def other_app_running() -> bool:
    """이 창 말고 같은 앱이 떠 있는지. 1.10 은 중복 실행을 막지 않고, 다른 윈도우 세션의
    창은 지금도 막지 못한다. 알아낼 수 없으면 있다고 본다."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("pid", wintypes.DWORD), ("heap", ctypes.c_size_t),
                    ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG),
                    ("flags", wintypes.DWORD), ("name", wintypes.WCHAR * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for walk in (kernel.Process32FirstW, kernel.Process32NextW):
        walk.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)             # TH32CS_SNAPPROCESS
    entry = Entry(dwSize=ctypes.sizeof(Entry))
    if (snapshot in (None, wintypes.HANDLE(-1).value)
            or not kernel.Process32FirstW(snapshot, ctypes.byref(entry))):
        return True
    own = (os.getpid(), os.getppid())        # onefile exe 는 부모도 같은 이름이다
    try:
        while True:
            if entry.name.lower().startswith(APP_ID.lower()) and entry.pid not in own:
                return True
            if not kernel.Process32NextW(snapshot, ctypes.byref(entry)):
                return False
    finally:
        kernel.CloseHandle(snapshot)


def is_legacy_ffmpeg(path: Path) -> bool:
    """앱이 설치했던 예전 빌드와 크기·해시가 정확히 같은 파일인지. 실행하지 않고 본다."""
    try:
        size = path.stat().st_size
        pin = next((sha for known, sha in FFMPEG_LEGACY_EXECUTABLES if known == size), None)
        return (pin is not None and not path.is_symlink()
                and FfmpegInstaller._sha256(path) == pin)
    except OSError:
        return False


def ytdlp_cache_dir() -> str:
    """yt-dlp 플레이어 JS/서명 캐시 위치. 분석(extract_info)이 매번 플레이어 JS 를
    다시 받지 않도록 영속 캐시를 둬 반복 분석을 조금 더 빠르게 한다."""
    return str(Path(os.environ.get("LOCALAPPDATA") or Path.home())
               / APP_ID / "ytdlp-cache")


# 저장 폴더가 앱 폴더와 다른 드라이브일 때, 저장 폴더 안에 만드는 작업 폴더 이름.
# (다른 드라이브면 마지막에 '옮기기'가 통째 복사가 돼서 4K·8K 가 느려진다.)
WORKDIR_NAME = ".ssakssak-tmp"


def download_temp_root() -> Path:
    """다운로드 중간 산출물(.part, 조각, 병합 전 트랙)을 두는 임시 폴더.

    저장 폴더에 바로 쓰면 재시도로 버려진 .part 가 사용자 폴더에 그대로 남는다
    (유튜브는 높은 화질부터 시도하다 실패하는 일이 잦아 더 두드러진다).
    최종 파일만 저장 폴더로 옮겨지도록 중간물은 여기에 격리한다."""
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_ID / "tmp"


def _is_reparse_point(path: Path) -> bool:
    """Windows junction/symlink 여부. 실패하면 안전하게 reparse로 취급한다."""
    try:
        if path.is_symlink():
            return True
        return bool(getattr(path.stat(), "st_file_attributes", 0) & 0x400)
    except OSError:
        return True


# 저장 폴더로 옮기지 못한 완성본의 이름을 작업 폴더 안에 적어 두는 파일.
RECOVERY_LIST = "recovered.json"
# yt-dlp 가 합치기 전의 조각에 붙이는 이름(.f137 · .fhls-1080). '.final' 같은 제목은 조각이 아니다.
_FRAGMENT_RE = re.compile(r"(?i)\.f(\d|hls|dash|https?|mpd|m3u8|rtmp)[^.]*$")


def read_recovery_list(folder: Path) -> dict:
    try:
        data = json.loads((folder / RECOVERY_LIST).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def finished_media(folder: Path) -> list[Path]:
    """작업 폴더에 남은 완성본. 앱이 적어 둔 이름을 먼저 믿고, 적기 전에 꺼졌으면 조각만 뺀다."""
    media = sorted(
        p for p in folder.iterdir()
        if p.is_file() and not p.is_symlink() and p.suffix.lower() in MEDIA_EXTENSIONS
        and not p.stem.lower().endswith(".temp") and ".part-" not in p.name.lower())
    files = read_recovery_list(folder).get("files")
    listed = [p for p in media if isinstance(files, dict) and p.name in files]
    return listed or [p for p in media if not _FRAGMENT_RE.search(p.stem)]


def recovery_folder(raw: object) -> Path | None:
    """목록에 적힌 복구 폴더. 앱이 만든 작업 폴더이고 완성본이 남아 있을 때만 돌려준다."""
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None
    folder = Path(raw)
    try:
        ours = folder.name.startswith("dl-") and (
            folder.parent.name == WORKDIR_NAME
            or os.path.normcase(folder.parent) == os.path.normcase(download_temp_root()))
        if (ours and folder.is_dir() and not _is_reparse_point(folder)
                and not _is_reparse_point(folder.parent) and finished_media(folder)):
            return folder
    except (OSError, ValueError):
        pass
    return None


def cleanup_download_workdirs(save_roots: list[str], cutoff_ns: int) -> int:
    """이전 실행이 남긴 다운로드 작업 폴더를 지운다.

    현재 프로세스가 만들기 전(cutoff_ns 이전)의 ``dl-*`` 폴더만 지우므로
    시작 직후 백그라운드에서 돌아도 새 다운로드를 지우지 않는다. 작업 폴더
    루트나 junction/symlink 자체는 절대 지우지 않는다.
    """
    candidates: list[Path] = [download_temp_root()]
    for raw in save_roots:
        if not isinstance(raw, str) or not raw or "\x00" in raw or len(raw) > 4096:
            continue
        candidates.append(Path(raw) / WORKDIR_NAME)
    removed = 0
    seen: set[str] = set()
    for root in candidates:
        try:
            key = os.path.normcase(os.path.abspath(str(root)))
            if key in seen:
                continue
            seen.add(key)
            if not root.is_dir() or _is_reparse_point(root):
                continue
            for child in root.iterdir():
                try:
                    if (not child.is_dir() or not child.name.startswith("dl-")
                            or _is_reparse_point(child)):
                        continue
                    if child.stat().st_mtime_ns >= cutoff_ns or finished_media(child):
                        continue
                    shutil.rmtree(child)
                    removed += 1
                except OSError:
                    log.warning("오래된 다운로드 작업 폴더 정리 실패: %s", child, exc_info=True)
            if root.name == WORKDIR_NAME:
                with contextlib.suppress(OSError):
                    root.rmdir()       # 비어 있을 때만 껍데기 정리
        except OSError:
            log.warning("다운로드 작업 폴더 정리 실패: %s", root, exc_info=True)
    return removed


def config_path() -> Path:
    """사용자 설정(config.json) 저장 위치. 로그/ffmpeg 캐시와 같은 앱 폴더."""
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_ID / "config.json"


def find_ffmpeg() -> str | None:
    """현재 release pin과 일치하는 ffmpeg, 없으면 이미 설치된 예전 빌드의 폴더."""
    return _find_pinned_ffmpeg() or _find_legacy_ffmpeg()


def _find_legacy_ffmpeg() -> str | None:
    path = legacy_ffmpeg_path()
    if is_legacy_ffmpeg(path) and FfmpegInstaller._smoke_test(path):
        return str(path.parent)
    return None


def _find_pinned_ffmpeg() -> str | None:
    """앱 소유 cache에서 현재 release pin과 정확히 일치하는 ffmpeg만 반환."""
    target = ffmpeg_cache_dir() / "ffmpeg.exe"
    if not target.is_file() or target.is_symlink():
        return None
    try:
        asset = FfmpegInstaller._resolve_asset()
        FfmpegInstaller._verify_executable(
            target, asset.executable_sha256, asset.executable_size)
        if not FfmpegInstaller._smoke_test(target):
            raise RuntimeError("ffmpeg 실행 확인에 실패했습니다")
    except (OSError, RuntimeError):
        # hash 검증 전에는 절대 실행하지 않는다. PATH·일반 설치 위치·PyInstaller
        # 곁파일도 publisher pin이 없으므로 자동 신뢰하지 않는다.
        log.warning("untrusted or unusable ffmpeg cache ignored", exc_info=True)
        return None
    return str(target.parent)


def is_youtube(url: str) -> bool:
    """유튜브(단축·임베드 도메인 포함) URL 인지. POT 서버는 유튜브에만 필요하다."""
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
    except ValueError:
        return False
    host = host.split("@")[-1].split(":")[0]
    return (host in ("youtu.be", "youtube.com", "m.youtube.com")
            or host.endswith(".youtube.com")
            or host.endswith(".youtube-nocookie.com"))


def is_mixed_video_playlist_url(url: str) -> bool:
    """한 영상 주소와 재생목록 주소가 함께 있는지 (대표적으로 YouTube watch?v=...&list=...)."""
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    except (TypeError, ValueError):
        return False
    return bool(query.get("v") and query.get("list"))


def is_tiktok(url: str) -> bool:
    """틱톡·도우인(모바일 공유 단축 도메인 포함) URL 인지."""
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
    except ValueError:
        return False
    host = host.split("@")[-1].split(":")[0]
    return (host in ("tiktok.com", "tiktokv.com", "douyin.com")
            or host.endswith(".tiktok.com")
            or host.endswith(".tiktokv.com")
            or host.endswith(".douyin.com"))


def tiktok_browser_headers() -> dict[str, str]:
    """틱톡 SlardarWAF 차단을 피하기 위한 데스크톱 브라우저 헤더."""
    return {
        "User-Agent": BROWSER_UA,
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    }


def potprovider_dir() -> Path | None:
    """번들된 PO Token 공급자 폴더를 찾는다. 번들 안 돼 있으면 None."""
    bases: list[Path] = []
    if getattr(sys, "frozen", False):
        bundled = getattr(sys, "_MEIPASS", "")
        if os.path.isabs(bundled):      # 절대 경로만 쓴다
            bases.append(Path(bundled))
        bases.append(Path(sys.executable).parent)
    else:
        bases.append(Path(__file__).parent)
    for b in bases:
        d = b / "potprovider"
        if (d / "node.exe").exists() and d.joinpath(*POT_ENTRYPOINT).exists():
            return d
    return None


def pot_node_path() -> Path | None:
    """POT 번들과 같은 출처의 Node 실행 파일. 없거나 링크면 신뢰하지 않는다."""
    root = potprovider_dir()
    if root is None:
        return None
    node = root / "node.exe"
    try:
        if node.is_file() and not node.is_symlink():
            return node.resolve()
    except OSError:
        pass
    return None


def pot_node_version() -> tuple[int, ...] | None:
    """번들 Node의 실제 버전. 엔진이 요구하는 최솟값과 비교할 때만 실행한다."""
    node = pot_node_path()
    if node is None:
        return None
    try:
        result = subprocess.run(
            [str(node), "--version"], stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="ascii", errors="replace", timeout=5, check=False,
            shell=False, env=PotProvider._environment(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.fullmatch(r"v([0-9]+)(?:\.([0-9]+))?(?:\.([0-9]+))?", result.stdout.strip())
    if result.returncode != 0 or match is None:
        return None
    return tuple(int(part or 0) for part in match.groups())


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """앱이 직접 띄운 프로세스와 그 자식을 모두 끝낸다."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        taskkill = Path(os.environ.get("SystemRoot") or "C:/Windows") / "System32" / "taskkill.exe"
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run([str(taskkill), "/PID", str(proc.pid), "/T", "/F"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5, check=False,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(subprocess.SubprocessError):
        proc.wait(timeout=5)


_YTDLP_CHILDREN: weakref.WeakSet[subprocess.Popen] = weakref.WeakSet()
_YTDLP_EXECUTABLES: set[str] = set()     # yt-dlp 가 실행해도 되는 파일(앱이 확인한 ffmpeg)


def _track_ytdlp_children() -> None:
    """yt-dlp 가 직접 띄우는 ffmpeg(병합·변환)를 종료 때 정리할 수 있게 기록하고,
    앱이 확인하지 않은 실행 파일(옆에 놓인 ffprobe, PATH 의 다른 도구)은 띄우지 못하게 한다."""
    popen = getattr(yt_dlp.utils, "Popen", None)
    if popen is None or getattr(popen, "_ssak_tracked", False):
        return
    original = popen.__init__

    @functools.wraps(original)
    def tracked(self, *args, **kwargs):
        command = args[0] if args else kwargs.get("args")
        if not isinstance(command, (list, tuple)) or command[0] not in _YTDLP_EXECUTABLES:
            raise PermissionError("앱이 확인하지 않은 실행 파일은 실행하지 않습니다")
        executable = str(command[0])
        node = pot_node_path()
        if node is not None and os.path.normcase(executable) == os.path.normcase(str(node)):
            # yt-dlp 의 NodeJCP 는 env 를 넘기지 않아 사용자 NODE_OPTIONS·비밀·프록시를
            # 그대로 물려준다. 서명된 solver 는 환경변수가 필요 없으므로 최소 환경만 준다.
            kwargs["env"] = PotProvider._environment()
        original(self, *args, **kwargs)
        _YTDLP_CHILDREN.add(self)

    popen.__init__ = tracked
    popen._ssak_tracked = True


def _kill_ytdlp_children() -> None:
    for proc in list(_YTDLP_CHILDREN):
        if proc.poll() is None:
            log.info("stopping leftover yt-dlp child (pid %s)", proc.pid)
            _kill_process_tree(proc)


@dataclass(frozen=True)
class _PotServer:
    proc: subprocess.Popen
    port: int
    token: str = field(repr=False)
    generation: int = 0

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    def owns(self, url: object) -> bool:
        base = f"http://{POT_HOST}:{self.port}"
        return url in (f"{base}/ping", f"{base}/get_pot")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """인증을 붙인 요청은 어떤 주소로도 따라가지 않는다(3xx 는 HTTPError 가 된다)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _PotPingHandler(urllib.request.HTTPHandler):
    """연결한 뒤에도 그 자식이 살아 있을 때만 요청을 보낸다."""

    def __init__(self, server: _PotServer) -> None:
        super().__init__()
        self._server = server

    def _connect(self, address, timeout=None, source_address=None):
        sock = socket.create_connection(address, timeout, source_address)
        if not self._server.alive:
            sock.close()
            raise OSError("PO-token server exited")
        return sock

    def http_open(self, req):
        def connection(*args, **kwargs):
            conn = http.client.HTTPConnection(*args, **kwargs)
            conn._create_connection = self._connect
            return conn

        return self.do_open(connection, req)


class PotProvider:
    """번들 node.exe 로 PO Token 서버를 띄우고 수명을 관리한다(앱당 1개).

    - 유튜브 URL 을 만났을 때만 지연 기동한다(다른 사이트만 쓰면 아예 안 뜬다).
    - 앱이 직접 띄운 프로세스만 신뢰한다. 포트는 그 자식의 stdout 파이프로만 받고,
      인증 토큰은 stdin 파이프로만 준다(argv·환경변수·로그에 남기지 않는다).
    - stdin 파이프는 계속 열어 둔다. 앱이 비정상 종료돼도 EOF 로 서버가 스스로 끝난다.
    - 자식이 끝나면 포트·토큰을 바로 버린다(stdout EOF 감시 + 사용할 때마다 생존 확인).
    - 앱 종료 시 stop() 으로 정리하며, 그 뒤에는 다시 띄우지 않는다.
    """

    def __init__(self) -> None:
        self._server: _PotServer | None = None
        self._generation = 0
        self._lock = threading.Lock()
        self._plugin_lock = threading.Lock()
        self._plugin_checked = False
        self._closed = threading.Event()
        self._dir = potprovider_dir()
        if self._dir is None:
            log.warning("POT provider not bundled — 유튜브 다운로드가 막힐 수 있음")
        self._restrict_plugin_search()

    @property
    def available(self) -> bool:
        return self._dir is not None

    def current_server(self) -> _PotServer | None:
        """살아 있는 현재 세대의 서버. 자식이 끝났으면 상태를 버리고 None."""
        server = self._server
        if server is None:
            return None
        if not server.alive:
            self._discard(server.proc)
            return None
        return server

    def _discard(self, proc: subprocess.Popen) -> None:
        """그 자식의 포트·토큰을 버린다. 이미 새 세대로 바뀌었으면 건드리지 않는다."""
        server = self._server
        if server is not None and server.proc is proc:
            self._server = None

    @property
    def port(self) -> int | None:
        server = self.current_server()
        return server.port if server is not None else None

    @property
    def base_url(self) -> str:
        port = self.port
        return POT_UNAVAILABLE_URL if port is None else f"http://{POT_HOST}:{port}"

    def server_for(self, url: object) -> _PotServer | None:
        """앱이 띄운 서버의 정확한 endpoint URL 이면 그 서버를 준다."""
        server = self.current_server()
        return server if server is not None and server.owns(url) else None

    def authorization_for(self, url: object) -> str | None:
        """앱이 띄운 서버의 정확한 endpoint 일 때만 인증 헤더 값을 준다."""
        server = self.server_for(url)
        return None if server is None else f"Bearer {server.token}"

    # ---- yt-dlp 플러그인: 번들한 HTTP 공급자 하나만 허용한다 ----

    def _restrict_plugin_search(self) -> None:
        """yt-dlp 기본 탐색(사용자·시스템 설정 폴더, 실행 파일 주변, sys.path)을 없앤다.
        YoutubeDL 을 처음 만들기 전에 끝나야 한다."""
        try:
            import yt_dlp.globals as g
        except ImportError:                 # test 의 최소 stub
            return
        g.plugin_dirs.value = (
            [str(self._dir.resolve() / "plugin")] if self._plugin_files_ok() else [])

    def _plugin_root(self) -> Path:
        return self._dir.resolve() / "plugin"               # type: ignore[union-attr]

    def _plugin_files_ok(self) -> bool:
        """plugin 폴더에 고정된 파일만, 고정된 내용으로 있는지 본다."""
        if self._dir is None:
            return False
        root = self._plugin_root()
        expected = {root.joinpath(*POT_PLUGIN_PACKAGE, name): digest
                    for name, digest in POT_PLUGIN_FILES.items()}
        folders = {root.joinpath(*POT_PLUGIN_PACKAGE[:depth])
                   for depth in range(1, len(POT_PLUGIN_PACKAGE) + 1)}
        try:
            entries = list(root.rglob("*"))
            actual = {path: hashlib.sha256(path.read_bytes()).hexdigest()
                      for path in entries if not path.is_dir()}
            if actual == expected and {p for p in entries if p.is_dir()} == folders:
                return True
        except OSError:
            log.warning("POT plugin files are unreadable", exc_info=True)
        log.error("POT plugin files do not match the pinned bundle; provider disabled")
        self._dir = None
        return False

    def activate_plugin(self) -> None:
        """플러그인을 로드하고, 실제로 로드된 모듈의 출처를 확인한다(YoutubeDL 생성 직전).
        번들 허용 목록과 다르면 공급자를 모두 빼고 토큰 없이 진행한다."""
        with self._plugin_lock:
            if self._plugin_checked:
                return
            self._plugin_checked = True
            from yt_dlp import globals as g, plugins
            self._restrict_plugin_search()      # 검증한 직후의 파일만 로드한다
            previous, sys.dont_write_bytecode = sys.dont_write_bytecode, True
            try:
                if not g.all_plugins_loaded.value:
                    plugins.load_all_plugins()
            finally:
                sys.dont_write_bytecode = previous
            if self._dir is None or self._loaded_plugins_ok():
                return
            log.error("unexpected yt-dlp plugin was loaded; all plugins disabled")
            self._dir = None
            g.plugin_dirs.value = []
            self._unregister_plugins()

    def _loaded_plugins_ok(self) -> bool:
        from yt_dlp.extractor.youtube.pot._registry import _pot_providers
        package = self._plugin_root().joinpath(*POT_PLUGIN_PACKAGE)
        loaded = {name: Path(module.__file__).resolve()
                  for name, module in list(sys.modules.items())
                  if name.startswith("yt_dlp_plugins.") and getattr(module, "__file__", None)}
        providers = {cls.PROVIDER_NAME for cls in _pot_providers.value.values()
                     if cls.__module__.startswith("yt_dlp_plugins.")}
        return (loaded == {f"yt_dlp_plugins.extractor.{Path(name).stem}": package / name
                           for name in POT_PLUGIN_FILES}
                and providers == {"bgutil:http"})

    @staticmethod
    def _unregister_plugins() -> None:
        from yt_dlp import globals as g
        from yt_dlp.extractor.youtube.pot._registry import _pot_providers
        for registry in (_pot_providers.value, g.extractors.value, g.postprocessors.value,
                         g.plugin_ies.value, g.plugin_pps.value):
            for key, cls in list(registry.items()):
                if str(getattr(cls, "__module__", "")).startswith("yt_dlp_plugins"):
                    del registry[key]
        g.plugin_ies_overrides.value.clear()

    @staticmethod
    def _ping(server: _PotServer | None, timeout: float = 1.0) -> bool:
        if server is None or not server.alive:
            return False
        request = urllib.request.Request(f"http://{POT_HOST}:{server.port}/ping")
        request.add_unredirected_header("Authorization", f"Bearer {server.token}")
        try:
            # 시스템 프록시나 리디렉션으로 토큰이 새지 않게 항상 직접 연결만 한다.
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}), _NoRedirectHandler(), _PotPingHandler(server))
            with opener.open(request, timeout=timeout) as response:
                return response.status == 200
        except Exception:
            return False

    def ensure_running(self) -> bool:
        """서버가 응답 가능한 상태임을 보장. 실패해도 예외 없이 False 만 돌려주고
        다운로드는 계속 진행한다(유튜브 외 사이트는 토큰이 필요 없으므로)."""
        if self._closed.is_set():
            return False
        if self._ping(self.current_server()):
            return True
        with self._lock:
            if self._closed.is_set() or not self._dir:
                return False
            # 토큰 계산 중이면 잠깐 응답이 늦을 수 있다. 다른 다운로드가 쓰는 서버를
            # 섣불리 끊지 않도록 한 번 더 길게 확인한다.
            if self._ping(self.current_server(), timeout=5.0):
                return True
            stale, self._server = self._server, None    # 죽이기 전에 자격부터 버린다
            if stale is not None:
                _kill_process_tree(stale.proc)
            server = self._spawn()
            if server is None:
                return False
            if not self._ping(server, timeout=5.0):
                log.error("POT server did not accept its own credentials")
                _kill_process_tree(server.proc)
                return False
            self._server = server
            if self.current_server() is None:           # 등록하는 사이에 끝난 경우
                return False
            log.info("POT server ready (pid %s, port %s)", server.proc.pid, server.port)
            return True

    def _command(self) -> list[str]:
        root = self._dir.resolve()                      # type: ignore[union-attr]
        return [
            str(root / "node.exe"),
            # 서버는 구글이 준 BotGuard JavaScript 를 실행한다. 파일 쓰기·자식 프로세스·
            # 네이티브 애드온을 막고, 읽기는 서버 폴더로 제한한다.
            "--permission", f"--allow-fs-read={root / 'server'}",
            str(root.joinpath(*POT_ENTRYPOINT)),
        ]

    @staticmethod
    def _environment() -> dict[str, str]:
        """사용자 환경변수(비밀·프록시·NODE_OPTIONS)를 서버에 물려주지 않는다."""
        allowed = ("SYSTEMROOT", "WINDIR", "TEMP", "TMP")
        return {key: value for key, value in os.environ.items() if key.upper() in allowed}

    def _spawn(self) -> _PotServer | None:
        """서버를 백그라운드로 띄우고 파이프로 토큰을 주고 포트를 받는다."""
        token = secrets.token_urlsafe(32)
        try:
            proc = subprocess.Popen(
                self._command(),
                cwd=str(self._dir.resolve() / "server"),  # type: ignore[union-attr]
                env=self._environment(),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            log.exception("failed to spawn POT server")
            return None
        log.info("POT server spawned (pid %s)", proc.pid)

        first_line: queue.Queue[bytes] = queue.Queue(maxsize=1)

        def drain() -> None:
            # 첫 줄 뒤에도 계속 비워 파이프가 차서 서버가 멈추는 일을 막는다.
            with contextlib.suppress(OSError, ValueError):
                first_line.put(proc.stdout.readline(4096))  # type: ignore[union-attr]
                while proc.stdout.read(65536):              # type: ignore[union-attr]
                    pass
            # stdout 이 닫혔다 = 자식이 끝났거나 더는 정상이 아니다.
            self._discard(proc)

        threading.Thread(target=drain, name="pot-stdout", daemon=True).start()
        try:
            proc.stdin.write(json.dumps({"token": token}).encode("ascii") + b"\n")  # type: ignore[union-attr]
            proc.stdin.flush()                              # type: ignore[union-attr]
            deadline = time.monotonic() + POT_STARTUP_TIMEOUT
            while True:
                if self._closed.is_set():
                    raise RuntimeError("app is shutting down")
                try:
                    line = first_line.get(timeout=0.2)
                    break
                except queue.Empty:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("startup timed out") from None
            if not line:
                raise RuntimeError("exited before becoming ready")
            ready = json.loads(line)
            port = ready.get("port")
            if (ready.get("ready") is not True or ready.get("pid") != proc.pid
                    or type(port) is not int or not 0 < port < 65536):
                raise RuntimeError("invalid handshake")
            self._generation += 1
            return _PotServer(proc, port, token, self._generation)
        except (OSError, RuntimeError, ValueError, AttributeError) as exc:
            log.error("POT server startup failed: %s", exc)
            _kill_process_tree(proc)
            return None

    def stop(self) -> None:
        """앱 종료 시 서버 프로세스 정리(좀비 node.exe 방지)."""
        self._closed.set()           # 기동 대기 중인 스레드도 바로 풀려나게 잠금 전에 알린다.
        with self._lock:
            server, self._server = self._server, None
        if server is None:
            return
        with contextlib.suppress(OSError):
            server.proc.stdin.close()                       # type: ignore[union-attr]
        with contextlib.suppress(subprocess.TimeoutExpired):
            server.proc.wait(timeout=1)
        _kill_process_tree(server.proc)
        log.info("POT server stopped")


# 앱 전역 인스턴스 (import 시점엔 서버를 띄우지 않는다 — ensure_running() 에서 지연 기동)
POT = PotProvider()


def youtube_extractor_args(client: str | None = None) -> dict:
    """유튜브용 yt-dlp extractor_args — POT 서버 주소만 넘긴다.

    player_client 는 일부러 건드리지 않는다. 직접 고른 클라이언트
    (tv_simply/tv/web/mweb)는 토큰이 있어도 화질이 360p 이하로 잘리거나
    아예 포맷이 비었고, yt-dlp 기본 선택에 맡겨야 144p~2160p 가 다 나온다.
    어떤 클라이언트가 살아 있는지는 유튜브 사정에 따라 계속 바뀌므로,
    client=None(기본)으로 먼저 시도하고 실패하면 사다리를 내려간다."""
    args: dict = {"youtubepot-bgutilhttp": {"base_url": [POT.base_url]}}
    if client:
        args["youtube"] = {"player_client": [client]}
    return args


# ============================================================
#  엔진(yt-dlp) 수동 새로 고침
# ============================================================

# 상업 배포본은 기본적으로 릴리스 lock에 검토·고정되어 서명된 앱 내부 엔진만 사용한다.
# 수동 새로 고침은 자동 업데이트가 아니다. 사용자가 눌렀을 때만 publisher 서명
# manifest가 고정한 PyPI wheel 두 개(yt-dlp + yt-dlp-ejs)를 받고, 다음 실행부터
# 검증된 payload만 로드한다. ENGINE_AUTO_UPDATE_ENABLED 는 파일 앞부분에서 계속 False다.
PYPI_TRUSTED_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org"})
ENGINE_MANIFEST_HOSTS = frozenset({"raw.githubusercontent.com"})
ENGINE_NET_TIMEOUT = 20
ENGINE_MAX_WHEEL = publisher_update.ENGINE_MAX_WHEEL
ENGINE_MAX_MEMBERS = publisher_update.ENGINE_MAX_MEMBERS
ENGINE_MAX_UNCOMPRESSED = publisher_update.ENGINE_MAX_UNCOMPRESSED
ENGINE_MAX_MEMBER_BYTES = publisher_update.ENGINE_MAX_MEMBER_BYTES
ENGINE_PROBE_TIMEOUT = 25
ENGINE_STALE_DAYS = 90


class EngineUpdateError(RuntimeError):
    """사용자에게 짧은 한국어 원인을 보여 줄 수 있는 엔진 갱신 실패."""


def engine_update_dir() -> Path:
    """앱이 서명 검증을 거쳐 내려받은 엔진을 두는 앱 소유 폴더."""
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_ID / "engine"


def engine_state_path() -> Path:
    """수동 새로 고침 상태(마지막 성공 시각 등). 자동 확인 타이머가 아니다."""
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_ID / "engine.json"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".atomic-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(OSError):
            Path(temporary).unlink()


def _write_bytes_sync(path: Path, data: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _read_engine_state() -> dict:
    try:
        data = json.loads(engine_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _write_engine_state(**patch) -> None:
    data = _read_engine_state()
    data.update(patch)
    try:
        publisher_update.atomic_json(engine_state_path(), data)
    except OSError:
        log.warning("engine state 기록 실패", exc_info=True)


def _engine_version_age_days(version: str) -> int | None:
    """yt-dlp 의 날짜형 버전(YYYY.MM.DD[.N])이 얼마나 오래됐는지."""
    parts = str(version or "").split(".")
    if len(parts) < 3:
        return None
    try:
        year, month, day = (int(parts[index]) for index in range(3))
        import datetime as dt
        built = dt.date(year, month, day)
        if year < 2020:
            return None
        return max(0, (dt.datetime.now(dt.timezone.utc).date() - built).days)
    except (TypeError, ValueError, OverflowError):
        return None


def signed_engine_status() -> dict:
    """설정 화면과 bootstrap 에 보내는 엔진 상태(비밀·경로 없음)."""
    active_version = str(getattr(yt_dlp.version, "__version__", ""))
    active_external = _ENGINE_PATH is not None and _ENGINE_SELECTED_VERSION is not None
    pointer = _read_engine_target()
    state = _read_engine_state()
    refreshed_at = state.get("last_refresh")
    if type(refreshed_at) not in (int, float):
        refreshed_at = 0
    age = _engine_version_age_days(active_version)
    pending = pointer if pointer and pointer != active_version else None
    return {
        "active_version": active_version,
        "active_source": "refreshed" if active_external else "bundled",
        "bundled_version": BUNDLED_ENGINE_VERSION,
        "pending_version": pending or "",
        "boot_failed": bool(_ENGINE_BOOT_ERROR),
        "last_refresh": refreshed_at,
        "age_days": age if age is not None else -1,
        "stale": age is not None and age >= ENGINE_STALE_DAYS,
        "can_restore": bool(pointer or active_external),
    }


def _version_at_least(actual: tuple[int, ...], minimum: tuple[int, ...]) -> bool:
    width = max(len(actual), len(minimum))
    actual += (0,) * (width - len(actual))
    minimum += (0,) * (width - len(minimum))
    return actual >= minimum


def _run_engine_probe(root: Path, verified: publisher_update.VerifiedEngine, node: Path) -> None:
    """활성화 전에 새 payload를 별도 프로세스에서 import/의존성 검사한다.

    probe는 같은 exe/파이썬의 숨겨진 --engine-probe 진입점이다. 이 프로세스가
    죽거나 output을 쓰지 못해도 현재 앱과 기존 엔진에는 영향이 없다."""
    payload = root / "payload"
    provider = potprovider_dir()
    plugin = provider / "plugin" if provider is not None else None
    if not payload.is_dir() or plugin is None or not plugin.is_dir():
        raise EngineUpdateError("앱의 연결 도구가 없어 새 엔진을 검사할 수 없습니다")
    output_fd, output_name = tempfile.mkstemp(prefix=".engine-probe-out-", dir=str(root.parent))
    error_fd, error_name = tempfile.mkstemp(prefix=".engine-probe-err-", dir=str(root.parent))
    os.close(output_fd)
    output, error_output = Path(output_name), Path(error_name)
    if getattr(sys, "frozen", False):
        command = [sys.executable, "--engine-probe"]
    else:
        command = [sys.executable, "-I", str(Path(__file__).resolve()), "--engine-probe"]
    command += [
        str(output), str(payload), verified.version,
        verified.components["yt-dlp-ejs"].version, str(node), str(plugin),
    ]
    proc = None
    try:
        with os.fdopen(error_fd, "wb") as error_stream:
            proc = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=error_stream, cwd=str(root.parent),
                env=PotProvider._environment(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            _YTDLP_CHILDREN.add(proc)       # 종료 마감에도 남지 않게 한다
            try:
                proc.wait(timeout=ENGINE_PROBE_TIMEOUT)
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc)
                raise EngineUpdateError("새 엔진 검사가 시간 안에 끝나지 않았습니다") from None
        if proc.returncode != 0:
            log.warning("engine probe exited with %s: %s", proc.returncode,
                        error_output.read_bytes()[:4096].decode("utf-8", "replace"))
            raise EngineUpdateError("새 엔진 시작 검사를 통과하지 못했습니다")
        try:
            raw = output.read_bytes()
        except OSError as exc:
            raise EngineUpdateError("새 엔진 검사 결과를 읽지 못했습니다") from exc
        if len(raw) > 8192:
            raise EngineUpdateError("새 엔진 검사 결과가 올바르지 않습니다")
        try:
            result = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError) as exc:
            raise EngineUpdateError("새 엔진 검사 결과가 올바르지 않습니다") from exc
        valid = (isinstance(result, dict) and result.get("ok") is True
                 and result.get("version") == verified.version
                 and result.get("ejs") == verified.components["yt-dlp-ejs"].version
                 and result.get("pot") is True)
        if not valid:
            log.warning("engine probe rejected payload: %s", result.get("error") if isinstance(result, dict) else type(result).__name__)
            raise EngineUpdateError("새 엔진이 지금 앱의 연결 도구와 맞지 않습니다")
    finally:
        for path in (output, error_output):
            with contextlib.suppress(OSError):
                path.unlink()


class SignedEngineUpdater:
    """사용자가 누르는 publisher-signed 엔진 새로 고침.

    이 클래스는 절대 스스로 시작하지 않는다. 활성화는 버전 디렉터리를 통째로 검증하고
    별도 프로세스 probe가 성공한 뒤 current.txt 하나를 원자적으로 바꾸는 순서다.
    실행 중인 프로세스의 yt_dlp 모듈은 바꾸지 않으므로 다운로드 목록/대기열은 그대로다."""

    def __init__(self, current_version: str, open_url: Callable, *,
                 public_key: str = publisher_update.PUBLIC_KEY,
                 node_path: Callable = pot_node_path,
                 node_version: Callable = pot_node_version,
                 probe: Callable | None = None):
        self._current = current_version
        self._open_url = open_url
        self._public_key = public_key
        self._node_path = node_path
        self._node_version = node_version
        self._probe = probe or _run_engine_probe

    def _fetch_bytes(self, url: str, hosts: frozenset[str], limit: int, label: str) -> bytes:
        _require_trusted_https_url(url, hosts, label)
        with self._open_url(url) as response:
            _require_trusted_response_url(response, url, hosts, label + " 리디렉션")
            raw = response.read(limit + 1)
        if len(raw) > limit:
            raise RuntimeError(label + " 응답이 너무 큽니다")
        return raw

    def _fetch_json(self, url: str, hosts: frozenset[str], limit: int, label: str) -> dict:
        raw = self._fetch_bytes(url, hosts, limit, label)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError) as exc:
            raise RuntimeError(label + " 형식이 올바르지 않습니다") from exc
        if not isinstance(data, dict):
            raise RuntimeError(label + " 형식이 올바르지 않습니다")
        return data

    def _check_pypi_metadata(self, component: publisher_update.EngineComponent) -> None:
        """publisher manifest가 가리키는 파일이 PyPI의 같은 버전 파일과 정확히 같은지 대조."""
        api_url = f"https://pypi.org/pypi/{component.name}/{component.version}/json"
        data = self._fetch_json(api_url, PYPI_TRUSTED_HOSTS, 4 * 1024 * 1024, "PyPI 엔진 정보")
        info = data.get("info")
        if not isinstance(info, dict) or info.get("version") != component.version:
            raise RuntimeError("PyPI 버전 정보가 엔진 정보와 다릅니다")
        files = data.get("urls")
        matches = []
        for item in files if isinstance(files, list) else []:
            if not isinstance(item, dict) or item.get("yanked"):
                continue
            if item.get("filename") == component.filename and item.get("packagetype") == "bdist_wheel":
                matches.append(item)
        if len(matches) != 1:
            raise RuntimeError("PyPI에서 엔진 wheel을 정확히 하나 찾지 못했습니다")
        item = matches[0]
        digests = item.get("digests")
        sha = digests.get("sha256") if isinstance(digests, dict) else None
        if (item.get("url") != component.url or item.get("size") != component.size
                or sha != component.sha256):
            raise RuntimeError("PyPI wheel 정보가 서명된 엔진 정보와 다릅니다")

    def _download_component(self, component: publisher_update.EngineComponent) -> tuple[bytes, publisher_update.WheelInspection]:
        with self._open_url(component.url) as response:
            _require_trusted_response_url(
                response, component.url, PYPI_TRUSTED_HOSTS, "엔진 wheel 리디렉션")
            length = response.headers.get("Content-Length") if hasattr(response, "headers") else None
            if length:
                try:
                    if int(length) != component.size:
                        raise RuntimeError("엔진 wheel 응답 크기가 서명 정보와 다릅니다")
                except ValueError as exc:
                    raise RuntimeError("엔진 wheel 응답 크기가 올바르지 않습니다") from exc
            blob = response.read(component.size + 1)
        if len(blob) != component.size:
            raise RuntimeError("엔진 wheel 다운로드 크기가 서명 정보와 다릅니다")
        return blob, publisher_update.inspect_wheel(blob, component)

    def _compatibility_check(self, verified: publisher_update.VerifiedEngine,
                             yt_inspection: publisher_update.WheelInspection) -> Path:
        if verified.requires["bgutil"] != POT_PLUGIN_VERSION:
            raise EngineUpdateError(
                "이 엔진은 지금 앱의 YouTube 연결 도구와 맞지 않습니다. 앱 업데이트를 먼저 확인해 주세요")
        node = self._node_path()
        node_version = self._node_version()
        if node is None or node_version is None:
            raise EngineUpdateError("앱의 JavaScript 실행 도구를 확인하지 못해 엔진을 바꾸지 않았습니다")
        if yt_inspection.node_min is not None and not _version_at_least(node_version, yt_inspection.node_min):
            raise EngineUpdateError(
                "이 엔진이 요구하는 Node 버전이 지금 앱보다 높습니다. 앱 업데이트를 먼저 확인해 주세요")
        return node

    def refresh(self, progress: Callable[[str, int, str], None]) -> dict:
        """서명 엔진을 받아 다음 실행용으로 활성화한다. 예외는 EngineUpdateError로 통일."""
        staging: Path | None = None
        try:
            progress("check", 2, "엔진 정보를 확인하고 있습니다")
            raw = self._fetch_bytes(
                publisher_update.ENGINE_CHANNEL_URL, ENGINE_MANIFEST_HOSTS,
                publisher_update.ENGINE_MANIFEST_LIMIT, "서명된 엔진 정보")
            verified = publisher_update.verify_engine_manifest(
                raw, BUNDLED_ENGINE_VERSION, minimum=BUNDLED_ENGINE_VERSION,
                public_key=self._public_key, enforce_expiry=True)
            _write_engine_state(last_check=time.time())
            current_tuple = publisher_update.version_tuple(self._current)
            latest_tuple = publisher_update.version_tuple(verified.version)
            if latest_tuple <= current_tuple:
                return {"ok": True, "state": "unchanged", "version": self._current,
                        "restart_required": False,
                        "message": "이미 최신 엔진을 사용하고 있습니다"}

            progress("verify", 8, "엔진 출처를 대조하고 있습니다")
            components = [verified.components["yt-dlp"], verified.components["yt-dlp-ejs"]]
            for component in components:
                self._check_pypi_metadata(component)

            blobs, inspections = {}, {}
            for index, component in enumerate(components):
                progress("download", 15 + index * 25,
                         "엔진 파일을 받고 있습니다" if index == 0 else "연결 도구 파일을 받고 있습니다")
                blob, inspection = self._download_component(component)
                blobs[component.name] = blob
                inspections[component.name] = inspection
            publisher_update.validate_engine_pair(
                inspections["yt-dlp"], inspections["yt-dlp-ejs"], verified.components)
            node = self._compatibility_check(verified, inspections["yt-dlp"])

            progress("stage", 68, "엔진을 안전하게 풀고 있습니다")
            base = engine_update_dir()
            versions = base / "versions"
            versions.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix=".engine-stage-", dir=str(versions)))
            (staging / "artifacts").mkdir()
            (staging / "payload").mkdir()
            for component in components:
                _write_bytes_sync(staging / "artifacts" / component.filename, blobs[component.name])
            _write_bytes_sync(staging / "manifest.json", raw)
            for component in components:
                publisher_update.extract_wheel(
                    blobs[component.name], component, inspections[component.name], staging / "payload")
            publisher_update.verify_installed_engine(
                staging, expected_version=verified.version, minimum=BUNDLED_ENGINE_VERSION,
                public_key=self._public_key, enforce_expiry=False)

            progress("probe", 84, "새 엔진이 켜지는지 확인하고 있습니다")
            self._probe(staging, verified, node)

            progress("activate", 94, "새 엔진을 다음 실행에 연결하고 있습니다")
            canonical = versions / verified.version
            if canonical.exists() or canonical.is_symlink():
                if (canonical.parent != versions or canonical.name != verified.version
                        or publisher_update._reparse(canonical)):
                    raise RuntimeError("엔진 설치 경로가 올바르지 않습니다")
                shutil.rmtree(canonical)
            os.replace(staging, canonical)
            staging = None
            publisher_update.verify_installed_engine(
                canonical, expected_version=verified.version, minimum=BUNDLED_ENGINE_VERSION,
                public_key=self._public_key, enforce_expiry=False)
            _atomic_write_text(base / ENGINE_CURRENT_FILE, verified.version + "\n")
            _write_engine_state(last_refresh=time.time(), last_version=verified.version)
            progress("done", 100, "엔진 새로 고침이 끝났습니다")
            return {"ok": True, "state": "updated", "version": verified.version,
                    "restart_required": True,
                    "message": "새 엔진은 앱을 다시 시작하면 적용됩니다"}
        except EngineUpdateError:
            raise
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError) as exc:
            raise EngineUpdateError("인터넷 연결 또는 엔진 서버 상태를 확인한 뒤 다시 시도해 주세요") from exc
        except OSError as exc:
            raise EngineUpdateError("엔진 파일을 저장하지 못했습니다. 디스크 공간과 권한을 확인해 주세요") from exc
        except Exception as exc:
            log.warning("signed engine refresh failed: %s", type(exc).__name__, exc_info=True)
            raise EngineUpdateError("엔진 정보가 올바르지 않아 안전을 위해 중단했습니다") from exc
        finally:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)

    def restore_builtin(self) -> dict:
        """다음 실행부터 번들 엔진으로 돌아가도록 활성화 포인터만 제거한다."""
        try:
            (engine_update_dir() / ENGINE_CURRENT_FILE).unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise EngineUpdateError("처음 엔진으로 되돌리지 못했습니다") from exc
        global _ENGINE_BOOT_ERROR
        _ENGINE_BOOT_ERROR = ""
        _write_engine_state(restored_builtin_at=time.time())
        return {"ok": True, "state": "restored", "version": BUNDLED_ENGINE_VERSION,
                "restart_required": True,
                "message": "앱을 다시 시작하면 처음 엔진으로 돌아갑니다"}


def looks_like_bot_check(err: str) -> bool:
    """'로봇이 아님을 확인' 요구. 'Sign in' 문구가 들어 있지만 로그인 영상이 아니다."""
    e = (err or "").lower()
    return "not a bot" in e or "unusual traffic" in e or "captcha" in e


def looks_like_login_error(err: str) -> bool:
    """yt-dlp 오류 메시지가 '로그인/인증 필요'로 보이면 True.
    이때만 쿠키를 자동으로 한 번 더 시도한다(평소엔 쿠키를 건드리지 않음)."""
    if looks_like_bot_check(err):
        return False
    e = (err or "").lower()
    keys = (
        "login", "log in", "sign in", "private", "members-only", "member-only",
        "available to this channel's members", "account", "authenticat",
        "cookies", "age-restricted", "age restricted", "confirm your age",
        "로그인", "회원", "비공개",
    )
    return any(k in e for k in keys)


def detect_cookie_browser() -> str | None:
    """실제 쿠키 DB가 있는 브라우저만 반환한다. 명시적 opt-in 뒤에만 호출한다."""
    local_raw = os.environ.get("LOCALAPPDATA")
    appdata_raw = os.environ.get("APPDATA")
    local = Path(local_raw) if local_raw else None
    appdata = Path(appdata_raw) if appdata_raw else None

    def chromium_has_db(root: Path | None, opera: bool = False) -> bool:
        if root is None:
            return False
        profiles = [root] if opera else [root / "Default"]
        if not opera:
            try:
                profiles.extend(p for p in root.glob("Profile *") if p.is_dir())
            except OSError:
                return False
        return any((profile / "Network" / "Cookies").is_file()
                   or (profile / "Cookies").is_file() for profile in profiles)

    candidates: list[tuple[str, bool]] = []
    if local is not None:
        candidates.extend([
            ("chrome", chromium_has_db(local / "Google" / "Chrome" / "User Data")),
            ("edge", chromium_has_db(local / "Microsoft" / "Edge" / "User Data")),
            ("whale", chromium_has_db(local / "Naver" / "Naver Whale" / "User Data")),
            ("brave", chromium_has_db(local / "BraveSoftware" / "Brave-Browser" / "User Data")),
            ("vivaldi", chromium_has_db(local / "Vivaldi" / "User Data")),
        ])
    if appdata is not None:
        firefox_root = appdata / "Mozilla" / "Firefox" / "Profiles"
        try:
            firefox_ok = any(p.is_file() for p in firefox_root.glob("*/cookies.sqlite"))
        except OSError:
            firefox_ok = False
        candidates.extend([
            ("firefox", firefox_ok),
            ("opera", chromium_has_db(
                appdata / "Opera Software" / "Opera Stable", opera=True)),
        ])
    return next((name for name, exists in candidates if exists), None)


def looks_like_drm(err: str) -> bool:
    """오류 메시지가 DRM 보호 콘텐츠로 보이면 True. 이때는 재시도/우회하지 않고
    'DRM 미지원'을 사용자에게 안내한 뒤 중단한다(DRM 우회는 불법이라 미구현)."""
    e = (err or "").lower()
    return any(k in e for k in DRM_HINTS)


def looks_like_output_error(err: str) -> bool:
    """'다 받아놓고 저장하는 데서' 실패한 경우인지 판별.

    네트워크가 아니라 디스크 문제라서, 다른 다운로드 방식으로 재시도해봐야
    똑같이 실패한다. 재시도 사다리를 타지 않고 즉시 원인을 알려야 한다."""
    e = (err or "").lower()
    return any(k in e for k in OUTPUT_ERROR_HINTS)


# 오류 종류 → 원문에 들어 있는 표현. 위에서부터 먼저 맞는 것을 쓴다.
# 이름은 web_ui/index.html 의 ERROR_GUIDE 와 같아야 한다(test_ui.cjs 가 검사).
_ERROR_KIND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (kind, re.compile(pattern, re.IGNORECASE)) for kind, pattern in (
        ("quality", r"requested format is not available|이 화질로는"),
        ("cookie_locked", r"could not copy.*cookie|쿠키를 읽지 못"),
        ("busy", r"분석 작업이 많|대기 중인 작업이"),
        ("expired", r"만료되었습니다"),
        ("url", r"unsupported url|올바른 공개 링크|내부·로컬|non-global"),
        ("rate_limit", r"\b429\b|too many requests"),
        ("ffmpeg", r"ffmpeg|ffprobe"),
    ))
_ERROR_KIND_FALLBACK: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (kind, re.compile(pattern, re.IGNORECASE)) for kind, pattern in (
        ("forbidden", r"\b403\b|forbidden"),
        ("unavailable", r"\b404\b|unavailable|not available|removed"),
        ("network", r"timed? ?out|getaddrinfo|서버 주소를 확인|connection|network|"
                    r"unreachable|resolve"),
    ))


def classify_error(err: str | None) -> str:
    """yt-dlp/OS 오류 '원문'을 화면 안내에 쓸 종류로 나눈다."""
    err = err or ""
    if looks_like_bot_check(err):
        return "bot_check"
    if looks_like_drm(err):
        return "drm"
    if looks_like_output_error(err) or "저장 폴더" in err:
        return "output"
    for kind, pattern in _ERROR_KIND_PATTERNS:
        if pattern.search(err):
            return kind
    if looks_like_login_error(err):
        return "login"
    return next((kind for kind, pattern in _ERROR_KIND_FALLBACK if pattern.search(err)), "unknown")


def friendly_error(err: str) -> str:
    """yt-dlp/OS 의 원문 오류를 사용자가 읽을 수 있는 한 줄로 바꾼다.

    원문을 그대로 띄우면 'Requested format is not available' 처럼 진짜 원인과
    상관없는 영어 문장이 화면에 남는다."""
    if not err:
        return "다운로드에 실패했습니다."
    err = redact_urls_in_text(err)
    if looks_like_output_error(err):
        return ("저장 폴더에 파일을 쓰지 못했습니다 — 같은 이름의 파일이 "
                "재생 중이거나 다른 프로그램에서 열려 있는지 확인해 주세요.")
    e = err.lower()
    if looks_like_bot_check(err):
        return "사이트가 자동 접속인지 확인하려고 요청을 잠시 막았습니다."
    if "requested format is not available" in e:
        return "이 화질로는 받을 수 없습니다. 다른 화질로 시도해 주세요."
    if "could not copy" in e and "cookie" in e:
        return "브라우저 쿠키를 읽지 못했습니다 — 브라우저를 닫고 다시 시도해 주세요."
    if "sign in" in e or "login" in e:
        return "로그인이 필요한 영상입니다."
    lines = [ln.strip() for ln in err.splitlines() if ln.strip()]
    return (lines[0] if lines else err)[:200]


# ============================================================
#  서비스: 영상 정보 분석
# ============================================================

class _YtdlpLogCapture:
    """ignoreerrors로 삼켜지는 항목별 오류를 다시 수집하기 위한 yt-dlp logger."""

    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def debug(self, _message: str) -> None:
        return

    def warning(self, message: str) -> None:
        self.warnings.append(str(message))

    def error(self, message: str) -> None:
        self.errors.append(str(message))


@dataclass
class AnalysisResult:
    title: str
    meta: str                 # 한 줄 요약 (플레이리스트 여부도 이 문구에 반영)
    heights: list[int] = field(default_factory=list)
    thumbnail: str = ""       # 미리보기 썸네일 URL (없으면 빈 문자열)
    is_playlist: bool = False
    playlist_count: int = 0
    playlist_mixed: bool = False  # watch?v=...&list=...처럼 단일/전체 선택이 필요한 주소


class VideoAnalyzer:
    """yt-dlp로 메타데이터만 가져온다 (다운로드 X). UI 비의존."""

    def probe(self, url: str, cookies_browser: str | None = None,
              cancel: threading.Event | None = None) -> AnalysisResult:
        validate_public_http_url(url)
        if cookies_browser is not None and cookies_browser not in COOKIE_BROWSERS:
            raise ValueError("지원하지 않는 브라우저 쿠키 설정입니다")
        playlist_mixed = is_mixed_video_playlist_url(url)
        log_capture = _YtdlpLogCapture()
        opts: dict = {"quiet": True, "no_warnings": True, "skip_download": True,
                      "socket_timeout": SOCKET_TIMEOUT,
                      "cachedir": ytdlp_cache_dir(),
                      # 재생목록 안의 삭제·비공개 항목 하나가 전체 분석을 죽이지 않게 한다.
                      # 치명적 추출 실패는 아래에서 수집한 첫 오류로 다시 던진다.
                      "ignoreerrors": True, "logger": log_capture}
        if playlist_mixed:
            # v+list 주소도 분석과 기본 다운로드는 '이 영상만'이다. 목록 전체는
            # 확인 팝업에서 사용자가 명시적으로 골랐을 때만 풀어준다.
            opts["noplaylist"] = True
        # 분석 단계에서도 토큰이 있어야 실제 화질 목록이 채워진다.
        if is_youtube(url):
            POT.ensure_running()
            opts["extractor_args"] = youtube_extractor_args()
        elif is_tiktok(url):
            opts["http_headers"] = tiktok_browser_headers()
        if cookies_browser:
            # (browser, profile, keyring, container) 4-튜플이어야 한다.
            opts["cookiesfrombrowser"] = (cookies_browser, None, None, None)
        def extract_or_raise(extract_opts: dict, capture: _YtdlpLogCapture) -> dict:
            with _guarded_youtube_dl(extract_opts, cancel) as ydl:
                extracted = ydl.extract_info(url, download=False)
            if extracted is None:
                first_error = capture.errors[0] if capture.errors else ""
                raise yt_dlp.utils.DownloadError(
                    first_error or "영상 정보를 가져오지 못했습니다")
            return extracted

        try:
            info = extract_or_raise(opts, log_capture)
        except Exception as first_exc:
            if (_is_set(cancel) or is_youtube(url) or "http_headers" in opts
                    or looks_like_login_error(str(first_exc))):
                raise
            retry_capture = _YtdlpLogCapture()
            retry_opts = {**opts, "http_headers": Downloader._headers_for(url),
                          "logger": retry_capture}
            info = extract_or_raise(retry_opts, retry_capture)

        if _is_set(cancel):
            raise yt_dlp.utils.DownloadCancelled("분석을 취소했습니다")

        if info.get("_type") == "playlist":
            raw_entries = info.get("entries") or []
            if isinstance(raw_entries, (list, tuple)):
                entries = list(raw_entries)
            else:
                try:
                    entries = list(raw_entries)
                except TypeError:
                    entries = []
            first = next((e for e in entries if e), None)
            title = info.get("title", "(제목 없음)")
            count = int(info.get("playlist_count") or len(entries) or 0)
            meta = f"📃 플레이리스트  ·  영상 {len(entries)}개 (전체 일괄 다운로드)"
            return AnalysisResult(
                title=title, meta=meta,
                heights=self._heights(first or {}),
                thumbnail=(self._thumb(first or {}, cancel)
                           or self._thumb(info, cancel)),
                is_playlist=True,
                playlist_count=count,
                playlist_mixed=playlist_mixed,
            )

        title = info.get("title", "(제목 없음)")
        channel = info.get("uploader") or info.get("channel") or ""
        dur = int(info.get("duration") or 0)
        m, s = divmod(dur, 60)
        heights = self._heights(info)
        max_h = max(heights) if heights else None
        max_str = f"최대 {max_h}p" if max_h else "화질 정보 없음"

        parts = []
        if channel:
            parts.append(f"🎬 {channel}")
        parts.append(f"⏱ {m}:{s:02d}")
        parts.append(max_str)
        return AnalysisResult(title=title, meta="  ·  ".join(parts),
                              heights=heights, thumbnail=self._thumb(info, cancel),
                              playlist_mixed=playlist_mixed)

    @staticmethod
    def _heights(info: dict) -> list[int]:
        """실제 영상 트랙의 '짧은 변' 해상도만 모은다.

        화질 표기(1080p)는 짧은 변 기준 — 세로 1080×1920 영상도 1080p다.
        height 그대로 쓰면 세로 영상에서 최대가 1920으로 잡혀 받을 수 없는
        1440p/2160p 선택지가 뜬다. 미리보기 스토리보드(mhtml)는 제외."""
        formats = info.get("formats") or []
        hs = {
            min(f["height"], f["width"]) if isinstance(f.get("width"), int)
            else f["height"]
            for f in formats
            if isinstance(f.get("height"), int)
            and f.get("vcodec") not in (None, "none")
            and f.get("ext") != "mhtml"
        }
        return sorted(hs)

    THUMB_MAX_BYTES = 1_500_000
    THUMB_TIMEOUT = 6.0

    @classmethod
    def _thumb_candidates(cls, info: dict) -> list[str]:
        """화면에 적당한 크기(240~960px) HTTPS 썸네일 후보를 우선 정렬한다."""
        preferred: list[tuple[int, str]] = []
        fallback: list[str] = []
        raw_list = info.get("thumbnails")
        if isinstance(raw_list, list):
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                url = item.get("url")
                if not isinstance(url, str) or not url.lower().startswith("https://"):
                    continue
                w = item.get("width")
                if isinstance(w, int) and 240 <= w <= 960:
                    preferred.append((abs(w - 480), url))
                else:
                    fallback.append(url)
        preferred.sort(key=lambda pair: pair[0])
        ordered: list[str] = [u for _, u in preferred]
        direct = info.get("thumbnail")
        if isinstance(direct, str) and direct.lower().startswith("https://"):
            ordered.append(direct)
        ordered.extend(reversed(fallback))
        seen: set[str] = set()
        unique: list[str] = []
        for u in ordered:
            if u not in seen:
                seen.add(u)
                unique.append(u)
        return unique[:3]

    @staticmethod
    def _detect_image_mime(raw: bytes) -> str:
        if raw.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            return "image/webp"
        return ""

    @classmethod
    def _thumb(cls, info: dict, cancel: threading.Event | None = None) -> str:
        """WebView 외부 직접 요청 대신 backend pinned HTTPS로 받아 data URI로 반환."""
        for candidate in cls._thumb_candidates(info):
            if _is_set(cancel):
                return ""
            try:
                safe_url = validate_public_http_url(candidate, require_https=True)
                req = urllib.request.Request(safe_url, headers={
                    "User-Agent": BROWSER_UA,
                    "Accept": "image/jpeg,image/png,image/webp,image/*;q=0.8",
                })
                with _open_public_url(req, timeout=cls.THUMB_TIMEOUT) as resp:
                    raw = resp.read(cls.THUMB_MAX_BYTES + 1)
                if not (0 < len(raw) <= cls.THUMB_MAX_BYTES):
                    continue
                mime = cls._detect_image_mime(raw)
                if not mime:
                    continue
                encoded = base64.b64encode(raw).decode("ascii")
                return f"data:{mime};base64,{encoded}"
            except (urllib.error.URLError, OSError, ValueError, RuntimeError):
                continue
        return ""


# ============================================================
#  서비스: 다운로드
# ============================================================

# 사용자가 취소했을 때 on_done(err) 로 전달되는 내부 신호값 (실제 에러 아님).
DOWNLOAD_CANCELLED = "__download_cancelled__"


class HarvestError(RuntimeError):
    """완성 파일을 최종 저장 폴더에 확정하지 못했을 때 발생한다.

    네트워크 재시도로 해결할 수 없는 오류이며, 호출자는 성공 처리하거나 작업
    폴더를 삭제하면 안 된다. recovery_dir에는 사용자가 직접 복구할 수 있는
    완성본/중간 산출물이 남아 있다.
    """

    def __init__(self, message: str, recovery_dir: str):
        super().__init__(message)
        self.recovery_dir = recovery_dir


@dataclass(frozen=True)
class Mp4Tracks:
    seconds: dict[str, float]    # "vide"/"soun" 첫 트랙의 재생 길이. 0 은 모름(조각 MP4)
    cover: bool
    bad_timescale: bool          # 주 트랙의 시간 단위(mdhd)가 0 이거나 없음
    truncated: bool              # 파일이 상자 크기보다 짧게 끝남


MP4_MOOV_MAX_BYTES = 256 * 1024 * 1024   # 하루짜리 60fps 영상도 100MB 안팎이다


def _mp4_boxes(f, pos: int, end: int):
    """[pos, end) 안의 MP4 상자를 (종류, 내용 시작, 끝) 으로 차례로 준다."""
    while pos + 8 <= end:
        f.seek(pos)
        size, kind = struct.unpack(">I4s", f.read(8))
        head = 8
        if size == 1:
            if pos + 16 > end:           # 크기 칸에서 잘렸다. 끝을 넘는 상자로 알린다
                yield kind, end, pos + 16
                return
            size, head = struct.unpack(">Q", f.read(8))[0], 16
        elif size == 0:
            size = end - pos
        if size < head:
            return
        yield kind, pos + head, pos + size
        pos += size


def read_mp4_tracks(path: Path) -> Mp4Tracks | None:
    """주 영상·소리 트랙의 길이와 시간 단위를 MP4 구조에서 직접 읽는다. MP4 가 아니면 None.

    ffmpeg 경고 글로는 표지와 주 트랙을 구분할 수 없고, 잘린 파일도 정상으로 보인다."""
    try:
        end = path.stat().st_size
        with open(path, "rb") as f:
            top = list(_mp4_boxes(f, 0, end))
            start, stop = next((a, b) for kind, a, b in top if kind == b"moov")
            if stop - start > MP4_MOOV_MAX_BYTES:      # 깨진 크기 값
                return None
            f.seek(start)
            moov = f.read(min(stop, end) - start)      # read 는 요청한 만큼 먼저 할당한다
        m = io.BytesIO(moov)

        def number(at: int, v0: int, v1: int, wide: str) -> int:
            """FullBox 안의 값. 버전 1 은 앞의 시각 두 칸이 8바이트다."""
            fmt, offset = (wide, v1) if moov[at] else (">I", v0)
            return struct.unpack_from(fmt, moov, at + offset)[0]

        scale, seconds, bad = 0, {}, False
        for kind, a, b in _mp4_boxes(m, 0, len(moov)):
            if kind == b"mvhd":
                scale = number(a, 12, 20, ">I")
            if kind != b"trak":
                continue
            trak = {k: (x, y) for k, x, y in _mp4_boxes(m, a, b)}
            mdia = {k: x for k, x, _ in _mp4_boxes(m, *trak[b"mdia"])}
            name = moov[mdia[b"hdlr"] + 8:mdia[b"hdlr"] + 12].decode("latin-1")
            if name not in ("vide", "soun") or name in seconds:
                continue
            bad |= b"mdhd" not in mdia or number(mdia[b"mdhd"], 12, 20, ">I") == 0
            length = number(trak[b"tkhd"][0], 20, 28, ">Q")
            known = scale and length not in (0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF)
            seconds[name] = length / scale if known else 0.0
        if not seconds:
            return None
        tags = moov.rfind(b"ilst")
        return Mp4Tracks(seconds, tags >= 0 and moov.find(b"covr", tags) >= 0, bad, any(
            b > end and kind in (b"moov", b"mdat", b"moof") for kind, _, b in top))
    except (OSError, struct.error, IndexError, KeyError, StopIteration,
            OverflowError, MemoryError):
        return None


def broken_download(path: Path) -> str:
    """방금 받은 파일이 잘렸으면 "truncated", MP4 시간 단위가 깨졌으면 "timescale",
    MP4 인데 트랙 정보를 읽을 수 없으면 "unreadable"."""
    tracks = read_mp4_tracks(path)
    if tracks is not None:
        return "truncated" if tracks.truncated else "timescale" if tracks.bad_timescale else ""
    try:
        end = path.stat().st_size
        with open(path, "rb") as f:
            if f.read(8)[4:] in (b"ftyp", b"moov", b"mdat"):
                kinds = {kind for kind, _, _ in _mp4_boxes(f, 0, end)}
                # HEIC·AVIF 그림도 ftyp 로 시작하지만 맨 바깥에 meta 가 있다.
                return "unreadable" if kinds & {b"moov", b"mdat"} and b"meta" not in kinds else ""
            f.seek(0)                    # WebM: 첫 상자(EBML) 다음의 Segment 크기를 견준다
            for magic in (b"\x1a\x45\xdf\xa3", b"\x18\x53\x80\x67"):
                if f.read(4) != magic:
                    return ""
                first = f.read(1)[0]
                width = 9 - first.bit_length()
                size = int.from_bytes(bytes([first]) + f.read(width - 1)) - (1 << 7 * width)
                if size == (1 << 7 * width) - 1:         # 크기를 적지 않은 파일
                    return ""
                if f.tell() + size > end:
                    return "truncated"
                f.seek(size, os.SEEK_CUR)
            return ""
    except (OSError, IndexError, ValueError):
        return ""


def container_conversion_problem(seconds: float, has_audio: bool,
                                 result: Mp4Tracks | None) -> str:
    """WebM 등을 바꾼 MP4 가 온전하지 않으면 이유. seconds 는 원본 길이(모르면 0)."""
    if result is None or result.truncated:
        return "결과를 읽을 수 없음"
    if set(result.seconds) != {"vide", "soun"} - (set() if has_audio else {"soun"}):
        return f"트랙이 다름 {result}"
    length = max(result.seconds.values())
    if seconds and abs(length - seconds) > 1.0:
        return f"길이가 다름 {seconds:.2f}초 -> {length:.2f}초"
    return ""


def mp4_conversion_problem(source: Mp4Tracks | None, result: Mp4Tracks | None) -> str:
    """변환 결과가 원본과 다르면 이유, 같으면 빈 문자열."""
    if source is None:                   # MP4 구조가 아닌 원본은 견줄 값이 없다
        return ""
    if result is None:
        return "결과를 읽을 수 없음"
    if set(source.seconds) != set(result.seconds) or source.cover != result.cover:
        return f"트랙이 다름 {source} -> {result}"
    for name, before in source.seconds.items():
        # 소리 앞뒤 채움과 마지막 화면 길이 때문에 조금은 다를 수 있다.
        if before and abs(before - result.seconds[name]) > 0.5:
            return f"길이가 다름 {name} {before:.2f}초 -> {result.seconds[name]:.2f}초"
    return ""


class FfmpegNeededError(RuntimeError):
    """FFmpeg 없이는 받을 수 없는 영상. 방식을 바꿔 다시 시도해도 같다."""

    def __init__(self) -> None:
        super().__init__("이 영상은 영상과 소리를 합치거나 변환해야 해서 FFmpeg가 필요합니다.")


@dataclass
class DownloadConfig:
    url: str
    out_dir: str
    format_str: str
    is_audio_only: bool
    container: str
    ffmpeg_dir: str | None
    cookies_browser: str | None = None   # yt-dlp 브라우저 이름 (None=사용 안 함)
    embed_metadata: bool = True          # 메타데이터 + 썸네일(커버) 삽입
    use_playwright: bool = False         # 2단계 최후폴백. 소스(개인)=True, 배포 exe=False
    target_height: int | None = None     # 선택 화질(짧은 변 px). None=최고화질/음성만
    expected_height: int | None = None   # 완료 해상도 경고 기준(최고화질 선택 시 분석 최대치 포함)
    download_playlist: bool = False      # v+list 혼합 주소에서 사용자가 목록 전체를 명시적으로 골랐는지
    recovery_dir: str | None = None      # 새로 받지 않고, 여기 남은 완성본을 저장 폴더로 옮긴다


class Downloader:
    """yt-dlp 다운로드 래퍼. progress/완료 콜백 호출."""

    # 저장 폴더로 옮길 때 '빈 이름 고르기 → 옮기기' 를 한 덩어리로 묶는 잠금.
    # 동시 다운로드 두 개가 같은 이름을 동시에 집는 걸 막는다 (클래스 공유).
    _harvest_lock = threading.Lock()

    def __init__(self,
                 on_progress: Callable[[dict], None],
                 on_done: Callable[[bool, str | None], None],
                 on_item_done: Callable[[str, str | None], None] | None = None,
                 on_status: Callable[[str], None] | None = None):
        self._on_progress = on_progress
        self._on_done = on_done
        # 항목(영상) 1개의 후처리까지 끝났을 때 호출. 플레이리스트에서
        # 각 항목을 개별 완료 처리하기 위한 콜백 (vid, 최종 경로 전달).
        self._on_item_done = on_item_done
        # 폴백 재시도/2단계 진입 시 사용자에게 보여줄 상태 문구 콜백 (선택).
        self._on_status = on_status or (lambda _msg: None)
        # 취소와 성공 확정은 이 lock 아래 terminal state 전환 하나로 선형화한다.
        # cancel이 먼저면 수확 결과를 rollback하고, succeeded가 먼저면 이후 cancel은
        # 이미 완료된 결과를 뒤집지 않는다.
        self._terminal_lock = threading.Lock()
        self._terminal_state = "running"
        self._cancel_event = threading.Event()
        # 이번 다운로드 전용 임시 폴더 (run() 이 만들고, 성공/일반 실패 때 지운다).
        self._tmpdir: str | None = None
        self._ydl = None                # 지금 받는 yt-dlp. 손상 표시를 여기서 읽는다
        self._ffmpeg_needed = False
        # 최종 저장 확정에 실패하면 유일한 완성본이 든 작업 폴더를 보존한다.
        self._preserve_tmpdir = False
        # 저장하지 못한 완성본을 남겨 둔 폴더. 목록에 적어 두고 다시 저장할 때 쓴다.
        self.recovery_dir: str | None = None
        # 최종 저장 폴더 (후처리 훅이 임시 경로를 최종 경로로 바꿀 때 쓴다).
        self._out_dir: str | None = None
        # 후처리 훅이 보고한 실제 해상도 — 완료 UI에서 '요청 화질보다 낮게
        # 저장됐다'를 표시하는 데 쓴다 (셀렉터 폴백으로 작은 파일이 나와도
        # 조용히 넘어가지 않도록).
        self._dims_by_name: dict[str, tuple[int, int]] = {}
        self._last_dims: tuple[int, int] | None = None
        # 사용자가 고른 화질(짧은 변 px). run() 이 cfg에서 채운다.
        self._target_height: int | None = None
        self._expected_height: int | None = None
        # 플레이리스트 항목이 완료될 때마다 먼저 저장 확정한 (작업 원본 → 저장본).
        # 이렇게 하면 뒤 항목 하나가 실패해도 앞의 성공 항목이 rollback되지 않는다.
        # 같은 제목의 항목은 작업 폴더에서 같은 경로를 재사용할 수 있으므로,
        # 중복 콜백 판별용 최신 경로 맵과 실제 publish 순서 목록을 분리한다.
        self._immediate_published: dict[str, tuple[Path, Path]] = {}
        self._immediate_pairs: list[tuple[Path, Path]] = []
        self._immediate_source_stats: dict[str, tuple[int, int, int, int]] = {}
        self._unpublished: set[str] = set()      # 완성했지만 아직 저장 확정하지 못한 항목
        self._converted: dict[str, Path] = {}    # 다른 형식에서 MP4 로 바꾼 (원본 경로 → 새 파일)
        # 마지막 실패의 종류. 화면 문구로 바꾸기 전 원문에서 정한다.
        self.error_kind: str | None = None
        # MP4 호환 변환이 모두 실패해 원본 그대로 저장했는지. 완료 항목에 표시한다.
        self.compat_failed = False
        # 받은 파일이 잘렸거나 길이 정보가 깨졌는지. 원본 그대로 저장하고 알린다.
        self.damaged = False
        # FFmpeg 없이 받아 표지·제목 정보를 넣지 못했는지. 완료 항목에 표시한다.
        self.without_ffmpeg = False

    def cancel(self) -> bool:
        """성공 확정 전 취소만 terminal state에 반영한다. 이미 저장이 끝났으면 False."""
        with self._terminal_lock:
            if self._terminal_state == "succeeded":
                return False
            if self._terminal_state == "running":
                self._terminal_state = "cancelled"
                self._cancel_event.set()
            return True

    def _raise_if_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise yt_dlp.utils.DownloadCancelled()

    def _commit_success(self) -> bool:
        """cancel과 경쟁하는 단 하나의 성공 선형화 지점."""
        with self._terminal_lock:
            if self._terminal_state != "running" or self._cancel_event.is_set():
                return False
            self._terminal_state = "succeeded"
            return True

    def _progress_hook(self, d: dict) -> None:
        """yt-dlp progress hook 래퍼. 취소 요청이 있으면 DownloadCancelled 을
        던져 다운로드를 즉시 멈추고, 아니면 앱 콜백으로 위임한다."""
        if self._cancel_event.is_set():
            raise yt_dlp.utils.DownloadCancelled()
        self._on_progress(d)

    def _postprocessor_hook(self, d: dict) -> None:
        """후처리 중에도 취소 신호를 존중하고 임시 완료는 UI에 확정하지 않는다."""
        if self._cancel_event.is_set():
            raise yt_dlp.utils.DownloadCancelled()
        if d.get("status") != "finished" or self._on_item_done is None:
            return
        info = d.get("info_dict") or {}
        vid = str(info.get("id") or "")
        if vid:
            # 실제 저장 해상도를 기록한다 — 병합된 출력의 width/height라
            # 셀렉터가 낮은 포맷을 골랐을 때도 실제 결과가 드러난다.
            w, h = info.get("width"), info.get("height")
            if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
                self._last_dims = (w, h)
                fp = info.get("filepath")
                if fp:
                    self._dims_by_name[os.path.basename(fp)] = (w, h)
            # 후처리 결과의 최종 경로. 진행률 훅이 잡은 임시 조각 파일명 대신
            # 이걸 써야 '재생/폴더 열기'가 올바른 최종 파일을 가리킨다.
            self._on_item_done(vid, self._final_path(info.get("filepath")))

    def _final_path(self, filepath: str | None) -> str | None:
        """후처리 훅이 알려준 경로를 '옮겨진 뒤'의 예상 경로로 바꾼다.

        yt-dlp 는 작업 폴더 안에서만 일하므로(_base_opts 의 paths) 훅 시점의
        경로는 아직 작업 폴더를 가리킨다. 그대로 UI 에 넘기면 '재생/폴더 열기'가
        곧 사라질 파일을 가리키게 되므로 파일명만 떼어 저장 폴더에 붙인다.
        여기서 만든 건 어디까지나 예상값이고, 실제로 옮긴 뒤 _harvest() 가
        진짜 경로로 다시 알려준다(이름이 겹쳐 '(2)' 가 붙었을 수 있다)."""
        if not filepath or not self._out_dir or not self._tmpdir:
            return filepath
        try:
            if (os.path.normcase(os.path.dirname(os.path.abspath(filepath)))
                    == os.path.normcase(os.path.abspath(self._tmpdir))):
                return os.path.join(self._out_dir, os.path.basename(filepath))
        except (OSError, ValueError):
            pass
        return filepath

    @staticmethod
    def _free_path(out_dir: str, name: str) -> Path:
        """저장 폴더에서 아직 안 쓰인 이름을 고른다.

        같은 영상을 두 번 받아도 덮어쓰지 않고 '제목 (2).mp4' 로 남는다
        (브라우저 다운로드와 같은 방식)."""
        base = Path(out_dir) / name
        if not base.exists():
            return base
        stem, suffix = base.stem, base.suffix
        for n in range(2, 1000):
            cand = base.with_name(f"{stem} ({n}){suffix}")
            if not cand.exists():
                return cand
        return base.with_name(f"{stem} ({os.getpid()}){suffix}")

    def _publish_completed_file(self, src: Path, out_dir: str) -> Path:
        """완성본을 create-no-replace로 publish한다; 원본은 성공 확정까지 유지."""
        # 플레이리스트는 첫 항목이 끝난 시점에 바로 publish하므로 _harvest보다
        # 먼저 저장 폴더가 필요하다. 이미 있으면 아무 일도 하지 않는다.
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        # 같은 volume의 일반 파일 시스템에서는 hard link가 즉시·원자적이며 기존
        # 이름을 덮어쓰지 않는다. 원본은 terminal success 전까지 그대로 남는다.
        for _ in range(1000):
            self._raise_if_cancelled()
            dest = self._free_path(out_dir, src.name)
            try:
                os.link(src, dest)
                return dest
            except FileExistsError:
                continue
            except OSError:
                break

        # hard link를 지원하지 않는 volume이면 목적지 폴더의 비-media staging에
        # 복사·fsync한 뒤 원자적으로 publish한다. 최종 이름에는 partial이 없다.
        fd, stage_name = tempfile.mkstemp(
            prefix=".ssak-harvest-", suffix=".part", dir=out_dir)
        stage = Path(stage_name)
        try:
            with open(src, "rb") as source, os.fdopen(fd, "wb") as target:
                fd = -1
                while True:
                    self._raise_if_cancelled()
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            self._raise_if_cancelled()
            for _ in range(1000):
                dest = self._free_path(out_dir, src.name)
                try:
                    if os.name == "nt":
                        # Windows rename은 목적지가 있으면 실패하므로 no-replace다.
                        os.rename(stage, dest)
                    else:
                        # POSIX rename은 덮어쓰므로 hard-link create를 사용한다.
                        os.link(stage, dest)
                        stage.unlink()
                    return dest
                except FileExistsError:
                    continue
            raise OSError("저장 폴더에서 빈 파일명을 확보하지 못했습니다")
        finally:
            if fd >= 0:
                os.close(fd)
            with contextlib.suppress(OSError):
                stage.unlink()

    @staticmethod
    def _rollback_published(published: list[tuple[Path, Path]]) -> bool:
        """원본은 아직 작업 폴더에 있으므로 publish된 link/copy만 제거한다."""
        failed = False
        for _source, destination in reversed(published):
            try:
                destination.unlink(missing_ok=True)
            except OSError:
                failed = True
                log.exception("저장 확정 rollback 실패: %s", destination)
        return failed

    @staticmethod
    def _path_key(path: Path | str) -> str:
        return os.path.normcase(os.path.abspath(str(path)))

    def _playlist_item_complete(self, info: dict, cfg: DownloadConfig) -> None:
        """플레이리스트의 한 항목이 후처리까지 끝났을 때 즉시 저장한다.

        yt-dlp의 playlist 처리는 한 항목 실패가 전체 transaction을 실패로 만들기
        쉽다. 항목 단위로 먼저 publish해 두면 뒤 항목이 실패/취소돼도 이미 끝난
        파일은 남고, 마지막에는 '전체 중 n개 저장'으로 보고할 수 있다.
        """
        if not self._tmpdir:
            return
        is_playlist_item = (
            cfg.download_playlist
            or info.get("playlist_index") is not None
            or bool(info.get("playlist"))
        )
        if not is_playlist_item:
            return
        raw_path = info.get("filepath")
        if not isinstance(raw_path, str) or not raw_path:
            return
        try:
            src = Path(raw_path)
            if src.is_symlink() or src.suffix.lower() not in MEDIA_EXTENSIONS:
                return
            resolved = src.resolve(strict=True)
            if resolved.parent != Path(self._tmpdir).resolve(strict=True) or not resolved.is_file():
                return
            src = resolved
        except (OSError, ValueError):
            return
        key = self._path_key(src)
        try:
            stat_before = src.stat()
            identity = (int(stat_before.st_dev), int(stat_before.st_ino),
                        int(stat_before.st_size), int(stat_before.st_mtime_ns))
        except OSError:
            return
        if self._immediate_source_stats.get(key) == identity:
            return

        # MP4 호환 변환은 항목이 끝날 때 바로 적용한다. 이미 변환된 파일은
        # 스트림 검사에서 건너뛰므로 플레이리스트에서도 항목당 한 번만 실제 변환된다.
        self._unpublished.add(key)
        self._drop_failed_items()
        self._finish_files(cfg)
        if key in self._converted:               # WebM 등을 MP4 로 바꿔 이름이 달라졌다
            src = self._converted.pop(key)
            key = self._path_key(src)
        with self._harvest_lock:
            self._raise_if_cancelled()
            dest = self._publish_completed_file(src, cfg.out_dir)
            # 같은 제목의 다음 항목은 앞 항목을 지운 뒤 같은 작업 경로를 다시
            # 쓸 수 있다. 경로만으로 중복을 판단하면 두 번째 파일을 잃으므로
            # 변환 후 파일 identity까지 함께 본다.
            stat_after = src.stat()
            identity = (int(stat_after.st_dev), int(stat_after.st_ino),
                        int(stat_after.st_size), int(stat_after.st_mtime_ns))
            pair = (src, dest)
            self._immediate_published[key] = pair
            self._immediate_source_stats[key] = identity
            self._immediate_pairs.append(pair)
            self._unpublished.discard(key)
        # publish된 hard link/copy는 저장 폴더에 남긴 채 작업 원본만 제거한다.
        # 제거가 실패해도 _harvest는 immediate set에 있는 원본을 다시 옮기지 않는다.
        try:
            src.unlink()
        except OSError:
            pass
        else:
            # 경로가 비었으므로 같은 이름의 다음 재생목록 항목은 새 파일이다.
            # 파일시스템 inode 재사용에도 두 번째 항목을 중복으로 오인하지 않게 한다.
            self._immediate_source_stats.pop(key, None)
        if self._on_item_done is not None:
            try:
                w, h = info.get("width"), info.get("height")
                dims = ((w, h) if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0
                        else (self._dims_by_name.get(src.name) or self._last_dims))
                self._on_item_done("", str(dest), dims)
            except Exception:
                log.exception("playlist item completion callback failed: %s", dest)

    def _note_recovery(self, produced: list[Path]) -> None:
        """저장하지 못한 완성본의 이름과, 다시 저장할 때 쓸 정보를 작업 폴더에 적는다.

        이름만으로는 합치기 전의 조각과 'clip.final.mp4' 같은 완성본을 가를 수 없다."""
        if not produced or not self._tmpdir:
            return
        self.recovery_dir = self._tmpdir
        notes = {"files": {p.name: self._dims_by_name.get(p.name) or self._last_dims
                           for p in produced},
                 "expected_height": self._expected_height,
                 **{key: getattr(self, key) is True for key in HISTORY_FLAGS}}
        try:
            (Path(self._tmpdir) / RECOVERY_LIST).write_text(
                json.dumps(notes, ensure_ascii=True), encoding="utf-8")
        except OSError:                          # 디스크가 가득 찬 경우. 이름으로 가려낸다
            log.warning("recovery list could not be written", exc_info=True)

    def _save_recovered(self, cfg: DownloadConfig) -> None:
        """지난번에 저장하지 못한 완성본을 다시 받지 않고 저장 폴더로 옮긴다. 실패하면 그대로 남는다."""
        self._preserve_tmpdir = True
        folder = Path(cfg.recovery_dir)
        notes = read_recovery_list(folder)
        for key in HISTORY_FLAGS:
            setattr(self, key, notes.get(key) is True)
        self._expected_height = _history_int(notes.get("expected_height"), 20000) or None
        files = notes.get("files")
        for name, dims in files.items() if isinstance(files, dict) else ():
            size = [_history_int(n, 20000) for n in dims] if isinstance(dims, list) else []
            if len(size) == 2 and all(size):
                self._dims_by_name[name] = (size[0], size[1])
        try:
            self._harvest(cfg.out_dir, finished_media(folder))
            self._preserve_tmpdir = False
            self._on_done(True, None)
        except yt_dlp.utils.DownloadCancelled:
            self._on_done(False, DOWNLOAD_CANCELLED)
        except (HarvestError, OSError) as e:
            self.error_kind = "output"
            self._on_done(False, str(e))

    def _harvest(self, out_dir: str, only: list[Path] | None = None) -> list[str]:
        """완성 파일 전체를 취소와 선형화된 하나의 transaction으로 확정한다."""
        if not self._tmpdir:
            raise HarvestError("안전한 작업 폴더가 없어 결과를 확정할 수 없습니다", "")

        recovery_dir = self._tmpdir
        produced: list[Path] = []
        try:
            work_root = Path(recovery_dir).resolve(strict=True)
            produced = sorted(
                p for p in Path(recovery_dir).iterdir()
                if p.is_file()
                and not p.is_symlink()
                and p.resolve(strict=True).parent == work_root
                and p.suffix.lower() in MEDIA_EXTENSIONS
                and not p.name.lower().endswith((".part", ".ytdl"))
                and not p.stem.lower().endswith(".temp")
                and ".part-" not in p.name.lower()
                and self._path_key(p) not in self._immediate_published
                and (only is None or p in only)
            )
            Path(out_dir).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._preserve_tmpdir = True
            self._note_recovery(produced)
            log.exception("작업 폴더를 읽거나 저장 폴더를 준비하지 못했습니다")
            raise HarvestError(
                f"완성 파일을 저장하지 못했습니다. 복구 폴더: {recovery_dir}",
                recovery_dir,
            ) from exc

        immediate_pairs = list(self._immediate_pairs)
        if not produced:
            if immediate_pairs:
                if not self._commit_success():
                    raise yt_dlp.utils.DownloadCancelled()
                committed = [str(dest) for _src, dest in immediate_pairs]
                for path in committed:
                    log.info("saved: %s", Path(path).name)
                return committed
            self._preserve_tmpdir = True
            raise HarvestError(
                f"다운로드 결과 파일을 확인하지 못했습니다. 복구 폴더: {recovery_dir}",
                recovery_dir,
            )

        published: list[tuple[Path, Path]] = []
        # 이름 선택, publish, cancel/success 선형화를 한 구간으로 묶는다.
        with self._harvest_lock:
            try:
                for src in produced:
                    self._raise_if_cancelled()
                    dest = self._publish_completed_file(src, out_dir)
                    published.append((src, dest))
                    self._raise_if_cancelled()
                if not self._commit_success():
                    raise yt_dlp.utils.DownloadCancelled()
            except yt_dlp.utils.DownloadCancelled:
                rollback_failed = self._rollback_published(published)
                if rollback_failed:
                    self._preserve_tmpdir = True
                    raise HarvestError(
                        "취소했지만 일부 파일을 저장 폴더에서 회수하지 못했습니다. "
                        f"복구 폴더: {recovery_dir}", recovery_dir)
                raise
            except Exception as exc:
                rollback_failed = self._rollback_published(published)
                self._preserve_tmpdir = True
                self._note_recovery(produced)
                extra = (" 일부 파일은 저장 폴더에도 남아 있을 수 있습니다."
                         if rollback_failed else "")
                log.exception("완성 파일 저장 transaction이 실패했습니다")
                raise HarvestError(
                    "완성 파일을 저장 폴더로 옮기지 못했습니다. "
                    f"복구 폴더: {recovery_dir}.{extra}", recovery_dir) from exc

        # succeeded가 cancel보다 먼저 확정된 뒤에만 작업 원본을 제거하고 publish한다.
        committed_paths = ([str(dest) for _src, dest in immediate_pairs]
                           + [str(dest) for _, dest in published])
        for src, _dest in published:
            with contextlib.suppress(OSError):
                src.unlink()
        if self._on_item_done is not None:
            for src, dest in published:
                try:
                    dims = (self._dims_by_name.get(src.name)
                            or self._last_dims)
                    self._on_item_done("", str(dest), dims)
                except Exception:
                    log.exception("완료 콜백 처리 실패: %s", dest)
        for path in committed_paths:
            log.info("saved: %s", Path(path).name)
        return committed_paths

    def run(self, cfg: DownloadConfig) -> None:
        """단계적 폴백으로 다운로드 성공률을 높인다.

        1단계(yt-dlp): 기본 → 브라우저 쿠키 → 브라우저 헤더 → 포맷 낮춤 순으로
                       하나라도 성공할 때까지 재시도.
        2단계(yt-dlp 미지원): 페이지 HTML 에서 HLS/DASH 매니페스트를 직접 찾아
                       yt-dlp 에 재투입. (옵트인 시) Playwright 로 네트워크 가로채기.
        DRM 감지 시: 우회하지 않고 즉시 안내 후 중단."""
        self._preserve_tmpdir = False
        self._out_dir = cfg.out_dir
        self._target_height = cfg.target_height
        self._expected_height = (
            cfg.expected_height if cfg.expected_height is not None else cfg.target_height
        )
        if self._cancel_event.is_set():
            # start_download() 직후 worker가 돌기 전에 취소된 경우도 존중한다.
            self._on_done(False, DOWNLOAD_CANCELLED)
            return
        self._tmpdir = cfg.recovery_dir or self._make_workdir(cfg.out_dir)
        if not self._tmpdir:
            self._on_done(
                False,
                "안전한 다운로드 작업 폴더를 만들지 못했습니다. "
                "저장 폴더 권한과 디스크 공간을 확인해 주세요.",
            )
            return
        try:
            if cfg.recovery_dir:
                self._save_recovered(cfg)
            else:
                self._run_inner(cfg)
        finally:
            if self._tmpdir:
                tmpdir = self._tmpdir
                parent = Path(tmpdir).parent
                if self._preserve_tmpdir:
                    log.error("복구를 위해 작업 폴더를 보존합니다: %s", tmpdir)
                else:
                    shutil.rmtree(tmpdir, ignore_errors=True)
                    # 저장 폴더 안에 만든 작업 폴더라면 껍데기도 치운다. rmdir 은
                    # 비었을 때만 지우므로, 동시에 받는 다른 다운로드는 안 건드린다.
                    if parent.name == WORKDIR_NAME:
                        with contextlib.suppress(OSError):
                            parent.rmdir()
                self._tmpdir = None

    @staticmethod
    def _same_volume(a: str, b: str) -> bool:
        """두 경로가 같은 드라이브에 있는지. 판단이 안 되면 False(=보수적)."""
        try:
            da = os.path.splitdrive(os.path.abspath(a))[0]
            db = os.path.splitdrive(os.path.abspath(b))[0]
        except (OSError, ValueError):
            return False
        return bool(da) and da.lower() == db.lower()

    def _make_workdir(self, out_dir: str) -> str | None:
        """이번 다운로드 전용 작업 폴더를 만든다 (동시 다운로드끼리 격리).

        저장 폴더와 같은 드라이브에 두어야 마지막에 옮기는 게 즉시 끝나는
        '이름 바꾸기'가 된다. 다른 드라이브면 통째로 복사라서 4K·8K 영상에선
        눈에 띄게 느려진다. 그래서 기본은 앱 폴더(%LOCALAPPDATA%)를 쓰되,
        저장 폴더가 다른 드라이브일 때만 저장 폴더 안에 만든다.
        어느 쪽이든 끝나면 run() 이 통째로 지운다.
        만들지 못하면 안전한 publish/rollback을 보장할 수 없으므로 실패한다."""
        app_root = download_temp_root()
        roots = [app_root]
        if not self._same_volume(str(app_root), out_dir):
            # 저장 폴더가 다른 드라이브 → 복사를 피하려고 그 안에 만든다.
            # 다 받고 나면 run() 이 이 껍데기까지 지운다.
            roots.insert(0, Path(out_dir) / WORKDIR_NAME)
        for root in roots:
            try:
                root.mkdir(parents=True, exist_ok=True)
                return tempfile.mkdtemp(prefix="dl-", dir=str(root))
            except OSError:
                log.warning("작업 폴더 생성 실패: %s", root, exc_info=True)
        log.error("안전한 다운로드 작업 폴더를 만들지 못했습니다")
        return None

    @staticmethod
    def _inspect_mp4_streams(ffmpeg_exe: Path,
                             media: Path) -> tuple[str, str, str, bool]:
        """주 비디오·오디오 코덱과, 주 트랙의 시간 단위가 깨졌는지를 읽는다."""
        try:
            res = subprocess.run(
                [str(ffmpeg_exe), "-hide_banner", "-i", str(media)],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=20, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            stderr = res.stderr or ""
        except (OSError, subprocess.SubprocessError):
            return "", "", "", False

        vcodec = ""
        acodec = ""
        audio_line = ""
        for line in stderr.splitlines():
            if "Stream #" not in line:
                continue
            if ": Video:" in line and "(attached pic)" not in line and not vcodec:
                m = re.search(r":\s*Video:\s*([A-Za-z0-9_]+)", line)
                if m:
                    vcodec = m.group(1).lower()
            elif ": Audio:" in line and not acodec:
                m = re.search(r":\s*Audio:\s*([A-Za-z0-9_]+)", line)
                if m:
                    acodec = m.group(1).lower()
                    audio_line = line
        tracks = read_mp4_tracks(media)
        return vcodec, acodec, audio_line, bool(tracks and tracks.bad_timescale)

    @staticmethod
    def _media_seconds(ffmpeg_exe: Path, media: Path) -> float:
        """MP4 가 아닌 파일의 길이(초). 모르면 0."""
        try:
            res = subprocess.run(
                [str(ffmpeg_exe), "-hide_banner", "-i", str(media)],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=20, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            return 0.0
        m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", res.stderr or "")
        return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0

    def _replace_with_mp4(self, media: Path, converted: Path) -> None:
        """다른 형식의 원본을 변환한 MP4 로 바꾼다. 원본은 새 파일이 자리 잡은 뒤에 지운다."""
        target = self._free_path(str(media.parent), media.stem + ".mp4")
        FfmpegInstaller._replace_with_retry(converted, target)
        try:
            media.unlink()
        except OSError:                          # 둘 다 남으면 같은 영상이 두 개 저장된다
            target.unlink()
            raise
        self._converted[self._path_key(media)] = target
        if self._path_key(media) in self._unpublished:
            self._unpublished.discard(self._path_key(media))
            self._unpublished.add(self._path_key(target))
        if media.name in self._dims_by_name:
            self._dims_by_name[target.name] = self._dims_by_name[media.name]

    def _ensure_mp4_compatible(self, cfg: DownloadConfig) -> None:
        """MP4(호환성 우선)에서 비-H.264(VP9/AV1/HEVC)나 깨진 트랙을 표준 H.264+AAC로 맞춘다.
        합칠 것이 없는 WebM·MKV 등 파일 하나짜리 영상도 MP4 로 바꾼다.

        인코더를 순서대로 시도하고, 모두 실패하면 원본을 남기고 compat_failed 로 알린다.
        원본이 손상됐거나 결과의 길이·트랙이 원본과 다를 때도 원본을 남기고 damaged 로 알린다."""
        self.compat_failed = self.damaged = False
        if cfg.is_audio_only or cfg.container != "mp4" or not self._tmpdir:
            return
        work_root = Path(self._tmpdir).resolve(strict=True)
        candidates = sorted(
            p for p in Path(self._tmpdir).iterdir()
            if p.is_file()
            and not p.is_symlink()
            and p.resolve(strict=True).parent == work_root
            and p.suffix.lower() in VIDEO_EXTENSIONS
            and self._path_key(p) not in self._immediate_published
            and not p.name.lower().endswith((".part", ".ytdl"))
            and not p.stem.lower().endswith(".temp")
            and ".part-" not in p.name.lower()
        )
        ffmpeg_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
        ffmpeg_exe = Path(cfg.ffmpeg_dir or "") / ffmpeg_name
        if not cfg.ffmpeg_dir or not ffmpeg_exe.is_file():
            self.compat_failed = any(p.suffix.lower() != ".mp4" for p in candidates)
            return
        damaged: set[Path] = set()
        attempts = [(media, 0) for media in candidates]
        for media, encoder in attempts:     # 실패한 파일은 다음 인코더로 목록 끝에 다시 넣는다
            self._raise_if_cancelled()
            is_mp4 = media.suffix.lower() == ".mp4"
            source = read_mp4_tracks(media)
            if (source is not None and source.truncated
                    or not is_mp4 and broken_download(media) == "truncated"):
                log.warning("downloaded file is truncated; kept as is")
                damaged.add(media)
                self.compat_failed = self.damaged = True
                continue
            vcodec, acodec, audio_line, has_ts_warn = self._inspect_mp4_streams(
                ffmpeg_exe, media)
            if not vcodec:
                if not acodec and source is None:       # 영상도 소리도 읽히지 않는 파일
                    log.warning("downloaded file is unreadable; kept as is")
                    damaged.add(media)
                    self.compat_failed = self.damaged = True
                continue
            need_video = vcodec != "h264"
            need_audio = bool(acodec and (acodec != "aac" or "he-aac" in audio_line.lower()))
            if is_mp4 and not need_video and not need_audio and not has_ts_warn:
                continue
            if need_video or need_audio or not is_mp4:
                self._on_status("호환 MP4(H.264) 변환 중…")
            tmp_conv = media.with_name(f"{media.stem}.h264conv.temp.mp4")
            cmd = [
                str(ffmpeg_exe), "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(media),
                # 본 영상 · 표지(있으면) · 소리. 표지는 다시 인코딩하지 않고 그대로 옮긴다.
                "-map", "0:V:0", "-map", "0:disp:attached_pic?", "-map", "0:a:0?",
                "-map_metadata", "0", "-c:v", "copy",
            ]
            if need_video:
                cmd += [
                    *MP4_H264_ENCODERS[encoder],
                    "-pix_fmt:v:0", "yuv420p",
                    "-filter:v:0", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                ]
            if acodec:
                if need_audio or need_video:
                    cmd += ["-c:a", "aac", "-b:a", "192k"]
                else:
                    cmd += ["-c:a", "copy"]
            cmd += ["-movflags", "+faststart", str(tmp_conv)]
            proc: subprocess.Popen | None = None
            reader: threading.Thread | None = None
            errors: deque[bytes] = deque(maxlen=4)
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if proc.stderr is not None:     # 읽지 않으면 파이프가 차서 ffmpeg 가 멈춘다
                    reader = threading.Thread(
                        target=lambda out, keep: keep.extend(iter(lambda: out.read(4096), b"")),
                        args=(proc.stderr, errors), daemon=True)
                    reader.start()
                while proc.poll() is None:
                    if self._cancel_event.is_set():
                        with contextlib.suppress(Exception):
                            proc.terminate()
                            proc.wait(timeout=2)
                        with contextlib.suppress(Exception):
                            proc.kill()
                        raise yt_dlp.utils.DownloadCancelled()
                    time.sleep(0.2)
                if reader is not None:
                    reader.join(timeout=5)
                written = (proc.returncode == 0 and tmp_conv.is_file()
                           and tmp_conv.stat().st_size > 0)
                result = read_mp4_tracks(tmp_conv) if written else None
                problem = ("" if not written
                           else mp4_conversion_problem(source, result) if is_mp4 or source
                           else container_conversion_problem(
                               self._media_seconds(ffmpeg_exe, media), bool(acodec), result))
                if written and not problem:
                    if is_mp4:
                        FfmpegInstaller._replace_with_retry(tmp_conv, media)
                    else:
                        self._replace_with_mp4(media, tmp_conv)
                # 앞 인코더만 잘못 만들었을 수 있어 파일마다 마지막 시도로 판단한다.
                (damaged.add if problem else damaged.discard)(media)
                self.damaged = bool(damaged)
                if not written or problem:
                    log.warning("mp4 compatibility conversion failed (encoder=%s, code=%s): %s",
                                encoder, proc.returncode,
                                problem or b"".join(errors).decode("utf-8", "replace")[-400:])
                    if need_video and encoder + 1 < len(MP4_H264_ENCODERS):
                        attempts.append((media, encoder + 1))
                    else:
                        self.compat_failed = True
            except OSError:                 # 실행·교체 실패. 원본은 작업 폴더에 그대로 있다
                log.warning("mp4 compatibility conversion failed", exc_info=True)
                self.compat_failed = True
            finally:
                if reader is not None:
                    reader.join(timeout=5)
                if proc is not None and proc.stderr is not None:
                    with contextlib.suppress(Exception):
                        proc.stderr.close()
                with contextlib.suppress(OSError):
                    tmp_conv.unlink(missing_ok=True)

    def _drop_failed_items(self) -> None:
        """재생목록에서 받기만 하고 후처리에 실패한 항목의 원본을 지운다. 끝난 항목은 이미 저장했다."""
        for path in Path(self._tmpdir).iterdir():
            if (path.is_file() and path.suffix.lower() in MEDIA_EXTENSIONS
                    and self._path_key(path) not in self._unpublished
                    and self._path_key(path) not in self._immediate_published):
                with contextlib.suppress(OSError):
                    path.unlink()

    def _finish_files(self, cfg: DownloadConfig) -> None:
        """저장 직전의 호환 변환과 손상 확인. 재생목록은 항목마다 불리므로 앞 항목의 표시를 지우지 않는다."""
        if self._immediate_pairs:
            self._drop_failed_items()
        before = self.compat_failed, self.damaged
        self._ensure_mp4_compatible(cfg)
        self._note_damage(cfg, self._ydl)
        self.compat_failed |= before[0]
        self.damaged |= before[1]

    def _note_damage(self, cfg: DownloadConfig, ydl) -> None:
        """받은 직후에 본 손상과, 고쳐지지 않고 남은 시간 단위 0 을 damaged 로 알린다."""
        repairs = cfg.ffmpeg_dir and cfg.container == "mp4" and not cfg.is_audio_only
        self.damaged |= bool(
            getattr(ydl, "_ssak_damaged", False)
            or getattr(ydl, "_ssak_bad_timescale", False) and (not repairs or any(
                broken_download(p) == "timescale" for p in Path(self._tmpdir).iterdir())))

    def _direct_format(self, cfg: DownloadConfig, ctx: dict):
        """yt-dlp 포맷 선택 함수: 합치기·변환 없이 그대로 저장할 수 있는 파일 하나만 고른다.

        고른 화질로 받을 수 있는데 낮은 화질만 바로 받아지는 경우는 조용히 낮추지 않고
        FFmpeg 가 필요하다고 알린다."""
        def side(f: dict) -> int:
            return min(f.get("width") or f.get("height") or 0, f.get("height") or 0)

        def direct(f: dict) -> bool:
            if (f.get("protocol") not in ("http", "https") or f.get("fragments")
                    or "none" in (f.get("vcodec"), f.get("acodec"))):
                return False
            vcodec = str(f.get("vcodec") or "h264").lower()      # 모르면 받아 본다
            return f.get("ext") == cfg.container and (       # 고른 형식으로 바꾸려면 FFmpeg 가 필요하다
                cfg.container != "mp4" or vcodec.startswith(("avc", "h264")))

        formats = list(ctx["formats"])                           # 좋은 것이 뒤에 온다
        best = max((side(f) for f in formats if f.get("vcodec") != "none"), default=0)
        wanted = min(cfg.expected_height or best, best)
        picks = [f for f in formats if direct(f) and side(f) >= wanted]
        if cfg.is_audio_only or not picks:
            self._ffmpeg_needed = True          # ignoreerrors 는 예외의 종류를 지운다
            raise FfmpegNeededError
        yield picks[-1]

    def _without_ffmpeg(self, cfg: DownloadConfig, base: dict,
                        plan: list[tuple[str, dict]]) -> tuple[dict, list[tuple[str, dict]]]:
        """FFmpeg 가 없을 때의 옵션: 바로 받을 수 있는 파일만, 후처리 없이."""
        base = {**base, "postprocessors": [], "writethumbnail": False}
        pick = functools.partial(self._direct_format, cfg)
        return base, [(label, {**extra, "format": pick}) for label, extra in plan
                      if extra["format"] == cfg.format_str]      # 화질을 낮추는 시도는 뺀다

    def _playlist_counts(self, result: object) -> tuple[int, int, int]:
        """yt-dlp 결과에서 (전체, 성공, 실패) 항목 수를 추정한다."""
        if not isinstance(result, dict):
            return 1, 0, 1
        if result.get("_type") not in ("playlist", "multi_video"):
            parts = result.get("requested_downloads")
            if parts:       # 받기만 하고 후처리(MP3·MKV 변환 등)에 실패했으면 성공이 아니다
                success = all(part.get("__write_download_archive") for part in parts)
                return 1, int(success), int(not success)
            success = bool(result.get("filepath") or result.get("__write_download_archive"))
            if not success and self._tmpdir:
                with contextlib.suppress(OSError):
                    success = any(
                        p.is_file() and p.suffix.lower() in MEDIA_EXTENSIONS
                        for p in Path(self._tmpdir).iterdir()
                    )
            return 1, int(success), int(not success)
        entries = result.get("entries")
        entries = list(entries) if isinstance(entries, (list, tuple)) else []
        completed = sum(
            1 for entry in entries
            if isinstance(entry, dict)
            and (entry.get("filepath") or entry.get("__write_download_archive"))
        )
        immediate = len(self._immediate_pairs)
        success = max(completed, immediate)
        try:
            declared = int(result.get("playlist_count") or 0)
        except (TypeError, ValueError):
            declared = 0
        total = max(declared, len(entries), success, 1)
        failed = max(0, total - success)
        return total, success, failed

    def _extract_with_item_errors(self, ydl, cfg: DownloadConfig,
                                  log_capture: _YtdlpLogCapture) -> tuple[int, int, int]:
        """한 번의 yt-dlp 실행. 항목 실패를 삼켜도 개수와 첫 오류를 복원한다."""
        self._ydl = ydl
        self._ffmpeg_needed = False
        ydl._ssak_item_complete = lambda info: self._playlist_item_complete(info, cfg)
        download_impl = getattr(type(ydl), "download", None)
        use_legacy_download = (
            not hasattr(ydl, "extract_info")
            or (download_impl is not None
                and _YTDLP_STOCK_DOWNLOAD is not None
                and download_impl is not _YTDLP_STOCK_DOWNLOAD)
        )
        if use_legacy_download:
            # 최소 테스트 double은 download()만 구현한다. 결과 infodict는 없지만
            # 작업 폴더의 media 파일로 성공 여부를 판정할 수 있다.
            ydl.download([cfg.url])
            result = {"_type": "video"}
        else:
            result = ydl.extract_info(cfg.url, download=True)
        total, success, failed = self._playlist_counts(result)
        if success == 0 and self._ffmpeg_needed:
            raise FfmpegNeededError
        if success == 0:
            first_error = log_capture.errors[0] if log_capture.errors else ""
            if not first_error:
                first_error = "다운로드할 수 있는 항목을 찾지 못했습니다"
            raise yt_dlp.utils.DownloadError(first_error)
        return total, success, failed

    def _run_inner(self, cfg: DownloadConfig) -> None:
        """run() 본체. 임시 폴더 정리는 run() 이 책임진다."""
        base = self._base_opts(cfg)
        plan = self._attempt_plan(cfg)
        self.without_ffmpeg = not cfg.ffmpeg_dir
        if self.without_ffmpeg:
            base, plan = self._without_ffmpeg(cfg, base, plan)
        # 첫 시도의 오류를 따로 붙든다. 마지막 시도는 'best/worst 로 낮춰보기'
        # 같은 최후수단이라, 유튜브에선 늘 '이 화질은 못 받는다'로 끝난다.
        # 그 메시지를 그대로 띄우면 진짜 원인(예: 저장 실패)이 가려진다.
        first_err: str | None = None
        last_err: str | None = None

        # ── 1단계: 옵션을 바꿔가며 재시도 ──────────────────────
        for i, (label, extra) in enumerate(plan):
            if self._cancel_event.is_set():
                self._on_done(False, DOWNLOAD_CANCELLED)
                return
            if i > 0:                       # 첫 시도는 조용히, 재시도부터 안내
                self._on_status(f"{label}…")
            try:
                log.info("download attempt %d: %s", i + 1, label)
                log_capture = _YtdlpLogCapture()
                # 재생목록에서는 한 항목의 로그인/삭제/네트워크 실패가 전체를
                # 죽이지 않도록 항목 오류를 계속 진행한다. 성공 0개면 수집한 첫
                # 오류를 다시 던져 기존 재시도·오류 분류 경로를 그대로 사용한다.
                attempt_opts = {
                    **base, **extra,
                    "ignoreerrors": "only_download",      # True 면 변환 실패까지 삼켜 완료로 본다
                    "logger": log_capture,
                }
                with _guarded_youtube_dl(attempt_opts) as ydl:
                    total, success, failed = self._extract_with_item_errors(
                        ydl, cfg, log_capture)
                self._finish_files(cfg)
                self._harvest(cfg.out_dir)
                summary = None
                if failed:
                    summary = f"{total}개 중 {success}개 저장, {failed}개 실패"
                elif total > 1:
                    summary = f"{success}개 파일 저장"
                self._on_done(True, summary)
                return
            except HarvestError as e:
                # 네트워크 문제가 아니라 최종 저장 확정 실패다. 재시도하면 대용량
                # 영상을 다시 받을 뿐이며 보존된 완성본까지 위험해질 수 있다.
                self.error_kind = "output"
                self._on_done(False, str(e))
                return
            except yt_dlp.utils.DownloadCancelled:
                log.info("download cancelled by user")
                self._on_done(False, DOWNLOAD_CANCELLED)
                return
            except FfmpegNeededError as e:
                self.error_kind = "ffmpeg"
                self._on_done(False, str(e))
                return
            except Exception as e:
                msg = str(e)
                # 플레이리스트 일부가 이미 항목 단위로 저장됐다면 같은 목록을 다시
                # 받아 '(2)' 사본을 만들지 않는다. 남은 실패 원인은 보고하고 성공분은 지킨다.
                if self._immediate_pairs and not self._cancel_event.is_set():
                    try:
                        self._finish_files(cfg)
                        self._harvest(cfg.out_dir)
                        saved_count = len(self._immediate_pairs)
                        self._on_done(True, f"{saved_count}개 저장, 일부 항목 실패")
                    except HarvestError as harvest_error:
                        self.error_kind = "output"
                        self._on_done(False, str(harvest_error))
                    except yt_dlp.utils.DownloadCancelled:
                        self._on_done(False, DOWNLOAD_CANCELLED)
                    return
                self.error_kind = classify_error(first_err if first_err is not None else msg)
                if looks_like_drm(msg):
                    log.info("DRM content detected; bypass not attempted")
                    self.error_kind = "drm"
                    self._on_done(False, "DRM 보호 콘텐츠는 지원하지 않습니다.")
                    return
                if first_err is None:
                    first_err = msg
                last_err = msg
                safe_msg = redact_urls_in_text(msg)
                log.info("attempt failed (%s): %s", label,
                         (safe_msg.splitlines()[-1] if safe_msg else "")[:160])
                # 디스크에 못 쓴 거라면 방식을 바꿔 받아봐야 똑같이 실패한다.
                if looks_like_output_error(msg):
                    log.error("output write failed; stopping retries")
                    self.error_kind = "output"
                    self._on_done(False, friendly_error(msg))
                    return

        # ── 2단계: yt-dlp 가 전부 실패 → 직접 스트림 탐색 ──────
        if not self._cancel_event.is_set():
            try:
                if self._try_stage2(cfg, base):
                    self._finish_files(cfg)
                    self._harvest(cfg.out_dir)
                    self._on_done(True, None)
                    return
            except HarvestError as e:
                self.error_kind = "output"
                self._on_done(False, str(e))
                return
            except yt_dlp.utils.DownloadCancelled:
                self._on_done(False, DOWNLOAD_CANCELLED)
                return
            except FfmpegNeededError as e:
                self.error_kind = "ffmpeg"
                self._on_done(False, str(e))
                return
            except Exception:
                log.exception("stage2 fallback error")

        if self._cancel_event.is_set():
            self._on_done(False, DOWNLOAD_CANCELLED)
        else:
            log.error("all download attempts failed")
            self._on_done(False, friendly_error(first_err or last_err or ""))

    def _base_opts(self, cfg: DownloadConfig) -> dict:
        """모든 시도가 공유하는 기본 yt-dlp 옵션 (포맷/쿠키/헤더는 시도별로 덮음)."""
        if not self._tmpdir:
            raise RuntimeError("안전한 다운로드 작업 폴더가 준비되지 않았습니다")
        opts: dict = {
            "outtmpl": "%(title)s.%(ext)s",
            # 받기·합치기·후처리를 전부 이번 실행 전용 작업 폴더 안에서 끝낸다.
            # 저장 폴더에는 완성된 파일만 _harvest()가 transaction으로 publish한다.
            "paths": {"home": self._tmpdir, "temp": self._tmpdir},
            # v+list 혼합 주소는 기본적으로 그 영상만 받는다. 목록 전체 받기는
            # 확인 팝업에서 명시적으로 고른 경우에만 False가 된다.
            "noplaylist": (is_mixed_video_playlist_url(cfg.url)
                           and not cfg.download_playlist),
            "progress_hooks": [self._progress_hook],
            "postprocessor_hooks": [self._postprocessor_hook],
            "quiet": True,
            "no_warnings": True,
            "concurrent_fragment_downloads": 4,
            "retries": 10,
            "fragment_retries": 10,
            "socket_timeout": SOCKET_TIMEOUT,
            "cachedir": ytdlp_cache_dir(),
        }
        if cfg.ffmpeg_dir:
            opts["ffmpeg_location"] = cfg.ffmpeg_dir
        if not cfg.is_audio_only:
            # res=min(width,height): 짧은 변 기준으로 화질을 최우선 랭킹하고,
            # MP4에서는 동일 해상도 내 H.264+AAC를 선호해 4K·쇼츠 저화질 폴백을 막는다.
            sort_rules = build_format_sort(cfg.target_height, cfg.container)
            if sort_rules:
                opts["format_sort"] = sort_rules
        # 유튜브는 PO Token 이 없으면 스트림 자체를 안 준다 → 서버 지연 기동.
        if is_youtube(cfg.url):
            if not POT.ensure_running():
                log.warning("POT server unavailable — 유튜브 다운로드가 실패할 수 있음")
            opts["extractor_args"] = youtube_extractor_args()
        elif is_tiktok(cfg.url):
            opts["http_headers"] = tiktok_browser_headers()
        self._configure_output(cfg, opts)
        return opts

    @staticmethod
    def _headers_for(url: str) -> dict:
        """사이트가 직링크 접근을 막을 때 쓰는 브라우저 위장 헤더."""
        try:
            p = urllib.parse.urlparse(url)
            origin = f"{p.scheme}://{p.netloc}" if p.scheme and p.netloc else ""
        except ValueError:
            origin = ""
        h = {
            "User-Agent": BROWSER_UA,
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        }
        if origin:
            h["Referer"] = origin + "/"
            h["Origin"] = origin
        return h

    def _attempt_plan(self, cfg: DownloadConfig) -> list[tuple[str, dict]]:
        """시도 순서(라벨, 덮어쓸 옵션)를 만든다. 쉬운 것부터 점점 강하게."""
        fmt = cfg.format_str
        headers = self._headers_for(cfg.url)
        # 쿠키는 분석 중 로그인 필요가 확인되고 사용자가 명시적으로 허용했을
        # 때 전달된 브라우저만 쓴다. 다운로드 단계에서 임의로 쿠키 DB를 탐색하지 않는다.
        cookie = cfg.cookies_browser if cfg.cookies_browser in COOKIE_BROWSERS else None
        cookie_opt = (
            {"cookiesfrombrowser": (cookie, None, None, None)} if cookie else {}
        )

        plan: list[tuple[str, dict]] = []
        # 1) 기본 (분석 때 쿠키가 필요했던 경우엔 그 쿠키 포함)
        first: dict = {"format": fmt}
        if cfg.cookies_browser:
            first["cookiesfrombrowser"] = (cfg.cookies_browser, None, None, None)

        if is_youtube(cfg.url):
            # 유튜브는 '어떤 재생 클라이언트로 물어보느냐'가 성패를 가른다.
            # 기본 선택은 화질 목록이 가장 풍부하지만 스트림이 403 으로 끊기는
            # 경우가 잦고, tv_simply 등은 끝까지 받아지는 대신 화질이 적게
            # 잡힐 때가 있다. 그래서 화질 좋은 쪽부터 순서대로 내려간다.
            for client in YOUTUBE_CLIENT_LADDER:
                extra = {**first, "extractor_args": youtube_extractor_args(client)}
                label = ("기본 다운로드" if client is None
                         else f"다른 방식으로 재시도 ({client})")
                plan.append((label, extra))
        else:
            plan.append(("기본 다운로드", first))
        # 2) 브라우저 헤더 (쿠키 없이!) — 쿠키 DB 가 잠겨도(브라우저 실행 중) 영향 없음.
        #    쿠키 시도가 실패해도 비-쿠키 시도들은 항상 살아 있도록 분리한다.
        plan.append(("브라우저 헤더로 재시도", {"format": fmt, "http_headers": headers}))
        # 3) 브라우저 쿠키 (쓸 쿠키가 있고 1단계에서 안 썼을 때만)
        if cookie_opt and not cfg.cookies_browser:
            plan.append(("브라우저 쿠키로 재시도", {"format": fmt, **cookie_opt}))
            plan.append(("쿠키+헤더로 재시도",
                         {"format": fmt, "http_headers": headers, **cookie_opt}))
        # 4) 포맷 낮춰 재시도 (쿠키 없이; 영상만 — 음성은 의미 없음)
        if not cfg.is_audio_only:
            plan.append(("호환 포맷으로 재시도", {"format": "best", "http_headers": headers}))
            # res:N 정렬이 남아 있으면 worst가 '기준 화질에서 가장 먼' 포맷
            # (오히려 4K)을 고를 수 있어 기본 정렬로 되돌려 진짜 최소를 받는다.
            plan.append(("최저 화질로 재시도", {
                "format": "worst", "format_sort": [], "http_headers": headers}))
        return plan

    def _try_stage2(self, cfg: DownloadConfig, base: dict) -> bool:
        """yt-dlp 가 사이트를 인식 못 했을 때의 폴백.

        (a) 페이지 HTML 에서 .m3u8/.mpd 를 직접 찾아 그 매니페스트를 yt-dlp 에
            재투입한다 (HLS 세그먼트 다운로드와 ffmpeg 병합은 yt-dlp 가 처리).
        (b) (소스·개인 실행 시에만) Playwright 로 실제 페이지를 띄워 네트워크
            요청에서 스트림 URL 을 가로챈다. 배포 exe 는 cfg.use_playwright=False."""
        # (a) HTML 직접 스캔
        self._on_status("스트림 직접 탐색 중…")
        manifest = self._scan_manifest(cfg.url)
        if manifest and not cfg.ffmpeg_dir:
            raise FfmpegNeededError              # HLS/DASH 는 합치기가 필요하다
        if manifest and not self._cancel_event.is_set():
            log.info("stage2(a): manifest found, retrying via yt-dlp")
            if self._download_manifest(manifest, cfg, base):
                return True

        # (b) Playwright (옵트인)
        if cfg.use_playwright and not self._cancel_event.is_set():
            self._on_status("브라우저로 스트림 탐색 중…")
            manifest = self._playwright_sniff(cfg.url)
            if manifest and not self._cancel_event.is_set():
                log.info("stage2(b): manifest sniffed via playwright")
                if self._download_manifest(manifest, cfg, base):
                    return True
        return False

    @staticmethod
    def _scan_manifest(page_url: str) -> str | None:
        """public 페이지 HTML에서 public HLS/DASH 링크를 찾는다 (HLS 우선)."""
        try:
            page_url = validate_public_http_url(page_url)
        except RuntimeError:
            return None
        req = urllib.request.Request(page_url, headers={
            "User-Agent": BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml,*/*",
        })
        try:
            with _open_public_url(req, timeout=SOCKET_TIMEOUT) as resp:
                raw = resp.read(5 * 1024 * 1024 + 1)
            if len(raw) > 5 * 1024 * 1024:
                return None
            html = raw.decode("utf-8", "replace").replace("\\/", "/")
        except (urllib.error.URLError, OSError, ValueError, RuntimeError):
            return None

        m3u8: list[str] = []
        mpd: list[str] = []
        seen: set[str] = set()
        for candidate in MANIFEST_RE.findall(html):
            candidate = candidate.replace("&amp;", "&")
            try:
                candidate = validate_public_http_url(candidate)
            except RuntimeError:
                continue
            if candidate in seen:
                continue
            seen.add(candidate)
            (m3u8 if ".m3u8" in candidate.lower() else mpd).append(candidate)
        picks = m3u8 or mpd
        return picks[0] if picks else None

    def _download_manifest(self, manifest_url: str,
                           cfg: DownloadConfig, base: dict) -> bool:
        """찾은 매니페스트(HLS/DASH)를 yt-dlp 로 받는다. 취소는 상위로 전파."""
        opts = {**base, "format": "best", "http_headers": self._headers_for(cfg.url)}
        try:
            manifest_url = validate_public_http_url(manifest_url)
            with _guarded_youtube_dl(opts) as ydl:
                self._ydl = ydl
                ydl.download([manifest_url])
            return True
        except yt_dlp.utils.DownloadCancelled:
            raise
        except Exception as e:
            msg = redact_urls_in_text(e)
            log.info("manifest download failed: %s",
                     (msg.splitlines()[-1] if msg else "")[:160])
            return False

    @staticmethod
    def _playwright_sniff(page_url: str) -> str | None:
        """비활성화된 개발용 폴백. 직접 호출돼도 public URL만 허용한다."""
        try:
            page_url = validate_public_http_url(page_url)
        except RuntimeError:
            return None
        try:
            from playwright.sync_api import sync_playwright   # 지연 import (옵트인)
        except ImportError:
            log.warning("playwright 미설치 — playwright 폴백 건너뜀 "
                        "(설치: pip install playwright && playwright install)")
            return None
        found: list[str] = []
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page(user_agent=BROWSER_UA)

                def _on_response(resp) -> None:
                    u = resp.url
                    if ".m3u8" in u.lower() or ".mpd" in u.lower():
                        try:
                            found.append(validate_public_http_url(u))
                        except RuntimeError:
                            pass

                page.on("response", _on_response)
                try:
                    page.goto(page_url, wait_until="networkidle", timeout=30000)
                except Exception:
                    pass   # 타임아웃이어도 그때까지 잡은 URL 은 활용
                browser.close()
        except Exception as e:
            log.info("playwright sniff failed: %s", redact_urls_in_text(e))
            return None
        for u in found:
            if ".m3u8" in u.lower():
                return u
        return found[0] if found else None

    @staticmethod
    def _configure_output(cfg: DownloadConfig, opts: dict) -> None:
        """출력 포맷 + 후처리 파이프라인을 opts 에 채운다.

        후처리 순서(FFmpegMetadata → EmbedThumbnail)는 yt-dlp CLI 가 생성하는
        순서와 동일하게 맞춘다."""
        pps: list[dict] = []
        if cfg.is_audio_only:
            pps.append({"key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3", "preferredquality": "192"})
        else:
            opts["merge_output_format"] = cfg.container
            if cfg.container == "mkv":
                # merge_output_format은 분리된 영상+음성을 합칠 때만 적용된다.
                # mp4/webm 단일 파일 소스도 사용자가 고른 MKV 컨테이너에 맞춘다.
                pps.append({"key": "FFmpegVideoRemuxer", "preferedformat": "mkv"})

        if cfg.embed_metadata:
            opts["writethumbnail"] = True
            pps.append({"key": "FFmpegMetadata",
                        "add_chapters": True, "add_metadata": True})
            pps.append({"key": "EmbedThumbnail", "already_have_thumbnail": False})

        opts["postprocessors"] = pps


# ============================================================
#  서비스: 업데이트 체크 (킬스위치 포함)
# ============================================================

@dataclass
class UpdateDecision:
    """unsigned version.json을 실행 권한 없는 UI 알림으로 환원한 결과."""
    kind: str           # "new_version" | "uptodate"
    message: str = ""
    # 원격 JSON 값이 아니라 로컬 repository+검증된 version으로 만든 release page.
    download_url: str | None = None
    latest_version: str = ""
    release_notes: str = ""


class UpdateChecker:
    """원격 version.json을 읽어 UpdateDecision 으로 환원."""

    def __init__(self, url: str = VERSION_INFO_URL,
                 timeout: float = VERSION_CHECK_TIMEOUT,
                 current_version: str = APP_VERSION):
        self.url = url
        self.timeout = timeout
        self.current_version = current_version

    def fetch_decision(self) -> UpdateDecision | None:
        """업데이트 메타데이터를 읽는다. 수동 확인에서 결과를 알릴 수 있게
        네트워크/JSON 오류도 kind=error 결정으로 구분한다."""
        if "<your-account>" in self.url:
            # 깃 저장소 URL이 아직 placeholder → 체크 스킵
            return None
        try:
            req = urllib.request.Request(
                self.url,
                headers={"User-Agent": HTTP_UA},
            )
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(VERSION_JSON_MAX_BYTES + 1)
            if len(raw) > VERSION_JSON_MAX_BYTES:
                log.warning("version.json oversized, ignoring")
                return UpdateDecision(kind="error", message="업데이트 정보가 너무 큽니다")
            data = json.loads(raw.decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.info("update check skipped (offline or bad json)")
            return UpdateDecision(kind="error", message=f"업데이트 정보를 받지 못했습니다: {exc}")
        except Exception as exc:
            log.exception("update check unexpected error")
            return UpdateDecision(kind="error", message=f"업데이트 확인 중 오류가 발생했습니다: {exc}")

        try:
            return self._interpret(data)
        except (TypeError, ValueError, RuntimeError) as exc:
            log.warning("update metadata rejected", exc_info=True)
            return UpdateDecision(kind="error", message=f"업데이트 정보 형식이 올바르지 않습니다: {exc}")

    def _interpret(self, data: dict) -> UpdateDecision:
        """unsigned manifest는 새 버전 알림만 제어하며 실행 정책은 제어하지 않는다."""
        if not isinstance(data, dict):
            raise ValueError("version.json 최상위는 객체여야 합니다")
        current = _normalize_release_version(self.current_version)
        latest = _normalize_release_version(data.get("latest_version", current))

        # min_supported_version, killswitch, download_url, installer_*는 모두 무시한다.
        # 알림을 클릭했을 때 갈 주소도 로컬에 고정된 공식 저장소와 정규화한 버전으로
        # 구성하므로 unsigned JSON이 임의 host나 실행 파일을 지정할 수 없다.
        if compare_versions(current, latest) < 0:
            release_page = f"https://github.com/{GITHUB_RELEASE_REPO}/releases/tag/v{latest}"
            return UpdateDecision(
                kind="new_version",
                latest_version=latest,
                release_notes=str(data.get("release_notes", ""))[:2000],
                download_url=release_page,
            )

        return UpdateDecision(kind="uptodate")


# ============================================================
#  서비스: 앱 자동 업데이트 (설치본을 직접 받아 조용히 재설치)
# ============================================================

def app_update_dir() -> Path:
    """새 설치본을 받아두는 폴더."""
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_ID / "update"


@dataclass
class AppUpdateProgress:
    stage: str        # "resolving" | "downloading" | "verifying" | "launching" | "error"
    pct: float = 0.0
    message: str = ""


@dataclass(frozen=True)
class InstallerAsset:
    """신뢰할 설치본의 주소와 필수 검증 메타데이터."""
    url: str
    size: int = 0
    sha256: str = ""
    version: str = ""


class AppUpdater:
    """새 버전 설치본을 앱이 직접 받아 무인 설치한다 (브라우저를 거치지 않음).

    설치본 주소는 릴리스 API 에서 찾는다. 배포할 때 version.json 의 버전만
    올리면 되고 해시를 손으로 적어 넣을 일이 없다.

    무결성 검증은 크기·SHA256·PE 형식·Authenticode 서명자·ProductVersion이
    모두 일치할 때만 통과한다. 메타데이터나 인증서 설정이 하나라도 없으면
    자동 설치보다 안전을 우선해 fail-closed로 중단한다.

    설치본은 관리자 권한이 필요 없다 (installer.iss 의 PrivilegesRequired=lowest,
    %LOCALAPPDATA%\\Programs 에 설치) → UAC 창 없이 조용히 끝난다."""

    API_URL_FMT = "https://api.github.com/repos/{repo}/releases/tags/{tag}"
    API_TIMEOUT = 10               # 초
    API_MAX_BYTES = 1_000_000      # 릴리스 JSON 응답 크기 상한 (메모리 보호)
    DOWNLOAD_TIMEOUT = 60          # 초
    # 설치본 크기 sanity 범위. Node 토큰 서버를 포함하므로 넉넉한 상한을 둔다.
    MIN_EXE_BYTES = 5 * 1024 * 1024
    MAX_EXE_BYTES = 400 * 1024 * 1024
    PROGRESS_INTERVAL = 0.15       # 초 — UI 갱신 주기 (evaluate_js 폭주 방지)

    # Inno Setup 무인 설치 인자.
    #   /SILENT            진행 창만 띄우고 마법사는 생략 (완전 무음보다 안심됨)
    #   /CLOSEAPPLICATIONS 구버전이 아직 떠 있어도 파일을 교체할 수 있게
    #   /NORESTART         재부팅 요구 금지
    #   /AUTORUN=1         설치가 끝나면 새 버전을 다시 띄운다 (installer.iss 가 읽음)
    SETUP_ARGS = ["/SILENT", "/CLOSEAPPLICATIONS", "/NORESTART", "/AUTORUN=1"]

    def __init__(self, repo: str = GITHUB_RELEASE_REPO):
        self.repo = repo

    # ---------------- 1) 무엇을 받을지 확정 ----------------

    def resolve(self, decision: UpdateDecision) -> InstallerAsset:
        """로컬에 고정된 공식 저장소의 canonical Setup만 fail-closed로 확정한다."""
        version = _normalize_release_version(decision.latest_version)
        # unsigned version.json의 installer URL/size/hash override는 받지 않는다.
        # GitHub API metadata가 변조돼도 최종 실행 전 publisher Authenticode pin을
        # 별도로 검증한다.
        return self._from_api(version)

    def _from_api(self, latest_version: str) -> InstallerAsset:
        """릴리스에서 정확한 canonical Setup 하나만 선택한다."""
        version = _normalize_release_version(latest_version)
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repo) is None:
            raise RuntimeError("릴리스 저장소 식별자가 올바르지 않습니다")
        tag = f"v{version}"
        expected_name = CANONICAL_SETUP_NAME_FMT.format(version=version)
        url = self.API_URL_FMT.format(repo=self.repo,
                                      tag=urllib.parse.quote(tag, safe=""))
        _require_trusted_https_url(url, TRUSTED_UPDATE_HOSTS, "릴리스 API 주소")
        req = urllib.request.Request(
            url, headers={"User-Agent": HTTP_UA,
                          "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=self.API_TIMEOUT) as resp:
            _require_trusted_response_url(
                resp, url, TRUSTED_UPDATE_HOSTS, "릴리스 API 리디렉션")
            raw = resp.read(self.API_MAX_BYTES + 1)
        if len(raw) > self.API_MAX_BYTES:
            raise RuntimeError("릴리스 API 응답이 비정상적으로 큽니다")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError("릴리스 API 응답 형식이 올바르지 않습니다")

        candidates = [a for a in (data.get("assets") or [])
                      if isinstance(a, dict) and a.get("name") == expected_name]
        if len(candidates) != 1:
            raise RuntimeError(
                f"{tag} 릴리스에 {expected_name} 파일이 정확히 하나 있어야 합니다")
        item = candidates[0]
        digest = str(item.get("digest") or "")
        sha = (digest.split(":", 1)[1].strip().lower()
               if digest.lower().startswith("sha256:") else "")
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        asset = InstallerAsset(
            url=str(item.get("browser_download_url") or ""),
            size=size,
            sha256=sha,
            version=version,
        )
        self._validate_asset(asset)
        log.info("app update: canonical asset %s (%s bytes, sha256=%s)",
                 expected_name, asset.size, asset.sha256)
        return asset

    @classmethod
    def _validate_asset(cls, asset: InstallerAsset) -> None:
        version = _normalize_release_version(asset.version)
        url = _require_trusted_https_url(
            asset.url, TRUSTED_UPDATE_HOSTS, "설치 파일 주소")
        expected_name = CANONICAL_SETUP_NAME_FMT.format(version=version)
        if Path(urllib.parse.unquote(urllib.parse.urlsplit(url).path)).name != expected_name:
            raise RuntimeError("설치 파일명이 canonical Setup 이름과 다릅니다")
        if not (cls.MIN_EXE_BYTES <= asset.size <= cls.MAX_EXE_BYTES):
            raise RuntimeError("설치 파일 크기 메타데이터가 없거나 비정상입니다")
        if not _valid_sha256(asset.sha256):
            raise RuntimeError("설치 파일 SHA256 메타데이터가 없습니다")

    # ---------------- 2) 받고 검증 ----------------

    def download(self, asset: InstallerAsset,
                 on_progress: Callable[[AppUpdateProgress], None]) -> Path:
        """Setup을 .part에 받은 뒤 모든 검증을 통과해야 최종 경로로 승격한다."""
        self._validate_asset(asset)
        if not self._trusted_thumbprints():
            raise RuntimeError("코드서명 인증서가 설정되지 않아 자동 업데이트를 중단합니다")

        target_dir = app_update_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        filename = CANONICAL_SETUP_NAME_FMT.format(version=asset.version)
        dest = target_dir / filename
        part = dest.with_name(dest.name + ".part")
        self._cleanup(part)

        req = urllib.request.Request(asset.url, headers={"User-Agent": HTTP_UA})
        try:
            with urllib.request.urlopen(req, timeout=self.DOWNLOAD_TIMEOUT) as resp:
                _require_trusted_response_url(
                    resp, asset.url, TRUSTED_UPDATE_HOSTS, "설치 파일 리디렉션")
                raw_length = resp.headers.get("Content-Length") if hasattr(resp, "headers") else None
                if raw_length:
                    try:
                        if int(raw_length) != asset.size:
                            raise RuntimeError("설치 파일 응답 크기가 릴리스 정보와 다릅니다")
                    except ValueError as exc:
                        raise RuntimeError("설치 파일 응답 크기가 올바르지 않습니다") from exc
                done = 0
                last = 0.0
                with open(part, "xb") as f:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        done += len(chunk)
                        if done > asset.size or done > self.MAX_EXE_BYTES:
                            raise RuntimeError("받는 파일 크기가 릴리스 정보와 다릅니다")
                        now = time.monotonic()
                        if now - last >= self.PROGRESS_INTERVAL or done == asset.size:
                            last = now
                            on_progress(AppUpdateProgress(
                                stage="downloading",
                                pct=done / asset.size * 100,
                                message=f"{done/1048576:.0f} / {asset.size/1048576:.0f} MB",
                            ))
                    f.flush()
                    os.fsync(f.fileno())
            if done != asset.size:
                raise RuntimeError("받은 파일 크기가 릴리스 정보와 다릅니다")

            on_progress(AppUpdateProgress(stage="verifying", pct=100.0,
                                          message="서명과 무결성 확인 중"))
            self._verify(part, asset)
            self._verify_windows_trust(part, asset.version)
            os.replace(part, dest)
            return dest
        except Exception:
            self._cleanup(part)
            raise

    @classmethod
    def _verify(cls, path: Path, asset: InstallerAsset) -> None:
        """받은 설치본의 크기·SHA256·PE 헤더를 검증한다."""
        size = path.stat().st_size
        if not (cls.MIN_EXE_BYTES <= size <= cls.MAX_EXE_BYTES):
            raise RuntimeError(f"받은 파일 크기가 비정상입니다 ({size/1048576:.1f} MB)")
        if asset.size <= 0 or size != asset.size:
            raise RuntimeError("받은 파일이 릴리스 정보와 크기가 다릅니다 (전송 중 손상)")
        if not _valid_sha256(asset.sha256):
            raise RuntimeError("SHA256 메타데이터가 없어 설치할 수 없습니다")
        if cls._sha256(path) != asset.sha256.strip().lower():
            raise RuntimeError("SHA256 해시가 일치하지 않습니다 (변조 의심)")
        with open(path, "rb") as f:
            if f.read(2) != b"MZ":
                raise RuntimeError("받은 파일이 실행 파일이 아닙니다")

    @staticmethod
    def _trusted_thumbprints() -> frozenset[str]:
        values = frozenset(re.sub(r"\s+", "", value).upper()
                           for value in TRUSTED_SIGNER_THUMBPRINTS
                           if isinstance(value, str))
        if any(re.fullmatch(r"[0-9A-F]{40}", value) is None for value in values):
            raise RuntimeError("신뢰할 코드서명 인증서 thumbprint 설정이 잘못되었습니다")
        return values

    @classmethod
    def _verify_windows_trust(cls, path: Path, expected_version: str) -> None:
        """Authenticode 상태·서명자 thumbprint·PE ProductVersion을 확인한다."""
        trusted = cls._trusted_thumbprints()
        if not trusted:
            raise RuntimeError("코드서명 인증서가 설정되지 않아 설치를 차단했습니다")
        if os.name != "nt":
            raise RuntimeError("Authenticode 검증은 Windows에서만 수행할 수 있습니다")
        version = _normalize_release_version(expected_version)
        script = (
            "$ErrorActionPreference='Stop';"
            "$p=$env:SSAK_SETUP_PATH;"
            "$s=Get-AuthenticodeSignature -LiteralPath $p;"
            "$f=[Diagnostics.FileVersionInfo]::GetVersionInfo($p);"
            "$thumb='';if($s.SignerCertificate){$thumb=$s.SignerCertificate.Thumbprint};"
            "[ordered]@{Status=[string]$s.Status;Thumbprint=$thumb;"
            "ProductVersion=[string]$f.ProductVersion}|ConvertTo-Json -Compress"
        )
        # Resolve the verifier from Windows itself; PATH/current-directory lookup
        # could execute a different powershell.exe and forge a successful trust result.
        import ctypes
        system_dir = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetSystemDirectoryW(system_dir, len(system_dir))
        if length <= 0 or length >= len(system_dir):
            raise RuntimeError("Windows 시스템 경로를 확인하지 못했습니다")
        powershell = Path(system_dir.value) / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if not powershell.is_absolute() or not powershell.is_file() or powershell.is_symlink():
            raise RuntimeError("Windows 시스템 서명 검사기를 찾지 못했습니다")
        env = os.environ.copy()
        env["SSAK_SETUP_PATH"] = str(path.resolve())
        try:
            result = subprocess.run(
                [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, text=True, timeout=25, check=False, env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("설치 파일 코드서명을 확인하지 못했습니다") from exc
        if result.returncode != 0:
            raise RuntimeError("설치 파일 코드서명 검증 명령이 실패했습니다")
        try:
            info = json.loads(result.stdout.strip())
        except (ValueError, TypeError) as exc:
            raise RuntimeError("설치 파일 코드서명 결과를 해석하지 못했습니다") from exc
        status = str(info.get("Status") or "") if isinstance(info, dict) else ""
        thumbprint = re.sub(r"\s+", "", str(info.get("Thumbprint") or "")).upper() \
            if isinstance(info, dict) else ""
        product_version = str(info.get("ProductVersion") or "").strip() \
            if isinstance(info, dict) else ""
        if status != "Valid":
            raise RuntimeError(f"설치 파일의 Authenticode 서명이 유효하지 않습니다 ({status or '없음'})")
        if thumbprint not in trusted:
            raise RuntimeError("설치 파일 서명자가 신뢰 목록과 다릅니다")
        if _RELEASE_VERSION_RE.fullmatch(product_version) is None:
            raise RuntimeError("설치 파일 ProductVersion이 올바르지 않습니다")
        if compare_versions(product_version, version) != 0:
            raise RuntimeError("설치 파일 ProductVersion이 요청한 버전과 다릅니다")

    @staticmethod
    def _sha256(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest().lower()

    # ---------------- 3) 설치 시작 ----------------

    def launch(self, setup: Path, expected_version: str) -> None:
        """신뢰 검증을 다시 수행한 뒤 설치본을 무인 모드로 띄운다.

        다운로드 검증과 실행 사이 파일 교체(TOCTOU)를 막기 위해 실행 직전에
        해시 외 Authenticode/버전 검증을 한 번 더 수행한다."""
        self._verify_windows_trust(setup, expected_version)
        subprocess.Popen(
            [str(setup)] + self.SETUP_ARGS,
            close_fds=True,
            creationflags=(getattr(subprocess, "DETACHED_PROCESS", 0)
                           | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)),
        )
        log.info("app update: installer launched (%s)", setup)

    @staticmethod
    def _cleanup(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass


# ============================================================
#  서비스: ffmpeg 자동 설치
# ============================================================

@dataclass
class FfmpegProgress:
    stage: str        # "downloading" | "extracting" | "done" | "error"
    pct: float = 0.0
    message: str = ""


@dataclass(frozen=True)
class FfmpegAsset:
    url: str
    size: int
    sha256: str
    executable_size: int
    executable_sha256: str


# 설치 실패 이유 → 상태바와 실패 안내에 보여 줄 문장.
FFMPEG_FAILURES = {
    "offline": "인터넷 연결이 끊겨 FFmpeg를 받지 못했습니다. 연결을 확인해 주세요.",
    "blocked": "보안 프로그램이나 회사·학교 인터넷이 FFmpeg를 막았습니다. "
               "차단을 풀거나 다른 인터넷에 연결해 주세요.",
    "hash": "받은 FFmpeg 파일이 원본과 달라 지웠습니다. 다른 인터넷에 연결해 보세요.",
    "disk": "디스크 공간이 부족해 FFmpeg를 설치하지 못했습니다. "
            "윈도우가 설치된 드라이브에 400MB 넘게 비워 주세요.",
    "server": "FFmpeg를 나눠 주는 서버가 응답하지 않습니다. 잠시 뒤 다시 받아 주세요.",
}


def ffmpeg_failure_kind(exc: BaseException) -> str:
    """설치 중 난 예외를 FFMPEG_FAILURES 의 이유로 나눈다."""
    if isinstance(exc, urllib.error.HTTPError):
        return "blocked" if exc.code in (401, 403, 407, 451) else "server"
    connecting = isinstance(exc, urllib.error.URLError)
    if connecting and isinstance(exc.reason, BaseException):
        exc = exc.reason
    if isinstance(exc, OSError):
        winerror = getattr(exc, "winerror", None)
        if exc.errno == errno.ENOSPC or winerror in (39, 112):
            return "disk"
        # 225/226: 백신이 파일을 막음. 연결을 맺다가 거절·초기화되거나 인증서가 바뀌면 차단이다.
        if (isinstance(exc, (PermissionError, ssl.SSLCertVerificationError))
                or winerror in (225, 226)
                or connecting and isinstance(exc, (ConnectionRefusedError, ConnectionResetError))):
            return "blocked"
        return "offline"
    return "offline" if connecting or isinstance(exc, http.client.HTTPException) else "hash"


class FfmpegInstaller:
    """독립 검토한 upstream archive를 자체 릴리스에 미러해 거기서 ffmpeg.exe를 설치한다.

    release tag/URL, ZIP size/SHA-256, 추출 EXE size/SHA-256이 소스에 모두
    고정된 경우에만 앱 소유 cache를 사용한다. GitHub의 mutable ``latest`` API나
    로컬 PATH 바이너리는 신뢰하지 않으며, hash 검증 뒤에만 smoke test를 실행한다.
    """

    GITHUB_REPO = GITHUB_RELEASE_REPO
    RELEASE_TAG = FFMPEG_RELEASE_TAG
    ASSET_NAME = FFMPEG_ASSET_NAME
    URL = FFMPEG_ARCHIVE_URL
    EXPECTED_SHA256 = FFMPEG_ARCHIVE_SHA256
    EXPECTED_SIZE = FFMPEG_ARCHIVE_SIZE
    EXPECTED_EXE_SHA256 = FFMPEG_EXECUTABLE_SHA256
    EXPECTED_EXE_SIZE = FFMPEG_EXECUTABLE_SIZE

    DOWNLOAD_TIMEOUT = 60
    MIN_ZIP_BYTES = 5 * 1024 * 1024
    MAX_ZIP_BYTES = 500 * 1024 * 1024
    MIN_EXE_BYTES = 1 * 1024 * 1024
    MAX_EXE_BYTES = 300 * 1024 * 1024
    MAX_ZIP_MEMBERS = 10_000
    MAX_ZIP_UNCOMPRESSED = 2 * 1024 * 1024 * 1024

    def __init__(self) -> None:
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def _check_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise RuntimeError("ffmpeg 설치가 취소되었습니다")

    def install(self, on_progress: Callable[[FfmpegProgress], None]) -> bool:
        target_dir = ffmpeg_cache_dir()
        target = target_dir / "ffmpeg.exe"
        tmp_zip: Path | None = None
        tmp_exe: Path | None = None
        try:
            # Pin 검증이 cache 검사보다 먼저다. 운영자가 pin을 채우지 않은 빌드는
            # 과거 cache도 실행하지 않고 즉시 fail-closed한다.
            asset = self._resolve_asset()
            target_dir.mkdir(parents=True, exist_ok=True)
            if target.is_file() and not target.is_symlink():
                try:
                    self._verify_executable(
                        target, asset.executable_sha256, asset.executable_size)
                    if self._smoke_test(target):
                        on_progress(FfmpegProgress(
                            stage="done", pct=100.0, message="이미 설치됨"))
                        return True
                    raise RuntimeError("ffmpeg 실행 확인에 실패했습니다")
                except (OSError, RuntimeError):
                    # 앱 소유 cache이지만 현재 release pin과 다르면 실행하지 않고
                    # 아래의 검증 다운로드로 교체한다.
                    log.warning("cached ffmpeg rejected", exc_info=True)

            if (shutil.disk_usage(target_dir).free
                    < asset.size + asset.executable_size + 16 * 1024 * 1024):
                raise OSError(errno.ENOSPC, "ffmpeg 를 설치할 공간이 부족합니다")
            zip_fd, zip_name = tempfile.mkstemp(
                prefix="ffmpeg-", suffix=".zip.part", dir=str(target_dir.parent))
            os.close(zip_fd)
            tmp_zip = Path(zip_name)
            exe_fd, exe_name = tempfile.mkstemp(
                prefix="ffmpeg-", suffix=".part.exe", dir=str(target_dir))
            os.close(exe_fd)
            tmp_exe = Path(exe_name)

            self._check_cancelled()
            self._download(asset, tmp_zip, on_progress)
            self._check_cancelled()
            on_progress(FfmpegProgress(stage="extracting", message="무결성 검증 중..."))
            self._verify_zip(
                tmp_zip, asset.sha256, asset.size, asset.executable_size)
            self._check_cancelled()
            on_progress(FfmpegProgress(stage="extracting", message="압축 해제 중..."))
            self._extract(tmp_zip, tmp_exe)
            self._check_cancelled()
            self._verify_executable(
                tmp_exe, asset.executable_sha256, asset.executable_size)
            if not self._smoke_test(tmp_exe):
                # 해시는 맞는데 실행이 안 되면 보안 프로그램이 막은 것이다.
                raise PermissionError("ffmpeg 실행 확인에 실패했습니다")
            self._set_aside_unknown(target, asset)
            self._replace_with_retry(tmp_exe, target)
            tmp_exe = None
        except Exception as e:
            log.exception("ffmpeg install failed")
            on_progress(FfmpegProgress(
                stage="error", message=FFMPEG_FAILURES[ffmpeg_failure_kind(e)]))
            return False
        finally:
            if tmp_zip is not None:
                self._cleanup(tmp_zip)
            if tmp_exe is not None:
                self._cleanup(tmp_exe)

        on_progress(FfmpegProgress(stage="done", pct=100.0, message="설치 완료"))
        return True

    @classmethod
    def _set_aside_unknown(cls, target: Path, asset: FfmpegAsset) -> None:
        """앱이 설치한 파일이 아니면 덮어쓰지 않고 실행되지 않는 이름으로 바꿔 남긴다."""
        if not os.path.lexists(target) or is_legacy_ffmpeg(target):
            return
        with contextlib.suppress(OSError, RuntimeError):
            cls._verify_executable(target, asset.executable_sha256, asset.executable_size)
            return
        kept = target.with_name(f"ffmpeg.exe.unknown-{time.time_ns()}")
        os.rename(target, kept)
        log.warning("unknown ffmpeg kept as %s", kept.name)

    def _download(self, asset: FfmpegAsset, dest: Path,
                  on_progress: Callable[[FfmpegProgress], None]) -> None:
        url = _require_trusted_https_url(
            asset.url, TRUSTED_UPDATE_HOSTS, "ffmpeg 다운로드 주소")
        req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
        with urllib.request.urlopen(req, timeout=self.DOWNLOAD_TIMEOUT) as resp:
            try:
                _require_trusted_response_url(
                    resp, url, TRUSTED_UPDATE_HOSTS, "ffmpeg 다운로드 리디렉션")
            except RuntimeError as exc:          # 로그인·차단 안내 페이지로 돌려보낸 경우
                raise PermissionError(str(exc)) from exc
            raw_length = resp.headers.get("Content-Length") if hasattr(resp, "headers") else None
            if raw_length:
                try:
                    if int(raw_length) != asset.size:
                        raise RuntimeError("ffmpeg 응답 크기가 릴리스 정보와 다릅니다")
                except ValueError as exc:
                    raise RuntimeError("ffmpeg 응답 크기가 올바르지 않습니다") from exc
            done = 0
            with open(dest, "wb") as f:
                while True:
                    self._check_cancelled()
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if done > asset.size or done > self.MAX_ZIP_BYTES:
                        raise RuntimeError("ffmpeg 다운로드 크기가 릴리스 정보와 다릅니다")
                    on_progress(FfmpegProgress(
                        stage="downloading", pct=done / asset.size * 100,
                        message=f"{done/1048576:.1f} / {asset.size/1048576:.1f} MB",
                    ))
                f.flush()
                os.fsync(f.fileno())
        if done != asset.size:
            raise ConnectionError("ffmpeg 다운로드가 완전하지 않습니다")

    @classmethod
    def _resolve_asset(cls) -> FfmpegAsset:
        """소스에 고정된 immutable ZIP/EXE pin을 검증하며 network를 사용하지 않는다."""
        tag = str(cls.RELEASE_TAG or "").strip()
        name = str(cls.ASSET_NAME or "").strip()
        archive_hash = str(cls.EXPECTED_SHA256 or "").strip().lower()
        executable_hash = str(cls.EXPECTED_EXE_SHA256 or "").strip().lower()
        try:
            archive_size = int(cls.EXPECTED_SIZE or 0)
            executable_size = int(cls.EXPECTED_EXE_SIZE or 0)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("ffmpeg size pin이 올바르지 않습니다") from exc

        if (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", tag) is None
                or tag.lower() == "latest"):
            raise RuntimeError("ffmpeg immutable release tag를 설정해야 합니다")
        if (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,255}\.zip", name) is None
                or Path(name).name != name):
            raise RuntimeError("ffmpeg archive 파일명 pin이 올바르지 않습니다")
        expected_url = (
            f"https://github.com/{cls.GITHUB_REPO}/releases/download/{tag}/{name}"
        )
        if cls.URL != expected_url:
            raise RuntimeError("ffmpeg archive URL이 immutable release pin과 다릅니다")
        if not _valid_sha256(archive_hash) or not (
                cls.MIN_ZIP_BYTES <= archive_size <= cls.MAX_ZIP_BYTES):
            raise RuntimeError("ffmpeg ZIP size/SHA-256 pin을 모두 설정해야 합니다")
        if not _valid_sha256(executable_hash) or not (
                cls.MIN_EXE_BYTES <= executable_size <= cls.MAX_EXE_BYTES):
            raise RuntimeError("ffmpeg EXE size/SHA-256 pin을 모두 설정해야 합니다")
        _require_trusted_https_url(
            expected_url, TRUSTED_UPDATE_HOSTS, "ffmpeg 다운로드 주소")
        return FfmpegAsset(
            expected_url, archive_size, archive_hash,
            executable_size, executable_hash,
        )

    @classmethod
    def _verify_zip(cls, zip_path: Path, expected_sha256: str | None = None,
                    expected_size: int | None = None,
                    expected_executable_size: int | None = None) -> None:
        """zip 크기·필수 SHA-256·구조·추출 EXE 크기 pin을 검증한다."""
        size = zip_path.stat().st_size
        if not (cls.MIN_ZIP_BYTES <= size <= cls.MAX_ZIP_BYTES):
            raise RuntimeError(
                f"받은 파일 크기가 비정상입니다 ({size/1024/1024:.1f} MB)"
            )
        if expected_size is not None and (expected_size <= 0 or size != expected_size):
            raise RuntimeError("ffmpeg zip 크기가 릴리스 정보와 다릅니다")
        if expected_sha256 is not None:
            if not _valid_sha256(expected_sha256):
                raise RuntimeError("ffmpeg SHA256 메타데이터가 올바르지 않습니다")
            if cls._sha256(zip_path).lower() != expected_sha256.strip().lower():
                raise RuntimeError("SHA256 해시가 일치하지 않습니다 (변조 의심)")

        with zipfile.ZipFile(zip_path) as z:
            infos = z.infolist()
            if len(infos) > cls.MAX_ZIP_MEMBERS:
                raise RuntimeError("ffmpeg zip 항목이 비정상적으로 많습니다")
            if sum(info.file_size for info in infos) > cls.MAX_ZIP_UNCOMPRESSED:
                raise RuntimeError("ffmpeg zip 압축 해제 크기가 너무 큽니다")
            matches = []
            for info in infos:
                name = info.filename.replace("\\", "/")
                parts = [part for part in name.split("/") if part]
                mode = (info.external_attr >> 16) & 0xFFFF
                if (name.startswith("/") or ".." in parts or info.flag_bits & 0x1
                        or stat.S_ISLNK(mode)):
                    raise RuntimeError("ffmpeg zip에 안전하지 않은 항목이 있습니다")
                if name.endswith("/bin/ffmpeg.exe"):
                    matches.append(info)
            if len(matches) != 1:
                raise RuntimeError("zip 구조가 예상과 다릅니다 (ffmpeg.exe 중복/없음)")
            member_size = matches[0].file_size
            if not (cls.MIN_EXE_BYTES <= member_size <= cls.MAX_EXE_BYTES):
                raise RuntimeError("zip 안 ffmpeg.exe 크기가 비정상입니다")
            if (expected_executable_size is not None
                    and (expected_executable_size <= 0
                         or member_size != expected_executable_size)):
                raise RuntimeError("zip 안 ffmpeg.exe 크기가 고정 pin과 다릅니다")

    @staticmethod
    def _sha256(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    @classmethod
    def _extract(cls, zip_path: Path, target: Path) -> None:
        with zipfile.ZipFile(zip_path) as z:
            members = [info for info in z.infolist()
                       if info.filename.replace("\\", "/").endswith("/bin/ffmpeg.exe")]
            if len(members) != 1:
                raise RuntimeError("zip 안 ffmpeg.exe가 정확히 하나가 아닙니다")
            info = members[0]
            if not (cls.MIN_EXE_BYTES <= info.file_size <= cls.MAX_EXE_BYTES):
                raise RuntimeError("ffmpeg.exe 크기가 비정상입니다")
            with z.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())

    @classmethod
    def _verify_executable(cls, path: Path, expected_sha256: str,
                           expected_size: int) -> None:
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("ffmpeg.exe가 일반 파일이 아닙니다")
        size = path.stat().st_size
        if (not cls.MIN_EXE_BYTES <= size <= cls.MAX_EXE_BYTES
                or expected_size <= 0 or size != expected_size):
            raise RuntimeError("추출한 ffmpeg.exe 크기가 고정 pin과 다릅니다")
        if not _valid_sha256(expected_sha256):
            raise RuntimeError("ffmpeg.exe SHA-256 pin이 올바르지 않습니다")
        if cls._sha256(path).lower() != expected_sha256.strip().lower():
            raise RuntimeError("ffmpeg.exe SHA-256이 고정 pin과 다릅니다")
        with open(path, "rb") as f:
            if f.read(2) != b"MZ":
                raise RuntimeError("추출한 파일이 Windows 실행 파일이 아닙니다")

    @staticmethod
    def _smoke_test(path: Path) -> bool:
        try:
            result = subprocess.run(
                [str(path), "-version"], capture_output=True, text=True,
                timeout=15, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            output = ((result.stdout or "") + "\n" + (result.stderr or "")).lower()
            return result.returncode == 0 and "ffmpeg version" in output
        except (OSError, subprocess.SubprocessError):
            return False

    @staticmethod
    def _replace_with_retry(src: Path, dst: Path,
                            attempts: int = 24, delay: float = 0.25) -> None:
        """_smoke_test 직후 Windows Defender 스캔이 잠시 핸들을 붙드는 경우 재시도."""
        last_err: OSError | None = None
        for i in range(max(1, attempts)):
            try:
                os.replace(src, dst)
                return
            except PermissionError as exc:
                last_err = exc
                if i + 1 < attempts:
                    time.sleep(delay)
        assert last_err is not None
        raise last_err

    @staticmethod
    def _cleanup(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass


# ============================================================
#  서비스: 사용자 설정 영속화
# ============================================================

class Settings:
    """작은 JSON 설정 저장소. process-local writer 직렬화 + unique temp + replace."""

    _locks_guard = threading.Lock()
    _path_locks: dict[str, threading.RLock] = {}

    def __init__(self, path: Path | None = None):
        self.path = path or config_path()
        key = os.path.normcase(os.path.abspath(str(self.path)))
        with self._locks_guard:
            self._write_lock = self._path_locks.setdefault(key, threading.RLock())

    def load(self) -> dict:
        with self._write_lock:
            try:
                with open(self.path, encoding="utf-8") as f:
                    data = json.load(f)
                return data if isinstance(data, dict) else {}
            except (OSError, ValueError):
                return {}

    def save(self, data: dict) -> bool:
        tmp: Path | None = None
        with self._write_lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd, raw_tmp = tempfile.mkstemp(
                    prefix=self.path.name + ".", suffix=".tmp",
                    dir=str(self.path.parent), text=True,
                )
                tmp = Path(raw_tmp)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(dict(data), f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
                tmp = None
                return True
            except (OSError, TypeError, ValueError):
                log.exception("settings save failed")
                return False
            finally:
                if tmp is not None:
                    with contextlib.suppress(OSError):
                        tmp.unlink()


# ============================================================
#  서비스: 다운로드 목록 영속화
# ============================================================

def history_path() -> Path:
    """다운로드 목록(JSON) 저장 위치. settings와 분리해 atomic write 한다."""
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_ID / "history.json"


def history_thumb_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_ID / "history-thumbs"


_SENSITIVE_QUERY_EXACT = frozenset({
    "token", "access_token", "refresh_token", "id_token", "auth", "auth_token",
    "signature", "sig", "expires", "expire", "expiry", "session", "sessionid",
    "sess", "cookie", "cookies", "credential", "credentials", "secret", "password",
    "passwd", "pwd", "jwt", "oauth", "oauth_token", "key", "api_key", "apikey",
    "policy", "hmac", "hash", "fbclid", "gclid", "dclid", "si",
    # 로그인 절차가 주소에 붙이는 일회용 값
    "code", "state", "nonce", "ticket", "otp", "assertion", "relaystate",
    "samlrequest", "samlresponse", "code_verifier", "code_challenge", "login_hint",
})
_SENSITIVE_QUERY_PARTS = (
    "token", "auth", "signature", "session", "cookie", "credential",
    "secret", "password", "jwt", "oauth", "apikey", "api_key",
)


_NESTED_URL_DEPTH = 4            # 주소 안의 주소를 몇 겹까지 풀어 보는지. 더 깊으면 값을 버린다
# 정리한 뒤에도 남은 '이름=값' · '"이름":"값"' 을 찾는다(JSON 등 모르는 모양).
_NAMED_VALUE_RE = re.compile(r"""([\w.\-\[\]]+)["']?\s*[=:]\s*["']?[^\s"'&]""")


def _sensitive_query_key(key: str) -> bool:
    low = key.lower()
    return (low.startswith("utm_") or any(part in low for part in _SENSITIVE_QUERY_PARTS)
            or any(word in _SENSITIVE_QUERY_EXACT for word in re.split(r"[^\w-]+", low)))


def _sensitive_query_param(key: str, value: str) -> bool:
    if _sensitive_query_key(key):
        return True
    compact = value.strip()
    # JWT/OAuth 계열 값과 매우 긴 URL-safe 문자열은 키 이름이 애매해도 저장하지 않는다.
    if re.fullmatch(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", compact):
        return True
    if len(compact) >= 160 and re.fullmatch(r"[A-Za-z0-9_\-~.%=+/]+", compact):
        return True
    return False


def _clean_nested_value(value: str, depth: int) -> str:
    """query 값이나 경로 조각 안에 다시 들어 있는 주소에서 비밀 값과 # 뒤를 지운다.

    지울 것이 없으면 받은 글자를 그대로 돌려준다(영상 번호·검색어를 바꾸지 않는다)."""
    decoded = urllib.parse.unquote(value)
    if decoded != value and not re.search(r"[:?#&=]", value):      # %3A%2F%2F 처럼 한 번 더 감싼 값
        if depth <= 0:
            return ""
        inner = _clean_nested_value(decoded, depth - 1)
        return value if inner == decoded else urllib.parse.quote(inner, safe="")
    if re.match(r"(?i)https?://", value):
        cleaned = _sanitize_url(value, depth - 1) if depth > 0 else ""
    else:
        cleaned = value
        head, mark, fragment = value.partition("#")
        if mark and ("/" in head or "=" in fragment):
            cleaned = head
        before, mark, query = cleaned.rpartition("?")
        if "=" in query and (mark or "&" in query):
            pairs = (pair.partition("=") for pair in query.split("&"))
            query = "&".join(
                key + eq + (_clean_nested_value(val, depth - 1) if depth > 0 else "")
                for key, eq, val in pairs
                if not _sensitive_query_param(urllib.parse.unquote(key), val))
            cleaned = before + mark + query if query else before
    if any(_sensitive_query_key(name) for name in _NAMED_VALUE_RE.findall(cleaned)):
        return ""
    return cleaned


def _clean_path_segment(segment: str) -> str:
    """경로 한 칸. ';jsessionid=…' 와 통째로 감싸 넣은 주소만 손댄다."""
    name, mark, params = segment.partition(";")
    if mark and any(_sensitive_query_key(p.partition("=")[0]) for p in params.split(";")):
        segment = name
    return _clean_nested_value(segment, _NESTED_URL_DEPTH) if "%" in segment else segment


def sanitize_url_for_history(url: object) -> str:
    """재시도에 필요한 공개 주소만 남기고 토큰·쿠키성 query와 fragment를 제거한다."""
    return _sanitize_url(url, _NESTED_URL_DEPTH)


def _sanitize_url(url: object, depth: int) -> str:
    if not isinstance(url, str):
        return ""
    url = url.strip().replace("\x00", "")
    if len(url) > MAX_URL_LENGTH:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return ""
        host = parts.hostname.lower().rstrip(".")
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        try:
            port = parts.port
        except ValueError:
            return ""
        if port and not ((parts.scheme.lower() == "http" and port == 80)
                         or (parts.scheme.lower() == "https" and port == 443)):
            host = f"{host}:{port}"
        query_pairs = []
        for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
            if len(key) > 200 or len(value) > 2000:
                continue
            if not _sensitive_query_param(key, value):
                cleaned = _clean_nested_value(value, depth)
                if cleaned or not value:         # 비밀뿐이던 값은 이름째 뺀다
                    query_pairs.append((key, cleaned))
            if len(query_pairs) >= 40:
                break
        query = urllib.parse.urlencode(query_pairs, doseq=True)
        path = "/".join(map(_clean_path_segment, (parts.path or "/").split("/")))
        if any(ord(ch) < 32 for ch in path):
            return ""
        return urllib.parse.urlunsplit((parts.scheme.lower(), host, path, query, ""))
    except (TypeError, ValueError):
        return ""


def _history_text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    # 짝이 깨진 이모지 조각은 UTF-8 로 쓸 수 없어 목록 전체의 저장을 막는다.
    value = value.encode("utf-8", "replace").decode("utf-8")
    return value.replace("\x00", "").strip()[:limit]


HISTORY_TIME_MAX = 1e11          # 서기 5138년. 이보다 큰 시각은 깨진 값이다


def _history_number(value: object, default: float = 0.0,
                    maximum: float = HISTORY_TIME_MAX) -> float:
    """무한대·숫자 아님·음수·너무 큰 값은 default 로 바꾼다."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    # 비교를 먼저 한다. 아주 큰 정수는 float 로 바꾸는 것만으로 예외가 난다.
    return float(value) if 0 <= value <= maximum else default


def _history_int(value: object, maximum: int) -> int:
    return int(_history_number(value, 0, maximum))


def _json_int(text: str) -> int | float:
    """아주 긴 정수는 int() 가 거부해 파일 전체를 못 읽게 된다. 그런 값은 실수로 읽어 뒤에서 거른다."""
    return int(text) if len(text) < 400 else float(text)


class DownloadHistory:
    """다운로드 목록의 검증·정제·atomic 저장을 담당한다.

    파일에는 절대 URL 토큰, 쿠키, 썸네일 data URI를 넣지 않는다. 썸네일은
    작은 바이너리 파일로 두고 JSON에는 파일 이름만 둔다. 설정 클래스와 분리해
    목록 파일이 커져도 앱 설정 저장 경로와 실패가 섞이지 않게 한다.
    """

    _THUMB_RE = re.compile(r"^d[a-f0-9-]{16,64}\.(?:jpg|jpeg|png|webp)$", re.IGNORECASE)
    _THUMB_MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
    _locks_guard = threading.Lock()
    _path_locks: dict[str, threading.RLock] = {}

    class _Store:
        def __init__(self, path: Path, lock: threading.RLock):
            self.path = path
            self._write_lock = lock

        def load(self) -> dict:
            with self._write_lock:
                try:
                    with open(self.path, encoding="utf-8") as f:
                        data = json.load(f, parse_int=_json_int)
                    return data if isinstance(data, dict) else {}
                except FileNotFoundError:
                    return {}
                except (OSError, ValueError, RecursionError):
                    log.warning("download history could not be read", exc_info=True)
                    return {}

        def save(self, data: dict) -> bool:
            tmp: Path | None = None
            with self._write_lock:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    fd, raw_tmp = tempfile.mkstemp(
                        prefix=self.path.name + ".", suffix=".tmp",
                        dir=str(self.path.parent), text=True,
                    )
                    tmp = Path(raw_tmp)
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        json.dump(dict(data), f, ensure_ascii=False, indent=2)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, self.path)
                    tmp = None
                    return True
                except (OSError, TypeError, ValueError):
                    log.exception("download history save failed")
                    return False
                finally:
                    if tmp is not None:
                        with contextlib.suppress(OSError):
                            tmp.unlink()

    def __init__(self, path: Path | None = None, thumbs: Path | None = None):
        path = path or history_path()
        key = os.path.normcase(os.path.abspath(str(path)))
        with self._locks_guard:
            lock = self._path_locks.setdefault(key, threading.RLock())
        self.store = self._Store(path, lock)
        self.thumb_dir = thumbs or history_thumb_dir()
        self.needs_rewrite = False       # 읽은 파일에 걸러 낸 값이 남아 있어 다시 써야 하는지

    @staticmethod
    def _bool(value: object) -> bool:
        return value is True

    def _clean_item(self, raw: object, restore: bool = False) -> dict | None:
        if not isinstance(raw, dict):
            return None
        job_id = raw.get("id")
        if not (isinstance(job_id, str) and JOB_ID_RE.fullmatch(job_id)):
            return None
        url = sanitize_url_for_history(raw.get("url"))
        if not url:
            return None
        status = _history_text(raw.get("status"), 30)
        if status not in HISTORY_STATUSES:
            status = "error"
        if restore and status in HISTORY_ACTIVE_STATUSES:
            status = "interrupted"
        files: list[str] = []
        seen_files: set[str] = set()
        raw_files = raw.get("files")
        if isinstance(raw_files, list):
            for value in raw_files[:100]:
                if not isinstance(value, str) or "\x00" in value or len(value) > 4096:
                    continue
                cleaned = value.strip()
                key = os.path.normcase(os.path.abspath(cleaned)) if cleaned else ""
                if cleaned and key not in seen_files:
                    seen_files.add(key)
                    files.append(cleaned)
        path = _history_text(raw.get("path"), 4096)
        save_root = _history_text(raw.get("save_root"), 4096)
        if path and path not in files:
            files.insert(0, path)
        thumb_file = _history_text(raw.get("thumb_file"), 120)
        if not self._THUMB_RE.fullmatch(thumb_file):
            thumb_file = ""
        item = {
            "id": job_id,
            "url": url,
            "title": _history_text(raw.get("title"), 500),
            "sub": _history_text(raw.get("sub"), 200),
            "quality": _history_text(raw.get("quality"), 120),
            "fmt": _history_text(raw.get("fmt"), 120),
            "is_audio": self._bool(raw.get("is_audio")),
            "download_playlist": self._bool(raw.get("download_playlist")),
            "status": status,
            "status_text": _history_text(raw.get("status_text"), 500),
            "error_kind": _history_text(raw.get("error_kind"), 80),
            "path": path,
            "save_root": save_root,
            "files": files,
            "file": _history_text(raw.get("file"), 300).replace("/", "").replace("\\", ""),
            "size_bytes": _history_int(raw.get("size_bytes"), 10 ** 15),
            "width": _history_int(raw.get("width"), 20000),
            "height": _history_int(raw.get("height"), 20000),
            "warn": self._bool(raw.get("warn")),
            **{key: self._bool(raw.get(key)) for key in HISTORY_FLAGS},
            "thumb_file": thumb_file,
            "created_at": _history_number(raw.get("created_at"), time.time()),
            "finished_at": _history_number(raw.get("finished_at"), 0.0),
            "recovery_dir": _history_text(raw.get("recovery_dir"), 4096),
        }
        return item

    def load(self) -> tuple[dict[str, dict], list[str]]:
        data = self.store.load()
        raw_items = data.get("items")
        if not isinstance(raw_items, list):
            return {}, []
        self.needs_rewrite = False
        items: dict[str, dict] = {}
        order: list[str] = []
        for raw in raw_items:
            if len(order) >= MAX_HISTORY_ITEMS:
                break
            try:
                item = self._clean_item(raw, restore=True)
            except Exception:                # 나쁜 항목 하나 때문에 나머지를 잃지 않는다
                log.warning("a damaged history item was skipped", exc_info=True)
                item = None
            self.needs_rewrite |= item != raw
            if item is None or item["id"] in items:
                continue
            items[item["id"]] = item
            order.append(item["id"])
        return items, order

    def save(self, items: dict[str, dict], order: list[str]) -> bool:
        serialized = []
        seen: set[str] = set()
        for job_id in order[:MAX_HISTORY_ITEMS]:
            item = items.get(job_id)
            if item is None or job_id in seen:
                continue
            cleaned = self._clean_item(item)
            if cleaned is None:
                continue
            seen.add(job_id)
            serialized.append(cleaned)
        return self.store.save({"schema_version": HISTORY_SCHEMA_VERSION, "items": serialized})

    def save_thumbnail(self, job_id: str, thumbnail: object) -> str:
        if not JOB_ID_RE.fullmatch(job_id) or not isinstance(thumbnail, str):
            return ""
        match = re.fullmatch(r"data:image/(jpeg|jpg|png|webp);base64,([A-Za-z0-9+/=\s]+)", thumbnail[:3_000_000])
        if not match:
            return ""
        try:
            raw = base64.b64decode(re.sub(r"\s+", "", match.group(2)), validate=True)
        except (ValueError, TypeError):
            return ""
        if not raw or len(raw) > HISTORY_THUMB_MAX_BYTES:
            return ""
        ext = "jpg" if match.group(1) == "jpeg" else match.group(1)
        filename = f"{job_id}.{ext}"
        target = self.thumb_dir / filename
        tmp: Path | None = None
        try:
            self.thumb_dir.mkdir(parents=True, exist_ok=True)
            fd, raw_tmp = tempfile.mkstemp(prefix=filename + ".", suffix=".tmp", dir=str(self.thumb_dir))
            tmp = Path(raw_tmp)
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
            tmp = None
            return filename
        except OSError:
            log.info("history thumbnail save failed", exc_info=True)
            return ""
        finally:
            if tmp is not None:
                with contextlib.suppress(OSError):
                    tmp.unlink()

    def thumbnail_data_uri(self, thumb_file: object) -> str:
        if not isinstance(thumb_file, str) or not self._THUMB_RE.fullmatch(thumb_file):
            return ""
        target = self.thumb_dir / thumb_file
        try:
            resolved_dir = self.thumb_dir.resolve(strict=False)
            resolved = target.resolve(strict=True)
            if resolved.parent != resolved_dir or not target.is_file():
                return ""
            if target.stat().st_size > HISTORY_THUMB_MAX_BYTES:
                return ""
            raw = target.read_bytes()
        except (OSError, ValueError):
            return ""
        ext = target.suffix.lower().lstrip(".")
        mime = self._THUMB_MIME.get(ext, "image/jpeg")
        return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"

    def delete_thumbnail(self, thumb_file: object) -> None:
        if not isinstance(thumb_file, str) or not self._THUMB_RE.fullmatch(thumb_file):
            return
        try:
            target = self.thumb_dir / thumb_file
            if target.resolve(strict=False).parent == self.thumb_dir.resolve(strict=False):
                target.unlink(missing_ok=True)
        except OSError:
            pass


def history_sub_badge(quality: str, fmt: str) -> str:
    if "음성만" in quality:
        return "MP3 음성만"
    container = fmt.split()[0] if fmt else "MP4"
    height = quality.split(" ")[0] if quality else ""
    return f"{container} · {height}".strip(" ·")


def actual_sub_badge(sub: str, files: list[str]) -> str:
    """고른 형식과 다른 형식으로 저장됐으면 형식 이름을 실제 파일에 맞춘다. 'MP4 · 1080p' → 'WEBM · 1080p'"""
    chosen, mark, rest = sub.partition(" ")
    kinds = sorted({Path(p).suffix.lstrip(".").upper() for p in files} - {""})
    return sub if not chosen or not kinds or kinds == [chosen] else "/".join(kinds) + mark + rest


def format_bytes(size: int | float) -> str:
    size = max(0.0, float(size or 0))
    if size >= 1024 ** 3:
        return f"{size / 1024 ** 3:.1f} GB"
    if size >= 1024 ** 2:
        return f"{size / 1024 ** 2:.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{int(size)} B"


# ============================================================
#  UI (pywebview) — 디자인 HTML 을 렌더하고 백엔드에 연결
# ============================================================

def _ui_html_path() -> str:
    """web_ui/index.html 경로 (소스 실행 / PyInstaller onefile 번들 모두 대응)."""
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    else:
        base = Path(__file__).parent
    return str(base / "web_ui" / "index.html")


def read_clipboard_text() -> str:
    """Windows 클립보드의 텍스트를 ctypes 로 읽는다 (의존성 없음). 실패 시 ''."""
    if os.name != "nt":
        return ""
    import ctypes
    CF_UNICODETEXT = 13
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    u32.GetClipboardData.restype = ctypes.c_void_p
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    if not u32.OpenClipboard(0):
        return ""
    try:
        if not u32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        handle = u32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = k32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.c_wchar_p(ptr).value or ""
        finally:
            k32.GlobalUnlock(handle)
    except Exception:
        return ""
    finally:
        u32.CloseClipboard()


class _PublisherRedirectHandler(_PublicRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        absolute = urllib.parse.urljoin(req.full_url, newurl)
        _require_trusted_https_url(absolute, TRUSTED_UPDATE_HOSTS | frozenset({"raw.githubusercontent.com"}), "전자서명 업데이트 리디렉션")
        return super().redirect_request(req, fp, code, msg, headers, absolute)


def _publisher_open(url: str):
    hosts = TRUSTED_UPDATE_HOSTS | frozenset({"raw.githubusercontent.com"})
    _require_trusted_https_url(url, hosts, "전자서명 업데이트 주소")
    request = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
    validate_public_http_url(url)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _PinnedHTTPSHandler(), _PublisherRedirectHandler())
    response = opener.open(request, timeout=20)
    try:
        _require_trusted_response_url(response, url, hosts, "전자서명 업데이트 리디렉션")
    except Exception:
        response.close()
        raise
    return response


class _PyPIRedirectHandler(_PublicRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        absolute = urllib.parse.urljoin(req.full_url, newurl)
        _require_trusted_https_url(absolute, PYPI_TRUSTED_HOSTS, "엔진 다운로드 리디렉션")
        return super().redirect_request(req, fp, code, msg, headers, absolute)


def _pypi_open(url: str):
    """PyPI API/파일만 프록시 없이 pinned TLS로 연다."""
    _require_trusted_https_url(url, PYPI_TRUSTED_HOSTS, "엔진 다운로드 주소")
    request = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
    validate_public_http_url(url)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _PinnedHTTPSHandler(), _PyPIRedirectHandler())
    response = opener.open(request, timeout=ENGINE_NET_TIMEOUT)
    try:
        _require_trusted_response_url(response, url, PYPI_TRUSTED_HOSTS, "엔진 다운로드 리디렉션")
    except Exception:
        response.close()
        raise
    return response


def _engine_update_open(url: str):
    """엔진 manifest는 GitHub 채널에서, wheel/metadata는 PyPI에서만 연다."""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError as exc:
        raise RuntimeError("엔진 주소가 올바르지 않습니다") from exc
    if host == "raw.githubusercontent.com":
        return _publisher_open(url)
    if host in PYPI_TRUSTED_HOSTS:
        return _pypi_open(url)
    raise RuntimeError("엔진 주소의 출처를 신뢰할 수 없습니다")


def _reveal_in_explorer(path: Path) -> bool:
    """Windows 탐색기를 열어 지정한 파일을 선택 상태로 표시한다."""
    if sys.platform != "win32":
        return False
    try:
        ole32 = ctypes.windll.ole32
        shell32 = ctypes.windll.shell32
        ole32.CoInitialize.argtypes = [ctypes.c_void_p]
        ole32.CoInitialize.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        shell32.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
        shell32.ILCreateFromPathW.restype = ctypes.c_void_p
        shell32.SHOpenFolderAndSelectItems.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_ulong,
        ]
        shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
        shell32.ILFree.argtypes = [ctypes.c_void_p]
        shell32.ILFree.restype = None

        hr_co = int(ole32.CoInitialize(None))
        need_uninit = hr_co in (0, 1)
        try:
            pidl = shell32.ILCreateFromPathW(os.path.normpath(str(path)))
            if not pidl:
                return False
            try:
                hr = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
                return int(hr) >= 0
            finally:
                shell32.ILFree(pidl)
        finally:
            if need_uninit:
                with contextlib.suppress(Exception):
                    ole32.CoUninitialize()
    except Exception:
        return False


def fit_window_bounds(saved: object, areas: list[tuple[int, int, int, int]],
                      minimum: tuple[int, int]) -> tuple[int, int, int, int] | None:
    """저장한 창 (x, y, 너비, 높이)을 지금 모니터에 맞춘다. 제목줄을 잡을 수 없으면 None."""
    if (not isinstance(saved, (list, tuple)) or len(saved) != 4
            or any(isinstance(v, bool) or not isinstance(v, int) or abs(v) > 100_000 for v in saved)):
        return None
    x, y, width, height = saved
    for left, top, area_width, area_height in areas:
        if (min(x + width, left + area_width) - max(x, left) >= 200
                and top <= y <= top + area_height - 40):
            return (x, y, max(minimum[0], min(width, area_width)),
                    max(minimum[1], min(height, area_height)))
    return None


_SHOW_EVENT = "Local\\SsakSsakKimchiDownloader.Show"


def ask_running_app_to_show() -> bool:
    """사용자가 또 켰을 때 먼저 켠 창을 앞으로 부른다.

    윈도우는 사용자가 방금 직접 켠 프로그램에만 앞으로 나올 권한을 준다. 자동으로 켜진 경우에는
    권한을 넘길 수 없어 여기서 끝나고, 쓰던 창을 가리지 않는다."""
    if os.name != "nt":
        return False
    import ctypes
    kernel, user = ctypes.WinDLL("kernel32"), ctypes.WinDLL("user32")
    kernel.OpenEventW.restype = ctypes.c_void_p
    if not user.AllowSetForegroundWindow(-1):                    # ASFW_ANY
        return False
    event = kernel.OpenEventW(2, False, _SHOW_EVENT)             # EVENT_MODIFY_STATE
    if not event:
        return False
    try:
        return bool(kernel.SetEvent(ctypes.c_void_p(event)))
    finally:
        kernel.CloseHandle(ctypes.c_void_p(event))


def watch_show_requests(show: Callable[[], None]) -> None:
    """두 번째 실행이 보낸 요청을 기다린다(앱이 꺼질 때까지 도는 daemon 스레드)."""
    if os.name != "nt":
        return
    import ctypes
    kernel = ctypes.WinDLL("kernel32")
    kernel.CreateEventW.restype = ctypes.c_void_p
    event = kernel.CreateEventW(None, False, False, _SHOW_EVENT)
    if not event:
        return

    def wait() -> None:
        while kernel.WaitForSingleObject(ctypes.c_void_p(event), 0xFFFFFFFF) == 0:
            try:
                show()
            except Exception:
                log.warning("could not bring the window forward", exc_info=True)

    threading.Thread(target=wait, name="show-requests", daemon=True).start()


class Api:
    """JS(window.pywebview.api)에서 호출하는 백엔드. 모든 사이드이펙트는 여기 격리."""

    # FFmpeg 설치 상태. _ffmpeg_status 는 화면의 ffmpegStatus(문구, 준비됨, 다시 받기 표시) 인자다.
    _ffmpeg_installing = False
    _ffmpeg_tried_at = float("-inf")
    _ffmpeg_status: tuple[str, bool, bool] = ("필요한 파일 준비 중…", False, False)
    _history_unsaved = False         # 화면의 목록이 파일에 저장되지 않은 상태인지
    _FFMPEG_RETRY_SECONDS = 60.0     # 다운로드를 시작할 때 자동으로 다시 받는 최소 간격

    def __init__(self) -> None:
        # ⚠ pywebview 가 js_api 객체의 '언더스코어 아닌' 속성을 재귀적으로 탐색하다
        #   커스텀 객체(window/서비스)로 파고들어 무한재귀/COM 오류를 내고 브리지가
        #   안 붙는다. 그래서 메서드가 아닌 내부 상태는 전부 '_' 접두사로 둬서
        #   pywebview 가 건너뛰게 한다. (JS 에 노출할 것은 메서드뿐.)
        self._window = None
        self._publisher = publisher_update.PublisherUpdater(APP_VERSION, app_update_dir()/"publisher", _publisher_open)
        self._engine_updater = SignedEngineUpdater(yt_dlp.version.__version__, _engine_update_open)
        self._engine_refreshing = False
        self._stop_updates = threading.Event()
        self._settings = Settings()
        self._cfg = self._settings.load()
        self._analyzer = VideoAnalyzer()
        self._installer = FfmpegInstaller()
        self._updater = UpdateChecker()
        self._app_updater = AppUpdater()
        # 업데이트 체크 결과. 팝업·배너의 '지금 업데이트' 가 이걸 보고 설치본을 받는다.
        self._pending_publisher_release: publisher_update.VerifiedRelease | None = None
        self._pending_update: UpdateDecision | None = None
        self._updating = False
        self._ui_ready = threading.Event()
        self._ffmpeg_dir = find_ffmpeg()
        # 분석 결과와 쿠키 사용 여부·감지 최대 화질은 URL별 단기 컨텍스트로 묶는다. 전역 한 칸을
        # 공유하면 동시 분석 A의 쿠키 상태가 다운로드 B에 섞일 수 있다.
        self._analysis_contexts: dict[str, tuple[float, str, str | None, int | None]] = {}
        self._history_store = DownloadHistory()
        self._history_items, self._history_order = self._history_store.load()
        self._files: dict[str, str] = {}              # job_id → 대표 최종 파일 경로
        self._job_files: dict[str, list[str]] = {}    # job_id → 완료한 최종 파일들
        self._job_dims: dict[str, list[tuple[int, int]]] = {}
        self._job_roots: dict[str, str] = {}          # job_id → 해당 작업 저장 root
        self._active: dict[str, Downloader] = {}      # 동시 진행 중 (job_id → Downloader)
        self._queued: deque[tuple[str, Downloader, DownloadConfig, str]] = deque()
        self._workers: dict[str, threading.Thread] = {}
        self._background_threads: set[threading.Thread] = set()
        self._state_lock = threading.RLock()
        self._analysis_condition = threading.Condition(self._state_lock)
        self._analysis_active = 0
        self._analysis_slots = threading.BoundedSemaphore(2)
        self._analysis_cancels: dict[str, threading.Event] = {}   # 요청 id → 취소 신호
        self._closing = False
        self._shutdown_complete = threading.Event()
        self._cfg["cookie_opt_in"] = self._cfg.get("cookie_opt_in") is True
        self._maxed = False
        self._window_state: dict | None = None        # 닫을 때의 창 위치 (UI 스레드가 채운다)
        self._cover = None                            # 화면이 준비될 때까지 덮어 두는 그림
        self._restore_history_runtime()
        if self._history_store.needs_rewrite:         # 예전 판이 남긴 비밀 값·깨진 값을 파일에서도 지운다
            with self._state_lock:
                self._save_history_locked()
        temp_cleanup_cutoff = time.time_ns()
        self._start_background(
            "download-temp-cleanup", self._cleanup_orphan_workdirs, temp_cleanup_cutoff)

    def _set_window(self, w) -> None:
        """내부 초기화용. '_' 메서드는 pywebview JS API에 노출되지 않는다."""
        self._window = w

    # ---------------- 내부 헬퍼 ----------------

    def _js(self, code: str) -> None:
        with self._state_lock:
            if self._closing:
                return
            w = self._window
        if w is None:
            return
        try:
            w.evaluate_js(code)
        except Exception:
            pass

    def _js_call(self, function_name: str, *args) -> None:
        """고정 함수명과 JSON 인자로만 Python→JavaScript 호출을 구성한다.

        값이 JavaScript 소스 코드나 문자열 구분자로 해석되지 않도록 job id를
        포함한 모든 동적 값을 json.dumps로 직렬화한다.
        """
        if not re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", function_name):
            raise ValueError("unsafe JavaScript function name")
        encoded = ",".join(json.dumps(arg, ensure_ascii=True) for arg in args)
        self._js(f"{function_name}({encoded})")

    @staticmethod
    def _valid_job_id(job_id: object) -> bool:
        return isinstance(job_id, str) and JOB_ID_RE.fullmatch(job_id) is not None

    @staticmethod
    def _valid_choice(value: object, allowed: list[tuple[str, object]]) -> bool:
        return isinstance(value, str) and value in {label for label, _ in allowed}

    @staticmethod
    def _default_dir() -> str:
        return str(Path.home() / "Downloads" / "싹싹김치 다운로드")

    def _save_short(self) -> str:
        with self._state_lock:
            full = str(self._cfg.get("save_dir", self._default_dir()))
        parts = [p for p in re.split(r"[\\/]", full) if p]
        return "…\\" + "\\".join(parts[-2:]) if len(parts) > 2 else full

    def _update_settings(self, **patch) -> bool:
        """candidate를 먼저 저장하고 성공한 경우에만 메모리 상태를 commit한다."""
        with self._state_lock:
            candidate = dict(self._cfg)
            candidate.update(patch)
            if not self._settings.save(candidate):
                return False
            self._cfg = candidate
            return True

    def _cookie_opted_in(self) -> bool:
        with self._state_lock:
            return self._cfg.get("cookie_opt_in") is True

    def _cleanup_orphan_workdirs(self, cutoff_ns: int) -> None:
        """이전 실행이 남긴 고아 다운로드 작업 폴더를 시작 직후 정리한다."""
        if other_app_running():                 # 다른 창이 받는 중인 폴더일 수 있다
            return
        with self._state_lock:
            roots = {str(self._cfg.get("save_dir", self._default_dir()))}
            for item in self._history_items.values():
                raw = item.get("save_root")
                if isinstance(raw, str) and raw:
                    roots.add(raw)
        try:
            removed = cleanup_download_workdirs(sorted(roots), cutoff_ns)
            if removed:
                log.info("removed %d stale download work folders", removed)
        except Exception:
            # 정리 실패가 앱 시작을 막아서는 안 된다.
            log.warning("download work folder cleanup failed", exc_info=True)

    # ---------------- 다운로드 목록 영속화 ----------------

    def _restore_history_runtime(self) -> None:
        """저장된 목록의 파일 경로와 저장 root 매핑을 함께 복원한다.

        목록만 복원하고 _files/_job_roots를 비우면 재생·폴더 열기가 죽은 버튼이 되므로
        둘은 반드시 같은 원자적 복원 단계에서 채운다.
        """
        with self._state_lock:
            for job_id in self._history_order:
                item = self._history_items.get(job_id) or {}
                files = [str(p) for p in item.get("files") or [] if isinstance(p, str)]
                if files:
                    self._job_files[job_id] = files
                    self._files[job_id] = files[0]
                elif item.get("path"):
                    self._job_files[job_id] = [item["path"]]
                    self._files[job_id] = item["path"]
                if item.get("save_root"):
                    self._job_roots[job_id] = item["save_root"]
                width = int(item.get("width") or 0)
                height = int(item.get("height") or 0)
                if width and height:
                    self._job_dims[job_id] = [(width, height)]

    def _save_history_locked(self) -> bool:
        """_state_lock 보유 상태에서 목록을 atomic하게 저장하고, 막혔거나 풀렸으면 화면에 알린다."""
        ok = self._history_store.save(self._history_items, self._history_order)
        if not ok:
            log.warning("download history could not be saved")
        if self._history_unsaved == ok:
            self._history_unsaved = not ok
            with contextlib.suppress(RuntimeError):
                self._start_background(
                    "history-notice", self._js_call, "historyUnsaved", not ok)
        return ok

    def save_history(self) -> dict:
        """'목록을 저장하지 못하고 있습니다' 줄의 다시 시도."""
        with self._state_lock:
            return {"ok": self._save_history_locked()}

    def _upsert_history_start_locked(self, job_id: str, url: str, title: str,
                                     quality: str, fmt: str, download_playlist: bool,
                                     save_root: str, thumb_file: str, status: str) -> None:
        existing = self._history_items.get(job_id)
        item = {
            "id": job_id,
            "url": sanitize_url_for_history(url),
            "title": _history_text(title, 500),
            "sub": history_sub_badge(quality, fmt),
            "quality": quality,
            "fmt": fmt,
            "is_audio": "음성만" in quality,
            "download_playlist": download_playlist is True,
            "status": status if status in HISTORY_ACTIVE_STATUSES else "downloading",
            "status_text": "대기 중" if status == "queued" else "다운로드 준비 중",
            "error_kind": "",
            "path": "",
            "save_root": save_root,
            "files": [],
            "file": "",
            "size_bytes": 0,
            "width": 0,
            "height": 0,
            "warn": False,
            "thumb_file": thumb_file,
            "created_at": (existing or {}).get("created_at") or time.time(),
            "finished_at": 0,
            "recovery_dir": "",
        }
        self._history_items[job_id] = item
        if job_id in self._history_order:
            self._history_order.remove(job_id)
        self._history_order.insert(0, job_id)
        evicted_ids = self._history_order[MAX_HISTORY_ITEMS:]
        del self._history_order[MAX_HISTORY_ITEMS:]
        evicted_thumbs = []
        for evicted_id in evicted_ids:
            evicted = self._history_items.pop(evicted_id, None)
            if evicted is not None:
                evicted_thumbs.append(evicted.get("thumb_file"))
        if self._save_history_locked():        # 저장되지 않은 목록은 다시 켜면 그 그림을 또 찾는다
            for thumb in evicted_thumbs:
                self._history_store.delete_thumbnail(thumb)

    def _record_history_files_locked(self, job_id: str) -> None:
        item = self._history_items.get(job_id)
        if item is None:
            return
        files = list(self._job_files.get(job_id) or [])
        item["files"] = files
        item["path"] = files[0] if files else ""
        item["save_root"] = self._job_roots.get(job_id) or item.get("save_root", "")
        item["file"] = Path(files[0]).name if files else ""
        size = 0
        for raw in files:
            with contextlib.suppress(OSError):
                size += os.path.getsize(raw)
        item["size_bytes"] = size
        dims = (self._job_dims.get(job_id) or [(0, 0)])[0]
        item["width"], item["height"] = int(dims[0] or 0), int(dims[1] or 0)
        self._save_history_locked()

    def _finish_history_locked(self, job_id: str, status: str, status_text: str = "",
                               error_kind: str = "", warn: bool = False) -> None:
        item = self._history_items.get(job_id)
        if item is None:
            return
        item["status"] = status if status in HISTORY_STATUSES else "error"
        item["status_text"] = _history_text(status_text, 500)
        item["error_kind"] = _history_text(error_kind, 80)
        item["warn"] = warn is True
        item["finished_at"] = time.time()
        self._record_history_files_locked(job_id)

    def _remove_history_locked(self, job_id: str) -> bool:
        """항목을 지운 목록이 저장됐을 때만 True. 저장하지 못하면 목록을 그대로 둔다."""
        if job_id not in self._history_items:
            return True
        items = {key: item for key, item in self._history_items.items() if key != job_id}
        order = [key for key in self._history_order if key != job_id]
        if not self._history_store.save(items, order):
            return False
        removed = self._history_items[job_id]
        self._history_items, self._history_order = items, order
        if self._history_unsaved:                # 밀려 있던 변경까지 함께 저장됐다
            self._save_history_locked()
        self._history_store.delete_thumbnail(removed.get("thumb_file"))
        return True

    def _public_history_item(self, item: dict) -> dict:
        path = str(item.get("path") or "")
        files = [str(p) for p in item.get("files") or [] if isinstance(p, str)]
        width = int(item.get("width") or 0)
        height = int(item.get("height") or 0)
        size_bytes = int(item.get("size_bytes") or 0)
        status = str(item.get("status") or "error")
        candidates = files or ([path] if path else [])
        file_exists = any(Path(p).is_file() for p in candidates)
        kept = recovery_folder(item.get("recovery_dir")) if status != "done" else None
        return {
            "id": item.get("id"),
            "url": item.get("url", ""),
            "title": item.get("title", ""),
            "sub": item.get("sub", ""),
            "quality": item.get("quality", ""),
            "fmt": item.get("fmt", ""),
            "isAudio": item.get("is_audio") is True,
            "downloadPlaylist": item.get("download_playlist") is True,
            "status": status,
            "statusText": item.get("status_text", ""),
            "errorKind": item.get("error_kind", ""),
            "thumb": self._history_store.thumbnail_data_uri(item.get("thumb_file")),
            "file": item.get("file", ""),
            "files": [Path(p).name for p in files],
            "fileCount": len(files),
            "sizeBytes": size_bytes,
            "size": format_bytes(size_bytes) if size_bytes else "",
            "res": f"{width}×{height}" if width and height else "",
            "warn": item.get("warn") is True,
            **{key: item.get(key) is True for key in HISTORY_FLAGS},
            "pct": 100 if status == "done" else 0,
            "fileExists": file_exists,
            "recovery": str(kept) if kept else "",       # 저장하지 못한 완성본이 있는 폴더
        }

    # ---------------- 업데이트 알림 설정 ----------------

    @staticmethod
    def _clean_snooze_until(value: object, now: float | None = None) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        now = time.time() if now is None else now
        if not now < value <= HISTORY_TIME_MAX:
            return None
        number = float(value)
        if number - now > _UPDATE_MAX_SNOOZE_HORIZON_SECONDS:
            return None
        return number

    def _update_alert_prefs(self) -> dict:
        with self._state_lock:
            raw = self._cfg.get("update_alerts")
        if not isinstance(raw, dict):
            raw = {}
        skipped = raw.get("skipped_version")
        if not isinstance(skipped, str) or len(skipped) > 64:
            skipped = None
        return {
            "auto_check_enabled": raw.get("auto_check_enabled") is not False,
            "snooze_until": self._clean_snooze_until(raw.get("snooze_until")),
            "skipped_version": skipped,
        }

    def _update_alert_suppressed(self, latest_version: str) -> bool:
        prefs = self._update_alert_prefs()
        return (prefs["snooze_until"] is not None
                or (prefs["skipped_version"] is not None and prefs["skipped_version"] == latest_version))

    def _write_update_alert_pref(self, **patch) -> bool:
        with self._state_lock:
            raw = self._cfg.get("update_alerts")
            current = dict(raw) if isinstance(raw, dict) else {}
            current.update(patch)
        return self._update_settings(update_alerts=current)

    def _start_background(self, name: str, target: Callable, *args) -> bool:
        """종료 시 join할 수 있도록 daemon 작업을 공통 registry에 등록한다."""
        def runner() -> None:
            try:
                target(*args)
            finally:
                with self._state_lock:
                    self._background_threads.discard(threading.current_thread())

        thread = threading.Thread(target=runner, name=name, daemon=True)
        with self._state_lock:
            if self._closing:
                return False
            self._background_threads.add(thread)
            try:
                thread.start()
            except RuntimeError:
                self._background_threads.discard(thread)
                raise
        return True

    def _launch_worker_locked(self, job_id: str, dl: Downloader,
                              cfg: DownloadConfig, root_str: str) -> None:
        """_state_lock 보유 상태에서 다운로드 워커 스레드를 시작한다."""
        cfg.ffmpeg_dir = self._ffmpeg_dir       # 대기하는 동안 설치가 끝났을 수 있다
        worker = threading.Thread(
            target=self._run_download_worker, args=(job_id, dl, cfg),
            name=f"download-{job_id}", daemon=True)
        self._active[job_id] = dl
        self._workers[job_id] = worker
        self._job_roots[job_id] = root_str
        try:
            worker.start()
        except RuntimeError:
            self._active.pop(job_id, None)
            self._workers.pop(job_id, None)
            self._job_roots.pop(job_id, None)
            raise

    def _drain_queue_locked(self) -> None:
        """_state_lock 보유 상태에서 빈 슬롯만큼 대기열 작업을 시작한다."""
        while (not self._closing and not self._updating
               and len(self._active) < MAX_ACTIVE_DOWNLOADS and self._queued):
            next_id, next_dl, next_cfg, next_root = self._queued.popleft()
            if next_dl._cancel_event.is_set():
                if next_id not in self._files:
                    self._job_roots.pop(next_id, None)
                continue
            try:
                self._launch_worker_locked(next_id, next_dl, next_cfg, next_root)
                item = self._history_items.get(next_id)
                if item is not None:
                    item["status"] = "downloading"
                    item["status_text"] = "다운로드 준비 중"
                    self._save_history_locked()
                log.info("queued download start id=%s url=%s (active=%d, queued=%d)",
                         next_id, safe_url_for_log(next_cfg.url),
                         len(self._active), len(self._queued))
            except RuntimeError as e:
                log.exception("queued download worker start failed")
                self._finish_history_locked(
                    next_id, "error", f"다운로드 작업을 시작하지 못했습니다: {e}", "unknown")
                self._js_call("dlError", next_id,
                              f"다운로드 작업을 시작하지 못했습니다: {e}")

    def _run_download_worker(self, job_id: str, dl: Downloader,
                             cfg: DownloadConfig) -> None:
        try:
            dl.run(cfg)
        finally:
            with self._state_lock:
                self._active.pop(job_id, None)
                self._workers.pop(job_id, None)
                if job_id not in self._files:
                    self._job_roots.pop(job_id, None)
                self._drain_queue_locked()
                no_active = not self._active and not self._queued
            if no_active:
                self._js("setBusy(false)")
            self._remove_legacy_ffmpeg()

    def _safe_job_file(self, job_id: str) -> Path | None:
        with self._state_lock:
            candidates = []
            primary = self._files.get(job_id)
            if primary:
                candidates.append(primary)
            candidates.extend(getattr(self, "_job_files", {}).get(job_id) or [])
            raw_root = self._job_roots.get(job_id)
        if not candidates or not raw_root:
            return None
        seen: set[str] = set()
        for raw_path in candidates:
            try:
                key = os.path.normcase(os.path.abspath(raw_path))
                if key in seen:
                    continue
                seen.add(key)
                original = Path(raw_path)
                if original.is_symlink():
                    continue
                path = original.resolve(strict=True)
                root = Path(raw_root).resolve(strict=True)
                path.relative_to(root)
                if path.is_file() and path.suffix.lower() in MEDIA_EXTENSIONS:
                    return path
            except (OSError, ValueError):
                continue
        return None

    def _shutdown(self, timeout: float = SHUTDOWN_TIMEOUT_SECONDS) -> None:
        """신규 작업을 닫고 다운로드를 취소한 뒤 bounded join한다 (idempotent)."""
        with self._state_lock:
            if self._shutdown_complete.is_set():
                return
            if self._closing:
                already_closing = True
            else:
                self._closing = True
                self._stop_updates.set()
                self._ui_ready.set()
                already_closing = False
                queued = list(self._queued)
                self._queued.clear()
                interrupted_ids = [qid for qid, _qdl, _qcfg, _qroot in queued]
                interrupted_ids.extend(self._active.keys())
                changed = False
                for interrupted_id in interrupted_ids:
                    item = self._history_items.get(interrupted_id)
                    if item is not None and item.get("status") in HISTORY_ACTIVE_STATUSES:
                        item["status"] = "interrupted"
                        item["status_text"] = "앱이 종료되어 중단되었습니다"
                        item["finished_at"] = time.time()
                        changed = True
                if changed or self._history_unsaved:
                    self._save_history_locked()
                for qid, _qdl, _qcfg, _qroot in queued:
                    if qid not in self._files:
                        self._job_roots.pop(qid, None)
                active = list(self._active.items())
                workers = dict(self._workers)
                background = list(self._background_threads)
        if already_closing:
            self._shutdown_complete.wait(timeout=max(0.0, timeout))
            return

        for _qid, qdl, _qcfg, _qroot in queued:
            qdl.cancel()
        for _, dl in active:
            # 종료 중에는 부분/완성 산출물을 지우지 않아 재실행 전 수동 복구가 가능하다.
            dl._preserve_tmpdir = True
            dl.cancel()
        self._installer.cancel()
        deadline = time.monotonic() + max(0.0, timeout)
        current = threading.current_thread()
        for thread in [*workers.values(), *background]:
            if thread is current or not thread.is_alive():
                continue
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

        with self._analysis_condition:
            while self._analysis_active and time.monotonic() < deadline:
                self._analysis_condition.wait(timeout=max(0.0, deadline - time.monotonic()))

        alive_ids = [job_id for job_id, thread in workers.items() if thread.is_alive()]
        if alive_ids:
            # 강제 프로세스 종료로 partial 작업이 사라지지 않도록 폴더 보존 플래그.
            for job_id in alive_ids:
                dl = dict(active).get(job_id)
                if dl is not None:
                    dl._preserve_tmpdir = True
            log.warning("shutdown timeout; preserving %d download work folders", len(alive_ids))
        _kill_ytdlp_children()
        POT.stop()
        self._shutdown_complete.set()

    def _qualities_for(self, result: AnalysisResult) -> list[str]:
        if not result.heights:
            return [lbl for lbl, _ in QUALITY_TABLE]
        max_h = max(result.heights)
        return [lbl for lbl, h in QUALITY_TABLE if h is None or h == -1 or h <= max_h]

    def _probe_auto(self, url: str, cancel: threading.Event | None = None,
                    ) -> tuple[AnalysisResult, str | None]:
        try:
            return self._analyzer.probe(url, None, cancel), None
        except Exception as e:
            if _is_set(cancel) or not self._cookie_opted_in() or not looks_like_login_error(str(e)):
                raise
            browser = detect_cookie_browser()
            if not browser:
                raise
            log.info("retrying analysis with explicitly enabled %s cookies", browser)
            return self._analyzer.probe(url, browser, cancel), browser

    def _cancel_signal_locked(self, request_id: str) -> threading.Event:
        """_state_lock 보유 상태에서 요청 id 의 취소 신호를 얻는다. 취소가 분석보다
        먼저 도착해도 잃지 않도록 어느 쪽이 먼저 오든 같은 신호를 쓴다."""
        while len(self._analysis_cancels) >= MAX_ANALYSIS_CONTEXTS:
            self._analysis_cancels.pop(next(iter(self._analysis_cancels)))
        return self._analysis_cancels.setdefault(request_id, threading.Event())

    def _remember_analysis(self, url: str, browser: str | None,
                           max_height: int | None = None) -> str:
        now = time.monotonic()
        token = secrets.token_urlsafe(24)
        with self._state_lock:
            if self._closing:
                return ""
            self._analysis_contexts = {
                key: value for key, value in self._analysis_contexts.items()
                if now - value[0] <= ANALYSIS_TTL_SECONDS
            }
            while len(self._analysis_contexts) >= MAX_ANALYSIS_CONTEXTS:
                oldest = min(self._analysis_contexts,
                             key=lambda key: self._analysis_contexts[key][0])
                self._analysis_contexts.pop(oldest, None)
            self._analysis_contexts[token] = (now, url, browser, max_height)
        return token

    def _consume_analysis(self, token: object,
                          url: str) -> tuple[bool, str | None, int | None]:
        if not isinstance(token, str) or len(token) > 128:
            return False, None, None
        with self._state_lock:
            value = self._analysis_contexts.pop(token, None)
        if value is None:
            return False, None, None
        created, analyzed_url, browser = value[0], value[1], value[2]
        max_height = value[3] if len(value) > 3 else None
        if time.monotonic() - created > ANALYSIS_TTL_SECONDS or analyzed_url != url:
            return False, None, None
        return True, browser, max_height

    # ---------------- JS 호출용 API ----------------

    def get_init(self) -> dict:
        log.info("bridge ready: get_init called")
        self._ui_ready.set()
        with self._state_lock:
            cfg = dict(self._cfg)
            ordered = [dict(self._history_items[job_id])
                       for job_id in self._history_order
                       if job_id in self._history_items]
            update_prefs = self._update_alert_prefs()
        return {
            "app_title": APP_TITLE,
            "maximized": self._maxed,
            "history_unsaved": self._history_unsaved,
            "version": APP_VERSION,
            "ffmpeg_ok": self._ffmpeg_dir is not None,
            "ffmpeg_status": list(self._ffmpeg_status),
            "tos_accepted": cfg.get("tos_accepted") == TOS_VERSION,
            "save_dir": cfg.get("save_dir", self._default_dir()),
            "quality": cfg.get("quality", "1080p (FHD)"),
            "format": cfg.get("format", FORMAT_TABLE[0][0]),
            "cookie_opt_in": cfg.get("cookie_opt_in") is True,
            "smart_mode": cfg.get("smart_mode") is True,
            "update_auto_check": update_prefs["auto_check_enabled"],
            "update_snooze_until": update_prefs["snooze_until"] or 0,
            "update_skipped_version": update_prefs["skipped_version"] or "",
            "engine": signed_engine_status(),
            "history": [self._public_history_item(item) for item in ordered],
            "qualities": [lbl for lbl, _ in QUALITY_TABLE],
            "formats": [lbl for lbl, _ in FORMAT_TABLE],
            "hint": "영상 주소를 복사한 뒤 '링크 붙여넣기'를 누르면 화질·포맷 선택 팝업이 뜹니다.",
        }

    def accept_tos(self) -> None:
        self._update_settings(tos_accepted=TOS_VERSION)

    def set_smart_mode(self, enabled: bool) -> dict:
        if not isinstance(enabled, bool):
            return {"ok": False, "error": "스마트 모드 설정 값이 올바르지 않습니다"}
        if not self._update_settings(smart_mode=enabled):
            return {"ok": False, "error": "설정을 저장하지 못했습니다"}
        return {"ok": True, "enabled": enabled}

    def set_update_auto_check(self, enabled: bool) -> dict:
        if not isinstance(enabled, bool):
            return {"ok": False, "error": "업데이트 확인 설정 값이 올바르지 않습니다"}
        if not self._write_update_alert_pref(auto_check_enabled=enabled):
            return {"ok": False, "error": "설정을 저장하지 못했습니다"}
        return {"ok": True, "enabled": enabled}

    def engine_refresh(self) -> dict:
        """설정/실패 안내에서 사용자가 직접 누르는 수동 엔진 새로 고침."""
        with self._state_lock:
            if self._closing:
                return {"ok": False, "error": "앱을 종료하는 중입니다"}
            if self._engine_refreshing:
                return {"ok": True, "busy": True, "message": "이미 엔진을 새로 고치고 있습니다"}
            self._engine_refreshing = True
        try:
            started = self._start_background("engine-refresh", self._run_engine_refresh)
        except RuntimeError:
            started = False
        if not started:
            with self._state_lock:
                self._engine_refreshing = False
            return {"ok": False, "error": "엔진 새로 고침을 시작하지 못했습니다"}
        return {"ok": True, "started": True}

    def _run_engine_refresh(self) -> None:
        def progress(stage: str, pct: int, message: str) -> None:
            self._js_call("engineUpdate", stage, pct, message, signed_engine_status())

        try:
            result = self._engine_updater.refresh(progress)
        except EngineUpdateError as exc:
            _write_engine_state(last_error_at=time.time())
            self._js_call("engineUpdate", "error", 100, str(exc), signed_engine_status())
        except Exception:
            log.exception("engine refresh worker failed")
            _write_engine_state(last_error_at=time.time())
            self._js_call("engineUpdate", "error", 100,
                          "엔진을 새로 고치지 못했습니다", signed_engine_status())
        else:
            stage = "uptodate" if result.get("state") == "unchanged" else "done"
            self._js_call("engineUpdate", stage, 100,
                          str(result.get("message") or "엔진 새로 고침이 끝났습니다"),
                          signed_engine_status())
        finally:
            with self._state_lock:
                self._engine_refreshing = False

    def engine_restore_builtin(self) -> dict:
        """다음 실행부터 처음(번들) 엔진으로 돌아간다."""
        with self._state_lock:
            if self._engine_refreshing:
                return {"ok": False, "error": "엔진을 새로 고치는 중에는 바꿀 수 없습니다"}
        try:
            result = self._engine_updater.restore_builtin()
        except EngineUpdateError as exc:
            return {"ok": False, "error": str(exc)}
        result["engine"] = signed_engine_status()
        self._js_call("engineState", result["engine"])
        return result

    def snooze_update(self) -> dict:
        until = time.time() + UPDATE_SNOOZE_DAYS * 86400.0
        if not self._write_update_alert_pref(snooze_until=until):
            return {"ok": False, "error": "설정을 저장하지 못했습니다"}
        return {"ok": True, "snooze_until": until}

    def skip_update_version(self, version: str) -> dict:
        if not isinstance(version, str) or not _RELEASE_VERSION_RE.fullmatch(version.strip()):
            return {"ok": False, "error": "건너뛸 버전 값이 올바르지 않습니다"}
        version = version.strip()
        if not self._write_update_alert_pref(skipped_version=version):
            return {"ok": False, "error": "설정을 저장하지 못했습니다"}
        return {"ok": True, "skipped_version": version}

    def set_cookie_opt_in(self, enabled: bool) -> dict:
        if not isinstance(enabled, bool):
            return {"ok": False, "error": "쿠키 설정 값이 올바르지 않습니다",
                    "enabled": self._cookie_opted_in()}
        if not self._update_settings(cookie_opt_in=enabled):
            return {"ok": False, "error": "설정을 저장하지 못했습니다",
                    "enabled": self._cookie_opted_in()}
        if not enabled:
            with self._state_lock:
                self._analysis_contexts.clear()
        return {"ok": True, "enabled": self._cookie_opted_in()}

    def read_clipboard(self) -> str:
        return read_clipboard_text()

    def cancel_analysis(self, request_id: str) -> None:
        """분석 창을 닫았을 때. 다음 네트워크 요청부터 멈추고 쿠키 재시도도 하지 않는다."""
        if not self._valid_job_id(request_id):
            return
        with self._state_lock:
            self._cancel_signal_locked(request_id).set()

    def analyze(self, url: str, request_id: str = "") -> dict:
        cancel = None
        if self._valid_job_id(request_id):
            with self._state_lock:
                cancel = self._cancel_signal_locked(request_id)
        try:
            result = self._analyze(url, cancel)
        finally:
            if cancel is not None:
                with self._state_lock:
                    self._analysis_cancels.pop(request_id, None)
        if not result["ok"]:
            result.setdefault("error_kind", classify_error(result.get("error")))
        return result

    def _analyze(self, url: str, cancel: threading.Event | None) -> dict:
        if not isinstance(url, str):
            return {"ok": False, "error": "올바른 공개 링크(http/https)가 아닙니다"}
        url = url.strip()
        try:
            validate_public_http_url(url)
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}
        if _is_set(cancel):
            return {"ok": False, "error": "분석을 취소했습니다", "error_kind": "cancelled"}
        if not self._analysis_slots.acquire(blocking=False):
            return {"ok": False, "error": "분석 작업이 많습니다. 잠시 후 다시 시도해 주세요"}
        with self._analysis_condition:
            if self._closing or self._updating:
                self._analysis_slots.release()
                return {"ok": False, "error": "앱을 종료하는 중입니다"}
            self._analysis_active += 1
        try:
            result, browser = self._probe_auto(url, cancel)
        except Exception as e:
            if _is_set(cancel):
                return {"ok": False, "error": "분석을 취소했습니다", "error_kind": "cancelled"}
            safe_error = redact_urls_in_text(e)
            log.info("analyze failed: %s", safe_error)
            return {"ok": False, "error_kind": classify_error(str(e)),
                    "error": (safe_error.splitlines()[-1] if safe_error else "분석 실패")[:140]}
        finally:
            with self._analysis_condition:
                self._analysis_active -= 1
                self._analysis_condition.notify_all()
            self._analysis_slots.release()
        if _is_set(cancel):
            return {"ok": False, "error": "분석을 취소했습니다", "error_kind": "cancelled"}
        max_probed_height = max(result.heights) if result.heights else None
        analysis_id = self._remember_analysis(url, browser, max_probed_height)
        if not analysis_id:
            return {"ok": False, "error": "앱을 종료하는 중입니다"}
        qs = self._qualities_for(result)
        with self._state_lock:
            default_q = self._cfg.get("quality", "1080p (FHD)")
        if default_q not in qs:
            default_q = "1080p (FHD)" if "1080p (FHD)" in qs else qs[0]
        return {
            "ok": True, "url": url, "analysis_id": analysis_id,
            "title": result.title, "meta": result.meta,
            "thumbnail": result.thumbnail, "qualities": qs, "quality": default_q,
            "is_playlist": result.is_playlist,
            "playlist_count": result.playlist_count,
            "playlist_mixed": result.playlist_mixed,
            "save_short": self._save_short(),
        }

    def start_download(self, job_id: str, url: str, quality: str, fmt: str,
                       analysis_id: str = "", download_playlist: bool = False,
                       persist_choice: bool = False, title: str = "",
                       thumbnail: str = "") -> dict:
        result = self._start_download(
            job_id, url, quality, fmt, analysis_id,
            download_playlist, persist_choice, title, thumbnail)
        if not result["ok"]:
            result.setdefault("error_kind", classify_error(result["error"]))
        return result

    def _downloader_for(self, job_id: str) -> Downloader:
        return Downloader(
            on_progress=lambda d, j=job_id: self._on_progress(j, d),
            on_done=lambda ok, e, j=job_id: self._on_done(j, ok, e),
            on_item_done=lambda vid, fp=None, dims=None, j=job_id:
                self._on_item_done(j, vid, fp, dims),
            on_status=lambda t, j=job_id: self._on_status(j, t),
        )

    def save_recovered(self, job_id: str) -> dict:
        """'다시 저장': 저장하지 못해 남겨 둔 완성본을 지금 저장 폴더로 옮긴다. 결과는 dlDone·dlError 로 온다."""
        if not self._valid_job_id(job_id):
            return {"ok": False, "error": "잘못된 작업 식별자입니다"}
        with self._state_lock:
            if self._closing or self._updating:
                return {"ok": False, "error": "앱을 종료하는 중입니다"}
            item = self._history_items.get(job_id)
            if item is None or job_id in self._active:
                return {"ok": False, "error": "이미 저장하고 있습니다"}
            folder = recovery_folder(item.get("recovery_dir"))
            if folder is None:
                return {"ok": False, "missing": True, "error": RECOVERY_MISSING}
            save_dir = str(self._cfg.get("save_dir", self._default_dir()))
            cfg = DownloadConfig(
                url=item["url"], out_dir=save_dir, format_str="", container="",
                is_audio_only=item.get("is_audio") is True, ffmpeg_dir=None,
                recovery_dir=str(folder))
            before = item["status"], item["status_text"]
            item["status"], item["status_text"] = "merging", "저장하는 중"
            try:
                self._launch_worker_locked(job_id, self._downloader_for(job_id), cfg, save_dir)
            except RuntimeError:
                item["status"], item["status_text"] = before
                return {"ok": False, "error": "저장을 시작하지 못했습니다. 다시 시도해 주세요"}
            self._save_history_locked()
        return {"ok": True}

    def open_recovery(self, job_id: str) -> dict:
        """저장하지 못한 완성본을 탐색기에서 보여 준다."""
        with self._state_lock:
            item = self._history_items.get(job_id) if self._valid_job_id(job_id) else None
            folder = recovery_folder((item or {}).get("recovery_dir"))
        if folder is None:
            return {"ok": False, "missing": True, "error": RECOVERY_MISSING}
        try:
            if not _reveal_in_explorer(finished_media(folder)[0]):
                os.startfile(str(folder))  # type: ignore[attr-defined]  # noqa: S606
            return {"ok": True}
        except (OSError, AttributeError, IndexError):
            return {"ok": False, "error": f"폴더를 열지 못했습니다: {folder}"}

    def _start_download(self, job_id: str, url: str, quality: str, fmt: str,
                        analysis_id: str, download_playlist: bool = False,
                        persist_choice: bool = False, title: str = "",
                        thumbnail: str = "") -> dict:
        if not self._valid_job_id(job_id):
            return {"ok": False, "error": "잘못된 작업 식별자입니다"}
        if not isinstance(url, str):
            return {"ok": False, "error": "올바른 공개 링크(http/https)가 아닙니다"}
        url = url.strip()
        try:
            validate_public_http_url(url)
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}
        if not self._valid_choice(quality, QUALITY_TABLE):
            return {"ok": False, "error": "지원하지 않는 화질 선택입니다"}
        if not self._valid_choice(fmt, FORMAT_TABLE):
            return {"ok": False, "error": "지원하지 않는 파일 형식입니다"}
        if not isinstance(download_playlist, bool) or not isinstance(persist_choice, bool):
            return {"ok": False, "error": "다운로드 선택 값이 올바르지 않습니다"}
        if not isinstance(title, str) or not isinstance(thumbnail, str):
            return {"ok": False, "error": "다운로드 정보가 올바르지 않습니다"}
        with self._state_lock:
            if self._closing or self._updating:
                return {"ok": False, "error": "앱을 종료하는 중입니다"}
            if (job_id in self._active or job_id in self._files
                    or any(q[0] == job_id for q in self._queued)):
                return {"ok": False, "error": "이미 사용 중인 작업 식별자입니다"}
            if len(self._queued) >= 200:
                return {"ok": False, "error": "대기 중인 작업이 너무 많습니다"}
            ffmpeg_dir = self._ffmpeg_dir
            save_value = self._cfg.get("save_dir", self._default_dir())
        is_audio = "음성만" in quality
        self._start_ffmpeg_install(self._FFMPEG_RETRY_SECONDS)
        if ffmpeg_dir is None and is_audio:      # 영상은 합치기 없이 받을 수 있는지 받아 보고 정한다
            return {"ok": False, "error_kind": "ffmpeg",
                    "error": "MP3로 바꾸려면 FFmpeg가 필요합니다. " + self._ffmpeg_status[0]}
        save_dir = Path(str(save_value))
        try:
            save_dir.mkdir(parents=True, exist_ok=True)
            save_dir = save_dir.resolve(strict=True)
        except OSError as e:
            return {"ok": False, "error": f"저장 폴더를 만들 수 없습니다: {e}"}
        context_ok, cookie_browser, probed_max_height = self._consume_analysis(
            analysis_id, url)
        if not context_ok:
            return {"ok": False, "error": "분석 정보가 만료되었습니다. 링크를 다시 분석해 주세요"}
        if not self._cookie_opted_in():
            cookie_browser = None
        # 스마트 모드나 자동 보정값이 다음 실행의 기본값을 덮어쓰지 않도록
        # 사용자가 팝업에서 직접 선택을 바꿨을 때만 영구 설정에 저장한다.
        if persist_choice and not self._update_settings(quality=quality, format=fmt):
            return {"ok": False, "error": "설정을 저장하지 못했습니다"}

        height = dict(QUALITY_TABLE).get(quality)
        container = dict(FORMAT_TABLE).get(fmt, "mp4")
        fmt_str = "bestaudio/best" if is_audio else build_format_selector(container, url)
        expected_height = None
        if not is_audio:
            expected_height = (
                height if isinstance(height, int) and height > 0 else probed_max_height
            )
        cfg = DownloadConfig(
            url=url, out_dir=str(save_dir), format_str=fmt_str,
            is_audio_only=is_audio, container=container, ffmpeg_dir=ffmpeg_dir,
            cookies_browser=cookie_browser, embed_metadata=True,
            use_playwright=False,
            target_height=None if is_audio else height,
            expected_height=expected_height,
            download_playlist=download_playlist,
        )
        dl = self._downloader_for(job_id)
        thumb_file = self._history_store.save_thumbnail(job_id, thumbnail)
        queued = False
        with self._state_lock:
            if self._closing or self._updating:
                self._history_store.delete_thumbnail(thumb_file)
                return {"ok": False, "error": "앱을 종료하는 중입니다"}
            if (job_id in self._active or job_id in self._files
                    or any(q[0] == job_id for q in self._queued)):
                self._history_store.delete_thumbnail(thumb_file)
                return {"ok": False, "error": "이미 사용 중인 작업 식별자입니다"}
            if len(self._active) >= MAX_ACTIVE_DOWNLOADS:
                if len(self._queued) >= 200:
                    self._history_store.delete_thumbnail(thumb_file)
                    return {"ok": False, "error": "대기 중인 작업이 너무 많습니다"}
                self._queued.append((job_id, dl, cfg, str(save_dir)))
                self._job_roots[job_id] = str(save_dir)
                self._upsert_history_start_locked(
                    job_id, url, title, quality, fmt, download_playlist,
                    str(save_dir), thumb_file, "queued")
                queued = True
                active_count = len(self._active)
                queued_count = len(self._queued)
                self._js("setBusy(true)")
            else:
                try:
                    self._launch_worker_locked(job_id, dl, cfg, str(save_dir))
                except RuntimeError as e:
                    self._history_store.delete_thumbnail(thumb_file)
                    if not self._active and not self._queued:
                        self._js("setBusy(false)")
                    log.exception("download worker start failed")
                    return {"ok": False, "error": f"다운로드 작업을 시작하지 못했습니다: {e}"}
                self._upsert_history_start_locked(
                    job_id, url, title, quality, fmt, download_playlist,
                    str(save_dir), thumb_file, "downloading")
                active_count = len(self._active)
                queued_count = len(self._queued)
                self._js("setBusy(true)")
        if queued:
            log.info("download queued id=%s url=%s (active=%d, queued=%d)",
                     job_id, safe_url_for_log(url), active_count, queued_count)
            return {"ok": True, "job_id": job_id, "queued": True}
        log.info("download start id=%s url=%s (active=%d)",
                 job_id, safe_url_for_log(url), active_count)
        return {"ok": True, "job_id": job_id}

    def cancel_download(self) -> None:
        # 진행 중 및 대기 중인 모든 다운로드를 취소한다(전체 취소 버튼).
        with self._state_lock:
            active = list(self._active.values())
            queued = list(self._queued)
            self._queued.clear()
            for qid, _qdl, _qcfg, _qroot in queued:
                if qid not in self._files:
                    self._job_roots.pop(qid, None)
            no_active = not self._active and not self._queued
        for qid, qdl, _qcfg, _qroot in queued:
            qdl.cancel()
            self._on_done(qid, False, DOWNLOAD_CANCELLED)
        for dl in active:
            dl.cancel()
        if no_active:
            self._js("setBusy(false)")

    def forget_item(self, job_id: str) -> dict:
        """목록에서 항목 제거(X): 대기열이면 즉시 제거, 진행 중이면 취소.

        화면은 이 응답의 ok 를 본 뒤에만 항목을 지운다. finished 는 취소보다 저장
        확정이 먼저라 파일이 남았다는 뜻이다(목록에도 남겨 두어야 한다)."""
        if not self._valid_job_id(job_id):
            return {"ok": False, "error": "잘못된 작업 식별자입니다"}
        with self._state_lock:
            dl = self._active.get(job_id)
            if dl is not None and not dl.cancel():
                return {"ok": True, "finished": True}
            waiting = [item for item in self._queued if item[0] == job_id]
            for item in waiting:
                self._queued.remove(item)
                item[1].cancel()
            item = self._history_items.get(job_id) or {}
            kept = recovery_folder(item.get("recovery_dir")) if item.get("status") != "done" else None
            removed = self._remove_history_locked(job_id)
            if removed:
                self._files.pop(job_id, None)
                self._job_files.pop(job_id, None)
                self._job_dims.pop(job_id, None)
                self._job_roots.pop(job_id, None)
            no_active = not self._active and not self._queued
        if not removed and waiting:              # 멈추기는 했으므로 '취소됨'으로 남긴다
            self._on_done(job_id, False, DOWNLOAD_CANCELLED)
        if no_active:
            self._js("setBusy(false)")
        if not removed:
            return {"ok": False, "unsaved": True, "error": HISTORY_REMOVE_FAILED}
        # 목록에서 빼도 받아 둔 완성본은 지우지 않는다. 화면이 어디 있는지 알려 준다.
        return {"ok": True, "finished": False, **({"kept": str(kept)} if kept else {})}

    def pick_folder(self) -> str | None:
        with self._state_lock:
            start = Path(str(self._cfg.get("save_dir", self._default_dir())))
        while not start.is_dir() and start.parent != start:
            start = start.parent
        try:
            res = self._window.create_file_dialog(
                webview.FOLDER_DIALOG, directory=str(start))
        except Exception:
            return None
        if not res:
            return None
        d = res[0] if isinstance(res, (list, tuple)) else res
        if not isinstance(d, str) or not d:
            return None
        if not self._update_settings(save_dir=d):
            return None
        return d

    def check_updates(self) -> dict:
        """설정 창 '업데이트 확인' 버튼용 수동 체크.

        수동 체크는 미루기/건너뛰기와 무관하게 항상 네트워크 확인을 하고,
        새 버전·최신 상태·오류를 항상 호출자에게 알린다."""
        if not getattr(sys, "frozen", False):
            return {"ok": False, "kind": "unsupported",
                    "error": "개발용 실행에서는 자동 설치 업데이트를 확인하지 않습니다"}
        return self._check_for_updates(manual=True)

    def open_folder(self) -> None:
        with self._state_lock:
            raw = str(self._cfg.get("save_dir", self._default_dir()))
        try:
            folder = Path(raw)
            folder.mkdir(parents=True, exist_ok=True)
            folder = folder.resolve(strict=True)
            if not folder.is_dir():
                raise OSError("저장 경로가 폴더가 아닙니다")
            os.startfile(str(folder))  # type: ignore[attr-defined]  # noqa: S606
        except (OSError, AttributeError):
            log.exception("open folder failed")

    def open_item(self, job_id: str) -> dict:
        """파일을 탐색기에서 보여준다. 파일이 없으면 현재 기본 폴더가 아니라
        그 작업이 저장됐던 폴더를 열고, 그것도 없으면 실패를 알린다."""
        if not self._valid_job_id(job_id):
            return {"ok": False, "error": "잘못된 작업 식별자입니다"}
        path = self._safe_job_file(job_id)
        if path is not None:
            if _reveal_in_explorer(path):
                return {"ok": True, "opened": "file"}
            try:
                if path.parent.is_dir():
                    os.startfile(str(path.parent))  # type: ignore[attr-defined]  # noqa: S606
                    return {"ok": True, "opened": "folder"}
            except (OSError, AttributeError):
                pass
        with self._state_lock:
            raw_root = self._job_roots.get(job_id)
        if raw_root:
            try:
                root = Path(raw_root).resolve(strict=True)
                if root.is_dir():
                    os.startfile(str(root))  # type: ignore[attr-defined]  # noqa: S606
                    return {"ok": True, "opened": "folder", "missing": True,
                            "error": "파일이 없어 저장 폴더를 열었습니다"}
            except (OSError, AttributeError):
                pass
        return {"ok": False, "missing": True,
                "error": "저장된 파일이나 폴더를 찾을 수 없습니다"}

    def play_item(self, job_id: str) -> dict:
        if not self._valid_job_id(job_id):
            return {"ok": False, "error": "잘못된 작업 식별자입니다"}
        path = self._safe_job_file(job_id)
        if path is None:
            return {"ok": False, "missing": True,
                    "error": "파일을 찾을 수 없습니다. 이동 또는 삭제되었을 수 있습니다"}
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]  # noqa: S606
            return {"ok": True}
        except (OSError, AttributeError):
            log.info("media open failed: %s", path.name)
            return {"ok": False, "error": "파일을 열 수 있는 프로그램을 찾지 못했습니다"}

    def open_url(self, url: str) -> None:
        safe_open_url(url)

    def open_promo(self) -> None:
        open_promo_url(PROMO_URL)

    def start_app_update(self) -> dict:
        """팝업·배너의 '지금 업데이트' → 서명 검증된 새 설치본을 받아 재설치한다."""
        with self._state_lock:
            if self._closing:
                return {"ok": False, "error": "앱을 종료하는 중입니다"}
            if self._updating:
                return {"ok": True}
            pub_release = self._pending_publisher_release
            decision = self._pending_update
            if pub_release is None and decision is None:
                return {"ok": False, "error": "업데이트 정보를 찾지 못했습니다"}
            # 설치는 앱을 종료시킨다 → 받는 중이거나 분석 중이면 끝난 뒤에 진행한다.
            if self._active or self._queued or self._analysis_active > 0:
                return {"ok": False,
                        "error": "진행 중인 작업이 끝난 뒤에 업데이트해 주세요"}
            self._analysis_contexts.clear()
            self._updating = True
        target = (
            (self._run_publisher_update, pub_release)
            if pub_release is not None
            else (self._run_app_update, decision)
        )
        try:
            if not self._start_background("app-updater", target[0], target[1]):
                with self._state_lock:
                    self._updating = False
                return {"ok": False, "error": "앱을 종료하는 중입니다"}
        except RuntimeError:
            with self._state_lock:
                self._updating = False
            return {"ok": False, "error": "업데이트 작업을 시작하지 못했습니다"}
        return {"ok": True}

    def win_minimize(self) -> None:
        try:
            self._window.minimize()
        except Exception:
            pass

    def win_maximize(self) -> None:
        # 제목줄 두 번 누르기나 창 나누기로도 바뀌므로 기억한 값이 아니라 지금 창 상태를 본다.
        try:
            if str(self._window.native.WindowState) == "Maximized":
                self._window.restore()
            else:
                self._window.maximize()
        except Exception:
            pass

    def win_move(self) -> None:
        self._begin_move(window_frame.HTCAPTION)

    def win_resize_top(self) -> None:
        self._begin_move(window_frame.HTTOP)

    def _begin_move(self, edge: int) -> None:
        try:
            self._on_ui_thread(lambda: window_frame.begin_move(self._window.native.Handle.ToInt64(), edge))
        except Exception:
            log.warning("window move was not started")

    def _on_ui_thread(self, action) -> None:
        import System  # type: ignore[import-not-found]
        self._window.native.BeginInvoke(System.Action(action))

    def _on_maximized(self, maxed: bool) -> None:
        self._maxed = maxed
        self._js_call("windowState", maxed)

    def win_close(self) -> None:
        # 유휴 상태는 즉시 종료, 진행 중 다운로드는 JS 확인 후 종료
        self._js("showExit()")

    def _on_window_closing(self) -> bool | None:
        """Alt+F4·작업 표시줄 닫기. 진행 중 작업이 있으면 막고 앱의 확인창을 띄운다.

        창(UI) 스레드에서 불린다. _state_lock 을 쥔 다른 스레드가 evaluate_js 로
        이 스레드를 기다릴 수 있으므로 여기서는 잠금도 evaluate_js 도 쓰지 않는다."""
        self._remember_window()
        if self._closing or not self._ui_ready.is_set():
            return None
        if not self._active and not self._queued:
            return None
        threading.Thread(target=self.win_close, name="close-confirm", daemon=True).start()
        return False

    def _remember_window(self) -> None:
        with contextlib.suppress(Exception):
            form = self._window.native
            state = str(form.WindowState)
            box = form.Bounds if state == "Normal" else form.RestoreBounds
            self._window_state = {
                "bounds": [int(v) for v in (box.X, box.Y, box.Width, box.Height)],
                "maximized": state == "Maximized" or (state == "Minimized" and self._maxed)}

    def _save_window(self) -> None:
        """창이 닫힌 뒤 마지막 위치를 저장한다."""
        if self._window_state and self._window_state != self._cfg.get("window"):
            self._update_settings(window=self._window_state)

    def _restore_window(self) -> None:
        """창을 보이기 직전(UI 스레드)에 지난번 크기와 위치로 맞춘다."""
        saved = self._cfg.get("window")
        if not isinstance(saved, dict):
            saved = {}
        from System.Drawing import Rectangle  # type: ignore[import-not-found]
        from System.Windows import Forms  # type: ignore[import-not-found]
        form = self._window.native
        areas = [(a.X, a.Y, a.Width, a.Height)
                 for a in (screen.WorkingArea for screen in Forms.Screen.AllScreens)]
        bounds = fit_window_bounds(saved.get("bounds"), areas,
                                   (form.MinimumSize.Width, form.MinimumSize.Height))
        if bounds is None:                   # 처음 켰거나 그 모니터가 없다 → 주 모니터 가운데
            x, y, width, height = next((a.X, a.Y, a.Width, a.Height) for a in [Forms.Screen.PrimaryScreen.WorkingArea])
            fit = min(form.Width, width), min(form.Height, height)
            bounds = (x + (width - fit[0]) // 2, y + (height - fit[1]) // 2, *fit)
        form.StartPosition = Forms.FormStartPosition.Manual
        form.Bounds = Rectangle(*bounds)
        if saved.get("maximized") is True:
            form.WindowState = Forms.FormWindowState.Maximized
            self._maxed = True

    def _dress_window(self) -> None:
        """창을 보이기 직전(UI 스레드). 제목줄을 화면에 맡기고, 화면이 준비될 때까지 앱 아이콘을 보여 준다."""
        form = self._window.native
        try:
            window_frame.extend_into_title_bar(form.Handle.ToInt64())
            form.webview.CoreWebView2InitializationCompleted += self._allow_title_drag
        except Exception:
            log.exception("custom title bar is unavailable")
        try:
            from System.Drawing import Bitmap  # type: ignore[import-not-found]
            from System.Windows import Forms  # type: ignore[import-not-found]
            cover = Forms.PictureBox()
            cover.Image = Bitmap(str(Path(_ui_html_path()).parent / "assets" / "icon-128.png"))
            cover.SizeMode = Forms.PictureBoxSizeMode.CenterImage
            cover.BackColor = form.BackColor
            cover.Bounds = form.ClientRectangle
            cover.Anchor = (Forms.AnchorStyles.Top | Forms.AnchorStyles.Bottom
                            | Forms.AnchorStyles.Left | Forms.AnchorStyles.Right)
            form.Controls.Add(cover)
            cover.BringToFront()
            self._cover = cover
        except Exception:
            log.exception("start cover is unavailable")

    @staticmethod
    def _allow_title_drag(sender, _args) -> None:
        """제목줄(app-region: drag)을 윈도우가 직접 끌게 한다. 옛 WebView2 는 win_move 로 끈다."""
        try:
            sender.CoreWebView2.Settings.IsNonClientRegionSupportEnabled = True
        except Exception:
            log.info("title bar region is not supported by this WebView2")

    def _uncover(self) -> None:
        cover, self._cover = self._cover, None
        if cover is not None:
            with contextlib.suppress(Exception):
                self._on_ui_thread(cover.Dispose)

    def _bring_to_front(self) -> None:
        if self._closing or self._window is None:
            return
        import ctypes
        from ctypes import wintypes
        user = ctypes.WinDLL("user32")
        hwnd = wintypes.HWND(self._window.native.Handle.ToInt64())
        if user.IsIconic(hwnd):
            user.ShowWindow(hwnd, 9)                             # SW_RESTORE
        user.SetForegroundWindow(hwnd)

    def exit_confirmed(self) -> None:
        self._shutdown()
        try:
            self._window.destroy()
        except Exception:
            pass

    # ---------------- 다운로더 콜백 (다운로드 스레드 → JS) ----------------

    def _on_progress(self, jid: str, d: dict) -> None:
        if not self._valid_job_id(jid):
            return
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes", 0)
            speed = d.get("speed") or 0
            pct = (done / total * 100) if total else 0
            self._js_call("dlProgress", jid, {
                "pct": round(float(pct), 1),
                "done": round(float(done) / 1048576, 2),
                "total": round(float(total) / 1048576, 2),
                "speed": round(float(speed or 0) / 1048576, 2),
            })
        elif status == "finished":
            self._js_call("dlMerging", jid)

    def _on_status(self, jid: str, text: str) -> None:
        """폴백 재시도/2단계 진입 시 해당 항목에 진행 상태 문구를 보여준다."""
        if self._valid_job_id(jid):
            self._js_call("dlStatus", jid, str(text)[:200])

    def _on_item_done(self, jid: str, item_id: str,
                      filepath: str | None = None,
                      dims: tuple[int, int] | None = None) -> None:
        # postprocessor 훅은 항목마다 여러 번 호출되고 경로도 아직 작업 폴더를
        # 가리킨다. 실제 저장 확정 후 Downloader가 item_id=""로 보낸 콜백만
        # 파일 경로·목록 저장에 반영한다. 화면의 완료 표시는 _on_done에서 한 번만 한다.
        if item_id or not self._valid_job_id(jid):
            return
        if not filepath:
            return
        with self._state_lock:
            files = self._job_files.setdefault(jid, [])
            key = os.path.normcase(os.path.abspath(filepath))
            existing = {os.path.normcase(os.path.abspath(p)) for p in files}
            if key not in existing:
                files.append(filepath)
            if jid not in self._files:
                self._files[jid] = files[0] if files else filepath
            if dims and isinstance(dims, tuple) and len(dims) == 2:
                self._job_dims.setdefault(jid, []).append((int(dims[0]), int(dims[1])))
            if self._safe_job_file(jid) is None:
                self._files.pop(jid, None)
                if filepath in files:
                    files.remove(filepath)
                log.warning("unsafe completed media path rejected")
                return
            self._record_history_files_locked(jid)

    def _on_done(self, jid: str, ok: bool, err: str | None) -> None:
        if not self._valid_job_id(jid):
            return
        js_call: tuple | None = None
        with self._state_lock:
            files = list(self._job_files.get(jid) or [])
            if not files and jid in self._files:
                files = [self._files[jid]]
            has_file = bool(files)
            dl = self._active.get(jid)
            item = self._history_items.get(jid)
            recovery = getattr(dl, "recovery_dir", None) or ""
            if item is not None and (ok or recovery):
                item["recovery_dir"] = "" if ok else recovery
            target = (
                getattr(dl, "_expected_height", None)
                if dl is not None and getattr(dl, "_expected_height", None) is not None
                else (getattr(dl, "_target_height", None) if dl is not None else None)
            )
            if ok and has_file:
                dims_list = list(self._job_dims.get(jid) or [])
                dims = dims_list[0] if dims_list else None
                warn = any(
                    isinstance(target, int) and target > 0 and min(pair) < target
                    for pair in dims_list
                )
                size_bytes = 0
                for raw in files:
                    with contextlib.suppress(OSError):
                        size_bytes += os.path.getsize(raw)
                fname = Path(files[0]).name if files else ""
                if warn:
                    log.warning("선택 %sp 대비 낮은 화질로 저장됨: %s", target, fname)
                summary = str(err or "").strip()[:300]
                status_text = summary or "완료"
                # 손상·변환 실패·FFmpeg 없이 저장은 다시 켠 뒤에도 같은 문구로 보여야 한다.
                flags = {key: bool(getattr(dl, key, False)) for key in HISTORY_FLAGS}
                sub = str((item or {}).get("sub") or "")
                if item is not None:
                    item.update(flags)
                    sub = item["sub"] = actual_sub_badge(sub, files)
                self._finish_history_locked(
                    jid, "done", status_text, "", warn)
                js_call = ("dlDone", jid, {
                    "size": format_bytes(size_bytes) if size_bytes else "",
                    "sizeBytes": size_bytes,
                    "file": fname,
                    "files": [Path(p).name for p in files],
                    "fileCount": len(files),
                    "res": f"{dims[0]}×{dims[1]}" if dims else "",
                    "warn": warn,
                    "summary": summary,
                    "sub": sub,
                    **flags,
                })
            elif ok:
                # 성공은 검증된 최종 파일 경로가 있을 때만 표시한다.
                log.error("download committed without a safe final media path: %s", jid)
                msg = "완료 파일 경로를 안전하게 확인하지 못했습니다"
                self._finish_history_locked(jid, "error", msg, "output")
                js_call = ("dlError", jid, msg, "output")
            elif err == DOWNLOAD_CANCELLED:
                # 정상 종료 확인으로 취소된 작업은 다시 켰을 때 '중단됨'으로 보여야 한다.
                # 종료 과정에서 이미 interrupted로 저장했다면 뒤늦은 cancelled로 덮지 않는다.
                if not (self._closing and item is not None and item.get("status") == "interrupted"):
                    self._finish_history_locked(jid, "cancelled", "취소되었습니다", "cancelled")
                js_call = ("dlCancelled", jid)
            else:
                msg = redact_urls_in_text((err or "실패").splitlines()[-1])[:300]
                kind = getattr(dl, "error_kind", None) or classify_error(err)
                if kind == "ffmpeg" and self._ffmpeg_dir is None:
                    msg += " " + self._ffmpeg_status[0]
                self._finish_history_locked(jid, "error", msg, kind)
                js_call = ("dlError", jid, msg, kind, *([recovery] if recovery else []))
        if js_call is not None:
            self._js_call(*js_call)

    # ---------------- 백그라운드 (시작 후) ----------------

    def _post_init(self) -> None:
        """WebView 시작 콜백. 종료 시 추적할 background 작업만 시작한다."""
        self._start_background("publisher-updater", self._automatic_update_loop)
        self._start_ffmpeg_install()
        self._start_background("ffmpeg-parts", remove_stale_ffmpeg_parts)
        self._start_background("ffmpeg-cleanup", self._remove_legacy_ffmpeg)
        # 클립보드 자동 감지는 두지 않는다 — 사용자가 링크 칸에 '붙여넣을 때만'
        # 팝업이 뜨게 한다(복사만 해도 자동으로 뜨는 동작 제거).

    def _automatic_update_loop(self) -> None:
        # Source runs never install over a development checkout.
        if not getattr(sys, "frozen", False):
            return
        self._ui_ready.wait(timeout=15.0)
        if self._stop_updates.wait(0.8):
            return
        while not self._stop_updates.is_set():
            # 이 앱의 원격 메타데이터는 killswitch를 신뢰된 입력으로 제공하지 않는다.
            # 따라서 자동 확인을 끄면 안전 확인용 예외 없이 업데이트 서버에 접속하지 않는다.
            with self._state_lock:
                auto_enabled = self._update_alert_prefs()["auto_check_enabled"]
            if auto_enabled:
                self._check_for_updates(manual=False)
            if self._stop_updates.wait(publisher_update.CHECK_SECONDS):
                return

    def _check_for_updates(self, manual: bool = False) -> dict:
        """새 버전을 확인해 업데이트 팝업·배너를 띄운다.

        자동 확인만 7일 미루기/버전 건너뛰기를 적용한다. 수동 확인은 사용자가
        결과를 요청한 것이므로 항상 팝업 또는 최신/오류 상태를 돌려준다.
        어떤 경로도 사용자의 '지금 업데이트' 클릭 없이 설치를 시작하지 않는다.
        """
        with self._state_lock:
            killed = self._cfg.get("killed") is True
            updating = self._updating or self._closing
        if killed:
            self._update_settings(killed=False, killed_message="")
        if updating:
            return {"ok": False, "kind": "busy", "shown": False,
                    "error": "다른 업데이트 또는 종료 작업이 진행 중입니다"}

        publisher_failed = ""
        try:
            release = self._publisher.check()
            if release is not None:
                release_url = (
                    f"https://github.com/{GITHUB_RELEASE_REPO}"
                    f"/releases/tag/v{release.version}"
                )
                notes = ""
                # signed manifest는 무결성 검증용 최소 필드만 갖고 있으므로
                # 화면에 보여줄 변경 내용은 unsigned fallback 메타데이터에서만 읽는다.
                notice = self._updater.fetch_decision()
                if (notice is not None and notice.kind == "new_version"
                        and notice.latest_version == release.version):
                    notes = notice.release_notes[:500]
                with self._state_lock:
                    self._pending_publisher_release = release
                suppressed = self._update_alert_suppressed(release.version)
                shown = manual or not suppressed
                if shown:
                    self._js_call("updateAvailable", release.version,
                                  release_url, notes, False)
                return {"ok": True, "kind": "new_version", "shown": shown,
                        "version": release.version, "url": release_url,
                        "release_notes": notes, "suppressed": suppressed}
        except Exception as exc:
            publisher_failed = str(exc)
            log.exception("publisher update check failed; checking fallback notice")

        decision = self._updater.fetch_decision()
        if decision is not None and decision.kind == "new_version":
            notes = decision.release_notes[:500]
            with self._state_lock:
                self._pending_update = decision
            suppressed = self._update_alert_suppressed(decision.latest_version)
            shown = manual or not suppressed
            if shown:
                self._js_call("updateAvailable", decision.latest_version,
                              decision.download_url or "", notes, False)
            return {"ok": True, "kind": "new_version", "shown": shown,
                    "version": decision.latest_version,
                    "url": decision.download_url or "",
                    "release_notes": notes, "suppressed": suppressed}
        if decision is not None and decision.kind == "error":
            return {"ok": False, "kind": "error", "shown": False,
                    "error": decision.message or "업데이트 정보를 확인하지 못했습니다"}
        if publisher_failed:
            return {"ok": False, "kind": "error", "shown": False,
                    "error": f"업데이트 서버에 연결하지 못했습니다: {publisher_failed}"}
        return {"ok": True, "kind": "uptodate", "shown": False,
                "version": APP_VERSION}

    def _kill_and_update(self) -> None:
        self._check_for_updates()

    def _kill(self, msg: str) -> None:
        self._js_call("alert", str(msg)[:500])
        self.exit_confirmed()

    def _run_publisher_update(self,
                              release: publisher_update.VerifiedRelease) -> None:
        """Ed25519 전자서명 설치본 다운로드 → 재검증 → helper 기동 → 앱 종료."""
        def say(stage: str, pct: float = 0.0, message: str = "") -> None:
            self._js_call("appUpdate", stage, round(float(pct), 1), message)

        say("downloading", 0, f"v{release.version} 설치 파일 준비 중")
        last_emit = 0.0

        def on_progress(done: int, total: int) -> None:
            nonlocal last_emit
            now = time.monotonic()
            if done < total and now - last_emit < 0.12:
                return
            last_emit = now
            pct = (done / total * 100.0) if total > 0 else 0.0
            say("downloading", pct,
                f"{done / 1048576:.1f} / {total / 1048576:.1f} MB")

        try:
            setup = self._publisher.download(
                release, self._stop_updates.is_set, on_progress=on_progress)
        except Exception as e:
            log.exception("publisher update: download failed")
            self._app_update_failed(f"다운로드에 실패했습니다 ({e})")
            return

        say("verifying", 100, "전자서명 및 무결성 확인 중")
        try:
            self._publisher.launch_helper(setup, release, sys.executable)
        except Exception as e:
            log.exception("publisher update: helper launch failed")
            self._app_update_failed(f"설치를 시작하지 못했습니다 ({e})")
            return

        say("launching", 100, "설치를 시작합니다 — 완료 후 새 버전이 다시 열립니다")
        time.sleep(0.2)
        log.info("publisher update: exiting for helper")
        self.exit_confirmed()

    def _run_app_update(self, decision: UpdateDecision) -> None:
        """설치본 받기 → 검증 → 무인 설치 시작 → 앱 종료.

        어느 단계에서 실패하든 배너를 '브라우저로 받기' 로 되돌려 사용자가
        수동으로 받을 길을 남긴다 (자동이 막혀도 막다른 길이 되지 않도록)."""
        def say(stage: str, pct: float = 0.0, message: str = "") -> None:
            self._js_call("appUpdate", stage, round(float(pct), 1), message)

        say("resolving", 0, "새 버전 확인 중")
        try:
            asset = self._app_updater.resolve(decision)
        except Exception as e:
            log.exception("app update: 설치본을 찾지 못했습니다")
            self._app_update_failed(f"설치 파일을 찾지 못했습니다 ({e})")
            return

        try:
            setup = self._app_updater.download(
                asset, lambda p: say(p.stage, p.pct, p.message))
        except Exception as e:
            log.exception("app update: 다운로드 실패")
            self._app_update_failed(str(e) or "다운로드에 실패했습니다")
            return

        say("launching", 100, "설치를 시작합니다")
        try:
            self._app_updater.launch(setup, decision.latest_version)
        except Exception as e:
            log.exception("app update: 설치 시작 실패")
            self._app_update_failed(f"설치를 시작하지 못했습니다 ({e})")
            return

        # 구버전이 떠 있으면 파일 교체가 막힌다 → 곧바로 종료한다.
        # 설치가 끝나면 설치본이 /AUTORUN=1 로 새 버전을 다시 띄운다.
        time.sleep(0.8)
        log.info("app update: exiting for installer")
        self.exit_confirmed()

    def _app_update_failed(self, msg: str) -> None:
        with self._state_lock:
            self._updating = False
        self._js_call("appUpdate", "error", 0,
                      redact_urls_in_text(str(msg))[:200])

    def retry_ffmpeg(self) -> dict:
        """상태바의 '다시 받기'. 이미 받는 중이면 새로 시작하지 않는다."""
        return {"ok": self._start_ffmpeg_install()}

    def _start_ffmpeg_install(self, cooldown: float = 0.0) -> bool:
        """새 FFmpeg 가 없고 받는 중도 아니면 설치를 시작한다. 시작하지 않았으면 False."""
        with self._state_lock:
            if (self._ffmpeg_installing
                    or self._ffmpeg_dir not in (None, str(legacy_ffmpeg_path().parent))
                    or time.monotonic() - self._ffmpeg_tried_at < cooldown):
                return False
            try:
                self._ffmpeg_installing = self._start_background(
                    "ffmpeg-installer", self._install_ffmpeg)
            except RuntimeError:                 # 스레드를 만들지 못해도 앱과 받기는 계속된다
                log.warning("ffmpeg install could not start", exc_info=True)
            return self._ffmpeg_installing

    def _set_ffmpeg_status(self, text: str, ok: bool = False, retry: bool = False) -> None:
        self._ffmpeg_status = (text, ok, retry)
        self._js_call("ffmpegStatus", text, ok, retry)

    def _install_ffmpeg(self) -> None:
        failure = ""

        def cb(p: FfmpegProgress) -> None:
            nonlocal failure
            if p.stage == "downloading":
                self._set_ffmpeg_status("필요한 파일 받는 중… " + p.message)
            elif p.stage == "extracting":
                self._set_ffmpeg_status("설치 중…")
            elif p.stage == "done":
                ready = find_ffmpeg()
                with self._state_lock:
                    self._ffmpeg_dir = ready
                if ready == str(ffmpeg_cache_dir()):
                    self._set_ffmpeg_status("준비 완료", ok=True)
                else:                            # 설치 직후 보안 프로그램이 막거나 지운 경우
                    failure = FFMPEG_FAILURES["blocked"]
            elif p.stage == "error":
                failure = p.message
        self._installer.install(cb)
        with self._state_lock:                   # '다시 받기'를 보이기 전에 풀어 둔다
            self._ffmpeg_installing = False
            self._ffmpeg_tried_at = time.monotonic()
        if failure:
            self._set_ffmpeg_status(
                failure + (" 그동안 예전 FFmpeg로 계속 저장합니다." if self._ffmpeg_dir else ""),
                retry=True)
        self._remove_legacy_ffmpeg()

    def _remove_legacy_ffmpeg(self) -> None:
        """새 FFmpeg 를 쓰고 있고 진행 중인 작업이 없으면 앱이 설치한 예전 파일만 지운다."""
        path = legacy_ffmpeg_path()
        with self._state_lock:
            # 새 폴더로 바뀐 뒤에 시작하는 작업은 예전 파일을 쓰지 않는다.
            if self._active or self._ffmpeg_dir != str(ffmpeg_cache_dir()):
                return
        if not is_legacy_ffmpeg(path) or other_app_running():
            return
        try:
            path.unlink()
            log.info("legacy ffmpeg removed")
            path.parent.rmdir()                  # 다른 파일이 있으면 폴더는 남는다
        except OSError:
            log.info("legacy ffmpeg cleanup incomplete", exc_info=True)


# ============================================================
#  엔트리포인트
# ============================================================

def main() -> None:
    # Keep helpers and CI health probes separate from the normal UI/instance lock.
    if len(sys.argv) == 3 and sys.argv[1] == "--apply-publisher-update":
        setup_logging()
        try:
            publisher_update.apply_ticket(sys.argv[2])
        except Exception:
            log.exception("publisher update helper failed")
            raise
        return
    if len(sys.argv) in (2, 3) and sys.argv[1] == "--self-test":
        assert potprovider_dir() is not None, "Missing runtime side bundle"
        assert Path(_ui_html_path()).is_file(), "Missing packaged UI"
        with _guarded_youtube_dl({"quiet": True}):
            pass                            # 번들 플러그인을 실제로 로드하고 출처를 확인한다
        health = {"version": APP_VERSION, "engine": yt_dlp.version.__version__, "publisher_key": publisher_update.PUBLIC_KEY,
                  "engine_source": "refreshed" if _ENGINE_PATH else "bundled",
                  "engine_boot_failed": bool(_ENGINE_BOOT_ERROR),
                  "node_runtime": pot_node_version() is not None,
                  "pot_provider": POT.available, "pot_server": POT.ensure_running()}
        POT.stop()
        if len(sys.argv) == 3:
            publisher_update.atomic_json(Path(sys.argv[2]), health)
        elif sys.stdout is not None:
            print(json.dumps(health))
        return
    instance = publisher_update.single_instance()
    if instance is None:
        ask_running_app_to_show()
        return
    window_frame.set_app_id()
    log_file = setup_logging()
    log.info("starting %s v%s (pywebview), log=%s", APP_TITLE, APP_VERSION, log_file)
    log.info("engine: yt-dlp %s (%s)", yt_dlp.version.__version__,
             _ENGINE_PATH or "exe 번들")
    # POT 공급자 등록은 import 시점(로깅 설정 전)에 끝나서 그때 로그가 사라진다.
    # 유튜브가 안 될 때 제일 먼저 볼 정보라 여기서 한 번 더 남긴다.
    log.info("POT 공급자: %s",
             potprovider_dir() or "없음 — 유튜브 다운로드가 막힐 수 있음")
    # 엔진 자동 갱신은 없다. 사용자가 설정에서 누르는 수동 새로 고침만
    # publisher 서명 엔진을 다음 실행용으로 준비한다.
    log.info("engine runtime auto-update disabled; manual signed refresh only")
    api = Api()
    window = webview.create_window(
        f"{APP_TITLE}",
        _ui_html_path(),
        js_api=api,
        width=1136, height=748, min_size=(720, 520),
        easy_drag=False,
        background_color="#F0EEE8",
    )
    api._set_window(window)
    window.events.before_show += api._dress_window
    window.events.before_show += api._restore_window
    window.events.closing += api._on_window_closing
    window.events.maximized += lambda: api._on_maximized(True)
    window.events.restored += lambda: api._on_maximized(False)
    watch_show_requests(api._bring_to_front)
    window.events.loaded += lambda: log.info("WebView UI ready")
    window.events.loaded += api._uncover
    try:
        icon_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
        webview.start(api._post_init, gui="edgechromium", icon=str(icon_root / "app.ico"))
    except Exception:
        log.exception("webview start failed")
        raise
    finally:
        api._shutdown()
        api._save_window()
        POT.stop()


if __name__ == "__main__":
    main()
