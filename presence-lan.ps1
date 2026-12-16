param(
    [ValidateSet('Start','Stop','Test','Firewall','RemoveFirewall')]
    [string]$Action = 'Start',
    [string]$Nginx
)
$ErrorActionPreference = 'Stop'
$base = Join-Path $PSScriptRoot '.lan'
$rule = 'PresenceSensor-LAN-28474' # Keep the original rule identity across port changes.
if ($Action -eq 'RemoveFirewall') {
    Remove-NetFirewallRule -Name $rule
    return
}
$config = Get-Content -LiteralPath "$base\config.json" -Raw -Encoding UTF8 | ConvertFrom-Json
if (!$Nginx) { $Nginx = $config.nginxPath }
if (![IO.Path]::IsPathRooted($Nginx)) { $Nginx = Join-Path $PSScriptRoot $Nginx }
$Nginx = (Resolve-Path -LiteralPath $Nginx).Path
$ip = [string]$config.serverIp
$port = [int]$config.webPort
$network = [string]$config.allowedNetwork
$adapter = [string]$config.interfaceAlias
function Test-PrivateIPv4([string]$Address) {
    if ($Address -notmatch '^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)') { return $false }
    try { return ([IPAddress]$Address).ToString() -ceq $Address } catch { return $false }
}
$parts = $network.Split('/')
if (!(Test-PrivateIPv4 $ip) -or $port -lt 1024 -or $port -gt 65535 -or $port -eq 8765 -or
    !$adapter -or [WildcardPattern]::ContainsWildcardCharacters($adapter) -or
    $parts.Count -ne 2 -or !(Test-PrivateIPv4 $parts[0]) -or $parts[1] -notmatch '^(1[6-9]|2[0-9]|3[0-2])$') {
    throw 'Check private IPv4 address, adapter, web port and /16 to /32 LAN range in .lan/config.json.'
}
$addresses = @($network)
foreach ($client in $config.allowedClients) {
    if ($client -isnot [string] -or !(Test-PrivateIPv4 $client)) {
        throw 'allowedClients must contain individual private IPv4 addresses.'
    }
    if ($client -notin $addresses) { $addresses += $client }
}
if ($Action -eq 'Firewall') {
    $scope = @{
        Name=$rule; Direction='Inbound'; Action='Allow'; Program=$Nginx; Protocol='TCP'
        LocalPort=$port; LocalAddress=$ip; RemoteAddress=$addresses; InterfaceAlias=$adapter; Profile='Any'
    }
    if (Get-NetFirewallRule -Name $rule -ErrorAction SilentlyContinue) {
        Set-NetFirewallRule @scope -Enabled True
    } else {
        New-NetFirewallRule @scope -DisplayName $rule
    }
    return
}
New-Item -ItemType Directory -Force -Path "$base\logs","$base\temp" | Out-Null
Push-Location $base
try {
    $master = $null
    if (Test-Path logs\nginx.pid) {
        $master = Get-Process -Id ([int](Get-Content logs\nginx.pid)) -ErrorAction SilentlyContinue
    }
    if ($Action -eq 'Stop') {
        if (!$master) { return }
        if ($master.Path -ne $Nginx) { throw 'Running proxy path differs from nginxPath.' }
        & $Nginx -c presence.conf -s quit
        if ($LASTEXITCODE) { throw 'Could not stop Presence Sensor proxy.' }
        return
    }
    $template = Get-Content -LiteralPath "$PSScriptRoot\presence-nginx.conf" -Raw -Encoding UTF8
    $allowRules = $addresses -join ";`r`n        allow "
    $rendered = $template.Replace('__IP__',$ip).Replace('__PORT__',"$port").Replace('__NETWORK__',$allowRules)
    $candidate = "check-$PID.conf"
    try {
        [IO.File]::WriteAllText((Join-Path $base $candidate),$rendered,[Text.UTF8Encoding]::new($false))
        & $Nginx -t -c $candidate
        if ($LASTEXITCODE) { throw 'Invalid proxy configuration.' }
        if ($Action -eq 'Test') { return }
        if ($master -and $master.Path -ne $Nginx) { throw 'Stop the previous proxy before changing nginxPath.' }
        Copy-Item -LiteralPath $candidate -Destination presence.conf
    } finally {
        if (Test-Path -LiteralPath $candidate) { Remove-Item -LiteralPath $candidate }
    }
    if ($master) {
        & $Nginx -c presence.conf -s reload
        if ($LASTEXITCODE) { throw 'Could not reload Presence Sensor proxy.' }
    } else {
        Start-Process -FilePath $Nginx -WorkingDirectory $base -ArgumentList '-c presence.conf' -WindowStyle Hidden
    }
    Start-Sleep -Milliseconds 800
    $url = "http://${ip}:$port"
    $health = Invoke-RestMethod -UseBasicParsing -Uri "$url/api/health" -TimeoutSec 5
    if (!$health.lan) { throw 'Unexpected LAN response.' }
    Write-Host "Presence Sensor LAN $url/"
} finally {
    Pop-Location
}
