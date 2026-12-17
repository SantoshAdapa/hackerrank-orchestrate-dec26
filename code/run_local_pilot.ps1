param(
    [Parameter(Mandatory = $true)][string]$Ollama,
    [Parameter(Mandatory = $true)][string]$ModelStore,
    [string]$Manifest,
    [string]$Baseline,
    [Parameter(Mandatory = $true)][string]$Stage,
    [Parameter(Mandatory = $true)][string]$Ffmpeg,
    [ValidateRange(1024, 65535)][int]$Port = 11435,
    [switch]$Retest
)

$ErrorActionPreference = 'Stop'
$exe = (Resolve-Path -LiteralPath $Ollama).Path
$root = Split-Path -Parent $PSScriptRoot
if (-not $Retest) {
    $manifestPath = (Resolve-Path -LiteralPath $Manifest).Path
    $baselinePath = (Resolve-Path -LiteralPath $Baseline).Path
}
$ffmpegPath = (Resolve-Path -LiteralPath $Ffmpeg).Path
$loopback = "127.0.0.1:$Port"
$stagePath = [IO.Path]::GetFullPath($Stage)
$modelsPath = [IO.Path]::GetFullPath($ModelStore)
$datasetPath = [IO.Path]::GetFullPath((Join-Path $root 'dataset'))
foreach ($path in @($stagePath, $modelsPath)) {
    if ($path -eq $datasetPath -or $path.StartsWith($datasetPath + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'The pilot stage and model directory must be outside the supplied dataset.'
    }
}
$listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($listener) { throw "Port $Port is already in use. Choose a dedicated unused port." }
$null = New-Item -ItemType Directory -Force -Path $stagePath
$null = New-Item -ItemType Directory -Force -Path $modelsPath

# Apply to this launcher and child processes only, not the Windows user configuration.
$settings = @{
    OLLAMA_HOST = $loopback
    OLLAMA_MODELS = $modelsPath
    OLLAMA_NO_CLOUD = '1'
    OLLAMA_NUM_PARALLEL = '1'
    OLLAMA_MAX_LOADED_MODELS = '1'
    PYTHONIOENCODING = 'utf-8'
}
$before = @{}
foreach ($key in $settings.Keys) {
    $before[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
    [Environment]::SetEnvironmentVariable($key, $settings[$key], 'Process')
}
$server = $null
try {
    $server = Start-Process -FilePath $exe -ArgumentList 'serve' -PassThru -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $stagePath 'ollama-server.stdout.log') `
        -RedirectStandardError (Join-Path $stagePath 'ollama-server.stderr.log')
    curl.exe -fsS --noproxy '*' --retry 20 --retry-connrefused --retry-delay 2 --connect-timeout 1 "http://$loopback/api/version"
    if ($LASTEXITCODE -ne 0 -or $server.HasExited) { throw "The dedicated Ollama server did not start; check $stagePath." }
    $tagJson = curl.exe -fsS --noproxy '*' --max-time 10 "http://$loopback/api/tags"
    if ($LASTEXITCODE -ne 0) { throw 'Could not read local model tags.' }
    $cached = ($tagJson | ConvertFrom-Json).models | Where-Object { $_.name -eq 'qwen3-vl:4b' -and $_.digest }
    if (-not $cached) {
        if ($Retest) { throw 'The nine-case retest requires the previously downloaded model.' }
        Write-Output 'Fetching the local Qwen3-VL 4B model.'
        $pull = Start-Process -FilePath $exe -ArgumentList 'pull', 'qwen3-vl:4b' -Wait -PassThru -WindowStyle Hidden `
            -RedirectStandardOutput (Join-Path $stagePath 'ollama-pull.stdout.log') `
            -RedirectStandardError (Join-Path $stagePath 'ollama-pull.stderr.log')
        if ($pull.ExitCode -ne 0) { throw "The model pull failed; check $stagePath\ollama-pull.stderr.log." }
    }
    if ($Retest) {
        Write-Output 'Model available. Running the fixed nine-case configuration retest.'
        py -3 -B (Join-Path $PSScriptRoot 'retest.py') --dataset (Join-Path $root 'dataset') `
            --stage $stagePath --ffmpeg $ffmpegPath --ollama-url "http://$loopback"
    } else {
        Write-Output 'Model available. Running the two media checks before the rest of the bounded pilot.'
        py -3 -B (Join-Path $PSScriptRoot 'live_slice.py') --dataset (Join-Path $root 'dataset') `
            --manifest $manifestPath --baseline $baselinePath --stage $stagePath --ffmpeg $ffmpegPath `
            --runtime ollama --ollama-url "http://$loopback"
    }
    $result = $LASTEXITCODE
} finally {
    if ($server -and -not $server.HasExited) { Stop-Process -InputObject $server }
    foreach ($key in $before.Keys) {
        [Environment]::SetEnvironmentVariable($key, $before[$key], 'Process')
    }
}
exit $result
