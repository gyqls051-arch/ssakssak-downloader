"""Drive the app's real download functions end to end and check the saved files.

Usage: python tests/windows/features.py <folder with main.py>

Every media file is made here with the app's own FFmpeg and served from this machine. The app refuses local
addresses and that rule stays as it is (checked first). So only this script's network is simulated: the test
host name resolves to a public address, and connections to that address are handed to the local server.
"""
import contextlib
import ctypes
import http.server
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import uuid
from pathlib import Path

APP = Path(sys.argv[1]).resolve()
ROOT = Path(tempfile.mkdtemp(prefix="ssak-check-")).resolve()
SAVE = ROOT / "받은 영상 폴더"
MEDIA = ROOT / "media"
DATA = ROOT / "data"
for folder in (SAVE, MEDIA, DATA):
    folder.mkdir()
os.environ["SSAK_DOWNLOADER_CONFIG_DIR"] = str(DATA)
sys.argv[0] = str(Path(__file__).resolve())          # pywebview looks this folder up after the change of folder
sys.dont_write_bytecode = True
sys.path.insert(0, str(APP))
os.chdir(APP)
(DATA / "config.json").write_text(json.dumps({"save_dir": str(SAVE), "tos_accepted": "2"}), encoding="utf-8")

import main  # noqa: E402

HOST, PUBLIC_IP = "media.example.com", "93.184.216.34"
MP4, MKV = main.FORMAT_TABLE[0][0], main.FORMAT_TABLE[1][0]
Q = {height: label for label, height in main.QUALITY_TABLE}
COLORS = {360: "red", 480: "red", 720: "green", 1080: "blue", 2160: "yellow", 4320: "white"}
results: list[tuple[str, bool, str]] = []
requests: list[tuple[str, str, str]] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    results.append((name, bool(ok), str(detail)))
    print(f"[{'PASS' if ok else 'FAIL'}] {name} | {str(detail)[:900]}", flush=True)


# ---------------------------------------------------------------- simulated network
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".flv": "video/x-flv",
             ".flac": "audio/flac", ".m3u8": "application/vnd.apple.mpegurl", ".mpd": "application/dash+xml",
             ".ts": "video/mp2t", ".m4s": "video/iso.segment", ".html": "text/html; charset=utf-8",
             ".xml": "application/rss+xml; charset=utf-8", ".jpg": "image/jpeg"}

    def log_message(self, *_):
        pass

    def do_HEAD(self):
        self.answer(False)

    def do_GET(self):
        self.answer(True)

    def answer(self, body: bool) -> None:
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path).strip("/")
        wanted = self.headers.get("Range") or ""
        requests.append((self.command, path, wanted))
        mode, _, rest = path.partition("/")
        if mode not in ("slow", "cut", "half", "late"):
            mode, rest = "", path
        if mode == "late":
            time.sleep(1.0)
        # alias: "이름@실제파일" serves one file under any title
        real = MEDIA / (rest.rsplit("@", 1)[1] if "@" in rest else rest)
        if not real.is_file():
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        size = real.stat().st_size
        found = re.match(r"bytes=(\d+)-(\d*)", wanted)
        begin = int(found[1]) if found else 0
        end = min(int(found[2]) if found and found[2] else size - 1, size - 1)
        if begin >= size:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(206 if found else 200)
        self.send_header("Content-Type", self.TYPES.get(real.suffix, "application/octet-stream"))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - begin + 1))
        if found:
            self.send_header("Content-Range", f"bytes {begin}-{end}/{size}")
        self.end_headers()
        if not body:
            return
        stop = size // 2 if mode == "half" or mode == "cut" and not found else size
        with contextlib.suppress(OSError), open(real, "rb") as source:
            source.seek(begin)
            position = begin
            while position <= end and position < stop:
                chunk = source.read(min(65536, end + 1 - position, stop - position))
                self.wfile.write(chunk)
                position += len(chunk)
                if mode == "slow":
                    time.sleep(0.12)
        if position <= end:
            self.close_connection = True
            with contextlib.suppress(OSError):
                self.connection.shutdown(socket.SHUT_RDWR)


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
server.daemon_threads = True
threading.Thread(target=server.serve_forever, daemon=True).start()
PORT = server.server_address[1]
real_lookup, real_connect = socket.getaddrinfo, socket.socket.connect


def lookup(host, port, *args, **kwargs):
    if host == HOST:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, int(port or 80)))]
    return real_lookup(host, port, *args, **kwargs)


def connect(self, address):
    if isinstance(address, tuple) and address[0] == PUBLIC_IP:
        address = ("127.0.0.1", PORT)
    return real_connect(self, address)


def url(path: str) -> str:
    return f"http://{HOST}/" + urllib.parse.quote(path)


# ---------------------------------------------------------------- media helpers
FF = ""


def ff(*args: str, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run([FF, "-hide_banner", "-nostdin", *map(str, args)], capture_output=True, timeout=timeout)


def make(*args: str) -> None:
    done = ff("-y", "-loglevel", "error", *args)
    if done.returncode:
        raise RuntimeError(f"ffmpeg {args}: {done.stderr.decode('utf-8', 'replace')[-600:]}")


def look(path: Path) -> dict:
    """What FFmpeg sees in the file, plus a full decode."""
    text = ff("-i", path).stderr.decode("utf-8", "replace")
    length = re.search(r"Duration: (\d+):(\d+):([\d.]+)", text)
    video = re.search(r"Stream #[^\n]*Video: (\w+)(?![^\n]*attached pic)[^\n]*?, (\d{2,5})x(\d{2,5})", text)
    audio = re.search(r"Stream #[^\n]*Audio: (\w+)", text)
    title = re.search(r"(?im)^\s*title\s*: (.*)$", text)
    decoded = ff("-v", "error", "-i", path, "-map", "0:a?", "-map", "0:V?", "-f", "null", "-")
    return {"name": path.name, "bytes": path.stat().st_size,
            "seconds": round(int(length[1]) * 3600 + int(length[2]) * 60 + float(length[3]), 2) if length else 0,
            "video": video[1] if video else "", "size": (int(video[2]), int(video[3])) if video else (),
            "audio": audio[1] if audio else "", "cover": "attached pic" in text,
            "title": title[1].strip() if title else "",
            "decodes": decoded.returncode == 0 and not decoded.stderr.strip()}


def color(path: Path, at: float) -> str:
    raw = ff("-v", "error", "-ss", at, "-i", path, "-map", "0:V:0", "-frames:v", "1", "-vf", "scale=8:8",
             "-pix_fmt", "rgb24", "-f", "rawvideo", "-").stdout
    if len(raw) < 192:
        return "none"
    r, g, b = raw[96], raw[97], raw[98]
    names = {"red": (255, 0, 0), "green": (0, 128, 0), "blue": (0, 0, 255), "yellow": (255, 255, 0),
             "white": (255, 255, 255)}
    return min(names, key=lambda n: sum(abs(x - y) for x, y in zip(names[n], (r, g, b))))


def tone(path: Path) -> int:
    raw = ff("-v", "error", "-ss", "1", "-t", "1", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-").stdout
    values = memoryview(raw[:len(raw) // 2 * 2]).cast("h")
    return sum(1 for a, b in zip(values, values[1:]) if a < 0 <= b)


def video_hash(path: Path) -> str:
    """Hash of every decoded frame."""
    return ff("-v", "error", "-i", path, "-map", "0:V:0", "-f", "md5", "-").stdout.decode().strip()


ENC = ("-c:v", "libopenh264", "-g", "30", "-pix_fmt", "yuv420p")


def clip(name: str, w: int, h: int, seconds: float = 4, extra=ENC, shade: str = "", hz: int = 1000,
         audio=("-c:a", "aac", "-b:a", "128k")) -> None:
    make("-f", "lavfi", "-i", f"color=c={shade or COLORS[min(w, h)]}:s={w}x{h}:r=30:d={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency={hz}:sample_rate=48000:duration={seconds}", *extra, *audio, MEDIA / name)


def noisy(name: str, w: int, h: int, seconds: int, rate: str) -> None:
    make("-f", "lavfi", "-i", f"testsrc2=s={w}x{h}:r=30:d={seconds},noise=alls=60:allf=t",
         "-f", "lavfi", "-i", f"sine=frequency=1000:sample_rate=48000:duration={seconds}",
         *ENC, "-b:v", rate, "-c:a", "aac", MEDIA / name)


def prepare_media() -> None:
    for height, width in ((360, 640), (720, 1280), (1080, 1920)):
        clip(f"v{height}.mp4", width, height)
        clip(f"s{height}.mp4", height, width)
    clip("v2160.mp4", 3840, 2160, 2)
    clip("clip.flv", 640, 360, 3, extra=(*ENC, "-f", "flv"))
    clip("clip.m4v", 640, 360, 3)
    clip("vp9.webm", 1280, 720, 3, extra=("-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8"),
         audio=("-c:a", "libopus"))
    clip("v4320.webm", 7680, 4320, 0.5, extra=("-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8",
                                             "-row-mt", "1"), audio=("-c:a", "libopus"))
    noisy("big.mp4", 1280, 720, 12, "8M")
    noisy("small.mp4", 640, 360, 6, "2M")
    make("-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=14400", "-c:a", "flac", MEDIA / "long.flac")
    make("-f", "lavfi", "-i", "color=c=green:s=640x360:d=1", "-frames:v", "1", MEDIA / "cover.jpg")
    # DASH: pictures and sound are separate, as on the large sites
    for kind, prefix in (("wide", "v"), ("tall", "s")):
        make("-i", MEDIA / f"{prefix}360.mp4", "-i", MEDIA / f"{prefix}720.mp4", "-i", MEDIA / f"{prefix}1080.mp4",
             "-map", "0:v", "-map", "1:v", "-map", "2:v", "-map", "2:a", "-c", "copy", "-f", "dash",
             "-adaptation_sets", "id=0,streams=0,1,2 id=1,streams=3", "-seg_duration", "1",
             "-init_seg_name", f"{kind}-i$RepresentationID$.m4s", "-media_seg_name",
             f"{kind}-$RepresentationID$-$Number$.m4s", (MEDIA / f"{kind}.mpd").as_posix())
    # HLS: one playlist per quality
    lines = ["#EXTM3U"]
    for height, width, rate in ((360, 640, 500000), (720, 1280, 1500000), (1080, 1920, 3000000)):
        make("-i", MEDIA / f"v{height}.mp4", "-c", "copy", "-hls_time", "1", "-hls_list_size", "0",
             "-hls_segment_filename", MEDIA / f"h{height}_%d.ts", MEDIA / f"h{height}.m3u8")
        lines += [f'#EXT-X-STREAM-INF:BANDWIDTH={rate},RESOLUTION={width}x{height},CODECS="avc1.42c01f,mp4a.40.2"',
                  f"/h{height}.m3u8"]
    (MEDIA / "master.m3u8").write_text("\n".join(lines) + "\n", encoding="utf-8")


def page(name: str, title: str, body: str) -> None:
    (MEDIA / name).write_text(
        f'<!doctype html><html><head><meta charset="utf-8"><title>{title}</title>'
        f'<meta property="og:title" content="{title}"></head><body>{body}</body></html>', encoding="utf-8")


def described(name: str, title: str, media: str) -> None:
    """A page that describes its video the way search engines read it (JSON-LD): the title arrives unchanged."""
    (MEDIA / name).write_text('<!doctype html><html><head><meta charset="utf-8"><title>-</title>'
        '<script type="application/ld+json">' + json.dumps({
            "@context": "https://schema.org", "@type": "VideoObject", "name": title, "duration": "PT4S",
            "description": "-", "uploadDate": "2026-01-01", "contentUrl": url(media),
            "thumbnailUrl": url("cover.jpg")}) + "</script></head><body></body></html>", encoding="utf-8")


def feed(name: str, title: str, items: list[tuple[str, str]]) -> None:
    rows = "".join(f"<item><title>{t}</title><link>{url(p)}</link><guid>{url(p)}</guid></item>" for t, p in items)
    (MEDIA / name).write_text(f'<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>{title}'
                              f"</title>{rows}</channel></rss>", encoding="utf-8")


# ---------------------------------------------------------------- app helpers
class Window:
    """Stands in for the web view: keeps what the app sends to its screen."""
    def __init__(self):
        self.calls = []

    def evaluate_js(self, code):
        self.calls.append((time.monotonic(), code))


def new_api() -> "main.Api":
    api = main.Api()
    api._set_window(Window())
    return api


def job() -> str:
    return "d" + uuid.uuid4().hex


def status(api, jid: str) -> str:
    with api._state_lock:
        return (api._history_items.get(jid) or {}).get("status", "missing")


def finish(api, *ids: str, timeout: float = 180) -> list[str]:
    end = time.monotonic() + timeout
    while time.monotonic() < end and any(status(api, j) in main.HISTORY_ACTIVE_STATUSES or j in api._active
                                         for j in ids):
        time.sleep(0.05)
    return [status(api, j) for j in ids]


def begin(api, address: str, quality: str, fmt: str = MP4, playlist: bool = False) -> tuple[str, dict, dict]:
    found = api.analyze(address, job())
    if not found["ok"]:
        return "", found, {}
    jid = job()
    started = api.start_download(jid, address, quality, fmt, found["analysis_id"], playlist, False,
                                 found["title"], found["thumbnail"])
    return jid, found, started


def get(api, address: str, quality: str, fmt: str = MP4, playlist: bool = False, timeout: float = 180) -> dict:
    jid, found, started = begin(api, address, quality, fmt, playlist)
    if not jid or not started["ok"]:
        return {"status": "refused", "found": found, "started": started, "files": [], "item": {}, "id": jid}
    state = finish(api, jid, timeout=timeout)[0]
    return {"status": state, "found": found, "files": [Path(p) for p in api._job_files.get(jid, [])],
            "item": dict(api._history_items[jid]), "id": jid}


def brief(out: dict) -> dict:
    item = out["item"]
    return {"status": out["status"], "text": item.get("status_text"), "error": item.get("error_kind"),
            "warn": item.get("warn"), "found": {k: out["found"].get(k) for k in ("error", "meta") if out["found"].get(k)},
            "files": [p.name for p in out["files"]]}


def leftovers() -> list[str]:
    time.sleep(0.5)
    return [str(p.relative_to(ROOT)) for r in (DATA / "tmp", SAVE / main.WORKDIR_NAME) if r.exists() for p in r.rglob("*")]


TESTS = []


def test(function):
    TESTS.append(function)
    return function


# ---------------------------------------------------------------- tests
@test
def local_addresses_stay_refused(api):
    for address in (f"http://127.0.0.1:{PORT}/v360.mp4", f"http://localhost:{PORT}/v360.mp4", "http://192.168.0.1/a.mp4"):
        before = len(requests)
        found = api.analyze(address, job())
        check("local address refused " + address.split("/")[2].split(":")[0],
              not found["ok"] and len(requests) == before, found)


@test
def analysis_popup(api):
    described("info.html", "한글 영상 제목", "wide.mpd")
    found = api.analyze(url("info.html"), job())
    labels = found.get("qualities", [])
    check("popup shows the page's title", found.get("title") == "한글 영상 제목", found.get("title") or found)
    check("popup shows the length and best quality", found["ok"] and "0:04" in found.get("meta", "")
          and "1080p" in found.get("meta", ""), found.get("meta") or found)
    check("popup offers only existing qualities", labels == [Q[None], Q[1080], Q[720], Q[480], Q[360], Q[-1]], labels)


@test
def chosen_quality(api):
    for source, name in (("wide.mpd", "DASH"), ("master.m3u8", "HLS")):
        for height, width in ((360, 640), (720, 1280), (1080, 1920)):
            out = get(api, url(f"화질 시험 {name}@{source}"), Q[height])
            seen = look(out["files"][0]) if out["files"] else {}
            check(f"{name} {height}p is saved at {width}x{height}", bool(seen) and seen["size"] == (width, height)
                  and seen["video"] == "h264" and seen["audio"] == "aac" and abs(seen["seconds"] - 4) < 0.25
                  and seen["decodes"] and color(out["files"][0], 2) == COLORS[height]
                  and tone(out["files"][0]) in range(980, 1021) and not out["item"]["warn"],
                  seen or brief(out))
    out = get(api, url("최고화질@wide.mpd"), Q[None])
    seen = look(out["files"][0]) if out["files"] else {}
    check("best quality picks 1080p", seen.get("size") == (1920, 1080), seen or brief(out))


@test
def tall_video(api):
    for height, width in ((1080, 1920), (720, 1280)):
        out = get(api, url("쇼츠 세로 영상@tall.mpd"), Q[height])
        seen = look(out["files"][0]) if out["files"] else {}
        check(f"tall {height}p stays {height}x{width}", seen.get("size") == (height, width) and seen["decodes"]
              and color(out["files"][0], 2) == COLORS[height] and not out["item"]["warn"], seen or brief(out))
        check(f"tall {height}p is reported truthfully", (out["item"].get("width"), out["item"].get("height")) == (height, width)
              or any(f"{height}\\u00d7{width}" in code for _, code in api._window.calls), out["item"].get("width"))


@test
def lower_quality_is_reported(api):
    page("low.html", "낮은 화질만 있는 영상", '<video><source src="/v360.mp4" type="video/mp4" res="360"></video>')
    out = get(api, url("low.html"), Q[1080])
    seen = look(out["files"][0]) if out["files"] else {}
    sent = [code for _, code in api._window.calls if "dlDone" in code and out["id"] in code]
    check("360p file of unknown size, 1080p chosen: shown as 360p with a notice", seen.get("size") == (640, 360) and
          out["item"].get("warn") is True and "640\\u00d7360" in "".join(sent), f"{seen} {brief(out)} {sent}")
    (MEDIA / "low.m3u8").write_text("\n".join((MEDIA / "master.m3u8").read_text("utf-8").splitlines()[:3]) + "\n", encoding="utf-8")
    out = get(api, url("낮은 화질 목록@low.m3u8"), Q[1080])
    check("360p only stream, 1080p chosen: notice", out["item"].get("warn") is True
          and look(out["files"][0])["size"] == (640, 360), brief(out))


@test
def missing_parts(api):
    (MEDIA / "gone.m3u8").write_text("#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nno0.ts\n#EXTINF:1,\nno1.ts\n#EXT-X-ENDLIST\n",
                                     encoding="utf-8")
    (MEDIA / "gone.mpd").write_text((MEDIA / "wide.mpd").read_text("utf-8").replace("wide-", "none-"), encoding="utf-8")
    for name in ("gone.m3u8", "gone.mpd"):
        out = get(api, url(f"조각이 없는 영상@{name}"), Q[None])
        text = out["item"].get("status_text", "")
        check(f"missing parts end with a cause ({name})", out["status"] == "error" and text.strip() not in ("", "ERROR:"), brief(out))


@test
def mp3(api):
    for name in ("wide.mpd", "v720.mp4"):
        out = get(api, url(f"강의 음성 추출@{name}"), Q[-1])
        seen = look(out["files"][0]) if out["files"] else {}
        rate = seen["bytes"] * 8 / seen["seconds"] / 1000 if seen else 0
        check(f"MP3 from {name}", bool(seen) and out["files"][0].suffix == ".mp3" and seen["audio"] == "mp3"
              and not seen["video"] and abs(seen["seconds"] - 4) < 0.2 and seen["decodes"]
              and tone(out["files"][0]) in range(980, 1021), f"{seen} {rate:.0f}kbps tone={tone(out['files'][0]) if seen else 0}")


@test
def containers(api):
    out = get(api, url("MKV 저장@wide.mpd"), Q[1080], MKV)
    seen = look(out["files"][0]) if out["files"] else {}
    check("MKV", bool(seen) and out["files"][0].suffix == ".mkv" and seen["size"] == (1920, 1080) and seen["decodes"],
          seen or brief(out))
    out = get(api, url("VP9 변환@vp9.webm"), Q[720])
    seen = look(out["files"][0]) if out["files"] else {}
    check("VP9 WebM becomes H.264 MP4", bool(seen) and out["files"][0].suffix == ".mp4" and seen["video"] == "h264"
          and seen["audio"] == "aac" and seen["size"] == (1280, 720) and abs(seen["seconds"] - 3) < 0.2
          and seen["decodes"] and color(out["files"][0], 1) == "green", seen or brief(out))
    for name in ("clip.flv", "clip.m4v"):
        out = get(api, url(f"흔치 않은 형식@{name}"), Q[None])
        seen = look(out["files"][0]) if out["files"] else {}
        check(f"{name} is saved", bool(seen) and seen["video"] == "h264" and abs(seen["seconds"] - 3) < 0.2
              and seen["decodes"], seen or brief(out))


@test
def large_pictures(api):
    out = get(api, url("4K 영상@v2160.mp4"), Q[2160])
    seen = look(out["files"][0]) if out["files"] else {}
    check("4K MP4", seen.get("size") == (3840, 2160) and seen["decodes"], seen or brief(out))
    out = get(api, url("8K 영상@v4320.webm"), Q[4320], MKV)
    seen = look(out["files"][0]) if out["files"] else {}
    check("8K MKV", seen.get("size") == (7680, 4320) and seen["decodes"], seen or brief(out))
    began = time.monotonic()
    out = get(api, url("8K 영상 MP4@v4320.webm"), Q[4320], MP4, timeout=300)
    seen = look(out["files"][0]) if out["files"] else {}
    check("8K MP4 keeps the picture size", seen.get("size") == (7680, 4320) and seen["decodes"],
          f"{time.monotonic() - began:.0f}s {seen or brief(out)} compat_failed={out['item'].get('compat_failed')}")


@test
def cover_and_title(api):
    page("cover.html", "표지가 있는 영상", '<video poster="/cover.jpg"><source src="/v720.mp4" type="video/mp4" res="720"></video>')
    for quality, fmt, kind in ((Q[720], MP4, "MP4"), (Q[720], MKV, "MKV"), (Q[-1], MP4, "MP3")):
        out = get(api, url("cover.html"), quality, fmt)
        seen = look(out["files"][0]) if out["files"] else {}
        check(f"title and cover inside {kind}", bool(seen) and seen["title"].startswith("표지가 있는 영상") and seen["cover"]
              and "표지가 있는 영상" in seen["name"], seen or brief(out))


@test
def names(api):
    out = [get(api, url("같은 이름@v360.mp4"), Q[None]) for _ in range(2)]
    files = [o["files"][0].name for o in out if o["files"]]
    check("same title twice keeps both", len(set(files)) == 2 and all(p.is_file() for o in out for p in o["files"]), files)
    cases = {"odd characters": '물음표? 별* "따옴표" <꺾쇠> 파이프| 콜론: 끝점.', "150 letters": "아주긴제목" * 30,
             "120 emoji": "😀" * 120, "device name CON": "CON", "device name com1.live": "com1.live"}
    for label, title in cases.items():
        described("name.html", title, "v360.mp4")
        done = get(api, url("name.html"), Q[None])
        seen = look(done["files"][0]) if done["files"] and done["files"][0].is_file() else {}
        check(f"title with {label}", seen.get("size") == (640, 360) and seen["decodes"]
              and seen["name"] in os.listdir(SAVE), f"{seen or brief(done)}")


@test
def several_at_once(api):
    began, ids = time.monotonic(), []
    for number in range(5):
        jid, _, started = begin(api, url(f"slow/동시 {number + 1}@small.mp4"), Q[None])
        ids.append((jid, started.get("queued") is True))
    running = 0
    while any(status(api, j) in main.HISTORY_ACTIVE_STATUSES for j, _ in ids) and time.monotonic() - began < 120:
        running = max(running, len(api._active))
        time.sleep(0.02)
    sizes = [look(Path(api._job_files[j][0]))["seconds"] if api._job_files.get(j) else 0 for j, _ in ids]
    check("five links: three at once, two wait, all saved", running == 3 and sizes == [6.0] * 5 or
          running == 3 and all(abs(s - 6) < 0.2 for s in sizes), f"running={running} queued={[q for _, q in ids]} "
          f"seconds={sizes} {time.monotonic() - began:.1f}s")


@test
def playlist(api):
    feed("list.xml", "한글 재생목록", [("첫째 영상", "one@v360.mp4"), ("둘째 영상", "two@v720.mp4"),
                                 ("없는 영상", "gone@missing.mp4"), ("셋째 영상", "three@v1080.mp4")])
    out = get(api, url("list.xml"), Q[None], playlist=True)
    sizes = [look(p)["size"] for p in out["files"]]
    check("playlist: three of four saved, one failure told", sizes == [(640, 360), (1280, 720), (1920, 1080)]
          and out["status"] == "done" and "4개 중 3개" in out["item"]["status_text"], f"{sizes} {brief(out)}")
    out = get(api, url("list.xml"), Q[-1], playlist=True)
    check("playlist as MP3", [p.suffix for p in out["files"]] == [".mp3"] * 3
          and all(abs(look(p)["seconds"] - 4) < 0.2 for p in out["files"]), brief(out))


@test
def resume(api):
    before = len(requests)
    out = get(api, url("cut/이어받기@big.mp4"), Q[None])
    ranges = [r for _, p, r in requests[before:] if "이어받기" in p and re.match(r"bytes=[1-9]", r)]
    same = bool(out["files"]) and video_hash(out["files"][0]) == video_hash(MEDIA / "big.mp4")
    check("connection cut half way: continues and every frame is right", same and bool(ranges),
          f"ranges={ranges} {look(out['files'][0]) if out['files'] else brief(out)}")


@test
def other_quality_after_failure(api):
    page("mix.html", "높은 화질이 끊기는 영상", '<video><source src="/half/big.mp4" type="video/mp4" res="720">'
         '<source src="/small.mp4" type="video/mp4" res="360"></video>')
    out = get(api, url("mix.html"), Q[None], timeout=240)
    seen = look(out["files"][0]) if out["files"] else {}
    same = bool(out["files"]) and video_hash(out["files"][0]) == video_hash(MEDIA / "small.mp4")
    check("falls back to a lower quality without mixing two files", same and seen["decodes"] and seen["size"] == (640, 360),
          f"same={same} {seen} {brief(out)}")


@test
def cancel(api):
    kept, before = set(os.listdir(SAVE)), leftovers()
    jid, _, _ = begin(api, url("slow/취소할 영상@big.mp4"), Q[None])
    time.sleep(1.5)
    sent = [code for _, code in api._window.calls if "dlProgress" in code and jid in code]
    began = time.monotonic()
    api.cancel_download()
    state = finish(api, jid, timeout=30)[0]
    check("cancel while receiving", state == "cancelled" and set(os.listdir(SAVE)) == kept and leftovers() == before,
          f"{state} {time.monotonic() - began:.1f}s progress={sent[-1:]} left={set(leftovers()) - set(before)}")
    out = get(api, url("취소할 영상@big.mp4"), Q[None])
    check("the same link works after a cancel", bool(out["files"]) and look(out["files"][0])["seconds"] == 12.0
          or bool(out["files"]) and abs(look(out["files"][0])["seconds"] - 12) < 0.2, brief(out))


def ffmpeg_running() -> int:
    text = subprocess.run(["tasklist", "/fi", "imagename eq ffmpeg.exe", "/fo", "csv", "/nh"], capture_output=True).stdout
    return text.lower().count(b"ffmpeg.exe")


@test
def cancel_long_conversion(api):
    before = leftovers()
    jid, _, started = begin(api, url("긴 음원@long.flac"), Q[-1])
    end = time.monotonic() + 60
    while not ffmpeg_running() and time.monotonic() < end and status(api, jid) in main.HISTORY_ACTIVE_STATUSES:
        time.sleep(0.05)
    seen = ffmpeg_running()
    began = time.monotonic()
    api.cancel_download()
    state = finish(api, jid, timeout=240)[0]
    took = time.monotonic() - began
    check("cancel during a long MP3 conversion is quick", seen > 0 and state == "cancelled" and took < 5
          and not ffmpeg_running() and leftovers() == before, f"{state} {took:.1f}s ffmpeg before={seen} after={ffmpeg_running()} left={set(leftovers()) - set(before)}")


@test
def cancel_while_reading(api):
    feed("slowlist.xml", "느린 목록", [(f"항목 {n}", f"late/i{n}@v360.mp4") for n in range(12)])
    found = api.analyze(url("slowlist.xml"), job())
    jid = job()
    api.start_download(jid, url("slowlist.xml"), Q[None], MP4, found["analysis_id"], True, False, found["title"], "")
    time.sleep(0.4)
    began = time.monotonic()
    api.cancel_download()
    state = finish(api, jid, timeout=60)[0]
    check("cancel while the list is still being read", state == "cancelled" and time.monotonic() - began < 4,
          f"{state} {time.monotonic() - began:.1f}s")


@test
def manifest_in_page(api):
    page("player.html", "매니페스트 영상", '<script>var cfg = {"src": "http:\\/\\/%s\\/master.m3u8"};</script>' % HOST)
    address = url("player.html")
    found = api.analyze(address, job())
    print("   the popup's analysis of such a page:", found.get("ok"), found.get("error"))
    jid = job()                                 # the second stage itself, which starts only after an analysis
    api.start_download(jid, address, Q[None], MP4, api._remember_analysis(address, None, None), False, False, "", "")
    state = finish(api, jid)[0]
    out = {"status": state, "found": {}, "files": [Path(p) for p in api._job_files.get(jid, [])], "item": api._history_items[jid]}
    seen = look(out["files"][0]) if out["files"] else {}
    check("second stage finds a stream address in an unknown page", bool(seen) and seen["video"] == "h264" and seen["decodes"],
          seen or brief(out))


@test
def list_after_restart(api):
    with api._state_lock:
        order = list(api._history_order)
    api.save_history()
    again = main.Api()
    first = again.get_init()["history"]
    check("the list is still there after a restart", [i["id"] for i in first] == order and len(first) > 20
          and any(i["status"] == "done" for i in first), len(first))
    done = next(i["id"] for i in first if i["status"] == "done")
    opened = again.open_item(done)
    end, titles = time.monotonic() + 15, []
    while time.monotonic() < end and SAVE.name not in " ".join(titles):
        titles = explorer_titles()
        time.sleep(0.3)
    check("open folder shows the save folder", opened.get("ok") and opened.get("opened") == "file"
          and any(SAVE.name in t for t in titles), f"{opened} {titles}")


def explorer_titles() -> list[str]:
    user32, titles = ctypes.windll.user32, []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def each(hwnd, _):
        name, kind = ctypes.create_unicode_buffer(512), ctypes.create_unicode_buffer(128)
        user32.GetWindowTextW(ctypes.c_void_p(hwnd), name, 512)
        user32.GetClassNameW(ctypes.c_void_p(hwnd), kind, 128)
        if kind.value == "CabinetWClass":
            titles.append(name.value)
        return True

    user32.EnumWindows(each, None)
    return titles


@test
def clipboard(api):
    link = url("한글 주소.mp4") + "?v=1"
    subprocess.run(["powershell", "-NoProfile", "-Command", f"Set-Clipboard -Value '{link}'"], timeout=60)
    check("link is read from the clipboard", api.read_clipboard() == link, api.read_clipboard())


@test
def file_on_unreachable_drive(api):
    store = json.loads((DATA / "history.json").read_text("utf-8")) if (DATA / "history.json").is_file() else None
    paths = [r"\\localhost\no-such-share\a.mp4", r"Q:\없는 드라이브\a.mp4", "\\\\?\\Volume{00000000-0000-0000-0000-000000000000}\\a.mp4"]
    with api._state_lock:
        done = [i for i in api._history_items.values() if i["status"] == "done"][:3]
    for item, path in zip(done, paths):
        item["path"], item["files"] = path, [path]
    began = time.monotonic()
    try:
        shown = api.get_init()["history"]
        check("window data loads with files on unreachable drives", len(shown) == len(api._history_items),
              f"{len(shown)} items {time.monotonic() - began:.1f}s store={store is not None}")
    except Exception as e:
        check("window data loads with files on unreachable drives", False, repr(e))


def diskpart(*lines: str) -> None:
    script = ROOT / "disk.txt"
    script.write_text("\n".join(lines) + "\n", encoding="ascii")
    done = subprocess.run(["diskpart", "/s", str(script)], capture_output=True, timeout=120)
    if done.returncode:
        raise RuntimeError(done.stdout.decode("ascii", "replace")[-400:])


@test
def drive_disappears(api):
    """A virtual disk is attached as U: and detached while the second item of a playlist is arriving."""
    disk = f'select vdisk file="{ROOT / "usb.vhd"}"'
    diskpart(f'create vdisk file="{ROOT / "usb.vhd"}" maximum=300 type=expandable', disk, "attach vdisk",
             "create partition primary", "format fs=ntfs quick", "assign letter=U")
    feed("usb.xml", "이동식 드라이브", [("하나", "a1@v360.mp4"), ("둘", "slow/a2@small.mp4"), ("셋", "a3@v360.mp4")])
    api._cfg["save_dir"] = "U:\\받기"
    try:
        jid, _, started = begin(api, url("usb.xml"), Q[None], playlist=True)
        end = time.monotonic() + 30
        while not api._job_files.get(jid) and time.monotonic() < end:
            time.sleep(0.05)
        first = os.path.isfile("U:\\받기\\하나.mp4")
        time.sleep(2)
        diskpart(disk, "detach vdisk")
        began, gone = time.monotonic(), not os.path.exists("U:\\")
        state = finish(api, jid, timeout=90)[0]
        item = api._history_items[jid]
        check("drive removed during a playlist ends with a message", first and gone and jid not in api._active
              and state in ("done", "error") and bool(item["status_text"]),
              f"first saved={first} drive gone={gone} {time.monotonic() - began:.0f}s {state} "
              f"{item['status_text']} ({item['error_kind']}) {started}")
    finally:
        api._cfg["save_dir"] = str(SAVE)
        with contextlib.suppress(Exception):
            diskpart(disk, "detach vdisk")


@test
def locked_settings(api):
    path = ROOT / "locked.json"
    path.write_text(json.dumps({"save_dir": "D:\\내 영상", "tos_accepted": "2"}), encoding="utf-8")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
    threading.Timer(0.15, lambda: kernel.CloseHandle(ctypes.c_void_p(handle))).start()
    loaded = main.Settings(path).load()
    check("settings locked for a moment are still read", loaded.get("save_dir") == "D:\\내 영상", loaded)


@test
def damaged_choices(api):
    kept = dict(api._cfg)
    api._cfg.update(quality=["broken"], format="AVI")
    try:
        first = api.get_init()
        check("damaged saved quality falls back", first["quality"] in Q.values() and first["format"] in (MP4, MKV),
              (first["quality"], first["format"]))
    except Exception as e:
        check("damaged saved quality falls back", False, repr(e))
    finally:
        api._cfg.clear()
        api._cfg.update(kept)


@test
def known_sites(api):
    kinds = list(main.yt_dlp.extractor.gen_extractor_classes())
    samples = {"YouTube": "https://www.youtube.com/watch?v=aaaaaaaaaaa", "Instagram": "https://www.instagram.com/reel/AAAAAAAAAAA/",
               "Vimeo": "https://vimeo.com/123456789", "TikTok": "https://www.tiktok.com/@name/video/7000000000000000000",
               "Twitter": "https://x.com/name/status/1234567890123456789", "Facebook": "https://www.facebook.com/watch/?v=1234567890",
               "Naver": "https://tv.naver.com/v/12345678", "Twitch": "https://www.twitch.tv/videos/123456789",
               "Dailymotion": "https://www.dailymotion.com/video/x8aaaaa"}
    matched = {name: next((k.IE_NAME for k in kinds if k.suitable(address)), "") for name, address in samples.items()}
    check("the listed sites have their own reader (addresses only)", len(kinds) > 1700
          and all(v and v.lower() != "generic" for v in matched.values()), f"{len(kinds)} readers {matched}")


def run() -> None:
    global FF
    stage = []
    ready = main.FfmpegInstaller().install(lambda p: stage.append(p.stage))
    FF = str(main.ffmpeg_cache_dir() / "ffmpeg.exe")
    check("FFmpeg is fetched, verified and runs", ready and os.path.getsize(FF) == main.FFMPEG_EXECUTABLE_SIZE,
          f"{sorted(set(stage))} {os.path.getsize(FF) if os.path.isfile(FF) else 0}")
    began = time.monotonic()
    prepare_media()
    print(f"media ready in {time.monotonic() - began:.0f}s:", {p.name: p.stat().st_size for p in MEDIA.iterdir() if p.suffix != '.ts' and p.suffix != '.m4s'})
    socket.getaddrinfo, socket.socket.connect = lookup, connect
    api = new_api()
    wanted = sys.argv[2:]
    for function in TESTS:
        if wanted and function.__name__ not in wanted:
            continue
        began = time.monotonic()
        try:
            function(api)
        except Exception:
            check(function.__name__ + " could not finish", False, traceback.format_exc()[-700:])
        print(f"   ({function.__name__} {time.monotonic() - began:.1f}s)", flush=True)
    api._shutdown()
    bad = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(bad)} passed, {len(bad)} failed: {bad}", flush=True)
    os._exit(1 if bad else 0)


if __name__ == "__main__":
    run()
