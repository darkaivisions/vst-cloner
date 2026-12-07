import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { HostError, pluginInfo, regenerateTestSignal, runHost, type RenderJob } from "@vst-cloner/capture";
import { decodeWav, readCapture, encodeWav, type Profile } from "@vst-cloner/profile";
import type { Logger } from "../build.ts";
import { cloneValue, dynamicsCloneParameters } from "../dynamics/params.ts";
import type { NeuralModel } from "./codegen.ts";
import { spectralDeviationDb, stereoDeviationDb } from "../dsp/spectral.ts";

export interface NeuralVerifyReport {
  clone: string;
  renders: number;
  /** error-to-signal ratio clone vs. original, mean over the renders (0 = identical, 1 = as large as the signal) */
  esr: number;
  /** ESR of the typical setting (median over the renders): a few settings far off do not move it */
  median: number;
  /** settings whose error is at least half the signal energy */
  outliers: number;
  /** how far the sound is off, phase-blind (spectralDeviationDb: third-octave levels over time, dB) */
  spectralDb?: { mean: number; median: number };
  /** how far the stereo image is off (stereoDeviationDb of the side signal, dB); absent for a mono capture */
  stereoDb?: { mean: number; median: number; /** signed: the clone wider (+) or narrower (−) than the original */ bias: number };
  /** the clone has a reverb tail (noise) or an LFO-moved delay: judged by spectralDb, not by the error sample by sample */
  phaseBlind?: boolean;
  train?: number;
  validate?: number;
  /** spectral deviation of the unseen combinations (mean, dB) */
  validateSpectralDb?: number;
  /** the settings furthest off: by the error, or by the sound for a phase-blind clone */
  worst: { label: string; esr: number; spectralDb?: number }[];
  /** error of every setting, in the order of the captures (render id → ESR) */
  settings: { id: string; esr: number }[];
}

/** ESR in dB (−20 dB = 1 % of the signal energy) – the number the app shows */
export const esrToDb = (esr: number) => 10 * Math.log10(Math.max(esr, 1e-10));

/**
 * Output quieter than this (mean square, dBFS) counts as silence: errors are measured against at least this power.
 * Otherwise a setting with the volume turned all the way down (Tal-Filter-2: −77 dB) makes inaudible residual noise
 * an error of thousands of percent that dominates the mean. The same floor in dsp/neural/train.py.
 */
const SILENCE_POWER = 10 ** (-60 / 10);

function esr(original: Float32Array, clone: Float32Array): number {
  const n = Math.min(original.length, clone.length);
  let e = 0, s = 0;
  for (let i = 0; i < n; i++) {
    e += (clone[i]! - original[i]!) ** 2;
    s += original[i]! ** 2;
  }
  return e / Math.max(s, n * SILENCE_POWER);
}

const mean = (values: number[]) => (values.length ? values.reduce((a, b) => a + b, 0) / values.length : undefined);

export function median(values: number[]): number {
  const sorted = [...values].sort((a, b) => a - b);
  const mid = sorted.length >> 1;
  return sorted.length % 2 ? sorted[mid]! : (sorted[mid - 1]! + sorted[mid]!) / 2;
}

/** a setting this far off (error ≥ half the signal energy) counts as an outlier */
export const NEURAL_OUTLIER_ESR = 0.5;

/** Renders the clone with every captured setting and compares it sample by sample with the original. */
export async function verifyNeuralClone(
  profile: Profile,
  model: NeuralModel,
  clonePath: string,
  options: { log: Logger; hostPath?: string; signal?: AbortSignal },
): Promise<NeuralVerifyReport> {
  const { log } = options;
  const sampleRate = profile.manifest.capture.sampleRate;
  const host = { ...(options.hostPath ? { hostPath: options.hostPath } : {}), ...(options.signal ? { signal: options.signal } : {}) };
  const info = await pluginInfo(clonePath, { sampleRate, ...host });
  const cloneIndexByName = new Map(info.parameters.map((p) => [p.name, p.index]));
  const originals = new Map(profile.parameters.parameters.map((p) => [p.index, p]));
  const toClone = new Map<number, { index: number; convert: (value: number) => number }>();
  for (const param of dynamicsCloneParameters({ tables: model.parameters.map((index) => ({ index })) }, profile.parameters.parameters, profile.captures.renders)) {
    const index = cloneIndexByName.get(param.name);
    if (index === undefined) throw new Error(`The clone has no parameter "${param.name}"`);
    toClone.set(param.original, { index, convert: (value) => cloneValue(param, originals.get(param.original), value) });
  }

  const renders = profile.captures.renders;
  // the clone plays as many channels as the original was captured with (the same signal on each), so a tail of noise
  // that differs per channel shows its width; an original with one output gave one channel (ZamGate: its second input
  // is the sidechain – the clone's second channel would answer it alone at the signal's end, where the original is
  // silent)
  const outputs = profile.manifest.plugin.mainOutputChannels ?? 2;
  const channels = Math.max(1, Math.min(2, outputs, profile.manifest.capture.channels));
  const job: RenderJob = {
    plugin: clonePath,
    sampleRate,
    blockSize: profile.manifest.capture.blockSize,
    channels,
    // an LFO restarts with the plugin: with the capture's pre-roll the clone's is in the same phase as the original's
    // when the input begins (otherwise a short one saves time)
    prerollSeconds: model.modulation || model.lfo ? profile.manifest.capture.prerollSeconds : 0.1,
    tailSeconds: profile.manifest.capture.tailSeconds,
    input: "input.wav",
    renders: renders.map((r) => ({
      id: r.id,
      output: `out/${r.id}.wav`,
      params: r.params.flatMap((p) => {
        const target = toClone.get(p.index);
        return target ? [{ index: target.index, value: target.convert(p.value) }] : [];
      }),
    })),
  };

  // VCH_VERIFY_DIR: render into this directory and keep it (experiments: the clone's outputs beside the captures)
  const keep = process.env.VCH_VERIFY_DIR;
  const workDir = keep ? (await mkdir(keep, { recursive: true }), keep) : await mkdtemp(join(tmpdir(), "vch-verify-"));
  try {
    // the test signal as the original heard it: its end plays one input at a time (a channel the capture did not have
    // repeats the last); a plugin with one input heard only the first channel
    const signal = regenerateTestSignal(profile.testSignals).audio.channels;
    const heard = profile.manifest.plugin.mainInputChannels === 1 ? 1 : signal.length;
    await writeFile(join(workDir, "input.wav"), encodeWav({ sampleRate, channels: Array.from({ length: channels }, (_, ch) => signal[Math.min(ch, heard - 1)]!) }));
    await writeFile(join(workDir, "job.json"), JSON.stringify(job));
    log("info", `Measuring the clone with ${renders.length} measured settings …`);
    try {
      await runHost(["render", join(workDir, "job.json")], host);
    } catch (error) {
      // a host that hung (the stall watchdog) or crashed once gets a second attempt
      if (!(error instanceof HostError) || host.signal?.aborted) throw error;
      log("info", `Measuring again: ${error.message.slice(0, 200)}`);
      await runHost(["render", join(workDir, "job.json")], host);
    }

    const rows: { id: string; label: string; purpose: string; esr: number; spectralDb: number; stereoDb: number; stereoBias: number }[] = [];
    for (const r of renders) {
      const clone = decodeWav(await readFile(join(workDir, "out", `${r.id}.wav`))).channels;
      const stored = readCapture(profile, r).channels;
      // a capture stored mono had the same signal on every channel
      const original = Array.from({ length: channels }, (_, ch) => stored[Math.min(ch, stored.length - 1)]!);
      const pairs = original.map((channel, ch) => [channel, clone[Math.min(ch, clone.length - 1)]!] as const);
      const value = mean(pairs.map(([o, c]) => esr(o, c)))!;
      if (!Number.isFinite(value)) throw new Error(`The clone gives no valid signal (NaN/inf) at "${r.label ?? r.id}"`);
      const spectralDb = mean(pairs.map(([o, c]) => spectralDeviationDb(o, c, sampleRate)))!;
      const stereo = channels === 2 ? stereoDeviationDb(original, clone, sampleRate) : { deviation: 0, bias: 0 };
      rows.push({ id: r.id, label: r.label ?? r.id, purpose: r.purpose ?? "train", esr: value, spectralDb, stereoDb: stereo.deviation, stereoBias: stereo.bias });
    }
    const train = mean(rows.filter((r) => r.purpose === "train").map((r) => r.esr));
    const validate = mean(rows.filter((r) => r.purpose === "validate").map((r) => r.esr));
    const validateSpectralDb = mean(rows.filter((r) => r.purpose === "validate").map((r) => r.spectralDb));
    const spectral = rows.map((r) => r.spectralDb);
    const stereo = rows.map((r) => r.stereoDb);
    // (an LFO that runs freely starts anywhere in the clone: only the sound can match)
    const phaseBlind = !!(model.tail || model.modulation || model.lfo?.free);
    const by = phaseBlind ? (r: (typeof rows)[number]) => r.spectralDb : (r: (typeof rows)[number]) => r.esr;
    return {
      clone: clonePath,
      renders: rows.length,
      esr: mean(rows.map((r) => r.esr))!,
      median: median(rows.map((r) => r.esr)),
      outliers: rows.filter((r) => r.esr >= NEURAL_OUTLIER_ESR).length,
      spectralDb: { mean: mean(spectral)!, median: median(spectral) },
      ...(channels === 2 ? { stereoDb: { mean: mean(stereo)!, median: median(stereo), bias: mean(rows.map((r) => r.stereoBias))! } } : {}),
      ...(phaseBlind ? { phaseBlind: true } : {}),
      ...(train !== undefined ? { train } : {}),
      ...(validate !== undefined ? { validate } : {}),
      ...(validateSpectralDb !== undefined ? { validateSpectralDb } : {}),
      worst: [...rows].sort((a, b) => by(b) - by(a)).slice(0, 5).map((r) => ({ label: r.label, esr: r.esr, spectralDb: r.spectralDb })),
      settings: rows.map((r) => ({ id: r.id, esr: Math.round(r.esr * 1e5) / 1e5 })),
    };
  } finally {
    if (!keep) await rm(workDir, { recursive: true, force: true });
  }
}
