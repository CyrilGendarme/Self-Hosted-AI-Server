"""All text-to-speech voices (Piper installed, Kokoro supported, studio voices offered) and their languages."""

from functools import lru_cache
from pathlib import Path

from jarvis.config import get_settings
from jarvis.engines import chatterbox, kokoro, piper, studio

LANGUAGE_NAMES = {
    "en": "English", "fr": "French", "nl": "Dutch", "de": "German", "es": "Spanish", "it": "Italian",
    "pt": "Portuguese", "hi": "Hindi", "pl": "Polish", "ru": "Russian", "uk": "Ukrainian", "tr": "Turkish",
    "sv": "Swedish", "da": "Danish", "fi": "Finnish", "no": "Norwegian", "cs": "Czech", "el": "Greek",
    "ar": "Arabic", "zh": "Chinese", "ja": "Japanese", "ca": "Catalan", "hu": "Hungarian", "ro": "Romanian",
}
REGION_NAMES = {"US": "US", "GB": "UK", "BE": "Belgium", "FR": "France", "NL": "Netherlands", "DE": "Germany",
                "ES": "Spain", "MX": "Mexico", "IT": "Italy", "BR": "Brazil", "PT": "Portugal", "IN": "India"}


# English, when the default set (JARVIS_PIPER_DEFAULT_VOICE) is not offered: public domain
DEFAULT_VOICE = "en_US-kristin-medium"


@lru_cache
def not_offered() -> frozenset[str]:
    """piper-voices-not-offered.txt: the voices whose licence forbids commercial use."""
    lines = (Path(__file__).parent.parent / "piper-voices-not-offered.txt").read_text("utf-8").splitlines()
    return frozenset(line.strip() for line in lines if line.strip() and not line.startswith("#"))


def is_offered(voice: str) -> bool:
    """A voice, or one speaker of it (<model>#<speaker>)."""
    return voice.split("#", 1)[0] not in not_offered()


def language_name(tag: str) -> str:
    lang, _, region = tag.partition("-")
    name = LANGUAGE_NAMES.get(lang, lang)
    return f"{name} ({REGION_NAMES.get(region, region)})" if region else name


def matches(tag: str, wanted: str) -> bool:
    """"fr" matches fr-FR and fr-BE; "fr-BE" (or fr_BE) only fr-BE."""
    tag, wanted = tag.lower(), wanted.replace("_", "-").lower()
    return tag == wanted or tag.startswith(wanted + "-")


def published() -> list[dict]:
    from jarvis import fleet

    try:
        return fleet.tts_voices()
    except Exception:  # Redis down: create_job reports it
        return []


def piper_voices() -> list[dict]:
    """Fleet: the Piper voices the servers offering tts publish; else (or agents too old to publish
    them) the ones installed beside this API."""
    if get_settings().fleet:
        found = [v for v in published() if v.get("engine") != "chatterbox"]
        if found:
            return found
    return piper.voice_details()


def clone_voices(registered: list[dict] | None = None) -> list[dict]:
    """Cloned voices (clone:<name>): those kept on the servers, then the caller's registered ones."""
    held = ([v for v in published() if v.get("engine") == "chatterbox"] if get_settings().fleet
            else chatterbox.local_voices())
    out = [dict(v) for v in held]
    names = {v["id"] for v in out}
    for v in registered or []:
        if f"clone:{v['name']}" not in names:
            out.append({"id": f"clone:{v['name']}", "name": v["name"], "engine": "chatterbox",
                        "language": v.get("language"), "registered": True})
    for v in out:  # a cloned voice speaks every language of the model: its own one is a hint
        v["language"] = (v.get("language") or "").replace("_", "-") or None
    return out


def studio_voices() -> list[dict]:
    """The studio voices some server offers. Without a fleet: those of the packs downloaded here."""
    if get_settings().fleet:
        from jarvis import fleet

        try:
            return fleet.studio_voices()
        except Exception:  # Redis down: create_job reports it
            return []
    return studio.voice_details([p for p in studio.PACKS if studio.folder(p).is_dir()])


def all_voices(language: str | None = None, registered: list[dict] | None = None) -> list[dict]:
    """Piper first (installed, offline; not those of not_offered()), then Kokoro, studio and cloned voices,
    optionally only one language."""
    voices = [dict(v) for v in piper_voices() if is_offered(v["id"])] + kokoro.voice_details() + studio_voices()
    voices += clone_voices(registered)
    for v in voices:
        v["language_name"] = language_name(v["language"]) if v["language"] else None
    return [v for v in voices if not language or (v["language"] and matches(v["language"], language))]


def languages() -> list[dict]:
    counts: dict[str, int] = {}
    for v in all_voices():
        if v["language"]:
            counts[v["language"]] = counts.get(v["language"], 0) + 1
    return [{"code": c, "name": language_name(c), "voices": n}
            for c, n in sorted(counts.items(), key=lambda kv: language_name(kv[0]))]


def server_default() -> str:
    """The voice of a request that names neither a voice nor a language: JARVIS_PIPER_DEFAULT_VOICE, or
    another one when its licence keeps it from being offered."""
    default = get_settings().piper_default_voice
    return default if is_offered(default) else default_voice("en") or "kokoro:af_heart"


def _on_every_server() -> set[str] | None:
    """Fleet: the Piper voices all the servers offering tts have (None: they publish none). They share one queue: a job in another
    voice fails when a server without it takes the job."""
    found = [v for v in published() if v.get("engine") != "chatterbox"]
    servers = {name for v in found for name in v.get("servers") or []}
    return {v["id"] for v in found if set(v.get("servers") or []) == servers} if found else None


def default_voice(language: str) -> str | None:
    """The server default if it speaks that language and is offered, else the best single-speaker Piper
    voice that does (fleet: that every server has), else the first Kokoro one. Never a studio voice: far
    slower, they are asked for by name."""
    found = [v for v in all_voices(language) if v["engine"] != "chatterbox" and v["engine"] not in studio.PACKS]
    default = get_settings().piper_default_voice
    if any(v["id"] == default for v in found):
        return default
    if not found:
        return None
    rank = {"x_low": 0, "low": 1, "medium": 2, "high": 3}
    shared = _on_every_server() if get_settings().fleet else None
    return min(found, key=lambda v: (
        v["engine"] == "piper" and shared is not None and v["id"] not in shared, v["engine"] != "piper",
        v["id"] != DEFAULT_VOICE, "#" in v["id"], -rank.get(v.get("quality"), -1)))["id"]
