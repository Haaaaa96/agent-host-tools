<#
.SYNOPSIS
  Installs, removes or shows the Task Scheduler task that runs agent_orphan_reaper.ps1.

.DESCRIPTION
  The task runs as the current user, only while that user is logged on, with limited rights. Registering
  it does not need an elevated shell. It starts a minute after installation and repeats every
  -IntervalMinutes.

  pwsh.exe is preferred; Windows PowerShell is used when PowerShell 7 is not installed. A console window
  may flash briefly on each run, because Task Scheduler starts console programs in the user's session.

.EXAMPLE
  pwsh -NoProfile -File reaper/register_scheduled_task.ps1 -Install -DryRunTask

.EXAMPLE
  pwsh -NoProfile -File reaper/register_scheduled_task.ps1 -Status

.EXAMPLE
  pwsh -NoProfile -File reaper/register_scheduled_task.ps1 -Uninstall
#>
[CmdletBinding(DefaultParameterSetName = 'Status')]
param(
    [Parameter(ParameterSetName = 'Install', Mandatory)] [switch]$Install,
    [Parameter(ParameterSetName = 'Uninstall', Mandatory)] [switch]$Uninstall,
    [Parameter(ParameterSetName = 'Status')] [switch]$Status,
    [string]$TaskName = 'AgentOrphanReaper',
    [Parameter(ParameterSetName = 'Install')] [ValidateRange(5, 1440)] [int]$IntervalMinutes = 30,
    [Parameter(ParameterSetName = 'Install')] [string]$ScriptPath,
    [Parameter(ParameterSetName = 'Install')] [string]$ConfigPath,
    [Parameter(ParameterSetName = 'Install')] [string]$StateDir,
    # Register the task with -DryRun. Combine it with -StateDir: the reaper then keeps its sampling state and
    # a reaper-dryrun-<yyyyMM>.log in that directory, so you can read what it would have closed.
    [Parameter(ParameterSetName = 'Install')] [switch]$DryRunTask,
    [Parameter(ParameterSetName = 'Install')] [switch]$IncludeWindowed,
    [Parameter(ParameterSetName = 'Install')] [switch]$ConservativeLauncherMode
)

$ErrorActionPreference = 'Stop'
if (-not (Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue)) {
    throw 'The ScheduledTasks module is not available; this script needs Windows 8 / Server 2012 or later.'
}

function Get-ReaperTask([string]$Name) {
    return Get-ScheduledTask -TaskName $Name -TaskPath '\' -ErrorAction SilentlyContinue
}

switch ($PSCmdlet.ParameterSetName) {
    'Install' {
        if ($DryRunTask -and -not $StateDir) { throw '-DryRunTask needs -StateDir, otherwise the task output is lost.' }
        if (-not $ScriptPath) { $ScriptPath = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) 'agent_orphan_reaper.ps1' }
        $resolvedScript = (Resolve-Path -LiteralPath $ScriptPath).Path
        $shell = (Get-Command pwsh.exe -ErrorAction SilentlyContinue).Source
        if (-not $shell) { $shell = (Get-Command powershell.exe).Source }

        $arguments = @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden',
            '-File', "`"$resolvedScript`"")
        if ($ConfigPath) { $arguments += @('-ConfigPath', "`"$((Resolve-Path -LiteralPath $ConfigPath).Path)`"") }
        if ($StateDir) { $arguments += @('-StateDir', "`"$StateDir`"") }
        if ($DryRunTask) { $arguments += '-DryRun' }
        if ($IncludeWindowed) { $arguments += '-IncludeWindowed' }
        if ($ConservativeLauncherMode) { $arguments += '-ConservativeLauncherMode' }

        $action = New-ScheduledTaskAction -Execute $shell -Argument ($arguments -join ' ')
        $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)
        $principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
            -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
        $task = New-ScheduledTask -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
            -Description 'Closes idle process trees left behind by coding-agent CLIs and their stdio MCP servers.'
        Register-ScheduledTask -TaskName $TaskName -TaskPath '\' -InputObject $task -Force | Out-Null
        Write-Output "installed: $TaskName every $IntervalMinutes min -> $shell $($arguments -join ' ')"
    }
    'Uninstall' {
        if (Get-ReaperTask $TaskName) {
            Unregister-ScheduledTask -TaskName $TaskName -TaskPath '\' -Confirm:$false
            Write-Output "removed: $TaskName"
        } else {
            Write-Output "not installed: $TaskName"
        }
    }
    default {
        $task = Get-ReaperTask $TaskName
        if (-not $task) { Write-Output "not installed: $TaskName"; return }
        $info = Get-ScheduledTaskInfo -TaskName $TaskName -TaskPath '\'
        Write-Output ("installed: {0} state={1} last-run={2} last-result={3} next-run={4}" -f
            $TaskName, $task.State, $info.LastRunTime, $info.LastTaskResult, $info.NextRunTime)
        Write-Output ("action: {0} {1}" -f $task.Actions[0].Execute, $task.Actions[0].Arguments)
    }
}
