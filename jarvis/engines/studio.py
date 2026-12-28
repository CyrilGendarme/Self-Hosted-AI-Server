"""Studio voices: higher quality speech models, run on the CPU, for jobs that may take long.

Runs inside the studio worker only (fleet capability "studio", requirements/studio.lock). Four packs,
each downloaded on its first job, at a pinned revision, into JARVIS_STUDIO_DIR/<pack>:

    pocket   Pocket TTS (Kyutai; code MIT, weights CC BY 4.0)   ~0.2-0.7 GB per language
    qwen     Qwen3-TTS 1.7B CustomVoice (Apache 2.0)            ~4.5 GB
    voxcpm   VoxCPM2 (OpenBMB, Apache 2.0)                      ~5 GB
    ming     Ming-3.0-tts 0.5b (Ant Group, MIT)                 ~3 GB, code in jarvis/vendor/ming_tts

Voices: <pack>:<language>-<name>, the same on every server: "qwen:fr-serena". VoxCPM2 has no voice of its
own and Ming only English and Chinese ones: they speak in the reference voices of studio_voices/, which are
synthetic (made with VoxCPM2 from a description: nobody's voice). One pack is in memory at a time.
"""

import logging
import os
import re
import sys
import threading
import time
import wave
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from jarvis.config import get_settings
from jarvis.engines import EngineError

log = logging.getLogger("jarvis.studio")
REFERENCES = Path(__file__).with_name("studio_voices")
VENDOR = Path(__file__).resolve().parent.parent / "vendor" / "ming_tts"


@dataclass(frozen=True)
class Pack:
    name: str
    title: str
    repo: str            # Hugging Face
    revision: str        # "": pinned by the package itself (pocket-tts)
    size_gb: float       # downloaded (pocket: per language)
    memory_gb: float     # free memory it needs, measured on a CPU
    chunk_chars: int     # spoken in one go: longer text is cut at sentences
    pace: float          # seconds of work per second of speech, on 6 fast cores


PACKS = {p.name: p for p in (
    Pack("pocket", "Pocket TTS", "kyutai/pocket-tts-without-voice-cloning", "", 0.7, 3, 250, 1),
    Pack("qwen", "Qwen3-TTS", "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
         "0c0e3051f131929182e2c023b9537f8b1c68adfe", 4.5, 6, 300, 2),
    Pack("voxcpm", "VoxCPM2", "openbmb/VoxCPM2", "7936080b41163874f38610f46f438e2c0757f9fd", 5.0, 12, 250, 5),
    Pack("ming", "Ming-3.0", "inclusionAI/Ming-3.0-tts-0.5b",
         "ffd36ab5764c39c7e5565dfed66a3aeeced58ab9", 3.0, 10, 200, 2),
)}

F, M = "female", "male"
# Pocket TTS: each language's own voices. Left out: cosette and jean (recordings not free for commercial use).
POCKET_MODELS = {"en": "english", "fr": "french_24l", "de": "german_24l", "es": "spanish_24l",
                 "it": "italian_24l", "pt": "portuguese_24l", "nl": "dutch_24l"}
POCKET = {
    "en": {"alba": F, "anna": F, "azelma": F, "caro_davy": F, "eponine": F, "eve": F, "fantine": F, "jane": F,
           "mary": F, "vera": F, "bill_boerst": M, "charles": M, "george": M, "javert": M, "marius": M,
           "michael": M, "paul": M, "peter_yearsley": M, "stuart_bell": M},
    "fr": {"estelle": F}, "de": {"juergen": M}, "es": {"lola": F}, "it": {"giovanni": M},
    "pt": {"rafael": M}, "nl": {"daan": M},
}
# Qwen3-TTS: its speakers all speak its ten languages
QWEN_LANGUAGES = {"zh": "Chinese", "en": "English", "ja": "Japanese", "ko": "Korean", "de": "German",
                  "fr": "French", "ru": "Russian", "pt": "Portuguese", "es": "Spanish", "it": "Italian"}
QWEN = {"serena": F, "vivian": F, "ono_anna": F, "sohee": F, "ryan": M, "aiden": M, "dylan": M, "eric": M,
        "uncle_fu": M}
# The reference voices: studio_voices/<language>-<name>.ogg
REFERENCE = {
    "fr": {"claire": F, "lea": F, "henri": M, "julien": M},
    "en": {"grace": F, "emily": F, "arthur": M, "jack": M},
    "nl": {"anneke": F, "sanne": F, "willem": M, "bram": M},
    "de": {"johanna": F, "lena": F, "friedrich": M, "lukas": M},
    "es": {"carmen": F, "lucia": F, "fernando": M, "diego": M},
    "it": {"giulia": F, "chiara": F, "lorenzo": M, "matteo": M},
    "pt": {"beatriz": F, "ines": F, "antonio": M, "tiago": M},
    "pl": {"magda": F, "zosia": F, "andrzej": M, "kuba": M},
    "zh": {"meilin": F, "xiaoyu": F, "jianguo": M, "haoran": M},
    "ja": {"haruka": F, "yui": F, "kenji": M, "sota": M},
    "ko": {"minji": F, "soyeon": F, "sangho": M, "junho": M},
    "hi": {"kavita": F, "priya": F, "rajesh": M, "arjun": M},
}
MING_LANGUAGES = {"zh": "Chinese", "en": "English", "de": "German", "es": "Spanish", "fr": "French",
                  "ko": "Korean", "ja": "Japanese"}
# What the reference voices say (Ming takes the clip with its text)
REFERENCE_TEXTS = {
    "fr": "Chaque matin, le marché s'éveille doucement. Les commerçants installent leurs étals, et l'odeur du pain "
          "chaud envahit la place.",
    "en": "Every morning, the market slowly comes to life. The traders set up their stalls, and the smell of warm "
          "bread fills the square.",
    "de": "Jeden Morgen erwacht der Markt langsam zum Leben. Die Händler bauen ihre Stände auf, und der Duft von "
          "warmem Brot erfüllt den Platz.",
    "es": "Cada mañana, el mercado despierta poco a poco. Los vendedores montan sus puestos, y el olor a pan "
          "caliente llena la plaza.",
    "zh": "每天清晨，集市慢慢热闹起来。商贩们摆好摊位，热面包的香味弥漫在整个广场上。",
    "ja": "毎朝、市場はゆっくりと目を覚まします。商人たちが屋台を並べ、焼きたてのパンの香りが広場に広がります。",
    "ko": "매일 아침 시장은 천천히 깨어납니다. 상인들이 가판대를 펼치고, 따뜻한 빵 냄새가 광장을 가득 채웁니다.",
}
MING_OWN = {"emma": ("US_Emma", "en-US", F), "george": ("UK_George", "en-GB", M)}  # its built-in English voices


def _catalogue() -> dict[str, dict]:
    out = {}

    def add(pack: str, language: str, name: str, gender: str, tag: str | None = None):
        voice = f"{pack}:{language}-{name}"
        out[voice] = {"id": voice, "name": name, "engine": pack, "language": tag or language, "gender": gender}

    for language, names in POCKET.items():
        for name, gender in names.items():
            add("pocket", language, name, gender)
    for language in QWEN_LANGUAGES:
        for name, gender in QWEN.items():
            add("qwen", language, name, gender)
    for pack, languages in (("voxcpm", REFERENCE), ("ming", MING_LANGUAGES)):
        for language in languages:
            for name, gender in REFERENCE[language].items():
                add(pack, language, name, gender)
    for name, (_, tag, gender) in MING_OWN.items():
        add("ming", "en", name, gender, tag)
    return out


VOICES = _catalogue()


def pack_of(voice: str | None) -> str | None:
    """The pack of a studio voice ("qwen:fr-serena" -> qwen), None for any other voice."""
    prefix, colon, _ = (voice or "").partition(":")
    return prefix if colon and prefix in PACKS else None


def voice_details(packs=tuple(PACKS)) -> list[dict]:
    return [dict(v) for v in VOICES.values() if v["engine"] in packs]


# ---------------------------------------------------------------- text

_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")

SENTENCE_END = re.compile(r"(?<=[.!?…;])\s+|(?<=[。！？；])\s*")


def chunks(text: str, limit: int) -> list[str]:
    """Sentences grouped up to `limit` characters (one longer than that is cut at a comma, else a space),
    never across two paragraphs. Chinese, Japanese: half of it, a character is a whole syllable there."""
    if len(_CJK.findall(text)) > len(text) / 3:
        limit //= 2
    out = []
    for paragraph in re.split(r"\n+", text.strip()):
        current = ""
        for sentence in SENTENCE_END.split(paragraph.strip()):
            while len(sentence) > limit:
                cut = max(sentence.rfind(c, limit // 2, limit) for c in ",，、:") + 1
                cut = cut or sentence.rfind(" ", limit // 2, limit) + 1 or limit
                if current:
                    out.append(current)
                    current = ""
                out.append(sentence[:cut].strip())
                sentence = sentence[cut:].strip()
            if current and len(current) + 1 + len(sentence) > limit:
                out.append(current)
                current = sentence
            else:
                current = f"{current} {sentence}".strip()
        if current:
            out.append(current)
    return [c for c in out if any(ch.isalnum() for ch in c)]


# 1987, 12,5, 3.5, 1 250 000, 1.250.000, with what follows it directly ("24h")
_NUMBER = re.compile(r"(?<![\w.,])([1-9]\d{0,2}(?:[ .,\u00a0\u202f]\d{3})+|\d+)(?:([.,])(\d+))?(?![.,]?\d)([^\W\d_]*)")
_ORDINALS = {"en": ("st", "nd", "rd", "th"), "fr": ("er", "re", "e", "ème", "eme", "nd", "nde"), "nl": ("e", "de", "ste")}

_TIME = re.compile(r"(?<!\d)([01]?\d|2[0-4])\s?[h:]\s?([0-5]\d)(?![\d:])")
_PERCENT = {"en": "percent", "fr": "pour cent", "de": "Prozent", "es": "por ciento", "it": "per cento",
            "pt": "por cento", "nl": "procent"}


def spell_numbers(text: str, language: str) -> str:
    """Numbers in words, for a model that cannot read digits (Pocket TTS stops at them)."""
    from num2words import num2words

    def words(match) -> str:
        whole, point, decimals, unit = match.groups()
        plain = whole.isdigit()
        number = int(re.sub(r"\D", "", whole))
        try:
            if point:
                return num2words(f"{number}.{decimals}", lang=language) + (f" {unit}" if unit else "")
            if unit and unit.lower() in _ORDINALS.get(language, ()):
                return num2words(number, lang=language, to="ordinal")
            year = plain and 1100 <= number <= 1999 and language in ("en", "de") and not unit
            said = num2words(number, lang=language, to="year" if year else "cardinal")
        except (NotImplementedError, OverflowError, ValueError):
            return match.group(0)
        return f"{said} {unit}" if unit else said

    hours = " heures " if language == "fr" else " "
    text = _TIME.sub(lambda m: f"{int(m[1])}{hours}" + (m[2] if int(m[2]) else ""), text)
    if language == "fr":
        text = re.sub(r"(?<=\d)\s?h\b", " heures", text)
    text = re.sub(r"(?<=\d)\s?%", f" {_PERCENT.get(language, '%')}", text)
    return re.sub(r" {2,}", " ", _NUMBER.sub(words, text))


def plausible(text: str, seconds: float) -> bool:
    """Whether a clip of this length can be this text: these models sometimes stop early, skipping the
    rest, or go on babbling or silent (13 to 17 letters a second when read normally, 4 to 5 Asian
    characters)."""
    asian = len(_CJK.findall(text))
    usual = asian / 4.5 + (sum(ch.isalnum() for ch in text) - asian) / 13
    return usual * (0.6 if usual > 5 else 0.35) - 0.5 <= seconds <= usual * 2.2 + 3


# ---------------------------------------------------------------- models

_lock = threading.Lock()
_loaded: dict[str, object] = {}  # the one pack in memory: {key: speak}


def folder(pack: str) -> Path:
    return Path(get_settings().studio_dir) / pack


def _tree_size(path: Path) -> int:
    total = 0
    for root, _, names in os.walk(path):
        for name in names:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:  # renamed meanwhile
                pass
    return total


def _watched(work, path: Path, expected_gb: float, progress):
    """work() in a thread, its download told by progress(0 to 1) twice a minute: a job that moves."""
    result, error = [], []

    def run():
        try:
            result.append(work())
        except Exception as e:
            error.append(e)

    before = _tree_size(path)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    told = time.monotonic()
    while thread.is_alive():
        thread.join(1)
        if progress and time.monotonic() - told > 30:
            told = time.monotonic()
            progress(min(0.99, (_tree_size(path) - before) / (expected_gb * 1e9)))
    if error:
        raise error[0]
    return result[0]


def ensure_model(pack: str, progress=None) -> Path:
    """The pack's files, downloaded once at the pinned revision."""
    p, path = PACKS[pack], folder(pack)
    marker = path / ".revision"
    if marker.is_file() and marker.read_text().strip() == p.revision:
        return path
    path.mkdir(parents=True, exist_ok=True)

    def download():
        from huggingface_hub import snapshot_download

        snapshot_download(repo_id=p.repo, revision=p.revision, local_dir=str(path),
                          ignore_patterns=["*.md", "assets/*", "figures/*"])

    log.info("Downloading %s (~%.1f GB)", p.title, p.size_gb)
    try:
        _watched(download, path, p.size_gb, progress)
    except Exception as e:
        raise EngineError(f"{p.title} not downloadable ({p.repo}@{p.revision[:12]}): {e}") from e
    marker.write_text(p.revision)
    return path


def _check_memory(p: Pack) -> None:
    """Refuse to load what the machine cannot hold: it would freeze, or lose its other work."""
    try:
        import psutil
    except ImportError:
        return
    free = psutil.virtual_memory().available / 1e9
    if free < p.memory_gb:
        raise EngineError(f"{p.title} needs about {p.memory_gb:.0f} GB of free memory; this server has {free:.1f} GB")


def _reference(language: str, name: str) -> Path:
    path = REFERENCES / f"{language}-{name}.ogg"
    if not path.is_file():
        raise EngineError(f"Reference voice {path.name} missing on this server")
    return path


# Each loader returns speak(text, language, name, seed) -> (mono float samples, sample rate)


def _load_pocket(language: str, progress):
    from pocket_tts import TTSModel

    model = _watched(lambda: TTSModel.load_model(language=POCKET_MODELS[language]), folder("pocket"),
                     PACKS["pocket"].size_gb, progress)
    states = {}

    def speak(text, language, name, seed):
        if name not in states:
            states[name] = model.get_state_for_audio_prompt(name)
        return model.generate_audio(states[name], spell_numbers(text, language)), model.sample_rate

    return speak


def _load_qwen(language: str, progress):
    import torch

    path = ensure_model("qwen", progress)
    from qwen_tts import Qwen3TTSModel

    # bfloat16: twice less memory and faster than float32 here, even without processor support for it
    model = Qwen3TTSModel.from_pretrained(str(path), device_map="cpu", dtype=torch.bfloat16,
                                          attn_implementation="sdpa")

    def speak(text, language, name, seed):
        wavs, rate = model.generate_custom_voice(text=text, language=QWEN_LANGUAGES[language], speaker=name)
        return wavs[0], rate

    return speak


def _load_voxcpm(language: str, progress):
    path = ensure_model("voxcpm", progress)
    from voxcpm import VoxCPM

    model = VoxCPM.from_pretrained(str(path), load_denoiser=False, optimize=False, device="cpu")

    def speak(text, language, name, seed):
        # A text starting with parentheses would be read as a description of the voice
        text = re.sub(r"^\s*[(（]([^)）]*)[)）]", r"\1", text)
        audio = model.generate(text=text, reference_wav_path=str(_reference(language, name)),
                               cfg_value=2.0, inference_timesteps=10)
        return audio, model.tts_model.sample_rate

    return speak


def _load_ming(language: str, progress):
    path = ensure_model("ming", progress)
    if str(VENDOR) not in sys.path:  # its modules import each other by their bare names
        sys.path.insert(0, str(VENDOR))
    from ming_tts import MingTTS

    model = MingTTS(str(path), device="cpu", text_normalization=False)

    def speak(text, language, name, seed):
        if name in MING_OWN:
            how = {"task": "IP", "controls": {"ip": MING_OWN[name][0]}, "use_zero_spk_emb": True}
        else:
            how = {"task": "TTS" if language in ("zh", "en") else "MULTILINGUAL",
                   "language_id": MING_LANGUAGES[language], "prompt_wav_path": str(_reference(language, name)),
                   "prompt_text": REFERENCE_TEXTS[language], "use_spk_emb": True}
        return model.synthesize(text=text, max_length=1000, **how), model.sample_rate

    return speak


LOADERS = {"pocket": _load_pocket, "qwen": _load_qwen, "voxcpm": _load_voxcpm, "ming": _load_ming}


def _speaker(pack: str, language: str, progress=None):
    """The loaded model's speak(): the former one leaves the memory first."""
    key = f"{pack}:{language}" if pack == "pocket" else pack  # Pocket TTS: a model per language
    if key not in _loaded:
        import gc

        _loaded.clear()
        gc.collect()
        # Pocket TTS downloads through the Hugging Face cache: in its folder (read when first imported)
        os.environ["HF_HOME"] = str(folder("pocket"))
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
        os.environ.setdefault("TQDM_DISABLE", "1")  # a line per step in the worker's log otherwise
        _check_memory(PACKS[pack])
        try:
            _loaded[key] = LOADERS[pack](language, progress)
            _use_threads(pack)
        except ImportError as e:
            raise EngineError(f"{PACKS[pack].title} is not installed in this process "
                              f"(studio worker only: requirements/studio.lock): {e}") from e
    return _loaded[key]


def _samples(audio):
    """A model's answer (tensor or array, any shape) as mono float samples."""
    import numpy as np

    if hasattr(audio, "detach"):
        audio = audio.detach().cpu().float().numpy()
    return np.nan_to_num(np.asarray(audio, dtype="float32").reshape(-1))


def _seed(value: int) -> None:
    import torch

    torch.manual_seed(value)


def _use_threads(pack: str) -> None:
    """Pocket TTS sets the whole process to one thread when imported (enough for it): the other packs
    get theirs back, whatever ran before (OMP_NUM_THREADS: the node's share of the processor)."""
    import torch

    given = os.environ.get("OMP_NUM_THREADS", "")
    threads = int(given) if given.isdigit() and int(given) else max(1, (os.cpu_count() or 2) // 2)
    torch.set_num_threads(1 if pack == "pocket" else threads)


TRIES = 3


def _say(speak, part: str, language: str, info: dict, title: str) -> tuple[list, int]:
    """One part's clips and their sample rate: spoken again when its length cannot be right, then its
    sentences apart."""
    for attempt in range(TRIES):
        _seed(1000 * attempt + 42)  # the same text gives the same speech, another try another one
        try:
            audio, rate = speak(part, language, info["name"], attempt)
        except EngineError:
            raise
        except Exception as e:
            raise EngineError(f"{title} failed: {e}") from e
        audio = _samples(audio)
        if len(audio) and plausible(part, len(audio) / rate):
            return [audio], rate
        log.warning("%s: %d characters came out %.1f s long, try %d of %d", info["id"], len(part),
                    len(audio) / rate, attempt + 1, TRIES)
    sentences = [s for s in SENTENCE_END.split(part) if any(c.isalnum() for c in s)]
    if len(sentences) < 2:
        raise EngineError(f"{title} did not manage to read this part, {TRIES} times: {part[:120]!r}")
    clips = []
    for sentence in sentences:
        said, rate = _say(speak, sentence, language, info, title)
        clips += said
    return clips, rate


def synthesize(text: str, voice: str, pause_ms: int = 200, progress=None) -> bytes:
    """Text -> mono 16-bit WAV in a studio voice. progress(0 to 1) is called between the parts, and may
    raise to stop (a cancelled job)."""
    import numpy as np

    info = VOICES.get(voice)
    if info is None:
        raise EngineError(f"Unknown voice {voice!r} (GET /api/v1/audio/voices)")
    pack = PACKS[info["engine"]]
    language = voice.partition(":")[2].partition("-")[0]
    parts = chunks(text, pack.chunk_chars)
    if not parts:
        raise EngineError("Nothing to say in this text")
    pieces, rate = [], 0
    with _lock:
        # The first job downloads the model: the first twentieth of the progress
        speak = _speaker(pack.name, language, progress and (lambda done: progress(done * 0.05)))
        for i, part in enumerate(parts):
            if progress:
                progress(0.05 + 0.95 * i / len(parts))
            clips, rate = _say(speak, part, language, info, pack.title)
            for clip in clips:
                if pieces:
                    pieces.append(np.zeros(round(rate * pause_ms / 1000), dtype="float32"))
                pieces.append(clip)
    whole = np.concatenate(pieces)
    peak = float(np.abs(whole).max()) or 1.0
    whole = whole * min(1.0, 0.89 / peak)  # never clipped
    out = BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(rate))
        w.writeframes((whole * 32767).round().astype("<i2").tobytes())
    return out.getvalue()
