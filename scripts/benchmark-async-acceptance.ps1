param(
    [string]$JavaHome = $env:P1_JAVA_HOME,
    [int]$RequestsPerRound = 80,
    [int]$WarmupPerRound = 8,
    [int]$Rounds = 3
)
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$expectedHead = '8f5ddf39c9a192037ec7150915543ef41fbe8ba5'
$expectedBranch = 'benchmark/async-acceptance-latency'
if ([string]::IsNullOrWhiteSpace($JavaHome)) { $JavaHome = $env:JAVA_HOME }
if ([string]::IsNullOrWhiteSpace($JavaHome)) { throw 'Set P1_JAVA_HOME or JAVA_HOME to an existing JDK 17, or pass -JavaHome' }
$java = Join-Path $JavaHome 'bin/java.exe'
if (!(Test-Path -LiteralPath $java)) { throw 'Existing JDK 17 required; no installation is performed' }
if ($RequestsPerRound -lt 8 -or $RequestsPerRound % 8 -ne 0 -or $WarmupPerRound -lt 8 -or $WarmupPerRound % 8 -ne 0 -or $Rounds -lt 3) { throw 'Counts must be multiples of 8, with at least 3 rounds' }
$saved = @{}
foreach ($name in @('JAVA_HOME','JAVA_TOOL_OPTIONS','JDK_JAVA_OPTIONS','_JAVA_OPTIONS')) {
    $saved[$name] = [Environment]::GetEnvironmentVariable($name,'Process')
}
Push-Location $root
try {
    $head = (& git rev-parse HEAD).Trim()
    $branch = (& git branch --show-current).Trim()
    if ($branch -ne $expectedBranch) { throw 'Benchmark branch mismatch' }
    & git merge-base --is-ancestor $expectedHead HEAD
    if ($LASTEXITCODE -ne 0) { throw 'Historical benchmark baseline must be an ancestor of HEAD' }
    $committedPaths = @(& git diff --name-only $expectedHead HEAD)
    if ($LASTEXITCODE -ne 0) { throw 'Cannot inspect changes since the historical baseline' }
    foreach ($file in $committedPaths) {
        if ($file -notmatch '^(benchmarks/async-acceptance-latency/|scripts/benchmark-async-acceptance\.ps1$|src/test/java/benchmark/acceptance/AsyncAcceptanceBenchmark\.java$)') {
            throw 'Only isolated benchmark additions may differ from the historical baseline'
        }
    }
    $trackedChanges = @(& git diff --name-only HEAD)
    if ($LASTEXITCODE -ne 0 -or $trackedChanges.Count -ne 0) { throw 'Existing tracked files must remain unchanged' }
    $env:JAVA_HOME = $JavaHome
    foreach ($name in @('JAVA_TOOL_OPTIONS','JDK_JAVA_OPTIONS','_JAVA_OPTIONS')) { [Environment]::SetEnvironmentVariable($name,$null,'Process') }
    $runId = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ') + '-' + [Guid]::NewGuid().ToString('N').Substring(0,8)
    $run = Join-Path $root ('target/async-acceptance-runs/' + $runId)
    $build = Join-Path $run 'build'
    New-Item -ItemType Directory -Path $run -Force | Out-Null
    $ErrorActionPreference = 'Continue'
    $version = (& $java -XshowSettings:properties -version 2>&1 | ForEach-Object {$_.ToString()} | Out-String)
    $versionCode = $LASTEXITCODE
    $mavenVersion = (& mvn -v 2>&1 | ForEach-Object {$_.ToString()} | Out-String)
    $ErrorActionPreference = 'Stop'
    if ($versionCode -ne 0) { throw 'Java runtime check failed' }
    if ($version -notmatch 'java.specification.version = 17') { throw 'Actual JDK 17 required' }
    $mavenVersion | Set-Content -LiteralPath (Join-Path $run 'maven-version.txt') -Encoding UTF8
    $sources = @('src/test/java/benchmark/acceptance/AsyncAcceptanceBenchmark.java','scripts/benchmark-async-acceptance.ps1','benchmarks/async-acceptance-latency/analyze.py')
    $hashes = @{}
    foreach ($file in $sources) { $hashes[$file] = (Get-FileHash -LiteralPath (Join-Path $root $file) -Algorithm SHA256).Hash }
    $metadata = [ordered]@{
        runId=$runId; gitHead=$head; baselineHead=$expectedHead; branch=$branch; timezone='Asia/Shanghai'; startedUtc=[DateTime]::UtcNow.ToString('o');
        java=$version.Trim(); sourceHashes=$hashes; workingTree=@(& git status --porcelain=v1);
        command=('powershell -NoProfile -ExecutionPolicy Bypass -File scripts/benchmark-async-acceptance.ps1 -JavaHome "'+$JavaHome+'" -RequestsPerRound '+$RequestsPerRound+' -WarmupPerRound '+$WarmupPerRound+' -Rounds '+$Rounds);
        mavenCommand=('mvn -o -B -ntp -Dplatform.build.directory="'+$build+'" verify');
        javaCommand=($java+' -Xms128m -Xmx256m -cp "<build>/test-classes;<build>/classes;<build>/runtime/*" benchmark.acceptance.AsyncAcceptanceBenchmark suite "'+$run+'" '+$RequestsPerRound+' '+$WarmupPerRound+' '+$Rounds)
    }
    $metadata | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $run 'run-metadata.json') -Encoding UTF8
    & python (Join-Path $root 'benchmarks/async-acceptance-latency/analyze.py') --capture-environment (Join-Path $run 'machine.json')
    if ($LASTEXITCODE -ne 0) { throw 'Machine capture failed' }
    Write-Output ('BENCHMARK_RUN=' + $run)
    Write-Output 'Building and running existing default tests with actual JDK 17 (offline Maven).'
    $ErrorActionPreference = 'Continue'
    & mvn -o -B -ntp "-Dplatform.build.directory=$build" verify *> (Join-Path $run 'verify.log')
    $buildCode = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    if ($buildCode -ne 0) { throw ('Maven verify failed; inspect ' + (Join-Path $run 'verify.log')) }
    $counts = [ordered]@{tests=0;failures=0;errors=0;skipped=0}
    foreach ($file in Get-ChildItem -LiteralPath (Join-Path $build 'surefire-reports') -Filter 'TEST-*.xml') {
        [xml]$xml = [IO.File]::ReadAllText($file.FullName)
        foreach ($field in @('tests','failures','errors','skipped')) { $counts[$field] += [int]$xml.testsuite.GetAttribute($field) }
    }
    $counts | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $run 'tests.json') -Encoding UTF8
    if ($counts.tests -lt 147 -or $counts.failures -ne 0 -or $counts.errors -ne 0 -or $counts.skipped -ne 0) { throw 'Existing default test gate failed' }
    $jar = Join-Path $build 'ai-task-platform-0.1.0-SNAPSHOT.jar'
    $runtime = Join-Path $build 'runtime'
    New-Item -ItemType Directory -Path $runtime -Force | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead($jar)
    try {
        foreach ($entry in $zip.Entries) {
            if ($entry.FullName -match '^BOOT-INF/lib/[^/]+\.jar$') {
                [IO.Compression.ZipFileExtensions]::ExtractToFile($entry,(Join-Path $runtime $entry.Name))
            }
        }
    } finally { $zip.Dispose() }
    $classpath = (Join-Path $build 'test-classes') + ';' + (Join-Path $build 'classes') + ';' + $runtime + '/*'
    $artifacts = @{}
    foreach ($file in @($jar,(Join-Path $build 'test-classes/benchmark/acceptance/AsyncAcceptanceBenchmark.class'))) {
        $artifacts[$file.Substring($run.Length+1)] = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash
    }
    $artifacts | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $run 'artifact-hashes.json') -Encoding UTF8
    Write-Output ('Default tests passed: ' + $counts.tests + '. Starting fixed-matrix local benchmark; progress is saved after every group.')
    $ErrorActionPreference = 'Continue'
    & $java -Xms128m -Xmx256m -cp $classpath benchmark.acceptance.AsyncAcceptanceBenchmark suite $run $RequestsPerRound $WarmupPerRound $Rounds *> (Join-Path $run 'driver.log')
    $suiteCode = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    & python (Join-Path $root 'benchmarks/async-acceptance-latency/analyze.py') $run
    $analysisCode = $LASTEXITCODE
    if ($suiteCode -ne 0 -or $analysisCode -ne 0) { throw ('Benchmark failed; raw evidence retained in ' + $run) }
    if (@(& git diff --name-only HEAD).Count -ne 0) { throw 'Tracked file mutation detected' }
    Write-Output ('COMPLETE: ' + $run)
} finally {
    Pop-Location
    foreach ($name in $saved.Keys) { [Environment]::SetEnvironmentVariable($name,$saved[$name],'Process') }
}
