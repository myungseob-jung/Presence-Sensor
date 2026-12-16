param([switch]$Once)

$ProgressPreference = 'SilentlyContinue'
function Read-DashboardJson($uri) {
    try {
        Invoke-RestMethod -UseBasicParsing -Uri $uri -TimeoutSec 2 -ErrorAction Stop
    } catch { return $null }
}

function Get-MonitorRows($previous) {
    $rows = [ordered]@{}
    $proxy = 'OFF'
    $address = 'Disabled'
    if (Test-Path -LiteralPath "$PSScriptRoot\.lan\enabled") {
        $proxy = 'DOWN'
        $address = 'Waiting for LAN configuration'
        $config = Get-Content -LiteralPath "$PSScriptRoot\.lan\presence.conf" -Raw -ErrorAction SilentlyContinue
        if ($config -match 'listen\s+([0-9.]+:\d+);') {
            $address = $Matches[1]
            $check = Read-DashboardJson "http://$address/api/health"
            if ($check.ok -and $check.lan) { $proxy = 'OK' }
        }
    }
    $rows.proxy = "[$proxy] NGINX Proxy    $address"
    $base = 'http://127.0.0.1:8765'
    $health = Read-DashboardJson "$base/api/health"
    if (!$health.ok -or !$health.appVersion) {
        $rows.web = "[DOWN] Web Server     $base"
        $rows.collectors = '[WAIT] CSV Collector  Server unavailable'
        return $rows
    }
    $rows.web = "[OK] Web Server     $base  v$($health.appVersion)"
    if ($health.demo) {
        $rows.collectors = '[OFF] CSV Collector  Demo mode'
        return $rows
    }
    $state = Read-DashboardJson "$base/api/status"
    if ($null -eq $state -or !$state.archiveStatus) {
        $rows.collectors = '[UNKNOWN] CSV Collector  상태 조회 실패'
        return $rows
    }
    $rows.account1 = Format-CollectorRow $state 1
    foreach ($slot in $state.additionalAccounts) {
        $key = "account$($slot.account)"
        if ($slot.registered) {
            $rows[$key] = Format-CollectorRow $slot $slot.account
        } elseif ($slot.registered -eq $false -and $previous.ContainsKey($key)) {
            $rows[$key] = "[OFF] CSV Collector  계정 $($slot.account) · 수집 중지"
        }
    }
    return $rows
}

function Get-MonitorChanges($rows, $previous) {
    # Missing account rows during a failed poll do not indicate logout.
    if (!$rows.Contains('collectors')) { $previous.Remove('collectors') }
    foreach ($key in $rows.Keys) {
        if ($previous[$key] -ne $rows[$key]) {
            $previous[$key] = $rows[$key]
            $rows[$key]
        }
    }
}

function Format-CollectorRow($state, $number) {
    $detail = $state.archiveStatus
    $code = if (!$detail) { 'UNKNOWN' }
        elseif ($detail -match '실패|재시도' -or $state.rawCsvPendingSyncDates.Count) { 'WARN' }
        elseif (!$state.inventoryLoaded -or $detail -match '대기|준비') { 'WAIT' }
        else { 'OK' }
    if ($state.rawCsvPendingSyncDates.Count) {
        $detail += " (sync pending: $($state.rawCsvPendingSyncDates.Count))"
    }
    "[$code] CSV Collector  계정 $number · $detail"
}

if ($MyInvocation.InvocationName -eq '.') { return }
$previous = @{}
if ($Once) { (Get-MonitorRows $previous).Values; return }
$created = $false
$mutex = [Threading.Mutex]::new($true, 'Local\PresenceSensorLiveMonitor8765', [ref]$created)
if (!$created) { $mutex.Dispose(); return }
try {
    $Host.UI.RawUI.WindowTitle = 'Presence Sensor - Live Monitor'
    $Host.UI.RawUI.BackgroundColor = 'Black'
    $colors = @{ OK='Green'; DOWN='Red'; WAIT='Yellow'; WARN='Yellow'; OFF='DarkGray'; UNKNOWN='Yellow' }
    $history = @()
    while ($true) {
        $rows = Get-MonitorRows $previous
        $time = Get-Date -Format 'HH:mm:ss'
        Clear-Host
        Write-Host " Presence Sensor - Live Monitor                     $time" -ForegroundColor White
        Write-Host ' Close this window anytime. The server keeps running.' -ForegroundColor Gray
        Write-Host ' ● 정상   ' -ForegroundColor Green -NoNewline
        Write-Host '● 대기/경고   ' -ForegroundColor Yellow -NoNewline
        Write-Host '● 장애   ' -ForegroundColor Red -NoNewline
        Write-Host '● 비활성' -ForegroundColor DarkGray
        Write-Host ('=' * 64) -ForegroundColor DarkGray
        foreach ($change in (Get-MonitorChanges $rows $previous)) {
            $history = @("$time  $change") + @($history | Select-Object -First 9)
        }
        foreach ($row in $rows.Values) {
            if ($row -match '^\[(\w+)\] (.*)$') {
                Write-Host (' ● [{0,-7}] {1}' -f $Matches[1], $Matches[2]) -ForegroundColor $colors[$Matches[1]]
            }
        }
        Write-Host "`n--- Live status log (newest first) ---" -ForegroundColor Cyan
        $history | ForEach-Object { Write-Host $_ -ForegroundColor Gray }
        Start-Sleep -Seconds 5
    }
} finally {
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
