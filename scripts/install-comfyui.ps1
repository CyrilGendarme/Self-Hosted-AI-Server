<#
Installs ComfyUI in engines\ComfyUI (own venv) with the PyTorch build for your GPU, at the
versions pinned in versions.env (ComfyUI commit, torch, custom nodes) and with the dependency
versions of requirements\comfyui-constraints.txt.
  .\scripts\install-comfyui.ps1 -Gpu cpu|nvidia|directml|amd|intel [-Video]
    nvidia    CUDA 13 (RTX 20 series and newer)
    directml  any DirectX 12 GPU incl. integrated Radeon / Intel (torch-directml, its own older torch)
    amd       ROCm on Windows 11 for recent Radeon RX: AMD's own wheels, see the link printed
    intel     XPU (Arc, recent Iris Xe)
    -Video    also installs the AnimateDiff + VideoHelperSuite custom nodes
Offline (JARVIS_OFFLINE_DIR set, see scripts\bundle.ps1): sources and wheels from the bundle.
Commands from https://github.com/Comfy-Org/ComfyUI/blob/master/docs/installation.md
No model is downloaded: .\scripts\download-comfy-models.ps1
#>
param(
    [Parameter(Mandatory)][ValidateSet("cpu", "nvidia", "directml", "amd", "intel")][string]$Gpu,
    [switch]$Video,
    [string]$Python = "python"
)
. (Join-Path $PSScriptRoot "lib.ps1")
$dir = Join-Path $Engines "ComfyUI"

if ($Gpu -eq "amd") {
    Write-Host "ROCm on Windows uses AMD's package index with pinned versions (Python 3.13, Windows 11, recent driver)."
    Write-Host "Follow 'AMD (Windows)' in https://github.com/Comfy-Org/ComfyUI/blob/master/docs/installation.md"
    Write-Host "inside $dir\venv after running this script with -Gpu cpu, or use -Gpu directml."
    exit 1
}
if ($OfflineDir) {
    # The bundle's wheels are built for one Python version
    $want = ((Get-Content (Join-Path $OfflineDir "manifest.env") | Where-Object { $_ -like "BUNDLE_PYTHON=*" }) -replace "^BUNDLE_PYTHON=", "").Trim()
    if ($want -and $Python -eq "python" -and (Get-Command py -ErrorAction SilentlyContinue)) {
        $exe = Quiet { py "-$want" -c "import sys; print(sys.executable)" }
        if (-not $LASTEXITCODE -and $exe) { $Python = $exe }
    }
    $have = Quiet { & $Python -c "import sys; print('%d.%d' % sys.version_info[:2])" }
    if ($want -and $have -ne $want) { throw "The bundle's ComfyUI wheels are for Python $want, found '$have': install Python $want (winget install Python.Python.$want) or pass -Python" }
}
& $Python -c "import sys; assert (3,11) <= sys.version_info[:2] <= (3,14)"
if ($LASTEXITCODE) { throw "Python 3.11-3.14 required, 3.12 recommended (winget install Python.Python.3.12), or -Python 'py -3.12'" }

$nodes = @(
    @{ Name = "ComfyUI-AnimateDiff-Evolved"; Repo = "Kosinkadink/ComfyUI-AnimateDiff-Evolved"; Commit = $V.ANIMATEDIFF_EVOLVED_COMMIT },
    @{ Name = "ComfyUI-VideoHelperSuite"; Repo = "Kosinkadink/ComfyUI-VideoHelperSuite"; Commit = $V.VIDEOHELPERSUITE_COMMIT }
)
New-Item -ItemType Directory -Force $Engines | Out-Null
if ($OfflineDir) {
    # The bundle holds each source as a tar of its folder at the pinned commit (tar.exe: Windows 10+)
    function Expand-Src($name, $dest) {
        $t = Join-Path $OfflineDir "src\$name.tar.gz"
        if (-not (Test-Path $t)) { throw "$name not in the offline bundle" }
        New-Item -ItemType Directory -Force $dest | Out-Null
        tar.exe -xzf $t -C $dest; Check "tar $name"
    }
    $marker = Join-Path $dir ".jarvis-commit"
    if (-not ((Test-Path $marker) -and (Get-Content $marker).Trim() -eq $V.COMFYUI_COMMIT)) {
        Info "ComfyUI $($V.COMFYUI_VERSION) from the offline bundle"
        Expand-Src "ComfyUI" $dir
        Set-Content $marker $V.COMFYUI_COMMIT
    }
    if ($Video) { foreach ($n in $nodes) { Expand-Src $n.Name (Join-Path $dir "custom_nodes\$($n.Name)") } }
} else {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { throw "git required (winget install Git.Git)" }
    Info "ComfyUI $($V.COMFYUI_VERSION) ($($V.COMFYUI_COMMIT)) in $dir"
    Sync-GitCommit "https://github.com/Comfy-Org/ComfyUI.git" $dir $V.COMFYUI_COMMIT
    Set-Content (Join-Path $dir ".jarvis-commit") $V.COMFYUI_COMMIT
    if ($Video) {
        foreach ($n in $nodes) {
            Info "Custom node $($n.Name) ($($n.Commit))"
            Sync-GitCommit "https://github.com/$($n.Repo).git" (Join-Path $dir "custom_nodes\$($n.Name)") $n.Commit
        }
    }
}

if (-not (Test-Path "$dir\venv")) { & $Python -m venv "$dir\venv"; Check "venv" }
$py = "$dir\venv\Scripts\python.exe"
# DirectML locks an older torch: its own resolved set
$constraints = Join-Path $Root ("requirements\" + $(if ($Gpu -eq "directml") { "comfyui-constraints-directml.txt" } else { "comfyui-constraints.txt" }))
$tag = @{ cpu = "cpu"; nvidia = "cu130"; intel = "xpu" }[$Gpu]
if ($OfflineDir) {
    $w = Join-Path $OfflineDir "wheels\comfyui-$Gpu"
    if (-not (Test-Path $w)) { throw "No wheels for -Gpu $Gpu in the offline bundle ($w)" }
    $src = @("--no-index", "--find-links", $w); $tsrc = $src
} else {
    & $py -m pip install -q -U pip; Check "pip upgrade"
    $src = @(); $tsrc = @("--index-url", "https://download.pytorch.org/whl/$tag")
}
if ($Gpu -eq "directml") {
    Info "torch-directml $($V.TORCH_DIRECTML_VERSION)"
    & $py -m pip install @src "torch-directml==$($V.TORCH_DIRECTML_VERSION)"; Check "torch-directml"
} else {
    Info "PyTorch $($V.TORCH_VERSION) for $Gpu ($tag)"
    & $py -m pip install @tsrc "torch==$($V.TORCH_VERSION)+$tag" "torchvision==$($V.TORCHVISION_VERSION)+$tag" "torchaudio==$($V.TORCHAUDIO_VERSION)+$tag"
    Check "PyTorch"
}
Info "ComfyUI requirements"
& $py -m pip install @src -r "$dir\requirements.txt" -c $constraints; Check "ComfyUI requirements"
if ($Video) {
    foreach ($n in $nodes) {
        $req = Join-Path $dir "custom_nodes\$($n.Name)\requirements.txt"
        if (Test-Path $req) { & $py -m pip install @src -r $req -c $constraints; Check "$($n.Name) requirements" }
    }
}
Set-Content "$dir\.jarvis-gpu" $Gpu
& $py -c "import torch; print('torch', torch.__version__)"
Info "Done. Start it: .\scripts\start-comfyui.ps1   Models: .\scripts\download-comfy-models.ps1"
