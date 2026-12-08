param(
    [string]$AgentBaseUrl = 'http://127.0.0.1:8000/api'
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = (Get-Command python -CommandType Application).Source
}

& $python (Join-Path $PSScriptRoot 'local_setup.py') setup-knowledge-base --agent-base-url $AgentBaseUrl
if ($LASTEXITCODE -ne 0) { throw "Knowledge base setup failed with exit code $LASTEXITCODE." }
