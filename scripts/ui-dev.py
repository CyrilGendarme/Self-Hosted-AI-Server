#!/usr/bin/env python3
"""The test UI of this clone (jarvis/static), in front of a JARVIS server: a remote one through an
SSH tunnel (its API listens on its 127.0.0.1 only), or any URL. Edits to jarvis/static show on a
reload, without deploying. Standard library only; Linux, macOS and Windows (OpenSSH client).

    python scripts/ui-dev.py --ssh user@server --ssh-key ~/.ssh/key
    python scripts/ui-dev.py --api http://127.0.0.1:18000          # a server reachable as is
    python scripts/ui-dev.py      # JARVIS_UI_SSH, JARVIS_UI_SSH_KEY, JARVIS_UI_API of .env (gitignored)

Then http://127.0.0.1:28000/ui/ opens in the browser (--no-browser: not). Ctrl+C stops it and
closes the tunnel. VS Code: the launch configuration "Test UI on the fleet server" (.vscode).
"""

import argparse
import http.server
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "jarvis" / "static"
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png"}
HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
       "proxy-authorization", "proxy-authenticate", "host", "content-length"}
# Job files come back as <the server's JARVIS_PUBLIC_BASE_URL>/api/v1/files/...: made relative, so
# the browser fetches them through this proxy (and not from a JARVIS of this machine)
FILE_URL = re.compile(rb'https?://[^"/\s]+(/api/v1/files/)')


def env_file() -> dict:
    """KEY=value lines of this clone's .env (where the server's login stays out of git)."""
    path = STATIC.parent.parent / ".env"
    found = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                found[key.strip()] = value.strip().strip('"').strip("'")
    return found


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(port: int, process: subprocess.Popen, timeout: float = 30) -> None:
    end = time.time() + timeout
    while time.time() < end:
        if process.poll() is not None:
            sys.exit(f"The SSH tunnel stopped (exit code {process.returncode}): see the ssh error above")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        except OSError:
            time.sleep(0.3)
    process.terminate()
    sys.exit("The SSH tunnel did not open within 30 s")


def handler(api: str):
    class Proxy(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            sys.stderr.write(f"{self.command} {self.path} -> {args[1] if len(args) > 1 else ''}\n")

        def static(self) -> None:
            name = self.path.split("?", 1)[0][len("/ui/"):] or "index.html"
            path = (STATIC / name).resolve()
            if STATIC not in path.parents or not path.is_file():
                return self.reply(404, b"Not found", "text/plain")
            self.reply(200, path.read_bytes(), TYPES.get(path.suffix, "application/octet-stream"),
                       {"Cache-Control": "no-store"})

        def reply(self, code: int, body: bytes, ctype: str, headers: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def forward(self) -> None:
            if self.path in ("/", "/ui"):
                self.send_response(302)
                self.send_header("Location", "/ui/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path.startswith("/ui/"):
                return self.static()
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            request = urllib.request.Request(api + self.path, data=body, method=self.command)
            for k, v in self.headers.items():
                if k.lower() not in HOP:
                    request.add_header(k, v)
            try:
                response = urllib.request.urlopen(request, timeout=600)
            except urllib.error.HTTPError as e:
                response = e
            except OSError as e:
                return self.reply(502, f"JARVIS server unreachable: {e}".encode(), "text/plain")
            data = response.read()
            ctype = response.headers.get("Content-Type", "application/octet-stream")
            if "json" in ctype:
                data = FILE_URL.sub(rb"\1", data)
            self.send_response(response.status)
            for k, v in response.headers.items():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = forward

    return Proxy


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ssh", help="user@host of the server, reached over SSH (its API on its 127.0.0.1)")
    parser.add_argument("--ssh-key", help="the SSH key for --ssh (default: ssh's own choice)")
    parser.add_argument("--ssh-port", type=int, default=22)
    parser.add_argument("--remote-port", type=int, default=18000, help="the API port on the server (18000)")
    parser.add_argument("--api", help="instead of --ssh: the API's URL, reachable from here")
    parser.add_argument("--port", type=int, default=28000, help="this UI's port on 127.0.0.1 (28000)")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not args.ssh and not args.api:
        env = {**env_file(), **os.environ}
        args.ssh, args.api = env.get("JARVIS_UI_SSH") or None, env.get("JARVIS_UI_API") or None
        args.ssh_key = args.ssh_key or env.get("JARVIS_UI_SSH_KEY") or None
    if bool(args.ssh) == bool(args.api):
        parser.error("give --ssh user@host or --api URL (or JARVIS_UI_SSH / JARVIS_UI_API in .env)")

    tunnel = None
    if args.ssh:
        if not shutil.which("ssh"):
            sys.exit("ssh not found (Windows: Settings > Optional features > OpenSSH Client)")
        local = free_port()
        cmd = ["ssh", "-N", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30",
               "-p", str(args.ssh_port), "-L", f"127.0.0.1:{local}:127.0.0.1:{args.remote_port}"]
        if args.ssh_key:
            cmd += ["-i", os.path.expanduser(args.ssh_key), "-o", "IdentitiesOnly=yes"]
        tunnel = subprocess.Popen(cmd + [args.ssh])
        wait_port(local, tunnel)
        api = f"http://127.0.0.1:{local}"
        print(f"Tunnel to {args.ssh}: its API on 127.0.0.1:{args.remote_port}")
    else:
        api = args.api.rstrip("/")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), handler(api))
    url = f"http://127.0.0.1:{args.port}/ui/"
    print(f"Test UI: {url}  (API: {args.ssh or api}; Ctrl+C stops)")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if tunnel:
            tunnel.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main())
