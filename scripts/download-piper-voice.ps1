<#
Downloads a Piper voice (ONNX + JSON, ~20-120 MB) into models\piper, at the pinned revision of
versions.env. Voices with a PIPER_SHA256_* entry there, or a line in requirements\piper-voices.lock,
are checksum-verified.
Voices: https://huggingface.co/rhasspy/piper-voices  (samples: https://rhasspy.github.io/piper-samples/)
  .\scripts\download-piper-voice.ps1 en_US-kristin-medium
  .\scripts\download-piper-voice.ps1 fr_FR-siwis-medium
  .\scripts\download-piper-voice.ps1 fr_FR-siwis-medium C:\path\models\piper   (another folder)
#>
param([Parameter(Mandatory)][string]$Voice, [string]$Dest)
. (Join-Path $PSScriptRoot "lib.ps1")
if ($Voice -cnotmatch "^(([a-z]{2,3})_[A-Z]{2})-([^-/\\\s]+)-(x_low|low|medium|high)$") {
    throw "Voice name like en_US-kristin-medium expected"
}
$locale, $lang, $name, $quality = $Matches[1], $Matches[2], $Matches[3], $Matches[4]
# Percent-encoded: a few voice names are not ASCII (one Portuguese voice has a tilde)
$base = "https://huggingface.co/rhasspy/piper-voices/resolve/$($V.PIPER_VOICES_REVISION)/$lang/$locale/" +
    "$([uri]::EscapeDataString($name))/$quality/$([uri]::EscapeDataString($Voice))"
$key = "PIPER_SHA256_" + ($Voice -replace "-", "_")
$dest = if ($Dest) { $Dest } else { Join-Path $Root "models\piper" }
$sumOnnx, $sumJson = $V["${key}_onnx"], $V["${key}_onnx_json"]
$lock = Join-Path $Root "requirements\piper-voices.lock"
if (-not $sumOnnx -and (Test-Path $lock)) {
    $line = Get-Content $lock | Where-Object { $_ -like "$Voice *" } | Select-Object -First 1
    if ($line) { $null, $sumOnnx, $sumJson = $line -split "\s+" }
}
Get-PinnedFile "$base.onnx" "$dest\$Voice.onnx" $sumOnnx
Get-PinnedFile "$base.onnx.json" "$dest\$Voice.onnx.json" $sumJson
Info "Done: $dest\$Voice.onnx"
