param(
    [ValidateSet('Start','Stop','Firewall','RemoveFirewall')]
    [string]$Action = 'Start',
    [string]$Nginx = 'D:\Agent\JMS_Stock_Valuation_V1.5_FW_Fix\nginx\nginx.exe'
)
$ErrorActionPreference = 'Stop'
$rule = 'PresenceSensor-LAN-28474'
if ($Action -eq 'RemoveFirewall') {
    Remove-NetFirewallRule -Name $rule
    return
}
$Nginx = (Resolve-Path -LiteralPath $Nginx).Path
if ($Action -eq 'Firewall') {
    if (!(Get-NetFirewallRule -Name $rule -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -Name $rule -DisplayName $rule -Direction Inbound -Action Allow -Program $Nginx -Protocol TCP -LocalPort 28474 -LocalAddress 192.168.2.164 -RemoteAddress 192.168.2.0/24 -InterfaceAlias '이더넷' -Profile Any
    }
    return
}
$base = Join-Path $PSScriptRoot '.lan'
New-Item -ItemType Directory -Force -Path "$base\logs","$base\temp" | Out-Null
Push-Location $base
try {
    if ($Action -eq 'Stop') {
        & $Nginx -c presence.conf -s quit
        if ($LASTEXITCODE) { throw 'Could not stop Presence Sensor proxy.' }
        return
    }
    Copy-Item -LiteralPath "$PSScriptRoot\presence-nginx.conf" -Destination presence.conf
    & $Nginx -t -c presence.conf
    if ($LASTEXITCODE) { throw 'Invalid proxy configuration.' }
    if (Test-Path logs\nginx.pid) {
        $master = Get-Process -Id ([int](Get-Content logs\nginx.pid)) -ErrorAction SilentlyContinue
    }
    if ($master -and $master.Path -eq $Nginx) {
        & $Nginx -c presence.conf -s reload
        if ($LASTEXITCODE) { throw 'Could not reload Presence Sensor proxy.' }
    } else {
        Start-Process -FilePath $Nginx -WorkingDirectory $base -ArgumentList '-c presence.conf' -WindowStyle Hidden
    }
    Start-Sleep -Milliseconds 800
    $health = Invoke-RestMethod -UseBasicParsing -Uri 'http://192.168.2.164:28474/api/health' -TimeoutSec 5
    if (!$health.lan) { throw 'Unexpected LAN response.' }
    Write-Host 'Presence Sensor LAN http://192.168.2.164:28474/'
} finally {
    Pop-Location
}
