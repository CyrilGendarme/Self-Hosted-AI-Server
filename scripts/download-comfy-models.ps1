<#
Downloads the models the built-in templates use into engines\ComfyUI\models, at the pinned
Hugging Face revisions of versions.env, and checks their SHA-256.
  .\scripts\download-comfy-models.ps1 sd15          SD 1.5 fp16 checkpoint, ~2 GB (images, edits)
  .\scripts\download-comfy-models.ps1 sdxl          SDXL 1.0 base checkpoint, ~6.5 GB (high-quality images)
  .\scripts\download-comfy-models.ps1 animatediff   AnimateDiff motion module, ~1.8 GB (video)
  .\scripts\download-comfy-models.ps1 qwen21        Qwen-Image 2.1 Turbo, ~17 GB (storyboards: same character
                                                    from scene to scene, transparent images; ~20 GB of RAM or VRAM)
  .\scripts\download-comfy-models.ps1 ace15         ACE-Step 1.5 Turbo, ~10 GB (music: background tracks, songs)
  .\scripts\download-comfy-models.ps1 wan22_14b     Wan 2.2 I2V A14B + 4-step LoRAs, ~31 GB (template wan22_14b_i2v)
  .\scripts\download-comfy-models.ps1 wan22         Wan 2.2 TI2V 5B, ~18 GB (video from text, or a character image
                                                    animated; a GPU with 8 GB or more)
#>
param([Parameter(Mandatory)][ValidateSet("sd15", "sdxl", "animatediff", "qwen21", "ace15", "wan22", "wan22_14b")][string[]]$Models)
. (Join-Path $PSScriptRoot "lib.ps1")
$m = Join-Path $Engines "ComfyUI\models"
if (-not (Test-Path $m)) { throw "ComfyUI not installed: .\scripts\install-comfyui.ps1" }
function Hf($repo, $rev, $file) { "https://huggingface.co/$repo/resolve/$rev/$file" }
foreach ($name in $Models) {
    switch ($name) {
        "sd15" { Get-PinnedFile (Hf $V.SD15_REPO $V.SD15_REVISION $V.SD15_FILE) "$m\checkpoints\$($V.SD15_FILE)" $V.SD15_SHA256 }
        "sdxl" { Get-PinnedFile (Hf $V.SDXL_REPO $V.SDXL_REVISION $V.SDXL_FILE) "$m\checkpoints\$($V.SDXL_FILE)" $V.SDXL_SHA256 }
        "qwen21" {
            foreach ($f in "UNET", "TE", "VAE") {
                $file = $V["QWEN21_${f}_FILE"]
                Get-PinnedFile (Hf $V.QWEN21_REPO $V.QWEN21_REVISION $file) (Join-Path $m ($file -replace "/", "\")) $V["QWEN21_${f}_SHA256"]
            }
        }
        "ace15" {
            foreach ($f in "UNET", "TE1", "TE2", "VAE") {
                $file = $V["ACE15_${f}_FILE"]
                $dest = Join-Path $m (($file -replace "^split_files/", "") -replace "/", "\")
                Get-PinnedFile (Hf $V.ACE15_REPO $V.ACE15_REVISION $file) $dest $V["ACE15_${f}_SHA256"]
            }
        }
        "wan22" {
            foreach ($f in "UNET", "TE", "VAE") {
                $file = $V["WAN22_${f}_FILE"]
                $dest = Join-Path $m (($file -replace "^split_files/", "") -replace "/", "\")
                Get-PinnedFile (Hf $V.WAN22_REPO $V.WAN22_REVISION $file) $dest $V["WAN22_${f}_SHA256"]
            }
        }
        "wan22_14b" {
            foreach ($f in "WAN22_14B_HIGH", "WAN22_14B_LOW", "WAN22_14B_LORA_HIGH", "WAN22_14B_LORA_LOW", "WAN22_14B_VAE", "WAN22_TE") {
                $file = $V["${f}_FILE"]
                $dest = Join-Path $m (($file -replace "^split_files/", "") -replace "/", "\")
                Get-PinnedFile (Hf $V.WAN22_REPO $V.WAN22_REVISION $file) $dest $V["${f}_SHA256"]
            }
        }
        "animatediff" { Get-PinnedFile (Hf $V.ANIMATEDIFF_REPO $V.ANIMATEDIFF_REVISION $V.ANIMATEDIFF_FILE) "$m\animatediff_models\$($V.ANIMATEDIFF_FILE)" $V.ANIMATEDIFF_SHA256 }
    }
}
