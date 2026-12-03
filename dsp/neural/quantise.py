"""
Quantiser path of the universal clone: an output that only takes values on a grid (a bitcrusher at few bits). An LSTM
learns hard steps badly – it rounds them off (MaBitcrush: 10 % error) – while snapping its output to the plugin's grid
gives them back exactly wherever the network lands within half a step of the right value.

The grid of a render's channel is read off its output: few distinct values whose spacings are whole multiples of the
smallest, y = Δ · (k + o) with an offset o of the grid (MaBitcrush: 0 on the left, ½ on the right). The step Δ follows
the knobs through a curve as the modulation path's (modulation.py, log scale), the offset is one per channel. The
network learns the output as before; its output is then snapped to the grid in training (straight through: the
gradient passes as if not snapped), in evaluation and in the clone (NeuralEngine.h).
"""

import math

import numpy as np
import torch

import echo as echopath
import modulation as modpath

# a grid has at most this many distinct values in a render (12 bits over ±1), at least 2
MAX_LEVELS = 4096
# spacings are whole multiples of the smallest within this share of it
TOL_MULTIPLE = 0.02
# values are compared rounded to this (float32 output)
DECIMALS = 6
# the step's curve must explain a render within this share of it
TOL_STEP = 0.01
# the path is used when this share of the training renders (and this many) have a grid the curve explains
MIN_SHARE, MIN_RENDERS = 0.5, 16


def grid(y):
    """(step Δ, offset o in [0, 1)) of the grid one channel's output lies on, or None"""
    u = np.unique(np.round(y.astype(np.float64), DECIMALS))
    if len(u) < 2 or len(u) > MAX_LEVELS:
        return None
    d = np.diff(u)
    step = float(d.min())
    if step <= 10 ** -(DECIMALS - 1):
        return None
    multiples = d / step
    if np.abs(multiples - np.round(multiples)).max() > TOL_MULTIPLE:
        return None
    # the grid's offset: where its points lie between whole steps (the mean over all values, on the circle)
    angle = np.angle(np.exp(2j * math.pi * u / step).mean())
    return step, float((angle / (2 * math.pi)) % 1.0)


def analyse(data, parameters, emit):
    """
    Finds a grid in the outputs of a loaded profile. Returns the model (the step's curve, an offset per channel) and
    sets r["quant"] (channels × [Δ, o]) on every render, or None.
    """
    renders = data["renders"]
    if not data["selected"]:
        return None
    channels = renders[0]["y"].shape[1]
    train = [i for i, r in enumerate(renders) if r["purpose"] != "validate"]
    rows = []
    for i in train:
        found = [grid(renders[i]["y"][:, ch]) for ch in range(channels)]
        if all(f is not None for f in found) and max(f[0] for f in found) - min(f[0] for f in found) < TOL_STEP * found[0][0]:
            rows.append((i, found))
    needed = max(MIN_RENDERS, MIN_SHARE * len(train))
    if len(rows) < needed:
        if len(rows) >= MIN_RENDERS // 2:
            emit("info", message=f"no quantiser path: an output on a grid in only {len(rows)} of {len(train)} training renders")
        return None
    kinds = echopath.control_kinds(data["selected"], parameters, data["positions"])
    cond = np.stack([renders[i]["cond"] for i, _ in rows])
    steps = np.array([f[0][0] for _, f in rows])
    found = modpath.fit_curve(cond, steps, kinds, np.ones(len(rows), dtype=bool), TOL_STEP * steps, scales=("log", "linear"))
    if found is None or found[2].sum() < needed:
        emit("info", message=f"no quantiser path: the grid's step follows the controls in only {0 if found is None else int(found[2].sum())} of {len(train)} training renders")
        return None
    scale, weights, explained = found
    offsets = []
    for ch in range(channels):
        z = sum(np.exp(2j * math.pi * f[ch][1]) for (_, f), e in zip(rows, explained) if e)
        offsets.append(float((np.angle(z) / (2 * math.pi)) % 1.0))
    every = modpath.evaluate(modpath.features(np.stack([r["cond"] for r in renders]), kinds), scale, weights)
    for r, step in zip(renders, every):
        r["quant"] = np.array([[max(float(step), 1e-6), o] for o in offsets], dtype=np.float64)
    emit("info", message=(f"quantiser path: the output lies on a grid of {steps.min():.3g} … {steps.max():.3g} that follows the controls in "
                          f"{int(explained.sum())} of {len(train)} training renders (offsets {', '.join(f'{o:.2f}' for o in offsets)})"))
    return {"kinds": kinds, "knots": echopath.KNOTS, "step": {"scale": scale, "weights": [float(v) for v in weights]}, "offsets": offsets}


def snap(y, quant):
    """y (B, T) snapped to each example's grid: quant (B, 2) [Δ, o] – straight through (the gradient of y itself)"""
    q = torch.as_tensor(quant, device=y.device, dtype=y.dtype)
    step, offset = q[:, :1], q[:, 1:2]
    snapped = step * (torch.round(y / step - offset) + offset)
    return y + (snapped - y).detach()
