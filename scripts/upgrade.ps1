<#
Upgrades an installation to the versions of this repository: pulls the code (git), then runs
the installer in upgrade mode, which keeps your choices (.env, Ollama mode, GPU, video, voices)
and moves Ollama, ComfyUI, custom nodes, models and containers to the pinned versions.
  .\scripts\upgrade.ps1 [-NoPull] [install.ps1 options, e.g. -Gpu nvidia]
#>
param([switch]$NoPull, [Parameter(ValueFromRemainingArguments)]$Rest)
. (Join-Path $PSScriptRoot "lib.ps1")
Push-Location $Root
try {
    if (-not $NoPull -and (Test-Path ".git")) {
        if (git status --porcelain --untracked-files=no) { throw "Local changes in the repository: commit or stash them, or use -NoPull" }
        $before = git rev-parse --short HEAD; git pull --ff-only; Check "git pull"; $after = git rev-parse --short HEAD
        if ($before -eq $after) { Info "Code already up to date ($after)" } else { Info "Code $before -> $after"; git log --oneline "$before..$after" }
    }
} finally { Pop-Location }
$shell = (Get-Process -Id $PID).Path
& $shell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Root "install.ps1") -Yes -Upgrade -NoTest @Rest
exit $LASTEXITCODE
