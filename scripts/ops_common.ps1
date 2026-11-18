# Shared preflight checks. Never print container environment values.
function Invoke-OpsDocker {
    param([Parameter(Mandatory = $true)][string[]]$Arguments)
    $output = & docker @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Docker operation failed ($($Arguments[0])); exit code $LASTEXITCODE"
    }
    return $output
}

function Get-OpsContext {
    $postgresId = (Invoke-OpsDocker -Arguments @('compose', 'ps', '-a', '-q', 'postgres') | Out-String).Trim()
    $apiId = (Invoke-OpsDocker -Arguments @('compose', 'ps', '-a', '-q', 'api') | Out-String).Trim()
    if (-not $postgresId -or -not $apiId) { throw 'Compose postgres/api containers must already exist' }
    $postgres = @(Invoke-OpsDocker -Arguments @('inspect', $postgresId) | ConvertFrom-Json)[0]
    $api = @(Invoke-OpsDocker -Arguments @('inspect', $apiId) | ConvertFrom-Json)[0]
    $pgEnv = @{}
    foreach ($entry in $postgres.Config.Env) {
        $pair = $entry.Split('=', 2)
        $pgEnv[$pair[0]] = $pair[1]
    }
    $apiEnv = @{}
    foreach ($entry in $api.Config.Env) {
        $pair = $entry.Split('=', 2)
        $apiEnv[$pair[0]] = $pair[1]
    }
    $dbUser = $pgEnv['POSTGRES_USER']
    if (-not $dbUser) { $dbUser = 'postgres' }
    $dbName = $pgEnv['POSTGRES_DB']
    if (-not $dbName) { $dbName = $dbUser }
    if ($dbName -in @('postgres', 'template0', 'template1')) {
        throw 'Refusing to operate on a PostgreSQL maintenance database'
    }
    try { $dbUrl = [Uri]$apiEnv['DATABASE_URL'] } catch { throw 'Cannot parse API DATABASE_URL' }
    $aliases = @('postgres', $postgres.Name.TrimStart('/'))
    foreach ($network in $postgres.NetworkSettings.Networks.PSObject.Properties.Value) {
        $aliases += @($network.Aliases)
    }
    if (-not $dbUrl -or $dbUrl.Host -notin $aliases -or
        [Uri]::UnescapeDataString($dbUrl.AbsolutePath.TrimStart('/')) -ne $dbName) {
        throw 'API uses an external/different database; use a database-specific backup procedure'
    }
    $storageRoot = $apiEnv['STORAGE_ROOT']
    if (-not $storageRoot) { throw 'API STORAGE_ROOT is not configured' }
    $mounts = @($api.Mounts | Where-Object { $_.Destination.TrimEnd('/') -eq $storageRoot.TrimEnd('/') })
    if ($mounts.Count -ne 1 -or $mounts[0].Type -ne 'volume' -or -not $mounts[0].Name) {
        throw 'Expected one named volume mounted at STORAGE_ROOT; refusing an ambiguous storage target'
    }
    $running = @(Invoke-OpsDocker -Arguments @('compose', 'ps', '--status', 'running', '--services'))
    $writers = @($running | Where-Object { $_ -in @('api', 'worker', 'image-worker', 'frontend') })
    return @{
        User = $dbUser; Database = $dbName; Volume = $mounts[0].Name
        Image = $postgres.Config.Image; Running = $writers
    }
}

function Stop-OpsWriters {
    param($Context)
    if ($Context.Running.Count) {
        Invoke-OpsDocker -Arguments (@('compose', 'stop', '--timeout', '120') + $Context.Running) | Out-Null
    }
}

function Start-OpsWriters {
    param($Context)
    if ($Context.Running.Count) {
        Invoke-OpsDocker -Arguments (@('compose', 'start') + $Context.Running) | Out-Null
    }
}

function Test-OpsBackup {
    param([string]$Directory)
    $manifest = Join-Path $Directory 'sha256.json'
    if (-not (Test-Path -LiteralPath $manifest -PathType Leaf)) { throw 'Missing sha256.json' }
    $entries = @(Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json)
    foreach ($name in @('crawler.dump', 'task_storage.tar.gz')) {
        $file = Join-Path $Directory $name
        $matching = @($entries | Where-Object {
            $_.File -eq $name -or ($_.Path -and ($_.Path -split '[/\\]')[-1] -eq $name)
        })
        if ($matching.Count -ne 1 -or -not (Test-Path -LiteralPath $file -PathType Leaf) -or
            $matching[0].Hash -notmatch '^[a-fA-F0-9]{64}$' -or
            (Get-FileHash -Algorithm SHA256 -LiteralPath $file).Hash -ne $matching[0].Hash) {
            throw "Backup checksum validation failed: $name"
        }
    }
}
