import test from "node:test";
import assert from "node:assert/strict";

import {
  CUE_FOR_STATE,
  CUE_KIT,
  SPACE_DEFAULTS,
  buildAudioSpace,
  cueById,
  dbToGain,
  duckingEnvelope,
  gainToDb,
  loudnessGain,
  renderImpulseResponse,
  rms,
} from "../voice/audio-space.mjs";

const RATE = 48_000;

/** Minimal WebAudio stand-in: enough to prove the graph wires without a browser. */
function fakeContext({ sampleRate = RATE } = {}) {
  const node = () => ({
    gain: { value: 0, setValueCurveAtTime(curve, at, duration) { this.lastCurve = { curve, at, duration }; } },
    connect(target) { this.connectedTo = target; return target; },
  });
  return {
    sampleRate,
    currentTime: 1.5,
    destination: { name: "destination" },
    createGain: node,
    createConvolver: () => ({ buffer: null, connect(target) { return target; } }),
    createDynamicsCompressor: () => ({
      threshold: { value: 0 }, knee: { value: 0 }, ratio: { value: 0 },
      attack: { value: 0 }, release: { value: 0 },
      connect(target) { return target; },
    }),
    createBuffer(channels, length, rate) {
      const data = new Float32Array(length);
      return { length, sampleRate: rate, numberOfChannels: channels, getChannelData: () => data };
    },
  };
}

test("decibel conversion round-trips and refuses nonsense", () => {
  assert.ok(Math.abs(dbToGain(-6) - 0.5011872) < 1e-6);
  assert.ok(Math.abs(dbToGain(0) - 1) < 1e-12);
  assert.equal(dbToGain(Number.NEGATIVE_INFINITY), 0);
  assert.ok(Math.abs(gainToDb(0.5) + 6.0206) < 1e-3);
  assert.equal(gainToDb(0), -120, "silence must not be -Infinity when converted back");
  assert.throws(() => dbToGain(NaN), TypeError);
  assert.throws(() => gainToDb(-1), TypeError);
});

test("impulse response is deterministic, normalised and decays", () => {
  const first = renderImpulseResponse({ sampleRate: RATE });
  const second = renderImpulseResponse({ sampleRate: RATE });

  assert.equal(first.length, Math.ceil(SPACE_DEFAULTS.rt60Seconds * 1.2 * RATE));
  assert.deepEqual(first, second, "same seed must produce the same room every run");

  const peak = first.reduce((max, sample) => Math.max(max, Math.abs(sample)), 0);
  assert.ok(peak > 0.99 && peak <= 1.0, `impulse peak ${peak} must be normalised to 1`);

  const window = Math.floor(first.length / 10);
  const head = rms(first, 0, window);
  const tail = rms(first, first.length - window, first.length);
  assert.ok(head > tail * 10, `energy must decay: head ${head} vs tail ${tail}`);
});

test("impulse tail is about 60 dB down at RT60", () => {
  const impulse = renderImpulseResponse({ sampleRate: RATE, rt60: 0.4, preDelay: 0 });
  const atRt60 = Math.round(0.4 * RATE);
  const early = rms(impulse, 0, Math.round(0.02 * RATE));
  const late = rms(impulse, atRt60 - 200, atRt60);
  const dropDb = 20 * Math.log10(early / Math.max(late, 1e-12));
  assert.ok(dropDb > 40, `expected a deep decay by RT60, measured ${dropDb.toFixed(1)} dB`);
});

test("rms matches a known sine", () => {
  const samples = new Float32Array(RATE / 10);
  for (let i = 0; i < samples.length; i += 1) samples[i] = 0.5 * Math.sin((2 * Math.PI * 440 * i) / RATE);
  assert.ok(Math.abs(rms(samples) - 0.3536) < 1e-3);
});

test("ducking envelope ramps down, holds for the utterance, then returns", () => {
  const attack = 2880; // 60 ms
  const hold = 24_000; // 500 ms of speech
  const release = 20_160; // 420 ms
  const curve = duckingEnvelope({ attackFrames: attack, holdFrames: hold, releaseFrames: release, duckDb: -9 });

  assert.equal(curve.length, attack + hold + release);
  assert.ok(curve[0] > 0.95, `must start near unity, got ${curve[0]}`);

  const target = dbToGain(-9);
  assert.ok(Math.abs(curve[attack] - target) < 0.02, "must be at the duck target when the attack ends");
  assert.ok(
    Math.abs(curve[attack + Math.floor(hold / 2)] - target) < 0.02,
    "must still be at the target in the middle of the utterance, so a sentence is not un-ducked",
  );
  assert.equal(curve[curve.length - 1], 1, "must return to unity by the end");

  let biggestStep = 0;
  for (let i = 1; i < curve.length; i += 1) biggestStep = Math.max(biggestStep, Math.abs(curve[i] - curve[i - 1]));
  assert.ok(biggestStep < 0.01, `a step of ${biggestStep} per frame is audible as a click`);

  assert.throws(() => duckingEnvelope({ attackFrames: 0 }), RangeError);
  assert.throws(() => duckingEnvelope({ holdFrames: -1 }), RangeError);
});

test("loudness correction is clamped so one bad reading cannot jump the gain", () => {
  assert.ok(Math.abs(loudnessGain(-16, -16) - 1) < 1e-12);
  assert.ok(Math.abs(gainToDb(loudnessGain(-30, -16)) - 6) < 1e-9, "1 dB of correction is 1 dB");
  assert.ok(Math.abs(gainToDb(loudnessGain(-60, -16)) - 6) < 1e-9, "clamped to +6 dB");
  assert.ok(Math.abs(gainToDb(loudnessGain(0, -16)) + 6) < 1e-9, "clamped to -6 dB");
});

test("cue kit is internally consistent", () => {
  const ids = new Set();
  for (const cue of CUE_KIT) {
    assert.ok(!ids.has(cue.id), `duplicate cue id ${cue.id}`);
    ids.add(cue.id);
    assert.ok(cue.durationMs > 0 && cue.durationMs <= 500, `${cue.id} is longer than a cue should be`);
    assert.ok(cue.pan >= -1 && cue.pan <= 1, `${cue.id} pan out of range`);
    assert.ok(cue.levelDb <= -20 && cue.levelDb >= -60, `${cue.id} sits in the wrong level band`);
  }
  assert.equal(cueById("nope"), null);
});

test("every mapped state points at a real cue", () => {
  for (const [state, cue] of Object.entries(CUE_FOR_STATE)) {
    if (cue === null) continue;
    assert.ok(cueById(cue), `state ${state} maps to missing cue ${cue}`);
  }
});

test("graph wires without a browser and duck schedules a curve, not a step", () => {
  assert.throws(() => buildAudioSpace(null), TypeError);

  const context = fakeContext();
  const space = buildAudioSpace(context);

  assert.ok(space.input && space.output && space.bed && space.cueBus);
  assert.ok(Math.abs(space.cueBus.gain.value - dbToGain(-34 + 16)) < 1e-6, "cue bus sits 18 dB under the voice");
  assert.equal(space.output.gain.value, dbToGain(SPACE_DEFAULTS.truePeakDb));
  assert.equal(
    space.convolver.buffer.length,
    renderImpulseResponse({ sampleRate: RATE }).length,
    "the convolver must receive a buffer as long as the impulse, not a 1-frame stub",
  );

  space.duck(2.0, 500);
  assert.ok(space.cueBus.gain.lastCurve, "duck must schedule a value curve");
  assert.equal(space.cueBus.gain.lastCurve.at, 2.0);
  assert.ok(
    space.cueBus.gain.lastCurve.duration > 0.9,
    `a 500 ms utterance must hold the duck, got ${space.cueBus.gain.lastCurve.duration}s`,
  );
});
