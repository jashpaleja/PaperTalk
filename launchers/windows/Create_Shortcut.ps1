param(
    [switch]$Desktop
)

$ErrorActionPreference = "Stop"
$winDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = (Resolve-Path (Join-Path $winDir "..\..")).Path
$targetBat = Join-Path $winDir "Paper Talk.bat"
$iconPath = Join-Path $repoRoot "assets\paper_talk.ico"

$shell = New-Object -ComObject WScript.Shell

$localShortcut = Join-Path $winDir "Paper Talk.lnk"
$sc = $shell.CreateShortcut($localShortcut)
$sc.TargetPath = $targetBat
$sc.WorkingDirectory = $repoRoot
$sc.Description = "Launch Paper Talk Dashboard"
if (Test-Path $iconPath) {
    $sc.IconLocation = "$iconPath,0"
}
$sc.Save()
Write-Host "Created shortcut: $localShortcut"

if ($Desktop) {
    $desktopPath = [Environment]::GetFolderPath("Desktop")
    $desktopShortcut = Join-Path $desktopPath "Paper Talk.lnk"
    Copy-Item -Force $localShortcut $desktopShortcut
    Write-Host "Copied shortcut to Desktop: $desktopShortcut"
}
