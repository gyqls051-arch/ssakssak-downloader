"""앱 안 업데이트의 '화면 도구와 무관한' 진행 관리. 매크로(Qt)와 곡분석(tkinter)이 같은 파일을 쓴다.

publisher_update.py 가 확인·받기·설치 파일 실행을 하고, 이 파일은 그 위에서
  - 서명된 목록이 안내한 버전을 가리키는지 조용히 확인(probe, 결과 캐시),
  - 지난 업데이트 시도의 결과(성공 · 끝나지 않음) 판정,
  - '지금 업데이트' 를 시작해도 되는지(앱이 일하는 중이면 이유와 함께 막기),
  - 끝나지 않은 설치를 받아 둔 설치 파일로 다시 하기
를 맡는다. 화면은 post(fn) 로 '화면 스레드에서 fn 을 불러 주는 함수'만 넘겨 주면 된다(Qt 는 시그널, tkinter 는 큐).
앱마다 다른 값은 update_product.py 에만 있다.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Callable

import publisher_update as pu
import update_product

SIGNED_RESULT_SECONDS = {True: 600.0, False: 60.0}  # 서명 확인 결과를 믿는 시간(실패는 짧게: 곧 서명이 올라올 수 있다)


def in_app_update_available() -> bool:
    """공개키가 들어 있고 설치판으로 실행 중일 때만 '지금 업데이트'를 보인다(아니면 다운로드 페이지 열기)."""
    return bool(pu.PUBLIC_KEY) and update_product.install_kind() == "installed"


class UpdateController:
    def __init__(self, current: str, cache_dir, post: Callable[[Callable[[], None]], None], *,
                 busy_reason: Callable[[], str] | None = None, run_async: bool = True) -> None:
        self.current = current
        self.cache_dir = Path(cache_dir)
        self.post = post
        # 앱이 클릭하거나 분석·저장하는 중이면 '업데이트를 시작하지 않은 이유와 다음에 할 일'을 한 문장으로 돌려준다(빈 글이면 괜찮다).
        # 받기를 시작할 때와 설치를 시작할 때, 두 번 다 본다.
        self.busy_reason = busy_reason or (lambda: "")
        self.run_async = run_async
        self.listener: Callable[[str, dict], None] = lambda state, info: None
        self.precheck: Callable[[], bool] | None = None  # 앱을 닫기 전에 해야 할 일(설정 저장). False 면 설치를 시작하지 않는다
        self.resume_failed: Callable[[], None] = lambda: None
        self.unfinished = ""  # 끝나지 않은 업데이트의 버전(받아 둔 설치 파일로 다시 설치할 수 있다)
        self._signed: dict[str, tuple[bool, float]] = {}
        self._probing: dict[str, list[Callable[[], None]]] = {}
        self._hold = None  # 다시 설치하기로 연 설치 파일의 쓰기 잠금을 앱이 끝날 때까지 쥐는 자리
        self._session: pu.UpdateSession | None = None

    # ---- 서명된 목록 확인 -------------------------------------------------
    def updater(self) -> pu.PublisherUpdater:
        return pu.PublisherUpdater(self.current, self.cache_dir)

    def signed_result(self, latest: str):
        """서명된 목록이 이 버전을 가리키는지에 대한 최근 결과(True/False). 본 적 없거나 오래됐으면 None."""
        entry = self._signed.get(latest)
        if entry is None:
            return None
        ok, seen = entry
        if time.time() - seen > SIGNED_RESULT_SECONDS[ok]:
            del self._signed[latest]
            return None
        return ok

    def forget_signed(self) -> None:
        self._signed.clear()

    def probe(self, latest: str, then: Callable[[], None]) -> None:
        """서명된 목록이 이 버전을 가리키는지 조용히 본다(작은 파일 하나). 끝나면 then() 을 화면 스레드에서 부른다."""
        waiting = self._probing.setdefault(latest, [])
        waiting.append(then)
        if len(waiting) > 1:
            return  # 이미 확인 중

        def work() -> None:
            try:
                code = self.updater().probe(latest)
            except Exception:  # noqa: BLE001 - 어떤 이유로 깨져도 다운로드 페이지 열기로 조용히 넘어간다
                code = "unknown"
            self.post(lambda: self._probed(latest, code))

        if self.run_async:
            threading.Thread(target=work, name="ssak-signed-probe", daemon=True).start()
        else:
            work()

    def probing(self, latest: str) -> bool:
        return latest in self._probing

    def _probed(self, latest: str, code: str) -> None:
        self._signed[latest] = (code == "ok", time.time())
        for callback in self._probing.pop(latest, []):
            callback()

    def usable_for(self, latest: str) -> bool:
        """이 버전을 앱 안에서 바로 업데이트할 수 있는가(설치판 + 공개키 + 서명된 목록이 이 버전을 가리킴)."""
        return bool(latest) and in_app_update_available() and self.signed_result(latest) is True

    # ---- 받기 · 설치 -------------------------------------------------------
    @property
    def session(self) -> pu.UpdateSession:
        if self._session is None:
            self._session = pu.UpdateSession(
                self.updater(), update_product.install_kind() == "installed",
                lambda state, info: self.post(lambda s=state, i=dict(info): self.listener(s, i)),
                run_async=self.run_async,
            )
        return self._session

    @property
    def state(self) -> str:
        return self.session.snapshot()[0] if self._session is not None else "idle"

    @property
    def last_info(self) -> dict:
        return self.session.snapshot()[1] if self._session is not None else {}

    def refuse_reason(self) -> str:
        """지금 업데이트를 시작하거나 설치하면 안 되는 이유(앱이 일하는 중). 괜찮으면 빈 글."""
        return self.busy_reason() or ""

    def start(self, latest: str) -> str:
        """받기를 시작한다. 시작하지 못하면 이유 글을, 시작했으면(또는 조용히 다시 확인한 뒤 이어 가는 중이면) 빈 글을 돌려준다.

        안내가 뜬 지 오래돼 서명 확인 결과가 만료됐으면 '준비되지 않았어요'로 끝내지 않고, 서명된 목록을 한 번 조용히 다시 확인한 뒤 이어서 받는다.
        다시 확인해도 서명 확인 강도는 그대로다(받기 · 설치 전에 목록 서명 · 크기 · SHA256 을 다시 확인한다)."""
        reason = self.refuse_reason()
        if reason:
            return reason
        if not bool(latest) or not in_app_update_available():
            return pu.FRIENDLY["no_channel"]
        known = self.signed_result(latest)
        if known is True:
            self.session.start(latest)
            return ""
        if known is False:
            return pu.FRIENDLY["no_channel"]  # 방금(1분 안) 확인했는데 서명된 목록이 이 버전을 가리키지 않았다
        self.probe(latest, lambda: self._start_after_probe(latest))
        return ""

    def _start_after_probe(self, latest: str) -> None:
        """조용한 다시 확인이 끝난 뒤(화면 스레드). 이어서 받거나, 못 하면 이유를 화면에 알린다."""
        reason = self.refuse_reason()  # 확인하는 사이에 앱이 일하기 시작했을 수 있다
        if not reason and self.signed_result(latest) is not True:
            reason = pu.FRIENDLY["no_channel"]
        if reason:
            self.listener("failed", {"code": "recheck", "message": reason})
            return
        self.session.start(latest)

    def cancel(self) -> None:
        if self._session is not None:
            self._session.cancel()

    def confirm_install(self, minimized: bool = False) -> str:
        """받은 설치 파일로 설치를 시작한다. 시작하지 못하면 이유 글을 돌려준다(앱은 그대로 켜 둔다)."""
        reason = self.refuse_reason()
        if reason:
            return reason
        if not self.session.confirm_install(minimized, self.precheck):
            blocked = self.last_info.get("blocked") if self.state == "ready" else ""
            return blocked or pu.FRIENDLY["unknown"]
        return ""

    # ---- 지난 시도의 결과 · 다시 설치하기 -------------------------------------------
    def announce_outcome(self) -> str:
        """'' · 'done' · 'unfinished'. 지난 앱 안 업데이트 시도의 결과를 한 번 판정한다.

        성공 판정은 버전 숫자가 아니라 설치 프로그램이 맨 끝에 남기는 완료 표시가 지금 버전과 같은지로만 한다.
        설치판이 아니거나(무설치판·소스 실행) 시도 기록이 없으면 아무것도 하지 않고 기록을 읽지도 지우지도 않는다."""
        if not getattr(sys, "frozen", False) or update_product.install_kind() != "installed":
            return ""
        state = pu.read_state(self.cache_dir)
        outcome = pu.update_outcome(state, self.current, pu.installed_version(Path(sys.executable).parent))
        if outcome == "none":
            return ""
        try:
            if outcome == "unfinished":
                self.unfinished = str(state["installing"])
                return "unfinished"  # 받은 설치 파일과 시도 기록은 그대로 둔다(끝난 뒤에야 지운다)
            state.pop("installing", None)
            pu.atomic_json(self.cache_dir / "state.json", state)
            pu.drop_old_downloads(self.cache_dir)
        except OSError:
            pass
        return "done" if outcome == "done" else ""

    def newer_than_unfinished(self, latest: str) -> bool:
        try:
            return bool(self.unfinished) and bool(latest) and pu.version_tuple(latest) > pu.version_tuple(self.unfinished)
        except ValueError:
            return False

    def resume(self, relaunch: str = "normal") -> str:
        """끝나지 않은 설치를, 받아 둔 설치 파일로 다시 한다(같은 확인·같은 실행 길이). 못 하면 이유 글, 성공이면 빈 글."""
        reason = self.refuse_reason()
        if reason:
            return reason
        updater = self.updater()
        found = updater.pending_setup(self.unfinished)
        if found is None:
            return "받아 둔 설치 파일을 찾지 못했어요. 다운로드 페이지에서 설치 파일을 받아 실행해 주세요."
        if self.precheck is not None and not self.precheck():
            return pu.FRIENDLY["save_failed"]
        launched = False
        try:
            updater.launch_installer(found[0], found[1], resume=True, relaunch=relaunch)
            launched = True
        except pu.UpdateError as exc:
            return exc.friendly + " 다운로드 페이지에서 설치 파일을 받아 실행해 주세요."
        finally:
            if not launched:
                self.resume_failed()
        self._hold = updater  # 설치 파일 쓰기 잠금을 앱이 끝날 때까지 쥔다
        return ""
