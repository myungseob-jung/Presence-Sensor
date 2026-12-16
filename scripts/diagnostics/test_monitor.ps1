$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\..\..\dashboard_monitor.ps1"
$previous = @{}
$slot2 = @{account=2; registered=$true; inventoryLoaded=$true; archiveStatus='active'}
$slot3 = @{account=3; registered=$true; inventoryLoaded=$true; archiveStatus='active'}
$status = @{inventoryLoaded=$true; archiveStatus='active'; additionalAccounts=@($slot2, $slot3)}
function Read-DashboardJson($uri) {
    if ($uri.EndsWith('/api/status')) { return $status }
    return @{ok=$true; lan=$true; appVersion='test'}
}
$rows = Get-MonitorRows $previous
Get-MonitorChanges $rows $previous | Out-Null
$saved = $status
$status = $null
$changes = @(Get-MonitorChanges (Get-MonitorRows $previous) $previous)
if ($changes.Count -ne 1 -or $changes[0] -notmatch '^\[UNKNOWN\]') { throw 'Status outage' }
$status = $saved
$slot2.registered = $false
$status.additionalAccounts = @($slot3, $slot2)
$changes = @(Get-MonitorChanges (Get-MonitorRows $previous) $previous)
if ($changes.Count -ne 1 -or $changes[0] -notmatch '^\[OFF\].*2') { throw 'Account transition' }
if (@(Get-MonitorChanges (Get-MonitorRows $previous) $previous).Count) { throw 'Duplicate event' }
'Monitor tests passed'
