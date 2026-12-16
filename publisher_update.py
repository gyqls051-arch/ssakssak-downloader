"""Publisher-authenticated whole-app and manually approved download-engine updates."""
from __future__ import annotations
import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

PRODUCT = 'SsakSsakKimchiDownloader'
REPOSITORY = 'gyqls051-arch/ssakssak-downloader'
PUBLIC_KEY = '5d9364edec6f4771e015aae0837e781ec3646fbdbaa984ea3ce7e0e853bc5f61'
CHANNEL_URL = f'https://raw.githubusercontent.com/{REPOSITORY}/main/updates/stable.json'
ENGINE_CHANNEL_URL = f'https://raw.githubusercontent.com/{REPOSITORY}/main/updates/engine.json'
MANIFEST_LIMIT = 16384
ENGINE_MANIFEST_LIMIT = 32768
ENGINE_MANIFEST_TTL = 180 * 86400
ENGINE_MAX_WHEEL = 40 * 1024 * 1024
ENGINE_MAX_MEMBERS = 4000
ENGINE_MAX_UNCOMPRESSED = 160 * 1024 * 1024
ENGINE_MAX_MEMBER_BYTES = 32 * 1024 * 1024
MAX_SIZE = 400 * 1024 * 1024
CHECK_SECONDS = 12 * 3600


def canonical(body):
    return json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')


def sign_manifest(body, key):
    signature = base64.b64encode(key.sign(canonical(body))).decode('ascii')
    return canonical({'payload': body, 'signature': signature})


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result: raise ValueError('Duplicate manifest field')
        result[name] = value
    return result


def version_tuple(value):
    if not isinstance(value, str) or re.fullmatch(r'[0-9]{1,5}(?:\.[0-9]{1,5}){1,3}', value) is None:
        raise ValueError('Invalid version')
    parts = tuple(int(n) for n in value.split('.'))
    if any(n > 65535 for n in parts): raise ValueError('Invalid Windows version')
    return parts + (0,) * (4 - len(parts))


@dataclass(frozen=True)
class VerifiedRelease:
    version: str
    size: int
    sha256: str
    raw: bytes
    issued: int

    @property
    def name(self): return f'{PRODUCT}-Setup-v{self.version}.exe'

    @property
    def url(self): return f'https://github.com/{REPOSITORY}/releases/download/v{self.version}/{self.name}'


def verify_manifest(raw, current, *, minimum=None, public_key=PUBLIC_KEY, now=None):
    if not isinstance(raw, bytes) or len(raw) > MANIFEST_LIMIT: raise ValueError('Manifest too large')
    try:
        envelope = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        if set(envelope) != {'payload', 'signature'}: raise ValueError('Invalid envelope')
        body = envelope['payload']
        signature = base64.b64decode(envelope['signature'], validate=True)
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key)).verify(signature, canonical(body))
    except (InvalidSignature, TypeError, KeyError, UnicodeError) as exc:
        raise ValueError('Publisher signature rejected') from exc
    if not isinstance(body, dict) or set(body) != {'schema','product','version','issued','expires','size','sha256','source'}:
        raise ValueError('Invalid manifest fields')
    clock = int(time.time()) if now is None else now
    if type(body['schema']) is not int or body['schema'] != 1 or body['product'] != PRODUCT:
        raise ValueError('Wrong update product/schema')
    issued, expires = body['issued'], body['expires']
    if type(issued) is not int or type(expires) is not int or not issued <= clock + 300 or not clock < expires <= issued + 8*86400:
        raise ValueError('Expired or future manifest')
    version = body['version']
    if version_tuple(version) <= version_tuple(current): raise ValueError('Update is not newer')
    if minimum and version_tuple(version) < version_tuple(minimum): raise ValueError('Update replay rejected')
    size = body['size']
    if type(size) is not int or not 5*1024*1024 <= size <= MAX_SIZE: raise ValueError('Invalid update size')
    if not isinstance(body['sha256'], str) or re.fullmatch('[a-f0-9]{64}',body['sha256']) is None:
        raise ValueError('Invalid update digest')
    if not isinstance(body['source'], str) or re.fullmatch('[a-f0-9]{40}',body['source']) is None:
        raise ValueError('Invalid source revision')
    return VerifiedRelease(version, size, body['sha256'], raw, issued)


@dataclass(frozen=True)
class EngineComponent:
    name: str
    version: str
    url: str
    filename: str
    size: int
    sha256: str


@dataclass(frozen=True)
class VerifiedEngine:
    version: str
    components: dict
    requires: dict
    raw: bytes
    issued: int


@dataclass(frozen=True)
class WheelInspection:
    files: dict
    python_requires: str
    requires_dist: tuple
    ejs_pin: str
    vendor_version: str
    vendor_hashes: dict
    script_hashes: dict
    node_min: tuple | None


def _package_key(name):
    return re.sub(r'[-_.]+', '-', str(name).lower())


def _wheel_package(name):
    return re.sub(r'[-_.]+', '_', str(name).lower())


def verify_engine_manifest(raw, current, *, minimum=None, public_key=PUBLIC_KEY, now=None, enforce_expiry=True):
    """Verify the publisher-signed exact yt-dlp/yt-dlp-ejs wheel set."""
    if not isinstance(raw, bytes) or len(raw) > ENGINE_MANIFEST_LIMIT: raise ValueError('Engine manifest too large')
    try:
        envelope = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        if set(envelope) != {'payload', 'signature'}: raise ValueError('Invalid envelope')
        body = envelope['payload']
        signature = base64.b64decode(envelope['signature'], validate=True)
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key)).verify(signature, canonical(body))
    except (InvalidSignature, TypeError, KeyError, UnicodeError, ValueError) as exc:
        raise ValueError('Publisher engine signature rejected') from exc
    required = {'schema','type','product','version','issued','expires','source','requires','components'}
    if not isinstance(body, dict) or set(body) != required: raise ValueError('Invalid engine manifest fields')
    clock = int(time.time()) if now is None else now
    if type(body['schema']) is not int or body['schema'] != 2 or body['type'] != 'download-engine' or body['product'] != PRODUCT:
        raise ValueError('Wrong engine product/schema')
    issued, expires = body['issued'], body['expires']
    if type(issued) is not int or type(expires) is not int or not issued <= clock + 300:
        raise ValueError('Future engine manifest')
    if not issued < expires <= issued + ENGINE_MANIFEST_TTL or enforce_expiry and clock >= expires:
        raise ValueError('Expired engine manifest')
    version = body['version']
    if version_tuple(version) < version_tuple(current): raise ValueError('Engine downgrade rejected')
    if minimum and version_tuple(version) < version_tuple(minimum): raise ValueError('Engine replay rejected')
    source = body['source']
    if not isinstance(source, dict) or set(source) != {'repo','commit'} or source['repo'] != REPOSITORY:
        raise ValueError('Invalid engine source')
    if not isinstance(source['commit'], str) or re.fullmatch('[a-f0-9]{40}',source['commit']) is None:
        raise ValueError('Invalid engine source revision')
    requires = body['requires']
    if not isinstance(requires, dict) or set(requires) != {'bgutil'}:
        raise ValueError('Invalid engine requirements')
    version_tuple(requires['bgutil'])
    entries = body['components']
    if not isinstance(entries, list) or len(entries) != 2: raise ValueError('Invalid engine components')
    components = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {'name','version','url','filename','size','sha256'}:
            raise ValueError('Invalid engine component fields')
        name = entry['name']
        if name not in {'yt-dlp','yt-dlp-ejs'} or name in components: raise ValueError('Invalid engine component')
        component_version = entry['version']
        version_tuple(component_version)
        if name == 'yt-dlp' and component_version != version: raise ValueError('Engine version mismatch')
        size = entry['size']
        if type(size) is not int or not 0 < size <= ENGINE_MAX_WHEEL: raise ValueError('Invalid engine wheel size')
        if not isinstance(entry['sha256'], str) or re.fullmatch('[a-f0-9]{64}',entry['sha256']) is None:
            raise ValueError('Invalid engine wheel digest')
        filename = entry['filename']
        stem = _wheel_package(name) + '-' + component_version + '-'
        if not isinstance(filename, str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*\.whl',filename) is None or not filename.startswith(stem):
            raise ValueError('Invalid engine wheel filename')
        url = entry['url']
        try:
            url.encode('ascii')
            parts = urllib.parse.urlsplit(url)
            port = parts.port
        except (UnicodeError, ValueError) as exc:
            raise ValueError('Invalid engine wheel URL') from exc
        if not isinstance(url, str) or parts.scheme != 'https' or parts.hostname != 'files.pythonhosted.org' or port not in (None, 443):
            raise ValueError('Untrusted engine wheel URL')
        if parts.username or parts.password or parts.query or parts.fragment or not parts.path.endswith('/' + filename):
            raise ValueError('Untrusted engine wheel URL')
        components[name] = EngineComponent(name, component_version, url, filename, size, entry['sha256'])
    if set(components) != {'yt-dlp','yt-dlp-ejs'}: raise ValueError('Incomplete engine components')
    return VerifiedEngine(version, components, dict(requires), raw, issued)


def _numeric_parts(value):
    return tuple(int(part) for part in str(value).split('.'))


def _compare_numeric(left, right):
    width = max(len(left), len(right))
    left += (0,) * (width - len(left))
    right += (0,) * (width - len(right))
    return (left > right) - (left < right)


def python_spec_allows(spec, version):
    """Small strict Requires-Python evaluator for the simple specifiers dependencies use."""
    if spec is None or not str(spec).strip(): return True
    try:
        current = _numeric_parts(version) if isinstance(version, str) else tuple(version)
    except (TypeError, ValueError):
        return False
    for item in str(spec).split(','):
        match = re.fullmatch(r'\s*(>=|<=|==|!=|>|<)\s*([0-9]+(?:\.[0-9]+){0,3})(\.\*)?\s*', item)
        if not match: return False
        op, base, star = match.group(1), _numeric_parts(match.group(2)), match.group(3)
        if star:
            if op not in ('==','!='): return False
            same = current[:len(base)] == base
            if op == '==' and not same or op == '!=' and same: return False
            continue
        comparison = _compare_numeric(current, base)
        if op == '==' and comparison != 0: return False
        if op == '!=' and comparison == 0: return False
        if op == '>=' and comparison < 0: return False
        if op == '<=' and comparison > 0: return False
        if op == '>' and comparison <= 0: return False
        if op == '<' and comparison >= 0: return False
    return True


def _metadata_fields(text):
    fields, requires, current = {}, [], None
    for line in text.splitlines():
        if line.startswith((' ', '\t')) and current:
            addition = ' ' + line.strip()
            if current == 'requires-dist' and requires: requires[-1] += addition
            elif current in fields: fields[current] += addition
            continue
        if ':' not in line:
            current = None
            continue
        key, value = line.split(':', 1)
        current = key.strip().lower()
        value = value.strip()
        if current == 'requires-dist': requires.append(value)
        elif current not in fields: fields[current] = value
    return fields, tuple(requires)


def _zip_link(info):
    mode = (info.external_attr >> 16) & 0xffff
    return stat.S_IFMT(mode) == stat.S_IFLNK


def _wheel_parts(name):
    if not isinstance(name, str) or not name or '\\' in name or '\x00' in name or name.startswith('/'):
        raise ValueError('Unsafe wheel path')
    if re.match(r'^[A-Za-z]:',name): raise ValueError('Unsafe wheel path')
    parts = name.split('/')
    reserved = {'CON','PRN','AUX','NUL',*(f'COM{n}' for n in range(1, 10)),*(f'LPT{n}' for n in range(1, 10))}
    if any(not part or part in ('.','..') or part.endswith((' ','.')) or part.split('.')[0].upper() in reserved for part in parts):
        raise ValueError('Unsafe wheel path')
    if any(ch in '<>:"|?*' or ord(ch) < 32 for part in parts for ch in part):
        raise ValueError('Unsafe wheel path')
    return parts


def _read_wheel_bytes(archive, name, limit=ENGINE_MAX_MEMBER_BYTES):
    try:
        info = archive.getinfo(name)
        if info.file_size > limit: raise ValueError('Oversized wheel member')
        return archive.read(name)
    except KeyError as exc:
        raise ValueError('Required wheel file missing') from exc
    except (zipfile.BadZipFile, RuntimeError, EOFError) as exc:
        raise ValueError('Unreadable wheel member') from exc


def _read_wheel_text(archive, name, limit=1024*1024):
    try:
        return _read_wheel_bytes(archive, name, limit).decode('utf-8')
    except UnicodeError as exc:
        raise ValueError('Unreadable wheel metadata') from exc


def inspect_wheel(blob, component):
    """Validate a signed wheel byte-for-byte and inventory only its importable package tree."""
    if not isinstance(blob, bytes) or len(blob) != component.size: raise ValueError('Engine wheel size mismatch')
    if hashlib.sha256(blob).hexdigest() != component.sha256: raise ValueError('Engine wheel digest mismatch')
    try:
        archive = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile as exc:
        raise ValueError('Invalid engine wheel') from exc
    infos = archive.infolist()
    if len(infos) > ENGINE_MAX_MEMBERS: raise ValueError('Too many wheel members')
    package = _wheel_package(component.name)
    base = f'{package}-{component.version}'
    allowed = {package, base + '.dist-info', base + '.data'}
    seen, files, total = set(), {}, 0
    for info in infos:
        parts = _wheel_parts(info.filename)
        key = info.filename.casefold()
        if key in seen: raise ValueError('Duplicate wheel member')
        seen.add(key)
        if parts[0] not in allowed: raise ValueError('Unexpected wheel member')
        if info.flag_bits & 0x1 or _zip_link(info): raise ValueError('Unsafe wheel member')
        if info.is_dir(): continue
        if '__pycache__' in parts or info.filename.endswith(('.pyc','.pyo')): raise ValueError('Compiled wheel member rejected')
        if type(info.file_size) is not int or info.file_size > ENGINE_MAX_MEMBER_BYTES: raise ValueError('Oversized wheel member')
        total += info.file_size
        if total > ENGINE_MAX_UNCOMPRESSED: raise ValueError('Wheel expands too much')
        if parts[0] != package: continue
        digest = hashlib.sha256()
        read = 0
        try:
            with archive.open(info) as stream:
                for chunk in iter(lambda: stream.read(1024*1024), b''):
                    read += len(chunk)
                    digest.update(chunk)
        except (zipfile.BadZipFile, RuntimeError, EOFError) as exc:
            raise ValueError('Unreadable wheel member') from exc
        if read != info.file_size: raise ValueError('Wheel member size mismatch')
        files[info.filename] = (info.file_size, digest.hexdigest())
    metadata_name = base + '.dist-info/METADATA'
    if metadata_name not in {info.filename for info in infos}: raise ValueError('Wheel metadata missing')
    fields, requires_dist = _metadata_fields(_read_wheel_text(archive, metadata_name))
    if _package_key(fields.get('name','')) != _package_key(component.name) or fields.get('version') != component.version:
        raise ValueError('Wheel package metadata mismatch')
    expected_license = {'yt-dlp': 'unlicense', 'yt-dlp-ejs': 'unlicense and mit and isc'}[component.name]
    license_expression = re.sub(r'\s+', ' ', fields.get('license-expression','').strip()).lower()
    if license_expression != expected_license:
        raise ValueError('Engine license contract changed')
    python_requires = fields.get('requires-python','')
    if not python_spec_allows(python_requires, tuple(__import__('sys').version_info[:3])):
        raise ValueError('Engine does not support this Python')
    mandatory, pins = [], set()
    for requirement in requires_dist:
        spec, _, marker = requirement.partition(';')
        name_match = re.match(r'\s*([A-Za-z0-9_.-]+)', spec)
        if not name_match: raise ValueError('Unreadable wheel dependency')
        if not marker.strip() or 'extra' not in marker.lower(): mandatory.append(requirement)
        pin = re.fullmatch(r'\s*yt-dlp-ejs\s*==\s*([0-9]+(?:\.[0-9]+){1,3})\s*', spec)
        if pin and re.search(r'extra\s*==\s*["\']pin["\']', marker, re.I): pins.add(pin.group(1))
    if mandatory: raise ValueError('Engine has a new mandatory dependency')
    ejs_pin = pins.pop() if len(pins) == 1 else ''
    vendor_version, vendor_hashes, script_hashes, node_min = '', {}, {}, None
    if component.name == 'yt-dlp':
        if not ejs_pin: raise ValueError('Engine does not pin its JavaScript helper')
        version_text = _read_wheel_text(archive, package + '/version.py', 65536)
        found = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', version_text, re.M)
        if not found or found.group(1) != component.version: raise ValueError('Engine embedded version mismatch')
        info_name = package + '/extractor/youtube/jsc/_builtin/vendor/_info.py'
        info_text = _read_wheel_text(archive, info_name, 65536)
        vendor = re.search(r'^VERSION\s*=\s*["\']([0-9]+(?:\.[0-9]+){1,3})["\']', info_text, re.M)
        if not vendor: raise ValueError('JavaScript helper version missing')
        vendor_version = vendor.group(1)
        vendor_hashes = dict(re.findall(r'^    ["\']([^"\']+\.js)["\']:\s*["\']([a-f0-9]{128})["\']', info_text, re.M))
        needed = {'yt.solver.core.js','yt.solver.core.min.js','yt.solver.lib.js','yt.solver.lib.min.js','yt.solver.deno.lib.js','yt.solver.bun.lib.js'}
        if set(vendor_hashes) != needed: raise ValueError('JavaScript helper hashes incomplete')
        shipped = 0
        for filename in sorted(needed):
            member = package + '/extractor/youtube/jsc/_builtin/vendor/' + filename
            if member not in files:
                continue
            data = _read_wheel_bytes(archive, member)
            if hashlib.sha3_512(data).hexdigest() != vendor_hashes[filename]:
                raise ValueError('Bundled JavaScript helper hash mismatch')
            shipped += 1
        if 'yt.solver.core.js' not in files and shipped == 0:
            raise ValueError('Bundled JavaScript helper missing')
        runtime_text = _read_wheel_text(archive, package + '/utils/_jsruntime.py', 262144)
        node = re.search(r'class NodeJsRuntime\b.*?MIN_SUPPORTED_VERSION\s*=\s*\(\s*([0-9]+)\s*,\s*([0-9]+)\s*,\s*([0-9]+)\s*\)', runtime_text, re.S)
        if node: node_min = tuple(int(node.group(n)) for n in (1, 2, 3))
    elif component.name == 'yt-dlp-ejs':
        version_text = _read_wheel_text(archive, package + '/_version.py', 65536)
        found = re.search(r'^__version__\s*=\s*version\s*=\s*["\']([^"\']+)["\']', version_text, re.M)
        if not found or found.group(1) != component.version: raise ValueError('JavaScript helper embedded version mismatch')
        for filename in ('core.min.js','lib.min.js'):
            member = package + '/yt/solver/' + filename
            data = _read_wheel_bytes(archive, member)
            script_hashes['yt.solver.' + filename] = hashlib.sha3_512(data).hexdigest()
    if not files: raise ValueError('Wheel has no package files')
    return WheelInspection(files, python_requires, requires_dist, ejs_pin, vendor_version, vendor_hashes, script_hashes, node_min)


def validate_engine_pair(yt_inspection, ejs_inspection, components):
    """Require the exact dependency coupling yt-dlp declares, plus matching solver scripts."""
    ejs_version = components['yt-dlp-ejs'].version
    if yt_inspection.ejs_pin != ejs_version: raise ValueError('Engine/helper dependency mismatch')
    if version_tuple(yt_inspection.vendor_version)[:2] != version_tuple(ejs_version)[:2]:
        raise ValueError('JavaScript helper version mismatch')
    for filename in ('yt.solver.core.min.js','yt.solver.lib.min.js'):
        if ejs_inspection.script_hashes.get(filename) != yt_inspection.vendor_hashes.get(filename):
            raise ValueError('JavaScript helper content mismatch')
    if yt_inspection.node_min is None: raise ValueError('Node runtime requirement missing')


def extract_wheel(blob, component, inspection, payload_root):
    """Extract only the pre-inventoried package tree into a new staging directory."""
    check = inspect_wheel(blob, component)
    if check.files != inspection.files: raise ValueError('Wheel inspection changed')
    root = Path(payload_root)
    if not root.is_dir(): raise ValueError('Engine staging directory missing')
    archive = zipfile.ZipFile(io.BytesIO(blob))
    for relative, (size, digest) in sorted(inspection.files.items()):
        target = root.joinpath(*relative.split('/'))
        target.parent.mkdir(parents=True, exist_ok=True)
        written = hashlib.sha256()
        try:
            with archive.open(relative) as source, target.open('xb') as output:
                for chunk in iter(lambda: source.read(1024*1024), b''):
                    output.write(chunk)
                    written.update(chunk)
                output.flush()
                os.fsync(output.fileno())
        except (zipfile.BadZipFile, RuntimeError, EOFError, OSError) as exc:
            raise ValueError('Engine extraction failed') from exc
        if target.stat().st_size != size or written.hexdigest() != digest:
            raise ValueError('Extracted engine file mismatch')


def _reparse(path):
    try:
        path = Path(path)
        return path.is_symlink() or bool(getattr(path.stat(), 'st_file_attributes', 0) & 0x400)
    except OSError:
        return True


def verify_installed_engine(root, *, expected_version=None, minimum=None, public_key=PUBLIC_KEY, enforce_expiry=False):
    """Re-verify the complete on-disk engine payload before importing it."""
    root = Path(root)
    if _reparse(root) or _reparse(root.parent) or _reparse(root.parent.parent): raise ValueError('Unsafe engine path')
    try:
        names = sorted(item.name for item in root.iterdir())
    except OSError as exc:
        raise ValueError('Engine directory missing') from exc
    if names != ['artifacts','manifest.json','payload']: raise ValueError('Engine directory incomplete')
    manifest_path = root / 'manifest.json'
    if _reparse(manifest_path) or not manifest_path.is_file(): raise ValueError('Unsafe engine manifest path')
    raw = manifest_path.read_bytes()
    if len(raw) > ENGINE_MANIFEST_LIMIT: raise ValueError('Engine manifest too large')
    verified = verify_engine_manifest(raw, '0.0', minimum=minimum, public_key=public_key, enforce_expiry=enforce_expiry)
    if expected_version and verified.version != expected_version: raise ValueError('Engine version mismatch')
    artifact_root, payload = root / 'artifacts', root / 'payload'
    if _reparse(artifact_root) or _reparse(payload) or not artifact_root.is_dir() or not payload.is_dir():
        raise ValueError('Unsafe engine directory')
    artifacts = sorted(item.name for item in artifact_root.iterdir())
    expected_names = sorted(component.filename for component in verified.components.values())
    if artifacts != expected_names: raise ValueError('Engine artifacts incomplete')
    inspections = {}
    for component in verified.components.values():
        artifact = artifact_root / component.filename
        if _reparse(artifact) or not artifact.is_file() or artifact.stat().st_size > ENGINE_MAX_WHEEL:
            raise ValueError('Unsafe engine artifact')
        inspections[component.name] = inspect_wheel(artifact.read_bytes(), component)
    validate_engine_pair(inspections['yt-dlp'], inspections['yt-dlp-ejs'], verified.components)
    expected_files, expected_dirs = {}, set()
    for component in verified.components.values():
        for relative, value in inspections[component.name].files.items():
            expected_files[relative] = value
            parts = relative.split('/')[:-1]
            for index in range(1, len(parts) + 1): expected_dirs.add('/'.join(parts[:index]))
    actual_files, actual_dirs = set(), set()
    for current, dirs, files in os.walk(payload, followlinks=False):
        current = Path(current)
        if _reparse(current): raise ValueError('Unsafe engine payload')
        for directory in dirs:
            path = current / directory
            if _reparse(path): raise ValueError('Unsafe engine payload')
            actual_dirs.add(path.relative_to(payload).as_posix())
        for filename in files:
            path = current / filename
            if _reparse(path) or not path.is_file(): raise ValueError('Unsafe engine payload')
            relative = path.relative_to(payload).as_posix()
            if relative not in expected_files: raise ValueError('Unexpected engine payload file')
            size, expected_digest = expected_files[relative]
            if path.stat().st_size != size: raise ValueError('Engine payload size mismatch')
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024*1024), b''): digest.update(chunk)
            if digest.hexdigest() != expected_digest: raise ValueError('Engine payload digest mismatch')
            actual_files.add(relative)
    if actual_files != set(expected_files) or actual_dirs != expected_dirs:
        raise ValueError('Engine payload incomplete')
    return verified


def verify_file(path, release):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size != release.size:
        raise ValueError('Update size/path mismatch')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        if stream.read(2) != b'MZ': raise ValueError('Update is not a PE file')
        stream.seek(0)
        for chunk in iter(lambda: stream.read(1024*1024), b''): digest.update(chunk)
    if digest.hexdigest() != release.sha256: raise ValueError('Update digest mismatch')


def atomic_json(path, value):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.state-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(canonical(value)); stream.flush(); os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class PublisherUpdater:
    def __init__(self, current, root, open_url, *, public_key=PUBLIC_KEY):
        self.current, self.root, self.open_url, self.public_key = current, Path(root), open_url, public_key

    def state(self):
        try:
            value = json.loads((self.root/'state.json').read_text(encoding='utf-8'))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError): return {}

    def check(self):
        with self.open_url(CHANNEL_URL) as response: raw = response.read(MANIFEST_LIMIT+1)
        try:
            release = verify_manifest(raw, self.current, minimum=self.state().get('highest'), public_key=self.public_key)
        except ValueError as exc:
            # A valid current release means there is simply nothing to install.
            if str(exc) == 'Update is not newer': return None
            raise
        state = self.state()
        if state.get('failed') == release.version: return None
        state['highest'] = release.version
        atomic_json(self.root/'state.json', state)
        return release

    def download(self, release, cancelled=lambda: False, on_progress=None):
        self.root.mkdir(parents=True, exist_ok=True)
        self.prune_cache()
        directory = Path(tempfile.mkdtemp(prefix='verified-', dir=self.root))
        target = directory/release.name
        started = time.monotonic()
        try:
            with self.open_url(release.url) as response, target.open('xb') as output:
                total = 0
                while True:
                    if cancelled() or time.monotonic()-started > 300: raise ValueError('Update cancelled/timed out')
                    chunk = response.read(256*1024)
                    if not chunk: break
                    total += len(chunk)
                    if total > release.size: raise ValueError('Oversized update')
                    output.write(chunk)
                    if on_progress is not None:
                        on_progress(total, release.size)
                output.flush(); os.fsync(output.fileno())
            verify_file(target, release)
            atomic_json(directory/'manifest.json',json.loads(release.raw))
            # Expiry and signature are checked again immediately before execution too.
            return target
        except Exception:
            target.unlink(missing_ok=True)
            directory.rmdir()
            raise

    def prune_cache(self):
        """Keep two recent authenticated caches/backups, plus the next download."""
        owned=[]
        if self.root.is_symlink() or getattr(self.root.stat(),'st_file_attributes',0)&1024:
            raise ValueError('Reparse update cache')
        for directory in self.root.glob('verified-*'):
            if not directory.is_dir() or directory.is_symlink():continue
            try:
                raw=(directory/'manifest.json').read_bytes();body=json.loads(raw)['payload']
                verify_manifest(raw,'0.0',public_key=self.public_key,now=body['issued'])
                if any(p.is_symlink() or getattr(p.stat(),'st_file_attributes',0)&1024 for p in [directory,*directory.rglob('*')]):continue
                if directory.resolve().parent!=self.root.resolve():continue
                owned.append(directory)
            except (OSError,ValueError,KeyError,TypeError):continue
        for directory in sorted(owned,key=lambda p:p.stat().st_mtime,reverse=True)[2:]:
            shutil.rmtree(directory)

    def launch_helper(self, setup, release, executable):
        release = verify_manifest(release.raw, self.current, minimum=self.state().get('highest'), public_key=self.public_key)
        verify_file(setup, release)
        executable = Path(executable).resolve(strict=True)
        if executable.name != PRODUCT+'.exe': raise ValueError('Unexpected installed executable')
        directory = Path(setup).parent
        ticket = directory/'ticket.json'
        atomic_json(ticket, {'manifest':json.loads(release.raw), 'current':self.current,
                             'install':str(executable.parent), 'parent':os.getpid()})
        helper = directory/'update-helper.exe'
        shutil.copyfile(executable, helper)
        env = os.environ.copy(); env['PYINSTALLER_RESET_ENVIRONMENT']='1'
        process=subprocess.Popen([str(helper),'--apply-publisher-update',str(ticket)],env=env,
                                 creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),close_fds=True)
        deadline=time.monotonic()+25
        while time.monotonic()<deadline:
            if (directory/'ready').is_file(): return
            if process.poll() is not None: raise RuntimeError('Update helper could not start')
            time.sleep(.1)
        process.terminate()
        raise RuntimeError('Update helper readiness timed out')


@contextlib.contextmanager
def deny_write_lock(path):
    """Prevent replacing a verified installer while Windows opens its image."""
    if os.name != 'nt':
        with Path(path).open('rb'): yield
        return
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
    kernel.CreateFileW.restype=wintypes.HANDLE
    kernel.CloseHandle.argtypes=[wintypes.HANDLE]
    handle = kernel.CreateFileW(str(Path(path).resolve()),0x80000000,1,None,3,0x200000,None)
    if handle == wintypes.HANDLE(-1).value: raise OSError('Cannot lock verified update')
    try: yield
    finally: kernel.CloseHandle(handle)


def apply_ticket(ticket_path):
    """Owned detached helper: wait, verify, back up owned files, install, probe, rollback."""
    import ctypes
    ticket_path=Path(ticket_path).resolve(strict=True)
    ticket=json.loads(ticket_path.read_text(encoding='utf-8'))
    release=verify_manifest(canonical(ticket['manifest']),ticket['current'])
    install=Path(ticket['install'])
    if not install.is_absolute() or install.is_symlink(): raise ValueError('Invalid install directory')
    exe=install/(PRODUCT+'.exe')
    if not exe.is_file() or exe.is_symlink(): raise ValueError('Missing original application')
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.OpenProcess.restype=ctypes.c_void_p
    parent=kernel.OpenProcess(0x100000|0x1000,False,int(ticket['parent']))
    if not parent: raise ValueError('Update parent is unavailable')
    try:
        size=ctypes.c_ulong(32768); image=ctypes.create_unicode_buffer(size.value)
        kernel.QueryFullProcessImageNameW.argtypes=[ctypes.c_void_p,ctypes.c_ulong,ctypes.c_wchar_p,ctypes.POINTER(ctypes.c_ulong)]
        if not kernel.QueryFullProcessImageNameW(parent,0,image,ctypes.byref(size)) or Path(image.value).resolve()!=exe.resolve():
            raise ValueError('Update parent does not own this installation')
        (ticket_path.parent/'ready').write_text('ready',encoding='ascii')
        kernel.WaitForSingleObject.argtypes=[ctypes.c_void_p,ctypes.c_ulong]
        if kernel.WaitForSingleObject(parent,30000)!=0: raise ValueError('Application did not become idle/exit')
    finally:
        kernel.CloseHandle.argtypes=[ctypes.c_void_p]; kernel.CloseHandle(parent)
    setup=ticket_path.parent/release.name
    backup=ticket_path.parent/'previous'; backup.mkdir()
    owned=[PRODUCT+'.exe','potprovider','docs']
    backup_complete=False
    env=os.environ.copy(); env['PYINSTALLER_RESET_ENVIRONMENT']='1'
    state_path=ticket_path.parent.parent/'state.json'
    try:
        for name in owned:
            source=install/name
            for entry in [source, *source.rglob('*')] if source.is_dir() else [source]:
                if entry.is_symlink() or (entry.exists() and getattr(entry.stat(),'st_file_attributes',0)&1024):
                    raise ValueError('Reparse point in installed payload')
            if source.is_dir(): shutil.copytree(source,backup/name)
            elif source.is_file(): shutil.copy2(source,backup/name)
        backup_complete=True
        with deny_write_lock(setup):
            release=verify_manifest(release.raw,ticket['current'])
            verify_file(setup,release)
            result=subprocess.run([str(setup),'/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART',
                                   '/CLOSEAPPLICATIONS','/AUTORUN=0','/DIR='+str(install)],timeout=300)
        if result.returncode!=0: raise RuntimeError('Installer failed: '+str(result.returncode))
        health=ticket_path.parent/'health.json'
        health.unlink(missing_ok=True)
        probe=subprocess.run([str(exe),'--self-test',str(health)],env=env,timeout=45)
        if probe.returncode!=0 or not health.is_file() or json.loads(health.read_text(encoding='utf-8')).get('version')!=release.version:
            raise RuntimeError('Updated application failed its startup probe')
        atomic_json(state_path,{'highest':release.version,'installed':release.version})
    except Exception as exc:
        if backup_complete:
            for name in owned:
                source=backup/name
                if source.is_dir(): shutil.copytree(source,install/name,dirs_exist_ok=True)
                elif source.is_file(): shutil.copy2(source,install/name)
        atomic_json(state_path,{'highest':release.version,'failed':release.version,'error':str(exc)[:300]})
    finally:
        subprocess.Popen([str(exe)],env=env,close_fds=True)


def single_instance():
    import ctypes
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.CreateMutexW.restype=ctypes.c_void_p
    handle=kernel.CreateMutexW(None,False,'Local\\SsakSsakKimchiDownloader.Application')
    if not handle: raise OSError('Cannot establish application instance lock')
    return handle if ctypes.get_last_error()!=183 else None
