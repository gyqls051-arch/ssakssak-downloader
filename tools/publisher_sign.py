"""앱 안 업데이트 서명 도구 — 오너 PC 에서만, 릴리스할 때 한 번 쓴다.

원칙
  - 개인키는 이 Windows 계정에서만 풀 수 있게(DPAPI) 오너 PC 의 파일에만 둔다. 저장소·GitHub 비밀값·환경변수에 두지 않고,
    화면·로그·명령줄에도 내보내지 않는다.
  - GitHub 가 자동으로 서명하지 않는다. 서명은 릴리스마다 오너가 직접 한 번 하고, 유효기간은 1년이다.
  - 서명 도구는 설치 파일을 스스로 받아 오지 않는다. 오너가 릴리스 페이지에서 받아 확인한 설치 파일을 --setup 으로 주고,
    크기와 SHA256 을 --size · --sha256 로 직접 넣어야만 서명한다.
  - 서명 전에 GitHub 빌드 증명(attestation)으로 "이 설치 파일이 우리 저장소의 그 태그 커밋에서 release.yml 이 만든 것"인지 확인한다.
    (gh 명령이 필요하다: gh attestation verify)

  inspect  받아 둔 설치 파일의 크기·SHA256 을 보여 준다(읽기만 한다). 릴리스 페이지의 SHA256SUMS.txt 에는 해시와 파일 이름만 있고 크기는 없다.
           크기는 받은 파일 자체에서 읽은 값이다. 해시는 SHA256SUMS.txt 의 해당 줄과 눈으로 맞춰 본다.
  keygen   새 열쇠를 만들어 DPAPI 로 감싸 오너 PC 에 두고 공개키만 보여 준다. --patch 로 app/update_product.py 의 PUBLIC_KEY 를 채운다.
  pubkey   이미 만든 열쇠 파일에서 공개키를 다시 보여 준다. --patch 로 PUBLIC_KEY 를 채운다(keygen 도중 실패했을 때 이어서 쓴다).
  sign     확인한 크기·SHA256·버전·소스 커밋을 서명한 목록(제품 채널 파일, 이 앱은 updates/stable-v2.json)을 만든다. 만료는 1년(365일) 뒤.
  verify   목록이 공개키로 확인되는지 본다(개인키는 필요 없다).

기본 열쇠 파일 이름과 목록 경로도 제품의 새 채널(update_product.CHANNEL_URL)에서 정한다.
옵션을 생략해도 옛 updates/stable.json 이나 옛 열쇠 이름을 덮어쓰지 않는다.

시험용 임시 열쇠로 쓰려면 import 해서 make_manifest()/new_keypair() 를 직접 부른다(tests/test_publisher_sign.py 참고).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:  # 앱 패키지(app/)가 있는 앱은 거기서, 모듈을 폴더 바로 아래에 둔 앱은 publisher_update.py 를 바로 가져온다
    from app import publisher_update as pu  # noqa: E402
except ImportError:  # pragma: no cover - 평평한 폴더 구조의 앱
    import publisher_update as pu  # noqa: E402

LIFETIME_DAYS = 365  # 앱은 최대 366일까지 받아들인다(pu.MAX_LIFETIME)
DPAPI_LABEL = "ssak-update-key"
MIN_GH_VERSION = (2, 102, 0)


def gh_executable() -> str:
    """GH_PATH 가 있으면 그 실행 파일을, 없으면 PATH 의 gh 를 쓴다."""
    return os.environ.get("GH_PATH") or "gh"


def _channel_name() -> str:
    return pu.CHANNEL_URL.rstrip("/").rsplit("/", 1)[-1]


DEFAULT_MANIFEST = "updates/" + _channel_name()


def default_key_file() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    suffix = "-v2" if _channel_name().endswith("-v2.json") else ""
    return Path(base) / "SsakKimchi" / "publisher-keys" / f"{pu.PRODUCT}{suffix}.key.dpapi"


def new_keypair():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    return key, key.public_key().public_bytes_raw().hex()


def public_hex(key) -> str:
    return key.public_key().public_bytes_raw().hex()


def _dpapi(call: str, data: bytes) -> bytes:
    """Windows DPAPI: 이 Windows 계정에서만 풀 수 있게 감싸거나(protect) 푼다(unprotect)."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    src, out = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), Blob()
    crypt32 = ctypes.windll.crypt32
    if call == "protect":
        ok = crypt32.CryptProtectData(ctypes.byref(src), DPAPI_LABEL, None, None, None, 0, ctypes.byref(out))
    else:
        ok = crypt32.CryptUnprotectData(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out))
    if not ok:
        raise OSError("DPAPI 처리에 실패했습니다(이 Windows 계정의 열쇠 파일이 아닐 수 있습니다)")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def protect_key(key) -> bytes:
    """개인키 32바이트를 이 계정에서만 풀 수 있는 덩어리로 감싼다."""
    return _dpapi("protect", key.private_bytes_raw())


def load_key(path: Path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    raw = _dpapi("unprotect", Path(path).read_bytes())
    return Ed25519PrivateKey.from_private_bytes(raw)


def _refuse_inside_repo(path: Path) -> None:
    resolved = Path(path).resolve()
    if resolved == ROOT or ROOT in resolved.parents:
        raise ValueError("열쇠 파일은 저장소 폴더 밖에 두어야 합니다: " + str(path))


def make_manifest(version: str, size: int, sha256: str, source: str, key, *, now: int | None = None,
                  days: int = LIFETIME_DAYS, public_key: str | None = None) -> bytes:
    """오너가 확인해 넣은 값만으로 서명 목록을 만든다(파일을 읽지도 받지도 않는다). 앱과 같은 검증 함수로 한 번 더 확인한다."""
    pu.version_tuple(version)
    if type(size) is not int or not pu.MIN_SIZE <= size <= pu.MAX_SIZE:
        raise ValueError("크기가 앱이 받아들이는 범위(5MB~400MB)가 아닙니다")
    if not isinstance(sha256, str) or re.fullmatch("[a-f0-9]{64}", sha256) is None:
        raise ValueError("sha256 은 64자리 소문자 16진수여야 합니다")
    if not isinstance(source, str) or re.fullmatch("[a-f0-9]{40}", source) is None:
        raise ValueError("source 는 40자리 소문자 git 커밋이어야 합니다")
    if type(days) is not int or not 1 <= days <= LIFETIME_DAYS:
        raise ValueError(f"유효기간은 1~{LIFETIME_DAYS}일이어야 합니다")
    clock = int(time.time()) if now is None else now
    body = {"schema": 1, "product": pu.PRODUCT, "version": version, "issued": clock, "expires": clock + days * 86400,
            "size": size, "sha256": sha256, "source": source}
    manifest = pu.sign_manifest(body, key)
    pub = public_hex(key) if public_key is None else public_key
    pu.verify_manifest(manifest, "0.0.0", public_key=pub, now=clock)
    return manifest


def fingerprint(setup: Path) -> tuple[int, str]:
    data = Path(setup).read_bytes()
    if data[:2] != b"MZ":
        raise ValueError("설치 파일(.exe)이 아닙니다")
    return len(data), hashlib.sha256(data).hexdigest()


def tag_commit(version: str, repo: Path = ROOT) -> str | None:
    """이 컴퓨터의 저장소에서 v{버전} 태그가 가리키는 커밋(없으면 None)."""
    done = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/tags/v{version}^{{commit}}"],
                          capture_output=True, text=True, check=False)
    return done.stdout.strip() or None if done.returncode == 0 else None


def _gh_version_tuple(text: str) -> tuple[int, int, int] | None:
    match = re.search(r"\bgh\s+version\s+(\d+)\.(\d+)\.(\d+)\b", text or "", re.IGNORECASE)
    return tuple(int(part) for part in match.groups()) if match else None


def check_gh_version(runner=subprocess.run) -> str | None:
    """gh attestation verify 의 출처 검증 결함을 피하려고 최소 버전(2.102.0)을 강제한다. 문제가 있으면 이유 글, 없으면 None."""
    try:
        done = runner([gh_executable(), "--version"], capture_output=True, text=True, check=False, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return ("gh 명령을 실행하지 못했습니다(" + type(exc).__name__
                + "). GitHub CLI(gh) 2.102.0 이상을 설치하고 로그인한 뒤 다시 하세요.")
    version = _gh_version_tuple((done.stdout or "") + "\n" + (done.stderr or ""))
    if version is None:
        return "gh 버전을 확인하지 못했습니다. GitHub CLI(gh) 2.102.0 이상이 필요합니다."
    if version < MIN_GH_VERSION:
        return (f"gh {version[0]}.{version[1]}.{version[2]} 는 너무 오래됐습니다. "
                "GitHub CLI(gh) 2.102.0 이상이 필요합니다.")
    return None


def verify_attestation(setup: Path, version: str, commit: str, runner=subprocess.run) -> str | None:
    """GitHub 빌드 증명으로 설치 파일이 이 저장소의 v{버전} 태그 커밋에서 release.yml 이 만든 것인지 확인한다. 문제가 있으면 이유 글, 없으면 None."""
    problem = check_gh_version(runner)
    if problem:
        return problem
    cmd = [gh_executable(), "attestation", "verify", str(setup), "--repo", pu.REPOSITORY,
           "--signer-workflow", f"{pu.REPOSITORY}/.github/workflows/release.yml",
           "--source-ref", f"refs/tags/v{version}", "--source-digest", commit, "--deny-self-hosted-runners"]
    try:
        done = runner(cmd, capture_output=True, text=True, check=False, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return "gh 명령을 실행하지 못했습니다(" + type(exc).__name__ + "). GitHub CLI(gh) 2.102.0 이상을 설치하고 로그인한 뒤 다시 하세요."
    if done.returncode != 0:
        return "GitHub 빌드 증명 확인에 실패했습니다: " + ((done.stderr or done.stdout or "").strip().splitlines() or ["이유 없음"])[-1]
    return None


def cmd_inspect(args) -> int:
    size, digest = fingerprint(Path(args.setup))
    print(f"크기 {size}")
    print(f"SHA256 {digest}")
    print("SHA256 은 릴리스 페이지 SHA256SUMS.txt 의 해당 줄(해시 + 파일 이름)과 같은지 눈으로 확인한 뒤, 이 두 값을 sign 에 넣으세요.")
    return 0


def _patch_public_key(patch: Path, public: str) -> bool:
    text = patch.read_text(encoding="utf-8")
    if not re.search(r'^PUBLIC_KEY = ""$', text, re.M):
        return False
    tmp = patch.with_name(patch.name + ".tmp")
    tmp.write_text(re.sub(r'^PUBLIC_KEY = ""$', f'PUBLIC_KEY = "{public}"', text, count=1, flags=re.M), encoding="utf-8")
    os.replace(tmp, patch)
    return True


def cmd_keygen(args) -> int:
    path = Path(args.key_file) if args.key_file else default_key_file()
    _refuse_inside_repo(path)
    if path.exists():
        print("열쇠 파일이 이미 있어 새로 만들지 않았습니다: " + str(path), file=sys.stderr)
        print("공개키만 다시 보려면: python scripts/publisher_sign.py pubkey [--patch app/update_product.py]", file=sys.stderr)
        return 1
    patch = Path(args.patch) if args.patch else None
    if patch is not None and not re.search(r'^PUBLIC_KEY = ""$', patch.read_text(encoding="utf-8"), re.M):
        print("PUBLIC_KEY 가 이미 채워져 있거나 줄을 찾지 못해 아무것도 만들지 않았습니다.", file=sys.stderr)
        return 1
    key, public = new_keypair()
    protected = protect_key(key)  # 암호화가 성공한 뒤에만 파일을 만든다: 실패해도 빈 파일이 남지 않아 같은 명령을 다시 쓸 수 있다
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(protected)
    os.replace(tmp, path)
    print("공개키:", public)
    print("개인키는 이 PC 의 이 계정에서만 풀 수 있게 저장했습니다:", path)
    if patch is not None and not _patch_public_key(patch, public):
        print("PUBLIC_KEY 를 채우지 못했습니다. 위 공개키를 직접 넣거나 pubkey --patch 를 쓰세요.", file=sys.stderr)
        return 1
    return 0


def cmd_pubkey(args) -> int:
    path = Path(args.key_file) if args.key_file else default_key_file()
    _refuse_inside_repo(path)
    public = public_hex(load_key(path))
    print("공개키:", public)
    if args.patch and not _patch_public_key(Path(args.patch), public):
        print("PUBLIC_KEY 가 이미 채워져 있거나 줄을 찾지 못해 파일을 바꾸지 않았습니다.", file=sys.stderr)
        return 1
    return 0


def cmd_sign(args) -> int:
    key_file = Path(args.key_file) if args.key_file else default_key_file()
    _refuse_inside_repo(key_file)
    key = load_key(key_file)
    if pu.PUBLIC_KEY and public_hex(key) != pu.PUBLIC_KEY:
        print("이 열쇠는 앱에 들어 있는 공개키와 짝이 아닙니다. 서명하지 않았습니다.", file=sys.stderr)
        return 1
    if fingerprint(Path(args.setup)) != (args.size, args.sha256):  # 받아 둔 파일이 넣은 값과 같은지 맞춰 본다(값을 대신 정하지는 않는다)
        print("받아 둔 설치 파일의 크기·SHA256 이 넣은 값과 다릅니다. 서명하지 않았습니다.", file=sys.stderr)
        return 1
    found = tag_commit(args.version)
    if found is None:
        print(f"이 저장소에 v{args.version} 태그가 없습니다. 태그를 가져온 뒤 다시 하세요.", file=sys.stderr)
        return 1
    if found != args.source:
        print(f"--source 가 v{args.version} 태그의 커밋({found[:12]})과 다릅니다. 서명하지 않았습니다.", file=sys.stderr)
        return 1
    problem = verify_attestation(Path(args.setup), args.version, found, runner=getattr(args, "runner", subprocess.run))
    if problem:
        print(problem + " 서명하지 않았습니다.", file=sys.stderr)
        return 1
    manifest = make_manifest(args.version, args.size, args.sha256, args.source, key, days=args.days)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    pu.atomic_json(out, json.loads(manifest))
    body = json.loads(manifest)["payload"]
    until = datetime.fromtimestamp(body["expires"], timezone.utc).strftime("%Y-%m-%d")
    print(f"서명 완료: v{body['version']} {body['size']}바이트 sha256={body['sha256'][:12]}… 만료 {until}")
    print(f"{out} 을(를) 확인한 뒤 직접 커밋·올리세요(자동으로 올리지 않습니다).")
    return 0


def cmd_verify(args) -> int:
    raw = Path(args.manifest).read_bytes()
    release = pu.verify_manifest(pu.canonical(json.loads(raw)), args.current, public_key=args.public_key or pu.PUBLIC_KEY)
    print(f"확인됨: v{release.version} {release.size}바이트 sha256={release.sha256[:12]}…")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("inspect")
    i.add_argument("--setup", required=True)
    i.set_defaults(func=cmd_inspect)
    k = sub.add_parser("keygen")
    k.add_argument("--key-file", help=f"DPAPI 로 감싼 개인키를 둘 경로(기본 {default_key_file()}). 저장소 밖이어야 한다")
    k.add_argument("--patch", help="PUBLIC_KEY 를 채울 파일 (app/update_product.py)")
    k.set_defaults(func=cmd_keygen)
    pk = sub.add_parser("pubkey")
    pk.add_argument("--key-file")
    pk.add_argument("--patch", help="PUBLIC_KEY 를 채울 파일 (app/update_product.py)")
    pk.set_defaults(func=cmd_pubkey)
    s = sub.add_parser("sign")
    s.add_argument("--version", required=True)
    s.add_argument("--size", required=True, type=int, help="오너가 확인한 설치 파일의 바이트 수")
    s.add_argument("--sha256", required=True, help="오너가 확인한 설치 파일의 SHA256(소문자 64자리)")
    s.add_argument("--source", required=True, help="이 설치 파일을 만든 git 커밋(40자리). v{버전} 태그의 커밋과 같아야 한다")
    s.add_argument("--setup", required=True, help="받아 둔 설치 파일. 넣은 크기·SHA256 과 같은지 맞추고, GitHub 빌드 증명을 확인한다")
    s.add_argument("--days", type=int, default=LIFETIME_DAYS)
    s.add_argument("--key-file")
    s.add_argument("--out", default=DEFAULT_MANIFEST)
    s.set_defaults(func=cmd_sign)
    v = sub.add_parser("verify")
    v.add_argument("--manifest", default=DEFAULT_MANIFEST)
    v.add_argument("--current", default="0.0.0")
    v.add_argument("--public-key")
    v.set_defaults(func=cmd_verify)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
