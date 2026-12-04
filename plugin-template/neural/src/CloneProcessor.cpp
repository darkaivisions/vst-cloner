#include "CloneProcessor.h"
#include "CloneEditor.h"
#include "CloneParameters.h"

#include <cmath>

CloneProcessor::CloneProcessor()
    : AudioProcessor (BusesProperties()
                          .withInput ("Input", juce::AudioChannelSet::stereo(), true)
                          .withOutput ("Output", juce::AudioChannelSet::stereo(), true))
{
    for (int i = 0; i < clonemodel::numParams; ++i)
    {
        auto parameter = vch::makeParameter (clonemodel::params[i]);
        parameters.push_back (parameter.get());
        addParameter (parameter.release());
    }
}

CloneProcessor::~CloneProcessor()
{
    tailBuilder.stopThread (2000);
}

void CloneProcessor::releaseResources()
{
    tailBuilder.stopThread (2000);
}

bool CloneProcessor::isBusesLayoutSupported (const BusesLayout& layouts) const
{
    const auto& out = layouts.getMainOutputChannelSet();
    if (out != juce::AudioChannelSet::mono() && out != juce::AudioChannelSet::stereo())
        return false;
    return layouts.getMainInputChannelSet() == out;
}

void CloneProcessor::prepareToPlay (double sampleRate, int samplesPerBlock)
{
    currentSampleRate = sampleRate;
    resample = std::abs (sampleRate - clonemodel::trainedSampleRate) > 0.5;
    for (auto& adapter : adapters)
        adapter.prepare (sampleRate, clonemodel::trainedSampleRate, std::max (samplesPerBlock, chunkSize));
    if constexpr (clonemodel::crossInputs > 0)
    {
        for (auto& adapter : crossAdapters)
            adapter.prepare (sampleRate, clonemodel::trainedSampleRate, std::max (samplesPerBlock, chunkSize));
        // model samples of one chunk, and room to spare
        const auto capacity = (size_t) std::ceil (chunkSize * std::max (1.0, clonemodel::trainedSampleRate / sampleRate)) + 64;
        for (auto& trained : crossTrained)
            trained.reserve (capacity);
    }
    setLatencySamples (resample ? adapters[0].latency() : 0);
    dcPole = (float) std::exp (-2.0 * juce::MathConstants<double>::pi * dcCutoffHz / sampleRate);
    if constexpr (clonemodel::linearPath)
    {
        // no network: no resampling, no latency
        resample = false;
        setLatencySamples (0);
        linear.prepare (sampleRate, std::max (samplesPerBlock, chunkSize));
    }
    if constexpr (clonemodel::tailPath)
    {
        tailBuilder.stopThread (2000);
        for (size_t ch = 0; ch < tails.size(); ++ch)
        {
            tails[ch].prepare (sampleRate, clonemodel::trainedSampleRate, (int) ch);
            tailDelay[ch].assign ((size_t) std::max (1, resample ? adapters[0].latency() : 0), 0.0f);
        }
        tailBuilder.startThread();
    }
    reset();
}

void CloneProcessor::reset()
{
    for (size_t ch = 0; ch < channelState.size(); ++ch)
    {
        // (each channel runs its own LFO phase in a modulation path)
        channelState[ch].channel = (int) ch;
        channelState[ch].reset();
    }
    for (auto& adapter : adapters)
        adapter.reset();
    for (auto& adapter : crossAdapters)
        adapter.reset();
    dcIn = {};
    dcOut = {};
    linear.reset();
    if constexpr (clonemodel::tailPath)
    {
        ++tailGeneration;
        for (auto& tail : tails)
            tail.reset (tailGeneration);
        for (auto& line : tailDelay)
            std::fill (line.begin(), line.end(), 0.0f);
        tailDelayPosition = 0;
    }
    initialised = false;
}

void CloneProcessor::computeConditions()
{
    if constexpr (clonemodel::linearPath)
    {
        linear.update (knobs.data());
        return;
    }
    if constexpr (clonemodel::channelCondition)
    {
        // the channel is the last condition
        for (int ch = 0; ch < 2; ++ch)
        {
            auto withChannel = knobs;
            withChannel[(size_t) clonemodel::numKnobs] = (float) ch;
            vch::computeConditions (withChannel.data(), conditions[(size_t) ch]);
        }
    }
    else
    {
        vch::computeConditions (knobs.data(), conditions[0]);
        conditions[1] = conditions[0];
    }
}

void CloneProcessor::processBlock (juce::AudioBuffer<float>& buffer, juce::MidiBuffer&)
{
    juce::ScopedNoDenormals noDenormals;

    // normalised values of the original's controls the network is conditioned on
    std::array<float, (size_t) std::max (vch::C, 1)> target {};
    for (int c = 0; c < clonemodel::numKnobs; ++c)
    {
        const int index = clonemodel::conditionParams[c];
        target[(size_t) c] = clonemodel::snapCondition (c, (float) vch::originalValue (clonemodel::params[index], *parameters[(size_t) index]));
    }
    if (! initialised)
    {
        // first block after reset: no smoothing (offline renders must match the settings exactly)
        knobs = target;
        computed = target;
        computeConditions();
        // the first block plays the tail of these settings from its first sample (offline renders)
        if constexpr (clonemodel::tailPath)
            for (auto& tail : tails)
                tail.use (tail.build (vch::tailConditions (conditions[0].tailRows.data())));
        initialised = true;
    }

    const int channels = std::min (buffer.getNumChannels(), 2);
    const int samples = buffer.getNumSamples();

    for (int start = 0; start < samples; start += chunkSize)
    {
        const int n = std::min (chunkSize, samples - start);
        const float k = (float) (1.0 - std::exp (-n / (smoothingSeconds * currentSampleRate)));
        bool moved = false;
        for (int c = 0; c < clonemodel::numKnobs; ++c)
        {
            auto& v = knobs[(size_t) c];
            v += k * (target[(size_t) c] - v);
            if (std::abs (target[(size_t) c] - v) < 1e-5f) v = target[(size_t) c];
            moved = moved || std::abs (v - computed[(size_t) c]) > 1e-7f;
        }
        if (moved)
        {
            computed = knobs;
            computeConditions();
            // (the tail follows the first channel's conditions)
            if constexpr (clonemodel::tailPath)
                tailBuilder.post (vch::tailConditions (conditions[0].tailRows.data()), tailGeneration);
        }

        if constexpr (clonemodel::linearPath)
        {
            std::array<float*, 2> data {};
            for (int ch = 0; ch < channels; ++ch)
                data[(size_t) ch] = buffer.getWritePointer (ch) + start;
            linear.process (data.data(), channels, n);
            continue;
        }

        // crosstalk: every channel's network also hears the other input (a mono bus: its own), so both inputs are
        // kept before the channels are overwritten
        [[maybe_unused]] std::array<std::array<float, chunkSize>, 2> input {};
        if constexpr (clonemodel::crossInputs > 0)
        {
            for (int ch = 0; ch < channels; ++ch)
            {
                std::copy (buffer.getReadPointer (ch) + start, buffer.getReadPointer (ch) + start + n, input[(size_t) ch].begin());
                if (resample)
                {
                    auto& trained = crossTrained[(size_t) ch];
                    trained.clear();
                    auto scratch = input[(size_t) ch];
                    crossAdapters[(size_t) ch].process (scratch.data(), n, [&] (float x)
                    {
                        if (trained.size() < trained.capacity())
                            trained.push_back (x);
                        return 0.0f;
                    });
                }
            }
        }

        for (int ch = 0; ch < channels; ++ch)
        {
            auto* data = buffer.getWritePointer (ch) + start;
            [[maybe_unused]] const auto other = (size_t) (channels > 1 ? 1 - ch : ch);
            auto& state = channelState[(size_t) ch];
            const auto& conditions = this->conditions[(size_t) ch];
            if constexpr (clonemodel::tailPath)
            {
                // the tail runs at the host's rate on the input, beside the network
                std::array<float, chunkSize> tail {};
                auto& line = tailDelay[(size_t) ch];
                const int delay = (int) line.size();
                for (int i = 0; i < n; ++i)
                {
                    float x = data[i];
                    if (resample)
                    {
                        const int at = (tailDelayPosition + i) % delay;
                        std::swap (x, line[(size_t) at]);
                    }
                    tail[(size_t) i] = tails[(size_t) ch].process (x);
                }
                if (resample)
                    adapters[(size_t) ch].process (data, n, [&] (float x) { return state.process (x, conditions); });
                else
                    for (int i = 0; i < n; ++i)
                        data[i] = state.process (data[i], conditions);
                for (int i = 0; i < n; ++i)
                    data[i] += tail[(size_t) i];
            }
            else if constexpr (clonemodel::crossInputs > 0)
            {
                if (resample)
                {
                    const auto& trained = crossTrained[other];
                    size_t k = 0;
                    adapters[(size_t) ch].process (data, n, [&] (float x)
                    {
                        const float o = k < trained.size() ? trained[k] : 0.0f;
                        ++k;
                        return state.process (x, o, conditions);
                    });
                }
                else
                    for (int i = 0; i < n; ++i)
                        data[i] = state.process (data[i], input[other][(size_t) i], conditions);
            }
            else if (resample)
                adapters[(size_t) ch].process (data, n, [&] (float x) { return state.process (x, conditions); });
            else
                for (int i = 0; i < n; ++i)
                    data[i] = state.process (data[i], conditions);

            // DC blocker: the network leaves a small offset where the original is silent – not with a quantiser: its
            // output lies on the original's grid, offset included (MaBitcrush rounds down: +0.04 left, −0.08 right)
            if constexpr (! clonemodel::quantPath)
            {
                float& x1 = dcIn[(size_t) ch];
                float& y1 = dcOut[(size_t) ch];
                for (int i = 0; i < n; ++i)
                {
                    const float y = data[i] - x1 + dcPole * y1;
                    x1 = data[i];
                    data[i] = y1 = y;
                }
            }
        }
        if constexpr (clonemodel::tailPath)
            if (resample)
                tailDelayPosition = (tailDelayPosition + n) % (int) tailDelay[0].size();
    }

    for (int ch = channels; ch < buffer.getNumChannels(); ++ch)
        buffer.clear (ch, 0, samples);
}

juce::AudioProcessorEditor* CloneProcessor::createEditor()
{
    if (clonegui::present)
        return new CloneEditor (*this);
    return new juce::GenericAudioProcessorEditor (*this);
}

void CloneProcessor::getStateInformation (juce::MemoryBlock& destination)
{
    juce::XmlElement xml ("VCH_CLONE");
    for (int i = 0; i < clonemodel::numParams; ++i)
        xml.setAttribute (clonemodel::params[i].id, (double) parameters[(size_t) i]->getValue());
    copyXmlToBinary (xml, destination);
}

void CloneProcessor::setStateInformation (const void* data, int sizeInBytes)
{
    auto xml = getXmlFromBinary (data, sizeInBytes);
    if (xml == nullptr || ! xml->hasTagName ("VCH_CLONE"))
        return;
    for (int i = 0; i < clonemodel::numParams; ++i)
        if (xml->hasAttribute (clonemodel::params[i].id))
            parameters[(size_t) i]->setValueNotifyingHost ((float) xml->getDoubleAttribute (clonemodel::params[i].id));
}

juce::AudioProcessor* JUCE_CALLTYPE createPluginFilter()
{
    return new CloneProcessor();
}
