"""Smoke test for the ASGI transport, including the metering socket.

Run:  python dashboard/tests/probe_transport.py http://127.0.0.1:8771

Exits non-zero on the first failed expectation so it is usable as a gate.
No provider SDKs, no audio device: it synthesizes one PCM16 frame and asserts
the meter reports a level that matches the synthesized amplitude.
"""

from __future__ import annotations

import asyncio
import json
import math
import sys
import urllib.error
import urllib.request
from array import array

import websockets

EXPECTED = {
    "/": 200,
    "/voice/": 200,
    "/console": 200,
    "/status": 200,
    "/api/status": 200,
    "/healthz": 200,
}


def pcm16_tone(frequency: float = 1000.0, amplitude: float = 0.5, rate: int = 48_000, ms: int = 10) -> bytes:
    count = int(rate * ms / 1000)
    samples = array(
        "h",
        (max(-32768, min(32767, round(amplitude * 32767 * math.sin(2 * math.pi * frequency * n / rate)))) for n in range(count)),
    )
    return samples.tobytes()


def check_http(base: str) -> None:
    for path, want in EXPECTED.items():
        try:
            with urllib.request.urlopen(base + path, timeout=5) as response:
                got = response.status
        except urllib.error.HTTPError as error:
            got = error.code
        assert got == want, f"{path}: expected {want}, got {got}"
        print(f"  {path:16} {got}")


async def check_turn(base: str) -> None:
    """One full turn over the socket: open, speak, close, expect spoken audio back."""
    ws_url = base.replace("http://", "ws://").replace("https://", "wss://") + "/ws/audio"
    async with websockets.connect(ws_url) as socket:
        await socket.send(json.dumps({"type": "hello", "sample_rate": 48_000, "channels": 1}))
        assert json.loads(await socket.recv())["type"] == "ready"

        await socket.send(json.dumps({"type": "turn", "transcript": "hello"}))
        started = json.loads(await socket.recv())
        assert started["type"] == "turn-started", started
        assert started["providers"]["stt"] == "null-stt", "the engine must name its providers honestly"

        await socket.send(pcm16_tone())
        meter = json.loads(await socket.recv())
        assert meter["type"] == "meter", meter

        await socket.send(json.dumps({"type": "turn-end", "confirmed": False}))

        audio_bytes = 0
        chunks = 0
        result = None
        while True:
            message = await socket.recv()
            if isinstance(message, bytes):
                audio_bytes += len(message)
                chunks += 1
                continue
            result = json.loads(message)
            if result["type"] == "turn-result":
                break
            assert result["type"] == "meter", f"unexpected frame inside a turn: {result}"

        assert result["outcome"] == "completed", result
        assert result["transcript"] == "hello", result
        assert audio_bytes > 0 and audio_bytes % 2 == 0, "reply audio must be whole PCM16 samples"
        assert chunks > 1, "reply audio must be streamed in 20 ms chunks, not one blob"
        stages = result["metrics"]["stages_ms"]
        assert "mind_ms" in stages and "total_ms" in stages, stages
        print(f"  turn             -> {result['outcome']} in {stages['total_ms']} ms, {chunks} audio chunks, reply: {result['reply'][:48]!r}")


async def check_socket(base: str) -> None:
    ws_url = base.replace("http://", "ws://").replace("https://", "wss://") + "/ws/audio"
    async with websockets.connect(ws_url) as socket:
        await socket.send(json.dumps({"type": "hello", "sample_rate": 48_000, "channels": 1}))
        ready = json.loads(await socket.recv())
        assert ready["type"] == "ready", ready
        print(f"  hello            -> {ready}")

        await socket.send(pcm16_tone())
        meter = json.loads(await socket.recv())
        assert meter["type"] == "meter", meter
        assert 0.30 < meter["rms"] < 0.40, f"rms {meter['rms']} not near 0.5/sqrt(2)=0.354"
        assert 0.49 < meter["peak"] < 0.51, f"peak {meter['peak']} not near 0.5"
        assert meter["frames"] == 1, meter
        print(f"  audio 10ms tone  -> rms={meter['rms']} peak={meter['peak']} frames={meter['frames']}")

        await socket.send(json.dumps({"type": "ping"}))
        pong = json.loads(await socket.recv())
        assert pong["type"] == "pong", pong
        print(f"  ping             -> {pong}")


def main() -> int:
    base = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8771").rstrip("/")
    print(f"HTTP {base}")
    check_http(base)
    print(f"WS   {base}/ws/audio")
    asyncio.run(check_socket(base))
    asyncio.run(check_turn(base))
    print("PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
