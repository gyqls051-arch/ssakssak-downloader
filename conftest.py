import sys

# yt-dlp 가 시험 중에 potprovider/plugin 을 읽으면 __pycache__ 가 생겨 번들 검증에서 걸린다.
sys.dont_write_bytecode = True

from pathlib import Path

import ci_skips

_unlisted = []


def _record(report):
    if report.skipped and report.nodeid not in ci_skips.ALLOWED_PYTEST:
        _unlisted.append(f"{report.nodeid}: {report.longrepr}")


pytest_runtest_logreport = _record
pytest_collectreport = _record


def pytest_collection_finish(session):
    # 이름을 댄 시험 파일에서 하나도 모이지 않으면 실패다(전부 0개면 pytest 가 스스로 실패한다).
    collected = {item.path.resolve() for item in session.items}
    for argument in session.config.args:
        path = Path(argument)
        if path.suffix == ".py" and path.resolve() not in collected:
            _unlisted.append(f"{argument}: no tests collected")


def pytest_sessionfinish(session):
    if _unlisted:
        print("\n[FAIL] Skips not on the ci_skips.py allow list:\n  " + "\n  ".join(_unlisted))
        session.exitstatus = 1
