# -*- coding: utf-8 -*-
"""Build the pinned PO-token side bundle used by the signed installer.

Release builds require ``bundle-release-lock.json``.  The lock pins the Node.js
archive by SHA-256, the npm version contained in that archive, and the bgutil
source by immutable commit.  No PATH-provided Node.js or npm executable is used.

``harden_server`` installs the reviewed ``pot_guard/ssak_guard.js`` as the only
server entry point of the bundle.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

NODE_VERSION = "22.19.0"
NPM_VERSION = "10.9.3"
NODE_ZIP_URL = f"https://nodejs.org/dist/v{NODE_VERSION}/node-v{NODE_VERSION}-win-x64.zip"
BGUTIL_VERSION = "1.3.1"
BGUTIL_REPO = "https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git"

ROOT = Path(__file__).resolve().parent
DEST = ROOT / "potprovider"
BUNDLE_LOCK = ROOT / "bundle-release-lock.json"
# 새 번들은 항상 빈 작업 폴더에서 조립·검증한 뒤 통째로 교체한다.
WORK = ROOT / "build" / "pot-new"
STAGING = WORK / "bundle"
BUILD_TOOLCHAIN = WORK / "tool"
BUILD_SOURCE = WORK / "src"
POT_GUARD = ROOT / "pot_guard" / "ssak_guard.js"
MANIFEST_NAME = "BUNDLE-MANIFEST.json"
# yt-dlp PluginFinder 는 등록한 폴더의 '각 하위 항목' 아래에서 yt_dlp_plugins 를 찾는다.
PLUGIN_PACKAGE = PurePosixPath("plugin/bgutil/yt_dlp_plugins/extractor")
# bgutil 고정 commit(= release lock 의 PyPI 1.3.1 wheel)의 원본 바이트. main.py 와 같은 값이어야 한다.
PLUGIN_FILES = {
    "getpot_bgutil.py": "9f483b375be590d0e7dbfdf11a702a9324247c39cae072f3cd0ca34913766ce9",
    "getpot_bgutil_http.py": "af05a9eeb7a96a132fe79083b7e5f292d3115432eb5f557bfb8373a13be09501",
}
# nodejs.org SHASUMS256.txt 의 win-x64/node.exe, bgutil 고정 commit 의 server/package-lock.json.
NODE_EXE_SHA256 = "995a3fb3cefad590cd3f4b321532a4b9582fb9c6575320ed2e3e894caac3e362"
SERVER_LOCK_SHA256 = "9c6a335c4d85d31dfcd46c61b6c924b9a4d88e00a1d1c7285937684b252341f1"
REQUIRED_FILES = (
    "node.exe", "NODE-LICENSE.txt",
    "server/package.json", "server/package-lock.json", "server/BGUTIL-LICENSE-GPL-3.0.txt",
    "server/build/session_manager.js", "server/build/utils.js", "server/build/ssak_guard.js",
    *(str(PLUGIN_PACKAGE / name) for name in PLUGIN_FILES),
)
# 번들에 넣지 않는 파일. 서버 진입점은 ssak_guard.js, 플러그인은 PLUGIN_FILES 만 허용한다.
FORBIDDEN_SERVER_FILES = ("main.js", "main.js.map", "generate_once.js", "generate_once.js.map")
FORBIDDEN_PLUGIN_FILES = ("getpot_bgutil_script.py",)
# npm prune --omit=dev 뒤에 남으면 안 되는 개발 도구.
FORBIDDEN_NODE_PACKAGES = (
    "@typescript-eslint", "@swc", "@swc-node", "@eslint", "eslint", "prettier", "typescript",
)
MAX_NODE_ZIP_BYTES = 100 * 1024 * 1024
MAX_NODE_UNCOMPRESSED_BYTES = 600 * 1024 * 1024
MAX_NODE_MEMBERS = 50_000
MAX_NPM_BYTES = 300 * 1024 * 1024
MAX_NPM_MEMBERS = 30_000
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


@dataclass(frozen=True)
class BundleLock:
    node_version: str
    node_zip_url: str
    node_zip_sha256: str
    npm_version: str
    bgutil_version: str
    bgutil_repository: str
    bgutil_commit: str


def log(msg: str) -> None:
    print(f"  {msg}", flush=True)


def _load_release_lock(path: Path) -> BundleLock:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError(f"release bundle lock을 읽을 수 없습니다: {path}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("release bundle lock 최상위는 JSON 객체여야 합니다")
    lock = BundleLock(
        node_version=str(data.get("node_version") or ""),
        node_zip_url=str(data.get("node_zip_url") or ""),
        node_zip_sha256=str(data.get("node_zip_sha256") or "").lower(),
        npm_version=str(data.get("npm_version") or ""),
        bgutil_version=str(data.get("bgutil_version") or ""),
        bgutil_repository=str(data.get("bgutil_repository") or ""),
        bgutil_commit=str(data.get("bgutil_commit") or "").lower(),
    )
    if lock.node_version != NODE_VERSION or lock.node_zip_url != NODE_ZIP_URL:
        raise RuntimeError("release bundle lock의 Node.js version/URL이 소스 상수와 다릅니다")
    if SHA256_RE.fullmatch(lock.node_zip_sha256) is None:
        raise RuntimeError("release bundle lock의 Node.js SHA-256이 올바르지 않습니다")
    if lock.npm_version != NPM_VERSION:
        raise RuntimeError("release bundle lock의 npm version이 Node archive 계약과 다릅니다")
    if lock.bgutil_version != BGUTIL_VERSION or lock.bgutil_repository != BGUTIL_REPO:
        raise RuntimeError("release bundle lock의 bgutil version/repository가 소스 상수와 다릅니다")
    if COMMIT_RE.fullmatch(lock.bgutil_commit) is None:
        raise RuntimeError("release bundle lock의 bgutil commit이 올바르지 않습니다")
    return lock


def _remove_tree(path: Path) -> None:
    """Delete a build folder, including the read-only objects git leaves on Windows."""
    def writable(function, name, _exc):
        os.chmod(name, stat.S_IWRITE)
        function(name)

    if path.exists():
        shutil.rmtree(path, onexc=writable)


def _exact_executable(value: str | Path, label: str) -> str:
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise RuntimeError(f"{label}의 exact executable을 찾을 수 없습니다: {path}")
    return str(path.resolve())


def run(cmd: list[str], cwd: Path, *, env: dict[str, str] | None = None) -> None:
    """Run a fixed absolute executable with shell expansion disabled."""
    if not cmd:
        raise RuntimeError("빈 build command는 실행할 수 없습니다")
    argv = [_exact_executable(cmd[0], "build command"), *map(str, cmd[1:])]
    log(f"$ {' '.join(argv)}")
    subprocess.run(argv, cwd=str(cwd), check=True, shell=False, env=env)


def command_output(cmd: list[str], cwd: Path, *,
                   env: dict[str, str] | None = None) -> str:
    if not cmd:
        raise RuntimeError("빈 build command는 실행할 수 없습니다")
    argv = [_exact_executable(cmd[0], "build command"), *map(str, cmd[1:])]
    result = subprocess.run(
        argv, cwd=str(cwd), check=True, capture_output=True, text=True,
        encoding="utf-8", errors="replace", shell=False, env=env,
    )
    return result.stdout.strip()


def _require_git() -> str:
    resolved = shutil.which("git")
    if not resolved:
        raise RuntimeError("Git이 설치되어 있지 않거나 PATH에서 찾을 수 없습니다")
    return _exact_executable(Path(resolved), "Git")


def _atomic_extract_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo,
                           output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(prefix=output.name + ".", suffix=".tmp",
                                   dir=str(output.parent))
    temporary = Path(raw_tmp)
    try:
        with os.fdopen(fd, "wb") as target, archive.open(info) as source:
            shutil.copyfileobj(source, target)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, output)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def _npm_relative_member(info: zipfile.ZipInfo, prefix: str) -> PurePosixPath | None:
    raw = info.filename.replace("\\", "/")
    if not raw.startswith(prefix):
        return None
    if raw == prefix:
        if info.is_dir():
            return None
        raise RuntimeError("Node.js archive npm root가 일반 파일입니다")
    relative = PurePosixPath(raw[len(prefix):])
    mode = (info.external_attr >> 16) & 0xFFFF
    if (not relative.parts or relative.is_absolute()
            or any(part in ("", ".", "..") for part in relative.parts)
            or info.flag_bits & 0x1 or stat.S_ISLNK(mode)):
        raise RuntimeError(f"Node.js archive npm member가 안전하지 않습니다: {raw}")
    return relative


def fetch_node(dest: Path, release_lock: BundleLock) -> None:
    """Verify the pinned archive and extract node.exe plus build-only npm."""
    log(f"Node.js v{NODE_VERSION} 내려받는 중…")
    request = urllib.request.Request(
        NODE_ZIP_URL,
        headers={"User-Agent": "SsakSsakKimchiDownloader-release-builder/1"},
    )
    with urllib.request.urlopen(request, timeout=180) as response:
        final_url = response.geturl()
        if final_url != NODE_ZIP_URL:
            raise RuntimeError("Node.js archive가 예상하지 않은 URL로 redirect되었습니다")
        raw_length = response.headers.get("Content-Length")
        if raw_length:
            try:
                if int(raw_length) > MAX_NODE_ZIP_BYTES:
                    raise RuntimeError("Node.js archive가 허용 크기를 초과합니다")
            except ValueError as exc:
                raise RuntimeError("Node.js archive Content-Length가 올바르지 않습니다") from exc
        blob = response.read(MAX_NODE_ZIP_BYTES + 1)
    if len(blob) > MAX_NODE_ZIP_BYTES:
        raise RuntimeError("Node.js archive가 허용 크기를 초과합니다")
    if hashlib.sha256(blob).hexdigest() != release_lock.node_zip_sha256:
        raise RuntimeError("Node.js archive SHA-256이 release lock과 다릅니다")

    prefix = f"node-v{NODE_VERSION}-win-x64"
    npm_prefix = f"{prefix}/node_modules/npm/"
    staging_path = Path(tempfile.mkdtemp(prefix=".npm-toolchain-", dir=str(WORK)))
    staging: Path | None = staging_path
    npm_output = staging_path / "node_modules" / "npm"
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_NODE_MEMBERS:
                raise RuntimeError("Node.js archive 항목이 비정상적으로 많습니다")
            if sum(info.file_size for info in infos) > MAX_NODE_UNCOMPRESSED_BYTES:
                raise RuntimeError("Node.js archive 압축 해제 크기가 너무 큽니다")

            wanted = {
                f"{prefix}/node.exe": dest / "node.exe",
                f"{prefix}/LICENSE": dest / "NODE-LICENSE.txt",
            }
            for member_name, output in wanted.items():
                try:
                    info = archive.getinfo(member_name)
                except KeyError as exc:
                    raise RuntimeError(
                        f"Node.js archive 필수 파일 누락: {member_name}") from exc
                mode = (info.external_attr >> 16) & 0xFFFF
                if (info.is_dir() or info.file_size <= 0
                        or info.file_size > MAX_NODE_UNCOMPRESSED_BYTES
                        or info.flag_bits & 0x1 or stat.S_ISLNK(mode)):
                    raise RuntimeError(
                        f"Node.js archive member가 비정상입니다: {member_name}")
                _atomic_extract_member(archive, info, output)

            seen: set[PurePosixPath] = set()
            npm_count = 0
            npm_bytes = 0
            for info in infos:
                relative = _npm_relative_member(info, npm_prefix)
                if relative is None:
                    continue
                if relative in seen:
                    raise RuntimeError(f"Node.js archive npm member가 중복됩니다: {relative}")
                seen.add(relative)
                npm_count += 1
                npm_bytes += info.file_size
                if npm_count > MAX_NPM_MEMBERS or npm_bytes > MAX_NPM_BYTES:
                    raise RuntimeError("Node.js archive의 npm payload가 허용 범위를 초과합니다")
                output = npm_output.joinpath(*relative.parts)
                if info.is_dir():
                    output.mkdir(parents=True, exist_ok=True)
                    continue
                output.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, open(output, "xb") as target:
                    shutil.copyfileobj(source, target)
            package_json = npm_output / "package.json"
            npm_cli = npm_output / "bin" / "npm-cli.js"
            if not package_json.is_file() or not npm_cli.is_file():
                raise RuntimeError("Node.js archive에 build용 npm 필수 파일이 없습니다")
            metadata = json.loads(package_json.read_text(encoding="utf-8"))
            if not isinstance(metadata, dict) or metadata.get("version") != release_lock.npm_version:
                raise RuntimeError("Node.js archive의 npm version이 release lock과 다릅니다")

        with open(dest / "node.exe", "rb") as executable:
            if executable.read(2) != b"MZ":
                raise RuntimeError("추출된 node.exe가 Windows PE 파일이 아닙니다")
        os.replace(staging_path, BUILD_TOOLCHAIN)
        staging = None
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
    log(
        f"node.exe + build-only npm {release_lock.npm_version} 준비 완료 "
        f"({(dest / 'node.exe').stat().st_size / 1048576:.0f} MB)"
    )


def _isolated_npm_env(dest: Path, git_executable: str) -> dict[str, str]:
    toolchain = BUILD_TOOLCHAIN
    cache = toolchain / "npm-cache"
    cache.mkdir(parents=True, exist_ok=True)
    user_config = toolchain / "empty-user.npmrc"
    global_config = toolchain / "empty-global.npmrc"
    user_config.write_text("", encoding="utf-8")
    global_config.write_text("", encoding="utf-8")

    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("NPM_CONFIG_")}
    env.pop("NODE_OPTIONS", None)
    env.pop("NODE_PATH", None)
    path_parts = [str(dest.resolve()), str(Path(git_executable).resolve().parent)]
    if os.name == "nt":
        system_root = Path(env.get("SystemRoot") or env.get("WINDIR") or "C:/Windows")
        path_parts.append(str(system_root / "System32"))
    env.update({
        "PATH": os.pathsep.join(path_parts),
        "NODE": str((dest / "node.exe").resolve()),
        "NPM_CONFIG_CACHE": str(cache.resolve()),
        "NPM_CONFIG_USERCONFIG": str(user_config.resolve()),
        "NPM_CONFIG_GLOBALCONFIG": str(global_config.resolve()),
        "NPM_CONFIG_AUDIT": "false",
        "NPM_CONFIG_FUND": "false",
        "NPM_CONFIG_UPDATE_NOTIFIER": "false",
        "NPM_CONFIG_PROGRESS": "false",
        "GIT_TERMINAL_PROMPT": "0",
    })
    return env


def build_server(dest: Path, release_lock: BundleLock, git_executable: str) -> None:
    """Clone the pinned bgutil commit and build with the archive-pinned Node/npm."""
    srv = dest / "server"
    node = _exact_executable(dest / "node.exe", "pinned Node.js")
    npm_cli = BUILD_TOOLCHAIN / "node_modules" / "npm" / "bin" / "npm-cli.js"
    if not npm_cli.is_file():
        raise RuntimeError("archive-pinned npm-cli.js를 찾지 못했습니다")
    env = _isolated_npm_env(dest, git_executable)
    if command_output([node, "--version"], cwd=dest, env=env) != f"v{NODE_VERSION}":
        raise RuntimeError("실행 중인 Node.js version이 release lock과 다릅니다")
    if command_output([node, str(npm_cli), "--version"], cwd=dest,
                      env=env) != release_lock.npm_version:
        raise RuntimeError("실행 중인 npm version이 release lock과 다릅니다")

    work = BUILD_SOURCE
    log(f"bgutil v{BGUTIL_VERSION} 클론 중…")
    run([
        # 해시로 고정한 원본 바이트를 그대로 쓰기 위해 줄바꿈 변환을 끈다.
        git_executable, "-c", "core.autocrlf=false", "clone", "--depth", "1", "--branch", BGUTIL_VERSION,
        BGUTIL_REPO, str(work),
    ], cwd=dest, env=env)
    actual_commit = command_output(
        [git_executable, "rev-parse", "HEAD"], cwd=work, env=env).lower()
    if actual_commit != release_lock.bgutil_commit:
        raise RuntimeError(
            f"bgutil commit 불일치: expected {release_lock.bgutil_commit}, "
            f"got {actual_commit}"
        )

    src_srv = work / "server"
    if not (src_srv / "package-lock.json").is_file():
        raise RuntimeError("bgutil server package-lock.json이 없습니다")
    pinned_lock = (src_srv / "package-lock.json").read_bytes()
    log("package-lock 기준 전체 의존성 설치 중…")
    run([
        node, str(npm_cli), "ci", "--no-audit", "--fund=false", "--ignore-scripts",
    ], cwd=src_srv, env=env)
    tsc = src_srv / "node_modules" / "typescript" / "bin" / "tsc"
    if not tsc.is_file():
        raise RuntimeError("package-lock 설치본에서 TypeScript compiler를 찾지 못했습니다")
    log("pinned node.exe로 고정 TypeScript compiler 빌드 중…")
    run([node, str(tsc)], cwd=src_srv, env=env)
    log("개발 전용 npm package 제거 중…")
    run([
        node, str(npm_cli), "prune", "--omit=dev", "--no-audit", "--fund=false",
        "--ignore-scripts",
    ], cwd=src_srv, env=env)

    # npm prune 이 lock 을 다시 쓴다. 설치 결과는 원래 lock 과 대조해야 한다.
    (src_srv / "package-lock.json").write_bytes(pinned_lock)

    srv.mkdir(parents=True, exist_ok=True)
    for item in ("build", "node_modules", "package.json", "package-lock.json"):
        source = src_srv / item
        target = srv / item
        if target.exists():
            shutil.rmtree(target) if target.is_dir() else target.unlink()
        shutil.move(str(source), str(target))
    shutil.copy2(work / "LICENSE", srv / "BGUTIL-LICENSE-GPL-3.0.txt")
    log("server 빌드 완료")


def harden_server(dest: Path) -> None:
    """Replace upstream entry points with the loopback-only authenticated guard."""
    build = dest / "server" / "build"
    for name in FORBIDDEN_SERVER_FILES:
        (build / name).unlink(missing_ok=True)
    shutil.copy2(POT_GUARD, build / POT_GUARD.name)
    modules = dest / "server" / "node_modules"
    for scope in modules.glob("@*"):
        # npm prune 이 남기는 빈 scope 폴더 정리.
        if scope.is_dir() and not any(scope.iterdir()):
            scope.rmdir()
    log("인증·루프백 전용 POT 서버 진입점 적용 완료")


def copy_plugin(dest: Path) -> None:
    """Copy only the pinned HTTP provider where yt-dlp's PluginFinder looks for it."""
    source = BUILD_SOURCE / "plugin" / "yt_dlp_plugins" / "extractor"
    output = dest.joinpath(*PLUGIN_PACKAGE.parts)
    output.mkdir(parents=True)
    for name in PLUGIN_FILES:
        shutil.copyfile(source / name, output / name)
    log("고정 HTTP 공급자 플러그인 복사 완료")


def _sha256(path: Path) -> str:
    with open(path, "rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _bundle_files(dest: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for path in sorted(dest.rglob("*")):
        if path.is_symlink() or path.is_junction():
            raise RuntimeError(f"POT bundle에 링크가 있습니다: {path.relative_to(dest)}")
        name = path.relative_to(dest).as_posix()
        if path.is_file() and name != MANIFEST_NAME:
            files[name] = _sha256(path)
    return files


def write_manifest(dest: Path, release_lock: BundleLock) -> None:
    """Record every byte of the freshly assembled tree together with its lock."""
    manifest = {"schema": 1, "lock": asdict(release_lock), "files": _bundle_files(dest)}
    (dest / MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def _node_module_failures(server: Path) -> list[str]:
    """Compare installed packages with the pinned package-lock.json."""
    packages = json.loads((server / "package-lock.json").read_text(encoding="utf-8"))["packages"]
    expected = {name: entry for name, entry in packages.items() if name}
    installed = {
        path.parent.relative_to(server).as_posix(): path
        for path in (server / "node_modules").rglob("package.json")
        if path.parent.parent.name == "node_modules"
        or (path.parent.parent.name.startswith("@")
            and path.parent.parent.parent.name == "node_modules")
    }
    failures = []
    for name, entry in expected.items():
        if name in installed:
            version = json.loads(installed[name].read_text(encoding="utf-8")).get("version")
            if entry.get("dev"):
                failures.append(f"개발 전용 package {name}")
            elif version != entry.get("version"):
                failures.append(f"{name} {version} (lock {entry.get('version')})")
        elif not any(entry.get(flag) for flag in ("dev", "optional", "devOptional", "peer")):
            failures.append(f"{name} 누락")
    failures += [f"lock에 없는 package {name}" for name in installed if name not in expected]
    return failures


def verify_hardened_bundle(dest: Path, lock_path: Path = BUNDLE_LOCK) -> None:
    """Fail closed unless the tree is exactly what the release lock describes."""
    release_lock = _load_release_lock(lock_path)
    hint = "prepare_bundle.py를 다시 실행하세요"
    missing = [name for name in REQUIRED_FILES if not (dest / name).is_file()]
    if missing:
        raise RuntimeError(f"POT bundle 필수 파일 누락: {', '.join(missing)}. {hint}")
    build = dest / "server" / "build"
    if (build / POT_GUARD.name).read_bytes() != POT_GUARD.read_bytes():
        raise RuntimeError(f"POT bundle에 검토된 ssak_guard.js가 없습니다. {hint}")
    present = [
        str(path.relative_to(dest))
        for folder, names in ((build, FORBIDDEN_SERVER_FILES),
                              (dest / "server" / "node_modules", FORBIDDEN_NODE_PACKAGES))
        for path in (folder / name for name in names) if path.exists()
    ]
    if present:
        raise RuntimeError("POT bundle에 금지된 파일이 남아 있습니다: " + ", ".join(present))

    files = _bundle_files(dest)
    plugins = {name: digest for name, digest in files.items() if name.startswith("plugin/")}
    if plugins != {str(PLUGIN_PACKAGE / name): digest for name, digest in PLUGIN_FILES.items()}:
        raise RuntimeError(
            f"POT bundle 플러그인이 고정된 bgutil {BGUTIL_VERSION} HTTP 공급자와 다릅니다. {hint}")
    for name, expected in (("node.exe", NODE_EXE_SHA256),
                           ("server/package-lock.json", SERVER_LOCK_SHA256)):
        if files[name] != expected:
            raise RuntimeError(f"POT bundle의 {name} 해시가 고정값과 다릅니다. {hint}")
    version = json.loads((dest / "server" / "package.json").read_text(encoding="utf-8")).get("version")
    if (version != release_lock.bgutil_version
            or f'VERSION = "{release_lock.bgutil_version}"'
            not in (build / "utils.js").read_text(encoding="utf-8")):
        raise RuntimeError(f"POT bundle 서버 버전이 {release_lock.bgutil_version}이 아닙니다. {hint}")
    failures = _node_module_failures(dest / "server")
    if failures:
        raise RuntimeError("POT bundle Node package가 package-lock과 다릅니다: "
                           + "; ".join(failures[:5]) + f". {hint}")

    try:
        manifest = json.loads((dest / MANIFEST_NAME).read_text(encoding="utf-8"))
        recorded, recorded_lock = manifest["files"], manifest["lock"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"POT bundle에 조립 기록({MANIFEST_NAME})이 없습니다. {hint}") from exc
    if recorded_lock != asdict(release_lock):
        raise RuntimeError(f"POT bundle이 다른 release lock으로 만들어졌습니다. {hint}")
    if recorded != files:
        changed = sorted(name for name in recorded.keys() | files.keys()
                         if recorded.get(name) != files.get(name))
        raise RuntimeError(f"POT bundle 파일이 조립 기록과 다릅니다: {', '.join(changed[:5])}. {hint}")


def replace_bundle(staging: Path, dest: Path) -> None:
    """Swap whole folders so files from an older bundle can never survive."""
    previous = staging.with_name("previous")
    _remove_tree(previous)
    if dest.exists():
        _rename_folder(dest, previous)
    try:
        _rename_folder(staging, dest)
    except OSError:
        if previous.exists():
            _rename_folder(previous, dest)
        raise


def _rename_folder(source: Path, target: Path, attempts: int = 20) -> None:
    """백신·색인이 방금 만든 파일을 잠깐 잡고 있으면 Windows 가 폴더 이름 변경을 거부한다."""
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.5)


def main() -> int:
    parser = argparse.ArgumentParser(description="고정된 PO-token side bundle 빌드")
    parser.add_argument("--force", action="store_true",
                        help="기존 potprovider/가 정상이어도 처음부터 다시 만든다")
    parser.add_argument("--release-lock", type=Path, required=True,
                        help="Node/npm과 bgutil source를 고정한 JSON lock")
    args = parser.parse_args()

    lock_path = args.release_lock
    if not lock_path.is_absolute():
        lock_path = ROOT / lock_path
    try:
        release_lock = _load_release_lock(lock_path.resolve())
        git_executable = _require_git()
    except Exception as exc:
        print(f"\n[ERROR] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if DEST.exists() and not args.force:
        try:
            verify_hardened_bundle(DEST, lock_path)
            print(f"  기존 {DEST.name}/ 가 release lock과 일치합니다 — 그대로 사용")
            return 0
        except RuntimeError as exc:
            log(f"기존 번들을 쓰지 않고 새로 만듭니다: {exc}")

    try:
        _remove_tree(WORK)
        STAGING.mkdir(parents=True)
        fetch_node(STAGING, release_lock)
        build_server(STAGING, release_lock, git_executable)
        harden_server(STAGING)
        copy_plugin(STAGING)
        write_manifest(STAGING, release_lock)
        verify_hardened_bundle(STAGING, lock_path)
        replace_bundle(STAGING, DEST)
    except subprocess.CalledProcessError as exc:
        print(
            f"\n[ERROR] 고정 build command 실패 (exit {exc.returncode}). "
            "Git 설치와 release lock을 확인하세요.",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(f"\n[ERROR] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            _remove_tree(WORK)
        except OSError as exc:
            log(f"작업 폴더 정리 실패(다음 실행 때 다시 지웁니다): {exc}")

    size = sum(file.stat().st_size for file in DEST.rglob("*") if file.is_file())
    print(f"\n  완료: {DEST.name}/  ({size / 1048576:.0f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
