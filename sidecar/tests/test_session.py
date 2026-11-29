"""Tests for the turn engine. Runs under pytest, or directly:

    $env:PYTHONPATH="sidecar/src"; python sidecar/tests/test_session.py

No keys, no network, no microphone: the null providers and a temporary receipt
root make the whole spine verifiable offline. The cli-agent tier is not exercised
here because its dispatcher needs `ulid`, which is not installed on this box;
the browser gate covers the same spine-level confirmation rule.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

from starlight_voice.pipeline import AgentPipeline
from starlight_voice.session import BLOCKED_REPLY, NullTts, ReceiptWriter, TurnEngine

SILENCE_100MS = b"\x00\x00" * 4800  # canonical 48 kHz mono PCM16


class SlowStt:
    """An STT that takes 60 ms, so barge-in has a window to land in."""

    name = "slow-stt"

    async def transcribe(self, pcm16: bytes, hint: str | None) -> str:
        await asyncio.sleep(0.06)
        return (hint or "").strip()


def make_engine(root: Path, **overrides) -> TurnEngine:
    return TurnEngine(receipts=ReceiptWriter(root), **overrides)


def run(coro):
    return asyncio.run(coro)


def receipts_in(root: Path) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for path in sorted(root.glob("sessions-*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            records.append(json.loads(line))
    return records


def test_completed_turn_records_every_stage(tmp_dir: Path) -> None:
    engine = make_engine(tmp_dir)
    result = run(engine.run_turn(SILENCE_100MS, hint="hello"))

    assert result["outcome"] == "completed", result
    assert result["transcript"] == "hello"
    assert result["reply"], "a completed turn must say something"
    assert len(result["audio"]) > 0, "a completed turn must produce audio"

    stages = result["metrics"]["stages_ms"]
    assert set(stages) >= {"speech_to_transcript_ms", "mind_ms", "tts_to_first_audio_ms", "total_ms"}, stages
    assert stages["total_ms"] >= stages["mind_ms"], "total cannot be shorter than a stage"
    assert result["metrics"]["providers"] == {"stt": "null-stt", "tts": "null-tts"}, "providers must be named honestly"

    records = receipts_in(tmp_dir)
    assert len(records) == 1, "exactly one receipt per turn"
    assert records[0]["outcome"] == "completed"
    assert records[0]["transcript"] == "hello"


def test_silence_without_a_transcript_is_no_output(tmp_dir: Path) -> None:
    engine = make_engine(tmp_dir)
    result = run(engine.run_turn(SILENCE_100MS))

    assert result["outcome"] == "no_output"
    assert result["audio"] == b""
    assert receipts_in(tmp_dir)[0]["outcome"] == "no_output", "a non-turn is still recorded"


def test_browser_actions_are_blocked_until_confirmed(tmp_dir: Path) -> None:
    engine = make_engine(tmp_dir)
    blocked = run(engine.run_turn(SILENCE_100MS, hint="open the browser and search the docs"))

    assert blocked["outcome"] == "blocked"
    assert blocked["reply"] == BLOCKED_REPLY
    assert blocked["audio"] == b"", "a blocked turn must not speak"
    assert blocked["route"]["tier"] == "tier3-browser"
    assert receipts_in(tmp_dir)[0]["confirmed"] is False

    confirmed = run(engine.run_turn(SILENCE_100MS, hint="open the browser and search the docs", confirmed=True))
    assert confirmed["outcome"] == "completed"
    assert len(confirmed["audio"]) > 0
    assert receipts_in(tmp_dir)[1]["confirmed"] is True


def test_control_words_complete_without_a_gate(tmp_dir: Path) -> None:
    engine = make_engine(tmp_dir)
    result = run(engine.run_turn(SILENCE_100MS, hint="pause"))

    assert result["outcome"] == "completed"
    assert result["route"]["tier"] == "tier0-control"
    assert "acknowledged" in result["reply"].lower()


def test_barge_in_aborts_and_never_speaks(tmp_dir: Path) -> None:
    engine = make_engine(tmp_dir, stt=SlowStt())

    async def scenario() -> dict[str, object]:
        task = asyncio.create_task(engine.run_turn(SILENCE_100MS, hint="hello"))
        await asyncio.sleep(0.02)  # inside the 60 ms STT stage
        await engine.cancel()
        return await task

    result = run(scenario())

    assert result["outcome"] == "aborted"
    assert result["audio"] == b"", "the cardinal rule: after a barge-in, nothing keeps speaking"
    assert receipts_in(tmp_dir)[0]["outcome"] == "aborted"


def test_mind_failure_is_an_error_not_a_crash(tmp_dir: Path) -> None:
    class BrokenMind:
        def process_text(self, text: str) -> dict[str, object]:
            raise RuntimeError("no model lane")

    engine = make_engine(tmp_dir, mind=BrokenMind())
    result = run(engine.run_turn(SILENCE_100MS, hint="hello"))

    assert result["outcome"] == "error"
    assert "RuntimeError" in result["metrics"]["error"]
    assert receipts_in(tmp_dir)[0]["outcome"] == "error"


def test_null_tts_is_deterministic_and_scales_with_the_reply(tmp_dir: Path) -> None:
    tts = NullTts()
    short = run(tts.speak("hi"))
    long = run(tts.speak("one two three four five six seven eight"))
    again = run(tts.speak("hi"))

    assert short == again, "the same reply must produce the same audio every run"
    assert len(long) > len(short), "a longer reply must take longer to say"
    assert len(short) % 2 == 0, "PCM16 output must be whole samples"


def test_receipts_are_pruned_by_age(tmp_dir: Path) -> None:
    old = tmp_dir / "sessions-2020-01-01.jsonl"
    old.write_text('{"turn_id": "ancient"}\n', encoding="utf-8")
    stale_time = time.time() - 40 * 86_400
    os.utime(old, (stale_time, stale_time))

    writer = ReceiptWriter(tmp_dir, keep_days=30)
    writer.write({"turn_id": "fresh", "outcome": "completed"})

    assert not old.exists(), "receipts older than the retention window must go"
    assert len(receipts_in(tmp_dir)) == 1


def test_default_root_is_outside_any_checkout(tmp_dir: Path) -> None:
    root = ReceiptWriter.default().root
    assert ".starlight" in str(root), "receipts belong in the operator root, never in a checkout"
    assert "starlight/repos" not in str(root).replace("\\", "/")
    assert "worktrees" not in str(root).replace("\\", "/")


if __name__ == "__main__":
    import tempfile

    failures = 0
    for name, function in sorted(globals().items()):
        if not name.startswith("test_") or not callable(function):
            continue
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            try:
                function(tmp)
                print(f"PASS {name}")
            except AssertionError as error:
                failures += 1
                print(f"FAIL {name}: {error}")
    raise SystemExit(1 if failures else 0)
