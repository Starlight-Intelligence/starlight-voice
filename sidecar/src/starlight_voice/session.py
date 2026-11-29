"""The turn engine: the spine every other layer plugs into.

Before this module, the layers were honest but disconnected: an activation
detector with no mic, a text pipeline with no audio, a metering socket with no
turn. This file composes them into one contract:

    PCM16 in -> STT -> mind (AgentPipeline: classify + route + respond)
              -> approval gate -> TTS -> PCM16 out -> receipt

Design rules, each one borrowed from a measured failure somewhere else:

1. Providers are protocols with null implementations, so the whole engine runs
   and is testable with no keys, no network and no microphone. The null engines
   are labelled in every receipt; they never pretend to be a real provider.
2. Every turn emits exactly one receipt with per-stage timings and a terminal
   outcome (completed | no_output | blocked | aborted | error). A turn that
   cannot be accounted for did not happen. This mirrors the Cloudflare
   `VoiceTurnMetrics` shape so a hosted lane can be compared like for like.
3. Receipts go to the operator root under the user profile, never into a
   checkout. Runtime data belongs in runtime state (ops-guard doctrine).
4. Browser and CLI-agent responses are blocked at the spine unless the turn was
   confirmed, because the repo contract says browser execution requires explicit
   user intent. The gate lives here, in the engine, not in a prompt.
"""

from __future__ import annotations

import asyncio
import json
import math
import struct
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

from .audio_contract import CANONICAL_AUDIO
from .pipeline import AgentPipeline

OUTCOMES = ("completed", "no_output", "blocked", "aborted", "error")

# Response types from AgentPipeline that act on the world outside this process.
GATED_RESPONSE_TYPES = frozenset({"browser", "handoff"})

BLOCKED_REPLY = "That needs your confirmation before I run it."


class SttEngine(Protocol):
    """Speech to text. `hint` is a client-provided transcript when one exists."""

    name: str

    async def transcribe(self, pcm16: bytes, hint: str | None) -> str: ...


class TtsEngine(Protocol):
    """Text to canonical PCM16."""

    name: str

    async def speak(self, text: str) -> bytes: ...


class NullStt:
    """Offline stand-in. It returns the provided transcript hint, or nothing.

    It does not fake a transcription of audio it cannot understand: with no
    hint it returns the empty string, which the engine reports as `no_output`.
    """

    name = "null-stt"

    async def transcribe(self, pcm16: bytes, hint: str | None) -> str:
        return (hint or "").strip()


class NullTts:
    """Offline stand-in. A deterministic chime whose length follows the reply.

    Labelled `null-tts` in every receipt. Any real engine (ElevenLabs, Cartesia,
    xAI, Cloudflare) replaces this without touching the engine.
    """

    name = "null-tts"

    async def speak(self, text: str) -> bytes:
        words = max(1, len(text.split()))
        duration = min(1.2, 0.18 + 0.05 * words)
        rate = CANONICAL_AUDIO.sample_rate
        total = int(duration * rate)
        samples: list[int] = []
        for index in range(total):
            t = index / rate
            vibrato = 1.0 + 0.02 * math.sin(2 * math.pi * 5.5 * t)
            tone = 0.28 * math.sin(2 * math.pi * 220.0 * vibrato * t)
            fade = min(1.0, t / 0.02, (duration - t) / 0.05)
            samples.append(max(-32768, min(32767, round(tone * fade * 32767))))
        return struct.pack(f"<{len(samples)}h", *samples)


class ReceiptWriter:
    """Append-only JSONL turn receipts in the operator root, pruned by age."""

    def __init__(self, root: Path, *, keep_days: int = 30) -> None:
        self.root = Path(root)
        self.keep_days = keep_days

    @classmethod
    def default(cls) -> "ReceiptWriter":
        override = os_env_root()  # separate function so tests can monkeypatch the root
        return cls(Path(override) if override else Path.home() / ".starlight" / "voice" / "sessions")

    def path_for(self, moment: datetime) -> Path:
        return self.root / f"sessions-{moment:%Y-%m-%d}.jsonl"

    def write(self, receipt: dict[str, object]) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.path_for(datetime.now(timezone.utc))
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(receipt, ensure_ascii=False) + "\n")
        self._prune()
        return path

    def _prune(self) -> None:
        if self.keep_days <= 0:
            return
        cutoff = time.time() - self.keep_days * 86_400
        for stale in self.root.glob("sessions-*.jsonl"):
            try:
                if stale.stat().st_mtime < cutoff:
                    stale.unlink()
            except OSError:
                continue  # a concurrent writer owns that file today


def os_env_root() -> str | None:
    import os

    return os.environ.get("STARLIGHT_VOICE_ROOT") or None


class TurnEngine:
    """One turn: audio in, decision, reply audio out, one receipt."""

    def __init__(
        self,
        *,
        stt: SttEngine | None = None,
        tts: TtsEngine | None = None,
        mind: AgentPipeline | None = None,
        receipts: ReceiptWriter | None = None,
    ) -> None:
        self.stt = stt or NullStt()
        self.tts = tts or NullTts()
        self.mind = mind or AgentPipeline()
        self.receipts = receipts or ReceiptWriter.default()
        self._cancelled = False

    async def cancel(self) -> None:
        """Barge-in: the next stage boundary aborts the turn."""
        self._cancelled = True

    async def run_turn(
        self,
        pcm16: bytes,
        *,
        hint: str | None = None,
        confirmed: bool = False,
    ) -> dict[str, object]:
        self._cancelled = False
        started_wall = time.perf_counter()
        stages: dict[str, float] = {}
        outcome = "completed"
        transcript = ""
        reply = ""
        audio = b""
        route: dict[str, object] = {}
        error = ""

        try:
            mark = time.perf_counter()
            transcript = (await self.stt.transcribe(pcm16, hint)).strip()
            stages["speech_to_transcript_ms"] = _ms(mark)

            if self._cancelled:
                outcome = "aborted"
            elif not transcript:
                outcome = "no_output"
            else:
                mark = time.perf_counter()
                result = await asyncio.to_thread(self.mind.process_text, transcript)
                stages["mind_ms"] = _ms(mark)
                route = dict(result.get("route") or {})
                response = dict(result.get("response") or {})
                reply = str(response.get("text") or "")

                if self._cancelled:
                    outcome = "aborted"
                elif response.get("type") in GATED_RESPONSE_TYPES and not confirmed:
                    outcome = "blocked"
                    reply = BLOCKED_REPLY
                else:
                    mark = time.perf_counter()
                    audio = await self.tts.speak(reply)
                    stages["tts_to_first_audio_ms"] = _ms(mark)

                if self._cancelled and outcome == "completed":
                    outcome = "aborted"
        except asyncio.CancelledError:  # the task itself was cancelled from outside
            receipt = {
                "turn_id": new_turn_id(),
                "recorded_at": datetime.now(timezone.utc).isoformat(),
                "service": "starlight-voice-sidecar",
                "version": _version(),
                "outcome": "aborted",
                "transcript": transcript,
                "reply": "",
                "route": route,
                "audio_bytes": 0,
                "stages_ms": {"total_ms": round(_ms(started_wall), 2)},
                "providers": {"stt": self.stt.name, "tts": self.tts.name},
                "confirmed": confirmed,
                "error": "task cancelled",
            }
            try:
                self.receipts.write(receipt)
            except OSError:
                pass
            raise
        except Exception as failure:  # noqa: BLE001 - the receipt must record the error
            outcome = "error"
            error = f"{type(failure).__name__}: {failure}"

        stages["total_ms"] = _ms(started_wall)
        if outcome == "aborted":
            audio = b""  # never keep speaking after a barge-in

        receipt = {
            "turn_id": new_turn_id(),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "service": "starlight-voice-sidecar",
            "version": _version(),
            "outcome": outcome,
            "transcript": transcript,
            "reply": reply,
            "route": route,
            "audio_bytes": len(audio),
            "stages_ms": {key: round(value, 2) for key, value in stages.items()},
            "providers": {"stt": self.stt.name, "tts": self.tts.name},
            "confirmed": confirmed,
            "error": error,
        }
        try:
            self.receipts.write(receipt)
        except OSError:
            pass  # a turn is not lost because the ledger could not be written; metrics still return

        return {
            "outcome": outcome,
            "transcript": transcript,
            "reply": reply,
            "route": route,
            "audio": audio,
            "metrics": receipt,
        }


def _ms(since: float) -> float:
    return (time.perf_counter() - since) * 1000.0


def new_turn_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"


def _version() -> str:
    from . import __version__

    return __version__
