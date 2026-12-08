# One-time setup for the ProAct phone harness on a fresh Windows machine.
#   powershell -ExecutionPolicy Bypass -File .\setup_harness.ps1
#   powershell -ExecutionPolicy Bypass -File .\setup_harness.ps1 -SkipModels      (don't pull Ollama models)
#   powershell -ExecutionPolicy Bypass -File .\setup_harness.ps1 -Model gemma4:e2b (smaller model for weaker GPUs)
param(
    [switch]$SkipModels,
    [string]$Model = "gemma4:e4b",
    [string]$EmbeddingModel = "nomic-embed-text"
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Find-Python {
    foreach ($candidate in @("py -3.11", "py -3.10", "py -3.12", "python")) {
        try {
            $parts = $candidate.Split(" ")
            $exe = $parts[0]; $args = @($parts | Select-Object -Skip 1)
            $v = & $exe @args -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
            if ($LASTEXITCODE -eq 0 -and [version]$v -ge [version]"3.10") { return @{ Exe = $exe; Args = $args; Version = $v } }
        } catch { }
    }
    return $null
}

Write-Host "== 1/4 Python" -ForegroundColor Cyan
$py = Find-Python
if (-not $py) { throw "Python 3.10+ not found. Install it from python.org (tick 'Add to PATH'), then re-run." }
Write-Host ("Using Python " + $py.Version)

Write-Host "== 2/4 Virtual environment + packages" -ForegroundColor Cyan
if (-not (Test-Path ".venv")) { & $py.Exe @($py.Args) -m venv .venv }
$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
& $venvPython -m pip install --upgrade pip
& $venvPython -m pip install -r requirements.txt -r harness/requirements-harness.txt

Write-Host "== 3/4 Ollama" -ForegroundColor Cyan
$ollama = Get-Command ollama -ErrorAction SilentlyContinue
if (-not $ollama) {
    $candidate = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
    if (Test-Path $candidate) { $ollama = Get-Command $candidate }
}
if (-not $ollama) {
    Write-Warning "Ollama is not installed. Install it from https://ollama.com/download (or: winget install Ollama.Ollama), then re-run this script."
} elseif ($SkipModels) {
    Write-Host "Skipping model pulls (-SkipModels). Needed later: ollama pull $Model ; ollama pull $EmbeddingModel"
} else {
    Write-Host "Pulling $Model (several GB) and $EmbeddingModel ..."
    & $ollama.Source pull $Model
    & $ollama.Source pull $EmbeddingModel
}

Write-Host "== 4/4 Self-check" -ForegroundColor Cyan
& $venvPython -m pytest harness/tests -q
if ($LASTEXITCODE -ne 0) { Write-Warning "Self-check tests did not pass (exit $LASTEXITCODE). The harness may still run; see the output above." } else { Write-Host "Self-check passed." -ForegroundColor Green }
Write-Host ""
Write-Host "Setup finished. Start the harness with:  powershell -ExecutionPolicy Bypass -File .\run_harness.ps1" -ForegroundColor Green
Write-Host "Then open http://127.0.0.1:8800 . If you used a different model, pick it in Settings > Ollama model." -ForegroundColor Green
