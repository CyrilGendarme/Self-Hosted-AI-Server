<#
Downloads the models the built-in templates use into engines\ComfyUI\models, at the pinned
Hugging Face revisions of versions.env, and checks their SHA-256.
  .\scripts\download-comfy-models.ps1 sd15          SD 1.5 fp16 checkpoint, ~2 GB (images, edits)
  .\scripts\download-comfy-models.ps1 animatediff   AnimateDiff motion module, ~1.8 GB (video)
#>
param([Parameter(Mandatory)][ValidateSet("sd15", "animatediff")][string[]]$Models)
. (Join-Path $PSScriptRoot "lib.ps1")
$m = Join-Path $Engines "ComfyUI\models"
if (-not (Test-Path $m)) { throw "ComfyUI not installed: .\scripts\install-comfyui.ps1" }
function Hf($repo, $rev, $file) { "https://huggingface.co/$repo/resolve/$rev/$file" }
foreach ($name in $Models) {
    switch ($name) {
        "sd15" { Get-PinnedFile (Hf $V.SD15_REPO $V.SD15_REVISION $V.SD15_FILE) "$m\checkpoints\$($V.SD15_FILE)" $V.SD15_SHA256 }
        "animatediff" { Get-PinnedFile (Hf $V.ANIMATEDIFF_REPO $V.ANIMATEDIFF_REVISION $V.ANIMATEDIFF_FILE) "$m\animatediff_models\$($V.ANIMATEDIFF_FILE)" $V.ANIMATEDIFF_SHA256 }
    }
}
