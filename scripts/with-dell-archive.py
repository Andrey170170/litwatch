#!/usr/bin/env python3
"""Run a dev command with temporary read-only access to Dell's archive over SSH."""

import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

TOKEN = secrets.token_urlsafe()

# Only the path crosses stdin. The credential stays on Dell, out of argv and the child environment.
READ = """
import http.client, sys
from pathlib import Path

token = Path('/srv/arxiv-work/catalog/api-token').read_text().strip()
archive = http.client.HTTPConnection('127.0.0.1', 8787, timeout=20)
archive.request('GET', sys.stdin.read(), headers={'Authorization': 'Bearer ' + token})
response = archive.getresponse()
print(response.status, flush=True)
sys.stdout.buffer.write(response.read())
"""
SSH = [
    "ssh",
    "-T",
    "-oBatchMode=yes",
    "-oStrictHostKeyChecking=yes",
    "-oConnectTimeout=5",
    "homelab_dell",
    shlex.join(["python3", "-c", READ]),
]


class Reader(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass  # A search query can be private.

    def do_GET(self) -> None:
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self.send_error(401)
        # Metadata only. Historical arXiv IDs have an encoded slash.
        route = unquote(self.path.partition("?")[0])
        if route not in ("/v1/papers", "/v1/search", "/v1/search/status") and not re.fullmatch(
            r"/v1/papers/(?:[0-9]{4}\.[0-9]{4,5}|[a-zA-Z.-]+/[0-9]{7})", route
        ):
            return self.send_error(403)
        try:
            result = subprocess.run(
                SSH, input=self.path.encode("ascii"), stdout=subprocess.PIPE, check=True, timeout=25
            )
            code, separator, body = result.stdout.partition(b"\n")
            if not separator or not code.isdigit() or len(code) != 3:
                raise ValueError("missing HTTP status")
        except (OSError, ValueError, subprocess.SubprocessError):
            return self.send_error(502, "Dell archive unavailable")
        self.send_response(int(code))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def run_command(env: dict[str, str]) -> int:
    # A caller may stop just the wrapper PID. Keep the proxy alive until the command
    # has shut down, and deliver terminal signals only once to the command's group.
    child: subprocess.Popen[bytes] | None = None
    pending = None

    def forward(sig: int, _frame: object) -> None:
        nonlocal pending
        if child is None:
            pending = sig
        elif child.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, sig)

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, forward)
    child = subprocess.Popen(sys.argv[1:], env=env, start_new_session=True)
    if pending is not None:
        forward(pending, None)
    code = child.wait()
    return code if code >= 0 else 128 - code


def main() -> int:
    if len(sys.argv) < 2:
        sys.exit("usage: scripts/with-dell-archive.py COMMAND [ARG ...]")
    with ThreadingHTTPServer(("127.0.0.1", 0), Reader) as server:
        env = dict(os.environ)
        env.pop("LITWATCH_ARCHIVE_TOKEN_FILE", None)
        env["LITWATCH_ARCHIVE_TOKEN"] = TOKEN
        env["LITWATCH_ARCHIVE_URL"] = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            return run_command(env)
        finally:
            server.shutdown()


if __name__ == "__main__":
    sys.exit(main())
