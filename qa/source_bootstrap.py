"""소스 실행 QA bootstrap.

실행 파일을 다시 빌드하지 않고 main.py 를 띄우면서 SSAK_QA_NET 의
offline 또는 operator-blocked DNS 실패만 주입한다. 받기 엔진은 번들 전용이므로
엔진 fixture 경계는 없다. 이 파일은 앱 코드가 아니라 QA 도구다.
"""
from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

NET_MODE = os.environ.get("SSAK_QA_NET", "").strip().lower()
if NET_MODE:
    original_getaddrinfo = socket.getaddrinfo
    operator_hosts = (
        "github.com", "api.github.com", "raw.githubusercontent.com",
        "objects.githubusercontent.com", "release-assets.githubusercontent.com",
        "offcut.dev", "www.offcut.dev",
    )

    def _literal_global(host: str) -> bool | None:
        try:
            return ipaddress.ip_address(host.split("%", 1)[0]).is_global
        except ValueError:
            return None

    def qa_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        text = str(host or "").rstrip(".").lower().strip("[]")
        literal_global = _literal_global(text) if text else False
        local_name = text in ("localhost", "localhost.localdomain") or text.endswith(".localhost")
        local_literal = literal_global is False
        blocked = False
        if NET_MODE == "offline":
            blocked = bool(text) and not local_name and not local_literal
        elif NET_MODE == "operator-blocked":
            blocked = any(text == item or text.endswith("." + item) for item in operator_hosts)
        if blocked:
            raise socket.gaierror(socket.EAI_NONAME, "QA network fault injection")
        return original_getaddrinfo(host, port, family, type, proto, flags)

    socket.getaddrinfo = qa_getaddrinfo

import main  # noqa: E402
import webview  # noqa: E402


def _wait_js(window, script: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if window.evaluate_js(script) is True:
                return
        except Exception:
            pass
        time.sleep(0.1)
    raise TimeoutError(script)


def _write_probe(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def _ui_probe(window, output: Path) -> None:
    """사람 입력 없이 시작/설정 DOM을 검사하고 JSON으로 남긴 뒤 창을 닫는다."""
    payload = {"ok": False}
    try:
        _wait_js(window, "typeof S !== 'undefined' && !!(S.init && S.init.version)")
        initial = window.evaluate_js("""({
            ready: document.readyState,
            title: document.title,
            version: S.init.version,
            smartMode: S.init.smart_mode === true,
            hasEngine: Object.prototype.hasOwnProperty.call(S.init, 'engine'),
            engineRefresh: !!document.getElementById('engineRefresh'),
            engineRestore: !!document.getElementById('engineRestore'),
            engineNote: !!document.getElementById('engineNote'),
            tosAccepted: S.init.tos_accepted === true,
            ffmpegOk: S.init.ffmpeg_ok === true,
            bodyHasBundledCopy: document.body.textContent.includes('받기 엔진은 앱에 함께 들어 있습니다'),
            bodyHasUpdateCopy: document.body.textContent.includes('앱 새 버전을 확인해 주세요'),
        })""")
        payload["initial"] = initial
        if initial.get("tosAccepted") is not True:
            window.evaluate_js("document.getElementById('tosOk')?.click()")
            _wait_js(window, "!document.getElementById('ovTos').classList.contains('on')", timeout=8)
        window.evaluate_js("openSettings()")
        _wait_js(window, "document.getElementById('ovSettings').classList.contains('on')", timeout=8)
        payload["settings"] = window.evaluate_js("""({
            open: document.getElementById('ovSettings').classList.contains('on'),
            bundledCopy: document.body.textContent.includes('받기 엔진은 앱에 함께 들어 있습니다'),
            noSeparateCopy: document.body.textContent.includes('엔진만 따로 바꾸는 기능은 없습니다'),
            updateCopy: document.body.textContent.includes('앱 새 버전을 확인해 주세요'),
            manualControls: !!(document.getElementById('engineRefresh') || document.getElementById('engineRestore')),
            updateControl: !!document.getElementById('setUpdateCheck'),
        })""")
        window.evaluate_js("closeSettings()")
        payload["ok"] = True
    except Exception as exc:
        payload["error"] = f"{type(exc).__name__}: {exc}"
        payload["traceback"] = traceback.format_exc()[-2000:]
    try:
        _write_probe(output, payload)
    finally:
        try:
            window.destroy()
        except Exception:
            pass


def _install_ui_probe(window, output: Path) -> None:
    def loaded():
        threading.Thread(target=_ui_probe, args=(window, output), daemon=True).start()

    window.events.loaded += loaded


_OFFSCREEN = os.environ.get("SSAK_QA_OFFSCREEN") == "1"
_PROBE_OUT = os.environ.get("SSAK_QA_PROBE_OUT", "").strip()

# CDP/DOM 검증이 사람의 화면이나 실제 마우스·키보드를 방해하지 않게, 명시적 QA
# 환경 변수가 있을 때만 처음부터 화면 밖 좌표에 창을 만든다. 일반 소스 실행에는
# 아무 영향이 없다.
if _OFFSCREEN or _PROBE_OUT:
    _create_window = webview.create_window

    def _qa_create_window(*args, **kwargs):
        if _OFFSCREEN:
            kwargs.setdefault("x", -32000)
            kwargs.setdefault("y", -32000)
        window = _create_window(*args, **kwargs)
        if _PROBE_OUT:
            _install_ui_probe(window, Path(_PROBE_OUT))
        return window

    webview.create_window = _qa_create_window

if __name__ == "__main__":
    main.main()
