param(
    [Parameter(Mandatory = $true)][string]$Scratch,
    [Parameter(Mandatory = $true)][string]$Wheelhouse,
    [Parameter(Mandatory = $true)][string]$Ffmpeg
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$clean = Join-Path $Scratch 'extract'
$venv = Join-Path $Scratch 'venv'
if (Test-Path -LiteralPath $Scratch) { throw 'Pass an unused scratch path.' }
$dataset = Join-Path $root 'dataset'
$csv = Join-Path $root 'output.csv'
$ff = (Resolve-Path -LiteralPath $Ffmpeg).Path
$wheel = (Resolve-Path -LiteralPath $Wheelhouse).Path
Expand-Archive -LiteralPath (Join-Path $root 'code.zip') -DestinationPath $clean
py -3 -m venv $venv
if ($LASTEXITCODE -ne 0) { throw 'Could not create a fresh virtual environment.' }
$python = Join-Path $venv 'Scripts/python.exe'
& $python -I -m pip --disable-pip-version-check install --no-index --find-links $wheel -r "$clean/code/requirements.txt"
if ($LASTEXITCODE -ne 0) { throw 'Could not install the pinned dependency without network.' }
if (Get-NetTCPConnection -LocalPort 11435 -State Listen -ErrorAction SilentlyContinue) {
    throw 'The local model server must not be running for this audit.'
}
@'
import socket

def denied(*args, **kwargs):
    raise RuntimeError("Network is forbidden in this replay")

socket.socket.connect = denied
socket.socket.connect_ex = denied
socket.create_connection = denied
socket.getaddrinfo = denied
'@ | Set-Content -LiteralPath (Join-Path $venv 'Lib/site-packages/sitecustomize.py') -Encoding ascii
@'
import socket
import PIL
assert PIL.__version__ == '13.0.0'
try:
    socket.create_connection(('127.0.0.1', 11435))
except RuntimeError as err:
    assert 'Network is forbidden' in str(err)
else:
    raise AssertionError('Network guard did not reject a connection')
print('Fresh virtual environment: Pillow 13.0.0, guarded Python sockets, no Ollama listener.')
'@ | & $python -X utf8 -B -
if ($LASTEXITCODE -ne 0) { throw 'Network guard is inactive.' }
Push-Location -LiteralPath $clean
try {
    & $python -X utf8 -B code/release.py --dataset $dataset --stage replay --output replay/output.csv `
        --receipts evaluation/scored-traces.jsonl --ffmpeg $ff --replay
    if ($LASTEXITCODE -ne 0) { throw 'Documented release replay failed.' }
    & $python -X utf8 -B (Join-Path $PSScriptRoot 'compare_csv_bytes.py') $csv 'replay/output.csv'
    if ($LASTEXITCODE -ne 0) { throw 'Replayed CSV differs.' }
    & $python -X utf8 -B code/evaluation/main.py --dataset $dataset `
        --requests (Join-Path $dataset 'marketing_requests.csv') --predictions replay/output.csv `
        --trace replay/evaluation/scored-traces.jsonl --report replay/evaluation/recheck.md
    if ($LASTEXITCODE -ne 0) { throw 'Documented evaluator command failed.' }
    & $python -X utf8 -B (Join-Path $PSScriptRoot 'compare_csv_bytes.py') 'evaluation/evaluation.md' 'replay/evaluation/recheck.md'
    if ($LASTEXITCODE -ne 0) { throw 'Regenerated evaluator report differs.' }
    & $python -X utf8 -B code/main.py --dataset $dataset --ffmpeg $ff --output replay/samples.csv --trace replay/samples.jsonl
    if ($LASTEXITCODE -ne 0) { throw 'Worked sample command failed in the archive.' }
    & $python -X utf8 -B code/evaluation/main.py --dataset $dataset --predictions replay/samples.csv `
        --trace replay/samples.jsonl --report replay/sample-evaluation.md
    if ($LASTEXITCODE -ne 0) { throw 'Worked sample evaluator failed in the archive.' }
} finally { Pop-Location }
