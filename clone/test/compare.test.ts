import { test } from "node:test";
import assert from "node:assert/strict";
import { spectralDeviationDb, stereoDeviationDb } from "../src/dsp/spectral.ts";
import { bestClone, type CloneComparison } from "../src/compare.ts";

const noise = (n: number, seed: number) => {
  let s = seed;
  return Float32Array.from({ length: n }, () => ((s = (s * 1664525 + 1013904223) >>> 0) / 2 ** 32) * 2 - 1);
};

test("the spectral deviation ignores the phase but not the level", () => {
  const a = noise(48000, 1);
  assert.equal(spectralDeviationDb(a, a, 48000), 0);
  const quieter = a.map((x) => x / 2);
  assert.ok(Math.abs(spectralDeviationDb(a, quieter, 48000) - 6.02) < 0.05);
  // other noise with the same spectrum: a different signal sample by sample, nearly the same sound
  assert.ok(spectralDeviationDb(a, noise(48000, 2), 48000) < 2);
  // an original far below −60 dBFS (here −105) is silence: residual noise of the clone that quiet (−99) is no deviation
  const silent = a.map((x) => x * 1e-5);
  assert.ok(spectralDeviationDb(silent, noise(48000, 3).map((x) => x * 2e-5), 48000) < 0.5);
  // a loud original keeps its own floor 40 dB down
  assert.ok(Math.abs(spectralDeviationDb(a, a.map((x) => x * 0.5), 48000) - 6.02) < 0.05);
});

test("the stereo deviation sees a narrow tail where the original is wide", () => {
  const l = noise(48000, 1), r = noise(48000, 2);
  // wide original (decorrelated channels) vs. a clone with the same noise on both: its side signal is silent
  assert.ok(stereoDeviationDb([l, r], [l, l], 48000).deviation > 20);
  // another wide pair with the same spectrum sounds the same
  assert.ok(stereoDeviationDb([l, r], [noise(48000, 3), noise(48000, 4)], 48000).deviation < 2);
  // mono original and mono clone: nothing to compare
  assert.deepEqual(stereoDeviationDb([l], [l, l], 48000), { deviation: 0, bias: 0 });
  // too narrow shows as a negative bias
  assert.ok(stereoDeviationDb([l, r], [l, l], 48000).bias < -20);
  // a difference between the channels 50 dB below the sound is inaudible
  const tiny = l.map((x, i) => x + 3e-3 * r[i]!);
  assert.ok(stereoDeviationDb([l], [l, tiny], 48000).deviation < 0.5);
});

test("the best clone is the one closest in sound", () => {
  const result = (name: string, spectral: number, esr: number, missing: string[] = []): CloneComparison =>
    ({ name, clonePath: name, esr: { mean: esr, median: esr }, spectralDb: { mean: spectral, median: spectral }, missing });
  assert.equal(bestClone([result("neural", 5.3, 0.3), result("reverb", 2.5, 0.67)])?.name, "reverb");
  assert.equal(bestClone([result("delay", 4, 0.8, ["Sync BPM"]), result("neural", 4, 0.3)])?.name, "neural");
});
