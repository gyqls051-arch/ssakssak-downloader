# -*- coding: utf-8 -*-
"""Fail-closed release signing and metadata validation.

This script is intentionally standard-library only.  Release batch files call it
before downloading dependencies, after signing the internal app, from Inno Setup
for Setup/uninstaller signing, and once more for the final canonical artifact.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

ROOT = Path(__file__).resolve().parent
APP_EXE_NAME = "SsakSsakKimchiDownloader.exe"
CANONICAL_SETUP_NAME_FMT = "SsakSsakKimchiDownloader-Setup.exe"
RELEASE_LOCK = ROOT / "requirements-release-win.lock"
BUNDLE_LOCK = ROOT / "bundle-release-lock.json"
# Pin of the source archives that must sit next to the FFmpeg binary on the mirror release:
# {"binary_sha256", "assets": [{"asset", "size", "sha256"}, ...]}. The file is absent until the
# owner uploads every archive.
FFMPEG_SOURCES = ROOT / "ffmpeg-corresponding-sources.json"
# Scheduled runs use the workflow file of the default branch. Raise this value together with
# maintenance.yml whenever that file gains a check the release depends on.
WORKFLOW_CONTRACT = "2026-12-20"
BLOCKER_TOKEN = "RELEASE_BLOCKER"
INSTALLER_INTERNAL_NOTE = " 파일 이름(EULA.txt)은 이전 링크를 유지하려고 그대로 두었습니다."
INSTALLER_INFO_OUT = ROOT / "build" / "installer" / "EULA-installer.txt"
VERSION_RE = re.compile(r"^\d+(?:\.\d+){1,3}$")
SHA1_RE = re.compile(r"^[0-9A-F]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

LEGAL_DOCS = (
    ROOT / "docs" / "EULA.txt",
    ROOT / "docs" / "PRIVACY.md",
    ROOT / "docs" / "THIRD-PARTY-NOTICES.md",
)
RELEASE_INPUTS = LEGAL_DOCS + (
    ROOT / "installer.iss",
    ROOT / "version_info.txt",
)
REQUIRED_LOCK_PACKAGES = frozenset({
    "bgutil-ytdlp-pot-provider",
    "mutagen",
    "pyinstaller",
    "pywebview",
    "yt-dlp",
    "yt-dlp-ejs",
})


class GateError(RuntimeError):
    """A release policy condition was not met."""


@dataclass(frozen=True)
class ReleaseMetadata:
    app_version: str
    file_version: str
    repository: str
    canonical_setup_name: str
    trusted_thumbprints: frozenset[str]


@dataclass(frozen=True)
class SigningConfig:
    signtool: Path
    thumbprint: str
    timestamp_url: str


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise GateError(f"required file is missing or unreadable: {path.relative_to(ROOT)}") from exc


def installer_info_text(source: str) -> str:
    """설치 화면에 보여 줄 안내에서 저장소 파일 이름을 설명하는 내부 메모만 뺀다."""
    if source.count(INSTALLER_INTERNAL_NOTE) != 1:
        raise GateError("docs/EULA.txt must contain exactly one installer internal-note sentence")
    return source.replace(INSTALLER_INTERNAL_NOTE, "", 1)


def write_installer_info() -> Path:
    text = installer_info_text(_read(ROOT / "docs" / "EULA.txt"))
    INSTALLER_INFO_OUT.parent.mkdir(parents=True, exist_ok=True)
    INSTALLER_INFO_OUT.write_text(text, encoding="utf-8")
    print(f"[OK] installer info copy: {INSTALLER_INFO_OUT}")
    return INSTALLER_INFO_OUT


def _literal_assignment(tree: ast.Module, name: str) -> object:
    for node in tree.body:
        target: ast.expr | None = None
        value: ast.expr | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        if isinstance(target, ast.Name) and target.id == name and value is not None:
            try:
                return ast.literal_eval(value)
            except (ValueError, TypeError) as exc:
                raise GateError(f"main.py {name} must be a literal value") from exc
    raise GateError(f"main.py does not define {name}")


def _version_parts(value: object) -> tuple[int, ...]:
    version = str(value or "").strip()
    if VERSION_RE.fullmatch(version) is None:
        raise GateError(f"invalid release version: {version!r}")
    parts = tuple(int(part) for part in version.split("."))
    if any(part > 65535 for part in parts):
        raise GateError(f"PE version component exceeds 65535: {version}")
    return parts


def _four_part_version(value: object) -> str:
    parts = _version_parts(value)
    return ".".join(str(part) for part in parts + (0,) * (4 - len(parts)))


def _versions_equal(left: object, right: object) -> bool:
    a, b = _version_parts(left), _version_parts(right)
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) == b + (0,) * (width - len(b))


def _normalize_thumbprint(value: object) -> str:
    normalized = re.sub(r"\s+", "", str(value or "")).upper()
    if SHA1_RE.fullmatch(normalized) is None:
        raise GateError("certificate thumbprint must be exactly 40 hexadecimal characters")
    return normalized


def _version_tuple_from_resource(text: str, field: str) -> tuple[int, ...]:
    match = re.search(rf"\b{re.escape(field)}\s*=\s*\(([^)]*)\)", text)
    if match is None:
        raise GateError(f"version_info.txt does not define {field}")
    try:
        return tuple(int(piece.strip()) for piece in match.group(1).split(",")
                     if piece.strip())
    except ValueError as exc:
        raise GateError(f"version_info.txt {field} is not numeric") from exc


def _version_string_from_resource(text: str, field: str) -> str:
    match = re.search(
        rf"StringStruct\(\s*['\"]{re.escape(field)}['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)",
        text,
    )
    if match is None:
        raise GateError(f"version_info.txt does not define StringStruct({field})")
    return match.group(1).strip()


def load_metadata() -> ReleaseMetadata:
    try:
        tree = ast.parse(_read(ROOT / "main.py"), filename="main.py")
    except SyntaxError as exc:
        raise GateError(f"main.py cannot be parsed: {exc}") from exc

    app_version = str(_literal_assignment(tree, "APP_VERSION")).strip()
    _version_parts(app_version)
    required_security_flags = {
        "EXTERNAL_ENGINE_LOADING_ENABLED": False,
        "ENGINE_AUTO_UPDATE_ENABLED": False,
        "REMOTE_KILLSWITCH_ENABLED": False,
        "SECURE_YTDLP_TRANSPORT_ENABLED": True,
    }
    for name, expected in required_security_flags.items():
        if _literal_assignment(tree, name) is not expected:
            raise GateError(f"main.py {name} must be literal {expected!r} for release")
    file_version = _four_part_version(app_version)
    repository = str(_literal_assignment(tree, "GITHUB_RELEASE_REPO")).strip()
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None:
        raise GateError("main.py GITHUB_RELEASE_REPO is invalid")
    setup_format = _literal_assignment(tree, "CANONICAL_SETUP_NAME_FMT")
    if setup_format != CANONICAL_SETUP_NAME_FMT:
        raise GateError("main.py canonical Setup filename contract changed")

    raw_trusted = _literal_assignment(tree, "TRUSTED_SIGNER_THUMBPRINTS")
    if not isinstance(raw_trusted, (tuple, list)):
        raise GateError("TRUSTED_SIGNER_THUMBPRINTS must be a literal tuple or list")
    trusted: set[str] = set()
    for item in raw_trusted:
        trusted.add(_normalize_thumbprint(item))

    try:
        version_data = json.loads(_read(ROOT / "version.json"))
    except (ValueError, TypeError) as exc:
        raise GateError("version.json is not valid JSON") from exc
    if not isinstance(version_data, dict):
        raise GateError("version.json root must be an object")
    forbidden_manifest_fields = {
        "min_supported_version", "killswitch", "killswitch_message",
        "download_url", "installer_url", "installer_sha256", "installer_size",
    }
    present_forbidden = sorted(forbidden_manifest_fields.intersection(version_data))
    if present_forbidden:
        raise GateError(
            "unsigned version.json contains privileged fields: "
            + ", ".join(present_forbidden)
        )
    published_version = str(version_data.get("latest_version") or "").strip()
    if not _versions_equal(app_version, published_version):
        raise GateError(
            f"version mismatch: main.py={app_version}, version.json={published_version or '<missing>'}"
        )

    resource = _read(ROOT / "version_info.txt")
    expected_tuple = tuple(int(part) for part in file_version.split("."))
    for field in ("filevers", "prodvers"):
        actual = _version_tuple_from_resource(resource, field)
        if actual != expected_tuple:
            raise GateError(
                f"version_info.txt {field}={actual} does not match {expected_tuple}"
            )
    for field in ("FileVersion", "ProductVersion"):
        actual = _version_string_from_resource(resource, field)
        if not _versions_equal(actual, app_version):
            raise GateError(
                f"version_info.txt {field}={actual} does not match {app_version}"
            )

    canonical = CANONICAL_SETUP_NAME_FMT.format(version=app_version)
    return ReleaseMetadata(
        app_version=app_version,
        file_version=file_version,
        repository=repository,
        canonical_setup_name=canonical,
        trusted_thumbprints=frozenset(trusted),
    )


def _logical_lock_entries(text: str) -> Iterable[str]:
    pending = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        pending = f"{pending} {line}".strip()
        if pending.endswith("\\"):
            pending = pending[:-1].rstrip()
            continue
        yield pending
        pending = ""
    if pending:
        yield pending


def _lock_failures() -> list[str]:
    if not RELEASE_LOCK.is_file():
        return [
            "requirements-release-win.lock is missing; generate and review a complete "
            "Windows/Python 3.13 transitive lock with SHA-256 hashes"
        ]
    text = _read(RELEASE_LOCK)
    failures: list[str] = []
    packages: set[str] = set()
    for entry in _logical_lock_entries(text):
        if entry.startswith("--index-url "):
            if entry != "--index-url https://pypi.org/simple":
                failures.append("release lock may only use https://pypi.org/simple")
            continue
        if entry.startswith("--") or entry.startswith(("-e ", "git+", "http://", "https://")):
            failures.append(f"unsupported or mutable release-lock entry: {entry[:100]}")
            continue
        match = re.match(r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)", entry)
        if match is None:
            failures.append(f"release-lock entry is not exactly pinned: {entry[:100]}")
            continue
        package = re.sub(r"[-_.]+", "-", match.group(1)).lower()
        packages.add(package)
        hashes = re.findall(r"--hash=sha256:([0-9a-fA-F]{64})", entry)
        if not hashes or any(SHA256_RE.fullmatch(value.lower()) is None for value in hashes):
            failures.append(f"release-lock entry has no valid SHA-256 hash: {package}")
    missing = sorted(REQUIRED_LOCK_PACKAGES - packages)
    if missing:
        failures.append("release lock is missing required packages: " + ", ".join(missing))
    return failures


def _engine_contract_failures() -> list[str]:
    """The bundled engine floor and POT compatibility pin must match the exact release lock."""
    failures: list[str] = []
    try:
        tree = ast.parse(_read(ROOT / "main.py"), filename="main.py")
        bundled = str(_literal_assignment(tree, "BUNDLED_ENGINE_VERSION"))
        pot_version = str(_literal_assignment(tree, "POT_PLUGIN_VERSION"))
    except (GateError, SyntaxError) as exc:
        return [f"engine contract constants cannot be parsed: {exc}"]
    lock = _read(RELEASE_LOCK)
    def locked(package: str) -> str:
        match = re.search(rf"^{re.escape(package)}==([^\s]+)", lock, re.M)
        return match.group(1).split()[0] if match else ""
    if bundled != locked("yt-dlp"):
        failures.append("main.py BUNDLED_ENGINE_VERSION must equal the locked yt-dlp version")
    try:
        bundle = json.loads(_read(BUNDLE_LOCK))
        bgutil = str(bundle.get("bgutil_version") or "")
    except (ValueError, TypeError, GateError):
        bgutil = ""
    if pot_version != locked("bgutil-ytdlp-pot-provider") or pot_version != bgutil:
        failures.append("main.py POT_PLUGIN_VERSION must equal the locked bgutil package and bundle versions")
    return failures


def _bundle_lock_failures() -> list[str]:
    if not BUNDLE_LOCK.is_file():
        return ["bundle-release-lock.json is missing"]
    try:
        data = json.loads(_read(BUNDLE_LOCK))
    except (ValueError, TypeError):
        return ["bundle-release-lock.json is not valid JSON"]
    if not isinstance(data, dict):
        return ["bundle-release-lock.json root must be an object"]
    failures: list[str] = []
    expected_url = (
        f"https://nodejs.org/dist/v{data.get('node_version', '')}/"
        f"node-v{data.get('node_version', '')}-win-x64.zip"
    )
    if data.get("node_zip_url") != expected_url:
        failures.append("bundle lock Node.js URL must be the exact versioned nodejs.org win-x64 archive")
    if SHA256_RE.fullmatch(str(data.get("node_zip_sha256") or "").lower()) is None:
        failures.append("bundle lock Node.js archive requires a 64-character SHA-256")
    npm_version = str(data.get("npm_version") or "")
    if VERSION_RE.fullmatch(npm_version) is None:
        failures.append("bundle lock requires an exact npm version from the pinned Node archive")
    if data.get("bgutil_repository") != "https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git":
        failures.append("bundle lock bgutil repository is not the approved exact URL")
    if re.fullmatch(r"[0-9a-f]{40}", str(data.get("bgutil_commit") or "").lower()) is None:
        failures.append("bundle lock bgutil source requires an immutable 40-character commit")
    source = _read(ROOT / "prepare_bundle.py")
    expected_source_fragments = (
        f'NODE_VERSION = "{data.get("node_version", "")}"',
        f'NPM_VERSION = "{data.get("npm_version", "")}"',
        'NODE_ZIP_URL = f"https://nodejs.org/dist/v{NODE_VERSION}/node-v{NODE_VERSION}-win-x64.zip"',
        f'BGUTIL_VERSION = "{data.get("bgutil_version", "")}"',
        f'BGUTIL_REPO = "{data.get("bgutil_repository", "")}"',
    )
    for fragment in expected_source_fragments:
        if fragment not in source:
            failures.append(f"bundle lock does not match prepare_bundle.py: {fragment}")
    for forbidden in ('run(["npm"', 'run(["node"', 'node_modules" / ".bin"',
                      'ENGINE = ROOT / "engine"', "def build_engine"):
        if forbidden in source:
            failures.append(
                f"prepare_bundle.py still permits an unpinned/external toolchain path: {forbidden}")
    required_toolchain_fragments = (
        'node, str(npm_cli), "ci"',
        'node, str(tsc)',
        'node, str(npm_cli), "prune"',
        'NPM_CONFIG_USERCONFIG',
        'NPM_CONFIG_CACHE',
        'harden_server(STAGING)',
        'verify_hardened_bundle(STAGING, lock_path)',
        'replace_bundle(STAGING, DEST)',
    )
    for fragment in required_toolchain_fragments:
        if fragment not in source:
            failures.append(f"prepare_bundle.py is missing pinned toolchain contract: {fragment}")
    return failures


def _pot_guard_failures() -> list[str]:
    """The PO-token server must stay loopback-only, authenticated and app-owned."""
    guard = _read(ROOT / "pot_guard" / "ssak_guard.js")
    app = _read(ROOT / "main.py")
    failures = [
        f"pot_guard/ssak_guard.js is missing security contract: {fragment}"
        for fragment in ('const HOST = "127.0.0.1";', "host: HOST, port: 0",
                         "timingSafeEqual(", "authorized(request.headers.authorization)")
        if fragment not in guard
    ]
    failures += [
        f"pot_guard/ssak_guard.js binds a non-loopback interface: {forbidden}"
        for forbidden in ("0.0.0.0", '"::"') if forbidden in guard
    ]
    if '"ssak_guard.js")' not in app or '"--permission"' not in app:
        failures.append("main.py must start the permission-restricted PO-token guard")
    installer = _read(ROOT / "installer.iss")
    common = _read(ROOT / "installer_common.iss")
    spec = _read(ROOT / "SsakSsakKimchiDownloader.spec")
    if '(str(POT_DIR), "potprovider")' not in spec:
        failures.append("PyInstaller spec must bundle potprovider inside _internal")
    # Unknown files may be videos in current or former download locations.
    if any(token in common for token in ("DelTree", "SweepStale", "DeleteUserData")):
        failures.append("installer_common.iss must preserve unknown files")
    for fragment in (
        "GetSHA256OfFile(", "'# ssak-owned-v1'", "CurUninstallStepChanged", "usUninstall",
        "kept changed file", "PathChainHasReparse", "TreeHasReparse", "PrepareTransitionBackup",
    ):
        if fragment not in common:
            failures.append("installer_common.iss must verify ownership/hash and reparse safety")
    files_section = installer.split("[Files]", 1)[1].split("[", 1)[0] if "[Files]" in installer else ""
    source_lines = [line for line in files_section.splitlines() if line.strip().startswith("Source:")]
    if not source_lines or any("uninsneveruninstall" not in line for line in source_lines):
        failures.append("installer.iss must leave file removal to the hash-verified uninstaller")
    if r'Source: "dist\{#MyDistDir}\*"' not in installer:
        failures.append("installer.iss must install the whole onedir app folder")
    try:
        app_plugins = _literal_assignment(ast.parse(app), "POT_PLUGIN_FILES")
        bundle_plugins = _literal_assignment(
            ast.parse(_read(ROOT / "prepare_bundle.py")), "PLUGIN_FILES")
    except (GateError, SyntaxError) as exc:
        return [*failures, f"PO-token plugin pins cannot be parsed: {exc}"]
    if app_plugins != bundle_plugins:
        failures.append("main.py POT_PLUGIN_FILES must match prepare_bundle.py PLUGIN_FILES")
    return failures


def ffmpeg_source_assets(name: str, sha256: str) -> list[dict]:
    """Every pinned source archive of the FFmpeg binary ZIP ``name``/``sha256``.

    Raises GateError unless the whole list is usable: one bad, repeated or missing part is enough.
    """
    try:
        pin = json.loads(_read(FFMPEG_SOURCES))
        if pin["binary_sha256"] != sha256:
            raise GateError("FFmpeg corresponding source pin belongs to another binary")
        assets = pin["assets"]
        if type(assets) is not list or not assets:
            raise GateError("FFmpeg corresponding source pin lists no archive")
        for item in assets:
            if not (type(item["asset"]) is str and item["asset"]
                    and Path(item["asset"]).name == item["asset"]
                    and type(item["size"]) is int and item["size"] > 0
                    and SHA256_RE.fullmatch(item["sha256"])):
                raise GateError("FFmpeg corresponding source pin has an invalid archive entry")
            if item["asset"].casefold() == name.casefold() or item["sha256"] == sha256:
                raise GateError("FFmpeg corresponding source pin points to the FFmpeg binary itself")
    except (ValueError, KeyError, TypeError) as exc:
        raise GateError("FFmpeg corresponding source pin is malformed") from exc
    for key in ("asset", "sha256"):
        if len({item[key].casefold() for item in assets}) != len(assets):
            raise GateError("FFmpeg corresponding source pin repeats an archive")
    # Split archives are named ...-1of2.tar, ...-2of2.tar: the pin must list every part.
    parts = [tuple(map(int, match.groups())) for item in assets
             if (match := re.search(r"-(\d+)of(\d+)\.", item["asset"]))]
    if parts and set(parts) != {(part, len(assets)) for part in range(1, len(assets) + 1)}:
        raise GateError("FFmpeg corresponding source pin does not list every part of the archive")
    return assets


def publication_failures(environment: Mapping[str, str] = os.environ) -> list[str]:
    """Open items that block publishing a release, but not local builds or tests.

    maintenance.py calls this before it creates a candidate, before it writes to the mirror and
    again before it publishes. It only reads the local pin; maintenance.require_mirrored_sources()
    checks the uploaded files.
    """
    failures: list[str] = []
    app = _read(ROOT / "main.py")
    try:
        tree = ast.parse(app, filename="main.py")
        if _literal_assignment(tree, "EXTERNAL_ENGINE_LOADING_ENABLED") is not False:
            raise GateError("EXTERNAL_ENGINE_LOADING_ENABLED must be literal False")
    except (GateError, SyntaxError) as exc:
        failures.append(f"ENGINE: external download-engine loading must stay disabled for publication: {exc}")
    archive_hash = re.search(
        r'^FFMPEG_ARCHIVE_SHA256 = "([0-9a-f]{64})"', app, re.MULTILINE)
    archive_name = re.search(r'^FFMPEG_ASSET_NAME = "([^"]+)"', app, re.MULTILINE)
    try:
        if archive_hash is None or archive_name is None:
            raise GateError("main.py has no FFmpeg pin")
        ffmpeg_source_assets(archive_name.group(1), archive_hash.group(1))
    except GateError as exc:
        failures.append(
            f"B2: {FFMPEG_SOURCES.name} does not pin the corresponding source archives of the "
            f"mirrored FFmpeg build: {exc} (docs/LICENSE_COMPLIANCE_NOTES.md, section 1)")
    if (environment.get("GITHUB_ACTIONS") == "true"
            and environment.get("SSAK_WORKFLOW_CONTRACT") != WORKFLOW_CONTRACT):
        failures.append(
            "M3: the running workflow file is not the reviewed one; merge "
            ".github/workflows/maintenance.yml to the default branch first")
    return failures


def _ffmpeg_pin_failures() -> list[str]:
    """Require immutable archive and extracted executable pins before release."""
    source = _read(ROOT / "main.py")
    try:
        tree = ast.parse(source, filename="main.py")
        tag = str(_literal_assignment(tree, "FFMPEG_RELEASE_TAG") or "").strip()
        name = str(_literal_assignment(tree, "FFMPEG_ASSET_NAME") or "").strip()
        url = str(_literal_assignment(tree, "FFMPEG_ARCHIVE_URL") or "").strip()
        archive_size = _literal_assignment(tree, "FFMPEG_ARCHIVE_SIZE")
        archive_hash = str(
            _literal_assignment(tree, "FFMPEG_ARCHIVE_SHA256") or "").lower()
        executable_size = _literal_assignment(tree, "FFMPEG_EXECUTABLE_SIZE")
        executable_hash = str(
            _literal_assignment(tree, "FFMPEG_EXECUTABLE_SHA256") or "").lower()
    except (GateError, SyntaxError) as exc:
        return [f"ffmpeg release pin cannot be parsed: {exc}"]

    failures: list[str] = []
    if (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", tag) is None
            or tag.lower() == "latest"):
        failures.append("main.py requires an immutable non-latest FFmpeg release tag")
    if (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,255}\.zip", name) is None
            or Path(name).name != name):
        failures.append("main.py requires an exact FFmpeg ZIP asset name")
    expected_url = (
        f"https://github.com/gyqls051-arch/ssakssak-downloader/releases/download/{tag}/{name}"
    )
    if url != expected_url:
        failures.append("main.py FFmpeg URL must exactly match the immutable tag and asset")
    if not isinstance(archive_size, int) or archive_size <= 0:
        failures.append("main.py FFmpeg ZIP size pin is missing")
    if SHA256_RE.fullmatch(archive_hash) is None:
        failures.append("main.py FFmpeg ZIP SHA-256 pin is missing")
    if not isinstance(executable_size, int) or executable_size <= 0:
        failures.append("main.py extracted FFmpeg EXE size pin is missing")
    if SHA256_RE.fullmatch(executable_hash) is None:
        failures.append("main.py extracted FFmpeg EXE SHA-256 pin is missing")
    for forbidden in ("_fetch_asset_metadata", 'RELEASE_TAG = "latest"',
                      'which("ffmpeg")'):
        if forbidden in source:
            failures.append(f"main.py still contains mutable/unpinned FFmpeg trust: {forbidden}")
    return failures


def static_failures(*, unsigned: bool = False) -> tuple[ReleaseMetadata | None, list[str]]:
    failures: list[str] = []
    try:
        metadata = load_metadata()
    except GateError as exc:
        return None, [str(exc)]

    if not unsigned and not metadata.trusted_thumbprints:
        failures.append(
            "main.py TRUSTED_SIGNER_THUMBPRINTS is empty; signed Authenticode release builds stay blocked"
        )

    for path in LEGAL_DOCS:
        if not path.is_file():
            failures.append(f"required release document is missing: {path.relative_to(ROOT)}")
    for path in RELEASE_INPUTS:
        if path.is_file() and BLOCKER_TOKEN in _read(path):
            failures.append(
                f"unresolved legal/release placeholder in {path.relative_to(ROOT)} ({BLOCKER_TOKEN})"
            )

    if unsigned:
        wrapper = _read(ROOT / "installer-ci.iss").strip()
        if wrapper != '#define UnsignedManualBuild\n#include "installer.iss"':
            failures.append("unsigned installer wrapper must include the unchanged canonical installer")
    installer = _read(ROOT / "installer.iss")
    installer_full = installer + "\n" + _read(ROOT / "installer_common.iss")
    compact_installer = re.sub(r"[ 	]", "", installer_full)
    required_installer_fragments = (
        "#defineMyAppVersion",
        "OutputDir=dist",
        "OutputBaseFilename={#MyOutputBaseFilename}",
        '#defineMyOutputBaseFilename"SsakSsakKimchiDownloader-Setup"',
        "VersionInfoVersion={#MyAppVersion}",
        "VersionInfoProductVersion={#MyAppVersion}",
        "VersionInfoTextVersion={#MyAppVersion}",
        "#ifdefSigned",
        "SignTool=ssak",
        r'Source:"dist\{#MyDistDir}\*"',
        'Source:"LICENSE";DestDir:"{app}"',
        'Source:"BRAND-ASSETS.md";DestDir:"{app}"',
    )
    for fragment in required_installer_fragments:
        if fragment not in compact_installer:
            failures.append(f"installer.iss is missing release contract: {fragment}")
    if re.search(r'^#define\s+MyAppVersion\s+"' + re.escape(metadata.app_version) + r'"', installer, re.MULTILINE) is None:
        failures.append("installer.iss MyAppVersion must match main.py APP_VERSION")
    if re.search(r'^\s*Source:\s*"engine[\/]', installer, re.MULTILINE | re.IGNORECASE):
        failures.append("installer.iss must not install a writable external yt-dlp engine")

    build_script = _read(ROOT / "build.bat")
    spec = _read(ROOT / "SsakSsakKimchiDownloader.spec")
    for fragment in ('"yt_dlp_ejs"', 'collect_data_files("yt_dlp")',
                     'collect_data_files("yt_dlp_ejs")', "exclude_binaries=True", "COLLECT("):
        if fragment not in spec:
            failures.append(f"SsakSsakKimchiDownloader.spec does not bundle the verified engine data: {fragment}")
    for forbidden in ("--collect-all curl_cffi", r"potprovider\ and engine\\",
                      r"potprovider\ / engine\\", "--onefile"):
        if forbidden in build_script or forbidden in spec:
            failures.append(f"build inputs still contain removed runtime input: {forbidden}")

    web = _read(ROOT / "web" / "index.html")
    repository_url = f"https://github.com/{metadata.repository}"
    for label, target in (
        ("Setup", f"releases/download/v{metadata.app_version}/{metadata.canonical_setup_name}"),
        ("release (SHA256SUMS.txt)", f"releases/tag/v{metadata.app_version}"),
        *((path.name, f"blob/v{metadata.app_version}/docs/{path.name}") for path in LEGAL_DOCS),
    ):
        if f'href="{repository_url}/{target}"' not in web:
            failures.append(
                f"web/index.html does not link the canonical v{metadata.app_version} {label}")
    stale = set(re.findall(
        r"(?:/releases/(?:download|tag)/v|/blob/v)(\d+(?:\.\d+)+)", web)
    ) - {metadata.app_version}
    if stale:
        failures.append(
            f"web/index.html still points to other versions: {', '.join(sorted(stale))}")
    for forbidden in (
        "releases/latest/download/SsakSsakKimchiDownloader.exe",
        "설치 불필요",
        "약 41MB",
        "추가 정보 → 실행",
        "서명되지 않은 개인 개발 프로그램",
        "releases/tag/v1.9",
        "/blob/main/docs/",
    ):
        if forbidden in web:
            failures.append(f"web/index.html still contains unsafe/stale guidance: {forbidden}")

    readme = _read(ROOT / "README.md")
    if metadata.canonical_setup_name not in readme:
        failures.append("README.md does not name the current canonical Setup")
    if "dist/SsakSsakKimchiDownloader.exe" in readme:
        failures.append("README.md still presents the raw app EXE as a distribution artifact")

    requirements = _read(ROOT / "requirements.txt")
    if "prepare_potprovider.py" in requirements:
        failures.append("requirements.txt still references nonexistent prepare_potprovider.py")
    if "ENABLE_PLAYWRIGHT = not frozen" in requirements:
        failures.append("requirements.txt still claims Playwright is automatically enabled")

    ui = _read(ROOT / "web_ui" / "index.html")
    for csp_fragment in (
        "default-src 'none'", "img-src 'self' data: blob:",
        "connect-src 'none'", "object-src 'none'", "frame-src 'none'",
    ):
        if csp_fragment not in ui:
            failures.append(f"web_ui CSP is missing release boundary: {csp_fragment}")

    failures.extend(_lock_failures())
    failures.extend(_engine_contract_failures())
    failures.extend(_bundle_lock_failures())
    failures.extend(_pot_guard_failures())
    failures.extend(_ffmpeg_pin_failures())
    return metadata, failures


def _strip_outer_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def signing_config(metadata: ReleaseMetadata) -> tuple[SigningConfig | None, list[str]]:
    failures: list[str] = []
    raw_tool = _strip_outer_quotes(os.environ.get("SIGNTOOL_EXE", ""))
    raw_thumbprint = os.environ.get("SIGN_CERT_SHA1", "")
    timestamp_url = os.environ.get("SIGN_TIMESTAMP_URL", "").strip()

    tool = Path(raw_tool).expanduser() if raw_tool else Path()
    if not raw_tool:
        failures.append("SIGNTOOL_EXE is not set")
    elif not tool.is_file():
        failures.append("SIGNTOOL_EXE does not point to an existing file")

    try:
        thumbprint = _normalize_thumbprint(raw_thumbprint)
    except GateError as exc:
        thumbprint = ""
        failures.append(f"SIGN_CERT_SHA1: {exc}")
    if thumbprint and thumbprint not in metadata.trusted_thumbprints:
        failures.append("SIGN_CERT_SHA1 is not present in main.py TRUSTED_SIGNER_THUMBPRINTS")

    try:
        parsed = urllib.parse.urlsplit(timestamp_url)
        port = parsed.port
    except ValueError:
        parsed, port = urllib.parse.SplitResult("", "", "", "", ""), None
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or (port is not None and port != 443)
        or any(ord(char) < 32 for char in timestamp_url)
    ):
        failures.append("SIGN_TIMESTAMP_URL must be a credential-free HTTPS URL on port 443")

    if failures:
        return None, failures
    return SigningConfig(tool.resolve(), thumbprint, timestamp_url), []


def _print_failures(title: str, failures: Iterable[str]) -> int:
    items = list(dict.fromkeys(failures))
    if not items:
        print(f"[OK] {title}")
        return 0
    print(f"[BLOCKED] {title}", file=sys.stderr)
    for item in items:
        print(f"  - {item}", file=sys.stderr)
    return 2


def run_static_check() -> int:
    _, failures = static_failures()
    return _print_failures("static release contract", failures)


def run_preflight() -> tuple[ReleaseMetadata, SigningConfig] | None:
    metadata, failures = static_failures()
    if metadata is None:
        _print_failures("release preflight", failures)
        return None
    if os.name != "nt":
        failures.append("commercial release builds must run on Windows")
    signer, signer_failures = signing_config(metadata)
    failures.extend(signer_failures)
    if _print_failures("release preflight", failures) != 0 or signer is None:
        return None
    return metadata, signer


def _resolve_file(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise GateError(f"file does not exist: {path}") from exc
    if not resolved.is_file():
        raise GateError(f"not a regular file: {resolved}")
    return resolved


def _run_signtool_verify(path: Path, config: SigningConfig) -> None:
    result = subprocess.run(
        [str(config.signtool), "verify", "/pa", "/all", "/v", str(path)],
        check=False,
    )
    if result.returncode != 0:
        raise GateError(f"SignTool verification failed for {path.name}")


def _authenticode_info(path: Path) -> dict[str, str]:
    script = (
        "$ErrorActionPreference='Stop';"
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
        "$p=$env:SSAK_RELEASE_FILE;"
        "$s=Get-AuthenticodeSignature -LiteralPath $p;"
        "$f=[Diagnostics.FileVersionInfo]::GetVersionInfo($p);"
        "$thumb='';if($s.SignerCertificate){$thumb=$s.SignerCertificate.Thumbprint};"
        "$subject='';if($s.SignerCertificate){$subject=$s.SignerCertificate.Subject};"
        "$timestamp='';if($s.TimeStamperCertificate){$timestamp=$s.TimeStamperCertificate.Thumbprint};"
        "[ordered]@{Status=[string]$s.Status;Thumbprint=[string]$thumb;"
        "Subject=[string]$subject;TimestampThumbprint=[string]$timestamp;"
        "ProductVersion=[string]$f.ProductVersion;FileVersion=[string]$f.FileVersion}"
        "|ConvertTo-Json -Compress"
    )
    env = os.environ.copy()
    env["SSAK_RELEASE_FILE"] = str(path)
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GateError("PowerShell Authenticode verification could not run") from exc
    if result.returncode != 0:
        raise GateError("PowerShell Authenticode verification failed")
    try:
        data = json.loads(result.stdout.strip())
    except (ValueError, TypeError) as exc:
        raise GateError("PowerShell Authenticode result was not valid JSON") from exc
    if not isinstance(data, dict):
        raise GateError("PowerShell Authenticode result was not an object")
    return {str(key): str(value or "").strip() for key, value in data.items()}


def verify_signature(path: Path, metadata: ReleaseMetadata,
                     config: SigningConfig, expected_version: str | None) -> dict[str, str]:
    with path.open("rb") as handle:
        if handle.read(2) != b"MZ":
            raise GateError(f"not a Windows PE executable: {path.name}")
    _run_signtool_verify(path, config)
    info = _authenticode_info(path)
    if info.get("Status") != "Valid":
        raise GateError(f"Authenticode status is not Valid: {info.get('Status') or '<empty>'}")
    actual_thumbprint = re.sub(r"\s+", "", info.get("Thumbprint", "")).upper()
    if actual_thumbprint != config.thumbprint:
        raise GateError("signed file certificate does not match SIGN_CERT_SHA1")
    if actual_thumbprint not in metadata.trusted_thumbprints:
        raise GateError("signed file certificate is not trusted by main.py")
    if not info.get("TimestampThumbprint"):
        raise GateError("signed file has no trusted timestamp certificate")
    if expected_version is not None:
        product_version = info.get("ProductVersion", "")
        if not _versions_equal(product_version, expected_version):
            raise GateError(
                f"ProductVersion mismatch: expected {expected_version}, got {product_version or '<empty>'}"
            )
    return info


def sign_file(path: Path, metadata: ReleaseMetadata, config: SigningConfig) -> None:
    result = subprocess.run(
        [
            str(config.signtool), "sign",
            "/sha1", config.thumbprint,
            "/fd", "SHA256",
            "/tr", config.timestamp_url,
            "/td", "SHA256",
            "/d", "싹싹다운로더",
            "/v",
            str(path),
        ],
        check=False,
    )
    if result.returncode != 0:
        raise GateError(f"SignTool signing failed for {path.name}")
    verify_signature(path, metadata, config, expected_version=None)
    print(f"[OK] signed and verified: {path}")


def verify_release_file(path: Path, kind: str, metadata: ReleaseMetadata,
                        config: SigningConfig) -> None:
    expected_name = APP_EXE_NAME if kind == "app" else metadata.canonical_setup_name
    if path.name != expected_name:
        raise GateError(f"unexpected {kind} filename: {path.name}; expected {expected_name}")
    info = verify_signature(path, metadata, config, metadata.app_version)
    print(
        f"[OK] verified {kind}: {path.name} | ProductVersion={info.get('ProductVersion')} "
        f"| signer={info.get('Subject') or config.thumbprint}"
    )


def finalize(path: Path, metadata: ReleaseMetadata, config: SigningConfig) -> None:
    verify_release_file(path, "setup", metadata, config)
    dist = ROOT / "dist"
    executable_names = sorted(item.name for item in dist.glob("*.exe") if item.is_file())
    if executable_names != [metadata.canonical_setup_name]:
        raise GateError(
            "dist must contain exactly one executable, the canonical Setup; found: "
            + (", ".join(executable_names) or "none")
        )
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    print(f"RELEASE_FILE={path.name}")
    print(f"RELEASE_SIZE={path.stat().st_size}")
    print(f"RELEASE_SHA256={digest}")
    print("[OK] canonical release artifact is ready; publish version.json only after upload verification")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Commercial release fail-closed gate")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("metadata", help="emit validated version values for batch scripts")
    sub.add_parser("check", help="check source release contract without Windows signing tools")
    sub.add_parser("bundle", help="verify potprovider/ against the bundle release lock")
    sub.add_parser("publishable", help="list open items that block publishing a release")
    sub.add_parser("preflight", help="check source, legal, lock, OS, and signer configuration")
    sub.add_parser("installer-info", help="write the user-facing installer notice copy")
    sign = sub.add_parser("sign", help="Authenticode-sign one Inno/PyInstaller file")
    sign.add_argument("--file", required=True)
    verify = sub.add_parser("verify", help="verify one signed app or Setup")
    verify.add_argument("--file", required=True)
    verify.add_argument("--kind", required=True, choices=("app", "setup"))
    final = sub.add_parser("finalize", help="verify the sole canonical dist artifact")
    final.add_argument("--file", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "metadata":
            metadata = load_metadata()
            print(f"APP_VERSION={metadata.app_version}")
            print(f"FILE_VERSION={metadata.file_version}")
            print(f"CANONICAL_SETUP_NAME={metadata.canonical_setup_name}")
            print(f"APP_EXE_NAME={APP_EXE_NAME}")
            return 0
        if args.command == "check":
            return run_static_check()
        if args.command == "bundle":
            import prepare_bundle
            try:
                prepare_bundle.verify_hardened_bundle(ROOT / "potprovider")
            except (OSError, RuntimeError) as exc:
                raise GateError(str(exc)) from exc
            print("[OK] potprovider matches the bundle release lock")
            return 0
        if args.command == "publishable":
            return _print_failures("release publication", publication_failures())
        if args.command == "installer-info":
            write_installer_info()
            return 0

        ready = run_preflight()
        if ready is None:
            return 2
        metadata, config = ready
        if args.command == "preflight":
            return 0
        path = _resolve_file(args.file)
        if args.command == "sign":
            sign_file(path, metadata, config)
        elif args.command == "verify":
            verify_release_file(path, args.kind, metadata, config)
        elif args.command == "finalize":
            finalize(path, metadata, config)
        return 0
    except GateError as exc:
        print(f"[BLOCKED] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
