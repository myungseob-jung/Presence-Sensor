param(
    [ValidateSet('Browser', 'Server', 'Background', 'Startup', 'Verify')]
    [string]$Mode = 'Browser',
    [ValidateRange(1, 65535)]
    [int]$Port = 8765,
    [switch]$Demo
)

$ErrorActionPreference = 'Stop'
$app = Join-Path $PSScriptRoot 'smartthings_sensor_dashboard.py'
$url = "http://127.0.0.1:$Port"
if ($Mode -eq 'Startup' -and !$Demo -and $Port -eq 8765) {
    try {
        Start-Process "$PSHOME\powershell.exe" -WindowStyle Normal -ArgumentList (
            '-NoLogo -NoProfile -ExecutionPolicy Bypass -File "{0}\dashboard_monitor.ps1"' -f $PSScriptRoot
        )
    } catch { Write-Warning $_.Exception.Message }
}

function Get-DashboardHealth {
    try {
        Invoke-RestMethod -Uri "$url/api/health" -TimeoutSec 1 -UseBasicParsing
    } catch {
        return $null
    }
}

function Find-DashboardPython {
    $candidates = @()
    if ($env:SMARTTHINGS_PYTHON) {
        $candidates += @{ Name = $env:SMARTTHINGS_PYTHON; Options = @() }
    }
    $candidates += @(
        @{ Name = (Join-Path $PSScriptRoot '.venv\Scripts\python.exe'); Options = @() },
        @{ Name = (Join-Path $PSScriptRoot 'runtime\python.exe'); Options = @() },
        @{ Name = 'py.exe'; Options = @('-3') },
        @{ Name = 'python.exe'; Options = @() },
        @{ Name = 'python3.exe'; Options = @() }
    )
    foreach ($candidate in $candidates) {
        $exe = Get-Command $candidate.Name -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if (-not $exe) {
            continue
        }
        $options = $candidate.Options
        try {
            & $exe.Source @options -B -c "import sys, sqlite3, holidays; assert sys.version_info >= (3, 9); from zoneinfo import ZoneInfo; ZoneInfo('Asia/Seoul')" 2>$null
            if ($LASTEXITCODE -eq 0) {
                return @{ Path = $exe.Source; Options = $options }
            }
        } catch {
            continue
        }
    }
    throw 'Python 3.9+ with sqlite3, holidays, and Asia/Seoul time zone data was not found. Check the bundled runtime or install requirements.txt in the project virtual environment.'
}

function Stop-PreviousDashboard($health) {
    # Confirm both the port owner and this installation's exact script path.
    $dashboardVersion = '^(?:\d+\.\d+\.\d+|1\.\d+\.\d+-FIX1-ReportExtra(?:-.*)?)$'
    if ($health.ok -ne $true -or $health.appVersion -notmatch $dashboardVersion) {
        throw "Port $Port belongs to another service."
    }
    $localListener = "^\s*TCP\s+(?:127\.0\.0\.1|0\.0\.0\.0):$Port\s+0\.0\.0\.0:0\s+\S+\s+(\d+)\s*$"
    $ownerIds = @(netstat.exe -ano -p tcp | ForEach-Object {
        if ($_ -match $localListener) { [int]$Matches[1] }
    } | Select-Object -Unique)
    if ($ownerIds.Count -ne 1) {
        throw "Could not confirm the owner of port $Port."
    }
    $ownerId = $ownerIds[0]
    $owner = Get-CimInstance Win32_Process -Filter "ProcessId = $ownerId"
    $appArgument = '(?:^|\s)"?' + [regex]::Escape($app) + '"?(?=\s|$)'
    if ($owner.Name -notmatch '^(python[\d.w]*|py)\.exe$' -or
        $owner.CommandLine -notmatch $appArgument) {
        throw "A dashboard from another installation or an unverified process is on port $Port. Close its server and retry."
    }
    $ownerIsDemo = $owner.CommandLine -match '(?:^|\s)--demo(?=\s|$)'
    if ($ownerIsDemo -ne [bool]$Demo) {
        throw "A dashboard with a different demo setting is on port $Port."
    }
    Stop-Process -Id $ownerId
    Wait-Process -Id $ownerId -Timeout 5 -ErrorAction SilentlyContinue
}

function Wait-Dashboard {
    param([System.Diagnostics.Process]$Process)
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    do {
        $health = Get-DashboardHealth
        if ($health -and $health.ok -eq $true -and $health.appVersion -eq $expected -and
            $health.sourceHash -eq $expectedHash -and [bool]$health.demo -eq [bool]$Demo) {
            return
        }
        if ($Process.HasExited) {
            break
        }
        Start-Sleep -Milliseconds 300
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Dashboard $expected did not answer at $url."
}

try {
    $version = Select-String -LiteralPath $app -Pattern '^APP_VERSION\s*=\s*"([^"]+)"\s*$'
    if (-not $version) {
        throw "Could not read APP_VERSION from $app."
    }
    $expected = $version.Matches[0].Groups[1].Value
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $scriptBytes = [IO.File]::ReadAllBytes($app)
        $configPath = Join-Path $PSScriptRoot 'raw_archive_config.json'
        $configBytes = if (Test-Path -LiteralPath $configPath -PathType Leaf) {
            [IO.File]::ReadAllBytes($configPath)
        } else {
            [byte[]]@()
        }
        $sourceBytes = [byte[]]::new($scriptBytes.Length + 1 + $configBytes.Length)
        [Array]::Copy($scriptBytes, 0, $sourceBytes, 0, $scriptBytes.Length)
        [Array]::Copy($configBytes, 0, $sourceBytes, $scriptBytes.Length + 1, $configBytes.Length)
        $expectedHash = [BitConverter]::ToString($sha.ComputeHash($sourceBytes)).Replace('-', '')
    } finally {
        $sha.Dispose()
    }
    $health = Get-DashboardHealth
    $isCurrent = $health -and $health.ok -eq $true -and $health.appVersion -eq $expected -and
        $health.sourceHash -eq $expectedHash

    if ($Mode -eq 'Verify') {
        Write-Host "Expected version: $expected"
        if ($health) {
            Write-Host "Running version:  $($health.appVersion)"
        }
        if (-not $isCurrent) {
            throw "The dashboard on disk is not running at $url. Start it with run_dashboard.bat."
        }
        exit 0
    }

    if ($isCurrent -and [bool]$health.demo -ne [bool]$Demo) {
        throw "A dashboard with a different demo setting is on port $Port."
    }
    if (-not $isCurrent) {
        $python = Find-DashboardPython
        if ($health) {
            Stop-PreviousDashboard $health
        }
        $serverOptions = @('--host', '127.0.0.1', '--port', "$Port", '--no-browser')
        if ($Demo) {
            $serverOptions += '--demo'
        }
        if ($Mode -eq 'Server') {
            $argsList = $python.Options + @('-B', $app) + $serverOptions
            & $python.Path @argsList
            exit $LASTEXITCODE
        }
        $argsList = $python.Options + @('-B', ('"' + $app + '"')) + $serverOptions
        $pythonExe = $python.Path
        if ($Mode -eq 'Startup') {
            $name = [IO.Path]::GetFileNameWithoutExtension($pythonExe)
            $windowlessPython = Join-Path (Split-Path -Parent $pythonExe) ($name + 'w.exe')
            if (Test-Path -LiteralPath $windowlessPython -PathType Leaf) {
                $pythonExe = $windowlessPython
            }
        }
        $process = Start-Process -FilePath $pythonExe -ArgumentList $argsList -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
        try {
            Wait-Dashboard -Process $process
        } catch {
            if ($Mode -eq 'Startup' -and -not $process.HasExited) {
                # A virtual environment launcher can own a separate Python process.
                taskkill.exe /PID $process.Id /T /F 2>&1 | Out-Null
            }
            throw
        }
    }
    Write-Host "Dashboard ready at $url ($expected)"
    if (!$Demo -and $Port -eq 8765 -and (Test-Path "$PSScriptRoot\.lan\enabled")) {
        try { & "$PSScriptRoot\presence-lan.ps1" }
        catch { Write-Warning "LAN proxy unavailable. $($_.Exception.Message)" }
    }
    if ($Mode -in @('Browser', 'Startup')) {
        Start-Process -FilePath $url
    }
    if ($Mode -eq 'Startup' -and $process) {
        # Keep the scheduled task active while its server is running.
        $process.WaitForExit()
        exit $process.ExitCode
    }
    exit 0
} catch {
    $message = $_.Exception.Message
    if ($Mode -eq 'Startup') {
        Add-Content -LiteralPath (Join-Path $PSScriptRoot 'dashboard_server.log') -Value "[$(Get-Date -Format o)] Startup failed. $message" -ErrorAction SilentlyContinue
    }
    Write-Host "ERROR: $message"
    exit 1
}
