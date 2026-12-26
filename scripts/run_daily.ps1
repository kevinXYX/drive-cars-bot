<#
.SYNOPSIS
One daily run for a scheduler: works out today's date when it runs, then runs the daily cycle.

.DESCRIPTION
`run` needs --date, and a scheduled task must never carry a fixed date, so this small wrapper asks the pack for
"today" every time it starts: today's date in the time zone of config\pack.yaml (Brisbane for Drive Cars), and then
runs

  python -m drivecars run --date <that date> --inbox <Inbox> [--backend <Backend>]

From the repo root with relative paths only (it never passes --root). scripts\schedule_daily.ps1 registers it as the
daily task; you can also run it by hand.

Exit code: the exit code of `run` (0 clean, 10 completed with warnings, 2 input fail-safe, 3 config invalid, 4 backend
unavailable, 75 another run is in progress ...); 3 when the config does not load, so today's date cannot be worked
out; 64 for a mistake in the options; 1 for any other failure of this script.

.PARAMETER Inbox
The folder holding the day's files, relative to the repo root (default: data/inbox). A trailing / or \ is dropped; an
empty or absolute path, or one with a double quote, exits 64.

.PARAMETER Backend
api, claude-code, fake or replay (anything else exits 64). Passed as --backend only when given; otherwise `run` uses the backend: line of
config\drivecars.yaml. A key is never read or passed here: the api backend reads ANTHROPIC_API_KEY from the
environment of whoever runs this.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_daily.ps1 -Inbox data/inbox -Backend fake
#>
[CmdletBinding()]
param(
    [string]$Inbox = 'data/inbox',
    [string]$Backend
)

$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
$Utf8 = New-Object System.Text.UTF8Encoding($false)
try { [Console]::OutputEncoding = $Utf8 } catch { }   # the commands print UTF-8; no console handle is fine too
$env:PYTHONUNBUFFERED = '1'

function Stop-Usage([string]$Message) {
    [Console]::Error.WriteLine("run_daily: $Message")
    exit 64
}

# A relative folder; a trailing slash or backslash is dropped (a backslash before the closing quote of a quoted
# argument would escape the quote).
$Inbox = $Inbox.Trim().TrimEnd('/', '\')
if ($Inbox -eq '') { Stop-Usage '-Inbox is empty: give a folder relative to the repo root' }
if ($Inbox.Contains('"')) { Stop-Usage '-Inbox must not contain a double quote' }
if ($Inbox -match '[\x00-\x1f<>|?*]' -or [IO.Path]::IsPathRooted($Inbox)) { Stop-Usage "-Inbox must be a folder relative to the repo root: $Inbox" }
if ($PSBoundParameters.ContainsKey('Backend') -and @('api', 'claude-code', 'fake', 'replay') -cnotcontains $Backend) {
    Stop-Usage '-Backend must be one of: api, claude-code, fake, replay'
}

function Get-Python {
    foreach ($candidate in @('.venv\Scripts\python.exe', '.venv/bin/python')) {
        if (Test-Path -LiteralPath $candidate) { return (Join-Path '.' $candidate) }
    }
    if (Get-Command python -ErrorAction SilentlyContinue) { return 'python' }
    throw 'no Python found: create the virtual environment first (README, Quick start)'
}

# Today in the pack's time zone, from the config the run itself will load.
$DateSnippet = @'
import sys
from datetime import datetime
from pathlib import Path

from drivecars.config import ConfigError, load_config

try:
    print(datetime.now(load_config(Path(".")).pack.tzinfo).date().isoformat())
except ConfigError as exc:
    print("config invalid, so today's date cannot be worked out: " + "; ".join(exc.lines[:3]), file=sys.stderr)
    sys.exit(3)
'@

$code = 1
Push-Location $Repo
try {
    $python = Get-Python
    $date = [string](($DateSnippet | & $python -) | Select-Object -First 1)
    if ($LASTEXITCODE -ne 0) {
        $code = [int]$LASTEXITCODE
        Write-Host "run_daily: could not work out today's date (exit $code)"
    } elseif ($date.Trim() -notmatch '^\d{4}-\d{2}-\d{2}$') {
        Write-Host 'run_daily: the date was not YYYY-MM-DD; nothing was run'
    } else {
        $date = $date.Trim()
        $runArgs = @('-m', 'drivecars', 'run', '--date', $date, '--inbox', $Inbox)
        if ($PSBoundParameters.ContainsKey('Backend')) { $runArgs += @('--backend', $Backend) }
        Write-Host "run_daily: run date $date (today in the pack's time zone)"
        & $python @runArgs
        $code = [int]$LASTEXITCODE
    }
} catch {
    Write-Host "run_daily: FAILED: $($_.Exception.Message)"
    $code = 1
} finally {
    Pop-Location
}
exit $code
