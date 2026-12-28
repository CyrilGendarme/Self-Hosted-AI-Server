<#
One-command install of JARVIS on Windows. Safe to run again: it keeps what is already done
(.env values, database password, API keys, engines, models) and only adds what is missing.
Every version it installs is pinned (versions.env, requirements\, compose.yaml, Dockerfile).

  powershell -ExecutionPolicy Bypass -File .\install.ps1            asks at each optional step
  powershell -ExecutionPolicy Bypass -File .\install.ps1 -Yes       defaults everywhere, no questions
  powershell -ExecutionPolicy Bypass -File .\install.ps1 -Offline   from an offline bundle (scripts\bundle.ps1)

Options:
  -Yes                        accept the defaults below without asking
  -Ollama native|docker|skip  Ollama app on Windows (default; uses the GPU), in a container
                              (CPU only), or not installed here
  -Model NAME                 Ollama model to pull (default qwen3:4b-instruct, ~2.5 GB); -NoPull to skip
  -ModelTier small|balanced|powerful  preset: qwen3:1.7b, qwen3:4b-instruct, or qwen3:14b
  -ModelTier writer-small|writer      natural French and English writing: gemma4:e4b (~6.6 GB),
                              or gemma4:26b (~18 GB; MoE, fast on a CPU with 24 GB+ of RAM)
  -ComfyUI | -NoComfyUI       install ComfyUI for images and video (default: yes)
  -Gpu cpu|nvidia|directml|amd|intel   PyTorch build for ComfyUI (default: detected)
  -Video                      also the AnimateDiff nodes and motion model (~1.8 GB)
  -Storyboard                 also Qwen-Image 2.1 Turbo (~17 GB; same character from scene to scene,
                              transparent images, /api/v1/storyboards); implies -Video
  -Music                      also ACE-Step 1.5 Turbo (~10 GB; background music and songs, /api/v1/music)
  -VideoWan                   also Wan 2.2 TI2V 5B (~18 GB; video from text, or a video profile's character
                              animated; a GPU with 8 GB or more)
  -NoModels                   don't download the SD 1.5 checkpoint (~2 GB)
  -NoService                  don't start ComfyUI at each logon (scheduled task)
  -Voice NAME[,NAME]          Piper voices (default en_US-kristin-medium); -NoVoice
  -VoiceLanguages en,fr       also the good pinned Piper voices of these languages (en+fr: 27, ~2.0 GB)
  -BundledPostgres            use the bundled Postgres (default on a new install)
  -SharedPostgres DIR         use the shared Postgres of standalone-postgresql-container in DIR
  -Offline [-OfflineDir DIR]  install from an offline bundle (default DIR: .\offline)
  -Upgrade                    move engines to the versions of versions.env (scripts\upgrade.ps1)
  -NoStart                    configure and install only, don't start the containers
  -NoTest                     skip the smoke test at the end
#>
param(
    [switch]$Yes,
    [ValidateSet("", "native", "docker", "skip")][string]$Ollama = "",
    [string]$Model = "",
    [ValidateSet("", "small", "balanced", "powerful", "writer-small", "writer")][string]$ModelTier = "",
    [switch]$NoPull,
    [switch]$ComfyUI,
    [switch]$NoComfyUI,
    [ValidateSet("", "cpu", "nvidia", "directml", "amd", "intel")][string]$Gpu = "",
    [switch]$Video,
    [switch]$Storyboard,
    [switch]$Music,
    [switch]$VideoWan,
    [switch]$NoModels,
    [switch]$NoService,
    [string[]]$Voice = @(),
    [string[]]$VoiceLanguages = @(),
    [switch]$NoVoice,
    [switch]$BundledPostgres,
    [string]$SharedPostgres = "",
    [switch]$Offline,
    [string]$OfflineDir = "",
    [switch]$Upgrade,
    [switch]$NoStart,
    [switch]$NoTest
)
$bundleDir = $OfflineDir   # lib.ps1 sets $OfflineDir from JARVIS_OFFLINE_DIR
. (Join-Path $PSScriptRoot "scripts\lib.ps1")
if ($Model -and $ModelTier) { throw "-Model and -ModelTier cannot be used together" }
$S = Join-Path $Root "scripts"
$ComfyDir = Join-Path $Engines "ComfyUI"
$global:JarvisYes = [bool]$Yes
function Step($n, $text) { Write-Host ""; Write-Host "[$n] $text" -ForegroundColor White }

$pull = $null
if ($Offline -or $bundleDir) {
    if (-not $bundleDir) { $bundleDir = Join-Path $Root "offline" }
    if (-not (Test-Path (Join-Path $bundleDir "manifest.env"))) { throw "$bundleDir is not an offline bundle (no manifest.env): scripts\bundle.ps1 makes one" }
    $bundleDir = (Resolve-Path $bundleDir).Path
    $B = @{}
    foreach ($line in Get-Content (Join-Path $bundleDir "manifest.env")) { if ($line -match '^([A-Z0-9_]+)=(.*)$') { $B[$Matches[1]] = $Matches[2].Trim() } }
    if ($B.BUNDLE_TARGET -ne "windows") { throw "This bundle is for $($B.BUNDLE_TARGET), not Windows" }
    $env:JARVIS_OFFLINE_DIR = $bundleDir; $OfflineDir = $bundleDir
    if (-not $Gpu -and $B.BUNDLE_GPU) { $Gpu = $B.BUNDLE_GPU }
    if ($B.BUNDLE_VIDEO -eq "1") { $Video = [switch]$true }
    if ($B.BUNDLE_STORYBOARD -eq "1") { $Storyboard = [switch]$true }
    if ($B.BUNDLE_SD15 -eq "0") { $NoModels = [switch]$true }
    if (-not $B.BUNDLE_GPU -and -not $ComfyUI) { $NoComfyUI = [switch]$true }
    $pull = $false
}

# --- 1. Prerequisites ----------------------------------------------------------------------
Step 1 "Prerequisites"
& "$S\check-system.ps1" | ForEach-Object { "  $_" }
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "Docker Desktop required: winget install Docker.DockerDesktop (WSL2 backend), then start it"
}
Quiet { docker info } | Out-Null
if ($LASTEXITCODE) { throw "Docker is installed but not running: start Docker Desktop and wait until it is ready" }
$cv = (Quiet { docker compose version --short } | Select-Object -First 1) -replace "^v", ""
if (-not $cv) { throw "Docker Compose not found: update Docker Desktop" }
if ([version]($cv -replace "[^0-9.].*$", "") -lt [version]"2.20") { throw "Docker Compose 2.20 or newer required (found $cv): update Docker Desktop" }
Info "Docker $(docker version --format '{{.Server.Version}}'), Compose $cv"
if ($OfflineDir) {
    Info "Loading the container images of the offline bundle"
    docker load -i (Join-Path $OfflineDir "images.tar"); Check "docker load"
}

# --- 2. Settings (.env) --------------------------------------------------------------------
Step 2 "Settings (.env)"
if (Test-Path $EnvFile) { Info "Keeping the existing .env" }
else { Write-EnvLines (Get-Content (Join-Path $Root ".env.example")); Info "Created .env from .env.example" }
foreach ($d in "data\outputs", "models\piper", "models\whisper", "models\kokoro") { New-Item -ItemType Directory -Force (Join-Path $Root $d) | Out-Null }
$wm = Get-EnvValue "JARVIS_WHISPER_MODEL"
if (-not $wm -or $wm -eq "small") { Set-EnvValue "JARVIS_WHISPER_REVISION" $V.WHISPER_SMALL_REVISION }
if ($OfflineDir) {
    $overlay = Join-Path $OfflineDir "compose.offline.yaml"
    if ($overlay.StartsWith("$Root\")) { $overlay = $overlay.Substring($Root.Length + 1) -replace "\\", "/" }
    Add-EnvItem "COMPOSE_FILE" $overlay ";"
    Set-EnvValue "HF_HUB_OFFLINE" "1"
    Info "Offline: images from the bundle only, no Hugging Face access from the containers"
}

# --- 3. Database ---------------------------------------------------------------------------
Step 3 "Database"
$url = Get-EnvValue "JARVIS_DATABASE_URL"
$dbMode = if ($SharedPostgres) { "shared" } elseif ($BundledPostgres) { "bundled" }
          elseif (-not $url -or $url -match "CHANGE_ME" -or $url -match "@db:") { "bundled" } else { "external" }
switch ($dbMode) {
    "bundled" {
        $pw = Get-EnvValue "JARVIS_DB_PASSWORD"
        if (-not $pw) {
            Push-Location $Root
            $project = (Quiet { docker compose config } | Select-String "^name: (.+)$" | Select-Object -First 1).Matches.Groups[1].Value
            Pop-Location
            if ($project -and (Quiet { docker volume ls -q --filter "name=^${project}_postgres_data$" })) {
                Warn "A bundled Postgres volume exists but .env has no JARVIS_DB_PASSWORD: if it fails to connect, remove the volume (docker compose down -v) or restore the old password"
            }
            $pw = New-Secret; Set-EnvValue "JARVIS_DB_PASSWORD" $pw; Info "Generated the database password"
        }
        Set-EnvValue "JARVIS_DATABASE_URL" "postgresql+psycopg://jarvis:${pw}@db:5432/jarvis"
        Add-EnvItem "COMPOSE_PROFILES" "db" ","
        Remove-EnvItem "COMPOSE_FILE" "compose.shared-postgres.yaml" ";"
        Info "Bundled Postgres (container jarvis-db, volume postgres_data)"
    }
    "shared" {
        if (-not (Test-Path $SharedPostgres -PathType Container)) { throw "Not a folder: $SharedPostgres" }
        $net = Get-EnvValue "SHARED_NETWORK"; if (-not $net) { $net = "vps_microservices" }
        Quiet { docker network inspect $net } | Out-Null
        if ($LASTEXITCODE) { throw "Docker network $net not found: start the shared Postgres first (or set SHARED_NETWORK in .env)" }
        & "$S\register-postgres-db.ps1" -PostgresDir $SharedPostgres
        Add-EnvItem "COMPOSE_FILE" "compose.shared-postgres.yaml" ";"
        Remove-EnvItem "COMPOSE_PROFILES" "db" ","
        Info "Shared Postgres on network $net"
    }
    "external" {
        Remove-EnvItem "COMPOSE_PROFILES" "db" ","
        Info "Keeping the external database of .env (...@$($url.Split('@')[-1])); -BundledPostgres to switch"
    }
}

# --- 4. Ollama (LLM) -----------------------------------------------------------------------
Step 4 "Ollama (LLM)"
$modelSize = "model-dependent size"
if ($ModelTier) {
    switch ($ModelTier) {
        "small" { $Model = "qwen3:1.7b"; $modelSize = "~1.4 GB" }
        "balanced" { $Model = "qwen3:4b-instruct"; $modelSize = "~2.5 GB" }
        "powerful" { $Model = "qwen3:14b"; $modelSize = "~9.3 GB" }
        "writer-small" { $Model = "gemma4:e4b"; $modelSize = "~6.6 GB" }
        "writer" { $Model = "gemma4:26b"; $modelSize = "~18 GB" }
    }
} else {
    if (-not $Model) { $Model = Get-EnvValue "JARVIS_OLLAMA_DEFAULT_MODEL" }
    if (-not $Model) { $Model = $V.OLLAMA_DEFAULT_MODEL }
    switch ($Model) {
        "qwen3:1.7b" { $modelSize = "~1.4 GB" }
        "qwen3:4b-instruct" { $modelSize = "~2.5 GB" }
        "qwen3:14b" { $modelSize = "~9.3 GB" }
        "gemma4:e4b" { $modelSize = "~6.6 GB" }
        "gemma4:26b" { $modelSize = "~18 GB" }
    }
}
$ollamaExe = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
if (-not $Ollama) {
    # Keep the current choice on a re-run / upgrade
    if ((Get-Command ollama -ErrorAction SilentlyContinue) -or (Test-Path $ollamaExe)) { $Ollama = "native" }
    elseif ((Get-EnvValue "COMPOSE_PROFILES").Split(",") -contains "ollama") { $Ollama = "docker" }
    elseif ($OfflineDir -and -not (Test-Path (Join-Path $OfflineDir "files\OllamaSetup-$($V.OLLAMA_VERSION).exe"))) { $Ollama = "docker" }
    elseif (Ask "Install the Ollama app on Windows ('n' = run it in Docker, CPU only)?" $true) { $Ollama = "native" }
    else { $Ollama = "docker" }
}
if ($null -eq $pull) { $pull = $false; if ($Ollama -ne "skip" -and -not $NoPull) { $pull = Ask "Pull the model $Model ($modelSize)?" $true } }
Set-EnvValue "JARVIS_OLLAMA_DEFAULT_MODEL" $Model
switch ($Ollama) {
    "native" {
        Remove-EnvItem "COMPOSE_PROFILES" "ollama" ","
        if ((Get-EnvValue "JARVIS_OLLAMA_URL") -eq "http://ollama:11434") { Set-EnvValue "JARVIS_OLLAMA_URL" "http://host.docker.internal:11434" }
        $bundled = Join-Path $Root "models\ollama\models"
        if ($OfflineDir -and (Test-Path $bundled)) {
            # Models of the bundle: point the Ollama app at them (user setting, read at its start)
            [Environment]::SetEnvironmentVariable("OLLAMA_MODELS", $bundled, "User"); $env:OLLAMA_MODELS = $bundled
            Info "OLLAMA_MODELS = $bundled (models of the bundle)"
        }
        $a = @{ Model = $Model; Upgrade = [bool]$Upgrade }
        if ($pull) { $a.Pull = $true } else { $a.NoPull = $true }
        & "$S\install-ollama.ps1" @a
    }
    "docker" {
        Add-EnvItem "COMPOSE_PROFILES" "ollama" ","
        Set-EnvValue "JARVIS_OLLAMA_URL" "http://ollama:11434"
        Info "Ollama in Docker (container jarvis-ollama, models in .\models\ollama)"
    }
    "skip" { Info "Skipped: JARVIS_OLLAMA_URL in .env says where Ollama runs" }
}

# --- 5. ComfyUI (images, video) ------------------------------------------------------------
Step 5 "ComfyUI (images, video)"
$comfy = if ($ComfyUI) { $true } elseif ($NoComfyUI) { $false }
         elseif (Test-Path "$ComfyDir\venv\Scripts\python.exe") { $true }
         else { Ask "Install ComfyUI for images and video (PyTorch, several GB)?" $true }
$gpuFile = Join-Path $ComfyDir ".jarvis-gpu"
$commitFile = Join-Path $ComfyDir ".jarvis-commit"
if ($comfy) {
    if (-not $Gpu -and (Test-Path $gpuFile)) { $Gpu = (Get-Content $gpuFile).Trim() }
    if (-not $Gpu) {
        $names = (Get-CimInstance Win32_VideoController | ForEach-Object Name) -join " "
        $Gpu = if ($names -match "NVIDIA") { "nvidia" } elseif ($names -match "Arc") { "intel" }
               elseif ($names -match "AMD|Radeon") { "directml" } else { "cpu" }
    }
    if (Test-Path "$ComfyDir\custom_nodes\ComfyUI-AnimateDiff-Evolved") { $Video = [switch]$true }
    if (Test-Path (Join-Path "$ComfyDir\models" ($V.QWEN21_UNET_FILE -replace "/", "\"))) { $Storyboard = [switch]$true }  # re-run: keep it
    if ($Storyboard) { $Video = [switch]$true }
    if (Test-Path (Join-Path "$ComfyDir\models" (($V.ACE15_UNET_FILE -replace "^split_files/", "") -replace "/", "\"))) { $Music = [switch]$true }
    if (Test-Path (Join-Path "$ComfyDir\models" (($V.WAN22_UNET_FILE -replace "^split_files/", "") -replace "/", "\"))) { $VideoWan = [switch]$true }
    $installed = (Test-Path "$ComfyDir\venv\Scripts\python.exe") -and (Test-Path $gpuFile) -and ((Get-Content $gpuFile).Trim() -eq $Gpu) -and
                 (Test-Path $commitFile) -and ((Get-Content $commitFile).Trim() -eq $V.COMFYUI_COMMIT) -and
                 (-not $Video -or (Test-Path "$ComfyDir\custom_nodes\ComfyUI-AnimateDiff-Evolved"))
    if ($installed) { Info "ComfyUI $($V.COMFYUI_VERSION) already installed in $ComfyDir ($Gpu)" }
    else { & "$S\install-comfyui.ps1" -Gpu $Gpu -Video:$Video }
    if (-not $NoModels) {
        $models = @("sd15"); if ($Video) { $models += "animatediff" }; if ($Storyboard) { $models += "qwen21" }
        if ($Music) { $models += "ace15" }
        if ($VideoWan) { $models += "wan22" }
        & "$S\download-comfy-models.ps1" $models
    }
} else { Info "Skipped" }

# --- 6. Piper voices (text to speech) ------------------------------------------------------
Step 6 "Piper voices"
if ($NoVoice) { Info "Skipped" }
else {
    if (-not $Voice) { $Voice = @(Get-EnvValue "JARVIS_PIPER_DEFAULT_VOICE") | Where-Object { $_ }
        # Not offered (its licence): another default
        if ($Voice -and -not (Test-VoiceOffered $Voice[0])) { $Voice = $null; Set-EnvValue "JARVIS_PIPER_DEFAULT_VOICE" "en_US-kristin-medium" }
    }
    if (-not $Voice) { $Voice = @("en_US-kristin-medium") }
    foreach ($v in $Voice) { & "$S\download-piper-voice.ps1" $v }
    if ($VoiceLanguages) { & "$S\download-piper-voices.ps1" @VoiceLanguages }
    $piper = Join-Path $Root "models\piper"
    if (-not (Test-Path "$piper\$(Get-EnvValue 'JARVIS_PIPER_DEFAULT_VOICE').onnx")) { Set-EnvValue "JARVIS_PIPER_DEFAULT_VOICE" $Voice[0] }
}

if ($NoStart) {
    Info "Installed. Start with: docker compose up -d --build   (then .\scripts\create-key.ps1 admin -Admin)"
    exit 0
}

# --- 7. Start ------------------------------------------------------------------------------
Step 7 "Start JARVIS"
Push-Location $Root
try {
    if ($OfflineDir) { docker compose up -d --no-build } else { docker compose up -d --build }
    Check "docker compose up"
    $port = Get-EnvValue "JARVIS_PORT"; if (-not $port) { $port = "18000" }
    $base = "http://127.0.0.1:$port"
    Info "Waiting for the API on $base"
    $ok = $false
    for ($i = 0; $i -lt 90 -and -not $ok; $i++) { $ok = Test-Url "$base/health"; if (-not $ok) { Start-Sleep 2 } }
    if (-not $ok) { docker compose ps; docker compose logs --tail 30 api; throw "The API did not start (logs above)" }
    Info "API online: $base/docs"
    if ($Ollama -eq "docker" -and $pull) {
        Info "Pulling $Model into the Ollama container"
        docker compose exec -T ollama ollama pull $Model; Check "ollama pull"
    }
    if (-not $OfflineDir -and (Get-EnvValue "JARVIS_WHISPER_MODEL") -eq "small") { & "$S\download-whisper-model.ps1" }
    if ($comfy) {
        $task = Get-ScheduledTask -TaskName "JARVIS ComfyUI" -ErrorAction SilentlyContinue
        if ($task) {
            if ($Upgrade) { Stop-ScheduledTask -TaskName "JARVIS ComfyUI"; Start-ScheduledTask -TaskName "JARVIS ComfyUI"; Info "ComfyUI task restarted" }
            else { Info "ComfyUI runs from the 'JARVIS ComfyUI' logon task" }
        } elseif (Test-Url "http://127.0.0.1:8188/system_stats") { Info "ComfyUI already running on 127.0.0.1:8188" }
        elseif (-not $NoService -and (Ask "Start ComfyUI at each logon (scheduled task, no admin needed)?" $true)) {
            & "$S\comfyui-service.ps1" install
        } else {
            $shell = (Get-Process -Id $PID).Path
            Start-Process $shell -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$S\start-comfyui.ps1`"" -WindowStyle Minimized
            Info "ComfyUI started in a minimized window, until the next reboot"
        }
        Info "Waiting for ComfyUI on http://127.0.0.1:8188"
        for ($i = 0; $i -lt 90; $i++) { if (Test-Url "http://127.0.0.1:8188/system_stats") { break }; Start-Sleep 2 }
    }

    # --- 8. Admin key and check --------------------------------------------------------------
    Step 8 "Admin key and check"
    $key = ""; $checkKey = ""
    $keys = docker compose exec -T api python -m jarvis.cli list-keys; Check "list-keys"
    if ($keys | Select-String "^admin ") {
        Info "An 'admin' key exists already. Keys for apps: .\scripts\create-key.ps1 <name>"
        if (-not $NoTest) {  # re-run: check with a temporary key, revoked right after
            $checkKey = "install-check-" + (New-Secret).Substring(0, 8)
            $out = docker compose exec -T api python -m jarvis.cli create-key $checkKey; Check "create-key"
            $key = ([regex]::Match(($out -join "`n"), "jv_[A-Za-z0-9_-]+")).Value
        }
    } else {
        $out = docker compose exec -T api python -m jarvis.cli create-key admin --admin; Check "create-key"
        $key = ([regex]::Match(($out -join "`n"), "jv_[A-Za-z0-9_-]+")).Value
        Write-Host ""; Write-Host "  Admin API key (shown once, keep it somewhere safe):"; Write-Host ""
        Write-Host "    $key" -ForegroundColor Green; Write-Host ""
    }
    if (-not $NoTest -and $key) {
        try { & "$S\smoke-test.ps1" -Key $key -Base $base } catch { Warn "Smoke test failed: $_" }
    }
    if ($checkKey) { docker compose exec -T api python -m jarvis.cli revoke-key $checkKey | Out-Null }
} finally { Pop-Location }

Write-Host ""
Info "JARVIS is installed"
Write-Host "  API and docs    $base/docs"
Write-Host "  New app key     .\scripts\create-key.ps1 my-app"
Write-Host "  Containers      docker compose ps | logs -f | down"
Write-Host "  Upgrade         .\scripts\upgrade.ps1          Uninstall   .\scripts\uninstall.ps1"
