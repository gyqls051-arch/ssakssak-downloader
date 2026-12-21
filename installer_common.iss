; 싹싹김치 설치본 공용 조각 (Inno Setup 6 / ISPP).
; 두 저장소에 같은 사본이 있습니다. 고치면 함께 고쳐야 합니다.
; 사본 버전: 4 (신뢰 배포 목록 기반 소유권 · UTF-8 소유 목록 · 이전 목록 호환 · 링크 차단)
; 이 파일을 쓰는 installer.iss 에서 다음을 먼저 정의한다.
;   MyAppId, MyAppName, MyDirName, MyOutputBaseFilename, MyAppUserModelID, MySettingsDirName,
;   MyAppVersion, MyAppExeName, MyRepoURL, MyDataName, MyDistDir(dist 아래 앱 폴더 이름), MyAppMutex(앱의 단일 실행 잠금 이름, 'Local\...')
; 시험 빌드는 /DTestBuild=1, 서명 빌드는 /DSigned=1 과 /Sssak=<서명 명령> 을 넘긴다.
; ※ 한글이 깨지지 않도록 이 파일은 UTF-8(BOM)으로 저장한다.

[Setup]
AppId={#MyAppId}
; 공식 엔진은 항상 새 번호의 제거 로그를 만든다. 기존 제거기 쌍은 검증된 설치 기록이 있을 때만 우리가 정리한다.
UninstallLogMode=new
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} v{#MyAppVersion}
AppPublisher=싹싹김치
AppPublisherURL=https://www.ssakkimchi.com
AppSupportURL={#MyRepoURL}/issues
AppUpdatesURL={#MyRepoURL}/releases/latest
VersionInfoCompany=싹싹김치
VersionInfoDescription={#MyAppName} 설치
VersionInfoProductName={#MyAppName}
VersionInfoProductVersion={#MyAppVersion}
VersionInfoVersion={#MyAppVersion}
VersionInfoTextVersion={#MyAppVersion}
VersionInfoCopyright=Copyright 2026 싹싹김치
; 관리자 권한 없이 사용자 폴더(%LOCALAPPDATA%\Programs)에 설치한다.
PrivilegesRequired=lowest
DefaultDirName={autopf}\{#MyDirName}
DisableProgramGroupPage=yes
LicenseFile=LICENSE
OutputDir=dist
OutputBaseFilename={#MyOutputBaseFilename}
SetupIconFile=assets\brand\app.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
#ifdef Signed
; ISCC 에 /Sssak=<서명 명령> 으로 넘긴 서명 도구로 설치 파일과 제거기를 서명한다.
SignTool=ssak
SignedUninstaller=yes
#endif

[Languages]
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"

; keep-list.txt는 빌드 결과 점검용이다. 이전 파일의 소유권을 증명하지 않는다.
#if !FileExists("dist\" + MyDistDir + "\keep-list.txt")
  #error dist\{#MyDistDir}\keep-list.txt 가 없습니다. make_keep_list.py 를 먼저 돌리세요.
#endif

; 시험용 설치 파일(TestHarness)은 바로 가기·자동 실행을 만들지 않는다.
#ifndef TestHarness
[Tasks]
Name: "desktopicon"; Description: "바탕 화면에 바로 가기 만들기"; GroupDescription: "추가 아이콘:"

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; AppUserModelID: "{#MyAppUserModelID}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; AppUserModelID: "{#MyAppUserModelID}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{#MyAppName} 지금 실행"; Flags: nowait postinstall skipifsilent
#endif

[Code]
var
  SsakBackupDir: String;
  SsakManifestCount: Integer;
  SsakManifest: TArrayOfString;
  SsakBackupRootDir: String;
  SsakInstallFinalized, SsakInstallStarted, SsakPrepareMutated: Boolean;
  SsakRegKeyExisted: Boolean;
  SsakRegNames, SsakRegValues, SsakRegKinds, SsakRegPreserved: TArrayOfString;
  SsakRegCount, SsakRegPreservedCount: Integer;
  SsakRollbackTrusted: TArrayOfString;
  SsakRollbackHasTrusted: Boolean;
  SsakRollbackConflictLines: String;
  SsakRollbackConflicts: Integer;
  SsakPrepareConflictCount: Integer;

const
  SSAK_MANIFEST_NAME = '.ssak-owned-files.txt';
  SSAK_PACKAGE_LIST_NAME = '.ssak-package-files.txt';
  SSAK_OWNED_HEADER_V1 = '# ssak-owned-v1';
  SSAK_OWNED_HEADER_V2 = '# ssak-owned-v2-utf8';
  SSAK_PACKAGE_HEADER = '# ssak-package-v1-utf8';
  SSAK_INSTALL_MARKER_NAME = 'install-complete.txt';
  SSAK_INSTALL_RECORD_NAME = '.ssak-install-record.txt';
  SSAK_INSTALL_RECORD_HEADER = '# ssak-install-record-v1';

function GetFileAttributesW(lpFileName: String): DWORD; external 'GetFileAttributesW@kernel32.dll stdcall';
const
  SSAK_INVALID_ATTR = $FFFFFFFF;

function PrepareTransitionBackup(const AppDir: String): String; forward;
procedure WriteOwnedManifest(const AppDir: String); forward;
procedure RemoveOwnedInstalledFiles(const AppDir: String); forward;
procedure WriteInstallRecord(const AppDir: String); forward;
procedure AddRollbackConflict(const Message: String); forward;
function IsRegularNoReparse(const Path: String): Boolean; forward;

// 앱 안 업데이트로 떠 있는 설치 프로그램은 앱이 아직 끝나지 않았을 수 있다(앱은 설치 프로그램이 뜬 것을 확인한 뒤에 끝난다).
// 앱이 끝나기를 최대 60초 기다린 뒤 시작한다. 직접 설치할 때(/RELAUNCH 없음)는 기다리지 않는다.
function InitializeSetup(): Boolean;
var
  Waited: Integer;
begin
  Result := True;
  SsakPrepareMutated := False;
  if ExpandConstant('{param:RELAUNCH|}') <> '' then
  begin
    Waited := 0;
    while CheckForMutexes('{#MyAppMutex}') and (Waited < 60000) do
    begin
      Sleep(250);
      Waited := Waited + 250;
    end;
  end;
end;

// 앱 안 업데이트일 때만(/RELAUNCH 가 있을 때) 앱을 다시 켠다. 반드시 완료 표시를 쓴 뒤에 부른다.
// Inno 는 [Run] 을 ssPostInstall 보다 먼저 하므로 [Run] 으로는 이 순서를 지킬 수 없다.
procedure RelaunchApp();
var
  Mode, Args: String;
  ResultCode: Integer;
begin
  Mode := ExpandConstant('{param:RELAUNCH|}');
  if (Mode <> 'normal') and (Mode <> 'minimized') then
    Exit;
  Args := '';
  if Mode = 'minimized' then
    Args := '--minimized';
  Log('RelaunchApp: starting the app (mode ' + Mode + ')');
  Exec(ExpandConstant('{app}\{#MyAppExeName}'), Args, '', SW_SHOWNORMAL, ewNoWait, ResultCode);
end;

// 과거 저장 위치와 사용자 파일을 구분할 신뢰 가능한 이전 해시 목록이 없어 잔여 파일을 보존한다.
procedure CurStepChanged(CurStep: TSetupStep);
var
  HookScript: String;
  ResultCode: Integer;
begin
  if CurStep = ssInstall then
  begin
    SsakInstallStarted := True;
    DeleteFile(ExpandConstant('{app}\install-complete.txt'));
    Exit;
  end;
  if CurStep <> ssPostInstall then
    Exit;
#ifdef SSAK_TEST_AFTER_BACKUP_HOOK
  HookScript := GetEnv('SSAK_TEST_BEFORE_FINALIZE_SCRIPT');
  if HookScript <> '' then
  begin
    if (not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), '-NoProfile -ExecutionPolicy Bypass -File "' + HookScript + '"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode)) or (ResultCode <> 0) then
      RaiseException('QA before-finalize test hook failed');
  end;
  if GetEnv('SSAK_TEST_FAIL_BEFORE_FINALIZE') <> '' then
    RaiseException('QA deliberate failure before finalize');
#endif
  SaveStringToFile(ExpandConstant('{app}\install-complete.txt'), '{#MyAppVersion}', False);
  Log('InstallMarker: install-complete.txt written ({#MyAppVersion})');
  WriteInstallRecord(ExpandConstant('{app}'));
  WriteOwnedManifest(ExpandConstant('{app}'));
  SsakInstallFinalized := True;
  RelaunchApp();
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    RemoveOwnedInstalledFiles(ExpandConstant('{app}'));
end;

// 설치 폴더의 그 실행 파일 하나가 실행 중일 때만 정상 종료(창 닫기)를 요청한다.
// 경로는 명령 문자열에 이어 붙이지 않고 작업 폴더(WorkingDir)로 넘긴다.
// 강제 종료하지 않으며, 닫히지 않으면 안내하고 설치를 멈춘다.
function RunCloseScript(const AppDir: String; var ResultCode: Integer): Boolean;
var
  PsExe, Params, Script: String;
begin
  PsExe := ExpandConstant('{win}\Sysnative\WindowsPowerShell\v1.0\powershell.exe');
  if (not IsWin64) or (not FileExists(PsExe)) then
    PsExe := ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe');
  if not FileExists(PsExe) then
  begin
    ResultCode := -1;
    Result := False;
    Exit;
  end;
  Script := '$dir = $PWD.ProviderPath; ' +
    '$exe = [IO.Path]::GetFullPath((Join-Path $dir ''{#MyAppExeName}'')); ' +
    '$name = [IO.Path]::GetFileNameWithoutExtension(''{#MyAppExeName}''); ' +
    '$procs = @(Get-Process -Name $name -ErrorAction SilentlyContinue | Where-Object { try { $_.Path -and [string]::Equals([IO.Path]::GetFullPath($_.Path), $exe, [StringComparison]::OrdinalIgnoreCase) } catch { $false } }); ' +
    'if ($procs.Count -eq 0) { exit 0 }; ' +
    'foreach ($p in $procs) { $null = $p.CloseMainWindow() }; ' +
    'foreach ($p in $procs) { if (-not $p.WaitForExit(20000)) { exit 2 } }; ' +
    'exit 0';
  Params := '-NoProfile -NonInteractive -WindowStyle Hidden -Command "' + Script + '"';
  Result := Exec(PsExe, Params, AppDir, SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

function NormalizedDir(const Dir: String): String;
begin
  Result := RemoveBackslashUnlessRoot(Trim(Dir));
end;

function IsSystemDir(const Dir: String): Boolean;
var
  D: String;
begin
  D := NormalizedDir(Dir);
  Result := (D = '') or (Length(D) <= 3)
    or PathSame(D, NormalizedDir(ExpandConstant('{win}')))
    or PathSame(D, NormalizedDir(ExpandConstant('{sys}')))
    or PathSame(D, NormalizedDir(ExpandConstant('{syswow64}')))
    or PathSame(D, NormalizedDir(ExpandConstant('{autopf}')))
    or PathSame(D, NormalizedDir(ExpandConstant('{localappdata}')))
    or PathSame(D, NormalizedDir(ExpandConstant('{commonappdata}')))
    or PathSame(D, NormalizedDir(ExpandConstant('{userdocs}')))
    or PathSame(D, NormalizedDir(ExpandConstant('{userdesktop}')));
end;

function DirHasEntries(const Dir: String): Boolean;
var
  FindRec: TFindRec;
begin
  Result := False;
  if FindFirst(AddBackslash(Dir) + '*', FindRec) then
  begin
    repeat
      if (FindRec.Name <> '.') and (FindRec.Name <> '..') then
        Result := True;
    until Result or (not FindNext(FindRec));
    FindClose(FindRec);
  end;
end;

// Inno Setup 은 [Setup] AppId 의 상수({...})를 확장해 "<확장된 AppId>_is1" 이름으로 제거 정보를 등록한다.
// 조회 키도 같은 규칙(ExpandConstant)으로 여기서 한 번만 만들어 등록 키와 어긋나지 않게 한다.
function UninstallRegistryKey: String;
begin
  Result := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\' + ExpandConstant('{#MyAppId}_is1');
end;

// 이 앱 ID 로 설치된 폴더인지 레지스트리의 제거 정보로 확인한다.
function InstalledByUs(const Dir: String): Boolean;
var
  Key, Value: String;
begin
  Result := False;
  Key := UninstallRegistryKey;
  if RegQueryStringValue(HKEY_CURRENT_USER, Key, 'InstallLocation', Value) then
    Result := (Value <> '') and PathSame(NormalizedDir(Value), NormalizedDir(Dir));
  if (not Result) and RegQueryStringValue(HKEY_CURRENT_USER, Key, 'UninstallString', Value) then
    Result := (Value <> '') and PathSame(NormalizedDir(ExtractFileDir(RemoveQuotes(Value))), NormalizedDir(Dir));
end;

function BackupBaseDir: String;
begin
#ifdef TestBackupDir
  Result := '{#TestBackupDir}';
#else
  Result := AddBackslash(ExpandConstant('{localappdata}')) + 'SsakKimchi\InstallBackup';
#endif
end;

function PathChainHasReparse(const Path: String): Boolean;
var
  Cur, Parent: String;
  Attr: DWORD;
begin
  Result := False;
  Cur := RemoveBackslashUnlessRoot(Trim(Path));
  while Cur <> '' do
  begin
    if DirExists(Cur) or FileExists(Cur) then
    begin
      Attr := GetFileAttributesW(Cur);
      if Attr = SSAK_INVALID_ATTR then
      begin
        Result := True;
        Exit;
      end;
      if (Attr and FILE_ATTRIBUTE_REPARSE_POINT) <> 0 then
      begin
        Result := True;
        Exit;
      end;
    end;
    Parent := ExtractFileDir(Cur);
    if (Parent = Cur) or (Parent = '') then
      Break;
    Cur := Parent;
  end;
end;

function TreeHasReparse(const Dir: String): Boolean;
var
  R: TFindRec;
  Child: String;
begin
  Result := False;
  if not FindFirst(AddBackslash(Dir) + '*', R) then
    Exit;
  try
    repeat
      if (R.Name <> '.') and (R.Name <> '..') then
      begin
        if (R.Attributes and FILE_ATTRIBUTE_REPARSE_POINT) <> 0 then
        begin
          Result := True;
          Exit;
        end;
        if (R.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0 then
        begin
          Child := AddBackslash(Dir) + R.Name;
          if TreeHasReparse(Child) then
          begin
            Result := True;
            Exit;
          end;
        end;
      end;
    until not FindNext(R);
  finally
    FindClose(R);
  end;
end;

function CopyBackupTree(const Src, Dst: String): Boolean;
var
  R: TFindRec;
  S, D: String;
begin
  Result := False;
  if not ForceDirectories(Dst) then
    Exit;
  if FindFirst(AddBackslash(Src) + '*', R) then
  begin
    try
      repeat
        if (R.Name <> '.') and (R.Name <> '..') then
        begin
          if (R.Attributes and FILE_ATTRIBUTE_REPARSE_POINT) <> 0 then
            Exit;
          S := AddBackslash(Src) + R.Name;
          D := AddBackslash(Dst) + R.Name;
          if (R.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0 then
          begin
            if not CopyBackupTree(S, D) then
              Exit;
          end
          else if not FileCopy(S, D, False) then
            Exit;
        end;
      until not FindNext(R);
    finally
      FindClose(R);
    end;
  end;
  Result := True;
end;

function PrepareTransitionBackup(const AppDir: String): String;
var
  Base, Stamp, Candidate, Info: String;
  I: Integer;
begin
  Result := '';
  SsakBackupDir := '';
  if (not DirExists(AppDir)) or (not DirHasEntries(AppDir)) then
    Exit;
  Base := BackupBaseDir;
  if PathChainHasReparse(Base) then
  begin
    Result := '백업 경로에 링크(정션)가 있어 기존 파일을 안전하게 보관할 수 없습니다. 지원 안내를 확인해 주세요.';
    Exit;
  end;
  if not ForceDirectories(Base) then
  begin
    Result := '기존 파일을 백업할 폴더를 만들지 못해 설치를 멈췄습니다. 설치 폴더의 파일을 먼저 다른 위치에 복사해 주세요.';
    Exit;
  end;
  if PathChainHasReparse(Base) then
  begin
    Result := '백업 경로에 링크(정션)가 있어 기존 파일을 안전하게 보관할 수 없습니다. 지원 안내를 확인해 주세요.';
    Exit;
  end;
  Stamp := GetDateTimeString('yyyymmddhhnnss', '-', '_');
  Candidate := AddBackslash(Base) + 'inno-' + Stamp;
  I := 1;
  while DirExists(Candidate) do
  begin
    Inc(I);
    Candidate := AddBackslash(Base) + 'inno-' + Stamp + '-' + IntToStr(I);
  end;
  if not CopyBackupTree(AppDir, AddBackslash(Candidate) + 'files') then
  begin
    Result := '기존 파일을 백업하지 못해 설치를 멈췄습니다. 설치 폴더의 파일을 먼저 다른 위치에 복사해 주세요.';
    Exit;
  end;
  Info := '이 폴더는 설치 전 기존 설치 폴더의 파일을 그대로 복사한 백업입니다.' + #13#10 +
    '설치가 실패하거나 원래 파일이 필요하면 files 폴더의 내용을 설치 폴더로 되돌려 놓으세요.' + #13#10 +
    '백업 안의 옛 제거 프로그램은 실행하지 마세요.' + #13#10 +
    '원래 설치 폴더: ' + AppDir + #13#10;
  SaveStringToFile(AddBackslash(Candidate) + 'README.txt', Info, False);
  Log('SsakBackupDir=' + Candidate);
  SsakBackupDir := Candidate;
  SsakBackupRootDir := AppDir;
end;

function IsUninstallerFile(const Rel: String): Boolean;
var
  Low: String;
begin
  Low := LowerCase(Rel);
  Result := (ExtractFileDir(Rel) = '') and (Copy(Low, 1, 5) = 'unins')
    and ((ExtractFileExt(Low) = '.exe') or (ExtractFileExt(Low) = '.dat'));
end;

// Inno 6.7 의 Pos 는 비ASCII 문자가 앞에 있으면 위치가 어긋난다. Pos 없이 문자 단위로 검사한다.
function IsSafeRelativePath(const Rel: String): Boolean;
var
  I, SegStart: Integer;
  Seg: String;
  C: Char;
begin
  Result := False;
  if (Rel = '') or (Rel[1] = '\') or (Rel[1] = '/') then
    Exit;
  SegStart := 1;
  for I := 1 to Length(Rel) do
  begin
    C := Rel[I];
    if C = ':' then
      Exit;
    if C = '/' then
      Exit;
    if C = '\' then
    begin
      Seg := Copy(Rel, SegStart, I - SegStart);
      if (Seg = '') or (Seg = '.') or (Seg = '..') then
        Exit;
      SegStart := I + 1;
    end;
  end;
  Seg := Copy(Rel, SegStart, Length(Rel) - SegStart + 1);
  if (Seg = '') or (Seg = '.') or (Seg = '..') then
    Exit;
  Result := True;
end;

function IsHexHash(const Hash: String): Boolean;
var
  I: Integer;
  C: Char;
begin
  Result := Length(Hash) = 64;
  if not Result then
    Exit;
  for I := 1 to 64 do
  begin
    C := Hash[I];
    if not (((C >= '0') and (C <= '9')) or ((C >= 'a') and (C <= 'f'))) then
    begin
      Result := False;
      Exit;
    end;
  end;
end;

function IsReservedControlPath(const Rel: String): Boolean;
begin
  Result := (CompareText(Rel, SSAK_MANIFEST_NAME) = 0)
    or (CompareText(Rel, SSAK_PACKAGE_LIST_NAME) = 0)
    or (CompareText(Rel, SSAK_INSTALL_RECORD_NAME) = 0)
    or IsUninstallerFile(Rel);
end;

procedure AddOwnedLine(const Rel, Hash: String);
begin
  SetArrayLength(SsakManifest, SsakManifestCount + 1);
  SsakManifest[SsakManifestCount] := Rel + #9 + Hash;
  SsakManifestCount := SsakManifestCount + 1;
end;

procedure DiscardOwnedManifest(const ManifestPath: String);
begin
  if FileExists(ManifestPath) and (not PathChainHasReparse(ManifestPath)) then
  begin
    if DeleteFile(ManifestPath) then
      Log('Manifest: removed stale ownership list')
    else
      Log('Manifest: could not remove stale ownership list');
  end;
end;

// 빌드가 실제로 배포하는 파일 목록(.ssak-package-files.txt)의 경로와 해시를 기준으로만
// 설치 직후 현재 파일의 해시가 그대로인 것만 소유로 기록한다. 설치 폴더를 훑어 추정하지 않는다.
procedure WriteOwnedManifest(const AppDir: String);
var
  ManifestPath, PackagePath, MarkerPath, Line, Rel, Hash, Full, CurrentHash: String;
  Trusted: TArrayOfString;
  I, ValidEntries: Integer;
begin
  ManifestPath := AddBackslash(AppDir) + SSAK_MANIFEST_NAME;
  PackagePath := AddBackslash(AppDir) + SSAK_PACKAGE_LIST_NAME;
  if PathChainHasReparse(AppDir) or TreeHasReparse(AppDir) then
  begin
    Log('Manifest: skipped because of reparse point');
    Exit;
  end;
  SetArrayLength(SsakManifest, 1);
  SsakManifest[0] := SSAK_OWNED_HEADER_V2;
  SsakManifestCount := 1;

  if (not FileExists(PackagePath)) or PathChainHasReparse(PackagePath) then
  begin
    Log('Manifest: trusted package list missing or linked; files kept');
    DiscardOwnedManifest(ManifestPath);
    Exit;
  end;
  if not LoadStringsFromFile(PackagePath, Trusted) then
  begin
    Log('Manifest: trusted package list unreadable; files kept');
    DiscardOwnedManifest(ManifestPath);
    Exit;
  end;
  if (GetArrayLength(Trusted) = 0) or (Trusted[0] <> SSAK_PACKAGE_HEADER) then
  begin
    Log('Manifest: trusted package list header mismatch; files kept');
    DiscardOwnedManifest(ManifestPath);
    Exit;
  end;

  ValidEntries := 0;
  for I := 1 to GetArrayLength(Trusted) - 1 do
  begin
    Line := Trusted[I];
    if Trim(Line) = '' then
      Continue;
    if (Length(Line) <= 65) or (Copy(Line, Length(Line) - 64, 1) <> #9) then
    begin
      Log('Manifest: ignored malformed trusted entry');
      Continue;
    end;
    Rel := Copy(Line, 1, Length(Line) - 65);
    Hash := LowerCase(Copy(Line, Length(Line) - 63, 64));
    if (not IsSafeRelativePath(Rel)) or (not IsHexHash(Hash)) or IsReservedControlPath(Rel) then
    begin
      Log('Manifest: ignored unsafe trusted entry');
      Continue;
    end;
    ValidEntries := ValidEntries + 1;
    Full := AddBackslash(AppDir) + Rel;
    if PathChainHasReparse(Full) then
    begin
      Log('Manifest: kept linked installed path ' + Rel);
      Continue;
    end;
    if not (FileExists(Full) and (not DirExists(Full))) then
    begin
      Log('Manifest: trusted file missing ' + Rel);
      Continue;
    end;
    try
      CurrentHash := LowerCase(GetSHA256OfFile(Full));
    except
      CurrentHash := '';
    end;
    if CurrentHash = Hash then
      AddOwnedLine(Rel, Hash)
    else
      Log('Manifest: kept added/changed/unreadable file ' + Rel);
  end;
  if ValidEntries = 0 then
  begin
    Log('Manifest: trusted package list has no valid entries; files kept');
    DiscardOwnedManifest(ManifestPath);
    Exit;
  end;

  // 완료 표시는 설치 프로그램이 만든 파일이라 패키지 목록에 없다. 현재 내용의 해시로만 소유에 넣는다.
  MarkerPath := AddBackslash(AppDir) + SSAK_INSTALL_MARKER_NAME;
  if FileExists(MarkerPath) and (not PathChainHasReparse(MarkerPath)) then
  begin
    try
      CurrentHash := LowerCase(GetSHA256OfFile(MarkerPath));
    except
      CurrentHash := '';
    end;
    if CurrentHash <> '' then
      AddOwnedLine(SSAK_INSTALL_MARKER_NAME, CurrentHash);
  end;

  if SaveStringsToUTF8File(ManifestPath, SsakManifest, False) then
    Log('Manifest: wrote UTF-8 ownership list (' + IntToStr(SsakManifestCount - 1) + ' entries)')
  else
  begin
    Log('Manifest: write failed; files kept');
    DiscardOwnedManifest(ManifestPath);
  end;
end;

procedure RemoveEmptyDirs(const Dir: String);
var
  R: TFindRec;
  HasEntries: Boolean;
begin
  if not FindFirst(AddBackslash(Dir) + '*', R) then
    Exit;
  try
    repeat
      if (R.Name <> '.') and (R.Name <> '..') then
      begin
        if ((R.Attributes and FILE_ATTRIBUTE_REPARSE_POINT) = 0)
          and ((R.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0) then
          RemoveEmptyDirs(AddBackslash(Dir) + R.Name);
      end;
    until not FindNext(R);
  finally
    FindClose(R);
  end;
  HasEntries := False;
  if FindFirst(AddBackslash(Dir) + '*', R) then
  begin
    try
      repeat
        if (R.Name <> '.') and (R.Name <> '..') then
          HasEntries := True;
      until HasEntries or (not FindNext(R));
    finally
      FindClose(R);
    end;
  end;
  if not HasEntries then
    RemoveDir(Dir);
end;

procedure RemoveOwnedInstalledFiles(const AppDir: String);
var
  Lines: TArrayOfString;
  I: Integer;
  Line, Rel, Hash, Full, ManifestPath, PackagePath, RecordPath, Header: String;
  Legacy: Boolean;
begin
  ManifestPath := AddBackslash(AppDir) + SSAK_MANIFEST_NAME;
  PackagePath := AddBackslash(AppDir) + SSAK_PACKAGE_LIST_NAME;
  RecordPath := AddBackslash(AppDir) + SSAK_INSTALL_RECORD_NAME;
  if FileExists(RecordPath) and (not DirExists(RecordPath)) and (not PathChainHasReparse(RecordPath)) then
    DeleteFile(RecordPath);
  if (not FileExists(ManifestPath)) or PathChainHasReparse(ManifestPath) then
  begin
    Log('Uninstall: ownership list missing; files kept');
    Exit;
  end;
  if not LoadStringsFromFile(ManifestPath, Lines) then
  begin
    Log('Uninstall: manifest unreadable; files kept');
    Exit;
  end;
  if GetArrayLength(Lines) = 0 then
  begin
    Log('Uninstall: manifest empty; files kept');
    Exit;
  end;
  Header := Lines[0];
  Legacy := Header = SSAK_OWNED_HEADER_V1;
  if (not Legacy) and (Header <> SSAK_OWNED_HEADER_V2) then
  begin
    Log('Uninstall: manifest header mismatch; files kept');
    Exit;
  end;
  if Legacy then
    Log('Uninstall: legacy v1 ownership list recognized')
  else
    Log('Uninstall: UTF-8 v2 ownership list recognized');
  for I := 1 to GetArrayLength(Lines) - 1 do
  begin
    Line := Lines[I];
    if Trim(Line) = '' then
      Continue;
    if (Length(Line) <= 65) or (Copy(Line, Length(Line) - 64, 1) <> #9) then
    begin
      Log('Uninstall: bad manifest entry');
      Continue;
    end;
    Rel := Copy(Line, 1, Length(Line) - 65);
    Hash := LowerCase(Copy(Line, Length(Line) - 63, 64));
    if (not IsSafeRelativePath(Rel)) or (not IsHexHash(Hash)) or IsReservedControlPath(Rel) then
    begin
      Log('Uninstall: bad manifest entry');
      Continue;
    end;
    Full := AddBackslash(AppDir) + Rel;
    if PathChainHasReparse(Full) then
    begin
      Log('Uninstall: kept linked path ' + Rel);
      Continue;
    end;
    if FileExists(Full) and (not DirExists(Full)) then
    begin
      try
        if LowerCase(GetSHA256OfFile(Full)) = Hash then
        begin
          if not DeleteFile(Full) then
            Log('Uninstall: failed to delete ' + Rel);
        end
        else
          Log('Uninstall: kept changed file ' + Rel);
      except
        Log('Uninstall: unreadable file kept ' + Rel);
      end;
    end;
  end;
  if not PathChainHasReparse(ManifestPath) then
    DeleteFile(ManifestPath);
  if FileExists(PackagePath) and (not PathChainHasReparse(PackagePath)) then
    DeleteFile(PackagePath);
  if not PathChainHasReparse(AppDir) then
    RemoveEmptyDirs(AppDir);
end;

function IsLegacyUninstallName(const Name: String): Boolean;
var
  Low: String;
  I: Integer;
begin
  Low := LowerCase(Name);
  Result := (Length(Low) = 12) and (Copy(Low, 1, 5) = 'unins') and (Low[9] = '.')
    and ((Copy(Low, 10, 3) = 'exe') or (Copy(Low, 10, 3) = 'dat'));
  if Result then
    for I := 6 to 8 do
      if (Low[I] < '0') or (Low[I] > '9') then
        Result := False;
end;

function ExtractCommandExe(const Command: String): String;
var
  S: String;
  I: Integer;
begin
  Result := '';
  S := Trim(Command);
  if S = '' then
    Exit;
  if S[1] = '"' then
  begin
    for I := 2 to Length(S) do
      if S[I] = '"' then
      begin
        Result := Copy(S, 2, I - 2);
        Exit;
      end;
  end
  else
  begin
    for I := 1 to Length(S) do
      if S[I] = ' ' then
      begin
        Result := Copy(S, 1, I - 1);
        Exit;
      end;
    Result := S;
  end;
end;

function ContainsAnsi(const Data, Needle: AnsiString): Boolean;
var
  I, J, N: Integer;
  Match: Boolean;
begin
  Result := False;
  N := Length(Needle);
  if (N = 0) or (Length(Data) < N) then
    Exit;
  for I := 1 to Length(Data) - N + 1 do
    if Data[I] = Needle[1] then
    begin
      Match := True;
      for J := 2 to N do
        if Data[I + J - 1] <> Needle[J] then
        begin
          Match := False;
          Break;
        end;
      if Match then
      begin
        Result := True;
        Exit;
      end;
    end;
end;

// ASCII 리터럴(예: Inno 제거기 버전 정보의 'Setup/Uninstall')이 UTF-16LE로 들어 있는지 본다.
// 앱 이름/제품명 문자열은 판별에 쓰지 않는다.
function ContainsWideAsciiInTail(const Data: AnsiString; const Text: String; TailBytes: Integer): Boolean;
var
  I, J, Start, N: Integer;
  Match: Boolean;
begin
  Result := False;
  N := Length(Text);
  if (N = 0) or (Length(Data) < N * 2) then
    Exit;
  Start := Length(Data) - TailBytes + 1;
  if Start < 1 then
    Start := 1;
  for I := Start to Length(Data) - N * 2 + 1 do
    if Ord(Data[I]) = Ord(Text[1]) then
    begin
      Match := True;
      for J := 1 to N do
      begin
        if (Ord(Data[I + (J - 1) * 2]) <> Ord(Text[J]))
          or (Ord(Data[I + (J - 1) * 2 + 1]) <> 0) then
        begin
          Match := False;
          Break;
        end;
      end;
      if Match then
      begin
        Result := True;
        Exit;
      end;
    end;
end;

function IsOurInnoDat(const DatPath: String): Boolean;
var
  DatData: AnsiString;
begin
  Result := False;
  if (not FileExists(DatPath)) or PathChainHasReparse(DatPath) then
    Exit;
  if not LoadStringFromFile(DatPath, DatData) then
    Exit;
  if Copy(DatData, 1, 24) <> 'Inno Setup Uninstall Log' then
    Exit;
  if not ContainsAnsi(DatData, ExpandConstant('{#MyAppId}')) then
    Exit;
  Result := True;
end;

function IsInnoUninstallerExe(const ExePath: String): Boolean;
var
  ExeData: AnsiString;
begin
  Result := False;
  if (not FileExists(ExePath)) or PathChainHasReparse(ExePath) then
    Exit;
  if not LoadStringFromFile(ExePath, ExeData) then
    Exit;
  if Copy(ExeData, 1, 2) <> 'MZ' then
    Exit;
  if not ContainsWideAsciiInTail(ExeData, 'Setup/Uninstall', 700000) then
    Exit;
  Result := True;
end;

// 백업이 끝난 뒤 기존 제거기 쌍을 검사한다. 제품명 문자열은 쓰지 않는다.
// - Inno 공식 제거 로그(DAT)의 AppId/헤더와 Inno 제거기 서명('Setup/Uninstall')으로 소유를 확인한다.
// - EXE가 백업 뒤 바뀌었거나 서명이 없으면 원본을 건드리지 않고 설치를 멈춘다.
// - DAT가 백업 뒤 바뀌었으면 바뀐 DAT를 사이드카로 보존하고 백업 원본을 되돌린다.
function ActiveRegisteredUninstallerExeName(const AppDir: String): String;
var
  Key, Value, ExePath, ExeName: String;
begin
  Result := '';
  Key := UninstallRegistryKey;
  Value := '';
  if not RegQueryStringValue(HKEY_CURRENT_USER, Key, 'UninstallString', Value) or (Trim(Value) = '') then
    Value := '';
  if Value = '' then
  begin
    if not RegQueryStringValue(HKEY_CURRENT_USER, Key, 'QuietUninstallString', Value) then
      Value := '';
  end;
  if Trim(Value) = '' then
    Exit;
  ExePath := ExtractCommandExe(Value);
  ExeName := ExtractFileName(ExePath);
  if (ExePath = '') or (not IsLegacyUninstallName(ExeName)) or (LowerCase(ExtractFileExt(ExeName)) <> '.exe')
    or (not PathSame(NormalizedDir(ExtractFileDir(ExePath)), NormalizedDir(AppDir))) then
    Exit;
  Result := ExeName;
end;

function LoadInstallRecord(const AppDir: String; var ExeName, DatName, ExeHash, DatHash: String): Boolean;
var
  RecordPath, Line, K, V, AppIdValue: String;
  Lines: TArrayOfString;
  I, J: Integer;
begin
  Result := False;
  ExeName := '';
  DatName := '';
  ExeHash := '';
  DatHash := '';
  AppIdValue := '';
  RecordPath := AddBackslash(AppDir) + SSAK_INSTALL_RECORD_NAME;
  if (not FileExists(RecordPath)) or DirExists(RecordPath) or PathChainHasReparse(RecordPath) then
    Exit;
  if not LoadStringsFromFile(RecordPath, Lines) then
    Exit;
  if (GetArrayLength(Lines) < 6) or (Lines[0] <> SSAK_INSTALL_RECORD_HEADER) then
    Exit;
  for I := 1 to GetArrayLength(Lines) - 1 do
  begin
    Line := Trim(Lines[I]);
    J := 1;
    while (J <= Length(Line)) and (Line[J] <> '=') do
      Inc(J);
    if J <= 1 then
      Continue;
    K := LowerCase(Trim(Copy(Line, 1, J - 1)));
    V := Trim(Copy(Line, J + 1, Length(Line) - J));
    if K = 'appid' then
      AppIdValue := V
    else if K = 'exe' then
      ExeName := V
    else if K = 'dat' then
      DatName := V
    else if K = 'exe_sha256' then
      ExeHash := LowerCase(V)
    else if K = 'dat_sha256' then
      DatHash := LowerCase(V);
  end;
  if CompareText(AppIdValue, ExpandConstant('{#MyAppId}')) <> 0 then
    Exit;
  if (not IsLegacyUninstallName(ExeName)) or (not IsLegacyUninstallName(DatName)) then
    Exit;
  if CompareText(Copy(ExeName, 1, Length(ExeName) - 4) + '.dat', DatName) <> 0 then
    Exit;
  if (not IsHexHash(ExeHash)) or (not IsHexHash(DatHash)) then
    Exit;
  Result := True;
end;

procedure WriteInstallRecord(const AppDir: String);
var
  RecordPath, ExeName, DatName, ExeFull, DatFull, ExeHash, DatHash, Text: String;
begin
  RecordPath := AddBackslash(AppDir) + SSAK_INSTALL_RECORD_NAME;
  if FileExists(RecordPath) and (not DirExists(RecordPath)) and (not PathChainHasReparse(RecordPath)) then
    DeleteFile(RecordPath);
  ExeName := ActiveRegisteredUninstallerExeName(AppDir);
  if ExeName = '' then
  begin
    Log('InstallRecord: active uninstaller is not registered; record not written');
    Exit;
  end;
  DatName := Copy(ExeName, 1, Length(ExeName) - 4) + '.dat';
  ExeFull := AddBackslash(AppDir) + ExeName;
  DatFull := AddBackslash(AppDir) + DatName;
  if (not FileExists(ExeFull)) or (not FileExists(DatFull)) or DirExists(ExeFull) or DirExists(DatFull)
    or PathChainHasReparse(ExeFull) or PathChainHasReparse(DatFull) then
  begin
    Log('InstallRecord: active uninstaller pair missing or linked; record not written');
    Exit;
  end;
  if (not IsInnoUninstallerExe(ExeFull)) or (not IsOurInnoDat(DatFull)) then
  begin
    Log('InstallRecord: active uninstaller pair failed Inno checks; record not written');
    Exit;
  end;
  try
    ExeHash := LowerCase(GetSHA256OfFile(ExeFull));
    DatHash := LowerCase(GetSHA256OfFile(DatFull));
  except
    Log('InstallRecord: could not hash active uninstaller pair; record not written');
    Exit;
  end;
  Text := SSAK_INSTALL_RECORD_HEADER + #13#10
    + 'appid=' + ExpandConstant('{#MyAppId}') + #13#10
    + 'exe=' + ExeName + #13#10
    + 'exe_sha256=' + ExeHash + #13#10
    + 'dat=' + DatName + #13#10
    + 'dat_sha256=' + DatHash + #13#10;
  if SaveStringToFile(RecordPath, Text, False) then
    Log('InstallRecord: wrote trusted uninstaller record (' + ExeName + ')')
  else
  begin
    Log('InstallRecord: write failed; future updates will preserve old pairs');
    if FileExists(RecordPath) and (not PathChainHasReparse(RecordPath)) then
      DeleteFile(RecordPath);
  end;
end;

procedure AddPrepareConflict(const Message: String);
var
  ConflictPath: String;
begin
  SsakPrepareConflictCount := SsakPrepareConflictCount + 1;
  Log('Prepare conflict: ' + Message);
  if SsakBackupDir <> '' then
  begin
    ConflictPath := AddBackslash(SsakBackupDir) + 'prepare-conflicts.txt';
    SaveStringToFile(ConflictPath, Message + #13#10, True);
  end;
end;

function ProbeReplaceable(const Path: String): Boolean;
var
  Temp: String;
  N, Attempt: Integer;
begin
  Result := False;
  Temp := Path + '.ssak-lock-probe';
  N := 1;
  while FileExists(Temp) or DirExists(Temp) do
  begin
    Inc(N);
    Temp := Path + '.ssak-lock-probe' + IntToStr(N);
  end;
  if not RenameFile(Path, Temp) then
    Exit;
  Sleep(50);
  for Attempt := 1 to 10 do
  begin
    if RenameFile(Temp, Path) then
    begin
      Result := True;
      Exit;
    end;
    Sleep(100);
  end;
  // 두 번째 이름 변경이 계속 실패한 뒤 원래 경로에 다른 파일이 들어왔을 수 있다. 덮어쓰지 않고 양쪽을 보존한다.
  if FileExists(Path) or DirExists(Path) then
  begin
    AddPrepareConflict('Lock probe: another file appeared at original path; kept both: ' + Temp + ' / ' + Path);
    Exit;
  end;
  if (not IsRegularNoReparse(Temp)) or PathChainHasReparse(ExtractFileDir(Path)) or DirExists(Path) then
  begin
    AddPrepareConflict('Lock probe: original/probe path changed or linked; kept both: ' + Temp + ' / ' + Path);
    Exit;
  end;
  if FileCopy(Temp, Path, True) then
  begin
    if DeleteFile(Temp) then
      Log('Lock probe: second rename failed; original restored by copy')
    else
      Log('Lock probe: original restored by copy; probe copy remains temporarily: ' + Temp);
  end
  else
  begin
    AddPrepareConflict('Lock probe: could not restore original name; kept probe copy: ' + Temp);
  end;
end;

function IsLegacyPairIntactForMutatedReset(const ExeFull, DatFull, BExe, ExpectedDatHash: String): Boolean;
begin
  Result := False;
  if (ExpectedDatHash = '') or (not FileExists(BExe)) then Exit;
  if (not IsRegularNoReparse(ExeFull)) or (not IsRegularNoReparse(DatFull)) then Exit;
  if PathChainHasReparse(ExtractFileDir(ExeFull)) or PathChainHasReparse(ExtractFileDir(DatFull)) then Exit;
  try
    Result := (LowerCase(GetSHA256OfFile(ExeFull)) = LowerCase(GetSHA256OfFile(BExe)))
      and (LowerCase(GetSHA256OfFile(DatFull)) = LowerCase(ExpectedDatHash));
  except
    Result := False;
  end;
end;

function UndoQuarantinedDat(const DatFull, Side, PlacedHash: String; HadDat, DatPlacedOk: Boolean; var RestoredDatHash: String): Boolean;
var
  CurHash, HookScript: String;
  ResultCode: Integer;
begin
  Result := True;
  RestoredDatHash := '';
#ifdef SSAK_TEST_AFTER_BACKUP_HOOK
  HookScript := GetEnv('SSAK_TEST_BEFORE_UNDO_SCRIPT');
  if HookScript <> '' then
  begin
    if (not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), '-NoProfile -ExecutionPolicy Bypass -File "' + HookScript + '"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode)) or (ResultCode <> 0) then
    begin
      AddPrepareConflict('Quarantine undo test hook failed: ' + HookScript); Result := False; Exit;
    end;
  end;
#endif
  if PathChainHasReparse(ExtractFileDir(DatFull)) then
  begin
    AddPrepareConflict('Quarantine undo: parent path is linked; kept both: ' + DatFull); Result := False; Exit;
  end;
  if (not DatPlacedOk) or (PlacedHash = '') then
  begin
    // 배치 실패(CopyOk=False) 또는 신원 없는 대상은 백업과 같은 바이트라도 절대 삭제하지 않는다.
    if FileExists(DatFull) or DirExists(DatFull) then
    begin
      AddPrepareConflict('Quarantine undo: DAT was not placed by us and destination exists; kept both: ' + DatFull + ' / ' + Side);
      Result := False; Exit;
    end;
  end
  else if FileExists(DatFull) or DirExists(DatFull) then
  begin
    if not IsRegularNoReparse(DatFull) then
    begin
      AddPrepareConflict('Quarantine undo: current DAT is not a regular file; kept both: ' + DatFull); Result := False; Exit;
    end;
    try
      CurHash := LowerCase(GetSHA256OfFile(DatFull));
    except
      AddPrepareConflict('Quarantine undo: could not hash current DAT; kept both: ' + DatFull); Result := False; Exit;
    end;
    if (not DatPlacedOk) or (PlacedHash = '') or (CurHash <> LowerCase(PlacedHash)) then
    begin
      AddPrepareConflict('Quarantine undo: current DAT differs from our placed copy; kept both: ' + DatFull); Result := False; Exit;
    end;
    if not DeleteFile(DatFull) then
    begin
      AddPrepareConflict('Quarantine undo: could not remove our temporary DAT copy; kept both: ' + DatFull); Result := False; Exit;
    end;
  end;
  if HadDat then
  begin
    if (Side = '') or (not IsRegularNoReparse(Side)) then
    begin
      AddPrepareConflict('Quarantine undo: sidecar missing or linked; kept backup: ' + Side); Result := False; Exit;
    end;
    if FileExists(DatFull) or DirExists(DatFull) then
    begin
      AddPrepareConflict('Quarantine undo: a new DAT appeared before restore; kept both: ' + Side + ' / ' + DatFull); Result := False; Exit;
    end;
    if not RenameFile(Side, DatFull) then
    begin
      if FileCopy(Side, DatFull, True) then
      begin
        if not DeleteFile(Side) then Log('Quarantine undo: sidecar copy remains: ' + Side);
      end
      else
      begin
        AddPrepareConflict('Quarantine undo: could not restore changed DAT from sidecar without overwrite: ' + Side + ' / ' + DatFull);
        Result := False;
      end;
    end;
    if Result then
    begin
      try
        RestoredDatHash := LowerCase(GetSHA256OfFile(DatFull));
      except
        RestoredDatHash := '';
        AddPrepareConflict('Quarantine undo: could not hash restored DAT: ' + DatFull);
        Result := False;
      end;
    end;
  end;
end;

function RestorePairFromBackup(const ExeFull, DatFull, BExe, BDat: String): Boolean;
var
  Dest, Backup: String;
  I: Integer;
begin
  Result := True;
  for I := 0 to 1 do
  begin
    if I = 0 then
    begin
      Dest := ExeFull;
      Backup := BExe;
    end
    else
    begin
      Dest := DatFull;
      Backup := BDat;
    end;
    if PathChainHasReparse(ExtractFileDir(Dest)) or DirExists(Dest) then
    begin
      AddPrepareConflict('Prepare rollback: kept linked/folder destination: ' + Dest);
      Result := False;
    end
    else if not FileExists(Dest) then
    begin
      if not IsRegularNoReparse(Backup) then
      begin
        AddPrepareConflict('Prepare rollback: backup missing or linked: ' + Backup);
        Result := False;
      end
      else if not FileCopy(Backup, Dest, True) then
      begin
        AddPrepareConflict('Prepare rollback: could not restore missing file from backup: ' + Dest);
        Result := False;
      end;
    end
    else if DirExists(Dest) or PathChainHasReparse(Dest) then
    begin
      AddPrepareConflict('Prepare rollback: kept changed folder/link at original path: ' + Dest);
      Result := False;
    end
    else
    begin
      try
        if LowerCase(GetSHA256OfFile(Dest)) <> LowerCase(GetSHA256OfFile(Backup)) then
        begin
          AddPrepareConflict('Prepare rollback: KEPT changed file; old copy remains in backup: ' + Dest);
          Result := False;
        end;
      except
        AddPrepareConflict('Prepare rollback: could not verify changed file; kept current: ' + Dest);
        Result := False;
      end;
    end;
  end;
  if not Result then
    Log('Prepare rollback: could not safely restore legacy uninstaller pair from backup');
end;

function RemoveVerifiedLegacyPair(const AppDir, ExeName, DatName, BExe, BDat: String): String;
var
  ExeFull, DatFull, HookScript: String;
  DeleteOk: Boolean;
  ResultCode: Integer;
begin
  Result := '';
  ExeFull := AddBackslash(AppDir) + ExeName;
  DatFull := AddBackslash(AppDir) + DatName;
  if (not FileExists(ExeFull)) or PathChainHasReparse(ExeFull) or DirExists(ExeFull) then
  begin
    AddPrepareConflict('Legacy uninstaller: EXE missing, folder, or linked before removal: ' + ExeName);
    Result := '검증된 기존 제거 프로그램을 정리하지 못해 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
    Exit;
  end;
  try
    if (not IsInnoUninstallerExe(ExeFull)) or (not FileExists(BExe))
      or (LowerCase(GetSHA256OfFile(ExeFull)) <> LowerCase(GetSHA256OfFile(BExe))) then
    begin
      AddPrepareConflict('Legacy uninstaller: EXE identity/hash mismatch before removal: ' + ExeName);
      Result := '검증된 기존 제거 프로그램의 신원을 다시 확인하지 못해 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
      Exit;
    end;
  except
    AddPrepareConflict('Legacy uninstaller: EXE identity could not be verified: ' + ExeName);
    Result := '검증된 기존 제거 프로그램의 신원을 확인하지 못해 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
    Exit;
  end;
  DeleteOk := True;
#ifdef SSAK_TEST_AFTER_BACKUP_HOOK
  if GetEnv('SSAK_TEST_FAIL_PAIR_EXE_DELETE') <> '' then DeleteOk := False;
#endif
  if DeleteOk then DeleteFile(ExeFull);
  if FileExists(ExeFull) then
  begin
    Result := '검증된 기존 제거 프로그램을 정리하지 못해 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
    Exit;
  end;
#ifdef SSAK_TEST_AFTER_BACKUP_HOOK
  HookScript := GetEnv('SSAK_TEST_AFTER_PAIR_EXE_DELETE_SCRIPT');
  if HookScript <> '' then
  begin
    if (not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), '-NoProfile -ExecutionPolicy Bypass -File "' + HookScript + '"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode)) or (ResultCode <> 0) then
    begin
      AddPrepareConflict('Pair delete test hook failed: ' + HookScript);
      Result := '테스트 훅 실행에 실패해 설치를 멈췄습니다.';
      Exit;
    end;
  end;
#endif
  try
    if (not FileExists(DatFull)) or PathChainHasReparse(DatFull) or (not IsOurInnoDat(DatFull))
      or (LowerCase(GetSHA256OfFile(DatFull)) <> LowerCase(GetSHA256OfFile(BDat))) then
    begin
      if not RestorePairFromBackup(ExeFull, DatFull, BExe, BDat) then
        Log('Prepare rollback: pair restore failed after DAT recheck; backup kept: ' + SsakBackupDir);
      Result := '기존 제거 로그를 다시 확인하지 못해 설치를 멈췄습니다. 기존 제거 프로그램은 그대로 두었습니다.';
      Exit;
    end;
  except
    if not RestorePairFromBackup(ExeFull, DatFull, BExe, BDat) then
      Log('Prepare rollback: pair restore failed after DAT read error; backup kept: ' + SsakBackupDir);
    Result := '기존 제거 로그를 확인하지 못해 설치를 멈췄습니다. 기존 제거 프로그램은 그대로 두었습니다.';
    Exit;
  end;
  DeleteOk := True;
#ifdef SSAK_TEST_AFTER_BACKUP_HOOK
  if GetEnv('SSAK_TEST_FAIL_PAIR_DAT_DELETE') <> '' then DeleteOk := False;
#endif
  if DeleteOk then DeleteFile(DatFull);
  if FileExists(DatFull) then
  begin
    if not RestorePairFromBackup(ExeFull, DatFull, BExe, BDat) then
      Log('Prepare rollback: pair restore failed after DAT delete; backup kept: ' + SsakBackupDir);
    Result := '검증된 기존 제거 로그를 정리하지 못해 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
    Exit;
  end;
  Log('Legacy uninstaller: verified pair removed for fresh install: ' + ExeName + ' / ' + DatName);
end;

function VerifyLegacyUninstallerAfterBackup(const AppDir: String): String;
var
  RegisteredExe, ExeName, DatName, ExeFull, DatFull, BExe, BDat, Side: String;
  RecExe, RecDat, RecExeHash, RecDatHash, BExeHash, BDatHash, ExeHash: String;
  RecValid, HadDat, DatChanged, Quarantined, CopyOk, HashOk: Boolean;
  RestoredDatHash: String;
  IO: Integer;
  HookScript: String;
  ResultCode: Integer;
begin
  Result := '';
  RecValid := LoadInstallRecord(AppDir, RecExe, RecDat, RecExeHash, RecDatHash);
  RegisteredExe := ActiveRegisteredUninstallerExeName(AppDir);
  if RegisteredExe <> '' then
  begin
    ExeName := RegisteredExe;
    DatName := Copy(ExeName, 1, Length(ExeName) - 4) + '.dat';
  end
  else if RecValid then
  begin
    ExeName := RecExe;
    DatName := RecDat;
  end
  else
  begin
    Log('Legacy uninstaller: no trusted install record; preserving existing files for fresh pair');
    Exit;
  end;
  if (not RecValid) or (CompareText(RecExe, ExeName) <> 0) or (CompareText(RecDat, DatName) <> 0) then
  begin
    Log('Legacy uninstaller: active pair lacks trusted matching install record; preserving untouched: ' + ExeName);
    Exit;
  end;
  ExeFull := AddBackslash(AppDir) + ExeName;
  DatFull := AddBackslash(AppDir) + DatName;
  if (not FileExists(ExeFull)) or (not FileExists(DatFull)) or DirExists(ExeFull) or DirExists(DatFull)
    or PathChainHasReparse(ExeFull) or PathChainHasReparse(DatFull) then
  begin
    Log('Legacy uninstaller: recorded pair incomplete or linked; preserving untouched: ' + ExeName);
    Exit;
  end;
  if SsakBackupDir = '' then
  begin
    Result := '기존 제거 프로그램 백업을 확인하지 못해 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
    Exit;
  end;
  BExe := AddBackslash(AddBackslash(SsakBackupDir) + 'files') + ExeName;
  BDat := AddBackslash(AddBackslash(SsakBackupDir) + 'files') + DatName;
  if (not FileExists(BExe)) or (not FileExists(BDat)) then
  begin
    Result := '기존 제거 프로그램 백업이 없어 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
    Exit;
  end;
  try
    BExeHash := LowerCase(GetSHA256OfFile(BExe));
    BDatHash := LowerCase(GetSHA256OfFile(BDat));
  except
    Log('Legacy uninstaller: backup unreadable; preserving untouched and creating fresh pair');
    Exit;
  end;
  if (BExeHash <> RecExeHash) or (BDatHash <> RecDatHash) then
  begin
    Log('Legacy uninstaller: backup does not match trusted install record; preserving untouched and creating fresh pair');
    Exit;
  end;
  try
    ExeHash := LowerCase(GetSHA256OfFile(ExeFull));
  except
    ExeHash := '';
  end;
  if ExeHash <> RecExeHash then
  begin
    Log('Legacy uninstaller: EXE changed since trusted install record; preserving untouched and creating fresh pair');
    Exit;
  end;

  // Trusted install record, pre-install backup and current EXE agree. This pair is ours.
  SsakPrepareMutated := True;
  try
    HadDat := FileExists(DatFull);
    DatChanged := True;
    if HadDat then
      DatChanged := LowerCase(GetSHA256OfFile(DatFull)) <> BDatHash;
  except
    Result := '기존 제거 로그를 확인하지 못해 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
    Exit;
  end;
  Side := '';
  Quarantined := False;
  if DatChanged then
  begin
    if HadDat then
    begin
      IO := 1;
      Side := DatFull + '.ssak-change-' + GetDateTimeString('yyyymmddhhnnss', '-', '_');
      while FileExists(Side) do
      begin
        Inc(IO);
        Side := DatFull + '.ssak-change-' + GetDateTimeString('yyyymmddhhnnss', '-', '_') + '-' + IntToStr(IO);
      end;
      if not RenameFile(DatFull, Side) then
      begin
        Result := '백업 뒤 바뀐 제거 로그를 보존용 이름으로 옮기지 못해 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
        Exit;
      end;
      Log('Uninstaller log changed after backup; preserved as ' + Side);
    end;
    CopyOk := True;
#ifdef SSAK_TEST_AFTER_BACKUP_HOOK
    if GetEnv('SSAK_TEST_FAIL_QUARANTINE_COPY') <> '' then CopyOk := False;
#endif
    if CopyOk then
      if not FileCopy(BDat, DatFull, True) then CopyOk := False;
    if not CopyOk then
    begin
      if UndoQuarantinedDat(DatFull, Side, '', HadDat, False, RestoredDatHash) then
      begin
        if (SsakPrepareConflictCount = 0) and IsLegacyPairIntactForMutatedReset(ExeFull, DatFull, BExe, RestoredDatHash) then SsakPrepareMutated := False
      end
      else
        Log('Prepare rollback: quarantine undo failed; backup kept: ' + SsakBackupDir);
      Result := '백업 뒤 바뀐 제거 로그 원본을 되돌리지 못해 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
      Exit;
    end;
    HashOk := False;
    try
      HashOk := FileExists(DatFull) and (LowerCase(GetSHA256OfFile(DatFull)) = BDatHash);
    except
      HashOk := False;
    end;
#ifdef SSAK_TEST_AFTER_BACKUP_HOOK
    if GetEnv('SSAK_TEST_FAIL_QUARANTINE_HASH') <> '' then HashOk := False;
#endif
    if not HashOk then
    begin
      if UndoQuarantinedDat(DatFull, Side, BDatHash, HadDat, True, RestoredDatHash) then
      begin
        if (SsakPrepareConflictCount = 0) and IsLegacyPairIntactForMutatedReset(ExeFull, DatFull, BExe, RestoredDatHash) then SsakPrepareMutated := False
      end
      else
        Log('Prepare rollback: quarantine undo failed; backup kept: ' + SsakBackupDir);
      Result := '제거 로그 복원 확인에 실패해 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
      Exit;
    end;
    Quarantined := True;
#ifdef SSAK_TEST_AFTER_BACKUP_HOOK
    HookScript := GetEnv('SSAK_TEST_AFTER_QUARANTINE_COPY_SCRIPT');
    if HookScript <> '' then
    begin
      if (not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), '-NoProfile -ExecutionPolicy Bypass -File "' + HookScript + '"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode)) or (ResultCode <> 0) then
        RaiseException('QA after-quarantine-copy test hook failed');
    end;
#endif
  end;
  if not IsOurInnoDat(DatFull) then
  begin
    if Quarantined then
      if UndoQuarantinedDat(DatFull, Side, BDatHash, HadDat, True, RestoredDatHash) then
      begin
        if (SsakPrepareConflictCount = 0) and IsLegacyPairIntactForMutatedReset(ExeFull, DatFull, BExe, RestoredDatHash) then SsakPrepareMutated := False
      end
      else
        Log('Prepare rollback: quarantine undo failed; backup kept: ' + SsakBackupDir);
    Result := '기존 제거 로그가 이 앱의 Inno 기록인지 확인하지 못해 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
    Exit;
  end;
  if not IsInnoUninstallerExe(ExeFull) then
  begin
    AddPrepareConflict('Legacy uninstaller: EXE failed Inno identity recheck after DAT quarantine: ' + ExeName);
    if Quarantined then
      if UndoQuarantinedDat(DatFull, Side, BDatHash, HadDat, True, RestoredDatHash) then
      begin
        if (SsakPrepareConflictCount = 0) and IsLegacyPairIntactForMutatedReset(ExeFull, DatFull, BExe, RestoredDatHash) then SsakPrepareMutated := False
      end
      else
        Log('Prepare rollback: quarantine undo failed; backup kept: ' + SsakBackupDir);
    Result := '기존 제거 실행 파일이 Inno 제거기인지 확인하지 못해 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
    Exit;
  end;
  if not ProbeReplaceable(DatFull) then
  begin
    if Quarantined then
      if UndoQuarantinedDat(DatFull, Side, BDatHash, HadDat, True, RestoredDatHash) then
      begin
        if (SsakPrepareConflictCount = 0) and IsLegacyPairIntactForMutatedReset(ExeFull, DatFull, BExe, RestoredDatHash) then SsakPrepareMutated := False
      end
      else
        Log('Prepare rollback: quarantine undo failed; backup kept: ' + SsakBackupDir);
    Result := '기존 제거 로그가 사용 중이어서 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
    Exit;
  end;
  if not ProbeReplaceable(ExeFull) then
  begin
    if Quarantined then
      AddPrepareConflict('Legacy uninstaller: EXE probe conflict after DAT quarantine: ' + ExeName);
    if Quarantined then
      if UndoQuarantinedDat(DatFull, Side, BDatHash, HadDat, True, RestoredDatHash) then
      begin
        if (SsakPrepareConflictCount = 0) and IsLegacyPairIntactForMutatedReset(ExeFull, DatFull, BExe, RestoredDatHash) then SsakPrepareMutated := False
      end
      else
        Log('Prepare rollback: quarantine undo failed; backup kept: ' + SsakBackupDir);
    Result := '기존 제거 프로그램이 사용 중이어서 설치를 멈췄습니다. 기존 파일은 그대로 두었습니다.';
    Exit;
  end;
  Result := RemoveVerifiedLegacyPair(AppDir, ExeName, DatName, BExe, BDat);
  if (Result <> '') and Quarantined then
  begin
    if UndoQuarantinedDat(DatFull, Side, BDatHash, HadDat, True, RestoredDatHash) then
    begin
      if (SsakPrepareConflictCount = 0) and IsLegacyPairIntactForMutatedReset(ExeFull, DatFull, BExe, RestoredDatHash) then SsakPrepareMutated := False
    end
    else
      Log('Prepare rollback: quarantine undo failed; backup kept: ' + SsakBackupDir);
  end;
end;

procedure SnapshotUninstallRegistration;
var
  Key, Name, SVal: String;
  Names: TArrayOfString;
  I, DVal: DWord;
begin
  Key := UninstallRegistryKey;
  SsakRegKeyExisted := RegKeyExists(HKEY_CURRENT_USER, Key);
  SsakRegCount := 0;
  SsakRegPreservedCount := 0;
  SetArrayLength(SsakRegNames, 0);
  SetArrayLength(SsakRegValues, 0);
  SetArrayLength(SsakRegKinds, 0);
  SetArrayLength(SsakRegPreserved, 0);
  if not SsakRegKeyExisted then
    Exit;
  if not RegGetValueNames(HKEY_CURRENT_USER, Key, Names) then
    Exit;
  for I := 0 to GetArrayLength(Names) - 1 do
  begin
    Name := Names[I];
    if RegQueryStringValue(HKEY_CURRENT_USER, Key, Name, SVal) then
    begin
      SetArrayLength(SsakRegNames, SsakRegCount + 1);
      SetArrayLength(SsakRegValues, SsakRegCount + 1);
      SetArrayLength(SsakRegKinds, SsakRegCount + 1);
      SsakRegNames[SsakRegCount] := Name;
      SsakRegValues[SsakRegCount] := SVal;
      SsakRegKinds[SsakRegCount] := 's';
      SsakRegCount := SsakRegCount + 1;
    end
    else if RegQueryDWordValue(HKEY_CURRENT_USER, Key, Name, DVal) then
    begin
      SetArrayLength(SsakRegNames, SsakRegCount + 1);
      SetArrayLength(SsakRegValues, SsakRegCount + 1);
      SetArrayLength(SsakRegKinds, SsakRegCount + 1);
      SsakRegNames[SsakRegCount] := Name;
      SsakRegValues[SsakRegCount] := IntToStr(DVal);
      SsakRegKinds[SsakRegCount] := 'd';
      SsakRegCount := SsakRegCount + 1;
    end
    else
    begin
      SetArrayLength(SsakRegPreserved, SsakRegPreservedCount + 1);
      SsakRegPreserved[SsakRegPreservedCount] := Name;
      SsakRegPreservedCount := SsakRegPreservedCount + 1;
    end;
  end;
end;

function IsManagedUninstallValue(const Name: String): Boolean;
var
  Low: String;
begin
  Low := LowerCase(Name);
  Result := (Copy(Low, 1, 12) = 'inno setup: ')
    or (Low = 'uninstallstring') or (Low = 'quietuninstallstring')
    or (Low = 'displayname') or (Low = 'displayicon') or (Low = 'displayversion')
    or (Low = 'publisher') or (Low = 'installdate') or (Low = 'estimatedsize')
    or (Low = 'nomodify') or (Low = 'norepair') or (Low = 'uninstalldisplayname')
    or (Low = 'installlocation') or (Low = 'comments') or (Low = 'contact')
    or (Low = 'urlinfoabout') or (Low = 'urlupdateinfo') or (Low = 'helplink')
    or (Low = 'versionmajor') or (Low = 'versionminor') or (Low = 'appversion');
end;

procedure RestoreUninstallRegistration;
var
  Key, Name: String;
  Names: TArrayOfString;
  I, J, DVal: Integer;
  Found: Boolean;
begin
  Key := UninstallRegistryKey;
  if not SsakRegKeyExisted then
  begin
    if RegKeyExists(HKEY_CURRENT_USER, Key) then
      RegDeleteKeyIncludingSubkeys(HKEY_CURRENT_USER, Key);
    Exit;
  end;
  if RegGetValueNames(HKEY_CURRENT_USER, Key, Names) then
  begin
    for I := 0 to GetArrayLength(Names) - 1 do
    begin
      Found := False;
      for J := 0 to SsakRegCount - 1 do
        if CompareText(Names[I], SsakRegNames[J]) = 0 then
        begin
          Found := True;
          Break;
        end;
      if not Found and IsManagedUninstallValue(Names[I]) then
      begin
        Found := False;
        for J := 0 to SsakRegPreservedCount - 1 do
          if CompareText(Names[I], SsakRegPreserved[J]) = 0 then
          begin
            Found := True;
            Break;
          end;
        if not Found then
          RegDeleteValue(HKEY_CURRENT_USER, Key, Names[I]);
      end;
    end;
  end;
  for I := 0 to SsakRegCount - 1 do
  begin
    if SsakRegKinds[I] = 'd' then
    begin
      DVal := StrToIntDef(SsakRegValues[I], 0);
      if not RegWriteDWordValue(HKEY_CURRENT_USER, Key, SsakRegNames[I], DVal) then
        AddRollbackConflict('Registry restore failed for value: ' + SsakRegNames[I]);
    end
    else if not RegWriteStringValue(HKEY_CURRENT_USER, Key, SsakRegNames[I], SsakRegValues[I]) then
      AddRollbackConflict('Registry restore failed for value: ' + SsakRegNames[I]);
  end;
end;

procedure DisableUninstallRegistration;
var
  Key, Name, Val: String;
  Names: TArrayOfString;
  I, J, DVal: Integer;
  Found: Boolean;
begin
  Key := UninstallRegistryKey;
  // 실행 가능한 제거 등록은 지우되, 폴더 식별용 InstallLocation 등 비실행 값은 스냅샷에서 복원해
  // 충돌 해소 뒤 같은 폴더로 재시도할 수 있게 한다.
  if RegGetValueNames(HKEY_CURRENT_USER, Key, Names) then
  begin
    for I := 0 to GetArrayLength(Names) - 1 do
    begin
      Name := Names[I];
      Found := False;
      for J := 0 to SsakRegCount - 1 do
        if CompareText(Name, SsakRegNames[J]) = 0 then
        begin
          Found := True;
          Break;
        end;
      if not Found and IsManagedUninstallValue(Name) then
      begin
        Found := False;
        for J := 0 to SsakRegPreservedCount - 1 do
          if CompareText(Name, SsakRegPreserved[J]) = 0 then
          begin
            Found := True;
            Break;
          end;
        if not Found then
          RegDeleteValue(HKEY_CURRENT_USER, Key, Name);
      end;
    end;
  end;
  for I := 0 to SsakRegCount - 1 do
  begin
    if (CompareText(SsakRegNames[I], 'UninstallString') <> 0)
      and (CompareText(SsakRegNames[I], 'QuietUninstallString') <> 0) then
    begin
      if SsakRegKinds[I] = 'd' then
      begin
        DVal := StrToIntDef(SsakRegValues[I], 0);
        if not RegWriteDWordValue(HKEY_CURRENT_USER, Key, SsakRegNames[I], DVal) then
          AddRollbackConflict('Registry restore failed for value: ' + SsakRegNames[I]);
      end
      else if not RegWriteStringValue(HKEY_CURRENT_USER, Key, SsakRegNames[I], SsakRegValues[I]) then
        AddRollbackConflict('Registry restore failed for value: ' + SsakRegNames[I]);
    end;
  end;
  if RegKeyExists(HKEY_CURRENT_USER, Key) then
  begin
    RegDeleteValue(HKEY_CURRENT_USER, Key, 'UninstallString');
    if RegQueryStringValue(HKEY_CURRENT_USER, Key, 'UninstallString', Val) then
      AddRollbackConflict('Could not remove UninstallString registry value');
    RegDeleteValue(HKEY_CURRENT_USER, Key, 'QuietUninstallString');
    if RegQueryStringValue(HKEY_CURRENT_USER, Key, 'QuietUninstallString', Val) then
      AddRollbackConflict('Could not remove QuietUninstallString registry value');
  end;
end;

procedure AddRollbackConflict(const Message: String);
begin
  SsakRollbackConflicts := SsakRollbackConflicts + 1;
  SsakRollbackConflictLines := SsakRollbackConflictLines + Message + #13#10;
  Log('Rollback conflict: ' + Message);
end;

function RollbackPackageHash(const Rel: String): String;
var
  I: Integer;
  Line: String;
begin
  Result := '';
  if not SsakRollbackHasTrusted then
    Exit;
  for I := 1 to GetArrayLength(SsakRollbackTrusted) - 1 do
  begin
    Line := SsakRollbackTrusted[I];
    if (Length(Line) > 65) and (Copy(Line, Length(Line) - 64, 1) = #9) then
      if CompareText(Copy(Line, 1, Length(Line) - 65), Rel) = 0 then
      begin
        Result := LowerCase(Copy(Line, Length(Line) - 63, 64));
        Exit;
      end;
  end;
end;

// 설치 프로그램이 스스로 쓰는 제어 파일과 Inno가 새로 만든 제거기 파일은 사용자 편집본과 구분한다.
function IsInstallerControlFile(const Rel: String): Boolean;
begin
  Result := (CompareText(Rel, SSAK_MANIFEST_NAME) = 0)
    or (CompareText(Rel, SSAK_PACKAGE_LIST_NAME) = 0)
    or (CompareText(Rel, SSAK_INSTALL_MARKER_NAME) = 0)
    or (CompareText(Rel, SSAK_INSTALL_RECORD_NAME) = 0);
end;

function IsRegularNoReparse(const Path: String): Boolean;
begin
  Result := FileExists(Path) and (not DirExists(Path)) and (not PathChainHasReparse(Path));
end;

procedure RestoreBackupFilesBestEffort(const Src, Dst, RelDir: String);
var
  R: TFindRec;
  S, D, Rel, CurHash, OldHash, NewHash: String;
begin
  if not FindFirst(AddBackslash(Src) + '*', R) then
    Exit;
  try
    repeat
      if (R.Name <> '.') and (R.Name <> '..') then
      begin
        S := AddBackslash(Src) + R.Name;
        D := AddBackslash(Dst) + R.Name;
        if RelDir = '' then
          Rel := R.Name
        else
          Rel := RelDir + '\' + R.Name;
        if (R.Attributes and FILE_ATTRIBUTE_REPARSE_POINT) <> 0 then
          Continue;
        if (R.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0 then
        begin
          if FileExists(D) then
            AddRollbackConflict('KEPT file where backup folder should be restored: ' + Rel)
          else if DirExists(D) and PathChainHasReparse(D) then
            AddRollbackConflict('KEPT linked folder during backup restore: ' + Rel)
          else
          begin
            ForceDirectories(D);
            RestoreBackupFilesBestEffort(S, D, Rel);
          end;
        end
        else if FileExists(S) then
        begin
          if FileExists(S) and PathChainHasReparse(S) then
            Continue;
          if DirExists(D) or (FileExists(D) and PathChainHasReparse(D)) or PathChainHasReparse(ExtractFileDir(D)) then
          begin
            AddRollbackConflict('KEPT current directory/link instead of restoring: ' + Rel);
            Continue;
          end;
          if not FileExists(D) then
          begin
            if not IsRegularNoReparse(S) then
              AddRollbackConflict('Could not restore backup file: source missing or linked: ' + Rel)
            else if not FileCopy(S, D, True) then
              AddRollbackConflict('Could not restore backup file without overwrite: ' + Rel);
          end
          else
          begin
            try
              CurHash := GetSHA256OfFile(D);
              OldHash := GetSHA256OfFile(S);
            except
              AddRollbackConflict('Could not verify current/backup file; kept current: ' + Rel);
              Continue;
            end;
            if CurHash = OldHash then
              Continue;
            // 제어 파일만 되돌린다. unins* 파일은 실패 원복 중 절대 덮어쓰거나 지우지 않는다.
            if IsInstallerControlFile(Rel) then
            begin
              if not FileCopy(S, D, False) then
                AddRollbackConflict('Could not restore installer control file (write failed); old copy remains in backup: ' + Rel);
            end
            else if IsUninstallerFile(Rel) then
            begin
              AddRollbackConflict('KEPT changed existing uninstaller file (never overwrite or delete during rollback); old copy remains in backup: ' + Rel);
            end
            else
            begin
              NewHash := RollbackPackageHash(Rel);
              if (NewHash <> '') and (CurHash = NewHash) then
              begin
                if not FileCopy(S, D, False) then
                  AddRollbackConflict('Could not restore old file (write failed); old copy remains in backup: ' + Rel);
              end
              else
                AddRollbackConflict('KEPT user-edited/unknown current file; old copy remains in backup: ' + Rel);
            end;
          end;
        end;
      end;
    until not FindNext(R);
  finally
    FindClose(R);
  end;
end;

procedure RemoveNewUninstallerArtifacts(const AppDir, BackupDir: String);
var
  R: TFindRec;
  Rel: String;
begin
  if not FindFirst(AddBackslash(AppDir) + 'unins*.*', R) then
    Exit;
  try
    repeat
      if (R.Name <> '.') and (R.Name <> '..') and ((R.Attributes and FILE_ATTRIBUTE_DIRECTORY) = 0) and IsUninstallerFile(R.Name) then
      begin
        Rel := R.Name;
        if not FileExists(AddBackslash(BackupDir) + Rel) then
          AddRollbackConflict('KEPT new uninstaller file (never delete during rollback): ' + Rel);
      end;
    until not FindNext(R);
  finally
    FindClose(R);
  end;
end;

procedure RemoveUnbackedControlFile(const AppDir, BackupDir, Name: String);
var
  D: String;
begin
  D := AddBackslash(AppDir) + Name;
  if FileExists(D) and (not DirExists(D)) and (not PathChainHasReparse(D))
    and (not FileExists(AddBackslash(BackupDir) + Name)) then
  begin
    if not DeleteFile(D) then
      AddRollbackConflict('Could not remove new installer control file from failed install: ' + Name);
  end;
end;

procedure RemoveNewInstallerControlFiles(const AppDir, BackupDir: String);
begin
  RemoveUnbackedControlFile(AppDir, BackupDir, SSAK_MANIFEST_NAME);
  RemoveUnbackedControlFile(AppDir, BackupDir, SSAK_PACKAGE_LIST_NAME);
  RemoveUnbackedControlFile(AppDir, BackupDir, SSAK_INSTALL_MARKER_NAME);
  RemoveUnbackedControlFile(AppDir, BackupDir, SSAK_INSTALL_RECORD_NAME);
end;

procedure RemoveNewPackageFiles(const AppDir: String);
var
  I: Integer;
  Line, Rel, Hash, Dest, BFull: String;
begin
  if not SsakRollbackHasTrusted then
    Exit;
  for I := 1 to GetArrayLength(SsakRollbackTrusted) - 1 do
  begin
    Line := SsakRollbackTrusted[I];
    if (Length(Line) <= 65) or (Copy(Line, Length(Line) - 64, 1) <> #9) then
      Continue;
    Rel := Copy(Line, 1, Length(Line) - 65);
    Hash := LowerCase(Copy(Line, Length(Line) - 63, 64));
    if (not IsSafeRelativePath(Rel)) or IsReservedControlPath(Rel) or (Rel = SSAK_PACKAGE_LIST_NAME) then
      Continue;
    Dest := AddBackslash(AppDir) + Rel;
    BFull := AddBackslash(AddBackslash(SsakBackupDir) + 'files') + Rel;
    if FileExists(BFull) then
      Continue;
    if not FileExists(Dest) then
      Continue;
    if PathChainHasReparse(Dest) then
    begin
      AddRollbackConflict('KEPT linked new package path during rollback: ' + Rel);
      Continue;
    end;
    try
      if LowerCase(GetSHA256OfFile(Dest)) = Hash then
      begin
        if not DeleteFile(Dest) then
          AddRollbackConflict('Could not remove new package file created by failed install: ' + Rel);
      end;
    except
      AddRollbackConflict('Could not check new package file during rollback: ' + Rel);
    end;
  end;
end;

procedure DeinitializeSetup();
var
  RollbackRoot, ConflictPath: String;
begin
  if not SsakInstallFinalized and (SsakInstallStarted or SsakPrepareMutated or (SsakPrepareConflictCount > 0)) then
  begin
    RollbackRoot := SsakBackupRootDir;
    SsakRollbackConflicts := 0;
    SsakRollbackConflictLines := '';
    SsakRollbackHasTrusted := False;
    if RollbackRoot <> '' then
    begin
      if LoadStringsFromFile(AddBackslash(RollbackRoot) + SSAK_PACKAGE_LIST_NAME, SsakRollbackTrusted) then
      begin
        if (GetArrayLength(SsakRollbackTrusted) > 0) and (SsakRollbackTrusted[0] = SSAK_PACKAGE_HEADER) then
          SsakRollbackHasTrusted := True;
      end;
    end;
    if (SsakBackupDir <> '') and (RollbackRoot <> '') then
    begin
      RestoreBackupFilesBestEffort(AddBackslash(SsakBackupDir) + 'files', RollbackRoot, '');
      RemoveNewUninstallerArtifacts(RollbackRoot, AddBackslash(SsakBackupDir) + 'files');
      RemoveNewInstallerControlFiles(RollbackRoot, AddBackslash(SsakBackupDir) + 'files');
      RemoveNewPackageFiles(RollbackRoot);
    end;
    if (SsakRollbackConflicts = 0) and (SsakPrepareConflictCount = 0) then
      RestoreUninstallRegistration
    else
      DisableUninstallRegistration;
    if SsakRollbackConflicts > 0 then
    begin
      if SsakBackupDir <> '' then
      begin
        ConflictPath := AddBackslash(SsakBackupDir) + 'rollback-conflicts.txt';
        SaveStringToFile(ConflictPath, SsakRollbackConflictLines, False);
      end;
      Log('Inno rollback completed with ' + IntToStr(SsakRollbackConflicts) + ' conflicts; old copies remain in backup');
    end;
  end;
end;

function CheckInstallDir(const Dir: String): String;
begin
  Result := '';
  if IsSystemDir(Dir) then
  begin
    Result := '이 폴더에는 설치할 수 없습니다. 새 폴더를 선택해 주세요.';
    Exit;
  end;
  if PathChainHasReparse(Dir) then
  begin
    Result := '설치 경로에 링크(정션)가 포함되어 있어 안전하게 설치할 수 없습니다. 다른 폴더를 선택해 주세요.';
    Exit;
  end;
  if DirExists(Dir) and TreeHasReparse(Dir) then
  begin
    Result := '설치 폴더 안에 링크(정션)가 있어 안전하게 설치할 수 없습니다. 링크를 분리한 뒤 다시 시도해 주세요.';
    Exit;
  end;
  if DirExists(Dir) and DirHasEntries(Dir) and (not InstalledByUs(Dir)) then
    Result := '선택한 폴더에 다른 파일이 있습니다. 기존 파일을 덮어쓰지 않도록 새 폴더를 선택해 주세요.';
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Problem: String;
begin
  Result := True;
  if CurPageID = wpSelectDir then
  begin
    Problem := CheckInstallDir(WizardForm.DirEdit.Text);
    if Problem <> '' then
    begin
      SuppressibleMsgBox(Problem, mbError, MB_OK, IDOK);
      Result := False;
    end;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  AppDir, Problem, HookScript: String;
  ResultCode: Integer;
  Launched: Boolean;
begin
  Result := '';
  AppDir := ExpandConstant('{app}');
  Problem := CheckInstallDir(AppDir);
  if Problem <> '' then
  begin
    Result := Problem;
    Exit;
  end;
  if FileExists(AddBackslash(AppDir) + '{#MyAppExeName}') then
  begin
    Launched := RunCloseScript(AppDir, ResultCode);
    if not (Launched and (ResultCode = 0)) then
    begin
      if Launched and (ResultCode = 2) then
        Result := '{#MyAppName}가 실행 중입니다. 앱을 닫은 뒤 다시 설치해 주세요.'
      else
        Result := '실행 중인 {#MyAppName}를 확인하지 못했습니다. 앱을 닫은 뒤 다시 설치해 주세요.';
      Exit;
    end;
  end;
  SnapshotUninstallRegistration;
  Result := PrepareTransitionBackup(AppDir);
  if Result = '' then
  begin
#ifdef SSAK_TEST_AFTER_BACKUP_HOOK
    HookScript := GetEnv('SSAK_TEST_AFTER_BACKUP_SCRIPT');
    if HookScript <> '' then
    begin
      if (not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), '-NoProfile -ExecutionPolicy Bypass -File "' + HookScript + '"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode)) or (ResultCode <> 0) then
      begin
        Result := '테스트 훅 실행에 실패해 설치를 멈췄습니다.';
        Exit;
      end;
      Log('SSAK_TEST_AFTER_BACKUP_HOOK_DONE');
    end;
#endif
    Result := VerifyLegacyUninstallerAfterBackup(AppDir);
  end;
end;

// 설정 폴더에도 사용자가 저장한 영상이 있을 수 있다. 제거 시에도 그대로 둔다.
