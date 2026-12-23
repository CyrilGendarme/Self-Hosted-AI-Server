import json

import httpx
import respx

from jarvis.engines.ollama import OllamaClient, strip_thinking


def _show(model, caps, thinking=None):
    body = {"capabilities": caps}
    if thinking is not None:
        body["thinking"] = thinking
    return respx.post("http://ollama.test/api/show", json__model=model).mock(return_value=httpx.Response(200, json=body))


def _chat(content="Hi there!", thinking=None):
    msg = {"role": "assistant", "content": content}
    if thinking:
        msg["thinking"] = thinking
    return respx.post("http://ollama.test/api/chat").mock(
        return_value=httpx.Response(200, json={"model": "m", "message": msg, "done_reason": "stop"}))


def _sent(route):
    return json.loads(route.calls[-1].request.content)


@respx.mock
def test_thinking_only_model_think_false():
    """qwen3:4b style: thinking cannot be off. Ask for it on, return only the answer."""
    _show("think-only:1", ["completion", "thinking"], {"values": [True], "default": True})
    route = _chat("Hello friend!", thinking="The user wants a greeting...")
    out = OllamaClient().chat([{"role": "user", "content": "hi"}], model="think-only:1", think=False)
    assert _sent(route)["think"] is True
    assert out["content"] == "Hello friend!" and out["thinking"] is None


@respx.mock
def test_thinking_only_model_default_returns_reasoning():
    _show("think-only:2", ["completion", "thinking"], {"values": [True], "default": True})
    route = _chat("Hello!", thinking="reasoning")
    out = OllamaClient().chat([{"role": "user", "content": "hi"}], model="think-only:2")
    assert _sent(route)["think"] is True and out["thinking"] == "reasoning"


@respx.mock
def test_optional_thinking_left_to_the_model():
    """qwen3:4b-instruct style: can think, does not by default. think unset stays unset (fast)."""
    _show("think-any:1", ["completion", "thinking"], {"values": [True, False], "default": False})
    route = _chat("Hello!")
    OllamaClient().chat([{"role": "user", "content": "hi"}], model="think-any:1")
    assert "think" not in _sent(route)


@respx.mock
def test_thinking_can_be_disabled():
    _show("think-any:2", ["completion", "thinking"], {"values": [True, False], "default": True})
    route = _chat("Hello!")
    OllamaClient().chat([{"role": "user", "content": "hi"}], model="think-any:2", think=False)
    assert _sent(route)["think"] is False


@respx.mock
def test_plain_model_gets_no_think_flag():
    _show("plain:1", ["completion"])
    route = _chat()
    OllamaClient().chat([{"role": "user", "content": "hi"}], model="plain:1")
    assert "think" not in _sent(route)


@respx.mock
def test_show_failure_falls_back():
    respx.post("http://ollama.test/api/show").mock(return_value=httpx.Response(404, json={"error": "x"}))
    route = _chat("ok")
    out = OllamaClient().chat([{"role": "user", "content": "hi"}], model="unknown:1", think=False)
    assert _sent(route)["think"] is False and out["content"] == "ok"


def test_strip_thinking():
    assert strip_thinking("Okay, the user...\n</think>\n\nHello!") == "Hello!"
    assert strip_thinking("Hello!") == "Hello!"


@respx.mock
def test_num_thread_setting(monkeypatch):
    from jarvis.config import get_settings

    monkeypatch.setattr(get_settings(), "ollama_num_thread", 8)
    _show("plain:2", ["completion"])
    route = _chat()
    OllamaClient().chat([{"role": "user", "content": "hi"}], model="plain:2", options={"temperature": 0})
    assert _sent(route)["options"] == {"temperature": 0, "num_thread": 8}
    OllamaClient().chat([{"role": "user", "content": "hi"}], model="plain:2", options={"num_thread": 4})
    assert _sent(route)["options"] == {"num_thread": 4}  # the request wins
    monkeypatch.setattr(get_settings(), "ollama_max_thread", 3)   # a fleet node's CPU ceiling
    OllamaClient().chat([{"role": "user", "content": "hi"}], model="plain:2", options={"num_thread": 16})
    assert _sent(route)["options"] == {"num_thread": 3}  # ...but never past the ceiling
    OllamaClient().chat([{"role": "user", "content": "hi"}], model="plain:2")
    assert _sent(route)["options"] == {"num_thread": 3}
