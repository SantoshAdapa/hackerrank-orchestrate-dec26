param(
    [Parameter(Mandatory = $true)][ValidateSet('Rehearsals', 'Final')][string]$Wave,
    [Parameter(Mandatory = $true)][string]$Ollama,
    [Parameter(Mandatory = $true)][string]$ModelStore,
    [Parameter(Mandatory = $true)][string]$Ffmpeg,
    [string]$StageRoot,
    [string]$OutputCsv,
    [switch]$NarrowOnly
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$stage = if ($StageRoot) { [IO.Path]::GetFullPath($StageRoot) } else { Join-Path $root 'submission-stage' }
$exe = (Resolve-Path -LiteralPath $Ollama).Path
$modelPath = (Resolve-Path -LiteralPath $ModelStore).Path
$ff = (Resolve-Path -LiteralPath $Ffmpeg).Path
$release = Join-Path $PSScriptRoot 'release.py'
$dataset = Join-Path $root 'dataset'
$a = Join-Path $stage 'rehearsal-a\output.csv'
$b = Join-Path $stage 'rehearsal-b\output.csv'
$proof = Join-Path $stage 'byte-identical-rehearsals.txt'
$releaseOutput = if ($OutputCsv) { [IO.Path]::GetFullPath($OutputCsv) } else { Join-Path $root 'output.csv' }
if ($Wave -eq 'Final' -and (-not (Test-Path -LiteralPath $proof) -or (Test-Path -LiteralPath $releaseOutput))) {
    throw 'Final requires documented byte-identical rehearsals and an unused root output path.'
}
if (Get-NetTCPConnection -LocalPort 11435 -State Listen -ErrorAction SilentlyContinue) {
    throw 'The dedicated Ollama port is already in use.'
}
$null = New-Item -ItemType Directory -Path $stage -Force
$env:OLLAMA_HOST = '127.0.0.1:11435'
$env:OLLAMA_MODELS = $modelPath
$env:OLLAMA_NO_CLOUD = '1'
$env:OLLAMA_NUM_PARALLEL = '1'
$env:OLLAMA_MAX_LOADED_MODELS = '1'
$server = Start-Process -FilePath $exe -ArgumentList 'serve' -PassThru -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $stage "$Wave.ollama.stdout.log") `
    -RedirectStandardError (Join-Path $stage "$Wave.ollama.stderr.log")

function Invoke-Scored($Name, $Label, $Output) {
    $runStage = Join-Path $stage $Name
    if (Test-Path -LiteralPath $runStage) { throw "$runStage exists; preserve it before another attempt." }
    $options = @()
    if ($NarrowOnly) { $options += '--narrow-only' }
    py -3 -X utf8 -B $release --dataset $dataset --stage $runStage --output $Output --ffmpeg $ff `
        --label $Label --approved-full-run @options
    if ($LASTEXITCODE -ne 0) { throw "$Name did not pass its release checks." }
}

try {
    curl.exe -fsS --noproxy '*' --retry 25 --retry-connrefused --retry-delay 2 --connect-timeout 1 `
        'http://127.0.0.1:11435/api/version'
    if ($LASTEXITCODE -ne 0 -or $server.HasExited) { throw 'The local Ollama server did not start.' }
    if ($Wave -eq 'Rehearsals') {
        Invoke-Scored 'rehearsal-a' 'rehearsal' $a
        Invoke-Scored 'rehearsal-b' 'rehearsal' $b
        $result = py -3 -X utf8 -B (Join-Path $PSScriptRoot 'compare_csv_bytes.py') $a $b
        if ($LASTEXITCODE -ne 0) { throw 'Rehearsals did not match byte-for-byte.' }
        Set-Content -LiteralPath $proof -Value $result -Encoding ascii
        Write-Output $result
    } else {
        Invoke-Scored 'final' 'final' $releaseOutput
        py -3 -X utf8 -B (Join-Path $PSScriptRoot 'compare_csv_bytes.py') $b $releaseOutput
        if ($LASTEXITCODE -ne 0) { throw 'Final CSV differs from the verified rehearsals.' }
    }
} finally {
    if (-not $server.HasExited) {
        Stop-Process -InputObject $server
        $null = $server.WaitForExit(10000)
    }
}
