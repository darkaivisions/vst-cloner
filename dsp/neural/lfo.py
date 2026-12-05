"""
LFO path of the universal clone: an effect whose filter or gain an LFO moves (phaser, tremolo, auto-wah on an LFO).
An LSTM cannot tell where an LFO stands from the input alone; it averages over the sweep (gx_phaser: the notches
smeared into a flat response).

The clicks at the end of the neural test signal (capture/src/signals.ts) show the effect's answer every 20 ms. A
scalar feature of every answer – its correlation from one sample to the next (where its notches stand), or its
energy (a tremolo's gain) – rises and falls with the LFO: a sine fitted to it gives rate and phase per render and
channel, the feature that most renders show this way the plugin's. The rate follows the knobs through a curve as
the modulation path's (modulation.py), the phase is ψ(channel) + ω · lead with one lead for all renders. The network
then hears sin θ and cos θ of the LFO's phase θ(t) = ω t + phase as two more inputs after the level followers and
learns what the LFO does with them; the clone runs the same LFO from its reset (NeuralEngine.h).

A delay moved by an LFO (chorus, flanger) is the modulation path's: this one is only looked for without it.
"""

import math

import numpy as np

import echo as echopath
import modulation as modpath

# samples of every click's answer the features read (2 ms: a phaser's notches ring for about that long)
ANSWER = 96
# features of an answer: lag-1 correlation (where its notches stand), log energy of its ringing, log level of the click
# itself (a tremolo's gain: nothing rings after the click); and the gain over the noise at the start of the signal in
# short windows ("level": a tremolo faster than the clicks can sample, or one that restarts on every click); the
# click itself with its sign ("gain": an auto-panner that rotates the signal – mda RoundPan, cos θ left and sin θ
# right – passes through zero and turns the sign, its level is a rectified sine that the log bends further)
FEATURES = ("lag1", "energy", "click", "level", "gain")
# the level's windows (samples: 2.7 ms at 48 kHz) and the fastest LFO it looks for
LEVEL_WINDOW = 128
LEVEL_MAX_RATE = 150.0
# … and at least this many periods per noise segment: the gain is taken relative to its mean over each segment (the
# segments differ in level, and a level-dependent gain – MaBitcrush's – otherwise steps like a slow sine); slower LFOs
# are the clicks' features'
LEVEL_MIN_PERIODS = 1.0
# the sine must explain this share of the feature's variance over the clicks, which must move at all
MIN_EXPLAINED = 0.8
MIN_SPREAD = {"lag1": 0.01, "energy": 0.05, "click": 0.05, "level": 0.02, "gain": 0.01}
# rate (Hz) and phase (rad) the models must give a render to explain it
TOL_RATE_HZ, TOL_RATE = 0.01, 0.005
# an LFO the clicks hold for less than this many periods is measured only roughly (gx_phaser at 0.6 Hz: ±20 %):
# such renders get this share of their rate as tolerance, else the curve leaves them out and bends away below them
SLOW_PERIODS, TOL_RATE_SLOW = 2.0, 0.3
TOL_PHASE = 0.6
# the path is used when the models explain at least this share of the training renders (and this many)
MIN_SHARE, MIN_RENDERS = 0.2, 16
# inputs the network gets: sin θ, cos θ
INPUTS = 2


def feature(h, name):
    if name == "click":
        return math.log(float(h[0]) ** 2 + 1e-12)
    if name == "gain":
        return float(h[0])
    h = h[1:]
    if name == "energy":
        return math.log(float((h ** 2).sum()) + 1e-12)
    e = float((h ** 2).sum()) + 1e-12
    return float((h[:-1] * h[1:]).sum()) / e


def answers(y, clicks_at, rate):
    """(click times, answers): every click's sample and the ANSWER samples after it (the features other than "click" leave the
    click's own sample out: the dry part)"""
    start, length, amplitude, period_seconds = clicks_at
    period = int(round(period_seconds * rate))
    count = int(length // period)
    clicks = [start + k * period for k in range(count) if start + k * period + ANSWER + 1 <= y.shape[0]]
    return np.array(clicks, dtype=np.float64), np.stack([y[c:c + 1 + ANSWER].astype(np.float64) for c in clicks])


def noise_spans(segments):
    """(start, length) of the noise segments of the test signal"""
    return [(s["start"], s["length"]) for s in segments or [] if s.get("kind") == "noise"]


def measure_level(y, x, spans, rate):
    """the LFO in one channel's gain over the noise (log of output over input level in short windows), or None"""
    W = LEVEL_WINDOW
    t, f = [], []
    for start, length in spans:
        # (the noise of the signal's stereo end lies beyond the part the network trains on)
        if start + length > min(x.shape[0], y.shape[0]):
            continue
        # (a window apart from the segment's edges: the level changes there)
        ts, fs = [], []
        for s in range(start + W, start + length - 2 * W, W):
            ex = float((x[s:s + W].astype(np.float64) ** 2).mean())
            ey = float((y[s:s + W].astype(np.float64) ** 2).mean())
            if ex < 1e-10:
                continue
            ts.append(s + W / 2)
            fs.append(0.5 * math.log((ey + 1e-14) / ex))
        if fs:
            t += ts
            f += list(np.array(fs) - np.mean(fs))
    if len(t) < modpath.MIN_TAPS or not spans:
        return None
    t, f = np.array(t), np.array(f)
    if np.std(f) < MIN_SPREAD["level"]:
        return None
    hz, _, _, phase, residual = modpath.fit_sine(t, f, rate, LEVEL_MAX_RATE)
    explained = 1.0 - residual ** 2 / float(np.var(f))
    if explained < MIN_EXPLAINED or hz < LEVEL_MIN_PERIODS * rate / min(length for _, length in spans):
        return None
    return {"hz": hz, "phase": phase, "explained": explained}


def measure_render(r, ch, clicks_at, segments, rate, name):
    """the LFO in one render's channel by one feature (the clicks' answers, or the level over the noise)"""
    if name == "level":
        return measure_level(r["y"][:, ch], r["x"], noise_spans(segments), rate)
    return measure(r["y"][:, ch], clicks_at, rate, name)


def measure(y, clicks_at, rate, name):
    """the LFO in one channel's answers to the clicks by one feature: {hz, phase, explained} or None"""
    t, H = answers(y, clicks_at, rate)
    if len(t) < modpath.MIN_TAPS or float(((H[:, 1:] if name not in ("click", "gain") else H[:, :1]) ** 2).sum()) < 1e-10:
        return None
    f = np.array([feature(h, name) for h in H])
    if np.std(f) < MIN_SPREAD[name]:
        return None
    hz, _, _, phase, residual = modpath.fit_sine(t, f, rate)
    explained = 1.0 - residual ** 2 / float(np.var(f))
    if explained < MIN_EXPLAINED or hz < 1.01 * modpath.MIN_RATE:
        return None
    return {"hz": hz, "phase": phase, "explained": explained}


def analyse(data, parameters, segments, emit):
    """
    Finds an LFO in the answers to the clicks of a loaded profile. Returns the model (rate curve, lead, a phase per
    channel, the feature) and sets r["lfo"] (channels × [ω, phase], radians per sample) on every render, or None.
    """
    clicks_at = modpath.segment(segments)
    rate = data["rate"]
    renders = data["renders"]
    if clicks_at is None or not data["selected"]:
        return None
    channels = renders[0]["y"].shape[1]
    train = [i for i, r in enumerate(renders) if r["purpose"] != "validate"]
    best = None
    for name in FEATURES:
        rows = []
        for i in train:
            for ch in range(channels):
                m = measure_render(renders[i], ch, clicks_at, segments, rate, name)
                if m is not None:
                    rows.append((i, ch, m))
        if best is None or len({i for i, _, _ in rows}) > len({i for i, _, _ in best[1]}):
            best = (name, rows)
    name, rows = best
    measured = {i for i, _, _ in rows}
    if len(measured) < max(MIN_RENDERS, MIN_SHARE * len(train)):
        if measured:
            emit("info", message=f"no LFO path: an LFO in only {len(measured)} of {len(train)} training renders")
        return None
    kinds = echopath.control_kinds(data["selected"], parameters, data["positions"])
    cond = np.stack([renders[i]["cond"] for i, _, _ in rows])
    hz = np.array([m["hz"] for _, _, m in rows])
    window = clicks_at[1] / rate
    tolerance = np.maximum(TOL_RATE_HZ, np.where(hz * window < SLOW_PERIODS, TOL_RATE_SLOW, TOL_RATE) * hz)
    found = modpath.fit_curve(cond, hz, kinds, np.ones(len(rows), dtype=bool), tolerance)
    if found is None:
        emit("info", message="no LFO path: the LFO's rate does not follow the controls")
        return None
    scale, weights, explained = found
    # the curve holds between the measured rates; below the slowest it may bend through 0 (a logarithm's column)
    lowest = float(hz[explained].min()) if explained.any() else 0.0
    F = lambda c: np.maximum(modpath.evaluate(modpath.features(c, kinds), scale, weights), lowest)
    omega = 2 * math.pi * hz / rate
    chans = np.array([ch for _, ch, _ in rows])
    phases = np.array([m["phase"] for _, _, m in rows])
    lead, psi = modpath.fit_lead(omega[explained], phases[explained], chans[explained], np.ones(int(explained.sum())), rate) if explained.any() else (0.0, [0.0] * channels)
    psi = (psi + [0.0] * channels)[:channels]
    predicted = 2 * math.pi * F(cond) / rate
    error = np.abs([modpath.wrap(p - (psi[ch] + w * lead)) for p, ch, w in zip(phases, chans, predicted)])
    tied = explained & (error < TOL_PHASE)
    count = len({rows[k][0] for k in np.where(tied)[0]})
    needed = max(MIN_RENDERS, MIN_SHARE * len(train))
    w_all = 2 * math.pi * F(np.stack([r["cond"] for r in renders])) / rate
    free = None
    if count < needed:
        # the rate follows the controls but the phase not the reset (ZynPhaser): a free LFO, every render with the
        # phase measured in it, the clone starts anywhere
        loose = len({rows[k][0] for k in np.where(explained)[0]})
        if loose < needed:
            emit("info", message=f"no LFO path: the LFO follows the controls in only {count} of {len(train)} training renders")
            return None
        count = loose
        every_rows = rows + [(i, ch, m) for i, r in enumerate(renders) if r["purpose"] == "validate"
                             for ch in range(channels) for m in [measure_render(r, ch, clicks_at, segments, rate, name)] if m is not None]
        free, psi = modpath.free_phases(every_rows, w_all, channels, clicks_at[0] + clicks_at[1] / 2, rate)
        lead = 0.0
    for i, (r, w) in enumerate(zip(renders, w_all)):
        r["lfo"] = np.array([[w, free[i, ch] if free is not None else psi[ch] + w * lead] for ch in range(channels)], dtype=np.float64)
    emit("info", message=(f"LFO path: an LFO of {hz.min():.2f} … {hz.max():.2f} Hz ({ {'lag1': 'notches', 'energy': 'ringing', 'click': 'gain', 'level': 'level over the noise', 'gain': 'signed gain'}[name] }) "
                          f"follows the controls in {count} of {len(train)} training renders"
                          + (" – it runs freely (its phase does not follow the reset)" if free is not None else "")))
    return {
        "feature": name,
        "inputs": INPUTS,
        "kinds": kinds,
        "knots": echopath.KNOTS,
        "rate": {"scale": scale, "weights": [float(v) for v in weights]},
        "lowestHz": lowest,
        # the LFO's phase when the input begins is phases[ch] + ω · lead; the clone starts it at phases[ch] + ω ·
        # afterReset (the capture's pre-roll ran in between)
        "phases": [float(p) for p in psi],
        "lead": lead,
        # a free LFO: the clone starts it at phases[ch] (only the channels' offsets were measured)
        "free": free is not None,
        "afterReset": 0.0 if free is not None else lead - data.get("prerollSeconds", 0.5) * rate,
    }


def inputs(params, starts, length):
    """sin θ, cos θ for windows: params (B, 2) [ω, phase], starts (B,) – (B, length, 2) float32"""
    t = np.asarray(starts, dtype=np.float64)[:, None] + np.arange(length, dtype=np.float64)[None]
    theta = params[:, :1] * t + params[:, 1:2]
    return np.stack([np.sin(theta), np.cos(theta)], axis=2).astype(np.float32)
