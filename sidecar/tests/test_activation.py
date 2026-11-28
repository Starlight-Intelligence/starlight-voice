"""Tests for double-clap activation. Runs under pytest, or directly:

    $env:PYTHONPATH="sidecar/src"; python sidecar/tests/test_activation.py

Signals are synthesized, so the test needs no microphone, no audio device and
no network. Every negative case here is a real false-positive source in a room.
"""

from __future__ import annotations

import numpy as np

from starlight_voice.activation import Activation, ClapConfig, ClapDetector

RATE = 48_000
RNG = np.random.default_rng(20261128)


def _seconds(n: float) -> int:
    return int(RATE * n)


def _room_tone(seconds: float, level: float = 0.0008) -> np.ndarray:
    return RNG.standard_normal(_seconds(seconds)).astype(np.float64) * level


def _clap(amplitude: float = 0.8, decay_ms: float = 25.0) -> np.ndarray:
    """A bright, noise-like transient with a hard attack and an exponential tail."""
    length = _seconds(0.012)
    t = np.arange(length) / RATE
    envelope = np.exp(-t / (decay_ms / 1000.0))
    noise = RNG.standard_normal(length)
    shaped = envelope * noise
    return amplitude * shaped / max(float(np.max(np.abs(shaped))), 1e-9)


def _place(scene: np.ndarray, signal: np.ndarray, at_seconds: float) -> None:
    start = _seconds(at_seconds)
    scene[start : start + signal.size] += signal


def _detect(scene: np.ndarray, config: ClapConfig | None = None) -> list[Activation]:
    detector = ClapDetector(config or ClapConfig())
    detector.calibrate(_room_tone(0.4))
    return detector.feed(scene)


def test_double_clap_triggers_exactly_once() -> None:
    scene = _room_tone(2.0)
    _place(scene, _clap(), 0.8)
    _place(scene, _clap(), 1.1)  # 300 ms apart, inside the 120-600 ms pair window

    activations = _detect(scene)

    assert len(activations) == 1, f"expected one activation, got {activations}"
    separation = activations[0].separation_ms
    assert 250 <= separation <= 350, f"separation {separation} ms is not ~300"


def test_single_clap_does_not_activate() -> None:
    scene = _room_tone(1.6)
    _place(scene, _clap(), 0.7)

    assert _detect(scene) == [], "one clap must never activate the operator"


def test_voiced_speech_does_not_activate() -> None:
    """A 220 Hz voice with harmonics, delivered as two separate syllables."""
    scene = _room_tone(2.0)
    t = np.arange(_seconds(0.18)) / RATE
    syllable = 0.6 * (
        np.sin(2 * np.pi * 220 * t)
        + 0.5 * np.sin(2 * np.pi * 440 * t)
        + 0.25 * np.sin(2 * np.pi * 660 * t)
    )
    attack = np.minimum(1.0, np.arange(t.size) / (0.008 * RATE))
    tail = np.exp(-np.maximum(0.0, t - 0.12) / 0.02)
    voiced = syllable * attack * tail
    _place(scene, voiced, 0.7)
    _place(scene, voiced, 1.0)  # 300 ms apart, same spacing as a double clap

    assert _detect(scene) == [], "harmonic speech must not pass the flatness gate"


def test_two_claps_too_close_do_not_activate() -> None:
    scene = _room_tone(1.6)
    _place(scene, _clap(), 0.6)
    _place(scene, _clap(), 0.65)  # 50 ms: one flam, not a pair

    assert _detect(scene) == [], "onsets inside pair_min_ms must not pair up"


def test_refractory_blocks_a_second_pair_immediately() -> None:
    scene = _room_tone(3.4)
    _place(scene, _clap(), 0.6)
    _place(scene, _clap(), 0.9)  # fires here
    _place(scene, _clap(), 1.7)
    _place(scene, _clap(), 2.0)  # 1.1 s later: inside the 2 s refractory

    activations = _detect(scene)

    assert len(activations) == 1, f"refractory should suppress the second pair, got {activations}"


def test_quiet_room_is_below_the_energy_gate() -> None:
    scene = _room_tone(2.0)
    assert _detect(scene) == []


def test_calibration_reports_the_floor() -> None:
    """The floor must track the room: a louder room calibrates higher, monotonically."""
    quiet = ClapDetector().calibrate(_room_tone(0.5, level=0.0005))
    loud = ClapDetector().calibrate(_room_tone(0.5, level=0.01))

    assert quiet < loud, f"quiet room {quiet} dBFS should sit below loud room {loud} dBFS"
    assert -90.0 < quiet < -40.0, f"quiet floor {quiet} dBFS is not a quiet room"


if __name__ == "__main__":
    failures = 0
    for name, function in sorted(globals().items()):
        if not name.startswith("test_") or not callable(function):
            continue
        try:
            function()
            print(f"PASS {name}")
        except AssertionError as error:
            failures += 1
            print(f"FAIL {name}: {error}")
    raise SystemExit(1 if failures else 0)
