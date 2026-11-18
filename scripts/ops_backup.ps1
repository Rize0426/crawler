# 备份 PostgreSQL 业务真相和 task_storage 文件卷。
param(
    [string]$OutputRoot = ".\backups"
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot 'ops_common.ps1')
$context = Get-OpsContext
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
New-Item -ItemType Directory -Force -Path $OutputRoot | Out-Null
$target = Join-Path (Resolve-Path -LiteralPath $OutputRoot).Path $stamp
New-Item -ItemType Directory -Path $target | Out-Null

$absoluteTarget = (Resolve-Path -LiteralPath $target).Path
$databaseFile = Join-Path $target "crawler.dump"
$remoteDump = "/tmp/crawler-backup-$([Guid]::NewGuid().ToString('N')).dump"
try {
    # Freeze every application writer across both the DB dump and file archive.
    Stop-OpsWriters $context
    Invoke-OpsDocker -Arguments @('compose', 'exec', '-T', 'postgres', 'pg_dump',
        '-U', $context.User, '-d', $context.Database, '-Fc', '-f', $remoteDump) | Out-Null
    Invoke-OpsDocker -Arguments @('compose', 'cp', "postgres:$remoteDump", $databaseFile) | Out-Null
    Invoke-OpsDocker -Arguments @('run', '--rm', '-v', "$($context.Volume):/data:ro",
        '-v', "${absoluteTarget}:/backup", $context.Image,
        'tar', '-czf', '/backup/task_storage.tar.gz', '-C', '/data', '.') | Out-Null
    Get-FileHash -Algorithm SHA256 -LiteralPath $databaseFile, (Join-Path $target "task_storage.tar.gz") |
        ForEach-Object { @{ File = [IO.Path]::GetFileName($_.Path); Hash = $_.Hash } } |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $target "sha256.json") -Encoding utf8
    Test-OpsBackup $absoluteTarget
} finally {
    try {
        Invoke-OpsDocker -Arguments @('compose', 'exec', '-T', 'postgres', 'rm', '-f', $remoteDump) | Out-Null
    } finally {
        Start-OpsWriters $context
    }
}
Write-Output "备份完成: $absoluteTarget"
