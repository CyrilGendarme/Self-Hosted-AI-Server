<#
Downloads a Piper voice (ONNX + JSON, ~20-120 MB) into models/piper.
Voices: https://huggingface.co/rhasspy/piper-voices  (samples: https://rhasspy.github.io/piper-samples/)
  .\scripts\download-piper-voice.ps1 en_US-lessac-medium
  .\scripts\download-piper-voice.ps1 fr_FR-siwis-medium
#>
param([Parameter(Mandatory)][string]$Voice)
$ErrorActionPreference = "Stop"
if ($Voice -notmatch "^(([a-z]{2,3})_[A-Z]{2})-([A-Za-z0-9_]+)-(x_low|low|medium|high)$") {
    throw "Voice name like en_US-lessac-medium expected"
}
$locale, $lang, $name, $quality = $Matches[1], $Matches[2], $Matches[3], $Matches[4]
$base = "https://huggingface.co/rhasspy/piper-voices/resolve/main/$lang/$locale/$name/$quality/$Voice"
$dest = Join-Path $PSScriptRoot "..\models\piper"
New-Item -ItemType Directory -Force $dest | Out-Null
foreach ($ext in ".onnx", ".onnx.json") {
    Write-Host "Downloading $Voice$ext"
    Invoke-WebRequest "$base$ext" -OutFile (Join-Path $dest "$Voice$ext")
}
Write-Host "Done: models/piper/$Voice.onnx"
