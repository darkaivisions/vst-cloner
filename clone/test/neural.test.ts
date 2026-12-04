import { test } from "node:test";
import assert from "node:assert/strict";
import type { Parameter } from "@vst-cloner/profile";
import { DEFAULT_PLAN, KEEP_SILENT_SHARE, neuralSegmentSpecs, silentToReplace } from "@vst-cloner/capture";
import { MAX_NEURAL_CONTROLS, NEURAL_SURVEY_POINTS, neuralControls, neuralRenderCounts, neuralSurvey, outputPositions, planNeural, replaceNeural } from "../src/neural/plan.ts";
import { generateNeuralHeader, type NeuralModel } from "../src/neural/codegen.ts";
import { formatNeuralVerify, neuralReportVerdict, neuralVerdict, spectralVerdict } from "../src/neural/workflow.ts";
import { median } from "../src/neural/verify.ts";

const parameter = (index: number, name: string, extra: Partial<Parameter> = {}): Parameter => ({
  index, id: String(index), name, default: 0.5, numSteps: 0x7fffffff, discrete: false, boolean: false, automatable: true, ...extra,
});

test("universal plan: every setting moves all controls, the cross-check uses settings of its own", () => {
  const parameters = [parameter(0, "Drive"), parameter(1, "Mode", { discrete: true, numSteps: 3 }), parameter(2, "Bypass"), parameter(3, "Meter", { meta: true })];
  const plan = planNeural(parameters, { ...DEFAULT_PLAN });
  assert.deepEqual(plan.selected.map((p) => p.index), [0, 1]);
  const counts = neuralRenderCounts(2);
  assert.equal(plan.renders.length, 1 + counts.train + counts.validate);
  assert.equal(plan.renders[0]!.kind, "default");
  const random = plan.renders.filter((r) => r.kind === "random");
  for (const r of random) assert.deepEqual(r.params.map((p) => p.index), [0, 1]);
  // discrete controls take one of their steps
  for (const r of random) assert.ok([0, 0.5, 1].includes(r.params[1]!.value));
  const key = (r: (typeof random)[number]) => r.params.map((p) => p.value.toFixed(6)).join(",");
  const train = new Set(random.filter((r) => r.purpose === "train").map(key));
  assert.ok(random.filter((r) => r.purpose === "validate").every((r) => !train.has(key(r))));
  // same seed, same plan
  assert.deepEqual(planNeural(parameters, { ...DEFAULT_PLAN }).renders, plan.renders);
});

test("universal capture: silent settings beyond a tenth per purpose get new random ones, the rest is unchanged", () => {
  const parameters = [parameter(0, "Input gain"), parameter(1, "Gate threshold")];
  const plan = planNeural(parameters, { ...DEFAULT_PLAN }, { train: 20, validate: 10 });
  // every random render silent but the first training one; the default setting is never replaced
  const peaks = new Map(plan.renders.map((r, i) => [r.id, r.kind === "default" || i === 1 ? 0.5 : 1e-5]));
  const { replace, kept } = silentToReplace(plan.renders, peaks);
  assert.equal(kept, Math.ceil(KEEP_SILENT_SHARE * 20) + Math.ceil(KEEP_SILENT_SHARE * 10));
  assert.equal(replace.length, 19 + 10 - kept);
  assert.ok(replace.every((r) => r.kind === "random"));
  // the first silent ones in plan order stay
  assert.ok(!replace.some((r) => r.id === plan.renders[2]!.id));
  const fresh = replaceNeural(parameters, { ...DEFAULT_PLAN }, replace, 1);
  assert.deepEqual(fresh.map((r) => [r.id, r.purpose, r.label]), replace.map((r) => [r.id, r.purpose, r.label]));
  assert.ok(fresh.every((r, i) => r.params.map((p) => p.index).join() === "0,1" && r.params.some((p, k) => p.value !== replace[i]!.params[k]!.value)));
  // another round gives other settings; the same round the same ones
  assert.notDeepEqual(replaceNeural(parameters, { ...DEFAULT_PLAN }, replace, 2), fresh);
  assert.deepEqual(replaceNeural(parameters, { ...DEFAULT_PLAN }, replace, 1), fresh);
  // nothing silent, nothing to do
  assert.equal(silentToReplace(plan.renders, new Map()).replace.length, 0);
});

test("universal plan: the number of controls is capped, more controls get more settings", () => {
  const many = Array.from({ length: 40 }, (_, i) => parameter(i, `P${i}`));
  assert.equal(neuralControls(many).length, MAX_NEURAL_CONTROLS);
  assert.ok(neuralRenderCounts(8).train > neuralRenderCounts(1).train);
  assert.ok(neuralRenderCounts(100).train <= 800);
});

test("universal plan: a plugin with more controls than the network follows keeps the ones that change the sound most", () => {
  const n = MAX_NEURAL_CONTROLS + 6;
  const many = [...Array.from({ length: n - 1 }, (_, i) => parameter(i, `P${i}`)), parameter(n - 1, "Mode", { discrete: true, numSteps: 3 })];
  const survey = neuralSurvey(many, { ...DEFAULT_PLAN })!;
  // continuous controls at every survey point, the selector at its three steps, the initial state last
  assert.equal(survey.renders.length, (n - 1) * NEURAL_SURVEY_POINTS + 3 + 1);
  assert.deepEqual(survey.renders.at(-1), []);
  // the sound: the initial state's output, the first six controls inert, the rest (and the selector) acting
  const base = Float32Array.from({ length: 256 }, (_, i) => Math.sin(i * 0.3));
  const outputs = survey.renders.map((values) => {
    const set = values[0];
    const acts = set !== undefined && set.index >= 6 && set.value > 0;
    return acts ? base.map((x) => x * (1 + set.index / 10)) : base;
  });
  const effects = survey.effects!(outputs);
  assert.equal(effects.length, n);
  const chosen = neuralControls(many, { ...DEFAULT_PLAN, effects }).map((p) => p.index);
  assert.equal(chosen.length, MAX_NEURAL_CONTROLS);
  assert.ok(chosen.every((i) => i >= 6));
  assert.ok(chosen.includes(n - 1));
  // a phase switch for one channel: the channels against each other – marked, and followed (the network hears which
  // channel it computes)
  const right = survey.renders.map((values) => {
    const set = values[0];
    return set?.index === n - 1 && set.value === 1 ? base.map((x) => -x) : base;
  });
  const split = survey.effects!(outputs, right);
  assert.deepEqual(split.filter((e) => e.opposed).map((e) => e.index), [n - 1]);
  assert.ok(neuralControls(many, { ...DEFAULT_PLAN, effects: split }).some((p) => p.index === n - 1));
  // without a survey: the first ones
  assert.deepEqual(neuralControls(many).map((p) => p.index), Array.from({ length: MAX_NEURAL_CONTROLS }, (_, i) => i));
});

test("universal survey: a control reported as continuous that moves in steps is found, a continuous one is not", () => {
  const xs = Array.from({ length: NEURAL_SURVEY_POINTS }, (_, i) => i / (NEURAL_SURVEY_POINTS - 1));
  const signal = (gain: number) => Float32Array.from({ length: 256 }, (_, i) => gain * Math.sin(i * 0.3));
  // a selector with three positions: below 0.3, up to 0.6, above
  const selector = xs.map((x) => signal(x < 0.3 ? 1 : x <= 0.6 ? 0.2 : 3));
  const found = outputPositions(xs, selector)!;
  assert.equal(found.values.length, 3);
  assert.ok(found.bounds[0]![1] < 0.3 && found.bounds[1]![0] >= 0.3 && found.bounds[2]![0] > 0.6);
  // a gain knob, also with a flat stretch at the bottom where it is off
  assert.equal(outputPositions(xs, xs.map((x) => signal(0.1 + x))), undefined);
  assert.equal(outputPositions(xs, xs.map((x) => signal(Math.max(0, x - 0.3)))), undefined);
  // the survey sets each continuous control at every point; the plan then picks positions at random
  const parameters = [parameter(0, "Type"), parameter(1, "Mode", { discrete: true, numSteps: 3 })];
  const survey = neuralSurvey(parameters, { ...DEFAULT_PLAN })!;
  // the selector's three steps and the initial state come after the continuous control's points
  assert.equal(survey.renders.length, NEURAL_SURVEY_POINTS + 3 + 1);
  const steps = survey.evaluate(selector, new Float32Array(256), 48000);
  assert.deepEqual(steps.map((s) => s.index), [0]);
  const plan = planNeural(parameters, { ...DEFAULT_PLAN, steps });
  const types = new Set(plan.renders.filter((r) => r.kind === "random").map((r) => r.params[0]!.value));
  assert.deepEqual([...types].sort(), [...steps[0]!.values].sort());
});

test("universal clone header: weights in the engine's layout, conditioning inputs mapped to clone parameters", () => {
  const H = 2;
  const model: NeuralModel = {
    sampleRate: 48000, parameters: [3], names: ["Drive"], hidden: H, inputs: 2, outputs: 1,
    lstm: {
      W: [[1, 2, 3, 4, 5, 6, 7, 8], [10, 20, 30, 40, 50, 60, 70, 80]],
      U: [[0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8], [1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8]],
      b: [0, 0, 0, 0, 0, 0, 0, 0],
    },
    dense: { W: [[0.5, -0.5]], b: [0.25] },
    film: { W1: [[1], [2]], b1: [0, 0], W2: [[1, 0], [0, 1], [1, 1], [0, 0], [0.5, 0.5]], b2: [1, 1, 0, 0, 1] },
  };
  const { header, params } = generateNeuralHeader(model, [parameter(3, "Drive")], "Test");
  assert.equal(params.length, 1);
  assert.match(header, /hidden = 2;/);
  assert.match(header, /numConditions = 1;/);
  assert.match(header, /conditionParams\[1\] = \{ 0 \}/);
  assert.match(header, /lstmWx\[8\] = \{ 1\.0, 2\.0, 3\.0/);
  assert.match(header, /lstmWc\[8\] = \{ 10\.0, 20\.0/);
  // U stays hidden-major: the weights of h0 to all gates, then those of h1
  assert.match(header, /lstmU\[16\] = \{ 0\.10000000149011\d*, 0\.20000000298023\d*/);
  assert.match(header, /filmW2\[10\]/);
  // a model from before the level row keeps 0 dB; one with it switches the gain on
  assert.match(header, /filmLevel = false;/);
  const leveled = generateNeuralHeader({ ...model, film: { ...model.film, W2: [...model.film.W2, [0.1, 0.1]], b2: [...model.film.b2, 0] } }, [parameter(3, "Drive")], "Test");
  assert.match(leveled.header, /filmLevel = true;/);
  // a stepped control is snapped to the middle of its position before the network sees it
  assert.match(header, /snapCondition \(int condition, float value\)\n\{\n    \(void\) condition;/);
  const stepped = generateNeuralHeader({ ...model, positions: [{ values: [0.1, 0.6], bounds: [[0, 0.2], [0.5, 1]] }] }, [parameter(3, "Drive")], "Test");
  assert.match(stepped.header, /case 0:[\s\S]*mid\[\] = \{ 0\.10000000149011\d*f, 0\.60000002384185\d*f \}[\s\S]*snapPosition \(lo, hi, mid, 2, value\)/);
  assert.throws(() => generateNeuralHeader({ ...model, film: { ...model.film, W2: model.film.W2.slice(1) } }, [parameter(3, "Drive")], "Test"), /FiLM output/);
  assert.throws(() => generateNeuralHeader({ ...model, parameters: [3, 4] }, [parameter(3, "Drive"), parameter(4, "Tone")], "Test"), /LSTM input weights/);
  assert.match(header, /echoPath = false;/);
});

test("universal clone with an echo path: the echo is a second input, its time a curve per control", () => {
  const H = 2;
  const row = (v: number) => new Array(4 * H).fill(v);
  const filmRows = 2 * H + 1 + 1 + 12;
  const model: NeuralModel = {
    sampleRate: 48000, parameters: [3, 4], names: ["Time", "Mode"], hidden: H, inputs: 4, outputs: 1,
    lstm: { W: [row(1), row(7), row(10), row(20)], U: [row(0), row(0)], b: row(0) },
    dense: { W: [[0.5, -0.5]], b: [0] },
    film: { W1: [[1, 0]], b1: [0], W2: Array.from({ length: filmRows }, () => [0]), b2: new Array(filmRows).fill(0) },
    // constant + 3 knots for Time (the first left out) + 2 positions for Mode (the first left out): 1 + 2 + 1 weights
    echo: { scale: "linear", kinds: [null, [0, 1]], knots: 3, weights: [100, 50, 200, 4800], maxLag: 5000, feedbackLimit: 0.999, poleLimit: 0.995, peakPoints: 512 },
  };
  const parameters = [parameter(3, "Time"), parameter(4, "Mode", { discrete: true, numSteps: 2 })];
  const { header } = generateNeuralHeader(model, parameters, "Test");
  assert.match(header, /echoPath = true;/);
  assert.match(header, /lstmWe\[8\] = \{ 7\.0/);
  assert.match(header, /lstmWc\[16\] = \{ 10\.0/);
  assert.match(header, /echoMaxLag = 5000;/);
  assert.match(header, /curve\[3\] = \{ 0\.0f, 50\.0f, 200\.0f \}/);
  assert.match(header, /value\[2\] = \{ 0\.0f, 4800\.0f \}/);
  assert.match(header, /return sum;/);
  assert.match(generateNeuralHeader({ ...model, echo: { ...model.echo!, scale: "log" } }, parameters, "Test").header, /return std::exp/);
  assert.throws(() => generateNeuralHeader({ ...model, echo: { ...model.echo!, weights: [1, 2] } }, parameters, "Test"), /echo time model/);
  assert.throws(() => generateNeuralHeader({ ...model, film: { ...model.film, W2: model.film.W2.slice(1), b2: model.film.b2.slice(1) } }, parameters, "Test"), /FiLM output/);
});

test("universal clone with level followers: their inputs sit between the sample and the knobs", () => {
  const H = 2;
  const row = (v: number) => new Array(4 * H).fill(v);
  const model: NeuralModel = {
    sampleRate: 48000, parameters: [3], names: ["Release"], hidden: H, inputs: 4, outputs: 1,
    lstm: { W: [row(1), row(5), row(6), row(10)], U: [row(0), row(0)], b: row(0) },
    dense: { W: [[0.5, -0.5]], b: [0] },
    film: { W1: [[1], [2]], b1: [0, 0], W2: [[1, 0], [0, 1], [1, 1], [0, 0], [0.5, 0.5], [0, 0]], b2: [1, 1, 0, 0, 1, 0] },
    envelope: { peakDecayDb: [0.01], rmsSmooth: [0.001], offsetDb: 60, scaleDb: 30, floorDb: -120, features: 2 },
  };
  const parameters = [parameter(3, "Release")];
  const { header } = generateNeuralHeader(model, parameters, "Test");
  assert.match(header, /envelopeFeatures = 2;/);
  assert.match(header, /envelopePeakDecayDb\[1\] = \{ 0\.01 \}/);
  assert.match(header, /lstmWenv\[16\] = \{ 5\.0, 5\.0, 5\.0, 5\.0, 5\.0, 5\.0, 5\.0, 5\.0, 6\.0/);
  assert.match(header, /lstmWc\[8\] = \{ 10\.0/);
  // a model without followers keeps a zero row the engine never reads
  const plain = generateNeuralHeader({ ...model, envelope: undefined, lstm: { ...model.lstm, W: [row(1), row(10)] } }, parameters, "Test").header;
  assert.match(plain, /envelopeFeatures = 0;/);
  assert.throws(() => generateNeuralHeader({ ...model, envelope: { ...model.envelope!, features: 3 } }, parameters, "Test"), /level followers/);
});

test("universal clone with a tail path: newer models carry a linear amount on the whole tail", () => {
  const H = 2;
  const filmRows = 2 * H + 1 + 1 + 21;
  const model: NeuralModel = {
    sampleRate: 48000, parameters: [3], names: ["Gain"], hidden: H, inputs: 2, outputs: 1,
    lstm: { W: [new Array(4 * H).fill(1), new Array(4 * H).fill(2)], U: [new Array(4 * H).fill(0), new Array(4 * H).fill(0)], b: new Array(4 * H).fill(0) },
    dense: { W: [[0.5, -0.5]], b: [0] },
    film: { W1: [[1]], b1: [0], W2: Array.from({ length: filmRows }, () => [0]), b2: new Array(filmRows).fill(0) },
    tail: { seconds: 6, bands: Array.from({ length: 10 }, (_, i) => 31.25 * 2 ** i), decayRange: [0.003, 5], predelayMax: 0.5, onsetSeconds: 0.0005 },
  };
  const parameters = [parameter(3, "Gain")];
  const old = generateNeuralHeader(model, parameters, "Test").header;
  assert.match(old, /tailPath = true;/);
  assert.match(old, /tailRowCount = 21;/);
  assert.match(old, /tailAmount = false;/);
  const rows = Array.from({ length: filmRows + 1 }, () => [0]);
  const amount = generateNeuralHeader({ ...model, film: { ...model.film, W2: rows, b2: new Array(filmRows + 1).fill(0) }, tail: { ...model.tail!, amount: true } }, parameters, "Test").header;
  assert.match(amount, /tailRowCount = 22;/);
  assert.match(amount, /tailAmount = true;/);
  // the row count must match
  assert.throws(() => generateNeuralHeader({ ...model, tail: { ...model.tail!, amount: true } }, parameters, "Test"), /FiLM output/);
  // a stereo tail's width: one more row after the amount
  assert.match(amount, /tailWidth = false;/);
  const wide = generateNeuralHeader({ ...model, film: { ...model.film, W2: [...rows, [0]], b2: new Array(filmRows + 2).fill(0) }, tail: { ...model.tail!, amount: true, width: true } }, parameters, "Test").header;
  assert.match(wide, /tailRowCount = 23;/);
  assert.match(wide, /tailWidth = true;/);
  assert.throws(() => generateNeuralHeader({ ...model, tail: { ...model.tail!, width: true } }, parameters, "Test"), /width row needs the amount row/);
});

test("universal clone with a modulation path: LFO curves over the knobs, a wet row after all others", () => {
  const H = 2;
  const filmRows = 2 * H + 1 + 1 + 1;
  const knots = 24;
  // centre: constant 480 samples; depth: log scale, the log of the second knob; rate: linear in the first knob
  const curve = (constant: number, at: Record<number, number> = {}) => {
    const weights = new Array(1 + 2 * (knots - 1) + 2).fill(0);
    weights[0] = constant;
    for (const [k, v] of Object.entries(at)) weights[Number(k)] = v;
    return weights;
  };
  const model: NeuralModel = {
    sampleRate: 48000, parameters: [1, 3], names: ["Depth", "Freq"], hidden: H, inputs: 3, outputs: 1,
    lstm: { W: [new Array(4 * H).fill(1), new Array(4 * H).fill(2), new Array(4 * H).fill(3)], U: [new Array(4 * H).fill(0), new Array(4 * H).fill(0)], b: new Array(4 * H).fill(0) },
    dense: { W: [[0.5, -0.5]], b: [0] },
    film: { W1: [[1, 0]], b1: [0], W2: Array.from({ length: filmRows }, () => [0]), b2: new Array(filmRows).fill(0) },
    modulation: {
      kinds: [null, null], knots,
      centre: { scale: "linear", weights: curve(480) },
      depth: { scale: "log", weights: curve(Math.log(10), { [1 + 2 * (knots - 1)]: 1 }) },
      rate: { scale: "linear", weights: curve(0.1, { [knots - 1 + knots - 1]: 9.9 }) },
      phases: [0, 1.5708], lead: 24324, afterReset: 324, maxDelay: 1000,
    },
  };
  const parameters = [parameter(1, "Depth"), parameter(3, "Freq")];
  const { header } = generateNeuralHeader(model, parameters, "Test");
  assert.match(header, /modPath = true;/);
  assert.match(header, /modTriangle = false;/);
  // no feedback (a model from before it, or null): a stub returning 0; with one, its curve
  assert.match(header, /modFeedbackPath = false;/);
  assert.match(header, /inline float modFeedback \(const float\*\) \{ return 0\.0f; \}/);
  const fed = generateNeuralHeader({ ...model, modulation: { ...model.modulation!, feedback: { scale: "linear", weights: curve(0.25) } } }, parameters, "Test").header;
  assert.match(fed, /modFeedbackPath = true;/);
  assert.match(fed, /inline float modFeedback \(const float\* knobs\)\n\{\n    float sum = 0\.25f;/);
  assert.match(generateNeuralHeader({ ...model, modulation: { ...model.modulation!, feedback: null } }, parameters, "Test").header, /modFeedbackPath = false;/);
  // a product of two controls: one more weight after the logarithms
  const product = generateNeuralHeader({ ...model, modulation: { ...model.modulation!, feedback: { scale: "linear", weights: [...curve(0.25), -1.5], products: [[0, 1]] } } }, parameters, "Test").header;
  assert.match(product, /inline float modFeedback[^}]*sum \+= -1\.5f \* knobs\[0\] \* knobs\[1\];/);
  assert.throws(() => generateNeuralHeader({ ...model, modulation: { ...model.modulation!, feedback: { scale: "linear", weights: curve(0.25), products: [[0, 1]] } } }, parameters, "Test"), /modFeedback has \d+ weights/);
  assert.throws(() => generateNeuralHeader({ ...model, modulation: { ...model.modulation!, feedback: { scale: "linear", weights: [...curve(0.25), 1], products: [[0, 5]] } } }, parameters, "Test"), /product of controls 0 and 5/);
  assert.match(generateNeuralHeader({ ...model, modulation: { ...model.modulation!, shape: "triangle" } }, parameters, "Test").header, /modTriangle = true;/);
  assert.match(header, /modMaxDelay = 1000;/);
  assert.match(header, /modPhases\[2\] = \{ 0\.0, 1\.5708 \}/);
  assert.match(header, /modAfterReset = 324\.0;/);
  // the depth is the exponential of its log feature; a control that takes no part leaves no curve behind
  assert.match(header, /inline float modDepth[^}]*std::log \(std::max \(knobs\[0\], 0\.001f\)\)/);
  assert.match(header, /inline float modCentre \(const float\* knobs\)\n\{\n    float sum = 480\.0f;\n    return sum;/);
  assert.match(header, /inline float modRate[^]*curve\[24\][^]*knobs\[1\]/);
  // the film rows include the wet level; a model without the row is refused
  assert.throws(() => generateNeuralHeader({ ...model, film: { ...model.film, W2: model.film.W2.slice(1), b2: model.film.b2.slice(1) } }, parameters, "Test"), /FiLM output/);
  assert.throws(() => generateNeuralHeader({ ...model, modulation: { ...model.modulation!, rate: { scale: "linear", weights: [1] } } }, parameters, "Test"), /modRate has 1 weights/);
  const plain = generateNeuralHeader({ ...model, modulation: undefined, film: { ...model.film, W2: model.film.W2.slice(1), b2: model.film.b2.slice(1) } }, parameters, "Test").header;
  assert.match(plain, /modPath = false;/);
});

test("universal clone with an LFO path: sin and cos of its phase as LSTM inputs before the knobs, its rate a curve", () => {
  const H = 2;
  const knots = 24;
  const curve = (constant: number) => {
    const weights = new Array(1 + 2 * (knots - 1) + 2).fill(0);
    weights[0] = constant;
    return weights;
  };
  const row = (v: number) => new Array(4 * H).fill(v);
  const model: NeuralModel = {
    sampleRate: 48000, parameters: [1, 3], names: ["Mix", "Speed"], hidden: H, inputs: 5, outputs: 1,
    // x, sin, cos, then the two knobs
    lstm: { W: [row(1), row(7), row(8), row(2), row(3)], U: [row(0), row(0)], b: row(0) },
    dense: { W: [[0.5, -0.5]], b: [0] },
    film: { W1: [[1, 0]], b1: [0], W2: Array.from({ length: 2 * H + 1 + 1 }, () => [0]), b2: new Array(2 * H + 1 + 1).fill(0) },
    lfo: { feature: "lag1", inputs: 2, kinds: [null, null], knots, rate: { scale: "linear", weights: curve(4.5) }, phases: [0.25], lead: 24338, afterReset: 338, lowestHz: 0.25 },
  };
  const parameters = [parameter(1, "Mix"), parameter(3, "Speed")];
  const { header } = generateNeuralHeader(model, parameters, "Test");
  assert.match(header, /lfoInputs = 2;/);
  assert.match(header, /lfoAfterReset = 338\.0;/);
  assert.match(header, /lfoLowestHz = 0\.25;/);
  assert.match(header, /lfoPhases\[1\] = \{ 0\.25 \}/);
  assert.match(header, /inline float lfoRate \(const float\* knobs\)\n\{\n    float sum = 4\.5f;/);
  // the sin and cos rows sit with the level followers, the knobs after them
  assert.match(header, /lstmWenv\[16\] = \{ 7\.0, 7\.0, 7\.0, 7\.0, 7\.0, 7\.0, 7\.0, 7\.0, 8\.0/);
  assert.match(header, /lstmWc\[16\] = \{ 2\.0/);
  assert.throws(() => generateNeuralHeader({ ...model, lfo: undefined }, parameters, "Test"), /LSTM input weights are 5×8, expected 3×8/);
  const plain = generateNeuralHeader({ ...model, lfo: undefined, inputs: 3, lstm: { ...model.lstm, W: [row(1), row(2), row(3)] } }, parameters, "Test").header;
  assert.match(plain, /lfoInputs = 0;/);
  assert.match(plain, /lfoLowestHz = 0\.0;/);
  assert.match(plain, /inline float lfoRate \(const float\*\) \{ return 0\.0f; \}/);
});

test("universal clone whose channels differ: the channel is one more condition after the knobs", () => {
  const H = 2;
  const row = (v: number) => new Array(4 * H).fill(v);
  const model: NeuralModel = {
    sampleRate: 48000, parameters: [1], names: ["Balance"], hidden: H, inputs: 3, outputs: 1, channelCondition: true,
    // x, the knob, the channel
    lstm: { W: [row(1), row(2), row(9)], U: [row(0), row(0)], b: row(0) },
    dense: { W: [[0.5, -0.5]], b: [0] },
    film: { W1: [[1, 4]], b1: [0], W2: Array.from({ length: 2 * H + 1 + 1 }, () => [0]), b2: new Array(2 * H + 1 + 1).fill(0) },
  };
  const parameters = [parameter(1, "Balance")];
  const { header } = generateNeuralHeader(model, parameters, "Test");
  assert.match(header, /numConditions = 2;/);
  assert.match(header, /numKnobs = 1;/);
  assert.match(header, /channelCondition = true;/);
  // only the knob maps to a clone parameter; the channel's weights follow the knob's
  assert.match(header, /conditionParams\[1\] = \{ 0 \}/);
  assert.match(header, /lstmWc\[16\] = \{ 2\.0, 2\.0, 2\.0, 2\.0, 2\.0, 2\.0, 2\.0, 2\.0, 9\.0/);
  assert.throws(() => generateNeuralHeader({ ...model, channelCondition: false }, parameters, "Test"), /LSTM input weights are 3×8, expected 2×8/);
  const plain = generateNeuralHeader({ ...model, channelCondition: undefined, inputs: 2, lstm: { ...model.lstm, W: [row(1), row(2)] }, film: { ...model.film, W1: [[1]] } }, parameters, "Test").header;
  assert.match(plain, /channelCondition = false;/);
  assert.match(plain, /numConditions = 1;/);
});

test("universal clone with crosstalk: the other input is the LSTM's last input before the knobs, its dry gain film()'s last row", () => {
  const H = 2;
  const row = (v: number) => new Array(4 * H).fill(v);
  const model: NeuralModel = {
    sampleRate: 48000, parameters: [1], names: ["Width"], hidden: H, inputs: 4, outputs: 1, channelCondition: true, cross: true,
    // x, the other input, the knob, the channel
    lstm: { W: [row(1), row(6), row(2), row(9)], U: [row(0), row(0)], b: row(0) },
    dense: { W: [[0.5, -0.5]], b: [0] },
    // gamma, beta, dry, level, then the other input's dry gain
    film: { W1: [[1, 4]], b1: [0], W2: Array.from({ length: 2 * H + 1 + 1 + 1 }, () => [0]), b2: new Array(2 * H + 1 + 1 + 1).fill(0) },
  };
  const parameters = [parameter(1, "Width")];
  const { header } = generateNeuralHeader(model, parameters, "Test");
  assert.match(header, /crossInputs = 1;/);
  assert.match(header, /lstmWenv\[8\] = \{ 6\.0/);
  assert.match(header, /lstmWc\[16\] = \{ 2\.0, 2\.0, 2\.0, 2\.0, 2\.0, 2\.0, 2\.0, 2\.0, 9\.0/);
  // the dry gain's row is counted
  assert.throws(() => generateNeuralHeader({ ...model, film: { ...model.film, W2: model.film.W2.slice(1), b2: model.film.b2.slice(1) } }, parameters, "Test"), /FiLM output has 6 rows, expected 7/);
  const plain = generateNeuralHeader({ ...model, cross: undefined, inputs: 3, lstm: { ...model.lstm, W: [row(1), row(2), row(9)] }, film: { ...model.film, W2: model.film.W2.slice(1), b2: model.film.b2.slice(1) } }, parameters, "Test").header;
  assert.match(plain, /crossInputs = 0;/);
});

test("universal clone with a quantiser path: the grid's step a curve over the knobs, an offset per channel", () => {
  const H = 2;
  const knots = 24;
  const row = (v: number) => new Array(4 * H).fill(v);
  const step = new Array(1 + (knots - 1) + 1).fill(0);
  step[0] = -2.5;
  const model: NeuralModel = {
    sampleRate: 48000, parameters: [0], names: ["resolution"], hidden: H, inputs: 2, outputs: 1,
    lstm: { W: [row(1), row(2)], U: [row(0), row(0)], b: row(0) },
    dense: { W: [[0.5, -0.5]], b: [0] },
    film: { W1: [[1]], b1: [0], W2: Array.from({ length: 2 * H + 1 + 1 }, () => [0]), b2: new Array(2 * H + 1 + 1).fill(0) },
    quantiser: { kinds: [null], knots, step: { scale: "log", weights: step }, offsets: [0, 0.5] },
  };
  const parameters = [parameter(0, "resolution")];
  const { header } = generateNeuralHeader(model, parameters, "Test");
  assert.match(header, /quantPath = true;/);
  assert.match(header, /quantOffsets\[2\] = \{ 0\.0f, 0\.5f \}/);
  assert.match(header, /inline float quantStep \(const float\* knobs\)\n\{\n    float sum = -2\.5f;/);
  assert.throws(() => generateNeuralHeader({ ...model, quantiser: { ...model.quantiser!, step: { scale: "log", weights: [1] } } }, parameters, "Test"), /quantStep has 1 weights/);
  const plain = generateNeuralHeader({ ...model, quantiser: undefined }, parameters, "Test").header;
  assert.match(plain, /quantPath = false;/);
  assert.match(plain, /inline float quantStep \(const float\*\) \{ return 1\.0f; \}/);
});

test("universal clone with a linear path: gains and delays over the knobs, a sign per switch combination", () => {
  const H = 2;
  const knots = 24;
  const row = (v: number) => new Array(4 * H).fill(v);
  // a continuous delay knob (knots + 2 features) and a switch with 2 positions (1 feature)
  const delay = new Array(1 + knots + 2).fill(0);
  delay[knots + 2] = 2000;
  const model: NeuralModel = {
    sampleRate: 48000, parameters: [0, 1], names: ["Delay", "Invert"], hidden: H, inputs: 3, outputs: 1,
    lstm: { W: [row(1), row(2), row(3)], U: [row(0), row(0)], b: row(0) },
    dense: { W: [[0.5, -0.5]], b: [0] },
    film: { W1: [[1, 1]], b1: [0], W2: Array.from({ length: 2 * H + 1 + 1 }, () => [0]), b2: new Array(2 * H + 1 + 1).fill(0) },
    linear: {
      kinds: [null, [0, 1]], knots, logFloor: 1e-3, sources: 1, channels: 2, inputs: [-1], maxDelay: 2000,
      delays: [{ groups: [[0]], weights: delay }],
      // left: log gain 0.5 plus the product of the delay's features with the switch's; right: a constant
      gains: [[{ groups: [[0, 1]], weights: [0.5, ...new Array(knots + 2).fill(0.25)], signs: [1, -1] }], [{ groups: [], weights: [0], signs: [0, 1] }]],
    },
  };
  const parameters = [parameter(0, "Delay"), parameter(1, "Invert")];
  const { header } = generateNeuralHeader(model, parameters, "Test");
  assert.match(header, /linearPath = true;/);
  assert.match(header, /linearSources = 1, linearChannels = 2, linearKnots = 24, linearMaxPositions = 2, linearMaxDelay = 2000;/);
  assert.match(header, /linearKind\[2\] = \{ 0, 2 \}/);
  assert.match(header, /linearPositions\[2\]\[2\] = \{ \{ 0\.0f \}, \{ 0\.0f, 1\.0f \} \}/);
  assert.match(header, /linearInputs\[1\] = \{ -1 \}/);
  // models: the delay, then the gains channel by channel
  assert.match(header, /linearWeightStart\[4\] = \{ 0, 27, 54, 55 \}/);
  assert.match(header, /linearGroups\[5\] = \{ 1, 0, 2, 0, 1 \}/);
  assert.match(header, /linearGroupCount\[4\] = \{ 1, 1, 0, 0 \}/);
  assert.match(header, /linearSigns\[4\] = \{ 1, -1, 0, 1 \}/);
  assert.match(header, /linearSignStart\[2\] = \{ 0, 2 \}/);
  assert.throws(() => generateNeuralHeader({ ...model, linear: { ...model.linear!, delays: [{ groups: [[0]], weights: [1] }] } }, parameters, "Test"), /linear model 0 has 1 weights, expected 27/);
  assert.throws(() => generateNeuralHeader({ ...model, linear: { ...model.linear!, gains: [model.linear!.gains[0]!] } }, parameters, "Test"), /not 2 channels × 1 sources/);
  assert.throws(() => generateNeuralHeader({ ...model, linear: { ...model.linear!, gains: [[{ ...model.linear!.gains[0]![0]!, signs: [1] }], model.linear!.gains[1]!] } }, parameters, "Test"), /1 signs, expected 2 combinations/);
  const plain = generateNeuralHeader({ ...model, linear: undefined }, parameters, "Test").header;
  assert.match(plain, /linearPath = false;/);
});

test("universal clone with an echo time per channel: the channel after the knobs picks the curve", () => {
  const H = 2;
  const knots = 24;
  const row = (v: number) => new Array(4 * H).fill(v);
  const curve = (c: number) => [c, ...new Array(knots - 1).fill(0)];
  const rows = 2 * H + 1 + 1 + 12;
  const model: NeuralModel = {
    sampleRate: 48000, parameters: [0], names: ["Time"], hidden: H, inputs: 4, outputs: 1, channelCondition: true,
    // x, the echo, the knob, the channel
    lstm: { W: [row(1), row(2), row(3), row(4)], U: [row(0), row(0)], b: row(0) },
    dense: { W: [[0.5, -0.5]], b: [0] },
    film: { W1: [[1, 1]], b1: [0], W2: Array.from({ length: rows }, () => [0]), b2: new Array(rows).fill(0) },
    echo: { scale: "linear", kinds: [null], knots, weights: curve(100), maxLag: 9000, feedbackLimit: 0.999, poleLimit: 0.995, peakPoints: 512,
            channels: [{ scale: "linear", weights: curve(100) }, { scale: "log", weights: curve(5) }] },
  };
  const parameters = [parameter(0, "Time")];
  const { header } = generateNeuralHeader(model, parameters, "Test");
  assert.match(header, /inline float echoLagChannel0 \(const float\* knobs\)\n\{\n    float sum = 100\.0f;/);
  assert.match(header, /inline float echoLagChannel1 \(const float\* knobs\)\n\{\n    float sum = 5\.0f;/);
  assert.match(header, /const int channel = std::clamp \(\(int\) std::lround \(knobs\[1\]\), 0, 1\);/);
  assert.throws(() => generateNeuralHeader({ ...model, channelCondition: false, inputs: 3, lstm: { ...model.lstm, W: [row(1), row(2), row(3)] }, film: { ...model.film, W1: [[1]] } }, parameters, "Test"), /echo time per channel needs the channel/);
});

test("the universal test signal ends with a train of clicks that traces an LFO", () => {
  const specs = neuralSegmentSpecs(48000);
  const clicks = specs.find((s) => s.kind === "clicks");
  assert.ok(clicks);
  assert.equal(clicks.params?.periodSeconds, 0.02);
  assert.ok(clicks.seconds >= 1);
});

test("a clone with a modulated delay is judged by how it sounds as well", () => {
  const report = { clone: "x", renders: 2, esr: 0.3, median: 0.27, outliers: 0, spectralDb: { mean: 1.6, median: 1.5 }, worst: [], settings: [] };
  assert.equal(neuralReportVerdict({ ...report, phaseBlind: true }), spectralVerdict(1.5));
});

test("a clone with a reverb tail is judged by how it sounds, not sample by sample", () => {
  assert.equal(spectralVerdict(0.9), "excellent");
  assert.equal(spectralVerdict(2.8), "good");
  assert.equal(spectralVerdict(9.7), "inaccurate");
  const report = { clone: "x", renders: 2, esr: 1.2, median: 0.9, outliers: 2, spectralDb: { mean: 3.1, median: 2.8 }, worst: [], settings: [] };
  assert.equal(neuralReportVerdict(report), "inaccurate");
  assert.equal(neuralReportVerdict({ ...report, phaseBlind: true }), "good");
  const text = formatNeuralVerify({ ...report, phaseBlind: true, validateSpectralDb: 3.4, worst: [{ label: "setting 7", esr: 2.5, spectralDb: 6.1 }] }).join("\n");
  assert.match(text, /sound off by 2\.80 dB in the typical setting – good/);
  assert.match(text, /mean 3\.10 dB\n  of which unseen combinations: 3\.40 dB/);
  assert.match(text, /setting 7: 6\.10 dB/);
  // the error sample by sample is only a side note
  assert.doesNotMatch(text, /mean [\d.]+ %/);
});

test("universal clone rating: thresholds on the error share", () => {
  assert.equal(neuralVerdict(0.005), "excellent");
  assert.equal(neuralVerdict(0.04), "good");
  assert.equal(neuralVerdict(0.5), "inaccurate");
});

test("the verdict follows the typical setting, the mean and the outliers are reported", () => {
  assert.equal(median([0.3, 0.01, 0.02]), 0.02);
  assert.equal(median([0.01, 0.02, 0.03, 10]), 0.025);
  const report = { clone: "x", renders: 4, esr: 2.5, median: 0.025, outliers: 1, worst: [{ label: "setting 3", esr: 10 }], settings: [] };
  assert.equal(neuralReportVerdict(report), "very good");
  assert.equal(neuralReportVerdict({ esr: 0.2 }), "inaccurate");
  const text = formatNeuralVerify(report).join("\n");
  assert.match(text, /typical setting 2\.50 %/);
  assert.match(text, /mean 250\.0 % \(4\.0 dB\); 1 setting off by half the signal or more/);
});
