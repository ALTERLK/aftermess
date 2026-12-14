[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)]
    [string] $EvaluationRepository
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = Join-Path $root '.venv/bin/python'
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = (Get-Command python -CommandType Application -ErrorAction Stop).Source
}
& $python -I -B -X utf8 (Join-Path $PSScriptRoot 'replay.py') -- $EvaluationRepository
exit $LASTEXITCODE
