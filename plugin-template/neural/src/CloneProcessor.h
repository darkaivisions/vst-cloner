#pragma once

#include <juce_audio_processors/juce_audio_processors.h>

#include "CloneModel.h"
#include "NeuralEngine.h"
#include "RateAdapter.h"
#include "TailEngine.h"
#include "LinearEngine.h"

#include <array>
#include <vector>

/** Universal clone: a recurrent network conditioned on the controls (trained by dsp/neural/train.py). */
class CloneProcessor final : public juce::AudioProcessor
{
public:
    CloneProcessor();
    ~CloneProcessor() override;

    const juce::String getName() const override { return clonemodel::pluginName; }
    bool acceptsMidi() const override { return false; }
    bool producesMidi() const override { return false; }
    double getTailLengthSeconds() const override { return clonemodel::tailPath ? clonemodel::tailSeconds : 0.0; }

    int getNumPrograms() override { return 1; }
    int getCurrentProgram() override { return 0; }
    void setCurrentProgram (int) override {}
    const juce::String getProgramName (int) override { return {}; }
    void changeProgramName (int, const juce::String&) override {}

    bool isBusesLayoutSupported (const BusesLayout& layouts) const override;
    void prepareToPlay (double sampleRate, int samplesPerBlock) override;
    /** Clears the filters; the next block jumps to the parameter values without smoothing. */
    void reset() override;
    void releaseResources() override;
    void processBlock (juce::AudioBuffer<float>&, juce::MidiBuffer&) override;
    using AudioProcessor::processBlock;

    bool hasEditor() const override { return true; }
    juce::AudioProcessorEditor* createEditor() override;

    void getStateInformation (juce::MemoryBlock&) override;
    void setStateInformation (const void* data, int sizeInBytes) override;

    // interface used by the rebuilt editor (plugin-template/common/CloneEditor.cpp)
    juce::RangedAudioParameter* parameter (int index) const { return index >= 0 && index < (int) parameters.size() ? parameters[(size_t) index] : nullptr; }
    float physicalValue (int index) const
    {
        auto* p = parameter (index);
        if (p == nullptr) return 0.0f;
        if (auto* choice = dynamic_cast<juce::AudioParameterChoice*> (p)) return (float) choice->getIndex();
        if (auto* toggle = dynamic_cast<juce::AudioParameterBool*> (p)) return toggle->get() ? 1.0f : 0.0f;
        return p->convertFrom0to1 (p->getValue());
    }

private:
    /** control values follow parameter changes with this time constant (no zipper noise) */
    static constexpr double smoothingSeconds = 0.02;
    static constexpr int chunkSize = 32;
    /**
     * High-pass on the output against the network's DC offset (MVerb clone: −58 dBFS where the original is silent).
     * The test signal holds energy below 20 Hz (gxts9: 0.6 %), so the cutoff is low: at 1 Hz the phase shift there
     * raised gxts9's error from 0.18 to 0.22 %.
     */
    static constexpr double dcCutoffHz = 0.25;
    float dcPole = 0.99997f;
    std::array<float, 2> dcIn {}, dcOut {};

    std::vector<juce::RangedAudioParameter*> parameters;
    double currentSampleRate = 48000.0;
    bool initialised = false;

    std::array<float, (size_t) std::max (vch::C, 1)> knobs {};     // current (smoothed) values
    std::array<float, (size_t) std::max (vch::C, 1)> computed {};  // values the conditions belong to
    /** per channel: the same unless the network hears which channel it computes (clonemodel::channelCondition) */
    std::array<vch::NeuralConditions, 2> conditions;
    void computeConditions();
    std::array<vch::NeuralChannel, 2> channelState {};
    /** the host runs at another rate than the network was trained at: the network computes at its own rate */
    bool resample = false;
    std::array<vch::RateAdapter, 2> adapters;
    /**
     * crosstalk with the network resampled: each channel's input at the trained rate, from adapters that run exactly
     * as the channels' own (the same rates and blocks give the same number of model samples)
     */
    std::array<vch::RateAdapter, 2> crossAdapters;
    std::array<std::vector<float>, 2> crossTrained;

    /** linear path: gains and delays instead of the network */
    vch::LinearEngine linear;

    /** tail path: a convolution per channel (noise of its own), its impulse rebuilt on a thread when the knobs move */
    std::array<vch::TailConvolver, 2> tails;
    /** with the network resampled, the tail's input waits as long as the network's way takes */
    std::array<std::vector<float>, 2> tailDelay;
    int tailDelayPosition = 0;
    /** counts resets: impulses ordered before one are refused */
    unsigned tailGeneration = 0;

    class TailBuilder final : public juce::Thread
    {
    public:
        explicit TailBuilder (CloneProcessor& p) : juce::Thread ("vst-cloner tail"), owner (p) {}
        /** orders an impulse for these conditions; generation: the processor's resets so far */
        void post (const vch::TailConditions& k, unsigned generation)
        {
            {
                const std::lock_guard<std::mutex> lock (latestLock);
                latest = k;
                latestGeneration = generation;
            }
            wake.signal();
        }
        void run() override
        {
            while (! threadShouldExit())
            {
                if (! wake.wait (100))
                    continue;
                vch::TailConditions k;
                unsigned generation = 0;
                {
                    const std::lock_guard<std::mutex> lock (latestLock);
                    k = latest;
                    generation = latestGeneration;
                }
                for (auto& tail : owner.tails)
                    tail.offer (tail.build (k), generation);
            }
        }

    private:
        CloneProcessor& owner;
        std::mutex latestLock;
        vch::TailConditions latest;
        unsigned latestGeneration = 0;
        juce::WaitableEvent wake;
    };
    TailBuilder tailBuilder { *this };

    JUCE_DECLARE_NON_COPYABLE_WITH_LEAK_DETECTOR (CloneProcessor)
};
