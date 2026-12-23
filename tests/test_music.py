"""Music (ComfyUI + ACE-Step 1.5): template, endpoint, profiles, fleet queue, the window's model pack."""

import importlib.util
import json
from pathlib import Path

import pytest
import respx

from jarvis import fleet
from jarvis.config import get_settings
from jarvis.db import JobKind
from jarvis.engines.comfyui import build_from_template, get_template
from test_api import _mock_comfy
from test_profiles import _profile

ROOT = Path(__file__).resolve().parent.parent


def _sent_workflow():
    return json.loads([c for c in respx.calls if c.request.url.path == "/prompt"][0].request.content)["prompt"]


def test_template_defaults_are_instrumental():
    wf = build_from_template("ace15_music", {"prompt": "calm lo-fi, soft piano"})
    enc = wf["5"]["inputs"]
    assert enc["tags"] == "calm lo-fi, soft piano" and enc["lyrics"] == "[Instrumental]"
    assert enc["duration"] == 60 and wf["7"]["inputs"]["seconds"] == 60
    assert enc["timesignature"] == "4" and enc["keyscale"] == "C major" and enc["generate_audio_codes"] is True
    assert enc["seed"] == wf["8"]["inputs"]["seed"] and enc["seed"] >= 0   # one random seed, both nodes
    assert wf["8"]["inputs"]["steps"] == 8 and wf["10"]["class_type"] == "SaveAudioMP3"
    assert get_template("ace15_music")["meta"]["kind"] == "music_generate"


@respx.mock
def test_music_generate(client, auth):
    _mock_comfy(png=b"ID3 mp3data", kind="audio", filename="music_00001_.mp3")
    r = client.post("/api/v1/music/generate", headers=auth, json={
        "prompt": "warm acoustic guitar, upbeat", "duration": 30, "bpm": 110, "key": "a MINOR",
        "time_signature": 3, "seed": 7, "audio_codes": False})
    assert r.status_code == 202, r.text
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert job["kind"] == "music_generate" and job["result"]["template"] == "ace15_music" and job["result"]["seed"] == 7
    f = job["result"]["files"][0]
    assert f["content_type"] == "audio/mpeg"
    enc = _sent_workflow()["5"]["inputs"]
    assert (enc["duration"], enc["bpm"], enc["keyscale"], enc["timesignature"]) == (30, 110, "A minor", "3")
    assert enc["generate_audio_codes"] is False and enc["lyrics"] == "[Instrumental]"


@respx.mock
def test_music_with_lyrics(client, auth):
    _mock_comfy(png=b"ID3", kind="audio", filename="music_00001_.mp3")
    r = client.post("/api/v1/music/generate", headers=auth, json={
        "prompt": "french chanson, accordion", "lyrics": "[verse]\nSous le ciel de Paris", "language": "FR"})
    assert r.status_code == 202, r.text
    enc = _sent_workflow()["5"]["inputs"]
    assert enc["lyrics"].startswith("[verse]") and enc["language"] == "fr"


@pytest.mark.parametrize("body", [
    {},                                                  # no style
    {"prompt": "x", "key": "H major"},
    {"prompt": "x", "language": "klingon"},
    {"prompt": "x", "duration": 601},
    {"prompt": "x", "time_signature": 5},
    {"prompt": "x", "template": "txt2img_sd15"},         # an image template
])
def test_music_refusals(client, auth, body):
    r = client.post("/api/v1/music/generate", headers=auth, json=body)
    assert r.status_code in (400, 422), r.text


def test_music_raw_workflow_needs_admin(client, auth):
    r = client.post("/api/v1/music/generate", headers=auth, json={"workflow": {"1": {}}})
    assert r.status_code == 403


@respx.mock
def test_music_profile(client, auth):
    _mock_comfy(png=b"ID3", kind="audio", filename="music_00001_.mp3")
    p = _profile(client, auth, engine="music", settings={
        "prompt_template": "{prompt}, instrumental, soft, no drums", "params": {"duration": 20, "bpm": 70}})
    r = client.post("/api/v1/music/generate", headers=auth, json={"prompt": "rainy café", "profile": p["name"], "bpm": 80})
    assert r.status_code == 202, r.text
    enc = _sent_workflow()["5"]["inputs"]
    assert enc["tags"] == "rainy café, instrumental, soft, no drums"
    assert enc["duration"] == 20 and enc["bpm"] == 80   # the request wins over the profile
    bad = client.post("/api/v1/profiles", headers=auth, json={"name": "m-bad", "engine": "music",
                                                              "settings": {"template": "txt2img_sd15"}})
    assert bad.status_code == 400


def test_fleet_queue(monkeypatch):
    monkeypatch.setattr(get_settings(), "fleet", True)
    assert fleet.queue_for(JobKind.music_generate, {"template": "ace15_music"}) == "comfy.ace15_music"
    monkeypatch.setattr(get_settings(), "fleet", False)
    assert fleet.queue_for(JobKind.music_generate, {"template": "ace15_music"}) == "comfy"


def _module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_server_offers_music_only_with_its_models():
    node = _module("jarvis_node", ROOT / "fleet" / "jarvis_node.py")
    template = node.load_templates(ROOT)["ace15_music"]
    combo = lambda *options: [list(options)]  # noqa: E731 (ComfyUI's object_info shape of a choice)
    object_info = {
        "UNETLoader": {"input": {"required": {"unet_name": combo("acestep_v1.5_turbo.safetensors")}}},
        "DualCLIPLoader": {"input": {"required": {"clip_name1": combo("qwen_0.6b_ace15.safetensors"),
                                                  "clip_name2": combo("qwen_0.6b_ace15.safetensors"),
                                                  "type": combo("ace")}}},
        "VAELoader": {"input": {"required": {"vae_name": combo("ace_1.5_vae.safetensors")}}},
        **{cls: {"input": {"required": {}}} for cls in (
            "ModelSamplingAuraFlow", "TextEncodeAceStepAudio1.5", "ConditioningZeroOut", "EmptyAceStep1.5LatentAudio",
            "KSampler", "VAEDecodeAudio", "SaveAudioMP3", "LoadAudio", "VAEEncodeAudio", "ReferenceTimbreAudio")},
    }
    assert node.template_missing(template, object_info) == ["DualCLIPLoader.clip_name2 qwen_1.7b_ace15.safetensors"]
    object_info["DualCLIPLoader"]["input"]["required"]["clip_name2"] = combo("qwen_1.7b_ace15.safetensors")
    assert node.template_missing(template, object_info) == []
    del object_info["TextEncodeAceStepAudio1.5"]   # a ComfyUI older than ACE-Step 1.5
    assert node.template_missing(template, object_info) == ["node TextEncodeAceStepAudio1.5"]


def test_window_music_pack(tmp_path, monkeypatch):
    gui = _module("jarvis_node_gui", ROOT / "fleet" / "jarvis_node_gui.py")
    monkeypatch.setenv("JARVIS_ENGINES_DIR", str(tmp_path))
    controller = gui.Controller.__new__(gui.Controller)
    pack = lambda: next(p for p in controller.comfy_packs() if p["name"] == "ace15")  # noqa: E731
    assert pack()["installed"] is False and "music" in pack()["what"]
    files = pack()["files"]   # installed: all its files (the UNET alone: partly)
    for i, name in enumerate(files):
        path = tmp_path / "ComfyUI" / "models" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        assert pack()["installed"] is (True if i == len(files) - 1 else None)
    assert len(files) == 4 and pack()["size"] == 4
