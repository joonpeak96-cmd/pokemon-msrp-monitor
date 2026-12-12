# Portable local runner script for Windows Task Scheduler (runs every 2 minutes with zero GitHub cron delay)
$ErrorActionPreference = "Continue"
$RepoDir = Split-Path -Parent $PSScriptRoot
$LogDir = Join-Path $RepoDir "data"
$LogFile = Join-Path $LogDir "local_monitor.log"

$PythonExe = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $PythonExe -or $PythonExe -like "*WindowsApps*") {
    $Candidate = Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"
    if (Test-Path $Candidate) { $PythonExe = $Candidate }
}

if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

Set-Location $RepoDir
$ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
"=== Run $ts ===" | Out-File -FilePath $LogFile -Append -Encoding utf8
& $PythonExe -m pokemon_msrp_monitor sync-prices *>> $LogFile
& $PythonExe -m pokemon_msrp_monitor poll-rss --delay 2 *>> $LogFile
& $PythonExe -m pokemon_msrp_monitor poll-bestbuy *>> $LogFile
& $PythonExe -m pokemon_msrp_monitor poll-imap *>> $LogFile

if (Test-Path $LogFile) {
    $lines = Get-Content $LogFile -Tail 500
    $lines | Set-Content $LogFile -Encoding utf8
}
