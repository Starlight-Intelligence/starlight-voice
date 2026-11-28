"""Activation detection for the operator: double-clap, and the primitives under it.

Why this exists: `docs/FLOWS.md` wants "ambient" activation, and a hotkey is the
only activation that is always correct. A clap is the one that is fun, so it has
to be built honestly: it must not fire on speech, music, a door, or one clap.

The detector is deliberately conservative. It would rather miss a clap than
start listening because someone laughed. Four gates, all of which must pass:

1. Energy gate   - peak at least `db_over_floor` above the adaptive room floor.
2. Band gate     - most of the transient energy sits above `highpass_hz`
                   (claps are bright; voices, doors and desks are not).
3. Shape gate    - spectral flatness above `flatness_min` in the 2-8 kHz band
                   (claps are noise-like; voiced speech is harmonic).
4. Pair gate     - a second onset within `pair_min_ms`..`pair_max_ms`, then a
                   refractory period so one clap event cannot retrigger twice.

Calibrate in the room before relying on it: `detector.calibrate(ambient)`.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class ClapConfig:
    sample_rate: int = 48_000
    frame_ms: int = 20
    hop_ms: int = 10
    highpass_hz: float = 2_000.0
    flatness_min: float = 0.35
    bright_fraction_min: float = 0.15
    db_over_floor: float = 12.0
    pair_min_ms: int = 120
    pair_max_ms: int = 600
    refractory_ms: int = 2_000
    flux_sigmas: float = 2.0

    @property
    def frame_len(self) -> int:
        return int(self.sample_rate * self.frame_ms / 1000)

    @property
    def hop_len(self) -> int:
        return int(self.sample_rate * self.hop_ms / 1000)


@dataclass(frozen=True)
class Onset:
    """One detected transient, with the evidence that admitted it."""

    t_seconds: float
    flux: float
    flatness: float
    peak_db: float


@dataclass(frozen=True)
class Activation:
    """An accepted double-clap."""

    t_seconds: float
    first_onset: float
    second_onset: float
    separation_ms: float


def _dbfs(peak: float) -> float:
    return 20.0 * float(np.log10(max(peak, 1e-9)))


def _highpass(rms_spectrum: np.ndarray, freqs: np.ndarray, cutoff: float) -> np.ndarray:
    """Zero every bin below the cutoff. Crude, cheap, and exact enough for gating."""
    mask = freqs >= cutoff
    out = np.zeros_like(rms_spectrum)
    out[mask] = rms_spectrum[mask]
    return out


def _flatness(magnitude: np.ndarray) -> float:
    """Geometric mean over arithmetic mean. ~1.0 is noise, near 0 is a tone.

    Digital silence is the trap: zeros divide into a perfect 1.0 and would be
    admitted as the flattest possible transient. Refuse it explicitly.
    """
    if magnitude.size == 0 or float(np.max(magnitude)) < 1e-9:
        return 0.0
    safe = magnitude + 1e-12
    return float(np.exp(np.mean(np.log(safe))) / np.mean(safe))


class ClapDetector:
    """Streaming double-clap detector. Feed arbitrary-length blocks of float mono audio."""

    def __init__(self, config: ClapConfig | None = None) -> None:
        self.config = config or ClapConfig()
        cfg = self.config
        self._window_len = cfg.frame_len
        self._hop_len = cfg.hop_len
        self._buffer = np.zeros(0, dtype=np.float64)
        self._freqs = np.fft.rfftfreq(self._window_len, d=1.0 / cfg.sample_rate)
        self._window = np.hanning(self._window_len)
        self._previous_high = None
        self._flux_history: deque[float] = deque(maxlen=int(1000 / cfg.hop_ms))
        self._floor_history: deque[float] = deque(maxlen=int(1000 / cfg.hop_ms))
        self._consumed_samples = 0
        self._pending_onset: Onset | None = None
        self._last_activation_t = float("-inf")
        self._floor_db = -60.0

    # ---- calibration -------------------------------------------------------
    def calibrate(self, ambient: np.ndarray) -> float:
        """Set the room floor from a quiet sample. Returns the floor in dBFS."""
        ambient = np.asarray(ambient, dtype=np.float64)
        if ambient.size == 0:
            raise ValueError("ambient sample is empty")
        floor_peak = float(np.max(np.abs(ambient)))
        self._floor_db = _dbfs(floor_peak)
        self._floor_history.clear()
        return self._floor_db

    # ---- streaming ---------------------------------------------------------
    def feed(self, samples: np.ndarray) -> list[Activation]:
        """Consume audio at `config.sample_rate`, return any completed activations."""
        block = np.asarray(samples, dtype=np.float64).reshape(-1)
        if block.size == 0:
            return []
        self._buffer = np.concatenate((self._buffer, block))
        activations: list[Activation] = []
        while self._buffer.size >= self._window_len:
            window = self._buffer[: self._window_len]
            activation = self._process_window(window)
            if activation is not None:
                activations.append(activation)
            self._buffer = self._buffer[self._hop_len :]
            self._consumed_samples += self._hop_len
        return activations

    def _t(self) -> float:
        return (self._consumed_samples + self._window_len / 2) / self.config.sample_rate

    def _process_window(self, window: np.ndarray) -> Activation | None:
        cfg = self.config
        spectrum = np.abs(np.fft.rfft(window * self._window))
        bright = _highpass(spectrum, self._freqs, cfg.highpass_hz)

        peak = float(np.max(np.abs(window)))
        peak_db = _dbfs(peak)
        self._floor_history.append(peak_db)
        # Room floor tracks the quiet end of the last second, not the average.
        if peak_db > self._floor_db:
            self._floor_db = 0.98 * self._floor_db + 0.02 * peak_db
        else:
            self._floor_db = 0.995 * self._floor_db + 0.005 * peak_db

        flux = 0.0
        if self._previous_high is not None:
            delta = bright - self._previous_high
            flux = float(np.sum(delta[delta > 0]))
        self._previous_high = bright
        self._flux_history.append(flux)

        if len(self._flux_history) < 10:
            return None
        history = np.fromiter(self._flux_history, dtype=np.float64)
        threshold = float(np.mean(history) + cfg.flux_sigmas * (np.std(history) + 1e-9))
        if flux <= threshold:
            return None
        if peak_db < self._floor_db + cfg.db_over_floor:
            return None

        band = (self._freqs >= cfg.highpass_hz) & (self._freqs <= 8_000.0)
        total_energy = float(np.sum(spectrum))
        bright_energy = float(np.sum(bright))
        if total_energy > 0 and bright_energy / total_energy < cfg.bright_fraction_min:
            return None  # a low, dark transient: a door, a desk, or a voice, not a clap
        flat = _flatness(bright[band])
        if flat <= cfg.flatness_min:
            return None

        onset = Onset(t_seconds=self._t(), flux=flux, flatness=flat, peak_db=peak_db)
        return self._consider_onset(onset)

    def _consider_onset(self, onset: Onset) -> Activation | None:
        cfg = self.config
        if onset.t_seconds - self._last_activation_t < cfg.refractory_ms / 1000.0:
            return None

        pending = self._pending_onset
        if pending is None:
            self._pending_onset = onset
            return None

        separation_ms = (onset.t_seconds - pending.t_seconds) * 1000.0
        if separation_ms < cfg.pair_min_ms:
            # Too close to be a second clap; keep the later, louder candidate.
            self._pending_onset = onset if onset.peak_db > pending.peak_db else pending
            return None
        if separation_ms > cfg.pair_max_ms:
            self._pending_onset = onset
            return None

        self._pending_onset = None
        self._last_activation_t = onset.t_seconds
        return Activation(
            t_seconds=onset.t_seconds,
            first_onset=pending.t_seconds,
            second_onset=onset.t_seconds,
            separation_ms=separation_ms,
        )
