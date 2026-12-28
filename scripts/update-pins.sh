#!/usr/bin/env bash
# Maintainer tool: moves every pin to the latest release and recomputes the checksums, then
# rewrites versions.env, compose.yaml, Dockerfile and requirements/*. Review the diff
# (git diff), run an install, commit. Needs internet, Docker, curl, git, python3.
#   scripts/update-pins.sh [--torch TORCH TORCHVISION TORCHAUDIO] [--only locks]
#     --torch      PyTorch set to pin (must exist on the cpu, cu130, rocm7.2 and xpu indexes);
#                  default: keep the current one (the script lists what the indexes offer)
#     --only locks only regenerate requirements/*.lock and comfyui-constraints.txt
source "$(dirname "$0")/lib.sh"
ONLY=""; NEW_TORCH=()
while [ $# -gt 0 ]; do case "$1" in
  --torch) NEW_TORCH=("$2" "$3" "$4"); shift 4 ;; --only) ONLY="$2"; shift 2 ;;
  *) die "Unknown option $1" ;; esac; done
VF="$ROOT/versions.env"
pin() { ENV_FILE="$VF" env_set "$1" "$2"; printf '  %-32s %s\n' "$1" "$2"; }
gh_latest() { curl -fsSI "https://github.com/$1/releases/latest" | tr -d '\r' | sed -n 's|^location: .*/tag/||p'; }
gh_head() { git ls-remote "https://github.com/$1.git" HEAD | cut -f1; }
hf_rev() { curl -fsSL "https://huggingface.co/api/models/$1" | python3 -c 'import json,sys; print(json.load(sys.stdin)["sha"])'; }
# SHA-256 of a Hugging Face file: the LFS etag, or the content itself for small non-LFS files
hf_sha() { local u="https://huggingface.co/$1/resolve/$2/$3" e
  e="$(curl -fsSIL "$u" | tr -d '\r' | awk 'tolower($1)=="x-linked-etag:"{gsub(/"/,"",$2); print $2}' | tail -1)"
  if [[ "$e" =~ ^[0-9a-f]{64}$ ]]; then echo "$e"; else curl -fsSL "$u" | sha256sum | cut -d' ' -f1; fi; }
hub_digest() { local repo="$1" tag="$2" tok; [[ "$repo" == */* ]] || repo="library/$repo"
  tok="$(curl -fsS "https://auth.docker.io/token?service=registry.docker.io&scope=repository:$repo:pull" | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')"
  curl -fsSI -H "Authorization: Bearer $tok" -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json' \
    "https://registry-1.docker.io/v2/$repo/manifests/$tag" | tr -d '\r' | awk 'tolower($1)=="docker-content-digest:"{print $2}'; }

if [ -z "$ONLY" ]; then
  info "Ollama"
  ov="$(gh_latest ollama/ollama)"; ov="${ov#v}"; pin OLLAMA_VERSION "$ov"
  pin OLLAMA_INSTALL_SH_SHA256 "$(curl -fsSL "https://raw.githubusercontent.com/ollama/ollama/v$ov/scripts/install.sh" | sha256sum | cut -d' ' -f1)"
  pin OLLAMA_WINDOWS_SETUP_SHA256 "$(curl -fsSL "https://github.com/ollama/ollama/releases/download/v$ov/sha256sum.txt" | awk '$2 ~ /OllamaSetup.exe$/{print $1}')"

  info "ComfyUI and custom nodes"
  ct="$(git ls-remote --tags --sort=-v:refname https://github.com/Comfy-Org/ComfyUI.git 'v*' | grep -v '\^{}' | sed -n 1p)"
  pin COMFYUI_VERSION "${ct##*/}"; pin COMFYUI_COMMIT "$(git ls-remote https://github.com/Comfy-Org/ComfyUI.git "refs/tags/${ct##*/}^{}" | cut -f1 | grep . || echo "${ct%%$'\t'*}")"
  pin ANIMATEDIFF_EVOLVED_COMMIT "$(gh_head Kosinkadink/ComfyUI-AnimateDiff-Evolved)"
  pin VIDEOHELPERSUITE_COMMIT "$(gh_head Kosinkadink/ComfyUI-VideoHelperSuite)"

  info "PyTorch"
  for idx in cpu cu130 rocm7.2 xpu; do
    printf '  available on %-8s torch %s\n' "$idx" "$(curl -fsS "https://download.pytorch.org/whl/$idx/torch/" | grep -oE "torch-[0-9.]+(%2B|\+)$idx-cp312" | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | sort -uV | tail -3 | tr '\n' ' ')"
  done
  if [ "${#NEW_TORCH[@]}" = 3 ]; then
    PKGS=(torch torchvision torchaudio)
    for idx in cpu cu130 rocm7.2 xpu; do for i in 0 1 2; do p="${PKGS[$i]}"
      grep -qE "$p-${NEW_TORCH[$i]//./\\.}(%2B|\+)$idx-cp312" <<<"$(curl -fsS "https://download.pytorch.org/whl/$idx/$p/")" || die "$p ${NEW_TORCH[$i]} not on the $idx index"
    done; done
    pin TORCH_VERSION "${NEW_TORCH[0]}"; pin TORCHVISION_VERSION "${NEW_TORCH[1]}"; pin TORCHAUDIO_VERSION "${NEW_TORCH[2]}"
  else info "  keeping torch $TORCH_VERSION (--torch to change)"; fi
  pin TORCH_DIRECTML_VERSION "$(curl -fsSL https://pypi.org/pypi/torch-directml/json | python3 -c 'import json,sys; print(json.load(sys.stdin)["info"]["version"])')"

  info "Intel GPU driver (user space, --gpu intel on Linux)"
  # Release notes of compute-runtime name the IGC, gmmlib and level-zero versions it was tested
  # with; GitHub gives each asset's SHA-256 ("digest")
  eval "$(python3 - <<'PY'
import json, re, urllib.request
def get(u): return json.load(urllib.request.urlopen(urllib.request.Request(u, headers={"Accept": "application/vnd.github+json"})))
def sha(rel, pat):
    a = [x for x in rel["assets"] if re.fullmatch(pat, x["name"])]
    assert len(a) == 1 and (a[0].get("digest") or "").startswith("sha256:"), f"asset {pat}"
    return a[0]["digest"][7:]
cr = get("https://api.github.com/repos/intel/compute-runtime/releases/latest"); v = cr["tag_name"]; body = cr["body"]
igc = re.search(r"intel-graphics-compiler@v([0-9.]+)", body).group(1)
gmm = re.search(r"intel-gmmlib-([0-9.]+)", body).group(1)
lz = re.search(r"level-zero@v([0-9.]+)", body).group(1)
ig = get(f"https://api.github.com/repos/intel/intel-graphics-compiler/releases/tags/v{igc}")
core = [x["name"] for x in ig["assets"] if re.fullmatch(r"intel-igc-core-2_.*_amd64\.deb", x["name"])][0]
build = re.search(r"\+([0-9]+)_amd64", core).group(1)
lzr = get(f"https://api.github.com/repos/oneapi-src/level-zero/releases/tags/v{lz}")
pins = {"INTEL_COMPUTE_RUNTIME_VERSION": v, "INTEL_GMMLIB_VERSION": gmm, "INTEL_IGC_VERSION": igc, "INTEL_IGC_BUILD": build,
        "LEVEL_ZERO_VERSION": lz,
        "INTEL_SHA256_libze_intel_gpu1": sha(cr, rf"libze-intel-gpu1_{re.escape(v)}-0_amd64\.deb"),
        "INTEL_SHA256_intel_opencl_icd": sha(cr, rf"intel-opencl-icd_{re.escape(v)}-0_amd64\.deb"),
        "INTEL_SHA256_libigdgmm12": sha(cr, rf"libigdgmm12_{re.escape(gmm)}_amd64\.deb"),
        "INTEL_SHA256_igc_core": sha(ig, rf"intel-igc-core-2_{re.escape(igc)}\+{build}_amd64\.deb"),
        "INTEL_SHA256_igc_opencl": sha(ig, rf"intel-igc-opencl-2_{re.escape(igc)}\+{build}_amd64\.deb"),
        "LEVEL_ZERO_SHA256_libze1": sha(lzr, rf"libze1_{re.escape(lz)}\+u24\.04_amd64\.deb")}
for k, val in pins.items(): print(f"pin {k} {val};")
PY
)"

  info "Models"
  r="$(hf_rev "$SD15_REPO")"; pin SD15_REVISION "$r"; pin SD15_SHA256 "$(hf_sha "$SD15_REPO" "$r" "$SD15_FILE")"
  r="$(hf_rev "$QWEN21_REPO")"; pin QWEN21_REVISION "$r"
  for f in UNET TE VAE; do v="QWEN21_${f}_FILE"; pin "QWEN21_${f}_SHA256" "$(hf_sha "$QWEN21_REPO" "$r" "${!v}")"; done
  r="$(hf_rev "$ACE15_REPO")"; pin ACE15_REVISION "$r"
  for f in UNET TE1 TE2 VAE; do v="ACE15_${f}_FILE"; pin "ACE15_${f}_SHA256" "$(hf_sha "$ACE15_REPO" "$r" "${!v}")"; done
  r="$(hf_rev "$WAN22_REPO")"; pin WAN22_REVISION "$r"
  for f in UNET TE VAE; do v="WAN22_${f}_FILE"; pin "WAN22_${f}_SHA256" "$(hf_sha "$WAN22_REPO" "$r" "${!v}")"; done
  for f in HIGH LOW LORA_HIGH LORA_LOW VAE; do v="WAN22_14B_${f}_FILE"; pin "WAN22_14B_${f}_SHA256" "$(hf_sha "$WAN22_REPO" "$r" "${!v}")"; done
  r="$(hf_rev "$SDXL_REPO")"; pin SDXL_REVISION "$r"; pin SDXL_SHA256 "$(hf_sha "$SDXL_REPO" "$r" "$SDXL_FILE")"
  r="$(hf_rev "$ANIMATEDIFF_REPO")"; pin ANIMATEDIFF_REVISION "$r"; pin ANIMATEDIFF_SHA256 "$(hf_sha "$ANIMATEDIFF_REPO" "$r" "$ANIMATEDIFF_FILE")"
  r="$(hf_rev rhasspy/piper-voices)"; pin PIPER_VOICES_REVISION "$r"
  for key in $(grep -oE '^PIPER_SHA256_[A-Za-z0-9_]+_onnx=' "$VF" | sed 's/_onnx=$//; s/^PIPER_SHA256_//'); do
    voice="$(sed -E 's/^([a-z]+_[A-Z]+)_(.+)_(x_low|low|medium|high)$/\1-\2-\3/' <<<"$key")"
    [[ "$voice" =~ ^(([a-z]{2,3})_[A-Z]{2})-([A-Za-z0-9_]+)-(x_low|low|medium|high)$ ]] || continue
    path="${BASH_REMATCH[2]}/${BASH_REMATCH[1]}/${BASH_REMATCH[3]}/${BASH_REMATCH[4]}/$voice"
    pin "PIPER_SHA256_${key}_onnx" "$(hf_sha rhasspy/piper-voices "$r" "$path.onnx")"
    pin "PIPER_SHA256_${key}_onnx_json" "$(hf_sha rhasspy/piper-voices "$r" "$path.onnx.json")"
  done
  pin WHISPER_SMALL_REVISION "$(hf_rev Systran/faster-whisper-small)"

  info "Container images"
  sed -i -E "s|image: ollama/ollama:[^@ ]+@sha256:[0-9a-f]+|image: ollama/ollama:$ov@sha256:0|" "$ROOT/compose.yaml"
  while read -r ref; do
    name="${ref%@*}"; repo="${name%:*}"; tag="${name##*:}"; d="$(hub_digest "$repo" "$tag")"
    [ -n "$d" ] || die "No digest for $name"
    sed -i "s|$ref|$name@$d|" "$ROOT/compose.yaml" "$ROOT/Dockerfile"; printf '  %-32s %s\n' "$name" "$d"
  done < <(grep -hoE '[a-z0-9./-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]+' "$ROOT/compose.yaml" "$ROOT/Dockerfile" | sort -u)
  # shellcheck source=../versions.env
  source "$VF"
fi

info "Python locks (resolved in python:3.12-slim, like the images)"
PYIMG="$(grep -oE 'python:[^ ]+@sha256:[0-9a-f]+' "$ROOT/Dockerfile")"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
curl -fsSL "https://raw.githubusercontent.com/Comfy-Org/ComfyUI/$COMFYUI_COMMIT/requirements.txt" > "$T/comfyui.in"
curl -fsSL "https://raw.githubusercontent.com/Kosinkadink/ComfyUI-VideoHelperSuite/$VIDEOHELPERSUITE_COMMIT/requirements.txt" >> "$T/comfyui.in" || true
docker run --rm -e "DML=$TORCH_DIRECTML_VERSION" -v "$ROOT:/src:ro" -v "$T:/t" -w /tmp "$PYIMG" sh -ec '
  pip install -q pip-tools uv 2>/dev/null; cp /src/pyproject.toml .; mkdir jarvis; touch jarvis/__init__.py
  C="pip-compile -q --strip-extras --allow-unsafe --no-header"
  $C --generate-hashes -o /t/api.lock pyproject.toml
  $C --generate-hashes --index-url https://download.pytorch.org/whl/cpu --extra-index-url https://pypi.org/simple \
    --extra audio -o /t/audio.lock pyproject.toml
  grep -vE "^\s*(#|$)" /t/comfyui.in > comfyui.in
  $C --no-annotate --no-emit-index-url --extra-index-url https://download.pytorch.org/whl/cpu -o /t/comfyui.txt comfyui.in
  echo "torch-directml==$DML" >> comfyui.in
  uv pip compile -q --python-platform x86_64-pc-windows-msvc --python-version 3.12 --no-header --no-annotate comfyui.in -o /t/directml.txt
  cp /src/requirements/clone.in /src/requirements/clone-overrides.txt .
  uv pip compile -q --python-version 3.12 --generate-hashes --no-header --emit-index-url \
    --index-url https://download.pytorch.org/whl/cpu --extra-index-url https://pypi.org/simple \
    --index-strategy unsafe-best-match --override clone-overrides.txt pyproject.toml clone.in -o /t/clone.lock
  cp /src/requirements/studio.in /src/requirements/studio-overrides.txt .
  uv pip compile -q --python-version 3.12 --generate-hashes --no-header --emit-index-url \
    --index-url https://download.pytorch.org/whl/cpu --extra-index-url https://pypi.org/simple \
    --index-strategy unsafe-best-match --override studio-overrides.txt pyproject.toml studio.in -o /t/studio.lock
  chown -R '"$(id -u):$(id -g)"' /t'
cp "$T/api.lock" "$T/audio.lock" "$ROOT/requirements/"
{ sed -n '1,4p' "$ROOT/requirements/clone.lock"; cat "$T/clone.lock"; } > "$T/clone.with-header" \
  && mv "$T/clone.with-header" "$ROOT/requirements/clone.lock"
{ sed -n '1,4p' "$ROOT/requirements/studio.lock"; cat "$T/studio.lock"; } > "$T/studio.with-header" \
  && mv "$T/studio.with-header" "$ROOT/requirements/studio.lock"
{ echo "# ComfyUI $COMFYUI_VERSION + VideoHelperSuite dependencies, resolved for Python 3.12 (scripts/update-pins.sh)."
  echo "# Used as pip constraints (-c): versions only, so the same file works on Linux and Windows."
  echo "# torch / torchvision / torchaudio are not here: TORCH_VERSION in versions.env and the GPU index decide them."
  grep -vE '^(torch|torchvision|torchaudio)==' "$T/comfyui.txt"; } > "$ROOT/requirements/comfyui-constraints.txt"
{ echo "# ComfyUI $COMFYUI_VERSION + VideoHelperSuite dependencies for -Gpu directml (Windows, Python 3.12), resolved"
  echo "# by scripts/update-pins.sh with uv for the Windows platform. torch-directml locks torch $(grep -oE '^torch==[^ ]+' "$T/directml.txt" | cut -d= -f3),"
  echo "# so some packages are older than in comfyui-constraints.txt (e.g. kornia)."
  grep -vE '^\s*(#|$)' "$T/directml.txt"; } > "$ROOT/requirements/comfyui-constraints-directml.txt"
info "Done. Review: git diff -- versions.env compose.yaml Dockerfile requirements/"
