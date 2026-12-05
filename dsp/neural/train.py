#!/usr/bin/env python3
"""
Universal clone: trains a recurrent network that maps (input sample, all knob values) to the output sample of a
plugin, from an extracted .vcprofile (`vch extract`). The network does not need to know what the plugin is.

    python train.py --data <extracted profile dir> --out <dir> [--hidden 40] [--minutes 10]

Progress, results and errors are written as JSON lines to stdout (read by clone/src/neural/workflow.ts):
  {"type": "info", "message": ...}
  {"type": "progress", "step": n, "steps": total, "loss": x}
  {"type": "result", "model": "<path>", "trainEsr": x, "validateEsr": x, ...}

Model: LSTM over [x(t), p1 … pn] → linear → + x(t) (the network learns the difference to the dry signal, so an
untrained or bypassed state passes audio through), times a level the knobs set on a logarithmic scale. Weights are exported in RTNeural's layout (model.json).
"""

import argparse
import json
import math
import os
import random
import sys
import time
import wave

import numpy as np
import torch

import cross as crosspath
import echo as echopath
import envelope as levels
import modulation as modpath
import lfo as lfopath
import quantise as quantpath
import linear as linpath
import reverb as tailpath


def emit(kind, **fields):
    print(json.dumps({"type": kind, **fields}), flush=True)


# ---- data -------------------------------------------------------------------------------------------------------


def read_wav(path):
    """32-bit float or 16/24-bit PCM WAV → float32 array (frames, channels)."""
    import soundfile  # only needed here; keeps the import error close to its cause

    data, rate = soundfile.read(path, dtype="float32", always_2d=True)
    return data, rate


def load_profile(directory):
    manifest = json.load(open(os.path.join(directory, "manifest.json")))
    parameters = json.load(open(os.path.join(directory, "parameters.json")))["parameters"]
    captures = json.load(open(os.path.join(directory, "captures.json")))["renders"]
    selected = manifest["capture"]["plan"].get("selectedParameters")
    if not selected:
        selected = [p["index"] for p in parameters if p.get("automatable", True) and not p.get("meta", False)]
    base = {p["index"]: float(p.get("value", p.get("default", 0.0))) for p in parameters}
    # controls that move in steps (positions.json, written by clone/src/neural/train.ts): the network sees the middle
    # of the position a value falls into, so it never has to learn a jump between two neighbouring values
    positions_path = os.path.join(directory, "positions.json")
    positions = {int(k): v for k, v in json.load(open(positions_path)).items()} if os.path.exists(positions_path) else {}
    xs, rate = read_wav(os.path.join(directory, "input.wav"))
    x = xs[:, 0]
    # where the test signal's segments lie (the modulation path reads the click train)
    signals_path = os.path.join(directory, "test-signals.json")
    segments = json.load(open(signals_path)).get("segments", []) if os.path.exists(signals_path) else []
    # the end of the universal signal plays noise in one input at a time (capture/src/signals.ts): the linear path
    # reads there which input reaches which output (r["yall"], data["inputs"]); everything else – the network
    # hears one input per channel – takes what comes before (r["x"], r["y"])
    alone = [seg["start"] for seg in segments if (seg.get("params") or {}).get("only")]
    cut = min(alone) if alone and xs.shape[1] >= 2 else None
    renders = []
    for r in captures:
        y, _ = read_wav(os.path.join(directory, r["file"]))
        y = y * float(r.get("scale", 1.0))  # 24-bit captures are stored scaled to their peak
        values = dict(base)
        for p in r.get("params", []):
            values[p["index"]] = float(p["value"])
        for index, pos in positions.items():
            if index in values:
                values[index] = snap(pos, values[index])
        # the capture is input length + tail; the input is padded with silence for the tail
        n = y.shape[0]
        xin = np.zeros(n, dtype=np.float32)
        xin[: min(n, x.shape[0])] = x[: min(n, x.shape[0])]
        emphasised = y[1:] - 0.85 * y[:-1]
        renders.append({
            "power": max(float((emphasised ** 2).mean()), SILENCE_POWER),
            "id": r["id"],
            "purpose": r.get("purpose", "train"),
            "label": r.get("label", r["id"]),
            "cond": np.array([values[i] for i in selected], dtype=np.float32),
            "x": xin,
            "y": y.astype(np.float32),  # (frames, channels)
        })
    # a render whose channels were identical is stored mono: every render gets as many channels as the widest
    # (master_me's phase and mono switches make some renders stereo and others not)
    channels = max(r["y"].shape[1] for r in renders)
    for r in renders:
        if r["y"].shape[1] < channels:
            r["y"] = np.repeat(r["y"][:, :1], channels, axis=1)
        if cut is not None:
            r["yall"] = r["y"]
            r["y"] = r["y"][:cut]
            r["x"] = r["x"][:cut]
            emphasised = r["y"][1:] - 0.85 * r["y"][:-1]
            r["power"] = max(float((emphasised ** 2).mean()), SILENCE_POWER)
    names = {p["index"]: p["name"] for p in parameters}
    return {"rate": rate, "selected": selected, "names": [names[i] for i in selected], "renders": renders,
            "inputs": xs if cut is not None else None,
            "positions": [positions.get(i) for i in selected], "segments": segments,
            # the plugin ran this long after its reset before the input began
            "prerollSeconds": float(manifest["capture"].get("prerollSeconds", 0.5))}


# of the click train (4 s, read by the modulation and LFO paths) the network trains on only this much where neither
# path is there: a third of the signal in clicks costs a distortion its accuracy on everything else (gxtilttone:
# 2.5 → 11 % with the clicks in the signal); 1.5 s rather than 0.5 s: a compressor learns its attack from them
# (gx_compressor, two seeds: mean 8.9 / 7.4 → 7.0 / 6.3 %, unseen 19 / 14 → 11 / 10 %; gxtilttone 2.0 → 2.4 %)
CLICKS_KEPT_SECONDS = 1.5


def trim_clicks(data, kept=CLICKS_KEPT_SECONDS):
    """cuts the click train down to CLICKS_KEPT_SECONDS in every render's input and output; True if it did"""
    clicks = next((s for s in data["segments"] if s.get("kind") == "clicks"), None)
    if clicks is None:
        return False
    keep = int(kept * data["rate"])
    start, end = clicks["start"] + keep, clicks["start"] + clicks["length"]
    if end <= start:
        return False
    for r in data["renders"]:
        r["x"] = np.concatenate([r["x"][:start], r["x"][end:]])
        r["y"] = np.concatenate([r["y"][:start], r["y"][end:]])
        if "xo" in r:
            r["xo"] = np.concatenate([r["xo"][:start], r["xo"][end:]])
        emphasised = r["y"][1:] - 0.85 * r["y"][:-1]
        r["power"] = max(float((emphasised ** 2).mean()), SILENCE_POWER)
    return True


def snap(positions, value):
    """Middle of the position a value falls into: the one whose range contains it, else the nearest (positionOf)."""
    best, distance = 0, math.inf
    for i, (lo, hi) in enumerate(positions["bounds"]):
        d = lo - value if value < lo else value - hi if value > hi else 0.0
        if d < distance:
            best, distance = i, d
    return float(positions["values"][best])


# ---- model ------------------------------------------------------------------------------------------------------


# limit of the level on the natural-log scale: ±12 = ±104 dB (the same clamp in NeuralEngine.h)
LEVEL_LIMIT = 12.0

# Output power (mean square, dBFS) below which a render counts as silent: errors are measured against at least this
# power. A setting with the volume turned down (−77 dB) otherwise makes inaudible residual noise a huge error and
# draws the training towards it. The same floor in clone/src/neural/verify.ts.
SILENCE_POWER = 10 ** (-60 / 10)

# echo path: the feedback stays below this (the same in NeuralEngine.h); film() rows: wet, feedback, two biquads
ECHO_FEEDBACK_LIMIT = 0.999
# this many batches in a row with a non-finite gradient count as a divergence: the state itself has gone bad (cheapdist
# once skipped every batch from step 1000 to the end of its six minutes)
MAX_SKIPPED = 50
ECHO_ROWS = 2 + 2 * echopath.BIQUAD_ROWS
# steps between validations at first, and the most of the time validation may take (else the interval doubles)
VALIDATION_EVERY = 500
VALIDATION_SHARE = 0.2
# windows taken from one render in a batch with the echo path: its signal over the whole render costs an FFT, so a
# batch of 32 windows from 8 renders trains five times faster than one from 32 (ZamDelay: 50 instead of 9 steps/s)
ECHO_WINDOWS_PER_RENDER = 4
# wet level the modulation path starts with
MOD_WET_START = 0.3


# the channels differ by more than this (side over mid power) in this share of the training renders: the network
# hears which channel it computes (x42 balance: gain, polarity and delay per channel; a ping-pong panner)
CHANNEL_SIDE, CHANNEL_SHARE = 1e-3, 0.1


def channels_differ(renders):
    """whether the channels of the training renders differ (beyond the stored-mono ones)"""
    if renders[0]["y"].shape[1] < 2:
        return False
    differ = 0
    for r in renders:
        left, right = r["y"][:, 0].astype(np.float64), r["y"][:, 1].astype(np.float64)
        side, mid = float(((left - right) ** 2).mean()), float(((left + right) ** 2).mean())
        differ += side > CHANNEL_SIDE * max(mid, 1e-12)
    return differ >= CHANNEL_SHARE * len(renders)


def split_channels(renders, channels):
    """
    every render as one mono render per channel, the channel (0, 1, …) as one more condition after the knobs; its
    LFO, modulation and the tail's noise stay those of the channel
    """
    out = []
    for r in renders:
        for ch in range(channels):
            s = dict(r)
            s["y"] = np.ascontiguousarray(r["y"][:, ch:ch + 1])
            if "xo" in r:
                # crosstalk (cross.py): the channel's own input as x, the other's as xo
                s["x"], s["xo"] = (r["x"], r["xo"]) if ch == 0 else (r["xo"], r["x"])
                s["input"] = ch
            s["cond"] = np.concatenate([r["cond"], np.array([ch], dtype=np.float32)])
            for key in ("mod", "lfo", "quant"):
                if key in r:
                    s[key] = r[key][ch:ch + 1]
            if "lags" in r:
                # the echo path per channel: this channel's echo time
                s["lag"] = r["lags"][ch]
            s["noiseChannel"] = ch
            emphasised = s["y"][1:, 0] - 0.85 * s["y"][:-1, 0]
            s["power"] = max(float((emphasised ** 2).mean()), SILENCE_POWER)
            out.append(s)
    return out


def merge_channels(results):
    """evaluate()'s results of the split renders back to one per render (the mean over its channels)"""
    merged = {}
    for r in results:
        m = merged.setdefault(r["id"], {"id": r["id"], "label": r["label"], "esr": [], "spectralDb": []})
        m["esr"].append(r["esr"])
        m["spectralDb"].append(r["spectralDb"])
    return [{**m, "esr": float(np.mean(m["esr"])), "spectralDb": float(np.mean(m["spectralDb"]))} for m in merged.values()]


class Model(torch.nn.Module):
    """
    y(t) = exp(level) · (dense(gamma ⊙ h(t) + beta) + dry ⊙ x(t)),  h = LSTM([x(t), knobs])
    gamma, beta, dry, level = film(knobs): the knobs scale and shift what the network computes (FiLM) and set how much
    of the dry signal passes – a level or drive control acts multiplicatively, which a plain extra input learns badly.
    `level` is a gain on a logarithmic scale: volume controls span 100 dB and more (Tal-Filter-2: −77 … +43 dB),
    which a factor linear in the knobs cannot reach – with it the network learned nothing (validation ESR 0.92).
    The knobs only change when a control moves, so the plugin computes film() per block, not per sample.
    """

    def __init__(self, conditions, hidden, outputs, film_hidden=32, use_film=True, echo=False, tail=False, envelope=False, mod=False, lfo=0, tail_width=False, cross=False):
        super().__init__()
        # a quantiser path (quantise.py): the output snapped to the plugin's grid (set after construction)
        self.quant = False
        # a stereo tail: one more row after the tail's, its width (reverb.WIDTH_ROWS)
        self.tail_width = bool(tail and tail_width)
        self.tail_count = (tailpath.ROWS + (tailpath.WIDTH_ROWS if self.tail_width else 0)) if tail else 0
        # with an LFO path (lfo.py) the LSTM also hears sin θ and cos θ of the LFO's phase, after the level followers
        self.lfo = lfo
        # with a modulation path (modulation.py) m(t), the input through the LFO-moved delay, is added to the output
        # beside the network (like the tail) with a wet level from film(): one row after all others
        self.mod = mod
        # with level followers (envelope.py) the LSTM also hears the input level over milliseconds to seconds
        self.envelope = envelope
        self.use_film = use_film
        # with an echo path (echo.py) the LSTM also hears the echo w(t), and film() sets its wet level, feedback and
        # two filters: ECHO_ROWS more rows after the level
        self.echo = echo
        # with a tail path (reverb.py) film() also sets the tail's level and decay per band and its predelay: rows after
        # those of the echo path
        self.tail = tail
        # with crosstalk (cross.py) the LSTM also hears the other channel's input, after the LFO's inputs, and film()
        # gives it a dry gain: one row after all others
        self.cross = cross
        self.lstm = torch.nn.LSTM(1 + int(echo) + (levels.FEATURES if envelope else 0) + lfo + int(cross) + conditions, hidden, batch_first=True)
        self.film1 = torch.nn.Linear(max(1, conditions), film_hidden)
        self.film2 = torch.nn.Linear(film_hidden, 2 * hidden + outputs + 1 + (ECHO_ROWS if echo else 0) + self.tail_count + int(mod) + int(cross))
        self.dense = torch.nn.Linear(hidden, outputs)
        self.hidden = hidden
        self.outputs = outputs
        # start like the plain model: LSTM output unchanged (gamma = 1, beta = 0) plus the dry signal (dry = 1) –
        # without the dry path at the start the network does not find its way (ESR 0.8 instead of 0.04)
        torch.nn.init.zeros_(self.film2.weight)
        with torch.no_grad():
            self.film2.bias.zero_()
            self.film2.bias[:hidden] = 1.0
            self.film2.bias[2 * hidden: 2 * hidden + outputs] = 1.0  # dry; the level starts at 0 dB
            if echo:
                # both echo filters start as a plain wire (b0 = 1)
                e = 2 * hidden + outputs + 1
                self.film2.bias[e + 2] = 1.0
                self.film2.bias[e + 2 + echopath.BIQUAD_ROWS] = 1.0
            if tail:
                # the tail starts quiet (−70 dB per band) and close to the direct sound (predelay ≈ 9 ms)
                t = self.tail_row()
                self.film2.bias[t: t + tailpath.BANDS] = -8.0
                self.film2.bias[t + 2 * tailpath.BANDS] = -4.0
                self.film2.bias[t + 2 * tailpath.BANDS + 1] = 1.0  # amount
            if mod:
                # a level-based loss has no slope at a wet level of 0 (an uncorrelated m only adds power ∝ wet²)
                self.film2.bias[self.mod_row()] = MOD_WET_START

    def tail_row(self):
        return 2 * self.hidden + self.outputs + 1 + (ECHO_ROWS if self.echo else 0)

    def mod_row(self):
        return self.tail_row() + self.tail_count

    def cross_row(self):
        return self.mod_row() + int(self.mod)

    def mod_wet(self, cond):
        """wet level of the modulation path, per example"""
        if cond.shape[1] == 0:
            cond = torch.zeros(cond.shape[0], 1, device=cond.device)
        return self.film2(torch.tanh(self.film1(cond)))[:, self.mod_row()]

    def tail_rows(self, cond):
        """film() rows of the tail path (reverb.controls reads them), per example"""
        if cond.shape[1] == 0:
            cond = torch.zeros(cond.shape[0], 1, device=cond.device)
        f = self.film2(torch.tanh(self.film1(cond)))
        t = self.tail_row()
        return f[:, t: t + self.tail_count]

    def film(self, cond):
        if cond.shape[1] == 0:
            cond = torch.zeros(cond.shape[0], 1, device=cond.device)
        f = self.film2(torch.tanh(self.film1(cond)))
        h, o = self.hidden, self.outputs
        level = torch.clamp(f[:, 2 * h + o: 2 * h + o + 1], -LEVEL_LIMIT, LEVEL_LIMIT)
        return f[:, :h], f[:, h: 2 * h], f[:, 2 * h: 2 * h + o], level

    def echo_controls(self, cond):
        """wet level, feedback g (|g| < 1), input and loop filter rows (echo.biquad) of the echo path, per example"""
        if cond.shape[1] == 0:
            cond = torch.zeros(cond.shape[0], 1, device=cond.device)
        f = self.film2(torch.tanh(self.film1(cond)))
        e = 2 * self.hidden + self.outputs + 1
        n = echopath.BIQUAD_ROWS
        return f[:, e], ECHO_FEEDBACK_LIMIT * torch.tanh(f[:, e + 1]), f[:, e + 2: e + 2 + n], f[:, e + 2 + n: e + 2 + 2 * n]

    def echo_signal(self, Xf, lag, cond):
        _, g, filter_in, filter_loop = self.echo_controls(cond)
        return echopath.echo_signal(Xf, lag, g, filter_in, filter_loop)

    def forward(self, x, cond, state=None, w=None, env=None):
        # x, w: (batch, time, 1), env: (batch, time, level followers + LFO inputs + the other input), cond: (batch, cond)
        c = cond.unsqueeze(1).expand(-1, x.shape[1], -1)
        inputs = [x] + ([w] if self.echo else []) + ([env] if self.envelope or self.lfo or self.cross else []) + [c]
        h, state = self.lstm(torch.cat(inputs, dim=2), state)
        if not self.use_film:
            return self.dense(h) + x, state
        gamma, beta, dry, level = self.film(cond)
        y = self.dense(gamma.unsqueeze(1) * h + beta.unsqueeze(1)) + dry.unsqueeze(1) * x
        if self.echo:
            wet = self.echo_controls(cond)[0]
            y = y + wet[:, None, None] * w
        if self.cross:
            f = self.film2(torch.tanh(self.film1(cond if cond.shape[1] else torch.zeros(cond.shape[0], 1, device=cond.device))))
            y = y + f[:, self.cross_row()][:, None, None] * env[..., -1:]
        return torch.exp(level).unsqueeze(1) * y, state


def emphasis(s):
    """First-order pre-emphasis along time (weights the highs a little, as audio losses usually do)."""
    return s[:, 1:] - 0.85 * s[:, :-1]


def esr(pred, target, power):
    """
    Error-to-signal ratio per example, normalised by the power of the whole render it comes from (`power`, batch):
    a quiet setting counts as much as a loud one (down to SILENCE_POWER), and a window of silence does not divide by zero.
    """
    err = ((emphasis(pred) - emphasis(target)) ** 2).mean(dim=(1, 2))
    return err / power


def stft_loss(pred, target):
    """Log-magnitude difference over three resolutions: catches spectral errors the sample loss averages away."""
    total = 0.0
    p = pred.reshape(-1, pred.shape[1])
    t = target.reshape(-1, target.shape[1])
    for n in (256, 1024, 4096):
        if p.shape[1] < n:
            continue
        window = torch.hann_window(n, device=p.device)
        P = torch.stft(p, n, n // 4, window=window, return_complex=True).abs()
        T = torch.stft(t, n, n // 4, window=window, return_complex=True).abs()
        total = total + (torch.log(P + 1e-5) - torch.log(T + 1e-5)).abs().mean() + ((P - T).norm() / (T.norm() + 1e-8))
    return total


# ---- training ---------------------------------------------------------------------------------------------------


def batches(renders, channels, window, warmup, batch, rng, per=1):
    """
    Random windows from random training renders; the first `warmup` samples only settle the state. `per` windows come
    from each render (the echo path computes its signal once per render and step). Also returns the renders and the
    start of every window.
    """
    length = window + warmup
    xs, ys, cs, ps, chosen, starts = [], [], [], [], [], []
    for i in range(batch):
        if i % per == 0:
            r = renders[rng.randrange(len(renders))]
            # the windows of one render share its channel (the tail path's noise differs per channel)
            ch = rng.randrange(channels)
        n = r["x"].shape[0]
        start = rng.randrange(0, max(1, n - length))
        xs.append(r["x"][start:start + length])
        ys.append(r["y"][start:start + length, ch])
        cs.append(r["cond"])
        ps.append(r["power"])
        chosen.append((r, ch))
        starts.append(start)
    return np.stack(xs)[:, :, None], np.stack(ys)[:, :, None], np.stack(cs), np.array(ps, dtype=np.float32), chosen, starts


def echo_windows(model, chosen, starts, length, per, device):
    """the echo path's signal for the windows of a batch: computed over each render once, then cut"""
    first = list(range(0, len(chosen), per))
    Xf = torch.stack([chosen[i][0]["Xf"] for i in first])
    lag = torch.tensor([chosen[i][0]["lag"] for i in first], device=device, dtype=torch.float32)
    cond = torch.from_numpy(np.stack([chosen[i][0]["cond"] for i in first])).to(device)
    w = model.echo_signal(Xf, lag, cond)
    return torch.stack([w[i // per, s:s + length] for i, s in enumerate(starts)])[:, :, None]


def tail_windows(model, chosen, starts, length, per, noise, rate, device, other=False):
    """
    the tail path's signal for the windows of a batch (each render's channel has its own noise); other: that of the
    other channel (a stereo tail's width learns from the difference)
    """
    first = list(range(0, len(chosen), per))
    Xt = torch.stack([chosen[i][0]["Xt"] for i in first])
    cond = torch.from_numpy(np.stack([chosen[i][0]["cond"] for i in first])).to(device)
    rows = model.tail_rows(cond)
    channels = [chosen[i][0].get("noiseChannel", chosen[i][1]) ^ int(other) for i in first]
    tail = tailpath.tail_signal(Xt, rows, tailpath.channel_noise(rows, noise, channels), rate)
    return torch.stack([tail[i // per, s:s + length] for i, s in enumerate(starts)])


def mod_windows(xg, chosen, starts, length):
    """the modulation path's signal for the windows of a batch (each window's channel has its own LFO phase)"""
    params = torch.from_numpy(np.stack([r["mod"][ch] for r, ch in chosen]))
    return modpath.signal(xg, params, starts, length, chosen[0][0]["modShape"])[:, :, None]


def envelope_windows(env, starts, length, device, chosen=None, lfo=False, cross=False):
    """
    the level followers for windows starting at `starts` (one array: every render has the same input; with crosstalk
    a render's own, r["env"]), then the LFO path's inputs (lfo: each window's render and channel has its own LFO),
    then the other input (cross)
    """
    parts = []
    if env is not None:
        own = [r.get("env", env) for r, _ in chosen] if chosen is not None else [env] * len(starts)
        parts.append(np.stack([e[s:s + length] for e, s in zip(own, starts)]))
    if lfo:
        parts.append(lfopath.inputs(np.stack([r["lfo"][ch] for r, ch in chosen]), starts, length))
    if cross:
        parts.append(np.stack([r["xo"][s:s + length] for (r, _), s in zip(chosen, starts)])[:, :, None])
    return torch.from_numpy(np.concatenate(parts, axis=2)).to(device)


class Streams:
    """
    Truncated backpropagation through time: every lane plays one render (one channel) from its start to its end in
    consecutive chunks, and the network's state is carried from chunk to chunk (gradients stop at the chunk
    border). The network so learns what happens over whole renders – a compressor's release, a filter ringing out –
    not only within a short window. A lane that reaches the end of its render starts the next one from silence,
    with a cleared state, exactly as the plugin starts after a reset.
    """

    def __init__(self, renders, channels, lanes, window, rng):
        self.renders, self.channels, self.window, self.rng = renders, channels, window, rng
        self.lanes = [self._new() for _ in range(lanes)]

    def _new(self):
        return {"render": self.renders[self.rng.randrange(len(self.renders))], "channel": self.rng.randrange(self.channels), "pos": 0}

    def next(self):
        """(x, y, cond, power, fresh) for the next chunk of every lane; fresh marks lanes whose state starts empty"""
        xs, ys, cs, ps, fresh, starts = [], [], [], [], [], []
        for i, lane in enumerate(self.lanes):
            if lane["pos"] + self.window > lane["render"]["x"].shape[0]:
                lane = self.lanes[i] = self._new()
            r, start = lane["render"], lane["pos"]
            fresh.append(start == 0)
            starts.append(start)
            xs.append(r["x"][start:start + self.window])
            ys.append(r["y"][start:start + self.window, lane["channel"]])
            cs.append(r["cond"])
            ps.append(r["power"])
            lane["pos"] += self.window
        return (np.stack(xs)[:, :, None], np.stack(ys)[:, :, None], np.stack(cs), np.array(ps, dtype=np.float32), np.array(fresh), starts)


@torch.no_grad()
def evaluate(model, renders, device, channels, noise=None, rate=48000, env=None, xg=None):
    """
    ESR and spectral deviation (spectralDeviationDb) over whole renders (all channels), processed in chunks with the
    state carried on; with a tail path its signal (the channel's noise) is added.
    """
    model.eval()
    results = []
    for r in renders:
        x = torch.from_numpy(r["x"]).to(device)[None, :, None]
        cond = torch.from_numpy(r["cond"]).to(device)[None]
        w = model.echo_signal(r["Xf"][None], torch.tensor([r["lag"]], device=device, dtype=torch.float32), cond)[:, :x.shape[1], None] if model.echo else None
        lstm_preds = []
        # with an LFO path every channel has its own LFO phase: the network runs once per channel
        for ch in range(channels if model.lfo else 1):
            e = envelope_windows(env if model.envelope else None, [0], x.shape[1], device, [(r, ch)], lfo=bool(model.lfo), cross=model.cross) if model.envelope or model.lfo or model.cross else None
            state = None
            outs = []
            # (cuDNN refuses very long sequences: chunks of 8192 with the state carried on give the same result)
            for i in range(0, x.shape[1], 8192):
                y, state = model(x[:, i:i + 8192].contiguous(), cond, state, w[:, i:i + 8192].contiguous() if w is not None else None,
                                 e[:, i:i + 8192].contiguous() if e is not None else None)
                outs.append(y)
            lstm_preds.append(torch.cat(outs, dim=1)[0, :, 0])
        errors, spectral, preds = [], [], []
        for ch in range(channels):
            pred = lstm_preds[ch if model.lfo else 0]
            if model.mod:
                # every channel has its own LFO phase
                pred = pred + model.mod_wet(cond)[0] * mod_windows(xg[:x.shape[1]], [(r, ch)], [0], x.shape[1])[0, :, 0]
            if model.tail:
                rows = model.tail_rows(cond)
                pred = pred + tailpath.tail_signal(r["Xt"][None], rows, tailpath.channel_noise(rows, noise, [r.get("noiseChannel", ch)]), rate)[0, :pred.shape[0]]
            if model.quant:
                pred = quantpath.snap(pred[None], r["quant"][ch][None])[0]
            target = torch.from_numpy(np.ascontiguousarray(r["y"][:, ch])).to(device)
            errors.append(float(((pred - target) ** 2).sum() / max(float((target ** 2).sum()), target.shape[0] * SILENCE_POWER)))
            spectral.append(tailpath.full_deviation(target, pred, rate))
            preds.append(pred)
        result = {"id": r["id"], "label": r["label"], "esr": float(np.mean(errors)), "spectralDb": float(np.mean(spectral))}
        if model.tail_width and channels >= 2:
            # the stereo image: the difference of the channels, phase-blind
            side = torch.from_numpy(np.ascontiguousarray(r["y"][:, 0] - r["y"][:, 1])).to(device)
            result["sideDb"] = tailpath.full_deviation(side, preds[0] - preds[1], rate)
        results.append(result)
    model.train()
    return results


def export(model, meta, path, echo_model=None, rate=48000, mod_model=None, lfo_model=None, quant_model=None):
    """Weights in RTNeural's layout: LSTM W (in×4h), U (h×4h), b (4h, input + recurrent bias), gate order i f g o."""
    lstm, dense = model.lstm, model.dense
    hidden = lstm.hidden_size
    data = {
        **meta,
        "hidden": hidden,
        "inputs": lstm.input_size,
        "outputs": dense.out_features,
        "lstm": {
            "W": lstm.weight_ih_l0.detach().cpu().numpy().T.tolist(),
            "U": lstm.weight_hh_l0.detach().cpu().numpy().T.tolist(),
            "b": (lstm.bias_ih_l0 + lstm.bias_hh_l0).detach().cpu().numpy().tolist(),
        },
        "dense": {
            "W": dense.weight.detach().cpu().numpy().tolist(),
            "b": dense.bias.detach().cpu().numpy().tolist(),
        },
        # film(knobs) = film2(tanh(film1(knobs))) → [gamma (hidden), beta (hidden), dry (outputs), level (1)]
        "film": {
            "W1": model.film1.weight.detach().cpu().numpy().tolist(),
            "b1": model.film1.bias.detach().cpu().numpy().tolist(),
            "W2": model.film2.weight.detach().cpu().numpy().tolist(),
            "b2": model.film2.bias.detach().cpu().numpy().tolist(),
        },
    }
    if echo_model is not None:
        # time model (echo.py), and where film() puts wet, feedback and the filters: rows 2·hidden + outputs + 1 … (ECHO_ROWS of them)
        data["echo"] = {**echo_model, "feedbackLimit": ECHO_FEEDBACK_LIMIT, "poleLimit": echopath.POLE_LIMIT, "peakPoints": echopath.PEAK_POINTS}
    if mod_model is not None:
        # LFO models (modulation.py); m(t) is added to the output with film()'s last row as its wet level
        data["modulation"] = mod_model
    if lfo_model is not None:
        # the LFO (lfo.py): sin θ, cos θ as LSTM inputs after the level followers, before the knobs
        data["lfo"] = lfo_model
    if model.cross:
        # crosstalk (cross.py): the other input is the LSTM's input after the LFO's, its dry gain film()'s last row
        data["cross"] = True
    if quant_model is not None:
        # the grid the output is snapped to (quantise.py): its step over the knobs, an offset per channel
        data["quantiser"] = quant_model
    if model.envelope:
        # level followers: LSTM inputs after x (and the echo path's w), before the knobs
        data["envelope"] = {**levels.describe(rate), "features": levels.FEATURES}
    if model.tail:
        data["tail"] = {"seconds": tailpath.TAIL_SECONDS, "bands": tailpath.BAND_CENTRES, "decayRange": list(tailpath.DECAY_RANGE),
                        "predelayMax": tailpath.PREDELAY_MAX, "onsetSeconds": tailpath.ONSET_SECONDS,
                        # a linear amount on the whole tail (the last row); models from before have none
                        "amount": True,
                        # a stereo tail's width as one more row after the amount (reverb.WIDTH_ROWS); models from before have none
                        "width": model.tail_width}
    with open(path, "w") as f:
        json.dump(data, f)


def linear_result(args, data, lin_model, channels, train, validate, device):
    """the linear path alone: no network to train – its errors, and a model.json with an untrained network beside it
    (the plugin template compiles one; the clone does not run it)"""
    started = time.time()

    def results(renders):
        out = []
        stereo = lin_model.get("stereo")
        for r in renders:
            pred = linpath.render(r, data["inputs"] if stereo else None)
            errors, spectral = [], []
            for ch in range(channels):
                target = (r["yall"] if stereo else r["y"])[:, ch].astype(np.float64)
                errors.append(float(((pred[:, ch] - target) ** 2).sum() / max(float((target ** 2).sum()), target.shape[0] * SILENCE_POWER)))
                spectral.append(tailpath.full_deviation(torch.from_numpy(target.astype(np.float32)).to(device), torch.from_numpy(pred[:, ch].astype(np.float32)).to(device), data["rate"]))
            out.append({"id": r["id"], "label": r["label"], "esr": float(np.mean(errors)), "spectralDb": float(np.mean(spectral))})
        return out

    train_results, validate_results = results(train), results(validate)
    model = Model(len(data["selected"]), args.hidden, 1).to(device)
    path = os.path.join(args.out, "model.json")
    export(model, {"sampleRate": data["rate"], "parameters": data["selected"], "names": data["names"], "positions": data["positions"],
                   "channelCondition": False, "linear": lin_model}, path)
    if os.environ.get("VCH_NEURAL_DEBUG"):
        for r in sorted(train_results + validate_results, key=lambda r: r["esr"]):
            emit("info", message=f"{r['id']} {r['label']}: ESR {r['esr']:.4f} spectrum {r['spectralDb']:.2f} dB")
    emit("result", model=path, steps=0, seconds=round(time.time() - started),
         trainEsr=float(np.mean([r["esr"] for r in train_results])),
         validateEsr=float(np.mean([r["esr"] for r in validate_results])) if validate_results else None,
         validateMedianEsr=float(np.median([r["esr"] for r in validate_results])) if validate_results else None,
         trainSpectralDb=float(np.mean([r["spectralDb"] for r in train_results])),
         validateSpectralDb=float(np.mean([r["spectralDb"] for r in validate_results])) if validate_results else None,
         validateSideDb=None,
         worst=sorted(validate_results or train_results, key=lambda r: -r["esr"])[:5])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--hidden", type=int, default=40)
    parser.add_argument("--minutes", type=float, default=10.0, help="training time budget")
    parser.add_argument("--steps", type=int, default=0, help="fixed number of steps instead of the time budget")
    parser.add_argument("--batch", type=int, default=32)
    parser.add_argument("--window", type=int, default=4096)
    parser.add_argument("--warmup", type=int, default=1024)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--lr", type=float, default=2e-3)
    parser.add_argument("--decay", type=float, default=0.0, help="AdamW weight decay (0: plain Adam)")
    parser.add_argument("--stft", type=float, default=0.0, help="weight of the multi-resolution STFT loss")
    parser.add_argument("--mode", default="windows", help="stream: whole renders in consecutive chunks (state carried); windows: random short windows")
    parser.add_argument("--film", type=int, default=1, help="0: knobs only as extra inputs (no FiLM)")
    parser.add_argument("--loss", default="render", help="render: ESR per render power; batch: ESR over the batch")
    parser.add_argument("--echo", type=int, default=1, help="0: no echo path even where the renders show one")
    parser.add_argument("--tail", type=int, default=1, help="0: no tail path even where the renders keep a reverb tail")
    parser.add_argument("--envelope", type=int, default=1, help="0: no level followers as inputs")
    parser.add_argument("--lfo", type=int, default=1, help="0: no LFO path (an LFO's phase as inputs)")
    parser.add_argument("--trim-clicks", type=int, default=1, help="0: train on the whole click train even without a modulation or LFO path")
    parser.add_argument("--clicks-kept", type=float, default=CLICKS_KEPT_SECONDS, help="seconds of the click train kept for training where it is cut")
    parser.add_argument("--cross", type=int, default=1, help="0: each channel hears its own input only, even where outputs answer the other input")
    parser.add_argument("--quantise", type=int, default=1, help="0: no quantiser path even where the output lies on a grid")
    parser.add_argument("--width", type=int, default=1, help="0: a stereo tail without its width (two unrelated noises)")
    parser.add_argument("--channels", type=int, default=1, help="0: one network for all channels even where they differ")
    parser.add_argument("--modulation", type=int, default=1, help="0: no modulation path even where the clicks show an LFO-moved delay")
    parser.add_argument("--linear", type=int, default=1, help="0: no linear path even where the output is the input at a few gains and delays")
    args = parser.parse_args()

    os.makedirs(args.out, exist_ok=True)
    torch.manual_seed(args.seed)
    rng = random.Random(args.seed)
    device = "cuda" if torch.cuda.is_available() else "cpu"
    emit("info", message=f"Training on {torch.cuda.get_device_name(0) if device == 'cuda' else 'CPU (no CUDA device – slow)'}")

    data = load_profile(args.data)
    channels = data["renders"][0]["y"].shape[1]
    train = [r for r in data["renders"] if r["purpose"] != "validate"]
    validate = [r for r in data["renders"] if r["purpose"] == "validate"]
    emit("info", message=f"{len(train)} training and {len(validate)} validation renders, {len(data['selected'])} controls ({', '.join(data['names'])}), {channels} channel(s)")

    lin_model = linpath.analyse(data, json.load(open(os.path.join(args.data, "parameters.json")))["parameters"], emit) if args.linear else None
    if lin_model is not None:
        linear_result(args, data, lin_model, channels, train, validate, device)
        return

    # (an echo per channel needs the network to hear the channel)
    echo_model = echopath.analyse(data, json.load(open(os.path.join(args.data, "parameters.json")))["parameters"], emit, per_channel=bool(args.channels)) if args.echo else None
    if echo_model is not None:
        echopath.spectra(data["renders"], device)
        if args.mode == "stream":
            emit("info", message="the echo path trains on windows, not streams")
            args.mode = "windows"
    # both can be there (a delay into a reverb): a delay's echoes alone rarely pass the tail check (ZamDelay: 6 of 51
    # sampled renders, a fifth needed), a delay into a reverb does (20 of 51)
    tail = bool(args.tail) and tailpath.analyse(data, emit)
    noise = None
    if tail:
        noise = torch.from_numpy(tailpath.band_noise(data["rate"], channels)).to(device)
        for r in data["renders"]:
            # the tail's own spectrum of the input (a longer FFT than the echo path's Xf)
            r["Xt"] = torch.fft.rfft(torch.from_numpy(r["x"]).to(device), tailpath.NFFT)
        if args.mode == "stream":
            emit("info", message="the tail path trains on windows, not streams")
            args.mode = "windows"
    mod_model = modpath.analyse(data, json.load(open(os.path.join(args.data, "parameters.json")))["parameters"], data["segments"], emit) if args.modulation else None
    xg = None
    if mod_model is not None:
        longest = max((r["x"] for r in data["renders"]), key=lambda v: v.shape[0])
        xg = torch.from_numpy(longest).to(device)
        if args.mode == "stream":
            emit("info", message="the modulation path trains on windows, not streams")
            args.mode = "windows"
    lfo_model = None
    if args.lfo and mod_model is None:
        lfo_model = lfopath.analyse(data, json.load(open(os.path.join(args.data, "parameters.json")))["parameters"], data["segments"], emit)
        if lfo_model is not None and args.mode == "stream":
            emit("info", message="the LFO path trains on windows, not streams")
            args.mode = "windows"
    # an output that answers the other input (cross.py): the network trains on the whole signal and hears both inputs
    # (not beside an echo, tail or modulation path: they compute one signal from one input for both channels)
    crossed = crosspath.detect(data, train) if args.cross else 0.0
    cross = crossed >= crosspath.MIN_SHARE
    # an echo path that explains only a minority of the renders gives way to crosstalk (mda Stereo, a Haas delay
    # between the channels: echo path in 65 of 251 renders 21.7 % → crosstalk 17.9 %, sound 3.2 → 1.5 dB)
    if cross and echo_model is not None and echo_model["share"] < crosspath.ECHO_GIVES_WAY and not tail and mod_model is None:
        emit("info", message=f"crosstalk instead of the echo path: an output answers the other input in {crossed:.0%} of the training renders, the echo curve explains {echo_model['share']:.0%}")
        echo_model = None
    if echo_model is not None:
        echo_model.pop("share", None)
    if cross and (echo_model is not None or tail or mod_model is not None):
        emit("info", message=f"no crosstalk path beside the echo, tail or modulation path (an output answers the other input in {crossed:.0%} of the training renders)")
        cross = False
    if cross:
        crosspath.use_full_signal(data)
        emit("info", message=f"crosstalk: an output answers the other input in {crossed:.0%} of the training renders – each channel's network hears both inputs")
        if args.mode == "stream":
            emit("info", message="the crosstalk path trains on windows, not streams")
            args.mode = "windows"
    if args.trim_clicks and mod_model is None and lfo_model is None and trim_clicks(data, args.clicks_kept):
        # the input changed: the spectra of the echo and tail paths again
        if echo_model is not None:
            echopath.spectra(data["renders"], device)
        if tail:
            for r in data["renders"]:
                r["Xt"] = torch.fft.rfft(torch.from_numpy(r["x"]).to(device), tailpath.NFFT)
    quant_model = quantpath.analyse(data, json.load(open(os.path.join(args.data, "parameters.json")))["parameters"], emit) if args.quantise else None
    if quant_model is not None and args.mode == "stream":
        emit("info", message="the quantiser path trains on windows, not streams")
        args.mode = "windows"
    env, env_other = None, None
    if args.envelope:
        longest = max(data["renders"], key=lambda r: r["x"].shape[0])
        env = levels.features(longest["x"], data["rate"])
        # with crosstalk the channels' own inputs differ: the level followers of each
        env_other = levels.features(longest["xo"], data["rate"]) if cross else None
    # the channels differ (not only by an LFO's phase, which the paths give per channel): one network that hears
    # which channel it computes, trained on every channel as a render of its own
    # (not with a tail: a reverb's channels differ by its decorrelated tail, which the tail's noise and width give)
    channel_condition = cross or (bool(args.channels) and ((not tail and channels_differ(train)) or (echo_model is not None and "channels" in echo_model)))
    if channel_condition:
        emit("info", message=f"the channels differ: the network hears which of the {channels} it computes")
        train, validate = split_channels(train, channels), split_channels(validate, channels)
        channels = 1
        if env_other is not None:
            for r in train + validate:
                r["env"] = env if r["input"] == 0 else env_other
    model = Model(len(data["selected"]) + int(channel_condition), args.hidden, 1, use_film=bool(args.film), echo=echo_model is not None, tail=tail,
                  envelope=env is not None, mod=mod_model is not None, lfo=lfopath.INPUTS if lfo_model is not None else 0,
                  tail_width=tail and channels >= 2 and bool(args.width), cross=cross).to(device)
    model.quant = quant_model is not None
    rate = data["rate"]
    optimiser = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.decay)
    started = time.time()
    budget = args.minutes * 60
    step, best, best_state = 0, math.inf, None
    # validation plays whole renders one by one: with split channels and crosstalk's longer signal it took as long as
    # the steps between (Bandisto: 10500 instead of 18500 steps in 6 min) – its interval doubles while it takes more
    # than VALIDATION_SHARE of the time
    every, since = VALIDATION_EVERY, time.time()
    # last state with a finite loss, and a factor on the learning rate that halves after every divergence
    good_state, lr_scale, resets = {k: v.detach().clone() for k, v in model.state_dict().items()}, 1.0, 0
    skipped = 0
    total = args.steps or None
    streams = Streams(train, channels, args.batch, args.window // 2, rng) if args.mode == "stream" else None
    state = None
    while True:
        elapsed = time.time() - started
        if (total and step >= total) or (not total and elapsed >= budget):
            break
        # learning rate falls over the run (cosine over the time or step budget)
        progress = step / total if total else elapsed / budget
        for group in optimiser.param_groups:
            group["lr"] = lr_scale * args.lr * (0.05 + 0.95 * 0.5 * (1 + math.cos(math.pi * min(1.0, progress))))
        if streams is not None:
            x, y, c, power, fresh, starts = streams.next()
            e = envelope_windows(env, starts, x.shape[1], device) if model.envelope else None
            x, y, c, power = (torch.from_numpy(a).to(device) for a in (x, y, c, power))
            if state is not None:
                # lanes that start a new render begin with an empty state; the rest continue (without gradients)
                keep = torch.from_numpy(~fresh).to(device).float()[None, :, None]
                state = tuple((s * keep).detach() for s in state)
            pred, state = model(x, c, state, None, e)
            p, t = pred, y
        else:
            per = ECHO_WINDOWS_PER_RENDER if model.echo or model.tail else 1
            x, y, c, power, chosen, starts = batches(train, channels, args.window, args.warmup, args.batch, rng, per)
            x, y, c, power = (torch.from_numpy(a).to(device) for a in (x, y, c, power))
            w = echo_windows(model, chosen, starts, x.shape[1], per, device) if model.echo else None
            e = envelope_windows(env if model.envelope else None, starts, x.shape[1], device, chosen, lfo=bool(model.lfo), cross=model.cross) if model.envelope or model.lfo or model.cross else None
            pred, _ = model(x, c, None, w, e)
            p, t = pred[:, args.warmup:], y[:, args.warmup:]
            if model.quant:
                # the output snapped to the plugin's grid (straight through)
                p = quantpath.snap(p[..., 0], np.stack([r["quant"][ch] for r, ch in chosen]))[..., None]
        base = esr(p, t, power).mean() if args.loss == "render" else ((emphasis(p) - emphasis(t)) ** 2).sum() / ((emphasis(t) ** 2).sum() + 1e-8)
        loss = base + (args.stft * stft_loss(p[..., 0], t[..., 0]) if args.stft > 0 else 0.0)
        if (model.tail or model.mod) and streams is None:
            # the tail and the modulated delay learn phase-blind, on top of what the LSTM already gives (held fixed for
            # this term)
            extra = p[..., 0].detach()
            if model.tail:
                tail_here = tail_windows(model, chosen, starts, x.shape[1], per, noise, rate, device)[:, args.warmup:]
                extra = extra + tail_here
            if model.mod:
                extra = extra + model.mod_wet(c)[:, None] * mod_windows(xg, chosen, starts, x.shape[1])[:, args.warmup:, 0]
            loss = loss + tailpath.LOSS_WEIGHT * tailpath.deviation(t[..., 0], extra, rate).mean()
            if model.tail_width:
                # the stereo tail's width: the difference of the channels, phase-blind (the network's part is the same
                # in both channels)
                tail_there = tail_windows(model, chosen, starts, x.shape[1], per, noise, rate, device, other=True)[:, args.warmup:]
                there = torch.from_numpy(np.stack([r["y"][s:s + x.shape[1], 1 - ch] for (r, ch), s in zip(chosen, starts)])).to(device)[:, args.warmup:]
                loss = loss + tailpath.LOSS_WEIGHT * tailpath.deviation(t[..., 0] - there, tail_here - tail_there, rate).mean()
        if not torch.isfinite(loss) or skipped >= MAX_SKIPPED:
            # diverged: back to the last good state with half the learning rate (a fresh optimiser state too)
            resets += 1
            if resets > 8:
                if best_state is None:
                    raise RuntimeError("training keeps diverging")
                # keeps diverging late in the run: stop and keep the best network so far instead of losing the run
                emit("info", message=f"step {step}: training keeps diverging, stopping with the best state so far")
                break
            model.load_state_dict(good_state)
            optimiser = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.decay)
            state = None
            skipped = 0
            lr_scale *= 0.5
            emit("info", message=f"step {step}: training diverged, continuing from the last good state with a lower learning rate")
            continue
        optimiser.zero_grad()
        loss.backward()
        # a non-finite gradient would turn the weights into NaN even after clipping: skip that batch
        if not torch.isfinite(torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)):
            optimiser.zero_grad()
            skipped += 1
            continue
        skipped = 0
        optimiser.step()
        step += 1
        if step % 200 == 0:
            good_state = {k: v.detach().clone() for k, v in model.state_dict().items()}
        if step % 50 == 0:
            emit("progress", step=step, steps=total or 0, seconds=round(elapsed), budget=round(budget), loss=float(loss))
        if step % every == 0 and validate:
            checking = time.time()
            checked = evaluate(model, validate, device, channels, noise, rate, env, xg)
            if time.time() - checking > VALIDATION_SHARE * (time.time() - since):
                every *= 2
            since = time.time()
            # with a tail or a modulated delay the sample error does not see whether they are right: the spectral
            # deviation decides
            score = float(np.mean([v["spectralDb" if model.tail or model.mod else "esr"] + 0.5 * v.get("sideDb", 0.0) for v in checked]))
            if score < best:
                best, best_state = score, {k: v.detach().clone() for k, v in model.state_dict().items()}
            emit("validation", step=step, seconds=round(elapsed), esr=float(np.mean([v["esr"] for v in checked])), spectralDb=float(np.mean([v["spectralDb"] for v in checked])),
                 **({"sideDb": float(np.mean([v["sideDb"] for v in checked]))} if model.tail_width else {}))

    if best_state is not None:
        final = float(np.mean([v["spectralDb" if model.tail or model.mod else "esr"] + 0.5 * v.get("sideDb", 0.0) for v in evaluate(model, validate, device, channels, noise, rate, env, xg)]))
        if not final <= best:  # (also when the last state gives NaN)
            model.load_state_dict(best_state)
    train_results = evaluate(model, train, device, channels, noise, rate, env, xg)
    validate_results = evaluate(model, validate, device, channels, noise, rate, env, xg)
    if channel_condition:
        train_results, validate_results = merge_channels(train_results), merge_channels(validate_results)
    path = os.path.join(args.out, "model.json")
    export(model, {"sampleRate": data["rate"], "parameters": data["selected"], "names": data["names"], "positions": data["positions"],
                   # the channel (0, 1) as the last condition after the knobs
                   "channelCondition": channel_condition}, path, echo_model, data["rate"], mod_model, lfo_model, quant_model)
    if os.environ.get("VCH_NEURAL_DEBUG"):
        for r in sorted(train_results + validate_results, key=lambda r: r["esr"]):
            emit("info", message=f"{r['id']} {r['label']}: ESR {r['esr']:.4f} spectrum {r['spectralDb']:.2f} dB")
    emit("result", model=path, steps=step, seconds=round(time.time() - started),
         trainEsr=float(np.mean([r["esr"] for r in train_results])),
         validateEsr=float(np.mean([r["esr"] for r in validate_results])) if validate_results else None,
         validateMedianEsr=float(np.median([r["esr"] for r in validate_results])) if validate_results else None,
         trainSpectralDb=float(np.mean([r["spectralDb"] for r in train_results])),
         validateSpectralDb=float(np.mean([r["spectralDb"] for r in validate_results])) if validate_results else None,
         validateSideDb=float(np.mean([r["sideDb"] for r in validate_results])) if validate_results and model.tail_width else None,
         worst=sorted(validate_results or train_results, key=lambda r: -r["esr"])[:5])


if __name__ == "__main__":
    try:
        main()
    except Exception as error:  # reported to the workflow instead of a bare traceback
        emit("error", message=f"{type(error).__name__}: {error}")
        raise
