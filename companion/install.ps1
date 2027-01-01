# Installs the Task Rewards popups for this Windows user, or removes them with -Uninstall.
param([switch]$Uninstall)
$ErrorActionPreference = "Stop"
$dir = Join-Path $env:USERPROFILE "TaskRewardsPopups"
$script = Join-Path $dir "popups.pyw"
$link = Join-Path ([Environment]::GetFolderPath("Startup")) "Task Rewards popups.lnk"

# Stop a copy that is already running (only this program)
Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
  Where-Object { $_.CommandLine -and $_.CommandLine.Contains($script) } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

if ($Uninstall) {
  foreach ($f in $link, $script, (Join-Path $dir "config.json")) { if (Test-Path $f) { Remove-Item $f } }
  Write-Host "Task Rewards popups removed."
  return
}

$python = Get-Command pythonw.exe -ErrorAction SilentlyContinue
if (-not $python) { throw "Python 3.9 or newer is needed: https://www.python.org/downloads/" }
New-Item -ItemType Directory -Force $dir | Out-Null
Copy-Item (Join-Path $PSScriptRoot "popups.pyw") $script -Force
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
$s.TargetPath = $python.Source
$s.Arguments = '"' + $script + '"'
$s.WorkingDirectory = $dir
$s.Save()
Start-Process $python.Source -ArgumentList ('"' + $script + '"') -WorkingDirectory $dir
Write-Host "Installed in $dir. It starts with Windows."
