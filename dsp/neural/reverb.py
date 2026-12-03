"""
Tail path of the universal clone: reverb tails, which neither an LSTM nor a sample-by-sample loss can learn – a
diffuse tail is noise, and any clone's tail differs from the original's sample by sample however right it sounds.

If the impulse responses of the renders (deconvolution, see echo.py) keep a diffuse part beyond TAIL_START, the
network gets a tail: the input convolved with decaying noise, one octave band of noise per band, whose level and
decay time per band and whose predelay the knobs set through the FiLM network:

    h(t) = amount · Σ_b exp(gain_b) · exp(−(t − pre) / decay_b) · onset(t − pre) · n_b(t)

Each channel has noise of its own (a stereo original's tail is decorrelated). The LSTM still learns the sample-exact
part with the error-to-signal ratio; the tail learns from a phase-blind loss on third-octave levels of short frames of
LSTM + tail (the LSTM's part held fixed), close to spectralDeviationDb in clone/src/dsp/spectral.ts.
"""

import math

import numpy as np
import torch

# FFT length for the input convolved with the tail over a whole render (renders ~11 s, tails up to TAIL_SECONDS)
NFFT = 1 << 20
# the tail's length (the clone convolves with the same length)
TAIL_SECONDS = 6.0
# octave bands of the noise: centres 31.25 Hz … 16 kHz
BAND_CENTRES = [31.25 * 2 ** i for i in range(10)]
BANDS = len(BAND_CENTRES)
# film() rows: gain per band, decay per band, predelay, amount. The amount is a linear factor on the whole tail: a
# volume control that silences the plugin (MVerb's gain at 0: −82 dBFS) needs the tail at zero, which band gains on a
# log scale reach only at −∞ – a smooth FiLM net left them 8 dB down and the tail at −36 dBFS there. A linear factor
# goes to zero as easily as the network's dry row.
ROWS = 2 * BANDS + 2
# a stereo tail has one more row, its width: each channel's noise is cos φ · n₀ ± sin φ · n₁ (+ left, − right) with
# φ = π/4 · (1 + tanh(row)) – 0 the same tail in both channels, π/4 two unrelated ones (the tail before this row),
# π/2 one tail in opposite polarity (MVerb ranges from correlated to anti-correlated by setting). It learns from the
# phase-blind loss on the difference of the channels.
WIDTH_ROWS = 1
# the tail's onset rises over about this long (seconds) – no click at the predelay
ONSET_SECONDS = 0.0005
# decay time per band (e-folding, seconds) and predelay are kept within these
DECAY_RANGE = (0.003, 5.0)
PREDELAY_MAX = 0.5
# a render has a tail when its impulse response holds this many times more energy TAIL_START … TAIL_END seconds after
# the impulse than as long before it
TAIL_START, TAIL_END, TAIL_RATIO = 0.1, 1.0, 10.0
# the tail path is used when this share of the training renders has a tail
MIN_SHARE = 0.2
# phase-blind loss: frames and third-octave bands as spectralDeviationDb, with frames short enough for a window
FRAME = 2048
FLOOR_DB = 40.0
# … but at least below a signal at this mean-square level (as SILENCE_DB in spectral.ts)
SILENCE_DB = -60.0
CENTRES = [63 * 2 ** (i / 3) for i in range(25)]
# weight of the phase-blind loss (dB) next to the error-to-signal ratio. The gradient is clipped as a whole, and a reverb's
# error sample by sample stays large (MVerb: ESR ≈ 2), so with 0.05 the tail got too little of it to follow a volume
# control (MVerb, 6 min, training / unseen: 0.05 → 2.80 / 2.81 dB, gain at 0 off by 34 dB; 0.5 → 2.60 / 2.79 dB and
# 24 dB; 2.0 → 2.95 / 3.02 dB)
LOSS_WEIGHT = 0.5


def has_tail(x, y, rate):
    """
    How far the impulse response's energy between TAIL_START and TAIL_END lies above the same span before the impulse
    (negative lags of the circular deconvolution): a reverb decays after the sound, while the part of a distortion or
    dynamics processor that the input does not explain spreads over all lags, before the impulse too. Returns the
    ratio of the two energies (all channels).
    """
    n = 1 << int(math.ceil(math.log2(len(x) * 2)))
    X = np.fft.rfft(x, n)
    regular = 1e-3 * np.mean(np.abs(X) ** 2)
    a, b = int(TAIL_START * rate), int(TAIL_END * rate)
    late = before = 0.0
    for ch in range(y.shape[1]):
        h = np.fft.irfft(np.fft.rfft(y[:, ch], n) * np.conj(X) / (np.abs(X) ** 2 + regular), n)
        late += float((h[a:b] ** 2).sum())
        before += float((h[n - b:n - a] ** 2).sum())
    return late / max(before, 1e-30)


def analyse(data, emit):
    """True when enough training renders keep a diffuse tail (a reverb, or anything else with a long decay)"""
    rate = data["rate"]
    train = [r for r in data["renders"] if r["purpose"] != "validate"]
    # a sample of the renders is enough to decide
    step = max(1, len(train) // 64)
    ratios = [has_tail(r["x"], r["y"], rate) for r in train[::step]]
    with_tail = sum(v > TAIL_RATIO for v in ratios)
    if with_tail < MIN_SHARE * len(ratios):
        return False
    emit("info", message=f"tail path: {with_tail} of {len(ratios)} sampled renders keep a tail after {TAIL_START * 1000:.0f} ms (median {10 * math.log10(float(np.median(ratios))):.0f} dB above the floor)")
    return True


def band_noise(rate, channels, seed=0):
    """(channels, BANDS, length) octave-band noise of unit power, a different noise per channel"""
    length = int(TAIL_SECONDS * rate)
    n = 1 << int(math.ceil(math.log2(length)))
    out = np.zeros((channels, BANDS, length), dtype=np.float32)
    freqs = np.fft.rfftfreq(n, 1 / rate)
    rng = np.random.default_rng(seed)
    for ch in range(channels):
        white = np.fft.rfft(rng.standard_normal(n))
        for b, c in enumerate(BAND_CENTRES):
            mask = (freqs >= c / math.sqrt(2)) & (freqs < c * math.sqrt(2))
            s = np.fft.irfft(white * mask, n)[:length]
            out[ch, b] = s / (s.std() + 1e-12)
    return out


def controls(rows):
    """
    film() rows (B, ROWS) → gain (B, BANDS, natural log), decay (B, BANDS, seconds), predelay (B, seconds), amount (B,
    linear)
    """
    lo, hi = math.log(DECAY_RANGE[0]), math.log(DECAY_RANGE[1])
    decay = torch.exp(lo + (hi - lo) * torch.sigmoid(rows[:, BANDS:2 * BANDS]))
    predelay = PREDELAY_MAX * torch.sigmoid(rows[:, 2 * BANDS])
    return rows[:, :BANDS], decay, predelay, rows[:, 2 * BANDS + 1]


def width(rows):
    """φ per example from film() rows with a width row (B, ROWS + 1)"""
    return math.pi / 4 * (1 + torch.tanh(rows[:, ROWS]))


def channel_noise(rows, noise, channels):
    """
    the noise of each example's channel (B, BANDS, length): noise (channels, BANDS, length) from band_noise, channels
    (B,) – with a width row the mix of the first two noises for that channel (cos φ · n₀ ± sin φ · n₁), else the
    channel's own
    """
    channels = torch.as_tensor(channels, device=noise.device)
    if rows.shape[1] <= ROWS or noise.shape[0] < 2:
        return noise[channels]
    phi = width(rows)
    sign = 1.0 - 2.0 * (channels % 2).float()
    return torch.cos(phi)[:, None, None] * noise[0][None] + (sign * torch.sin(phi))[:, None, None] * noise[1][None]


def impulse(rows, noise, rate):
    """tails (B, length) from film() rows (B, ROWS) and the noise of each example's channel (B, BANDS, length)"""
    gain, decay, predelay, amount = controls(rows)
    t = torch.arange(noise.shape[-1], device=noise.device, dtype=torch.float32) / rate
    since = t[None] - predelay[:, None]
    onset = torch.clamp(since / ONSET_SECONDS, 0.0, 1.0)
    envelope = torch.exp(gain[:, :, None] - torch.clamp(since, min=0.0)[:, None] / decay[:, :, None])
    return (envelope * noise).sum(dim=1) * onset * amount[:, None]


def tail_signal(Xf, rows, noise, rate):
    """the input convolved with the tail over the whole render: Xf (B, NFFT/2+1) → (B, NFFT)"""
    h = impulse(rows, noise, rate)
    return torch.fft.irfft(Xf * torch.fft.rfft(h, NFFT), NFFT)


_bands = {}


def band_matrix(rate, frame, device):
    """bins of the third-octave bands (as spectralDeviationDb) for frames of `frame` samples"""
    key = (rate, frame, str(device))
    if key not in _bands:
        m = torch.zeros(frame // 2 + 1, len(CENTRES))
        for b, c in enumerate(CENTRES):
            lo = max(1, round(c * 2 ** (-1 / 6) * frame / rate))
            hi = max(lo, round(c * 2 ** (1 / 6) * frame / rate))
            m[lo:min(hi, frame // 2) + 1, b] = 1
        _bands[key] = m.to(device)
    return _bands[key]


def band_levels(signal, rate, frame, hop):
    """third-octave band energies of frames: signal (B, time) → (B, frames, bands)"""
    frames = signal.unfold(-1, frame, hop) * torch.hann_window(frame, periodic=False, device=signal.device)
    S = torch.fft.rfft(frames, dim=-1)
    return (S.real ** 2 + S.imag ** 2) @ band_matrix(rate, frame, signal.device)


def silent_band(frame):
    """energy of one third-octave band holding a sine at SILENCE_DB in a Hann-windowed frame (as sineBandEnergy)"""
    return 3 * 10 ** (SILENCE_DB / 10) * frame * frame / 16


def compare_levels(a, b, frame):
    """
    mean level difference in dB of the bands audible in either (the floor FLOOR_DB below the loudest band of a, or below
    a signal at SILENCE_DB if a is quieter)
    """
    floor = torch.clamp(a.amax(dim=(1, 2), keepdim=True), min=silent_band(frame)) * 10 ** (-FLOOR_DB / 10)
    mask = ((a >= floor) | (b >= floor)).float()
    d = (10 * torch.log10(torch.maximum(a, floor) / torch.maximum(b, floor))).abs()
    return (d * mask).sum(dim=(1, 2)) / mask.sum(dim=(1, 2)).clamp(min=1)


def deviation(target, pred, rate):
    """phase-blind loss per example on short overlapping frames: target, pred (B, time) → (B,) dB"""
    return compare_levels(band_levels(target, rate, FRAME, FRAME // 2), band_levels(pred, rate, FRAME, FRAME // 2), FRAME)


def full_deviation(target, pred, rate):
    """spectralDeviationDb over a whole render (frames of 4096 without overlap): target, pred (time,) → dB"""
    return float(compare_levels(band_levels(target[None], rate, 4096, 4096), band_levels(pred[None], rate, 4096, 4096), 4096)[0])
