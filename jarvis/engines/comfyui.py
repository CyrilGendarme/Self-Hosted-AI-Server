"""ComfyUI adapter (images, image edits, video) and its workflow templates.

A template is a JSON file in jarvis/workflows (or JARVIS_WORKFLOWS_DIR, which can add or
override templates):

    {
      "meta": {"description": "...", "kind": "image_generate",
               "defaults": {"steps": 20, ...}, "required": ["prompt"]},
      "workflow": { ...ComfyUI workflow in API format, with "{{name}}" placeholders... }
    }

A string that is exactly "{{name}}" becomes the parameter's value with its type (number,
string...); "{{name}}" inside a longer string is replaced as text. Export a workflow from the
ComfyUI interface with "Export (API)" and put placeholders where the gateway fills values in.
"""

import json
import random
import re
import time
import uuid
from functools import lru_cache
from pathlib import Path

import httpx

from jarvis.config import get_settings
from jarvis.engines import EngineError

BUILTIN_DIR = Path(__file__).resolve().parent.parent / "workflows"
_PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
_MEDIA_KEYS = ("images", "gifs", "videos", "audio")


class TemplateError(EngineError):
    pass


# ---------------------------------------------------------------- templates


def _template_dirs() -> list[Path]:
    dirs = [BUILTIN_DIR]
    extra = get_settings().workflows_dir
    if extra:
        dirs.append(Path(extra))  # later wins: user templates override the built-in ones
    return dirs


@lru_cache
def _load_templates_cached(dirs: tuple[Path, ...]) -> dict[str, dict]:
    templates: dict[str, dict] = {}
    for d in dirs:
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.json")):
            data = json.loads(f.read_text(encoding="utf-8"))
            if "workflow" not in data:
                raise TemplateError(f"{f}: a template needs a 'workflow' key")
            data.setdefault("meta", {})
            templates[f.stem] = data
    return templates


def list_templates() -> dict[str, dict]:
    return _load_templates_cached(tuple(_template_dirs()))


def get_template(name: str) -> dict:
    templates = list_templates()
    if name not in templates:
        raise TemplateError(f"Unknown workflow template {name!r}. Available: {', '.join(sorted(templates))}")
    return templates[name]


def template_placeholders(workflow) -> set[str]:
    found: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
        elif isinstance(node, str):
            found.update(_PLACEHOLDER.findall(node))

    walk(workflow)
    return found


def render_workflow(workflow: dict, values: dict) -> dict:
    missing = template_placeholders(workflow) - set(values)
    if missing:
        raise TemplateError(f"Missing workflow parameters: {', '.join(sorted(missing))}")

    def sub(node):
        if isinstance(node, dict):
            return {k: sub(v) for k, v in node.items()}
        if isinstance(node, list):
            return [sub(v) for v in node]
        if isinstance(node, str):
            whole = _PLACEHOLDER.fullmatch(node.strip())
            if whole:
                return values[whole.group(1)]
            return _PLACEHOLDER.sub(lambda m: str(values[m.group(1)]), node)
        return node

    return sub(workflow)


def build_from_template(name: str, params: dict) -> dict:
    """Template + defaults + the request's parameters -> a ComfyUI workflow."""
    tpl = get_template(name)
    meta = tpl["meta"]
    values = {"checkpoint": get_settings().comfyui_default_checkpoint, **meta.get("defaults", {})}
    values.update({k: v for k, v in params.items() if v is not None})
    for req in meta.get("required", []):
        if values.get(req) in (None, ""):
            raise TemplateError(f"Parameter {req!r} is required by template {name!r}")
    if values.get("seed") in (None, -1):
        values["seed"] = random.randint(0, 2**32 - 1)
    return prune_unset_images(render_workflow(tpl["workflow"], values))


def _is_link(v) -> bool:
    return isinstance(v, list) and len(v) == 2 and isinstance(v[0], str) and isinstance(v[1], int)


# Loaders of optional inputs (a reference image, a reference track): left unset (None), they are removed
OPTIONAL_INPUTS = {"LoadImage": "image", "LoadAudio": "audio"}
# Nodes that cannot run without that input, even with other links alive: removed with it
NEEDS_INPUT = {"VAEEncode": "pixels", "VAEEncodeAudio": "audio"}


def prune_unset_images(workflow: dict) -> dict:
    """Optional image and audio inputs: a LoadImage or LoadAudio left unset (None) is removed, then,
    repeatedly, a node whose links all point to removed nodes (or an encoder that lost what it encodes)
    is removed too, and other nodes just lose those inputs."""
    wf = {k: {**n, "inputs": dict(n.get("inputs", {}))} for k, n in workflow.items()}
    gone = {k for k, n in wf.items()
            if n.get("class_type") in OPTIONAL_INPUTS and n["inputs"].get(OPTIONAL_INPUTS[n["class_type"]]) is None}
    while gone:
        for k in gone:
            wf.pop(k, None)
        new = set()
        for k, n in wf.items():
            links = {name: v for name, v in n["inputs"].items() if _is_link(v)}
            dead = [name for name, v in links.items() if v[0] in gone]
            if not dead:
                continue
            if len(dead) == len(links) or NEEDS_INPUT.get(n.get("class_type")) in dead:
                new.add(k)
            else:
                for name in dead:
                    del n["inputs"][name]
        gone = new
    return wf


def build_slideshow(frames: list[tuple[str, float]], width: int, height: int, fps: int = 8,
                    background: str = "#ffffff", prefix: str = "jarvis/storyboard") -> dict:
    """ComfyUI workflow: images (names in ComfyUI's input folder, with their seconds) -> one MP4, each
    image held for its duration, transparent parts over `background`. Needs VideoHelperSuite."""
    wf: dict = {"bg": {"class_type": "EmptyImage", "inputs": {
        "width": width, "height": height, "batch_size": 1, "color": int(background.lstrip("#"), 16)}}}
    last = None
    for i, (name, seconds) in enumerate(frames):
        load, inv, comp, rep = f"l{i}", f"i{i}", f"c{i}", f"r{i}"
        wf[load] = {"class_type": "LoadImage", "inputs": {"image": name}}
        wf[inv] = {"class_type": "InvertMask", "inputs": {"mask": [load, 1]}}  # LoadImage's mask is 1 - alpha
        wf[comp] = {"class_type": "ImageCompositeMasked", "inputs": {
            "destination": ["bg", 0], "source": [load, 0], "x": 0, "y": 0, "resize_source": True, "mask": [inv, 0]}}
        wf[rep] = {"class_type": "RepeatImageBatch", "inputs": {"image": [comp, 0], "amount": max(1, round(seconds * fps))}}
        if last is None:
            last = rep
        else:
            wf[f"b{i}"] = {"class_type": "ImageBatch", "inputs": {"image1": [last, 0], "image2": [rep, 0]}}
            last = f"b{i}"
    wf["video"] = {"class_type": "VHS_VideoCombine", "inputs": {
        "images": [last, 0], "frame_rate": fps, "loop_count": 0, "filename_prefix": prefix,
        "format": "video/h264-mp4", "pingpong": False, "save_output": True}}
    return wf


def chain_clip(workflow: dict, frames: int, width: int, height: int, drop_first: bool,
               prefix: str = "jarvis/short", save_first: bool = False) -> dict:
    """A video template's workflow as one clip of a chained video: its last frame saved as a PNG (the next
    clip starts from it), its frames scaled to width x height (cropped to fit), without the first frame
    when drop_first (the previous clip's last one, already shown). save_first: its first frame saved too
    (`<prefix>_first`), the anchor that later shots start from when there is no character image."""
    wf = {k: {**n, "inputs": dict(n.get("inputs", {}))} for k, n in workflow.items()}
    decode = next(k for k, n in wf.items() if n.get("class_type") in ("VAEDecodeTiled", "VAEDecode"))
    video = next(k for k, n in wf.items() if n.get("class_type") == "CreateVideo")
    save = next(k for k, n in wf.items() if n.get("class_type") == "SaveVideo")
    wf["chain_last"] = {"class_type": "ImageFromBatch", "inputs": {"image": [decode, 0], "batch_index": frames - 1, "length": 1}}
    wf["chain_save_last"] = {"class_type": "SaveImage", "inputs": {"images": ["chain_last", 0], "filename_prefix": f"{prefix}_last"}}
    if save_first:
        wf["chain_first"] = {"class_type": "ImageFromBatch", "inputs": {"image": [decode, 0], "batch_index": 0, "length": 1}}
        wf["chain_save_first"] = {"class_type": "SaveImage", "inputs": {"images": ["chain_first", 0], "filename_prefix": f"{prefix}_first"}}
    images = [decode, 0]
    if drop_first:
        wf["chain_trim"] = {"class_type": "ImageFromBatch", "inputs": {"image": images, "batch_index": 1, "length": frames - 1}}
        images = ["chain_trim", 0]
    wf["chain_scale"] = {"class_type": "ImageScale", "inputs": {
        "image": images, "upscale_method": "lanczos", "width": width, "height": height, "crop": "center"}}
    wf[video]["inputs"]["images"] = ["chain_scale", 0]
    wf[save]["inputs"]["filename_prefix"] = f"{prefix}_clip"
    return wf


def build_short_assembly(clips: list[str], seconds: float, voice: str | None = None, music: str | None = None,
                         music_db: int = -14, voice_delay: float = 0.5, prefix: str = "jarvis/short") -> dict:
    """ComfyUI workflow: clips (MP4 names in ComfyUI's input folder) joined in order, with one soundtrack of
    `seconds`: the music (lowered by music_db) and the voice-over (after voice_delay seconds), both optional.
    The clips are already encoded: joined without decoding their frames."""
    wf: dict = {"bed": {"class_type": "EmptyAudio", "inputs": {"duration": float(seconds), "sample_rate": 44100, "channels": 2}}}
    audio = ["bed", 0]
    if music:
        wf["music"] = {"class_type": "LoadAudio", "inputs": {"audio": music}}
        wf["music_level"] = {"class_type": "AudioAdjustVolume", "inputs": {"audio": ["music", 0], "volume": int(music_db)}}
        wf["mix_music"] = {"class_type": "AudioMerge", "inputs": {"audio1": audio, "audio2": ["music_level", 0], "merge_method": "add"}}
        audio = ["mix_music", 0]  # AudioMerge keeps audio1's length: the music is cut or padded to the video
    if voice:
        wf["voice"] = {"class_type": "LoadAudio", "inputs": {"audio": voice}}
        wf["voice_lead"] = {"class_type": "EmptyAudio", "inputs": {"duration": float(voice_delay), "sample_rate": 44100, "channels": 2}}
        wf["voice_late"] = {"class_type": "AudioConcat", "inputs": {"audio1": ["voice_lead", 0], "audio2": ["voice", 0], "direction": "after"}}
        wf["mix_voice"] = {"class_type": "AudioMerge", "inputs": {"audio1": audio, "audio2": ["voice_late", 0], "merge_method": "add"}}
        audio = ["mix_voice", 0]
    joined = {"codec": "auto", "complete_audio": audio}
    for i, name in enumerate(clips):
        wf[f"clip{i}"] = {"class_type": "LoadVideo", "inputs": {"file": name}}
        joined[f"videos.video{i}"] = [f"clip{i}", 0]
    wf["join"] = {"class_type": "ConcatenateVideo", "inputs": joined}
    wf["save"] = {"class_type": "SaveVideo", "inputs": {"video": ["join", 0], "filename_prefix": prefix, "format": "mp4"}}
    return wf


# ---------------------------------------------------------------- client


class ComfyUIClient:
    def __init__(self, base_url: str | None = None):
        s = get_settings()
        self.base_url = (base_url or s.comfyui_url).rstrip("/")
        self.timeout = s.comfyui_timeout
        self.poll_interval = s.comfyui_poll_interval
        self.client_id = str(uuid.uuid4())
        self.http = httpx.Client(base_url=self.base_url, timeout=60)

    def _request(self, method: str, path: str, **kw) -> httpx.Response:
        try:
            r = self.http.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise EngineError(f"ComfyUI unreachable at {self.base_url}: {e}") from e
        return r

    def has_node(self, class_type: str) -> bool:
        try:
            return bool(self._request("GET", f"/object_info/{class_type}").json())
        except (EngineError, ValueError):
            return False

    def health(self) -> bool:
        try:
            return self.http.get("/system_stats", timeout=3).status_code == 200
        except httpx.HTTPError:
            return False

    def system_stats(self) -> dict:
        r = self._request("GET", "/system_stats")
        r.raise_for_status()
        return r.json()

    def upload_image(self, data: bytes, filename: str) -> str:
        """Upload an input image; returns the name a LoadImage node takes."""
        r = self._request(
            "POST", "/upload/image",
            files={"image": (filename, data)}, data={"overwrite": "true", "type": "input"},
        )
        if r.status_code >= 400:
            raise EngineError(f"ComfyUI upload failed {r.status_code}: {r.text[:300]}")
        info = r.json()
        return f"{info['subfolder']}/{info['name']}" if info.get("subfolder") else info["name"]

    def queue_prompt(self, workflow: dict) -> str:
        r = self._request("POST", "/prompt", json={"prompt": workflow, "client_id": self.client_id})
        if r.status_code >= 400:
            raise EngineError(f"ComfyUI refused the workflow ({r.status_code}): {r.text[:1000]}")
        data = r.json()
        if data.get("node_errors"):
            raise EngineError(f"ComfyUI node errors: {json.dumps(data['node_errors'])[:1000]}")
        return data["prompt_id"]

    def wait(self, prompt_id: str, on_progress=None, is_cancelled=None) -> dict:
        """Poll /history until the prompt finishes; returns its history entry."""
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if is_cancelled and is_cancelled():
                self.cancel(prompt_id)
                raise EngineError("Cancelled")
            r = self._request("GET", f"/history/{prompt_id}")
            if r.status_code == 200:
                entry = r.json().get(prompt_id)
                if entry:
                    st = entry.get("status", {})
                    if st.get("status_str") == "error":
                        raise EngineError(f"ComfyUI execution error: {_error_message(st)}")
                    if st.get("completed", True) and entry.get("outputs") is not None:
                        return entry
            if on_progress:
                on_progress(self.queue_position(prompt_id))
            time.sleep(self.poll_interval)
        self.cancel(prompt_id)
        raise EngineError(f"ComfyUI timed out after {self.timeout:.0f}s")

    def queue_position(self, prompt_id: str) -> int | None:
        r = self._request("GET", "/queue")
        if r.status_code != 200:
            return None
        q = r.json()
        if any(item[1] == prompt_id for item in q.get("queue_running", [])):
            return 0
        pending = sorted(q.get("queue_pending", []), key=lambda item: item[0])
        for i, item in enumerate(pending, start=1):
            if item[1] == prompt_id:
                return i
        return None

    def cancel(self, prompt_id: str) -> None:
        try:
            self.http.post("/queue", json={"delete": [prompt_id]})
            if self.queue_position(prompt_id) == 0:
                self.http.post("/interrupt")
        except httpx.HTTPError:
            pass

    def output_files(self, history_entry: dict) -> list[dict]:
        files = []
        for node_id, out in (history_entry.get("outputs") or {}).items():
            for key in _MEDIA_KEYS:
                for item in out.get(key, []) or []:
                    if isinstance(item, dict) and item.get("filename") and item.get("type", "output") == "output":
                        files.append({"node": node_id, **item})
        return files

    def download(self, item: dict) -> bytes:
        r = self._request(
            "GET", "/view",
            params={"filename": item["filename"], "subfolder": item.get("subfolder", ""), "type": item.get("type", "output")},
        )
        if r.status_code >= 400:
            raise EngineError(f"ComfyUI download failed {r.status_code} for {item['filename']}")
        return r.content

    def run(self, workflow: dict, on_progress=None, is_cancelled=None) -> list[tuple[str, bytes]]:
        """Queue, wait, download: [(filename, bytes)]."""
        prompt_id = self.queue_prompt(workflow)
        entry = self.wait(prompt_id, on_progress=on_progress, is_cancelled=is_cancelled)
        files = self.output_files(entry)
        if not files:
            raise EngineError("ComfyUI finished without output files (does the workflow have a Save node?)")
        return [(f["filename"], self.download(f)) for f in files]


def _error_message(status: dict) -> str:
    for kind, data in status.get("messages", []):
        if kind == "execution_error":
            return f"{data.get('node_type')}: {data.get('exception_message', '').strip()}"
    return "unknown error"
