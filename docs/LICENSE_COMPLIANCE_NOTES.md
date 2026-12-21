# 제3자 구성요소와 보안 경계 안내

구성요소별 라이선스와 버전은 [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)에, 라이선스 원문은 [licenses](licenses)에 있습니다.
다른 파일이 절 번호로 참조하므로 1절과 5절의 번호는 바꾸지 않습니다. 2~4절은 쓰지 않습니다.

## 1. FFmpeg

### 구성요소

- 앱이 쓰는 빌드는 `ffmpeg-n9.1-36-g6a99270c64-win64-lgpl-9.1.zip`(LGPL-3.0-or-later, `--enable-version3`, `--enable-gpl` 없음)입니다. 이름·크기·SHA-256은 `main.py`의 pin으로 고정합니다.
- 앱은 이 파일을 저장소의 `ffmpeg-mirror-n9.1-20261215` 릴리스에서 받아 검증한 뒤 별도 프로세스로 실행합니다. 앱 EXE에 링크하거나 포함하지 않습니다.
- FFmpeg 본체 commit은 [`6a99270c64693cc15df80e2fc8ce6b1628a954b5`](https://github.com/FFmpeg/FFmpeg/commit/6a99270c64693cc15df80e2fc8ce6b1628a954b5), 빌드 스크립트 commit은 [`0b392d468c422feddf541738819e53fcc5a857c4`](https://github.com/FFmpeg-Builds/FFmpeg-Builds/commit/0b392d468c422feddf541738819e53fcc5a857c4)입니다.
- 이 빌드에는 libx264가 없습니다. MP4 호환 변환은 `main.py`의 `MP4_H264_ENCODERS` 순서대로 `h264_mf`, `libopenh264`를 씁니다.

### 대응 소스 묶음의 위치와 핀 규칙

대응 소스 묶음은 FFmpeg ZIP과 같은 미러 릴리스에 별도 파일로 둡니다. GitHub의 파일 크기 한도 때문에 여러 개로 나눌 수 있으며, 저장소 루트의 `ffmpeg-corresponding-sources.json`에 전부 적어 고정합니다.

```json
{"binary_sha256": "main.py의 FFMPEG_ARCHIVE_SHA256과 같은 값",
 "assets": [
   {"asset": "…-sources-1of2.tar", "size": 바이트 수, "sha256": "첫 묶음의 SHA-256"},
   {"asset": "…-sources-2of2.tar", "size": 바이트 수, "sha256": "둘째 묶음의 SHA-256"}]}
```

- 핀 파일이 없거나 값이 하나라도 맞지 않으면 새 릴리스 후보를 만들거나, 미러에 FFmpeg를 올리거나, 앱을 공개하지 않습니다(`release_gate.py`의 `publication_failures()`).
- 소스 묶음 중 하나라도 파일명이나 SHA-256이 FFmpeg ZIP과 같거나, 같은 묶음을 두 번 적으면 거부합니다. `1of2`처럼 나눈 이름이면 모든 조각이 있어야 합니다. FFmpeg pin을 바꾸면 소스 묶음도 다시 고정해야 합니다.
- 미러에 실제로 올라간 모든 파일의 이름·크기·SHA-256은 `maintenance.py`가 후보 생성, 미러 업로드, 앱 공개 직전에 각각 확인합니다.
- 핀 파일은 소스 묶음을 모두 올리고 내용을 사람이 확인한 뒤에만 추가합니다.

## 5. PO Token 서버의 남은 위험 (보안)

라이선스가 아니라 `pot_guard/ssak_guard.js`의 경계에 관한 기록입니다. 유튜브 토큰을 만들려면 Google이 내려주는 BotGuard JavaScript를 실행해야 하고, 업스트림 방식은 그 코드를 서버 프로세스 안에서 실행합니다.

### 지금 막는 것

- Node 22의 `--permission`으로 파일 쓰기, 서버 폴더 밖 읽기, 자식 프로세스, worker, 네이티브 애드온을 차단합니다.
- 스크립트 주소는 `https://www.google.com/js/(th|bg)/….js`만, 그 밖의 요청은 `/att/get`과 `GenerateIT` 두 주소만 허용합니다. 프록시와 리디렉션은 쓰지 않습니다.
- 웹 페이지와 `/att/get`에서 받은 challenge, `GenerateIT` 응답은 같은 형식 검사를 거칩니다.
- 서버는 `127.0.0.1`의 임의 포트에서 실행할 때마다 바뀌는 토큰으로만 답합니다. 동시 작업 6개, 작업당 40초, 연결 32개, 캐시 8개로 제한하고 앱이 끝나면 함께 끝납니다.
- 사용자 환경변수(비밀값·프록시·`NODE_OPTIONS`)는 물려주지 않습니다.

### 막지 못하는 것

- **Node의 권한 모델은 악의적인 코드를 가두는 샌드박스가 아닙니다.** Node 공식 문서도 신뢰한 코드의 실수를 줄이는 용도라고 설명합니다. Google 스크립트나 전송 경로가 침해되면 그 코드는 서버 프로세스의 메모리(인증 토큰 포함)를 읽을 수 있습니다.
- **Node 22에는 네트워크 권한 제한이 없습니다.** 주소 허용 목록은 우리 fetch를 거치는 요청에만 적용됩니다. 실행된 스크립트가 다른 방법으로 연결하는 것은 막지 못합니다.
- **스크립트 내용의 무결성은 확인하지 못합니다.** Google이 검증용 해시나 서명을 공개하지 않아 TLS와 고정 주소만 믿습니다.
- 주소의 IP가 바뀌는 문제(DNS)는 서버 쪽에서 따로 고정하지 않습니다.
- 같은 Windows 계정으로 실행되는 악성 프로그램은 서버가 아니라 앱 자체를 공격할 수 있으므로 이 설계의 보호 대상이 아닙니다.

더 줄이려면 AppContainer나 제한된 토큰 같은 Windows 격리로 서버를 실행하거나, 네트워크 권한을 지원하는 Node LTS로 올리는 방법을 별도 작업으로 검토합니다.
