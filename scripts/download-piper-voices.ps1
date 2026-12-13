<#
Downloads every Piper voice of some languages pinned in requirements\piper-voices.lock
(checksum-verified, best quality per voice). English + French: 36 voices, about 2.6 GB.
  .\scripts\download-piper-voices.ps1 en fr
#>
param([Parameter(Mandatory, ValueFromRemainingArguments)][string[]]$Languages)
. (Join-Path $PSScriptRoot "lib.ps1")
$lock = Get-Content (Join-Path $Root "requirements\piper-voices.lock") | Where-Object { $_ -and -not $_.StartsWith("#") }
foreach ($lang in ($Languages -split ",")) {
    $voices = $lock | ForEach-Object { ($_ -split "\s+")[0] } | Where-Object { $_ -match "^${lang}_[A-Z]{2}-" }
    if (-not $voices) { throw "No pinned voice for ${lang}: run scripts/pin-piper-voices.sh $lang first" }
    foreach ($v in $voices) { & (Join-Path $PSScriptRoot "download-piper-voice.ps1") $v }
}
