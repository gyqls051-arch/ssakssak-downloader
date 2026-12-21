"""앱 안 업데이트(app/publisher_update.py) 자동 시험.

진짜 열쇠는 쓰지 않는다. 시험마다 임시 Ed25519 열쇠를 만들고, 네트워크·설치 파일 실행·실제 설치는 전부 가짜로 바꿔 끼운다.
기대값(어떤 입력을 거부해야 하는가)은 요구에서 적었고 시험 대상 코드로 계산하지 않았다.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import threading
import time
import urllib.error
from pathlib import Path

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

try:
    from app import publisher_update as pu  # noqa: E402
except ImportError:  # 모듈을 폴더 바로 아래에 둔 앱
    import publisher_update as pu  # noqa: E402

NOW = 1_800_000_000
SOURCE = "a" * 40


@pytest.fixture(autouse=True)
def small_sizes(monkeypatch):
    monkeypatch.setattr(pu, "MIN_SIZE", 1024)
    monkeypatch.setattr(pu, "SPACE_MARGIN", 1024)


@pytest.fixture()
def key():
    return Ed25519PrivateKey.generate()


def pub(key) -> str:
    return key.public_key().public_bytes_raw().hex()


def make_setup(size=4096, fill=b"x") -> bytes:
    return b"MZ" + fill * (size - 2)


def body_for(data: bytes, version="1.2.0", **over):
    body = {"schema": 1, "product": pu.PRODUCT, "version": version, "issued": NOW, "expires": NOW + 7 * 86400,
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "source": SOURCE}
    body.update(over)
    return body


def signed(body, key) -> bytes:
    return pu.sign_manifest(body, key)


class FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, url="https://github.com/x", fail_after=None):
        super().__init__(data)
        self._url, self._fail_after, self._served = url, fail_after, 0

    def geturl(self):
        return self._url

    def read(self, n=-1):
        if self._fail_after is not None and self._served >= self._fail_after:
            raise ConnectionResetError("connection dropped")
        chunk = super().read(n)
        self._served += len(chunk)
        return chunk


class Net:
    """주소 → 내용. 열린 주소를 전부 기록해 '공식 주소 둘만 열었는가'를 확인한다."""

    def __init__(self, routes, **kw):
        self.routes, self.opened, self.kw = routes, [], kw

    def __call__(self, url, timeout=15.0):
        self.opened.append(url)
        if url not in self.routes:
            raise pu.UpdateError("no_channel", url)
        value = self.routes[url]
        if isinstance(value, Exception):
            raise value
        return FakeResponse(value, **self.kw)


def updater(tmp_path, key, net, current="1.1.0", **kw):
    return pu.PublisherUpdater(current, tmp_path / "publisher", open_url=net, public_key=pub(key), **kw)


def release_for(data, key, **over):
    return pu.verify_manifest(signed(body_for(data, **over), key), "1.1.0", public_key=pub(key), now=NOW)


# ------------------------------------------------------------ 서명·필드

def test_good_manifest_is_accepted(key):
    data = make_setup()
    rel = release_for(data, key)
    assert rel.version == "1.2.0" and rel.size == len(data) and rel.sha256 == hashlib.sha256(data).hexdigest()
    assert rel.name == pu.ASSET_NAME
    assert rel.url == f"https://github.com/{pu.REPOSITORY}/releases/download/v1.2.0/{pu.ASSET_NAME}"


@pytest.mark.parametrize("field,value", [
    ("version", "9.9.9"), ("size", 5000), ("sha256", "b" * 64), ("source", "c" * 40), ("expires", NOW + 86400),
])
def test_edited_payload_after_signing_is_rejected(key, field, value):
    data = make_setup()
    env = json.loads(signed(body_for(data), key))
    env["payload"][field] = value
    with pytest.raises(pu.VerifyError) as exc:
        pu.verify_manifest(pu.canonical(env), "1.1.0", public_key=pub(key), now=NOW)
    assert exc.value.code == "bad_signature"


def test_manifest_signed_by_another_key_is_rejected(key):
    other = Ed25519PrivateKey.generate()
    with pytest.raises(pu.VerifyError) as exc:
        pu.verify_manifest(signed(body_for(make_setup()), other), "1.1.0", public_key=pub(key), now=NOW)
    assert exc.value.code == "bad_signature"


def test_garbled_signature_text_is_rejected(key):
    env = json.loads(signed(body_for(make_setup()), key))
    env["signature"] = "!!not-base64!!"
    with pytest.raises(pu.VerifyError) as exc:
        pu.verify_manifest(pu.canonical(env), "1.1.0", public_key=pub(key), now=NOW)
    assert exc.value.code == "bad_manifest"


def test_extra_missing_or_duplicate_fields_are_rejected(key):
    data = make_setup()
    extra = signed(body_for(data, url="https://evil.example/x.exe"), key)  # 서명은 맞지만 주소 칸은 허용하지 않는다
    with pytest.raises(pu.VerifyError):
        pu.verify_manifest(extra, "1.1.0", public_key=pub(key), now=NOW)
    body = body_for(data)
    del body["source"]
    with pytest.raises(pu.VerifyError):
        pu.verify_manifest(signed(body, key), "1.1.0", public_key=pub(key), now=NOW)
    good = signed(body_for(data), key).decode()
    dup = good.replace('{"payload"', '{"payload":{},"payload"', 1).encode()
    with pytest.raises(pu.VerifyError):
        pu.verify_manifest(dup, "1.1.0", public_key=pub(key), now=NOW)


def test_wrong_product_and_schema_are_rejected(key):
    data = make_setup()
    for over in ({"product": "SsakSsakMacro"}, {"schema": 2}, {"schema": True}):
        with pytest.raises(pu.VerifyError):
            pu.verify_manifest(signed(body_for(data, **over), key), "1.1.0", public_key=pub(key), now=NOW)


@pytest.mark.parametrize("issued,expires", [
    (NOW - 9 * 86400, NOW - 86400),        # 만료
    (NOW + 4000, NOW + 5 * 86400),         # 미래에 발급
    (NOW, NOW + 367 * 86400),              # 유효 기간이 1년(366일) 초과
    (NOW, NOW),                            # 이미 끝남
])
def test_expired_future_or_too_long_manifest_is_rejected(key, issued, expires):
    with pytest.raises(pu.VerifyError) as exc:
        pu.verify_manifest(signed(body_for(make_setup(), issued=issued, expires=expires), key), "1.1.0", public_key=pub(key), now=NOW)
    assert exc.value.code == "expired"


@pytest.mark.parametrize("version", ["1.1.0", "1.0.9", "0.9.0"])
def test_same_or_older_version_is_rejected(key, version):
    with pytest.raises(pu.VerifyError) as exc:
        pu.verify_manifest(signed(body_for(make_setup(), version=version), key), "1.1.0", public_key=pub(key), now=NOW)
    assert exc.value.code == "not_newer"


def test_replay_of_older_signed_manifest_is_rejected_after_newer_was_seen(key):
    data = make_setup()
    with pytest.raises(pu.VerifyError) as exc:
        pu.verify_manifest(signed(body_for(data, version="1.2.0"), key), "1.1.0", minimum="1.3.0", public_key=pub(key), now=NOW)
    assert exc.value.code == "replay"


@pytest.mark.parametrize("bad", ["1.2", "1.2.0.1", "v1.2.0", "1.2.0-beta", "01.2.0", "1.2.x", "", "1.2.0 ", "9999.0.0"])
def test_odd_version_strings_are_rejected(key, bad):
    with pytest.raises(pu.VerifyError):
        pu.verify_manifest(signed(body_for(make_setup(), version=bad), key), "1.1.0", public_key=pub(key), now=NOW)


@pytest.mark.parametrize("size", [0, 10, 1023, pu.MAX_SIZE + 1, -5, True, "4096", 4096.0])
def test_bad_sizes_are_rejected(key, size):
    with pytest.raises(pu.VerifyError):
        pu.verify_manifest(signed(body_for(make_setup(), size=size), key), "1.1.0", public_key=pub(key), now=NOW)


@pytest.mark.parametrize("digest", ["", "A" * 64, "a" * 63, "g" * 64, 5])
def test_bad_digest_text_is_rejected(key, digest):
    with pytest.raises(pu.VerifyError):
        pu.verify_manifest(signed(body_for(make_setup(), sha256=digest), key), "1.1.0", public_key=pub(key), now=NOW)


def test_oversized_manifest_is_rejected(key):
    with pytest.raises(pu.VerifyError):
        pu.verify_manifest(b"{" + b" " * pu.MANIFEST_LIMIT + b"}", "1.1.0", public_key=pub(key), now=NOW)


def test_empty_key_disables_the_feature_without_touching_the_network(tmp_path, monkeypatch):
    import update_product

    net = Net({})
    up = pu.PublisherUpdater("1.1.0", tmp_path / "p", open_url=net, public_key="")
    assert up.enabled() is False
    with pytest.raises(pu.UpdateError) as exc:
        up.check()
    assert exc.value.code == "no_key" and net.opened == []
    # 후보에는 운영 공개키가 비어 있거나 새 64자리 키가 들어 있을 수 있다. 빈 상태는 모의해서 시험한다.
    assert update_product.PUBLIC_KEY == pu.PUBLIC_KEY
    assert pu.PUBLIC_KEY == "" or (len(pu.PUBLIC_KEY) == 64 and set(pu.PUBLIC_KEY) <= set("0123456789abcdef"))
    assert pu.PUBLIC_KEY != "5d9364edec6f4771e015aae0837e781ec3646fbdbaa984ea3ce7e0e853bc5f61"
    monkeypatch.setattr(pu, "PUBLIC_KEY", "")
    assert pu.PublisherUpdater("1.1.0", tmp_path / "p2", open_url=Net({})).enabled() is False


def test_injected_publisher_key_enables_updater_and_verifies_signed_manifest(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    monkeypatch.setattr(pu, "PUBLIC_KEY", pub(key))
    data = make_setup(8192)
    rel, routes = routes_for(data, key)
    net = Net(routes)
    up = pu.PublisherUpdater("1.1.0", tmp_path / "publisher", open_url=net)
    assert up.enabled() is True
    got = up.check()
    assert got.version == rel.version and got.sha256 == rel.sha256
    other = Ed25519PrivateKey.generate()
    with pytest.raises(pu.VerifyError) as exc:
        pu.verify_manifest(signed(body_for(data), other), "1.1.0", now=NOW)
    assert exc.value.code == "bad_signature"


# ------------------------------------------------------------ 확인·내려받기

def routes_for(data, key, **over):
    body = body_for(data, **over)
    rel = pu.VerifiedRelease(body["version"], body["size"], body["sha256"], b"", NOW)
    return rel, {pu.CHANNEL_URL: signed(body, key), rel.url: data}


def fresh_now(monkeypatch):
    monkeypatch.setattr(pu.time, "time", lambda: NOW)


def test_check_then_download_fetches_only_the_two_official_addresses(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    data = make_setup(8192)
    rel, routes = routes_for(data, key)
    net = Net(routes)
    up = updater(tmp_path, key, net)
    got = up.check()
    seen = []
    path = up.download(got, on_progress=lambda d, t: seen.append((d, t)))
    assert net.opened == [pu.CHANNEL_URL, rel.url]
    assert path.name == pu.ASSET_NAME and path.read_bytes() == data
    assert seen and seen[-1] == (len(data), len(data))
    assert up.state()["highest"] == "1.2.0"


def test_updater_checks_the_new_channel_without_querying_the_legacy_list(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    base = "https://raw.githubusercontent.com/gyqls051-arch/ssakssak-downloader/main/updates/"
    legacy_url = base + "stable.json"
    channel_url = base + "stable-v2.json"
    body = body_for(make_setup(), version="1.12.2")
    legacy_key = Ed25519PrivateKey.generate()
    net = Net({legacy_url: signed(body, legacy_key), channel_url: signed(body, key)})

    assert updater(tmp_path, key, net, current="1.12.1").check().version == "1.12.2"
    assert net.opened == [channel_url]

    net.routes[channel_url] = net.routes[legacy_url]
    with pytest.raises(pu.VerifyError):
        updater(tmp_path, key, net, current="1.12.1").check()
    assert net.opened == [channel_url, channel_url]


def test_check_rejects_manifest_when_nothing_newer(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    data = make_setup()
    _rel, routes = routes_for(data, key, version="1.1.0")
    with pytest.raises(pu.UpdateError) as exc:
        updater(tmp_path, key, Net(routes)).check()
    assert exc.value.code == "not_newer"


def test_missing_channel_file_is_a_calm_error(tmp_path, key):
    net = Net({pu.CHANNEL_URL: pu.UpdateError("no_channel", "HTTP 404")})
    with pytest.raises(pu.UpdateError) as exc:
        updater(tmp_path, key, net).check()
    assert exc.value.code == "no_channel"


@pytest.mark.parametrize("mutate", [
    lambda d: d[:100] + b"Z" + d[101:],          # 같은 크기, 한 글자 변조
    lambda d: b"MZ" + bytes(len(d) - 2),         # 같은 크기, 전혀 다른 내용
])
def test_tampered_download_is_rejected_and_nothing_is_left_behind(tmp_path, key, monkeypatch, mutate):
    fresh_now(monkeypatch)
    data = make_setup(8192, fill=b"y")
    rel, routes = routes_for(data, key)
    routes[rel.url] = mutate(data)
    up = updater(tmp_path, key, Net(routes))
    release = up.check()
    with pytest.raises(pu.VerifyError) as exc:
        up.download(release)
    assert exc.value.code == "bad_digest"
    assert list((tmp_path / "publisher").glob("verified-*")) == []


@pytest.mark.parametrize("served", [lambda d: d + b"!"])
def test_wrong_size_download_is_rejected(tmp_path, key, monkeypatch, served):
    fresh_now(monkeypatch)
    data = make_setup(8192)
    rel, routes = routes_for(data, key)
    routes[rel.url] = served(data)
    up = updater(tmp_path, key, Net(routes))
    release = up.check()
    with pytest.raises(pu.VerifyError) as exc:
        up.download(release)
    assert exc.value.code == "bad_size"
    assert list((tmp_path / "publisher").glob("verified-*")) == []


@pytest.mark.parametrize("served", [lambda d: d[:-1], lambda d: d[: len(d) // 2]])
def test_download_that_ends_early_is_an_internet_problem_that_can_be_retried(tmp_path, key, monkeypatch, served):
    """검토 재현(REVIEW-3): 연결이 깨끗이 끊기면 '크기가 달라서'로 나오고 다시 시도가 없었다. 덜 받았으면 offline 으로 본다."""
    fresh_now(monkeypatch)
    data = make_setup(8192)
    rel, routes = routes_for(data, key)
    routes[rel.url] = served(data)
    up = updater(tmp_path, key, Net(routes))
    release = up.check()
    with pytest.raises(pu.UpdateError) as exc:
        up.download(release)
    assert exc.value.code == "offline" and list((tmp_path / "publisher").glob("verified-*")) == []


def test_download_that_is_not_a_program_file_is_rejected(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    data = b"NOT" + b"x" * 8189
    rel, routes = routes_for(data, key)
    up = updater(tmp_path, key, Net(routes))
    with pytest.raises(pu.VerifyError) as exc:
        up.download(up.check())
    assert exc.value.code == "bad_file"


def test_connection_dropped_midway_cleans_up_and_reports_offline(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    data = make_setup(1024 * 1024)
    rel, routes = routes_for(data, key)
    up = updater(tmp_path, key, Net(routes, fail_after=300 * 1024))
    release = up.check()
    with pytest.raises(pu.UpdateError) as exc:
        up.download(release)
    assert exc.value.code == "offline"
    assert list((tmp_path / "publisher").glob("verified-*")) == []


def test_cancel_stops_the_download_and_cleans_up(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    data = make_setup(1024 * 1024)
    rel, routes = routes_for(data, key)
    up = updater(tmp_path, key, Net(routes))
    release = up.check()
    calls = {"n": 0}

    def cancelled():
        calls["n"] += 1
        return calls["n"] > 2

    with pytest.raises(pu.UpdateError) as exc:
        up.download(release, cancelled=cancelled)
    assert exc.value.code == "cancelled"
    assert list((tmp_path / "publisher").glob("verified-*")) == []


def test_download_that_takes_too_long_is_stopped(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    data = make_setup(1024 * 1024)
    rel, routes = routes_for(data, key)
    up = updater(tmp_path, key, Net(routes))
    release = up.check()
    clock = iter(range(0, 10_000, 400))
    monkeypatch.setattr(pu.time, "monotonic", lambda: next(clock))
    with pytest.raises(pu.UpdateError) as exc:
        up.download(release)
    assert exc.value.code == "timeout"


def test_not_enough_disk_space_stops_before_downloading(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    data = make_setup(8192)
    rel, routes = routes_for(data, key)
    net = Net(routes)
    up = updater(tmp_path, key, net, free_space=lambda _p: 100)
    release = up.check()
    with pytest.raises(pu.UpdateError) as exc:
        up.download(release)
    assert exc.value.code == "disk_full"
    assert net.opened == [pu.CHANNEL_URL]  # 설치 파일 주소는 열지도 않았다




def test_disk_fills_up_while_writing(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    data = make_setup(1024 * 1024)
    rel, routes = routes_for(data, key)
    up = updater(tmp_path, key, Net(routes))
    release = up.check()
    real_open = Path.open

    class Full(io.RawIOBase):
        def __init__(self, inner):
            self.inner = inner

        def write(self, b):
            raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.inner.close()

    def patched(self, mode="r", *a, **k):
        f = real_open(self, mode, *a, **k)
        return Full(f) if "x" in mode and self.name == pu.ASSET_NAME else f

    monkeypatch.setattr(Path, "open", patched)
    with pytest.raises(pu.UpdateError) as exc:
        up.download(release)
    assert exc.value.code == "disk_full"
    monkeypatch.undo()
    assert list((tmp_path / "publisher").glob("verified-*")) == []




# ------------------------------------------------------------ 다른 주소

@pytest.mark.parametrize("url", [
    "http://github.com/x", "https://evil.example/x.exe", "https://github.com.evil.example/x", "https://github.com@evil.example/x",
    "https://user:pw@github.com/x", "https://github.com:8443/x", "ftp://github.com/x", "https://raw.githubusercontent.com.evil/x",
    "file:///C:/x.exe", "https://github.com/x y", "https://githubusercontent.com/x", "", None, 5,
])
def test_only_official_addresses_pass(url):
    assert pu.is_official_url(url) is False


@pytest.mark.parametrize("url", [
    pu.CHANNEL_URL, "https://github.com/gyqls051-arch/ssakssak-window-split/releases/download/v1.2.0/SsakKimchiWindowSplit-Setup.exe",
    "https://objects.githubusercontent.com/abc", "https://release-assets.githubusercontent.com/abc",
])
def test_official_addresses_pass(url):
    assert pu.is_official_url(url) is True


def test_open_official_refuses_other_hosts_before_any_network_call(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network used")

    monkeypatch.setattr(pu.urllib.request, "build_opener", boom)
    with pytest.raises(pu.UpdateError) as exc:
        pu.open_official("https://evil.example/SsakKimchiWindowSplit-Setup.exe")
    assert exc.value.code == "official_url"


def test_redirect_to_another_host_is_refused():
    handler = pu._OfficialRedirect()
    req = pu.urllib.request.Request("https://github.com/x")
    with pytest.raises(pu.UpdateError) as exc:
        handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/a.exe")
    assert exc.value.code == "official_url"
    ok = handler.redirect_request(req, None, 302, "Found", {}, "https://objects.githubusercontent.com/a")
    assert ok is not None


def test_http_errors_and_dead_network_become_calm_codes(monkeypatch):
    class Opener:
        def __init__(self, exc):
            self.exc = exc

        def open(self, *a, **k):
            raise self.exc

    for exc, code in ((urllib.error.HTTPError("u", 404, "nf", {}, None), "no_channel"),
                      (urllib.error.HTTPError("u", 500, "err", {}, None), "offline"),
                      (urllib.error.URLError("no dns"), "offline"), (TimeoutError(), "offline")):
        monkeypatch.setattr(pu.urllib.request, "build_opener", lambda *_a, e=exc: Opener(e))
        with pytest.raises(pu.UpdateError) as got:
            pu.open_official(pu.CHANNEL_URL)
        assert got.value.code == code


def test_asset_name_is_fixed(tmp_path, key):
    data = make_setup()
    rel = release_for(data, key)
    other = tmp_path / "renamed.exe"
    other.write_bytes(data)
    with pytest.raises(pu.VerifyError):
        pu.verify_file(other, rel)


# ------------------------------------------------------------ 설치 파일 실행(확인한 파일 = 실행하는 파일)

class FakeProc:
    def __init__(self, dies_after=None):
        self.dies_after, self.polls = dies_after, 0

    def poll(self):
        self.polls += 1
        return 1 if self.dies_after is not None and self.polls > self.dies_after else None


def prepared(tmp_path, key, monkeypatch, current="1.1.0"):
    fresh_now(monkeypatch)
    data = make_setup(8192)
    rel, routes = routes_for(data, key)
    up = updater(tmp_path, key, Net(routes), current=current)
    release = up.check()
    return up, release, up.download(release), data


def test_installer_is_started_with_silent_flags_and_the_file_stays_locked(tmp_path, key, monkeypatch):
    up, release, setup, data = prepared(tmp_path, key, monkeypatch)
    seen = {}

    def popen(args, **kw):
        seen["args"] = args
        with pytest.raises(OSError):  # 실행하는 동안 같은 파일에 쓰기가 막혀 있어야 한다
            setup.open("ab")
        return FakeProc()

    up.launch_installer(setup, release, popen=popen, confirm_seconds=0.1)
    args = seen["args"]
    assert args[0] == str(setup) and {"/SILENT", "/NORESTART", "/CLOSEAPPLICATIONS", "/RELAUNCH=normal"} <= set(args)
    assert "/SUPPRESSMSGBOXES" not in args  # 설치 도중 오류 창을 숨기지 않는다: 파일이 잠기면 사용자가 '다시 시도'를 고를 수 있어야 한다
    assert any(a.startswith("/LOG=") for a in args)
    assert not any(a.startswith("/DIR") for a in args)  # 설치 위치는 Inno 가 이전 설치 폴더를 그대로 쓴다
    with pytest.raises(OSError):  # 앱이 끝날 때까지 계속 막혀 있다
        setup.open("ab")
    assert up.state()["installing"] == "1.2.0"
    up._held.close()
    assert setup.read_bytes() == data


def test_minimized_start_is_passed_to_the_installer(tmp_path, key, monkeypatch):
    up, release, setup, _ = prepared(tmp_path, key, monkeypatch)
    seen = []
    up.launch_installer(setup, release, relaunch="minimized", popen=lambda a, **k: seen.append(a) or FakeProc(), confirm_seconds=0.05)
    up._held.close()
    assert "/RELAUNCH=minimized" in seen[0]


def test_file_swapped_after_download_is_never_run(tmp_path, key, monkeypatch):
    up, release, setup, data = prepared(tmp_path, key, monkeypatch)
    setup.write_bytes(b"MZ" + b"y" * (len(data) - 2))  # 같은 크기로 바꿔치기
    started = []
    with pytest.raises(pu.UpdateError) as exc:
        up.launch_installer(setup, release, popen=lambda *a, **k: started.append(1) or FakeProc(), confirm_seconds=0.05)
    assert started == [] and exc.value.code in ("bad_digest", "bad_size")
    assert "installing" not in up.state()
    setup.unlink()  # 잠금이 풀려 있어야 지워진다


def test_manifest_that_expired_while_waiting_is_rechecked_before_running(tmp_path, key, monkeypatch):
    up, release, setup, _ = prepared(tmp_path, key, monkeypatch)
    monkeypatch.setattr(pu.time, "time", lambda: NOW + 30 * 86400)
    started = []
    with pytest.raises(pu.UpdateError):
        up.launch_installer(setup, release, popen=lambda *a, **k: started.append(1) or FakeProc(), confirm_seconds=0.05)
    assert started == []


def test_installer_that_cannot_start_leaves_the_file_and_the_app_alone(tmp_path, key, monkeypatch):
    up, release, setup, data = prepared(tmp_path, key, monkeypatch)

    def popen(*a, **k):
        raise OSError("blocked")

    with pytest.raises(pu.UpdateError) as exc:
        up.launch_installer(setup, release, popen=popen, confirm_seconds=0.05)
    assert exc.value.code == "launch" and setup.read_bytes() == data and "installing" not in up.state()
    setup.open("ab").close()  # 실패하면 잠금도 풀린다(다시 실행하거나 지울 수 있다)


def test_installer_that_dies_at_once_is_a_launch_error_and_keeps_the_download(tmp_path, key, monkeypatch):
    up, release, setup, data = prepared(tmp_path, key, monkeypatch)
    with pytest.raises(pu.UpdateError) as exc:
        up.launch_installer(setup, release, popen=lambda *a, **k: FakeProc(dies_after=1), confirm_seconds=1.0)
    assert exc.value.code == "launch" and setup.read_bytes() == data and "installing" not in up.state()


def test_replayed_older_manifest_cannot_be_launched(tmp_path, key, monkeypatch):
    up, release, setup, _ = prepared(tmp_path, key, monkeypatch)
    pu.atomic_json(tmp_path / "publisher" / "state.json", {"highest": "1.3.0"})
    with pytest.raises(pu.UpdateError):
        up.launch_installer(setup, release, popen=lambda *a, **k: FakeProc(), confirm_seconds=0.05)


def test_cache_keeps_two_verified_folders_and_leaves_foreign_ones_alone(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    data = make_setup(4096)
    rel, routes = routes_for(data, key)
    up = updater(tmp_path, key, Net(routes))
    release = up.check()
    foreign = tmp_path / "publisher" / "my-notes"
    foreign.mkdir(parents=True, exist_ok=True)
    (foreign / "keep.txt").write_text("mine")
    for _ in range(4):
        up.download(release)
        time.sleep(0.02)
    assert (foreign / "keep.txt").read_text() == "mine"
    assert len(list((tmp_path / "publisher").glob("verified-*"))) == 3  # 서명이 확인된 이전 둘 + 방금 받은 것


def test_finished_update_drops_only_the_downloaded_installers(tmp_path, key, monkeypatch):
    up, release, setup, _ = prepared(tmp_path, key, monkeypatch)
    other = tmp_path / "publisher" / "mine"
    other.mkdir()
    pu.drop_old_downloads(tmp_path / "publisher")
    assert not setup.exists() and other.is_dir() and (tmp_path / "publisher" / "state.json").exists()


# ------------------------------------------------------------ 안내한 버전 고정

def test_check_pinned_to_the_announced_version_refuses_a_newer_signed_one(tmp_path, key, monkeypatch):
    """검토 재현: 1.2.0 을 안내했는데 그사이 서명 목록이 1.3.0 으로 바뀌면 1.3.0 을 몰래 받지 않는다."""
    fresh_now(monkeypatch)
    data = make_setup(4096)
    _rel, routes = routes_for(data, key, version="1.3.0")
    net = Net(routes)
    up = updater(tmp_path, key, net)
    with pytest.raises(pu.UpdateError) as exc:
        up.check("1.2.0")
    assert exc.value.code == "changed" and net.opened == [pu.CHANNEL_URL]
    assert up.probe("1.2.0") == "not_ready" and up.probe("1.3.0") == "ok"


# ------------------------------------------------------------ 진행 관리(중복 클릭·취소)

def collect():
    events = []
    return events, lambda state, info: events.append((state, info))


def make_session(tmp_path, key, monkeypatch, *, installable=True, run_async=False, version="1.2.0", size=8192):
    fresh_now(monkeypatch)
    data = make_setup(size)
    rel, routes = routes_for(data, key, version=version)
    net = Net(routes)
    up = updater(tmp_path, key, net)
    events, cb = collect()
    return pu.UpdateSession(up, installable, cb, run_async=run_async), up, events, rel, net


def test_session_runs_to_ready_and_hands_off(tmp_path, key, monkeypatch):
    session, up, events, rel, _ = make_session(tmp_path, key, monkeypatch)
    monkeypatch.setattr(up, "launch_installer", lambda *a, **k: FakeProc())
    assert session.start("1.2.0") is True
    assert [e[0] for e in events if e[0] != "downloading"] == ["checking", "ready"]
    assert session.start() is False  # 준비된 뒤 또 누르면 무시
    assert session.confirm_install() is True
    assert [e[0] for e in events][-2:] == ["installing", "handed_off"] and session.confirm_install() is False


def test_double_click_while_downloading_starts_only_one_job(tmp_path, key, monkeypatch):
    session, up, events, rel, net = make_session(tmp_path, key, monkeypatch, run_async=True)
    gate = threading.Event()
    real = up.download

    def slow(*a, **k):
        gate.wait(5)
        return real(*a, **k)

    up.download = slow
    assert session.start() is True
    results = [session.start() for _ in range(5)]
    gate.set()
    for _ in range(100):
        if session.snapshot()[0] == "ready":
            break
        time.sleep(0.05)
    assert results == [False] * 5
    assert net.opened.count(pu.CHANNEL_URL) == 1 and net.opened.count(rel.url) == 1


def test_session_cancel_leaves_no_files_and_allows_a_retry(tmp_path, key, monkeypatch):
    session, up, events, *_ = make_session(tmp_path, key, monkeypatch, size=1024 * 1024)
    real = up.download

    def cancel_midway(release, cancelled, on_progress):
        session.cancel()
        return real(release, cancelled=cancelled, on_progress=on_progress)

    up.download = cancel_midway
    session.start()
    assert events[-1][0] == "cancelled" and list((tmp_path / "publisher").glob("verified-*")) == []
    up.download = real
    assert session.start() is True and events[-1][0] == "ready"


def test_cancel_just_before_ready_ends_cancelled_with_no_later_ready_event(tmp_path, key, monkeypatch):
    """검토 재현: 받기가 끝나는 순간 취소하면 화면이 cancelled 다음에 ready 를 받아 멈췄다. 이제 마지막 이벤트와 스냅샷이 같다."""
    session, up, events, *_ = make_session(tmp_path, key, monkeypatch)
    real = up.download

    def download_then_cancel(*a, **k):
        path = real(*a, **k)
        session.cancel()
        return path

    up.download = download_then_cancel
    session.start()
    assert [e[0] for e in events if e[0] != "downloading"] == ["checking", "cancelled"]
    assert session.snapshot()[0] == "cancelled" and not list((tmp_path / "publisher").glob("verified-*"))
    up.download = real
    assert session.start() is True and session.snapshot()[0] == "ready"


def test_cancel_after_ready_is_final_and_deletes_the_download(tmp_path, key, monkeypatch):
    session, up, events, *_ = make_session(tmp_path, key, monkeypatch)
    session.start()
    assert list((tmp_path / "publisher").glob("verified-*"))
    session.cancel()
    assert session.snapshot()[0] == "cancelled" and session.confirm_install() is False
    assert not list((tmp_path / "publisher").glob("verified-*")) and session.start() is True


def test_snapshot_is_the_one_place_a_screen_reads_state_from(tmp_path, key, monkeypatch):
    session, up, events, *_ = make_session(tmp_path, key, monkeypatch)
    session.start("1.2.0")
    assert session.snapshot() == ("ready", {"version": "1.2.0"}) and events[-1] == ("ready", {"version": "1.2.0"})


def test_precheck_that_fails_stays_ready_with_a_message_and_starts_nothing(tmp_path, key, monkeypatch):
    session, up, events, *_ = make_session(tmp_path, key, monkeypatch)
    launched = []
    up.launch_installer = lambda *a, **k: launched.append(1) or FakeProc()
    session.start()
    assert session.confirm_install(precheck=lambda: False) is False
    state, info = session.snapshot()
    assert launched == [] and state == "ready" and info["blocked"] == pu.FRIENDLY["save_failed"]
    assert session.confirm_install(precheck=lambda: True) is True and launched == [1]


def test_failed_launch_reports_a_calm_reason_and_keeps_the_download(tmp_path, key, monkeypatch):
    session, up, events, *_ = make_session(tmp_path, key, monkeypatch)

    def boom(*a, **k):
        raise pu.UpdateError("launch", "x")

    up.launch_installer = boom
    session.start()
    session.confirm_install()
    state, info = session.snapshot()
    assert state == "failed" and info["code"] == "launch" and info["message"] == pu.FRIENDLY["launch"]
    assert list((tmp_path / "publisher").glob("verified-*"))


def test_session_pinned_to_the_announced_version_fails_with_changed(tmp_path, key, monkeypatch):
    session, up, events, rel, net = make_session(tmp_path, key, monkeypatch, version="1.3.0")
    session.start("1.2.0")
    state, info = session.snapshot()
    assert state == "failed" and info["code"] == "changed" and net.opened == [pu.CHANNEL_URL]


def test_session_reports_easy_failure_text_and_stays_retryable(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    up = updater(tmp_path, key, Net({}))
    up.open_url = lambda url, timeout=15.0: (_ for _ in ()).throw(urllib.error.URLError("no dns"))
    events, cb = collect()
    session = pu.UpdateSession(up, True, cb, run_async=False)
    session.start()
    state, info = events[-1]
    assert state == "failed" and info["code"] == "offline" and "인터넷" in info["message"]
    assert session.start() is True


def test_portable_or_dev_run_cannot_start_an_in_app_update(tmp_path, key):
    events, cb = collect()
    session = pu.UpdateSession(updater(tmp_path, key, Net({})), False, cb, run_async=False)
    session.start()
    assert events[-1][0] == "failed" and events[-1][1]["code"] == "not_installed"


def test_endless_download_is_cut_off_right_after_the_promised_size(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    data = make_setup(8192)
    rel, routes = routes_for(data, key)
    routes[rel.url] = data + b"z" * 100_000
    up = updater(tmp_path, key, Net(routes))
    release = up.check()
    with pytest.raises(pu.UpdateError) as exc:
        up.download(release)
    assert exc.value.code == "bad_size" and list((tmp_path / "publisher").glob("verified-*")) == []


def test_empty_public_key_is_refused_by_the_manifest_check_itself(key):
    data = make_setup()
    with pytest.raises(pu.UpdateError):
        pu.verify_manifest(signed(body_for(data), key), "1.1.0", public_key="", now=NOW)


# ------------------------------------------------------------ 만료·파일 없음은 오류 대신 조용한 '다운로드 페이지 열기'

def test_probe_is_ok_only_when_the_signed_list_points_at_the_announced_version(tmp_path, key, monkeypatch):
    fresh_now(monkeypatch)
    _rel, routes = routes_for(make_setup(8192), key)
    up = updater(tmp_path, key, Net(routes))
    assert up.probe("1.2.0") == "ok"


@pytest.mark.parametrize("routes_fn,code", [
    (lambda d, k: {}, "no_channel"),
    (lambda d, k: {pu.CHANNEL_URL: signed(body_for(d, expires=NOW - 10), k)}, "expired"),
])
def test_probe_never_raises_it_only_says_why_not(tmp_path, key, monkeypatch, routes_fn, code):
    fresh_now(monkeypatch)
    assert updater(tmp_path, key, Net(routes_fn(make_setup(8192), key))).probe("1.2.0") == code


def test_a_manifest_signed_for_a_year_is_accepted_for_a_year_and_not_a_day_longer(key):
    data = make_setup()
    year = 365 * 86400
    pu.verify_manifest(signed(body_for(data, expires=NOW + year), key), "1.1.0", public_key=pub(key), now=NOW)
    with pytest.raises(pu.VerifyError):
        pu.verify_manifest(signed(body_for(data, expires=NOW + year + 2 * 86400), key), "1.1.0", public_key=pub(key), now=NOW)


# ------------------------------------------------------------ 제품별 값 / 다른 앱으로 옮기기

def test_install_kind_reads_the_uninstaller_pair_whatever_its_number(tmp_path, monkeypatch):
    import update_product as prod

    monkeypatch.setattr(prod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(prod.os, "name", "nt")
    exe = tmp_path / prod.EXE_NAME
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(prod.sys, "executable", str(exe))
    assert prod.install_kind() == "portable"
    (tmp_path / "unins001.exe").write_bytes(b"MZ")
    assert prod.install_kind() == "portable"  # .dat 짝이 없으면 설치판이 아니다
    (tmp_path / "unins001.dat").write_bytes(b"x")
    assert prod.install_kind() == "installed"


def test_app_specific_values_live_in_one_small_file():
    root = Path(pu.__file__).resolve().parent
    shared = (root / "publisher_update.py").read_text(encoding="utf-8")
    product = (root / "update_product.py").read_text(encoding="utf-8")
    for literal in (pu.PRODUCT, pu.REPOSITORY.split("/")[1], "gyqls051-arch", "싹싹"):
        assert literal not in shared, literal
    assert pu.PRODUCT in product and "REPOSITORY" in product
    assert len(product.splitlines()) < 80


def test_shared_file_does_not_depend_on_the_app_screen_pyinstaller_or_inno():
    """다른 파이썬 앱이 그대로 복사해 쓸 수 있어야 한다: 화면(Qt)·PyInstaller·Inno 제거 프로그램·app 패키지에 기대지 않는다."""
    import ast

    text = Path(pu.__file__).read_text(encoding="utf-8")
    tree = ast.parse(text)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(("." * node.level) + (node.module or "").split(".")[0])
    allowed = {"__future__", "base64", "contextlib", "hashlib", "json", "os", "re", "shutil", "subprocess", "sys", "tempfile",
               "threading", "time", "urllib", "ctypes", "typing", "pathlib", "dataclasses", "cryptography", "collections", ".update_product", "update_product"}
    assert imported <= allowed, imported - allowed
    for banned in ("PySide6", "PyInstaller", "sys.frozen", "unins", "--self-check", "--apply-publisher-update", "--update-ack", "_flavor"):
        assert banned not in text, banned
    assert len(text.splitlines()) < 780


def test_removed_self_made_helper_and_recovery_structure_stays_removed():
    text = Path(pu.__file__).read_text(encoding="utf-8")
    for name in ("backup", "restore", "ticket", "ApplyHooks", "apply_ticket", "ack", "abort_handoff", "tree_listing", "launch_helper"):
        assert name not in text, name


# ------------------------------------------------------------ 업데이트 결과 판정(REVIEW-3 FAIL 1)

@pytest.mark.parametrize("state,current,marker,expected", [
    ({}, "1.2.0", None, "none"),                                  # 직접 설치했거나 기록이 없음
    ({}, "1.2.0", "1.2.0", "none"),
    ({"installing": "1.2.0"}, "1.2.0", "1.2.0", "done"),
    ({"installing": "1.2.0"}, "1.2.0", None, "unfinished"),      # EXE 만 바뀐 반쪽 설치: 버전 숫자만 맞다
    ({"installing": "1.2.0"}, "1.2.0", "1.1.0", "unfinished"),   # 표시가 옛 판 것
    ({"installing": "1.2.0"}, "1.1.0", "1.1.0", "unfinished"),   # 옛 앱이 그대로 남음
    ({"installing": "1.2.0"}, "1.3.0", "1.3.0", "superseded"),   # 그 뒤 더 새 판을 직접 설치함: 잘못된 안내를 하지 않는다
    ({"installing": "1.2.0"}, "1.3.0", None, "unfinished"),
    ({"installing": "1.2.0"}, "1.1.0", "1.2.0", "unfinished"),
    ({"installing": "garbage"}, "1.2.0", "1.2.0", "unfinished"),
])
def test_update_outcome_trusts_only_the_completion_marker(state, current, marker, expected):
    assert pu.update_outcome(state, current, marker) == expected


def test_installed_version_reads_only_a_clean_version_text(tmp_path):
    import update_product

    assert pu.installed_version(tmp_path) is None
    (tmp_path / update_product.INSTALL_MARKER).write_text("1.2.0", encoding="ascii")
    assert pu.installed_version(tmp_path) == "1.2.0"
    (tmp_path / update_product.INSTALL_MARKER).write_text("1.2.0\n", encoding="ascii")
    assert pu.installed_version(tmp_path) == "1.2.0"
    (tmp_path / update_product.INSTALL_MARKER).write_text("hello", encoding="ascii")
    assert pu.installed_version(tmp_path) is None


def test_unfinished_update_can_be_resumed_from_the_kept_setup(tmp_path, key, monkeypatch):
    """받아 둔 설치 파일은 같은 서명·크기·SHA256 확인을 거쳐 다시 실행된다. 반쯤 설치돼 버전이 같아도(1.2.0 → 1.2.0) 막히지 않는다."""
    up, release, setup, data = prepared(tmp_path, key, monkeypatch)
    found = up.pending_setup("1.2.0")
    assert found is not None and found[0] == setup and found[1].version == "1.2.0" and up.pending_setup("1.3.0") is None
    half = pu.PublisherUpdater("1.2.0", tmp_path / "publisher", open_url=up.open_url, public_key=up.public_key)  # EXE 만 새 판
    with pytest.raises(pu.UpdateError):
        half.launch_installer(found[0], found[1], popen=lambda *a, **k: FakeProc(), confirm_seconds=0.05)  # 일반 길은 '새 버전이 아님'
    seen = []
    half.launch_installer(found[0], found[1], resume=True, popen=lambda a, **k: seen.append(a) or FakeProc(), confirm_seconds=0.05)
    half._held.close()
    assert seen and half.state()["installing"] == "1.2.0"
    setup.write_bytes(b"MZ" + b"z" * (len(data) - 2))
    assert half.pending_setup("1.2.0") is not None  # 파일이 바뀌어도 목록은 있다 — 실행 직전 확인이 막는다
    with pytest.raises(pu.UpdateError):
        half.launch_installer(found[0], found[1], resume=True, popen=lambda *a, **k: FakeProc(), confirm_seconds=0.05)


def test_extra_installer_args_come_from_the_caller_and_the_flag_format_from_the_product_file(tmp_path, key, monkeypatch):
    import update_product

    up, release, setup, _ = prepared(tmp_path, key, monkeypatch)
    seen = []
    up.launch_installer(setup, release, extra_args=("/SUPPRESSMSGBOXES",), popen=lambda a, **k: seen.append(a) or FakeProc(), confirm_seconds=0.05)
    up._held.close()
    assert "/SUPPRESSMSGBOXES" in seen[0] and update_product.RELAUNCH_FLAG.format("normal") in seen[0]
    assert set(update_product.SETUP_ARGS) <= set(seen[0])


def test_failed_resume_keeps_the_unfinished_record(tmp_path, key, monkeypatch):
    """검토 재현(REVIEW-4): 다시 설치하기 실행이 실패하면 시도 기록이 지워져 다음 시작에 안내가 사라졌다."""
    up, release, setup, _ = prepared(tmp_path, key, monkeypatch)
    pu.atomic_json(tmp_path / "publisher" / "state.json", {"highest": "1.2.0", "installing": "1.2.0"})

    def boom(*a, **k):
        raise OSError("blocked")

    with pytest.raises(pu.UpdateError):
        up.launch_installer(setup, release, resume=True, popen=boom, confirm_seconds=0.05)
    assert up.state()["installing"] == "1.2.0"
