import type { CaptureRender, Parameter } from "@vst-cloner/profile";
import { buildTable, parameterSteps, stepIndex, tableRange, tableValue, textDecimals } from "../eq/mapping.ts";
import type { CloneParam } from "../eq/params.ts";

const slug = (name: string) => name.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "") || "param";

/**
 * Plugin parameters of a dynamics clone: every parameter the model depends on, with the original's name,
 * display table (normalised ↔ physical) and options. The normalised values equal the original's, so the
 * model tables (indexed by normalised values) apply directly.
 */
export function dynamicsCloneParameters(
  model: { tables: { index: number }[]; variants?: { index: number; tables: { index: number }[] }[] },
  parameters: Parameter[],
  renders: CaptureRender[] = [],
): CloneParam[] {
  const byIndex = new Map(parameters.map((p) => [p.index, p]));
  const used = new Set<string>();
  // also the parameters only the models for switch positions depend on, and the switches themselves
  const indices = new Set(model.tables.map((t) => t.index));
  for (const variant of model.variants ?? []) {
    indices.add(variant.index);
    for (const t of variant.tables) indices.add(t.index);
  }
  return [...indices].map((index) => ({ index })).map((table) => {
    const p = byIndex.get(table.index)!;
    let id = slug(p.name);
    while (used.has(id)) id += "_";
    used.add(id);
    const norm = p.value ?? p.default;

    if (p.discrete && p.numSteps >= 2 && p.numSteps <= 64) {
      const texts = [...(p.texts ?? [])].sort((a, b) => a.value - b.value);
      const choices = texts.length === p.numSteps ? texts.map((t) => t.text) : Array.from({ length: p.numSteps }, (_, i) => String(i));
      const index = Math.round(norm * (p.numSteps - 1));
      if (p.numSteps === 2 && p.boolean) return { id, name: p.name, original: p.index, kind: "toggle", defaultValue: index };
      return { id, name: p.name, original: p.index, kind: "choice", defaultValue: index, choices };
    }

    // switches and menus that the original reports as continuous (value-text plateaus)
    const steps = parameterSteps(p);
    if (steps && !p.discrete) {
      const index = stepIndex(steps, norm);
      const stepValues = steps.values;
      if (steps.labels.length === 2 && steps.labels.every((l) => /^(off|on)$/i.test(l.trim())) && /^off$/i.test(steps.labels[0]!.trim())) {
        return { id, name: p.name, original: p.index, kind: "toggle", defaultValue: index, stepValues };
      }
      return { id, name: p.name, original: p.index, kind: "choice", defaultValue: index, choices: steps.labels, stepValues };
    }

    const label = p.label?.trim() ?? "";
    const value = buildTable(p, renders);
    // equal neighbours (rounded display texts) do not break monotonicity
    const direction = value ? Math.sign(value.points[value.points.length - 1]![1] - value.points[0]![1]) : 0;
    const monotonic = value && direction !== 0 && value.points.every((pt, i, all) => i === 0 || Math.sign(pt[1] - all[i - 1]![1]) !== -direction);
    if (value && monotonic) {
      const [lo, hi] = tableRange(value);
      // strictly monotonic: the host stores a parameter as its value and reads it back as tableNorm(value) – where two
      // neighbours share a value (rounded texts) that lands on the first of them, so the clone heard another setting
      // than the original was given (x42 balance: a delay a sample short in 27 of 433 settings)
      const points = value.points.filter((pt, i, all) => i === 0 || pt[1] !== all[i - 1]![1]);
      return {
        id, name: p.name, original: p.index, kind: "continuous",
        defaultValue: Math.min(hi, Math.max(lo, tableValue(value, norm))),
        points, log: value.log, unit: value.unit || label,
        ...(textDecimals(p) !== undefined ? { decimals: textDecimals(p)! } : {}),
      };
    }
    return {
      id, name: p.name, original: p.index, kind: "continuous", defaultValue: norm, points: [[0, 0], [1, 1]], unit: label,
      ...(textDecimals(p) !== undefined ? { decimals: textDecimals(p)! } : {}),
    };
  });
}

/**
 * Normalised clone value for a normalised value of the original (the clone's normalised values equal the
 * original's, except for switches and menus the original reports as continuous).
 */
export function cloneValue(param: CloneParam, original: Parameter | undefined, value: number): number {
  if (!param.stepValues || !original) return value;
  const steps = parameterSteps(original);
  if (!steps) return value;
  return stepIndex(steps, value) / Math.max(param.stepValues.length - 1, 1);
}

/** Value of the original that the clone's model actually uses for it (the middle of a switch/menu step). */
export function modelValue(param: CloneParam, original: Parameter | undefined, value: number): number {
  if (!param.stepValues || !original) return value;
  const steps = parameterSteps(original);
  return steps ? param.stepValues[stepIndex(steps, value)] ?? value : value;
}
