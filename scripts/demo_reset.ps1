<#
.SYNOPSIS
Puts a clean demo workspace in place and prints the commands to type for the three runs. It runs no bot and calls no model.

.DESCRIPTION
From the repo root, with relative paths only (it never passes --root, so no transcript holds a local folder):

  1. doctor --backend <b>     (reads the config and the environment; a nonzero exit stops the script before any change)
  2. a question: Type yes to go on     (-Yes skips it; with no one to answer, the script stops and changes nothing)
  3. reset --yes              (deletes state\, runs\, outbox\ and alerts\ in this folder)
  4. removes data\run3 if it is there (Run 3's inbox: make_run3_inbox.py makes it again)
  5. prints "demo_reset: ready" and the commands for the three runs, in order, with --backend <b>

Day 1 (data\day1) and Day 2 (data\day2) are the inboxes and are never touched. Nor are handback\, config\, bots\,
skills\ and packs\. The script never runs a bot or the run, approve or queue commands itself: it only prints them.

Exit code: 0 when the workspace is clean and the commands are printed; otherwise 1, with one line saying why
("demo_reset: FAILED: ..." or "demo_reset: cancelled: nothing was changed").

The claude-code and api backends call a real model when you type the run commands (the api backend bills your own key;
claude-code uses your Claude plan). This script itself never does.

.PARAMETER Backend
fake (default), claude-code or api. The printed run commands carry it as --backend.

.PARAMETER Yes
Do not ask before deleting.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\demo_reset.ps1 -Backend fake
#>
[CmdletBinding()]
param(
    [ValidateSet('fake', 'claude-code', 'api')]
    [string]$Backend = 'fake',
    [switch]$Yes
)

$ErrorActionPreference = 'Stop'
$Backend = $Backend.ToLowerInvariant()
$Repo = Split-Path -Parent $PSScriptRoot
$Utf8 = New-Object System.Text.UTF8Encoding($false)
try { [Console]::OutputEncoding = $Utf8 } catch { }   # the commands print UTF-8; no console handle is fine too

$env:PYTHONUNBUFFERED = '1'   # the output and the error lines reach the console in the order they were printed
$script:Python = $null
$script:FinalCode = 1

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "== $Text =="
}

function Get-Python {
    foreach ($candidate in @('.venv\Scripts\python.exe', '.venv/bin/python')) {
        if (Test-Path -LiteralPath $candidate) { return (Join-Path '.' $candidate) }
    }
    if (Get-Command python -ErrorAction SilentlyContinue) { return 'python' }
    throw 'no Python found: create the virtual environment first (README, Quick start)'
}

# Runs python with the given arguments from the repo root: the output goes to the console as it comes. Returns the exit
# code. (Windows PowerShell 5.1 turns a native program's error lines into errors under 'Stop', so that is relaxed for
# the call.)
function Invoke-Python([string[]]$PyArgs) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $script:Python @PyArgs 2>&1 |
            ForEach-Object {
                if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.Exception.Message } else { [string]$_ }
            } |
            Out-Host
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    return [int]$code
}

# Run 3's inbox, as run_all does: its files, then the folder. A link or junction is removed itself and never followed,
# so what it points at stays. Delete() takes an empty folder only, so a sub-folder makes it fail and nothing in it is touched.
function Remove-Run3 {
    $item = Get-Item -LiteralPath 'data\run3' -Force -ErrorAction SilentlyContinue
    if ($null -eq $item) { return }
    $isLink = [bool]($item.Attributes -band [IO.FileAttributes]::ReparsePoint)
    if ($item.PSIsContainer -and -not $isLink) {
        Get-ChildItem -LiteralPath 'data\run3' -File -Force | Remove-Item -Force
    }
    $item.Delete()
}

function Invoke-Main {
    $script:Python = Get-Python

    Write-Step "Check the $Backend backend (reads the environment only, calls nothing)"
    $code = Invoke-Python @('-m', 'drivecars', 'doctor', '--backend', $Backend)
    if ($code -ne 0) { throw "doctor exited $code; nothing was changed" }

    if (-not $Yes) {
        Write-Host ''
        Write-Host 'This deletes state\, runs\, outbox\ and alerts\ in this folder, and data\run3 if it is there.'
        Write-Host 'It leaves handback\, data\day1, data\day2, config\, bots\ and packs\ alone, and it calls no model.'
        $answer = ''
        # "$(...)" is always a string: with no console to read from, Read-Host gives nothing, and [string] of nothing
        # is $null
        try { $answer = "$(Read-Host 'Type yes to go on')" } catch { $answer = '' }
        if ($answer.Trim().ToLowerInvariant() -ne 'yes') {
            Write-Host 'demo_reset: cancelled: nothing was changed'
            return
        }
    }

    Write-Step 'Reset: delete state, runs, outbox and alerts'
    $code = Invoke-Python @('-m', 'drivecars', 'reset', '--yes')
    if ($code -ne 0) { throw "reset exited $code" }

    try {
        Remove-Run3
    } catch {
        # the system's own words, on one line and with this folder's path cut to '.'
        $cause = $_.Exception
        if ($null -ne $cause.InnerException) { $cause = $cause.InnerException }
        $reason = (($cause.Message -replace [regex]::Escape($Repo), '.') -replace '\s+', ' ').Trim()
        throw "could not remove data\run3; delete it yourself. Reason: $reason"
    }

    Write-Host ''
    Write-Host 'demo_reset: ready'
    Write-Host 'state\, runs\, outbox\, alerts\ and data\run3 are gone. handback\, data\day1, data\day2, config\,'
    Write-Host 'bots\ and packs\ were not touched. Type these in order; only the run commands call the bots:'
    Write-Host ''
    Write-Host "  python -m drivecars run --date 2026-12-21 --inbox data/day1 --label run1 --backend $Backend"
    Write-Host '  python -m drivecars queue'
    Write-Host '  python -m drivecars approve --all --by "assumed approved per brief"'
    Write-Host "  python -m drivecars run --date 2026-12-22 --inbox data/day2 --label run2 --backend $Backend"
    Write-Host '  python -m drivecars queue'
    Write-Host '  python scripts\make_run3_inbox.py'
    Write-Host "  python -m drivecars run --date 2026-12-22 --inbox data/run3 --label run3 --backend $Backend"
    Write-Host ''
    Write-Host 'Run 3 must stop with exit 2 (Source C is missing), writes an alert and changes no state.'
    $script:FinalCode = 0
}

Push-Location $Repo
try {
    Invoke-Main
} catch {
    Write-Host ''
    Write-Host "demo_reset: FAILED: $($_.Exception.Message)"
    $script:FinalCode = 1
} finally {
    Pop-Location
}
exit $script:FinalCode
