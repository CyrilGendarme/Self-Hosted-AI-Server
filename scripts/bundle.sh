#!/usr/bin/env bash
# Builds an offline bundle: one .tar with this repository and everything the install would
# download (container images, ComfyUI sources and Python wheels, models, voices, Whisper,
# the Ollama model), at the versions pinned here. Copy it to a machine without internet,
# extract it, and run ./install.sh --offline (Linux) or install.ps1 -Offline (Windows).
# Run it on a machine with internet and Docker; it can build a Windows bundle from Linux.
#
#   scripts/bundle.sh [options]
#     --target linux|windows   system of the target machine (default: linux)
#     --gpu cpu|nvidia|amd|intel|directml|none   ComfyUI build to include (default: cpu;
#                              none = no ComfyUI; directml: Windows only)
#     --python 3.12            Python version of the target machine (ComfyUI wheels; default 3.12)
#     --video                  AnimateDiff nodes and motion model (~1.8 GB)
#     --storyboard             Qwen-Image 2.1 Turbo (~17 GB, storyboards); implies --video
#     --no-sd15                without the SD 1.5 checkpoint (~2 GB)
#     --model NAME | --no-model  Ollama model to include, run in Docker (default qwen3:4b-instruct)
#     --voice NAME             Piper voice, repeatable (default en_US-kristin-medium)
#     --out DIR                where to write it (default: ./dist)
# Size: ~1.5 GB without ComfyUI and model, ~8-12 GB with everything (CUDA wheels are large).
source "$(dirname "$0")/lib.sh"
TARGET=linux; GPU=cpu; PYV=3.12; VIDEO=0; STORYBOARD=0; SD15=1; MODEL="$OLLAMA_DEFAULT_MODEL"; VOICES=(); OUT="$ROOT/dist"
while [ $# -gt 0 ]; do case "$1" in
  --target) TARGET="$2"; shift 2 ;; --gpu) GPU="$2"; shift 2 ;; --python) PYV="$2"; shift 2 ;;
  --video) VIDEO=1; shift ;; --storyboard) STORYBOARD=1; VIDEO=1; shift ;; --no-sd15) SD15=0; shift ;;
  --model) MODEL="$2"; shift 2 ;; --no-model) MODEL=""; shift ;;
  --voice) VOICES+=("$2"); shift 2 ;; --out) OUT="$2"; shift 2 ;;
  -h|--help) sed -n '2,/^source/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit 0 ;;
  *) die "Unknown option $1 (--help)" ;;
esac; done
case "$TARGET" in linux) PLAT=(--platform manylinux_2_28_x86_64 --platform manylinux_2_17_x86_64 --platform manylinux2014_x86_64 --platform linux_x86_64) ;;
  windows) PLAT=(--platform win_amd64) ;; *) die "--target linux|windows" ;; esac
case "$GPU" in cpu) TAG=cpu ;; nvidia) TAG=cu130 ;; amd) TAG=rocm7.2 ;; intel) TAG=xpu ;; none) TAG="" ;;
  directml) [ "$TARGET" = windows ] || die "directml is Windows only"; TAG="" ;;
  *) die "--gpu cpu|nvidia|amd|intel|directml|none" ;; esac
[ "$GPU" = amd ] && [ "$TARGET" = windows ] && die "AMD on Windows uses AMD's own wheels: bundle --gpu directml or cpu"
[[ "$PYV" =~ ^3\.(11|12|13|14)$ ]] || die "--python 3.11 to 3.14"
[ "${#VOICES[@]}" -gt 0 ] || VOICES=(en_US-kristin-medium)
command -v docker >/dev/null && docker info >/dev/null 2>&1 || die "Docker required (images are saved from it)"

NAME="jarvis-offline-$TARGET-$GPU"; STAGE="$OUT/$NAME"; O="$STAGE/offline"
rm -rf "$STAGE"; mkdir -p "$O/files" "$O/src"
info "Bundle $NAME in $STAGE"

# --- Repository files ----------------------------------------------------------------------
if [ -d "$ROOT/.git" ]; then
  (cd "$ROOT" && git ls-files -co --exclude-standard -z | grep -zvE '^(dist|offline)/' | xargs -0 cp --parents -t "$STAGE")
  COMMIT="$(git -C "$ROOT" rev-parse --short HEAD)$([ -n "$(git -C "$ROOT" status --porcelain)" ] && echo -dirty)"
else
  tar -C "$ROOT" --exclude=./dist --exclude=./offline --exclude=./engines --exclude=./.env --exclude=./data/outputs \
      --exclude=./models -cf - . | tar -C "$STAGE" -xf -; COMMIT=unknown
fi
mkdir -p "$STAGE/models/piper" "$STAGE/models/whisper" "$STAGE/models/kokoro" "$STAGE/data/outputs"

# --- Container images (linux/amd64: Docker Engine and Docker Desktop alike) ----------------
info "Container images"
docker build -q --platform linux/amd64 --target api -t jarvis-api:latest "$ROOT" >/dev/null
docker build -q --platform linux/amd64 --target audio -t jarvis-audio:latest "$ROOT" >/dev/null
IMAGES=(jarvis-api:latest jarvis-audio:latest); OVERLAY="services:"$'\n'
while read -r svc ref; do
  tag="${ref%@*}"
  docker pull -q --platform linux/amd64 "$ref" >/dev/null
  docker tag "$ref" "$tag"; IMAGES+=("$tag")
  OVERLAY+="  $svc: { image: $tag, pull_policy: never }"$'\n'
done < <(awk '/^  [a-z-]+:$/{s=$1; sub(":","",s)} /image: .*@sha256:/{print s, $2}' "$ROOT/compose.yaml")
for s in api worker-llm worker-comfy worker-audio; do OVERLAY+="  $s: { pull_policy: never }"$'\n'; done
printf '# Offline bundle: use the loaded images, never pull (added to COMPOSE_FILE by the installer)\n%s' "$OVERLAY" > "$O/compose.offline.yaml"
docker save -o "$O/images.tar" "${IMAGES[@]}"
info "images.tar: $(du -h "$O/images.tar" | cut -f1) (${IMAGES[*]})"

# --- Voices and Whisper --------------------------------------------------------------------
for v in "${VOICES[@]}"; do "$ROOT/scripts/download-piper-voice.sh" "$v"; cp "$ROOT/models/piper/$v.onnx"* "$STAGE/models/piper/"; done
WM="$(env_get JARVIS_WHISPER_MODEL)"; WM="${WM:-small}"
"$ROOT/scripts/download-whisper-model.sh" "$WM"
cp -a "$ROOT/models/whisper/." "$STAGE/models/whisper/"

# --- Ollama model (runs in Docker offline; Windows: the app installer too) ------------------
if [ -n "$MODEL" ]; then
  info "Ollama model $MODEL"
  mkdir -p "$STAGE/models/ollama"
  [ -d "$ROOT/models/ollama/models" ] && cp -a "$ROOT/models/ollama/." "$STAGE/models/ollama/" 2>/dev/null || true
  OIMG="$(awk '/image: ollama\/ollama/{print $2}' "$ROOT/compose.yaml")"
  docker rm -f jarvis-bundle-ollama >/dev/null 2>&1 || true
  docker run -d --name jarvis-bundle-ollama -v "$STAGE/models/ollama:/root/.ollama" "$OIMG" >/dev/null
  for _ in $(seq 30); do docker exec jarvis-bundle-ollama ollama list >/dev/null 2>&1 && break; sleep 1; done
  docker exec jarvis-bundle-ollama ollama pull "$MODEL"
  docker exec jarvis-bundle-ollama chown -R "$(id -u):$(id -g)" /root/.ollama
  docker rm -f jarvis-bundle-ollama >/dev/null
fi
if [ "$TARGET" = windows ]; then
  fetch "https://github.com/ollama/ollama/releases/download/v$OLLAMA_VERSION/OllamaSetup.exe" \
        "$O/files/OllamaSetup-$OLLAMA_VERSION.exe" "$OLLAMA_WINDOWS_SETUP_SHA256"
fi

# --- ComfyUI: sources at the pinned commits, wheels for the target, models ----------------
if [ "$GPU" != none ]; then
  T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
  src() { info "Source $1 @ $3"; git_at_commit "https://github.com/$2.git" "$T/$1" "$3"
          git -C "$T/$1" archive --format=tar.gz -o "$O/src/$1.tar.gz" HEAD; }
  src ComfyUI Comfy-Org/ComfyUI "$COMFYUI_COMMIT"
  REQFILES=("$T/ComfyUI/requirements.txt")
  if [ "$VIDEO" = 1 ]; then
    src ComfyUI-AnimateDiff-Evolved Kosinkadink/ComfyUI-AnimateDiff-Evolved "$ANIMATEDIFF_EVOLVED_COMMIT"
    src ComfyUI-VideoHelperSuite Kosinkadink/ComfyUI-VideoHelperSuite "$VIDEOHELPERSUITE_COMMIT"
    REQFILES+=("$T/ComfyUI-VideoHelperSuite/requirements.txt")
  fi
  REQS=(); for f in "${REQFILES[@]}"; do REQS+=(-r "$f"); done
  if [ "$GPU" = intel ] && [ "$TARGET" = linux ]; then  # user-space Intel GPU driver (.deb files)
    while read -r url file sum; do fetch "$url" "$O/files/$file" "$sum"; done <<<"$(intel_runtime_files)"
  fi
  info "Python wheels for $TARGET, Python $PYV, $GPU"
  python3 -m venv "$T/venv" && "$T/venv/bin/python" -m pip install -q -U pip
  W="$O/wheels/comfyui-$GPU"; mkdir -p "$W"
  DL=("$T/venv/bin/python" -m pip download -q --dest "$W" --only-binary=:all: "${PLAT[@]}" --python-version "$PYV" --implementation cp)
  CONS="$ROOT/requirements/comfyui-constraints.txt"; [ "$GPU" = directml ] && CONS="$ROOT/requirements/comfyui-constraints-directml.txt"
  cp "$CONS" "$T/constraints.txt"
  if [ "$GPU" = directml ]; then TORCH=("torch-directml==$TORCH_DIRECTML_VERSION"); IDX=""
  else IDX="https://download.pytorch.org/whl/$TAG"
       TORCH=("torch==$TORCH_VERSION+$TAG" "torchvision==$TORCHVISION_VERSION+$TAG" "torchaudio==$TORCHAUDIO_VERSION+$TAG"); fi
  printf '%s\n' "${TORCH[@]}" >> "$T/constraints.txt"
  if [ "$TARGET" = linux ]; then
    [ -z "$IDX" ] || "${DL[@]}" --index-url "$IDX" "${TORCH[@]}"
    "${DL[@]}" ${IDX:+--extra-index-url "$IDX"} "${REQS[@]}" -c "$T/constraints.txt"
  else
    # pip evaluates environment markers for the machine it runs on, not for --platform: a
    # Windows set resolved on Linux would pull Linux-only CUDA packages. uv resolves for the
    # target platform; pip then downloads exactly that list.
    "$T/venv/bin/python" -m pip install -q uv
    printf '%s\n' "${TORCH[@]}" > "$T/torch.in"
    "$T/venv/bin/uv" pip compile -q --python-platform x86_64-pc-windows-msvc --python-version "$PYV" \
      --no-header --no-annotate ${IDX:+--extra-index-url "$IDX" --index-strategy unsafe-best-match} \
      "${REQFILES[@]}" "$T/torch.in" -c "$T/constraints.txt" -o "$T/resolved.txt"
    "${DL[@]}" --no-deps ${IDX:+--extra-index-url "$IDX"} -r "$T/resolved.txt"
  fi
  info "wheels: $(find "$W" -name '*.whl' | wc -l) files, $(du -sh "$W" | cut -f1)"
  hf() { echo "https://huggingface.co/$1/resolve/$2/$3"; }
  CM="$ENGINES_DIR/ComfyUI/models"
  if [ "$SD15" = 1 ]; then
    [ -f "$CM/checkpoints/$SD15_FILE" ] && cp "$CM/checkpoints/$SD15_FILE" "$O/files/"
    fetch "$(hf "$SD15_REPO" "$SD15_REVISION" "$SD15_FILE")" "$O/files/$SD15_FILE" "$SD15_SHA256"
  fi
  if [ "$VIDEO" = 1 ]; then
    [ -f "$CM/animatediff_models/$ANIMATEDIFF_FILE" ] && cp "$CM/animatediff_models/$ANIMATEDIFF_FILE" "$O/files/"
    fetch "$(hf "$ANIMATEDIFF_REPO" "$ANIMATEDIFF_REVISION" "$ANIMATEDIFF_FILE")" "$O/files/$ANIMATEDIFF_FILE" "$ANIMATEDIFF_SHA256"
  fi
  if [ "$STORYBOARD" = 1 ]; then
    while read -r url path sum; do
      [ -f "$CM/$path" ] && cp "$CM/$path" "$O/files/"
      fetch "$url" "$O/files/$(basename "$path")" "$sum"
    done <<<"$(qwen21_files)"
  fi
fi

cat > "$O/manifest.env" <<EOF
# Offline bundle made by scripts/bundle.sh
BUNDLE_TARGET=$TARGET
BUNDLE_GPU=$([ "$GPU" = none ] || echo "$GPU")
BUNDLE_PYTHON=$PYV
BUNDLE_VIDEO=$VIDEO
BUNDLE_STORYBOARD=$STORYBOARD
BUNDLE_SD15=$([ "$GPU" = none ] && echo 0 || echo "$SD15")
BUNDLE_OLLAMA_MODEL=$MODEL
BUNDLE_VOICES=${VOICES[*]}
BUNDLE_REPO_COMMIT=$COMMIT
BUNDLE_CREATED=$(date -u +%Y-%m-%dT%H:%M:%SZ)
EOF

info "Archiving"
tar -C "$OUT" -cf "$OUT/$NAME.tar" "$NAME"
echo "$(sha256_of "$OUT/$NAME.tar")  $NAME.tar" > "$OUT/$NAME.tar.sha256"   # sha256sum -c format
rm -rf "$STAGE"
info "Done: $OUT/$NAME.tar ($(du -h "$OUT/$NAME.tar" | cut -f1)), SHA-256 in $NAME.tar.sha256"
if [ "$TARGET" = windows ]; then
  echo "  On the target: tar -xf $NAME.tar; cd $NAME; powershell -ExecutionPolicy Bypass -File .\\install.ps1 -Offline"
else
  echo "  On the target: tar -xf $NAME.tar && cd $NAME && ./install.sh --offline"
fi
