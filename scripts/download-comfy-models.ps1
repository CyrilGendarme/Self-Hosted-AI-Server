<#
Downloads the models the built-in templates use into engines\ComfyUI\models.
  .\scripts\download-comfy-models.ps1 sd15          SD 1.5 fp16 checkpoint, ~2 GB (images, edits)
  .\scripts\download-comfy-models.ps1 animatediff   AnimateDiff motion module, ~1.8 GB (video)
#>
param([Parameter(Mandatory)][ValidateSet("sd15", "animatediff")][string[]]$Models)
$ErrorActionPreference = "Stop"
$root = Resolve-Path (Join-Path $PSScriptRoot "..")
$engines = if ($env:JARVIS_ENGINES_DIR) { $env:JARVIS_ENGINES_DIR } else { Join-Path $root "engines" }
$m = Join-Path $engines "ComfyUI\models"
if (-not (Test-Path $m)) { throw "ComfyUI not installed: .\scripts\install-comfyui.ps1" }
$items = @{
    sd15        = @("checkpoints\v1-5-pruned-emaonly-fp16.safetensors", "https://huggingface.co/Comfy-Org/stable-diffusion-v1-5-archive/resolve/main/v1-5-pruned-emaonly-fp16.safetensors")
    animatediff = @("animatediff_models\mm_sd_v15_v2.ckpt", "https://huggingface.co/guoyww/animatediff/resolve/main/mm_sd_v15_v2.ckpt")
}
foreach ($name in $Models) {
    $dest = Join-Path $m $items[$name][0]
    if (Test-Path $dest) { "$name already there"; continue }
    New-Item -ItemType Directory -Force (Split-Path $dest) | Out-Null
    "Downloading $name -> $dest"
    curl.exe -fL --retry 3 -o "$dest.part" $items[$name][1]
    if ($LASTEXITCODE) { throw "Download failed" }
    Move-Item "$dest.part" $dest
}
