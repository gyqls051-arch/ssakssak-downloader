# -*- coding: utf-8 -*-
"""싹싹김치 다운로더 서비스/순수 로직 테스트 (네트워크·GUI 불필요).

실행:  python -m pytest -q
UI 계층(pywebview/web_ui)은 제외하고, UI 비의존 서비스 계층과 순수 함수만
검증한다."""

from __future__ import annotations

import hashlib
import http.server
import json
import socket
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
    name = "ffmpeg-pinned-win64-gpl.zip"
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


# ------------------- 앱 자동 업데이트 (AppUpdater) -------------------

def _api_resp(payload: dict, monkeypatch):
    raw = json.dumps(payload).encode("utf-8")

    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return raw

    monkeypatch.setattr(main.urllib.request, "urlopen",
                        lambda req, timeout=0: _Resp())


def test_app_updater_picks_exe_asset(monkeypatch):
    name = main.CANONICAL_SETUP_NAME_FMT.format(version="1.9")
    digest = "a" * 64
    size = 6 * 1024 * 1024
    _api_resp({"assets": [
        {"name": "notes.txt", "browser_download_url": "https://x/notes.txt"},
        {"name": name, "size": size, "digest": "sha256:" + digest,
         "browser_download_url": "https://github.com/o/r/releases/download/v1.9/" + name},
    ]}, monkeypatch)
    a = main.AppUpdater()._from_api("1.9")
    assert a.url.endswith(name)
    assert a.size == size
    assert a.sha256 == digest


def test_app_updater_ignores_non_https_asset(monkeypatch):
    _api_resp({"assets": [
        {"name": "Setup.exe", "browser_download_url": "http://x/Setup.exe"},
    ]}, monkeypatch)
    with pytest.raises(RuntimeError):      # 실행 파일을 평문 http 로 받지 않는다
        main.AppUpdater()._from_api("1.9")


def test_app_updater_errors_when_release_has_no_exe(monkeypatch):
    _api_resp({"assets": [{"name": "notes.txt",
                           "browser_download_url": "https://x/notes.txt"}]},
              monkeypatch)
    with pytest.raises(RuntimeError):
        main.AppUpdater()._from_api("1.9")


def test_app_updater_resolve_ignores_manifest_override(monkeypatch):
    """decision에 override 속성이 주입돼도 공식 release API만 사용한다."""
    name = main.CANONICAL_SETUP_NAME_FMT.format(version="1.9")
    digest = "b" * 64
    size = 6 * 1024 * 1024
    official = (
        "https://github.com/gyqls051-arch/ssakssak-downloader/"
        f"releases/download/v1.9/{name}"
    )
    _api_resp({"assets": [{
        "name": name, "size": size, "digest": "sha256:" + digest,
        "browser_download_url": official,
    }]}, monkeypatch)
    decision = main.UpdateDecision(kind="new_version", latest_version="1.9")
    decision.installer_url = "https://attacker.example/evil.exe"
    decision.installer_sha256 = "c" * 64
    decision.installer_size = size

    asset = main.AppUpdater().resolve(decision)
    assert (asset.url, asset.sha256, asset.size) == (official, digest, size)


def _asset(**kw):
    return main.InstallerAsset(url=kw.pop("url", "https://x/s.exe"), **kw)


def test_app_updater_verify_accepts_good_exe(tmp_path, monkeypatch):
    monkeypatch.setattr(main.AppUpdater, "MIN_EXE_BYTES", 0)
    exe = tmp_path / "s.exe"
    exe.write_bytes(b"MZ" + b"\0" * 100)
    main.AppUpdater._verify(exe, _asset(size=102,
                                        sha256=main.AppUpdater._sha256(exe)))


@pytest.mark.parametrize("bad", [
    dict(size=999),                 # 릴리스가 알려준 크기와 다름 (전송 중 손상)
    dict(sha256="deadbeef"),        # 해시 불일치 (변조 의심)
])
def test_app_updater_verify_rejects_mismatch(tmp_path, monkeypatch, bad):
    monkeypatch.setattr(main.AppUpdater, "MIN_EXE_BYTES", 0)
    exe = tmp_path / "s.exe"
    exe.write_bytes(b"MZ" + b"\0" * 100)
    with pytest.raises(RuntimeError):
        main.AppUpdater._verify(exe, _asset(**bad))


def test_app_updater_verify_rejects_non_executable(tmp_path, monkeypatch):
    """오류 페이지(HTML)를 받아놓고 설치본이라 믿는 일이 없도록."""
    monkeypatch.setattr(main.AppUpdater, "MIN_EXE_BYTES", 0)
    page = tmp_path / "s.exe"
    page.write_bytes(b"<html>Not Found</html>")
    with pytest.raises(RuntimeError):
        main.AppUpdater._verify(page, _asset())


def test_app_updater_verify_rejects_absurd_size(tmp_path):
    tiny = tmp_path / "s.exe"
    tiny.write_bytes(b"MZ")
    with pytest.raises(RuntimeError):      # 5MB 미만 → 잘린 파일
        main.AppUpdater._verify(tiny, _asset())


def test_app_updater_refuses_plain_http_download():
    with pytest.raises(RuntimeError):
        main.AppUpdater().download(_asset(url="http://x/s.exe"), lambda p: None)


def test_setup_args_match_installer_script():
    """설치 재실행 인자와 release toolchain의 exact 실행 경로 계약을 함께 검증."""
    assert "/AUTORUN=1" in main.AppUpdater.SETUP_ARGS
    assert "/SILENT" in main.AppUpdater.SETUP_ARGS
    root = main.Path(__file__).parent
    iss = (root / "installer.iss").read_text(encoding="utf-8-sig")
    assert "{param:AUTORUN|0}" in iss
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

def test_interpret_carries_installer_override():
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


def test_interpret_defaults_to_api_lookup():
    """실행 asset은 manifest가 아니라 AppUpdater의 local canonical API 계약이 찾는다."""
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


def test_app_updater_uses_absolute_system_powershell(monkeypatch, tmp_path):
    from pathlib import Path
    from types import SimpleNamespace
    monkeypatch.setattr(main, "TRUSTED_SIGNER_THUMBPRINTS", ("A" * 40,))
    def run(args, **kwargs):
        assert Path(args[0]).is_absolute(), "Never resolve the trust verifier through PATH"
        assert Path(args[0]).name.lower() == "powershell.exe"
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "Status": "Valid", "Thumbprint": "A" * 40, "ProductVersion": "1.10"}))
    monkeypatch.setattr(main.subprocess, "run", run)
    main.AppUpdater._verify_windows_trust(tmp_path / "Setup.exe", "1.10")


# -------- v1.11.4: 썸네일 / MP4 호환 변환 / 탐색기 선택 / 대기열 --------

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

    # 2) VP9 / HE-AAC 스트림이면 libx264 + aac + +faststart 변환으로 교체한다.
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
    assert "libx264" in popen_calls[0] and "+faststart" in popen_calls[0]
    assert clip.read_bytes() == b"h264-converted"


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
    assert api._on_window_closing() is None             # 유휴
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
    _wait(lambda: ("showExit", []) in api._window.calls)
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
    """앱에는 ffmpeg.exe 만 있다. MKV 표지만 빠지고 영상·메타데이터는 첫 시도에 저장된다."""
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
    monkeypatch.setattr(main.yt_dlp.YoutubeDL, "download", download)
    monkeypatch.setattr(Downloader, "_try_stage2", lambda self, c, b: False)
    done = []
    Downloader(on_progress=lambda d: None, on_done=lambda ok, e: done.append((ok, e))).run(
        DownloadConfig(url="https://example.com/v", out_dir=str(out), format_str="best",
                       is_audio_only=False, container="mkv", ffmpeg_dir=str(tools)))
    assert done == [(True, None)] and len(attempts) == 1
    assert [p.name for p in out.iterdir()] == ["clip.mkv"]
    assert (out / "clip.mkv").read_bytes() == b"tagged video" and len(ffmpeg_runs) == 1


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


@pytest.mark.parametrize("ext, ffprobe, embedded", [
    ("mkv", False, False), ("mkv", True, True), ("mp4", False, True), ("mp3", False, True)])
def test_only_mkv_without_ffprobe_skips_the_cover(monkeypatch, ext, ffprobe, embedded):
    from yt_dlp.postprocessor import EmbedThumbnailPP
    ran = []
    monkeypatch.setattr(EmbedThumbnailPP, "probe_available", ffprobe)
    monkeypatch.setattr(EmbedThumbnailPP, "run", lambda self, info: (ran.append(1), ([], info))[1])
    with main._guarded_youtube_dl({"quiet": True}) as ydl:
        ydl.run_pp(EmbedThumbnailPP(ydl), {"ext": ext})
    assert bool(ran) is embedded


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
    (app_old / "part.mp4").write_bytes(b"x")
    save = tmp_path / "save"
    save_old = save / main.WORKDIR_NAME / "dl-save-old"
    save_old.mkdir(parents=True)
    (save_old / "part.mp4").write_bytes(b"x")
    keep_name = main.download_temp_root() / "keep-not-a-workdir"
    keep_name.mkdir()
    cutoff_after_setup = main.time.time_ns() + 1_000_000_000

    removed = main.cleanup_download_workdirs([str(save)], cutoff_after_setup)
    assert removed == 2
    assert not app_old.exists() and not save_old.exists()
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

def _publisher_release(version):
    return types.SimpleNamespace(version=version)


def test_update_auto_check_preference_persists(api, tmp_path):
    assert api.set_update_auto_check(False) == {"ok": True, "enabled": False}
    assert Settings(tmp_path / "cfg.json").load()["update_alerts"]["auto_check_enabled"] is False
    reloaded = main.Api()
    try:
        assert reloaded.get_init()["update_auto_check"] is False
    finally:
        reloaded._shutdown(timeout=0.2)


def test_update_snooze_and_skip_suppress_only_automatic_alerts(api, monkeypatch):
    monkeypatch.setattr(api._publisher, "check", lambda: _publisher_release("99.0.0"))
    monkeypatch.setattr(api._updater, "fetch_decision", lambda: None)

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
    def fail_publisher():
        raise OSError("offline")
    monkeypatch.setattr(api._publisher, "check", fail_publisher)
    monkeypatch.setattr(
        api._updater, "fetch_decision",
        lambda: main.UpdateDecision(kind="error", message="업데이트 정보를 받지 못했습니다"))
    result = api._check_for_updates(manual=True)
    assert result["ok"] is False and result["kind"] == "error"
    assert "받지 못했습니다" in result["error"]


def test_automatic_update_loop_makes_no_network_check_when_disabled(api, monkeypatch):
    calls = []
    monkeypatch.setattr(api, "_check_for_updates", lambda manual=False: calls.append(manual) or {"ok": True})
    monkeypatch.setattr(main.publisher_update, "CHECK_SECONDS", 0.01)
    monkeypatch.setattr(main.sys, "frozen", True, raising=False)
    api._write_update_alert_pref(auto_check_enabled=False)
    api._ui_ready.set()
    thread = main.threading.Thread(target=api._automatic_update_loop, daemon=True)
    thread.start()
    main.time.sleep(0.05)
    api._stop_updates.set()
    thread.join(2)
    assert calls == []


def test_retry_ffmpeg_can_restart_failed_install(api, monkeypatch):
    monkeypatch.setattr(main, "find_ffmpeg", lambda: None)
    api._ffmpeg_dir = None
    starts = []
    monkeypatch.setattr(api, "_start_ffmpeg_install", lambda: starts.append(1) or True)
    result = api.retry_ffmpeg()
    assert result["ok"] is True and starts == [1]
    assert any(call[0] == "ffmpegStatus" for call in api._window.calls)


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
            assert self.opts["ignoreerrors"] is True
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
