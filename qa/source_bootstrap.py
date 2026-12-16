"""소스 실행 QA bootstrap.

실행 파일을 다시 빌드하지 않고 main.py 를 띄우면서, 두 가지 시험 경계만 주입한다.
1) SSAK_QA_ENGINE_FIXTURE: QA 서명 엔진 응답(실제 publisher 키/서버가 아님)
2) SSAK_QA_NET: offline 또는 operator-blocked DNS 실패 주입

이 파일은 앱 코드가 아니라 QA 도구다. 프로덕션 빌드에는 포함되지 않는다.
"""
from __future__ import annotations

import io
import ipaddress
import json
import os
from pathlib import Path
import socket
import sys
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import publisher_update  # noqa: E402

FIXTURE_DIR = os.environ.get("SSAK_QA_ENGINE_FIXTURE", "").strip()
FIXTURE = None
if FIXTURE_DIR:
    fixture_root = Path(FIXTURE_DIR)
    FIXTURE = json.loads((fixture_root / "fixture.json").read_text(encoding="utf-8"))
    QA_PUBLIC_KEY = str(FIXTURE["public_key"])

    original_verify_installed_engine = publisher_update.verify_installed_engine

    def verify_installed_engine_qa(root, **kwargs):
        kwargs.setdefault("public_key", QA_PUBLIC_KEY)
        return original_verify_installed_engine(root, **kwargs)

    publisher_update.verify_installed_engine = verify_installed_engine_qa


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


class MemoryResponse(io.BytesIO):
    def __init__(self, url: str, body: bytes):
        super().__init__(body)
        self._url = url
        self.headers = {"Content-Length": str(len(body))}

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
        return False


def engine_fixture_open(fixture_root: Path, fixture: dict):
    def open_url(url: str):
        if url == publisher_update.ENGINE_CHANNEL_URL:
            return MemoryResponse(url, (fixture_root / fixture["manifest"]).read_bytes())
        pypi_name = fixture.get("pypi", {}).get(url)
        if pypi_name:
            return MemoryResponse(url, (fixture_root / pypi_name).read_bytes())
        wheel_name = fixture.get("wheels", {}).get(url)
        if wheel_name:
            return MemoryResponse(url, (fixture_root / wheel_name).read_bytes())
        raise urllib.error.URLError("QA engine fixture에 없는 URL입니다")
    return open_url


import main  # noqa: E402

if FIXTURE is not None:
    fixture_root = Path(FIXTURE_DIR)
    main._engine_update_open = engine_fixture_open(fixture_root, FIXTURE)

    original_engine_init = main.SignedEngineUpdater.__init__

    def engine_init_qa(self, current_version, open_url, **kwargs):
        kwargs.setdefault("public_key", str(FIXTURE["public_key"]))
        original_engine_init(self, current_version, open_url, **kwargs)

    main.SignedEngineUpdater.__init__ = engine_init_qa


if __name__ == "__main__":
    main.main()
