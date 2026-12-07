<#
Registers JARVIS's database in the shared Postgres (standalone-postgresql-container), the way
that project creates its databases: a DB_NAME_N / DB_USER_N / DB_PASS_N entry in its
init_db_creation/.env.db_secrets, applied by its create_multiple_dbs.sh at each start.

Then restarts the "postgres" container (a few seconds of downtime for its other apps) and
writes JARVIS_DATABASE_URL into this project's .env. Safe to run again: an existing entry is kept.
#>
param(
    [string]$PostgresDir = (Join-Path $PSScriptRoot "..\..\standalone-postgresql-container"),
    [string]$DbName = "jarvis",
    [string]$DbUser = "jarvis",
    [string]$Container = "postgres",
    [switch]$NoRestart
)
$ErrorActionPreference = "Stop"
$secrets = Join-Path $PostgresDir "init_db_creation\.env.db_secrets"
if (-not (Test-Path $secrets)) { throw "Not found: $secrets (set -PostgresDir)" }
$lines = Get-Content $secrets

$existing = $lines | Where-Object { $_ -match "^DB_NAME_(\d+)=$DbName\s*$" }
if ($existing) {
    $idx = [regex]::Match($existing, "^DB_NAME_(\d+)=").Groups[1].Value
    $pass = (($lines | Where-Object { $_ -match "^DB_PASS_$idx=" }) -replace "^DB_PASS_$idx=", "").Trim()
    Write-Host "Database $DbName already registered as entry $idx"
} else {
    $used = $lines | ForEach-Object { if ($_ -match "^DB_NAME_(\d+)=") { [int]$Matches[1] } }
    $idx = (($used | Measure-Object -Maximum).Maximum) + 1
    $bytes = New-Object byte[] 24; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $pass = -join ($bytes | ForEach-Object { $_.ToString("x2") })
    Add-Content -Path $secrets -Value "`n# JARVIS (SelfHostedIAServer)`nDB_NAME_$idx=$DbName`nDB_USER_$idx=$DbUser`nDB_PASS_$idx=$pass" -Encoding utf8
    Write-Host "Added entry $idx ($DbName / $DbUser) to $secrets"
}

$envFile = Join-Path $PSScriptRoot "..\.env"
if (-not (Test-Path $envFile)) { Copy-Item (Join-Path $PSScriptRoot "..\.env.example") $envFile }
$url = "postgresql+psycopg://${DbUser}:${pass}@${Container}:5432/${DbName}"
$content = Get-Content $envFile | Where-Object { $_ -notmatch "^JARVIS_DATABASE_URL=" }
$content += "JARVIS_DATABASE_URL=$url"
Set-Content -Path $envFile -Value $content -Encoding utf8
Write-Host "JARVIS_DATABASE_URL written to .env"

if (-not $NoRestart) {
    Write-Host "Restarting container $Container to create the database..."
    docker restart $Container | Out-Null
    Start-Sleep -Seconds 5
    docker logs --tail 20 $Container
}
