import itertools
import json
import uuid

import httpx
import respx

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x04\x00\x00\x00\x03\x00" + b"\x00" * 32  # 1024 x 768


def _name(prefix="p"):
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


class FakeComfy:
    """A ComfyUI that answers every prompt at once: one PNG per image workflow, an MP4 for the video one."""

    def __init__(self, video_nodes=True):
        self.prompts, self.uploads, self._ids = [], [], itertools.count(1)
        respx.post("http://comfy.test/upload/image").mock(side_effect=self._upload)
        respx.post("http://comfy.test/prompt").mock(side_effect=self._prompt)
        respx.get(url__regex=r"http://comfy\.test/history/.*").mock(side_effect=self._history)
        respx.get("http://comfy.test/queue").mock(return_value=httpx.Response(200, json={"queue_running": [], "queue_pending": []}))
        respx.get("http://comfy.test/view").mock(side_effect=self._view)
        respx.get("http://comfy.test/object_info/VHS_VideoCombine").mock(
            return_value=httpx.Response(200, json={"VHS_VideoCombine": {}} if video_nodes else {}))

    def _upload(self, request):
        name = request.content.split(b'filename="', 1)[1].split(b'"', 1)[0].decode()
        self.uploads.append(name)
        return httpx.Response(200, json={"name": name, "subfolder": "", "type": "input"})

    def _prompt(self, request):
        wf = json.loads(request.content)["prompt"]
        pid = f"p{next(self._ids)}"
        self.prompts.append((pid, wf))
        return httpx.Response(200, json={"prompt_id": pid, "node_errors": {}})

    def _history(self, request):
        pid = request.url.path.rsplit("/", 1)[1]
        wf = dict(self.prompts)[pid]
        if any(n["class_type"] == "VHS_VideoCombine" for n in wf.values()):
            out = {"video": {"gifs": [{"filename": "storyboard_00001.mp4", "subfolder": "jarvis", "type": "output"}]}}
        else:
            out = {"13": {"images": [{"filename": f"{pid}.png", "subfolder": "jarvis", "type": "output"}]}}
        return httpx.Response(200, json={pid: {"status": {"status_str": "success", "completed": True}, "outputs": out}})

    def _view(self, request):
        return httpx.Response(200, content=b"MP4DATA" if request.url.params["filename"].endswith(".mp4") else PNG)

    def image_workflows(self):
        return [wf for _, wf in self.prompts if not any(n["class_type"] == "VHS_VideoCombine" for n in wf.values())]


def _image_profile(client, auth, **settings):
    r = client.post("/api/v1/profiles", headers=auth, json={
        "name": _name("cartoon"), "engine": "image", "training": True,
        "settings": {"template": "qwen21", **settings}})
    assert r.status_code == 201, r.text
    return r.json()


def _add_ref(client, auth, profile, name="robot", data=PNG):
    return client.post(f"/api/v1/profiles/{profile['id']}/references", headers=auth,
                       data={"name": name}, files={"file": (f"{name}.png", data, "image/png")})


def _encoder(wf):
    return next(n for n in wf.values() if n["class_type"] == "TextEncodeQwenImage21")["inputs"]


# ---------------------------------------------------------------- references


def test_reference_upload_list_replace_delete(client, auth, other_auth):
    p = _image_profile(client, auth)
    r = _add_ref(client, auth, p)
    assert r.status_code == 201, r.text
    refs = r.json()["references"]
    assert [x["name"] for x in refs] == ["robot"] and refs[0]["url"].endswith(".png")
    d = client.get("/" + refs[0]["url"].split("/", 3)[3], headers=auth)
    assert d.status_code == 200 and d.content == PNG
    assert client.get("/" + refs[0]["url"].split("/", 3)[3], headers=other_auth).status_code == 404

    _add_ref(client, auth, p, "robot")  # same name: replaced, not added
    for n in ("side", "back", "cat"):
        assert _add_ref(client, auth, p, n).status_code == 201
    assert _add_ref(client, auth, p, "fifth").status_code == 409  # 4 at most
    assert [x["name"] for x in client.get(f"/api/v1/profiles/{p['id']}", headers=auth).json()["references"]] == \
        ["robot", "side", "back", "cat"]

    r = client.delete(f"/api/v1/profiles/{p['id']}/references/side", headers=auth)
    assert r.status_code == 200 and [x["name"] for x in r.json()["references"]] == ["robot", "back", "cat"]
    assert client.delete(f"/api/v1/profiles/{p['id']}/references/side", headers=auth).status_code == 404
    assert _add_ref(client, other_auth, p).status_code == 404  # not their profile


def test_reference_validation(client, auth):
    p = _image_profile(client, auth)
    assert _add_ref(client, auth, p, "bad name!").status_code == 422
    r = client.post(f"/api/v1/profiles/{p['id']}/references", headers=auth, data={"name": "x"},
                    files={"file": ("x.txt", b"hello", "text/plain")})
    assert r.status_code == 415
    assert client.post(f"/api/v1/profiles/{p['id']}/references", headers=auth, data={"name": "x"}).status_code == 422
    llm = client.post("/api/v1/profiles", headers=auth, json={"name": _name(), "engine": "llm"}).json()
    assert _add_ref(client, auth, llm).status_code == 400


@respx.mock
def test_reference_from_a_job_output(client, auth, other_auth):
    FakeComfy()
    job = client.post("/api/v1/images/generate", headers=auth, json={"prompt": "a robot", "template": "qwen21"}).json()
    job = client.get(job["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    url = job["result"]["files"][0]["url"]
    p = _image_profile(client, auth)
    r = client.post(f"/api/v1/profiles/{p['id']}/references", headers=auth, data={"name": "main", "from_file": url})
    assert r.status_code == 201, r.text
    p2 = _image_profile(client, other_auth)
    r = client.post(f"/api/v1/profiles/{p2['id']}/references", headers=other_auth, data={"name": "x", "from_file": url})
    assert r.status_code == 404  # someone else's job


# ---------------------------------------------------------------- generation with style and references


@respx.mock
def test_generate_with_style_and_references(client, auth):
    fake = FakeComfy()
    p = _image_profile(client, auth, prompt_template="{prompt}. Flat 2D cartoon, transparent background",
                       params={"width": 768})
    _add_ref(client, auth, p, "robot")
    _add_ref(client, auth, p, "cat")
    job = client.post("/api/v1/images/generate", headers=auth, json={"prompt": "the robot waves", "profile": p["name"]}).json()
    assert client.get(job["status_url"], headers=auth).json()["status"] == "succeeded"
    wf = fake.image_workflows()[-1]
    enc = _encoder(wf)
    assert enc["prompt"] == "the robot waves. Flat 2D cartoon, transparent background"
    assert sorted(k for k in enc if k.startswith("images.")) == ["images.image_1", "images.image_2"]
    loads = sorted(n["inputs"]["image"] for n in wf.values() if n["class_type"] == "LoadImage")
    assert len(loads) == 2 and all(x in fake.uploads for x in loads)
    assert next(n for n in wf.values() if n["class_type"] == "EmptyLatentImage")["inputs"]["width"] == 768


# ---------------------------------------------------------------- storyboards


@respx.mock
def test_storyboard(client, auth):
    fake = FakeComfy()
    p = _image_profile(client, auth, prompt_template="{prompt}, cartoon")
    _add_ref(client, auth, p, "robot")
    r = client.post("/api/v1/storyboards", headers=auth, json={
        "profile": p["name"], "seed": 5, "seconds_per_scene": 1.5, "fps": 4, "background": "#102030",
        "scenes": ["the robot wakes up", {"prompt": "the robot waves", "seconds": 3}, {"prompt": "the robot sleeps", "seed": 9}]})
    assert r.status_code == 202, r.text
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    res = job["result"]
    assert [s["prompt"] for s in res["scenes"]] == ["the robot wakes up", "the robot waves", "the robot sleeps"]
    assert [s["seed"] for s in res["scenes"]] == [5, 5, 9] and [s["seconds"] for s in res["scenes"]] == [1.5, 3, 1.5]
    assert [f["filename"] for f in res["files"]] == ["scene_01.png", "scene_02.png", "scene_03.png", "storyboard.mp4"]
    assert res["video"]["content_type"] == "video/mp4"
    assert job["feedback_url"]  # training profile: the storyboard takes ok/nok

    scenes = fake.image_workflows()
    assert [_encoder(wf)["prompt"] for wf in scenes] == ["the robot wakes up, cartoon", "the robot waves, cartoon",
                                                         "the robot sleeps, cartoon"]
    assert all("images.image_1" in _encoder(wf) for wf in scenes)
    video = next(wf for _, wf in fake.prompts if wf.get("video", {}).get("class_type") == "VHS_VideoCombine")
    assert video["bg"]["inputs"] == {"width": 1024, "height": 768, "batch_size": 1, "color": 0x102030}
    assert [video[f"r{i}"]["inputs"]["amount"] for i in range(3)] == [6, 12, 6]  # seconds x fps
    assert video["video"]["inputs"]["frame_rate"] == 4


@respx.mock
def test_storyboard_without_video_nodes(client, auth):
    FakeComfy(video_nodes=False)
    r = client.post("/api/v1/storyboards", headers=auth, json={"scenes": ["a red ball", "a blue ball"]})
    job = client.get(r.json()["status_url"], headers=auth).json()
    assert job["status"] == "succeeded", job
    assert len(job["result"]["files"]) == 2 and "video" not in job["result"]
    assert "VideoHelperSuite" in job["result"]["video_skipped"]


def test_storyboard_validation(client, auth):
    assert client.post("/api/v1/storyboards", headers=auth, json={"scenes": []}).status_code == 422
    assert client.post("/api/v1/storyboards", headers=auth, json={"scenes": ["x"], "background": "red"}).status_code == 422
    llm = client.post("/api/v1/profiles", headers=auth, json={"name": _name(), "engine": "llm"}).json()
    assert client.post("/api/v1/storyboards", headers=auth, json={"scenes": ["x"], "profile": llm["id"]}).status_code == 400
    r = client.post("/api/v1/storyboards", headers=auth, json={"scenes": ["x"], "template": "img2img_sd15"})
    assert r.status_code == 400
