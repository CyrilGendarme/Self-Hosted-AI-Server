<#
Removes JARVIS from this machine. By default it stops and removes the containers and the
ComfyUI logon task but keeps your data (database, outputs, models, engines, .env), so a new
install.ps1 brings everything back. -Purge deletes those too.
  .\scripts\uninstall.ps1 [-Purge] [-Yes]
    -Purge  also delete: database and Redis volumes (jobs, API keys), images, data\outputs,
            models\, engines\ (ComfyUI), .env. Ollama itself stays (Settings > Apps to remove it).
#>
param([switch]$Purge, [switch]$Yes)
. (Join-Path $PSScriptRoot "lib.ps1")
if ($Purge) {
    Warn "This deletes the database (jobs, API keys), outputs, models, ComfyUI and .env in $Root"
    if (-not $Yes -and (Read-Host "Type 'delete' to confirm") -ne "delete") { throw "Cancelled" }
}
if (Get-ScheduledTask -TaskName "JARVIS ComfyUI" -ErrorAction SilentlyContinue) { & "$PSScriptRoot\comfyui-service.ps1" remove }
Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" | Where-Object { $_.CommandLine -like "*ComfyUI*main.py*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Info "Stopped ComfyUI" }
Push-Location $Root
try {
    if (Test-Path $EnvFile) {
        Info "Stopping and removing the containers"
        if ($Purge) { docker compose --profile db --profile ollama down -v --rmi local; Quiet { docker image rm jarvis-api:latest jarvis-audio:latest } | Out-Null }
        else { docker compose --profile db --profile ollama down }
    }
} finally { Pop-Location }
if ($Purge) {
    Info "Deleting data, models, engines and .env"
    foreach ($p in (Join-Path $Root "data\outputs"), $Engines) { if (Test-Path $p) { Remove-Item -Recurse -Force $p } }
    Get-ChildItem (Join-Path $Root "models") -Recurse -File | Where-Object { $_.Name -ne ".gitkeep" } | Remove-Item -Force
    if (Test-Path $EnvFile) { Remove-Item $EnvFile }
    Info "Purged. The repository files are still here; delete the folder to remove everything."
} else {
    Info "Containers removed; data kept (volumes, data\, models\, engines\, .env). install.ps1 restores it."
}
if ([Environment]::GetEnvironmentVariable("OLLAMA_MODELS", "User") -like "$Root*") {
    [Environment]::SetEnvironmentVariable("OLLAMA_MODELS", $null, "User"); Info "Removed the OLLAMA_MODELS setting"
}
