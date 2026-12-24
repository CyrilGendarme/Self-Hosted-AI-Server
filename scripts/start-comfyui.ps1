<#
Starts ComfyUI from engines\ComfyUI on 127.0.0.1:8188 (Docker Desktop forwards
host.docker.internal to it). Web UI: http://127.0.0.1:8188
  .\scripts\start-comfyui.ps1 [extra ComfyUI flags]     e.g. --lowvram
#>
$root = Resolve-Path (Join-Path $PSScriptRoot "..")
$engines = if ($env:JARVIS_ENGINES_DIR) { $env:JARVIS_ENGINES_DIR } else { Join-Path $root "engines" }
$dir = Join-Path $engines "ComfyUI"
if (-not (Test-Path "$dir\venv\Scripts\python.exe")) { throw "ComfyUI not installed: .\scripts\install-comfyui.ps1" }
$gpu = (Get-Content "$dir\.jarvis-gpu" -ErrorAction SilentlyContinue)
$flags = @("--listen", "127.0.0.1", "--port", "8188")
if ($gpu -eq "cpu") { $flags += "--cpu" }
if ($gpu -eq "directml") { $flags += "--directml" }
# The fleet node's GPU limit (fleet\jarvis_node.py limits): --reserve-vram N or --cpu
if (Test-Path "$dir\.jarvis-flags") { $flags += (Get-Content "$dir\.jarvis-flags" -Raw).Trim() -split "\s+" }
# Intel XPU: buffers over 4 GB (video VAE decode); without it the decode runs out of memory
if ($gpu -eq "intel") { $env:UR_L0_ENABLE_RELAXED_ALLOCATION_LIMITS = "1" }
Push-Location $dir
try { & "$dir\venv\Scripts\python.exe" main.py @flags @args } finally { Pop-Location }
