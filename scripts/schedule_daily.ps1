<#
.SYNOPSIS
Registers (or removes) a Windows scheduled task that runs the daily cycle at 07:00 Brisbane time.

.DESCRIPTION
With no switch it only prints what it would register and exits 0: nothing is registered, nothing is changed.

-Apply registers one task, DriveCarsBot-DailyRun, that starts every day at 07:00 Australia/Brisbane (UTC+10, no
daylight saving), whatever time zone this machine is in. The trigger's start time is written in UTC (21:00Z) so Task
Scheduler keeps it synchronized across time zones; the script prints the local time that comes to.

The task starts powershell.exe in the repo root and runs scripts\run_daily.ps1, with relative paths only. That wrapper
works out today's date in the pack's time zone every time it starts and runs

  python -m drivecars run --date <today> --inbox <Inbox> [--backend <Backend>]

so no date is ever fixed in the task. `run` has no default for --date, which is why the wrapper exists. The backend is
the one in config\drivecars.yaml unless you pass -Backend, which is then passed on (for example -Backend fake for a
rehearsal that costs nothing). No key or secret goes into the task: the api backend reads ANTHROPIC_API_KEY from the
environment of the account the task runs as (set it with setx, then log in again).

The task runs as your own account, only while you are logged on. It is set to start a missed run once the PC is next
on, but that is not verified for a daily trigger (see the README). Only one run can go at a time anyway: `run` holds
a lock and a second one exits 75.

-Unregister removes the task with exactly that name, and nothing else.

Exit code: 0 done (or the plan printed); 1 the task scheduler refused; 64 a mistake in the options.

.PARAMETER Apply
Register the task. Without it nothing is registered.

.PARAMETER Unregister
Remove the task named DriveCarsBot-DailyRun (not with -Apply).

.PARAMETER Inbox
The folder holding the day's files, relative to the repo root (default: data/inbox). Relative only, no "..", no double
quote; a trailing / or \ is dropped. An empty or absolute path exits 64.

.PARAMETER Backend
api, claude-code, fake or replay (what `run --backend` accepts; anything else exits 64). Passed to `run` as --backend
only when given.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\schedule_daily.ps1

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\schedule_daily.ps1 -Inbox data/inbox -Apply
#>
[CmdletBinding()]
param(
    [switch]$Apply,
    [switch]$Unregister,
    [string]$Inbox = 'data/inbox',
    [string]$Backend
)

$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
$TaskName = 'DriveCarsBot-DailyRun'
$TaskPath = '\'
$BrisbaneHour = 7       # the run time, Australia/Brisbane
$BrisbaneOffset = 10    # UTC+10 all year (no daylight saving)
$UtcHour = ($BrisbaneHour - $BrisbaneOffset + 24) % 24
$KnownBackends = @('api', 'claude-code', 'fake', 'replay')   # the backends `run --backend` accepts

function Stop-Usage([string]$Message) {
    [Console]::Error.WriteLine("schedule_daily: $Message")
    exit 64
}

if ($Apply -and $Unregister) { Stop-Usage '-Apply and -Unregister cannot be used together' }
# A relative folder inside the repo, written so it can sit inside a quoted task argument. A trailing slash or backslash
# is dropped first: a backslash before the closing quote of "data\inbox\" would escape the quote.
$Inbox = $Inbox.Trim().TrimEnd('/', '\')
if ($Inbox -eq '') { Stop-Usage '-Inbox is empty: give a folder relative to the repo root' }
if ($Inbox.Contains('"')) { Stop-Usage '-Inbox must not contain a double quote' }
if ($Inbox -notmatch '^[A-Za-z0-9_.][A-Za-z0-9_./\\ -]*$' -or $Inbox -match '(^|[\\/])\.\.([\\/]|$)' -or [IO.Path]::IsPathRooted($Inbox)) {
    Stop-Usage "-Inbox must be a folder relative to the repo root (letters, digits, _ . - / space; no drive, no '..'): $Inbox"
}
if ($PSBoundParameters.ContainsKey('Backend') -and $KnownBackends -cnotcontains $Backend) {
    Stop-Usage "-Backend must be one of: $($KnownBackends -join ', ')"
}

function Get-ExistingTask {
    # Exactly this name in the root folder (Get-ScheduledTask matches wildcards, so the name is compared again).
    if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) { return $null }
    try {
        return @(Get-ScheduledTask -TaskPath $TaskPath -ErrorAction Stop | Where-Object { $_.TaskName -ceq $TaskName })[0]
    } catch { return $null }
}

function Format-Offset([TimeSpan]$Offset) {
    $sign = if ($Offset -lt [TimeSpan]::Zero) { '-' } else { '+' }
    return 'UTC{0}{1:hh\:mm}' -f $sign, $Offset.Duration()
}

if ($Unregister) {
    if (-not (Get-Command Unregister-ScheduledTask -ErrorAction SilentlyContinue)) {
        Write-Host 'schedule_daily: the task scheduler commands are not available here (Windows only); nothing was removed.'
        exit 0
    }
    if ($null -eq (Get-ExistingTask)) {
        Write-Host "No task named $TaskName; nothing was removed."
        exit 0
    }
    try {
        Unregister-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -Confirm:$false
    } catch {
        [Console]::Error.WriteLine("schedule_daily: could not remove ${TaskName}: $($_.Exception.Message)")
        exit 1
    }
    Write-Host "Removed the task $TaskName."
    exit 0
}

# The first start: the next 21:00 UTC (= 07:00 Brisbane). The daily trigger repeats it from there.
$nowUtc = [DateTime]::UtcNow
$firstUtc = [DateTime]::SpecifyKind($nowUtc.Date.AddHours($UtcHour), [DateTimeKind]::Utc)
if ($firstUtc -le $nowUtc) { $firstUtc = $firstUtc.AddDays(1) }
$startBoundary = $firstUtc.ToString("yyyy-MM-dd'T'HH:mm:ss'Z'", [Globalization.CultureInfo]::InvariantCulture)
$local = [TimeZoneInfo]::Local
$firstLocal = [TimeZoneInfo]::ConvertTimeFromUtc($firstUtc, $local)
$localOffset = Format-Offset ($local.GetUtcOffset($firstUtc))

$argument = '-NoProfile -ExecutionPolicy Bypass -File scripts\run_daily.ps1 -Inbox "{0}"' -f $Inbox
$runLine = 'python -m drivecars run --date <today, worked out when it runs> --inbox "{0}"' -f $Inbox
if ($PSBoundParameters.ContainsKey('Backend')) {
    $argument += " -Backend $Backend"
    $runLine += " --backend $Backend"
    $backendLine = "$Backend (passed because -Backend $Backend was given)"
} else {
    $configured = 'the backend: line of config/drivecars.yaml'
    $configFile = Join-Path $Repo 'config\drivecars.yaml'
    if (Test-Path -LiteralPath $configFile) {
        $match = Select-String -LiteralPath $configFile -Pattern '^backend:\s*([A-Za-z-]+)' | Select-Object -First 1
        if ($match) { $configured = "{0} (backend: in config/drivecars.yaml; no --backend is passed)" -f $match.Matches[0].Groups[1].Value }
    }
    $backendLine = $configured
}
$existing = Get-ExistingTask
$existingLine = if ($null -ne $existing) { 'a task with this name already exists; -Apply replaces it' } else { 'none yet' }

Write-Host "Daily task plan (nothing is registered unless -Apply is given)"
Write-Host "  Task name:      $TaskName"
Write-Host "  Runs:           every day at 0$BrisbaneHour`:00 Australia/Brisbane (UTC+$BrisbaneOffset, no daylight saving) = $UtcHour`:00 UTC"
Write-Host "  Trigger:        daily, StartBoundary $startBoundary (UTC, synchronized across time zones)"
Write-Host ("  On this PC:     {0:HH:mm} local time ({1}), next on {0:ddd d MMM yyyy}" -f $firstLocal, $localOffset)
Write-Host "  Start in:       the repo root ($Repo)"
Write-Host "  Command:        powershell.exe $argument"
Write-Host "  Which runs:     $runLine"
Write-Host "  Inbox:          $Inbox (relative to the repo root)"
Write-Host "  Backend:        $backendLine"
Write-Host '  Secrets:        none in the task; ANTHROPIC_API_KEY is read from your environment when it runs'
Write-Host '  Settings:       your account, only while logged on; a missed run starts when the PC is on; one run at a time; 2 hour limit'
Write-Host "  Existing task:  $existingLine"
if (-not (Test-Path -LiteralPath (Join-Path $Repo $Inbox))) {
    Write-Host "  Note:           the folder $Inbox does not exist yet; every run stops with exit 2 until the day's files are put there"
}

if (-not $Apply) {
    Write-Host ''
    Write-Host 'Nothing was registered. Run it again with -Apply to register the task; -Unregister removes it.'
    exit 0
}

try {
    if (-not (Get-Command Register-ScheduledTask -ErrorAction SilentlyContinue)) {
        throw 'the task scheduler commands are not available here (Windows only); use the cron line in the README instead'
    }
    if (-not (Test-Path -LiteralPath (Join-Path $Repo 'scripts\run_daily.ps1'))) { throw 'scripts\run_daily.ps1 is missing' }
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $argument -WorkingDirectory $Repo
    $trigger = New-ScheduledTaskTrigger -Daily -DaysInterval 1 -At ([DateTime]::Today.AddHours($UtcHour))
    $trigger.StartBoundary = $startBoundary   # with the trailing Z, Task Scheduler uses this UTC time whatever the PC's time zone and daylight saving
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    $principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) `
        -LogonType Interactive -RunLevel Limited
    $description = 'Drive Cars vehicle search bot: the daily cycle at 07:00 Australia/Brisbane. Registered by scripts\schedule_daily.ps1.'
    Register-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -Action $action -Trigger $trigger `
        -Settings $settings -Principal $principal -Description $description -Force | Out-Null
    $made = Get-ExistingTask
    if ($null -eq $made) { throw 'the task was not found after it was registered' }
    Write-Host ''
    Write-Host "Registered $TaskName. Its trigger starts at $($made.Triggers[0].StartBoundary)."
    Write-Host "Check it with: Get-ScheduledTask -TaskName $TaskName | Get-ScheduledTaskInfo"
    Write-Host "Remove it with: powershell -NoProfile -ExecutionPolicy Bypass -File scripts\schedule_daily.ps1 -Unregister"
} catch {
    [Console]::Error.WriteLine("schedule_daily: FAILED: $($_.Exception.Message)")
    exit 1
}
exit 0
