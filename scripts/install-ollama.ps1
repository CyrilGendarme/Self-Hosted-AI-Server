<#
Installs Ollama for Windows at the version pinned in versions.env: the release's OllamaSetup.exe,
checksum-verified, installed silently for your user. It listens on 127.0.0.1:11434; Docker
Desktop forwards host.docker.internal to it, so nothing is exposed on the LAN.
  .\scripts\install-ollama.ps1 [-Model qwen3:4b] [-Pull | -NoPull] [-Upgrade]
    -Upgrade  reinstall when the installed version differs from versions.env
Offline (JARVIS_OFFLINE_DIR): OllamaSetup.exe comes from the bundle.
#>
param([string]$Model = "", [switch]$Pull, [switch]$NoPull, [switch]$Upgrade)
. (Join-Path $PSScriptRoot "lib.ps1")
if (-not $Model) { $Model = $V.OLLAMA_DEFAULT_MODEL }
$ver = $V.OLLAMA_VERSION
$exeDir = Join-Path $env:LOCALAPPDATA "Programs\Ollama"
if (-not (Get-Command ollama -ErrorAction SilentlyContinue) -and (Test-Path "$exeDir\ollama.exe")) { $env:Path = "$exeDir;$env:Path" }
$have = ""
if (Get-Command ollama -ErrorAction SilentlyContinue) { $have = ([regex]::Match(((Quiet { ollama --version }) -join " "), "\d+\.\d+\.\d+")).Value }
if (-not $have -or ($Upgrade -and $have -ne $ver)) {
    $setup = Join-Path $Engines "downloads\OllamaSetup-$ver.exe"
    Get-PinnedFile "https://github.com/ollama/ollama/releases/download/v$ver/OllamaSetup.exe" $setup $V.OLLAMA_WINDOWS_SETUP_SHA256
    Info "Installing Ollama $ver (silent)"
    $p = Start-Process $setup -ArgumentList "/VERYSILENT", "/NORESTART", "/SUPPRESSMSGBOXES" -Wait -PassThru
    if ($p.ExitCode) { throw "OllamaSetup.exe failed (exit code $($p.ExitCode))" }
    $env:Path = "$exeDir;$env:Path"
} elseif ($have -ne $ver) { Warn "Ollama $have installed, versions.env pins $ver (-Upgrade, or .\scripts\upgrade.ps1)" }
if (-not (Test-Url "http://127.0.0.1:11434/api/version")) {
    $app = Join-Path $exeDir "ollama app.exe"
    if (Test-Path $app) { Start-Process $app } else { Start-Process ollama -ArgumentList "serve" -WindowStyle Hidden }
    for ($i = 0; $i -lt 30 -and -not (Test-Url "http://127.0.0.1:11434/api/version"); $i++) { Start-Sleep 1 }
}
ollama --version
if (-not $Pull -and -not $NoPull) { $Pull = (Read-Host "Pull model $Model now? (~2.5 GB for qwen3:4b) [y/N]") -match "^[Yy]" }
if ($Pull -and -not $NoPull) { ollama pull $Model; Check "ollama pull" } else { "Later: ollama pull $Model" }
