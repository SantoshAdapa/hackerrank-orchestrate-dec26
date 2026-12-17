param(
    [Parameter(Mandatory = $true)][string]$Cli,
    [Parameter(Mandatory = $true)][ValidatePattern('^ses_[A-Za-z0-9]+$')][string]$Session
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$root = Split-Path -Parent $PSScriptRoot
$exe = (Resolve-Path -LiteralPath $Cli).Path
$id = [guid]::NewGuid().ToString('N')
$temp = Join-Path $env:LOCALAPPDATA 'Temp\opencode'
$export = Join-Path $temp "orchestrate-transcript-$id.json"
$stage = Join-Path $root "submission-stage\transcript-$id"
$backup = Join-Path $stage 'previous'

Push-Location -LiteralPath $root
try {
    & $exe session export --sanitize $Session | Out-File -LiteralPath $export -Encoding utf8
    if ($LASTEXITCODE -ne 0 -or (Get-Item -LiteralPath $export).Length -eq 0) {
        throw 'Scoped sanitized export failed; current archives remain unchanged.'
    }
    # Build and inspect in a separate staging repo before replacing either root archive.
    $new = Join-Path $stage 'verified'
    $null = New-Item -ItemType Directory -Path $new
    Copy-Item -LiteralPath 'log.txt' -Destination $new
    py -3 -X utf8 -B code/pack_submission.py transcript --repo $new --exported $export `
        --stage (Join-Path $stage 'trace') --session $Session
    if ($LASTEXITCODE -ne 0) { throw 'Trace staging or secret scan failed; old archives remain unchanged.' }
    $null = New-Item -ItemType Directory -Path $backup
    foreach ($archive in @('agent-trace.zip', 'chat_transcript.zip')) {
        if (Test-Path -LiteralPath $archive) { Move-Item -LiteralPath $archive -Destination $backup }
        Move-Item -LiteralPath (Join-Path $new $archive) -Destination $root
    }
    py -3 -X utf8 -B code/audit_artifacts.py
    if ($LASTEXITCODE -ne 0) { throw 'Final nested archive validation failed; previous copies are preserved in the stage.' }
} finally { Pop-Location }
