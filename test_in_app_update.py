"""앱 안 업데이트와 다운로더 화면 연결 시험.

공용 확인·서명 규칙은 test_publisher_update.py 가 보고, 여기서는 다운로더만의
종료·저장·바쁨 연결이 새지 않는지 본다.
"""
from __future__ import annotations

import threading

import main


def bare_api():
    api = main.Api.__new__(main.Api)
    api._state_lock = threading.RLock()
    api._closing = False
    api._updating = False
    api._exit_saved = False
    api._active = {}
    api._queued = []
    api._analysis_active = 0
    return api


def test_resume_success_hands_off_and_exits_after_installer_starts(monkeypatch):
    """'다시 설치하기'가 성공하면 앱이 켜진 채 남지 않고 종료 경로로 간다."""
    api = bare_api()
    events = []

    class Update:
        def resume(self, relaunch):
            events.append(("resume", relaunch))
            return ""

    api._update = Update()
    api._start_background = lambda name, fn, *args: (events.append(("background", name)), fn(*args))[0]
    api.exit_confirmed = lambda: events.append(("exit",)) or {"ok": True}
    monkeypatch.setattr(main.time, "sleep", lambda _seconds: None)

    assert api.resume_app_update() == {"ok": True}
    assert ("resume", "normal") in events
    assert ("background", "update-exit") in events
    assert ("exit",) in events
    assert api._updating is True and api._exit_saved is True


def test_resume_failure_keeps_the_app_open():
    api = bare_api()
    events = []

    class Update:
        def resume(self, relaunch):
            return "받아 둔 설치 파일을 찾지 못했어요."

    api._update = Update()
    api._start_background = lambda *args: events.append(args) or True
    api.exit_confirmed = lambda: events.append(("exit",)) or {"ok": True}

    result = api.resume_app_update()
    assert result["ok"] is False and "찾지 못했어요" in result["error"]
    assert events == []
    assert api._updating is False and api._exit_saved is False


def test_handed_off_state_also_exits_after_successful_first_install(monkeypatch):
    """첫 설치 길에서도 installer 시작 확인(handed_off) 뒤에만 종료한다."""
    api = bare_api()
    events = []
    api._update_target = "9.9.9"
    api._start_background = lambda name, fn, *args: (events.append(("background", name)), fn(*args))[0]
    api.exit_confirmed = lambda: events.append(("exit",)) or {"ok": True}
    monkeypatch.setattr(main.time, "sleep", lambda _seconds: None)

    api._on_update_flow_state("handed_off", {"version": "9.9.9"})
    assert ("background", "update-exit") in events
    assert ("exit",) in events
    assert api._updating is True and api._exit_saved is True


def test_save_for_update_refuses_analysis_that_started_before_the_final_precheck():
    api = bare_api()
    api._analysis_active = 1
    assert api._save_for_update() is False
    assert api._updating is False


def test_busy_reason_covers_download_queue_analysis_and_closing():
    api = bare_api()
    assert api._update_busy_reason() == ""
    api._active = {"d" + "a" * 16: object()}
    assert "다운로드·변환·저장" in api._update_busy_reason()
    api._active = {}
    api._queued = [object()]
    assert "다운로드·변환·저장" in api._update_busy_reason()
    api._queued = []
    api._analysis_active = 1
    assert "링크 분석" in api._update_busy_reason()
    api._analysis_active = 0
    api._closing = True
    assert "종료" in api._update_busy_reason()


def test_update_outcome_events_are_only_forwarded_as_fixed_functions():
    api = bare_api()
    calls = []
    api._js_call = lambda *args: calls.append(args)
    api._update_outcome_announced = False
    api._update_target = ""

    class Done:
        unfinished = ""

        def announce_outcome(self):
            return "done"

    api._update = Done()
    api._announce_update_outcome()
    assert calls == [("updateSucceeded", main.APP_VERSION)]

    calls.clear()
    api._update_outcome_announced = False

    class Unfinished:
        unfinished = "1.12.1"

        def announce_outcome(self):
            return "unfinished"

    api._update = Unfinished()
    api._announce_update_outcome()
    assert calls == [("updateUnfinished", "1.12.1")]
    assert api._update_target == "1.12.1"


def test_pick_folder_rejects_install_folder_and_saves_outside_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    api = bare_api()
    api._settings = main.Settings(tmp_path / "config.json")
    api._cfg = {}
    install = tmp_path / "app"
    install.mkdir()
    inside = install / "_internal" / "Videos"
    inside.mkdir(parents=True)
    outside = tmp_path / "Videos"
    outside.mkdir()
    monkeypatch.setattr(main.sys, "frozen", True, raising=False)
    monkeypatch.setattr(main.sys, "executable", str(install / "SsakSsakKimchiDownloader.exe"))

    class Window:
        def __init__(self, choice):
            self.choice = choice

        def create_file_dialog(self, *args, **kwargs):
            return [str(self.choice)]

    api._window = Window(inside)
    denied = api.pick_folder()
    assert denied["ok"] is False and "설치 폴더 밖" in denied["error"]
    assert api._cfg.get("save_dir") is None
    assert not (tmp_path / "config.json").exists()

    api._window = Window(outside)
    assert api.pick_folder() == {"ok": True, "path": str(outside)}
    assert api._cfg["save_dir"] == str(outside)
    assert main.Settings(tmp_path / "config.json").load()["save_dir"] == str(outside)


def test_failed_resume_releases_update_lock_preserves_profile_and_allows_retry(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    import publisher_update as pu

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(main, "find_ffmpeg", lambda: str(tmp_path))
    monkeypatch.setattr(main, "validate_public_http_url", lambda url, **kw: url)
    api = main.Api()

    class Window:
        def evaluate_js(self, code):
            pass

    api._window = Window()
    try:
        out = tmp_path / "videos"
        out.mkdir()
        assert api._update_settings(save_dir=str(out), quality="1080p (FHD)") is True
        video = out / "가짜 영상.mp4"
        video.write_bytes(b"fake video bytes")
        job = "d" + "a" * 32
        api._history_items[job] = {
            "id": job, "url": "https://example.com/watch?v=1", "title": "가짜 제목", "sub": "",
            "quality": "1080p (FHD)", "fmt": main.FORMAT_TABLE[0][0], "is_audio": False,
            "download_playlist": False, "save_root": str(out), "status": "done",
            "status_text": "완료", "error_kind": "", "path": str(video),
            "files": [str(video)], "file": str(video), "finished_at": 1.0,
        }
        api._history_order.append(job)
        assert api._save_history_locked() is True
        cache = main.app_update_dir() / "publisher"
        signed_dir = cache / "verified-test"
        signed_dir.mkdir(parents=True)
        setup = signed_dir / "SsakSsakKimchiDownloader-Setup.exe"
        setup_bytes = b"MZ" + b"x" * 128
        setup.write_bytes(setup_bytes)
        manifest_bytes = b'{"payload":{"version":"1.12.1"}}'
        (signed_dir / "manifest.json").write_bytes(manifest_bytes)
        (cache / "state.json").write_text(json.dumps({"installing": "1.12.1", "highest": "1.12.1"}), encoding="utf-8")

        api._updating = True
        blocked_result = api.analyze("https://example.com/watch?v=1")
        assert blocked_result["ok"] is False and "앱을 종료하는 중입니다" in blocked_result["error"]
        api._resume_failed()
        assert api._updating is False

        api._update.unfinished = "1.12.1"

        class FakeUpdater:
            def pending_setup(self, version):
                assert version == "1.12.1"
                return (setup, SimpleNamespace(version=version))

            def launch_installer(self, *args, **kwargs):
                raise pu.UpdateError("launch", "simulated launch refusal")

        monkeypatch.setattr(api._update, "updater", lambda: FakeUpdater())
        error = api._update.resume("normal")
        assert error and "다운로드 페이지에서 설치 파일을 받아" in error
        assert api._updating is False and api._exit_saved is False and api._update._hold is None

        assert json.loads(main.config_path().read_text(encoding="utf-8"))["save_dir"] == str(out)
        assert job in main.history_path().read_text(encoding="utf-8")
        assert video.read_bytes() == b"fake video bytes"
        assert setup.read_bytes() == setup_bytes
        assert (signed_dir / "manifest.json").read_bytes() == manifest_bytes
        assert json.loads((cache / "state.json").read_text(encoding="utf-8")) == {"installing": "1.12.1", "highest": "1.12.1"}

        assert api._save_for_update() is True
        api._resume_failed()

        class Info:
            title = "t"
            meta = "m"
            thumbnail = ""
            heights = [1080]
            is_playlist = False
            playlist_count = 0
            playlist_mixed = False

        monkeypatch.setattr(api, "_probe_auto", lambda url, cancel: (Info(), None))
        analysis = api.analyze("https://example.com/watch?v=1")
        assert analysis["ok"] is True and analysis["analysis_id"]
        started = {}
        monkeypatch.setattr(api, "_downloader_for", lambda job_id: SimpleNamespace())
        monkeypatch.setattr(api, "_launch_worker_locked", lambda job_id, dl, cfg, root: started.setdefault("id", job_id))
        monkeypatch.setattr(api, "_start_ffmpeg_install", lambda *a, **k: None)
        new_job = "d" + "b" * 32
        result = api.start_download(new_job, "https://example.com/watch?v=1", "1080p (FHD)",
                                    main.FORMAT_TABLE[0][0], analysis["analysis_id"], title="t")
        assert result["ok"] is True and started["id"] == new_job
    finally:
        api._shutdown(timeout=0.2)
