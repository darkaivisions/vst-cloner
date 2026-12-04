"""
Linear path of the universal clone: a plugin whose every output channel is the input at a few gains and delays – a
utility (x42 balance: trim, polarity per channel, a balance law, a delay per channel, the channels' routing). The LSTM
learns such a plugin badly: its gains span 80 dB (a balance near its end, the trim at −20 dB) and flip sign with
switches, and it cannot delay by 2000 samples at all (balance: 100 % error). Measured instead, it is exact.

Every output channel of every render is fitted as y = Σ g_j · x(t − d_j) over at most SOURCES delays (matching pursuit
on the correlation of the output with the input). Where that explains the output to RESIDUAL in nearly every training
render, the plugin is linear: the network is left out.

- The delays (sources) follow the controls: curves over the knobs fitted to the measured delays (taps of all channels
  pooled, one curve after the other, each explaining a share of the taps). A straight line in one control where that
  explains as much as a curve – the plugin rounds (x42 balance: round(v · 2000)), and a line through 500 rounded points
  lands within the half sample a curve through 24 knots does not.
- The gains: per output channel and source, a sign (−1, 0, +1) per combination of the switch positions (every control
  with positions), and the logarithm of the magnitude as an additive model over the controls and products of two
  (a balance law that differs by its mode) – chosen greedily by cross-validation.

The clone (LinearEngine.h) computes the same for its knobs: a delay line per input channel. The source's input channel
is the one it feeds at the first render's settings (the original's defaults), where the sources map onto the channels
one to one; else every output channel takes its own input. (The capture feeds the same signal to both inputs, so it
cannot tell which input a source comes from; a swap of the channels is right in the clone only through this guess.)
"""

import math

import numpy as np

import echo as echopath
import modulation as modpath

# delays up to this long (s) are looked for
MAX_DELAY_SECONDS = 1.0
# taps per output channel (Calf's Haas enhancer: the input itself and a delay per side)
SOURCES = 3
# a tap counts when it carries at least this share of its channel's power (−60 dB); the search stops once what is
# left lies below STOP
TAP_SHARE, STOP = 1e-6, 1e-7
# a channel is linear when the taps leave this share of its power (−30 dB; Calf's Haas enhancer leaves up to −25 dB at
# gains of 64³ – its output is huge, the capture's 24 bits round it)
RESIDUAL = 1e-3
# the path is used when this share of the training renders is linear in every channel
MIN_SHARE = 0.95
# the delay curves must explain this share of the measured taps, each within this (samples)
DELAY_SHARE, DELAY_TOL = 0.95, 0.75
# the curve lies this close to every tap it explains (the plugin rounds: half a sample, less a margin)
ROUND_MARGIN = 0.45
# a gain below this is none (the source is not routed to the channel)
ZERO = 1e-5
# the gain model: ridge, cross-validation folds, a term must lower the error by this share
RIDGE, FOLDS, GAIN_STEP = 1e-3, 5, 0.97
# floor of a control's logarithm in the features
LOG_FLOOR = 1e-3
# at most this many combinations of switch positions (the sign table)
MAX_COMBINATIONS = 4096

KNOTS = echopath.KNOTS


def control_features(v, kind):
    """
    features of one control: continuous – hats on KNOTS knots (the first left out), log v, log(1 − v), v; with
    positions – one-hot (the first left out). The same in LinearEngine.h.
    """
    v = np.asarray(v, dtype=np.float64)
    if kind is None:
        knots = np.linspace(0, 1, KNOTS)
        hats = np.clip(1 - np.abs(v[:, None] - knots[None]) * (KNOTS - 1), 0, None)[:, 1:]
        return np.concatenate([hats, np.log(np.maximum(v, LOG_FLOOR))[:, None], np.log(np.maximum(1 - v, LOG_FLOOR))[:, None], v[:, None]], axis=1)
    values = np.asarray(kind)
    return np.eye(len(values))[position(v, kind)][:, 1:]


def position(v, kind):
    return np.argmin(np.abs(np.asarray(v, dtype=np.float64)[:, None] - np.asarray(kind)[None]), axis=1)


def design(cond, kinds, groups):
    """a constant, then per group the products of its controls' features (row-major: the last control fastest)"""
    per = {c: control_features(cond[:, c], kinds[c]) for g in groups for c in g}
    cols = [np.ones((cond.shape[0], 1))]
    for g in groups:
        a = per[g[0]]
        for c in g[1:]:
            a = (a[:, :, None] * per[c][:, None, :]).reshape(a.shape[0], -1)
        cols.append(a)
    return np.concatenate(cols, axis=1)


def evaluate(cond, kinds, model):
    return design(cond, kinds, model["groups"]) @ np.asarray(model["weights"])


# ---- measuring ----------------------------------------------------------------------------------------------------


def measure(renders, rate):
    """per render: r["lin"] = correlations of every channel with the input, its taps and what they leave"""
    maxd = int(MAX_DELAY_SECONDS * rate)
    n = max(r["x"].shape[0] for r in renders)
    N = 1 << int(math.ceil(math.log2(n + maxd)))
    # the input is the same in every render (padded with silence to the render's length)
    longest = max(renders, key=lambda r: r["x"].shape[0])["x"].astype(np.float64)
    X = np.fft.rfft(longest, N)
    acf = np.fft.irfft(np.abs(X) ** 2, N)[:maxd + 1]
    lags = np.arange(maxd + 1)
    for r in renders:
        y = r["y"].astype(np.float64)
        xc, power, taps, residual = [], [], [], []
        floor = y.shape[0] * 10 ** (-60 / 10)
        for c in range(y.shape[1]):
            corr = np.fft.irfft(np.fft.rfft(y[:, c], N) * np.conj(X), N)[:maxd + 1]
            yy = float((y[:, c] ** 2).sum())
            chosen, gains = [], np.zeros(0)
            left = yy
            for _ in range(SOURCES):
                if left <= STOP * max(yy, floor):
                    break
                rest = corr - sum(g * acf[np.abs(lags - d)] for g, d in zip(gains, chosen)) if chosen else corr
                k = int(np.argmax(np.abs(rest)))
                if k in chosen:
                    break
                chosen.append(k)
                D = np.array(chosen)
                A = acf[np.abs(D[:, None] - D[None])]
                gains = np.linalg.lstsq(A, corr[D], rcond=None)[0]
                left = yy - 2 * gains @ corr[D] + gains @ A @ gains
            # taps that carry next to nothing (the search's last step on what rounding left)
            keep = [i for i, g in enumerate(gains) if g * g * acf[0] >= TAP_SHARE * yy]
            if len(keep) < len(chosen) and keep:
                D = np.array(chosen)[keep]
                A = acf[np.abs(D[:, None] - D[None])]
                gains = np.linalg.lstsq(A, corr[D], rcond=None)[0]
                chosen = D.tolist()
                left = yy - 2 * gains @ corr[D] + gains @ A @ gains
            D = np.array(chosen)
            xc.append(corr.astype(np.float32))
            power.append(yy)
            taps.append([(int(d), float(g)) for d, g in zip(D, gains)])
            residual.append(max(left, 0.0) / max(yy, floor))
        r["lin"] = {"xc": xc, "power": power, "taps": taps, "residual": residual}
    return acf, maxd


# ---- delays -------------------------------------------------------------------------------------------------------


def fit_delay(cond, lags, kinds, left):
    """
    one delay curve: the controls fit_curve finds for the taps not yet explained, then a line (or the curves) through
    them refitted so that it rounds to every tap it explains. Returns ({groups, weights}, explained) or None.
    """
    # one delay for all (the input itself: 0) – where it explains more taps than a curve
    values, counts = np.unique(lags[left], return_counts=True)
    constant = ({"groups": [], "weights": [float(values[counts.argmax()])]}, left & (lags == values[counts.argmax()]))
    found = modpath.fit_curve(cond, lags, kinds, left, np.full(len(lags), DELAY_TOL), scales=("linear",))
    spans = modpath.control_columns(kinds)
    controls = [] if found is None else [c for c, span in enumerate(spans) if np.any(found[1][span] != 0)]
    if not controls or found[2].sum() <= constant[1].sum():
        return constant
    groups = [(c,) for c in controls]
    F = design(cond, kinds, groups)
    # columns of a line: the constant, v of every continuous control, the positions of the others
    line = [0]
    column = 1
    for c in controls:
        width = control_features(np.zeros(1), kinds[c]).shape[1]
        line += [column + width - 1] if kinds[c] is None else list(range(column, column + width))
        column += width
    best = None
    for columns in (line, list(range(F.shape[1]))):
        A = F[:, columns]
        penalty = 1e-6 * np.eye(len(columns))
        penalty[0, 0] = 0
        explained = found[2].copy()
        weights = None
        for _ in range(10):
            if explained.sum() < len(columns):
                break
            weights = np.linalg.solve(A[explained].T @ A[explained] + penalty * explained.sum(), A[explained].T @ lags[explained])
            new = left & (np.abs(A @ weights - lags) < DELAY_TOL)
            if (new == explained).all():
                break
            explained = new
        if weights is None:
            continue
        # the plugin rounds: the curve must lie within half a sample of every tap it explains – Newton steps on the
        # squared excess over ROUND_MARGIN (zero once it lies inside)
        for _ in range(200):
            excess = A[explained] @ weights - lags[explained]
            over = np.sign(excess) * np.maximum(np.abs(excess) - ROUND_MARGIN, 0)
            active = over != 0
            if not active.any():
                break
            B = A[explained][active]
            weights = weights - np.linalg.solve(B.T @ B + 1e-9 * np.eye(len(columns)) + penalty * explained.sum(), B.T @ over[active])
        predicted = A @ weights
        explained = left & (np.abs(predicted - lags) < DELAY_TOL)
        rounds = int((explained & (np.round(predicted) == lags)).sum())
        if best is None or rounds > best[0]:
            full = np.zeros(F.shape[1])
            full[columns] = weights
            best = (rounds, {"groups": [list(g) for g in groups], "weights": [float(w) for w in full]}, explained)
    return None if best is None else (best[1], best[2])


# ---- gains --------------------------------------------------------------------------------------------------------


def cross_validated(F, target):
    idx = np.random.default_rng(0).permutation(len(target))
    errors = []
    for k in range(FOLDS):
        test = idx[k::FOLDS]
        train = np.setdiff1d(idx, test)
        errors.append((F[test] @ solve(F[train], target[train]) - target[test]) ** 2)
    return float(np.sqrt(np.concatenate(errors).mean()))


def solve(F, target):
    ridge = RIDGE * len(target) * np.diag(np.r_[0.0, np.ones(F.shape[1] - 1)])
    return np.linalg.solve(F.T @ F + ridge + 1e-9 * np.eye(F.shape[1]), F.T @ target)


def fit_magnitude(cond, target, kinds):
    """log |gain|: an additive model over the controls and products of a continuous control with one that has
    positions, or of two with positions – terms added while they lower the cross-validated error"""
    continuous = [c for c, k in enumerate(kinds) if k is None]
    stepped = [c for c, k in enumerate(kinds) if k is not None]
    candidates = [(c,) for c in range(len(kinds))] + [(a, b) for a in continuous for b in stepped] + [(a, b) for i, a in enumerate(stepped) for b in stepped[i + 1:]]
    chosen = []
    best = cross_validated(design(cond, kinds, chosen), target) if len(target) >= 2 * FOLDS else math.inf
    while len(target) >= 2 * FOLDS:
        trials = [(cross_validated(design(cond, kinds, chosen + [g]), target), g) for g in candidates if g not in chosen]
        if not trials:
            break
        error, group = min(trials)
        if error > best * GAIN_STEP:
            break
        chosen.append(group)
        best = error
    weights = solve(design(cond, kinds, chosen), target) if len(target) else np.zeros(1)
    return {"groups": [list(g) for g in chosen], "weights": [float(w) for w in weights]}, best


def combination(cond, kinds):
    """index of the switch positions (every control with positions, the first most significant)"""
    index = np.zeros(cond.shape[0], dtype=np.int64)
    for c, kind in enumerate(kinds):
        if kind is not None:
            index = index * len(kind) + position(cond[:, c], kind)
    return index


def sign_table(cond, gains, kinds):
    """sign per combination of switch positions; combinations never measured take the nearest measured one's"""
    stepped = [c for c, k in enumerate(kinds) if k is not None]
    sizes = [len(kinds[c]) for c in stepped]
    total = int(np.prod(sizes)) if sizes else 1
    seen = {}
    index = combination(cond, kinds)
    for i, g in zip(index, gains):
        seen.setdefault(int(i), []).append(0 if abs(g) < ZERO else int(np.sign(g)))
    mixed = sum(1 for v in seen.values() if len(set(v)) > 1)
    majority = {i: max(set(v), key=v.count) for i, v in seen.items()}

    def digits(i):
        out = []
        for size in reversed(sizes):
            out.append(i % size)
            i //= size
        return out[::-1]
    known = {i: digits(i) for i in majority}
    table = []
    for i in range(total):
        if i in majority:
            table.append(majority[i])
        elif majority:
            d = digits(i)
            near = min(known, key=lambda j: sum(a != b for a, b in zip(known[j], d)))
            table.append(majority[near])
        else:
            table.append(0)
    return table, mixed


# ---- the path -----------------------------------------------------------------------------------------------------


def analyse(data, parameters, emit):
    """
    Finds whether every output channel is the input at a few gains and delays that follow the controls. Returns the
    model (see the module's doc) and sets r["linear"] = (delays (sources), gains (channels × sources)) predicted for
    every render, or None.
    """
    renders = data["renders"]
    rate = data["rate"]
    train = [r for r in renders if r["purpose"] != "validate"]
    if not data["selected"] or len(train) < 16:
        return None
    channels = renders[0]["y"].shape[1]
    acf, maxd = measure(renders, rate)
    linear = [r for r in train if max(r["lin"]["residual"]) < RESIDUAL]
    if len(linear) < MIN_SHARE * len(train):
        if len(linear) >= 0.5 * len(train):
            emit("info", message=f"no linear path: the output is the input at a few gains and delays in only {len(linear)} of {len(train)} training renders")
        return None
    kinds = echopath.control_kinds(data["selected"], parameters, data["positions"])
    stepped = [len(k) for k in kinds if k is not None]
    if stepped and np.prod(stepped) > MAX_COMBINATIONS:
        emit("info", message=f"no linear path: {int(np.prod(stepped))} combinations of switch positions")
        return None

    # the delays: curves through the taps of every channel
    pool = [(r["cond"], d) for r in linear for c in range(channels) for d, _ in r["lin"]["taps"][c]]
    cond = np.stack([p[0] for p in pool]).astype(np.float64)
    lags = np.array([p[1] for p in pool], dtype=np.float64)
    left = np.ones(len(pool), dtype=bool)
    delays = []
    while len(delays) < SOURCES and left.sum() > (1 - DELAY_SHARE) * len(pool):
        found = fit_delay(cond, lags, kinds, left)
        if found is None:
            break
        delays.append(found[0])
        left &= ~found[1]
    if not delays or left.sum() > (1 - DELAY_SHARE) * len(pool):
        emit("info", message=f"no linear path: the delays follow the controls for only {len(pool) - int(left.sum())} of {len(pool)} measured taps")
        return None
    S = len(delays)

    every = np.stack([r["cond"] for r in renders]).astype(np.float64)
    predicted = np.stack([np.clip(np.round(evaluate(every, kinds, m)), 0, maxd) for m in delays], axis=1).astype(np.int64)
    # the gains of every render at its measured delays (the curve can miss a tap by a sample where the plugin rounds
    # a tie); sources that coincide cannot be told apart
    gains = np.zeros((len(renders), channels, S))
    apart = np.zeros(len(renders), dtype=bool)
    for i, r in enumerate(renders):
        D = predicted[i].copy()
        for j in range(S):
            near = [d for c in range(channels) for d, _ in r["lin"]["taps"][c] if abs(d - D[j]) <= 1]
            if near:
                D[j] = near[0]
        apart[i] = len(set(D.tolist())) == S
        A = acf[np.abs(D[:, None] - D[None])]
        for c in range(channels):
            gains[i, c] = np.linalg.lstsq(A + 1e-9 * np.eye(S), r["lin"]["xc"][c][D].astype(np.float64), rcond=None)[0]
    use = np.array([r["purpose"] != "validate" and max(r["lin"]["residual"]) < RESIDUAL for r in renders]) & apart

    models, mixed, errors = [], 0, []
    for c in range(channels):
        row = []
        for j in range(S):
            g = gains[use, c, j]
            signs, m = sign_table(every[use], g, kinds)
            mixed += m
            on = np.abs(g) >= ZERO
            magnitude, error = fit_magnitude(every[use][on], np.log(np.abs(g[on])), kinds)
            if np.isfinite(error):
                errors.append(error)
            row.append({**magnitude, "signs": signs})
        models.append(row)

    def predict_gains(cond):
        index = combination(cond, kinds)
        out = np.zeros((cond.shape[0], channels, S))
        for c in range(channels):
            for j in range(S):
                m = models[c][j]
                out[:, c, j] = np.asarray(m["signs"])[index] * np.exp(np.clip(evaluate(cond, kinds, m), -50, 50))
        return out

    predicted_gains = predict_gains(every)
    for r, D, G in zip(renders, predicted, predicted_gains):
        r["linear"] = (D, G)
        del r["lin"]

    # the input each source comes from: the channel it feeds at the first render's settings (the defaults), where that
    # maps the sources one to one onto the channels; else each channel its own input
    base = np.abs(predicted_gains[0])
    inputs = [int(np.argmax(base[:, j])) for j in range(S)]
    if channels < 2 or len(set(inputs)) != S or any(base[inputs[j], j] < ZERO for j in range(S)):
        inputs = [-1] * S
    emit("info", message=(f"linear path: every channel is the input at {S} {'delay' if S == 1 else 'delays'} and gains that follow the controls "
                          f"({len(linear)} of {len(train)} training renders to {10 * math.log10(RESIDUAL):.0f} dB; "
                          f"gains on the log scale within {max(errors) if errors else 0:.2f} cross-validated"
                          f"{f'; {mixed} switch combinations with a sign that varies' if mixed else ''})"))
    return {"kinds": kinds, "knots": KNOTS, "logFloor": LOG_FLOOR, "sources": S, "channels": channels,
            "delays": delays, "gains": models, "inputs": inputs,
            "maxDelay": int(max(1, predicted.max()))}


def render(r):
    """the output the linear path gives for a render: (frames, channels)"""
    D, G = r["linear"]
    x = r["x"].astype(np.float64)
    n = r["y"].shape[0]
    out = np.zeros((n, G.shape[0]))
    for j, d in enumerate(D):
        shifted = np.zeros(n)
        shifted[d:] = x[:n - d] if d < n else 0
        out += shifted[:, None] * G[:, j][None]
    return out
