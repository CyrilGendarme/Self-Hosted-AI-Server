#!/usr/bin/env python3
"""Builds the JARVIS fleet node app: the window, its agent and its first-run setup, in one program that
needs no Python on the machine (PyInstaller). .github/workflows/node-app.yml runs it on Windows and Linux.

  pip install pyinstaller==6.22.3
  python packaging/build_node_app.py --version 0.1.0             dist/JARVIS-Fleet-Node/ (a folder)
  python packaging/build_node_app.py --version 0.1.0 --onefile   dist/onefile/JARVIS-Fleet-Node[.exe] (one file)
  python packaging/build_node_app.py --version 0.1.0 --deb       the folder, then
                                                                 dist/installers/jarvis-fleet-node_0.1.0_amd64.deb
The Windows installer is made from the folder by Inno Setup: packaging/windows/jarvis-fleet-node.iss.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "JARVIS-Fleet-Node"
DEB_NAME = "jarvis-fleet-node"


def pyinstaller(version: str, onefile: bool) -> Path:
    import PyInstaller.__main__

    build = ROOT / "build" / "node-app"
    build.mkdir(parents=True, exist_ok=True)
    version_file = build / "app_version.txt"
    version_file.write_text(version + "\n")
    fleet = ROOT / "fleet"
    dist = ROOT / "dist" / ("onefile" if onefile else "")
    args = [str(ROOT / "packaging" / "node_app.py"), "--name", NAME, "--noconfirm", "--clean", "--windowed",
            "--paths", str(fleet),
            "--add-data", f"{fleet / 'jarvis_node.py'}{os.pathsep}.",
            "--add-data", f"{fleet / 'studio_models.py'}{os.pathsep}.",
            "--add-data", f"{version_file}{os.pathsep}.",
            "--distpath", str(dist), "--workpath", str(build / "work"), "--specpath", str(build)]
    if onefile:
        args.append("--onefile")
    PyInstaller.__main__.run(args)
    out = dist / (NAME + (".exe" if os.name == "nt" else "") if onefile else NAME)
    if not out.exists():
        sys.exit(f"PyInstaller made no {out}")
    return out


def deb(version: str, folder: Path) -> Path:
    """A Debian/Ubuntu package: the app in /opt, a command and a menu entry; apt brings what the setup uses."""
    deb_version = re.sub(r"[^0-9A-Za-z.+~]", "~", version)
    root = ROOT / "build" / "node-app" / "deb"
    shutil.rmtree(root, ignore_errors=True)
    app = root / "opt" / DEB_NAME
    shutil.copytree(folder, app)
    (root / "usr" / "bin").mkdir(parents=True)
    (root / "usr" / "bin" / DEB_NAME).symlink_to(f"/opt/{DEB_NAME}/{NAME}")
    apps = root / "usr" / "share" / "applications"
    apps.mkdir(parents=True)
    (apps / f"{DEB_NAME}.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=JARVIS fleet node\n"
        "Comment=Connect this AI server to the JARVIS hub, manage its models and capabilities\n"
        f"Exec=/opt/{DEB_NAME}/{NAME}\nIcon=network-server\nTerminal=false\nCategories=Utility;Network;\n")
    for path in [root, *root.rglob("*")]:  # no group or world write, whatever the umask of the build
        if not path.is_symlink():
            path.chmod(path.stat().st_mode & ~0o022)
    (root / "DEBIAN").mkdir(mode=0o755)
    size_kb = sum(p.stat().st_size for p in root.rglob("*") if p.is_file() and not p.is_symlink()) // 1024
    (root / "DEBIAN" / "control").write_text(
        f"Package: {DEB_NAME}\nVersion: {deb_version}\nSection: utils\nPriority: optional\nArchitecture: amd64\n"
        "Maintainer: JARVIS <noreply@users.noreply.github.com>\n"
        "Depends: git, openssh-client, curl, python3 (>= 3.10), python3-venv\n"
        f"Installed-Size: {size_kb}\n"
        "Homepage: https://github.com/CyrilGendarme/Self-Hosted-AI-Server\n"
        "Description: JARVIS fleet node\n"
        " A desktop window that sets this machine up as an AI server of a JARVIS hub (with a join code),\n"
        " then manages what it offers: chat models, images and video, voices, speech to text.\n")
    out = ROOT / "dist" / "installers" / f"{DEB_NAME}_{deb_version}_amd64.deb"
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(root), str(out)], check=True)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", required=True, help="e.g. 0.1.0 (the tag node-v0.1.0 without node-v)")
    parser.add_argument("--onefile", action="store_true", help="one program file instead of a folder")
    parser.add_argument("--deb", action="store_true", help="also a .deb of the folder (Linux)")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9][0-9A-Za-z.+~-]*", args.version):
        parser.error(f"--version: {args.version!r}")
    out = pyinstaller(args.version, args.onefile)
    print(f"built {out}")
    if args.deb:
        if args.onefile:
            parser.error("--deb packs the folder build: without --onefile")
        print(f"built {deb(args.version, out)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
