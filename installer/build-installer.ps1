param(
    [switch]$Watch,
    [string]$CompilerPath
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$project = Split-Path -Parent $PSScriptRoot
$cache = Join-Path $project '.installer-cache'
$dist = Join-Path $project 'dist'
$installer = Join-Path $dist 'Presence-Sensor-Setup.exe'
$manifest = Join-Path $dist 'installer-manifest.json'
$watchLog = Join-Path $cache 'installer-watch.log'
$appFiles = @(
    'smartthings_sensor_dashboard.py', 'dashboard_launcher.ps1', 'dashboard_monitor.ps1',
    'presence-lan.ps1', 'presence-nginx.conf', 'lan-config.example.json',
    'run_dashboard.bat', 'run_dashboard_monitor.bat', 'open_dashboard.bat', 'run_demo.bat',
    'run_dashboard_server_only.bat', 'start_dashboard_server.bat',
    'autostart_dashboard.cmd', 'run_dashboard_hidden.vbs', 'dashboard_watchdog.vbs',
    'scripts\diagnostics\check_server.bat', 'scripts\diagnostics\diagnostic.bat',
    'scripts\diagnostics\VERIFY_VERSION.bat', 'scripts\startup\dashboard_guardian.bat',
    'scripts\startup\install_autostart.bat', 'scripts\startup\uninstall_autostart.bat',
    'scripts\startup\configure_autostart.ps1',
    'generate_report_ppt.ps1', 'README.md', 'AUTOSTART_README.txt',
    'RAW_CSV_SETUP.txt', 'raw_archive_config.example.json', 'requirements.txt'
)
$inputFiles = $appFiles + @(
    'installer\build-installer.ps1', 'installer\PresenceSensor.iss', 'installer\dependencies.json'
)
New-Item -Path $cache,$dist -ItemType Directory -Force | Out-Null
Add-Type -AssemblyName System.IO.Compression.FileSystem

function Get-TextHash([string]$Text) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Text))).Replace('-', '').ToLowerInvariant()
    } finally {
        $sha.Dispose()
    }
}

function Get-InputHash {
    $inputHashes = foreach ($relative in $inputFiles) {
        $hash = (Get-FileHash -LiteralPath (Join-Path $project $relative) -Algorithm SHA256).Hash
        "$relative $hash"
    }
    Get-TextHash ($inputHashes -join "`n")
}

function Get-PublishedInputHash {
    if ((Test-Path -LiteralPath $installer -PathType Leaf) -and (Test-Path -LiteralPath $manifest -PathType Leaf)) {
        try { (Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json).inputSha256 } catch { return }
    }
}

function Get-CachedDownload($Package, [string]$LocalCopy) {
    $path = Join-Path $cache $Package.file
    if ((Test-Path -LiteralPath $path -PathType Leaf) -and
        (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -eq $Package.sha256) {
        return $path
    }
    $temporary = "$path.download"
    try {
        if ($LocalCopy -and (Test-Path -LiteralPath $LocalCopy -PathType Leaf) -and
            (Get-FileHash -LiteralPath $LocalCopy -Algorithm SHA256).Hash -eq $Package.sha256) {
            Copy-Item -LiteralPath $LocalCopy -Destination $temporary -Force
        } else {
            Invoke-WebRequest -UseBasicParsing -Uri $Package.url -OutFile $temporary -TimeoutSec 120
        }
        if ((Get-FileHash -LiteralPath $temporary -Algorithm SHA256).Hash -ne $Package.sha256) {
            throw "SHA-256 verification failed for $($Package.file)"
        }
        Move-Item -LiteralPath $temporary -Destination $path -Force
        return $path
    } finally {
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Force }
    }
}

function Find-Compiler {
    $candidates = @($CompilerPath, $env:PRESENCE_SENSOR_ISCC, (Join-Path $cache 'inno-7.1.1\ISCC.exe'))
    foreach ($base in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, (Join-Path $env:LOCALAPPDATA 'Programs'))) {
        if ($base) {
            $candidates += Join-Path $base 'Inno Setup 7\ISCC.exe'
            $candidates += Join-Path $base 'Inno Setup 6\ISCC.exe'
        }
    }
    $command = Get-Command ISCC.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command) { $candidates += $command.Source }
    foreach ($path in $candidates) {
        if ($path -and (Test-Path -LiteralPath $path -PathType Leaf)) { return (Resolve-Path -LiteralPath $path).Path }
    }
    throw 'Install Inno Setup or pass the full path to ISCC.exe with -CompilerPath.'
}

function Invoke-InstallerBuild([string]$InputHash) {
    $lock = [IO.File]::Open((Join-Path $cache 'build.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    $stage = Join-Path $cache ('build-' + [Guid]::NewGuid().ToString('N'))
    try {
        if ($InputHash -eq (Get-PublishedInputHash)) { return $installer }
        $compiler = Find-Compiler
        $spec = Join-Path $PSScriptRoot 'PresenceSensor.iss'
        $deps = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'dependencies.json') -Raw | ConvertFrom-Json
        $requirements = (Get-Content -LiteralPath (Join-Path $project 'requirements.txt') -Raw).Trim()
        $tzdataMatch = [regex]::Match($requirements, '(?m)^tzdata==([\d.]+)\s*$')
        $holidaysMatch = [regex]::Match($requirements, '(?m)^holidays==([\d.]+)\s*$')
        $dateutilMatch = [regex]::Match($requirements, '(?m)^python-dateutil==([\w.-]+)\s*$')
        $sixMatch = [regex]::Match($requirements, '(?m)^six==([\d.]+)\s*$')
        if (-not $tzdataMatch.Success -or $deps.tzdata.file -notlike "tzdata-$($tzdataMatch.Groups[1].Value)-*") {
            throw 'Update the tzdata entry in installer\dependencies.json to match requirements.txt.'
        }
        if (-not $holidaysMatch.Success -or $deps.holidays.file -notlike "holidays-$($holidaysMatch.Groups[1].Value)-*") {
            throw 'Update the holidays entry in installer\dependencies.json to match requirements.txt.'
        }
        if (-not $dateutilMatch.Success -or $deps.pythonDateutil.file -notlike "python_dateutil-$($dateutilMatch.Groups[1].Value)-*") {
            throw 'Update the pythonDateutil entry in installer\dependencies.json to match requirements.txt.'
        }
        if (-not $sixMatch.Success -or $deps.six.file -notlike "six-$($sixMatch.Groups[1].Value)-*") {
            throw 'Update the six entry in installer\dependencies.json to match requirements.txt.'
        }
        $nginxZip = Get-CachedDownload $deps.nginx
        $pythonZip = Get-CachedDownload $deps.python
        $tzdataWheel = Get-CachedDownload $deps.tzdata
        $holidaysWheel = Get-CachedDownload $deps.holidays
        $dateutilWheel = Get-CachedDownload $deps.pythonDateutil
        $sixWheel = Get-CachedDownload $deps.six
        $knownArchive = Join-Path (Split-Path -Parent $project) "smartthings_program\$($deps.smartthings.file)"
        $cliZip = Get-CachedDownload $deps.smartthings $knownArchive
        $license = Get-CachedDownload $deps.smartthingsLicense

        $payload = Join-Path $stage 'payload'
        $output = Join-Path $stage 'output'
        $runtime = Join-Path $payload 'runtime'
        $sitePackages = Join-Path $runtime 'Lib\site-packages'
        New-Item -Path $payload,$output -ItemType Directory -Force | Out-Null
        foreach ($relative in $appFiles) {
            $source = Join-Path $project $relative
            $target = Join-Path $payload $relative
            New-Item -Path (Split-Path -Parent $target) -ItemType Directory -Force | Out-Null
            if ([IO.Path]::GetExtension($source) -in @('.bat','.cmd')) {
                $text = [IO.File]::ReadAllText($source)
                $text = [regex]::Replace($text, '\r?\n', "`r`n")
                [IO.File]::WriteAllText($target, $text, [Text.UTF8Encoding]::new($false))
            } else {
                Copy-Item -LiteralPath $source -Destination $target
            }
        }
        $nginxStage = Join-Path $stage 'proxy'
        [IO.Compression.ZipFile]::ExtractToDirectory($nginxZip, $nginxStage)
        $nginxRoot = Join-Path $nginxStage ([IO.Path]::GetFileNameWithoutExtension($deps.nginx.file))
        $proxy = New-Item -ItemType Directory -Path (Join-Path $payload 'nginx')
        Copy-Item -LiteralPath (Join-Path $nginxRoot 'nginx.exe') -Destination $proxy.FullName
        Copy-Item -LiteralPath (Join-Path $nginxRoot 'docs') -Destination $proxy.FullName -Recurse
        [IO.Compression.ZipFile]::ExtractToDirectory($pythonZip, $runtime)
        [IO.Compression.ZipFile]::ExtractToDirectory($tzdataWheel, $sitePackages)
        [IO.Compression.ZipFile]::ExtractToDirectory($holidaysWheel, $sitePackages)
        [IO.Compression.ZipFile]::ExtractToDirectory($dateutilWheel, $sitePackages)
        [IO.Compression.ZipFile]::ExtractToDirectory($sixWheel, $sitePackages)
        [IO.Compression.ZipFile]::ExtractToDirectory($cliZip, $payload)
        New-Item -Path (Join-Path $payload 'licenses') -ItemType Directory | Out-Null
        Copy-Item -LiteralPath $license -Destination (Join-Path $payload 'licenses\SmartThings-CLI-LICENSE.txt')
        $pathFile = Get-ChildItem -LiteralPath $runtime -Filter 'python*._pth' -File | Select-Object -First 1
        if (-not $pathFile) { throw 'The Python distribution is missing its import path file.' }
        [IO.File]::AppendAllText($pathFile.FullName, "`r`nLib\site-packages`r`n", [Text.Encoding]::ASCII)

        $app = Join-Path $payload 'smartthings_sensor_dashboard.py'
        $version = Select-String -LiteralPath $app -Pattern '^APP_VERSION\s*=\s*"([A-Za-z0-9._-]+)"\s*$'
        if (-not $version) { throw 'Could not read the dashboard version.' }
        $appVersion = $version.Matches[0].Groups[1].Value
        & (Join-Path $runtime 'python.exe') -B -c "import sys; import holidays; from zoneinfo import ZoneInfo; ZoneInfo('Asia/Seoul'); holidays.country_holidays('KR', years=[2026], observed=True); compile(open(sys.argv[1], 'rb').read(), sys.argv[1], 'exec')" $app
        if ($LASTEXITCODE -ne 0) { throw 'Bundled Python smoke test failed.' }
        $cliVersion = & (Join-Path $payload 'smartthings.exe') --version
        if ($LASTEXITCODE -ne 0) { throw 'Bundled SmartThings CLI smoke test failed.' }
        $compileLog = & $compiler '/Q' "/DDashboardVersion=$appVersion" "/DPayload=$payload" "/DBuildOutput=$output" $spec 2>&1
        if ($LASTEXITCODE -ne 0) { throw "Inno Setup compilation failed.`n$($compileLog -join "`n")" }

        $newInstaller = Join-Path $output 'Presence-Sensor-Setup.exe'
        $installerHash = (Get-FileHash -LiteralPath $newInstaller -Algorithm SHA256).Hash
        if ((Get-InputHash) -ne $InputHash) { throw 'Dashboard source changed during packaging. Rebuild with the current files.' }
        $newManifest = Join-Path $output 'installer-manifest.json'
        [ordered]@{
            version = $appVersion
            inputSha256 = $InputHash
            installerSha256 = $installerHash
            smartThingsCli = $cliVersion.Trim()
            builtAt = [DateTimeOffset]::Now.ToString('o')
        } | ConvertTo-Json | Set-Content -LiteralPath $newManifest -Encoding UTF8
        foreach ($file in @(@{New=$newInstaller;Current=$installer},@{New=$newManifest;Current=$manifest})) {
            for ($attempt = 0; ; $attempt++) {
                try {
                    if (Test-Path -LiteralPath $file.Current) {
                        $backup = $file.New + '.previous'
                        [IO.File]::Replace($file.New, $file.Current, $backup)
                    } else {
                        [IO.File]::Move($file.New, $file.Current)
                    }
                    break
                } catch {
                    $cause = $_.Exception.GetBaseException()
                    $win32Error = $cause.HResult -band 0xFFFF
                    # A newly built executable can be opened briefly by a Windows scanner.
                    if ($cause -isnot [IO.IOException] -or $win32Error -notin (32, 33) -or $attempt -ge 8) { throw }
                    Start-Sleep -Milliseconds 500
                }
            }
        }
        return $installer
    } finally {
        try {
            if (Test-Path -LiteralPath $stage) {
                $resolved = (Resolve-Path -LiteralPath $stage).Path
                $cachePath = (Resolve-Path -LiteralPath $cache).Path
                if ([IO.Path]::GetDirectoryName($resolved) -eq $cachePath -and
                    [IO.Path]::GetFileName($resolved) -match '^build-[0-9a-f]{32}$') {
                    Remove-Item -LiteralPath $resolved -Recurse -Force
                }
            }
        } finally {
            $lock.Dispose()
        }
    }
}

if (-not $Watch) {
    Invoke-InstallerBuild (Get-InputHash)
    exit 0
}

$watcher = [Threading.Mutex]::new($false, "Local\PresenceSensorInstaller-$(Get-TextHash $project)")
try {
    $ownsWatcher = $watcher.WaitOne(0)
} catch [Threading.AbandonedMutexException] {
    $ownsWatcher = $true
}
if (-not $ownsWatcher) { $watcher.Dispose(); exit 0 }
try {
    Add-Content -LiteralPath $watchLog -Value "[$(Get-Date -Format o)] Watch started."
    $observed = ''
    $attempted = ''
    $nextRetry = [DateTime]::MinValue
    while ($true) {
        try {
            $latest = Get-InputHash
            # Two matching checks avoid packaging files while an editor is still writing them.
            if ($latest -eq $observed -and $latest -ne (Get-PublishedInputHash) -and
                ($latest -ne $attempted -or [DateTime]::UtcNow -ge $nextRetry)) {
                $attempted = $latest
                $nextRetry = [DateTime]::UtcNow.AddMinutes(2)
                $path = Invoke-InstallerBuild $latest
                Add-Content -LiteralPath $watchLog -Value "[$(Get-Date -Format o)] Updated $path"
            }
            $observed = $latest
        } catch {
            Add-Content -LiteralPath $watchLog -Value "[$(Get-Date -Format o)] $($_.Exception.Message)"
        }
        Start-Sleep -Seconds 5
    }
} finally {
    $watcher.ReleaseMutex()
    $watcher.Dispose()
}
