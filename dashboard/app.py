"""ASGI transport for the Starlight Voice surfaces.

`server.py` (stdlib `http.server`) cannot hold a WebSocket, so it can never carry
a streaming voice loop. This app is the replacement transport. It deliberately
does NOT redefine routes: the fail-closed allowlist and the redirect table are
imported from `server.py`, so there is exactly one place that decides what is
reachable on this origin.

Run:
    uvicorn dashboard.app:app --host 127.0.0.1 --port 8771

What it adds over server.py:
    GET  /ws/audio  -> WebSocket, JSON control frames + binary PCM16 audio frames

The socket is a meter, not a transcriber. It reports honest signal statistics
back to the orb and accepts frames; it does not claim to understand speech.
"""

from __future__ import annotations

import json
import os
import sys
from array import array
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

DASHBOARD_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DASHBOARD_DIR))

# Single source of truth for reachability: the stdlib server's own tables.
from server import REDIRECTS, STATIC, _system_status  # noqa: E402

# The turn engine composes the spine: STT -> mind -> gate -> TTS -> receipt.
# server.py has already put sidecar/src on sys.path, so the package imports clean.
from starlight_voice.session import TurnEngine  # noqa: E402

MAX_WS_FRAME_BYTES = 64 * 1024
MAX_WS_FRAMES = 60 * 60 * 30  # ~30 min at 60 frames/s, a hard stop not a policy
MAX_TURN_BYTES = 1024 * 1024  # ~10 s of canonical audio; longer is not an utterance

app = FastAPI(
    title="Starlight Voice transport",
    docs_url=None,  # no generated docs surface on a localhost operator origin
    redoc_url=None,
    openapi_url=None,
)


def _pcm16_levels(frame: bytes) -> dict[str, float]:
    """RMS and peak of a signed 16-bit little-endian mono frame, in 0..1."""
    if not frame or len(frame) % 2:
        return {"rms": 0.0, "peak": 0.0, "samples": 0.0}
    samples = array("h")
    samples.frombytes(frame)
    if sys.byteorder == "big":  # array('h') is native-endian; the wire contract is little
        samples.byteswap()
    count = len(samples)
    if count == 0:
        return {"rms": 0.0, "peak": 0.0, "samples": 0.0}
    peak = max(abs(min(samples)), abs(max(samples))) / 32768.0
    energy = sum(sample * sample for sample in samples) / count
    return {
        "rms": (energy**0.5) / 32768.0,
        "peak": peak,
        "samples": float(count),
    }


@app.get("/healthz")
def healthz() -> JSONResponse:
    return JSONResponse({"ok": True, "service": "starlight-voice-transport", "transport": "asgi"})


@app.get("/status")
def status() -> JSONResponse:
    return JSONResponse(_system_status())


@app.get("/api/status")
def api_status() -> JSONResponse:
    return JSONResponse(_system_status())


@app.get("/api/healthz")
def api_healthz() -> JSONResponse:
    return JSONResponse({"ok": True, "service": "starlight-voice-transport", "transport": "asgi"})


@app.post("/ratings")
@app.post("/api/ratings")
async def post_rating(payload: dict) -> JSONResponse:
    from datetime import datetime, timezone

    record = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "source": "starlight-voice-transport",
        "payload": payload,
    }
    target = DASHBOARD_DIR / "ratings.jsonl"
    try:
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as error:
        return JSONResponse({"ok": False, "error": f"write failed: {error}"}, status_code=500)
    return JSONResponse({"ok": True, "path": str(target)})


@app.websocket("/ws/audio")
async def ws_audio(websocket: WebSocket) -> None:
    """Meter socket for the voice surface.

    Client protocol:
        -> text  {"type":"hello","sample_rate":48000,"channels":1}
        -> text  {"type":"turn","transcript":"optional client-side transcript"}
        -> bytes PCM16LE mono frames (metered; while a turn is open, also collected)
        -> text  {"type":"turn-end","confirmed":false}
        -> text  {"type":"cancel"}                      barge-in
        -> text  {"type":"ping"}
    Server:
        <- text  {"type":"ready","sample_rate":48000}
        <- text  {"type":"turn-started"}                ack of the open turn
        <- text  {"type":"meter","frames":n,"rms":x,"peak":y,"samples":z}
        <- bytes  reply audio, canonical PCM16, 20 ms chunks
        <- text  {"type":"turn-result", ...metrics}     one per completed turn
        <- text  {"type":"error","reason":"..."}
    """
    await websocket.accept()
    sample_rate = 48_000
    frames = 0
    engine = TurnEngine()
    collecting = False
    turn_buffer = bytearray()
    turn_hint: str | None = None
    try:
        while frames < MAX_WS_FRAMES:
            message = await websocket.receive()
            kind = message.get("type")
            if kind == "websocket.disconnect":
                break

            text = message.get("text")
            if text is not None:
                try:
                    control = json.loads(text)
                except json.JSONDecodeError:
                    await websocket.send_text(json.dumps({"type": "error", "reason": "invalid json"}))
                    continue
                message_type = control.get("type")
                if message_type == "hello":
                    sample_rate = int(control.get("sample_rate", 48_000))
                    await websocket.send_text(
                        json.dumps({"type": "ready", "sample_rate": sample_rate})
                    )
                elif message_type == "ping":
                    await websocket.send_text(json.dumps({"type": "pong", "frames": frames}))
                elif message_type == "turn":
                    collecting = True
                    turn_buffer = bytearray()
                    turn_hint = control.get("transcript") or None
                    await websocket.send_text(
                        json.dumps({"type": "turn-started", "providers": {"stt": engine.stt.name, "tts": engine.tts.name}})
                    )
                elif message_type == "turn-end":
                    collecting = False
                    result = await engine.run_turn(
                        bytes(turn_buffer),
                        hint=control.get("transcript") or turn_hint,
                        confirmed=bool(control.get("confirmed", False)),
                    )
                    audio = result["audio"]
                    chunk = 48_000 * 20 // 1000 * 2  # 20 ms of canonical PCM16
                    for start in range(0, len(audio), chunk):
                        await websocket.send_bytes(audio[start : start + chunk])
                    await websocket.send_text(
                        json.dumps(
                            {
                                "type": "turn-result",
                                "outcome": result["outcome"],
                                "transcript": result["transcript"],
                                "reply": result["reply"],
                                "route": result["route"],
                                "metrics": result["metrics"],
                            }
                        )
                    )
                    turn_buffer = bytearray()
                elif message_type == "cancel":
                    await engine.cancel()
                    collecting = False
                    turn_buffer = bytearray()
                    await websocket.send_text(json.dumps({"type": "cancelled"}))
                continue

            chunk_data = message.get("bytes")
            if chunk_data is None:
                continue
            if len(chunk_data) > MAX_WS_FRAME_BYTES:
                await websocket.send_text(
                    json.dumps({"type": "error", "reason": "frame too large"})
                )
                break
            frames += 1
            if collecting:
                if len(turn_buffer) + len(chunk_data) > MAX_TURN_BYTES:
                    collecting = False
                    turn_buffer = bytearray()
                    await websocket.send_text(
                        json.dumps({"type": "error", "reason": "turn audio too long"})
                    )
                else:
                    turn_buffer.extend(chunk_data)
            levels = _pcm16_levels(chunk_data)
            await websocket.send_text(
                json.dumps(
                    {
                        "type": "meter",
                        "frames": frames,
                        "rms": round(levels["rms"], 5),
                        "peak": round(levels["peak"], 5),
                        "samples": int(levels["samples"]),
                    }
                )
            )
    except WebSocketDisconnect:
        return


@app.get("/{path:path}")
def serve(path: str) -> object:
    """Allowlisted static serving. Anything not in STATIC is a 404, same as server.py."""
    request = "/" + path if path else "/"
    redirect = REDIRECTS.get(request)
    if redirect is not None:
        return RedirectResponse(redirect, status_code=301)
    entry = STATIC.get(request)
    if entry is None:
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return FileResponse(entry[0], media_type=entry[1])


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("STARLIGHT_DASHBOARD_PORT", "8771"))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
