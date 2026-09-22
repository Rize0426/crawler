$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$envPath = Join-Path $root '.env'

function Get-EnvMap {
    param([string]$Path)
    $map = @{}
    if (-not (Test-Path $Path)) { return $map }

    Get-Content $Path | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith('#') -or $line -notmatch '=') { return }
        $parts = $line.Split('=', 2)
        $key = $parts[0].Trim()
        $value = $parts[1].Trim().Trim('"').Trim("'")
        $map[$key] = $value
    }
    return $map
}

$envMap = Get-EnvMap -Path $envPath

$base = $envMap['AIHUB_BASE_URL']
if ($base) { $base = $base.TrimEnd('/') }

$key = ''
if ($envMap.ContainsKey('AIHUB_API_KEY')) { $key = $envMap['AIHUB_API_KEY'] }

$textModel = 'gpt-5.5'
if ($envMap.ContainsKey('AIHUB_TEXT_MODEL')) { $textModel = $envMap['AIHUB_TEXT_MODEL'] }

$imageModel = 'gpt-image-2'
if ($envMap.ContainsKey('AIHUB_IMAGE_MODEL')) { $imageModel = $envMap['AIHUB_IMAGE_MODEL'] }

$imageBase = $base
if ($envMap.ContainsKey('AIHUB_IMAGE_BASE_URL')) { $imageBase = $envMap['AIHUB_IMAGE_BASE_URL'].TrimEnd('/') }

$imageKey = $key
if ($envMap.ContainsKey('AIHUB_IMAGE_API_KEY')) { $imageKey = $envMap['AIHUB_IMAGE_API_KEY'] }

if (-not $base -or -not $key) {
    throw "Missing AIHUB_BASE_URL or AIHUB_API_KEY in .env"
}

$headers = @{
    Authorization = "Bearer $key"
    'Content-Type' = 'application/json'
}
$imageHeaders = @{
    Authorization = "Bearer $imageKey"
    'Content-Type' = 'application/json'
}

function Show-Result {
    param(
        [string]$Title,
        [bool]$Success,
        [object]$Payload,
        [string]$ErrorText = ''
    )

    Write-Host ""
    Write-Host "=== $Title ==="
    if ($Success) {
        Write-Host 'RESULT: SUCCESS'
        $Payload | ConvertTo-Json -Depth 8
    } else {
        Write-Host 'RESULT: FAILED'
        Write-Host $ErrorText
    }
}

# 1) /chat/completions
$chatBody = @{
    model = $textModel
    messages = @(
        @{ role = 'user'; content = 'Reply with exactly OK' }
    )
} | ConvertTo-Json -Depth 10

try {
    $chatRes = Invoke-RestMethod -Uri "$base/chat/completions" -Headers $headers -Method Post -Body $chatBody
    Show-Result -Title '1. /chat/completions' -Success $true -Payload @{
        model = $chatRes.model
        response_id = $chatRes.id
        reply = $chatRes.choices[0].message.content
    }
} catch {
    $msg = $_.Exception.Message
    if ($_.ErrorDetails) { $msg = $_.ErrorDetails.Message }
    Show-Result -Title '1. /chat/completions' -Success $false -ErrorText $msg
}

# 2) /responses text
$respTextBody = @{
    model = $textModel
    input = 'Reply with exactly OK'
} | ConvertTo-Json -Depth 10

try {
    $respTextRes = Invoke-RestMethod -Uri "$base/responses" -Headers $headers -Method Post -Body $respTextBody
    Show-Result -Title '2. /responses text' -Success $true -Payload @{
        model = $respTextRes.model
        response_id = $respTextRes.id
        output_types = @($respTextRes.output.type)
    }
} catch {
    $msg = $_.Exception.Message
    if ($_.ErrorDetails) { $msg = $_.ErrorDetails.Message }
    Show-Result -Title '2. /responses text' -Success $false -ErrorText $msg
}

# 3) /images/generations with the independent image service
$respImageBody = @{
    model = $imageModel
    prompt = 'Create a simple product test image on a plain white background. No text or logo.'
    quality = 'low'
    size = '1024x1024'
    response_format = 'b64_json'
} | ConvertTo-Json -Depth 20

try {
    $respImageRes = Invoke-RestMethod -Uri "$imageBase/images/generations" -Headers $imageHeaders -Method Post -Body $respImageBody
    $imageData = @($respImageRes.data) | Select-Object -First 1
    Show-Result -Title '3. /images/generations' -Success $true -Payload @{
        image_model = $imageModel
        has_base64_image = [bool]$imageData.b64_json
        has_image_url = [bool]$imageData.url
    }
} catch {
    $msg = $_.Exception.Message
    if ($_.ErrorDetails) { $msg = $_.ErrorDetails.Message }
    Show-Result -Title '3. /images/generations' -Success $false -ErrorText $msg
}

Write-Host ""
Write-Host '=== conclusion quick check ==='
Write-Host '- Test 1 uses the original text service and credentials.'
Write-Host '- Test 3 uses the independent image service and credentials when configured.'
Write-Host '- A successful image test must include base64 image data or an image URL.'
