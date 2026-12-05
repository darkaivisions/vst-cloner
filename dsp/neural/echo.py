"""
Echo path of the universal clone: long delays an LSTM cannot remember.

Before training, the impulse response of every render is estimated by deconvolution (the input is known) and its
strongest late peak taken as the echo time. An additive model – one curve per control, on the sample scale (times
that add up) or the log scale (times that multiply) – is fitted to those times robustly: renders it does not explain
(no echo, an echo outside the render, a plugin that wraps its buffer) are left out. If it explains enough renders,
the network gets a feedback delay whose time the knobs set through that model, and whose wet level, feedback and two
filters the knobs set through the FiLM network like everything else:

    W = Hin·D·X / (1 − g·Hloop·D)

Hin and Hloop are biquads (poles kept inside the unit circle by reflection coefficients); Hloop is scaled down to a
peak gain of at most 1, so the loop never gains (a one-pole lowpass in the loop was not enough: ZamDelay's unseen
settings with much feedback and a high LPF stayed at 50–160 %).

w is both an extra input of the LSTM and added to the output (wet). In training it is computed over the whole render
in the frequency domain (exact fractional delay), so it reaches as far back as the render goes; the clone runs the
same recursion sample by sample (NeuralEngine.h).
"""

import math

import numpy as np
import torch

# FFT length for the echo over a whole render (≈ 21.8 s at 48 kHz; renders are ~11 s – shorter than the FFT, else
# the response wraps around and shows an echo at the render's length)
NFFT = 1 << 20
# echoes earlier than this belong to the LSTM (it remembers ~20 ms well)
MIN_SECONDS = 0.02
# a late peak this far above the median of the late impulse response is an echo
MIN_STRENGTH = 30.0
# … and this far above the impulse response 2 … 10 ms either side of it: an echo is a sharp copy, while a filter that
# rings (a graphic EQ's 32 Hz band) peaks broadly – ZamDelay's echoes stand 8× and more above their surroundings in 99 %
# of the renders, ZamGEQ31's ringing at most 0.7×
MIN_SHARPNESS = 3.0
SHARP_NEAR, SHARP_FAR = 0.002, 0.01
# knots per continuous control in the time model
KNOTS = 24
# rows of film() per biquad: b0, b1, b2 and two reflection coefficients
BIQUAD_ROWS = 5
# reflection coefficients stay below this (poles inside the unit circle)
POLE_LIMIT = 0.995
# frequencies at which the loop filter's peak gain is taken (the same grid in NeuralEngine.h)
PEAK_POINTS = 512
# a render is explained when the model's time is this close (samples, or relative)
TOL_SAMPLES, TOL_REL = 8.0, 0.0005
# the echo path is used when the model explains at least this share of the training renders (and this many)
MIN_SHARE, MIN_RENDERS = 0.2, 16
# the channels' echoes are apart (a model per channel) in at least this share of the renders with an echo in both
DIFFER_SHARE = 0.3


def without_clicks(x, y, segments):
    """
    x with the click train silenced: its clicks every 20 ms deconvolve into a peak at a multiple of 20 ms wherever the
    plugin answers them non-linearly (ZamGate: 'echoes' of exactly 20, 40, 100 ms in 95 of 351 renders). y keeps
    them – a long delay's echoes of the noise land there (ZamDelay: 399 → 248 renders explained with y silenced too);
    the answers to clicks the input then lacks are only noise to the deconvolution.
    """
    clicks = next((s for s in segments if s.get("kind") == "clicks"), None)
    if clicks is None:
        return x, y
    a, b = clicks["start"], clicks["start"] + clicks["length"]
    x = x.copy()
    x[a:b] = 0.0
    return x, y


def detect(x, y, rate):
    """(lag in samples, strength) of the strongest echo, strength 0 when the peak is not sharp; y: (frames, channels)"""
    X = np.fft.rfft(x, NFFT)
    regular = 1e-3 * np.mean(np.abs(X) ** 2)
    responses = [np.fft.irfft(np.fft.rfft(y[:, ch], NFFT) * np.conj(X) / (np.abs(X) ** 2 + regular), NFFT)[: y.shape[0]] for ch in range(y.shape[1])]
    a = sum(np.abs(h) for h in responses)
    start = int(MIN_SECONDS * rate)
    late = a[start:]
    if late.size < 3:
        return 0.0, 0.0
    k = int(np.argmax(late))
    strength = float(late[k] / (np.median(late) + 1e-12))
    k += start
    near, far = int(SHARP_NEAR * rate), int(SHARP_FAR * rate)
    around = np.concatenate([a[max(0, k - far):max(0, k - near)], a[k + near:k + far]])
    if around.size and a[k] < MIN_SHARPNESS * around.max():
        strength = 0.0
    return subsample_peak(responses, k), strength


def subsample_peak(responses, k, half=32, steps=64):
    """
    Position of the peak near sample k between the samples: the responses interpolated band-limited (Hann-windowed
    sinc over ±half samples) at 1/steps sample. A parabola through three samples is off by up to half a sample, which
    on an echo of noise is already an error of tens of percent.
    """
    n = len(responses[0])
    lo, hi = max(0, k - half - 2), min(n, k + half + 3)
    t = k + np.arange(-steps, steps + 1) / steps
    idx = np.arange(lo, hi)
    d = t[:, None] - idx[None]
    kernel = np.sinc(d) * np.where(np.abs(d) < half, 0.5 + 0.5 * np.cos(np.pi * d / half), 0.0)
    level = sum(np.abs(kernel @ h[lo:hi]) for h in responses)
    return float(t[int(np.argmax(level))])


def control_kinds(selected, parameters, positions):
    """per conditioning input: None (continuous) or the values of its positions"""
    by_index = {p["index"]: p for p in parameters}
    kinds = []
    for index, pos in zip(selected, positions):
        p = by_index[index]
        steps = p.get("numSteps", 0) or 0
        if pos:
            kinds.append([float(v) for v in pos["values"]])
        elif p.get("discrete") and 2 <= steps <= 64:
            kinds.append([k / (steps - 1) for k in range(steps)])
        else:
            kinds.append(None)
    return kinds


def features(cond, kinds):
    """constant, hat functions on KNOTS knots per continuous control (the first left out), one-hot positions (the first
    left out)"""
    cols = [np.ones((cond.shape[0], 1))]
    for i, kind in enumerate(kinds):
        v = cond[:, i]
        if kind is None:
            knots = np.linspace(0, 1, KNOTS)
            cols.append(np.clip(1 - np.abs(v[:, None] - knots[None]) * (KNOTS - 1), 0, None)[:, 1:])
        else:
            values = np.asarray(kind)
            position = np.argmin(np.abs(v[:, None] - values[None]), axis=1)
            cols.append(np.eye(len(values))[position][:, 1:])
    return np.concatenate(cols, axis=1)


def fit(cond, lags, kinds, ok):
    """Robust least squares on both scales; returns (scale, weights, explained) of the one that explains more."""
    F = features(cond, kinds)
    tol = np.maximum(TOL_SAMPLES, TOL_REL * lags)
    best = None
    for scale in ("linear", "log"):
        target = np.log(np.maximum(lags, 1.0)) if scale == "log" else lags
        use = ok.copy()
        for _ in range(12):
            if use.sum() < F.shape[1] // 4 + 2:
                break
            A = F[use]
            weights = np.linalg.solve(A.T @ A + 1e-6 * np.eye(A.shape[1]), A.T @ target[use])
            error = np.abs(evaluate(F, scale, weights) - lags)
            spread = np.median(error[use]) + 1e-9
            new = ok & (error < np.maximum(tol, 4 * spread))
            if (new == use).all():
                break
            use = new
        if use.sum() < F.shape[1] // 4 + 2:
            continue
        explained = ok & (np.abs(evaluate(F, scale, weights) - lags) < tol)
        if best is None or explained.sum() > best[2].sum():
            best = (scale, weights, explained)
    return best


def evaluate(F, scale, weights):
    p = F @ weights
    return np.exp(np.clip(p, -50, 50)) if scale == "log" else p


def predict(cond, kinds, scale, weights):
    return evaluate(features(cond, kinds), scale, weights)


def analyse(data, parameters, emit, per_channel=True):
    """
    Finds the echo in the renders of a loaded profile. Returns the time model ({scale, kinds, knots, weights}) and sets
    r["lag"] (samples, 0 = none) on every render, or returns None when the plugin shows no consistent echo. Where the
    channels' echoes follow different controls (per_channel; a dual delay), one model per channel ("channels": [{scale,
    weights}, …]) and r["lags"] per channel – the network then hears which channel it computes.
    """
    rate = data["rate"]
    renders = data["renders"]
    length = renders[0]["x"].shape[0]
    train = np.array([r["purpose"] != "validate" for r in renders])
    if not data["selected"]:
        return None
    cond = np.stack([r["cond"] for r in renders])
    kinds = control_kinds(data["selected"], parameters, data["positions"])
    channels = renders[0]["y"].shape[1]
    if channels >= 2 and per_channel:
        found = analyse_channels(data, cond, kinds, train, length, emit)
        if found is not None:
            return found
    lags, strengths = [], []
    for r in renders:
        lag, strength = detect(*without_clicks(r["x"], r["y"], data["segments"]), rate)
        lags.append(lag)
        strengths.append(strength)
    lags, strengths = np.array(lags), np.array(strengths)
    ok = train & (strengths > MIN_STRENGTH) & (lags < length - 0.05 * rate)
    if ok.sum() < MIN_RENDERS:
        return None
    found = fit(cond, lags, kinds, ok)
    if found is None:
        return None
    scale, weights, explained = found
    if explained.sum() < max(MIN_RENDERS, MIN_SHARE * train.sum()):
        emit("info", message=f"no echo path: the echo time follows the controls in only {explained.sum()} of {train.sum()} training renders")
        return None
    predicted = predict(cond, kinds, scale, weights)
    for r, p in zip(renders, predicted):
        r["lag"] = float(p) if 2.0 <= p < NFFT // 2 else 0.0
    times = lags[explained] / rate * 1000
    emit("info", message=f"echo path: the echo time ({times.min():.0f} … {times.max():.0f} ms) follows the controls in {explained.sum()} of {train.sum()} training renders ({scale} scale)")
    # the clone's delay line: room for the longest time the model gives the measured settings, and some more
    longest = max([r["lag"] for r in renders] + [float(lags[explained].max())])
    # (share: of the training renders the curve explains – train.py weighs it against crosstalk; not exported)
    return {"scale": scale, "kinds": kinds, "knots": KNOTS, "weights": [float(w) for w in weights], "maxLag": int(math.ceil(1.25 * longest)) + 8,
            "share": float(explained.sum() / max(1, train.sum()))}


def analyse_channels(data, cond, kinds, train, length, emit):
    """
    the echo of every channel on its own: where the channels' times differ in at least DIFFER_SHARE of the renders that
    show an echo in both, and a model per channel explains enough of its renders, one time model per channel
    """
    rate = data["rate"]
    renders = data["renders"]
    channels = renders[0]["y"].shape[1]
    lags = np.zeros((len(renders), channels))
    strengths = np.zeros((len(renders), channels))
    for i, r in enumerate(renders):
        for ch in range(channels):
            lags[i, ch], strengths[i, ch] = detect(*without_clicks(r["x"], r["y"][:, ch:ch + 1], data["segments"]), rate)
    ok = train[:, None] & (strengths > MIN_STRENGTH) & (lags < length - 0.05 * rate)
    both = ok.all(axis=1)
    if both.sum() < MIN_RENDERS:
        return None
    apart = np.abs(lags[both, 0] - lags[both, 1]) > np.maximum(TOL_SAMPLES, TOL_REL * lags[both].max(axis=1))
    if apart.mean() < DIFFER_SHARE:
        return None
    models = []
    for ch in range(channels):
        found = fit(cond, lags[:, ch], kinds, ok[:, ch])
        if found is None or found[2].sum() < max(MIN_RENDERS, MIN_SHARE * train.sum()):
            emit("info", message=f"no echo path per channel: channel {ch}'s echo time follows the controls in only {0 if found is None else int(found[2].sum())} of {int(train.sum())} training renders")
            return None
        models.append(found)
    predicted = np.stack([predict(cond, kinds, scale, weights) for scale, weights, _ in models], axis=1)
    for r, p in zip(renders, predicted):
        r["lags"] = [float(v) if 2.0 <= v < NFFT // 2 else 0.0 for v in p]
        r["lag"] = r["lags"][0]
    parts = []
    for ch, (scale, _, explained) in enumerate(models):
        times = lags[explained, ch] / rate * 1000
        parts.append(f"channel {ch}: {times.min():.0f} … {times.max():.0f} ms in {int(explained.sum())}")
    emit("info", message=f"echo path per channel: the channels' echo times follow the controls apart ({'; '.join(parts)} of {int(train.sum())} training renders)")
    longest = max([max(r["lags"]) for r in renders] + [float(lags[m[2], ch].max()) for ch, m in enumerate(models)])
    first = models[0]
    return {"scale": first[0], "kinds": kinds, "knots": KNOTS, "weights": [float(w) for w in first[1]],
            "channels": [{"scale": scale, "weights": [float(w) for w in weights]} for scale, weights, _ in models],
            "maxLag": int(math.ceil(1.25 * longest)) + 8, "share": float(min(m[2].sum() for m in models) / max(1, train.sum()))}


def spectra(renders, device):
    """input spectrum of every render (they share the input, so computed once)"""
    X = torch.fft.rfft(torch.from_numpy(renders[0]["x"]).to(device), NFFT)
    for r in renders:
        r["Xf"] = X


def lagrange_weights(f):
    """4-point Lagrange interpolation at fraction f between the taps at delay i−1, i, i+1, i+2 (as NeuralEngine.h)"""
    return ((-f * (f - 1) * (f - 2) / 6), ((f + 1) * (f - 1) * (f - 2) / 2), (-(f + 1) * f * (f - 2) / 2), ((f + 1) * f * (f - 1) / 6))


def lagrange_delay(omega, lag):
    """
    Frequency response of the clone's fractional delay: the network learns with the delay the clone computes (an
    exact fractional delay would let it rely on highs the interpolation in the clone loses)
    """
    i = torch.floor(lag)[:, None]
    f = (lag[:, None] - i)
    D = 0
    for k, h in zip((-1, 0, 1, 2), lagrange_weights(f)):
        D = D + h * torch.exp(-1j * omega[None] * (i + k))
    return D


def biquad(raw):
    """film() rows (B, 5) → numerator (B, 3) and denominator (B, 3) of a stable biquad"""
    k1 = POLE_LIMIT * torch.tanh(raw[:, 3])
    k2 = POLE_LIMIT * torch.tanh(raw[:, 4])
    one = torch.ones_like(k1)
    return raw[:, :3], torch.stack([one, k1 * (1 + k2), k2], dim=1)


def response(b, a, omega):
    """frequency response of biquads (B, 3)/(B, 3) at omega (N,) → (B, N)"""
    z1 = torch.exp(-1j * omega)[None]
    z2 = z1 * z1
    return (b[:, :1] + b[:, 1:2] * z1 + b[:, 2:3] * z2) / (a[:, :1] + a[:, 1:2] * z1 + a[:, 2:3] * z2)


def loop_scale(b, a):
    """1 / max(1, peak gain) of the loop filter on PEAK_POINTS frequencies from 0 to Nyquist"""
    omega = torch.linspace(0, math.pi, PEAK_POINTS, device=b.device)
    return 1 / torch.clamp(response(b, a, omega).abs().max(dim=1).values, min=1.0)


def echo_signal(Xf, lag, g, filter_in, filter_loop):
    """w over the whole render: Xf (B, NFFT/2+1), lag and g (B,), filters (B, 5) → (B, NFFT); lag 0 gives silence"""
    k = torch.arange(Xf.shape[1], device=Xf.device, dtype=torch.float32)
    omega = 2 * math.pi * k / NFFT
    D = lagrange_delay(omega, lag)
    bi, ai = biquad(filter_in)
    bl, al = biquad(filter_loop)
    Hin = response(bi, ai, omega)
    Hloop = response(bl, al, omega) * loop_scale(bl, al)[:, None]
    W = Hin * D * Xf / (1 - g[:, None] * Hloop * D)
    return torch.fft.irfft(W, NFFT) * (lag[:, None] > 0)
