"""수동 엔진 새로 고침 E2E 시험용 서명 fixture를 만든다.

이 스크립트는 실제 PyPI wheel을 받고, yt-dlp 버전만 QA용으로 한 단계 올린
시험 wheel을 다시 만든다. 서명은 앱의 실제 publisher key가 아니라 이 파일이
새로 만드는 QA 전용 key로 한다. 생성물은 저장소가 아니라 QA 작업 폴더에 둔다.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.request
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import publisher_update  # noqa: E402

YT_VERSION = "2026.12.12"
EJS_VERSION = "0.9.0"
QA_YT_VERSION = YT_VERSION + ".1"
BGUTIL_VERSION = "1.3.1"
# QA 전용 고정 seed다. 실제 publisher 개인키가 아니며 저장소 밖 fixture에만 쓴다.
QA_PRIVATE_SEED = bytes(range(1, 33))


def _fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "ssakssak-qa/1"})
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def _fetch_bytes(url: str, expected_size: int, expected_sha256: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "ssakssak-qa/1"})
    with urllib.request.urlopen(req, timeout=60) as response:
        blob = response.read(expected_size + 1)
    if len(blob) != expected_size or hashlib.sha256(blob).hexdigest() != expected_sha256:
        raise RuntimeError(f"wheel pin mismatch: {url}")
    return blob


def _wheel_file(package: str, version: str) -> dict:
    data = _fetch_json(f"https://pypi.org/pypi/{package}/{version}/json")
    matches = [
        item for item in data.get("urls", [])
        if isinstance(item, dict)
        and item.get("packagetype") == "bdist_wheel"
        and not item.get("yanked")
    ]
    if len(matches) != 1:
        raise RuntimeError(f"PyPI wheel을 하나 찾지 못했습니다: {package} {version}")
    item = matches[0]
    blob = _fetch_bytes(item["url"], int(item["size"]), item["digests"]["sha256"])
    return {"metadata": item, "blob": blob}


def _record_line(path: str, data: bytes | None) -> str:
    if data is None:
        return f"{path},,"
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    return f"{path},sha256={digest},{len(data)}"


def rebuild_yt_wheel(original: bytes, new_version: str) -> tuple[str, bytes]:
    """정상 yt-dlp wheel의 버전 표기만 바꾼 QA wheel을 만든다."""
    old_dist = f"yt_dlp-{YT_VERSION}.dist-info"
    new_dist = f"yt_dlp-{new_version}.dist-info"
    old_data = f"yt_dlp-{YT_VERSION}.data"
    new_data = f"yt_dlp-{new_version}.data"
    entries: list[tuple[zipfile.ZipInfo, str, bytes | None]] = []
    with zipfile.ZipFile(io.BytesIO(original)) as source:
        names = source.namelist()
        if old_dist + "/METADATA" not in names or "yt_dlp/version.py" not in names:
            raise RuntimeError("원본 yt-dlp wheel 구조가 예상과 다릅니다")
        for info in source.infolist():
            name = info.filename
            data = None if info.is_dir() else source.read(name)
            if name.startswith(old_dist + "/"):
                name = new_dist + name[len(old_dist):]
            elif name.startswith(old_data + "/"):
                name = new_data + name[len(old_data):]
            if name == new_dist + "/METADATA" and data is not None:
                text = data.decode("utf-8")
                text, count = re.subn(
                    rf"(?m)^Version: {re.escape(YT_VERSION)}\r?$",
                    f"Version: {new_version}", text, count=1)
                if count != 1:
                    raise RuntimeError("METADATA 버전을 바꾸지 못했습니다")
                data = text.encode("utf-8")
            elif name == "yt_dlp/version.py" and data is not None:
                text = data.decode("utf-8")
                text = text.replace(f"__version__ = '{YT_VERSION}'", f"__version__ = '{new_version}'")
                text = text.replace(f"_pkg_version = '{YT_VERSION}'", f"_pkg_version = '{new_version}'")
                if f"__version__ = '{new_version}'" not in text:
                    raise RuntimeError("yt_dlp 버전을 바꾸지 못했습니다")
                data = text.encode("utf-8")
            entries.append((info, name, data))

    record_name = new_dist + "/RECORD"
    output = io.BytesIO()
    record_entries: list[tuple[str, bytes | None]] = []
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as target:
        for info, name, data in entries:
            if name == record_name:
                continue
            replacement = zipfile.ZipInfo(name, date_time=info.date_time)
            replacement.compress_type = zipfile.ZIP_DEFLATED
            replacement.external_attr = info.external_attr
            if data is None:
                target.writestr(replacement, b"")
            else:
                target.writestr(replacement, data)
            record_entries.append((name, data))
        lines = [_record_line(name, data) for name, data in record_entries]
        lines.append(f"{record_name},,")
        target.writestr(record_name, "\n".join(lines) + "\n")
    filename = f"yt_dlp-{new_version}-py3-none-any.whl"
    return filename, output.getvalue()


def _pypi_stub(version: str, filename: str, url: str, size: int, sha256: str) -> bytes:
    body = {
        "info": {"version": version},
        "urls": [{
            "filename": filename,
            "packagetype": "bdist_wheel",
            "url": url,
            "size": size,
            "digests": {"sha256": sha256},
            "yanked": False,
        }],
    }
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


def _git_commit() -> str:
    try:
        value = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        if re.fullmatch(r"[a-f0-9]{40}", value):
            return value
    except Exception:
        pass
    return "0" * 40


def build_fixture(out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    yt = _wheel_file("yt-dlp", YT_VERSION)
    ejs = _wheel_file("yt-dlp-ejs", EJS_VERSION)

    yt_filename, yt_blob = rebuild_yt_wheel(yt["blob"], QA_YT_VERSION)
    ejs_filename = str(ejs["metadata"]["filename"])
    ejs_blob = bytes(ejs["blob"])
    (out_dir / yt_filename).write_bytes(yt_blob)
    (out_dir / ejs_filename).write_bytes(ejs_blob)

    key = Ed25519PrivateKey.from_private_bytes(QA_PRIVATE_SEED)
    public_hex = key.public_key().public_bytes_raw().hex()

    def component(name: str, version: str, filename: str, blob: bytes, ordinal: int) -> dict:
        # manifest 검증은 host와 filename 끝만 본다. QA opener가 이 주소를 메모리 응답으로 바꾼다.
        url = f"https://files.pythonhosted.org/packages/qa/{ordinal:02d}/{filename}"
        return {
            "name": name,
            "version": version,
            "url": url,
            "filename": filename,
            "size": len(blob),
            "sha256": hashlib.sha256(blob).hexdigest(),
        }

    components = [
        component("yt-dlp", QA_YT_VERSION, yt_filename, yt_blob, 1),
        component("yt-dlp-ejs", EJS_VERSION, ejs_filename, ejs_blob, 2),
    ]
    now = int(time.time()) - 30
    body = {
        "schema": 2,
        "type": "download-engine",
        "product": publisher_update.PRODUCT,
        "version": QA_YT_VERSION,
        "issued": now,
        "expires": now + 7 * 86400,
        "source": {"repo": publisher_update.REPOSITORY, "commit": _git_commit()},
        "requires": {"bgutil": BGUTIL_VERSION},
        "components": components,
    }
    manifest = publisher_update.sign_manifest(body, key)
    (out_dir / "engine.json").write_bytes(manifest)

    pypi_responses = {}
    for item in components:
        version = item["version"]
        package = item["name"]
        payload = _pypi_stub(
            version, item["filename"], item["url"], item["size"], item["sha256"])
        name = f"pypi-{package}.json"
        (out_dir / name).write_bytes(payload)
        pypi_responses[f"https://pypi.org/pypi/{package}/{version}/json"] = name

    fixture = {
        "public_key": public_hex,
        "yt_version": QA_YT_VERSION,
        "bundled_yt_version": YT_VERSION,
        "ejs_version": EJS_VERSION,
        "manifest": "engine.json",
        "wheels": {item["url"]: item["filename"] for item in components},
        "pypi": pypi_responses,
        "components": components,
    }
    (out_dir / "fixture.json").write_text(
        json.dumps(fixture, indent=2, ensure_ascii=False), encoding="utf-8")
    return fixture


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    fixture = build_fixture(args.out)
    print(json.dumps({
        "ok": True,
        "out": str(args.out),
        "yt_version": fixture["yt_version"],
        "public_key": fixture["public_key"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
