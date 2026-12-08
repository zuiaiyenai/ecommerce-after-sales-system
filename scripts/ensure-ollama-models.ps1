param(
    [int]$TimeoutSeconds = 3600
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = (Get-Command python -CommandType Application).Source
}

& $python (Join-Path $projectRoot 'python_agent\local_setup.py') ensure-ollama-models --timeout-seconds $TimeoutSeconds
if ($LASTEXITCODE -ne 0) { throw "Ollama model setup failed with exit code $LASTEXITCODE." }
