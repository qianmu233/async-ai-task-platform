param([ValidateSet('memory','lab')][string]$Mode='memory', [switch]$SkipBuild, [switch]$NoBrowser, [switch]$SkipFrontendBuild)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$app = 'async-task-console'
$frontPort = 5173
$front = "http://127.0.0.1:$frontPort"
$runtime = Join-Path $PSScriptRoot '.runtime'
$log = Join-Path $runtime ([Guid]::NewGuid().ToString('N'))
$selectedMode = $PSBoundParameters.ContainsKey('Mode')

function Read-Json($uri) {
    try { return Invoke-RestMethod -Uri $uri -TimeoutSec 3 } catch { return $null }
}

function Test-Page($uri, $marker) {
    try {
        $page = Invoke-WebRequest -Uri $uri -UseBasicParsing -TimeoutSec 3
        return $page.StatusCode -eq 200 -and $page.Content.Contains($marker)
    } catch { return $false }
}

function Assert-FreePort([int]$port, [string]$service) {
    $listeners = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    if ($listeners.Port -contains $port) {
        $owners = @(netstat.exe -ano -p TCP | Select-String ":$port\s+\S+\s+LISTENING\s+(\d+)" |
            ForEach-Object { $_.Matches[0].Groups[1].Value } | Sort-Object -Unique)
        $detail = if ($owners) { ' (PID: ' + ($owners -join ', ') + ')' } else { '' }
        throw "$service cannot use port $port${detail}: the existing listener did not identify as this service."
    }
}

function Assert-PreviewTarget($status, $backend) {
    if ($status -and $status.backend -ne $backend) {
        throw "Port $frontPort is already serving $app with backend $($status.backend). Requested $backend. Stop that project preview before switching the backend."
    }
}

function Start-LoggedProcess($executable, $workingDirectory, $arguments, $name) {
    $null = New-Item -ItemType Directory -Force -Path $log
    $process = Start-Process -FilePath $executable -WorkingDirectory $workingDirectory -ArgumentList $arguments `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $log "$name.log") `
        -RedirectStandardError (Join-Path $log "$name-error.log")
    [ordered]@{pid=$process.Id; executable=$executable; workingDirectory=$workingDirectory; arguments=$arguments;
        frontend=$front; backend=$backend; startedAt=(Get-Date -Format o)} |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $log "$name-start.json") -Encoding UTF8
    return $process
}

function Wait-Ready([scriptblock]$test, $process, [string]$name, [string]$kind) {
    $deadline = [DateTime]::UtcNow.AddSeconds(100)
    do {
        if ($process.HasExited) {
            $detail = if ($kind -eq 'frontend') {
                @(Get-Content -LiteralPath (Join-Path $log 'frontend-error.log') -Tail 8 -ErrorAction SilentlyContinue) -join "`n"
            } else { '' }
            throw "$name exited during startup (exit code $($process.ExitCode), PID $($process.Id)). Logs: $log`n$detail"
        }
        if (& $test) { return }
        Start-Sleep -Milliseconds 350
    } while ([DateTime]::UtcNow -lt $deadline)
    if (!$process.HasExited) { Stop-Process -InputObject $process }
    throw "$name readiness check timed out. Logs: $log"
}

function Test-Api($base) {
    $operations = Read-Json "$base/api/operations"
    return $null -ne $operations.tasks -and $operations.observedAt -and $operations.mode -eq $expected
}

function Test-Preview($backend) {
    $status = Read-Json "$front/__demo_status"
    return $status.app -eq $app -and $status.backend -eq $backend -and
        (Test-Page $front '<div id="root"></div>') -and (Test-Api $front)
}

function Test-CurrentBuild {
    if (!(Test-Path -LiteralPath 'dist/index.html' -PathType Leaf)) { return $false }
    $index = Get-Item -LiteralPath 'dist/index.html'
    $bundles = [regex]::Matches([IO.File]::ReadAllText($index.FullName), '(?:src|href)="/(assets/[^"]+)"')
    if (!$bundles.Count) { return $false }
    foreach ($asset in $bundles) {
        if (!(Test-Path -LiteralPath (Join-Path 'dist' $asset.Groups[1].Value) -PathType Leaf)) { return $false }
    }
    if ($SkipFrontendBuild) { return $true }
    $inputs = @(Get-Item -LiteralPath 'src','index.html','package.json','package-lock.json','vite.config.js')
    $inputs += @(Get-ChildItem -LiteralPath 'src' -Recurse)
    if (Test-Path -LiteralPath 'public') {
        $inputs += Get-Item -LiteralPath 'public'
        $inputs += @(Get-ChildItem -LiteralPath 'public' -Recurse)
    }
    $inputs += @('benchmarks/middleware/results/20261206-round2-summary.csv','benchmarks/middleware/results/20261206-round2-manifest.json','docs/round2-faults.md' |
        ForEach-Object { Get-Item -LiteralPath (Join-Path $root $_) })

    $inputs += @(Get-ChildItem -Path (Join-Path $root 'target/round2/evidence-*/runs/*-50k-*/drain.csv') -File -ErrorAction SilentlyContinue)
    return !($inputs | Where-Object LastWriteTimeUtc -gt $index.LastWriteTimeUtc | Select-Object -First 1)
}

# Serialize launchers on this desktop. Existing listeners are inspected before any build or spawn.
$mutex = [Threading.Mutex]::new($false, "Local\DemoFrontend$frontPort")
$acquired = $false
try {
    try { $acquired = $mutex.WaitOne([TimeSpan]::FromMinutes(7)) }
    catch [Threading.AbandonedMutexException] { $acquired = $true }
    if (!$acquired) { throw "Another launcher is still preparing $app." }

    $previewState = Read-Json "$front/__demo_status"
    if ($previewState.app -ne $app) {
        Assert-FreePort $frontPort 'Frontend'
        $previewState = $null
    }
    $labPort = if ($env:LAB_API_PORT) { [int]$env:LAB_API_PORT } else { 18081 }
    if (!$selectedMode -and $previewState.backend -eq "http://127.0.0.1:$labPort") { $Mode = 'lab' }
    $port = if ($Mode -eq 'lab') { $labPort } else { 18080 }
    $expected = if ($Mode -eq 'lab') { 'rabbit' } else { 'local' }
    $backend = "http://127.0.0.1:$port"
    Assert-PreviewTarget $previewState $backend
    if (!(Test-Api $backend)) {
        Assert-FreePort $port 'Async task API'
        if ($Mode -eq 'lab') {
            $containers = @(& docker ps -aq --filter 'label=com.docker.compose.project=p1-ai-task-upgrade')
            if ($LASTEXITCODE -ne 0) { throw 'Docker Engine unavailable' }
            & (Join-Path $root 'scripts/start-lab.ps1') -SkipBuild:$SkipBuild -ReuseContainerCredentials:([bool]$containers.Count) -GenerateSecrets:(!$containers.Count)
        } else {
            & (Join-Path $root 'scripts/start-demo.ps1') -Port $port -SkipBuild:$SkipBuild
        }
        if (!(Test-Api $backend)) { throw 'Async task API readiness check failed' }
    }
    Write-Host "Async task API ready at $backend (mode: $Mode)"

    $node = (Get-Command node.exe -ErrorAction Stop).Source
    $vite = Join-Path $PSScriptRoot 'node_modules/vite/bin/vite.js'
    Push-Location $PSScriptRoot
    try {
        if (!(Test-Path -LiteralPath $vite)) {
            $npm = (Get-Command npm.cmd -ErrorAction Stop).Source
            & $npm ci --no-audit --no-fund --ignore-scripts
            if ($LASTEXITCODE -ne 0) { throw 'Frontend dependency installation failed' }
        }
        if (Test-CurrentBuild) {
            Write-Host 'Reusing frontend build.'
        } else {
            & $node $vite build --configLoader native
            if ($LASTEXITCODE -ne 0) { throw 'Frontend build failed' }
        }
    } finally { Pop-Location }

    if ($previewState) {
        if (!(Test-Preview $backend)) { throw "The existing preview at $front failed its backend readiness check." }
        Write-Host "Reusing frontend preview at $front"
    } else {
        $env:DEMO_BACKEND_URL = $backend
        $arguments = '"' + $vite + '" preview --configLoader native'
        $preview = Start-LoggedProcess $node $PSScriptRoot $arguments 'frontend'
        Wait-Ready { Test-Preview $backend } $preview 'Frontend' 'frontend'
    }
    Write-Host "Frontend ready at $front"
    if (!$NoBrowser) { Start-Process $front }
} finally {
    if ($acquired) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
