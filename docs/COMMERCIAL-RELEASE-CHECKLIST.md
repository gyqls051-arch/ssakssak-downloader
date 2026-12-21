# 상업 릴리스 체크리스트

이 문서는 실제 배포 전에 사람이 확인하는 목록입니다. 새 앱은 오너 PC의 Ed25519 개인키로 서명한 `updates/stable-v2.json`을 확인합니다. 기존 `updates/stable.json`과 이전 공개판의 키는 보존합니다. Authenticode 서명은 Windows에서 설치 파일의 게시자를 확인할 때 쓸 수 있습니다.

## 1. 법적·정책 승인

- [ ] 법적 운영자/배포자 명칭을 확정하고 `installer.iss`, `version_info.txt`, EULA, 개인정보 처리방침, 릴리스 페이지에 동일하게 기재
- [ ] `docs/EULA.txt`(이용 안내)가 `LICENSE`(GPL-3.0-only)에 없는 제한을 더하지 않는지 검토 승인
- [ ] `docs/PRIVACY.md`의 운영자·문의처·시행일을 확정하고 실제 코드의 데이터 흐름과 대조
- [ ] `docs/THIRD-PARTY-NOTICES.md`에 실제 lock/SBOM 기준 저작권·라이선스 원문·소스 제공 의무를 반영
- [ ] 유튜브 및 각 대상 서비스 약관, 저작권 안내, DRM 비지원 문구 검토

## 2. 공급망과 재현성

- [ ] 격리된 Windows 10/11, Python 3.13 환경에서 모든 직접·전이 Python 패키지를 exact version으로 결정
- [ ] 각 wheel/sdist의 SHA-256을 포함한 `requirements-release-win.lock` 사용
- [ ] lock은 `https://pypi.org/simple` 외 index, VCS/URL/editable requirement 없이 검토
- [ ] 안정판 yt-dlp·yt-dlp-ejs 조합을 실제 유튜브 QA 후 선택(릴리스 빌드에서 nightly/latest 자동 설치 금지)
- [ ] `bundle-release-lock.json`의 Node.js ZIP SHA-256, 동봉 npm exact version, bgutil immutable commit을 공식 원본과 독립 채널로 재대조
- [ ] BtbN FFmpeg의 immutable non-`latest` release URL/tag, ZIP size/SHA-256, 압축 내부 `ffmpeg.exe` size/SHA-256을 공식 원본과 독립 채널로 확인
- [ ] FFmpeg 대응 소스 묶음이 미러 릴리스에 실제로 올라가 있는지 확인
- [ ] `build/release-metadata/python-packages.json`, lock, Git commit, 빌드 머신/SDK/Inno 버전을 릴리스 기록에 보존
- [ ] 취약점 스캔과 오탐 승인 기록 완료

## 3. 버전과 문서 동기화

- [ ] `main.py` `APP_VERSION`
- [ ] `installer.iss` `#define MyAppVersion`
- [ ] `version_info.txt` file/product version(4부분)
- [ ] `web/index.html`의 tag, canonical Setup 링크·파일명
- [ ] README canonical 파일명
- [ ] 릴리스 노트와 지원 버전

`maintenance.py prepare`는 위 파일을 함께 증분합니다. 그래도 태그를 만들기 전에 사람이 diff를 확인합니다.

## 4. 빌드와 GitHub 초안

공식 경로는 태그를 올렸을 때 실행되는 `.github/workflows/release.yml`입니다. 이 workflow는 정적 계약과 회귀 시험을 돌리고, 폴더형 앱과 설치 파일을 만들고, 고정 이름·옛 버전 이름 두 사본과 라이선스/소스 묶음을 `release-assets`에 모은 뒤 설치 파일의 GitHub 빌드 증명(attestation)을 남기고 **초안 릴리스**를 만듭니다.

```powershell
# owner가 검토한 커밋에만 태그를 단다
git tag v<버전> <검토한커밋>
git push origin v<버전>
```

수동 검증용 unsigned 빌드는 `python build_unsigned.py`입니다. 이 파일은 실제 앱 ID로 만들어지므로 시험 설치에는 쓰지 않습니다. 시험 설치는 `/DTestBuild=1`로 만든 시험용 AppId 파일만 씁니다. `build_installer.bat`의 Authenticode 경로는 인증서가 확정된 상업 릴리스용이며, 쓰더라도 앱 안 업데이트 신뢰는 오너 Ed25519 서명이 담당합니다.

## 5. 오너 서명과 공개

1. [자동 업데이트 계약](AUTOMATIC-UPDATES.md)의 새 DPAPI 파일 경로를 지정해 열쇠를 만듭니다. 공개 1.11.x/1.12.0 사용자는 이번 한 번 공식 릴리스 페이지에서 직접 설치해야 합니다.
2. 초안 릴리스에서 `SsakSsakKimchiDownloader-Setup.exe`와 `SHA256SUMS.txt`를 받습니다.
3. `python tools/publisher_sign.py inspect --setup .\SsakSsakKimchiDownloader-Setup.exe`로 크기와 SHA256을 읽고 `SHA256SUMS.txt`와 대조합니다.
4. 확인한 값을 넣어 서명합니다. 옛 helper는 이 새 서명을 쓰지 않으므로 기본 1년 만료를 씁니다.

   ```powershell
   $downloaderV2Key = Join-Path $env:LOCALAPPDATA 'SsakKimchi\publisher-keys\SsakSsakKimchiDownloader-v2.key.dpapi'
   python tools/publisher_sign.py sign --key-file $downloaderV2Key --out updates/stable-v2.json --version <버전> --size <바이트> --sha256 <소문자64자리> --source <태그의커밋40자리> --setup .\SsakSsakKimchiDownloader-Setup.exe
   ```

5. 서명 도구가 `gh attestation verify`로 같은 태그 커밋의 `release.yml` 빌드인지 확인하게 합니다. 이때 `gh`는 **2.102.0 이상**이어야 합니다. 그 전 버전은 `--signer-workflow` 값이 앞부분만 맞아도 통과시키는 문제가 있어 출처 확인을 믿을 수 없습니다.
6. 초안 릴리스의 파일·해시·노트를 확인한 뒤 공개합니다.
7. 공개 파일을 확인한 뒤 서명한 `updates/stable-v2.json`을 **`main` 브랜치에만** 올립니다. `updates/stable.json`의 원본 해시를 대조합니다.
8. **마지막에만 `main` 브랜치의** `version.json`을 새 버전으로 갱신해 올립니다. 순서를 뒤집거나 후보 커밋을 통째로 `main`에 일찍 병합하면 구버전 앱에 아직 확인되지 않은 업데이트를 알리게 됩니다.

## 6. Clean VM/격리 설치 종단 QA

- [ ] Windows 10 최신 보안 업데이트, 일반 사용자 계정
- [ ] Windows 11 최신 보안 업데이트, 일반 사용자 계정
- [ ] 첫 실행, WebView2 UI, 일반 다운로드, 고화질 병합, MP3, 취소, 종료 보존
- [ ] 쿠키 기본 OFF 및 명시적 opt-in 경로
- [ ] ffmpeg 없는 상태의 검증 설치/실패 UX
- [ ] 시험용 AppId에서 낮은 버전 → 높은 버전 설치: 실행 중인 앱 종료 대기, 설치 폴더의 알 수 없는 파일·사용자 영상 보존, 완료 표시 뒤 다시 켜기, 설정·목록·받은 파일 보존
- [ ] 설치를 실패하게 만든 뒤 다음 시작의 "다시 설치하기"가 앱을 끝내고 같은 설치 파일로 복구하는지 확인(실패 시 새 분석·다운로드·재시도 가능)
- [ ] 제거 후 프로그램 파일 제거, 설정 폴더와 사용자 영상은 보존되는지 확인
- [ ] 공개 `main`의 옛 예약 유지보수 워크플로를 끄거나 수동 전용 워크플로를 먼저 반영했는지 확인(`AUTOMATIC-UPDATES.md`의 예약 작업 충돌 방지)
- [ ] SmartScreen 경고가 있더라도 우회 안내를 제공하지 않고 서명·해시 불일치 시 중단

## 7. 중단·회수 조건

서명 불일치, digest/size 불일치, ProductVersion 불일치, 예상하지 않은 추가 EXE, 법적 문서 불일치, clean VM 실패 중 하나라도 있으면 릴리스를 중단합니다. 이미 공개했다면 `updates/stable-v2.json`과 `version.json`을 갱신하기 전에 자산을 회수한 뒤 새 버전 번호로 다시 빌드합니다.
