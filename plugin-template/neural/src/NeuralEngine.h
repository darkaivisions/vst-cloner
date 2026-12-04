#pragma once

// Universal clone: the network trained by dsp/neural/train.py, computed sample by sample.
//
//   gates(t) = Wx·x(t) + Wc·knobs + b + U·h(t−1)          (order i, f, g, o – as in PyTorch; lstmU holds the
//                                                          column of every h component: lstmU[k·4H + j] = U[j][k])
//   c(t) = σ(f)·c(t−1) + σ(i)·tanh(g),  h(t) = σ(o)·tanh(c(t))
//   gamma, beta, dry, level = film(knobs) = W2·tanh(W1·knobs + b1) + b2
//   y(t) = exp(level) · (dense·(gamma ⊙ h(t) + beta) + denseB + dry·x(t))
//
// The knobs change only when a control moves, so their part of the gates, film() and the folded output weights
// (exp(level) · dense ⊙ gamma, exp(level) · (dense·beta + denseB), exp(level) · dry) are computed per block in
// computeConditions(), not per sample. Models from before the level row (filmLevel = false) leave it at 0 dB.
//
// Echo path (echoPath, dsp/neural/echo.py): a feedback delay whose time the knobs set through echoLag(), and whose
// wet level, feedback g, input filter Hin and loop filter Hloop (biquads) are more rows of film():
//   w(t) = u(t − lag),   u(t) = Hin(x)(t) + g · Hloop(w)(t)          (W = Hin·D·X / (1 − g·Hloop·D))
// Hloop is scaled to a peak gain of at most 1 on echoPeakPoints frequencies, as in training. w is a second input of
// the LSTM (lstmWe) and is added to the output; the delay reads between samples with the same 4-point Lagrange
// interpolation the training uses.
//
// Level followers (envelopeFeatures > 0, dsp/neural/envelope.py): more LSTM inputs (lstmWenv) computed from x alone –
// peak followers in dB with an instant attack and a fixed fall per sample, power followers (one-pole), each scaled
// as (dB + offset) / scale – so the network hears the level over a compressor's attack and release (up to seconds).
//
// Modulation path (modPath, dsp/neural/modulation.py): the input through a delay an LFO moves, added to the output
// beside the network with a wet level from film()'s last row:
//   m(t) = x(t − d(t)) (+ g · m(t − d(t))),   d(t) = centre + depth · lfo(phase(t)),   phase += 2π · rate / trainedSampleRate per sample
// lfo is a sine, or (modTriangle) a triangle with the sine's peaks and zero crossings: (2/π) · asin(sin(phase))
// centre, depth and rate follow the knobs (modCentre, modDepth, modRate); each channel's LFO starts at
// modPhases[channel] + ω · modAfterReset after a reset, as the original's did in the capture. Read between samples with
// the same 4-point Lagrange interpolation as the echo. With modFeedbackPath the delay's output goes back into its input
// with a gain from the knobs (modFeedback, a flanger's resonance): the line holds x + g · m, and d stays ≥ 2 so the
// read never needs the sample being written.

#include "CloneModel.h"

#include <algorithm>
#include <array>
#include <cmath>
#include <vector>

// The per-sample step is compiled twice for x86-64 – with AVX2 and for any CPU – and the AVX2 version runs where the
// CPU has it (2.2 % instead of 4.6 % of a core per channel at 64 units):
//  - Linux, GCC/Clang: target_clones (the loader picks);
//  - MSVC (VCH_STEP_UNIT, set by CMakeLists.txt for x64): no per-function targets – NeuralStepAvx2.cpp compiles the
//    step alone with /arch:AVX2, picked at run time from CPUID;
//  - other GCC/Clang (macOS on Intel, MinGW): a target("avx2") copy, picked with __builtin_cpu_supports.
// The step body and the helpers it calls have internal linkage (static), so the AVX2 unit's copies never stand in for
// the plain ones at link time.
#if defined(VCH_STEP_UNIT)
 #define VCH_STEP_DISPATCH_UNIT 1
#elif (defined(__GNUC__) || defined(__clang__)) && defined(__x86_64__) && defined(__linux__)
 #define VCH_STEP_DISPATCH_CLONES 1
#elif (defined(__GNUC__) || defined(__clang__)) && defined(__x86_64__) && ! defined(_MSC_VER)
 #define VCH_STEP_DISPATCH_TARGET 1
#endif

#if defined(_MSC_VER) && ! defined(__clang__)
 #define VCH_FORCE_INLINE __forceinline
 #include <intrin.h>
#else
 #define VCH_FORCE_INLINE inline __attribute__ ((always_inline))
#endif

namespace vch
{
    constexpr int H = clonemodel::hidden;
    constexpr int C = clonemodel::numConditions;
    constexpr int F = clonemodel::filmHidden;
    // LSTM inputs between the sample (and echo) and the knobs: level followers, then the LFO path's sin θ, cos θ, then
    // (crosstalk) the other channel's input
    constexpr int E = clonemodel::envelopeFeatures + clonemodel::lfoInputs + clonemodel::crossInputs;

    struct NeuralConditions
    {
        std::array<float, 4 * H> gateBias {}; // Wc·knobs + b
        std::array<float, H> outWeight {};    // dense ⊙ gamma
        float outBias = 0.0f;                 // dense·beta + denseB
        float dry = 1.0f;
        // echo path: wet level (with the output gain), feedback (with the loop filter's scale), biquads b0 b1 b2 a1 a2,
        // delay as whole samples + Lagrange weights
        float echoWet = 0.0f, echoFeedback = 0.0f;
        std::array<float, 5> echoIn { 1.0f, 0.0f, 0.0f, 0.0f, 0.0f }, echoLoop { 1.0f, 0.0f, 0.0f, 0.0f, 0.0f };
        // tail path: its film() rows (TailEngine.h reads them)
        std::array<float, (size_t) std::max (clonemodel::tailRowCount, 1)> tailRows {};
        int echoDelay = 2;
        std::array<float, 4> echoTaps { 0.0f, 1.0f, 0.0f, 0.0f };
        // modulation path: wet level, centre and depth of the delay (samples), LFO step (radians per sample)
        float modWet = 0.0f, modCentre = 1.0f, modDepth = 0.0f, modFeedback = 0.0f;
        double modOmega = 0.0;
        // LFO path: the LFO's step (radians per sample)
        double lfoOmega = 0.0;
        // quantiser path: the grid's step
        float quantStep = 1.0f;
        // crosstalk: the other channel's input passes with this gain (with the output gain)
        float crossDry = 0.0f;
    };

    /** smallest power of two that holds the longest modulated delay and the interpolation taps */
    constexpr int modBufferSize()
    {
        int n = 16;
        while (n < clonemodel::modMaxDelay + 8)
            n *= 2;
        return n;
    }

    /** smallest power of two that holds the longest echo and the interpolation taps */
    constexpr int echoBufferSize()
    {
        int n = 16;
        while (n < clonemodel::echoMaxLag + 8)
            n *= 2;
        return n;
    }

    /**
     * tanh as a rational function (Padé 7/6, clamped): about 10× cheaper than std::tanh, error below 1e-4 – far
     * below what the network itself gets wrong. Branch-free, so the loops over the hidden state vectorise.
     */
    // (no std::clamp: a library function the AVX2 unit might emit out of line – see above)
    static VCH_FORCE_INLINE float fastTanh (float v)
    {
        const float x = v < -4.97f ? -4.97f : (4.97f < v ? 4.97f : v);
        const float x2 = x * x;
        const float num = x * (135135.0f + x2 * (17325.0f + x2 * (378.0f + x2)));
        const float den = 135135.0f + x2 * (62370.0f + x2 * (3150.0f + x2 * 28.0f));
        return num / den;
    }

    static VCH_FORCE_INLINE float fastSigmoid (float v) { return 0.5f * fastTanh (0.5f * v) + 0.5f; }

    /** knobs: normalised values of the conditioning controls, in the order of the model */
    inline void computeConditions (const float* knobs, NeuralConditions& out)
    {
        using namespace clonemodel;
        for (int j = 0; j < 4 * H; ++j)
        {
            float sum = lstmB[j];
            for (int c = 0; c < C; ++c)
                sum += lstmWc[c * 4 * H + j] * knobs[c];
            out.gateBias[(size_t) j] = sum;
        }

        // film: a model without controls was trained with a single zero input
        constexpr int filmInputs = C > 0 ? C : 1;
        std::array<float, F> hiddenFilm {};
        for (int k = 0; k < F; ++k)
        {
            float sum = filmB1[k];
            for (int c = 0; c < filmInputs; ++c)
                sum += filmW1[k * filmInputs + c] * (C > 0 ? knobs[c] : 0.0f);
            hiddenFilm[(size_t) k] = std::tanh (sum);
        }
        auto film = [&] (int row)
        {
            float sum = filmB2[row];
            for (int k = 0; k < F; ++k)
                sum += filmW2[row * F + k] * hiddenFilm[(size_t) k];
            return sum;
        };
        float bias = denseB;
        for (int k = 0; k < H; ++k)
        {
            const float gamma = film (k), beta = film (H + k);
            out.outWeight[(size_t) k] = denseW[k] * gamma;
            bias += denseW[k] * beta;
        }
        // level on the natural-log scale, clamped as in training (±12 = ±104 dB)
        const float gain = filmLevel ? std::exp (std::clamp (film (2 * H + 1), -12.0f, 12.0f)) : 1.0f;
        for (auto& w : out.outWeight)
            w *= gain;
        out.outBias = bias * gain;
        out.dry = film (2 * H) * gain;

        if constexpr (echoPath)
        {
            out.echoWet = film (2 * H + 2) * gain;
            // biquad from five rows: numerator, then reflection coefficients (poles inside the unit circle)
            auto biquad = [&] (int row)
            {
                const float k1 = echoPoleLimit * std::tanh (film (row + 3));
                const float k2 = echoPoleLimit * std::tanh (film (row + 4));
                return std::array<float, 5> { film (row), film (row + 1), film (row + 2), k1 * (1.0f + k2), k2 };
            };
            out.echoIn = biquad (2 * H + 4);
            out.echoLoop = biquad (2 * H + 9);
            // the loop never gains: its filter scaled to a peak of at most 1 (on the same frequencies as in training)
            float peak = 1.0f;
            const auto& l = out.echoLoop;
            for (int i = 0; i < echoPeakPoints; ++i)
            {
                const double w = 3.14159265358979323846 * i / (echoPeakPoints - 1);
                const double c1 = std::cos (w), s1 = -std::sin (w), c2 = std::cos (2 * w), s2 = -std::sin (2 * w);
                const double nr = l[0] + l[1] * c1 + l[2] * c2, ni = l[1] * s1 + l[2] * s2;
                const double dr = 1.0 + l[3] * c1 + l[4] * c2, di = l[3] * s1 + l[4] * s2;
                peak = std::max (peak, (float) std::sqrt ((nr * nr + ni * ni) / (dr * dr + di * di)));
            }
            out.echoFeedback = echoFeedbackLimit * std::tanh (film (2 * H + 3)) / peak;
            const float lag = std::clamp (echoLag (knobs), 2.0f, (float) echoMaxLag);
            const float whole = std::floor (lag);
            const float f = lag - whole;
            out.echoDelay = (int) whole;
            out.echoTaps = { -f * (f - 1.0f) * (f - 2.0f) / 6.0f, (f + 1.0f) * (f - 1.0f) * (f - 2.0f) / 2.0f,
                             -(f + 1.0f) * f * (f - 2.0f) / 2.0f, (f + 1.0f) * f * (f - 1.0f) / 6.0f };
        }
        // tail rows follow the level and the echo path's rows
        for (int r = 0; r < tailRowCount; ++r)
            out.tailRows[(size_t) r] = film (2 * H + 2 + (echoPath ? 12 : 0) + r);
        if constexpr (modPath)
        {
            // the wet level is the last row (no output gain: it is added beside the network, as in training)
            out.modWet = film (2 * H + 2 + (echoPath ? 12 : 0) + tailRowCount);
            constexpr float shortest = modFeedbackPath ? 2.0f : 1.0f;
            out.modDepth = std::max (modDepth (knobs), 0.0f);
            out.modCentre = std::clamp (std::max (modCentre (knobs), out.modDepth + shortest), shortest, (float) modMaxDelay - out.modDepth);
            out.modDepth = std::min (out.modDepth, out.modCentre - shortest);
            // (modulation.py's MAX_FEEDBACK)
            out.modFeedback = std::clamp (modFeedback (knobs), -0.99f, 0.99f);
            out.modOmega = 2.0 * 3.14159265358979323846 * (double) modRate (knobs) / trainedSampleRate;
        }
        if constexpr (lfoInputs > 0)
        {
            // the curve is only measured down to the slowest LFO the clicks showed: it does not go below it
            out.lfoOmega = 2.0 * 3.14159265358979323846 * std::max ((double) lfoRate (knobs), lfoLowestHz) / trainedSampleRate;
        }
        if constexpr (quantPath)
            out.quantStep = std::max (quantStep (knobs), 1.0e-6f);
        if constexpr (crossInputs > 0)
            out.crossDry = film (2 * H + 2 + (echoPath ? 12 : 0) + tailRowCount + (modPath ? 1 : 0)) * gain;
    }

    // one sample through the LSTM and the output layer
    // (the three arrays never overlap – __restrict lets the loops vectorise without overlap checks)
    static VCH_FORCE_INLINE float stepBody (float* __restrict h, float* __restrict c, float* __restrict g, float x, float echoIn,
                                            const float* __restrict levels, const NeuralConditions& k)
    {
        using namespace clonemodel;
        if constexpr (echoPath)
            for (int j = 0; j < 4 * H; ++j)
                g[j] = k.gateBias[(size_t) j] + lstmWx[j] * x + lstmWe[j] * echoIn;
        else
            for (int j = 0; j < 4 * H; ++j)
                g[j] = k.gateBias[(size_t) j] + lstmWx[j] * x;
        for (int e = 0; e < E; ++e)
        {
            const float v = levels[e];
            const float* w = lstmWenv + e * 4 * H;
            for (int j = 0; j < 4 * H; ++j)
                g[j] += w[j] * v;
        }
        // gates += U·h as a sum of columns: every inner loop runs over contiguous gate rows and vectorises
        // (a dot product per gate would not – the compiler may not reorder its additions)
        for (int i = 0; i < H; ++i)
        {
            const float hi = h[i];
            const float* u = lstmU + i * 4 * H;
            for (int j = 0; j < 4 * H; ++j)
                g[j] += u[j] * hi;
        }
        float y = k.outBias + k.dry * x;
        for (int i = 0; i < H; ++i)
        {
            const float in = fastSigmoid (g[i]);
            const float forget = fastSigmoid (g[H + i]);
            const float cell = fastTanh (g[2 * H + i]);
            const float out = fastSigmoid (g[3 * H + i]);
            c[i] = forget * c[i] + in * cell;
            h[i] = out * fastTanh (c[i]);
            y += k.outWeight[(size_t) i] * h[i];
        }
        return y;
    }

#define VCH_STEP_PARAMS float* __restrict h, float* __restrict c, float* __restrict g, float x, float echoIn, const float* __restrict levels, const NeuralConditions& k
#if defined(VCH_STEP_DISPATCH_UNIT)
    float stepAvx2 (VCH_STEP_PARAMS); // NeuralStepAvx2.cpp
#endif

// (not in the AVX2 unit: its code must not run before the check, and a static's initialiser runs at load)
#if defined(VCH_STEP_DISPATCH_UNIT) && ! defined(VCH_STEP_AVX2_UNIT)

    static bool cpuHasAvx2()
    {
 #if defined(_MSC_VER)
        int r[4];
        __cpuid (r, 0);
        if (r[0] < 7)
            return false;
        __cpuid (r, 1);
        // AVX and the OS saving the YMM registers (OSXSAVE, then XCR0 bits 1 and 2)
        if ((r[2] & (1 << 27)) == 0 || (r[2] & (1 << 28)) == 0 || (_xgetbv (0) & 6) != 6)
            return false;
        __cpuidex (r, 7, 0);
        return (r[1] & (1 << 5)) != 0;
 #else
        return __builtin_cpu_supports ("avx2");
 #endif
    }

    static const bool hasAvx2 = cpuHasAvx2();
#endif

#if ! defined(VCH_STEP_AVX2_UNIT)
 #if defined(VCH_STEP_DISPATCH_CLONES)
    __attribute__ ((target_clones ("avx2", "default")))
 #endif
    static float step (VCH_STEP_PARAMS)
    {
 #if defined(VCH_STEP_DISPATCH_UNIT)
        if (hasAvx2)
            return stepAvx2 (h, c, g, x, echoIn, levels, k);
 #endif
        return stepBody (h, c, g, x, echoIn, levels, k);
    }
 #if defined(VCH_STEP_DISPATCH_TARGET)
    __attribute__ ((target ("avx2"))) static float stepAvx2 (VCH_STEP_PARAMS) { return stepBody (h, c, g, x, echoIn, levels, k); }

    static float stepDispatch (VCH_STEP_PARAMS)
    {
        static const bool avx2 = __builtin_cpu_supports ("avx2");
        return avx2 ? stepAvx2 (h, c, g, x, echoIn, levels, k) : step (h, c, g, x, echoIn, levels, k);
    }
  #define VCH_STEP stepDispatch
 #else
  #define VCH_STEP step
 #endif
#else
 // (the AVX2 unit uses no NeuralChannel: its members are never emitted there)
 #define VCH_STEP stepBody
#endif

    /** State of one channel. */
    struct NeuralChannel
    {
        std::array<float, H> h {}, c {};
        std::array<float, 4 * H> gates {};
        // echo path: u(t) of the last echoBufferSize() samples, states of the two biquads (transposed direct form II)
        std::vector<float> echoLine = std::vector<float> (clonemodel::echoPath ? (size_t) echoBufferSize() : 0, 0.0f);
        int echoWrite = 0;
        std::array<float, 2> inState {}, loopState {};
        // level followers: peak (dB) and power, in double precision as in training; their inputs for this sample
        std::array<double, (size_t) std::max (clonemodel::envelopePeaks, 1)> peak = silentPeaks();
        std::array<double, (size_t) std::max (clonemodel::envelopeRms, 1)> power {};
        std::array<float, (size_t) std::max (E, 1)> env {};
        // modulation path: the input of the last modBufferSize() samples, the LFO's phase, which LFO (the channel)
        std::vector<float> modLine = std::vector<float> (clonemodel::modPath ? (size_t) modBufferSize() : 0, 0.0f);
        int modWrite = 0;
        double modPhase = 0.0;
        bool modStarted = false;
        // LFO path: the LFO's phase (from the reset on, as modPhase)
        double lfoPhase = 0.0;
        bool lfoStarted = false;
        int channel = 0;
        // crosstalk: the other channel's input at this sample
        float otherInput = 0.0f;

        static std::array<double, (size_t) std::max (clonemodel::envelopePeaks, 1)> silentPeaks()
        {
            std::array<double, (size_t) std::max (clonemodel::envelopePeaks, 1)> p {};
            p.fill (clonemodel::envelopeFloorDb);
            return p;
        }

        /** the LFO path's inputs for this sample (sin θ, cos θ after the level followers); advances the LFO */
        void lfo (const NeuralConditions& k)
        {
            using namespace clonemodel;
            constexpr double twoPi = 2.0 * 3.14159265358979323846;
            if (! lfoStarted)
            {
                lfoPhase = std::fmod (lfoPhases[std::min (channel, lfoPhaseCount - 1)] + k.lfoOmega * lfoAfterReset, twoPi);
                if (lfoPhase < 0.0)
                    lfoPhase += twoPi;
                lfoStarted = true;
            }
            env[(size_t) envelopeFeatures] = (float) std::sin (lfoPhase);
            env[(size_t) envelopeFeatures + 1] = (float) std::cos (lfoPhase);
            lfoPhase += k.lfoOmega;
            if (lfoPhase >= twoPi)
                lfoPhase -= twoPi;
        }

        void follow (float x)
        {
            using namespace clonemodel;
            const double p = (double) x * (double) x;
            const double level = 10.0 * std::log10 (p + 1.0e-12);
            for (int i = 0; i < envelopePeaks; ++i)
            {
                peak[(size_t) i] = std::max (level, peak[(size_t) i] - envelopePeakDecayDb[i]);
                env[(size_t) i] = (float) ((peak[(size_t) i] + envelopeOffsetDb) / envelopeScaleDb);
            }
            for (int i = 0; i < envelopeRms; ++i)
            {
                power[(size_t) i] += envelopeRmsSmooth[i] * (p - power[(size_t) i]);
                env[(size_t) (envelopePeaks + i)] = (float) ((10.0 * std::log10 (power[(size_t) i] + 1.0e-12) + envelopeOffsetDb) / envelopeScaleDb);
            }
        }

        static float biquad (const std::array<float, 5>& f, std::array<float, 2>& z, float v)
        {
            const float y = f[0] * v + z[0];
            z[0] = f[1] * v - f[3] * y + z[1];
            z[1] = f[2] * v - f[4] * y;
            return y;
        }

        void reset()
        {
            h.fill (0.0f);
            c.fill (0.0f);
            std::fill (echoLine.begin(), echoLine.end(), 0.0f);
            echoWrite = 0;
            inState = {};
            loopState = {};
            peak = silentPeaks();
            power = {};
            env = {};
            otherInput = 0.0f;
            std::fill (modLine.begin(), modLine.end(), 0.0f);
            modWrite = 0;
            modStarted = false;
            lfoStarted = false;
        }

        /** the input through the LFO-moved delay, times its wet level; advances the LFO */
        float modulated (float x, const NeuralConditions& k)
        {
            using namespace clonemodel;
            constexpr int mask = modBufferSize() - 1;
            constexpr double twoPi = 2.0 * 3.14159265358979323846;
            if (! modStarted)
            {
                modPhase = std::fmod (modPhases[std::min (channel, modPhaseCount - 1)] + k.modOmega * modAfterReset, twoPi);
                if (modPhase < 0.0)
                    modPhase += twoPi;
                modStarted = true;
            }
            if constexpr (! modFeedbackPath)
                modLine[(size_t) modWrite] = x;
            float lfo;
            if constexpr (modTriangle)
            {
                // (2/π) · asin(sin θ) for θ in [0, 2π): up from 0 to 1 over the first quarter, down to −1, up to 0
                const double u = modPhase / twoPi;
                lfo = (float) (u < 0.25 ? 4.0 * u : u < 0.75 ? 2.0 - 4.0 * u : 4.0 * u - 4.0);
            }
            else
                lfo = (float) std::sin (modPhase);
            const float d = std::max (k.modCentre + k.modDepth * lfo, modFeedbackPath ? 2.0f : 1.0f);
            const float whole = std::floor (d);
            const float f = d - whole;
            const int i = (int) whole;
            const float taps[4] = { -f * (f - 1.0f) * (f - 2.0f) / 6.0f, (f + 1.0f) * (f - 1.0f) * (f - 2.0f) / 2.0f,
                                    -(f + 1.0f) * f * (f - 2.0f) / 2.0f, (f + 1.0f) * f * (f - 1.0f) / 6.0f };
            float m = 0.0f;
            for (int t = 0; t < 4; ++t)
                m += taps[t] * modLine[(size_t) ((modWrite - (i - 1 + t)) & mask)];
            if constexpr (modFeedbackPath)
                modLine[(size_t) modWrite] = x + k.modFeedback * m;
            modWrite = (modWrite + 1) & mask;
            modPhase += k.modOmega;
            if (modPhase >= twoPi)
                modPhase -= twoPi;
            return k.modWet * m;
        }

        /** with crosstalk: other is the other channel's input at the same time */
        float process (float x, float other, const NeuralConditions& k)
        {
            if constexpr (clonemodel::crossInputs > 0)
            {
                env[(size_t) (E - 1)] = other;
                otherInput = other;
            }
            return process (x, k);
        }

        float process (float x, const NeuralConditions& k)
        {
            float y;
            if constexpr (clonemodel::modPath)
                y = network (x, k) + modulated (x, k);
            else
                y = network (x, k);
            if constexpr (clonemodel::crossInputs > 0)
                y += k.crossDry * otherInput;
            if constexpr (clonemodel::quantPath)
            {
                // snapped to the original's grid Δ · (k + offset) (halves to even, as torch.round)
                const float offset = clonemodel::quantOffsets[std::min (channel, clonemodel::quantOffsetCount - 1)];
                y = k.quantStep * (std::nearbyint (y / k.quantStep - offset) + offset);
            }
            return y;
        }

    private:
        float network (float x, const NeuralConditions& k)
        {
            if constexpr (clonemodel::envelopeFeatures > 0)
                follow (x);
            if constexpr (clonemodel::lfoInputs > 0)
                lfo (k);
            if constexpr (! clonemodel::echoPath)
                return VCH_STEP (h.data(), c.data(), gates.data(), x, 0.0f, env.data(), k);
            else
            {
                constexpr int mask = echoBufferSize() - 1;
                const float* line = echoLine.data();
                float delayed = 0.0f;
                for (int t = 0; t < 4; ++t)
                    delayed += k.echoTaps[(size_t) t] * line[(echoWrite - (k.echoDelay - 1 + t)) & mask];
                const float y = VCH_STEP (h.data(), c.data(), gates.data(), x, delayed, env.data(), k) + k.echoWet * delayed;
                echoLine[(size_t) echoWrite] = biquad (k.echoIn, inState, x) + k.echoFeedback * biquad (k.echoLoop, loopState, delayed);
                echoWrite = (echoWrite + 1) & mask;
                return y;
            }
        }
    };
} // namespace vch
