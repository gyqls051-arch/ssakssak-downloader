# -*- coding: utf-8 -*-
"""싹싹다운로더 서비스/순수 로직 테스트 (네트워크·GUI 불필요).

실행:  python -m pytest -q
UI 계층(pywebview/web_ui)은 제외하고, UI 비의존 서비스 계층과 순수 함수만
검증한다."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import types
import zipfile

import pytest

import main
from main import (
    Downloader, DownloadConfig, FORMAT_TABLE, FfmpegInstaller, Settings,
    URL_RE, DOWNLOAD_CANCELLED,
    build_format_selector, build_format_sort, compare_versions,
    is_safe_http_url, looks_like_login_error, parse_version,
)


# ----------------------------- 순수 함수 -----------------------------

def test_parse_and_compare_versions():
    assert parse_version("1.2.3") == (1, 2, 3)
    assert parse_version("bad.1") == (0, 1)
    assert compare_versions("1.0", "1.0.0") == 0      # 0 패딩 동일 취급
    assert compare_versions("1.2", "1.10") == -1      # 정수 비교(문자열 아님)
    assert compare_versions("2.0", "1.9") == 1


def test_http_user_agent_is_latin1_safe():
    # HTTP 헤더는 latin-1 만 허용 → UA 에 한글(APP_TITLE)이 들어가면 모든
    # urllib 요청이 UnicodeEncodeError 로 실패한다. ASCII 보장 회귀 테스트.
    main.HTTP_UA.encode("latin-1")          # 예외 나면 실패
    assert "싹" not in main.HTTP_UA


def test_looks_like_login_error():
    assert main.looks_like_login_error("ERROR: Sign in to confirm your age")
    assert main.looks_like_login_error("This video is private")
    assert main.looks_like_login_error("멤버십 전용: 로그인이 필요합니다")
    assert not main.looks_like_login_error("HTTP Error 404: Not Found")
    assert not main.looks_like_login_error("Unable to download webpage: timed out")


@pytest.mark.parametrize("url,ok", [
    ("https://youtube.com/watch?v=x", True),
    ("http://example.com", True),
    ("javascript:alert(1)", False),
    ("file:///etc/passwd", False),
    ("ftp://host/x", False),
    (None, False),
])
def test_is_safe_http_url(url, ok):
    assert is_safe_http_url(url) is ok


def test_build_format_selector_mp4_prefers_avc_aac():
    sel = build_format_selector("mp4")
    # 해상도·비디오 코덱은 하드 필터링하지 않고 format_sort가 맡는다 —
    # vcodec^=avc1 필터는 4K(VP9/AV1)와 고화질 쇼츠·릴스를 1080p·360p로 제한했다.
    assert "height<=" not in sel and "vcodec^=" not in sel and "mp4a" in sel


def test_build_format_selector_mkv_best():
    assert build_format_selector("mkv") == "bestvideo+bestaudio/best"


def test_build_format_sort_uses_short_edge():
    # res=min(width,height)라 세로 1080×1920도 1080p로 인식된다.
    assert build_format_sort(1080) == ["res:1080"]
    assert build_format_sort(None) == []
    assert build_format_sort(-1) == []
    assert build_format_sort(None, "mp4") == ["res", "vcodec:h264", "acodec:aac"]
    assert build_format_sort(1080, "mp4") == ["res:1080", "vcodec:h264", "acodec:aac"]
    assert build_format_sort(-1, "mp4") == []


def test_mp4_format_selection_picks_4k_and_hd_shorts_over_low_res_avc():
    sel = build_format_selector("mp4")
    formats_4k = [
        {"format_id": "137", "url": "https://example.com/137", "ext": "mp4",
         "width": 1920, "height": 1080, "vcodec": "avc1.640028", "acodec": "none", "tbr": 3500},
        {"format_id": "248", "url": "https://example.com/248", "ext": "webm",
         "width": 1920, "height": 1080, "vcodec": "vp9", "acodec": "none", "tbr": 4500},
        {"format_id": "313", "url": "https://example.com/313", "ext": "webm",
         "width": 3840, "height": 2160, "vcodec": "vp9", "acodec": "none", "tbr": 18000},
        {"format_id": "140", "url": "https://example.com/140", "ext": "m4a",
         "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128},
    ]
    with main.yt_dlp.YoutubeDL({
        "format": sel, "format_sort": build_format_sort(None, "mp4"), "quiet": True,
    }) as ydl:
        res_auto = ydl.process_ie_result({
            "id": "t1", "title": "t1", "extractor": "t", "extractor_key": "T",
            "formats": [dict(f) for f in formats_4k],
        }, download=False)
    assert res_auto["requested_formats"][0]["height"] == 2160

    # 동일 해상도(1080p)에서는 호환성 좋은 H.264(137)가 더 높은 비트레이트 VP9(248)보다 우선
    with main.yt_dlp.YoutubeDL({
        "format": sel, "format_sort": build_format_sort(1080, "mp4"), "quiet": True,
    }) as ydl:
        res_1080 = ydl.process_ie_result({
            "id": "t2", "title": "t2", "extractor": "t", "extractor_key": "T",
            "formats": [dict(f) for f in formats_4k],
        }, download=False)
    assert res_1080["requested_formats"][0]["format_id"] == "137"

    # 세로 영상에서 H.264가 360×640뿐이고 1080×1920이 VP9일 때 360p로 떨어지지 않는다
    shorts = [
        {"format_id": "18", "url": "https://example.com/18", "ext": "mp4",
         "width": 360, "height": 640, "vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "tbr": 500},
        {"format_id": "248", "url": "https://example.com/248", "ext": "webm",
         "width": 1080, "height": 1920, "vcodec": "vp9", "acodec": "none", "tbr": 3500},
        {"format_id": "140", "url": "https://example.com/140", "ext": "m4a",
         "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128},
    ]
    with main.yt_dlp.YoutubeDL({
        "format": sel, "format_sort": build_format_sort(None, "mp4"), "quiet": True,
    }) as ydl:
        res_shorts = ydl.process_ie_result({
            "id": "t3", "title": "t3", "extractor": "t", "extractor_key": "T",
            "formats": shorts,
        }, download=False)
    assert (res_shorts["requested_formats"][0]["width"],
            res_shorts["requested_formats"][0]["height"]) == (1080, 1920)


# ----------------------------- URL 인식 -----------------------------

@pytest.mark.parametrize("url", [
    "https://vimeo.com/12345",
    "https://www.instagram.com/reel/abc/",
    "http://x.com/i/status/1",
])
def test_url_re_accepts_any_http(url):
    assert URL_RE.match(url)


def test_url_re_rejects_nonurl():
    assert not URL_RE.match("hello world")
    assert not URL_RE.match("vimeo.com/12345")     # 스킴 없음


# ------------------- Downloader._configure_output -------------------

def _opts_for(**kw):
    cfg = DownloadConfig(url="u", out_dir=".", format_str="best",
                         is_audio_only=kw.pop("audio", False),
                         container=kw.pop("container", "mp4"),
                         ffmpeg_dir=None, **kw)
    opts: dict = {}
    Downloader._configure_output(cfg, opts)
    return opts


def test_configure_output_video_metadata():
    o = _opts_for(embed_metadata=True)
    keys = [p["key"] for p in o["postprocessors"]]
    # 영상: 메타데이터 → 썸네일 순 (yt-dlp CLI 순서와 동일)
    assert keys == ["FFmpegMetadata", "EmbedThumbnail"]
    assert o["writethumbnail"] and o["merge_output_format"] == "mp4"


def test_configure_output_audio():
    o = _opts_for(audio=True, embed_metadata=True)
    assert [p["key"] for p in o["postprocessors"]] == [
        "FFmpegExtractAudio", "FFmpegMetadata", "EmbedThumbnail"]
    assert "merge_output_format" not in o     # 음성은 병합 컨테이너 미사용


def test_configure_output_minimal_no_extras():
    o = _opts_for(embed_metadata=False, container="mkv")
    assert o["postprocessors"] == [
        {"key": "FFmpegVideoRemuxer", "preferedformat": "mkv"}]
    assert o["merge_output_format"] == "mkv"
    assert "writethumbnail" not in o


def test_configure_output_mkv_remuxes_single_file_inputs_before_metadata():
    """MKV를 골랐으면 mp4/webm 단일 파일 소스도 실제 .mkv로 저장해야 한다."""
    o = _opts_for(embed_metadata=True, container="mkv")
    assert [p["key"] for p in o["postprocessors"]] == [
        "FFmpegVideoRemuxer", "FFmpegMetadata", "EmbedThumbnail"]
    assert o["postprocessors"][0]["preferedformat"] == "mkv"


def test_downloader_waits_for_ffmpeg_setup_before_download(tmp_path, monkeypatch):
    """첫 실행 준비 중 시작한 받기는 FFmpeg 준비가 끝난 뒤 이어져야 한다."""
    events = []
    ready = str(tmp_path / "ffmpeg")

    def wait_for_ready(cancel):
        events.append("wait")
        return ready

    dl = Downloader(on_progress=lambda d: None, on_done=lambda ok, e: None,
                    ffmpeg_wait=wait_for_ready)

    def run_inner(self, cfg):
        events.append(("run", cfg.ffmpeg_dir))
        self._on_done(True, None)

    monkeypatch.setattr(Downloader, "_run_inner", run_inner)
    dl.run(DownloadConfig(
        url="https://example.com/v", out_dir=str(tmp_path), format_str="best",
        is_audio_only=False, container="mp4", ffmpeg_dir=None))
    assert events == ["wait", ("run", ready)]


def test_audio_download_stops_if_ffmpeg_preparation_fails(tmp_path, monkeypatch):
    """기다렸지만 FFmpeg가 준비되지 않은 MP3 받기는 파일 받기를 시작하지 않는다."""
    done = []
    dl = Downloader(on_progress=lambda d: None,
                    on_done=lambda ok, e: done.append((ok, e)),
                    ffmpeg_wait=lambda cancel: None)
    monkeypatch.setattr(Downloader, "_run_inner",
                        lambda self, cfg: (_ for _ in ()).throw(AssertionError("download must not start")))
    dl.run(DownloadConfig(
        url="https://example.com/v", out_dir=str(tmp_path), format_str="bestaudio/best",
        is_audio_only=True, container="mp3", ffmpeg_dir=None))
    assert len(done) == 1 and done[0][0] is False
    assert "MP3로 바꾸려면 FFmpeg가 필요합니다" in done[0][1]


def test_api_ffmpeg_wait_returns_when_preparation_finishes():
    api = main.Api.__new__(main.Api)
    api._state_lock = threading.RLock()
    api._ffmpeg_installing = True
    api._ffmpeg_dir = None
    api._closing = False

    class Flip:
        def __init__(self):
            self.calls = 0

        def is_set(self):
            return False

        def wait(self, timeout):
            self.calls += 1
            with api._state_lock:
                api._ffmpeg_dir = "ready"
                api._ffmpeg_installing = False
            return False

    flip = Flip()
    assert api._wait_for_ffmpeg_setup(flip) == "ready"
    assert flip.calls == 1

    api._ffmpeg_installing = True
    api._ffmpeg_dir = None

    class Cancelled(Flip):
        def is_set(self):
            return True

    cancelled = Cancelled()
    assert api._wait_for_ffmpeg_setup(cancelled) is None
    assert cancelled.calls == 0


# ----------------------------- 취소 / 훅 -----------------------------

def test_cancel_raises_in_progress_hook(tmp_path, monkeypatch):
    seen = []
    dl = Downloader(on_progress=lambda d: seen.append(d),
                    on_done=lambda ok, e: None)
    dl._progress_hook({"status": "downloading"})   # 취소 전: 위임
    assert seen == [{"status": "downloading"}]
    dl.cancel()
    with pytest.raises(main.yt_dlp.utils.DownloadCancelled):
        dl._progress_hook({"status": "downloading"})

    # publish 직후 cancel이 먼저 terminal state를 차지하면 최종 파일은 rollback되고
    # 작업 폴더 원본과 복구 가능성은 그대로 남아야 한다.
    work, out = tmp_path / "work", tmp_path / "out"
    work.mkdir(), out.mkdir()
    source = work / "영상.mp4"
    source.write_bytes(b"complete")
    completed = []
    racing = Downloader(
        on_progress=lambda d: None, on_done=lambda ok, e: None,
        on_item_done=lambda vid, path, dims=None: completed.append(path),
    )
    racing._tmpdir = str(work)
    publish = racing._publish_completed_file

    def publish_then_cancel(src, out_dir):
        destination = publish(src, out_dir)
        racing.cancel()
        return destination

    monkeypatch.setattr(racing, "_publish_completed_file", publish_then_cancel)
    with pytest.raises(main.yt_dlp.utils.DownloadCancelled):
        racing._harvest(str(out))
    assert source.read_bytes() == b"complete"
    assert list(out.iterdir()) == []
    assert completed == []


def test_postprocessor_hook_forwards_final_path():
    calls = []
    dl = Downloader(on_progress=lambda d: None, on_done=lambda ok, e: None,
                    on_item_done=lambda vid, fp, dims=None:
                    calls.append((vid, fp)))
    dl._postprocessor_hook({"status": "finished",
                            "info_dict": {"id": "abc", "filepath": "/out/a.mp4"}})
    dl._postprocessor_hook({"status": "started", "info_dict": {"id": "abc"}})
    assert calls == [("abc", "/out/a.mp4")]


def test_download_cancelled_sentinel_is_distinct():
    # 실제 에러 메시지와 충돌하지 않는 내부 신호값이어야 한다.
    assert DOWNLOAD_CANCELLED.startswith("__") and DOWNLOAD_CANCELLED.endswith("__")


# ----------------------------- Settings -----------------------------

def test_settings_round_trip(tmp_path):
    s = Settings(tmp_path / "config.json")
    assert s.load() == {}                       # 파일 없음 → 빈 dict
    s.save({"save_dir": "D:/x", "quality": "1080p (FHD)"})
    assert s.load()["save_dir"] == "D:/x"


def test_default_download_folder_uses_new_name_only_for_fresh_installs(tmp_path, monkeypatch):
    monkeypatch.setattr(main.Path, "home", classmethod(lambda cls: tmp_path))
    path = main.Api._default_dir()
    assert path == str(tmp_path / "Downloads" / "싹싹다운로드")
    old = tmp_path / "Downloads" / "싹싹김치 다운로드"
    old.mkdir(parents=True)
    assert main.Api._default_dir() == str(old)
    assert main.Api._default_dir().endswith("싹싹김치 다운로드")


def test_existing_user_without_explicit_save_dir_keeps_old_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(main.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(main, "Settings", lambda: Settings(tmp_path / "cfg.json"))
    monkeypatch.setattr(main, "find_ffmpeg", lambda: None)
    old = tmp_path / "Downloads" / "싹싹김치 다운로드"
    old.mkdir(parents=True)
    (tmp_path / "cfg.json").write_text(json.dumps({"tos_accepted": main.TOS_VERSION}), encoding="utf-8")
    instance = main.Api()
    try:
        assert instance.get_init()["save_dir"] == str(old)
        assert instance._cfg.get("save_dir") is None
    finally:
        instance._shutdown(timeout=0.2)


def test_fresh_install_without_save_dir_uses_new_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(main.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(main, "Settings", lambda: Settings(tmp_path / "cfg.json"))
    monkeypatch.setattr(main, "find_ffmpeg", lambda: None)
    instance = main.Api()
    try:
        assert instance.get_init()["save_dir"] == str(tmp_path / "Downloads" / "싹싹다운로드")
    finally:
        instance._shutdown(timeout=0.2)


def test_denied_legacy_folder_probe_does_not_block_init_with_explicit_save_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(main.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(main, "Settings", lambda: Settings(tmp_path / "cfg.json"))
    monkeypatch.setattr(main, "find_ffmpeg", lambda: None)
    old = tmp_path / "Downloads" / "싹싹김치 다운로드"
    old.mkdir(parents=True)
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    (tmp_path / "cfg.json").write_text(json.dumps({
        "tos_accepted": main.TOS_VERSION, "save_dir": str(chosen)}), encoding="utf-8")
    orig_is_dir = main.Path.is_dir
    def denied(self):
        if self == old:
            raise PermissionError(13, "Access is denied")
        return orig_is_dir(self)
    monkeypatch.setattr(main.Path, "is_dir", denied)
    instance = main.Api()
    try:
        assert instance.get_init()["save_dir"] == str(chosen)
    finally:
        instance._shutdown(timeout=0.2)


def test_denied_legacy_folder_probe_falls_back_to_new_default_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(main.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(main, "Settings", lambda: Settings(tmp_path / "cfg.json"))
    monkeypatch.setattr(main, "find_ffmpeg", lambda: None)
    old = tmp_path / "Downloads" / "싹싹김치 다운로드"
    old.mkdir(parents=True)
    orig_is_dir = main.Path.is_dir
    def denied(self):
        if self == old:
            raise PermissionError(13, "Access is denied")
        return orig_is_dir(self)
    monkeypatch.setattr(main.Path, "is_dir", denied)
    instance = main.Api()
    try:
        assert instance.get_init()["save_dir"] == str(tmp_path / "Downloads" / "싹싹다운로드")
    finally:
        instance._shutdown(timeout=0.2)


def test_pick_folder_skips_an_inaccessible_start_folder(tmp_path, monkeypatch):
    target = tmp_path / "denied" / "sub"
    target.parent.mkdir(parents=True)
    api = main.Api.__new__(main.Api)
    api._state_lock = main.threading.RLock()
    api._cfg = {"save_dir": str(target)}
    seen = {}
    class Window:
        def create_file_dialog(self, kind, directory=None):
            seen["directory"] = directory
            return None
    api._window = Window()
    orig_is_dir = main.Path.is_dir
    def denied(self):
        if self == target:
            raise PermissionError(13, "Access is denied")
        return orig_is_dir(self)
    monkeypatch.setattr(main.Path, "is_dir", denied)
    assert api.pick_folder() == {"ok": False, "cancelled": True}
    assert seen["directory"] == str(target.parent)


def test_accept_tos_is_confirmed_only_after_settings_save(tmp_path, monkeypatch):
    s = Settings(tmp_path / "config.json")

    def bare_api():
        api = main.Api.__new__(main.Api)
        api._state_lock = main.threading.RLock()
        api._settings = s
        api._cfg = {}
        return api

    api = bare_api()
    assert api.accept_tos() == {"ok": True}
    assert api._cfg["tos_accepted"] == main.TOS_VERSION
    assert s.load()["tos_accepted"] == main.TOS_VERSION

    api = bare_api()
    monkeypatch.setattr(s, "save", lambda data: False)
    result = api.accept_tos()
    assert result["ok"] is False and "설정을 저장하지 못했습니다" in result["error"]
    assert api._cfg == {}


def test_settings_corrupt_file_falls_back(tmp_path):
    p = tmp_path / "config.json"
    p.write_text("{not valid json", encoding="utf-8")
    assert Settings(p).load() == {}             # 손상 → 빈 dict (예외 X)


def test_settings_save_is_atomic_no_partial(tmp_path, monkeypatch):
    p = tmp_path / "config.json"
    s = Settings(p)
    assert s.save({"a": 1, "cookie_opt_in": False}) is True
    assert json.loads(p.read_text(encoding="utf-8")) == {
        "a": 1, "cookie_opt_in": False}

    # atomic replace 실패를 주입해도 디스크·메모리 설정은 모두 이전 상태여야 하고
    # mkstemp의 unique 임시 파일도 남지 않아야 한다.
    def fail_replace(src, dst):
        raise OSError("injected replace failure")

    monkeypatch.setattr(main.os, "replace", fail_replace)
    api = main.Api.__new__(main.Api)
    api._state_lock = main.threading.RLock()
    api._settings = s
    api._cfg = {"a": 1, "cookie_opt_in": False}
    api._analysis_contexts = {}
    result = api.set_cookie_opt_in(True)

    assert result == {"ok": False, "error": "설정을 저장하지 못했습니다",
                      "enabled": False}
    assert api._cfg == {"a": 1, "cookie_opt_in": False}
    assert json.loads(p.read_text(encoding="utf-8")) == api._cfg
    assert list(tmp_path.glob("config.json.*.tmp")) == []


# ------------------- FfmpegInstaller 무결성 검증 -------------------

def _make_zip(path, member, content=b"data"):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(member, content)


def test_verify_zip_rejects_too_small(tmp_path):
    p = tmp_path / "f.zip"
    _make_zip(p, "ffmpeg/bin/ffmpeg.exe")
    with pytest.raises(RuntimeError):           # 5MB 미만 → 비정상
        FfmpegInstaller._verify_zip(p)


def test_verify_zip_structure_and_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(FfmpegInstaller, "MIN_ZIP_BYTES", 0)
    monkeypatch.setattr(FfmpegInstaller, "MAX_ZIP_BYTES", 10**9)
    monkeypatch.setattr(FfmpegInstaller, "MIN_EXE_BYTES", 0)
    content = b"MZdata"
    good = tmp_path / "good.zip"
    _make_zip(good, "ffmpeg-x/bin/ffmpeg.exe", content)
    digest = FfmpegInstaller._sha256(good)
    FfmpegInstaller._verify_zip(
        good, digest, good.stat().st_size, len(content))

    with pytest.raises(RuntimeError):
        FfmpegInstaller._verify_zip(good, "deadbeef")
    with pytest.raises(RuntimeError):
        FfmpegInstaller._verify_zip(
            good, digest, good.stat().st_size, len(content) + 1)


def test_verify_zip_rejects_wrong_structure(tmp_path, monkeypatch):
    monkeypatch.setattr(FfmpegInstaller, "MIN_ZIP_BYTES", 0)
    monkeypatch.setattr(FfmpegInstaller, "MAX_ZIP_BYTES", 10**9)
    bad = tmp_path / "bad.zip"
    _make_zip(bad, "some/other/file.txt")
    with pytest.raises(RuntimeError):           # ffmpeg.exe 없음
        FfmpegInstaller._verify_zip(bad)


def test_ffmpeg_replace_with_retry_handles_transient_av_lock(tmp_path, monkeypatch):
    src = tmp_path / "ffmpeg.part.exe"
    dst = tmp_path / "ffmpeg.exe"
    src.write_bytes(b"MZok")
    real_replace = main.os.replace
    attempts = 0

    def flaky_replace(a, b):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError(32, "being used by another process")
        return real_replace(a, b)

    monkeypatch.setattr(main.os, "replace", flaky_replace)
    FfmpegInstaller._replace_with_retry(src, dst, attempts=5, delay=0.0)
    assert attempts == 3
    assert dst.read_bytes() == b"MZok"


def test_ffmpeg_static_pins_resolve_without_api(monkeypatch):
    tag = "autobuild-2026-08-30-12-34"
    name = "ffmpeg-pinned-win64-lgpl.zip"
    url = f"https://github.com/{FfmpegInstaller.GITHUB_REPO}/releases/download/{tag}/{name}"
    monkeypatch.setattr(FfmpegInstaller, "RELEASE_TAG", tag)
    monkeypatch.setattr(FfmpegInstaller, "ASSET_NAME", name)
    monkeypatch.setattr(FfmpegInstaller, "URL", url)
    monkeypatch.setattr(FfmpegInstaller, "EXPECTED_SIZE",
                        FfmpegInstaller.MIN_ZIP_BYTES)
    monkeypatch.setattr(FfmpegInstaller, "EXPECTED_SHA256", "a" * 64)
    monkeypatch.setattr(FfmpegInstaller, "EXPECTED_EXE_SIZE",
                        FfmpegInstaller.MIN_EXE_BYTES)
    monkeypatch.setattr(FfmpegInstaller, "EXPECTED_EXE_SHA256", "b" * 64)

    def network_forbidden(*args, **kwargs):
        raise AssertionError("static ffmpeg pin resolution must not use network metadata")

    monkeypatch.setattr(main.urllib.request, "urlopen", network_forbidden)
    asset = FfmpegInstaller._resolve_asset()
    assert (asset.url, asset.size, asset.sha256) == (
        url, FfmpegInstaller.MIN_ZIP_BYTES, "a" * 64)
    assert (asset.executable_size, asset.executable_sha256) == (
        FfmpegInstaller.MIN_EXE_BYTES, "b" * 64)


@pytest.mark.parametrize("field,empty", [("RELEASE_TAG", ""), ("ASSET_NAME", ""), ("URL", ""), ("EXPECTED_SIZE", 0), ("EXPECTED_SHA256", ""), ("EXPECTED_EXE_SIZE", 0), ("EXPECTED_EXE_SHA256", "")])
def test_ffmpeg_missing_static_pins_fail_before_network(monkeypatch, field, empty):
    monkeypatch.setattr(main.FfmpegInstaller, field, empty)
    called = False

    def unexpected_network(*args, **kwargs):
        nonlocal called
        called = True
        raise OSError("network must not be reached")

    monkeypatch.setattr(main.urllib.request, "urlopen", unexpected_network)
    with pytest.raises(RuntimeError):
        FfmpegInstaller._resolve_asset()
    assert called is False


# ----------------------- DRM 감지 -----------------------

def test_looks_like_drm():
    assert main.looks_like_drm("ERROR: This video is DRM protected")
    assert main.looks_like_drm("Widevine license required")
    assert main.looks_like_drm("Content uses PlayReady")
    assert not main.looks_like_drm("HTTP Error 403: Forbidden")
    assert not main.looks_like_drm("Sign in to confirm your age")


# ------------------- 매니페스트(HLS/DASH) 스캔 -------------------

def test_manifest_re_finds_hls_and_dash():
    html = (
        '<video><source src="https://cdn.x.com/a/master.m3u8?token=1"></video>'
        ' 그리고 https://cdn.x.com/b/manifest.mpd 도 있음'
    )
    found = main.MANIFEST_RE.findall(html)
    assert any(".m3u8" in u for u in found)
    assert any(".mpd" in u for u in found)


def test_manifest_re_ignores_plain_media():
    assert main.MANIFEST_RE.findall("https://x.com/video.mp4 https://x.com/a.jpg") == []


# ------------------- 폴백 헤더 / 시도 계획 -------------------

def test_headers_for_fills_referer_and_origin():
    h = Downloader._headers_for("https://site.com/watch?v=1")
    assert h["User-Agent"] == main.BROWSER_UA
    assert h["Origin"] == "https://site.com"
    assert h["Referer"] == "https://site.com/"


def _dl():
    return Downloader(on_progress=lambda d: None, on_done=lambda ok, e: None)


def _cfg(**kw):
    return DownloadConfig(
        url=kw.pop("url", "https://s.com/v"), out_dir=kw.pop("out_dir", "."),
        format_str=kw.pop("format_str", "FMT"),
        is_audio_only=kw.pop("is_audio_only", False),
        container="mp4", ffmpeg_dir=None, **kw)


def test_attempt_plan_escalates_for_video(monkeypatch):
    monkeypatch.setattr(main, "detect_cookie_browser", lambda: None)
    labels = [lbl for lbl, _ in _dl()._attempt_plan(_cfg())]
    assert labels[0] == "기본 다운로드"
    assert any("헤더" in l for l in labels)
    assert any("호환 포맷" in l for l in labels)
    assert any("최저 화질" in l for l in labels)


def test_attempt_plan_audio_skips_format_downgrade(monkeypatch):
    monkeypatch.setattr(main, "detect_cookie_browser", lambda: None)
    labels = [lbl for lbl, _ in _dl()._attempt_plan(
        _cfg(is_audio_only=True, format_str="bestaudio/best"))]
    assert not any("화질" in l for l in labels)        # 음성은 포맷 낮춤 없음


def test_attempt_plan_adds_cookie_step_when_explicitly_allowed():
    plan = _dl()._attempt_plan(_cfg(cookies_browser="chrome"))
    cookie_extra = next(extra for _label, extra in plan
                        if "cookiesfrombrowser" in extra)
    assert cookie_extra["cookiesfrombrowser"] == ("chrome", None, None, None)


def test_base_opts_has_socket_timeout_and_hooks():
    dl = _dl()
    dl._tmpdir = "/tmp/ssak-work"
    opts = dl._base_opts(_cfg())
    assert opts["socket_timeout"] == main.SOCKET_TIMEOUT
    assert opts["retries"] == 10 and opts["fragment_retries"] == 10
    assert "format" not in opts                         # 포맷은 시도별로 덮음


def test_scan_manifest_prefers_hls(monkeypatch):
    html = (b'<html>x = "https:\\/\\/c.com\\/v\\/index.mpd"; '
            b'y = "https://c.com/v/master.m3u8?a=1";</html>')

    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return html

    monkeypatch.setattr(main, "validate_public_http_url",
                        lambda url, **kwargs: url)
    monkeypatch.setattr(main, "_open_public_url",
                        lambda req, timeout=0: _Resp())
    got = Downloader._scan_manifest("https://c.com/watch")
    assert got == "https://c.com/v/master.m3u8?a=1"     # .m3u8 우선 + \/ 복원


# ------------------- UpdateChecker 판정 -------------------

def _uc():
    return main.UpdateChecker(current_version="1.0")


def test_interpret_new_version_carries_notes_and_url():
    d = _uc()._interpret({"latest_version": "2.0",
                          "release_notes": "메모",
                          "download_url": "https://attacker.example/dl"})
    assert d.kind == "new_version"
    assert d.latest_version == "2.0" and d.release_notes == "메모"
    assert d.download_url == (
        f"https://github.com/{main.GITHUB_RELEASE_REPO}/releases/tag/v2.0")
    assert "attacker.example" not in d.download_url


def test_interpret_kinds():
    # unsigned manifest의 killswitch/min_supported_version은 권한이 없다.
    assert _uc()._interpret({"killswitch": True}).kind == "uptodate"
    assert _uc()._interpret({"min_supported_version": "1.5"}).kind == "uptodate"
    assert _uc()._interpret({"latest_version": "1.0"}).kind == "uptodate"


def test_interpret_blocks_unsafe_download_url():
    d = _uc()._interpret({"latest_version": "2.0",
                          "download_url": "javascript:alert(1)"})
    assert d.download_url == (
        f"https://github.com/{main.GITHUB_RELEASE_REPO}/releases/tag/v2.0")
    assert "javascript:" not in d.download_url


# ------------------- 저장 단계 실패 판별 / 오류 문구 -------------------
# 배경: 4K 다운로드가 '받기'는 다 끝내고 마지막 이름 바꾸기에서 WinError 5 로
# 죽었는데, 앱은 재시도 사다리 맨 끝(best/worst)의 엉뚱한 영어 메시지를 띄웠다.

def test_looks_like_output_error():
    assert main.looks_like_output_error(
        "[WinError 5] 액세스가 거부되었습니다: 'a.temp.mp4' -> 'a.mp4'")
    assert main.looks_like_output_error("PermissionError: Permission denied")
    assert main.looks_like_output_error(
        "[WinError 32] 다른 프로세스가 사용 중이기 때문에")
    assert not main.looks_like_output_error(
        "ERROR: [youtube] x: Requested format is not available")


def test_friendly_error_explains_real_cause():
    out = main.friendly_error("[WinError 5] 액세스가 거부되었습니다: 'a' -> 'b'")
    assert "저장 폴더" in out and "WinError" not in out
    assert "화질" in main.friendly_error(
        "ERROR: [youtube] x: Requested format is not available.")
    assert "쿠키" in main.friendly_error(
        "ERROR: Could not copy Chrome cookie database. See ...")
    assert main.friendly_error("") == "다운로드에 실패했습니다."
    # 모르는 오류는 첫 줄만 남긴다 (마지막 줄은 잘린 경로 조각일 때가 많다)
    assert main.friendly_error("진짜 원인\n  -> 경로 조각") == "진짜 원인"


def test_friendly_error_never_shows_a_bare_error_label():
    """영상 조각을 받지 못한 오류는 'ERROR: ' 바로 뒤에서 줄이 바뀐다."""
    raw = "ERROR: \r[download] Got error: HTTP Error 404: Not Found. Giving up after 10 retries"
    assert main.friendly_error(raw).startswith("[download] Got error: HTTP Error 404")
    assert main.friendly_error("ERROR: ") == "다운로드에 실패했습니다."


# --------------- 작업 폴더 → 저장 폴더 옮기기 (_harvest) ---------------

def test_free_path_uniquifies(tmp_path):
    assert Downloader._free_path(str(tmp_path), "a.mp4") == tmp_path / "a.mp4"
    (tmp_path / "a.mp4").write_bytes(b"x")
    assert Downloader._free_path(str(tmp_path), "a.mp4") == tmp_path / "a (2).mp4"
    (tmp_path / "a (2).mp4").write_bytes(b"x")
    assert Downloader._free_path(str(tmp_path), "a.mp4") == tmp_path / "a (3).mp4"


def test_harvest_moves_only_finished_files(tmp_path):
    work, out = tmp_path / "work", tmp_path / "out"
    work.mkdir(), out.mkdir()
    (work / "영상.mp4").write_bytes(b"video")
    (work / "영상.f137.mp4.part").write_bytes(b"partial")   # 받다 만 조각
    (work / "영상.webp").write_bytes(b"thumb")              # 심고 남은 썸네일

    seen: list[str] = []
    dl = Downloader(on_progress=lambda d: None, on_done=lambda ok, e: None,
                    on_item_done=lambda vid, fp=None, dims=None:
                    seen.append(fp))
    dl._tmpdir = str(work)
    dl._harvest(str(out))

    assert (out / "영상.mp4").read_bytes() == b"video"
    assert sorted(p.name for p in out.iterdir()) == ["영상.mp4"]
    assert seen == [str(out / "영상.mp4")]     # 진짜 경로로 UI 에 정정 통보


def test_harvest_skips_half_merged_file(tmp_path):
    """'제목.temp.mp4' 는 합치다 만 깨진 파일이라 내보내면 안 된다."""
    work, out = tmp_path / "work", tmp_path / "out"
    work.mkdir(), out.mkdir()
    (work / "영상.temp.mp4").write_bytes(b"half")
    (work / "내.temp.영상.mp4").write_bytes(b"ok")   # 이름에 .temp 가 낀 정상 파일

    dl = _dl()
    dl._tmpdir = str(work)
    dl._harvest(str(out))

    assert not (out / "영상.temp.mp4").exists()
    assert (out / "내.temp.영상.mp4").read_bytes() == b"ok"


def test_harvest_never_overwrites_existing(tmp_path):
    """같은 영상을 두 번 받아도 기존 파일을 건드리지 않는다.
    예전엔 여기서 덮어쓰기를 시도하다 '액세스가 거부' 로 다운로드가 죽었다."""
    work, out = tmp_path / "work", tmp_path / "out"
    work.mkdir(), out.mkdir()
    (out / "영상.mp4").write_bytes(b"old")
    (work / "영상.mp4").write_bytes(b"new")

    dl = _dl()
    dl._tmpdir = str(work)
    dl._harvest(str(out))

    assert (out / "영상.mp4").read_bytes() == b"old"        # 기존 파일 그대로
    assert (out / "영상 (2).mp4").read_bytes() == b"new"


def test_base_opts_works_inside_workdir(tmp_path):
    """yt-dlp 는 작업 폴더 안에서만 일한다 → 저장 폴더 충돌 자체가 없다."""
    dl = _dl()
    dl._tmpdir = str(tmp_path / "work")
    opts = dl._base_opts(_cfg(out_dir=str(tmp_path / "out")))
    assert opts["paths"] == {"home": dl._tmpdir, "temp": dl._tmpdir}


def test_base_opts_fails_closed_without_workdir(tmp_path, monkeypatch):
    dl = _dl()
    dl._tmpdir = None
    with pytest.raises(RuntimeError):
        dl._base_opts(_cfg(out_dir=str(tmp_path / "out")))

    done = []
    guarded = Downloader(on_progress=lambda d: None,
                         on_done=lambda ok, e: done.append((ok, e)))
    monkeypatch.setattr(guarded, "_make_workdir", lambda out_dir: None)
    guarded.run(_cfg(out_dir=str(tmp_path / "out")))
    assert done and done[-1][0] is False
    assert "작업 폴더" in done[-1][1]
    assert not (tmp_path / "out").exists()


# ------------------- 재시도 사다리의 오류 보고 -------------------

class _FakeYDL:
    """download() 가 정해진 예외를 던지는 yt_dlp.YoutubeDL 대역."""
    raises: Exception = RuntimeError("boom")
    calls: list[int] = []

    def __init__(self, opts): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def download(self, urls):
        type(self).calls.append(1)
        raise type(self).raises


def _run_with_fake_ydl(monkeypatch, tmp_path, exc):
    _FakeYDL.calls = []
    _FakeYDL.raises = exc
    monkeypatch.setattr(main.yt_dlp, "YoutubeDL", _FakeYDL)
    monkeypatch.setattr(main.Downloader, "_try_stage2", lambda self, c, b: False)
    monkeypatch.setattr(main, "detect_cookie_browser", lambda: None)
    done: list[tuple] = []
    dl = Downloader(on_progress=lambda d: None,
                    on_done=lambda ok, e: done.append((ok, e)))
    dl.run(_cfg(url="https://s.com/v", out_dir=str(tmp_path)))
    return done[-1], len(_FakeYDL.calls)


def test_reports_first_error_not_last(monkeypatch, tmp_path):
    """사다리 맨 끝은 'best/worst 로 낮춰보기'라 유튜브에선 늘 같은 말로
    끝난다. 그 메시지가 첫 시도의 진짜 원인을 덮으면 안 된다."""
    (ok, err), tries = _run_with_fake_ydl(
        monkeypatch, tmp_path, RuntimeError("ERROR: 첫 시도가 알려준 진짜 원인"))
    assert ok is False
    assert "진짜 원인" in err
    assert tries > 1                     # 사다리는 정상적으로 다 타봤다


def test_stops_retrying_on_output_error(monkeypatch, tmp_path):
    """저장 실패는 방식을 바꿔도 똑같이 실패한다 → 즉시 멈추고 원인을 알린다."""
    (ok, err), tries = _run_with_fake_ydl(
        monkeypatch, tmp_path,
        OSError("[WinError 5] 액세스가 거부되었습니다: 'a.temp.mp4' -> 'a.mp4'"))
    assert ok is False
    assert tries == 1                    # 사다리를 타지 않는다
    assert "저장 폴더" in err


# ------------------- 앱 안 업데이트(게시자 서명) -------------------

def test_setup_args_match_installer_script():
    """앱이 넘기는 설치 인자와 설치 프로그램의 다시 켜기 계약을 함께 본다."""
    assert "/SILENT" in main.update_product.SETUP_ARGS
    assert "/NORESTART" in main.update_product.SETUP_ARGS
    assert main.update_product.ASSET_NAME == "SsakSsakKimchiDownloader-Setup.exe"
    root = main.Path(__file__).parent
    iss = (root / "installer.iss").read_text(encoding="utf-8-sig")
    common = (root / "installer_common.iss").read_text(encoding="utf-8-sig")
    assert "OutputBaseFilename={#MyOutputBaseFilename}" in common
    assert 'MyOutputBaseFilename "SsakSsakKimchiDownloader-Setup"' in iss
    assert "{param:RELAUNCH|}" in common
    assert 'Source: "engine\\*"' not in iss

    lock = json.loads((root / "bundle-release-lock.json").read_text(encoding="utf-8"))
    bundle = (root / "prepare_bundle.py").read_text(encoding="utf-8")
    assert lock["npm_version"] == "10.9.3"
    assert f'NPM_VERSION = "{lock["npm_version"]}"' in bundle
    assert 'node, str(npm_cli), "ci"' in bundle
    assert 'node, str(tsc)' in bundle
    assert 'node, str(npm_cli), "prune"' in bundle
    assert 'run(["npm"' not in bundle and "def build_engine" not in bundle
    assert "NPM_CONFIG_USERCONFIG" in bundle and "NPM_CONFIG_CACHE" in bundle


# ------------- unsigned version.json 권한 축소 -------------

def test_interpret_carries_no_installer_override():
    d = _uc()._interpret({"latest_version": "2.0",
                          "installer_url": "https://attacker.example/s.exe",
                          "installer_sha256": "abc", "installer_size": 12})
    assert not hasattr(d, "installer_url")
    assert d.download_url.endswith("/releases/tag/v2.0")
    assert "attacker.example" not in d.download_url


def test_interpret_blocks_unsafe_installer_url():
    d = _uc()._interpret({"latest_version": "2.0",
                          "installer_url": "file:///C:/evil.exe"})
    assert not hasattr(d, "installer_url")
    assert d.kind == "new_version"


def test_interpret_defaults_to_release_page():
    """unsigned 안내는 새 버전이 있다는 사실만 알리고, 실행 파일은 서명 목록이 정한다."""
    d = _uc()._interpret({"latest_version": "2.0"})
    assert not hasattr(d, "installer_size")
    assert d.download_url == (
        f"https://github.com/{main.GITHUB_RELEASE_REPO}/releases/tag/v2.0")


def test_interpret_force_update_can_self_install():
    """unsigned min_supported_version은 강제 상태를 만들지 못한다."""
    current = _uc()._interpret({"min_supported_version": "9.9"})
    newer = _uc()._interpret({"min_supported_version": "9.9",
                              "latest_version": "2.0"})
    assert current.kind == "uptodate"
    assert newer.kind == "new_version" and newer.latest_version == "2.0"


# ------------------- 작업 폴더 위치 / 뒷정리 -------------------

def test_workdir_defaults_to_app_folder(monkeypatch, tmp_path):
    """저장 폴더와 같은 드라이브면 앱 폴더에 만든다 (저장 폴더는 안 건드림)."""
    app_root = tmp_path / "app"
    monkeypatch.setattr(main, "download_temp_root", lambda: app_root)
    # _same_volume은 Windows 드라이브 문자 기반이라 POSIX에선 항상 False —
    # 이 테스트는 '같은 드라이브' 시나리오 자체가 목적이므로 스텁한다.
    monkeypatch.setattr(main.Downloader, "_same_volume",
                        staticmethod(lambda a, b: True))
    out = tmp_path / "out"
    work = _dl()._make_workdir(str(out))
    assert work is not None
    assert main.Path(work).parent == app_root
    assert not out.exists()


def test_workdir_follows_save_dir_on_other_volume(monkeypatch, tmp_path):
    """다른 드라이브면 저장 폴더 안에 만든다 — 안 그러면 마지막 '옮기기'가
    통째 복사가 돼서 4K·8K 에서 눈에 띄게 느려진다."""
    monkeypatch.setattr(main, "download_temp_root", lambda: tmp_path / "app")
    monkeypatch.setattr(main.Downloader, "_same_volume",
                        staticmethod(lambda a, b: False))
    out = tmp_path / "out"
    work = main.Path(_dl()._make_workdir(str(out)))
    assert work.parent == out / main.WORKDIR_NAME


def test_run_cleans_up_workdir_in_save_dir(monkeypatch, tmp_path):
    """작업 폴더 껍데기가 저장 폴더에 남으면 안 된다 (v1.8 에서 고친 문제)."""
    monkeypatch.setattr(main, "download_temp_root", lambda: tmp_path / "app")
    monkeypatch.setattr(main.Downloader, "_same_volume",
                        staticmethod(lambda a, b: False))
    out = tmp_path / "out"
    (ok, _err), _ = _run_with_fake_ydl_in(monkeypatch, out, RuntimeError("nope"))
    assert ok is False
    assert not (out / main.WORKDIR_NAME).exists()


def _run_with_fake_ydl_in(monkeypatch, out_dir, exc):
    _FakeYDL.calls = []
    _FakeYDL.raises = exc
    monkeypatch.setattr(main.yt_dlp, "YoutubeDL", _FakeYDL)
    monkeypatch.setattr(main.Downloader, "_try_stage2", lambda self, c, b: False)
    monkeypatch.setattr(main, "detect_cookie_browser", lambda: None)
    done: list[tuple] = []
    dl = Downloader(on_progress=lambda d: None,
                    on_done=lambda ok, e: done.append((ok, e)))
    dl.run(_cfg(url="https://s.com/v", out_dir=str(out_dir)))
    return done[-1], len(_FakeYDL.calls)


# -------- v1.11.4: 썸네일 / MP4 호환 변환 / 탐색기 선택 / 대기열 --------

def test_quality_choices_match_the_reported_maximum_height(api, monkeypatch):
    result = main.AnalysisResult(
        title="영상", meta="🎬 채널  ·  ⏱ 1:00  ·  최대 2160p",
        heights=[360, 720, 1080, 2160])
    monkeypatch.setattr(api._analyzer, "probe", lambda *a, **k: result)
    analyzed = api.analyze("https://example.com/v")
    assert analyzed["ok"] is True and "최대 2160p" in analyzed["meta"]
    assert "2160p (4K)" in analyzed["qualities"]
    assert "4320p (8K)" not in analyzed["qualities"]
    assert main.VideoAnalyzer._heights({"formats": [
        {"width": 1080, "height": 1920, "vcodec": "vp9", "ext": "mp4"}]}) == [1080]


def test_video_analyzer_thumb_fetches_validated_data_uri(monkeypatch):
    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01"

    class _ThumbResp:
        def __init__(self, payload: bytes):
            self._payload = payload
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return self._payload[:n] if n >= 0 else self._payload

    monkeypatch.setattr(main, "validate_public_http_url", lambda url, **kw: url)
    monkeypatch.setattr(main, "_open_public_url",
                        lambda req, timeout=0: _ThumbResp(jpeg_bytes))
    uri = main.VideoAnalyzer._thumb({
        "thumbnails": [
            {"url": "http://insecure.example/t.jpg", "width": 480},
            {"url": "https://cdn.example/t480.jpg", "width": 480},
        ],
    })
    assert uri.startswith("data:image/jpeg;base64,")

    # HTML/비이미지 응답은 거부한다.
    monkeypatch.setattr(main, "_open_public_url",
                        lambda req, timeout=0: _ThumbResp(b"<html>nope</html>"))
    assert main.VideoAnalyzer._thumb({"thumbnail": "https://cdn.example/bad.jpg"}) == ""


def test_ensure_mp4_compatible_converts_vp9_and_skips_clean_h264(monkeypatch, tmp_path):
    ffmpeg_dir = tmp_path / "bin"
    ffmpeg_dir.mkdir()
    ffmpeg_name = "ffmpeg.exe" if main.sys.platform == "win32" else "ffmpeg"
    (ffmpeg_dir / ffmpeg_name).write_bytes(b"MZ")

    work = tmp_path / "work"
    work.mkdir()
    clip = work / "reel.mp4"
    clip.write_bytes(b"vp9-raw")

    dl = _dl()
    dl._tmpdir = str(work)
    cfg = DownloadConfig(
        url="https://s.com/v", out_dir=str(tmp_path / "out"),
        format_str="FMT", is_audio_only=False,
        container="mp4", ffmpeg_dir=str(ffmpeg_dir),
    )

    # 1) 이미 깨끗한 H.264 + AAC-LC 면 재인코딩하지 않는다.
    monkeypatch.setattr(
        Downloader, "_inspect_mp4_streams",
        staticmethod(lambda exe, m: ("h264", "aac", "Stream #0:1: Audio: aac (LC)", False)),
    )
    popen_calls: list[list[str]] = []
    monkeypatch.setattr(main.subprocess, "Popen",
                        lambda cmd, **kw: popen_calls.append(cmd))
    dl._ensure_mp4_compatible(cfg)
    assert popen_calls == []
    assert clip.read_bytes() == b"vp9-raw"

    # 2) VP9 / HE-AAC 스트림이면 h264_mf + aac + +faststart 변환으로 교체한다.
    monkeypatch.setattr(
        Downloader, "_inspect_mp4_streams",
        staticmethod(lambda exe, m: ("vp9", "aac", "Stream #0:1: Audio: aac (HE-AAC)", True)),
    )

    class _FakeProc:
        def __init__(self, cmd):
            popen_calls.append(cmd)
            main.Path(cmd[-1]).write_bytes(b"h264-converted")
            self.returncode = 0
            self.stderr = None
        def poll(self): return 0

    monkeypatch.setattr(main.subprocess, "Popen", lambda cmd, **kw: _FakeProc(cmd))
    dl._ensure_mp4_compatible(cfg)
    assert len(popen_calls) == 1
    assert "h264_mf" in popen_calls[0] and "+faststart" in popen_calls[0]
    # LGPL 빌드에 없는 인코더를 부르거나 품질값을 빼먹으면 변환이 실패하거나 화질이 무너진다.
    assert not {"libx264", "libx265"} & set(popen_calls[0])
    assert popen_calls[0][popen_calls[0].index("-quality") + 1] == "70"
    # 본 영상만 다시 인코딩하고 표지는 그대로 옮긴다.
    maps = [popen_calls[0][i + 1] for i, arg in enumerate(popen_calls[0]) if arg == "-map"]
    assert maps == ["0:V:0", "0:disp:attached_pic?", "0:a:0?"]
    assert popen_calls[0][popen_calls[0].index("-c:v") + 1] == "copy"
    assert popen_calls[0].index("-c:v") < popen_calls[0].index("-c:v:0")
    assert clip.read_bytes() == b"h264-converted" and dl.compat_failed is False


def _mp4(seconds=2.0, sound=None, scales=(12800, 44100), cover=False, cut=0, version=0):
    """시험용 MP4 뼈대. 길이는 tkhd, 시간 단위는 mdhd 에 있다."""
    def box(kind, data):
        return main.struct.pack(">I4s", len(data) + 8, kind) + data

    def full(before, *values):
        wide = {0: 4, 1: 8}[version]
        return bytes([version, 0, 0, 0]) + b"\0" * (2 * wide) + before + b"".join(values)

    def num(value):
        return main.struct.pack(">Q" if version else ">I", value)

    def track(name, length, scale):
        tkhd = box(b"tkhd", full(b"\0" * 8, num(int(length * 1000)), b"\0" * 60))
        mdhd = box(b"mdhd", full(main.struct.pack(">I", scale), num(0), b"\0" * 4))
        hdlr = box(b"hdlr", b"\0" * 8 + name + b"\0" * 13)
        return box(b"trak", tkhd + box(b"mdia", (b"" if scale is None else mdhd) + hdlr))

    moov = box(b"mvhd", full(main.struct.pack(">I", 1000), num(0), b"\0" * 80))
    moov += track(b"vide", seconds, scales[0])
    moov += track(b"soun", seconds if sound is None else sound, scales[1])
    if cover:
        moov += box(b"udta", box(b"meta", b"\0" * 4 + box(b"ilst", box(b"covr", b"png"))))
    data = box(b"ftyp", b"isom") + box(b"moov", moov) + box(b"mdat", b"x" * 300)
    return data[:len(data) - cut]


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("cover", [False, True])
@pytest.mark.parametrize("scales, broken", [
    ((12800, 44100), False), ((0, 44100), True), ((12800, 0), True)])
def test_a_broken_main_track_is_found_behind_a_cover(
        monkeypatch, tmp_path, version, cover, scales, broken):
    """표지는 정상이고, 주 트랙의 시간 단위 0 은 표지가 있어도 찾는다."""
    media = tmp_path / "a.mp4"
    media.write_bytes(_mp4(scales=scales, cover=cover, version=version))
    tracks = main.read_mp4_tracks(media)
    assert tracks == main.Mp4Tracks({"vide": 2.0, "soun": 2.0}, cover, broken, False)
    noise = "stream 0, timescale not set\n" * (1 if cover else 0)
    monkeypatch.setattr(main.subprocess, "run", lambda *a, **kw: main.subprocess.CompletedProcess(
        a, 1, "", noise + "  Stream #0:0: Video: h264 (High)\n  Stream #0:1: Audio: aac (LC)\n"
                          "  Stream #0:2: Video: png, rgb24 (attached pic)"))
    assert Downloader._inspect_mp4_streams(main.Path("f"), media)[::3] == ("h264", broken)


def test_unreadable_mp4_structures_are_not_judged(tmp_path):
    media = tmp_path / "a.mp4"
    for data in (b"", b"\x1a\x45\xdf\xa3 webm in disguise", _mp4()[:200], b"\0\0\0\x10moov" + b"\xff" * 8):
        media.write_bytes(data)
        assert main.read_mp4_tracks(media) is None
    media.write_bytes(_mp4(seconds=0) + b"trailing junk after the last box")
    tracks = main.read_mp4_tracks(media)            # 조각 MP4 는 길이를 모르고, 꼬리 쓰레기는 잘림이 아니다
    assert tracks.seconds == {"vide": 0.0, "soun": 0.0} and not tracks.truncated


@pytest.mark.parametrize("source, results, damaged, tried", [
    (_mp4(), [_mp4()], False, 1),
    (_mp4(), [_mp4(seconds=2.3)], False, 1),
    (_mp4(cut=100), [], True, 0),                                 # 잘린 원본은 변환하지 않는다
    (_mp4(), [_mp4(seconds=1.2)] * 2, True, 2),                   # 둘 다 짧게 만든다
    (_mp4(), [_mp4(sound=0.1), _mp4()], False, 2),                # 두 번째 인코더는 맞게 만든다
    (_mp4(cover=True), [_mp4()] * 2, True, 2),                    # 표지가 사라졌다
    (_mp4(seconds=0), [_mp4()], False, 1),                        # 길이를 모르는 원본
])
def test_a_result_that_differs_from_the_source_is_not_saved(
        monkeypatch, tmp_path, source, results, damaged, tried):
    (tmp_path / "ffmpeg.exe").write_bytes(b"MZ")
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.mp4").write_bytes(source)
    runs = []

    class Proc:
        returncode, stderr = 0, None

        def __init__(self, cmd, **kw):
            main.Path(cmd[-1]).write_bytes(results[len(runs)])
            runs.append(cmd)

        def poll(self): return 0

    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.setattr(main.subprocess, "Popen", Proc)
    monkeypatch.setattr(Downloader, "_inspect_mp4_streams",
                        staticmethod(lambda exe, m: ("vp9", "aac", "", False)))
    dl = _dl()
    dl._tmpdir = str(work)
    dl._ensure_mp4_compatible(DownloadConfig(
        url="https://s.com/v", out_dir=str(tmp_path / "out"), format_str="FMT",
        is_audio_only=False, container="mp4", ffmpeg_dir=str(tmp_path)))
    assert len(runs) == tried and (dl.damaged, dl.compat_failed) == (damaged, damaged)
    assert (work / "a.mp4").read_bytes() == (source if damaged else results[-1])
    assert [p.name for p in work.iterdir()] == ["a.mp4"]


@pytest.mark.parametrize("data, acodec, damaged", [
    (b"<html>blocked</html>", "", True), (_mp4(), "aac", False)])
def test_a_file_that_cannot_be_opened_is_reported(monkeypatch, tmp_path, data, acodec, damaged):
    (tmp_path / "ffmpeg.exe").write_bytes(b"MZ")
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.mp4").write_bytes(data)
    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.setattr(Downloader, "_inspect_mp4_streams",
                        staticmethod(lambda exe, m: ("", acodec, "", False)))
    dl = _dl()
    dl._tmpdir = str(work)
    dl._ensure_mp4_compatible(DownloadConfig(
        url="https://s.com/v", out_dir=str(tmp_path / "out"), format_str="FMT",
        is_audio_only=False, container="mp4", ffmpeg_dir=str(tmp_path)))
    assert dl.damaged is damaged


def _webm(size, body, width=8):
    head = b"\x1a\x45\xdf\xa3\x84abcd\x18\x53\x80\x67"
    return head + ((1 << 7 * width) + size).to_bytes(width) + b"x" * body


@pytest.mark.parametrize("data, problem", [
    (_mp4(), ""), (_mp4(cut=50), "truncated"), (_mp4(scales=(0, 1)), "timescale"),
    (_webm(100, 100), ""), (_webm(100, 60), "truncated"), (_webm(100, 60, 1), "truncated"),
    (_mp4()[:200], "unreadable"), (b"\0\0\0\x0cftypavif\0\0\0\x08meta\0\0\0\x08mdat", ""),
    (_webm((1 << 56) - 1, 60), ""), (b"", ""), (b"ID3 something else", ""), (b"\x1a\x45\xdf\xa3", "")])
def test_a_download_cut_short_is_recognised(tmp_path, data, problem):
    (tmp_path / "a").write_bytes(data)
    assert main.broken_download(tmp_path / "a") == problem


@pytest.mark.parametrize("data, damaged, kept", [
    (_mp4(), False, False), (_mp4(cut=50), True, True), (_mp4(scales=(0, 1)), False, True)])
def test_a_broken_download_is_checked_before_it_is_rewritten(monkeypatch, tmp_path, data, damaged, kept):
    """메타데이터를 넣으면 파일이 새로 쓰여 잘린 흔적이 사라진다. 그 전에 보고 원본을 남긴다."""
    from yt_dlp.postprocessor import FFmpegMetadataPP, FFmpegMergerPP
    ran = []
    for cls in (FFmpegMetadataPP, FFmpegMergerPP):
        monkeypatch.setattr(cls, "run", lambda self, info: (ran.append(type(self).__name__), ([], info))[1])
    media = tmp_path / "a.mp4"
    media.write_bytes(data)
    with main._guarded_youtube_dl({"quiet": True}) as ydl:
        ydl.run_pp(FFmpegMetadataPP(ydl), {"ext": "mp4", "filepath": str(media)})
    assert ydl._ssak_damaged is damaged and (ran == []) is kept
    ran.clear()
    with main._guarded_youtube_dl({"quiet": True}) as ydl:        # 따로 받은 영상과 소리는 합쳐야 한다
        info = {"ext": "mp4", "filepath": "merged", "__files_to_merge": [str(media)]}
        for cls in (FFmpegMergerPP, FFmpegMetadataPP):
            ydl.run_pp(cls(ydl), info)
    assert ydl._ssak_damaged is kept and len(ran) == 2


@pytest.mark.parametrize("stage2", [False, True])
@pytest.mark.parametrize("data, container, audio, ffmpeg, damaged", [
    (_mp4(), "mkv", False, True, False),
    (_mp4(scales=(0, 1)), "mp4", False, False, True),      # 고칠 FFmpeg 가 없다
    (_mp4(scales=(0, 1)), "mkv", False, True, True),       # MP4 가 아니면 고치지 않는다
    (_mp4(scales=(0, 1)), "mp3", True, True, True),
    (_mp4(scales=(0, 1)), "mp4", False, True, True),       # 변환이 고치지 못하고 남겼다
    (_mp4(cut=50), "mkv", False, True, True),
    (_mp4()[:200], "mp4", False, False, True)])
def test_damage_that_is_left_is_always_reported(
        monkeypatch, tmp_path, stage2, data, container, audio, ffmpeg, damaged):
    def download(self, urls):
        if stage2 and urls != ["https://cdn.example/m.m3u8"]:
            raise main.yt_dlp.utils.DownloadError("unsupported")
        media = main.Path(self.params["paths"]["home"]) / "a.mp4"
        media.write_bytes(data)
        self.run_pp(main.yt_dlp.postprocessor.MoveFilesAfterDownloadPP(self),
                    {"ext": "mp4", "filepath": str(media)})

    if stage2 and not ffmpeg:
        pytest.skip("2단계는 FFmpeg 가 있을 때만 받는다")
    monkeypatch.setattr(main.yt_dlp.YoutubeDL, "download", download)
    monkeypatch.setattr(main, "validate_public_http_url", lambda url, **kw: url)
    monkeypatch.setattr(Downloader, "_scan_manifest", staticmethod(lambda url: "https://cdn.example/m.m3u8"))
    done = []
    dl = Downloader(on_progress=lambda d: None, on_done=lambda ok, e: done.append((ok, e)))
    monkeypatch.setattr(dl, "_ensure_mp4_compatible", lambda cfg: None)
    dl.run(DownloadConfig(url="https://example.com/v", out_dir=str(tmp_path / "out"), format_str="best",
                          is_audio_only=audio, container=container, embed_metadata=False,
                          ffmpeg_dir=str(tmp_path) if ffmpeg else None))
    assert done == [(True, None)] and dl.damaged is damaged


def test_a_repaired_timescale_is_not_reported(tmp_path):
    (tmp_path / "a.mp4").write_bytes(_mp4())
    dl = _dl()
    dl._tmpdir, dl.damaged = str(tmp_path), False
    dl._note_damage(DownloadConfig(
        url="https://s.com/v", out_dir="", format_str="FMT", is_audio_only=False, container="mp4",
        ffmpeg_dir=str(tmp_path)), type("Ydl", (), {"_ssak_damaged": False, "_ssak_bad_timescale": True}))
    assert dl.damaged is False


def test_a_huge_moov_is_not_read_into_memory(monkeypatch, tmp_path):
    media = tmp_path / "a.mp4"
    media.write_bytes(_mp4())
    assert main.read_mp4_tracks(media) is not None
    monkeypatch.setattr(main, "MP4_MOOV_MAX_BYTES", 100)
    assert main.read_mp4_tracks(media) is None and main.broken_download(media) == "unreadable"


def _head(kind, size, wide=False):
    return main.struct.pack(">I4sQ", 1, kind, size) if wide else main.struct.pack(">I4s", size, kind)


@pytest.mark.parametrize("data, problem", [
    (_head(b"moov", 500) + b"x" * 60, "unreadable"),                     # 잘린 선언
    (_head(b"moov", 300 << 20) + b"x" * 60, "unreadable"),
    (_head(b"moov", 200 << 20) + b"x" * 60, "unreadable"),               # 상한보다 작은 거짓 선언
    (_head(b"moov", 1 << 40, True) + b"x" * 60, "unreadable"),
    (_head(b"moov", (1 << 63) + 5, True) + b"x" * 60, "unreadable"),
    (_head(b"moov", (1 << 64) - 1, True) + b"x" * 60, "unreadable"),
    (_head(b"moov", 1), "unreadable"),                                   # 64비트 크기 칸에서 끊김
    (_head(b"mdat", 1) + b"\0\0\0", "unreadable"),
    (_head(b"moov", 40) + _head(b"trak", (1 << 64) - 1, True) + _head(b"free", (1 << 63) + 9, True), "unreadable"),
    (_mp4()[12:] + _head(b"mdat", (1 << 64) - 1, True), "truncated"),
    (_mp4()[12:], ""), (_mp4(cover=True)[12:], ""), (_mp4(version=1)[12:], ""),
    (_mp4()[12:] + _head(b"mdat", 16 + 60, True) + b"x" * 60, "")])      # 정상 파일도 64비트 크기를 쓴다
@pytest.mark.parametrize("ftyp", [_head(b"ftyp", 12) + b"isom", b""])
def test_declared_sizes_are_not_trusted(tmp_path, ftyp, data, problem):
    """선언한 크기만큼 할당하거나 예외를 내지 않고, 정상 파일은 손상으로 보지 않는다."""
    import tracemalloc
    media = tmp_path / "a.mp4"
    media.write_bytes(ftyp + data)
    tracemalloc.start()
    try:
        assert main.broken_download(media) == problem
        assert tracemalloc.get_traced_memory()[1] < 1 << 20
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("size, problem", [
    (b"\x01" + b"\xff" * 6 + b"\xf0", "truncated"), (b"\x00" + b"\xff" * 8, "")])     # 뒤는 규격에 없는 값
def test_a_webm_header_with_an_absurd_size_is_safe(tmp_path, size, problem):
    (tmp_path / "a").write_bytes(b"\x1a\x45\xdf\xa3" + size + b"x" * 60)
    assert main.broken_download(tmp_path / "a") == problem


def test_a_chatty_ffmpeg_does_not_hang_the_conversion(monkeypatch, tmp_path):
    """오류 출력이 파이프 크기(64KiB)를 넘어도 끝까지 간다. 진짜 하위 프로세스로 본다."""
    (tmp_path / "ffmpeg.exe").write_bytes(b"MZ")
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.mp4").write_bytes(_mp4())
    real = main.subprocess.Popen
    script = "import sys; sys.stderr.write('e' * 300_000 + 'last words'); sys.exit(1)"
    monkeypatch.setattr(main.subprocess, "Popen",
                        lambda cmd, **kw: real([main.sys.executable, "-I", "-c", script], **kw))
    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.setattr(Downloader, "_inspect_mp4_streams",
                        staticmethod(lambda exe, m: ("vp9", "aac", "", False)))
    logged = []
    monkeypatch.setattr(main.log, "warning", lambda msg, *a, **kw: logged.append(msg % a))
    dl = _dl()
    dl._tmpdir = str(work)
    worker = main.threading.Thread(target=dl._ensure_mp4_compatible, daemon=True, args=(
        DownloadConfig(url="https://s.com/v", out_dir=str(tmp_path), format_str="FMT",
                       is_audio_only=False, container="mp4", ffmpeg_dir=str(tmp_path)),))
    worker.start()
    worker.join(20)
    hung = worker.is_alive()
    dl._cancel_event.set()
    assert not hung and dl.compat_failed and not dl.damaged
    assert len(logged) == 2 and logged[0].endswith("last words")


def test_ytdlp_never_looks_for_an_unverified_ffmpeg(monkeypatch, tmp_path):
    """확인된 폴더를 주지 않으면 캐시나 PATH 에 ffmpeg 가 있어도 yt-dlp 가 찾지 못한다."""
    from yt_dlp.postprocessor import ffmpeg as pp
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    main.ffmpeg_cache_dir().mkdir(parents=True)
    (main.ffmpeg_cache_dir() / "ffmpeg.exe").write_bytes(b"MZ rejected")
    monkeypatch.setenv("PATH", str(main.ffmpeg_cache_dir()))
    asked = []
    monkeypatch.setattr(pp, "_get_exe_version_output", lambda exe, args: asked.append(exe))
    for opts in ({"quiet": True}, {"quiet": True, "ffmpeg_location": None}):
        with main._guarded_youtube_dl(opts) as ydl:
            assert not pp.FFmpegFixupStretchedPP(ydl).available
            assert not pp.FFmpegPostProcessor().available          # yt-dlp 안에는 ydl 없이 묻는 곳도 있다
    assert not any(asked)
    with main._guarded_youtube_dl({"quiet": True, "ffmpeg_location": str(tmp_path)}) as ydl:
        assert not pp.FFmpegFixupStretchedPP(ydl).available        # 폴더에 ffmpeg.exe 가 없다
    assert not any(asked)


def test_only_the_verified_ffmpeg_is_ever_started(monkeypatch, tmp_path):
    """확인한 ffmpeg.exe 옆이나 PATH 에 다른 실행 파일이 있어도 yt-dlp 가 띄우지 못한다."""
    from yt_dlp.postprocessor import ffmpeg as pp
    from yt_dlp.utils import Popen, check_executable
    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.setattr(main, "_YTDLP_EXECUTABLES", set())
    started = []
    monkeypatch.setattr(main.subprocess.Popen, "__init__",
                        lambda self, args, *a, **kw: (started.append(args), (_ for _ in ()).throw(OSError()))[1])
    for name in ("ffmpeg.exe", "ffmpeg", "ffprobe.exe", "ffprobe"):
        (tmp_path / name).write_bytes(b"MZ")
    with main._guarded_youtube_dl({"quiet": True, "ffmpeg_location": str(tmp_path)}) as ydl:
        for tool in (pp.FFmpegPostProcessor(ydl), pp.FFmpegPostProcessor()):
            assert not tool.probe_available and not tool.available
    for name in ("AtomicParsley", "deno", str(tmp_path / "ffprobe.exe")):
        assert not check_executable(name)
    with pytest.raises(PermissionError):
        Popen("ffprobe", shell=True)
    assert {cmd[0] for cmd in started} == {str(tmp_path / "ffmpeg.exe")}


@pytest.mark.parametrize("listing, expected", [
    ("  Stream #0:0: Video: h264\n  Stream #0:1(eng): Audio: aac\n", (None, 2)),
    ("  Stream #0:0: Video: h264\n    Metadata:\n      title: mimetype : image/jpeg\n"
     "  Stream #0:1: Video: mjpeg (attached pic)\n    Metadata:\n      filename        : cover.jpg\n"
     "      mimetype        : image/jpeg\n  Stream #0:2: Audio: aac\n", (1, 3))])
def test_mkv_streams_are_counted_with_ffmpeg(monkeypatch, listing, expected):
    ran = []
    monkeypatch.setattr(main.subprocess, "run", lambda cmd, **kw: (
        ran.append(cmd[0]), main.subprocess.CompletedProcess(cmd, 1, "", listing))[1])
    pp = type("PP", (), {"executable": "ffmpeg"})
    assert main._mkv_stream_number(pp, "a.mkv", ("tags", "mimetype"), "image/jpeg") == expected
    assert ran == ["ffmpeg"]
    listing = ""
    with pytest.raises(main.yt_dlp.utils.PostProcessingError):
        main._mkv_stream_number(pp, "a.mkv", (), "image/jpeg")


@pytest.mark.parametrize("kind, kept", [("unknown", True), ("pinned", False), ("legacy", False)])
def test_the_installer_overwrites_only_its_own_files(monkeypatch, tmp_path, kind, kept):
    data = b"MZ" + kind.encode()
    asset = main.FfmpegAsset("u", 1, "0" * 64, len(data), main.hashlib.sha256(
        data if kind == "pinned" else b"x").hexdigest())
    monkeypatch.setattr(FfmpegInstaller, "MIN_EXE_BYTES", 0)
    monkeypatch.setattr(main, "FFMPEG_LEGACY_EXECUTABLES", (
        (len(data), main.hashlib.sha256(data if kind == "legacy" else b"x").hexdigest()),))
    target = tmp_path / "ffmpeg.exe"
    FfmpegInstaller._set_aside_unknown(target, asset)             # 없으면 아무 일도 없다
    target.write_bytes(data)
    FfmpegInstaller._set_aside_unknown(target, asset)
    others = [p for p in tmp_path.iterdir() if p != target]
    assert target.exists() is not kept
    assert [p.read_bytes() for p in others] == ([data] if kept else [])
    assert not any(p.suffix == ".exe" for p in others)


def test_leftover_install_files_are_removed_once_they_are_old(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    root, new = main.legacy_ffmpeg_path().parent.parent, main.ffmpeg_cache_dir()
    new.mkdir(parents=True)
    (root / "bin").mkdir()
    old = [root / "ffmpeg-a.zip.part", new.parent / "ffmpeg-d.zip.part",      # 뒤의 것이 지금 쓰는 위치
           root / "bin" / "ffmpeg-b.part.exe", new / "ffmpeg-c.part.exe"]
    keep = [new.parent / "ffmpeg-fresh.zip.part", new / "ffmpeg.exe", new / "my.part.exe",
            new.parent / "my.zip.part"]
    for path in old + keep:
        path.write_bytes(b"x")
        if path != keep[0]:
            main.os.utime(path, (1, 1))
    main.remove_stale_ffmpeg_parts()
    assert not any(p.exists() for p in old) and all(p.exists() for p in keep)


def test_legacy_ffmpeg_stays_while_another_app_window_is_open(monkeypatch, tmp_path, api):
    legacy = main.legacy_ffmpeg_path()
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"MZ")
    monkeypatch.setattr(main, "is_legacy_ffmpeg", lambda p: True)
    api._ffmpeg_dir = str(main.ffmpeg_cache_dir())
    monkeypatch.setattr(main, "other_app_running", lambda: True)
    api._remove_legacy_ffmpeg()
    assert legacy.exists()
    monkeypatch.setattr(main, "other_app_running", lambda: False)
    api._remove_legacy_ffmpeg()
    assert not legacy.exists()


@pytest.mark.skipif(main.os.name != "nt", reason="윈도우 프로세스 목록")
def test_other_app_windows_are_found_by_process_name(monkeypatch, tmp_path):
    name = f"SsakTest{main.os.getpid()}"
    monkeypatch.setattr(main, "APP_ID", name)
    assert main.other_app_running() is False
    exe = tmp_path / f"{name}-old.exe"
    main.shutil.copyfile(main.Path(main.os.environ["SystemRoot"]) / "System32" / "PING.EXE", exe)
    proc = main.subprocess.Popen([str(exe), "-n", "30", "127.0.0.1"], stdout=main.subprocess.DEVNULL)
    try:
        assert main.other_app_running() is True
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.parametrize("working, tried, failed", [
    ("libopenh264", ["h264_mf", "libopenh264"], False),
    (None, ["h264_mf", "libopenh264"], True),
    ("spawn-error", ["h264_mf"], True),
])
def test_mp4_conversion_falls_back_then_keeps_the_original(monkeypatch, tmp_path, working, tried, failed):
    """첫 인코더가 실패하면 다음 것을 쓰고, 모두 실패하면 원본을 남긴 채 실패를 표시한다."""
    (tmp_path / "ffmpeg.exe").write_bytes(b"MZ")
    work = tmp_path / "work"
    work.mkdir()
    clips = [work / "a.mp4", work / "b.mp4"]
    for clip in clips:
        clip.write_bytes(b"vp9-raw")
    used = []

    class Proc:
        def __init__(self, cmd, **kw):
            used.append((main.Path(cmd[cmd.index("-i") + 1]).name, cmd[cmd.index("-c:v:0") + 1]))
            if working == "spawn-error":
                raise OSError("blocked")
            main.Path(cmd[-1]).write_bytes(b"partial")
            self.returncode = 0 if used[-1][1] == working else 1
            self.stderr = main.io.BytesIO(b"encoder failed")

        def poll(self): return self.returncode

    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.setattr(Downloader, "_inspect_mp4_streams",
                        staticmethod(lambda exe, m: ("vp9", "opus", "", False)))
    monkeypatch.setattr(main.subprocess, "Popen", Proc)
    dl = _dl()
    dl._tmpdir = str(work)
    dl._ensure_mp4_compatible(DownloadConfig(
        url="https://s.com/v", out_dir=str(tmp_path / "out"), format_str="FMT",
        is_audio_only=False, container="mp4", ffmpeg_dir=str(tmp_path)))
    for clip in clips:
        assert [encoder for name, encoder in used if name == clip.name] == tried
        assert clip.read_bytes() == (b"vp9-raw" if failed else b"partial")
    assert dl.compat_failed is failed
    assert sorted(p.name for p in work.iterdir()) == ["a.mp4", "b.mp4"]


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("online", [True, False])
def test_an_installed_older_ffmpeg_is_used_only_until_the_new_one_arrives(
        monkeypatch, tmp_path, online, known):
    """앱이 설치한 예전 파일만 임시로 쓰고, 새 파일이 확인되면 지운다. 모르는 파일은 실행도 삭제도 안 한다."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    old, new = b"MZ" + b"o" * 100, b"MZ" + b"n" * 120
    archive = tmp_path / "new.zip"
    _make_zip(archive, "ffmpeg-n/bin/ffmpeg.exe", new)
    for name, value in {"MIN_ZIP_BYTES": 0, "MIN_EXE_BYTES": 0,
                        "EXPECTED_SIZE": archive.stat().st_size,
                        "EXPECTED_SHA256": FfmpegInstaller._sha256(archive),
                        "EXPECTED_EXE_SIZE": len(new),
                        "EXPECTED_EXE_SHA256": main.hashlib.sha256(new).hexdigest()}.items():
        monkeypatch.setattr(FfmpegInstaller, name, value)
    monkeypatch.setattr(main, "FFMPEG_LEGACY_EXECUTABLES",
                        ((len(old), main.hashlib.sha256(old if known else new).hexdigest()),))
    legacy = main.legacy_ffmpeg_path()
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(old)
    ran = []
    monkeypatch.setattr(FfmpegInstaller, "_smoke_test",
                        staticmethod(lambda path: ran.append(path.read_bytes()) or True))

    def download(self, asset, dest, on_progress):
        if not online:
            raise OSError("offline")
        dest.write_bytes(archive.read_bytes())

    monkeypatch.setattr(FfmpegInstaller, "_download", download)
    monkeypatch.setattr(main.shutil, "disk_usage", lambda p: type("Usage", (), {"free": 10**12}))
    monkeypatch.setattr(main, "other_app_running", lambda: False)
    monkeypatch.setattr(main, "Settings", lambda: Settings(tmp_path / "cfg.json"))
    instance = main.Api()
    instance._window = _Window()
    before = str(legacy.parent) if known else None
    assert instance._ffmpeg_dir == before
    instance._active["busy"] = object()              # 예전 파일로 합치는 중
    instance._install_ffmpeg()
    assert instance._ffmpeg_dir == (str(main.ffmpeg_cache_dir()) if online else before)
    assert legacy.read_bytes() == old                # 쓰는 중에는 건드리지 않는다
    instance._active.clear()
    instance._remove_legacy_ffmpeg()
    assert legacy.exists() is not (online and known)
    assert (old in ran) is known
    text, ok, retry, pct = instance.get_init()["ffmpeg_status"]
    assert (ok, retry, pct) == (online, not online, 100 if online else None)
    assert ("예전 FFmpeg로 계속" in text) is (known and not online)
    assert instance._window.calls[-1] == ("ffmpegStatus", [text, ok, retry, pct])
    assert instance.retry_ffmpeg() == {"ok": not online}      # 앱을 다시 켜지 않고 다시 받는다
    for thread in list(instance._background_threads):
        thread.join(5)
    assert not [p for p in tmp_path.rglob("ffmpeg-*part*")]


def _oserror(winerror):
    error = OSError("x")
    error.winerror = winerror
    return error


@pytest.mark.parametrize("exc, kind", [
    (main.urllib.error.URLError(main.socket.gaierror(11001, "getaddrinfo failed")), "offline"),
    (main.urllib.error.URLError(TimeoutError("timed out")), "offline"),
    (ConnectionResetError(10054, "reset"), "offline"),             # 받는 도중 끊김
    (main.http.client.IncompleteRead(b"x"), "offline"),
    (main.urllib.error.URLError(ConnectionRefusedError()), "blocked"),
    (main.urllib.error.URLError(main.ssl.SSLCertVerificationError()), "blocked"),
    (main.urllib.error.HTTPError("u", 403, "Forbidden", None, None), "blocked"),
    (PermissionError("smoke"), "blocked"), (_oserror(225), "blocked"),
    (main.urllib.error.HTTPError("u", 404, "Not Found", None, None), "server"),
    (RuntimeError("SHA256"), "hash"), (main.zipfile.BadZipFile(), "hash"),
    (OSError(main.errno.ENOSPC, "full"), "disk"), (_oserror(112), "disk"),
])
def test_ffmpeg_install_failures_are_told_apart(monkeypatch, tmp_path, exc, kind):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    def fail(self, *a):
        raise exc
    monkeypatch.setattr(FfmpegInstaller, "_download", fail)
    monkeypatch.setattr(main.shutil, "disk_usage", lambda p: type("Usage", (), {"free": 10**12}))
    seen = []
    assert FfmpegInstaller().install(seen.append) is False
    assert (seen[-1].stage, seen[-1].message) == ("error", main.FFMPEG_FAILURES[kind])


def test_ffmpeg_install_checks_the_free_space_first(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(main.shutil, "disk_usage", lambda p: type("Usage", (), {"free": 10**8}))
    monkeypatch.setattr(FfmpegInstaller, "_download", lambda *a: pytest.fail("받으면 안 된다"))
    seen = []
    assert FfmpegInstaller().install(seen.append) is False
    assert seen[-1].message == main.FFMPEG_FAILURES["disk"]


def test_audio_download_waits_when_ffmpeg_install_restarts(monkeypatch, api):
    release, runs = main.threading.Event(), []

    def install(cb):
        runs.append(1)
        release.wait(5)
        cb(main.FfmpegProgress("error", message="이유"))
    monkeypatch.setattr(api._installer, "install", install)
    monkeypatch.setattr(Downloader, "run", lambda self, cfg: None)
    api._ffmpeg_dir = None
    assert api.retry_ffmpeg()["ok"] is True and api.retry_ffmpeg()["ok"] is False
    release.set()
    for thread in list(api._background_threads):
        thread.join(5)
    # 자동으로 다시 받기는 간격을 둔다. 다시 시작된 설치가 진행 중이면 MP3 받기도
    # 즉시 거절하지 않고 접수한 뒤 준비가 끝나기를 기다린다.
    assert api._start_ffmpeg_install(api._FFMPEG_RETRY_SECONDS) is False
    api._ffmpeg_tried_at = float("-inf")
    url = "https://example.com/v"
    result = api.start_download(_job(1), url,
                                next(q for q, _ in main.QUALITY_TABLE if "음성만" in q),
                                FORMAT_TABLE[0][0], api._remember_analysis(url, None, None))
    for thread in list(api._background_threads):
        thread.join(5)
    assert len(runs) == 2
    assert result["ok"] is True


def test_ffmpeg_install_exception_releases_waiters_and_allows_retry(monkeypatch, api):
    """설치 완료 콜백에서 예외가 나도 준비 플래그를 풀고 실패·재시도로 이어지게 한다."""
    entered, release = main.threading.Event(), main.threading.Event()
    runs = []

    def install(cb):
        runs.append(1)
        entered.set()
        release.wait(5)
        cb(main.FfmpegProgress(stage="done", pct=100.0, message="설치 완료"))

    def denied():
        raise PermissionError("cache access denied")

    monkeypatch.setattr(api._installer, "install", install)
    monkeypatch.setattr(main, "find_ffmpeg", denied)
    api._ffmpeg_dir = None
    api._ffmpeg_installing = False
    assert api.retry_ffmpeg()["ok"] is True
    assert entered.wait(2) is True

    cancel = main.threading.Event()
    outcomes = []
    waiter = main.threading.Thread(
        target=lambda: outcomes.append(api._wait_for_ffmpeg_setup(cancel)), daemon=True)
    waiter.start()
    main.time.sleep(0.1)
    release.set()
    try:
        for thread in list(api._background_threads):
            thread.join(5)
        waiter.join(2)
        assert outcomes == [None]
    finally:
        cancel.set()
        waiter.join(1)

    assert api._ffmpeg_installing is False
    text, ok, retry, pct = api.get_init()["ffmpeg_status"]
    assert (text, ok, retry, pct) == (main.FFMPEG_FAILURES["blocked"], False, True, None)
    assert api.retry_ffmpeg()["ok"] is True
    for thread in list(api._background_threads):
        thread.join(5)
    assert len(runs) == 2


def test_a_queued_download_uses_the_ffmpeg_that_arrived_meanwhile(monkeypatch, api):
    used = []
    monkeypatch.setattr(Downloader, "run", lambda self, cfg: used.append(cfg.ffmpeg_dir))
    api._ffmpeg_dir = "new"
    api._queued.append((_job(1), _dl(), _cfg(), "."))
    with api._state_lock:
        api._drain_queue_locked()
        worker = api._workers[_job(1)]
    worker.join(5)
    assert used == ["new"]


_MUXED = {"format_id": "m", "url": "https://cdn.example/m", "ext": "mp4", "protocol": "https",
          "vcodec": "avc1.64", "acodec": "mp4a.40.2", "width": 1280, "height": 720}
_VIDEO = {**_MUXED, "format_id": "v", "acodec": "none", "width": 1920, "height": 1080}


@pytest.mark.parametrize("formats, height, picked", [
    ([_MUXED], 1080, "m"),                                  # 이게 가장 좋은 화질이다
    ([_MUXED, _VIDEO], 720, "m"),
    ([_MUXED, _VIDEO], 1080, None),                         # 조용히 720p 로 낮추지 않는다
    ([_VIDEO], 1080, None),
    ([{**_MUXED, "protocol": "m3u8_native"}], 720, None),
    ([{**_MUXED, "vcodec": "vp9"}], 720, None),             # MP4 는 변환이 필요하다
    ([{"format_id": "d", "url": "https://cdn.example/d", "ext": "mp4", "protocol": "https"}], None, "d"),
])
def test_without_ffmpeg_only_files_that_need_no_merge_are_saved(
        monkeypatch, tmp_path, formats, height, picked):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    attempts, params = [], []

    def download(self, urls):
        attempts.append(urls)
        params.append(self.params)
        self.process_ie_result({
            "id": "x", "title": "clip", "extractor": "t", "extractor_key": "T",
            "webpage_url": urls[0], "formats": [dict(f) for f in formats]}, download=True)

    def process_info(self, info):
        saved.append(info["format_id"])
        (main.Path(self.params["paths"]["home"]) / "clip.mp4").write_bytes(b"video")

    saved, done = [], []
    secure = main._secure_ytdl_class()
    monkeypatch.setattr(main.yt_dlp.YoutubeDL, "download", download)
    monkeypatch.setattr(secure, "process_info", process_info)
    dl = Downloader(on_progress=lambda d: None, on_done=lambda ok, e: done.append((ok, e)))
    dl.run(_cfg(url="https://example.com/v", out_dir=str(tmp_path / "out"), expected_height=height))
    assert len(attempts) == 1 and dl.without_ffmpeg           # 방식을 바꿔 되풀이하지 않는다
    assert params[0]["ffmpeg_location"] == main.NO_FFMPEG
    assert params[0]["postprocessors"] == []
    assert saved == ([picked] if picked else [])
    assert done[0][0] is bool(picked)
    assert dl.error_kind == (None if picked else "ffmpeg")


def test_an_unreadable_cover_does_not_lose_the_video(monkeypatch, tmp_path):
    from yt_dlp.postprocessor import EmbedThumbnailPP
    embedded = []
    monkeypatch.setattr(EmbedThumbnailPP, "run", lambda self, info: (
        embedded.append(info["thumbnails"][0]["filepath"]), ([], info))[1])

    def convert(self, inputs, outputs, **kw):
        if b"avif" not in main.Path(inputs[0][0]).read_bytes():
            raise main.yt_dlp.utils.PostProcessingError("Conversion failed!")
        main.Path(outputs[0][0]).write_bytes(b"\x89PNG")
    monkeypatch.setattr(EmbedThumbnailPP, "real_run_ffmpeg", convert)
    with main._guarded_youtube_dl({"quiet": True}) as ydl:
        for name, data in (("a.avif", b"\0\0\0\x1cftypavif"), ("b.jpg", b"<html>"),
                           ("c.jpg", b"\xff\xd8\xff")):
            path = tmp_path / name
            path.write_bytes(data)
            info = {"ext": "mp4", "thumbnails": [{"filepath": str(path)}],
                    "__files_to_move": {str(path): str(path)}}
            assert ydl.run_pp(EmbedThumbnailPP(ydl), info) is info
    assert [main.Path(p).name for p in embedded] == ["a.cover.png", "c.jpg"]


def test_open_item_falls_back_to_parent_folder_when_reveal_fails(monkeypatch, tmp_path):
    media = tmp_path / "싹싹김치 다운로드" / "Video by orion_world.mp4"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"mp4")

    api = main.Api.__new__(main.Api)
    api._state_lock = main.threading.RLock()
    job_id = "d" + "a" * 32
    api._files = {job_id: str(media)}
    api._job_roots = {job_id: str(media.parent)}

    opened: list[str] = []
    monkeypatch.setattr(main, "_reveal_in_explorer", lambda p: False)
    monkeypatch.setattr(main.os, "startfile", lambda p: opened.append(p), raising=False)
    api.open_item(job_id)
    assert opened == [str(media.parent.resolve())]


def test_start_download_queues_beyond_max_active_and_drains(monkeypatch, tmp_path):
    import threading as _th

    monkeypatch.setattr(main, "validate_public_http_url", lambda url, **kw: url)
    gate = _th.Event()
    ran: list[str] = []

    def fake_run(self, cfg):
        gate.wait(timeout=3.0)
        ran.append(cfg.url)

    monkeypatch.setattr(Downloader, "run", fake_run)

    api = main.Api.__new__(main.Api)
    api._window = None
    api._closing = False
    api._updating = False
    api._state_lock = _th.RLock()
    api._settings = Settings(tmp_path / "cfg.json")
    api._cfg = {"save_dir": str(tmp_path / "out"), "cookie_opt_in": False}
    api._ffmpeg_dir = str(tmp_path)
    api._analysis_contexts = {}
    api._history_store = main.DownloadHistory(tmp_path / "history.json", tmp_path / "thumbs")
    api._history_items = {}
    api._history_order = []
    api._files = {}
    api._job_files = {}
    api._job_dims = {}
    api._job_roots = {}
    api._active = {}
    api._queued = main.deque()
    api._workers = {}

    responses = []
    for idx in range(5):
        url = f"https://example.com/v{idx}"
        tok = api._remember_analysis(url, None, 1080)
        jid = f"d{idx:032x}"
        res = api.start_download(jid, url, "1080p (FHD)", "MP4 (호환성 우선)", tok)
        assert res["ok"] is True
        responses.append(res)

    assert sum(1 for r in responses if r.get("queued")) == 2
    gate.set()
    deadline = main.time.monotonic() + 3.0
    while main.time.monotonic() < deadline:
        with api._state_lock:
            if not api._active and not api._queued:
                break
        main.time.sleep(0.02)
    assert len(ran) == 5


# -------- v1.11.5: ?? WAF ?? ?? / ?? ?? ??? ?? --------

@pytest.mark.parametrize("url,expected", [
    ("https://www.tiktok.com/@scout2015/video/6718335390845095173", True),
    ("https://vt.tiktok.com/ZSNabc123/", True),
    ("https://vm.tiktok.com/ZSNabc123/", True),
    ("https://v.douyin.com/iYabc/", True),
    ("https://www.youtube.com/watch?v=jNQXAC9IVRw", False),
    ("https://not-tiktok.com/@u/video/1", False),
    ("https://tiktok.com.evil.example/v", False),
])
def test_is_tiktok_recognizes_web_and_short_domains(url, expected):
    assert main.is_tiktok(url) is expected


def test_build_format_selector_tiktok_avoids_bgm_only_mux():
    tt_url = "https://www.tiktok.com/@u/video/123"
    assert build_format_selector("mp4", tt_url) == "best[ext=mp4]/best"
    assert build_format_selector("mkv", "https://vt.tiktok.com/abc/") == "best"
    assert "[format_id!=audio]" in build_format_selector("mp4")

    tiktok_formats = [
        {"format_id": "audio", "url": "https://cdn.example/bgm.mp3", "ext": "mp3",
         "vcodec": "none", "acodec": "mp3", "abr": 128},
        {"format_id": "video_only_broken", "url": "https://cdn.example/v_only.mp4", "ext": "mp4",
         "width": 1080, "height": 1920, "vcodec": "hvc1", "acodec": "none", "tbr": 2600},
        {"format_id": "h264_540p", "url": "https://cdn.example/540.mp4", "ext": "mp4",
         "width": 576, "height": 1024, "vcodec": "h264", "acodec": "aac", "tbr": 900},
        {"format_id": "bytevc1_1080p", "url": "https://cdn.example/1080.mp4", "ext": "mp4",
         "width": 1080, "height": 1920, "vcodec": "hvc1", "acodec": "aac", "tbr": 2200},
    ]
    with main.yt_dlp.YoutubeDL({
        "format": build_format_selector("mp4", tt_url),
        "format_sort": build_format_sort(None, "mp4"),
        "quiet": True,
    }) as ydl:
        res = ydl.process_ie_result({
            "id": "tt1", "title": "tt1", "extractor": "TikTok", "extractor_key": "TikTok",
            "formats": tiktok_formats,
        }, download=False)
    assert "requested_formats" not in res
    assert res["format_id"] == "bytevc1_1080p"


def test_video_analyzer_probe_tiktok_headers_and_browser_fallback(monkeypatch):
    import contextlib as _cl

    monkeypatch.setattr(main, "validate_public_http_url", lambda url, **kw: url)
    monkeypatch.setattr(main.VideoAnalyzer, "_thumb", classmethod(lambda cls, info, cancel=None: ""))

    seen_opts: list[dict] = []
    mode = {"fail_first": False, "error_msg": "Unexpected response from webpage request"}

    class _StubYDL:
        def __init__(self, opts):
            seen_opts.append(dict(opts))
        def extract_info(self, url, download=False):
            if mode["fail_first"] and len(seen_opts) == 1:
                raise RuntimeError(mode["error_msg"])
            return {
                "title": "clip",
                "uploader": "creator",
                "duration": 15,
                "formats": [{"height": 1280, "width": 720, "vcodec": "h264", "ext": "mp4"}],
            }

    @_cl.contextmanager
    def fake_guarded(opts, cancel=None):
        yield _StubYDL(opts)

    monkeypatch.setattr(main, "_guarded_youtube_dl", fake_guarded)

    # 1) ?? URL? ? ???? ???? ???? ??? ?? ???.
    r1 = main.VideoAnalyzer().probe("https://www.tiktok.com/@u/video/1")
    assert r1.heights == [720]
    assert len(seen_opts) == 1
    assert seen_opts[0]["http_headers"]["User-Agent"] == main.BROWSER_UA

    # 2) ?? ?-??? ???? ?? UA?? ??? ???? ??? 1? ?????.
    seen_opts.clear()
    mode["fail_first"] = True
    r2 = main.VideoAnalyzer().probe("https://www.instagram.com/reel/abc/")
    assert r2.heights == [720]
    assert len(seen_opts) == 2
    assert "http_headers" not in seen_opts[0]
    assert seen_opts[1]["http_headers"]["User-Agent"] == main.BROWSER_UA

    # 3) ??? ?? ??? ????? ?? ??? ?? ?? ??? ???? ??.
    seen_opts.clear()
    mode["error_msg"] = "Sign in to confirm your age"
    with pytest.raises(RuntimeError, match="Sign in"):
        main.VideoAnalyzer().probe("https://www.instagram.com/reel/private/")
    assert len(seen_opts) == 1


# -------- 오류 종류 · 분석 취소 · 목록 정리 · 창 닫기 --------

BOT_ERROR = "ERROR: [youtube] x: Sign in to confirm you’re not a bot. Use --cookies-from-browser"


@pytest.mark.parametrize("raw,kind", [
    (BOT_ERROR, "bot_check"),
    ("Sign in to confirm you're not a bot", "bot_check"),
    ("ERROR: Sign in to confirm your age", "login"),
    ("This video is private", "login"),
    ("HTTP Error 429: Too Many Requests", "rate_limit"),
    ("ERROR: unable to download video data: HTTP Error 403: Forbidden", "forbidden"),
    ("Requested format is not available", "quality"),
    ("Could not copy Chrome cookie database", "cookie_locked"),
    ("Unsupported URL: https://example.com", "url"),
    ("[WinError 5] 액세스가 거부되었습니다: 'a.temp.mp4' -> 'a.mp4'", "output"),
    ("The read operation timed out", "network"),
    ("Video unavailable", "unavailable"),
    ("분석 정보가 만료되었습니다. 링크를 다시 분석해 주세요", "expired"),
    ("뜻을 알 수 없는 오류", "unknown"),
    (None, "unknown"),
])
def test_classify_error_uses_the_original_message(raw, kind):
    assert main.classify_error(raw) == kind


def test_bot_check_never_asks_for_cookies():
    assert looks_like_login_error(BOT_ERROR) is False
    assert "로그인" not in main.friendly_error(BOT_ERROR)


class _Window:
    """evaluate_js 로 나간 호출을 (함수, 인자) 로 모은다."""

    def __init__(self):
        self.calls = []

    def evaluate_js(self, code):
        name, _, rest = code.partition("(")
        self.calls.append((name, json.loads(f"[{rest[:-1]}]")))


@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(main, "Settings", lambda: Settings(tmp_path / "cfg.json"))
    monkeypatch.setattr(main, "find_ffmpeg", lambda: str(tmp_path))
    monkeypatch.setattr(main, "validate_public_http_url", lambda url, **kw: url)
    instance = main.Api()
    instance._cfg["save_dir"] = str(tmp_path / "out")
    instance._window = _Window()
    return instance


def _job(number: int) -> str:
    return f"d{number:032x}"


def _start(api, number: int) -> str:
    url = f"https://example.com/v{number}"
    job = _job(number)
    result = api.start_download(job, url, "1080p (FHD)", FORMAT_TABLE[0][0],
                                api._remember_analysis(url, None, 1080))
    assert result["ok"] is True
    return job


def _wait(check, seconds=5.0):
    deadline = main.time.monotonic() + seconds
    while not check():
        assert main.time.monotonic() < deadline, "시간 안에 끝나지 않았습니다"
        main.time.sleep(0.02)


def test_mixed_results_reach_the_ui_with_their_kind(api, monkeypatch, tmp_path):
    """성공 1 · 실패 1 · 취소 1 이 섞여도 각각 맞는 화면 콜백과 오류 종류로 간다."""
    class FakeYDL:
        def __init__(self, opts): self.opts = opts
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def download(self, urls):
            raise RuntimeError("ERROR: HTTP Error 429: Too Many Requests")

    def run(self, cfg):
        if cfg.url.endswith("v1"):
            media = main.Path(cfg.out_dir) / "v1.mp4"
            media.write_bytes(b"mp4")
            self.compat_failed = True
            self._on_item_done("", str(media), (1920, 1080))
            self._on_done(True, None)
        elif cfg.url.endswith("v3"):
            self._cancel_event.wait(5)
            self._on_done(False, main.DOWNLOAD_CANCELLED)
        else:
            original(self, cfg)

    original = Downloader.run
    monkeypatch.setattr(main.yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(Downloader, "_try_stage2", lambda self, c, b: False)
    monkeypatch.setattr(Downloader, "run", run)

    ok, failed, cancelled = _start(api, 1), _start(api, 2), _start(api, 3)
    api._active[cancelled].cancel()
    _wait(lambda: not api._active)
    ended = {args[0]: (name, args[1:]) for name, args in api._window.calls
             if name in ("dlDone", "dlError", "dlCancelled")}
    assert ended[ok][0] == "dlDone" and ended[ok][1][0]["file"] == "v1.mp4"
    assert ended[ok][1][0]["compat_failed"] is True
    assert ended[failed][0] == "dlError" and ended[failed][1][1] == "rate_limit"
    assert ended[cancelled] == ("dlCancelled", [])


def test_start_failure_reports_a_kind(api):
    result = api.start_download(_job(1), "https://example.com/v", "1080p (FHD)", FORMAT_TABLE[0][0], "gone")
    assert (result["ok"], result["error_kind"]) == (False, "expired")


def test_analyze_reports_the_kind_of_the_original_error(api, monkeypatch):
    def probe(self, url, browser=None, cancel=None):
        raise RuntimeError(BOT_ERROR)
    monkeypatch.setattr(main.VideoAnalyzer, "probe", probe)
    result = api.analyze("https://example.com/v")
    assert (result["ok"], result["error_kind"]) == (False, "bot_check")


def test_cancelled_analysis_stops_without_a_cookie_retry(api, monkeypatch):
    started, tried = main.threading.Event(), []

    def probe(self, url, browser=None, cancel=None):
        tried.append(browser)
        started.set()
        assert cancel.wait(5)
        raise RuntimeError("Sign in to confirm your age")
    monkeypatch.setattr(main.VideoAnalyzer, "probe", probe)
    monkeypatch.setattr(main, "detect_cookie_browser", lambda: "chrome")
    api._cfg["cookie_opt_in"] = True
    results = []
    thread = main.threading.Thread(
        target=lambda: results.append(api.analyze("https://example.com/v", _job(7))))
    thread.start()
    assert started.wait(5)
    api.cancel_analysis(_job(7))
    thread.join(5)
    assert results[0]["error_kind"] == "cancelled" and tried == [None]
    assert api._analysis_cancels == {} and api._analysis_contexts == {}


def test_cancel_that_arrives_before_the_analysis_still_counts(api, monkeypatch):
    monkeypatch.setattr(main.VideoAnalyzer, "probe", lambda *a, **k: pytest.fail("분석을 시작했습니다"))
    api.cancel_analysis(_job(8))
    assert api.analyze("https://example.com/v", _job(8))["error_kind"] == "cancelled"


def test_cancelled_analysis_stops_at_the_next_network_request():
    cancel = main.threading.Event()
    with main._guarded_youtube_dl({"quiet": True}, cancel) as ydl:
        cancel.set()
        with pytest.raises(main.yt_dlp.utils.DownloadCancelled):
            ydl.urlopen("https://www.youtube.com/")


def test_forget_item_confirms_what_really_happened(api, monkeypatch):
    gate = main.threading.Event()
    monkeypatch.setattr(Downloader, "run", lambda self, cfg: gate.wait(5))
    jobs = [_start(api, number) for number in range(1, 5)]
    assert len(api._active) == 3 and len(api._queued) == 1
    running, saved, queued = jobs[0], jobs[1], jobs[3]
    cancelled = api._active[running]
    assert api.forget_item(running) == {"ok": True, "finished": False}
    assert cancelled._cancel_event.is_set()
    api._active[saved]._terminal_state = "succeeded"
    assert api.forget_item(saved) == {"ok": True, "finished": True}
    assert api.forget_item(queued) == {"ok": True, "finished": False} and not api._queued
    assert api.forget_item("../x")["ok"] is False
    gate.set()
    _wait(lambda: not api._active)


def test_native_close_asks_only_while_something_is_running(api):
    assert api._on_window_closing() is None             # 화면이 뜨기 전
    api._ui_ready.set()
    assert api._on_window_closing() is False            # 유휴도 저장 확인을 거쳐 닫는다
    _wait(lambda: ("showExit", []) in api._window.calls)
    calls_before = len(api._window.calls)
    api._active[_job(1)] = object()
    # 다른 스레드가 잠금을 쥐고 있어도 창 스레드는 기다리지 않는다.
    held, release = main.threading.Event(), main.threading.Event()

    def hold():
        with api._state_lock:
            held.set()
            release.wait(5)
    holder = main.threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    began = main.time.monotonic()
    assert api._on_window_closing() is False
    assert main.time.monotonic() - began < 1
    release.set()
    holder.join()
    _wait(lambda: len(api._window.calls) > calls_before
          and api._window.calls[-1] == ("showExit", []))
    api._closing = True
    assert api._on_window_closing() is None             # '그래도 종료' 뒤에는 막지 않는다


def test_native_close_event_is_connected():
    source = main.Path(main.__file__).read_text(encoding="utf-8")
    assert "window.events.closing += api._on_window_closing" in source


@pytest.mark.parametrize("url,opened", [
    (main.PROMO_URL, True),
    ("https://offcut.dev/x", True),
    ("https://www.offcut.dev/x", True),
    ("http://offcut.dev/", False),
    ("https://offcut.dev.evil.example/", False),
    ("https://evil.example/offcut.dev", False),
    ("https://user@offcut.dev/", False),
    ("https://offcut.dev:8443/", False),
    ("javascript:alert(1)", False),
    ("file:///C:/Windows", False),
])
def test_promo_opens_only_its_own_https_hosts(monkeypatch, url, opened):
    seen = []
    monkeypatch.setattr(main.webbrowser, "open", seen.append)
    assert main.open_promo_url(url) is opened
    assert seen == ([url] if opened else [])


def test_ui_cannot_choose_the_promo_address(api):
    assert "promo_url" not in api.get_init()


@pytest.mark.parametrize("playlist", [False, True])
def test_cancelled_analysis_starts_no_thumbnail_request(monkeypatch, playlist):
    """추출 도중 취소되면 표지를 하나도 요청하지 않고, 표지를 받는 중이면 다음 것부터 멈춘다."""
    cancel, requested = main.threading.Event(), []
    covers = {"thumbnails": [{"url": f"https://cdn.example/{n}.jpg", "width": 480} for n in range(3)]}
    info = {"_type": "playlist", "entries": [covers], **covers} if playlist else covers
    stop_during = ["extract"]

    class FakeYDL:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download=False):
            if stop_during[0] == "extract":
                cancel.set()
            return info

    def open_url(req, timeout=0):
        requested.append(req.full_url)
        cancel.set()
        raise OSError("연결 실패")

    monkeypatch.setattr(main, "validate_public_http_url", lambda url, **kw: url)
    monkeypatch.setattr(main, "_guarded_youtube_dl", lambda opts, cancel=None: FakeYDL())
    monkeypatch.setattr(main, "_open_public_url", open_url)
    with pytest.raises(main.yt_dlp.utils.DownloadCancelled):
        main.VideoAnalyzer().probe("https://example.com/v", None, cancel)
    assert requested == []

    cancel.clear()
    stop_during[0] = "thumbnail"
    main.VideoAnalyzer().probe("https://example.com/v", None, cancel)
    assert len(requested) == 1


def test_mkv_with_a_cover_is_saved_without_ffprobe(monkeypatch, tmp_path):
    """앱에는 ffmpeg.exe 만 있다. ffprobe 없이도 첫 시도에 메타데이터와 표지를 넣어 저장한다."""
    from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
    tools, out = tmp_path / "bin", tmp_path / "out"
    tools.mkdir()
    (tools / "ffmpeg.exe").write_bytes(b"MZ")
    ffmpeg_runs, attempts = [], []

    def fake_ffmpeg(self, inputs, outputs, **kw):
        ffmpeg_runs.append(outputs)
        main.Path(outputs[0][0]).write_bytes(b"tagged video")

    def download(self, urls):
        attempts.append(urls)
        home = main.Path(self.params["paths"]["home"])
        (home / "clip.mkv").write_bytes(b"video")
        (home / "clip.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        self.post_process(str(home / "clip.mkv"), {
            "id": "v", "title": "clip", "ext": "mkv", "url": urls[0], "width": 1920, "height": 1080,
            "thumbnails": [{"id": "0", "url": "https://cdn.example/c.png", "filepath": str(home / "clip.png")}]})

    monkeypatch.setattr(FFmpegPostProcessor, "real_run_ffmpeg", fake_ffmpeg)
    monkeypatch.setattr(main, "_mkv_stream_number", lambda pp, path, keys, mimetype: (None, 2))
    monkeypatch.setattr(main.yt_dlp.YoutubeDL, "download", download)
    monkeypatch.setattr(Downloader, "_try_stage2", lambda self, c, b: False)
    done = []
    Downloader(on_progress=lambda d: None, on_done=lambda ok, e: done.append((ok, e))).run(
        DownloadConfig(url="https://example.com/v", out_dir=str(out), format_str="best",
                       is_audio_only=False, container="mkv", ffmpeg_dir=str(tools)))
    assert done == [(True, None)] and len(attempts) == 1
    assert [p.name for p in out.iterdir()] == ["clip.mkv"]
    assert (out / "clip.mkv").read_bytes() == b"tagged video" and len(ffmpeg_runs) == 2
    assert "-attach" in ffmpeg_runs[1][0][1] and "-metadata:s:2" in ffmpeg_runs[1][0][1]


def test_single_mp4_input_is_saved_as_mkv_when_mkv_selected(monkeypatch, tmp_path):
    """merge_output_format만으로는 바뀌지 않는 단일 mp4 소스도 MKV 선택 시 .mkv가 된다."""
    from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
    tools, out = tmp_path / "bin", tmp_path / "out"
    tools.mkdir()
    (tools / "ffmpeg.exe").write_bytes(b"MZ")

    def fake_ffmpeg(self, inputs, outputs, **kw):
        src = main.Path(inputs[0][0])
        dst = main.Path(outputs[0][0])
        dst.write_bytes(src.read_bytes() if src.exists() else b"media")

    def download(self, urls):
        home = main.Path(self.params["paths"]["home"])
        (home / "clip.mp4").write_bytes(b"mp4 video")
        self.post_process(str(home / "clip.mp4"), {
            "id": "v", "title": "clip", "ext": "mp4", "url": urls[0],
            "width": 640, "height": 360,
        })

    monkeypatch.setattr(FFmpegPostProcessor, "real_run_ffmpeg", fake_ffmpeg)
    monkeypatch.setattr(main.yt_dlp.YoutubeDL, "download", download)
    monkeypatch.setattr(Downloader, "_try_stage2", lambda self, c, b: False)
    done = []
    Downloader(on_progress=lambda d: None, on_done=lambda ok, e: done.append((ok, e))).run(
        DownloadConfig(url="https://example.com/v", out_dir=str(out), format_str="best",
                       is_audio_only=False, container="mkv", ffmpeg_dir=str(tools)))
    assert done == [(True, None)]
    assert [p.name for p in out.iterdir()] == ["clip.mkv"]
    assert (out / "clip.mkv").read_bytes() == b"mp4 video"


def test_a_stuck_stream_count_only_skips_the_mkv_cover(monkeypatch):
    from yt_dlp.postprocessor import EmbedThumbnailPP

    def stuck(*a, **kw):
        raise main.subprocess.TimeoutExpired("ffmpeg", 60)

    monkeypatch.setattr(main.subprocess, "run", stuck)
    monkeypatch.setattr(EmbedThumbnailPP, "executable", "ffmpeg")
    monkeypatch.setattr(EmbedThumbnailPP, "run", lambda self, info: self.get_stream_number("a.mkv", (), "image/png"))
    info = {"ext": "mkv"}
    with main._guarded_youtube_dl({"quiet": True}) as ydl:
        assert ydl.run_pp(EmbedThumbnailPP(ydl), info) is info


def test_bundle_search_ignores_a_relative_meipass(monkeypatch, tmp_path):
    """frozen 인데 _MEIPASS 가 없거나 상대 경로여도 작업 폴더의 potprovider 를 쓰지 않는다."""
    def bundle(base):
        entry = (base / "potprovider").joinpath(*main.POT_ENTRYPOINT)
        entry.parent.mkdir(parents=True)
        entry.touch()
        (base / "potprovider/node.exe").touch()
    work, app = tmp_path / "work", tmp_path / "app"
    bundle(work)
    app.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(main.sys, "frozen", True, raising=False)
    monkeypatch.setattr(main.sys, "executable", str(app / "app.exe"))
    for value in ("", "."):
        monkeypatch.setattr(main.sys, "_MEIPASS", value, raising=False)
        assert main.potprovider_dir() is None
    bundle(app / "unpacked")
    monkeypatch.setattr(main.sys, "_MEIPASS", str(app / "unpacked"))
    assert main.potprovider_dir() == app / "unpacked/potprovider"


# ------------------- 다운로드 목록 영속화 -------------------

_TINY_PNG_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def test_history_sanitizes_url_credentials_tokens_and_fragments():
    raw = ("https://user:secret@Example.COM:443/watch?"
           "v=abc&list=PL123&token=tok&utm_source=x&si=track#frag")
    assert main.sanitize_url_for_history(raw) == "https://example.com/watch?v=abc&list=PL123"
    assert main.sanitize_url_for_history("javascript:alert(1)") == ""
    assert main.sanitize_url_for_history("https://example.com/watch?password=x&v=a") \
        == "https://example.com/watch?v=a"


def test_history_restore_rebuilds_runtime_file_mappings(api, tmp_path):
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    media = out / "완료 영상.mp4"
    media.write_bytes(b"complete")
    job = _job(90)
    thumb_file = api._history_store.save_thumbnail(job, _TINY_PNG_DATA_URI)
    assert thumb_file

    with api._state_lock:
        api._files[job] = str(media)
        api._job_files[job] = [str(media)]
        api._job_dims[job] = [(1920, 1080)]
        api._job_roots[job] = str(out)
        api._upsert_history_start_locked(
            job, "https://example.com/watch?v=abc&token=secret", "제목",
            "1080p (FHD)", FORMAT_TABLE[0][0], False, str(out), thumb_file, "downloading")
        api._finish_history_locked(job, "done", "완료", "", False)

    reloaded = main.Api()
    try:
        assert reloaded._files[job] == str(media)
        assert reloaded._job_files[job] == [str(media)]
        assert reloaded._job_roots[job] == str(out)
        assert reloaded._job_dims[job] == [(1920, 1080)]
        init = reloaded.get_init()
        assert len(init["history"]) == 1
        item = init["history"][0]
        assert item["status"] == "done"
        assert item["file"] == media.name
        assert item["files"] == [media.name]
        assert item["fileCount"] == 1
        assert item["fileExists"] is True
        assert item["res"] == "1920×1080"
        assert item["url"] == "https://example.com/watch?v=abc"
        assert "token" not in item["url"]
        assert item["thumb"].startswith("data:image/png;base64,")
        raw_history = (tmp_path / "local" / main.APP_ID / "history.json").read_text(encoding="utf-8")
        assert "secret" not in raw_history and "base64," not in raw_history
    finally:
        reloaded._shutdown(timeout=0.2)


def test_history_restores_active_statuses_as_interrupted(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    job = _job(91)
    store = main.DownloadHistory()
    item = store._clean_item({
        "id": job, "url": "https://example.com/v", "title": "받던 영상",
        "status": "downloading", "path": "", "save_root": str(tmp_path),
    })
    assert item is not None
    assert store.save({job: item}, [job])
    items, order = main.DownloadHistory().load()
    assert order == [job]
    assert items[job]["status"] == "interrupted"


def test_forget_item_persists_removal_and_deletes_thumbnail(api, tmp_path):
    job = _job(92)
    thumb_file = api._history_store.save_thumbnail(job, _TINY_PNG_DATA_URI)
    thumb_path = api._history_store.thumb_dir / thumb_file
    assert thumb_path.is_file()
    with api._state_lock:
        api._upsert_history_start_locked(
            job, "https://example.com/v", "제목", "1080p (FHD)", FORMAT_TABLE[0][0],
            False, str(tmp_path), thumb_file, "error")
    assert api.forget_item(job)["ok"] is True
    items, order = main.DownloadHistory().load()
    assert job not in items and order == []
    assert not thumb_path.exists()


def test_history_save_is_atomic_and_leaves_no_temp_file(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    store = main.DownloadHistory()
    job = _job(93)
    item = store._clean_item({"id": job, "url": "https://example.com/v", "status": "done"})
    assert store.save({job: item}, [job])
    target = store.store.path
    before = target.read_bytes()

    def broken_replace(src, dst):
        raise OSError("replace failed")
    monkeypatch.setattr(main.os, "replace", broken_replace)
    assert store.save({job: {**item, "title": "새 이름"}}, [job]) is False
    assert target.read_bytes() == before
    assert not list(target.parent.glob(target.name + ".*.tmp"))


def test_history_cap_evicts_oldest_item_and_thumbnail(api, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "MAX_HISTORY_ITEMS", 3)
    first = _job(100)
    thumb_file = api._history_store.save_thumbnail(first, _TINY_PNG_DATA_URI)
    thumb_path = api._history_store.thumb_dir / thumb_file
    with api._state_lock:
        for number in range(100, 105):
            job = _job(number)
            api._upsert_history_start_locked(
                job, f"https://example.com/v{number}", f"영상 {number}",
                "1080p (FHD)", FORMAT_TABLE[0][0], False, str(tmp_path),
                thumb_file if number == 100 else "", "error")
    assert len(api._history_order) == 3
    assert first not in api._history_items
    assert not thumb_path.exists()


def test_play_item_reports_missing_file(api, tmp_path):
    job = _job(110)
    root = tmp_path / "out"
    root.mkdir(exist_ok=True)
    missing = root / "deleted.mp4"
    api._files[job] = str(missing)
    api._job_files[job] = [str(missing)]
    api._job_roots[job] = str(root)
    result = api.play_item(job)
    assert result["ok"] is False and result["missing"] is True
    assert "파일을 찾을 수 없습니다" in result["error"]


def test_shutdown_marks_active_download_interrupted_not_cancelled(api, monkeypatch):
    def run(self, cfg):
        self._cancel_event.wait(5)
        self._on_done(False, main.DOWNLOAD_CANCELLED)
    monkeypatch.setattr(Downloader, "run", run)
    job = _start(api, 111)
    _wait(lambda: job in api._active)
    api._shutdown(timeout=3)
    item = api._history_items[job]
    assert item["status"] == "interrupted"
    assert "종료" in item["status_text"]
    reloaded_items, _ = main.DownloadHistory().load()
    assert reloaded_items[job]["status"] == "interrupted"


def test_cleanup_download_workdirs_removes_only_stale_dl_dirs(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    cutoff = main.time.time_ns()
    app_old = main.download_temp_root() / "dl-old"
    app_old.mkdir(parents=True)
    (app_old / "clip.mp4.part").write_bytes(b"x")
    (app_old / "clip.f137.mp4").write_bytes(b"x")           # 합치기 전의 조각
    rescued = main.download_temp_root() / "dl-rescued"      # 옮기지 못해 '복구 폴더'로 안내한 완성본
    rescued.mkdir()
    (rescued / "clip.mp4").write_bytes(b"x")
    save = tmp_path / "save"
    save_old = save / main.WORKDIR_NAME / "dl-save-old"
    save_old.mkdir(parents=True)
    (save_old / "part.mp4.part").write_bytes(b"x")
    keep_name = main.download_temp_root() / "keep-not-a-workdir"
    keep_name.mkdir()
    cutoff_after_setup = main.time.time_ns() + 1_000_000_000

    removed = main.cleanup_download_workdirs([str(save)], cutoff_after_setup)
    assert removed == 2
    assert not app_old.exists() and not save_old.exists()
    assert (rescued / "clip.mp4").exists()
    assert keep_name.exists()
    assert not (save / main.WORKDIR_NAME).exists()

    fresh = main.download_temp_root() / "dl-fresh"
    fresh.mkdir()
    past_cutoff = main.time.time_ns() - 1_000_000_000
    assert main.cleanup_download_workdirs([], past_cutoff) == 0
    assert fresh.exists()


# ------------------- 선택값·스마트 모드 영속화 -------------------

def test_smart_mode_is_persisted_by_backend(api, monkeypatch, tmp_path):
    assert api.set_smart_mode(True) == {"ok": True, "enabled": True}
    saved = Settings(tmp_path / "cfg.json").load()
    assert saved["smart_mode"] is True
    reloaded = main.Api()
    try:
        assert reloaded.get_init()["smart_mode"] is True
    finally:
        reloaded._shutdown(timeout=0.2)


def test_explicit_quality_choice_persists_but_automatic_choice_does_not(api, monkeypatch):
    monkeypatch.setattr(Downloader, "run", lambda self, cfg: self._on_done(False, "stop"))

    def start(number, persist):
        url = f"https://example.com/v{number}"
        return api.start_download(
            _job(number), url, "720p (HD)", FORMAT_TABLE[1][0],
            api._remember_analysis(url, None, 720), False, persist)

    assert start(120, False)["ok"] is True

    _wait(lambda: not api._active)
    assert api._cfg.get("quality") != "720p (HD)"
    assert api._cfg.get("format") != FORMAT_TABLE[1][0]

    assert start(121, True)["ok"] is True
    _wait(lambda: not api._active)
    assert api._cfg["quality"] == "720p (HD)"
    assert api._cfg["format"] == FORMAT_TABLE[1][0]


# ------------------- 업데이트 알림 정책 -------------------

def _new_version(version: str, notes: str = "") -> main.UpdateDecision:
    return main.UpdateDecision(
        kind="new_version", latest_version=version,
        download_url=f"https://github.com/{main.GITHUB_RELEASE_REPO}/releases/tag/v{version}",
        release_notes=notes)


def _ready_update_session(api, tmp_path):
    """precheck(저장) 전까지는 실제 UpdateSession 을 쓰고, 설치 프로그램 실행만 기록한다."""
    launched = []
    updater = types.SimpleNamespace(
        launch_installer=lambda *args, **kwargs: launched.append((args, kwargs)))
    session = main.publisher_update.UpdateSession(
        updater, True, api._on_update_flow_state, run_async=False)
    setup = tmp_path / "setup.exe"
    setup.write_bytes(b"MZ")
    session.state = "ready"
    session.info = {"version": "9.9.9"}
    session.release = types.SimpleNamespace(version="9.9.9")
    session.setup = setup
    api._update._session = session
    return session, launched


def test_update_stops_when_memory_only_history_cannot_be_saved(api, monkeypatch, tmp_path):
    """목록 저장 오류로 메모리에만 새 항목이 있으면 설치 파일을 열지 않는다."""
    session, launched = _ready_update_session(api, tmp_path)
    _block_saves(monkeypatch)
    with api._state_lock:
        api._upsert_history_start_locked(
            _job(1), "https://example.com/v1", "메모리에만 있는 영상",
            "1080p (FHD)", FORMAT_TABLE[0][0], False, str(tmp_path), "", "done")
    assert api._history_unsaved is True
    reason = api._update.confirm_install()
    assert "설정을 저장하지 못해서" in reason
    assert launched == []
    assert api._updating is False


def test_update_stops_when_settings_cannot_be_saved(api, monkeypatch, tmp_path):
    session, launched = _ready_update_session(api, tmp_path)
    monkeypatch.setattr(api._settings, "save", lambda data: False)
    reason = api._update.confirm_install()
    assert "설정을 저장하지 못해서" in reason
    assert launched == []
    assert api._updating is False


def test_normal_exit_stops_and_asks_when_list_save_fails(api, monkeypatch):
    with monkeypatch.context() as blocked:
        _block_saves(blocked)
        result = api.exit_confirmed()
    assert result["ok"] is False and result["error"] == "목록을 저장하지 못했어요"
    assert api._closing is False and not api._shutdown_complete.is_set()
    assert api.exit_confirmed() == {"ok": True}
    assert api._closing is True and api._shutdown_complete.is_set()


def test_normal_exit_reports_settings_save_failure(api, monkeypatch):
    monkeypatch.setattr(api._settings, "save", lambda data: False)
    result = api.exit_confirmed()
    assert result["ok"] is False and result["reason"] == "settings"
    assert api._closing is False and not api._shutdown_complete.is_set()


def test_failed_exit_save_keeps_active_download_running(api, monkeypatch):
    monkeypatch.setattr(Downloader, "run", lambda self, cfg: self._cancel_event.wait(5))
    job = _start(api, 1)
    with monkeypatch.context() as blocked:
        _block_saves(blocked)
        result = api.exit_confirmed()
    assert result["ok"] is False and api._closing is False
    assert job in api._active and api._history_items[job]["status"] == "downloading"
    api._shutdown(timeout=1)


def test_update_auto_check_preference_persists(api, tmp_path):
    assert api.set_update_auto_check(False) == {"ok": True, "enabled": False}
    assert Settings(tmp_path / "cfg.json").load()["update_alerts"]["auto_check_enabled"] is False
    reloaded = main.Api()
    try:
        assert reloaded.get_init()["update_auto_check"] is False
    finally:
        reloaded._shutdown(timeout=0.2)


def test_update_snooze_and_skip_suppress_only_automatic_alerts(api, monkeypatch):
    monkeypatch.setattr(api._updater, "fetch_decision", lambda: _new_version("99.0.0"))

    first = api._check_for_updates(manual=False)
    assert first["shown"] is True and first["suppressed"] is False
    assert api._window.calls[-1][0] == "updateAvailable"

    assert api.snooze_update()["ok"] is True
    calls_before = len(api._window.calls)
    snoozed = api._check_for_updates(manual=False)
    assert snoozed["shown"] is False and snoozed["suppressed"] is True
    assert len(api._window.calls) == calls_before
    manual = api._check_for_updates(manual=True)
    assert manual["shown"] is True and manual["suppressed"] is True
    assert len(api._window.calls) == calls_before + 1

    # 미루기가 끝난 뒤에도 같은 버전 건너뛰기는 자동 알림만 막는다.
    real_time = main.time.time
    monkeypatch.setattr(main.time, "time", lambda: real_time() + 8 * 86400)
    assert api.skip_update_version("99.0.0")["ok"] is True
    skipped = api._check_for_updates(manual=False)
    assert skipped["shown"] is False and skipped["suppressed"] is True
    assert api._check_for_updates(manual=True)["shown"] is True


def test_manual_update_check_reports_network_error_instead_of_uptodate(api, monkeypatch):
    monkeypatch.setattr(
        api._updater, "fetch_decision",
        lambda: main.UpdateDecision(kind="error", message="업데이트 정보를 받지 못했습니다"))
    result = api._check_for_updates(manual=True)
    assert result["ok"] is False and result["kind"] == "error"
    assert "받지 못했습니다" in result["error"]


def test_offline_update_check_shows_plain_words_and_logs_the_cause(api, monkeypatch, caplog):
    def offline(*args, **kwargs):
        raise main.urllib.error.URLError("[Errno 11001] getaddrinfo failed")
    monkeypatch.setattr(main.urllib.request, "urlopen", offline)
    with caplog.at_level("INFO"):
        result = api._check_for_updates(manual=True)
    assert result["ok"] is False
    assert result["error"] == "인터넷 연결을 확인하고 다시 시도해 주세요"
    assert "getaddrinfo failed" in caplog.text


def test_automatic_update_loop_makes_no_network_check_when_disabled(api, monkeypatch):
    calls = []
    monkeypatch.setattr(api, "_check_for_updates", lambda manual=False: calls.append(manual) or {"ok": True})
    monkeypatch.setattr(main, "UPDATE_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(main.sys, "frozen", True, raising=False)
    api._write_update_alert_pref(auto_check_enabled=False)
    api._ui_ready.set()
    thread = main.threading.Thread(target=api._automatic_update_loop, daemon=True)
    thread.start()
    main.time.sleep(0.05)
    api._stop_updates.set()
    thread.join(2)
    assert calls == []


# ------------------- 재생목록 부분 성공·이름 충돌 -------------------

def test_mixed_watch_playlist_defaults_to_single_but_explicit_choice_allows_playlist(tmp_path):
    url = "https://example.com/watch?v=abc&list=PL123"
    dl = _dl()
    dl._tmpdir = str(tmp_path / "work")
    single = dl._base_opts(_cfg(url=url, out_dir=str(tmp_path), download_playlist=False))
    assert single["noplaylist"] is True
    chosen = dl._base_opts(_cfg(url=url, out_dir=str(tmp_path), download_playlist=True))
    assert chosen["noplaylist"] is False
    assert main.is_mixed_video_playlist_url(url) is True
    assert main.is_mixed_video_playlist_url("https://example.com/playlist?list=PL123") is False


def test_analyzer_tolerates_unavailable_playlist_entries(monkeypatch):
    seen_opts = []

    class PartialAnalyzerYDL:
        def __init__(self, opts):
            self.opts = opts
            seen_opts.append(opts)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, url, download=False):
            return {
                "_type": "playlist", "title": "목록", "playlist_count": 2,
                "entries": [
                    {"id": "ok", "title": "살아 있는 영상", "duration": 10,
                     "formats": [{"height": 720, "vcodec": "h264", "acodec": "aac"}]},
                    None,
                ],
            }

    monkeypatch.setattr(main, "_guarded_youtube_dl", lambda opts, cancel=None: PartialAnalyzerYDL(opts))
    monkeypatch.setattr(main, "validate_public_http_url", lambda url, **kw: url)
    result = main.VideoAnalyzer().probe("https://example.com/playlist?list=PL")
    assert result.is_playlist is True and result.playlist_count == 2
    assert seen_opts[0]["ignoreerrors"] is True


def test_analyzer_none_result_raises_first_captured_error(monkeypatch):
    class EmptyAnalyzerYDL:
        def __init__(self, opts):
            opts["logger"].error("ERROR: playlist private")
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, url, download=False):
            return None

    monkeypatch.setattr(main, "_guarded_youtube_dl", lambda opts, cancel=None: EmptyAnalyzerYDL(opts))
    monkeypatch.setattr(main, "validate_public_http_url", lambda url, **kw: url)
    with pytest.raises(Exception, match="playlist private"):
        main.VideoAnalyzer().probe("https://example.com/playlist?list=PL")


def test_partial_playlist_success_keeps_completed_file(monkeypatch, tmp_path):
    out = tmp_path / "out"

    class PartialPlaylistYDL:
        def __init__(self, opts):
            self.opts = opts
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, url, download=False):
            assert self.opts["ignoreerrors"] == "only_download"
            work = main.Path(self.opts["paths"]["home"])
            media = work / "good.mp4"
            media.write_bytes(b"good")
            self._ssak_item_complete({
                "filepath": str(media), "playlist_index": 1,
                "width": 640, "height": 360,
            })
            self.opts["logger"].error("ERROR: second video unavailable")
            return {"_type": "playlist", "playlist_count": 2,
                    "entries": [{"filepath": str(media)}, None]}

    monkeypatch.setattr(main.yt_dlp, "YoutubeDL", PartialPlaylistYDL)
    done = []
    dl = Downloader(on_progress=lambda d: None,
                    on_done=lambda ok, err: done.append((ok, err)))
    dl.run(_cfg(url="https://example.com/watch?v=a&list=PL",
                out_dir=str(out), download_playlist=True))
    assert done[-1] == (True, "2개 중 1개 저장, 1개 실패")
    assert (out / "good.mp4").read_bytes() == b"good"
    assert sorted(p.name for p in out.iterdir()) == ["good.mp4"]


def test_same_titled_playlist_items_are_numbered_not_overwritten(monkeypatch, tmp_path):
    out = tmp_path / "out"

    class SameTitlePlaylistYDL:
        def __init__(self, opts):
            self.opts = opts
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, url, download=False):
            work = main.Path(self.opts["paths"]["home"])
            entries = []
            for index, payload in enumerate((b"first", b"second"), start=1):
                media = work / "same.mp4"
                media.write_bytes(payload)
                self._ssak_item_complete({
                    "filepath": str(media), "playlist_index": index,
                    "width": 640, "height": 360,
                })
                entries.append({"filepath": str(media)})
            return {"_type": "playlist", "playlist_count": 2, "entries": entries}

    monkeypatch.setattr(main.yt_dlp, "YoutubeDL", SameTitlePlaylistYDL)
    done = []
    dl = Downloader(on_progress=lambda d: None,
                    on_done=lambda ok, err: done.append((ok, err)))
    dl.run(_cfg(url="https://example.com/playlist?list=PL",
                out_dir=str(out), download_playlist=True))
    assert done[-1] == (True, "2개 파일 저장")
    assert (out / "same.mp4").read_bytes() == b"first"
    assert (out / "same (2).mp4").read_bytes() == b"second"


def test_real_ytdlp_xspf_playlist_publishes_same_titles_and_keeps_partial_success(monkeypatch, tmp_path):
    """실제 yt-dlp 엔진으로 로컬 XSPF 재생목록을 처리한다.

    외부 네트워크는 쓰지 않지만, process_info 콜백·ignoreerrors·파일명 충돌은
    테스트 double이 아니라 pinned yt-dlp 2026.12.12 그대로를 통과해야 한다.
    SSRF guard는 이 테스트 안에서만 loopback 서버로 좁혀 바꿔치기한다.
    """
    payload_one = b"local-playlist-first"
    payload_two = b"local-playlist-second"
    responses: dict[str, tuple[bytes, str]] = {}

    class LocalHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def _send(self, include_body=True):
            path = self.path.split("?", 1)[0]
            found = responses.get(path)
            if found is None:
                self.send_error(404, "missing test item")
                return
            body, content_type = found
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            if include_body:
                self.wfile.write(body)

        def do_GET(self):
            self._send(True)

        def do_HEAD(self):
            self._send(False)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        playlist_xml = f'''<?xml version="1.0" encoding="UTF-8"?>
<playlist xmlns="http://xspf.org/ns/0/" version="1"><trackList>
<track><title>같은 이름</title><location>{base}/one.mp4</location></track>
<track><title>같은 이름</title><location>{base}/missing.mp4</location></track>
<track><title>같은 이름</title><location>{base}/two.mp4</location></track>
</trackList></playlist>'''.encode("utf-8")
        responses.update({
            "/list.xspf": (playlist_xml, "application/xspf+xml"),
            "/one.mp4": (payload_one, "video/mp4"),
            "/two.mp4": (payload_two, "video/mp4"),
        })

        def allow_loopback(url, *, allow_owned_pot=False):
            return str(url)

        def plain_create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT,
                                    source_address=None):
            return socket.create_connection(
                address, timeout=timeout, source_address=source_address)

        monkeypatch.setattr(main, "_validate_ytdlp_request_url", allow_loopback)
        monkeypatch.setattr(main, "_public_create_connection", plain_create_connection)

        out = tmp_path / "out"
        done = []
        dl = Downloader(on_progress=lambda d: None,
                        on_done=lambda ok, err: done.append((ok, err)))
        dl.run(DownloadConfig(
            url=f"{base}/list.xspf", out_dir=str(out),
            format_str="best", is_audio_only=False, container="mp4",
            ffmpeg_dir="", embed_metadata=False, use_playwright=False,
            download_playlist=True,
        ))
        assert done[-1] == (True, "3개 중 2개 저장, 1개 실패")
        assert (out / "같은 이름.mp4").exists()
        assert (out / "같은 이름 (2).mp4").exists()
        assert sorted((out / name).read_bytes() for name in
                      ("같은 이름.mp4", "같은 이름 (2).mp4")) == sorted(
                          [payload_one, payload_two])
        assert not list(out.glob("*.part"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


# ------------------- 새 FFmpeg 와 목록 저장이 만나는 곳 -------------------

@pytest.fixture
def local_site(monkeypatch):
    """진짜 yt-dlp 로 받을 로컬 서버. {경로: (내용, 종류)} 를 채워 쓴다."""
    files = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args): pass

        def do_GET(self):
            body, kind = files.get(self.path, (None, ""))
            if body is None:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(body)

        do_HEAD = do_GET

    monkeypatch.setattr(main, "_validate_ytdlp_request_url", lambda url, **kw: str(url))
    monkeypatch.setattr(main, "_public_create_connection", lambda address, timeout=5, source_address=None:
                        socket.create_connection(address, timeout=timeout))
    monkeypatch.setattr(Downloader, "_scan_manifest", staticmethod(lambda url: None))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield files, f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def _xspf(base, *names):
    tracks = "".join(f"<track><title>{n}</title><location>{base}/{n}.mp4</location></track>" for n in names)
    return (f'<?xml version="1.0"?><playlist xmlns="http://xspf.org/ns/0/" version="1"><trackList>{tracks}'
            "</trackList></playlist>").encode(), "application/xspf+xml"


def _run(url, out, **kw):
    done = []
    dl = Downloader(on_progress=lambda d: None, on_done=lambda ok, e: done.append((ok, e)))
    dl.run(DownloadConfig(**{**dict(
        url=url, out_dir=str(out), format_str="best", is_audio_only=False, container="mp4",
        ffmpeg_dir=None, embed_metadata=False), **kw}))
    return dl, done


@pytest.mark.parametrize("names, damaged", [(("cut", "good"), True), (("good", "cut"), True), (("good", "fine"), False)])
def test_damage_in_any_playlist_item_is_kept(tmp_path, local_site, names, damaged):
    files, base = local_site
    files.update({"/good.mp4": (_mp4(), "video/mp4"), "/fine.mp4": (_mp4(), "video/mp4"),
                  "/cut.mp4": (_mp4(cut=50), "video/mp4"), "/l.xspf": _xspf(base, *names)})
    dl, done = _run(base + "/l.xspf", tmp_path / "out", download_playlist=True)
    assert done == [(True, "2개 파일 저장")] and dl.damaged is damaged


def test_a_video_that_needs_ffmpeg_says_so_at_the_first_try(monkeypatch, tmp_path, local_site):
    """항목 오류를 삼키는 ignoreerrors 아래에서도 FFmpeg 안내가 일반 오류로 바뀌지 않는다."""
    files, base = local_site
    files["/a.mp4"] = _mp4(), "video/mp4"
    tries = []
    real = main._guarded_youtube_dl
    monkeypatch.setattr(main, "_guarded_youtube_dl", lambda *a: tries.append(1) or real(*a))
    dl, done = _run(base + "/a.mp4", tmp_path / "out", container="mkv")       # MKV 로 바꿀 수 없다
    assert done == [(False, str(main.FfmpegNeededError()))] and dl.error_kind == "ffmpeg" and len(tries) == 1
    dl, done = _run(base + "/a.mp4", tmp_path / "out")
    assert done == [(True, None)] and dl.without_ffmpeg is True


def test_a_failed_conversion_is_not_saved_as_success(monkeypatch, tmp_path, local_site):
    """받기만 하고 MP3·MKV 로 바꾸지 못한 원본을 완료로 저장하지 않는다."""
    from yt_dlp.postprocessor import FFmpegExtractAudioPP
    files, base = local_site
    files.update({"/bad.mp4": (_mp4(), "video/mp4"), "/good.mp4": (_mp4(), "video/mp4"),
                  "/l.xspf": _xspf(base, "bad", "good", "bad")})

    def convert(self, info):
        if "bad" in info["filepath"]:
            raise main.yt_dlp.utils.PostProcessingError("codec")
        source = main.Path(info["filepath"])
        info["filepath"], info["ext"] = str(source.with_suffix(".mp3")), "mp3"
        source.rename(info["filepath"])
        return [], info

    monkeypatch.setattr(FFmpegExtractAudioPP, "run", convert)
    out = tmp_path / "out"
    audio = dict(is_audio_only=True, container="mp3", ffmpeg_dir=str(tmp_path))
    _, done = _run(base + "/bad.mp4", out, **audio)
    assert done[0][0] is False and not (out.exists() and list(out.iterdir()))
    _, done = _run(base + "/l.xspf", out, download_playlist=True, **audio)
    assert done == [(True, "3개 중 1개 저장, 2개 실패")] and [p.name for p in out.iterdir()] == ["good.mp3"]


def _finished(api, number, monkeypatch, **marks):
    """파일 하나를 저장하고 끝난 작업. 저장된 파일을 준다."""
    path = main.Path(api._cfg["save_dir"]) / f"v{number}.mp4"

    def run(self, cfg):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"video")
        for key, value in marks.items():
            setattr(self, key, value)
        self._on_item_done("", str(path), (1920, 1080))
        self._on_done(True, None)

    monkeypatch.setattr(Downloader, "run", run)
    _start(api, number)
    _wait(lambda: not api._active)
    return path


@pytest.mark.parametrize("flag", main.HISTORY_FLAGS)
def test_warnings_survive_a_restart(monkeypatch, api, flag):
    _finished(api, 1, monkeypatch, **{flag: True})
    _finished(api, 2, monkeypatch)
    sent = [args[1] for name, args in api._window.calls if name == "dlDone"]
    for items in (sent, list(reversed(main.Api().get_init()["history"]))):
        assert [item[flag] for item in items] == [True, False]


def test_list_survives_closing_while_ffmpeg_is_being_installed(monkeypatch, api):
    """FFmpeg 를 받는 중에 끄면 설치를 멈추고, 다시 켜면 끝난 것과 중단된 것이 그대로 보인다."""
    _finished(api, 1, monkeypatch)
    installing, stopped = threading.Event(), threading.Event()

    def install(cb):
        installing.set()
        stopped.wait(5)
        cb(main.FfmpegProgress("error", message="중단"))

    def download(self, cfg):
        self._cancel_event.wait(5)
        self._on_done(False, main.DOWNLOAD_CANCELLED)

    monkeypatch.setattr(api._installer, "install", install)
    monkeypatch.setattr(api._installer, "cancel", stopped.set)
    monkeypatch.setattr(Downloader, "run", download)
    api._ffmpeg_dir = None
    assert api.retry_ffmpeg()["ok"] and installing.wait(5)
    for number in range(2, 3 + main.MAX_ACTIVE_DOWNLOADS):      # 마지막 하나는 대기열
        _start(api, number)
    api._shutdown(timeout=5)
    assert not any(t.is_alive() for t in list(api._background_threads))
    monkeypatch.setattr(main, "find_ffmpeg", lambda: None)
    again = main.Api()
    history = again.get_init()["history"]
    assert [item["status"] for item in history] == ["interrupted"] * (main.MAX_ACTIVE_DOWNLOADS + 1) + ["done"]
    assert history[-1]["fileExists"] is True and again._start_ffmpeg_install() is True


def test_an_item_that_failed_for_want_of_ffmpeg_can_be_retried(monkeypatch, api):
    monkeypatch.setattr(api._installer, "install", lambda cb: cb(main.FfmpegProgress("error", message="이유")))

    def run(self, cfg):
        self.error_kind = "ffmpeg" if cfg.ffmpeg_dir is None else None
        self._on_done(False, str(main.FfmpegNeededError()))

    monkeypatch.setattr(Downloader, "run", run)
    api._ffmpeg_dir = None
    api.retry_ffmpeg()
    _wait(lambda: not api._ffmpeg_installing)
    _start(api, 1)
    _wait(lambda: not api._active)
    for item in (api.get_init()["history"][0], main.Api().get_init()["history"][0]):
        assert (item["status"], item["errorKind"]) == ("error", "ffmpeg") and "이유" in item["statusText"]
    api._ffmpeg_dir = "new"                          # 그 사이 설치가 끝났다
    path = _finished(api, 2, monkeypatch)
    assert api.forget_item(_job(1)) == {"ok": True, "finished": False}
    assert [i["status"] for i in main.Api().get_init()["history"]] == ["done"] and path.exists()


def test_removing_from_the_list_never_deletes_the_file(monkeypatch, api):
    opened = []
    monkeypatch.setattr(main.os, "startfile", lambda p: opened.append(p), raising=False)
    path = _finished(api, 1, monkeypatch)
    assert api.forget_item(_job(1))["ok"] and path.read_bytes() == b"video"
    assert main.Api().get_init()["history"] == []
    moved = _finished(api, 2, monkeypatch)
    moved.rename(moved.with_name("moved.mp4"))
    again = main.Api()
    assert again.get_init()["history"][0]["fileExists"] is False
    assert again.play_item(_job(2))["missing"] is True and opened == []
    assert again.open_item(_job(2))["missing"] is True and len(opened) == 1
    assert again.forget_item(_job(2))["ok"] and moved.with_name("moved.mp4").exists()


# ------------------- 창 위치, 두 번째 실행 -------------------

@pytest.mark.parametrize("saved, expected", [
    ([100, 50, 900, 700], (100, 50, 900, 700)),
    ([-1800, 10, 900, 700], (-1800, 10, 900, 700)),              # 왼쪽 모니터
    ([100, 50, 5000, 5000], (100, 50, 1920, 1040)), ([0, 0, 300, 300], (0, 0, 720, 520)),
    ([5000, 50, 900, 700], None), ([100, -500, 900, 700], None), ([100, 1030, 900, 700], None),
    ([-32000, -32000, 160, 28], None), ([1, 2, 3], None), (["1", 2, 3, 4], None), (None, None),
    ([1.5, 2, 3, 4], None), ([10 ** 30, 0, 900, 700], None)])
def test_saved_window_bounds_fit_the_current_screens(saved, expected):
    areas = [(0, 0, 1920, 1040), (-1920, 0, 1920, 1080)]
    assert main.fit_window_bounds(saved, areas, (720, 520)) == expected


def test_window_bounds_are_saved_on_close(api):
    def box(*v): return types.SimpleNamespace(**dict(zip(("X", "Y", "Width", "Height"), v)))
    form = types.SimpleNamespace(WindowState="Normal", Bounds=box(1, 2, 900, 600), RestoreBounds=box(3, 4, 800, 550))
    api._window.native = form
    for state, bounds, maximized in (("Normal", [1, 2, 900, 600], False), ("Maximized", [3, 4, 800, 550], True),
                                     ("Minimized", [3, 4, 800, 550], False)):
        form.WindowState = state
        api._on_window_closing()
        api._save_window()
        assert api._settings.load()["window"] == {"bounds": bounds, "maximized": maximized}
    del api._window.native
    api._on_window_closing()                         # 창 정보를 못 읽어도 닫기는 된다


@pytest.mark.skipif(main.sys.platform != "win32", reason="Windows")
@pytest.mark.parametrize("by_user", [True, False])
def test_only_a_launch_by_the_user_calls_the_running_window(monkeypatch, by_user):
    import ctypes
    monkeypatch.setattr(main, "_SHOW_EVENT", f"Local\\ssak-test-{main.os.getpid()}-{by_user}")
    shown = threading.Event()
    main.watch_show_requests(shown.set)
    real = ctypes.WinDLL

    class User:                                      # 앞으로 나올 권한은 윈도우가 정한다
        @staticmethod
        def AllowSetForegroundWindow(pid): return by_user

    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kw: User if name == "user32" else real(name, **kw))
    assert main.ask_running_app_to_show() is by_user
    assert shown.wait(2 if by_user else 0.2) is by_user


def test_a_second_launch_exits_without_starting_the_app(monkeypatch):
    asked = []
    monkeypatch.setattr(main.sys, "argv", ["app"])
    monkeypatch.setattr(main.single_instance, "acquire", lambda: None)
    monkeypatch.setattr(main, "ask_running_app_to_show", lambda: asked.append(1))
    monkeypatch.setattr(main, "Api", lambda: pytest.fail("두 번째 창을 만들면 안 된다"))
    main.main()
    assert asked == [1]


# ------------- 창과 포장 (2026-12-16 새 화면) -------------

def test_window_fills_the_title_bar_but_never_leaves_the_screen():
    import window_frame
    assert window_frame.client_top(146, 177, False, 8) == 146      # 보통 창: 제목줄 자리까지 화면
    assert window_frame.client_top(-8, 23, True, 8) == 0           # 최대화: 화면 위로 나간 만큼 들인다
    assert window_frame.client_top(-12, 31, True, 12) == 0         # 150% 배율


def _native_window(state):
    calls = []
    window = types.SimpleNamespace(native=types.SimpleNamespace(WindowState=state),
                                   maximize=lambda: calls.append("maximize"),
                                   restore=lambda: calls.append("restore"))
    return window, calls


@pytest.mark.parametrize("state,expected", [("Normal", "maximize"), ("Maximized", "restore")])
def test_maximize_button_follows_the_real_window_not_a_memory(api, state, expected):
    """제목줄 두 번 누르기 · 창 나누기로 바뀐 뒤에도 버튼이 거꾸로 움직이지 않는다."""
    api._window, calls = _native_window(state)
    api._maxed = state != "Maximized"                 # 기억은 틀려 있다
    api.win_maximize()
    assert calls == [expected]


def test_maximized_state_reaches_the_page(monkeypatch, api):
    sent = []
    monkeypatch.setattr(api, "_js_call", lambda *args: sent.append(args))
    api._on_maximized(True)
    assert sent == [("windowState", True)] and api.get_init()["maximized"] is True


def test_packaging_shows_one_korean_name_and_keeps_the_install_identity():
    import window_frame
    root = main.Path(__file__).parent
    iss = (root / "installer.iss").read_text(encoding="utf-8-sig")
    common = (root / "installer_common.iss").read_text(encoding="utf-8-sig")
    # 바뀌면 기존 사용자의 업데이트와 설정이 끊기는 값.
    assert '#define MyAppId "{{B4C1E7D2-5A83-4F6E-9C21-7E0D34A8F5B9}"' in iss
    assert '#define MyDirName "SsakSsakKimchiDownloader"' in iss
    assert r"DefaultDirName={autopf}\{#MyDirName}" in common
    assert '#define MyAppExeName "SsakSsakKimchiDownloader.exe"' in iss
    assert '#define MyOutputBaseFilename "SsakSsakKimchiDownloader-Setup"' in iss
    # 보이는 이름은 앱 · 설치 · 파일 속성이 같다.
    assert main.APP_TITLE == "싹싹다운로더"
    assert f'#define MyAppName "{main.APP_TITLE}"' in iss
    version = (root / "version_info.txt").read_text(encoding="utf-8")
    for field in ("FileDescription", "ProductName"):
        assert f"StringStruct('{field}', '{main.APP_TITLE}')" in version
    gate = (root / "release_gate.py").read_text(encoding="utf-8")
    assert f'"/d", "{main.APP_TITLE}"' in gate
    for doc in ("README.md", "docs/PRIVACY.md"):
        text = (root / doc).read_text(encoding="utf-8")
        assert "싹싹다운로드" in text and "싹싹김치 다운로드" in text and "계속 사용" in text
    # 공개한 1.11.9 설치본이 만든 바로가기 이름. 사용자가 손본 바로가기는 남긴다.
    assert '#define MyOldAppName "싹싹김치 다운로더"' in iss
    assert '#define MyDevAppName "싹싹김치 비디오 다운로더"' in iss
    for place in ("autoprograms", "autodesktop"):
        for name in ("MyOldAppName", "MyDevAppName"):
            link = f"{{{place}}}\\{{#{name}}}.lnk"
            assert f"Type: files; Name: \"{link}\"; Check: PointsToApp('{link}')" in iss
    # 이름만 보고 지우는 줄이 없어야 한다.
    assert not [line for line in iss.splitlines()
                if line.startswith("Type: files;") and ".lnk" in line and "Check: PointsToApp(" not in line]
    # 사용자가 인수나 단축키를 넣은 바로가기는 남긴다.
    assert "(Shortcut.Arguments = '') and (Shortcut.Hotkey = 0)" in iss
    # 작업 표시줄 이름은 바로가기와 실행 중인 앱이 같아야 한 칸으로 묶인다.
    assert f'#define MyAppUserModelID "{window_frame.APP_USER_MODEL_ID}"' in iss
    assert common.count('AppUserModelID: "{#MyAppUserModelID}"') == 2


def test_every_bundled_picture_and_font_exists_with_its_licence():
    root = main.Path(__file__).parent
    assert list(root.glob("installer_art/inno-side-*.bmp")) and list(root.glob("installer_art/inno-small-*.bmp"))
    for name in ("icon.svg", "icon-large.svg", "icon-128.png", "PretendardVariable.woff2"):
        assert (root / "web_ui/assets" / name).stat().st_size > 500
    assert (root / "app.ico").read_bytes()[:4] == b"\0\0\1\0"
    licence = (root / "docs/licenses/pretendard/LICENSE.txt").read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE Version 1.1" in licence
    assert "Pretendard 1.3.9" in (root / "docs/THIRD-PARTY-NOTICES.md").read_text(encoding="utf-8")
    notices = (root / "docs/THIRD-PARTY-NOTICES.md").read_text(encoding="utf-8")
    assert "yt-dlp-ejs" in notices and "LICENSE-meriyah.md" in notices and "LICENSE-astring" in notices
    license_dir = root / "docs/licenses/yt_dlp_ejs"
    assert "public domain" in (license_dir / "LICENSE").read_text(encoding="utf-8")
    assert "David Bonnet" in (license_dir / "LICENSE-astring").read_text(encoding="utf-8")
    assert "KFlash" in (license_dir / "LICENSE-meriyah.md").read_text(encoding="utf-8")
    # 글꼴 라이선스와 엔진 데이터 포함은 폴더형 빌드의 유일한 입력인 .spec 에 둔다(옛 명령줄과 이중으로 두지 않는다).
    spec = (root / "SsakSsakKimchiDownloader.spec").read_text(encoding="utf-8")
    for fragment in ("docs/licenses/pretendard", '"yt_dlp_ejs"',
                     'collect_data_files("yt_dlp")', 'collect_data_files("yt_dlp_ejs")'):
        assert fragment in spec
    for build in ("build.bat", "build_unsigned.py"):
        text = (root / build).read_text(encoding="utf-8")
        assert "SsakSsakKimchiDownloader.spec" in text
        assert "APP-ICON-LICENSE" not in text
    assert "APP-ICON-LICENSE" not in spec


# ------------------- 16ddb7b 독립 검토에서 나온 5건 -------------------

def _history(tmp_path, items, raw=None):
    path = tmp_path / "local" / main.APP_ID / "history.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw or json.dumps({"schema_version": 1, "items": items}), encoding="utf-8")
    return path


def _entry(number, **more):
    return {"id": _job(number), "url": f"https://example.com/watch?v={number}", "title": f"영상 {number}",
            "status": "done", "created_at": 1.0, **more}


def _block_saves(monkeypatch):
    monkeypatch.setattr(main.DownloadHistory._Store, "save", lambda self, data: False)


# 1. 저장하지 못한 완성본

@pytest.mark.parametrize("names, kept", [
    (["clip.final.mp4"], True), (["clip.full.mp4"], True), (["clip.mp4"], True),
    (["clip.f137.mp4", "clip.f251-drc.webm"], False), (["clip.fhls-1080.mp4"], False),
    (["clip.temp.mp4"], False), (["clip.mp4.part"], False),
])
def test_cleanup_keeps_finished_files_whatever_their_title(monkeypatch, tmp_path, names, kept):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    folder = main.download_temp_root() / "dl-x"
    folder.mkdir(parents=True)
    for name in names:
        (folder / name).write_bytes(b"x")
    main.cleanup_download_workdirs([], main.time.time_ns() + 10 ** 9)
    assert folder.exists() is kept


class _OneFileYDL:
    """작업 폴더에 파일 하나를 만드는 yt-dlp 대역."""
    name, data = "race.f1.mp4", b"video"

    def __init__(self, opts): self.opts = opts
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def download(self, urls):
        (main.Path(self.opts["paths"]["home"]) / self.name).write_bytes(self.data)


def test_a_file_that_could_not_be_saved_survives_restart_and_is_saved_again(api, monkeypatch, tmp_path):
    """제목이 조각 이름과 똑같아도(race.f1) 적어 둔 목록 덕분에 남고, 다시 받지 않고 저장된다."""
    monkeypatch.setattr(main.yt_dlp, "YoutubeDL", _OneFileYDL)
    publish = Downloader._publish_completed_file

    def denied(self, src, out):
        raise PermissionError("액세스가 거부되었습니다")
    monkeypatch.setattr(Downloader, "_publish_completed_file", denied)
    job = _start(api, 1)
    _wait(lambda: not api._active)
    name, args = next(c for c in api._window.calls if c[0] == "dlError")
    folder = main.Path(args[3])
    assert args[0] == job and (folder / "race.f1.mp4").read_bytes() == b"video"
    api._shutdown(timeout=1)

    again = main.Api()
    again._window = _Window()
    main.cleanup_download_workdirs([str(tmp_path / "out")], main.time.time_ns() + 10 ** 9)
    item = again.get_init()["history"][0]
    assert (item["id"], item["status"], item["recovery"]) == (job, "error", str(folder))

    assert again.save_recovered(job)["ok"] is True              # 아직도 막혀 있다
    _wait(lambda: not again._active)
    assert again.get_init()["history"][0]["recovery"] == str(folder)
    assert (folder / "race.f1.mp4").exists()

    monkeypatch.setattr(Downloader, "_publish_completed_file", publish)
    again._cfg["save_dir"] = str(tmp_path / "other")            # 다른 폴더를 골라도 된다
    assert again.save_recovered(job)["ok"] is True
    _wait(lambda: not again._active)
    item = again.get_init()["history"][0]
    assert (item["status"], item["recovery"], item["fileExists"]) == ("done", "", True)
    assert (tmp_path / "other" / "race.f1.mp4").read_bytes() == b"video"
    assert not folder.exists()
    assert again.save_recovered(job) == {"ok": False, "missing": True, "error": main.RECOVERY_MISSING}
    again._shutdown(timeout=1)


def test_an_unavailable_save_folder_also_leaves_a_recovery_list(tmp_path):
    work = tmp_path / "dl-a"
    work.mkdir()
    (work / "clip.f1.mp4").write_bytes(b"x")
    (tmp_path / "file").write_bytes(b"")
    dl = _dl()
    dl._tmpdir = str(work)
    with pytest.raises(main.HarvestError):
        dl._harvest(str(tmp_path / "file" / "out"))             # 폴더를 만들 수 없는 자리
    assert dl.recovery_dir == str(work) and [p.name for p in main.finished_media(work)] == ["clip.f1.mp4"]


def test_recovered_mp3_moves_directly_without_ffmpeg(tmp_path):
    """이미 변환까지 끝난 복구 MP3는 FFmpeg 준비나 변환 검사 없이 저장 폴더로 옮긴다."""
    work = tmp_path / "dl-mp3"
    work.mkdir()
    (work / "song.mp3").write_bytes(b"finished-mp3")
    done, waits = [], []
    dl = Downloader(
        on_progress=lambda d: None,
        on_done=lambda ok, e: done.append((ok, e)),
        ffmpeg_wait=lambda cancel: waits.append(cancel) or "ffmpeg")
    dl.run(DownloadConfig(
        url="https://example.com/audio", out_dir=str(tmp_path / "out"), format_str="",
        is_audio_only=True, container="mp3", ffmpeg_dir=None, recovery_dir=str(work)))
    assert waits == []
    assert done == [(True, None)]
    assert (tmp_path / "out" / "song.mp3").read_bytes() == b"finished-mp3"
    assert not work.exists()


@pytest.mark.skipif(main.sys.platform != "win32", reason="Windows 권한")
def test_a_write_protected_folder_fails_at_once(tmp_path):
    """예전에는 tempfile 이 이름을 바꿔 가며 끝없이 다시 시도해 '변환 중'에서 멈췄다."""
    work, out = tmp_path / "dl-a", tmp_path / "out"
    work.mkdir(), out.mkdir()
    (work / "a.mp4").write_bytes(b"x")
    who = "*S-1-1-0"                                            # 모든 사용자
    main.subprocess.run(["icacls", str(out), "/deny", who + ":(WD,AD)"], check=True, capture_output=True)
    try:
        dl, failed = _dl(), []
        dl._tmpdir = str(work)

        def save():
            try:
                dl._harvest(str(out))
            except main.HarvestError as e:
                failed.append(e)
        worker = main.threading.Thread(target=save, daemon=True)
        worker.start()
        worker.join(10)
        assert failed and dl.recovery_dir == str(work) and (work / "a.mp4").exists()
        store = main.DownloadHistory._Store(out / "history.json", main.threading.RLock())
        assert store.save({}) is False
    finally:
        main.subprocess.run(["icacls", str(out), "/remove:d", who], check=True, capture_output=True)


def test_removing_the_row_keeps_the_recovered_file_and_says_where(api):
    folder = main.download_temp_root() / "dl-kept"
    folder.mkdir(parents=True)
    (folder / "clip.mp4").write_bytes(b"x")
    with api._state_lock:
        api._history_items[_job(1)] = _entry(1, status="error", recovery_dir=str(folder))
        api._history_order.append(_job(1))
    assert api.forget_item(_job(1)) == {"ok": True, "finished": False, "kept": str(folder)}
    assert (folder / "clip.mp4").exists()


def test_only_our_own_work_folders_are_recovery_folders(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    for folder in (tmp_path / "dl-x", main.download_temp_root() / "other"):
        folder.mkdir(parents=True)
        (folder / "a.mp4").write_bytes(b"x")
        assert main.recovery_folder(str(folder)) is None
    for raw in (None, 3, "", "a\0b", str(tmp_path / "gone")):
        assert main.recovery_folder(raw) is None


def test_a_log_line_the_console_cannot_write_does_not_stop_the_start():
    """유튜브 보조 프로그램이 없다는 경고의 '—' 를 cp949 로 쓰다 시작 중에 오류 창이 떴다."""
    import os
    code = ("import sys, io; sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='cp949', errors='strict');"
            "import main; main.log.warning('a \\u2014 b'); sys.stderr.flush()")
    result = main.subprocess.run([main.sys.executable, "-c", code], capture_output=True,
                                 cwd=os.path.dirname(os.path.abspath(main.__file__)), timeout=60)
    assert result.returncode == 0 and b"a \\u2014 b" in result.stderr, result.stderr[-500:]
    # 창만 있는 exe 처럼 출력이 아예 없을 때. 실패하면 종료 코드로만 알 수 있다.
    code = ("import sys; sys.stdout = sys.stderr = None; import main;"
            "main.log.warning('a \\u2014 b'); main.sys.exit(0 if sys.stderr.encoding == 'utf-8' else 3)")
    result = main.subprocess.run([main.sys.executable, "-X", "utf8=0", "-c", code], capture_output=True,
                                 cwd=os.path.dirname(os.path.abspath(main.__file__)), timeout=60)
    assert result.returncode == 0


# 2. 주소 안의 비밀 값

@pytest.mark.parametrize("raw, saved", [
    ("https://e.com/cb?code=SECRET&state=SECRET&v=abc", "https://e.com/cb?v=abc"),
    ("https://e.com/login?next=https%3A%2F%2Fe.com%2Fwatch%3Fv%3Dabc%26token%3DSECRET%23SECRET&id=7",
     "https://e.com/login?next=https%3A%2F%2Fe.com%2Fwatch%3Fv%3Dabc&id=7"),
    ("https://e.com/login?next=%2Fwatch%3Fv%3Dabc%26access_token%3DSECRET",
     "https://e.com/login?next=%2Fwatch%3Fv%3Dabc"),
    ("https://e.com/login?next=%2Fwatch%23access_token%3DSECRET", "https://e.com/login?next=%2Fwatch"),
    # 두 번 감싼 주소, 주소 안의 주소 안의 주소
    ("https://e.com/l?u=https%253A%252F%252Fe.com%252F%253Fv%253Da%2526code%253DSECRET",
     "https://e.com/l?u=https%253A%252F%252Fe.com%252F%253Fv%253Da"),
    ("https://e.com/l?u=https%3A%2F%2Fa.com%2F%3Fv%3Da%26u%3Dhttps%253A%252F%252Fb.com%252F%253Fsig%253DSECRET",
     "https://e.com/l?u=https%3A%2F%2Fa.com%2F%3Fv%3Da%26u%3Dhttps%253A%252F%252Fb.com%252F"),
    ("https://e.com/p/https%3A%2F%2Fb.com%2Fv%3Fid%3D7%26token%3DSECRET",
     "https://e.com/p/https%3A%2F%2Fb.com%2Fv%3Fid%3D7"),
    ("https://e.com/watch;jsessionid=SECRET?v=abc", "https://e.com/watch?v=abc"),
    ("https://e.com/w?v=abc&data=%7B%22token%22%3A%22SECRET%22%7D", "https://e.com/w?v=abc"),
    # 지울 것이 없으면 그대로
    ("https://www.youtube.com/watch?v=a-B_c&list=PL1&index=3&t=90s",
     "https://www.youtube.com/watch?v=a-B_c&list=PL1&index=3&t=90s"),
    ("https://e.com/search?q=100%25+C%23&page=2", "https://e.com/search?q=100%25+C%23&page=2"),
    ("https://e.com/%EC%98%81%EC%83%81/7?ref=a%2Fb", "https://e.com/%EC%98%81%EC%83%81/7?ref=a%2Fb"),
])
def test_history_urls_lose_nested_secrets_but_keep_video_ids(raw, saved):
    assert main.sanitize_url_for_history(raw) == saved
    assert main.sanitize_url_for_history(saved) == saved


def test_secrets_already_in_the_file_are_removed_at_the_next_start(api, tmp_path):
    path = _history(tmp_path, [_entry(1, url="https://e.com/w?v=1&next=%2Fa%3Ftoken%3DSECRET&code=SECRET")])
    again = main.Api()
    assert "SECRET" not in path.read_text(encoding="utf-8")
    assert again._history_items[_job(1)]["url"] == "https://e.com/w?v=1&next=%2Fa"
    before = path.stat().st_mtime_ns
    main.Api()                                                  # 깨끗한 파일은 다시 쓰지 않는다
    assert path.stat().st_mtime_ns == before


# 3. 깨진 숫자

@pytest.mark.parametrize("number", ["1e400", "-1e400", "NaN", "Infinity", "1" + "0" * 400, "9" * 5000, "-5", '"7"', "null"])
@pytest.mark.parametrize("field", ["height", "width", "size_bytes", "created_at", "finished_at"])
def test_a_broken_number_never_stops_the_app_or_loses_other_items(api, tmp_path, field, number):
    bad = json.dumps(_entry(1))[:-1] + f', "{field}": {number}}}'
    _history(tmp_path, None, f'{{"schema_version": 1, "items": [{bad}, 5, {json.dumps(_entry(2))}]}}')
    shown = main.Api().get_init()["history"]
    assert [item["id"] for item in shown] == [_job(1), _job(2)]
    json.dumps(shown, allow_nan=False)


def test_an_item_that_cannot_be_read_is_skipped_alone(api, monkeypatch, tmp_path):
    _history(tmp_path, [_entry(1), _entry(2, title="half \ud83d emoji")])
    clean = main.DownloadHistory._clean_item

    def crash(self, raw, restore=False):
        if raw["id"] == _job(1):
            raise TypeError("unexpected")
        return clean(self, raw, restore)
    monkeypatch.setattr(main.DownloadHistory, "_clean_item", crash)
    again = main.Api()
    assert again._history_order == [_job(2)] and again._history_unsaved is False


def test_a_huge_snooze_time_is_ignored():
    for value in (10 ** 400, float("inf"), float("nan"), -1):
        assert main.Api._clean_snooze_until(value) is None


# 4. 저장이 막힌 목록

def test_removal_is_reported_only_after_it_was_saved(api, monkeypatch, tmp_path):
    path = _history(tmp_path, [_entry(1, files=[str(tmp_path / "a.mp4")]), _entry(2)])
    again = main.Api()
    with monkeypatch.context() as blocked:
        _block_saves(blocked)
        result = again.forget_item(_job(1))
        assert (result["ok"], result["error"]) == (False, main.HISTORY_REMOVE_FAILED)
        assert again._history_order == [_job(1), _job(2)] and _job(1) in again._job_files
    assert again.forget_item(_job(1))["ok"] is True
    assert [item["id"] for item in json.loads(path.read_text(encoding="utf-8"))["items"]] == [_job(2)]


def test_a_waiting_download_that_cannot_be_removed_is_shown_as_cancelled(api, monkeypatch):
    monkeypatch.setattr(Downloader, "run", lambda self, cfg: self._cancel_event.wait(5))
    for n in range(main.MAX_ACTIVE_DOWNLOADS + 1):
        job = _start(api, n + 1)
    assert api._queued[0][0] == job
    _block_saves(monkeypatch)
    assert api.forget_item(job)["ok"] is False
    assert not api._queued and api._history_items[job]["status"] == "cancelled"
    assert ["dlCancelled", [job]] in [list(c) for c in api._window.calls]
    api._shutdown(timeout=1)


def test_the_screen_hears_when_the_list_cannot_be_saved(api, monkeypatch):
    def notices():
        return [args[0] for name, args in api._window.calls if name == "historyUnsaved"]
    with monkeypatch.context() as blocked:
        _block_saves(blocked)
        assert api.save_history() == {"ok": False} == api.save_history()
        _wait(lambda: notices() == [True])
        assert api.get_init()["history_unsaved"] is True
    assert api.save_history() == {"ok": True}
    _wait(lambda: notices() == [True, False])


# 5. MP4 를 골랐는데 다른 형식으로 온 파일

def _webm_job(monkeypatch, tmp_path, made, name="demo.webm", audio="opus", seconds=2.0):
    (tmp_path / "ffmpeg.exe").write_bytes(b"MZ")
    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.setattr(Downloader, "_inspect_mp4_streams", staticmethod(lambda *a: ("vp9", audio, "", False)))
    monkeypatch.setattr(Downloader, "_media_seconds", staticmethod(lambda *a: seconds))
    monkeypatch.setattr(Downloader, "_picture_size", staticmethod(lambda *a: None))

    class Proc:
        returncode, stderr = 0, None
        def __init__(self, cmd, **kw): main.Path(cmd[-1]).write_bytes(made)
        def poll(self): return 0
    monkeypatch.setattr(main.subprocess, "Popen", Proc)
    work = tmp_path / "work"
    work.mkdir()
    (work / name).write_bytes(b"webm")
    dl = _dl()
    dl._tmpdir = str(work)
    cfg = _cfg(out_dir=str(tmp_path / "out"))
    cfg.ffmpeg_dir = str(tmp_path)
    return dl, cfg, work


def test_a_single_webm_is_saved_as_the_chosen_mp4(monkeypatch, tmp_path):
    dl, cfg, work = _webm_job(monkeypatch, tmp_path, _mp4())
    dl._finish_files(cfg)
    assert [p.name for p in work.iterdir()] == ["demo.mp4"]
    assert (dl.compat_failed, dl.damaged) == (False, False)
    assert [main.Path(p).name for p in dl._harvest(cfg.out_dir)] == ["demo.mp4"]


@pytest.mark.parametrize("made", [b"", b"junk", _mp4(seconds=1), _mp4(cut=50)])
def test_a_webm_that_cannot_become_mp4_is_kept_and_reported(monkeypatch, tmp_path, made):
    dl, cfg, work = _webm_job(monkeypatch, tmp_path, made, seconds=5.0)
    dl._finish_files(cfg)
    assert [(p.name, p.read_bytes()) for p in work.iterdir()] == [("demo.webm", b"webm")]
    assert dl.compat_failed is True


def test_without_a_usable_ffmpeg_a_webm_is_reported_not_hidden(tmp_path):
    (tmp_path / "demo.webm").write_bytes(b"webm")
    dl = _dl()
    dl._tmpdir = str(tmp_path)
    dl._ensure_mp4_compatible(_cfg())
    assert dl.compat_failed is True and (tmp_path / "demo.webm").exists()


def test_a_converted_playlist_item_is_published_under_its_new_name(monkeypatch, tmp_path):
    dl, cfg, work = _webm_job(monkeypatch, tmp_path, _mp4())
    info = {"filepath": str(work / "demo.webm"), "playlist_index": 1, "width": 640, "height": 360}
    dl._playlist_item_complete(info, cfg)
    (work / "demo.webm").write_bytes(b"second, same title")
    dl._playlist_item_complete(info, cfg)
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["demo (2).mp4", "demo.mp4"]
    assert list(work.iterdir()) == []


@pytest.mark.parametrize("sub, files, shown", [
    ("MP4 · 1080p", ["a.webm"], "WEBM · 1080p"), ("MP4 · 1080p", ["a.mp4"], "MP4 · 1080p"),
    ("MP3 음성만", ["a.mp3"], "MP3 음성만"), ("MP4 · 1080p", ["a.mp4", "b.mkv"], "MKV/MP4 · 1080p"),
    ("MP4 · 1080p", [], "MP4 · 1080p"),
])
def test_the_badge_names_the_real_format(sub, files, shown):
    assert main.actual_sub_badge(sub, files) == shown


def test_ffmpeg_install_is_defined_once_and_survives_a_thread_failure(api, monkeypatch):
    source = main.Path(main.__file__).read_text(encoding="utf-8")
    assert source.count("def _start_ffmpeg_install(") == 1

    def no_thread(*a):
        raise RuntimeError("can't start new thread")
    api._ffmpeg_dir = None
    monkeypatch.setattr(api, "_start_background", no_thread)
    assert api.retry_ffmpeg() == {"ok": False} and api._ffmpeg_installing is False


# ----------------------------- 번들 엔진 전용 정책 -----------------------------

def test_external_engine_update_surface_is_removed(api):
    init = api.get_init()
    assert "engine" not in init
    for name in ("engine_refresh", "engine_restore_builtin", "_engine_updater"):
        assert not hasattr(api, name)
    source = main.Path(main.__file__).read_text(encoding="utf-8")
    for dead in ("SignedEngineUpdater", "signed_engine_status", "engine_update_dir",
                 "engine_state_path", "_run_engine_probe", "--engine-probe",
                 "ENGINE_CURRENT_FILE", "verify_installed_engine"):
        assert dead not in source


def test_external_engine_flags_forbid_external_or_automatic_loading():
    assert main.EXTERNAL_ENGINE_LOADING_ENABLED is False
    assert main.ENGINE_AUTO_UPDATE_ENABLED is False
    assert main.REMOTE_KILLSWITCH_ENABLED is False
    assert not hasattr(main, "SIGNED_ENGINE_LOADING_ONLY")


@pytest.mark.parametrize("content", [
    b"\xff\xfe\x00not utf-8",
    b"x" * (1024 * 1024),
    b"",
], ids=["invalid_utf8", "very_long", "empty"])
def test_corrupt_legacy_engine_pointer_is_ignored_during_startup_and_init(tmp_path, content):
    """옛 실험 경로의 current.txt 가 어떤 bytes 여도 읽거나 지우지 않고 시작한다."""
    local = tmp_path / "localappdata"
    pointer = local / main.APP_ID / "engine" / "current.txt"
    pointer.parent.mkdir(parents=True)
    pointer.write_bytes(content)

    env = os.environ.copy()
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME", "TEMP", "TMP"):
        target = tmp_path / name.lower()
        target.mkdir(exist_ok=True)
        env[name] = str(target)
    env["LOCALAPPDATA"] = str(local)
    root = main.Path(main.__file__).resolve().parent
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    code = "\n".join([
        "import json",
        "import main",
        "api = main.Api()",
        "try:",
        "    init = api.get_init()",
        "    print(json.dumps({",
        "        'version': init['version'],",
        "        'smart': init['smart_mode'],",
        "        'engine': init.get('engine'),",
        "    }))",
        "finally:",
        "    api._shutdown(timeout=0.2)",
    ])
    result = subprocess.run([sys.executable, "-c", code], cwd=root, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr + result.stdout
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    payload = json.loads(lines[-1])
    assert payload["version"] == main.APP_VERSION
    assert payload["smart"] is False
    assert payload["engine"] is None
    assert pointer.read_bytes() == content        # 읽지도 지우지도 않는다


def test_ytdlp_uses_only_the_verified_bundled_node_runtime(monkeypatch, tmp_path):
    node = tmp_path / "potprovider" / "node.exe"
    node.parent.mkdir()
    node.write_bytes(b"MZ node")
    monkeypatch.setattr(main, "pot_node_path", lambda: node)
    monkeypatch.setattr(main, "_YTDLP_EXECUTABLES", set())
    with main._guarded_youtube_dl({"quiet": True}) as ydl:
        assert ydl.params["js_runtimes"] == {"node": {"path": str(node)}}
        assert ydl.params["remote_components"] == set()
        assert str(node) in main._YTDLP_EXECUTABLES
    monkeypatch.setattr(main, "pot_node_path", lambda: None)
    with main._guarded_youtube_dl({"quiet": True}) as ydl:
        assert ydl.params["js_runtimes"] == {}


def test_node_version_probe_uses_a_sanitized_environment(monkeypatch, tmp_path):
    node = tmp_path / "potprovider" / "node.exe"
    node.parent.mkdir()
    node.write_bytes(b"MZ node")
    monkeypatch.setattr(main, "potprovider_dir", lambda: node.parent)
    monkeypatch.setenv("NODE_OPTIONS", "--require evil.js")
    seen = {}
    def run(cmd, **kwargs):
        seen.update(kwargs)
        return main.subprocess.CompletedProcess(cmd, 0, "v22.19.0\n", "")
    monkeypatch.setattr(main.subprocess, "run", run)
    assert main.pot_node_version() == (22, 19, 0)
    assert "NODE_OPTIONS" not in seen["env"]
    assert seen["shell"] is False


# ── 문제 보내기 ──

import re
import urllib.parse
from pathlib import Path

REPORT_SECRET = ("ERROR: [youtube] abc: HTTP Error 403: Forbidden https://youtu.be/abc?token=abcdef123456\n"
                 "OSError: [WinError 5] 액세스가 거부되었습니다: 'C:\\Users\\minsu\\Downloads\\내 비밀 영상.mp4' minsu@example.com")


def _report_values(url):
    base, _, fragment = url.partition("#")
    assert base == "https://www.ssakkimchi.com/report.html"
    return dict(urllib.parse.parse_qsl(fragment)), fragment


def test_report_url_has_no_personal_data():
    values, _ = _report_values(main.build_report_url("forbidden", REPORT_SECRET, "Windows 11 build 26200"))
    assert set(values) == {"v", "app", "av", "os", "kind", "err"}
    assert (values["app"], values["av"], values["kind"]) == ("video-downloader", main.APP_VERSION, "download")
    assert values["err"] == "사이트가 요청을 거부함 / HTTP Error 403, WinError 5"
    # 모르는 종류(설정의 단추)는 원문을 아예 보지 않는다
    values, _ = _report_values(main.build_report_url("minsu", REPORT_SECRET, "Windows 11"))
    assert values["kind"] == "other" and "err" not in values


def test_report_url_length_limits():
    values, fragment = _report_values(main.build_report_url("network", "Errno 1 " * 5000, "W" * 200))
    assert len(fragment) <= 1600 and len(values["os"]) == 80 and values["err"] == "인터넷 연결 실패 / Errno 1"


def test_report_kinds_cover_the_screen_guide():
    html = (Path(main.__file__).parent / "web_ui" / "index.html").read_text(encoding="utf-8")
    guide = html[html.index("const ERROR_GUIDE = ["):html.index("const APP_UPDATE_ERROR_KINDS")]
    assert set(re.findall(r"^  \['(\w+)'", guide, re.M)) == set(main.REPORT_ERRORS)


@pytest.mark.parametrize("opened", [True, False])
def test_report_problem_opens_or_returns_copy_text(monkeypatch, opened):
    seen = []
    monkeypatch.setattr(main.webbrowser, "open", lambda url: seen.append(url) or opened)
    result = main.Api.report_problem(None, "network", "timed out")
    assert len(seen) == 1 and result["ok"] is opened
    if not opened:
        assert seen[0] in result["copy"]


def test_a_soundless_fragment_left_before_a_retry_is_not_saved(tmp_path):
    work, out = tmp_path / "work", tmp_path / "out"
    work.mkdir(), out.mkdir()
    dl = _dl()
    dl._tmpdir = str(work)
    for name, format_id in (("영상.f137.mp4", "137"), ("랩.f1.mp4", "18")):   # 뒤쪽은 제목이 조각처럼 생긴 완성본
        (work / name).write_bytes(b"x")
        dl._progress_hook({"status": "finished", "filename": str(work / name), "info_dict": {"format_id": format_id}})
    (work / "영상.mp4").write_bytes(b"video")
    assert sorted(main.Path(p).name for p in dl._harvest(str(out))) == ["랩.f1.mp4", "영상.mp4"]


def test_a_title_that_ends_like_the_chosen_format_is_saved(tmp_path):
    """합치지 않는 1번 포맷의 'Quali.f1.mp4' 는 완성본이고, 합치기 전의 'Quali.f1.f1.mp4' 는 조각이다."""
    work, out = tmp_path / "work", tmp_path / "out"
    work.mkdir(), out.mkdir()
    dl = _dl()
    dl._tmpdir = str(work)
    for name in ("Quali.f1.mp4", "Quali.f1.f1.mp4"):
        (work / name).write_bytes(b"x")
        dl._progress_hook({"status": "finished", "filename": str(work / name),
                           "info_dict": {"format_id": "1", "_filename": str(work / "Quali.f1.mp4")}})
    assert [main.Path(p).name for p in dl._harvest(str(out))] == ["Quali.f1.mp4"]


@pytest.mark.parametrize("err, kind", [
    ("This video is no longer available because the YouTube account associated with this video has been terminated.",
     "unavailable"),
    ("The uploader has closed their YouTube account", "unavailable"),
    ("This account is private", "login"),
    ("Log in to your account to watch this video", "login"),
    ("Login required: your session was closed, sign in to your account", "login"),
    ("This account is private; log in. Cookies were deleted for this account", "login"),
    ("This content is only visible to logged-in users, the account owner closed comments", "login"),
    ("The blog in this account was deleted", "unavailable"),
])
def test_a_closed_account_does_not_ask_for_a_login(err, kind):
    assert main.classify_error(err) == kind
    assert main.looks_like_login_error(err) is (kind == "login")      # 쿠키로 다시 시도할지


def test_an_unreadable_history_is_kept_before_it_is_replaced(monkeypatch, tmp_path):
    path = tmp_path / "history.json"
    path.write_text('{"items": [', encoding="utf-8")
    history = main.DownloadHistory(path, tmp_path / "thumbs")
    assert history.load() == ({}, [])
    with monkeypatch.context() as patch:
        patch.setattr(main.shutil, "copyfile", lambda *a: (_ for _ in ()).throw(PermissionError()))
        assert history.save({}, []) is False                     # 아직 잠겨 있으면 원본을 건드리지 않는다
    assert path.read_text(encoding="utf-8") == '{"items": ['
    assert history.save({}, []) is True
    assert (tmp_path / "history.json.bak").read_text(encoding="utf-8") == '{"items": ['


def test_retry_after_a_refused_install_returns_to_the_install_step(api, monkeypatch):
    calls = []
    monkeypatch.setattr(api, "_js_call", lambda *a: calls.append(a))
    api._pending_update = type("Decision", (), {"latest_version": "99.0.0"})()
    api._update = type("Update", (), {"state": "ready", "start": lambda self, v: pytest.fail("다시 받으면 안 된다")})()
    assert api.start_app_update() == {"ok": True}
    assert calls == [("appUpdate", "ready", 100, "", False)]


def test_warnings_are_logged_without_private_urls(caplog):
    capture = main._YtdlpLogCapture()
    capture.warning("n challenge failed https://e.com/v?token=secret")
    with caplog.at_level("INFO"):
        capture.log_warnings()
    assert "n challenge failed" in caplog.text and "secret" not in caplog.text


def test_reveal_selects_the_file(monkeypatch, tmp_path):
    import ctypes
    from unittest import mock
    windll = mock.MagicMock()
    windll.ole32.CoInitialize.return_value = 0
    windll.shell32.SHOpenFolderAndSelectItems.return_value = 0
    monkeypatch.setattr(ctypes, "windll", windll, raising=False)
    monkeypatch.setattr(main.sys, "platform", "win32")
    assert main._reveal_in_explorer(tmp_path / "a.mp4") is True


def test_an_unreachable_saved_file_does_not_stop_the_window_from_loading(api, monkeypatch, tmp_path):
    """저장 폴더였던 네트워크 드라이브가 끊기면 파일 확인이 '없음'이 아니라 오류로 끝난다."""
    saved = tmp_path / "nas" / "영상.mp4"
    api._history_items[_job(1)] = _entry(1, files=[str(saved)], path=str(saved), save_root=str(saved.parent))
    api._history_order.insert(0, _job(1))
    stat = main.Path.stat

    def unreachable(self, **kwargs):
        if self.name == saved.name:
            raise OSError(22, "네트워크 위치에 연결할 수 없습니다")
        return stat(self, **kwargs)
    monkeypatch.setattr(main.Path, "stat", unreachable)
    item = api.get_init()["history"][0]
    assert (item["id"], item["fileExists"]) == (_job(1), False)


def test_a_drive_removed_during_a_playlist_ends_the_job_with_an_error(api, monkeypatch):
    """앞 영상을 저장한 뒤 작업 폴더가 사라져도 '받는 중'에 멈추지 않는다."""
    class RemovedDrive(_OneFileYDL):
        def download(self, urls):
            super().download(urls)
            home = main.Path(self.opts["paths"]["home"])
            self._ssak_item_complete({"id": "1", "playlist_index": 1, "filepath": str(home / self.name)})
            main.shutil.rmtree(home)
            raise OSError("[WinError 3] 지정된 경로를 찾을 수 없습니다")
    monkeypatch.setattr(main.yt_dlp, "YoutubeDL", RemovedDrive)
    monkeypatch.setattr(Downloader, "_ensure_mp4_compatible", lambda self, cfg: None)
    job = _start(api, 1)
    _wait(lambda: not api._active)
    assert api._history_items[job]["status"] == "error"
    assert [args[0] for name, args in api._window.calls if name == "dlError"] == [job]


@pytest.mark.parametrize("ext", ["m4v", "flv", "3gp", "wmv"])
def test_less_common_video_files_are_saved_too(monkeypatch, tmp_path, ext):
    """직접 링크나 오래된 사이트가 주는 형식. 다 받아 놓고 '받을 항목이 없다'고 버리지 않는다."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(main.yt_dlp, "YoutubeDL", type("OldSite", (_OneFileYDL,), {"name": f"영상.{ext}"}))
    monkeypatch.setattr(Downloader, "_try_stage2", lambda self, c, b: False)
    done = []
    dl = Downloader(on_progress=lambda d: None, on_done=lambda ok, e: done.append(ok))
    dl.run(_cfg(url="https://s.com/v", out_dir=str(tmp_path / "out")))
    assert done == [True]
    assert [p.name for p in (tmp_path / "out").iterdir() if p.is_file()] == [f"영상.{ext}"]


def _lock_for(monkeypatch, path, times):
    """path 를 처음 times 번 열 때 다른 프로그램이 잡고 있는 것처럼 실패시킨다."""
    import builtins
    real, left = open, [times]

    def locked(file, *args, **kwargs):
        if str(file) == str(path) and left[0]:
            left[0] -= 1
            raise PermissionError(13, "Permission denied")
        return real(file, *args, **kwargs)
    monkeypatch.setattr(builtins, "open", locked)
    monkeypatch.setattr(main.time, "sleep", lambda seconds: None)


def test_a_briefly_locked_settings_or_history_file_is_read_again(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text('{"save_dir": "D:/video"}', encoding="utf-8")
    _lock_for(monkeypatch, config, 3)
    assert Settings(config).load() == {"save_dir": "D:/video"}
    history = tmp_path / "history.json"
    history.write_text(json.dumps({"items": [_entry(1)]}), encoding="utf-8")
    _lock_for(monkeypatch, history, 3)
    assert main.DownloadHistory(history, tmp_path / "thumbs").load()[1] == [_job(1)]


@pytest.mark.parametrize("raw", ['{"save_dir": "D:/vid', "[]", "[" * 200_000],
                         ids=["truncated", "list", "nested"])
def test_unreadable_settings_are_kept_before_they_are_replaced(tmp_path, raw):
    config = tmp_path / "config.json"
    config.write_text(raw, encoding="utf-8")
    settings = Settings(config)
    assert settings.load() == {}
    assert settings.save({"quality": "1080p (FHD)"}) is True
    assert (tmp_path / "config.json.bak").read_text(encoding="utf-8") == raw
    assert Settings(config).load() == {"quality": "1080p (FHD)"}


def test_cancelling_stops_the_converter_that_ytdlp_started(monkeypatch, tmp_path):
    """취소하면 이 다운로드의 ffmpeg 만 끝내고, 동시에 받는 다른 다운로드의 것은 두어야 한다."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    popen = type("Popen", (subprocess.Popen,), {})
    monkeypatch.setattr(main.yt_dlp.utils, "Popen", popen)
    monkeypatch.setattr(main, "_YTDLP_EXECUTABLES", {sys.executable})
    main._track_ytdlp_children()
    command = [sys.executable, "-c", "import time; time.sleep(60)"]
    other, mine, done = popen(command), [], []

    class Converting(_OneFileYDL):
        def download(self, urls):
            mine.append(popen(command))
            mine[0].wait()
            raise RuntimeError("Postprocessing: audio conversion failed")
    monkeypatch.setattr(main.yt_dlp, "YoutubeDL", Converting)
    dl = Downloader(on_progress=lambda d: None, on_done=lambda ok, e: done.append((ok, e)))
    thread = threading.Thread(target=dl.run, args=(_cfg(url="https://s.com/v", out_dir=str(tmp_path / "out")),))
    thread.start()
    try:
        _wait(lambda: mine)
        assert dl.cancel() is True
        thread.join(10)
        assert not thread.is_alive() and done == [(False, DOWNLOAD_CANCELLED)]
        assert len(mine) == 1 and other.poll() is None
    finally:
        for proc in (*mine, other):
            proc.kill()
            proc.wait()
        thread.join(10)


@pytest.mark.parametrize("name, safe", [
    ("CON.mp4", "_CON.mp4"), ("aux.f137.mp4", "_aux.f137.mp4"), ("Nul .mp4", "_Nul .mp4"),
    ("com1.live.mp4", "_com1.live.mp4"), ("Con Air.mp4", "Con Air.mp4"), ("com10.mp4", "com10.mp4"),
    ("콘.mp4", "콘.mp4"), ("🎬.mp4", "🎬.mp4"),
])
def test_a_title_that_is_a_windows_device_name_gets_a_usable_file_name(tmp_path, name, safe):
    assert main._avoid_device_name(os.path.join(str(tmp_path), name)) == os.path.join(str(tmp_path), safe)
    assert main._avoid_device_name(name) == safe


def test_ytdlp_uses_the_usable_file_name(tmp_path):
    if not hasattr(main.yt_dlp, "__path__"):
        pytest.skip("실제 yt-dlp 가 필요합니다")
    dl = _dl()
    dl._tmpdir = str(tmp_path)
    base = dl._base_opts(_cfg(url="https://s.com/v", out_dir=str(tmp_path)))
    with main._guarded_youtube_dl({key: base[key] for key in ("outtmpl", "paths", "quiet", "no_warnings")}) as ydl:
        for title, name in (("AUX", "_AUX.mp4"), ("영상", "영상.mp4")):
            info = {"id": "1", "title": title, "ext": "mp4"}
            assert os.path.basename(ydl.prepare_filename(info)) == name
            assert os.path.basename(ydl.prepare_filename(info, "temp")) == name


@pytest.mark.parametrize("quality, fmt", [(5, ["MP4"]), ("999p", "WEBM"), (None, None)])
def test_unknown_saved_choices_fall_back_to_the_defaults(api, quality, fmt):
    """화면은 이 값을 글자로 다루고 그대로 다운로드에 쓴다. 모르는 값이면 화면이 멈추거나 매번 거절된다."""
    api._cfg.update(quality=quality, format=fmt)
    init = api.get_init()
    assert (init["quality"], init["format"]) == ("1080p (FHD)", FORMAT_TABLE[0][0])
    api._cfg.update(quality=init["qualities"][-1], format=init["formats"][-1])
    kept = api.get_init()
    assert (kept["quality"], kept["format"]) == (init["qualities"][-1], init["formats"][-1])


def test_a_history_without_a_usable_list_is_kept_before_it_is_replaced(tmp_path):
    path = tmp_path / "history.json"
    path.write_text('{"items": {"0": "영상"}}', encoding="utf-8")
    history = main.DownloadHistory(path, tmp_path / "thumbs")
    assert history.load() == ({}, [])
    assert history.save({}, []) is True
    assert (tmp_path / "history.json.bak").read_text(encoding="utf-8") == '{"items": {"0": "영상"}}'


def test_a_retry_in_another_format_does_not_continue_the_old_partial_file(monkeypatch, tmp_path):
    """yt-dlp 는 '영상.mp4.part' 가 있으면 그 길이부터 이어받는다. 포맷이 바뀌었으면 처음부터 받아야 한다."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    resumed = []

    class Resuming(_OneFileYDL):
        def download(self, urls):
            home, low = main.Path(self.opts["paths"]["home"]), self.opts["format"] == "worst"
            part, other = home / "영상.mp4.part", home / "영상.f137.mp4.part"
            start = part.stat().st_size if part.exists() else 0
            resumed.append((self.opts["format"], start, other.exists()))
            with open(part, "ab") as f:
                f.write((b"low-quality" if low else b"HIGH")[start:])
            other.write_bytes(b"x")
            (home / "영상.mp4.ytdl").write_bytes(b"{}")
            (home / "영상.mp4.part-Frag3.part").write_bytes(b"x")
            if not low:
                raise RuntimeError("HTTP Error 403: Forbidden")
            part.rename(home / "영상.mp4")
    monkeypatch.setattr(main.yt_dlp, "YoutubeDL", Resuming)
    monkeypatch.setattr(Downloader, "_ensure_mp4_compatible", lambda self, cfg: None)
    done = []
    dl = Downloader(on_progress=lambda d: None, on_done=lambda ok, e: done.append(ok))
    cfg = _cfg(url="https://s.com/v", out_dir=str(tmp_path / "out"))
    cfg.ffmpeg_dir = str(tmp_path)
    dl.run(cfg)
    assert done == [True]
    assert (tmp_path / "out" / "영상.mp4").read_bytes() == b"low-quality"
    assert [start for _format, start, _other in resumed] == [0, 4, 0, 0]      # 같은 포맷이면 이어받는다
    assert resumed[-1][2] is True                                              # 포맷이 적힌 조각은 남긴다


def test_no_partial_file_is_mistaken_for_a_title(tmp_path):
    names = ["clip.part one.mp4", "clip.mp4", "a.mp4.part", "a.mp4.ytdl", "a.mp4.part-Frag12", "a.f137.mp4.part"]
    for name in names:
        (tmp_path / name).write_bytes(b"x")
    dl = _dl()
    dl._tmpdir = str(tmp_path)
    dl._drop_partials()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.f137.mp4.part", "clip.mp4", "clip.part one.mp4"]


def test_a_partial_file_whose_title_looks_like_a_fragment_is_dropped(tmp_path):
    """'Lap.f1 race' 는 제목이고, 합치지 않는 18번 포맷의 'Quali.f1' 도 제목이다. 이어받으면 두 화질이 섞인다."""
    names = ["Lap.f1 race.mp4.part", "Quali.f1.mp4.part", "Quali.f1.f18.mp4.part", "a.fhls-1080_drc.mp4.part"]
    dl = _dl()
    dl._tmpdir = str(tmp_path)
    for name in names:
        (tmp_path / name).write_bytes(b"x")
    dl._progress_hook({"status": "downloading", "filename": str(tmp_path / "Quali.f1.mp4"),
                       "info_dict": {"format_id": "18", "_filename": str(tmp_path / "Quali.f1.mp4")}})
    dl._drop_partials()
    assert sorted(p.name for p in tmp_path.iterdir()) == names[2:]


def test_cancelling_reaches_a_download_that_is_still_reading_the_page(monkeypatch, tmp_path):
    """받기 전 주소·재생목록을 읽는 동안에는 진행 알림이 없어, 네트워크 요청이 취소 신호를 봐야 한다."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    reading, done = [], []

    class Reading(_OneFileYDL):
        def download(self, urls):
            reading.append(self)
            for _ in range(250):                                # 재생목록의 다음 쪽들
                if main._is_set(getattr(self, "_ssak_cancel", None)):
                    raise main.yt_dlp.utils.DownloadCancelled()
                main.time.sleep(0.02)
    monkeypatch.setattr(main.yt_dlp, "YoutubeDL", Reading)
    monkeypatch.setattr(Downloader, "_try_stage2", lambda self, c, b: False)
    dl = Downloader(on_progress=lambda d: None, on_done=lambda ok, e: done.append((ok, e)))
    thread = threading.Thread(target=dl.run, args=(_cfg(url="https://s.com/v", out_dir=str(tmp_path / "out")),))
    thread.start()
    _wait(lambda: reading)
    dl.cancel()
    thread.join(2)
    ended = not thread.is_alive()
    thread.join(10)
    assert ended and done == [(False, DOWNLOAD_CANCELLED)]


def test_a_size_the_site_did_not_tell_is_read_from_the_saved_file(monkeypatch, tmp_path):
    """해상도를 모르는 사이트에서 1080p 를 고르고 360p 를 받으면 '낮은 화질' 로 알려야 한다."""
    asked, told = [], []
    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.setattr(Downloader, "_ensure_mp4_compatible", lambda self, cfg: None)
    monkeypatch.setattr(Downloader, "_picture_size",
                        staticmethod(lambda exe, media: asked.append(media.name) or (640, 360)))
    work = tmp_path / "work"
    work.mkdir()
    for name in ("unknown.mp4", "known.mp4", "sound.mp3"):
        (work / name).write_bytes(b"x")
    (tmp_path / "ffmpeg.exe").write_bytes(b"MZ")
    dl = Downloader(on_progress=lambda d: None, on_done=lambda ok, e: None,
                    on_item_done=lambda vid, path, dims=None: told.append((main.Path(path).name, dims)))
    dl._tmpdir, dl._dims_by_name = str(work), {"known.mp4": (1920, 1080), "sound.mp3": None}
    cfg = _cfg(out_dir=str(tmp_path / "out"))
    dl._finish_files(cfg)
    assert asked == []                                          # FFmpeg 가 없으면 읽지 않는다
    cfg.ffmpeg_dir = str(tmp_path)
    dl._finish_files(cfg)
    dl._harvest(cfg.out_dir)
    assert asked == ["unknown.mp4"]
    assert dict(told)["unknown.mp4"] == (640, 360) and dict(told)["known.mp4"] == (1920, 1080)


@pytest.mark.parametrize("text, size", [
    ("  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), yuv420p(tv), 1080x1920 [SAR 1:1 DAR 9:16], 30 fps", (1080, 1920)),
    ("  Stream #0:0: Video: vp9 (Profile 0), yuv420p(tv), 640x360, 30 fps", (640, 360)),
    ("  Stream #0:1: Video: mjpeg, yuvj420p, 640x640 (attached pic)", None),
    ("  Stream #0:0: Audio: aac, 44100 Hz", None),
])
def test_picture_size_ignores_the_cover(monkeypatch, tmp_path, text, size):
    monkeypatch.setattr(main.subprocess, "run", lambda *a, **k: main.subprocess.CompletedProcess(a, 1, "", text))
    assert Downloader._picture_size(tmp_path / "ffmpeg.exe", tmp_path / "a.mp4") == size


@pytest.mark.parametrize("size, target, lower", [
    ((1920, 800), 1080, False), ((800, 1920), 1080, False), ((1440, 1080), 1080, False), ((854, 356), 480, False),
    ((1280, 720), 1080, True), ((1280, 534), 1080, True), ((640, 360), 1080, True),
    ((1920, 800), 800, False), ((1440, 600), 800, True),        # 사이트가 알려 준 최고 화질이 1920×800
])
def test_a_wide_or_tall_film_of_the_chosen_quality_is_not_marked_lower(api, monkeypatch, size, target, lower):
    def run(self, cfg):
        path = main.Path(cfg.out_dir) / "v1.mp4"
        path.write_bytes(b"video")
        self._expected_height = target
        self._on_item_done("", str(path), size)
        self._on_done(True, None)

    monkeypatch.setattr(Downloader, "run", run)
    _start(api, 1)
    _wait(lambda: not api._active)
    assert [args[1]["warn"] for name, args in api._window.calls if name == "dlDone"] == [lower]


def _engine_reads(monkeypatch, result):
    """진짜 yt-dlp 가 페이지 대신 이 결과를 읽은 것으로 하고 받게 한다."""
    if not hasattr(main.yt_dlp.YoutubeDL, "process_ie_result"):
        pytest.skip("실제 yt-dlp 가 필요합니다")
    page = {"extractor": "t", "extractor_key": "T", "webpage_url": "https://example.com/v"}
    monkeypatch.setattr(main.yt_dlp.YoutubeDL, "extract_info", lambda self, url, download=True, **kw:
                        self.process_ie_result({**page, **result(page)}, download=download))


def test_real_ytdlp_saves_a_title_that_ends_like_the_chosen_format(monkeypatch, local_site, tmp_path):
    files, base = local_site
    files["/v.mp4"] = _mp4(), "video/mp4"
    _engine_reads(monkeypatch, lambda page: {"id": "v", "title": "Quali.f1", "formats": [
        {"format_id": "1", "url": base + "/v.mp4", "ext": "mp4", "vcodec": "h264", "acodec": "aac"}]})
    _, done = _run("https://example.com/v", tmp_path / "out")
    assert done == [(True, None)]
    assert [p.name for p in (tmp_path / "out").iterdir()] == ["Quali.f1.mp4"]


def test_playlist_items_whose_long_titles_start_alike_do_not_share_a_work_file(tmp_path):
    if not hasattr(main.yt_dlp, "__path__"):
        pytest.skip("실제 yt-dlp 가 필요합니다")
    work, out, long = tmp_path / "work", tmp_path / "out", "k" * 100
    work.mkdir()
    dl = _dl()
    dl._tmpdir, dl._out_dir = str(work), str(out)
    base = dl._base_opts(_cfg(url="https://s.com/l", out_dir=str(out)))
    items = [{"id": vid, "title": f"{long} lesson {n}", "ext": "mp4", "playlist_index": n}
             for n, vid in ((1, "a"), (2, "b"), (3, "b"))]                  # 같은 id 를 쓰는 목록도 있다
    with main._guarded_youtube_dl({key: base[key] for key in ("outtmpl", "paths", "quiet", "no_warnings")}) as ydl:
        paths = [main.Path(ydl.prepare_filename(item)) for item in items]
        assert paths[0] == main.Path(ydl.prepare_filename(items[0], "temp"))       # 다시 시도하면 이어받는다
        assert main.Path(ydl.prepare_filename({**items[0], "playlist_index": None})).name == long + ".mp4"
    assert len(set(paths)) == 3
    for path, item in zip(paths, items):
        path.write_bytes(item["title"].encode())
        assert dl._final_path(str(path)) == str(out / f"{long}.mp4")
        dl._playlist_item_complete({**item, "filepath": str(path)}, _cfg(out_dir=str(out)))
    assert {p.name: p.read_bytes()[-1:] for p in out.iterdir()} == {
        f"{long}.mp4": b"1", f"{long} (2).mp4": b"2", f"{long} (3).mp4": b"3"}


def test_real_ytdlp_does_not_continue_the_previous_item_of_a_playlist(monkeypatch, local_site, tmp_path):
    """앞 항목이 받다가 끊겨 '.part' 가 남아도, 이름이 같은 다음 항목은 처음부터 받는다."""
    first, second = b"1" * 200_000, _mp4()
    asked = []

    class Cutting(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args): pass

        def do_GET(self):
            asked.append((self.path, self.headers.get("Range")))
            start = int(re.search(r"\d+", self.headers.get("Range") or "0")[0])
            if self.path == "/1.mp4" and len([p for p, _ in asked if p == "/1.mp4"]) > 1:
                return self.send_error(404)
            body = first if self.path == "/1.mp4" else second
            self.send_response(206 if self.headers.get("Range") else 200)
            self.send_header("Content-Type", "video/mp4")
            if self.headers.get("Range"):
                self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
            self.send_header("Content-Length", str(len(body) - start))
            self.end_headers()
            self.wfile.write(body[start:start + (100 if self.path == "/1.mp4" else len(body))])

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Cutting)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    _engine_reads(monkeypatch, lambda page: {"_type": "playlist", "id": "l", "title": "l", "entries": [
        {**page, "id": f"v{n}", "title": "k" * 100 + f" lesson {n}", "formats": [
            {"format_id": "1", "url": f"{base}/{n}.mp4", "ext": "mp4", "vcodec": "h264", "acodec": "aac"}]}
        for n in (1, 2)]})
    try:
        _, done = _run("https://example.com/l", tmp_path / "out", download_playlist=True)
    finally:
        server.shutdown()
        server.server_close()
    assert done == [(True, "2개 중 1개 저장, 1개 실패")]
    assert asked[0][0] == "/1.mp4" and asked[-1] in (("/2.mp4", None), ("/2.mp4", "bytes=0-"))
    assert {p.name: p.read_bytes() for p in (tmp_path / "out").iterdir()} == {"k" * 100 + ".mp4": second}
