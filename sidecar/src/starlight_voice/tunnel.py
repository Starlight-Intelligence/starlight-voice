"""The local half of the tunnel seam: where a cloud agent gets hands.

`docs/MULTI-LANE-VOICE.md` draws the seam: the cloud Jarvis talks, but it can
only act through an outbound connection the local machine owns. In production a
cloudflared tunnel terminates TLS on a public hostname and forwards to this
gateway on loopback. Nothing here knows about Cloudflare; it is a deliberately
small, fail-closed HTTP surface:

    POST /turn    {text, confirmed}   -> one engine turn, one receipt
    GET  /status                       -> providers + last receipt
    GET  /healthz                     -> liveness (no auth, no data)

Refusal rules, all fail-closed:

- No `STARLIGHT_VOICE_TUNNEL_TOKEN` in the environment means the gateway
  refuses every request. A tunnel that was never configured cannot act.
- Wrong token: 401. Unknown path: 404. Oversize body: 413. Over the
  per-minute rate: 429. Nothing is interpreted leniently.
- The spine's approval gate still applies: a cloud request for a browser or
  CLI-agent action without confirmed=true gets the same `blocked` reply a local
  one would.
- Every accepted request is a turn, and every turn writes a receipt to the
  operator root. A tunneled action is not a different class of event.

Run:  python -m starlight_voice.tunnel   (or let the tray own the process)
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .session import ReceiptWriter, TurnEngine

MAX_BODY_BYTES = 16 * 1024
RATE_WINDOW_SECONDS = 60.0


class TunnelRefused(Exception):
    """Raised with the HTTP status the refusal should carry."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


class RateLimiter:
    """A per-gateway sliding window. Not a lock, a budget."""

    def __init__(self, per_minute: int) -> None:
        self.per_minute = max(1, per_minute)
        self._hits: deque[float] = deque()

    def allow(self, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        while self._hits and moment - self._hits[0] > RATE_WINDOW_SECONDS:
            self._hits.popleft()
        if len(self._hits) >= self.per_minute:
            return False
        self._hits.append(moment)
        return True


class TunnelGateway:
    def __init__(
        self,
        *,
        token: str | None = None,
        engine: TurnEngine | None = None,
        per_minute: int = 20,
        host: str = "127.0.0.1",
        port: int = 8_790,
    ) -> None:
        self.token = token if token is not None else os.environ.get("STARLIGHT_VOICE_TUNNEL_TOKEN", "")
        self.engine = engine or TurnEngine()
        self.rate = RateLimiter(per_minute)
        self.host = host
        self.port = port
        self.server: ThreadingHTTPServer | None = None

    # ---- request handling ---------------------------------------------------
    def handle_turn(self, body: bytes, auth_header: str | None) -> dict[str, object]:
        self._authorize(auth_header)
        if len(body) > MAX_BODY_BYTES:
            raise TunnelRefused(413, "payload too large")
        try:
            request = json.loads(body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise TunnelRefused(400, "invalid json") from None
        if not isinstance(request, dict):
            raise TunnelRefused(400, "body must be an object")

        text = request.get("text")
        if not isinstance(text, str) or not text.strip():
            raise TunnelRefused(400, "text is required")
        confirmed = bool(request.get("confirmed", False))

        if not self.rate.allow():
            raise TunnelRefused(429, "rate limit; the operator is not a firehose")

        result = asyncio.run(self.engine.run_turn(b"", hint=text, confirmed=confirmed))
        return {
            "outcome": result["outcome"],
            "reply": result["reply"],
            "route": result["route"],
            "providers": result["metrics"]["providers"],
            "stages_ms": result["metrics"]["stages_ms"],
        }

    def handle_status(self, auth_header: str | None) -> dict[str, object]:
        self._authorize(auth_header)
        records: list[dict[str, object]] = []
        root = ReceiptWriter.default().root
        for path in sorted(root.glob("sessions-*.jsonl"), reverse=True):
            lines = path.read_text(encoding="utf-8").splitlines()
            for line in reversed(lines):
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
                if len(records) >= 1:
                    break
            if records:
                break
        return {
            "providers": {"stt": self.engine.stt.name, "tts": self.engine.tts.name},
            "last_receipt": records[0] if records else None,
        }

    def _authorize(self, auth_header: str | None) -> None:
        if not self.token:
            raise TunnelRefused(503, "tunnel not configured; refusing everything")
        expected = f"Bearer {self.token}"
        if not auth_header or auth_header != expected:
            raise TunnelRefused(401, "bad token")

    # ---- lifecycle ----------------------------------------------------------
    def serve_forever(self) -> None:
        if not self.token:
            raise RuntimeError("STARLIGHT_VOICE_TUNNEL_TOKEN is not set; the gateway refuses to start")
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def end_headers(self) -> None:
                self.send_header("X-Content-Type-Options", "nosniff")
                super().end_headers()

            def _reply(self, status: int, payload: dict[str, object]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path == "/healthz":
                    self._reply(200, {"ok": True, "service": "starlight-voice-tunnel"})
                    return
                if path == "/status":
                    try:
                        self._reply(200, gateway.handle_status(self.headers.get("Authorization")))
                    except TunnelRefused as refused:
                        self._reply(refused.status, {"ok": False, "error": refused.reason})
                    return
                self._reply(404, {"ok": False, "error": "not found"})

            def do_POST(self) -> None:
                if self.path.split("?", 1)[0] != "/turn":
                    self._reply(404, {"ok": False, "error": "not found"})
                    return
                length = int(self.headers.get("content-length", "0") or 0)
                body = self.rfile.read(length) if length > 0 else b""
                try:
                    self._reply(200, gateway.handle_turn(body, self.headers.get("Authorization")))
                except TunnelRefused as refused:
                    self._reply(refused.status, {"ok": False, "error": refused.reason})

        self.server = ThreadingHTTPServer((self.host, self.port), Handler)
        self.server.serve_forever()

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server = None


def main() -> None:
    gateway = TunnelGateway()
    print(f"starlight-voice tunnel on http://{gateway.host}:{gateway.port} (token from STARLIGHT_VOICE_TUNNEL_TOKEN)")
    gateway.serve_forever()


if __name__ == "__main__":
    main()
