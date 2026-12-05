"""
Crosstalk of the universal clone: a channel that hears the other input too.

The end of the universal test signal (capture/src/signals.ts) plays noise in the left input alone, then in the right
input alone. Where an output answers the input of the other channel there (a ping-pong delay, a plugin that sums
to mono, a stereo widener) the network of each channel hears both inputs: its own as x, the other's as one more LSTM
input after the level followers and the LFO's, and film() gives it a dry gain of its own (one row after all others):

    y = exp(level) · (dense(gamma ⊙ h + beta) + dry · x + cross · x_other)

Without crosstalk the network trains on the part before (both inputs alike) and hears one input, as before.
"""

import numpy as np

# an output answers the other input when its energy there is this far above the floor of its own answer (−30 dB) …
MIN_RATIO = 1e-3
# … in at least this share of the training renders (either channel)
MIN_SHARE = 0.1
# an echo path that explains less than this share of the training renders gives way to crosstalk
ECHO_GIVES_WAY = 0.5
# the answer to a segment is taken until this long after it (a delay's or reverb's repeats)
AFTER_SECONDS = 0.5


def alone_segments(segments):
    """{input index: (start, end)} of the segments that play one input alone"""
    out = {}
    for seg in segments:
        only = (seg.get("params") or {}).get("only")
        if only:
            out[int(only) - 1] = (int(seg["start"]), int(seg["start"] + seg["length"]))
    return out


def detect(data, train):
    """share of the training renders in which an output answers the other input (0 without a stereo capture)"""
    inputs = data.get("inputs")
    if inputs is None or inputs.shape[1] < 2:
        return 0.0
    alone = alone_segments(data["segments"])
    if 0 not in alone or 1 not in alone:
        return 0.0
    after = int(AFTER_SECONDS * data["rate"])
    crossed = 0
    for r in train:
        y = r["yall"]
        if y.shape[1] < 2:
            continue
        hit = False
        for ch in range(2):
            own, other = alone[ch], alone[1 - ch]
            energy = lambda span: float((y[span[0]:span[1] + after, ch].astype(np.float64) ** 2).sum())
            reference = float((inputs[own[0]:own[1], ch].astype(np.float64) ** 2).sum())
            # (an output the plugin mutes answers neither: the floor is the input's energy)
            if energy(other) > MIN_RATIO * max(energy(own), 1e-2 * reference):
                hit = True
        crossed += hit
    return crossed / max(1, len(train))


def use_full_signal(data):
    """every render's whole signal (its stereo end included): x the left input, xo the right one, y both outputs"""
    inputs = data["inputs"]
    for r in data["renders"]:
        y = r["yall"]
        n = y.shape[0]
        for key, ch in (("x", 0), ("xo", 1)):
            v = np.zeros(n, dtype=np.float32)
            m = min(n, inputs.shape[0])
            v[:m] = inputs[:m, ch]
            r[key] = v
        r["y"] = y
