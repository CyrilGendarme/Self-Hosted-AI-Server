#!/usr/bin/env bash
# Maintainer tool: pins every Piper voice of some languages (best quality per voice) at
# PIPER_VOICES_REVISION, with the SHA-256 of each file, into requirements/piper-voices.lock.
# Hugging Face gives the .onnx SHA-256; the small .onnx.json files are downloaded and hashed.
#   scripts/pin-piper-voices.sh en fr
source "$(dirname "$0")/lib.sh"
[ $# -gt 0 ] || die "Languages expected, e.g. en fr"
python3 -I - "$PIPER_VOICES_REVISION" "$ROOT/requirements/piper-voices.lock" "$@" <<'PY'
import hashlib, json, sys, urllib.request
rev, out, langs = sys.argv[1], sys.argv[2], sys.argv[3:]
base = f"https://huggingface.co/rhasspy/piper-voices/resolve/{rev}"
get = lambda url: urllib.request.urlopen(url, timeout=60).read()
index = json.loads(get(f"{base}/voices.json"))
RANK = {"x_low": 0, "low": 1, "medium": 2, "high": 3}
SKIP = {"en_US-libritts-high"}  # same 904 speakers as libritts_r, whose audio was restored (cleaner)
best = {}
for key, v in index.items():
    if v["language"]["family"] in langs and key not in SKIP:
        k = (v["language"]["code"], v["name"])
        if k not in best or RANK[v["quality"]] > RANK[index[best[k]]["quality"]]:
            best[k] = key
lines = []
for key in sorted(best.values()):
    v = index[key]
    folder = f'{v["language"]["family"]}/{v["language"]["code"]}/{v["name"]}/{v["quality"]}'
    tree = json.loads(get(f"https://huggingface.co/api/models/rhasspy/piper-voices/tree/{rev}/{folder}"))
    onnx = next(f["lfs"]["oid"] for f in tree if f["path"].endswith(f"{key}.onnx"))
    js = hashlib.sha256(get(f"{base}/{folder}/{key}.onnx.json")).hexdigest()
    lines.append(f"{key} {onnx} {js}")
    print(key, v["num_speakers"], "speaker(s)", file=sys.stderr)
with open(out, "w") as f:
    f.write(f"# Piper voices pinned at {rev} (scripts/pin-piper-voices.sh {' '.join(langs)})\n"
            "# voice  sha256(.onnx)  sha256(.onnx.json)\n" + "\n".join(lines) + "\n")
PY
info "Pinned in requirements/piper-voices.lock"
