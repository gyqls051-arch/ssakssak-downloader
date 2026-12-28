"""Install, start, close, reinstall and remove the built app on a real Windows desktop.

Usage: python tests/windows/install_check.py <setup.exe>
The started app is read and pressed through Windows UI Automation (ui_drive.ps1).
"""
import ctypes
import hashlib
import json
import os
import subprocess
import sys
import time
import winreg
from ctypes import wintypes
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
KEY = (r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
       r"\{B4C1E7D2-5A83-4F6E-9C21-7E0D34A8F5B9}_is1")
EXE = "SsakSsakKimchiDownloader.exe"
TITLE = "싹싹다운로더"
DATA = Path(os.environ["LOCALAPPDATA"]) / "SsakSsakKimchiDownloader"
FFMPEG_SIZE = 138044928
FIXTURE = ("https://raw.githubusercontent.com/gyqls051-arch/ssakssak-downloader/v1.12.1/"
           "tests/fixtures/update-smoke.mp4")
user32 = ctypes.WinDLL("user32", use_last_error=True)
failures: list[str] = []


def check(name: str, ok: bool, detail: object = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {name} | {detail}", flush=True)
    if not ok:
        failures.append(name)
    return ok


def windows() -> list[dict]:
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            title, cls = ctypes.create_unicode_buffer(512), ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, title, 512)
            user32.GetClassNameW(hwnd, cls, 256)
            pid, rect = wintypes.DWORD(), wintypes.RECT()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            found.append({"hwnd": hwnd, "title": title.value, "class": cls.value, "pid": pid.value,
                          "size": (rect.right - rect.left, rect.bottom - rect.top)})
        return True

    user32.EnumWindows(each, 0)
    return found


def dialog_text(hwnd) -> list[str]:
    texts = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(child, _):
        text = ctypes.create_unicode_buffer(2048)
        user32.GetWindowTextW(child, text, 2048)
        if text.value:
            texts.append(text.value)
        return True

    user32.EnumChildWindows(hwnd, each, 0)
    return texts


def run_silent(args: list[str], timeout: int = 240) -> int:
    process = subprocess.Popen(args)
    deadline = time.monotonic() + timeout
    while process.poll() is None:
        if time.monotonic() > deadline:
            for w in windows():
                print("  open window:", w, dialog_text(w["hwnd"]), flush=True)
            process.kill()
            return -999
        time.sleep(0.5)
    return process.returncode


def installed() -> dict | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as key:
            return {n: winreg.QueryValueEx(key, n)[0] for n in
                    ("InstallLocation", "DisplayVersion", "DisplayName", "QuietUninstallString")}
    except OSError:
        return None


def install(setup: Path, label: str) -> Path:
    log = Path(os.environ.get("RUNNER_TEMP", ".")) / "setup.log"
    code = run_silent([str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", f"/LOG={log}"])
    info = installed()
    exe = Path(info["InstallLocation"]) / EXE if info else Path("missing")
    if not check(f"{label}: installs", code == 0 and exe.is_file(), f"exit {code}, {info}"):
        print(log.read_text("utf-8", "replace")[-3000:] if log.is_file() else "no setup log")
        raise SystemExit(1)
    return exe


def drive(process, *args: str, timeout: int = 120) -> dict:
    done = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(HERE / "ui_drive.ps1"),
                           str(process.pid), *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)
    try:
        return json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": (done.stdout + done.stderr)[-600:]}


def read_window(process, wanted: str, seconds: float = 30) -> dict:
    """The page's text appears a moment after the first question, when Edge switches its accessibility on."""
    end = time.monotonic() + seconds
    state = drive(process, "state")
    while wanted not in state.get("texts", "") and time.monotonic() < end:
        time.sleep(1)
        state = drive(process, "state")
    return state


def start(exe: Path, label: str, stay: float = 20.0):
    began = time.monotonic()
    process = subprocess.Popen([str(exe)])
    window = None
    while time.monotonic() - began < 60 and window is None and process.poll() is None:
        window = next((w for w in windows() if w["pid"] == process.pid and w["title"] == TITLE), None)
        time.sleep(0.2)
    shown = time.monotonic() - began
    if not check(f"{label}: window appears", window is not None, f"{shown:.1f}s {window}"):
        print("  windows:", [(w, dialog_text(w["hwnd"])) for w in windows()])
        return process, None
    end = time.monotonic() + stay
    dialogs = []
    while time.monotonic() < end and process.poll() is None:
        dialogs += [(w["title"], dialog_text(w["hwnd"])) for w in windows()
                    if w["pid"] == process.pid and w["class"] == "#32770"]
        time.sleep(0.5)
    result = ctypes.c_size_t()
    alive = user32.SendMessageTimeoutW(window["hwnd"], 0, 0, 0, 2, 5000, ctypes.byref(result))
    check(f"{label}: stays up {stay:.0f}s without a dialog",
          process.poll() is None and bool(alive) and not dialogs, f"exit={process.poll()} dialogs={dialogs}")
    state = read_window(process, "링크 붙여넣기")
    check(f"{label}: interface is loaded", "링크 붙여넣기" in state.get("texts", ""), state)
    return process, window


def close(process, window, label: str) -> None:
    user32.PostMessageW(window["hwnd"], 0x0010, 0, 0)          # WM_CLOSE, as Alt+F4 does
    try:
        code = process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        code = None
        print("  windows:", [(w["title"], dialog_text(w["hwnd"])) for w in windows()], drive(process, "state"))
        process.kill()
    check(f"{label}: closes normally", code == 0, f"exit {code}")


def ui_download(process, kind: str, ffmpeg: Path) -> None:
    """Paste the repository's own 1 s test clip with the button, choose in the popup, open the saved file."""
    result = drive(process, "download", FIXTURE, kind)
    suffix = ".mp3" if kind == "audio" else ".mp4"
    end, saved = time.monotonic() + 90, []
    while time.monotonic() < end and not saved:
        saved = [p for p in (Path(os.environ["USERPROFILE"]) / "Downloads").rglob("*" + suffix)]
        time.sleep(0.5)
    time.sleep(2)
    text = subprocess.run([str(ffmpeg), "-hide_banner", "-i", str(saved[0])], capture_output=True, text=True,
                          encoding="utf-8", errors="replace").stderr if saved else ""
    lines = [line.strip()[:110] for line in text.splitlines() if "Duration" in line or "Stream #" in line]
    wanted = "Audio: mp3" in text and "Video: h264" not in text if kind == "audio" else "Video: h264" in text and "64x64" in text
    shown = drive(process, "state").get("texts", "")
    check(f"window: paste, popup, save {kind}", bool(saved) and wanted and "완료" in shown,
          f"{[str(p) for p in saved]} {lines} {result} after: {shown[:500]}")
    if not saved:
        print("  app log:", *(DATA / "app.log").read_text("utf-8", "replace").splitlines()[-15:], sep="\n    ")
    if kind == "video":         # the clip is 64x64 while the popup's choice says 1080p
        check("window: the row tells the real picture size", "64×64" in shown and "요청 화질보다 낮음" in shown,
              shown[shown.find("update-smoke"):][:200])


def log_errors() -> list[str]:
    path = DATA / "app.log"
    lines = path.read_text("utf-8", "replace").splitlines() if path.is_file() else ["no app.log"]
    return [line[:300] for line in lines if "[ERROR]" in line or "Traceback" in line or line == "no app.log"]


def shortcuts() -> list[str]:
    roots = [Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs",
             Path(os.environ["USERPROFILE"]) / "Desktop"]
    return [str(p) for root in roots if root.is_dir() for p in root.rglob("*.lnk") if TITLE in p.name]


def main() -> None:
    setup = Path(sys.argv[1]).resolve()
    print("setup:", setup.name, setup.stat().st_size, hashlib.sha256(setup.read_bytes()).hexdigest())
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "config.json").write_text(json.dumps({"tos_accepted": "2"}), encoding="utf-8")

    exe = install(setup, "first install")
    check("start menu shortcut", bool(shortcuts()), shortcuts())
    health = Path(os.environ.get("RUNNER_TEMP", ".")) / "health.json"
    code = run_silent([str(exe), "--self-test", str(health)], 120)
    found = json.loads(health.read_text("utf-8")) if health.is_file() else {}
    check("self test of the installed app", code == 0 and found.get("pot_server") is True
          and found.get("node_runtime") is True and found.get("engine") == "2026.12.12", f"exit {code} {found}")

    process, window = start(exe, "first start")
    if window:
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and not next(iter(DATA.glob("**/bin/ffmpeg.exe")), None):
            time.sleep(1)
        time.sleep(3)
        ffmpeg = next(iter(DATA.glob("**/ffmpeg.exe")), None)
        check("first start fetches FFmpeg", ffmpeg is not None and ffmpeg.stat().st_size == FFMPEG_SIZE,
              f"{ffmpeg} {ffmpeg.stat().st_size if ffmpeg else 0}")
        for kind in ("video", "audio"):
            ui_download(process, kind, ffmpeg)
        close(process, window, "first start")
    process, window = start(exe, "second start")
    if window:
        again = subprocess.run([str(exe)], timeout=30)
        same = [w for w in windows() if w["title"] == TITLE]
        check("a second copy only shows the first", again.returncode == 0 and len(same) == 1, len(same))
        close(process, window, "second start")

    exe = install(setup, "install over it")
    check("install over keeps the settings", (DATA / "config.json").is_file()
          and json.loads((DATA / "config.json").read_text("utf-8")).get("tos_accepted") == "2")
    process, window = start(exe, "start after install over", 5)
    if window:
        close(process, window, "start after install over")

    command = installed()["QuietUninstallString"]
    code = subprocess.run(command + " /SUPPRESSMSGBOXES /NORESTART", timeout=180).returncode
    deadline = time.monotonic() + 60
    while exe.exists() and time.monotonic() < deadline:
        time.sleep(0.5)
    time.sleep(3)
    left = [str(p.relative_to(exe.parent)) for p in exe.parent.rglob("*")][:20] if exe.parent.exists() else []
    check("uninstall removes the program", code == 0 and not exe.exists() and installed() is None and not left,
          f"exit {code}, left {left}")
    check("uninstall removes the shortcuts", not shortcuts(), shortcuts())
    check("uninstall keeps the user's data", (DATA / "config.json").is_file())

    exe = install(setup, "install once more")
    process, window = start(exe, "start after reinstall", 5)
    if window:
        close(process, window, "start after reinstall")
    check("no errors in the app log", not log_errors(), log_errors()[:10])
    print("FAILED:" if failures else "ALL PASSED", failures)
    raise SystemExit(bool(failures))


if __name__ == "__main__":
    main()
