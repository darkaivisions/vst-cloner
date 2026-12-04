import { encodeWav, sha256Hex, type Audio, type Segment, type SegmentKind, type TestSignalSet } from "@vst-cloner/profile";
import { createGaussian } from "./random.ts";

export const SIGNAL_GENERATOR_VERSION = 1;

const dbToGain = (db: number) => 10 ** (db / 20);

interface SegmentSpec {
  id: string;
  kind: SegmentKind;
  seconds: number;
  params?: Record<string, number>;
  /** only where the plugin has two inputs (the stereo end of the neural signal) */
  stereo?: true;
}

export type SignalPreset = "full" | "eq" | "dynamics" | "gate" | "distortion" | "delay" | "duck" | "modulation" | "reverb" | "neural";

export const SIGNAL_PRESETS: SignalPreset[] = ["full", "eq", "dynamics", "gate", "distortion", "delay", "duck", "modulation", "reverb", "neural"];

/** Short sequence for linear, time-invariant effects (EQs, filters): impulse response + sweep as cross-check. */
export function eqSegmentSpecs(sampleRate: number): SegmentSpec[] {
  return [
    { id: "lead", kind: "silence", seconds: 0.05 },
    { id: "impulse", kind: "impulse", seconds: 1, params: { amplitude: 0.5 } },
    {
      id: "sweep",
      kind: "logSweep",
      seconds: 1.5,
      params: { f1: 20, f2: Math.min(20000, 0.45 * sampleRate), amplitude: 0.25, fadeSeconds: 0.01 },
    },
    { id: "gap-1", kind: "silence", seconds: 0.25 },
  ];
}

/**
 * Sequence for compressors, limiters, gates (time-variant, level-dependent effects). Long silences let slow
 * (e.g. optical) release stages recover completely before each part:
 * static curve (rising 1 kHz steps), attack + full release (long burst), program-dependent release (short burst),
 * level-dependent timing (smaller burst), harmonics of the saturation (100 Hz steps), noise as cross-check,
 * quiet sweep for the linear colouration.
 */
export function dynamicsSegmentSpecs(sampleRate: number, seed = 1, gate = false): SegmentSpec[] {
  // Compressors: the level staircase starts at −96 dB. With a threshold that low (GxCompressor) every step from −60
  // on lies above it, threshold and makeup cannot be told apart, and the split found is wrong at another ratio
  // (unseen combinations 7.8 → 5.5 dB). Gates and expanders keep −60 dB: their behaviour below is closing, and
  // the longer quiet start made them worse (GxExpander 9.9 → 11.3 dB).
  const levels = { frequency: 1000, fromDb: gate ? -60 : -96, toDb: 0, stepDb: 3, stepSeconds: 0.3 };
  const levelCount = Math.floor((levels.toDb - levels.fromDb) / levels.stepDb) + 1;
  const harmonics = { frequency: 100, fromDb: -30, toDb: 0, stepDb: 6, stepSeconds: 0.4 };
  const harmonicCount = Math.floor((harmonics.toDb - harmonics.fromDb) / harmonics.stepDb) + 1;
  const burst = (lowDb: number, highDb: number, highSeconds: number, releaseSeconds: number) =>
    ({ frequency: 1000, lowDb, highDb, lowSeconds: 0.5, highSeconds, releaseSeconds });
  const long = burst(-40, -10, 1, 2.5);
  const short = burst(-40, -10, 0.05, 2);
  const mid = burst(-40, -25, 1, 2);
  const seconds = (b: ReturnType<typeof burst>) => b.lowSeconds + b.highSeconds + b.releaseSeconds;

  return [
    { id: "lead", kind: "silence", seconds: 2 },
    { id: "levels", kind: "levelSteps", seconds: levelCount * levels.stepSeconds, params: levels },
    { id: "gap-1", kind: "silence", seconds: 3 },
    { id: "burst", kind: "toneBurst", seconds: seconds(long), params: long },
    { id: "burst-short", kind: "toneBurst", seconds: seconds(short), params: short },
    { id: "burst-mid", kind: "toneBurst", seconds: seconds(mid), params: mid },
    { id: "harmonics", kind: "levelSteps", seconds: harmonicCount * harmonics.stepSeconds, params: harmonics },
    { id: "gap-2", kind: "silence", seconds: 2 },
    { id: "noise", kind: "noise", seconds: 1.5, params: { seed, rmsDb: -18 } },
    { id: "gap-3", kind: "silence", seconds: 1.5 },
    {
      id: "sweep",
      kind: "logSweep",
      seconds: 1.5,
      params: { f1: 20, f2: Math.min(20000, 0.45 * sampleRate), amplitude: 0.01, fadeSeconds: 0.01 },
    },
    { id: "gap-4", kind: "silence", seconds: 0.25 },
  ];
}

/**
 * Sequence for distortion, overdrive, amps (static nonlinear effects): very quiet sweep for the small-signal
 * response, rising level steps at several frequencies (how the distortion grows with level and frequency),
 * noise at three levels (broadband, closer to real material) and a loud sweep.
 */
export function distortionSegmentSpecs(sampleRate: number, seed = 1): SegmentSpec[] {
  const nyquistSafe = Math.min(20000, 0.45 * sampleRate);
  const steps = (frequency: number) => ({ frequency, fromDb: -42, toDb: 0, stepDb: 6, stepSeconds: 0.15 });
  const stepCount = 8;
  return [
    { id: "lead", kind: "silence", seconds: 0.1 },
    { id: "sweep-quiet", kind: "logSweep", seconds: 2, params: { f1: 20, f2: nyquistSafe, amplitude: 0.003, fadeSeconds: 0.01 } },
    { id: "gap-1", kind: "silence", seconds: 0.2 },
    ...[100, 300, 1000, 3000].map((f) => ({ id: `steps-${f}`, kind: "levelSteps" as const, seconds: stepCount * 0.15, params: steps(f) })),
    { id: "gap-2", kind: "silence", seconds: 0.2 },
    { id: "noise-quiet", kind: "noise", seconds: 1, params: { seed, rmsDb: -30 } },
    { id: "noise-mid", kind: "noise", seconds: 1, params: { seed: seed + 1, rmsDb: -18 } },
    { id: "noise-loud", kind: "noise", seconds: 1, params: { seed: seed + 2, rmsDb: -8 } },
    { id: "gap-3", kind: "silence", seconds: 0.2 },
    { id: "sweep-loud", kind: "logSweep", seconds: 2, params: { f1: 20, f2: nyquistSafe, amplitude: 0.5, fadeSeconds: 0.01 } },
    { id: "gap-4", kind: "silence", seconds: 0.2 },
  ];
}

/**
 * Sequence for delays and echoes (linear effects with a long memory): an impulse followed by a long silence shows
 * every repeat – its time, level and colour – and a short noise burst with its own silence is the cross-check
 * with real material.
 */
export function delaySegmentSpecs(seed = 1): SegmentSpec[] {
  return [
    { id: "lead", kind: "silence", seconds: 0.1 },
    { id: "impulse", kind: "impulse", seconds: 6, params: { amplitude: 0.5 } },
    { id: "noise", kind: "noise", seconds: 0.25, params: { seed, rmsDb: -18 } },
    { id: "gap-1", kind: "silence", seconds: 5 },
  ];
}

/** the ducking probe: a tone far below any threshold, and bursts at frequencies that do not leak into its band */
export const DUCK_SIGNAL = {
  probeDb: -80, probeFrequency: 3100, impulseSeconds: 22, impulseAmplitude: 0.5,
  // 6 dB apart and half a second long: a slow attack cannot pass for another threshold
  burstsSeconds: 3, burstFrequency: 400, fromDb: -63, stepDb: 6, count: 11, burstSeconds: 0.5, gapSeconds: 0.3,
  fadeSeconds: 0.01,
};

/**
 * Sequence for delays with ducking (the echo is turned down while the input is loud). The impulse is quiet
 * (−40 dB) so that it does not trigger the ducking: its answer is the plain delay. (Quieter still, what some
 * plugins circulate at high feedback from the start of a render – Gxduck_delay: −64 dBFS at 0.9 – would drown it.) Then a probe tone at −80 dB
 * runs through the delay – its echo shows the echo's gain at every moment – while tone bursts at rising levels
 * and, after a long pause, a loud impulse trigger the ducking. The bursts come first: those below the threshold
 * do not trigger, which pins the threshold even when a long release then keeps the echo down for many seconds
 * (attack: how soon the first loud enough burst ducks; release: how long the echo stays down after the last one).
 */
export function duckSegmentSpecs(): SegmentSpec[] {
  return [
    // a long lead: what the plugin plays before the impulse (a loop at full feedback that circulates a switch-on
    // click) shows there – against a quiet impulse it would be read as echoes
    { id: "lead", kind: "silence", seconds: 1 },
    { id: "impulse", kind: "impulse", seconds: 6, params: { amplitude: 0.01 } },
    // after the last burst a long tail: at a low threshold a long release keeps the echo down for many seconds
    { id: "duck", kind: "duck", seconds: 29.5, params: DUCK_SIGNAL },
  ];
}

/** spacing of the clicks for modulated delays: longer than the longest chorus delay, short enough to follow an LFO */
export const CLICK_PERIOD_SECONDS = 0.04;

/**
 * Sequence for chorus, flanger, vibrato (a delay whose time an LFO moves): the delay sequence – impulse with its
 * silence (level, colour, feedback), noise – and a train of clicks, one every 40 ms for 5 s: the time of each
 * click's repeat traces the LFO (rate, depth, phase).
 */
export function modulationSegmentSpecs(seed = 1): SegmentSpec[] {
  return [
    { id: "lead", kind: "silence", seconds: 0.1 },
    { id: "impulse", kind: "impulse", seconds: 1.5, params: { amplitude: 0.5 } },
    { id: "clicks", kind: "clicks", seconds: 5, params: { periodSeconds: CLICK_PERIOD_SECONDS, amplitude: 0.5 } },
    { id: "noise", kind: "noise", seconds: 0.25, params: { seed, rmsDb: -18 } },
    { id: "gap-1", kind: "silence", seconds: 0.5 },
  ];
}

/**
 * Sequence for reverbs: one impulse and its tail. Nothing else – a tail is noise, which no compression makes
 * smaller, so every further second costs its full size in the profile.
 */
export function reverbSegmentSpecs(): SegmentSpec[] {
  return [
    { id: "lead", kind: "silence", seconds: 0.1 },
    { id: "impulse", kind: "impulse", seconds: 5, params: { amplitude: 0.5 } },
  ];
}

/** spacing of the neural signal's clicks: an LFO up to ~20 Hz is sampled often enough */
export const NEURAL_CLICK_PERIOD_SECONDS = 0.02;

/**
 * Training material for the universal (neural) clone: the network learns from whatever it hears, so this short
 * sequence (~11 s) excites as much as possible – broadband noise at four levels, a quiet and a loud sweep, level
 * staircases at a low and a high frequency (how the plugin reacts to level), a tone burst (attack and release of
 * level-dependent effects), an impulse with its decay (filters, short reverbs, gates closing) and a train of clicks,
 * one every 20 ms for 4 s: the time of each click's repeat traces an LFO that moves a delay (chorus, flanger,
 * vibrato – dsp/neural/modulation.py), which noise cannot show once the delay sweeps faster than a few samples per
 * window.
 */
export function neuralSegmentSpecs(sampleRate: number, seed = 1): SegmentSpec[] {
  const nyquistSafe = Math.min(20000, 0.45 * sampleRate);
  const steps = (frequency: number) => ({ frequency, fromDb: -48, toDb: 0, stepDb: 6, stepSeconds: 0.08 });
  const burst = { frequency: 500, lowDb: -40, highDb: -8, lowSeconds: 0.2, highSeconds: 0.3, releaseSeconds: 0.7 };
  return [
    { id: "lead", kind: "silence", seconds: 0.1 },
    ...[-36, -24, -12, -4].map((rmsDb, i) => ({ id: `noise-${i + 1}`, kind: "noise" as const, seconds: 0.5, params: { seed: seed + i, rmsDb } })),
    { id: "sweep-quiet", kind: "logSweep", seconds: 0.75, params: { f1: 20, f2: nyquistSafe, amplitude: 0.03, fadeSeconds: 0.01 } },
    { id: "sweep-loud", kind: "logSweep", seconds: 0.75, params: { f1: 20, f2: nyquistSafe, amplitude: 0.6, fadeSeconds: 0.01 } },
    { id: "steps-low", kind: "levelSteps", seconds: 9 * 0.08, params: steps(150) },
    { id: "steps-high", kind: "levelSteps", seconds: 9 * 0.08, params: steps(2500) },
    { id: "burst", kind: "toneBurst", seconds: burst.lowSeconds + burst.highSeconds + burst.releaseSeconds, params: burst },
    { id: "impulse", kind: "impulse", seconds: 0.6, params: { amplitude: 0.5 } },
    { id: "clicks", kind: "clicks", seconds: 4, params: { periodSeconds: NEURAL_CLICK_PERIOD_SECONDS, amplitude: 0.5 } },
    { id: "gap", kind: "silence", seconds: 0.2 },
    // Everything above is the same in every channel. Then noise in one input at a time (params.only: 1 left, 2 right),
    // after as much silence as a capture's tail (the part before keeps the tail it always had): which input reaches
    // which output, at which gain and delay – a swap of the channels, a mid/side matrix, two paths that a signal the
    // same in both inputs merges into one. Dropped for a mono capture or a plugin with one input (generateTestSignal).
    { id: "stereo-gap", kind: "silence", seconds: 2, stereo: true },
    { id: "stereo-left", kind: "noise", seconds: 0.5, params: { seed: seed + 10, rmsDb: -12, only: 1 }, stereo: true },
    { id: "stereo-gap-2", kind: "silence", seconds: 1, stereo: true },
    { id: "stereo-right", kind: "noise", seconds: 0.5, params: { seed: seed + 11, rmsDb: -12, only: 2 }, stereo: true },
  ];
}

export function segmentSpecs(preset: SignalPreset, sampleRate: number, seed = 1): SegmentSpec[] {
  if (preset === "neural") return neuralSegmentSpecs(sampleRate, seed);
  if (preset === "eq") return eqSegmentSpecs(sampleRate);
  if (preset === "reverb") return reverbSegmentSpecs();
  if (preset === "delay") return delaySegmentSpecs(seed);
  if (preset === "duck") return duckSegmentSpecs();
  if (preset === "modulation") return modulationSegmentSpecs(seed);
  if (preset === "distortion") return distortionSegmentSpecs(sampleRate, seed);
  if (preset === "dynamics") return dynamicsSegmentSpecs(sampleRate, seed);
  if (preset === "gate") return dynamicsSegmentSpecs(sampleRate, seed, true);
  return defaultSegmentSpecs(sampleRate, seed);
}

/** Default measurement sequence: covers linear (impulse, sweep), nonlinear (noise) and dynamic (levels, bursts) behavior. */
export function defaultSegmentSpecs(sampleRate: number, seed = 1): SegmentSpec[] {
  const levelSteps = { frequency: 1000, fromDb: -60, toDb: 0, stepDb: 6, stepSeconds: 0.25 };
  const stepCount = Math.floor((levelSteps.toDb - levelSteps.fromDb) / levelSteps.stepDb) + 1;
  const burst = { frequency: 1000, lowDb: -30, highDb: -6, lowSeconds: 0.5, highSeconds: 0.5, releaseSeconds: 1 };

  return [
    { id: "lead", kind: "silence", seconds: 0.25 },
    { id: "impulse", kind: "impulse", seconds: 0.5, params: { amplitude: 0.5 } },
    { id: "gap-1", kind: "silence", seconds: 0.25 },
    {
      id: "sweep",
      kind: "logSweep",
      seconds: 3,
      params: { f1: 20, f2: Math.min(20000, 0.45 * sampleRate), amplitude: 0.5, fadeSeconds: 0.01 },
    },
    { id: "gap-2", kind: "silence", seconds: 0.5 },
    { id: "noise", kind: "noise", seconds: 2, params: { seed, rmsDb: -18 } },
    { id: "gap-3", kind: "silence", seconds: 0.5 },
    { id: "levels", kind: "levelSteps", seconds: stepCount * levelSteps.stepSeconds, params: levelSteps },
    { id: "gap-4", kind: "silence", seconds: 0.5 },
    {
      id: "burst",
      kind: "toneBurst",
      seconds: burst.lowSeconds + burst.highSeconds + burst.releaseSeconds,
      params: burst,
    },
  ];
}

function param(segment: Segment, name: string): number {
  const value = segment.params?.[name];
  if (value === undefined) throw new Error(`segment ${segment.id}: missing parameter '${name}'`);
  return value;
}

function renderSegment(segment: Segment, sampleRate: number, out: Float32Array): void {
  const n = segment.length;
  const o = segment.start;

  switch (segment.kind) {
    case "silence":
      return;

    case "impulse":
      out[o] = param(segment, "amplitude");
      return;

    case "clicks": {
      // an impulse every `periodSeconds`, starting at the segment's start
      const period = Math.max(1, Math.round(param(segment, "periodSeconds") * sampleRate));
      const amplitude = param(segment, "amplitude");
      for (let i = 0; i < n; i += period) out[o + i] = amplitude;
      return;
    }

    case "duck": {
      const probe = dbToGain(param(segment, "probeDb")), fp = param(segment, "probeFrequency");
      const fade = Math.max(1, Math.round(param(segment, "fadeSeconds") * sampleRate));
      const ramp = (i: number, length: number) => (i < fade ? 0.5 - 0.5 * Math.cos((Math.PI * i) / fade) : i >= length - fade ? 0.5 - 0.5 * Math.cos((Math.PI * (length - i)) / fade) : 1);
      for (let i = 0; i < n; i++) out[o + i] = probe * ramp(i, n) * Math.sin((2 * Math.PI * fp * i) / sampleRate);
      const fb = param(segment, "burstFrequency"), burst = Math.round(param(segment, "burstSeconds") * sampleRate);
      // the loud transient: a single sample (a detector's peak hold catches it in full, smoothing only in part)
      out[o + Math.round(param(segment, "impulseSeconds") * sampleRate)]! += param(segment, "impulseAmplitude");
      const every = burst + Math.round(param(segment, "gapSeconds") * sampleRate);
      const first = Math.round(param(segment, "burstsSeconds") * sampleRate);
      for (let k = 0; k < param(segment, "count"); k++) {
        const gain = dbToGain(param(segment, "fromDb") + k * param(segment, "stepDb"));
        for (let i = 0; i < burst && first + k * every + i < n; i++) out[o + first + k * every + i]! += gain * ramp(i, burst) * Math.sin((2 * Math.PI * fb * i) / sampleRate);
      }
      return;
    }

    case "logSweep": {
      const f1 = param(segment, "f1");
      const f2 = param(segment, "f2");
      const amplitude = param(segment, "amplitude");
      const fade = Math.max(1, Math.round(param(segment, "fadeSeconds") * sampleRate));
      const duration = n / sampleRate;
      const k = Math.log(f2 / f1);
      for (let i = 0; i < n; i++) {
        const t = i / sampleRate;
        const phase = ((2 * Math.PI * f1 * duration) / k) * (Math.exp((t / duration) * k) - 1);
        const envelope = Math.min(1, i / fade, (n - 1 - i) / fade);
        out[o + i] = amplitude * envelope * Math.sin(phase);
      }
      return;
    }

    case "noise": {
      const gaussian = createGaussian(param(segment, "seed"));
      const gain = dbToGain(param(segment, "rmsDb"));
      for (let i = 0; i < n; i++) out[o + i] = Math.max(-1, Math.min(1, gaussian() * gain));
      return;
    }

    case "levelSteps": {
      const frequency = param(segment, "frequency");
      const fromDb = param(segment, "fromDb");
      const stepDb = param(segment, "stepDb");
      const stepLength = Math.round(param(segment, "stepSeconds") * sampleRate);
      for (let i = 0; i < n; i++) {
        const level = fromDb + Math.floor(i / stepLength) * stepDb;
        out[o + i] = dbToGain(level) * Math.sin((2 * Math.PI * frequency * i) / sampleRate);
      }
      return;
    }

    case "toneBurst": {
      const frequency = param(segment, "frequency");
      const low = dbToGain(param(segment, "lowDb"));
      const high = dbToGain(param(segment, "highDb"));
      const highStart = Math.round(param(segment, "lowSeconds") * sampleRate);
      const highEnd = highStart + Math.round(param(segment, "highSeconds") * sampleRate);
      for (let i = 0; i < n; i++) {
        const gain = i >= highStart && i < highEnd ? high : low;
        out[o + i] = gain * Math.sin((2 * Math.PI * frequency * i) / sampleRate);
      }
      return;
    }
  }
}

/**
 * Renders the signal described by a TestSignalSet: every channel the same, except segments with params.only (a
 * 1-based channel), which play in that channel alone.
 */
export function renderTestSignal(set: Pick<TestSignalSet, "sampleRate" | "channels" | "length" | "segments">): Audio {
  const mono = new Float32Array(set.length);
  for (const segment of set.segments) if (!segment.params?.only) renderSegment(segment, set.sampleRate, mono);
  const channels = Array.from({ length: set.channels }, () => mono.slice());
  for (const segment of set.segments) {
    const only = segment.params?.only;
    if (only && only <= set.channels) renderSegment(segment, set.sampleRate, channels[only - 1]!);
  }
  return { sampleRate: set.sampleRate, channels };
}

export function signalHash(audio: Audio): string {
  return sha256Hex(encodeWav(audio));
}

export interface GeneratedSignal {
  audio: Audio;
  set: TestSignalSet;
}

/**
 * channels: of the capture; inputs: the plugin's (default: as many) – a plugin with one input hears only the first
 * channel, so segments for one input alone (params.only) and the stereo end are left out where there are fewer.
 */
export function generateTestSignal(options: { sampleRate: number; channels: number; inputs?: number; seed?: number; preset?: SignalPreset }): GeneratedSignal {
  const { sampleRate, channels, seed = 1, preset = "full" } = options;
  const inputs = Math.min(channels, options.inputs ?? channels);
  const segments: Segment[] = [];
  let start = 0;

  const kept = (spec: SegmentSpec) => (spec.params?.only ?? 0) <= inputs && (!spec.stereo || inputs >= 2);
  for (const spec of segmentSpecs(preset, sampleRate, seed).filter(kept)) {
    const length = Math.max(1, Math.round(spec.seconds * sampleRate));
    segments.push({ id: spec.id, kind: spec.kind, start, length, ...(spec.params ? { params: spec.params } : {}) });
    start += length;
  }

  const partial = { sampleRate, channels, length: start, segments };
  const audio = renderTestSignal(partial);
  return {
    audio,
    set: { generatorVersion: SIGNAL_GENERATOR_VERSION, preset, ...partial, sha256: signalHash(audio) },
  };
}

/** Regenerates the input signal of a profile. `verified` is false if the hash differs (e.g. other generator version). */
export function regenerateTestSignal(set: TestSignalSet): { audio: Audio; verified: boolean } {
  const audio = renderTestSignal(set);
  return { audio, verified: signalHash(audio) === set.sha256 };
}
