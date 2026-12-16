"""실사용 E2E QA — OS 마우스/키보드가 아니라 앱 내부 입력 주입만 사용한다.

WebView2의 CDP로 DOM 이벤트를 보내고, 폴더 선택 대화상자에서도 WM_SETTEXT/BM_CLICK
메시지 주입만 사용한다. 화면 focus를 빼앗거나 실제 입력 장치를 쓰지 않는다.
"""
from __future__ import annotations

import argparse
import ast
import ctypes
from ctypes import wintypes
import functools
import hashlib
import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import traceback
import urllib.request

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

ROOT = Path(__file__).resolve().parents[1]
VENV_PYTHON = ROOT / ".venv-release" / "Scripts" / "python.exe"
DEFAULT_EXE = Path(r"G:\ssak-downloader-qa\app\SsakSsakKimchiDownloader.exe")
DEFAULT_QA_ROOT = Path(r"G:\ssak-downloader-qa")
DEFAULT_FFMPEG_SEED = DEFAULT_QA_ROOT / "ffmpeg.exe"
DEFAULT_FIXTURE = DEFAULT_QA_ROOT / "engine-fixture"
CHECKLIST_PATH = DEFAULT_QA_ROOT / "feature-checklist.md"
APP_TITLE = "싹싹김치 비디오 다운로더"
APP_ID = "SsakSsakKimchiDownloader"
FFMPEG_TAG = "ffmpeg-mirror-n9.1-20261215"

W3C_MP4 = "https://media.w3.org/2010/05/sintel/trailer.mp4"
YOUTUBE_SHORT = "https://www.youtube.com/watch?v=jNQXAC9IVRw"       # 19초 공개 영상
YOUTUBE_LARGE = "https://www.youtube.com/watch?v=aqz-KE-bpKQ"       # 취소 시험용 긴 공개 영상
FMT_MP4 = "MP4 (호환성 우선)"
FMT_MKV = "MKV (최고화질·무손실)"
Q_AUDIO = "음성만 (MP3)"


def now_stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def json_safe(value):
    try:
        json.dumps(value)
        return value
    except Exception:
        return repr(value)


class Checklist:
    def __init__(self, out_path: Path, run_root: Path):
        self.out_path = out_path
        self.run_root = ensure_dir(run_root)
        self.entries: list[dict] = []
        self.started = time.strftime("%Y-%m-%d %H:%M:%S")
        ensure_dir(out_path.parent)
        self.flush()

    def add(self, area: str, item: str, status: str, details: str = "", evidence: str = ""):
        entry = {
            "time": time.strftime("%H:%M:%S"),
            "area": area,
            "item": item,
            "status": status,
            "details": details.strip(),
            "evidence": evidence,
        }
        self.entries.append(entry)
        print(f"[{status}] {area} / {item}: {details[:180]}", flush=True)
        self.flush()

    def flush(self):
        data = {"started": self.started, "run_root": str(self.run_root), "entries": self.entries}
        (self.run_root / "results.json").write_text(
            json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        lines = [
            "# 싹싹김치 비디오 다운로더 기능표",
            "",
            f"- 실행 시작: {self.started}",
            f"- QA 산출물: `{self.run_root}`",
            "- 입력 방식: WebView2 CDP DOM 입력 + 파일 대화상자 메시지 주입. 실제 마우스/키보드/focus 미사용.",
            "",
            "| 영역 | 확인 항목 | 결과 | 메모 |",
            "|---|---|---:|---|",
        ]
        for entry in self.entries:
            def esc(text: str) -> str:
                return text.replace("|", "\\|").replace("\n", "<br>")
            evidence = f" 증거: `{entry['evidence']}`" if entry["evidence"] else ""
            lines.append(
                f"| {esc(entry['area'])} | {esc(entry['item'])} | {entry['status']} | "
                f"{esc(entry['details'])}{esc(evidence)} |")
        self.out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class StepFailure(RuntimeError):
    pass


def require(condition: bool, message: str):
    if not condition:
        raise StepFailure(message)


def allocate_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def enum_app_window_pids() -> set[int]:
    user32 = ctypes.windll.user32
    found: set[int] = set()

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def callback(hwnd, _lparam):
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        if buf.value == APP_TITLE:
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            found.add(int(pid.value))
        return True

    user32.EnumWindows(callback, 0)
    return found


class AppInstance:
    def __init__(self, driver: "Driver", name: str, *, kind: str = "exe",
                 preseed_ffmpeg: bool = True, engine_fixture: Path | None = None,
                 net_mode: str = "", dead_proxy: bool = False, profile_key: str | None = None):
        self.driver = driver
        self.name = name
        self.kind = kind
        self.profile = ensure_dir(driver.run_root / "profiles" / (profile_key or name) / "local")
        self.log_dir = ensure_dir(driver.run_root / "logs" / name)
        self.port = allocate_port()
        self.process: subprocess.Popen | None = None
        self.browser = None
        self.page = None
        self.console: list[str] = []
        self.preseed_ffmpeg = preseed_ffmpeg
        self.engine_fixture = engine_fixture
        self.net_mode = net_mode
        self.dead_proxy = dead_proxy

    def preseed(self):
        if not self.preseed_ffmpeg:
            return
        seed = self.driver.ffmpeg_seed
        require(seed.is_file(), f"QA용 FFmpeg seed가 없습니다: {seed}")
        require(sha256_file(seed) == "c70380f5d1423eff997a1a3a7e7776624fb2e6d4a169d7acc4652e27bdb3c86e",
                "QA용 FFmpeg seed의 SHA-256이 앱 pin과 다릅니다")
        target_dir = ensure_dir(self.profile / APP_ID / "ffmpeg" / FFMPEG_TAG / "bin")
        target = target_dir / "ffmpeg.exe"
        if not target.exists() or sha256_file(target) != sha256_file(seed):
            shutil.copy2(seed, target)

    def launch(self):
        self.preseed()
        stdout = (self.log_dir / "stdout.txt").open("wb")
        stderr = (self.log_dir / "stderr.txt").open("wb")
        env = os.environ.copy()
        env["LOCALAPPDATA"] = str(self.profile)
        env["PYTHONUTF8"] = "1"
        env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
            f"--remote-debugging-port={self.port} --remote-allow-origins=*")
        if self.net_mode:
            env["SSAK_QA_NET"] = self.net_mode
        if self.engine_fixture is not None:
            env["SSAK_QA_ENGINE_FIXTURE"] = str(self.engine_fixture)
        if self.dead_proxy:
            proxy = "http://127.0.0.1:9"
            env["HTTP_PROXY"] = proxy
            env["HTTPS_PROXY"] = proxy
            env["http_proxy"] = proxy
            env["https_proxy"] = proxy
            env["NO_PROXY"] = "localhost,127.0.0.1"
            env["no_proxy"] = "localhost,127.0.0.1"
        if self.kind == "exe":
            command = [str(self.driver.exe_path)]
        elif self.kind == "source":
            command = [str(VENV_PYTHON), str(ROOT / "qa" / "source_bootstrap.py")]
        else:
            raise ValueError(self.kind)
        self.process = subprocess.Popen(
            command, cwd=ROOT, env=env, stdout=stdout, stderr=stderr)
        self._connect()

    def _connect(self):
        endpoint = f"http://127.0.0.1:{self.port}"
        deadline = time.monotonic() + 30
        last_error = None
        while time.monotonic() < deadline:
            if self.process and self.process.poll() is not None:
                raise StepFailure(f"앱이 일찍 종료되었습니다(code={self.process.returncode})")
            try:
                self.browser = self.driver.pw.chromium.connect_over_cdp(endpoint, timeout=1500)
                for _ in range(20):
                    for context in self.browser.contexts:
                        for page in context.pages:
                            if "index.html" in page.url or page.title() == APP_TITLE:
                                self.page = page
                                break
                        if self.page is not None:
                            break
                    if self.page is not None:
                        break
                    time.sleep(0.25)
                if self.page is not None:
                    self.page.on("console", lambda msg: self.console.append(f"console:{msg.type}:{msg.text}"))
                    self.page.on("pageerror", lambda err: self.console.append(f"pageerror:{err}"))
                    return
                try:
                    self.browser.close()
                except Exception:
                    pass
            except Exception as exc:
                last_error = exc
            time.sleep(0.4)
        raise StepFailure(f"CDP 연결 실패: {last_error}")

    def close(self):
        if self.page is not None:
            try:
                self.page.evaluate("() => document.querySelector('.cap.close')?.click()")
            except Exception:
                pass
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.process is None or self.process.poll() is not None:
                break
            time.sleep(0.25)
        if self.process is not None and self.process.poll() is None:
            subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        # onefile 부모가 먼저 끝나도 실제 창 프로세스가 남는 경우를 정리한다.
        for pid in enum_app_window_pids():
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if self.browser is not None:
            try:
                self.browser.close()
            except Exception:
                pass
            self.browser = None
        self.page = None

    def shot(self, name: str) -> str:
        target = self.driver.evidence_dir / f"{self.name}-{name}.png"
        if self.page is not None:
            self.page.screenshot(path=str(target), full_page=False)
        return str(target)


class Driver:
    def __init__(self, run_root: Path, exe_path: Path, ffmpeg_seed: Path, fixture_dir: Path):
        self.run_root = ensure_dir(run_root)
        self.evidence_dir = ensure_dir(run_root / "evidence")
        self.exe_path = exe_path
        self.ffmpeg_seed = ffmpeg_seed
        self.fixture_dir = fixture_dir
        self.pw = None

    def __enter__(self):
        self.pw = sync_playwright().start()
        return self

    def __exit__(self, *_args):
        if self.pw is not None:
            self.pw.stop()
        return False


def page_state(page) -> dict:
    return page.evaluate(
        """() => ({
            body: document.body.className,
            title: document.title,
            tos: document.getElementById('ovTos')?.className || '',
            ffText: document.getElementById('ffText')?.textContent || '',
            ffNote: document.getElementById('ffNote')?.className || '',
            saveNote: document.getElementById('saveNote')?.className || '',
            updBar: document.getElementById('updBar')?.className || '',
            updText: document.getElementById('updText')?.textContent || '',
            engine: S.engine || {},
            initEngine: S.init?.engine || {},
            saveDir: S.saveDir || '',
            jobs: Object.fromEntries(Object.entries(S.jobs || {}).map(([id, j]) => [id, {
                status: j.status, file: j.file || '', files: j.files || [], title: j.title || '',
                sub: j.sub || '', fileExists: j.fileExists !== false, statusText: j.statusText || '',
                errorKind: j.errorKind || '', quality: j.quality || '', fmt: j.fmt || ''
            }])),
            order: [...(S.order || [])],
        })"""
    )


def accept_tos(page, timeout: int = 10000):
    # CDP는 문서가 생기자마자 연결된다. pywebview bridge가 get_init을 끝내고
    # openOverlay('ovTos')를 실행하기까지 짧은 지연이 있어 바로 보면 놓친다.
    deadline = time.monotonic() + max(1.0, timeout / 1000)
    while time.monotonic() < deadline:
        try:
            state = page.evaluate(
                """() => {
                    if(typeof S === 'undefined' || !S.init) return 'loading';
                    if(S.init.tos_accepted) return 'accepted';
                    return document.getElementById('ovTos')?.classList.contains('on') ? 'shown' : 'waiting';
                }"""
            )
        except Exception:
            state = "loading"
        if state == "accepted":
            return False
        if state == "shown":
            page.evaluate("() => document.getElementById('tosOk').click()")
            page.wait_for_function(
                "() => !document.getElementById('ovTos').classList.contains('on')",
                timeout=timeout)
            return True
        time.sleep(0.2)
    return False


def wait_ffmpeg_ready(page, timeout: int = 20000):
    page.wait_for_function("() => S.init.ffmpeg_ok === true", timeout=timeout)


def inject_link_and_open(page, url: str):
    page.evaluate(
        """url => {
            if(document.getElementById('ovPaste').classList.contains('on')) closePaste();
            const input = document.getElementById('linkInput');
            input.value = url;
            input.dispatchEvent(new Event('input', {bubbles: true}));
            const buttons = [...document.querySelectorAll('.js-start')]
                .filter(b => b.id !== 'mConfirm' && b.getClientRects().length);
            if(!buttons.length) throw new Error('시작 버튼을 찾지 못했습니다');
            buttons[0].click();
        }""",
        url,
    )


def wait_analysis(page, timeout: int = 60000) -> dict:
    page.wait_for_function(
        """() => document.getElementById('mContent').style.display === 'flex'
             || document.getElementById('mErr').style.display === 'flex'""",
        timeout=timeout,
    )
    return page.evaluate(
        """() => ({
            ok: document.getElementById('mContent').style.display === 'flex',
            title: document.getElementById('mTitle').textContent,
            cause: document.getElementById('mErrCause').textContent,
            fix: document.getElementById('mErrFix').textContent,
            detail: document.getElementById('mErrDetail').textContent,
            engineButton: document.getElementById('mErrEngine').style.display !== 'none',
            analyze: S.analyze ? {
                title: S.analyze.title, quality: S.analyze.quality,
                qualities: S.analyze.qualities, save_short: S.analyze.save_short,
                playlist_mixed: S.analyze.playlist_mixed, is_playlist: S.analyze.is_playlist
            } : null,
        })"""
    )


def choose_modal_options(page, *, fmt: str | None = None, audio: bool = False, quality: str | None = None):
    if audio:
        page.evaluate("() => document.getElementById('tabAudio').click()")
        return
    # 이전에 MP3를 고르면 그 선택이 저장되어 다음 팝업은 음성 탭에서 열린다.
    # 영상 형식 단추는 영상 탭에만 있으므로 먼저 탭을 돌린다.
    page.evaluate("() => document.getElementById('tabVideo').click()")
    if fmt:
        page.evaluate(
            """fmt => {
                const button = [...document.querySelectorAll('[data-fmt]')].find(b => b.dataset.fmt === fmt);
                if(!button) throw new Error('형식 선택이 없습니다: ' + fmt);
                button.click();
            }""",
            fmt,
        )
    if quality:
        page.evaluate(
            """quality => {
                const button = [...document.querySelectorAll('[data-val]')].find(b => b.dataset.val === quality);
                if(!button) throw new Error('화질 선택이 없습니다: ' + quality);
                button.click();
            }""",
            quality,
        )


def confirm_modal_download(page) -> str:
    before = set(page.evaluate("Object.keys(S.jobs || {})"))
    page.evaluate("() => document.getElementById('mConfirm').click()")
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        state = page.evaluate(
            """() => ({
                keys: Object.keys(S.jobs || {}),
                err: document.getElementById('mErr').style.display === 'flex' ? {
                    cause: document.getElementById('mErrCause').textContent,
                    detail: document.getElementById('mErrDetail').textContent,
                } : null,
                overlay: document.getElementById('ovPaste').className,
            })"""
        )
        new_ids = [item for item in state["keys"] if item not in before]
        if new_ids:
            return str(new_ids[0])
        if state["err"]:
            raise StepFailure(f"다운로드 시작 실패: {state['err']['cause']} / {state['err']['detail'][-220:]}")
        time.sleep(0.2)
    raise StepFailure("다운로드 작업이 목록에 나타나지 않았습니다")


def start_download(page, url: str, *, fmt: str | None = None, audio: bool = False,
                   quality: str | None = None, analysis_timeout: int = 90000) -> tuple[str, dict]:
    inject_link_and_open(page, url)
    analysis = wait_analysis(page, timeout=analysis_timeout)
    if not analysis["ok"]:
        raise StepFailure(f"분석 실패: {analysis['cause']} / {analysis['detail'][-300:]}")
    choose_modal_options(page, fmt=fmt, audio=audio, quality=quality)
    job_id = confirm_modal_download(page)
    return job_id, analysis


def job_snapshot(page, job_id: str) -> dict | None:
    return page.evaluate(
        """id => {
            const j = S.jobs[id];
            if(!j) return null;
            return {id, status: j.status, statusText: j.statusText || '', errorKind: j.errorKind || '',
                    file: j.file || '', files: j.files || [], fileCount: j.fileCount || 0,
                    size: j.size || '', sizeBytes: j.sizeBytes || 0, res: j.res || '', warn: !!j.warn,
                    sub: j.sub || '', title: j.title || '', quality: j.quality || '', fmt: j.fmt || '',
                    fileExists: j.fileExists !== false, recovery: j.recovery || ''};
        }""",
        job_id,
    )


def wait_job_terminal(page, job_id: str, timeout: int = 300000, allow_missing: bool = False) -> dict | None:
    expression = """id => {
        const j = S.jobs[id];
        if(!j) return %s;
        return ['done', 'error', 'cancelled', 'interrupted'].includes(j.status);
    }""" % ("true" if allow_missing else "false")
    page.wait_for_function(expression, arg=job_id, timeout=timeout)
    return job_snapshot(page, job_id)


def verify_media(path: Path, expected: str) -> dict:
    require(path.is_file(), f"완성 파일이 없습니다: {path}")
    require(path.stat().st_size > 1000, f"완성 파일이 너무 작습니다: {path.stat().st_size} bytes")
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=format_name,duration:stream=codec_type,codec_name,width,height",
         "-of", "json", str(path)],
        text=True, capture_output=True, timeout=30)
    require(proc.returncode == 0, f"ffprobe 실패: {proc.stderr[-300:]}")
    data = json.loads(proc.stdout)
    fmt = str(data.get("format", {}).get("format_name", ""))
    duration = float(data.get("format", {}).get("duration", 0) or 0)
    streams = data.get("streams") or []
    require(duration > 0.2, f"재생 길이가 비정상입니다: {duration}")
    if expected == "mp4":
        require("mp4" in fmt or "mov" in fmt, f"MP4 컨테이너가 아닙니다: {fmt}")
        require(any(s.get("codec_type") == "video" for s in streams), "video stream이 없습니다")
    elif expected == "mkv":
        require("matroska" in fmt or "webm" in fmt, f"MKV 컨테이너가 아닙니다: {fmt}")
        require(any(s.get("codec_type") == "video" for s in streams), "video stream이 없습니다")
    elif expected == "mp3":
        require("mp3" in fmt, f"MP3 컨테이너가 아닙니다: {fmt}")
        require(any(s.get("codec_type") == "audio" and s.get("codec_name") == "mp3" for s in streams),
                f"MP3 audio stream이 없습니다: {streams}")
    return {"format": fmt, "duration": duration, "streams": streams, "bytes": path.stat().st_size}


def output_path(save_dir: Path, job: dict) -> Path:
    filename = str(job.get("file") or "")
    require(bool(filename), "완료 파일명이 비어 있습니다")
    return save_dir / filename


def choose_folder_native(page, target: Path, timeout: float = 15.0):
    ensure_dir(target)
    page.evaluate("() => { openSettings(); pickFolder(); }")
    from pywinauto import Desktop
    user32 = ctypes.windll.user32
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None

    def controls():
        app_pids = enum_app_window_pids()
        desktop = Desktop(backend="win32")
        for window in desktop.windows():
            try:
                if not (window.class_name() == "#32770" and window.process_id() in app_pids
                        and window.is_visible()):
                    continue
                # 가끔 방금 닫힌 #32770 핸들이 열거에 잠깐 남는다. 컨트롤 트리까지
                # 한 번에 읽을 수 있는 대화상자만 실제 후보로 본다.
                edits = [c for c in window.descendants(class_name="Edit")]
                buttons = [c for c in window.descendants() if c.class_name() == "Button"]
                if edits and buttons:
                    return edits, buttons
            except Exception:
                continue
        return None

    while time.monotonic() < deadline:
        try:
            found = controls()
            if found is None:
                time.sleep(0.2)
                continue
            edits, buttons = found
            edit_handle = int(edits[-1].handle)
            select = None
            for button in buttons:
                try:
                    text = button.window_text()
                except Exception:
                    text = ""
                if text in ("폴더 선택", "Select Folder"):
                    select = button
                    break
            if select is None:
                candidates = []
                for button in buttons:
                    try:
                        text = button.window_text()
                    except Exception:
                        continue
                    if text not in ("취소", "Cancel") and "도움" not in text:
                        candidates.append(button)
                select = candidates[0] if candidates else None
            if select is None:
                raise StepFailure("폴더 선택 단추를 찾지 못했습니다")
            select_handle = int(select.handle)
            user32.SendMessageW(edit_handle, 0x000C, 0, str(target))      # WM_SETTEXT
            time.sleep(0.2)
            user32.SendMessageW(select_handle, 0x00F5, 0, 0)             # BM_CLICK
            page.wait_for_function(
                """expected => document.getElementById('setPath').value === expected""",
                arg=str(target), timeout=max(1000, int((deadline - time.monotonic()) * 1000)),
            )
            return
        except Exception as exc:
            last_error = exc
            time.sleep(0.25)
    detail = f": {type(last_error).__name__}: {last_error}" if last_error else ""
    raise StepFailure("폴더 선택 대화상자를 자동으로 완료하지 못했습니다" + detail)


class LocalMediaServer:
    def __init__(self, directory: Path):
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))
        self.server = socketserver.ThreadingTCPServer(("0.0.0.0", 0), handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = int(self.server.server_address[1])

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return str(sock.getsockname()[0])
    except OSError:
        return "192.168.219.102"


def close_modal(page):
    page.evaluate("() => { if(document.getElementById('ovPaste').classList.contains('on')) closePaste(); }")


def run_step(checks: Checklist, area: str, item: str, func, *, evidence: str = ""):
    try:
        details = func()
        checks.add(area, item, "PASS", str(details or ""), evidence)
        return True
    except Exception as exc:
        checks.add(area, item, "FAIL", f"{type(exc).__name__}: {exc}", evidence)
        return False


def download_and_verify(page, save_dir: Path, url: str, expected: str, *,
                        audio: bool = False, fmt: str | None = None,
                        timeout: int = 300000, analysis_timeout: int = 90000) -> tuple[str, dict, dict]:
    job_id, analysis = start_download(
        page, url, fmt=fmt, audio=audio, analysis_timeout=analysis_timeout)
    job = wait_job_terminal(page, job_id, timeout=timeout)
    require(job is not None, "다운로드 항목이 사라졌습니다")
    require(job["status"] == "done", f"다운로드 실패: {job['status']} / {job['statusText']}")
    media = verify_media(output_path(save_dir, job), expected)
    return job_id, job, media


def run_core(driver: Driver, checks: Checklist):
    area = "실사용"
    save_dir = ensure_dir(driver.run_root / "downloads" / "core-alt")
    hold_dir = ensure_dir(driver.run_root / "downloads" / "held")
    media_info: dict[str, dict] = {}
    jobs: dict[str, dict] = {}

    app = AppInstance(driver, "core-1", kind="exe", preseed_ffmpeg=True, profile_key="core")
    app.launch()
    try:
        accepted = accept_tos(app.page)
        shot = app.shot("01-first-run")
        run_step(checks, area, "첫 실행과 이용 안내", lambda: (
            require(accepted, "이용 안내가 첫 실행에 표시되지 않았습니다"),
            require(page_state(app.page)["title"] == APP_TITLE, "앱 창 제목이 다릅니다"),
            "이용 안내 표시 후 확인으로 닫힘")[2], evidence=shot)
        run_step(checks, area, "FFmpeg 준비(해시 pin cache)", lambda: (
            wait_ffmpeg_ready(app.page),
            "앱 pin과 같은 FFmpeg 실행 파일 검증·smoke test 통과")[1])

        def banner_check():
            data = app.page.evaluate(
                """() => {
                    const bar = document.querySelector('.adbar');
                    const img = document.querySelector('.ad-img');
                    const tag = document.querySelector('.adtag');
                    return {visible: !!(bar && bar.getClientRects().length), tag: tag?.textContent || '',
                            img: img ? {src: img.src, complete: img.complete, width: img.naturalWidth, height: img.naturalHeight} : null,
                            label: bar?.getAttribute('aria-label') || ''};
                }"""
            )
            require(data["visible"], "OFFCUT 배너가 보이지 않습니다")
            require(data["tag"] == "AD", "AD 표시가 없습니다")
            require(data["img"] and data["img"]["complete"] and data["img"]["width"] > 0,
                    "배너 그림이 로드되지 않았습니다")
            require(data["img"]["src"].endswith("banner.png"), "배너 그림이 앱 번들 파일이 아닙니다")
            return f"번들 banner.png {data['img']['width']}×{data['img']['height']}, AD 표시 확인"
        shot = app.shot("02-banner")
        run_step(checks, area, "OFFCUT 배너와 AD 표시", banner_check, evidence=shot)

        run_step(checks, area, "저장 폴더 바꾸기", lambda: (
            choose_folder_native(app.page, save_dir),
            f"네이티브 폴더 선택 대화상자로 변경: {save_dir}")[1])
        close_modal(app.page)
        app.page.evaluate("() => { if(document.getElementById('ovSettings').classList.contains('on')) closeSettings(); }")

        server = LocalMediaServer(ROOT / "tests" / "fixtures")
        try:
            local_url = f"http://{lan_ip()}:{server.port}/update-smoke.mp4"
            with urllib.request.urlopen(local_url, timeout=5) as response:
                require(response.status == 200, "로컬 시험 영상을 HTTP로 서빙하지 못했습니다")

            def local_url_check():
                inject_link_and_open(app.page, local_url)
                result = wait_analysis(app.page, timeout=15000)
                close_modal(app.page)
                require(not result["ok"], "개인망/로컬 주소가 받아들여졌습니다")
                text = result["cause"] + " " + result["fix"] + " " + result["detail"]
                require("내부" in text or "로컬" in text or "공개" in text,
                        f"로컬 주소 거부 안내가 아닙니다: {text}")
                return f"서빙은 200이었지만 공개 인터넷 주소 검증이 차단: {result['cause']}"
            run_step(checks, area, "직접 만든 로컬 영상 주소 처리", local_url_check)
        finally:
            server.close()

        def mp4_step():
            job_id, job, media = download_and_verify(
                app.page, save_dir, W3C_MP4, "mp4", fmt=FMT_MP4, timeout=240000)
            jobs["w3c-mp4"] = job
            media_info["w3c-mp4"] = media
            return f"{job['file']} / {media['bytes']:,} bytes / {media['duration']:.1f}s"
        run_step(checks, area, "공개 비유튜브 MP4 끝까지 받기", mp4_step)

        def mkv_step():
            job_id, job, media = download_and_verify(
                app.page, save_dir, W3C_MP4, "mkv", fmt=FMT_MKV, timeout=240000)
            jobs["w3c-mkv"] = job
            media_info["w3c-mkv"] = media
            return f"{job['file']} / {media['bytes']:,} bytes / container={media['format']}"
        run_step(checks, area, "공개 비유튜브 MKV 변환 끝까지 받기", mkv_step)

        def mp3_step():
            job_id, job, media = download_and_verify(
                app.page, save_dir, W3C_MP4, "mp3", audio=True, timeout=240000)
            jobs["w3c-mp3"] = job
            media_info["w3c-mp3"] = media
            return f"{job['file']} / {media['bytes']:,} bytes / codec=mp3"
        run_step(checks, area, "공개 비유튜브 MP3 변환 끝까지 받기", mp3_step)

        youtube_results = []
        for label, kwargs in (
            ("YouTube 짧은 영상 MP4", {"fmt": FMT_MP4, "expected": "mp4"}),
            ("YouTube 짧은 영상 MKV", {"fmt": FMT_MKV, "expected": "mkv"}),
            ("YouTube 짧은 영상 MP3", {"audio": True, "expected": "mp3"}),
        ):
            def yt_step(kwargs=kwargs):
                job_id, job, media = download_and_verify(
                    app.page, save_dir, YOUTUBE_SHORT, kwargs["expected"],
                    audio=kwargs.get("audio", False), fmt=kwargs.get("fmt"),
                    timeout=360000, analysis_timeout=120000)
                jobs[label] = job
                media_info[label] = media
                return f"{job['file']} / {media['bytes']:,} bytes / {media['duration']:.1f}s"
            youtube_results.append(run_step(checks, area, label, yt_step))

        def engine_error_probe():
            app.page.evaluate("() => openSettings()")
            app.page.evaluate("() => document.getElementById('engineRefresh').click()")
            app.page.wait_for_function(
                "() => S.engineBusy === false && document.getElementById('engineMsg').textContent.length > 0",
                timeout=30000)
            msg = app.page.evaluate("document.getElementById('engineMsg').textContent")
            app.page.evaluate("() => closeSettings()")
            return f"프로덕션 채널 응답: {msg}"
        run_step(checks, area, "프로덕션 엔진 채널 수동 새로 고침 실패 안내", engine_error_probe)

        def update_check():
            app.page.evaluate("() => openSettings()")
            app.page.evaluate("() => document.getElementById('toast').classList.remove('on')")
            app.page.evaluate("() => document.getElementById('setUpdateCheck').click()")
            app.page.wait_for_function(
                "() => document.getElementById('toast').classList.contains('on')",
                timeout=30000)
            text = app.page.evaluate("document.getElementById('toast').textContent")
            app.page.evaluate("() => closeSettings()")
            require("최신" in text or "v1.11.9" in text, f"최신 상태 안내가 아닙니다: {text}")
            return text
        run_step(checks, area, "수동 업데이트 확인(현재 최신)", update_check)

        def update_render_probe():
            app.page.evaluate(
                """() => updateAvailable('9.99.99', 'https://github.com/gyqls051-arch/ssakssak-downloader/releases/tag/v9.99.99', 'UI 렌더링 시험용 메모', false)"""
            )
            visible = app.page.evaluate(
                """() => ({
                    bar: document.getElementById('updBar').classList.contains('on'),
                    modal: document.getElementById('ovUpdate').classList.contains('on'),
                    text: document.getElementById('updText').textContent,
                    version: document.getElementById('updModalVer').textContent,
                })"""
            )
            shot2 = app.shot("03-update-render")
            app.page.evaluate("() => { closeUpdateModal(); document.getElementById('updBar').classList.remove('on'); }")
            require(visible["bar"] and visible["modal"], "업데이트 배너/모달이 렌더링되지 않았습니다")
            return "실제 새 버전이 없어 JS 함수 주입으로 렌더링만 확인: " + visible["text"]
        run_step(checks, area, "업데이트 알림 렌더링", update_render_probe)
        app.shot("04-before-restart")
    finally:
        app.close()

    # 첫 완료 MP4를 잠시 옮겨 두어 재시작 뒤 '파일 없음 → 다시 받기'를 시험한다.
    mp4_job = jobs.get("w3c-mp4")
    moved_file = None
    if mp4_job:
        original = output_path(save_dir, mp4_job)
        if original.exists():
            moved_file = hold_dir / original.name
            shutil.move(str(original), str(moved_file))

    # 재시작 1: 목록/설정 유지 + 다시 받기
    app = AppInstance(driver, "core-2", kind="exe", preseed_ffmpeg=True, profile_key="core")
    app.launch()
    retried_job = None
    try:
        accept_tos(app.page)
        wait_ffmpeg_ready(app.page)

        def restart1_state():
            state = page_state(app.page)
            require(state["saveDir"] == str(save_dir), f"저장 폴더가 유지되지 않았습니다: {state['saveDir']}")
            require(not state["tos"].endswith("on"), "이용 안내가 다시 표시되었습니다")
            require(len(state["jobs"]) >= 4, f"다운로드 목록이 유지되지 않았습니다: {len(state['jobs'])}")
            missing = [j for j in state["jobs"].values() if j["status"] == "done" and not j["fileExists"]]
            require(bool(missing), "옮겨 둔 파일이 누락 상태로 표시되지 않았습니다")
            return f"목록 {len(state['jobs'])}개, 저장 폴더 유지, 누락 파일 {len(missing)}개 인식"
        run_step(checks, area, "완전 재시작 1/3 — 목록·설정·누락 파일 유지", restart1_state)

        if mp4_job:
            def retry_step():
                missing_id = app.page.evaluate(
                    """() => Object.entries(S.jobs).find(([id,j]) => j.status === 'done' && j.fileExists === false)?.[0] || ''"""
                )
                require(bool(missing_id), "다시 받을 누락 항목이 없습니다")
                before = set(app.page.evaluate("Object.keys(S.jobs)"))
                app.page.evaluate(
                    """id => document.querySelector(`[data-act="retry"][data-id="${id}"]`).click()""",
                    missing_id,
                )
                analysis = wait_analysis(app.page, timeout=90000)
                require(analysis["ok"], f"다시 받기 분석 실패: {analysis['cause']}")
                new_id = confirm_modal_download(app.page)
                job = wait_job_terminal(app.page, new_id, timeout=240000)
                require(job and job["status"] == "done", f"다시 받기 실패: {job and job['statusText']}")
                verify_media(output_path(save_dir, job), "mp4")
                nonlocal_after = set(app.page.evaluate("Object.keys(S.jobs)"))
                require(new_id not in before, "새 다운로드가 시작되지 않았습니다")
                globals()["_qa_retried_job"] = job
                return f"누락 항목 재분석 후 재다운로드 완료: {job['file']}"
            run_step(checks, area, "다시 받기", retry_step)
            retried_job = globals().pop("_qa_retried_job", None)
        app.shot("05-restart-1")
    finally:
        app.close()

    # 재시작 2: 큰 YouTube 다운로드 취소
    app = AppInstance(driver, "core-3", kind="exe", preseed_ffmpeg=True, profile_key="core")
    app.launch()
    try:
        accept_tos(app.page)
        wait_ffmpeg_ready(app.page)

        def restart2_state():
            state = page_state(app.page)
            require(state["saveDir"] == str(save_dir), "저장 폴더가 두 번째 재시작에서 유지되지 않았습니다")
            require(len(state["jobs"]) >= 4, "목록이 두 번째 재시작에서 유지되지 않았습니다")
            if retried_job:
                require(any(j.get("file") == retried_job.get("file") and j["status"] == "done"
                            for j in state["jobs"].values()), "다시 받은 항목이 완료로 유지되지 않았습니다")
            return f"목록 {len(state['jobs'])}개와 설정 유지"
        run_step(checks, area, "완전 재시작 2/3 — 목록·설정 유지", restart2_state)

        def cancel_step():
            job_id, _analysis = start_download(
                app.page, YOUTUBE_LARGE, fmt=FMT_MP4, analysis_timeout=120000)
            page = app.page
            try:
                page.wait_for_function(
                    """id => S.jobs[id] && ['downloading', 'retry', 'merging', 'queued'].includes(S.jobs[id].status)""",
                    arg=job_id, timeout=30000)
            except PlaywrightTimeoutError:
                pass
            time.sleep(1.0)
            state = job_snapshot(page, job_id)
            require(state and state["status"] in ("queued", "downloading", "retry", "merging"),
                    f"취소 전 활성 상태가 아닙니다: {state and state['status']}")
            page.evaluate(
                """id => document.querySelector(`[data-act="remove"][data-id="${id}"]`).click()""",
                job_id,
            )
            page.wait_for_function("() => document.getElementById('ovStop').classList.contains('on')", timeout=10000)
            page.evaluate("() => confirmStop()")
            page.wait_for_function("id => !S.jobs[id]", arg=job_id, timeout=30000)
            partial = list(save_dir.glob("**/*.part")) + list(save_dir.glob("**/*.part-Frag*"))
            require(not partial, f"취소 후 .part 파일이 남았습니다: {partial[:3]}")
            return f"활성 상태({state['status']})에서 확인 후 중단, 목록과 임시 파일 정리"
        run_step(checks, area, "큰 YouTube 다운로드 취소", cancel_step)
        app.shot("06-restart-2")
    finally:
        app.close()

    # 재시작 3: 유지 확인 후 완료 목록 지우기
    app = AppInstance(driver, "core-4", kind="exe", preseed_ffmpeg=True, profile_key="core")
    app.launch()
    try:
        accept_tos(app.page)
        wait_ffmpeg_ready(app.page)

        def restart3_state():
            state = page_state(app.page)
            require(state["saveDir"] == str(save_dir), "저장 폴더가 세 번째 재시작에서 유지되지 않았습니다")
            require(len(state["jobs"]) >= 4, "목록이 세 번째 재시작에서 유지되지 않았습니다")
            return f"목록 {len(state['jobs'])}개와 설정 유지"
        run_step(checks, area, "완전 재시작 3/3 — 목록·설정 유지", restart3_state)

        def clear_step():
            before_files = {p.name: p.stat().st_size for p in save_dir.iterdir() if p.is_file()}
            done_count = app.page.evaluate("Object.values(S.jobs).filter(j => j.status === 'done').length")
            require(done_count > 0, "지울 완료 항목이 없습니다")
            app.page.evaluate("() => document.querySelector('.rail .clear').click()")
            app.page.wait_for_function("() => document.getElementById('ovClear').classList.contains('on')", timeout=10000)
            app.page.evaluate("() => confirmClear()")
            app.page.wait_for_function("() => Object.values(S.jobs).every(j => j.status !== 'done')", timeout=30000)
            after_files = {p.name: p.stat().st_size for p in save_dir.iterdir() if p.is_file()}
            require(before_files == after_files, "목록을 지우는 동안 저장 파일이 바뀌거나 삭제되었습니다")
            return f"완료 항목 {done_count}개 제거, 저장 파일 {len(after_files)}개는 그대로"
        run_step(checks, area, "완료 목록 지우기(파일 보존)", clear_step)
        app.shot("07-restart-3-clear")
    finally:
        app.close()

    checks.add(area, "실사용 시나리오 종료", "INFO",
               "MP4/MKV/MP3, YouTube, 취소, 다시 받기, 목록 지우기, 3회 재시작 시나리오 종료")


def run_faults(driver: Driver, checks: Checklist):
    area = "네트워크 실패"

    def exe_dead_proxy():
        app = AppInstance(driver, "fault-exe-offline", kind="exe", preseed_ffmpeg=False, dead_proxy=True)
        app.launch()
        try:
            accept_tos(app.page)
            time.sleep(6)
            state = page_state(app.page)
            responsive = app.page.evaluate("1 + 1") == 2
            shot = app.shot("offline")
            require(responsive, "UI가 응답하지 않습니다")
            require("ffmpeg" in state["ffText"].lower() or "FFmpeg" in state["ffText"],
                    f"FFmpeg 실패 안내가 없습니다: {state['ffText']}")
            return f"프로덕션 exe가 dead proxy 환경에서도 UI 응답, FFmpeg 안내: {state['ffText']}"
        finally:
            app.close()
    run_step(checks, area, "프로덕션 exe — 인터넷 없이 켜기", exe_dead_proxy)

    def source_offline():
        app = AppInstance(driver, "fault-source-offline", kind="source", preseed_ffmpeg=False, net_mode="offline")
        app.launch()
        try:
            accept_tos(app.page)
            time.sleep(5)
            state = page_state(app.page)
            require(app.page.evaluate("document.readyState") == "complete", "문서가 준비되지 않았습니다")
            require("on" in state["ffNote"], "오프라인 FFmpeg 안내 막대가 표시되지 않았습니다")
            return f"소스 DNS offline 주입에서 UI 유지: {state['ffText']}"
        finally:
            app.close()
    run_step(checks, area, "소스 실행 — DNS 오프라인에서 켜기", source_offline)

    def source_operator_blocked():
        app = AppInstance(driver, "fault-source-operators", kind="source", preseed_ffmpeg=False,
                          net_mode="operator-blocked")
        app.launch()
        try:
            accept_tos(app.page)
            time.sleep(5)
            state = page_state(app.page)
            require(app.page.evaluate("document.readyState") == "complete", "문서가 준비되지 않았습니다")
            require("on" in state["ffNote"], "GitHub 차단 시 FFmpeg 안내가 표시되지 않았습니다")
            return f"GitHub/raw/offcut DNS 실패를 주입해도 UI 유지: {state['ffText']}"
        finally:
            app.close()
    run_step(checks, area, "홈페이지·GitHub 응답 불가에서 켜기", source_operator_blocked)
    checks.add(area, "네트워크 실패 시험 한계", "INFO",
               "앱의 public-IP socket pinning이 localhost proxy를 거부하므로 exe에서는 dead proxy로만 단절을 재현했고, 호스트 선택형 차단은 source bootstrap DNS 주입으로 보완했습니다.")


def main_literal(name: str):
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"), filename="main.py")
    for node in tree.body:
        target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else None
        if isinstance(target, ast.Name) and target.id == name:
            return ast.literal_eval(node.value)
    raise KeyError(name)


def http_status(url: str) -> tuple[int, str]:
    import urllib.error
    request = urllib.request.Request(url, headers={"Range": "bytes=0-0", "User-Agent": "SsakQA/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return int(response.status), str(response.geturl())
    except urllib.error.HTTPError as exc:
        return int(exc.code), str(exc.url)


def run_publication_probes(checks: Checklist):
    area = "공개 채널"
    mirror_url = str(main_literal("FFMPEG_ARCHIVE_URL"))
    engine_url = "https://raw.githubusercontent.com/gyqls051-arch/ssakssak-downloader/main/updates/engine.json"
    stable_url = "https://raw.githubusercontent.com/gyqls051-arch/ssakssak-downloader/main/updates/stable.json"
    version_url = "https://raw.githubusercontent.com/gyqls051-arch/ssakssak-downloader/main/version.json"

    ffmpeg_status, ffmpeg_final = http_status(mirror_url)
    if ffmpeg_status in (200, 206):
        checks.add(area, "pinned FFmpeg mirror 자산", "PASS", f"HTTP {ffmpeg_status}")
    else:
        checks.add(area, "pinned FFmpeg mirror 자산", "FAIL",
                   f"HTTP {ffmpeg_status}: {mirror_url} — 새 설치는 FFmpeg를 받을 수 없습니다")

    engine_status, _ = http_status(engine_url)
    if engine_status in (200, 206):
        checks.add(area, "수동 엔진 서명 채널", "PASS", f"HTTP {engine_status}")
    else:
        checks.add(area, "수동 엔진 서명 채널", "FAIL",
                   f"HTTP {engine_status}: production updates/engine.json 부재. 배포 키/push 권한 없이는 production-identical 갱신 시험 불가")

    for label, url in (("업데이트 stable.json", stable_url), ("업데이트 version.json", version_url)):
        status, _final = http_status(url)
        checks.add(area, label, "PASS" if status in (200, 206) else "FAIL", f"HTTP {status}")

    zip_seed = DEFAULT_QA_ROOT / "ffmpeg-n9.1.zip"
    if zip_seed.is_file():
        zip_hash = sha256_file(zip_seed)
        exe_hash = sha256_file(DEFAULT_FFMPEG_SEED) if DEFAULT_FFMPEG_SEED.is_file() else "missing"
        checks.add(area, "업스트림 FFmpeg pin 대조", "INFO",
                   f"upstream ZIP sha256={zip_hash}; extracted exe sha256={exe_hash}")


def wait_engine_terminal(page, timeout: int = 120000) -> dict:
    page.wait_for_function(
        "() => S.engineBusy === false && document.getElementById('engineMsg').textContent.length > 0",
        timeout=timeout,
    )
    return page.evaluate(
        """() => ({
            message: document.getElementById('engineMsg').textContent,
            line: document.getElementById('engineLine').textContent,
            engine: S.engine,
        })"""
    )


def run_engine(driver: Driver, checks: Checklist):
    area = "엔진 새로 고침"
    save_dir = driver.run_root / "downloads" / "engine"
    ensure_dir(save_dir)

    app = AppInstance(driver, "engine-1", kind="source", preseed_ffmpeg=True,
                      engine_fixture=driver.fixture_dir, profile_key="engine")
    refreshed_job = None
    restored_job = None
    try:
        app.launch()
        accept_tos(app.page)
        wait_ffmpeg_ready(app.page)

        def initial_engine_state():
            engine = app.page.evaluate("S.init.engine")
            require(engine["active_source"] == "bundled", f"처음 엔진이 번들이 아닙니다: {engine}")
            require(engine["active_version"] == "2026.12.12", f"번들 버전이 다릅니다: {engine}")
            return f"처음 상태: {engine['active_source']} {engine['active_version']}"
        run_step(checks, area, "처음 실행은 번들 엔진", initial_engine_state)

        # 저장 폴더는 기본 폴더가 아니라 QA 폴더로 바꾼다.
        choose_folder_native(app.page, save_dir)
        app.page.evaluate("() => closeSettings()")

        def refresh_step():
            app.page.evaluate("() => openSettings()")
            before_files = len(list(save_dir.glob("**/*"))) if save_dir.exists() else 0
            app.page.evaluate("() => document.getElementById('engineRefresh').click()")
            result = wait_engine_terminal(app.page, timeout=180000)
            pending = result["engine"].get("pending_version")
            require(pending == "2026.12.12.1", f"다음 실행 엔진이 연결되지 않았습니다: {result}")
            require("다시 시작" in result["message"] or "끝났습니다" in result["message"],
                    f"완료 안내가 아닙니다: {result['message']}")
            after_files = len(list(save_dir.glob("**/*"))) if save_dir.exists() else 0
            require(before_files == after_files, "엔진 교체가 다운로드 폴더를 바꿨습니다")
            return f"QA 서명 fixture 설치·probe·활성화: {result['message']} / pending={pending}"
        run_step(checks, area, "QA 서명 엔진으로 수동 새로 고침", refresh_step)
        app.page.evaluate("() => closeSettings()")
    finally:
        app.close()

    # 새 엔진으로 재시작하고 실제 다운로드
    app = AppInstance(driver, "engine-2", kind="source", preseed_ffmpeg=True,
                      engine_fixture=driver.fixture_dir, profile_key="engine")
    try:
        app.launch()
        accept_tos(app.page)
        wait_ffmpeg_ready(app.page)

        def refreshed_boot():
            engine = app.page.evaluate("S.init.engine")
            require(engine["active_source"] == "refreshed", f"갱신 엔진으로 부팅하지 않았습니다: {engine}")
            require(engine["active_version"] == "2026.12.12.1", f"갱신 엔진 버전이 다릅니다: {engine}")
            require(not engine["boot_failed"], "엔진 부팅 실패 플래그가 있습니다")
            return f"재시작 후 active={engine['active_source']} {engine['active_version']}"
        run_step(checks, area, "새 엔진으로 재시작", refreshed_boot)

        def refreshed_download():
            nonlocal_ref = {}
            job_id, job, media = download_and_verify(
                app.page, save_dir, W3C_MP4, "mp4", fmt=FMT_MP4, timeout=240000)
            globals()["_qa_refreshed_job"] = job
            return f"새 엔진으로 실제 다운로드 완료: {job['file']} ({media['bytes']:,} bytes)"
        run_step(checks, area, "새 엔진 적용 후 실제 다운로드", refreshed_download)
        refreshed_job = globals().pop("_qa_refreshed_job", None)

        def restore_step():
            app.page.evaluate("() => openSettings()")
            enabled = app.page.evaluate("!document.getElementById('engineRestore').disabled")
            require(enabled, "처음 엔진으로 되돌리기 단추가 비활성화되어 있습니다")
            app.page.evaluate("() => document.getElementById('toast').classList.remove('on')")
            app.page.evaluate("() => document.getElementById('engineRestore').click()")
            app.page.wait_for_function(
                "() => document.getElementById('toast').classList.contains('on')", timeout=15000)
            toast = app.page.evaluate("document.getElementById('toast').textContent")
            require("다시 시작" in toast or "처음 엔진" in toast, f"되돌리기 안내가 아닙니다: {toast}")
            app.page.evaluate("() => closeSettings()")
            return toast
        run_step(checks, area, "처음 엔진으로 되돌리기", restore_step)
    finally:
        app.close()

    # 번들 엔진으로 되돌아온 뒤 실제 다운로드
    app = AppInstance(driver, "engine-3", kind="source", preseed_ffmpeg=True,
                      engine_fixture=driver.fixture_dir, profile_key="engine")
    try:
        app.launch()
        accept_tos(app.page)
        wait_ffmpeg_ready(app.page)

        def restored_boot():
            engine = app.page.evaluate("S.init.engine")
            require(engine["active_source"] == "bundled", f"번들로 되돌아오지 않았습니다: {engine}")
            require(engine["active_version"] == "2026.12.12", f"번들 버전이 다릅니다: {engine}")
            return f"되돌린 뒤 active={engine['active_source']} {engine['active_version']}"
        run_step(checks, area, "번들 엔진으로 재시작", restored_boot)

        def restored_download():
            job_id, job, media = download_and_verify(
                app.page, save_dir, W3C_MP4, "mp3", audio=True, timeout=240000)
            globals()["_qa_restored_job"] = job
            return f"번들 복귀 후 실제 MP3 다운로드 완료: {job['file']} ({media['bytes']:,} bytes)"
        run_step(checks, area, "처음 엔진 복귀 후 실제 다운로드", restored_download)
        restored_job = globals().pop("_qa_restored_job", None)
    finally:
        app.close()

    checks.add(area, "엔진 시나리오 종료", "INFO",
               "QA 전용 서명/엔드포인트로 양방향 시험. 실제 프로덕션 updates/engine.json 은 현재 404라는 별도 착안점이 있습니다.")


def prepare_fixture(fixture_dir: Path) -> Path:
    if (fixture_dir / "fixture.json").is_file():
        return fixture_dir
    ensure_dir(fixture_dir)
    subprocess.run(
        [str(VENV_PYTHON), str(ROOT / "qa" / "engine_fixture.py"), "--out", str(fixture_dir)],
        cwd=ROOT, check=True, timeout=120)
    return fixture_dir


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", choices=["core", "faults", "engine", "all"], default="all")
    parser.add_argument("--run-root", type=Path, default=None)
    parser.add_argument("--exe", type=Path, default=DEFAULT_EXE)
    parser.add_argument("--ffmpeg-seed", type=Path, default=DEFAULT_FFMPEG_SEED)
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    args = parser.parse_args()

    run_root = args.run_root or (DEFAULT_QA_ROOT / "runs" / f"{now_stamp()}-{os.getpid()}")
    checks = Checklist(CHECKLIST_PATH, run_root)
    checks.add("환경", "QA harness 시작", "INFO",
               f"exe={args.exe} / run_root={run_root}")
    if enum_app_window_pids():
        checks.add("환경", "기존 앱 창", "FAIL",
                   "같은 제목의 앱 창이 이미 열려 있어 single-instance 때문에 QA를 시작하지 않았습니다")
        return 2

    prepare_fixture(args.fixture)
    exit_code = 0
    with Driver(run_root, args.exe, args.ffmpeg_seed, args.fixture) as driver:
        try:
            run_publication_probes(checks)
            if args.scenario in ("core", "all"):
                run_core(driver, checks)
            if args.scenario in ("faults", "all"):
                run_faults(driver, checks)
            if args.scenario in ("engine", "all"):
                run_engine(driver, checks)
        except Exception as exc:
            exit_code = 1
            checks.add("하네스", "치명적 중단", "FAIL",
                       f"{type(exc).__name__}: {exc}\n{traceback.format_exc()[-1200:]}")
        finally:
            for pid in enum_app_window_pids():
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    failed = sum(1 for entry in checks.entries if entry["status"] == "FAIL")
    checks.add("요약", "기능표 완성", "INFO", f"FAIL {failed}건 / 전체 {len(checks.entries)}개 항목")
    return 1 if failed or exit_code else 0


if __name__ == "__main__":
    raise SystemExit(main())
