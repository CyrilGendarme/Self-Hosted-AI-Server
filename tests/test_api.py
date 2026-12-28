import json

import httpx
import respx

from jarvis.engines.comfyui import build_from_template, render_workflow


def test_health_is_public(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "online"


def test_local_test_ui_is_served(client):
    page = client.get("/ui/")
    script = client.get("/ui/app.js")
    assert page.status_code == 200 and "JARVIS test console" in page.text and "large-v3" in page.text
    assert script.status_code == 200 and "X-API-Key" in script.text


def test_api_key_required(client):
    assert client.post("/api/v1/chat", json={"prompt": "hi"}).status_code == 401
    assert client.post("/api/v1/chat", json={"prompt": "hi"}, headers={"X-API-Key": "jv_wrong"}).status_code == 401


def test_bearer_auth_accepted(client, auth):
    token = auth["X-API-Key"]
    r = client.get("/api/v1/jobs", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200


@respx.mock
def test_chat_sync(client, auth):
    route = respx.post("http://ollama.test/api/chat").mock(return_value=httpx.Response(200, json={
        "model": "qwen3:4b", "message": {"role": "assistant", "content": "Hello, I am JARVIS."},
        "done_reason": "stop", "prompt_eval_count": 5, "eval_count": 7, "total_duration": 1_000_000,
    }))
    r = client.post("/api/v1/chat", json={"prompt": "Hello JARVIS", "system": "Be brief"}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["content"] == "Hello, I am JARVIS."
    sent = json.loads(route.calls[0].request.content)
    assert sent["messages"][0] == {"role": "system", "content": "Be brief"}
    assert sent["messages"][-1] == {"role": "user", "content": "Hello JARVIS"}


@respx.mock
def test_chat_engine_down_is_502(client, auth):
    respx.post("http://ollama.test/api/chat").mock(side_effect=httpx.ConnectError("refused"))
    r = client.post("/api/v1/chat", json={"prompt": "hi"}, headers=auth)
    assert r.status_code == 502


@respx.mock
def test_chat_async_job(client, auth):
    respx.post("http://ollama.test/api/chat").mock(return_value=httpx.Response(200, json={
        "model": "m", "message": {"content": "later"}}))
    r = client.post("/api/v1/chat", json={"prompt": "hi", "async": True}, headers=auth)
    assert r.status_code == 200
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded" and job["result"]["content"] == "later"


def _mock_comfy(png=b"\x89PNG fake", kind="images", filename="jarvis_00001_.png"):
    respx.post("http://comfy.test/prompt").mock(return_value=httpx.Response(200, json={"prompt_id": "p1", "node_errors": {}}))
    respx.get("http://comfy.test/history/p1").mock(side_effect=[
        httpx.Response(200, json={}),
        httpx.Response(200, json={"p1": {"status": {"status_str": "success", "completed": True},
                                          "outputs": {"9": {kind: [{"filename": filename, "subfolder": "jarvis", "type": "output"}]}}}}),
    ])
    respx.get("http://comfy.test/queue").mock(return_value=httpx.Response(200, json={"queue_running": [], "queue_pending": []}))
    respx.get("http://comfy.test/view").mock(return_value=httpx.Response(200, content=png))


@respx.mock
def test_image_generate_job_and_file_download(client, auth, other_auth):
    _mock_comfy()
    r = client.post("/api/v1/images/generate", json={"prompt": "a red fox", "steps": 4, "seed": 42}, headers=auth)
    assert r.status_code == 202, r.text
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert job["result"]["seed"] == 42
    sent = json.loads(respx.calls[0].request.content)["prompt"]
    assert sent["6"]["inputs"]["text"] == "a red fox" and sent["3"]["inputs"]["steps"] == 4
    f = job["result"]["files"][0]
    url = "/" + f["url"].split("/", 3)[3]
    d = client.get(url, headers=auth)
    assert d.status_code == 200 and d.content == b"\x89PNG fake" and d.headers["content-type"] == "image/png"
    # another key can see neither the job nor its files
    assert client.get(url, headers=other_auth).status_code == 404
    assert client.get(f"/api/v1/jobs/{job['id']}", headers=other_auth).status_code == 404


@respx.mock
def test_image_generate_comfy_error(client, auth):
    respx.post("http://comfy.test/prompt").mock(return_value=httpx.Response(400, json={"error": "ckpt not found"}))
    r = client.post("/api/v1/images/generate", json={"prompt": "x"}, headers=auth)
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "failed" and "ckpt not found" in job["error"]


@respx.mock
def test_image_edit_uploads_input(client, auth):
    _mock_comfy()
    up = respx.post("http://comfy.test/upload/image").mock(return_value=httpx.Response(200, json={"name": "x.png", "subfolder": "", "type": "input"}))
    r = client.post("/api/v1/images/edit", headers=auth,
                    files={"image": ("cat.png", b"\x89PNG input", "image/png")},
                    data={"prompt": "make it a painting", "denoise": "0.5"})
    assert r.status_code == 202, r.text
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert up.called
    wf = json.loads([c for c in respx.calls if c.request.url.path == "/prompt"][0].request.content)["prompt"]
    assert wf["10"]["inputs"]["image"] == "x.png" and wf["3"]["inputs"]["denoise"] == 0.5


def test_image_edit_rejects_non_image(client, auth):
    r = client.post("/api/v1/images/edit", headers=auth,
                    files={"image": ("a.txt", b"hello", "text/plain")}, data={"prompt": "x"})
    assert r.status_code == 415


@respx.mock
def test_video_generate(client, auth):
    _mock_comfy(png=b"mp4data", kind="gifs", filename="video_00001.mp4")
    r = client.post("/api/v1/videos/generate", json={"prompt": "waves", "frames": 8}, headers=auth)
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert job["result"]["files"][0]["content_type"] == "video/mp4"


def test_video_1080p_template_upscales_frames():
    workflow = build_from_template("animatediff_txt2vid_1080p", {"prompt": "waves"})
    assert workflow["5"]["inputs"]["width"] == 768
    assert workflow["5"]["inputs"]["height"] == 432
    assert workflow["22"]["inputs"]["width"] == 1920
    assert workflow["22"]["inputs"]["height"] == 1080
    assert workflow["21"]["inputs"]["images"] == ["22", 0]


def test_raw_workflow_needs_admin(client, auth):
    r = client.post("/api/v1/images/generate", json={"workflow": {"1": {}}}, headers=auth)
    assert r.status_code == 403


def test_wrong_template_kind(client, auth):
    r = client.post("/api/v1/images/generate", json={"prompt": "x", "template": "img2img_sd15"}, headers=auth)
    assert r.status_code == 400


def test_workflows_listed(client, auth):
    r = client.get("/api/v1/workflows", headers=auth).json()
    assert {"txt2img_sd15", "txt2img_sdxl", "img2img_sd15", "animatediff_txt2vid",
            "animatediff_txt2vid_1080p"} <= set(r)
    assert "prompt" in r["txt2img_sd15"]["parameters"]
    assert r["txt2img_sdxl"]["defaults"]["width"] == 1024
    assert "not native 1080p" in r["animatediff_txt2vid_1080p"]["description"]


def test_transcribe_job(client, auth, monkeypatch):
    from jarvis.engines import whisper

    requested_models = []

    def fake(path, **kw):
        requested_models.append(kw["model"])
        return {"text": "bonjour", "language": "fr", "language_probability": 0.9, "duration": 1.0,
                "segments": [{"start": 0.0, "end": 1.0, "text": "bonjour"}]}

    monkeypatch.setattr(whisper, "transcribe", fake)
    r = client.post("/api/v1/audio/transcribe", headers=auth,
                    files={"file": ("a.wav", b"RIFF....", "audio/wav")}, data={"model": "large-v3"})
    assert r.status_code == 202, r.text
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert job["result"]["text"] == "bonjour"
    assert requested_models == ["large-v3"]
    srt = [f for f in job["result"]["files"] if f["filename"] == "transcript.srt"][0]
    body = client.get("/" + srt["url"].split("/", 3)[3], headers=auth).text
    assert "00:00:00,000 --> 00:00:01,000" in body


def test_synthesize_job(client, auth, monkeypatch):
    from jarvis.engines import piper

    monkeypatch.setattr(piper, "synthesize", lambda text, **kw: b"RIFFwav")
    r = client.post("/api/v1/audio/synthesize", json={"text": "Hello"}, headers=auth)
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert job["result"]["files"][0]["content_type"] == "audio/wav"


def test_synthesize_kokoro_voice(client, auth, monkeypatch):
    from jarvis.engines import kokoro

    calls = []

    def fake(text, **kwargs):
        calls.append((text, kwargs))
        return b"RIFFwav"

    monkeypatch.setattr(kokoro, "synthesize", fake)
    r = client.post("/api/v1/audio/synthesize",
                    json={"text": "Hello", "voice": "kokoro:af_heart", "length_scale": 1.25}, headers=auth)
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert calls == [("Hello", {"voice": "af_heart", "speed": 0.8})]
    assert job["result"]["voice"] == "kokoro:af_heart"


def test_synthesize_kokoro_rejects_piper_speaker_id(client, auth):
    r = client.post("/api/v1/audio/synthesize",
                    json={"text": "Hello", "voice": "kokoro:af_heart", "speaker_id": 0}, headers=auth)
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "failed"
    assert "speaker_id is only supported by Piper voices" in job["error"]


def test_audio_voice_list_includes_kokoro(client, auth, monkeypatch):
    from jarvis.engines import piper

    monkeypatch.setattr(piper, "list_voices", lambda: ["en_US-kristin-medium"])
    voices = client.get("/api/v1/audio/voices", headers=auth).json()["voices"]
    assert "en_US-kristin-medium" in voices
    assert "kokoro:af_heart" in voices


def test_synthesize_missing_voice_fails_cleanly(client, auth):
    r = client.post("/api/v1/audio/synthesize", json={"text": "Hello", "voice": "nope"}, headers=auth)
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "failed"


def test_list_and_cancel(client, auth):
    jobs = client.get("/api/v1/jobs?limit=5", headers=auth).json()
    assert jobs["total"] >= 1
    jid = jobs["items"][0]["id"]
    assert client.delete(f"/api/v1/jobs/{jid}", headers=auth).status_code == 200


def test_file_path_traversal_refused(client, auth):
    assert client.get("/api/v1/files/jobs/../../etc/passwd", headers=auth).status_code in (400, 404)


def test_render_workflow_types():
    wf = {"a": {"inputs": {"n": "{{steps}}", "t": "pre {{prompt}} post"}}}
    out = render_workflow(wf, {"steps": 5, "prompt": "cat"})
    assert out["a"]["inputs"] == {"n": 5, "t": "pre cat post"}


def test_build_template_random_seed():
    wf = build_from_template("txt2img_sd15", {"prompt": "x"})
    assert isinstance(wf["3"]["inputs"]["seed"], int) and wf["3"]["inputs"]["seed"] >= 0


def test_build_sdxl_template_defaults():
    wf = build_from_template("txt2img_sdxl", {"prompt": "a detailed portrait"})
    assert wf["4"]["inputs"]["ckpt_name"] == "sd_xl_base_1.0.safetensors"
    assert wf["5"]["inputs"]["width"] == wf["5"]["inputs"]["height"] == 1024
    assert wf["3"]["inputs"]["steps"] == 30
    assert wf["6"]["class_type"] == "CLIPTextEncodeSDXL"
    assert wf["6"]["inputs"]["text_g"] == "a detailed portrait"


def test_qwen21_unset_references_are_pruned():
    wf = build_from_template("qwen21", {"prompt": "a cartoon robot", "reference_1": "robot.png"})
    enc = next(n for n in wf.values() if n["class_type"] == "TextEncodeQwenImage21")["inputs"]
    assert [k for k in enc if k.startswith("images.")] == ["images.image_1"]
    loads = [n for n in wf.values() if n["class_type"] == "LoadImage"]
    assert [n["inputs"]["image"] for n in loads] == ["robot.png"]
    assert sum(n["class_type"] == "JoinImageWithAlpha" for n in wf.values()) == 1
    for n in wf.values():  # every link points to a node that exists
        for v in n["inputs"].values():
            if isinstance(v, list) and len(v) == 2 and isinstance(v[0], str):
                assert v[0] in wf
    bare = build_from_template("qwen21", {"prompt": "a cartoon robot"})
    assert not any(n["class_type"] in ("LoadImage", "JoinImageWithAlpha") for n in bare.values())
