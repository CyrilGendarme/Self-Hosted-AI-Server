<#
An AI server of a JARVIS fleet, on Windows: installs only the engines and models chosen here, joins
the hub of a join code (made on the hub: scripts/fleet-hub.sh add-worker NAME) and runs its jobs.
The same options as scripts/fleet-worker.sh. Docker Desktop optional (workers then run as processes
of a Python 3.12 virtualenv; Python 3.12 is installed with winget when missing).

  .\scripts\fleet-worker.ps1 install -Join CODE [what it offers]
      -Join CODE | -JoinFile FILE  the hub's join code for this server (its name comes with it);
                                   a code of another hub moves this server to that hub
    Chat (Ollama):
      -Llm MODELS              Ollama models, comma-separated (e.g. qwen3:14b,qwen3:4b-instruct);
                               "default" = the hub's default model
      -LlmMax N                chats at once (default 1)
      -Ollama native|docker    Ollama for Windows (default; GPU when it has one) or in Docker (CPU)
    Images and video (ComfyUI):
      -Images sd15,sdxl        image models: SD 1.5 (~2 GB; generate + edit), SDXL (~6.5 GB)
      -Video                   AnimateDiff video (SD 1.5 + ~1.8 GB)
      -Storyboard              Qwen-Image 2.1 Turbo (~17 GB; storyboards, qwen21 templates)
      -Music                   ACE-Step 1.5 Turbo (~10 GB; background music and songs, ace15_music)
      -VideoWan                Wan 2.2 TI2V 5B (~18 GB; video from text or a profile's character, wan22_5b)
      -Gpu cpu|nvidia|directml|amd|intel  PyTorch build (default: the installed one, else cpu)
      -ComfyMax N              ComfyUI jobs at once (default 1: one GPU)
      -Raw                     also raw ComfyUI workflows (admin keys)
    Speech:
      -Tts                     text to speech: the hub's default Piper voice, Kokoro on first use
      -Voice NAME[,NAME]       more Piper voices
      -VoiceLanguages en,fr    every pinned Piper voice of these languages
      -Stt                     speech to text (the hub's Whisper model, downloaded on first use)
      -Clone                   voice cloning (Chatterbox, 23 languages): heavy, ~3 GB of models and
                               PyTorch, slow on CPU; reference voices in models\chatterbox-voices
      -Studio                  studio voices (Pocket TTS, Qwen3-TTS, VoxCPM2, Ming-3.0): higher quality,
                               1 to 7 times the length of the audio, 3 to 12 GB of memory, no GPU
    Other:
      -Mode auto|docker|process  how workers run (default auto: Docker when usable)
      -Yes                     no questions
  .\scripts\fleet-worker.ps1 status    this server's state as the hub sees it
  .\scripts\fleet-worker.ps1 check     tunnel, hub version, engines, what would be offered
  .\scripts\fleet-worker.ps1 stop      leaves the fleet (running jobs finish first)
  .\scripts\fleet-worker.ps1 drain     takes no new job, leaves once its running jobs are done (no time limit)
  .\scripts\fleet-worker.ps1 start     joins again
  .\scripts\fleet-worker.ps1 leave     stops and removes the scheduled task (engines and models stay)
The agent is kept running by a scheduled task of your user (every 5 minutes and at logon:
"JARVIS fleet agent"), the Windows counterpart of the cron entry on Linux.
#>
param(
    [Parameter(Position = 0)][ValidateSet("install", "status", "check", "stop", "drain", "start", "leave", "help")][string]$Command = "help",
    [string]$Join = "", [string]$JoinFile = "",
    [string]$Llm = "", [int]$LlmMax = 1, [ValidateSet("native", "docker")][string]$Ollama = "native",
    [string]$Images = "", [switch]$Video, [switch]$Storyboard, [switch]$Music, [switch]$VideoWan,
    [ValidateSet("", "cpu", "nvidia", "directml", "amd", "intel")][string]$Gpu = "", [int]$ComfyMax = 1, [switch]$Raw,
    [switch]$Tts, [string[]]$Voice = @(), [string]$VoiceLanguages = "", [switch]$Stt, [switch]$Clone, [switch]$Studio,
    [ValidateSet("auto", "docker", "process")][string]$Mode = "auto",
    [switch]$Yes
)
. (Join-Path $PSScriptRoot "lib.ps1")
$S = $PSScriptRoot
$Agent = Join-Path $Root "fleet\jarvis_node.py"
$State = if ($env:JARVIS_NODE_STATE) { $env:JARVIS_NODE_STATE } else { Join-Path $HOME ".jarvis-node" }
$TaskName = "JARVIS fleet agent"
if ($Yes) { $global:JarvisYes = $true }

function Step($n, $text) { Write-Host "`n[$n] $text" -ForegroundColor White }
function Show-Usage { (Get-Content $PSCommandPath -TotalCount 40 | Select-Object -Skip 1 | Where-Object { $_ -ne "#>" }) -join "`n" | Write-Host }

# Python 3.12: the agent and the workers' virtualenv (Kokoro has no wheel for 3.13 yet)
function Get-Python {
    $exe = Quiet { py -3.12 -c "import sys; print(sys.executable)" }
    if (-not $LASTEXITCODE -and $exe) { return ($exe | Select-Object -Last 1).Trim() }
    if (-not (Ask "Python 3.12 not found: install it with winget (your user only)?" $true)) {
        throw "Python 3.12 required: winget install Python.Python.3.12 --scope user"
    }
    winget install --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements --disable-interactivity
    Check "winget install Python 3.12"
    $exe = Quiet { py -3.12 -c "import sys; print(sys.executable)" }
    if ($LASTEXITCODE -or -not $exe) { throw "Python 3.12 installed but not found by py -3.12: open a new terminal and run again" }
    return ($exe | Select-Object -Last 1).Trim()
}

function Get-ConfigPath {
    foreach ($f in "jarvis_node.toml", "jarvis_node.json") { $p = Join-Path $State $f; if (Test-Path $p) { return $p } }
    throw "Not set up: .\scripts\fleet-worker.ps1 install -Join CODE ..."
}

function Get-AgentPython {
    $cfg = Get-ConfigPath
    $py = $null
    if ($cfg.EndsWith(".toml")) {
        $m = Select-String -Path $cfg -Pattern '^\s*python\s*=\s*"(.*)"' | Select-Object -First 1
        if ($m) { $py = $m.Matches[0].Groups[1].Value -replace '\\\\', '\' }
    }
    if (-not $py -or -not (Test-Path $py)) { $py = Get-Python }
    return $py
}

function Set-AgentTask($python, $config) {
    $pythonw = Join-Path (Split-Path $python) "pythonw.exe"
    if (-not (Test-Path $pythonw)) { $pythonw = $python }
    $action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$Agent`" ensure -c `"$config`"" -WorkingDirectory $Root
    $every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
    $logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $every, $logon -Settings $settings `
        -Principal $principal -Description "Keeps the JARVIS fleet agent running (fleet/jarvis_node.py ensure)" -Force | Out-Null
}

function Remove-AgentTask {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false }
}

function Invoke-Install {
    if (-not $Join -and -not $JoinFile) { throw "-Join CODE: made on the hub with scripts/fleet-hub.sh add-worker NAME" }
    # What ComfyUI needs: models to download, templates to offer
    $models = [Collections.Generic.List[string]]::new(); $templates = [Collections.Generic.List[string]]::new()
    foreach ($m in ($Images -split "," | Where-Object { $_ })) {
        switch ($m) {
            "sd15" { $models.Add("sd15"); $templates.AddRange([string[]]@("txt2img_sd15", "img2img_sd15")) }
            "sdxl" { $models.Add("sdxl"); $templates.Add("txt2img_sdxl") }
            default { throw "-Images: sd15 and/or sdxl (not $m)" }
        }
    }
    if ($Video) { $models.AddRange([string[]]@("sd15", "animatediff")); $templates.AddRange([string[]]@("animatediff_txt2vid", "animatediff_txt2vid_1080p")) }
    if ($Storyboard) { $models.Add("qwen21"); $templates.AddRange([string[]]@("qwen21", "qwen21_edit")) }
    if ($Music) { $models.Add("ace15"); $templates.Add("ace15_music") }
    if ($VideoWan) { $models.Add("wan22"); $templates.Add("wan22_5b") }
    $models = @($models | Select-Object -Unique); $templates = @($templates | Select-Object -Unique)
    $comfy = $templates.Count -gt 0
    $voices = @($Voice | ForEach-Object { $_ -split "," } | Where-Object { $_ })
    $tts = $Tts -or $voices.Count -or $VoiceLanguages
    if (-not $Llm -and -not $comfy -and -not $tts -and -not $Stt -and -not $Clone -and -not $Studio) {
        throw "Offers nothing: choose -Llm, -Images, -Video, -Storyboard, -Music, -VideoWan, -Tts, -Stt, -Clone and/or -Studio"
    }

    Step 1 "Prerequisites"
    $python = Get-Python
    Info "Python: $python"
    if (-not (Get-Command ssh -ErrorAction SilentlyContinue)) {
        throw "ssh required: Settings > System > Optional features > OpenSSH Client (or: Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0, as administrator)"
    }
    $dockerOk = $false
    if ($Mode -ne "process" -and (Get-Command docker -ErrorAction SilentlyContinue)) {
        $dv = Quiet { docker version --format "{{.Server.Version}}" }
        $dockerOk = -not $LASTEXITCODE -and $dv
    }
    if ($dockerOk) { Info "Docker $dv`: workers run in containers" }
    else {
        if ($Mode -eq "docker") { throw "-Mode docker: Docker not usable here (is Docker Desktop running?)" }
        if ($Ollama -eq "docker") { throw "-Ollama docker needs Docker" }
        Info "No Docker (or -Mode process): workers run as processes"
    }

    Step 2 "Join the hub"
    $joinArgs = @("join", "--state-dir", $State, "--repository", $Root, "--mode", $Mode, "--python", $python,
                  "--ollama-url", "http://127.0.0.1:11434", "--comfyui-url", "http://127.0.0.1:8188")
    $code = $Join
    if ($JoinFile) { $code = (Get-Content $JoinFile -Raw).Trim(); $joinArgs += @("--code-file", (Resolve-Path $JoinFile).Path) }
    else { $joinArgs += @("--code", $code) }
    if ($Llm) {
        if ((",$Llm,") -match ",default,") {   # the hub's default model, from the join code
            $env:JOIN_CODE = $code
            $hubDefault = & $python -c "import os, sys; sys.path.insert(0, sys.argv[1]); import jarvis_node as j; print(j.decode_join(os.environ['JOIN_CODE'])['worker_env'].get('JARVIS_OLLAMA_DEFAULT_MODEL', ''))" (Join-Path $Root "fleet")
            Remove-Item Env:JOIN_CODE
            Check "Join code (above)"
            if (-not $hubDefault) { throw "The hub has no default model: name the models (-Llm qwen3:4b-instruct)" }
            $Llm = (($Llm -split ",") | ForEach-Object { if ($_ -eq "default") { $hubDefault.Trim() } else { $_ } }) -join ","
        }
        $joinArgs += @("--llm", $Llm, "--llm-max", $LlmMax)
    }
    if ($comfy) {
        $joinArgs += @("--comfy-templates", ($templates -join ","), "--comfy-max", $ComfyMax)
        if ($Raw) { $joinArgs += "--raw" }
    }
    if ($tts) { $joinArgs += "--tts" }
    if ($Stt) { $joinArgs += "--stt" }
    if ($Clone) { $joinArgs += "--clone" }
    if ($Studio) { $joinArgs += "--studio" }
    $joinedText = & $python $Agent @joinArgs
    Check "Join code refused (above)"
    $joined = $joinedText | ConvertFrom-Json
    Info "Server $($joined.name) of the hub $($joined.hub): $($joined.config)"

    Step 3 "Chat (Ollama)"
    if (-not $Llm) { Info "Skipped" }
    else {
        $list = @($Llm -split "," | Where-Object { $_ })
        if ($Ollama -eq "native") {
            & (Join-Path $S "install-ollama.ps1") -Model $list[0] -Pull
            foreach ($m in ($list | Select-Object -Skip 1)) { ollama pull $m; Check "ollama pull $m" }
        } else {
            $image = (Select-String -Path (Join-Path $Root "compose.yaml") -Pattern '^\s+image:\s*(ollama/\S+)' | Select-Object -First 1).Matches[0].Groups[1].Value
            $dir = Join-Path $Root "models\ollama"; New-Item -ItemType Directory -Force $dir | Out-Null
            Quiet { docker inspect jarvis-ollama } | Out-Null
            if ($LASTEXITCODE) {
                docker run -d --name jarvis-ollama --restart unless-stopped -p 127.0.0.1:11434:11434 -e OLLAMA_KEEP_ALIVE=30m -v "${dir}:/root/.ollama" $image | Out-Null
                Check "docker run ollama"
            }
            for ($i = 0; $i -lt 30 -and -not (Test-Url "http://127.0.0.1:11434/api/version"); $i++) { Start-Sleep 1 }
            foreach ($m in $list) { docker exec jarvis-ollama ollama pull $m; Check "ollama pull $m" }
        }
        Info "Ollama models: $($list -join ', ')"
    }

    Step 4 "Images and video (ComfyUI)"
    if (-not $comfy) { Info "Skipped" }
    else {
        $cdir = Join-Path $Engines "ComfyUI"
        if (-not $Gpu) { $Gpu = (Get-Content (Join-Path $cdir ".jarvis-gpu") -ErrorAction SilentlyContinue) }
        if (-not $Gpu) { $Gpu = "cpu"; Warn "-Gpu not given: cpu (nvidia, directml, amd or intel for a GPU)" }
        $cargs = @{ Gpu = $Gpu; Python = $python }
        if ($Video -or $Storyboard) { $cargs.Video = $true }
        & (Join-Path $S "install-comfyui.ps1") @cargs
        & (Join-Path $S "download-comfy-models.ps1") $models
        if (Test-Url "http://127.0.0.1:8188/system_stats") { Info "ComfyUI already running" }
        else {
            $log = Join-Path $Engines "comfyui.log"
            Start-Process powershell -WindowStyle Hidden -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                "& '$(Join-Path $S 'start-comfyui.ps1')' *> '$log'"
            Info "ComfyUI started until the next reboot (log: $log; at boot: .\scripts\comfyui-service.ps1)"
        }
        for ($i = 0; $i -lt 90 -and -not (Test-Url "http://127.0.0.1:8188/system_stats"); $i++) { Start-Sleep 2 }
    }

    Step 5 "Speech"
    if ($tts) {
        $default = $joined.worker_env.JARVIS_PIPER_DEFAULT_VOICE
        if (-not $default -or -not (Test-VoiceOffered $default)) { $default = "en_US-kristin-medium" }
        foreach ($v in @($default) + $voices) { & (Join-Path $S "download-piper-voice.ps1") $v }
        if ($VoiceLanguages) { & (Join-Path $S "download-piper-voices.ps1") ($VoiceLanguages -split ",") }
        Info "Kokoro voices: downloaded by the first Kokoro job (models\kokoro)"
    }
    if ($Stt) {
        $w = $joined.worker_env.JARVIS_WHISPER_MODEL; if (-not $w) { $w = "small" }
        Info "Whisper $w`: downloaded by the first transcription (models\whisper)"
    }
    if ($Clone) { Info "Voice cloning: its models (~3.2 GB, models\chatterbox) and packages (PyTorch) come with its first job" }
    if ($Studio) { Info "Studio voices: choose their models in the window (Studio voices page) or with: python fleet/jarvis_node_cli.py studio install qwen (or pocket:fr, voxcpm, ming)" }
    if (-not $tts -and -not $Stt -and -not $Clone -and -not $Studio) { Info "Skipped" }

    Step 6 "Start"
    & $python $Agent check -c $joined.config
    if ($LASTEXITCODE) { Warn "Check failed (above): the agent keeps retrying; logs in $State\logs" }
    Set-AgentTask $python $joined.config
    & $python $Agent ensure -c $joined.config
    Write-Host ""
    Info "Server $($joined.name) works for the hub $($joined.hub)"
    Write-Host "  State     .\scripts\fleet-worker.ps1 status        (on the hub: scripts/fleet-hub.sh workers)"
    Write-Host "  Logs      $State\logs\"
    Write-Host "  Change    run install again with other options; another hub: a join code of that hub"
    Write-Host "  Leave     .\scripts\fleet-worker.ps1 leave"
    Write-Host "  The first job of each kind builds its virtualenv first (a few minutes, logs\agent.log)"
}

switch ($Command) {
    "install" { Invoke-Install }
    "status" { & (Get-AgentPython) $Agent status -c (Get-ConfigPath) }
    "check" { & (Get-AgentPython) $Agent check -c (Get-ConfigPath) }
    "stop" { & (Get-AgentPython) $Agent stop -c (Get-ConfigPath) }
    "start" { $c = Get-ConfigPath; $py = Get-AgentPython; Set-AgentTask $py $c; & $py $Agent ensure --rejoin -c $c }
    "drain" { $c = Get-ConfigPath; $py = Get-AgentPython; & $py $Agent drain -c $c }
    "leave" {
        $c = Get-ConfigPath; Remove-AgentTask; & (Get-AgentPython) $Agent stop -c $c
        Info "Left the fleet. Engines and models stay; to join again: .\scripts\fleet-worker.ps1 start"
    }
    default { Show-Usage }
}
