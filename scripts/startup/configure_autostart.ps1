param([switch]$Uninstall)

$ErrorActionPreference = 'Stop'
$project = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$taskName = "Presence Sensor Dashboard ($user)".Replace('\', '-')
$startup = [Environment]::GetFolderPath('Startup')
$legacyEntries = @(
    'SmartThings_Dashboard_AutoStart.cmd',
    'SmartThings_Dashboard_Guardian.cmd',
    'SmartThings Sensor Dashboard.lnk',
    'SmartThings Sensor Dashboard Watchdog.lnk',
    'SmartThings Sensor Dashboard WatchdogFix.lnk'
)

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    }
} else {
    $script = Join-Path $project 'run_dashboard_hidden.vbs'
    $launch = @{
        Execute = Join-Path $env:SystemRoot 'System32\wscript.exe'
        Argument = '//B //NoLogo "{0}" startup' -f $script
        WorkingDirectory = $project
    }
    $options = @{
        AllowStartIfOnBatteries = $true
        DontStopIfGoingOnBatteries = $true
        ExecutionTimeLimit = [TimeSpan]::Zero
        MultipleInstances = 'IgnoreNew'
        RestartCount = 3
        RestartInterval = New-TimeSpan -Minutes 1
    }
    $registration = @{
        TaskName = $taskName
        Action = New-ScheduledTaskAction @launch
        Trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
        Principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        Settings = New-ScheduledTaskSettingsSet @options
        Description = 'Start Presence Sensor at Windows sign-in and open the dashboard when ready.'
    }
    Register-ScheduledTask @registration -Force | Out-Null
}

foreach ($entry in $legacyEntries) {
    $path = Join-Path $startup $entry
    if (Test-Path -LiteralPath $path -PathType Leaf) {
        Remove-Item -LiteralPath $path -Force
    }
}

if ($Uninstall) {
    Write-Host 'AutoStart removed.'
} else {
    Start-ScheduledTask -TaskName $taskName
    Write-Host 'AutoStart registered. The dashboard opens once the server is ready at Windows sign-in.'
    Write-Host 'Dashboard: http://127.0.0.1:8765'
}
