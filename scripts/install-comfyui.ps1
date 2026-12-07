<#
Installs ComfyUI in engines\ComfyUI (own venv) with the PyTorch build for your GPU.
  .\scripts\install-comfyui.ps1 -Gpu cpu|nvidia|directml|amd|intel [-Video]
    nvidia    CUDA 13 (RTX 20 series and newer)
    directml  any DirectX 12 GPU incl. integrated Radeon / Intel (torch-directml; slower than native)
    amd       ROCm on Windows 11 for recent Radeon RX: AMD's own wheels, see the link printed
    intel     XPU (Arc, recent Iris Xe)
    -Video    also installs the AnimateDiff + VideoHelperSuite custom nodes
Commands from https://github.com/Comfy-Org/ComfyUI/blob/master/docs/installation.md
No model is downloaded: .\scripts\download-comfy-models.ps1
Alternative without Python: the "ComfyUI_windows_portable" release (run_cpu.bat / run_nvidia_gpu.bat).
#>
param(
    [Parameter(Mandatory)][ValidateSet("cpu", "nvidia", "directml", "amd", "intel")][string]$Gpu,
    [switch]$Video,
    [string]$Python = "python"
)
$ErrorActionPreference = "Stop"
$root = Resolve-Path (Join-Path $PSScriptRoot "..")
$engines = if ($env:JARVIS_ENGINES_DIR) { $env:JARVIS_ENGINES_DIR } else { Join-Path $root "engines" }
$dir = Join-Path $engines "ComfyUI"

if ($Gpu -eq "amd") {
    Write-Host "ROCm on Windows uses AMD's package index with pinned versions (Python 3.13, Windows 11, recent driver)."
    Write-Host "Follow 'AMD (Windows)' in https://github.com/Comfy-Org/ComfyUI/blob/master/docs/installation.md"
    Write-Host "inside $dir\venv after running this script with -Gpu cpu, or use -Gpu directml."
    exit 1
}
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { throw "git required (winget install Git.Git)" }
& $Python -c "import sys; assert (3,11) <= sys.version_info[:2] <= (3,14)"
if ($LASTEXITCODE) { throw "Python 3.11-3.14 required (winget install Python.Python.3.12), or -Python 'py -3.12'" }

New-Item -ItemType Directory -Force $engines | Out-Null
if (Test-Path "$dir\.git") { git -C $dir pull --ff-only } else { git clone --depth 1 https://github.com/Comfy-Org/ComfyUI.git $dir }
if (-not (Test-Path "$dir\venv")) { & $Python -m venv "$dir\venv" }
$py = "$dir\venv\Scripts\python.exe"
& $py -m pip install -U pip
switch ($Gpu) {
    "cpu"      { & $py -m pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cpu }
    "nvidia"   { & $py -m pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu130 }
    "intel"    { & $py -m pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/xpu }
    "directml" { & $py -m pip install torch-directml }
}
& $py -m pip install -r "$dir\requirements.txt"
if ($Video) {
    foreach ($repo in "Kosinkadink/ComfyUI-AnimateDiff-Evolved", "Kosinkadink/ComfyUI-VideoHelperSuite") {
        $dest = Join-Path "$dir\custom_nodes" ($repo.Split("/")[1])
        if (-not (Test-Path $dest)) { git clone --depth 1 "https://github.com/$repo.git" $dest }
        if (Test-Path "$dest\requirements.txt") { & $py -m pip install -r "$dest\requirements.txt" }
    }
}
Set-Content "$dir\.jarvis-gpu" $Gpu
& $py -c "import torch; print('torch', torch.__version__)"
Write-Host "Done. Start it: .\scripts\start-comfyui.ps1   Models: .\scripts\download-comfy-models.ps1"
