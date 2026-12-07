<#
Installs Ollama for Windows (winget). It listens on 127.0.0.1:11434; Docker Desktop forwards
host.docker.internal to it, so nothing is exposed on the LAN.
  .\scripts\install-ollama.ps1 [-Model qwen3:4b]
#>
param([string]$Model = "qwen3:4b")
$ErrorActionPreference = "Stop"
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        winget install --id Ollama.Ollama -e --accept-package-agreements
        $env:Path = [Environment]::GetEnvironmentVariable("Path", "User") + ";" + $env:Path
    } else {
        throw "winget not found: install Ollama from https://ollama.com/download/windows"
    }
}
ollama --version
$yn = Read-Host "Pull model $Model now? (~2.5 GB for qwen3:4b) [y/N]"
if ($yn -match "^[Yy]") { ollama pull $Model } else { "Later: ollama pull $Model" }
