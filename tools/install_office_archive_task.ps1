<#
.SYNOPSIS
Registers two Windows Task Scheduler jobs on the office PC for Techmerion One's office archive: the hourly
sync and a weekly check of the copies the archive already holds.

.DESCRIPTION
Runs `python -m tools.office_archive sync` under the current Windows user account every hour, with
MultipleInstances=IgnoreNew so overlapping runs never collide. Uses the key file path (never passes
a secret on the command line). Supports -WhatIf to preview the tasks without creating them.

Before registering a new archive, run tools.office_archive init with its root and external inventory.
If an existing archive was lost, restore its index or rebuild it against the pre-loss inventory instead.

A second task, "<TaskName>-Verify", runs `python -m tools.office_archive verify` once a week (-VerifyDay,
-VerifyAt; if the PC was off, at its next start). It reads every copy again and compares it with its
recorded SHA-256, with no key and no network. Its "Last Run Result" is 0 when every copy is whole and 3
when one is missing or altered; `status` shows the date of the last clean check. The sync only fetches
what is new, so without this task damage to a copy already confirmed stayed unseen until someone ran
`verify` by hand.

-Inventory is the archive's own list of every copy it ever stored, a file outside the archive folder and best
on another disk than it. Both tasks get it. The sync writes each copy into it before it confirms the copy to
the server; the weekly check compares the index with it, so a copy that went together with its index line is
named as missing instead of going unseen. Keep it in the computer's backup like the key file.

.EXAMPLE
powershell -ExecutionPolicy Bypass -File tools/install_office_archive_task.ps1 `
    -Root "D:\TechmerionArchive" `
    -Inventory "C:\Users\office\Techmerion\archive-inventory.jsonl" `
    -Key "C:\Users\office\Techmerion\archive-key.json" `
    -Hub "https://app.example.test:8443" `
    -Ca "C:\Users\office\Techmerion\edge-ca.pem"
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)]
    [string]$Root,

    [Parameter(Mandatory = $true)]
    [string]$Inventory,

    [Parameter(Mandatory = $true)]
    [string]$Key,

    [Parameter(Mandatory = $true)]
    [string]$Hub,

    [string]$Ca = "",
    [string]$Python = "",
    [string]$TaskName = "TechmerionOne-OfficeArchive",
    [int]$IntervalMinutes = 60,
    [ValidateSet("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")]
    [string]$VerifyDay = "Monday",
    [ValidatePattern('^([01][0-9]|2[0-3]):[0-5][0-9]$')]
    [string]$VerifyAt = "07:30"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($IntervalMinutes -lt 5 -or $IntervalMinutes -gt 1440) {
    throw "IntervalMinutes must be between 5 and 1440."
}
if (-not ($Hub -match '^https://')) {
    throw "Hub must be an https:// origin (the server's private listener)."
}
if (-not (Test-Path -LiteralPath $Key -PathType Leaf)) {
    throw "Key file not found: $Key"
}
if ($Ca -and -not (Test-Path -LiteralPath $Ca -PathType Leaf)) {
    throw "CA file not found: $Ca"
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $Python) {
    $VenvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $VenvPy -PathType Leaf) {
        $Python = $VenvPy
    } else {
        $Python = (Get-Command python -ErrorAction Stop).Source
    }
}

# The folder as a full path (a relative one would be read from the task's working directory, the repository), and
# quoted as Windows reads a command line: a backslash before the closing quote is doubled. Typed as
# "D:\TechmerionArchive\", the folder's quote became part of its name: the sync lost its --key and --hub, and the
# weekly check looked in a folder that does not exist.
$Root = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Root)
$QuotedRoot = '"' + ($Root -replace '(\\+)$', '$1$1') + '"'

# The inventory as a full path too, and never inside the archive folder: it would be lost together with it.
$Inventory = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Inventory)
$RootPrefix = $Root.TrimEnd('\') + '\'
if (($Inventory + '\').StartsWith($RootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Inventory must be a file outside the archive folder ($Root), best on another disk."
}
if (Test-Path -LiteralPath $Inventory -PathType Container) {
    throw "Inventory must be a file, not a folder: $Inventory"
}
$QuotedInventory = '"' + $Inventory + '"'

$ArgParts = @(
    "-m", "tools.office_archive", "sync",
    "--root", $QuotedRoot,
    "--inventory", $QuotedInventory,
    "--key", ('"' + (Resolve-Path -LiteralPath $Key).Path + '"'),
    "--hub", ('"' + $Hub + '"')
)
if ($Ca) {
    $ArgParts += @("--ca", ('"' + (Resolve-Path -LiteralPath $Ca).Path + '"'))
}
$Arguments = $ArgParts -join " "

$Action = New-ScheduledTaskAction -Execute $Python -Argument $Arguments -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$Settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 45)
$Principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) `
    -LogonType S4U -RunLevel Limited

if ($PSCmdlet.ShouldProcess($TaskName, "Register scheduled task running $Python $Arguments")) {
    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $Action `
        -Trigger $Trigger `
        -Settings $Settings `
        -Principal $Principal `
        -Description "Techmerion One office archive sync (runs every $IntervalMinutes minutes)." `
        -Force | Out-Null
    Write-Output "Registered scheduled task '$TaskName' (every $IntervalMinutes min, working dir: $RepoRoot)."
    Write-Output "Verify manually once: `"$Python`" $Arguments"
}

# The weekly check of what the archive already holds: no key, no network, the archive folder and its inventory.
$VerifyName = "$TaskName-Verify"
$VerifyArguments = @(
    "-m", "tools.office_archive", "verify", "--root", $QuotedRoot, "--inventory", $QuotedInventory
) -join " "
$VerifyAction = New-ScheduledTaskAction -Execute $Python -Argument $VerifyArguments -WorkingDirectory $RepoRoot
$VerifyTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $VerifyDay -At $VerifyAt
$VerifySettings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 8)

if ($PSCmdlet.ShouldProcess($VerifyName, "Register scheduled task running $Python $VerifyArguments")) {
    Register-ScheduledTask `
        -TaskName $VerifyName `
        -Action $VerifyAction `
        -Trigger $VerifyTrigger `
        -Settings $VerifySettings `
        -Principal $Principal `
        -Description "Techmerion One office archive: weekly check of every stored copy ($VerifyDay $VerifyAt)." `
        -Force | Out-Null
    Write-Output "Registered scheduled task '$VerifyName' (every $VerifyDay at $VerifyAt; result 3 = a copy is missing or altered)."
}
