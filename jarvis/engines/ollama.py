"""Ollama adapter (LLM). https://github.com/ollama/ollama/blob/main/docs/api.md

Thinking models: some (qwen3:4b, the "thinking" builds) cannot turn reasoning off. Asked for
think=false, Ollama then returns the reasoning as plain text in the answer. For those models the
adapter asks for think=true, so the reasoning comes back apart, and leaves it out of the answer
unless the request asked for it. They are slow on a CPU (minutes): prefer an instruct build.
"""

import re
import time

import httpx

from jarvis.config import get_settings
from jarvis.engines import EngineError


_THINK_END = re.compile(r"^.*?</think>\s*", re.DOTALL)
_CAPS_TTL = 300.0  # seconds: a model pulled again with other capabilities is seen within 5 min
_caps_cache: dict[tuple[str, str], tuple[float, dict]] = {}


def strip_thinking(content: str) -> str:
    """Drop reasoning that leaked into the answer ("...</think>answer")."""
    return _THINK_END.sub("", content, count=1) if "</think>" in content else content


class OllamaClient:
    def __init__(self, base_url: str | None = None, timeout: float | None = None):
        s = get_settings()
        self.base_url = (base_url or s.ollama_url).rstrip("/")
        self.timeout = timeout or s.ollama_timeout

    def _post(self, path: str, payload: dict) -> dict:
        try:
            r = httpx.post(f"{self.base_url}{path}", json=payload, timeout=self.timeout)
        except httpx.HTTPError as e:
            raise EngineError(f"Ollama unreachable at {self.base_url}: {e}") from e
        if r.status_code >= 400:
            raise EngineError(f"Ollama error {r.status_code}: {r.text[:500]}")
        return r.json()

    def thinking_modes(self, model: str) -> dict:
        """What the model supports: {"thinking": bool, "can_disable": bool}. Cached; unknown = permissive."""
        key = (self.base_url, model)
        hit = _caps_cache.get(key)
        if hit and time.monotonic() - hit[0] < _CAPS_TTL:
            return hit[1]
        modes = {"thinking": False, "can_disable": True}
        try:
            r = httpx.post(f"{self.base_url}/api/show", json={"model": model}, timeout=10)
            if r.status_code == 200:
                data = r.json()
                if "thinking" in (data.get("capabilities") or []):
                    values = (data.get("thinking") or {}).get("values")
                    modes = {"thinking": True, "can_disable": values is None or False in values}
                _caps_cache[key] = (time.monotonic(), modes)
        except Exception:  # best effort: chat itself reports an unreachable Ollama
            pass
        return modes

    def chat(self, messages: list[dict], model: str | None = None, options: dict | None = None,
             system: str | None = None, think: bool | None = None) -> dict:
        model = model or get_settings().ollama_default_model
        if system:
            messages = [{"role": "system", "content": system}, *messages]
        payload: dict = {"model": model, "messages": messages, "stream": False}
        threads, most = get_settings().ollama_num_thread, get_settings().ollama_max_thread
        if threads and "num_thread" not in (options or {}):
            options = {**(options or {}), "num_thread": threads}
        if most and int((options or {}).get("num_thread") or 0) > most:
            options = {**options, "num_thread": most}
        gpu = get_settings().ollama_num_gpu
        if gpu == 0 or (gpu is not None and "num_gpu" not in (options or {})):   # GPU off: never on it
            options = {**(options or {}), "num_gpu": gpu}
        if options:
            payload["options"] = options
        send_think = think
        if not think:  # None or False: a model that cannot stop thinking must be asked to think,
            modes = self.thinking_modes(model)  # or its reasoning comes back mixed into the answer
            if modes["thinking"] and not modes["can_disable"]:
                send_think = True
        if send_think is not None:
            payload["think"] = send_think
        data = self._post("/api/chat", payload)
        msg = data.get("message") or {}
        return {
            "model": data.get("model", model),
            "content": strip_thinking(msg.get("content") or ""),
            "thinking": msg.get("thinking") if think is not False else None,
            "done_reason": data.get("done_reason"),
            "usage": {
                "prompt_tokens": data.get("prompt_eval_count"),
                "completion_tokens": data.get("eval_count"),
                "total_duration_ms": (data.get("total_duration") or 0) / 1e6,
            },
        }

    def list_models(self) -> list[dict]:
        try:
            r = httpx.get(f"{self.base_url}/api/tags", timeout=10)
            r.raise_for_status()
        except httpx.HTTPError as e:
            raise EngineError(f"Ollama unreachable at {self.base_url}: {e}") from e
        return [{"name": m["name"], "size": m.get("size")} for m in r.json().get("models", [])]

    def health(self) -> bool:
        try:
            return httpx.get(f"{self.base_url}/api/version", timeout=3).status_code == 200
        except httpx.HTTPError:
            return False
