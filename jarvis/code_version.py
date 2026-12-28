"""The code version a worker runs: a hash of what changes its behaviour. Standard library only:
the fleet agent (fleet/jarvis_node.py) loads this file directly, without the jarvis package.

The hub publishes its version; a node runs workers only from a snapshot of the same version, so
an update of the hub never leaves a server running old code against the new database.
"""

import hashlib
from pathlib import Path

# The code workers run: the package and the workflow templates (built-in, and the user's folder:
# workflows/ in a clone, mounted elsewhere in the API container). Dependencies are not part of it:
# a changed lock rebuilds the workers' images (image_version) without being a code change.


def files(root: str | Path, workflows_dir: str | Path | None = None) -> list[tuple[str, Path]]:
    """[(name hashed, path)]: the same names on every machine."""
    root = Path(root)
    found = [(p.relative_to(root).as_posix(), p) for p in root.glob("jarvis/**/*.py") if "__pycache__" not in p.parts]
    found += [(p.relative_to(root).as_posix(), p) for p in root.glob("jarvis/workflows/*.json")]
    user = Path(workflows_dir) if workflows_dir else root / "workflows"
    found += [(f"workflows/{p.name}", p) for p in user.glob("*.json")] if user.is_dir() else []
    return sorted(found)


def code_version(root: str | Path, workflows_dir: str | Path | None = None) -> str:
    """16 hex characters, the same on every machine for the same code (names + contents)."""
    digest = hashlib.sha256()
    for name, path in files(root, workflows_dir):
        digest.update(name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()[:16]


def image_version(root: str | Path, target: str) -> str:
    """What a worker image depends on (Dockerfile + the locks of its target): 12 hex characters."""
    root = Path(root)
    digest = hashlib.sha256(target.encode())
    locks = {"audio": ("requirements/audio.lock",), "clone": ("requirements/clone.lock",),
             "studio": ("requirements/studio.lock",)}.get(target, ())
    for name in ("Dockerfile", "requirements/api.lock") + locks:
        path = root / name
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]
