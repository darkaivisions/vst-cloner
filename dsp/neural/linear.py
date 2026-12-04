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

The clone (LinearEngine.h) computes the same for its knobs: a delay line per input channel.

Which input a source comes from: where the capture played noise in one input at a time (data["inputs"], the end of
the universal signal), every tap is a pair of an input and a delay – a source is a delay curve from one input, and a
swap of the channels, a mid/side matrix or two paths at the same delay are measured. An older capture fed the same
signal to both inputs: the source's input is then the channel it feeds at the first render's settings (the original's
defaults), where the sources map onto the channels one to one; else every output channel takes its own input.
"""

import math

import numpy as np

import echo as echopath
import modulation as modpath

# delays up to this long (s) are looked for
MAX_DELAY_SECONDS = 1.0
# delay curves, and taps per output channel and input (Calf's Haas enhancer: the input itself and a delay per side)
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


class Inputs:
    """
    The inputs (frames, I) and what matching pursuit needs of them: their spectra and the correlation of every pair
    at every lag. An atom is (input, delay); two atoms' inner product is gram().
    """

    def __init__(self, x, n, maxd):
        self.x = x
        self.I = x.shape[1]
        self.maxd = maxd
        self.N = 1 << int(math.ceil(math.log2(max(n, x.shape[0]) + maxd)))
        self.X = [np.fft.rfft(x[:, i], self.N) for i in range(self.I)]
        # R[i][k][τ mod N] = Σ_u x_i(u) x_k(u + τ)
        self.R = [[np.fft.irfft(np.conj(self.X[i]) * self.X[k], self.N) for k in range(self.I)] for i in range(self.I)]
        self.energy = np.array([self.R[i][i][0] for i in range(self.I)])

    def gram(self, atoms):
        """⟨x_i(t − d), x_k(t − d′)⟩ = R_ik(d − d′)"""
        return np.array([[self.R[i][k][(d - e) % self.N] for k, e in atoms] for i, d in atoms])

    def correlate(self, y):
        """Σ_t y(t) x_i(t − d) for every input i and delay d ≤ maxd"""
        Y = np.fft.rfft(y, self.N)
        return [np.fft.irfft(Y * np.conj(Xi), self.N)[: self.maxd + 1] for Xi in self.X]


def measure(renders, rate, inputs=None):
    """
    per render: r["lin"] = correlations of every channel with every input, its taps (delay, gain, input) and what
    they leave. inputs: (frames, I) where the inputs differ (the output is then r["yall"], the whole capture), else the
    one input every render shares.
    """
    maxd = int(MAX_DELAY_SECONDS * rate)
    n = max(r["x"].shape[0] for r in renders)
    if inputs is None:
        # the input is the same in every render (padded with silence to the render's length)
        x = max(renders, key=lambda r: r["x"].shape[0])["x"].astype(np.float64)[:, None]
    else:
        x = inputs.astype(np.float64)
        n = max(r["yall"].shape[0] for r in renders)
    ins = Inputs(x, n, maxd)
    lags = np.arange(maxd + 1)
    per_channel = SOURCES * ins.I
    for r in renders:
        y = (r["y"] if inputs is None else r["yall"]).astype(np.float64)
        xc, power, taps, residual = [], [], [], []
        floor = y.shape[0] * 10 ** (-60 / 10)
        for c in range(y.shape[1]):
            corr = ins.correlate(y[:, c])
            yy = float((y[:, c] ** 2).sum())
            chosen, gains = [], np.zeros(0)
            left = yy
            for _ in range(per_channel):
                if left <= STOP * max(yy, floor):
                    break
                best, atom = -1.0, None
                for i in range(ins.I):
                    rest = corr[i].copy()
                    for g, (k, d) in zip(gains, chosen):
                        rest -= g * ins.R[i][k][(lags - d) % ins.N]
                    score = np.abs(rest) / math.sqrt(max(ins.energy[i], 1e-30))
                    at = int(np.argmax(score))
                    if score[at] > best:
                        best, atom = float(score[at]), (i, at)
                if atom in chosen:
                    break
                chosen.append(atom)
                A = ins.gram(chosen)
                b = np.array([corr[i][d] for i, d in chosen])
                gains = np.linalg.lstsq(A, b, rcond=None)[0]
                left = yy - 2 * gains @ b + gains @ A @ gains
            # taps that carry next to nothing (the search's last step on what rounding left)
            keep = [m for m, (g, (i, _)) in enumerate(zip(gains, chosen)) if g * g * ins.energy[i] >= TAP_SHARE * yy]
            if len(keep) < len(chosen) and keep:
                chosen = [chosen[m] for m in keep]
                A = ins.gram(chosen)
                b = np.array([corr[i][d] for i, d in chosen])
                gains = np.linalg.lstsq(A, b, rcond=None)[0]
                left = yy - 2 * gains @ b + gains @ A @ gains
            xc.append([cc.astype(np.float32) for cc in corr])
            power.append(yy)
            taps.append([(int(d), float(g), int(i)) for g, (i, d) in zip(gains, chosen)])
            residual.append(max(left, 0.0) / max(yy, floor))
        r["lin"] = {"xc": xc, "power": power, "taps": taps, "residual": residual}
    return ins, maxd


# ---- delays -------------------------------------------------------------------------------------------------------


def line_columns(kinds, groups):
    """the columns of design(…, groups) that make a line: the constant, v of a continuous control, every position of a
    switch – in a product of a switch with a continuous control, v per position"""
    def line_of(c):
        width = control_features(np.zeros(1), kinds[c]).shape[1]
        return width, ([width - 1] if kinds[c] is None else list(range(width)))
    out, column = [0], 1
    for g in groups:
        widths, lines = zip(*(line_of(c) for c in g))
        strides = [int(np.prod(widths[k + 1:])) for k in range(len(g))]
        for combo in np.array(np.meshgrid(*lines, indexing="ij")).reshape(len(g), -1).T:
            out.append(column + int(sum(i * st for i, st in zip(combo, strides))))
        column += int(np.prod(widths))
    return out


def refine(F, columns, lags, left, explained, ridge=True):
    """
    a curve on these columns through the taps it explains (refitted while that set changes), then moved so that it
    rounds to every one of them: (rounds, weights over all of F's columns, explained) or None. A line takes no ridge:
    at LSP's 10000 samples over a control's range it pulled the line a sample off.
    """
    A = F[:, columns]
    penalty = (1e-6 if ridge else 0.0) * np.eye(len(columns))
    penalty[0, 0] = 0
    weights = None
    for _ in range(10):
        if explained.sum() < len(columns):
            break
        if ridge:
            weights = np.linalg.solve(A[explained].T @ A[explained] + penalty * explained.sum(), A[explained].T @ lags[explained])
        else:
            weights = np.linalg.lstsq(A[explained], lags[explained], rcond=None)[0]
        new = left & (np.abs(A @ weights - lags) < DELAY_TOL)
        if (new == explained).all():
            break
        explained = new
    if weights is None:
        return None
    def score(w):
        predicted = A @ w
        near = left & (np.abs(predicted - lags) < DELAY_TOL)
        return int((near & (np.round(predicted) == lags)).sum()), near

    # the plugin rounds: the curve must lie within half a sample of every tap it explains – Newton steps on the
    # squared excess over ROUND_MARGIN (zero once it lies inside); the best curve on the way counts (where the plugin
    # does not round its control the way the capture stores it – LSP's samples – the steps can lose taps)
    best = (*score(weights), weights)
    for _ in range(200):
        excess = A[explained] @ weights - lags[explained]
        over = np.sign(excess) * np.maximum(np.abs(excess) - ROUND_MARGIN, 0)
        active = over != 0
        if not active.any():
            break
        B = A[explained][active]
        weights = weights - np.linalg.lstsq(np.vstack([B, np.diag(np.sqrt(1e-9 + np.diag(penalty) * explained.sum()))]), np.concatenate([over[active], np.zeros(len(columns))]), rcond=None)[0]
        found = score(weights)
        if found[0] > best[0]:
            best = (*found, weights)
    rounds, explained, weights = best
    full = np.zeros(F.shape[1])
    full[columns] = weights
    return rounds, full, explained


# a switch whose positions each take their own curve has at most this many positions
SWITCHED_POSITIONS = 8


def fit_delay(cond, lags, kinds, left):
    """
    one delay curve: the controls fit_curve finds for the taps not yet explained, then a line (or the curves) through
    them refitted so that it rounds to every tap it explains. Where a switch picks which control sets the delay (LSP's
    delay compensator: samples, distance or time by its mode), a curve per position of the switch: products of the
    switch with the controls. Returns ({groups, weights}, explained) or None.
    """
    # one delay for all (the input itself: 0) – where it explains more taps than a curve
    values, counts = np.unique(lags[left], return_counts=True)
    constant = ({"groups": [], "weights": [float(values[counts.argmax()])]}, left & (lags == values[counts.argmax()]))
    best = (int(constant[1].sum()), constant[0], constant[1])
    spans = modpath.control_columns(kinds)

    def controls_of(ok):
        found = modpath.fit_curve(cond, lags, kinds, ok, np.full(len(lags), DELAY_TOL), scales=("linear",))
        if found is None:
            return [], np.zeros(len(lags), dtype=bool)
        return [c for c, span in enumerate(spans) if np.any(found[1][span] != 0)], found[2]

    def attempt(groups, explained, anchors=None):
        nonlocal best
        F = design(cond, kinds, groups)
        line = line_columns(kinds, groups)
        allowed = left if anchors is None else left | anchors
        for columns in (line, list(range(F.shape[1]))):
            found = refine(F, columns, lags, allowed, (explained if anchors is None else explained | anchors).copy(), ridge=columns is not line)
            if found is not None and found[0] > best[0]:
                best = (found[0], {"groups": [list(g) for g in groups], "weights": [float(w) for w in found[1]]}, found[2] & left)

    controls, explained = controls_of(left)
    if controls and explained.sum() > constant[1].sum():
        attempt([(c,) for c in controls], explained)
    # a curve per position of a switch (where the sums leave taps over)
    if best[2].sum() < DELAY_SHARE * left.sum():
        for w, kind in enumerate(kinds):
            if kind is None or len(kind) > SWITCHED_POSITIONS:
                continue
            at = position(cond[:, w], kind)
            union, explained = [], np.zeros(len(lags), dtype=bool)
            anchors = np.zeros(len(lags), dtype=bool)
            for p in range(len(kind)):
                part = left & (at == p)
                if part.sum() < 8:
                    # a position where this curve has no taps left: its delay is one an earlier curve explains there –
                    # the most common (LSP's distance mode with no distance: the wet path lies on the dry one at 0).
                    # There the sources coincide: the clone sums their gains, each learned where they lie apart
                    here = at == p
                    if here.any():
                        v, n = np.unique(lags[here], return_counts=True)
                        anchors |= here & (lags == v[n.argmax()])
                    continue
                found, ok = controls_of(part)
                union += [c for c in found if c != w and c not in union]
                explained |= ok
                # (a position at one delay: the switch's own column carries it)
                if not found:
                    v, n = np.unique(lags[part], return_counts=True)
                    explained |= part & (lags == v[n.argmax()])
            groups = [(w,)] + [g for c in union for g in ((c,), (w, c))]
            attempt(groups, explained, anchors if anchors.any() else None)
    return best[1], best[2]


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
    stereo = data.get("inputs") is not None and data["inputs"].shape[1] >= 2
    ins, maxd = measure(renders, rate, data["inputs"] if stereo else None)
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
    pool = [(r["cond"], d) for r in linear for c in range(channels) for d, _, _ in r["lin"]["taps"][c]]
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
    curves = len(delays)

    every = np.stack([r["cond"] for r in renders]).astype(np.float64)
    predicted_curves = np.stack([np.clip(np.round(evaluate(every, kinds, m)), 0, maxd) for m in delays], axis=1).astype(np.int64)
    # the sources: every curve from every input (where the inputs differ; else the one input)
    candidates = [(j, i) for j in range(curves) for i in range(ins.I)]

    def fit_gains(sources):
        """the gains of every render at its measured delays (the curve can miss a tap by a sample where the plugin
        rounds a tie); sources from one input whose delays coincide cannot be told apart"""
        gains = np.zeros((len(renders), channels, len(sources)))
        share = np.zeros((len(renders), channels, len(sources)))
        apart = np.zeros(len(renders), dtype=bool)
        for n, r in enumerate(renders):
            D = predicted_curves[n].copy()
            for j in range(curves):
                near = [d for c in range(channels) for d, _, _ in r["lin"]["taps"][c] if abs(d - D[j]) <= 1]
                if near:
                    D[j] = near[0]
            atoms = [(i, int(D[j])) for j, i in sources]
            apart[n] = len(set(atoms)) == len(atoms)
            for c in range(channels):
                # only the sources the search found in this channel (an input the plugin does not route there would
                # take what the inputs' likeness leaves – at Calf's gains of 64³ far above ZERO)
                found = {(i, d) for d, _, i in r["lin"]["taps"][c]}
                on = [m for m, (i, d) in enumerate(atoms) if any((i, d + e) in found for e in (-1, 0, 1))]
                if not on:
                    continue
                sub = [atoms[m] for m in on]
                A = ins.gram(sub)
                b = np.array([r["lin"]["xc"][c][i][d] for i, d in sub], dtype=np.float64)
                g = np.linalg.lstsq(A + 1e-12 * float(np.abs(np.diag(A)).max()) * np.eye(len(sub)), b, rcond=None)[0]
                gains[n, c, on] = g
                share[n, c, on] = g ** 2 * ins.energy[[i for i, _ in sub]] / max(r["lin"]["power"][c], 1e-30)
        return gains, share, apart

    gains, share, apart = fit_gains(candidates)
    if ins.I > 1:
        # a source that carries next to nothing in every render and channel is none
        carried = [m for m in range(len(candidates)) if share[:, :, m].max() >= TAP_SHARE]
        if len(carried) < len(candidates):
            candidates = [candidates[m] for m in carried]
            gains, share, apart = fit_gains(candidates)
    S = len(candidates)
    predicted = predicted_curves[:, [j for j, _ in candidates]]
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
        r["linear"] = (D, G, [i for _, i in candidates])
        del r["lin"]

    if ins.I > 1:
        # measured: the input each source comes from
        inputs = [i for _, i in candidates]
    else:
        # the input each source comes from: the channel it feeds at the first render's settings (the defaults), where
        # that maps the sources one to one onto the channels; else each channel its own input
        base = np.abs(predicted_gains[0])
        inputs = [int(np.argmax(base[:, j])) for j in range(S)]
        if channels < 2 or len(set(inputs)) != S or any(base[inputs[j], j] < ZERO for j in range(S)):
            inputs = [-1] * S
    what = f"{S} {'delay' if S == 1 else 'delays'}" if ins.I == 1 else f"{S} pairs of an input and a delay ({curves} delay {'curve' if curves == 1 else 'curves'})"
    emit("info", message=(f"linear path: every channel is the input at {what} and gains that follow the controls "
                          f"({len(linear)} of {len(train)} training renders to {10 * math.log10(RESIDUAL):.0f} dB; "
                          f"gains on the log scale within {max(errors) if errors else 0:.2f} cross-validated"
                          f"{f'; {mixed} switch combinations with a sign that varies' if mixed else ''})"))
    return {"kinds": kinds, "knots": KNOTS, "logFloor": LOG_FLOOR, "sources": S, "channels": channels,
            "delays": [delays[j] for j, _ in candidates], "gains": models, "inputs": inputs, "stereo": ins.I > 1,
            "maxDelay": int(max(1, predicted.max()))}


def render(r, inputs=None):
    """the output the linear path gives for a render: (frames, channels) – over the whole capture (r["yall"]) from
    every input where the model's inputs were measured (inputs: data["inputs"]), else from the one input"""
    D, G, sources = r["linear"]
    if inputs is None:
        x = r["x"].astype(np.float64)[:, None]
        n = r["y"].shape[0]
    else:
        x = inputs.astype(np.float64)
        n = r["yall"].shape[0]
    out = np.zeros((n, G.shape[0]))
    for j, d in enumerate(D):
        src = x[:, max(sources[j], 0) if inputs is not None else 0]
        shifted = np.zeros(n)
        m = max(0, min(n - d, src.shape[0]))
        shifted[d:d + m] = src[:m]
        out += shifted[:, None] * G[:, j][None]
    return out
