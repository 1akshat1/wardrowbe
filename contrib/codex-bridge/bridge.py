"""Image render endpoint backed by the local `codex exec` CLI and its image generation tool.

Personal-use bridge: lets Wardrowbe turn a garment photo into a clean product image using
the ChatGPT subscription that Codex CLI is logged in with on this machine. Standard
library only, so it runs anywhere Python 3.10+ and the `codex` CLI are installed.

POST /v1/render  {"image": "<data URL or base64 JPEG/PNG>", "prompt": "<instructions>"}
  200 -> image/png bytes
  4xx/5xx -> {"error": {"message": ..., "type": ...}}
  429 type "usage_limit" when the subscription quota is used up (message says when it resets)
GET  /health     -> {"status": "ok"}

Each request runs `codex exec` in a fresh temp directory with the photo attached and the
prompt on stdin, then returns the PNG the image generation tool wrote under
~/.codex/generated_images. Requests are serialised (one codex process at a time).

Configuration (environment variables):
  BRIDGE_HOST     bind address (default 127.0.0.1)
  BRIDGE_PORT     port (default 8766)
  BRIDGE_TOKEN    if set, require `Authorization: Bearer <token>`
  BRIDGE_TIMEOUT  seconds per codex call (default 300)
  CODEX_BIN       path to the codex CLI (default: `codex` on PATH)
  CODEX_HOME      Codex state dir (default ~/.codex); generated images are read from it
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger("codex-bridge")

DATA_URL = re.compile(r"^data:(?P<mime>image/[\w.+-]+);base64,(?P<data>.+)$", re.DOTALL)
EXTENSIONS = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
MAX_BODY_BYTES = 30 * 1024 * 1024
USAGE_LIMIT = re.compile(r"(hit your usage limit[^\n]*)", re.IGNORECASE)

TOOL_PREAMBLE = (
    "Use your image generation tool exactly once to create the image described below from the "
    "attached photo. Do not run shell commands or edit files. When the image is generated, "
    "reply with the single word: done.\n\n"
)


class BridgeError(Exception):
    def __init__(self, status: int, message: str, kind: str = "invalid_request_error"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.kind = kind


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 8766
    token: str | None = None
    timeout: float = 300.0
    codex_bin: str = "codex"
    codex_home: Path = Path.home() / ".codex"

    @classmethod
    def from_env(cls) -> Config:
        env = os.environ
        return cls(
            host=env.get("BRIDGE_HOST", "127.0.0.1"),
            port=int(env.get("BRIDGE_PORT", "8766")),
            token=env.get("BRIDGE_TOKEN") or None,
            timeout=float(env.get("BRIDGE_TIMEOUT", "300")),
            codex_bin=env.get("CODEX_BIN", "codex"),
            codex_home=Path(env.get("CODEX_HOME") or Path.home() / ".codex"),
        )


def decode_image(value: str) -> tuple[bytes, str]:
    """Return (bytes, extension) for a data URL or bare base64 string."""
    if not isinstance(value, str) or not value:
        raise BridgeError(400, "`image` must be a non-empty data URL or base64 string")
    match = DATA_URL.match(value.strip())
    mime, data = (match["mime"], match["data"]) if match else ("image/jpeg", value)
    ext = EXTENSIONS.get(mime.lower())
    if ext is None:
        raise BridgeError(400, f"unsupported image type {mime}")
    try:
        raw = base64.b64decode(data, validate=False)
    except (binascii.Error, ValueError) as e:
        raise BridgeError(400, f"image is not valid base64: {e}") from e
    if not raw:
        raise BridgeError(400, "image is empty")
    return raw, ext


def build_command(cfg: Config, image_path: Path) -> list[str]:
    # The prompt goes on stdin: `-i` takes several values and would swallow a positional prompt.
    return [
        cfg.codex_bin,
        "exec",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--image",
        str(image_path),
    ]


def run_subprocess(cmd: list[str], prompt: str, cwd: Path, timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=cwd, timeout=timeout)


Runner = Callable[[list[str], str, Path, float], subprocess.CompletedProcess]


def newest_image_since(images_dir: Path, since: float) -> Path | None:
    if not images_dir.is_dir():
        return None
    found = [p for p in images_dir.rglob("*.png") if p.stat().st_mtime >= since]
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


def failure_from_output(proc: subprocess.CompletedProcess) -> BridgeError:
    text = f"{proc.stdout}\n{proc.stderr}"
    limit = USAGE_LIMIT.search(text)
    if limit:
        return BridgeError(429, limit.group(1).strip(), "usage_limit")
    tail = " ".join(line.strip() for line in text.strip().splitlines()[-3:])[:400]
    return BridgeError(502, f"codex produced no image (exit {proc.returncode}): {tail}", "upstream_error")


class Bridge:
    def __init__(self, cfg: Config, runner: Runner = run_subprocess):
        self.cfg = cfg
        self.runner = runner
        # One codex process at a time: concurrent runs would also make "newest PNG" ambiguous.
        self.lock = threading.Lock()

    def render(self, body: dict) -> bytes:
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise BridgeError(400, "`prompt` must be a non-empty string")
        raw, ext = decode_image(body.get("image"))

        with self.lock, tempfile.TemporaryDirectory(prefix="codex-bridge-") as tmp:
            workdir = Path(tmp)
            image_path = workdir / f"input{ext}"
            image_path.write_bytes(raw)
            started = time.time() - 1
            try:
                proc = self.runner(
                    build_command(self.cfg, image_path), TOOL_PREAMBLE + prompt, workdir, self.cfg.timeout
                )
            except subprocess.TimeoutExpired as e:
                raise BridgeError(504, f"codex timed out after {self.cfg.timeout:.0f}s", "timeout") from e
            except FileNotFoundError as e:
                raise BridgeError(500, f"codex CLI not found: {self.cfg.codex_bin}", "server_error") from e

            output = newest_image_since(self.cfg.codex_home / "generated_images", started)
            if output is None:
                raise failure_from_output(proc)
            data = output.read_bytes()
            log.info("rendered %d bytes in %.1fs", len(data), time.time() - started)
            return data


def make_handler(bridge: Bridge) -> type[BaseHTTPRequestHandler]:
    cfg = bridge.cfg

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log.debug("%s - " + fmt, self.address_string(), *args)

        def _json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, err: BridgeError) -> None:
            self._json(err.status, {"error": {"message": err.message, "type": err.kind}})

        def _authorized(self) -> bool:
            if not cfg.token:
                return True
            return self.headers.get("Authorization", "") == f"Bearer {cfg.token}"

        def do_GET(self):
            if self.path.rstrip("/") == "/health":
                self._json(200, {"status": "ok"})
            else:
                self._error(BridgeError(404, "not found"))

        def do_POST(self):
            if self.path.rstrip("/") != "/v1/render":
                return self._error(BridgeError(404, "not found"))
            if not self._authorized():
                return self._error(BridgeError(401, "invalid bearer token", "authentication_error"))
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0 or length > MAX_BODY_BYTES:
                    raise BridgeError(413 if length > 0 else 400, "missing or oversized body")
                try:
                    body = json.loads(self.rfile.read(length))
                except json.JSONDecodeError as e:
                    raise BridgeError(400, f"body is not JSON: {e}") from e
                if not isinstance(body, dict):
                    raise BridgeError(400, "body must be a JSON object")
                png = bridge.render(body)
            except BridgeError as err:
                log.warning("render failed: %s %s", err.status, err.message)
                return self._error(err)
            except Exception as e:  # noqa: BLE001 - always answer the client
                log.exception("render crashed")
                return self._error(BridgeError(500, str(e), "server_error"))
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png)))
            self.end_headers()
            self.wfile.write(png)

    return Handler


def serve(cfg: Config | None = None) -> None:
    cfg = cfg or Config.from_env()
    server = ThreadingHTTPServer((cfg.host, cfg.port), make_handler(Bridge(cfg)))
    log.info("codex-bridge on http://%s:%d", cfg.host, cfg.port)
    server.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    serve()
