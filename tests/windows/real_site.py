"""Save one Creative Commons clip (Blender Foundation, Caminandes 3) as a 360p MP4 and as an MP3.

Usage: python tests/windows/real_site.py <folder with main.py>
Three requests to the site at most. The first refusal ends the script: no login, no cookies, no second way in.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

APP, ROOT = Path(sys.argv[1]).resolve(), Path(tempfile.mkdtemp(prefix="ssak-site-"))
SAVE = ROOT / "받은 영상"
SAVE.mkdir()
os.environ["SSAK_DOWNLOADER_CONFIG_DIR"] = str(ROOT / "data")
(ROOT / "data").mkdir()
(ROOT / "data/config.json").write_text(json.dumps({"save_dir": str(SAVE), "tos_accepted": "2"}), encoding="utf-8")
sys.dont_write_bytecode = True
sys.path.insert(0, str(APP))
os.chdir(APP)
import main  # noqa: E402

CLIP = "https://www.youtube.com/watch?v=SkVqJ1SGeL0"
retried: list[str] = []


class Window:
    api = None

    def evaluate_js(self, code):
        if code.startswith("dlStatus") and "\\uc7ac\\uc2dc\\ub3c4" in code:        # "재시도": the site refused once
            retried.append(code[:200])
            for active in list(self.api._active.values()):
                active.cancel()


def refused(why: object) -> None:
    print("NOT CONFIRMED: the site refused or did not answer |", str(why)[:700], flush=True)
    main.POT.stop()
    os._exit(3)


def job() -> str:
    return "d" + uuid.uuid4().hex


assert main.FfmpegInstaller().install(lambda p: None)
ffmpeg = main.ffmpeg_cache_dir() / "ffmpeg.exe"
api = main.Api()
window = Window()
window.api = api
api._set_window(window)
print("token helper running:", main.POT.ensure_running(), flush=True)
found = api.analyze(CLIP, job())
print("analysis:", {k: v for k, v in found.items() if k != "thumbnail"}, "thumbnail bytes", len(found.get("thumbnail", "")), flush=True)
if not found["ok"]:
    refused(found)
if "Blender" not in found["meta"] or "Caminandes" not in found["title"]:
    refused("not the expected clip")
bad = 0
for quality, token in (("360p", found["analysis_id"]), ("음성만 (MP3)", None)):
    token = token or api._remember_analysis(CLIP, None, None)
    jid, began = job(), time.monotonic()
    print(quality, api.start_download(jid, CLIP, quality, main.FORMAT_TABLE[0][0], token, False, False,
                                      found["title"], found["thumbnail"]), flush=True)
    while (api._history_items[jid]["status"] in main.HISTORY_ACTIVE_STATUSES or jid in api._active) and time.monotonic() - began < 240:
        time.sleep(0.1)
    item = api._history_items[jid]
    files = [Path(p) for p in api._job_files.get(jid, [])]
    if not files:
        refused((item["status"], item["status_text"], item["error_kind"], retried))
    text = subprocess.run([str(ffmpeg), "-hide_banner", "-i", str(files[0])], capture_output=True).stderr.decode("utf-8", "replace")
    decode = subprocess.run([str(ffmpeg), "-v", "error", "-i", str(files[0]), "-f", "null", "-"], capture_output=True)
    lines = [line.strip()[:120] for line in text.splitlines() if re.search("Duration|Stream #", line)]
    good = decode.returncode == 0 and not decode.stderr and ("Audio: mp3" in text if "MP3" in quality else "Video: h264" in text)
    bad += not good
    print("PASS" if good else "FAIL", quality, files[0].name, files[0].stat().st_size, lines, flush=True)
main.POT.stop()
os._exit(1 if bad else 0)
