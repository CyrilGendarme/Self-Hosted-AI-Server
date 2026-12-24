<#
Downloads every Piper voice of some languages pinned in requirements\piper-voices.lock
(checksum-verified, best quality per voice), but the weak ones: low, x_low and those of
requirements\piper-voices-weak.txt. English + French: 27 voices, about 2.0 GB.
  .\scripts\download-piper-voices.ps1 en fr
#>
param([Parameter(Mandatory, ValueFromRemainingArguments)][string[]]$Languages)
. (Join-Path $PSScriptRoot "lib.ps1")
$lock = Get-Content (Join-Path $Root "requirements\piper-voices.lock") | Where-Object { $_ -and -not $_.StartsWith("#") }
$weak = Get-Content (Join-Path $Root "requirements\piper-voices-weak.txt") | Where-Object { $_ -and -not $_.StartsWith("#") } |
    ForEach-Object { ($_ -split "\s+")[0] }
foreach ($lang in ($Languages -split ",")) {
    $voices = $lock | ForEach-Object { ($_ -split "\s+")[0] } | Where-Object { $_ -match "^${lang}_[A-Z]{2}-" }
    if (-not $voices) { throw "No pinned voice for ${lang}: run scripts/pin-piper-voices.sh $lang first" }
    $good = $voices | Where-Object { $_ -notmatch "-(x_)?low$" -and $_ -notin $weak }
    if (-not $good) { $good = $voices }  # nothing but weak voices: all of them, sooner than none
    foreach ($v in $good) { & (Join-Path $PSScriptRoot "download-piper-voice.ps1") $v }
}
