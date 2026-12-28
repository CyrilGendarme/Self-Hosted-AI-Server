# Shared helpers for the PowerShell scripts (dot-sourced: . "$PSScriptRoot\lib.ps1").
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Engines = if ($env:JARVIS_ENGINES_DIR) { $env:JARVIS_ENGINES_DIR } else { Join-Path $Root "engines" }
$EnvFile = Join-Path $Root ".env"
# Offline bundle (scripts\bundle.ps1): downloads come from $OfflineDir\files instead
$OfflineDir = $env:JARVIS_OFFLINE_DIR

# Pinned versions and checksums: versions.env, as $V.KEY
$V = @{}
foreach ($line in Get-Content (Join-Path $Root "versions.env")) {
    if ($line -match '^\s*([A-Za-z0-9_]+)=(.*)$') { $V[$Matches[1]] = $Matches[2].Trim() }
}

function Info($text) { Write-Host "==> $text" -ForegroundColor Cyan }
function Warn($text) { Write-Host "!!  $text" -ForegroundColor Yellow }
function Check($what) { if ($LASTEXITCODE) { throw "$what failed (exit code $LASTEXITCODE)" } }
# Runs a native command with its errors discarded (Windows PowerShell 5.1 turns redirected
# stderr into errors under "Stop"); returns its stdout, $LASTEXITCODE stays set
function Quiet([scriptblock]$cmd) {
    $ErrorActionPreference = "Continue"
    & $cmd 2>$null
}
# Ask "Question" $true|$false: the default is answered without asking when $global:JarvisYes
# is set or the input is redirected
function Ask($question, [bool]$default) {
    if ($global:JarvisYes -or [Console]::IsInputRedirected) { return $default }
    $hint = if ($default) { "[Y/n]" } else { "[y/N]" }
    $a = Read-Host "$question $hint"
    if (-not $a) { return $default }
    return $a -match "^[Yy]"
}
function Test-Url($url) {
    try { Invoke-WebRequest $url -UseBasicParsing -TimeoutSec 3 | Out-Null; return $true } catch { return $false }
}
function New-Secret {
    $b = New-Object byte[] 24; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
    -join ($b | ForEach-Object { $_.ToString("x2") })
}

# --- .env: KEY=VALUE lines, written as UTF-8 without BOM ----------------------------------
function Read-EnvLines { if (Test-Path $EnvFile) { @(Get-Content $EnvFile) } else { @() } }
function Write-EnvLines($lines) { [IO.File]::WriteAllLines($EnvFile, [string[]]$lines, (New-Object Text.UTF8Encoding $false)) }
# A Piper voice whose licence allows commercial use (jarvis\piper-voices-not-offered.txt has the others)
function Test-VoiceOffered($name) { $name -notin (Get-Content (Join-Path $Root "jarvis\piper-voices-not-offered.txt")) }
function Get-EnvValue($key) {
    $line = Read-EnvLines | Where-Object { $_.StartsWith("$key=") } | Select-Object -Last 1
    if ($line) { return $line.Substring($key.Length + 1).Trim() } else { return "" }
}
function Set-EnvValue($key, $value) {
    $done = $false
    $out = foreach ($l in Read-EnvLines) {
        if ($l.StartsWith("$key=")) { if (-not $done) { "$key=$value"; $done = $true } } else { $l }
    }
    if (-not $done) { $out = @($out) + "$key=$value" }
    Write-EnvLines $out
}
function Add-EnvItem($key, $item, $sep) {
    $items = @((Get-EnvValue $key).Split($sep) | Where-Object { $_ })
    if ($items -notcontains $item) { Set-EnvValue $key ((@($items) + $item) -join $sep) }
}
function Remove-EnvItem($key, $item, $sep) {
    $items = @((Get-EnvValue $key).Split($sep) | Where-Object { $_ -and $_ -ne $item })
    Set-EnvValue $key ($items -join $sep)
}

# --- Downloads -----------------------------------------------------------------------------
# Get-PinnedFile URL DEST [SHA256]: skips a DEST already there (re-checks its checksum),
# downloads to DEST.part, verifies, renames. Offline: takes $OfflineDir\files\<name of DEST>.
function Get-PinnedFile($url, $dest, $sha) {
    $name = Split-Path $dest -Leaf
    New-Item -ItemType Directory -Force (Split-Path $dest) | Out-Null
    if (Test-Path $dest) {
        if (-not $sha -or (Get-FileHash $dest -Algorithm SHA256).Hash -eq $sha) { Info "$name already there"; return }
        Warn "${name}: checksum mismatch, downloading again"; Remove-Item $dest
    }
    $part = "$dest.part"
    if ($OfflineDir) {
        $src = Join-Path $OfflineDir "files\$name"
        if (-not (Test-Path $src)) { throw "$name not in the offline bundle ($OfflineDir\files)" }
        Info "$name (offline bundle)"; Copy-Item $src $part -Force
    } else {
        Info "Downloading $name"
        curl.exe -fL --retry 3 -o $part $url; Check "Download of $name"
    }
    if ($sha) {
        $got = (Get-FileHash $part -Algorithm SHA256).Hash
        if ($got -ne $sha) { Remove-Item $part; throw "${name}: SHA-256 $got, expected $sha (download corrupted or file changed upstream)" }
    } else { Warn "${name}: no pinned checksum, not verified" }
    Move-Item $part $dest -Force
}

# Shallow clone of one pinned commit
function Sync-GitCommit($url, $dir, $commit) {
    if ((Test-Path "$dir\.git") -and ((Quiet { git -C $dir rev-parse HEAD }) -eq $commit)) { return }
    if (-not (Test-Path "$dir\.git")) { git init -q $dir; Check "git init" }
    git -C $dir fetch -q --depth 1 $url $commit; Check "git fetch $url"
    git -C $dir -c advice.detachedHead=false checkout -q --force FETCH_HEAD; Check "git checkout"
}
