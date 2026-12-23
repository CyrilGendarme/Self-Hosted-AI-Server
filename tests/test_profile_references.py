"""Profiles that keep a look, a sound or characters: reference voices (tts), a reference track (music),
a character image (video, Wan 2.2), and what the hub signs for remote servers."""

import importlib.util
import json
from pathlib import Path

import pytest
import respx

from jarvis.engines import chatterbox
from jarvis.engines.comfyui import build_from_template
from jarvis.worker import input_keys
from test_api import _mock_comfy
from test_chatterbox import FakeModel, clip
from test_profiles import _profile

ROOT = Path(__file__).resolve().parent.parent
PNG = b"\x89PNG character"


def _ref(client, headers, profile, name, filename, data, ctype, **form):
    return client.post(f"/api/v1/profiles/{profile['id']}/references", headers=headers,
                       data={"name": name, **form}, files={"file": (filename, data, ctype)})


@pytest.fixture
def model(monkeypatch):
    fake = FakeModel()
    monkeypatch.setattr(chatterbox, "_model", lambda: fake)
    return fake


def _sent_workflow():
    return json.loads([c for c in respx.calls if c.request.url.path == "/prompt"][0].request.content)["prompt"]


# ---------------------------------------------------------------- voices (tts)


def test_voice_profile_speaks_with_its_characters(client, auth, model):
    p = _profile(client, auth, engine="tts")
    assert _ref(client, auth, p, "narrator", "n.wav", clip(6), "audio/wav", language="fr").status_code == 422  # consent
    assert _ref(client, auth, p, "narrator", "n.wav", clip(1), "audio/wav", language="fr",
                consent="true").status_code == 422   # too short
    assert _ref(client, auth, p, "narrator", "n.wav", clip(6), "audio/wav", language="tlh",
                consent="true").status_code == 422
    r = _ref(client, auth, p, "narrator", "n.wav", clip(6), "audio/wav", language="fr-FR", consent="true")
    assert r.status_code == 201, r.text
    r = _ref(client, auth, p, "fox", "f.wav", clip(5), "audio/wav", language="en", consent="true")
    assert [(x["name"], x["language"]) for x in r.json()["references"]] == [("narrator", "fr"), ("fox", "en")]

    # no voice: the profile's first one
    r = client.post("/api/v1/audio/synthesize", headers=auth, json={"text": "Il était une fois.", "profile": p["name"]})
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert job["result"]["voice"] == "clone:narrator"
    assert model.calls[-1]["language"] == "fr" and model.calls[-1]["reference"].endswith("reference.wav")

    # a dialogue between the profile's characters, each in its own language
    model.calls.clear()
    r = client.post("/api/v1/audio/synthesize", headers=auth, json={"profile": p["name"], "lines": [
        {"text": "Bonjour, renard.", "voice": "clone:narrator"}, {"text": "Hello!", "voice": "clone:fox"}]})
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert [c["language"] for c in model.calls] == ["fr", "en"]


def test_clone_reference_clips_are_signed_for_remote_servers():
    params = {"voice": "clone:fox", "references": {"clone:fox": {"key": "profiles/p/references/fox.wav"}},
              "input_keys": {"reference_1": "profiles/q/references/a.png"}}
    assert input_keys(params) == ["profiles/p/references/fox.wav", "profiles/q/references/a.png"]


# ---------------------------------------------------------------- music


def test_music_template_reference_is_optional():
    bare = build_from_template("ace15_music", {"prompt": "x"})
    assert not {"11", "12"} & set(bare) and bare["13"]["inputs"] == {"conditioning": ["5", 0]}
    ref = build_from_template("ace15_music", {"prompt": "x", "reference_1": "track.mp3"})
    assert ref["11"]["inputs"]["audio"] == "track.mp3" and ref["13"]["inputs"]["latent"] == ["12", 0]
    assert ref["8"]["inputs"]["positive"] == ["13", 0]


@respx.mock
def test_music_profile_takes_the_sound_of_its_track(client, auth):
    _mock_comfy(png=b"ID3", kind="audio", filename="music_00001_.mp3")
    upload = respx.post("http://comfy.test/upload/image").mock(
        return_value=respx.MockResponse(200, json={"name": "job_reference_1_theme.mp3", "subfolder": "", "type": "input"}))
    p = _profile(client, auth, engine="music", settings={"prompt_template": "{prompt}, warm, acoustic"})
    assert _ref(client, auth, p, "theme", "t.png", PNG, "image/png").status_code == 415
    r = _ref(client, auth, p, "theme", "theme.mp3", b"ID3 track", "audio/mpeg")
    assert r.status_code == 201, r.text
    assert _ref(client, auth, p, "other", "o.mp3", b"ID3", "audio/mpeg").status_code == 409   # one track

    r = client.post("/api/v1/music/generate", headers=auth, json={"prompt": "intro", "profile": p["name"]})
    assert r.status_code == 202, r.text
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert upload.called
    wf = _sent_workflow()
    assert wf["11"]["inputs"]["audio"] == "job_reference_1_theme.mp3"
    assert wf["5"]["inputs"]["generate_audio_codes"] is False   # no planning with a reference
    assert wf["5"]["inputs"]["tags"] == "intro, warm, acoustic"


# ---------------------------------------------------------------- video (Wan 2.2)


def test_wan_template_with_and_without_a_character():
    t2v = build_from_template("wan22_5b", {"prompt": "waves"})
    assert "10" not in t2v and "start_image" not in t2v["7"]["inputs"]
    i2v = build_from_template("wan22_5b", {"prompt": "the fox waves", "reference_1": "fox.png"})
    assert i2v["10"]["inputs"]["image"] == "fox.png" and i2v["7"]["inputs"]["start_image"] == ["10", 0]
    assert (i2v["7"]["inputs"]["width"], i2v["7"]["inputs"]["length"], i2v["11"]["inputs"]["fps"]) == (832, 49, 24)


@respx.mock
def test_video_profile_animates_its_character(client, auth):
    _mock_comfy(png=b"mp4", kind="images", filename="video_00001_.mp4")
    respx.post("http://comfy.test/upload/image").mock(
        return_value=respx.MockResponse(200, json={"name": "fox.png", "subfolder": "", "type": "input"}))
    p = _profile(client, auth, engine="video", settings={"prompt_template": "{prompt}. Flat 2D cartoon"})
    assert _ref(client, auth, p, "fox", "fox.png", PNG, "image/png").status_code == 201
    assert _ref(client, auth, p, "fox2", "fox.png", PNG, "image/png").status_code == 201   # a bank of poses
    for i in range(3, 9):
        assert _ref(client, auth, p, f"fox{i}", "fox.png", PNG, "image/png").status_code == 201
    assert _ref(client, auth, p, "fox9", "fox.png", PNG, "image/png").status_code == 409   # up to 8
    r = client.post("/api/v1/videos/generate", headers=auth, json={"prompt": "the fox waves", "profile": p["name"]})
    assert r.status_code == 202, r.text
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert job["result"]["template"] == "wan22_5b" and job["result"]["files"][0]["content_type"] == "video/mp4"
    wf = _sent_workflow()
    assert wf["10"]["inputs"]["image"] == "fox.png" and wf["5"]["inputs"]["text"] == "the fox waves. Flat 2D cartoon"
    # a template that cannot use the character: refused rather than ignored
    r = client.post("/api/v1/videos/generate", headers=auth,
                    json={"prompt": "x", "profile": p["name"], "template": "animatediff_txt2vid"})
    assert r.status_code == 400 and "reference" in r.text


def test_agent_checks_the_new_templates():
    spec = importlib.util.spec_from_file_location("jarvis_node", ROOT / "fleet" / "jarvis_node.py")
    node = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(node)
    templates = node.load_templates(ROOT)
    files = ("wan2.2_ti2v_5B_fp16.safetensors", "umt5_xxl_fp8_e4m3fn_scaled.safetensors", "wan2.2_vae.safetensors")
    info = {cls: {"input": {"required": {}}} for cls in (
        "ModelSamplingSD3", "CLIPTextEncode", "LoadImage", "Wan22ImageToVideoLatent", "KSampler", "VAEDecodeTiled",
        "CreateVideo", "SaveVideo")}
    info["UNETLoader"] = {"input": {"required": {"unet_name": [[files[0]]]}}}
    info["CLIPLoader"] = {"input": {"required": {"clip_name": [[files[1]]], "type": [["wan"]]}}}
    info["VAELoader"] = {"input": {"required": {"vae_name": [[files[2]]]}}}
    assert node.template_missing(templates["wan22_5b"], info) == []
    info["VAELoader"]["input"]["required"]["vae_name"] = [[]]
    assert node.template_missing(templates["wan22_5b"], info) == ["VAELoader.vae_name wan2.2_vae.safetensors"]
