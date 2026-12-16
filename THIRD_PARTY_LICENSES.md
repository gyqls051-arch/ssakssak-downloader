# 서드파티 라이선스

싹싹김치 비디오 다운로더의 **고유 코드**에는 [GPL-3.0-only](LICENSE)가 적용됩니다.
1.11.9를 포함한 이전 배포판에는 그 배포판에 들어 있는 라이선스가 적용됩니다.
싹싹김치 이름 · 로고와 OFFCUT 배너 이미지는 [BRAND-ASSETS.md](BRAND-ASSETS.md)에 따로 표시합니다.
아래 제3자 구성요소에는 각 구성요소의 라이선스가 적용됩니다.

이 문서는 요약입니다. 버전까지 적힌 전체 목록은 [docs/THIRD-PARTY-NOTICES.md](docs/THIRD-PARTY-NOTICES.md),
라이선스 원문은 [docs/licenses](docs/licenses)에 있습니다.

## 설치 프로그램에 포함되는 주요 구성요소

| 구성요소 | 라이선스 | 용도 | 포함 형태 |
|---|---|---|---|
| [yt-dlp](https://github.com/yt-dlp/yt-dlp) | Unlicense | 다운로드 엔진 | 앱 EXE 안 |
| [pywebview](https://github.com/r0x0r/pywebview) | BSD-3-Clause | 앱 화면(WebView2) | 앱 EXE 안 |
| [mutagen](https://github.com/quodlibet/mutagen) | **GPL-2.0-or-later** | MP4 표지 그림 넣기 | 앱 EXE 안 |
| [bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider) | **GPL-3.0** | 유튜브 PO Token | 별도 폴더. 서버는 별도 프로세스, yt-dlp 플러그인은 앱 안에서 로드 |
| [Node.js](https://nodejs.org/) | MIT 외 | PO Token 서버 실행 | 별도 실행 파일 |

## 처음 실행할 때 내려받는 구성요소

| 구성요소 | 라이선스 | 비고 |
|---|---|---|
| [FFmpeg](https://ffmpeg.org/) | **LGPL-3.0-or-later** (lgpl 빌드) | 이 저장소의 `ffmpeg-mirror-n9.1-20261215` 릴리스에서 받아 별도 프로그램으로 실행 |

mutagen·bgutil의 원본 소스와 bgutil 수정 소스는 릴리스의 `third-party-corresponding-sources.zip`에 있습니다.
FFmpeg 대응 소스는 FFmpeg ZIP과 같은 릴리스에 있습니다. 파일 이름과 핀 규칙은
[docs/LICENSE_COMPLIANCE_NOTES.md](docs/LICENSE_COMPLIANCE_NOTES.md) 1절에 있습니다.
