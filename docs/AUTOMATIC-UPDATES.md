# 앱 안 업데이트 (싹싹다운로더)

설치판 사용자가 "새 버전이 있어요" 안내에서 **지금 업데이트**를 누르면 앱이 새 설치 파일을 받아 확인하고, 설치한 뒤 앱을 다시 열어 줍니다. 싹싹창분할·싹싹매크로·싹싹곡분석과 같은 방식(Ed25519 서명 목록)이고, 확인·받기·설치 파일 실행 규칙은 **같은 파일** `publisher_update.py` 한 개입니다. Windows Authenticode 인증서는 쓰지 않습니다.

## 파일 나누기

- `publisher_update.py` — 앱들이 같은 파일을 씁니다. 표준 라이브러리와 `cryptography`만 쓰고, `cryptography`는 **업데이트를 확인할 때만** 불러옵니다.
- `update_product.py` — 이 앱만의 값(제품 `SsakSsakKimchiDownloader`, 저장소, 고정 설치 파일 이름 `SsakSsakKimchiDownloader-Setup.exe`, 서명 목록 주소, 공개키, 설치판 판별).
- `update_controller.py` — 화면과 무관한 진행 관리: 서명 목록 확인, 지난 시도 결과 판정, 다시 설치하기, 다운로드·변환·저장·링크 분석 중 시작 금지.
- `tools/publisher_sign.py` — 오너 PC 서명 도구. 기본 열쇠 파일(`SsakSsakKimchiDownloader-v2.key.dpapi`)과 기본 목록(`updates/stable-v2.json`)은 새 채널에서 정하며, 옵션을 생략해도 옛 `updates/stable.json`을 덮어쓰지 않습니다. 서명 전에 `gh` 버전을 확인해 **2.102.0 이상**이 아니면 서명하지 않습니다. `tools/make_keep_list.py` — 빌드 결과 점검용 파일 목록(`keep-list.txt`) 만들기.
- `installer.iss` + `installer_common.iss` — 앱 종료 기다리기(최대 60초), 설치 폴더에 이미 있는 파일은 함부로 지우지 않는 갱신(잔여 파일 보존), 완료 표시(`install-complete.txt`), 그 **다음에** 앱 다시 켜기. 제거 시에도 설정 폴더와 사용자가 저장한 영상은 지우지 않습니다.

## 켜지는 조건

공개키(`update_product.py`의 `PUBLIC_KEY`)가 채워져 있고, 설치판(옆에 `unins000.exe/.dat` 짝)이며, 서명된 `updates/stable-v2.json`이 안내한 버전을 가리킬 때만 **지금 업데이트**가 보입니다. 공개키가 비어 있거나 서명 목록이 없거나 만료되면 오류 없이 "공식 릴리스 페이지에서 직접 받기"만 보입니다. 무설치 실행 파일이나 소스 실행은 언제나 페이지 열기입니다.

다운로드·변환·저장·링크 분석 중에는 받기도 설치도 시작하지 않고 이유를 알립니다. 설치를 시작하기 전에 목록과 설정 저장이 끝나야 앱을 끝냅니다.

## 공개 1.11.x/1.12.0과의 호환 조건

공개 태그 `v1.11.9`와 `v1.12.0`의 `publisher_update.py`를 보면 옛 앱은 아래 규칙을 씁니다.

- 서명 목록: `https://raw.githubusercontent.com/gyqls051-arch/ssakssak-downloader/main/updates/stable.json`
- 목록 형식: `payload`+`signature`, payload 필드는 `schema,product,version,issued,expires,size,sha256,source` 정확히 여덟 개
- 설치 파일: `SsakSsakKimchiDownloader-Setup-v<버전>.exe`
- 설치 파일 주소: `https://github.com/gyqls051-arch/ssakssak-downloader/releases/download/v<버전>/SsakSsakKimchiDownloader-Setup-v<버전>.exe`
- 서명 공개키: `5d9364edec6f4771e015aae0837e781ec3646fbdbaa984ea3ce7e0e853bc5f61`
- 만료는 발행 시각부터 최대 8일, 크기 상한은 400MiB
- 옛 helper는 확인한 설치 파일을 `/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS /AUTORUN=0 /DIR=<설치 폴더>`로 실행하고 `--self-test <health.json>`로 버전을 확인합니다.

이 저장소는 **옛 helper용 열쇠를 다시 쓰지 않습니다.** 그 열쇠는 GitHub 자동 서명 경로에 쓰였고, 옛 클라이언트는 그 서명을 helper 방식으로 설치합니다. 같은 열쇠를 다시 쓰면 새로 없앤 옛 설치 경로가 계속 살아 있게 됩니다. 그래서 공개 1.11.x/1.12.0 사용자는 새 체계로 자동 전환되지 않고, `version.json` 안내를 보고 한 번 릴리스 페이지에서 새 설치 파일을 직접 받아야 합니다.

그래도 릴리스에는 두 이름을 함께 올립니다.

1. 새 앱과 앞으로의 서명 목록이 찾는 고정 이름 `SsakSsakKimchiDownloader-Setup.exe`
2. 이전에 공개한 파일 이름 규칙을 유지하는 `SsakSsakKimchiDownloader-Setup-v<버전>.exe`(같은 바이트)

둘을 함께 올리는 이유는 옛 설치 경로를 다시 켜기 위해서가 아니라, 공개 파일 이름을 바꾸지 않고 사람이 어느 이름으로 받더라도 같은 설치 파일을 확인할 수 있게 하려는 것입니다. `maintenance_assets.py`가 두 사본을 만듭니다.

옛 앱의 공개키와 `main/updates/stable.json`은 보존합니다. 새 앱은 `main/updates/stable-v2.json`과 별도로 만든 운영 공개키를 사용합니다. 공식 후보에는 새 운영 공개키를 채우며, 태그 CI가 `PUBLIC_KEY`(64자리 소문자 16진수, 옛 키 재사용 금지)와 채널 경로(`updates/stable-v2.json`), 고정 설치 파일 이름을 확인하지 못하면 릴리스를 만들지 않습니다. 공개키가 비어 있는 시험 후보는 공식 릴리스 페이지를 열기만 합니다. 옛 앱은 `version.json`으로 새 버전을 알립니다. 옛 앱의 **지금 업데이트**는 기존 Authenticode 검사를 수행하며, 설치가 막히면 **브라우저로 받기**로 바뀝니다. 홈페이지에도 최초 수동 설치를 안내합니다.

### 예약 작업·옛 목록과의 충돌 방지

공개 `main`의 옛 `Trusted downloader maintenance` 예약 워크플로(UTC 01:23·13:23)는 옛 소스에서 `AUTO_PUBLISH=True`로 `updates/stable.json`과 `version.json`을 갱신할 수 있었습니다. 이 저장소의 워크플로는 수동 실행(`workflow_dispatch`)만 남기고 예약 실행을 없앴으며 옛 목록·옛 키를 쓰지 않습니다. 1.12.1을 공개하기 전에 오너가 다음 중 하나를 먼저 해야 합니다.

1. GitHub Actions에서 공개 `main`의 옛 예약 워크플로를 비활성화(Disable workflow)하거나,
2. 이 수동 전용 워크플로를 `main`에 먼저 반영해 예약 실행을 없앤 뒤에 태그를 만든다.

그 전까지는 `version.json`(1.12.1 수동 설치 안내)을 `main`에 올리지 말고, `updates/stable.json`·옛 공개키·옛 예약 설정은 그대로 둡니다. `main`의 `version.json`은 릴리스 자산과 `updates/stable-v2.json`을 확인한 맨 마지막에만 갱신합니다.

## 서명 방식: 릴리스할 때 오너 PC에서 한 번

GitHub가 업데이트 목록을 자동으로 서명하지 않습니다. 새 경로의 개인키는 오너 PC에서 `%LOCALAPPDATA%\SsakKimchi\publisher-keys\SsakSsakKimchiDownloader-v2.key.dpapi`에 DPAPI로 보호합니다. 서명은 릴리스마다 오너가 직접 한 번 하고 기본 유효기간은 1년입니다. 아래 명령에 새 열쇠 경로와 목록 경로를 모두 지정합니다.

### 새 열쇠 만들기 (처음 한 번)

```powershell
$downloaderV2Key = Join-Path $env:LOCALAPPDATA 'SsakKimchi\publisher-keys\SsakSsakKimchiDownloader-v2.key.dpapi'
python tools/publisher_sign.py keygen --key-file $downloaderV2Key --patch update_product.py
```

열쇠를 이미 만들었는데 `PUBLIC_KEY`만 채우지 못했으면 `python tools/publisher_sign.py pubkey --key-file $downloaderV2Key --patch update_product.py`를 씁니다. 이 공개키는 옛 공개 앱의 키와 달라야 하며, 개인키는 이 PC를 벗어나지 않습니다.

### 릴리스할 때 (매번)

1. 태그를 올리면 `.github/workflows/release.yml`이 설치 파일 두 이름, 라이선스·소스 묶음, `SHA256SUMS.txt`를 만들고 설치 파일의 **빌드 증명(attestation)** 을 남긴 뒤 초안 릴리스를 만듭니다.
2. 오너가 초안 릴리스에서 `SsakSsakKimchiDownloader-Setup.exe`를 받아 둡니다.
3. `python tools/publisher_sign.py inspect --setup .\SsakSsakKimchiDownloader-Setup.exe`로 크기와 SHA256을 읽습니다. `SHA256SUMS.txt`에는 해시와 파일 이름만 있고 크기는 없으므로, SHA256을 해당 줄과 눈으로 맞춰 보고 크기는 받은 파일에서 읽은 값을 씁니다.
4. 확인한 값을 직접 넣어 서명합니다. 도구는 먼저 `gh --version`을 확인해 **2.102.0 이상**이 아니면 서명을 거부하고, 그다음 `gh attestation verify`로 이 파일이 같은 태그 커밋의 `release.yml`에서 만들어졌는지 확인합니다. 그 전 버전은 `--signer-workflow` 값이 앞부분만 맞아도 통과시키는 문제가 있습니다. 옛 helper는 이 서명을 쓰지 않으므로 기본 1년 만료를 그대로 써도 됩니다. 열쇠 파일과 `--out`·`--manifest`를 생략해도 새 채널 기본값(`SsakSsakKimchiDownloader-v2.key.dpapi`, `updates/stable-v2.json`)을 쓰므로 옛 목록은 바뀌지 않습니다.

```powershell
$downloaderV2Key = Join-Path $env:LOCALAPPDATA 'SsakKimchi\publisher-keys\SsakSsakKimchiDownloader-v2.key.dpapi'
python tools/publisher_sign.py sign --key-file $downloaderV2Key --out updates/stable-v2.json --version <버전> --size <바이트> --sha256 <소문자64자리> --source <태그의커밋40자리> --setup .\SsakSsakKimchiDownloader-Setup.exe
python tools/publisher_sign.py verify --manifest updates/stable-v2.json
```

5. 초안의 설치 파일과 증명을 확인하고 릴리스를 공개합니다. 공개 주소에서 고정 설치 파일이 준비된 것을 확인한 뒤 검증한 `updates/stable-v2.json`만 **`main` 브랜치에** 올립니다. `updates/stable.json`의 원본 해시가 같은지 확인합니다.
6. 마지막에 **`main` 브랜치의** `version.json`만 갱신합니다. 이 파일은 새 버전 안내에 쓰입니다. 후보 커밋은 태그에 있으므로 `main` 전체를 미리 바꿀 필요가 없습니다.

## 설치 순서

서명 목록 확인 → 설치 파일 받기 → 크기·SHA256·버전 확인 → 목록과 설정 저장 → 확인한 설치 파일 실행(`/SILENT /NORESTART /CLOSEAPPLICATIONS /RELAUNCH=…`) → 앱 종료. 파일 바꾸기와 오류 안내는 Inno 설치 프로그램이 합니다. 설치 프로그램은 완료 표시를 쓴 **뒤** 앱을 다시 켭니다. 앱은 다음 시작에서 완료 표시가 지금 버전과 같을 때만 "업데이트했어요"를 알리고, 표시가 없으면 받은 설치 파일을 남긴 채 "다시 설치하기"를 보여 줍니다.

## 받기 엔진

받기 엔진(yt-dlp·yt-dlp-ejs)과 FFmpeg 준비는 앱 업데이트와 별개입니다. 엔진만 따로 내려받거나 외부 폴더에서 읽지 않고, 검토한 엔진은 앱 안에만 넣어 새 앱 버전으로 배포합니다.
