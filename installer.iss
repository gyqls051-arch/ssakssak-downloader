; 싹싹다운로더 설치본 (Inno Setup 6)
; 컴파일: ISCC.exe installer.iss
; 시험 빌드(다른 앱 ID·이름·폴더): ISCC.exe /DTestBuild=1 installer.iss
; 서명 빌드(앱 exe 를 먼저 서명한 뒤 제거기·설치 파일도 서명): ISCC.exe /DSigned=1 /Sssak=<서명 명령> installer.iss
; 공용 설치 규칙과 [Code] 는 installer_common.iss 에 있다. 이 파일은 앱마다 다른 값과 파일 목록만 적는다.
; ※ 한글이 깨지지 않도록 이 파일은 UTF-8(BOM)으로 저장한다.

#ifdef TestBuild
  ; 시험용 설치는 실제 앱과 겹치지 않도록 앱 ID·이름·설치 폴더·바로가기를 모두 다르게 쓴다.
  #define MyAppId "{{C6D2E7F4-8B53-4A1D-9E62-5F0A3B7C9D18}"
  #define MyAppName "싹싹다운로더 시험"
  #define MyDirName "SsakSsakKimchiDownloader-Test"
  #define MyOutputBaseFilename "SsakSsakKimchiDownloader-Test-Setup"
  #define MyAppUserModelID "SsakKimchi.VideoDownloader.Test"
  #define MySettingsDirName "SsakSsakKimchiDownloader-Test"
  ; 시험용은 오너가 쓰는 실제 앱을 기다리지 않도록 이름이 다르다. 시험 앱은 SSAK_DOWNLOADER_INSTANCE_KEY 로 같은 이름을 쓴다.
  #define MyAppMutex "Local\SsakSsakKimchiDownloader.Application_Test"
#else
  ; AppId 는 앱 고유 식별자. 한 번 정한 뒤 바꾸지 않는다(바꾸면 업데이트가 아니라 별도 앱으로 설치된다).
  #define MyAppId "{{B4C1E7D2-5A83-4F6E-9C21-7E0D34A8F5B9}"
  #define MyAppName "싹싹다운로더"
  #define MyDirName "SsakSsakKimchiDownloader"
  #define MyOutputBaseFilename "SsakSsakKimchiDownloader-Setup"
  #define MyAppUserModelID "SsakKimchi.VideoDownloader"
  ; 앱이 설정과 다운로드 목록을 저장하는 폴더(%LOCALAPPDATA%\SsakSsakKimchiDownloader). 무설치판과 같은 폴더를 이어 쓴다.
  #define MySettingsDirName "SsakSsakKimchiDownloader"
  ; 공개 1.11.x/1.12.0 이 쓰던 단일 실행 잠금과 같다. 새 설치 프로그램이 옛 실행 중 앱도 기다릴 수 있다.
  #define MyAppMutex "Local\SsakSsakKimchiDownloader.Application"
#endif

; 옛 바로가기 이름. 우리 실행 파일을 가리키는 것만 지워 두 개로 남지 않게 한다.
; 공개한 1.11.9 까지의 설치본
#define MyOldAppName "싹싹김치 다운로더"
; 2026-12-16 ~ 12-17 에 만든 미공개 설치본
#define MyDevAppName "싹싹김치 비디오 다운로더"

#define MyAppVersion "1.12.1"
#define MyAppExeName "SsakSsakKimchiDownloader.exe"
; 폴더형 빌드 결과(dist\SsakSsakKimchiDownloader\). 빌드 파일 목록(keep-list.txt)도 그 안에 있다(tools\make_keep_list.py).
#define MyDistDir "SsakSsakKimchiDownloader"
#define MyRepoURL "https://github.com/gyqls051-arch/ssakssak-downloader"
; 제거 확인 문구에 쓰는 기록 이름. 앱이 %LOCALAPPDATA% 에 저장하는 것.
#define MyDataName "다운로드 목록"

#include "installer_common.iss"

[Files]
Source: "dist\{#MyDistDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs uninsneveruninstall
; 라이선스·제3자 고지·소스 안내는 설치 폴더에도 함께 둔다.
Source: "LICENSE"; DestDir: "{app}"; Flags: ignoreversion uninsneveruninstall
Source: "THIRD_PARTY_LICENSES.md"; DestDir: "{app}"; Flags: ignoreversion uninsneveruninstall
Source: "README.md"; DestDir: "{app}"; Flags: ignoreversion uninsneveruninstall
Source: "BRAND-ASSETS.md"; DestDir: "{app}"; Flags: ignoreversion uninsneveruninstall
Source: "docs\licenses\*"; DestDir: "{app}\docs\licenses"; Flags: ignoreversion recursesubdirs createallsubdirs uninsneveruninstall
Source: "docs\AUTOMATIC-UPDATES.md"; DestDir: "{app}\docs"; Flags: ignoreversion uninsneveruninstall
Source: "docs\EULA.txt"; DestDir: "{app}\docs"; Flags: ignoreversion uninsneveruninstall
Source: "docs\PRIVACY.md"; DestDir: "{app}\docs"; Flags: ignoreversion uninsneveruninstall
Source: "docs\THIRD-PARTY-NOTICES.md"; DestDir: "{app}\docs"; Flags: ignoreversion uninsneveruninstall
Source: "build\release-metadata\python-packages.json"; DestDir: "{app}\docs"; Flags: ignoreversion uninsneveruninstall
Source: "build\release-metadata\requirements-release-win.lock"; DestDir: "{app}\docs"; Flags: ignoreversion uninsneveruninstall
Source: "build\release-metadata\bundle-release-lock.json"; DestDir: "{app}\docs"; Flags: ignoreversion uninsneveruninstall

[InstallDelete]
; 옛 이름 바로가기는 우리 실행 파일을 가리키고 사용자가 인수나 단축키를 넣지 않은 것만 지운다.
Type: files; Name: "{autoprograms}\{#MyOldAppName}.lnk"; Check: PointsToApp('{autoprograms}\{#MyOldAppName}.lnk')
Type: files; Name: "{autodesktop}\{#MyOldAppName}.lnk"; Check: PointsToApp('{autodesktop}\{#MyOldAppName}.lnk')
Type: files; Name: "{autoprograms}\{#MyDevAppName}.lnk"; Check: PointsToApp('{autoprograms}\{#MyDevAppName}.lnk')
Type: files; Name: "{autodesktop}\{#MyDevAppName}.lnk"; Check: PointsToApp('{autodesktop}\{#MyDevAppName}.lnk')

[Code]
// 대상이 이번에 설치하는 실행 파일이고 실행 인수와 단축키가 없을 때만 True.
// 사용자가 손본 바로가기와 읽지 못한 바로가기는 남긴다.
// Shell.Application 은 한글 파일 이름을 시스템 언어와 상관없이 읽는다.
function PointsToApp(Link: String): Boolean;
var
  Shell, Folder, Item, Shortcut: Variant;
  Path: String;
begin
  Result := False;
  Path := ExpandConstant(Link);
  if not FileExists(Path) then
    Exit;
  try
    Shell := CreateOleObject('Shell.Application');
    Folder := Shell.NameSpace(ExtractFileDir(Path));
    Item := Folder.ParseName(ExtractFileName(Path));
    Shortcut := Item.GetLink;
    Result := (CompareText(Shortcut.Path, ExpandConstant('{app}\{#MyAppExeName}')) = 0)
      and (Shortcut.Arguments = '') and (Shortcut.Hotkey = 0);
  except
    Log('바로가기를 읽지 못해 남깁니다: ' + Path);
  end;
end;
