; ============================================================
;  싹싹다운로더 - canonical signed Inno Setup script
;  build_installer.bat만 공식 릴리스 진입점으로 사용한다.
;  내부 앱 EXE는 build\app에 생성되며 공개 배포하면 안 된다.
;  ※ 이 파일은 반드시 UTF-8(BOM) 인코딩으로 저장해야 한글이 안 깨짐.
; ============================================================

#ifndef MyAppVersion
  #error MyAppVersion must be supplied by build_installer.bat
#endif
#ifndef MyFileVersion
  #error MyFileVersion must be supplied by build_installer.bat
#endif

#ifndef PotBundleDir
#define PotBundleDir "potprovider"
#endif

#define MyAppName "싹싹다운로더"
; 옛 바로가기 이름. 우리 실행 파일을 가리키는 것만 지워 두 개로 남지 않게 한다.
; 공개한 1.11.9 까지의 설치본
#define MyOldAppName "싹싹김치 다운로더"
; 2026-12-16 ~ 12-17 에 만든 미공개 설치본
#define MyDevAppName "싹싹김치 비디오 다운로더"
; 작업 표시줄이 앱을 알아보는 이름. window_frame.py 의 APP_USER_MODEL_ID 와 같아야 한다.
#define MyAppUserModelID "SsakKimchi.VideoDownloader"
#define MyAppPublisher "싹싹김치"
#define MyAppURL "https://github.com/gyqls051-arch/ssakssak-downloader"
#define MyAppExeName "SsakSsakKimchiDownloader.exe"

[Setup]
; AppId 는 앱 고유 식별자. 절대 바꾸지 말 것 (바꾸면 업데이트가 아니라 별도 앱으로 설치됨)
AppId={{B4C1E7D2-5A83-4F6E-9C21-7E0D34A8F5B9}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} v{#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases/latest
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription={#MyAppName} 설치 프로그램
VersionInfoProductName={#MyAppName}
VersionInfoVersion={#MyFileVersion}
VersionInfoTextVersion={#MyAppVersion}
VersionInfoProductVersion={#MyFileVersion}
VersionInfoProductTextVersion={#MyAppVersion}
; 관리자 권한 불필요 - 사용자 폴더(AppData\Local\Programs)에 설치
PrivilegesRequired=lowest
DefaultDirName={autopf}\SsakSsakKimchiDownloader
DisableProgramGroupPage=yes
; 안내만 보여 주고 동의를 요구하지 않는다. GPL 프로그램은 받아서 실행하는 데 동의가 필요 없다.
InfoBeforeFile=docs\EULA.txt
OutputDir=dist
; updater와 GitHub release가 공유하는 유일한 공개 실행 자산 이름.
OutputBaseFilename=SsakSsakKimchiDownloader-Setup-v{#MyAppVersion}
SetupIconFile=app.ico
; 화면 배율(100 · 125 · 150 · 200%)마다 맞는 그림을 설치 프로그램이 고른다.
WizardImageFile=installer_art\inno-side-*.bmp
WizardSmallImageFile=installer_art\inno-small-*.bmp
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; build_installer.bat이 --signtool=release=... 를 반드시 주입한다.
#ifndef UnsignedManualBuild
SignTool=release
SignedUninstaller=yes
SignedUninstallerDir=build\signed-uninstaller
#else
SignedUninstaller=no
#endif

[Languages]
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"

[Tasks]
; 바탕화면 아이콘 - 기본 체크됨
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
; PO Token 서버·Node package·플러그인 폴더는 통째로 지운 뒤 새로 복사한다.
; 설치된 파일은 번들과 정확히 같아야 한다.
Type: filesandordirs; Name: "{app}\potprovider\server"
Type: filesandordirs; Name: "{app}\potprovider\plugin"
Type: files; Name: "{autoprograms}\{#MyOldAppName}.lnk"; Check: PointsToApp('{autoprograms}\{#MyOldAppName}.lnk')
Type: files; Name: "{autodesktop}\{#MyOldAppName}.lnk"; Check: PointsToApp('{autodesktop}\{#MyOldAppName}.lnk')
Type: files; Name: "{autoprograms}\{#MyDevAppName}.lnk"; Check: PointsToApp('{autoprograms}\{#MyDevAppName}.lnk')
Type: files; Name: "{autodesktop}\{#MyDevAppName}.lnk"; Check: PointsToApp('{autodesktop}\{#MyDevAppName}.lnk')

[Files]
; 서명·버전 검증을 마친 내부 앱. 이 raw EXE 자체는 배포 금지.
Source: "build\app\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
; 유튜브 PO Token 공급자 (Node.js 런타임 + 토큰 서버 + yt-dlp 플러그인).
Source: "{#PotBundleDir}\*"; DestDir: "{app}\potprovider"; Flags: ignoreversion recursesubdirs createallsubdirs
; yt-dlp는 hash-locked Python release environment에서 PyInstaller 앱 내부에 포함한다.
; writable external engine은 publisher provenance 경계를 우회하므로 설치하지 않는다.
; 사용자에게 제공해야 하는 정책·제3자 고지와 실제 release dependency inventory.
Source: "docs\licenses\*"; DestDir: "{app}\docs\licenses"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "docs\AUTOMATIC-UPDATES.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "docs\EULA.txt"; DestDir: "{app}\docs"; Flags: ignoreversion
; 앱 라이선스(GPL-3.0-only) 원문과, 따로 표시하는 이름·로고·광고 이미지 안내.
Source: "LICENSE"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "BRAND-ASSETS.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "docs\PRIVACY.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "docs\THIRD-PARTY-NOTICES.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "build\release-metadata\python-packages.json"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "build\release-metadata\requirements-release-win.lock"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "build\release-metadata\bundle-release-lock.json"; DestDir: "{app}\docs"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; AppUserModelID: "{#MyAppUserModelID}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; AppUserModelID: "{#MyAppUserModelID}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
; 앱 자동 업데이트는 /SILENT /AUTORUN=1로 설치한 뒤 새 버전을 다시 띄운다.
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall; Check: WantsAutoRun

[Code]
// 앱 자동 업데이트로 실행됐는지(/AUTORUN=1) 판별.
function WantsAutoRun(): Boolean;
begin
  Result := ExpandConstant('{param:AUTORUN|0}') = '1';
end;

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

// 수동/자동 재설치 전 {app} 내부 실행 프로세스(구버전 앱·내장 PO Token 서버)만 정리해
// Restart Manager 의 '모든 응용 프로그램을 자동으로 닫지 못했습니다' 오류를 방지한다.
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
  AppDir, EscapedDir, PsExe, Script: String;
begin
  Result := '';
  AppDir := ExpandConstant('{app}');
  if FileExists(AppDir + '\{#MyAppExeName}') or FileExists(AppDir + '\potprovider\node.exe') then
  begin
    PsExe := ExpandConstant('{win}\Sysnative\WindowsPowerShell\v1.0\powershell.exe');
    if (not IsWin64) or (not FileExists(PsExe)) then
      PsExe := ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe');
    if FileExists(PsExe) then
    begin
      EscapedDir := AppDir;
      StringChangeEx(EscapedDir, '''', '''''', True);
      Script := '$d = [IO.Path]::GetFullPath(''' + EscapedDir + ''').TrimEnd(''\'') + ''\''; ' +
                'Get-Process -Name ''SsakSsakKimchiDownloader'',''node'' -ErrorAction SilentlyContinue | ' +
                'Where-Object { $_.Path -and ([IO.Path]::GetFullPath($_.Path)).StartsWith($d, [StringComparison]::OrdinalIgnoreCase) } | ' +
                'Stop-Process -Force -ErrorAction SilentlyContinue; Start-Sleep -Milliseconds 400';
      Exec(PsExe, '-NoProfile -NonInteractive -WindowStyle Hidden -Command "' + Script + '"',
           '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    end;
  end;
end;
