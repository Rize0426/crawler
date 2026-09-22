# 验证 Redis 消息丢失后能够依据 PostgreSQL 重新扫描排队与过期任务。
param(
    [string]$ApiBase = "http://localhost:8000"
)

$ErrorActionPreference = "Stop"
docker compose exec -T redis redis-cli FLUSHDB | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Redis 清理演练失败" }
$response = Invoke-RestMethod -Method Post -Uri "$ApiBase/api/v1/maintenance/recover"
if ($response.message -notlike "*恢复扫描*") { throw "恢复扫描接口未接受请求" }
Write-Output "恢复扫描已触发，请在批次进度页核对 queued/running 商品"
