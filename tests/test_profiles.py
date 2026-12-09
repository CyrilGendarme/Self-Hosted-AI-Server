import json
import uuid

import httpx
import respx

from test_api import _mock_comfy


def _name(prefix="p"):
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _ollama(content="ok"):
    return respx.post("http://ollama.test/api/chat").mock(return_value=httpx.Response(200, json={
        "model": "m", "message": {"role": "assistant", "content": content}, "done_reason": "stop"}))


def _profile(client, headers, **body):
    body = {"name": _name(), "engine": "llm", **body}
    r = client.post("/api/v1/profiles", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


# ---------------------------------------------------------------- CRUD


def test_profile_crud(client, auth):
    p = _profile(client, auth, model="qwen3:4b", description="short answers",
                 settings={"system": "Be brief", "options": {"temperature": 0.2}})
    assert p["model"] == "qwen3:4b" and p["settings"]["system"] == "Be brief" and not p["training"]

    by_name = client.get(f"/api/v1/profiles/{p['name']}", headers=auth).json()
    assert by_name["id"] == p["id"] and by_name["feedback"] == {"ok": 0, "nok": 0}

    listed = client.get("/api/v1/profiles", params={"engine": "llm", "model": "qwen3:4b"}, headers=auth).json()
    assert p["id"] in [x["id"] for x in listed["items"]]

    r = client.patch(f"/api/v1/profiles/{p['id']}", json={"training": True, "settings": {"think": False}},
                     headers=auth)
    assert r.status_code == 200 and r.json()["training"] and r.json()["settings"] == {"think": False}

    assert client.delete(f"/api/v1/profiles/{p['id']}", headers=auth).status_code == 204
    assert client.get(f"/api/v1/profiles/{p['id']}", headers=auth).status_code == 404


def test_profile_validation(client, auth):
    bad = client.post("/api/v1/profiles", json={"name": _name(), "engine": "llm", "settings": {"voice": "x"}},
                      headers=auth)
    assert bad.status_code == 422
    assert client.post("/api/v1/profiles", json={"name": "bad name!", "engine": "llm"}, headers=auth).status_code == 422
    tpl = client.post("/api/v1/profiles", json={"name": _name(), "engine": "image",
                                                "settings": {"template": "animatediff_txt2vid"}}, headers=auth)
    assert tpl.status_code == 400


def test_profile_name_unique_per_engine(client, auth):
    name = _name()
    _profile(client, auth, name=name)
    dup = client.post("/api/v1/profiles", json={"name": name, "engine": "llm"}, headers=auth)
    assert dup.status_code == 409
    _profile(client, auth, name=name, engine="tts")  # same name, other engine: fine
    assert client.get(f"/api/v1/profiles/{name}", headers=auth).status_code == 409  # ambiguous
    assert client.get(f"/api/v1/profiles/{name}", params={"engine": "tts"}, headers=auth).json()["engine"] == "tts"


def test_profile_visibility(client, auth, other_auth, admin_auth):
    private = _profile(client, auth)
    assert client.get(f"/api/v1/profiles/{private['id']}", headers=other_auth).status_code == 404
    assert client.get(f"/api/v1/profiles/{private['id']}", headers=admin_auth).status_code == 200

    assert client.post("/api/v1/profiles", json={"name": _name(), "engine": "llm", "shared": True},
                       headers=auth).status_code == 403
    shared = _profile(client, admin_auth, shared=True)
    assert client.get(f"/api/v1/profiles/{shared['id']}", headers=other_auth).status_code == 200
    assert client.patch(f"/api/v1/profiles/{shared['id']}", json={"model": "x"},
                        headers=other_auth).status_code == 403
    assert client.delete(f"/api/v1/profiles/{shared['id']}", headers=other_auth).status_code == 403


# ---------------------------------------------------------------- profile in requests


@respx.mock
def test_chat_with_profile(client, auth):
    route = _ollama()
    p = _profile(client, auth, model="llama3.2:1b",
                 settings={"system": "Answer in French", "options": {"temperature": 0.1, "num_ctx": 2048},
                           "think": False})
    r = client.post("/api/v1/chat", json={"prompt": "hi", "profile": p["name"], "options": {"temperature": 0.9}},
                    headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["profile"] == p["name"] and r.json()["id"]
    sent = json.loads(route.calls[0].request.content)
    assert sent["model"] == "llama3.2:1b" and sent["think"] is False
    assert sent["messages"][0] == {"role": "system", "content": "Answer in French"}
    assert sent["options"] == {"temperature": 0.9, "num_ctx": 2048}  # request wins, profile fills in

    r = client.post("/api/v1/chat", json={"prompt": "hi", "profile": p["name"], "model": "other",
                                          "system": "Mine"}, headers=auth)
    sent = json.loads(route.calls[1].request.content)
    assert sent["model"] == "other" and sent["messages"][0]["content"] == "Mine"


def test_profile_wrong_engine_or_unknown(client, auth):
    tts = _profile(client, auth, engine="tts")
    assert client.post("/api/v1/chat", json={"prompt": "hi", "profile": tts["id"]}, headers=auth).status_code == 400
    assert client.post("/api/v1/chat", json={"prompt": "hi", "profile": "nope"}, headers=auth).status_code == 404


@respx.mock
def test_image_with_profile(client, auth):
    _mock_comfy()
    p = _profile(client, auth, engine="image", model="dreamshaper.safetensors",
                 settings={"params": {"steps": 7, "negative_prompt": "blurry"}})
    r = client.post("/api/v1/images/generate", json={"prompt": "a fox", "profile": p["name"], "cfg": 3},
                    headers=auth)
    assert r.status_code == 202, r.text
    assert r.json()["profile"] == p["name"] and r.json()["profile_id"] == p["id"]
    sent = json.loads(respx.calls[0].request.content)["prompt"]
    assert sent["3"]["inputs"]["steps"] == 7 and sent["3"]["inputs"]["cfg"] == 3
    assert sent["4"]["inputs"]["ckpt_name"] == "dreamshaper.safetensors"
    assert sent["7"]["inputs"]["text"] == "blurry"


def test_synthesize_with_profile(client, auth, monkeypatch):
    from jarvis.engines import piper

    seen = {}

    def fake(text, voice=None, length_scale=None, speaker_id=None):
        seen.update(voice=voice, length_scale=length_scale)
        return b"RIFF fake"

    monkeypatch.setattr(piper, "synthesize", fake)
    p = _profile(client, auth, engine="tts", model="fr_FR-siwis-medium", settings={"length_scale": 1.3})
    r = client.post("/api/v1/audio/synthesize", json={"text": "Bonjour", "profile": p["name"]}, headers=auth)
    assert r.status_code == 202, r.text
    assert seen == {"voice": "fr_FR-siwis-medium", "length_scale": 1.3}


# ---------------------------------------------------------------- feedback


@respx.mock
def test_feedback_lifecycle(client, auth, other_auth):
    _ollama("Paris")
    p = _profile(client, auth, training=True)
    r = client.post("/api/v1/chat", json={"prompt": "Capital of France?", "profile": p["name"]}, headers=auth)
    uid, fb_url = r.json()["id"], r.json()["feedback_url"]
    assert fb_url == f"/api/v1/feedback/{uid}"

    assert client.post(fb_url, json={"ok": True}, headers=other_auth).status_code == 404  # not their task
    assert client.post(fb_url, json={"ok": "maybe"}, headers=auth).status_code == 422
    r = client.post(fb_url, json={"ok": True}, headers=auth)
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["profile_id"] == p["id"]
    r = client.post(fb_url, json={"ok": False}, headers=auth)  # later: changed its mind
    assert r.json()["ok"] is False

    job = client.get(f"/api/v1/jobs/{uid}", headers=auth).json()
    assert job["status"] == "succeeded" and job["feedback"] is False and job["result"]["content"] == "Paris"
    assert client.get(f"/api/v1/profiles/{p['id']}", headers=auth).json()["feedback"] == {"ok": 0, "nok": 1}

    export = client.get("/api/v1/feedback", params={"profile": p["name"]}, headers=auth).json()
    assert export["total"] == 1
    s = export["items"][0]
    assert s["ok"] is False and s["output"]["content"] == "Paris" and "profile" not in s["input"]
    assert s["input"]["messages"][-1]["content"] == "Capital of France?"

    lines = client.get("/api/v1/feedback", params={"profile": p["id"], "format": "jsonl"}, headers=auth).text
    assert len(lines.strip().splitlines()) == 1

    # Feedback outlives the profile
    client.delete(f"/api/v1/profiles/{p['id']}", headers=auth)
    assert client.get("/api/v1/feedback", params={"profile": p["id"]}, headers=auth).json()["total"] == 1

    assert client.delete(fb_url, headers=auth).status_code == 204
    assert client.get(fb_url, headers=auth).status_code == 404


@respx.mock
def test_feedback_only_with_training_profile(client, auth):
    _ollama()
    plain = client.post("/api/v1/chat", json={"prompt": "hi"}, headers=auth).json()
    assert plain["id"] and plain["feedback_url"] is None
    assert client.post(f"/api/v1/feedback/{plain['id']}", json={"ok": True}, headers=auth).status_code == 409

    p = _profile(client, auth, training=False)
    r = client.post("/api/v1/chat", json={"prompt": "hi", "profile": p["name"]}, headers=auth).json()
    assert client.post(f"/api/v1/feedback/{r['id']}", json={"ok": True}, headers=auth).status_code == 409


@respx.mock
def test_feedback_on_async_job(client, auth):
    _mock_comfy()
    p = _profile(client, auth, engine="image", training=True)
    job = client.post("/api/v1/images/generate", json={"prompt": "a fox", "profile": p["id"]}, headers=auth).json()
    assert job["feedback_url"] == f"/api/v1/feedback/{job['id']}"
    assert client.post(job["feedback_url"], json={"ok": True}, headers=auth).status_code == 200
    s = client.get("/api/v1/feedback", params={"profile": p["id"], "ok": True}, headers=auth).json()["items"][0]
    assert s["kind"] == "image_generate" and s["output"]["files"]


def test_feedback_needs_a_result(client, auth):
    from jarvis.db import Job, JobKind, JobStatus, get_sessionmaker

    p = _profile(client, auth, training=True)
    me = client.get("/api/v1/jobs", headers=auth)  # any call, to know the key works
    assert me.status_code == 200
    with get_sessionmaker()() as db:
        from jarvis.db import ApiKey
        from sqlalchemy import select

        key_id = db.scalar(select(ApiKey.id).where(ApiKey.name == "tests"))
        job = Job(kind=JobKind.chat, status=JobStatus.failed, api_key_id=key_id, profile_id=p["id"],
                  params={"profile": {"id": p["id"], "name": p["name"], "training": True}})
        db.add(job)
        db.commit()
        jid = job.id
    assert client.post(f"/api/v1/feedback/{jid}", json={"ok": True}, headers=auth).status_code == 409


def test_init_db_adds_missing_column(tmp_path, monkeypatch):
    """An existing jobs table without profile_id gets the column."""
    from sqlalchemy import create_engine, inspect, text

    from jarvis import db as dbmod

    url = f"sqlite:///{tmp_path / 'old.db'}"
    eng = create_engine(url)
    with eng.begin() as c:
        c.execute(text("CREATE TABLE jarvis_jobs (id VARCHAR(36) PRIMARY KEY, kind VARCHAR(32))"))
    monkeypatch.setattr(dbmod, "get_engine", lambda: eng)
    dbmod.init_db()
    dbmod.init_db()  # idempotent
    assert "profile_id" in {c["name"] for c in inspect(eng).get_columns("jarvis_jobs")}
