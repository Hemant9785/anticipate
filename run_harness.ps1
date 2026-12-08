# Start the ProAct phone harness (after setup_harness.ps1 has been run once).
#   powershell -ExecutionPolicy Bypass -File .\run_harness.ps1
param([int]$Port = 8800)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) { throw "No .venv found. Run setup_harness.ps1 first." }

# Make sure the Ollama background service is reachable (it normally auto-starts on Windows).
try { Invoke-RestMethod "http://localhost:11434/api/tags" -TimeoutSec 3 | Out-Null }
catch { Write-Warning "Ollama is not answering on http://localhost:11434 - start the Ollama app first, or set another endpoint in Settings." }

Write-Host "Starting on http://127.0.0.1:$Port  (Ctrl+C to stop). Idle prediction starts in MANUAL mode." -ForegroundColor Green
& $venvPython -m harness
