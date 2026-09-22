# 从同一备份目录恢复数据库和任务文件；必须显式确认，防止误覆盖生产数据。
param(
    [Parameter(Mandatory = $true)][string]$BackupDirectory,
    [switch]$ConfirmRestore
)

$ErrorActionPreference = "Stop"
if (-not $ConfirmRestore) { throw "恢复会覆盖现有数据，请增加 -ConfirmRestore 明确确认" }
$backup = (Resolve-Path -LiteralPath $BackupDirectory).Path
$databaseFile = Join-Path $backup "crawler.dump"
$storageFile = Join-Path $backup "task_storage.tar.gz"
if (-not (Test-Path -LiteralPath $databaseFile) -or -not (Test-Path -LiteralPath $storageFile)) {
    throw "备份目录缺少 crawler.dump 或 task_storage.tar.gz"
}

docker compose stop api worker frontend
docker compose exec -T postgres dropdb -U crawler --if-exists crawler
docker compose exec -T postgres createdb -U crawler crawler
docker compose cp $databaseFile postgres:/tmp/crawler.dump
if ($LASTEXITCODE -ne 0) { throw "PostgreSQL 备份文件复制失败" }
docker compose exec -T postgres pg_restore -U crawler -d crawler --clean --if-exists /tmp/crawler.dump
if ($LASTEXITCODE -ne 0) { throw "PostgreSQL 恢复失败" }
docker compose exec -T postgres rm -f /tmp/crawler.dump

docker run --rm -v crawler_task_storage:/data -v "${backup}:/backup:ro" postgres:16-alpine `
    sh -c "find /data -mindepth 1 -delete && tar -xzf /backup/task_storage.tar.gz -C /data"
if ($LASTEXITCODE -ne 0) { throw "任务文件卷恢复失败" }

docker compose up -d api worker frontend
Write-Output "恢复完成；请执行 API、产物下载和恢复队列验收"
