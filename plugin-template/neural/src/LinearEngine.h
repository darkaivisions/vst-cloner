#pragma once

// Linear path (dsp/neural/linear.py): every output channel is the input at a few gains and delays that follow the
// knobs – a utility the network learns badly (x42 balance). No network runs: a delay line per input channel, and per
// output channel the sum of its sources.

#include "CloneModel.h"

#include <algorithm>
#include <array>
#include <cmath>
#include <vector>

namespace vch
{
/** the features of every knob as linear.py's control_features(): hats, log v, log (1 − v), v – or one-hot positions */
struct LinearFeatures
{
    static constexpr int maxWidth = std::max (clonemodel::linearKnots + 2, clonemodel::linearMaxPositions);
    std::array<std::array<float, (size_t) maxWidth>, (size_t) std::max (1, clonemodel::numKnobs)> f {};

    void compute (const float* knobs)
    {
        for (int k = 0; k < clonemodel::numKnobs; ++k)
        {
            auto& out = f[(size_t) k];
            out.fill (0.0f);
            const float v = knobs[k];
            const int positions = clonemodel::linearKind[k];
            if (positions == 0)
            {
                constexpr int K = clonemodel::linearKnots;
                for (int i = 1; i < K; ++i)
                    out[(size_t) i - 1] = std::max (0.0f, 1.0f - std::abs (v - (float) i / (float) (K - 1)) * (float) (K - 1));
                out[(size_t) K - 1] = std::log (std::max (v, clonemodel::linearLogFloor));
                out[(size_t) K] = std::log (std::max (1.0f - v, clonemodel::linearLogFloor));
                out[(size_t) K + 1] = v;
            }
            else
            {
                const int p = position (k, v);
                if (p > 0)
                    out[(size_t) p - 1] = 1.0f;
            }
        }
    }

    static int position (int k, float v)
    {
        int best = 0;
        for (int i = 1; i < clonemodel::linearKind[k]; ++i)
            if (std::abs (v - clonemodel::linearPositions[k][i]) < std::abs (v - clonemodel::linearPositions[k][best]))
                best = i;
        return best;
    }

    static int width (int k)
    {
        return clonemodel::linearKind[k] == 0 ? clonemodel::linearKnots + 2 : clonemodel::linearKind[k] - 1;
    }

    /** a model's sum: the constant, then per group the products of its controls' features (the last fastest) */
    float evaluate (int model) const
    {
        const float* w = clonemodel::linearWeights + clonemodel::linearWeightStart[model];
        float sum = *w++;
        const int* g = clonemodel::linearGroups + clonemodel::linearGroupStart[model];
        for (int n = 0; n < clonemodel::linearGroupCount[model]; ++n)
        {
            const int size = *g++;
            const int a = g[0], b = size > 1 ? g[1] : 0, c = size > 2 ? g[2] : 0;
            g += size;
            const auto& fa = f[(size_t) a];
            const auto& fb = f[(size_t) b];
            const auto& fc = f[(size_t) c];
            for (int i = 0; i < width (a); ++i)
            {
                if (size == 1) { sum += *w++ * fa[(size_t) i]; continue; }
                for (int j = 0; j < width (b); ++j)
                {
                    if (size == 2) { sum += *w++ * fa[(size_t) i] * fb[(size_t) j]; continue; }
                    for (int l = 0; l < width (c); ++l)
                        sum += *w++ * fa[(size_t) i] * fb[(size_t) j] * fc[(size_t) l];
                }
            }
        }
        return sum;
    }

    /** index of the switch positions (the first control with positions most significant) */
    int combination (const float* knobs) const
    {
        int index = 0;
        for (int k = 0; k < clonemodel::numKnobs; ++k)
            if (clonemodel::linearKind[k] > 0)
                index = index * clonemodel::linearKind[k] + position (k, knobs[k]);
        return index;
    }
};

class LinearEngine
{
public:
    static constexpr int S = clonemodel::linearSources;

    void prepare (double hostRate, int maxBlock)
    {
        scale = hostRate / clonemodel::trainedSampleRate;
        maxDelay = (int) std::ceil (clonemodel::linearMaxDelay * scale) + 2;
        int size = 1;
        while (size < maxDelay + maxBlock + 1)
            size <<= 1;
        mask = size - 1;
        for (auto& line : lines)
            line.assign ((size_t) size, 0.0f);
        reset();
    }

    void reset()
    {
        for (auto& line : lines)
            std::fill (line.begin(), line.end(), 0.0f);
        position = 0;
        jump = true;
    }

    /** gains and delays for these knobs; the first call after a reset takes them at once */
    void update (const float* knobs)
    {
        features.compute (knobs);
        const int combination = features.combination (knobs);
        for (int j = 0; j < S; ++j)
            delay[(size_t) j] = std::clamp ((int) std::lround (features.evaluate (j) * scale), 0, maxDelay);
        for (int c = 0; c < 2; ++c)
            for (int j = 0; j < S; ++j)
            {
                const int model = S + std::min (c, clonemodel::linearChannels - 1) * S + j;
                const int sign = clonemodel::linearSigns[clonemodel::linearSignStart[model - S] + combination];
                gain[(size_t) c][(size_t) j] = sign == 0 ? 0.0f : (float) sign * std::exp (std::clamp (features.evaluate (model), -50.0f, 50.0f));
            }
        if (jump)
            now = gain;
        jump = false;
    }

    /** n samples from start: the inputs into the delay lines, the outputs from them (gains ramp over the chunk) */
    void process (float* const* data, int channels, int n)
    {
        for (int ch = 0; ch < channels; ++ch)
            for (int i = 0; i < n; ++i)
                lines[(size_t) ch][(size_t) ((position + i) & mask)] = data[ch][i];
        for (int ch = 0; ch < channels; ++ch)
        {
            float* out = data[ch];
            for (int i = 0; i < n; ++i)
            {
                const float t = (float) (i + 1) / (float) n;
                float y = 0.0f;
                for (int j = 0; j < S; ++j)
                {
                    const int input = clonemodel::linearInputs[j] < 0 ? ch : std::min (clonemodel::linearInputs[j], channels - 1);
                    const float g = now[(size_t) ch][(size_t) j] + t * (gain[(size_t) ch][(size_t) j] - now[(size_t) ch][(size_t) j]);
                    y += g * lines[(size_t) input][(size_t) ((position + i - delay[(size_t) j]) & mask)];
                }
                out[i] = y;
            }
        }
        now = gain;
        position = (position + n) & mask;
    }

private:
    LinearFeatures features;
    double scale = 1.0;
    int maxDelay = 1, mask = 0, position = 0;
    bool jump = true;
    std::array<std::vector<float>, 2> lines;
    std::array<int, (size_t) S> delay {};
    std::array<std::array<float, (size_t) S>, 2> gain {}, now {};
};
} // namespace vch
