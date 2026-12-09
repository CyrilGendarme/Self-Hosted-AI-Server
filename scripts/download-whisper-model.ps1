<#
Downloads the Whisper model of .env (JARVIS_WHISPER_MODEL, default small, ~460 MB) into
models\whisper at its pinned revision, so the first transcription does not wait for it.
Runs in the audio worker image (built by docker compose): no Python needed on the host.
  .\scripts\download-whisper-model.ps1 [model]
#>
param([string]$Model = "")
. (Join-Path $PSScriptRoot "lib.ps1")
if (-not $Model) { $Model = Get-EnvValue "JARVIS_WHISPER_MODEL" }
if (-not $Model) { $Model = "small" }
$rev = if ($Model -eq "small") { $V.WHISPER_SMALL_REVISION } else { "" }
Quiet { docker image inspect jarvis-audio:latest } | Out-Null
if ($LASTEXITCODE) { throw "Image jarvis-audio not built yet: docker compose build worker-audio" }
$dir = Join-Path $Root "models\whisper"
New-Item -ItemType Directory -Force $dir | Out-Null
Info "Whisper $Model $rev -> models\whisper"
docker run --rm -e HOME=/tmp -e "M=$Model" -e "REV=$rev" -v "${dir}:/models/whisper" jarvis-audio:latest `
    python -c "import os; from faster_whisper.utils import download_model; print(download_model(os.environ['M'], cache_dir='/models/whisper', revision=os.environ['REV'] or None))"
Check "Whisper download"
