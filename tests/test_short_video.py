"""Short videos: Wan clips chained by their last frame, a voice-over (its own speech job), background music,
joined in ComfyUI (POST /api/v1/videos/short)."""

import pytest

from jarvis.engines import EngineError, chatterbox
from jarvis.engines import comfyui
from jarvis.engines.comfyui import build_from_template, build_short_assembly, chain_clip
from test_chatterbox import FakeAudio, FakeModel, clip
from test_profiles import _profile

PNG = b"\x89PNG character"


class LongVoice(FakeModel):
    """A voice-over of 12 s: longer than the 6 s asked for."""

    def generate(self, *a, **kw):
        super().generate(*a, **kw)
        return FakeAudio(self.sr * 12)


class FakeComfy:
    """ComfyUI as the short-video job sees it: uploads, and one answer per kind of workflow."""

    instances: list["FakeComfy"] = []
    music_fails = False

    def __init__(self, *a, **kw):
        self.uploads, self.runs = [], []
        FakeComfy.instances.append(self)

    def upload_image(self, data, filename):
        self.uploads.append((filename, data))
        return filename

    def has_node(self, name):
        return True

    def run(self, workflow, on_progress=None, is_cancelled=None):
        self.runs.append(workflow)
        if "chain_save_last" in workflow:
            n = len([w for w in self.runs if "chain_save_last" in w])
            out = [(f"short_last_{n:05}_.png", f"last{n}".encode()), (f"short_clip_{n:05}_.mp4", f"clip{n}".encode())]
            if "chain_save_first" in workflow:
                out.insert(0, (f"short_first_{n:05}_.png", f"first{n}".encode()))
            return out
        if any(node["class_type"] == "TextEncodeAceStepAudio1.5" for node in workflow.values()):
            if FakeComfy.music_fails:
                raise EngineError("ComfyUI execution error: ACE-Step model missing")
            return [("music_00001_.mp3", b"ID3 music")]
        if any(node["class_type"] == "SaveImage" for node in workflow.values()):   # the character image
            return [("character_00001_.png", b"\x89PNG character")]
        if "join" in workflow:
            return [("short_00001_.mp4", b"final mp4")]
        raise AssertionError(f"unexpected workflow {list(workflow)}")


@pytest.fixture
def comfy(monkeypatch):
    FakeComfy.instances, FakeComfy.music_fails = [], False
    monkeypatch.setattr(comfyui, "ComfyUIClient", FakeComfy)
    return FakeComfy


@pytest.fixture
def voice(monkeypatch):
    fake = LongVoice()
    monkeypatch.setattr(chatterbox, "_model", lambda: fake)
    return fake


def _ref(client, headers, profile, name, filename, data, ctype, **form):
    r = client.post(f"/api/v1/profiles/{profile['id']}/references", headers=headers,
                    data={"name": name, **form}, files={"file": (filename, data, ctype)})
    assert r.status_code == 201, r.text


def _job(client, auth, r):
    assert r.status_code == 202, r.text
    return client.get(r.json()["status_url"], headers=auth).json()


# ---------------------------------------------------------------- workflows


def test_clip_is_chained_and_scaled():
    wf = build_from_template("wan22_5b", {"prompt": "the fox waves", "reference_1": "last.png", "frames": 49})
    first = chain_clip(wf, 49, 1080, 1920, drop_first=False)
    assert first["chain_last"]["inputs"] == {"image": ["9", 0], "batch_index": 48, "length": 1}
    assert first["chain_scale"]["inputs"]["image"] == ["9", 0] and "chain_trim" not in first
    assert (first["chain_scale"]["inputs"]["width"], first["chain_scale"]["inputs"]["height"]) == (1080, 1920)
    assert first["11"]["inputs"]["images"] == ["chain_scale", 0]
    nxt = chain_clip(wf, 49, 1080, 1920, drop_first=True)
    assert nxt["chain_trim"]["inputs"] == {"image": ["9", 0], "batch_index": 1, "length": 48}   # no repeated frame
    assert nxt["chain_scale"]["inputs"]["image"] == ["chain_trim", 0]
    assert wf["11"]["inputs"]["images"] == ["9", 0]   # the template's workflow is left as it was


def test_assembly_mixes_voice_and_music():
    wf = build_short_assembly(["a.mp4", "b.mp4"], 4.04, voice="v.wav", music="m.mp3", music_db=-12)
    join = wf["join"]["inputs"]
    assert join["videos.video0"] == ["clip0", 0] and join["videos.video1"] == ["clip1", 0]
    assert join["complete_audio"] == ["mix_voice", 0]
    assert wf["bed"]["inputs"]["duration"] == 4.04   # the soundtrack lasts as long as the video
    assert wf["mix_music"]["inputs"]["audio1"] == ["bed", 0] and wf["music_level"]["inputs"]["volume"] == -12
    assert wf["voice_late"]["inputs"]["audio1"] == ["voice_lead", 0]   # the voice starts after a short lead
    silent = build_short_assembly(["a.mp4"], 2.04)
    assert silent["join"]["inputs"]["complete_audio"] == ["bed", 0] and "voice" not in silent and "music" not in silent


# ---------------------------------------------------------------- the job


def test_short_video_with_character_voice_and_music(client, auth, comfy, voice):
    video = _profile(client, auth, engine="video", settings={"prompt_template": "{prompt}. Flat 2D cartoon"})
    _ref(client, auth, video, "fox", "fox.png", PNG, "image/png")
    tts = _profile(client, auth, engine="tts")
    _ref(client, auth, tts, "narrator", "n.wav", clip(6), "audio/wav", language="en", consent="true")

    r = client.post("/api/v1/videos/short", headers=auth, json={
        "prompt": "the fox waves", "scenes": ["the fox waves", "the fox dances"], "seconds": 6, "seed": 100,
        "script": "Hello, I am the fox.", "profile": video["name"], "voice_profile": tts["name"],
        "music_prompt": "happy ukulele"})
    job = _job(client, auth, r)
    assert job["status"] == "succeeded", job
    res = job["result"]
    # the 12 s voice-over sets the length: 13.2 s -> 7 clips of 2 s (49 frames, then 48 new ones each)
    # new shots (clips 1, 3, 5, 7) keep their first frame: 4 x 49 + 3 x 48 frames
    assert res["clips"] == 7 and res["seconds"] == pytest.approx((4 * 49 + 3 * 48) / 24, abs=0.01)
    assert res["voice_seconds"] == 12.0 and res["music"] is True and res["size"] == [1080, 1920]
    assert res["video"]["content_type"] == "video/mp4" and res["files"] == [res["video"]]
    assert voice.calls[-1]["text"] == "Hello, I am the fox." and voice.calls[-1]["language"] == "en"
    speech = client.get(f"/api/v1/jobs/{res['voice_job']}", headers=auth).json()
    assert speech["kind"] == "audio_synthesize" and speech["result"]["voice"] == "clone:narrator"

    fake = comfy.instances[-1]
    clips = [w for w in fake.runs if "chain_save_last" in w]
    assert len(clips) == 7
    assert clips[0]["10"]["inputs"]["image"].endswith("shot_1_fox.png")   # the profile's character first
    assert clips[1]["10"]["inputs"]["image"] == f"{job['id'][:8]}_last_000.png"  # then the last frame before
    assert "chain_trim" not in clips[0] and "chain_trim" in clips[1]
    # shots of 2 clips, and a new one at each scene: clips 3, 5 (new scene) and 7 start from the character again
    assert [c["new_shot"] for c in res["scenes"]] == [True, False, True, False, True, False, True]
    assert clips[2]["10"]["inputs"]["image"].endswith("shot_1_fox.png") and "chain_trim" not in clips[2]
    assert "chain_save_first" not in clips[0]   # the character is the anchor
    assert clips[0]["5"]["inputs"]["text"] == "the fox waves. Flat 2D cartoon"
    assert clips[6]["5"]["inputs"]["text"] == "the fox dances. Flat 2D cartoon"   # scenes spread over the clips
    assert [c["8"]["inputs"]["seed"] for c in clips[:2]] == [100, 101]
    assert (clips[0]["7"]["inputs"]["width"], clips[0]["7"]["inputs"]["height"]) == (480, 832)
    music = fake.runs[7]
    assert next(n for n in music.values() if n["class_type"] == "TextEncodeAceStepAudio1.5")["inputs"]["tags"] == "happy ukulele"
    assert next(n for n in music.values() if n["class_type"] == "EmptyAceStep1.5LatentAudio")["inputs"]["seconds"] == 16   # ceil(14.17) + 1
    final = fake.runs[-1]
    assert [final[f"clip{i}"]["inputs"]["file"] for i in range(7)] == [f"{job['id'][:8]}_clip_{i:03}.mp4" for i in range(7)]
    assert final["voice"]["inputs"]["audio"].endswith("_voice.wav") and final["music"]["inputs"]["audio"].endswith(".mp3")


def test_short_video_without_voice_and_music_missing(client, auth, comfy):
    comfy.music_fails = True
    r = client.post("/api/v1/videos/short", headers=auth, json={"prompt": "waves on a beach", "seconds": 3})
    job = _job(client, auth, r)
    assert job["status"] == "succeeded", job
    res = job["result"]
    assert res["clips"] == 2 and "voice_job" not in res   # text to video: 3 s, no voice
    assert res["music"] is False and "ACE-Step model missing" in res["music_skipped"]   # the video still comes
    clips = [w for w in comfy.instances[-1].runs if "chain_save_last" in w]
    assert "10" not in clips[0] and clips[1]["10"]["inputs"]["image"].endswith("_last_000.png")
    assert "chain_save_first" in clips[0]   # no character: the first frame is the anchor of later shots
    assert any(name.endswith("_anchor.png") for name, _ in comfy.instances[-1].uploads)
    assert "music" not in comfy.instances[-1].runs[-1]


def test_long_shots_and_anchor_without_character(client, auth, comfy):
    job = _job(client, auth, client.post("/api/v1/videos/short", headers=auth, json={
        "prompt": "a forest", "seconds": 8, "music": False, "shot_clips": 0}))
    assert job["status"] == "succeeded", job
    assert [c["new_shot"] for c in job["result"]["scenes"]] == [True, False, False, False]   # one continuous shot
    job = _job(client, auth, client.post("/api/v1/videos/short", headers=auth, json={
        "prompt": "a forest", "seconds": 8, "music": False, "shot_clips": 1}))
    clips = [w for w in comfy.instances[-1].runs if "chain_save_last" in w]
    assert all("chain_trim" not in c for c in clips)   # every clip a new shot
    assert all(c["10"]["inputs"]["image"].endswith("_anchor.png") for c in clips[1:])   # from clip 1's first frame


def test_character_drawn_first_and_style(client, auth, comfy):
    job = _job(client, auth, client.post("/api/v1/videos/short", headers=auth, json={
        "prompt": "the fox waves", "character": "cute fox", "style": "simple flat 2D cartoon",
        "seconds": 4, "music": False}))
    assert job["status"] == "succeeded", job
    fake = comfy.instances[-1]
    drawn = fake.runs[0]   # before any clip
    text = next(n for n in drawn.values() if n["class_type"] == "TextEncodeQwenImageEditPlus" or "prompt" in n["inputs"]
                or "text" in n["inputs"])
    assert "full body cute fox" in str(text["inputs"]) and "simple flat 2D cartoon" in str(text["inputs"])
    size = next(n["inputs"] for n in drawn.values() if "width" in n["inputs"] and "height" in n["inputs"])
    assert (size["width"], size["height"]) == (736, 1280)   # 480x832 scaled to 1280 high, multiples of 32
    clips = [w for w in fake.runs if "chain_save_last" in w]
    assert clips[0]["10"]["inputs"]["image"].endswith("_character.png")   # the clips start from it
    assert clips[0]["5"]["inputs"]["text"] == "the fox waves, simple flat 2D cartoon"
    assert "chain_save_first" not in clips[0]
    res = job["result"]
    assert res["character"]["content_type"] == "image/png" and res["files"][-1] == res["character"]
    # a profile's own character image wins: nothing drawn
    p = _profile(client, auth, engine="video")
    _ref(client, auth, p, "fox", "fox.png", PNG, "image/png")
    job = _job(client, auth, client.post("/api/v1/videos/short", headers=auth, json={
        "prompt": "x", "character": "cute fox", "seconds": 2, "music": False, "profile": p["name"]}))
    assert "character" not in job["result"] and "chain_save_last" in comfy.instances[-1].runs[0]


def test_each_shot_starts_from_the_next_image_of_the_bank(client, auth, comfy):
    p = _profile(client, auth, engine="video")
    for name in ("wave", "dance", "sit"):
        _ref(client, auth, p, name, f"{name}.png", PNG, "image/png")
    job = _job(client, auth, client.post("/api/v1/videos/short", headers=auth, json={
        "prompt": "x", "seconds": 8, "music": False, "shot_clips": 1, "profile": p["name"]}))
    assert job["status"] == "succeeded", job
    clips = [w for w in comfy.instances[-1].runs if "chain_save_last" in w]
    starts = [c["10"]["inputs"]["image"].split("_", 3)[-1] for c in clips]
    assert starts == ["wave.png", "dance.png", "sit.png", "wave.png"]   # in turn, then again


def test_short_video_templates(client, auth, comfy):
    r = client.post("/api/v1/videos/short", headers=auth, json={"prompt": "x", "template": "animatediff_txt2vid"})
    assert r.status_code == 400 and "last frame" in r.text   # cannot start from an image
    # a video profile made for AnimateDiff: its template is set aside for the short
    p = _profile(client, auth, engine="video", settings={"template": "animatediff_txt2vid"})
    job = _job(client, auth, client.post("/api/v1/videos/short", headers=auth,
                                         json={"prompt": "x", "seconds": 2, "music": False, "profile": p["name"]}))
    assert job["status"] == "succeeded" and job["result"]["template"] == "wan22_5b", job
    assert client.post("/api/v1/videos/short", headers=auth, json={"prompt": "x", "width": 500}).status_code == 422


def test_short_video_fails_with_its_voice_over(client, auth, comfy, monkeypatch):
    def broken():
        raise EngineError("Chatterbox not installed")

    monkeypatch.setattr(chatterbox, "_model", broken)
    tts = _profile(client, auth, engine="tts")
    _ref(client, auth, tts, "narrator", "n.wav", clip(6), "audio/wav", language="fr", consent="true")
    job = _job(client, auth, client.post("/api/v1/videos/short", headers=auth, json={
        "prompt": "x", "script": "Bonjour", "voice_profile": tts["name"], "music": False}))
    assert job["status"] == "failed" and "Voice-over failed" in job["error"], job
    assert comfy.instances == [] or not comfy.instances[-1].runs   # no clip made for nothing


def test_wan_14b_template_two_experts_and_chaining():
    wf = build_from_template("wan22_14b_i2v", {"prompt": "the fox waves", "reference_1": "fox.png", "seed": 5})
    high, low = wf["23"]["inputs"], wf["24"]["inputs"]
    assert (high["start_at_step"], high["end_at_step"], low["start_at_step"]) == (0, 2, 2)   # 4 steps, 2 each
    assert high["noise_seed"] == low["noise_seed"] == 5 and low["latent_image"] == ["23", 0]
    assert wf["22"]["inputs"]["start_image"] == ["10", 0] and wf["11"]["inputs"]["fps"] == 16
    clip = chain_clip(wf, 33, 1080, 1920, drop_first=True)
    assert clip["chain_last"]["inputs"]["batch_index"] == 32 and clip["chain_trim"]["inputs"]["length"] == 32
