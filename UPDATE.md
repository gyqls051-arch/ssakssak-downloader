# UPDATE — 싹싹다운로더에 앱 안 업데이트(공용 방식) 이식

작업 폴더: `C:/Temp/ssak-finish/downloader` (기준 f7aef42 위에 로컬 커밋 1개 — 이 파일을 포함). push·tag·배포 없음.
버전은 올리지 않았다(1.12.0). 공개키는 **비어 있다**(페이지 열기 방식). 진짜 열쇠·진짜 AppId 설치·진짜 서명은 하지 않았다.

## 1. 무엇이 달라졌나
- `publisher_update.py`·`update_controller.py`·`installer_common.iss`·`publisher_sign.py`는 매크로·곡분석과 **같은 바이트**. 앱별 값은 `update_product.py`뿐.
- 옛 자가 업데이트(AppUpdater·helper `--apply-publisher-update`·Authenticode 지문 검사·릴리스 API 경로)를 지웠다. 설치판+공개키+서명 목록이 이 버전을 가리킬 때만 "지금 업데이트", 아니면 릴리스 페이지 열기(주소는 Python 안에서만 만든다).
- 설치 프로그램: 완료 표시(`install-complete.txt`)를 쓴 **뒤** 앱을 다시 켜고, `keep-list.txt`로 옛 `_internal`만 정리, `/RELAUNCH`면 단일 실행 잠금을 최대 60초 기다린다. 잠금 이름은 공개 1.11.x/1.12.0과 같아 새 설치 프로그램이 옛 실행 앱도 기다린다.
- 배포 모양: 단일 exe → **폴더형(onedir)**. 릴리스 자산: 고정 이름 `SsakSsakKimchiDownloader-Setup.exe` + 같은 바이트의 옛 버전 이름 사본 + `SHA256SUMS.txt` + GitHub 빌드 증명(attestation, release.yml에 단계 추가).
- 모든 사용자용 설치 선택지를 없앴다(`PrivilegesRequired=lowest` 고정) — 다음 Setup이 관리자 설치에 막히지 않는다.
- 유지보수 CI는 후보 준비·검증까지만. 옛 CI 서명·발행(`publish`·`refresh`·`ci_transition`)은 지웠고, 서명은 오너 PC `tools/publisher_sign.py`(DPAPI 열쇠)만 한다.
- 공개 1.11.x/1.12.0은 옛 helper 열쇠로 새 목록을 설치할 수 없고 그 경로를 다시 쓰지 않으므로, 그 사용자는 `version.json` 안내를 보고 **새 설치 파일을 한 번 직접** 받는다.
- 시험용 설치(TestBuild)는 다른 AppId·이름·폴더·잠금. 앱은 `SSAK_DOWNLOADER_INSTANCE_KEY`·`SSAK_DOWNLOADER_CONFIG_DIR`로 격리된다(기본값은 그대로).

## 2. 크기와 켜지는 시간 (전 → 후)
방법: 전 설치 파일은 공개 1.12.0(GitHub 릴리스 SHA256 일치 확인). 설치 폴더는 파일 합산(전=onefile+같은 고정 potprovider+문서, 후=dist 폴더+문서). self-test와 첫 창은 시험용 설정으로 숨은 바탕화면에서 잰 값(준비 실행 뒤 3회 중앙값).

| | 설치 파일 | 설치 폴더 | self-test | 첫 창 |
|---|---|---|---|---|
| 전(공개 1.12.0) | 55,594,706 B | 161,299,793 B | 2.62 s | 1.54 s |
| 후(폴더형) | 51,068,823 B | 182,036,240 B | 1.92 s | 1.11 s |

## 3. 시험 (등급)
- `[돌려 봄]` 전체 pytest **769 통과 · 2 건너뜀**(58초), `test_ui.cjs` 68/68, `test_promo.cjs` 7/7, 최종 빌드 exe 숨김 self-test 정상(engine 2026.12.12·pot server true), `maintenance_assets.py` 묶음 생성 확인(두 설치 파일 이름 SHA256 동일).
- `[돌려 봄]` 숨은 바탕화면·시험용 AppId 낮은 판 설치 → 높은 판 업데이트: 설치 프로그램 종료 코드 0, 설치 트리가 기대 판과 정확히 일치(5,890개), 일부러 놓은 옛 파일 `_internal/stale-old-file.dll` 삭제·사용자 파일 유지, 설정·목록·받은 영상 보존, 로그 순서 `succeeded → InstallMarker → RelaunchApp`, 다시 켜진 앱이 완료 표시 0.1초 뒤 시작, `update_outcome = done`.
- `[돌려 봄]` 같은 조건 설치 실패 → 다시 설치: 파일 하나를 잠가 두고 높은 판 설치 → 종료 코드 5, 완료 표시 없음, `update_outcome = unfinished`, 받아 둔 설치 파일 남음 → resume으로 종료 코드 0, 트리 정확·표시·다시 켜기·`done`.
- `[돌려 봄]` 두 시나리오에서 다시 켜진 시험 앱이 시험용 설정 폴더만 쓰는 것(오너의 실제 `%LOCALAPPDATA%` 로그 무변경)을 hard assert로 확인.
- `[코드로 봄]` 업데이트 배너·안내 문구는 시험이 문장 단위로 확인. 실제 화면을 눈으로 본 적은 없다(오너 화면에 창을 띄우지 않는 규칙).

## 4. 하지 않은 것 · 알아 둘 것
- 안 돌림: 진짜 AppId 설치 파일 설치, GitHub Actions 실행, Authenticode 서명, 실제 서명 목록으로 받는 전 과정(공개키가 비어 있음).
- 첫 전체 시험의 실패 8개는 둘 다 시험 쪽이었다(격리 fixture가 새 모듈을 빼먹음·글꼴 라이선스 확인이 옛 위치만 봄). 시험만 고쳤고 제품 코드는 그대로. 검토 중 업데이트와 무관하게 지워진 화질 시험 1개를 찾아 원래대로 복원했다.
- **제안**: 오너 PC의 `gh`는 2.92.0인데 `gh attestation verify`의 `--signer-workflow` 접두사 우회(CVE-2026-64655 후속)는 2.102.0에서 고쳐졌다. 서명 전에 gh를 올리라고 문서에 적었다. `publisher_sign.py`에 버전 검사를 넣는 것은 세 저장소 공용 파일을 함께 고쳐야 해 범위 밖으로 남겼다.
- 시험 도구(커밋 안 함): `C:/Temp/ssak-update-test/scripts/` — 시험용 설치 파일·설치 트리는 정리해 지움.

## 5. 정리
G: 여유 18GB 유지. 빌드·시험 큰 파일은 `C:/Temp/ssak-update-test/`에만 두고 끝에 정리했다.
