"""저장 공간 검사 시험: 받기 전과 설치 직전에, 받는 폴더·설치 폴더·임시 폴더의 드라이브를 각각 본다.

기대값은 요구에서 적었다: 모자라면 얼마가 더 필요한지 알리고 시작하지 않는다(받기 전이면 설치 파일 주소를 열지도 않고,
설치 직전이면 설치 프로그램을 띄우지 않는다). 같은 드라이브끼리는 합치고 여유는 한 번만 얹는다.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

try:
    from app import publisher_update as pu  # noqa: E402
except ImportError:
    import publisher_update as pu  # noqa: E402

NOW = 1_800_000_000
MB = 1024 * 1024
MARGIN = 1000


@pytest.fixture(autouse=True)
def small(monkeypatch):
    monkeypatch.setattr(pu, "MIN_SIZE", 1024)
    monkeypatch.setattr(pu, "SPACE_MARGIN", MARGIN)
    monkeypatch.setattr(pu.time, "time", lambda: NOW)
    # 시험에서는 폴더 이름이 곧 드라이브다(받는 폴더 'publisher', 설치 폴더 'app', 임시 폴더 'tmp')
    monkeypatch.setattr(pu, "_volume", lambda p: Path(p).name if Path(p).name in ("publisher", "app", "tmp") else "same")


class Net:
    def __init__(self, routes):
        self.routes, self.opened = routes, []

    def __call__(self, url, timeout=15.0):
        import io
        self.opened.append(url)
        return io.BytesIO(self.routes[url])


def setup_for(tmp_path, size=8192, installed=40_000, free=None, same_volume=False):
    key = Ed25519PrivateKey.generate()
    data = b"MZ" + b"x" * (size - 2)
    body = {"schema": 1, "product": pu.PRODUCT, "version": "1.2.0", "issued": NOW, "expires": NOW + 7 * 86400,
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "source": "a" * 40}
    rel = pu.VerifiedRelease("1.2.0", len(data), body["sha256"], b"", NOW)
    net = Net({pu.CHANNEL_URL: pu.sign_manifest(body, key), rel.url: data})
    free = free or {}
    if same_volume:
        pu_volume = lambda p: "same"  # noqa: E731
    asked = []

    def free_space(path):
        asked.append(Path(path).name)
        return free.get(Path(path).name, 10**12)

    (tmp_path / "app").mkdir(exist_ok=True)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    up = pu.PublisherUpdater("1.1.0", tmp_path / "publisher", open_url=net, public_key=key.public_key().public_bytes_raw().hex(),
                             free_space=free_space, install_dir=tmp_path / "app", temp_dir=tmp_path / "tmp",
                             installed_bytes=lambda _p: installed)
    return up, net, asked


def test_install_drive_short_stops_before_download_and_says_how_much(tmp_path):
    # 설치 폴더 쪽 필요량 = 여유 1000 + 설치된 크기 40000 의 1/4(10000) = 11000. 남은 건 4000 → 7000 모자람
    up, net, _ = setup_for(tmp_path, free={"app": 4000})
    release = up.check()
    with pytest.raises(pu.UpdateError) as exc:
        up.download(release)
    assert exc.value.code == "disk_full"
    assert exc.value.short is not None and exc.value.short[1] == 7000
    assert net.opened == [pu.CHANNEL_URL]  # 설치 파일 주소는 열지도 않았다
    assert "더 필요" in exc.value.friendly


def test_temp_drive_short_stops_before_download(tmp_path):
    # 임시 폴더 쪽 필요량 = 여유 1000 + 설치 파일 크기 8192 = 9192. 남은 건 9000 → 192 모자람
    up, net, _ = setup_for(tmp_path, free={"tmp": 9000})
    release = up.check()
    with pytest.raises(pu.UpdateError) as exc:
        up.download(release)
    assert exc.value.code == "disk_full" and exc.value.short[1] == 192
    assert net.opened == [pu.CHANNEL_URL]


def test_download_drive_needs_the_setup_size_plus_margin(tmp_path):
    up, net, _ = setup_for(tmp_path, free={"publisher": 8192 + MARGIN - 1})
    release = up.check()
    with pytest.raises(pu.UpdateError) as exc:
        up.download(release)
    assert exc.value.code == "disk_full" and exc.value.short[1] == 1


def test_same_drive_adds_up_and_margin_is_counted_once(monkeypatch, tmp_path):
    monkeypatch.setattr(pu, "_volume", lambda p: "same")
    # 한 드라이브: 여유 1000 + 받기 8192 + 설치 몫 10000 + 임시 8192 = 27384
    up, net, _ = setup_for(tmp_path, free={"publisher": 27383, "app": 27383, "tmp": 27383})
    release = up.check()
    with pytest.raises(pu.UpdateError) as exc:
        up.download(release)
    assert exc.value.short[1] == 1
    up2, _, _ = setup_for(tmp_path, free={"publisher": 27384, "app": 27384, "tmp": 27384})
    up2.ensure_space(up2.check())  # 딱 맞으면 통과


def test_enough_space_downloads_normally(tmp_path):
    up, net, _ = setup_for(tmp_path)
    release = up.check()
    assert up.download(release).is_file()


def test_space_is_checked_again_right_before_the_installer_starts(tmp_path):
    up, net, _ = setup_for(tmp_path)
    release = up.check()
    setup = up.download(release)
    started = []
    # 받은 뒤 다른 프로그램이 임시 폴더 드라이브를 채웠다
    up._free_space = lambda path: 100 if Path(path).name == "tmp" else 10**12
    with pytest.raises(pu.UpdateError) as exc:
        up.launch_installer(setup, release, popen=lambda *a, **k: started.append(1))
    assert exc.value.code == "disk_full" and exc.value.short[1] == MARGIN + 8192 - 100
    assert started == []  # 설치 프로그램을 띄우지 않았다
    assert up.state().get("installing") is None  # '설치 중' 기록도 남기지 않았다


def test_download_drive_is_not_counted_again_after_download(tmp_path):
    up, net, _ = setup_for(tmp_path)
    release = up.check()
    setup = up.download(release)
    up._free_space = lambda path: 10 if Path(path).name == "publisher" else 10**12
    class Proc:
        def poll(self): return None
    up.launch_installer(setup, release, popen=lambda *a, **k: Proc(), confirm_seconds=0.05)  # 받는 폴더 쪽은 이미 받았으니 다시 세지 않는다


def test_installed_size_adds_files_and_skips_missing(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x.bin").write_bytes(b"1" * 300)
    (tmp_path / "y.bin").write_bytes(b"1" * 200)
    assert pu.installed_size(tmp_path) == 500
    assert pu.installed_size(tmp_path / "missing") == 0


def test_format_bytes_rounds_up_in_plain_units():
    assert pu.format_bytes(1) == "10MB"
    assert pu.format_bytes(10 * MB + 1) == "20MB"
    assert pu.format_bytes(1500 * MB) == "1.5GB"


def test_size_limit_allows_planner_sized_installers():
    assert pu.MAX_SIZE == 400 * MB  # 플레이어 설치 파일(약 215MB)도 받을 수 있어야 한다
