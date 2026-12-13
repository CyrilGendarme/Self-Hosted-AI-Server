<#
End-to-end check of a running stack: .\scripts\smoke-test.ps1 -Key jv_...
Each engine test is skipped when the engine is offline.
#>
param([Parameter(Mandatory)][string]$Key, [string]$Base = "http://localhost:18000")
$ErrorActionPreference = "Stop"
$h = @{ "X-API-Key" = $Key }
function Wait-Job($job) {
    $r = Invoke-RestMethod "$Base$($job.status_url)?wait=60" -Headers $h
    while ($r.status -in "queued", "running") { $r = Invoke-RestMethod "$Base$($job.status_url)?wait=60" -Headers $h }
    return $r
}

Write-Host "health:" (Invoke-RestMethod "$Base/health").status
$eng = Invoke-RestMethod "$Base/api/v1/engines" -Headers $h
$eng | ConvertTo-Json -Depth 4 | Write-Host

if ($eng.ollama.online) {
    $chat = Invoke-RestMethod "$Base/api/v1/chat" -Method Post -Headers $h -ContentType "application/json" `
        -Body (@{ prompt = "Hello JARVIS, introduce yourself in one sentence."; think = $false } | ConvertTo-Json)
    Write-Host "chat ($($chat.model)):" $chat.content
} else { Write-Host "chat: skipped (Ollama offline)" }

if ($eng.comfyui.online) {
    $job = Invoke-RestMethod "$Base/api/v1/images/generate" -Method Post -Headers $h -ContentType "application/json" `
        -Body (@{ prompt = "a lighthouse at sunset, oil painting"; steps = 12 } | ConvertTo-Json)
    $r = Wait-Job $job
    Write-Host "image:" $r.status $r.error ($r.result.files | ForEach-Object url)
} else { Write-Host "image: skipped (ComfyUI offline)" }

$job = Invoke-RestMethod "$Base/api/v1/audio/synthesize" -Method Post -Headers $h -ContentType "application/json" `
    -Body (@{ text = "Hello, I am JARVIS." } | ConvertTo-Json)
$r = Wait-Job $job
Write-Host "tts:" $r.status $r.error ($r.result.files | ForEach-Object url)
if ($r.status -eq "succeeded") {
    $wav = Join-Path $env:TEMP "jarvis-tts.wav"
    Invoke-WebRequest $r.result.files[0].url -Headers $h -OutFile $wav
    $job = curl.exe -s -H "X-API-Key: $Key" -F "file=@$wav;type=audio/wav" "$Base/api/v1/audio/transcribe" | ConvertFrom-Json
    $t = Wait-Job $job
    Write-Host "stt:" $t.status $t.error $t.result.text
}
