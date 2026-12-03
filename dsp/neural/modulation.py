"""
Modulation path of the universal clone: a delay whose time an LFO moves (chorus, flanger, vibrato). An LSTM cannot
carry a delay of milliseconds that sweeps back and forth; it hears it as noise and settles on the dry signal plus an
average (GxChorus: 18 % error in every setting).

The neural test signal ends with a train of clicks (capture/src/signals.ts). Every click comes back after the delay
time of the moment its repeat leaves the plugin, so the times of the repeats trace

    d(t) = centre + depth · sin(ω t + φ)            (t in samples from the start of the input)

per render and channel (a stereo chorus runs its channels' LFOs apart). Repeats later than the click spacing are
unwrapped by continuity from the first click's repeat. Robust additive models – a curve per control, as the echo
path's time (echo.py) – explain centre, depth and rate from the knobs. The LFO restarts with the plugin, so its phase
at the input is ψ(channel) + ω · lead with one lead (pre-roll and whatever the plugin runs before) for all renders.

If the models explain enough renders, the clone adds m(t) = x(t − d(t)) per channel – read between samples with the
same 4-point Lagrange interpolation in training and in the clone – with a wet level from film(). The LFO cannot be
followed sample by sample over a whole render: a deep chorus (±27 ms) is off by many samples once the rate is off by a
thousandth of a hertz, which neither the clicks nor any curve over the knobs pins down (fitted to each whole render
the error falls to 3 %, predicted from the knobs it stays at 16 %). So the wet level learns phase-blind, as the tail
path's (reverb.deviation on third-octave levels), and such clones are judged by their spectrum: GxChorus's
validation settings 2.76 dB dry, 1.33 dB with the knob's wet level on m(t). The clone runs the same LFO from its
reset (NeuralEngine.h).
"""

import math

import numpy as np
import torch

import echo as echopath

SEGMENT = "clicks"
# a repeat closer to its click than this (samples) merges with the dry signal or the click's own ringing
MIN_TAP_SAMPLES = 2
# repeats quieter than this share of the loudest are lost in the noise (a flanger sweeping through zero)
QUIET_TAP = 0.1
# repeats a channel needs, and how far the delay must move (samples) to count as modulated
MIN_TAPS = 24
MIN_DEPTH = 1.0
# the sine must explain the repeat times this well: RMS deviation (samples) up to this share of the depth, at least 1
MAX_RESIDUAL_SHARE = 0.05
MAX_RESIDUAL = 3.0
# longest delay the path follows (seconds)
MAX_DELAY_SECONDS = 1.0
# LFO rates searched (Hz): the clicks (one every 20 ms) sample the LFO at 50 Hz
MIN_RATE, MAX_RATE = 0.03, 20.0
# an LFO under this rate (Hz) may show the clicks less than a period: measured with its centre and depth from the
# curves (measure_slow) when its trace moves by at least this share of the depth
SLOW_RATE, SLOW_SPAN = 1.5, 0.15
# the log feature of a control below this value is this value's
LOG_FLOOR = 1e-3
# weight of the curves' roughness against the fit (per row)
SMOOTHING = 1e-5
# a render is explained when the models give its centre, depth, rate and phase this close
TOL_SAMPLES, TOL_CENTRE, TOL_DEPTH = 2.0, 0.01, 0.05
TOL_RATE_HZ, TOL_RATE = 0.005, 0.003
TOL_PHASE = 0.6
# the path is used when the models explain at least this share of the training renders (and this many)
MIN_SHARE, MIN_RENDERS = 0.2, 16
# lead of the LFO searched (seconds before the input)
LEAD_RANGE = (-1.0, 4.0)
# feedback (the delayed signal fed back into the delay, a flanger's resonance): samples summed around a repeat (a
# repeat read between samples spreads over its neighbours, the sum stays), clicks it needs, how close the curve over
# the knobs must come, the largest gain the clone uses, and the smallest that counts at all
FEEDBACK_SPAN = 3
# a repeat that sweeps fast is smeared beyond the samples summed, the later one more: the ratio comes out low on most
# clicks, so an upper share of them (drowaudio-flanger: the 65th percentile is within 0.03 of the gain that matches the
# spectrum best)
FEEDBACK_PERCENTILE = 65
MIN_FEEDBACK_CLICKS = 8
TOL_FEEDBACK = 0.05
MAX_FEEDBACK = 0.99
MIN_FEEDBACK = 0.05
# the product of two controls is tried when the sums explain less than this share of the measured renders, and taken
# when it explains this share more
PRODUCT_TRY, PRODUCT_GAIN = 0.6, 0.1
# terms of the feedback's sum m(t) = Σ g^(k−1) x(t − D_k(t)) until |g|^k falls below this
FEEDBACK_FLOOR = 0.003


def segment(segments):
    """(start, length, amplitude, spacing in seconds) of the click train in the test signal, or None"""
    for s in segments or []:
        if s.get("kind") == SEGMENT:
            params = s.get("params", {})
            return s["start"], s["length"], float(params.get("amplitude", 0.5)), float(params.get("periodSeconds", 0.02))
    return None


def taps(y, start, length, period, amplitude):
    """arrival time (samples, fractional), offset from its click, level of the strongest repeat after every click"""
    clicks = start + period * np.arange(length // period)
    clicks = clicks[clicks + period + 1 < y.shape[0]]
    r = y.astype(np.float64)
    # the dry click (its gain the median over the train) is no repeat
    dry = float(np.median(r[clicks])) / amplitude
    r = r.copy()
    r[clicks] -= dry * amplitude
    at, offset, level = [], [], []
    for c in clicks:
        w = np.abs(r[c + MIN_TAP_SAMPLES: c + period])
        i = int(np.argmax(w))
        j = c + MIN_TAP_SAMPLES + i
        a, b, e = abs(r[j - 1]), w[i], abs(r[j + 1])
        curvature = a - 2 * b + e
        shift = float(np.clip(0.5 * (a - e) / curvature, -0.5, 0.5)) if curvature < 0 else 0.0
        at.append(j + shift)
        offset.append(j + shift - c)
        level.append(b)
    return np.array(at), np.array(offset), np.array(level), clicks


def fit_sine(t, d, rate, max_rate=None):
    """least squares d ≈ c + s·sin(ωt) + q·cos(ωt) over a grid of rates, refined; (hz, c, depth, phase, rms residual)"""
    def solve(hz):
        omega = 2 * math.pi * hz / rate
        A = np.stack([np.ones_like(t), np.sin(omega * t), np.cos(omega * t)], axis=1)
        co, *_ = np.linalg.lstsq(A, d, rcond=None)
        return float(((A @ co - d) ** 2).mean()), co

    best = None
    top = max_rate or MAX_RATE
    for hz in np.exp(np.linspace(math.log(MIN_RATE), math.log(top), int(3000 * math.log(top / MIN_RATE) / math.log(MAX_RATE / MIN_RATE)))):
        e, co = solve(hz)
        if best is None or e < best[0]:
            best = (e, hz, co)
    e, hz, co = best
    for h in np.linspace(hz * 0.997, hz * 1.003, 121):
        e2, co2 = solve(h)
        if e2 < e:
            e, hz, co = e2, h, co2
    return hz, float(co[0]), math.hypot(co[1], co[2]), math.atan2(co[2], co[1]), math.sqrt(e)


def wave(theta, shape):
    """the LFO's shape: a sine, or a triangle with the sine's peaks and zero crossings ((2/π)·asin(sin θ))"""
    return np.sin(theta) if shape == "sine" else (2 / math.pi) * np.arcsin(np.sin(theta))


def fit_triangle(t, d, rate, hz, phase):
    """a triangle LFO near the sine's rate and phase (a grid, least squares for centre and depth): as fit_sine"""
    best = None
    for h in np.linspace(hz * 0.99, hz * 1.01, 41):
        omega = 2 * math.pi * h / rate
        for p in np.linspace(phase - 0.6, phase + 0.6, 61):
            A = np.stack([np.ones_like(t), wave(omega * t + p, "triangle")], axis=1)
            co, *_ = np.linalg.lstsq(A, d, rcond=None)
            e = float(((A @ co - d) ** 2).mean())
            if best is None or e < best[0]:
                best = (e, h, co, p)
    e, h, co, p = best
    # a negative depth is the same triangle half a period on
    return h, float(co[0]), abs(float(co[1])), p + (math.pi if co[1] < 0 else 0.0), math.sqrt(e)


def trace(y, clicks_at, rate):
    """the delay the clicks' repeats trace in one channel: (times, delays) in samples, or None"""
    start, length, amplitude, period_seconds = clicks_at
    period = int(round(period_seconds * rate))
    at, offset, level, clicks = taps(y, start, length, period, amplitude)
    if level.size < MIN_TAPS or level.max() < 1e-4:
        return None
    strong = np.where(level > QUIET_TAP * level.max())[0]
    if strong.size < MIN_TAPS:
        return None
    # the first repeat heard is the first click's (the clicks before it are still on their way): its absolute time;
    # every later one continues from its neighbour (moves of less than half the click spacing between clicks)
    d = np.empty(strong.size)
    d[0] = at[strong[0]] - clicks[0]
    for n in range(1, strong.size):
        o = offset[strong[n]]
        d[n] = o + period * round((d[n - 1] - o) / period)
    return at[strong], d


def residual_limit(depth):
    """how far (RMS, samples) the fitted LFO may miss the traced delay"""
    return min(max(1.0, MAX_RESIDUAL_SHARE * depth), MAX_RESIDUAL)


def measure(y, clicks_at, rate, shape=None):
    """
    the LFO of one channel's answer to the clicks: {hz, centre, depth, phase, residual, shape} (samples), or None.
    shape forces the LFO's shape (a shallow triangle is as close to a sine as to a triangle: the plugin's shape)
    """
    traced = trace(y, clicks_at, rate)
    if traced is None:
        return None
    t, d = traced
    hz, centre, depth, phase, residual = fit_sine(t, d, rate)
    # once more without the repeats the sine does not explain (a click lost in a neighbour's ringing)
    omega = 2 * math.pi * hz / rate
    error = np.abs(centre + depth * np.sin(omega * t + phase) - d)
    keep = error < max(4 * float(np.median(error)), 1.0)
    if keep.sum() >= MIN_TAPS and not keep.all():
        hz, centre, depth, phase, residual = fit_sine(t[keep], d[keep], rate)
    found = "sine"
    if shape == "triangle" or (shape is None and residual > residual_limit(depth) and depth >= MIN_DEPTH):
        # a triangle LFO (a flanger's sweep at a constant speed) leaves a sine a few percent of its depth off
        tri = fit_triangle(t[keep], d[keep], rate, hz, phase) if keep.sum() >= MIN_TAPS else fit_triangle(t, d, rate, hz, phase)
        if tri[4] < residual or shape == "triangle":
            (hz, centre, depth, phase, residual), found = tri, "triangle"
    # (a train the unwrapping lost runs off to delays of seconds at the slowest rate searched)
    if depth < MIN_DEPTH or residual > residual_limit(depth) or centre - depth < 0:
        return None
    if hz < 1.01 * MIN_RATE or centre + depth > MAX_DELAY_SECONDS * rate:
        return None
    return {"hz": hz, "centre": centre, "depth": depth, "phase": phase, "residual": residual, "shape": found}


def measure_slow(y, clicks_at, rate, centre, depth, shape):
    """
    an LFO too slow for the clicks to hold a period (under ~1 Hz: 1.5 s of clicks), its centre and depth known from
    the curves: rate and phase from the stretch of its sweep they trace (a triangle's slope is 4 · depth · rate), as
    measure()'s result, or None. The trace must move by SLOW_SPAN of the depth, or the stretch says nothing.
    """
    traced = trace(y, clicks_at, rate)
    if traced is None or depth < MIN_DEPTH:
        return None
    t, d = traced
    best = None
    phases = np.linspace(-math.pi, math.pi, 181)[:-1]
    for _ in range(2):
        # outliers (a click lost in a neighbour's ringing) out after the first round
        if best is not None:
            omega = 2 * math.pi * best[1] / rate
            error = np.abs(centre + depth * wave(omega * t + best[2], shape) - d)
            keep = error < max(4 * float(np.median(error)), 1.0)
            if keep.sum() < MIN_TAPS:
                return None
            t, d = t[keep], d[keep]
        if np.ptp(d) < SLOW_SPAN * depth:
            return None
        rates = np.exp(np.linspace(math.log(MIN_RATE), math.log(SLOW_RATE), 400))
        for hz_grid, phase_grid in ((rates, phases), (None, None)):
            if hz_grid is None:
                # around the best: a finer grid
                hz_grid = np.linspace(best[1] * 0.97, best[1] * 1.03, 121)
                phase_grid = best[2] + np.linspace(-0.1, 0.1, 81)
            theta = (2 * math.pi * hz_grid[:, None, None] / rate) * t[None, None, :] + phase_grid[None, :, None]
            e = ((centre + depth * wave(theta, shape) - d[None, None, :]) ** 2).mean(axis=2)
            k = np.unravel_index(int(np.argmin(e)), e.shape)
            best = (float(e[k]), float(hz_grid[k[0]]), float(phase_grid[k[1]]))
    residual = math.sqrt(best[0])
    if residual > residual_limit(depth) or best[1] < 1.01 * MIN_RATE:
        return None
    return {"hz": best[1], "centre": centre, "depth": depth, "phase": float(wrap(best[2])), "residual": residual, "shape": shape}


def arrival(c, m, omega):
    """time t (samples) whose repeat leaves at t, read at t − d(t) = c (fixed point: d moves slower than time)"""
    t = c + m["centre"]
    for _ in range(40):
        t = c + m["centre"] + m["depth"] * float(wave(np.array(omega * t + m["phase"]), m["shape"]))
    return t


def feedback(y, clicks_at, rate, m):
    """
    the gain from one repeat of a click to the next (the delay's output fed back into its input): the sum of the
    samples around the second repeat over that around the first, an upper percentile over the clicks; None when too few clicks
    have both repeats before the next click (a chorus's long delay)
    """
    start, length, amplitude, period_seconds = clicks_at
    period = int(round(period_seconds * rate))
    clicks = start + period * np.arange(length // period)
    clicks = clicks[clicks + period + FEEDBACK_SPAN + 1 < y.shape[0]]
    r = y.astype(np.float64)
    dry = float(np.median(r[clicks])) / amplitude
    r = r.copy()
    r[clicks] -= dry * amplitude
    omega = 2 * math.pi * m["hz"] / rate
    total = lambda t: float(r[int(round(t)) - FEEDBACK_SPAN: int(round(t)) + FEEDBACK_SPAN + 1].sum())
    ratios = []
    for c in clicks[1:]:
        first = arrival(c, m, omega)
        second = arrival(first, m, omega)
        if first - c < FEEDBACK_SPAN + 1 or second - c > period - FEEDBACK_SPAN - 1 or second - first < 2 * FEEDBACK_SPAN + 1:
            continue
        a = total(first)
        if abs(a) > 1e-3:
            ratios.append(total(second) / a)
    if len(ratios) < MIN_FEEDBACK_CLICKS:
        return None
    # smearing makes the ratio smaller in size: the upper percentile away from zero (a negative gain: the lower)
    sign = 1.0 if np.median(ratios) >= 0 else -1.0
    return sign * float(np.percentile(sign * np.array(ratios), FEEDBACK_PERCENTILE))


def features(cond, kinds, products=()):
    """
    echo.py's features (a constant, hat functions per continuous control, one-hot positions) and the logarithm of
    every continuous control (floored at LOG_FLOOR): a depth that is the product of two controls is a sum of two
    logarithms, which hats on 24 knots cannot follow towards 0
    """
    logs = [np.log(np.maximum(cond[:, i], LOG_FLOOR))[:, None] for i, kind in enumerate(kinds) if kind is None]
    # products of two controls after all others (gx_flanger's feedback is FEEDBACK's times MIX's)
    pairs = [(cond[:, a] * cond[:, b])[:, None] for a, b in products]
    return np.concatenate([echopath.features(cond, kinds)] + logs + pairs, axis=1)


def evaluate(F, scale, weights):
    return echopath.evaluate(F, scale, weights)


def roughness(kinds):
    """second differences along every control's curve (its first knot is the left-out 0), as a penalty matrix"""
    columns = features(np.zeros((1, len(kinds))) + 0.5, kinds).shape[1]
    rows = []
    column = 1
    for kind in kinds:
        if kind is None:
            for k in range(1, echopath.KNOTS - 1):
                row = np.zeros(columns)
                for offset, weight in ((-1, 1.0), (0, -2.0), (1, 1.0)):
                    knot = k + offset
                    if knot > 0:
                        row[column + knot - 1] = weight
                rows.append(row)
            column += echopath.KNOTS - 1
        else:
            column += len(kind) - 1
    return np.array(rows).reshape(-1, columns)


def control_columns(kinds):
    """the feature columns of every control (column 0 is the constant; the log columns follow all hats)"""
    spans, column = [], 1
    for kind in kinds:
        width = echopath.KNOTS - 1 if kind is None else len(kind) - 1
        spans.append(list(range(column, column + width)))
        column += width
    for i, kind in enumerate(kinds):
        if kind is None:
            spans[i].append(column)
            column += 1
    return spans


def robust(F, target, values, scale, ok, tolerance, penalty):
    """robust least squares on the given columns: (weights, explained) or None"""
    use = ok.copy()
    weights = None
    for _ in range(12):
        if use.sum() < F.shape[1] // 4 + 2:
            return None
        A = F[use]
        weights = np.linalg.solve(A.T @ A + penalty * use.sum(), A.T @ target[use])
        error = np.abs(echopath.evaluate(F, scale, weights) - values)
        spread = float(np.median(error[use])) + 1e-12
        new = ok & (error < np.maximum(tolerance, 4 * spread))
        if (new == use).all():
            break
        use = new
    return weights, ok & (np.abs(echopath.evaluate(F, scale, weights) - values) < tolerance)


def fit_curve(cond, values, kinds, ok, tolerance, scales=("linear", "log"), products=()):
    """
    robust additive model (echo.py's features) on the linear or log scale, smooth along every control: (scale,
    weights, explained) or None. Only the controls that explain more settings take part – the measured settings are
    sparse (half of a chorus's random settings sweep too fast for the clicks), and a curve for a control that does not
    act (the chorus's level for its rate) fits the noise and spoils the others.
    """
    F = features(cond, kinds, products)
    D = roughness(kinds)
    D = np.concatenate([D, np.zeros((D.shape[0], F.shape[1] - D.shape[1]))], axis=1)
    penalty = SMOOTHING * D.T @ D + 1e-6 * np.eye(F.shape[1])
    spans = control_columns(kinds)
    # the products take part from the start (tried only where the sums alone fall short)
    always = list(range(F.shape[1] - len(products), F.shape[1]))
    best = None
    for scale in scales:
        target = np.log(np.maximum(values, 1e-6)) if scale == "log" else values
        chosen, current = [], None
        enough = max(2, 0.05 * ok.sum())

        def best_of(groups):
            step = None
            for group in groups:
                columns = [0] + [k for d in chosen + list(group) for k in spans[d]] + always
                found = robust(F[:, columns], target, values, scale, ok, tolerance, penalty[np.ix_(columns, columns)])
                if found is not None and (step is None or found[1].sum() > step[2][1].sum()):
                    step = (list(group), columns, found)
            return step

        while True:
            free = [c for c in range(len(kinds)) if c not in chosen]
            base = current[2][1].sum() if current is not None else 0
            step = best_of([(c,) for c in free])
            # a control joins when it explains at least 5 % more of the measured settings; when none does alone, two
            # may together (a flanger's centre is the sum of its depth and width controls – each alone explains none)
            if step is None or step[2][1].sum() < base + enough:
                step = best_of([(a, b) for i, a in enumerate(free) for b in free[i + 1:]])
                if step is None or step[2][1].sum() < base + enough:
                    break
            chosen.extend(step[0])
            current = step
        if current is None:
            continue
        weights = np.zeros(F.shape[1])
        weights[current[1]] = current[2][0]
        explained = current[2][1]
        if best is None or explained.sum() > best[2].sum():
            best = (scale, weights, explained)
    return best


def feedback_curve(rows, renders, clicks_at, rate, kinds, emit, names=None):
    """the feedback's gain over the knobs from the renders whose clicks show it: ("linear", weights) or None"""
    measured = [(i, feedback(renders[i]["y"][:, ch], clicks_at, rate, m)) for i, ch, m in rows]
    measured = [(i, g) for i, g in measured if g is not None]
    if len(measured) < MIN_RENDERS or max(abs(g) for _, g in measured) < MIN_FEEDBACK:
        return None
    cond = np.stack([renders[i]["cond"] for i, _ in measured])
    gains = np.array([g for _, g in measured])
    ok, tolerance = np.ones(len(gains), dtype=bool), np.full(len(gains), TOL_FEEDBACK)
    found = fit_curve(cond, gains, kinds, ok, tolerance, scales=("linear",))
    products = ()
    if found is None or found[2].mean() < PRODUCT_TRY:
        # a gain that is the product of two controls (one of them bipolar: no sum of logarithms either)
        continuous = [i for i, kind in enumerate(kinds) if kind is None]
        for pair in ((a, b) for n, a in enumerate(continuous) for b in continuous[n + 1:]):
            tried = fit_curve(cond, gains, kinds, ok, tolerance, scales=("linear",), products=(pair,))
            base = found[2].sum() if found is not None else 0
            if tried is not None and tried[2].sum() >= base + PRODUCT_GAIN * len(gains):
                found, products = tried, (pair,)
    if found is None:
        # no control moves it: one gain for all settings, if most agree on it
        middle = float(np.median(gains))
        if abs(middle) < MIN_FEEDBACK or (np.abs(gains - middle) < TOL_FEEDBACK).mean() < 0.5:
            return None
        weights = np.zeros(features(cond[:1], kinds).shape[1])
        weights[0] = middle
        found = ("linear", weights, np.abs(gains - middle) < TOL_FEEDBACK)
    predicted = evaluate(features(cond, kinds, products), "linear", found[1])
    if np.abs(predicted).max() < MIN_FEEDBACK:
        return None
    emit("info", message=(f"modulation path: feedback of {gains.min():.2f} … {gains.max():.2f} follows the controls in "
                          f"{int(found[2].sum())} of {len(gains)} measured renders"
                          + "".join(f" (with the product of {names[a] if names else a} and {names[b] if names else b})" for a, b in products)))
    return found[0], found[1], found[2], products


def wrap(a):
    return (a + math.pi) % (2 * math.pi) - math.pi


def fit_lead(omegas, phases, channels, weights, rate):
    """
    lead (samples) and phase per channel such that phase ≈ ψ(channel) + ω · lead: the lead that lines the phases of
    all renders up best (a coarse grid, then finer)
    """
    def score(lead):
        total = 0.0
        psi = []
        for ch in range(max(channels) + 1):
            sel = channels == ch
            if not sel.any():
                psi.append(0.0)
                continue
            z = (weights[sel] * np.exp(1j * (phases[sel] - omegas[sel] * lead))).sum()
            total += abs(z)
            psi.append(float(np.angle(z)))
        return total, psi

    rate_span = omegas.max() - omegas.min()
    if rate_span < 1e-9:
        return 0.0, score(0.0)[1]
    lo, hi = LEAD_RANGE
    # steps that move the fastest LFO's phase by at most 0.05 rad
    step = max(1.0, 0.05 / max(omegas.max(), 1e-9))
    best = None
    leads = np.arange(lo * rate, hi * rate, step)
    for lead in leads:
        s, psi = score(lead)
        if best is None or s > best[0]:
            best = (s, lead, psi)
    _, lead, _ = best
    for l in np.linspace(lead - step, lead + step, 41):
        s, psi = score(l)
        if s > best[0]:
            best = (s, l, psi)
    return float(best[1]), best[2]


def free_phases(rows, omega, channels, at, rate):
    """
    for an LFO that runs freely (its phase not tied to the reset: ZynChorus, ZynPhaser): the phase of every render and
    channel when its input begins, from the measured ones (rows: (render, channel, {hz, phase})), and one offset per
    channel. omega: the models' ω per render (radians per sample). A measured phase is moved to the models' rate so
    that both agree at `at` (the clicks' middle); a channel not measured takes another one's phase and the offset, a
    render not measured at all the offsets (an LFO that cannot be seen there).
    Returns (phases (renders, channels), offsets).
    """
    measured = {}
    for i, ch, m in rows:
        w = 2 * math.pi * m["hz"] / rate
        measured[(i, ch)] = wrap(m["phase"] + (w - omega[i]) * at)
    offsets = [0.0] * channels
    for ch in range(1, channels):
        z = sum(np.exp(1j * (measured[(i, ch)] - measured[(i, 0)])) for i in range(len(omega)) if (i, ch) in measured and (i, 0) in measured)
        offsets[ch] = float(np.angle(z)) if abs(z) > 0 else 0.0
    phases = np.zeros((len(omega), channels))
    for i in range(len(omega)):
        known = [ch for ch in range(channels) if (i, ch) in measured]
        for ch in range(channels):
            if (i, ch) in measured:
                phases[i, ch] = measured[(i, ch)]
            elif known:
                phases[i, ch] = wrap(measured[(i, known[0])] - offsets[known[0]] + offsets[ch])
            else:
                phases[i, ch] = offsets[ch]
    return phases, offsets


def analyse(data, parameters, segments, emit):
    """
    Finds an LFO-moved delay in the renders of a loaded profile. Returns the model (curves for centre, depth and rate,
    the lead and a phase per channel) and sets r["mod"] (channels × [centre, depth, ω, phase], samples and radians per
    sample, from the models) on every render, or returns None.
    """
    clicks_at = segment(segments)
    rate = data["rate"]
    renders = data["renders"]
    if clicks_at is None or not data["selected"]:
        return None
    channels = renders[0]["y"].shape[1]
    rows = []  # (render index, channel, measured)
    for i, r in enumerate(renders):
        if r["purpose"] == "validate":
            continue
        for ch in range(channels):
            m = measure(r["y"][:, ch], clicks_at, rate)
            if m is not None:
                rows.append((i, ch, m))
    train = [i for i, r in enumerate(renders) if r["purpose"] != "validate"]
    measured = {i for i, _, _ in rows}
    if len(measured) < max(MIN_RENDERS, MIN_SHARE * len(train)):
        if measured:
            emit("info", message=f"no modulation path: a delay moved by an LFO in only {len(measured)} of {len(train)} training renders")
        return None
    # one shape for the plugin: the one most renders show; the others measured again with it (a shallow triangle –
    # drowaudio's lowest Intensity – fits a sine as well; left out, the curves lost the low end), else left out
    shapes = [m["shape"] for _, _, m in rows]
    shape = max(set(shapes), key=shapes.count)
    rows = [(i, ch, m if m["shape"] == shape else measure(renders[i]["y"][:, ch], clicks_at, rate, shape)) for i, ch, m in rows]
    rows = [row for row in rows if row[2] is not None]
    kinds = echopath.control_kinds(data["selected"], parameters, data["positions"])
    tolerances = {"centre": lambda v: np.maximum(TOL_SAMPLES, TOL_CENTRE * v), "depth": lambda v: np.maximum(TOL_SAMPLES, TOL_DEPTH * v),
                  "rate": lambda v: np.maximum(TOL_RATE_HZ, TOL_RATE * v)}
    curves = {}
    for name in ("centre", "depth", "rate"):
        values = np.array([m["hz" if name == "rate" else name] for _, _, m in rows])
        found = fit_curve(np.stack([renders[i]["cond"] for i, _, _ in rows]), values, kinds, np.ones(len(rows), dtype=bool), tolerances[name](values))
        if found is None:
            emit("info", message=f"no modulation path: the LFO's {name} does not follow the controls")
            return None
        curves[name] = found
    # renders whose LFO is too slow for the clicks to hold a period: rate and phase with the curves' centre and depth,
    # then the rate's curve once more with them (else it guesses the low end: drowaudio's slowest settings 7 dB off)
    F = lambda c, name: evaluate(features(c, kinds), curves[name][0], curves[name][1])
    have = {(i, ch) for i, ch, _ in rows}
    slow = []
    for i in (i for i, r in enumerate(renders) if r["purpose"] != "validate"):
        c1 = renders[i]["cond"][None]
        if float(F(c1, "rate")[0]) > SLOW_RATE:
            continue
        for ch in range(channels):
            if (i, ch) not in have:
                m = measure_slow(renders[i]["y"][:, ch], clicks_at, rate, float(F(c1, "centre")[0]), float(F(c1, "depth")[0]), shape)
                if m is not None:
                    slow.append((i, ch, m))
    if slow:
        rows = rows + slow
        hz = np.array([m["hz"] for _, _, m in rows])
        found = fit_curve(np.stack([renders[i]["cond"] for i, _, _ in rows]), hz, kinds, np.ones(len(rows), dtype=bool), tolerances["rate"](hz))
        if found is not None:
            curves["rate"] = found
        else:
            rows = rows[:len(rows) - len(slow)]
            slow = []
        if slow:
            emit("info", message=f"modulation path: {len({i for i, _, _ in slow})} renders with an LFO too slow for a whole period in the clicks measured with the curves' centre and depth")
    cond = np.stack([renders[i]["cond"] for i, _, _ in rows])
    centre = np.array([m["centre"] for _, _, m in rows])
    depth = np.array([m["depth"] for _, _, m in rows])
    hz = np.array([m["hz"] for _, _, m in rows])
    explained = curves["rate"][2].copy()
    for name, values in (("centre", centre), ("depth", depth)):
        explained &= np.abs(F(cond, name) - values) < tolerances[name](values)
    # the lead from the renders whose LFO the models explain (measured rates: the phases were measured with them)
    omega = 2 * math.pi * hz / rate
    chans = np.array([ch for _, ch, _ in rows])
    phases = np.array([m["phase"] for _, _, m in rows])
    weights = np.where(explained, 1.0, 0.0)
    lead, psi = fit_lead(omega[explained], phases[explained], chans[explained], weights[explained], rate) if explained.any() else (0.0, [0.0] * channels)
    psi = (psi + [0.0] * channels)[:channels]
    predicted_omega = 2 * math.pi * F(cond, "rate") / rate
    phase_error = np.abs([wrap(p - (psi[ch] + w * lead)) for p, ch, w in zip(phases, chans, predicted_omega)])
    tied = explained & (phase_error < TOL_PHASE)
    count = len({rows[k][0] for k in np.where(tied)[0]})
    needed = max(MIN_RENDERS, MIN_SHARE * len(train))
    free = None
    if count < needed:
        # an LFO whose rate, centre and depth follow the controls but whose phase does not follow the reset runs
        # freely: every render gets the phase measured in it, the clone starts anywhere (one cannot hear where)
        loose = len({rows[k][0] for k in np.where(explained)[0]})
        if loose < needed:
            emit("info", message=f"no modulation path: the LFO follows the controls in only {count} of {len(train)} training renders")
            return None
        count = loose
        every_rows = rows + [(i, ch, m) for i, r in enumerate(renders) if r["purpose"] == "validate"
                             for ch in range(channels) for m in [measure(r["y"][:, ch], clicks_at, rate, shape)] if m is not None]
        w_every = 2 * math.pi * F(np.stack([r["cond"] for r in renders]), "rate") / rate
        free, psi = free_phases(every_rows, w_every, channels, clicks_at[0] + clicks_at[1] / 2, rate)
        lead = 0.0
    fed = feedback_curve(rows, renders, clicks_at, rate, kinds, emit, data.get("names"))
    every = np.stack([r["cond"] for r in renders])
    c_all, d_all, w_all = F(every, "centre"), F(every, "depth"), 2 * math.pi * F(every, "rate") / rate
    g_all = np.clip(evaluate(features(every, kinds, fed[3]), "linear", fed[1]), -MAX_FEEDBACK, MAX_FEEDBACK) if fed else np.zeros(len(renders))
    shortest = 2.0 if fed else 1.0
    longest = 0.0
    for i, (r, c, d, w, g) in enumerate(zip(renders, c_all, d_all, w_all, g_all)):
        d = max(float(d), 0.0)
        c = max(float(c), d + shortest)
        r["mod"] = np.array([[c, d, w, free[i, ch] if free is not None else psi[ch] + w * lead, g] for ch in range(channels)], dtype=np.float64)
        r["modShape"] = shape
        longest = max(longest, c + d)
    emit("info", message=(f"modulation path: a {shape} LFO moves a delay of {centre.min() / rate * 1000:.1f} … {centre.max() / rate * 1000:.1f} ms at "
                          f"{hz.min():.2f} … {hz.max():.2f} Hz follows the controls in {count} of {len(train)} training renders"
                          + (" – it runs freely (its phase does not follow the reset)" if free is not None else "")))
    return {
        "shape": shape,
        "kinds": kinds,
        "knots": echopath.KNOTS,
        "centre": {"scale": curves["centre"][0], "weights": [float(v) for v in curves["centre"][1]]},
        "depth": {"scale": curves["depth"][0], "weights": [float(v) for v in curves["depth"][1]]},
        "rate": {"scale": curves["rate"][0], "weights": [float(v) for v in curves["rate"][1]]},
        # the delay's output fed back into its input (None: none): its gain over the knobs, linear
        "feedback": {"scale": "linear", "weights": [float(v) for v in fed[1]], "products": [[int(a), int(b)] for a, b in fed[3]]} if fed else None,
        # phase of each channel's LFO when the input begins is phases[ch] + ω · lead (ω in radians per sample); the
        # clone starts it at phases[ch] + ω · afterReset (the capture's pre-roll ran in between)
        "phases": [float(p) for p in psi],
        "lead": lead,
        # a free LFO: the clone starts it at phases[ch] (only the channels' offsets were measured)
        "free": free is not None,
        "afterReset": 0.0 if free is not None else lead - data.get("prerollSeconds", 0.5) * rate,
        "maxDelay": int(math.ceil(1.25 * longest)) + 8,
    }


def signal(x, params, starts, length, shape="sine"):
    """
    m(t) for windows: x (N,) the input on the device, params (B, 4 or 5) [centre, depth, ω, phase, feedback], starts
    (B,) – 4-point Lagrange between the samples (echo.lagrange_weights, as the clone). Without feedback m(t) =
    x(t − d(t)); with a gain g the delay's output runs through it again, m(t) = x(t − d(t)) + g · m(t − d(t)), summed
    as Σ g^(k−1) x(t − D_k(t)) with D_1 = d(t), D_(k+1) = D_k + d(t − D_k) until |g|^k is negligible (the clone runs the
    recursion itself; its every pass reads between samples once more, which only dulls the highest frequencies)
    """
    device = x.device
    t = torch.as_tensor(starts, device=device, dtype=torch.float64)[:, None] + torch.arange(length, device=device, dtype=torch.float64)[None]
    p = params.to(device=device, dtype=torch.float64)
    g = p[:, 4:5] if p.shape[1] > 4 else torch.zeros_like(p[:, :1])
    shortest = 2.0 if bool((g != 0).any()) else 1.0

    def delay(at):
        lfo = torch.sin(p[:, 2:3] * at + p[:, 3:4])
        if shape == "triangle":
            lfo = (2 / math.pi) * torch.asin(torch.clamp(lfo, -1.0, 1.0))
        return torch.clamp(p[:, :1] + p[:, 1:2] * lfo, min=shortest)

    def read(D):
        i = torch.floor(D)
        f = (D - i).float()
        out = torch.zeros(t.shape, device=device, dtype=torch.float32)
        for k, h in zip((-1, 0, 1, 2), echopath.lagrange_weights(f)):
            idx = (t - i - k).long()
            valid = (idx >= 0) & (idx < n)
            out = out + h * torch.where(valid, x[idx.clamp(0, n - 1)], torch.zeros((), device=device))
        return out

    n = x.shape[0]
    largest = float(g.abs().max())
    terms = 1 if largest == 0 else min(400, int(math.ceil(math.log(FEEDBACK_FLOOR) / math.log(largest))) + 1)
    D = delay(t)
    out = read(D)
    weight = torch.ones_like(g)
    for _ in range(terms - 1):
        weight = weight * g
        D = D + delay(t - D)
        if bool((t - D < -4).all()):
            break
        out = out + weight.float() * read(D)
    return out
