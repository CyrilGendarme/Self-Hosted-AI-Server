"""Ollama adapter (LLM). https://github.com/ollama/ollama/blob/main/docs/api.md"""

import httpx

from jarvis.config import get_settings
from jarvis.engines import EngineError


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

    def chat(self, messages: list[dict], model: str | None = None, options: dict | None = None,
             system: str | None = None, think: bool | None = None) -> dict:
        model = model or get_settings().ollama_default_model
        if system:
            messages = [{"role": "system", "content": system}, *messages]
        payload: dict = {"model": model, "messages": messages, "stream": False}
        if options:
            payload["options"] = options
        if think is not None:
            payload["think"] = think
        data = self._post("/api/chat", payload)
        msg = data.get("message") or {}
        return {
            "model": data.get("model", model),
            "content": msg.get("content", ""),
            "thinking": msg.get("thinking"),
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
