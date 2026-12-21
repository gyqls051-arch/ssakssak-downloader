# 두 저장소에 같은 사본이 있습니다. 고치면 함께 고쳐야 합니다.
# 사본 버전: 1
param(
 [Parameter(Mandatory=$true, Position=0)][string]$File
)
# Inno Setup(ISCC) SignTool 이 제거기 임시 파일과 설치 파일을 부를 때 쓰는 어댑터.
# 서명 규칙과 인증서 처리는 tools/sign_release.ps1 한 곳에만 둔다.
$ErrorActionPreference='Stop'
$repoRoot=[IO.Path]::GetFullPath((Split-Path $PSScriptRoot -Parent))
$full=[IO.Path]::GetFullPath($File)
if(-not $full.StartsWith($repoRoot+[IO.Path]::DirectorySeparatorChar,[StringComparison]::OrdinalIgnoreCase)){throw 'Artifact outside project'}
$product=$env:SSAK_SIGN_PRODUCT
$version=$env:SSAK_SIGN_VERSION
if([string]::IsNullOrWhiteSpace($product) -or [string]::IsNullOrWhiteSpace($version)){throw 'Signing product and version are required'}
& (Join-Path $PSScriptRoot 'sign_release.ps1') -Artifact $full.Substring($repoRoot.Length+1) -Product $product -Version $version
if(-not $?){throw 'Inno artifact signing failed'}
