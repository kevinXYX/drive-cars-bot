<#
.SYNOPSIS
Runs the three test runs from a clean state and copies the results into handback\.

.DESCRIPTION
From the repo root, with relative paths only (it never passes --root, so no transcript holds a local folder):

  1. reset --yes                      (deletes state\, runs\, outbox\ and alerts\ in this folder)
  2. Run 1: Day 1, run date 2026-12-21, data\day1
  3. approve --all --by "assumed approved per brief"   (the test assumes every Day 1 draft was approved and sent)
  4. Run 2: Day 2, run date 2026-12-22, data\day2
  5. scripts\make_run3_inbox.py       (data\run3 = Day 2 without Source C)
  6. Run 3: Day 2 again on data\run3; it must stop with exit 2 (the script deletes data\run3 when it ends)

Each run's files (runs\<run id>\), the alert files it wrote and a console transcript go to handback\run1, run2
and run3. The approve step's transcript, the outbox file, runs\run_log.jsonl and backend.txt (which backend made the
hand-back) go to handback\. The script replaces handback\run1, run2 and run3 every time, so copy the folder aside, or
use -OutDir, before you run it with another backend.

Exit code: 0 when Run 1 and Run 2 exit 0 or 10 and Run 3 exits 2; otherwise 1, with a message saying which step failed.
A step that fails before the first run (a bad option, a backend that is not ready, a reset that cannot finish) leaves
the earlier hand-back as it was.

The api and claude-code backends call a real model (the api backend bills your own key; claude-code uses your Claude
plan), so the script asks for confirmation first. -Yes skips the question. The fake backend answers from canned text
and costs nothing.

.PARAMETER Backend
fake (default), claude-code or api.

.PARAMETER Yes
Do not ask before calling a real model.

.PARAMETER OutDir
Where the hand-back goes: handback (the default) or a new folder inside the repo, written relative to the repo root.
No drive, no '..', and no folder name that ends in a dot or a space (Windows drops them, so the name would mean another
folder), and no Windows device name (CON, NUL, COM1 and so on, with or without an extension). Never state, runs,
outbox or alerts (reset deletes them), nor config, skills, bots, data, scripts, drivecars, tests, docs, evals or packs
(they hold the inputs and the code), and never a folder or file that exists in the repo already (handback aside). A bad
value stops the script before anything is run or changed. A new folder therefore works only once: to keep a second
hand-back that you can refresh, put it under handback, for example -OutDir handback\api.

.PARAMETER ViaMcp
Adds --via-mcp to the three runs and to the approval: the runs' hand-off writes go through the MCP tool create_handoff, the
approval's contact records through log_contact (README, MCP server (B1)). The results are the same; only the MCP call counts
are new (run summaries, report.md, runs\run_log.jsonl, approve_all.txt). It needs the optional fastmcp package: without it
a run or the approval exits 4 and the script stops at that step, with the install line in that step's transcript.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_all.ps1 -Backend fake

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_all.ps1 -Backend fake -ViaMcp
#>
[CmdletBinding()]
param(
    [ValidateSet('fake', 'claude-code', 'api')]
    [string]$Backend = 'fake',
    [switch]$Yes,
    [string]$OutDir = 'handback',
    [switch]$ViaMcp
)

$ErrorActionPreference = 'Stop'
$Backend = $Backend.ToLowerInvariant()
$Repo = Split-Path -Parent $PSScriptRoot
$Utf8 = New-Object System.Text.UTF8Encoding($false)
try { [Console]::OutputEncoding = $Utf8 } catch { }   # the commands print UTF-8; no console handle is fine too

$env:PYTHONUNBUFFERED = '1'   # the output and the error lines reach the transcript in the order they were printed
$script:Python = $null
$script:Lines = @()
$script:FinalCode = 1

# The hand-back folder as a clean relative path inside the repo; anything else stops the script before it does a thing.
# Windows ignores a '.' segment and drops a trailing dot or space from a name, so those are normalised or refused
# first; then the full path is compared with the folders the script deletes or reads from.
function Get-OutDir([string]$Path) {
    $text = $Path.Trim().Replace('/', '\')   # forward slashes read as backslashes
    if ($text -eq '') { throw '-OutDir is empty: give a folder inside the repo, relative to the repo root' }
    if ([IO.Path]::IsPathRooted($text) -or $text -match '[:<>|?*"]') {
        throw "-OutDir must be a folder inside the repo, relative to the repo root (no drive, no '..'): $Path"
    }
    $parts = @($text -split '\\' | Where-Object { $_ -ne '' -and $_ -ne '.' })   # -split takes a regular expression
    if ($parts.Count -eq 0) { throw "-OutDir names the repo folder itself; give a new folder inside it: $Path" }
    # A Windows device name (with or without an extension: NUL.txt, aux.tar.gz) is no folder name. The superscript digits
    # are built from their code points, so this file stays ASCII (Windows PowerShell 5.1 reads a file with no BOM as ANSI).
    $super = [string][char]0x00B9 + [char]0x00B2 + [char]0x00B3
    $device = '^(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[0-9' + $super + '])$'
    foreach ($part in $parts) {
        if ($part -eq '..') {
            throw "-OutDir must be a folder inside the repo, relative to the repo root (no drive, no '..'): $Path"
        }
        if ($part.EndsWith('.') -or $part.EndsWith(' ')) {
            throw ("-OutDir: a folder name must not end in a dot or a space (Windows drops it, so '$part' would mean " +
                "another folder): $Path")
        }
        if (($part -split '\.', 2)[0].TrimEnd(' ') -match $device) {   # the name before the first dot
            throw ("-OutDir: '$part' is a Windows device name (CON, NUL, COM1 and so on, with or without an extension), " +
                "not a folder name: $Path")
        }
    }
    $relative = $parts -join '\'
    $full = [IO.Path]::GetFullPath((Join-Path $Repo $relative))
    $guardedNames = @(
        'state', 'runs', 'outbox', 'alerts', 'data', 'config', 'skills', 'bots', 'drivecars', 'tests', 'docs', 'evals',
        'packs', 'scripts', '.github', '.git', '.venv'
    )
    foreach ($name in $guardedNames) {
        $guarded = [IO.Path]::GetFullPath((Join-Path $Repo $name))
        if ($full -ieq $guarded -or $full.StartsWith($guarded + '\', [StringComparison]::OrdinalIgnoreCase)) {
            throw "-OutDir must not be inside ${name}: the script deletes it or reads its inputs from it"
        }
    }
    $top = $parts[0]
    if ($top -ine 'handback' -and (Test-Path -LiteralPath (Join-Path $Repo $top))) {
        throw "-OutDir: '$top' already exists in the repo; use handback or a new folder name"
    }
    return $relative
}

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

# Runs python with the given arguments from the repo root: the output goes to the console as it comes and, with
# the error lines folded in, to $script:Lines. Returns the exit code. (Windows PowerShell 5.1 turns a native
# program's error lines into errors under 'Stop', so that is relaxed for the call.)
function Invoke-Python([string[]]$PyArgs) {
    $teed = $null
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $script:Python @PyArgs 2>&1 |
            ForEach-Object {
                if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.Exception.Message } else { [string]$_ }
            } |
            Tee-Object -Variable teed |
            Out-Host
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($null -eq $teed) { $script:Lines = @() } else { $script:Lines = @($teed) }
    return [int]$code
}

function Get-Display([string[]]$PyArgs) {
    $quoted = $PyArgs | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }
    return 'python ' + ($quoted -join ' ')
}

function Save-Transcript([string]$Path, [string[]]$PyArgs, [int]$Code) {
    $text = ((@('> ' + (Get-Display $PyArgs)) + $script:Lines + @("exit code: $Code")) -join "`n") + "`n"
    [System.IO.File]::WriteAllText((Join-Path $Repo $Path), $text, $Utf8)
}

# Deletes an earlier hand-back folder. A link or junction is removed itself and never followed, so what it points at
# stays (some Windows PowerShell 5.1 builds delete the files of a junction's target when asked to remove it recursively).
# A real folder is deleted with what is in it.
function Remove-HandBackFolder([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -eq $item) { return }
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { $item.Delete() }
    else { Remove-Item -LiteralPath $Path -Recurse -Force }
}

function Get-Names([string]$Folder, [switch]$Folders) {
    if (-not (Test-Path -LiteralPath $Folder)) { return @() }
    if ($Folders) { return @(Get-ChildItem -LiteralPath $Folder -Directory | ForEach-Object { $_.Name }) }
    return @(Get-ChildItem -LiteralPath $Folder -File | ForEach-Object { $_.Name })
}

# One `run`: its console transcript, the new runs\<run id>\ files and the new alert files go to $OutDir\<name>.
function Invoke-OneRun([string]$Name, [string[]]$RunArgs) {
    $dest = Join-Path $OutDir $Name
    New-Item -ItemType Directory -Force -Path $dest | Out-Null
    $runsBefore = Get-Names 'runs' -Folders
    $alertsBefore = Get-Names 'alerts'
    $pyArgs = @('-m', 'drivecars') + $RunArgs
    $code = Invoke-Python $pyArgs
    Save-Transcript (Join-Path $dest 'console.txt') $pyArgs $code
    $newRuns = @(Get-Names 'runs' -Folders | Where-Object { $runsBefore -notcontains $_ })
    if ($newRuns.Count -gt 1) { throw "$Name made more than one folder under runs\; expected at most one" }
    foreach ($run in $newRuns) {
        Copy-Item -Path (Join-Path (Join-Path 'runs' $run) '*') -Destination $dest -Recurse -Force
    }
    $newAlerts = @(Get-Names 'alerts' | Where-Object { $alertsBefore -notcontains $_ })
    if ($newAlerts.Count -gt 0) {
        $alertDest = Join-Path $dest 'alerts'
        New-Item -ItemType Directory -Force -Path $alertDest | Out-Null
        foreach ($file in $newAlerts) { Copy-Item -LiteralPath (Join-Path 'alerts' $file) -Destination $alertDest -Force }
    }
    return $code
}

function Invoke-Main {
    $script:Python = Get-Python

    if ($Backend -ne 'fake') {
        Write-Step "Check the $Backend backend (reads the environment only, calls nothing)"
        $code = Invoke-Python @('-m', 'drivecars', 'doctor', '--backend', $Backend)
        if ($code -ne 0) { throw "the $Backend backend is not ready (doctor exited $code, see above); nothing was run" }
        if (-not $Yes) {
            if ($Backend -eq 'api') { $cost = 'bills your own Anthropic API key (ANTHROPIC_API_KEY)' }
            else { $cost = "uses your Claude plan's usage through the claude program" }
            Write-Host ''
            Write-Host "The $Backend backend calls a real model; it $cost."
            Write-Host ('Runs 1 and 2 make bot calls and Run 3 stops before any call. ' +
                'Each run is capped by limits.max_cost_usd_per_run in config\drivecars.yaml.')
            $answer = ''
            # "$(...)" is always a string: with no console to read from, Read-Host gives nothing, and [string] of nothing is $null
            try { $answer = "$(Read-Host 'Type yes to go on')" } catch { $answer = '' }
            if ($answer.Trim().ToLowerInvariant() -ne 'yes') { throw 'cancelled: nothing was run and nothing was changed' }
        }
    }

    Write-Step 'Reset: delete state, runs, outbox and alerts'
    $code = Invoke-Python @('-m', 'drivecars', 'reset', '--yes')
    if ($code -ne 0) { throw "reset exited $code (expected 0); stopping before any run. The earlier hand-back is untouched" }

    foreach ($name in @('run1', 'run2', 'run3')) {
        Remove-HandBackFolder (Join-Path $OutDir $name)
    }
    foreach ($name in @('approve_all.txt', 'outbox.jsonl', 'run_log.jsonl', 'backend.txt')) {
        $path = Join-Path $OutDir $name
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
    }
    New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
    [System.IO.File]::WriteAllText((Join-Path $Repo (Join-Path $OutDir 'backend.txt')), "backend: $Backend`n", $Utf8)

    # -ViaMcp: the three runs and the approval get --via-mcp at the end of their command line, and nothing else changes
    $mcp = @()
    if ($ViaMcp) { $mcp = @('--via-mcp') }

    Write-Step 'Run 1 (Day 1, run date 2026-12-21)'
    $run1 = Invoke-OneRun 'run1' (@(
        'run', '--date', '2026-12-21', '--inbox', 'data/day1', '--label', 'run1', '--backend', $Backend
    ) + $mcp)
    if ($run1 -ne 0 -and $run1 -ne 10) { throw "Run 1 exited $run1 (expected 0 or 10); stopping. See $OutDir\run1\console.txt" }

    Write-Step 'Approve every Day 1 draft (the test assumes they were approved and sent)'
    $approveArgs = @('-m', 'drivecars', 'approve', '--all', '--by', 'assumed approved per brief') + $mcp
    $code = Invoke-Python $approveArgs
    Save-Transcript (Join-Path $OutDir 'approve_all.txt') $approveArgs $code
    if ($code -ne 0) { throw "approve --all exited $code (expected 0); stopping. See $OutDir\approve_all.txt" }
    if (Test-Path -LiteralPath 'outbox\outbox.jsonl') {
        Copy-Item -LiteralPath 'outbox\outbox.jsonl' -Destination (Join-Path $OutDir 'outbox.jsonl') -Force
    }

    Write-Step 'Run 2 (Day 2, run date 2026-12-22)'
    $run2 = Invoke-OneRun 'run2' (@(
        'run', '--date', '2026-12-22', '--inbox', 'data/day2', '--label', 'run2', '--backend', $Backend
    ) + $mcp)
    if ($run2 -ne 0 -and $run2 -ne 10) { throw "Run 2 exited $run2 (expected 0 or 10); stopping. See $OutDir\run2\console.txt" }

    Write-Step 'Make the Run 3 inbox (Day 2 without Source C)'
    $code = Invoke-Python @('scripts/make_run3_inbox.py')
    if ($code -ne 0) { throw "make_run3_inbox.py exited $code (expected 0); stopping" }

    Write-Step 'Run 3 (Day 2 again, Source C removed: it must stop with exit 2)'
    $run3 = Invoke-OneRun 'run3' (@(
        'run', '--date', '2026-12-22', '--inbox', 'data/run3', '--label', 'run3', '--backend', $Backend
    ) + $mcp)
    if (Test-Path -LiteralPath 'runs\run_log.jsonl') {
        Copy-Item -LiteralPath 'runs\run_log.jsonl' -Destination (Join-Path $OutDir 'run_log.jsonl') -Force
    }

    Write-Step 'Result'
    Write-Host "  Run 1: exit $run1 (expected 0 or 10)"
    Write-Host "  Run 2: exit $run2 (expected 0 or 10)"
    Write-Host "  Run 3: exit $run3 (expected 2)"
    if ($run1 -eq 10 -or $run2 -eq 10) {
        Write-Host '  Note: exit 10 means a run finished with warnings or fallbacks; read its report.md.'
    }
    if ($ViaMcp) {
        Write-Host ('  MCP was on (-ViaMcp): hand-off writes in the runs went through create_handoff, ' +
            'contact records in the approval through log_contact.')
    }
    switch ($Backend) {
        'fake' {
            $made = 'canned bot answers: no model was called, so this checks the pipeline and ' +
                'is not a recording on the real model'
        }
        'claude-code' { $made = 'the bot calls ran through the claude program on your own login' }
        'api' { $made = 'the bot calls ran on the Anthropic API with your own key' }
    }
    Write-Host "  Hand-back in $OutDir\ was produced by the $Backend backend: $made."
    if ($run3 -ne 2) {
        throw "Run 3 exited $run3 (expected 2: it must stop on the missing Source C). See $OutDir\run3\console.txt"
    }
    $script:FinalCode = 0
}

Push-Location $Repo
try {
    $OutDir = Get-OutDir $OutDir
    Invoke-Main
} catch {
    Write-Host ''
    Write-Host "run_all: FAILED: $($_.Exception.Message)"
    $script:FinalCode = 1
} finally {
    # data\run3 is made for Run 3 only. Remove it again, so a copy of data\ (the tests make one) never holds it.
    # A link or junction is removed itself and never followed (listing it lists the folder it points at), so what it
    # points at stays. Delete() takes an empty folder only, so a sub-folder makes it fail and nothing in it is touched.
    try {
        $leftover = Get-Item -LiteralPath 'data\run3' -Force -ErrorAction SilentlyContinue
        if ($null -ne $leftover) {
            $isLink = [bool]($leftover.Attributes -band [IO.FileAttributes]::ReparsePoint)
            if ($leftover.PSIsContainer -and -not $isLink) {
                Get-ChildItem -LiteralPath 'data\run3' -File -Force | Remove-Item -Force
            }
            $leftover.Delete()
        }
    } catch { Write-Host 'run_all: could not remove data\run3; delete it yourself.' }
    Pop-Location
}
exit $script:FinalCode
