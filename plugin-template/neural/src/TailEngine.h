#pragma once

// Tail path of the universal clone (dsp/neural/reverb.py): the input convolved with decaying octave-band noise whose
// level and decay per band and whose predelay the knobs set (rows of film()):
//
//   h(t) = amount · Σ_b exp(gain_b) · exp(−(t − pre) / decay_b) · onset(t − pre) · n_b(t)
//
// The noise is generated at the host's rate (each channel its own), so the tail needs no resampling; h is scaled by
// √(trained rate / host rate) to keep the tail's energy. The convolution has no latency: the first partition of h is
// a direct FIR, the rest a uniformly partitioned overlap-save convolution whose one-partition delay that FIR covers.
// h is rebuilt on a background thread when the knobs move and swapped in at a partition border.

#include <juce_dsp/juce_dsp.h>

#include "CloneModel.h"

#include <array>
#include <atomic>
#include <cmath>
#include <complex>
#include <memory>
#include <mutex>
#include <vector>

namespace vch
{
    constexpr int tailBands = clonemodel::tailBandCount;

    /** what film() sets for the tail (reverb.controls) */
    struct TailConditions
    {
        std::array<float, (size_t) tailBands> gain {}, decay {};
        float predelay = 0.0f;
        /** linear factor on the whole tail (1 for models from before the amount row) */
        float amount = 1.0f;
        /** a stereo tail's width φ: each channel's noise is cos φ · n₀ ± sin φ · n₁ (π/4: unrelated, as before the row) */
        float width = 0.78539816f;
    };

    inline TailConditions tailConditions (const float* rows)
    {
        using namespace clonemodel;
        TailConditions out;
        const float lo = std::log (tailDecayRange[0]), hi = std::log (tailDecayRange[1]);
        auto sigmoid = [] (float v) { return 1.0f / (1.0f + std::exp (-v)); };
        for (int b = 0; b < tailBands; ++b)
        {
            out.gain[(size_t) b] = rows[b];
            out.decay[(size_t) b] = std::exp (lo + (hi - lo) * sigmoid (rows[tailBands + b]));
        }
        out.predelay = tailPredelayMax * sigmoid (rows[2 * tailBands]);
        if constexpr (tailAmount)
            out.amount = rows[2 * tailBands + 1];
        if constexpr (tailWidth)
            out.width = 0.78539816f * (1.0f + std::tanh (rows[2 * tailBands + 2]));
        return out;
    }

    /** octave-band noise of unit power (bands × length), from white noise of the given seed */
    inline std::vector<float> bandNoise (double rate, int length, unsigned seed)
    {
        int order = 1;
        while ((1 << order) < length)
            ++order;
        const int n = 1 << order;
        juce::dsp::FFT fft (order);
        std::vector<float> white ((size_t) (2 * n), 0.0f);
        // xorshift32 + Box-Muller: the same noise on every machine
        unsigned state = seed * 2654435761u + 1u;
        auto uniform = [&]
        {
            state ^= state << 13;
            state ^= state >> 17;
            state ^= state << 5;
            return ((float) state + 1.0f) / 4294967296.0f;
        };
        for (int i = 0; i < n; i += 2)
        {
            const float r = std::sqrt (-2.0f * std::log (uniform())), a = 6.2831853f * uniform();
            white[(size_t) i] = r * std::cos (a);
            if (i + 1 < n)
                white[(size_t) i + 1] = r * std::sin (a);
        }
        fft.performRealOnlyForwardTransform (white.data(), true);

        std::vector<float> bands ((size_t) tailBands * (size_t) length);
        std::vector<float> work ((size_t) (2 * n));
        for (int b = 0; b < tailBands; ++b)
        {
            const double centre = clonemodel::tailBandCentres[b];
            const double lo = centre / std::sqrt (2.0), hi = centre * std::sqrt (2.0);
            std::fill (work.begin(), work.end(), 0.0f);
            for (int k = 0; k <= n / 2; ++k)
            {
                const double f = k * rate / n;
                if (f >= lo && f < hi)
                {
                    work[(size_t) (2 * k)] = white[(size_t) (2 * k)];
                    work[(size_t) (2 * k + 1)] = white[(size_t) (2 * k + 1)];
                }
            }
            fft.performRealOnlyInverseTransform (work.data());
            double power = 0.0;
            for (int i = 0; i < length; ++i)
                power += (double) work[(size_t) i] * work[(size_t) i];
            const float scale = power > 0.0 ? (float) (1.0 / std::sqrt (power / length)) : 0.0f;
            float* out = bands.data() + (size_t) b * (size_t) length;
            for (int i = 0; i < length; ++i)
                out[i] = work[(size_t) i] * scale;
        }
        return bands;
    }

    /** one channel's convolution with a tail that can be replaced while it runs */
    class TailConvolver
    {
    public:
        static constexpr int partition = 512;
        static constexpr int fftOrder = 10; // 2 · partition

        /** a built tail: the direct head and the spectra of the further partitions (interleaved re/im, JUCE layout) */
        struct Impulse
        {
            std::array<float, partition> head {};
            std::vector<float> spectra; // (partitions − 1) × 2·(2·partition)
        };

        /** channel: 0 left, 1 right – its own noise, or with a width row the shared pair mixed for this channel */
        void prepare (double hostRate, double trainedRate, int channel)
        {
            rate = hostRate;
            length = (int) std::ceil (clonemodel::tailSeconds * hostRate);
            partitions = (length + partition - 1) / partition;
            if constexpr (clonemodel::tailWidth)
            {
                noise = bandNoise (hostRate, length, 1u);
                sideNoise = bandNoise (hostRate, length, 2u);
                sign = channel % 2 == 0 ? 1.0f : -1.0f;
            }
            else
                noise = bandNoise (hostRate, length, (unsigned) channel + 1u);
            energyScale = (float) std::sqrt (trainedRate / hostRate);
            fdl.assign ((size_t) (partitions - 1) * (size_t) (4 * partition), 0.0f);
            current = std::make_unique<Impulse>();
            current->spectra.assign (fdl.size(), 0.0f);
            pending.reset();
            reset();
        }

        /** clears the state; impulses ordered before (another generation) are refused from now on */
        void reset (unsigned newGeneration = 0)
        {
            {
                const std::lock_guard<std::mutex> lock (pendingLock);
                pending.reset();
                generation = newGeneration;
            }
            std::fill (fdl.begin(), fdl.end(), 0.0f);
            history.fill (0.0f);
            previous.fill (0.0f);
            block.fill (0.0f);
            out.fill (0.0f);
            position = 0;
            fdlHead = 0;
            historyWrite = 0;
        }

        /** builds the impulse for these conditions (any thread; allocates) */
        std::unique_ptr<Impulse> build (const TailConditions& k) const
        {
            auto impulse = std::make_unique<Impulse>();
            std::vector<float> h ((size_t) partitions * partition, 0.0f);
            const int start = std::min (length, (int) std::ceil (k.predelay * rate));
            const float onset = (float) (clonemodel::tailOnsetSeconds * rate);
            // with a width: this channel's mix of the two noises
            std::vector<float> mixed;
            if constexpr (clonemodel::tailWidth)
            {
                const float c = std::cos (k.width), s = sign * std::sin (k.width);
                mixed.resize (noise.size());
                for (size_t i = 0; i < noise.size(); ++i)
                    mixed[i] = c * noise[i] + s * sideNoise[i];
            }
            const std::vector<float>& source = clonemodel::tailWidth ? mixed : noise;
            for (int b = 0; b < tailBands; ++b)
            {
                const float* n = source.data() + (size_t) b * (size_t) length;
                double level = std::exp ((double) k.gain[(size_t) b]) * energyScale * k.amount;
                // the envelope starts at the predelay (between samples: the fraction decays first)
                const double factor = std::exp (-1.0 / ((double) k.decay[(size_t) b] * rate));
                level *= std::exp (-((double) start - k.predelay * rate) / ((double) k.decay[(size_t) b] * rate));
                for (int i = start; i < length && std::abs (level) > 1e-9; ++i)
                {
                    h[(size_t) i] += (float) level * n[i];
                    level *= factor;
                }
            }
            for (int i = start; i < length; ++i)
            {
                const float since = (float) i - k.predelay * (float) rate;
                h[(size_t) i] *= std::clamp (since / std::max (onset, 1.0f), 0.0f, 1.0f);
            }
            std::copy (h.begin(), h.begin() + partition, impulse->head.begin());
            impulse->spectra.assign ((size_t) (partitions - 1) * (size_t) (4 * partition), 0.0f);
            juce::dsp::FFT fft (fftOrder);
            for (int p = 1; p < partitions; ++p)
            {
                float* s = impulse->spectra.data() + (size_t) (p - 1) * (size_t) (4 * partition);
                std::copy (h.begin() + p * partition, h.begin() + (p + 1) * partition, s);
                fft.performRealOnlyForwardTransform (s, true);
            }
            return impulse;
        }

        /**
         * a built impulse, taken over at the next partition border (from the background thread) – unless it was
         * ordered before the last reset: the host's last block before a reset already moves the knobs part of the way,
         * and that impulse, finished after the reset, replaced the right one (MVerb: 4.5 instead of 3.0 dB)
         */
        void offer (std::unique_ptr<Impulse> impulse, unsigned orderedIn)
        {
            const std::lock_guard<std::mutex> lock (pendingLock);
            if (orderedIn == generation)
                pending = std::move (impulse);
        }

        /** takes an impulse over at once (first block after a reset: no other thread involved) */
        void use (std::unique_ptr<Impulse> impulse) { current = std::move (impulse); }

        float process (float x)
        {
            // direct head: h[0 … partition) over the last partition input samples
            history[(size_t) historyWrite] = x;
            history[(size_t) (historyWrite + partition)] = x;
            const float* recent = history.data() + historyWrite + 1; // oldest … newest (x last)
            float y = out[(size_t) position];
            const auto& head = current->head;
            for (int i = 0; i < partition; ++i)
                y += head[(size_t) (partition - 1 - i)] * recent[i];
            historyWrite = (historyWrite + 1) % partition;

            block[(size_t) position] = x;
            if (++position == partition)
                completeBlock();
            return y;
        }

    private:
        void completeBlock()
        {
            position = 0;
            // a new impulse starts at a partition border, so head and partitions always belong together
            {
                std::unique_lock<std::mutex> lock (pendingLock, std::try_to_lock);
                if (lock.owns_lock() && pending != nullptr)
                    current = std::move (pending);
            }
            if (partitions > 1)
            {
                const size_t size = 4 * partition;
                // spectrum of [previous block, this block] into the delay line (newest at fdlHead)
                fdlHead = (fdlHead + partitions - 2) % (partitions - 1);
                float* s = fdl.data() + (size_t) fdlHead * size;
                std::copy (previous.begin(), previous.end(), s);
                std::copy (block.begin(), block.end(), s + partition);
                std::fill (s + 2 * partition, s + size, 0.0f);
                fft.performRealOnlyForwardTransform (s, true);

                // next block's output: Σ_p S(newest − (p − 1)) · H_p, p = 1 … partitions − 1
                std::fill (accumulator.begin(), accumulator.end(), 0.0f);
                for (int p = 1; p < partitions; ++p)
                {
                    const float* a = fdl.data() + (size_t) ((fdlHead + p - 1) % (partitions - 1)) * size;
                    const float* b = current->spectra.data() + (size_t) (p - 1) * size;
                    for (int k = 0; k <= partition; ++k)
                    {
                        const float ar = a[2 * k], ai = a[2 * k + 1], br = b[2 * k], bi = b[2 * k + 1];
                        accumulator[(size_t) (2 * k)] += ar * br - ai * bi;
                        accumulator[(size_t) (2 * k + 1)] += ar * bi + ai * br;
                    }
                }
                fft.performRealOnlyInverseTransform (accumulator.data());
                std::copy (accumulator.begin() + partition, accumulator.begin() + 2 * partition, out.begin());
            }
            previous = block;
        }

        double rate = 48000.0;
        int length = 0, partitions = 1;
        float energyScale = 1.0f;
        std::vector<float> noise, sideNoise;
        float sign = 1.0f;
        std::vector<float> fdl;
        juce::dsp::FFT fft { fftOrder };
        std::array<float, 4 * partition> accumulator {};
        std::array<float, 2 * partition> history {};
        std::array<float, partition> previous {}, block {}, out {};
        int position = 0, fdlHead = 0, historyWrite = 0;
        std::unique_ptr<Impulse> current, pending;
        std::mutex pendingLock;
        unsigned generation = 0;
    };
} // namespace vch
