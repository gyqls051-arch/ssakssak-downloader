"""게시자 서명으로 확인하는 앱 안 업데이트의 공용 부분 (Ed25519 서명 목록 방식).

이 파일 하나가 앱마다 같다. 앱 화면·묶음 도구·설치 프로그램의 파일 규칙에 기대지 않고, 앱마다 다른 값(이름·저장소·파일 이름·공개키)은
app/update_product.py 에서만 가져온다. 파이썬 앱은 이 파일과 update_product.py 를 가져다 쓰면 된다.

앱이 하는 일은 여기까지다:
  서명된 목록 확인 → 설치 파일 받기 → 크기·SHA256·버전 확인 → (앱이 설정 저장) → 확인한 설치 파일 실행 → 앱 종료.
파일 교체·오류 안내·앱 다시 켜기는 설치 프로그램(Inno)이 한다. 사용자가 새 설치 파일을 직접 받아 실행하는 것과 같은 길이다.
앱이 따로 복사본을 만들거나 되돌리지 않는다. 설치가 중간에 실패하면 받은 설치 파일은 그대로 남고, 다시 실행하면 정상으로 돌아온다.

무엇을 믿는가
  - 앱 안에 박아 둔 Ed25519 공개키(PUBLIC_KEY)로 서명한 매니페스트만 믿는다(제품·버전·발급·만료·크기·SHA256·소스 커밋).
    서명은 릴리스할 때 오너 PC 에서 한 번 하고 유효기간은 1년이다. 만료됐거나 서명 파일이 없으면 오류 없이 '다운로드 페이지 열기'로 바뀐다.
  - 받는 주소는 코드가 정한 공식 GitHub 주소 하나뿐이다(매니페스트는 주소를 담지 않는다). 파일 이름은 고정이다.
  - 안내한 버전(expected)과 서명된 버전이 같아야 받는다. 이미 본 서명 버전보다 낮은 목록은 거부한다(되돌리기 거부).
  - 확인한 설치 파일은 실행이 확인될 때까지 쓰기를 막은 채 열어 두고, 그 상태에서 서명·크기·SHA256 을 한 번 더 확인한 뒤 실행한다.
  - 설치 프로그램이 실제로 떠 있는 것을 확인한 다음에만 앱이 끝난다. 못 띄우면 앱은 그대로 남는다.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

try:  # 앱 패키지 안에서는 상대 경로로, 이 두 파일만 옮겨 쓸 때는 같은 폴더에서 가져온다
    from .update_product import (  # noqa: F401
        ASSET_NAME, CHANNEL_URL, INSTALL_MARKER, PRODUCT, PUBLIC_KEY, RELAUNCH_FLAG, REPOSITORY, SETUP_ARGS,
    )
except ImportError:  # pragma: no cover
    from update_product import (  # noqa: F401
        ASSET_NAME, CHANNEL_URL, INSTALL_MARKER, PRODUCT, PUBLIC_KEY, RELAUNCH_FLAG, REPOSITORY, SETUP_ARGS,
    )

MANIFEST_LIMIT = 16384
MIN_SIZE = 5 * 1024 * 1024
MAX_SIZE = 400 * 1024 * 1024
MAX_LIFETIME = 366 * 86400  # 릴리스할 때 한 번 서명하고 1년 동안 쓴다(매일 다시 서명하지 않는다)
DOWNLOAD_SECONDS = 600
SPACE_MARGIN = 64 * 1024 * 1024
INSTALL_GROWTH = 4  # 설치된 폴더 크기의 1/4 만큼 새 버전이 더 커질 수 있다고 보고 남긴다(Inno 는 옛 파일을 먼저 지우지 않는다)
INSTALLED_SCAN_LIMIT = 200_000
LAUNCH_CONFIRM_SECONDS = 2.0  # 설치 프로그램이 이 시간 동안 살아 있으면 '실행됐다'고 본다
OFFICIAL_HOSTS = frozenset({
    "github.com",
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})

FRIENDLY = {
    "no_key": "이 버전은 앱 안 업데이트를 쓰지 않아요.",
    "not_installed": "설치판이 아니라서 앱 안에서 바꿀 수 없어요.",
    "offline": "인터넷에 연결하지 못했어요.",
    "no_channel": "자동 업데이트 파일이 아직 준비되지 않았어요.",
    "bad_signature": "업데이트 파일의 서명을 확인하지 못해 쓰지 않았어요.",
    "expired": "앱 안 업데이트 기간이 지났어요.",
    "not_newer": "이미 가장 새 버전이에요.",
    "not_ready": "새 버전 파일을 아직 준비하는 중이에요. 잠시 뒤에 다시 해 보거나 다운로드 페이지에서 받아 주세요.",
    "changed": "그사이 새 버전 안내가 바뀌었어요. 새 안내를 다시 불러와요.",
    "replay": "더 낮은 버전의 업데이트 정보라서 쓰지 않았어요.",
    "bad_manifest": "업데이트 정보를 읽지 못했어요.",
    "bad_size": "업데이트 파일의 크기가 달라서 쓰지 않았어요.",
    "bad_digest": "받은 파일이 공식 파일과 달라서 쓰지 않았어요.",
    "bad_file": "받은 파일을 확인하지 못해 쓰지 않았어요.",
    "official_url": "공식 주소가 아니라서 받지 않았어요.",
    "cancelled": "업데이트를 취소했어요.",
    "timeout": "내려받는 데 너무 오래 걸려 멈췄어요.",
    "disk_full": "저장 공간이 부족해요.",
    "unsafe_install": "업데이트 폴더를 안전하게 확인하지 못했어요.",
    "save_failed": "설정을 저장하지 못해서 업데이트를 멈췄어요. 앱은 그대로 켜 두었어요.",
    "launch": "설치 프로그램을 시작하지 못했어요.",
    "unknown": "업데이트를 마치지 못했어요.",
}
TRANSIENT_CODES = frozenset({"offline", "timeout"})  # 인터넷 문제처럼 곧 달라질 수 있는 이유


class UpdateError(Exception):
    """사람이 읽을 수 있는 코드(code)가 붙은 업데이트 실패."""

    def __init__(self, code: str, detail: str = "", *, short: tuple[str, int] | None = None) -> None:
        super().__init__(detail or code)
        self.code = code if code in FRIENDLY else "unknown"
        self.detail = detail
        self.short = short  # 저장 공간이 모자랄 때 (드라이브 이름, 더 필요한 바이트)

    @property
    def friendly(self) -> str:
        if self.short:
            return f"{FRIENDLY[self.code]} {self.short[0]} 드라이브에 약 {format_bytes(self.short[1])} 더 필요해요. 공간을 비운 뒤 다시 해 주세요."
        return FRIENDLY[self.code]


class VerifyError(UpdateError, ValueError):
    """서명·필드·크기·해시 확인 실패(ValueError 로도 잡힌다)."""


def format_bytes(count: int) -> str:
    """더 필요한 크기를 올려서 알아보기 쉽게 적는다(10MB 단위, 1GB 넘으면 GB)."""
    megabytes = max(10, -(-count // (10 * 1024 * 1024)) * 10)
    return f"{megabytes / 1024:.1f}GB" if megabytes >= 1024 else f"{megabytes}MB"


def installed_size(path) -> int:
    """지금 설치된 폴더의 크기(바이트). 바로가기·연결 폴더는 따라가지 않는다. 모르면 0."""
    total = count = 0
    pending_dirs = [str(path)]
    while pending_dirs:
        try:
            with os.scandir(pending_dirs.pop()) as entries:
                for entry in entries:
                    count += 1
                    if count > INSTALLED_SCAN_LIMIT:
                        return total
                    try:
                        if entry.is_symlink() or getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & 1024:
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            pending_dirs.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _volume(path) -> str:
    resolved = os.path.abspath(path)
    return (os.path.splitdrive(resolved)[0] or resolved).lower()


def canonical(body) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def sign_manifest(body, key) -> bytes:
    signature = base64.b64encode(key.sign(canonical(body))).decode("ascii")
    return canonical({"payload": body, "signature": signature})


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate manifest field")
        result[name] = value
    return result


def version_tuple(value) -> tuple[int, int, int]:
    if not isinstance(value, str) or re.fullmatch(r"(?:0|[1-9][0-9]{0,2})(?:\.(?:0|[1-9][0-9]{0,2})){2}", value) is None:
        raise VerifyError("bad_manifest", "Invalid version")
    a, b, c = (int(n) for n in value.split("."))
    return a, b, c


@dataclass(frozen=True)
class VerifiedRelease:
    version: str
    size: int
    sha256: str
    raw: bytes
    issued: int

    @property
    def name(self) -> str:
        return ASSET_NAME

    @property
    def url(self) -> str:
        return f"https://github.com/{REPOSITORY}/releases/download/v{self.version}/{ASSET_NAME}"


def verify_manifest(raw, current, *, minimum=None, public_key=None, now=None) -> VerifiedRelease:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    key_hex = PUBLIC_KEY if public_key is None else public_key
    if not key_hex:
        raise VerifyError("no_key", "No publisher key configured")
    if not isinstance(raw, bytes) or len(raw) > MANIFEST_LIMIT:
        raise VerifyError("bad_manifest", "Manifest too large")
    try:
        envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if not isinstance(envelope, dict) or set(envelope) != {"payload", "signature"}:
            raise ValueError("Invalid envelope")
        body = envelope["payload"]
        signature = base64.b64decode(envelope["signature"], validate=True)
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key_hex)).verify(signature, canonical(body))
    except InvalidSignature as exc:
        raise VerifyError("bad_signature", "Publisher signature rejected") from exc
    except (TypeError, KeyError, UnicodeError, ValueError) as exc:
        raise VerifyError("bad_manifest", "Manifest unreadable: " + type(exc).__name__) from exc
    if not isinstance(body, dict) or set(body) != {"schema", "product", "version", "issued", "expires", "size", "sha256", "source"}:
        raise VerifyError("bad_manifest", "Invalid manifest fields")
    clock = int(time.time()) if now is None else now
    if type(body["schema"]) is not int or body["schema"] != 1 or body["product"] != PRODUCT:
        raise VerifyError("bad_manifest", "Wrong update product/schema")
    issued, expires = body["issued"], body["expires"]
    if type(issued) is not int or type(expires) is not int or not issued <= clock + 300 or not clock < expires <= issued + MAX_LIFETIME:
        raise VerifyError("expired", "Expired or future manifest")
    version = body["version"]
    if version_tuple(version) <= version_tuple(current):
        raise VerifyError("not_newer", "Update is not newer")
    if minimum and version_tuple(version) < version_tuple(minimum):
        raise VerifyError("replay", "Update replay rejected")
    size = body["size"]
    if type(size) is not int or not MIN_SIZE <= size <= MAX_SIZE:
        raise VerifyError("bad_size", "Invalid update size")
    if not isinstance(body["sha256"], str) or re.fullmatch("[a-f0-9]{64}", body["sha256"]) is None:
        raise VerifyError("bad_digest", "Invalid update digest")
    if not isinstance(body["source"], str) or re.fullmatch("[a-f0-9]{40}", body["source"]) is None:
        raise VerifyError("bad_manifest", "Invalid source revision")
    return VerifiedRelease(version, size, body["sha256"], raw, issued)


def is_reparse(path) -> bool:
    path = Path(path)
    try:
        return path.is_symlink() or bool(getattr(path.stat(), "st_file_attributes", 0) & 1024)
    except OSError:
        return True


def verify_file(path, release: VerifiedRelease) -> None:
    path = Path(path)
    if path.name != ASSET_NAME:
        raise VerifyError("bad_file", "Unexpected update file name")
    if path.is_symlink() or not path.is_file() or path.stat().st_size != release.size:
        raise VerifyError("bad_size", "Update size/path mismatch")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        if stream.read(2) != b"MZ":
            raise VerifyError("bad_file", "Update is not a PE file")
        stream.seek(0)
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != release.sha256:
        raise VerifyError("bad_digest", "Update digest mismatch")


def atomic_json(path, value) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


# ---------------------------------------------------------------- 공식 주소만 여는 네트워크

def is_official_url(url, hosts=OFFICIAL_HOSTS) -> bool:
    if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() or ord(c) < 32 for c in url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and (parts.hostname or "").lower() in hosts
        and port in (None, 443)
        and not parts.username
        and not parts.password
    )


class _OfficialRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_official_url(newurl):
            raise UpdateError("official_url", "Redirect to a non-official address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_official(url: str, timeout: float = 15.0):
    """공식 GitHub 주소(와 그 주소가 넘겨 주는 공식 파일 서버)만 연다. 인증서 검사는 기본값 그대로."""
    if not is_official_url(url):
        raise UpdateError("official_url", "Not an official address")
    opener = urllib.request.build_opener(_OfficialRedirect)
    request = urllib.request.Request(url, headers={"User-Agent": f"{PRODUCT}-updater"})
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise UpdateError("no_channel" if exc.code in (403, 404) else "offline", f"HTTP {exc.code}") from exc
    except UpdateError:
        raise
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        raise UpdateError("offline", type(exc).__name__) from exc
    if not is_official_url(response.geturl()):
        response.close()
        raise UpdateError("official_url", "Final address is not official")
    return response


# ---------------------------------------------------------------- 쓰기 막고 열어 두기

class _Held:
    """확인한 설치 파일을 실행될 때까지 다른 프로그램이 바꾸지 못하게(쓰기·삭제 금지) 읽기 전용으로 열어 둔 손잡이."""

    def __init__(self, close: Callable[[], None]) -> None:
        self._close = close

    def close(self) -> None:
        close, self._close = self._close, lambda: None
        close()


def hold_read_only(path) -> _Held:
    if os.name != "nt":
        stream = Path(path).open("rb")
        return _Held(stream.close)
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(Path(path).resolve()), 0x80000000, 1, None, 3, 0x200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise OSError("Cannot lock verified update")
    return _Held(lambda: kernel.CloseHandle(handle))


# ---------------------------------------------------------------- 확인·내려받기·설치 파일 실행

def read_state(root) -> dict:
    try:
        value = json.loads((Path(root) / "state.json").read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def installed_version(app_dir) -> str | None:
    """설치 프로그램이 끝에 남긴 완료 표시의 버전(없거나 읽을 수 없으면 None). 반쯤 설치된 폴더에는 이 표시가 없다."""
    try:
        text = (Path(app_dir) / INSTALL_MARKER).read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return None
    return text if re.fullmatch(r"\d{1,4}\.\d{1,4}\.\d{1,4}", text) else None


def update_outcome(state: dict, current: str, marker: str | None) -> str:
    """지난 업데이트 시도의 결과: 'none'(시도 없음 · 직접 설치) · 'done' · 'superseded'(그 뒤 더 새 버전을 직접 설치함) · 'unfinished'.

    성공은 '지금 버전이 시도한 버전과 같다'가 아니라 '설치 프로그램이 끝에 남긴 완료 표시가 지금 버전과 같다'로만 판정한다.
    EXE 는 설치 순서 앞쪽에서 바뀌므로 버전 숫자만 맞는 반쯤 설치된 앱이 있을 수 있다."""
    target = state.get("installing")
    if not target:
        return "none"
    if marker is None or marker != current:
        return "unfinished"
    try:
        if current == target:
            return "done"
        return "superseded" if version_tuple(current) > version_tuple(target) else "unfinished"
    except ValueError:
        return "unfinished"


def drop_old_downloads(root) -> None:
    """업데이트가 끝난 뒤 받아 둔 설치 파일 폴더를 지운다(앱이 새 버전으로 켜졌을 때만 부른다)."""
    root = Path(root)
    if not root.is_dir() or is_reparse(root):
        return
    for directory in root.glob("verified-*"):
        if directory.is_dir() and not is_reparse(directory):
            shutil.rmtree(directory, ignore_errors=True)


class PublisherUpdater:
    def __init__(self, current, root, open_url=open_official, *, public_key=None, free_space=None,
                 install_dir=None, temp_dir=None, installed_bytes=None):
        self.current = current
        self.root = Path(root)
        self._install_dir = Path(install_dir) if install_dir else Path(sys.executable).parent
        self._temp_dir = Path(temp_dir) if temp_dir else Path(tempfile.gettempdir())
        self._installed_bytes = installed_bytes or installed_size
        self.open_url = open_url
        self.public_key = PUBLIC_KEY if public_key is None else public_key
        self._free_space = free_space or (lambda path: shutil.disk_usage(path).free)
        self._held: _Held | None = None  # 실행한 설치 파일을 앱이 끝날 때까지 쓰기 막은 채 쥐고 있다

    def state(self) -> dict:
        return read_state(self.root)

    def enabled(self) -> bool:
        return bool(self.public_key)

    def check(self, expected: str | None = None) -> VerifiedRelease:
        """서명된 새 버전을 돌려주고, 없거나 믿을 수 없으면 UpdateError. expected 가 있으면 그 버전이어야 한다(아니면 'changed')."""
        if not self.public_key:
            raise UpdateError("no_key")
        with self.open_url(CHANNEL_URL) as response:
            raw = response.read(MANIFEST_LIMIT + 1)
        release = verify_manifest(raw, self.current, minimum=self.state().get("highest"), public_key=self.public_key)
        state = self.state()
        state["highest"] = release.version
        atomic_json(self.root / "state.json", state)
        if expected and release.version != expected:
            raise UpdateError("changed", f"announced {expected}, signed {release.version}")
        return release

    def probe(self, expected: str | None = None) -> str:
        """앱 안 업데이트를 쓸 수 있는지 조용히 본다. 예외를 던지지 않고 'ok' 또는 쓸 수 없는 이유 코드를 돌려준다."""
        try:
            self.check(expected)
        except UpdateError as exc:
            return "not_ready" if exc.code == "changed" else exc.code
        except (OSError, ValueError):
            return "offline"
        return "ok"

    def _guard_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        if is_reparse(self.root):
            raise UpdateError("unsafe_install", "Reparse update cache")

    def ensure_space(self, release: VerifiedRelease, *, downloaded: bool = False) -> None:
        """받기 전(downloaded=False)과 설치 직전(True)에 저장 공간을 본다. 모자라면 얼마가 더 필요한지 알리고 시작하지 않는다.

        드라이브마다 따로 센다: 받는 폴더(설치 파일 크기, 받은 뒤에는 0), 설치 폴더(새 버전이 더 커질 몫 = 설치된 크기의 1/4),
        임시 폴더(설치 프로그램이 풀어 놓는 몫 = 설치 파일 크기). 같은 드라이브면 합치고 여유(SPACE_MARGIN)는 한 번만 얹는다.
        """
        parts = [
            (self.root, 0 if downloaded else release.size),
            (self._install_dir, self._installed_bytes(self._install_dir) // INSTALL_GROWTH),
            (self._temp_dir, release.size),
        ]
        needs: dict[str, list] = {}
        for path, amount in parts:
            if amount > 0:  # 이 드라이브에 새로 쓸 것이 없으면 보지 않는다(받은 뒤의 받는 폴더)
                slot = needs.setdefault(_volume(path), [path, SPACE_MARGIN])
                slot[1] += amount
        for path, need in needs.values():
            probe = Path(path)
            while not probe.exists() and probe != probe.parent:
                probe = probe.parent
            free = self._free_space(probe)
            if free < need:
                label = (os.path.splitdrive(os.path.abspath(path))[0] or str(path)).upper()
                raise UpdateError("disk_full", f"need {need}, free {free} on {label}", short=(label, need - free))

    def download(self, release: VerifiedRelease, cancelled=lambda: False, on_progress=None) -> Path:
        self._guard_root()
        self.prune_cache()
        self.ensure_space(release)
        if not is_official_url(release.url):
            raise UpdateError("official_url", release.url)
        directory = Path(tempfile.mkdtemp(prefix="verified-", dir=self.root))
        target = directory / release.name
        started = time.monotonic()
        try:
            with self.open_url(release.url) as response, target.open("xb") as output:
                total = 0
                while True:
                    if cancelled():
                        raise UpdateError("cancelled")
                    if time.monotonic() - started > DOWNLOAD_SECONDS:
                        raise UpdateError("timeout")
                    try:
                        chunk = response.read(256 * 1024)
                    except (OSError, TimeoutError, ValueError) as exc:
                        raise UpdateError("offline", "Download interrupted: " + type(exc).__name__) from exc
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > release.size:
                        raise VerifyError("bad_size", "Oversized update")
                    try:
                        output.write(chunk)
                    except OSError as exc:
                        raise UpdateError("disk_full", str(exc)) from exc
                    if on_progress is not None:
                        on_progress(total, release.size)
                if total < release.size:  # 서버가 깨끗이 끝낸 것처럼 연결을 닫았지만 덜 받았다 = 인터넷이 끊긴 것이라 다시 시도하게 한다
                    raise UpdateError("offline", f"Download ended early: {total} of {release.size}")
                output.flush()
                os.fsync(output.fileno())
            verify_file(target, release)
            atomic_json(directory / "manifest.json", json.loads(release.raw))
            return target
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise

    def prune_cache(self) -> None:
        """서명이 확인된 캐시 두 개만 남기고, 내 것이 아닌 폴더는 건드리지 않는다."""
        if not self.root.is_dir():
            return
        if is_reparse(self.root):
            raise UpdateError("unsafe_install", "Reparse update cache")
        owned = []
        for directory in self.root.glob("verified-*"):
            if not directory.is_dir() or is_reparse(directory):
                continue
            try:
                raw = (directory / "manifest.json").read_bytes()
                body = json.loads(raw)["payload"]
                verify_manifest(raw, "0.0.0", public_key=self.public_key, now=body["issued"])
                if any(is_reparse(p) for p in directory.rglob("*")):
                    continue
                if directory.resolve().parent != self.root.resolve():
                    continue
                owned.append(directory)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        for directory in sorted(owned, key=lambda p: p.stat().st_mtime, reverse=True)[2:]:
            shutil.rmtree(directory, ignore_errors=True)

    def pending_setup(self, version: str):
        """끝나지 않은 업데이트를 이어갈 받아 둔 설치 파일과 그 서명 목록을 (경로, VerifiedRelease) 로 돌려준다(없으면 None)."""
        if not self.root.is_dir() or is_reparse(self.root):
            return None
        folders = [d for d in self.root.glob("verified-*") if d.is_dir() and not is_reparse(d)]
        for directory in sorted(folders, key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                raw = (directory / "manifest.json").read_bytes()
                body = json.loads(raw)["payload"]
                release = verify_manifest(raw, "0.0.0", public_key=self.public_key, now=body["issued"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            setup = directory / release.name
            if release.version == version and setup.is_file() and not is_reparse(setup):
                return setup, release
        return None

    def launch_installer(self, setup, release: VerifiedRelease, *, relaunch="normal", popen=subprocess.Popen, confirm_seconds=None,
                         extra_args=(), resume=False):
        """받아 둔 설치 파일을 쓰기 막은 채 열어 두고, 서명·크기·SHA256 을 확인한 뒤 실행한다. 실행이 확인되면 프로세스를 돌려준다.

        실패하면 UpdateError 이고 앱은 그대로 남는다(설치 파일도 지우지 않는다). 파일 교체·앱 다시 켜기는 설치 프로그램이 한다.
        """
        # resume: 끝나지 않은 같은 버전을 다시 설치하는 경우라 '지금 버전보다 높다'는 조건만 뺀다(서명·만료·되돌리기 거부는 그대로)
        release = verify_manifest(release.raw, "0.0.0" if resume else self.current, minimum=self.state().get("highest"), public_key=self.public_key)
        self.ensure_space(release, downloaded=True)  # 설치 파일은 이미 받아 둔 것이라 설치 폴더·임시 폴더만 본다
        setup = Path(setup)
        if is_reparse(setup.parent) or is_reparse(self.root):
            raise UpdateError("unsafe_install", "Reparse update folder")
        try:
            held = hold_read_only(setup)
        except OSError as exc:
            raise UpdateError("launch", "Cannot lock the verified update") from exc
        previous = self.state().get("installing")  # 실패하면 이 값으로 되돌린다(다시 설치하기가 실패해도 '끝나지 않음' 기록은 남는다)
        try:
            verify_file(setup, release)  # 잠근 뒤에 확인하므로 확인한 파일이 곧 실행하는 파일이다
              # 실패하면 이 값으로 되돌린다(다시 설치하기가 실패해도 '끝나지 않음' 기록은 남는다)
            with contextlib.suppress(OSError):  # 새 버전으로 켜졌는지 다음 시작에 알리기 위한 표시일 뿐이다
                state = self.state()
                state["installing"] = release.version
                atomic_json(self.root / "state.json", state)
            args = [str(setup), *SETUP_ARGS, *extra_args]
            if RELAUNCH_FLAG:
                args.append(RELAUNCH_FLAG.format("minimized" if relaunch == "minimized" else "normal"))
            args.append("/LOG=" + str(setup.parent / "setup.log"))
            try:
                process = popen(args, close_fds=True)
            except OSError as exc:
                raise UpdateError("launch", "Installer could not be started: " + type(exc).__name__) from exc
            deadline = time.monotonic() + (LAUNCH_CONFIRM_SECONDS if confirm_seconds is None else confirm_seconds)
            while time.monotonic() < deadline:
                code = process.poll()
                if code is not None:
                    raise UpdateError("launch", f"Installer exited at once with {code}")
                time.sleep(0.05)
            if process.poll() is not None:
                raise UpdateError("launch", "Installer exited at once")
        except BaseException:
            held.close()
            with contextlib.suppress(OSError):
                state = self.state()
                if previous is None:
                    changed = state.pop("installing", None) is not None
                else:
                    changed = state.get("installing") != previous
                    state["installing"] = previous
                if changed:
                    atomic_json(self.root / "state.json", state)
            raise
        self._held = held  # 설치 프로그램이 도는 동안(앱이 끝날 때까지) 설치 파일을 쓰기 막은 채 둔다
        return process


# ---------------------------------------------------------------- 화면 없는 진행 관리(상태는 여기 한 곳에서만 바뀐다)

class UpdateSession:
    """확인 → 받기 → 준비됨 → 설치 시작. 같은 시간에 하나만 돈다(중복 클릭은 무시).

    상태(state)와 표시 정보(info)는 이 클래스 안의 _put 한 곳에서만 함께 바뀐다. 화면은 이벤트에 실린 값이 아니라
    state·info(또는 snapshot())를 읽어 그리므로 취소와 준비가 겹쳐 이벤트 순서가 뒤집혀도 마지막 상태가 그려진다.
      idle · checking · downloading(info: done,total) · ready(info: version, blocked 글) · installing · failed(info: code,message)
      cancelled · handed_off(설치 프로그램이 떠 있는 것을 확인함 — 앱이 끝나도 되는 순간)
    """

    BUSY = ("checking", "downloading", "installing")

    def __init__(self, updater: PublisherUpdater, installable: bool, on_event, *, run_async=True):
        self.updater = updater
        self.installable = bool(installable)
        self.on_event = on_event
        self.run_async = run_async
        self.state = "idle"
        self.info: dict = {}
        self.release: VerifiedRelease | None = None
        self.setup: Path | None = None
        self.expected: str | None = None
        self._lock = threading.Lock()
        self._cancel = threading.Event()

    # 상태를 바꾸는 유일한 곳. allowed 가 있으면 그 상태에서만 바꾸고, 바꿨는지를 돌려준다.
    def _put(self, state, info=None, *, allowed=None) -> bool:
        with self._lock:
            if allowed is not None and self.state not in allowed:
                return False
            self.state, self.info = state, dict(info or {})
            snapshot = (self.state, dict(self.info))
        self.on_event(*snapshot)
        return True

    def snapshot(self):
        with self._lock:
            return self.state, dict(self.info)

    def _spawn(self, target):
        if self.run_async:
            threading.Thread(target=target, name="ssak-update", daemon=True).start()
        else:
            target()

    def start(self, expected: str | None = None) -> bool:
        with self._lock:
            if self.state in self.BUSY or self.state == "ready":
                return False
            self._cancel.clear()
            self.expected = expected
        if not self.installable:
            self._put("failed", {"code": "not_installed", "message": FRIENDLY["not_installed"]})
            return True
        self._put("checking")
        self._spawn(self._download_job)
        return True

    def _fail(self, exc: BaseException) -> None:
        if isinstance(exc, UpdateError):
            # 새 버전 안내는 있는데 서명된 파일 목록은 아직 그 버전이 아닐 때(공개 직후 서명이 올라오기 전)
            code = "not_ready" if exc.code == "not_newer" else exc.code
        elif isinstance(exc, (OSError, TimeoutError)):
            code = "offline"
        else:
            code = "unknown"
        if code == "cancelled":
            self._put("cancelled")
        else:
            self._put("failed", {"code": code, "message": exc.friendly if isinstance(exc, UpdateError) and exc.code == code else FRIENDLY[code], "detail": str(exc)[:300]})

    def _download_job(self) -> None:
        try:
            release = self.updater.check(self.expected)
            if self._cancel.is_set():
                raise UpdateError("cancelled")
            self._put("downloading", {"done": 0, "total": release.size})
            setup = self.updater.download(
                release,
                cancelled=self._cancel.is_set,
                on_progress=lambda done, total: self._put("downloading", {"done": done, "total": total}, allowed=("downloading",)),
            )
        except BaseException as exc:  # noqa: BLE001
            self._fail(exc)
            return
        # 취소 표시를 보는 것과 ready 로 바꾸는 것이 한 잠금 안에서 일어나므로 한쪽으로만 끝난다
        with self._lock:
            cancelled = self._cancel.is_set()
            if cancelled:
                self.state, self.info = "cancelled", {}
            else:
                self.release, self.setup = release, setup
                self.state, self.info = "ready", {"version": release.version}
            snapshot = (self.state, dict(self.info))
        if cancelled:
            shutil.rmtree(setup.parent, ignore_errors=True)
        self.on_event(*snapshot)

    def cancel(self) -> None:
        with self._lock:
            self._cancel.set()
            was_ready = self.state == "ready"
            setup = self.setup
            if was_ready:
                self.state, self.info = "cancelled", {}
                self.release = self.setup = None
        if was_ready:
            if setup is not None:
                shutil.rmtree(setup.parent, ignore_errors=True)
            self.on_event("cancelled", {})

    def confirm_install(self, minimized: bool = False, precheck: Callable[[], bool] | None = None) -> bool:
        """precheck 는 앱을 닫기 전에 해야 할 일(설정 저장)이다. False 면 설치 프로그램을 띄우지 않고 앱을 그대로 둔다."""
        with self._lock:
            if self.state != "ready" or self.release is None or self.setup is None:
                return False
            release, setup = self.release, self.setup
        if precheck is not None and not precheck():
            # 상태는 ready 그대로 두고 화면이 읽을 안내 글만 붙인다(받은 파일은 그대로라 다시 눌러 볼 수 있다)
            self._put("ready", {"version": release.version, "blocked": FRIENDLY["save_failed"]}, allowed=("ready",))
            return False
        if not self._put("installing", allowed=("ready",)):
            return False

        def job():
            try:
                self.updater.launch_installer(setup, release, relaunch="minimized" if minimized else "normal")
            except BaseException as exc:  # noqa: BLE001
                self._fail(exc)
                return
            self._put("handed_off", {"version": release.version})

        self._spawn(job)
        return True
