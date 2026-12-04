import type { CaptureRender, Parameter } from "@vst-cloner/profile";
import { cppNumber, cppString, parameterLines } from "../eq/codegen.ts";
import type { CloneParam } from "../eq/params.ts";
import { dynamicsCloneParameters } from "../dynamics/params.ts";

/** Network trained by dsp/neural/train.py (model.json). Matrices as written there: rows × columns. */
export interface NeuralModel {
  sampleRate: number;
  /** indices of the original's parameters the network is conditioned on, in input order */
  parameters: number[];
  names: string[];
  hidden: number;
  inputs: number;
  outputs: number;
  /** W: inputs × 4·hidden, U: hidden × 4·hidden, b: 4·hidden; gate order i, f, g, o */
  lstm: { W: number[][]; U: number[][]; b: number[] };
  /** W: outputs × hidden */
  dense: { W: number[][]; b: number[] };
  /** W1: filmHidden × max(1, conditions), W2: (2·hidden + outputs [+ 1 level row]) × filmHidden */
  film: { W1: number[][]; b1: number[]; W2: number[][]; b2: number[] };
  /**
   * the channels differed in the capture: the channel (0 left, 1 right) is one more condition after the knobs, and
   * the clone computes the conditions per channel (models from before: none)
   */
  channelCondition?: boolean;
  /** per conditioning input: positions of a control that moves in steps (the network saw their middles), or null */
  positions?: ({ values: number[]; bounds: [number, number][] } | null)[];
  /**
   * Echo path (dsp/neural/echo.py): a feedback delay whose time follows the knobs through an additive model – a
   * constant, per continuous control a curve through `knots` points (the first left out), per control with positions
   * one value per position (the first left out) – on the sample or log scale. The LSTM then has a second input (the
   * echo), and film() 12 more rows after the level: wet, feedback, input biquad and loop biquad (5 rows each).
   */
  /**
   * Tail path (dsp/neural/reverb.py): the input convolved with decaying octave-band noise; film() has 2·bands + 1 more
   * rows after the echo path's: gain per band, decay per band, predelay.
   */
  /** amount: a linear factor on the whole tail as the last row (models from before have none) */
  /** width: a stereo tail's width as one more row after the amount (reverb.WIDTH_ROWS); models from before have none */
  tail?: { seconds: number; bands: number[]; decayRange: [number, number]; predelayMax: number; onsetSeconds: number; amount?: boolean; width?: boolean };
  /**
   * Level followers (dsp/neural/envelope.py): LSTM inputs after the sample and the echo, before the knobs – peak
   * followers in dB (instant attack, a fixed fall per sample) and power followers (one-pole), scaled (dB + offset) / scale
   */
  envelope?: { peakDecayDb: number[]; rmsSmooth: number[]; offsetDb: number; scaleDb: number; floorDb: number; features: number };
  /** channels: an echo time model per channel (a dual delay; the channel is a condition) – models from before: none */
  echo?: { scale: "linear" | "log"; kinds: (number[] | null)[]; knots: number; weights: number[]; maxLag: number; feedbackLimit: number; poleLimit: number; peakPoints: number; channels?: { scale: "linear" | "log"; weights: number[] }[] };
  /**
   * Modulation path (dsp/neural/modulation.py): the input through a delay an LFO moves, d = centre + depth · sin(phase),
   * added to the output beside the network with film()'s last row as its wet level. Centre, depth (samples) and rate
   * (Hz) follow the knobs through additive curves as the echo time's, with the logarithm of every continuous control
   * as one more feature after all others. Each channel's LFO starts at phases[ch] + ω · afterReset.
   */
  /**
   * LFO path (dsp/neural/lfo.py): sin θ and cos θ of an LFO's phase as LSTM inputs after the level followers. Its rate
   * (Hz) follows the knobs as the modulation path's curves; each channel's LFO starts at phases[ch] + ω · afterReset.
   */
  lfo?: {
    feature: string;
    inputs: number;
    kinds: (number[] | null)[];
    knots: number;
    rate: ModulationCurve;
    phases: number[];
    lead: number;
    afterReset: number;
    /** the original's LFO runs freely (its phase does not follow the reset): the clone starts it at phases[ch] */
    free?: boolean;
    /** the slowest rate measured (Hz): the curve is held there below it (older models: none) */
    lowestHz?: number;
  };
  /**
   * Quantiser path (dsp/neural/quantise.py): the output snapped to a grid Δ · (k + offset) – the step Δ follows the
   * knobs through a curve as the modulation path's, one offset per channel
   */
  quantiser?: { kinds: (number[] | null)[]; knots: number; step: ModulationCurve; offsets: number[] };
  /**
   * Crosstalk (dsp/neural/cross.py): each channel's network also hears the other channel's input – one LSTM input
   * after the LFO's – and film()'s last row is its dry gain.
   */
  cross?: boolean;
  /**
   * Linear path (dsp/neural/linear.py): no network runs – every output channel is the sum of its sources, the input
   * delayed by delays[j] (samples at the trained rate, rounded) at gains[channel][j] = sign · exp(model). Each model is
   * a constant and per group the products of its controls' features (continuous: hats on `knots` knots without the
   * first, log v, log (1 − v), v; with positions: one-hot without the first); the sign per combination of the switch
   * positions (the first control with positions most significant). inputs[j]: the input channel of source j, −1: each
   * output channel its own.
   */
  linear?: {
    kinds: (number[] | null)[];
    knots: number;
    logFloor: number;
    sources: number;
    channels: number;
    delays: LinearModel[];
    gains: (LinearModel & { signs: number[] })[][];
    inputs: number[];
    maxDelay: number;
  };
  modulation?: {
    /** the LFO's shape (models from before triangles: a sine) */
    shape?: "sine" | "triangle";
    kinds: (number[] | null)[];
    knots: number;
    centre: ModulationCurve;
    depth: ModulationCurve;
    rate: ModulationCurve;
    /** gain of the delay's output fed back into its input (a flanger's resonance); absent or null: none */
    feedback?: ModulationCurve | null;
    phases: number[];
    lead: number;
    afterReset: number;
    maxDelay: number;
  };
}

/**
 * A curve over the knobs (modulation.py's features): weights for the constant, per control, then the logarithms, then
 * one per product of two controls (indices into the knobs).
 */
export interface ModulationCurve {
  scale: "linear" | "log";
  weights: number[];
  products?: [number, number][];
}

/** a model of the linear path: groups of control indices, the weights of a constant and of their features' products */
export interface LinearModel {
  groups: number[][];
  weights: number[];
}

/** C++ data of the linear path (LinearEngine.h reads it); stubs without one */
function linearLines(model: NeuralModel): string[] {
  const lin = model.linear;
  if (!lin) {
    return [
      "inline constexpr bool linearPath = false;",
      "inline constexpr int linearSources = 1, linearChannels = 1, linearKnots = 2, linearMaxPositions = 1, linearMaxDelay = 0;",
      "inline constexpr float linearLogFloor = 1.0e-3f;",
      "inline constexpr int linearKind[1] = { 0 };",
      "inline constexpr float linearPositions[1][1] = { { 0.0f } };",
      "inline constexpr int linearInputs[1] = { -1 };",
      "inline constexpr float linearWeights[1] = { 0.0f };",
      "inline constexpr int linearWeightStart[2] = { 0, 0 }, linearGroups[1] = { 0 }, linearGroupStart[2] = { 0, 0 }, linearGroupCount[2] = { 0, 0 };",
      "inline constexpr int linearSigns[1] = { 0 }, linearSignStart[1] = { 0 };",
    ];
  }
  const knobs = model.parameters.length;
  if (lin.kinds.length !== knobs) throw new Error(`model.json: the linear path has ${lin.kinds.length} controls, the network ${knobs}`);
  if (lin.delays.length !== lin.sources || lin.inputs.length !== lin.sources) throw new Error(`model.json: the linear path has ${lin.sources} sources, but ${lin.delays.length} delays and ${lin.inputs.length} inputs`);
  if (lin.gains.length !== lin.channels || lin.gains.some((row) => row.length !== lin.sources)) throw new Error(`model.json: the linear path's gains are not ${lin.channels} channels × ${lin.sources} sources`);
  const width = (k: number) => (lin.kinds[k] === null ? lin.knots + 2 : lin.kinds[k]!.length - 1);
  const combinations = lin.kinds.reduce((n, kind) => n * (kind === null ? 1 : kind.length), 1);
  const models = [...lin.delays, ...lin.gains.flat()];
  const weights: number[] = [], weightStart: number[] = [], groups: number[] = [], groupStart: number[] = [], groupCount: number[] = [];
  models.forEach((m, i) => {
    for (const g of m.groups) {
      if (g.length < 1 || g.length > 3 || g.some((k) => !Number.isInteger(k) || k < 0 || k >= knobs)) throw new Error(`model.json: linear model ${i} has a group ${JSON.stringify(g)} (1 to 3 of ${knobs} controls)`);
    }
    const expected = 1 + m.groups.reduce((n, g) => n + g.reduce((p, k) => p * width(k), 1), 0);
    if (m.weights.length !== expected) throw new Error(`model.json: linear model ${i} has ${m.weights.length} weights, expected ${expected}`);
    weightStart.push(weights.length);
    weights.push(...m.weights);
    groupStart.push(groups.length);
    groupCount.push(m.groups.length);
    for (const g of m.groups) groups.push(g.length, ...g);
  });
  weightStart.push(weights.length);
  groupStart.push(groups.length);
  groupCount.push(0);
  const signs: number[] = [], signStart: number[] = [];
  for (const row of lin.gains)
    for (const m of row) {
      if (m.signs.length !== combinations) throw new Error(`model.json: a linear gain has ${m.signs.length} signs, expected ${combinations} combinations of positions`);
      signStart.push(signs.length);
      signs.push(...m.signs);
    }
  const maxPositions = Math.max(1, ...lin.kinds.map((k) => k?.length ?? 0));
  const ints = (values: number[]) => (values.length ? values : [0]).join(", ");
  return [
    "// linear path: gains and delays over the knobs (dsp/neural/linear.py, plugin-template/neural/src/LinearEngine.h)",
    "inline constexpr bool linearPath = true;",
    `inline constexpr int linearSources = ${lin.sources}, linearChannels = ${lin.channels}, linearKnots = ${lin.knots}, linearMaxPositions = ${maxPositions}, linearMaxDelay = ${Math.max(1, Math.ceil(lin.maxDelay))};`,
    `inline constexpr float linearLogFloor = ${cppNumber(Math.fround(lin.logFloor))}f;`,
    `inline constexpr int linearKind[${knobs}] = { ${lin.kinds.map((k) => (k === null ? 0 : k.length)).join(", ")} };`,
    `inline constexpr float linearPositions[${knobs}][${maxPositions}] = { ${lin.kinds.map((k) => `{ ${(k?.length ? k : [0]).map((v) => cppNumber(Math.fround(v)) + "f").join(", ")} }`).join(", ")} };`,
    `inline constexpr int linearInputs[${lin.sources}] = { ${lin.inputs.join(", ")} };`,
    `inline constexpr float linearWeights[${weights.length}] = { ${floats(weights)} };`,
    `inline constexpr int linearWeightStart[${weightStart.length}] = { ${ints(weightStart)} };`,
    `inline constexpr int linearGroups[${Math.max(1, groups.length)}] = { ${ints(groups)} };`,
    `inline constexpr int linearGroupStart[${groupStart.length}] = { ${ints(groupStart)} };`,
    `inline constexpr int linearGroupCount[${groupCount.length}] = { ${ints(groupCount)} };`,
    `inline constexpr int linearSigns[${signs.length}] = { ${ints(signs)} };`,
    `inline constexpr int linearSignStart[${signStart.length}] = { ${ints(signStart)} };`,
  ];
}

/** floor of a control's logarithm in the modulation curves (LOG_FLOOR in modulation.py) */
const MOD_LOG_FLOOR = 1e-3;

/** film() rows of the echo path: wet, feedback, two biquads of five rows (ECHO_ROWS in train.py) */
const ECHO_ROWS = 12;

/** C++ function giving the echo time (samples at the trained rate) for the knobs, as echo.py's predict(). */
function echoLines(model: NeuralModel): string[] {
  const echo = model.echo;
  if (!echo) return ["inline float echoLag (const float*) { return 0.0f; }"];
  if (!echo.channels) return ["// echo time in samples at the trained rate: a curve per control (dsp/neural/echo.py)", ...echoCurveLines("echoLag", echo, echo.scale, echo.weights)];
  // an echo time per channel: the channel is the condition after the knobs
  if (!model.channelCondition) throw new Error("model.json: an echo time per channel needs the channel as a condition");
  return [
    "// echo time per channel in samples at the trained rate: a curve per control (dsp/neural/echo.py)",
    ...echo.channels.flatMap((c, i) => echoCurveLines(`echoLagChannel${i}`, echo, c.scale, c.weights)),
    "inline float echoLag (const float* knobs)",
    "{",
    `    const int channel = std::clamp ((int) std::lround (knobs[${model.parameters.length}]), 0, ${echo.channels.length - 1});`,
    ...echo.channels.map((_, i) => `    if (channel == ${i}) return echoLagChannel${i} (knobs);`),
    "    return 0.0f;",
    "}",
  ];
}

function echoCurveLines(name: string, echo: NonNullable<NeuralModel["echo"]>, scale: "linear" | "log", weights: number[]): string[] {
  const lines = [
    `inline float ${name} (const float* knobs)`,
    "{",
    `    float sum = ${cppNumber(Math.fround(weights[0]!))}f;`,
  ];
  let column = 1;
  echo.kinds.forEach((kind, c) => {
    if (kind === null) {
      const curve = [0, ...weights.slice(column, column + echo.knots - 1)];
      column += echo.knots - 1;
      lines.push(
        "    {",
        `        static constexpr float curve[${echo.knots}] = { ${curve.map((v) => cppNumber(Math.fround(v)) + "f").join(", ")} };`,
        `        const float v = std::clamp (knobs[${c}], 0.0f, 1.0f) * ${echo.knots - 1}.0f;`,
        `        const int k = std::min ((int) v, ${echo.knots - 2});`,
        "        const float f = v - (float) k;",
        "        sum += curve[k] * (1.0f - f) + curve[k + 1] * f;",
        "    }",
      );
    } else {
      const values = [0, ...weights.slice(column, column + kind.length - 1)];
      column += kind.length - 1;
      lines.push(
        "    {",
        `        static constexpr float at[${kind.length}] = { ${kind.map((v) => cppNumber(Math.fround(v)) + "f").join(", ")} };`,
        `        static constexpr float value[${kind.length}] = { ${values.map((v) => cppNumber(Math.fround(v)) + "f").join(", ")} };`,
        "        int best = 0;",
        `        for (int i = 1; i < ${kind.length}; ++i)`,
        `            if (std::abs (knobs[${c}] - at[i]) < std::abs (knobs[${c}] - at[best])) best = i;`,
        "        sum += value[best];",
        "    }",
      );
    }
  });
  if (column !== weights.length) throw new Error(`model.json: the echo time model has ${weights.length} weights, expected ${column}`);
  lines.push(`    return ${scale === "log" ? "std::exp (std::clamp (sum, -50.0f, 50.0f))" : "sum"};`, "}");
  return lines;
}

/** C++ function evaluating one of the modulation path's curves for the knobs, as modulation.py's evaluate(features()). */
function modulationCurveLines(name: string, curve: ModulationCurve, kinds: (number[] | null)[], knots: number): string[] {
  const w = curve.weights;
  const products = curve.products ?? [];
  for (const [a, b] of products)
    if (![a, b].every((i) => Number.isInteger(i) && i >= 0 && i < kinds.length)) throw new Error(`model.json: the modulation curve ${name} has a product of controls ${a} and ${b}, there are ${kinds.length}`);
  const expected = 1 + kinds.reduce((n, kind) => n + (kind === null ? knots : kind.length - 1), 0) + products.length;
  if (w.length !== expected) throw new Error(`model.json: the modulation curve ${name} has ${w.length} weights, expected ${expected}`);
  const lines = [`inline float ${name} (const float* knobs)`, "{", `    float sum = ${cppNumber(Math.fround(w[0]!))}f;`];
  let column = 1;
  kinds.forEach((kind, c) => {
    if (kind === null) {
      const values = [0, ...w.slice(column, column + knots - 1)];
      column += knots - 1;
      if (values.every((v) => v === 0)) return;
      lines.push(
        "    {",
        `        static constexpr float curve[${knots}] = { ${values.map((v) => cppNumber(Math.fround(v)) + "f").join(", ")} };`,
        `        const float v = std::clamp (knobs[${c}], 0.0f, 1.0f) * ${knots - 1}.0f;`,
        `        const int k = std::min ((int) v, ${knots - 2});`,
        "        const float f = v - (float) k;",
        "        sum += curve[k] * (1.0f - f) + curve[k + 1] * f;",
        "    }",
      );
    } else {
      const values = [0, ...w.slice(column, column + kind.length - 1)];
      column += kind.length - 1;
      if (values.every((v) => v === 0)) return;
      lines.push(
        "    {",
        `        static constexpr float at[${kind.length}] = { ${kind.map((v) => cppNumber(Math.fround(v)) + "f").join(", ")} };`,
        `        static constexpr float value[${kind.length}] = { ${values.map((v) => cppNumber(Math.fround(v)) + "f").join(", ")} };`,
        "        int best = 0;",
        `        for (int i = 1; i < ${kind.length}; ++i)`,
        `            if (std::abs (knobs[${c}] - at[i]) < std::abs (knobs[${c}] - at[best])) best = i;`,
        "        sum += value[best];",
        "    }",
      );
    }
  });
  kinds.forEach((kind, c) => {
    if (kind !== null) return;
    const v = w[column++]!;
    if (v !== 0) lines.push(`    sum += ${cppNumber(Math.fround(v))}f * std::log (std::max (knobs[${c}], ${cppNumber(MOD_LOG_FLOOR)}f));`);
  });
  for (const [a, b] of products) {
    const v = w[column++]!;
    if (v !== 0) lines.push(`    sum += ${cppNumber(Math.fround(v))}f * knobs[${a}] * knobs[${b}];`);
  }
  lines.push(`    return ${curve.scale === "log" ? "std::exp (std::clamp (sum, -50.0f, 50.0f))" : "sum"};`, "}");
  return lines;
}

function modulationLines(model: NeuralModel): string[] {
  const mod = model.modulation;
  const none = (name: string) => `inline float ${name} (const float*) { return 0.0f; }`;
  if (!mod) return [none("modCentre"), none("modDepth"), none("modRate"), none("modFeedback")];
  return [
    "// modulation path: centre and depth of the delay (samples), LFO rate (Hz) at the trained rate (dsp/neural/modulation.py)",
    ...modulationCurveLines("modCentre", mod.centre, mod.kinds, mod.knots),
    ...modulationCurveLines("modDepth", mod.depth, mod.kinds, mod.knots),
    ...modulationCurveLines("modRate", mod.rate, mod.kinds, mod.knots),
    ...(mod.feedback ? modulationCurveLines("modFeedback", mod.feedback, mod.kinds, mod.knots) : [none("modFeedback")]),
  ];
}

/** C++ function that maps a conditioning input to the middle of its position, as train.py's snap() does. */
function snapLines(model: NeuralModel): string[] {
  const cases = (model.positions ?? []).flatMap((pos, c) => {
    if (!pos || pos.values.length === 0) return [];
    const list = (values: number[]) => values.map((v) => cppNumber(Math.fround(v)) + "f").join(", ");
    return [
      `        case ${c}:`,
      "        {",
      `            static constexpr float lo[] = { ${list(pos.bounds.map((b) => b[0]))} };`,
      `            static constexpr float hi[] = { ${list(pos.bounds.map((b) => b[1]))} };`,
      `            static constexpr float mid[] = { ${list(pos.values)} };`,
      `            return snapPosition (lo, hi, mid, ${pos.values.length}, value);`,
      "        }",
    ];
  });
  return [
    "// middle of the position a value falls into: the one whose range contains it, else the nearest",
    "inline float snapPosition (const float* lo, const float* hi, const float* mid, int n, float value)",
    "{",
    "    int best = 0;",
    "    float distance = 1.0e9f;",
    "    for (int i = 0; i < n; ++i)",
    "    {",
    "        const float d = value < lo[i] ? lo[i] - value : value > hi[i] ? value - hi[i] : 0.0f;",
    "        if (d < distance) { best = i; distance = d; }",
    "    }",
    "    return mid[best];",
    "}",
    "// controls that move in steps: the network was trained on the middle of each position",
    "inline float snapCondition (int condition, float value)",
    "{",
    ...(cases.length ? ["    switch (condition)", "    {", ...cases, "        default: break;", "    }"] : ["    (void) condition;"]),
    "    return value;",
    "}",
  ];
}

const floats = (values: number[]) => values.map((v) => cppNumber(Math.fround(v))).join(", ");

/**
 * Generates CloneModel.h for plugin-template/neural: the clone's parameters (same names and ranges as the
 * original) and the network's weights in the layout NeuralEngine.h reads – U as one row of 4·hidden gate weights per
 * hidden component, so the per-sample loop runs over contiguous memory and vectorises.
 */
export function generateNeuralHeader(model: NeuralModel, parameters: Parameter[], pluginName: string, renders: CaptureRender[] = []): { header: string; params: CloneParam[] } {
  const params = dynamicsCloneParameters({ tables: model.parameters.map((index) => ({ index })) }, parameters, renders);
  const cloneIndex = new Map(params.map((p, i) => [p.original, i]));
  const H = model.hidden;
  // conditions: the knobs, then the channel where the channels differ
  const knobCount = model.parameters.length;
  const C = knobCount + (model.channelCondition ? 1 : 0);
  const gates = 4 * H;
  const W = model.lstm.W;
  // inputs: the sample, the echo (with an echo path), the level followers, the knobs
  const echoInputs = model.echo ? 1 : 0;
  const envelope = model.envelope;
  const E = envelope ? envelope.peakDecayDb.length + envelope.rmsSmooth.length : 0;
  if (envelope && E !== envelope.features) throw new Error(`model.json: ${envelope.features} level followers, but ${E} described`);
  const lfo = model.lfo;
  const LF = lfo ? lfo.inputs : 0;
  if (lfo && LF !== 2) throw new Error(`model.json: the LFO path has ${LF} inputs, the clone computes 2 (sin, cos)`);
  const CR = model.cross ? 1 : 0;
  if (W.length !== 1 + echoInputs + E + LF + CR + C || W[0]!.length !== gates) throw new Error(`model.json: LSTM input weights are ${W.length}×${W[0]?.length}, expected ${1 + echoInputs + E + LF + CR + C}×${gates}`);
  // U is hidden × 4·hidden (h_k → gate j): kept like that, the engine adds one such row per h component
  const uRows = model.lstm.U.flat();
  // knob weights: Wc[c][j]
  const wc = W.slice(1 + echoInputs + E + LF + CR).flat();
  const doubles = (values: number[]) => (values.length ? values : [0]).map((v) => cppNumber(v)).join(", ");
  const filmHidden = model.film.W1.length;
  // models since the level row: gamma, beta, dry and a gain on a logarithmic scale
  const filmRows = model.film.W2.length;
  const echoRows = model.echo ? ECHO_ROWS : 0;
  if (model.tail?.width && !model.tail.amount) throw new Error("model.json: a tail's width row needs the amount row before it");
  const tailRows = model.tail ? 2 * model.tail.bands.length + 1 + (model.tail.amount ? 1 : 0) + (model.tail.width ? 1 : 0) : 0;
  const modRows = model.modulation ? 1 : 0;
  const expected = model.echo || model.tail || model.modulation || model.cross ? [2 * H + model.outputs + 1 + echoRows + tailRows + modRows + CR] : [2 * H + model.outputs, 2 * H + model.outputs + 1];
  if (!expected.includes(filmRows)) throw new Error(`model.json: FiLM output has ${filmRows} rows, expected ${expected.join(" or ")}`);
  const filmLevel = filmRows >= 2 * H + model.outputs + 1;

  const lines = [
    "// Generated by vst-cloner – do not edit.",
    "#pragma once",
    "",
    "#include <algorithm>",
    "#include <cmath>",
    "",
    "namespace clonemodel",
    "{",
    `inline constexpr const char* pluginName = ${cppString(pluginName)};`,
    "",
    ...parameterLines(params),
    `inline constexpr int hidden = ${H};`,
    `inline constexpr int numConditions = ${C};`,
    `// the channel (0, 1) is the last condition: the conditions are computed per channel`,
    `inline constexpr bool channelCondition = ${model.channelCondition ? "true" : "false"};`,
    `inline constexpr int numKnobs = ${knobCount};`,
    `inline constexpr int filmHidden = ${filmHidden};`,
    `inline constexpr bool filmLevel = ${filmLevel};`,
    `inline constexpr double trainedSampleRate = ${cppNumber(model.sampleRate)};`,
    `// clone parameter of each network input: ${model.names.join(", ").replace(/[\r\n]/g, " ")}`,
    `inline constexpr int conditionParams[${Math.max(1, knobCount)}] = { ${knobCount ? model.parameters.map((i) => cloneIndex.get(i) ?? 0).join(", ") : "0"} };`,
    `inline const float lstmWx[${gates}] = { ${floats(W[0]!)} };`,
    `inline constexpr bool echoPath = ${model.echo ? "true" : "false"};`,
    `inline const float lstmWe[${gates}] = { ${model.echo ? floats(W[1]!) : floats(new Array(gates).fill(0))} };`,
    `inline constexpr int echoMaxLag = ${model.echo ? Math.max(16, Math.ceil(model.echo.maxLag)) : 0};`,
    `inline constexpr float echoFeedbackLimit = ${cppNumber(Math.fround(model.echo?.feedbackLimit ?? 0))}f;`,
    `inline constexpr float echoPoleLimit = ${cppNumber(Math.fround(model.echo?.poleLimit ?? 0))}f;`,
    `inline constexpr int echoPeakPoints = ${model.echo?.peakPoints ?? 2};`,
    `inline constexpr int envelopeFeatures = ${E};`,
    `inline constexpr int envelopePeaks = ${envelope?.peakDecayDb.length ?? 0};`,
    `inline constexpr int envelopeRms = ${envelope?.rmsSmooth.length ?? 0};`,
    `inline constexpr double envelopePeakDecayDb[${Math.max(1, envelope?.peakDecayDb.length ?? 0)}] = { ${doubles(envelope?.peakDecayDb ?? [])} };`,
    `inline constexpr double envelopeRmsSmooth[${Math.max(1, envelope?.rmsSmooth.length ?? 0)}] = { ${doubles(envelope?.rmsSmooth ?? [])} };`,
    `inline constexpr double envelopeOffsetDb = ${cppNumber(envelope?.offsetDb ?? 0)};`,
    `inline constexpr double envelopeScaleDb = ${cppNumber(envelope?.scaleDb ?? 1)};`,
    `inline constexpr double envelopeFloorDb = ${cppNumber(envelope?.floorDb ?? -120)};`,
    `inline constexpr int lfoInputs = ${LF};`,
    `inline constexpr double lfoAfterReset = ${cppNumber(lfo?.afterReset ?? 0)};`,
    `inline constexpr double lfoLowestHz = ${cppNumber(lfo?.lowestHz ?? 0)};`,
    `inline constexpr int lfoPhaseCount = ${Math.max(1, lfo?.phases.length ?? 0)};`,
    `inline constexpr double lfoPhases[${Math.max(1, lfo?.phases.length ?? 0)}] = { ${(lfo?.phases.length ? lfo.phases : [0]).map(cppNumber).join(", ")} };`,
    `// crosstalk: the other channel's input is the LSTM's last input before the knobs, film()'s last row its dry gain`,
    `inline constexpr int crossInputs = ${CR};`,
    `// level followers, then the LFO's sin θ and cos θ, then the other channel's input`,
    `inline const float lstmWenv[${Math.max(1, E + LF + CR) * gates}] = { ${E + LF + CR ? floats(W.slice(1 + echoInputs, 1 + echoInputs + E + LF + CR).flat()) : floats(new Array(gates).fill(0))} };`,
    `inline constexpr bool tailPath = ${model.tail ? "true" : "false"};`,
    `inline constexpr int tailRowCount = ${tailRows};`,
    `inline constexpr bool tailAmount = ${model.tail?.amount ? "true" : "false"};`,
    `inline constexpr bool tailWidth = ${model.tail?.width ? "true" : "false"};`,
    `inline constexpr int tailBandCount = ${model.tail?.bands.length ?? 1};`,
    `inline constexpr double tailBandCentres[${model.tail?.bands.length ?? 1}] = { ${(model.tail?.bands ?? [1000]).map(cppNumber).join(", ")} };`,
    `inline constexpr double tailSeconds = ${cppNumber(model.tail?.seconds ?? 0)};`,
    `inline constexpr float tailDecayRange[2] = { ${(model.tail?.decayRange ?? [0.01, 1]).map((v) => cppNumber(Math.fround(v)) + "f").join(", ")} };`,
    `inline constexpr float tailPredelayMax = ${cppNumber(Math.fround(model.tail?.predelayMax ?? 0))}f;`,
    `inline constexpr double tailOnsetSeconds = ${cppNumber(model.tail?.onsetSeconds ?? 0.0005)};`,
    `inline constexpr bool modPath = ${model.modulation ? "true" : "false"};`,
    `inline constexpr bool modFeedbackPath = ${model.modulation?.feedback ? "true" : "false"};`,
    `inline constexpr bool modTriangle = ${model.modulation?.shape === "triangle" ? "true" : "false"};`,
    `inline constexpr int modMaxDelay = ${model.modulation ? Math.max(16, Math.ceil(model.modulation.maxDelay)) : 0};`,
    `inline constexpr double modAfterReset = ${cppNumber(model.modulation?.afterReset ?? 0)};`,
    `inline constexpr int modPhaseCount = ${Math.max(1, model.modulation?.phases.length ?? 0)};`,
    `inline constexpr double modPhases[${Math.max(1, model.modulation?.phases.length ?? 0)}] = { ${(model.modulation?.phases.length ? model.modulation.phases : [0]).map(cppNumber).join(", ")} };`,
    `inline const float lstmWc[${Math.max(1, C * gates)}] = { ${C ? floats(wc) : "0.0f"} };`,
    `inline const float lstmB[${gates}] = { ${floats(model.lstm.b)} };`,
    `inline const float lstmU[${gates * H}] = { ${floats(uRows)} };`,
    `inline const float denseW[${H}] = { ${floats(model.dense.W[0]!)} };`,
    `inline constexpr float denseB = ${cppNumber(Math.fround(model.dense.b[0]!))};`,
    `inline const float filmW1[${model.film.W1.flat().length}] = { ${floats(model.film.W1.flat())} };`,
    `inline const float filmB1[${filmHidden}] = { ${floats(model.film.b1)} };`,
    `inline const float filmW2[${model.film.W2.flat().length}] = { ${floats(model.film.W2.flat())} };`,
    `inline const float filmB2[${model.film.b2.length}] = { ${floats(model.film.b2)} };`,
    ...snapLines(model),
    ...echoLines(model),
    ...modulationLines(model),
    ...(lfo
      ? ["// LFO path: the LFO's rate (Hz) at the trained rate (dsp/neural/lfo.py)", ...modulationCurveLines("lfoRate", lfo.rate, lfo.kinds, lfo.knots)]
      : ["inline float lfoRate (const float*) { return 0.0f; }"]),
    ...linearLines(model),
    `inline constexpr bool quantPath = ${model.quantiser ? "true" : "false"};`,
    `inline constexpr int quantOffsetCount = ${Math.max(1, model.quantiser?.offsets.length ?? 0)};`,
    `inline constexpr float quantOffsets[${Math.max(1, model.quantiser?.offsets.length ?? 0)}] = { ${(model.quantiser?.offsets.length ? model.quantiser.offsets : [0]).map((v) => cppNumber(Math.fround(v)) + "f").join(", ")} };`,
    ...(model.quantiser
      ? ["// quantiser path: the grid's step at the knobs (dsp/neural/quantise.py)", ...modulationCurveLines("quantStep", model.quantiser.step, model.quantiser.kinds, model.quantiser.knots)]
      : ["inline float quantStep (const float*) { return 1.0f; }"]),
    "} // namespace clonemodel",
    "",
  ];
  return { header: lines.join("\n"), params };
}
