param(
    [switch]$SingleWorker,
    [switch]$InfrastructureOnly,
    [switch]$GenerateSecrets,
    [switch]$ReuseContainerCredentials,
    [switch]$SkipBuild,
    [ValidateSet(1,2,4)][int]$WorkerCount=2,
    [string]$Project = 'p1-ai-task-upgrade'
)
$ErrorActionPreference = 'Stop'
if ($Project -notmatch '^p1-ai-task-upgrade(?:-[a-z0-9]{1,24})?$') {
    throw 'Use the dedicated p1-ai-task-upgrade Compose project or a suffixed lab project.'
}
$root = Split-Path -Parent $PSScriptRoot
$variables = @('LAB_MYSQL_PASSWORD','LAB_MYSQL_ROOT_PASSWORD','LAB_RABBIT_PASSWORD','LAB_REDIS_PASSWORD','LAB_MODEL_API_KEY')
$existing = & docker ps -aq --filter "label=com.docker.compose.project=$Project"
if ($LASTEXITCODE -ne 0) { throw 'Docker Engine is unavailable.' }
$volumes = & docker volume ls -q --filter "label=com.docker.compose.project=$Project"
if ($LASTEXITCODE -ne 0) { throw 'Docker volume inventory failed.' }
foreach ($name in $variables) {
    if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($name, 'Process'))) {
        if ($ReuseContainerCredentials -and $existing) {
            $source = @{
                LAB_MYSQL_PASSWORD=@('mysql','MYSQL_PASSWORD')
                LAB_MYSQL_ROOT_PASSWORD=@('mysql','MYSQL_ROOT_PASSWORD')
                LAB_RABBIT_PASSWORD=@('rabbitmq','RABBITMQ_DEFAULT_PASS')
                LAB_REDIS_PASSWORD=@('redis','REDIS_PASSWORD')
                LAB_MODEL_API_KEY=@('mock-model','MOCK_API_KEY')
            }[$name]
            $container = & docker ps -aq --filter "label=com.docker.compose.project=$Project" --filter "label=com.docker.compose.service=$($source[0])"
            if ($LASTEXITCODE -ne 0 -or @($container).Count -ne 1 -or $container -cnotmatch '^[0-9a-f]{12,64}$') {
                throw "Cannot identify lab container for $name."
            }
            # Read Docker's UTF-8 stdout directly. Stderr remains separate.
            $query = [Diagnostics.ProcessStartInfo]::new()
            $query.FileName = (Get-Command docker.exe -CommandType Application).Source
            $query.Arguments = 'inspect --type container --format "{{range .Config.Env}}{{println .}}{{end}}" ' + $container
            $query.UseShellExecute = $false
            $query.CreateNoWindow = $true
            $query.RedirectStandardOutput = $true
            $query.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
            $inspection = [Diagnostics.Process]::Start($query)
            try {
                $settings = $inspection.StandardOutput.ReadToEnd()
                $inspection.WaitForExit()
                if ($inspection.ExitCode -ne 0) { throw "Could not inspect lab container for $name." }
            } finally { $inspection.Dispose() }
            $line = $settings -split '\r?\n' | Where-Object { $_.StartsWith($source[1] + '=') }
            if (!$line) { throw "Missing lab container setting $name." }
            [Environment]::SetEnvironmentVariable($name, $line.Substring($source[1].Length+1), 'Process')
        } elseif (!$GenerateSecrets -or $existing -or $volumes) {
            throw "Set $name in the active PowerShell process. Auto-generation is available for a fresh lab only."
        } else {
            $bytes = New-Object byte[] 24
            $random = [Security.Cryptography.RandomNumberGenerator]::Create()
            try { $random.GetBytes($bytes) } finally { $random.Dispose() }
            [Environment]::SetEnvironmentVariable($name, ([BitConverter]::ToString($bytes)).Replace('-', '').ToLowerInvariant(), 'Process')
        }
    }
}
$compose = @('compose', '-f', (Join-Path $root 'infra/lab-compose.yml'), '-p', $Project)
if ($SingleWorker) { $WorkerCount = 1 }
if ($WorkerCount -ge 2) { $compose += @('--profile', 'multi') }
if ($WorkerCount -eq 4) { $compose += @('--profile', 'scale4') }
if ($InfrastructureOnly) {
    & docker @compose up -d --wait --wait-timeout 180 mysql rabbitmq redis mock-model
    if ($LASTEXITCODE -ne 0) { throw 'Isolated lab infrastructure startup failed.' }
    return
}
if (!$SkipBuild) {
    Push-Location $root
    try { & mvn -B -DskipTests '-Dplatform.build.directory=target/upgrade/build' package }
    finally { Pop-Location }
    if ($LASTEXITCODE -ne 0) { throw 'Maven build failed.' }
}
if (!$env:LAB_JAR -and !(Test-Path (Join-Path $root 'target/upgrade/build/ai-task-platform-0.1.0-SNAPSHOT.jar'))) {
    throw 'Build the lab JAR first or set LAB_JAR.'
}
if ($existing -and $WorkerCount -lt 4) {
    $unused = @('worker-c','worker-d')
    if ($WorkerCount -eq 1) { $unused += 'worker-b' }
    foreach ($service in $unused) {
        $id = & docker ps -q --filter "label=com.docker.compose.project=$Project" --filter "label=com.docker.compose.service=$service"
        if ($LASTEXITCODE -ne 0) { throw 'Worker inventory failed.' }
        if ($id) {
            & docker stop --timeout 15 $id
            if ($LASTEXITCODE -ne 0) { throw "Could not stop lab $service." }
        }
    }
}
& docker @compose up -d --wait --wait-timeout 180
if ($LASTEXITCODE -ne 0) { throw 'Isolated lab startup failed.' }
$port = if ($env:LAB_API_PORT) { $env:LAB_API_PORT } else { 18081 }
$deadline = [DateTime]::UtcNow.AddSeconds(90)
do {
    try {
        if ((Invoke-RestMethod "http://127.0.0.1:$port/actuator/health" -TimeoutSec 3).status -eq 'UP') {
            Write-Host "Isolated lab available at http://127.0.0.1:$port/"
            return
        }
    } catch [Net.WebException] { }
    Start-Sleep -Milliseconds 500
} while ([DateTime]::UtcNow -lt $deadline)
throw 'Lab API health deadline exceeded.'
