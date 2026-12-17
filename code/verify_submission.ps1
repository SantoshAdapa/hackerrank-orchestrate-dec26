param(
    [Parameter(Mandatory = $true)][string]$Ffmpeg,
    [Parameter(Mandatory = $true)][string]$Extract
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$ff = (Resolve-Path -LiteralPath $Ffmpeg).Path
$clean = [IO.Path]::GetFullPath($Extract)
if (Test-Path -LiteralPath $clean) { throw 'Use a new directory for clean extraction.' }
Expand-Archive -LiteralPath (Join-Path $root 'code.zip') -DestinationPath $clean
$output = Join-Path $clean 'replay\output.csv'
$trace = Join-Path $clean 'evaluation\scored-traces.jsonl'
py -3 -X utf8 -B (Join-Path $clean 'code\release.py') --dataset (Join-Path $root 'dataset') `
    --stage (Join-Path $clean 'replay') --output $output --receipts $trace --ffmpeg $ff --replay
if ($LASTEXITCODE -ne 0) { throw 'Clean-extract offline replay failed.' }
py -3 -X utf8 -B (Join-Path $PSScriptRoot 'compare_csv_bytes.py') (Join-Path $root 'output.csv') $output
exit $LASTEXITCODE
