# 从同一备份目录恢复数据库和任务文件；必须显式确认，防止误覆盖生产数据。
param(
    [Parameter(Mandatory = $true)][string]$BackupDirectory,
    [switch]$ConfirmRestore
)

$ErrorActionPreference = "Stop"
if (-not $ConfirmRestore) { throw "恢复会覆盖现有数据，请增加 -ConfirmRestore 明确确认" }
. (Join-Path $PSScriptRoot 'ops_common.ps1')
$backup = (Resolve-Path -LiteralPath $BackupDirectory).Path
$databaseFile = Join-Path $backup "crawler.dump"
$storageFile = Join-Path $backup "task_storage.tar.gz"
if (-not (Test-Path -LiteralPath $databaseFile) -or -not (Test-Path -LiteralPath $storageFile)) {
    throw "备份目录缺少 crawler.dump 或 task_storage.tar.gz"
}

Test-OpsBackup $backup
$context = Get-OpsContext
$remoteDump = "/tmp/crawler-restore-$([Guid]::NewGuid().ToString('N')).dump"
$mutationStarted = $false
$restored = $false
$stoppingAttempted = $false
try {
    # Parse both archives before stopping services or modifying business data.
    Invoke-OpsDocker -Arguments @('compose', 'cp', $databaseFile, "postgres:$remoteDump") | Out-Null
    Invoke-OpsDocker -Arguments @('compose', 'exec', '-T', 'postgres', 'pg_restore', '--list', $remoteDump) | Out-Null
    Invoke-OpsDocker -Arguments @('run', '--rm', '-v', "${backup}:/backup:ro", $context.Image,
        'tar', '-tzf', '/backup/task_storage.tar.gz') | Out-Null
    $stoppingAttempted = $true
    Stop-OpsWriters $context
    $mutationStarted = $true
    Invoke-OpsDocker -Arguments @('compose', 'exec', '-T', 'postgres', 'dropdb',
        '-U', $context.User, '--if-exists', '--', $context.Database) | Out-Null
    Invoke-OpsDocker -Arguments @('compose', 'exec', '-T', 'postgres', 'createdb',
        '-U', $context.User, '--', $context.Database) | Out-Null
    Invoke-OpsDocker -Arguments @('compose', 'exec', '-T', 'postgres', 'pg_restore',
        '-U', $context.User, '-d', $context.Database, '--exit-on-error', '--single-transaction', $remoteDump) | Out-Null
    Invoke-OpsDocker -Arguments @('run', '--rm', '-v', "$($context.Volume):/data",
        '-v', "${backup}:/backup:ro", $context.Image,
        'sh', '-c', 'find /data -mindepth 1 -delete && tar -xzf /backup/task_storage.tar.gz -C /data') | Out-Null
    $restored = $true
} finally {
    try {
        Invoke-OpsDocker -Arguments @('compose', 'exec', '-T', 'postgres', 'rm', '-f', $remoteDump) | Out-Null
    } finally {
        if ($stoppingAttempted -and ($restored -or -not $mutationStarted)) {
            Start-OpsWriters $context
        } elseif ($mutationStarted) {
            Write-Warning 'Restore failed after mutation; application services remain stopped. Repair or restore again before starting them.'
        }
    }
}
Write-Output "恢复完成；请执行 API、产物下载和恢复队列验收"
