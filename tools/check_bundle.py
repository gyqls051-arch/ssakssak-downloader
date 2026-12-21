"""빌드한 폴더(dist/SsakSsakKimchiDownloader/)의 파일 목록을 읽어, 필수 부품이 빠졌거나 금지 부품이 있으면 실패한다. 앱은 실행하지 않는다.

  python tools/check_bundle.py dist/SsakSsakKimchiDownloader
"""
import re
import sys
from pathlib import Path

BANNED = re.compile(r"curl_cffi|playwright", re.I)
SIGNATURE_PARTS = {
    "cryptography(서명 확인)": re.compile(r"^cryptography/hazmat/bindings/_rust.*\.pyd$"),
    "_cffi_backend": re.compile(r"^_cffi_backend.*\.pyd$"),
}
NEEDED = (
    re.compile(r"^potprovider/node\.exe$"),
    re.compile(r"^potprovider/server/build/ssak_guard\.js$"),
    re.compile(r"^web_ui/index\.html$"),
    re.compile(r"^app\.ico$"),
    re.compile(r"^webview/"),
    re.compile(r"^yt_dlp/"),
)


def problems(names):
    names = [n.replace("\\", "/") for n in names]
    found = [f"들어가면 안 되는 부품: {n}" for n in names if BANNED.search(n)]
    found += [f"서명 확인 부품 없음: {label}" for label, pattern in SIGNATURE_PARTS.items()
              if not any(pattern.search(n) for n in names)]
    found += [f"필수 부품 없음: {pattern.pattern}" for pattern in NEEDED
              if not any(pattern.search(n) for n in names)]
    return found


def folder_names(folder):
    root = Path(folder)
    names = [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]
    return [n[len("_internal/"):] if n.startswith("_internal/") else n for n in names]


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) < 2 or not Path(sys.argv[1]).is_dir():
        print(f"폴더가 아닙니다: {sys.argv[1] if len(sys.argv) > 1 else ''}")
        raise SystemExit(1)
    found = problems(folder_names(sys.argv[1]))
    print("\n".join(found) or "bundle ok")
    raise SystemExit(1 if found else 0)
