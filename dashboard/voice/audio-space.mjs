/**
 * The audio space: the operator's voice should sound like it is in a room, not
 * like it is coming out of a file.
 *
 * Split in two on purpose:
 *   - pure DSP and data below, so it can be tested in Node with no browser
 *   - buildAudioSpace(), the thin WebAudio wiring, which needs a real context
 *
 * Nothing here touches `window` at import time. `dashboard/tests/audio-space.test.mjs`
 * imports this file directly under node:test.
 *
 * Design rules encoded here (see docs/ for the reasoning):
 *   1. One convolution room at ~0.4 s RT60. Algorithmic reverb smears consonants.
 *   2. Room tone under everything, so silence is not digital black.
 *   3. Cues sit ~18 dB under the voice and duck the bed while the voice speaks.
 *   4. Never normalise per utterance; target integrated loudness and clamp the gain.
 */

export const SPACE_DEFAULTS = Object.freeze({
  sampleRate: 48_000,
  rt60Seconds: 0.4,
  preDelaySeconds: 0.012,
  roomToneDb: -50,
  voiceTargetLufs: -16,
  cueTargetLufs: -34,
  duckDb: -9,
  duckAttackMs: 60,
  duckReleaseMs: 420,
  truePeakDb: -1,
  wetMix: 0.18,
});

/** Decibels to linear gain. -Infinity dB is silence, not an error. */
export function dbToGain(db) {
  if (db === Number.NEGATIVE_INFINITY) return 0;
  if (!Number.isFinite(db)) throw new TypeError(`dbToGain expects a finite dB value, got ${db}`);
  return 10 ** (db / 20);
}

/** Linear gain to decibels, with a floor so gain 0 does not return -Infinity. */
export function gainToDb(gain) {
  if (!Number.isFinite(gain) || gain < 0) throw new TypeError(`gainToDb expects gain >= 0, got ${gain}`);
  return gain === 0 ? -120 : 20 * Math.log10(gain);
}

/** Deterministic PRNG: the same IR every run, or the tests cannot assert anything. */
function mulberry32(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/**
 * Render a small-room impulse response: exponential decay plus a handful of
 * early reflections. Peak-normalised to 1 so the convolver cannot add gain.
 */
export function renderImpulseResponse({
  sampleRate = SPACE_DEFAULTS.sampleRate,
  rt60 = SPACE_DEFAULTS.rt60Seconds,
  preDelay = SPACE_DEFAULTS.preDelaySeconds,
  seed = 20261129,
} = {}) {
  if (!(sampleRate > 0)) throw new RangeError("sampleRate must be positive");
  if (!(rt60 > 0)) throw new RangeError("rt60 must be positive");
  if (preDelay < 0) throw new RangeError("preDelay cannot be negative");

  const length = Math.max(1, Math.min(Math.ceil(rt60 * 1.2 * sampleRate), sampleRate * 2));
  const preDelaySamples = Math.min(Math.round(preDelay * sampleRate), length - 1);
  const random = mulberry32(seed);
  const decay = Math.log(1e-3) / (rt60 * sampleRate); // 60 dB in rt60

  const impulse = new Float32Array(length);
  let peak = 0;
  for (let i = preDelaySamples; i < length; i += 1) {
    const t = i - preDelaySamples;
    const envelope = Math.exp(decay * t);
    const noise = random() * 2 - 1;
    impulse[i] = envelope * noise;
    peak = Math.max(peak, Math.abs(impulse[i]));
  }

  // Early reflections: fixed offsets at decreasing level, so the room reads as
  // a place rather than as diffuse fog.
  const reflections = [
    { ms: 7, gain: 0.5 },
    { ms: 13, gain: 0.32 },
    { ms: 21, gain: 0.22 },
    { ms: 34, gain: 0.14 },
  ];
  for (const { ms, gain } of reflections) {
    const index = preDelaySamples + Math.round((ms / 1000) * sampleRate);
    if (index < length) {
      impulse[index] += gain;
      peak = Math.max(peak, Math.abs(impulse[index]));
    }
  }

  if (peak === 0) return impulse;
  for (let i = 0; i < length; i += 1) impulse[i] /= peak;
  return impulse;
}

/** Root mean square of a slice, used by the tests and by level metering. */
export function rms(samples, start = 0, end = samples.length) {
  let sum = 0;
  let count = 0;
  for (let i = start; i < end && i < samples.length; i += 1) {
    sum += samples[i] * samples[i];
    count += 1;
  }
  return count === 0 ? 0 : Math.sqrt(sum / count);
}

/**
 * A duck event is three segments: ramp down, hold while the voice speaks, ramp
 * back. A fixed-length single curve cannot do this: a sentence is longer than
 * any release you would want at the end of it, so the hold has to be explicit.
 *
 * Returns the gain envelope to schedule as a curve, not to set as one step,
 * because a step is audible as a click.
 */
export function duckingEnvelope({
  attackFrames = Math.round((SPACE_DEFAULTS.duckAttackMs / 1000) * SPACE_DEFAULTS.sampleRate),
  holdFrames = 0,
  releaseFrames = Math.round((SPACE_DEFAULTS.duckReleaseMs / 1000) * SPACE_DEFAULTS.sampleRate),
  duckDb = SPACE_DEFAULTS.duckDb,
} = {}) {
  if (attackFrames < 1 || releaseFrames < 1) throw new RangeError("ramp lengths must be at least 1 frame");
  if (holdFrames < 0) throw new RangeError("holdFrames cannot be negative");
  const target = dbToGain(duckDb);
  const frames = attackFrames + holdFrames + releaseFrames;
  const curve = new Float32Array(frames);

  for (let i = 0; i < frames; i += 1) {
    if (i < attackFrames) {
      // raised cosine: zero slope at both ends, so no click entering the duck
      const x = (i + 1) / attackFrames;
      curve[i] = 1 - (1 - target) * (0.5 - 0.5 * Math.cos(Math.PI * x));
    } else if (i < attackFrames + holdFrames) {
      curve[i] = target;
    } else {
      const x = (i - attackFrames - holdFrames + 1) / releaseFrames;
      curve[i] = target + (1 - target) * (0.5 - 0.5 * Math.cos(Math.PI * x));
    }
  }
  return curve;
}

/**
 * Gain needed to move an integrated loudness reading to target, clamped so a
 * bad meter reading cannot produce a 20 dB jump.
 */
export function loudnessGain(currentLufs, targetLufs = SPACE_DEFAULTS.voiceTargetLufs, maxCorrectionDb = 6) {
  if (!Number.isFinite(currentLufs)) throw new TypeError("currentLufs must be finite");
  if (!Number.isFinite(targetLufs)) throw new TypeError("targetLufs must be finite");
  const correction = Math.max(-maxCorrectionDb, Math.min(maxCorrectionDb, targetLufs - currentLufs));
  return dbToGain(correction);
}

/**
 * The cue kit. Data, not opinions: the designer tunes these numbers, the
 * runtime just schedules them. Every cue is short, sits under the voice, and
 * localises with HRTF panning so a listener can tell listening from speaking
 * without looking.
 */
export const CUE_KIT = Object.freeze([
  { id: "ptt-open", durationMs: 70, pan: -0.25, levelDb: -30, duck: false },
  { id: "ptt-close", durationMs: 60, pan: -0.25, levelDb: -32, duck: false },
  { id: "listening", durationMs: 180, pan: -0.35, levelDb: -38, duck: false, loop: true },
  { id: "thinking", durationMs: 240, pan: 0, levelDb: -36, duck: false, loop: true },
  { id: "complete", durationMs: 260, pan: 0, levelDb: -30, duck: true },
  { id: "error", durationMs: 320, pan: 0, levelDb: -26, duck: true },
  { id: "refusal", durationMs: 200, pan: 0, levelDb: -28, duck: true },
]);

/** Voice state to cue. Unknown states are silent, which is the safe default. */
export const CUE_FOR_STATE = Object.freeze({
  requesting: "ptt-open",
  listening: "listening",
  transcribing: null,
  thinking: "thinking",
  speaking: null, // the voice is the cue
  ready: "complete",
  error: "error",
  refusal: "refusal",
});

export function cueById(id) {
  return CUE_KIT.find((cue) => cue.id === id) ?? null;
}

/**
 * WebAudio wiring. Call only with a live AudioContext; returns handles the
 * surface keeps so it can duck, play a cue and stop the bed.
 */
export function buildAudioSpace(context, options = {}) {
  if (!context || typeof context.createGain !== "function") {
    throw new TypeError("buildAudioSpace needs an AudioContext-like object");
  }
  const settings = { ...SPACE_DEFAULTS, ...options };
  const sampleRate = context.sampleRate || settings.sampleRate;

  const input = context.createGain(); // voice in
  const dry = context.createGain();
  const wet = context.createGain();
  const convolver = context.createConvolver();
  const glue = context.createDynamicsCompressor();
  const output = context.createGain();

  dry.gain.value = 1 - settings.wetMix;
  wet.gain.value = settings.wetMix;
  const impulse = renderImpulseResponse({
    sampleRate,
    rt60: settings.rt60Seconds,
    preDelay: settings.preDelaySeconds,
  });
  // The buffer must be as long as the impulse; a 1-frame buffer would throw RangeError on set().
  const buffer = context.createBuffer(1, impulse.length, sampleRate);
  buffer.getChannelData(0).set(impulse);
  convolver.buffer = buffer;

  // A gentle glue stage, not a loudness maximiser: 3:1 above -24 dB.
  glue.threshold.value = -24;
  glue.knee.value = 12;
  glue.ratio.value = 3;
  glue.attack.value = 0.004;
  glue.release.value = 0.18;
  output.gain.value = dbToGain(settings.truePeakDb);

  input.connect(dry).connect(glue);
  input.connect(convolver).connect(wet).connect(glue);
  glue.connect(output).connect(context.destination);

  const bed = context.createGain();
  bed.gain.value = dbToGain(settings.roomToneDb);
  bed.connect(context.destination); // the bed is not reverberated or compressed

  const cueBus = context.createGain();
  cueBus.gain.value = dbToGain(settings.cueTargetLufs - settings.voiceTargetLufs);
  cueBus.connect(context.destination);

  return {
    input,
    output,
    bed,
    cueBus,
    glue,
    convolver,
    settings,
    /** Duck the cue bus and bed for as long as the voice speaks. */
    duck(atTime = context.currentTime, holdMs = 0) {
      const attackFrames = Math.round((settings.duckAttackMs / 1000) * sampleRate);
      const holdFrames = Math.max(0, Math.round((holdMs / 1000) * sampleRate));
      const releaseFrames = Math.round((settings.duckReleaseMs / 1000) * sampleRate);
      const curve = duckingEnvelope({
        attackFrames,
        holdFrames,
        releaseFrames,
        duckDb: settings.duckDb,
      });
      const seconds = curve.length / sampleRate;
      cueBus.gain.setValueCurveAtTime(curve, atTime, seconds);
      bed.gain.setValueCurveAtTime(
        curve.map((value) => value * dbToGain(settings.roomToneDb)),
        atTime,
        seconds,
      );
      return seconds;
    },
  };
}
