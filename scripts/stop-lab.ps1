param([ValidatePattern('^p1-ai-task-upgrade(?:-[a-z0-9]{1,24})?$')][string]$Project='p1-ai-task-upgrade')
$ErrorActionPreference='Stop'
foreach ($services in @('api,worker-a,worker-b,worker-c,worker-d','mock-model,redis,rabbitmq,mysql')) {
    $ids = foreach ($service in $services.Split(',')) {
        & docker ps -q --filter "label=com.docker.compose.project=$Project" --filter "label=com.docker.compose.service=$service"
        if ($LASTEXITCODE -ne 0) { throw 'Docker inventory failed.' }
    }
    if ($ids) {
        & docker stop --timeout 15 @ids
        if ($LASTEXITCODE -ne 0) { throw "Stopping $Project failed." }
    }
}
Write-Host "Stopped $Project containers. Named volumes and evidence retained."
