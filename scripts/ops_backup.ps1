# 备份 PostgreSQL 业务真相和 task_storage 文件卷。
param(
    [string]$OutputRoot = ".\backups"
)

$ErrorActionPreference = "Stop"
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
New-Item -ItemType Directory -Force -Path $OutputRoot | Out-Null
$target = Join-Path (Resolve-Path -LiteralPath $OutputRoot).Path $stamp
New-Item -ItemType Directory -Force -Path $target | Out-Null

$databaseFile = Join-Path $target "crawler.dump"
docker compose exec -T postgres pg_dump -U crawler -d crawler -Fc -f /tmp/crawler.dump
if ($LASTEXITCODE -ne 0) { throw "PostgreSQL 备份失败" }
docker compose cp postgres:/tmp/crawler.dump $databaseFile
if ($LASTEXITCODE -ne 0) { throw "PostgreSQL 备份文件复制失败" }
docker compose exec -T postgres rm -f /tmp/crawler.dump

$absoluteTarget = (Resolve-Path -LiteralPath $target).Path
docker run --rm -v crawler_task_storage:/data:ro -v "${absoluteTarget}:/backup" postgres:16-alpine `
    tar -czf /backup/task_storage.tar.gz -C /data .
if ($LASTEXITCODE -ne 0) { throw "任务文件卷备份失败" }

Get-FileHash -Algorithm SHA256 -LiteralPath $databaseFile, (Join-Path $target "task_storage.tar.gz") |
    Select-Object Path, Hash | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $target "sha256.json") -Encoding utf8
Write-Output "备份完成: $absoluteTarget"
