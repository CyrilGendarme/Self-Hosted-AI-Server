#!/usr/bin/env bash
# End-to-end check of a running stack: scripts/smoke-test.sh jv_... [http://localhost:18000]
# Each engine test is skipped when the engine is offline. Needs curl and jq.
source "$(dirname "$0")/lib.sh"
KEY="${1:?API key}"; BASE="${2:-http://localhost:18000}"
command -v jq >/dev/null || die "jq required (apt install jq)"
H=(-H "X-API-Key: $KEY")
api() { curl -fsS "${H[@]}" "$@"; }
post() { api -H "Content-Type: application/json" -X POST "$BASE$1" -d "$2"; }
wait_job() { local url="$1" r; while :; do r=$(api "$BASE$url?wait=60"); s=$(jq -r .status <<<"$r"); [[ "$s" == queued || "$s" == running ]] || { echo "$r"; return; }; done; }

echo "health: $(curl -fsS "$BASE/health" | jq -r .status)"
eng=$(api "$BASE/api/v1/engines"); echo "$eng" | jq .
if [ "$(jq -r .ollama.online <<<"$eng")" = true ]; then
  echo "chat: $(post /api/v1/chat '{"prompt":"Hello JARVIS, introduce yourself in one sentence.","think":false}' | jq -r .content)"
else echo "chat: skipped (Ollama offline)"; fi
if [ "$(jq -r .comfyui.online <<<"$eng")" = true ]; then
  r=$(wait_job "$(post /api/v1/images/generate '{"prompt":"a lighthouse at sunset, oil painting","steps":12}' | jq -r .status_url)")
  echo "image: $(jq -r '.status, .error // empty, (.result.files[]?.url)' <<<"$r")"
else echo "image: skipped (ComfyUI offline)"; fi
r=$(wait_job "$(post /api/v1/audio/synthesize '{"text":"Hello, I am JARVIS."}' | jq -r .status_url)")
echo "tts: $(jq -r '.status, .error // empty' <<<"$r")"
if [ "$(jq -r .status <<<"$r")" = succeeded ]; then
  wav=$(mktemp --suffix=.wav); api -o "$wav" "$(jq -r '.result.files[0].url' <<<"$r")"
  t=$(wait_job "$(api -F "file=@$wav;type=audio/wav" "$BASE/api/v1/audio/transcribe" | jq -r .status_url)")
  echo "stt: $(jq -r '.status, .error // empty, .result.text // empty' <<<"$t")"; rm -f "$wav"
fi
