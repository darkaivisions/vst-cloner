"""
Level history for the universal clone: a compressor's gain follows the input level over its attack and release –
up to seconds – but the network trains on windows of a tenth of a second and an LSTM forgets within tens of
milliseconds. So it also hears the input level as followers with fixed time constants, from milliseconds to
seconds; its knobs then pick and blend what their attack and release need (a level detector in a box).

Per sample, from the input x alone (the same computation in NeuralEngine.h, in double precision):
  L(t) = 10·log10(x(t)² + 1e-12)                                    (dB, floor −120)
  peak k:  e(t) = max(L(t), e(t−1) − d_k)                            (instant attack, release d_k dB per sample)
  rms k:   p(t) = p(t−1) + a_k·(x(t)² − p(t−1)),  10·log10(p(t) + 1e-12)
each scaled as (dB + 60) / 30, starting from silence (e = −120 dB, p = 0) like the plugin after a reset.
"""

import numpy as np

# peak followers: seconds to fall by 20 dB
PEAK_RELEASE = (0.05, 0.4, 3.0)
# power followers: time constant in seconds
RMS_TIME = (0.005, 0.05, 0.5)
FEATURES = len(PEAK_RELEASE) + len(RMS_TIME)
FLOOR_DB = -120.0
OFFSET_DB, SCALE_DB = 60.0, 30.0


def coefficients(rate):
    """per-sample decay of each peak follower (dB) and smoothing factor of each power follower"""
    decay = [20.0 / (t * rate) for t in PEAK_RELEASE]
    smooth = [1.0 - np.exp(-1.0 / (t * rate)) for t in RMS_TIME]
    return decay, smooth


def features(x, rate):
    """(len(x), FEATURES) float32 – the followers over the whole signal, from silence"""
    x = np.asarray(x, dtype=np.float64)
    power = x * x
    level = 10.0 * np.log10(power + 1e-12)
    t = np.arange(x.shape[0], dtype=np.float64)
    decay, smooth = coefficients(rate)
    out = []
    for d in decay:
        # max over the past of L(s) − d·(t − s): a running maximum of L + d·t (exact, no loop)
        out.append(np.maximum.accumulate(level + d * t) - d * t)
    for a in smooth:
        out.append(10.0 * np.log10(one_pole(power, a) + 1e-12))
    return ((np.stack(out, axis=1) + OFFSET_DB) / SCALE_DB).astype(np.float32)


def one_pole(v, a):
    """p(t) = p(t−1) + a·(v(t) − p(t−1)) from p = 0, in blocks: within a block the recursion is a weighted cumulative
    sum (exact up to rounding; blocks keep (1 − a)^−n finite)"""
    out = np.empty_like(v)
    p, block = 0.0, 2048
    r = 1.0 - a
    for s in range(0, v.shape[0], block):
        seg = v[s:s + block]
        k = np.arange(1, seg.shape[0] + 1, dtype=np.float64)
        # p(s+k−1) = r^k·p + a·Σ_{j<k} r^(k−1−j)·seg[j]
        weights = r ** -np.arange(seg.shape[0], dtype=np.float64)
        out[s:s + seg.shape[0]] = r ** k * p + a * r ** (k - 1) * np.cumsum(seg * weights)
        p = out[s + seg.shape[0] - 1]
    return out


def describe(rate):
    """what the plugin needs to compute the same features (model.json)"""
    decay, smooth = coefficients(rate)
    return {"peakDecayDb": decay, "rmsSmooth": smooth, "offsetDb": OFFSET_DB, "scaleDb": SCALE_DB, "floorDb": FLOOR_DB}
