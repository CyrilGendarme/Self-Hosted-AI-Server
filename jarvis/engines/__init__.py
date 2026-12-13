"""Engine adapters: the only code that talks to Ollama, ComfyUI, Whisper, Piper and Kokoro.

Applications only see the gateway's API; replacing an engine means changing its adapter.
"""


class EngineError(Exception):
    """An engine failed or is unreachable."""
