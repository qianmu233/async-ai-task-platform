param([int]$Port=18080, [string]$JavaHome=$env:JAVA_HOME, [switch]$SkipBuild, [string]$JarPath)
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
if (!$JavaHome) {
    $javaPath = (Get-Command java.exe -CommandType Application -ErrorAction Stop).Source
    $JavaHome = Split-Path -Parent (Split-Path -Parent $javaPath)
}
$jar=if($JarPath){(Resolve-Path -LiteralPath $JarPath).Path}else{Join-Path $root 'target/upgrade/demo/ai-task-platform-0.1.0-SNAPSHOT.jar'}
if($JarPath -and !$SkipBuild){throw 'Use -SkipBuild with an explicitly selected prebuilt JAR.'}
if (!$SkipBuild) {
    Push-Location $root
    try { & mvn -B -DskipTests '-Dplatform.build.directory=target/upgrade/demo' package }
    finally { Pop-Location }
    if ($LASTEXITCODE -ne 0) { throw 'Demo Maven build failed.' }
}
& (Join-Path $PSScriptRoot 'start-platform.ps1') -JavaHome $JavaHome -JarPath $jar -Port $Port -Mode memory -Instance dashboard
Write-Host "Dashboard available at http://127.0.0.1:$Port/"
