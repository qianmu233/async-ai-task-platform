param(
    [Parameter(Mandatory)][ValidateSet('A','B','C')][string]$Variant,
    [Parameter(Mandatory)][string]$Jar,
    [ValidateSet('Core','Extended','Remaining','Stability','HighLoad','Topology')][string]$Suite='Core'
)
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
Push-Location $root
$project='p1-ai-task-upgrade-round2'+$Variant.ToLowerInvariant()
if ($Suite -notin @('Core','Extended')) { $project += '2' }
$env:LAB_API_PORT='19081'
$env:LAB_WORKER_A_PORT='19082'
$env:LAB_WORKER_B_PORT='19083'
$env:LAB_WORKER_C_PORT='19086'
$env:LAB_WORKER_D_PORT='19087'
$env:LAB_MOCK_PORT='19085'
$env:LAB_RABBIT_MANAGEMENT_PORT='19673'
$env:LAB_JAR=(Resolve-Path -LiteralPath $Jar).Path
$env:LAB_MODEL_BASE_URL=$null
$env:LAB_MODEL_NAME=$null
$env:LAB_PROVIDER_API_KEY=$null
$env:LAB_MODEL_HTTP='true'
$env:LAB_MODEL_MAX_OUTPUT_TOKENS='0'
$env:LAB_MODEL_DEEPSEEK_NON_THINKING='false'
$env:LAB_MODEL_TIMEOUT_MS='2500'
$env:LAB_EXECUTION_TIMEOUT_MS='20000'
$env:LAB_MOCK_DELAY_MS='20'
$env:LAB_MOCK_JITTER_MS='30'
$env:LAB_MOCK_ERROR_PCT='0'
$env:LAB_RATE_MAX='100000'
$env:LAB_RATE_ENABLED='true'
$env:LAB_LISTENER_PREFETCH='1'
$env:LAB_LISTENER_CONCURRENCY='4'
$env:LAB_DB_POOL_SIZE='12'
$env:LAB_WORKER_DB_POOL_SIZE='12'
$env:LAB_WORKER_CPUS='0'
$env:LAB_WORKER_XMS='96m'
$env:LAB_WORKER_XMX='256m'
$env:LAB_WORKER_JVM_CPUS='4'
$env:LAB_WORKER_CONTAINER_MEMORY='640m'
$env:LAB_OUTBOX_WINDOW=if($Variant -eq 'A'){'1'}else{'16'}
$evidence='target/round2/evidence-'+$Variant.ToLowerInvariant()
$capture=@('--project',$project,'--api','http://127.0.0.1:19081','--mock','http://127.0.0.1:19085',
           '--worker-a','http://127.0.0.1:19082','--worker-b','http://127.0.0.1:19083','--output',"$evidence/runs",'--phase-evidence')
$failedRuns=[System.Collections.Generic.List[string]]::new()

function Wait-Drained([int]$Workers) {
    $expected=$Workers*[int]$env:LAB_LISTENER_CONCURRENCY
    $deadline=[DateTime]::UtcNow.AddSeconds(75)
    do {
        try {
            $ops=Invoke-RestMethod 'http://127.0.0.1:19081/api/operations' -TimeoutSec 4
            if($ops.rabbit.consumers -eq $expected -and $ops.rabbit.ready -eq 0 -and $ops.tasks.running -eq 0 -and
               $ops.outbox.pending -eq 0 -and $ops.outbox.retry -eq 0 -and $ops.outbox.dispatching -eq 0) { return }
        } catch [Net.WebException] { }
        Start-Sleep -Seconds 1
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Expected $expected consumers and a drained work queue."
}

function Start-Variant([int]$Workers) {
    & (Join-Path $PSScriptRoot 'start-lab.ps1') -Project $project -WorkerCount $Workers -GenerateSecrets -ReuseContainerCredentials -SkipBuild
    Wait-Drained $Workers
}

function Load-Variant([string]$Label,[string[]]$Plan) {
    $includeExtra=if($script:workerCount -eq 4){@('--worker-c','http://127.0.0.1:19086','--worker-d','http://127.0.0.1:19087')}else{@()}
    & python benchmarks/middleware/load.py @capture @includeExtra --label ($Variant.ToLowerInvariant()+'-'+$Label) @Plan
    if($LASTEXITCODE -ne 0){
        $failedRuns.Add($Label)
        Write-Warning "Load test failed for $Variant/$Label. Preserving evidence and checking backlog before the next run."
        Wait-Drained $script:workerCount
    }
}

try {
    New-Item -ItemType Directory -Path $evidence -Force | Out-Null
    $metadataFile = if ($Suite -in @('Core','Extended')) { 'variant' } else { $Suite.ToLowerInvariant() }
    @{variant=$Variant; suite=$Suite; project=$project; jarSha256=(Get-FileHash -LiteralPath $Jar -Algorithm SHA256).Hash;
      startedUtc=[DateTime]::UtcNow.ToString('o'); totalConsumers=8; mockDelayMs=@(20,50);
      mysqlPoolPerProcess=12; outboxWindow=[int]$env:LAB_OUTBOX_WINDOW} |
        ConvertTo-Json | Set-Content -LiteralPath "$evidence/$metadataFile.json" -Encoding UTF8
    $script:workerCount=2
    Start-Variant $script:workerCount
    if($Suite -in @('Core','Extended')){
        Load-Variant 'warmup' @('--requests','200','--concurrency','10')
        foreach($index in 1..3) { Load-Variant "short-r$index" @('--requests','1000','--concurrency','100') }
        Load-Variant '10k' @('--requests','10000','--concurrency','100','--metrics-interval','5')
        Load-Variant '50k' @('--requests','50000','--concurrency','100','--rate','65','--metrics-interval','15','--drain-timeout','900')
    }
    if($Suite -in @('Extended','Remaining','Stability')){
        Load-Variant 'stability-fresh-http' @('--concurrency','50','--rate','8','--duration-seconds','1800','--metrics-interval','15','--close-connections')
    }
    if($Suite -in @('Extended','Remaining','HighLoad')){
        foreach($n in @(200,500)){ Load-Variant "burst-c$n" @('--requests','1000','--concurrency',"$n") }
        foreach($pace in @(90,120)){ Load-Variant "paced-$pace" @('--requests','1800','--concurrency','100','--rate',"$pace") }
    }
    if($Suite -in @('Extended','Remaining','Topology')){
        foreach($style in @('equal','scale')){
            foreach($size in @(1,2,4)){
                $script:workerCount=$size
                if($style -eq 'equal'){
                    $env:LAB_LISTENER_CONCURRENCY=[string](8/$size)
                    $env:LAB_WORKER_DB_POOL_SIZE=[string](24/$size)
                    $env:LAB_WORKER_CPUS=[string](4/$size)
                    $env:LAB_WORKER_JVM_CPUS=$env:LAB_WORKER_CPUS
                    $env:LAB_WORKER_XMS=([string](128/$size))+'m'
                    $env:LAB_WORKER_XMX=([string](512/$size))+'m'
                    $env:LAB_WORKER_CONTAINER_MEMORY=([string](1536/$size))+'m'
                } else {
                    $env:LAB_LISTENER_CONCURRENCY='4'
                    $env:LAB_WORKER_DB_POOL_SIZE='12'
                    $env:LAB_WORKER_CPUS='2'
                    $env:LAB_WORKER_JVM_CPUS='2'
                    $env:LAB_WORKER_XMS='96m'
                    $env:LAB_WORKER_XMX='256m'
                    $env:LAB_WORKER_CONTAINER_MEMORY='640m'
                }
                $layout = @{style=$style; workerCount=$size; listenersPerWorker=[int]$env:LAB_LISTENER_CONCURRENCY;
                    workerHikariPool=[int]$env:LAB_WORKER_DB_POOL_SIZE; workerCpus=[double]$env:LAB_WORKER_CPUS;
                    workerJvmCpus=[int]$env:LAB_WORKER_JVM_CPUS; workerHeapMax=$env:LAB_WORKER_XMX;
                    workerContainerMemory=$env:LAB_WORKER_CONTAINER_MEMORY}
                $layout | ConvertTo-Json | Set-Content -LiteralPath "$evidence/layout-$style-w$size.json" -Encoding UTF8
                Start-Variant $size
                Load-Variant "$style-w$size-warm" @('--requests','100','--concurrency','10')
                foreach($round in 1..3){
                    Load-Variant "$style-w$size-r$round" @('--requests','1000','--concurrency','100')
                }
            }
        }
    }
    if($failedRuns.Count){throw "Failed $Variant/$Suite runs: $($failedRuns -join ', ')"}
    Write-Output "Verified $Variant $Suite"
} finally {
    & (Join-Path $PSScriptRoot 'stop-lab.ps1') -Project $project
    Pop-Location
}
