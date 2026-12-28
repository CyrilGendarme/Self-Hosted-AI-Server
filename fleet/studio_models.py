"""The models of the studio voices (fleet capability "studio"): which are on this machine, download, remove.

Standard library only: the window and the command line use it before anything is installed for these voices.
The files land where the studio worker looks for them (jarvis/engines/studio.py), at the same revisions
(tests/test_node_gui.py compares them): a model downloaded here is not downloaded again by its first job.

    python3 fleet/studio_models.py FOLDER NAME...     NAME: qwen, voxcpm, ming, or pocket:fr, pocket:en...
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath

SITE = "https://huggingface.co"
IGNORED = ("*.md", "assets/*", "figures/*")  # as ensure_model() of jarvis/engines/studio.py
# Downloaded whole: name -> (repository, revision)
REPOSITORIES = {
    "qwen": ("Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice", "0c0e3051f131929182e2c023b9537f8b1c68adfe"),
    "voxcpm": ("openbmb/VoxCPM2", "7936080b41163874f38610f46f438e2c0757f9fd"),
    "ming": ("inclusionAI/Ming-3.0-tts-0.5b", "ffd36ab5764c39c7e5565dfed66a3aeeced58ab9"),
}
# Pocket TTS: one model per language, in a Hugging Face cache, at the revisions its package asks for
# (pocket_tts/config/<model>.yaml; the voices: pocket_tts/utils/utils.py)
POCKET_REPOSITORY = "kyutai/pocket-tts-without-voice-cloning"
POCKET_VOICES_REVISION = "a7056f505a4a8ca72d8b5fb1440071d6f1a35739"
_A, _B = "1e08e6a23401048648a9fdcfde2f89348215c2a7", "4e1e0a3e611c51c0b4ed8174fc10f32a54644303"
POCKET = {  # language -> (model, revision of its weights, of its tokenizer, voices)
    "en": ("english", POCKET_VOICES_REVISION, "00eac05ed3d16bdc3f6b5d598874019c34a89214",
           "alba anna azelma caro_davy eponine eve fantine jane mary vera bill_boerst charles george javert "
           "marius michael paul peter_yearsley stuart_bell"),
    "fr": ("french_24l", _A, "8843db76457a91db32077edf8dfcd1c0e3e755fd", "estelle"),
    "de": ("german_24l", _B, _B, "juergen"),
    "es": ("spanish_24l", _B, _B, "lola"),
    "it": ("italian_24l", _A, _B, "giovanni"),
    "pt": ("portuguese_24l", _B, _B, "rafael"),
    "nl": ("dutch_24l", _B, _B, "daan"),
}
NAMES = (*(f"pocket:{language}" for language in POCKET), *REPOSITORIES)


def pack_of(name: str) -> str:
    return name.partition(":")[0]


def _pocket_files(language: str) -> list[tuple[str, str]]:
    """[(revision, path in the repository)] of one language."""
    model, weights, tokenizer, voices = POCKET[language]
    base = f"languages/{model}"
    return [(weights, f"{base}/model.safetensors"), (tokenizer, f"{base}/tokenizer.json"),
            *((POCKET_VOICES_REVISION, f"{base}/embeddings/{v}.safetensors") for v in voices.split())]


def _pocket_repository(folder: Path) -> Path:
    return folder / "pocket" / "hub" / ("models--" + POCKET_REPOSITORY.replace("/", "--"))


def _pocket_path(folder: Path, revision: str, path: str) -> Path:
    return _pocket_repository(folder) / "snapshots" / revision / path


def _check(name: str) -> None:
    if name not in NAMES:
        raise ValueError(f"No such studio model: {name} (one of {', '.join(NAMES)})")


def downloaded(folder: Path, name: str) -> bool:
    """Complete on this machine, at the revision the worker uses."""
    _check(name)
    pack, _, language = name.partition(":")
    if language:
        return all(_pocket_path(folder, r, p).is_file() for r, p in _pocket_files(language))
    marker = folder / pack / ".revision"
    return marker.is_file() and marker.read_text().strip() == REPOSITORIES[pack][1]


def packs_here(folder: Path) -> list[str]:
    """The packs with at least one complete model here."""
    return list(dict.fromkeys(pack_of(n) for n in NAMES if downloaded(folder, n)))


def _own_files(folder: Path, name: str) -> list[Path]:
    """Every file of this model here, unfinished downloads included."""
    pack, _, language = name.partition(":")
    if not language:
        return [f for f in (folder / pack).rglob("*") if f.is_file() or f.is_symlink()]
    snapshots = _pocket_repository(folder) / "snapshots"
    return [f for f in snapshots.glob(f"*/languages/{POCKET[language][0]}/**/*") if f.is_file() or f.is_symlink()]


def size(folder: Path, name: str) -> int:
    """Bytes on this machine, an unfinished download included."""
    _check(name)
    return sum(f.stat().st_size for f in _own_files(folder, name) if f.is_file())


def remove(folder: Path, name: str) -> int:
    """Deletes this model from the machine; the bytes freed."""
    _check(name)
    freed = size(folder, name)
    pack, _, language = name.partition(":")
    if not language:
        if (folder / pack).is_dir():
            shutil.rmtree(folder / pack)
        return freed
    repository = _pocket_repository(folder)
    mine = _own_files(folder, name)
    blobs = {f.resolve() for f in mine if f.is_symlink()}  # downloaded by the worker: links to blobs/
    for f in mine:
        f.unlink()
    kept = {f.resolve() for f in (repository / "snapshots").rglob("*") if f.is_symlink()}
    for blob in blobs - kept:
        if (repository / "blobs").resolve() in blob.parents:  # never outside the cache
            blob.unlink(missing_ok=True)
    return freed


# -- Download

def _open(url: str, headers: dict | None = None):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "studio-models", **(headers or {})}),
                                  timeout=60)


def _listing(repository: str, revision: str) -> dict[str, dict]:
    """path -> {size, sha256 (large files)} at this revision."""
    with _open(f"{SITE}/api/models/{repository}/revision/{revision}?blobs=true") as answer:
        files = json.load(answer)["siblings"]
    out = {}
    for f in files:
        path = PurePosixPath(f["rfilename"])
        if path.is_absolute() or ".." in path.parts or "\\" in f["rfilename"] or ":" in f["rfilename"]:
            raise ValueError(f"Unexpected file name: {f['rfilename']}")
        out[f["rfilename"]] = {"size": f.get("size") or 0, "sha256": (f.get("lfs") or {}).get("sha256")}
    return out


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def _fetch(url: str, to: Path, expected: dict, tell) -> None:
    """One file, checked, continued where an earlier try stopped (<name>.part)."""
    if to.is_file() and to.stat().st_size == expected["size"]:
        tell(expected["size"])
        return
    to.parent.mkdir(parents=True, exist_ok=True)
    part = to.with_name(to.name + ".part")
    for attempt in range(5):
        have = part.stat().st_size if part.exists() else 0
        if have > expected["size"]:
            part.unlink()
            have = 0
        try:
            if have < expected["size"] or not part.exists():
                with _open(url, {"Range": f"bytes={have}-"} if have else None) as answer:
                    resumed = have and answer.status == 206
                    if resumed:
                        tell(have)
                    with part.open("ab" if resumed else "wb") as out:
                        while block := answer.read(1 << 20):
                            out.write(block)
                            tell(len(block))
                    if part.stat().st_size < expected["size"]:
                        raise OSError("connection cut")
            else:
                tell(have)
            break
        except (OSError, urllib.error.URLError) as e:  # HTTPError included
            if isinstance(e, urllib.error.HTTPError) and e.code < 500 or attempt == 4:
                raise
            print(f"  {e}: trying again", flush=True)
            tell(-(part.stat().st_size if part.exists() else 0))
            time.sleep(2 ** attempt)
    if part.stat().st_size != expected["size"] or expected["sha256"] and _sha256(part) != expected["sha256"]:
        part.unlink()
        raise ValueError(f"{to.name}: what arrived is not the expected file. Try again.")
    os.replace(part, to)


def download(folder: Path, name: str) -> None:
    _check(name)
    if downloaded(folder, name):
        print(f"{name}: already here", flush=True)
        return
    pack, _, language = name.partition(":")
    if language:
        listings = {r: _listing(POCKET_REPOSITORY, r) for r in {r for r, _ in _pocket_files(language)}}
        files = [(f"{SITE}/{POCKET_REPOSITORY}/resolve/{r}/{p}", _pocket_path(folder, r, p), listings[r][p])
                 for r, p in _pocket_files(language)]
    else:
        repository, revision = REPOSITORIES[pack]
        files = [(f"{SITE}/{repository}/resolve/{revision}/{p}", folder / pack / p, info)
                 for p, info in _listing(repository, revision).items()
                 if not any(fnmatch.fnmatch(p, pattern) for pattern in IGNORED)]
    total = sum(info["size"] for *_, info in files)
    folder.mkdir(parents=True, exist_ok=True)
    room = shutil.disk_usage(folder).free
    if room < total - size(folder, name) + 1e9:
        raise ValueError(f"{name} needs {total / 1e9:.1f} GB, and {room / 1e9:.1f} GB are free on this disk")
    print(f"{name}: {total / 1e9:.1f} GB into {folder / pack}", flush=True)
    done, told = 0, -1

    def tell(count: int) -> None:
        nonlocal done, told
        done += count
        step = int(20 * done / total) if total else 20
        if step > told:
            told = step
            print(f"  {done / 1e9:.1f} of {total / 1e9:.1f} GB ({5 * step} %)", flush=True)

    for url, to, info in files:
        _fetch(url, to, info, tell)
    if not language:
        (folder / pack / ".revision").write_text(REPOSITORIES[pack][1])
    print(f"{name}: downloaded", flush=True)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        for name in argv[1:]:
            _check(name)
        for name in argv[1:]:
            download(Path(argv[0]), name)
    except (OSError, ValueError, KeyError) as e:
        print(f"Not downloaded: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped: the next download continues from here.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
