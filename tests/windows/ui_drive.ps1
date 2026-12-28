# Reads and presses the running app's own window through Windows UI Automation, as a screen reader would.
# Usage: ui_drive.ps1 <process id> state | download <url> <video|audio>
param([int]$ProcessId, [string]$Action, [string]$Url, [string]$Kind)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$ae = [Windows.Automation.AutomationElement]
$all = [Windows.Automation.TreeScope]::Descendants
$byProcess = New-Object Windows.Automation.PropertyCondition($ae::ProcessIdProperty, $ProcessId)

function Window { $ae::RootElement.FindFirst([Windows.Automation.TreeScope]::Children, $byProcess) }
function Texts {
  $names = foreach ($e in (Window).FindAll($all, [Windows.Automation.Condition]::TrueCondition)) {
    try { if ($e.Current.Name -and -not $e.Current.IsOffscreen) { $e.Current.Name } } catch { }
  }
  @($names | Select-Object -Unique)
}
function Button([string]$name, [int]$seconds) {
  $end = (Get-Date).AddSeconds($seconds)
  do {
    foreach ($e in (Window).FindAll($all, (New-Object Windows.Automation.PropertyCondition($ae::NameProperty, $name)))) {
      try { if ($e.Current.ControlType -eq [Windows.Automation.ControlType]::Button -and $e.Current.IsEnabled -and -not $e.Current.IsOffscreen) { return $e } } catch { }
    }
    Start-Sleep -Milliseconds 300
  } while ((Get-Date) -lt $end)
  $null
}
function Press([string]$name, [int]$seconds) {
  $b = Button $name $seconds
  if (-not $b) { return $false }
  $b.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
  $true
}

$out = [ordered]@{}
try {
  if ($Action -eq 'download') {
    Set-Clipboard -Value $Url
    $out.paste = Press '링크 붙여넣기' 10
    $out.ready = [bool](Button '다운로드' 60)
    $out.popup = (Texts) -join ' / '
    if ($Kind -eq 'audio') { $out.audio = Press '음원만' 5; Start-Sleep -Milliseconds 500 }
    $out.confirm = Press '다운로드' 5
    Start-Sleep -Seconds 1
  }
  $out.texts = (Texts) -join ' / '
} catch { $out.error = "$_" }
$out | ConvertTo-Json -Compress
