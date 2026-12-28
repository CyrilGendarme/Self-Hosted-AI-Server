<#
Builds an offline bundle for Windows on a Windows machine with internet and Docker Desktop:
one .tar with this repository and everything the install would download (container images,
ComfyUI sources and Python wheels, models, voices, Whisper, the Ollama app and model), at the
versions pinned here. On the target: tar -xf <bundle>.tar, then install.ps1 -Offline.
(scripts/bundle.sh does the same from Linux, for Linux or Windows targets.)

  .\scripts\bundle.ps1 [-Gpu cpu|nvidia|intel|directml|none] [-Python 3.12] [-Video] [-NoSd15]
                       [-Model qwen3:4b-instruct | -NoModel] [-Voice en_US-kristin-medium,...] [-Out .\dist]
#>
param(
    [ValidateSet("cpu", "nvidia", "intel", "directml", "none")][string]$Gpu = "cpu",
    [ValidatePattern("^3\.(11|12|13|14)$")][string]$Python = "3.12",
    [switch]$Video,
    [switch]$NoSd15,
    [string]$Model = "",
    [switch]$NoModel,
    [string[]]$Voice = @("en_US-kristin-medium"),
    [string]$Out = ""
)
. (Join-Path $PSScriptRoot "lib.ps1")
if (-not $Model -and -not $NoModel) { $Model = $V.OLLAMA_DEFAULT_MODEL }
if (-not $Out) { $Out = Join-Path $Root "dist" }
Quiet { docker info } | Out-Null
if ($LASTEXITCODE) { throw "Docker Desktop must be running (images are saved from it)" }

$name = "jarvis-offline-windows-$Gpu"
$stage = Join-Path $Out $name; $o = Join-Path $stage "offline"
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Force "$o\files", "$o\src", "$stage\models\piper", "$stage\models\whisper", "$stage\data\outputs" | Out-Null
Info "Bundle $name in $stage"

# --- Repository files ----------------------------------------------------------------------
Push-Location $Root
try {
    $files = git ls-files -co --exclude-standard | Where-Object { $_ -notmatch "^(dist|offline)/" }
    Check "git ls-files"
    foreach ($f in $files) {
        $d = Join-Path $stage $f; New-Item -ItemType Directory -Force (Split-Path $d) | Out-Null; Copy-Item $f $d
    }
    $commit = git rev-parse --short HEAD
} finally { Pop-Location }

# --- Container images ----------------------------------------------------------------------
Info "Container images"
docker build -q --target api -t jarvis-api:latest $Root | Out-Null; Check "build api"
docker build -q --target audio -t jarvis-audio:latest $Root | Out-Null; Check "build audio"
$images = @("jarvis-api:latest", "jarvis-audio:latest")
$overlay = @("# Offline bundle: use the loaded images, never pull (added to COMPOSE_FILE by the installer)", "services:")
$svc = ""
foreach ($line in Get-Content (Join-Path $Root "compose.yaml")) {
    if ($line -match "^  ([a-z-]+):$") { $svc = $Matches[1] }
    if ($line -match "image: (\S+@sha256:\S+)") {
        $ref = $Matches[1]; $tag = $ref.Split("@")[0]
        docker pull -q $ref | Out-Null; Check "pull $ref"
        docker tag $ref $tag; $images += $tag
        $overlay += "  ${svc}: { image: $tag, pull_policy: never }"
    }
}
foreach ($s in "api", "worker-llm", "worker-comfy", "worker-audio") { $overlay += "  ${s}: { pull_policy: never }" }
[IO.File]::WriteAllLines("$o\compose.offline.yaml", [string[]]$overlay, (New-Object Text.UTF8Encoding $false))
docker save -o "$o\images.tar" @images; Check "docker save"

# --- Voices and Whisper --------------------------------------------------------------------
foreach ($v in $Voice) { & "$PSScriptRoot\download-piper-voice.ps1" $v; Copy-Item (Join-Path $Root "models\piper\$v.onnx*") "$stage\models\piper\" }
$wm = Get-EnvValue "JARVIS_WHISPER_MODEL"; if (-not $wm) { $wm = "small" }
& "$PSScriptRoot\download-whisper-model.ps1" $wm
Copy-Item -Recurse (Join-Path $Root "models\whisper\*") "$stage\models\whisper\"

# --- Ollama: the app installer and the model (in the Docker layout, used by both modes) ----
Get-PinnedFile "https://github.com/ollama/ollama/releases/download/v$($V.OLLAMA_VERSION)/OllamaSetup.exe" `
    "$o\files\OllamaSetup-$($V.OLLAMA_VERSION).exe" $V.OLLAMA_WINDOWS_SETUP_SHA256
if ($Model) {
    Info "Ollama model $Model"
    $om = Join-Path $stage "models\ollama"; New-Item -ItemType Directory -Force $om | Out-Null
    $img = (Select-String -Path (Join-Path $Root "compose.yaml") -Pattern "image: (ollama/ollama\S+)").Matches[0].Groups[1].Value
    Quiet { docker rm -f jarvis-bundle-ollama } | Out-Null
    docker run -d --name jarvis-bundle-ollama -v "${om}:/root/.ollama" $img | Out-Null; Check "ollama container"
    for ($i = 0; $i -lt 30; $i++) { Quiet { docker exec jarvis-bundle-ollama ollama list } | Out-Null; if (-not $LASTEXITCODE) { break }; Start-Sleep 1 }
    docker exec jarvis-bundle-ollama ollama pull $Model; Check "ollama pull"
    docker rm -f jarvis-bundle-ollama | Out-Null
}

# --- ComfyUI -------------------------------------------------------------------------------
if ($Gpu -ne "none") {
    $t = Join-Path ([IO.Path]::GetTempPath()) "jarvis-bundle-$PID"; New-Item -ItemType Directory -Force $t | Out-Null
    try {
        function Save-Src($n, $repo, $c) {
            Info "Source $n @ $c"; Sync-GitCommit "https://github.com/$repo.git" "$t\$n" $c
            git -C "$t\$n" archive --format=tar.gz -o "$o\src\$n.tar.gz" HEAD; Check "git archive $n"
        }
        Save-Src "ComfyUI" "Comfy-Org/ComfyUI" $V.COMFYUI_COMMIT
        $reqs = @("-r", "$t\ComfyUI\requirements.txt")
        if ($Video) {
            Save-Src "ComfyUI-AnimateDiff-Evolved" "Kosinkadink/ComfyUI-AnimateDiff-Evolved" $V.ANIMATEDIFF_EVOLVED_COMMIT
            Save-Src "ComfyUI-VideoHelperSuite" "Kosinkadink/ComfyUI-VideoHelperSuite" $V.VIDEOHELPERSUITE_COMMIT
            $reqs += @("-r", "$t\ComfyUI-VideoHelperSuite\requirements.txt")
        }
        Info "Python wheels for Windows, Python $Python, $Gpu (pip download)"
        python -m venv "$t\venv"; Check "venv"
        $py = "$t\venv\Scripts\python.exe"; & $py -m pip install -q -U pip
        $w = "$o\wheels\comfyui-$Gpu"; New-Item -ItemType Directory -Force $w | Out-Null
        $dl = @("-m", "pip", "download", "-q", "--dest", $w, "--only-binary=:all:", "--platform", "win_amd64", "--python-version", $Python, "--implementation", "cp")
        $cons = "$t\constraints.txt"
        Copy-Item (Join-Path $Root ("requirements\" + $(if ($Gpu -eq "directml") { "comfyui-constraints-directml.txt" } else { "comfyui-constraints.txt" }))) $cons
        if ($Gpu -eq "directml") {
            $td = "torch-directml==$($V.TORCH_DIRECTML_VERSION)"
            & $py @dl $td; Check "pip download torch-directml"
            Add-Content $cons $td
            & $py @dl @reqs -c $cons $td; Check "pip download requirements"
        } else {
            $tag = @{ cpu = "cpu"; nvidia = "cu130"; intel = "xpu" }[$Gpu]
            $idx = "https://download.pytorch.org/whl/$tag"
            $torch = @("torch==$($V.TORCH_VERSION)+$tag", "torchvision==$($V.TORCHVISION_VERSION)+$tag", "torchaudio==$($V.TORCHAUDIO_VERSION)+$tag")
            & $py @dl --index-url $idx @torch; Check "pip download torch"
            Add-Content $cons $torch
            & $py @dl --extra-index-url $idx @reqs -c $cons; Check "pip download requirements"
        }
        $cm = Join-Path $Engines "ComfyUI\models"
        function Hf($repo, $rev, $file) { "https://huggingface.co/$repo/resolve/$rev/$file" }
        if (-not $NoSd15) {
            if (Test-Path "$cm\checkpoints\$($V.SD15_FILE)") { Copy-Item "$cm\checkpoints\$($V.SD15_FILE)" "$o\files\" }
            Get-PinnedFile (Hf $V.SD15_REPO $V.SD15_REVISION $V.SD15_FILE) "$o\files\$($V.SD15_FILE)" $V.SD15_SHA256
        }
        if ($Video) {
            if (Test-Path "$cm\animatediff_models\$($V.ANIMATEDIFF_FILE)") { Copy-Item "$cm\animatediff_models\$($V.ANIMATEDIFF_FILE)" "$o\files\" }
            Get-PinnedFile (Hf $V.ANIMATEDIFF_REPO $V.ANIMATEDIFF_REVISION $V.ANIMATEDIFF_FILE) "$o\files\$($V.ANIMATEDIFF_FILE)" $V.ANIMATEDIFF_SHA256
        }
    } finally { Remove-Item -Recurse -Force $t -ErrorAction SilentlyContinue }
}

$manifest = @(
    "# Offline bundle made by scripts\bundle.ps1",
    "BUNDLE_TARGET=windows",
    "BUNDLE_GPU=$(if ($Gpu -ne 'none') { $Gpu })",
    "BUNDLE_PYTHON=$Python",
    "BUNDLE_VIDEO=$(if ($Video) { 1 } else { 0 })",
    "BUNDLE_SD15=$(if ($NoSd15 -or $Gpu -eq 'none') { 0 } else { 1 })",
    "BUNDLE_OLLAMA_MODEL=$Model",
    "BUNDLE_VOICES=$($Voice -join ' ')",
    "BUNDLE_REPO_COMMIT=$commit",
    "BUNDLE_CREATED=$((Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'))"
)
[IO.File]::WriteAllLines("$o\manifest.env", [string[]]$manifest, (New-Object Text.UTF8Encoding $false))

Info "Archiving"
$tar = Join-Path $Out "$name.tar"
tar.exe -C $Out -cf $tar $name; Check "tar"
"$((Get-FileHash $tar -Algorithm SHA256).Hash.ToLower())  $name.tar" | Set-Content "$tar.sha256"   # sha256sum -c format
Remove-Item -Recurse -Force $stage
Info "Done: $tar ($([math]::Round((Get-Item $tar).Length / 1GB, 1)) GB), SHA-256 in $name.tar.sha256"
Write-Host "  On the target: tar -xf $name.tar; cd $name; powershell -ExecutionPolicy Bypass -File .\install.ps1 -Offline"
