"""Request / response models of the public API (the stable contract for applications)."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from jarvis.db import JobKind, JobStatus, ProfileEngine

PROFILE_FIELD = Field(None, description="Profile name or id (GET /api/v1/profiles): its model and settings "
                                        "fill in what the request leaves empty")


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    images: list[str] | None = Field(None, description="Base64 images, for multimodal models")


class ChatRequest(BaseModel):
    prompt: str | None = Field(None, description="Shortcut for a single user message")
    messages: list[ChatMessage] | None = None
    system: str | None = None
    model: str | None = Field(None, description="Ollama model; default JARVIS_OLLAMA_DEFAULT_MODEL")
    options: dict[str, Any] | None = Field(None, description="Ollama options: temperature, num_ctx, ...")
    think: bool | None = Field(None, description="Thinking models (qwen3...): enable/disable reasoning")
    profile: str | None = PROFILE_FIELD
    run_async: bool = Field(False, alias="async", description="Queue as a job instead of answering now")

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _one_input(self):
        if not self.prompt and not self.messages:
            raise ValueError("Give 'prompt' or 'messages'")
        return self

    def to_messages(self) -> list[dict]:
        msgs = [m.model_dump(exclude_none=True) for m in self.messages or []]
        if self.prompt:
            msgs.append({"role": "user", "content": self.prompt})
        return msgs


class ChatResponse(BaseModel):
    id: str = Field(..., description="Task uid: GET /api/v1/jobs/{id}, POST /api/v1/feedback/{id}")
    profile: str | None = None
    feedback_url: str | None = Field(None, description="Set when the profile is in training: POST {\"ok\": true|false}")
    model: str
    content: str
    thinking: str | None = None
    done_reason: str | None = None
    usage: dict[str, Any] = {}


class ImageGenerateRequest(BaseModel):
    prompt: str | None = None
    negative_prompt: str | None = None
    width: int | None = Field(None, ge=64, le=2048)
    height: int | None = Field(None, ge=64, le=2048)
    steps: int | None = Field(None, ge=1, le=150)
    cfg: float | None = Field(None, ge=0, le=30)
    seed: int | None = Field(None, description="-1 or empty: random")
    sampler: str | None = None
    scheduler: str | None = None
    batch_size: int | None = Field(None, ge=1, le=8)
    checkpoint: str | None = Field(None, description="File in ComfyUI models/checkpoints")
    template: str | None = Field(None, description="Workflow template (GET /api/v1/workflows); "
                                                "default txt2img_sd15 (in a fleet without it: another one offered), or the profile's")
    params: dict[str, Any] = Field(default_factory=dict, description="Extra template parameters")
    workflow: dict[str, Any] | None = Field(None, description="Raw ComfyUI API workflow (admin keys only)")
    profile: str | None = PROFILE_FIELD

    def template_params(self) -> dict:
        fixed = self.model_dump(exclude={"template", "params", "workflow", "profile"}, exclude_none=True)
        return {**self.params, **fixed}


class VideoGenerateRequest(ImageGenerateRequest):
    template: str | None = Field(None, description="Default animatediff_txt2vid, or the profile's; wan22_5b when the "
                                                   "profile has a reference image (its character as the first frame)")
    frames: int | None = Field(None, ge=2, le=128, description="wan22_5b: 4n+1 (49 = 2 s, 121 = 5 s at 24 fps)")
    fps: int | None = Field(None, ge=1, le=60)
    width: int | None = Field(None, ge=64, le=1280, description="wan22_5b: a multiple of 32, native 1280x704")
    height: int | None = Field(None, ge=64, le=1280)


KEYS = [f"{root} {mode}" for mode in ("major", "minor")
        for root in ("C", "C#", "Db", "D", "D#", "Eb", "E", "F", "F#", "Gb", "G", "G#", "Ab", "A", "A#", "Bb", "B")]
LYRIC_LANGUAGES = ("ar", "az", "bg", "bn", "ca", "cs", "da", "de", "el", "en", "es", "fa", "fi", "fr", "he", "hi",
                   "hr", "ht", "hu", "id", "is", "it", "ja", "ko", "la", "lt", "ms", "ne", "nl", "no", "pa", "pl",
                   "pt", "ro", "ru", "sa", "sk", "sr", "sv", "sw", "ta", "te", "th", "tl", "tr", "uk", "ur", "vi",
                   "yue", "zh", "unknown")


class MusicGenerateRequest(BaseModel):
    prompt: str | None = Field(None, max_length=512, description="Style: genre, mood, instruments, tempo feel, e.g. "
                                                              "\"calm lo-fi hip hop, soft piano, vinyl crackle, warm\"")
    lyrics: str | None = Field(None, max_length=4096,
                               description="Empty: instrumental (background music). Sections in brackets: "
                                           "[verse], [chorus], [bridge]...")
    language: str | None = Field(None, description="Language of the lyrics (en, fr...); default en")
    duration: float | None = Field(None, ge=5, le=600, description="Seconds; default 60")
    bpm: int | None = Field(None, ge=30, le=300, description="Tempo; default 90")
    key: str | None = Field(None, description="e.g. \"C major\", \"A minor\"; default C major")
    time_signature: Literal[2, 3, 4, 6] | None = Field(None, description="Beats per bar; default 4")
    audio_codes: bool | None = Field(None, description="Plan the music with the language model first: better "
                                                       "structure, slower (default true)")
    steps: int | None = Field(None, ge=1, le=50, description="Diffusion steps; default 8 (Turbo)")
    seed: int | None = Field(None, description="-1 or empty: random; the same seed and settings give the same track")
    template: str | None = Field(None, description="Workflow template (GET /api/v1/workflows); default ace15_music, "
                                                   "or the profile's")
    params: dict[str, Any] = Field(default_factory=dict, description="Extra template parameters")
    workflow: dict[str, Any] | None = Field(None, description="Raw ComfyUI API workflow (admin keys only)")
    profile: str | None = PROFILE_FIELD

    @model_validator(mode="after")
    def _normalize(self):
        if self.key is not None:
            parts = self.key.strip().split()
            key = f"{parts[0][:1].upper()}{parts[0][1:]} {parts[1].lower()}" if len(parts) == 2 else self.key
            if key not in KEYS:
                raise ValueError(f"key: one of {', '.join(KEYS)}")
            self.key = key
        if self.language is not None:
            self.language = self.language.lower()
            if self.language not in LYRIC_LANGUAGES:
                raise ValueError(f"language: one of {', '.join(LYRIC_LANGUAGES)}")
        if self.lyrics is not None and not self.lyrics.strip():
            self.lyrics = None
        return self

    def template_params(self) -> dict:
        fixed = self.model_dump(exclude={"template", "params", "workflow", "profile"}, exclude_none=True)
        if "time_signature" in fixed:
            fixed["time_signature"] = str(fixed["time_signature"])  # a ComfyUI choice: "2", "3", "4", "6"
        return {**self.params, **fixed}


class ShortVideoRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=2000, description="What the video shows: the character, the "
                                                                       "action, the camera (used by every clip unless scenes is given)")
    scenes: list[str] | None = Field(None, max_length=60, description="Prompts in order, spread over the clips "
                                                                     "(e.g. 3 scenes over 9 clips: 3 clips each)")
    seconds: float = Field(15, ge=2, le=300, description="Length; longer when the voice-over needs it")
    script: str | None = Field(None, max_length=4000, description="Voice-over text; empty: no voice")
    style: str | None = Field(None, max_length=300, description="Look of the whole video, added to the character and every "
                                                                 "clip: \"simple flat 2D cartoon\", \"Roblox-style blocky 3D "
                                                                 "avatar, plastic toy look\"...")
    character: str | None = Field(None, max_length=1000, description="The character, drawn first with Qwen-Image when the "
                                                                     "profile has no image: a clean first frame gives much "
                                                                     "better faces than starting from text")
    voice: str | None = Field(None, description="Voice of the voice-over (GET /api/v1/audio/voices, or clone:<name>); "
                                                "default the voice profile's first voice")
    voice_profile: str | None = Field(None, description="A tts profile: its voices (clone:<name>) and settings")
    language: str | None = Field(None, description="Language of the script (fr, en...)")
    music: bool = Field(True, description="Background music (ACE-Step 1.5 on the same ComfyUI)")
    music_prompt: str | None = Field(None, max_length=512, description="Music style; default calm instrumental "
                                                                       "background music")
    music_profile: str | None = Field(None, description="A music profile: its style and reference track")
    music_db: int = Field(-14, ge=-40, le=0, description="Music level under the voice, in dB")
    width: int | None = Field(None, ge=256, le=1280, description="Generation width, a multiple of 32; default 480")
    height: int | None = Field(None, ge=256, le=1280, description="Generation height; default 832 (vertical)")
    output_width: int = Field(1080, ge=256, le=2160, description="Width of the MP4 (scaled, cropped to fit)")
    output_height: int = Field(1920, ge=256, le=3840)
    steps: int | None = Field(None, ge=1, le=50, description="Diffusion steps per clip; default 20 (fewer: faster)")
    shot_clips: int = Field(2, ge=0, le=150, description="Clips chained in one shot (2 = 4 s); then, and at each new "
                                                         "scene, a shot starts again from the character. Longer shots "
                                                         "drift (colours, details); 0: one continuous shot")
    seed: int | None = Field(None, description="-1 or empty: random; clip n uses seed + n")
    template: str | None = Field(None, description="Video template; default wan22_5b, or the profile's")
    params: dict[str, Any] = Field(default_factory=dict, description="Extra parameters of the video template")
    profile: str | None = Field(None, description="A video profile: its character image (the first frame), "
                                                  "its style (prompt_template)")

    @model_validator(mode="after")
    def _check(self):
        if self.scenes is not None:
            self.scenes = [s for s in self.scenes if s.strip()] or None
        if self.script is not None and not self.script.strip():
            self.script = None
        for side in ("width", "height"):
            if getattr(self, side) is not None and getattr(self, side) % 32:
                raise ValueError(f"{side}: a multiple of 32")
        return self


class SpeechLine(BaseModel):
    text: str = Field(..., min_length=1, max_length=5000)
    voice: str | None = Field(None, description="Empty: the request's voice, else the profile's or the server default")


class SynthesizeRequest(BaseModel):
    text: str | None = Field(None, min_length=1, max_length=20000, description="Required unless lines is given")
    voice: str | None = Field(None, description="Piper, kokoro:<voice> or a studio voice such as "
                                                      "qwen:fr-serena (GET /api/v1/audio/voices)")
    language: str | None = Field(None, pattern=r"^[A-Za-z]{2,3}([-_][A-Za-z]{2})?$",
                                 description="Without a voice: that language's default voice (fr, en-GB...)")
    voices: list[str] | None = Field(None, min_length=1, max_length=10,
                                     description="Several voices: the text is spoken once per voice, one WAV each")
    lines: list[SpeechLine] | None = Field(
        None, min_length=1, max_length=200,
        description="Dialogue or narration: each line in its own voice, joined into one WAV; "
                    "the result gives each line's start and end in seconds")
    pause_ms: int = Field(300, ge=0, le=5000, description="Silence between lines")
    length_scale: float | None = Field(None, gt=0.1, lt=5, description=">1 slower, <1 faster")
    speaker_id: int | None = None
    exaggeration: float | None = Field(None, ge=0.25, le=2.0,
                                       description="Cloned voices (clone:<name>): expressiveness, default 0.5")
    cfg_weight: float | None = Field(None, ge=0.0, le=1.0,
                                     description="Cloned voices: how closely the pace follows the reference, default 0.5")
    profile: str | None = PROFILE_FIELD

    @model_validator(mode="after")
    def _one_mode(self):
        if (self.text is None) == (self.lines is None):
            raise ValueError("give either text or lines")
        if self.voices is not None:
            if self.lines is not None:
                raise ValueError("voices applies to text; give each line its voice instead")
            if self.voice is not None:
                raise ValueError("give voice or voices, not both")
            if len(set(self.voices)) != len(self.voices):
                raise ValueError("voices must be distinct")
        if self.lines is not None and sum(len(line.text) for line in self.lines) > 20000:
            raise ValueError("lines hold more than 20000 characters in all")
        return self


class JobOut(BaseModel):
    id: str
    kind: JobKind
    status: JobStatus
    behind_running: bool | None = Field(None, description="Of a queued job, in the answer to GET /jobs/{id}: a server "
                                                          "is busy with another job, and takes this one after it")
    progress: float | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    status_url: str
    profile: str | None = Field(None, description="Name of the profile used, if any")
    profile_id: str | None = None
    feedback: bool | None = Field(None, description="ok (true) / nok (false) / none yet")
    feedback_url: str | None = Field(None, description="Set when the job accepts feedback (training profile)")

    model_config = {"from_attributes": True}


class JobList(BaseModel):
    items: list[JobOut]
    total: int


# ---------------------------------------------------------------- profiles


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LlmSettings(_Settings):
    system: str | None = Field(None, description="System prompt")
    options: dict[str, Any] | None = Field(None, description="Ollama options: temperature, num_ctx, top_p...")
    think: bool | None = None


class ImageSettings(_Settings):
    template: str | None = Field(None, description="Workflow template for generation")
    edit_template: str | None = Field(None, description="Workflow template for /images/edit")
    prompt_template: str | None = Field(
        None, description="Wraps every prompt, \"{prompt}\" marks where it goes: the fixed style of the profile, e.g. "
                          "\"{prompt}. Flat 2D cartoon, thick outlines, transparent background\"")
    params: dict[str, Any] = Field(default_factory=dict,
                                   description="Template parameters: negative_prompt, steps, cfg, width...")


class VideoSettings(_Settings):
    template: str | None = Field(None, description="Default animatediff_txt2vid, or wan22_5b when the profile has "
                                                   "a reference image")
    prompt_template: str | None = Field(
        None, description="Wraps every prompt, \"{prompt}\" marks where it goes: the fixed look of the profile")
    params: dict[str, Any] = Field(default_factory=dict, description="frames, fps, steps, negative_prompt...")


class MusicSettings(_Settings):
    template: str | None = None
    prompt_template: str | None = Field(
        None, description="Wraps every prompt, \"{prompt}\" marks where it goes: the fixed style of the profile, e.g. "
                          "\"{prompt}, instrumental, soft, no drums\"")
    params: dict[str, Any] = Field(default_factory=dict, description="duration, bpm, key, time_signature, steps...")


class TtsSettings(_Settings):
    language: str | None = Field(None, pattern=r"^[A-Za-z]{2,3}([-_][A-Za-z]{2})?$",
                                 description="Used when neither the request nor the profile names a voice")
    length_scale: float | None = Field(None, gt=0.1, lt=5)
    speaker_id: int | None = None


class SttSettings(_Settings):
    language: str | None = None
    task: Literal["transcribe", "translate"] | None = None
    word_timestamps: bool | None = None


SETTINGS_OF_ENGINE: dict[ProfileEngine, type[_Settings]] = {
    ProfileEngine.llm: LlmSettings,
    ProfileEngine.image: ImageSettings,
    ProfileEngine.video: VideoSettings,
    ProfileEngine.music: MusicSettings,
    ProfileEngine.tts: TtsSettings,
    ProfileEngine.stt: SttSettings,
}

NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,99}$"


class ProfileCreate(BaseModel):
    name: str = Field(..., pattern=NAME_PATTERN, description="Unique per engine; letters, digits, _ . : -")
    engine: ProfileEngine
    model: str | None = Field(None, description="Ollama model, ComfyUI checkpoint, Piper voice or Whisper size; "
                                                "empty = server default")
    description: str | None = None
    settings: dict[str, Any] = Field(default_factory=dict, description="Per engine, see the profiles section of docs/reference.md")
    training: bool = Field(False, description="Jobs run with this profile accept ok/nok feedback")
    shared: bool = Field(False, description="Usable by every key (admin keys only)")


class ProfileUpdate(BaseModel):
    name: str | None = Field(None, pattern=NAME_PATTERN)
    model: str | None = None
    description: str | None = None
    settings: dict[str, Any] | None = Field(None, description="Replaces the settings")
    training: bool | None = None
    shared: bool | None = None


class ProfileOut(BaseModel):
    id: str
    name: str
    engine: ProfileEngine
    model: str | None
    description: str | None
    settings: dict[str, Any]
    training: bool
    shared: bool
    owner_key_id: str | None
    created_at: datetime
    updated_at: datetime
    feedback: dict[str, int] | None = Field(None, description="Counts of ok / nok (GET one profile)")
    references: list[dict[str, Any]] = Field(default_factory=list, description="References: name, url (and a voice's language). "
                                                                             "Images (image, video), a track (music), voices (tts)")


    model_config = {"from_attributes": True}


class ProfileList(BaseModel):
    items: list[ProfileOut]
    total: int


# ---------------------------------------------------------------- feedback


class FeedbackIn(BaseModel):
    ok: bool = Field(..., description="true = ok (positive), false = nok (negative)")


class FeedbackOut(BaseModel):
    job_id: str
    ok: bool
    profile_id: str | None = None
    created_at: datetime
    updated_at: datetime


class FeedbackSample(BaseModel):
    """One training sample: what was asked, what came out, ok/nok."""

    job_id: str
    kind: JobKind
    profile_id: str | None
    profile: str | None
    ok: bool
    input: dict[str, Any]
    output: dict[str, Any] | None
    created_at: datetime
    feedback_at: datetime


class FeedbackList(BaseModel):
    items: list[FeedbackSample]
    total: int


# ---------------------------------------------------------------- storyboards


class StoryboardScene(BaseModel):
    prompt: str = Field(..., min_length=1, description="What happens in this scene (the profile's style wraps it)")
    seconds: float | None = Field(None, gt=0, le=60, description="Duration in the video; default seconds_per_scene")
    seed: int | None = Field(None, description="Default: the storyboard's seed")


class StoryboardRequest(BaseModel):
    profile: str | None = Field(None, description="Image profile: model, style (prompt_template) and reference images "
                                                  "of the character(s)")
    scenes: list[StoryboardScene | str] = Field(..., min_length=1, max_length=60)
    template: str | None = Field(None, description="Default: the profile's template, else qwen21")
    width: int | None = Field(None, ge=256, le=2048)
    height: int | None = Field(None, ge=256, le=2048)
    seed: int | None = Field(None, description="Same seed for every scene keeps the look closer; -1 or empty: random")
    params: dict[str, Any] = Field(default_factory=dict, description="Extra template parameters for every scene")
    video: bool = Field(True, description="Also assemble the scenes into an MP4 (needs the video nodes: --video)")
    seconds_per_scene: float = Field(2.0, gt=0, le=60)
    fps: int = Field(8, ge=1, le=30)
    background: str = Field("#ffffff", pattern=r"^#[0-9a-fA-F]{6}$",
                            description="Video background behind transparent scenes")

    def scene_list(self) -> list[StoryboardScene]:
        return [s if isinstance(s, StoryboardScene) else StoryboardScene(prompt=s) for s in self.scenes]
