# 验证 Redis 消息丢失后能够依据 PostgreSQL 重新扫描排队与过期任务。
param(
    [string]$ApiBase = "http://localhost:8000",
    [switch]$ConfirmQueueLoss
)

$ErrorActionPreference = "Stop"
if (-not $ConfirmQueueLoss) {
    throw 'This drill deletes the Redis database. Use -ConfirmQueueLoss only in an isolated test deployment.'
}
docker compose exec -T redis redis-cli FLUSHDB | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Redis 清理演练失败" }
$flushedAt = [DateTimeOffset]::UtcNow
$deadline = $flushedAt.AddSeconds(90)
do {
    Start-Sleep -Seconds 2
    $response = Invoke-RestMethod -Method Get -Uri "$ApiBase/ready"
    if ($response.recovery.last_success_at -and
        [DateTimeOffset]::Parse($response.recovery.last_success_at) -gt $flushedAt) {
        Write-Output 'Independent recovery scan completed after queue loss; verify queued/running jobs in the workspace.'
        return
    }
} while ([DateTimeOffset]::UtcNow -lt $deadline)
throw 'No successful automatic recovery scan within 90 seconds'
